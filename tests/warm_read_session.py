"""Bounded foreground peer for the warm read checks and offline benchmark."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from fixtures import REPO
from zaxbygraph import warm_ipc


def _records(path):
    with path.open("rb") as handle:
        raw = handle.read(2049)
    if len(raw) > 2048:
        raise AssertionError("unexpected warm read output")
    return [json.loads(line) for line in raw.splitlines(keepends=True)
            if line.endswith(b"\n")]


@contextmanager
def peer(db, *, command=None):
    """Return a ready session and collect its verified shutdown counters."""
    args = command or [
        sys.executable, "-B", "-m", "zaxbygraph", "mcp", "--warm-read",
        "--db", str(db), "--repo", REPO,
    ]
    with TemporaryDirectory() as directory:
        records = Path(directory) / "events"
        started = time.perf_counter()
        with records.open("xb") as out:
            proc = subprocess.Popen(
                args, stdin=subprocess.DEVNULL, stdout=out,
                env={**os.environ, "ZAXBYGRAPH_IPC": "1"},
            )
        try:
            deadline = time.monotonic() + 15
            while not (rows := _records(records)):
                if proc.poll() is not None or time.monotonic() >= deadline:
                    raise AssertionError("foreground peer did not become ready")
                time.sleep(0.01)
            session = rows[0]["session"]
            warm_ipc.session_pid(session)
            state = SimpleNamespace(session=session, proc=proc, stats=None,
                                    startup=time.perf_counter() - started)
            yield state
            if proc.poll() is None and not warm_ipc.close_session(session):
                raise AssertionError("peer did not acknowledge close")
            if proc.wait(timeout=5) != 0:
                raise AssertionError("peer failed on shutdown")
            ready, counters = _records(records)
            if ready != {"session": session} or set(counters) != {"served", "refused", "reused"}:
                raise AssertionError("unexpected foreground protocol")
            if not all(type(n) is int and n >= 0 for n in counters.values()):
                raise AssertionError("invalid shutdown counters")
            state.stats = counters
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
