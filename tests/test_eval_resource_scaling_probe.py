"""Measure fixed-sample eval on independent synthetic stores (issue #197).

Run with pytest -s to see the measurements. Each scale uses a fresh Python
process. RSS is reported by the platform helper; POSIX ru_maxrss may carry an
inherited high-water floor, so values are descriptive and are not a
child-isolated allocation measurement.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from benchmark_snapshot_reuse import peak_rss_bytes
from fixtures import FakeGitHubSource, REPO, issue, pr_file, pull, ts
from fixtures_eval import _insert_edge
from zaxbygraph import derive, evaluate
from zaxbygraph.db import connect, init_schema
from zaxbygraph.sync import sync_repo


SCALES = (4, 16, 64)
SAMPLE = 2


def _seed(conn, count):
    source = FakeGitHubSource()

    def add_pull(number, start, path):
        detail = pull(number, merged=True)
        detail["merged_at"] = ts(start + 1)
        source.add_pr(
            issue(number, kind="pr", title=f"Repair {number}",
                  created_at=ts(start), updated_at=ts(start + 1)),
            detail, files=[pr_file("src/shared.py"), pr_file(path)],
        )

    add_pull(1, 1, "src/seed.py")
    for i in range(count):
        source.add_issue(issue(
            10 + i, title=f"Failure {i}", body="See src/shared.py:1:1",
            labels=[{"name": "bug", "color": "ff0000"}],
            created_at=ts(10 + i), updated_at=ts(10 + i),
        ))
        add_pull(1000 + i, 1000 + 2 * i, f"src/fix_{i}.py")
    sync_repo(conn, source, REPO)
    for i in range(count):
        _insert_edge(conn, REPO, 1000 + i, "closes", 10 + i, source="closing_ref")
    conn.commit()


def _measure(conn, count):
    """Count completed calls without keeping references to their arguments."""
    _seed(conn, count)
    observed = {"snapshots": 0, "contexts": 0}

    def count_call(fn, metric):
        def instrumented(*args, **kwargs):
            result = fn(*args, **kwargs)
            observed[metric] += 1
            return result
        return instrumented

    def identities(*args, **kwargs):
        result = original_adapters(*args, **kwargs)
        observed["truth_adapter_cardinalities"] = {
            name: len(identities) for name, identities in result.items()
        }
        return result

    def visibility(db, repo, cases, **kwargs):
        result = original_visibility(db, repo, cases, **kwargs)
        observed["visibility_cases"] = len(cases)
        observed["visibility_population"] = len(kwargs["fix_cases"])
        return result

    original_adapters = evaluate._truth_adapters
    original_visibility = evaluate._visibility_diagnostics
    with (
        patch.object(evaluate, "_truth_adapters", identities),
        patch.object(evaluate, "_visibility_diagnostics", visibility),
        patch.object(evaluate, "prepare_snapshot",
                     count_call(evaluate.prepare_snapshot, "snapshots")),
        patch.object(derive, "build_context", count_call(derive.build_context, "contexts")),
    ):
        report = evaluate.run_eval(conn, REPO, "triage", sample=SAMPLE, pair_replay=True)

    observed.update(
        rss_peak_bytes=peak_rss_bytes(),
        sampled=len(report["sample"]["ids"]),
        population=report["sample"]["population"],
        held_out=len(report["attribution"]["not_replayed"]),
        reported_cutoffs=len(report["visibility"]["case_cutoffs"]),
        exactly_once=report["attribution"]["exactly_once"],
    )
    return observed


def _run_scale(count):
    # Avoid a cumulative process high-water mark across scales.
    with tempfile.TemporaryDirectory() as tmp:
        output = Path(tmp) / "metrics.json"
        source = Path(__file__).resolve().parent.parent / "src"
        env = {**os.environ, "PYTHONPATH": str(source)}
        subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), str(count), str(output)],
            check=True, timeout=120, env=env,
        )
        if not 0 < output.stat().st_size < 4096:
            raise AssertionError("missing or oversized eval measurement")
        return json.loads(output.read_text(encoding="utf-8"))


class EvalResourceScalingProbe(unittest.TestCase):
    def test_fixed_sample(self):
        results = [_run_scale(n) for n in SCALES]
        print("eval_resource_scaling", json.dumps(results, sort_keys=True))
        for n, row in zip(SCALES, results, strict=True):
            with self.subTest(fix_cases=n):
                self.assertEqual(row["population"], n)
                self.assertEqual(row["sampled"], SAMPLE)
                self.assertEqual(row["truth_adapter_cardinalities"]["triage"], n)
                self.assertEqual(
                    set(row["truth_adapter_cardinalities"]),
                    {"triage", "similar", "localize", "bundle"},
                )
                self.assertTrue(all(
                    type(value) is int and value >= 0
                    for value in row["truth_adapter_cardinalities"].values()
                ))
                self.assertEqual(row["held_out"], n - SAMPLE)
                self.assertIs(row["exactly_once"], True)
                self.assertEqual(row["visibility_cases"], SAMPLE)
                self.assertEqual(row["visibility_population"], n)
                self.assertEqual(row["reported_cutoffs"], SAMPLE)
                # Per selected PR: scoring once, two forward and two reverse
                # passes. Each forward pass builds an extra capture context.
                self.assertEqual(row["snapshots"], 5 * SAMPLE)
                self.assertEqual(row["contexts"], 7 * SAMPLE)
                rss = row["rss_peak_bytes"]
                if rss is not None:
                    self.assertIs(type(rss), int)
                    self.assertGreater(rss, 0)
        for adapter in ("triage", "similar", "localize", "bundle"):
            cardinalities = [
                row["truth_adapter_cardinalities"][adapter] for row in results
            ]
            self.assertEqual(cardinalities, sorted(cardinalities), adapter)
        # Fixed sample work may remain flat. RSS is a measured value, not a
        # deterministic allocation budget on different platforms.
        for name in ("visibility_cases", "snapshots", "contexts"):
            observed = [row[name] for row in results]
            self.assertEqual(observed, sorted(observed), name)


if __name__ == "__main__":
    size = int(sys.argv[1])
    if size not in SCALES:
        raise ValueError("unknown probe scale")
    target = Path(sys.argv[2])
    with closing(connect(target.with_suffix(".db"))) as store:
        init_schema(store)
        metrics = _measure(store, size)
    with target.open("x", encoding="utf-8") as stream:
        json.dump(metrics, stream)
