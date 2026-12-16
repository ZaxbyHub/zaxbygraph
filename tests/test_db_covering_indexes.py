from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from fixtures import REPO
from test_db_first_transaction import _measure
from test_migrations import V1_SCHEMA_SQL
from zaxbygraph.db import connect, init_schema


_EDGES_INDEX = "idx_edges_item_relation_cover"
_FILES_INDEX = "idx_pr_files_repo_path_cover"
_INDEX_DEFINITIONS = {
    _EDGES_INDEX: (
        f"CREATE INDEX {_EDGES_INDEX} ON edges(repo, rel, src_type, dst_type, src_id, dst_id)"
        " WHERE src_type = 'item' AND dst_type = 'item'"
    ),
    _FILES_INDEX: f"CREATE INDEX {_FILES_INDEX} ON pr_files(repo, path)",
}
_EDGE_QUERY = (
    "SELECT src_id, dst_id FROM edges WHERE repo = ? AND rel = 'linked_pr'"
    " AND src_type = 'item' AND dst_type = 'item'"
)
_PATH_QUERY = "SELECT DISTINCT path FROM pr_files WHERE repo = ?"


def _index_names(conn, table):
    return {row[1] for row in conn.execute(f"PRAGMA index_list({table})")}


class CoveringIndexTests(unittest.TestCase):
    def test_writable_open_keeps_both_covering_indexes_and_existing_pins(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy), tempfile.TemporaryDirectory() as tmp:
                db = Path(tmp) / "history.db"
                if legacy:
                    with closing(sqlite3.connect(db)) as fixture:
                        fixture.executescript(V1_SCHEMA_SQL)
                for _ in range(2):
                    with closing(connect(db)) as conn:
                        init_schema(conn)
                        self.assertLessEqual(
                            {"idx_edges_src", "idx_edges_dst", "idx_edges_rel", "idx_edges_repo_rel_dst",
                             _EDGES_INDEX},
                            _index_names(conn, "edges"),
                        )
                        self.assertLessEqual(
                            {"idx_pr_files_path", _FILES_INDEX}, _index_names(conn, "pr_files")
                        )
                        for name, definition in _INDEX_DEFINITIONS.items():
                            row = conn.execute(
                                "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = ?",
                                (name,),
                            ).fetchone()
                            actual = " ".join(row[0].split()).replace("CREATE INDEX IF NOT EXISTS", "CREATE INDEX", 1)
                            self.assertEqual(actual, definition)

    def test_measured_covering_plans_preserve_results(self):
        with closing(sqlite3.connect(":memory:")) as conn:
            conn.row_factory = sqlite3.Row
            init_schema(conn)
            conn.execute(f"DROP INDEX IF EXISTS {_EDGES_INDEX}")
            conn.execute(f"DROP INDEX IF EXISTS {_FILES_INDEX}")
            conn.executemany(
                "INSERT INTO edges(repo, src_type, src_id, rel, dst_type, dst_id, confidence, source)"
                " VALUES (?, 'item', ?, ?, 'item', '2', 'EXTRACTED', ?)",
                ((REPO, str(i), "linked_pr", "link") if i % 20 == 0
                 else (REPO, str(i), "mentions", "keyword") for i in range(1, 10_001)),
            )
            conn.executemany(
                "INSERT INTO pr_files(repo, number, path, status, additions, deletions, changes)"
                " VALUES (?, ?, ?, 'modified', 1, 0, 1)",
                ((REPO, i, f"src/module_{i % 100}.py") for i in range(1, 10_001)),
            )
            before_edges, _, edge_before = _measure(conn, _EDGE_QUERY, (REPO,))
            before_paths, _, path_before = _measure(conn, _PATH_QUERY, (REPO,))
            for definition in _INDEX_DEFINITIONS.values():
                conn.execute(definition)
            after_edges, _, edge_after = _measure(conn, _EDGE_QUERY, (REPO,))
            after_paths, _, path_after = _measure(conn, _PATH_QUERY, (REPO,))
            self.assertEqual(sorted(before_edges), sorted(after_edges))
            self.assertEqual(sorted(before_paths), sorted(after_paths))
            self.assertEqual(len(after_edges), 500)
            self.assertEqual(len(after_paths), 100)
            self.assertTrue(any("USE TEMP B-TREE FOR DISTINCT" in detail
                                for detail in path_before["plan"]))
            self.assertFalse(any("USE TEMP B-TREE FOR DISTINCT" in detail
                                 for detail in path_after["plan"]))
            for name, before, after in (
                (_EDGES_INDEX, edge_before, edge_after),
                (_FILES_INDEX, path_before, path_after),
            ):
                self.assertTrue(any(f"COVERING INDEX {name}" in detail for detail in after["plan"]))
                self.assertLess(after["vm_steps"], before["vm_steps"])
            print(json.dumps({
                "edge": {"before": edge_before, "after": edge_after},
                "path": {"before": path_before, "after": path_after},
            }, sort_keys=True))
