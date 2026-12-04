"""Cold-start and standalone read benchmark over frozen zaxbygraph stores.

CLI samples start fresh processes; python -m zaxbygraph --help gives a startup-only baseline. MCP samples call warmed tool
handlers directly (not the stdio transport). Process startup is cold; OS file cache may be warm. Run serially under the host's
bounded-process runner. The benchmark is offline and read-only.
"""
from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import statistics
import sqlite3
import subprocess
import sys
from threading import Event, Thread
import time
from types import SimpleNamespace

from benchmark_brief_disk_cache import file_sha256

_MAX_CAPTURE_BYTES = 2 * 1024 * 1024
_DEFAULT_TIMEOUT_S = 20


def percentile(values: list[float], p: float) -> float:
    ordered = sorted(values)
    return ordered[max(0, math.ceil(p * len(ordered)) - 1)]


def canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def comparable_data(case: str, envelope: dict):
    data = envelope["data"]
    if case == "sql":
        return data["columns"], data["rows"], envelope["truncated"]
    return data


def _read_bounded(pipe, target: bytearray, exceeded: Event, proc: subprocess.Popen) -> None:
    while True:
        chunk = pipe.read(65536)
        if not chunk:
            return
        room = _MAX_CAPTURE_BYTES - len(target)
        if len(chunk) > room:
            if room > 0:
                target.extend(chunk[:room])
            exceeded.set()
            try:
                proc.kill()
            except OSError:
                pass
            return
        target.extend(chunk)


def run_fresh_cli(root: Path, args: list[str], timeout_s: float, *, expect_json: bool = True) -> tuple[dict, float, int]:
    env = os.environ.copy()
    source = str(root / "src")
    env["PYTHONPATH"] = source + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    cmd = [str(Path(sys.executable).resolve()), "-m", "zaxbygraph", *args]
    started = time.perf_counter_ns()
    proc = subprocess.Popen(
        cmd, cwd=str(root), env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    stdout, stderr = bytearray(), bytearray()
    exceeded = Event()
    readers = [
        Thread(target=_read_bounded, args=(proc.stdout, stdout, exceeded, proc), daemon=True),
        Thread(target=_read_bounded, args=(proc.stderr, stderr, exceeded, proc), daemon=True),
    ]
    for reader in readers:
        reader.start()
    timed_out = False
    try:
        proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        proc.kill()
        proc.wait()
    for reader in readers:
        reader.join(timeout=2)
    elapsed_ms = (time.perf_counter_ns() - started) / 1_000_000
    if any(reader.is_alive() for reader in readers):
        raise RuntimeError("CLI output reader did not stop after process exit")
    if timed_out:
        raise RuntimeError(f"CLI timed out after {timeout_s:g}s: {args[0]}")
    if exceeded.is_set():
        raise RuntimeError(f"CLI output exceeded {_MAX_CAPTURE_BYTES} bytes per stream: {args[0]}")
    if proc.returncode != 0:
        detail = stderr.decode("utf-8", "replace")[:1000]
        raise RuntimeError(f"CLI exited {proc.returncode}: {detail}")
    if not expect_json:
        return {"ok": True, "data": stdout.decode("utf-8", "replace")}, elapsed_ms, len(stdout)
    try:
        envelope = json.loads(stdout)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"CLI returned invalid JSON for {args[0]}") from exc
    if not isinstance(envelope, dict) or envelope.get("ok") is not True:
        raise RuntimeError(f"CLI returned a non-success envelope for {args[0]}")
    return envelope, elapsed_ms, len(stdout)



def make_cases(repo: str, db: Path, numbers: list[int]) -> tuple[dict, list[str]]:
    sql = "SELECT COUNT(*) AS item_count FROM items WHERE repo = '" + repo.replace("'", "''") + "'"
    common = ["--repo", repo, "--db", str(db.resolve()), "--format", "json"]
    definitions = {}
    for number in numbers:
        definitions[f"item/{number}"] = (["item", str(number)], "get_item", {"number": number})
        definitions[f"related/{number}"] = (["related", str(number)], "related", {"number": number})
        definitions[f"similar/{number}"] = (["similar", str(number)], "similar_items", {"number": number})
    definitions["status"] = (["status"], "graph_status", {})
    definitions["sql"] = (["sql", sql, "--rows", "array"], "sql", {"statement": sql})
    return definitions, common


def readonly_inventory(path: Path, repo: str, numbers: list[int]) -> dict:
    from zaxbygraph.db import _readonly_uri

    uri = _readonly_uri(path.resolve())
    conn = sqlite3.connect(uri, uri=True)
    try:
        conn.execute("PRAGMA query_only = ON")
        conn.execute("BEGIN")
        item_count = conn.execute("SELECT count(*) FROM items WHERE repo = ?", (repo,)).fetchone()[0]
        available = {
            row[0] for row in conn.execute(
                "SELECT number FROM items WHERE repo = ? AND number IN ("
                + ",".join("?" for _ in numbers) + ")",
                (repo, *numbers),
            )
        }
        missing = sorted(set(numbers) - available)
        if missing:
            raise ValueError(f"{path}: requested items missing from {repo}: {missing}")
        return {"item_count": item_count, "verified_numbers": numbers}
    finally:
        if conn.in_transaction:
            conn.rollback()
        conn.close()


def run_mcp(handler_name: str, arguments: dict, ctx) -> dict:
    from zaxbygraph import mcp_server
    handler = getattr(mcp_server, "_tool_" + handler_name)
    result = handler(arguments, ctx)
    if not isinstance(result, dict) or result.get("ok") is not True:
        raise RuntimeError(f"MCP handler {handler_name} returned failure")
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--small-db", type=Path, required=True)
    parser.add_argument("--small-sha256", type=str.lower, required=True)
    parser.add_argument("--small-repo", required=True)
    parser.add_argument("--small-numbers", required=True, help="comma-separated available item numbers")
    parser.add_argument("--large-db", type=Path, required=True)
    parser.add_argument("--large-sha256", type=str.lower, required=True)
    parser.add_argument("--large-repo", required=True)
    parser.add_argument("--large-numbers", required=True, help="comma-separated available item numbers")
    parser.add_argument("--repeat", type=int, choices=range(3, 6), default=3)
    parser.add_argument("--timeout", type=float, choices=[5.0, 10.0, 20.0, 30.0, 60.0], default=_DEFAULT_TIMEOUT_S)
    args = parser.parse_args()

    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root / "src"))
    args.small_db = args.small_db.resolve()
    args.large_db = args.large_db.resolve()
    fixture_digests = {"small": args.small_sha256, "large": args.large_sha256}
    cases = []
    snapshots = {}
    for label, db, repo, raw_numbers in (
        ("small", args.small_db, args.small_repo, args.small_numbers),
        ("large", args.large_db, args.large_repo, args.large_numbers),
    ):
        try:
            numbers = [int(part) for part in raw_numbers.split(",") if part]
        except ValueError:
            parser.error(f"{label}-numbers must be comma-separated integers")
        if not numbers or any(n < 1 for n in numbers):
            parser.error(f"{label}-numbers must contain positive item numbers")
        definitions, common = make_cases(repo, db, numbers)
        if not db.is_file() or file_sha256(db) != fixture_digests[label]:
            parser.error(f"{label} snapshot missing or SHA-256 mismatch")
        snapshots[label] = {
            **readonly_inventory(db, repo, numbers),
            "snapshot_sha256": fixture_digests[label],
        }
        cases.append((label, db, repo, definitions, common))

    startup_ms = []
    startup_bytes = []
    for _ in range(args.repeat):
        _, elapsed, size = run_fresh_cli(root, ["--help"], args.timeout, expect_json=False)
        startup_ms.append(elapsed)
        startup_bytes.append(size)
    arms = {}
    output_sizes = {}
    parity = {}
    freshness_noop = {}
    for label, db, repo, definitions, common in cases:
        ctx = SimpleNamespace(
            default_repo=repo, default_db=str(db.resolve()), root=root,
            modern=True, roots_declared=False, stale_after_s=2**63 - 1,
            sync_runner=lambda *_a, **_k: (_ for _ in ()).throw(
                AssertionError("fresh-threshold read must not start a sync")
            ),
        )
        for name, (cli_args, tool_name, tool_args) in definitions.items():
            argv = [*cli_args, *common]
            # Warm imports and connections before the handler timing arms.
            warm = run_mcp(tool_name, tool_args, ctx)
            freshness = warm.get("freshness") or {}
            if freshness.get("refreshing") or freshness.get("refresh_failed"):
                raise RuntimeError(f"{label}/{name}: fresh-threshold no-op failed: {freshness}")
            age_s = freshness.get("age_s")
            if age_s is not None and age_s > ctx.stale_after_s:
                raise RuntimeError(f"{label}/{name}: fixture exceeded no-op freshness threshold: {age_s}")
            freshness_noop[f"{label}/{name}"] = {
                "threshold_s": ctx.stale_after_s, "age_s": age_s, "no_refresh": True,
            }
            baseline, _, _ = run_fresh_cli(root, argv, args.timeout)
            if canonical(comparable_data(name, baseline)) != canonical(comparable_data(name, warm)):
                raise RuntimeError(f"{label}/{name}: CLI/MCP data parity failed")
            parity[f"{label}/{name}"] = True
            results = {"fresh_cli": [], "warm_mcp_handler": []}
            sizes = {"fresh_cli": [], "warm_mcp_handler": []}
            for sample_index in range(args.repeat):
                sample = {}
                order = ("fresh_cli", "warm_mcp_handler")
                if sample_index % 2:
                    order = order[::-1]
                for arm in order:
                    if arm == "fresh_cli":
                        sample[arm] = run_fresh_cli(root, argv, args.timeout)
                    else:
                        started = time.perf_counter_ns()
                        envelope = run_mcp(tool_name, tool_args, ctx)
                        elapsed = (time.perf_counter_ns() - started) / 1_000_000
                        sample[arm] = (envelope, elapsed, len(canonical(envelope).encode("utf-8")))
                cli_env, cli_ms, cli_bytes = sample["fresh_cli"]
                mcp_env, mcp_ms, mcp_bytes = sample["warm_mcp_handler"]
                if canonical(comparable_data(name, cli_env)) != canonical(comparable_data(name, mcp_env)):
                    raise RuntimeError(f"{label}/{name}: output changed or parity failed")
                results["fresh_cli"].append(cli_ms)
                results["warm_mcp_handler"].append(mcp_ms)
                sizes["fresh_cli"].append(cli_bytes)
                sizes["warm_mcp_handler"].append(mcp_bytes)
            arms[f"{label}/{name}"] = {
                arm: {
                    "p50_ms": round(statistics.median(samples), 3),
                    "p95_ms": round(percentile(samples, 0.95), 3),
                    "samples_ms": [round(x, 3) for x in samples],
                }
                for arm, samples in results.items()
            }
            output_sizes[f"{label}/{name}"] = {
                arm: {"median_bytes": int(statistics.median(values)), "samples": values}
                for arm, values in sizes.items()
            }

    report = {
        "benchmark": "standalone_read_cold_start",
        "read_only": True,
        "repeat": args.repeat,
        "sample_caveat": "nearest-rank p95; 3-5 trials are directional, not stable tail estimates",
        "small": {"db": str(args.small_db.resolve()), "repo": args.small_repo, **snapshots["small"]},
        "large": {"db": str(args.large_db.resolve()), "repo": args.large_repo, **snapshots["large"]},
        "startup_only": {"command": "python -m zaxbygraph --help", "p50_ms": round(statistics.median(startup_ms), 3), "p95_ms": round(percentile(startup_ms, 0.95), 3), "samples_ms": [round(x, 3) for x in startup_ms], "output_bytes_median": int(statistics.median(startup_bytes))},
        "parity": parity,
        "fresh_threshold_noop": freshness_noop,
        "sql_representation": "CLI sql defaults to object rows while MCP sql returns positional row arrays; CLI is invoked with --rows array so parity compares the same columns and positional row values. Envelope identity/freshness metadata and encoded sizes remain distinct; parity compares data payloads.",
        "surface_note": "fresh_cli starts a new Python process per sample; warm_mcp_handler excludes stdio transport and process startup. CLI byte counts are stdout JSON; MCP byte counts are canonical envelope JSON.",
        "output_bytes": output_sizes,
        "arms": arms,
    }
    for label, db in (("small", args.small_db), ("large", args.large_db)):
        if file_sha256(db) != fixture_digests[label]:
            parser.error(f"{label} snapshot SHA-256 changed during benchmark")
    print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
