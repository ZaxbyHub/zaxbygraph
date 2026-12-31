"""Offline negative controls for the opt-in named release flow."""

import json
import re

from test_claim_cmd import (
    FakeGh,
    REPO,
    _LiveCmdTest,
    _outcome,
    _patched_gh,
    _run_cli,
    claim_body,
    release_body,
)


TOKEN = "NAMED-RELEASE-CONTROL-TOKEN-12345"


class _FailCommentRead(FakeGh):
    def __init__(self, number: int) -> None:
        super().__init__()
        self.fail_number = number

    def __call__(self, cmd):
        parts = [str(arg) for arg in cmd]
        if f"issues/{self.fail_number}/comments" in " ".join(parts):
            self.calls.append(parts)
            return (1, "", "gh: simulated comment read failure")
        return super().__call__(parts)


class TestReleaseNamedControls(_LiveCmdTest):
    def _release_args(
        self,
        numbers=(5,),
        *,
        token=TOKEN,
        all_named=True,
        tokenless=False,
    ):
        args = ["release", *(str(number) for number in numbers)]
        if tokenless:
            args.append("--tokenless")
        else:
            args.extend(["--token", token if token is not None else ""])
        if all_named:
            args.append("--all-named")
        args.extend(["--repo", REPO, "--format", "json"])
        return args

    def _run_release(
        self,
        fake,
        numbers=(5,),
        *,
        token=TOKEN,
        all_named=True,
        tokenless=False,
    ):
        with _patched_gh(self, "named release control", fake):
            return _run_cli(
                self._release_args(
                    numbers,
                    token=token,
                    all_named=all_named,
                    tokenless=tokenless,
                )
            )

    @staticmethod
    def _release_posts(fake):
        return [number for number, body in fake.posts if "**Claim released" in body]

    def _assert_no_sync_call(self, fake):
        self.assertFalse(
            any("sync" in " ".join(call).lower() for call in fake.calls),
            f"live claim path unexpectedly invoked sync: {fake.calls}",
        )

    def test_all_named_rejects_bad_shapes_before_github_reads(self):
        cases = (
            ("missing seed", (), TOKEN, False),
            ("zero seed", (0,), TOKEN, False),
            ("multiple seeds", (5, 6), TOKEN, False),
            ("tokenless", (5,), None, True),
            ("empty token", (5,), "", False),
        )
        for label, numbers, token, tokenless in cases:
            with self.subTest(label=label):
                fake = FakeGh()
                before = self._db_sha()
                code, out, err = self._run_release(
                    fake,
                    numbers,
                    token=token,
                    tokenless=tokenless,
                )
                self.assertNotEqual(code, 0, (out, err))
                self.assertEqual(fake.calls, [], "invalid CLI shape must fail before GitHub reads")
                self.assertEqual(fake.posts, [])
                self.assertEqual(self._db_sha(), before)

    def test_default_release_remains_seed_scoped_without_a_database_or_sync(self):
        fake = FakeGh()
        fake.add_comment(5, claim_body(TOKEN, (5, 6)), author="me")
        fake.add_comment(6, claim_body(TOKEN, (5, 6)), author="me")
        self.db_path.unlink()

        code, out, err = self._run_release(fake, all_named=False)

        self.assertEqual(code, 0, (out, err))
        self.assertEqual(self._release_posts(fake), [5])
        self.assertFalse(self.db_path.exists(), "live release must not create a corpus")
        self._assert_no_sync_call(fake)

    def test_success_hint_is_sorted_deduplicated_and_does_not_run_sync(self):
        fake = FakeGh()
        self.db_path.unlink()
        args = [
            "claim",
            "6",
            "5",
            "6",
            "--settle-seconds",
            "0",
            "--repo",
            REPO,
            "--format",
            "json",
        ]
        with _patched_gh(self, "sorted success hint", fake):
            code, out, err = _run_cli(args)

        self.assertEqual(code, 0, (out, err))
        env = json.loads(out)
        self.assertEqual(_outcome(env), "claimed")
        hint = re.search(r"sync --numbers(?:=|\s+)([0-9, ]+)", json.dumps(env))
        self.assertIsNotNone(hint, f"successful claim should include its refresh hint: {env}")
        self.assertEqual(
            [int(number) for number in re.findall(r"\d+", hint.group(1))],
            [5, 6],
        )
        self.assertEqual(sorted(number for number, _ in fake.posts), [5, 6])
        self.assertFalse(self.db_path.exists(), "claim hint must not require or create a corpus")
        self._assert_no_sync_call(fake)

    def test_named_release_preflights_the_whole_group_before_any_post(self):
        fake = _FailCommentRead(6)
        fake.add_comment(5, claim_body(TOKEN, (5, 6)), author="me")
        fake.add_comment(6, claim_body(TOKEN, (5, 6)), author="me")
        before = self._db_sha()

        code, out, err = self._run_release(fake)

        self.assertNotEqual(code, 0, (out, err))
        self.assertEqual(fake.posts, [], "a later candidate read failure must block every release post")
        data = json.loads(out).get("data") or {}
        unreleased = data["not_released"]
        self.assertIn(5, unreleased, f"seed should remain in the known unreleased set: {data}")
        self.assertIn(6, unreleased, f"unread candidate should remain unreleased: {data}")
        self._assert_no_sync_call(fake)
        self.assertEqual(self._db_sha(), before)

    def test_named_release_refuses_a_transferred_member_before_posting(self):
        class TransferredMember(FakeGh):
            def __call__(self, cmd):
                code, out, err = super().__call__(cmd)
                if code == 0 and f"repos/{REPO}/issues/6" in cmd:
                    issue = json.loads(out)
                    issue["html_url"] = "https://github.com/other/receiver/issues/6"
                    return code, json.dumps(issue), err
                return code, out, err

        fake = TransferredMember()
        fake.add_comment(5, claim_body(TOKEN, (5, 6)), author="me")
        fake.add_comment(6, claim_body(TOKEN, (5, 6)), author="me")
        code, out, err = self._run_release(fake)

        self.assertNotEqual(code, 0, (out, err))
        self.assertEqual(fake.posts, [], "a foreign issue identity must stop the entire release")
        self.assertEqual(json.loads(out)["data"]["not_released"], [5, 6])
        self._assert_no_sync_call(fake)

    def test_named_release_requires_exact_token_and_a_live_trusted_self_named_seed(self):
        cases = ("near token", "untrusted seed", "released seed", "expired seed", "seed omits itself")
        for label in cases:
            with self.subTest(label=label):
                fake = FakeGh()
                requested_token = TOKEN
                seed_named = (5, 6)
                seed_author = "me"
                association = "MEMBER"
                seed_age = 4.0

                if label == "near token":
                    requested_token = TOKEN + "-suffix"
                elif label == "untrusted seed":
                    seed_author = "rando"
                    association = "CONTRIBUTOR"
                elif label == "expired seed":
                    seed_age = 200.0
                elif label == "seed omits itself":
                    seed_named = (6,)

                fake.add_comment(
                    5,
                    claim_body(TOKEN, seed_named),
                    author=seed_author,
                    association=association,
                    hours_ago=seed_age,
                )
                fake.add_comment(6, claim_body(TOKEN, (5, 6)), author="me")
                if label == "released seed":
                    fake.add_comment(
                        5,
                        release_body(TOKEN),
                        author="me",
                        hours_ago=3.0,
                    )

                code, out, err = self._run_release(fake, token=requested_token)

                self.assertNotEqual(code, 0, (out, err))
                self.assertEqual(fake.posts, [], "an invalid seed must never authorize target posts")
                self._assert_no_sync_call(fake)

    def test_conflicting_active_groups_on_the_seed_are_refused(self):
        fake = FakeGh()
        fake.add_comment(5, claim_body(TOKEN, (5, 6)), author="me", hours_ago=4.0)
        fake.add_comment(5, claim_body(TOKEN, (5, 7)), author="me", hours_ago=3.0)
        fake.add_comment(6, claim_body(TOKEN, (5, 6)), author="me")
        fake.add_comment(7, claim_body(TOKEN, (5, 7)), author="me")

        code, out, err = self._run_release(fake)

        self.assertNotEqual(code, 0, (out, err))
        self.assertEqual(fake.posts, [], "ambiguous seed groups must be refused before posting")

    def test_named_release_uses_only_the_seed_group_and_needs_no_database(self):
        fake = FakeGh()
        fake.add_comment(5, claim_body(TOKEN, (5, 6, 6)), author="me")
        fake.add_comment(6, claim_body(TOKEN, (6, 8)), author="me")
        fake.add_comment(8, claim_body(TOKEN, (8,)), author="me")
        self.db_path.unlink()

        code, out, err = self._run_release(fake)

        self.assertEqual(code, 0, (out, err))
        self.assertEqual(self._release_posts(fake), [5, 6])
        self.assertNotIn(8, self._release_posts(fake), "target groups must not trigger a second hop")
        self.assertFalse(self.db_path.exists(), "named release must not create or require a corpus")
        self._assert_no_sync_call(fake)

    def test_inactive_skip_and_partial_post_failure_are_reported_separately(self):
        for fail_release in (False, True):
            with self.subTest(fail_release=fail_release):
                fake = FakeGh()
                fake.add_comment(5, claim_body(TOKEN, (5, 6, 7, 8)), author="me")
                fake.add_comment(6, claim_body(TOKEN, (5, 6, 7, 8)), author="me")
                fake.add_comment(
                    7,
                    claim_body(TOKEN, (5, 6, 7, 8)),
                    author="me",
                    hours_ago=4.0,
                )
                fake.add_comment(7, release_body(TOKEN), author="me", hours_ago=3.0)
                fake.add_comment(
                    8,
                    claim_body(TOKEN, (5, 6, 7, 8)),
                    author="rando",
                    association="CONTRIBUTOR",
                )
                if fail_release:
                    fake.fail_release_for.add(6)

                code, out, err = self._run_release(fake)
                data = json.loads(out).get("data") or {}
                not_released = data["not_released"]
                self.assertIn(7, not_released, f"inactive named target must be reported: {data}")
                self.assertIn(8, not_released, f"untrusted named target must be reported: {data}")

                if fail_release:
                    self.assertNotEqual(code, 0, (out, err))
                    self.assertEqual(self._release_posts(fake), [5])
                    self.assertIn(6, not_released, f"failed post must be reported: {data}")
                else:
                    self.assertEqual(code, 0, (out, err))
                    self.assertEqual(self._release_posts(fake), [5, 6])
                self._assert_no_sync_call(fake)
