"""Regression guards for forced REST patches and retained rename observations."""

from fixtures import REPO, FakeGitHubSource, TempDBTest, issue, pr_file, pull, ts
from replay import JsonlReplaySource
from tests.test_graphql_rename_enrichment import GraphQLRenameSource
from tests.test_rename_chain_queries import _file, _record_pr
from zaxbygraph import query
from zaxbygraph.change_fingerprint import capture_item, compare_items
from zaxbygraph.db import connect, init_schema
from zaxbygraph.sync import SyncError, sync_repo


class RenameRefreshContractTests(TempDBTest):
    def _add_rename(self, source, updated, previous, *, patches=False) -> None:
        files = [dict(pr_file("new.py"), status="renamed", previous_filename=previous)]
        if patches:
            files[0]["patch"] = "rename patch"
            files.append(dict(pr_file("second.py"), patch="second patch"))
        source.add_pr(
            issue(610, kind="pr", updated_at=ts(updated)),
            dict(pull(610, merged=True), updated_at=ts(updated),
                 merged_at=ts(30), changed_files=len(files)),
            files,
        )

    def test_forced_rest_keeps_files_absent_from_the_graphql_view(self) -> None:
        source = GraphQLRenameSource()
        self._add_rename(source, 100, "old.py", patches=True)
        sync_repo(self.conn, source, REPO, include_patches=True)
        self.assertEqual(source.file_fetches, [610])
        self.assertEqual(
            [tuple(row) for row in self.conn.execute(
                "SELECT path, patch FROM pr_files WHERE repo=? AND number=? ORDER BY path",
                (REPO, 610),
            )],
            [("new.py", "rename patch"), ("second.py", "second patch")],
        )

    def test_forced_rest_does_not_commit_without_patches_after_failure(self) -> None:
        source = GraphQLRenameSource()
        self._add_rename(source, 100, "old.py", patches=True)
        source.failing_file_fetches.add(610)
        with self.assertRaises(SyncError):
            sync_repo(self.conn, source, REPO, include_patches=True)
        self.assertEqual(source.file_fetches, [610])
        self.assertEqual(
            self.count("SELECT count(*) FROM pr_files WHERE repo=?", (REPO,)),
            0,
        )

    def test_retained_origin_is_not_current_history_and_recovery_replaces_it(self) -> None:
        _record_pr(self.conn, REPO, 611, 5, [_file("old.py")])
        _record_pr(self.conn, REPO, 612, 8, [_file("corrected.py")])
        first = FakeGitHubSource()
        self._add_rename(first, 1100, "old.py")
        sync_repo(self.conn, first, REPO)
        self.assertEqual(self._numbers(self.conn), [610, 611])

        degraded = GraphQLRenameSource()
        self._add_rename(degraded, 1200, None)
        degraded.failing_file_fetches.add(610)
        bundle = self.db_path.with_name("observations")
        sync_repo(self.conn, degraded, REPO, jsonl_path=bundle)
        self.assertEqual(self._numbers(self.conn), [610])
        file = query.item(self.conn, 610, repo=REPO)["files"][0]
        self.assertEqual(file["previous_path"], "old.py")
        self.assertTrue(file["previous_path_retained"])
        self.assertTrue(query.file_history(self.conn, "new.py", repo=REPO)["rename_lineage"]["retained"])

        replay = connect(self.db_path.with_name("replay.db"))
        try:
            init_schema(replay)
            _record_pr(replay, REPO, 611, 5, [_file("old.py")])
            sync_repo(replay, JsonlReplaySource(bundle / "events.jsonl"), REPO)
            self.assertEqual(self._numbers(replay), [610])
            self.assertTrue(query.item(replay, 610, repo=REPO)["files"][0]["previous_path_retained"])
        finally:
            replay.close()

        recovered = GraphQLRenameSource()
        self._add_rename(recovered, 1300, "corrected.py")
        sync_repo(self.conn, recovered, REPO)
        self.assertEqual(self._numbers(self.conn), [610, 612])
        file = query.item(self.conn, 610, repo=REPO)["files"][0]
        self.assertEqual(file["previous_path"], "corrected.py")
        self.assertFalse(file.get("previous_path_retained", False))

    def test_fingerprint_tracks_retention_per_file_with_same_path(self) -> None:
        source = FakeGitHubSource()
        self._add_rename(source, 100, "old.py", patches=True)
        source.files[610][1].update(status="renamed", previous_filename="original.py")
        sync_repo(self.conn, source, REPO)
        before = capture_item(self.conn, REPO, 610)
        self.conn.execute(
            "UPDATE pr_files SET previous_path_retained=1 WHERE repo=? AND number=? AND path=?",
            (REPO, 610, "new.py"),
        )
        after = capture_item(self.conn, REPO, 610)
        self.assertEqual(compare_items(before, after).changed_facets, {"files"})
        files = query.item(self.conn, 610, repo=REPO)["files"]
        self.assertEqual(
            [(file["previous_path"], file.get("previous_path_retained", False)) for file in files],
            [("old.py", True), ("original.py", False)],
        )

    def test_recorded_fresh_origin_replays_as_verified_history(self) -> None:
        source = FakeGitHubSource()
        self._add_rename(source, 1100, "old.py")
        bundle = self.db_path.with_name("fresh-observations")
        _record_pr(self.conn, REPO, 611, 5, [_file("old.py")])
        sync_repo(self.conn, source, REPO, jsonl_path=bundle)
        expected = query.file_history(self.conn, "new.py", repo=REPO)
        self.assertEqual([row["number"] for row in expected["entries"]], [610, 611])
        replay = connect(self.db_path.with_name("fresh-replay.db"))
        try:
            init_schema(replay)
            _record_pr(replay, REPO, 611, 5, [_file("old.py")])
            sync_repo(replay, JsonlReplaySource(bundle / "events.jsonl"), REPO)
            replayed = query.file_history(replay, "new.py", repo=REPO)
            self.assertEqual([row["number"] for row in replayed["entries"]], [610, 611])
            self.assertEqual(replayed["rename_lineage"], expected["rename_lineage"])
        finally:
            replay.close()

    def test_duplicate_paths_keep_the_only_origin_from_this_fetch(self) -> None:
        source = FakeGitHubSource()
        self._add_rename(source, 100, "old.py")
        source.files[610].append(dict(pr_file("new.py"), status="renamed"))
        sync_repo(self.conn, source, REPO)
        file = query.item(self.conn, 610, repo=REPO)["files"][0]
        self.assertEqual(file["previous_path"], "old.py")
        self.assertFalse(file.get("previous_path_retained", False))

    def test_conflicting_same_fetch_origins_are_not_chosen_by_order(self) -> None:
        source = FakeGitHubSource()
        self._add_rename(source, 100, "old.py")
        sync_repo(self.conn, source, REPO)
        self._add_rename(source, 200, "second.py")
        source.files[610].append(dict(
            pr_file("new.py"), status="renamed", previous_filename="third.py"
        ))
        sync_repo(self.conn, source, REPO)
        file = query.item(self.conn, 610, repo=REPO)["files"][0]
        self.assertEqual(file["previous_path"], "old.py")
        self.assertTrue(file["previous_path_retained"])
        self.assertTrue(query.file_history(
            self.conn, "new.py", repo=REPO
        )["rename_lineage"]["unresolved"])

    @staticmethod
    def _numbers(conn) -> list[int]:
        history = query.file_history(conn, "new.py", repo=REPO)
        return [row["number"] for row in history["entries"]]
