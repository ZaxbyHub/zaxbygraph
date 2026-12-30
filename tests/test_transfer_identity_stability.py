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

    def test_torn_genuine_transfers_clear_only_matching_pending_rows(self) -> None:
        self._seed_local_items(1, 2, 3)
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
        self.assertEqual([event["payload"]["number"] for event in events], [1, 2])
        self.assertEqual(
            [event["payload"]["gone_verdict"] for event in events],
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
