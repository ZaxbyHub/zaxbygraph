"""Compare repeated issue briefs with transaction-local batch reuse.

This is an opt-in, offline benchmark over an existing frozen database. It never
opens a writable connection, mutates the store, or calls GitHub. Run it against
both a small and a large store and retain the JSON output with the audit notes.
"""

import argparse
from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
import statistics
import sqlite3
import sys
import time
import tracemalloc
from types import SimpleNamespace
from contextlib import redirect_stderr, redirect_stdout
import io


def percentile(values, p):
    """Nearest-rank percentile, stable for the small fixed sample counts."""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(p * len(ordered)) - 1)]


@contextmanager
def readonly_snapshot(path):
    from zaxbygraph.db import _readonly_uri

    uri = _readonly_uri(Path(path))
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only = ON")
        conn.execute("BEGIN")
        # Pin the snapshot before timing; both arms see the same frozen data.
        conn.execute("SELECT count(*) FROM items").fetchone()
        yield conn
    finally:
        if conn.in_transaction:
            conn.rollback()
        conn.close()


def peak_rss_bytes():
    """Best-effort process peak RSS without a third-party dependency."""
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        counters = Counters()
        counters.cb = ctypes.sizeof(counters)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.GetCurrentProcess.restype = ctypes.c_void_p
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        psapi.GetProcessMemoryInfo.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(Counters), wintypes.DWORD,
        ]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        handle = kernel.GetCurrentProcess()
        ok = psapi.GetProcessMemoryInfo(
            handle, ctypes.byref(counters), counters.cb
        )
        return int(counters.PeakWorkingSetSize) if ok else None
    try:
        import resource

        value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return int(value if os.uname().sysname == "Darwin" else value * 1024)
    except (ImportError, AttributeError, OSError):
        return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--repeat", type=int, choices=range(3, 101), default=3)
    parser.add_argument("--budget-tokens", type=int, default=4000)
    parser.add_argument("--view", choices=("full", "decision"), default="full")
    parser.add_argument("--surfaces", action="store_true",
                        help="also time warm in-process CLI and MCP handler calls")
    parser.add_argument("numbers", type=int, nargs="+", help="2-10 open issue numbers")
    args = parser.parse_args()
    if not 2 <= len(args.numbers) <= 10:
        parser.error("provide 2 through 10 issue numbers")

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from zaxbygraph.derive import brief, brief_many

    if args.surfaces:
        from zaxbygraph.cli import main as run_cli
        from zaxbygraph import mcp_server

        def cli_packets(batch):
            packets = []
            numbers = [args.numbers[0]] if batch else args.numbers
            for index, number in enumerate(numbers):
                argv = ["brief", str(number), "--db", str(args.db.resolve()),
                        "--repo", args.repo, "--budget-tokens",
                        str(args.budget_tokens), "--view", args.view, "--format", "json"]
                if batch and len(args.numbers) > 1:
                    argv.extend(item for n in args.numbers[1:]
                                for item in ("--also", str(n)))
                output, errors = io.StringIO(), io.StringIO()
                with redirect_stdout(output), redirect_stderr(errors):
                    code = run_cli(argv)
                if code:
                    raise RuntimeError(f"CLI brief failed ({code}): {errors.getvalue()}")
                envelope = json.loads(output.getvalue())
                data = envelope["data"]
                packets.extend(data["briefs"] if batch else [data])
                if batch:
                    break
            return packets

        ctx = SimpleNamespace(
            default_repo=args.repo, default_db=str(args.db.resolve()),
            root=str(Path(__file__).resolve().parents[1]), modern=True,
            roots_declared=False, stale_after_s=10**12,
            sync_runner=lambda *_args, **_kwargs: None,
        )

        def mcp_packets(batch):
            packets = []
            numbers = [args.numbers[0]] if batch else args.numbers
            for number in numbers:
                arguments = {"number": number, "budget_tokens": args.budget_tokens,
                             "view": args.view}
                if batch and len(args.numbers) > 1:
                    arguments["also"] = args.numbers[1:]
                envelope = mcp_server._tool_brief(arguments, ctx)
                data = envelope["data"]
                packets.extend(data["briefs"] if batch else [data])
                if batch:
                    break
            return packets

        surface_functions = {
            "cli_single": lambda: cli_packets(False),
            "cli_batch": lambda: cli_packets(True),
            "mcp_handler_single": lambda: mcp_packets(False),
            "mcp_handler_batch": lambda: mcp_packets(True),
        }

    with readonly_snapshot(args.db) as conn:
        def stock():
            return [brief(conn, args.repo, n, budget_tokens=args.budget_tokens,
                          view=args.view) for n in args.numbers]

        def reused():
            return brief_many(conn, args.repo, args.numbers,
                              budget_tokens=args.budget_tokens, view=args.view)

        # Correctness is a gate, not a timed assertion: compare complete
        # serialized payloads, including metadata and ordering, before samples.
        stock_payload = stock()
        reuse_payload = reused()
        if stock_payload != reuse_payload:
            raise SystemExit("FAIL: repeated and reused brief payloads differ")
        canonical = json.dumps(stock_payload, sort_keys=True, separators=(",", ":"))
        store_counts = {
            "items": conn.execute("SELECT count(*) FROM items WHERE repo = ?",
                                  (args.repo,)).fetchone()[0],
            "open_issues": conn.execute(
                "SELECT count(*) FROM items WHERE repo = ? AND kind = 'issue' AND state = 'open'",
                (args.repo,),
            ).fetchone()[0],
        }

        all_functions = {"stock": stock, "reused": reused}
        if args.surfaces:
            for name, fn in surface_functions.items():
                if fn() != stock_payload:
                    raise SystemExit(f"FAIL: {name} packets differ from stock")
                all_functions[name] = fn
        runs = {name: [] for name in all_functions}
        for i in range(args.repeat):
            names = tuple(all_functions)
            order = names if i % 2 == 0 else names[::-1]
            for arm in order:
                started = time.perf_counter_ns()
                payload = all_functions[arm]()
                elapsed_ms = (time.perf_counter_ns() - started) / 1_000_000
                if json.dumps(payload, sort_keys=True, separators=(",", ":")) != canonical:
                    raise SystemExit(f"FAIL: {arm} output changed during benchmark")
                runs[arm].append(elapsed_ms)

        # Allocation tracing distorts latency, so measure peak Python
        # allocations in one distinct pass after all timing samples.
        alloc_peaks = {name: None for name in all_functions}
        for arm in ("stock", "reused"):
            fn = all_functions[arm]
            tracemalloc.start()
            payload = fn()
            _, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            if json.dumps(payload, sort_keys=True, separators=(",", ":")) != canonical:
                raise SystemExit(f"FAIL: {arm} output changed during memory pass")
            alloc_peaks[arm] = peak

    report = {
        "benchmark": "transaction_local_brief_reuse",
        "db": str(args.db.resolve()),
        "repo": args.repo,
        "numbers": args.numbers,
        "store_counts": store_counts,
        "view": args.view,
        "budget_tokens": args.budget_tokens,
        "repeat": args.repeat,
        "sample_caveat": "small-sample p95 is nearest-rank; increase --repeat for stable tail estimates",
        "read_only": True,
        "output_parity": True,
        "output_bytes": len(canonical.encode("utf-8")),
        "snapshot": "direct API arms share one pinned read-only transaction; CLI/MCP surface calls open their own read transactions",
        "surface_note": ("CLI calls and direct warm MCP tool-handler calls; MCP transport/startup is not included"
                         if args.surfaces else None),
        "python_allocation_scope": "one separate tracemalloc pass for direct stock/reused arms only; surfaces omitted",
        "rss_peak_bytes_process": peak_rss_bytes(),
        "arms": {
            arm: {
                "p50_ms": round(statistics.median(samples), 3),
                "p95_ms": round(percentile(samples, 0.95), 3),
                "samples_ms": [round(value, 3) for value in samples],
            "python_peak_bytes_one_pass": alloc_peaks[arm],
            }
            for arm, samples in runs.items()
        },
    }
    print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
