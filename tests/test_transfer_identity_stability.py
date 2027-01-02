from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import call, patch

from fixtures import REPO, TempDBTest, issue
from zaxbygraph import store
from zaxbygraph.sync import SyncError


FOREIGN_REPO = "otherorg/other-repo"
INTERMEDIATE_REPO = "previousorg/forgegate"
RENAMED_REPO = "currentorg/forgegate"


def item_in_repo(number: int, repository: str, *, title: str, item_id: int) -> dict:
    owner, name = repository.split("/", 1)
    record = issue(number, title=title)
    record.update(
        id=item_id,
        html_url=f"https://github.com/{repository}/issues/{number}",
        url=f"https://api.github.com/repos/{repository}/issues/{number}",
        repository_url=f"https://api.github.com/repos/{repository}",
        repository={
            "full_name": repository,
            "name": name,
            "owner": {"login": owner},
        },
    )
    return record


class TestTransferIdentityStability(TempDBTest):
    def _seed_local_items(self, *numbers: int) -> None:
        for number in numbers:
            self.src.add_issue(
                item_in_repo(
                    number,
                    REPO,
                    title=f"local #{number}",
                    item_id=20_000 + number,
                )
            )
        self.sync()

    def _row(self, number: int):
        return self.conn.execute(
            "SELECT id, state, title FROM items WHERE repo = ? AND number = ?",
            (REPO, number),
        ).fetchone()

    def _assert_no_listing_floor(self) -> None:
        floor = self.conn.execute(
            "SELECT listing_floor, listing_floor_active FROM sync_state WHERE repo = ?",
            (REPO,),
        ).fetchone()
        self.assertIsNone(floor["listing_floor"])
        self.assertFalse(floor["listing_floor_active"])

    def test_torn_retry_refreshes_cached_repository_after_rename(self) -> None:
        """A later pending row must not inherit an earlier repository name."""
        self._seed_local_items(1, 2)
        store.write_pending(self.conn, REPO, [1, 2], "torn")

        foreign = item_in_repo(
            1, FOREIGN_REPO, title="transferred", item_id=90_001
        )
        renamed = item_in_repo(
            2, RENAMED_REPO, title="renamed while retrying", item_id=20_002
        )
        responses = {1: [foreign, foreign], 2: [renamed]}

        def get_issues(numbers: list[int]):
            self.assertEqual(len(numbers), 1)
            number = numbers[0]
            return {number: (responses[number].pop(0), 200)}

        with (
            patch.object(self.src, "list_issues", side_effect=lambda _since: iter(())),
            patch.object(
                self.src, "get_issues", create=True, side_effect=get_issues
            ) as get_issues_mock,
            patch.object(
                self.src,
                "canonical_repository",
                create=True,
                side_effect=[REPO, RENAMED_REPO],
            ) as lookup,
        ):
            self.sync()

        self.assertEqual(self._row(1)["state"], "transferred")
        self.assertEqual(
            (self._row(2)["state"], self._row(2)["title"]),
            ("open", "renamed while retrying"),
        )
        self.assertEqual(get_issues_mock.call_args_list, [call([1]), call([1]), call([2])])
        self.assertEqual(lookup.call_args_list, [call(), call()])
        self.assertEqual(store.pending_numbers(self.conn, REPO, "torn")["torn"], [])

    def test_numbered_refresh_rereads_item_after_repository_lookup(self) -> None:
        self._seed_local_items(1)
        original = item_in_repo(
            1, INTERMEDIATE_REPO, title="before rename", item_id=20_001
        )
        renamed = item_in_repo(
            1, RENAMED_REPO, title="after rename", item_id=20_001
        )
        responses = [{1: (original, 200)}, {1: (renamed, 200)}]

        with (
            patch.object(self.src, "list_issues", side_effect=lambda _since: iter(())),
            patch.object(
                self.src,
                "get_issues",
                create=True,
                side_effect=lambda _numbers: responses.pop(0),
            ) as get_issues,
            patch.object(
                self.src,
                "canonical_repository",
                create=True,
                return_value=RENAMED_REPO,
            ) as lookup,
        ):
            self.sync(numbers=[1])

        self.assertEqual(
            (self._row(1)["id"], self._row(1)["state"], self._row(1)["title"]),
            (20_001, "open", "after rename"),
        )
        self.assertEqual(get_issues.call_args_list, [call([1]), call([1])])
        lookup.assert_called_once_with()

    def test_torn_retry_rereads_item_after_repository_lookup(self) -> None:
        self._seed_local_items(1)
        store.write_pending(self.conn, REPO, [1], "torn")
        original = item_in_repo(
            1, INTERMEDIATE_REPO, title="before rename", item_id=20_001
        )
        renamed = item_in_repo(
            1, RENAMED_REPO, title="after rename", item_id=20_001
        )
        responses = [{1: (original, 200)}, {1: (renamed, 200)}]

        with (
            patch.object(self.src, "list_issues", side_effect=lambda _since: iter(())),
            patch.object(
                self.src,
                "get_issues",
                create=True,
                side_effect=lambda _numbers: responses.pop(0),
            ) as get_issues,
            patch.object(
                self.src,
                "canonical_repository",
                create=True,
                return_value=RENAMED_REPO,
            ) as lookup,
        ):
            self.sync()

        self.assertEqual(
            (self._row(1)["id"], self._row(1)["state"], self._row(1)["title"]),
            (20_001, "open", "after rename"),
        )
        self.assertEqual(get_issues.call_args_list, [call([1]), call([1])])
        lookup.assert_called_once_with()
        self.assertEqual(store.pending_numbers(self.conn, REPO, "torn")["torn"], [])

    def test_numbered_ambiguous_reread_keeps_item_and_pending_state(self) -> None:
        self._seed_local_items(1)
        store.write_pending(self.conn, REPO, [1], "torn")
        original = item_in_repo(
            1, INTERMEDIATE_REPO, title="local #1", item_id=20_001
        )
        responses = [{1: (original, 200)}, {1: (None, 404)}]
        sidecar = Path(self._td.name) / "numbered-ambiguous"

        with (
            patch.object(self.src, "list_issues", side_effect=lambda _since: iter(())),
            patch.object(
                self.src,
                "get_issues",
                create=True,
                side_effect=lambda _numbers: responses.pop(0),
            ) as get_issues,
            patch.object(
                self.src,
                "canonical_repository",
                create=True,
                return_value=RENAMED_REPO,
            ) as lookup,
        ):
            with self.assertRaises(SyncError):
                self.sync(numbers=[1], jsonl_path=sidecar)

        self.assertEqual(
            (self._row(1)["id"], self._row(1)["state"], self._row(1)["title"]),
            (20_001, "open", "local #1"),
        )
        self.assertEqual(store.pending_numbers(self.conn, REPO, "torn")["torn"], [1])
        self.assertEqual(get_issues.call_args_list, [call([1]), call([1])])
        lookup.assert_called_once_with()
        self.assertEqual((sidecar / "events.jsonl").read_text(encoding="utf-8"), "")
        self._assert_no_listing_floor()

    def test_torn_ambiguous_reread_keeps_pending_and_floor_state(self) -> None:
        self._seed_local_items(1)
        store.write_pending(self.conn, REPO, [1], "torn")
        original = item_in_repo(
            1, INTERMEDIATE_REPO, title="local #1", item_id=20_001
        )
        responses = [{1: (original, 200)}, {1: (None, 404)}]
        sidecar = Path(self._td.name) / "torn-ambiguous"

        with (
            patch.object(self.src, "list_issues", side_effect=lambda _since: iter(())),
            patch.object(
                self.src,
                "get_issues",
                create=True,
                side_effect=lambda _numbers: responses.pop(0),
            ) as get_issues,
            patch.object(
                self.src,
                "canonical_repository",
                create=True,
                return_value=RENAMED_REPO,
            ) as lookup,
        ):
            with self.assertRaises(SyncError):
                self.sync(jsonl_path=sidecar)

        self.assertEqual(
            (self._row(1)["id"], self._row(1)["state"], self._row(1)["title"]),
            (20_001, "open", "local #1"),
        )
        self.assertEqual(store.pending_numbers(self.conn, REPO, "torn")["torn"], [1])
        self.assertEqual(get_issues.call_args_list, [call([1]), call([1])])
        lookup.assert_called_once_with()
        self.assertEqual((sidecar / "events.jsonl").read_text(encoding="utf-8"), "")
        self._assert_no_listing_floor()

    def test_transfer_sidecar_precommit_fault_preserves_local_state_and_removes_tail(self) -> None:
        self._seed_local_items(1, 3)
        store.write_pending(self.conn, REPO, [1, 3], "torn")
        saved = [tuple(self._row(n)) for n in (1, 3)]
        sidecar = Path(self._td.name) / "transfer-fault"
        foreign = item_in_repo(1, FOREIGN_REPO, title="foreign payload", item_id=90_001)
        sentinel = "injected transfer precommit failure"
        with (
            patch.object(self.src, "list_issues", side_effect=lambda _since: iter(())),
            patch.object(self.src, "get_issues", create=True, return_value={1: (foreign, 200)}),
            patch.object(self.src, "canonical_repository", create=True, return_value=REPO),
            patch("zaxbygraph.sync._mark_gone_stmts", side_effect=RuntimeError(sentinel)),
        ):
            try:
                self.sync(jsonl_path=sidecar)
            except RuntimeError as exc:
                self.assertEqual(str(exc), sentinel)
        self.assertEqual([tuple(self._row(n)) for n in (1, 3)], saved)
        self.assertEqual(store.pending_numbers(self.conn, REPO, "torn")["torn"], [1, 3])
        events = sidecar / "events.jsonl"
        self.assertTrue(not events.exists() or events.read_bytes() == b"",
                        "a failed transfer commit must not leave a replayable gone bundle")

    def test_torn_genuine_transfers_clear_only_matching_pending_rows(self) -> None:
        self._seed_local_items(1, 2, 3)
        self.src.comment_on(1, "saved local comment for one")
        self.src.comment_on(2, "saved local comment for two")
        self.sync(numbers=[1, 2])
        saved_items = [(self._row(n)["id"], self._row(n)["title"]) for n in (1, 2)]
        saved_comments = {tuple(row) for row in self.conn.execute(
            "SELECT * FROM comments WHERE repo=?", (REPO,),
        )}
        store.write_pending(self.conn, REPO, [1, 2, 3], "torn")
        first = item_in_repo(
            1, FOREIGN_REPO, title="foreign same number", item_id=90_001
        )
        second = item_in_repo(
            9002, FOREIGN_REPO, title="foreign new number", item_id=90_002
        )
        sidecar = Path(self._td.name) / "transfers"

        def get_issues(numbers: list[int]):
            if numbers == [1]:
                return {1: (first, 200)}
            if numbers == [2]:
                return {2: (second, 200)}
            self.assertEqual(numbers, [3])
            return {}

        with (
            patch.object(self.src, "list_issues", side_effect=lambda _since: iter(())),
            patch.object(
                self.src,
                "get_issues",
                create=True,
                side_effect=get_issues,
            ) as get_issues,
            patch.object(
                self.src,
                "canonical_repository",
                create=True,
                side_effect=[REPO, REPO],
            ) as lookup,
        ):
            self.sync(jsonl_path=sidecar)

        self.assertEqual((self._row(1)["state"], self._row(2)["state"]),
                         ("transferred", "transferred"))
        self.assertEqual(self._row(3)["state"], "open")
        self.assertEqual([(self._row(n)["id"], self._row(n)["title"]) for n in (1, 2)], saved_items)
        self.assertEqual({tuple(row) for row in self.conn.execute(
            "SELECT * FROM comments WHERE repo=?", (REPO,),
        )}, saved_comments)
        self.assertEqual(
            get_issues.call_args_list,
            [call([1]), call([1]), call([2]), call([2]), call([3])],
        )
        self.assertEqual(lookup.call_args_list, [call(), call()])
        self.assertEqual(store.pending_numbers(self.conn, REPO, "torn")["torn"], [3])
        events = [
            json.loads(line)
            for line in (sidecar / "events.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        self.assertTrue(all(event["resource"] in {
            "item_bundle", "item_bundle_commit", "release_bundle", "release_bundle_commit",
        } for event in events))
        bundles = [event["payload"] for event in events if event["resource"] == "item_bundle"]
        self.assertEqual([bundle["number"] for bundle in bundles], [1, 2])
        self.assertTrue(all(bundle["gone"] is True and bundle["gone_verdict"] == "transferred"
                            for bundle in bundles))
        tokens = [bundle["token"] for bundle in bundles]
        self.assertTrue(all(isinstance(token, str) and token for token in tokens))
        self.assertEqual(len(set(tokens)), 2)
        acknowledgments = [event["payload"]["token"] for event in events
                           if event["resource"] == "item_bundle_commit"]
        self.assertEqual(acknowledgments, tokens)
        self.assertEqual(
            [bundle["gone_verdict"] for bundle in bundles],
            ["transferred", "transferred"],
        )

    def test_local_numbered_refresh_does_not_lookup_or_reread(self) -> None:
        self._seed_local_items(1)
        local = item_in_repo(1, REPO, title="ordinary refresh", item_id=20_001)

        with (
            patch.object(self.src, "list_issues", side_effect=lambda _since: iter(())),
            patch.object(
                self.src,
                "get_issues",
                create=True,
                return_value={1: (local, 200)},
            ) as get_issues,
            patch.object(
                self.src,
                "canonical_repository",
                create=True,
                side_effect=AssertionError("ordinary refresh resolved the repository"),
            ) as lookup,
        ):
            self.sync(numbers=[1])

        self.assertEqual(self._row(1)["title"], "ordinary refresh")
        get_issues.assert_called_once_with([1])
        lookup.assert_not_called()
