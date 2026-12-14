"""An exact-number result proves only the item it actually identifies."""
from unittest.mock import patch

from fixtures import REPO, TempDBTest, issue
from zaxbygraph import query, store


class TargetRefreshIdentityTests(TempDBTest):
    def test_wrong_number_cannot_be_ingested_as_a_requested_result(self):
        self.src.add_issue(issue(1, title="original"))
        baseline = self.sync()
        with patch.object(
            self.src, "get_issues", create=True,
            return_value={1: (issue(77, title="wrong identity"), 200)},
        ):
            result = self.sync(numbers=[1])

        rows = [
            tuple(row) for row in self.conn.execute(
                "SELECT number, title FROM items WHERE repo = ?", (REPO,)
            )
        ]
        self.assertEqual(rows, [(1, "original")])
        self.assertEqual(result["issues_since"], baseline["issues_since"])
        self.assertEqual(result["target_refresh"], {
            "requested": [1], "observed": [], "unavailable": [],
            "unresolved": [1], "partial": [],
        })

    def test_unavailable_item_invalidates_current_connection_coverage(self):
        for number in (1, 2):
            self.src.add_issue(issue(number))
        baseline = self.sync()
        stamp = "2020-01-01T00:00:00Z"
        with patch("zaxbygraph.store.utcnow", return_value=stamp):
            store.ingest_item(
                self.conn, REPO, issue(1), pull_raw=None, issue_comments=[],
                review_comments=[], reviews=[], files=[], include_patches=False,
                links={"parent": {"number": 5}}, advance_watermark=False,
            )
        self.conn.commit()
        before = query.status(self.conn, REPO)["coverage"]["connections"]["parent"]
        self.assertEqual(before["complete_items"], 1)
        self.assertEqual(before["last_complete_at"], stamp)
        with patch.object(
            self.src, "get_issues", create=True,
            return_value={1: (None, 404), 2: (issue(2), 200)},
        ):
            result = self.sync(numbers=[1, 2])
        self.assertEqual(result["target_refresh"]["unavailable"], [1])
        self.assertEqual(result["issues_since"], baseline["issues_since"])
        row = self.conn.execute(
            "SELECT dst_id FROM edges WHERE repo=? AND src_id='1' "
            "AND rel='child_of' AND source='link'", (REPO,)
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row[0], "5")
        after = query.status(self.conn, REPO)["coverage"]["connections"]["parent"]
        self.assertEqual(after["complete_items"], 0)
        self.assertEqual(after["retained_items"], 1)
        self.assertEqual(after["unknown_items"], 2)
        self.assertEqual(after["last_complete_at"], stamp)

    def test_skipped_refresh_keeps_last_complete_but_current_proof_unknown(self):
        self.src.add_issue(issue(1))
        self.sync()
        store.ingest_item(
            self.conn, REPO, issue(1), pull_raw=None, issue_comments=[],
            review_comments=[], reviews=[], files=[], include_patches=False,
            links={"parent": {"number": 5}}, advance_watermark=False,
        )
        self.conn.commit()
        prior = query.status(self.conn, REPO)["coverage"]["connections"]["parent"]
        self.assertEqual(prior["complete_items"], 1)
        with patch.object(self.src, "get_issues", create=True, return_value={}):
            result = self.sync(numbers=[1])
        self.assertEqual(result["target_refresh"]["unresolved"], [1])
        after = query.status(self.conn, REPO)["coverage"]["connections"]["parent"]
        self.assertEqual(after["complete_items"], 0)
        self.assertEqual(after["unknown_items"], 1)
        self.assertEqual(after["retained_items"], 1)
        self.assertEqual(after["last_complete_at"], prior["last_complete_at"])
