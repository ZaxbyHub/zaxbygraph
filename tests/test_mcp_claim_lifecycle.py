"""Behavior at the MCP request/claim ownership boundary (issue #215)."""
from __future__ import annotations

import errno
import json
import os
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from test_claim_cmd import REPO, claim_body
from test_mcp import McpSession, tool_envelope
from test_mcp_claim_cancel import _ObservedGh, _matching_releases, _posted
from zaxbygraph import claims, mcp_server as server


_MODERN = {
    "_meta": {
        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
        "io.modelcontextprotocol/clientCapabilities": {},
    }
}


def _begin(session, req_id, settle=12):
    session._send_obj({
        "jsonrpc": "2.0", "id": req_id, "method": "tools/call",
        "params": {"name": "claim", "arguments": {"numbers": [101], "settle_seconds": settle}},
    })


def _cancel(session, req_id):
    session.notify("notifications/cancelled", {"requestId": req_id})


def _released(posts):
    posted, releases = _matching_releases(posts)
    return bool(posted) and set(posted) == releases


_FOREIGN_TOKEN = "FOREIGN-TOKEN-1234567890"


class _UnknownPostFailReleaseGh(_ObservedGh):
    """Land one claim, time out its post, then fail its first recovery release."""

    def __init__(self):
        super().__init__()
        self.claim_timed_out = False
        self.release_attempts = []
        self.first_release_started = threading.Event()
        self.resume_first_release = threading.Event()
        self.retry_release_done = threading.Event()

    def __call__(self, command):
        cmd = [str(arg) for arg in command]
        body = self._post_body(cmd)
        joined = " ".join(cmd)

        claim = claims.parse_claim(body, claims.CLAIMS_DEFAULTS) if body is not None else None
        if claim is not None and not self.claim_timed_out:
            super().__call__(cmd)  # the comment lands although gh reports a timeout
            self.claim_timed_out = True
            return (124, "", "gh timed out after 30s: claim comment post")

        release = claims.parse_release(body, claims.CLAIMS_DEFAULTS) if body is not None else None
        if release is not None:
            with self.changed:
                self.release_attempts.append(release["token"])
                attempt = len(self.release_attempts)
                self.changed.notify_all()
            if attempt == 1:
                self.first_release_started.set()
                if not self.resume_first_release.wait(5):
                    return (124, "", "gh timed out after 5s: blocked release fake")
                return (1, "", "gh: release post failed HTTP 502")
            result = super().__call__(cmd)
            self.retry_release_done.set()
            return result

        if body is None and "issues/101/comments" in joined and self.claim_timed_out:
            visible = self._visible(101)
            foreign = {
                "id": 882_001,
                "body": claim_body(_FOREIGN_TOKEN),
                "user": {"login": "alice"},
                "author_association": "MEMBER",
                "created_at": visible[0]["created_at"] if visible else "2026-12-27T00:00:00Z",
                "html_url": f"https://github.com/{self.repo}/issues/101#issuecomment-882001",
            }
            return (0, json.dumps([*visible, foreign]), "")

        return super().__call__(cmd)


@contextmanager
def _hold_result():
    ready = threading.Event()
    resume = threading.Event()
    envelope = server._live_claims_envelope

    def held(*args, **kwargs):
        result = envelope(*args, **kwargs)
        ready.set()
        if not resume.wait(10):
            raise AssertionError("test did not release the completion barrier")
        return result

    with patch.object(server, "_live_claims_envelope", side_effect=held):
        try:
            yield ready, resume
        finally:
            resume.set()


class ClaimLifecycleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "history.db"
        self.fake = _ObservedGh()
        self.config = dict(claims.CLAIMS_DEFAULTS)
        self.enterContext(patch.dict(os.environ, {
            "ZAXBYGRAPH_DB": str(self.db), "ZAXBYGRAPH_HOME": str(self.root / "home"),
        }))
        self.enterContext(patch.object(claims, "run_gh", self.fake))
        self.enterContext(patch.object(server, "_claims_cfg_for", return_value=self.config))

    def open(self, *, pin=True, cleanup=True):
        session = McpSession(
            self, cwd=self.root, repo=REPO if pin else None, db=self.db,
            sync_runner=lambda *_: None,
        )
        if cleanup:
            self.addCleanup(session.stop)
        session.initialize(declare_roots=not pin)
        return session

    def wait_post(self):
        self.assertTrue(self.fake.wait_for(lambda posts: _posted(posts) == {101}))

    def ping(self, session):
        reply = session.wait_response(session.request("ping"), timeout=5)
        self.assertEqual(reply["result"], {})

    def test_zero_id_is_distinct_from_false_number_strings_and_invalid_frames(self):
        session = self.open()
        cancel = claims.ClaimCancellation()
        with patch.object(claims, "ClaimCancellation", return_value=cancel):
            _begin(session, 0)
            self.wait_post()
            for value in (False, 0.0, "0", None, 1234):
                _cancel(session, value)
            session.notify("notifications/cancelled", {})
            session.notify("notifications/cancelled", {"requestId": 0, "reason": 12})
            bad = session.request("notifications/cancelled", {"requestId": 0})
            self.assertEqual(session.wait_response(bad)["error"]["code"], -32601)
            session.notify("notifications/cancelled", {"requestId": 0, "_meta": {
                "io.modelcontextprotocol/protocolVersion": "unsupported",
            }})
            self.ping(session)
            self.assertFalse(cancel.cancelled)
            self.assertEqual(len(self.fake.posts), 1)
            _cancel(session, 0)
            _cancel(session, 0)
            self.assertTrue(self.fake.wait_for(_released))
            self.assertTrue(cancel.cancelled)
            self.ping(session)
            session.stop()
            self.assertEqual(len(self.fake.posts), 2)
            self.assertFalse(session.unexpected)
            self.assertNotIn(0, [json.loads(line).get("id") for line in session.lines])

    def test_eof_releases_the_wave_and_joins_before_the_settle_finishes(self):
        session = self.open(cleanup=False)
        try:
            _begin(session, "eof")
            self.wait_post()
        finally:
            session.stop()  # bounded five-second join vs a twelve-second settle
        self.assertTrue(_released(self.fake.posts))
        self.assertEqual(len(self.fake.posts), 2)

    def test_busy_rejection_is_unresolved_and_cannot_borrow_claim_identity(self):
        session = self.open()
        _begin(session, "active")
        self.wait_post()
        for name in ("claim", "get_item"):
            reply = session.call_tool(name, {"repo": "other/data", "numbers": [101]})
            result, env = tool_envelope(self, reply, name)
            self.assertTrue(result["isError"])
            self.assertEqual(env["error"]["code"], "bad_request")
            self.assertIn("retry", env["error"]["hint"])
            self.assertIsNone(env["db"])
            self.assertIsNone(env["repo"])
        self.assertEqual(len(self.fake.posts), 1)
        _cancel(session, "active")
        self.assertTrue(self.fake.wait_for(_released))
        self.ping(session)

    def test_wrong_session_then_cancel_after_settle_before_delivery(self):
        original, other = self.open(), self.open()
        with _hold_result() as (ready, resume):
            _begin(original, "same", settle=0)
            self.assertTrue(ready.wait(5))
            _cancel(other, "same")
            self.ping(other)
            self.assertEqual(len(self.fake.posts), 1)
            _cancel(original, "same")
            self.ping(original)  # ensures the reader accepted cancellation
            resume.set()
            self.assertTrue(self.fake.wait_for(_released))
        self.ping(original)
        self.assertFalse(original.unexpected)
        self.assertFalse(other.unexpected)

    def test_cancel_retries_exact_token_after_unknown_post_release_failure(self):
        fake = _UnknownPostFailReleaseGh()
        started = []
        started_lock = threading.Lock()
        original_start = threading.Thread.start

        def track_start(thread):
            original_start(thread)
            with started_lock:
                started.append(thread)

        with patch.object(threading.Thread, "start", track_start), \
             patch.object(claims, "run_gh", fake):
            session = self.open()
            try:
                _begin(session, "unknown-release", settle=12)
                self.assertTrue(fake.first_release_started.wait(5))
                _cancel(session, "unknown-release")
                self.ping(session)  # the reader accepted cancellation before release fails

                fake.resume_first_release.set()
                self.assertTrue(fake.retry_release_done.wait(5))
                with started_lock:
                    workers = [thread for thread in started if thread is not session._thread]
                for thread in workers:
                    thread.join(5)
                self.assertFalse([thread.name for thread in workers if thread.is_alive()])

                with self.assertRaises(AssertionError):
                    session.wait_response("unknown-release", timeout=0.05)

                claimed, released = _matching_releases(fake.posts)
                self.assertEqual(len(claimed), 1, claimed)
                number, token = claimed[0]
                self.assertEqual(number, 101)
                self.assertEqual(fake.release_attempts, [token, token])
                self.assertEqual(released, {(number, token)})
                self.assertNotIn(_FOREIGN_TOKEN, fake.release_attempts)
            finally:
                fake.resume_first_release.set()
                _cancel(session, "unknown-release")
                session.stop()
                with started_lock:
                    threads = list(started)
                for thread in threads:
                    thread.join(5)
                alive = [thread.name for thread in threads if thread.is_alive()]
                self.assertFalse(alive, f"server threads did not stop: {alive}")
                self.assertIsNone(session.error, session.error)

    def test_era_is_frozen_and_late_cancel_cannot_release_delivered_claim(self):
        session = self.open()
        with _hold_result() as (ready, resume):
            _begin(session, "era", settle=0)
            self.assertTrue(ready.wait(5))
            ping = session.request("ping", _MODERN)
            self.assertEqual(session.wait_response(ping)["error"]["code"], -32601)
            resume.set()
            result, env = tool_envelope(self, session.wait_response("era"), "claim")
            self.assertTrue(env["ok"], env)
            self.assertNotIn("resultType", result)
        _cancel(session, "era")
        self.ping(session)
        session.stop()
        self.assertEqual(len(self.fake.posts), 1)

    def test_cancel_during_inline_roots_does_not_launch_live_work(self):
        session = self.open(pin=False)
        with patch.object(server, "remote_info", return_value=("github.com", REPO)):
            _begin(session, 5)
            request = json.loads(session.recv_line(5))
            self.assertEqual(request["method"], "roots/list")
            _cancel(session, 5)
            session._send_obj({
                "jsonrpc": "2.0", "id": request["id"],
                "result": {"roots": [{"uri": self.root.resolve().as_uri()}]},
            })
            self.ping(session)
            session.stop()
        self.assertFalse(self.fake.calls)
        self.assertFalse(session.unexpected)

    def test_limit_is_enforced_for_config_and_override_before_any_post(self):
        session = self.open()
        tools = session.wait_response(session.request("tools/list"))["result"]["tools"]
        schema = next(t for t in tools if t["name"] == "claim")["inputSchema"]
        self.assertEqual(schema["properties"]["settle_seconds"]["maximum"], 30)
        self.config["settle_seconds"] = 60
        for args in ({"numbers": [101]}, {"numbers": [101], "settle_seconds": 30.01}):
            result, env = tool_envelope(self, session.call_tool("claim", args), "limit")
            self.assertTrue(result["isError"])
            self.assertEqual(env["error"]["code"], "bad_request")
            self.assertEqual(env["repo"], REPO)
            self.assertIn("30", env["error"]["hint"])
        self.assertFalse(self.fake.calls)
        _begin(session, "max", settle=30)
        self.wait_post()
        _cancel(session, "max")
        self.assertTrue(self.fake.wait_for(_released))

    def test_start_failure_clears_the_slot(self):
        session = self.open()
        with patch.object(threading.Thread, "start", side_effect=RuntimeError("cannot start")):
            reply = session.call_tool("claim", {"numbers": [101], "settle_seconds": 0})
            _result, env = tool_envelope(self, reply, "start")
            self.assertEqual(env["error"]["code"], "runtime")
        self.assertFalse(self.fake.calls)
        _begin(session, "new", settle=0)
        _result, env = tool_envelope(self, session.wait_response("new"), "retry")
        self.assertTrue(env["ok"], env)

    def test_worker_exception_after_a_post_unwinds_before_reply(self):
        session = self.open()
        envelope = server._live_claims_envelope

        def fail(*args, **kwargs):
            envelope(*args, **kwargs)
            raise RuntimeError("after the successful post")

        with patch.object(server, "_live_claims_envelope", side_effect=fail):
            _begin(session, "boom", settle=0)
            _result, env = tool_envelope(self, session.wait_response("boom"), "exception")
            self.assertEqual(env["error"]["code"], "runtime")
            self.assertEqual(env["repo"], REPO)
            self.assertTrue(_released(self.fake.posts))
        self.ping(session)
        self.assertFalse(session.unexpected)

    @contextmanager
    def pipe_session(self):
        # Keep the client end of a real OS pipe open until after each assertion.
        # A second frame or early EOF would mask a blocked server reader.
        read_fd, write_fd = os.pipe()
        with (os.fdopen(read_fd, "r", encoding="utf-8") as incoming,
              os.fdopen(write_fd, "wb", buffering=0) as outgoing):
            def send_line(line):
                frame = (line + "\n").encode("utf-8")
                self.assertEqual(outgoing.write(frame), len(frame))

            incoming.send_line = send_line
            with patch("test_mcp._QueueInput", return_value=incoming):
                session = McpSession(self, cwd=self.root, repo=REPO, db=self.db,
                                     sync_runner=lambda *_: None)
            try:
                session.initialize()
                yield session, outgoing
            finally:
                outgoing.close()
                session._thread.join(5)
                self.assertFalse(session._thread.is_alive(), "server did not stop at EOF")

    def failed_claim_with_open_input(self, fragment):
        other = self.open()
        with self.pipe_session() as (session, outgoing), _hold_result() as (ready, resume):
            _begin(session, "broken", settle=0)
            self.assertTrue(ready.wait(5))
            # The worker is parked. Have the reader handle a complete frame and
            # return to its read loop before we let the worker attempt delivery.
            self.ping(session)
            if fragment:
                self.assertEqual(outgoing.write(fragment), len(fragment))
            failed = threading.Event()

            def fail_worker():
                if threading.current_thread() is not session._thread:
                    failed.set()
                    raise OSError(errno.EINVAL, "closed response pipe")

            with patch.object(session.stdout, "flush", side_effect=fail_worker):
                resume.set()
                self.assertTrue(failed.wait(5), "worker never attempted delivery")
                self.assertTrue(self.fake.wait_for(_released))
                self.assertTrue(session.finished.wait(3), "worker left the pipe reader blocked")
            self.assertFalse(outgoing.closed)
            self.assertFalse(session.stdin.closed, "serve closed its caller's input")
            self.assertIn("BrokenPipeError", session.error or "")
            self.assertEqual(len(self.fake.posts), 2)
            self.ping(other)

    def test_worker_failure_stops_idle_pipe_without_more_input(self):
        self.failed_claim_with_open_input(b"")

    def test_worker_failure_stops_pipe_with_unfinished_frame(self):
        self.failed_claim_with_open_input(b'{"jsonrpc":"2.0","id":"partial')

    def test_pipe_preserves_buffered_frames_and_multibyte_input(self):
        with self.pipe_session() as (session, outgoing):
            def frame(req_id):
                return (json.dumps({"jsonrpc": "2.0", "id": req_id, "method": "ping"},
                                   ensure_ascii=False) + "\r\n").encode("utf-8")

            data = frame("first") + frame("second") + frame("café")
            split = data.index("é".encode("utf-8")) + 1
            self.assertEqual(outgoing.write(data[:split]), split)
            for req_id in ("first", "second"):
                self.assertEqual(session.wait_response(req_id, timeout=5)["result"], {})
            self.assertEqual(outgoing.write(data[split:]), len(data) - split)
            self.assertEqual(session.wait_response("café", timeout=5)["result"], {})
        self.assertIsNone(session.error)

    def test_custom_input_can_interrupt_its_own_readline(self):
        from test_mcp import _QueueInput

        class Interruptible(_QueueInput):
            def interrupt_read(self):
                self.send_eof()

        with patch("test_mcp._QueueInput", Interruptible):
            session = self.open(cleanup=False)
        try:
            with _hold_result() as (ready, resume):
                _begin(session, "broken", settle=0)
                self.assertTrue(ready.wait(5))
                with patch.object(session.stdout, "flush", side_effect=BrokenPipeError()):
                    resume.set()
                    self.assertTrue(session.finished.wait(5), "input hook was not called")
            self.assertIn("BrokenPipeError", session.error or "")
            self.assertTrue(_released(self.fake.posts))
        finally:
            session.stdin.send_eof()
            session._thread.join(5)
            self.assertFalse(session._thread.is_alive())

    def test_windows_cancellation_before_kernel_read_is_retried_only_while_armed(self):
        from zaxbygraph.mcp_input import _WindowsPipe

        started = threading.Event()
        interrupted = threading.Event()
        calls = []
        result = []

        class Input:
            def readline(self):
                started.set()
                if not interrupted.wait(3):
                    return "missed cancellation"
                raise OSError("read cancelled")

        def cancel():
            calls.append(1)
            if len(calls) >= 2:
                interrupted.set()

        reader = _WindowsPipe(Input(), cancel)
        thread = threading.Thread(target=lambda: result.append(reader.readline()))
        thread.start()
        try:
            self.assertTrue(started.wait(3))
            reader.interrupt_read()
        finally:
            interrupted.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result, [""])
        self.assertGreaterEqual(len(calls), 2)
        count = len(calls)
        reader.interrupt_read()
        self.assertEqual(reader.readline(), "")
        self.assertEqual(len(calls), count)

    def test_worker_delivery_failure_rolls_back_and_rejects_further_input(self):
        session = self.open(cleanup=False)
        try:
            with _hold_result() as (ready, resume):
                _begin(session, "broken", settle=0)
                self.assertTrue(ready.wait(5))
                with patch.object(
                    session.stdout, "flush", side_effect=OSError(errno.EINVAL, "pipe"),
                ) as failed_flush:
                    resume.set()
                    self.assertTrue(self.fake.wait_for(_released))
                    failed_flush.assert_called_once_with()
                # Restore a healthy stream before waking the reader. Otherwise
                # an unrelated ping failure can mask a lost worker exception.
                session.request("ping")
                self.assertTrue(session.finished.wait(5), "worker delivery failure was lost")
        finally:
            session.stdin.send_eof()
            session._thread.join(5)
        self.assertFalse(session._thread.is_alive())
        self.assertIn("BrokenPipeError", session.error or "")
        self.assertEqual(len(self.fake.posts), 2)

    def test_broken_ping_reply_also_unwinds_active_worker(self):
        session = self.open(cleanup=False)
        try:
            _begin(session, "broken-reader")
            self.wait_post()
            with patch.object(session.stdout, "write", side_effect=BrokenPipeError(errno.EPIPE, "pipe")):
                session.request("ping")
                self.assertTrue(session.finished.wait(5))
        finally:
            session.stdin.send_eof()
            session._thread.join(5)
        self.assertFalse(session._thread.is_alive())
        self.assertIn("BrokenPipeError", session.error or "")
        self.assertTrue(_released(self.fake.posts))
