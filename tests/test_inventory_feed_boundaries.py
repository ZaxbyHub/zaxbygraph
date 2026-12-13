"""Offline acceptance for inventory feed boundaries and cursor invalidation."""

from __future__ import annotations

import unittest
from pathlib import Path
from unittest.mock import patch

from change_cursor_support import ChangeCursorSupport
from fixtures import REPO, ts
from zaxbygraph.db import connect, init_schema
from zaxbygraph.sync import sync_repo


class InventoryFeedBoundaryTests(ChangeCursorSupport, unittest.TestCase):
    def _complete_head(self) -> str:
        code, payload, err = self._changes()
        self.assertEqual(code, 0, err)
        data = self._data(payload)
        self.assertTrue(data["coverage"]["complete"], data)
        return data["next_cursor"]

    def _assert_terminal_event_or_abstention(
        self, cursor: str, number: int
    ) -> tuple[str, dict | None]:
        code, payload, err = self._changes(cursor, limit=1)
        if code:
            self.assertEqual(
                payload.get("error", {}).get("code"), "reset_required", err or payload
            )
            return "reset", None

        data = self._data(payload)
        if not data["coverage"].get("complete", False):
            return "incomplete", data
        if (
            data["scan_limited"]
            or data["has_more"]
            or not data["last_scanned_batch_complete"]
        ):
            self.assertTrue(
                data["next_cursor"] != cursor or data["has_more"], data
            )
            return "pending", data

        self.assertTrue(
            any(event["number"] == number for event in data["events"]),
            f"terminal complete page omitted boundary mutation for item {number}: {data}",
        )
        return "detected", data

    def test_commit_between_feed_pages_is_seen_after_the_prior_page_boundary(self):
        source = self._seed((1, 2, 3))
        cursor = self._complete_head()

        source.issues[2]["title"] = "first boundary write"
        source.issues[2]["updated_at"] = ts(2000)
        self._sync_numbers(source, 2)
        first_outcome, first = self._assert_terminal_event_or_abstention(cursor, 2)
        self.assertEqual(first_outcome, "detected", first)
        self.assertFalse(first["has_more"])

        # This transaction commits after the first read's SQLite snapshot. Its
        # change must be visible from the cursor returned by that snapshot.
        source.issues[1]["title"] = "write between pages"
        source.issues[1]["updated_at"] = ts(3000)
        self._sync_numbers(source, 1)
        next_cursor = first["next_cursor"]
        second_outcome, second = self._assert_terminal_event_or_abstention(next_cursor, 1)
        self.assertEqual(second_outcome, "detected", second)
        self.assertFalse(second["has_more"])

    def test_cursor_from_replaced_store_requires_reset(self):
        source = self._seed((1, 2))
        old_cursor = self._complete_head()
        replacement = Path(self._td.name) / "replacement.db"
        conn = connect(replacement)
        try:
            init_schema(conn)
            sync_repo(conn, source, REPO)
        finally:
            conn.close()

        code, payload, _err = self._changes(old_cursor, db=replacement)
        self.assertNotEqual(code, 0)
        self.assertEqual(payload.get("error", {}).get("code"), "reset_required")

    def test_expired_cursor_requires_reset_after_retention_trims_old_batches(self):
        source = self._seed()
        old_cursor = self._complete_head()
        with patch("zaxbygraph.changes.change_retention", return_value=2):
            for offset in range(3):
                source.issues[1]["title"] = f"retained write {offset}"
                source.issues[1]["updated_at"] = ts(2000 + offset)
                self._sync_numbers(source, 1)

        code, payload, _err = self._changes(old_cursor)
        self.assertNotEqual(code, 0)
        self.assertEqual(payload.get("error", {}).get("code"), "reset_required")


if __name__ == "__main__":
    unittest.main()
