"""Recovery controls for claim posts whose GitHub result is unknown.

All GitHub traffic uses the offline FakeGh seam; no live claim is posted.
"""

import json
import re

import zaxbygraph.claims as claims_mod
from test_claim_cmd import REPO, FakeGh, _LiveCmdTest, _patched_gh, _run_cli, _iso_hours_ago, claim_body


class _TimeoutRecoveryFake(FakeGh):
    """Land or drop the first claim POST, then report a timeout."""

    def __init__(self, *, lands: bool = True) -> None:
        super().__init__()
        self.lands = lands
        self.timed_out = False
        self.events: list[str] = []
        self.claim_posts = 0
        self.read_count = 0
        self.retry_timeout = False
        self.retry_lands = True
        self.inject_foreign_on_recovery = False

    def __call__(self, cmd):
        cmd = [str(arg) for arg in cmd]
        joined = " ".join(cmd)
        body = self._post_body(cmd)
        if body is not None and "**Agent claim" in body:
            self.claim_posts += 1
            should_timeout = self.claim_posts == (2 if self.retry_timeout else 1)
            if should_timeout:
                if self.lands and (self.claim_posts == 1 or self.retry_lands):
                    super().__call__(cmd)
                self.timed_out = True
                self.events.append(f"claim-timeout-{self.claim_posts}")
                return (124, "", "gh timed out after 30s: claim comment post")
        if "issues/12/comments" in joined and body is None and self.timed_out:
            self.events.append("recovery-read")
            if self.inject_foreign_on_recovery:
                foreign = {
                    "id": 882_001,
                    "body": claim_body("FOREIGN-TOKEN-1234567890"),
                    "user": {"login": "alice"},
                    "author_association": "MEMBER",
                    "created_at": _iso_hours_ago(1.0),
                    "html_url": f"https://github.com/{self.repo}/issues/12#issuecomment-882001",
                }
                return (0, json.dumps([*self._visible(12), foreign]), "")
        if body is not None and "**Claim released" in body and self.timed_out:
            self.events.append("recovery-release")
        if "issues/12/comments" in joined and body is None:
            self.read_count += 1
            if self.retry_timeout and self.read_count == 2:
                # The competitor appears for the first settle read only. It is
                # gone by the retry gate, allowing the second post wave.
                competitor = {
                    "id": 881_001,
                    "body": claim_body("FOREIGN-TOKEN-1234567890"),
                    "user": {"login": "alice"},
                    "author_association": "MEMBER",
                    "created_at": _iso_hours_ago(1.0),
                    "html_url": f"https://github.com/{self.repo}/issues/12#issuecomment-881001",
                }
                return (0, json.dumps([*self._visible(12), competitor]), "")
        return super().__call__(cmd)


def _run(fake: _TimeoutRecoveryFake):
    base = _LiveCmdTest()
    base.setUp()
    try:
        old_sleep = claims_mod.sleep
        old_wait = claims_mod._retry_wait_seconds
        claims_mod.sleep = lambda _seconds: None
        claims_mod._retry_wait_seconds = lambda: 0.0
        try:
            with _patched_gh(base, "AA-201", fake):
                return _run_cli(
                    ["claim", "12", "--settle-seconds", "0.05", "--repo", REPO, "--format", "json"]
                )
        finally:
            claims_mod.sleep = old_sleep
            claims_mod._retry_wait_seconds = old_wait
    finally:
        base.doCleanups()


def _details(output: str) -> dict:
    return (json.loads(output).get("data") or {}).get("details") or {}


class _SettleLossReleaseFailFake(FakeGh):
    """First-wave claim lands, an earlier competitor is visible on the
    first settle read only, and the release post for issue 12 fails.

    The competitor vanishes by the retry gate, so pre-fix code (which
    retried after a release failure) would post a second claim wave;
    the FB-006 gate must return lost_race immediately instead.
    """

    def __init__(self) -> None:
        super().__init__()
        self.fail_release_for = {12}
        self._competitor_shown = False

    def __call__(self, cmd):
        cmd = [str(arg) for arg in cmd]
        joined = " ".join(cmd)
        body = self._post_body(cmd)
        claim_posts = [b for _n, b in self.posts if "**Agent claim" in b]
        if (
            body is None
            and "issues/12/comments" in joined
            and claim_posts
            and not self._competitor_shown
        ):
            self._competitor_shown = True
            competitor = {
                "id": 881_002,
                "body": claim_body("FOREIGN-TOKEN-1234567890"),
                "user": {"login": "alice"},
                "author_association": "MEMBER",
                "created_at": _iso_hours_ago(1.0),
                "html_url": f"https://github.com/{self.repo}/issues/12#issuecomment-881002",
            }
            return (0, json.dumps([*self._visible(12), competitor]), "")
        return super().__call__(cmd)


def _token(posts) -> str | None:
    for _number, body in posts:
        match = re.search(r"session=([A-Za-z0-9-]+)", body)
        if match:
            return match.group(1)
    return None


def test_recovery_rereads_before_release_post() -> None:
    fake = _TimeoutRecoveryFake()
    _code, output, _err = _run(fake)
    details = _details(output)

    assert fake.events.index("recovery-read") < fake.events.index("recovery-release"), fake.events
    assert len(details.get("released", [])) == 1, f"successful recovery URL missing: {details}"
    assert "issues/12#issuecomment-" in details["released"][0]


def test_recovery_does_not_release_when_own_claim_is_absent() -> None:
    fake = _TimeoutRecoveryFake(lands=False)
    _code, output, _err = _run(fake)
    details = _details(output)

    assert "recovery-release" not in fake.events, f"released without a visible own claim: {fake.events}"
    assert details.get("unknown_result_issues") == [12], details


def test_recovery_release_failure_discloses_unknown_issue() -> None:
    fake = _TimeoutRecoveryFake()
    fake.fail_release_for = {12}
    _code, output, _err = _run(fake)
    details = _details(output)

    assert details.get("unknown_result_issues") == [12], details
    assert not details.get("released"), f"failed release reported as successful: {details}"


def test_first_wave_release_does_not_hide_timed_out_retry_claim() -> None:
    fake = _TimeoutRecoveryFake()
    fake.retry_timeout = True
    _code, output, _err = _run(fake)
    details = _details(output)
    token = _token(fake.posts)
    releases = [body for number, body in fake.posts if number == 12 and "**Claim released" in body]

    assert fake.claim_posts == 2, f"expected the retry post to time out: {fake.events}"
    assert len(releases) == 2, f"retry claim needs its own release after the first-wave release: {fake.posts}"
    assert token and all(f"session={token}" in body for body in releases)
    assert details.get("released") and "issues/12#issuecomment-" in details["released"][0], details


def test_already_released_wave_does_not_mask_invisible_retry() -> None:
    fake = _TimeoutRecoveryFake()
    fake.retry_timeout = True
    fake.retry_lands = False  # retry post times out and never lands
    _code, output, _err = _run(fake)
    details = _details(output)
    releases = [body for number, body in fake.posts if number == 12 and "**Claim released" in body]

    assert fake.claim_posts == 2, f"expected the retry post to time out: {fake.events}"
    assert len(releases) == 1, f"only the first-wave release should post; posts: {fake.posts}"
    assert "recovery-release" not in fake.events, f"recovery posted a duplicate release: {fake.events}"
    assert details.get("unknown_result_issues") == [12], details
    assert not details.get("released"), f"already-released wave masked as released: {details}"


def test_foreign_token_claim_is_not_treated_as_own_on_recovery() -> None:
    fake = _TimeoutRecoveryFake(lands=False)
    fake.inject_foreign_on_recovery = True
    _code, output, _err = _run(fake)
    details = _details(output)

    assert "recovery-release" not in fake.events, f"released a foreign claim as own: {fake.events}"
    assert details.get("unknown_result_issues") == [12], details
    assert not details.get("released"), details


def test_loss_loop_released_excludes_unreleased_post() -> None:
    fake = _SettleLossReleaseFailFake()
    _code, output, _err = _run(fake)
    env = json.loads(output)
    details = _details(output)

    assert (env.get("data") or {}).get("outcome") == "lost_race", env
    unreleased = details.get("unreleased_comments") or []
    assert len(unreleased) == 1, f"expected one unreleased comment: {details}"
    assert "issues/12#issuecomment-" in unreleased[0], details
    assert unreleased[0] not in (details.get("released") or []), (
        f"unreleased URL reported as released: {details}"
    )
    assert not details.get("released"), f"sole wave entry was unreleased: {details}"


def test_loss_loop_with_unreleased_does_not_retry() -> None:
    fake = _SettleLossReleaseFailFake()
    _code, output, _err = _run(fake)
    env = json.loads(output)
    details = _details(output)
    claim_posts = [b for _n, b in fake.posts if "**Agent claim" in b]

    assert (env.get("data") or {}).get("outcome") == "lost_race", env
    assert len(claim_posts) == 1, f"retry wave posted after unreleased loss: {fake.posts}"
    assert details.get("unreleased_comments"), f"unreleased not disclosed: {details}"
    assert "issues/12#issuecomment-" in details["unreleased_comments"][0], details


def test_partial_post_failure_with_failed_release_excludes_unreleased_from_released() -> None:
    """FB-005 first site: the first post lands, the second post fails with a
    non-timeout error, and the rollback release of the first post also fails.
    The stranded first-post URL must appear in ``unreleased_comments`` and
    must NOT appear in ``released`` (pre-fix code extended ``released`` from
    the whole wave unconditionally)."""
    base = _LiveCmdTest()
    base.setUp()
    try:
        fake = FakeGh()
        fake.fail_posts_for = {13}
        fake.fail_release_for = {12}
        with _patched_gh(base, "FB-005", fake):
            code, output, _err = _run_cli(
                ["claim", "12", "13", "--settle-seconds", "0.05", "--repo", REPO, "--format", "json"]
            )
        env = json.loads(output)
        details = (env.get("data") or {}).get("details") or {}
        assert (env.get("data") or {}).get("outcome") == "taken", env
        assert code == 4, f"non-timeout post failure must exit 4 (taken), got {code}"
        assert details.get("failed_issue") == 13, details
        assert "unknown_result_issues" not in details, details
        unreleased = details.get("unreleased_comments") or []
        assert len(unreleased) == 1, f"expected one unreleased comment: {details}"
        assert "issues/12#issuecomment-" in unreleased[0], details
        assert unreleased[0] not in (details.get("released") or []), (
            f"unreleased URL reported as released: {details}"
        )
        assert not details.get("released"), f"sole wave entry was unreleased: {details}"
    finally:
        base.doCleanups()


def test_non_timeout_post_failure_is_taken_without_unknown_result() -> None:
    base = _LiveCmdTest()
    base.setUp()
    try:
        fake = FakeGh()
        fake.fail_posts_for = {12}
        with _patched_gh(base, "AA-201-nontimeout", fake):
            code, output, _err = _run_cli(
                ["claim", "12", "--settle-seconds", "0.05", "--repo", REPO, "--format", "json"]
            )
        env = json.loads(output)
        details = (env.get("data") or {}).get("details") or {}
        assert (env.get("data") or {}).get("outcome") == "taken", env
        assert code == 4, f"non-timeout post failure must exit 4 (taken), got {code}"
        assert details.get("failed_issue") == 12, details
        assert "unknown_result_issues" not in details, details
        assert fake.posts == [], f"no recovery/release should be attempted: {fake.posts}"
    finally:
        base.doCleanups()
