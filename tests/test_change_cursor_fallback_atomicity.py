"""Atomicity and replay contract for tracker-capacity fallback."""
from __future__ import annotations

import sqlite3
import unittest
from unittest.mock import patch

from change_cursor_support import ChangeCursorSupport
from fixtures import REPO
from zaxbygraph import change_tracking, changes
from zaxbygraph.db import connect


class ChangeCursorFallbackAtomicityTests(ChangeCursorSupport, unittest.TestCase):
    def _assert_no_comparison_digest(self, conn) -> None:
        self.assertEqual(
            conn.execute(
                "SELECT COUNT(*) FROM change_repos WHERE comparison_digest IS NOT NULL"
            ).fetchone()[0],
            0,
        )

    def _assert_no_events_or_cursor_drift(self, cursor: str) -> None:
        code, payload, err = self._changes(cursor)
        self.assertEqual(code, 0, err)
        data = self._data(payload)
        self.assertEqual(data["events"], [])
        self.assertEqual(data["next_cursor"], cursor)

    def _event_rows(self, conn):
        return [
            tuple(row)
            for row in conn.execute(
                "SELECT * FROM change_events WHERE repo = ? ORDER BY sequence",
                (REPO,),
            )
        ]

    def _assert_event_rows_unchanged(self, conn, before) -> None:
        self.assertEqual(self._event_rows(conn), before)

    def _assert_tracker_state_cleared(self, conn) -> None:
        self.assertFalse(change_tracking.active(conn))
        self.assertEqual(
            conn.execute(
                "SELECT COUNT(*) FROM sqlite_temp_master "
                "WHERE name IN ('zc_tracking', 'zc_items', 'zc_preimage_bytes')"
            ).fetchone()[0],
            0,
        )

    def test_tracker_state_assertion_rejects_stray_preimage_counter(self) -> None:
        """The rollback helper covers every tracker-owned TEMP table."""
        conn = connect(self.db)
        try:
            conn.execute("CREATE TEMP TABLE zc_preimage_bytes (used INTEGER NOT NULL)")
            with self.assertRaises(AssertionError):
                self._assert_tracker_state_cleared(conn)
        finally:
            conn.close()

    def test_actor_change_reverted_after_capacity_replay_does_not_reset(self) -> None:
        self._seed()
        cursor = self._head()
        conn = connect(self.db)
        calls = []
        try:
            conn.execute("BEGIN IMMEDIATE")
            real_finish = change_tracking.finish_tracking
            capacity_raised = False

            def capacity_once(db):
                nonlocal capacity_raised
                if not capacity_raised:
                    capacity_raised = True
                    raise changes.TrackerCapacity("injected tracker capacity")
                return real_finish(db)

            def database_only_callback():
                calls.append("called")
                # This is the actor capture/update sequence used by the
                # database ingest path. It also remains valid during fallback,
                # when active() is false and capture_actor is a no-op.
                change_tracking.capture_actor(conn, "alice")
                conn.execute(
                    "UPDATE actors SET html_url = ? WHERE login = ?",
                    ("https://github.com/alice/intermediate", "alice"),
                )
                conn.execute(
                    "UPDATE actors SET html_url = ? WHERE login = ?",
                    ("https://github.com/alice", "alice"),
                )
                return "complete"

            with patch.object(change_tracking, "finish_tracking", capacity_once):
                result = change_tracking.run_tracked(conn, database_only_callback)
            self.assertEqual(result, "complete")
            self.assertEqual(len(calls), 2)
            self.assertFalse(change_tracking.active(conn))
            self._assert_no_comparison_digest(conn)
            conn.commit()
        finally:
            conn.close()
        self._assert_no_events_or_cursor_drift(cursor)

    def test_real_sqlite_error_after_mutation_rolls_back_without_replay(self) -> None:
        self._seed()
        cursor = self._head()
        conn = connect(self.db)
        calls = []
        try:
            conn.execute("BEGIN IMMEDIATE")
            before_events = self._event_rows(conn)
            original_title = conn.execute(
                "SELECT title FROM items WHERE repo = ? AND number = ?",
                (REPO, 1),
            ).fetchone()[0]

            def mutate_then_fail():
                calls.append("called")
                change_tracking.track_item(conn, REPO, 1)
                conn.execute(
                    "UPDATE items SET title = ? WHERE repo = ? AND number = ?",
                    ("must roll back", REPO, 1),
                )
                # Let SQLite produce the real operational error after the
                # evidence mutation, exercising run_tracked's non-capacity
                # exception branch.
                conn.execute("UPDATE table_that_does_not_exist SET x = 1")

            with self.assertRaisesRegex(sqlite3.OperationalError, "no such table"):
                change_tracking.run_tracked(conn, mutate_then_fail)
            self.assertEqual(len(calls), 1)
            # The caller may catch the failure and commit its outer
            # transaction.  Savepoint rollback therefore has to be complete
            # before this test performs the outer rollback.
            self.assertTrue(conn.in_transaction)
            self.assertEqual(
                conn.execute(
                    "SELECT title FROM items WHERE repo = ? AND number = ?",
                    (REPO, 1),
                ).fetchone()[0],
                original_title,
            )
            self._assert_event_rows_unchanged(conn, before_events)
            self._assert_tracker_state_cleared(conn)
            conn.rollback()
            self._assert_no_comparison_digest(conn)
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM sqlite_temp_master WHERE name IN ('zc_tracking', 'zc_items')"
                ).fetchone()[0],
                0,
            )
        finally:
            conn.close()
        self._assert_no_events_or_cursor_drift(cursor)

    def test_real_sqlite_error_mid_finalization_rolls_back_appended_event(self) -> None:
        self._seed()
        cursor = self._head()
        conn = connect(self.db)
        calls = []
        real_append = changes.append_events
        try:
            conn.execute("BEGIN IMMEDIATE")
            before_events = self._event_rows(conn)
            original_title = conn.execute(
                "SELECT title FROM items WHERE repo = ? AND number = ?",
                (REPO, 1),
            ).fetchone()[0]

            def append_then_fail(db, repo, rows):
                real_append(db, repo, rows)
                db.execute("UPDATE table_that_does_not_exist SET x = 1")

            def mutate_title():
                calls.append("called")
                change_tracking.track_item(conn, REPO, 1)
                conn.execute(
                    "UPDATE items SET title = ? WHERE repo = ? AND number = ?",
                    ("finalization must roll back", REPO, 1),
                )

            with patch.object(changes, "append_events", append_then_fail):
                with self.assertRaisesRegex(sqlite3.OperationalError, "no such table"):
                    change_tracking.run_tracked(conn, mutate_title)
            self.assertEqual(len(calls), 1)
            # append_events ran before the injected error; the inner
            # savepoint must remove that event and the evidence mutation while
            # the caller's transaction is still open.
            self.assertTrue(conn.in_transaction)
            self.assertEqual(
                conn.execute(
                    "SELECT title FROM items WHERE repo = ? AND number = ?",
                    (REPO, 1),
                ).fetchone()[0],
                original_title,
            )
            self._assert_event_rows_unchanged(conn, before_events)
            self._assert_tracker_state_cleared(conn)
            conn.rollback()
            self._assert_no_comparison_digest(conn)
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM sqlite_temp_master WHERE name IN ('zc_tracking', 'zc_items')"
                ).fetchone()[0],
                0,
            )
        finally:
            conn.close()
        self._assert_no_events_or_cursor_drift(cursor)

    def test_nested_savepoint_rollback_keeps_no_false_event(self) -> None:
        self._seed()
        cursor = self._head()
        conn = connect(self.db)
        calls = []
        try:
            conn.execute("BEGIN IMMEDIATE")

            def rollback_nested_change():
                calls.append("called")
                change_tracking.track_item(conn, REPO, 1)
                conn.execute("SAVEPOINT nested_mutation")
                conn.execute(
                    "UPDATE items SET title = ? WHERE repo = ? AND number = ?",
                    ("rolled back nested title", REPO, 1),
                )
                conn.execute("ROLLBACK TO SAVEPOINT nested_mutation")
                conn.execute("RELEASE SAVEPOINT nested_mutation")

            change_tracking.run_tracked(conn, rollback_nested_change)
            self.assertEqual(len(calls), 1)
            conn.commit()
        finally:
            conn.close()
        self._assert_no_events_or_cursor_drift(cursor)


if __name__ == "__main__":
    unittest.main()
