"""Unit tests for the incremental conclave-reader-inspired transcript parser."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from conclave import state as conclave_state

from vigil.activity import child_transcript, clear_activity_cache, parse_transcript


class ActivityTranscriptTest(unittest.TestCase):
    def setUp(self) -> None:
        clear_activity_cache()
        self.addCleanup(clear_activity_cache)

    def test_claude_stream_thinking_diff_subtools_redaction_and_incremental_growth(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            child = Path(tmp) / "claude-1"
            turn = child / "turns" / "1"
            turn.mkdir(parents=True)
            (child / "meta.json").write_text(
                json.dumps({"harness": "claude", "cwd": "/repo", "effort": "high"}),
                encoding="utf-8",
            )
            stream = turn / "stream"

            # First chunk: init + thinking + Edit tool_use + tool_result with diff + secret
            first_lines = [
                {
                    "type": "system",
                    "subtype": "init",
                    "model": "claude-sonnet-4-6",
                    "cwd": "/repo",
                },
                {
                    "type": "assistant",
                    "message": {
                        "usage": {"input_tokens": 1200, "cache_read_input_tokens": 300},
                        "content": [
                            {"type": "thinking", "thinking": "Inspecting auth token handling"},
                            {
                                "type": "tool_use",
                                "id": "tu_edit",
                                "name": "Edit",
                                "input": {
                                    "file_path": "/repo/src/app.py",
                                    "old_string": "a = 1\n",
                                    "new_string": "a = 2\nb = 3\n",
                                },
                            },
                            {
                                "type": "tool_use",
                                "id": "tu_agent",
                                "name": "Agent",
                                "input": {"description": "Check tests"},
                            },
                        ],
                    },
                },
                {
                    "type": "assistant",
                    "parent_tool_use_id": "tu_agent",
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "tu_sub",
                                "name": "Read",
                                "input": {"file_path": "/repo/tests/test_app.py"},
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
                                "tool_use_id": "tu_edit",
                                "content": "Edited with key sk-secret1234567890abcdef",
                            },
                            {
                                "type": "tool_result",
                                "tool_use_id": "tu_agent",
                                "content": "Done",
                            },
                        ]
                    },
                    "tool_use_result": {"totalToolUseCount": 1, "totalDurationMs": 1200},
                },
            ]
            stream.write_text(
                "\n".join(json.dumps(line) for line in first_lines) + "\n", encoding="utf-8"
            )

            with patch.object(conclave_state, "CHILDREN", Path(tmp)):
                snap1 = child_transcript("claude-1")
            self.assertEqual(snap1["meta"]["harness"], "claude")
            self.assertEqual(snap1["meta"]["model"], "claude-sonnet-4-6")
            self.assertEqual(snap1["meta"]["tokens_used"], 1500)

            entries = snap1["entries"]
            self.assertEqual(entries[0]["kind"], "thought")
            edit_tool = entries[1]
            self.assertEqual(edit_tool["kind"], "tool")
            self.assertEqual(edit_tool["name"], "Edit")
            self.assertEqual(edit_tool["summary"], "src/app.py")
            self.assertEqual(edit_tool["stat"], [2, 1])
            self.assertTrue(any(line.startswith("+b = 3") for line in edit_tool["diff"]))
            # Secret redacted!
            self.assertNotIn("sk-secret1234567890abcdef", edit_tool["output"])
            self.assertIn("[redacted]", edit_tool["output"])

            agent_tool = entries[2]
            self.assertEqual(agent_tool["name"], "Agent")
            self.assertEqual(len(agent_tool["subtools"]), 1)
            self.assertEqual(agent_tool["subtools"][0]["summary"], "tests/test_app.py")

            # Append >300 KB of output + final assistant message + result cost;
            # incremental offset reading preserves early entries AND appends new ones!
            with stream.open("a", encoding="utf-8") as fh:
                for i in range(40):
                    fh.write(
                        json.dumps(
                            {
                                "type": "assistant",
                                "message": {
                                    "content": [
                                        {
                                            "type": "tool_use",
                                            "id": f"tu_b_{i}",
                                            "name": "Bash",
                                            "input": {"command": f"echo {'x' * 8000}"},
                                        }
                                    ]
                                },
                            }
                        )
                        + "\n"
                    )
                fh.write(
                    json.dumps(
                        {
                            "type": "assistant",
                            "message": {
                                "content": [{"type": "text", "text": "All fixed and verified."}]
                            },
                        }
                    )
                    + "\n"
                )
                fh.write(
                    json.dumps({"type": "result", "total_cost_usd": 0.042, "is_error": False})
                    + "\n"
                )

            self.assertGreater(stream.stat().st_size, 300_000)
            with patch.object(conclave_state, "CHILDREN", Path(tmp)):
                snap2 = child_transcript("claude-1")
            # Early thought entry is STILL intact (never truncated away!)
            self.assertEqual(snap2["entries"][0]["kind"], "thought")
            self.assertEqual(snap2["entries"][-1]["kind"], "message")
            self.assertEqual(snap2["entries"][-1]["text"], "All fixed and verified.")
            self.assertAlmostEqual(snap2["meta"]["cost_usd"], 0.042)

    def test_codex_opencode_and_agy_streams(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Codex stream
            codex_child = Path(tmp) / "codex-1"
            (codex_child / "turns" / "1").mkdir(parents=True)
            (codex_child / "meta.json").write_text('{"harness":"codex","cwd":"/w"}')
            (codex_child / "turns" / "1" / "stream").write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "type": "item.completed",
                                "item": {
                                    "id": "c1",
                                    "type": "command_execution",
                                    "command": "pytest -q",
                                    "exit_code": 1,
                                    "aggregated_output": "1 failed",
                                },
                            }
                        ),
                        json.dumps(
                            {
                                "type": "error",
                                "message": "Reconnecting... 1/3",
                            }
                        ),
                    ]
                )
                + "\n"
            )
            with patch.object(conclave_state, "CHILDREN", Path(tmp)):
                cx = child_transcript("codex-1")
            self.assertEqual(cx["entries"][0]["name"], "Shell")
            self.assertEqual(cx["entries"][0]["status"], "failed")
            self.assertEqual(cx["entries"][0]["exit_code"], 1)
            self.assertEqual(cx["entries"][1]["kind"], "retry")

            # Agy stream
            agy_child = Path(tmp) / "agy-1"
            (agy_child / "turns" / "1").mkdir(parents=True)
            (agy_child / "meta.json").write_text('{"harness":"agy","cwd":"/w"}')
            (agy_child / "turns" / "1" / "stream").write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "step_index": 0,
                                "step_type": "tool",
                                "tool_name": "edit_file",
                                "state": "DONE",
                                "tool_info": {
                                    "parameters": {
                                        "Path": "/w/a.py",
                                        "Target": "old",
                                        "Replacement": "new",
                                    },
                                    "output": "Made 1 replacement",
                                },
                            }
                        ),
                        json.dumps(
                            {
                                "step_index": 1,
                                "step_type": "agent_response",
                                "state": "DONE",
                                "text_delta": "Updated a.py",
                            }
                        ),
                    ]
                )
                + "\n"
            )
            with patch.object(conclave_state, "CHILDREN", Path(tmp)):
                ag = child_transcript("agy-1")
            self.assertEqual(ag["entries"][0]["name"], "Edit")
            self.assertEqual(ag["entries"][0]["stat"], [1, 1])
            self.assertEqual(ag["entries"][1]["text"], "Updated a.py")

            # Direct parse_transcript(lines) API also works on raw JSONL bytes.
            direct = parse_transcript(
                [b'{"type":"assistant","message":{"content":[{"type":"text","text":"hi"}]}}\n'],
                harness="claude",
                finished=True,
            )
            self.assertEqual(direct["entries"][0]["text"], "hi")


if __name__ == "__main__":
    unittest.main()
