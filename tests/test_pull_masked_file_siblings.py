from fixtures import FakeGitHubSource, REPO, TempDBTest, issue, pr_file, pull, ts
from test_pull_masked_file_inventory import PullMaskedSource, observations
from zaxbygraph.sync import _resolve_children, sync_repo


class PullMaskedSiblingTests(TempDBTest):
    def test_patch_fetch_retains_prior_path(self):
        initial = FakeGitHubSource()
        initial.add_pr(
            issue(740, kind="pr", updated_at=ts(10)),
            dict(pull(740), changed_files=2),
            [pr_file("visible.py"), pr_file("previous.py")],
        )
        sync_repo(self.conn, initial, REPO, include_patches=True)
        update = PullMaskedSource()
        update.add_pr(
            issue(740, kind="pr", updated_at=ts(20)),
            dict(pull(740), changed_files=2),
            [pr_file("visible.py")],
        )
        sync_repo(self.conn, update, REPO, include_patches=True)
        self.assertEqual(observations(self.conn), [("previous.py", 1), ("visible.py", 0)])

    def test_inline_pull_short_fetch_is_union_only(self):
        source = FakeGitHubSource()
        source.add_pr(
            issue(740, kind="pr"), dict(pull(740), changed_files=2),
            [pr_file("visible.py")],
        )
        listed = {
            **issue(740, kind="pr"),
            "pull": dict(pull(740), changed_files=2),
            "files": [pr_file("visible.py")],
            "files_incomplete": True,
        }
        result = _resolve_children(source, listed, "pr", False)
        self.assertTrue(result[7]["files_union_only"])

    def test_inline_pull_patch_fetch_is_union_only(self):
        source = FakeGitHubSource()
        source.add_pr(
            issue(740, kind="pr"), dict(pull(740), changed_files=2),
            [pr_file("visible.py")],
        )
        listed = {**issue(740, kind="pr"), "pull": dict(pull(740), changed_files=2),
                  "files": [pr_file("visible.py")]}
        result = _resolve_children(source, listed, "pr", True)
        self.assertTrue(result[7]["files_union_only"])
