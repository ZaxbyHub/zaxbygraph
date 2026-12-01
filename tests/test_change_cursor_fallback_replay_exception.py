"""A failed bulk replay must roll back within the caller's transaction."""
from __future__ import annotations

import unittest
from unittest.mock import patch

from change_cursor_support import ChangeCursorSupport
from fixtures import REPO
from zaxbygraph import change_tracking, changes
from zaxbygraph.db import connect


class FailedFallbackReplayTests(ChangeCursorSupport, unittest.TestCase):
    def test_caught_replay_exception_leaves_outer_transaction_clean(self):
        self._seed()
        cursor = self._head()
        conn = connect(self.db)
        calls = []
        try:
            before_repos = [tuple(row) for row in conn.execute(
                "SELECT * FROM change_repos ORDER BY repo"
            )]
            before_events = [tuple(row) for row in conn.execute(
                "SELECT * FROM change_events ORDER BY repo, sequence"
            )]
            conn.execute("BEGIN IMMEDIATE")
            def mutate_then_fail_on_replay():
                calls.append(1)
                if change_tracking.active(conn):
                    change_tracking.track_item(conn, REPO, 1)
                conn.execute("UPDATE items SET title = ? WHERE repo = ? AND number = 1",
                             ("failed replay mutation", REPO))
                if len(calls) == 2:
                    raise ValueError("replay failed")
            with patch.object(change_tracking, "finish_tracking",
                              side_effect=changes.TrackerCapacity("forced capacity")):
                with self.assertRaisesRegex(ValueError, "replay failed"):
                    change_tracking.run_tracked(conn, mutate_then_fail_on_replay)
            self.assertEqual(len(calls), 2)
            # A caller may catch the error and commit unrelated outer work.
            conn.commit()
            self.assertEqual(conn.execute(
                "SELECT title FROM items WHERE repo = ? AND number = 1", (REPO,)
            ).fetchone()[0], "issue 1")
            self.assertEqual(before_repos, [tuple(row) for row in conn.execute(
                "SELECT * FROM change_repos ORDER BY repo"
            )])
            self.assertEqual(before_events, [tuple(row) for row in conn.execute(
                "SELECT * FROM change_events ORDER BY repo, sequence"
            )])
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM change_repos WHERE comparison_digest IS NOT NULL"
            ).fetchone()[0], 0)
            self.assertFalse(change_tracking.active(conn))
        finally:
            conn.close()
        code, payload, err = self._changes(cursor)
        self.assertEqual(code, 0, err)
        self.assertEqual(self._data(payload)["events"], [])
        self.assertEqual(self._data(payload)["next_cursor"], cursor)

        # A later capacity fallback still completes and records a reset.
        conn = connect(self.db)
        try:
            conn.execute("BEGIN IMMEDIATE")
            def valid_update():
                if change_tracking.active(conn):
                    change_tracking.track_item(conn, REPO, 1)
                conn.execute("UPDATE items SET title = ? WHERE repo = ? AND number = 1",
                             ("later successful fallback", REPO))
            with patch.object(change_tracking, "_PREIMAGE_BUDGET", 0):
                change_tracking.run_tracked(conn, valid_update)
            conn.commit()
            self.assertEqual(conn.execute(
                "SELECT title FROM items WHERE repo = ? AND number = 1", (REPO,)
            ).fetchone()[0], "later successful fallback")
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM change_repos WHERE comparison_digest IS NOT NULL"
            ).fetchone()[0], 0)
        finally:
            conn.close()
        code, payload, _ = self._changes(cursor)
        self.assertNotEqual(code, 0)
        self.assertEqual(payload.get("error", {}).get("code"), "reset_required")


if __name__ == "__main__":
    unittest.main()
