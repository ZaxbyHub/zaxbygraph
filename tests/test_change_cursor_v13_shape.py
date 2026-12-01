"""Converge prerelease v13 feed tables without rotating their identity."""
from __future__ import annotations

import unittest

from change_cursor_support import ChangeCursorSupport
from fixtures import REPO
from zaxbygraph.db import connect, init_schema


class ChangeCursorV13ShapeTests(ChangeCursorSupport, unittest.TestCase):
    def test_missing_comparison_digest_is_added_without_losing_history(self) -> None:
        self._seed()
        conn = connect(self.db)
        try:
            before = conn.execute(
                "SELECT epoch, head_seq, head_digest, horizon_seq, horizon_digest "
                "FROM change_repos WHERE repo = ?", (REPO,)
            ).fetchone()
            before_events = [
                tuple(row)
                for row in conn.execute(
                    "SELECT * FROM change_events WHERE repo = ? "
                    "ORDER BY repo, sequence", (REPO,)
                )
            ]
            self.assertIsNotNone(before)

            # Recreate the shape emitted by an unreleased v13 build that did
            # not yet have the comparison scratch column, while retaining all
            # durable identity and event rows exactly as stored.
            conn.execute("""
                CREATE TABLE change_repos_prerelease (
                    repo TEXT PRIMARY KEY,
                    epoch TEXT NOT NULL,
                    head_seq INTEGER NOT NULL,
                    head_digest TEXT NOT NULL,
                    horizon_seq INTEGER NOT NULL,
                    horizon_digest TEXT NOT NULL
                )
            """)
            conn.execute(
                "INSERT INTO change_repos_prerelease "
                "SELECT repo, epoch, head_seq, head_digest, horizon_seq, horizon_digest "
                "FROM change_repos"
            )
            conn.execute("DROP TABLE change_repos")
            conn.execute("ALTER TABLE change_repos_prerelease RENAME TO change_repos")
            conn.execute("PRAGMA user_version = 13")
            conn.commit()

            init_schema(conn)

            columns = {
                row[1] for row in conn.execute("PRAGMA table_info(change_repos)")
            }
            self.assertIn("comparison_digest", columns)
            after = conn.execute(
                "SELECT epoch, head_seq, head_digest, horizon_seq, horizon_digest "
                "FROM change_repos WHERE repo = ?", (REPO,)
            ).fetchone()
            self.assertEqual(tuple(after), tuple(before))
            self.assertEqual(
                [
                    tuple(row)
                    for row in conn.execute(
                        "SELECT * FROM change_events WHERE repo = ? "
                        "ORDER BY repo, sequence", (REPO,)
                    )
                ],
                before_events,
            )
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
