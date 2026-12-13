from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout

from fixtures import REPO, TempDBTest, issue, pull
from zaxbygraph.cli import main


class SearchReportIntentTests(TempDBTest):
    def _search_envelope(self, query: str, *options: str) -> dict:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main([
                "search", query, "--repo", REPO, "--db", str(self.db_path),
                "--format", "json", *options,
            ])
        self.assertEqual(code, 0, stderr.getvalue())
        return json.loads(stdout.getvalue())

    def _search(self, query: str, *options: str) -> dict:
        return self._search_envelope(query, *options)["data"]

    def test_report_filter_precedes_limit_and_exposes_page_counts(self) -> None:
        # PRs have the strongest title match and occupy the unfiltered head.
        # Report intent must filter candidates before applying limit, so issue
        # reports still fill the requested page.
        self.src.add_pr(issue(
            1, kind="pr", title="Cache reconnect failure", body="Fix cache reconnect failure.",
        ), pull(1))
        self.src.add_pr(issue(
            2, kind="pr", title="Cache reconnect failure", body="Another cache reconnect fix.",
        ), pull(2))
        self.src.add_issue(issue(
            10, title="Cache reconnect symptoms", body="The cache reconnect fails after startup.",
        ))
        self.src.add_issue(issue(
            11, title="Cache reconnect report", body="Users report a cache reconnect failure.",
        ))
        self.sync()

        report = self._search("cache reconnect", "--intent", "report", "--limit", "2")
        self.assertEqual(report["intent"], "report")
        self.assertEqual({row["number"] for row in report["items"]}, {10, 11})
        self.assertEqual(len(report["items"]), 2)
        self.assertEqual(report["strict_hits"], 2)
        self.assertEqual(report["expanded_hits"], 0)
        self.assertTrue(all(row["match_kind"] == "strict" for row in report["items"]))
        self.assertTrue(all(row["matched_sources"] == ["item"] for row in report["items"]))

    def test_default_intent_keeps_pull_requests_and_comment_evidence(self) -> None:
        self.src.add_pr(issue(
            20, kind="pr", title="Unrelated patch", body="No matching details.",
        ), pull(20))
        self.src.comment_on(20, "Cache reconnect broke after a deploy.")
        self.src.add_issue(issue(21, title="Cache reconnect report", body="Observed failure."))
        self.sync()

        data = self._search("cache reconnect")
        self.assertEqual(data.get("intent", "all"), "all")
        rows = {row["number"]: row for row in data["items"]}
        self.assertIn(20, rows)
        self.assertIn(21, rows)
        self.assertNotIn("matched_sources", rows[20])
        self.assertGreaterEqual(rows[20]["matching_comments"], 1)
        self.assertEqual(rows[20]["comment_match"]["repo"], REPO)

        attributed = self._search("cache reconnect", "--match", "broad")
        attributed_rows = {row["number"]: row for row in attributed["items"]}
        self.assertIn("comment", attributed_rows[20]["matched_sources"])

    def test_report_no_bots_offset_preserves_scoped_and_hit_counts(self) -> None:
        self.src.add_issue(issue(
            30, title="Cache reconnect report", body="Cache reconnect failed.",
        ))
        self.src.add_issue(issue(
            31, title="Bot cache reconnect report", body="Cache reconnect failed.",
            author="helper[bot]",
        ))
        self.src.add_issue(issue(
            32, title="Cache relay report", body="Cache storage works, route fails.",
        ))
        self.src.add_pr(issue(
            33, kind="pr", title="Cache reconnect fix", body="Fixes cache reconnect.",
        ), pull(33))
        self.sync()
        self.conn.execute(
            "UPDATE actors SET is_bot = 1 WHERE login = ?", ("helper[bot]",),
        )
        self.conn.commit()

        envelope = self._search_envelope(
            "cache reconnect", "--intent", "report", "--no-bots",
            "--offset", "1", "--limit", "1",
        )
        data = envelope["data"]
        self.assertEqual([row["number"] for row in data["items"]], [32])
        self.assertEqual(data["items"][0]["match_kind"], "expanded")
        self.assertEqual(data["corpus_items"], 3)  # issues, including the bot
        self.assertEqual(data["strict_matches"], 1)
        self.assertEqual(data["broadened_matches"], 2)
        self.assertEqual(data["strict_hits"], 0)
        self.assertEqual(data["expanded_hits"], 1)
        self.assertEqual(data["bots_omitted"], 1)
        self.assertFalse(envelope["truncated"])


if __name__ == "__main__":
    unittest.main()
