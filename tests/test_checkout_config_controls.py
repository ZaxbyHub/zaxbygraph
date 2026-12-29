"""Supplemental public-CLI controls for checkout-scoped project config (#224)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from unittest import mock

from test_claim_cmd import (
    FakeGh,
    REPO,
    _LiveCmdTest,
    _outcome,
    _patched_gh,
    _run_cli,
)


class CheckoutConfigControls(_LiveCmdTest):
    """Exercise root discovery through real offline Git checkouts and the CLI."""

    def _git_root(self, origin_repo: str = REPO) -> Path:
        git = shutil.which("git")
        if git is None:
            self.skipTest("git is required to make a temporary checkout")
        root = self.root / "checkout with spaces"
        root.mkdir()
        subprocess.run(
            [git, "init", "--quiet", str(root)],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
        subprocess.run(
            [
                git,
                "-C",
                str(root),
                "remote",
                "add",
                "origin",
                f"https://github.com/{origin_repo}.git",
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
        return root

    def _enter(self, directory: Path, *, alternate_case: bool = False) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        if alternate_case and os.name == "nt":
            alias = Path(str(directory).swapcase())
            if alias.exists():
                os.chdir(alias)
                return
        os.chdir(directory)

    @staticmethod
    def _write_config(path: Path, source: str) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
        return path

    def _claim(
        self,
        repo: str = REPO,
        *,
        output_format: str = "json",
        config: Path | None = None,
    ) -> tuple[int, str, str, FakeGh]:
        fake = FakeGh(repo)
        argv = [
            "claim",
            "5",
            "--settle-seconds",
            "0.05",
            "--repo",
            repo,
            "--format",
            output_format,
        ]
        if config is not None:
            argv.extend(["--config", str(config)])
        with _patched_gh(self, "checkout config", fake):
            code, output, error = _run_cli(argv)
        return code, output, error, fake

    def _triage(self, repo: str = REPO, *, config: Path | None = None) -> dict:
        argv = ["triage", "--repo", repo, "--limit", "1", "--format", "json"]
        if config is not None:
            argv.extend(["--config", str(config)])
        code, output, error = _run_cli(argv)
        self.assertEqual(code, 0, f"triage failed: {error}\n{output[:300]}")
        envelope = json.loads(output)
        self.assertIsInstance(envelope.get("data"), dict, envelope)
        return envelope["data"]

    @staticmethod
    def _warning_strings(envelope: dict) -> list[str]:
        result: list[str] = []
        data = envelope.get("data")
        for container in (envelope, data):
            if not isinstance(container, dict):
                continue
            warnings = container.get("warnings")
            if isinstance(warnings, list):
                result.extend(str(value) for value in warnings)
            elif isinstance(warnings, str):
                result.append(warnings)
        return result

    def test_checkout_root_config_applies_to_claims_and_weights_from_nested_cwd(self):
        root = self._git_root()
        project = self._write_config(
            root / ".zaxbygraph.toml",
            "[claims]\nenabled = false\n\n[triage]\nleverage = 3.5\n",
        )
        nested = root / "packages" / "agent tool"
        self._enter(nested, alternate_case=True)
        project_before = project.read_bytes()
        db_before = self._db_sha()

        # The case alias still names the same GitHub repository. The root file
        # must be discovered from this nested path, without a mismatch warning.
        code, output, error, _ = self._claim(REPO.upper())
        self.assertEqual(code, 0, error)
        envelope = json.loads(output)
        self.assertEqual(_outcome(envelope), "not_applicable")
        self.assertFalse(
            any(project.name in warning for warning in self._warning_strings(envelope)),
            envelope,
        )

        triage = self._triage()
        self.assertEqual(triage["weights"]["leverage"], 3.5)
        self.assertEqual(project.read_bytes(), project_before)
        self.assertEqual(self._db_sha(), db_before)

    def test_cwd_config_suppresses_root_without_merging_for_claims_and_weights(self):
        root = self._git_root()
        project = self._write_config(
            root / ".zaxbygraph.toml",
            "[claims]\nenabled = true\nroot_only_claim_key = 7\n"
            "\n[triage]\ndemand = 2.75\nroot_only_weight_key = 8.5\n",
        )
        nested = root / "src" / "nested"
        self._enter(nested)
        cwd_config = self._write_config(
            nested / ".zaxbygraph.toml",
            "[claims]\nenabled = false\n\n[triage]\nleverage = 4.5\n",
        )
        project_before = project.read_bytes()
        cwd_before = cwd_config.read_bytes()
        db_before = self._db_sha()

        code, output, error, _ = self._claim()
        self.assertEqual(code, 0, error)
        envelope = json.loads(output)
        self.assertEqual(_outcome(envelope), "not_applicable")

        triage = self._triage()
        self.assertEqual(triage["weights"]["leverage"], 4.5)
        self.assertEqual(project.read_bytes(), project_before)
        self.assertEqual(cwd_config.read_bytes(), cwd_before)
        self.assertEqual(self._db_sha(), db_before)

    def test_explicit_config_overrides_checkout_root_for_claims_and_weights(self):
        root = self._git_root()
        project = self._write_config(
            root / ".zaxbygraph.toml",
            "[claims]\nenabled = false\n\n[triage]\ndemand = 1.25\n",
        )
        nested = root / "src"
        self._enter(nested)
        explicit = self._write_config(
            self.root / "selected.toml",
            "[claims]\nenabled = true\n\n[triage]\ndemand = 2.75\n",
        )
        project_before = project.read_bytes()
        explicit_before = explicit.read_bytes()
        db_before = self._db_sha()

        code, output, error, fake = self._claim(config=explicit)
        self.assertEqual(code, 0, error)
        envelope = json.loads(output)
        self.assertEqual(_outcome(envelope), "claimed")
        self.assertTrue(fake.posts)

        triage = self._triage(config=explicit)
        self.assertEqual(triage["weights"]["demand"], 2.75)
        self.assertEqual(project.read_bytes(), project_before)
        self.assertEqual(explicit.read_bytes(), explicit_before)
        self.assertEqual(self._db_sha(), db_before)

    def test_intermediate_config_is_ignored_between_cwd_and_checkout_root(self):
        root = self._git_root()
        project = self._write_config(
            root / ".zaxbygraph.toml",
            "[claims]\nenabled = true\n\n[triage]\nleverage = 2.25\n",
        )
        middle = self._write_config(
            root / "packages" / ".zaxbygraph.toml",
            "[claims]\nenabled = false\n\n[triage]\nleverage = 9.75\n",
        )
        nested = root / "packages" / "service" / "src"
        self._enter(nested)
        project_before = project.read_bytes()
        middle_before = middle.read_bytes()
        db_before = self._db_sha()

        code, output, error, fake = self._claim()
        self.assertEqual(code, 0, error)
        envelope = json.loads(output)
        self.assertEqual(_outcome(envelope), "claimed")
        self.assertTrue(fake.posts)

        triage = self._triage()
        self.assertEqual(triage["weights"]["leverage"], 2.25)
        self.assertEqual(project.read_bytes(), project_before)
        self.assertEqual(middle.read_bytes(), middle_before)
        self.assertEqual(self._db_sha(), db_before)

    def test_missing_git_falls_back_to_only_the_cwd_config(self):
        outer = self.root / "outside checkout"
        outer_config = self._write_config(
            outer / ".zaxbygraph.toml",
            "[claims]\nenabled = true\n\n[triage]\nleverage = 9.75\n",
        )
        nested = outer / "nested"
        self._enter(nested)
        cwd_config = self._write_config(
            nested / ".zaxbygraph.toml",
            "[claims]\nenabled = false\n\n[triage]\nleverage = 4.25\n",
        )
        empty_path = self.root / "empty executable path"
        empty_path.mkdir()
        outer_before = outer_config.read_bytes()
        cwd_before = cwd_config.read_bytes()
        db_before = self._db_sha()

        # Make both executable lookup and subprocess PATH search report that
        # Git is unavailable. The CLI must retain its old exact-CWD behavior.
        with mock.patch.dict(os.environ, {"PATH": str(empty_path)}):
            with mock.patch("shutil.which", return_value=None):
                code, output, error, _ = self._claim()
                self.assertEqual(code, 0, error)
                envelope = json.loads(output)
                self.assertEqual(_outcome(envelope), "not_applicable")
                triage = self._triage()

        self.assertEqual(triage["weights"]["leverage"], 4.25)
        self.assertEqual(outer_config.read_bytes(), outer_before)
        self.assertEqual(cwd_config.read_bytes(), cwd_before)
        self.assertEqual(self._db_sha(), db_before)

    def test_repo_mismatch_warning_survives_claim_outcome_in_text_and_json(self):
        root = self._git_root()
        project = self._write_config(
            root / ".zaxbygraph.toml",
            "[claims]\nenabled = false\n",
        )
        self._enter(root / "nested")
        target = "elsewhere/project"
        origin_url = f"https://github.com/{REPO}.git"
        project_before = project.read_bytes()
        db_before = self._db_sha()

        code, output, error, _ = self._claim(target)
        self.assertEqual(code, 0, error)
        envelope = json.loads(output)
        self.assertEqual(_outcome(envelope), "not_applicable")
        warnings = self._warning_strings(envelope)
        self.assertTrue(warnings, envelope)
        warning_text = "\n".join(warnings)
        self.assertIn(str(project.resolve()), warning_text)
        self.assertIn(target, warning_text)
        self.assertNotIn(origin_url, warning_text)

        code, text_output, error, _ = self._claim(target, output_format="text")
        self.assertEqual(code, 0, error)
        self.assertIn(str(project.resolve()), text_output)
        self.assertIn(target, text_output)
        self.assertNotIn(origin_url, text_output)

        self.assertEqual(project.read_bytes(), project_before)
        self.assertEqual(self._db_sha(), db_before)
