"""Page and multi-item reads pair issue data with one status revision."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import zaxbygraph.cli as cli
from fixtures import REPO
from test_issue_status_display import (
    _build_status_store,
    _run_cli,
)
from zaxbygraph.db import connect
from zaxbygraph.query import open_items


_OLD_TITLE = "issue 301 before status refresh"
_NEW_TITLE = "issue 301 after status refresh"
_OLD_STATUS_NAME = "Queued"
_OLD_STATUS_CATEGORY = "TODO"
_NEW_STATUS_NAME = "In review"
_NEW_STATUS_CATEGORY = "IN_PROGRESS"
_OLD_FETCHED_AT = "2026-02-01T00:00:00Z"
_NEW_FETCHED_AT = "2026-03-01T00:00:00Z"
_OLD_REVISION = (
    _OLD_TITLE,
    _OLD_STATUS_NAME,
    _OLD_STATUS_CATEGORY,
    _OLD_FETCHED_AT,
)
_NEW_REVISION = (
    _NEW_TITLE,
    _NEW_STATUS_NAME,
    _NEW_STATUS_CATEGORY,
    _NEW_FETCHED_AT,
)


def _write_issue_revision(
    writer,
    *,
    title: str,
    status_name: str,
    status_category: str,
    fetched_at: str,
) -> None:
    row = writer.execute(
        "SELECT raw_json FROM items WHERE repo = ? AND number = ?",
        (REPO, 301),
    ).fetchone()
    if row is None:
        raise AssertionError("status fixture did not seed issue 301")

    payload = json.loads(row["raw_json"])
    payload["title"] = title
    payload["status"] = {"name": status_name, "category": status_category}
    writer.execute(
        "UPDATE items SET title = ?, raw_json = ? WHERE repo = ? AND number = ?",
        (title, json.dumps(payload), REPO, 301),
    )
    writer.execute(
        "INSERT INTO fetch_log(repo, resource, resource_id, fetched_at, http_status, note) "
        "VALUES (?, 'item', ?, ?, 200, NULL)",
        (REPO, "301", fetched_at),
    )
    writer.commit()


def _assert_returned_revision(
    test: unittest.TestCase,
    row: dict,
) -> None:
    test.assertEqual(row["repo"], REPO)
    test.assertEqual(row["number"], 301)
    test.assertEqual(row["kind"], "issue")
    status = row["issue_status"]
    actual_revision = (
        row["title"],
        status["name"],
        status["category"],
        status["observed_at"],
    )
    test.assertIn(
        actual_revision,
        (_OLD_REVISION, _NEW_REVISION),
        f"returned issue/status values do not form one revision: {actual_revision!r}",
    )


def _assert_writer_revision_visible(test: unittest.TestCase, observer) -> None:
    row = observer.execute(
        "SELECT title, raw_json FROM items WHERE repo = ? AND number = ?",
        (REPO, 301),
    ).fetchone()
    test.assertIsNotNone(row)
    test.assertEqual(row["title"], _NEW_TITLE)
    payload = json.loads(row["raw_json"])
    test.assertEqual(
        payload["status"],
        {"name": _NEW_STATUS_NAME, "category": _NEW_STATUS_CATEGORY},
    )
    fetches = observer.execute(
        "SELECT fetched_at FROM fetch_log "
        "WHERE repo = ? AND resource = 'item' AND resource_id = ? "
        "AND fetched_at IN (?, ?) ORDER BY fetched_at",
        (REPO, "301", _OLD_FETCHED_AT, _NEW_FETCHED_AT),
    ).fetchall()
    test.assertEqual(
        [fetch["fetched_at"] for fetch in fetches],
        [_OLD_FETCHED_AT, _NEW_FETCHED_AT],
    )


class _AfterPageRowsCursor:
    def __init__(self, cursor, after_fetchall) -> None:
        self._cursor = cursor
        self._after_fetchall = after_fetchall

    def fetchall(self):
        rows = self._cursor.fetchall()
        self._cursor.close()
        self._after_fetchall()
        return rows

    def __getattr__(self, name):
        return getattr(self._cursor, name)


class _AfterOpenPageRowsConnection:
    _PAGE_SELECT = (
        "select repo, number, kind, title, author, updated_at, html_url "
        "from items where unlikely(state = 'open')"
    )

    def __init__(self, conn, after_page_rows) -> None:
        self._conn = conn
        self._after_page_rows = after_page_rows
        self.page_selects = 0
        self.interleaved = 0

    @property
    def in_transaction(self):
        return self._conn.in_transaction

    def execute(self, sql, parameters=()):
        cursor = self._conn.execute(sql, parameters)
        normalized = " ".join(sql.split()).casefold()
        if normalized.startswith(self._PAGE_SELECT):
            self.page_selects += 1
            if self.page_selects == 1:
                return _AfterPageRowsCursor(cursor, self._commit_after_page_rows)
        return cursor

    def _commit_after_page_rows(self) -> None:
        self.interleaved += 1
        self._after_page_rows()

    def __getattr__(self, name):
        return getattr(self._conn, name)


class TestIssueStatusBatchSnapshotControls(unittest.TestCase):
    def _seed_old_revision(self, db_path: Path) -> None:
        writer = connect(db_path)
        try:
            _write_issue_revision(
                writer,
                title=_OLD_TITLE,
                status_name=_OLD_STATUS_NAME,
                status_category=_OLD_STATUS_CATEGORY,
                fetched_at=_OLD_FETCHED_AT,
            )
        finally:
            writer.close()

    def test_open_page_pairs_base_row_and_status_revision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "history.db"
            _build_status_store(db_path)
            self._seed_old_revision(db_path)

            writer = connect(db_path)
            reader = connect(db_path)
            observer = connect(db_path)
            committed: list[str] = []
            try:
                def commit_new_revision() -> None:
                    _write_issue_revision(
                        writer,
                        title=_NEW_TITLE,
                        status_name=_NEW_STATUS_NAME,
                        status_category=_NEW_STATUS_CATEGORY,
                        fetched_at=_NEW_FETCHED_AT,
                    )
                    committed.append("new")

                hooked_reader = _AfterOpenPageRowsConnection(
                    reader,
                    commit_new_revision,
                )
                rows = open_items(
                    hooked_reader,
                    limit=20,
                    kind="issue",
                    repo=REPO,
                )

                self.assertEqual(hooked_reader.page_selects, 1)
                self.assertEqual(hooked_reader.interleaved, 1)
                self.assertEqual(committed, ["new"])
                by_number = {row["number"]: row for row in rows}
                self.assertEqual(set(by_number), {301, 302, 303})
                _assert_writer_revision_visible(self, observer)
                _assert_returned_revision(self, by_number[301])
            finally:
                reader.close()
                writer.close()
                observer.close()

    def test_multi_item_pairs_base_row_and_status_revision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "history.db"
            _build_status_store(db_path)
            self._seed_old_revision(db_path)

            writer = connect(db_path)
            observer = connect(db_path)
            committed: list[str] = []
            real_item = cli.item
            try:
                def item_then_commit(*args, **kwargs):
                    row = real_item(*args, **kwargs)
                    if not committed:
                        _write_issue_revision(
                            writer,
                            title=_NEW_TITLE,
                            status_name=_NEW_STATUS_NAME,
                            status_category=_NEW_STATUS_CATEGORY,
                            fetched_at=_NEW_FETCHED_AT,
                        )
                        committed.append("new")
                    return row

                with patch.object(cli, "item", side_effect=item_then_commit):
                    payload = _run_cli(db_path, "item", "301", "302")

                self.assertEqual(committed, ["new"])
                self.assertIsInstance(payload["data"], list)
                rows = payload["data"]
                self.assertEqual([row["number"] for row in rows], [301, 302])
                _assert_writer_revision_visible(self, observer)
                _assert_returned_revision(self, rows[0])
            finally:
                writer.close()
                observer.close()


if __name__ == "__main__":
    unittest.main()
