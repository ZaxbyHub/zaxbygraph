"""Red-first CLI/MCP acceptance checks for issue #110.

Proposed surface::

    zaxbygraph changes --since TOKEN --limit N --repo OWNER/REPO --db PATH \
        --format json

The envelope carries ``data.events`` and ``data.next_cursor``.  The cursor is
opaque; an empty ``--since`` asks for the first page.  These checks exercise
public surfaces and remain RED until the change-feed storage/API lands.
"""

from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from change_cursor_support import ChangeCursorSupport, NumberedSource  # noqa: E402
from fixtures import REPO, comment, issue, ts  # noqa: E402
from test_mcp import McpSession, tool_envelope  # noqa: E402
from test_claims import ASOF, _claim_body, _comment_on, _release_body  # noqa: E402
from zaxbygraph.db import connect, init_schema  # noqa: E402
from zaxbygraph.sync import sync_repo  # noqa: E402


class ChangeCursorTests(ChangeCursorSupport, unittest.TestCase):
    def test_noop_sync_does_not_advance_cursor(self) -> None:
        source = self._seed()
        cursor = self._head()
        self._sync_numbers(source, 1)
        code, second, err = self._changes(cursor)
        self.assertEqual(code, 0, err)
        data = self._data(second)
        self.assertEqual(data["events"], [])
        self.assertEqual(data["next_cursor"], cursor)

    def test_comment_only_change_at_unchanged_item_timestamp_is_visible(self) -> None:
        source = self._seed()
        source.issue_comments[1] = [comment(7001, "original comment", created_at=ts(700))]
        source.issues[1]["comments"] = 1
        self._sync_numbers(source, 1)
        original_updated = source.issues[1]["updated_at"]
        cursor = self._head()
        source.issue_comments[1] = [comment(7001, "an edited comment", created_at=ts(700))]
        source.issues[1]["updated_at"] = original_updated
        self._sync_numbers(source, 1)
        code, changed, err = self._changes(cursor)
        self.assertEqual(code, 0, err)
        events = self._data(changed)["events"]
        self.assertEqual(len(events), 1)
        self._assert_compact_event(events[0])
        self.assertEqual(events[0]["number"], 1)
        self.assertIn("comment", json.dumps(events[0]["facets"]).lower())

    def test_failed_item_transaction_emits_no_partial_event(self) -> None:
        source = self._seed()
        cursor = self._head()
        source.issues[1]["title"] = "transaction must roll back"
        source.issues[1]["updated_at"] = ts(900)
        import zaxbygraph.sync as sync_module

        original_ingest = sync_module.ingest_item

        def write_then_interrupt(*args, **kwargs):
            original_ingest(*args, **kwargs)
            raise KeyboardInterrupt

        with patch("zaxbygraph.sync.ingest_item", side_effect=write_then_interrupt):
            with self.assertRaises(KeyboardInterrupt):
                self._sync_numbers(source, 1)
        code, after_failure, err = self._changes(cursor)
        self.assertEqual(code, 0, err)
        self.assertEqual(self._data(after_failure)["events"], [])
        self._sync_numbers(source, 1)
        code, after_retry, err = self._changes(cursor)
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self._data(after_retry)["events"]), 1)

    def test_pages_are_replay_safe_and_reset_is_explicit(self) -> None:
        source = self._seed((1, 2, 3))
        cursor = self._head()
        for number in (1, 2, 3):
            source.issues[number]["title"] = f"changed {number}"
            source.issues[number]["updated_at"] = ts(1000 + number)
            self._sync_numbers(source, number)
        seen: list[dict] = []
        pages: list[tuple[str, dict]] = []
        page_cursor = cursor
        for _ in range(10):
            code, page, err = self._changes(page_cursor, limit=1)
            self.assertEqual(code, 0, err)
            data = self._data(page)
            pages.append((page_cursor, data))
            for event in data["events"]:
                self._assert_compact_event(event)
            seen.extend(data["events"])
            next_cursor = data["next_cursor"]
            if next_cursor in (None, page_cursor):
                break
            page_cursor = next_cursor
        self.assertEqual(len(seen), 3)
        self.assertEqual(
            [event["sequence"] for event in seen],
            sorted(event["sequence"] for event in seen),
        )
        self.assertEqual(len({event["sequence"] for event in seen}), 3)
        for request_cursor, original in pages:
            code, replay, err = self._changes(request_cursor, limit=1)
            self.assertEqual(code, 0, err)
            replay_data = self._data(replay)
            self.assertEqual(replay_data["events"], original["events"])
            self.assertEqual(replay_data["next_cursor"], original["next_cursor"])
        code, reset, _ = self._changes("foreign-store:999", limit=1)
        self.assertNotEqual(code, 0)
        self.assertEqual(reset.get("error", {}).get("code"), "reset_required")

    def test_reverse_edge_reconciliation_reports_affected_pr(self) -> None:
        conn = connect(self.db)
        init_schema(conn)
        source = NumberedSource()
        pr = issue(2, title="existing PR", kind="pr", updated_at=ts(10))
        pull_raw = {
            "id": 20_002,
            "number": 2,
            "additions": 1,
            "deletions": 1,
            "changed_files": 1,
            "commits": 1,
            "draft": False,
            "merged_at": None,
            "merge_commit_sha": None,
            "base": {"ref": "main"},
            "head": {"ref": "fix/1"},
            "user": {"login": "alice"},
        }
        source.add_pr(pr, pull_raw, files=[])
        sync_repo(conn, source, REPO)
        conn.close()
        cursor = self._head()
        source.add_issue(issue(1, title="tracked issue", updated_at=ts(20)))
        conn = connect(self.db)
        try:
            sync_repo(conn, source, REPO)
        finally:
            conn.close()
        code, changed, err = self._changes(cursor)
        self.assertEqual(code, 0, err)
        events = self._data(changed)["events"]
        for event in events:
            self._assert_compact_event(event)
        numbers = {event["number"] for event in events}
        self.assertIn(1, numbers)
        self.assertIn(2, numbers)
        pr_events = [event for event in events if event["number"] == 2]
        self.assertTrue(pr_events)
        self.assertIn("branch_ref", json.dumps(pr_events[0]["facets"], sort_keys=True))

    def test_mcp_changes_uses_the_cli_event_shape(self) -> None:
        source = self._seed()
        cursor = self._head()
        source.comment_on(1, "a parity comment")
        self._sync_numbers(source, 1)
        cli_code, cli_payload, cli_err = self._changes(cursor)
        self.assertEqual(cli_code, 0, cli_err)
        cli_data = self._data(cli_payload)
        session = McpSession(self, repo=REPO, db=str(self.db), stale_after_s=10**9)
        self.addCleanup(session.stop)
        session.initialize()
        response = session.call_tool(
            "changes", {"repo": REPO, "since": cursor, "limit": 100}
        )
        _result, mcp_payload = tool_envelope(self, response, "CHANGE-CURSOR")
        mcp_data = self._data(mcp_payload)
        self.assertEqual(mcp_data["events"], cli_data["events"])
        self.assertEqual(mcp_data["next_cursor"], cli_data["next_cursor"])

    def test_claim_and_release_comments_emit_compact_evidence(self) -> None:
        source = self._seed()
        cursor = self._head()
        token = "cursor-test-claim-0001"
        code, before_claim, err = self._claims()
        self.assertEqual(code, 0, err)
        self.assertEqual(before_claim["data"]["claims"], [])
        claim = _comment_on(
            source,
            1,
            50_001,
            _claim_body(token),
            association="MEMBER",
            created_at=ts(-3600),
        )
        self.assertEqual(claim["body"], _claim_body(token))
        self._sync_numbers(source, 1)
        self._pin_claim_asof()
        code, claimed, err = self._changes(cursor)
        self.assertEqual(code, 0, err)
        claim_events = self._data(claimed)["events"]
        self.assertEqual(len(claim_events), 1)
        self._assert_compact_event(claim_events[0])
        claim_facets = json.dumps(claim_events[0]["facets"], sort_keys=True).lower()
        self.assertIn("comment", claim_facets)
        code, claim_listing, err = self._claims()
        self.assertEqual(code, 0, err)
        entries = claim_listing["data"]["claims"]
        self.assertEqual(len(entries), 1)
        self.assertTrue(entries[0]["active"])
        self.assertTrue(entries[0]["trusted"])
        self.assertEqual(entries[0]["author_association"], "MEMBER")
        after_claim = self._data(claimed)["next_cursor"]

        release = _comment_on(
            source,
            1,
            50_002,
            _release_body(token),
            association="MEMBER",
            created_at=ts(-1800),
        )
        self.assertEqual(release["body"], _release_body(token))
        self.assertLess(claim["created_at"], release["created_at"])
        self._sync_numbers(source, 1)
        self._pin_claim_asof()
        code, released, err = self._changes(after_claim)
        self.assertEqual(code, 0, err)
        release_events = self._data(released)["events"]
        self.assertEqual(len(release_events), 1)
        self._assert_compact_event(release_events[0])
        release_facets = json.dumps(
            release_events[0]["facets"], sort_keys=True
        ).lower()
        self.assertIn("comment", release_facets)
        code, after_release, err = self._claims()
        self.assertEqual(code, 0, err)
        entries = after_release["data"]["claims"]
        self.assertEqual(len(entries), 1)
        self.assertFalse(entries[0]["active"])
        self.assertTrue(entries[0]["ended_by_release"])

    def _pin_claim_asof(self) -> None:
        conn = connect(self.db)
        try:
            conn.execute(
                "UPDATE sync_state SET last_full_sync_at = ?, "
                "last_incr_sync_at = ? WHERE repo = ?",
                (ASOF, ASOF, REPO),
            )
            conn.commit()
        finally:
            conn.close()


if __name__ == "__main__":
    raise SystemExit(unittest.main())
