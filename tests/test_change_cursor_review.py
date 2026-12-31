"""Focused independent acceptance checks for issue #110 review gaps."""

from __future__ import annotations

import json
import os
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from unittest.mock import patch

from change_cursor_support import ChangeCursorSupport, NumberedSource
from fixtures import REPO, issue, ts
from test_mcp import McpSession, tool_envelope
from zaxbygraph.db import connect, init_schema
from zaxbygraph.sync import sync_repo


OTHER_REPO = "acme/other"


class ChangeCursorReviewTests(ChangeCursorSupport, unittest.TestCase):
    def test_compact_events_exclude_unique_body_and_comment_sentinels(self) -> None:
        source = self._seed()
        cursor = self._head()
        body_sentinel = "RAW_BODY_SENTINEL_110_7f31"
        comment_sentinel = "RAW_COMMENT_SENTINEL_110_ba92"
        source.issues[1]["body"] = body_sentinel
        source.issues[1]["updated_at"] = ts(900)
        source.comment_on(1, comment_sentinel)
        self._sync_numbers(source, 1)

        code, payload, err = self._changes(cursor)
        self.assertEqual(code, 0, err)
        events = self._data(payload)["events"]
        self.assertTrue(events)
        for event in events:
            self._assert_compact_event(event)
        serialized = json.dumps(events, ensure_ascii=False)
        self.assertNotIn(body_sentinel, serialized)
        self.assertNotIn(comment_sentinel, serialized)

    def test_mcp_matches_normalized_complete_cli_envelope_and_reset(self) -> None:
        source = self._seed()
        cursor = self._head()
        body_sentinel = "MCP_RAW_BODY_SENTINEL_110_2cd1"
        source.issues[1]["body"] = body_sentinel
        source.issues[1]["updated_at"] = ts(900)
        self._sync_numbers(source, 1)

        # Each transport computes freshness at response time. Observe both at
        # one instant even if startup or the reset crosses a second boundary.
        with closing(connect(self.db)) as conn:
            stamps = conn.execute(
                "SELECT last_full_sync_at, last_incr_sync_at FROM sync_state WHERE repo = ?",
                (REPO,),
            ).fetchone()
        synced_at = max(stamp for stamp in stamps if stamp)
        observed_at = datetime.fromisoformat(synced_at.replace("Z", "+00:00")) + timedelta(seconds=7)

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                if tz is None:
                    return observed_at.astimezone().replace(tzinfo=None)
                return observed_at.astimezone(tz)

        self.enterContext(patch("zaxbygraph.cli.datetime", FixedDateTime))

        def assert_freshness(payload):
            freshness = payload["freshness"]
            self.assertEqual(freshness["synced_at"], synced_at)
            self.assertIs(type(freshness["age_s"]), int)
            self.assertEqual(freshness["age_s"], 7)

        cli_code, cli_payload, cli_err = self._changes(cursor, scan_budget=50)
        self.assertEqual(cli_code, 0, cli_err)
        session = McpSession(self, repo=REPO, db=str(self.db), stale_after_s=10**9)
        self.addCleanup(session.stop)
        session.initialize()
        response = session.call_tool(
            "changes", {"repo": REPO, "since": cursor, "limit": 100, "scan_budget": 50}
        )
        _result, mcp_payload = tool_envelope(self, response, "CHANGE-CURSOR-REVIEW")

        # Compare the normalized public envelope, including freshness/coverage,
        # scan metadata, and all reset-related fields when present.
        self.assertEqual(mcp_payload, cli_payload)
        assert_freshness(cli_payload)
        assert_freshness(mcp_payload)
        self.assertNotIn(body_sentinel, json.dumps(mcp_payload, ensure_ascii=False))
        with self.subTest(part="reset envelope parity"):
            cli_reset_code, cli_reset, _ = self._changes("foreign-store:999")
            self.assertNotEqual(cli_reset_code, 0)
            reset_response = session.call_tool(
                "changes", {"repo": REPO, "since": "foreign-store:999", "limit": 100}
            )
            _reset_result, mcp_reset = tool_envelope(
                self, reset_response, "CHANGE-CURSOR-RESET-REVIEW"
            )
            self.assertEqual(mcp_reset, cli_reset)
            assert_freshness(cli_reset)
            assert_freshness(mcp_reset)

    def test_shared_actor_fanout_over_cap_resets_only_affected_repo(self) -> None:
        # Exceed the bounded fanout ceiling while keeping the fixture entirely
        # local. The unrelated repo's cursor must remain independently valid.
        fanout = 40
        source = NumberedSource()
        for number in range(1, fanout + 1):
            row = issue(number, title=f"shared actor item {number}", updated_at=ts(number))
            row["user"] = {
                "login": "shared-actor-110",
                "html_url": "https://github.com/shared-actor-110",
                "type": "User",
            }
            source.add_issue(row)
        conn = connect(self.db)
        try:
            init_schema(conn)
            sync_repo(conn, source, REPO)
        finally:
            conn.close()

        unrelated = NumberedSource()
        unrelated.add_issue(issue(7, title="unrelated", updated_at=ts(70)))
        self._sync_numbers(unrelated, 7, repo=OTHER_REPO)
        affected_cursor = self._head(repo=REPO)
        unrelated_cursor = self._head(repo=OTHER_REPO)

        source.issues[1]["user"]["html_url"] = "https://github.com/shared-actor-110/profile-v2"
        source.issues[1]["updated_at"] = ts(fanout + 10)
        with patch.dict(os.environ, {"ZAXBYGRAPH_CHANGE_ENDPOINT_FANOUT_CAP": "32"}):
            self._sync_numbers(source, 1)

        code, affected, _ = self._changes(affected_cursor, repo=REPO)
        self.assertNotEqual(code, 0)
        self.assertEqual(affected.get("error", {}).get("code"), "reset_required")
        code, untouched, err = self._changes(unrelated_cursor, repo=OTHER_REPO)
        self.assertEqual(code, 0, err)
        self.assertEqual(self._data(untouched)["events"], [])
        self.assertEqual(self._data(untouched)["next_cursor"], unrelated_cursor)


if __name__ == "__main__":
    raise SystemExit(unittest.main())
