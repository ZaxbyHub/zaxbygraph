"""Acceptance checks for restore, isolation, retention, and filtered scans.

These tests deliberately exercise the proposed change-feed contract through
the CLI, while using the existing SQLite and snapshot fixtures only for the
scenarios that need a real store or restore.
"""

from __future__ import annotations

import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch

from change_cursor_support import ChangeCursorSupport, NumberedSource  # noqa: E402
from fixtures import REPO, issue, ts  # noqa: E402
from test_snapshot import _bare  # noqa: E402
from zaxbygraph.db import connect, init_schema  # noqa: E402
from zaxbygraph.query import search  # noqa: E402
from zaxbygraph.snapshot import pull, publish  # noqa: E402
from zaxbygraph.sync import sync_repo  # noqa: E402


class ChangeCursorStorageTests(ChangeCursorSupport, unittest.TestCase):
    def test_snapshot_restore_replaces_history_and_resets_old_cursor(self) -> None:
        source = self._seed()
        bare = _bare(Path(self._td.name), "restore.git")
        publish(self.db, str(bare), publisher="issue-110-test")

        source.issues[1]["title"] = "advanced corpus"
        source.issues[1]["body"] = "from newer local state"
        source.issues[1]["updated_at"] = ts(900)
        self._sync_numbers(source, 1)
        old_cursor = self._head()

        pull(self.db, str(bare), force=True)
        code, reset, err = self._changes(old_cursor)
        self.assertNotEqual(code, 0, err)
        self.assertEqual(reset.get("error", {}).get("code"), "reset_required")
        code, restored, err = self._changes()
        self.assertEqual(code, 0, err)
        self.assertEqual(self._data(restored)["events"], [])
        restored_conn = connect(self.db)
        try:
            restored_row = restored_conn.execute(
                "SELECT title FROM items WHERE repo = ? AND number = 1", (REPO,)
            ).fetchone()
        finally:
            restored_conn.close()
        self.assertEqual(restored_row["title"], "issue 1")
        restored_conn = connect(self.db)
        try:
            hits = search(restored_conn, "issue", repo=REPO)["items"]
        finally:
            restored_conn.close()
        self.assertEqual([item["number"] for item in hits], [1])

    def test_reader_keeps_snapshot_while_writer_commits(self) -> None:
        source = self._seed()
        cursor = self._head()

        reader = connect(self.db)
        self.addCleanup(reader.close)
        reader.execute("BEGIN")
        before = reader.execute(
            "SELECT title FROM items WHERE repo = ? AND number = 1", (REPO,)
        ).fetchone()["title"]

        source.issues[1]["title"] = "writer committed"
        source.issues[1]["updated_at"] = ts(900)
        self._sync_numbers(source, 1)

        during = reader.execute(
            "SELECT title FROM items WHERE repo = ? AND number = 1", (REPO,)
        ).fetchone()["title"]
        self.assertEqual(during, before)
        reader.commit()
        after = reader.execute(
            "SELECT title FROM items WHERE repo = ? AND number = 1", (REPO,)
        ).fetchone()["title"]
        self.assertEqual(after, "writer committed")

        code, changed, err = self._changes(cursor)
        self.assertEqual(code, 0, err)
        events = self._data(changed)["events"]
        self.assertEqual(len(events), 1)
        self._assert_compact_event(events[0])
        self.assertEqual(events[0]["number"], 1)
        self.assertTrue(events[0]["facets"])
        query_conn = connect(self.db)
        try:
            self.assertEqual(
                [item["number"] for item in search(
                    query_conn, "writer committed", repo=REPO
                )["items"]],
                [1],
            )
        finally:
            query_conn.close()

    def test_retention_bounds_feed_and_database_growth(self) -> None:
        with patch.dict(os.environ, {"ZAXBYGRAPH_CHANGE_RETENTION": "4"}):
            source = self._seed()
            cursor = self._head()
            conn = connect(self.db)
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                initial_pages = conn.execute("PRAGMA page_count").fetchone()[0]
            finally:
                conn.close()
            for revision in range(1, 57):
                source.issues[1]["title"] = f"revision {revision}"
                source.issues[1]["updated_at"] = ts(1000 + revision)
                self._sync_numbers(source, 1)

            code, expired, err = self._changes(cursor, limit=1000)
            self.assertNotEqual(code, 0, err)
            self.assertEqual(expired.get("error", {}).get("code"), "reset_required")

            retained_cursor = self._head()
            for revision in range(57, 61):
                source.issues[1]["title"] = f"revision {revision}"
                source.issues[1]["updated_at"] = ts(1000 + revision)
                self._sync_numbers(source, 1)

            conn = connect(self.db)
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                final_pages = conn.execute("PRAGMA page_count").fetchone()[0]
            finally:
                conn.close()
            code, retained, err = self._changes(retained_cursor, limit=1000)
            self.assertEqual(code, 0, err)
            events = self._data(retained)["events"]
            self.assertEqual(len(events), 4)
            for event in events:
                self._assert_compact_event(event)
            self.assertLessEqual(final_pages, initial_pages + 64)

    def test_filtered_pagination_advances_past_nonmatching_events(self) -> None:
        source = self._seed((1, 2, 3))
        cursor = self._head()
        for number in (1, 2, 3):
            source.issues[number]["title"] = f"changed {number}"
            source.issues[number]["updated_at"] = ts(100 + number)
            self._sync_numbers(source, number)

        code, page, err = self._changes(cursor, limit=1, item=3)
        self.assertEqual(code, 0, err)
        page_data = self._data(page)
        self.assertEqual(len(page_data["events"]), 1)
        self.assertEqual(page_data["events"][0]["number"], 3)
        self._assert_compact_event(page_data["events"][0])
        self.assertIn("scanned", page_data)
        self.assertIn("scan_limited", page_data)
        self.assertIn("has_more", page_data)
        progressed = page_data["next_cursor"]
        self.assertNotEqual(progressed, cursor)

        code, exhausted, err = self._changes(progressed, limit=1, item=3)
        self.assertEqual(code, 0, err)
        exhausted_data = self._data(exhausted)
        self.assertEqual(exhausted_data["events"], [])
        self.assertEqual(exhausted_data["next_cursor"], progressed)

    def test_filtered_scan_budget_exhaustion_is_resumable(self) -> None:
        source = self._seed(tuple(range(1, 9)))
        cursor = self._head()
        for number in range(1, 9):
            source.issues[number]["title"] = f"changed {number}"
            source.issues[number]["updated_at"] = ts(100 + number)
            self._sync_numbers(source, number)

        seen: list[dict] = []
        page_cursor = cursor
        for page_index in range(8):
            code, page, err = self._changes(
                page_cursor, limit=1, scan_budget=3, item=8
            )
            self.assertEqual(code, 0, err)
            data = self._data(page)
            self.assertLessEqual(data["scanned"], 3)
            if not seen and not data["events"]:
                self.assertEqual(data["events"], [])
                self.assertTrue(data["scan_limited"])
                self.assertTrue(data["has_more"])
                self.assertNotEqual(data["next_cursor"], page_cursor)
            seen.extend(data["events"])
            next_cursor = data["next_cursor"]
            if seen:
                break
            self.assertNotEqual(next_cursor, page_cursor)
            page_cursor = next_cursor

        self.assertTrue(seen, "scan budget must eventually reach the target")
        code, exhausted, err = self._changes(
            self._data(page)["next_cursor"], limit=1, scan_budget=3, item=8
        )
        self.assertEqual(code, 0, err)
        exhausted_data = self._data(exhausted)
        if exhausted_data["events"]:
            # The target may be the final scanned row; one more page observes
            # the true head and must distinguish completion from scan limiting.
            code, exhausted, err = self._changes(
                exhausted_data["next_cursor"], limit=1, scan_budget=3, item=8
            )
            self.assertEqual(code, 0, err)
            exhausted_data = self._data(exhausted)
        self.assertEqual(exhausted_data["events"], [])
        self.assertFalse(exhausted_data["scan_limited"])
        self.assertFalse(exhausted_data["has_more"])

        self.assertEqual([event["number"] for event in seen], [8])
        self._assert_compact_event(seen[0])

    def test_large_content_does_not_expand_event_payload(self) -> None:
        source = self._seed()
        cursor = self._head()
        source.issues[1]["body"] = "large evidence " * 10_000
        source.issues[1]["title"] = "large-content update"
        source.issues[1]["updated_at"] = ts(900)
        self._sync_numbers(source, 1)
        code, changed, err = self._changes(cursor)
        self.assertEqual(code, 0, err)
        events = self._data(changed)["events"]
        self.assertEqual(len(events), 1)
        self._assert_compact_event(events[0])
        self.assertEqual(events[0]["number"], 1)
        self.assertNotIn("large-content update", json.dumps(events[0], sort_keys=True))
        item_conn = connect(self.db)
        try:
            item_row = item_conn.execute(
                "SELECT title, state FROM items WHERE repo = ? AND number = 1",
                (REPO,),
            ).fetchone()
        finally:
            item_conn.close()
        self.assertEqual(item_row["title"], "large-content update")
        self.assertEqual(item_row["state"], "open")

    def test_large_candidate_net_noop_does_not_reset_cursor(self) -> None:
        source = NumberedSource()
        source.add_issue(
            issue(
                1,
                title="large stable item",
                body="stable evidence " * 10_000,
                updated_at=ts(10),
            )
        )
        conn = connect(self.db)
        try:
            init_schema(conn)
            sync_repo(conn, source, REPO)
        finally:
            conn.close()
        cursor = self._head()

        self._sync_numbers(source, 1)
        code, replay, err = self._changes(cursor)
        self.assertEqual(code, 0, err)
        replay_data = self._data(replay)
        self.assertEqual(replay_data["events"], [])
        self.assertEqual(replay_data["next_cursor"], cursor)

    def test_large_net_identical_edge_fanout_does_not_reset_cursor(self) -> None:
        fanout = 96
        source = NumberedSource()
        references = " ".join(f"#{number}" for number in range(2, fanout + 1))
        for number in range(1, fanout + 1):
            source.add_issue(
                issue(
                    number,
                    title=f"fanout item {number}",
                    body=(f"references {references}" if number == 1 else ""),
                    updated_at=ts(number * 10),
                )
            )
        conn = connect(self.db)
        try:
            init_schema(conn)
            sync_repo(conn, source, REPO)
        finally:
            conn.close()
        # The first pass cannot derive issue 1's references until the target
        # items exist; this targeted refresh creates the large edge set.
        self._sync_numbers(source, 1)
        conn = connect(self.db)
        try:
            edge_count = conn.execute(
                "SELECT COUNT(*) FROM edges WHERE repo = ? AND src_type = 'item' "
                "AND src_id = '1' AND rel = 'mentions'",
                (REPO,),
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertGreaterEqual(edge_count, fanout - 1)
        cursor = self._head()

        with patch.dict(
            os.environ, {"ZAXBYGRAPH_CHANGE_ENDPOINT_FANOUT_CAP": "32"}
        ):
            self._sync_numbers(source, 1)
            code, replay, err = self._changes(cursor)
        self.assertEqual(code, 0, err)
        replay_data = self._data(replay)
        self.assertEqual(replay_data["events"], [])
        self.assertEqual(replay_data["next_cursor"], cursor)

    def test_changed_large_edge_fanout_requires_reset(self) -> None:
        fanout = 96
        source = NumberedSource()
        references = " ".join(f"#{number}" for number in range(2, fanout + 1))
        for number in range(1, fanout + 1):
            source.add_issue(
                issue(
                    number,
                    title=f"fanout item {number}",
                    body=(f"references {references}" if number == 1 else ""),
                    updated_at=ts(number * 10),
                )
            )
        conn = connect(self.db)
        try:
            init_schema(conn)
            sync_repo(conn, source, REPO)
        finally:
            conn.close()
        self._sync_numbers(source, 1)
        cursor = self._head()

        # One edge is removed, but the candidate still exceeds the configured
        # endpoint fanout cap. A changed oversized candidate must reset rather
        # than silently emit an incomplete incremental event.
        source.issues[1]["body"] = "references " + " ".join(
            f"#{number}" for number in range(2, fanout)
        )
        source.issues[1]["updated_at"] = ts(1000)
        with patch.dict(
            os.environ, {"ZAXBYGRAPH_CHANGE_ENDPOINT_FANOUT_CAP": "32"}
        ):
            self._sync_numbers(source, 1)
            code, changed, err = self._changes(cursor)
        self.assertNotEqual(code, 0, err)
        self.assertEqual(changed.get("error", {}).get("code"), "reset_required")


if __name__ == "__main__":
    raise SystemExit(unittest.main())
