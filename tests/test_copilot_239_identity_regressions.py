"""Regression controls for Copilot review round #239."""

from __future__ import annotations

import json
import unittest

from zaxbygraph import claims
from zaxbygraph.repo import RepoError, item_identity


REPO = "example-org/project"
FORMER_REPO = "former-owner/old-project"
CURRENT_REPO = "current-owner/renamed-project"
CURRENT_OWNER, CURRENT_NAME = CURRENT_REPO.split("/", 1)
LOGIN = "alice"


def github_issue(number: int, repo: str = REPO) -> dict:
    return {
        "number": number,
        "html_url": f"https://github.com/{repo}/issues/{number}",
        "url": f"https://api.github.com/repos/{repo}/issues/{number}",
        "repository_url": f"https://api.github.com/repos/{repo}",
    }


class ItemUrlNumberConsistencyTests(unittest.TestCase):
    def test_item_identity_rejects_mismatched_html_or_rest_url_number(self):
        html_mismatch = github_issue(7)
        html_mismatch["html_url"] = f"https://github.com/{REPO}/issues/8"
        rest_mismatch = github_issue(7)
        rest_mismatch["url"] = f"https://api.github.com/repos/{REPO}/issues/8"

        for field, record in (("html_url", html_mismatch), ("url", rest_mismatch)):
            with self.subTest(field=field):
                with self.assertRaises(RepoError):
                    item_identity(record)

    def test_matching_github_and_rest_urls_are_accepted(self):
        record = github_issue(7)

        slug, forge = item_identity(record)

        self.assertEqual(slug, REPO)
        self.assertEqual(forge, "github.com")
        self.assertTrue(
            claims._same_repo_ref(record, REPO, current=REPO, forge=forge)
        )

    def test_same_repo_closing_reference_rejects_mismatched_url_number(self):
        record = github_issue(7)
        record["url"] = f"https://api.github.com/repos/{REPO}/issues/8"

        with self.assertRaises(claims._GhFailure):
            claims._same_repo_ref(record, REPO, current=REPO, forge="github.com")

    def test_url_less_closing_references_reject_malformed_numbers(self):
        for number in (True, 1.5):
            for repository in ({}, {"repository_url": f"https://api.github.com/repos/{REPO}"}):
                with self.subTest(number=number, repository=repository):
                    with self.assertRaises(claims._GhFailure):
                        claims._same_repo_ref(
                            {"number": number, **repository}, REPO,
                            current=REPO, forge="github.com",
                        )
        self.assertTrue(
            claims._same_repo_ref({"number": 7}, REPO, current=REPO, forge="github.com")
        )

    def test_same_number_foreign_closing_reference_stays_foreign(self):
        record = github_issue(7, "other-owner/other-project")

        self.assertFalse(
            claims._same_repo_ref(record, REPO, current=REPO, forge="github.com")
        )


class LoginTrustRenamedRepositoryTests(unittest.TestCase):
    def _renamed_repository_runner(
        self, *, organization_result, collaborator_result, repository_record=None
    ):
        calls = []
        if repository_record is None:
            repository_record = {
                "full_name": CURRENT_REPO,
                "owner": {"login": CURRENT_OWNER},
            }

        def runner(argv):
            calls.append(list(argv))
            route = argv[2] if len(argv) > 2 else None
            if route == f"repos/{FORMER_REPO}":
                return 0, json.dumps(repository_record), ""
            if route == "user":
                return 0, json.dumps({"login": LOGIN}), ""
            if route.startswith("orgs/"):
                return organization_result
            if "/collaborators/" in route:
                return collaborator_result
            if route == "graphql":
                return (
                    0,
                    json.dumps(
                        {"data": {"repository": {"viewerPermission": "WRITE"}}}
                    ),
                    "",
                )
            raise AssertionError(f"unexpected gh command: {argv!r}")

        return runner, calls

    def test_login_trust_uses_resolved_owner_for_organization_probe(self):
        runner, calls = self._renamed_repository_runner(
            organization_result=(204, "", ""),
            collaborator_result=(404, "", "HTTP 404: Not Found"),
        )

        trusted, probes, current = claims._resolve_login_trust(FORMER_REPO, runner)

        self.assertTrue(trusted)
        self.assertEqual(current, CURRENT_REPO)
        self.assertEqual(probes["org_membership"], "hit")
        self.assertIn(
            ["gh", "api", f"orgs/{CURRENT_OWNER}/members/{LOGIN}"], calls
        )
        self.assertNotIn(
            ["gh", "api", f"orgs/former-owner/members/{LOGIN}"], calls
        )

    def test_login_trust_graphql_fallback_uses_resolved_owner_and_name(self):
        missing = (404, "", "HTTP 404: Not Found")
        runner, calls = self._renamed_repository_runner(
            organization_result=missing,
            collaborator_result=missing,
        )

        trusted, probes, current = claims._resolve_login_trust(FORMER_REPO, runner)

        self.assertTrue(trusted)
        self.assertEqual(current, CURRENT_REPO)
        self.assertEqual(probes["viewer_permission"], "WRITE")
        self.assertIn(
            ["gh", "api", f"orgs/{CURRENT_OWNER}/members/{LOGIN}"], calls
        )
        self.assertIn(
            ["gh", "api", f"repos/{CURRENT_REPO}/collaborators/{LOGIN}"], calls
        )
        graphql_calls = [call for call in calls if len(call) > 2 and call[2] == "graphql"]
        self.assertEqual(len(graphql_calls), 1)
        self.assertIn(
            f'repository(owner: "{CURRENT_OWNER}", name: "{CURRENT_NAME}")',
            graphql_calls[0][-1],
        )

    def test_login_trust_keeps_configured_slug_when_full_name_is_missing(self):
        missing = (404, "", "HTTP 404: Not Found")
        runner, calls = self._renamed_repository_runner(
            organization_result=missing,
            collaborator_result=missing,
            repository_record={"owner": {"login": "former-owner"}},
        )

        trusted, probes, current = claims._resolve_login_trust(FORMER_REPO, runner)

        self.assertTrue(trusted)
        self.assertEqual(current, FORMER_REPO)
        self.assertEqual(probes["viewer_permission"], "WRITE")
        graphql_calls = [call for call in calls if len(call) > 2 and call[2] == "graphql"]
        self.assertEqual(len(graphql_calls), 1)
        self.assertIn(
            'repository(owner: "former-owner", name: "old-project")',
            graphql_calls[0][-1],
        )


if __name__ == "__main__":
    unittest.main()
