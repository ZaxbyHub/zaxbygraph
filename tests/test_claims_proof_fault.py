"""Storage faults while reading claim observation proofs fail closed.

The edge module pins non-fault history loss: ``HistoryLossStaysInactiveTests``
covers no eligible row and unreadable/empty ``fetched_at``; ``UpdatedAtProofTests``
covers a NULL ``updated_at``. A failed proof query is different: callers must
report the unreadable store rather than silently turning the claim inactive.
"""
from __future__ import annotations

import io
import json
import sqlite3
import unittest
from contextlib import redirect_stderr, redirect_stdout

from fixtures import REPO, ts
from test_claims_targeted_anchor import CLAIMED, _TargetedRefreshBase
from test_mcp import McpSession, pin_env_for, tool_envelope
from zaxbygraph.cli import main
from zaxbygraph.db import init_schema
from zaxbygraph.claims import claims_gate_by_number, claims_listing, load_claims_config


class _FaultingConnection:
    """Delegate to a real connection except for one selected SQL read."""

    def __init__(self, conn, sql_fragment: str, error: sqlite3.Error) -> None:
        self._conn = conn
        self._sql_fragment = sql_fragment.lower()
        self._error = error

    def execute(self, sql: str, parameters=()):
        if self._sql_fragment in sql.lower():
            raise self._error
        return self._conn.execute(sql, parameters)

    def __getattr__(self, name: str):
        return getattr(self._conn, name)


class ClaimProofFaultTests(_TargetedRefreshBase):
    def _build_claim_fixture(self, *, proven: bool) -> None:
        # Restore the schema between subtests after the previous one drops this
        # table; the failure must occur on the read, not during fixture ingest.
        init_schema(self.conn)
        self._build_store(
            claim_at=ts(600),
            issue_updated_at=ts(610) if proven else ts(590),
            refresh_finish=ts(660) if proven else ts(300),
        )

    def _run_json_command(self, argv: list[str]) -> tuple[int, dict, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(argv)
        try:
            envelope = json.loads(out.getvalue())
        except ValueError:
            self.fail(
                f"PROOF-FAULT: command must return a JSON envelope; "
                f"exit={code}, stdout={out.getvalue()[:300]!r}, stderr={err.getvalue()[:300]!r}"
            )
        return code, envelope, err.getvalue()

    def _remove_fetch_log(self) -> None:
        self.conn.execute("DROP TABLE fetch_log")
        self.conn.commit()

    def _assert_unreadable_envelope(self, argv: list[str], tag: str) -> None:
        code, envelope, stderr = self._run_json_command(argv)
        self.assertNotEqual(code, 0, f"{tag}: storage fault must have nonzero exit; {envelope}")
        self.assertIs(envelope.get("ok"), False, f"{tag}: failure envelope; {envelope}")
        error = envelope.get("error") or {}
        self.assertEqual(error.get("code"), "store_unreadable", f"{tag}: coded error; {envelope}")
        self.assertIn(
            "fetch_log",
            error.get("message", ""),
            f"{tag}: message identifies the failed proof table; error={error}, stderr={stderr!r}",
        )

    def test_missing_fetch_table_is_reported_by_claims_and_triage(self) -> None:
        """Both proof states and both CLI surfaces must report the storage fault."""
        for proven in (True, False):
            self._build_claim_fixture(proven=proven)
            cfg = load_claims_config()
            before = claims_listing(self.conn, REPO, cfg)["claims"]
            entry = next(claim for claim in before if claim.get("number") == CLAIMED)
            self.assertIs(
                entry.get("active"), proven,
                f"FIXTURE: proven={proven} establishes the intended proof state; {entry}",
            )
            self._remove_fetch_log()
            for name, argv in (
                (
                    "claims",
                    ["claims", "--repo", REPO, "--db", str(self.db_path), "--format", "json"],
                ),
                (
                    "triage",
                    [
                        "triage", "--include-gated", "--repo", REPO,
                        "--db", str(self.db_path), "--format", "json",
                    ],
                ),
            ):
                with self.subTest(proven=proven, command=name):
                    self._assert_unreadable_envelope(
                        argv, f"CLI-{name.upper()} proven={proven}"
                    )

    def test_fetch_log_operational_error_propagates_from_listing_and_gate(self) -> None:
        self._build_claim_fixture(proven=True)
        cfg = load_claims_config()
        fault = sqlite3.OperationalError("database is locked")
        conn = _FaultingConnection(self.conn, "from fetch_log", fault)

        for name, operation in (
            ("listing", lambda: claims_listing(conn, REPO, cfg)),
            ("gate", lambda: claims_gate_by_number(conn, REPO, cfg)),
        ):
            with self.subTest(operation=name):
                with self.assertRaises(sqlite3.OperationalError) as raised:
                    operation()
                self.assertIs(raised.exception, fault, "the original SQLite exception propagates")

    def test_updated_at_operational_error_propagates_on_lagging_clock(self) -> None:
        """A readable fetch does not make an error in the second proof query harmless."""
        self._build_store(
            claim_at=ts(600), issue_updated_at=ts(610), refresh_finish=ts(300)
        )
        cfg = load_claims_config()
        fault = sqlite3.OperationalError("database is locked")
        conn = _FaultingConnection(conn=self.conn, sql_fragment="select updated_at from items", error=fault)
        entry = next(
            claim for claim in claims_listing(self.conn, REPO, cfg)["claims"]
            if claim.get("number") == CLAIMED
        )
        self.assertIs(
            entry.get("active"), True,
            f"FIXTURE: lagging-clock claim needs an eligible fetch proof; {entry}",
        )
        self.assertIsNotNone(
            claims_gate_by_number(self.conn, REPO, cfg).get(CLAIMED),
            "FIXTURE: gate fixture must contain the claim before fault injection",
        )

        for name, operation in (
            ("listing", lambda: claims_listing(conn, REPO, cfg)),
            ("gate", lambda: claims_gate_by_number(conn, REPO, cfg)),
        ):
            with self.subTest(operation=name):
                with self.assertRaises(sqlite3.OperationalError) as raised:
                    operation()
                self.assertIs(raised.exception, fault, "the original SQLite exception propagates")

    def test_mcp_claims_reports_missing_fetch_table(self) -> None:
        self._build_claim_fixture(proven=True)
        self._remove_fetch_log()
        pin_env_for(self, self.root, db=self.db_path)
        session = McpSession(
            self, cwd=str(self.root), repo=REPO, db=str(self.db_path), stale_after_s=10**9
        )
        self.addCleanup(session.stop)
        session.initialize()

        result, envelope = tool_envelope(
            self, session.call_tool("claims", {"repo": REPO}), "PROOF-FAULT-MCP"
        )
        self.assertIs(result.get("isError"), True, "MCP claims marks the storage fault as an error")
        error = envelope.get("error") or {}
        self.assertEqual(error.get("code"), "store_unreadable", f"MCP coded error; {envelope}")
        self.assertIn("fetch_log", error.get("message", ""), f"MCP identifies the failed table; {error}")



if __name__ == "__main__":
    unittest.main()
