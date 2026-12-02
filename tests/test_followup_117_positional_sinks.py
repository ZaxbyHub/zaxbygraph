"""Acceptance checks for issue #118's remaining numeric CLI positionals.

These checks deliberately exercise the parser through ``cli.main``.  The
handler functions are replaced for the canonical case so the test proves the
parsed value reaches each sink without opening a store or invoking GitHub.
For rejected values, the same seams are fail-fast sentinels; a dispatch means
the parser accepted a value it must reject.
"""

from __future__ import annotations

import io
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

import zaxbygraph.cli as cli


_SINKS = {
    "brief": ("cmd_brief", "number"),
    "claim": ("cmd_claim", "numbers"),
    "release": ("cmd_release", "numbers"),
    "pr-guard": ("cmd_pr_guard", "numbers"),
    "overlap": ("cmd_overlap", "numbers"),
    "what-closed": ("cmd_what_closed", "number"),
}

_MALFORMED = (
    "1_0",
    " 10",
    "+10",
    "١٠",
    "0",
    str(2**63),
    "9" * 5000,
)


def _run(argv: list[str]) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = cli.main(argv)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 2
    return code, out.getvalue(), err.getvalue()


class PositionalItemNumberAcceptanceTests(unittest.TestCase):
    def test_malformed_numbers_are_rejected_before_dispatch(self) -> None:
        """Every remaining positional sink rejects every non-canonical token."""
        for command, (handler_name, _field) in _SINKS.items():
            for token in _MALFORMED:
                with self.subTest(command=command, token=token[:32]):
                    handler = patch.object(
                        cli,
                        handler_name,
                        side_effect=AssertionError("handler reached before parse rejection"),
                    )
                    with handler as mocked:
                        code, out, err = _run([command, token])
                    self.assertEqual(code, 2, f"{command} accepted {token!r}: {out}{err}")
                    self.assertIn("invalid item number value", out + err)
                    self.assertFalse(mocked.called, f"{command} dispatched {token!r}")

    def test_canonical_ten_reaches_each_sink_as_integer_ten(self) -> None:
        """The canonical ASCII token remains an integer at every sink."""
        for command, (handler_name, field) in _SINKS.items():
            with self.subTest(command=command):
                with patch.object(cli, handler_name, return_value=0) as mocked:
                    code, out, err = _run([command, "10"])
                self.assertEqual(code, 0, f"{command}: {out}{err}")
                self.assertEqual(mocked.call_count, 1)
                args = mocked.call_args.args[0]
                value = getattr(args, field)
                self.assertEqual(value, [10] if field == "numbers" else 10)
                if field == "numbers":
                    self.assertTrue(all(isinstance(item, int) for item in value))
                else:
                    self.assertIsInstance(value, int)


if __name__ == "__main__":
    unittest.main()
