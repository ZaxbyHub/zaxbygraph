"""Additional red-first acceptance checks for issue #110."""

from __future__ import annotations

import os
import sqlite3
import unittest
from pathlib import Path
from unittest.mock import patch

from change_cursor_support import ChangeCursorSupport, NumberedSource  # noqa: E402
from fixtures import (  # noqa: E402
    REPO,
    DeletingSource,
    FakeGitHubSource,
    PagedFailureSource,
    issue,
    ts,
)
from test_migrations import V1_SCHEMA_SQL  # noqa: E402
from zaxbygraph.db import connect, init_schema  # noqa: E402
from zaxbygraph.query import search  # noqa: E402
from zaxbygraph.sync import SyncError, sync_repo  # noqa: E402


class ChangeCursorExtendedTests(ChangeCursorSupport, unittest.TestCase):
    def test_change_cursor_isolated_by_repository(self) -> None:
        source_a = self._seed((1,))
        source_b = type(source_a)()
        source_b.add_issue(issue(9, title="other repo", updated_at=ts(10)))
        conn = connect(self.db)
        init_schema(conn)
        sync_repo(conn, source_b, "acme/other")
        conn.close()
        cursor_a = self._head(repo=REPO)
        source_b.issues[9]["title"] = "other repo changed"
        source_b.issues[9]["updated_at"] = ts(900)
        self._sync_numbers(source_b, 9, repo="acme/other")
        code, unchanged_a, err = self._changes(cursor_a, repo=REPO)
        self.assertEqual(code, 0, err)
        self.assertEqual(self._data(unchanged_a)["events"], [])
        source_a.issues[1]["title"] = "primary repo changed"
        source_a.issues[1]["updated_at"] = ts(901)
        self._sync_numbers(source_a, 1, repo=REPO)
        code, changed_a, err = self._changes(cursor_a, repo=REPO)
        self.assertEqual(code, 0, err)
        self.assertEqual({event["number"] for event in self._data(changed_a)["events"]}, {1})

    def test_shared_actor_mutation_fans_out_to_all_referencing_items(self) -> None:
        source = self._seed((1, 2))
        cursor = self._head()
        source.issues[1]["user"]["html_url"] = "https://github.com/alice/profile-v2"
        source.issues[1]["updated_at"] = ts(900)
        self._sync_numbers(source, 1)
        code, changed, err = self._changes(cursor)
        self.assertEqual(code, 0, err)
        events = self._data(changed)["events"]
        self.assertEqual({event["number"] for event in events}, {1, 2})
        for event in events:
            self._assert_compact_event(event)
        shared_event = next(event for event in events if event["number"] == 2)
        facets = str(shared_event["facets"]).lower()
        self.assertTrue(
            any(term in facets for term in ("actor", "author", "authored")),
            facets,
        )

    def test_cursor_from_another_store_requires_reset(self) -> None:
        self._seed((1,))
        other_db = Path(self._td.name) / "clone.db"
        source_conn = connect(self.db)
        clone_conn = connect(other_db)
        try:
            source_conn.backup(clone_conn)
        finally:
            clone_conn.close()
            source_conn.close()
        common_cursor = self._head(db=other_db)
        code, clone_before, err = self._changes(common_cursor, db=other_db)
        self.assertEqual(code, 0, err)
        self.assertEqual(self._data(clone_before)["events"], [])
        code, original_before, err = self._changes(common_cursor, db=self.db)
        self.assertEqual(code, 0, err)
        self.assertEqual(self._data(original_before)["events"], [])
        divergent_source = NumberedSource()
        divergent_source.add_issue(issue(1, title="divergent clone", updated_at=ts(100)))
        clone_conn = connect(other_db)
        try:
            sync_repo(clone_conn, divergent_source, REPO, numbers=[1])
        finally:
            clone_conn.close()
        original_source = NumberedSource()
        original_source.add_issue(issue(1, title="original branch", updated_at=ts(101)))
        source_conn = connect(self.db)
        try:
            sync_repo(source_conn, original_source, REPO, numbers=[1])
        finally:
            source_conn.close()
        cursor = self._head(db=other_db)
        code, reset, _ = self._changes(cursor, db=self.db)
        self.assertNotEqual(code, 0)
        self.assertEqual(reset.get("error", {}).get("code"), "reset_required")

    def test_retained_cursor_expiry_requires_reset(self) -> None:
        source = self._seed()
        cursor = self._head()
        source.issues[1]["title"] = "before compaction"
        source.issues[1]["updated_at"] = ts(100)
        self._sync_numbers(source, 1)
        with patch.dict(os.environ, {"ZAXBYGRAPH_CHANGE_RETENTION": "1"}):
            for offset in (200, 300):
                source.issues[1]["title"] = f"retained {offset}"
                source.issues[1]["updated_at"] = ts(offset)
                self._sync_numbers(source, 1)
            code, reset, _ = self._changes(cursor, limit=1)
        self.assertNotEqual(code, 0)
        self.assertEqual(reset.get("error", {}).get("code"), "reset_required")

    def test_incomplete_listing_keeps_events_and_reports_coverage(self) -> None:
        conn = connect(self.db)
        init_schema(conn)
        sync_repo(conn, FakeGitHubSource(), REPO)
        conn.close()
        cursor = self._head()
        conn = connect(self.db)
        source = PagedFailureSource(
            [[issue(1, title="delivered page", updated_at=ts(10))]]
        )
        with self.assertRaises(SyncError):
            sync_repo(conn, source, REPO)
        conn.close()
        code, payload, err = self._changes(cursor)
        self.assertEqual(code, 0, err)
        self.assertFalse(payload.get("freshness", {}).get("complete", True))
        events = self._data(payload)["events"]
        self.assertEqual({event["number"] for event in events}, {1})
        self._assert_compact_event(events[0])

    def test_item_filter_returns_only_requested_events(self) -> None:
        source = self._seed((1, 2))
        cursor = self._head()
        for number in (1, 2):
            source.issues[number]["title"] = f"filtered change {number}"
            source.issues[number]["updated_at"] = ts(900 + number)
            self._sync_numbers(source, number)
        code, filtered, err = self._changes(cursor, item=1)
        self.assertEqual(code, 0, err)
        events = self._data(filtered)["events"]
        self.assertEqual({event["number"] for event in events}, {1})
        for event in events:
            self._assert_compact_event(event)

    def test_deleted_then_reopened_item_emits_both_state_events(self) -> None:
        source = DeletingSource()
        source.add_issue(issue(1, title="will disappear", updated_at=ts(10)))
        conn = connect(self.db)
        init_schema(conn)
        sync_repo(conn, source, REPO)
        conn.close()
        cursor = self._head()
        del source.issues[1]
        source.deletions[1] = "deleted"
        conn = connect(self.db)
        try:
            sync_repo(conn, source, REPO, force=True)
        finally:
            conn.close()
        code, deleted, err = self._changes(cursor)
        self.assertEqual(code, 0, err)
        deleted_events = self._data(deleted)["events"]
        self.assertTrue(deleted_events)
        self._assert_compact_event(deleted_events[0])
        state_conn = connect(self.db)
        try:
            deleted_row = state_conn.execute(
                "SELECT state FROM items WHERE repo = ? AND number = 1", (REPO,)
            ).fetchone()
        finally:
            state_conn.close()
        self.assertEqual(deleted_row["state"], "deleted")
        deleted_cursor = self._data(deleted)["next_cursor"]
        source.deletions.pop(1)
        source.add_issue(issue(1, title="reopened", state="open", updated_at=ts(30)))
        conn = connect(self.db)
        try:
            sync_repo(conn, source, REPO)
        finally:
            conn.close()
        code, reopened, err = self._changes(deleted_cursor)
        self.assertEqual(code, 0, err)
        reopened_events = self._data(reopened)["events"]
        self.assertTrue(reopened_events)
        self._assert_compact_event(reopened_events[0])
        state_conn = connect(self.db)
        try:
            reopened_row = state_conn.execute(
                "SELECT state FROM items WHERE repo = ? AND number = 1", (REPO,)
            ).fetchone()
        finally:
            state_conn.close()
        self.assertEqual(reopened_row["state"], "open")

    def test_closed_then_reopened_item_has_explicit_state_transitions(self) -> None:
        source = self._seed()
        cursor = self._head()
        source.issues[1]["state"] = "closed"
        source.issues[1]["closed_at"] = ts(20)
        source.issues[1]["updated_at"] = ts(21)
        self._sync_numbers(source, 1)
        code, closed, err = self._changes(cursor)
        self.assertEqual(code, 0, err)
        closed_events = self._data(closed)["events"]
        self.assertEqual(len(closed_events), 1)
        self._assert_compact_event(closed_events[0])
        state_conn = connect(self.db)
        try:
            self.assertEqual(
                state_conn.execute(
                    "SELECT state FROM items WHERE repo = ? AND number = 1",
                    (REPO,),
                ).fetchone()["state"],
                "closed",
            )
        finally:
            state_conn.close()

        reopened_cursor = self._data(closed)["next_cursor"]
        source.issues[1]["state"] = "open"
        source.issues[1]["closed_at"] = None
        source.issues[1]["updated_at"] = ts(30)
        self._sync_numbers(source, 1)
        code, reopened, err = self._changes(reopened_cursor)
        self.assertEqual(code, 0, err)
        reopened_events = self._data(reopened)["events"]
        self.assertEqual(len(reopened_events), 1)
        self._assert_compact_event(reopened_events[0])
        state_conn = connect(self.db)
        try:
            self.assertEqual(
                state_conn.execute(
                    "SELECT state FROM items WHERE repo = ? AND number = 1",
                    (REPO,),
                ).fetchone()["state"],
                "open",
            )
        finally:
            state_conn.close()

    def test_migration_preserves_v1_corpus(self) -> None:
        legacy = Path(self._td.name) / "legacy-v1.db"
        conn = sqlite3.connect(str(legacy))
        try:
            conn.executescript(V1_SCHEMA_SQL)
            conn.execute(
                "INSERT INTO items(id, repo, number, kind, title, body, state, raw_json)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (1001, REPO, 1, "issue", "legacy title", "legacy body", "open", "{}"),
            )
            conn.commit()
        finally:
            conn.close()
        conn = connect(legacy)
        try:
            init_schema(conn)
            row = conn.execute(
                "SELECT number, title, body, state FROM items WHERE repo = ? AND number = 1",
                (REPO,),
            ).fetchone()
            self.assertEqual(tuple(row), (1, "legacy title", "legacy body", "open"))
            self.assertTrue(search(conn, "legacy", repo=REPO)["items"])
        finally:
            conn.close()
        cursor = self._head(db=legacy)
        conn = connect(legacy)
        try:
            init_schema(conn)
            self.assertTrue(search(conn, "legacy", repo=REPO)["items"])
            journal_rows = conn.execute(
                "SELECT COUNT(*) FROM change_events WHERE repo = ?", (REPO,)
            ).fetchone()[0]
            self.assertEqual(journal_rows, 0)
        finally:
            conn.close()
        code, payload, err = self._changes(cursor, db=legacy)
        self.assertEqual(code, 0, err)
        data = self._data(payload)
        self.assertEqual(data["events"], [])
        self.assertEqual(data["next_cursor"], cursor)


if __name__ == "__main__":
    raise SystemExit(unittest.main())
