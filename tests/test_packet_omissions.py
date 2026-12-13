"""Offline acceptance for visible packet budget omissions."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_mcp import McpSession, pin_env_for
from test_mcp_2026 import _STALE_AFTER_S
import test_triage_bundle
from zaxbygraph.cli import main
from zaxbygraph.db import connect, init_schema
from fixtures import REPO


class PacketOmissionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db_path = self.root / "history.db"
        conn = connect(self.db_path)
        try:
            init_schema(conn)
            test_triage_bundle.BriefTests._build(conn)
        finally:
            conn.close()

    def _run_cli(self, *args: str) -> tuple[int, dict, str]:
        import io
        from contextlib import redirect_stderr, redirect_stdout

        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main([
                "brief", *args, "--repo", REPO, "--db", str(self.db_path),
                "--format", "json",
            ])
        return code, json.loads(stdout.getvalue()), stderr.getvalue()

    def _assert_budget_ledger(self, envelope: dict) -> None:
        self.assertTrue(envelope["truncated"])
        self.assertTrue(envelope["data"]["truncated"])
        omissions = envelope["data"].get("omissions")
        self.assertIsInstance(omissions, dict)
        self.assertEqual(omissions.get("reason"), "budget", omissions)
        self.assertIsInstance(omissions.get("estimated_tokens"), int, omissions)
        self.assertGreater(omissions["estimated_tokens"], 0, omissions)
        sections = omissions.get("sections")
        self.assertIsInstance(sections, dict, omissions)
        self.assertTrue(sections, omissions)
        self.assertTrue(all(isinstance(count, int) and count > 0
                            for count in sections.values()), sections)

    def test_cli_singleton_budget_loss_promotes_packet_flag(self) -> None:
        code, envelope, stderr = self._run_cli("701", "--budget-tokens", "1800")
        self.assertEqual(code, 0, stderr)
        self._assert_budget_ledger(envelope)
        data = envelope["data"]
        chars = len(json.dumps(data, ensure_ascii=True, separators=(",", ":")))
        self.assertEqual(data["omissions"]["estimated_tokens"], (chars + 3) // 4)
        self.assertLessEqual(chars, 1800 * 4)

    def test_cli_batch_keeps_order_duplicates_and_exposes_aggregate_loss(self) -> None:
        code, envelope, stderr = self._run_cli(
            "702", "--also", "701", "--also", "702",
            "--budget-tokens", "1800",
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(
            [packet["number"] for packet in envelope["data"]["briefs"]],
            [702, 701, 702],
        )
        self.assertEqual(
            envelope["data"]["truncated"],
            any(packet.get("truncated") for packet in envelope["data"]["briefs"]),
        )
        self._assert_budget_ledger(envelope)

    def test_cli_reports_live_block_omission_without_a_gh_process(self) -> None:
        # The live adapter's own gh fixture is also exercised on hosted CI.
        live = {"prs": [{"number": 777, "details": "evidence " * 2000}]}
        with patch("zaxbygraph.derive._brief_live", return_value=(live, None)):
            code, envelope, stderr = self._run_cli(
                "702", "--live", "--budget-tokens", "1800",
            )
        self.assertEqual(code, 0, stderr)
        self._assert_budget_ledger(envelope)
        packet = envelope["data"]
        self.assertIsNone(packet["live"])
        self.assertEqual(packet["omissions"]["sections"]["live"], 1)
        self.assertIn("packet budget", packet["live_error"])

    def test_mcp_batch_mirrors_outer_and_inner_loss_signals(self) -> None:
        pin_env_for(self, self.root)
        session = McpSession(
            self,
            cwd=str(self.root),
            repo=REPO,
            db=str(self.db_path),
            stale_after_s=_STALE_AFTER_S,
        )
        self.addCleanup(session.stop)
        response = session.call_tool(
            "brief",
            {"number": 702, "also": [701, 702], "budget_tokens": 1800},
        )
        result = response["result"]
        self.assertFalse(result.get("isError", False), response)
        envelope = json.loads(result["content"][0]["text"])
        self.assertEqual(
            [packet["number"] for packet in envelope["data"]["briefs"]],
            [702, 701, 702],
        )
        self.assertEqual(envelope["truncated"], envelope["data"]["truncated"])
        self._assert_budget_ledger(envelope)


if __name__ == "__main__":
    unittest.main()
