import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fixtures import REPO, FakeGitHubSource, issue, pr_file, pull, ts
from replay import JsonlReplaySource
from zaxbygraph.db import connect, init_schema
from zaxbygraph.sync import sync_repo


def _sync(conn, timestamp, count, paths, **options):
    source = FakeGitHubSource()
    source.add_pr(
        issue(740, kind="pr", updated_at=ts(timestamp)),
        dict(pull(740), changed_files=count,
             base={"ref": "main", "sha": "a" * 40},
             head={"ref": "feature", "sha": "b" * 40}),
        [pr_file(path) for path in paths],
    )
    sync_repo(conn, source, REPO, **options)


def _observations(conn):
    return [
        tuple(row) for row in conn.execute(
            "SELECT path, file_observation_retained FROM pr_files "
            "WHERE repo = ? AND number = 740 ORDER BY path",
            (REPO,),
        )
    ]


def _files(tmp_path, count):
    conn = connect(tmp_path / "history.db")
    try:
        init_schema(conn)
        _sync(conn, 10, 2, ["kept.py", "missing.py"])
        paths = [] if type(count) is int and count == 0 else ["kept.py"]
        _sync(conn, 20, count, paths)
        return _observations(conn)
    finally:
        conn.close()


class RestFileInventoryTests(unittest.TestCase):
    def test_short_inventory_retains_unseen_ordinary_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(
                _files(Path(tmp), 2),
                [("kept.py", 0), ("missing.py", 1)],
                "short REST inventory deleted an unseen file instead of marking it retained",
            )

    def test_complete_inventory_retracts_unseen_ordinary_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(_files(Path(tmp), 1), [("kept.py", 0)])

    def test_zero_changed_files_retracts_every_prior_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(_files(Path(tmp), 0), [])

    def test_missing_or_invalid_count_cannot_retract_prior_paths(self):
        for count, observed in ((None, 0), (True, 0), (False, 1)):
            with self.subTest(count=count), tempfile.TemporaryDirectory() as tmp:
                self.assertEqual(
                    _files(Path(tmp), count),
                    [("kept.py", observed), ("missing.py", 1)],
                )

    def test_file_inventory_at_rest_cap_cannot_retract_prior_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = connect(Path(tmp) / "history.db")
            try:
                init_schema(conn)
                _sync(conn, 10, 1, ["missing.py"])
                _sync(conn, 20, 3000, [f"observed_{n:04}.py" for n in range(3000)])
                rows = _observations(conn)
                self.assertEqual(len(rows), 3001)
                self.assertEqual(rows[0], ("missing.py", 1))
                self.assertEqual(rows[-1], ("observed_2999.py", 0))
            finally:
                conn.close()

    def test_ordinary_targeted_refresh_uses_one_pull_and_one_file_fetch(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = connect(Path(tmp) / "history.db")
            try:
                init_schema(conn)
                pulls = []
                files = []

                def get_pull(source, number):
                    pulls.append(number)
                    return original_pull(source, number)

                def get_files(source, number):
                    files.append(number)
                    return original_files(source, number)

                original_pull = FakeGitHubSource.get_pull
                original_files = FakeGitHubSource.list_pr_files
                with (
                    patch.object(FakeGitHubSource, "get_pull", get_pull),
                    patch.object(FakeGitHubSource, "list_pr_files", get_files),
                ):
                    _sync(conn, 10, 2, ["observed.py"], numbers=[740])
                self.assertEqual(pulls, [740])
                self.assertEqual(files, [740])
            finally:
                conn.close()

    def test_short_inventory_and_retention_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conn = connect(root / "live.db")
            try:
                init_schema(conn)
                _sync(conn, 10, 2, ["kept.py", "missing.py"], jsonl_path=root)
                _sync(conn, 20, 2, ["kept.py"], jsonl_path=root)
                expected = [("kept.py", 0), ("missing.py", 1)]
                self.assertEqual(_observations(conn), expected)
            finally:
                conn.close()
            events = root / "events.jsonl"
            observations = [
                record["payload"] for line in events.read_text(encoding="utf-8").splitlines()
                if (record := json.loads(line))["resource"] == "item_bundle"
            ]
            self.assertFalse(observations[-1]["children_complete"]["files_inventory"])
            self.assertTrue(observations[-1]["children_complete"]["files_union_only"])
            conn = connect(root / "replay.db")
            try:
                init_schema(conn)
                sync_repo(conn, JsonlReplaySource(events), REPO)
                self.assertEqual(_observations(conn), expected)
            finally:
                conn.close()
