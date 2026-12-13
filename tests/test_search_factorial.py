import unittest

from benchmark_search_factorial import D1_KEY, D1_KEY_SHA256, run_factorial


D1_EXPECTED_SHA256 = "7d0f6b3c5cba14c1ed37f03fa308b6e9e9cd6baecd18ab1eb14ce4953e095f50"


class SearchFactorialTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if D1_KEY_SHA256 != D1_EXPECTED_SHA256:
            raise AssertionError("D1 key digest changed without updating the sealed test key")
        cls.receipt = run_factorial(D1_KEY, expected_sha256=D1_KEY_SHA256)
        cls.cases = {case["case_id"]: case for case in cls.receipt["cases"]}

    def test_scope_comparison_keeps_tokenizer_and_ranker_fixed(self):
        routes = self.receipt["routes"]
        stock = routes["stock"]
        for route_name in ("stock_postfilter", "issue_prefilter"):
            self.assertEqual(routes[route_name]["tokenizer"], stock["tokenizer"])
            self.assertEqual(routes[route_name]["ranker"], stock["ranker"])
        self.assertNotEqual(routes["stock_postfilter"]["scope"], stock["scope"])
        self.assertNotEqual(routes["issue_prefilter"]["scope"], stock["scope"])

    def test_rewrite_comparison_keeps_issue_scope_fixed(self):
        routes = self.receipt["routes"]
        scope = routes["issue_prefilter"]["scope"]
        for route_name in ("issue_or", "issue_title_or", "issue_fusion"):
            self.assertEqual(routes[route_name]["scope"], scope)
        self.assertNotEqual(routes["issue_or"]["tokenizer"], routes["issue_prefilter"]["tokenizer"])

    def test_pr_and_discussion_controls_retain_their_intended_items(self):
        pr_case = self.cases["pr_transaction"]["variants"]
        self.assertIn(102, pr_case["pr_prefilter"]["ranked"])
        self.assertIn(102, pr_case["pr_prefilter"]["candidates"])
        self.assertIn(102, pr_case["issue_prefilter"]["candidate_misses"])
        postfiltered = pr_case["stock_postfilter"]
        self.assertNotIn(102, postfiltered["candidates"])
        self.assertEqual(postfiltered["lexical_hits"], len(pr_case["stock"]["candidates"]))

        discussion_case = self.cases["review_discussion"]["variants"]
        self.assertIn(103, discussion_case["discussion_prefilter"]["ranked"])

    def test_report_and_error_cases_keep_their_known_positive(self):
        for case_id, positive in (("report_single", 101), ("error_fragment", 105)):
            with self.subTest(case_id=case_id):
                result = self.cases[case_id]["variants"]["issue_prefilter"]
                self.assertIn(positive, result["candidates"])
                self.assertIn(positive, result["ranked"])

    def test_path_case_keeps_expected_issue_evidence(self):
        result = self.cases["path_lookup"]["variants"]["issue_prefilter"]
        self.assertIn(104, result["candidates"])
        self.assertIn(104, result["ranked"])

    def test_key_cutoff_excludes_future_item_before_ranking(self):
        self.assertNotIn(130, self.receipt["corpus_items"])
        case = self.cases["future_excluded"]["variants"]
        for result in case.values():
            self.assertNotIn(130, result["candidates"])
            self.assertNotIn(130, result["ranked"])

    def test_summary_reports_denominators_and_wilson_intervals(self):
        summary = self.receipt["summary"]
        for route in ("stock", "stock_postfilter", "issue_prefilter"):
            top1 = summary[route]["at"]["1"]
            self.assertGreater(top1["positive_cases"], 0)
            self.assertGreaterEqual(top1["hit_rate"], 0.0)
            self.assertLessEqual(top1["hit_rate"], 1.0)
            self.assertEqual(set(top1["wilson95"]), {"low", "high"})
            self.assertLessEqual(top1["wilson95"]["low"], top1["hit_rate"])
            self.assertGreaterEqual(top1["wilson95"]["high"], top1["hit_rate"])
            self.assertGreater(summary[route]["precision_denominator"], 0)
            self.assertGreater(summary[route]["recall_denominator"], 0)

    def test_calls_count_application_statements_and_cohorts_have_own_denominators(self):
        summary = self.receipt["summary"]
        # Each nonempty query uses one application SELECT in the title route.
        # The FTS engine can execute many internal statements for that SELECT.
        self.assertEqual(summary["issue_title_or"]["calls"], len(self.cases))
        self.assertEqual(summary["stock"]["calls"], summary["stock_postfilter"]["calls"])
        report = self.receipt["summary_by_intent"]["report"]
        self.assertEqual(report["issue_prefilter"]["at"]["5"]["positive_cases"], 5)
        self.assertEqual(report["issue_prefilter"]["at"]["5"]["negative_cases"], 2)

    def test_single_factor_comparisons_and_candidate_union_are_explicit(self):
        expected_pairs = {
            ("stock", "stock_postfilter"),
            ("stock", "issue_prefilter"),
            ("issue_prefilter", "issue_or"),
            ("issue_or", "issue_title_or"),
            ("issue_or", "issue_fusion"),
        }
        comparisons = self.receipt["comparisons"]
        observed_pairs = {(item["baseline"], item["variant"]) for item in comparisons}
        self.assertTrue(expected_pairs <= observed_pairs)
        for comparison in comparisons:
            for cutoff in ("1", "5", "20"):
                score = comparison["at"][cutoff]
                self.assertIn("positive_cases", score)
                self.assertIn("gain_case_ids", score)
                self.assertIn("loss_case_ids", score)
                self.assertIsInstance(score["delta"], (int, float))

        for case_id, case in self.cases.items():
            expected_union = sorted({
                number
                for result in case["variants"].values()
                for number in result["candidates"]
            })
            self.assertEqual(self.receipt["candidate_union"][case_id], expected_union)


if __name__ == "__main__":
    unittest.main()
