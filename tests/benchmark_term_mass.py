"""Benchmark exact lexical overlap against precomputed item term masses.

Runs offline against one read-only SQLite snapshot. This measures the lexical
arithmetic with an optional full similar comparison. Lexical trials use a
primed IDF memo. Priming and candidate mass construction are reported separately.
"""
import argparse
import inspect
import json
import math
from pathlib import Path
import statistics
import sys
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from zaxbygraph import derive
from benchmark_snapshot_reuse import readonly_snapshot
from benchmark_brief_disk_cache import file_sha256


def elapsed(fn):
    start = time.perf_counter()
    value = fn()
    return (time.perf_counter() - start) * 1000, value


def summarise(samples):
    ordered = sorted(samples)
    return {
        "p50_ms": statistics.median(ordered),
        "p95_ms": ordered[math.ceil(0.95 * len(ordered)) - 1],
        "samples_ms": samples,
    }


def baseline(a, b, ctx):
    shared = a.tokens & b.tokens
    union = a.tokens | b.tokens
    if not shared or not union:
        return 0.0
    numerator = sum(derive._term_idf(term, ctx) for term in shared)
    denominator = sum(derive._term_idf(term, ctx) for term in union)
    return numerator / denominator if denominator else 0.0


def with_mass(a, b, ctx, mass):
    shared = a.tokens & b.tokens
    if not shared:
        return 0.0
    numerator = sum(derive._term_idf(term, ctx) for term in shared)
    denominator = mass[a.number] + mass[b.number] - numerator
    return numerator / denominator if denominator else 0.0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--snapshot-sha256", type=str.lower, required=True)
    parser.add_argument("--repeat", type=int, choices=range(3, 101), default=5)
    parser.add_argument("--full-similar", action="store_true",
                        help="also benchmark the actual similar entry point")
    parser.add_argument("numbers", type=int, nargs="+",
                        help="target items compared with every other item")
    args = parser.parse_args()
    args.db = args.db.resolve()
    if file_sha256(args.db) != args.snapshot_sha256:
        parser.error("snapshot SHA-256 mismatch")
    with readonly_snapshot(args.db) as conn:
        caps = derive._Capabilities(conn)
        context_ms, ctx = elapsed(lambda: derive.build_context(conn, args.repo, caps))
        items = ctx["items"]
        missing = [number for number in args.numbers if number not in items]
        if missing:
            parser.error(f"target items absent from snapshot: {missing}")
        pairs = [(items[number], item) for number in args.numbers
                 for item in items.values() if item.number != number]
        if not pairs:
            parser.error("snapshot has no comparison pairs")

        # Prime the shipped IDF memo once, simulating repeated scoring on a
        # shared context. Candidate build includes its own per-item mass sum.
        def prime_idf():
            for item in items.values():
                for term in item.tokens:
                    derive._term_idf(term, ctx)

        idf_prime_ms, _ = elapsed(prime_idf)
        build_samples = []
        base_samples = []
        candidate_samples = []
        raw_mismatches = rounded_mismatches = 0
        max_abs = 0.0
        for iteration in range(args.repeat):
            build_ms, mass = elapsed(lambda: {
                item.number: sum(derive._term_idf(term, ctx) for term in item.tokens)
                for item in items.values()
            })
            build_samples.append(build_ms)
            arms = ("stock", "precomputed") if iteration % 2 == 0 else ("precomputed", "stock")
            scores = {}
            for arm in arms:
                if arm == "stock":
                    duration, scores[arm] = elapsed(
                        lambda: [baseline(a, b, ctx) for a, b in pairs]
                    )
                    base_samples.append(duration)
                else:
                    duration, scores[arm] = elapsed(
                        lambda: [with_mass(a, b, ctx, mass) for a, b in pairs]
                    )
                    candidate_samples.append(duration)
            for original, candidate in zip(scores["stock"], scores["precomputed"]):
                raw_mismatches += original != candidate
                rounded_mismatches += round(original, 6) != round(candidate, 6)
                max_abs = max(max_abs, abs(original - candidate))

        full_similar = None
        if args.full_similar:
            source = inspect.getsource(derive.pair_components)
            shipped = "union_idf = sum(_term_idf(t, ctx) for t in union_terms_set)"
            replacement = (
                "union_idf = (_BENCHMARK_MASS[a.number] + "
                "_BENCHMARK_MASS[b.number] - shared_idf)"
            )
            if source.count(shipped) != 1:
                raise RuntimeError("the shipped lexical expression changed")
            namespace = dict(derive.__dict__)
            namespace["_BENCHMARK_MASS"] = mass
            exec(compile(source.replace(shipped, replacement),
                         "benchmark_pair_components", "exec"), namespace)
            candidate_pair = namespace["pair_components"]
            full_stock = []
            full_candidate = []
            complete_mismatches = 0
            rank_mismatches = 0
            examples = []
            for iteration in range(args.repeat):
                arms = ("stock", "precomputed") if iteration % 2 == 0 else ("precomputed", "stock")
                payloads = {}
                for arm in arms:
                    fn = derive.pair_components if arm == "stock" else candidate_pair
                    with patch.object(derive, "pair_components", fn):
                        duration, payloads[arm] = elapsed(lambda: [
                            derive.similar(conn, args.repo, number, limit=20)
                            for number in args.numbers
                        ])
                    (full_stock if arm == "stock" else full_candidate).append(duration)
                for number, original, candidate in zip(
                    args.numbers, payloads["stock"], payloads["precomputed"]
                ):
                    if original != candidate:
                        complete_mismatches += 1
                        if len(examples) < 3:
                            examples.append(number)
                    original_rows = original.get("candidates", [])
                    candidate_rows = candidate.get("candidates", [])
                    if [row["number"] for row in original_rows] != [
                        row["number"] for row in candidate_rows
                    ]:
                        rank_mismatches += 1
            full_similar = {
                "stock": summarise(full_stock),
                "precomputed": summarise(full_candidate),
                "payload_mismatches": complete_mismatches,
                "rank_order_mismatches": rank_mismatches,
                "example_target_numbers": examples,
                "mass_build_included_in_latency": False,
            }

        output = {
            "repo": args.repo,
            "db": str(args.db),
            "snapshot_sha256": args.snapshot_sha256,
            "targets": args.numbers,
            "items": len(items),
            "pairs_per_repeat": len(pairs),
            "repeat": args.repeat,
            "context_build_ms": context_ms,
            "idf_prime_ms": idf_prime_ms,
            "mass_build": summarise(build_samples),
            "stock_lexical": summarise(base_samples),
            "precomputed_lexical": summarise(candidate_samples),
            "raw_score_mismatches": raw_mismatches,
            "six_decimal_score_mismatches": rounded_mismatches,
            "max_absolute_score_difference": max_abs,
            "full_similar": full_similar,
            "scope": "read-only in-process arithmetic and optional similar; excludes process startup",
        }
    if file_sha256(args.db) != args.snapshot_sha256:
        parser.error("snapshot SHA-256 changed during benchmark")
    print(json.dumps(output, indent=2))


if __name__ == "__main__":
    main()
