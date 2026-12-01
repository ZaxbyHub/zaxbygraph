"""Focused regressions for issue #110's evidence-tracking core."""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_migrations import V4_SCHEMA_SQL
from zaxbygraph import change_edges, change_tracking
from zaxbygraph.change_edges import capture_edges
from zaxbygraph.db import connect, init_schema


class Issue110CoreRegressionTests(unittest.TestCase):
    def _database(self) -> tuple[tempfile.TemporaryDirectory, Path]:
        directory = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(directory.cleanup)
        return directory, Path(directory.name) / "history.db"

    def test_v4_upgrade_retains_forced_reverse_commit_lookup_index(self) -> None:
        """A genuine v4 rebuild must not discard current-schema indexes."""
        _, path = self._database()
        legacy = sqlite3.connect(path)
        try:
            legacy.executescript(V4_SCHEMA_SQL)
            legacy.execute("PRAGMA user_version = 4")
            legacy.execute(
                "INSERT INTO edges(repo, src_type, src_id, rel, dst_type, dst_id, confidence) "
                "VALUES ('acme/forgegate', 'item', '2', 'closed_by_commit', 'commit', 'abc', 'EXTRACTED')"
            )
            legacy.commit()
        finally:
            legacy.close()

        conn = connect(path)
        self.addCleanup(conn.close)
        init_schema(conn)
        indexes = {row[1] for row in conn.execute("PRAGMA index_list(edges)")}
        self.assertIn("idx_edges_repo_rel_dst", indexes)
        rows = conn.execute(
            "SELECT src_id FROM edges INDEXED BY idx_edges_repo_rel_dst "
            "WHERE repo = ? AND rel = 'closed_by_commit' "
            "AND dst_type = 'commit' AND dst_id = ? AND src_id != ?",
            ("acme/forgegate", "abc", "1"),
        ).fetchall()
        self.assertEqual([row[0] for row in rows], ["2"])

    @staticmethod
    def _steps(conn: sqlite3.Connection, action) -> int:
        steps = 0

        def progress() -> int:
            nonlocal steps
            steps += 1
            return 0

        conn.set_progress_handler(progress, 1)
        try:
            action()
        finally:
            conn.set_progress_handler(None, 0)
        return steps

    def _edge_capture_steps(self, count: int) -> int:
        _, path = self._database()
        conn = connect(path)
        self.addCleanup(conn.close)
        init_schema(conn)
        conn.executemany(
            "INSERT INTO edges(repo, src_type, src_id, rel, dst_type, dst_id, confidence, source) "
            "VALUES ('acme/scale', 'actor', 'bot', 'authored', 'item', ?, 'EXTRACTED', 'payload')",
            [(str(number),) for number in range(1, count + 1)],
        )
        conn.execute("ANALYZE edges")
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        try:
            return self._steps(conn, lambda: capture_edges(conn, "acme/scale", 9_999_999))
        finally:
            conn.rollback()

    def test_capture_edges_does_not_scan_actor_fanout_after_analyze(self) -> None:
        """Skewed stats must not turn a missing item into an actor-index scan."""
        small = self._edge_capture_steps(100)
        large = self._edge_capture_steps(1_000)
        self.assertLess(
            large,
            small * 4,
            f"capture_edges VDBE work grew from {small} to {large}",
        )

    def _destination_edge_capture_steps(self, count: int) -> int:
        _, path = self._database()
        conn = connect(path)
        self.addCleanup(conn.close)
        init_schema(conn)
        conn.executemany(
            "INSERT INTO edges(repo, src_type, src_id, rel, dst_type, dst_id, confidence, source) "
            "VALUES ('acme/scale', 'item', ?, 'touches', 'actor', 'bot', 'EXTRACTED', 'payload')",
            [(str(number),) for number in range(1, count + 1)],
        )
        conn.execute("ANALYZE edges")
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        try:
            return self._steps(conn, lambda: capture_edges(conn, "acme/scale", 9_999_999))
        finally:
            conn.rollback()

    def test_capture_edges_does_not_scan_destination_actor_fanout_after_analyze(self) -> None:
        """Skewed stats must not turn a missing item into a destination-index scan."""
        small = self._destination_edge_capture_steps(100)
        large = self._destination_edge_capture_steps(1_000)
        self.assertLess(
            large,
            small * 4,
            f"capture_edges VDBE work grew from {small} to {large}",
        )

    def test_destination_range_keeps_text_identity_and_excludes_self_edge_twice(self) -> None:
        """The range seek remains exact for text IDs and visits a self-edge once."""
        _, path = self._database()
        conn = connect(path)
        self.addCleanup(conn.close)
        init_schema(conn)
        conn.executemany(
            "INSERT INTO items(id, repo, number, kind, title, state, raw_json) "
            "VALUES (?, 'acme/identity', ?, 'issue', 'item', 'open', '{}')",
            ((2, 2), (20, 20)),
        )
        conn.executemany(
            "INSERT INTO edges(repo, src_type, src_id, rel, dst_type, dst_id, confidence, source) "
            "VALUES ('acme/identity', ?, ?, 'mentions', ?, ?, 'EXTRACTED', 'payload')",
            (
                ('actor', 'bot', 'item', '2'),
                ('actor', 'bot', 'item', '20'),
                ('item', '2', 'item', '2'),
            ),
        )
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        try:
            with patch.object(change_edges, "_hash_row", wraps=change_edges._hash_row) as hashes:
                snapshot = capture_edges(conn, "acme/identity", 2)
            self.assertEqual(hashes.call_count, 2)
            self.assertEqual(snapshot.subjects, ((2, "issue", True, ("mentions",)),))
        finally:
            conn.rollback()

    def _tracked_item_steps(self, count: int) -> int:
        _, path = self._database()
        conn = connect(path)
        self.addCleanup(conn.close)
        init_schema(conn)
        rows = [
            (number, "acme/tracking", number, "issue", f"issue {number}", "open", "{}")
            for number in range(1, count + 1)
        ]
        conn.executemany(
            "INSERT INTO items(id, repo, number, kind, title, state, raw_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        try:
            change_tracking.begin_tracking(conn)
            return self._steps(
                conn,
                lambda: [change_tracking.track_item(conn, "acme/tracking", number)
                         for number in range(1, count + 1)],
            )
        finally:
            conn.rollback()

    def test_tracking_preimage_accounting_is_linear_for_distinct_items(self) -> None:
        """The preimage byte cap is transactional state, not a repeated SUM scan."""
        small = self._tracked_item_steps(200)
        large = self._tracked_item_steps(800)
        self.assertLess(
            large,
            small * 5,
            f"track_item VDBE work grew from {small} to {large}",
        )


if __name__ == "__main__":
    unittest.main()
