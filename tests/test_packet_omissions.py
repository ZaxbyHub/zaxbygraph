"""Offline acceptance for visible packet budget omissions."""
from __future__ import annotations

import json
import threading
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from test_mcp import McpSession, pin_env_for
from test_mcp_2026 import _META_2026, _STALE_AFTER_S
import test_bundle_budget_ledger
import test_triage_bundle
from zaxbygraph import mcp_server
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

    def _mcp_session(
        self, db_path: Path, root: Path, *, stale_after_s=_STALE_AFTER_S,
        sync_runner=None,
    ):
        pin_env_for(self, root)
        session = McpSession(
            self,
            cwd=str(root),
            repo=REPO,
            db=str(db_path),
            stale_after_s=stale_after_s,
            sync_runner=sync_runner,
        )
        self.addCleanup(session.stop)
        return session

    def _modern_packet_call(
        self, session: McpSession, tool: str, arguments: dict, budget: int,
    ) -> tuple[dict, dict]:
        meta = dict(_META_2026)
        meta["zaxbygraph/budgetTokens"] = budget
        request_id = session.request(
            "tools/call",
            {"name": tool, "arguments": arguments, "_meta": meta},
        )
        response = session.wait_response(request_id)
        result = response["result"]
        envelope = json.loads(result["content"][0]["text"])
        return result, envelope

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

    def test_mcp_modern_singleton_brief_mirrors_truncation(self) -> None:
        session = self._mcp_session(self.db_path, self.root)
        result, envelope = self._modern_packet_call(
            session, "brief", {"number": 701}, 1800,
        )
        self.assertFalse(result.get("isError", False), {"tool": "brief", "error": envelope.get("error")})
        self.assertTrue(envelope.get("ok"), {"tool": "brief", "ok": envelope.get("ok")})
        self._assert_budget_ledger(envelope)
        self.assertEqual(envelope["data"]["features"]["number"], 701)

    def test_mcp_modern_bundle_with_emitted_group_mirrors_truncation(self) -> None:
        tmp, db_path = test_bundle_budget_ledger.BundleBudgetLedgerTests._store(self)
        root = Path(tmp.name)
        session = self._mcp_session(db_path, root)

        clipped = None
        for budget in (2_000, 1_500, 1_000, 750, 500, 350, 250, 175, 125):
            result, envelope = self._modern_packet_call(
                session, "bundle", {"count": 2}, budget,
            )
            if result.get("isError") or not envelope.get("ok"):
                continue
            data = envelope.get("data") or {}
            omissions = data.get("omissions") or {}
            sections = omissions.get("sections") or {}
            if data.get("bundles") and data.get("truncated") and sections:
                clipped = (envelope, data)
                break

        self.assertIsNotNone(
            clipped,
            "MCP did not return an emitted bundle with budget omissions",
        )
        envelope, data = clipped
        self.assertTrue(data.get("truncated"), {"tool": "bundle", "data_truncated": data.get("truncated")})
        self.assertTrue(envelope.get("truncated"), {"tool": "bundle", "truncated": envelope.get("truncated")})
        self.assertTrue(data["bundles"], {"tool": "bundle", "bundles": data.get("bundles")})
        sections = data["omissions"].get("sections") or {}
        self.assertTrue(sections, {"tool": "bundle", "sections": sections})
        self.assertTrue(all(count > 0 for count in sections.values()), sections)

    def test_modern_below_minimum_refuses_before_stale_refresh(self) -> None:
        tmp, db_path = test_bundle_budget_ledger.BundleBudgetLedgerTests._store(self)
        root = Path(tmp.name)
        conn = connect(db_path)
        try:
            conn.execute(
                "UPDATE sync_state SET last_full_sync_at = ?, last_incr_sync_at = ? "
                "WHERE repo = ?",
                ("2020-01-01T00:00:00Z", "2020-01-01T00:00:00Z", REPO),
            )
            conn.commit()
        finally:
            conn.close()

        started = threading.Event()
        release = threading.Event()
        invocations: list[tuple[str, str]] = []
        calls_lock = threading.Lock()

        def fake_sync(db: Path, repo: str) -> int:
            with calls_lock:
                invocations.append((str(db), repo))
            started.set()
            release.wait(5)
            return 0

        session = self._mcp_session(
            db_path, root, stale_after_s=0, sync_runner=fake_sync,
        )
        # Run before session shutdown on every assertion path, then confirm
        # the server's owned refresh job has settled before the temp store is
        # removed.
        def release_and_join() -> None:
            release.set()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                jobs = mcp_server._jobs_snapshot(str(db_path))
                if not any(job.get("state") == "running" for job in jobs):
                    return
                time.sleep(0.02)
            self.fail("fixture refresh job did not terminate")

        self.addCleanup(release_and_join)
        for tool, arguments in (
            ("brief", {"number": 401}),
            ("bundle", {"count": 2}),
        ):
            with self.subTest(tool=tool):
                result, envelope = self._modern_packet_call(
                    session, tool, arguments, 1,
                )
                self.assertTrue(result.get("isError"), {"tool": tool, "error": envelope.get("error")})
                error = envelope.get("error") or {}
                self.assertEqual(error.get("code"), "bad_request", {"tool": tool, "error": error})
                self.assertIn("minimum", error.get("message", "").lower())
                self.assertEqual(
                    mcp_server._jobs_snapshot(str(db_path)), [],
                    {"tool": tool, "jobs": mcp_server._jobs_snapshot(str(db_path))},
                )
                with calls_lock:
                    self.assertEqual(invocations, [], {"tool": tool, "refresh_calls": len(invocations)})

        result, envelope = self._modern_packet_call(
            session, "brief", {"number": 401}, 4000,
        )
        self.assertFalse(result.get("isError", False), {"tool": "brief", "error": envelope.get("error")})
        self.assertTrue(envelope.get("ok"), {"tool": "brief", "ok": envelope.get("ok")})
        self.assertTrue(started.wait(5), "valid stale brief never entered the fake sync runner")
        with calls_lock:
            self.assertEqual(invocations, [(str(db_path), REPO)])


if __name__ == "__main__":
    unittest.main()
