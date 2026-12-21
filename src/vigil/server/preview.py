"""Workflow draft validation, single-step preview, and multi-step dry-run tracing."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

from vigil.parallel import join_result, join_targets, outstanding_steps
from vigil.runner import build_run_context, render_step_input
from vigil.sources import POLLERS
from vigil.store import Store, StoredEvent, WorkflowRun, WorkflowStep
from vigil.timeutil import utc_now_iso
from vigil.workflow_spec import (
    build_decision_questions_payload,
    match_route,
    normalize_steps,
    render_jinja_template,
    resolve_route_target,
)


def _resolve_preview_event(body: dict[str, Any], db_path: Path) -> StoredEvent:
    event_id_raw = body.get("event_id")
    if event_id_raw:
        with Store(db_path) as store:
            ev = store.get_event(int(event_id_raw))
        if ev is None:
            raise ValueError("This inbox item is no longer available")
        return ev

    sample = body.get("sample_event") or {}
    source_name = str(sample.get("source") or "slack")
    default_sample = (
        POLLERS[source_name].sample_event() if source_name in POLLERS else {"source": source_name}
    )
    now = utc_now_iso()
    return StoredEvent(
        id=0,
        external_id="preview",
        source=source_name,
        event_type=str(sample.get("event_type") or default_sample.get("event_type") or "message"),
        title=str(sample.get("title") if "title" in sample else default_sample.get("title", "")),
        author=str(
            sample.get("author") if "author" in sample else default_sample.get("author", "")
        ),
        url=str(sample.get("url") if "url" in sample else default_sample.get("url", "")),
        occurred_at=now,
        fetched_at=now,
        payload=dict(
            sample["payload"]
            if isinstance(sample.get("payload"), dict)
            else default_sample["payload"]
            if isinstance(default_sample.get("payload"), dict)
            else {}
        ),
        status="pending",
        claimed_at=None,
        finished_at=None,
        error=None,
        conversation_key=str(
            sample.get("conversation_key") or default_sample.get("conversation_key") or ""
        ),
    )


def _make_step_records(
    parsed_steps: list[dict[str, Any]],
    *,
    up_to_done: int,
    sample_vars: dict[str, str],
    sample_outputs: dict[str, Any],
) -> list[WorkflowStep]:
    records: list[WorkflowStep] = []
    for idx, s in enumerate(parsed_steps):
        sample_out = ""
        if isinstance(sample_outputs, dict):
            sample_out = str(sample_outputs.get(s["id"]) or sample_outputs.get(str(idx + 1)) or "")
        values = _sample_values(s["id"], sample_vars)
        records.append(
            WorkflowStep(
                id=idx + 1,
                run_id=0,
                step_index=idx,
                step_id=s["id"],
                name=s["name"],
                runner=s["runner"],
                settings=s["settings"],
                harness=s["harness"],
                model=s["model"],
                effort=s["effort"],
                cwd=s["cwd"],
                instructions=s["instructions"],
                prompt_template=s["prompt"],
                rendered_prompt="",
                pause_after=s["pause_after"],
                extra=list(s["extra"]),
                outputs=s["outputs"],
                decisions=s["decisions"],
                routes=s["routes"],
                max_repair_turns=s["max_repair_turns"],
                status="done" if idx < up_to_done else "pending",
                conclave_child_id="",
                turn_number=1 if idx <= up_to_done else 0,
                steering_note="",
                result_file="",
                vars=values if idx < up_to_done else {},
                route_note="",
                output_text=sample_out,
                error=None,
                started_at=None,
                finished_at=None,
            )
        )
        step = records[-1]
        if idx < up_to_done and (step.background or step.join):
            text, variables = _simulate(step, records, sample_out, {}, values)
            error = _failure(step, variables)
            records[-1] = replace(
                step,
                output_text=text,
                vars=variables,
                status="failed" if error else "done",
                error=error or None,
            )
    return records


def _sample_values(step_id: str, values: dict[str, str]) -> dict[str, str]:
    prefix = f'step["{step_id}"].vars.'
    return {
        **{k: v for k, v in values.items() if not k.startswith("step[")},
        **{k.removeprefix(prefix): v for k, v in values.items() if k.startswith(prefix)},
    }


def _validate_draft(
    raw_steps: Any,
    *,
    valid_workflow_slugs: set[str] | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if not isinstance(raw_steps, list) or not raw_steps:
        return [], [{"step_index": 0, "message": "Workflow must contain at least one step"}]

    issues: list[dict[str, Any]] = []
    parsed_steps: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_steps):
        if not isinstance(item, dict):
            issues.append({"step_index": idx, "message": f"Step {idx + 1} must be an object"})
            continue
        try:
            step_norm = normalize_steps([item], check_links=False)[0]
            parsed_steps.append(step_norm)
        except Exception as exc:
            issues.append({"step_index": idx, "message": str(exc)})

    if len(parsed_steps) == len(raw_steps):
        try:
            parsed_steps = normalize_steps(raw_steps)
        except ValueError as exc:
            return [], [
                {
                    "step_index": next(
                        (
                            i
                            for i, s in enumerate(parsed_steps)
                            if str(exc).startswith(s["name"] + ":")
                        ),
                        0,
                    ),
                    "message": str(exc),
                }
            ]
        for idx, s in enumerate(parsed_steps):
            for r_idx, rule in enumerate(s.get("routes") or []):
                act = rule.get("action")
                if act == "goto":
                    try:
                        resolve_route_target(rule.get("target") or "", parsed_steps)
                    except Exception as exc:
                        issues.append(
                            {
                                "step_index": idx,
                                "message": f"Route {r_idx + 1} target error: {exc}",
                            }
                        )
                elif act == "workflow":
                    target_wf = str(rule.get("target") or "").strip()
                    if valid_workflow_slugs is not None and target_wf not in valid_workflow_slugs:
                        issues.append(
                            {
                                "step_index": idx,
                                "message": (
                                    f"Route {r_idx + 1} target error: "
                                    f"Unknown target workflow {target_wf!r}"
                                ),
                            }
                        )
    return parsed_steps, issues


def _simulate(
    step: WorkflowStep,
    steps: list[WorkflowStep],
    text: str,
    inputs: dict[str, str],
    values: dict[str, str],
) -> tuple[str, dict[str, str]]:
    if step.runner == "condition":
        return text, inputs
    if step.join:
        output, joined, _ = join_result(join_targets(steps, step))
        return output, joined
    if step.runner == "wait":
        return text, {}
    if step.runner == "send":
        return text, {"message_id": values.get("message_id") or "preview"}
    if step.runner == "shell":
        stdout = step.output_text or values.get("stdout") or f"[Simulated output of {step.name}]"
        return stdout, {
            "exit_code": values.get("exit_code") or "0",
            "stdout": stdout,
            "stderr": values.get("stderr", ""),
        }
    if step.runner == "decision":
        suffix = {"noul": "_prob", "choice": "_conf", "score": "_norm"}
        keys = [k for name, q in step.decisions.items() for k in (name, name + suffix[q["type"]])]
    else:
        keys = list(step.outputs)
    return step.output_text or f"[Simulated output of {step.name}]", {
        key: values[key] for key in keys if key in values
    }


def _failure(step: WorkflowStep, values: dict[str, str], rendered_prompt: str | None = None) -> str:
    if rendered_prompt is not None and not rendered_prompt.strip():
        if step.runner == "send":
            return "The rendered Vigil message is empty"
        if step.runner == "shell":
            return "The rendered shell command is empty"
    if step.settings.get("allow_failure"):
        return ""
    if step.runner == "shell" and values["exit_code"] != "0":
        return f"Shell command exits with code {values['exit_code']}"
    if step.join and values["failed_steps"]:
        return f"Background steps failed: {values['failed_steps']}"
    return ""


def _trace_workflow(
    *,
    ev: StoredEvent,
    parsed_steps: list[dict[str, Any]],
    db_path: Path,
    max_turns: int,
    sample_vars: dict[str, str],
    sample_outputs: dict[str, Any],
    steering: str,
    store: Store | None = None,
) -> dict[str, Any]:
    """Dry-run an entire workflow from step 0 up to `max_turns` without calling models."""
    merged_vars = {k: v for k, v in sample_vars.items() if not k.startswith("step[")}
    outputs_by_idx: dict[int, str] = {}
    vars_by_idx: dict[int, dict[str, str]] = {}
    statuses_by_idx: dict[int, str] = {i: "pending" for i in range(len(parsed_steps))}
    errors_by_idx: dict[int, str] = {}
    trace: list[dict[str, Any]] = []

    idx = 0
    turns = 0
    cur_steering = steering
    final_status = "completed"

    final_event_status = ""
    final_output = ""
    truncated = False

    while 0 <= idx < len(parsed_steps) and turns < max_turns:
        turns += 1
        step_records = _make_step_records(
            parsed_steps,
            up_to_done=0,
            sample_vars=merged_vars,
            sample_outputs=sample_outputs,
        )
        live_records = [
            replace(
                rec,
                status=statuses_by_idx[i],
                output_text=outputs_by_idx.get(i, rec.output_text if i == idx else ""),
                vars=vars_by_idx.get(i, {}),
                error=errors_by_idx.get(i) or None,
            )
            for i, rec in enumerate(step_records)
        ]

        fake_run = WorkflowRun(
            id=0,
            event_id=ev.id,
            workflow_slug="preview",
            workflow_label="Preview",
            status="running",
            current_step=idx,
            total_turns=turns,
            max_turns=max_turns,
            vars=dict(merged_vars),
            route_log=[],
            final_output="",
            error=None,
            created_at=ev.fetched_at,
            updated_at=ev.fetched_at,
            finished_at=None,
            steps=live_records,
        )

        target_step = live_records[idx]
        sample_handoff = (
            db_path.parent / "runs" / "run-preview" / f"step-{idx + 1}-t{turns}.json"
            if target_step.runner == "agent" and target_step.outputs
            else None
        )
        rendered_prompt, inputs = render_step_input(
            event=ev,
            run=fake_run,
            step=target_step,
            steering=cur_steering,
            result_file=sample_handoff,
            store=store,
        )

        step_output, step_vars = _simulate(
            target_step,
            live_records,
            rendered_prompt,
            inputs,
            _sample_values(target_step.step_id, sample_vars),
        )
        failure = _failure(target_step, step_vars, rendered_prompt)
        if not target_step.background:
            merged_vars.update(step_vars)
        outputs_by_idx[idx] = step_output
        vars_by_idx[idx] = step_vars
        statuses_by_idx[idx] = "failed" if failure else "done"
        errors_by_idx[idx] = failure

        route_ctx, _ = build_run_context(
            event=ev,
            run=fake_run,
            up_to_step=idx + 1,
            steering=cur_steering,
            result_file=str(sample_handoff) if sample_handoff else "",
            current_step_override={
                "step_index": idx,
                "output_text": step_output,
                "vars": step_vars,
                "status": "done",
            },
            run_vars_override=merged_vars,
            store=store,
        )

        matched_info: dict[str, Any] | None = None
        next_idx = idx + 1
        next_steering = ""
        stop_reason: str | None = None
        trace_action = "next" if idx + 1 < len(parsed_steps) else "complete"
        trace_when = ""
        trace_target = ""
        trace_target_label = ""
        trace_fb = ""
        trace_out = ""
        trace_ev_status = ""
        wait_secs = (
            int(target_step.settings.get("seconds", 0)) if target_step.runner == "wait" else 0
        )
        wait_refresh = (
            bool(target_step.settings.get("refresh_context", False))
            if target_step.runner == "wait"
            else False
        )
        if wait_secs > 0:
            trace_note = (
                f"Waits {wait_secs}s and refreshes context before continuing"
                if wait_refresh
                else f"Waits {wait_secs}s before continuing"
            )
        elif wait_refresh:
            trace_note = "Refreshes conversation context on resume"
        else:
            trace_note = ""

        if target_step.join:
            names = ", ".join(s.name for s in join_targets(live_records, target_step))
            trace_note = f"Wait for {names}" if names else "No outstanding steps"
        if target_step.background and idx + 1 < len(parsed_steps) and turns < max_turns:
            trace_note = "Start in background and continue immediately"
            if failure:
                trace_note += f" · {failure}"
        elif failure:
            stop_reason = "failed"
            trace_action = "failed"
            trace_ev_status = final_event_status = "failed"
            trace_note = failure
        elif target_step.needs_review:
            matched_info = {"action": "pause", "when": "review", "target": ""}
            stop_reason = "waiting_review"
            trace_action = "pause"
            trace_when = "review"
            trace_ev_status = "review"
            final_event_status = "review"
        else:
            matched = match_route(target_step.routes, route_ctx) if target_step.routes else None
            if matched is not None:
                act = str(matched.get("action") or "next")
                fb = str(matched.get("feedback") or "")
                out_tpl = str(matched.get("output") or "")
                rendered_fb = render_jinja_template(fb, route_ctx).strip() if fb else ""
                rendered_out = render_jinja_template(out_tpl, route_ctx).strip() if out_tpl else ""
                ev_st = str(matched.get("event_status") or "")
                matched_info = {
                    "when": matched.get("when") or "always",
                    "action": act,
                    "target": matched.get("target") or "",
                    "event_status": ev_st or None,
                    "rendered_feedback": rendered_fb,
                    "rendered_output": rendered_out,
                }
                trace_action = act
                trace_when = str(matched.get("when") or "always")
                trace_target = str(matched.get("target") or "")
                trace_fb = rendered_fb
                trace_out = rendered_out
                trace_ev_status = ev_st
                if act == "pause":
                    stop_reason = "waiting_review"
                    final_event_status = ev_st or "review"
                elif act == "exit":
                    stop_reason = "exited_early"
                    final_event_status = ev_st or "done"
                    final_output = rendered_out or step_output
                elif act == "workflow":
                    stop_reason = f"workflow:{trace_target}"
                    trace_target_label = trace_target
                    if ev_st:
                        final_event_status = ev_st
                elif act == "goto":
                    next_idx = resolve_route_target(matched["target"], parsed_steps)
                    trace_target_label = parsed_steps[next_idx]["name"]
                    next_steering = rendered_fb

        if (stop_reason or next_idx >= len(parsed_steps) or next_idx <= idx) and not failure:
            pending = outstanding_steps(live_records, idx)
            failed = [
                s.name
                for s in pending.values()
                if s.status == "failed"
                and not ("*" in target_step.join or s.step_id in target_step.join)
            ]
            if failed:
                stop_reason = trace_action = final_event_status = trace_ev_status = "failed"
                trace_note = "Background steps failed: " + ", ".join(failed)

        questions_payload = (
            build_decision_questions_payload(target_step.decisions)
            if target_step.runner == "decision" and target_step.decisions
            else None
        )
        trace.append(
            {
                "turn": turns,
                "step_index": idx,
                "step_id": target_step.step_id,
                "step_name": target_step.name,
                "runner": target_step.runner,
                "mapped": inputs if target_step.runner == "condition" else {},
                "inputs": inputs if target_step.runner != "condition" else {},
                "joined_output": step_output if target_step.join else None,
                "rendered_prompt": rendered_prompt,
                "questions_payload": questions_payload,
                "matched_route": matched_info,
                "action": trace_action,
                "when": trace_when,
                "target": trace_target,
                "target_label": trace_target_label,
                "rendered_feedback": trace_fb,
                "rendered_output": trace_out,
                "event_status": trace_ev_status,
                "note": trace_note,
                "wait_seconds": wait_secs,
            }
        )

        if stop_reason is not None:
            final_status = stop_reason
            break
        if next_idx >= len(parsed_steps):
            final_status = "completed"
            final_event_status = "done"
            final_output = step_output
            break
        if next_idx > idx + 1:
            for skipped in range(idx + 1, next_idx):
                statuses_by_idx[skipped] = "skipped"
        idx = next_idx
        cur_steering = next_steering
    else:
        if turns >= max_turns:
            final_status = "turn_limit_reached"
            truncated = True

    return {
        "valid": True,
        "issues": [],
        "mode": "workflow",
        "final_status": final_status,
        "final_event_status": final_event_status,
        "final_output": final_output,
        "turns": turns,
        "vars": merged_vars,
        "truncated": truncated,
        "trace": trace,
    }


def preview_workflow(
    *,
    body: dict[str, Any],
    db_path: Path,
    valid_workflow_slugs: set[str] | None = None,
) -> dict[str, Any]:
    """Validate a workflow draft and preview either a single step or full workflow trace."""
    parsed_steps, issues = _validate_draft(
        body.get("steps"),
        valid_workflow_slugs=valid_workflow_slugs,
    )
    if issues:
        return {
            "valid": False,
            "issues": issues,
            "rendered_prompt": "",
            "matched_route": None,
            "trace": [],
        }

    ev = _resolve_preview_event(body, db_path)
    max_turns = max(1, int(body.get("max_turns", 12)))
    steering = str(body.get("steering") or "")
    raw_vars = body.get("sample_vars") or {}
    sample_vars = (
        {str(k): str(v) for k, v in raw_vars.items()} if isinstance(raw_vars, dict) else {}
    )
    raw_prev_outputs = body.get("sample_outputs") or {}

    with Store(db_path) as store:
        active_store: Store | None = store if ev.id > 0 else None
        if str(body.get("mode") or "step").lower() == "workflow":
            return _trace_workflow(
                ev=ev,
                parsed_steps=parsed_steps,
                db_path=db_path,
                max_turns=max_turns,
                sample_vars=sample_vars,
                sample_outputs=raw_prev_outputs if isinstance(raw_prev_outputs, dict) else {},
                steering=steering,
                store=active_store,
            )

        step_index = max(0, min(len(parsed_steps) - 1, int(body.get("step_index", 0))))
        step_records = _make_step_records(
            parsed_steps,
            up_to_done=step_index,
            sample_vars=sample_vars,
            sample_outputs=raw_prev_outputs if isinstance(raw_prev_outputs, dict) else {},
        )
        for earlier in step_records[:step_index]:
            if earlier.join:
                sample_vars.update(earlier.vars)
        sample_vars_for_step = _sample_values(step_records[step_index].step_id, sample_vars)
        sample_vars = {k: v for k, v in sample_vars.items() if not k.startswith("step[")}
        fake_run = WorkflowRun(
            id=0,
            event_id=ev.id,
            workflow_slug="preview",
            workflow_label="Preview",
            status="running",
            current_step=step_index,
            total_turns=step_index + 1,
            max_turns=max_turns,
            vars=sample_vars,
            route_log=[],
            final_output="",
            error=None,
            created_at=ev.fetched_at,
            updated_at=ev.fetched_at,
            finished_at=None,
            steps=step_records,
        )

        target_step = step_records[step_index]
        sample_handoff = (
            db_path.parent / "runs" / "run-preview" / f"step-{step_index + 1}-t1.json"
            if target_step.runner == "agent" and target_step.outputs
            else None
        )
        rendered_prompt, inputs = render_step_input(
            event=ev,
            run=fake_run,
            step=target_step,
            steering=steering,
            result_file=sample_handoff,
            store=active_store,
        )
        questions_payload = (
            build_decision_questions_payload(target_step.decisions)
            if target_step.runner == "decision" and target_step.decisions
            else None
        )

        step_output, step_vars = _simulate(
            target_step,
            step_records,
            rendered_prompt,
            inputs,
            sample_vars_for_step,
        )
        failure = _failure(target_step, step_vars, rendered_prompt)
        sample_vars.update(step_vars)

        matched_route: dict[str, Any] | None = None
        reviewed = bool(body.get("reviewed"))
        if failure:
            return {
                "valid": True,
                "mode": "step",
                "issues": [],
                "failure": failure,
                "rendered_prompt": rendered_prompt,
                "joined_output": step_output if target_step.join else None,
                "inputs": inputs,
            }
        if not reviewed and target_step.needs_review:
            matched_route = {"action": "pause", "when": "review"}
        elif target_step.routes:
            route_ctx, _ = build_run_context(
                event=ev,
                run=fake_run,
                up_to_step=step_index + 1,
                steering=steering,
                result_file=str(sample_handoff) if sample_handoff else "",
                current_step_override={
                    "step_index": step_index,
                    "output_text": step_output,
                    "vars": step_vars,
                    "status": "done",
                },
                run_vars_override=sample_vars,
                store=active_store,
            )
            matched = match_route(target_step.routes, route_ctx)
            if matched is not None and not (reviewed and matched["action"] == "pause"):
                fb = str(matched.get("feedback") or "")
                out_tpl = str(matched.get("output") or "")
                matched_route = {
                    "when": matched.get("when") or "always",
                    "action": matched.get("action"),
                    "target": matched.get("target") or "",
                    "event_status": matched.get("event_status"),
                    "rendered_feedback": render_jinja_template(fb, route_ctx) if fb else "",
                    "rendered_output": render_jinja_template(out_tpl, route_ctx) if out_tpl else "",
                }

    return {
        "valid": True,
        "issues": [],
        "mode": "step",
        "rendered_prompt": rendered_prompt,
        "joined_output": step_output if target_step.join else None,
        "questions_payload": questions_payload,
        "mapped": inputs if target_step.runner == "condition" else {},
        "inputs": inputs if target_step.runner != "condition" else {},
        "matched_route": matched_route,
    }
