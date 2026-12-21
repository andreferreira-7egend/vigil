"""Unit tests for WorkflowEngine, durable wait timers, handoff repairs, and slot draining."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

from vigil.config import patch_toml_sections, write_private
from vigil.runner import BackgroundPoller, EventBus, ProgressCallback, WorkflowEngine
from vigil.server.preview import preview_workflow
from vigil.shell import installed_shells, run_shell
from vigil.sources import POLLERS
from vigil.sources.base import PollEvent, canonical_message
from vigil.store import Store, WorkflowRun, WorkflowStep
from vigil.timeutil import format_iso_utc, utc_now
from vigil.workflow_spec import normalize_steps, render_jinja_template


def _wait_run(
    store_path: Path, run_id: int, statuses: set[str], *, timeout: float = 5.0
) -> WorkflowRun:
    deadline = time.monotonic() + timeout
    last: WorkflowRun | None = None
    while time.monotonic() < deadline:
        with Store(store_path) as store:
            run = store.get_run(run_id)
        if run is not None:
            last = run
            if run.status in statuses:
                return run
        time.sleep(0.02)
    raise AssertionError(f"Run #{run_id} did not reach {statuses}; last={last}")


class WorkflowEngineTest(unittest.TestCase):
    def _seed_event(self, db_path: Path, external_id: str = "ev-1") -> int:
        with Store(db_path) as store:
            store.record_events(
                [
                    PollEvent(
                        source="github",
                        external_id=external_id,
                        event_type="mention",
                        title="Check API caching",
                        occurred_at="2026-12-12T10:00:00Z",
                        author="alice",
                        payload={"repo": "acme/api", "body": "Please verify cache headers"},
                    )
                ]
            )
            return store.list_events()[0].id

    def test_shell_render_routing_and_save_failed_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "state.db"
            event_id = self._seed_event(db)
            engine = WorkflowEngine(db_path=db, event_bus=EventBus(), default_cwd=root)
            try:
                steps = normalize_steps(
                    [
                        {
                            "runner": "shell",
                            "id": "capture",
                            "prompt": "printf '%s' {{ event.title | shellquote }}; cat; "
                            "printf 'reason' >&2; exit 7",
                            "settings": {"allow_failure": True, "stdin": " by {{ event.author }}"},
                            "routes": [
                                {
                                    "when": "vars.exit_code == '7'",
                                    "action": "goto",
                                    "target": "retry",
                                }
                            ],
                        },
                        {"runner": "wait"},
                        {
                            "runner": "shell",
                            "id": "retry",
                            "prompt": "printf '%s' {{ step.capture.vars.stderr | shellquote }}",
                        },
                        {
                            "runner": "shell",
                            "prompt": "printf '%s' {{ step.capture.output | shellquote }} >o; pwd",
                        },
                    ]
                )
                run = engine.start_run(
                    event_id=event_id,
                    workflow_label="Shell",
                    workflow_slug="shell",
                    steps=steps,
                    initial_steering="never append this",
                )
                done = _wait_run(db, run.id, {"completed"})
                self.assertEqual(
                    done.steps[0].vars,
                    {
                        "exit_code": "7",
                        "stdout": "Check API caching by alice",
                        "stderr": "reason",
                    },
                )
                self.assertEqual(done.steps[1].status, "skipped")
                self.assertEqual(done.steps[2].output_text, "reason")
                self.assertEqual(done.final_output, str(root.resolve()))
                self.assertEqual((root / "o").read_text(), done.steps[0].output_text)

                steps[0]["settings"]["allow_failure"] = False
                run = engine.start_run(
                    event_id=event_id, workflow_label="Shell", workflow_slug="shell", steps=steps
                )
                failed = _wait_run(db, run.id, {"failed"})
                self.assertIn("code 7", failed.error or "")
                self.assertEqual(failed.steps[0].vars["stderr"], "reason")
                self.assertEqual(failed.steps[1].status, "pending")
            finally:
                engine.shutdown()

    def test_shell_quotes_and_bounds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            title = "a 'quote' \\ $(printf test)\n{{ event.title }}"
            for shell in installed_shells():
                with self.subTest(shell=shell):
                    cmd = render_jinja_template(
                        "printf '%s' {{ title | shellquote }}", {"title": title, "_shell": shell}
                    )
                    result = run_shell(
                        {"shell": shell, "timeout_seconds": 5}, cmd, "", root, threading.Event()
                    )
                    self.assertEqual(result["stdout"], title)
            settings = {"shell": "sh", "timeout_seconds": 1}
            result = run_shell(settings, "cat", "a" * 200000, root, threading.Event())
            self.assertTrue(result["stdout"].endswith("[truncated]"))
            with self.assertRaisesRegex(TimeoutError, "timed out"):
                run_shell(settings, "sleep 20", "", root, threading.Event())
            cancel = threading.Event()
            timer = threading.Timer(0.1, cancel.set)
            timer.start()
            try:
                with self.assertRaises(InterruptedError):
                    run_shell(settings, "sleep 20 | cat", "", root, cancel)
            finally:
                timer.join()
            with patch("vigil.shell.shutil.which", return_value=None):
                self.assertEqual(installed_shells(), {})
                with self.assertRaisesRegex(ValueError, "not installed"):
                    run_shell(settings, "pwd", "", root, threading.Event())

    def test_shell_and_send_preview_has_no_side_effects(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            steps = [
                {
                    "runner": "shell",
                    "id": "format",
                    "prompt": "printf '%s' {{ event.payload.text | shellquote }}",
                    "settings": {"stdin": "{{ event.author }}"},
                },
                {
                    "runner": "send",
                    "id": "report",
                    "settings": {
                        "host": "127.0.0.1",
                        "thread": "{{ event.author }}",
                        "token_name": "MISSING",
                    },
                },
            ]
            body: dict[str, Any] = {
                "steps": steps,
                "sample_event": {"source": "vigil"},
                "sample_outputs": {"format": "formatted"},
                "mode": "workflow",
            }
            db = Path(tmp) / "state.db"
            with (
                patch("vigil.runner.send_message") as send,
                patch("vigil.runner.run_shell") as shell,
            ):
                trace = preview_workflow(body=body, db_path=db)
                self.assertEqual(trace["final_output"], "formatted")
                self.assertEqual(trace["trace"][0]["inputs"]["stdin"], "Studio")
                self.assertEqual(trace["trace"][1]["inputs"]["thread"], "Studio")
                self.assertIn("'Summarize this report'", trace["trace"][0]["rendered_prompt"])
                body["sample_vars"] = {"exit_code": "9"}
                trace = preview_workflow(body=body, db_path=db)
                self.assertEqual(trace["final_status"], "failed")
                self.assertEqual(len(trace["trace"]), 1)
                body.update(mode="step", step_index=1)
                single = preview_workflow(body=body, db_path=db)
                self.assertEqual(single["rendered_prompt"], "formatted")
                for step in steps:
                    empty = {**step, "prompt": "{{ event.payload.missing }}"}
                    body.update(steps=[empty], step_index=0, sample_vars={})
                    single = preview_workflow(body=body, db_path=db)
                    self.assertIn("is empty", single["failure"])
                    trace = preview_workflow(body={**body, "mode": "workflow"}, db_path=db)
                    self.assertEqual(trace["final_status"], "failed")
                send.assert_not_called()
                shell.assert_not_called()

                bg_decision_steps = [
                    {
                        "runner": "decision",
                        "id": "triage",
                        "name": "Triage",
                        "settings": {"profile": "fast", "background": True},
                        "decisions": {
                            "urgent": {
                                "type": "noul",
                                "instructions": "Is this urgent?",
                            }
                        },
                    },
                    {
                        "runner": "wait",
                        "id": "join",
                        "name": "Join",
                        "settings": {"join": ["*"]},
                        "routes": [
                            {
                                "when": 'step["triage"].vars.urgent_prob | float >= 0.8',
                                "action": "exit",
                                "output": "escalated",
                            }
                        ],
                    },
                ]
                decision_trace = preview_workflow(
                    body={
                        "steps": bg_decision_steps,
                        "sample_event": {"source": "vigil"},
                        "sample_vars": {
                            'step["triage"].vars.urgent': "true",
                            'step["triage"].vars.urgent_prob': "0.92",
                        },
                        "mode": "workflow",
                    },
                    db_path=db,
                )
                self.assertEqual(decision_trace["final_status"], "exited_early")
                self.assertEqual(decision_trace["final_output"], "escalated")

    def test_selective_join_shares_input_and_waits_in_workflow_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "state.db"
            event_id = self._seed_event(db)
            started = {key: threading.Event() for key in ("first", "second", "other", "after")}
            release = {key: threading.Event() for key in ("first", "second")}
            prompts: dict[str, str] = {}

            def agent(run: WorkflowRun, step: WorkflowStep, message: str, *args: Any) -> str:
                prompts[step.step_id] = message
                if step.step_id in started:
                    started[step.step_id].set()
                if step.step_id in release and not release[step.step_id].wait(timeout=5):
                    raise RuntimeError("test timed out")
                return step.name

            engine = WorkflowEngine(db_path=db, event_bus=EventBus(), step_executor=agent)
            try:
                steps = normalize_steps(
                    [
                        {"id": "seed", "name": "Shared", "harness": "codex"},
                        {
                            "id": "first",
                            "name": "One",
                            "harness": "codex",
                            "settings": {"background": True},
                        },
                        {
                            "id": "second",
                            "name": "Two",
                            "harness": "codex",
                            "settings": {"background": True},
                        },
                        {"id": "other", "name": "Other", "harness": "codex"},
                        {"runner": "wait", "settings": {"join": ["second"]}},
                        {"id": "after", "name": "After second", "harness": "codex"},
                        {"runner": "wait", "settings": {"join": ["*"]}},
                        {
                            "id": "end",
                            "name": "End",
                            "harness": "codex",
                            "prompt": (
                                "{{ step.first.output }} / {{ step.second.output }}"
                                " / {{ prev_output }}"
                            ),
                        },
                    ]
                )
                run = engine.start_run(
                    event_id=event_id,
                    workflow_label="Parallel",
                    workflow_slug="parallel",
                    steps=steps,
                )
                for key in ("first", "second", "other"):
                    self.assertTrue(started[key].wait(2))
                    self.assertEqual(prompts[key], "Shared")
                self.assertFalse(started["after"].is_set())
                release["second"].set()
                self.assertTrue(started["after"].wait(2))
                self.assertEqual(prompts["after"], "Two")
                self.assertNotIn("end", prompts)
                release["first"].set()
                done = _wait_run(db, run.id, {"completed"})
                self.assertEqual(prompts["end"], "One / Two / One")
                self.assertEqual(done.total_turns, 8)
                self.assertEqual(done.vars["join_status"], "done")
                self.assertTrue(all(s.status == "done" for s in done.steps))
            finally:
                for signal in release.values():
                    signal.set()
                engine.shutdown()

    def test_background_failures_and_join_routing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "state.db"
            event_id = self._seed_event(db)
            engine = WorkflowEngine(db_path=db, event_bus=EventBus())
            try:
                for allow in (True, False):
                    steps = normalize_steps(
                        [
                            {
                                "id": "bad",
                                "name": "Failed check",
                                "runner": "shell",
                                "prompt": "echo bad >&2; exit 2",
                                "settings": {"background": True},
                            },
                            {
                                "id": "good",
                                "name": "Good check",
                                "runner": "shell",
                                "prompt": "echo ready",
                                "settings": {"background": True},
                            },
                            {
                                "runner": "wait",
                                "settings": {"join": ["*"], "allow_failure": allow},
                                "routes": [
                                    {
                                        "when": (
                                            "vars.join_status == 'failed' and "
                                            "step.good.vars.exit_code == '0'"
                                        ),
                                        "action": "exit",
                                        "output": "{{ step.bad.vars.stderr }}",
                                    }
                                ],
                            },
                            {"runner": "wait"},
                        ]
                    )
                    run = engine.start_run(
                        event_id=event_id,
                        workflow_label="Checks",
                        workflow_slug="checks",
                        steps=steps,
                    )
                    result = _wait_run(db, run.id, {"exited_early" if allow else "failed"})
                    self.assertEqual(result.steps[0].status, "failed")
                    self.assertEqual(result.steps[1].status, "done")
                    self.assertEqual(result.steps[2].vars["failed_steps"], "Failed check")
                    self.assertNotIn("exit_code", result.vars)
                    if allow:
                        self.assertEqual(result.final_output, "bad")
                run = engine.start_run(
                    event_id=event_id,
                    workflow_label="Implicit",
                    workflow_slug="implicit",
                    steps=steps[:2],
                )
                result = _wait_run(db, run.id, {"failed"})
                self.assertIn("Failed check", result.error or "")
                self.assertEqual(result.steps[1].status, "done")
                self.assertEqual(result.steps[1].output_text, "ready")
                self.assertNotIn("exit_code", result.vars)
                run = engine.start_run(
                    event_id=event_id,
                    workflow_label="Implicit",
                    workflow_slug="implicit",
                    steps=[{**steps[1], "prompt": "sleep 0.2; echo ready"}, steps[0]],
                )
                result = _wait_run(db, run.id, {"failed"})
                self.assertEqual(result.steps[0].output_text, "ready")
                self.assertEqual(result.steps[1].vars["exit_code"], "2")
                self.assertNotIn("exit_code", result.vars)
            finally:
                engine.shutdown()

    def test_background_cancellation_and_validation(self) -> None:
        raw = {
            "runner": "shell",
            "id": "long",
            "settings": {"background": True},
            "prompt": "sleep 30",
        }
        for draft in (
            [{**raw, "routes": [{"action": "exit"}]}],
            [raw, {"runner": "wait", "settings": {"join": ["missing"]}}],
            [{"runner": "wait", "settings": {"join": ["long"]}}, raw],
        ):
            with self.assertRaises(ValueError):
                normalize_steps(draft)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "state.db"
            event_id = self._seed_event(db)
            engine = WorkflowEngine(db_path=db, event_bus=EventBus())
            try:
                run = engine.start_run(
                    event_id=event_id,
                    workflow_label="Cancel",
                    workflow_slug="cancel",
                    steps=normalize_steps([raw, {"runner": "wait", "settings": {"join": ["*"]}}]),
                )
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    current = _wait_run(db, run.id, {"running"})
                    if all(s.status == "running" for s in current.steps):
                        break
                    time.sleep(0.01)
                else:
                    self.fail("Background step did not overlap its Wait")
                result = engine.exit_early(run.id, keep_output=False)
                self.assertEqual([s.status for s in result.steps], ["cancelled", "cancelled"])

                started = threading.Event()
                cancelled_ids: list[str] = []

                def slow_agent(
                    run_obj: WorkflowRun,
                    step_obj: WorkflowStep,
                    _message: str,
                    cancel: threading.Event,
                    _on_progress: ProgressCallback,
                    store: Store,
                    _cwd: Path | None,
                ) -> str:
                    store.set_step_child(
                        run_obj.id, step_obj.step_index, f"child-{step_obj.step_id}"
                    )
                    started.set()
                    cancel.wait(timeout=5)
                    raise InterruptedError("cancelled")

                bg_agent_engine = WorkflowEngine(
                    db_path=db, event_bus=EventBus(), step_executor=slow_agent
                )
                try:
                    with (
                        patch(
                            "vigil.runner.conclave_state.child",
                            side_effect=lambda cid: cid,
                        ),
                        patch(
                            "vigil.runner.conclave_state.cancel",
                            side_effect=lambda cid: cancelled_ids.append(cid),
                        ),
                    ):
                        agent_run = bg_agent_engine.start_run(
                            event_id=event_id,
                            workflow_label="Cancel agent",
                            workflow_slug="cancel-agent",
                            steps=normalize_steps(
                                [
                                    {
                                        "id": "bg",
                                        "runner": "agent",
                                        "harness": "codex",
                                        "settings": {"background": True},
                                    },
                                    {"runner": "wait", "settings": {"join": ["*"]}},
                                ]
                            ),
                        )
                        self.assertTrue(started.wait(2))
                        bg_agent_engine.exit_early(agent_run.id, keep_output=False)
                        self.assertEqual(cancelled_ids, ["child-bg"])
                finally:
                    bg_agent_engine.shutdown()
            finally:
                engine.shutdown()

    def test_action_settings_validation(self) -> None:
        for runner, prompt, settings in [
            ("shell", "", {}),
            ("shell", "x", {"shell": "../bash"}),
            ("shell", "x", {"timeout_seconds": 0}),
            ("shell", "x", {"background": "false"}),
            ("shell", "x", {"allow_failure": "false"}),
            ("shell", "x", {"stdin": "{{ bad"}),
            ("send", "x", {"host": "{{ event.payload.peer }}"}),
            ("send", "x", {"host": "host", "token_name": "unsafe name"}),
            ("send", "x", {"host": "host", "port": 65536}),
            ("send", "x", {"host": "host", "thread": "{{ "}),
        ]:
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                normalize_steps([{"runner": runner, "prompt": prompt, "settings": settings}])

    def test_condition_decision_agent_repair_and_manual_wait(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "config.toml"
            write_private(
                cfg_path,
                patch_toml_sections(
                    f'data_dir = "{root}"\n',
                    {
                        "models.fast": {
                            "provider": "gemini",
                            "model": "gemini-decision-1",
                            "base_url": "https://generativelanguage.googleapis.com",
                            "api_key_name": "GEMINI_API_KEY",
                        }
                    },
                ),
            )
            db_path = root / "state.db"
            ev_id = self._seed_event(db_path)

            attempts = {"draft": 0}
            seen_prompts: list[str] = []

            def fake_decision(
                *,
                input_text: str,
                questions: dict[str, Any],
                config: Any,
                profile: str,
                model: str,
            ) -> dict[str, Any]:
                del config, model
                self.assertEqual(profile, "fast")
                self.assertIn("acme/api", input_text)
                self.assertIn("actionable", questions)
                return {
                    "answers": {
                        "actionable": {"noul": 0.92},
                        "route": {"choice": "reply"},
                    }
                }

            def fake_agent(
                run: WorkflowRun,
                step: WorkflowStep,
                message: str,
                cancel: threading.Event,
                progress: ProgressCallback,
                store: Store,
                cwd: Path | None,
            ) -> str:
                del run, cancel, store, cwd
                seen_prompts.append(message)
                attempts["draft"] += 1
                progress(f"attempt {attempts['draft']}")
                if attempts["draft"] == 1:
                    # First turn intentionally leaves invalid JSON so repair loop fires.
                    Path(step.result_file).write_text(
                        '{"verdict": "not_allowed"}', encoding="utf-8"
                    )
                    return "first draft"
                Path(step.result_file).write_text(
                    json.dumps({"verdict": "ready", "summary": "Cache headers verified"}),
                    encoding="utf-8",
                )
                return "final draft"

            bus = EventBus()
            engine = WorkflowEngine(
                db_path=db_path,
                config_path=cfg_path,
                event_bus=bus,
                step_executor=fake_agent,
                decision_caller=fake_decision,
            )
            try:
                steps: list[dict[str, Any]] = [
                    {
                        "id": "map",
                        "name": "Map fields",
                        "runner": "condition",
                        "settings": {"fields": {"repo": {"github": "{{ event.payload.repo }}"}}},
                    },
                    {
                        "id": "classify",
                        "name": "Classify",
                        "runner": "decision",
                        "settings": {"profile": "fast"},
                        "prompt": "Repo {{ vars.repo }}: {{ event.title }}",
                        "decisions": {
                            "actionable": {
                                "type": "noul",
                                "instructions": "Needs reply?",
                                "true_description": "yes",
                                "false_description": "no",
                                "threshold": 0.7,
                            },
                            "route": {
                                "type": "choice",
                                "instructions": "Path",
                                "criteria": {"reply": "Reply", "ignore": "Ignore"},
                            },
                        },
                        "routes": [
                            {
                                "when": "vars.route == 'ignore'",
                                "action": "exit",
                                "event_status": "ignored",
                            }
                        ],
                    },
                    {
                        "id": "draft",
                        "name": "Draft",
                        "runner": "agent",
                        "harness": "codex",
                        "prompt": "Handle {{ vars.repo }}",
                        "max_repair_turns": 2,
                        "outputs": {
                            "verdict": {"type": "enum", "values": ["ready", "escalate"]},
                            "summary": {"type": "text"},
                        },
                    },
                    {
                        "id": "review",
                        "name": "Human review",
                        "runner": "wait",
                        "settings": {},
                    },
                ]
                run = engine.start_run(
                    event_id=ev_id,
                    workflow_slug="triage",
                    workflow_label="Triage",
                    steps=steps,
                )
                paused = _wait_run(db_path, run.id, {"waiting_review"})
                self.assertEqual(paused.current_step, 3)
                self.assertEqual(attempts["draft"], 2)
                self.assertEqual(paused.steps[2].turn_number, 2)
                self.assertEqual(paused.vars["repo"], "acme/api")
                self.assertEqual(paused.vars["actionable"], "true")
                self.assertEqual(paused.vars["verdict"], "ready")
                self.assertEqual(paused.vars["summary"], "Cache headers verified")
                self.assertIn("not_allowed", seen_prompts[1])

                with Store(db_path) as store:
                    ev = store.get_event(ev_id)
                assert ev is not None
                self.assertEqual(ev.status, "review")

                engine.continue_run(run.id)
                finished = _wait_run(db_path, run.id, {"completed"})
                self.assertEqual(finished.status, "completed")
                with Store(db_path) as store:
                    ev_after = store.get_event(ev_id)
                assert ev_after is not None
                self.assertEqual(ev_after.status, "done")
            finally:
                engine.shutdown()

    def test_goto_loop_by_step_id_and_max_turns_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "state.db"
            ev_id = self._seed_event(db_path)
            turns: list[int] = []

            def fake_agent(
                run: WorkflowRun,
                step: WorkflowStep,
                message: str,
                cancel: threading.Event,
                progress: ProgressCallback,
                store: Store,
                cwd: Path | None,
            ) -> str:
                del run, message, cancel, progress, store, cwd
                turns.append(step.turn_number)
                return f"turn-{step.turn_number}"

            engine = WorkflowEngine(
                db_path=db_path,
                event_bus=EventBus(),
                step_executor=fake_agent,
            )
            try:
                run = engine.start_run(
                    event_id=ev_id,
                    workflow_slug="loop",
                    workflow_label="Loop",
                    max_turns=3,
                    steps=[
                        {
                            "id": "work_step",
                            "name": "Work",
                            "runner": "agent",
                            "harness": "codex",
                            "routes": [{"when": "", "action": "goto", "target": "work_step"}],
                        }
                    ],
                )
                paused = _wait_run(db_path, run.id, {"waiting_review"})
                self.assertEqual(paused.total_turns, 3)
                self.assertEqual(len(turns), 3)
                self.assertIn("Turn limit reached", paused.steps[0].route_note)
            finally:
                engine.shutdown()

    def test_workflow_chaining_and_hop_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "state.db"
            ev_id = self._seed_event(db_path)
            ran_workflows: list[str] = []

            def fake_agent(
                run: WorkflowRun,
                step: WorkflowStep,
                message: str,
                cancel: threading.Event,
                progress: ProgressCallback,
                store: Store,
                cwd: Path | None,
            ) -> str:
                del step, cancel, progress, store, cwd
                ran_workflows.append(f"{run.workflow_slug}:{message.splitlines()[0]}")
                return f"out-{run.workflow_slug}"

            with Store(db_path) as store:
                store.upsert_workflow(
                    "first",
                    "First",
                    "",
                    None,
                    [
                        {
                            "id": "s1",
                            "name": "Step 1",
                            "runner": "condition",
                            "settings": {
                                "fields": {"origin": {"github": "{{ event.payload.repo }}"}}
                            },
                            "routes": [
                                {
                                    "when": "",
                                    "action": "workflow",
                                    "target": "second",
                                    "feedback": "from {{ vars.origin }}",
                                }
                            ],
                        }
                    ],
                )
                store.upsert_workflow(
                    "second",
                    "Second",
                    "",
                    None,
                    [
                        {
                            "id": "s2",
                            "name": "Step 2",
                            "runner": "agent",
                            "harness": "codex",
                            "prompt": "handoff {{ vars.origin }} | {{ steering }}",
                        }
                    ],
                )
                store.upsert_workflow(
                    "ping",
                    "Ping",
                    "",
                    None,
                    [
                        {
                            "id": "p",
                            "name": "Ping",
                            "runner": "condition",
                            "routes": [{"when": "", "action": "workflow", "target": "ping"}],
                        }
                    ],
                )

            engine = WorkflowEngine(
                db_path=db_path,
                event_bus=EventBus(),
                step_executor=fake_agent,
            )
            try:
                first_run = engine.start_workflow_by_slug(event_id=ev_id, workflow_slug="first")
                _wait_run(db_path, first_run.id, {"completed"})
                deadline = time.monotonic() + 5.0
                second_run: WorkflowRun | None = None
                while time.monotonic() < deadline:
                    with Store(db_path) as store:
                        runs = store.list_runs(event_id=ev_id)
                    matches = [r for r in runs if r.workflow_slug == "second"]
                    if matches and matches[0].status == "completed":
                        second_run = matches[0]
                        break
                    time.sleep(0.02)
                assert second_run is not None
                self.assertEqual(second_run.vars["origin"], "acme/api")
                self.assertEqual(ran_workflows, ["second:handoff acme/api | from acme/api"])

                # Recursive chain must stop at 5 hops and pause for review.
                ev2 = self._seed_event(db_path, external_id="ev-loop")
                engine.start_workflow_by_slug(event_id=ev2, workflow_slug="ping")
                deadline = time.monotonic() + 5.0
                paused_hop: WorkflowRun | None = None
                while time.monotonic() < deadline:
                    with Store(db_path) as store:
                        runs = store.list_runs(event_id=ev2)
                    paused_list = [r for r in runs if r.status == "waiting_review"]
                    if paused_list:
                        paused_hop = paused_list[0]
                        break
                    time.sleep(0.02)
                assert paused_hop is not None
                self.assertIn("handoff limit reached", paused_hop.steps[0].route_note.lower())
            finally:
                engine.shutdown()

    def test_durable_wait_timer_recovers_after_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "state.db"
            ev_id = self._seed_event(db_path)

            with Store(db_path) as store:
                # Simulate a server restart while a timed wait step was mid-countdown.
                wait_run = store.create_run(
                    ev_id,
                    "delayed",
                    "Delayed",
                    [
                        {"id": "w", "name": "Wait", "runner": "wait", "settings": {"seconds": 1}},
                        {"id": "done", "name": "Finish", "runner": "condition"},
                    ],
                )
                store.mark_step_running(wait_run.id, 0, rendered_prompt="waiting")
                store.set_step_resume_at(
                    wait_run.id, 0, format_iso_utc(utc_now() + timedelta(milliseconds=150))
                )

                # Simulate an interrupted non-wait agent run on another item.
                ev2 = self._seed_event(db_path, external_id="ev-interrupted")
                agent_run = store.create_run(
                    ev2,
                    "agent_wf",
                    "Agent WF",
                    [{"id": "a", "name": "Agent", "runner": "agent", "harness": "codex"}],
                )
                store.mark_step_running(agent_run.id, 0, rendered_prompt="working")

            engine = WorkflowEngine(db_path=db_path, event_bus=EventBus())
            try:
                failed_ids, resumed_ids = engine.recover_on_startup()
                self.assertEqual(failed_ids, [agent_run.id])
                self.assertEqual(resumed_ids, [wait_run.id])

                completed = _wait_run(db_path, wait_run.id, {"completed"}, timeout=5.0)
                self.assertEqual(completed.status, "completed")
                with Store(db_path) as store:
                    failed_run = store.get_run(agent_run.id)
                    ev2_after = store.get_event(ev2)
                assert failed_run is not None and ev2_after is not None
                self.assertEqual(failed_run.status, "failed")
                self.assertEqual(ev2_after.status, "failed")
            finally:
                engine.shutdown()

    def test_background_poller_drains_queued_events_when_slot_frees(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "config.toml"
            write_private(
                cfg_path,
                patch_toml_sections(
                    f'data_dir = "{root}"\n',
                    {
                        "github": {"enabled": True, "username": "alice"},
                        "server": {"max_parallel_runs": 1, "auto_poll": False},
                        "server.triggers": {"github": "auto_wf"},
                    },
                ),
            )
            db_path = root / "state.db"
            ev1 = self._seed_event(db_path, external_id="ev-slot-1")
            ev2 = self._seed_event(db_path, external_id="ev-slot-2")
            with Store(db_path) as store:
                store.upsert_workflow(
                    "auto_wf",
                    "Auto WF",
                    "",
                    None,
                    [{"id": "a", "name": "Run", "runner": "agent", "harness": "codex"}],
                )

            release_first = threading.Event()
            first_started = threading.Event()
            ran_events: list[int] = []

            def fake_agent(
                run: WorkflowRun,
                step: WorkflowStep,
                message: str,
                cancel: threading.Event,
                progress: ProgressCallback,
                store: Store,
                cwd: Path | None,
            ) -> str:
                del step, message, cancel, progress, store, cwd
                ran_events.append(run.event_id)
                if run.event_id == ev1:
                    first_started.set()
                    release_first.wait(timeout=5.0)
                return f"done-{run.event_id}"

            bus = EventBus()
            engine = WorkflowEngine(
                db_path=db_path,
                config_path=cfg_path,
                event_bus=bus,
                step_executor=fake_agent,
            )
            poller = BackgroundPoller(
                config_path=cfg_path,
                event_bus=bus,
                auto_poll_enabled=False,
                engine=engine,
            )
            engine.set_on_slot_free(poller.notify_slot_free)
            try:
                dispatched, errors = poller.dispatch_pending()
                self.assertEqual((dispatched, errors), (1, 0))
                self.assertTrue(first_started.wait(timeout=3.0))

                # Second item stays pending while the single concurrency slot is busy.
                with Store(db_path) as store:
                    self.assertEqual(store.get_event(ev2).status, "pending")  # type: ignore[union-attr]

                # Releasing the first run must automatically drain the second item!
                release_first.set()
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    with Store(db_path) as store:
                        e1 = store.get_event(ev1)
                        e2 = store.get_event(ev2)
                    if e1 and e2 and e1.status == "done" and e2.status == "done":
                        break
                    time.sleep(0.02)
                self.assertEqual(ran_events, [ev1, ev2])
            finally:
                release_first.set()
                poller.stop()
                engine.shutdown()

    def test_wait_refresh_context_and_conversation_history_templates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "config.toml"
            cfg_path.write_text(f'data_dir = "{root}"\n', encoding="utf-8")
            db_path = root / "state.db"

            with Store(db_path) as store:
                store.record_events(
                    [
                        PollEvent(
                            source="github",
                            external_id="gh:org/repo#9:t1",
                            event_type="pr_review",
                            title="Earlier thread item",
                            occurred_at="2026-12-10T09:00:00Z",
                            author="maya",
                            conversation_key="github:org/repo#9",
                            payload={"repo": "org/repo", "body": "Initial PR opened"},
                        ),
                        PollEvent(
                            source="github",
                            external_id="gh:org/repo#9:t2",
                            event_type="pr_review",
                            title="Follow-up question",
                            occurred_at="2026-12-10T10:00:00Z",
                            author="alex",
                            conversation_key="github:org/repo#9",
                            payload={
                                "repo": "org/repo",
                                "body": "Initial question",
                                "history": [
                                    canonical_message(
                                        msg_id="h1",
                                        author="maya",
                                        occurred_at="2026-12-10T09:30:00Z",
                                        text="Earlier review comment",
                                    )
                                ],
                                "messages": [
                                    canonical_message(
                                        msg_id="m1",
                                        author="alex",
                                        occurred_at="2026-12-10T10:00:00Z",
                                        text="Initial question",
                                    )
                                ],
                            },
                        ),
                    ]
                )
                evs = sorted(store.list_events(), key=lambda e: e.id)
                ev1_id, ev2_id = evs[0].id, evs[1].id
                prior_run = store.create_run(
                    ev1_id,
                    "triage",
                    "Triage",
                    [{"id": "s1", "name": "S1", "runner": "condition"}],
                )
                store.finish_step(
                    prior_run.id,
                    0,
                    step_status="completed",
                    run_status="completed",
                    next_step=1,
                    output_text="Earlier reply",
                    final_output="Earlier reply",
                    finished=True,
                )

            seen_prompts: list[str] = []

            def fake_agent(
                run: WorkflowRun,
                step: WorkflowStep,
                message: str,
                cancel: threading.Event,
                progress: ProgressCallback,
                store: Store,
                cwd: Path | None,
            ) -> str:
                del run, step, cancel, progress, store, cwd
                seen_prompts.append(message)
                return "drafted"

            def fake_hydrate(event: Any, config: Any) -> dict[str, Any]:
                del config
                updated = dict(event.payload)
                updated["messages"] = [
                    *updated.get("messages", []),
                    canonical_message(
                        msg_id="m2",
                        author="alex",
                        occurred_at="2026-12-10T10:00:30Z",
                        text="Second message during wait",
                    ),
                ]
                return updated

            engine = WorkflowEngine(
                db_path=db_path,
                config_path=cfg_path,
                event_bus=EventBus(),
                step_executor=fake_agent,
            )
            try:
                with patch.object(POLLERS["github"], "hydrate_event", side_effect=fake_hydrate):
                    run = engine.start_run(
                        event_id=ev2_id,
                        workflow_slug="wait_refresh",
                        workflow_label="Wait Refresh",
                        steps=[
                            {
                                "id": "w",
                                "name": "Settle",
                                "runner": "wait",
                                "settings": {"seconds": 0.05, "refresh_context": True},
                            },
                            {
                                "id": "reply",
                                "name": "Reply",
                                "runner": "agent",
                                "harness": "codex",
                                "prompt": (
                                    "msgs={{ event.messages | length }} "
                                    "hist={{ previous_messages | length }}:"
                                    "{{ event.history[0].text }} "
                                    "prior={{ conversation.prior_events | length }} "
                                    "prior_run={{ conversation.prior_runs[0].final_output }} "
                                    "last={{ event.messages[-1].text }}"
                                ),
                            },
                        ],
                    )
                    done = _wait_run(db_path, run.id, {"completed"}, timeout=5.0)
                    self.assertEqual(done.status, "completed")
                    self.assertEqual(len(seen_prompts), 1)
                    self.assertIn("msgs=2", seen_prompts[0])
                    self.assertIn("hist=1:Earlier review comment", seen_prompts[0])
                    self.assertIn("prior=1", seen_prompts[0])
                    self.assertIn("prior_run=Earlier reply", seen_prompts[0])
                    self.assertIn("last=Second message during wait", seen_prompts[0])
                    self.assertIn("Second message during wait", seen_prompts[0])
            finally:
                engine.shutdown()

    def test_background_poller_wakes_when_debounced_event_becomes_ready(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "config.toml"
            write_private(
                cfg_path,
                patch_toml_sections(
                    f'data_dir = "{root}"\n',
                    {
                        "github": {"enabled": True, "username": "alice"},
                        "server": {"max_parallel_runs": 2, "auto_poll": False},
                        "server.triggers": {"github": "auto_wf"},
                    },
                ),
            )
            db_path = root / "state.db"
            with Store(db_path) as store:
                store.upsert_workflow(
                    "auto_wf",
                    "Auto WF",
                    "",
                    None,
                    [{"id": "c", "name": "Pass", "runner": "condition"}],
                )
                store.record_events(
                    [
                        PollEvent(
                            source="github",
                            external_id="gh:org/repo#99:1",
                            event_type="pr_review",
                            title="Settling PR",
                            occurred_at="2026-12-10T10:00:00Z",
                            conversation_key="github:org/repo#99",
                        )
                    ],
                    debounce_seconds=1,
                    max_wait_seconds=10,
                )
                ev = store.list_events()[0]
                # Tighten ready_at to 250ms from now so the test completes quickly.
                store._conn.execute(
                    "UPDATE events SET ready_at = ? WHERE id = ?",
                    (format_iso_utc(utc_now() + timedelta(milliseconds=250)), ev.id),
                )
                store._conn.commit()
                ev_id = ev.id

            bus = EventBus()
            engine = WorkflowEngine(db_path=db_path, config_path=cfg_path, event_bus=bus)
            poller = BackgroundPoller(
                config_path=cfg_path,
                event_bus=bus,
                auto_poll_enabled=False,
                engine=engine,
            )
            poller.start()
            try:
                # Immediately after start, event should still be pending (settling).
                with Store(db_path) as store:
                    self.assertEqual(store.get_event(ev_id).status, "pending")  # type: ignore[union-attr]

                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    with Store(db_path) as store:
                        cur = store.get_event(ev_id)
                    if cur is not None and cur.status == "done":
                        break
                    time.sleep(0.03)
                with Store(db_path) as store:
                    final = store.get_event(ev_id)
                assert final is not None
                self.assertEqual(final.status, "done")
            finally:
                poller.stop()
                engine.shutdown()


if __name__ == "__main__":
    unittest.main()
