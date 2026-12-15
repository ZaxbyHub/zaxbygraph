"""Regression probes for paired triage replay fidelity."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fixtures import REPO
from test_eval_pair_replay import _build_store
from zaxbygraph import derive, evaluate
from zaxbygraph.db import connect, init_schema


class ReplayFeedbackTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.conn = connect(Path(self.temp.name) / "replay.db")
        self.addCleanup(self.conn.close)
        init_schema(self.conn)
        _build_store(self.conn)
        self.cases = [{"pr": 21, "created_at": "2027-01-06T00:00:00Z"}]

    def test_replay_detects_divergence_in_evaluated_ungated_page(self):
        original = derive.triage
        calls = []

        def triage(*args, **kwargs):
            out = original(*args, **kwargs)
            calls.append((kwargs["include_gated"], kwargs["route"]))
            # Simulate a page crowded by gated rows. The evaluated ungated
            # page contains a route-dependent row beyond that crowded page.
            out["rows"] = ([{"number": 1, "ranked": False}]
                           if kwargs["include_gated"] else
                           [{"number": 2, "ranked": True,
                             "score": int(kwargs["route"] == "optimized")}])
            return out

        with patch.object(derive, "triage", side_effect=triage):
            with self.assertRaises(evaluate.PairReplayDivergenceError):
                evaluate._paired_route_replay(
                    self.conn, REPO, derive.load_weights(), self.cases, None
                )
        self.assertTrue(any(not gated for gated, _ in calls))

    def test_empty_weights_capture_same_targets_as_defaults(self):
        default = evaluate._paired_route_replay(
            self.conn, REPO, derive.load_weights(), self.cases, None
        )
        empty = evaluate._paired_route_replay(self.conn, REPO, {}, self.cases, None)
        for route in ("reference", "optimized"):
            expected = default["capture_case_targets"][route][0]["eligible_targets"]
            self.assertTrue(expected)
            self.assertEqual(empty["capture_case_targets"][route][0]["eligible_targets"], expected)


if __name__ == "__main__":
    unittest.main()
