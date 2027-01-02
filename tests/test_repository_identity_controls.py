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
    def test_uncertain_owner_keeps_protected_graph_evidence(self):
        def ingest(raw, ref):
            with self.conn:
                return store.ingest_item(
                    self.conn, OLD_REPO, raw,
                    pull_raw=dict(pull(2), closing_issues_references=[ref]),
                    issue_comments=[], review_comments=[], reviews=[], files=[],
                    links={"blocked_by": [ref]}, include_patches=False,
                )

        def evidence(source):
            return {row[0] for row in self.conn.execute(
                "SELECT dst_id FROM edges WHERE repo=? AND src_id='2' AND source=?",
                (OLD_REPO, source),
            )}

        good = renamed_item(issue(2, kind="pr"))
        original = {"number": 3, "repo": NEW_REPO}
        other = {"number": 1, "repo": OLD_REPO}
        self.assertFalse(ingest(good, original))
        self.assertEqual(evidence("closing_ref"), {"3"})
        self.assertEqual(evidence("link"), {"3"})
        for bad in (f"https://github.com/{OLD_REPO}/pull/2", "not an item URL"):
            partial = ingest(dict(good, html_url=bad), other)
            with self.subTest(url=bad, source="closing_ref"):
                self.assertEqual(evidence("closing_ref"), {"3"})
            with self.subTest(url=bad, source="link"):
                self.assertEqual(evidence("link"), {"3"})
            with self.subTest(url=bad, source="coverage"):
                self.assertTrue(partial, "unresolved owner reported a complete link read")
        # A later faithful report still replaces this connection normally.
        self.assertFalse(ingest(good, other))
        self.assertEqual(evidence("link"), {f"{OLD_REPO}#1"})
        self.assertEqual(evidence("closing_ref"), {"3"})

    def test_uncertain_pr_owner_cannot_certify_a_guard(self):
        for bad in (f"https://github.com/{OLD_REPO}/pull/5", "not an item URL"):
            entry = {
                "number": 5, "url": f"https://github.com/{NEW_REPO}/pull/5",
                "html_url": bad,
                "closingIssuesReferences": [
                    {"number": 1, "url": f"https://github.com/{OLD_REPO}/issues/1"},
                ],
            }

            def runner(argv):
                self.assertEqual(argv[1:3], ["pr", "list"])
                return 0, json.dumps([entry]), ""

            for target in (1, 9):
                with self.subTest(url=bad, target=target):
                    outcome, data, note = claims.pr_guard(OLD_REPO, [target], {}, run_gh=runner)
                    self.assertEqual(outcome, "github_unreachable")
                    self.assertNotIn("collisions", data)
                    self.assertIn("repository", note)

    def test_absent_owner_preserves_legacy_graph_and_guard(self):
        pr = issue(2, kind="pr")
        for key in ("html_url", "url", "repository_url", "repository"):
            pr.pop(key, None)
        ref = {"number": 1, "repo": OLD_REPO}
        with self.conn:
            partial = store.ingest_item(
                self.conn, OLD_REPO, pr,
                pull_raw=dict(pull(2), closing_issues_references=[ref]),
                issue_comments=[], review_comments=[], reviews=[], files=[],
                links={"blocked_by": [ref]}, include_patches=False,
            )
        self.assertFalse(partial)
        rows = self.conn.execute(
            "SELECT source, dst_id FROM edges WHERE repo=? AND src_id='2' "
            "AND source IN ('closing_ref','link')", (OLD_REPO,),
        )
        self.assertEqual({tuple(row) for row in rows}, {("closing_ref", "1"), ("link", "1")})

        def runner(argv):
            # With no URL on either side the legacy name-only form still works.
            node = {"number": 1, "repository": {"full_name": OLD_REPO}}
            return 0, json.dumps([{"number": 2, "closingIssuesReferences": [node]}]), ""

        self.assertEqual(claims.pr_guard(OLD_REPO, [1], {}, run_gh=runner)[0], "taken")

    def test_reused_store_name_stays_foreign_after_rename(self):
        # The local storage key outlives a rename. A repository now occupying
        # the old name can point at a same-numbered, unrelated issue.
        source = LinkFakeGitHubSource()
        source.add_issue(renamed_item(issue(1)))
        source.add_pr(
            renamed_item(issue(2, kind="pr")),
            dict(pull(2), closing_issues_references=[
                {"number": 1, "repo": OLD_REPO},
                {"number": 3, "repo": NEW_REPO.upper()},
            ]),
        )
        source.link_payloads[2] = {"blocked_by": [
            {"number": 1, "repo": OLD_REPO},
            {"number": 2, "repo": OLD_REPO},
            {"number": 3, "repo": NEW_REPO},
        ]}
        sync_repo(self.conn, source, OLD_REPO)
        rows = self.conn.execute(
            "SELECT source, dst_id FROM edges WHERE repo=? AND src_id='2' "
            "AND source IN ('closing_ref','link')", (OLD_REPO,),
        )
        found = {tuple(row) for row in rows}
        with self.subTest(role="link"):
            self.assertEqual({dst for source, dst in found if source == "link"},
                             {f"{OLD_REPO}#1", f"{OLD_REPO}#2", "3"})
        with self.subTest(role="closing_ref"):
            self.assertEqual({dst for source, dst in found if source == "closing_ref"}, {"3"})

    def test_reused_store_name_cannot_block_pr_guard(self):
        pr = {
            "number": 5, "url": f"https://github.com/{NEW_REPO}/pull/5",
            "closingIssuesReferences": [
                {"number": 1, "url": f"https://github.com/{OLD_REPO}/issues/1"},
                {"number": 2, "url": f"https://github.com/{NEW_REPO}/issues/2"},
            ],
        }

        def runner(argv):
            return 0, json.dumps([pr]), ""

        self.assertEqual(claims.pr_guard(OLD_REPO, [1], {}, run_gh=runner)[0], "claimed")
        outcome, data, _ = claims.pr_guard(OLD_REPO, [2], {}, run_gh=runner)
        self.assertEqual(outcome, "taken")
        self.assertEqual(data["collisions"][0]["closes"], [2])

    def test_unreported_owner_keeps_configured_name(self):
        # An unreported slug falls back to the configured name. The host
        # must be established independently for a URL-bearing reference.
        ref = {"number": 1, "url": f"https://github.com/{OLD_REPO}/issues/1"}
        with self.assertRaises(claims._GhFailure):
            claims._same_repo_ref(ref, OLD_REPO)
        self.assertTrue(claims._same_repo_ref(ref, OLD_REPO, forge="github.com"))
        self.assertTrue(claims._same_repo_ref({"number": 1}, OLD_REPO, NEW_REPO))
        self.assertFalse(claims._same_repo_ref(ref, OLD_REPO, NEW_REPO, forge="github.com"))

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

    def test_uncertain_closing_ref_blocks_guard_and_claim(self):
        for ref in (
            {"number": 1, "url": "not an item URL"},
            {"number": 1, "repository": None},
            {"number": 1, "repository": {"name": "missing-owner"}},
            {"number": 1, "url": f"https://github.com/{NEW_REPO}/issues/1",
             "repository": {"full_name": TRANSFERRED_REPO}},
        ):
            row = item_in_repo(1, NEW_REPO, title="local", item_id=issue(1)["id"])
            fake, posts = fake_claim_runner(repo_full_name=NEW_REPO, issue_record=row)
            pr = {"number": 64, "url": f"https://github.com/{NEW_REPO}/pull/64",
                  "closingIssuesReferences": [ref]}

            def runner(argv):
                if argv[:3] == ["gh", "pr", "list"]:
                    return 0, json.dumps([pr]), ""
                return fake(argv)

            with self.subTest(ref=ref, operation="guard"):
                outcome, data, message = claims.pr_guard(REPO, [1], {}, run_gh=runner)
                self.assertEqual(outcome, "github_unreachable")
                self.assertNotIn("collisions", data)
                self.assertIn("repository", message)
            with self.subTest(ref=ref, operation="claim"):
                outcome, _, message = claims.take_claims(
                    REPO, [1], claims.load_claims_config(), run_gh=runner, settle_seconds=0,
                )
                self.assertEqual(posts, [], "an uncertain closing reference allowed a claim")
                self.assertEqual(outcome, "github_unreachable")
                self.assertIn("repository", message)

    def test_url_reference_requires_owning_forge(self):
        # A matching slug is possible on multiple independent installations.
        # Neither the target URL nor the configured slug proves the PR host.
        for host in ("git.example", "github.com", "git.example:8443"):
            for owner in ({}, {"repository": {"full_name": NEW_REPO}}):
                with self.subTest(host=host, owner=owner):
                    row = item_in_repo(1, NEW_REPO, title="local", item_id=issue(1)["id"])
                    fake, posts = fake_claim_runner(repo_full_name=NEW_REPO, issue_record=row)
                    pr = {
                        "number": 64, **owner,
                        "closingIssuesReferences": [
                            {"number": 1, "url": f"https://{host}/{NEW_REPO}/issues/1"},
                        ],
                    }

                    def runner(argv):
                        if argv[:3] == ["gh", "pr", "list"]:
                            return 0, json.dumps([pr]), ""
                        return fake(argv)

                    guard, data, note = claims.pr_guard(NEW_REPO, [1], {}, run_gh=runner)
                    self.assertEqual(guard, "github_unreachable")
                    self.assertNotIn("collisions", data)
                    self.assertIn("repository", note)
                    outcome, _, _ = claims.take_claims(
                        REPO, [1], claims.load_claims_config(), run_gh=runner, settle_seconds=0,
                    )
                    self.assertEqual((outcome, posts), ("github_unreachable", []))

    def test_claim_does_not_post_when_closing_forge_is_unknown(self):
        row = item_in_repo(1, NEW_REPO, title="local", item_id=issue(1)["id"])
        fake, posts = fake_claim_runner(repo_full_name=NEW_REPO, issue_record=row)
        pr = {"number": 64, "closingIssuesReferences": {"nodes": [
            {"number": 1, "url": f"https://git.example/api/v3/repos/{NEW_REPO}/issues/1"},
        ]}}

        def runner(argv):
            if argv[:3] == ["gh", "pr", "list"]:
                return 0, json.dumps([pr]), ""
            return fake(argv)

        outcome, _, _ = claims.take_claims(
            REPO, [1], claims.load_claims_config(), run_gh=runner, settle_seconds=0,
        )
        self.assertEqual((outcome, posts), ("github_unreachable", []))

    def test_closing_urls_are_relative_to_the_owning_forge(self):
        for pr_host, ref_path, expected in (
            ("github.com", f"other.example/{NEW_REPO}/issues/1", "claimed"),
            ("github.com", f"api.github.com/repos/{NEW_REPO}/issues/1", "taken"),
            ("github.com", f"github.com:443/{NEW_REPO}/issues/1", "taken"),
            ("git.example:8443", f"git.example:8443/api/v3/repos/{NEW_REPO}/issues/1", "taken"),
            ("git.example:8443", f"git.example:9443/{NEW_REPO}/issues/1", "claimed"),
            ("git.example", f"github.com/{NEW_REPO}/issues/1", "claimed"),
            ("git.example", f"GIT.EXAMPLE/{NEW_REPO}/issues/1", "taken"),
        ):
            with self.subTest(pr_host=pr_host, ref=ref_path):
                pr = {
                    "number": 64, "url": f"https://{pr_host}/{NEW_REPO}/pull/64",
                    "closingIssuesReferences": [{"number": 1, "url": f"https://{ref_path}"}],
                }
                outcome, data, _ = claims.pr_guard(
                    OLD_REPO, [1], {}, run_gh=lambda argv: (0, json.dumps([pr]), ""),
                )
                self.assertEqual(outcome, expected)
                self.assertEqual([c["closes"] for c in data["collisions"]],
                                 [[1]] if expected == "taken" else [])

    def test_inconsistent_identity_never_clears_a_guard(self):
        owner, name = NEW_REPO.split("/")
        local = f"https://github.com/{NEW_REPO}/issues/1"
        for identity in (
            {"repository": {"full_name": NEW_REPO, "owner": {"login": "unrelated"}}},
            {"repository": {"name": NEW_REPO, "owner": {"login": "unrelated"}}},
            {"repository": {"full_name": NEW_REPO, "login": "unrelated"}},
            {"repository": {"full_name": NEW_REPO, "owner": {"login": None}}},
            {"repository": {"full_name": NEW_REPO, "name": name, "owner": None}},
            {"url": local, "html_url": f"https://other.example/{NEW_REPO}/issues/1"},
            {"url": f"https://invalid@github.com/{NEW_REPO}/issues/1"},
            {"url": f"https://github.com:bad/{NEW_REPO}/issues/1"},
            {"url": f"https://github.com:70000/{NEW_REPO}/issues/1"},
        ):
            with self.subTest(identity=identity):
                row = item_in_repo(1, NEW_REPO, title="local", item_id=issue(1)["id"])
                fake, posts = fake_claim_runner(repo_full_name=NEW_REPO, issue_record=row)
                pr = {"number": 64, "url": f"https://github.com/{NEW_REPO}/pull/64",
                      "closingIssuesReferences": [{"number": 1, **identity}]}

                def runner(argv):
                    if argv[:3] == ["gh", "pr", "list"]:
                        return 0, json.dumps([pr]), ""
                    return fake(argv)

                guard, data, note = claims.pr_guard(REPO, [1], {}, run_gh=runner)
                self.assertEqual(guard, "github_unreachable")
                self.assertNotIn("collisions", data)
                self.assertIn("repository", note)
                outcome, _, _ = claims.take_claims(
                    REPO, [1], claims.load_claims_config(), run_gh=runner, settle_seconds=0,
                )
                self.assertEqual((outcome, posts), ("github_unreachable", []))

        # A partial repository shape can still supply consistent identity.
        for record in (
            {"full_name": NEW_REPO, "owner": {"login": owner.upper()}},
            {"full_name": NEW_REPO, "name": name},
            {"name": NEW_REPO, "owner": {"login": owner}},
        ):
            self.assertTrue(claims._same_repo_ref(
                {"number": 1, "repository": record}, OLD_REPO, NEW_REPO,
            ))

    def test_claim_rejects_conflicting_pr_authorities_even_after_repo_lookup(self):
        row = item_in_repo(1, NEW_REPO, title="local", item_id=issue(1)["id"])
        fake, posts = fake_claim_runner(repo_full_name=NEW_REPO, issue_record=row)
        pr = {"number": 64, "url": f"https://github.com/{NEW_REPO}/pull/64",
              "html_url": f"https://other.example/{NEW_REPO}/pull/64",
              "closingIssuesReferences": [{"number": 1}]}

        def runner(argv):
            if argv[:3] == ["gh", "pr", "list"]:
                return 0, json.dumps([pr]), ""
            return fake(argv)

        outcome, _, _ = claims.take_claims(
            REPO, [1], claims.load_claims_config(), run_gh=runner, settle_seconds=0,
        )
        self.assertEqual((outcome, posts), ("github_unreachable", []))

    def test_bare_reference_still_collides(self):
        for ref in (1, {"number": 1}):
            with self.subTest(ref=ref):
                pr = {"number": 64, "url": f"https://github.com/{NEW_REPO}/pull/64",
                      "closingIssuesReferences": {"nodes": [ref]}}
                outcome, data, _ = claims.pr_guard(
                    REPO, [1], {}, run_gh=lambda argv: (0, json.dumps([pr]), ""),
                )
                self.assertEqual(outcome, "taken")
                self.assertEqual(data["collisions"][0]["closes"], [1])

    def test_claim_uses_repository_record_when_closing_pr_omits_url(self):
        row = item_in_repo(1, NEW_REPO, title="local", item_id=issue(1)["id"])
        run, posts = fake_claim_runner(repo_full_name=NEW_REPO, issue_record=row)
        reads = []

        def with_closer(argv):
            if argv[:3] == ["gh", "pr", "list"]:
                return 0, json.dumps([{
                    "number": 64, "closingIssuesReferences": [
                        {"number": 1, "repository": {"full_name": NEW_REPO}},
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
                self.assertEqual(outcome, "github_unreachable")
                self.assertNotIn("invalid_issues", data["details"])
                self.assertIn("invalid issue repository", data["details"]["reason"])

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
        self.assertEqual((status, posts), ("github_unreachable", []))

    def test_release_cannot_follow_a_later_transfer(self):
        row = issue(1)
        run, posts = fake_claim_runner(repo_full_name=REPO, issue_record=row)
        cfg = claims.load_claims_config()
        outcome, data, _ = claims.take_claims(REPO, [1], cfg, run_gh=run, settle_seconds=0)
        self.assertEqual(outcome, "claimed")
        row.update(moved())
        outcome, refused, message = claims.release_claims(
            REPO, [1], cfg, data["token"], run_gh=run
        )
        self.assertEqual(outcome, "taken")
        invalid = refused["details"]["invalid_issues"]
        self.assertEqual([entry["number"] for entry in invalid], [1])
        self.assertIn("transferred", invalid[0]["problem"])
        self.assertIn("transferred", message)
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
                self.assertEqual(
                    outcome, "lost_race" if moved_after == 1 else "taken"
                )
                self.assertEqual(len(posts), moved_after)
                self.assertEqual(repo_reads, [f"repos/{REPO}"])
                details = data["details"]
                if moved_after == 1:
                    self.assertEqual(
                        details["unreleased_comments"], [posts[0]["html_url"]]
                    )
                else:
                    self.assertEqual(details["released"], [posts[0]["html_url"]])
                    self.assertNotIn("unreleased_comments", details)
