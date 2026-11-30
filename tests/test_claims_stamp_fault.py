"""Storage faults in claim anchors and gate reads fail closed."""
from __future__ import annotations

import io
import json
import sqlite3
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

import zaxbygraph.cli as cli_mod
import zaxbygraph.mcp_server as mcp_server
from fixtures import REPO, ts
from test_claims_proof_fault import _FaultingConnection
from test_claims_targeted_anchor import CLAIMED, _TargetedRefreshBase
from test_mcp import McpSession, pin_env_for, tool_envelope
from zaxbygraph.claims import claims_gate_by_number, claims_listing, load_claims_config
from zaxbygraph.cli import main


STAMP_SQL = "SELECT last_incr_sync_at, last_full_sync_at FROM sync_state"
OPEN_NUMBERS_SQL = "SELECT number FROM items WHERE repo = ? AND kind = 'issue'"


class ClaimStampFaultTests(_TargetedRefreshBase):
    def _faulting_opener(self, fragment: str, fault: sqlite3.Error):
        real_open = cli_mod.open_existing

        def open_faulting(path):
            return _FaultingConnection(real_open(path), fragment, fault)

        return open_faulting

    def _run_cli(self, argv: list[str], fragment: str, fault: sqlite3.Error):
        out, err = io.StringIO(), io.StringIO()
        opener = self._faulting_opener(fragment, fault)
        with (
            redirect_stdout(out),
            redirect_stderr(err),
            patch.object(cli_mod, "open_existing", opener),
        ):
            code = main(argv)
        try:
            envelope = json.loads(out.getvalue())
        except ValueError:
            self.fail(
                f"FAULT: command must return a JSON envelope; exit={code}, "
                f"stdout={out.getvalue()[:300]!r}, stderr={err.getvalue()[:300]!r}"
            )
        return code, envelope

    def _assert_cli_unreadable(self, argv: list[str], fragment: str) -> None:
        fault = sqlite3.OperationalError("database is locked")
        code, envelope = self._run_cli(argv, fragment, fault)
        self.assertNotEqual(code, 0, f"FAULT: {argv[0]} must exit nonzero: {envelope}")
        self.assertIs(envelope.get("ok"), False, f"FAULT: failure envelope: {envelope}")
        self.assertEqual(
            (envelope.get("error") or {}).get("code"),
            "store_unreadable",
            f"FAULT: coded storage error: {envelope}",
        )

    def _assert_mcp_unreadable(self, tool: str, fragment: str) -> None:
        pin_env_for(self, self.root, db=self.db_path)
        opener = self._faulting_opener(fragment, sqlite3.OperationalError("database is locked"))
        with patch.object(mcp_server, "open_existing", opener):
            session = McpSession(
                self,
                cwd=str(self.root),
                repo=REPO,
                db=str(self.db_path),
                stale_after_s=10**9,
            )
            self.addCleanup(session.stop)
            session.initialize()
            result, envelope = tool_envelope(
                self,
                session.call_tool(
                    tool,
                    {"repo": REPO, **({"include_gated": True} if tool == "triage" else {})},
                ),
                f"STAMP-FAULT-MCP-{tool.upper()}",
            )
        self.assertIs(result.get("isError"), True, f"FAULT: MCP {tool} marks error: {envelope}")
        self.assertIs(envelope.get("ok"), False, f"FAULT: MCP failure envelope: {envelope}")
        self.assertEqual(
            (envelope.get("error") or {}).get("code"),
            "store_unreadable",
            f"FAULT: MCP coded storage error: {envelope}",
        )

    def _claims_argv(self) -> list[str]:
        return ["claims", "--repo", REPO, "--db", str(self.db_path), "--format", "json"]

    def _triage_argv(self) -> list[str]:
        return [
            "triage", "--include-gated", "--repo", REPO,
            "--db", str(self.db_path), "--format", "json",
        ]

    def _build_live_claim(self, *, names_issue: bool = False) -> None:
        from test_claims_targeted_anchor import T1, ISSUE_UPDATED_AT, REFRESH_FINISH

        self._build_store(
            claim_at=T1,
            issue_updated_at=ISSUE_UPDATED_AT,
            refresh_finish=REFRESH_FINISH,
        )
        if names_issue:
            self.conn.execute(
                "UPDATE comments SET body = ? WHERE repo = ? AND number = ?"
                " AND kind = 'issue_comment'",
                (
                    "**Agent claim:** session=TARGETED-ANCHOR-TOKEN-0001"
                    " issues=#6 Working this issue now.",
                    REPO,
                    CLAIMED,
                ),
            )
            self.conn.commit()

    def test_stamp_query_fault_is_reported(self) -> None:
        self._build_live_claim()
        cfg = load_claims_config()
        fault = sqlite3.OperationalError("database is locked")
        conn = _FaultingConnection(self.conn, STAMP_SQL, fault)
        for operation in (
            lambda: claims_listing(conn, REPO, cfg),
            lambda: claims_gate_by_number(conn, REPO, cfg),
        ):
            with self.assertRaises(sqlite3.OperationalError) as raised:
                operation()
            self.assertIs(raised.exception, fault, "the original SQLite exception propagates")

        for argv in (self._claims_argv(), self._triage_argv()):
            self._assert_cli_unreadable(argv, STAMP_SQL)
        for tool in ("claims", "triage"):
            self._assert_mcp_unreadable(tool, STAMP_SQL)

    def test_open_numbers_fault_is_reported(self) -> None:
        self._build_live_claim(names_issue=True)
        cfg = load_claims_config()
        fault = sqlite3.OperationalError("database is locked")
        conn = _FaultingConnection(self.conn, OPEN_NUMBERS_SQL, fault)
        with self.assertRaises(sqlite3.OperationalError) as raised:
            claims_gate_by_number(conn, REPO, cfg)
        self.assertIs(raised.exception, fault, "the original SQLite exception propagates")

        self._assert_cli_unreadable(self._triage_argv(), OPEN_NUMBERS_SQL)
        self._assert_mcp_unreadable("triage", OPEN_NUMBERS_SQL)
