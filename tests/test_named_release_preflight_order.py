"""Regression coverage for named release seed revalidation order."""

import json

from test_claim_cmd import (
    FakeGh,
    REPO,
    _LiveCmdTest,
    _patched_gh,
    _run_cli,
    claim_body,
    release_body,
)


TOKEN = "NAMED-RELEASE-PREFLIGHT-ORDER-TOKEN-12345"


class _SeedReleasedDuringPeerRead(FakeGh):
    def __init__(self, seed: int, peer: int) -> None:
        super().__init__()
        self.seed = seed
        self.peer = peer
        self.seed_mutated = False

    def __call__(self, cmd):
        parts = [str(arg) for arg in cmd]
        result = super().__call__(parts)
        if (
            not self.seed_mutated
            and f"issues/{self.peer}/comments" in " ".join(parts)
        ):
            self.add_comment(
                self.seed,
                release_body(TOKEN),
                author="me",
                hours_ago=1.0,
            )
            self.seed_mutated = True
        return result


class TestNamedReleasePreflightOrder(_LiveCmdTest):
    def _run_named_release(self, fake: FakeGh, seed: int):
        args = [
            "release",
            str(seed),
            "--token",
            TOKEN,
            "--all-named",
            "--repo",
            REPO,
            "--format",
            "json",
        ]
        with _patched_gh(self, "named release preflight ordering", fake):
            return _run_cli(args)

    def _assert_seed_change_refused(self, seed: int, peer: int) -> None:
        fake = _SeedReleasedDuringPeerRead(seed, peer)
        fake.add_comment(seed, claim_body(TOKEN, (seed, peer)), author="me")
        fake.add_comment(peer, claim_body(TOKEN, (seed, peer)), author="me")

        code, out, err = self._run_named_release(fake, seed)

        self.assertTrue(fake.seed_mutated, "peer comment read must release the seed")
        self.assertNotEqual(code, 0, (out, err))
        self.assertEqual(fake.posts, [], "a changed seed must block every release post")
        data = json.loads(out)["data"]
        self.assertEqual(data["outcome"], "taken")
        self.assertEqual(data["details"]["reason"], "seed claim changed during preflight")
        self.assertEqual(data["not_released"], sorted((seed, peer)))

    def test_lower_seed_is_rechecked_after_peer_read_changes_it(self):
        self._assert_seed_change_refused(seed=5, peer=6)

    def test_highest_seed_is_refused_when_peer_read_changes_it(self):
        self._assert_seed_change_refused(seed=6, peer=5)
