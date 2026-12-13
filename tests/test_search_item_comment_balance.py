from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout

from fixtures import REPO, TempDBTest, issue
from zaxbygraph.cli import main


class SearchItemCommentBalanceTests(TempDBTest):
    def _search(self, query: str, *options: str) -> dict:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main([
                "search", query, "--repo", REPO, "--db", str(self.db_path),
                "--format", "json", *options,
            ])
        self.assertEqual(code, 0, stderr.getvalue())
        return json.loads(stdout.getvalue())["data"]

    def test_literal_prefers_substantive_issue_text_over_incidental_comment(self) -> None:
        self.src.add_issue(issue(
            1, title="Track regression", body="Reproduces in AtlasCacheKeyV4.",
        ))
        self.src.add_issue(issue(
            2, title="Unrelated cleanup", body="Routine formatting update.",
        ))
        self.src.comment_on(2, "AtlasCacheKeyV4 appears in another repository.")
        self.sync()

        data = self._search("AtlasCacheKeyV4", "--intent", "report", "--match", "literal")
        self.assertEqual(data["intent"], "report")
        self.assertEqual(data["match_policy"], "literal")
        self.assertEqual(data["items"][0]["number"], 1)
        self.assertEqual(data["items"][0]["matched_sources"], ["item"])
        self.assertEqual(data["items"][0]["match_kind"], "literal")
        self.assertEqual(data["items"][1]["number"], 2)
        self.assertEqual(data["items"][1]["matched_sources"], ["comment"])
        self.assertEqual(data["items"][1]["match_kind"], "literal")

    def test_literal_absence_abstains_instead_of_returning_comment_noise(self) -> None:
        self.src.add_issue(issue(3, title="Nothing related", body="No relevant report."))
        self.src.comment_on(3, "AtlasCacheKeyV40 is unrelated discussion noise.")
        self.sync()

        data = self._search("AtlasCacheKeyV4", "--intent", "report", "--match", "literal")
        self.assertEqual(data["items"], [])
        self.assertEqual(data["strict_hits"], 0)
        self.assertEqual(data["expanded_hits"], 0)


if __name__ == "__main__":
    unittest.main()
