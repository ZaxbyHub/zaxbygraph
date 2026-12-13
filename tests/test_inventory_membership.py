"""Offline MCP continuation acceptance for inventory membership (issue #152 AC2).

The server is driven through JSON-RPC tools/call, using the legacy 0.8 tool
arguments. A continuation may preserve its original inventory or return a
typed, actionable restart; it must not silently skip or mix rows.
"""
from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from fixtures import FakeGitHubSource, REPO, issue, pr_file, pull, ts  # noqa: E402
from zaxbygraph.db import connect, init_schema  # noqa: E402
from zaxbygraph.mcp_server import _Context, _process  # noqa: E402
from zaxbygraph.sync import sync_repo  # noqa: E402

OTHER_REPO = "acme/other"
SHARED_PATH = "src/shared_inventory.py"


def add_inventory(source: FakeGitHubSource, numbers=range(1, 7)) -> None:
    """Seed predictable PR search and file-history rows for an offline walk."""
    for number in numbers:
        source.add_pr(
            issue(number, title=f"needle widget {number}", updated_at=ts(number * 10), kind="pr"),
            pull(number),
            [pr_file(SHARED_PATH)],
        )


def sync_store(path: Path, source: FakeGitHubSource) -> None:
    conn = connect(path)
    try:
        init_schema(conn)
        sync_repo(conn, source, REPO)
    finally:
        conn.close()


def make_context(path: Path, root: Path, repo: str = REPO):
    output = io.StringIO()
    ctx = _Context(
        io.StringIO(), output, root, 10**9,
        lambda *args, **kwargs: None,
        default_repo=repo, default_db=str(path),
    )
    return ctx, output


def call_tool(ctx, output, name: str, arguments: dict) -> dict:
    output.seek(0)
    output.truncate(0)
    _process(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
        ctx,
    )
    response = json.loads(output.getvalue())
    result = response["result"]
    text = result["content"][0]["text"]
    return {"result": result, "envelope": json.loads(text)}


def assert_restart(test: unittest.TestCase, response: dict) -> None:
    result = response["result"]
    envelope = response["envelope"]
    error = envelope.get("error") or {}
    code = error.get("code")
    hint = error.get("hint")
    test.assertTrue(result.get("isError"), response)
    test.assertTrue(code, f"restart refusal needs a typed code: {response!r}")
    test.assertTrue(hint, f"restart refusal needs an actionable hint: {response!r}")
    test.assertIn("restart", f"{code} {error.get('message', '')} {hint}".lower(), response)


def data_of(response: dict) -> dict:
    return response["envelope"]["data"]


class InventoryMembershipTests(unittest.TestCase):
    def test_search_membership_when_a_pr_leaves_the_result_set(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "history.db"
            source = FakeGitHubSource()
            add_inventory(source)
            sync_store(db_path, source)
            ctx, output = make_context(db_path, root)

            first = call_tool(ctx, output, "search", {"query": "needle", "limit": 3})
            self.assertFalse(first["result"].get("isError"), first)
            original = [row["number"] for row in data_of(first)["items"]]
            self.assertEqual(len(original), 3)
            cursor = data_of(first).get("next_cursor")
            self.assertIsNotNone(cursor)

            source.add_pr(
                issue(6, title="left the matching search", updated_at=ts(100), kind="pr"),
                pull(6),
                [pr_file(SHARED_PATH)],
            )
            sync_store(db_path, source)
            accepted = list(original)
            for _ in range(4):
                page = call_tool(
                    ctx, output, "search", {"query": "needle", "limit": 3, "cursor": cursor}
                )
                if page["result"].get("isError"):
                    assert_restart(self, page)
                    return
                accepted.extend(row["number"] for row in data_of(page)["items"])
                cursor = data_of(page).get("next_cursor")
                if cursor is None:
                    break

            self.assertEqual(
                accepted,
                [6, 5, 4, 3, 2, 1],
                "INVENTORY_MEMBERSHIP_SILENT_OMISSION: preserve the original ordered set or restart",
            )

    def test_file_history_membership_when_a_pr_leaves_the_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "history.db"
            source = FakeGitHubSource()
            add_inventory(source)
            sync_store(db_path, source)
            ctx, output = make_context(db_path, root)

            first = call_tool(
                ctx, output, "file_history", {"path": SHARED_PATH, "limit": 3}
            )
            self.assertFalse(first["result"].get("isError"), first)
            original = [row["number"] for row in data_of(first)["entries"]]
            self.assertEqual(original, [6, 5, 4])
            cursor = data_of(first).get("next_cursor")
            self.assertIsNotNone(cursor)

            source.add_pr(
                issue(6, title="needle widget 6", updated_at=ts(100), kind="pr"),
                pull(6),
                [],
            )
            sync_store(db_path, source)
            accepted = list(original)
            for _ in range(4):
                page = call_tool(
                    ctx, output, "file_history",
                    {"path": SHARED_PATH, "limit": 3, "cursor": cursor},
                )
                if page["result"].get("isError"):
                    assert_restart(self, page)
                    return
                accepted.extend(row["number"] for row in data_of(page)["entries"])
                cursor = data_of(page).get("next_cursor")
                if cursor is None:
                    break

            self.assertEqual(
                accepted,
                [6, 5, 4, 3, 2, 1],
                "INVENTORY_MEMBERSHIP_FILE_SILENT_OMISSION: preserve the original ordered set or restart",
            )

    def test_same_second_front_insertion_cannot_hide_an_unseen_issue(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "history.db"
            source = FakeGitHubSource()
            add_inventory(source)
            sync_store(db_path, source)
            ctx, output = make_context(db_path, root)

            first = call_tool(ctx, output, "search", {"query": "needle", "limit": 3})
            original = [row["number"] for row in data_of(first)["items"]]
            self.assertEqual(original, [6, 5, 4])
            cursor = data_of(first).get("next_cursor")
            source.add_pr(
                issue(99, title="needle widget 99", updated_at=ts(60), kind="pr"),
                pull(99),
                [pr_file(SHARED_PATH)],
            )
            sync_store(db_path, source)

            page = call_tool(
                ctx, output, "search", {"query": "needle", "limit": 3, "cursor": cursor}
            )
            if page["result"].get("isError"):
                assert_restart(self, page)
                return
            accepted = original + [row["number"] for row in data_of(page)["items"]]
            self.assertEqual(
                accepted,
                [6, 5, 4, 3, 2, 1],
                "INVENTORY_MEMBERSHIP_SAME_SECOND_OMISSION: preserve original membership/order or restart",
            )


if __name__ == "__main__":
    unittest.main()
