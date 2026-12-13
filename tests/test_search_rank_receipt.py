import unittest

from benchmark_search_factorial import score_ranking


class SearchRankReceiptTests(unittest.TestCase):
    def test_top_k_metrics_distinguish_candidate_miss_from_ranking_miss(self):
        ranked = [1, *range(20, 39), 2]
        candidates = [*ranked, 99]
        result = score_ranking(
            ranked,
            candidates,
            [1, 2, 99, 100],
            calls=3,
            lexical_candidates=candidates,
        )

        self.assertEqual(result["first_rank"], {1: 1, 2: 21, 99: None, 100: None})
        self.assertEqual(result["candidate_misses"], [100])
        self.assertEqual(result["ranking_misses"], [2, 99])
        self.assertFalse(result["zero_lexical_hits"])
        self.assertFalse(result["abstained"])
        self.assertEqual(result["calls"], 3)

        top1 = result["at"]["1"]
        self.assertEqual(top1["hits"], [1])
        self.assertEqual(top1["precision"], 1.0)
        self.assertEqual(top1["recall"], 0.25)
        self.assertEqual(top1["false_positives"], [])

        top5 = result["at"]["5"]
        self.assertEqual(top5["hits"], [1])
        self.assertEqual(top5["precision"], 0.2)
        self.assertEqual(top5["recall"], 0.25)
        self.assertEqual(top5["false_positives"], [20, 21, 22, 23])

        top20 = result["at"]["20"]
        self.assertEqual(top20["hits"], [1])
        self.assertEqual(top20["precision"], 0.05)
        self.assertEqual(top20["recall"], 0.25)
        self.assertEqual(top20["false_positives"], list(range(20, 39)))

    def test_negative_case_counts_false_positives_and_zero_hit_case_abstains(self):
        false_positive = score_ranking([44], [44], [], calls=1, lexical_candidates=[44])
        self.assertEqual(false_positive["at"]["1"]["hits"], [])
        self.assertEqual(false_positive["at"]["1"]["false_positives"], [44])
        self.assertFalse(false_positive["abstained"])

        no_lexical_result = score_ranking(
            [], [], [101], calls=1, lexical_candidates=[]
        )
        self.assertTrue(no_lexical_result["zero_lexical_hits"])
        self.assertEqual(no_lexical_result["candidate_misses"], [101])
        self.assertTrue(no_lexical_result["abstained"])

    def test_empty_negative_is_a_correct_abstention(self):
        result = score_ranking([], [], [], calls=1, lexical_candidates=[])
        self.assertTrue(result["abstained"])
        self.assertEqual(result["at"]["1"]["hits"], [])
        self.assertEqual(result["at"]["1"]["false_positives"], [])

    def test_postfilter_abstention_records_preceding_lexical_match(self):
        filtered = score_ranking([44], [], [], calls=1, lexical_candidates=[44])
        self.assertTrue(filtered["abstained"])
        self.assertFalse(filtered["zero_lexical_hits"])
        self.assertEqual(filtered["at"]["20"]["returned"], [])


if __name__ == "__main__":
    unittest.main()
