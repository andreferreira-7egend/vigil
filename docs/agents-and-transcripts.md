# Agents & Transcripts

Agent steps delegate autonomous coding and investigation tasks to [agent-conclave](https://pypi.org/project/agent-conclave/) harnesses (`claude`, `codex`, `opencode`, `agy`).

## Harness Detection & Dynamic Model Catalog (`catalog.py`)

- **Detection**: checks local `PATH` for each harness executable. Users can draft and save workflows targeting uninstalled harnesses (the API returns non-blocking `warnings`), while live runs require the executable to be installed.
- **Caching**: `harness_catalog(name, refresh=False)` caches model and effort discovery per harness for 300 seconds in memory. Clicking **Refresh** in the dashboard sends `refresh: true` to bypass the cache immediately.
- **Effort reconciliation (`effort_baked`)**: harnesses whose model IDs already encode reasoning effort (such as `agy` `-low` / `-medium` / `-high` variants) return `effort_baked: true` with an empty `efforts` list, so the UI indicates effort is included in the model instead of offering a duplicate effort picker.

## Unified Incremental Transcript Parser (`activity.py`)

While an agent step runs—and after it finishes—`activity.py` parses the Conclave child's native session logs (`claude` stream-json, `codex` events, `opencode` JSONL, and `agy` step events) into one normalized transcript model:

```json
{
  "child": "claude-1",
  "meta": {
    "harness": "claude",
    "model": "claude-sonnet-4-6",
    "effort": "high",
    "cwd": "/path/to/repo",
    "tokens_used": 42100,
    "context_window": 200000,
    "cost_usd": 0.018,
    "activity": "Running Shell",
    "turn_count": 2
  },
  "entries": [
    { "kind": "thought", "text": "..." },
    {
      "kind": "tool",
      "name": "Edit",
      "summary": "src/app.py",
      "status": "done",
      "diff": ["@@ -1,2 +1,2 @@", "-old", "+new"],
      "stat": [1, 1],
      "result_hint": "",
      "subtools": []
    },
    { "kind": "message", "text": "..." }
  ]
}
```

### Key Properties

- **Incremental byte-offset caching**: parsers track `(path, mtime_ns, size, inode, byte_offset)` in memory and read only newly appended bytes on each tick—never truncating early history or re-parsing whole multi-megabyte JSONL files from byte zero.
- **Normalized tools & diffs**: maps harness-specific tool names (`Bash`/`run_command`/`exec_command` -> `Shell`, `edit_file`/`apply_patch` -> `Edit`, `read_file` -> `Read`, etc.), relativizes file paths to `cwd`, computes real unified diffs via `difflib` with `[added, deleted]` line stats, extracts non-zero command exit codes, and attaches nested subagent tool calls (`subtools`).
- **Secret redaction**: strips bearer tokens, `sk-*` / `ghp_*` / `xox*` / `AIza*` keys, and URL userinfo credentials from tool inputs, outputs, thoughts, and messages.
- **Live SSE delivery**: during `run_agent_step_turn()`, the engine periodically pushes updated transcripts over `/api/stream` as `step_activity` events; the dashboard merges live SSE frames with `GET /api/runs/{id}/steps/{idx}/transcript` and automatically folds long consecutive tool streaks while leaving assistant prose expanded.
