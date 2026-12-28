import json
import unittest
from datetime import datetime, timezone
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from zaxbygraph import claims


class ClaimsLiveLargeFeedTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 3, 12, tzinfo=timezone.utc)
        self.config = dict(claims.CLAIMS_DEFAULTS)

    def runner(self, comments):
        def run(argv):
            if argv[1:3] == ["pr", "list"]:
                return 0, "[]", ""
            endpoint = argv[2]
            if "/issues/comments?" in endpoint:
                query = parse_qs(urlsplit(endpoint).query)
                page = int(query["page"][0])
                start = (page - 1) * 100
                return 0, json.dumps(comments[start:start + 100]), ""
            if "/issues/" in endpoint:
                number = int(endpoint.rsplit("/", 1)[1])
                return 0, json.dumps({"number": number, "state": "open", "title": "Issue"}), ""
            self.fail(f"unexpected command: {argv!r}")
        return run

    def comments(self, count):
        return [{"id": n + 1, "issue_number": 1, "body": "other",
                 "created_at": "2026-12-03T11:00:00Z"} for n in range(count)]

    def claim(self, comment):
        comment.update(body="Agent claim", author_association="MEMBER",
                       user={"login": "worker"})

    def test_feed_exactly_at_cap_lists(self):
        with patch.object(claims, "_now", return_value=self.now):
            result = claims.list_claims_live("o/r", self.config, self.runner(self.comments(4000)))
        self.assertEqual(result["claims"], [])

    def test_feed_past_cap_returns_window_claims(self):
        comments = self.comments(9900)
        for comment in comments[:501]:
            self.claim(comment)
        with patch.object(claims, "_now", return_value=self.now):
            result = claims.list_claims_live("o/r", self.config, self.runner(comments), window_only=True)
        self.assertEqual(len(result["claims"]), 501)
        self.assertIn(1, [entry["comment_id"] for entry in result["claims"]])
        self.assertTrue(all(entry["active"] for entry in result["claims"]))
        self.assertFalse(result["truncated"])

    def test_cap_failure_has_machine_readable_kind(self):
        with self.assertRaises(claims.GhFailure) as raised:
            claims.list_claims_live("o/r", self.config, self.runner(self.comments(4001)))
        self.assertEqual(raised.exception.kind, "page_cap")

    def test_window_requests_boundary_and_matches_releases(self):
        comments = self.comments(2)
        self.claim(comments[0])
        comments[1].update(body="**Claim released", created_at="2026-12-03T11:30:00Z")
        commands = []
        run = self.runner(comments)

        def recording_runner(argv):
            commands.append(argv)
            return run(argv)

        with patch.object(claims, "_now", return_value=self.now):
            result = claims.list_claims_live("o/r", self.config, recording_runner, window_only=True)
        self.assertEqual(len(result["claims"]), 1)
        self.assertTrue(result["claims"][0]["ended_by_release"])
        feed = next(argv[2] for argv in commands if "/issues/comments?" in argv[2])
        self.assertEqual(parse_qs(urlsplit(feed).query)["since"], ["2026-11-30T11:59:59Z"])

    def test_window_repeated_page_refuses_incomplete_listing(self):
        page = self.comments(100)

        def repeat_page(argv):
            return 0, json.dumps(page), ""

        with self.assertRaises(claims.GhFailure):
            claims.list_claims_live("o/r", self.config, repeat_page, window_only=True)

    def test_window_omits_older_edited_claims(self):
        comments = self.comments(2)
        for comment in comments:
            self.claim(comment)
        comments[0]["created_at"] = "2026-11-01T00:00:00Z"
        with patch.object(claims, "_now", return_value=self.now):
            result = claims.list_claims_live("o/r", self.config, self.runner(comments), window_only=True)
        self.assertEqual([item["comment_id"] for item in result["claims"]], [2])

    def test_window_refuses_short_overlapping_page_and_invalid_ids(self):
        comments = self.comments(101)
        comments[-1]["id"] = 1
        with self.assertRaises(claims.GhFailure):
            claims.list_claims_live("o/r", self.config, self.runner(comments), window_only=True)
        comments = self.comments(1)
        comments[0]["id"] = None
        with self.assertRaises(claims.GhFailure):
            claims.list_claims_live("o/r", self.config, self.runner(comments), window_only=True)

    def test_window_refuses_claim_with_missing_identity_or_time(self):
        for field in ("issue_number", "created_at"):
            with self.subTest(field=field):
                comment = self.comments(1)[0]
                self.claim(comment)
                del comment[field]
                with self.assertRaises(claims.GhFailure):
                    claims.list_claims_live("o/r", self.config, self.runner([comment]), window_only=True)

    def test_window_refuses_claim_created_during_scan(self):
        comment = self.comments(1)[0]
        self.claim(comment)
        comment["created_at"] = "2026-12-03T12:00:01Z"
        with patch.object(claims, "_now", return_value=self.now):
            with self.assertRaisesRegex(claims.GhFailure, "newer than the listing anchor"):
                claims.list_claims_live("o/r", self.config, self.runner([comment]), window_only=True)

    def test_window_refuses_release_created_during_scan(self):
        comments = self.comments(2)
        self.claim(comments[0])
        comments[1].update(body="**Claim released", created_at="2026-12-03T12:00:01Z")
        with patch.object(claims, "_now", return_value=self.now):
            with self.assertRaisesRegex(claims.GhFailure, "newer than the listing anchor"):
                claims.list_claims_live("o/r", self.config, self.runner(comments), window_only=True)

    def test_full_listing_classifies_claim_created_during_scan(self):
        comment = self.comments(1)[0]
        self.claim(comment)
        comment["created_at"] = "2026-12-03T12:00:01Z"
        later = datetime(2026, 12, 3, 12, 0, 2, tzinfo=timezone.utc)
        with patch.object(claims, "_now", side_effect=[self.now, later]):
            result = claims.list_claims_live("o/r", self.config, self.runner([comment]))
        self.assertTrue(result["claims"][0]["active"])

    def test_window_page_cap_uses_an_exhaustion_probe(self):
        cap = claims._WINDOW_MAX_PAGES * claims._PAGE_SIZE
        with patch.object(claims, "_now", return_value=self.now):
            result = claims.list_claims_live(
                "o/r", self.config, self.runner(self.comments(cap)), window_only=True,
            )
            self.assertFalse(result["truncated"])
            with self.assertRaises(claims.GhFailure) as raised:
                claims.list_claims_live(
                    "o/r", self.config, self.runner(self.comments(cap + 1)), window_only=True,
                )
        self.assertEqual(raised.exception.kind, "page_cap")

    def test_window_refuses_unknown_candidate_issue_state(self):
        comment = self.comments(1)[0]
        self.claim(comment)
        run = self.runner([comment])

        def unverified_issue(argv):
            if argv[1:3] == ["api", "repos/o/r/issues/1"]:
                return 0, json.dumps({"number": 1, "title": "Issue"}), ""
            return run(argv)

        with patch.object(claims, "_now", return_value=self.now):
            with self.assertRaisesRegex(claims.GhFailure, "invalid issue state"):
                claims.list_claims_live("o/r", self.config, unverified_issue, window_only=True)

    def test_window_refuses_invalid_body_or_excess_relevant_text(self):
        comment = self.comments(1)[0]
        comment["body"] = None
        with self.assertRaisesRegex(claims.GhFailure, "invalid body"):
            claims.list_claims_live("o/r", self.config, self.runner([comment]), window_only=True)
        self.claim(comment)
        with patch.object(claims, "_WINDOW_MAX_RETAINED_TEXT_BYTES", 1):
            with self.assertRaisesRegex(claims.GhFailure, "text budget") as raised:
                claims.list_claims_live("o/r", self.config, self.runner([comment]), window_only=True)
        self.assertEqual(raised.exception.kind, "text_budget")


if __name__ == "__main__":
    unittest.main()
