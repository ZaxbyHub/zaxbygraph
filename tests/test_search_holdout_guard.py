import contextlib
import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from benchmark_search_factorial import D1_KEY, D1_KEY_SHA256, main, run_factorial


class SearchHoldoutGuardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.receipt = run_factorial(D1_KEY, expected_sha256=D1_KEY_SHA256)
        cls.cases = {case["case_id"]: case for case in cls.receipt["cases"]}

    def test_candidate_miss_is_distinguished_from_ranking_miss(self):
        candidate_miss = self.cases["candidate_miss"]["variants"]["issue_prefilter"]
        self.assertIn(108, candidate_miss["candidate_misses"])
        self.assertNotIn(108, candidate_miss["candidates"])

        ranking_miss = self.cases["ranking_miss"]["variants"]["issue_prefilter"]
        self.assertIn(109, ranking_miss["candidates"])
        self.assertIn(109, ranking_miss["ranking_misses"])
        self.assertNotIn(109, ranking_miss["ranked"][:20])

    def test_zero_lexical_hits_abstain_and_negative_distractors_are_reported(self):
        result = self.cases["zero_lexical"]["variants"]["issue_prefilter"]
        self.assertTrue(result["zero_lexical_hits"])
        self.assertTrue(result["abstained"])

        negative = self.cases["future_excluded"]["variants"]["issue_prefilter"]
        self.assertFalse(negative["abstained"])
        self.assertIn(101, negative["at"]["20"]["false_positives"])
        self.assertNotIn(130, negative["candidates"])

    def test_case_key_digest_mismatch_is_rejected_before_evaluation(self):
        raw = Path(D1_KEY).read_bytes()
        with tempfile.TemporaryDirectory() as folder:
            altered = Path(folder) / "tampered.json"
            altered.write_bytes(raw + b" ")
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                run_factorial(altered, expected_sha256=D1_KEY_SHA256)

    def test_matching_digest_does_not_bypass_fixture_shape_checks(self):
        mutations = (
            ("comments", "id", None),
            ("reviews", "id", None),
            ("comments", "id", 1 << 63),
            ("items", "number", 1 << 63),
            ("items", "kind", []),
            ("cases", "intent", []),
            ("cases", "uncertainty", []),
        )
        with tempfile.TemporaryDirectory() as folder:
            malformed = Path(folder) / "malformed.json"
            for collection, field, value in mutations:
                with self.subTest(collection=collection, field=field, value=value):
                    key = json.loads(D1_KEY.read_bytes())
                    rows = key["cases"] if collection == "cases" else key["corpus"][collection]
                    if value is None:
                        del rows[0][field]
                    else:
                        rows[0][field] = value
                    raw = json.dumps(key).encode("utf-8")
                    malformed.write_bytes(raw)
                    stdout = io.StringIO()
                    with contextlib.redirect_stdout(stdout):
                        exit_code = main([
                            "--cases", str(malformed),
                            "--expected-sha256", hashlib.sha256(raw).hexdigest(),
                        ])
                    self.assertEqual(exit_code, 2)
                    self.assertIn(field, json.loads(stdout.getvalue())["error"])

    def test_receipt_binds_the_frozen_case_key_and_cutoff(self):
        self.assertEqual(self.receipt["key_sha256"], D1_KEY_SHA256)
        self.assertEqual(self.receipt["corpus_id"], "fixture/zaxbygraph-search-d1")
        self.assertEqual(self.receipt["cutoff"], "2026-12-12T23:59:59Z")


if __name__ == "__main__":
    unittest.main()
