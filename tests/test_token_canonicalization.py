"""Non-frozen pins for two canonicalization gaps the implementation review found.

Both properties were outside the frozen check set (adding cases would have
edited frozen blobs and invalidated the pre-implementation anchor), so they are
pinned here and wired into CI.

1. `--numbers`/`--pool`/`--exclude`: whitespace is allowed AROUND a list entry
   but never INSIDE one. A blanket space strip turned `1 0` into issue 10 -- a
   silent re-target -- while `1, 2` must keep working.
2. MCP inventory cursors: leading-zero aliases stay invalid, decimal
   continuations require a restart, and server-issued continuations page
   through the same inventory.
"""
from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))

from fixtures import REPO, FakeGitHubSource, issue  # noqa: E402
from test_mcp import McpSession  # noqa: E402

from zaxbygraph.cli import main  # noqa: E402
from zaxbygraph.db import connect, init_schema  # noqa: E402
from zaxbygraph.sync import sync_repo  # noqa: E402


def _run(argv: list[str]) -> tuple[int, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = main(list(argv))
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 2
    return code, out.getvalue() + err.getvalue()


def _seed(db_path: Path) -> None:
    conn = connect(db_path)
    try:
        init_schema(conn)
        src = FakeGitHubSource()
        for number in (1, 2, 3):
            src.add_issue(issue(number, title=f"issue {number}", state="open"))
        sync_repo(conn, src, REPO)
    finally:
        conn.close()


def test_internal_whitespace_never_joins_digits() -> None:
    with tempfile.TemporaryDirectory() as td:
        db_path = Path(td) / "history.db"
        _seed(db_path)
        for flag in ("--pool", "--exclude"):
            for bad in ("1 0", "1 2,3", "0 7"):
                code, text = _run(
                    ["bundle", flag, bad, "--repo", REPO, "--db", str(db_path),
                     "--format", "json"]
                )
                assert code == 2, (
                    f"`{flag} {bad!r}` must be refused (whitespace inside a"
                    f" number is not a list separator); got exit {code}:"
                    f" {text.strip()[:200]!r}"
                )
                assert "bad_request" in text, (
                    f"`{flag} {bad!r}` must answer bad_request; got {text[:300]!r}"
                )
        # Spaces AROUND entries remain accepted.
        code, text = _run(
            ["bundle", "--pool", "1, 2, 3", "--repo", REPO, "--db",
             str(db_path), "--format", "json"]
        )
        assert code == 0, (
            "a list with spaces around its entries must still work; got"
            f" exit {code}: {text.strip()[:200]!r}"
        )


def test_cursor_rejects_leading_zero_aliases() -> None:
    test_case = unittest.TestCase()
    with tempfile.TemporaryDirectory() as td:
        db_path = Path(td) / "history.db"
        _seed(db_path)
        session = McpSession(test_case, repo=REPO, db=str(db_path), stale_after_s=10**9)
        try:
            session.initialize()
            for bad in ("00", "01", "0007"):
                result = (session.call_tool("search", {"query": "issue", "cursor": bad})
                          .get("result") or {})
                assert result.get("isError") is True, (
                    f"cursor {bad!r} is not producer-minted (leading zero) and"
                    f" must be refused; got {str(result)[:300]}"
                )
                text = "".join(
                    part.get("text", "")
                    for part in (result.get("content") or [])
                    if isinstance(part, dict)
                )
                # isError alone would also accept a generic internal failure;
                # the contract is the CODED bad_request (post-publication review).
                try:
                    code = json.loads(text)["error"]["code"]
                except (ValueError, KeyError, TypeError):
                    raise AssertionError(
                        f"cursor {bad!r} must answer a JSON failure envelope;"
                        f" got {text[:400]!r}"
                    ) from None
                assert code == "bad_request", (
                    f"cursor {bad!r} must answer the coded bad_request; got"
                    f" {code!r} ({text[:400]!r})"
                )
            def search(**options: object) -> tuple[bool, dict]:
                result = session.call_tool("search", {"query": "issue", **options})["result"]
                return result.get("isError", False), json.loads(result["content"][0]["text"])

            failed, legacy = search(cursor="10")
            assert failed is True
            assert legacy["error"]["code"] == "restart_required"
            assert legacy["data"] is None

            failed, complete = search(limit=3)
            assert failed is False
            expected = [row["number"] for row in complete["data"]["items"]]
            assert sorted(expected) == [1, 2, 3]

            failed, first = search(cursor="0", limit=2)
            assert failed is False
            assert first["truncated"] is True
            cursor = first["data"]["next_cursor"]
            failed, last = search(cursor=cursor, limit=2)
            assert failed is False
            assert [row["number"] for row in first["data"]["items"] + last["data"]["items"]] == expected
            assert last["truncated"] is False
            assert "next_cursor" not in last["data"]
        finally:
            session.stop()
