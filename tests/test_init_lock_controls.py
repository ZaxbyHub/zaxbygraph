"""Additional lock-first init and retry controls (issue #214)."""
import contextlib
import io
import json
import socket
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from zaxbygraph import cli, sync
from zaxbygraph.db import CURRENT_USER_VERSION, connect, init_schema
from test_init_lock_order import _child


class InitLockControls(unittest.TestCase):
    def run_init(self, path):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            with patch.object(cli, "_preflight_gh", return_value=("ok", None)):
                code = cli.main(["init", "--repo", "owner/repo", "--db", str(path),
                                 "--format", "json"])
        return code, json.loads(out.getvalue()), err.getvalue()

    def test_join_is_read_only_for_absent_old_and_new_stores(self):
        for version in (None, CURRENT_USER_VERSION - 1, CURRENT_USER_VERSION + 1):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "store.db"
                if version is not None:
                    conn = connect(path)
                    init_schema(conn)
                    conn.execute(f"PRAGMA user_version = {version}")
                    conn.close()
                with _child(path, hold=True), patch.object(cli, "connect") as writable, \
                        patch.object(cli, "_sync_core") as run:
                    code, result, _ = self.run_init(path)
                    writable.assert_not_called()
                    run.assert_not_called()
                    if version is not None and version > CURRENT_USER_VERSION:
                        self.assertEqual(code, 2)
                        self.assertEqual(result["error"]["code"], "environment_guard")
                    else:
                        self.assertEqual(code, 0)
                        self.assertTrue(result["data"]["joined"])
                        self.assertTrue(result["data"]["mcp"])
                        self.assertTrue(result["data"]["mcp_clients"])
                if version is None:
                    self.assertFalse(path.exists())
                else:
                    with contextlib.closing(sqlite3.connect(path)) as conn:
                        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], version)

    def test_parent_creation_and_lock_release_after_failures(self):
        for phase in ("connect", "schema", "sync"):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "new" / "store.db"
                with patch.object(cli, {"connect": "connect", "schema": "init_schema",
                                        "sync": "_sync_core"}[phase],
                                  side_effect=OSError("injected storage failure")):
                    code, result, _ = self.run_init(path)
                self.assertEqual(code, 1)
                self.assertFalse(result["ok"])
                self.assertIn("injected storage failure", result["error"]["message"])
                self.assertTrue(path.parent.is_dir())
                lock = sync.acquire_sync_lock(path)
                self.assertIsNotNone(lock)
                lock.release_owned()

    def test_retry_probe_does_not_steal_foreign_record(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "store.db"
            lock_path = sync.lock_path_for(path)
            payload = {"pid": 1, "host": "foreign-" + socket.gethostname(),
                       "started_at": "then"}
            raw = b"\x00" + json.dumps(payload).encode("utf-8")
            lock_path.write_bytes(raw)
            real = sync._lock_range
            calls = 0
            def first_fails(fd):
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise BlockingIOError("injected first probe")
                return real(fd)
            with patch.object(sync, "_lock_range", side_effect=first_fails), \
                    patch.object(sync, "_FAULT_REPROBE_PAUSE", 0):
                self.assertIsNone(sync.acquire_sync_lock(path))
            self.assertEqual(calls, 2)
            self.assertEqual(lock_path.read_bytes(), raw)


if __name__ == "__main__":
    unittest.main()
