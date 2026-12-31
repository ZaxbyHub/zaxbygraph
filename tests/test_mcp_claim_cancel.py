"""Issue #215: cancellation releases a posted wave; ping works during settle."""

import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from test_claim_cmd import FakeGh, REPO
from test_mcp import McpSession
from zaxbygraph import claims, mcp_server

_NUMBERS = [101, 102]
_WAIT = 5.0


class _ObservedGh(FakeGh):
    def __init__(self):
        super().__init__()
        self.lock = threading.Lock()
        self.changed = threading.Condition(self.lock)

    def __call__(self, command):
        with self.changed:
            result = super().__call__(command)
            self.changed.notify_all()
            return result

    def wait_for(self, predicate, timeout=_WAIT):
        deadline = time.monotonic() + timeout
        with self.changed:
            while not predicate(list(self.posts)):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self.changed.wait(remaining)
            return True


def _posted(posts):
    return {number for number, body in posts if "**Agent claim" in body}


def _matching_releases(posts):
    cfg = claims.CLAIMS_DEFAULTS
    claimed = []
    released = set()
    for number, body in posts:
        claim = claims.parse_claim(body, cfg)
        release = claims.parse_release(body, cfg)
        if claim is not None:
            claimed.append((number, claim["token"]))
        if release is not None:
            released.add((number, release["token"]))
    return claimed, released


def _exercise(which):
    fake = _ObservedGh()
    started = []
    started_lock = threading.Lock()
    original_start = threading.Thread.start

    def track_start(thread):
        original_start(thread)
        with started_lock:
            started.append(thread)

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        cfg = dict(claims.CLAIMS_DEFAULTS)
        with patch.object(threading.Thread, "start", track_start), \
             patch.object(claims, "run_gh", fake), \
             patch.object(mcp_server, "_claims_cfg_for", return_value=cfg), \
             patch.dict("os.environ", {"ZAXBYGRAPH_HOME": str(root / "home"),
                                       "ZAXBYGRAPH_DB": str(root / "db.sqlite")}):
            session = McpSession(unittest.TestCase(), cwd=root, repo=REPO,
                                 db=root / "db.sqlite",
                                 sync_runner=lambda *_: None)
            try:
                session.initialize()
                req = session.request("tools/call", {
                    "name": "claim",
                    "arguments": {"numbers": _NUMBERS, "settle_seconds": 12},
                })
                assert fake.wait_for(lambda posts: _posted(posts) == set(_NUMBERS)), (
                    "claim did not post both requested issues"
                )
                if which == "released":
                    session.notify("notifications/cancelled", {"requestId": req})

                    def all_released(posts):
                        posted, released = _matching_releases(posts)
                        return bool(posted) and all(
                            token is not None and (number, token) in released
                            for number, token in posted
                        )

                    assert fake.wait_for(all_released), "no release after the cancel"
                else:
                    ping = session.request("ping")
                    try:
                        response = session.wait_response(ping, timeout=_WAIT)
                    except AssertionError as exc:
                        raise AssertionError("ping answered after the settle") from exc
                    assert response.get("result") == {}, "ping answered after the settle"
            finally:
                session.stdin.send_eof()
                deadline = time.monotonic() + 18
                index = 0
                # Include workers started by the server or by another worker.
                while True:
                    with started_lock:
                        thread = started[index] if index < len(started) else None
                    if thread is None:
                        break
                    thread.join(max(0, deadline - time.monotonic()))
                    index += 1
                with started_lock:
                    alive = [thread.name for thread in started if thread.is_alive()]
                assert not alive, f"server threads did not stop: {alive}"
                assert session.error is None, session.error


def test_released():
    _exercise("released")


def test_ping():
    _exercise("ping")


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(
        unittest.FunctionTestCase(test) for test in (test_released, test_ping)
    )
