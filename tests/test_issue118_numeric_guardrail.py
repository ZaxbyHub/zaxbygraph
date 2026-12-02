"""Additional guardrails for issue #118's numeric argument contract."""

from __future__ import annotations

import io
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

import zaxbygraph.cli as cli


def _run(argv: list[str]) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = cli.main(argv)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 2
    return code, out.getvalue(), err.getvalue()


class NumericArgumentGuardrailTests(unittest.TestCase):
    def test_malformed_later_number_is_rejected_before_multi_item_dispatch(self) -> None:
        for command, handler_name in (
            ("claim", "cmd_claim"),
            ("release", "cmd_release"),
            ("pr-guard", "cmd_pr_guard"),
            ("overlap", "cmd_overlap"),
        ):
            with self.subTest(command=command):
                with patch.object(
                    cli,
                    handler_name,
                    side_effect=AssertionError("handler reached before parse rejection"),
                ) as mocked:
                    code, out, err = _run([command, "10", "1_0"])
                self.assertEqual(code, 2, f"{command}: {out}{err}")
                self.assertIn("invalid item number value", out + err)
                self.assertFalse(mocked.called)

    def test_maximum_signed_sqlite_integer_reaches_each_sink(self) -> None:
        maximum = 2**63 - 1
        for command, handler_name, field in (
            ("brief", "cmd_brief", "number"),
            ("claim", "cmd_claim", "numbers"),
            ("release", "cmd_release", "numbers"),
            ("pr-guard", "cmd_pr_guard", "numbers"),
            ("overlap", "cmd_overlap", "numbers"),
            ("what-closed", "cmd_what_closed", "number"),
        ):
            with self.subTest(command=command):
                with patch.object(cli, handler_name, return_value=0) as mocked:
                    code, out, err = _run([command, str(maximum)])
                self.assertEqual(code, 0, f"{command}: {out}{err}")
                self.assertEqual(mocked.call_count, 1)
                value = getattr(mocked.call_args.args[0], field)
                self.assertEqual(value, [maximum] if field == "numbers" else maximum)


if __name__ == "__main__":
    unittest.main()
