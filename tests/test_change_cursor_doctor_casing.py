"""Doctor's whole-store case fold must invalidate affected change feeds.

The invalidation may rotate the affected repository epoch (the current
implementation) or publish a conservative invalidation event; both are safe
consumer-visible outcomes for a repository whose evidence identity changed.
"""
from __future__ import annotations

import unittest
from pathlib import Path

from change_cursor_support import ChangeCursorSupport
from fixtures import REPO
from test_doctor_consolidate_fold import _seed_item
from zaxbygraph import changes
from zaxbygraph.db import connect, init_schema
from zaxbygraph.doctor import consolidate

OTHER = "other/repository"
MIXED = "Other/Repository"
UNTOUCHED = "untouched/repository"
STAMP = "2026-02-01T00:00:00Z"


class DoctorCaseFoldCursorTests(ChangeCursorSupport, unittest.TestCase):
    def test_consolidation_reports_unrelated_case_fold(self) -> None:
        conn = connect(self.db)
        init_schema(conn)
        try:
            _seed_item(conn, 201, OTHER, 1, "already folded", STAMP)
            _seed_item(conn, 202, MIXED, 2, "moves into folded repo", STAMP)
            _seed_item(conn, 203, UNTOUCHED, 3, "unrelated", STAMP)
            for repo in (OTHER, UNTOUCHED):
                conn.execute("INSERT INTO sync_state(repo) VALUES (?)", (repo,))
                changes.ensure_repo(conn, repo)
            conn.commit()
        finally:
            conn.close()
        cursor = self._head(repo=OTHER)
        untouched_cursor = self._head(repo=UNTOUCHED)

        candidate = Path(self._td.name) / "candidate.db"
        conn = connect(candidate)
        init_schema(conn)
        try:
            _seed_item(conn, 301, REPO, 1, "adopted", STAMP)
            conn.execute("INSERT INTO sync_state(repo) VALUES (?)", (REPO,))
            conn.commit()
        finally:
            conn.close()

        consolidate(self.db, candidate, REPO)
        conn = connect(self.db)
        try:
            self.assertEqual(
                [row[0] for row in conn.execute(
                    "SELECT number FROM items WHERE repo = ? ORDER BY number", (OTHER,)
                )], [1, 2],
            )
        finally:
            conn.close()

        code, result, err = self._changes(cursor, repo=OTHER)
        if code:
            self.assertEqual(result.get("error", {}).get("code"), "reset_required")
        else:
            events = self._data(result)["events"]
            affected = [event for event in events if event["number"] == 2]
            self.assertTrue(affected, err)
            self.assertTrue(
                all(event.get("invalidation") for event in affected),
                "case-fold fallback events must be conservative invalidations",
            )

        code, result, err = self._changes(untouched_cursor, repo=UNTOUCHED)
        self.assertEqual(code, 0, err)
        self.assertEqual(self._data(result)["events"], [])
