"""Acceptance checks AC27 and AC28 — the DOCUMENTED semantics must state what
the code does (issue #101's revision windows, issue #99's tracking gate).

Two defects share one shape: the shipped behaviour changed, and the surfaces
that describe it did not change with it.  A reader who trusts the docs is
told the wrong rule, so the docs are part of the fix, not a follow-up.

  * AC27 (issue #101): a revision window is GitHub-time based, and when the
    payload LAGS the stored version the window ends at the ingest
    OBSERVATION time instead of inverting (the window must never end before
    it begins).  `docs/schema.md`, `src/zaxbygraph/schema_notes.py`,
    `src/zaxbygraph/query.py`, `src/zaxbygraph/schema.sql` and the
    `write_revisions` docstring are the surfaces that describe it.  In the
    base tree (717088f) no surface names the observation-time fallback at
    all, so this check is RED at base and GREEN once the fix documents it.
  * AC28 (issue #99): a closeable tracker needs a task list whose boxes are
    CHECKED — the cited children being closed is not enough.  README's
    tracking-gate section is the surface; in the base tree (717088f) it
    states only the closed-children half of the rule, so this check is RED
    at base and GREEN once the fix documents it.

One criterion, one check:

  * test_documented_window_semantics_state_the_observation_fallback -> AC27
  * test_readme_tracking_gate_states_all_boxes_checked             -> AC28

Both checks read the REPO files under test (`ROOT`), so they assert on the
tree in front of them - never on an installed copy, a wheel, or a cached
artifact.  Hermetic by construction: no network, no credentials, no GitHub,
no subprocess, no clock.  The matchers are KEYWORD CO-OCCURRENCE matchers,
not exact sentences: a rewording that keeps the rule keeps the check green,
while deleting the rule (or stating only half of it) turns it red.

unittest style (also collectable by pytest).
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

#: The tree under test.  Every file this module reads is resolved from here,
#: so an installed copy of the package can never answer for the repo in front
#: of the runner.
ROOT = Path(__file__).resolve().parents[1]

#: The tag every assertion in this module carries; a failure must name the
#: criterion it breaks.
TAG_WINDOW = "AC27"
TAG_GATE = "AC28"

#: The check names, echoed into every failure message so a red leg is
#: attributable without reading the file.
CHECK_WINDOW = "test_documented_window_semantics_state_the_observation_fallback"
CHECK_GATE = "test_readme_tracking_gate_states_all_boxes_checked"


# --------------------------------------------------------------------------
# Revision-window surfaces (AC27)
# --------------------------------------------------------------------------

#: The ingest's own clock reading, however the docs choose to word it:
#: "the ingest observation time", "the ingest clock", "the sync clock
#: reading", "the observation timestamp".
_OBSERVATION_TIME = re.compile(
    r"observ\w*\W{0,4}(?:time|timestamp|instant|clock|moment|reading|stamp)"
    r"|(?:ingest|ingestion|sync|syncing|write|writing|written)\W{0,4}"
    r"(?:observation|clock|reading|timestamp|instant)"
    r"|clock\W{0,4}reading",
    re.IGNORECASE,
)

#: The payload lagging the stored version: its stamp is behind, earlier,
#: older, stale, or precedes the stored one.
_LAG = re.compile(
    r"\blags\b|\blagging\b|\blagged\b|\bbehind\b|\bpreced\w+\b|\bpredat\w+\b"
    r"|\bearlier\b|\bolder\b|\bstale\b|\binvert\w+\b|\bbackward\w*\b"
    r"|\bnot\s+newer\b|\bno\s+later\s+than\b|\bout\s+of\s+order\b",
    re.IGNORECASE,
)

#: The window itself: its columns, its bounds, its end.
_WINDOW = re.compile(
    r"\bvalid_to\b|\bvalid_from\b|\bwindow\w*\b|\bend(?:s|ing)?\b|\bbound\w*\b"
    r"|\bdisplac\w+\b",
    re.IGNORECASE,
)

#: The monotonic-window rule: the window never ends before it begins.
_MONOTONIC = re.compile(
    r"monotonic|invert\w*|\bnever\b[^.]{0,60}\bbefore\b"
    r"|\bnever\b[^.]{0,60}\bearlier\b|\bnever\b[^.]{0,60}\bprecede\w*\b"
    r"|\bnot\b[^.]{0,40}\bprecede\w*\b|\bnot\b[^.]{0,40}\bearlier\b"
    r"|\bnot\b[^.]{0,40}\binverted\b|\bno\b[^.]{0,20}\bearlier\b"
    r"|\bnon-?decreasing\b|\bin\b[^.]{0,20}\border\b|\bat\s+or\s+after\b"
    r"|\blater\s+of\b",
    re.IGNORECASE,
)

#: How far the co-occurring evidence may sit from the observation-time
#: mention.  Wide enough for a whole sentence (or two), narrow enough that
#: an unrelated paragraph cannot lend the rule its words.
_SPAN = 600

#: The GitHub-time basis of the windows, however it is worded ("GitHub time",
#: "GitHub-time", "GitHub timestamp", "GitHub stamp").
_GITHUB_TIME = re.compile(
    r"github\W{0,4}(?:time|timestamp|stamp|instant|clock|date)\w*",
    re.IGNORECASE,
)


def _states_observation_fallback(text: str) -> bool:
    """True when `text` states the observation-time fallback for a revision
    window: an observation-time mention, a lagging payload, the window, and
    the rule that the window never ends before it begins."""
    for match in _OBSERVATION_TIME.finditer(text):
        near = text[max(0, match.start() - _SPAN): match.end() + _SPAN]
        if _LAG.search(near) and _WINDOW.search(near) and _MONOTONIC.search(near):
            return True
    return False


def _states_github_time(text: str) -> bool:
    """True when `text` states that the windows run on GitHub times."""
    return bool(_GITHUB_TIME.search(text))


def _doc_sections(markdown: str) -> list[tuple[str, str]]:
    """`(heading, body)` for every `##` section of a markdown document."""
    parts = re.split(r"^##\s+", markdown, flags=re.MULTILINE)
    sections: list[tuple[str, str]] = []
    for part in parts[1:]:
        heading, _, body = part.partition("\n")
        sections.append((heading.strip(), body))
    return sections


def _revision_sections(markdown: str) -> list[tuple[str, str]]:
    """The sections of `markdown` that document the revisions table: the
    `## revisions` section itself, plus any other section whose HEADING
    names revisions (a rewording may title the section differently)."""
    return [
        (heading, body)
        for heading, body in _doc_sections(markdown)
        if re.search(r"revision", heading, re.IGNORECASE)
    ]


def _table_notes(source: str, table: str) -> str:
    """The `COLUMN_NOTES` block of `src/zaxbygraph/schema_notes.py` for one
    table."""
    key = re.search(rf'^\s*"{table}"\s*:', source, re.MULTILINE)
    assert key is not None, f"no COLUMN_NOTES block for {table!r}"
    start = key.start()
    nxt = source.find('\n    "', key.end())
    return source[start: nxt if nxt > 0 else len(source)]


def _schema_sql_region(sql: str) -> str:
    """The `src/zaxbygraph/schema.sql` region that documents the revisions
    table: the comment block above its `CREATE TABLE` and the DDL itself."""
    marker = "CREATE TABLE IF NOT EXISTS revisions"
    at = sql.index(marker)
    return sql[max(0, at - 3000): at + 2000]


def _as_of_basis(source: str) -> str:
    """The `_AS_OF_BASIS` mapping of `src/zaxbygraph/query.py` - the as-of
    reader's own statement of the window rules."""
    start = source.index("_AS_OF_BASIS = {")
    end = source.index("\n}", start)
    return source[start:end]


def _writer_docstring(source: str) -> str:
    """The `write_revisions` docstring of `src/zaxbygraph/store.py` - the
    writer's own statement of the window rules."""
    start = source.index("def write_revisions(")
    first = source.index('"""', start)
    second = source.index('"""', first + 3)
    return source[first + 3:second]


class RevisionWindowDocsTests(unittest.TestCase):
    """AC27: the documented revision-window semantics state the
    observation-time fallback (and keep the GitHub-time basis)."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.schema_md = (ROOT / "docs/schema.md").read_text(encoding="utf-8")
        cls.notes = (ROOT / "src/zaxbygraph/schema_notes.py").read_text(
            encoding="utf-8")
        cls.sql = (ROOT / "src/zaxbygraph/schema.sql").read_text(
            encoding="utf-8")
        cls.query = (ROOT / "src/zaxbygraph/query.py").read_text(
            encoding="utf-8")
        cls.store = (ROOT / "src/zaxbygraph/store.py").read_text(
            encoding="utf-8")

        cls.revision_sections = _revision_sections(cls.schema_md)
        cls.notes_revisions = _table_notes(cls.notes, "revisions")
        cls.sql_revisions = _schema_sql_region(cls.sql)
        cls.as_of_basis = _as_of_basis(cls.query)
        cls.writer_doc = _writer_docstring(cls.store)

    # -- AC27 -------------------------------------------------------------
    def test_documented_window_semantics_state_the_observation_fallback(self) -> None:
        """AC27: the revision-window surfaces state that a window is
        GitHub-time based and that a LAGGING payload's window ends at the
        ingest observation time (never before it begins)."""
        sections = self.revision_sections
        self.assertTrue(
            sections,
            f"{TAG_WINDOW} [{CHECK_WINDOW}]: docs/schema.md must keep a"
            f" section documenting the revisions table"
            f" (no '##' section heading names revisions)")

        # (1) docs/schema.md's revisions section names the fallback.
        named = [heading for heading, body in sections
                 if _states_observation_fallback(body)]
        self.assertTrue(
            named,
            f"{TAG_WINDOW} [{CHECK_WINDOW}]: docs/schema.md's revisions"
            f" section must state that a revision window whose payload LAGS"
            f" ends at the ingest OBSERVATION time (and never before it"
            f" begins); no observation-time fallback is named in"
            f" {sections and [heading for heading, _ in sections]}")

        # (2) EVERY coordinated revision-window surface names it too (plan
        #     critic round 2 finding 3: "one of" let three promised surfaces
        #     stay stale) - the schema notes, the schema.sql revisions
        #     comment, query.py's as-of basis, and the writer docstring.
        others = {
            "src/zaxbygraph/schema_notes.py (revisions notes)":
                self.notes_revisions,
            "src/zaxbygraph/schema.sql (revisions comment)":
                self.sql_revisions,
            "src/zaxbygraph/query.py (as-of basis)":
                self.as_of_basis,
            "src/zaxbygraph/store.py (write_revisions docstring)":
                self.writer_doc,
        }
        agreeing = [name for name, text in others.items()
                    if _states_observation_fallback(text)]
        self.assertEqual(
            sorted(agreeing), sorted(others),
            f"{TAG_WINDOW} [{CHECK_WINDOW}]: the observation-time fallback"
            f" must be named by EVERY revision-window surface as well as"
            f" docs/schema.md - the schema notes, the schema.sql revisions"
            f" comment, query.py's as-of basis, and the write_revisions"
            f" docstring; surfaces still missing it:"
            f" {sorted(set(others) - set(agreeing))}")

        # (3) the windows keep their GitHub-time basis on the same surfaces.
        self.assertTrue(
            _states_github_time("\n".join(body for _, body in sections)),
            f"{TAG_WINDOW} [{CHECK_WINDOW}]: docs/schema.md's revisions"
            f" section must keep stating that revision windows run on"
            f" GitHub times")
        self.assertTrue(
            _states_github_time(self.notes_revisions)
            or _states_github_time(self.sql_revisions),
            f"{TAG_WINDOW} [{CHECK_WINDOW}]: the revision windows must keep"
            f" their GitHub-time basis in the schema notes or the schema.sql"
            f" revisions comment")


# --------------------------------------------------------------------------
# Tracking-gate surface (AC28)
# --------------------------------------------------------------------------

#: A box of the task list: a checkbox, a bullet, a task-list entry.
_BOX = re.compile(
    r"\bbox(?:es)?\b|\bcheck\s?boxes?\b|\bcheck\s?marks?\b|\btask[-\s]?lists?\b"
    r"|\bbullets?\b",
    re.IGNORECASE,
)

#: The mark a box must carry: checked, ticked, marked off.
_CHECKED = re.compile(
    r"\bchecked\b|\bunchecked\b|\btick\w*\b|\bmarked\b|\bcheck\s?marks?\b",
    re.IGNORECASE,
)

#: The required POLARITY (plan-critic round 2 finding 4): the rule must say
#: the boxes must ALL be checked (or that no unchecked box may remain / an
#: unchecked box never completes the list) - the bare word "unchecked" in
#: _CHECKED cannot distinguish "must be checked" from "may remain".
_POLARITY = re.compile(
    r"(?:every|all)\s+(?:\w+\s+){0,4}box\w*[^.]{0,60}\bchecked\b"
    r"|all\s+(?:\w+\s+){0,4}\bchecked\b"
    r"|no\s+unchecked\s+(?:box\w*|task)"
    r"|unchecked\s+\w+\s+(?:never|does\s+not|can\s+not|cannot)\s+complet\w*"
    r"|never\s+complet\w*\s+the\s+(?:task[-\s]?list|list)",
    re.IGNORECASE,
)

#: The gate the rule belongs to: tracking, a tracker, closeable, gated.
_GATE_CONTEXT = re.compile(
    r"\btracking\b|\btracker\b|\bcloseable\b|\bgate[ds]?\b|\bgating\b"
    r"|\btriage\b|\bbundle\b",
    re.IGNORECASE,
)

#: The task list itself (the branch that carries the boxes).
_TASK_LIST = re.compile(
    r"\btask[-\s]?lists?\b|\bcheck\s?boxes?\b", re.IGNORECASE)

#: A branch marker inside the gate's enumeration ("(c) ...").
_BRANCH_MARKER = re.compile(r"\([a-z]\)\s")

#: How far the two halves of a rule may sit from each other (characters).
#: Wide enough for one clause, narrow enough that two unrelated paragraphs
#: cannot combine into a rule that was never written.
_PAIR = 250
#: How far the gate context may sit from the rule it belongs to.
_CONTEXT = 600


class TrackingGateDocsTests(unittest.TestCase):
    """AC28: README's tracking-gate section states that a closeable tracker
    needs the boxes CHECKED."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.readme = (ROOT / "README.md").read_text(encoding="utf-8")

    def _co_occurrences(self, first: re.Pattern[str],
                         second: re.Pattern[str]) -> list[tuple[int, str, str]]:
        """Every pair of `first`/`second` hits that sit within `_PAIR`
        characters of each other, as `(position, first text, second text)`."""
        pairs: list[tuple[int, str, str]] = []
        for one in first.finditer(self.readme):
            for two in second.finditer(self.readme):
                if abs(one.start() - two.start()) <= _PAIR:
                    pairs.append((one.start(), one.group(0), two.group(0)))
                    break
        return pairs

    def _in_gate_context(self, at: int) -> bool:
        """True when the text around `at` talks about the tracking gate."""
        near = self.readme[max(0, at - _CONTEXT): at + _CONTEXT]
        return bool(_GATE_CONTEXT.search(near))

    def _task_list_at(self) -> int:
        """Where the gate's task-list branch starts."""
        for match in _TASK_LIST.finditer(self.readme):
            if self._in_gate_context(match.start()):
                return match.start()
        raise AssertionError(
            f"{TAG_GATE} [{CHECK_GATE}]: README must keep a tracking-gate"
            f" branch that talks about the task list / its checkboxes")

    def _task_list_branch(self, at: int) -> str:
        """The text of the gate's task-list branch: from the branch marker
        that introduces it to the next branch marker.  Scoping to the branch
        keeps a SIBLING branch's wording ("every child_of child closed")
        from standing in for this branch's rule."""
        before = list(_BRANCH_MARKER.finditer(self.readme, 0, at))
        start = before[-1].start() if before else max(0, at - 300)
        nxt = _BRANCH_MARKER.search(self.readme, at)
        end = nxt.start() if nxt else min(len(self.readme), at + 300)
        return self.readme[start:end]

    # -- AC28 -------------------------------------------------------------
    def test_readme_tracking_gate_states_all_boxes_checked(self) -> None:
        """AC28: README's tracking-gate section states that a closeable
        tracker requires the task list's boxes to be CHECKED (the cited
        children being closed is not enough)."""
        # Negative matcher self-tests (plan-critic rounds 2+3): the polarity
        # matcher must REJECT permissive wording — both a bare "may remain"
        # sentence AND the ordering-suffix shape ("unchecked" ends with
        # "checked", so an unbounded 'checked' would accept it).
        self.assertIsNone(
            _POLARITY.search("unchecked boxes may remain unchecked and the"
                             " list still counts"),
            f"{TAG_GATE} [{CHECK_GATE}]: the polarity matcher must reject"
            f" permissive wording (an 'unchecked boxes may remain' sentence"
            f" satisfied it)")
        self.assertIsNone(
            _POLARITY.search("all boxes may remain unchecked"),
            f"{TAG_GATE} [{CHECK_GATE}]: the polarity matcher must reject"
            f" permissive ordering-suffix wording ('all boxes may remain"
            f" unchecked' satisfied it)")
        self.assertIsNotNone(
            _POLARITY.search("all boxes must be checked"),
            f"{TAG_GATE} [{CHECK_GATE}]: the polarity matcher lost its"
            f" positive control ('all boxes must be checked' no longer"
            f" matches)")

        # The polarity rule must live INSIDE the task-list branch span, not
        # anywhere near the gate vocabulary (a sibling discussion of boxes
        # is not this branch's rule).
        at = self._task_list_at()
        branch = self._task_list_branch(at)
        self.assertRegex(
            branch, _POLARITY,
            f"{TAG_GATE} [{CHECK_GATE}]: README's tracking-gate task-list"
            f" branch must state that the boxes must ALL be checked (an"
            f" unchecked box never completes the list); no checked-box rule"
            f" sits near the gate vocabulary; branch text: {branch!r}")
        self.assertRegex(
            branch, _CHECKED,
            f"{TAG_GATE} [{CHECK_GATE}]: README's tracking-gate task-list"
            f" branch must name the box mark itself (checked/unchecked);"
            f" branch text: {branch!r}")

        # ... and the other half of the rule survives: the cited children
        # must still be closed, in THIS branch (a sibling branch's wording
        # does not count).
        at = self._task_list_at()
        branch = self._task_list_branch(at)
        self.assertRegex(
            branch, r"\bclosed\b",
            f"{TAG_GATE} [{CHECK_GATE}]: README's tracking-gate task-list"
            f" branch must keep stating that the cited children are closed;"
            f" branch text: {branch!r}")
