from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from fixtures import FakeGitHubSource, REPO, TempDBTest, issue, pr_file, pull, ts
from replay import JsonlReplaySource
from zaxbygraph.db import connect, init_schema
from zaxbygraph.graphql import GraphQLSource
from zaxbygraph.sync import sync_repo


class PullMaskedSource(FakeGitHubSource):
    def fetch_children(self, batch):
        graph = GraphQLSource(*REPO.split("/"))
        raw = {"files": {
            "nodes": [{"path": "visible.py", "changeType": "MODIFIED"}],
            "pageInfo": {"hasNextPage": True},
            "totalCount": 2,
        }}
        carried = graph._children_from_node(raw, kind="pr")
        assert carried["files_incomplete"] and "pull" not in carried
        return {int(row["number"]): carried for row in batch}


def observations(conn):
    return [tuple(row) for row in conn.execute(
        "SELECT path,file_observation_retained FROM pr_files "
        "WHERE repo=? AND number=740 ORDER BY path", (REPO,),
    )]


class PullMaskedInventoryTests(TempDBTest):
    def _refresh(self, count, **kwargs):
        initial = FakeGitHubSource()
        initial.add_pr(
            issue(740, kind="pr", updated_at=ts(10)),
            dict(pull(740), changed_files=2),
            [pr_file("visible.py"), pr_file("previous.py")],
        )
        sync_repo(self.conn, initial, REPO, **kwargs)
        update = PullMaskedSource()
        update.add_pr(
            issue(740, kind="pr", updated_at=ts(20)),
            dict(pull(740), changed_files=count),
            [pr_file("visible.py")],
        )
        sync_repo(self.conn, update, REPO, **kwargs)

    def test_short_response_retains_prior_path(self):
        self._refresh(2)
        self.assertEqual(observations(self.conn), [("previous.py", 1), ("visible.py", 0)])

    def test_complete_response_retracts_prior_path(self):
        self._refresh(1)
        self.assertEqual(observations(self.conn), [("visible.py", 0)])

    def test_short_response_replays_retention(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._refresh(2, jsonl_path=root)
            with closing(connect(root / "replay.db")) as conn:
                init_schema(conn)
                sync_repo(conn, JsonlReplaySource(root / "events.jsonl"), REPO)
                self.assertEqual(observations(conn), [("previous.py", 1), ("visible.py", 0)])
