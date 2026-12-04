"""Regression checks for the offline decision-quality report."""
from collections import Counter
from pathlib import Path
import unittest
from unittest.mock import patch

import assemble_decision_quality_report as report
import decision_quality_localize as localization


class ReportEvidenceTests(unittest.TestCase):
    def test_shuffle_distinguishes_one_example_from_distribution(self):
        case = {
            "pr": 8, "available": True,
            "bundle": {
                "pool": [1, 2, 3], "current_groups": [[1, 2]], "group_sizes": [2],
                "rank_order_groups": [[1, 2]], "rank_order": {},
                "same_size_shuffle": {
                    "seed_count": 200, "pair_hits_mean": 0.4, "pair_hits_min": 0,
                    "pair_hits_max": 1, "exact_set_count": 80,
                    "seed_zero": {"pair_numerator": 0},
                },
            },
        }
        shuffle = report.comparable(case)["baselines"][1]
        self.assertEqual(shuffle["example_seed"], 0)
        self.assertEqual(shuffle["seed_count"], 200)
        self.assertEqual(shuffle["pair_numerator"], 0)
        self.assertEqual(shuffle["pair_hits_mean"], 0.4)

    def test_rejects_a_self_consistent_but_unpinned_archive(self):
        cohort = {"repo": "zaxbyhub/zaxbygraph", "period": "early"}
        for field in ("snapshot_sha256", "snapshot_sha256_before", "snapshot_sha256_after"):
            cohort[field] = "0" * 64
        with patch.object(report, "load_object", return_value={"corpora": [cohort]}):
            with self.assertRaisesRegex(ValueError, "unstable snapshot"):
                report.aggregate([Path("unread.json")], {})

    def test_rejects_judgments_if_proposal_or_evidence_changed(self):
        key = ("zaxbyhub/zaxbygraph", "early")
        repo, period = key
        case = {"pr": 20, "available": True, "triage": {"first": 17, "lowest_number_first": 8},
                "action_candidate_evidence": [{"number": 17, "title": "prior"}]}
        prior = {"repo": repo, "period": period, "cases": [case]}
        packet_id, mapping, evidence = report.action_packet(repo, period, case)
        judgments = {
            "original_occurrences": {"hits": [], "misses": [], "outside_key": []},
            "triage": {"strata": [prior]},
            "blind_actions": {"cases": [
                {"repo": repo, "period": period, "fix_pr": 20,
                 "snapshot_sha256": report.SNAPSHOTS[key][0],
                 "case_id": packet_id, "mapping": mapping,
                 "shown_evidence": {"packet_id": packet_id, **evidence}},
            ]},
        }
        for new_case in ({**case, "triage": {"first": 19, "lowest_number_first": 8}},
                         {**case, "action_candidate_evidence": [{"number": 17, "title": "new"}]}):
            shards = {key: {"triage": {"strata": [{**prior, "cases": [new_case]}]}}}
            with self.subTest(case=new_case), self.assertRaisesRegex(ValueError, "evidence mismatch"):
                report.verify_judgments(judgments, shards)
        shards = {key: {"triage": {"strata": [prior]}}}
        report.verify_judgments(judgments, shards)
        rows = judgments["blind_actions"]["cases"]
        for incomplete in ([], rows * 2):
            with self.subTest(count=len(incomplete)), self.assertRaisesRegex(ValueError, "sample coverage"):
                report.verify_judgments({**judgments, "blind_actions": {"cases": incomplete}}, shards)
        judgment = judgments["blind_actions"]["cases"][0]
        judgment["shown_evidence"]["sampling_note"] = "Unexpected judge instruction"
        with self.assertRaisesRegex(ValueError, "packet mismatch"):
            report.verify_judgments(judgments, shards)
        judgment["shown_evidence"].pop("sampling_note")
        arm = next(k for k, v in evidence.items() if v is not None)
        judgment["shown_evidence"][arm] = {**evidence[arm], "title": "substitution"}
        with self.assertRaisesRegex(ValueError, "packet mismatch"):
            report.verify_judgments(judgments, shards)

    def test_packet_note_is_bound_when_actions_match(self):
        repo, period = next(iter(report.SNAPSHOTS))
        with self.subTest("matching evidence"):
            case = {"pr": 20, "triage": {"first": 17, "lowest_number_first": 17}}
            _, _, evidence = report.action_packet(repo, period, case)
            self.assertEqual(
                evidence["sampling_note"],
                "The displayed evidence may be identical; judge whether it supports "
                "a distinction, otherwise abstain.",
            )



class LocalizationBoundaryTests(unittest.TestCase):
    def test_earlier_unselected_fix_caps_comments_but_supplies_no_truth(self):
        first = {"pr": 10, "closed": {1}}
        selected = {"pr": 20, "closed": {1}}
        dates = {1: "2026-01-01T00:00:00Z", 10: "2026-01-02T00:00:00Z",
                 20: "2026-01-03T00:00:00Z"}
        paths = {10: {"earlier.py"}, 20: {"selected.py"}}
        with (
            patch.object(localization.evaluate, "_fix_pr_cases", return_value=[first, selected]),
            patch.object(localization.evaluate, "_item_created",
                         side_effect=lambda _conn, _repo, number: dates[number]),
            patch.object(localization.evaluate, "_merged_pr_files",
                         side_effect=lambda _conn, _repo, pr: paths[pr]),
            patch.object(localization.evaluate, "_revised_after", return_value=(False, True)),
            patch.object(localization.evaluate, "_eval_pool", return_value={"selected.py"}),
            patch.object(localization, "_visible_path_counts", return_value=Counter({"selected.py": 1})),
            patch.object(localization, "localize_files", return_value={"files": []}) as localize,
        ):
            result = localization.measure_localization(None, "owner/repo", [selected])
        self.assertEqual(localize.call_args.kwargs["comment_cutoff"], dates[10])
        self.assertEqual(result["targets"][0]["truth_paths"], ["selected.py"])

    def test_path_normalization_matches_shipped_single_separator_replacement(self):
        self.assertEqual(localization._repo_path(r"dir\\file.py"), "dir//file.py")
        self.assertIsNone(localization._repo_path(r"C:\Users\file.py"))
        self.assertIsNone(localization._repo_path("dir/../file.py"))
