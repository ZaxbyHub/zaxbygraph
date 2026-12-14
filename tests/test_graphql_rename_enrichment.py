"""Acceptance checks for GraphQL rename enrichment through the sync path."""

from __future__ import annotations

from copy import deepcopy
import unittest

from fixtures import REPO, FakeGitHubSource, TempDBTest, issue, pr_file, pull, ts
from zaxbygraph.github import GitHubError
from zaxbygraph.graphql import GraphQLSource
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
        self.rest_files: dict[int, list[dict]] = {}
        self.failing_file_fetches: set[int] = set()
        self.file_fetches: list[int] = []

    def fetch_children(self, items: list[dict]) -> dict[int, dict]:
        mapper = GraphQLSource("acme", "forgegate")
        result = {}
        for item in items:
            number = int(item["number"])
            nodes = self.graph_files.get(
                number,
                [{"path": "new.py", "changeType": "RENAMED", "additions": 1, "deletions": 1}],
            )
            result[number] = mapper._children_from_node(
                {
                    "number": number,
                    "files": _connection(
                        nodes, incomplete=number in self.incomplete_graph_files
                    ),
                },
                kind="pr",
            )
        return result

    def list_pr_files(self, number: int) -> list[dict]:
        self.file_fetches.append(number)
        if number in self.failing_file_fetches:
            raise GitHubError("fixture file detail unavailable", status=503)
        return deepcopy(self.rest_files.get(number, self.files.get(number, [])))


class GraphQLRenameEnrichmentTests(TempDBTest):
    def _add_pr(
        self,
        source: GraphQLRenameSource | FakeGitHubSource,
        number: int,
        updated: int,
        files: list[dict],
    ) -> None:
        source.add_pr(
            issue(number, kind="pr", updated_at=ts(updated)),
            dict(pull(number, merged=True), updated_at=ts(updated)),
            files,
        )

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
        try:
            sync_repo(self.conn, retry, REPO)
        except SyncError:
            pass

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
