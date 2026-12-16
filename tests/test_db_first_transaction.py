from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from time import perf_counter_ns
from unittest.mock import patch

from fixtures import REPO, issue, pr_file, pull
from test_migrations import V1_SCHEMA_SQL
from zaxbygraph.db import CURRENT_USER_VERSION, connect, init_schema
from zaxbygraph.store import ingest_item, insert_edge


_BRANCH_LOOKUP = (
    "SELECT number, head_ref FROM items INDEXED BY idx_items_repo_branch"
    " WHERE repo = ? AND kind = 'pr' AND branch_token = ? AND number != ?"
)
_OUTBOUND_DELETE = (
    "DELETE FROM edges WHERE repo = ? AND src_type = 'item' AND src_id = ? "
    "AND source NOT IN ('timeline', 'closing_ref', 'link')"
)


def _measure(conn, sql, args):
    plan = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql, args)]
    steps = 0

    def tick():
        nonlocal steps
        steps += 1
        return 0

    conn.set_progress_handler(tick, 1)
    started = perf_counter_ns()
    try:
        cursor = conn.execute(sql, args)
        rows = [tuple(row) for row in cursor.fetchall()]
        changed = cursor.rowcount
    finally:
        elapsed = perf_counter_ns() - started
        conn.set_progress_handler(None, 0)
    return rows, changed, {"plan": plan, "vm_steps": steps, "elapsed_ns": elapsed}


def _measure_insert(conn):
    steps = 0

    def tick():
        nonlocal steps
        steps += 1
        return 0

    conn.set_progress_handler(tick, 1)
    started = perf_counter_ns()
    try:
        insert_edge(conn, REPO, ("item", "12", "mentions", "item", "3", "body", "keyword"))
    finally:
        elapsed = perf_counter_ns() - started
        conn.set_progress_handler(None, 0)
    return {"vm_steps": steps, "elapsed_ns": elapsed}


class FirstTransactionTests(unittest.TestCase):
    def test_v1_first_merged_pr_write_preserves_inbound_evidence(self):
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / "history.db"
            source = issue(5, body="See #12 for the implementation")
            with closing(sqlite3.connect(path)) as legacy, legacy:
                legacy.executescript(V1_SCHEMA_SQL)
                legacy.execute(
                    "INSERT INTO items(id, repo, number, kind, title, body, state, updated_at, raw_json)"
                    " VALUES (?, ?, 5, 'issue', ?, ?, 'open', ?, ?)",
                    (source["id"], REPO, source["title"], source["body"],
                     source["updated_at"], json.dumps(source)),
                )
                legacy.execute(
                    "INSERT INTO edges(repo, src_type, src_id, rel, dst_type, dst_id, confidence, evidence)"
                    " VALUES (?, 'item', '5', 'mentions', 'item', '12', 'EXTRACTED', 'body')",
                    (REPO,),
                )

            inbound_sql = (
                "SELECT id, evidence, source, confidence FROM edges"
                " WHERE repo = ? AND src_type = 'item' AND src_id = '5'"
                " AND rel = 'mentions' AND dst_type = 'item' AND dst_id = '12'"
            )
            with closing(connect(path)) as conn:
                init_schema(conn)
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], CURRENT_USER_VERSION)
                before = [tuple(row) for row in conn.execute(inbound_sql, (REPO,))]
                self.assertEqual(len(before), 1)
                self.assertTrue(before[0][1])
                listing = issue(12, state="closed", kind="pr")
                details = pull(12, merged=True)
                with conn, patch("sqlite3.connect", side_effect=AssertionError("reopened store")):
                    conn.execute("BEGIN IMMEDIATE")
                    ingest_item(
                        conn, REPO, listing, pull_raw=details, issue_comments=[],
                        review_comments=[], reviews=[], files=[pr_file("src/demo.py")],
                        include_patches=False,
                    )
                item = conn.execute(
                    "SELECT id, kind, merged_at, merge_commit FROM items WHERE repo = ? AND number = 12",
                    (REPO,),
                ).fetchone()
                self.assertEqual(tuple(item), (listing["id"], "pr", details["merged_at"], "abc"))
                self.assertEqual([tuple(row) for row in conn.execute(inbound_sql, (REPO,))], before)
                self.assertEqual(conn.execute(
                    "SELECT dst_id FROM edges WHERE repo = ? AND src_id = '12' AND rel = 'touches'",
                    (REPO,),
                ).fetchone()[0], "src/demo.py")

    def test_branch_lookup_and_outbound_delete_at_two_scales(self):
        measurements = []
        for size in (1_000, 10_000):
            with self.subTest(size=size), closing(sqlite3.connect(":memory:")) as conn:
                conn.row_factory = sqlite3.Row
                init_schema(conn)
                conn.executemany(
                    "INSERT INTO items(id, repo, number, kind, title, state, updated_at,"
                    " raw_json, head_ref, branch_token)"
                    " VALUES (?, ?, ?, 'pr', 'fixture', 'closed', '2026-01-01', '{}', ?, ?)",
                    ((i, REPO, i, f"feat/{i}", str(i)) for i in range(1, size + 1)),
                )
                conn.executemany(
                    "INSERT INTO edges(repo, src_type, src_id, rel, dst_type, dst_id, confidence, source)"
                    " VALUES (?, 'item', ?, 'mentions', 'item', '2', 'EXTRACTED', 'keyword')",
                    ((REPO, str(i)) for i in range(1, size + 1)),
                )
                rows, _, branch = _measure(conn, _BRANCH_LOOKUP, (REPO, "12", 2))
                self.assertEqual(rows, [(12, "feat/12")])
                _, changes, outbound = _measure(conn, _OUTBOUND_DELETE, (REPO, "12"))
                self.assertEqual(changes, 1)
                self.assertEqual(conn.execute("SELECT count(*) FROM edges").fetchone()[0], size - 1)
                for metric in (branch, outbound):
                    self.assertTrue(any("SEARCH" in detail for detail in metric["plan"]))
                    self.assertGreater(metric["vm_steps"], 0)
                insertion = _measure_insert(conn)
                self.assertGreater(insertion["vm_steps"], 0)
                self.assertEqual(conn.execute("SELECT count(*) FROM edges").fetchone()[0], size)
                measurements.append({
                    "rows": size, "branch_lookup": branch,
                    "outbound_delete": outbound, "edge_insert": insertion,
                })
        print(json.dumps({
            "python": sys.version.split()[0],
            "sqlite": sqlite3.sqlite_version,
            "measurements": measurements,
        }, sort_keys=True))
