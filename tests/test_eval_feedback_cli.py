import io
import json
import sqlite3
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from test_migrations import V4_SCHEMA_SQL
from zaxbygraph import cli, evaluate


class EvalFeedbackCliTests(unittest.TestCase):
    def _run(self, *args):
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(io.StringIO()):
            result = cli.main(["eval", *args, "--format", "json"])
        return result, json.loads(output.getvalue())

    def test_triage_only_flags_refuse_before_store_open(self):
        for flag in (("--sample", "1"), ("--pair-replay",)):
            with self.subTest(flag=flag):
                with patch.object(cli, "_open_for_read") as opened:
                    opened.side_effect = AssertionError("invalid mode opened the store")
                    status, result = self._run("similar", *flag, "--max-age", "0")
                opened.assert_not_called()
                self.assertEqual(status, 2)
                self.assertEqual(result["error"]["code"], "bad_request")

    def test_coded_refusal_preserves_details_and_null_data(self):
        payload = {"pair_replay": {"identity_diff": {"forward": ["case"]}}}
        conn = Mock()
        with (
            patch.object(cli, "_open_for_read", return_value=(conn, "acme/repo", None)),
            patch.object(cli, "_eval_query", side_effect=evaluate.PairReplayDivergenceError("drift", payload)),
        ):
            status, result = self._run("triage", "--pair-replay")
        self.assertEqual(status, 2)
        self.assertIsNone(result["data"])
        self.assertEqual(result["error"]["code"], "pair_replay_divergence")
        self.assertEqual(result["error"]["details"], payload)
        conn.close.assert_called_once_with()


    def test_v4_similar_preserves_no_ground_truth(self):
        with TemporaryDirectory() as root:
            db_path = Path(root) / "legacy.db"
            conn = sqlite3.connect(db_path)
            try:
                conn.executescript(V4_SCHEMA_SQL)
                conn.execute("PRAGMA user_version = 4")
                conn.execute(
                    "INSERT INTO items(id, repo, number, kind, title, state, raw_json)"
                    " VALUES (1, 'acme/repo', 1, 'issue', 'A lone issue', 'open', '{}')"
                )
                conn.execute("INSERT INTO sync_state(repo) VALUES (?)", ("acme/repo",))
                conn.commit()
            finally:
                conn.close()
            status, result = self._run("similar", "--db", str(db_path), "--repo", "acme/repo")
            triage_status, triage = self._run("triage", "--db", str(db_path), "--repo", "acme/repo")
        self.assertEqual(status, 2)
        self.assertEqual(result["error"]["code"], "no_ground_truth")
        self.assertEqual(triage_status, 2)
        self.assertEqual(triage["error"]["code"], "no_ground_truth")
        provenance = triage["error"]["details"]["attribution"]["truth_controls"]["fix_pr_provenance"]
        self.assertFalse(provenance["available"])
        self.assertEqual(provenance["reason"], "store_missing_edge_source")
