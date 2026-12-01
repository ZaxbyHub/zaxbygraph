"""Regression checks for change-feed schema and cursor input handling."""
from __future__ import annotations

import base64
import sqlite3
import sys
import unittest
from unittest.mock import patch

from change_cursor_support import ChangeCursorSupport
from fixtures import REPO
from zaxbygraph.changes import ChangeError, read_changes
from zaxbygraph.db import connect


class ChangeCursorInputEdgeTests(ChangeCursorSupport, unittest.TestCase):
    def test_unmigrated_read_only_store_reports_not_initialized(self) -> None:
        self._seed()
        conn = connect(self.db)
        try:
            conn.execute("DROP TABLE change_events")
            conn.execute("DROP TABLE change_repos")
            conn.execute("PRAGMA user_version = 12")
            conn.commit()
        finally:
            conn.close()
        uri = self.db.resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        try:
            with self.assertRaises(ChangeError) as raised:
                read_changes(conn, REPO)
            self.assertEqual(raised.exception.code, "not_initialized")
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 12)
            self.assertIsNone(conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'change_repos'"
            ).fetchone())
        finally:
            conn.close()

    def test_deeply_nested_cursor_reports_reset_required(self) -> None:
        self._seed()
        # The encoded token remains within the reader's length cap while
        # exceeding Python's JSON nesting limit.
        raw = ("[" * 1100 + "]" * 1100).encode("ascii")
        token = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
        self.assertLessEqual(len(token), 4096)
        conn = connect(self.db)
        old_limit = sys.getrecursionlimit()
        try:
            # Test runners may raise the recursion limit; make the malformed
            # nesting exceed it deterministically rather than assuming 1000.
            sys.setrecursionlimit(min(old_limit, 200))
            with self.assertRaises(ChangeError) as raised:
                read_changes(conn, REPO, since=token)
            self.assertEqual(raised.exception.code, "reset_required")
            self.assertEqual(raised.exception.reason, "invalid")
        finally:
            sys.setrecursionlimit(old_limit)
            conn.close()

    def test_cursor_parser_recursion_failure_reports_reset_required(self) -> None:
        self._seed()
        conn = connect(self.db)
        try:
            with patch("json.loads", side_effect=RecursionError("nesting limit")):
                with self.assertRaises(ChangeError) as raised:
                    read_changes(conn, REPO, since="eyJub3QiOiJhIGN1cnNvciJ9")
            self.assertEqual(raised.exception.code, "reset_required")
            self.assertEqual(raised.exception.reason, "invalid")
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
