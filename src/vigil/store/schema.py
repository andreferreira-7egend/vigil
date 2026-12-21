"""SQLite schema, migrations, and immutable store record types."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from typing import Any

from vigil.workflow_spec import normalize_runner

EVENT_STATUSES = frozenset({"pending", "in_progress", "review", "done", "ignored", "failed"})
USER_EVENT_STATUSES = frozenset({"pending", "review", "done", "ignored"})

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS cursors (
    source TEXT PRIMARY KEY,
    cursor TEXT NOT NULL,
    meta_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ado_work_items (
    work_item_id INTEGER PRIMARY KEY,
    project TEXT NOT NULL,
    rev INTEGER NOT NULL,
    comment_count INTEGER NOT NULL,
    description_hash TEXT NOT NULL,
    changed_date TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    conversation_key TEXT NOT NULL DEFAULT '',
    event_type TEXT NOT NULL,
    title TEXT NOT NULL,
    author TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    occurred_at TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    first_seen_at TEXT,
    ready_at TEXT,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    claimed_at TEXT,
    finished_at TEXT,
    error TEXT,
    UNIQUE(source, external_id)
);

CREATE TABLE IF NOT EXISTS event_external_ids (
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    PRIMARY KEY (source, external_id)
);

CREATE INDEX IF NOT EXISTS idx_events_status_occurred
ON events(status, occurred_at);

CREATE TABLE IF NOT EXISTS decision_requests (
    profile TEXT NOT NULL,
    started_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_decision_requests ON decision_requests(profile, started_at);

CREATE TABLE IF NOT EXISTS workflows (
    slug TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    cwd TEXT,
    max_turns INTEGER NOT NULL DEFAULT 12,
    steps_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS workflow_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    workflow_slug TEXT NOT NULL,
    workflow_label TEXT NOT NULL,
    status TEXT NOT NULL,
    current_step INTEGER NOT NULL DEFAULT 0,
    total_turns INTEGER NOT NULL DEFAULT 0,
    max_turns INTEGER NOT NULL DEFAULT 12,
    vars_json TEXT NOT NULL DEFAULT '{}',
    initial_vars_json TEXT NOT NULL DEFAULT '{}',
    route_log_json TEXT NOT NULL DEFAULT '[]',
    final_output TEXT NOT NULL DEFAULT '',
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_workflow_runs_event_created
ON workflow_runs(event_id, created_at);

CREATE INDEX IF NOT EXISTS idx_workflow_runs_status
ON workflow_runs(status);

CREATE TABLE IF NOT EXISTS workflow_steps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES workflow_runs(id) ON DELETE CASCADE,
    step_index INTEGER NOT NULL,
    step_id TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL,
    runner TEXT NOT NULL DEFAULT 'agent',
    harness TEXT NOT NULL,
    model TEXT,
    effort TEXT,
    cwd TEXT,
    instructions TEXT NOT NULL DEFAULT '',
    prompt_template TEXT NOT NULL DEFAULT '',
    rendered_prompt TEXT NOT NULL DEFAULT '',
    pause_after INTEGER NOT NULL DEFAULT 0,
    extra_json TEXT NOT NULL DEFAULT '[]',
    outputs_json TEXT NOT NULL DEFAULT '{}',
    settings_json TEXT NOT NULL DEFAULT '{}',
    decisions_json TEXT NOT NULL DEFAULT '{}',
    routes_json TEXT NOT NULL DEFAULT '[]',
    max_repair_turns INTEGER NOT NULL DEFAULT 3,
    status TEXT NOT NULL DEFAULT 'pending',
    conclave_child_id TEXT NOT NULL DEFAULT '',
    turn_number INTEGER NOT NULL DEFAULT 0,
    steering_note TEXT NOT NULL DEFAULT '',
    result_file TEXT NOT NULL DEFAULT '',
    vars_json TEXT NOT NULL DEFAULT '{}',
    route_note TEXT NOT NULL DEFAULT '',
    output_text TEXT NOT NULL DEFAULT '',
    resume_at TEXT,
    error TEXT,
    started_at TEXT,
    finished_at TEXT,
    UNIQUE(run_id, step_index)
);
"""


def migrate_schema(conn: sqlite3.Connection) -> None:
    """Apply additive column migrations and normalize any legacy event statuses."""
    migrations: dict[str, list[tuple[str, str]]] = {
        "events": [
            ("conversation_key", "TEXT NOT NULL DEFAULT ''"),
            ("first_seen_at", "TEXT"),
            ("ready_at", "TEXT"),
        ],
        "workflow_steps": [
            ("step_id", "TEXT NOT NULL DEFAULT ''"),
            ("resume_at", "TEXT"),
        ],
    }
    for table, cols in migrations.items():
        existing = {str(r["name"]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        for col_name, col_def in cols:
            if col_name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def}")

    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_events_conv_status
        ON events(source, conversation_key, status)
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_events_ready_at
        ON events(status, ready_at)
        """
    )
    conn.execute(
        """
        INSERT OR IGNORE INTO event_external_ids(source, external_id, event_id, created_at)
        SELECT source, external_id, id, fetched_at FROM events
        """
    )

    conn.execute("UPDATE events SET status = 'pending' WHERE status IN ('promoting', 'promoted')")
    conn.execute("UPDATE events SET status = 'in_progress' WHERE status = 'claimed'")

    has_legacy_defs = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'pipeline_definitions'"
    ).fetchone()
    if has_legacy_defs is not None:
        conn.execute(
            """
            INSERT OR IGNORE INTO workflows(
                slug, label, description, cwd, max_turns, steps_json, updated_at
            )
            SELECT slug, label, description, cwd, max_turns, steps_json, updated_at
            FROM pipeline_definitions
            """
        )


@dataclass(frozen=True, slots=True)
class AdoItemState:
    """Cached metadata for an Azure DevOps work item to skip unchanged comment fetches."""

    work_item_id: int
    project: str
    rev: int
    comment_count: int
    description_hash: str
    changed_date: str


@dataclass(frozen=True, slots=True)
class StoredEvent:
    """Persisted intake event row read back from SQLite."""

    id: int
    source: str
    external_id: str
    event_type: str
    title: str
    author: str
    url: str
    occurred_at: str
    fetched_at: str
    payload: dict[str, Any]
    status: str
    claimed_at: str | None
    finished_at: str | None
    error: str | None
    conversation_key: str = ""
    first_seen_at: str | None = None
    ready_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        msgs = self.payload.get("messages")
        message_count = len(msgs) if isinstance(msgs, list) and msgs else 1
        return {
            "id": self.id,
            "source": self.source,
            "external_id": self.external_id,
            "conversation_key": self.conversation_key,
            "event_type": self.event_type,
            "title": self.title,
            "author": self.author,
            "url": self.url,
            "occurred_at": self.occurred_at,
            "fetched_at": self.fetched_at,
            "first_seen_at": self.first_seen_at,
            "ready_at": self.ready_at,
            "message_count": message_count,
            "status": self.status,
            "claimed_at": self.claimed_at,
            "finished_at": self.finished_at,
            "error": self.error,
            "payload": self.payload,
        }


@dataclass(frozen=True, slots=True)
class WorkflowDefinition:
    """Saved workflow definition stored in SQLite."""

    slug: str
    label: str
    description: str
    cwd: str | None
    max_turns: int
    steps: list[dict[str, Any]]
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "slug": self.slug,
            "label": self.label,
            "description": self.description,
            "cwd": self.cwd,
            "max_turns": self.max_turns,
            "steps": self.steps,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True, slots=True)
class WorkflowStep:
    """Persisted step state inside a `WorkflowRun`."""

    id: int
    run_id: int
    step_index: int
    step_id: str
    name: str
    runner: str
    harness: str
    model: str | None
    effort: str | None
    cwd: str | None
    instructions: str
    prompt_template: str
    rendered_prompt: str
    pause_after: bool
    extra: list[str]
    outputs: dict[str, dict[str, Any]]
    decisions: dict[str, dict[str, Any]]
    routes: list[dict[str, Any]]
    max_repair_turns: int
    status: str
    conclave_child_id: str
    turn_number: int
    steering_note: str
    result_file: str
    vars: dict[str, str]
    route_note: str
    output_text: str
    error: str | None
    started_at: str | None
    finished_at: str | None
    settings: dict[str, Any] = field(default_factory=dict)
    resume_at: str | None = None

    @property
    def background(self) -> bool:
        return bool(self.settings.get("background"))

    @property
    def join(self) -> list[str]:
        return list(self.settings.get("join", [])) if self.runner == "wait" else []

    @property
    def needs_review(self) -> bool:
        return self.pause_after or (
            self.runner == "wait" and not self.settings.get("seconds") and not self.join
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "run_id": self.run_id,
            "step_index": self.step_index,
            "step_id": self.step_id,
            "name": self.name,
            "runner": self.runner,
            "settings": self.settings,
            "harness": self.harness,
            "model": self.model,
            "effort": self.effort,
            "cwd": self.cwd,
            "instructions": self.instructions,
            "prompt_template": self.prompt_template,
            "rendered_prompt": self.rendered_prompt,
            "pause_after": self.pause_after,
            "extra": self.extra,
            "outputs": self.outputs,
            "decisions": self.decisions,
            "routes": self.routes,
            "max_repair_turns": self.max_repair_turns,
            "status": self.status,
            "conclave_child_id": self.conclave_child_id,
            "turn_number": self.turn_number,
            "steering_note": self.steering_note,
            "result_file": self.result_file,
            "vars": self.vars,
            "route_note": self.route_note,
            "output_text": self.output_text,
            "resume_at": self.resume_at,
            "error": self.error,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


@dataclass(frozen=True, slots=True)
class WorkflowRun:
    """Multi-step workflow execution for a queued event."""

    id: int
    event_id: int
    workflow_slug: str
    workflow_label: str
    status: str
    current_step: int
    total_turns: int
    max_turns: int
    vars: dict[str, str]
    route_log: list[dict[str, Any]]
    final_output: str
    error: str | None
    created_at: str
    updated_at: str
    finished_at: str | None
    steps: list[WorkflowStep] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "event_id": self.event_id,
            "workflow_slug": self.workflow_slug,
            "workflow_label": self.workflow_label,
            "status": self.status,
            "current_step": self.current_step,
            "total_turns": self.total_turns,
            "max_turns": self.max_turns,
            "vars": self.vars,
            "route_log": self.route_log,
            "final_output": self.final_output,
            "error": self.error,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "finished_at": self.finished_at,
            "steps": [step.to_dict() for step in self.steps],
        }


def escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def row_to_event(row: sqlite3.Row) -> StoredEvent:
    keys = row.keys()
    return StoredEvent(
        id=int(row["id"]),
        source=str(row["source"]),
        external_id=str(row["external_id"]),
        conversation_key=str(row["conversation_key"]) if "conversation_key" in keys else "",
        event_type=str(row["event_type"]),
        title=str(row["title"]),
        author=str(row["author"]),
        url=str(row["url"]),
        occurred_at=str(row["occurred_at"]),
        fetched_at=str(row["fetched_at"]),
        first_seen_at=(
            str(row["first_seen_at"])
            if "first_seen_at" in keys and row["first_seen_at"] is not None
            else None
        ),
        ready_at=(
            str(row["ready_at"]) if "ready_at" in keys and row["ready_at"] is not None else None
        ),
        payload=json.loads(row["payload_json"]),
        status=str(row["status"]),
        claimed_at=str(row["claimed_at"]) if row["claimed_at"] is not None else None,
        finished_at=str(row["finished_at"]) if row["finished_at"] is not None else None,
        error=str(row["error"]) if row["error"] is not None else None,
    )


def row_to_workflow_def(row: sqlite3.Row) -> WorkflowDefinition:
    raw_steps = json.loads(row["steps_json"])
    steps: list[dict[str, Any]] = []
    for item in raw_steps:
        if isinstance(item, dict):
            step = dict(item)
            step["runner"] = normalize_runner(step.get("runner"))
            steps.append(step)
    return WorkflowDefinition(
        slug=str(row["slug"]),
        label=str(row["label"]),
        description=str(row["description"]),
        cwd=str(row["cwd"]) if row["cwd"] is not None else None,
        max_turns=int(row["max_turns"]),
        steps=steps,
        updated_at=str(row["updated_at"]),
    )


def row_to_workflow_step(row: sqlite3.Row) -> WorkflowStep:
    keys = row.keys()
    return WorkflowStep(
        id=int(row["id"]),
        run_id=int(row["run_id"]),
        step_index=int(row["step_index"]),
        step_id=str(row["step_id"])
        if "step_id" in keys and row["step_id"]
        else f"step_{int(row['step_index']) + 1}",
        name=str(row["name"]),
        runner=normalize_runner(row["runner"]),
        harness=str(row["harness"]),
        model=str(row["model"]) if row["model"] is not None else None,
        effort=str(row["effort"]) if row["effort"] is not None else None,
        cwd=str(row["cwd"]) if row["cwd"] is not None else None,
        instructions=str(row["instructions"]),
        prompt_template=str(row["prompt_template"]),
        rendered_prompt=str(row["rendered_prompt"]),
        pause_after=bool(row["pause_after"]),
        extra=[str(x) for x in json.loads(row["extra_json"])],
        outputs=json.loads(row["outputs_json"]),
        settings=json.loads(row["settings_json"]),
        decisions=json.loads(row["decisions_json"]),
        routes=json.loads(row["routes_json"]),
        max_repair_turns=int(row["max_repair_turns"]),
        status=str(row["status"]),
        conclave_child_id=str(row["conclave_child_id"]),
        turn_number=int(row["turn_number"]),
        steering_note=str(row["steering_note"]),
        result_file=str(row["result_file"]),
        vars=json.loads(row["vars_json"]),
        route_note=str(row["route_note"]),
        output_text=str(row["output_text"]),
        resume_at=str(row["resume_at"])
        if "resume_at" in keys and row["resume_at"] is not None
        else None,
        error=str(row["error"]) if row["error"] is not None else None,
        started_at=str(row["started_at"]) if row["started_at"] is not None else None,
        finished_at=str(row["finished_at"]) if row["finished_at"] is not None else None,
    )


def row_to_workflow_run(row: sqlite3.Row, steps: list[WorkflowStep]) -> WorkflowRun:
    return WorkflowRun(
        id=int(row["id"]),
        event_id=int(row["event_id"]),
        workflow_slug=str(row["workflow_slug"]),
        workflow_label=str(row["workflow_label"]),
        status=str(row["status"]),
        current_step=int(row["current_step"]),
        total_turns=int(row["total_turns"]),
        max_turns=int(row["max_turns"]),
        vars=json.loads(row["vars_json"]),
        route_log=json.loads(row["route_log_json"]),
        final_output=str(row["final_output"]),
        error=str(row["error"]) if row["error"] is not None else None,
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        finished_at=str(row["finished_at"]) if row["finished_at"] is not None else None,
        steps=steps,
    )
