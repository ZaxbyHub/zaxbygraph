"""Issue #222. Count data consumed on the indexed route, independent of timing."""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from unittest.mock import patch

from fixtures import REPO, TempDBTest
from triage_cost_fixture import populate
from zaxbygraph import derive


# Data reads measured on 64e0269's indexed scoring path, never on the
# exhaustive reference. derive.py is unchanged at the review base 20295e9.
# 50 issues x 480 merged candidates = 24,000 pairs. Each side has 148
# terms. Intersection plus union visits 296, then sorting shared evidence
# reads another 91 (148 for a match). Each pair scans 481 support rows
# twice since lift is exactly one. Include index setup and bundle work.
BASE_READS = {
    "triage": {"terms": 9_290_850, "rows": 23_088_960, "pairs": 24_000},
    "bundle": {"terms": 9_764_925, "rows": 24_269_825, "pairs": 25_225},
}


@contextmanager
def measured_reads():
    """Meter actual weight lookups, support rows and lexical intersections.

    The meter wraps the data, so inlining a function or replacing a scan
    with a table lookup cannot make all the reads disappear.
    """
    counts = Counter()
    build = derive.build_context
    couple = derive._coupling_index
    index = derive._anchor_index

    class Values(dict):
        def __init__(self, name, values=()):
            super().__init__(values)
            self.name = name

        def get(self, key, default=None):
            counts[self.name] += 1
            return super().get(key, default)

        def __getitem__(self, key):
            counts[self.name] += 1
            return super().__getitem__(key)

    class Rows(list):
        def __iter__(self):
            for row in super().__iter__():
                counts["rows"] += 1
                yield row

        def __getitem__(self, key):
            data = super().__getitem__(key)
            counts["rows"] += len(data) if isinstance(key, slice) else 1
            return data

    class Terms(set):
        def __and__(self, other):
            counts["pairs"] += 1
            return super().__and__(other)

    def counted_build(*args, **kwargs):
        ctx = build(*args, **kwargs)
        ctx["_term_idf_cache"] = Values("terms", ctx.get("_term_idf_cache", {}))
        for item in ctx["items"].values():
            if item.kind == "issue" and item.number <= 60:
                item.tokens = Terms(item.tokens)
        return ctx

    def counted_coupling(*args, **kwargs):
        rows, support, population = couple(*args, **kwargs)
        return {a: Rows(row) for a, row in rows.items()}, support, population

    def counted_index(ctx):
        result = index(ctx)
        # Count direct pair probes as well as row scans on implementations
        # with a materialized path -> partner -> support lookup.
        lookup = result.get("support_lookup")
        if lookup and not isinstance(next(iter(lookup.values())), Values):
            result["support_lookup"] = {k: Values("rows", v) for k, v in lookup.items()}
        return result

    with patch.object(derive, "build_context", counted_build), \
            patch.object(derive, "_coupling_index", counted_coupling), \
            patch.object(derive, "_anchor_index", counted_index):
        yield counts


class LargeStoreCostTests(TempDBTest):
    def test_large_store_reads(self):
        winners = populate(self.conn)
        self.assertEqual(self.count("SELECT count(*) FROM items"), 4000)
        self.assertEqual(self.count(
            "SELECT count(*) FROM items WHERE state='open' AND kind='issue'"
        ), 60)
        for name in ("triage", "bundle"):
            with self.subTest(command=name), measured_reads() as reads:
                if name == "triage":
                    result = derive.triage(self.conn, REPO, limit=60, explain=True)
                    ranked = [r for r in result["rows"] if r.get("analog")]
                    self.assertEqual(len(ranked), 50)
                    for row in ranked:
                        self.assertEqual(row["analog"]["number"], winners[row["number"]])
                else:
                    result = derive.bundle(self.conn, REPO, allow_shared_files=True)
                    self.assertTrue(result["bundles"], "the bundle must actually select work")
                print(f"{name} data reads: {dict(reads)}")
                for axis, baseline in BASE_READS[name].items():
                    with self.subTest(metric=axis):
                        self.assertGreater(reads[axis], 0, f"{axis} meter is disconnected")
                        self.assertLessEqual(
                            reads[axis] * 3, baseline,
                            f"{name} {axis} reads exceed one third of the indexed baseline: {reads}",
                        )
