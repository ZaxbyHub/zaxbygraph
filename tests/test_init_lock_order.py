"""Cross-process migration and expired owner records for issue #214."""
from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from fixtures import REPO
from test_claim_cmd import _run_cli
from zaxbygraph import cli, sync
from zaxbygraph.db import SCHEMA_VERSION, connect, init_schema


_CHILD = """
import os
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from zaxbygraph.sync import acquire_sync_lock

lock = None
if sys.argv[4] == "hold":
    lock = acquire_sync_lock(Path(sys.argv[2]))
    assert lock is not None
try:
    ready = Path(sys.argv[3])
    temporary = ready.with_suffix(".writing")
    temporary.write_text(str(os.getpid()), encoding="ascii")
    temporary.replace(ready)
    sys.stdin.buffer.read(1)
finally:
    if lock is not None:
        lock.release_owned()
"""


def _interpreter_pid(path):
    # A Windows venv launcher may start the interpreter in a second process.
    return int(path.with_suffix(".ready").read_text(encoding="ascii"))


@contextmanager
def _child(path, *, hold):
    ready = path.with_suffix(".ready")
    src = Path(sync.__file__).resolve().parents[1]
    with subprocess.Popen(
        [sys.executable, "-IB", "-c", _CHILD, str(src), str(path), str(ready),
         "hold" if hold else "idle"],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ) as child:
        try:
            deadline = time.monotonic() + 15
            while not ready.exists():
                assert child.poll() is None, "lock fixture child exited during setup"
                assert time.monotonic() < deadline, "lock fixture child did not start"
                time.sleep(0.01)
            yield child
        finally:
            child.stdin.close()
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=5)
                raise
        assert child.returncode == 0


def test_no_migration():
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "store.db"
        conn = connect(path)
        previous = int(SCHEMA_VERSION) - 1
        try:
            init_schema(conn)
            conn.execute(f"PRAGMA user_version = {previous}")
            conn.commit()
        finally:
            conn.close()

        with _child(path, hold=True) as owner, \
                patch.object(cli, "_preflight_gh", return_value=("ok", None)), \
                patch.object(cli, "_sync_core") as run:
            code, out, err = _run_cli([
                "init", "--repo", REPO, "--db", str(path), "--format", "json",
            ])
            reader = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
            try:
                actual = reader.execute("PRAGMA user_version").fetchone()[0]
            finally:
                reader.close()
            assert actual == previous, "init migrated the store while another holder syncs"
            assert code == 0, (out, err)
            data = json.loads(out)["data"]
            assert data["joined"] and data["mcp"] and data["mcp_clients"]
            run.assert_not_called()
            assert owner.poll() is None
            assert sync.read_lock_observer(path)["pid"] == _interpreter_pid(path)


def test_reused_pid():
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "store.db"
        with _child(path, hold=False) as unrelated:
            stale = {"host": socket.gethostname(), "pid": _interpreter_pid(path),
                     "started_at": "2020-01-01T00:00:00Z"}
            lockfile = sync.lock_path_for(path)
            lockfile.write_bytes(b"\x00" + json.dumps(stale).encode("utf-8"))
            lock = sync.acquire_sync_lock(path)
            assert lock is not None, "the operating system lock is free, but the id blocks it"
            try:
                assert sync.read_lock_observer(path)["pid"] == os.getpid()
                assert unrelated.poll() is None
            finally:
                lock.release_owned()
            assert sync.read_lock_observer(path) is None


def load_tests(loader, tests, pattern):
    for fn in (test_no_migration, test_reused_pid):
        tests.addTest(unittest.FunctionTestCase(fn))
    return tests
