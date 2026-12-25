"""Settle arbitration when the own post is invisible but a competitor is
visible: the earliest competitor wins (lost_race with a named winner), not
an unverified-only result. Offline FakeGh only.
"""

import json

import zaxbygraph.claims as claims_mod
from test_claim_cmd import (
    REPO,
    FakeGh,
    _LiveCmdTest,
    _iso_hours_ago,
    _outcome,
    _patched_gh,
    _run_cli,
    claim_body,
)


class _InvisibleOwnFake(FakeGh):
    """Own posts succeed but never appear in comment reads."""

    def __call__(self, cmd):
        cmd = [str(a) for a in cmd]
        body = self._post_body(cmd)
        if body is not None:
            number = self._target_number(" ".join(cmd))
            created = {
                "id": self._next_id,
                "body": body,
                "user": {"login": self.viewer_login},
                "author_association": "MEMBER",
                "created_at": "2026-12-24T00:00:00Z",
                "html_url": f"https://github.com/{self.repo}/issues/{number}#issuecomment-{self._next_id}",
            }
            self._next_id += 1
            self.posts.append((number, body))
            if "**Agent claim" in body:
                import time as _time

                self._claim_post_times.setdefault(number, []).append(_time.monotonic())
            return (0, json.dumps(created), "")
        return super().__call__(cmd)


def test_own_post_invisible_but_competitor_visible() -> None:
    winner_token = "COMPETITOR-TOKEN-1234567890"
    base = _LiveCmdTest()
    base.setUp()
    try:
        fake = _InvisibleOwnFake()
        fake.reveal_after_post = {
            5: [
                {
                    "id": 889_001,
                    "body": claim_body(winner_token),
                    "user": {"login": "alice"},
                    "author_association": "MEMBER",
                    "created_at": _iso_hours_ago(1.0),
                    "updated_at": _iso_hours_ago(1.0),
                    "html_url": f"https://github.com/{REPO}/issues/5#issuecomment-889001",
                }
            ]
        }
        old_sleep = claims_mod.sleep
        old_wait = claims_mod._retry_wait_seconds
        claims_mod.sleep = lambda _seconds: None
        claims_mod._retry_wait_seconds = lambda: 0.0
        try:
            with _patched_gh(base, "AA-200-settle", fake):
                code, out, _err = _run_cli(
                    ["claim", "5", "--settle-seconds", "0.05", "--repo", REPO, "--format", "json"]
                )
        finally:
            claims_mod.sleep = old_sleep
            claims_mod._retry_wait_seconds = old_wait
        env = json.loads(out)
        details = (env.get("data") or {}).get("details") or {}
        assert _outcome(env) == "lost_race", f"expected lost_race, got {_outcome(env)} ({out[:200]})"
        assert code != 0
        assert details.get("winner", {}).get("token") == winner_token, details
        assert "unverified_issues" not in details, details
        assert details.get("lost_issues") == [5], details
    finally:
        base.doCleanups()