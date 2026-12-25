"""Acceptance checks for issue #201 (Workstream AA): a claim post that
times out may still have landed, so the wave must re-read and release it,
or disclose the issue as unknown-result. RED at base, GREEN after the
fix. Offline FakeGh only; no live claim is posted.
"""

import json
import re

from test_claim_cmd import REPO, FakeGh, _LiveCmdTest, _patched_gh, _run_cli


class _TimeoutFake(FakeGh):
    """First claim post for issue 12 lands, then reports rc 124 timeout."""

    def __init__(self) -> None:
        super().__init__()
        self.timed_out = False
        self.fail_reads_after_timeout = False

    def __call__(self, cmd):
        cmd = [str(a) for a in cmd]
        joined = " ".join(cmd)
        if self.timed_out and self.fail_reads_after_timeout and "issues/12/comments" in joined:
            return (1, "", "gh: comment read failed after timeout")
        body = self._post_body(cmd)
        if body is not None and "**Agent claim" in body and not self.timed_out:
            number = self._target_number(joined)
            if number == 12:
                super().__call__(cmd)  # comment lands in the fake's store
                self.timed_out = True
                return (124, "", "gh timed out after 30s: gh api repos/acme/widgets/issues/12/comments")
        return super().__call__(cmd)


def _token_from_posts(posts):
    for _number, body in posts:
        m = re.search(r"session=([A-Za-z0-9-]+)", body)
        if m:
            return m.group(1)
    return None


class _UnknownPostBase(_LiveCmdTest):
    pass


def test_released() -> None:
    base = _UnknownPostBase()
    base.setUp()
    try:
        fake = _TimeoutFake()
        with _patched_gh(base, "AC4", fake):
            _run_cli(["claim", "12", "--settle-seconds", "0.05", "--repo", REPO, "--format", "json"])
        token = _token_from_posts(fake.posts)
        assert token is not None, f"AC4: no claim post recorded; posts: {fake.posts}"
        releases = [
            (n, b) for n, b in fake.posts if "**Claim released" in b and f"session={token}" in b
        ]
        assert any(n == 12 for n, _b in releases), (
            f"no release body posted for the timed-out issue; posts: {fake.posts}"
        )
    finally:
        base.doCleanups()


def test_disclosed() -> None:
    base = _UnknownPostBase()
    base.setUp()
    try:
        fake = _TimeoutFake()
        fake.fail_reads_after_timeout = True
        with _patched_gh(base, "AC5", fake):
            _code, out, _err = _run_cli(
                ["claim", "12", "--settle-seconds", "0.05", "--repo", REPO, "--format", "json"]
            )
        env = json.loads(out)
        details = env.get("data", {}).get("details") or {}
        named = [
            (k, v)
            for k, v in details.items()
            if "unknown" in k.lower() and (12 in (v if isinstance(v, list) else [v]) or "12" in str(v))
        ]
        assert named, f"no field names #12 as unknown in details: {details}"
        assert details.get("unknown_result_issues") == [12], f"unknown_result_issues must be exactly [12]: {details}"
        assert not [
            (n, b) for n, b in fake.posts if n == 12 and "**Claim released" in b
        ], f"a release was posted for the unknown issue: {fake.posts}"
    finally:
        base.doCleanups()