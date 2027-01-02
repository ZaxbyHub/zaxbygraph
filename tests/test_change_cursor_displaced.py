"""Regression coverage for child upserts that displace another owner."""
from __future__ import annotations

import unittest

from change_cursor_support import ChangeCursorSupport, NumberedSource
from fixtures import REPO, comment, issue, pull, review
from zaxbygraph.db import connect, init_schema
from zaxbygraph.sync import sync_repo


class DisplacedChildTests(ChangeCursorSupport, unittest.TestCase):
    def test_shared_actor_change_notifies_item_only_repository(self) -> None:
        self._seed()
        other_repo = "acme/other"
        other = NumberedSource()
        other.add_issue(issue(2))
        conn = connect(self.db)
        try:
            sync_repo(conn, other, other_repo)
            # Model a migrated corpus with items and a feed identity but no
            # sync-state row for this repository.
            conn.execute("DELETE FROM sync_state WHERE repo = ?", (REPO,))
            conn.commit()
        finally:
            conn.close()
        cursor = self._head(repo=REPO)
        other.issues[2]["user"]["html_url"] = "https://github.com/alice/new-profile"
        self._sync_numbers(other, 2, repo=other_repo)
        conn = connect(self.db)
        try:
            self.assertEqual(conn.execute("SELECT html_url FROM actors WHERE login = 'alice'").fetchone()[0],
                             "https://github.com/alice/new-profile")
        finally:
            conn.close()
        code, result, err = self._changes(cursor, repo=REPO)
        self.assertEqual(code, 0, err)
        old = next((event for event in self._data(result)["events"] if event["number"] == 1), None)
        self.assertIsNotNone(old)
        self.assertIn("actor", old["facets"])

    def test_item_id_upsert_reports_previous_owner_in_other_repo(self) -> None:
        first = self._seed()
        first.issue_comments[1] = [comment(7401, "old owner evidence")]
        first.issues[1]["comments"] = 1
        self._sync_numbers(first, 1)
        other_repo = "acme/other"
        second = NumberedSource()
        conn = connect(self.db)
        try:
            sync_repo(conn, second, other_repo)
        finally:
            conn.close()
        cursor = self._head(repo=REPO)
        moved = issue(2, repo=other_repo, title="same global id in another repository")
        moved["id"] = first.issues[1]["id"]
        second.add_issue(moved)
        self._sync_numbers(second, 2, repo=other_repo)
        conn = connect(self.db)
        try:
            item = conn.execute("SELECT repo, number FROM items WHERE id = ?", (moved["id"],)).fetchone()
            self.assertEqual(tuple(item), (other_repo, 2))
            # Child tables have no FK cascade; this retained evidence must not
            # conceal that the old owning item row disappeared.
            self.assertIsNotNone(conn.execute("SELECT 1 FROM comments WHERE repo = ? AND number = 1", (REPO,)).fetchone())
        finally:
            conn.close()
        code, result, err = self._changes(cursor, repo=REPO)
        self.assertEqual(code, 0, err)
        old = next((event for event in self._data(result)["events"] if event["number"] == 1), None)
        self.assertIsNotNone(old)
        self.assertIn("item", old["facets"])

    def test_release_author_change_invalidates_shared_actor_owner(self) -> None:
        self._seed()
        other_repo = "acme/other"
        source = NumberedSource()
        conn = connect(self.db)
        try:
            sync_repo(conn, source, other_repo)
        finally:
            conn.close()
        cursor = self._head(repo=REPO)
        source.releases = [{"id": 7301, "tag_name": "v1", "author": {"login": "alice", "type": "Bot"}}]
        conn = connect(self.db)
        try:
            sync_repo(conn, source, other_repo)
            self.assertEqual(conn.execute("SELECT is_bot FROM actors WHERE login = 'alice'").fetchone()[0], 1)
        finally:
            conn.close()
        code, result, err = self._changes(cursor, repo=REPO)
        self.assertEqual(code, 0, err)
        old = next((event for event in self._data(result)["events"] if event["number"] == 1), None)
        self.assertIsNotNone(old)
        self.assertIn("actor", old["facets"])

    def test_comment_upsert_reports_displaced_owner(self) -> None:
        source = self._seed((1, 2))
        child = comment(7101, "same comment")
        source.issue_comments[1] = [child]
        source.issues[1]["comments"] = 1
        self._sync_numbers(source, 1)
        cursor = self._head()

        source.issue_comments[2] = [child]
        source.issues[2]["comments"] = 1
        self._sync_numbers(source, 2)
        conn = connect(self.db)
        try:
            owner = conn.execute("SELECT number FROM comments WHERE repo = ? AND kind = ? AND github_id = ?",
                                 (REPO, "issue_comment", 7101)).fetchone()
            self.assertEqual(owner[0], 2)
        finally:
            conn.close()
        code, result, err = self._changes(cursor)
        self.assertEqual(code, 0, err)
        events = self._data(result)["events"]
        old = next((event for event in events if event["number"] == 1), None)
        self.assertIsNotNone(old)
        self.assertIn("comments", old["facets"])

    def test_review_upsert_reports_displaced_owner_in_other_repo(self) -> None:
        other_repo = "acme/other"
        first = NumberedSource()
        first.add_pr(issue(1, kind="pr"), pull(1))
        child = review(7201, "COMMENTED", "same review")
        first.reviews[1] = [child]
        conn = connect(self.db)
        init_schema(conn)
        try:
            sync_repo(conn, first, REPO)
            second = NumberedSource()
            second.add_pr(issue(2, kind="pr"), pull(2))
            sync_repo(conn, second, other_repo)
        finally:
            conn.close()
        cursor = self._head(repo=REPO)

        second.reviews[2] = [child]
        self._sync_numbers(second, 2, repo=other_repo)
        conn = connect(self.db)
        try:
            owner = conn.execute("SELECT repo, number FROM reviews WHERE id = ?", (7201,)).fetchone()
            self.assertEqual(tuple(owner), (other_repo, 2))
        finally:
            conn.close()
        code, result, err = self._changes(cursor, repo=REPO)
        self.assertEqual(code, 0, err)
        events = self._data(result)["events"]
        old = next((event for event in events if event["number"] == 1), None)
        self.assertIsNotNone(old)
        self.assertIn("reviews", old["facets"])
