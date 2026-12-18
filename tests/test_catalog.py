"""Unit tests for Conclave harness and decision provider model catalogs."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from vigil.catalog import (
    clear_catalog_cache,
    harness_catalog,
    installed_harnesses,
    provider_catalog,
)
from vigil.config import DecisionModel, open_workspace, save_secret
from vigil.http_client import HttpResponse


class CatalogTests(unittest.TestCase):
    def setUp(self) -> None:
        clear_catalog_cache()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(clear_catalog_cache)
        self.root = Path(tmp.name)
        env = patch.dict("os.environ", {"CODEX_HOME": tmp.name, "CLAUDE_CONFIG_DIR": tmp.name})
        env.start()
        self.addCleanup(env.stop)
        which = patch("vigil.catalog.shutil.which", return_value="/mock/cli")
        self.which = which.start()
        self.addCleanup(which.stop)

    def test_require_known_installed_harness_before_calling_any_command(self) -> None:
        self.which.return_value = None
        self.assertFalse(installed_harnesses()["codex"])
        with patch("vigil.catalog.subprocess.run") as run:
            with self.assertRaisesRegex(ValueError, "not installed"):
                harness_catalog("agy")
            with self.assertRaisesRegex(ValueError, "Unknown harness"):
                harness_catalog("other")
            run.assert_not_called()

    def test_codex_visibility_effort_cache_and_refresh(self) -> None:
        cache = self.root / "models_cache.json"
        self.assertIn("enter a model ID", harness_catalog("codex")["detail"])

        model = {
            "slug": "one",
            "display_name": "First",
            "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}],
        }
        cache.write_text(json.dumps({"models": [model, {"slug": "two", "visibility": "hide"}]}))
        first_read = harness_catalog("codex")
        self.assertEqual(
            first_read["models"],
            [{"id": "one", "label": "First", "efforts": ["low", "high"], "effort_baked": False}],
        )

        # Cached until refresh=True
        cache.write_text('{"models":[{"slug":"new"}]}')
        self.assertEqual(harness_catalog("codex")["models"][0]["id"], "one")
        self.assertEqual(harness_catalog("codex", refresh=True)["models"][0]["id"], "new")

        cache.write_text("{")
        self.assertFalse(harness_catalog("codex", refresh=True)["models"])

    def test_claude_catalog(self) -> None:
        path = self.root / "cache" / "model-catalog"
        path.mkdir(parents=True)
        model = {"id": "one", "name": "First", "runtime": {"effort_levels": ["medium"]}}
        (path / "local.json").write_text(json.dumps({"catalog": {"config": {"models": [model]}}}))
        self.assertEqual(
            harness_catalog("claude")["models"],
            [{"id": "one", "label": "First", "efforts": ["medium"], "effort_baked": False}],
        )

    def test_agy_effort_baked_reconciliation_and_ttl_cache(self) -> None:
        with patch("vigil.catalog.subprocess.run") as run:
            run.return_value.stdout = (
                "Not a model\n"
                "gemini-3-pro-high\tGemini 3 Pro (High)\n"
                "gemini-3-flash\tGemini 3 Flash\n"
            )
            run.return_value.stderr = "--effort  Reasoning effort (low|medium|high)"
            agy = harness_catalog("agy")
            self.assertEqual(agy["efforts"], ["low", "medium", "high"])
            by_id = {m["id"]: m for m in agy["models"]}
            self.assertTrue(by_id["gemini-3-pro-high"]["effort_baked"])
            self.assertEqual(by_id["gemini-3-pro-high"]["efforts"], [])
            self.assertFalse(by_id["gemini-3-flash"]["effort_baked"])
            self.assertEqual(by_id["gemini-3-flash"]["efforts"], ["low", "medium", "high"])

            # Second call hits TTL cache and does not re-invoke subprocess.
            call_count = run.call_count
            harness_catalog("agy")
            self.assertEqual(run.call_count, call_count)

            # refresh=True bypasses TTL cache.
            run.side_effect = subprocess.TimeoutExpired("models", 12)
            timed_out = harness_catalog("agy", refresh=True)
            self.assertIn("timed out", timed_out["detail"])

    def test_opencode_and_provider_catalog(self) -> None:
        with patch("vigil.catalog.subprocess.run") as run:
            run.return_value.stdout = "Info\nprovider/id:latest\n"
            run.return_value.stderr = ""
            self.assertEqual(
                harness_catalog("opencode")["models"][0]["id"],
                "provider/id:latest",
            )

        cfg = open_workspace(self.root / "config.toml")
        save_secret(cfg, "MODEL_KEY", "example-key")
        spec = DecisionModel("Test", "gemini", "x", "https://example.test", "MODEL_KEY")

        def transport(url: str, **kwargs: Any) -> HttpResponse:
            self.assertNotIn("example-key", url)
            headers = kwargs["headers"]
            if url.endswith("/v1beta/models"):
                self.assertEqual(headers["x-goog-api-key"], "example-key")
                data: dict[str, Any] = {
                    "models": [{"name": "models/generic"}],
                    "nextPageToken": "a+b",
                }
            elif url.endswith("pageToken=a%2Bb"):
                data = {"models": [{"name": "models/gemini-decision-future"}]}
            else:
                self.assertEqual(url, "https://example.test/v1/models")
                self.assertEqual(headers["Authorization"], "Bearer example-key")
                data = {"data": [{"id": "beta"}, {"id": "alpha"}, {"id": "beta"}]}
            return HttpResponse(200, {}, json.dumps(data).encode())

        self.assertEqual(provider_catalog(cfg, spec, transport), ["gemini-decision-future"])
        spec.provider = "openai"
        spec.base_url += "/v1"
        self.assertEqual(provider_catalog(cfg, spec, transport), ["alpha", "beta"])


if __name__ == "__main__":
    unittest.main()
