"""Regression coverage for the public change-feed feedback items."""

from __future__ import annotations

import base64
import json
import io
import sqlite3
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from change_cursor_support import ChangeCursorSupport
from fixtures import REPO
from test_mcp import McpSession, tool_envelope
from zaxbygraph import changes, mcp_server
from zaxbygraph.cli import main
from zaxbygraph.db import connect, init_schema


class ChangeCursorFeedbackApiTests(ChangeCursorSupport, unittest.TestCase):
    @staticmethod
    def _cursor_with_version(cursor: str, version: object) -> str:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        value = json.loads(raw.decode("ascii"))
        value[0] = version
        forged = json.dumps(value, separators=(",", ":"), ensure_ascii=True)
        return base64.urlsafe_b64encode(forged.encode("ascii")).decode("ascii").rstrip("=")

    def test_cursor_version_requires_an_exact_integer_on_cli_and_mcp(self) -> None:
        self._seed()
        cursor = self._head()

        for version in (True, 1.0):
            with self.subTest(version=repr(version)):
                code, payload, err = self._changes(
                    self._cursor_with_version(cursor, version)
                )
                self.assertEqual(code, 1, err)
                self.assertFalse(payload["ok"])
                self.assertEqual(payload["error"]["code"], "reset_required")
                self.assertEqual(payload["error"]["reason"], "invalid")

        session = McpSession(
            self, repo=REPO, db=str(self.db), stale_after_s=10**9
        )
        try:
            session.initialize()
            for version in (True, 1.0):
                with self.subTest(mcp_version=repr(version)):
                    response = session.call_tool(
                        "changes",
                        {
                            "repo": REPO,
                            "since": self._cursor_with_version(cursor, version),
                        },
                    )
                    result, payload = tool_envelope(
                        self, response, f"CHANGE-CURSOR-VERSION-{version!r}"
                    )
                    self.assertTrue(result["isError"])
                    self.assertFalse(payload["ok"])
                    self.assertEqual(payload["error"]["code"], "reset_required")
                    self.assertEqual(payload["error"]["reason"], "invalid")
        finally:
            session.stop()

    def test_changes_promote_has_more_to_truncated_on_both_surfaces(self) -> None:
        source = self._seed((1, 2, 3))
        cursor = self._head()
        for number in (1, 2, 3):
            source.issues[number]["title"] = f"changed {number}"
            source.issues[number]["updated_at"] = f"2026-01-01T00:00:{number:02d}Z"
            self._sync_numbers(source, number)

        cli_code, cli_payload, cli_err = self._changes(cursor, limit=1)
        self.assertEqual(cli_code, 0, cli_err)
        cli_data = self._data(cli_payload)
        self.assertTrue(cli_data["has_more"])
        self.assertTrue(cli_payload["truncated"])

        session = McpSession(
            self, repo=REPO, db=str(self.db), stale_after_s=10**9
        )
        try:
            session.initialize()
            response = session.call_tool(
                "changes", {"repo": REPO, "since": cursor, "limit": 1}
            )
            _result, mcp_payload = tool_envelope(
                self, response, "CHANGE-CURSOR-TRUNCATED"
            )
            mcp_data = self._data(mcp_payload)
            self.assertEqual(mcp_data["events"], cli_data["events"])
            self.assertEqual(mcp_data["next_cursor"], cli_data["next_cursor"])
            self.assertTrue(mcp_data["has_more"])
            self.assertTrue(mcp_payload["truncated"])

            # A filtered page may contain no events while its scan cursor still
            # has historical rows behind it.  ``has_more`` is the source of
            # truth for envelope truncation, not the event-list length.
            cli_code, cli_empty, cli_err = self._changes(
                cursor, item=999, scan_budget=1
            )
            self.assertEqual(cli_code, 0, cli_err)
            cli_empty_data = self._data(cli_empty)
            self.assertEqual(cli_empty_data["events"], [])
            self.assertTrue(cli_empty_data["has_more"])
            self.assertTrue(cli_empty["truncated"])

            response = session.call_tool(
                "changes",
                {
                    "repo": REPO,
                    "since": cursor,
                    "item": 999,
                    "scan_budget": 1,
                },
            )
            _result, mcp_empty = tool_envelope(
                self, response, "CHANGE-CURSOR-EMPTY-FILTER"
            )
            self.assertEqual(self._data(mcp_empty)["events"], [])
            self.assertTrue(self._data(mcp_empty)["has_more"])
            self.assertTrue(mcp_empty["truncated"])
        finally:
            session.stop()

    def test_mcp_changes_uses_stale_read_envelope(self) -> None:
        self._seed()
        cursor = self._head()
        stale = {"synced_at": "2020-01-01T00:00:00Z", "age_s": 10, "complete": True}
        session = None
        with patch.object(mcp_server, "_freshness", return_value=stale), patch.object(
            mcp_server, "_start_job", return_value=("sync-feedback-test", True)
        ) as start_job:
            session = McpSession(
                self, repo=REPO, db=str(self.db), stale_after_s=1
            )
            try:
                session.initialize()
                response = session.call_tool(
                    "changes", {"repo": REPO, "since": cursor}
                )
                _result, payload = tool_envelope(
                    self, response, "CHANGE-CURSOR-STALE"
                )
                self.assertTrue(payload["ok"])
                self.assertTrue(payload["freshness"]["refreshing"])
                start_job.assert_called_once()
            finally:
                session.stop()

    def test_mcp_changes_does_not_refresh_after_feed_error(self) -> None:
        self._seed()
        stale = {"synced_at": "2020-01-01T00:00:00Z", "age_s": 10, "complete": True}
        with patch.object(mcp_server, "_freshness", return_value=stale), patch.object(
            mcp_server, "_start_job", return_value=("sync-error-test", True)
        ) as start_job:
            session = McpSession(
                self, repo=REPO, db=str(self.db), stale_after_s=1
            )
            try:
                session.initialize()
                response = session.call_tool(
                    "changes", {"repo": REPO, "since": "not-a-cursor"}
                )
                result, payload = tool_envelope(
                    self, response, "CHANGE-CURSOR-STALE-ERROR"
                )
                self.assertTrue(result["isError"])
                self.assertEqual(payload["error"]["code"], "reset_required")
                start_job.assert_not_called()
            finally:
                session.stop()

    def test_mcp_changes_does_not_refresh_uninitialized_feed(self) -> None:
        conn = connect(self.db)
        try:
            init_schema(conn)
        finally:
            conn.close()
        stale = {"synced_at": "2020-01-01T00:00:00Z", "age_s": 10, "complete": False}
        with patch.object(mcp_server, "_freshness", return_value=stale), patch.object(
            mcp_server, "_start_job", return_value=("sync-uninitialized-test", True)
        ) as start_job:
            session = McpSession(
                self, repo=REPO, db=str(self.db), stale_after_s=1
            )
            try:
                session.initialize()
                response = session.call_tool(
                    "changes", {"repo": REPO, "since": ""}
                )
                result, payload = tool_envelope(
                    self, response, "CHANGE-CURSOR-UNINITIALIZED"
                )
                self.assertTrue(result["isError"])
                self.assertEqual(payload["error"]["code"], "not_initialized")
                start_job.assert_not_called()
            finally:
                session.stop()

    def test_storage_read_failures_are_structured_on_cli_and_mcp(self) -> None:
        self._seed()
        failure = sqlite3.OperationalError("disk I/O error")
        with patch.object(changes, "read_changes", side_effect=failure):
            out = io.StringIO()
            err = io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = main(
                    [
                        "changes",
                        "--repo",
                        REPO,
                        "--db",
                        str(self.db),
                        "--format",
                        "json",
                    ]
                )
            cli_payload = json.loads(out.getvalue())
            self.assertEqual(code, 1)
            self.assertEqual(cli_payload["error"]["code"], "store_unreadable")
            self.assertNotIn("Traceback", err.getvalue())

            stale = {"synced_at": "2020-01-01T00:00:00Z", "age_s": 10, "complete": True}
            with patch.object(mcp_server, "_freshness", return_value=stale), patch.object(
                mcp_server, "_start_job", return_value=("sync-store-error-test", True)
            ) as start_job:
                session = McpSession(
                    self, repo=REPO, db=str(self.db), stale_after_s=1
                )
                try:
                    session.initialize()
                    response = session.call_tool(
                        "changes", {"repo": REPO, "since": ""}
                    )
                    result, mcp_payload = tool_envelope(
                        self, response, "CHANGE-CURSOR-STORE-ERROR"
                    )
                    self.assertTrue(result["isError"])
                    self.assertEqual(mcp_payload["error"]["code"], "store_unreadable")
                    start_job.assert_not_called()
                finally:
                    session.stop()


if __name__ == "__main__":
    raise SystemExit(unittest.main())
