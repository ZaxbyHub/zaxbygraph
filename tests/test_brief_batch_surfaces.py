"""CLI and MCP contract tests for #111's ordered batch brief surfaces."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from fixtures import REPO
from test_mcp import McpSession, pin_env_for, tool_envelope
import test_triage_bundle
from zaxbygraph.cli import main
from zaxbygraph.db import connect, init_schema


class BriefBatchSurfaceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / "history.db"
        conn = connect(self.db)
        try:
            init_schema(conn)
            test_triage_bundle.BriefTests._build(conn)
        finally:
            conn.close()

    def run_cli(self, *args: str) -> tuple[int, dict, str]:
        import io
        from contextlib import redirect_stderr, redirect_stdout

        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main([
                "brief", *args, "--repo", REPO, "--db", str(self.db),
                "--format", "json",
            ])
        return code, json.loads(stdout.getvalue()), stderr.getvalue()

    def test_cli_batch_preserves_order_duplicates_and_matches_single_packets(self) -> None:
        single = [
            self.run_cli(str(n), "--budget-tokens", "1800")[1]["data"]
            for n in (702, 701, 702)
        ]
        code, envelope, stderr = self.run_cli(
            "702", "--also", "701", "--also", "702", "--budget-tokens", "1800"
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(envelope["data"]["briefs"], single)
        self.assertEqual([p["number"] for p in envelope["data"]["briefs"]], [702, 701, 702])
        self.assertEqual(envelope["data"]["truncated"], any(p.get("truncated") for p in single))
        self.assertEqual(envelope["truncated"], envelope["data"]["truncated"])

    def test_cli_decision_batch_is_bounded_and_live_is_incompatible(self) -> None:
        code, envelope, stderr = self.run_cli(
            "702", "--also", "701", "--view", "decision", "--budget-tokens", "1800"
        )
        self.assertEqual(code, 0, stderr)
        packets = envelope["data"]["briefs"]
        self.assertEqual(len(packets), 2)
        self.assertTrue(all("decision" in packet or "gates" in packet for packet in packets))
        self.assertEqual(envelope["data"]["truncated"], any(p.get("truncated") for p in packets))

        code, failure, _ = self.run_cli("702", "--also", "701", "--live")
        self.assertEqual(code, 2)
        self.assertFalse(failure["ok"])
        self.assertEqual(failure["error"]["code"], "bad_request")

    def test_cli_rejects_batch_over_ten_and_missing_member_atomically(self) -> None:
        ten_args = sum((["--also", "702"] for _ in range(9)), [])
        code, envelope, stderr = self.run_cli("702", *ten_args)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(len(envelope["data"]["briefs"]), 10)

        code, failure, _ = self.run_cli("702", *(sum((["--also", str(n)] for n in range(701, 711)), [])))
        self.assertEqual(code, 2)
        self.assertEqual(failure["error"]["code"], "bad_request")

        code, failure, _ = self.run_cli("702", "--also", "999999")
        self.assertNotEqual(code, 0)
        self.assertIsNone(failure["data"])

    def _mcp_session(self) -> McpSession:
        pin_env_for(self, self.root, self.db)
        session = McpSession(
            self, repo=REPO, db=str(self.db), stale_after_s=10**9,
        )
        self.addCleanup(session.stop)
        session.initialize()
        return session

    def test_mcp_batch_schema_and_ordered_packet_envelope(self) -> None:
        session = self._mcp_session()
        tool_list_id = session.request("tools/list", {})
        tool_list = session.wait_response(tool_list_id)["result"]["tools"]
        brief_schema = next(tool["inputSchema"] for tool in tool_list if tool["name"] == "brief")
        self.assertEqual(brief_schema["properties"]["also"]["maxItems"], 9)

        listed = session.call_tool("brief", {"number": 702, "also": [701, 702], "budget_tokens": 1800})
        result, envelope = tool_envelope(self, listed, "BRIEF-BATCH")
        self.assertFalse(result.get("isError", False))
        self.assertEqual([p["number"] for p in envelope["data"]["briefs"]], [702, 701, 702])
        self.assertEqual(
            envelope["data"]["truncated"],
            any(p.get("truncated") for p in envelope["data"]["briefs"]),
        )

        self.assertEqual(envelope["truncated"], envelope["data"]["truncated"])
        tools = session.call_tool("brief", {"number": 702})
        _, single = tool_envelope(self, tools, "BRIEF-SINGLE")
        self.assertEqual(single["data"]["number"], 702)

    def test_mcp_batch_decision_live_and_input_validation(self) -> None:
        session = self._mcp_session()
        response = session.call_tool(
            "brief", {"number": 702, "also": [701], "view": "decision", "budget_tokens": 1800}
        )
        result, env = tool_envelope(self, response, "BRIEF-DECISION")
        self.assertFalse(result.get("isError", False))
        self.assertEqual(len(env["data"]["briefs"]), 2)
        self.assertTrue(all("gates" in row for row in env["data"]["briefs"]))

        for args in (
            {"number": 702, "also": [701], "live": True},
            {"number": 702, "also": "701"},
            {"number": 702, "also": [0]},
            {"number": 702, "also": list(range(701, 711))},
        ):
            with self.subTest(args=args):
                response = session.call_tool("brief", args)
                result, env = tool_envelope(self, response, "BRIEF-BAD-INPUT")
                self.assertTrue(result.get("isError"))
                self.assertEqual(env["error"]["code"], "bad_request")

    def test_mcp_missing_member_fails_whole_batch(self) -> None:
        session = self._mcp_session()
        response = session.call_tool("brief", {"number": 702, "also": [999999]})
        result, env = tool_envelope(self, response, "BRIEF-MISSING")
        self.assertTrue(result.get("isError"))
        self.assertFalse(env["ok"])
        self.assertIsNone(env["data"])

    def test_cli_and_mcp_brief_schemas_declare_batch_packets(self) -> None:
        import io
        from contextlib import redirect_stderr, redirect_stdout

        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main([
                "schema", "--output", "brief", "--repo", REPO,
                "--db", str(self.db), "--format", "json",
            ])
        self.assertEqual(code, 0, stderr.getvalue())
        envelope = json.loads(stdout.getvalue())
        data_schema = envelope["data"]["schema"]["properties"]["data"]
        cli_batch = next(
            arm for arm in data_schema["anyOf"]
            if "briefs" in arm.get("properties", {})
        )
        cli_items = cli_batch["properties"]["briefs"]["items"]
        self.assertEqual(cli_items["type"], "object")
        self.assertEqual(cli_batch["properties"]["briefs"]["maxItems"], 10)

        session = self._mcp_session()
        request_id = session.request("tools/list", {})
        advertised = session.wait_response(request_id)["result"]["tools"]
        brief_tool = next(tool for tool in advertised if tool["name"] == "brief")
        mcp_schema = brief_tool["outputSchema"]["properties"]["data"]
        mcp_batch = next(
            arm for arm in mcp_schema["anyOf"]
            if "briefs" in arm.get("properties", {})
        )
        self.assertEqual(
            mcp_batch["properties"]["briefs"]["items"]["type"], "object"
        )
        self.assertEqual(mcp_batch["properties"]["briefs"]["maxItems"], 10)


if __name__ == "__main__":
    unittest.main()
