"""Acceptance checks for issue #200 (Workstream AA): a claim dated after
the local clock must still gate, and a settle read that cannot see the
session's own post must not answer ``claimed``. RED at base, GREEN after
the fix. Offline FakeGh only; no live claim is posted.
"""

import json

from test_claim_cmd import REPO, FakeGh, _LiveCmdTest, _outcome, _patched_gh, _run_cli


class _ClockLagBase(_LiveCmdTest):
    pass


def test_held_claim() -> None:
    base = _ClockLagBase()
    base.setUp()
    try:
        fake = FakeGh()
        # A trusted foreign claim dated 120 s in the future: GitHub's clock
        # is 120 s ahead of the local wall clock.
        fake.add_claim(5, "foreign-token-1", hours_ago=-120.0 / 3600.0)
        with _patched_gh(base, "AC1", fake):
            code, out, _err = _run_cli(
                ["claim", "5", "--settle-seconds", "0.05", "--repo", REPO, "--format", "json"]
            )
        env = json.loads(out)
        assert code != 0, f"clock lag 120 s: a future-dated held claim must refuse (exit {code}, {out[:200]})"
        assert _outcome(env) == "taken", f"clock lag 120 s: outcome must be taken, got {_outcome(env)}"
        assert fake.posts == [], f"clock lag 120 s: a held claim must post nothing; posts: {fake.posts}"
    finally:
        base.doCleanups()


def test_own_claim_not_visible() -> None:
    class InvisibleFake(FakeGh):
        """Posts succeed but the posted comment never appears in reads."""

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
                return (0, json.dumps(created), "")
            return super().__call__(cmd)

    base = _ClockLagBase()
    base.setUp()
    try:
        fake = InvisibleFake()
        with _patched_gh(base, "AC2", fake):
            code, out, _err = _run_cli(
                ["claim", "5", "--settle-seconds", "0.05", "--repo", REPO, "--format", "json"]
            )
        env = json.loads(out)
        assert code != 0, f"claimed with no visible own claim: exit must be non-zero, got {code} ({out[:200]})"
        assert _outcome(env) != "claimed", "claimed with no visible own claim: outcome must not be claimed"
        assert _outcome(env) == "lost_race", f"invisible own post must lose the race, got {_outcome(env)}"
        details = env.get("data", {}).get("details") or {}
        assert 5 in (details.get("unverified_issues") or []), f"invisible own post must be unverified: {details}"
    finally:
        base.doCleanups()