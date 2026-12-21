"""SQLite workflow definitions, run/step lifecycle, durable wait timers, and rate-limit ledger."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from vigil.store.schema import (
    WorkflowDefinition,
    WorkflowRun,
    row_to_workflow_def,
    row_to_workflow_run,
    row_to_workflow_step,
)
from vigil.timeutil import utc_now_iso
from vigil.workflow_spec import make_step_id, normalize_runner


class WorkflowsMixin:
    """Workflow definitions, run/step execution state, and decision model throttling."""

    _conn: sqlite3.Connection

    def count_active_runs(self, *, include_reviews: bool = True) -> int:
        sql = "SELECT COUNT(*) FROM workflow_runs WHERE status = 'running'"
        if include_reviews:
            sql += " OR status = 'waiting_review'"
        return int(self._conn.execute(sql).fetchone()[0])

    def reserve_decision(self, profile: str, now: float, rpm: int, daily: int) -> float:
        """Reserve a request slot for `profile`, returning delay seconds (`0.0` when ready)."""
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._conn.execute(
                "DELETE FROM decision_requests WHERE started_at <= ?", (now - 86400,)
            )
            row = self._conn.execute(
                "SELECT COUNT(*) AS used, MAX(started_at) AS latest "
                "FROM decision_requests WHERE profile = ?",
                (profile,),
            ).fetchone()
            if daily and row["used"] >= daily:
                raise RuntimeError(f"Daily request limit reached for {profile} (rolling 24 hours)")
            if rpm and row["latest"] is not None:
                delay = row["latest"] + 60.0 / rpm - now
                if delay > 0:
                    return float(delay)
            self._conn.execute("INSERT INTO decision_requests VALUES (?, ?)", (profile, now))
            return 0.0
        finally:
            self._conn.execute("COMMIT")

    def list_workflows(self) -> list[WorkflowDefinition]:
        rows = self._conn.execute("SELECT * FROM workflows ORDER BY slug ASC").fetchall()
        return [row_to_workflow_def(row) for row in rows]

    def get_workflow(self, slug: str) -> WorkflowDefinition | None:
        row = self._conn.execute("SELECT * FROM workflows WHERE slug = ?", (slug,)).fetchone()
        return row_to_workflow_def(row) if row is not None else None

    def upsert_workflow(
        self,
        slug: str,
        label: str,
        description: str,
        cwd: str | None,
        steps: list[dict[str, Any]],
        *,
        max_turns: int = 12,
    ) -> WorkflowDefinition:
        now = utc_now_iso()
        steps_json = json.dumps(steps, ensure_ascii=False)
        self._conn.execute(
            """
            INSERT INTO workflows(
                slug, label, description, cwd, max_turns, steps_json, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(slug) DO UPDATE SET
                label = excluded.label,
                description = excluded.description,
                cwd = excluded.cwd,
                max_turns = excluded.max_turns,
                steps_json = excluded.steps_json,
                updated_at = excluded.updated_at
            """,
            (slug, label, description, cwd, max(1, max_turns), steps_json, now),
        )
        row = self._conn.execute("SELECT * FROM workflows WHERE slug = ?", (slug,)).fetchone()
        assert row is not None
        return row_to_workflow_def(row)

    def delete_workflow(self, slug: str) -> bool:
        cur = self._conn.execute("DELETE FROM workflows WHERE slug = ?", (slug,))
        return cur.rowcount > 0

    def create_run(
        self,
        event_id: int,
        workflow_slug: str,
        workflow_label: str,
        steps: list[dict[str, Any]],
        *,
        max_turns: int = 12,
        initial_vars: dict[str, str] | None = None,
        claim_event: bool = True,
    ) -> WorkflowRun:
        if not steps:
            raise ValueError("Workflow must contain at least one step")
        now = utc_now_iso()
        init_vars_json = json.dumps(dict(initial_vars or {}), ensure_ascii=False)
        used_ids: set[str] = set()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            cur = self._conn.execute(
                """
                INSERT INTO workflow_runs(
                    event_id, workflow_slug, workflow_label, status,
                    current_step, total_turns, max_turns, vars_json,
                    initial_vars_json, route_log_json,
                    final_output, created_at, updated_at
                )
                VALUES (?, ?, ?, 'running', 0, 0, ?, ?, ?, '[]', '', ?, ?)
                """,
                (
                    event_id,
                    workflow_slug,
                    workflow_label,
                    max(1, max_turns),
                    init_vars_json,
                    init_vars_json,
                    now,
                    now,
                ),
            )
            assert cur.lastrowid is not None
            run_id = int(cur.lastrowid)
            for idx, step in enumerate(steps):
                name = str(step.get("name") or f"Step {idx + 1}")
                sid = make_step_id(step.get("id") or step.get("step_id"), name, idx, used_ids)
                self._conn.execute(
                    """
                    INSERT INTO workflow_steps(
                        run_id, step_index, step_id, name, runner, harness, model, effort, cwd,
                        instructions, prompt_template, pause_after, extra_json,
                        outputs_json, decisions_json, settings_json, routes_json,
                        max_repair_turns, status
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')
                    """,
                    (
                        run_id,
                        idx,
                        sid,
                        name,
                        normalize_runner(step.get("runner")),
                        str(step.get("harness") or "claude"),
                        str(step["model"]).strip() or None if step.get("model") else None,
                        str(step["effort"]).strip() or None if step.get("effort") else None,
                        str(step["cwd"]).strip() or None if step.get("cwd") else None,
                        str(step.get("instructions") or ""),
                        str(step.get("prompt") or step.get("prompt_template") or ""),
                        1 if step.get("pause_after") else 0,
                        json.dumps(list(step.get("extra") or []), ensure_ascii=False),
                        json.dumps(dict(step.get("outputs") or {}), ensure_ascii=False),
                        json.dumps(dict(step.get("decisions") or {}), ensure_ascii=False),
                        json.dumps(dict(step.get("settings") or {}), ensure_ascii=False),
                        json.dumps(list(step.get("routes") or []), ensure_ascii=False),
                        max(0, int(step.get("max_repair_turns", 3))),
                    ),
                )
            if claim_event:
                self._conn.execute(
                    "UPDATE events SET status = 'in_progress', claimed_at = ?, "
                    "finished_at = NULL, error = NULL WHERE id = ?",
                    (now, event_id),
                )
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        run = self.get_run(run_id)
        assert run is not None
        return run

    def get_run(self, run_id: int) -> WorkflowRun | None:
        row = self._conn.execute("SELECT * FROM workflow_runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            return None
        step_rows = self._conn.execute(
            "SELECT * FROM workflow_steps WHERE run_id = ? ORDER BY step_index ASC",
            (run_id,),
        ).fetchall()
        return row_to_workflow_run(row, [row_to_workflow_step(sr) for sr in step_rows])

    def list_runs(
        self,
        *,
        event_id: int | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[WorkflowRun]:
        clauses: list[str] = []
        params: list[Any] = []
        if event_id is not None:
            clauses.append("event_id = ?")
            params.append(event_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        rows = self._conn.execute(
            f"SELECT * FROM workflow_runs {where} ORDER BY id DESC LIMIT ?",
            params,
        ).fetchall()
        runs: list[WorkflowRun] = []
        for row in rows:
            run_id = int(row["id"])
            step_rows = self._conn.execute(
                "SELECT * FROM workflow_steps WHERE run_id = ? ORDER BY step_index ASC",
                (run_id,),
            ).fetchall()
            runs.append(row_to_workflow_run(row, [row_to_workflow_step(sr) for sr in step_rows]))
        return runs

    def list_runs_with_events(
        self,
        *,
        statuses: tuple[str, ...] | None = None,
        limit: int = 50,
        offset: int = 0,
        compact: bool = False,
    ) -> list[dict[str, Any]]:
        """List workflow runs paired with summary fields from their source event."""
        clauses: list[str] = []
        params: list[Any] = []
        if statuses:
            placeholders = ", ".join("?" for _ in statuses)
            clauses.append(f"r.status IN ({placeholders})")
            params.extend(statuses)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.extend([limit, offset])
        columns = "r.id, r.event_id, r.workflow_label, r.status, r.created_at" if compact else "r.*"
        rows = self._conn.execute(
            f"""
            SELECT {columns}, e.title AS event_title, e.source AS event_source,
                   e.author AS event_author, e.url AS event_url, e.status AS event_status
            FROM workflow_runs r
            JOIN events e ON e.id = r.event_id
            {where}
            ORDER BY
                CASE r.status
                    WHEN 'running' THEN 0
                    WHEN 'waiting_review' THEN 1
                    WHEN 'failed' THEN 2
                    ELSE 3
                END,
                r.id DESC
            LIMIT ? OFFSET ?
            """,
            params,
        ).fetchall()
        if compact:
            return [dict(row) for row in rows]
        items: list[dict[str, Any]] = []
        for row in rows:
            run_id = int(row["id"])
            step_rows = self._conn.execute(
                "SELECT * FROM workflow_steps WHERE run_id = ? ORDER BY step_index ASC",
                (run_id,),
            ).fetchall()
            run_dict = row_to_workflow_run(
                row, [row_to_workflow_step(sr) for sr in step_rows]
            ).to_dict()
            run_dict["event_title"] = str(row["event_title"])
            run_dict["event_source"] = str(row["event_source"])
            run_dict["event_author"] = str(row["event_author"])
            run_dict["event_url"] = str(row["event_url"])
            run_dict["event_status"] = str(row["event_status"])
            items.append(run_dict)
        return items

    def mark_step_running(
        self,
        run_id: int,
        step_index: int,
        *,
        rendered_prompt: str,
        steering_note: str | None = None,
        result_file: str | None = None,
    ) -> int:
        now = utc_now_iso()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            if steering_note is not None:
                self._conn.execute(
                    "UPDATE workflow_steps SET steering_note = ? "
                    "WHERE run_id = ? AND step_index = ?",
                    (steering_note, run_id, step_index),
                )
            if result_file is not None:
                self._conn.execute(
                    "UPDATE workflow_steps SET result_file = ? WHERE run_id = ? AND step_index = ?",
                    (result_file, run_id, step_index),
                )
            self._conn.execute(
                """
                UPDATE workflow_steps
                SET status = 'running',
                    rendered_prompt = ?,
                    turn_number = turn_number + 1,
                    route_note = '',
                    resume_at = NULL,
                    error = NULL,
                    started_at = ?,
                    finished_at = NULL
                WHERE run_id = ? AND step_index = ?
                """,
                (rendered_prompt, now, run_id, step_index),
            )
            self._conn.execute(
                """
                UPDATE workflow_runs
                SET status = 'running',
                    current_step = ?,
                    total_turns = total_turns + 1,
                    error = NULL,
                    finished_at = NULL,
                    updated_at = ?
                WHERE id = ?
                """,
                (step_index, now, run_id),
            )
            row = self._conn.execute(
                "SELECT turn_number FROM workflow_steps WHERE run_id = ? AND step_index = ?",
                (run_id, step_index),
            ).fetchone()
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        return int(row["turn_number"]) if row is not None else 1

    def set_step_resume_at(self, run_id: int, step_index: int, resume_at: str | None) -> None:
        now = utc_now_iso()
        self._conn.execute(
            "UPDATE workflow_steps SET resume_at = ? WHERE run_id = ? AND step_index = ?",
            (resume_at, run_id, step_index),
        )
        self._conn.execute(
            "UPDATE workflow_runs SET updated_at = ? WHERE id = ?",
            (now, run_id),
        )

    def increment_repair_turn(self, run_id: int, step_index: int, *, note: str) -> int:
        now = utc_now_iso()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._conn.execute(
                """
                UPDATE workflow_steps
                SET turn_number = turn_number + 1, route_note = ?
                WHERE run_id = ? AND step_index = ?
                """,
                (note, run_id, step_index),
            )
            self._conn.execute(
                "UPDATE workflow_runs SET total_turns = total_turns + 1, updated_at = ? "
                "WHERE id = ?",
                (now, run_id),
            )
            row = self._conn.execute(
                "SELECT turn_number FROM workflow_steps WHERE run_id = ? AND step_index = ?",
                (run_id, step_index),
            ).fetchone()
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        return int(row["turn_number"]) if row is not None else 1

    def record_step_vars_and_route(
        self,
        run_id: int,
        step_index: int,
        *,
        step_vars: dict[str, str],
        run_vars: dict[str, str],
        route_note: str = "",
        route_entry: dict[str, Any] | None = None,
    ) -> None:
        now = utc_now_iso()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._conn.execute(
                "UPDATE workflow_steps SET vars_json = ?, route_note = ? "
                "WHERE run_id = ? AND step_index = ?",
                (json.dumps(step_vars, ensure_ascii=False), route_note, run_id, step_index),
            )
            if route_entry is not None:
                row = self._conn.execute(
                    "SELECT route_log_json FROM workflow_runs WHERE id = ?",
                    (run_id,),
                ).fetchone()
                log = json.loads(row["route_log_json"]) if row is not None else []
                log.append(route_entry)
                self._conn.execute(
                    "UPDATE workflow_runs SET vars_json = ?, route_log_json = ?, "
                    "updated_at = ? WHERE id = ?",
                    (
                        json.dumps(run_vars, ensure_ascii=False),
                        json.dumps(log, ensure_ascii=False),
                        now,
                        run_id,
                    ),
                )
            else:
                self._conn.execute(
                    "UPDATE workflow_runs SET vars_json = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(run_vars, ensure_ascii=False), now, run_id),
                )
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise

    def cancel_running_steps(self, run_id: int) -> None:
        self._conn.execute(
            "UPDATE workflow_steps SET status = 'cancelled', finished_at = ?, resume_at = NULL "
            "WHERE run_id = ? AND status = 'running'",
            (utc_now_iso(), run_id),
        )

    def finish_background_step(
        self,
        run_id: int,
        step_index: int,
        output: str,
        values: dict[str, str],
        error: str | None,
    ) -> None:
        self._conn.execute(
            """
            UPDATE workflow_steps
            SET status = ?, output_text = ?, vars_json = ?, error = ?, finished_at = ?
            WHERE run_id = ? AND step_index = ? AND status = 'running'
            """,
            (
                "failed" if error else "done",
                output,
                json.dumps(values),
                error,
                utc_now_iso(),
                run_id,
                step_index,
            ),
        )

    def set_step_child(self, run_id: int, step_index: int, child_id: str) -> None:
        self._conn.execute(
            "UPDATE workflow_steps SET conclave_child_id = ? WHERE run_id = ? AND step_index = ?",
            (child_id, run_id, step_index),
        )

    def set_step_pause_after(self, run_id: int, step_index: int, pause_after: bool) -> bool:
        now = utc_now_iso()
        cur = self._conn.execute(
            "UPDATE workflow_steps SET pause_after = ? WHERE run_id = ? AND step_index = ?",
            (1 if pause_after else 0, run_id, step_index),
        )
        self._conn.execute("UPDATE workflow_runs SET updated_at = ? WHERE id = ?", (now, run_id))
        return cur.rowcount > 0

    def finish_step(
        self,
        run_id: int,
        step_index: int,
        *,
        step_status: str,
        run_status: str,
        next_step: int,
        output_text: str = "",
        final_output: str = "",
        error: str | None = None,
        run_error: str | None = None,
        finished: bool = False,
        route_note: str | None = None,
    ) -> None:
        now = utc_now_iso()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            if route_note is not None:
                self._conn.execute(
                    """
                    UPDATE workflow_steps
                    SET status = ?, output_text = ?, error = ?, route_note = ?,
                        resume_at = NULL, finished_at = ?
                    WHERE run_id = ? AND step_index = ?
                    """,
                    (step_status, output_text, error, route_note, now, run_id, step_index),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE workflow_steps
                    SET status = ?, output_text = ?, error = ?,
                        resume_at = NULL, finished_at = ?
                    WHERE run_id = ? AND step_index = ?
                    """,
                    (step_status, output_text, error, now, run_id, step_index),
                )
            self._conn.execute(
                """
                UPDATE workflow_runs
                SET status = ?, current_step = ?, final_output = ?, error = ?,
                    updated_at = ?, finished_at = ?
                WHERE id = ?
                """,
                (
                    run_status,
                    next_step,
                    final_output,
                    run_error or error,
                    now,
                    now if finished else None,
                    run_id,
                ),
            )
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise

    def _initial_vars(self, run_id: int) -> dict[str, str]:
        row = self._conn.execute(
            "SELECT initial_vars_json FROM workflow_runs WHERE id = ?", (run_id,)
        ).fetchone()
        return dict(json.loads(row[0])) if row else {}

    def rewind_run_to_step(
        self,
        run_id: int,
        step_index: int,
        *,
        feedback: str = "",
        clear_child: bool = False,
        step_overrides: dict[str, Any] | None = None,
    ) -> WorkflowRun:
        now = utc_now_iso()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            if clear_child:
                self._conn.execute(
                    """
                    UPDATE workflow_steps
                    SET conclave_child_id = '', turn_number = 0
                    WHERE run_id = ? AND step_index = ?
                    """,
                    (run_id, step_index),
                )
            if step_overrides:
                fields: list[str] = []
                params: list[Any] = []
                if "harness" in step_overrides and step_overrides["harness"]:
                    fields.append("harness = ?")
                    params.append(str(step_overrides["harness"]))
                if "runner" in step_overrides and step_overrides["runner"]:
                    fields.append("runner = ?")
                    params.append(normalize_runner(step_overrides["runner"]))
                if "model" in step_overrides:
                    m = step_overrides["model"]
                    fields.append("model = ?")
                    params.append(str(m).strip() or None if m else None)
                if "effort" in step_overrides:
                    ef = step_overrides["effort"]
                    fields.append("effort = ?")
                    params.append(str(ef).strip() or None if ef else None)
                if "cwd" in step_overrides:
                    cw = step_overrides["cwd"]
                    fields.append("cwd = ?")
                    params.append(str(cw).strip() or None if cw else None)
                if "instructions" in step_overrides:
                    fields.append("instructions = ?")
                    params.append(str(step_overrides["instructions"] or ""))
                if "prompt" in step_overrides:
                    fields.append("prompt_template = ?")
                    params.append(str(step_overrides["prompt"] or ""))
                if "pause_after" in step_overrides:
                    fields.append("pause_after = ?")
                    params.append(1 if step_overrides["pause_after"] else 0)
                if "extra" in step_overrides:
                    fields.append("extra_json = ?")
                    params.append(json.dumps(list(step_overrides["extra"] or [])))
                if "outputs" in step_overrides:
                    fields.append("outputs_json = ?")
                    params.append(json.dumps(dict(step_overrides["outputs"] or {})))
                if "decisions" in step_overrides:
                    fields.append("decisions_json = ?")
                    params.append(json.dumps(dict(step_overrides["decisions"] or {})))
                if "routes" in step_overrides:
                    fields.append("routes_json = ?")
                    params.append(json.dumps(list(step_overrides["routes"] or [])))
                if "max_repair_turns" in step_overrides:
                    fields.append("max_repair_turns = ?")
                    params.append(max(0, int(step_overrides["max_repair_turns"])))
                if fields:
                    params.extend([run_id, step_index])
                    self._conn.execute(
                        f"UPDATE workflow_steps SET {', '.join(fields)} "
                        "WHERE run_id = ? AND step_index = ?",
                        params,
                    )

            self._conn.execute(
                """
                UPDATE workflow_steps
                SET status = 'pending',
                    steering_note = ?,
                    result_file = '',
                    vars_json = '{}',
                    route_note = '',
                    resume_at = NULL,
                    error = NULL,
                    finished_at = NULL
                WHERE run_id = ? AND step_index = ?
                """,
                (feedback, run_id, step_index),
            )
            self._conn.execute(
                """
                UPDATE workflow_steps
                SET status = 'pending',
                    conclave_child_id = '',
                    turn_number = 0,
                    rendered_prompt = '',
                    steering_note = '',
                    result_file = '',
                    vars_json = '{}',
                    route_note = '',
                    output_text = '',
                    resume_at = NULL,
                    error = NULL,
                    started_at = NULL,
                    finished_at = NULL
                WHERE run_id = ? AND step_index > ?
                """,
                (run_id, step_index),
            )
            kept_rows = self._conn.execute(
                """
                SELECT vars_json FROM workflow_steps
                WHERE run_id = ? AND step_index < ? AND status IN ('done', 'waiting_review')
                  AND NOT COALESCE(json_extract(settings_json, '$.background'), 0)
                ORDER BY step_index ASC
                """,
                (run_id, step_index),
            ).fetchall()
            rebuilt_vars = self._initial_vars(run_id)
            for kr in kept_rows:
                rebuilt_vars.update(json.loads(kr["vars_json"]))
            self._conn.execute(
                """
                UPDATE workflow_runs
                SET status = 'running',
                    current_step = ?,
                    vars_json = ?,
                    final_output = '',
                    error = NULL,
                    updated_at = ?,
                    finished_at = NULL
                WHERE id = ?
                """,
                (step_index, json.dumps(rebuilt_vars, ensure_ascii=False), now, run_id),
            )
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        run = self.get_run(run_id)
        assert run is not None
        return run

    def skip_steps_range(self, run_id: int, start_idx: int, end_idx_exclusive: int) -> None:
        if end_idx_exclusive <= start_idx:
            return
        now = utc_now_iso()
        self._conn.execute(
            """
            UPDATE workflow_steps
            SET status = 'skipped', finished_at = COALESCE(finished_at, ?)
            WHERE run_id = ? AND step_index >= ? AND step_index < ?
            """,
            (now, run_id, start_idx, end_idx_exclusive),
        )

    def update_step_vars_manual(
        self,
        run_id: int,
        step_index: int,
        step_vars: dict[str, str],
    ) -> WorkflowRun | None:
        now = utc_now_iso()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._conn.execute(
                """
                UPDATE workflow_steps
                SET vars_json = ?, route_note = 'Variables set manually', error = NULL
                WHERE run_id = ? AND step_index = ?
                """,
                (json.dumps(step_vars, ensure_ascii=False), run_id, step_index),
            )
            rows = self._conn.execute(
                "SELECT vars_json FROM workflow_steps WHERE run_id = ? "
                "AND NOT COALESCE(json_extract(settings_json, '$.background'), 0) "
                "ORDER BY step_index ASC",
                (run_id,),
            ).fetchall()
            merged = self._initial_vars(run_id)
            for r in rows:
                merged.update(json.loads(r["vars_json"]))
            self._conn.execute(
                "UPDATE workflow_runs SET vars_json = ?, error = NULL, updated_at = ? WHERE id = ?",
                (json.dumps(merged, ensure_ascii=False), now, run_id),
            )
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        return self.get_run(run_id)

    def exit_run_early(
        self,
        run_id: int,
        *,
        status: str = "exited_early",
        keep_output: bool = True,
        error: str | None = None,
        final_output_override: str | None = None,
    ) -> WorkflowRun | None:
        now = utc_now_iso()
        run = self.get_run(run_id)
        if run is None:
            return None
        final_output = ""
        if final_output_override is not None:
            final_output = final_output_override
        elif keep_output:
            for step in reversed(run.steps):
                if step.status in ("done", "waiting_review") and step.output_text.strip():
                    final_output = step.output_text
                    break
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._conn.execute(
                """
                UPDATE workflow_steps
                SET status = CASE
                        WHEN status = 'running' THEN 'cancelled'
                        WHEN status = 'waiting_review' AND ? = 1 THEN 'done'
                        WHEN status = 'waiting_review' THEN 'cancelled'
                        WHEN status = 'pending' THEN 'skipped'
                        ELSE status
                    END,
                    resume_at = NULL,
                    finished_at = COALESCE(finished_at, ?)
                WHERE run_id = ? AND status IN ('running', 'waiting_review', 'pending')
                """,
                (1 if keep_output else 0, now, run_id),
            )
            self._conn.execute(
                """
                UPDATE workflow_runs
                SET status = ?, final_output = ?, error = ?, updated_at = ?, finished_at = ?
                WHERE id = ?
                """,
                (status, final_output, error, now, now, run_id),
            )
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        return self.get_run(run_id)

    def recover_interrupted_runs(self) -> tuple[list[int], list[tuple[int, int]]]:
        """Partition interrupted `running` runs into `(failed_ids, resumable_wait_steps)`.

        Runs paused on a durable delay `wait` step (`resume_at IS NOT NULL`) are kept
        running so the engine can finish their remaining countdown after restart.
        All other interrupted runs are marked `failed`.
        """
        now = utc_now_iso()
        rows = self._conn.execute(
            """
            SELECT r.id AS run_id, r.current_step, s.runner, s.resume_at,
                EXISTS (
                    SELECT 1 FROM workflow_steps other
                    WHERE other.run_id = r.id AND other.step_index != r.current_step
                      AND other.status = 'running'
                ) AS interrupted
            FROM workflow_runs r
            LEFT JOIN workflow_steps s
              ON s.run_id = r.id AND s.step_index = r.current_step
            WHERE r.status = 'running'
            """
        ).fetchall()
        failed_ids: list[int] = []
        resumable_waits: list[tuple[int, int]] = []
        for row in rows:
            run_id = int(row["run_id"])
            step_idx = int(row["current_step"])
            runner = normalize_runner(row["runner"]) if row["runner"] else "agent"
            if runner == "wait" and row["resume_at"] and not row["interrupted"]:
                resumable_waits.append((run_id, step_idx))
            else:
                failed_ids.append(run_id)

        if failed_ids:
            placeholders = ",".join("?" for _ in failed_ids)
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    f"""
                    UPDATE workflow_steps
                    SET status = 'failed',
                        error = 'Server restarted while step was running',
                        resume_at = NULL,
                        finished_at = ?
                    WHERE status = 'running' AND run_id IN ({placeholders})
                    """,
                    [now, *failed_ids],
                )
                self._conn.execute(
                    f"""
                    UPDATE workflow_runs
                    SET status = 'failed',
                        error = 'Server restarted while step was running',
                        updated_at = ?,
                        finished_at = ?
                    WHERE id IN ({placeholders})
                    """,
                    [now, now, *failed_ids],
                )
                self._conn.execute(
                    f"""
                    UPDATE events
                    SET status = 'failed',
                        error = 'Server restarted while step was running',
                        finished_at = ?
                    WHERE status = 'in_progress'
                      AND id IN (SELECT event_id FROM workflow_runs WHERE id IN ({placeholders}))
                    """,
                    [now, *failed_ids],
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return failed_ids, resumable_waits
