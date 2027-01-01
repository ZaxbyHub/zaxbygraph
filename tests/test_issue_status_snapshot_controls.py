"""Status value and observation clock must describe one coherent read."""
from __future__ import annotations
import json
import tempfile
import unittest
from pathlib import Path
from test_issue_status_display import _build_status_store, _STATUS_NAME, _STATUS_CATEGORY
from fixtures import REPO
from zaxbygraph.db import connect
from zaxbygraph.query import item

def test_item_status_and_observation_time_stay_coherent_during_sync() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "history.db"
        _build_status_store(db_path)

        writer = connect(db_path)
        reader = connect(db_path)
        old_fetched_at = "2026-02-01T00:00:00Z"
        new_fetched_at = "2026-03-01T00:00:00Z"
        try:
            writer.execute(
                "DELETE FROM fetch_log WHERE repo = ? AND resource = 'item' "
                "AND resource_id = ?",
                (REPO, "301"),
            )
            writer.execute(
                "INSERT INTO fetch_log(repo, resource, resource_id, fetched_at, http_status, note) "
                "VALUES (?, 'item', ?, ?, 200, NULL)",
                (REPO, "301", old_fetched_at),
            )
            writer.commit()

            hook_fired = False

            def commit_new_sync() -> None:
                nonlocal hook_fired
                hook_fired = True
                writer.execute(
                    "UPDATE items SET raw_json = ? WHERE repo = ? AND number = ?",
                    (
                        json.dumps({
                            "status": {
                                "name": "Done",
                                "category": "COMPLETED",
                            },
                        }),
                        REPO,
                        301,
                    ),
                )
                writer.execute(
                    "INSERT INTO fetch_log(repo, resource, resource_id, fetched_at, http_status, note) "
                    "VALUES (?, 'item', ?, ?, 200, NULL)",
                    (REPO, "301", new_fetched_at),
                )
                writer.commit()

            class AfterFetchCursor:
                def __init__(self, cursor) -> None:
                    self._cursor = cursor
                    self._fired = False

                def fetchone(self):
                    row = self._cursor.fetchone()
                    self._cursor.close()
                    if not self._fired:
                        self._fired = True
                        commit_new_sync()
                    return row

                def __getattr__(self, name):
                    return getattr(self._cursor, name)

            class AfterItemReadConnection:
                def __init__(self, conn) -> None:
                    self._conn = conn

                @property
                def in_transaction(self):
                    return self._conn.in_transaction

                def execute(self, sql, parameters=()):
                    cursor = self._conn.execute(sql, parameters)
                    normalized = " ".join(sql.split()).casefold()
                    if normalized.startswith(
                        "select * from items where repo = ? and number = ?"
                    ):
                        return AfterFetchCursor(cursor)
                    return cursor

                def __getattr__(self, name):
                    return getattr(self._conn, name)

            payload = item(AfterItemReadConnection(reader), 301, repo=REPO)

            assert hook_fired
            assert payload is not None
            status = payload["issue_status"]
            observed = (status["name"], status["category"], status["observed_at"])
            coherent = {
                (_STATUS_NAME, _STATUS_CATEGORY, old_fetched_at),
                ("Done", "COMPLETED", new_fetched_at),
            }
            assert observed in coherent, (
                f"status and clock came from different snapshots: {observed!r}"
            )
        finally:
            reader.close()
            writer.close()


def load_tests(loader, standard_tests, pattern):
    suite = unittest.TestSuite(standard_tests)
    suite.addTest(unittest.FunctionTestCase(test_item_status_and_observation_time_stay_coherent_during_sync))
    return suite
