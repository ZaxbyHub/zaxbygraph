from __future__ import annotations

from datetime import datetime, timezone
import json
from unittest.mock import patch

from fixtures import REPO, TempDBTest, issue
from zaxbygraph import claims


TRANSFERRED_REPO = "otherorg/other-repo"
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


def repo_record(full_name: str) -> dict:
    owner, name = full_name.split("/", 1)
    return {
        "full_name": full_name,
        "name": name,
        "owner": {"login": owner},
    }


def fake_claim_runner(*, repo_full_name: str, issue_record: dict):
    posts: list[dict] = []

    def run_gh(argv: list[str]) -> tuple[int, str, str]:
        if argv[:2] == ["gh", "api"]:
            endpoint = argv[2]
            if endpoint == f"repos/{REPO}":
                return 0, json.dumps(repo_record(repo_full_name)), ""
            if endpoint == "user":
                return 0, json.dumps({"login": repo_full_name.split("/")[0]}), ""
            if endpoint == f"repos/{REPO}/issues/1":
                return 0, json.dumps(issue_record), ""
            comments = f"repos/{REPO}/issues/1/comments"
            if endpoint == comments and "-f" in argv:
                field = argv[argv.index("-f") + 1]
                if not field.startswith("body="):
                    raise AssertionError(f"unexpected comment field: {field!r}")
                comment_id = 9001 + len(posts)
                created = {
                    "id": comment_id,
                    "body": field.removeprefix("body="),
                    "user": {"login": repo_full_name.split("/")[0]},
                    "author_association": "OWNER",
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "html_url": (
                        f"https://github.com/{REPO}/issues/1#issuecomment-{comment_id}"
                    ),
                }
                posts.append(created)
                return 0, json.dumps(created), ""
            if endpoint == comments or endpoint.startswith(comments + "?"):
                # Claim settlement re-reads the issue to arbitrate by token.
                return 0, json.dumps(posts), ""
        if argv[:3] == ["gh", "pr", "list"]:
            return 0, "[]", ""
        raise AssertionError(f"unexpected fake gh argv: {argv!r}")

    return run_gh, posts


class TransferredIssueRefreshTests(TempDBTest):
    __test__ = False

    def test_different_number(self) -> None:
        self.src.add_issue(issue(1, title="local issue"))
        self.sync()
        foreign = item_in_repo(
            60191,
            TRANSFERRED_REPO,
            title="transferred foreign issue",
            item_id=90001,
        )
        with patch.object(
            self.src, "get_issues", create=True,
            return_value={1: (foreign, 200)},
        ):
            self.sync(numbers=[1])

        floor = self.conn.execute(
            "SELECT listing_floor, listing_floor_active "
            "FROM sync_state WHERE repo = ?",
            (REPO,),
        ).fetchone()
        if floor["listing_floor_active"]:
            self.fail("floor set: malformed_listing_row")
        self.assertIsNone(floor["listing_floor"])
        row = self.conn.execute(
            "SELECT state FROM items WHERE repo = ? AND number = 1",
            (REPO,),
        ).fetchone()
        self.assertEqual(row["state"], "transferred")

    def test_same_number(self) -> None:
        local = issue(1, title="local issue")
        self.src.add_issue(local)
        self.sync()
        foreign = item_in_repo(
            1,
            TRANSFERRED_REPO,
            title="foreign issue with the same number",
            item_id=90002,
        )
        with patch.object(
            self.src, "get_issues", create=True,
            return_value={1: (foreign, 200)},
        ):
            self.sync(numbers=[1])

        row = self.conn.execute(
            "SELECT id, title, state FROM items WHERE repo = ? AND number = 1",
            (REPO,),
        ).fetchone()
        if (row["id"], row["title"]) != (local["id"], "local issue"):
            self.fail("the foreign payload replaced the local row")
        self.assertEqual(row["state"], "transferred")

    def test_claim_refused(self) -> None:
        foreign = item_in_repo(
            1, TRANSFERRED_REPO, title="transferred issue", item_id=90003
        )
        run_gh, posts = fake_claim_runner(
            repo_full_name=REPO,
            issue_record=foreign,
        )
        outcome, data, message = claims.take_claims(
            REPO,
            [1],
            claims.load_claims_config(),
            run_gh=run_gh,
            settle_seconds=0,
        )
        if posts:
            self.fail("a comment was posted for a foreign issue")
        self.assertEqual(outcome, "taken", "a transferred issue must be refused")
        invalid = data["details"]["invalid_issues"]
        self.assertEqual([row["number"] for row in invalid], [1])
        self.assertIn("transferred", invalid[0]["problem"])
        self.assertIn("transferred", message)

    def test_renamed_repository_control(self) -> None:
        self.src.add_issue(issue(1, title="local issue"))
        self.sync()
        local_id = self.conn.execute(
            "SELECT id FROM items WHERE repo = ? AND number = 1",
            (REPO,),
        ).fetchone()["id"]
        renamed = item_in_repo(
            1, RENAMED_REPO, title="renamed repository issue", item_id=local_id
        )
        with patch.object(
            self.src, "get_issues", create=True,
            return_value={1: (renamed, 200)},
        ):
            self.sync(numbers=[1])

        row = self.conn.execute(
            "SELECT id, state, title FROM items WHERE repo = ? AND number = 1",
            (REPO,),
        ).fetchone()
        self.assertEqual(
            (row["id"], row["state"], row["title"]),
            (local_id, "open", "renamed repository issue"),
            "renamed repository control marked transferred",
        )

    def test_claim_renamed_repository_control(self) -> None:
        renamed = item_in_repo(
            1, RENAMED_REPO, title="renamed repository issue", item_id=10001
        )
        run_gh, posts = fake_claim_runner(
            repo_full_name=RENAMED_REPO,
            issue_record=renamed,
        )
        outcome, _data, _message = claims.take_claims(
            REPO,
            [1],
            claims.load_claims_config(),
            run_gh=run_gh,
            settle_seconds=0,
        )
        self.assertEqual(outcome, "claimed", "renamed repository control was refused")
        self.assertEqual(len(posts), 1, "renamed repository control did not post a claim")


def _run_unittest_case(case_type: type[TempDBTest], method_name: str) -> None:
    case = case_type(methodName=method_name)
    case.setUp()
    try:
        getattr(case, method_name)()
    finally:
        case.tearDown()


def test_different_number() -> None:
    _run_unittest_case(TransferredIssueRefreshTests, "test_different_number")


def test_same_number() -> None:
    _run_unittest_case(TransferredIssueRefreshTests, "test_same_number")


def test_claim_refused() -> None:
    _run_unittest_case(TransferredIssueRefreshTests, "test_claim_refused")


def test_renamed_repository_control() -> None:
    _run_unittest_case(TransferredIssueRefreshTests, "test_renamed_repository_control")


def test_claim_renamed_repository_control() -> None:
    _run_unittest_case(
        TransferredIssueRefreshTests,
        "test_claim_renamed_repository_control",
    )
