"""Keep stronger transfer-refusal diagnostics outside frozen acceptance bytes."""
import unittest
from fixtures import REPO
from zaxbygraph import claims
from test_transferred_issue_refresh import TRANSFERRED_REPO, item_in_repo, fake_claim_runner

class TransferRefusalReasonSupplementalTests(unittest.TestCase):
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
