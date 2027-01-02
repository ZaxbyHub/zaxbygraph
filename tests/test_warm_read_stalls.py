"""Real foreground stall and lifecycle controls."""
import os
import socket
import sqlite3
import struct
import sys
import tempfile
import time
import unittest
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import patch

from test_cli_warm_ipc_bridge import REPO, run_cli, seed
from warm_read_session import peer
from zaxbygraph import cli, warm_ipc, warm_read


@contextmanager
def raw_client(session):
    deadline = time.monotonic() + 4
    if os.name == "nt":
        from zaxbygraph import warm_pipe_windows
        stream, cleanup = warm_pipe_windows.connect(
            session, warm_ipc.session_pid(session), deadline)
    else:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(4)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            sock.connect(warm_ipc.check_socket(session))
            stream, cleanup = warm_ipc.SocketStream(sock), sock.close
        except BaseException:
            sock.close()
            raise
    try:
        yield stream
    finally:
        cleanup()


def request(path):
    return warm_read._request(
        "item", {"number": 7, "exclude_bots": False},
        path.resolve(), REPO, "a" * 32)


def command(path, program):
    return [sys.executable, "-B", "-c", program, str(path), REPO]


class WarmReadStalls(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "history.db"
        seed(self.path)

    def assert_remote_and_close(self, state):
        expected = run_cli(self.path, "", "item", "8", enabled=False)
        with patch.object(cli, "item", wraps=cli.item) as local:
            actual = run_cli(self.path, state.session, "item", "8")
            local.assert_not_called()
        self.assertEqual(actual, expected)
        self.assertEqual(actual[0], 0, actual)
        closed = run_cli(self.path, state.session, "mcp",
                         "--close-warm-read", state.session)
        self.assertEqual(closed[0], 0, closed)
        self.assertEqual(state.proc.wait(timeout=5), 0)

    def assert_removed(self, session):
        self.assertIsNone(warm_ipc.exchange(session, {}))
        if os.name != "nt":
            self.assertFalse(os.path.exists(warm_ipc.socket_path(session)[0]))

    def test_incomplete_request_expires_then_next_read_is_remote(self):
        with peer(self.path) as state:
            with raw_client(state.session) as stream:
                warm_ipc.write_all(stream, struct.pack("!I", 100) + b"{",
                                   time.monotonic() + 2)
                time.sleep(warm_ipc.SERVER_TIMEOUT + 0.4)
                self.assert_remote_and_close(state)
        self.assertGreaterEqual(state.stats["refused"], 1)
        self.assertGreaterEqual(state.stats["served"], 1)
        self.assert_removed(state.session)

    def test_undrained_large_valid_reply_expires_then_next_read_is_remote(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE items SET body=? WHERE repo=? AND number=7",
                       ("x" * 700000, REPO))
        with peer(self.path) as state:
            with raw_client(state.session) as stream:
                warm_ipc.send(stream, request(self.path), warm_ipc.MAX_REQUEST,
                              time.monotonic() + 3)
                header = warm_ipc.read_exact(stream, 4, time.monotonic() + 3)
                size = struct.unpack("!I", header)[0]
                self.assertGreater(size, 512000)
                self.assertLessEqual(size, warm_ipc.MAX_REPLY)
                time.sleep(warm_ipc.SERVER_TIMEOUT + 0.4)
                self.assert_remote_and_close(state)
        self.assertGreaterEqual(state.stats["refused"], 1)
        self.assertGreaterEqual(state.stats["served"], 1)
        self.assert_removed(state.session)

    def test_accept_poll_obeys_absolute_deadline(self):
        with warm_ipc.listener() as endpoint:
            start = time.monotonic()
            with self.assertRaises(TimeoutError):
                endpoint.accept(start + 0.15)
            self.assertLess(time.monotonic() - start, 2)
            session = endpoint.session
        self.assert_removed(session)

    def test_idle_expiry_cleans_up_endpoint(self):
        program = (
            "import sys; from pathlib import Path; "
            "from zaxbygraph.mcp_server import serve_warm_read; "
            "serve_warm_read(sys.stdout, Path(sys.argv[1]), sys.argv[2], idle_seconds=0.6)"
        )
        with peer(self.path, command=command(self.path, program)) as state:
            self.assertEqual(state.proc.wait(timeout=4), 0)
        self.assertEqual(state.stats["served"], 0)
        self.assert_removed(state.session)

    def test_interrupt_during_accept_cleans_up_endpoint(self):
        program = (
            "import signal, sys, threading; from pathlib import Path; "
            "from zaxbygraph.mcp_server import serve_warm_read; "
            "threading.Timer(1.5, signal.raise_signal, args=(signal.SIGINT,)).start(); "
            "serve_warm_read(sys.stdout, Path(sys.argv[1]), sys.argv[2])"
        )
        with peer(self.path, command=command(self.path, program)) as state:
            self.assertEqual(state.proc.wait(timeout=5), 0)
        self.assert_removed(state.session)

    def test_slow_sql_is_interrupted_and_next_read_is_remote(self):
        program = """
import sys
from pathlib import Path
from zaxbygraph import query
from zaxbygraph.mcp_server import serve_warm_read
original = query.item
first = True
def slow(conn, *args, **kwargs):
    global first
    if first:
        first = False
        conn.execute("WITH RECURSIVE n(x) AS (VALUES(0) UNION ALL SELECT x+1 FROM n WHERE x<100000000) SELECT sum(x) FROM n").fetchone()
    return original(conn, *args, **kwargs)
query.item = slow
serve_warm_read(sys.stdout, Path(sys.argv[1]), sys.argv[2])
"""
        with peer(self.path, command=command(self.path, program)) as state:
            start = time.monotonic()
            self.assertIsNone(warm_ipc.exchange(state.session, request(self.path)))
            self.assertLess(time.monotonic() - start, 4)
            self.assert_remote_and_close(state)
        self.assertGreaterEqual(state.stats["refused"], 1)
        self.assertGreaterEqual(state.stats["served"], 1)
        self.assert_removed(state.session)


if __name__ == "__main__":
    unittest.main()
