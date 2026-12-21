"""Unified workflow execution engine, live SSE event bus, and background poller."""

from __future__ import annotations

import contextlib
import queue
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from functools import partial
from pathlib import Path
from typing import Any

from conclave import HARNESSES
from conclave import state as conclave_state

from vigil.activity import child_transcript
from vigil.catalog import require_harness
from vigil.config import AppConfig, load_config
from vigil.decisions import call_decision_model
from vigil.messages import send_message
from vigil.parallel import BackgroundSteps, StepFailure, outstanding_steps
from vigil.shell import run_shell
from vigil.sources import POLLERS, format_event_context
from vigil.store import Store, StoredEvent, WorkflowRun, WorkflowStep
from vigil.timeutil import format_iso_utc, parse_iso, utc_now, utc_now_iso
from vigil.workflow_spec import (
    build_decision_questions_payload,
    build_handoff_repair_prompt,
    build_template_context,
    extract_decision_vars,
    map_fields,
    match_route,
    render_handoff_contract,
    render_jinja_template,
    resolve_route_target,
    template_undeclared_vars,
    validate_handoff_file,
    validate_output_values,
)

DecisionCaller = Callable[..., dict[str, Any]]
ProgressCallback = Callable[[str], None]
ActivityCallback = Callable[[dict[str, Any]], None]

StepExecutor = Callable[
    [
        WorkflowRun,
        WorkflowStep,
        str,
        threading.Event,
        ProgressCallback,
        Store,
        Path | None,
    ],
    str,
]


class EventBus:
    """Thread-safe pub/sub fan-out for SSE dashboard updates."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: set[queue.Queue[tuple[str, dict[str, Any]]]] = set()

    def subscribe(self) -> queue.Queue[tuple[str, dict[str, Any]]]:
        q: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue(maxsize=256)
        with self._lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: queue.Queue[tuple[str, dict[str, Any]]]) -> None:
        with self._lock:
            self._subscribers.discard(q)

    def publish(self, event_type: str, payload: dict[str, Any]) -> None:
        with self._lock:
            subs = list(self._subscribers)
        for q in subs:
            try:
                q.put_nowait((event_type, payload))
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait((event_type, payload))
                except (queue.Empty, queue.Full):
                    pass


def handoff_file_path(db_path: Path, run_id: int, step_index: int, turn_hint: int) -> Path:
    """Compute a deterministic handoff file path under `<data_dir>/runs/` outside target repos."""
    return db_path.parent / "runs" / f"run-{run_id}" / f"step-{step_index + 1}-t{turn_hint}.json"


def build_run_context(
    *,
    event: StoredEvent,
    run: WorkflowRun,
    up_to_step: int,
    steering: str = "",
    result_file: str = "",
    current_step_override: dict[str, Any] | None = None,
    run_vars_override: dict[str, str] | None = None,
    store: Store | None = None,
) -> tuple[dict[str, Any], set[str]]:
    """Build Jinja2 context and record which variable names belong to prior steps."""
    prior_events = (
        store.list_conversation_history(
            event.source,
            event.conversation_key,
            before_event_id=event.id,
            limit=6,
        )
        if store is not None and event.id > 0 and event.conversation_key
        else []
    )
    prior_runs = [
        {
            "event_id": item["id"],
            "title": item["title"],
            "occurred_at": item["occurred_at"],
            **item["latest_run"],
        }
        for item in prior_events
        if item.get("latest_run")
    ]
    event_context = format_event_context(event, max_chars=24000, prior_events=prior_events)

    steps_data: list[dict[str, Any]] = []
    prior_outputs: list[str] = []
    prev_output = event_context
    prior_var_names: set[str] = set()

    outstanding = outstanding_steps(
        run.steps,
        up_to_step,
        current_step_override["step_index"] if current_step_override else None,
    )
    for s in run.steps:
        if s.step_id in outstanding:
            s_out, s_vars, s_status = "", {}, "running"
        elif (
            current_step_override is not None
            and s.step_index == current_step_override["step_index"]
        ):
            s_out = str(current_step_override.get("output_text") or "")
            s_vars = dict(current_step_override.get("vars") or {})
            s_status = str(current_step_override.get("status") or s.status)
        else:
            s_out = s.output_text
            s_vars = dict(s.vars)
            s_status = s.status

        entry = {
            "id": s.step_id,
            "index": s.step_index + 1,
            "name": s.name,
            "status": s_status,
            "output": s_out,
            "vars": s_vars,
        }
        steps_data.append(entry)

        if (
            not s.background
            and s.step_index < up_to_step
            and s_status in ("done", "waiting_review")
        ):
            if s_out.strip():
                prior_outputs.append(f"## Step {s.step_index + 1}: {s.name}\n{s_out}")
            prev_output = s_out
            prior_var_names.update(s_vars.keys())

    step_outputs = "\n\n".join(prior_outputs) if prior_outputs else event_context
    merged_vars = dict(run_vars_override if run_vars_override is not None else run.vars)
    prior_var_names.update(merged_vars.keys())

    raw_messages = event.payload.get("messages")
    raw_history = event.payload.get("history")
    ctx = build_template_context(
        event_data={
            "id": event.id,
            "external_id": event.external_id,
            "title": event.title,
            "url": event.url,
            "source": event.source,
            "event_type": event.event_type,
            "payload": event.payload,
            "author": event.author,
            "occurred_at": event.occurred_at,
            "conversation_key": event.conversation_key,
            "messages": raw_messages if isinstance(raw_messages, list) else [],
            "history": raw_history if isinstance(raw_history, list) else [],
        },
        event_context=event_context,
        prev_output=prev_output,
        step_outputs=step_outputs,
        steps_data=steps_data,
        run_vars=merged_vars,
        steering=steering.strip(),
        result_file=result_file,
        total_turns=run.total_turns,
        max_turns=run.max_turns,
        conversation_data={
            "key": event.conversation_key,
            "prior_events": prior_events,
            "prior_runs": prior_runs,
        },
    )
    poller = POLLERS.get(event.source)
    ctx["event_message"] = (
        render_jinja_template(poller.default_message_template(), ctx) if poller else event.title
    )
    return ctx, prior_var_names


def render_step_input(
    *,
    event: StoredEvent,
    run: WorkflowRun,
    step: WorkflowStep,
    steering: str = "",
    result_file: Path | None = None,
    store: Store | None = None,
) -> tuple[str, dict[str, str]]:
    result_str = str(result_file) if result_file is not None else ""
    ctx, prior_var_names = build_run_context(
        event=event,
        run=run,
        up_to_step=step.step_index,
        steering=steering,
        result_file=result_str,
        store=store,
    )

    if step.runner == "condition":
        return str(ctx["prev_output"]), map_fields(step.settings, ctx)
    if step.runner == "wait":
        return str(ctx["prev_output"]), {}
    if step.runner in ("shell", "send"):
        field = "stdin" if step.runner == "shell" else "thread"
        ctx["_shell"] = step.settings.get("shell")
        text = render_jinja_template(step.prompt_template, ctx)
        extra = render_jinja_template(step.settings.get(field, ""), ctx)
        return text, {field: extra}
    template = step.prompt_template.strip()
    if not template:
        template = "{{ event_context }}" if step.step_index == 0 else "{{ prev_output }}"

    referenced = template_undeclared_vars(template)
    rendered = render_jinja_template(template, ctx).strip()

    has_previous = any(
        not s.background and s.status == "done" for s in run.steps[: step.step_index]
    )
    if not has_previous and not (
        {"event_context", "event_message", "event", "prev_output"} & referenced
    ):
        rendered = f"{rendered}\n\n{ctx['event_context']}"
    elif has_previous and not (
        (
            {"event_message", "prev_output", "step_outputs", "steps", "step", "vars"}
            | prior_var_names
        )
        & referenced
    ):
        rendered = f"{rendered}\n\nPrevious step output:\n{ctx['prev_output']}"

    if steering.strip() and "steering" not in referenced:
        rendered = f"{rendered}\n\n<user_steering>\n{steering.strip()}\n</user_steering>"

    if step.instructions.strip():
        rendered = f"<instructions>\n{step.instructions.strip()}\n</instructions>\n\n{rendered}"

    if result_file is not None and step.runner == "agent" and step.outputs:
        contract = render_handoff_contract(result_file, step.outputs)
        if contract:
            rendered = f"{rendered}\n\n{contract}"

    return rendered, {}


def build_resume_turn_message(
    *,
    step: WorkflowStep,
    feedback: str,
    result_file: Path | None = None,
) -> str:
    """Build follow-up turn prompt when resuming a step's existing `conclave` session."""
    parts: list[str] = []
    if step.instructions.strip():
        parts.append(f"<instructions>\n{step.instructions.strip()}\n</instructions>")
    if feedback.strip():
        parts.append(feedback.strip())
    else:
        parts.append("Review your previous output and improve or clarify it.")
    if result_file is not None and step.outputs:
        parts.append(render_handoff_contract(result_file, step.outputs))
    return "\n\n".join(parts)


def _run_decision_step(
    step: WorkflowStep,
    prompt: str,
    config: AppConfig,
    caller: DecisionCaller | None,
    cancel: threading.Event | None = None,
    progress: ProgressCallback | None = None,
) -> tuple[dict[str, str], str]:
    if not step.decisions:
        raise ValueError(f"{step.name} needs at least one decision question")
    questions = build_decision_questions_payload(step.decisions)
    profile = str(step.settings.get("profile") or "").strip()
    if caller is not None:
        result = caller(
            input_text=prompt,
            questions=questions,
            config=config,
            profile=profile,
            model=step.model,
        )
    else:
        if not profile:
            raise ValueError(f"{step.name}: choose a decision model first")
        result = call_decision_model(
            input_text=prompt,
            questions=questions,
            config=config,
            profile=profile,
            model=step.model,
            cancel=cancel,
            progress=progress,
        )
    return extract_decision_vars(step.decisions, result["answers"])


def run_agent_step_turn(
    run: WorkflowRun,
    step: WorkflowStep,
    message: str,
    cancel_event: threading.Event,
    on_progress: ProgressCallback,
    store: Store,
    default_cwd: Path | None,
    on_activity: ActivityCallback | None = None,
) -> str:
    """Spawn or resume an agent step via `conclave.state` and stream transcript updates."""
    if step.harness not in HARNESSES:
        known = ", ".join(sorted(HARNESSES))
        raise ValueError(f"Unknown conclave harness {step.harness!r} (expected one of: {known})")

    cwd_path = Path(step.cwd).expanduser() if step.cwd else (default_cwd or Path.cwd())
    if not cwd_path.is_dir():
        raise ValueError(f"Working directory not found for {step.name}: {cwd_path}")
    cwd = str(cwd_path.resolve())

    if step.conclave_child_id:
        existing = conclave_state.child(step.conclave_child_id)
        if existing is None:
            raise RuntimeError(
                f"Saved conclave child {step.conclave_child_id!r} no longer exists on disk"
            )
        child = existing
    else:
        child = conclave_state.create(
            harness=step.harness,
            cwd=cwd,
            name=f"vigil-r{run.id}-s{step.step_index + 1}",
            model=step.model,
            effort=step.effort,
            extra=list(step.extra),
            parent="",
        )
        store.set_step_child(run.id, step.step_index, child.id)

    on_progress(f"Connected to {child.id}")
    last_push = 0.0
    last_sig: tuple[int, str, str] = (-1, "", "")

    def push_activity(*, force: bool = False) -> None:
        nonlocal last_push, last_sig
        if on_activity is None:
            return
        now = time.monotonic()
        if not force and now - last_push < 0.6:
            return
        last_push = now
        transcript = child_transcript(child.id)
        entries = transcript["entries"]
        tail_status = str(entries[-1].get("status", "")) if entries else ""
        sig = (len(entries), tail_status, str(transcript["meta"].get("activity", "")))
        if force or sig != last_sig:
            last_sig = sig
            on_activity(transcript)

    with conclave_state.attached(child):
        turn = conclave_state.start_turn(child, message)
        while True:
            if cancel_event.is_set():
                conclave_state.cancel(child)
                push_activity(force=True)
                raise InterruptedError("Workflow stopped by user")
            conclave_state.reconcile(child)
            push_activity()
            claimed = conclave_state.claim_next(child)
            if claimed is not None:
                push_activity(force=True)
                result = claimed.result
                status = str(result.get("status") or "failed")
                text = str(result.get("text") or "")
                if status != "done":
                    raise RuntimeError(f"conclave turn {status} (id={child.id}): {text[:400]}")
                return text
            if turn.finished:
                push_activity(force=True)
                result = turn.result
                status = str(result.get("status") or "failed")
                text = str(result.get("text") or "")
                if status != "done":
                    raise RuntimeError(f"conclave turn {status} (id={child.id}): {text[:400]}")
                return text
            time.sleep(0.3)


@dataclass
class _ActiveExecution:
    cancel_event: threading.Event
    thread: threading.Thread
    finishing: bool = False


class WorkflowEngine:
    """Orchestrates concurrent interactive and autonomous multi-step workflow runs."""

    def __init__(
        self,
        *,
        db_path: Path,
        event_bus: EventBus,
        config_path: Path | None = None,
        default_cwd: Path | None = None,
        step_executor: StepExecutor | None = None,
        decision_caller: DecisionCaller | None = None,
        on_slot_free: Callable[[], None] | None = None,
    ) -> None:
        self._db_path = db_path
        self._bus = event_bus
        self._config_path = config_path
        self._default_cwd = default_cwd
        self._step_executor = step_executor
        self._decision_caller = decision_caller
        self._on_slot_free = on_slot_free
        self._lock = threading.Lock()
        self._active: dict[int, _ActiveExecution] = {}

    def set_on_slot_free(self, callback: Callable[[], None] | None) -> None:
        """Register a callback invoked whenever a run releases a concurrency slot."""
        self._on_slot_free = callback

    def _notify_slot_free(self) -> None:
        if self._on_slot_free is not None:
            with contextlib.suppress(Exception):
                self._on_slot_free()

    def recover_on_startup(self) -> tuple[list[int], list[int]]:
        """Recover interrupted runs & orphaned event claims after restart.

        Durable delay `wait` steps resume their countdown; other interrupted runs fail cleanly.
        Returns `(failed_run_ids, resumed_wait_run_ids)`.
        """
        with Store(self._db_path) as store:
            failed_ids, resumable_waits = store.recover_interrupted_runs()
            recovered_events = store.recover_interrupted_events()
        for run_id in failed_ids:
            self._publish_run(run_id)
        resumed_ids: list[int] = []
        for run_id, step_idx in resumable_waits:
            resumed_ids.append(run_id)
            self._launch_worker(
                run_id,
                start_step=step_idx,
                steering="",
                resuming_wait=True,
            )
            self._publish_run(run_id)
        if recovered_events or failed_ids:
            self._bus.publish("events_updated", {})
        return failed_ids, resumed_ids

    def start_run(
        self,
        *,
        event_id: int,
        workflow_slug: str,
        workflow_label: str,
        steps: list[dict[str, Any]],
        max_turns: int = 12,
        initial_vars: dict[str, str] | None = None,
        initial_steering: str = "",
        chain_depth: int = 0,
    ) -> WorkflowRun:
        with Store(self._db_path) as store:
            if store.get_event(event_id) is None:
                raise LookupError(f"Event #{event_id} not found")
            run = store.create_run(
                event_id,
                workflow_slug,
                workflow_label,
                steps,
                max_turns=max_turns,
                initial_vars=initial_vars,
                claim_event=chain_depth == 0,
            )
        self._launch_worker(
            run.id,
            start_step=0,
            steering=initial_steering,
            chain_depth=chain_depth,
        )
        self._bus.publish("events_updated", {"event_id": event_id})
        self._publish_run(run.id)
        return run

    def start_workflow_by_slug(
        self,
        *,
        event_id: int,
        workflow_slug: str,
        initial_vars: dict[str, str] | None = None,
        initial_steering: str = "",
        chain_depth: int = 0,
    ) -> WorkflowRun:
        """Resolve a saved workflow by slug and start it asynchronously."""
        with Store(self._db_path) as store:
            wf = store.get_workflow(workflow_slug.strip())
            if wf is None:
                raise ValueError(f"Unknown workflow {workflow_slug!r}")
            if store.get_event(event_id) is None:
                raise LookupError(f"Event #{event_id} not found")
        prepared_steps: list[dict[str, Any]] = []
        for s in wf.steps:
            copy_step = dict(s)
            if not copy_step.get("cwd") and wf.cwd:
                copy_step["cwd"] = wf.cwd
            prepared_steps.append(copy_step)
        return self.start_run(
            event_id=event_id,
            workflow_slug=wf.slug,
            workflow_label=wf.label,
            steps=prepared_steps,
            max_turns=wf.max_turns,
            initial_vars=initial_vars,
            initial_steering=initial_steering,
            chain_depth=chain_depth,
        )

    def continue_run(self, run_id: int, *, steering: str = "") -> WorkflowRun:
        with self._lock:
            active = self._active.get(run_id)
            if active is not None and not active.finishing:
                raise RuntimeError(f"Run #{run_id} is currently running")
        if active is not None:
            active.thread.join(timeout=2.0)

        with Store(self._db_path) as store:
            run = store.get_run(run_id)
            if run is None:
                raise LookupError(f"Run #{run_id} not found")
            if run.status != "waiting_review":
                raise ValueError(
                    f"Run #{run_id} is in state {run.status!r} and cannot be continued"
                )
            cur_idx = run.current_step
            next_idx = cur_idx + 1
            cur_step = run.steps[cur_idx]
            if cur_step.outputs and cur_step.error:
                raise ValueError("Provide valid output values or retry this step before continuing")
            reroute = bool(cur_step.routes)
            if reroute:
                next_idx = cur_idx
            last = next_idx >= len(run.steps)
            store.finish_step(
                run_id,
                cur_idx,
                step_status="done",
                run_status="completed" if last else "running",
                next_step=cur_idx if last else next_idx,
                output_text=cur_step.output_text,
                finished=last,
                final_output=cur_step.output_text if last else "",
            )
            store.set_event_status(run.event_id, "done" if last else "in_progress")
            updated = store.get_run(run_id)
            assert updated is not None

        if not last:
            self._launch_worker(run_id, start_step=next_idx, steering=steering, reviewed=reroute)
        self._bus.publish("events_updated", {"event_id": updated.event_id})
        self._publish_run(run_id)
        if last:
            self._notify_slot_free()
        return updated

    def pause_after_current(self, run_id: int) -> WorkflowRun:
        with Store(self._db_path) as store:
            run = store.get_run(run_id)
            if run is None:
                raise LookupError(f"Run #{run_id} not found")
            if run.status != "running":
                raise ValueError(f"Run #{run_id} is not running (status={run.status!r})")
            store.set_step_pause_after(run_id, run.current_step, True)
            updated = store.get_run(run_id)
            assert updated is not None
        self._publish_run(run_id)
        return updated

    def set_step_vars_manual(
        self,
        run_id: int,
        *,
        step_index: int,
        variables: dict[str, str],
    ) -> WorkflowRun:
        with Store(self._db_path) as store:
            current = store.get_run(run_id)
            if current is None or not 0 <= step_index < len(current.steps):
                raise LookupError("Run or step not found")
            if current.status == "running":
                raise ValueError("Pause the run before editing outputs")
            spec = current.steps[step_index].outputs
            if spec:
                values, error = validate_output_values(variables, spec)
                if values is None:
                    raise ValueError(error)
                variables = {**variables, **values}
            run = store.update_step_vars_manual(run_id, step_index, variables)
            if run is None:
                raise LookupError(f"Run #{run_id} not found")
        self._publish_run(run_id)
        return run

    def goto_step(
        self,
        run_id: int,
        *,
        step_index: int,
        feedback: str = "",
        resume_session: bool = True,
        step_overrides: dict[str, Any] | None = None,
    ) -> WorkflowRun:
        self._stop_active_worker(run_id)
        with Store(self._db_path) as store:
            run = store.get_run(run_id)
            if run is None:
                raise LookupError(f"Run #{run_id} not found")
            if step_index < 0 or step_index >= len(run.steps):
                raise ValueError(
                    f"Invalid step_index {step_index} for run with {len(run.steps)} steps"
                )
            target = run.steps[step_index]
            clear_child = not resume_session
            if step_overrides:
                for key in ("harness", "model", "effort", "cwd"):
                    if key in step_overrides and step_overrides[key] != getattr(target, key):
                        clear_child = True
                        break
            store.cancel_running_steps(run_id)
            updated = store.rewind_run_to_step(
                run_id,
                step_index,
                feedback=feedback,
                clear_child=clear_child,
                step_overrides=step_overrides,
            )
            store.set_event_status(updated.event_id, "in_progress")

        self._launch_worker(
            run_id,
            start_step=step_index,
            steering=feedback,
            resume_target=not clear_child and bool(target.conclave_child_id),
        )
        self._bus.publish("events_updated", {"event_id": updated.event_id})
        self._publish_run(run_id)
        return updated

    def exit_early(
        self,
        run_id: int,
        *,
        keep_output: bool = True,
        event_status: str | None = None,
    ) -> WorkflowRun:
        self._stop_active_worker(run_id)
        with Store(self._db_path) as store:
            run = store.get_run(run_id)
            if run is None:
                raise LookupError(f"Run #{run_id} not found")
            final_status = "exited_early" if keep_output else "cancelled"
            updated = store.exit_run_early(
                run_id,
                status=final_status,
                keep_output=keep_output,
            )
            assert updated is not None
            next_ev_status = event_status or ("done" if keep_output else "pending")
            store.set_event_status(updated.event_id, next_ev_status)
        self._bus.publish("events_updated", {"event_id": updated.event_id})
        self._publish_run(run_id)
        self._notify_slot_free()
        return updated

    def cancel_active_runs_for_event(self, event_id: int) -> list[int]:
        """Stop active workflow runs for `event_id` without altering event status."""
        with Store(self._db_path) as store:
            runs = [
                r for r in store.list_runs(event_id=event_id, limit=25) if r.status == "running"
            ]
        cancelled: list[int] = []
        for run in runs:
            self._stop_active_worker(run.id)
            with Store(self._db_path) as store:
                updated = store.exit_run_early(run.id, status="cancelled", keep_output=False)
            if updated is not None:
                cancelled.append(run.id)
                self._publish_run(run.id)
        if cancelled:
            self._notify_slot_free()
        return cancelled

    def shutdown(self) -> None:
        with self._lock:
            run_ids = list(self._active)
        for run_id in run_ids:
            self._stop_active_worker(run_id)

    def _stop_active_worker(self, run_id: int) -> None:
        with self._lock:
            active = self._active.get(run_id)
        if active is None:
            return
        active.cancel_event.set()
        with Store(self._db_path) as store:
            run = store.get_run(run_id)
            if run is not None:
                for step in run.steps:
                    if step.status == "running" and step.conclave_child_id:
                        existing = conclave_state.child(step.conclave_child_id)
                        if existing is not None:
                            conclave_state.cancel(existing)
        active.thread.join(timeout=5.0)

    def _launch_worker(
        self,
        run_id: int,
        *,
        start_step: int,
        steering: str,
        resume_target: bool = False,
        reviewed: bool = False,
        resuming_wait: bool = False,
        chain_depth: int = 0,
    ) -> None:
        cancel_event = threading.Event()
        thread = threading.Thread(
            target=self._worker_loop,
            args=(
                run_id,
                start_step,
                steering,
                resume_target,
                chain_depth,
                cancel_event,
                reviewed,
                resuming_wait,
            ),
            name=f"workflow-run-{run_id}",
            daemon=True,
        )
        with self._lock:
            self._active[run_id] = _ActiveExecution(cancel_event=cancel_event, thread=thread)
        thread.start()

    def _mark_finishing(self, run_id: int, cancel_event: threading.Event) -> None:
        with self._lock:
            current = self._active.get(run_id)
            if current is not None and current.cancel_event is cancel_event:
                current.finishing = True

    def _execute_agent_turn(
        self,
        run: WorkflowRun,
        step: WorkflowStep,
        message: str,
        cancel_event: threading.Event,
        on_progress: ProgressCallback,
        store: Store,
        on_activity: ActivityCallback,
    ) -> str:
        if self._step_executor is not None:
            return self._step_executor(
                run,
                step,
                message,
                cancel_event,
                on_progress,
                store,
                self._default_cwd,
            )
        require_harness(step.harness)
        return run_agent_step_turn(
            run,
            step,
            message,
            cancel_event,
            on_progress,
            store,
            self._default_cwd,
            on_activity=on_activity,
        )

    def _refresh_event_context(
        self,
        event_id: int,
        on_progress: ProgressCallback,
    ) -> str | None:
        with Store(self._db_path) as store:
            event = store.get_event(event_id)
        if event is None:
            return None
        poller = POLLERS.get(event.source)
        if poller is None:
            return None
        try:
            cfg = load_config(self._config_path)
            updated_payload = poller.hydrate_event(event, cfg)
        except Exception as exc:
            on_progress(f"Context refresh skipped: {exc}")
            return None
        if not isinstance(updated_payload, dict):
            return None
        with Store(self._db_path) as store:
            if not store.update_event_payload(event_id, updated_payload):
                return None
            refreshed = store.get_event(event_id)
            if refreshed is None:
                return None
            prior_events = (
                store.list_conversation_history(
                    refreshed.source,
                    refreshed.conversation_key,
                    before_event_id=refreshed.id,
                    limit=6,
                )
                if refreshed.conversation_key
                else []
            )
        self._bus.publish("events_updated", {"event_id": event_id})
        return format_event_context(refreshed, max_chars=24000, prior_events=prior_events)

    def _run_step_with_repairs(
        self,
        *,
        run_id: int,
        step_index: int,
        initial_message: str,
        inputs: dict[str, str],
        handoff_path: Path | None,
        cancel_event: threading.Event,
        resuming_wait: bool = False,
    ) -> tuple[str, dict[str, str], str | None]:

        def _on_progress(text: str) -> None:
            self._bus.publish(
                "step_progress",
                {"run_id": run_id, "step_index": step_index, "preview": text},
            )

        def _on_activity(transcript: dict[str, Any]) -> None:
            self._bus.publish(
                "step_activity",
                {"run_id": run_id, "step_index": step_index, "transcript": transcript},
            )

        wait_remaining: float | None = None
        wait_refresh = False
        wait_event_id = 0

        with Store(self._db_path) as store:
            latest_run = store.get_run(run_id)
            assert latest_run is not None
            latest_step = latest_run.steps[step_index]

            if latest_step.runner == "decision":
                vars_out, summary = _run_decision_step(
                    latest_step,
                    initial_message,
                    load_config(self._config_path),
                    self._decision_caller,
                    cancel_event,
                    _on_progress,
                )
                return summary, vars_out, None

            if latest_step.runner == "condition":
                return initial_message, inputs, None

            settings = latest_step.settings
            if latest_step.runner == "send":
                event = store.get_event(latest_run.event_id)
                assert event is not None
                if cancel_event.is_set():
                    raise InterruptedError("Message cancelled")
                _on_progress(f"Sending to {settings['host']}:{settings['port']}")
                message_id = send_message(
                    load_config(self._config_path),
                    settings,
                    initial_message,
                    inputs["thread"],
                    event,
                )
                return initial_message, {"message_id": message_id}, None

            if latest_step.runner == "shell":
                cwd = Path(latest_step.cwd).expanduser() if latest_step.cwd else self._default_cwd
                _on_progress(f"Running {settings['shell']}")
                result = run_shell(
                    settings, initial_message, inputs["stdin"], cwd or Path.cwd(), cancel_event
                )
                if result["exit_code"] != "0" and not settings["allow_failure"]:
                    raise StepFailure(
                        f"Shell command exited with code {result['exit_code']}", result
                    )
                return result["stdout"], result, None

            if latest_step.runner == "wait":
                seconds = int(latest_step.settings.get("seconds", 0))
                wait_refresh = bool(latest_step.settings.get("refresh_context", False))
                wait_event_id = latest_run.event_id
                if seconds > 0:
                    if resuming_wait and latest_step.resume_at:
                        target_dt = parse_iso(latest_step.resume_at)
                        wait_remaining = max(0.0, (target_dt - utc_now()).total_seconds())
                    else:
                        resume_iso = format_iso_utc(utc_now() + timedelta(seconds=seconds))
                        store.set_step_resume_at(run_id, step_index, resume_iso)
                        self._publish_run(run_id)
                        wait_remaining = float(seconds)
                else:
                    wait_remaining = 0.0
            else:
                output_text = self._execute_agent_turn(
                    latest_run,
                    latest_step,
                    initial_message,
                    cancel_event,
                    _on_progress,
                    store,
                    _on_activity,
                )

        if wait_remaining is not None:
            if wait_remaining > 0:
                _on_progress(f"Waiting {int(round(wait_remaining))}s")
                if cancel_event.wait(wait_remaining):
                    raise InterruptedError("Run cancelled")
            if wait_refresh and wait_event_id > 0:
                _on_progress("Refreshing conversation context")
                refreshed_text = self._refresh_event_context(wait_event_id, _on_progress)
                if refreshed_text is not None:
                    return refreshed_text, {}, None
            return initial_message, {}, None

        if handoff_path is None or not latest_step.outputs:
            return output_text, {}, None

        extracted, err = validate_handoff_file(handoff_path, latest_step.outputs)
        repairs_done = 0
        while extracted is None and repairs_done < latest_step.max_repair_turns:
            if cancel_event.is_set():
                raise InterruptedError("Workflow stopped by user")
            repairs_done += 1
            note = f"Repair turn {repairs_done}/{latest_step.max_repair_turns}: {err}"
            _on_progress(note)
            with Store(self._db_path) as store:
                store.increment_repair_turn(run_id, step_index, note=note)
                repaired_run = store.get_run(run_id)
                assert repaired_run is not None
                repaired_step = repaired_run.steps[step_index]
            self._publish_run(run_id)

            repair_msg = build_handoff_repair_prompt(
                handoff_path,
                err or "missing or invalid JSON",
                repaired_step.outputs,
            )
            with Store(self._db_path) as store:
                repaired_run = store.get_run(run_id)
                assert repaired_run is not None
                repaired_step = repaired_run.steps[step_index]
                output_text = self._execute_agent_turn(
                    repaired_run,
                    repaired_step,
                    repair_msg,
                    cancel_event,
                    _on_progress,
                    store,
                    _on_activity,
                )
            extracted, err = validate_handoff_file(handoff_path, repaired_step.outputs)

        if extracted is None:
            return output_text, {}, err or "handoff validation failed"
        return output_text, extracted, None

    def _worker_loop(
        self,
        run_id: int,
        start_step: int,
        initial_steering: str,
        resume_target: bool,
        chain_depth: int,
        cancel_event: threading.Event,
        reviewed: bool = False,
        resuming_wait: bool = False,
    ) -> None:
        idx = start_step
        background = BackgroundSteps(self._db_path, run_id, cancel_event, self._publish_run)
        event_id_for_err: int | None = None
        try:
            steering = initial_steering
            use_resume = resume_target

            while not cancel_event.is_set():
                handoff_path: Path | None = None
                inputs: dict[str, str] = {}
                with Store(self._db_path) as store:
                    run = store.get_run(run_id)
                    if run is None or idx >= len(run.steps):
                        return
                    event_id_for_err = run.event_id
                    event = store.get_event(run.event_id)
                    if event is None:
                        return
                    step = run.steps[idx]

                    if resuming_wait:
                        message = step.rendered_prompt or format_event_context(event)
                    elif not reviewed:
                        if step.runner == "agent" and step.outputs:
                            handoff_path = handoff_file_path(
                                self._db_path, run_id, idx, step.turn_number + 1
                            )
                            handoff_path.parent.mkdir(parents=True, exist_ok=True)
                            handoff_path.unlink(missing_ok=True)

                        if step.runner == "agent" and use_resume and step.conclave_child_id:
                            message = build_resume_turn_message(
                                step=step,
                                feedback=steering,
                                result_file=handoff_path,
                            )
                        else:
                            message, inputs = render_step_input(
                                event=event,
                                run=run,
                                step=step,
                                steering=steering,
                                result_file=handoff_path,
                                store=store,
                            )
                        store.mark_step_running(
                            run_id,
                            idx,
                            rendered_prompt=message,
                            steering_note=steering,
                            result_file=str(handoff_path) if handoff_path else "",
                        )
                    else:
                        message = step.rendered_prompt

                if reviewed:
                    output_text, step_vars, handoff_err = step.output_text, step.vars, None
                else:
                    if not resuming_wait:
                        self._publish_run(run_id)
                    steering = ""
                    use_resume = False
                    execute = partial(
                        self._run_step_with_repairs,
                        run_id=run_id,
                        step_index=idx,
                        initial_message=message,
                        inputs=inputs,
                        handoff_path=handoff_path,
                        cancel_event=cancel_event,
                        resuming_wait=resuming_wait,
                    )
                    resuming_wait = False
                    if step.background:
                        background.start(step, execute)
                        if (
                            idx + 1 < len(run.steps)
                            and run.total_turns + 1 < run.max_turns
                            and not step.pause_after
                        ):
                            idx += 1
                            continue
                        output_text, step_vars, handoff_err = background.finish(step)
                    elif step.join:
                        output_text, step_vars, handoff_err = background.wait(step)
                    else:
                        output_text, step_vars, handoff_err = execute()
                if cancel_event.is_set():
                    return

                if handoff_err is not None:
                    if background.tasks:
                        failure = background.drain(step)
                        if failure:
                            raise RuntimeError(failure)
                    self._mark_finishing(run_id, cancel_event)
                    with Store(self._db_path) as store:
                        refreshed = store.get_run(run_id)
                        repairs_tried = (
                            refreshed.steps[idx].max_repair_turns if refreshed is not None else 0
                        )
                        msg = f"Handoff file invalid after {repairs_tried} repair(s): {handoff_err}"
                        store.finish_step(
                            run_id,
                            idx,
                            step_status="waiting_review",
                            run_status="waiting_review",
                            next_step=idx,
                            output_text=output_text,
                            error=msg,
                            route_note=msg,
                            finished=False,
                        )
                        if refreshed is not None:
                            store.set_event_status(refreshed.event_id, "review")
                    self._bus.publish("events_updated", {"event_id": event_id_for_err})
                    self._publish_run(run_id)
                    return

                next_idx = idx + 1
                next_steering = steering
                next_resume = False
                should_continue = True
                handoff_next_workflow: tuple[int, str, dict[str, str], str] | None = None
                event_status_changed = False

                with Store(self._db_path) as store:
                    refreshed = store.get_run(run_id)
                    if refreshed is None:
                        return
                    event = store.get_event(refreshed.event_id)
                    if event is None:
                        return
                    step = refreshed.steps[idx]

                    merged_vars = (
                        refreshed.vars if step.background else {**refreshed.vars, **step_vars}
                    )
                    route_ctx, _ = build_run_context(
                        event=event,
                        run=refreshed,
                        up_to_step=idx + 1,
                        steering=steering if reviewed else step.steering_note,
                        result_file=step.result_file,
                        current_step_override={
                            "step_index": idx,
                            "output_text": output_text,
                            "vars": step_vars,
                            "status": "done",
                        },
                        run_vars_override=merged_vars,
                        store=store,
                    )
                    matched = match_route(step.routes, route_ctx) if step.routes else None
                    if reviewed:
                        if matched and matched["action"] == "pause":
                            matched = None
                    elif step.needs_review:
                        matched = {"action": "pause", "when": "review"}

                    route_note = ""
                    route_entry: dict[str, Any] | None = None
                    action = "default"
                    if matched is not None:
                        action = str(matched.get("action") or "next")
                        when_desc = matched.get("when") or "always"
                        target_desc = f" -> {matched['target']}" if matched.get("target") else ""
                        route_note = f"Route matched ({when_desc}): {action}{target_desc}"
                        route_entry = {
                            "step_index": idx,
                            "step_id": step.step_id,
                            "step_name": step.name,
                            "when": when_desc,
                            "action": action,
                            "target": matched.get("target") or "",
                            "turn": refreshed.total_turns,
                            "vars": step_vars,
                        }

                    boundary = (
                        action in ("exit", "pause", "workflow")
                        or (
                            action == "goto"
                            and matched
                            and resolve_route_target(matched["target"], refreshed.steps) <= idx
                        )
                        or idx == len(refreshed.steps) - 1
                        or refreshed.total_turns >= refreshed.max_turns
                    )
                    failure = ""
                    if boundary and (
                        background.tasks
                        or any(s.background and s.status == "failed" for s in refreshed.steps)
                    ):
                        failure = background.drain(step)
                    if cancel_event.is_set():
                        return

                    store.record_step_vars_and_route(
                        run_id,
                        idx,
                        step_vars=step_vars,
                        run_vars=merged_vars,
                        route_note=route_note,
                        route_entry=route_entry,
                    )

                    if failure:
                        self._mark_finishing(run_id, cancel_event)
                        store.finish_step(
                            run_id,
                            idx,
                            step_status="done",
                            run_status="failed",
                            next_step=idx,
                            output_text=output_text,
                            run_error=failure,
                            finished=True,
                        )
                        store.set_event_status(refreshed.event_id, "failed", error=failure)
                        self._bus.publish("events_updated", {"event_id": refreshed.event_id})
                        self._publish_run(run_id)
                        return

                    rendered_fb = ""
                    if matched and action in ("goto", "workflow"):
                        rendered_fb = render_jinja_template(
                            str(matched.get("feedback") or ""), route_ctx
                        ).strip()
                        if steering and "steering" not in template_undeclared_vars(
                            str(matched.get("feedback") or "")
                        ):
                            rendered_fb = (rendered_fb + "\n" + steering).strip()

                    if action == "exit" and matched is not None:
                        self._mark_finishing(run_id, cancel_event)
                        out_tpl = str(matched.get("output") or "").strip()
                        if out_tpl:
                            final_out = render_jinja_template(out_tpl, route_ctx).strip()
                        elif matched.get("keep_output", True):
                            final_out = output_text
                        else:
                            final_out = ""
                        store.finish_step(
                            run_id,
                            idx,
                            step_status="done",
                            run_status="exited_early",
                            next_step=idx,
                            output_text=output_text,
                            final_output=final_out,
                            route_note=route_note,
                            finished=True,
                        )
                        store.exit_run_early(
                            run_id,
                            status="exited_early",
                            keep_output=bool(matched.get("keep_output", True)),
                            final_output_override=final_out,
                        )
                        ev_status = str(matched.get("event_status") or "done")
                        store.set_event_status(refreshed.event_id, ev_status)
                        event_status_changed = True
                        should_continue = False

                    elif action == "pause":
                        ev_status = str((matched or {}).get("event_status") or "review")
                        store.set_event_status(refreshed.event_id, ev_status)
                        event_status_changed = True
                        self._mark_finishing(run_id, cancel_event)
                        store.finish_step(
                            run_id,
                            idx,
                            step_status="waiting_review",
                            run_status="waiting_review",
                            next_step=idx,
                            output_text=output_text,
                            route_note=route_note,
                            finished=False,
                        )
                        should_continue = False

                    elif action == "workflow" and matched is not None:
                        target_slug = str(matched.get("target") or "").strip()
                        target_wf = store.get_workflow(target_slug)
                        if chain_depth >= 5:
                            self._mark_finishing(run_id, cancel_event)
                            limit_msg = (
                                f"Workflow handoff limit reached ({chain_depth}/5) "
                                f"before spawning {target_slug!r}"
                            )
                            store.finish_step(
                                run_id,
                                idx,
                                step_status="waiting_review",
                                run_status="waiting_review",
                                next_step=idx,
                                output_text=output_text,
                                route_note=limit_msg,
                                finished=False,
                            )
                            store.set_event_status(refreshed.event_id, "review")
                            event_status_changed = True
                            should_continue = False
                        elif target_wf is None:
                            self._mark_finishing(run_id, cancel_event)
                            miss_msg = f"Unknown target workflow {target_slug!r}"
                            store.finish_step(
                                run_id,
                                idx,
                                step_status="waiting_review",
                                run_status="waiting_review",
                                next_step=idx,
                                output_text=output_text,
                                error=miss_msg,
                                route_note=miss_msg,
                                finished=False,
                            )
                            store.set_event_status(refreshed.event_id, "review")
                            event_status_changed = True
                            should_continue = False
                        else:
                            self._mark_finishing(run_id, cancel_event)
                            out_tpl = str(matched.get("output") or "").strip()
                            final_out = (
                                render_jinja_template(out_tpl, route_ctx).strip()
                                if out_tpl
                                else (output_text or rendered_fb)
                            )
                            store.finish_step(
                                run_id,
                                idx,
                                step_status="done",
                                run_status="completed",
                                next_step=idx,
                                output_text=output_text,
                                final_output=final_out,
                                route_note=route_note,
                                finished=True,
                            )
                            ev_status_opt = matched.get("event_status")
                            if ev_status_opt:
                                store.set_event_status(refreshed.event_id, str(ev_status_opt))
                                event_status_changed = True
                            handoff_next_workflow = (
                                refreshed.event_id,
                                target_slug,
                                dict(merged_vars),
                                rendered_fb,
                            )
                            should_continue = False

                    elif action == "goto" and matched is not None:
                        target_idx = resolve_route_target(matched["target"], refreshed.steps)
                        if not reviewed and refreshed.total_turns >= refreshed.max_turns:
                            self._mark_finishing(run_id, cancel_event)
                            limit_msg = (
                                f"Turn limit reached ({refreshed.total_turns}/"
                                f"{refreshed.max_turns}) before routing to "
                                f"{refreshed.steps[target_idx].name}"
                            )
                            store.finish_step(
                                run_id,
                                idx,
                                step_status="waiting_review",
                                run_status="waiting_review",
                                next_step=idx,
                                output_text=output_text,
                                route_note=limit_msg,
                                finished=False,
                            )
                            store.set_event_status(refreshed.event_id, "review")
                            event_status_changed = True
                            should_continue = False
                        else:
                            store.finish_step(
                                run_id,
                                idx,
                                step_status="done",
                                run_status="running",
                                next_step=target_idx,
                                output_text=output_text,
                                route_note=route_note,
                                finished=False,
                            )
                            if target_idx <= idx:
                                resume_opt = bool(matched.get("resume_session", True))
                                target_step = refreshed.steps[target_idx]
                                clear_child = not resume_opt
                                store.rewind_run_to_step(
                                    run_id,
                                    target_idx,
                                    feedback=rendered_fb,
                                    clear_child=clear_child,
                                )
                                next_resume = resume_opt and bool(target_step.conclave_child_id)
                            else:
                                store.skip_steps_range(run_id, idx + 1, target_idx)
                                next_resume = False
                            next_idx = target_idx
                            next_steering = rendered_fb

                    else:
                        is_last = idx == len(refreshed.steps) - 1
                        if is_last:
                            self._mark_finishing(run_id, cancel_event)
                            store.finish_step(
                                run_id,
                                idx,
                                step_status="done",
                                run_status="completed",
                                next_step=idx,
                                output_text=output_text,
                                final_output=output_text,
                                route_note=route_note,
                                finished=True,
                            )
                            store.set_event_status(refreshed.event_id, "done")
                            event_status_changed = True
                            should_continue = False
                        elif not reviewed and refreshed.total_turns >= refreshed.max_turns:
                            self._mark_finishing(run_id, cancel_event)
                            limit_msg = (
                                f"Turn limit reached ({refreshed.total_turns}/"
                                f"{refreshed.max_turns})"
                            )
                            store.finish_step(
                                run_id,
                                idx,
                                step_status="waiting_review",
                                run_status="waiting_review",
                                next_step=idx,
                                output_text=output_text,
                                route_note=limit_msg,
                                finished=False,
                            )
                            store.set_event_status(refreshed.event_id, "review")
                            event_status_changed = True
                            should_continue = False
                        else:
                            store.finish_step(
                                run_id,
                                idx,
                                step_status="done",
                                run_status="running",
                                next_step=idx + 1,
                                output_text=output_text,
                                route_note=route_note,
                                finished=False,
                            )
                            next_idx = idx + 1

                if event_status_changed:
                    self._bus.publish("events_updated", {"event_id": event_id_for_err})
                self._publish_run(run_id)

                if handoff_next_workflow is not None:
                    ev_id_h, t_slug, h_vars, h_steer = handoff_next_workflow
                    self.start_workflow_by_slug(
                        event_id=ev_id_h,
                        workflow_slug=t_slug,
                        initial_vars=h_vars,
                        initial_steering=h_steer,
                        chain_depth=chain_depth + 1,
                    )
                    return
                if not should_continue:
                    return
                reviewed = False
                idx = next_idx
                steering = next_steering
                use_resume = next_resume
        except Exception as exc:
            if not cancel_event.is_set():
                self._mark_finishing(run_id, cancel_event)
                cancel_event.set()
                background.close()
                with Store(self._db_path) as store:
                    store.cancel_running_steps(run_id)
                    if isinstance(exc, StepFailure):
                        failed = store.get_run(run_id)
                        assert failed is not None
                        store.record_step_vars_and_route(
                            run_id, idx, step_vars=exc.values, run_vars=failed.vars
                        )
                    store.finish_step(
                        run_id,
                        idx,
                        step_status="failed",
                        run_status="failed",
                        next_step=idx,
                        output_text=exc.values.get("stdout", "")
                        if isinstance(exc, StepFailure)
                        else "",
                        error=str(exc),
                        finished=True,
                    )
                    if event_id_for_err is not None:
                        store.set_event_status(event_id_for_err, "failed", error=str(exc))
                self._bus.publish("events_updated", {"event_id": event_id_for_err})
                self._publish_run(run_id)
        finally:
            background.close()
            released = False
            with self._lock:
                current = self._active.get(run_id)
                if current is not None and current.cancel_event is cancel_event:
                    self._active.pop(run_id, None)
                    released = True
            if released:
                self._notify_slot_free()

    def _publish_run(self, run_id: int) -> None:
        with Store(self._db_path) as store:
            run = store.get_run(run_id)
        if run is not None:
            self._bus.publish("run_updated", {"run": run.to_dict()})


class BackgroundPoller:
    """Periodic source poller and automatic workflow trigger dispatcher."""

    def __init__(
        self,
        *,
        config_path: Path | None,
        event_bus: EventBus,
        interval_seconds: int = 60,
        auto_poll_enabled: bool = False,
        engine: WorkflowEngine | None = None,
    ) -> None:
        self._config_path = config_path
        self._bus = event_bus
        self._interval = max(5, interval_seconds)
        self._auto_enabled = auto_poll_enabled
        self._engine = engine
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._run_lock = threading.Lock()
        self._dispatch_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._thread: threading.Thread | None = None

        self._is_polling = False
        self._last_poll_at: str | None = None
        self._next_poll_at: float | None = (
            time.time() + self._interval if auto_poll_enabled else None
        )
        self._last_summary: dict[str, Any] = {}
        self._last_error: str | None = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._loop, name="vigil-bg", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None

    def set_auto_enabled(self, enabled: bool) -> dict[str, Any]:
        with self._state_lock:
            self._auto_enabled = enabled
            self._next_poll_at = time.time() + self._interval if enabled else None
        self._wake.set()
        snap = self.snapshot()
        self._bus.publish("poll_status", snap)
        return snap

    def set_interval(self, interval_seconds: int) -> dict[str, Any]:
        with self._state_lock:
            self._interval = max(5, interval_seconds)
            if self._auto_enabled:
                self._next_poll_at = time.time() + self._interval
        self._wake.set()
        snap = self.snapshot()
        self._bus.publish("poll_status", snap)
        return snap

    def snapshot(self) -> dict[str, Any]:
        with self._state_lock:
            seconds_until_next: int | None = None
            if self._auto_enabled and self._next_poll_at is not None:
                seconds_until_next = max(0, int(round(self._next_poll_at - time.time())))
            return {
                "auto_enabled": self._auto_enabled,
                "interval_seconds": self._interval,
                "is_polling": self._is_polling,
                "last_poll_at": self._last_poll_at,
                "seconds_until_next": seconds_until_next,
                "last_summary": self._last_summary,
                "last_error": self._last_error,
            }

    def trigger_now(self) -> dict[str, Any]:
        if self._run_lock.locked():
            return {"started": False, "status": self.snapshot()}
        threading.Thread(target=self.run_once, name="vigil-poll-once", daemon=True).start()
        return {"started": True, "status": self.snapshot()}

    def wake(self) -> None:
        """Wake the background loop so updated schedules or settling deadlines take effect."""
        self._wake.set()

    def _next_ready_timestamp(self) -> float | None:
        try:
            cfg = load_config(self._config_path)
            triggered_sources = tuple(
                source
                for source in POLLERS
                if cfg.source_enabled(source) and cfg.server.triggers.get(source)
            )
            if not triggered_sources:
                return None
            with Store(cfg.db_path) as store:
                ready_iso = store.next_ready_at(triggered_sources)
            if not ready_iso:
                return None
            return parse_iso(ready_iso).timestamp()
        except Exception:
            return None

    def notify_slot_free(self) -> None:
        """Schedule an immediate non-blocking drain of pending triggered events."""
        if self._stop.is_set() or self._engine is None:
            return
        self._wake.set()
        threading.Thread(target=self.dispatch_pending, name="vigil-dispatch", daemon=True).start()

    def dispatch_pending(self, cfg: AppConfig | None = None) -> tuple[int, int]:
        """Fill available parallel run slots with pending events matching source triggers."""
        if self._engine is None or self._stop.is_set():
            return 0, 0
        self._dispatch_lock.acquire()
        dispatched = 0
        errors = 0
        try:
            active_cfg = cfg or load_config(self._config_path)
            triggered_sources = tuple(
                source
                for source in POLLERS
                if active_cfg.source_enabled(source) and active_cfg.server.triggers.get(source)
            )
            if not triggered_sources:
                return 0, 0
            with Store(active_cfg.db_path) as store:
                items = store.claim_for_workflows(
                    triggered_sources, active_cfg.server.max_parallel_runs
                )
                for item in items:
                    slug = active_cfg.server.triggers.get(item.source, "")
                    try:
                        self._engine.start_workflow_by_slug(event_id=item.id, workflow_slug=slug)
                        dispatched += 1
                    except Exception as exc:
                        store.revert_claim(item.id, str(exc))
                        errors += 1
            if dispatched or errors:
                self._bus.publish("events_updated", {"dispatched": dispatched})
        finally:
            self._dispatch_lock.release()
        return dispatched, errors

    def run_once(self) -> dict[str, Any]:
        if not self._run_lock.acquire(blocking=False):
            return self.snapshot()
        try:
            with self._state_lock:
                self._is_polling = True
                self._last_error = None
            self._bus.publish("poll_status", self.snapshot())

            cfg = load_config(self._config_path)
            poll_summary: dict[str, Any] = {}
            with Store(cfg.db_path) as store:
                for name, poller in POLLERS.items():
                    if not cfg.source_enabled(name) or getattr(poller, "push", False):
                        continue
                    res = poller.poll(store, cfg)
                    poll_summary[name] = {
                        "raw": res.fetched_raw,
                        "inserted": res.inserted,
                        "skipped": res.skipped,
                        "error": res.error,
                    }

            dispatched, errors = self.dispatch_pending(cfg)
            with self._state_lock:
                self._last_poll_at = utc_now_iso()
                self._last_summary = {
                    "sources": poll_summary,
                    "dispatched": dispatched,
                    "errors": errors,
                }
                if self._auto_enabled:
                    self._next_poll_at = time.time() + self._interval
            snap = self.snapshot()
            self._bus.publish("poll_status", snap)
            self._bus.publish("events_updated", {"summary": self._last_summary})
            return snap
        except Exception as exc:
            with self._state_lock:
                self._last_error = str(exc)
                if self._auto_enabled:
                    self._next_poll_at = time.time() + self._interval
            snap = self.snapshot()
            self._bus.publish("poll_status", snap)
            return snap
        finally:
            with self._state_lock:
                self._is_polling = False
            self._run_lock.release()
            self._wake.set()
            self._bus.publish("poll_status", self.snapshot())

    def _loop(self) -> None:
        if self._auto_enabled and not self._stop.is_set():
            self.run_once()
        while not self._stop.is_set():
            with self._state_lock:
                enabled = self._auto_enabled
                next_at = self._next_poll_at
            next_ready = self._next_ready_timestamp()
            now = time.time()
            deadlines: list[float] = []
            if enabled and next_at is not None:
                deadlines.append(next_at)
            if next_ready is not None:
                deadlines.append(next_ready)
            timeout = max(0.2, min(5.0, min(deadlines) - now)) if deadlines else 1.0
            self._wake.wait(timeout=timeout)
            self._wake.clear()
            if self._stop.is_set():
                return
            now = time.time()
            with self._state_lock:
                auto_enabled = self._auto_enabled
                should_poll = (
                    auto_enabled and self._next_poll_at is not None and now >= self._next_poll_at
                )
            ready_ts = self._next_ready_timestamp()
            ready_due = ready_ts is not None and now >= ready_ts
            if should_poll or (ready_due and auto_enabled):
                self.run_once()
            elif ready_due:
                self.dispatch_pending()
