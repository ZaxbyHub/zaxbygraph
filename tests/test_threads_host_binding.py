"""Bind inherited GHES-only tokens to the selected live forge.

This standalone unittest module drives the real CLI and reader through the existing
subprocess.run fake seam used by test_threads.py. No gh process or network is
started; every token below is a dummy sentinel.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import unittest
from typing import Any
from unittest.mock import patch

from zaxbygraph.cli import main


REPO = "acme/widget"
NUMBER = 42
HEAD_SHA = "8f4c2a1d9b7e6c5f4a3b2d1e0f9a8b7c6d5e4f3a"
_GH_EXECUTABLE = "gh-test-sentinel"
_GH_ARGV = (_GH_EXECUTABLE, "api", "graphql", "--input", "-")
_ENV_KEYS = (
    "GH_HOST",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
    "GH_TOKEN",
    "GITHUB_TOKEN",
)


class _FakeGraphQLTransport:
    """Capture the child environment at the existing gh subprocess boundary."""

    def __init__(self) -> None:
        self.child_env: dict[str, str] | None = None
        self.calls = 0

    def __call__(
        self, argv: list[str], *args: Any, **kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        if tuple(argv) != _GH_ARGV or args:
            raise AssertionError(f"unexpected subprocess request: {argv!r}")
        env = kwargs.get("env")
        if not isinstance(env, dict):
            raise AssertionError("gh subprocess did not receive an environment copy")
        self.child_env = env.copy()
        self.calls += 1
        payload = {
            "data": {
                "repository": {
                    "pullRequest": {
                        "headRefOid": HEAD_SHA,
                        "reviewThreads": {
                            "totalCount": 0,
                            "nodes": [],
                            "pageInfo": {
                                "hasNextPage": False,
                                "endCursor": None,
                            },
                        },
                    }
                }
            }
        }
        return subprocess.CompletedProcess(
            argv, 0, json.dumps(payload), ""
        )


def _invoke_threads(
    case: unittest.TestCase,
    *,
    selected_host: str,
    caller_env: dict[str, str],
) -> dict[str, str]:
    transport = _FakeGraphQLTransport()
    stdout, stderr = io.StringIO(), io.StringIO()

    def block_popen(*args: Any, **kwargs: Any) -> None:
        raise AssertionError(f"unexpected Popen request: {args!r}")

    with patch.dict(os.environ, clear=True):
        for key in _ENV_KEYS:
            os.environ.pop(key, None)
        os.environ.update(caller_env)
        parent_during_call = {key: os.environ.get(key) for key in _ENV_KEYS}
        with (
            patch(
                "zaxbygraph.cli.remote_info",
                return_value=(selected_host, REPO),
            ),
            patch(
                "zaxbygraph.threads._find_gh_executable",
                return_value=_GH_EXECUTABLE,
            ),
            patch("subprocess.run", side_effect=transport),
            patch("subprocess.Popen", side_effect=block_popen),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            exit_code = main(
                ["--format", "json", "threads", str(NUMBER)]
            )
        case.assertEqual(
            {key: os.environ.get(key) for key in _ENV_KEYS},
            parent_during_call,
            "thread reading must not mutate the parent environment",
        )

    case.assertEqual(exit_code, 0, f"threads CLI failed: {stdout.getvalue()!r} {stderr.getvalue()!r}")
    case.assertEqual(transport.calls, 1)
    case.assertIsNotNone(transport.child_env)
    assert transport.child_env is not None
    return transport.child_env


class ThreadHostBindingTests(unittest.TestCase):
    def test_unbound_host_strips_both_enterprise_tokens(self) -> None:
        selected = "ghe.corp.example"
        child = _invoke_threads(
            self,
            selected_host=selected,
            caller_env={
                "GH_ENTERPRISE_TOKEN": "dummy-gh-enterprise-token",
                "GITHUB_ENTERPRISE_TOKEN": "dummy-github-enterprise-token",
            },
        )

        self.assertEqual(child["GH_HOST"], selected)
        self.assertNotIn("GH_ENTERPRISE_TOKEN", child)
        self.assertNotIn("GITHUB_ENTERPRISE_TOKEN", child)

    def test_mismatched_gh_host_strips_both_enterprise_tokens(self) -> None:
        selected = "ghe.corp.example"
        child = _invoke_threads(
            self,
            selected_host=selected,
            caller_env={
                "GH_HOST": "other.corp.example",
                "GH_ENTERPRISE_TOKEN": "dummy-gh-enterprise-token",
                "GITHUB_ENTERPRISE_TOKEN": "dummy-github-enterprise-token",
            },
        )

        self.assertEqual(child["GH_HOST"], selected)
        self.assertNotIn("GH_ENTERPRISE_TOKEN", child)
        self.assertNotIn("GITHUB_ENTERPRISE_TOKEN", child)

    def test_matching_host_preserves_both_enterprise_tokens(self) -> None:
        selected = "ghe.corp.example"
        child = _invoke_threads(
            self,
            selected_host=selected,
            caller_env={
                "GH_HOST": "GHE.CORP.EXAMPLE",
                "GH_ENTERPRISE_TOKEN": "dummy-gh-enterprise-token",
                "GITHUB_ENTERPRISE_TOKEN": "dummy-github-enterprise-token",
            },
        )

        self.assertEqual(child["GH_HOST"], selected)
        self.assertEqual(child["GH_ENTERPRISE_TOKEN"], "dummy-gh-enterprise-token")
        self.assertEqual(
            child["GITHUB_ENTERPRISE_TOKEN"],
            "dummy-github-enterprise-token",
        )

    def test_malformed_original_gh_host_strips_both_enterprise_tokens(self) -> None:
        selected = "ghe.corp.example"
        child = _invoke_threads(
            self,
            selected_host=selected,
            caller_env={
                "GH_HOST": "ghe.corp.example/path",
                "GH_ENTERPRISE_TOKEN": "dummy-gh-enterprise-token",
                "GITHUB_ENTERPRISE_TOKEN": "dummy-github-enterprise-token",
            },
        )

        self.assertEqual(child["GH_HOST"], selected)
        self.assertNotIn("GH_ENTERPRISE_TOKEN", child)
        self.assertNotIn("GITHUB_ENTERPRISE_TOKEN", child)

    def test_host_suffix_match_does_not_forward_enterprise_tokens(self) -> None:
        selected = "ghe.corp.example"
        child = _invoke_threads(
            self,
            selected_host=selected,
            caller_env={
                "GH_HOST": "notghe.corp.example",
                "GH_ENTERPRISE_TOKEN": "dummy-gh-enterprise-token",
                "GITHUB_ENTERPRISE_TOKEN": "dummy-github-enterprise-token",
            },
        )

        self.assertEqual(child["GH_HOST"], selected)
        self.assertNotIn("GH_ENTERPRISE_TOKEN", child)
        self.assertNotIn("GITHUB_ENTERPRISE_TOKEN", child)

    def test_underscore_hostname_keeps_its_supported_live_behavior(self) -> None:
        selected = "my_forge.example"
        for explicit_binding in (True, False):
            with self.subTest(explicit_binding=explicit_binding):
                caller_env = {
                    "GH_ENTERPRISE_TOKEN": "dummy-gh-enterprise-token",
                    "GITHUB_ENTERPRISE_TOKEN": "dummy-github-enterprise-token",
                }
                if explicit_binding:
                    caller_env["GH_HOST"] = selected.upper()
                child = _invoke_threads(
                    self, selected_host=selected, caller_env=caller_env,
                )
                self.assertEqual(child["GH_HOST"], selected)
                if explicit_binding:
                    self.assertEqual(child["GH_ENTERPRISE_TOKEN"], "dummy-gh-enterprise-token")
                    self.assertEqual(child["GITHUB_ENTERPRISE_TOKEN"], "dummy-github-enterprise-token")
                else:
                    self.assertNotIn("GH_ENTERPRISE_TOKEN", child)
                    self.assertNotIn("GITHUB_ENTERPRISE_TOKEN", child)

    def test_public_github_tokens_keep_their_existing_child_behavior(self) -> None:
        child = _invoke_threads(
            self,
            selected_host="github.com",
            caller_env={
                "GH_TOKEN": "dummy-public-gh-token",
                "GITHUB_TOKEN": "dummy-public-github-token",
                "GH_ENTERPRISE_TOKEN": "dummy-gh-enterprise-token",
                "GITHUB_ENTERPRISE_TOKEN": "dummy-github-enterprise-token",
            },
        )

        self.assertEqual(child["GH_HOST"], "github.com")
        self.assertEqual(child["GH_TOKEN"], "dummy-public-gh-token")
        self.assertEqual(child["GITHUB_TOKEN"], "dummy-public-github-token")
        self.assertNotIn("GH_ENTERPRISE_TOKEN", child)
        self.assertNotIn("GITHUB_ENTERPRISE_TOKEN", child)


if __name__ == "__main__":
    unittest.main()
