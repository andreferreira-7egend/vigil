"""Unit tests for Azure DevOps mention polling and CommentCount diff cache."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from vigil.config import AppConfig, save_secret
from vigil.http_client import HttpError, HttpResponse
from vigil.sources.ado import AdoPoller, format_ado_text, html_to_text
from vigil.store import Store
from vigil.timeutil import parse_iso

MY_GUID = "0ec91394-de38-6921-bfd1-3a89b39e13b3"


class FakeAdoTransport:
    def __init__(self) -> None:
        self.comment_calls = 0
        self.rev = 2
        self.comment_count = 2

    def __call__(
        self,
        url: str,
        *,
        method: str = "GET",
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        timeout: float = 20.0,
    ) -> HttpResponse:
        del method, body, timeout
        auth = (headers or {}).get("Authorization", "")
        if "connectionData" in url:
            # First candidate PAT is invalid -> returns 401 so fallback must succeed.
            if auth.endswith("OmJhZA=="):
                raise HttpError(401, url, "Unauthorized")
            return _json_resp(
                {
                    "authenticatedUser": {
                        "id": MY_GUID,
                        "providerDisplayName": "André Ferreira",
                    }
                }
            )

        if "/_apis/wit/wiql" in url:
            return _json_resp({"workItems": [{"id": 40269}, {"id": 40314}]})

        if "/_apis/wit/workitemsbatch" in url:
            return _json_resp(
                {
                    "value": [
                        {
                            "id": 40269,
                            "fields": {
                                "System.Id": 40269,
                                "System.TeamProject": "Unilabs-Portugal",
                                "System.AreaPath": "Unilabs-Portugal",
                                "System.WorkItemType": "Task",
                                "System.Title": "Email objects",
                                "System.State": "Active",
                                "System.ChangedDate": "2026-12-10T14:00:00Z",
                                "System.ChangedBy": {"id": "other-id", "displayName": "PM"},
                                "System.CreatedBy": {"id": "other-id", "displayName": "PM"},
                                "System.AssignedTo": {
                                    "id": MY_GUID,
                                    "displayName": "André Ferreira",
                                },
                                "System.CommentCount": self.comment_count,
                                "System.Rev": self.rev,
                                "System.Description": "<div>Ticket body</div>",
                            },
                        },
                        {
                            "id": 40314,
                            "fields": {
                                "System.Id": 40314,
                                "System.TeamProject": "Footlab",
                                "System.AreaPath": "Footlab",
                                "System.WorkItemType": "Feature",
                                "System.Title": "New site",
                                "System.State": "Active",
                                "System.ChangedDate": "2026-12-10T15:00:00Z",
                                "System.ChangedBy": {"id": "other-id", "displayName": "PM"},
                                "System.CreatedBy": {"id": "other-id", "displayName": "PM"},
                                "System.CommentCount": 1,
                                "System.Rev": 1,
                                "System.Description": f"@<{MY_GUID.upper()}> please check scope",
                            },
                        },
                    ]
                }
            )

        if "/workItems/40269/comments" in url:
            self.comment_calls += 1
            return _json_resp(
                {
                    "comments": [
                        {
                            "id": 18834388,
                            "createdDate": "2026-12-10T13:50:00Z",
                            "modifiedDate": "2026-12-10T13:50:00Z",
                            "createdBy": {"id": "pm-guid", "displayName": "PM User"},
                            "mentions": [],
                            "text": (
                                f'<div><a href="#" data-vss-mention="version:2.0,{MY_GUID}">'
                                "@André Ferreira</a>&nbsp;why did this fail?</div>"
                            ),
                        },
                        {
                            "id": 18834399,
                            "createdDate": "2026-12-10T13:55:00Z",
                            "modifiedDate": "2026-12-10T13:55:00Z",
                            "createdBy": {"id": MY_GUID, "displayName": "André Ferreira"},
                            "mentions": [],
                            "text": f"@{MY_GUID} self note",
                        },
                        {
                            "id": 18000000,
                            "createdDate": "2025-01-01T10:00:00Z",
                            "modifiedDate": "2025-01-01T10:00:00Z",
                            "createdBy": {"id": "pm-guid", "displayName": "PM User"},
                            "mentions": [],
                            "text": f"@{MY_GUID} old historical comment",
                        },
                    ]
                }
            )

        if "/workItems/40314/comments" in url:
            self.comment_calls += 1
            return _json_resp(
                {
                    "comments": [
                        {
                            "id": 19000001,
                            "createdDate": "2026-12-10T14:55:00Z",
                            "modifiedDate": "2026-12-10T14:55:00Z",
                            "createdBy": {"id": "pm-guid", "displayName": "PM User"},
                            "mentions": [],
                            "text": f"@<{MY_GUID.upper()}> markdown mention check",
                        }
                    ]
                }
            )

        raise AssertionError(f"Unexpected URL: {url}")


def _json_resp(payload: Any) -> HttpResponse:
    return HttpResponse(status=200, headers={}, body=json.dumps(payload).encode("utf-8"))


class AdoPollerTest(unittest.TestCase):
    def test_html_to_text(self) -> None:
        raw = "<div>Hello&nbsp;<b>world</b></div><div>line 2</div>"
        self.assertEqual(html_to_text(raw), "Hello world\nline 2")

    def test_poll_mentions_cache_and_401_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig(data_dir=Path(tmp), config_path=Path(tmp) / "config.toml")
            cfg.ado.org = "7egend"
            cfg.ado.token_env_vars = ("ADO_PAT", "ADO_MCP_AUTH_TOKEN")
            save_secret(cfg, "ADO_PAT", "bad")
            save_secret(cfg, "ADO_MCP_AUTH_TOKEN", "good")
            transport = FakeAdoTransport()
            poller = AdoPoller(transport=transport)

            with Store(cfg.db_path) as store:
                res1 = poller.poll(store, cfg, since=parse_iso("2026-12-09T00:00:00Z"))
                self.assertIsNone(res1.error)
                self.assertEqual(res1.inserted, 3)
                self.assertEqual(transport.comment_calls, 2)

                # Second poll with unchanged rev/comment_count skips all /comments calls.
                res2 = poller.poll(store, cfg)
                self.assertIsNone(res2.error)
                self.assertEqual(res2.inserted, 0)
                self.assertEqual(transport.comment_calls, 2)

    def test_poll_skips_cache_and_clamps_cursor_on_persistent_503(self) -> None:
        class FlakyTransport(FakeAdoTransport):
            def __init__(self) -> None:
                super().__init__()
                self.fail_40314 = True

            def __call__(
                self,
                url: str,
                *,
                method: str = "GET",
                headers: dict[str, str] | None = None,
                body: bytes | None = None,
                timeout: float = 20.0,
            ) -> HttpResponse:
                if "/workItems/40314/comments" in url and self.fail_40314:
                    raise HttpError(503, url, "Service Unavailable")
                return super().__call__(
                    url, method=method, headers=headers, body=body, timeout=timeout
                )

        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig(data_dir=Path(tmp), config_path=Path(tmp) / "config.toml")
            cfg.ado.org = "7egend"
            save_secret(cfg, "ADO_PAT", "good")
            transport = FlakyTransport()
            poller = AdoPoller(transport=transport)

            with (
                patch("vigil.http_client.time.sleep", return_value=None),
                Store(cfg.db_path) as store,
            ):
                res1 = poller.poll(store, cfg, since=parse_iso("2026-12-09T00:00:00Z"))
                self.assertTrue(res1.warnings)
                self.assertIsNotNone(store.get_ado_item(40269))
                self.assertIsNone(store.get_ado_item(40314))

                transport.fail_40314 = False
                res2 = poller.poll(store, cfg)
                self.assertEqual(res2.warnings, [])
                self.assertEqual(res2.inserted, 1)
                self.assertIsNotNone(store.get_ado_item(40314))

    def test_validate_enabled_requires_org(self) -> None:
        cfg = AppConfig()
        cfg.ado.enabled = True
        cfg.ado.org = ""
        with self.assertRaises(ValueError):
            AdoPoller().validate_enabled(cfg)

    def test_markdown_vs_html_formatting_history_and_hydrate_event(self) -> None:
        # Markdown preserves generics like Array<string> and resolves @<GUID> mentions.
        md_text = format_ado_text(
            f"Hi @<{MY_GUID.upper()}>, please check `Array<string>` & keep > quote",
            fmt="markdown",
            mention_map={MY_GUID: "André Ferreira"},
        )
        self.assertEqual(
            md_text,
            "Hi @André Ferreira, please check `Array<string>` & keep > quote",
        )
        # HTML drops <style>/<script> contents and preserves link URLs.
        html_clean = format_ado_text(
            '<style>.x{color:red}</style><div>Check <a href="https://example.test/doc">Spec</a></div>',
            fmt="html",
        )
        self.assertNotIn("color:red", html_clean)
        self.assertIn("Spec (https://example.test/doc)", html_clean)

        extra_comments: list[dict[str, Any]] = []

        class EnrichedAdoTransport(FakeAdoTransport):
            def __call__(
                self,
                url: str,
                *,
                method: str = "GET",
                headers: dict[str, str] | None = None,
                body: bytes | None = None,
                timeout: float = 20.0,
            ) -> HttpResponse:
                if "/_apis/wit/workitemsbatch" in url:
                    resp = super().__call__(
                        url, method=method, headers=headers, body=body, timeout=timeout
                    )
                    data = json.loads(resp.body.decode("utf-8"))
                    data["value"][0]["fields"].update(
                        {
                            "System.Tags": "backend; urgent",
                            "System.IterationPath": "Unilabs-Portugal\\Sprint 12",
                            "Microsoft.VSTS.TCM.ReproSteps": "<div>1. Open checkout</div>",
                            "Microsoft.VSTS.Common.AcceptanceCriteria": "<div>Returns 200</div>",
                        }
                    )
                    return _json_resp(data)
                if "/workItems/40269/comments" in url:
                    resp = super().__call__(
                        url, method=method, headers=headers, body=body, timeout=timeout
                    )
                    data = json.loads(resp.body.decode("utf-8"))
                    data["comments"] = [*extra_comments, *data["comments"]]
                    return _json_resp(data)
                return super().__call__(
                    url, method=method, headers=headers, body=body, timeout=timeout
                )

        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig(data_dir=Path(tmp), config_path=Path(tmp) / "config.toml")
            cfg.ado.org = "7egend"
            save_secret(cfg, "ADO_PAT", "good")
            poller = AdoPoller(transport=EnrichedAdoTransport())
            with Store(cfg.db_path) as store:
                res = poller.poll(store, cfg, since=parse_iso("2026-12-09T00:00:00Z"))
                self.assertEqual(res.inserted, 3)
                by_ext = {e.external_id: e for e in store.list_events()}

                ev_40269 = by_ext["comment:40269:18834388"]
                self.assertEqual(ev_40269.conversation_key, "ado:7egend/Unilabs-Portugal#40269")
                self.assertEqual(ev_40269.payload["tags"], ["backend", "urgent"])
                self.assertEqual(ev_40269.payload["repro_steps_text"], "1. Open checkout")
                self.assertEqual(ev_40269.payload["acceptance_criteria_text"], "Returns 200")
                # Older comment 18000000 appears in canonical history before 18834388.
                self.assertEqual(
                    [h["id"] for h in ev_40269.payload["history"]],
                    ["18000000"],
                )

                # Markdown mention in comment 19000001 resolves GUID -> @André Ferreira.
                ev_40314 = by_ext["comment:40314:19000001"]
                self.assertIn("@André Ferreira", ev_40314.payload["comment_text"])

                # Hydrate after a new follow-up comment arrives.
                extra_comments.append(
                    {
                        "id": 18834500,
                        "createdDate": "2026-12-10T14:10:00Z",
                        "modifiedDate": "2026-12-10T14:10:00Z",
                        "createdBy": {"id": "pm-guid", "displayName": "PM User"},
                        "format": "markdown",
                        "text": f"@<{MY_GUID}> also affects mobile",
                    }
                )
                refreshed = poller.hydrate_event(ev_40269, cfg)
                assert refreshed is not None
                self.assertEqual(len(refreshed["messages"]), 2)
                self.assertIn(
                    "@André Ferreira also affects mobile", refreshed["messages"][-1]["text"]
                )
                self.assertTrue(
                    {h["id"] for h in refreshed["history"]}.isdisjoint(
                        {m["id"] for m in refreshed["messages"]}
                    )
                )


if __name__ == "__main__":
    unittest.main()
