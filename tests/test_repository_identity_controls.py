"""Identity at the issuing repository, independent of the target's number."""
from __future__ import annotations

import json
from unittest.mock import patch

from fixtures import REPO, TempDBTest, issue, pull, ts
from replay import JsonlReplaySource
from test_repo_rename_identity import (
    LinkFakeGitHubSource, NEW_REPO, OLD_REPO, renamed_item,
)
from test_transferred_issue_refresh import (
    RENAMED_REPO, TRANSFERRED_REPO, fake_claim_runner, item_in_repo,
)
from zaxbygraph import claims, store
from zaxbygraph.github import GhApiSource, GitHubError
from zaxbygraph.sync import SyncError, _retry_torn_pending, sync_repo


def moved(number=1, item_id=90002):
    return item_in_repo(number, TRANSFERRED_REPO, item_id=item_id, title="foreign")


class RepositoryIdentityControls(TempDBTest):
    def test_rename_does_not_localize_foreign_links_or_closures(self):
        src = LinkFakeGitHubSource()
        src.add_issue(renamed_item(issue(1)))
        src.add_pr(
            renamed_item(issue(2, kind="pr")),
            dict(pull(2), closing_issues_references=[
                {"number": 1, "repo": TRANSFERRED_REPO},
                {"number": 3, "repo": NEW_REPO.upper()},
            ]),
        )
        src.link_payloads[2] = {
            "blocked_by": [
                {"number": 1, "repo": TRANSFERRED_REPO},
                {"number": 3, "repo": NEW_REPO.upper()},
                {"number": 2, "repo": NEW_REPO},
            ]
        }
        sync_repo(self.conn, src, OLD_REPO)
        edges = self.conn.execute(
            "SELECT source, dst_id FROM edges WHERE repo=? AND src_id='2' "
            "AND source IN ('closing_ref','link')", (OLD_REPO,),
        )
        self.assertEqual({tuple(r) for r in edges}, {
            ("closing_ref", "3"), ("link", "3"),
            ("link", f"{TRANSFERRED_REPO}#1"),
        })

    def test_renamed_pr_does_not_close_a_foreign_issue(self):
        pr = {
            "number": 5, "url": f"https://github.com/{NEW_REPO}/pull/5",
            "closingIssuesReferences": [
                {"number": 1, "url": f"https://github.com/{TRANSFERRED_REPO}/issues/1"},
                {"number": 2, "url": f"https://github.com/{NEW_REPO}/issues/2"},
            ],
        }
        runner = lambda argv: (0, json.dumps([pr]), "")
        outcome, data, _ = claims.pr_guard(OLD_REPO, [1], {}, run_gh=runner)
        self.assertEqual(outcome, "claimed")
        outcome, data, _ = claims.pr_guard(OLD_REPO, [2], {}, run_gh=runner)
        self.assertEqual(outcome, "taken")
        self.assertEqual(data["collisions"][0]["closes"], [2])

    def test_claim_uses_repository_record_when_closing_pr_omits_url(self):
        row = item_in_repo(1, NEW_REPO, title="local", item_id=issue(1)["id"])
        run, posts = fake_claim_runner(repo_full_name=NEW_REPO, issue_record=row)
        reads = []

        def with_closer(argv):
            if argv[:3] == ["gh", "pr", "list"]:
                return 0, json.dumps([{
                    "number": 64, "closingIssuesReferences": [
                        {"number": 1, "url": f"https://github.com/{NEW_REPO}/issues/1"},
                    ],
                }]), ""
            if argv[2] == f"repos/{REPO}":
                reads.append(argv[2])
            return run(argv)

        outcome, _, _ = claims.take_claims(
            REPO, [1], claims.load_claims_config(), run_gh=with_closer, settle_seconds=0,
        )
        self.assertEqual(reads, [f"repos/{REPO}"])
        self.assertEqual(posts, [], "a renamed repository already has a closing PR")
        self.assertEqual(outcome, "taken")

    def test_wrong_number_is_malformed_not_a_transfer(self):
        self.src.add_issue(issue(1))
        self.sync()
        with patch.object(self.src, "get_issues", create=True,
                          return_value={1: (issue(77), 200)}):
            result = self.sync(numbers=[1])
        self.assertEqual(result["target_refresh"]["unavailable"], [])
        self.assertEqual(result["target_refresh"]["unresolved"], [1])
        self.assertEqual(self.conn.execute(
            "SELECT state FROM items WHERE number=1"
        ).fetchone()[0], "open")
        self.assertEqual(self.count(
            "SELECT count(*) FROM fetch_log WHERE note LIKE 'skipped malformed listing row:%'"
        ), 1)

    def test_claim_names_the_bad_identity_without_posting(self):
        for row, reason in ((moved(), "transferred"), (issue(9), "number")):
            with self.subTest(reason=reason):
                run, posts = fake_claim_runner(repo_full_name=REPO, issue_record=row)
                outcome, data, _ = claims.take_claims(
                    REPO, [1], claims.load_claims_config(), run_gh=run, settle_seconds=0
                )
                self.assertEqual(posts, [])
                self.assertEqual(outcome, "taken")
                invalid = data["details"]["invalid_issues"]
                self.assertEqual([r["number"] for r in invalid], [1])
                self.assertIn(reason, invalid[0]["problem"])

    def test_invalid_reported_owner_cannot_authorize_a_claim(self):
        for fields in (
            {"html_url": "https://github.com/other/repo/issues/not-a-number"},
            {"html_url": f"https://github.com/{REPO}/issues/0"},
            {"url": f"https://api.github.com/repos/{REPO}/issues/000"},
            {"repository_url": "https://api.github.com/repos/missing"},
            {"html_url": f"https://github.com/{REPO}/issues/1", "url": 42},
            {"repository": {"full_name": 42}},
        ):
            with self.subTest(fields=fields):
                row = {"number": 1, "state": "open", **fields}
                run, posts = fake_claim_runner(repo_full_name=REPO, issue_record=row)
                outcome, data, _ = claims.take_claims(
                    REPO, [1], claims.load_claims_config(), run_gh=run, settle_seconds=0,
                )
                self.assertEqual(posts, [], "malformed identity permitted a claim post")
                self.assertEqual(outcome, "taken")
                invalid = data["details"]["invalid_issues"]
                self.assertEqual([r["number"] for r in invalid], [1])
                self.assertIn("invalid issue repository", invalid[0]["problem"])

    def test_invalid_reported_owner_preserves_exact_refresh_evidence(self):
        self.src.add_issue(issue(1, title="retained"))
        self.sync()
        for path in ("other/repo/issues/not-a-number", f"{REPO}/issues/0"):
            row = issue(1, title="must not replace local evidence")
            row.pop("url")
            row["html_url"] = "https://github.com/" + path
            with self.subTest(path=path), patch.object(
                self.src, "get_issues", create=True, return_value={1: (row, 200)},
            ):
                with self.assertRaisesRegex(SyncError, "ambiguous repository for #1"):
                    self.sync(numbers=[1])
                saved = self.conn.execute(
                    "SELECT title, state FROM items WHERE repo=? AND number=1", (REPO,),
                ).fetchone()
                self.assertEqual(tuple(saved), ("retained", "open"))

    def test_absent_reported_owner_still_allows_number_only_sources(self):
        row = {"number": 1, "state": "open"}
        run, posts = fake_claim_runner(repo_full_name=REPO, issue_record=row)
        outcome, _, _ = claims.take_claims(
            REPO, [1], claims.load_claims_config(), run_gh=run, settle_seconds=0,
        )
        self.assertEqual(outcome, "claimed")
        self.assertEqual(len(posts), 1)

    def test_transfer_preserves_local_evidence_and_sidecar(self):
        self.src.add_issue(issue(1, title="original", labels=[{"name": "keep"}]))
        self.src.comment_on(1, "mentions #42")
        dest = self.db_path.parent / "transfer"
        self.sync(jsonl_path=dest)

        def evidence():
            return [
                self.conn.execute("SELECT raw_json FROM items WHERE number=1").fetchone()[0],
                list(self.conn.execute("SELECT * FROM comments WHERE number=1")),
                list(self.conn.execute("SELECT * FROM labels WHERE number=1")),
                list(self.conn.execute("SELECT * FROM edges WHERE repo=?", (REPO,))),
            ]

        before = evidence()
        self.assertTrue(all(before))
        with patch.object(self.src, "get_issues", create=True,
                          return_value={1: (moved(), 200)}):
            result = self.sync(numbers=[1], jsonl_path=dest)
        self.assertEqual(result["target_refresh"]["unavailable"], [1])
        self.assertEqual(evidence(), before)
        events = dest / "events.jsonl"
        with events.open(encoding="utf-8") as stream:
            rows = [json.loads(line) for line in stream]
        last = [r["payload"] for r in rows if r["resource"] == "item_bundle"][-1]
        self.assertEqual(last["gone_verdict"], "transferred")
        self.assertEqual(last["item"]["title"], "original")
        self.assertNotIn(TRANSFERRED_REPO, json.dumps(last))
        self.src = JsonlReplaySource(events)
        self.sync(force=True)
        row = self.conn.execute("SELECT state, title FROM items WHERE number=1").fetchone()
        self.assertEqual(tuple(row), ("transferred", "original"))

    def test_unstored_transfer_is_only_logged(self):
        with patch.object(self.src, "get_issues", create=True,
                          return_value={1: (moved(17), 200)}):
            result = self.sync(numbers=[1])
        self.assertEqual(result["target_refresh"]["unavailable"], [1])
        self.assertEqual(self.count("SELECT count(*) FROM items"), 0)
        self.assertGreater(self.count(
            "SELECT count(*) FROM fetch_log WHERE resource_id='1' AND note LIKE '%transferred%'"
        ), 0)
        self.assertEqual(self.count(
            "SELECT count(*) FROM sync_state WHERE listing_floor_active"
        ), 0)

    def test_transfer_even_with_same_id_when_repository_answer_is_authoritative(self):
        for number in (1, 2):
            self.src.add_issue(issue(number))
        self.sync()
        real = GhApiSource(*REPO.split("/"))
        self.src.canonical_repository = lambda: real.canonical_repository()
        rows = {n: (moved(n, issue(n)["id"]), 200) for n in (1, 2)}
        with patch.object(real, "_api", return_value={"full_name": REPO}) as api, \
                patch.object(self.src, "get_issues", create=True, return_value=rows):
            result = self.sync(numbers=[1, 2])
        api.assert_called_once_with(f"repos/{REPO}")
        self.assertEqual(result["target_refresh"]["unavailable"], [1, 2])
        self.assertEqual(self.count(
            "SELECT count(*) FROM items WHERE state='transferred' AND title='title'"
        ), 2)

    def test_new_row_after_confirmed_repository_rename(self):
        self.src.canonical_repository = lambda: RENAMED_REPO
        row = item_in_repo(1, RENAMED_REPO, item_id=30000, title="renamed")
        with patch.object(self.src, "get_issues", create=True, return_value={1: (row, 200)}):
            result = self.sync(numbers=[1])
        self.assertEqual(result["target_refresh"]["unavailable"], [])
        item = self.conn.execute("SELECT repo, state, title FROM items WHERE number=1")
        self.assertEqual(tuple(item.fetchone()), (REPO, "open", "renamed"))

    def test_failed_repository_lookup_cannot_prove_transfer(self):
        self.src.add_issue(issue(1))
        self.sync()
        real = GhApiSource(*REPO.split("/"))
        self.src.canonical_repository = lambda: real.canonical_repository()
        with patch.object(real, "_api", side_effect=GitHubError("repo read failed")), \
                patch.object(self.src, "get_issues", create=True, return_value={1: (moved(), 200)}):
            with self.assertRaises(SyncError):
                self.sync(numbers=[1])
        item = self.conn.execute("SELECT state, title, id FROM items WHERE number=1")
        self.assertEqual(tuple(item.fetchone()), ("open", "title", issue(1)["id"]))
        self.assertEqual(self.count(
            "SELECT count(*) FROM sync_state WHERE listing_floor_active"
        ), 0)

    def test_torn_transfer_discharges_only_that_torn_retry(self):
        self.src.add_issue(issue(1))
        self.sync()
        store.write_pending(self.conn, REPO, [1, 2], "torn")
        store.write_pending(self.conn, REPO, [1], "deletion")
        with patch.object(self.src, "get_issues", create=True,
                          return_value={1: (moved(17), 200)}):
            result = _retry_torn_pending(self.conn, self.src, REPO, [1], False, set(), None, None)
        self.assertEqual(result, (0, False))
        self.assertEqual(store.pending_numbers(self.conn, REPO), {"torn": [2], "deletion": [1]})
        item = self.conn.execute("SELECT state, title FROM items WHERE number=1")
        self.assertEqual(tuple(item.fetchone()), ("transferred", "title"))

    def test_mid_refresh_never_pairs_a_foreign_shell_with_a_local_pull(self):
        self.src.add_pr(
            issue(1, kind="pr", updated_at=ts(30)),
            dict(pull(1), updated_at=ts(35), merged_at=ts(35)),
        )
        foreign = dict(moved(), updated_at=ts(40))
        with patch.object(self.src, "get_issues", create=True, return_value={1: (foreign, 200)}):
            self.sync()
        self.assertEqual(self.count("SELECT count(*) FROM items WHERE number=1"), 0)
        self.assertEqual(store.pending_numbers(self.conn, REPO, "torn"), {"torn": [1]})

    def test_no_ambiguous_record_or_extra_ordinary_lookup(self):
        self.src.canonical_repository = lambda: self.fail("unexpected repository lookup")
        with patch.object(self.src, "get_issues", create=True, return_value={1: (issue(1), 200)}):
            self.sync(numbers=[1])
        conflict = dict(moved(), html_url=issue(1)["html_url"])
        with patch.object(self.src, "get_issues", create=True, return_value={1: (conflict, 200)}):
            with self.assertRaises(SyncError):
                self.sync(numbers=[1])
        item = self.conn.execute("SELECT state, title FROM items WHERE number=1")
        self.assertEqual(tuple(item.fetchone()), ("open", "title"))
        run, posts = fake_claim_runner(repo_full_name=REPO, issue_record=conflict)
        status, _, _ = claims.take_claims(
            REPO, [1], claims.load_claims_config(), run_gh=run, settle_seconds=0,
        )
        self.assertEqual((status, posts), ("taken", []))

    def test_release_cannot_follow_a_later_transfer(self):
        row = issue(1)
        run, posts = fake_claim_runner(repo_full_name=REPO, issue_record=row)
        cfg = claims.load_claims_config()
        outcome, data, _ = claims.take_claims(REPO, [1], cfg, run_gh=run, settle_seconds=0)
        self.assertEqual(outcome, "claimed")
        row.update(moved())
        outcome, _, _ = claims.release_claims(REPO, [1], cfg, data["token"], run_gh=run)
        self.assertNotEqual(outcome, "released")
        self.assertEqual(len(posts), 1)

    def test_no_compensation_or_retry_to_a_transferred_issue(self):
        for moved_after in (1, 2):
            with self.subTest(moved_after=moved_after):
                row = issue(1)
                run, posts = fake_claim_runner(repo_full_name=REPO, issue_record=row)
                repo_reads = []

                def redirected(argv):
                    if argv[2] == f"repos/{REPO}":
                        repo_reads.append(argv[2])
                    if argv[2].startswith(f"repos/{REPO}/issues/1/comments") and "-f" not in argv:
                        return 0, "[]", ""  # invisible claim forces rollback, then retry
                    reply = run(argv)
                    if len(posts) >= moved_after:
                        row.update(moved())
                    return reply

                with patch.object(claims, "sleep"):
                    outcome, data, _ = claims.take_claims(
                        REPO, [1], claims.load_claims_config(), run_gh=redirected, settle_seconds=0,
                    )
                self.assertNotEqual(outcome, "claimed")
                self.assertEqual(len(posts), moved_after)
                self.assertEqual(repo_reads, [f"repos/{REPO}"])
                if moved_after == 1:
                    self.assertEqual(data["details"]["unreleased_comments"],
                                     [posts[0]["html_url"]])
