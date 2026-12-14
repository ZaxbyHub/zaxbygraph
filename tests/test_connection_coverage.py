"""Per-connection proof must distinguish historical notes from current gaps."""
import sqlite3
from unittest.mock import patch

from fixtures import REPO, FakeGitHubSource, TempDBTest, issue, pull
from zaxbygraph import query, store
from zaxbygraph.sync import SyncError, sync_repo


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

    def _seed_torn_pr(self):
        old = "2026-01-01T00:00:00Z"
        listing = issue(1, updated_at=old, kind="pr")
        pull_data = dict(pull(1), updated_at=old)
        store.ingest_item(
            self.conn, REPO, listing, pull_raw=pull_data, issue_comments=[],
            review_comments=[], reviews=[], files=[], include_patches=False,
            links={"blocked_by": [{"number": 3}]},
        )
        self.conn.commit()
        source = FakeGitHubSource()
        source.add_pr(
            dict(listing, updated_at="2026-01-02T00:00:00Z"),
            dict(pull_data, updated_at="2026-01-03T00:00:00Z"),
        )

        return old, source

    def test_unresolved_torn_pr_invalidates_observation_without_retracting_edges(self):
        old, source = self._seed_torn_pr()
        before = query.status(self.conn, REPO)["coverage"]["connections"]["blocked_by"]
        sync_repo(self.conn, source, REPO)

        after = query.status(self.conn, REPO)["coverage"]["connections"]["blocked_by"]
        self.assertEqual(after["complete_items"], 0)
        self.assertEqual(after["unknown_items"], 1)
        self.assertEqual(after["retained_items"], 1)
        self.assertEqual(after["last_complete_at"], before["last_complete_at"])
        self.assertEqual(
            self.conn.execute("SELECT updated_at FROM items WHERE repo=? AND number=1", (REPO,)).fetchone()[0],
            old,
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM edges WHERE repo=? AND src_id='1' AND rel='blocked_by'", (REPO,)).fetchone()[0],
            1,
        )

    def test_torn_observation_is_invalidated_before_later_diagnostic_fault(self):
        _old, source = self._seed_torn_pr()

        def fail_diagnostic(*args, **kwargs):
            if kwargs.get("note", "").startswith("torn_row_unresolved:"):
                raise sqlite3.OperationalError("injected torn diagnostic failure")
            return store.log_fetch(*args, **kwargs)

        with patch("zaxbygraph.sync.log_fetch", side_effect=fail_diagnostic):
            with self.assertRaisesRegex(SyncError, "injected torn diagnostic failure"):
                sync_repo(self.conn, source, REPO)
        self.assertEqual(store.pending_numbers(self.conn, REPO, "torn"), {"torn": [1]})
        after = query.status(self.conn, REPO)["coverage"]["connections"]["blocked_by"]
        self.assertEqual(after["complete_items"], 0)
        self.assertEqual(after["retained_items"], 1)

    def test_malformed_known_listing_invalidates_observation(self):
        self._observe(1, {"blocked_by": [{"number": 3}]})
        before = query.status(self.conn, REPO)["coverage"]["connections"]["blocked_by"]
        source = FakeGitHubSource()
        source.add_issue(issue(1))
        del source.issues[1]["id"]

        sync_repo(self.conn, source, REPO)

        after = query.status(self.conn, REPO)["coverage"]["connections"]["blocked_by"]
        self.assertEqual(after["complete_items"], 0)
        self.assertEqual(after["unknown_items"], 1)
        self.assertEqual(after["retained_items"], 1)
        self.assertEqual(after["last_complete_at"], before["last_complete_at"])

    def test_malformed_torn_replacement_invalidates_observation(self):
        old = "2026-01-01T00:00:00Z"
        listing = issue(1, updated_at=old, kind="pr")
        pull_data = dict(pull(1), updated_at=old)
        store.ingest_item(
            self.conn, REPO, listing, pull_raw=pull_data, issue_comments=[],
            review_comments=[], reviews=[], files=[], include_patches=False,
            links={"blocked_by": [{"number": 3}]},
        )
        self.conn.commit()

        class MalformedReplacementSource(FakeGitHubSource):
            def get_issues(self, numbers):
                replacement = issue(1, updated_at="2026-01-04T00:00:00Z", kind="pr")
                del replacement["id"]
                return {1: (replacement, 200)}

        source = MalformedReplacementSource()
        source.add_pr(
            dict(listing, updated_at="2026-01-02T00:00:00Z"),
            dict(pull_data, updated_at="2026-01-03T00:00:00Z"),
        )
        sync_repo(self.conn, source, REPO)
        after = query.status(self.conn, REPO)["coverage"]["connections"]["blocked_by"]
        self.assertEqual(after["complete_items"], 0)
        self.assertEqual(after["unknown_items"], 1)
        self.assertEqual(after["retained_items"], 1)
