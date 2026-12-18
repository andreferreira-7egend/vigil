"""HTTP + SSE integration tests for the local Vigil dashboard server."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from unittest.mock import patch

from conclave import state as conclave_state

from vigil.runner import ProgressCallback
from vigil.server import DashboardApp
from vigil.sources.base import PollEvent
from vigil.store import Store, WorkflowRun, WorkflowStep


def _http_json(
    base_url: str,
    path: str,
    *,
    method: str = "GET",
    body: dict[str, Any] | None = None,
) -> tuple[int, Any]:
    raw = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Accept": "application/json"}
    if raw is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(f"{base_url}{path}", data=raw, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class DashboardServerTest(unittest.TestCase):
    def test_dashboard_http_sse_workflows_transcript_and_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "config.toml"
            cfg_path.write_text(f'data_dir = "{root}"\n', encoding="utf-8")
            db_path = root / "state.db"
            children_dir = root / "children"

            with Store(db_path) as store:
                store.record_events(
                    [
                        PollEvent(
                            source="slack",
                            external_id="dm:C1:1",
                            event_type="dm",
                            title="Can we enable strict CSP?",
                            occurred_at="2026-12-11T10:00:00Z",
                            author="pm",
                            url="https://slack.com/archives/C1/p1",
                            payload={"text": "Can we enable strict CSP?", "channel": "security"},
                        )
                    ]
                )

            def fake_step_executor(
                run: WorkflowRun,
                step: WorkflowStep,
                message: str,
                cancel_event: threading.Event,
                on_progress: ProgressCallback,
                store: Store,
                default_cwd: Path | None,
            ) -> str:
                del message, cancel_event, default_cwd
                child_id = step.conclave_child_id or f"child-{run.id}-{step.step_index}"
                if not step.conclave_child_id:
                    store.set_step_child(run.id, step.step_index, child_id)
                turn_dir = children_dir / child_id / "turns" / str(max(1, step.turn_number))
                turn_dir.mkdir(parents=True, exist_ok=True)
                (children_dir / child_id / "meta.json").write_text(
                    json.dumps({"harness": step.harness or "claude", "model": "claude-sonnet"}),
                    encoding="utf-8",
                )
                (turn_dir / "stream").write_text(
                    "\n".join(
                        [
                            json.dumps(
                                {
                                    "type": "assistant",
                                    "message": {
                                        "content": [
                                            {"type": "thinking", "thinking": "Checking headers"},
                                            {
                                                "type": "tool_use",
                                                "id": "t1",
                                                "name": "Read",
                                                "input": {"file_path": "csp.conf"},
                                            },
                                        ]
                                    },
                                }
                            ),
                            json.dumps(
                                {
                                    "type": "user",
                                    "message": {
                                        "content": [
                                            {
                                                "type": "tool_result",
                                                "tool_use_id": "t1",
                                                "content": "default-src 'self'",
                                            }
                                        ]
                                    },
                                }
                            ),
                            json.dumps(
                                {
                                    "type": "result",
                                    "total_cost_usd": 0.004,
                                    "usage": {"input_tokens": 500, "output_tokens": 120},
                                    "result": f"result-{step.name}-turn{step.turn_number}",
                                }
                            ),
                        ]
                    )
                    + "\n",
                    encoding="utf-8",
                )
                on_progress(f"step {step.step_index} running")
                return f"result-{step.name}-turn{step.turn_number}"

            with (
                patch.object(conclave_state, "CHILDREN", children_dir),
                patch(
                    "vigil.catalog.shutil.which",
                    side_effect=lambda name: "/mock/codex" if name == "codex" else None,
                ),
            ):
                app = DashboardApp(
                    config_path=cfg_path,
                    host="127.0.0.1",
                    port=0,
                    auto_poll=False,
                    start_poller=False,
                    step_executor=fake_step_executor,
                )
                host, port = app.bind()
                base_url = f"http://{host}:{port}"
                srv_thread = threading.Thread(target=app.serve_forever, daemon=True)
                srv_thread.start()
                try:
                    # HTML & static assets
                    with urllib.request.urlopen(f"{base_url}/", timeout=5.0) as resp:
                        self.assertEqual(resp.status, 200)
                        html = resp.read().decode("utf-8")
                    self.assertIn("<title>Vigil</title>", html)
                    with urllib.request.urlopen(
                        f"{base_url}/static/dashboard.js", timeout=5.0
                    ) as js_resp:
                        self.assertEqual(js_resp.status, 200)
                        self.assertGreater(len(js_resp.read()), 100)

                    # SSE initial poll_status frame
                    with urllib.request.urlopen(
                        f"{base_url}/api/stream?compact=1", timeout=5.0
                    ) as sse:
                        first_line = sse.readline().decode("utf-8").strip()
                        second_line = sse.readline().decode("utf-8").strip()
                    self.assertEqual(first_line, "event: poll_status")
                    self.assertTrue(second_line.startswith("data: "))

                    # State, source schemas, and discovered fields
                    status, state_data = _http_json(base_url, "/api/state")
                    self.assertEqual(status, 200)
                    self.assertIn("claude", state_data["harnesses"])
                    self.assertTrue(
                        any(s["name"] == "github" for s in state_data["source_schemas"])
                    )
                    self.assertEqual(state_data["counts"]["inbox"], 1)
                    self.assertEqual(state_data["counts"]["pending"], 1)

                    status, fields = _http_json(base_url, "/api/sources/slack/fields")
                    self.assertEqual(status, 200)
                    self.assertIn("channel", fields["discovered_keys"])
                    self.assertTrue(any(f["key"] == "text" for f in fields["fields"]))

                    _, inbox = _http_json(base_url, "/api/events?bucket=inbox")
                    self.assertEqual(len(inbox["items"]), 1)
                    ev_id = inbox["items"][0]["id"]

                    # Save workflow with uninstalled harness: non-blocking warning
                    status, saved = _http_json(
                        base_url,
                        "/api/workflows",
                        method="POST",
                        body={
                            "slug": "csp_audit",
                            "label": "CSP Audit",
                            "max_turns": 6,
                            "steps": [
                                {
                                    "id": "inspect",
                                    "name": "Inspect",
                                    "runner": "agent",
                                    "harness": "claude",
                                    "pause_after": True,
                                    "max_repair_turns": 2,
                                },
                                {
                                    "id": "reply",
                                    "name": "Reply",
                                    "runner": "agent",
                                    "harness": "codex",
                                    "pause_after": False,
                                    "prompt": "{% if vars.note %}Note: {{ vars.note }}{% endif %}",
                                },
                            ],
                        },
                    )
                    self.assertEqual(status, 200)
                    self.assertTrue(any("not installed" in w for w in saved["warnings"]))
                    csp = next(w for w in saved["workflows"] if w["slug"] == "csp_audit")
                    self.assertEqual(csp["max_turns"], 6)

                    # Walk run: waiting_review -> transcript -> vars -> continue -> goto -> exit
                    code, started = _http_json(
                        base_url,
                        f"/api/events/{ev_id}/runs",
                        method="POST",
                        body={"workflow_slug": "csp_audit"},
                    )
                    self.assertEqual(code, 201)
                    run_id = started["run"]["id"]

                    deadline = time.monotonic() + 5.0
                    rdata: dict[str, Any] = {}
                    while time.monotonic() < deadline:
                        _, rdata = _http_json(base_url, f"/api/runs/{run_id}")
                        if rdata["run"]["status"] == "waiting_review":
                            break
                        time.sleep(0.02)
                    self.assertEqual(rdata["run"]["status"], "waiting_review")

                    # Transcript endpoint returns structured entries & usage meta
                    t_status, transcript = _http_json(
                        base_url, f"/api/runs/{run_id}/steps/0/transcript"
                    )
                    self.assertEqual(t_status, 200)
                    self.assertEqual(transcript["meta"]["tokens_used"], 620)
                    self.assertAlmostEqual(transcript["meta"]["cost_usd"], 0.004)
                    kinds = [e["kind"] for e in transcript["entries"]]
                    self.assertIn("thought", kinds)
                    self.assertIn("tool", kinds)

                    _, updated_vars = _http_json(
                        base_url,
                        f"/api/runs/{run_id}/vars",
                        method="POST",
                        body={"step_index": 0, "variables": {"note": "Checked manually"}},
                    )
                    self.assertEqual(updated_vars["run"]["vars"]["note"], "Checked manually")

                    _http_json(
                        base_url,
                        f"/api/runs/{run_id}/continue",
                        method="POST",
                        body={"steering": "No inline scripts"},
                    )
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline:
                        _, rdata = _http_json(base_url, f"/api/runs/{run_id}")
                        if rdata["run"]["status"] == "completed":
                            break
                        time.sleep(0.02)
                    self.assertEqual(rdata["run"]["status"], "completed")
                    self.assertEqual(rdata["run"]["final_output"], "result-Reply-turn1")

                    _http_json(
                        base_url,
                        f"/api/runs/{run_id}/goto",
                        method="POST",
                        body={
                            "step_index": 0,
                            "feedback": "Recheck headers",
                            "resume_session": True,
                        },
                    )
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline:
                        _, rdata = _http_json(base_url, f"/api/runs/{run_id}")
                        if (
                            rdata["run"]["status"] == "waiting_review"
                            and rdata["run"]["steps"][0]["turn_number"] == 2
                        ):
                            break
                        time.sleep(0.02)
                    self.assertEqual(
                        rdata["run"]["steps"][0]["output_text"], "result-Inspect-turn2"
                    )

                    _, exited = _http_json(
                        base_url,
                        f"/api/runs/{run_id}/exit",
                        method="POST",
                        body={"keep_output": True, "event_status": "done"},
                    )
                    self.assertEqual(exited["run"]["status"], "exited_early")

                    _, detail = _http_json(base_url, f"/api/events/{ev_id}")
                    self.assertEqual(detail["event"]["status"], "done")

                    # Preview: single-step mode AND full workflow trace mode
                    _, pv_step = _http_json(
                        base_url,
                        "/api/workflows/preview",
                        method="POST",
                        body={
                            "mode": "step",
                            "steps": [
                                {
                                    "id": "verify",
                                    "name": "Verify",
                                    "runner": "agent",
                                    "harness": "codex",
                                    "outputs": {"verdict": {"type": "enum", "values": ["a", "b"]}},
                                    "routes": [
                                        {
                                            "when": "verdict == 'a'",
                                            "action": "goto",
                                            "target": "reply",
                                        }
                                    ],
                                },
                                {
                                    "id": "reply",
                                    "name": "Reply",
                                    "runner": "agent",
                                    "harness": "codex",
                                    "prompt": "Got verdict {{ vars.verdict }}",
                                },
                            ],
                            "step_index": 0,
                            "event_id": ev_id,
                            "sample_vars": {"verdict": "a"},
                        },
                    )
                    self.assertTrue(pv_step["valid"])
                    self.assertIn("<handoff_contract>", pv_step["rendered_prompt"])
                    self.assertEqual(pv_step["matched_route"]["target"], "reply")

                    _, pv_trace = _http_json(
                        base_url,
                        "/api/workflows/preview",
                        method="POST",
                        body={
                            "mode": "workflow",
                            "steps": [
                                {
                                    "id": "map",
                                    "name": "Map",
                                    "runner": "condition",
                                    "settings": {
                                        "fields": {"chan": {"slack": "{{ event.payload.channel }}"}}
                                    },
                                    "routes": [
                                        {
                                            "when": "vars.chan == 'security'",
                                            "action": "goto",
                                            "target": "esc",
                                        }
                                    ],
                                },
                                {
                                    "id": "normal",
                                    "name": "Normal",
                                    "runner": "agent",
                                    "harness": "codex",
                                },
                                {
                                    "id": "esc",
                                    "name": "Escalate",
                                    "runner": "wait",
                                    "settings": {},
                                },
                            ],
                            "event_id": ev_id,
                        },
                    )
                    self.assertTrue(pv_trace["valid"])
                    self.assertEqual([t["step_id"] for t in pv_trace["trace"]], ["map", "esc"])
                    self.assertEqual(pv_trace["final_status"], "waiting_review")
                    self.assertEqual(pv_trace["trace"][0]["mapped"]["chan"], "security")
                    self.assertEqual(pv_trace["vars"]["chan"], "security")

                    # Invalid route target reported cleanly
                    _, pv_bad = _http_json(
                        base_url,
                        "/api/workflows/preview",
                        method="POST",
                        body={
                            "mode": "step",
                            "steps": [
                                {
                                    "id": "v",
                                    "name": "Verify",
                                    "runner": "agent",
                                    "harness": "codex",
                                    "routes": [
                                        {"when": "true", "action": "goto", "target": "NoSuchStep"}
                                    ],
                                }
                            ],
                            "step_index": 0,
                        },
                    )
                    self.assertFalse(pv_bad["valid"])
                    self.assertIn("Unknown target step", pv_bad["issues"][0]["message"])

                    # Config patch + trigger protection on workflow DELETE
                    _, cfg_patch = _http_json(
                        base_url,
                        "/api/config",
                        method="POST",
                        body={
                            "updates": {
                                "server": {"poll_interval_seconds": 90},
                                "server.triggers": {"slack": "csp_audit"},
                                "ado": {"projects": ["Core", "Web"]},
                            }
                        },
                    )
                    self.assertTrue(cfg_patch["saved"])
                    self.assertEqual(cfg_patch["summary"]["server"]["poll_interval_seconds"], 90)

                    del_status, del_err = _http_json(
                        base_url, "/api/workflows/csp_audit", method="DELETE"
                    )
                    self.assertEqual(del_status, 409)
                    self.assertIn("Remove triggers", del_err["error"])

                    # Clear trigger, then delete succeeds
                    _http_json(
                        base_url,
                        "/api/config",
                        method="POST",
                        body={"updates": {"server.triggers": {"slack": ""}}},
                    )
                    del_ok, del_body = _http_json(
                        base_url, "/api/workflows/csp_audit", method="DELETE"
                    )
                    self.assertEqual(del_ok, 200)
                    self.assertTrue(del_body["deleted"])

                    # Secrets save & remove
                    s_code, s_res = _http_json(
                        base_url,
                        "/api/secrets",
                        method="POST",
                        body={"name": "GEMINI_API_KEY", "value": "secret-val"},
                    )
                    self.assertEqual(s_code, 200)
                    self.assertEqual(s_res["secrets"]["GEMINI_API_KEY"], "saved")

                    s_code2, s_res2 = _http_json(
                        base_url,
                        "/api/secrets",
                        method="POST",
                        body={"name": "GEMINI_API_KEY", "remove": True},
                    )
                    self.assertEqual(s_code2, 200)
                    self.assertNotIn("GEMINI_API_KEY", s_res2["secrets"])

                    # Poller toggle + counts
                    p_code, p_res = _http_json(
                        base_url, "/api/poller/toggle", method="POST", body={"enabled": True}
                    )
                    self.assertEqual(p_code, 200)
                    self.assertTrue(p_res["poller"]["auto_enabled"])

                    c_code, counts = _http_json(base_url, "/api/counts")
                    self.assertEqual(c_code, 200)
                    self.assertEqual(counts["done"], 1)
                    self.assertEqual(counts["inbox"], 0)
                finally:
                    app.shutdown()
                    srv_thread.join(timeout=5.0)

    def test_failed_in_inbox_status_guard_dispatch_and_batch_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "config.toml"
            cfg_path.write_text(f'data_dir = "{root}"\n', encoding="utf-8")
            db_path = root / "state.db"

            with Store(db_path) as store:
                store.upsert_workflow(
                    "quick",
                    "Quick",
                    "",
                    None,
                    [{"id": "c", "name": "Check", "runner": "condition"}],
                )
                store.record_events(
                    [
                        PollEvent(
                            source="slack",
                            external_id="m1",
                            event_type="dm",
                            title="First in convo",
                            occurred_at="2026-12-11T10:00:00Z",
                            author="maya",
                            conversation_key="slack:D1",
                            payload={"text": "First"},
                        ),
                        PollEvent(
                            source="slack",
                            external_id="m2",
                            event_type="dm",
                            title="Second in convo",
                            occurred_at="2026-12-11T10:05:00Z",
                            author="maya",
                            conversation_key="slack:D1",
                            payload={"text": "Second"},
                        ),
                    ]
                )
                store.record_events(
                    [
                        PollEvent(
                            source="github",
                            external_id="g1",
                            event_type="pr_review",
                            title="Settling PR",
                            occurred_at="2026-12-11T10:10:00Z",
                            author="alex",
                            conversation_key="github:org/repo#1",
                            payload={"body": "Waiting"},
                        )
                    ],
                    debounce_seconds=120,
                    max_wait_seconds=300,
                )
                evs = sorted(store.list_events(), key=lambda e: e.id)
                ev1_id, ev2_id, ev3_id = evs[0].id, evs[1].id, evs[2].id
                store.set_event_status(ev1_id, "failed", error="boom")

            app = DashboardApp(
                config_path=cfg_path,
                host="127.0.0.1",
                port=0,
                auto_poll=False,
                start_poller=False,
            )
            host, port = app.bind()
            base_url = f"http://{host}:{port}"
            srv_thread = threading.Thread(target=app.serve_forever, daemon=True)
            srv_thread.start()
            try:
                # Failed item is included in Active Inbox count and listing.
                code, counts = _http_json(base_url, "/api/counts")
                self.assertEqual(code, 200)
                self.assertEqual(counts["failed"], 1)
                self.assertEqual(counts["inbox"], 3)

                _, inbox = _http_json(base_url, "/api/events?bucket=inbox")
                self.assertEqual({i["id"] for i in inbox["items"]}, {ev1_id, ev2_id, ev3_id})

                # Event detail returns prior_events sharing conversation_key.
                _, detail = _http_json(base_url, f"/api/events/{ev2_id}")
                self.assertEqual([e["id"] for e in detail["prior_events"]], [ev1_id])

                # System-managed statuses are rejected on the user status endpoint.
                bad_code, bad_body = _http_json(
                    base_url,
                    f"/api/events/{ev2_id}/status",
                    method="POST",
                    body={"status": "failed"},
                )
                self.assertEqual(bad_code, 400)
                self.assertIn("cannot be set manually", bad_body["error"])

                # Dispatch now clears ready_at on settling event.
                d_code, d_body = _http_json(
                    base_url, f"/api/events/{ev3_id}/dispatch", method="POST", body={}
                )
                self.assertEqual(d_code, 200)
                self.assertEqual(d_body["released"], 1)
                _, ev3_detail = _http_json(base_url, f"/api/events/{ev3_id}")
                self.assertIsNone(ev3_detail["event"]["ready_at"])

                # Batch status change updates multiple events atomically.
                b_code, b_body = _http_json(
                    base_url,
                    "/api/events/batch",
                    method="POST",
                    body={"event_ids": [ev1_id, ev2_id], "action": "status", "status": "done"},
                )
                self.assertEqual(b_code, 200)
                self.assertEqual(b_body["updated_ids"], [ev1_id, ev2_id])
                _, mid_counts = _http_json(base_url, "/api/counts")
                self.assertEqual(mid_counts["done"], 2)
                self.assertEqual(mid_counts["inbox"], 1)

                # Batch run starts workflows for all selected events.
                r_code, r_body = _http_json(
                    base_url,
                    "/api/events/batch",
                    method="POST",
                    body={"event_ids": [ev3_id], "action": "run", "workflow_slug": "quick"},
                )
                self.assertEqual(r_code, 200)
                self.assertEqual(len(r_body["started"]), 1)
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    _, st = _http_json(base_url, f"/api/events/{ev3_id}")
                    if st["event"]["status"] == "done":
                        break
                    time.sleep(0.02)
                _, final_counts = _http_json(base_url, "/api/counts")
                self.assertEqual(final_counts["done"], 3)
                self.assertEqual(final_counts["inbox"], 0)
            finally:
                app.shutdown()
                srv_thread.join(timeout=5.0)


if __name__ == "__main__":
    unittest.main()
