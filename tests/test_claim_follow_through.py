"""Offline claim and release follow-through acceptance checks."""
import json
from test_claim_cmd import FakeGh, REPO, _LiveCmdTest, _outcome, _patched_gh, _run_cli, claim_body

class FollowThrough(_LiveCmdTest):
    def test_hint(self):
        fake = FakeGh()
        with _patched_gh(self, "hint", fake):
            code, out, err = _run_cli(["claim", "5", "6", "--settle-seconds", "0.05", "--repo", REPO, "--format", "json"])
        self.assertEqual(code, 0, err)
        env = json.loads(out)
        self.assertEqual(_outcome(env), "claimed")
        text = json.dumps(env)
        assert "sync --numbers" in text, "no sync hint in the claimed answer"
        self.assertRegex(text, r"5[, ]+6")
        self.assertEqual(sorted(n for n, _ in fake.posts), [5, 6])
        self.assertFalse(any("sync" in call for call in fake.calls))

    def test_all_named(self):
        token = "FOLLOW-THROUGH-TOKEN-12345"
        fake = FakeGh()
        fake.add_comment(5, claim_body(token, (5, 6, 7)), author="me")
        fake.add_comment(6, claim_body(token, (5, 6, 7)), author="me")
        fake.add_claim(7, "OTHER-SESSION-TOKEN-12345", author="me")
        with _patched_gh(self, "release named", fake):
            code, out, err = _run_cli(["release", "5", "--token", token, "--all-named", "--repo", REPO, "--format", "json"])
        env = json.loads(out)
        message = (env.get("error") or {}).get("message", "")
        assert "unrecognized arguments: --all-named" not in message + err, message or err
        self.assertEqual(code, 0, (out, err))
        released = [n for n, body in fake.posts if "**Claim released" in body]
        self.assertEqual(sorted(released), [5, 6])
        data = env["data"]
        self.assertIn("not_released", data)
        self.assertIn("7", json.dumps(data["not_released"]))
        self.assertFalse(any("sync" in call for call in fake.calls))

    def test_named_release_matches_default_release_on_closed_member(self):
        token = "FOLLOW-THROUGH-TOKEN-12345"
        for all_named in (False, True):
            with self.subTest(all_named=all_named):
                fake = FakeGh()
                fake.add_comment(5, claim_body(token, (5, 6)), author="me")
                fake.add_comment(6, claim_body(token, (6, 8)), author="me")
                fake.add_comment(8, claim_body(token, (6, 8)), author="me")
                fake.issue_state[6] = "closed"
                args = ["release", "5"]
                args += ["--all-named"] if all_named else ["6"]
                args += ["--token", token, "--repo", REPO, "--format", "json"]
                with _patched_gh(self, "release token semantics", fake):
                    code, out, err = _run_cli(args)
                self.assertEqual(code, 0, (out, err))
                self.assertEqual(_outcome(json.loads(out)), "claimed")
                released = [n for n, body in fake.posts if "**Claim released" in body]
                self.assertEqual(released, [5, 6])

    def test_partial_failure_and_wrong_token(self):
        token = "FOLLOW-THROUGH-TOKEN-12345"
        fake = FakeGh()
        for n in (5, 6):
            fake.add_comment(n, claim_body(token, (5, 6)), author="me")
        fake.fail_release_for.add(6)
        with _patched_gh(self, "partial", fake):
            code, out, err = _run_cli(["release", "5", "--token", token, "--all-named", "--repo", REPO, "--format", "json"])
        self.assertNotEqual(code, 0, (out, err))
        data = json.loads(out)["data"]
        self.assertIn("6", json.dumps(data["not_released"]))
        self.assertEqual([n for n, b in fake.posts if "**Claim released" in b], [5])
        other = FakeGh()
        other.add_comment(5, claim_body(token, (5, 6)), author="me")
        with _patched_gh(self, "wrong token", other):
            code, out, err = _run_cli(["release", "5", "--token", "WRONG-TOKEN-123456789", "--all-named", "--repo", REPO, "--format", "json"])
        self.assertNotEqual(code, 0, (out, err))
        self.assertEqual(other.posts, [])

def test_hint():
    case = FollowThrough("test_hint")
    try:
        case.debug()
    finally:
        case.doCleanups()

def test_all_named():
    case = FollowThrough("test_all_named")
    try:
        case.debug()
    finally:
        case.doCleanups()
