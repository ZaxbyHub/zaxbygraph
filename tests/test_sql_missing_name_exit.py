"""Acceptance checks for issue #102 — a missing SQL name is a deterministic
REQUEST error (exit 2); an unrelated SQLite runtime failure stays exit 1.

The defect at base (717088f): `cmd_sql` recognises `no_such_table` /
`no_such_column`, builds their hints, and then answers

    return 2 if code_key == "bad_request" else 1

so a statement naming a table or column the store does not have — a request
that can NEVER succeed on an unchanged retry — was reported as a retryable
runtime fault (exit 1). README reserves exit 2 for exactly that class ("a `2`
or `3` will never succeed on retry unchanged"), so the documented contract and
the observed exit disagreed.

One check per acceptance criterion:

  * test_missing_table_is_a_request_error          -> AC16, DISCRIMINATING
  * test_missing_column_is_a_request_error         -> AC17, DISCRIMINATING
  * test_unrelated_runtime_failure_stays_exit_one  -> AC18, PRESERVING
  * test_readme_documents_missing_name_exit_class  -> AC19, DISCRIMINATING

Every CLI leg drives the REAL command (`python -m zaxbygraph sql ...`) against
a temp store seeded with the repo's own offline `FakeGitHubSource`: no live
user store, no network, no credentials. The child is pinned to THIS worktree's
`src` (asserted, not assumed), so an installed copy of the package can never
answer for the tree under test.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"

# The tree under test wins over any installed copy: put THIS worktree's src
# and tests first, then prove it (the child probe below re-checks it in a
# fresh interpreter, where site-packages could otherwise answer).
sys.path.insert(0, str(SRC))
sys.path.insert(0, str(ROOT / "tests"))

import zaxbygraph  # noqa: E402
from fixtures import REPO, FakeGitHubSource, issue  # noqa: E402
from zaxbygraph.db import connect, init_schema  # noqa: E402
from zaxbygraph.sync import sync_repo  # noqa: E402

#: The tag every assertion in this module carries; a failure must name the
#: criterion it breaks.
TAG = "MLN"

#: A statement whose only fault is the RESOURCE it asks for, not the name it
#: asks for: SQLite refuses a compound SELECT with more than 500 terms. It is
#: an unrelated SQLite runtime failure (coded `runtime`), so it must keep
#: answering 1 while the missing-name refusals answer 2.
_RUNTIME_FAILURE_SQL = "SELECT 1" + " UNION ALL SELECT 1" * 1199


def _child_env() -> dict:
    """Environment for every child process: this worktree's src first, the
    tool's own knobs cleared (a stray ZAXBYGRAPH_* would move the answer),
    UTF-8 stdio so the envelope decodes the same on every platform."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("ZAXBYGRAPH_")}
    parts = [str(SRC), str(ROOT / "tests")]
    if env.get("PYTHONPATH"):
        parts.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(parts)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    return env


def _under(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
    except ValueError:
        return False
    return True


def _seed_store(db_path: Path) -> None:
    """A real store (schema + a synced repo + live items) so every read guard
    is satisfied and the `items` table really exists. Offline only."""
    conn = connect(db_path)
    init_schema(conn)
    conn.row_factory = sqlite3.Row
    src = FakeGitHubSource()
    for number in range(1, 4):
        src.add_issue(issue(number, title=f"Report {number}",
                            body=f"body {number}",
                            created_at="2027-06-01T00:00:00Z"))
    sync_repo(conn, src, REPO)
    conn.close()


class SqlMissingNameExitTests(unittest.TestCase):
    """The `sql` command's exit class for a missing table/column."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.db = Path(cls._td.name) / "history.db"
        _seed_store(cls.db)
        # The package the checks import must be the tree under test.
        if not _under(Path(zaxbygraph.__file__), SRC):
            raise AssertionError(
                f"{TAG}-ENV: zaxbygraph resolved to {zaxbygraph.__file__}, not"
                f" this worktree's src ({SRC})")
        # ... and so must the package a FRESH interpreter imports, which is
        # what the CLI legs below actually run.
        probe = subprocess.run(
            [sys.executable, "-c",
             "import zaxbygraph; print(zaxbygraph.__file__)"],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", env=_child_env(), cwd=str(ROOT), timeout=120,
        )
        imported = Path(probe.stdout.strip())
        if probe.returncode != 0 or not _under(imported, SRC):
            raise AssertionError(
                f"{TAG}-ENV: the child interpreter imported {imported!r}, not"
                f" this worktree's src ({SRC}); stdout={probe.stdout!r}"
                f" stderr={probe.stderr!r}")

    @classmethod
    def tearDownClass(cls) -> None:
        cls._td.cleanup()

    def run_sql(self, statement: str) -> tuple[int, dict, str]:
        """The real CLI, a temp store, and the parsed envelope."""
        proc = subprocess.run(
            [sys.executable, "-m", "zaxbygraph", "sql", statement,
             "--repo", REPO, "--db", str(self.db), "--format", "json"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=_child_env(), cwd=str(ROOT), timeout=180,
        )
        try:
            envelope = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            self.fail(f"{TAG}-ENV: the sql envelope did not parse ({exc});"
                      f" stdout={proc.stdout!r} stderr={proc.stderr!r}")
        return proc.returncode, envelope, proc.stderr

    # -- AC16 -------------------------------------------------------------
    def test_missing_table_is_a_request_error(self) -> None:
        """AC16: a missing table answers exit 2 with the `no_such_table` code,
        its unchanged message and the store's real table list as hint."""
        code, envelope, stderr = self.run_sql("SELECT * FROM nope_table")
        self.assertEqual(
            code, 2,
            f"{TAG}-AC16: a missing table is a deterministic request error and"
            f" must answer exit 2 (got exit {code});"
            f" stdout={envelope!r} stderr={stderr!r}")
        self.assertIs(envelope.get("ok"), False,
                      f"{TAG}-AC16: the failure envelope must carry ok:false;"
                      f" got {envelope.get('ok')!r}")
        error = envelope.get("error") or {}
        self.assertEqual(
            error.get("code"), "no_such_table",
            f"{TAG}-AC16: the error code must stay no_such_table (unchanged);"
            f" got {error.get('code')!r}")
        message = error.get("message") or ""
        self.assertIn("no such table", message,
                      f"{TAG}-AC16: the message must stay the SQLite text;"
                      f" got {message!r}")
        hint = error.get("hint")
        self.assertIsInstance(hint, str,
                              f"{TAG}-AC16: no_such_table must carry a hint;"
                              f" got {error.get('hint')!r}")
        self.assertTrue(hint.strip(),
                        f"{TAG}-AC16: the no_such_table hint must not be empty")
        self.assertIn("items", hint,
                      f"{TAG}-AC16: the hint must list the store's real"
                      f" tables; got {hint!r}")

    # -- AC17 -------------------------------------------------------------
    def test_missing_column_is_a_request_error(self) -> None:
        """AC17: a missing column answers exit 2 with the `no_such_column`
        code, its unchanged message and the table's real columns as hint."""
        code, envelope, stderr = self.run_sql(
            "SELECT no_such_column_x FROM items")
        self.assertEqual(
            code, 2,
            f"{TAG}-AC17: a missing column is a deterministic request error"
            f" and must answer exit 2 (got exit {code});"
            f" stdout={envelope!r} stderr={stderr!r}")
        self.assertIs(envelope.get("ok"), False,
                      f"{TAG}-AC17: the failure envelope must carry ok:false;"
                      f" got {envelope.get('ok')!r}")
        error = envelope.get("error") or {}
        self.assertEqual(
            error.get("code"), "no_such_column",
            f"{TAG}-AC17: the error code must stay no_such_column"
            f" (unchanged); got {error.get('code')!r}")
        message = error.get("message") or ""
        self.assertIn("no such column", message,
                      f"{TAG}-AC17: the message must stay the SQLite text;"
                      f" got {message!r}")
        hint = error.get("hint")
        self.assertIsInstance(hint, str,
                              f"{TAG}-AC17: no_such_column must carry a hint;"
                              f" got {error.get('hint')!r}")
        self.assertTrue(hint.strip(),
                        f"{TAG}-AC17: the no_such_column hint must not be empty")
        self.assertIn("number", hint,
                      f"{TAG}-AC17: the hint must name the table's real"
                      f" columns; got {hint!r}")

    # -- AC18 (PRESERVING floor) ------------------------------------------
    def test_unrelated_runtime_failure_stays_exit_one(self) -> None:
        """AC18: an unrelated SQLite runtime failure keeps exit 1 and the
        `runtime` code — the fix must not widen the exit-2 class."""
        code, envelope, stderr = self.run_sql(_RUNTIME_FAILURE_SQL)
        self.assertIs(envelope.get("ok"), False,
                      f"{TAG}-AC18: the probe statement must trip a SQLite"
                      f" runtime failure (its envelope was ok:true, so no"
                      f" refusal was produced at all);"
                      f" stdout={envelope!r} stderr={stderr!r}")
        self.assertEqual(
            code, 1,
            f"{TAG}-AC18: an unrelated SQLite runtime failure must keep"
            f" answering exit 1 (got exit {code});"
            f" stdout={envelope!r} stderr={stderr!r}")
        error = envelope.get("error") or {}
        self.assertEqual(
            error.get("code"), "runtime",
            f"{TAG}-AC18: the unrelated runtime failure must stay coded"
            f" runtime; got {error.get('code')!r}")
        self.assertNotIn(error.get("code"), ("no_such_table", "no_such_column"),
                         f"{TAG}-AC18: the runtime failure must not be"
                         f" reported as a missing name")


class ReadmeMissingNameExitDocTests(unittest.TestCase):
    """AC19: README states the exit-2 classification for missing names, keeps
    exit 1 for runtime failures, and carries a compatibility note."""

    #: A phrase that names the missing-name refusal: the codes themselves, or
    #: the prose an implementer may use for them.
    MISSING_NAME = re.compile(
        r"(?:no[_ ]such|missing|unknown|non-?existent|bad)\s+"
        r"(?:sql\s+)?(?:table|column|name)s?"
        r"|(?:tables?|columns?)\s+(?:or\s+\w+\s+)?(?:that\s+)?"
        r"(?:do(?:es)?\s+not|don'?t)\s+exist"
        r"|(?:table|column)\s+names?\s+(?:that\s+)?"
        r"(?:do(?:es)?\s+not|don'?t)\s+exist",
        re.IGNORECASE,
    )
    #: An exit-2 statement: the prose ("answers exit 2"), the README's own
    #: token for the digit ("`2`"), or a table cell ("| 2 |").
    EXIT_TWO = re.compile(
        r"exit(?:s|ed)?\s+(?:status\s+|code\s+)?`?2`?\b"
        r"|answers?\s+`?2`?\b"
        r"|`2`"
        r"|\|\s*`?2`?\s*\|",
        re.IGNORECASE,
    )
    EXIT_ONE = re.compile(
        r"exit(?:s|ed)?\s+(?:status\s+|code\s+)?`?1`?\b"
        r"|answers?\s+`?1`?\b"
        r"|`1`"
        r"|\|\s*`?1`?\s*\|",
        re.IGNORECASE,
    )
    RUNTIME = re.compile(r"runtime", re.IGNORECASE)
    #: A compatibility note about the exit class. The markers are deliberately
    #: specific: a bare "formerly"/"previously" appears in unrelated README
    #: prose, so only change-shaped wording counts here.
    COMPATIBILITY = re.compile(
        r"compatib\w*"
        r"|breaking change"
        r"|behaviou?r change"
        r"|exit[- ](?:code\s+|classification\s+)?chang"
        r"|changed\s+(?:from\s+|its\s+|the\s+)?(?:exit|classification)"
        r"|used to\s+(?:exit|answer|be|return|respond)"
        r"|instead of\s+(?:exit|answer|`?1`?)"
        r"|rather than\s+(?:exit|answer)"
        r"|now\s+(?:exits?|answers?|returns?)\s+`?[0-9]`?"
        r"|(?:previous|earlier|older|prior)\s+(?:release|version)"
        r"|previously\s+(?:answered|exited|returned)"
        r"|until now"
        r"|historically",
        re.IGNORECASE,
    )
    #: How far apart the two halves of a classification may sit (characters,
    #: whitespace-collapsed). Wide enough for a full sentence, narrow enough
    #: that the generic error-code list cannot pass for a classification.
    WINDOW = 300
    #: How wide the documented classification's own context is read (the
    #: subject it must cover: the table refusal AND the column refusal).
    CONTEXT = 300

    @classmethod
    def setUpClass(cls) -> None:
        cls.readme = (ROOT / "README.md").read_text(encoding="utf-8")
        cls.flat = re.sub(r"\s+", " ", cls.readme)

    def test_readme_documents_missing_name_exit_class(self) -> None:
        """AC19: README documents the exit-2 classification for a missing
        table/column, keeps exit 1 for runtime failures, and carries a
        compatibility note."""
        flat = self.flat

        pairs = []
        for missing in self.MISSING_NAME.finditer(flat):
            near = [m for m in self.EXIT_TWO.finditer(flat)
                    if abs(m.start() - missing.start()) <= self.WINDOW]
            if near:
                pairs.append((missing.group(0), near[0].group(0),
                              flat[max(0, missing.start() - 60):
                                   missing.start() + 60]))
        self.assertTrue(
            pairs,
            f"{TAG}-AC19: README must state that a missing table/column is a"
            f" request error answering exit 2 (no missing-name phrase sits"
            f" within {self.WINDOW} characters of an exit-2 statement)")

        # The documented classification covers BOTH missing-name refusals:
        # the table AND the column (a README that classifies only one of
        # them documents half the contract).
        classified = " ".join(
            flat[max(0, missing.start() - self.CONTEXT):
                 missing.start() + self.CONTEXT].lower()
            for missing in self.MISSING_NAME.finditer(flat)
            if any(abs(m.start() - missing.start()) <= self.WINDOW
                   for m in self.EXIT_TWO.finditer(flat)))
        self.assertIn("table", classified,
                      f"{TAG}-AC19: the documented exit-2 classification must"
                      f" cover the missing-table refusal; classified text:"
                      f" {classified!r}")
        self.assertIn("column", classified,
                      f"{TAG}-AC19: the documented exit-2 classification must"
                      f" cover the missing-column refusal; classified text:"
                      f" {classified!r}")

        # The exit-1 floor for runtime failures stays documented.
        runtime_pairs = []
        for runtime in self.RUNTIME.finditer(flat):
            near = [m for m in self.EXIT_ONE.finditer(flat)
                    if abs(m.start() - runtime.start()) <= self.WINDOW]
            if near:
                runtime_pairs.append((runtime.group(0), near[0].group(0)))
        self.assertTrue(
            runtime_pairs,
            f"{TAG}-AC19: README must keep documenting exit 1 for runtime"
            f" failures (no 'runtime' sits within {self.WINDOW} characters of"
            f" an exit-1 statement)")

        # ... and the compatibility note is BOUND to this change (plan-critic
        # round 1 finding 8): it must sit within WINDOW characters of a
        # missing-name exit-2 statement AND name the old exit 1 versus the
        # new exit 2. A global compat matcher would pass on any unrelated
        # "compatibility" prose elsewhere in the README.
        bound = None
        for missing in self.MISSING_NAME.finditer(flat):
            if not any(abs(m.start() - missing.start()) <= self.WINDOW
                       for m in self.EXIT_TWO.finditer(flat)):
                continue
            for compat in self.COMPATIBILITY.finditer(flat):
                if abs(compat.start() - missing.start()) > self.WINDOW:
                    continue
                span = flat[max(0, compat.start() - self.CONTEXT):
                            compat.start() + self.CONTEXT].lower()
                if self.EXIT_ONE.search(span) and self.EXIT_TWO.search(span):
                    bound = compat.group(0)
                    break
            if bound is not None:
                break
        self.assertIsNotNone(
            bound,
            f"{TAG}-AC19: the compatibility note must sit within"
            f" {self.WINDOW} characters of the missing-name exit-2 statement"
            f" and name the old exit 1 and the new exit 2")

        # Both codes are named, so the documented classification is about the
        # same two codes the CLI emits.
        self.assertIn("no_such_table", flat,
                      f"{TAG}-AC19: README must name the no_such_table code")
        self.assertIn("no_such_column", flat,
                      f"{TAG}-AC19: README must name the no_such_column code")


if __name__ == "__main__":
    unittest.main()
