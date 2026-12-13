"""Offline acceptance for compact minimums and ordered batch positions."""
from __future__ import annotations

import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path

from test_mcp import McpSession, pin_env_for
from test_mcp_2026 import _META_2026, _STALE_AFTER_S
from fixtures import FakeGitHubSource, REPO, issue
from zaxbygraph.cli import main
from zaxbygraph.db import connect, init_schema
from zaxbygraph.sync import sync_repo


class PacketMinimumTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db_path = self.root / "history.db"
        conn = connect(self.db_path)
        try:
            init_schema(conn)
            source = FakeGitHubSource()
            source.add_issue(issue(
                701,
                title="Unicode budget fixture — café 🧪",
                body="evidence " * 400,
                state="open",
            ))
            source.add_issue(issue(
                702,
                title="Second packet with escaped text",
                body='quotes " and backslashes \\ ' * 300,
                state="open",
            ))
            sync_repo(conn, source, REPO)
        finally:
            conn.close()
        pin_env_for(self, self.root)
        self.session = McpSession(
            self,
            cwd=str(self.root),
            repo=REPO,
            db=str(self.db_path),
            stale_after_s=_STALE_AFTER_S,
        )
        self.addCleanup(self.session.stop)

    def _modern_brief(self, also: list[int]) -> tuple[dict, dict]:
        meta = dict(_META_2026)
        meta["zaxbygraph/budgetTokens"] = 1
        request_id = self.session.request(
            "tools/call",
            {
                "name": "brief",
                "arguments": {
                    "number": 701,
                    "also": also,
                },
                "_meta": meta,
            },
        )
        response = self.session.wait_response(request_id)
        result = response["result"]
        return result, json.loads(result["content"][0]["text"])

    def test_below_minimum_refuses_with_named_compact_minimum(self) -> None:
        result, envelope = self._modern_brief([702, 701])
        self.assertTrue(result.get("isError"), envelope)
        error = envelope.get("error") or {}
        self.assertEqual(error.get("code"), "bad_request", envelope)
        self.assertIn("minimum", error.get("message", "").lower())
        self.assertRegex(error.get("message", ""), r"\d+")

    def test_missing_item_still_has_priority_over_minimum_refusal(self) -> None:
        result, envelope = self._modern_brief([702, 701, 999])
        self.assertTrue(result["isError"])
        self.assertEqual(envelope["error"]["code"], "not_found")
        self.assertIn("#999", envelope["error"]["message"])

    def test_cli_skeleton_reports_its_exact_ascii_json_size(self) -> None:
        out = StringIO()
        with redirect_stdout(out), redirect_stderr(StringIO()):
            code = main([
                "brief", "701", "--also", "702", "--also", "701",
                "--repo", REPO, "--db", str(self.db_path), "--format", "compact",
                "--budget-tokens", "1",
            ])
        self.assertEqual(code, 0)
        envelope = json.loads(out.getvalue())
        self.assertTrue(envelope["truncated"])
        packets = envelope["data"]["briefs"]
        self.assertEqual([p["number"] for p in packets], [701, 702, 701])
        for packet in packets:
            ledger = packet["omissions"]
            encoded = json.dumps(packet, ensure_ascii=True, separators=(",", ":"))
            expected = (len(encoded) + 3) // 4
            self.assertEqual(ledger["estimated_tokens"], expected)
            self.assertEqual(ledger["minimum_tokens"], expected)
            self.assertGreater(expected, 1)
        self.assertEqual(envelope["data"]["omissions"]["sections"]["body"], 3)


if __name__ == "__main__":
    unittest.main()
