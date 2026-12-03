"""Measure paired CLI decision and full briefs against a frozen local store."""

import argparse
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import statistics
import sys
import time


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--repeat", type=int, choices=range(2, 11), default=3)
    parser.add_argument("numbers", type=int, nargs="+")
    args = parser.parse_args()
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from zaxbygraph.cli import main as run_cli

    results = []
    for number in args.numbers:
        samples = {"full": [], "decision": []}
        for index in range(args.repeat):
            for view in tuple(samples)[:: 1 if index % 2 == 0 else -1]:
                started = time.perf_counter()
                output = io.StringIO()
                errors = io.StringIO()
                with redirect_stdout(output), redirect_stderr(errors):
                    code = run_cli([
                        "brief", str(number),
                        "--db", str(args.db.resolve()), "--repo", args.repo,
                        "--view", view, "--format", "compact",
                    ])
                elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
                if code:
                    raise RuntimeError(f"brief #{number} ({view}) failed: {errors.getvalue()}")
                payload = output.getvalue()
                envelope = json.loads(payload)
                data = envelope["data"]
                samples[view].append({
                    "bytes": len(payload.encode("utf-8")),
                    "estimated_tokens": len(payload) // 4,
                    "latency_ms": elapsed_ms,
                    "gates": data["features"]["gates"] if view == "full" else data["gates"],
                    "complete": envelope["freshness"]["complete"],
                })
        results.append({
            "number": number,
            "views": {
                view: {
                    **runs[0],
                    "median_repeat_latency_ms": statistics.median(
                        run["latency_ms"] for run in runs[1:]
                    ),
                    "samples": len(runs),
                }
                for view, runs in samples.items()
            },
        })
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
