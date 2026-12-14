"""Exact-number receipts distinguish payloads from unsupported observations."""
from fixtures import REPO, FakeGitHubSource, TempDBTest, issue
from zaxbygraph.sync import sync_repo


class _TargetSource(FakeGitHubSource):
    def __init__(self):
        super().__init__()
        self.add_issue(issue(1, body="See #2"))
        self.add_issue(issue(2))
        self.resolved = True

    def get_issues(self, numbers):
        return {
            number: (issue(1, body="See #2"), 200) if number == 1 else
            (None, 404) if number == 2 else (issue(3), 200)
            for number in numbers if number in (1, 2, 3)
        }

    def fetch_children(self, items):
        links = {"parent": {"number": 5}} if self.resolved else {"parent": []}
        return {int(item["number"]): {"links": links} for item in items}


class TargetRefreshReceiptTest(TempDBTest):
    def test_targeted_sync_reports_only_what_was_observed(self):
        self.src = _TargetSource()
        baseline = self.sync()
        protected = [tuple(row) for row in self.conn.execute(
            "SELECT src_id,rel,dst_id,source FROM edges "
            "WHERE (src_id='1' AND dst_id='2') OR source='link' ORDER BY 1,2"
        )]
        self.assertIn(("1", "child_of", "5", "link"), protected)
        self.assertIn(("1", "mentions", "2", "keyword"), protected)
        self.src.resolved = False
        refreshed = sync_repo(self.conn, self.src, REPO, numbers=[4, 3, 2, 1, 1])
        self.assertEqual(refreshed["issues_since"], baseline["issues_since"])
        self.assertEqual(refreshed["target_refresh"], {
            "requested": [1, 2, 3, 4],
            "observed": [1, 3],
            "unavailable": [2],
            "unresolved": [4],
            "partial": [1, 3],
        })
        remaining = {tuple(row) for row in self.conn.execute(
            "SELECT src_id,rel,dst_id,source FROM edges"
        )}
        self.assertTrue(set(protected) <= remaining)

    def test_fallback_reports_confirmed_gone_and_unknown_numbers_separately(self):
        self.src.add_issue(issue(1))
        self.sync()
        self.src.issues.clear()

        result = sync_repo(self.conn, self.src, REPO, numbers=[1, 2])

        self.assertEqual(result["target_refresh"]["unavailable"], [1])
        self.assertEqual(result["target_refresh"]["unresolved"], [2])
        self.assertEqual(
            self.conn.execute("SELECT state FROM items WHERE repo=? AND number=1", (REPO,)).fetchone()[0],
            "deleted",
        )

    def test_fallback_keeps_missing_items_unresolved_when_listing_is_malformed(self):
        self.src.add_issue(issue(1))
        self.sync()
        malformed = issue(2)
        del malformed["number"]

        class MalformedListingSource(FakeGitHubSource):
            def list_issues(self, since):
                yield malformed

        result = sync_repo(self.conn, MalformedListingSource(), REPO, numbers=[1])
        self.assertEqual(result["target_refresh"]["unavailable"], [])
        self.assertEqual(result["target_refresh"]["unresolved"], [1])
        self.assertEqual(
            self.conn.execute("SELECT state FROM items WHERE repo=? AND number=1", (REPO,)).fetchone()[0],
            "open",
        )
