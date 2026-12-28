"""Preserve the public GitHub command lines even when GH_HOST differs (#211)."""
from __future__ import annotations

import os
import subprocess
import unittest
from unittest.mock import patch

from test_claim_cmd import FakeGh
from test_enterprise_host_calls import SLUG, _checkout, _command
from zaxbygraph import claims, cli


def test_public_argv():
    calls = []
    fake = FakeGh(SLUG)
    token = "TEST-PUBLIC-RELEASE-000001"
    fake.add_claim(6, token)
    repo = "repos/" + SLUG
    pr_list = [
        "gh", "pr", "list", "-R", SLUG, "--state", "open", "--limit", "500",
        "--json", "number,title,url,closingIssuesReferences",
    ]

    def observe(argv, **kwargs):
        calls.append(list(argv))
        answer = '{"data":{"viewer":{}}}' if "encoding" in kwargs else b"{}"
        return subprocess.CompletedProcess(argv, 0, answer, "")

    def sync(conn, source, slug, **kwargs):
        if kwargs["source_name"] == "rest":
            source._api(repo)
        else:
            source._graphql("{ viewer { login } }")
        return {}

    with _checkout("github.com"), patch.object(cli, "sync_repo", sync), \
            patch.object(subprocess, "run", side_effect=observe), \
            patch.object(claims, "run_gh", fake):
        _command("sync", "--source", "rest")
        _command("sync", "--source", "graphql")
        _command("brief", "5", "--live")
        assert calls == [
            ["gh", "api", repo], ["gh", "api", "graphql", "--input", "-"],
            ["gh", "api", repo],
        ]
        _command("claim", "5", "--settle-seconds", "0.05")
        _command("release", "6", "--token", token)
        split = len(fake.calls)
        _command("pr-guard", "5")
        assert pr_list in fake.calls[split:]
        assert os.environ["GH_HOST"] == "other.example.org"

    # Match the complete argv, including body as one argument, for every
    # request. The claim token and timestamps belong to the generated body.
    reads = [repo, "user", "orgs/acme/members/me"]
    for number in (5, 6):
        path = f"{repo}/issues/{number}"
        reads.extend([path, path + "/comments?page=1&per_page=100"])
    writes = [
        ["gh", "api", f"{repo}/issues/{n}/comments", "-f", "body=" + body]
        for n, body in fake.posts
    ]
    assert [n for n, _ in fake.posts] == [5, 6]
    assert all(argv in fake.calls[:split] for argv in writes)
    allowed = [["gh", "api", path] for path in reads] + writes + [pr_list]
    for argv in fake.calls:
        assert argv in allowed, argv


def load_tests(loader, tests, pattern):
    tests.addTest(unittest.FunctionTestCase(test_public_argv))
    return tests
