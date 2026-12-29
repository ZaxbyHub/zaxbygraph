"""Synthetic API and web host pairs for GitHub Enterprise Cloud."""

from __future__ import annotations

import json
from unittest.mock import patch

from fixtures import TempDBTest, issue
from zaxbygraph import claims
from zaxbygraph.repo import RepoError, item_identity
from zaxbygraph.sync import SyncError, sync_repo

REPO = "example-org/project"
TENANT = "forge-sample.ghe.com"


def issue_urls(host=TENANT):
    return {
        "html_url": f"https://{host}/{REPO}/issues/1",
        "url": f"https://api.{host}/repos/{REPO}/issues/1",
        "repository_url": f"https://api.{host}/repos/{REPO}",
    }


class DataResidencyRepositoryIdentityTests(TempDBTest):
    def test_targeted_refresh_accepts_tenant_api_and_web_urls(self):
        row = {**issue(1, title="enterprise issue"), **issue_urls()}
        with patch.object(self.src, "get_issues", create=True, return_value={1: (row, 200)}):
            try:
                result = sync_repo(self.conn, self.src, REPO, numbers=[1])
            except SyncError as exc:
                self.fail(f"same tenant API and web identity was refused: {exc}")
        self.assertEqual(result["target_refresh"]["unavailable"], [])
        item = self.conn.execute(
            "SELECT title, state FROM items WHERE repo = ? AND number = 1", (REPO,),
        ).fetchone()
        self.assertEqual(tuple(item), ("enterprise issue", "open"))

    def test_pr_guard_matches_only_the_owning_tenant(self):
        for target_host, expected, collisions in (
            (TENANT, "taken", [[1]]),
            ("another-tenant.ghe.com", "claimed", []),
        ):
            with self.subTest(target_host=target_host):
                pr = {
                    "number": 20,
                    "html_url": f"https://{TENANT}/{REPO}/pull/20",
                    "url": f"https://api.{TENANT}/repos/{REPO}/pulls/20",
                    "repository_url": f"https://api.{TENANT}/repos/{REPO}",
                    "closingIssuesReferences": [{"number": 1, **issue_urls(target_host)}],
                }
                outcome, data, detail = claims.pr_guard(
                    REPO, [1], {}, run_gh=lambda argv: (0, json.dumps([pr]), ""),
                )
                self.assertEqual(outcome, expected, detail)
                self.assertEqual([row["closes"] for row in data["collisions"]], collisions)

    def test_unrelated_api_subdomain_stays_distinct(self):
        with self.assertRaisesRegex(RepoError, "conflicting repository hosts"):
            item_identity(issue_urls("forge.example"))
