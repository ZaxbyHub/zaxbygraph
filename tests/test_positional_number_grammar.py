"""Frozen acceptance checks for issue #97's positional issue-number grammar.

The positional item-number sinks -- `item`, `related`, `similar` and
`explain a b` -- declared their arguments with a bare ``type=int``, so
CPython's ``int()`` leniency decided what an issue number is: ``1_0`` became
``10`` (a DIFFERENT, stored item), ``+5``/``-5`` and a non-ASCII digit were
silently reinterpreted as other item numbers, and a number past the signed
64-bit range reached SQLite and surfaced as a runtime ``OverflowError``
instead of a usage error. The repo already owns the canonical grammar for
the sibling FLAG sinks -- ``_canonical_issue_numbers`` / ``_csv_numbers``
back ``--numbers``/``--pool``/``--exclude`` -- and it is plain ASCII decimal
in ``1 <= n <= 2**63 - 1``. The positional sinks never used it.

RED at base, GREEN after the fix.

  * ``test_underscore_token_is_a_coded_usage_error`` (AC10) -- RED at base:
    ``item 1_0`` answers the stored item 10 with exit 0.
  * ``test_out_of_range_token_is_a_coded_usage_error`` (AC11) -- RED at base:
    2**63 answers exit 1 with ``error.code`` ``runtime``/``not_found`` on
    ``item``/``related``/``similar``/``explain``.
  * ``test_canonical_numbers_parse_unchanged`` (AC12) -- GREEN at base and
    after the fix (a preservation floor, not a defect probe).
  * ``test_sign_underscore_nonascii_and_whitespace_tokens_are_rejected``
    (AC13) -- RED at base: a signed, underscored or non-ASCII-digit token is
    silently reinterpreted rather than refused.

Scope note on "whitespace": AC13 says *embedded* whitespace, and that is the
form checked here ("1 0"). It is the only whitespace form a correct
implementation can be required to refuse: the repo's own single-token numeric
parsers (``_parse_body_chars``, ``_parse_offset``, ``_parse_comment_cap`` in
``cli.py``) all STRIP surrounding whitespace before matching ``[0-9]+``, so a
surrounding-whitespace token (" 5") is house-style ACCEPTED and pinning its
refusal here would over-constrain the fix past the criterion. The embedded
form is still load-bearing: it is what a "delete every space" fix (the
``replace(" ", "")`` hazard the canonical helper's own docstring names) would
silently turn into the stored item 10.

Every check drives the REAL CLI (``python -m zaxbygraph``) as a subprocess
against a hermetic, offline-seeded temp store and asserts the process exit
code AND the structured error envelope (``ok`` / ``error.code`` / ``data``),
never a stderr substring alone. The store is seeded through the repo's own
``FakeGitHubSource`` fixture: no network, no ``gh``, no credentials, and the
user's live graph is never opened (every run passes an explicit ``--db``).

NOTE: the case loops deliberately do NOT use ``unittest.subTest``. The
pytest-subtests plugin reports a parent test as PASSED when only its
subtests failed, which would make a RED base leg look green; every case is
collected and reported through one assertion on the test method itself.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TREE_SRC = (ROOT / "src").resolve()
for _extra in (str(TREE_SRC), str(ROOT / "tests")):
    if _extra not in sys.path:
        sys.path.insert(0, _extra)

from fixtures import REPO, FakeGitHubSource, issue, pr_file, pull  # noqa: E402

import zaxbygraph  # noqa: E402
from zaxbygraph.db import connect, init_schema  # noqa: E402
from zaxbygraph.sync import sync_repo  # noqa: E402

#: 2**63 -- one past the signed 64-bit range SQLite binds. ``int()`` parses
#: it happily; the SQLite bind raises OverflowError.
OUT_OF_RANGE = str(2**63)

#: A marker that exists ONLY in the body of the stored item 10. The wrong-item
#: answer (int("1_0") == 10) is a REAL stored item, so the marker is what
#: proves the CLI answered the wrong thing rather than merely erroring.
WRONG_ITEM_MARKER = "distinctive-marker-for-stored-item-ten"

#: A non-ASCII decimal digit CPython's ``int()`` still accepts (ARABIC-INDIC
#: DIGIT THREE). ``int("\u0663") == 3``.
NON_ASCII_DIGIT = "\u0663"


def _child_env() -> dict[str, str]:
    """Environment for the spawned CLI: the tree under test's ``src`` first on
    ``PYTHONPATH``, so ``python -m zaxbygraph`` can never resolve to an
    installed copy of the package."""
    env = dict(os.environ)
    parts = [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p]
    if str(TREE_SRC) not in parts:
        parts.insert(0, str(TREE_SRC))
    env["PYTHONPATH"] = os.pathsep.join(parts)
    return env


def _seed_store(db_path: Path) -> None:
    """Minimal offline corpus: a few open issues, one closed PR, and -- on
    purpose -- a stored item 10, so the malformed token ``1_0`` has a real
    wrong item to answer with at base."""
    conn = connect(db_path)
    try:
        init_schema(conn)
        src = FakeGitHubSource()
        for number in (1, 2, 3, 11, 12, 13):
            src.add_issue(
                issue(
                    number,
                    title=f"issue {number}",
                    body=f"body of issue {number} about widgets",
                    state="open",
                )
            )
        src.add_issue(
            issue(10, title="issue ten", body=WRONG_ITEM_MARKER, state="open")
        )
        src.add_pr(
            issue(20, title="pr twenty", body="", kind="pr", state="closed"),
            pull(20, merged=True),
            files=[pr_file("src/seed.py")],
        )
        sync_repo(conn, src, REPO)
    finally:
        conn.close()


def _brief(proc: subprocess.CompletedProcess, envelope: object) -> str:
    """A compact one-line rendering of an invocation's outcome, for the
    failure messages: the exit code, the envelope verdict, the error code and
    message, and the item number the CLI answered (if any)."""
    if not isinstance(envelope, dict):
        return f"exit={proc.returncode} envelope={str(envelope)[:200]!r}"
    error = envelope.get("error")
    code = error.get("code") if isinstance(error, dict) else None
    message = error.get("message") if isinstance(error, dict) else None
    data = envelope.get("data")
    number = data.get("number") if isinstance(data, dict) else None
    return (
        f"exit={proc.returncode} ok={envelope.get('ok')!r} "
        f"error.code={code!r} error.message={str(message)[:140]!r} "
        f"data.number={number!r}"
    )


class PositionalNumberGrammarTests(unittest.TestCase):
    """One check per acceptance criterion of issue #97's positional grammar."""

    @classmethod
    def setUpClass(cls) -> None:
        imported = Path(zaxbygraph.__file__).resolve()
        if not imported.is_relative_to(TREE_SRC):
            raise AssertionError(
                f"the test process imported {imported}, which is outside the "
                f"tree under test ({TREE_SRC}); the checks would exercise an "
                f"installed copy of the package instead of this checkout"
            )
        cls._td = tempfile.TemporaryDirectory()
        cls.db = str(Path(cls._td.name) / "history.db")
        _seed_store(Path(cls.db))
        cls.env = _child_env()
        probe = subprocess.run(
            [sys.executable, "-c", "import zaxbygraph; print(zaxbygraph.__file__)"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=cls.env,
            timeout=120,
        )
        child_file = probe.stdout.decode("utf-8", "replace").strip()
        if not child_file or not Path(child_file).resolve().is_relative_to(TREE_SRC):
            raise AssertionError(
                f"the spawned CLI would import {child_file!r}, which is "
                f"outside the tree under test ({TREE_SRC}); the checks would "
                f"exercise an installed copy of the package"
            )

    @classmethod
    def tearDownClass(cls) -> None:
        cls._td.cleanup()

    # -- harness ----------------------------------------------------------

    def _run(self, *argv: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "zaxbygraph",
                *argv,
                "--db",
                self.db,
                "--repo",
                REPO,
                "--format",
                "json",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self.env,
            timeout=120,
        )

    def _usage_error_problems(self, argv: tuple[str, ...]) -> list[str]:
        """Run one CLI invocation and report every way it fails to be a CODED
        usage error. Returns an empty list when the invocation is exactly the
        contract: exit 2, a structured ``bad_request`` envelope on stdout, no
        data, no traceback, and no answer for the stored item 10.

        This is the contract the repo's own flag sinks already honour -- an
        invalid ``--numbers``/``--pool``/``--exclude`` value answers exactly
        this envelope -- so the positional sinks must answer it too.
        """
        label = " ".join(argv)
        proc = self._run(*argv)
        stdout = proc.stdout.decode("utf-8", "replace")
        stderr = proc.stderr.decode("utf-8", "replace")
        problems: list[str] = []
        if "Traceback" in stdout + stderr:
            problems.append(
                f"{label}: a Python traceback escaped the CLI: {stderr[:300]!r}"
            )
        try:
            envelope = json.loads(stdout)
        except json.JSONDecodeError as exc:
            problems.append(
                f"{label}: stdout is not a JSON envelope ({exc}): {stdout[:300]!r}"
            )
            return problems
        if not isinstance(envelope, dict):
            problems.append(f"{label}: the envelope is not an object: {envelope!r}")
            return problems
        brief = _brief(proc, envelope)
        if proc.returncode != 2:
            problems.append(
                f"{label}: exit {proc.returncode} (want 2, the usage-error "
                f"class); {brief}"
            )
        if envelope.get("ok") is not False:
            problems.append(f"{label}: ok={envelope.get('ok')!r} (want False); {brief}")
        error = envelope.get("error")
        if not isinstance(error, dict):
            problems.append(f"{label}: the envelope carries no error object; {brief}")
        else:
            if error.get("code") != "bad_request":
                problems.append(
                    f"{label}: error.code={error.get('code')!r} "
                    f"(want 'bad_request'); {brief}"
                )
            message = error.get("message")
            if not isinstance(message, str) or not message.strip():
                problems.append(
                    f"{label}: error.message is empty or not a string; {brief}"
                )
        if envelope.get("data") is not None:
            problems.append(f"{label}: a refused positional number carried data; {brief}")
        if WRONG_ITEM_MARKER in stdout:
            problems.append(
                f"{label}: the CLI answered the stored item 10 instead of "
                f"refusing the token; {brief}"
            )
        return problems

    def _assert_no_traceback(self, proc: subprocess.CompletedProcess, label: str) -> None:
        combined = proc.stdout.decode("utf-8", "replace") + proc.stderr.decode(
            "utf-8", "replace"
        )
        self.assertNotIn(
            "Traceback",
            combined,
            f"{label}: a Python traceback escaped the CLI "
            f"(stderr={proc.stderr.decode('utf-8', 'replace')[:400]!r})",
        )

    def _assert_success(self, proc: subprocess.CompletedProcess, label: str) -> dict:
        self._assert_no_traceback(proc, label)
        try:
            envelope = json.loads(proc.stdout.decode("utf-8", "replace"))
        except json.JSONDecodeError as exc:
            self.fail(
                f"{label}: stdout is not a JSON envelope ({exc}); "
                f"stdout={proc.stdout.decode('utf-8', 'replace')[:400]!r}"
            )
        self.assertEqual(
            proc.returncode,
            0,
            f"{label}: a canonical issue number must still answer; "
            f"{_brief(proc, envelope)}",
        )
        self.assertIs(
            envelope.get("ok"),
            True,
            f"{label}: the envelope must report ok=true; {_brief(proc, envelope)}",
        )
        self.assertIsInstance(
            envelope.get("data"), dict, f"{label}: no data; {_brief(proc, envelope)}"
        )
        return envelope

    # -- AC10 -------------------------------------------------------------

    def test_underscore_token_is_a_coded_usage_error(self) -> None:
        """AC10: `item 1_0` is a coded usage error, never item 10.

        RED at base, GREEN after the fix. At base the bare ``type=int``
        parses ``1_0`` as 10 and the CLI answers the stored item 10 with
        exit 0 -- a silently wrong item, the worst outcome shape there is.
        """
        problems = self._usage_error_problems(("item", "1_0"))
        self.assertEqual(
            problems,
            [],
            "AC10: `item 1_0` must be a coded usage error (exit 2, "
            "error.code=bad_request, no data, no traceback) and must never "
            "answer the stored item 10:\n  " + "\n  ".join(problems),
        )

    # -- AC11 -------------------------------------------------------------

    def test_out_of_range_token_is_a_coded_usage_error(self) -> None:
        """AC11: out-of-range positional numbers are coded usage errors.

        RED at base, GREEN after the fix. 2**63 is one past the signed
        64-bit range SQLite binds: at base `item`/`related` answer exit 1
        with ``error.code=runtime`` and an OverflowError message, while
        `similar`/`explain` answer exit 1 with ``not_found`` -- none of them
        a usage error, and the ``runtime`` arm is exactly the failure shape
        the canonical grammar exists to prevent.
        """
        cases = [
            ("item", OUT_OF_RANGE),
            ("related", OUT_OF_RANGE),
            ("similar", OUT_OF_RANGE),
            ("explain", OUT_OF_RANGE, "2"),
            ("explain", "1", OUT_OF_RANGE),
        ]
        problems: list[str] = []
        for argv in cases:
            problems.extend(self._usage_error_problems(argv))
        self.assertEqual(
            problems,
            [],
            "AC11: an out-of-range positional issue number must be a coded "
            "usage error (exit 2, error.code=bad_request, no data, no "
            "traceback) on item/related/similar/explain:\n  "
            + "\n  ".join(problems),
        )

    # -- AC12 -------------------------------------------------------------

    def test_canonical_numbers_parse_unchanged(self) -> None:
        """AC12: canonical positional numbers parse unchanged.

        GREEN at base and after the fix -- a preservation floor. Item 10 is
        answered as item 10 (the token ``1_0`` must never resolve to it), and
        every sink keeps its own canonical answer.
        """
        proc = self._run("item", "3")
        envelope = self._assert_success(proc, "item 3")
        self.assertEqual(envelope["data"]["number"], 3)

        proc = self._run("item", "10")
        envelope = self._assert_success(proc, "item 10")
        self.assertEqual(envelope["data"]["number"], 10)
        self.assertEqual(envelope["data"]["title"], "issue ten")

        proc = self._run("related", "3")
        envelope = self._assert_success(proc, "related 3")
        self.assertEqual(envelope["data"]["number"], 3)

        proc = self._run("similar", "3")
        envelope = self._assert_success(proc, "similar 3")
        self.assertEqual(envelope["data"]["target"], 3)

        proc = self._run("explain", "1", "2")
        envelope = self._assert_success(proc, "explain 1 2")
        self.assertEqual(envelope["data"]["a"], 1)
        self.assertEqual(envelope["data"]["b"], 2)

    # -- AC13 -------------------------------------------------------------

    def test_sign_underscore_nonascii_and_whitespace_tokens_are_rejected(self) -> None:
        """AC13: a signed, underscored, non-ASCII-digit or whitespace-bearing
        positional token is a coded usage error.

        RED at base, GREEN after the fix. At base the sign and underscore
        forms are silently reinterpreted by ``int()``: ``+5``/``-5`` answer
        "item 5 is not stored", the Arabic-Indic digit answers the stored
        item 3, and ``1_0`` answers the stored item 10. The embedded
        whitespace form ("1 0") is already refused at base -- it is kept
        here because it is what a "delete every space" fix would silently
        turn into the stored item 10.
        """
        cases = [
            ("item", "+5"),
            ("item", "-5"),
            ("item", "1_0"),
            ("related", NON_ASCII_DIGIT),
            ("similar", "1 0"),
            ("explain", "1_0", "2"),
            ("explain", "1", "1 0"),
        ]
        problems: list[str] = []
        for argv in cases:
            problems.extend(self._usage_error_problems(argv))
        self.assertEqual(
            problems,
            [],
            "AC13: a signed, underscored, non-ASCII-digit or whitespace-bearing "
            "positional token must be a coded usage error (exit 2, "
            "error.code=bad_request, no data, no traceback):\n  "
            + "\n  ".join(problems),
        )


if __name__ == "__main__":
    raise SystemExit(unittest.main())
