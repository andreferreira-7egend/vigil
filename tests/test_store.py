"""Unit tests for SQLite store: 6-status inbox, migrations, and durable wait recovery."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from vigil.sources.base import PollEvent, canonical_message
from vigil.store import AdoItemState, Store
from vigil.timeutil import format_iso_utc, utc_now
from vigil.workflow_spec import normalize_steps


class StoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "state.db"
        self.store = Store(self.db_path)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_record_events_dedup_and_six_status_lifecycle(self) -> None:
        events = [
            PollEvent(
                source="github",
                external_id="gh:org/repo#1:2026-12-10T10:00:00Z",
                event_type="pr_review",
                title="[org/repo] Second",
                occurred_at="2026-12-10T10:00:00Z",
                author="alice",
                url="https://github.com/org/repo/pull/1",
                payload={"number": 1, "repo": "org/repo", "custom_flag": True},
            ),
            PollEvent(
                source="ado",
                external_id="comment:42:99",
                event_type="work_item_mention",
                title="AB#42 Ticket",
                occurred_at="2026-12-10T09:00:00Z",
                author="pm",
                url="https://dev.azure.com/7egend/Proj/_workitems/edit/42",
                payload={"work_item_id": 42},
            ),
        ]
        self.assertEqual(self.store.record_events(events), (2, 0))
        self.assertEqual(self.store.record_events(events), (0, 2))
        self.assertTrue(self.store.has_event("ado", "comment:42:99"))
        self.assertIn("custom_flag", self.store.sample_payload_keys("github"))

        claimed = self.store.claim_events(limit=1, status="pending")
        self.assertEqual(len(claimed), 1)
        self.assertEqual(claimed[0].source, "ado")
        self.assertEqual(claimed[0].status, "in_progress")

        self.assertTrue(self.store.ack_event(claimed[0].id))
        done = self.store.list_events(status="done")
        self.assertEqual(len(done), 1)
        self.assertEqual(done[0].id, claimed[0].id)

        claimed2 = self.store.claim_events(limit=5, status="pending")
        self.assertEqual(len(claimed2), 1)
        self.assertTrue(self.store.fail_event(claimed2[0].id, "timeout", requeue=True))
        pending = self.store.list_events(status="pending")
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0].error, "timeout")

        claimed3 = self.store.claim_events(limit=5, status="pending")
        self.assertTrue(self.store.fail_event(claimed3[0].id, "fatal", requeue=False))
        self.assertEqual(
            self.store.counts_by_status(),
            {"ado": {"done": 1}, "github": {"failed": 1}},
        )

    def test_cursors_and_ado_cache(self) -> None:
        self.store.set_cursor("github", "2026-12-10T10:00:00Z", {"login": "me"})
        row = self.store.get_cursor("github")
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(row[0], "2026-12-10T10:00:00Z")
        self.assertEqual(row[1]["login"], "me")

        state = AdoItemState(
            work_item_id=100,
            project="Proj",
            rev=4,
            comment_count=2,
            description_hash="abcd1234",
            changed_date="2026-12-10T11:00:00Z",
        )
        self.store.upsert_ado_item(state)
        self.assertEqual(self.store.get_ado_item(100), state)

    def test_latest_occurred_prefix_escaping(self) -> None:
        self.store.record_events(
            [
                PollEvent(
                    source="github",
                    external_id="gh:org/my_repo#5:2026-12-10T12:00:00Z",
                    event_type="pr_review",
                    title="PR 5",
                    occurred_at="2026-12-10T12:00:00Z",
                ),
                PollEvent(
                    source="github",
                    external_id="gh:org/myXrepo#5:2026-12-11T12:00:00Z",
                    event_type="pr_review",
                    title="PR 5 other",
                    occurred_at="2026-12-11T12:00:00Z",
                ),
            ]
        )
        self.assertEqual(
            self.store.latest_occurred_for_prefix("github", "gh:org/my_repo#5:"),
            "2026-12-10T12:00:00Z",
        )

    def test_recover_interrupted_runs_partitions_durable_waits_and_orphaned_events(self) -> None:
        self.store.record_events(
            [
                PollEvent("github", "e1", "mention", "One", "2026-12-10T10:00:00Z"),
                PollEvent("github", "e2", "mention", "Two", "2026-12-10T10:01:00Z"),
                PollEvent("github", "e3", "mention", "Orphan", "2026-12-10T10:02:00Z"),
            ]
        )
        evs = self.store.list_events()
        wait_steps = normalize_steps(
            [{"name": "Delay", "runner": "wait", "settings": {"seconds": 60}}]
        )
        agent_steps = normalize_steps([{"name": "Work", "runner": "agent", "harness": "codex"}])

        run_wait = self.store.create_run(evs[0].id, "w", "W", wait_steps)
        self.store.mark_step_running(run_wait.id, 0, rendered_prompt="")
        self.store.set_step_resume_at(run_wait.id, 0, "2026-12-10T10:05:00Z")

        run_agent = self.store.create_run(evs[1].id, "a", "A", agent_steps)
        self.store.mark_step_running(run_agent.id, 0, rendered_prompt="hi")

        self.store.set_event_status(evs[2].id, "in_progress")

        failed_ids, wait_resume = self.store.recover_interrupted_runs()
        self.assertEqual(failed_ids, [run_agent.id])
        self.assertEqual(wait_resume, [(run_wait.id, 0)])
        wait_after = self.store.get_run(run_wait.id)
        assert wait_after is not None
        self.assertEqual(wait_after.steps[0].resume_at, "2026-12-10T10:05:00Z")

        # Orphaned in_progress event with no active run returns to pending.
        reset_count = self.store.recover_interrupted_events()
        self.assertEqual(reset_count, 1)
        self.assertEqual(self.store.get_event(evs[2].id).status, "pending")  # type: ignore[union-attr]

    def test_migrates_legacy_tables_and_statuses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            legacy_db = Path(tmp) / "legacy.db"
            conn = sqlite3.connect(legacy_db)
            conn.executescript(
                """
                CREATE TABLE events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source TEXT NOT NULL,
                    external_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    title TEXT NOT NULL,
                    author TEXT NOT NULL DEFAULT '',
                    url TEXT NOT NULL DEFAULT '',
                    occurred_at TEXT NOT NULL,
                    fetched_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    claimed_at TEXT,
                    finished_at TEXT,
                    error TEXT,
                    UNIQUE(source, external_id)
                );
                INSERT INTO events (
                    source, external_id, event_type, title, occurred_at, fetched_at,
                    payload_json, status
                ) VALUES
                    (
                        'slack', '1', 'dm', 'A',
                        '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', '{}', 'promoted'
                    ),
                    (
                        'slack', '2', 'dm', 'B',
                        '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', '{}', 'claimed'
                    );
                CREATE TABLE pipeline_definitions (
                    slug TEXT PRIMARY KEY,
                    label TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    cwd TEXT,
                    max_turns INTEGER NOT NULL DEFAULT 12,
                    steps_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                INSERT INTO pipeline_definitions (slug, label, steps_json, updated_at)
                VALUES (
                    'old', 'Old Flow',
                    '[{"name":"S1","runner":"conclave","harness":"claude"}]',
                    '2026-01-01T00:00:00Z'
                );
                """
            )
            conn.commit()
            conn.close()

            with Store(legacy_db) as migrated:
                statuses = {e.external_id: e.status for e in migrated.list_events()}
                self.assertEqual(statuses["1"], "pending")
                self.assertEqual(statuses["2"], "in_progress")
                self.assertTrue(migrated.has_event("slack", "1"))
                self.assertTrue(migrated.has_event("slack", "2"))
                wfs = migrated.list_workflows()
                self.assertEqual(len(wfs), 1)
                self.assertEqual(wfs[0].slug, "old")
                self.assertEqual(wfs[0].steps[0]["runner"], "agent")

    def test_debounce_coalescing_cap_and_ready_at_gating(self) -> None:
        ev1 = PollEvent(
            source="slack",
            external_id="msg:C1:1700000001.000100",
            event_type="dm",
            title="DM: First part",
            occurred_at="2026-12-10T10:00:00Z",
            author="Maya",
            conversation_key="slack:C1",
            payload={
                "text": "First part",
                "messages": [
                    canonical_message(
                        msg_id="1700000001.000100",
                        author="Maya",
                        occurred_at="2026-12-10T10:00:00Z",
                        text="First part",
                    )
                ],
                "history": [
                    canonical_message(
                        msg_id="1700000000.000050",
                        author="Alex",
                        occurred_at="2026-12-10T09:58:00Z",
                        text="Earlier context",
                    )
                ],
            },
        )
        ev2 = PollEvent(
            source="slack",
            external_id="msg:C1:1700000005.000200",
            event_type="dm",
            title="DM: Second part",
            occurred_at="2026-12-10T10:00:05Z",
            author="Maya",
            conversation_key="slack:C1",
            payload={
                "text": "Second part",
                "messages": [
                    canonical_message(
                        msg_id="1700000005.000200",
                        author="Maya",
                        occurred_at="2026-12-10T10:00:05Z",
                        text="Second part",
                    )
                ],
                "history": [
                    canonical_message(
                        msg_id="1700000001.000100",
                        author="Maya",
                        occurred_at="2026-12-10T10:00:00Z",
                        text="First part",
                    )
                ],
            },
        )
        self.assertEqual(
            self.store.record_events([ev1, ev2], debounce_seconds=30, max_wait_seconds=60),
            (2, 0),
        )
        # Both external IDs are recorded for idempotency even though only 1 row was inserted.
        self.assertTrue(self.store.has_event("slack", ev1.external_id))
        self.assertTrue(self.store.has_event("slack", ev2.external_id))
        self.assertEqual(
            self.store.record_events([ev1, ev2], debounce_seconds=30, max_wait_seconds=60),
            (0, 2),
        )

        rows = self.store.list_events()
        self.assertEqual(len(rows), 1)
        stored = rows[0]
        self.assertEqual(stored.conversation_key, "slack:C1")
        self.assertIsNotNone(stored.ready_at)
        self.assertEqual(stored.payload["grouped_count"], 2)
        self.assertEqual(
            [m["text"] for m in stored.payload["messages"]], ["First part", "Second part"]
        )
        self.assertEqual(stored.payload["text"], "First part\n\nSecond part")
        # First part should not be duplicated in history after coalescing.
        self.assertEqual([h["id"] for h in stored.payload["history"]], [])

        # Settling item is NOT claimed yet, and next_ready_at reports its deadline.
        self.assertEqual(self.store.claim_for_workflows(("slack",), 5), [])
        self.assertEqual(self.store.next_ready_at(), stored.ready_at)

        # Manual release immediately clears ready_at so workflows can claim it.
        self.assertEqual(self.store.release_events_now([stored.id]), 1)
        self.assertIsNone(self.store.next_ready_at())
        claimed = self.store.claim_for_workflows(("slack",), 5)
        self.assertEqual(len(claimed), 1)
        self.assertEqual(claimed[0].id, stored.id)

        # Past max_wait_seconds cap, a follow-up starts a fresh event row.
        ev3 = PollEvent(
            source="slack",
            external_id="msg:C1:1700000100.000300",
            event_type="dm",
            title="DM: Later batch",
            occurred_at="2026-12-10T10:05:00Z",
            author="Maya",
            conversation_key="slack:C1",
            payload={"text": "Later batch"},
        )
        self.assertEqual(
            self.store.record_events([ev3], debounce_seconds=30, max_wait_seconds=10),
            (1, 0),
        )
        ev3_row = self.store.list_events()[0]
        # Backdate first_seen_at past max_wait_seconds cap.
        past = format_iso_utc(utc_now() - timedelta(seconds=20))
        self.store._conn.execute(
            "UPDATE events SET first_seen_at = ? WHERE id = ?", (past, ev3_row.id)
        )
        self.store._conn.commit()
        ev4 = PollEvent(
            source="slack",
            external_id="msg:C1:1700000120.000400",
            event_type="dm",
            title="DM: After cap",
            occurred_at="2026-12-10T10:06:00Z",
            author="Maya",
            conversation_key="slack:C1",
            payload={"text": "After cap"},
        )
        self.assertEqual(
            self.store.record_events([ev4], debounce_seconds=30, max_wait_seconds=10),
            (1, 0),
        )
        self.assertEqual(len(self.store.list_events()), 3)

    def test_batch_status_and_conversation_history(self) -> None:
        self.store.record_events(
            [
                PollEvent(
                    source="github",
                    external_id="gh:org/repo#9:t1",
                    event_type="pr_review",
                    title="First",
                    occurred_at="2026-12-10T10:00:00Z",
                    conversation_key="github:org/repo#9",
                ),
                PollEvent(
                    source="github",
                    external_id="gh:org/repo#9:t2",
                    event_type="pr_review",
                    title="Second",
                    occurred_at="2026-12-10T11:00:00Z",
                    conversation_key="github:org/repo#9",
                ),
                PollEvent(
                    source="github",
                    external_id="gh:org/repo#9:t3",
                    event_type="pr_review",
                    title="Third",
                    occurred_at="2026-12-10T12:00:00Z",
                    conversation_key="github:org/repo#9",
                ),
            ]
        )
        all_evs = sorted(self.store.list_events(), key=lambda e: e.id)
        prior = self.store.list_conversation_history(
            "github", "github:org/repo#9", before_event_id=all_evs[2].id
        )
        self.assertEqual([e["title"] for e in prior], ["First", "Second"])

        updated = self.store.set_events_status_batch([all_evs[0].id, all_evs[1].id], "done")
        self.assertEqual(updated, [all_evs[0].id, all_evs[1].id])
        self.assertEqual(self.store.get_event(all_evs[0].id).status, "done")  # type: ignore[union-attr]
        self.assertEqual(self.store.get_event(all_evs[1].id).status, "done")  # type: ignore[union-attr]
        with self.assertRaises(ValueError):
            self.store.set_events_status_batch([all_evs[2].id], "bogus")


if __name__ == "__main__":
    unittest.main()
