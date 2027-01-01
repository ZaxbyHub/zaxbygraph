"""Adversarial selection controls for the one-result analog search (#222)."""
from __future__ import annotations

import random
from types import SimpleNamespace
from unittest.mock import patch

from fixtures import REPO, TempDBTest
from triage_cost_fixture import populate
from zaxbygraph import derive


def _item(number, paths, text="case", *, merged=True):
    item = derive._ItemData({
        "number": number, "kind": "issue" if number == 1 else "pr",
        "state": "open" if number == 1 else "closed", "title": text, "body": "",
        "author": None, "created_at": None,
        "merged_at": "2025-01-01T00:00:00Z" if merged and number != 1 else None,
    })
    item.paths.update(paths)
    return item


def _context(*items):
    return {
        "items": {item.number: item for item in items},
        "caps": SimpleNamespace(has_milestone=False),
        "hub_share_of_population": {}, "coupling_support": {},
        "coupling_filesupport": {}, "coupling_population": 0,
        "term_df": {}, "item_count": len(items),
    }


class AnalogControlTests(TempDBTest):
    def assert_top(self, ctx, expected, weights=None):
        args = (ctx, weights or derive.load_weights(), 1, 1, frozenset(), False)
        reference = derive._rank_candidates_reference(*args, merged_prs_only=True)
        actual = derive._rank_candidates(*args, merged_prs_only=True)
        self.assertEqual([row["number"] for row in reference], expected)
        self.assertEqual(actual, reference)
        return actual

    def test_only_an_anchored_merged_pr_can_set_the_incumbent(self):
        # #2 shares only one of three files, below the direct anchor floor.
        # It has a much higher title and lexical score. #4 is unmerged.
        ctx = _context(
            _item(1, {"a", "b", "c"}), _item(2, {"a", "d", "e"}),
            _item(3, {"a", "b", "f"}, "other"),
            _item(4, {"a", "b", "c"}, merged=False),
        )
        weights = dict(derive.load_weights(), lexical=100.0, title=70.0)
        self.assert_top(ctx, [3], weights)
        ctx["items"][3].paths.clear()
        ctx.pop("_anchor_index", None)
        self.assert_top(ctx, [], weights)

    def test_cochange_only_anchor_respects_lift_and_hub_support(self):
        for hub, support, population, expected in (
            (False, 1, 10, [2]), (False, 1, 4, []),
            (True, 1, 10, []), (True, 2, 10, [2]),
        ):
            with self.subTest(hub=hub, support=support, population=population):
                ctx = _context(_item(1, {"x"}), _item(2, {"y"}))
                ctx.update(
                    coupling_support={"x": [("y", support / 2, support)],
                                      "y": [("x", support / 2, support)]},
                    coupling_filesupport={"x": 2, "y": 2},
                    coupling_population=population,
                    hub_share_of_population={"x": 0.9 if hub else 0.1},
                )
                result = self.assert_top(ctx, expected)
                if result:
                    self.assertEqual(result[0]["anchor"], "cochange")

    def test_extreme_and_zero_weights_keep_the_exact_tie_rule(self):
        ctx = _context(_item(1, {"x"}), _item(3, {"x"}, "other"), _item(2, {"x"}))
        ctx["items"][1].signatures.add(("ValueError", "line"))
        ctx["items"][3].signatures.add(("ValueError", "line"))
        weights = derive.load_weights()
        weights.update(dict.fromkeys(derive.DEFAULT_WEIGHTS, 0.0))
        self.assert_top(ctx, [2], weights)
        weights.update(signature=1e9, lexical=1e9)
        self.assert_top(ctx, [2], weights)
        weights["signature"] = 1e9
        weights["lexical"] = 1e-15
        self.assert_top(ctx, [3], weights)

    def test_unsupported_analog_inputs_use_reference_route(self):
        ctx = _context(_item(1, {"x"}), _item(2, {"y"}))
        ctx.update(
            coupling_support={
                "x": [("y", 0.5, 1)], "y": [("x", 0.5, 1)],
            },
            coupling_filesupport={"x": 2, "y": 2},
            coupling_population=10,
            hub_share_of_population={"x": 0.1},
        )
        weights = derive.load_weights()
        cases = (
            ("scoped", weights, frozenset(), True, []),
            ("suppressed", weights, frozenset({"cochange"}), False, []),
            ("weight", dict(weights, lexical=-1.0), frozenset(), False, [2]),
        )

        for name, case_weights, suppressed, scoped, expected in cases:
            args = (ctx, case_weights, 1, 1, suppressed, scoped, True)
            reference = derive._rank_candidates_reference(*args)
            with self.subTest(case=name):
                with patch.object(
                    derive, "_best_merged_pr",
                    side_effect=AssertionError("ineligible input used the analog fast path"),
                ) as fast_path:
                    actual = derive._rank_candidates(*args)
                fast_path.assert_not_called()
                self.assertEqual(actual, reference)
                self.assertEqual([row["number"] for row in actual], expected)

    def test_lexical_bound_allows_sum_roundoff(self):
        # The lexical allowance must cover more than the outer-score guard.
        # Use many tokens and a lower weight so removing the lexical allowance
        # makes the bound round to the incumbent and prune the true winner.
        ctx = _context(_item(1, {"x"}), _item(2, {"x"}), _item(3, {"x"}))
        for item in ctx["items"].values():
            item.tokens.clear()
            item.tokens.update(f"item{item.number}-term{index}" for index in range(200))
        weights = derive.load_weights()
        weights.update(dict.fromkeys(derive.DEFAULT_WEIGHTS, 0.0))
        weights["lexical"] = 1e6

        def roundoff(a, b, _ctx):
            return (1.0 if b.number == 2 else 1.0 + 6e-13), {"case"}

        with patch.object(derive, "_lexical_score", roundoff):
            result = derive._rank_candidates(
                ctx, weights, 1, 1, frozenset(), False, merged_prs_only=True,
            )
        self.assertEqual(result[0]["number"], 3)
        self.assertGreater(result[0]["total_score"], 1e6)

    def test_mixed_populations_match_the_exhaustive_winner(self):
        # Cover both branches of the partner lookup, variable file masses,
        # empty tokens, asymmetric path sets and multiple eligible anchors.
        rng = random.Random(222)
        paths = [f"area{i % 4}/file{i}.py" for i in range(12)]
        terms = ["component", "retry", "unavailable", "timeout", "trace", "socket"]
        for case in range(24):
            items = []
            for n in range(1, 13):
                text = " ".join(rng.sample(terms, rng.randrange(7)))
                item = _item(n, rng.sample(paths, rng.randrange(7)), text, merged=n % 5 != 0)
                item.neighbors.update(rng.sample(range(20, 28), rng.randrange(3)))
                if n % 3 == 1:
                    item.signatures.add(("BadInput", "invalid argument"))
                items.append(item)
            ctx = _context(*items)
            # Two deliberately busy connector paths, all remaining rows sparse.
            for path in paths:
                ctx["coupling_filesupport"][path] = 10
                ctx["hub_share_of_population"][path] = rng.choice((0.2, 0.6))
            ctx["coupling_population"] = 80
            for i, fa in enumerate(paths):
                for fb in paths[i + 1:]:
                    if i > 1 and rng.random() > 0.15:
                        continue
                    count = rng.randrange(1, 6)
                    for x, y in ((fa, fb), (fb, fa)):
                        ctx["coupling_support"].setdefault(x, []).append((y, count / 10, count))
            weights = derive.load_weights()
            for signal in derive.DEFAULT_WEIGHTS:
                weights[signal] = rng.choice((0.0, 1e-7, 0.25, 1.0, 2.5, 1e9))
            args = (ctx, weights, 1, 1, frozenset(), False, True)
            with self.subTest(case=case):
                self.assertEqual(
                    derive._rank_candidates(*args),
                    derive._rank_candidates_reference(*args),
                )

    def test_brief_outside_stage_two_still_finds_the_reference_analog(self):
        winners = populate(self.conn, total=160, opened=54, merged=67)
        rows = derive.triage(self.conn, REPO, limit=54, explain=True)["rows"]
        outside = [r for r in rows if r.get("analog") is None]
        self.assertEqual(len(outside), 4)
        number = outside[-1]["number"]
        expected, _ = derive._analog_for(self.conn, REPO, number, set(), route="reference")
        self.assertEqual(expected["number"], winners[number])
        brief = derive.brief(self.conn, REPO, number, budget_tokens=12_000)
        self.assertEqual(brief["analog"]["number"], expected["number"])
        self.assertEqual(brief["analog"]["anchor"], expected["anchor"])
