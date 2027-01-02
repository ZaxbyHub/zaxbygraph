"""Additional closing-reference owner control outside the frozen C4 file."""
from fixtures import issue, pull
from test_edges import EdgeIngestTest

class ClosingReferenceOwnerSupplementalTests(EdgeIngestTest):
    def test_closing_ref_owner_does_not_localize_foreign_reference(self) -> None:
        self.ingest(issue(5, title="issue five"))
        pull8 = dict(
            pull(8),
            closing_issues_references=[{"number": 5, "repo": "ZaxbyHub/zaxbygraph"}],
        )
        # This legacy fixture identifies the PR as acme/forgegate. Keep the
        # ZaxbyHub reference foreign rather than rewriting the PR identity.
        self.ingest(issue(8, title="pr eight", kind="pr"), pull_raw=pull8)
        self.assertEqual(
            self.count("SELECT COUNT(*) FROM edges WHERE src_id = '8' AND rel = 'closes'"),
            0,
        )
