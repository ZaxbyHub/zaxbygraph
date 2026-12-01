"""Old actor reference ledger limits and savepoint isolation."""
from __future__ import annotations

import unittest
from unittest.mock import patch

from change_cursor_support import ChangeCursorSupport
from fixtures import REPO, issue
from zaxbygraph import change_tracking, changes
from zaxbygraph.db import connect
from zaxbygraph.store import upsert_actor


class OldActorReferenceLedgerTests(ChangeCursorSupport, unittest.TestCase):
    def _assert_capacity_fallback(self, limit_name):
        source = self._seed()
        cursor = self._head()
        with patch.object(changes, limit_name, 0), patch.object(
            change_tracking, "capture_bulk", wraps=change_tracking.capture_bulk
        ) as bulk:
            self._sync_numbers(source, 1)
            self.assertGreater(bulk.call_count, 0, "no-op must exercise bulk fallback")
            code, payload, err = self._changes(cursor)
            self.assertEqual(code, 0, err)
            self.assertEqual(self._data(payload)["events"], [])
            self.assertEqual(self._data(payload)["next_cursor"], cursor)
            bulk.reset_mock()
            source.issues[1]["title"] = "changed after ledger overflow"
            self._sync_numbers(source, 1)
            self.assertGreater(bulk.call_count, 0, "change must exercise bulk fallback")
        conn = connect(self.db)
        try:
            self.assertEqual(conn.execute(
                "SELECT title FROM items WHERE repo = ? AND number = 1", (REPO,)
            ).fetchone()[0], "changed after ledger overflow")
        finally:
            conn.close()
        code, payload, err = self._changes(cursor)
        self.assertNotEqual(code, 0, err)
        self.assertEqual(payload.get("error", {}).get("code"), "reset_required")

    def test_old_reference_count_overflow(self):
        self._assert_capacity_fallback("_TRACKER_OLD_REF_BUDGET")

    def test_old_reference_bytes_overflow(self):
        self._assert_capacity_fallback("_TRACKER_OLD_REF_BYTES")

    def test_rolled_back_reference_does_not_invalidate_later_actor_update(self):
        source = self._seed()
        source.add_issue(issue(2, author="bob"))
        self._sync_numbers(source, 2)
        cursor = self._head()
        conn = connect(self.db)
        try:
            conn.execute("BEGIN IMMEDIATE")
            change_tracking.begin_tracking(conn)
            conn.execute("SAVEPOINT transient")
            # A temporary association is captured, then both it and its
            # ledger row disappear with the nested savepoint rollback.
            conn.execute("UPDATE items SET author = 'alice' WHERE repo = ? AND number = 2", (REPO,))
            change_tracking.track_item(conn, REPO, 2)
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM zc_old_actor_refs WHERE login = 'alice' AND repo = ? AND number = 2", (REPO,)
            ).fetchone()[0], 1)
            conn.execute("ROLLBACK TO transient")
            conn.execute("RELEASE transient")
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM zc_old_actor_refs WHERE login = 'alice' AND repo = ? AND number = 2", (REPO,)
            ).fetchone()[0], 0)
            upsert_actor(conn, "alice", "https://example.test/changed")
            change_tracking.finish_tracking(conn)
            conn.commit()
        finally:
            conn.close()
        code, payload, err = self._changes(cursor)
        self.assertEqual(code, 0, err)
        events = self._data(payload)["events"]
        self.assertEqual([event["number"] for event in events], [1])
        self.assertIn("actor", events[0]["facets"])
        self.assertTrue(events[0]["invalidation"])


if __name__ == "__main__":
    unittest.main()
