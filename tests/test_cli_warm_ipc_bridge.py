"""Cold and warm read parity for #164, including real cross-process IPC."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing, contextmanager, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from fixtures import REPO, FakeGitHubSource, issue, sync_repo
from zaxbygraph import cli
from zaxbygraph.db import connect, init_schema


def seed(path, title="Maple café"):
    source = FakeGitHubSource()
    source.add_issue(issue(7, title=title, body="A sufficiently long body."))
    source.comment_on(7, "First reply")
    source.comment_on(7, "Second reply")
    source.add_issue(issue(8, title="Maple leaf"))
    with closing(connect(path)) as conn:
        init_schema(conn)
        sync_repo(conn, source, REPO)


class FixedClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2030, 1, 1, tzinfo=timezone.utc).astimezone(tz)


def run_cli(db, session, *args, fmt="json", enabled=True):
    # Pin the caller's clock so the synced= field is compared byte for byte.
    env = {"ZAXBYGRAPH_IPC": "1" if enabled else "0",
           "ZAXBYGRAPH_IPC_SESSION": session}
    out, err = io.StringIO(), io.StringIO()
    with (patch.dict(os.environ, env), patch.object(cli, "datetime", FixedClock),
          redirect_stdout(out), redirect_stderr(err)):
        code = cli.main([*args, "--repo", REPO, "--db", str(db), "--format", fmt])
    return code, out.getvalue(), err.getvalue()


@contextmanager
def foreground(db):
    from zaxbygraph import warm_ipc

    # No inherited stdin or network dependency. A single bounded record
    # announces the ready session before a client can use it.
    with tempfile.TemporaryDirectory() as folder:
        ready = Path(folder) / "ready"
        with ready.open("xb") as stdout:
            proc = subprocess.Popen(
                [sys.executable, "-B", "-m", "zaxbygraph", "mcp", "--warm-read",
                 "--db", str(db), "--repo", REPO],
                stdin=subprocess.DEVNULL, stdout=stdout, stderr=subprocess.DEVNULL,
                env={**os.environ, "ZAXBYGRAPH_IPC": "1"},
            )
        session = None
        try:
            deadline = time.monotonic() + 15
            while True:
                if proc.poll() is not None or time.monotonic() > deadline:
                    raise AssertionError("warm-read server did not become ready")
                with ready.open("rb") as handle:
                    record = handle.read(1025)
                if len(record) > 1024:
                    raise AssertionError("oversized session announcement")
                if record.endswith(b"\n"):
                    break
                time.sleep(0.01)
            session = json.loads(record)["session"]
            assert isinstance(session, str) and session
            yield session, proc
        finally:
            try:
                if proc.poll() is None and session:
                    if not warm_ipc.close_session(session):
                        raise AssertionError("explicit close was not acknowledged")
                    if proc.wait(timeout=5) != 0:
                        raise AssertionError("warm-read server failed on close")
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)


class WarmReadParity(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "history.db"
        seed(self.path)

    def test_real_peer_reuses_reads_without_a_cold_query(self):
        cases = [
            ("item", ("item", "7", "--max-body-chars", "4", "--max-comments", "1")),
            ("item", ("item", "7", "--no-bots")),
            ("item", ("item", "999")),
            ("open_items", ("open", "--limit", "1", "--offset", "1")),
            ("search", ("search", "Maple", "--limit", "1")),
        ]
        with foreground(self.path) as (session, proc):
            for name, args in cases:
                for fmt in ("json", "text"):
                    with self.subTest(query=args, format=fmt):
                        cold = run_cli(self.path, session, *args, fmt=fmt, enabled=False)
                        expected = 1 if "999" in args else 0
                        self.assertEqual(cold[0], expected, cold)
                        if expected == 0 and fmt == "text":
                            self.assertIn(f"repo={REPO}", cold[2])
                        elif fmt == "json":
                            self.assertEqual(
                                cold[2], "error: item #999 not found\n" if expected else ""
                            )
                        with patch.object(cli, name, side_effect=AssertionError("cold query ran")) as local:
                            warm = run_cli(self.path, session, *args, fmt=fmt)
                            local.assert_not_called()
                        self.assertEqual(warm, cold)
                        self.assertIsNone(proc.poll())
        self.assertEqual(proc.returncode, 0)

    def test_explicit_close_then_missing_listener_falls_back_once(self):
        with foreground(self.path) as (session, _):
            cold = run_cli(self.path, "", "item", "7", enabled=False)
        with patch.object(cli, "item", wraps=cli.item) as local:
            self.assertEqual(run_cli(self.path, session, "item", "7"), cold)
            local.assert_called_once()
        self.assertEqual(run_cli(self.path, "", "item", "7"), cold)

    def test_disabled_and_unsupported_requests_stay_local(self):
        from zaxbygraph import warm_ipc

        with foreground(self.path) as (session, _), patch.object(
                warm_ipc, "exchange", side_effect=AssertionError("unexpected IPC"),
        ) as bridge:
            self.assertEqual(run_cli(self.path, session, "item", "7", enabled=False)[0], 0)
            for args in (("item", "7", "--history"), ("item", "7", "8"), ("status",)):
                self.assertEqual(run_cli(self.path, session, *args)[0], 0)
            bridge.assert_not_called()
