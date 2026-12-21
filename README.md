# Vigil

Vigil collects items from **GitHub**, **Azure DevOps**, **Slack**, and **other Vigils** into a local inbox. Build visual workflows that route items, run shell commands, delegate to Conclave agents, and send results to other machines.

Everything starts empty and can be configured end-to-end from the browser dashboard — sources, secrets, decision models with rate limits, agent harnesses, triggers, and workflows.

## Quick Start

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
uv run vigil serve
```

Open `http://127.0.0.1:8787` to set up sources, secrets, decision models, and workflows.

For a simple **receive → agent → send** workflow, enable [Vigil messages](docs/sources.md#vigil-messages-vigil) on the receiving machines. In the workflow editor, add an Agent followed by Send message, enter the destination IP and select the workflow as the source trigger. Preview the workflow before enabling automatic runs.

`uv run` installs the Conclave dependency. Agent steps need an installed, signed-in harness. [Conclave’s optional setup](docs/agents-and-transcripts.md#installation) is separate. Messaging and shell steps work without a harness.

## Workspace Layout

Both `vigil serve` and all CLI subcommands share one XDG workspace (override with `--config /path/to/config.toml` or `VIGIL_CONFIG`):

- `~/.config/vigil/config.toml` — sources, triggers, server settings, and decision model profiles.
- `~/.config/vigil/secrets/.env` — owner-only (`0600`) secret storage; secrets are never read from host shell environment variables.
- `~/.local/share/vigil/state.db` — SQLite (WAL) store for cursors, inbox items, workflow definitions, runs, step transcripts metadata, and rate-limit logs.

## CLI Commands

```bash
vigil serve                     # Start the local dashboard + API server
vigil doctor                    # Check enabled sources and auth reachability
vigil poll                      # Run one poll cycle across enabled sources
vigil auth slack                # Run the Slack MCP OAuth flow from the terminal
vigil queue --status pending    # Inspect queued inbox items
vigil claim / ack / fail        # Claim or resolve inbox items manually
```

## Documentation

- [Architecture](docs/architecture.md) — system overview, data flow, and security model.
- [Workflows](docs/workflows.md) — steps, parallel execution, selective waits, branching, loops, and dry-run tracing.
- [Sources](docs/sources.md) — built-in sources and the self-describing plugin contract.
- [Agents & transcripts](docs/agents-and-transcripts.md) — Conclave harnesses, model catalogs, and live transcripts.

## Development

```bash
uv run ruff check src tests
uv run ruff format --check src tests
uv run mypy src tests
uv run python -m unittest discover -s tests -v
cd web && npm install && npm run check
cd web && PLAYWRIGHT_CHANNEL=chrome npm test
```
