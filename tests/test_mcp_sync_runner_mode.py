"""The sync registry must distinguish isolated refreshes from explicit syncs.

The runners are blocked on an event so this exercises the real in-flight job
registry without a database, GitHub, or subprocess.
"""
from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path

from zaxbygraph import mcp_server


class SyncRunnerModeRegistryTests(unittest.TestCase):
    def test_different_runner_modes_do_not_join_same_request(self) -> None:
        for first_mode, second_mode in (("isolated", "plain"), ("plain", "isolated")):
            with self.subTest(first_mode=first_mode, second_mode=second_mode):
                self._assert_mode_pair_is_not_joined(first_mode, second_mode)

    def _assert_mode_pair_is_not_joined(self, first_mode: str, second_mode: str) -> None:
        entered = threading.Event()
        release = threading.Event()

        def controlled_runner(_db_path: Path, _slug: str) -> None:
            entered.set()
            release.wait(5)

        isolated_runner = mcp_server._isolated_refresh_runner(controlled_runner)
        runners = {"isolated": isolated_runner, "plain": controlled_runner}
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "graph.sqlite3"
            try:
                first_id, _first_joined = mcp_server._start_job(
                    db_path,
                    "owner/repo",
                    runners[first_mode],
                )
                self.assertTrue(entered.wait(2), "in-flight runner did not start")

                # Same mode and otherwise identical request may join the live job.
                joined_id, _joined = mcp_server._start_job(
                    db_path,
                    "owner/repo",
                    runners[first_mode],
                )
                self.assertEqual(joined_id, first_id)

                # A different runner has the same repo/options but a different
                # failure contract, so it must get sync_busy instead of joining.
                try:
                    mcp_server._start_job(
                        db_path,
                        "owner/repo",
                        runners[second_mode],
                    )
                except mcp_server.ToolError as exc:
                    self.assertEqual(exc.code_key, "sync_busy")
                else:
                    self.fail(
                        f"{second_mode} runner joined in-flight {first_mode} runner"
                    )
            finally:
                release.set()
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    with mcp_server._JOBS_LOCK:
                        job = next(
                            (row for row in mcp_server._JOBS.values()
                             if row["db_path"] == str(db_path)),
                            None,
                        )
                        if job is None or job["state"] in ("done", "failed"):
                            break
                    time.sleep(0.01)


if __name__ == "__main__":
    unittest.main()
