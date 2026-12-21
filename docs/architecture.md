# Architecture

Vigil is a single-process local tool organized into four clean layers sharing one XDG workspace.

```
Sources (github, ado, slack, vigil)
   │  poll + hydrate + cursor checkpoint, or dedicated TCP message listener
   ▼
SQLite Store (WAL)
   │  events (6 statuses · conversation_key · ready_at debounce) · event_external_ids · workflows · runs · steps
   ▼
Workflow Engine (runner.py)
   │  condition · decision (throttled) · agent · shell · send · wait (join, review or timer)
   ▼
HTTP + SSE Server (server/)  ◄──►  React Dashboard (web/src/ -> static/)
```

## Single Workspace

Every entry point (`vigil serve` and every CLI command) opens the same workspace via `open_workspace()`:

- **Configuration**: `~/.config/vigil/config.toml` (auto-initialized empty on first run; patched without losing comments via `tomlkit`).
- **Secrets**: `~/.config/vigil/secrets/.env` written with `0600` permissions. `resolve_secret()` reads workspace dotenv files exclusively and never inspects `os.environ`.
- **Database**: `~/.local/share/vigil/state.db` in SQLite WAL mode with automatic additive migrations.

Nothing polls or dispatches until a source is enabled and (optionally) linked to a trigger workflow in `[server.triggers]`.

## Inbox Status Lifecycle & Intake Grouping

Each incoming event moves cleanly through six statuses split into user-settable and system-managed states:

| Status | Kind | Meaning |
| --- | --- | --- |
| `pending` | User / System | Newly polled (or settling during intake debounce) and waiting for manual action or automatic workflow dispatch. |
| `in_progress` | System (**Running**) | A workflow run is currently executing on this item (or claimed via CLI). |
| `review` | User / System | Flagged for human review — either manually or when a workflow pauses at a `wait` or `pause` route. |
| `failed` | System | A run failed and needs inspection, retry, or dismissal. |
| `done` | User / System | Completed cleanly. |
| `ignored` | User / System | Explicitly dismissed by a workflow route (`event_status = "ignored"`) or user action. |

The active **Inbox** bucket shows `pending`, `in_progress`, `review`, and `failed`. Users can only set user-managed statuses (`pending`, `review`, `done`, `ignored`) from the dashboard; switching an item away from `in_progress` cancels any active run on that item.

### Conversation Identity & Debounce Coalescing

Every polled event carries a stable `conversation_key` (e.g., `slack:<channel>:<thread_ts>`, `github:<owner/repo>#<num>`, `ado:<org>/<project>#<id>`). When a source configures `debounce_seconds > 0`, new events receive a `ready_at` deadline and rapid follow-ups sharing `(source, conversation_key)` coalesce into the settling `pending` event up to `max_wait_seconds`. Individual external IDs are persisted in `event_external_ids` so re-polling stays idempotent. `BackgroundPoller` wakes automatically when `ready_at` elapses, or users can release items early via **Dispatch now**.

## Startup Recovery & Concurrency

On server startup, `WorkflowEngine.recover_on_startup()`:

1. Partitions interrupted `running` runs:
   - Delay `wait` steps with a persisted `resume_at` timestamp and no other running steps are re-scheduled to wake on time (or immediately if elapsed).
   - Other mid-turn runs are marked `failed` with a clear restart message.
2. Resets orphaned `in_progress` events that have no active run back to `pending`.

`BackgroundPoller` enforces `server.max_parallel_runs`. Whenever any run pauses, completes, fails, or cancels, `WorkflowEngine` invokes `on_slot_free`, immediately dispatching the next queued `pending` event whose source has a trigger workflow.

Workflows can schedule independent background steps in the same run. Each step writes its own status, variables and output. A foreground Wait collects results in definition order. The run holds one workflow slot until outstanding actions settle.

## Security Model

- **Loopback-only HTTP**: `server/handlers.py` binds to `127.0.0.1` / `::1` / `localhost`, checks the `Host` header on every request, and requires same-origin `Origin` headers on mutating requests.
- **Message listener** — [Vigil messages](sources.md#vigil-messages-vigil) uses a separate opt-in TCP socket with no dashboard endpoints. Use a shared token and an encrypted network for remote workflows.
- **No secret leakage**: `/api/state` exposes only secret status (`saved` or `missing`), never secret values. `activity.py` redacts bearer tokens, API keys, and passwords before streaming transcripts.
- **Sandboxed templates**: all Jinja2 prompt and route expressions execute inside `jinja2.sandbox.SandboxedEnvironment`.
- **Shell actions** — Commands run as the server user. Keep untrusted data on standard input and use the shell argument quoting filter for individual arguments.
- **Autonomous agent caution**: Conclave agents run shell commands and edit files without interactive confirmation. Place a manual `wait` step before an `agent` step whenever processing untrusted input.
