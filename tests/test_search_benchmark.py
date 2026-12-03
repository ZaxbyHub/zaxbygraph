import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from benchmark_search_heldout import _candidate_rows, _rank_metrics, _validate_cases


class SearchBenchmarkTests(unittest.TestCase):
    def test_manifest_canonicalizes_repo_and_accepts_negative_control(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "cases.json"
            path.write_text(json.dumps({"cases": [{
                "repo": "ZaxbyHub/ZaxbyGraph", "period": "early", "family": "no-match",
                "query": "claimlesslyabsent", "relevant": [],
            }]}), encoding="utf-8")
            case = _validate_cases(path)[0]
        self.assertEqual(case["repo"], "zaxbyhub/zaxbygraph")
        self.assertTrue(_rank_metrics(case, [], 5)["no_match_correct"])
        self.assertFalse(_rank_metrics(case, [{"number": 1}], 5)["no_match_correct"])

    def test_lexical_hydration_bounds_child_materialization(self):
        with sqlite3.connect(":memory:") as conn:
            conn.row_factory = sqlite3.Row
            conn.executescript("""
                CREATE TABLE items(repo, number, kind, title, body, state, updated_at, html_url);
                CREATE TABLE comments(pk INTEGER PRIMARY KEY, repo, number, body);
                CREATE TABLE reviews(id INTEGER PRIMARY KEY, repo, number, body);
                INSERT INTO items VALUES ('a/b', 1, 'issue', 'title', '', 'open', '', '');
            """)
            conn.executemany("INSERT INTO comments VALUES (?, 'a/b', 1, ?)",
                             [(i, "x" * 20000) for i in range(100)])
            row = _candidate_rows(conn, "a/b", [1])[0]
        self.assertLess(len(row["_child_text"]), 100)
        self.assertLess(len(row["_child_text"][0]), 20000)
