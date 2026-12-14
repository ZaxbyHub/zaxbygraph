"""Issue #161 AC1: Git discovery subprocesses have finite deadlines."""

from __future__ import annotations

import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from zaxbygraph.paths import git_common_root
from zaxbygraph.repo import RepoError, remote_info, resolve_repo, slug_from_git


def _assert_finite_timeout(test: unittest.TestCase, timeout: object) -> None:
    test.assertIsInstance(timeout, (int, float))
    test.assertGreater(timeout, 0)
    test.assertLessEqual(timeout, 30)


class GitDiscoveryTimeoutTests(unittest.TestCase):
    def _expire(self, argv: list[str], **kwargs: object) -> None:
        timeout = kwargs.get("timeout", 1)
        raise subprocess.TimeoutExpired(argv, timeout)

    def test_common_root_returns_none_when_git_exceeds_deadline(self) -> None:
        with patch("zaxbygraph.paths.subprocess.run", side_effect=self._expire) as run:
            self.assertIsNone(git_common_root(Path("/offline/repo")))

        _assert_finite_timeout(self, run.call_args.kwargs.get("timeout"))

    def test_slug_from_git_reports_timeout_as_repo_error(self) -> None:
        with patch("zaxbygraph.repo.subprocess.run", side_effect=self._expire) as run:
            with self.assertRaises(RepoError):
                slug_from_git(Path("/offline/repo"))

        _assert_finite_timeout(self, run.call_args.kwargs.get("timeout"))

    def test_remote_info_reports_timeout_as_repo_error(self) -> None:
        with patch("zaxbygraph.repo.subprocess.run", side_effect=self._expire) as run:
            with self.assertRaises(RepoError):
                remote_info(Path("/offline/repo"))

        _assert_finite_timeout(self, run.call_args.kwargs.get("timeout"))

    def test_explicit_repo_selection_does_not_launch_git(self) -> None:
        with patch("zaxbygraph.repo.subprocess.run", side_effect=AssertionError("Git launched")), \
                patch("zaxbygraph.paths.subprocess.run", side_effect=AssertionError("Git launched")):
            self.assertEqual(resolve_repo("Acme/Widget", Path("/offline/repo")), "acme/widget")


if __name__ == "__main__":
    unittest.main()
