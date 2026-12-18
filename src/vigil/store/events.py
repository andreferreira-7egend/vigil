"""SQLite cursor, ADO cache, and intake event queue operations."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from vigil.sources.base import canonical_message
from vigil.store.schema import EVENT_STATUSES, AdoItemState, StoredEvent, escape_like, row_to_event
from vigil.timeutil import format_iso_utc, parse_iso, utc_now, utc_now_iso

if TYPE_CHECKING:
    from vigil.sources.base import PollEvent


def _primary_message_text(payload: dict[str, Any], fallback_title: str) -> str:
    latest_comment = payload.get("latest_comment")
    latest_body = latest_comment.get("body") if isinstance(latest_comment, dict) else ""
    for candidate in (
        payload.get("text"),
        payload.get("comment_text"),
        latest_body,
        payload.get("body"),
        payload.get("description_text"),
        fallback_title,
    ):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return fallback_title


def _extract_messages(
    *,
    external_id: str,
    author: str,
    occurred_at: str,
    title: str,
    payload: dict[str, Any],
) -> list[dict[str, Any]]:
    raw_msgs = payload.get("messages")
    if isinstance(raw_msgs, list) and raw_msgs:
        return [dict(m) for m in raw_msgs if isinstance(m, dict)]
    return [
        canonical_message(
            msg_id=str(
                payload.get("message_ts")
                or payload.get("comment_id")
                or (
                    payload.get("latest_comment", {}).get("id")
                    if isinstance(payload.get("latest_comment"), dict)
                    else ""
                )
                or external_id
            ),
            author=author,
            author_id=str(payload.get("author_id") or ""),
            occurred_at=occurred_at,
            text=_primary_message_text(payload, title),
        )
    ]


def _merge_coalesced_payload(existing: StoredEvent, incoming: PollEvent) -> dict[str, Any]:
    existing_msgs = _extract_messages(
        external_id=existing.external_id,
        author=existing.author,
        occurred_at=existing.occurred_at,
        title=existing.title,
        payload=existing.payload,
    )
    incoming_msgs = _extract_messages(
        external_id=incoming.external_id,
        author=incoming.author,
        occurred_at=incoming.occurred_at,
        title=incoming.title,
        payload=incoming.payload,
    )
    seen_ids: set[str] = set()
    combined: list[dict[str, Any]] = []
    for msg in [*existing_msgs, *incoming_msgs]:
        mid = str(msg.get("id") or "")
        if mid and mid in seen_ids:
            continue
        if mid:
            seen_ids.add(mid)
        combined.append(msg)
    combined.sort(key=lambda m: str(m.get("occurred_at") or ""))

    merged: dict[str, Any] = {**existing.payload, **incoming.payload}
    merged["messages"] = combined
    merged["grouped_count"] = len(combined)

    combined_text = "\n\n".join(str(m.get("text") or "").strip() for m in combined if m.get("text"))
    if "text" in existing.payload or "text" in incoming.payload:
        merged["text"] = combined_text
    if "comment_text" in existing.payload or "comment_text" in incoming.payload:
        merged["comment_text"] = combined_text

    # Keep history deduplicated against the newly grouped messages.
    raw_hist = merged.get("history")
    if isinstance(raw_hist, list):
        merged["history"] = [
            h
            for h in raw_hist
            if isinstance(h, dict) and (not h.get("id") or str(h["id"]) not in seen_ids)
        ]
    return merged


def _newer_iso(a: str, b: str) -> str:
    if not a:
        return b
    if not b:
        return a
    try:
        return b if parse_iso(b) > parse_iso(a) else a
    except ValueError:
        return max(a, b)


class EventsMixin:
    """Cursor checkpointing, ADO diff caching, and event queue queries."""

    _conn: sqlite3.Connection

    def get_cursor(self, source: str) -> tuple[str, dict[str, Any]] | None:
        row = self._conn.execute(
            "SELECT cursor, meta_json FROM cursors WHERE source = ?",
            (source,),
        ).fetchone()
        if row is None:
            return None
        meta = json.loads(row["meta_json"]) if row["meta_json"] else {}
        return str(row["cursor"]), meta

    def set_cursor(self, source: str, cursor: str, meta: dict[str, Any] | None = None) -> None:
        now = utc_now_iso()
        meta_json = json.dumps(meta or {}, ensure_ascii=False, sort_keys=True)
        self._conn.execute(
            """
            INSERT INTO cursors(source, cursor, meta_json, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(source) DO UPDATE SET
                cursor = excluded.cursor,
                meta_json = excluded.meta_json,
                updated_at = excluded.updated_at
            """,
            (source, cursor, meta_json, now),
        )

    def get_ado_item(self, work_item_id: int) -> AdoItemState | None:
        row = self._conn.execute(
            """
            SELECT work_item_id, project, rev, comment_count, description_hash, changed_date
            FROM ado_work_items
            WHERE work_item_id = ?
            """,
            (work_item_id,),
        ).fetchone()
        if row is None:
            return None
        return AdoItemState(
            work_item_id=int(row["work_item_id"]),
            project=str(row["project"]),
            rev=int(row["rev"]),
            comment_count=int(row["comment_count"]),
            description_hash=str(row["description_hash"]),
            changed_date=str(row["changed_date"]),
        )

    def upsert_ado_item(self, state: AdoItemState) -> None:
        now = utc_now_iso()
        self._conn.execute(
            """
            INSERT INTO ado_work_items(
                work_item_id, project, rev, comment_count, description_hash, changed_date,
                updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(work_item_id) DO UPDATE SET
                project = excluded.project,
                rev = excluded.rev,
                comment_count = excluded.comment_count,
                description_hash = excluded.description_hash,
                changed_date = excluded.changed_date,
                updated_at = excluded.updated_at
            """,
            (
                state.work_item_id,
                state.project,
                state.rev,
                state.comment_count,
                state.description_hash,
                state.changed_date,
                now,
            ),
        )

    def has_event(self, source: str, external_id: str) -> bool:
        row = self._conn.execute(
            """
            SELECT 1 FROM event_external_ids WHERE source = ? AND external_id = ?
            UNION ALL
            SELECT 1 FROM events WHERE source = ? AND external_id = ?
            LIMIT 1
            """,
            (source, external_id, source, external_id),
        ).fetchone()
        return row is not None

    def latest_occurred_for_prefix(self, source: str, prefix: str) -> str | None:
        row = self._conn.execute(
            """
            SELECT MAX(occurred_at) AS latest
            FROM events
            WHERE source = ? AND external_id LIKE ? ESCAPE '\\'
            """,
            (source, escape_like(prefix) + "%"),
        ).fetchone()
        if row is None or row["latest"] is None:
            return None
        return str(row["latest"])

    def record_events(
        self,
        items: Iterable[PollEvent],
        *,
        debounce_seconds: int = 0,
        max_wait_seconds: int = 300,
    ) -> tuple[int, int]:
        """Insert or debounce-coalesce events idempotently via `(source, external_id)`."""
        now_dt = utc_now()
        now = format_iso_utc(now_dt)
        debounce = max(0, int(debounce_seconds))
        max_wait = max(0, int(max_wait_seconds))
        inserted = 0
        skipped = 0
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            for item in items:
                seen = self._conn.execute(
                    """
                    SELECT 1 FROM event_external_ids WHERE source = ? AND external_id = ?
                    UNION ALL
                    SELECT 1 FROM events WHERE source = ? AND external_id = ?
                    LIMIT 1
                    """,
                    (item.source, item.external_id, item.source, item.external_id),
                ).fetchone()
                if seen is not None:
                    skipped += 1
                    continue

                coalesced = False
                if debounce > 0 and item.conversation_key:
                    pending_row = self._conn.execute(
                        """
                        SELECT * FROM events
                        WHERE source = ? AND conversation_key = ? AND status = 'pending'
                        ORDER BY id DESC
                        LIMIT 1
                        """,
                        (item.source, item.conversation_key),
                    ).fetchone()
                    if pending_row is not None:
                        existing = row_to_event(pending_row)
                        anchor_iso = existing.first_seen_at or existing.fetched_at
                        try:
                            anchor_dt = parse_iso(anchor_iso)
                            ready_dt = parse_iso(existing.ready_at) if existing.ready_at else None
                        except ValueError:
                            anchor_dt = now_dt
                            ready_dt = None
                        still_settling = ready_dt is not None and ready_dt > now_dt
                        within_cap = (
                            max_wait <= 0 or (now_dt - anchor_dt).total_seconds() < max_wait
                        )
                        if still_settling and within_cap:
                            merged_payload = _merge_coalesced_payload(existing, item)
                            next_ready_dt = now_dt + timedelta(seconds=debounce)
                            if max_wait > 0:
                                cap_dt = anchor_dt + timedelta(seconds=max_wait)
                                if next_ready_dt > cap_dt:
                                    next_ready_dt = cap_dt
                            next_ready_iso = format_iso_utc(next_ready_dt)
                            next_occurred = _newer_iso(existing.occurred_at, item.occurred_at)
                            self._conn.execute(
                                """
                                UPDATE events
                                SET occurred_at = ?,
                                    payload_json = ?,
                                    ready_at = ?,
                                    url = COALESCE(NULLIF(?, ''), url)
                                WHERE id = ?
                                """,
                                (
                                    next_occurred,
                                    json.dumps(merged_payload, ensure_ascii=False, sort_keys=True),
                                    next_ready_iso,
                                    item.url,
                                    existing.id,
                                ),
                            )
                            self._conn.execute(
                                """
                                INSERT OR IGNORE INTO event_external_ids(
                                    source, external_id, event_id, created_at
                                )
                                VALUES (?, ?, ?, ?)
                                """,
                                (item.source, item.external_id, existing.id, now),
                            )
                            inserted += 1
                            coalesced = True

                if coalesced:
                    continue

                ready_at_iso = (
                    format_iso_utc(now_dt + timedelta(seconds=debounce)) if debounce > 0 else None
                )
                payload_to_store = dict(item.payload)
                if "messages" not in payload_to_store:
                    payload_to_store["messages"] = _extract_messages(
                        external_id=item.external_id,
                        author=item.author,
                        occurred_at=item.occurred_at,
                        title=item.title,
                        payload=payload_to_store,
                    )
                payload_json = json.dumps(payload_to_store, ensure_ascii=False, sort_keys=True)
                cur = self._conn.execute(
                    """
                    INSERT OR IGNORE INTO events(
                        source, external_id, conversation_key, event_type, title, author, url,
                        occurred_at, fetched_at, first_seen_at, ready_at, payload_json
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item.source,
                        item.external_id,
                        item.conversation_key,
                        item.event_type,
                        item.title,
                        item.author,
                        item.url,
                        item.occurred_at,
                        now,
                        now,
                        ready_at_iso,
                        payload_json,
                    ),
                )
                if cur.rowcount > 0:
                    event_id = int(cur.lastrowid or 0)
                    self._conn.execute(
                        """
                        INSERT OR IGNORE INTO event_external_ids(
                            source, external_id, event_id, created_at
                        )
                        VALUES (?, ?, ?, ?)
                        """,
                        (item.source, item.external_id, event_id, now),
                    )
                    inserted += 1
                else:
                    skipped += 1
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        return inserted, skipped

    def list_events(
        self,
        *,
        status: str | None = None,
        source: str | None = None,
        limit: int = 50,
    ) -> list[StoredEvent]:
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if source is not None:
            clauses.append("source = ?")
            params.append(source)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        rows = self._conn.execute(
            f"""
            SELECT * FROM events
            {where}
            ORDER BY COALESCE(julianday(occurred_at), 0.0) DESC, occurred_at DESC, id DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
        return [row_to_event(row) for row in rows]

    def _transition_oldest(
        self,
        from_status: str,
        to_status: str,
        *,
        limit: int = 10,
        sources: tuple[str, ...] = (),
        respect_ready_at: bool = False,
    ) -> list[StoredEvent]:
        now = utc_now_iso()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            source_filter = ""
            params: list[Any] = [from_status]
            if sources:
                source_filter = f"AND source IN ({','.join('?' for _ in sources)})"
                params.extend(sources)
            ready_filter = ""
            if respect_ready_at:
                ready_filter = "AND (ready_at IS NULL OR julianday(ready_at) <= julianday(?))"
                params.append(now)
            params.append(limit)
            rows = self._conn.execute(
                f"""
                SELECT id FROM events
                WHERE status = ? {source_filter} {ready_filter}
                ORDER BY occurred_at ASC, id ASC
                LIMIT ?
                """,
                params,
            ).fetchall()
            ids = [int(row["id"]) for row in rows]
            if not ids:
                self._conn.execute("COMMIT")
                return []
            placeholders = ",".join("?" for _ in ids)
            self._conn.execute(
                f"""
                UPDATE events
                SET status = ?, claimed_at = ?, ready_at = NULL, error = NULL
                WHERE id IN ({placeholders})
                """,
                [to_status, now, *ids],
            )
            claimed = self._conn.execute(
                f"SELECT * FROM events WHERE id IN ({placeholders}) "
                "ORDER BY occurred_at ASC, id ASC",
                ids,
            ).fetchall()
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        return [row_to_event(row) for row in claimed]

    def claim_events(
        self,
        *,
        limit: int = 10,
        source: str | None = None,
        status: str = "pending",
    ) -> list[StoredEvent]:
        """Atomically mark up to `limit` oldest events in `status` as `in_progress`."""
        return self._transition_oldest(
            status, "in_progress", limit=limit, sources=(source,) if source else ()
        )

    def claim_for_workflows(self, sources: tuple[str, ...], max_parallel: int) -> list[StoredEvent]:
        """Claim ready pending events up to available parallel run slots."""
        if not sources:
            return []
        running = int(
            self._conn.execute(
                "SELECT COUNT(*) FROM workflow_runs WHERE status = 'running'"
            ).fetchone()[0]
        )
        slots = max_parallel - running
        if slots < 1:
            return []
        return self._transition_oldest(
            "pending",
            "in_progress",
            limit=slots,
            sources=sources,
            respect_ready_at=True,
        )

    def next_ready_at(self, sources: tuple[str, ...] = ()) -> str | None:
        """Return the earliest `ready_at` timestamp among pending settling events."""
        params: list[Any] = []
        source_filter = ""
        if sources:
            source_filter = f"AND source IN ({','.join('?' for _ in sources)})"
            params.extend(sources)
        row = self._conn.execute(
            f"""
            SELECT MIN(ready_at) AS earliest
            FROM events
            WHERE status = 'pending' AND ready_at IS NOT NULL {source_filter}
            """,
            params,
        ).fetchone()
        if row is None or row["earliest"] is None:
            return None
        return str(row["earliest"])

    def release_events_now(self, event_ids: Iterable[int]) -> int:
        """Clear `ready_at` on selected pending events so they can dispatch immediately."""
        ids = [int(i) for i in event_ids]
        if not ids:
            return 0
        placeholders = ",".join("?" for _ in ids)
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            cur = self._conn.execute(
                f"""
                UPDATE events
                SET ready_at = NULL
                WHERE id IN ({placeholders}) AND status = 'pending' AND ready_at IS NOT NULL
                """,
                ids,
            )
            self._conn.execute("COMMIT")
            return cur.rowcount
        except Exception:
            self._conn.execute("ROLLBACK")
            raise

    def update_event_payload(self, event_id: int, payload: dict[str, Any]) -> bool:
        """Persist updated upstream payload/history onto an existing event."""
        payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        cur = self._conn.execute(
            "UPDATE events SET payload_json = ? WHERE id = ?",
            (payload_json, event_id),
        )
        return cur.rowcount > 0

    def set_events_status_batch(
        self,
        event_ids: Iterable[int],
        status: str,
        *,
        error: str | None = None,
    ) -> list[int]:
        """Atomically update status across multiple events; returns updated IDs."""
        if status not in EVENT_STATUSES:
            raise ValueError(f"Unknown event status {status!r}")
        ids = list(dict.fromkeys(int(i) for i in event_ids))
        if not ids:
            return []
        now = utc_now_iso()
        finished_at = now if status in ("done", "ignored", "failed") else None
        claimed_at = now if status == "in_progress" else None
        placeholders = ",".join("?" for _ in ids)
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            existing = [
                int(r["id"])
                for r in self._conn.execute(
                    f"SELECT id FROM events WHERE id IN ({placeholders})",
                    ids,
                ).fetchall()
            ]
            if not existing:
                self._conn.execute("COMMIT")
                return []
            ex_placeholders = ",".join("?" for _ in existing)
            self._conn.execute(
                f"""
                UPDATE events
                SET status = ?,
                    claimed_at = CASE WHEN ? = 'pending' THEN NULL ELSE COALESCE(?, claimed_at) END,
                    finished_at = ?,
                    ready_at = CASE WHEN ? = 'pending' THEN NULL ELSE ready_at END,
                    error = ?
                WHERE id IN ({ex_placeholders})
                """,
                [status, status, claimed_at, finished_at, status, error, *existing],
            )
            self._conn.execute("COMMIT")
            return existing
        except Exception:
            self._conn.execute("ROLLBACK")
            raise

    def list_conversation_history(
        self,
        source: str,
        conversation_key: str,
        *,
        before_event_id: int,
        limit: int = 8,
    ) -> list[dict[str, Any]]:
        """Return prior Vigil events and latest workflow runs for the same conversation."""
        if not conversation_key:
            return []
        rows = self._conn.execute(
            """
            SELECT e.id, e.title, e.author, e.occurred_at, e.status, e.url, e.payload_json,
                   r.id AS run_id, r.workflow_slug, r.workflow_label, r.status AS run_status,
                   r.vars_json AS run_vars_json, r.final_output AS run_final_output,
                   r.created_at AS run_created_at, r.finished_at AS run_finished_at
            FROM events e
            LEFT JOIN workflow_runs r ON r.id = (
                SELECT id FROM workflow_runs
                WHERE event_id = e.id
                ORDER BY id DESC
                LIMIT 1
            )
            WHERE e.source = ? AND e.conversation_key = ? AND e.id < ?
            ORDER BY COALESCE(julianday(e.occurred_at), 0.0) DESC, e.id DESC
            LIMIT ?
            """,
            (source, conversation_key, before_event_id, limit),
        ).fetchall()
        history: list[dict[str, Any]] = []
        for row in reversed(rows):
            payload = json.loads(row["payload_json"])
            text = _primary_message_text(payload, str(row["title"]))
            entry: dict[str, Any] = {
                "id": int(row["id"]),
                "title": str(row["title"]),
                "author": str(row["author"]),
                "occurred_at": str(row["occurred_at"]),
                "status": str(row["status"]),
                "url": str(row["url"]),
                "text": text,
                "latest_run": None,
            }
            if row["run_id"] is not None:
                entry["latest_run"] = {
                    "id": int(row["run_id"]),
                    "workflow_slug": str(row["workflow_slug"]),
                    "workflow_label": str(row["workflow_label"]),
                    "status": str(row["run_status"]),
                    "vars": json.loads(row["run_vars_json"] or "{}"),
                    "final_output": str(row["run_final_output"] or ""),
                    "created_at": str(row["run_created_at"] or ""),
                    "finished_at": str(row["run_finished_at"]) if row["run_finished_at"] else None,
                }
            history.append(entry)
        return history

    def revert_claim(self, event_id: int, error: str) -> bool:
        """Return an `in_progress` event back to `pending` if dispatch fails."""
        cur = self._conn.execute(
            """
            UPDATE events
            SET status = 'pending', claimed_at = NULL, error = ?
            WHERE id = ? AND status = 'in_progress'
            """,
            (error, event_id),
        )
        return cur.rowcount > 0

    def recover_interrupted_events(self) -> int:
        """Reset `in_progress` events that have no active workflow run back to `pending`."""
        cur = self._conn.execute(
            """
            UPDATE events
            SET status = 'pending', claimed_at = NULL
            WHERE status = 'in_progress'
              AND id NOT IN (
                  SELECT event_id FROM workflow_runs
                  WHERE status IN ('running', 'waiting_review')
              )
            """
        )
        return cur.rowcount

    def ack_event(self, event_id: int) -> bool:
        now = utc_now_iso()
        cur = self._conn.execute(
            """
            UPDATE events
            SET status = 'done', finished_at = ?, error = NULL
            WHERE id = ?
            """,
            (now, event_id),
        )
        return cur.rowcount > 0

    def fail_event(self, event_id: int, error: str, *, requeue: bool = False) -> bool:
        now = utc_now_iso()
        if requeue:
            cur = self._conn.execute(
                """
                UPDATE events
                SET status = 'pending', claimed_at = NULL, finished_at = NULL, error = ?
                WHERE id = ?
                """,
                (error, event_id),
            )
        else:
            cur = self._conn.execute(
                """
                UPDATE events
                SET status = 'failed', finished_at = ?, error = ?
                WHERE id = ?
                """,
                (now, error, event_id),
            )
        return cur.rowcount > 0

    def counts_by_status(self) -> dict[str, dict[str, int]]:
        rows = self._conn.execute(
            "SELECT source, status, COUNT(*) AS cnt FROM events GROUP BY source, status"
        ).fetchall()
        summary: dict[str, dict[str, int]] = {}
        for row in rows:
            src = str(row["source"])
            st = str(row["status"])
            summary.setdefault(src, {})[st] = int(row["cnt"])
        return summary

    def status_totals(self) -> dict[str, int]:
        rows = self._conn.execute(
            "SELECT status, COUNT(*) AS cnt FROM events GROUP BY status"
        ).fetchall()
        return {str(row["status"]): int(row["cnt"]) for row in rows}

    def get_event(self, event_id: int) -> StoredEvent | None:
        row = self._conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
        return row_to_event(row) if row is not None else None

    def set_event_status(self, event_id: int, status: str, *, error: str | None = None) -> bool:
        now = utc_now_iso()
        finished_at = now if status in ("done", "ignored", "failed") else None
        claimed_at = now if status == "in_progress" else None
        cur = self._conn.execute(
            """
            UPDATE events
            SET status = ?,
                claimed_at = CASE WHEN ? = 'pending' THEN NULL ELSE COALESCE(?, claimed_at) END,
                finished_at = ?,
                ready_at = CASE WHEN ? = 'pending' THEN NULL ELSE ready_at END,
                error = ?
            WHERE id = ?
            """,
            (status, status, claimed_at, finished_at, status, error, event_id),
        )
        return cur.rowcount > 0

    def list_events_for_dashboard(
        self,
        *,
        statuses: tuple[str, ...] | None = None,
        source: str | None = None,
        query: str = "",
        limit: int = 100,
        offset: int = 0,
        compact: bool = False,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if statuses:
            placeholders = ", ".join("?" for _ in statuses)
            clauses.append(f"e.status IN ({placeholders})")
            params.extend(statuses)
        if source:
            clauses.append("e.source = ?")
            params.append(source)
        cleaned_q = query.strip()
        if cleaned_q:
            like = f"%{escape_like(cleaned_q)}%"
            clauses.append(
                "(e.title LIKE ? ESCAPE '\\' OR e.author LIKE ? ESCAPE '\\' "
                "OR e.payload_json LIKE ? ESCAPE '\\')"
            )
            params.extend([like, like, like])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.extend([limit, offset])
        if compact:
            rows = self._conn.execute(
                f"""
                SELECT e.id, e.title, e.author, e.source, e.occurred_at, e.status,
                       e.ready_at, e.conversation_key, e.payload_json
                FROM events e
                {where}
                ORDER BY COALESCE(julianday(e.occurred_at), 0.0) DESC, e.occurred_at DESC, e.id DESC
                LIMIT ? OFFSET ?
                """,
                params,
            ).fetchall()
            compact_items: list[dict[str, Any]] = []
            for row in rows:
                try:
                    payload = json.loads(row["payload_json"])
                    msgs = payload.get("messages") if isinstance(payload, dict) else None
                    msg_count = len(msgs) if isinstance(msgs, list) and msgs else 1
                except json.JSONDecodeError:
                    msg_count = 1
                compact_items.append(
                    {
                        "id": int(row["id"]),
                        "title": str(row["title"]),
                        "author": str(row["author"]),
                        "source": str(row["source"]),
                        "occurred_at": str(row["occurred_at"]),
                        "status": str(row["status"]),
                        "ready_at": str(row["ready_at"]) if row["ready_at"] is not None else None,
                        "conversation_key": str(row["conversation_key"] or ""),
                        "message_count": msg_count,
                    }
                )
            return compact_items
        rows = self._conn.execute(
            f"""
            SELECT e.*,
                   r.id AS run_id,
                   r.workflow_slug AS run_slug,
                   r.workflow_label AS run_label,
                   r.status AS run_status,
                   r.current_step AS run_current_step,
                   r.updated_at AS run_updated_at
            FROM events e
            LEFT JOIN workflow_runs r ON r.id = (
                SELECT id FROM workflow_runs
                WHERE event_id = e.id
                ORDER BY id DESC
                LIMIT 1
            )
            {where}
            ORDER BY COALESCE(julianday(e.occurred_at), 0.0) DESC, e.occurred_at DESC, e.id DESC
            LIMIT ? OFFSET ?
            """,
            params,
        ).fetchall()
        items: list[dict[str, Any]] = []
        for row in rows:
            ev = row_to_event(row).to_dict()
            ev["latest_run"] = (
                {
                    "id": int(row["run_id"]),
                    "workflow_slug": str(row["run_slug"]),
                    "workflow_label": str(row["run_label"]),
                    "status": str(row["run_status"]),
                    "current_step": int(row["run_current_step"]),
                    "updated_at": str(row["run_updated_at"]),
                }
                if row["run_id"] is not None
                else None
            )
            items.append(ev)
        return items

    def sample_payload_keys(self, source: str, *, limit: int = 20) -> list[str]:
        """Inspect recent stored events for `source` and return discovered payload keys."""
        rows = self._conn.execute(
            "SELECT payload_json FROM events WHERE source = ? ORDER BY id DESC LIMIT ?",
            (source, limit),
        ).fetchall()
        keys: set[str] = set()
        for row in rows:
            try:
                payload = json.loads(row["payload_json"])
            except json.JSONDecodeError:
                continue
            if not isinstance(payload, dict):
                continue
            for k, v in payload.items():
                keys.add(str(k))
                if isinstance(v, dict):
                    for sub_k in v:
                        keys.add(f"{k}.{sub_k}")
        return sorted(keys)
