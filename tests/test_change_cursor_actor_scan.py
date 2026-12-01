"""Avoid shared-actor fanout scans when an ingest leaves the actor unchanged."""
from __future__ import annotations

import unittest
from unittest.mock import patch

from change_cursor_support import ChangeCursorSupport, NumberedSource
from fixtures import REPO, issue
from zaxbygraph import change_tracking, changes, store
from zaxbygraph.db import connect, init_schema
from zaxbygraph.sync import sync_repo


class SharedActorScanTests(ChangeCursorSupport, unittest.TestCase):
    def test_utf16_actor_edge_with_large_item_number_is_invalidated(self):
        """Actor-edge ids are characters, not UTF-16 byte lengths."""
        number = 10_000_000_001  # Eleven canonical decimal characters.
        conn = connect(self.db)
        try:
            # SQLite fixes a database's encoding at its first schema write.
            conn.execute("PRAGMA encoding = 'UTF-16'")
            init_schema(conn)
            self.assertTrue(conn.execute("PRAGMA encoding").fetchone()[0].startswith("UTF-16"))
            source = NumberedSource()
            source.add_issue(issue(number, author="ordinary"))
            sync_repo(conn, source, REPO)
            conn.execute(
                "INSERT INTO actors(login, html_url, is_bot) VALUES (?, ?, 0)",
                ("edge-only", "https://example.test/edge-only-old"),
            )
            conn.execute(
                "INSERT INTO edges(repo, src_type, src_id, rel, dst_type, dst_id, "
                "confidence, evidence, source) VALUES (?, 'actor', ?, 'authored', "
                "'item', ?, 'EXTRACTED', NULL, 'fixture')",
                (REPO, "edge-only", str(number)),
            )
            conn.commit()
            cursor = self._head()

            conn.execute("BEGIN IMMEDIATE")
            def update_actor():
                store.upsert_actor(
                    conn, "edge-only", "https://example.test/edge-only-new"
                )
            change_tracking.run_tracked(conn, update_actor)
            conn.commit()
        finally:
            conn.close()

        code, payload, err = self._changes(cursor)
        self.assertEqual(code, 0, err)
        events = self._data(payload)["events"]
        self.assertEqual([event["number"] for event in events], [number])
        self.assertIn("actor", events[0]["facets"])
        self.assertTrue(events[0]["invalidation"])

    def test_new_item_with_unchanged_actor_does_not_scan_fanout(self):
        source = self._seed()
        cursor = self._head()
        source.add_issue(issue(2, author="alice"))
        with patch.object(changes, "_actor_refs", wraps=changes._actor_refs) as refs:
            self._sync_numbers(source, 2)
        alice_scans = [call for call in refs.call_args_list if call.args[1] == "alice"]
        self.assertEqual(alice_scans, [], "unchanged shared actor should not trigger reference scans")
        code, payload, err = self._changes(cursor)
        self.assertEqual(code, 0, err)
        events = self._data(payload)["events"]
        self.assertEqual({event["number"] for event in events}, {2})

    def test_changed_actor_invalidates_old_and_new_references(self):
        source = self._seed()
        cursor = self._head()
        new_item = issue(2, author="alice")
        new_item["user"]["html_url"] = "https://example.test/updated-alice"
        source.add_issue(new_item)
        self._sync_numbers(source, 2)
        conn = connect(self.db)
        try:
            self.assertEqual(conn.execute(
                "SELECT html_url FROM actors WHERE login = 'alice'"
            ).fetchone()[0], "https://example.test/updated-alice")
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM items WHERE repo = ? AND author = 'alice'", (REPO,)
            ).fetchone()[0], 2)
        finally:
            conn.close()
        code, payload, err = self._changes(cursor)
        self.assertEqual(code, 0, err)
        events = {event["number"]: event for event in self._data(payload)["events"]}
        self.assertEqual(set(events), {1, 2})
        for number in (1, 2):
            with self.subTest(number=number):
                self.assertIn("actor", events[number]["facets"])
                self.assertTrue(events[number]["invalidation"])


if __name__ == "__main__":
    unittest.main()
