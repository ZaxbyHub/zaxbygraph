"""Offline regressions for request-scoped gh authentication environments."""
from __future__ import annotations

import os
import subprocess
import unittest
from unittest.mock import patch

from zaxbygraph import claims, cli, derive, gh_route, graphql, github


HOST = "ghe.example.org"
OTHER = "other.example.org"
SLUG = "acme/widget"
GH_ENTERPRISE_TOKEN = "dummy-enterprise-token"
GITHUB_ENTERPRISE_TOKEN = "dummy-enterprise-token-two"
GH_TOKEN = "dummy-public-gh-token"
GITHUB_TOKEN = "dummy-public-github-token"


def _parent_env(gh_host: str | None = OTHER) -> dict[str, str]:
    env = {
        "GH_ENTERPRISE_TOKEN": GH_ENTERPRISE_TOKEN,
        "GITHUB_ENTERPRISE_TOKEN": GITHUB_ENTERPRISE_TOKEN,
        "GH_TOKEN": GH_TOKEN,
        "GITHUB_TOKEN": GITHUB_TOKEN,
        "ZAXBYGRAPH_TEST_KEEP": "parent-value",
    }
    if gh_host is not None:
        env["GH_HOST"] = gh_host
    return env


def _transport_cases():
    return (
        (
            "rest",
            lambda: github.GhApiSource("acme", "widget")._api(
                "repos/acme/widget", _enrich_rate=False
            ),
            '{"ok":true}',
        ),
        (
            "graphql",
            lambda: graphql.GraphQLSource("acme", "widget")._graphql(
                "query { viewer { login } }"
            ),
            '{"data":{"viewer":{"login":"fixture"}}}',
        ),
        (
            "derived brief",
            lambda: derive._brief_live(SLUG, [], "gh"),
            b"{}",
        ),
        (
            "claims",
            lambda: claims.run_gh(["gh", "api", "repos/acme/widget"]),
            '{"ok":true}',
        ),
    )


def _captured_run(call, stdout: str | bytes, host: str | None) -> list[dict]:
    calls: list[dict] = []

    def fake_run(argv, *args, **kwargs):
        calls.append(
            {
                "argv": list(argv),
                "env": None if kwargs.get("env") is None else dict(kwargs["env"]),
                "inherited": dict(os.environ),
            }
        )
        stderr = b"" if isinstance(stdout, bytes) else ""
        return subprocess.CompletedProcess(argv, 0, stdout, stderr)

    with patch.object(subprocess, "run", side_effect=fake_run):
        if host is None:
            call()
        else:
            with gh_route.github_host(host):
                call()
    return calls


class GhEnvironmentTests(unittest.TestCase):
    def test_unscoped_and_public_hosts_inherit_environment(self) -> None:
        parent = _parent_env(HOST)
        with patch.dict(os.environ, parent, clear=True):
            before = dict(os.environ)
            self.assertIsNone(gh_route.gh_environment())
            with gh_route.github_host("github.com"):
                self.assertIsNone(gh_route.gh_environment())
            self.assertEqual(dict(os.environ), before)

    def test_enterprise_tokens_require_valid_matching_original_host(self) -> None:
        cases = (
            ("absent", None, False),
            ("mismatch", OTHER, False),
            ("malformed", HOST + "/api", False),
            ("casefold match", HOST.upper(), True),
        )
        for label, original_host, keep_enterprise in cases:
            with self.subTest(label=label):
                parent = _parent_env(original_host)
                with patch.dict(os.environ, parent, clear=True):
                    before = dict(os.environ)
                    with gh_route.github_host(HOST):
                        child = gh_route.gh_environment()
                        self.assertIsInstance(child, dict)
                        self.assertEqual(child["GH_HOST"], HOST)
                        self.assertEqual(child["GH_TOKEN"], GH_TOKEN)
                        self.assertEqual(child["GITHUB_TOKEN"], GITHUB_TOKEN)
                        self.assertEqual(
                            child.get("GH_ENTERPRISE_TOKEN"),
                            GH_ENTERPRISE_TOKEN if keep_enterprise else None,
                        )
                        self.assertEqual(
                            child.get("GITHUB_ENTERPRISE_TOKEN"),
                            GITHUB_ENTERPRISE_TOKEN if keep_enterprise else None,
                        )
                        child["ZAXBYGRAPH_TEST_KEEP"] = "child-only"
                    self.assertEqual(dict(os.environ), before)

    def test_all_managed_transports_pass_scoped_child_environment(self) -> None:
        parent = _parent_env(OTHER)
        for label, call, stdout in _transport_cases():
            with self.subTest(transport=label), patch.dict(os.environ, parent, clear=True):
                before = dict(os.environ)
                calls = _captured_run(call, stdout, HOST)
                self.assertEqual(len(calls), 1, calls)
                child = calls[0]["env"]
                self.assertIsInstance(child, dict, calls)
                self.assertEqual(child.get("GH_HOST"), HOST, calls)
                self.assertNotIn("GH_ENTERPRISE_TOKEN", child, calls)
                self.assertNotIn("GITHUB_ENTERPRISE_TOKEN", child, calls)
                self.assertEqual(child.get("GH_TOKEN"), GH_TOKEN, calls)
                self.assertEqual(child.get("GITHUB_TOKEN"), GITHUB_TOKEN, calls)
                self.assertEqual(calls[0]["inherited"], before)
                self.assertEqual(dict(os.environ), before)

    def test_public_and_unscoped_transport_calls_keep_parent_credentials(self) -> None:
        parent = _parent_env(HOST)
        for label, call, stdout in _transport_cases():
            for host in (None, "github.com"):
                with self.subTest(transport=label, host=host), \
                     patch.dict(os.environ, parent, clear=True):
                    before = dict(os.environ)
                    calls = _captured_run(call, stdout, host)
                    self.assertEqual(len(calls), 1, calls)
                    self.assertIsNone(calls[0]["env"], calls)
                    self.assertEqual(calls[0]["inherited"], before)
                    self.assertEqual(dict(os.environ), before)

    def test_auth_preflight_scopes_status_but_not_version(self) -> None:
        parent = _parent_env(OTHER)
        seen: list[dict] = []

        def fake_run(argv, *args, **kwargs):
            seen.append(
                {
                    "argv": list(argv),
                    "env": None if kwargs.get("env") is None else dict(kwargs["env"]),
                    "inherited": dict(os.environ),
                }
            )
            return subprocess.CompletedProcess(
                argv, 0, "gh version fixture\n", ""
            )

        with patch.dict(os.environ, parent, clear=True):
            before = dict(os.environ)
            with patch.object(subprocess, "run", side_effect=fake_run):
                self.assertEqual(cli._preflight_gh(HOST), ("ok", None))
            self.assertEqual(len(seen), 2, seen)
            self.assertEqual(seen[0]["argv"], ["gh", "--version"])
            self.assertIsNone(seen[0]["env"], seen)
            self.assertEqual(
                seen[1]["argv"],
                ["gh", "auth", "status", "--hostname", HOST],
            )
            child = seen[1]["env"]
            self.assertIsInstance(child, dict, seen)
            self.assertEqual(child["GH_HOST"], HOST)
            self.assertNotIn("GH_ENTERPRISE_TOKEN", child)
            self.assertNotIn("GITHUB_ENTERPRISE_TOKEN", child)
            self.assertEqual(child["GH_TOKEN"], GH_TOKEN)
            self.assertEqual(child["GITHUB_TOKEN"], GITHUB_TOKEN)
            self.assertEqual(seen[0]["inherited"], before)
            self.assertEqual(seen[1]["inherited"], before)
            self.assertEqual(dict(os.environ), before)


if __name__ == "__main__":
    unittest.main()
