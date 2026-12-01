"""Preimage budget overflow must retain no-op and scoped reset semantics."""
from __future__ import annotations

from collections import Counter
from dataclasses import replace
import pickle
import unittest
from unittest.mock import patch

from change_cursor_support import ChangeCursorSupport, NumberedSource
from fixtures import REPO, comment, issue, ts
from zaxbygraph.change_edges import capture_edges
from zaxbygraph.change_fingerprint import capture_item
from zaxbygraph.db import connect

OTHER_REPO = "acme/preimage-budget-other"


class ChangeCursorPreimageBudgetTests(ChangeCursorSupport, unittest.TestCase):
    def _seed_other_repo(self) -> str:
        other = NumberedSource()
        other.add_issue(issue(9, author="unrelated-preimage-user", updated_at=ts(90)))
        self._sync_numbers(other, 9, repo=OTHER_REPO)
        return self._head(repo=OTHER_REPO)

    def _preimage_sizes(self, numbers: tuple[int, ...]) -> list[tuple[int, int]]:
        """Measure protocol-4 preimages under an explicit read transaction."""
        conn = connect(self.db)
        try:
            conn.execute("BEGIN")
            sizes = []
            for number in numbers:
                snapshot = capture_item(conn, REPO, number)
                edges = pickle.dumps(capture_edges(conn, REPO, number), protocol=4)
                item = pickle.dumps(snapshot, protocol=4)
                compact = replace(snapshot, cells={}, revisions=Counter(), overflowed=True)
                compact_item = pickle.dumps(compact, protocol=4)
                sizes.append((len(item) + len(edges), len(compact_item) + len(edges)))
            conn.rollback()
            return sizes
        finally:
            conn.close()

    def _assert_reset(self, cursor: str) -> None:
        code, payload, _err = self._changes(cursor)
        self.assertNotEqual(code, 0)
        self.assertEqual(payload.get("error", {}).get("code"), "reset_required")

    def test_item_preimage_overflow_unchanged_preserves_cursor(self) -> None:
        source = self._seed((1, 2))
        cursor = self._head()
        size = self._preimage_sizes((1,))[0][0]

        # The single tracked item's full preimage cannot fit, so compact facet
        # fingerprints must establish that the re-ingest is still a no-op.
        with patch("zaxbygraph.change_tracking._PREIMAGE_BUDGET", size - 1):
            self._sync_numbers(source, 1)

        code, payload, err = self._changes(cursor)
        self.assertEqual(code, 0, err)
        data = self._data(payload)
        self.assertEqual(data["events"], [])
        self.assertEqual(data["next_cursor"], cursor)

    def test_displaced_comment_aggregate_preimage_overflow_resets_only_affected_repo(self) -> None:
        source = self._seed((1, 2))
        child = comment(7101, "same comment")
        source.issue_comments[1] = [child]
        source.issues[1]["comments"] = 1
        self._sync_numbers(source, 1)
        cursor = self._head()
        other_cursor = self._seed_other_repo()
        sizes = self._preimage_sizes((1, 2))
        # sync tracks item 2 first, then item 1 as the displaced owner.
        # Fit item 2 completely and item 1's compact preimage, while proving
        # both full preimages together exceed the transaction budget.
        budget = sizes[1][0] + sizes[0][1]
        self.assertGreaterEqual(budget, max(size[0] for size in sizes))
        self.assertGreater(sum(size[0] for size in sizes), budget)

        # One sync --numbers item transaction tracks both the incoming item 2
        # and the old comment owner item 1 before the id-conflicting upsert.
        # The budget fits either complete preimage alone, but not their sum.
        source.issue_comments[2] = [child]
        source.issues[2]["comments"] = 1
        with patch("zaxbygraph.change_tracking._PREIMAGE_BUDGET", budget):
            self._sync_numbers(source, 2)

        self._assert_reset(cursor)
        code, payload, err = self._changes(other_cursor, repo=OTHER_REPO)
        self.assertEqual(code, 0, err)
        data = self._data(payload)
        self.assertEqual(data["events"], [])
        self.assertEqual(data["next_cursor"], other_cursor)


if __name__ == "__main__":
    unittest.main()
