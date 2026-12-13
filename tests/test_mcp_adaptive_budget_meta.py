"""Offline acceptance for modern MCP packet-budget metadata."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from fixtures import FakeGitHubSource, REPO, issue
from test_mcp import McpSession, pin_env_for
from test_mcp_2026 import _META_2026, _STALE_AFTER_S, _seed_store
from zaxbygraph.db import connect
from zaxbygraph.store import insert_edge
from zaxbygraph.sync import sync_repo


class McpAdaptiveBudgetMetaTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db_path = self.root / "history.db"
        _seed_store(self.db_path)
        conn = connect(self.db_path)
        try:
            source = FakeGitHubSource()
            for number in range(701, 707):
                source.add_issue(issue(
                    number,
                    title=f"budgetfixture result {number}",
                    body=(f"budgetfixture body {number} " * 220),
                    state="open",
                ))
            sync_repo(conn, source, REPO)
            for number in range(701, 707):
                insert_edge(
                    conn,
                    REPO,
                    (
                        "item", "1", "mentions", "item", str(number),
                        f"related budget evidence for #{number} " * 150,
                        "keyword",
                    ),
                )
        finally:
            conn.close()
        pin_env_for(self, self.root)
        self.session = McpSession(
            self,
            cwd=str(self.root),
            repo=REPO,
            db=str(self.db_path),
            stale_after_s=_STALE_AFTER_S,
        )
        self.addCleanup(self.session.stop)
        self.session.initialize()

    def _budget_call(self, name: str, arguments: dict, value) -> dict:
        meta = dict(_META_2026)
        meta["zaxbygraph/budgetTokens"] = value
        request_id = self.session.request(
            "tools/call",
            {"name": name, "arguments": arguments, "_meta": meta},
        )
        return self.session.wait_response(request_id)

    @staticmethod
    def _result_and_envelope(response: dict) -> tuple[dict, dict]:
        result = response["result"]
        content = result["content"]
        return result, json.loads(content[0]["text"])

    def test_modern_meta_budget_reaches_each_packet_tool(self) -> None:
        calls = [
            ("search", {"query": "needle"}),
            ("related", {"number": 1}),
            ("bundle", {"count": 1}),
            ("brief", {"number": 1}),
        ]

        for name, arguments in calls:
            with self.subTest(tool=name):
                result, envelope = self._result_and_envelope(
                    self._budget_call(name, arguments, "invalid")
                )
                self.assertTrue(result.get("isError"), envelope)
                error = envelope.get("error") or {}
                self.assertEqual(error.get("code"), "bad_request", envelope)

    def test_modern_valid_meta_below_minimum_names_minimum(self) -> None:
        result, envelope = self._result_and_envelope(
            self._budget_call("search", {"query": "budgetfixture"}, 1)
        )
        self.assertTrue(result.get("isError"), {"tool": "search", "error": envelope.get("error")})
        error = envelope.get("error") or {}
        self.assertEqual(error.get("code"), "bad_request", {"tool": "search", "error": error})
        self.assertIn("minimum", error.get("message", "").lower())

    def test_explicit_budget_takes_precedence_over_invalid_meta(self) -> None:
        result, envelope = self._result_and_envelope(
            self._budget_call(
                "brief",
                {"number": 1, "budget_tokens": 4000},
                False,
            )
        )

        self.assertFalse(result.get("isError", False), {"tool": "brief", "error": envelope.get("error")})
        self.assertTrue(envelope.get("ok"), {"tool": "brief", "ok": envelope.get("ok")})

    def test_invalid_explicit_budget_refuses_even_when_meta_is_valid(self) -> None:
        result, envelope = self._result_and_envelope(
            self._budget_call(
                "brief",
                {"number": 1, "budget_tokens": False},
                4000,
            )
        )
        self.assertTrue(result.get("isError"), {"tool": "brief", "error": envelope.get("error")})
        error = envelope.get("error") or {}
        self.assertEqual(error.get("code"), "bad_request", {"tool": "brief", "error": error})

    def test_legacy_request_ignores_valid_and_malformed_budget_meta(self) -> None:
        def search(meta_value_marker: bool, value=None) -> dict:
            params = {"name": "search", "arguments": {"query": "needle"}}
            if meta_value_marker:
                params["_meta"] = {"zaxbygraph/budgetTokens": value}
            request_id = self.session.request("tools/call", params)
            return self.session.wait_response(request_id)

        baseline_result, baseline = self._result_and_envelope(search(False))
        for value in (1, "invalid"):
            with self.subTest(meta_value=value):
                result, envelope = self._result_and_envelope(search(True, value))
                self.assertFalse(result.get("isError", False), {"tool": "search", "error": envelope.get("error")})
                self.assertEqual(envelope.get("data"), baseline.get("data"))
                self.assertEqual(envelope.get("truncated"), baseline.get("truncated"))

    def test_search_budget_retry_preserves_page_cursor_and_next_page(self) -> None:
        def search(budget: int, cursor: str | None = None) -> dict:
            arguments = {"query": "budgetfixture", "limit": 2}
            if cursor is not None:
                arguments["cursor"] = cursor
            result, envelope = self._result_and_envelope(
                self._budget_call("search", arguments, budget)
            )
            self.assertFalse(result.get("isError", False), {"tool": "search", "error": envelope.get("error")})
            self.assertTrue(envelope.get("ok"), {"tool": "search", "ok": envelope.get("ok")})
            return envelope

        def result_numbers(envelope: dict) -> list[int]:
            rows = envelope["data"].get("items")
            self.assertIsInstance(rows, list, {"tool": "search", "data_keys": list(envelope["data"])})
            return [row["number"] for row in rows]

        first_page = search(4000)
        first_page_numbers = result_numbers(first_page)
        first_cursor = first_page["data"].get("next_cursor")
        self.assertTrue(first_cursor, {"tool": "search", "next_cursor": first_cursor})

        clipped = search(160, first_cursor)
        self.assertTrue(
            clipped["data"]["truncated"],
            {"tool": "search", "truncated": clipped["data"].get("truncated")},
        )
        self.assertEqual(clipped["truncated"], clipped["data"]["truncated"])
        omissions = clipped["data"].get("omissions")
        self.assertIsInstance(omissions, dict, {"tool": "search", "omissions_type": type(omissions).__name__})
        self.assertEqual(omissions.get("reason"), "budget", {"tool": "search", "reason": omissions.get("reason")})
        clipped_numbers = result_numbers(clipped)
        continuation = clipped["data"].get("next_cursor")
        self.assertTrue(continuation, {"tool": "search", "next_cursor": continuation})

        retry = search(4000, first_cursor)
        retry_numbers = result_numbers(retry)
        self.assertEqual(retry_numbers[:len(clipped_numbers)], clipped_numbers)
        self.assertEqual(retry["data"].get("next_cursor"), continuation)

        page_three = search(4000, continuation)
        page_three_numbers = result_numbers(page_three)
        self.assertFalse(
            set(retry_numbers) & set(page_three_numbers),
            {"tool": "search", "page2_ids": retry_numbers, "page3_ids": page_three_numbers},
        )
        self.assertEqual(
            len(first_page_numbers + retry_numbers + page_three_numbers), 6,
            {"tool": "search", "page1_ids": first_page_numbers,
             "page2_ids": retry_numbers, "page3_ids": page_three_numbers},
        )
        self.assertEqual(
            len(set(first_page_numbers + retry_numbers + page_three_numbers)), 6,
            {"tool": "search", "page1_ids": first_page_numbers,
             "page2_ids": retry_numbers, "page3_ids": page_three_numbers},
        )

        conn = connect(self.db_path)
        try:
            update = FakeGitHubSource()
            update.add_issue(issue(
                799,
                title="budgetfixture added after inventory snapshot",
                body="budgetfixture new evidence",
                state="open",
            ))
            sync_repo(conn, update, REPO)
        finally:
            conn.close()

        stale_result, stale_envelope = self._result_and_envelope(
            self._budget_call(
                "search",
                {"query": "budgetfixture", "limit": 2, "cursor": continuation},
                4000,
            )
        )
        self.assertTrue(
            stale_result.get("isError"),
            {"tool": "search", "error": stale_envelope.get("error")},
        )
        stale_error = stale_envelope.get("error") or {}
        self.assertEqual(
            stale_error.get("code"), "restart_required",
            {"tool": "search", "error": stale_error},
        )

    def test_related_budget_refuses_below_floor_and_keeps_factual_prefix(self) -> None:
        tiny_result, tiny = self._result_and_envelope(
            self._budget_call("related", {"number": 1}, 1)
        )
        self.assertTrue(tiny_result.get("isError"), {"tool": "related", "error": tiny.get("error")})
        tiny_error = tiny.get("error") or {}
        self.assertEqual(tiny_error.get("code"), "bad_request", {"tool": "related", "error": tiny_error})
        self.assertEqual(tiny.get("repo"), REPO, {"tool": "related", "repo": tiny.get("repo")})
        minimum_text = tiny_error.get("message", "")
        self.assertIn("minimum", minimum_text.lower())
        minimum_tokens = int(minimum_text.rsplit(" ", 2)[-2])

        _, full = self._result_and_envelope(
            self._budget_call("related", {"number": 1}, 100000)
        )
        full_data = full["data"]
        full_edges = full_data["edges"]
        full_nodes = full_data["nodes"]
        self.assertGreaterEqual(len(full_edges), 2, {"tool": "related", "edge_count": len(full_edges)})
        self.assertEqual(str(full_nodes[0]["number"]), "1")

        from zaxbygraph.packet_budget import stamp_omissions

        one_edge_candidate = dict(full_data)
        one_edge_candidate["nodes"] = full_nodes
        one_edge_candidate["edges"] = full_edges[:1]
        one_edge_candidate["truncated"] = True
        binding_budget = stamp_omissions(
            one_edge_candidate,
            {"edges": len(full_edges) - 1},
            minimum_tokens=minimum_tokens,
        )
        self.assertGreater(binding_budget, minimum_tokens)

        result, clipped = self._result_and_envelope(
            self._budget_call("related", {"number": 1}, binding_budget)
        )
        self.assertFalse(result.get("isError", False), {"tool": "related", "error": clipped.get("error")})
        data = clipped["data"]
        self.assertEqual(data["nodes"], full_nodes, {"tool": "related", "nodes": len(data["nodes"])})
        self.assertEqual(data["edges"], full_edges[:1], {"tool": "related", "edges": len(data["edges"])})
        self.assertEqual(str(data["nodes"][0]["number"]), "1")
        self.assertTrue(data.get("truncated"))
        self.assertTrue(clipped.get("truncated"))
        omissions = data.get("omissions") or {}
        self.assertEqual(omissions.get("sections"), {"edges": len(full_edges) - 1})

    def test_related_budget_data_flag_does_not_hide_source_cap(self) -> None:
        result, envelope = self._result_and_envelope(
            self._budget_call(
                "related", {"number": 1, "max_nodes": 1}, 100000,
            )
        )
        self.assertFalse(result.get("isError", False), {"tool": "related", "error": envelope.get("error")})
        self.assertTrue(envelope.get("truncated"), {"tool": "related", "truncated": envelope.get("truncated")})
        self.assertTrue(envelope["data"]["truncated"])
        self.assertNotIn("omissions", envelope["data"])
        _, unbudgeted = self._result_and_envelope(
            self.session.call_tool("related", {"number": 1, "max_nodes": 1})
        )
        self.assertTrue(unbudgeted["truncated"])
        self.assertNotIn("truncated", unbudgeted["data"])

if __name__ == "__main__":
    unittest.main()
