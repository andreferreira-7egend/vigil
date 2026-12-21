"""Offline dashboard server fixture used by Playwright end-to-end tests."""

from __future__ import annotations

import json
import os
import tempfile
import threading
from pathlib import Path
from typing import Any
from unittest.mock import patch

from conclave import state

from vigil.runner import ProgressCallback
from vigil.server import DashboardApp
from vigil.sources import POLLERS
from vigil.sources.base import CheckResult, PollEvent, PollResult, canonical_message
from vigil.store import Store, WorkflowRun, WorkflowStep


def fake_agent(
    run: WorkflowRun,
    step: WorkflowStep,
    message: str,
    cancel: threading.Event,
    progress: ProgressCallback,
    store: Store,
    cwd: Path | None,
) -> str:
    del message, cancel, cwd
    child = f"fake-{run.id}-{step.step_index}"
    root = Path(state.CHILDREN) / child
    turn = root / "turns" / str(max(1, step.turn_number))
    turn.mkdir(parents=True, exist_ok=True)
    (root / "meta.json").write_text(
        json.dumps({"harness": "claude", "model": step.model or "model-from-cli"}),
        encoding="utf-8",
    )
    store.set_step_child(run.id, step.step_index, child)

    events = [
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "thinking",
                        "thinking": (
                            "Inspecting middleware config and changelog entries "
                            "before proposing a clean update."
                        ),
                    },
                    {
                        "type": "tool_use",
                        "id": "t1",
                        "name": "Read",
                        "input": {"file_path": "src/security/csp.ts"},
                    },
                ]
            },
        },
        {
            "type": "user",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t1",
                        "content": "export const csp = \"default-src 'self'\";",
                    }
                ]
            },
        },
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "t2",
                        "name": "Bash",
                        "input": {"command": "git log -n 3 --oneline"},
                    }
                ]
            },
        },
        {
            "type": "user",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t2",
                        "content": "a1b2c3d tighten security headers",
                    }
                ]
            },
        },
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "t3",
                        "name": "Edit",
                        "input": {
                            "file_path": "src/security/csp.ts",
                            "old_string": "default-src 'self'",
                            "new_string": "default-src 'self'; object-src 'none'",
                        },
                    }
                ]
            },
        },
        {
            "type": "user",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t3",
                        "content": "Updated src/security/csp.ts",
                    }
                ]
            },
        },
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "t4",
                        "name": "Read",
                        "input": {"file_path": "CHANGELOG.md"},
                    }
                ]
            },
        },
        {
            "type": "user",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t4",
                        "content": "## Unreleased\n- Tightened default CSP headers",
                    }
                ]
            },
        },
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "t5",
                        "name": "Bash",
                        "input": {"command": "npm test -- csp"},
                    }
                ]
            },
        },
        {
            "type": "user",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t5",
                        "content": "PASS src/security/csp.test.ts",
                    }
                ]
            },
        },
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "text",
                        "text": (
                            "Verified the CSP policy and drafted an updated response "
                            "with `object-src 'none'`."
                        ),
                    }
                ]
            },
        },
        {
            "type": "result",
            "total_cost_usd": 0.0124,
            "usage": {"input_tokens": 1840, "output_tokens": 420},
            "result": "Agent finished",
        },
    ]
    (turn / "stream").write_text(
        "\n".join(json.dumps(ev) for ev in events) + "\n",
        encoding="utf-8",
    )
    progress("Checking the changelog")
    if step.outputs and step.result_file:
        out_values: dict[str, str] = {}
        for key, spec in step.outputs.items():
            if spec.get("type") == "enum" and spec.get("values"):
                out_values[key] = str(spec["values"][0])
            else:
                out_values[key] = "Agent draft"
        Path(step.result_file).write_text(json.dumps(out_values), encoding="utf-8")
    return "Agent finished"


def fake_poll(store: Store, *args: Any) -> PollResult:
    del args
    event = PollEvent(
        "github",
        "one",
        "mention",
        "Please review this change",
        "2026-01-01T10:00:00Z",
        author="Sender",
        url="https://github.com/test/app/pull/42",
        payload={
            "repo": "test/app",
            "reason": "mention",
            "body": "Please check the CSP headers and rate limit configuration.",
        },
    )
    n, _ = store.record_events([event])
    return PollResult(source="github", inserted=n)


def fake_github_doctor(*args: Any, **kwargs: Any) -> CheckResult:
    del args, kwargs
    return CheckResult(source="github", ok=True, detail="Connected as @demo", identity="@demo")


def fake_slack_poll(store: Store, *args: Any) -> PollResult:
    del args
    base_events = [
        PollEvent(
            "slack",
            "slack-ops-1",
            "mention",
            "Deploy window confirmation",
            "2026-01-02T09:00:00Z",
            author="Maya",
            url="https://demo.slack.com/archives/COPS/p1",
            conversation_key="slack:COPS",
            payload={
                "channel_id": "COPS",
                "channel_name": "#ops",
                "text": "Are we still targeting 16:00 UTC for the rollout?",
                "messages": [
                    canonical_message(
                        msg_id="1700000100.0001",
                        author="Maya",
                        occurred_at="2026-01-02T09:00:00Z",
                        text="Are we still targeting 16:00 UTC for the rollout?",
                    )
                ],
            },
        ),
        PollEvent(
            "slack",
            "slack-ops-2",
            "mention",
            "Auth callback retry loop",
            "2026-01-02T09:30:00Z",
            author="Alex",
            url="https://demo.slack.com/archives/COPS/p2",
            conversation_key="slack:COPS",
            payload={
                "channel_id": "COPS",
                "channel_name": "#ops",
                "text": "Staging callback hit 3 retries before succeeding.",
                "history": [
                    canonical_message(
                        msg_id="1700000100.0001",
                        author="Maya",
                        occurred_at="2026-01-02T09:00:00Z",
                        text="Are we still targeting 16:00 UTC for the rollout?",
                    )
                ],
                "messages": [
                    canonical_message(
                        msg_id="1700000200.0002",
                        author="Alex",
                        occurred_at="2026-01-02T09:30:00Z",
                        text="Staging callback hit 3 retries before succeeding.",
                    )
                ],
            },
        ),
        PollEvent(
            "slack",
            "slack-failed-1",
            "dm",
            "Webhook signature mismatch",
            "2026-01-02T09:45:00Z",
            author="Jordan",
            url="https://demo.slack.com/archives/D1/p3",
            conversation_key="slack:D1",
            payload={
                "channel_id": "D1",
                "channel_name": "DM · Jordan",
                "text": "Seeing HMAC mismatch on staging webhooks.",
            },
        ),
    ]
    n1, _ = store.record_events(base_events)
    if n1 > 0:
        for ev in store.list_events(limit=20):
            if ev.external_id == "slack-failed-1":
                store.set_event_status(ev.id, "failed", error="Decision model rate limited")

    burst_events = [
        PollEvent(
            "slack",
            "slack-burst-1",
            "dm",
            "Can we pause rollout?",
            "2026-01-02T10:00:00Z",
            author="Sam",
            url="https://demo.slack.com/archives/D2/p4",
            conversation_key="slack:D2",
            payload={
                "channel_id": "D2",
                "channel_name": "DM · Sam",
                "text": "Can we pause rollout for 10 mins?",
                "messages": [
                    canonical_message(
                        msg_id="1700000300.0001",
                        author="Sam",
                        occurred_at="2026-01-02T10:00:00Z",
                        text="Can we pause rollout for 10 mins?",
                    )
                ],
            },
        ),
        PollEvent(
            "slack",
            "slack-burst-2",
            "dm",
            "Can we pause rollout?",
            "2026-01-02T10:00:08Z",
            author="Sam",
            url="https://demo.slack.com/archives/D2/p5",
            conversation_key="slack:D2",
            payload={
                "channel_id": "D2",
                "channel_name": "DM · Sam",
                "text": "QA just spotted a token edge case.",
                "messages": [
                    canonical_message(
                        msg_id="1700000308.0002",
                        author="Sam",
                        occurred_at="2026-01-02T10:00:08Z",
                        text="QA just spotted a token edge case.",
                    )
                ],
            },
        ),
    ]
    n2, _ = store.record_events(burst_events, debounce_seconds=120, max_wait_seconds=300)
    return PollResult(source="slack", inserted=n1 + n2)


def fake_slack_doctor(*args: Any, **kwargs: Any) -> CheckResult:
    del args, kwargs
    return CheckResult(source="slack", ok=True, detail="Connected as U_DEMO", identity="U_DEMO")


def fake_decision_call(**kwargs: Any) -> dict[str, Any]:
    questions = kwargs.get("questions") or {}
    answers: dict[str, Any] = {}
    for key, spec in questions.items():
        qtype = spec.get("type")
        if qtype == "choice":
            choices = spec.get("choices") or ["yes"]
            answers[key] = {"choice": choices[0]}
        elif qtype == "score":
            answers[key] = {"score": 4}
        else:
            answers[key] = {"noul": 0.92}
    return {"answers": answers}


def main() -> None:
    port = int(os.environ.get("VIGIL_TEST_PORT", "18976"))
    with (
        tempfile.TemporaryDirectory() as tmp,
        patch.object(state, "CHILDREN", Path(tmp) / "children"),
        patch.object(POLLERS["github"], "poll", fake_poll),
        patch.object(POLLERS["github"], "doctor", fake_github_doctor),
        patch.object(POLLERS["slack"], "poll", fake_slack_poll),
        patch.object(POLLERS["slack"], "doctor", fake_slack_doctor),
        patch(
            "vigil.catalog.shutil.which",
            side_effect=lambda name: {
                "codex": "/mock/codex",
                "sh": "/bin/sh",
                "bash": "/bin/bash",
            }.get(name),
        ),
        patch(
            "vigil.server.handlers.provider_catalog",
            return_value=["gemini-decision-1", "gemini-decision-2"],
        ),
        patch(
            "vigil.server.handlers.harness_catalog",
            return_value={
                "source": "Mock catalog",
                "models": [
                    {
                        "id": "model-from-cli",
                        "label": "Test model",
                        "efforts": ["low", "medium", "high"],
                    }
                ],
                "efforts": ["low", "medium", "high"],
            },
        ),
        patch("vigil.runner.call_decision_model", side_effect=fake_decision_call),
        patch(
            "vigil.server.handlers.call_decision_model",
            side_effect=fake_decision_call,
        ),
    ):
        app = DashboardApp(
            config_path=Path(tmp) / "config.toml",
            port=port,
            auto_poll=False,
            step_executor=fake_agent,
        )
        app.serve_forever()


if __name__ == "__main__":
    main()
