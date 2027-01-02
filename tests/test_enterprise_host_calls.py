"""Exercise the actual argv at every live CLI boundary, entirely offline (#211)."""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from fixtures import FakeGitHubSource, issue
from test_claim_cmd import FakeGh, _run_cli
from test_mcp import pin_env_for
from zaxbygraph import claims, cli
from zaxbygraph.db import connect, init_schema
from zaxbygraph.sync import sync_repo


HOST = "ghe.example.org"
SLUG = "acme/widget"


@contextmanager
def _checkout(host=HOST):
    with tempfile.TemporaryDirectory() as name:
        root = Path(name)
        path = root / "history.db"
        conn = connect(path)
        try:
            init_schema(conn)
            src = FakeGitHubSource()
            src.add_issue(issue(5))
            sync_repo(conn, src, SLUG)
        finally:
            conn.close()
        cleanup = unittest.TestCase()
        try:
            pin_env_for(cleanup, root, db=path)
            with patch.object(cli, "remote_info", return_value=(host, SLUG)), \
                    patch.dict(os.environ, {"GH_HOST": "other.example.org"}):
                yield path
        finally:
            cleanup.doCleanups()


def _command(*args):
    code, out, err = _run_cli([*args, "--format", "json"])
    assert code == 0, (args, code, out[:500], err[:300])


def test_api_calls():
    calls = {}
    fake = FakeGh(SLUG)

    def transport(argv, **kwargs):
        assert argv[:2] == ["gh", "api"], argv
        calls[operation].append(list(argv))
        if operation == "brief":
            return subprocess.CompletedProcess(argv, 0, b"{}", b"")
        return subprocess.CompletedProcess(argv, 0, '{"data":{"viewer":{}}}', "")

    def sync(conn, source, repo, **kwargs):
        assert repo == SLUG
        # Exercise both transports on the actual source created by the CLI.
        source._api("repos/" + repo)
        if operation == "graphql":
            source._graphql("{ viewer { login } }")
        return {}

    def claim_transport(argv):
        calls[operation].append(list(argv))
        return fake(argv)

    token = "TEST-RELEASE-TOKEN-000001"
    with _checkout(), patch.object(cli, "sync_repo", sync), \
            patch.object(subprocess, "run", side_effect=transport), \
            patch.object(claims, "run_gh", claim_transport):
        for operation, args in (
            ("rest", ["sync", "--source", "rest"]),
            ("graphql", ["sync", "--source", "graphql"]),
            ("claim", ["claim", "5", "--settle-seconds", "0.05"]),
            ("release", ["release", "6", "--token", token]),
            ("claims", ["claims", "--live", "--window-only"]),
            ("brief", ["brief", "5", "--live"]),
        ):
            if operation == "release":
                fake.add_claim(6, token)
            calls[operation] = []
            _command(*args)

    groups = {key: [a for a in rows if a[:2] == ["gh", "api"]]
              for key, rows in calls.items()}
    assert all(groups.values()), groups
    assert any("graphql" in a for a in groups["graphql"])
    assert {n for n, body in fake.posts if body.startswith("**Agent claim")} == {5}
    assert {n for n, body in fake.posts if body.startswith("**Claim released")} == {6}
    missing = [(key, a[:3]) for key, rows in groups.items() for a in rows
               if a.count("--hostname") != 1 or a[a.index("--hostname") + 1] != HOST]
    assert not missing, f"gh api calls without a host: {missing}"


def test_pr_list():
    fake = FakeGh(SLUG)
    with _checkout(), patch.object(claims, "run_gh", fake):
        _command("pr-guard", "5")
    lists = [argv for argv in fake.calls if argv[:3] == ["gh", "pr", "list"]]
    assert lists
    for argv in lists:
        assert argv[argv.index("-R") + 1] == HOST + "/" + SLUG, f"no host part: {argv}"


def load_tests(loader, tests, pattern):
    for fn in (test_api_calls, test_pr_list):
        tests.addTest(unittest.FunctionTestCase(fn))
    return tests
