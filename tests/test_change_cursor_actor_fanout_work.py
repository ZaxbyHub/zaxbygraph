"""Actor reference fanout must be bounded before materializing the union."""
from __future__ import annotations

import unittest
from unittest.mock import patch

from change_cursor_support import ChangeCursorSupport
from fixtures import REPO
from zaxbygraph import changes
from zaxbygraph.db import connect, init_schema


class ActorFanoutWorkTests(ChangeCursorSupport, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.conn = connect(self.db)
        init_schema(self.conn)
        self.addCleanup(self.conn.close)

    def _items(self, start, stop, author):
        self.conn.executemany(
            "INSERT INTO items(id, repo, number, kind, title, state, author, raw_json) "
            "VALUES (?, ?, ?, 'issue', 'item', 'open', ?, '{}')",
            ((100_000 + n, REPO, n, author) for n in range(start, stop)),
        )

    def _measure(self):
        steps = [0]
        def progress():
            steps[0] += 1
            return 0
        self.conn.set_progress_handler(progress, 1)
        try:
            try:
                rows = list(changes._actor_refs(self.conn, "alice", REPO, 2))
            except changes.TrackerCapacity:
                rows = None  # Explicit conservative fallback is acceptable.
        finally:
            self.conn.set_progress_handler(None, 0)
        return steps[0], rows

    def test_matching_fanout_work_is_bounded_by_cap(self):
        self._items(1, 1001, "alice")
        self.conn.commit()
        self.conn.execute("BEGIN")
        first_steps, first = self._measure()
        self.conn.commit()
        self._items(1001, 2001, "alice")
        self.conn.commit()
        self.conn.execute("BEGIN")
        second_steps, second = self._measure()
        self.conn.rollback()
        for rows in (first, second):
            if rows is not None:
                self.assertEqual(len(rows), 3, "cap + 1 establishes overflow")
                self.assertEqual(len({row[0] for row in rows}), 3)
        self.assertLessEqual(
            second_steps, first_steps + 500,
            f"fanout scan grew with extra references: {first_steps} -> {second_steps} steps",
        )

    def test_duplicates_and_orphans_do_not_hide_valid_later_owner(self):
        self._items(1, 3, None)
        self.conn.executemany(
            "INSERT INTO comments(github_id, repo, number, kind, author, raw_json) "
            "VALUES (?, ?, 1, 'issue_comment', 'alice', '{}')",
            ((n, REPO) for n in range(1, 101)),
        )
        self.conn.executemany(
            "INSERT INTO edges(repo, src_type, src_id, rel, dst_type, dst_id, "
            "confidence, source) VALUES (?, 'actor', 'alice', 'commented', "
            "'item', ?, 'EXTRACTED', 'payload')",
            ((REPO, str(n)) for n in range(10_000, 10_100)),
        )
        self.conn.execute(
            "INSERT INTO edges(repo, src_type, src_id, rel, dst_type, dst_id, "
            "confidence, source) VALUES (?, 'actor', 'alice', 'commented', "
            "'item', '2', 'EXTRACTED', 'payload')", (REPO,)
        )
        self.conn.commit()
        self.conn.execute("BEGIN")
        try:
            try:
                rows = list(changes._actor_refs(self.conn, "alice", REPO, 2))
            except changes.TrackerCapacity:
                return  # A bounded conservative reset is also correct.
            self.assertEqual({row[0] for row in rows}, {1, 2})
            self.assertEqual(len(rows), 2, "duplicate references collapse to owners")
        finally:
            self.conn.rollback()


    def test_orphan_edges_consume_raw_scan_budget(self):
        self._items(1, 2, None)
        self.conn.executemany(
            "INSERT INTO edges(repo, src_type, src_id, rel, dst_type, dst_id, "
            "confidence, source) VALUES (?, 'actor', 'alice', 'commented', "
            "'item', ?, 'EXTRACTED', 'payload')",
            ((REPO, str(number)) for number in range(10_000, 10_006)),
        )
        self.conn.execute(
            "INSERT INTO edges(repo, src_type, src_id, rel, dst_type, dst_id, "
            "confidence, source) VALUES (?, 'actor', 'alice', 'commented', "
            "'item', '1', 'EXTRACTED', 'payload')", (REPO,)
        )
        self.conn.commit()
        self.conn.execute("BEGIN")
        try:
            with patch.object(changes, "_TRACKER_SCAN_ROW_BUDGET", 5):
                with self.assertRaises(changes.TrackerCapacity):
                    list(changes._actor_refs(self.conn, "alice", REPO, 2))
        finally:
            self.conn.rollback()


if __name__ == "__main__":
    unittest.main()
