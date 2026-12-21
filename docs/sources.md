# Sources

Every source is a self-describing plugin implementing `SourcePoller` (`src/vigil/sources/base.py`) and registered in `POLLERS` (`src/vigil/sources/__init__.py`).

## Plugin Contract

Each plugin exposes both **runtime operations** and **UI/workflow metadata**:

- **Metadata** (`source_schema_dict`):
  - `name`, `label`, `description`
  - `auth_flow` (`secret` or `slack_oauth`)
  - `settings_schema`: ordered `SettingDef` list (`toggle`, `text`, `number`, `select`, `multiselect`, `tags`, `secret`), grouped by `section`, with optional `advanced` disclosure and `when_field`/`when_value` conditional visibility
  - `fields`: mappable `SourceFieldDef` list (`key`, `label`, `template`, `sample`) used by Condition mappings and Preview
  - `default_message_template`: Jinja expression extracting the primary human text for the source
  - `sample_event`: realistic default payload used for offline workflow dry-runs
- **Runtime**:
  - `validate_enabled(config)` — validates required settings before saving or polling
  - `doctor(config)` — verifies authentication and connectivity without mutating cursors
  - `poll(store, config)` — fetches new items using SQLite cursors, populates `conversation_key`, canonical chronological `history` and `messages`, and returns `PollResult`
  - `hydrate_event(event, config)` — re-fetches upstream conversation activity for an existing event (used by `wait` steps with `refresh_context = true`)
  - `format_event(event)` — formats a `StoredEvent` into readable plain text (`event_context`)

Sources expose grouping controls via `debounce_settings_schema()`. Polling sources can also configure how much upstream context to hydrate. A source with `push = true` receives events directly while `vigil serve` runs and skips scheduled polls.

The HTTP server exposes all registered schemas via `GET /api/state` (`source_schemas`) and live discovered payload keys via `GET /api/sources/{name}/fields`, so the React Sources, Condition Mappings, and Preview panels stay automatically synchronized with backend plugins.

## Built-In Sources

### Vigil messages (`vigil`)

1. On the receiver, open **Sources → Vigil messages** and enable the source. Keep `127.0.0.1` for local connections or a tunnel. To accept direct connections, enter an IP assigned to this machine. The message port defaults to TCP 8788.
2. For authenticated delivery, enable **Require a shared token** and save a random, high-entropy secret as `VIGIL_TOKEN`. Use a trusted network or encrypted tunnel. The token authenticates the message and acknowledgement with HMAC-SHA256. The text is sent in cleartext. With authentication off, anyone who can reach the listener can submit items and trigger configured workflows.
3. Keep **Manual only** to inspect incoming items first, or choose a workflow. Save the source to start listening. **Check settings** validates the configuration locally. **Save source** binds the port. The dashboard and API stay on loopback.
4. On the sender, add a **Send message** step. Enter the receiver’s reachable IP or hostname and match its port and token settings. The sender can use any workspace secret name for the same token value. Only machines receiving messages need the source enabled.

Delivery uses a dedicated TCP connection and a versioned, newline-terminated JSON message with a 256 KiB frame limit. Vigil acknowledges after SQLite records the item. Repeated IDs are acknowledged once stored without dispatching a duplicate. A manual rerun generates a new ID, so check the receiver if an acknowledgement is lost. Forwarding stops after eight hops to bound automatic reply loops. Reachability, port forwarding and encryption are up to the operator.

The event contains `event.payload.text`, `sender`, `peer` (the connecting IP), `thread`, and `hops`. The sender label is supplied by the sender. Treat it as untrusted text. A thread sets the conversation key `vigil:<thread>` for local history and optional grouping. Sending from another source starts a new thread by default. Forwarding a Vigil message continues its thread unless the step supplies a different thread template.

### GitHub (`github`)

- **Authentication**: `GITHUB_TOKEN` (or `GH_TOKEN`) saved in workspace `secrets/.env`, or optional opt-in `use_gh_cli = true` (`gh auth token`).
- **Polling**: polls `/notifications` with `If-Modified-Since` / `ETag` conditional requests, hydrates PR/issue bodies (stripping HTML comments), newest issue comments via tail pagination, inline review comments (`path`, `line`, `diff_hunk`), and reviews (`APPROVED`, `CHANGES_REQUESTED`, `COMMENTED`) into canonical chronological `history`, and optionally searches open review requests and mentions (`include_review_search`).
- **Conversation key**: `github:<owner/repo>#<number>` (or `github:notif:<id>` for non-numbered subjects like Discussions).
- **Filters & Grouping**: `reasons` (`review_requested`, `mention`, `assign`, `author`, `comment`, `team_mention`), `subject_types` (`PullRequest`, `Issue`, `Discussion`), `ignore_self`, `lookback_hours`, `max_pages`, `debounce_seconds`, `context_messages`, `max_wait_seconds`.

### Azure DevOps (`ado`)

- **Authentication**: PAT stored in workspace `secrets/.env` under `token_env_vars` (default `ADO_PAT`), or optional opt-in `use_az_cli = true` (`az account get-access-token`).
- **Polling**: runs WIQL queries across configured `projects` (or all organization projects when empty), detects new `@mentions` in work item descriptions and comments against `ado_work_items` state, resolves `@<GUID>` mentions via work item identities and `renderedText`, handles both Markdown (preserving generics like `Array<string>`) and HTML (stripping `<style>`/`<script>` and preserving links), and hydrates `Description`, `ReproSteps`, `AcceptanceCriteria`, `Tags`, `IterationPath`, `Parent`, and chronological `history`.
- **Conversation key**: `ado:<org>/<project>#<work_item_id>`.
- **Filters & Grouping**: `org`, `projects`, `ignore_self`, `lookback_hours`, `overlap_minutes`, `max_items_per_poll`, `debounce_seconds`, `context_messages`, `max_wait_seconds`.

### Slack (`slack`)

- **Authentication**: Slack MCP OAuth flow (`POST /api/slack/login` or `vigil auth slack`), storing the OAuth token in the workspace config directory (`0600`), or optional `claude-mock` local bridge.
- **Polling**: paginates Slack search results for mentions and optionally direct messages (`include_to_me`), cleans Slack mrkdwn (`<@U…>`, `<#C…>`, links, entities), derives peer names for DMs (`DM · <Peer>`), captures `Context before:`/`Context after:`, and hydrates thread replies (`slack_read_thread`) or recent channel messages (`slack_read_channel`) into canonical chronological `history`.
- **Conversation key**: `slack:<channel_id>:<thread_ts>` for threads, or `slack:<channel_id>` for channel/DM streams.
- **Filters & Grouping**: `ignore_self`, `include_to_me`, `hydrate_threads`, `lookback_hours`, `user_id`, `debounce_seconds`, `context_messages`, `max_wait_seconds`, plus advanced OAuth/MCP settings.
