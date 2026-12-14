"""Per-connection proof must distinguish historical notes from current gaps."""
from fixtures import REPO, TempDBTest, issue
from zaxbygraph import query, store


class ConnectionCoverageTest(TempDBTest):
    def _observe(self, number, links, *, incomplete=None):
        store.ingest_item(
            self.conn, REPO, issue(number), pull_raw=None, issue_comments=[],
            review_comments=[], reviews=[], files=[], include_patches=False,
            links=links, links_incomplete=incomplete,
        )
        self.conn.commit()

    def test_recovery_only_resolves_the_observed_item_and_connection(self):
        for number in (1, 2):
            self._observe(number, {"blocked_by": [{"number": 3}]})
            self._observe(number, {"blocked_by": []}, incomplete=["blocked_by"])
        for number in (1, 1, 2):
            store.log_fetch(
                self.conn, REPO, "item", str(number),
                "links connection overflowed (blocked_by): union-only",
            )
        self._observe(1, {"blocked_by": []})
        row = query.status(self.conn, REPO)["coverage"]["connections"]["blocked_by"]
        self.assertEqual(row["historical_notes"], 3)
        self.assertEqual(row["historical_items"], 2)
        self.assertEqual(row["complete_items"], 1)
        self.assertEqual(row["unresolved_items"], 1)
        self.assertEqual(row["retained_items"], 1)
        self.assertIsNotNone(row["last_complete_at"])
        self.assertEqual(
            [tuple(r) for r in self.conn.execute(
                "SELECT src_id, dst_id FROM edges WHERE rel = 'blocked_by'")],
            [("2", "3")],
        )

    def test_unobserved_is_not_a_complete_empty_connection(self):
        self._observe(1, None)
        row = query.status(self.conn, REPO)["coverage"]["connections"]["blocked_by"]
        self.assertEqual(row["complete_items"], 0)
        self.assertIsNone(row["last_complete_at"])
