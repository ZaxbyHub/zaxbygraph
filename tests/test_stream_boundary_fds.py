from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from zaxbygraph.cli import main
from test_output_contract_92_93_e import seed_corpus


REPO_ROOT = Path(__file__).resolve().parents[1]
_LAUNCHER = r'''
import os
import runpy
import sys

mode = sys.argv.pop(1)
if mode == "hang":
    import time

    time.sleep(30)
elif mode == "dup2-fails":
    import errno

    from zaxbygraph.cli import main
    import zaxbygraph.cli as cli_mod

    original_dup2 = os.dup2
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    original_dup2(write_fd, 1)
    os.close(write_fd)
    cli_mod.os.dup2 = lambda *args: (_ for _ in ()).throw(
        OSError(errno.EBADF, "forced dup2 failure")
    )
    try:
        code = main(sys.argv[1:])
        outcome = f"MAIN_RETURNED:{code}"
    except Exception as exc:
        outcome = f"MAIN_RAISED:{type(exc).__name__}:{exc}"
    finally:
        cli_mod.os.dup2 = original_dup2
        try:
            sys.stdout.flush()
        except OSError:
            pass
        try:
            sys.stdout.detach()
        except (AttributeError, OSError, ValueError):
            pass
        safe_stdout = open(os.devnull, "w", encoding="utf-8")
        sys.stdout = safe_stdout
        sys.__stdout__ = safe_stdout
    print(outcome, file=sys.stderr)
    raise SystemExit(0)
elif mode == "repeat-silence-stdout":
    from zaxbygraph.cli import main

    os.close(1)
    first = main(sys.argv[1:])
    os.close(1)
    second = main(sys.argv[1:])
    try:
        sys.stdout.write("after-repeat\\n")
        sys.stdout.flush()
        print("WRITE_OK", file=sys.stderr)
        print(f"CODES:{first},{second}", file=sys.stderr)
        raise SystemExit(0)
    except Exception as exc:
        print(f"WRITE_FAILED:{exc}", file=sys.stderr)
        raise SystemExit(7)
elif mode == "repeat-silence-stderr":
    from zaxbygraph.cli import main

    os.close(2)
    first = main(sys.argv[1:])
    os.close(2)
    second = main(sys.argv[1:])
    print(f"CODES:{first},{second}", file=sys.stdout)
    try:
        sys.stderr.write("after-repeat\\n")
        sys.stderr.flush()
        print("WRITE_OK", file=sys.stdout)
        raise SystemExit(0)
    except Exception as exc:
        print(f"WRITE_FAILED:{exc}", file=sys.stdout)
        raise SystemExit(7)
elif mode.startswith("stdout-") or mode.startswith("stderr-"):
    import errno

    class ConfigurableWriter:
        def __init__(self, failing_operation, number):
            self.failing_operation = failing_operation
            self.number = number

        def write(self, text):
            if self.failing_operation == "write":
                raise OSError(self.number, "forced stream failure")

        def flush(self):
            if self.failing_operation == "flush":
                raise OSError(self.number, "forced stream failure")

    operation, failure, error_name = mode.split("-")
    number = getattr(errno, error_name.upper())
    writer = ConfigurableWriter(failure, number)
    if operation == "stdout":
        sys.stdout = writer
    else:
        sys.stderr = writer

    from zaxbygraph.cli import main

    argv = sys.argv[1:]
    marker = sys.__stderr__ if operation == "stderr" else sys.stderr
    try:
        code = main(argv)
    except OSError as exc:
        if operation == "stdout":
            sys.stdout = open(os.devnull, "w", encoding="utf-8")
        else:
            sys.stderr = sys.__stderr__
        if exc.errno != number:
            raise
        print(f"PROPAGATED:{exc.errno}", file=marker)
        raise SystemExit(0)
    if operation == "stdout":
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    else:
        sys.stderr = sys.__stderr__
    print(f"SWALLOWED:{code}", file=marker)
    raise SystemExit(1)
elif mode == "none-stdout":
    sys.stdout = None
elif mode == "none-both":
    sys.stdout = None
    sys.stderr = None
elif mode == "none-stderr":
    sys.stderr = None
elif mode == "closed-stdout-silence-write":
    from zaxbygraph.cli import main

    os.close(1)
    code = main(sys.argv[1:])
    try:
        sys.stdout.write("after-silence\\n")
        sys.stdout.flush()
    except Exception as exc:
        print(f"WRITE_FAILED: {exc}", file=sys.stderr)
        raise SystemExit(6)
    print("WRITE_OK", file=sys.stderr)
    raise SystemExit(code)
elif mode == "closed-stdout":
    os.close(1)
elif mode == "closed-stderr":
    os.close(2)
elif mode == "dead-stdout-pipe":
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    os.dup2(write_fd, 1)
    os.close(write_fd)

sys.argv = ["zaxbygraph", *sys.argv[1:]]
runpy.run_module("zaxbygraph", run_name="__main__")
'''


class StreamBoundaryFileDescriptorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.temp_dir.name) / "missing.db")

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def run_cli(
        self, mode: str, *args: str, timeout: float = 120
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONPATH"] = os.pathsep.join(
            (str(REPO_ROOT / "src"), str(REPO_ROOT / "tests"))
        )
        return subprocess.run(
            [sys.executable, "-c", _LAUNCHER, mode, *args],
            cwd=REPO_ROOT,
            env=env,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            check=False,
            timeout=timeout,
        )

    def missing_corpus_args(self, *, include_format: bool = True) -> tuple[str, ...]:
        args = (
            "status",
            "--db",
            self.db_path,
            "--repo",
            "acme/widgets",
        )
        return args + (("--format", "json") if include_format else ())

    def assert_no_shutdown_noise(self, result: subprocess.CompletedProcess[str]) -> None:
        combined = result.stdout + result.stderr
        self.assertNotIn("Traceback", combined)
        self.assertNotIn("Exception ignored", combined)

    def test_closed_stdout_keeps_command_exit_without_shutdown_noise(self) -> None:
        result = self.run_cli("closed-stdout", *self.missing_corpus_args())

        self.assertEqual(result.returncode, 3, result.stderr)
        self.assert_no_shutdown_noise(result)

    def test_closed_stderr_keeps_json_envelope_and_command_exit(self) -> None:
        result = self.run_cli("closed-stderr", *self.missing_corpus_args())

        self.assertEqual(result.returncode, 3, result.stderr)
        envelope = json.loads(result.stdout)
        self.assertIs(envelope["ok"], False)
        self.assertEqual(envelope["error"]["code"], "no_corpus")
        self.assertEqual(result.stderr, "")
        self.assert_no_shutdown_noise(result)

    def test_successful_argparse_exits_quietly_with_dead_stdout(self) -> None:
        for args in (("--help",), ("sql", "--help"), ("--version",)):
            with self.subTest(args=args):
                result = self.run_cli("dead-stdout-pipe", *args)

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertEqual(result.stderr, "")
                self.assert_no_shutdown_noise(result)

    def test_live_stream_controls_keep_success_failure_and_usage_contracts(self) -> None:
        success = self.run_cli("live", "--version")
        self.assertEqual(success.returncode, 0, success.stderr)
        self.assertTrue(success.stdout.strip())
        self.assertEqual(success.stderr, "")

        failure = self.run_cli("live", *self.missing_corpus_args())
        self.assertEqual(failure.returncode, 3, failure.stderr)
        self.assertIs(json.loads(failure.stdout)["ok"], False)
        self.assertIn("error:", failure.stderr)

        usage_error = self.run_cli("live", "sql", "--not-a-sql-option")
        self.assertEqual(usage_error.returncode, 2, usage_error.stderr)
        usage_envelope = json.loads(usage_error.stdout)
        self.assertIs(usage_envelope["ok"], False)
        self.assertEqual(usage_envelope["error"]["code"], "bad_request")
        self.assertEqual(usage_error.stderr, "")

    def test_write_os_errors_propagate_for_failure_and_success(self) -> None:
        seeded_db = Path(self.temp_dir.name) / "seeded.db"
        seed_corpus(seeded_db)
        command_args_set = (
            self.missing_corpus_args(),
            (
                "status",
                "--db",
                str(seeded_db),
                "--repo",
                "acme/widgets",
                "--format",
                "json",
            ),
        )
        for name, number in (("enospc", errno.ENOSPC), ("eio", errno.EIO)):
            for command_args in command_args_set:
                with self.subTest(error=name, command=command_args[0]):
                    result = self.run_cli(f"stdout-write-{name}", *command_args)

                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn(f"PROPAGATED:{number}", result.stderr)
                    self.assertNotIn("SWALLOWED", result.stderr)

    def test_flush_os_errors_propagate(self) -> None:
        for name, number in (("enospc", errno.ENOSPC), ("eio", errno.EIO)):
            with self.subTest(error=name):
                result = self.run_cli(
                    f"stdout-flush-{name}", *self.missing_corpus_args()
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"PROPAGATED:{number}", result.stderr)
                self.assertNotIn("SWALLOWED", result.stderr)

    def test_stderr_human_echo_propagates_non_dead_os_errors(self) -> None:
        for name, number in (("enospc", errno.ENOSPC), ("eio", errno.EIO)):
            with self.subTest(error=name):
                result = self.run_cli(
                    f"stderr-write-{name}", *self.missing_corpus_args()
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"PROPAGATED:{number}", result.stderr)
                self.assertNotIn("SWALLOWED", result.stderr)

    def test_stdout_remains_writable_after_silencing_closed_fd(self) -> None:
        result = self.run_cli(
            "closed-stdout-silence-write", *self.missing_corpus_args()
        )

        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertNotIn("WRITE_FAILED", result.stderr)
        self.assertIn("WRITE_OK", result.stderr)
        self.assert_no_shutdown_noise(result)

    def test_stdout_survives_two_silencing_calls_when_fd_reopens_as_devnull(self) -> None:
        result = self.run_cli(
            "repeat-silence-stdout", "where", "--repo", "acme/widgets",
            "--format", "json",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("CODES:0,0", result.stderr)
        self.assertNotIn("WRITE_FAILED", result.stderr)
        self.assertIn("WRITE_OK", result.stderr)
        self.assert_no_shutdown_noise(result)

    def test_stderr_survives_two_silencing_calls_when_fd_reopens_as_devnull(self) -> None:
        result = self.run_cli(
            "repeat-silence-stderr", *self.missing_corpus_args()
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("CODES:3,3", result.stdout)
        self.assertNotIn("WRITE_FAILED", result.stdout)
        self.assertIn("WRITE_OK", result.stdout)
        self.assertNotIn("Exception ignored", result.stderr)

    def test_dup2_failure_keeps_command_exit_code(self) -> None:
        result = self.run_cli("dup2-fails", *self.missing_corpus_args())

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("MAIN_RETURNED:3", result.stderr)
        self.assertNotIn("MAIN_RAISED", result.stderr)

    def test_subprocess_launcher_timeout_is_enforced(self) -> None:
        with self.assertRaises(subprocess.TimeoutExpired):
            self.run_cli("hang", timeout=2)

    def test_none_stdout_help_and_version_exit_quietly(self) -> None:
        for args in (("--help",), ("--version",)):
            with self.subTest(args=args):
                result = self.run_cli("none-stdout", *args)

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertNotIn("Traceback", result.stderr)

    def test_none_stdout_keeps_command_exit_without_traceback(self) -> None:
        result = self.run_cli(
            "none-stdout", *self.missing_corpus_args(include_format=False)
        )

        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertNotIn("Exception ignored", result.stderr)

    def test_none_stderr_keeps_stdout_json_envelope(self) -> None:
        result = self.run_cli("none-stderr", *self.missing_corpus_args())

        self.assertEqual(result.returncode, 3, result.stderr)
        envelope = json.loads(result.stdout)
        self.assertIs(envelope["ok"], False)
        self.assertEqual(envelope["error"]["code"], "no_corpus")
        self.assertTrue(result.stdout.endswith("\n"))
        self.assertFalse(result.stdout.endswith("\n\n"))
        self.assertEqual(result.stderr, "")

    def test_none_stdout_default_format_covers_both_streams(self) -> None:
        result = self.run_cli(
            "none-stdout", "status", "--db", self.db_path, "--repo", "acme/widgets"
        )

        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_none_stdout_bad_slug_keeps_validation_exit(self) -> None:
        bad_slug = self.run_cli(
            "none-stdout", "status", "--db", self.db_path, "--repo", "bad!!slug"
        )
        self.assertEqual(bad_slug.returncode, 2, bad_slug.stderr)
        self.assertNotIn("Traceback", bad_slug.stderr)

    def test_none_both_keeps_default_format_exit(self) -> None:
        result = self.run_cli(
            "none-both", "status", "--db", self.db_path, "--repo", "acme/widgets"
        )
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_none_stdout_usage_error_keeps_usage_exit(self) -> None:
        result = self.run_cli("none-stdout", "sql", "--bogus")

        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_in_process_none_stdout_version_still_raises_system_exit(self) -> None:
        saved_stdout = sys.stdout
        try:
            sys.stdout = None
            with self.assertRaises(SystemExit) as caught:
                main(["--version"])
        finally:
            sys.stdout = saved_stdout

        self.assertEqual(caught.exception.code, 0)

    def test_in_process_help_still_raises_successful_system_exit(self) -> None:
        with self.assertRaises(SystemExit) as caught:
            main(["--help"])

        self.assertEqual(caught.exception.code, 0)


if __name__ == "__main__":
    unittest.main()
