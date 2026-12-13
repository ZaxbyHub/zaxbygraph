from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout

from fixtures import REPO, TempDBTest, issue
from zaxbygraph.cli import main
from zaxbygraph.query import search as query_search


class SearchRecencyBucketTests(TempDBTest):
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

    def test_recent_near_tie_breaks_into_top_five_reproducibly(self) -> None:
        # The two title hits are unambiguously stronger. Ten older reports
        # and the latest report all cite the same path in their bodies. The
        # latest differs from the older bucket by one neutral body token, so
        # the stock BM25 order leaves it behind the first five while a
        # relative recency bucket can surface it without outranking titles.
        self.src.add_issue(issue(
            1,
            title="src/cache/reconnect.py cache reconnect failure",
            body='File "src/cache/reconnect.py", line 27.',
            updated_at="2026-01-01T00:00:00Z",
        ))
        self.src.add_issue(issue(
            2,
            title="src/cache/reconnect.py cache reconnect failure",
            body='File "src/cache/reconnect.py", line 27.',
            updated_at="2026-01-02T00:00:00Z",
        ))
        for number in range(10, 20):
            self.src.add_issue(issue(
                number, title=f"Historical incident record {number}",
                body='File "src/cache/reconnect.py", line 27.',
                updated_at=f"2026-02-{number - 9:02d}T00:00:00Z",
            ))
        self.src.add_issue(issue(
            30, title="Recent incident record",
            body='File "src/cache/reconnect.py", line 27. unresolved',
            updated_at="2026-12-01T00:00:00Z",
        ))
        self.sync()

        query = "src/cache/reconnect.py"
        stock = query_search(self.conn, query, repo=REPO, limit=20)
        stock_numbers = [row["number"] for row in stock["items"]]
        self.assertIn(30, stock_numbers)
        self.assertGreaterEqual(stock_numbers.index(30), 5)

        first = self._search(query, "--intent", "report", "--match", "broad", "--limit", "5")
        second = self._search(query, "--intent", "report", "--match", "broad", "--limit", "5")
        numbers = [row["number"] for row in first["items"]]
        self.assertEqual(numbers, [row["number"] for row in second["items"]])
        self.assertIn(30, numbers)
        self.assertLess(numbers.index(30), 5)
        self.assertLess(numbers.index(1), numbers.index(30))
        self.assertLess(numbers.index(2), numbers.index(30))

    def test_equal_recency_tie_uses_stable_item_identity(self) -> None:
        for number in (42, 41):
            self.src.add_issue(issue(
                number, title="Crash in amber router", body="Same matching evidence.",
                updated_at="2026-12-01T00:00:00Z",
            ))
        self.sync()
        data = self._search("amber router", "--intent", "report", "--match", "broad")
        self.assertEqual([row["number"] for row in data["items"]], [41, 42])


if __name__ == "__main__":
    unittest.main()
