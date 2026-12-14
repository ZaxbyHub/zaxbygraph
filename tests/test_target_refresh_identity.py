"""An exact-number result proves only the item it actually identifies."""
from unittest.mock import patch

from fixtures import REPO, TempDBTest, issue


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
