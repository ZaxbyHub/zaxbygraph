"""Job matching and registration boundaries for #213."""
from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from test_mcp_sync_job_identity import REPO, _jobs
from zaxbygraph import mcp_server as server


class SyncRequestTests(unittest.TestCase):
    def refuse(self, ctx, arguments):
        with self.assertRaises(server.ToolError) as failure:
            server._tool_sync(arguments, ctx)
        exc = failure.exception
        self.assertEqual(exc.code_key, "sync_busy")
        # Contention may come from this process or a stale foreign lock.
        self.assertEqual(exc.message, "The store is busy. This sync request did not start.")
        self.assertEqual(exc.slug, REPO)
        self.assertEqual(exc.db_path, ctx.default_db)
        self.assertIn("retry", exc.hint.lower())

    def test_only_equivalent_work_joins(self):
        cases = (
            ({}, {"numbers": [17]}),
            ({"numbers": [17]}, {}),
            ({"force": True}, {}),
            ({"include_patches": True}, {}),
            ({"source": "rest"}, {}),
            ({"source": "rest"}, {"source": "graphql"}),
            ({"numbers": [3, 7]}, {"numbers": [7, 3]}),
            ({"numbers": [3, 7]}, {"numbers": [3]}),
            ({"numbers": [3]}, {"numbers": [3], "include_patches": True}),
        )
        for current, other in cases:
            with self.subTest(current=current, other=other), _jobs() as (path, ctx, bodies, ran):
                start = server._tool_sync(current, ctx)["data"]
                self.assertTrue(start["started"])
                repeat = server._tool_sync(dict(current), ctx)["data"]
                self.assertEqual(repeat, {"joined": True, "job": start["job"]})
                self.refuse(ctx, other)
                self.assertEqual(len(bodies), 1)
                job, = server._jobs_snapshot(str(path))
                self.assertEqual(set(job), {"id", "db_path", "repo", "state", "error"})
                self.assertEqual(job["id"], start["job"])
                bodies.pop()()
                self.assertEqual(ran, [(path, REPO)])

    def test_default_host_and_cross_host(self):
        with _jobs() as (path, ctx, bodies, ran):
            job, _ = server._start_job(path, REPO, ctx.sync_runner)
            self.assertEqual(server._tool_sync({}, ctx)["data"], {"joined": True, "job": job})
            with patch.object(server, "_resolve_target_with_host",
                              return_value=("git.example.org", REPO, path)):
                self.refuse(ctx, {})
            self.assertEqual(len(bodies), 1)

    def test_forward_options_and_snapshot_mutable_input(self):
        with _jobs() as (path, ctx, bodies, ran), \
                patch.object(server, "_default_sync_runner") as execute:
            ctx.sync_runner = execute
            numbers = [9, 11]
            server._tool_sync({"numbers": numbers, "source": "rest", "include_patches": True}, ctx)
            numbers.append(23)
            self.refuse(ctx, {"numbers": numbers, "source": "rest", "include_patches": True})
            bodies.pop()()
            execute.assert_called_once_with(path, REPO, numbers=[9, 11], source="rest",
                                            force=False, include_patches=True)

    def test_stale_read_does_not_claim_a_targeted_or_external_refresh(self):
        with _jobs() as (path, ctx, bodies, ran), \
                patch.object(server, "_freshness", side_effect=lambda *_: {"age_s": 50}), \
                patch.object(server, "build_envelope", side_effect=lambda *a, **k: k):
            ctx.stale_after_s = 1
            server._tool_sync({"numbers": [3]}, ctx)
            answer = server._read_envelope(None, REPO, path, {}, False, ctx)
            self.assertNotIn("refreshing", answer["freshness"])
            self.assertEqual(len(bodies), 1)
            bodies.pop()()
            with patch.object(server, "acquire_sync_lock", return_value=None):
                again = server._read_envelope(None, REPO, path, {}, False, ctx)
                self.assertNotIn("refreshing", again["freshness"])
            self.assertEqual(len(bodies), 0)

    def test_registration_is_not_a_join_until_start_succeeds(self):
        with _jobs() as (path, ctx, bodies, ran):
            def refuse_and_fail(*args, **kwargs):
                # Exercise a competing request at the two startup boundaries.
                self.refuse(ctx, {})
                self.assertEqual(server._jobs_snapshot(str(path)), [])
                raise OSError("startup fault")

            for point in ("acquire", "launch"):
                with self.subTest(point=point):
                    if point == "acquire":
                        fail = patch.object(server, "acquire_sync_lock", side_effect=refuse_and_fail)
                    else:
                        fail = patch.object(server.threading.Thread, "start", refuse_and_fail)
                    with fail, self.assertRaisesRegex(OSError, "startup fault"):
                        server._start_job(path, REPO, ctx.sync_runner)
                    self.assertEqual(server._jobs_snapshot(str(path)), [])
            job, started = server._start_job(path, REPO, ctx.sync_runner)
            self.assertTrue(started)
            self.assertEqual(len(bodies), 1)

    def test_worker_may_finish_before_start_returns(self):
        with _jobs() as (path, ctx, bodies, ran):
            def inline(*, target, **kwargs):
                return SimpleNamespace(start=target)

            with patch.object(server.threading, "Thread", inline):
                job, started = server._start_job(path, REPO, ctx.sync_runner)
            self.assertTrue(started)
            self.assertEqual(server._jobs_snapshot(str(path))[0]["state"], "done")
            retry, started = server._start_job(path, REPO, ctx.sync_runner)
            self.assertTrue(started)
            self.assertNotEqual(retry, job)

    def test_terminal_state_precedes_logging_even_if_formatting_fails(self):
        class BrokenError(Exception):
            def __str__(self):
                raise ValueError("no description")

        def fail(*args):
            raise BrokenError()

        with _jobs() as (path, ctx, bodies, ran):
            observed = []

            def bad_log(message):
                observed.append(server._jobs_snapshot(str(path))[0])
                raise ValueError("stderr unavailable")

            server._start_job(path, REPO, fail)
            with patch.object(server, "_log", bad_log):
                bodies.pop()()
            self.assertEqual(observed[0]["state"], "failed")
            self.assertIn("BrokenError", observed[0]["error"])
            self.assertTrue(server._start_job(path, REPO, ctx.sync_runner)[1])
