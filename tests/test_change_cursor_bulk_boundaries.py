"""Public cursor boundaries when evidence tracking exceeds its budget."""
from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from change_cursor_support import ChangeCursorSupport, NumberedSource
from fixtures import REPO, comment, issue, pull, review
from zaxbygraph import change_tracking
from zaxbygraph.db import connect
from zaxbygraph.sync import sync_repo

OTHER = "acme/bulk-boundary-other"


class BulkBoundaryTests(ChangeCursorSupport, unittest.TestCase):
    def assert_unchanged(self, cursor, repo=REPO):
        code, payload, err = self._changes(cursor, repo=repo)
        self.assertEqual(code, 0, err)
        data = self._data(payload)
        self.assertEqual(data["events"], [])
        self.assertEqual(data["next_cursor"], cursor)

    def assert_reset(self, cursor, repo=REPO):
        code, payload, _ = self._changes(cursor, repo=repo)
        self.assertNotEqual(code, 0)
        self.assertEqual(payload.get("error", {}).get("code"), "reset_required")

    def test_outer_savepoint_rollback_restores_cursor_and_evidence(self):
        self._seed()
        cursor = self._head()
        conn = connect(self.db)
        try:
            original = conn.execute("SELECT title FROM items WHERE repo = ? AND number = 1", (REPO,)).fetchone()[0]
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("SAVEPOINT caller_scope")

            def update():
                if change_tracking.active(conn):
                    change_tracking.track_item(conn, REPO, 1)
                conn.execute("UPDATE items SET title = ? WHERE repo = ? AND number = 1", ("transient", REPO))

            with patch("zaxbygraph.change_tracking._PREIMAGE_BUDGET", 0):
                change_tracking.run_tracked(conn, update)
            self.assertEqual(conn.execute("SELECT title FROM items WHERE repo = ? AND number = 1", (REPO,)).fetchone()[0], "transient")
            conn.execute("ROLLBACK TO caller_scope")
            conn.execute("RELEASE caller_scope")
            conn.commit()
            self.assertEqual(conn.execute("SELECT title FROM items WHERE repo = ? AND number = 1", (REPO,)).fetchone()[0], original)
        finally:
            conn.close()
        self.assert_unchanged(cursor)

    def test_actor_reverted_and_raw_json_reordered_preserve_cursor(self):
        self._seed()
        cursor = self._head()
        conn = connect(self.db)
        try:
            original = conn.execute("SELECT raw_json FROM items WHERE repo = ? AND number = 1", (REPO,)).fetchone()[0]
            parsed = json.loads(original)
            reordered = json.dumps(dict(reversed(list(parsed.items()))), ensure_ascii=True)
            self.assertNotEqual(original, reordered)
            actor = conn.execute("SELECT html_url FROM actors WHERE login = 'alice'").fetchone()[0]
            conn.execute("BEGIN IMMEDIATE")

            def update():
                if change_tracking.active(conn):
                    change_tracking.track_item(conn, REPO, 1)
                conn.execute("UPDATE actors SET html_url = ? WHERE login = 'alice'", ("temporary",))
                conn.execute("UPDATE actors SET html_url = ? WHERE login = 'alice'", (actor,))
                conn.execute("UPDATE items SET raw_json = ? WHERE repo = ? AND number = 1", (reordered, REPO))

            with patch("zaxbygraph.change_tracking._PREIMAGE_BUDGET", 0):
                change_tracking.run_tracked(conn, update)
            conn.commit()
            self.assertEqual(conn.execute("SELECT html_url FROM actors WHERE login = 'alice'").fetchone()[0], actor)
            self.assertEqual(conn.execute("SELECT raw_json FROM items WHERE repo = ? AND number = 1", (REPO,)).fetchone()[0], reordered)
        finally:
            conn.close()
        self.assert_unchanged(cursor)

    def test_cross_repo_item_displacement_invalidates_old_and_new(self):
        first = self._seed()
        first.issue_comments[1] = [comment(7401, "old owner evidence")]
        first.issues[1]["comments"] = 1
        self._sync_numbers(first, 1)
        second = NumberedSource()
        conn = connect(self.db)
        try:
            sync_repo(conn, second, OTHER)
        finally:
            conn.close()
        old_cursor = self._head()
        new_cursor = self._head(repo=OTHER)
        moved = issue(2, repo=OTHER, title="moved")
        moved["id"] = first.issues[1]["id"]
        second.add_issue(moved)
        with patch("zaxbygraph.change_tracking._PREIMAGE_BUDGET", 0), patch.object(second, "get_issues", wraps=second.get_issues) as fetch:
            self._sync_numbers(second, 2, repo=OTHER)
        self.assertEqual(fetch.call_count, 1)
        conn = connect(self.db)
        try:
            self.assertEqual(tuple(conn.execute("SELECT repo, number FROM items WHERE id = ?", (moved["id"],)).fetchone()), (OTHER, 2))
            self.assertIsNotNone(conn.execute("SELECT 1 FROM comments WHERE repo = ? AND number = 1", (REPO,)).fetchone())
        finally:
            conn.close()
        self.assert_reset(old_cursor)
        self.assert_reset(new_cursor, OTHER)

    def test_release_actor_change_invalidates_old_only_item_reference(self):
        self._seed()
        source = NumberedSource()
        conn = connect(self.db)
        try:
            sync_repo(conn, source, OTHER)
        finally:
            conn.close()
        old_cursor = self._head()
        other_cursor = self._head(repo=OTHER)
        source.releases = [{"id": 7301, "tag_name": "v1", "author": {"login": "alice", "type": "Bot"}}]
        conn = connect(self.db)
        try:
            with patch("zaxbygraph.changes._TRACKER_ACTOR_BUDGET", 0):
                sync_repo(conn, source, OTHER)
            self.assertEqual(conn.execute("SELECT is_bot FROM actors WHERE login = 'alice'").fetchone()[0], 1)
        finally:
            conn.close()
        self.assert_reset(old_cursor)
        self.assert_unchanged(other_cursor, OTHER)

    def test_cross_repo_review_displacement_invalidates_both_owners(self):
        first = NumberedSource()
        first.add_pr(issue(1, kind="pr"), pull(1))
        child = review(7201, "COMMENTED", "review moved between repos")
        first.reviews[1] = [child]
        second = NumberedSource()
        second.add_pr(issue(2, kind="pr"), pull(2))
        conn = connect(self.db)
        from zaxbygraph.db import init_schema
        init_schema(conn)
        try:
            sync_repo(conn, first, REPO)
            sync_repo(conn, second, OTHER)
        finally:
            conn.close()
        old_cursor = self._head()
        new_cursor = self._head(repo=OTHER)
        second.reviews[2] = [child]
        with patch("zaxbygraph.change_tracking._PREIMAGE_BUDGET", 0):
            self._sync_numbers(second, 2, repo=OTHER)
        conn = connect(self.db)
        try:
            self.assertEqual(tuple(conn.execute("SELECT repo, number FROM reviews WHERE id = ?", (7201,)).fetchone()), (OTHER, 2))
        finally:
            conn.close()
        self.assert_reset(old_cursor)
        self.assert_reset(new_cursor, OTHER)


if __name__ == "__main__":
    unittest.main()
