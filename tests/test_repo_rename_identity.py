from __future__ import annotations

from copy import deepcopy
import json

from fixtures import FakeGitHubSource, TempDBTest, issue, pull
from zaxbygraph import claims
from zaxbygraph.sync import sync_repo


OLD_REPO = "oldorg/forgegate"
NEW_REPO = "neworg/forgegate"


def renamed_item(record: dict) -> dict:
    result = deepcopy(record)
    number = result["number"]
    is_pr = isinstance(result.get("pull_request"), dict)
    result["html_url"] = (
        f"https://github.com/{NEW_REPO}/pull/{number}"
        if is_pr
        else f"https://github.com/{NEW_REPO}/issues/{number}"
    )
    result["url"] = f"https://api.github.com/repos/{NEW_REPO}/issues/{number}"
    result["repository_url"] = f"https://api.github.com/repos/{NEW_REPO}"
    result["repository"] = {
        "full_name": NEW_REPO,
        "name": "forgegate",
        "owner": {"login": "neworg"},
    }
    return result


class LinkFakeGitHubSource(FakeGitHubSource):
    def __init__(self) -> None:
        super().__init__()
        self.link_payloads: dict[int, dict] = {}

    def fetch_children(self, items: list[dict]) -> dict[int, dict]:
        provided: dict[int, dict] = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            number = item.get("number")
            if isinstance(number, bool) or not isinstance(number, int):
                continue
            if number in self.link_payloads:
                provided[number] = {"links": deepcopy(self.link_payloads[number])}
        return provided


class RepoRenameIdentityTests(TempDBTest):
    __test__ = False

    def sync_old_repo(self, **kwargs):
        return sync_repo(self.conn, self.src, OLD_REPO, **kwargs)

    def test_sync_edges(self) -> None:
        self.src.add_issue(renamed_item(issue(1, title="target issue")))
        self.src.add_pr(
            renamed_item(issue(2, title="closing pull request", kind="pr")),
            dict(
                pull(2),
                closing_issues_references=[{"number": 1, "repo": NEW_REPO}],
            ),
        )
        self.sync_old_repo()
        rows = [
            tuple(row)
            for row in self.conn.execute(
                "SELECT src_id, dst_id, source FROM edges "
                "WHERE repo = ? AND rel = 'closes' AND src_id = '2' "
                "ORDER BY dst_id, source",
                (OLD_REPO,),
            )
        ]
        if rows != [("2", "1", "closing_ref")]:
            self.fail("closes edge dropped after a rename")

    def test_pr_guard(self) -> None:
        payload = [
            {
                "number": 20,
                "title": "fix issue one",
                "url": f"https://github.com/{NEW_REPO}/pull/20",
                "closingIssuesReferences": [
                    {
                        "number": 1,
                        "url": f"https://api.github.com/repos/{NEW_REPO}/issues/1",
                        "repository": {
                            "full_name": NEW_REPO,
                            "name": "forgegate",
                            "owner": {"login": "neworg"},
                        },
                    },
                ],
            },
        ]

        def run_gh(argv: list[str]) -> tuple[int, str, str]:
            return 0, json.dumps(payload), ""

        outcome, data, _message = claims.pr_guard(
            OLD_REPO, [1], {}, run_gh=run_gh
        )
        if outcome != "taken":
            self.fail("references report neworg/forgegate")
        self.assertEqual(data["collisions"][0]["number"], 20)

    def test_sync_links(self) -> None:
        self.src = LinkFakeGitHubSource()
        self.src.add_issue(renamed_item(issue(1, title="blocked issue")))
        self.src.add_issue(renamed_item(issue(2, title="dependent issue")))
        self.src.link_payloads = {
            2: {"blocked_by": [{"number": 1, "repo": NEW_REPO}]},
        }
        self.sync_old_repo()
        dst_ids = [
            row[0]
            for row in self.conn.execute(
                "SELECT dst_id FROM edges "
                "WHERE repo = ? AND src_id = '2' AND rel = 'blocked_by' "
                "AND source = 'link' ORDER BY dst_id",
                (OLD_REPO,),
            )
        ]
        if dst_ids != ["1"]:
            self.fail(f"dependency link stored as {dst_ids!r}")


def _run_unittest_case(case_type: type[TempDBTest], method_name: str) -> None:
    case = case_type(methodName=method_name)
    case.setUp()
    try:
        getattr(case, method_name)()
    finally:
        case.tearDown()


def test_sync_edges() -> None:
    _run_unittest_case(RepoRenameIdentityTests, "test_sync_edges")


def test_pr_guard() -> None:
    _run_unittest_case(RepoRenameIdentityTests, "test_pr_guard")


def test_sync_links() -> None:
    _run_unittest_case(RepoRenameIdentityTests, "test_sync_links")
