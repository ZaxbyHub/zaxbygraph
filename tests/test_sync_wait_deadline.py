"""Issue #161 AC2: an explicit sync wait deadline reports busy safely."""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from fixtures import REPO, TempDBTest
from zaxbygraph.sync import _observe_lock_file, acquire_sync_lock, lock_path_for


class SyncWaitDeadlineTests(TempDBTest):
    def test_expired_wait_reports_busy_without_touching_writer_or_watermark(self) -> None:
        from zaxbygraph.cli import main

        self.src.add_issue({
            "id": 101, "number": 1, "node_id": "I_1", "title": "one",
            "body": "", "state": "open", "user": {"login": "alice"},
            "labels": [], "comments": 0, "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z", "closed_at": None,
            "locked": False, "html_url": "https://example.invalid/1", "url": "u",
        })
        self.sync()
        before = self.conn.execute(
            "SELECT issues_since, last_incr_sync_at, last_error, full_sync_pending "
            "FROM sync_state WHERE repo = ?", (REPO,),
        ).fetchone()

        owner = acquire_sync_lock(self.db_path)
        self.assertIsNotNone(owner)
        lock_path = lock_path_for(self.db_path)
        owner_payload = _observe_lock_file(lock_path)
        ticks = [0.0]

        def advance(seconds: float) -> None:
            ticks[0] += seconds

        out, err = io.StringIO(), io.StringIO()
        try:
            with patch("zaxbygraph.sync.time.monotonic", side_effect=lambda: ticks[0]), \
                    patch("zaxbygraph.sync.time.sleep", side_effect=advance), \
                    patch("zaxbygraph.sync._FAULT_REPROBE_PAUSE", 0), \
                    redirect_stdout(out), redirect_stderr(err):
                code = main([
                    "sync", "--repo", REPO, "--db", str(self.db_path), "--wait",
                    "--wait-timeout", "0", "--format", "json",
                ])
            self.assertEqual(_observe_lock_file(lock_path), owner_payload)
        finally:
            owner.release_owned()

        self.assertNotEqual(code, 0, f"expired wait must not report success: {out.getvalue()}")
        result = json.loads(out.getvalue())
        failure = result.get("error") or {}
        self.assertEqual(failure.get("code"), "sync_busy", result)
        self.assertIn("retry", str(failure).lower())
        self.assertNotIn('"joined": true', out.getvalue())
        after = self.conn.execute(
            "SELECT issues_since, last_incr_sync_at, last_error, full_sync_pending "
            "FROM sync_state WHERE repo = ?", (REPO,),
        ).fetchone()
        self.assertEqual(tuple(after), tuple(before))

    def test_sync_without_wait_keeps_immediate_join_result(self) -> None:
        from zaxbygraph.cli import main

        self.src.add_issue({
            "id": 101, "number": 1, "node_id": "I_1", "title": "one",
            "body": "", "state": "open", "user": {"login": "alice"},
            "labels": [], "comments": 0, "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z", "closed_at": None,
            "locked": False, "html_url": "https://example.invalid/1", "url": "u",
        })
        self.sync()
        owner = acquire_sync_lock(self.db_path)
        self.assertIsNotNone(owner)
        lock_path = lock_path_for(self.db_path)
        owner_payload = _observe_lock_file(lock_path)
        out, err = io.StringIO(), io.StringIO()
        try:
            with redirect_stdout(out), redirect_stderr(err):
                code = main([
                    "sync", "--repo", REPO, "--db", str(self.db_path),
                    "--format", "json",
                ])
            result = json.loads(out.getvalue())
            self.assertTrue(result.get("data", {}).get("joined"), result)
            self.assertEqual(_observe_lock_file(lock_path), owner_payload)
        finally:
            owner.release_owned()

        self.assertEqual(code, 0, err.getvalue())


if __name__ == "__main__":
    unittest.main()
