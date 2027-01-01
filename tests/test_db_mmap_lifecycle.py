from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from fixtures import REPO, FakeGitHubSource, issue
from test_mcp import McpSession
from zaxbygraph import mcp_server, snapshot
from zaxbygraph.db import connect, init_schema, open_existing
from zaxbygraph.sync import sync_repo


def _seed(path, number):
    with closing(connect(path)) as conn:
        init_schema(conn)
        source = FakeGitHubSource()
        source.add_issue(issue(number))
        sync_repo(conn, source, REPO)


class MmapLifecycleTests(unittest.TestCase):
    def test_freshness_error_closes_reader_before_handoff(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "history.db"
            _seed(db, 1)
            with (
                closing(open_existing(db)) as conn,
                patch.object(mcp_server, "open_existing", return_value=conn),
                patch.object(mcp_server._CALL_STATE, "resolved", True, create=True),
                patch.object(mcp_server._CALL_STATE, "slug", REPO, create=True),
                patch.object(mcp_server, "_freshness", side_effect=sqlite3.OperationalError("fault")),
            ):
                with self.assertRaises(mcp_server.ToolError) as error:
                    mcp_server._open_corpus(REPO, db)
                self.assertEqual(error.exception.code_key, "runtime")
                with self.assertRaises(sqlite3.ProgrammingError):
                    conn.execute("SELECT 1")

    def test_opt_in_settings_apply_to_readonly_connection_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "history.db"
            _seed(db, 1)
            with closing(open_existing(db)) as default:
                default_cache = default.execute("PRAGMA cache_size").fetchone()[0]
                default_mmap = default.execute("PRAGMA mmap_size").fetchone()
                available_mmap = default.execute("PRAGMA mmap_size = 1048576").fetchone()
            with closing(open_existing(db, mmap_size=1048576, cache_kib=137)) as tuned:
                self.assertEqual(tuned.execute("PRAGMA cache_size").fetchone()[0], -137)
                actual_mmap = tuned.execute("PRAGMA mmap_size").fetchone()
                self.assertEqual(
                    None if actual_mmap is None else actual_mmap[0],
                    None if available_mmap is None else available_mmap[0],
                )
                with self.assertRaises(sqlite3.OperationalError):
                    tuned.execute("DELETE FROM items")
            with closing(open_existing(db)) as reopened:
                self.assertEqual(reopened.execute("PRAGMA cache_size").fetchone()[0], default_cache)
                self.assertEqual(reopened.execute("PRAGMA mmap_size").fetchone(), default_mmap)

    def test_open_existing_closes_connection_when_cache_size_pragma_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "history.db"
            _seed(db, 1)

            attempted = []

            class FailingCacheSizeConnection(sqlite3.Connection):
                def execute(self, sql, parameters=()):
                    normalized = " ".join(sql.lower().split())
                    if normalized.startswith("pragma main.cache_size"):
                        attempted.append(normalized)
                        raise sqlite3.OperationalError("injected main.cache_size failure")
                    return super().execute(sql, parameters)

            real_connect = sqlite3.connect
            opened = []

            def connect_tracking_handle(*args, **kwargs):
                kwargs["factory"] = FailingCacheSizeConnection
                conn = real_connect(*args, **kwargs)
                opened.append(conn)
                return conn

            with patch("zaxbygraph.db.sqlite3.connect", side_effect=connect_tracking_handle):
                with self.assertRaisesRegex(sqlite3.OperationalError, "injected main.cache_size failure"):
                    open_existing(db, mmap_size=1048576, cache_kib=137)

            self.assertEqual(len(attempted), 1)
            self.assertTrue(attempted[0].startswith("pragma main.cache_size"))
            self.assertEqual(len(opened), 1)
            self.assertIsInstance(opened[0], FailingCacheSizeConnection)
            with self.assertRaisesRegex(sqlite3.ProgrammingError, "closed"):
                opened[0].execute("SELECT 1")

    def test_graph_status_releases_tuned_connection_before_snapshot_pull(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "history.db"
            incoming = root / "incoming.db"
            compressed = root / "incoming.gz"
            _seed(db, 1)
            _seed(incoming, 2)

            def export_bytes(tmpdir, target, publisher, parts, manifest, gzip_path,
                             *, allow_revision_loss):
                self.assertFalse(allow_revision_loss)
                shutil.copyfile(gzip_path, compressed)
                return "0" * 40, snapshot.SNAPSHOT_REF, []

            with patch.object(snapshot, "_git_publish", side_effect=export_bytes):
                manifest = snapshot.publish(incoming, "offline", publisher="test")["manifest"]

            connections = []

            def observe_connection(*args, **kwargs):
                conn = open_existing(*args, **kwargs)
                connections.append((conn, conn.execute("PRAGMA cache_size").fetchone()[0]))
                return conn

            with patch.dict(os.environ, {
                "ZAXBYGRAPH_MCP_MMAP_SIZE": "1048576",
                "ZAXBYGRAPH_MCP_CACHE_KIB": "137",
            }), patch.object(mcp_server, "open_existing", side_effect=observe_connection):
                session = McpSession(self, repo=REPO, db=str(db), stale_after_s=10**9)
                try:
                    session.initialize()
                    response = session.call_tool("graph_status", {})
                    self.assertTrue(response["result"]["structuredContent"]["ok"])
                    tuned = [conn for conn, cache in connections if cache == -137]
                    self.assertTrue(tuned, "graph_status did not open an opt-in tuned connection")
                    for conn in tuned:
                        with self.assertRaises(sqlite3.ProgrammingError):
                            conn.execute("SELECT 1")

                    with patch.object(snapshot, "_fetch_and_verify_parts", return_value=(manifest, compressed)):
                        snapshot.pull(db, "offline", expected_repo=REPO)
                    with closing(open_existing(db)) as replacement:
                        self.assertEqual([row[0] for row in replacement.execute("SELECT number FROM items")], [2])
                finally:
                    session.stop()
