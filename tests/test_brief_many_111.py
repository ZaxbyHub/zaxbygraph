"""Snapshot-scoped brief reuse regression coverage for issue #111."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fixtures import REPO
import test_triage_bundle as triage_fixtures
from zaxbygraph import derive
from zaxbygraph.db import connect, init_schema


class BriefManySnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        original_cwd = os.getcwd()
        os.chdir(self.temp.name)
        self.addCleanup(os.chdir, original_cwd)
        self.path = Path(self.temp.name) / "batch.db"
        self.conn = connect(self.path)
        self.addCleanup(self.conn.close)
        init_schema(self.conn)
        triage_fixtures.BriefTests._build(self.conn)

    def test_reuses_context_and_preserves_packets_and_order(self):
        expected = [derive.brief(self.conn, REPO, n) for n in (702, 701, 702)]
        with patch.object(derive, "build_context", wraps=derive.build_context) as build:
            with patch.object(derive, "_coupling_index", wraps=derive._coupling_index) as coupling:
                actual = derive.brief_many(self.conn, REPO, [702, 701, 702])
        self.assertEqual(actual, expected)
        self.assertEqual(build.call_count, 1)
        self.assertEqual(coupling.call_count, 1)
        self.assertFalse(self.conn.in_transaction)

    def test_caller_transaction_remains_open_and_failure_preserves_it(self):
        self.conn.execute("BEGIN")
        with self.assertRaises(LookupError):
            derive.brief_many(self.conn, REPO, [701, 999999])
        self.assertTrue(self.conn.in_transaction)
        self.conn.rollback()

    def test_owned_transaction_closes_on_failure_and_never_reuses_after_mutation(self):
        with self.assertRaises(LookupError):
            derive.brief_many(self.conn, REPO, [701, 999999])
        self.assertFalse(self.conn.in_transaction)
        first = derive.brief_many(self.conn, REPO, [702])[0]
        self.conn.execute("UPDATE items SET title = ? WHERE repo = ? AND number = 702",
                          ("Bold issue", REPO))
        self.conn.commit()
        second = derive.brief_many(self.conn, REPO, [702])[0]
        self.assertNotEqual(first, second)
        self.assertEqual(second, derive.brief(self.conn, REPO, 702))

    def test_next_batch_reads_evidence_only_changes(self):
        before = derive.brief_many(self.conn, REPO, [701], budget_tokens=4000)[0]
        self.conn.execute(
            "UPDATE comments SET body = replace(body, 'TRUSTMARKC', 'BACKFILLXX')"
            " WHERE repo = ? AND number = 701",
            (REPO,),
        )
        self.conn.commit()
        after = derive.brief_many(self.conn, REPO, [701], budget_tokens=4000)[0]
        self.assertNotEqual(before, after)
        self.assertEqual(after, derive.brief(self.conn, REPO, 701, budget_tokens=4000))

    def test_concurrent_update_does_not_change_the_active_batch(self):
        original = derive.build_context
        writer = connect(self.path)
        self.addCleanup(writer.close)

        def build_then_update(*args, **kwargs):
            context = original(*args, **kwargs)
            writer.execute(
                "UPDATE items SET title = ? WHERE repo = ? AND number = 702",
                ("Edited while reading", REPO),
            )
            writer.commit()
            return context

        with patch.object(derive, "build_context", side_effect=build_then_update):
            batch = derive.brief_many(self.conn, REPO, [701, 702])
        after = derive.brief(self.conn, REPO, 702)
        self.assertNotEqual(batch[1], after)
        self.assertEqual(after, derive.brief_many(self.conn, REPO, [702])[0])

    def test_view_and_weight_options_match_individual_packets(self):
        weights = dict(derive.DEFAULT_WEIGHTS)
        for view in ("full", "decision"):
            with self.subTest(view=view):
                kwargs = dict(view=view, budget_tokens=1800, weights=weights)
                actual = derive.brief_many(self.conn, REPO, [701, 702], **kwargs)
                expected = [derive.brief(self.conn, REPO, n, **kwargs) for n in (701, 702)]
                self.assertEqual(actual, expected)

    def test_effective_config_is_loaded_once_per_batch(self):
        with patch.object(derive, "load_triage_config", wraps=derive.load_triage_config) as triage:
            with patch.object(derive._claims, "load_claims_config",
                              wraps=derive._claims.load_claims_config) as claims:
                with patch.object(derive, "load_weights", wraps=derive.load_weights) as weights:
                    derive.brief_many(self.conn, REPO, [701, 702])
        self.assertEqual(triage.call_count, 1)
        self.assertEqual(claims.call_count, 1)
        self.assertEqual(weights.call_count, 1)

    def test_packet_config_maps_do_not_alias_other_packets(self):
        first, second = derive.brief_many(self.conn, REPO, [701, 702])
        self.assertIsNot(first["weights"]["labels"], second["weights"]["labels"])
        first["weights"]["labels"]["changed"] = 1.0
        self.assertNotIn("changed", second["weights"]["labels"])
        for key in ("test_globs", "tracking_labels"):
            with self.subTest(key=key):
                self.assertIsNot(first["weights"][key], second["weights"][key])
                before = list(second["weights"][key])
                first["weights"][key].append("changed")
                self.assertEqual(second["weights"][key], before)

    def test_empty_and_oversize_requests_are_rejected(self):
        for numbers in ([], list(range(1, 12))):
            with self.subTest(numbers=numbers), self.assertRaises(ValueError):
                derive.brief_many(self.conn, REPO, numbers)


if __name__ == "__main__":
    unittest.main()
