"""Timeout errors keep the store identity and leave a contending writer alone."""
import io
import json
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from fixtures import REPO, TempDBTest, issue
from zaxbygraph.cli import main
from zaxbygraph.sync import acquire_sync_lock, read_lock_observer


class WaitStoreIdentityTests(TempDBTest):
    def test_inferred_stale_store_is_identified_on_busy_read(self):
        self.src.add_issue(issue(1))
        self.sync()
        self.conn.execute(
            "UPDATE sync_state SET full_sync_pending = 1, "
            "last_incr_sync_at = '2000-01-01T00:00:00Z', "
            "last_full_sync_at = '2000-01-01T00:00:00Z' WHERE repo = ?", (REPO,)
        )
        self.conn.commit()
        before = tuple(self.conn.execute("SELECT * FROM sync_state").fetchone())
        owner = acquire_sync_lock(self.db_path)
        self.assertIsNotNone(owner)
        try:
            lock_payload = read_lock_observer(self.db_path)
            out = io.StringIO()
            with patch("zaxbygraph.cli.remote_info", return_value=("github.com", REPO)), \
                    patch("zaxbygraph.cli.resolve_db", return_value=(self.db_path, [])), \
                    redirect_stdout(out), redirect_stderr(io.StringIO()):
                code = main([
                    "status", "--max-age", "0", "--wait-timeout", "0", "--format", "json",
                ])
            self.assertEqual(code, 1)
            answer = json.loads(out.getvalue())
            self.assertEqual(answer["repo"], REPO)
            self.assertEqual(answer["db"], str(self.db_path))
            self.assertEqual(answer["error"]["code"], "sync_busy")
            self.assertFalse(answer["freshness"]["complete"])
            self.assertEqual(read_lock_observer(self.db_path), lock_payload)
            self.assertEqual(tuple(self.conn.execute("SELECT * FROM sync_state").fetchone()), before)
        finally:
            owner.release_owned()

    def test_timeout_requires_an_explicit_wait_contract(self):
        for command in ("status", "sync"):
            with self.subTest(command=command):
                out = io.StringIO()
                with redirect_stdout(out), redirect_stderr(io.StringIO()):
                    code = main([
                        command, "--repo", REPO, "--db", str(self.db_path),
                        "--wait-timeout", "1", "--format", "json",
                    ])
                self.assertEqual(code, 2)
                self.assertEqual(json.loads(out.getvalue())["error"]["code"], "bad_request")
