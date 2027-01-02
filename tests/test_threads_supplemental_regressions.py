"""Supplemental offline regressions for review-thread completeness and errors."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from zaxbygraph.cli import main
from zaxbygraph.threads import _request_bytes, read_threads


REPO = "acme/widget"
NUMBER = 42
HEAD_SHA = "8f4c2a1d9b7e6c5f4a3b2d1e0f9a8b7c6d5e4f3a"
THREAD_ID = "PRRT_kwDOA1"


def _thread(*, body: str, path: str = "src/widget.py") -> dict:
    return {
        "id": THREAD_ID,
        "path": path,
        "line": 7,
        "isResolved": False,
        "isOutdated": False,
        "comments": {"nodes": [{"body": body, "author": {"login": "reviewer"}}]},
    }


def _graph_page(nodes: list[dict], total: int) -> bytes:
    return json.dumps(
        {
            "data": {
                "repository": {
                    "pullRequest": {
                        "headRefOid": HEAD_SHA,
                        "reviewThreads": {
                            "totalCount": total,
                            "nodes": nodes,
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                        },
                    }
                }
            }
        }
    ).encode("utf-8")


def _invoke_threads(
    transport, *, gh_in_path: bool = True
) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    argv = ["--repo", REPO, "--format", "json", "threads", str(NUMBER)]
    run_patch = (
        patch("subprocess.run", side_effect=transport)
        if isinstance(transport, BaseException)
        else patch("subprocess.run", return_value=transport)
    )
    with tempfile.TemporaryDirectory() as directory:
        if gh_in_path:
            name = "gh.exe" if os.name == "nt" else "gh"
            executable = Path(directory) / name
            executable.write_bytes(b"gh test sentinel")
            if os.name != "nt":
                executable.chmod(0o755)
        with (
            patch.dict(os.environ, {"PATH": directory}),
            run_patch,
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            try:
                code = main(argv)
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
    return code, stdout.getvalue(), stderr.getvalue()


class SupplementalThreadRegressions(unittest.TestCase):
    def test_malformed_id_copy_does_not_hide_later_usable_unresolved_thread(self) -> None:
        malformed = {"id": THREAD_ID, "path": "src/widget.py"}
        valid = _thread(body="Please keep this guard.")
        with patch(
            "zaxbygraph.threads._request_bytes",
            return_value=_graph_page([malformed, valid], total=1),
        ) as request:
            result = read_threads(REPO, NUMBER, "github.com")

        request.assert_called_once()
        self.assertTrue(result["incomplete"])
        self.assertEqual(result["total"], 1)
        self.assertEqual(len(result["threads"]), 1)
        self.assertEqual(result["threads"][0]["path"], "src/widget.py")
        self.assertEqual(
            result["threads"][0]["first_comment"]["untrusted_text"],
            "Please keep this guard.",
        )

    def test_request_uses_absolute_gh_from_path_not_working_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cwd = root / "cwd"
            path_directory = root / "path"
            cwd.mkdir()
            path_directory.mkdir()
            name = "gh.exe" if os.name == "nt" else "gh"
            cwd_executable = cwd / name
            path_executable = path_directory / name
            cwd_executable.write_bytes(b"cwd sentinel")
            path_executable.write_bytes(b"PATH sentinel")
            if os.name != "nt":
                cwd_executable.chmod(0o755)
                path_executable.chmod(0o755)
            response = b"mocked thread payload"
            calls: list[list[str]] = []

            def fake_run(argv, **kwargs):
                calls.append(argv)
                self.assertEqual(os.write(kwargs["stdout"], response), len(response))
                return subprocess.CompletedProcess(argv, 0)

            previous_cwd = os.getcwd()
            try:
                os.chdir(cwd)
                path = os.pathsep.join(
                    ("", ".", "relative", str(cwd.resolve()), str(path_directory.resolve()))
                )
                with (
                    patch.dict(os.environ, {"PATH": path}),
                    patch("subprocess.run", side_effect=fake_run),
                ):
                    actual = _request_bytes(
                        b"query", "github.com", len(response), 1.0
                    )
            finally:
                os.chdir(previous_cwd)

            self.assertEqual(actual, response)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0], str(path_executable.resolve()))
            self.assertTrue(Path(calls[0][0]).is_absolute())
            self.assertEqual(calls[0][1:], ["api", "graphql", "--input", "-"])

    def test_missing_gh_uses_specific_gh_missing_error(self) -> None:
        code, stdout, _ = _invoke_threads(
            FileNotFoundError("gh"), gh_in_path=False
        )
        payload = json.loads(stdout)

        self.assertEqual(code, 1)
        self.assertEqual(payload["error"]["code"], "gh_missing")
        self.assertEqual(
            payload["error"]["message"],
            "GitHub CLI executable (gh) was not found",
        )
        self.assertIsNone(payload.get("data"))

    def test_gh_auth_required_exit_uses_specific_gh_unauthenticated_error(self) -> None:
        completed = subprocess.CompletedProcess(
            ["gh", "api", "graphql", "--input", "-"], 4, stdout=b"", stderr=None
        )
        code, stdout, _ = _invoke_threads(completed)
        payload = json.loads(stdout)

        self.assertEqual(code, 1)
        self.assertEqual(payload["error"]["code"], "gh_unauthenticated")
        self.assertEqual(
            payload["error"]["message"],
            "GitHub CLI requires authentication for this host",
        )
        self.assertIsNone(payload.get("data"))


    def test_other_gh_failure_remains_github_unreachable(self) -> None:
        completed = subprocess.CompletedProcess(
            ["gh", "api", "graphql", "--input", "-"], 2, stdout=b"", stderr=None
        )
        code, stdout, _ = _invoke_threads(completed)
        payload = json.loads(stdout)

        self.assertEqual(code, 6)
        self.assertEqual(payload["error"]["code"], "github_unreachable")
        self.assertIsNone(payload.get("data"))


if __name__ == "__main__":
    unittest.main()
