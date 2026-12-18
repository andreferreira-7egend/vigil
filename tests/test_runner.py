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
from vigil.sources import POLLERS
from vigil.sources.base import PollEvent, canonical_message
from vigil.store import Store, WorkflowRun, WorkflowStep
from vigil.timeutil import format_iso_utc, utc_now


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
