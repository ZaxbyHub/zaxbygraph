"""Published snapshots must not transport a store's local change journal."""
from __future__ import annotations

import gzip
import sqlite3
import tempfile
import unittest
from pathlib import Path

from fixtures import REPO
from test_snapshot import _bare, _build_store, _git
from zaxbygraph import changes
from zaxbygraph.db import connect
from zaxbygraph.snapshot import publish, pull


class SnapshotChangeJournalTests(unittest.TestCase):
    def test_publish_omits_journal_without_mutating_source_and_pull_rotates_identity(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = _build_store(root)
            bare = _bare(root)
            conn = connect(source)
            try:
                before_repos = [tuple(row) for row in conn.execute(
                    "SELECT * FROM change_repos ORDER BY repo"
                )]
                before_events = [tuple(row) for row in conn.execute(
                    "SELECT * FROM change_events ORDER BY repo, sequence"
                )]
                self.assertTrue(before_repos)
                self.assertTrue(before_events)
                cursor = changes.read_changes(conn, REPO)["next_cursor"]
                source_epoch = conn.execute(
                    "SELECT epoch FROM change_repos WHERE repo = ?", (REPO,)
                ).fetchone()[0]
            finally:
                conn.close()

            result = publish(source, str(bare), publisher="journal-test")
            # Read the actual Git objects, rather than a pre-publish staging
            # helper or the database reconstructed by pull.
            compressed = bytearray()
            for part in result["manifest"]["parts"]:
                blob = _git("--git-dir", str(bare), "show",
                            f'{result["commit"]}:{part["name"]}', cwd=root, check=True)
                compressed.extend(blob.stdout)
            transported = root / "transported.db"
            transported.write_bytes(gzip.decompress(bytes(compressed)))
            conn = sqlite3.connect(str(transported))
            try:
                names = {row[0] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )}
                self.assertTrue({"change_repos", "change_events"}.isdisjoint(names))
            finally:
                conn.close()

            conn = connect(source)
            try:
                self.assertEqual(before_repos, [tuple(row) for row in conn.execute(
                    "SELECT * FROM change_repos ORDER BY repo"
                )])
                self.assertEqual(before_events, [tuple(row) for row in conn.execute(
                    "SELECT * FROM change_events ORDER BY repo, sequence"
                )])
                self.assertEqual(changes.read_changes(conn, REPO)["next_cursor"], cursor)
            finally:
                conn.close()

            restored = root / "restored.db"
            pull(restored, str(bare))
            conn = connect(restored)
            try:
                epoch, head = conn.execute(
                    "SELECT epoch, head_seq FROM change_repos WHERE repo = ?", (REPO,)
                ).fetchone()
                self.assertNotEqual(epoch, source_epoch)
                self.assertEqual(head, 0)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM change_events").fetchone()[0], 0)
                with self.assertRaises(changes.ChangeError) as caught:
                    changes.read_changes(conn, REPO, cursor)
                self.assertEqual(caught.exception.code, "reset_required")
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
