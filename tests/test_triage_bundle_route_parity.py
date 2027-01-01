"""Issue #222. Full public payload parity, including rounded top-one ties."""
from __future__ import annotations

from unittest.mock import patch

from fixtures import REPO, TempDBTest
from triage_cost_fixture import HUB, populate
from zaxbygraph import derive


class SelectionRouteParityTests(TempDBTest):
    def test_long_text_triage_and_bundle_match_the_exhaustive_route(self):
        winners = populate(self.conn, total=240, opened=24, merged=120)
        compute = derive._triage_compute

        def exhaustive(*args, **kwargs):
            # bundle has no public route switch. Keep its public entry point and
            # all downstream logic, changing only its triage scoring route.
            kwargs["route"] = "reference"
            return compute(*args, **kwargs)

        for adjustments in ({}, {"lexical": 7.25, "signature": 0, "cochange": 0.125}):
            weights = {**derive.load_weights(), **adjustments}
            options = {"limit": 30, "explain": True, "weights": weights}
            control = derive.triage(self.conn, REPO, route="reference", **options)
            self.assertEqual(len(control["rows"]), 24)
            for row in control["rows"]:
                self.assertEqual(row["analog"]["number"], winners[row["number"]])
            actual = derive.triage(self.conn, REPO, **options)
            self.assertEqual(actual, control, "optimized triage differs from exhaustive ranking")

            bundles = {"weights": weights, "allow_shared_files": True, "with_briefs": True}
            with patch.object(derive, "_triage_compute", exhaustive):
                reference = derive.bundle(self.conn, REPO, **bundles)
            self.assertTrue(reference["bundles"])
            self.assertEqual(derive.bundle(self.conn, REPO, **bundles), reference,
                             "optimized bundle differs from exhaustive ranking")

    def test_rounded_tie_prefers_lower_number_even_if_seen_later(self):
        populate(self.conn, total=3, opened=1, merged=2)
        self.conn.execute("DELETE FROM item_path_refs WHERE path != ?", (HUB,))
        self.conn.commit()
        caps = derive._Capabilities(self.conn)
        ctx = derive.build_context(self.conn, REPO, caps)
        rows, supports, population = derive._coupling_index(self.conn, REPO, caps)
        ctx.update(coupling_support=rows, coupling_filesupport=supports,
                   coupling_population=population)
        ctx["items"] = {n: ctx["items"][n] for n in (3, 2, 1)}
        weights = derive.load_weights()
        weights.update(dict.fromkeys(derive.DEFAULT_WEIGHTS, 0.0))
        weights.update(files_direct=1.0, lexical=1e-8)
        ranked = derive._rank_candidates_reference(
            ctx, weights, 1, None, frozenset(), False, merged_prs_only=True,
        )
        self.assertEqual([r["number"] for r in ranked], [2, 3])
        self.assertEqual(ranked[0]["total_score"], ranked[1]["total_score"])
        self.assertGreater(ranked[1]["components"]["lexical"]["score"],
                           ranked[0]["components"]["lexical"]["score"])
        self.assertEqual(
            derive._analog_for(self.conn, REPO, 1, {2}, ctx=ctx, weights=weights),
            ({"number": 2, "anchor": "files_direct"}, 1),
        )
