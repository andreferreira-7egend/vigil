"""SQLite WAL state store for cursors, intake events, workflows, and runs."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from vigil.store.events import EventsMixin
from vigil.store.schema import (
    EVENT_STATUSES,
    SCHEMA_SQL,
    USER_EVENT_STATUSES,
    AdoItemState,
    StoredEvent,
    WorkflowDefinition,
    WorkflowRun,
    WorkflowStep,
    migrate_schema,
)
from vigil.store.workflows import WorkflowsMixin


class Store(EventsMixin, WorkflowsMixin):
    """SQLite persistence layer combining event intake and workflow state."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(db_path, timeout=15.0, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA busy_timeout=15000")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(SCHEMA_SQL)
        migrate_schema(self._conn)

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


__all__ = [
    "EVENT_STATUSES",
    "USER_EVENT_STATUSES",
    "AdoItemState",
    "Store",
    "StoredEvent",
    "WorkflowDefinition",
    "WorkflowRun",
    "WorkflowStep",
]
