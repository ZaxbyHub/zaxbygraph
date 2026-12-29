"""Verify one-hop release scope and compatibility with explicit release."""

import json

from test_claim_cmd import FakeGh, REPO, _LiveCmdTest, _outcome, _patched_gh, _run_cli, claim_body


class ReleaseGroupSemantics(_LiveCmdTest):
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
