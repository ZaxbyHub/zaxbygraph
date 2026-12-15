"""Acceptance checks for GraphQL rename enrichment through the sync path."""

from __future__ import annotations

from copy import deepcopy
import json
import subprocess
import unittest
from unittest.mock import patch

from fixtures import REPO, FakeGitHubSource, TempDBTest, issue, pr_file, pull, ts
from replay import JsonlReplaySource
from zaxbygraph.db import connect, init_schema
from zaxbygraph.github import GhApiSource, GitHubError
from zaxbygraph.graphql import GraphQLSource
from zaxbygraph.query import item
from zaxbygraph.sync import SyncError, sync_repo


def _connection(files: list[dict], *, incomplete: bool = False) -> dict:
    return {
        "nodes": deepcopy(files),
        "pageInfo": {"hasNextPage": incomplete, "endCursor": "cursor" if incomplete else None},
    }


class GraphQLRenameSource(FakeGitHubSource):
    """Fake bulk source that uses the production GraphQL node mapper."""

    def __init__(self) -> None:
        super().__init__()
        self.graph_files: dict[int, list[dict]] = {}
        self.incomplete_graph_files: set[int] = set()
        self.missing_graph_revision: set[int] = set()
        self.closing_refs: dict[int, list[dict]] = {}
        self.rest_files: dict[int, list[dict]] = {}
        self.failing_file_fetches: set[int] = set()
        self.file_fetches: list[int] = []
        self.after_files: dict[int, dict] = {}

    def add_pr(self, rec: dict, pull_raw: dict, files: list[dict] | None = None) -> None:
        pull_raw = deepcopy(pull_raw)
        pull_raw["base"]["sha"] = "a" * 40
        pull_raw["head"]["sha"] = "b" * 40
        super().add_pr(rec, pull_raw, files)

    def fetch_children(self, items: list[dict]) -> dict[int, dict]:
        mapper = GraphQLSource("acme", "forgegate")
        result = {}
        for item in items:
            number = int(item["number"])
            if number not in self.pulls:
                continue
            nodes = self.graph_files.get(
                number,
                [{"path": "new.py", "changeType": "RENAMED", "additions": 1, "deletions": 1}],
            )
            pull_raw = self.pulls[number]
            node = {
                "number": number,
                "baseRefName": pull_raw["base"]["ref"],
                "baseRefOid": pull_raw["base"]["sha"],
                "headRefName": pull_raw["head"]["ref"],
                "headRefOid": pull_raw["head"]["sha"],
                "mergedAt": pull_raw["merged_at"],
                "updatedAt": pull_raw["updated_at"],
                "changedFiles": pull_raw["changed_files"],
                "files": _connection(
                    nodes, incomplete=number in self.incomplete_graph_files
                ),
            }
            if number in self.missing_graph_revision:
                del node["headRefOid"]
            if number in self.closing_refs:
                node["closingIssuesReferences"] = _connection(self.closing_refs[number])
            result[number] = mapper._children_from_node(node, kind="pr")
        return result

    def list_pr_files(self, number: int) -> list[dict]:
        self.file_fetches.append(number)
        if number in self.failing_file_fetches:
            raise GitHubError("fixture file detail unavailable", status=503)
        if number in self.after_files:
            self.pulls[number].update(self.after_files[number])
        return deepcopy(self.rest_files.get(number, self.files.get(number, [])))


class GraphQLRenameEnrichmentTests(TempDBTest):
    def test_rest_only_rename_requires_stable_pull_revision(self) -> None:
        for number, outcome in ((720, "stable"), (721, "changed"), (722, "missing"), (723, "error")):
            with self.subTest(outcome=outcome):
                class RestSource(FakeGitHubSource):
                    file_read = False

                    def list_pr_files(self, n):
                        self.file_read = True
                        return super().list_pr_files(n)

                    def get_pull(self, n):
                        if self.file_read and outcome == "error":
                            raise GitHubError("confirmation unavailable", status=404)
                        result = deepcopy(super().get_pull(n))
                        if self.file_read and outcome == "changed":
                            result["head"]["sha"] = "c" * 40
                        elif self.file_read and outcome == "missing":
                            result.pop("head", None)
                        return result

                prior = f"prior-{number}.py"
                first = FakeGitHubSource()
                self._add_pr(first, number, number, [pr_file(prior)])
                sync_repo(self.conn, first, REPO, force=True)

                source = RestSource()
                path = f"rest-{number}.py"
                self._add_pr(source, number, number + 1, [dict(
                    pr_file(path), status="renamed", previous_filename="old.py", patch="patch text"
                )])
                bundle = self.db_path.with_name(f"rest-revision-{number}")
                sync_repo(self.conn, source, REPO, force=True,
                          include_patches=True, jsonl_path=bundle)
                statement = (
                    "SELECT path, previous_path, patch, file_observation_retained "
                    "FROM pr_files WHERE number = ? ORDER BY path"
                )
                expected = [(path, "old.py", "patch text", 0)] if outcome == "stable" else [
                    (prior, None, None, 1), (path, None, "patch text", 1)
                ]
                self.assertEqual(
                    [tuple(row) for row in self.conn.execute(statement, (number,))],
                    expected,
                )
                replay = connect(self.db_path.with_name(f"replay-rest-{number}.db"))
                try:
                    init_schema(replay)
                    sync_repo(replay, first, REPO, force=True)
                    sync_repo(replay, JsonlReplaySource(bundle / "events.jsonl"), REPO,
                              force=True, include_patches=True)
                    self.assertEqual(
                        [tuple(row) for row in replay.execute(statement, (number,))],
                        expected,
                    )
                finally:
                    replay.close()

    def test_rest_only_ordinary_files_do_not_reread_pull(self) -> None:
        class RestSource(FakeGitHubSource):
            pull_reads = 0

            def get_pull(self, n):
                self.pull_reads += 1
                return super().get_pull(n)

        source = RestSource()
        self._add_pr(source, 724, 724, [pr_file("ordinary.py")])
        sync_repo(self.conn, source, REPO, include_patches=True)
        self.assertEqual(source.pull_reads, 1)

    def test_unbound_count_match_keeps_prior_file_inventory(self) -> None:
        first = FakeGitHubSource()
        self._add_pr(first, 718, 10, [pr_file("prior.py")])
        sync_repo(self.conn, first, REPO)
        source = GraphQLRenameSource()
        self._add_pr(source, 718, 100, [pr_file("other.py")])
        source.graph_files[718] = [
            {"path": "prior.py", "changeType": "MODIFIED", "additions": 1, "deletions": 1}
        ]
        source.after_files[718] = {"head": dict(source.pulls[718]["head"], sha="c" * 40)}
        sync_repo(self.conn, source, REPO, include_patches=True)
        self.assertEqual(
            [row[0] for row in self.conn.execute("SELECT path FROM pr_files ORDER BY path")],
            ["other.py", "prior.py"],
        )

    def test_missing_required_file_endpoint_does_not_tombstone_listed_pr(self) -> None:
        first = FakeGitHubSource()
        self._add_pr(first, 719, 10, [pr_file("prior.py")])
        sync_repo(self.conn, first, REPO)
        source = GraphQLRenameSource()
        self._add_pr(source, 719, 100, [pr_file("prior.py")])
        with patch.object(source, "list_pr_files", side_effect=GitHubError("missing", status=404)):
            with self.assertRaises(SyncError):
                sync_repo(self.conn, source, REPO, include_patches=True)
        self.assertEqual(self.conn.execute("SELECT path FROM pr_files").fetchone()[0], "prior.py")

    def test_absent_graphql_files_does_not_admit_unbound_origin(self) -> None:
        class NoGraphFiles(GraphQLRenameSource):
            def fetch_children(self, items: list[dict]) -> dict[int, dict]:
                result = super().fetch_children(items)
                for children in result.values():
                    children.pop("files", None)
                    children.pop("files_incomplete", None)
                return result

        source = NoGraphFiles()
        self._add_pr(source, 716, 10, [
            dict(pr_file("absent-new.py"), status="renamed", previous_filename="old.py")
        ])
        source.after_files[716] = {"head": dict(source.pulls[716]["head"], sha="c" * 40)}
        sync_repo(self.conn, source, REPO)
        self.assertEqual(source.file_fetches, [716])
        self.assertIsNone(self.conn.execute(
            "SELECT previous_path FROM pr_files WHERE path = ?", ("absent-new.py",)
        ).fetchone()[0])
        self.assertTrue(item(self.conn, 716, REPO)["files"][0]["file_observation_retained"])

    def test_metadata_failure_does_not_skip_required_patch_fetch(self) -> None:
        source = GraphQLRenameSource()
        self._add_pr(source, 717, 10, [
            dict(pr_file("failure-new.py"), status="renamed", previous_filename="old.py", patch="patch text")
        ])
        source.graph_files[717] = [
            {"path": "failure-new.py", "changeType": "RENAMED", "additions": 1, "deletions": 1}
        ]
        with patch.object(source, "get_pull", side_effect=GitHubError("unavailable", status=503)):
            sync_repo(self.conn, source, REPO, include_patches=True)
        self.assertEqual(source.file_fetches, [717])
        row = self.conn.execute(
            "SELECT previous_path, patch FROM pr_files WHERE path = ?", ("failure-new.py",)
        ).fetchone()
        self.assertEqual(tuple(row), (None, "patch text"))

    def test_truncated_nonrename_prefix_requires_revision_for_rest_origins(self) -> None:
        for number, changed in ((711, True), (712, False)):
            with self.subTest(changed=changed):
                source = GraphQLRenameSource()
                path = f"new-{number}.py"
                self._add_pr(source, number, number, [
                    dict(pr_file(path), status="renamed", previous_filename="old.py"),
                    pr_file("prefix.py"),
                ])
                source.graph_files[number] = [
                    {"path": "prefix.py", "changeType": "MODIFIED", "additions": 1, "deletions": 1}
                ]
                source.incomplete_graph_files.add(number)
                if changed:
                    source.after_files[number] = {"head": dict(source.pulls[number]["head"], sha="c" * 40)}
                sync_repo(self.conn, source, REPO, force=True)
                row = self.conn.execute("SELECT previous_path FROM pr_files WHERE path = ?", (path,)).fetchone()
                self.assertIsNotNone(row)
                self.assertEqual(row[0], None if changed else "old.py")

    def test_patch_fetch_requires_revision_for_rest_origins(self) -> None:
        for number, changed in ((713, True), (714, False), (715, None)):
            with self.subTest(changed=changed):
                source = GraphQLRenameSource()
                path = f"new-{number}.py"
                self._add_pr(source, number, number, [
                    dict(pr_file(path), status="renamed", previous_filename="old.py", patch="patch text")
                ])
                source.graph_files[number] = [
                    {"path": path, "changeType": "RENAMED", "additions": 1, "deletions": 1}
                ]
                if changed is True:
                    source.after_files[number] = {"head": dict(source.pulls[number]["head"], sha="c" * 40)}
                elif changed is None:
                    source.missing_graph_revision.add(number)
                sync_repo(self.conn, source, REPO, force=True, include_patches=True)
                row = self.conn.execute("SELECT previous_path FROM pr_files WHERE path = ?", (path,)).fetchone()
                self.assertIsNotNone(row)
                self.assertEqual(row[0], "old.py" if changed is False else None)

    def _add_pr(
        self,
        source: GraphQLRenameSource | FakeGitHubSource,
        number: int,
        updated: int,
        files: list[dict],
    ) -> None:
        source.add_pr(
            issue(number, kind="pr", updated_at=ts(updated)),
            dict(pull(number, merged=True), updated_at=ts(updated),
                 base={"ref": "main", "sha": "a" * 40},
                 head={"ref": f"feat/{number}", "sha": "b" * 40}),
            files,
        )

    def test_short_mandatory_rest_lookup_retains_unseen_files_with_matching_revision(self) -> None:
        for number, include_patches, offset in ((621, False, 10), (622, True, 1000)):
            with self.subTest(include_patches=include_patches):
                first = FakeGitHubSource()
                self._add_pr(first, number, offset, [
                    dict(pr_file("prior.py"), patch="prior patch"),
                    dict(pr_file("visible.py"), patch="old visible patch"),
                ])
                sync_repo(self.conn, first, REPO, include_patches=include_patches)
                update = GraphQLRenameSource()
                self._add_pr(update, number, offset + 10, [
                    dict(pr_file("visible.py"), patch="new visible patch"),
                    dict(pr_file("new.py"), status="renamed", previous_filename="old.py",
                         patch="fixture"),
                ])
                update.graph_files[number] = [
                    {"path": "visible.py", "changeType": "MODIFIED", "additions": 1, "deletions": 1}
                ]
                update.incomplete_graph_files.add(number)
                update.pulls[number]["changed_files"] = 3
                sync_repo(self.conn, update, REPO, include_patches=include_patches)
                rows = self.conn.execute(
                    "SELECT path, previous_path, file_observation_retained, patch FROM pr_files "
                    "WHERE repo=? AND number=? ORDER BY path", (REPO, number)
                )
                self.assertEqual([tuple(row) for row in rows], [
                    ("new.py", "old.py", 0, "fixture" if include_patches else None),
                    ("prior.py", None, 1, "prior patch" if include_patches else None),
                    ("visible.py", None, 0, "new visible patch" if include_patches else None),
                ])

    def test_renamed_files_request_only_the_affected_pr_rest_details(self) -> None:
        source = GraphQLRenameSource()
        self._add_pr(
            source, 601, 10,
            [dict(pr_file("new.py"), status="renamed", previous_filename="old.py")],
        )
        self._add_pr(source, 602, 20, [pr_file("changed.py")])
        source.graph_files[601] = [
            {"path": "new.py", "changeType": "RENAMED", "additions": 1, "deletions": 1}
        ]
        source.graph_files[602] = [
            {"path": "changed.py", "changeType": "MODIFIED", "additions": 1, "deletions": 1}
        ]

        sync_repo(self.conn, source, REPO)

        self.assertEqual(source.file_fetches, [601])
        self.assertEqual(
            self.conn.execute(
                "SELECT previous_path FROM pr_files WHERE repo=? AND number=601",
                (REPO,),
            ).fetchone()[0],
            "old.py",
        )

    def test_optional_rename_enrichment_handles_real_gh_503_stderr(self) -> None:
        source = GraphQLRenameSource()
        self._add_pr(source, 601, 10, [
            dict(pr_file("new.py"), status="renamed", previous_filename="old.py")
        ])
        failed = subprocess.CompletedProcess(
            ["gh"], 1, stdout="", stderr="gh: Service Unavailable (HTTP 503)"
        )
        with patch.object(source, "list_pr_files", GhApiSource("acme", "forgegate").list_pr_files):
            with patch("zaxbygraph.github.subprocess.run", return_value=failed) as gh:
                sync_repo(self.conn, source, REPO)
        gh.assert_called_once()
        self.assertEqual(
            tuple(self.conn.execute("SELECT path, previous_path FROM pr_files").fetchone()),
            ("new.py", None),
        )

    def test_failed_required_continuation_preserves_inventory_and_watermark(self) -> None:
        first = FakeGitHubSource()
        self._add_pr(first, 601, 10, [
            dict(pr_file("new.py"), status="renamed", previous_filename="old.py"),
            pr_file("outside.py"),
        ])
        sync_repo(self.conn, first, REPO)
        update = GraphQLRenameSource()
        self._add_pr(update, 601, 100, first.files[601])
        update.incomplete_graph_files.add(601)
        for status in (503, 404, 410):
            with self.subTest(status=status):
                with patch.object(update, "list_pr_files", side_effect=GitHubError(
                    "fixture continuation unavailable", status=status
                )):
                    with self.assertRaises(SyncError):
                        sync_repo(self.conn, update, REPO)
                self.assertEqual(
                    self.conn.execute("SELECT issues_since FROM sync_state").fetchone()[0],
                    ts(10),
                )
                self.assertEqual(
                    [tuple(row) for row in self.conn.execute(
                        "SELECT path, previous_path FROM pr_files ORDER BY path"
                    )],
                    [("new.py", "old.py"), ("outside.py", None)],
                )

    def test_successful_enrichment_records_complete_files_without_opt_in_patch(self) -> None:
        source = GraphQLRenameSource()
        self._add_pr(source, 601, 10, [
            dict(pr_file("new.py"), status="renamed", previous_filename="old.py",
                 patch="rename patch body")
        ])
        bundle = self.db_path.with_name("enrichment")
        sync_repo(self.conn, source, REPO, jsonl_path=bundle)
        records = [
            json.loads(line)
            for line in (bundle / "events.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        payload, = [row["payload"] for row in records if row["resource"] == "item_bundle"]
        with self.subTest("complete"):
            self.assertTrue(payload["children_complete"]["files"])
            self.assertTrue(payload["children_complete"]["files_inventory"])
        with self.subTest("no patch"):
            self.assertNotIn("patch", payload["files"][0])
            self.assertEqual(payload["files"][0]["previous_filename"], "old.py")

    def test_malformed_filename_in_required_continuation_is_not_hashed(self) -> None:
        source = GraphQLRenameSource()
        self._add_pr(source, 601, 10, [
            dict(pr_file("new.py"), status="renamed", previous_filename="old.py"),
            pr_file(["wrong-type"]),
        ])
        source.incomplete_graph_files.add(601)
        sync_repo(self.conn, source, REPO)
        self.assertEqual(
            [tuple(row) for row in self.conn.execute("SELECT path, previous_path FROM pr_files")],
            [("new.py", "old.py")],
        )

    def test_rest_origin_from_changed_revision_does_not_join_graphql(self) -> None:
        source = GraphQLRenameSource()
        self._add_pr(source, 601, 10, [
            dict(pr_file("new.py"), status="renamed", previous_filename="other-revision.py")
        ])
        source.after_files[601] = {
            "head": dict(source.pulls[601]["head"], sha="c" * 40)
        }
        sync_repo(self.conn, source, REPO)
        self.assertEqual(source.file_fetches, [601])
        self.assertEqual(
            tuple(self.conn.execute("SELECT path, previous_path FROM pr_files").fetchone()),
            ("new.py", None),
        )

    def test_changed_revision_during_required_continuation_keeps_prior_rows(self) -> None:
        first = FakeGitHubSource()
        self._add_pr(first, 601, 10, [
            dict(pr_file("new.py"), status="renamed", previous_filename="old.py"),
            pr_file("outside.py"),
        ])
        sync_repo(self.conn, first, REPO)
        partial = GraphQLRenameSource()
        self._add_pr(partial, 601, 100, [
            dict(pr_file("new.py"), status="renamed", previous_filename="other-revision.py"),
        ])
        partial.incomplete_graph_files.add(601)
        partial.after_files[601] = {
            "base": dict(partial.pulls[601]["base"], sha="c" * 40)
        }
        with self.assertRaises(SyncError):
            sync_repo(self.conn, partial, REPO)
        self.assertEqual(
            [tuple(row) for row in self.conn.execute(
                "SELECT path, previous_path FROM pr_files ORDER BY path"
            )],
            [("new.py", "old.py"), ("outside.py", None)],
        )
        self.assertEqual(
            self.conn.execute("SELECT issues_since FROM sync_state").fetchone()[0], ts(10)
        )

    def test_missing_graphql_oid_resolves_required_files_from_rest_only(self) -> None:
        source = GraphQLRenameSource()
        self._add_pr(source, 601, 10, [
            dict(pr_file("new.py"), status="renamed", previous_filename="rest-old.py"),
            pr_file("rest-only.py"),
        ])
        source.pulls[601]["changed_files"] = 2
        source.graph_files[601] = [
            {"path": "graphql-prefix.py", "changeType": "RENAMED", "additions": 1,
             "deletions": 1},
        ]
        source.incomplete_graph_files.add(601)
        source.missing_graph_revision.add(601)
        source.add_issue(issue(602, updated_at=ts(20)))
        source.rest_files[601] = source.files[601][:1]
        with self.assertRaisesRegex(SyncError, "REST file continuation is incomplete"):
            sync_repo(self.conn, source, REPO)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM pr_files").fetchone()[0], 0)
        self.assertIsNone(
            self.conn.execute("SELECT issues_since FROM sync_state").fetchone()[0]
        )

        del source.rest_files[601]
        sync_repo(self.conn, source, REPO)
        self.assertEqual(source.file_fetches, [601, 601])
        self.assertEqual(
            [tuple(row) for row in self.conn.execute(
                "SELECT path, previous_path FROM pr_files ORDER BY path"
            )],
            [("new.py", "rest-old.py"), ("rest-only.py", None)],
        )
        self.assertEqual(
            self.conn.execute("SELECT issues_since FROM sync_state").fetchone()[0], ts(20)
        )

    def test_rest_only_files_preserve_graphql_closing_reference_in_record_and_replay(self) -> None:
        source = GraphQLRenameSource()
        source.add_issue(issue(600, updated_at=ts(5)))
        self._add_pr(source, 601, 10, [
            dict(pr_file("new.py"), status="renamed", previous_filename="old.py"),
        ])
        source.incomplete_graph_files.add(601)
        source.missing_graph_revision.add(601)
        source.closing_refs[601] = [{"number": 600, "repository": {"nameWithOwner": REPO}}]
        bundle = self.db_path.with_name("closure-recording")
        sync_repo(self.conn, source, REPO, jsonl_path=bundle)

        statement = (
            "SELECT src_id, dst_id, source FROM edges WHERE repo=? "
            "AND rel='closes' AND src_type='item' AND dst_type='item' AND src_id='601'"
        )
        self.assertEqual(
            [tuple(row) for row in self.conn.execute(statement, (REPO,))],
            [("601", "600", "closing_ref")],
        )
        replay = connect(self.db_path.with_name("closure-replay.db"))
        try:
            init_schema(replay)
            sync_repo(replay, JsonlReplaySource(bundle / "events.jsonl"), REPO)
            self.assertEqual(
                [tuple(row) for row in replay.execute(statement, (REPO,))],
                [("601", "600", "closing_ref")],
            )
        finally:
            replay.close()

    def test_short_matched_continuation_retains_unseen_files_until_complete(self) -> None:
        first = FakeGitHubSource()
        fresh = dict(pr_file("new.py"), status="renamed", previous_filename="old.py")
        self._add_pr(first, 601, 10, [
            fresh, pr_file("outside.py"),
            dict(pr_file("unseen.py"), status="renamed", previous_filename="before.py"),
        ])
        sync_repo(self.conn, first, REPO)
        after = GraphQLRenameSource()
        self._add_pr(after, 601, 100, [fresh, pr_file("appeared.py")])
        after.pulls[601]["changed_files"] = 4
        after.incomplete_graph_files.add(601)
        bundle = self.db_path.with_name("short-inventory")
        sync_repo(self.conn, after, REPO, jsonl_path=bundle)

        statement = (
            "SELECT path, previous_path, previous_path_retained FROM pr_files ORDER BY path"
        )
        stored = [tuple(row) for row in self.conn.execute(statement)]
        self.assertEqual(stored, [
            ("appeared.py", None, 0), ("new.py", "old.py", 0), ("outside.py", None, 0),
            ("unseen.py", "before.py", 1),
        ])
        self.assertEqual(
            self.conn.execute("SELECT issues_since FROM sync_state").fetchone()[0], ts(100)
        )
        self.assertIsNotNone(self.conn.execute(
            "SELECT note FROM fetch_log WHERE resource='item' AND resource_id='601' "
            "AND note LIKE 'children incomplete:%files%'"
        ).fetchone())
        replay = connect(self.db_path.with_name("short-inventory-replay.db"))
        try:
            init_schema(replay)
            sync_repo(replay, JsonlReplaySource(bundle / "events.jsonl"), REPO)
            self.assertEqual([tuple(row) for row in replay.execute(statement)], stored)
        finally:
            replay.close()

        self._add_pr(after, 601, 200, [fresh, pr_file("different.py")])
        after.pulls[601]["changed_files"] = 2
        sync_repo(self.conn, after, REPO)
        self.assertEqual([tuple(row) for row in self.conn.execute(statement)], [
            ("different.py", None, 0), ("new.py", "old.py", 0),
        ])

    def test_partial_enrichment_retains_known_lineage_and_marks_fresh_path_unknown(self) -> None:
        first = FakeGitHubSource()
        self._add_pr(
            first, 603, 10,
            [
                dict(pr_file("new.py"), status="renamed", previous_filename="old.py"),
                dict(pr_file("docs.py"), status="renamed", previous_filename="old-docs.py"),
            ],
        )
        sync_repo(self.conn, first, REPO)
        self.assertEqual(
            self.conn.execute(
                "SELECT previous_path FROM pr_files WHERE repo=? AND number=603 "
                "AND path='new.py'",
                (REPO,),
            ).fetchone()[0],
            "old.py",
        )

        retry = GraphQLRenameSource()
        self._add_pr(
            retry, 603, 100,
            [
                dict(pr_file("new.py"), status="renamed", previous_filename="old.py"),
                dict(pr_file("docs.py"), status="renamed", previous_filename="old-docs.py"),
            ],
        )
        self._add_pr(
            retry, 604, 200,
            [dict(pr_file("fresh.py"), status="renamed", previous_filename=None)],
        )
        retry.graph_files[603] = [
            {"path": "new.py", "changeType": "RENAMED", "additions": 1, "deletions": 1},
            {"path": "docs.py", "changeType": "RENAMED", "additions": 1, "deletions": 1},
        ]
        retry.graph_files[604] = [
            {"path": "fresh.py", "changeType": "RENAMED", "additions": 1, "deletions": 1}
        ]
        retry.incomplete_graph_files.add(603)
        retry.rest_files[603] = [
            dict(pr_file("new.py"), status="renamed", previous_filename=None)
        ]
        retry.rest_files[604] = [
            dict(pr_file("fresh.py"), status="renamed", previous_filename=None)
        ]
        retry.failing_file_fetches.add(604)
        sync_repo(self.conn, retry, REPO)

        row = self.conn.execute(
            "SELECT previous_path FROM pr_files WHERE repo=? AND number=603 "
            "AND path='new.py'",
            (REPO,),
        ).fetchone()
        self.assertEqual(row[0], "old.py")
        self.assertEqual(retry.file_fetches, [603, 604])
        fresh = self.conn.execute(
            "SELECT previous_path FROM pr_files WHERE repo=? AND number=604 "
            "AND path='fresh.py'",
            (REPO,),
        ).fetchone()
        self.assertIsNotNone(
            fresh,
            "a fresh rename must retain its observed current path when REST enrichment fails",
        )
        self.assertIsNone(fresh[0])
        self.assertEqual(
            self.conn.execute(
                "SELECT previous_path FROM pr_files WHERE repo=? AND number=603 "
                "AND path='docs.py'",
                (REPO,),
            ).fetchone()[0],
            "old-docs.py",
        )
        notes = [
            item[0]
            for item in self.conn.execute(
                "SELECT note FROM fetch_log WHERE repo=? AND resource='item' "
                "AND resource_id='603' AND note IS NOT NULL",
                (REPO,),
            )
        ]
        self.assertTrue(
            any(
                "file" in note.lower()
                and any(word in note.lower() for word in ("incomplete", "partial", "unknown", "unresolved"))
                for note in notes
            ),
            f"unresolved file evidence must be visible in fetch diagnostics: {notes}",
        )
        fresh_notes = [
            row[0]
            for row in self.conn.execute(
                "SELECT note FROM fetch_log WHERE repo=? AND resource='item' "
                "AND resource_id='604' AND note IS NOT NULL",
                (REPO,),
            )
        ]
        self.assertTrue(fresh_notes, "the failed fresh enrichment must remain visible")


if __name__ == "__main__":
    unittest.main()
