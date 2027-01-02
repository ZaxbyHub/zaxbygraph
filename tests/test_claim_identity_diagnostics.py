"""Preserve upstream-failure semantics when issue identity is unverifiable."""
import unittest
from fixtures import REPO
from test_transferred_issue_refresh import fake_claim_runner
from zaxbygraph import claims

class ClaimIdentityDiagnostics(unittest.TestCase):
    def test_unverifiable_issue_is_upstream_failure_for_claim_and_release(self):
        for operation in ("claim", "release"):
            with self.subTest(operation=operation):
                row = {"number": 1, "state": "open", "repository": {"full_name": 42}}
                run, posts = fake_claim_runner(repo_full_name=REPO, issue_record=row)
                cfg = claims.load_claims_config()
                if operation == "claim":
                    outcome, data, message = claims.take_claims(
                        REPO, [1], cfg, run_gh=run, settle_seconds=0)
                else:
                    outcome, data, message = claims.release_claims(
                        REPO, [1], cfg, "TOKEN", run_gh=run)
                self.assertEqual(posts, [])
                self.assertEqual(outcome, "github_unreachable")
                self.assertEqual(data["outcome"], "github_unreachable")
                self.assertIn("invalid issue repository", message)
                self.assertNotIn("invalid_issues", data.get("details", {}))
