"""Merger-only actor references must invalidate change cursors."""
from __future__ import annotations

import unittest
from unittest.mock import patch

from change_cursor_support import ChangeCursorSupport, NumberedSource
from fixtures import REPO, issue, pull
from zaxbygraph import change_tracking
from zaxbygraph.db import connect, init_schema
from zaxbygraph.store import upsert_actor
from zaxbygraph.sync import sync_repo

OTHER = "acme/merger-source"
MERGER = "merger-only"


class MergerActorChangesTests(ChangeCursorSupport, unittest.TestCase):
    def _seed_merger(self):
        pr = NumberedSource()
        detail = pull(1, merged=True)
        detail["merged_by"] = {"login": MERGER}
        pr.add_pr(issue(1, kind="pr", state="closed"), detail)
        other = NumberedSource()
        other.releases = [{"id": 901, "tag_name": "v1", "author": {"login": MERGER}}]
        conn = connect(self.db)
        try:
            init_schema(conn)
            sync_repo(conn, other, OTHER)
            sync_repo(conn, pr, REPO)
            # A narrower pull response preserves the stored merged_by column
            # while the replaceable payload edge is no longer re-derived.
            del pr.pulls[1]["merged_by"]
            sync_repo(conn, pr, REPO, numbers=[1])
            self.assertEqual(conn.execute("SELECT merged_by FROM items WHERE repo = ? AND number = 1", (REPO,)).fetchone()[0], MERGER)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM edges WHERE repo = ? AND (src_id = ? OR dst_id = ?)", (REPO, MERGER, MERGER)).fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT is_bot FROM actors WHERE login = ?", (MERGER,)).fetchone()[0], 0)
        finally:
            conn.close()
        return other

    def test_release_actor_update_invalidates_merger_only_item(self):
        other = self._seed_merger()
        cursor = self._head()
        other.releases[0]["author"]["type"] = "Bot"
        conn = connect(self.db)
        try:
            sync_repo(conn, other, OTHER)
            self.assertEqual(conn.execute("SELECT is_bot FROM actors WHERE login = ?", (MERGER,)).fetchone()[0], 1)
        finally:
            conn.close()
        code, payload, err = self._changes(cursor)
        self.assertEqual(code, 0, err)
        events = self._data(payload)["events"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["number"], 1)
        self.assertIn("actor", events[0]["facets"])
        self.assertTrue(events[0]["invalidation"])

    def test_bulk_fallback_resets_merger_only_item_repo(self):
        other = self._seed_merger()
        cursor = self._head()
        other.releases[0]["author"]["type"] = "Bot"
        conn = connect(self.db)
        try:
            with patch("zaxbygraph.changes._TRACKER_ACTOR_BUDGET", 0):
                sync_repo(conn, other, OTHER)
            self.assertEqual(conn.execute("SELECT is_bot FROM actors WHERE login = ?", (MERGER,)).fetchone()[0], 1)
        finally:
            conn.close()
        code, payload, _ = self._changes(cursor)
        self.assertNotEqual(code, 0)
        self.assertEqual(payload.get("error", {}).get("code"), "reset_required")

    def test_old_merger_reference_survives_item_change_for_actor_invalidation(self):
        self._seed_merger()
        cursor = self._head()
        conn = connect(self.db)
        try:
            conn.execute("BEGIN IMMEDIATE")
            def update():
                change_tracking.track_item(conn, REPO, 1)
                conn.execute("UPDATE items SET merged_by = NULL WHERE repo = ? AND number = 1", (REPO,))
                upsert_actor(conn, MERGER, is_bot=True)
            change_tracking.run_tracked(conn, update)
            conn.commit()
        finally:
            conn.close()
        code, payload, err = self._changes(cursor)
        self.assertEqual(code, 0, err)
        events = self._data(payload)["events"]
        self.assertEqual(len(events), 1)
        self.assertIn("actor", events[0]["facets"])
        self.assertTrue(events[0]["invalidation"])


class ReleaseActorUrlTests(ChangeCursorSupport, unittest.TestCase):
    def _seed_profile_url(self) -> tuple[NumberedSource, str]:
        source = NumberedSource()
        item = issue(1)
        profile_url = "https://profiles.example/alice"
        item["user"]["html_url"] = profile_url
        source.add_issue(item)
        conn = connect(self.db)
        try:
            init_schema(conn)
            sync_repo(conn, source, REPO)
        finally:
            conn.close()
        return source, profile_url

    def _sync_releases(self, source: NumberedSource) -> str:
        conn = connect(self.db)
        try:
            sync_repo(conn, source, REPO)
            return conn.execute(
                "SELECT html_url FROM actors WHERE login = 'alice'"
            ).fetchone()[0]
        finally:
            conn.close()

    def test_release_without_author_url_preserves_profile_and_cursor(self) -> None:
        source, profile_url = self._seed_profile_url()
        cursor = self._head()
        source.releases = [
            {"id": 9301, "tag_name": "v1", "author": {"login": "alice"}}
        ]

        for _ in range(2):
            self.assertEqual(self._sync_releases(source), profile_url)
            code, payload, err = self._changes(cursor)
            self.assertEqual(code, 0, err)
            data = self._data(payload)
            self.assertEqual(data["events"], [])
            self.assertEqual(data["next_cursor"], cursor)

    def test_explicit_release_author_url_updates_actor_and_cursor(self) -> None:
        source, profile_url = self._seed_profile_url()
        cursor = self._head()
        new_url = "https://profiles.example/alice-new"
        source.releases = [
            {"id": 9302, "tag_name": "v2",
             "author": {"login": "alice", "html_url": new_url}}
        ]

        self.assertEqual(self._sync_releases(source), new_url)
        code, payload, err = self._changes(cursor)
        self.assertEqual(code, 0, err)
        events = self._data(payload)["events"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["number"], 1)
        self.assertIn("actor", events[0]["facets"])


if __name__ == "__main__":
    unittest.main()
