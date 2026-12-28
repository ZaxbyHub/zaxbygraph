"""Focused worker-side cooperative claim cancellation controls."""
import contextlib
import io
import unittest
from unittest import mock

from zaxbygraph import claims


TOKEN = "abcdefghijklmnop"
CFG = dict(claims.CLAIMS_DEFAULTS)


class ClaimCancellationControls(unittest.TestCase):
    def setUp(self):
        self.cancel = claims.ClaimCancellation()
        self.calls = []
        self.patches = [
            mock.patch.object(claims, "_resolve_login_trust", return_value=(True, {})),
            mock.patch.object(claims, "_hold_snapshot", return_value=({}, [], {})),
            mock.patch.object(claims, "_mint_token", return_value=TOKEN),
        ]
        for patch in self.patches:
            patch.start()
            self.addCleanup(patch.stop)

    def post(self, runner, repo, number, body):
        self.calls.append((repo, number, body))
        return {"id": len(self.calls), "created_at": "2026-01-01T00:00:00Z"}

    def run_claim(self, numbers=(1, 2)):
        return claims.take_claims("owner/repo", list(numbers), CFG,
                                  run_gh=lambda argv: (0, "{}", ""),
                                  cancellation=self.cancel)

    def releases(self):
        return [(repo, n, body) for repo, n, body in self.calls
                if body.startswith(CFG["release_prefix"])]

    def test_cancel_before_start_has_no_calls(self):
        self.cancel.cancel()
        with mock.patch.object(claims, "_post_comment", side_effect=self.post):
            with self.assertRaises(claims.ClaimCancelled):
                self.run_claim()
            self.cancel.cleanup()
        self.assertEqual(self.calls, [])

    def test_cancel_during_post_records_late_success_and_stops_batch(self):
        def post(runner, repo, number, body):
            result = self.post(runner, repo, number, body)
            if not body.startswith(CFG["release_prefix"]) and number == 2:
                self.cancel.cancel()
            return result

        with mock.patch.object(claims, "_post_comment", side_effect=post):
            with self.assertRaises(claims.ClaimCancelled):
                self.run_claim((1, 2, 3))
            self.cancel.cleanup()
            self.cancel.cleanup()
        self.assertEqual([n for _, n, _ in self.releases()], [1, 2])
        self.assertTrue(all("session=" + TOKEN in b for _, _, b in self.releases()))
        self.assertTrue(all(repo == "owner/repo" for repo, _, _ in self.calls))

    def test_cleanup_continues_after_failure_and_retries_only_failure(self):
        attempts = []
        def post(runner, repo, number, body):
            attempts.append(number)
            if number == 1 and attempts.count(1) == 1:
                raise claims._GhFailure("failure")
            return {}
        self.cancel._record(None, "owner/repo", 1, TOKEN, CFG)
        self.cancel._record(None, "owner/repo", 2, TOKEN, CFG)
        with mock.patch.object(claims, "_post_comment", side_effect=post):
            with contextlib.redirect_stderr(io.StringIO()):
                self.cancel.cleanup()
                self.cancel.cleanup()
                self.cancel.cleanup()
        self.assertEqual(attempts, [1, 2, 1])

    def test_partial_failure_compensation_is_not_repeated(self):
        def post(runner, repo, number, body):
            if number == 2 and not body.startswith(CFG["release_prefix"]):
                raise claims._GhFailure("refused")
            return self.post(runner, repo, number, body)
        with mock.patch.object(claims, "_post_comment", side_effect=post):
            outcome, _, _ = self.run_claim()
            self.cancel.cleanup()
        self.assertEqual(outcome, "taken")
        self.assertEqual([n for _, n, _ in self.releases()], [1])

    def test_exception_after_partial_post_leaves_ledger_for_worker(self):
        def post(runner, repo, number, body):
            if number == 2 and not body.startswith(CFG["release_prefix"]):
                raise RuntimeError("unexpected")
            return self.post(runner, repo, number, body)
        with mock.patch.object(claims, "_post_comment", side_effect=post):
            with self.assertRaises(RuntimeError):
                self.run_claim()
            self.cancel.cleanup()
        self.assertEqual([n for _, n, _ in self.releases()], [1])

    def test_cancel_first_settle_releases_all_posts(self):
        def stop(_seconds):
            self.cancel.cancel()
            raise claims.ClaimCancelled()
        with mock.patch.object(claims, "_post_comment", side_effect=self.post), \
             mock.patch.object(self.cancel, "_wait", side_effect=stop):
            with self.assertRaises(claims.ClaimCancelled):
                self.run_claim()
            self.cancel.cleanup()
        self.assertEqual([n for _, n, _ in self.releases()], [1, 2])

    def test_cancel_retry_backoff_does_not_release_compensated_wave_twice(self):
        waits = []
        def stop(_seconds):
            waits.append(1)
            if len(waits) == 2:
                self.cancel.cancel()
                raise claims.ClaimCancelled()
        competing = {"active": True, "token": "other", "created_at": "2025",
                     "comment_id": 1, "author": "other"}
        with mock.patch.object(claims, "_post_comment", side_effect=self.post), \
             mock.patch.object(self.cancel, "_wait", side_effect=stop), \
             mock.patch.object(claims, "_issue_comments", return_value=[]), \
             mock.patch.object(claims, "_live_claims_for_issue",
                               return_value=[competing]):
            with self.assertRaises(claims.ClaimCancelled):
                self.run_claim((1,))
            self.cancel.cleanup()
        self.assertEqual([n for _, n, _ in self.releases()], [1])

    def test_successful_post_with_bad_json_is_compensated(self):
        calls = []
        def runner(argv):
            calls.append(argv)
            if len(calls) == 1:
                return 0, "not-json", ""
            return 0, "{}", ""
        outcome, _, _ = claims.take_claims(
            "owner/repo", [1], CFG, run_gh=runner, cancellation=self.cancel)
        self.cancel.cleanup()
        self.assertEqual(outcome, "taken")
        self.assertEqual(len(calls), 2)
        self.assertIn("session=" + TOKEN, calls[1][-1])
        self.assertIn(CFG["release_prefix"], calls[1][-1])

    def test_cancel_during_retry_settle_only_releases_current_wave(self):
        waits = []
        def wait(_seconds):
            waits.append(1)
            if len(waits) == 3:
                self.cancel.cancel()
                raise claims.ClaimCancelled()
        competing = {"active": True, "token": "other", "created_at": "2025",
                     "comment_id": 1, "author": "other"}
        with mock.patch.object(claims, "_post_comment", side_effect=self.post), \
             mock.patch.object(self.cancel, "_wait", side_effect=wait), \
             mock.patch.object(claims, "_issue_comments", return_value=[]), \
             mock.patch.object(claims, "_live_claims_for_issue",
                               side_effect=[[competing], []]):
            with self.assertRaises(claims.ClaimCancelled):
                self.run_claim((1,))
            self.cancel.cleanup()
        self.assertEqual(len(waits), 3)
        self.assertEqual([n for _, n, _ in self.releases()], [1, 1])


if __name__ == "__main__":
    unittest.main()
