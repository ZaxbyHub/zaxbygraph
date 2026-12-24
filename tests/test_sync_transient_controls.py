"""Controls for retry budget ownership and optional reads."""
from __future__ import annotations

import json
from subprocess import CompletedProcess
from unittest.mock import call, patch

from fixtures import REPO, TempDBTest, issue, pr_file, pull, ts
from test_graphql_rename_enrichment import GraphQLRenameSource
from zaxbygraph.github import GhApiSource, GitHubError
from zaxbygraph.graphql import GraphQLSource
from zaxbygraph.sync import SyncError, sync_repo


class RetryScopeControls(TempDBTest):
    def test_graphql_exhaustion_stops_at_the_chunk_budget(self) -> None:
        source = GraphQLSource("acme", "forgegate")
        with patch.object(
            source, "list_issues", side_effect=lambda _: iter([[issue(1, updated_at=ts(1))]])
        ) as listing, patch.object(source, "_fetch_children_chunk", side_effect=GitHubError(
            "gh: HTTP 503", response_status=503
        )) as chunk, patch(
            "zaxbygraph.sync._attach_capabilities", return_value=False
        ), patch("zaxbygraph.github.time") as retry_clock:
            with self.assertRaisesRegex(SyncError, "HTTP 503"):
                sync_repo(self.conn, source, REPO)
        listing.assert_called_once()
        self.assertEqual(chunk.call_count, 3)
        self.assertEqual(retry_clock.sleep.call_args_list, [call(1), call(2)])

    def rename_source(self) -> GraphQLRenameSource:
        source = GraphQLRenameSource()
        source.add_pr(
            issue(404, updated_at=ts(1), kind="pr"),
            dict(pull(404, changed_files=1), updated_at=ts(1)),
            [dict(pr_file("new.py"), status="renamed", previous_filename="old.py")],
        )
        return source

    def test_optional_rename_wire_failure_is_single_attempt(self) -> None:
        source = self.rename_source()
        failure = CompletedProcess(["gh"], 1, stdout="", stderr="gh: unexpected EOF")
        with patch.object(
            source, "list_pr_files", GhApiSource("acme", "forgegate").list_pr_files
        ), patch("zaxbygraph.github.subprocess.run", return_value=failure) as gh, patch(
            "zaxbygraph.github.time"
        ) as retry_clock:
            with self.assertRaisesRegex(SyncError, "unexpected EOF"):
                sync_repo(self.conn, source, REPO)
        gh.assert_called_once()
        retry_clock.sleep.assert_not_called()
        self.assertEqual(self.count("SELECT COUNT(*) FROM items"), 0)

    def test_optional_rename_blank_output_preserves_single_attempt(self) -> None:
        source = self.rename_source()
        reply = CompletedProcess(["gh"], 0, stdout="", stderr="")
        with patch.object(
            source, "list_pr_files", GhApiSource("acme", "forgegate").list_pr_files
        ), patch("zaxbygraph.github.subprocess.run", return_value=reply) as gh, patch(
            "zaxbygraph.github.time"
        ) as retry_clock:
            sync_repo(self.conn, source, REPO)

        gh.assert_called_once()
        retry_clock.sleep.assert_not_called()
        self.assertIsNone(self.conn.execute("SELECT previous_path FROM pr_files").fetchone()[0])

    def test_optional_confirming_pull_read_stays_single_attempt(self) -> None:
        source = self.rename_source()
        success = CompletedProcess(["gh"], 0, stdout=json.dumps(source.pulls[404]), stderr="")
        failure = CompletedProcess(["gh"], 1, stdout="", stderr="gh: HTTP 503")
        with patch.object(source, "get_pull", GhApiSource("acme", "forgegate").get_pull), patch(
            "zaxbygraph.github.subprocess.run", side_effect=[success, failure]
        ) as gh, patch("zaxbygraph.github.time") as retry_clock:
            sync_repo(self.conn, source, REPO, include_patches=True)
        self.assertEqual(gh.call_count, 2)
        retry_clock.sleep.assert_not_called()
        self.assertEqual(source.file_fetches, [404])

    def test_flagged_pull_revision_reads_retry_at_their_own_boundaries(self) -> None:
        source = self.rename_source()
        source.incomplete_graph_files.add(404)
        pull_payload = source.pulls[404]
        failed = GitHubError("gh: HTTP 502", response_status=502)
        with patch.object(source, "get_pull", side_effect=[
            failed, pull_payload, failed, pull_payload,
        ]) as details, patch("zaxbygraph.github.time") as retry_clock:
            sync_repo(self.conn, source, REPO)
        self.assertEqual(details.call_count, 4)
        self.assertEqual(retry_clock.sleep.call_args_list, [call(1), call(1)])
        self.assertEqual(source.file_fetches, [404])
        self.assertEqual(self.conn.execute("SELECT previous_path FROM pr_files").fetchone()[0], "old.py")
