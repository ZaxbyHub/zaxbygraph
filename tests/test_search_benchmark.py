import json
import sqlite3
import tempfile
from contextlib import closing
import unittest
from pathlib import Path

from benchmark_search_heldout import (
    _candidate_rows, _closing_neighbors, _open_readonly, _rank_metrics, _validate_cases, main,
)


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
        with closing(sqlite3.connect(":memory:")) as conn:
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

    def test_closure_fanout_is_bounded(self):
        with closing(sqlite3.connect(":memory:")) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("CREATE TABLE edges(repo,src_id,dst_id,rel,confidence,source,src_type,dst_type)")
            conn.executemany(
                "INSERT INTO edges VALUES('a/b','1',?,'closes','EXTRACTED','timeline','item','item')",
                [(str(n),) for n in range(2, 302)],
            )
            self.assertEqual(len(_closing_neighbors(conn, "a/b", [1])[1]), 200)

    def test_open_readonly_pins_snapshot_across_concurrent_commit(self):

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "history.db"
            with closing(sqlite3.connect(path)) as writer:
                writer.execute("PRAGMA journal_mode=WAL")
                writer.execute("CREATE TABLE versions(n)")
                writer.execute("INSERT INTO versions VALUES(1)")
                writer.commit()
                with closing(_open_readonly(path)) as reader:
                    writer.execute("UPDATE versions SET n=2")
                    writer.commit()
                    self.assertEqual(reader.execute("SELECT n FROM versions").fetchone()[0], 1)

    def test_negative_and_mixed_case_run_has_stable_id_and_ascii_output(self):
        import io
        from contextlib import closing, redirect_stdout
        from unittest.mock import patch
        from zaxbygraph.db import connect, init_schema

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path = root / "a" / "b" / "history.db"
            path.parent.mkdir(parents=True)
            with closing(connect(path)) as conn:
                init_schema(conn)
            manifest = root / "cases.json"
            manifest.write_text(json.dumps({"cases": [{
                "id": "negative-1", "repo": "A/B", "period": "early",
                "family": "no-match", "query": "nonexistent \U0001f642", "relevant": [],
            }]}), encoding="utf-8")
            output = io.BytesIO()
            with io.TextIOWrapper(output, encoding="ascii") as stdout:
                with redirect_stdout(stdout), patch(
                    "benchmark_search_heldout.search", return_value={"items": []}
                ) as search:
                    self.assertEqual(main(["--cases", str(manifest), "--cache-root", str(root),
                                           "--repeats", "1", "--bootstrap-samples", "100"]), 0)
                stdout.flush()
                result = json.loads(output.getvalue())
            self.assertEqual(result["cases"][0]["manifest_id"], "negative-1")
            self.assertTrue(all(call.kwargs["repo"] == "a/b" for call in search.call_args_list))
            self.assertTrue(all(v["correct"] == 1 for v in result["no_match_controls"].values()))

            manifest.write_text(json.dumps({"cases": [{
                "repo": "../b", "period": "early", "family": "no-match",
                "query": "nonexistent", "relevant": [],
            }]}), encoding="utf-8")
            with self.assertRaises(ValueError):
                _validate_cases(manifest)
