"""Regressions at live boundaries and across host-scoped operations (#211, #212)."""
from __future__ import annotations

import json
import os
import subprocess
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

from test_claim_cmd import FakeGh, _run_cli
from test_enterprise_host_calls import HOST, SLUG, _checkout, _command
from test_mcp import McpSession, tool_envelope
from zaxbygraph import claims, cli, gh_route, mcp_server as server, repo, sync


OTHER = "other.example.org"
OFFLINE = ("github.com_443", "github.com_22", "ghe.example.org_443",
           "ghe.example.org_2222", "ghe.example.org_8443", "ghe_123")


def _api_calls(calls):
    return [a for a in calls if a[1:2] == ["api"]]


@contextmanager
def _session(test, path, host, *, runner=None, stale=999999):
    options = {"cwd": str(path.parent), "stale_after_s": stale}
    if runner is not None:
        options["sync_runner"] = runner
    with patch.object(server, "remote_info", return_value=(host, SLUG)):
        session = McpSession(test, **options)
        try:
            session.initialize()
            yield session
        finally:
            session.stop()


class ForgeRoutingTests(unittest.TestCase):
    def assert_target(self, calls, host):
        self.assertTrue(_api_calls(calls), calls)
        for argv in _api_calls(calls):
            self.assertEqual(argv.count("--hostname"), int(host != "github.com"), argv)
            if host != "github.com":
                self.assertEqual(argv[argv.index("--hostname") + 1], host)

    def test_nested_requests_and_exception_restore_ambient_host(self):
        with patch.dict(os.environ, {"GH_HOST": OTHER}):
            self.assertIsNone(gh_route.current_host())
            with self.assertRaisesRegex(RuntimeError, "offline"):
                with gh_route.github_host(HOST):
                    self.assertEqual(sync._gh_host(), HOST)
                    with gh_route.github_host("github.com"):
                        self.assertEqual(sync._gh_host(), OTHER)
                    self.assertEqual(sync._gh_host(), HOST)
                    self.assertEqual(os.environ["GH_HOST"], OTHER)
                    raise RuntimeError("offline")
            self.assertIsNone(gh_route.current_host())
            self.assertEqual(sync._gh_host(), OTHER)

    def test_injected_runner_and_distinct_enterprise_hosts(self):
        for host in ("www.ghe.example.org", HOST, "ghe", "github.com"):
            with self.subTest(host=host), _checkout(host):
                fake = FakeGh(SLUG)
                with gh_route.github_host(host):
                    claims.list_claims_live(SLUG, {}, run_gh=fake, window_only=True)
                self.assert_target(fake.calls, host)
                fake.calls.clear()
                with patch.object(claims, "run_gh", fake):
                    _command("pr-guard", "5")
                    _command("claims", "--live", "--window-only")
                self.assert_target(fake.calls, host)
                expected = SLUG if host == "github.com" else host + "/" + SLUG
                listings = [a for a in fake.calls if a[1:3] == ["pr", "list"]]
                self.assertTrue(listings)
                for argv in listings:
                    self.assertEqual(argv[argv.index("-R") + 1], expected)

    def test_offline_only_cli_and_preflight(self):
        for host in OFFLINE:
            with self.subTest(host=host), _checkout(host), \
                    patch.object(claims, "run_gh") as claim, \
                    patch.object(subprocess, "run") as live, \
                    patch.object(cli, "_sync_core") as worker:
                _command("item", "5")
                _command("claims")
                for args in (("init",), ("sync",), ("brief", "5", "--live"),
                             ("claim", "5"), ("claims", "--live"), ("pr-guard", "5"),
                             ("release", "5", "--token", "TEST-RELEASE-TOKEN-000001")):
                    code, out, err = _run_cli([*args, "--format", "json"])
                    self.assertEqual(code, 2, (host, args, out, err))
                    failure = json.loads(out)
                    self.assertFalse(failure["ok"])
                    message = failure["error"]["message"]
                    self.assertIn("offline-only", message)
                    self.assertIn("https://HOST/OWNER/REPO.git", message)
                claim.assert_not_called()
                live.assert_not_called()
                worker.assert_not_called()

    def test_init_preflight_and_sync_use_the_same_host(self):
        for host in ("ghe", HOST, "github.com"):
            calls = []

            def transport(argv, **kwargs):
                calls.append(argv)
                return subprocess.CompletedProcess(argv, 0, "{}", "")

            def sync_call(conn, source, repo, **kwargs):
                source._api("repos/" + repo)
                return {}

            with self.subTest(host=host), _checkout(host), \
                    patch.object(cli, "sync_repo", sync_call), \
                    patch.object(claims, "run_gh", return_value=(0, "", "")) as gh, \
                    patch.object(subprocess, "run", side_effect=transport):
                _command("init")
                self.assertIn(["gh", "auth", "status", "--hostname", host],
                              [a.args[0] for a in gh.call_args_list])
                self.assert_target(calls, host)
                self.assertEqual(os.environ["GH_HOST"], OTHER)

    def test_refresh_validates_only_when_stale(self):
        for host in (HOST, "github.com", "ghe.example.org_8443"):
            with self.subTest(host=host), _checkout(host), \
                    patch.object(cli, "_run_refresh_sync") as refresh:
                with patch.object(cli, "_freshness", return_value={"age_s": 1, "complete": True, "synced_at": None}):
                    _command("item", "5", "--max-age", "30")
                refresh.assert_not_called()
                observed = []
                refresh.side_effect = lambda *args, **kw: observed.append(sync._gh_host())
                with patch.object(cli, "_freshness", return_value={"age_s": 60, "complete": True, "synced_at": None}):
                    code, out, err = _run_cli(
                        ["item", "5", "--max-age", "30", "--format", "json"]
                    )
                if host.endswith("_8443"):
                    self.assertEqual(code, 1, (out, err))
                    self.assertEqual(json.loads(out)["error"]["code"], "refresh_failed")
                    self.assertIn("offline-only", out)
                    self.assertFalse(observed)
                else:
                    self.assertEqual(code, 0, (out, err))
                    self.assertEqual(observed, [OTHER if host == "github.com" else host])
                self.assertIsNone(gh_route.current_host())

    def test_mcp_live_tools_and_ordinary_listing(self):
        for host in (HOST, "github.com"):
            with self.subTest(host=host), _checkout(host) as path, \
                    _session(self, path, host) as session:
                fake = FakeGh(SLUG)
                token = "TEST-RELEASE-TOKEN-000001"
                fake.add_claim(6, token)
                with patch.object(claims, "run_gh", fake):
                    _r, env = tool_envelope(self, session.call_tool("claims", {}), "local")
                    self.assertTrue(env["ok"], env)
                    self.assertFalse(fake.calls)
                    for name, args in (
                        ("claim", {"numbers": [5], "settle_seconds": 0.05}),
                        ("release", {"numbers": [6], "token": token}),
                        ("claims", {"live": True, "window_only": True}),
                        ("pr_guard", {"numbers": [5]}),
                    ):
                        start = len(fake.calls)
                        result, env = tool_envelope(self, session.call_tool(name, args), name)
                        self.assertTrue(env["ok"], (result, env))
                        operation = fake.calls[start:]
                        if name == "pr_guard":
                            self.assertTrue(operation)
                            self.assertTrue(all(a[1:3] == ["pr", "list"] for a in operation))
                        else:
                            self.assert_target(operation, host)
                expected = SLUG if host == "github.com" else host + "/" + SLUG
                listings = [a for a in fake.calls if a[1:3] == ["pr", "list"]]
                self.assertTrue(listings)
                self.assertTrue(all(a[a.index("-R") + 1] == expected for a in listings))
                proc = subprocess.CompletedProcess([], 0, b"{}", b"")
                with patch.object(subprocess, "run", return_value=proc) as run:
                    reply = session.call_tool("brief", {"number": 5, "live": True})
                    _r, env = tool_envelope(self, reply, "brief")
                    self.assertTrue(env["ok"], env)
                    self.assert_target([a.args[0] for a in run.call_args_list], host)

    def test_mcp_live_refusal_includes_refresh_and_never_starts_a_job(self):
        host = "ghe.example.org_2222"
        worker = Mock()
        with _checkout(host) as path, \
                _session(self, path, host, runner=worker, stale=-1) as session, \
                patch.object(claims, "run_gh") as claim, \
                patch.object(subprocess, "run") as live:
            for name, args in (
                ("sync", {}), ("brief", {"number": 5, "live": True}),
                ("claim", {"numbers": [5]}), ("claims", {"live": True}),
                ("release", {"numbers": [6], "token": "TEST-RELEASE-TOKEN-000001"}),
                ("pr_guard", {"numbers": [5]}),
            ):
                result, env = tool_envelope(self, session.call_tool(name, args), name)
                self.assertTrue(result["isError"])
                self.assertEqual(env["error"]["code"], "bad_request", env)
                self.assertIn("offline-only", env["error"]["message"])
            reply = session.call_tool("get_item", {"number": 5})
            _r, env = tool_envelope(self, reply, "get_item")
            self.assertTrue(env["ok"], env)
            self.assertIn("offline-only", env["freshness"]["refresh_failed"])
            self.assertFalse(env["freshness"].get("refreshing"))
            claim.assert_not_called()
            worker.assert_not_called()
            live.assert_not_called()

    def test_alias_never_falls_through_to_server_cwd(self):
        alias = repo.RemoteAliasError("work", SLUG)
        with _checkout() as path, patch.object(cli, "remote_info", side_effect=alias), \
                patch.object(claims, "run_gh") as live:
            code, out, err = _run_cli(["sync", "--format", "json"])
            self.assertEqual(code, 2, err)
            self.assertIn("alias", json.loads(out)["error"]["message"])
            _command("item", "5", "--repo", SLUG)
            root = path.parent / "declared"
            root.mkdir()

            def origin(cwd):
                if Path(cwd) == root:
                    raise alias
                return "github.com", SLUG

            with patch.object(server, "remote_info", side_effect=origin):
                session = McpSession(self, cwd=str(path.parent))
                try:
                    session.roots_uris = [root.as_uri()]
                    session.initialize(declare_roots=True)
                    reply = session.call_tool("get_item", {"number": 5})
                    result, env = tool_envelope(self, reply, "alias")
                    self.assertTrue(result["isError"])
                    self.assertEqual(env["error"]["code"], "bad_request")
                    self.assertIn("alias", env["error"]["message"])
                    self.assertIn("work", env["error"]["message"])
                    reply = session.call_tool("get_item", {"repo": SLUG, "number": 5})
                    self.assertTrue(tool_envelope(self, reply, "explicit")[1]["ok"])
                finally:
                    session.stop()
            live.assert_not_called()
