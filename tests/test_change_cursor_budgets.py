"""Budget overflow must preserve valid evidence and truthful cursors."""
from __future__ import annotations

import unittest
from unittest.mock import patch

from change_cursor_support import ChangeCursorSupport, NumberedSource
from fixtures import issue, ts

OTHER_REPO = "acme/budget-other"


class ChangeCursorBudgetTests(ChangeCursorSupport, unittest.TestCase):
    def _other_cursor(self) -> str:
        other = NumberedSource()
        other.add_issue(issue(9, author="unrelated-budget-user", updated_at=ts(90)))
        self._sync_numbers(other, 9, repo=OTHER_REPO)
        return self._head(repo=OTHER_REPO)

    def _assert_other_unchanged(self, cursor: str) -> None:
        code, payload, err = self._changes(cursor, repo=OTHER_REPO)
        self.assertEqual(code, 0, err)
        data = self._data(payload)
        self.assertEqual(data["events"], [])
        self.assertEqual(data["next_cursor"], cursor)

    def _assert_reset(self, cursor: str) -> None:
        code, payload, _err = self._changes(cursor)
        self.assertNotEqual(code, 0)
        self.assertEqual(payload.get("error", {}).get("code"), "reset_required")

    def test_reference_budget_noop_preserves_cursor(self) -> None:
        source = self._seed((1, 2, 3))
        cursor = self._head()
        with patch("zaxbygraph.changes._TRACKER_ROW_BUDGET", 2):
            self._sync_numbers(source, 1)
        code, payload, err = self._changes(cursor)
        self.assertEqual(code, 0, err)
        data = self._data(payload)
        self.assertEqual(data["events"], [])
        self.assertEqual(data["next_cursor"], cursor)

    def test_reference_budget_changed_actor_resets_only_affected_repo(self) -> None:
        source = self._seed((1, 2, 3))
        cursor = self._head()
        other_cursor = self._other_cursor()
        source.issues[1]["user"]["html_url"] = "https://github.com/alice/new-profile"
        with patch("zaxbygraph.changes._TRACKER_ROW_BUDGET", 2):
            self._sync_numbers(source, 1)
        self._assert_reset(cursor)
        self._assert_other_unchanged(other_cursor)

    def _source_with_multiple_actors(self):
        source = self._seed()
        source.comment_on(1, "Existing comment", author="bob")
        self._sync_numbers(source, 1)
        return source

    def test_actor_budget_noop_preserves_cursor(self) -> None:
        source = self._source_with_multiple_actors()
        cursor = self._head()
        with patch("zaxbygraph.changes._TRACKER_ACTOR_BUDGET", 1):
            self._sync_numbers(source, 1)
        code, payload, err = self._changes(cursor)
        self.assertEqual(code, 0, err)
        data = self._data(payload)
        self.assertEqual(data["events"], [])
        self.assertEqual(data["next_cursor"], cursor)

    def test_actor_budget_changed_actor_resets_only_affected_repo(self) -> None:
        source = self._source_with_multiple_actors()
        cursor = self._head()
        other_cursor = self._other_cursor()
        source.issue_comments[1][0]["user"]["html_url"] = "https://github.com/bob/new-profile"
        # Only materially changed actors consume this budget.
        with patch("zaxbygraph.changes._TRACKER_ACTOR_BUDGET", 0):
            self._sync_numbers(source, 1)
        self._assert_reset(cursor)
        self._assert_other_unchanged(other_cursor)


if __name__ == "__main__":
    unittest.main()
