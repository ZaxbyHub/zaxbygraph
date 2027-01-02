"""Verify cache, worker and snapshot isolation for bound forge hosts."""
from __future__ import annotations

import os
import json
import subprocess
import threading
import unittest
from unittest.mock import Mock, patch

from test_enterprise_host_calls import HOST, SLUG, _checkout
from test_gh_route_controls import OTHER, _session, _api_calls
from test_mcp import tool_envelope
from zaxbygraph import gh_route, mcp_server as server, snapshot, sync
from zaxbygraph.db import connect, get_meta, set_meta
from zaxbygraph.github import GhApiSource, GitHubError


class HostIsolationTests(unittest.TestCase):

    def test_cache_lookup_failure_recovery_and_host_isolation(self):
        host = "ghe_x.example.org"
        other = "gheax.example.org"
        with _checkout(host) as path, gh_route.github_host(host), \
                patch.dict(sync._GH_VERSION_CACHE, {"gh": "offline"}):
            conn = connect(path)
            try:
                key = f"capability_probe:v3:{host}:offline"
                marker = f"capability_probe_failed:v3:{host}:offline"
                others = [f"capability_probe_failed:v2:{v}:older"
                          for v in (OTHER, other, host + ":8443", "github.com")]
                for entry in others:
                    set_meta(conn, entry, "other forge")
                for n in range(70):
                    set_meta(conn, f"capability_probe_failed:v2:{host}:old-{n}", "old")
                ambient_key = f"capability_probe:v3:{OTHER}:offline"
                set_meta(conn, ambient_key, '{"Issue":["ambient"]}')
                conn.commit()
                src = Mock(gh_bin="gh")
                src.probe_capabilities.side_effect = GitHubError("transient")
                self.assertTrue(sync._attach_capabilities(conn, src, SLUG))
                self.assertIn("transient", get_meta(conn, marker))
                self.assertIsNone(get_meta(conn, key))
                self.assertEqual(conn.execute(
                    "SELECT count(*) FROM meta WHERE key GLOB 'capability_probe_failed:*'"
                ).fetchone()[0], len(others) + 1)
                src.probe_capabilities.side_effect = None
                src.probe_capabilities.return_value = {"Issue": ["number"]}
                self.assertFalse(sync._attach_capabilities(conn, src, SLUG))
                self.assertEqual(json.loads(get_meta(conn, key)), {"Issue": ["number"]})
                self.assertIsNone(get_meta(conn, marker))
                again = Mock(gh_bin="gh")
                self.assertFalse(sync._attach_capabilities(conn, again, SLUG))
                self.assertEqual(again._capabilities_meta_key, key)
                again.probe_capabilities.assert_not_called()
                again.attach_capabilities.assert_called_once_with({"Issue": ["number"]})
                for entry in others:
                    self.assertEqual(get_meta(conn, entry), "other forge", entry)
                self.assertEqual(get_meta(conn, ambient_key), '{"Issue":["ambient"]}')
            finally:
                conn.close()

    def test_interleaved_worker_captures_host_and_restores_it(self):
        from types import SimpleNamespace

        observed, threads = [], []
        release = threading.Event()
        ready = threading.Event()
        errors = []

        def capture(*args, **kwargs):
            body = kwargs.pop("target")

            def check_restore():
                with gh_route.github_host("outer.example.org"):
                    body()
                    observed.append(("restored", sync._gh_host()))

            thread = threading.Thread(*args, target=check_restore, **kwargs)
            threads.append(thread)
            return thread

        def run(path, slug):
            ready.set()
            if not release.wait(8):
                errors.append("did not release worker")
                return
            observed.append((slug, sync._gh_host()))
            GhApiSource(*slug.split("/"))._api("repos/" + slug)
            raise RuntimeError("injected worker failure")

        with _checkout() as path, _session(self, path, HOST, runner=run) as session, \
                patch.object(server, "threading", SimpleNamespace(Thread=capture)), \
                patch.object(server, "_log"), \
                patch.object(subprocess, "run",
                             return_value=subprocess.CompletedProcess([], 0, "{}", "")) as gh:
            try:
                answer = session.call_tool("sync", {})
                _result, env = tool_envelope(self, answer, "sync")
                self.assertTrue(env["ok"], env)
                self.assertTrue(ready.wait(5))
                reply = session.call_tool("get_item", {"repo": SLUG, "number": 5})
                self.assertTrue(tool_envelope(self, reply, "interleaved")[1]["ok"])
            finally:
                release.set()
                for thread in threads:
                    thread.join(10)
                    self.assertFalse(thread.is_alive())
            self.assertFalse(errors)
            self.assertEqual(observed, [(SLUG, HOST), ("restored", "outer.example.org")])
            calls = _api_calls([a.args[0] for a in gh.call_args_list])
            self.assertEqual(calls, [["gh", "api", "repos/" + SLUG, "--hostname", HOST]])
            self.assertEqual(os.environ["GH_HOST"], OTHER)

    def test_stale_worker_routes_to_the_selected_host(self):
        from types import SimpleNamespace

        threads, calls = [], []

        def capture(*args, **kwargs):
            t = threading.Thread(*args, **kwargs)
            threads.append(t)
            return t

        def run(path, slug):
            calls.append((sync._gh_host(), slug))

        with _checkout() as path, _session(self, path, HOST, runner=run, stale=-1) as session, \
                patch.object(server, "threading", SimpleNamespace(Thread=capture)):
            try:
                reply = session.call_tool("get_item", {"number": 5})
                _result, env = tool_envelope(self, reply, "stale")
                self.assertTrue(env["freshness"]["refreshing"], env)
            finally:
                for t in threads:
                    t.join(10)
                    self.assertFalse(t.is_alive())
            self.assertEqual(calls, [(HOST, SLUG)])

    def test_fatal_listing_invalidates_the_explicit_forge_only(self):
        from fixtures import FakeGitHubSource

        class ChangedSchema(FakeGitHubSource):
            def probe_capabilities(self):
                raise AssertionError("cached map should be used")

            def attach_capabilities(self, caps):
                self.fields = caps

            def list_issues(self, since):
                raise GitHubError("schema changed")

        with _checkout() as path, gh_route.github_host(HOST), \
                patch.dict(sync._GH_VERSION_CACHE, {"gh": "offline"}):
            conn = connect(path)
            try:
                for host in (HOST, OTHER):
                    set_meta(conn, f"capability_probe:v3:{host}:offline",
                             json.dumps({"Issue": [host]}))
                conn.commit()
                source = ChangedSchema()
                with self.assertRaisesRegex(sync.SyncError, "schema changed"):
                    sync.sync_repo(conn, source, SLUG)
                self.assertEqual(source.fields, {"Issue": [HOST]})
                self.assertIsNone(get_meta(conn, f"capability_probe:v3:{HOST}:offline"))
                self.assertIsNotNone(get_meta(conn, f"capability_probe:v3:{OTHER}:offline"))
            finally:
                conn.close()

    def test_snapshot_samples_only_follow_the_expected_destination(self):
        from test_snapshot import _bare
        from fixtures import issue

        with _checkout() as path:
            bare = _bare(path.parent)
            with patch.object(snapshot, "_host_of", return_value="unknown"):
                snapshot.publish(path, str(bare), publisher="test")
            calls = []

            class SampleSource:
                def get_issues(self, numbers):
                    calls.append((gh_route.current_host(), tuple(numbers)))
                    return {n: (issue(n), None) for n in numbers}

            for idx, host in enumerate((HOST, "github.com", None)):
                target = path.parent / f"copy-{idx}.db"
                result = snapshot.pull(
                    target, str(bare), verify_sample=1, source_factory=SampleSource,
                    expected_repo=SLUG, expected_host=host,
                )
                self.assertEqual(result["verify_sample"]["checked"], 1)
                self.assertIsNone(gh_route.current_host())
            self.assertEqual(calls, [(HOST, (5,)), (None, (5,)), (None, (5,))])
            target = path.parent / "refused.db"
            with self.assertRaises(snapshot.SnapshotError) as caught:
                snapshot.pull(
                    target, str(bare), verify_sample=1, source_factory=SampleSource,
                    expected_repo=SLUG, expected_host="ghe.example.org_8443",
                )
            self.assertEqual(caught.exception.code, "verify_failed")
            self.assertIn("offline-only", str(caught.exception))
            self.assertFalse(target.exists())
            self.assertEqual(len(calls), 3)
