"""Extra coverage for partial GitHub responses and bounded live briefs."""

import json
import os
import subprocess
import sys
import threading
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from fixtures import REPO
from test_brief_live_checks import PR, Rest, check, live_packet, live_pr, plain
from zaxbygraph import derive


class Checks(Rest):
    def __init__(self, runs=(), *, status="pending", contexts=(), fault=None):
        super().__init__(runs, status, [{"state": "COMMENTED", "body": "review"}])
        self.contexts = list(contexts)
        self.pages = []
        self.fault = fault

    def __call__(self, argv, *args, **kwargs):
        path = urlsplit(argv[2])
        result = super().__call__(argv, *args, **kwargs)
        if path.path.endswith("/status"):
            result.stdout = json.dumps({
                "state": self.status, "statuses": self.contexts,
                "total_count": len(self.contexts),
            }).encode()
        if path.path.endswith("/check-runs"):
            query = parse_qs(path.query)
            page = int(query.get("page", ["1"])[0])
            size = int(query.get("per_page", ["30"])[0])
            assert 0 < size <= 100
            assert 0 < kwargs["timeout"] <= 30
            self.pages.append((page, size))
            if self.fault:
                return self.fault(page, result)
        return result


def _read(rest):
    with patch("subprocess.run", side_effect=rest):
        live, error = derive._brief_live(REPO, [PR], "offline-gh")
    assert error is None
    row = live["prs"][0]
    assert row["live_review"][0]["body"] == {"untrusted_text": "review"}
    ci = row["live_ci"]
    assert set(ci) == {"sha", "state", "contexts"}
    assert set(ci["state"]) == {"untrusted_text"}
    return plain(ci["state"]), row


class LiveCaptureControls(unittest.TestCase):
    def test_real_child_is_cut_off_at_the_first_oversize_byte(self):
        # Give the reader a real OS pipe. A failed write after the reader
        # closes it must still count as overflow and trigger the smaller page.
        run = subprocess.run
        read = os.read
        sizes, delivered = [], []
        rest = Checks([check(1, "failure")])

        def observed_read(fd, count):
            chunk = read(fd, count)
            if threading.current_thread() is not threading.main_thread():
                delivered.append(len(chunk))
            return chunk

        def respond(argv, **kwargs):
            path = urlsplit(argv[2])
            if path.path.endswith("/check-runs"):
                size = int(parse_qs(path.query)["per_page"][0])
                sizes.append(size)
                if len(sizes) == 1:
                    with patch.object(os, "read", observed_read):
                        result = run([
                            sys.executable, "-B", "-c",
                            "import sys\n"
                            "sys.stderr.buffer.write(b'e' * 524288)\n"
                            "sys.stdout.buffer.write(b'x' * 2097152)\n",
                        ], **kwargs)
                    self.assertTrue(result.stdout is None, 'stdout was accumulated in memory')
                    self.assertTrue(result.stderr is None, 'stderr was accumulated in memory')
                    return result
            return rest(argv, **kwargs)

        state, row = _read(respond)
        self.assertEqual(sizes, [20, 5])
        self.assertEqual(sum(delivered), derive._GH_STDOUT_BYTE_CAP + 1)
        self.assertEqual(state, "failure")
        self.assertNotIn("ci_incomplete", row)

    def test_capture_is_inclusive_and_does_not_wait_for_an_inherited_writer(self):
        retained = []
        writers = []
        guard_fired = threading.Event()

        def release():
            while retained:
                os.close(retained.pop())

        def watchdog():
            guard_fired.set()
            release()

        def respond(argv, **kwargs):
            writer = kwargs["stdout"]
            writers.append(writer)
            retained.append(os.dup(writer))
            chunk = b"{}" + b" " * (derive._GH_STDOUT_BYTE_CAP - 2)
            while chunk:
                chunk = chunk[os.write(writer, chunk):]
            return subprocess.CompletedProcess(argv, 0)

        timer = threading.Timer(5, watchdog)
        timer.start()
        try:
            with patch("subprocess.run", side_effect=respond):
                live, error = derive._brief_live(REPO, [], "offline-gh")
            self.assertIsNone(error)
            self.assertEqual(live["prs"], [])
            self.assertFalse(guard_fired.is_set())
            self.assertEqual(len(writers), 1)
            with self.assertRaises(OSError):
                os.fstat(writers[0])
        finally:
            timer.cancel()
            timer.join()
            release()

    def test_launch_failure_and_timeout_close_the_pipe(self):
        for exc in (OSError("no gh"), subprocess.TimeoutExpired("offline-gh", 1)):
            writers = []

            def fail(argv, **kwargs):
                writers.append(kwargs["stdout"])
                raise exc

            with self.subTest(exc=exc), patch("subprocess.run", side_effect=fail):
                live, error = derive._brief_live(REPO, [], "offline-gh")
                self.assertIsNone(live)
                self.assertIn("probe failed", error)
                self.assertEqual(len(writers), 1)
                with self.assertRaises(OSError):
                    os.fstat(writers[0])


class LiveCheckControls(unittest.TestCase):
    def test_same_clock_tick_keeps_timeout_within_budget(self):
        # Repeated coarse monotonic readings are valid. Adding the deadline
        # and subtracting the same float can round just above 30 seconds.
        with patch.object(derive, "monotonic", return_value=2.2):
            state, row = _read(Checks([check(1, "success")]))
        self.assertEqual(state, "success")
        self.assertNotIn("ci_incomplete", row)

    def test_pending_and_non_failing_outcomes(self):
        success = check(1, "success")
        active = dict(check(2, None), status="in_progress")
        for runs, status, contexts, expected in [
            ([success, active], "pending", [], "pending"),
            ([success], "pending", [{"state": "pending", "context": "build"}], "pending"),
            ([], "pending", [], "pending"),
            ([check(1, "neutral"), check(2, "skipped")], "pending", [], "success"),
            ([check(1, "timed_out")], "success", [], "failure"),
            ([check(1, "cancelled")], "success", [], "failure"),
            ([active, check(3, "failure")], "success", [], "failure"),
        ]:
            with self.subTest(runs=runs, status=status, contexts=contexts):
                state, row = _read(Checks(runs, status=status, contexts=contexts))
                self.assertEqual(state, expected)
                self.assertNotIn("ci_incomplete", row)
                self.assertNotIn("reviews_truncated", row)

    def test_unknown_legacy_status_count_remains_pending(self):
        for status_count in ({}, {"total_count": False}):
            checks = Checks([check(1, "success")])

            def rest(argv, *args, **kwargs):
                result = checks(argv, *args, **kwargs)
                if urlsplit(argv[2]).path.endswith("/status"):
                    result.stdout = json.dumps({
                        "state": "pending", "statuses": [], **status_count,
                    }).encode()
                return result

            with self.subTest(status_count=status_count):
                state, _ = _read(rest)
                self.assertEqual(state, "pending")

    def test_real_page_limit_and_failure_in_final_run(self):
        rest = Checks([check(i, "success") for i in range(101)] + [check(101, "failure")])
        state, row = _read(rest)
        self.assertEqual(state, "failure")
        self.assertGreaterEqual(len(rest.pages), 2)
        self.assertNotIn("ci_incomplete", row)

    def test_oversized_page_is_retried_without_losing_coverage(self):
        runs = [dict(check(i, "success"), output={"text": "x" * 60000}) for i in range(6)]
        runs[-1]["conclusion"] = "failure"
        rest = Checks(runs)
        state, row = _read(rest)
        self.assertEqual(state, "failure")
        self.assertGreater(len({size for _, size in rest.pages}), 1)
        self.assertNotIn("ci_incomplete", row)

    def test_single_oversized_or_unavailable_run_is_incomplete(self):
        def unavailable(page, result):
            raise subprocess.TimeoutExpired(result.args, 30)

        for fault in (
            unavailable,
            lambda p, r: subprocess.CompletedProcess(r.args, 0, stdout=b"x" * 262145),
            lambda p, r: subprocess.CompletedProcess(r.args, 0, stdout=b"{}"),
            lambda p, r: subprocess.CompletedProcess(
                r.args, 0, stdout=b'{"total_count": 1, "check_runs": []}'
            ),
        ):
            with self.subTest(fault=fault):
                rest = Checks([check(1, "success")], status="success", fault=fault)
                state, row = _read(rest)
                self.assertEqual(state, "pending")
                self.assertIs(row.get("ci_incomplete"), True)
                self.assertLessEqual(len(rest.pages), 4)
                state, row = _read(Checks(status="failure", fault=fault))
                self.assertEqual(state, "failure")
                self.assertIs(row.get("ci_incomplete"), True)

    def test_unidentified_runs_cannot_establish_complete_coverage(self):
        for identity in (None, "1", True, 1.5):
            with self.subTest(identity=identity):
                row = check(1, "success")
                if identity is None:
                    del row["id"]
                else:
                    row["id"] = identity
                state, entry = _read(Checks([row, row.copy()]))
                self.assertEqual(state, "pending", "unidentified runs reported complete")
                self.assertIs(entry.get("ci_incomplete"), True)
                # Incomplete identity must not suppress a genuine failure.
                row["conclusion"] = "failure"
                state, entry = _read(Checks([row]))
                self.assertEqual(state, "failure")
                self.assertIs(entry.get("ci_incomplete"), True)

    def test_partial_page_preserves_observed_failure(self):
        def fail_next(page, result):
            if page > 1:
                return subprocess.CompletedProcess(result.args, 1, stdout=b"")
            return result

        runs = [check(1, "failure")] + [check(i, "success") for i in range(2, 104)]
        state, row = _read(Checks(runs, fault=fail_next))
        self.assertEqual(state, "failure")
        self.assertIs(row.get("ci_incomplete"), True)

    def test_coverage_requires_stable_pages_and_an_unexpired_budget(self):
        def changed_total(page, result):
            if page > 1:
                payload = json.loads(result.stdout)
                payload["total_count"] += 1
                result.stdout = json.dumps(payload).encode()
            return result

        runs = [check(i, "success") for i in range(105)]
        for rest in (Checks(runs, fault=changed_total), Checks(runs + [runs[0]])):
            state, row = _read(rest)
            self.assertEqual(state, "pending")
            self.assertIs(row.get("ci_incomplete"), True)

        rest = Checks(runs)
        with patch.object(derive, "_BRIEF_CHECK_MAX_PAGES", 1):
            state, row = _read(rest)
        self.assertEqual(len(rest.pages), 1)
        self.assertEqual(state, "pending")
        self.assertIs(row.get("ci_incomplete"), True)

        rest = Checks(runs)
        with patch.object(derive, "monotonic", side_effect=[0.0, 0.5, 30.0]):
            state, row = _read(rest)
        self.assertEqual(len(rest.pages), 1)
        self.assertEqual(state, "pending")
        self.assertIs(row.get("ci_incomplete"), True)

    def test_oversized_second_page_resumes_at_the_prior_offset(self):
        def oversized_once(page, result):
            if len(rest.pages) == 2:
                result.stdout = b"x" * 262145
            return result

        rest = Checks([check(i, "success") for i in range(105)], fault=oversized_once)
        state, row = _read(rest)
        self.assertEqual(state, "success")
        self.assertNotIn("ci_incomplete", row)
        before, after = rest.pages[1:3]
        self.assertLess(after[1], before[1])
        self.assertEqual((before[0] - 1) * before[1], (after[0] - 1) * after[1])

    def test_budget_and_coverage_flags(self):
        reviews = [{"state": "COMMENTED", "body": str(i)} for i in range(31)]
        packet = live_packet(reviews=reviews)
        entry = live_pr(packet)
        self.assertIs(entry.get("reviews_truncated"), True)
        self.assertEqual(len(entry["live_review"]), 30)
        self.assertIs(packet["truncated"], True)
        self.assertNotIn("reviews_truncated", live_pr(live_packet(reviews=[])))
