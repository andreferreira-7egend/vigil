"""Unit tests for unified workspace config, .env secrets, decisions, and security boundaries."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from unittest.mock import patch

from vigil.config import (
    DecisionModel,
    load_config,
    open_workspace,
    parse_config_toml,
    patch_toml_sections,
    resolve_secret,
    save_secret,
    secret_status,
)
from vigil.decisions import call_decision_model, validate_answers
from vigil.http_client import HttpResponse
from vigil.server import DashboardApp
from vigil.sources.ado import AdoPoller
from vigil.sources.base import PollEvent
from vigil.sources.github import GitHubPoller
from vigil.store import Store
from vigil.workflow_spec import normalize_steps


class WorkspaceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "config.toml"
        self.path.write_text(f'data_dir = "{self.root}"\n', encoding="utf-8")
        self.cfg = load_config(self.path)
        self.db = self.cfg.db_path

    def test_single_workspace_starts_empty_and_ignores_shell_env(self) -> None:
        with patch.dict(
            "os.environ",
            {
                "XDG_CONFIG_HOME": str(self.root / "cfg"),
                "XDG_DATA_HOME": str(self.root / "share"),
                "VIGIL_CONFIG": "",
                "VIGIL_DATA_DIR": "",
                "GITHUB_TOKEN": "shell-token",
                "ADO_PAT": "shell-pat",
                "GEMINI_API_KEY": "shell-gemini",
            },
        ):
            app = DashboardApp(start_poller=False)
            self.addCleanup(app.shutdown)
            cfg = load_config(app.config_path)
            self.assertEqual(cfg.config_path, self.root / "cfg" / "vigil" / "config.toml")
            self.assertFalse(
                any((cfg.slack.enabled, cfg.ado.enabled, cfg.github.enabled, cfg.vigil.enabled))
            )
            self.assertEqual(cfg.ado.org, "")
            self.assertFalse(cfg.server.triggers)
            self.assertFalse(cfg.server.auto_poll)

            payload = app.state_payload()
            self.assertEqual(payload["settings"]["models"], {})
            self.assertEqual(payload["workflows"], [])
            self.assertEqual(payload["secrets"], {})
            self.assertFalse(any(payload["counts"].values()))
            self.assertEqual(
                {s["name"] for s in payload["source_schemas"]}, {"github", "ado", "slack", "vigil"}
            )

            # Never reads os.environ!
            with self.assertRaises(RuntimeError):
                resolve_secret(cfg, "GEMINI_API_KEY")
            with self.assertRaises(RuntimeError):
                GitHubPoller()._token(cfg)
            self.assertEqual(AdoPoller()._candidate_auth_headers(cfg), [])

            save_secret(cfg, "GITHUB_TOKEN", "saved-in-dotenv")
            self.assertEqual(GitHubPoller()._token(load_config(app.config_path)), "saved-in-dotenv")

    def test_secret_escaping_permissions_rotation_and_removal(self) -> None:
        cfg = open_workspace(self.root / "w" / "config.toml")
        secret_with_quotes = 'p@ss"with\\slash#and=eq'
        save_secret(cfg, "COMPLEX_KEY", secret_with_quotes)
        self.assertEqual(cfg.managed_env.stat().st_mode & 0o777, 0o600)
        self.assertEqual(resolve_secret(cfg, "COMPLEX_KEY"), secret_with_quotes)
        self.assertEqual(secret_status(cfg)["COMPLEX_KEY"], "saved")

        save_secret(cfg, "COMPLEX_KEY", None)
        with self.assertRaises(RuntimeError):
            resolve_secret(cfg, "COMPLEX_KEY")
        with self.assertRaises(ValueError):
            save_secret(cfg, "BAD", "line1\nline2")
        with self.assertRaises(ValueError):
            save_secret(cfg, "BAD=NAME", "ok")

    def test_compact_pages_and_capacity(self) -> None:
        steps = normalize_steps([{"name": "Gate", "runner": "wait"}])
        with Store(self.db) as store:
            store.record_events(
                [
                    PollEvent(source, str(i), "dm", f"Item {i}", "2026-01-03T00:00:00Z")
                    for i, source in enumerate(["slack", "github", "github", "slack"])
                ]
            )
            self.assertEqual(store.claim_for_workflows((), 3), [])
            claimed = store.claim_for_workflows(("github", "slack"), 2)
            self.assertEqual([ev.title for ev in claimed], ["Item 0", "Item 1"])
            for ev in claimed:
                store.create_run(ev.id, "test", "Test", steps)
            self.assertFalse(store.claim_for_workflows(("github",), 2))
            store.finish_step(
                1,
                0,
                step_status="waiting_review",
                run_status="waiting_review",
                next_step=0,
                output_text="",
                finished=False,
            )
            self.assertEqual(store.count_active_runs(), 2)
            self.assertEqual(store.count_active_runs(include_reviews=False), 1)
            self.assertEqual(len(store.claim_for_workflows(("github",), 2)), 1)

            summaries = store.list_runs_with_events(compact=True, offset=1, limit=1)
            self.assertEqual(summaries[0]["event_title"], "Item 0")
            self.assertNotIn("steps", summaries[0])
            items = store.list_events_for_dashboard(compact=True, offset=1, limit=1)
            self.assertEqual(items[0]["title"], "Item 2")
            self.assertNotIn("payload", items[0])

    def test_http_secret_boundary_and_origin_enforcement(self) -> None:
        cfg = self.root / "fresh" / "config.toml"
        with patch.dict("os.environ", {"VIGIL_DATA_DIR": str(self.root)}):
            app = DashboardApp(config_path=cfg, port=0, start_poller=False)
            host, port = app.bind()
            thread = threading.Thread(target=app.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(app.shutdown)
            url = f"http://{host}:{port}"

            req = urllib.request.Request(
                url + "/api/secrets",
                data=b'{"name":"SAMPLE","value":"private-token"}',
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req) as res:
                self.assertEqual(json.load(res)["secrets"]["SAMPLE"], "saved")
            for path in (
                "/api/state",
                "/api/config",
                "/static/dashboard.js",
                "/static/dashboard.css",
            ):
                with urllib.request.urlopen(url + path) as res:
                    self.assertNotIn(b"private-token", res.read())

            req.add_header("Origin", "https://evil.example")
            with self.assertRaises(urllib.error.HTTPError) as err:
                urllib.request.urlopen(req)
            self.assertEqual(err.exception.code, 403)
            with self.assertRaises(urllib.error.HTTPError):
                urllib.request.urlopen(url + "/static/../secrets/.env")

    def test_toml_patch_preserves_comments_and_updates_models_and_triggers(self) -> None:
        text = '# keep comment\n[github]\nreasons = [\n"mention",\n]\n'
        changed = patch_toml_sections(
            text,
            {
                "github": {"reasons": ["author"]},
                "server.triggers": {"github": "triage"},
                "models": {
                    "local": {
                        "label": "Local",
                        "provider": "openai",
                        "model": "llama3.2",
                        "base_url": "http://127.0.0.1:11434/v1",
                    }
                },
            },
        )
        self.assertIn("# keep comment", changed)
        cfg = parse_config_toml(changed, self.path)
        self.assertEqual(cfg.github.reasons, ("author",))
        self.assertEqual(cfg.server.triggers, {"github": "triage"})
        self.assertEqual(cfg.models["local"].model, "llama3.2")

    def test_decision_models_fenced_json_and_daily_limit(self) -> None:
        self.cfg.models["local"] = DecisionModel(
            "Local", "openai", "local-demo", "http://127.0.0.1:1234/v1", daily=1, max_input_chars=3
        )
        questions = {
            "kind": {
                "type": "choice",
                "instructions": "Pick",
                "criteria": {"one": "One", "two": "Two"},
            }
        }
        answer = {"answers": {"kind": {"choice": "two", "confidence": 0.7}}}

        def transport(url: str, **kwargs: Any) -> HttpResponse:
            self.assertEqual(url, "http://127.0.0.1:1234/v1/chat/completions")
            body = json.loads(kwargs["body"])
            self.assertEqual(body["messages"][1]["content"], "ABC")
            # Wrapped in markdown code fences — must be stripped cleanly.
            fenced = f"```json\n{json.dumps(answer)}\n```"
            return HttpResponse(
                200,
                {},
                json.dumps({"choices": [{"message": {"content": fenced}}]}).encode("utf-8"),
            )

        out = call_decision_model(
            config=self.cfg,
            profile="local",
            input_text="ABCDEF",
            questions=questions,
            transport=transport,
        )
        self.assertEqual(out["answers"]["kind"]["choice"], "two")

        with self.assertRaisesRegex(RuntimeError, "Daily request limit"):
            call_decision_model(
                config=self.cfg,
                profile="local",
                input_text="ABC",
                questions=questions,
                transport=transport,
            )

        with self.assertRaises(ValueError):
            validate_answers(questions, {"kind": {"choice": "invalid"}})


if __name__ == "__main__":
    unittest.main()
