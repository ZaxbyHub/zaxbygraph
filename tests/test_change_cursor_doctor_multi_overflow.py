"""Doctor's actor-overflow fallback must compare every repo preimage."""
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

AFFECTED = ("a/affected", "b/affected", "c/affected")
UNTOUCHED = "d/untouched"
STAMP = "2026-02-01T00:00:00Z"


class DoctorMultiRepoOverflowTests(ChangeCursorSupport, unittest.TestCase):
    def test_actor_overflow_compares_all_other_repo_preimages(self):
        conn = connect(self.db)
        try:
            init_schema(conn)
            for index, repo in enumerate((*AFFECTED, UNTOUCHED, REPO), start=1):
                _seed_item(conn, 100 + index, repo, index, "before", STAMP)
                author = "steady" if repo == UNTOUCHED else (
                    None if repo == REPO else "changed"
                )
                conn.execute("UPDATE items SET author = ? WHERE repo = ?", (author, repo))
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
        cursors = {repo: self._head(repo=repo) for repo in (*AFFECTED, UNTOUCHED, REPO)}

        candidate = Path(self._td.name) / "candidate.db"
        conn = connect(candidate)
        try:
            init_schema(conn)
            _seed_item(conn, 301, REPO, 1, "adopted", STAMP)
            conn.execute("INSERT INTO sync_state(repo) VALUES (?)", (REPO,))
            conn.executemany(
                "INSERT INTO actors(login, html_url, is_bot) VALUES (?, ?, 0)",
                [("changed", "https://example.test/new"),
                 ("steady", "https://example.test/steady")],
            )
            conn.commit()
        finally:
            conn.close()

        # Zero forces the very first changed actor into the bulk path.
        with patch.object(changes, "_TRACKER_ACTOR_BUDGET", 0):
            consolidate(self.db, candidate, REPO)

        conn = connect(self.db)
        try:
            self.assertEqual(conn.execute(
                "SELECT html_url FROM actors WHERE login = 'changed'"
            ).fetchone()[0], "https://example.test/new")
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM change_repos WHERE comparison_digest IS NOT NULL"
            ).fetchone()[0], 0)
        finally:
            conn.close()
        for repo in (*AFFECTED, REPO):
            with self.subTest(repo=repo):
                code, result, err = self._changes(cursors[repo], repo=repo)
                self.assertNotEqual(code, 0, err)
                self.assertEqual(result.get("error", {}).get("code"), "reset_required")
        code, result, err = self._changes(cursors[UNTOUCHED], repo=UNTOUCHED)
        self.assertEqual(code, 0, err)
        self.assertEqual(self._data(result)["events"], [])
        self.assertEqual(self._data(result)["next_cursor"], cursors[UNTOUCHED])


if __name__ == "__main__":
    unittest.main()
