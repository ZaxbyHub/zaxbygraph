"""Issue #161 AC3: a reader rechecks freshness after waiting for a writer."""

from __future__ import annotations

import io
import json
import sqlite3
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from unittest.mock import patch

from fixtures import REPO, TempDBTest, issue
from zaxbygraph.sync import acquire_sync_lock


class FreshReadAfterWaitTests(TempDBTest):
    def test_reader_uses_writer_result_without_redundant_refresh(self) -> None:
        from zaxbygraph import cli as cli_module

        # The fixture store starts with an old watermark, so the read must
        # refresh unless a writer completes while it waits for the real lock.
        self.src.add_issue(issue(1, title="cached row"))
        self.sync()
        self.conn.execute(
            "UPDATE sync_state SET last_incr_sync_at = ?, last_full_sync_at = ? "
            "WHERE repo = ?", ("2000-01-01T00:00:00Z", "2000-01-01T00:00:00Z", REPO),
        )
        self.conn.commit()
        owner = acquire_sync_lock(self.db_path)
        self.assertIsNotNone(owner)
        ticks = [0.0]
        released = [False]
        writes = []
        original_acquire = acquire_sync_lock

        def complete_writer_during_wait(seconds: float) -> None:
            ticks[0] += seconds
            if released[0]:
                return
            released[0] = True
            owner.release_owned()
            writer = original_acquire(self.db_path)
            self.assertIsNotNone(writer)
            try:
                stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                conn = sqlite3.connect(self.db_path)
                try:
                    conn.execute(
                        "UPDATE sync_state SET last_incr_sync_at = ?, "
                        "last_full_sync_at = ?, full_sync_pending = 0, last_error = NULL "
                        "WHERE repo = ?", (stamp, stamp, REPO),
                    )
                    conn.commit()
                    writes.append(conn.total_changes)
                finally:
                    conn.close()
            finally:
                writer.release_owned()

        out, err = io.StringIO(), io.StringIO()
        try:
            with patch("zaxbygraph.sync.time.monotonic", side_effect=lambda: ticks[0]), \
                    patch("zaxbygraph.sync.time.sleep", side_effect=complete_writer_during_wait), \
                    patch("zaxbygraph.sync._FAULT_REPROBE_PAUSE", 0), \
                    patch.object(cli_module, "_run_refresh_sync", side_effect=AssertionError("redundant refresh")) as refresh, \
                    redirect_stdout(out), redirect_stderr(err):
                code = cli_module.main([
                    "status", "--repo", REPO, "--db", str(self.db_path),
                    "--max-age", "60", "--wait-timeout", "5", "--format", "json",
                ])
        finally:
            if not released[0]:
                owner.release_owned()

        self.assertEqual(code, 0, err.getvalue())
        self.assertEqual(len(writes), 1, "the contending writer must commit under the real lock")
        refresh.assert_not_called()
        result = json.loads(out.getvalue())
        freshness = result.get("freshness") or {}
        self.assertTrue(freshness.get("complete"), result)
        self.assertLessEqual(freshness.get("age_s", 10**9), 60, result)
        counts = result.get("data", {}).get("counts", [])
        self.assertEqual(sum(row.get("c", 0) for row in counts), 1, result)


if __name__ == "__main__":
    unittest.main()
