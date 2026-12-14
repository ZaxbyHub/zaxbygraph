"""Issue #161 AC1: Git discovery subprocesses have finite deadlines."""

from __future__ import annotations

import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from zaxbygraph.cli import main
from zaxbygraph.paths import resolve_db
from zaxbygraph.repo import (
    GitDiscoveryTimeout,
    RepoError,
    remote_info,
    resolve_repo,
    slug_from_git,
)


def _assert_finite_timeout(test: unittest.TestCase, timeout: object) -> None:
    test.assertIsInstance(timeout, (int, float))
    test.assertGreater(timeout, 0)
    test.assertLessEqual(timeout, 30)


class GitDiscoveryTimeoutTests(unittest.TestCase):
    def _expire(self, argv: list[str], **kwargs: object) -> None:
        timeout = kwargs.get("timeout", 1)
        raise subprocess.TimeoutExpired(argv, timeout)

    def test_resolver_uses_main_legacy_or_fails_closed_on_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cwd = root / "worktree"
            cwd.mkdir()
            main = root / "main"
            legacy = main / ".zaxbygraph" / "history.db"
            legacy.parent.mkdir(parents=True)
            legacy.touch()
            store = root / "external" / "history.db"
            common_git_dir = main / ".git"
            response = subprocess.CompletedProcess(
                ["git"], 0, stdout=str(common_git_dir) + "\n"
            )

            with (
                patch.dict("os.environ", {"ZAXBYGRAPH_DB": ""}),
                patch("zaxbygraph.paths._cwd_origin_host", return_value=None),
                patch("zaxbygraph.paths.store_db_path", return_value=store),
                patch("zaxbygraph.paths._legacy_has_repo", return_value=True),
                patch("zaxbygraph.paths.subprocess.run", return_value=response) as run,
            ):
                resolved, _chain = resolve_db("acme/widget", cwd=cwd)

            self.assertEqual(resolved, legacy)
            _assert_finite_timeout(self, run.call_args.kwargs.get("timeout"))

            with (
                patch.dict("os.environ", {"ZAXBYGRAPH_DB": ""}),
                patch("zaxbygraph.paths._cwd_origin_host", return_value=None),
                patch("zaxbygraph.paths.store_db_path", return_value=store),
                patch("zaxbygraph.paths._legacy_has_repo", return_value=True),
                patch("zaxbygraph.paths.subprocess.run", side_effect=self._expire) as run,
            ):
                with self.assertRaisesRegex(RepoError, "timed out.*--db PATH"):
                    resolve_db("acme/widget", cwd=cwd)

            _assert_finite_timeout(self, run.call_args.kwargs.get("timeout"))

    def test_explicit_env_and_existing_store_bypass_common_root_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            explicit = cwd / "explicit.db"
            env_db = cwd / "environment.db"
            store = cwd / "store.db"
            store.touch()

            with (
                patch("zaxbygraph.paths.subprocess.run", side_effect=AssertionError("Git launched")),
                patch.dict("os.environ", {"ZAXBYGRAPH_DB": ""}),
                patch("zaxbygraph.paths._cwd_origin_host", return_value=None),
                patch("zaxbygraph.paths.store_db_path", return_value=store),
            ):
                self.assertEqual(
                    resolve_db("acme/widget", cwd=cwd, explicit=explicit)[0], explicit
                )
                with patch.dict("os.environ", {"ZAXBYGRAPH_DB": str(env_db)}):
                    self.assertEqual(resolve_db("acme/widget", cwd=cwd)[0], env_db)
                self.assertEqual(resolve_db("acme/widget", cwd=cwd)[0], store)

    def test_origin_timeout_does_not_choose_github_store_namespace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            with (
                patch.dict("os.environ", {"ZAXBYGRAPH_DB": ""}),
                patch("zaxbygraph.repo.subprocess.run", side_effect=self._expire) as run,
                patch("zaxbygraph.paths.store_db_path") as store_path,
            ):
                with self.assertRaisesRegex(GitDiscoveryTimeout, "timed out.*--db PATH"):
                    resolve_db("acme/widget", cwd=cwd)

            _assert_finite_timeout(self, run.call_args.kwargs.get("timeout"))
            self.assertEqual(run.call_count, 1)
            store_path.assert_not_called()

    def test_missing_origin_keeps_default_host_store_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            store = cwd / "store" / "history.db"
            no_origin = subprocess.CompletedProcess(["git"], 128, stdout="")
            with (
                patch.dict("os.environ", {"ZAXBYGRAPH_DB": ""}),
                patch("zaxbygraph.repo.subprocess.run", return_value=no_origin),
                patch("zaxbygraph.paths.store_db_path", return_value=store) as store_path,
            ):
                resolved, _chain = resolve_db("acme/widget", cwd=cwd)

            self.assertEqual(resolved, store)
            store_path.assert_called_once_with("github.com", "acme/widget")

    def test_cli_resolution_timeouts_are_typed_and_do_not_create_stores(self) -> None:
        commands = (
            ("sync", ["sync", "--repo", "acme/widget", "--format", "json"]),
            ("init", ["init", "--repo", "acme/widget", "--format", "json"]),
            (
                "snapshot publish",
                ["snapshot", "publish", "--repo", "acme/widget",
                 "--format", "json", "./snapshot"],
            ),
            (
                "snapshot pull",
                ["snapshot", "pull", "--repo", "acme/widget",
                 "--format", "json", "./snapshot"],
            ),
            ("where", ["where", "--repo", "acme/widget", "--format", "json"]),
            ("status", ["status", "--repo", "acme/widget", "--format", "json"]),
        )
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            for name, argv in commands:
                with self.subTest(command=name):
                    stdout = io.StringIO()
                    stderr = io.StringIO()
                    with (
                        patch.dict(
                            "os.environ",
                            {"ZAXBYGRAPH_DB": "", "ZAXBYGRAPH_HOME": str(home)},
                        ),
                        patch("zaxbygraph.paths.subprocess.run",
                              side_effect=self._expire) as run,
                        redirect_stdout(stdout),
                        redirect_stderr(stderr),
                    ):
                        exit_code = main(argv)

                    self.assertEqual(exit_code, 2)
                    payload = json.loads(stdout.getvalue())
                    self.assertIs(payload["ok"], False)
                    self.assertEqual(payload["error"]["code"], "bad_request")
                    self.assertIn("timed out", payload["error"]["message"])
                    self.assertIn("--db PATH", payload["error"]["message"])
                    self.assertEqual(payload["repo"], "acme/widget")
                    self.assertIn("timed out", stderr.getvalue())
                    self.assertEqual(run.call_count, 1)
                    _assert_finite_timeout(
                        self, run.call_args.kwargs.get("timeout")
                    )
                    self.assertFalse(home.exists(), "resolution failure must not create the selected store")

    def test_non_repo_git_result_keeps_would_be_store_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            store = cwd / "missing" / "history.db"
            response = subprocess.CompletedProcess(["git"], 128, stdout="")
            with (
                patch.dict("os.environ", {"ZAXBYGRAPH_DB": ""}),
                patch("zaxbygraph.paths._cwd_origin_host", return_value=None),
                patch("zaxbygraph.paths.store_db_path", return_value=store),
                patch("zaxbygraph.paths.subprocess.run", return_value=response),
            ):
                resolved, _chain = resolve_db("acme/widget", cwd=cwd)
            self.assertEqual(resolved, store)

    def test_slug_from_git_reports_timeout_as_repo_error(self) -> None:
        with patch("zaxbygraph.repo.subprocess.run", side_effect=self._expire) as run:
            with self.assertRaises(RepoError):
                slug_from_git(Path("/offline/repo"))

        _assert_finite_timeout(self, run.call_args.kwargs.get("timeout"))

    def test_remote_info_reports_timeout_as_repo_error(self) -> None:
        with patch("zaxbygraph.repo.subprocess.run", side_effect=self._expire) as run:
            with self.assertRaises(RepoError):
                remote_info(Path("/offline/repo"))

        _assert_finite_timeout(self, run.call_args.kwargs.get("timeout"))

    def test_explicit_repo_selection_does_not_launch_git(self) -> None:
        with patch("zaxbygraph.repo.subprocess.run", side_effect=AssertionError("Git launched")), \
                patch("zaxbygraph.paths.subprocess.run", side_effect=AssertionError("Git launched")):
            self.assertEqual(resolve_repo("Acme/Widget", Path("/offline/repo")), "acme/widget")


    def test_doctor_consolidation_aborts_before_adopting_when_legacy_scan_times_out(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cwd = root / "checkout"
            cwd.mkdir()
            candidate = root / "scan" / "history.db"
            candidate.parent.mkdir()
            candidate.touch()
            store = root / "store" / "history.db"
            candidate_entry = {
                "path": str(candidate),
                "items": 4,
                "garbled": 0,
                "complete": True,
                "issues_since": "2026-01-01T00:00:00Z",
                "listing_floor_active": False,
                "unreadable": False,
                "_selection_class": "complete",
                "_selection_key": "2026-01-01T00:00:00Z",
                "_selection_unknown_watermark": False,
            }
            stdout = io.StringIO()
            stderr = io.StringIO()
            with (
                patch.dict("os.environ", {"ZAXBYGRAPH_DB": ""}),
                patch("zaxbygraph.cli.Path.cwd", return_value=cwd),
                patch("zaxbygraph.paths.subprocess.run", side_effect=self._expire) as run,
                patch("zaxbygraph.doctor.inspect", side_effect=[None, candidate_entry]),
                patch("zaxbygraph.doctor.consolidate", return_value=(4, 0, [])) as adopt,
                redirect_stdout(stdout),
                redirect_stderr(stderr),
            ):
                exit_code = main([
                    "doctor", "--repo", "acme/widget", "--db", str(store),
                    "--consolidate", "--scan", str(candidate.parent), "--format", "json",
                ])

            self.assertEqual(exit_code, 2)
            payload = json.loads(stdout.getvalue())
            self.assertIs(payload["ok"], False)
            self.assertEqual(payload["error"]["code"], "bad_request")
            self.assertIn("timed out", payload["error"]["message"])
            self.assertIn("retry", payload["error"]["message"])
            self.assertEqual(payload["db"], str(store))
            adopt.assert_not_called()
            self.assertFalse(store.parent.exists())
            _assert_finite_timeout(self, run.call_args.kwargs.get("timeout"))

    def test_doctor_reports_partial_legacy_inventory_without_consolidating(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "explicit.db"
            candidate = store.parent / "scan.db"
            candidate.touch()
            stdout = io.StringIO()
            with (
                patch("zaxbygraph.paths.subprocess.run", side_effect=self._expire),
                patch("zaxbygraph.doctor.scan_skill_copies", return_value={}),
                redirect_stdout(stdout),
                redirect_stderr(io.StringIO()),
            ):
                exit_code = main([
                    "doctor", "--repo", "acme/widget", "--db", str(store),
                    "--scan", str(candidate), "--format", "json",
                ])
            self.assertEqual(exit_code, 0)
            payload = json.loads(stdout.getvalue())
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["db"], str(store))
            self.assertIn("timed out", payload["data"]["legacy_scan_error"])
            self.assertIn(str(candidate), [row["path"] for row in payload["data"]["scanned"]])
            self.assertFalse(store.exists())

    def test_where_reports_unknown_legacy_inventory_on_timeout_with_explicit_store(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cwd = root / "checkout"
            cwd.mkdir()
            selected = root / "explicit.db"
            stdout = io.StringIO()
            with (
                patch.dict("os.environ", {"ZAXBYGRAPH_DB": ""}),
                patch("zaxbygraph.cli.Path.cwd", return_value=cwd),
                patch("zaxbygraph.paths.subprocess.run", side_effect=self._expire) as run,
                redirect_stdout(stdout),
                redirect_stderr(io.StringIO()),
            ):
                exit_code = main([
                    "where", "--repo", "acme/widget", "--db", str(selected),
                    "--format", "json",
                ])

            self.assertEqual(exit_code, 0)
            payload = json.loads(stdout.getvalue())
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["db"], str(selected))
            self.assertEqual(payload["data"]["serving"], str(selected))
            self.assertIn("timed out", payload["data"]["legacy_scan_error"])
            self.assertEqual(run.call_count, 1)
            for call in run.call_args_list:
                _assert_finite_timeout(self, call.kwargs.get("timeout"))


if __name__ == "__main__":
    unittest.main()
