"""No sync call should claim another operation's work (#213)."""
from __future__ import annotations

import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from zaxbygraph import mcp_server as server


REPO = "acme/widget"


@contextmanager
def _jobs():
    """Pause only the worker body. Use the real registry and OS lock."""
    bodies = []
    ran = []

    class DeferredThread:
        def __init__(self, *, target, **kwargs):
            self.target = target

        def start(self):
            bodies.append(self.target)

    def run(db_path, slug):
        ran.append((db_path, slug))

    with tempfile.TemporaryDirectory() as folder, \
            patch.object(server, "_JOBS", {}), \
            patch.object(server, "_CALL_STATE", SimpleNamespace()), \
            patch.object(server, "threading", SimpleNamespace(Thread=DeferredThread)):
        root = Path(folder)
        path = root / "shared.db"
        ctx = SimpleNamespace(root=root, default_db=path, default_repo=REPO,
                              sync_runner=run, modern=False)
        try:
            yield path, ctx, bodies, ran
        finally:
            for finish in bodies:
                finish()


def _refusal(arguments, ctx):
    try:
        reply = server._tool_sync(arguments, ctx)
    except server.ToolError as exc:
        assert exc.code_key == "sync_busy", (exc.code_key, str(exc))
        assert exc.hint and "retry" in exc.hint.lower()
        return None
    return reply["data"]


def test_arguments_reported():
    for request in ({"numbers": [7]}, {"force": True}, {"include_patches": True},
                    {"source": "rest"}, {"numbers": [7], "include_patches": True,
                                         "source": "graphql"}):
        with _jobs() as (path, ctx, bodies, ran):
            job, started = server._start_job(path, REPO, ctx.sync_runner)
            assert started and len(bodies) == 1
            data = _refusal(request, ctx)
            assert data is None, "joined, and no field reports the dropped arguments"
            assert not ran and len(bodies) == 1
            assert server._jobs_snapshot(str(path))[0]["id"] == job


def test_other_repository():
    with _jobs() as (path, ctx, bodies, ran):
        job, started = server._start_job(path, REPO, ctx.sync_runner)
        assert started
        data = _refusal({"repo": "acme/other"}, ctx)
        assert data is None, "the second repository joined the job of the first"
        assert len(bodies) == 1 and not ran
        assert server._jobs_snapshot(str(path))[0]["id"] == job


def test_dead_stderr():
    def fail(path, slug):
        raise RuntimeError("failed fetch")

    with _jobs() as (path, ctx, bodies, ran):
        job, started = server._start_job(path, REPO, fail)
        assert started
        with patch.object(server, "_log", side_effect=OSError("closed stderr")):
            try:
                bodies.pop()()
            except OSError:
                pass  # inspect the recorded state even on the original broken path
        failed, = server._jobs_snapshot(str(path))
        assert failed["state"] == "failed"
        assert failed["id"] == job and "failed fetch" in failed["error"]
        retry, started = server._start_job(path, REPO, ctx.sync_runner)
        assert started and retry != job
        bodies.pop()()
        assert ran == [(path, REPO)]
        assert server._jobs_snapshot(str(path))[-1]["state"] == "done"


def load_tests(loader, tests, pattern):
    for fn in (test_arguments_reported, test_other_repository, test_dead_stderr):
        tests.addTest(unittest.FunctionTestCase(fn))
    return tests
