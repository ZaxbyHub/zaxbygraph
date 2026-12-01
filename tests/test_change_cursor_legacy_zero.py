"""Legacy zero-number evidence must not break tracked sync."""
from __future__ import annotations

import unittest

from change_cursor_support import ChangeCursorSupport
from fixtures import REPO, issue, ts
from zaxbygraph.db import connect


class LegacyZeroChangeCursorTests(ChangeCursorSupport, unittest.TestCase):
    def test_zero_number_ingest_commits_and_invalidates_existing_cursor(self):
        source = self._seed()
        cursor = self._head()
        source.add_issue(issue(0, title="legacy zero", updated_at=ts(100)))
        self._sync_numbers(source, 0)

        conn = connect(self.db)
        try:
            self.assertEqual(conn.execute(
                "SELECT title FROM items WHERE repo = ? AND number = 0", (REPO,)
            ).fetchone()[0], "legacy zero")
            self.assertEqual(conn.execute(
                "SELECT title FROM items WHERE repo = ? AND number = 1", (REPO,)
            ).fetchone()[0], "issue 1")
        finally:
            conn.close()
        code, result, err = self._changes(cursor)
        self.assertNotEqual(code, 0, err)
        self.assertEqual(result.get("error", {}).get("code"), "reset_required")

        # The fresh feed still reports a subsequent normal positive item edit.
        fresh = self._head()
        source.issues[1]["title"] = "positive updated"
        self._sync_numbers(source, 1)
        code, result, err = self._changes(fresh)
        self.assertEqual(code, 0, err)
        self.assertEqual([event["number"] for event in self._data(result)["events"]], [1])


if __name__ == "__main__":
    unittest.main()
