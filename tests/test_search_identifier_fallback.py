from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout

from fixtures import REPO, TempDBTest, issue, pull, review
from zaxbygraph.cli import main


class SearchIdentifierFallbackTests(TempDBTest):
    def _search(self, query: str, *options: str) -> dict:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main([
                "search", query, "--repo", REPO, "--db", str(self.db_path),
                "--format", "json", *options,
            ])
        self.assertEqual(code, 0, stderr.getvalue())
        return json.loads(stdout.getvalue())["data"]

    def test_explicit_default_match_policy_matches_omitted_option(self) -> None:
        self.src.add_issue(issue(
            18, title="Packet dispatch route", body="The route is flaky.",
        ))
        self.sync()

        implicit = self._search("packet dispatch", "--intent", "report")
        self.assertEqual([row["number"] for row in implicit["items"]], [18])
        explicit = self._search(
            "packet dispatch", "--intent", "report", "--match", "default",
        )
        self.assertEqual(explicit["match_policy"], "default")
        self.assertEqual(explicit["items"], implicit["items"])
        self.assertEqual(explicit["total_matches"], implicit["total_matches"])

    def test_missing_underscore_identifier_abstains_in_literal_mode(self) -> None:
        self.src.add_issue(issue(
            1, title="Packet dispatch route", body="The packet dispatch route is flaky.",
        ))
        self.sync()

        exact = self._search(
            "packet_dispatch_route", "--intent", "report", "--match", "literal",
        )
        self.assertEqual(exact["items"], [])
        self.assertEqual(exact["match_policy"], "literal")
        self.assertEqual(exact["strict_hits"], 0)
        self.assertEqual(exact["expanded_hits"], 0)

    def test_explicit_broad_mode_labels_expansion_and_exact_control(self) -> None:
        self.src.add_issue(issue(
            1, title="Packet dispatch route", body="The packet dispatch route is flaky.",
        ))
        self.src.add_issue(issue(
            2, title="Packet dispatch route fix", body="Fixes packet_dispatch_route.",
        ))
        self.sync()

        broad_single = self._search(
            "packet_dispatch_route", "--intent", "report", "--match", "broad",
        )
        self.assertEqual(broad_single["match_policy"], "broad")
        single_rows = {row["number"]: row for row in broad_single["items"]}
        self.assertEqual(single_rows[1]["match_kind"], "strict")
        self.assertEqual(single_rows[1]["matched_sources"], ["item"])
        self.assertNotEqual(single_rows[1]["match_kind"], "literal")

        broad_expanded = self._search(
            "packet_dispatch_route never_present", "--intent", "report",
            "--match", "broad",
        )
        self.assertEqual(broad_expanded["match_policy"], "broad")
        expanded_rows = {row["number"]: row for row in broad_expanded["items"]}
        self.assertEqual(set(expanded_rows), {1, 2})
        self.assertTrue(all(row["match_kind"] == "expanded" for row in expanded_rows.values()))
        self.assertEqual(broad_expanded["strict_hits"], 0)
        self.assertEqual(broad_expanded["expanded_hits"], 2)

    def test_literal_keeps_underscore_boundaries_and_rejects_lexical_variants(self) -> None:
        self.src.add_issue(issue(
            3, title="Packet dispatch route", body="Separated words only.",
        ))
        self.src.add_issue(issue(
            4, title="Larger identifier", body="prefix_packet_dispatch_route_suffix",
        ))
        self.src.add_issue(issue(
            5, title="Stemmed words", body="packeting dispatching routes",
        ))
        self.sync()

        exact = self._search(
            "packet_dispatch_route", "--intent", "report", "--match", "literal",
        )
        self.assertEqual(exact["items"], [])
        broad = self._search(
            "packet_dispatch_route", "--intent", "report", "--match", "broad",
        )
        self.assertEqual(
            {row["number"] for row in broad["items"]}, {3, 4, 5},
        )
        # The single FTS token is still a lexical phrase after punctuation
        # tokenization, so these are strict lexical hits and never literals.
        self.assertTrue(all(row["match_kind"] == "strict" for row in broad["items"]))

    def test_literal_identifier_match_is_case_insensitive(self) -> None:
        self.src.add_issue(issue(
            6, title="Exact identifier", body="PACKET_DISPATCH_ROUTE appears here.",
        ))
        self.sync()

        data = self._search(
            "packet_dispatch_route", "--intent", "report", "--match", "literal",
        )
        self.assertEqual([row["number"] for row in data["items"]], [6])
        self.assertEqual(data["items"][0]["match_kind"], "literal")

    def test_literal_ascii_word_boundaries_include_unicode_letters_and_marks(self) -> None:
        self.src.add_issue(issue(
            11, title="Unicode prefix", body="λcache has no ASCII boundary before the token.",
        ))
        self.src.add_issue(issue(
            12, title="Combining mark suffix", body="cache\u0301 is not a complete identifier.",
        ))
        self.src.add_issue(issue(
            13, title="Combining mark prefix", body="e\u0301cache is not a complete identifier.",
        ))
        self.sync()

        data = self._search("cache", "--intent", "report", "--match", "literal")
        self.assertEqual(data["items"], [])
        self.assertEqual(data["total_matches"], 0)
        self.assertEqual(data["strict_hits"], 0)
        self.assertEqual(data["expanded_hits"], 0)

    def test_literal_ascii_fold_does_not_accept_unicode_lookalikes(self) -> None:
        self.src.add_issue(issue(14, title="Kelvin lookalike", body="The symbol is Key."))
        self.src.add_issue(issue(15, title="Long s lookalike", body="The word is ſearch."))
        self.sync()

        kelvin = self._search("key", "--intent", "report", "--match", "literal")
        long_s = self._search("search", "--intent", "report", "--match", "literal")
        self.assertEqual(kelvin["items"], [])
        self.assertEqual(long_s["items"], [])

    def test_literal_hyphen_boundary_returns_exact_snippet_and_counts(self) -> None:
        self.src.add_issue(issue(
            16, title="Separated identifier", body="prefix foo-bar suffix.",
        ))
        self.sync()

        data = self._search("FOO", "--intent", "report", "--match", "literal")
        self.assertEqual(data["total_matches"], 1)
        self.assertEqual(data["strict_hits"], 1)
        self.assertEqual(data["expanded_hits"], 0)
        self.assertEqual([row["number"] for row in data["items"]], [16])
        self.assertIn("«foo»", data["items"][0]["snippet"])

    def test_malformed_literal_identifier_returns_bad_request(self) -> None:
        self.src.add_issue(issue(17, title="Ordinary report", body="Fixture corpus."))
        self.sync()
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main([
                "search", "bad-key", "--repo", REPO, "--db", str(self.db_path),
                "--format", "json", "--intent", "report", "--match", "literal",
            ])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(stdout.getvalue())["error"]["code"], "bad_request")

    def test_literal_selects_exact_comment_and_review_provenance(self) -> None:
        self.src.add_issue(issue(7, title="Comment provenance", body="No identifier."))
        exact_comment = self.src.comment_on(7, "Exact ID: Cache_Reconnect_Case.")
        self.src.comment_on(7, "Cache reconnect case appears as separated words.")
        self.src.add_issue(issue(8, title="Comment lexical false positive", body="No identifier."))
        self.src.comment_on(8, "Cache reconnect case appears as separated words.")
        self.src.add_pr(
            issue(9, kind="pr", title="Review provenance", body="No identifier."),
            pull(9),
        )
        self.src.reviews[9] = [
            review(900, "COMMENTED", "Cache_Reconnect_Case is exact."),
            review(901, "COMMENTED", "Cache reconnect case is separated."),
        ]
        self.src.add_pr(
            issue(10, kind="pr", title="Review lexical false positive", body="No identifier."),
            pull(10),
        )
        self.src.reviews[10] = [review(1000, "COMMENTED", "Cache reconnect case is separated.")]
        self.sync()

        data = self._search(
            "cache_reconnect_case", "--match", "literal",
        )
        by_number = {row["number"]: row for row in data["items"]}
        self.assertEqual(set(by_number), {7, 9})
        self.assertEqual(by_number[7]["matched_sources"], ["comment"])
        self.assertEqual(by_number[9]["matched_sources"], ["review"])
        self.assertEqual(by_number[7]["comment_match"]["id"], exact_comment["id"])
        self.assertEqual(by_number[9]["review_match"]["id"], 900)
        self.assertEqual(by_number[7]["match_kind"], "literal")
        self.assertEqual(by_number[9]["match_kind"], "literal")


if __name__ == "__main__":
    unittest.main()
