"""Change-feed configuration and corrupt-digest regressions."""
import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from change_cursor_support import ChangeCursorSupport, NumberedSource
from fixtures import REPO, issue, ts
from zaxbygraph.cli import main
from zaxbygraph.db import connect, init_schema
from zaxbygraph.mcp_server import ToolError, _tool_sync
from zaxbygraph.sync import sync_repo


class ChangeCursorConfigTests(ChangeCursorSupport, unittest.TestCase):
    def test_invalid_retention_rejects_before_source_or_evidence_mutation(self) -> None:
        """A bad feed setting must fail before sync can contact GitHub or write."""
        source = NumberedSource()
        source.add_issue(issue(1, title="must not fetch", updated_at=ts(10)))
        conn = connect(self.db)
        try:
            init_schema(conn)
            with patch.object(source, "list_issues", side_effect=AssertionError("source called")) as listed:
                with patch.dict(os.environ, {"ZAXBYGRAPH_CHANGE_RETENTION": "zero"}):
                    with self.assertRaisesRegex(
                        ValueError,
                        "ZAXBYGRAPH_CHANGE_RETENTION must be a positive integer",
                    ):
                        sync_repo(conn, source, REPO)
            self.assertFalse(listed.called)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM sync_state").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM items").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM change_events").fetchone()[0], 0)
        finally:
            conn.close()

    def test_invalid_retention_is_a_cli_config_error_before_creating_store(self) -> None:
        """The CLI reports a caller-fixable setting without opening a database."""
        out = io.StringIO()
        err = io.StringIO()
        with patch.dict(os.environ, {"ZAXBYGRAPH_CHANGE_RETENTION": "0"}):
            with redirect_stdout(out), redirect_stderr(err):
                code = main([
                    "sync", "--repo", REPO, "--db", str(self.db), "--format", "json",
                ])
        self.assertEqual(code, 2)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["error"]["code"], "config_error")
        self.assertIn("ZAXBYGRAPH_CHANGE_RETENTION", payload["error"]["message"])
        self.assertFalse(self.db.exists())

    def test_invalid_retention_is_an_mcp_config_error_before_context_access(self) -> None:
        """MCP rejects the setting before it resolves a database or starts a job."""
        with patch.dict(os.environ, {"ZAXBYGRAPH_CHANGE_RETENTION": "1000001"}):
            with self.assertRaises(ToolError) as raised:
                _tool_sync({}, None)
        self.assertEqual(raised.exception.code_key, "config_error")
        self.assertIn("ZAXBYGRAPH_CHANGE_RETENTION", raised.exception.message)

    def test_malformed_persisted_digest_requires_reset_not_runtime_error(self) -> None:
        """Corrupt journal digest data is a divergent cursor, not a TypeError."""
        self._seed()
        cursor = self._head()
        conn = connect(self.db)
        try:
            conn.execute(
                "UPDATE change_repos SET head_digest = ? WHERE repo = ?",
                ("é" * 64, REPO),
            )
            conn.commit()
        finally:
            conn.close()

        code, payload, err = self._changes(cursor)
        self.assertEqual(code, 1, err)
        self.assertEqual(payload["error"]["code"], "reset_required", payload)
        self.assertEqual(payload["error"]["reason"], "divergent")

