"""Incremental unified agent transcript parser across Claude, Codex, OpenCode, and Agy."""

from __future__ import annotations

import copy
import difflib
import json
import re
import shlex
import threading
from collections import OrderedDict
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from conclave import state as conclave_state

from vigil.store import WorkflowStep

_MAX_ENTRIES = 200
_MAX_OUTPUT_CHARS = 12000
_MAX_INPUT_CHARS = 4000
_MAX_DIFF_LINES = 160
_CACHE_CAPACITY = 128

_SECRET_RE = re.compile(
    r"(?i)((?:token|api[_-]?key|password|secret|authorization)\s*[:=]\s*)"
    r"(?:(?:Bearer|Basic)\s+)?[^\s\"',;]+"
)
_TOKEN_RE = re.compile(
    r"\b(?:sk-[a-zA-Z0-9_-]{12,}|gh[pousr]_[a-zA-Z0-9]{16,}|"
    r"github_pat_[a-zA-Z0-9_]{16,}|AIza[0-9A-Za-z_-]{20,}|xox[baprs]-[a-zA-Z0-9-]{12,})\b"
)
_AGY_STAMP_RE = re.compile(r"^(?:(?:Created|Completed) At: .*\n)+")
_AGY_EXIT_RE = re.compile(
    r"^Command exited with code (-?\d+)\.\n*(?:Command output:\n|No output from the command\.)?"
)
_AGY_SHOWING_RE = re.compile(r"^Showing lines \d+-\d+ of \d+\n")
_AGY_REPLACED_RE = re.compile(r" starting at line (\d+) \(\+(\d+)/-(\d+) lines\)")
_CLAUDE_EXIT_RE = re.compile(r"^Exit code (-?\d+)\n?")
_HOME_DIR = str(Path.home())

_TOOL_ALIASES: dict[str, str] = {
    "bash": "Shell",
    "shell": "Shell",
    "command_execution": "Shell",
    "run_command": "Shell",
    "read_file": "Read",
    "read": "Read",
    "view_file": "Read",
    "write": "Write",
    "write_file": "Write",
    "edit": "Edit",
    "edit_file": "Edit",
    "multiedit": "Edit",
    "replace_file_content": "Edit",
    "file_change": "Edit",
    "apply_patch": "Edit",
    "grep": "Grep",
    "grep_search": "Grep",
    "ripgrep": "Grep",
    "glob": "Glob",
    "find_by_name": "Glob",
    "ls": "List",
    "list_dir": "List",
    "list_directory": "List",
    "webfetch": "Fetch",
    "web_fetch": "Fetch",
    "fetch": "Fetch",
    "websearch": "WebSearch",
    "web_search": "WebSearch",
    "search_web": "WebSearch",
    "task": "Agent",
    "agent": "Agent",
    "subagent": "Agent",
    "invoke_subagent": "Agent",
    "collab_tool_call": "Agent",
    "todowrite": "Todo",
    "todo_list": "Todo",
    "todo": "Todo",
    "wait": "Wait",
}

_SUMMARY_KEYS = (
    "command",
    "CommandLine",
    "file_path",
    "filePath",
    "Path",
    "path",
    "notebook_path",
    "pattern",
    "query",
    "url",
    "description",
    "toolSummary",
    "prompt",
    "Prompt",
    "Role",
    "skill",
)


def _redact(text: str) -> str:
    return _TOKEN_RE.sub("[redacted]", _SECRET_RE.sub(r"\1[redacted]", text))


def _normalize_tool_name(raw: str) -> str:
    cleaned = raw.strip()
    if not cleaned:
        return "Tool"
    if cleaned.startswith("mcp__"):
        parts = cleaned.removeprefix("mcp__").split("__", 1)
        if len(parts) == 2:
            return f"{parts[0]}.{parts[1]}"
    return _TOOL_ALIASES.get(cleaned.lower(), cleaned)


def _relative_path(text: str, cwd: str) -> str:
    out = text
    if cwd:
        prefix = cwd.rstrip("/") + "/"
        out = out.replace(prefix, "")
    if _HOME_DIR and _HOME_DIR != "/":
        out = out.replace(_HOME_DIR, "~")
    return out


def _unwrap_shell(command: str) -> str:
    try:
        tokens = shlex.split(command)
        if len(tokens) == 3 and tokens[1] in ("-c", "-lc"):
            return tokens[2]
    except ValueError:
        pass
    return command


def _plain_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
            else:
                parts.append(_plain_text(item))
        return "\n".join(p for p in parts if p)
    if isinstance(value, dict):
        if "text" in value and isinstance(value["text"], str):
            return value["text"]
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _todo_summary(items: list[Any]) -> str:
    done = 0
    total = 0
    active = ""
    for item in items:
        if not isinstance(item, dict):
            continue
        total += 1
        status = str(item.get("status") or "").lower()
        completed = bool(item.get("completed")) or status in ("completed", "done")
        if completed:
            done += 1
        elif not active and status == "in_progress":
            active = str(item.get("content") or item.get("text") or "").strip()
    if not total:
        return ""
    base = f"{done}/{total} done"
    return f"{base} · {active[:60]}" if active else base


def _summarize_args(args: Any, cwd: str) -> str:
    if isinstance(args, dict):
        if isinstance(args.get("todos"), list):
            return _todo_summary(args["todos"])
        for key in _SUMMARY_KEYS:
            val = args.get(key)
            if isinstance(val, str) and val.strip():
                first = val.strip().splitlines()[0]
                if key in ("command", "CommandLine"):
                    first = _unwrap_shell(first)
                return _redact(_relative_path(first, cwd))[:240]
        for val in args.values():
            if isinstance(val, str) and val.strip():
                return _redact(_relative_path(val.strip().splitlines()[0], cwd))[:240]
        return ""
    if isinstance(args, list):
        parts = [_summarize_args(x, cwd) for x in args[:5]]
        return ", ".join(p for p in parts if p)[:240]
    if isinstance(args, str):
        lines = args.strip().splitlines()
        return _redact(_relative_path(lines[0], cwd))[:240] if lines else ""
    return ""


def _sanitize_input(args: Any, cwd: str) -> Any:
    if args is None:
        return None
    if isinstance(args, dict):
        out: dict[str, Any] = {}
        for k, v in list(args.items())[:20]:
            if isinstance(v, str):
                text = _redact(_relative_path(v, cwd))
                out[str(k)] = text[:_MAX_INPUT_CHARS]
            elif isinstance(v, int | float | bool) or v is None:
                out[str(k)] = v
            else:
                encoded = _redact(_relative_path(json.dumps(v, ensure_ascii=False), cwd))
                out[str(k)] = encoded[:_MAX_INPUT_CHARS]
        return out
    return _redact(_relative_path(_plain_text(args), cwd))[:_MAX_INPUT_CHARS]


def _make_diff(old: str, new: str) -> tuple[list[str], tuple[int, int]]:
    old_lines = old.splitlines()
    new_lines = new.splitlines()
    diff_lines = list(difflib.unified_diff(old_lines, new_lines, lineterm="", n=2))
    # Strip --- / +++ headers
    hunks = [line for line in diff_lines if not line.startswith(("---", "+++"))]
    added = sum(1 for line in hunks if line.startswith("+"))
    deleted = sum(1 for line in hunks if line.startswith("-"))
    return hunks[:_MAX_DIFF_LINES], (added, deleted)


def _hunks_from_structured_patch(patch: Any) -> tuple[list[str], tuple[int, int]]:
    if not isinstance(patch, list):
        return [], (0, 0)
    lines: list[str] = []
    added = 0
    deleted = 0
    for hunk in patch:
        if not isinstance(hunk, dict):
            continue
        lines.append(
            f"@@ -{hunk.get('oldStart', 1)},{hunk.get('oldLines', 0)} "
            f"+{hunk.get('newStart', 1)},{hunk.get('newLines', 0)} @@"
        )
        for line in hunk.get("lines") or []:
            if isinstance(line, str):
                lines.append(line)
                if line.startswith("+"):
                    added += 1
                elif line.startswith("-"):
                    deleted += 1
    return lines[:_MAX_DIFF_LINES], (added, deleted)


def _stat_from_diff(lines: list[str]) -> tuple[int, int]:
    added = sum(1 for ln in lines if ln.startswith("+") and not ln.startswith("+++"))
    deleted = sum(1 for ln in lines if ln.startswith("-") and not ln.startswith("---"))
    return added, deleted


def _plural(count: int, singular: str) -> str:
    return f"{count} {singular}" if count == 1 else f"{count} {singular}s"


@dataclass
class _TurnParser:
    """Stateful incremental JSONL stream parser for a single conclave turn."""

    turn: int
    cwd: str = ""
    harness: str = ""
    model: str = ""
    entries: list[dict[str, Any]] = field(default_factory=list)
    by_key: dict[str, int] = field(default_factory=dict)
    agy_texts: dict[int, str] = field(default_factory=dict)
    tokens_used: int | None = None
    context_window: int | None = None
    cost_usd: float | None = None
    thinking_tokens: int | None = None
    seq: int = 0

    def _put(self, key: str | None, entry: dict[str, Any]) -> int:
        if key is not None and key in self.by_key:
            idx = self.by_key[key]
            self.entries[idx] = entry
            return idx
        self.seq += 1
        entry.setdefault("id", f"t{self.turn}-{self.seq}")
        entry["turn"] = self.turn
        idx = len(self.entries)
        self.entries.append(entry)
        if key is not None:
            self.by_key[key] = idx
        return idx

    def _open_tool(
        self,
        key: str,
        raw_name: str,
        args: Any,
        *,
        status: str = "running",
        summary_override: str | None = None,
    ) -> dict[str, Any]:
        name = _normalize_tool_name(raw_name)
        summary = (
            summary_override if summary_override is not None else _summarize_args(args, self.cwd)
        )
        if key in self.by_key:
            entry = self.entries[self.by_key[key]]
            if name and entry.get("name") == "Tool":
                entry["name"] = name
            if summary:
                entry["summary"] = summary
            if args is not None and entry.get("input") is None:
                entry["input"] = _sanitize_input(args, self.cwd)
            if status != "running" or entry.get("status") == "running":
                entry["status"] = status
            return entry
        entry = {
            "kind": "tool",
            "name": name,
            "summary": summary,
            "status": status,
            "input": _sanitize_input(args, self.cwd),
            "output": "",
            "diff": [],
            "stat": None,
            "exit_code": None,
            "result_hint": "",
            "subtools": [],
        }
        self._put(key, entry)
        return entry

    def _finish_tool(
        self,
        entry: dict[str, Any],
        *,
        output: str = "",
        failed: bool = False,
        exit_code: int | None = None,
        diff: list[str] | None = None,
        stat: tuple[int, int] | None = None,
        hint: str = "",
    ) -> None:
        entry["status"] = "failed" if failed else "done"
        if output:
            clean = _redact(_relative_path(output, self.cwd))
            entry["output"] = clean[:_MAX_OUTPUT_CHARS]
        if exit_code is not None:
            entry["exit_code"] = exit_code
        if diff:
            entry["diff"] = diff[:_MAX_DIFF_LINES]
        if stat is not None and (stat[0] or stat[1]):
            entry["stat"] = [stat[0], stat[1]]
        if hint:
            entry["result_hint"] = hint
        elif exit_code is not None and exit_code != 0:
            entry["result_hint"] = f"exit {exit_code}"
        elif entry["name"] == "Read" and output and not failed:
            entry["result_hint"] = _plural(len(output.splitlines()), "line")

    def feed_line(self, raw_line: bytes) -> None:
        if not raw_line.strip():
            return
        try:
            event = json.loads(raw_line)
        except (ValueError, UnicodeDecodeError):
            return
        if not isinstance(event, dict):
            return

        kind = str(event.get("type") or "")
        subtype = str(event.get("subtype") or "")

        if "step_update" in event and isinstance(event["step_update"], dict):
            self._feed_agy(event["step_update"])
        elif "step_type" in event and "step_index" in event:
            self._feed_agy(event)
        elif kind in ("assistant", "user", "system", "result"):
            self._feed_claude(kind, subtype, event)
        elif kind.startswith("item.") or kind in ("turn.failed", "error"):
            self._feed_codex_or_error(kind, event)
        elif kind in ("tool_use", "text", "reasoning", "step_finish", "retry"):
            self._feed_opencode(kind, event)

    def _feed_claude(self, kind: str, subtype: str, event: dict[str, Any]) -> None:
        if kind == "system":
            if subtype == "init":
                if event.get("model"):
                    self.model = str(event["model"])
                if event.get("cwd") and not self.cwd:
                    self.cwd = str(event["cwd"])
            elif subtype == "thinking_tokens":
                self.thinking_tokens = int(event.get("estimated_tokens") or 0)
            elif subtype == "api_retry":
                msg = (
                    f"Retry {event.get('attempt', '?')}/{event.get('max_retries', '?')} · "
                    f"{event.get('error', '')}"
                ).strip(" ·")
                self._put(None, {"kind": "retry", "text": msg})
            elif subtype == "compact_boundary":
                meta = event.get("compact_metadata") or {}
                self._put(
                    f"compact-{event.get('uuid', self.seq)}",
                    {
                        "kind": "compaction",
                        "text": "Context compacted",
                        "before_tokens": meta.get("pre_tokens"),
                        "after_tokens": meta.get("post_tokens"),
                    },
                )
            elif subtype == "task_notification":
                tool_id = str(event.get("tool_use_id") or "")
                if tool_id in self.by_key:
                    entry = self.entries[self.by_key[tool_id]]
                    status = str(event.get("status") or "")
                    usage = event.get("usage") or {}
                    summary = str(event.get("summary") or "")
                    if status == "completed":
                        uses = usage.get("tool_uses")
                        dur_ms = usage.get("duration_ms")
                        hint_parts: list[str] = []
                        if isinstance(uses, int):
                            hint_parts.append(_plural(uses, "tool"))
                        if isinstance(dur_ms, int | float):
                            hint_parts.append(f"{dur_ms / 1000:.1f}s")
                        self._finish_tool(
                            entry, output=summary, failed=False, hint=" · ".join(hint_parts)
                        )
                    elif status in ("failed", "stopped"):
                        self._finish_tool(entry, output=summary or status, failed=True)
            return

        if kind == "result":
            self.thinking_tokens = None
            if event.get("is_error"):
                self._put(
                    None, {"kind": "error", "text": _redact(str(event.get("result") or "Error"))}
                )
            cost = event.get("total_cost_usd")
            if isinstance(cost, int | float):
                self.cost_usd = float(cost)
            res_usage = event.get("usage")
            if self.tokens_used is None and isinstance(res_usage, dict):
                used = sum(
                    int(res_usage.get(k) or 0)
                    for k in (
                        "input_tokens",
                        "output_tokens",
                        "cache_creation_input_tokens",
                        "cache_read_input_tokens",
                    )
                )
                if used > 0:
                    self.tokens_used = used
            model_usage = event.get("modelUsage")
            if isinstance(model_usage, dict) and self.model in model_usage:
                win = model_usage[self.model].get("contextWindow")
                if isinstance(win, int):
                    self.context_window = win
            return

        message = event.get("message")
        if not isinstance(message, dict) or message.get("model") == "<synthetic>":
            return

        parent = str(event.get("parent_tool_use_id") or "")
        if kind == "assistant" and not parent:
            self.thinking_tokens = None
            if message.get("model"):
                self.model = str(message["model"])
            usage = message.get("usage")
            if isinstance(usage, dict):
                used = sum(
                    int(usage.get(k) or 0)
                    for k in (
                        "input_tokens",
                        "cache_creation_input_tokens",
                        "cache_read_input_tokens",
                    )
                )
                if used > 0:
                    self.tokens_used = used

        content = message.get("content")
        blocks: list[Any]
        if isinstance(content, str):
            blocks = [{"type": "text", "text": content}]
        elif isinstance(content, list):
            blocks = content
        else:
            blocks = []

        for block in blocks:
            if not isinstance(block, dict):
                continue
            btype = str(block.get("type") or "")
            if parent:
                if parent in self.by_key and btype in (
                    "tool_use",
                    "server_tool_use",
                    "mcp_tool_use",
                ):
                    self.entries[self.by_key[parent]]["subtools"].append(
                        {
                            "name": _normalize_tool_name(str(block.get("name") or "")),
                            "summary": _summarize_args(block.get("input"), self.cwd),
                        }
                    )
                continue

            if btype in ("thinking", "redacted_thinking"):
                thought = str(block.get("thinking") or "").strip()
                if thought:
                    self._put(None, {"kind": "thought", "text": _redact(thought)})
            elif btype == "text" and kind == "assistant":
                txt = str(block.get("text") or "").strip()
                if txt:
                    self._put(None, {"kind": "message", "text": _redact(txt)})
            elif btype in ("tool_use", "server_tool_use", "mcp_tool_use"):
                tid = str(block.get("id") or f"tool-{self.seq}")
                self._open_tool(tid, str(block.get("name") or "Tool"), block.get("input"))
            elif btype.endswith("tool_result"):
                tid = str(block.get("tool_use_id") or "")
                if tid not in self.by_key:
                    continue
                entry = self.entries[self.by_key[tid]]
                failed = bool(block.get("is_error"))
                raw_out = _plain_text(block.get("content"))
                raw_tr = event.get("tool_use_result")
                tr: dict[str, Any] = raw_tr if isinstance(raw_tr, dict) else {}
                if (
                    entry["name"] == "Agent"
                    and not failed
                    and (tr.get("isAsync") or tr.get("status") == "async_launched")
                ):
                    continue
                exit_code: int | None = None
                out_text = raw_out
                if failed:
                    m = _CLAUDE_EXIT_RE.match(raw_out)
                    if m:
                        exit_code = int(m.group(1))
                        out_text = raw_out[m.end() :]
                diff: list[str] = []
                stat: tuple[int, int] | None = None
                if not failed:
                    diff, stat = _hunks_from_structured_patch(tr.get("structuredPatch"))
                    if (
                        not diff
                        and entry["name"] == "Edit"
                        and isinstance(entry.get("input"), dict)
                    ):
                        old_s = entry["input"].get("old_string")
                        new_s = entry["input"].get("new_string")
                        if isinstance(old_s, str) and isinstance(new_s, str):
                            diff, stat = _make_diff(old_s, new_s)
                    elif tr.get("type") == "create" and isinstance(tr.get("content"), str):
                        stat = (len(tr["content"].splitlines()), 0)
                hint = ""
                if (
                    entry["name"] == "Agent"
                    and not failed
                    and isinstance(tr.get("totalToolUseCount"), int)
                ):
                    parts = [_plural(tr["totalToolUseCount"], "tool")]
                    if isinstance(tr.get("totalDurationMs"), int | float):
                        parts.append(f"{tr['totalDurationMs'] / 1000:.1f}s")
                    hint = " · ".join(parts)
                self._finish_tool(
                    entry,
                    output=out_text,
                    failed=failed,
                    exit_code=exit_code,
                    diff=diff,
                    stat=stat,
                    hint=hint,
                )

    def _feed_codex_or_error(self, kind: str, event: dict[str, Any]) -> None:
        if kind in ("error", "turn.failed"):
            err = event.get("error")
            msg = ""
            if isinstance(err, dict):
                msg = str(err.get("message") or "")
            elif isinstance(err, str):
                msg = err
            msg = msg or str(event.get("message") or kind)
            if kind == "error" and msg.startswith("Reconnecting... "):
                self._put(
                    None, {"kind": "retry", "text": f"Retry {msg.removeprefix('Reconnecting... ')}"}
                )
            else:
                self._put(None, {"kind": "error", "text": _redact(msg)})
            return

        item = event.get("item")
        if not isinstance(item, dict):
            return
        done = kind == "item.completed"
        item_id = str(item.get("id") or f"item-{self.seq}")
        itype = str(item.get("type") or "item")
        key = f"item-{item_id}"

        if itype == "agent_message":
            txt = str(item.get("text") or "").strip()
            if done and txt:
                self._put(key, {"kind": "message", "text": _redact(txt)})
            return
        if itype == "reasoning":
            txt = str(item.get("text") or "").strip()
            if txt:
                self._put(key, {"kind": "thought", "text": _redact(txt)})
            return
        if itype == "error":
            self._put(None, {"kind": "error", "text": _redact(str(item.get("message") or "Error"))})
            return

        failed = item.get("status") == "failed" or (
            isinstance(item.get("exit_code"), int) and item["exit_code"] != 0
        )
        raw_name = itype
        summary = ""
        args: Any = item
        output = ""
        diff: list[str] = []
        stat: tuple[int, int] | None = None

        if itype == "command_execution":
            cmd = _unwrap_shell(str(item.get("command") or ""))
            raw_name = "shell"
            summary = _redact(_relative_path(cmd.splitlines()[0] if cmd else "", self.cwd))[:240]
            args = {"command": cmd}
            output = str(item.get("aggregated_output") or "")
        elif itype == "mcp_tool_call":
            raw_name = f"{item.get('server', 'mcp')}.{item.get('tool', 'call')}"
            args = item.get("arguments")
            err_msg = (
                (item.get("error") or {}).get("message")
                if isinstance(item.get("error"), dict)
                else ""
            )
            if err_msg:
                output = str(err_msg)
                failed = True
            else:
                res = item.get("result") or {}
                output = _plain_text(res.get("content") if isinstance(res, dict) else res)
        elif itype == "file_change":
            raw_name = "edit"
            changes = item.get("changes") or []
            if isinstance(changes, list):
                paths = [
                    _relative_path(str(c.get("path") or ""), self.cwd)
                    for c in changes
                    if isinstance(c, dict) and c.get("path")
                ]
                summary = ", ".join(paths)[:240]
                for c in changes:
                    if isinstance(c, dict) and isinstance(c.get("unified_diff"), str):
                        diff.extend(c["unified_diff"].splitlines())
                if diff:
                    stat = _stat_from_diff(diff)
        elif itype == "web_search":
            raw_name = "websearch"
            summary = str(item.get("query") or "")
            args = {"query": summary}
        elif itype == "todo_list":
            raw_name = "todo"
            summary = _todo_summary(item.get("items") or [])
        else:
            raw_name = str(item.get("tool") or itype)
            args = item.get("arguments") or item.get("command") or item

        entry = self._open_tool(
            key,
            raw_name,
            args,
            status="running",
            summary_override=summary or None,
        )
        if done or itype == "todo_list":
            ec = item.get("exit_code")
            self._finish_tool(
                entry,
                output=output,
                failed=failed,
                exit_code=int(ec) if isinstance(ec, int) else None,
                diff=diff,
                stat=stat,
            )

    def _feed_opencode(self, kind: str, event: dict[str, Any]) -> None:
        if kind == "retry":
            self._put(
                None, {"kind": "retry", "text": _redact(str(event.get("message") or "Retrying"))}
            )
            return
        part = event.get("part")
        if not isinstance(part, dict):
            return
        if kind == "reasoning":
            txt = str(part.get("text") or "").strip()
            if txt:
                self._put(
                    str(part.get("id") or f"r-{self.seq}"),
                    {"kind": "thought", "text": _redact(txt)},
                )
        elif kind == "text":
            txt = str(part.get("text") or "").strip()
            if txt:
                self._put(
                    str(part.get("id") or f"m-{self.seq}"),
                    {"kind": "message", "text": _redact(txt)},
                )
        elif kind == "step_finish":
            tokens = part.get("tokens") or {}
            if isinstance(tokens, dict):
                used = int(tokens.get("input") or 0) + int(
                    (tokens.get("cache") or {}).get("read") or 0
                )
                if used > 0:
                    self.tokens_used = used
            cost = part.get("cost")
            if isinstance(cost, int | float) and cost > 0:
                self.cost_usd = (self.cost_usd or 0.0) + float(cost)
        elif kind == "tool_use":
            state = part.get("state") or {}
            if not isinstance(state, dict):
                return
            st = str(state.get("status") or "running")
            status = {"completed": "done", "error": "failed"}.get(st, "running")
            key = str(part.get("callID") or part.get("id") or f"oc-{self.seq}")
            entry = self._open_tool(
                key, str(part.get("tool") or "Tool"), state.get("input"), status=status
            )
            if status in ("done", "failed"):
                raw_meta = state.get("metadata")
                meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
                out = str(state.get("output") or state.get("error") or "")
                ec = meta.get("exit")
                diff_str = str(meta.get("diff") or "")
                diff = diff_str.splitlines()[:_MAX_DIFF_LINES] if diff_str else []
                stat = _stat_from_diff(diff) if diff else None
                self._finish_tool(
                    entry,
                    output=out,
                    failed=status == "failed",
                    exit_code=int(ec) if isinstance(ec, int) else None,
                    diff=diff,
                    stat=stat,
                )

    def _feed_agy(self, step: dict[str, Any]) -> None:
        index = int(step.get("step_index", -1))
        done = step.get("state") != "ACTIVE"
        stype = str(step.get("step_type") or "")

        if stype == "agent_response":
            delta = str(step.get("text_delta") or "")
            if delta:
                self.agy_texts[index] = self.agy_texts.get(index, "") + delta
            usage = step.get("usage")
            if isinstance(usage, dict):
                used = int(usage.get("input_tokens") or 0) + int(
                    usage.get("cache_read_tokens") or 0
                )
                if used > 0:
                    self.tokens_used = used
            if done:
                text = self.agy_texts.pop(index, "").strip()
                if text:
                    self._put(f"agy-msg-{index}", {"kind": "message", "text": _redact(text)})
            return

        if stype in ("tool", "subagent"):
            key = f"agy-{index}"
            raw_name = str(step.get("tool_name") or stype)
            raw_info = step.get("tool_info")
            info: dict[str, Any] = raw_info if isinstance(raw_info, dict) else {}
            if stype == "subagent":
                subs = (step.get("subagent_info") or {}).get("subagents") or []
                first = subs[0] if subs and isinstance(subs[0], dict) else {}
                params: Any = {
                    "role": first.get("role") or "",
                    "type": first.get("type_name") or "",
                    "prompt": first.get("initial_prompt") or "",
                }
            else:
                params = info.get("parameters")
            entry = self._open_tool(key, raw_name, params, status="running")
            if done:
                failed = step.get("state") == "ERROR"
                raw_out = str(
                    (info.get("error") or {}).get("message")
                    if isinstance(info.get("error"), dict)
                    else info.get("error") or info.get("output") or ""
                )
                cleaned = _AGY_STAMP_RE.sub("", raw_out).replace("\r\n", "\n")
                exit_code: int | None = None
                if raw_name == "run_command":
                    m = _AGY_EXIT_RE.match(cleaned)
                    if m:
                        exit_code = int(m.group(1))
                        cleaned = cleaned[m.end() :]
                elif raw_name == "read_file":
                    cleaned = _AGY_SHOWING_RE.sub("", cleaned)

                diff: list[str] = []
                stat: tuple[int, int] | None = None
                if not failed and isinstance(params, dict):
                    if (
                        raw_name == "edit_file"
                        and isinstance(params.get("Target"), str)
                        and isinstance(params.get("Replacement"), str)
                    ):
                        diff, stat = _make_diff(params["Target"], params["Replacement"])
                    elif raw_name == "edit_file":
                        rm = _AGY_REPLACED_RE.search(cleaned)
                        if rm:
                            stat = (int(rm.group(2)), int(rm.group(3)))
                    elif raw_name == "write_file" and isinstance(params.get("Content"), str):
                        stat = (len(params["Content"].splitlines()), 0)
                self._finish_tool(
                    entry,
                    output=cleaned,
                    failed=failed,
                    exit_code=exit_code,
                    diff=diff,
                    stat=stat,
                )
            return

        if stype == "error_message" and done:
            err = str(step.get("error") or "Error")
            stripped = err.removeprefix("Error: ")
            if stripped.startswith("API error (attempt "):
                self._put(f"agy-err-{index}", {"kind": "retry", "text": _redact(stripped)})
            else:
                self._put(f"agy-err-{index}", {"kind": "error", "text": _redact(err)})
            return

        if stype == "checkpoint" and done:
            raw_usage = step.get("usage")
            cp_usage: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
            before = int(cp_usage.get("input_tokens") or 0) + int(
                cp_usage.get("cache_read_tokens") or 0
            )
            self._put(
                f"agy-cp-{index}",
                {
                    "kind": "compaction",
                    "text": "Context compacted",
                    "before_tokens": before or None,
                    "after_tokens": None,
                },
            )

    def abandon_running(self) -> None:
        for entry in self.entries:
            if entry.get("kind") == "tool" and entry.get("status") == "running":
                entry["status"] = "interrupted"

    def current_activity(self, *, finished: bool) -> str:
        if finished:
            return "Idle"
        if self.thinking_tokens is not None:
            return "Thinking"
        running = [
            e for e in self.entries if e.get("kind") == "tool" and e.get("status") == "running"
        ]
        if running:
            latest = running[-1]
            sub = latest["subtools"][-1]["name"] if latest.get("subtools") else ""
            label = f"{latest['name']} › {sub}" if sub else str(latest["name"])
            extra = f" (+{len(running) - 1} more)" if len(running) > 1 else ""
            return f"Running {label}{extra}"
        return "Working"


@dataclass
class _CachedTurn:
    path: Path
    offset: int
    parser: _TurnParser
    finalized: bool = False


_cache_lock = threading.Lock()
_turn_cache: OrderedDict[tuple[str, int], _CachedTurn] = OrderedDict()


def clear_activity_cache() -> None:
    """Clear the incremental transcript reader cache (primarily for tests)."""
    with _cache_lock:
        _turn_cache.clear()


def _read_turn_incremental(
    child_id: str,
    turn_n: int,
    path: Path,
    *,
    cwd: str,
    harness: str,
    model: str,
    finished: bool,
) -> _TurnParser:
    key = (child_id, turn_n)
    with _cache_lock:
        cached = _turn_cache.get(key)
        size = path.stat().st_size
        if cached is None or cached.path != path or size < cached.offset:
            cached = _CachedTurn(
                path=path,
                offset=0,
                parser=_TurnParser(turn=turn_n, cwd=cwd, harness=harness, model=model),
            )
            _turn_cache[key] = cached
            if len(_turn_cache) > _CACHE_CAPACITY:
                _turn_cache.popitem(last=False)
        else:
            _turn_cache.move_to_end(key)

        if size > cached.offset:
            with path.open("rb") as fh:
                fh.seek(cached.offset)
                chunk = fh.read()
            last_nl = chunk.rfind(b"\n")
            if last_nl != -1:
                complete = chunk[: last_nl + 1]
                cached.offset += len(complete)
                for line in complete.splitlines():
                    cached.parser.feed_line(line)
            elif finished and chunk.strip():
                cached.offset += len(chunk)
                cached.parser.feed_line(chunk)

        if finished and not cached.finalized:
            cached.parser.abandon_running()
            cached.finalized = True

        return copy.deepcopy(cached.parser)


def parse_transcript(
    lines: Iterable[bytes],
    *,
    turn: int = 1,
    cwd: str = "",
    harness: str = "",
    model: str = "",
    finished: bool = False,
) -> dict[str, Any]:
    """Parse raw JSONL stream lines into a structured transcript payload."""
    parser = _TurnParser(turn=turn, cwd=cwd, harness=harness, model=model)
    for line in lines:
        parser.feed_line(line)
    if finished:
        parser.abandon_running()
    return {
        "meta": {
            "harness": harness,
            "model": parser.model or model,
            "tokens_used": parser.tokens_used,
            "context_window": parser.context_window,
            "cost_usd": parser.cost_usd,
            "activity": parser.current_activity(finished=finished),
            "turn_count": 1,
        },
        "entries": parser.entries[-_MAX_ENTRIES:],
    }


def child_transcript(child_id: str, *, force_finished: bool = False) -> dict[str, Any]:
    """Read the incremental structured transcript for a `conclave` child session."""
    empty: dict[str, Any] = {
        "child": child_id,
        "meta": {
            "harness": "",
            "model": "",
            "effort": "",
            "cwd": "",
            "tokens_used": None,
            "context_window": None,
            "cost_usd": None,
            "activity": "Idle",
            "turn_count": 0,
        },
        "entries": [],
    }
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", child_id):
        return empty
    try:
        child = conclave_state.child(child_id)
    except (OSError, ValueError):
        return empty
    if child is None:
        return empty

    cwd = str(getattr(child, "cwd", "") or "")
    harness = str(getattr(child, "harness", "") or "")
    model = str(getattr(child, "model", "") or "")
    effort = str(getattr(child, "effort", "") or "")
    turns = child.turns()
    all_entries: list[dict[str, Any]] = []
    tokens_used: int | None = None
    context_window: int | None = None
    total_cost = 0.0
    has_cost = False
    activity = "Idle"

    for turn in turns[-6:]:
        path = turn.path("stream")
        if not path.is_file():
            continue
        turn_done = force_finished or bool(turn.finished)
        try:
            parsed = _read_turn_incremental(
                child_id,
                turn.n,
                path,
                cwd=cwd,
                harness=harness,
                model=model,
                finished=turn_done,
            )
        except OSError:
            continue
        all_entries.extend(parsed.entries)
        if parsed.model:
            model = parsed.model
        if parsed.tokens_used is not None:
            tokens_used = parsed.tokens_used
        if parsed.context_window is not None:
            context_window = parsed.context_window
        if parsed.cost_usd is not None:
            total_cost += parsed.cost_usd
            has_cost = True
        activity = parsed.current_activity(finished=turn_done)

    return {
        "child": child_id,
        "meta": {
            "harness": harness,
            "model": model,
            "effort": effort,
            "cwd": _relative_path(cwd, "") if cwd else "",
            "tokens_used": tokens_used,
            "context_window": context_window,
            "cost_usd": round(total_cost, 6) if has_cost else None,
            "activity": activity,
            "turn_count": len(turns),
        },
        "entries": all_entries[-_MAX_ENTRIES:],
    }


def step_transcript(step: WorkflowStep) -> dict[str, Any]:
    """Read structured agent transcript for a workflow step."""
    return child_transcript(step.conclave_child_id, force_finished=step.status != "running")
