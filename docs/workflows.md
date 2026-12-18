# Workflows

Workflows are stored in SQLite (`workflows` table) and authored visually in the dashboard. A workflow has a `slug`, `label`, optional `description`, default `cwd`, `max_turns` loop guard (default `12`), and an ordered list of steps.

## Step Runners

| Runner | Execution | Purpose |
| --- | --- | --- |
| `condition` | Local (zero LLM calls) | Maps source-specific fields into shared `vars.*` templates and branches on event metadata or prior answers. |
| `decision` | Decision model API | Evaluates structured `noul` (Yes/No), `choice`, and `score` questions through a configured model profile with SQLite-backed RPM and daily rate limits. |
| `agent` | Conclave CLI harness | Launches a coding agent (`claude`, `codex`, `opencode`, `agy`), streams its live transcript over SSE, and optionally validates a structured JSON handoff file with automatic repair turns. |
| `wait` | Human gate or durable timer | With `seconds == 0`, pauses for human review in **Runs**. With `seconds > 0`, persists `resume_at` in SQLite and resumes automatically—even across server restarts. Enabling `refresh_context` re-hydrates upstream conversation messages via the source plugin before continuing. |

## Stable Step IDs & Jinja Context

Every step carries a stable `id` (e.g., `s_a8f2c1`). `goto` routes target `step.id`, so renaming or reordering steps never breaks jumps.

Prompts, condition mappings, route conditions, feedback, and output templates render in a sandboxed Jinja2 environment with `| float` and `| lower` filters and these top-level bindings:

- `event` — `id`, `source`, `type`, `title`, `author`, `url`, `occurred_at`, `conversation_key`, `messages` (grouped current messages), `history` (earlier chronological conversation messages), `payload`.
- `previous_messages` — shorthand alias for `event.history`.
- `conversation` — prior Vigil history sharing `event.conversation_key`: `key`, `prior_events` (earlier stored items), and `prior_runs` (latest workflow run and `final_output` for each earlier item).
- `event_context` — source-formatted plain text summary of the incoming item (including grouped messages, `Previous Messages`, and prior Vigil runs).
- `vars` — accumulated dictionary of all mapped condition fields, decision answers (`<name>` plus `<name>_prob` / `<name>_conf` / `<name>_norm`), and validated agent outputs.
- `step` — per-step results accessible by `step.<step_id>` or 1-based `step.<index>` (`output`, `vars`, `name`, `status`).
- `prev_output` — text output of the immediately preceding step.
- `step_outputs` — combined formatted outputs of all prior steps.
- `steering` — human review note or `goto` route feedback.
- `total_turns` — turns executed so far in the run.

## Structured Agent Outputs & Repair Loop

When an `agent` step defines `outputs` (`text` or `enum`, `required`, optional `default`):

1. The engine creates a unique JSON handoff path under `<data_dir>/handoffs/` and appends strict write instructions to the agent prompt.
2. After the agent turn finishes, the engine reads and validates the JSON file against the schema.
3. If the file is missing, malformed, or fails validation, the engine resumes the same Conclave session up to `max_repair_turns` times with exact error feedback.
4. If validation still fails after all repair turns, the run pauses in `waiting_review` so the user can edit values manually or steer the agent in **Runs**.

## Routing

Routes on a step evaluate in order; the first truthy Jinja `when` expression (or `always`) wins. If none match, execution advances to the next step (or finishes on the last step).

| Action | Behavior |
| --- | --- |
| `next` | Continue to the next step. |
| `goto` | Jump to a step by `target` (`step.id`), optionally resuming its Conclave session (`resume_session`) and passing rendered `feedback`. |
| `pause` | Pause the run in `waiting_review` and mark the inbox item `review` (unless overridden by `event_status`). |
| `workflow` | Finish the current run and start another workflow (`target` = slug) on the same item, carrying over `vars` and `feedback`. Chained handoffs pause automatically after 5 hops. |
| `exit` | Finish the workflow early (`exited_early`), optionally setting `event_status` (`done`, `ignored`, `review`, `failed`) and custom `output`. |

## Dry-Run Preview & Full Workflow Trace

`POST /api/workflows/preview` validates the draft and executes without calling external APIs or mutating SQLite:

- `mode: "workflow"` walks the entire workflow from step 1 up to `max_turns` using sample variables and a sample (or real) inbox item, returning a full step-by-step `trace`, final status, and inbox status.
- `mode: "step"` renders a single step's prompt, decision payload, mapped fields, and matched route.
