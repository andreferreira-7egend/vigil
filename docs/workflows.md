# Workflows

Workflows are stored in SQLite (`workflows` table) and authored visually in the dashboard. A workflow has a `slug`, `label`, optional `description`, default `cwd`, `max_turns` loop guard (default `12`), and an ordered list of steps.

## Step Runners

| Runner | Execution | Purpose |
| --- | --- | --- |
| `condition` | Local (zero LLM calls) | Maps source-specific fields into shared `vars.*` templates and branches on event metadata or prior answers. |
| `decision` | Decision model API | Evaluates structured `noul` (Yes/No), `choice`, and `score` questions through a configured model profile with SQLite-backed RPM and daily rate limits. |
| `agent` | Conclave CLI harness | Launches a coding agent (`claude`, `codex`, `opencode`, `agy`), streams its live transcript over SSE, and optionally validates a structured JSON handoff file with automatic repair turns. |
| `send` | Vigil message | Sends the chosen text to a configured peer and returns the delivered text and `message_id`. |
| `shell` | Local process | Runs a command with optional standard input. Returns standard output and captures `exit_code`, `stdout`, and `stderr`. |
| `wait` | Background steps, human review or durable timer | With `settings.join`, waits for the selected actions. Otherwise, with `seconds == 0`, pauses for human review in **Runs**. With `seconds > 0`, persists `resume_at` in SQLite and resumes automatically—even across server restarts. Enabling `refresh_context` re-hydrates upstream conversation messages via the source plugin before continuing. |

## Send a message

Choose **Vigil messages** in Sources as the trigger, add an **Agent**, then add **Send message**. Select the harness and instructions in the agent, and enter the [receiving Vigil’s address](sources.md#vigil-messages-vigil) in the send step. Use **Previous step output** for the agent’s answer. For a direct relay, a first Send step defaults to **Incoming message text**. Use **Custom template** for a combination such as `{{ event.author }} — {{ prev_output }}`.

The step stores a fixed `settings.host`, `port`, optional `token_name`, `sender` and `thread`. The message and thread can use templates. Message content cannot select a destination or secret. Only the rendered message is sent as text. Use a Wait for review before transmitting sensitive output.

## Run a shell command

Choose an executable found on the server’s `PATH` among `sh`, `bash`, `zsh`, `fish`, `dash`, `ksh` and `ash`. Enter a command in the Shell step. It runs with the server user’s permissions and environment. The working directory defaults to the workflow directory, then the server default. The timeout defaults to 60 seconds and can be set between 1 second and 24 hours.

- For untrusted text, use a fixed command such as `wc -w` and choose **Incoming message text** under **Standard input**. This passes data without interpreting it as shell code.
- **Insert variable** adds a quoted argument, as in `printf '%s' {{ event.title | shellquote }}`. Place it outside any other quotes. Raw Jinja interpolation can execute untrusted text as code. Avoid evaluating interpolated code or supplying untrusted options to a command.
- **Continue on nonzero exit** allows routing on `vars.exit_code == "0"` or `vars.stderr`. By default a nonzero exit fails the step. Cancellation and timeout stop the process group. Vigil stores the rendered command and up to 64 KiB of each stream in run history. Keep credentials out of templates and output.

## Run steps in parallel

**When to continue** controls when the next action starts. **Wait for completion** is the default. Choose **Continue immediately** on Agent, Decision, Shell or Send message to start it in the background. Consecutive background actions share the preceding foreground output. The canvas groups those actions side by side. Routes still choose a single path.

For example, run a review and a word count on one message, then send both results.

1. Add an Agent named **Review** and a Shell named **Count**. Choose **Incoming message text** for the agent input and for the shell’s standard input. Enter `wc -w` as the command.
2. Set both actions to **Continue immediately** (`settings.background = true`). You can insert other foreground work here.
3. Add a **Wait** and select **After background steps finish**. Choose **All outstanding steps** (`settings.join = ["*"]`) or **Selected steps** (an array of earlier background step IDs). A later Wait can collect the remaining actions. Skipped actions contribute no results.
4. Add **Send message**. Previous step output contains the joined results in workflow order. To use one result, select **Output · Review** or **Output · Count**. You can also pick a named branch’s status or values in Routes.

Background results become available to templates after a Wait. They stay under `step["<id>"].output`, `.status` and `.vars` so two commands can return different exit codes. Configure routes or review after the Wait. By default a failed action stops the run at the Wait. **Continue if a step failed** enables routes on `vars.join_status` (`done` or `failed`) and `vars.failed_steps`. An agent that exhausts background handoff repairs counts as failed.

A run can have eight active background actions plus its foreground step. Other actions queue. The engine waits for remaining work before finishing, pausing for review, looping back or handing off to another workflow. Unhandled failures fail the run. Stopping a run cancels background work too. Restarting during active background work marks the interrupted run failed to avoid replaying side effects.

## Stable Step IDs & Jinja Context

Every step carries a stable `id` (e.g., `s_a8f2c1`). `goto` routes target `step.id`, so renaming or reordering steps never breaks jumps.

Prompts, condition mappings, route conditions, feedback, and output templates render in a sandboxed Jinja2 environment with `| float` and `| lower` filters and these top-level bindings:

- `event` — `id`, `source`, `type`, `title`, `author`, `url`, `occurred_at`, `conversation_key`, `messages` (grouped current messages), `history` (earlier chronological conversation messages), `payload`.
- `previous_messages` — shorthand alias for `event.history`.
- `conversation` — prior Vigil history sharing `event.conversation_key`: `key`, `prior_events` (earlier stored items), and `prior_runs` (latest workflow run and `final_output` for each earlier item).
- `event_message` — primary message text from the source’s default message template.
- `event_context` — source-formatted plain text summary of the incoming item (including grouped messages, `Previous Messages`, and prior Vigil runs).
- `vars` — accumulated dictionary of all mapped condition fields, decision answers (`<name>` plus `<name>_prob` / `<name>_conf` / `<name>_norm`), and validated agent outputs.
- `step` — per-step results accessible by `step.<step_id>` or 1-based `step.<index>` (`output`, `vars`, `name`, `status`).
- `prev_output` — the most recent foreground output, including a Wait’s collected results.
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

`POST /api/workflows/preview` validates the draft and executes using simulated outputs. It never executes shell commands, sends messages, starts agents or calls model APIs.

- `mode: "workflow"` walks the entire workflow from step 1 up to `max_turns` using sample variables and a sample (or real) inbox item, returning a full step-by-step `trace`, final status, and inbox status.
- `mode: "step"` renders a single step’s input, mapped fields and matched route. Shell previews include standard input, and Send previews include the destination and message.
