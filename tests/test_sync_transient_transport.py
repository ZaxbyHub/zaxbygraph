"""Transport and retry-boundary controls for required sync reads."""
from __future__ import annotations

import json
import re
from subprocess import CompletedProcess
from unittest import TestCase
from unittest.mock import patch

from fixtures import REPO, TempDBTest, issue, pr_file, pull, ts
from fixtures_bulk import PageShapedBulkSource
from test_graphql_rename_enrichment import GraphQLRenameSource
from zaxbygraph.github import GhApiSource, GitHubError
from zaxbygraph.graphql import GraphQLSource
from zaxbygraph.sync import SyncError, sync_repo


def gh_response(stderr: str = "", stdout: str = "") -> CompletedProcess[str]:
    return CompletedProcess(["gh"], 1 if stderr else 0, stdout=stdout, stderr=stderr)


class TransportTests(TempDBTest):
    def test_remote_tls_timeout_on_numbered_comment_read_is_retried(self) -> None:
        self.src.add_issue(issue(404, updated_at=ts(1), comments=1))
        error = ('gh: Get "https://api.github.com/repos/acme/forgegate/issues/404/comments": '
                 'net/http: TLS handshake timeout')
        with patch.object(
            self.src, "list_issue_comments", GhApiSource("acme", "forgegate").list_issue_comments
        ), patch("zaxbygraph.github.subprocess.run", side_effect=[
            gh_response(error), gh_response(stdout="[]"),
        ]) as gh, patch("time.sleep") as sleep:
            self.sync()
        self.assertEqual(gh.call_count, 2)
        self.assertEqual(gh.call_args_list[0], gh.call_args_list[1])
        self.assertEqual(self.conn.execute("SELECT state FROM items").fetchone()[0], "open")
        sleep.assert_called_once()

    def test_interrupted_response_retries_same_required_rest_read(self) -> None:
        self.src.add_issue(issue(1, updated_at=ts(1), comments=1))
        with patch.object(
            self.src, "list_issue_comments", GhApiSource("acme", "forgegate").list_issue_comments
        ), patch("zaxbygraph.github.subprocess.run", side_effect=[
            gh_response("gh: unexpected EOF"), gh_response(stdout="[]"),
        ]) as gh, patch("time.sleep") as sleep:
            self.sync()
        self.assertEqual(gh.call_count, 2)
        self.assertEqual(gh.call_args_list[0], gh.call_args_list[1])
        sleep.assert_called_once()

    def test_unrelated_error_messages_remain_single_attempt(self) -> None:
        for message in (
            "gh: validation rejected the string unexpected EOF",
            "gh: TLS certificate verification failed",
        ):
            with self.subTest(message=message), patch.object(
                self.src, "list_issues", side_effect=GitHubError(message)
            ) as read, patch("time.sleep") as sleep:
                with self.assertRaises(SyncError):
                    self.sync()
                read.assert_called_once()
                sleep.assert_not_called()

    def test_item_read_exhaustion_does_not_restart_the_listing(self) -> None:
        self.src.add_issue(issue(1, updated_at=ts(1), comments=1))
        with patch.object(self.src, "list_issues", wraps=self.src.list_issues) as listing, patch.object(
            self.src, "list_issue_comments", side_effect=GitHubError("gh: HTTP 503", response_status=503)
        ) as comments, patch("time.sleep") as sleep:
            with self.assertRaisesRegex(SyncError, "HTTP 503"):
                self.sync()
        listing.assert_called_once()
        self.assertEqual(comments.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    def test_bulk_read_retries_before_restarting_the_listing(self) -> None:
        source = PageShapedBulkSource()
        source.add_issue(issue(1, updated_at=ts(1)))
        with patch.object(source, "list_issues", wraps=source.list_issues) as listing, patch.object(
            source, "fetch_children", side_effect=[GitHubError("gh: HTTP 503"), {}]
        ) as fetch, patch("time.sleep"):
            sync_repo(self.conn, source, REPO, numbers=[1])
        listing.assert_called_once()
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(fetch.call_args_list[0], fetch.call_args_list[1])


class GraphQLTransportTests(TestCase):
    def test_actual_graphql_http_status_is_preserved(self) -> None:
        source = GraphQLSource("acme", "forgegate")
        with patch("zaxbygraph.graphql.subprocess.run", return_value=gh_response(
            "gh: Gateway Timeout (HTTP 504)"
        )):
            with self.assertRaises(GitHubError) as failure:
                source._graphql("query { rateLimit { remaining } }")
        self.assertEqual(failure.exception.response_status, 504)

    def test_gateway_timeout_retries_and_splits_real_query_arguments(self) -> None:
        for status in (502, 504):
            with self.subTest(status=status):
                source = GraphQLSource("acme", "forgegate")
                chunks = []
                rows = [issue(n, updated_at=ts(n)) for n in range(1, 5)]

                def run(*args, **kwargs):
                    query = json.loads(kwargs["input"])["query"]
                    aliases = re.findall(r"\b(i[1-4]): issue\(", query)
                    chunks.append(aliases)
                    if len(aliases) == 4:
                        return gh_response(f"gh: GraphQL timed out (HTTP {status})")
                    repository = {alias: {"number": int(alias[1:])} for alias in aliases}
                    return gh_response(stdout=json.dumps({"data": {"repository": repository}}))

                with patch("zaxbygraph.graphql.subprocess.run", side_effect=run), patch("time.sleep"):
                    result = source.fetch_children(rows)
                self.assertEqual(sorted(result), [1, 2, 3, 4])
                self.assertEqual(chunks, [["i1", "i2", "i3", "i4"], ["i1", "i2", "i3", "i4"],
                                          ["i1", "i2"], ["i3", "i4"]])

    def test_service_unavailable_does_not_split_a_chunk(self) -> None:
        source = GraphQLSource("acme", "forgegate")
        rows = [issue(n, updated_at=ts(n)) for n in range(1, 4)]
        failures = [gh_response("gh: Service Unavailable (HTTP 503)")] * 2
        response = gh_response(stdout=json.dumps({"data": {"repository": {}}}))
        with patch("zaxbygraph.graphql.subprocess.run", side_effect=[
            *failures, response,
        ]) as run, patch("time.sleep"):
            source.fetch_children(rows)
        self.assertEqual(run.call_count, 3)
        self.assertEqual(run.call_args_list[0], run.call_args_list[1])
        self.assertEqual(run.call_args_list[1], run.call_args_list[2])


class FileContinuationTests(TempDBTest):
    def add_pr(self) -> GraphQLRenameSource:
        source = GraphQLRenameSource()
        source.add_pr(issue(1, updated_at=ts(1), kind="pr"),
                      dict(pull(1, changed_files=1), updated_at=ts(1)), [
            dict(pr_file("new.py"), status="renamed", previous_filename="old.py"),
        ])
        return source

    def test_optional_pull_enrichment_keeps_one_attempt(self) -> None:
        source = self.add_pr()
        with patch.object(source, "get_pull", side_effect=GitHubError(
            "gh: HTTP 503", response_status=503
        )) as detail, patch("time.sleep") as sleep:
            sync_repo(self.conn, source, REPO, include_patches=True)
        detail.assert_called_once_with(1)
        sleep.assert_not_called()
        self.assertEqual(source.file_fetches, [1])

    def test_required_flagged_file_continuation_retries(self) -> None:
        source = self.add_pr()
        source.incomplete_graph_files.add(1)
        files = source.files[1]
        with patch.object(source, "list_pr_files", side_effect=[
            GitHubError("gh: HTTP 502", response_status=502), files,
        ]) as fetch, patch("time.sleep") as sleep:
            sync_repo(self.conn, source, REPO)
        self.assertEqual(fetch.call_count, 2)
        sleep.assert_called_once()
        row = self.conn.execute("SELECT path, previous_path FROM pr_files").fetchone()
        self.assertEqual(tuple(row), ("new.py", "old.py"))
