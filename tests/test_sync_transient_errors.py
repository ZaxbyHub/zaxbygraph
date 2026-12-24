"""Offline checks for retrying required reads during sync."""
from __future__ import annotations

import json
from subprocess import CompletedProcess
from unittest import TestCase
from unittest.mock import call, patch

from fixtures import REPO, FakeGitHubSource, TempDBTest, issue, ts
from fixtures_bulk import PageShapedBulkSource
from zaxbygraph.github import GhApiSource, GitHubError, GitHubTransportError
from zaxbygraph.graphql import GraphQLSource
from zaxbygraph.sync import SyncError, sync_repo


class RequiredReadRetryTests(TempDBTest):
    def test_listing_one_error_retries_blank_subprocess_output(self) -> None:
        listing = GhApiSource("acme", "forgegate").list_issues
        row = issue(1, updated_at=ts(1))
        valid = CompletedProcess(["gh"], 0, stdout=json.dumps([row]), stderr="")
        replies = [CompletedProcess(["gh"], 0, stdout=" ", stderr=""), valid, valid]
        with patch.object(self.src, "list_issues", listing), patch(
            "zaxbygraph.github.subprocess.run", side_effect=replies
        ) as gh, patch("zaxbygraph.github.time") as clock:
            result = self.sync()

        self.assertEqual(result["ingested"], 1)
        self.assertEqual(gh.call_args_list, [gh.call_args] * 3)
        self.assertEqual(clock.sleep.call_args_list, [call(1)])

    def test_comments_two_errors_repeat_the_required_read(self) -> None:
        comments = GhApiSource("acme", "forgegate").list_issue_comments
        self.src.add_issue(issue(1, updated_at=ts(1), comments=1))
        replies = [
            CompletedProcess(["gh"], 0, stdout="", stderr=""),
            CompletedProcess(["gh"], 1, stdout="", stderr=" "),
            CompletedProcess(["gh"], 0, stdout="[]", stderr=""),
        ]
        with patch.object(self.src, "list_issue_comments", comments), patch(
            "zaxbygraph.github.subprocess.run", side_effect=replies
        ) as gh, patch("zaxbygraph.github.time") as clock:
            result = self.sync()

        self.assertEqual(result["ingested"], 1)
        self.assertEqual(gh.call_args_list, [gh.call_args] * 3)
        self.assertEqual(clock.sleep.call_args_list, [call(1), call(2)])

    def test_control_valid_empty_listing_is_not_retried(self) -> None:
        listing = GhApiSource("acme", "forgegate").list_issues
        reply = CompletedProcess(["gh"], 0, stdout="[]", stderr="")
        with patch.object(self.src, "list_issues", listing), patch(
            "zaxbygraph.github.subprocess.run", return_value=reply
        ) as gh, patch("zaxbygraph.github.time") as clock:
            result = self.sync()

        self.assertEqual(result["ingested"], 0)
        self.assertEqual(gh.call_args_list, [gh.call_args] * 2)
        clock.sleep.assert_not_called()

    def test_listing_progress_renews_the_retry_budget(self) -> None:
        first = issue(1, updated_at=ts(1))
        second = issue(2, updated_at=ts(2))
        floors = []

        def listing(since):
            floors.append(since)
            if len(floors) <= 2:
                raise GitHubError("HTTP 503", response_status=503)
            yield first
            if len(floors) == 3:
                raise GitHubError("HTTP 503", response_status=503)
            yield second

        with patch.object(self.src, "list_issues", side_effect=listing), patch(
            "zaxbygraph.github.time"
        ) as clock:
            result = self.sync()

        self.assertEqual(floors, [None, None, None, ts(1), None])
        self.assertEqual(result["issues_since"], ts(2))
        self.assertEqual(result["ingested"], 2)
        self.assertEqual(clock.sleep.call_args_list, [call(1), call(2), call(1)])

    def test_listing_resumes_at_the_inclusive_committed_watermark(self) -> None:
        source = FakeGitHubSource()
        floors = []

        def listing(since):
            floors.append(since)
            yield issue(1, updated_at=ts(1))
            if len(floors) == 1:
                raise GitHubError("gh: HTTP 502", response_status=502)
            yield issue(2, updated_at=ts(2))

        with patch.object(source, "list_issues", side_effect=listing), patch(
            "zaxbygraph.sync.time.sleep"
        ) as sleep:
            result = sync_repo(self.conn, source, REPO)
        self.assertEqual(result["ingested"], 2)
        self.assertEqual(result["issues_since"], ts(2))
        self.assertEqual(floors[:2], [None, ts(1)])
        self.assertEqual(self.count("SELECT COUNT(*) FROM items"), 2)
        self.assertEqual(sleep.call_count, 1)

    def test_bulk_fetch_retries_real_gh_error_shapes(self) -> None:
        source = PageShapedBulkSource()
        source.add_issue(issue(1, updated_at=ts(1)))
        error = GitHubError("gh: HTTP 503")
        with patch.object(source, "fetch_children", side_effect=[error, {}]) as fetch, patch(
            "zaxbygraph.sync.time.sleep"
        ) as sleep:
            result = sync_repo(self.conn, source, REPO)
        self.assertEqual(result["ingested"], 1)
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(fetch.call_args_list[0], fetch.call_args_list[1])
        self.assertEqual(sleep.call_count, 1)

    def test_required_comment_retries_with_increasing_backoff(self) -> None:
        self.src.add_issue(issue(1, updated_at=ts(1), comments=1))
        failures = [
            GitHubError("gh: HTTP 504", response_status=504),
            GitHubError("gh: Get https://api.github.com/: net/http: TLS handshake timeout"),
        ]
        with patch.object(
            self.src, "list_issue_comments", side_effect=[*failures, []]
        ) as comments, patch("zaxbygraph.sync.time.sleep") as sleep:
            result = self.sync()
        self.assertEqual(result["ingested"], 1)
        self.assertEqual(comments.call_count, 3)
        delays = [call.args[0] for call in sleep.call_args_list]
        self.assertEqual(len(delays), 2)
        self.assertGreater(delays[1], delays[0])

    def test_control_persistent_transient_failure_is_bounded_and_reported(self) -> None:
        error = GitHubError("gh: HTTP 503", response_status=503)
        with patch.object(self.src, "list_issues", side_effect=error) as listing, patch(
            "zaxbygraph.sync.time.sleep"
        ) as sleep:
            with self.assertRaisesRegex(SyncError, "HTTP 503"):
                self.sync()
        self.assertEqual(listing.call_count, 3)
        self.assertEqual(sleep.call_args_list, [call(1), call(2)])
        self.assertEqual(self.count("SELECT COUNT(*) FROM items"), 0)
        self.assertIn("HTTP 503", self.conn.execute(
            "SELECT last_error FROM sync_state WHERE repo = ?", (REPO,)
        ).fetchone()[0])

    def test_control_permanent_failure_and_local_process_timeout_do_not_retry(self) -> None:
        for error in (
            GitHubError("gh: HTTP 404", status=404, response_status=404),
            GitHubTransportError("gh api timed out after 300s: repos/o/r/issues"),
        ):
            with self.subTest(error=str(error)), patch.object(
                self.src, "list_issues", side_effect=error
            ) as listing, patch("zaxbygraph.sync.time.sleep") as sleep:
                with self.assertRaises(SyncError):
                    self.sync()
                self.assertEqual(listing.call_count, 1)
                sleep.assert_not_called()


class AdaptiveChildrenRetryTests(TestCase):
    def test_children_one_error_retries_blank_subprocess_output(self) -> None:
        source = GraphQLSource("acme", "forgegate")
        payload = {"data": {"repository": {"i1": {"number": 1}}}}
        replies = [
            CompletedProcess(["gh"], 0, stdout="", stderr=""),
            CompletedProcess(["gh"], 0, stdout=json.dumps(payload), stderr=""),
        ]
        with patch("zaxbygraph.graphql.subprocess.run", side_effect=replies) as gh, patch(
            "zaxbygraph.github.time"
        ) as clock:
            children = source.fetch_children([issue(1, updated_at=ts(1))])

        self.assertEqual(sorted(children), [1])
        self.assertEqual(gh.call_args_list, [gh.call_args] * 2)
        self.assertEqual(clock.sleep.call_args_list, [call(1)])

    def test_repeated_gateway_timeout_splits_the_failed_children_query(self) -> None:
        source = GraphQLSource("o", "r")
        rows = [issue(number, updated_at=ts(number)) for number in range(1, 5)]
        chunks = []

        def fetch(chunk):
            chunks.append([row["number"] for row in chunk])
            if len(chunk) > 2:
                raise GitHubError("gh: HTTP 504", response_status=504)
            return {row["number"]: {} for row in chunk}

        with patch.object(source, "_fetch_children_chunk", side_effect=fetch), patch(
            "time.sleep"
        ) as sleep:
            observed = source.fetch_children(rows)
        self.assertEqual(sorted(observed), [1, 2, 3, 4])
        self.assertEqual(chunks, [[1, 2, 3, 4], [1, 2, 3, 4], [1, 2], [3, 4]])
        self.assertEqual(sleep.call_count, 2)

    def test_split_halves_each_retry_once(self) -> None:
        source = GraphQLSource("acme", "forgegate")
        rows = [issue(n, updated_at=ts(n)) for n in range(1, 5)]
        full = tuple(range(1, 5))
        left, right = (1, 2), (3, 4)
        calls = []

        def fetch(batch):
            numbers = tuple(row["number"] for row in batch)
            calls.append(numbers)
            if numbers == full or calls.count(numbers) == 1:
                raise GitHubError("HTTP 504", response_status=504)
            return {number: {} for number in numbers}

        with patch.object(source, "_fetch_children_chunk", side_effect=fetch), patch(
            "zaxbygraph.github.time"
        ) as clock:
            children = source.fetch_children(rows)

        self.assertEqual(sorted(children), list(full))
        self.assertEqual(calls, [full, full, left, left, right, right])
        self.assertEqual(clock.sleep.call_args_list, [call(1), call(2), call(1), call(1)])
