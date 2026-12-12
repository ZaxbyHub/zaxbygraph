"""Offline acceptance: a continuation cannot silently skip a live issue."""
import io
import json
import tempfile
import unittest
from pathlib import Path

from fixtures import FakeGitHubSource, REPO, issue, ts
from zaxbygraph.db import connect, init_schema
from zaxbygraph.mcp_server import _Context, _process
from zaxbygraph.sync import sync_repo


class InventoryRevisionTests(unittest.TestCase):
    def test_closing_first_item_requires_snapshot_or_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "store.db"
            source = FakeGitHubSource()
            for number in range(1, 9):
                source.add_issue(issue(number, title=f"Item {number}", updated_at=ts(number * 10)))
            conn = connect(path)
            try:
                init_schema(conn)
                sync_repo(conn, source, REPO)
            finally:
                conn.close()

            output = io.StringIO()
            ctx = _Context(io.StringIO(), output, Path(tmp), 315360000,
                           lambda *args, **kwargs: self.fail("unexpected refresh"),
                           default_repo=REPO, default_db=str(path))

            def call(limit, cursor=None):
                args = {"limit": limit}
                if cursor is not None:
                    args["cursor"] = cursor
                output.seek(0)
                output.truncate(0)
                _process({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": "open_items", "arguments": args}}, ctx)
                result = json.loads(output.getvalue())["result"]
                return json.loads(result["content"][0]["text"])

            whole = call(20)
            self.assertTrue(whole["ok"], whole)
            original = [row["number"] for row in whole["data"]["items"]]
            self.assertEqual(original, list(range(8, 0, -1)))
            first = call(3)
            self.assertTrue(first["ok"], first)
            seen = [row["number"] for row in first["data"]["items"]]
            self.assertEqual(seen, [8, 7, 6])
            cursor = first["data"]["next_cursor"]
            self.assertIsNotNone(cursor)

            source.add_issue(issue(8, title="Item 8", state="closed", updated_at=ts(100)))
            conn = connect(path)
            try:
                sync_repo(conn, source, REPO)
            finally:
                conn.close()

            current = call(20)
            self.assertTrue(current["ok"])
            self.assertEqual([r["number"] for r in current["data"]["items"]],
                             list(range(7, 0, -1)))
            for page in range(8):
                reply = call(3, cursor)
                if not reply["ok"]:
                    error = reply.get("error") or {}
                    text = " ".join(str(error.get(k, "")) for k in ("code", "message", "hint"))
                    self.assertEqual(page, 0, "restart before accepting a shifted page")
                    self.assertTrue(error.get("code"), reply)
                    self.assertIn("restart", text.lower(), reply)
                    return
                seen.extend(row["number"] for row in reply["data"]["items"])
                cursor = reply["data"].get("next_cursor")
                if cursor is None:
                    break
            self.assertIsNone(cursor, "continuation did not terminate")
            self.assertEqual(seen, original,
                             "INVENTORY_REVISION_SILENT_OMISSION: expected original inventory or explicit restart")
