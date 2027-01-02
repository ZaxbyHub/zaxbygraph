"""Manual, offline benchmark for the opt-in CLI read session.

From a checkout with src on PYTHONPATH, run python tests/benchmark_warm_read.py.
Each pair compares the entire CLI result and counts client queries and exchanges.
Fresh-process timings include the same instrumentation and result handoff in both
arms. Neither arm claims to start from a cold OS file cache. Times are seconds.
"""
from __future__ import annotations

import io
import json
import os
import platform
import subprocess
import sys
import tempfile
import time
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from math import isfinite
from pathlib import Path
from statistics import median
from threading import Timer


CASES = {
    "item": ["item", "7"],
    "open": ["open", "--limit", "20", "--kind", "issue"],
    "search": ["search", "maple cedar", "--limit", "20"],
}
HANDLERS = {"item": "item", "open": "open_items", "search": "search"}


def assess(operation, pairs):
    if operation not in ("item", "open", "search") or len(pairs) != 15:
        raise ValueError("need 15 pairs for one operation")
    if not all(isfinite(c) and isfinite(w) and c > 0 and w > 0 for c, w in pairs):
        raise ValueError("invalid timing")
    gains = [c - w for c, w in pairs]
    cold = median(c for c, _ in pairs)
    warm = median(w for _, w in pairs)
    gain = median(gains)
    mad = median(abs(d - gain) for d in gains)
    if operation == "search":
        # Repeated ranking should save measurable time. Require a margin
        # above both typical pair-to-pair noise and the practical threshold.
        threshold = max(0.05 * cold, 0.002, 2 * mad)
    else:
        # Cheap queries do not reuse ranking. Keep their overhead bounded.
        threshold = -max(0.10 * cold, 0.010)
    return dict(cold=cold, warm=warm, median_gain=gain, mad=mad,
                threshold=threshold, passed=gain >= threshold,
                cold_max=max(c for c, _ in pairs), warm_max=max(w for _, w in pairs))


def assess_all(observations):
    keys = {(op, route) for op in ("item", "open", "search")
            for route in ("subprocess", "in_process")}
    if set(observations) != keys:
        raise ValueError("incomplete benchmark")
    summaries = {key: assess(key[0], observations[key]) for key in sorted(keys)}
    return summaries, all(v["passed"] for v in summaries.values())


def measure_pair(cold, warm, index):
    # Alternate order and compare equivalent, fully rendered CLI outcomes.
    first, second = (warm, cold) if index % 2 else (cold, warm)
    a, b = first(), second()
    c, w = (b, a) if index % 2 else (a, b)
    if c["result"] != w["result"] or c["local_queries"] != 1:
        raise AssertionError("reference or output mismatch")
    if w["local_queries"] != 0 or w["exchanges"] != 1 or c["exchanges"] != 0:
        raise AssertionError("unproved IPC hit or silent fallback")
    return c["elapsed"], w["elapsed"]



class _Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2030, 1, 1, tzinfo=timezone.utc).astimezone(tz)


class _Output(io.StringIO):
    def write(self, value):
        if self.tell() + len(value) > 1024 * 1024:
            raise AssertionError("unexpected benchmark output size")
        return super().write(value)


def _invoke(op, db, repo, session, enabled):
    from zaxbygraph import cli, query, warm_ipc

    counts = {"local_queries": 0, "exchanges": 0}
    undo = []

    def instrument(module, name, counter):
        original = getattr(module, name)

        def observed(*args, **kwargs):
            counts[counter] += 1
            return original(*args, **kwargs)

        undo.append((module, name, original))
        setattr(module, name, observed)

    env = {"ZAXBYGRAPH_IPC": "1" if enabled else "0", "ZAXBYGRAPH_IPC_SESSION": session}
    previous = {k: os.environ.get(k) for k in env}
    out, err = _Output(), _Output()
    argv = [*CASES[op], "--repo", repo, "--db", str(db), "--format", "json"]
    try:
        os.environ.update(env)
        undo.append((cli, "datetime", cli.datetime))
        cli.datetime = _Clock
        for module in (cli, query):
            instrument(module, HANDLERS[op], "local_queries")
        instrument(warm_ipc, "exchange", "exchanges")
        with redirect_stdout(out), redirect_stderr(err):
            start = time.perf_counter()
            code = cli.main(argv)
            elapsed = time.perf_counter() - start
    finally:
        for module, name, original in reversed(undo):
            setattr(module, name, original)
        for key, old in previous.items():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old

    if code != 0 or not json.loads(out.getvalue())["ok"]:
        raise AssertionError(f"unsuccessful {op} command, exit {code}")
    return dict(result=[code, out.getvalue(), err.getvalue()], elapsed=elapsed, **counts)


def _time_child(*args):
    # A timeout polling loop can round an entire short CLI invocation up
    # to the next sleep interval. Keep the deadline on a joined watchdog.
    start = time.perf_counter()
    proc = subprocess.Popen([sys.executable, "-B", *args], stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL)
    watchdog = Timer(20, proc.kill)
    try:
        watchdog.start()
        code = proc.wait()
        elapsed = time.perf_counter() - start
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        watchdog.cancel()
        if watchdog.ident is not None:
            watchdog.join(timeout=2)
            if watchdog.is_alive():
                raise AssertionError("watchdog failed to stop")
    if code:
        raise RuntimeError(f"benchmark child failed with exit {code}")
    return elapsed


def _process(op, db, repo, session, enabled):
    path = db.with_name("sample.json")
    seconds = _time_child(__file__, "--child", op, str(db), repo, session, str(int(enabled)))
    if path.stat().st_size > 2 * 1024 * 1024:
        raise AssertionError("unexpected child result size")
    row = json.loads(path.read_bytes())
    path.unlink()
    row["elapsed"] = seconds
    return row


def _populate(db, repo):
    from fixtures import FakeGitHubSource, issue, sync_repo
    from zaxbygraph.db import connect, init_schema

    source = FakeGitHubSource()
    for number in range(1, 4001):
        source.add_issue(issue(
            number, title=f"Maple cedar record {number}",
            body="Maple and cedar in the local history. " * 8 + str(number),
            state="open" if number <= 60 else "closed",
        ))
    with closing(connect(db)) as conn:
        init_schema(conn)
        sync_repo(conn, source, repo)
        total, opened = conn.execute(
            "SELECT count(*), sum(state='open') FROM items WHERE repo=?", (repo,)
        ).fetchone()
        if (total, opened) != (4000, 60):
            raise AssertionError("incomplete corpus")


def _direct_scoring(db, repo):
    from zaxbygraph import query
    from zaxbygraph.db import open_existing

    # Time the whole uncached query, including ranking and row materialization.
    durations = []
    with closing(open_existing(db)) as conn:
        for _ in range(15):
            start = time.perf_counter()
            page = query.search(conn, "maple cedar", 20, repo=repo)
            durations.append(time.perf_counter() - start)
            if len(page["items"]) != 20 or page["total_matches"] != 4000:
                raise AssertionError("benchmark did not exercise the full search corpus")
    return durations


def benchmark(db):
    from fixtures import REPO
    from warm_read_session import peer

    _populate(db, REPO)
    scoring = _direct_scoring(db, REPO)
    interpreter = [_time_child("-c", "pass") for _ in range(5)]
    help_cli = [_time_child("-m", "zaxbygraph", "--help") for _ in range(5)]
    observations, first = {}, {}
    with peer(db) as server:
        for op in CASES:
            args = (op, db, REPO, server.session)
            # One priming miss per operation. Check its parity and path too.
            first[op] = measure_pair(lambda: _invoke(*args, False),
                                     lambda: _invoke(*args, True), 0)
            for mode, client in (("subprocess", _process), ("in_process", _invoke)):
                samples = []
                for index in range(15):
                    samples.append(measure_pair(lambda: client(*args, False),
                                                lambda: client(*args, True), index))
                observations[op, mode] = samples
    if server.stats != {"served": 93, "refused": 0, "reused": 30}:
        raise AssertionError(f"unexpected shutdown counters {server.stats}")

    results, passed = assess_all(observations)
    print(json.dumps({
        "python": platform.python_version(), "implementation": platform.python_implementation(),
        "platform": sys.platform, "arch": platform.machine(), "seconds": True,
        "total": 4000, "open": 60, "queries": CASES, "peer": server.stats,
        "startup": {"interpreter": interpreter, "cli_help": help_cli, "peer": server.startup},
        "uncached_search_including_ranking": scoring, "first_pairs": first,
        "observations": {"/".join(key): value for key, value in observations.items()},
        "summary": {"/".join(key): value for key, value in results.items()}, "passed": passed,
    }, sort_keys=True), flush=True)
    return 0 if passed else 1


if __name__ == "__main__":
    if sys.argv[1:2] == ["--child"]:
        _, _, operation, store, slug, token, flag = sys.argv
        sample = _invoke(operation, store, slug, token, flag == "1")
        dest = Path(store).with_name("sample.json")
        with dest.open("x", encoding="utf-8") as output:
            json.dump(sample, output)
    else:
        with tempfile.TemporaryDirectory() as work:
            raise SystemExit(benchmark(Path(work) / "benchmark.db"))
