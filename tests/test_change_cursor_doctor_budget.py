"""Actor capture overflow during doctor adoption must remain recoverable.

The adopted repository is always reset by the bulk fallback because its
contents are replaced wholesale.  A different affected repository may either
rotate its epoch or receive conservative invalidation events; the test accepts
both without allowing an affected repository to look unchanged.
"""
from __future__ import annotations

import unittest
from pathlib import Path
from unittest.mock import patch

from change_cursor_support import ChangeCursorSupport
from fixtures import REPO
from test_doctor_consolidate_fold import _seed_item
from zaxbygraph import changes
from zaxbygraph.db import connect, init_schema
from zaxbygraph.doctor import consolidate

OTHER = "other/repository"
UNTOUCHED = "untouched/repository"
STAMP = "2026-02-01T00:00:00Z"


class DoctorActorBudgetTests(ChangeCursorSupport, unittest.TestCase):
    def test_overflow_adopts_and_invalidates_only_affected_repositories(self) -> None:
        conn = connect(self.db)
        init_schema(conn)
        try:
            for item_id, repo, number, author in (
                (201, OTHER, 2, "changed"),
                (202, UNTOUCHED, 3, "steady"),
                (203, REPO, 1, None),
            ):
                _seed_item(conn, item_id, repo, number, "before", STAMP)
                conn.execute("UPDATE items SET author = ? WHERE id = ?", (author, item_id))
                conn.execute("INSERT INTO sync_state(repo) VALUES (?)", (repo,))
                changes.ensure_repo(conn, repo)
            conn.executemany(
                "INSERT INTO actors(login, html_url, is_bot) VALUES (?, ?, 0)",
                [("changed", "https://example.test/old"),
                 ("steady", "https://example.test/steady")],
            )
            conn.commit()
        finally:
            conn.close()
        other_cursor = self._head(repo=OTHER)
        untouched_cursor = self._head(repo=UNTOUCHED)
        target_cursor = self._head()

        candidate = Path(self._td.name) / "candidate.db"
        conn = connect(candidate)
        init_schema(conn)
        try:
            _seed_item(conn, 301, REPO, 1, "adopted", STAMP)
            conn.execute("INSERT INTO sync_state(repo) VALUES (?)", (REPO,))
            conn.executemany(
                "INSERT INTO actors(login, html_url, is_bot) VALUES (?, ?, 0)",
                [("changed", "https://example.test/new"),
                 ("new", "https://example.test/new-actor"),
                 ("steady", "https://example.test/steady")],
            )
            conn.commit()
        finally:
            conn.close()

        with patch.object(changes, "_TRACKER_ACTOR_BUDGET", 1):
            consolidate(self.db, candidate, REPO)

        conn = connect(self.db)
        try:
            self.assertEqual(conn.execute(
                "SELECT title FROM items WHERE repo = ? AND number = 1", (REPO,)
            ).fetchone()[0], "adopted")
            self.assertEqual(conn.execute(
                "SELECT html_url FROM actors WHERE login = 'changed'"
            ).fetchone()[0], "https://example.test/new")
        finally:
            conn.close()
        code, result, err = self._changes(target_cursor)
        self.assertNotEqual(code, 0, err)
        self.assertEqual(result.get("error", {}).get("code"), "reset_required")

        code, result, err = self._changes(other_cursor, repo=OTHER)
        if code:
            self.assertEqual(result.get("error", {}).get("code"), "reset_required")
        else:
            events = self._data(result)["events"]
            affected = [event for event in events if event["number"] == 2]
            self.assertTrue(affected, err)
            self.assertTrue(
                all(event.get("invalidation") for event in affected),
                "actor fanout events must be conservative invalidations",
            )

        code, result, err = self._changes(untouched_cursor, repo=UNTOUCHED)
        self.assertEqual(code, 0, err)
        self.assertEqual(self._data(result)["events"], [])
