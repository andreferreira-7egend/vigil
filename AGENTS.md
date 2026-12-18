# Vigil

Local-first inbox poller, visual workflow engine, and monochrome dashboard (`vigil serve`) for routing incoming items from GitHub, Azure DevOps, and Slack with conditions, decision models, durable wait gates, and Conclave coding agents.

Python 3.12+ (`uv_build`, `agent-conclave`, `jinja2`, `tomlkit`) + React 19 / TypeScript (`esbuild` bundle in `src/vigil/static/`).

## Read Before Editing

- [Working principles](docs/agents/working.md) — design philosophy, cutting legacy code, timeless docs, verification boundaries.
- [Backend guide](docs/agents/backend.md) — Python modules, workspace/secrets invariants, adding sources, SQLite store, HTTP/SSE API.
- [Frontend guide](docs/agents/frontend.md) — `web/src/` architecture, schema-driven UI, canvas, live transcripts, Playwright e2e.

## Architecture & Topic Docs

- [Architecture](docs/architecture.md) — single-workspace layout, end-to-end flow, security boundaries.
- [Workflows](docs/workflows.md) — `condition`, `decision`, `agent`, `wait` steps, Jinja2 context, routing, durable timers, dry-run tracing.
- [Sources](docs/sources.md) — `SourcePoller` plugin contract, built-in sources, cursor/hydration model.
- [Agents & transcripts](docs/agents-and-transcripts.md) — Conclave harnesses, dynamic model catalogs, incremental JSONL transcript parsing.

## Core Invariants

- **Single workspace, empty by default**: `vigil serve` and every CLI command share `~/.config/vigil/config.toml`, `~/.config/vigil/secrets/.env` (`0600`), and `~/.local/share/vigil/state.db`. Nothing polls or dispatches until enabled.
- **Secrets never read `os.environ`**: `resolve_secret` reads only workspace dotenv files. Never add silent shell-env fallbacks.
- **One source of truth**: source settings, sample events, and mappable fields come from each `SourcePoller` plugin (`source_schemas`). Do not hardcode per-source UI forms or field maps in `web/`.
- **Localhost-only HTTP**: `server/handlers.py` enforces loopback binding, `Host`, and `Origin` checks. Preserve these on every endpoint.
- **No live network calls in tests**: unit and browser tests run exclusively against local fakes/fixtures.

## Verification

```bash
uv run ruff check src tests
uv run ruff format --check src tests
uv run mypy src tests
uv run python -m unittest discover -s tests -v
cd web && npm run check
cd web && PLAYWRIGHT_CHANNEL=chrome npm test
```
