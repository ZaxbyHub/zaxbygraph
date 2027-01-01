"""Boundary and compatibility tests for the CLI answers in #219."""
from contextlib import closing
import unittest

from fixtures import REPO
from test_cli_contract_gaps import cli, database
from zaxbygraph.db import connect
from zaxbygraph.query import _serialized_size, related


class ContractControls(unittest.TestCase):
    def test_open_lookahead_is_filtered_and_offset(self):
        with database() as db:
            with closing(connect(db)) as conn:
                conn.executemany(
                    "INSERT INTO labels (repo, number, name) VALUES (?, ?, 'selected')",
                    [(REPO, 1), (REPO, 3)],
                )
                conn.commit()
            args = ("open", "--kind", "issue", "--label", "selected")
            full = cli(db, *args)
            self.assertEqual({r["number"] for r in full["data"]}, {1, 3})
            first = cli(db, *args, "--limit", "1")
            self.assertEqual(first["data"], full["data"][:1])
            self.assertIs(first["truncated"], True)
            last = cli(db, *args, "--limit", "1", "--offset", "1")
            self.assertEqual(last["data"], full["data"][1:])
            self.assertIs(last["truncated"], False)
            self.assertIs(cli(db, *args, "--limit", "2")["truncated"], False)

    def test_open_limit_normalized_before_lookahead(self):
        with database() as db:
            rows = cli(db, "open")["data"]
            for value in ("-1", "0"):
                with self.subTest(value=value):
                    answer = cli(db, "open", "--limit", value)
                    self.assertEqual(answer["data"], rows[:1])
                    self.assertIs(answer["truncated"], True)
            ceiling = cli(db, "open", "--limit", str(2**63 - 1))
            self.assertEqual(ceiling["data"], rows)
            self.assertIs(ceiling["truncated"], False)

    def test_related_charges_each_distinct_edge_once(self):
        with database() as db, closing(connect(db)) as conn:
            full = related(conn, 1, depth=2, repo=REPO)
            self.assertEqual(len(full["edges"]), 3)
            self.assertEqual(len(full["nodes"]), 3)
            # The seed is free. This budget fits all three facts exactly.
            budget = sum(_serialized_size(r) for r in full["edges"] + full["nodes"][1:])
            exact = related(conn, 1, depth=2, repo=REPO, max_bytes=budget)
            self.assertIs(exact["truncated"], False)
            self.assertEqual(exact, full)
            short = related(conn, 1, depth=2, repo=REPO, max_bytes=budget - 1)
            self.assertIs(short["truncated"], True)
            self.assertEqual([r["number"] for r in short["nodes"]], [1, 2])
            self.assertNotIn(
                ("2", "3"), {(e["src_id"], e["dst_id"]) for e in short["edges"]},
            )
            self.assertEqual({r["source"] for r in short["edges"]}, {"keyword", "timeline"})

    def test_related_before_source_column(self):
        with database() as db, closing(connect(db)) as conn:
            conn.execute(
                "CREATE TEMP TABLE edges AS SELECT repo, src_type, src_id, rel,"
                " dst_type, dst_id, confidence, evidence FROM main.edges WHERE source='keyword'"
            )
            data = related(conn, 1, depth=3, repo=REPO)
            self.assertIs(data["index_stale"], True)
            self.assertIs(data["truncated"], False)
            self.assertEqual(
                [(e["src_id"], e["dst_id"]) for e in data["edges"]],
                [("1", "2"), ("2", "3")],
            )
            self.assertTrue(all("source" not in e for e in data["edges"]))
