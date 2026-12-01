"""Reverse commit closure lookup should not scan unrelated destination edges."""
from __future__ import annotations

from fixtures import TempDBTest, issue, pull
from zaxbygraph.store import ingest_item

REPO = "zaxbyhub/zaxbygraph"
SHA = "abc1234"


class ReverseCommitLookupBudgetTests(TempDBTest):
    def _add_unrelated(self, start, stop):
        self.conn.executemany(
            "INSERT INTO edges (repo, src_type, src_id, rel, dst_type, dst_id, "
            "confidence, evidence, source) VALUES (?, 'item', ?, 'mentions', "
            "'commit', ?, 'EXTRACTED', NULL, 'keyword')",
            ((REPO, str(n), SHA) for n in range(start, stop)),
        )
        self.conn.commit()

    def _ingest_pr(self, number):
        self.conn.execute("BEGIN")
        ingest_item(
            self.conn, REPO, issue(number, kind="pr"),
            pull_raw=dict(pull(number, merged=True), merge_commit_sha=SHA),
            issue_comments=[], review_comments=[], reviews=[], files=[],
            include_patches=False,
        )
        self.conn.commit()

    def _steps(self, sql):
        steps = [0]
        def progress():
            steps[0] += 1
            return 0
        self.conn.set_progress_handler(progress, 1)
        try:
            self.assertEqual(self.conn.execute(sql).fetchall(), [])
        finally:
            self.conn.set_progress_handler(None, 0)
        return steps[0]

    def test_unrelated_same_destination_does_not_expand_lookup_work(self):
        self._add_unrelated(10_000, 11_000)
        queries = []
        def trace(sql):
            if "SELECT src_id, evidence FROM edges" in sql and "closed_by_commit" in sql:
                queries.append(sql)
        self.conn.set_trace_callback(trace)
        try:
            self._ingest_pr(100)
        finally:
            self.conn.set_trace_callback(None)
        self.assertEqual(len(queries), 1, "measure the actual ingest lookup")
        at_1000 = self._steps(queries[0])
        self._add_unrelated(11_000, 12_000)
        at_2000 = self._steps(queries[0])
        self.assertLessEqual(
            at_2000, at_1000 + 100,
            f"lookup work grew with unrelated edges: {at_1000} -> {at_2000}",
        )

        # A matching timeline edge still yields the correctly attributed
        # closure; an unrelated relation sharing its SHA yields none.
        self.conn.execute(
            "INSERT INTO edges (repo, src_type, src_id, rel, dst_type, dst_id, "
            "confidence, evidence, source) VALUES (?, 'item', '9', 'closed_by_commit', "
            "'commit', ?, 'EXTRACTED', 'timeline evidence', 'timeline')", (REPO, SHA),
        )
        self.conn.commit()
        self._ingest_pr(101)
        closures = [tuple(row) for row in self.conn.execute(
            "SELECT dst_id, evidence, source FROM edges WHERE repo = ? "
            "AND src_type = 'item' AND src_id = '101' AND rel = 'closes'", (REPO,)
        )]
        self.assertEqual(closures, [("9", "timeline evidence", "timeline")])
