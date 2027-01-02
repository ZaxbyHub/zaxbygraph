"""Proposed PR241 regressions for canonical DB/repo host mismatches.

Regression-first controls for the approved canonical database host policy. No network, credentials, or runtime dependencies are used.
"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

from fixtures import FakeGitHubSource, issue
from test_claim_cmd import FakeGh, _run_cli
from test_mcp import McpSession, tool_envelope
from zaxbygraph import claims, cli, mcp_server as server
from zaxbygraph.db import connect, init_schema
from zaxbygraph.paths import store_db_path
from zaxbygraph.sync import sync_repo


HOST = "ghe.example.org"
OTHER = "other.example.org"
SLUG = "acme/widget"
TOKEN = "TEST-RELEASE-TOKEN-000001"


def _local_fixture_issue() -> dict:
    row = issue(5, title="local fixture item")
    row["html_url"] = f"https://github.com/{SLUG}/issues/5"
    row["url"] = f"https://api.github.com/repos/{SLUG}/issues/5"
    return row


@contextmanager
def canonical_store(host: str):
    """Create a small, offline corpus at the real canonical store path."""
    with tempfile.TemporaryDirectory() as scratch:
        root = Path(scratch)
        with patch.dict(
            os.environ,
            {
                "ZAXBYGRAPH_HOME": str(root / "zhome"),
                "ZAXBYGRAPH_DB": str(root / "unused.db"),
                "GH_HOST": OTHER,
            },
        ):
            db_path = store_db_path(host, SLUG)
            db_path.parent.mkdir(parents=True)
            conn = connect(db_path)
            try:
                init_schema(conn)
                source = FakeGitHubSource()
                source.add_issue(_local_fixture_issue())
                sync_repo(conn, source, SLUG)
            finally:
                conn.close()
            yield root, db_path


@contextmanager
def noncanonical_host_looking_store():
    """Make a path with a host-looking component outside store_db_path."""
    with tempfile.TemporaryDirectory() as scratch:
        root = Path(scratch)
        with patch.dict(
            os.environ,
            {
                "ZAXBYGRAPH_HOME": str(root / "canonical-home"),
                "ZAXBYGRAPH_DB": str(root / "unused.db"),
                "GH_HOST": OTHER,
            },
        ):
            db_path = root / "elsewhere" / HOST / "acme" / "widget" / "history.db"
            db_path.parent.mkdir(parents=True)
            conn = connect(db_path)
            try:
                init_schema(conn)
                source = FakeGitHubSource()
                source.add_issue(_local_fixture_issue())
                sync_repo(conn, source, SLUG)
            finally:
                conn.close()
            yield root, db_path


@contextmanager
def mcp_session(test: unittest.TestCase, root: Path, db_path: Path, *,
                stale_after_s: int, runner):
    session = McpSession(
        test,
        cwd=str(root),
        stale_after_s=stale_after_s,
        sync_runner=runner,
        repo=SLUG,
        db=str(db_path),
    )
    with server._JOBS_LOCK:
        initial_jobs = set(server._JOBS)
    try:
        session.initialize()
        yield session
    finally:
        session.stop()
        # The mismatch tests mock worker construction: remove only reservations
        # created for this test's own disposable store, after proving no worker ran.
        with server._JOBS_LOCK:
            owned = [key for key, value in server._JOBS.items()
                     if key not in initial_jobs
                     and Path(value["db_path"]).resolve() == db_path.resolve()]
            for key in owned:
                test.assertFalse(any(thread.name == f"zaxbygraph-{key}" and thread.is_alive()
                                     for thread in threading.enumerate()))
                server._JOBS.pop(key)


class LiveDbHostMismatchTests(unittest.TestCase):
    def test_matching_canonical_store_keeps_live_host_routing(self) -> None:
        with canonical_store(HOST) as (_root, db_path):
            fake = FakeGh(SLUG)
            with patch.object(cli, "remote_info", return_value=(HOST, SLUG)), \
                 patch.object(claims, "run_gh", fake):
                code, out, err = _run_cli(
                    ["pr-guard", "5", "--db", str(db_path), "--format", "json"]
                )
            self.assertEqual(code, 0, (out, err))
            listings = [
                argv for argv in fake.calls if argv[1:3] == ["pr", "list"]
            ]
            self.assertTrue(listings, fake.calls)
            self.assertTrue(
                all(argv[argv.index("-R") + 1] == HOST + "/" + SLUG
                    for argv in listings),
                listings,
            )

    def test_public_canonical_store_refuses_enterprise_origin_live_read(self) -> None:
        with canonical_store("github.com") as (_root, db_path):
            with patch.object(cli, "remote_info", return_value=(HOST, SLUG)), \
                 patch.object(claims, "run_gh", side_effect=AssertionError("mismatch reached transport")) as live:
                code, out, err = _run_cli(
                    ["pr-guard", "5", "--db", str(db_path), "--format", "json"]
                )
            env = json.loads(out)
            self.assertEqual(code, 2, (out, err))
            self.assertEqual(env["error"]["code"], "bad_request", env)
            live.assert_not_called()

    def test_arbitrary_host_looking_path_is_unknown_and_still_uses_repo_host(self) -> None:
        with noncanonical_host_looking_store() as (_root, db_path):
            fake = FakeGh(SLUG)
            with patch.object(claims, "run_gh", fake):
                code, out, err = _run_cli(
                    [
                        "pr-guard", "5", "--repo", SLUG, "--db", str(db_path),
                        "--format", "json",
                    ]
                )
            self.assertEqual(code, 0, (out, err))
            listings = [
                argv for argv in fake.calls if argv[1:3] == ["pr", "list"]
            ]
            self.assertTrue(listings, fake.calls)
            self.assertTrue(
                all(argv[argv.index("-R") + 1] == SLUG for argv in listings),
                listings,
            )

    def test_offline_read_and_fresh_max_age_still_work_with_mismatch(self) -> None:
        with canonical_store(HOST) as (_root, db_path):
            base = ["item", "5", "--repo", SLUG, "--db", str(db_path)]
            code, out, err = _run_cli([*base, "--format", "json"])
            env = json.loads(out)
            self.assertEqual(code, 0, (out, err))
            self.assertTrue(env["ok"], env)
            self.assertEqual(env["data"]["number"], 5)

            with patch.object(cli, "_run_refresh_sync") as refresh, \
                 patch.object(cli, "acquire_sync_lock") as lock:
                code, out, err = _run_cli(
                    [*base, "--max-age", "3600", "--format", "json"]
                )
            env = json.loads(out)
            self.assertEqual(code, 0, (out, err))
            self.assertTrue(env["ok"], env)
            refresh.assert_not_called()
            lock.assert_not_called()

    def test_stale_max_age_refuses_before_lock_or_writable_refresh(self) -> None:
        with canonical_store(HOST) as (_root, db_path):
            stale = {"synced_at": "2000-01-01T00:00:00+00:00",
                     "age_s": 1000, "complete": True}
            with patch.object(cli, "_freshness", return_value=stale), \
                 patch.object(cli, "acquire_sync_lock") as lock, \
                 patch.object(cli, "connect") as connect_db, \
                 patch.object(cli, "_run_refresh_sync") as refresh, \
                 patch.object(subprocess, "run", side_effect=AssertionError("mismatched live target reached transport")) as live, \
                 patch.object(claims, "run_gh", side_effect=AssertionError("mismatched live target reached claims transport")) as claim:
                code, out, err = _run_cli(
                    [
                        "item", "5", "--repo", SLUG, "--db", str(db_path),
                        "--max-age", "1", "--format", "json",
                    ]
                )
            env = json.loads(out)
            self.assertEqual(code, 1, (out, err))
            self.assertEqual(env["error"]["code"], "refresh_failed", env)
            self.assertIn("host", env["error"]["message"].lower())
            lock.assert_not_called()
            connect_db.assert_not_called()
            refresh.assert_not_called()
            live.assert_not_called()
            claim.assert_not_called()

    def test_cli_live_reads_and_writes_refuse_before_auth_lock_or_write(self) -> None:
        with canonical_store(HOST) as (_root, db_path):
            common = ["--repo", SLUG, "--db", str(db_path), "--format", "json"]
            live_commands = [
                ["brief", "5", "--live"],
                ["claim", "5", "--settle-seconds", "0.05"],
                ["release", "6", "--token", TOKEN],
                ["claims", "--live"],
                ["pr-guard", "5"],
            ]
            with patch.object(subprocess, "run", side_effect=AssertionError("mismatched live target reached transport")) as transport, \
                 patch.object(claims, "run_gh", side_effect=AssertionError("mismatched live target reached claims transport")) as claim_transport:
                for command in live_commands:
                    with self.subTest(command=command):
                        code, out, err = _run_cli(
                            [*command, *common]
                        )
                        env = json.loads(out)
                        self.assertEqual(code, 2, (command, out, err))
                        self.assertEqual(env["error"]["code"], "bad_request", env)
                        self.assertIn("host", env["error"]["message"].lower())
                transport.assert_not_called()
                claim_transport.assert_not_called()

            with patch.object(Path, "mkdir") as mkdir, \
                 patch.object(cli, "acquire_sync_lock") as lock, \
                 patch.object(cli, "_preflight_gh") as preflight, \
                 patch.object(cli, "connect") as connect_db, \
                 patch.object(subprocess, "run", side_effect=AssertionError("mismatched live target reached transport")) as transport:
                for command in ("sync", "init"):
                    with self.subTest(command=command):
                        code, out, err = _run_cli(
                            [command, "--repo", SLUG, "--db", str(db_path),
                             "--format", "json"]
                        )
                        env = json.loads(out)
                        self.assertEqual(code, 2, (command, out, err))
                        self.assertEqual(env["error"]["code"], "bad_request", env)
                mkdir.assert_not_called()
                lock.assert_not_called()
                preflight.assert_not_called()
                connect_db.assert_not_called()
                transport.assert_not_called()

    def test_live_cli_without_a_database_keeps_working(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            fake = FakeGh(SLUG)
            with patch.dict(
                os.environ,
                {
                    "ZAXBYGRAPH_HOME": str(root / "zhome"),
                    "GH_HOST": OTHER,
                },
                clear=True,
            ), patch.object(claims, "run_gh", fake):
                code, out, err = _run_cli(
                    ["pr-guard", "5", "--repo", SLUG, "--format", "json"]
                )
            self.assertEqual(code, 0, (out, err))
            self.assertTrue(fake.calls)

    def test_mcp_stale_read_returns_local_data_without_starting_refresh(self) -> None:
        with canonical_store(HOST) as (root, db_path):
            worker = Mock()
            with mcp_session(
                self, root, db_path, stale_after_s=-1, runner=worker
            ) as session, patch.object(server, "acquire_sync_lock") as lock, \
                 patch.object(server.threading, "Thread") as worker_factory:
                result, env = tool_envelope(
                    self, session.call_tool("get_item", {"number": 5}), "stale mismatch"
                )
            self.assertFalse(result.get("isError", False), env)
            self.assertTrue(env["ok"], env)
            self.assertEqual(env["data"]["number"], 5)
            self.assertIn("refresh_failed", env["freshness"], env)
            self.assertNotIn("refreshing", env["freshness"])
            self.assertIn("host", env["freshness"]["refresh_failed"].lower())
            worker.assert_not_called()
            lock.assert_not_called()
            worker_factory.assert_not_called()

    def test_mcp_sync_and_direct_live_tools_refuse_before_side_effects(self) -> None:
        with canonical_store(HOST) as (root, db_path):
            worker = Mock()
            with mcp_session(
                self, root, db_path, stale_after_s=999999, runner=worker
            ) as session:
                with patch.object(Path, "mkdir") as mkdir, \
                     patch.object(server, "acquire_sync_lock") as lock, \
                     patch.object(server.threading, "Thread") as worker_factory, \
                     patch.object(subprocess, "run", side_effect=AssertionError("mismatched live target reached transport")) as transport, \
                     patch.object(claims, "run_gh", side_effect=AssertionError("mismatched live target reached claims transport")) as claim_transport:
                    calls = [
                        ("sync", {}),
                        ("brief", {"number": 5, "live": True}),
                        ("claim", {"numbers": [5], "settle_seconds": 0.05}),
                        ("release", {"numbers": [6], "token": TOKEN}),
                        ("claims", {"live": True}),
                        ("pr_guard", {"numbers": [5]}),
                    ]
                    for name, arguments in calls:
                        with self.subTest(tool=name):
                            result, env = tool_envelope(
                                self,
                                session.call_tool(name, arguments),
                                f"mismatch {name}",
                            )
                            self.assertTrue(result.get("isError"), env)
                            self.assertEqual(
                                env["error"]["code"], "bad_request", env
                            )
                    mkdir.assert_not_called()
                    lock.assert_not_called()
                    transport.assert_not_called()
                    claim_transport.assert_not_called()
                    worker_factory.assert_not_called()
            worker.assert_not_called()


if __name__ == "__main__":
    unittest.main()
