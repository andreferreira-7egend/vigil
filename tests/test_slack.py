"""Unit tests for Slack MCP parsing, direct MCP HTTP client, and claude-mock helpers."""

from __future__ import annotations

import json
import tempfile
import time
import unittest
import urllib.parse
from pathlib import Path
from typing import Any

from vigil.config import AppConfig
from vigil.http_client import HttpResponse
from vigil.sources.slack import (
    McpSlackTransport,
    SlackPoller,
    SlackTransport,
    _build_claude_mock_cmd,
    _extract_claude_stream_error,
    _extract_mcp_json_payload,
    _resolve_registered_tool_name,
    build_authorize_url,
    build_mock_text_sse,
    build_mock_tool_use_sse,
    clean_slack_mrkdwn,
    parse_search_results,
    parse_thread_messages,
)
from vigil.store import Store
from vigil.timeutil import parse_iso

DETAILED_SEARCH_FIXTURE = """# Search Results for: 

## Messages (2 results)
### Result 1 of 2
Channel: DM (ID: D08432CU5P0)
Participants: Pedro Cruz (ID: U6EEAGHB6), André Ferreira (ID: U08475C3QJY)
From: Pedro Cruz <pedro.cruz@7egend.cr> (ID: U6EEAGHB6) 
Time: 2026-12-10 14:58:20 GMT
Message_ts: 1796914700.137489
Permalink: [link](https://7egend.slack.com/archives/D08432CU5P0/p1796914700137489)
Text: 
> <@U08475C3QJY> precisamos de validar o PR #12
> consegues ver hoje?
Context after: 
- From: André Ferreira <andre.ferreira@7egend.cr> (ID: U08475C3QJY) 
  Message_ts: 1796915000.000100
  > Já vejo

---

### Result 2 of 2
Channel: #dev (ID: C01234567)
From: André Ferreira <andre.ferreira@7egend.cr> (ID: U08475C3QJY) 
Time: 2026-12-10 15:00:00 GMT
Message_ts: 1796914800.000200
Thread_ts: 1796914000.000100
Permalink: [link](https://7egend.slack.com/archives/C01234567/p1796914800000200)
Text: 
> Own message should be filtered when ignore_self=True

---
"""

THREAD_FIXTURE = """=== THREAD PARENT MESSAGE ===
From: Pedro Cruz <pedro.cruz@7egend.cr> (U6EEAGHB6)
Time: 2026-12-10 14:58:20 GMT
Message TS: 1796914700.137489
> <@U08475C3QJY> precisamos de validar o PR #12

=== REPLY 1 ===
From: André Ferreira <andre.ferreira@7egend.cr> (U08475C3QJY)
Time: 2026-12-10 15:01:00 GMT
Message TS: 1796914860.000001
> Vou ver já
"""


class FakeMcpHttp:
    def __init__(self) -> None:
        self.methods: list[str] = []

    def __call__(
        self,
        url: str,
        *,
        method: str = "GET",
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        timeout: float = 20.0,
    ) -> HttpResponse:
        del url, method, timeout
        assert body is not None
        payload = json.loads(body.decode("utf-8"))
        rpc_method = str(payload.get("method"))
        self.methods.append(rpc_method)

        if rpc_method == "initialize":
            return HttpResponse(
                status=200,
                headers={"mcp-session-id": "sess-1", "content-type": "application/json"},
                body=json.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": {}}).encode(),
            )
        if rpc_method == "notifications/initialized":
            return HttpResponse(status=202, headers={}, body=b"")
        if rpc_method == "tools/call":
            assert (headers or {}).get("Mcp-Session-Id") == "sess-1"
            rpc_json = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps({"results": DETAILED_SEARCH_FIXTURE}),
                            }
                        ]
                    },
                }
            )
            sse = f"event: message\ndata: {rpc_json}\n\n"
            return HttpResponse(
                status=200,
                headers={"content-type": "text/event-stream"},
                body=sse.encode("utf-8"),
            )
        raise AssertionError(f"Unexpected method: {rpc_method}")


class StubSlackTransport(SlackTransport):
    def __init__(self) -> None:
        self.calls: list[str] = []

    def user_id(self) -> str | None:
        return "U08475C3QJY"

    def check(self) -> tuple[bool, str, str]:
        return True, "U08475C3QJY", "ok"

    def call_tools(self, calls: list[tuple[str, dict[str, Any]]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for name, _args in calls:
            self.calls.append(name)
            if name == "slack_search_public_and_private":
                out.append({"results": DETAILED_SEARCH_FIXTURE})
            elif name == "slack_read_thread":
                out.append({"messages": THREAD_FIXTURE})
        return out


class SlackPollerTest(unittest.TestCase):
    def test_parse_search_and_thread_fixtures(self) -> None:
        msgs = parse_search_results(DETAILED_SEARCH_FIXTURE)
        self.assertEqual(len(msgs), 2)
        self.assertEqual(msgs[0].channel_id, "D08432CU5P0")
        self.assertEqual(msgs[0].author_id, "U6EEAGHB6")
        self.assertEqual(msgs[0].occurred_at, "2026-12-10T14:58:20Z")
        self.assertEqual(msgs[0].message_ts, "1796914700.137489")
        self.assertEqual(
            msgs[0].permalink, "https://7egend.slack.com/archives/D08432CU5P0/p1796914700137489"
        )
        self.assertNotIn("Context after", msgs[0].text)
        self.assertEqual(msgs[1].thread_ts, "1796914000.000100")

        thread = parse_thread_messages(THREAD_FIXTURE)
        self.assertEqual(len(thread), 2)
        self.assertEqual(thread[0]["author_id"], "U6EEAGHB6")
        self.assertEqual(thread[1]["message_ts"], "1796914860.000001")

    def test_mcp_client_handles_sse_and_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig(data_dir=Path(tmp))
            cfg.slack_token_path.write_text(
                json.dumps(
                    {
                        "access_token": "tok-123",
                        "refresh_token": "ref-123",
                        "expires_at": int(time.time()) + 3600,
                        "user_id": "U08475C3QJY",
                    }
                ),
                encoding="utf-8",
            )
            fake_http = FakeMcpHttp()
            client = McpSlackTransport(cfg, transport=fake_http)
            res = client.call_tools(
                [("slack_search_public_and_private", {"keywords": ["<@U08475C3QJY>"]})]
            )
            self.assertEqual(
                fake_http.methods,
                ["initialize", "notifications/initialized", "tools/call"],
            )
            self.assertIn("Search Results", res[0]["results"])

    def test_poller_skips_self_and_hydrates_unseen_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig(data_dir=Path(tmp))
            cfg.slack.user_id = "U08475C3QJY"
            stub = StubSlackTransport()
            poller = SlackPoller(transport_override=stub)
            with Store(cfg.db_path) as store:
                res1 = poller.poll(store, cfg, since=parse_iso("2026-12-09T00:00:00Z"))
                self.assertIsNone(res1.error)
                self.assertEqual(res1.inserted, 1)
                self.assertEqual(res1.events[0].external_id, "msg:D08432CU5P0:1796914700.137489")
                self.assertEqual(len(res1.events[0].payload["thread_messages"]), 2)
                self.assertIn("slack_read_thread", stub.calls)

                # Re-poll: message already stored, so no thread hydration call needed.
                stub.calls.clear()
                res2 = poller.poll(store, cfg)
                self.assertEqual(res2.inserted, 0)
                self.assertNotIn("slack_read_thread", stub.calls)

    def test_mock_sse_helpers(self) -> None:
        name = _resolve_registered_tool_name(
            [{"name": "Bash"}, {"name": "mcp__slack__slack_search_public_and_private"}],
            "slack_search_public_and_private",
        )
        self.assertEqual(name, "mcp__slack__slack_search_public_and_private")
        sse = build_mock_tool_use_sse([("toolu_1", name, {"limit": 5})]).decode("utf-8")
        self.assertIn("event: content_block_start", sse)
        self.assertIn("stop_reason", sse)
        done = build_mock_text_sse("ok").decode("utf-8")
        self.assertIn("end_turn", done)

    def test_oauth_url_and_claude_mock_argv(self) -> None:
        cfg = AppConfig()
        url = build_authorize_url(
            "https://slack.com/oauth/v2_user/authorize",
            cfg,
            redirect_uri="http://localhost:3118/callback",
            code_challenge="chal",
            state="st",
        )
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        self.assertNotIn("user_scope", qs)
        self.assertIn("scope", qs)
        self.assertNotIn("identify", qs["scope"][0].split(" "))
        self.assertIn("search:read.private", qs["scope"][0].split(" "))
        self.assertEqual(qs["resource"], ["https://mcp.slack.com/"])

        cmd = _build_claude_mock_cmd(cfg, plugin_dir=None, mcp_cfg=Path("/tmp/slack-mcp.json"))
        self.assertIn("--model", cmd)
        self.assertIn("--setting-sources", cmd)
        self.assertEqual(cmd[-4:], ["--mcp-config", "/tmp/slack-mcp.json", "--", "poll"])

        cmd_plugin = _build_claude_mock_cmd(
            cfg, plugin_dir=Path("/tmp/slack-plugin"), mcp_cfg=Path("/tmp/slack-mcp.json")
        )
        self.assertIn("--plugin-dir", cmd_plugin)
        self.assertNotIn("--strict-mcp-config", cmd_plugin)
        self.assertEqual(cmd_plugin[-2:], ["--", "poll"])

        wrapped = (
            json.dumps({"results": DETAILED_SEARCH_FIXTURE})
            + "\n\n<system-reminder>\n<total_tokens>100</total_tokens>\n</system-reminder>"
        )
        extracted = _extract_mcp_json_payload(wrapped)
        self.assertIn("results", extracted)
        self.assertEqual(len(parse_search_results(extracted["results"])), 2)
        self.assertEqual(
            _extract_claude_stream_error('{"type":"result","is_error":true,"result":"boom"}'),
            "boom",
        )
        self.assertIsNone(
            _extract_claude_stream_error('{"type":"result","is_error":false,"result":"ok"}')
        )

    def test_mrkdwn_cleaning_context_before_and_ts_fallback(self) -> None:
        cleaned = clean_slack_mrkdwn(
            "Hey <@U123> &amp; <@U999|alex>, see <#C1|eng> <!here> "
            "<https://a.test|Docs> &lt;ok&gt;",
            {"U123": "Maya"},
        )
        self.assertEqual(cleaned, "Hey @Maya & @alex, see #eng @here Docs (https://a.test) <ok>")

        md = """## Messages (1 results)
### Result 1 of 1
Channel: DM (ID: D08432CU5P0)
Participants: Pedro Cruz (ID: U6EEAGHB6), André Ferreira (ID: U08475C3QJY)
From: Pedro Cruz <pedro.cruz@7egend.cr> (ID: U6EEAGHB6)
Time: unparseable-date
Message_ts: 1796914700.137489
Context before:
- From: Pedro Cruz (ID: U6EEAGHB6)
  Message_ts: 1796914600.000100
  > Primeiro ponto
Text:
> <@U08475C3QJY> segundo ponto
Context after:
- From: André Ferreira (ID: U08475C3QJY)
  Message_ts: 1796914800.000100
  > Recebido
---
"""
        parsed = parse_search_results(md)
        self.assertEqual(len(parsed), 1)
        m = parsed[0]
        self.assertEqual(m.author, "Pedro Cruz")
        self.assertEqual(m.author_email, "pedro.cruz@7egend.cr")
        self.assertEqual(m.occurred_at, "2026-12-10T14:58:20Z")
        self.assertEqual(len(m.context_before), 1)
        self.assertEqual(m.context_before[0]["text"], "Primeiro ponto")
        self.assertEqual(len(m.context_after), 1)

    def test_channel_history_pagination_coalescing_and_hydrate_event(self) -> None:
        page1 = """## Messages (1 results)
### Result 1 of 1
Channel: DM (ID: D08432CU5P0)
Participants: Pedro Cruz (ID: U6EEAGHB6), André Ferreira (ID: U08475C3QJY)
From: Pedro Cruz <pedro.cruz@7egend.cr> (ID: U6EEAGHB6)
Time: 2026-12-10 14:58:20 GMT
Message_ts: 1796914700.000100
Text:
> <@U08475C3QJY> Primeira mensagem
---
"""
        page2 = """## Messages (1 results)
### Result 1 of 1
Channel: DM (ID: D08432CU5P0)
Participants: Pedro Cruz (ID: U6EEAGHB6), André Ferreira (ID: U08475C3QJY)
From: Pedro Cruz <pedro.cruz@7egend.cr> (ID: U6EEAGHB6)
Time: 2026-12-10 14:58:30 GMT
Message_ts: 1796914710.000200
Text:
> Segunda mensagem logo a seguir
---
"""

        class RichSlackTransport(SlackTransport):
            def __init__(self) -> None:
                self.channel_messages: list[dict[str, Any]] = [
                    {
                        "ts": "1796914600.000010",
                        "user": "U6EEAGHB6",
                        "author": "Pedro Cruz",
                        "text": "Contexto anterior no canal",
                    },
                    {
                        "ts": "1796914700.000100",
                        "user": "U6EEAGHB6",
                        "author": "Pedro Cruz",
                        "text": "<@U08475C3QJY> Primeira mensagem",
                    },
                ]

            def user_id(self) -> str | None:
                return "U08475C3QJY"

            def check(self) -> tuple[bool, str, str]:
                return True, "U08475C3QJY", "ok"

            def call_tools(self, calls: list[tuple[str, dict[str, Any]]]) -> list[dict[str, Any]]:
                out: list[dict[str, Any]] = []
                for name, args in calls:
                    if name == "slack_search_public_and_private":
                        if args.get("cursor") == "p2":
                            out.append({"results": page2})
                        else:
                            out.append({"results": page1, "next_cursor": "p2"})
                    elif name == "slack_read_channel":
                        out.append({"messages": list(self.channel_messages)})
                    else:
                        out.append({})
                return out

        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig(data_dir=Path(tmp))
            cfg.slack.user_id = "U08475C3QJY"
            cfg.slack.hydrate_threads = False
            cfg.slack.debounce_seconds = 60
            cfg.slack.context_messages = 10
            transport = RichSlackTransport()
            poller = SlackPoller(transport_override=transport)
            with Store(cfg.db_path) as store:
                res = poller.poll(store, cfg, since=parse_iso("2026-12-09T00:00:00Z"))
                self.assertEqual(res.inserted, 2)
                self.assertEqual(len(store.list_events()), 1)
                stored = store.list_events()[0]
                self.assertEqual(stored.conversation_key, "slack:D08432CU5P0")
                self.assertEqual(stored.payload["channel_name"], "DM · Pedro Cruz")
                self.assertEqual(stored.payload["grouped_count"], 2)
                self.assertEqual(
                    [m["text"] for m in stored.payload["messages"]],
                    ["@André Ferreira Primeira mensagem", "Segunda mensagem logo a seguir"],
                )
                self.assertEqual(
                    [h["text"] for h in stored.payload["history"]],
                    ["Contexto anterior no canal"],
                )

                # Now a follow-up message arrives in the channel -> hydrate_event appends it.
                transport.channel_messages.append(
                    {
                        "ts": "1796914760.000300",
                        "user": "U6EEAGHB6",
                        "author": "Pedro Cruz",
                        "text": "Mais um detalhe importante",
                    }
                )
                refreshed = poller.hydrate_event(stored, cfg)
                assert refreshed is not None
                self.assertEqual(len(refreshed["messages"]), 3)
                self.assertEqual(refreshed["messages"][-1]["text"], "Mais um detalhe importante")
                hist_ids = {h["id"] for h in refreshed["history"]}
                msg_ids = {m["id"] for m in refreshed["messages"]}
                self.assertTrue(hist_ids.isdisjoint(msg_ids))


if __name__ == "__main__":
    unittest.main()
