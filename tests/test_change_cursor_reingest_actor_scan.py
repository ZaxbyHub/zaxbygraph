"""Avoid actor fanout on unchanged re-ingest without losing old owners."""
from __future__ import annotations

import unittest
from unittest.mock import patch

from change_cursor_support import ChangeCursorSupport
from fixtures import REPO
from zaxbygraph import change_tracking, changes
from zaxbygraph.db import connect
from zaxbygraph.store import upsert_actor


class ReingestActorScanTests(ChangeCursorSupport, unittest.TestCase):
    def test_unchanged_existing_item_avoids_global_actor_reference_scans(self):
        source = self._seed()
        cursor = self._head()
        with patch.object(changes, "_actor_refs", wraps=changes._actor_refs) as refs:
            self._sync_numbers(source, 1)
        alice_scans = [call for call in refs.call_args_list if call.args[1] == "alice"]
        self.assertEqual(alice_scans, [], "unchanged re-ingest must avoid actor fanout scans")
        code, payload, err = self._changes(cursor)
        self.assertEqual(code, 0, err)
        self.assertEqual(self._data(payload)["events"], [])
        self.assertEqual(self._data(payload)["next_cursor"], cursor)

    def test_changed_actor_invalidates_owner_whose_reference_was_removed(self):
        self._seed()
        cursor = self._head()
        conn = connect(self.db)
        try:
            conn.execute("BEGIN IMMEDIATE")
            def update():
                change_tracking.track_item(conn, REPO, 1)
                conn.execute("UPDATE items SET author = NULL WHERE repo = ? AND number = 1", (REPO,))
                upsert_actor(conn, "alice", "https://example.test/changed")
            change_tracking.run_tracked(conn, update)
            conn.commit()
            self.assertIsNone(conn.execute(
                "SELECT author FROM items WHERE repo = ? AND number = 1", (REPO,)
            ).fetchone()[0])
            self.assertEqual(conn.execute(
                "SELECT html_url FROM actors WHERE login = 'alice'"
            ).fetchone()[0], "https://example.test/changed")
        finally:
            conn.close()
        code, payload, err = self._changes(cursor)
        self.assertEqual(code, 0, err)
        events = self._data(payload)["events"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["number"], 1)
        self.assertIn("actor", events[0]["facets"])
        self.assertTrue(events[0]["invalidation"])


if __name__ == "__main__":
    unittest.main()
