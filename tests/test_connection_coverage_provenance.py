"""Guardrails for connection observation provenance and legacy counters."""
import json
from pathlib import Path
from unittest.mock import patch

from fixtures import REPO, TempDBTest, issue
from replay import JsonlReplaySource
from zaxbygraph import query, store
from zaxbygraph.sync import sync_repo


class ConnectionCoverageProvenanceTest(TempDBTest):
    def _coverage(self):
        return query.status(self.conn, REPO)["coverage"]

    def _observe_live(self, number=1):
        with patch("zaxbygraph.store.utcnow", return_value="2026-01-02T12:00:00Z"):
            store.ingest_item(
                self.conn, REPO, issue(number), pull_raw=None, issue_comments=[],
                review_comments=[], reviews=[], files=[], include_patches=False,
                links={"blocked_by": [{"number": 3}]},
            )
        self.conn.commit()

    def _replay(self, *, incomplete=False):
        payload = {
            "number": 1,
            "item": issue(1),
            "pull": None,
            "issue_comments": [],
            "review_comments": [],
            "reviews": [],
            "files": [],
            "timeline": [],
            "links": {"blocked_by": [{"number": 3}]},
            "links_incomplete": ["blocked_by"] if incomplete else [],
            "children_complete": {
                "issue_comments": True, "review_comments": True,
                "reviews": True, "files": True, "pull": True,
                "timeline": True, "links_blocked_by": not incomplete,
                "links_parent": False, "links_duplicate_of": False,
                "links_open_prs": False, "pr_commits": False,
            },
        }
        path = Path(self._td.name) / "events.jsonl"
        path.write_text(json.dumps({"resource": "item_bundle", "payload": payload})
                        + "\n", encoding="utf-8")
        with patch("zaxbygraph.store.utcnow", return_value="2026-02-03T12:00:00Z"):
            sync_repo(self.conn, JsonlReplaySource(path), REPO, numbers=[1])

    def test_legacy_generic_fetch_cannot_establish_connection_proof(self):
        store.upsert_item_row(self.conn, REPO, issue(1), "issue")
        store.log_fetch(self.conn, REPO, "item", "1")
        self.conn.commit()

        row = self._coverage()["connections"]["blocked_by"]
        self.assertEqual(row["unknown_items"], 1)
        self.assertEqual(row["complete_items"], 0)
        self.assertIsNone(row["last_complete_at"])

    def test_replay_does_not_renew_live_completeness(self):
        self._observe_live()
        before = self._coverage()["connections"]["blocked_by"]
        self.assertEqual(before["complete_items"], 1)
        self.assertEqual(before["last_complete_at"], "2026-01-02T12:00:00Z")

        self._replay()
        after = self._coverage()["connections"]["blocked_by"]
        self.assertEqual(after["complete_items"], 0)
        self.assertEqual(after["unknown_items"], 1)
        self.assertEqual(after["last_complete_at"], before["last_complete_at"])

    def test_observations_and_partial_replay_preserve_legacy_counters(self):
        store.log_fetch(self.conn, REPO, "item", "1",
                        note="timeline truncated: retained newest 500 events")
        store.log_fetch(self.conn, REPO, "graphql_probe", None,
                        note="omitted blockedBy")
        self.conn.commit()
        before = self._coverage()

        self._observe_live()
        live = self._coverage()
        self.assertEqual(live["truncation_notes"], before["truncation_notes"])
        self.assertEqual(live["dropped_fields"], before["dropped_fields"])
        self.assertEqual(live["connections"]["blocked_by"]["historical_notes"], 0)

        self._replay(incomplete=True)
        replayed = self._coverage()
        self.assertEqual(replayed["truncation_notes"], before["truncation_notes"])
        self.assertEqual(replayed["dropped_fields"], before["dropped_fields"])
        self.assertEqual(replayed["connections"]["blocked_by"]["historical_notes"], 0)

    def test_same_number_in_another_repo_does_not_change_coverage(self):
        self._observe_live()
        foreign = issue(1)
        foreign["id"] = 910001
        store.upsert_item_row(self.conn, "other/project", foreign, "issue")
        store.log_fetch(
            self.conn, "other/project", "item", "1",
            note="links connection overflowed (blocked_by): union-only",
        )
        self.conn.commit()

        row = self._coverage()["connections"]["blocked_by"]
        self.assertEqual(row["complete_items"], 1)
        self.assertEqual(row["unknown_items"], 0)
        self.assertEqual(row["historical_notes"], 0)
        self.assertEqual(row["historical_items"], 0)
