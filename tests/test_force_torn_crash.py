from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from fixtures import REPO, TempDBTest, issue
from zaxbygraph import store
from zaxbygraph.cli import _freshness as cli_freshness
from zaxbygraph.db import connect
from zaxbygraph.resolve import _freshness as resolve_freshness


class ForceTornCrashCoverage(TempDBTest):
    def test_force_reset_crash_cannot_advertise_complete(self) -> None:
        self.src.add_issue(issue(1))
        self.sync()
        store.write_pending(self.conn, REPO, [1], "torn")
        self.conn.execute(
            "UPDATE sync_state SET last_error = ? WHERE repo = ?",
            ("earlier targeted retry failed", REPO),
        )
        self.conn.commit()
        prior = self.conn.execute(
            "SELECT issues_since, full_sync_pending, listing_floor_active "
            "FROM sync_state WHERE repo = ?", (REPO,),
        ).fetchone()
        self.assertIsNotNone(prior["issues_since"])
        self.assertFalse(prior["full_sync_pending"])
        self.assertFalse(prior["listing_floor_active"])
        self.conn.close()

        child = r'''
import os
import sqlite3
import sys
from zaxbygraph.sync import sync_repo

class CrashAfterReset(sqlite3.Connection):
    def commit(self):
        super().commit()
        row = self.execute(
            "SELECT issues_since FROM sync_state WHERE repo = ?", (sys.argv[2],)
        ).fetchone()
        if row is not None and row["issues_since"] is None:
            os._exit(73)

conn = sqlite3.connect(sys.argv[1], factory=CrashAfterReset)
conn.row_factory = sqlite3.Row
conn.execute("PRAGMA foreign_keys = ON")
sync_repo(conn, object(), sys.argv[2], force=True)
raise SystemExit(74)
'''
        result = subprocess.run(
            [sys.executable, "-B", "-c", child, str(self.db_path), REPO],
            cwd=Path(__file__).resolve().parents[1],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=20, check=False,
        )
        self.assertEqual(result.returncode, 73, "child did not crash after reset commit")
        self.conn = connect(self.db_path)
        state = self.conn.execute(
            "SELECT issues_since, last_error FROM sync_state WHERE repo = ?", (REPO,),
        ).fetchone()
        self.assertIsNone(state["issues_since"])
        self.assertIsNone(state["last_error"])
        self.assertEqual(store.pending_numbers(self.conn, REPO, "torn")["torn"], [1])
        self.assertFalse(
            cli_freshness(self.conn, REPO)["complete"],
            "interrupted force run advertised complete",
        )
        self.assertFalse(resolve_freshness(self.conn, REPO)["complete"])
