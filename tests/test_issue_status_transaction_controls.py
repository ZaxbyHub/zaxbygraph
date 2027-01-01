from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from fixtures import REPO
from test_issue_status_display import (
    _STATUS_CATEGORY,
    _STATUS_NAME,
    _build_status_store,
)
from zaxbygraph.db import connect
from zaxbygraph.query import issue_statuses, item


_BASE_FETCHED_AT = "2026-02-01T00:00:00Z"
_NEXT_FETCHED_AT = "2026-03-01T00:00:00Z"
_NEXT_STATUS_NAME = "Done"
_NEXT_STATUS_CATEGORY = "COMPLETED"


def _insert_successful_item_fetch(conn: sqlite3.Connection, fetched_at: str) -> None:
    conn.execute(
        "INSERT INTO fetch_log(repo, resource, resource_id, fetched_at, http_status, note) "
        "VALUES (?, 'item', ?, ?, 200, NULL)",
        (REPO, "301", fetched_at),
    )


def _reset_item_fetch_history(conn: sqlite3.Connection) -> None:
    conn.execute(
        "DELETE FROM fetch_log WHERE repo = ? AND resource = 'item' AND resource_id = ?",
        (REPO, "301"),
    )
    _insert_successful_item_fetch(conn, _BASE_FETCHED_AT)
    conn.commit()


def _commit_next_status(conn: sqlite3.Connection) -> None:
    conn.execute(
        "UPDATE items SET raw_json = ? WHERE repo = ? AND number = ?",
        (
            json.dumps({
                "status": {
                    "name": _NEXT_STATUS_NAME,
                    "category": _NEXT_STATUS_CATEGORY,
                },
            }),
            REPO,
            301,
        ),
    )
    _insert_successful_item_fetch(conn, _NEXT_FETCHED_AT)
    conn.commit()


def _deny_fetch_log_reads(action, arg1, arg2, database_name, trigger_name):
    if action == sqlite3.SQLITE_READ and arg1 == "fetch_log":
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


class _AfterPayloadCursor:
    def __init__(self, cursor, after_exhausted) -> None:
        self._cursor = cursor
        self._after_exhausted = after_exhausted
        self._called = False

    def __iter__(self):
        return self

    def __next__(self):
        try:
            return next(self._cursor)
        except StopIteration:
            self._cursor.close()
            if not self._called:
                self._called = True
                self._after_exhausted()
            raise


class _AfterPayloadConnection:
    def __init__(self, conn, after_exhausted) -> None:
        self._conn = conn
        self._after_exhausted = after_exhausted

    @property
    def in_transaction(self):
        return self._conn.in_transaction

    def execute(self, sql, parameters=()):
        cursor = self._conn.execute(sql, parameters)
        normalized = " ".join(sql.split()).casefold()
        if normalized.startswith(
            "select number, raw_json from items where repo = ? "
            "and kind = 'issue' and number in ("
        ):
            return _AfterPayloadCursor(cursor, self._after_exhausted)
        return cursor

    def __getattr__(self, name):
        return getattr(self._conn, name)


class IssueStatusTransactionTests(unittest.TestCase):
    def test_direct_status_projection_never_mixes_status_and_fetch_time(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "history.db"
            _build_status_store(db_path)
            writer = connect(db_path)
            reader = connect(db_path)
            try:
                _reset_item_fetch_history(writer)
                hook_calls = 0

                def commit_between_reads() -> None:
                    nonlocal hook_calls
                    hook_calls += 1
                    _commit_next_status(writer)

                projection = issue_statuses(
                    _AfterPayloadConnection(reader, commit_between_reads),
                    REPO,
                    [301],
                )

                self.assertEqual(hook_calls, 1)
                status = projection[301]
                observed = (
                    status.get("name"),
                    status.get("category"),
                    status["observed_at"],
                )
                self.assertIn(
                    observed,
                    {
                        (_STATUS_NAME, _STATUS_CATEGORY, _BASE_FETCHED_AT),
                        (_NEXT_STATUS_NAME, _NEXT_STATUS_CATEGORY, _NEXT_FETCHED_AT),
                    },
                )
                self.assertFalse(reader.in_transaction)
            finally:
                reader.close()
                writer.close()

    def test_item_preserves_caller_owned_transaction_on_return(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "history.db"
            _build_status_store(db_path)
            reader = connect(db_path)
            observer = connect(db_path)
            pending_title = "uncommitted caller title"
            try:
                reader.execute("BEGIN")
                reader.execute(
                    "UPDATE items SET title = ? WHERE repo = ? AND number = ?",
                    (pending_title, REPO, 301),
                )

                result = item(reader, 301, repo=REPO)

                self.assertIsNotNone(result)
                self.assertEqual(result["title"], pending_title)
                self.assertTrue(reader.in_transaction)
                self.assertNotEqual(
                    observer.execute(
                        "SELECT title FROM items WHERE repo = ? AND number = ?",
                        (REPO, 301),
                    ).fetchone()[0],
                    pending_title,
                )
                reader.rollback()
                self.assertFalse(reader.in_transaction)
            finally:
                if reader.in_transaction:
                    reader.rollback()
                reader.close()
                observer.close()

    def test_item_preserves_caller_transaction_when_status_read_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "history.db"
            _build_status_store(db_path)
            reader = connect(db_path)
            observer = connect(db_path)
            pending_title = "uncommitted caller title"
            try:
                reader.execute("BEGIN")
                reader.execute(
                    "UPDATE items SET title = ? WHERE repo = ? AND number = ?",
                    (pending_title, REPO, 301),
                )
                reader.set_authorizer(_deny_fetch_log_reads)

                with self.assertRaises(sqlite3.DatabaseError):
                    item(reader, 301, repo=REPO)

                self.assertTrue(reader.in_transaction)
                self.assertEqual(
                    reader.execute(
                        "SELECT title FROM items WHERE repo = ? AND number = ?",
                        (REPO, 301),
                    ).fetchone()[0],
                    pending_title,
                )
                self.assertNotEqual(
                    observer.execute(
                        "SELECT title FROM items WHERE repo = ? AND number = ?",
                        (REPO, 301),
                    ).fetchone()[0],
                    pending_title,
                )
            finally:
                reader.set_authorizer(None)
                if reader.in_transaction:
                    reader.rollback()
                reader.close()
                observer.close()

    def test_owned_status_snapshot_is_rolled_back_after_read_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "history.db"
            _build_status_store(db_path)
            reader = connect(db_path)
            try:
                reader.set_authorizer(_deny_fetch_log_reads)

                with self.assertRaises(sqlite3.DatabaseError):
                    issue_statuses(reader, REPO, [301])

                self.assertFalse(reader.in_transaction)
            finally:
                reader.set_authorizer(None)
                if reader.in_transaction:
                    reader.rollback()
                reader.close()

    def test_readonly_uri_connection_can_display_issue_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "history.db"
            _build_status_store(db_path)
            conn = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
            try:
                conn.execute("PRAGMA query_only = ON")

                result = item(conn, 301, repo=REPO)

                self.assertIsNotNone(result)
                self.assertEqual(result["issue_status"]["name"], _STATUS_NAME)
                self.assertEqual(result["issue_status"]["category"], _STATUS_CATEGORY)
                self.assertFalse(conn.in_transaction)
            finally:
                if conn.in_transaction:
                    conn.rollback()
                conn.close()


if __name__ == "__main__":
    unittest.main()
