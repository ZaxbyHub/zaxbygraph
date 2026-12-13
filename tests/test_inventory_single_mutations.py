"""Offline inventory acceptance for isolated, supported item mutations.

Each case records an independently expected stored value before asking the
public changes envelope to certify that the affected item needs refresh. A
reset, incomplete coverage, or a nonterminal page is an explicit abstention;
a complete terminal page that silently omits the changed item is a failure.
"""

from __future__ import annotations

import json
import unittest

from change_cursor_support import ChangeCursorSupport
from fixtures import REPO, comment, issue, pr_file, pull, ts
from zaxbygraph.db import connect


class InventorySingleMutationTests(ChangeCursorSupport, unittest.TestCase):
    def _complete_head(self) -> str:
        code, payload, err = self._changes()
        self.assertEqual(code, 0, err)
        data = self._data(payload)
        self.assertTrue(data["coverage"]["complete"], data)
        self.assertEqual(data["events"], [])
        return data["next_cursor"]

    def _stored_value(self, sql: str, number: int):
        conn = connect(self.db)
        try:
            row = conn.execute(sql, (REPO, number)).fetchone()
        finally:
            conn.close()
        self.assertIsNotNone(row, f"expected stored row for item {number}")
        return row[0]

    def _assert_detected_or_unresolved(
        self, cursor: str, number: int, facet: str
    ) -> None:
        code, payload, err = self._changes(cursor)
        if code:
            self.assertEqual(
                payload.get("error", {}).get("code"), "reset_required", err or payload
            )
            return

        data = self._data(payload)
        self.assertIn("coverage", data)
        if not data["coverage"].get("complete", False):
            return
        if (
            data["scan_limited"]
            or data["has_more"]
            or not data["last_scanned_batch_complete"]
        ):
            self.assertTrue(
                data["has_more"] or data["scan_limited"]
                or data["last_scanned_batch_id"] is not None,
                f"nonterminal result gave no reason to withhold acceptance: {data}",
            )
            return

        affected = [event for event in data["events"] if event["number"] == number]
        self.assertTrue(
            affected,
            f"complete terminal feed silently omitted changed item {number}: {data}",
        )
        self.assertTrue(
            any(
                event.get("invalidation")
                or facet in json.dumps(event.get("facets", {})).lower()
                for event in affected
            ),
            f"changed item {number} lacked {facet!r} evidence or invalidation: {affected}",
        )

    def test_pr_path_only_mutation_is_detected_or_unresolved(self):
        source = self._seed()
        source.add_pr(
            issue(2, title="path fixture", kind="pr"),
            pull(2),
            files=[pr_file("src/old.py")],
        )
        self._sync_numbers(source, 2)
        cursor = self._complete_head()

        source.files[2][0]["filename"] = "src/new.py"
        self._sync_numbers(source, 2)

        self.assertEqual(
            self._stored_value(
                "SELECT paths_text FROM items WHERE repo = ? AND number = ?", 2
            ),
            "src/new.py",
        )
        self._assert_detected_or_unresolved(cursor, 2, "files")

    def test_search_text_only_mutation_is_detected_or_unresolved(self):
        source = self._seed()
        cursor = self._complete_head()
        source.issues[1]["body"] = "needle-after"
        self._sync_numbers(source, 1)

        self.assertEqual(
            self._stored_value("SELECT body FROM items WHERE repo = ? AND number = ?", 1),
            "needle-after",
        )
        self._assert_detected_or_unresolved(cursor, 1, "item")

    def test_label_only_mutation_is_detected_or_unresolved(self):
        source = self._seed()
        cursor = self._complete_head()
        source.issues[1]["labels"] = [{"name": "inventory-token", "color": "aabbcc"}]
        self._sync_numbers(source, 1)

        self.assertEqual(
            self._stored_value(
                "SELECT labels_text FROM items WHERE repo = ? AND number = ?", 1
            ),
            "inventory-token",
        )
        self._assert_detected_or_unresolved(cursor, 1, "labels")

    def test_comment_only_mutation_at_same_item_timestamp_is_detected_or_unresolved(self):
        source = self._seed()
        source.issue_comments[1] = [comment(701, "before", created_at=ts(700))]
        source.issues[1]["comments"] = 1
        self._sync_numbers(source, 1)
        original_updated_at = source.issues[1]["updated_at"]
        cursor = self._complete_head()

        source.issue_comments[1][0]["body"] = "after"
        source.issues[1]["updated_at"] = original_updated_at
        self._sync_numbers(source, 1)

        self.assertEqual(
            self._stored_value("SELECT body FROM comments WHERE repo = ? AND number = ?", 1),
            "after",
        )
        self.assertEqual(
            self._stored_value(
                "SELECT updated_at FROM items WHERE repo = ? AND number = ?", 1
            ),
            original_updated_at,
        )
        self._assert_detected_or_unresolved(cursor, 1, "comments")

    def test_state_transition_is_detected_or_unresolved(self):
        source = self._seed()
        cursor = self._complete_head()
        source.issues[1]["state"] = "closed"
        source.issues[1]["closed_at"] = ts(800)
        self._sync_numbers(source, 1)

        self.assertEqual(
            self._stored_value("SELECT state FROM items WHERE repo = ? AND number = ?", 1),
            "closed",
        )
        self._assert_detected_or_unresolved(cursor, 1, "item")

    def test_updated_at_sort_key_only_mutation_is_detected_or_unresolved(self):
        source = self._seed()
        cursor = self._complete_head()
        source.issues[1]["updated_at"] = ts(2000)
        self._sync_numbers(source, 1)

        self.assertEqual(
            self._stored_value(
                "SELECT updated_at FROM items WHERE repo = ? AND number = ?", 1
            ),
            ts(2000),
        )
        self._assert_detected_or_unresolved(cursor, 1, "item")


if __name__ == "__main__":
    unittest.main()
