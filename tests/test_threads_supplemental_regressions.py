"""Supplemental offline regressions for review-thread completeness and errors."""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import unittest
from unittest.mock import patch

from zaxbygraph.cli import main
from zaxbygraph.threads import read_threads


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


def _invoke_threads(transport) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    argv = ["--repo", REPO, "--format", "json", "threads", str(NUMBER)]
    run_patch = (
        patch("subprocess.run", side_effect=transport)
        if isinstance(transport, BaseException)
        else patch("subprocess.run", return_value=transport)
    )
    with (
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

    def test_missing_gh_has_specific_github_unreachable_error(self) -> None:
        code, stdout, _ = _invoke_threads(FileNotFoundError("gh"))
        payload = json.loads(stdout)

        self.assertEqual(code, 6)
        self.assertEqual(payload["error"]["code"], "github_unreachable")
        self.assertEqual(
            payload["error"]["message"],
            "GitHub CLI executable (gh) was not found",
        )
        self.assertIsNone(payload.get("data"))

    def test_gh_auth_required_exit_has_specific_github_unreachable_error(self) -> None:
        completed = subprocess.CompletedProcess(
            ["gh", "api", "graphql", "--input", "-"], 4, stdout=b"", stderr=None
        )
        code, stdout, _ = _invoke_threads(completed)
        payload = json.loads(stdout)

        self.assertEqual(code, 6)
        self.assertEqual(payload["error"]["code"], "github_unreachable")
        self.assertEqual(
            payload["error"]["message"],
            "GitHub CLI requires authentication for this host",
        )
        self.assertIsNone(payload.get("data"))


if __name__ == "__main__":
    unittest.main()
