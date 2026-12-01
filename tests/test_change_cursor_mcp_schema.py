"""Public change-feed MCP schema covers scan progress."""

from __future__ import annotations

import unittest

from change_cursor_support import ChangeCursorSupport
from fixtures import REPO, ts
from test_mcp import McpSession, tool_envelope


class ChangeCursorMcpSchemaTests(ChangeCursorSupport, unittest.TestCase):
    def test_scanned_is_advertised_and_reports_filtered_progress(self) -> None:
        source = self._seed()
        cursor = self._head()
        source.issues[1]["title"] = "changed"
        source.issues[1]["updated_at"] = ts(900)
        self._sync_numbers(source, 1)
        session = McpSession(self, repo=REPO, db=str(self.db), stale_after_s=10**9)
        try:
            session.initialize()
            response = session.wait_response(session.request("tools/list", {}))
            tool = next(t for t in response["result"]["tools"] if t["name"] == "changes")
            data_schema = tool["outputSchema"]["properties"]["data"]
            self.assertEqual(data_schema["properties"]["scanned"]["type"], "integer")
            self.assertIn("scanned", data_schema["required"])

            response = session.call_tool("changes", {
                "repo": REPO, "since": cursor, "item": 2, "scan_budget": 1,
            })
            _, payload = tool_envelope(self, response, "CHANGE-SCAN-SCHEMA")
            data = self._data(payload)
            self.assertEqual(data["events"], [])
            self.assertEqual(data["scanned"], 1)
            self.assertNotEqual(data["next_cursor"], cursor)
        finally:
            session.stop()
