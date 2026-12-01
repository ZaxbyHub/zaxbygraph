"""Regression coverage for bounded JSON comparison in the change feed."""

from __future__ import annotations

import unittest

from change_cursor_support import ChangeCursorSupport, NumberedSource
from fixtures import REPO, issue, ts
from zaxbygraph.db import connect, init_schema
from zaxbygraph.sync import sync_repo


# Deliberately far above the intended bounded canonicalization input.
OVER_CAP_JSON_BYTES = 2 * 1024 * 1024


class ChangeCursorJsonSemanticsTests(ChangeCursorSupport, unittest.TestCase):
    def _seed_json_item(self, *, marker: str = "stable") -> NumberedSource:
        source = NumberedSource()
        row = issue(1, title="json item", updated_at=ts(10))
        row["custom_payload"] = {"marker": marker, "nested": {"left": 1, "right": 2}}
        source.add_issue(row)
        conn = connect(self.db)
        try:
            init_schema(conn)
            sync_repo(conn, source, REPO)
        finally:
            conn.close()
        return source

    def test_reordered_bounded_json_is_a_net_noop(self) -> None:
        source = self._seed_json_item()
        cursor = self._head()

        original = source.issues[1]
        source.issues[1] = dict(reversed(list(original.items())))
        source.issues[1]["custom_payload"] = {
            "nested": {"right": 2, "left": 1},
            "marker": "stable",
        }
        self._sync_numbers(source, 1)

        code, result, err = self._changes(cursor)
        self.assertEqual(code, 0, err)
        data = self._data(result)
        self.assertEqual(data["events"], [])
        self.assertEqual(data["next_cursor"], cursor)

    def test_differing_over_cap_json_invalidates_cursor(self) -> None:
        source = self._seed_json_item(marker="a" * OVER_CAP_JSON_BYTES)
        cursor = self._head()

        source.issues[1]["custom_payload"] = {
            "marker": "b" * OVER_CAP_JSON_BYTES,
            "nested": {"left": 1, "right": 2},
        }
        source.issues[1]["updated_at"] = ts(900)
        self._sync_numbers(source, 1)

        code, result, err = self._changes(cursor)
        self.assertNotEqual(code, 0, err)
        self.assertEqual(result.get("error", {}).get("code"), "reset_required")

    def test_malformed_stored_json_does_not_silently_lose_change(self) -> None:
        source = self._seed_json_item(marker="before")
        conn = connect(self.db)
        try:
            # Simulate legacy/corrupt stored payload that the dict-only fixture
            # cannot produce. Start the cursor after setup so this mutation is
            # outside the behavior under test.
            conn.execute(
                "UPDATE items SET raw_json = ? WHERE repo = ? AND number = ?",
                ("{malformed-json", REPO, 1),
            )
            conn.commit()
        finally:
            conn.close()
        cursor = self._head()

        source.issues[1]["custom_payload"]["marker"] = "after"
        source.issues[1]["updated_at"] = ts(901)
        self._sync_numbers(source, 1)

        code, result, err = self._changes(cursor)
        self.assertNotEqual(code, 0, err)
        self.assertEqual(result.get("error", {}).get("code"), "reset_required")


if __name__ == "__main__":
    raise SystemExit(unittest.main())
