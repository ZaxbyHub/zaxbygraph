"""Regression checks for the GitHub origin forms in issue #212."""
from __future__ import annotations

import unittest
from subprocess import CompletedProcess
from unittest.mock import patch

from zaxbygraph import repo


def _origin(url):
    git = CompletedProcess([], 0, url + "\n", "")

    def discovery(argv, **kwargs):
        if argv[:2] == ["ssh", "-G"]:
            return CompletedProcess(argv, 0, "hostname ssh.github.com\nport 443\n", "")
        assert argv == ["git", "remote", "get-url", "origin"]
        return git

    with patch.object(repo.subprocess, "run", side_effect=discovery):
        return repo.remote_info()


def test_ssh_443():
    assert _origin("ssh://git@ssh.github.com:443/o/r.git") == ("github.com", "o/r")


def test_trailing_slash():
    assert _origin("https://github.com/o/r.git/") == ("github.com", "o/r")


def test_alias():
    try:
        found = _origin("git@github-work:o/r.git")
    except repo.RepoError as exc:
        message = str(exc).lower()
        assert "alias" in message and "host" in message and "github-work" in message
    else:
        assert found == ("github.com", "o/r"), "the store key is the SSH alias"


def test_www():
    assert _origin("https://www.github.com/o/r.git") == ("github.com", "o/r")


def test_port_443_config_control():
    assert _origin("git@github.com:O/R.git") == ("github.com", "o/r")


def load_tests(loader, tests, pattern):
    for fn in (test_ssh_443, test_trailing_slash, test_alias, test_www,
               test_port_443_config_control):
        tests.addTest(unittest.FunctionTestCase(fn))
    return tests
