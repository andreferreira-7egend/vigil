# Backend Guide

## Package Map (`src/vigil/`)

| Module | Responsibility |
| --- | --- |
| `config.py` | XDG workspace paths, `AppConfig` dataclasses, TOML loading/patching (`tomlkit`), `0600` `.env` secret store (`resolve_secret`, `save_secret`, `secret_status`). |
| `sources/base.py` | `SourcePoller` protocol (`hydrate_event`), `SettingDef`, `SourceFieldDef`, `AuthFlow`, `PollEvent`, `canonical_message`, `debounce_settings_schema`, `format_history_lines`, `PollResult`, `CheckResult`, `source_schema_dict`. |
| `sources/{github,ado,slack}.py` | Self-describing polling sources with hydration, cursors, authentication, settings and fields. |
| `sources/__init__.py` | `POLLERS` registry, `source_schemas()`, `format_event_context()`. |
| `sources/vigil.py`, `messages.py` | Push source schema, optional token authentication, separate TCP listener, validated messages and delivery acknowledgements. |
| `parallel.py`, `shell.py` | Background step scheduling and joins, local shell discovery and bounded process execution. |
| `workflow_spec.py` | Canonical runners (`condition`, `decision`, `agent`, `wait`, `shell`, `send`), stable `step.id`, Jinja2 `SandboxedEnvironment` (`| float`, `| lower`), outputs/decisions/routes normalization, agent handoff contract. |
| `store/{schema,events,workflows}.py` | SQLite WAL store, auto-migrations, 6-status inbox (`EVENT_STATUSES`, `USER_EVENT_STATUSES`), intake debounce coalescing (`conversation_key`, `first_seen_at`, `ready_at`, `event_external_ids`), batch status/dispatch operations, decision throttle log, workflows, runs, and steps (`resume_at`). |
| `decisions.py` | Decision model execution (`gemini` Decisions API and `openai`-compatible chat completions), strict answer validation, SQLite RPM/daily rate limiting. |
| `catalog.py` | TTL-cached Conclave harness detection and model/effort discovery (including `agy` `effort_baked` reconciliation) plus decision provider model listing. |
| `activity.py` | Incremental byte-offset JSONL transcript parser across `claude`, `codex`, `opencode`, and `agy` (thoughts, normalized tools, unified diffs, subtools, redaction, token/cost meta). |
| `runner.py` | `EventBus`, `WorkflowEngine` (unified step runner, handoff repair loop, durable `Wait` timer recovery + `refresh_context` hydration, active run cancellation, concurrency slot draining, inbox status sync), `BackgroundPoller` (wakes on poll interval and settling `ready_at` deadlines). |
| `server/{__init__,handlers,preview}.py` | `DashboardApp`, localhost-locked HTTP + SSE server, REST endpoints (including `POST /api/events/{id}/dispatch` and `POST /api/events/batch`), `SlackLogin`, and step/workflow dry-run previewer. |
| `cli.py` | Thin CLI (`serve`, `auth slack`, `doctor`, `poll`, `queue`, `claim`, `ack`, `fail`) sharing the unified workspace. |

## Adding a New Source Plugin

1. Create `src/vigil/sources/<name>.py` implementing `SourcePoller`:
   - Metadata: `name`, `label`, `description`, `auth_flow`, `settings_schema`, `fields`, `default_message_template`, `sample_event`.
   - Runtime: `validate_enabled(config)`, `doctor(config)`, `poll(config, store)`, `format_event(event)`.
2. Add its dataclass to `AppConfig` in `config.py` (default `enabled=False`) and include it in `app_config_summary` under `settings.sources`.
3. Register the instance in `POLLERS` inside `src/vigil/sources/__init__.py`.
4. Add unit tests with fake HTTP/CLI boundaries in `tests/test_<name>.py`. The React Sources, Condition Mappings, and Preview UIs pick up the new source automatically via `source_schemas`.

## Store & Concurrency Rules

- Always wrap multi-statement mutations in `BEGIN IMMEDIATE` / `COMMIT` / `ROLLBACK`.
- Use `Store.recover_interrupted_runs()` and `Store.recover_interrupted_events()` on server startup: durable delay `wait` steps with `resume_at` are re-scheduled rather than failed.
- Never allow `resolve_secret` to fall back to `os.environ`. CLI auth fallbacks (`use_gh_cli`, `use_az_cli`) must be explicit opt-in booleans defaulting to `False`.

## Testing Rules

- All tests live in `tests/` using standard `unittest`.
- Inject fake HTTP openers, fake subprocess runners, and temporary workspaces (`tempfile.TemporaryDirectory`) — never hit real network endpoints or `~/.config/vigil`.
- Run `uv run ruff check src tests`, `uv run ruff format --check src tests`, `uv run mypy src tests`, and `uv run python -m unittest discover -s tests -v`.
