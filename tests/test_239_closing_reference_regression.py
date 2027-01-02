"""Accepted exact-zero PRs retain GitHub-reported closing references."""
from __future__ import annotations
import tempfile
import unittest
from pathlib import Path
from fixtures import FakeGitHubSource, REPO, issue, pull
from zaxbygraph.db import connect, init_schema
from zaxbygraph.sync import sync_repo

class CanonicalClosingSource(FakeGitHubSource):
    def canonical_repository(self) -> str:
        return REPO

class ExactZeroClosingTests(unittest.TestCase):
    def test_exact_requested_zero_pr_retains_closing_reference(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            conn = connect(Path(temp_dir) / "history.db")
            try:
                init_schema(conn)
                source = CanonicalClosingSource()
                pr = pull(0)
                pr["closing_issues_references"] = [{"number": 12, "repo": REPO}]
                source.add_pr(issue(0, kind="pr"), pr)
                sync_repo(conn, source, REPO, numbers=[0])
                self.assertIsNotNone(conn.execute(
                    "SELECT number FROM items WHERE repo=? AND number=0", (REPO,),
                ).fetchone(), "the exact-zero PR must have ingested before checking its edges")
                rows = conn.execute(
                    "SELECT src_id,dst_id,source FROM edges WHERE repo=? AND src_type='item' "
                    "AND src_id='0' AND rel='closes' AND dst_type='item' AND source='closing_ref'",
                    (REPO,),
                ).fetchall()
                self.assertEqual([tuple(row) for row in rows], [("0", "12", "closing_ref")])
            finally:
                conn.close()

if __name__ == "__main__":
    unittest.main()
