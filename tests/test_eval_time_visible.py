"""AC7 — evidence that arrives AFTER the decision cutoff must be held out.

RED at base, GREEN after the fix.

The defect (issue #157 AC3 / root cause RC4): the evaluator's time
visibility is reported only as a case-level ``text_as_of_unknown``
disclosure, which flags the WHOLE case. Nothing enumerates the
per-mode visible files, the identities whose evidence arrived after the
cutoff, or the denominators each mode used after the controls ran. A
reader cannot tell which files were visible at the decision moment, nor
which post-cutoff identities were held out.

This file freezes the trace Assumption 3 shape:

* ``data["visibility"]`` carries ``visible_files``,
  ``held_out_identities`` and ``per_mode_denominators``;
* the visibility is keyed PER CASE (the fix PR and its cutoff), so one
  case's post-cutoff evidence can never appear in another case's visible
  files — the same path is VISIBLE in the later case and HELD OUT in the
  earlier one;
* the post-cutoff evidence (a comment, a rename, a closing link and a
  body revision that all arrive AFTER the case cutoff) is EXCLUDED: the
  path it names never appears among the visible files, and the closing
  link never changes the case measured at the earlier cutoff;
* a held-out identity carries the instant it arrived, or NULL plus an
  unverifiable marker when the store cannot date it (an undatable
  rename) — never a fabricated stamp;
* the item whose text was revised after the cutoff stays marked as
  unverifiable (the existing ``item_revised_after_cutoff`` leak note);
* the per-mode denominators are keyed by the eval modes.

probe: (base, worktree b5b8b13, PYTHONPATH bound to this checkout)
probe: PYTHONPATH="src;tests" python -m pytest tests/test_eval_time_visible.py -q
probe: exit 1 - 5 failed. AC7-VISIBILITY-BLOCK: the eval payload
probe:   carries no `visibility` block; the post-cutoff comment, the
probe:   rename it carries and the body revision are not reported.
probe:   The per-case, cross-case, stamp and per-mode-denominator
probe:   checks fail with their own tags. The unverifiable-text and
probe:   late-closing-link checks PASS at base.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from fixtures import REPO, FakeGitHubSource, comment, issue, pr_file, pull
from fixtures_eval import _insert_edge
from zaxbygraph import evaluate
from zaxbygraph.db import connect, init_schema
from zaxbygraph.evaluate import EVAL_MODES, run_eval
from zaxbygraph.sync import sync_repo

#: The path the issue's body names (visible at every cutoff).
VISIBLE_PATH = "src/one.py"
#: The path named by a comment that lands BETWEEN the two cases' cutoffs:
#: held out for the early case, visible for the late one.
MID_PATH = "src/mid.py"
#: The path only the POST-CUTOFF comment names (a rename).
HELD_OUT_PATH = "src/late.py"
#: The comment ids (their identities).
MID_COMMENT_ID = 777001
LATE_COMMENT_ID = 777002
MALFORMED_COMMENT_ID = 777003
#: The fix PR whose created_at is the early decision cutoff.
FIX_PR = 21
#: The target issue the fix PR closes.
TARGET_ISSUE = 11
#: A LATER fix PR: its closing link arrives after the early cutoff.
LATE_PR = 31


def _merged_pull(number: int, merged_at: str) -> dict:
    p = pull(number, merged=True)
    p["merged_at"] = merged_at
    return p


def _pin_synced_at(conn, repo: str = REPO, stamp: str = "2027-03-01T00:00:00Z") -> None:
    conn.execute(
        "UPDATE sync_state SET last_full_sync_at = ?, last_incr_sync_at = ?"
        " WHERE repo = ?",
        (stamp, stamp, repo),
    )
    conn.commit()


def _build_store(conn) -> None:
    """One target issue closed by TWO fix PRs, so the store carries two
    decisions with DIFFERENT cutoffs:

    * PR 5 (merged 2027-01-03) puts ``src/one.py``, ``src/mid.py`` and
      ``src/late.py`` in the vocabulary, so the held-out paths WOULD
      resolve if the post-cutoff comments were not scoped out;
    * issue 11 (created 2027-01-04) names ``src/one.py`` in its body;
    * PR 21 (created 2027-01-06, merged 2027-01-07) closes issue 11 — its
      created_at IS the EARLY decision cutoff;
    * PR 31 (created 2027-01-20, merged 2027-01-21) closes issue 11 too —
      a closing link that arrives AFTER the early cutoff, and the LATE
      decision's cutoff;
    * a comment on issue 11 (2027-01-10) names ``src/mid.py``: it is
      POST-cutoff for PR 21 and PRE-cutoff for PR 31 (so the same path is
      held out in one case and visible in the other);
    * a comment on issue 11 (2027-01-25) names ``src/late.py`` — after
      BOTH cutoffs;
    * an UNDATED rename reference on issue 11 (a rename the store cannot
      date): it must be held out with a NULL stamp plus an unverifiable
      marker, never a fabricated one;
    * issue 11's body is revised at 2027-01-25 — post-cutoff text, so the
      item's text at the cutoff cannot be certified.
    """
    src = FakeGitHubSource()
    src.add_pr(
        issue(5, title="vocab", body="", kind="pr",
              created_at="2027-01-01T00:00:00Z"),
        _merged_pull(5, "2027-01-03T00:00:00Z"),
        files=[
            pr_file(VISIBLE_PATH),
            pr_file(MID_PATH),
            pr_file(HELD_OUT_PATH),
        ],
    )
    src.add_issue(
        issue(
            TARGET_ISSUE,
            title="fault one",
            body=f"refs {HELD_OUT_PATH}:2:2",
            labels=[{"name": "bug", "color": "ff0000"}],
            created_at="2027-01-04T00:00:00Z",
        )
    )
    src.add_pr(
        issue(FIX_PR, title="Fix fault one", body="", kind="pr",
              created_at="2027-01-06T00:00:00Z"),
        _merged_pull(FIX_PR, "2027-01-07T00:00:00Z"),
        files=[pr_file(VISIBLE_PATH), pr_file("src/patch.py")],
    )
    src.add_pr(
        issue(LATE_PR, title="Fix fault one again", body="", kind="pr",
              created_at="2027-01-20T00:00:00Z"),
        _merged_pull(LATE_PR, "2027-01-21T00:00:00Z"),
        files=[pr_file("src/patch2.py")],
    )
    mid = comment(
        MID_COMMENT_ID,
        f"now touches {MID_PATH}:3:3",
        author="alice",
        created_at="2027-01-10T00:00:00Z",
    )
    late = comment(
        LATE_COMMENT_ID,
        f"renamed {VISIBLE_PATH}:1:1 to {HELD_OUT_PATH}:2:2",
        author="alice",
        created_at="2027-01-25T00:00:00Z",
    )
    src.issue_comments.setdefault(TARGET_ISSUE, []).append(mid)
    src.issue_comments.setdefault(TARGET_ISSUE, []).append(late)
    src.issue_comments[TARGET_ISSUE].append(comment(
        MALFORMED_COMMENT_ID, "an undatable comment",
        author="alice", created_at="2027-01-26T00:00:00Z",
    ))
    src.issues[TARGET_ISSUE]["comments"] = 3
    sync_repo(conn, src, REPO)
    conn.execute(
        "UPDATE comments SET created_at = ? WHERE repo = ? AND github_id = ?",
        ("not-a-timestamp", REPO, MALFORMED_COMMENT_ID),
    )
    _insert_edge(conn, REPO, FIX_PR, "closes", TARGET_ISSUE, source="closing_ref")
    _insert_edge(
        conn, REPO, LATE_PR, "closes", TARGET_ISSUE, source="closing_ref",
        evidence="closingIssuesReferences; timeline closed event 2027-01-22T00:00:00Z",
    )
    # The undated rename reference: the store cannot date it.
    conn.execute(
        "INSERT INTO item_path_refs (repo, number, origin, path)"
        " VALUES (?, ?, 'rename:src/one.py', 'src/renamed.py')",
        (REPO, TARGET_ISSUE),
    )
    # The body revision that lands after the cutoff, with the pre-image
    # chain that certifies the text AS OF the cutoff (without the covering
    # pre-image the slot cannot be certified at all and the case reads
    # text_as_of_unknown).
    conn.executemany(
        "INSERT INTO revisions (repo, number, entity, entity_id, kind, origin,"
        " content, valid_from, valid_to)"
        " VALUES (?, ?, 'item_body', NULL, NULL, 'edit', ?, ?, ?)",
        [
            (
                REPO,
                TARGET_ISSUE,
                f"refs {VISIBLE_PATH}:1:1",
                "2027-01-01T00:00:00Z",
                "2027-01-25T00:00:00Z",
            ),
            (
                REPO,
                TARGET_ISSUE,
                f"refs {HELD_OUT_PATH}:2:2",
                "2027-01-25T00:00:00Z",
                "9999-01-01T00:00:00Z",
            ),
        ],
    )
    _pin_synced_at(conn)
    conn.commit()


def _paths(value) -> list:
    out = []
    if isinstance(value, dict):
        value = list(value.values())
    if not isinstance(value, list):
        return out
    for entry in value:
        if isinstance(entry, str):
            out.append(entry)
        elif isinstance(entry, dict):
            for key in ("path", "file", "name"):
                if isinstance(entry.get(key), str):
                    out.append(entry[key])
                    break
    return out


def _per_case(value) -> dict:
    """The per-case view of a visibility field: keyed by the case (the fix
    PR). Accepts a mapping keyed by the case, or a list of per-case
    records."""
    out = {}
    if isinstance(value, dict):
        for key, entry in value.items():
            out[str(key)] = _paths(entry)
        return out
    if isinstance(value, list):
        for entry in value:
            if not isinstance(entry, dict):
                continue
            key = (
                entry.get("pr")
                or entry.get("number")
                or entry.get("case")
                or entry.get("case_pr")
            )
            files = (
                entry.get("files")
                or entry.get("paths")
                or entry.get("visible_files")
                or []
            )
            out[str(key)] = _paths(files)
    return out


def _held_out(value) -> list:
    """The held-out identity records (a list of records)."""
    if isinstance(value, dict):
        out = []
        for key, entry in value.items():
            if isinstance(entry, dict):
                record = dict(entry)
                record.setdefault("identity", key)
                out.append(record)
            else:
                out.append({"identity": key})
        return out
    if isinstance(value, list):
        return [entry for entry in value if isinstance(entry, dict)]
    return []


class EvalTimeVisibleTest(unittest.TestCase):
    """AC7: post-cutoff evidence is held out, and reported."""

    @classmethod
    def setUpClass(cls) -> None:
        checkout = Path(__file__).resolve().parents[1]
        if Path(evaluate.__file__).resolve() != checkout / "src/zaxbygraph/evaluate.py":
            raise AssertionError("evaluation was imported outside the checkout under test")
        cls._td = tempfile.TemporaryDirectory()
        cls.db_path = Path(cls._td.name) / "visible.db"
        cls.conn = connect(cls.db_path)
        init_schema(cls.conn)
        _build_store(cls.conn)
        cls.payload = run_eval(cls.conn, REPO, "triage")

    @classmethod
    def tearDownClass(cls) -> None:
        cls.conn.close()
        cls._td.cleanup()

    def _visibility(self) -> dict:
        self.assertIn(
            "visibility",
            self.payload,
            "AC7-VISIBILITY-BLOCK: the eval payload carries no `visibility`"
            " block — the post-cutoff evidence is not reported",
        )
        visibility = self.payload["visibility"]
        self.assertIsInstance(visibility, dict, "AC7-VISIBILITY-BLOCK")
        for key in ("visible_files", "held_out_identities", "per_mode_denominators"):
            self.assertIn(
                key,
                visibility,
                f"AC7-VISIBILITY-BLOCK: data.visibility has no {key!r} key",
            )
        return visibility

    def test_visibility_is_keyed_per_case(self) -> None:
        """Every case reports its own visible files."""
        visibility = self._visibility()
        per_case = _per_case(visibility["visible_files"])
        self.assertTrue(
            per_case,
            "AC7-PER-CASE-VISIBILITY: data.visibility.visible_files is not"
            " keyed per case (the fix PR and its cutoff) — the reader cannot"
            " tell which files were visible at WHICH decision",
        )
        for pr in (FIX_PR, LATE_PR):
            self.assertIn(
                str(pr),
                per_case,
                f"AC7-PER-CASE-VISIBILITY: no visible files are reported for"
                f" the case of PR {pr}",
            )

    def test_a_post_cutoff_path_does_not_leak_across_cases(self) -> None:
        """The same path: held out early, visible later."""
        visibility = self._visibility()
        per_case = _per_case(visibility["visible_files"])
        early = per_case.get(str(FIX_PR), [])
        late = per_case.get(str(LATE_PR), [])
        self.assertTrue(
            early,
            "AC7-PER-CASE-VISIBILITY: the early case reports no visible files",
        )
        self.assertTrue(
            late,
            "AC7-PER-CASE-VISIBILITY: the late case reports no visible files",
        )
        self.assertIn(
            VISIBLE_PATH,
            early,
            "AC7-VISIBLE-FILES: the path the issue's body named before the"
            f" cutoff ({VISIBLE_PATH}) is not reported as visible",
        )
        self.assertNotIn(
            MID_PATH,
            early,
            "AC7-VISIBLE-FILES: the path named by the comment that lands"
            f" AFTER the early cutoff ({MID_PATH}) is reported as visible at"
            " that cutoff — the post-cutoff evidence leaked into the"
            " decision",
        )
        self.assertNotIn(
            HELD_OUT_PATH,
            early,
            f"AC7-VISIBLE-FILES: the path named only by the POST-CUTOFF"
            f" comment ({HELD_OUT_PATH}) is reported as visible — the"
            " post-cutoff evidence leaked into the decision",
        )
        self.assertNotIn(
            HELD_OUT_PATH,
            late,
            f"AC7-VISIBLE-FILES: the path named only by the POST-CUTOFF"
            f" comment ({HELD_OUT_PATH}) is reported as visible in the late"
            " case either — the post-cutoff evidence leaked into the"
            " decision",
        )
        self.assertIn(
            MID_PATH,
            late,
            "AC7-PER-CASE-VISIBILITY: the path named by the comment that"
            f" lands BEFORE the late cutoff ({MID_PATH}) is not visible in"
            " the late case — the per-case visibility is not per case",
        )

    def test_held_out_identities_name_the_post_cutoff_evidence(self) -> None:
        held = _held_out(self._visibility()["held_out_identities"])
        observed_comments = {
            (row["pr"], row["id"], row["created_at"])
            for row in held
            if row.get("kind") == "comment"
            and row.get("id") in (MID_COMMENT_ID, LATE_COMMENT_ID)
        }
        self.assertEqual(observed_comments, {
            (FIX_PR, MID_COMMENT_ID, "2027-01-10T00:00:00Z"),
            (FIX_PR, LATE_COMMENT_ID, "2027-01-25T00:00:00Z"),
            (LATE_PR, LATE_COMMENT_ID, "2027-01-25T00:00:00Z"),
        })
        for row in held:
            if row.get("kind") == "rename":
                self.assertNotIn(
                    str(row["id"]),
                    {str(MID_COMMENT_ID), str(LATE_COMMENT_ID),
                     f"comment:{MID_COMMENT_ID}", f"comment:{LATE_COMMENT_ID}"},
                )

    def test_held_out_identities_carry_their_stamp_or_null(self) -> None:
        """A held-out identity is dated, or null plus unverifiable."""
        visibility = self._visibility()
        held = _held_out(visibility["held_out_identities"])
        self.assertTrue(
            held,
            "AC7-HELD-OUT-IDENTITIES: data.visibility.held_out_identities is"
            " empty — the post-cutoff identities are not reported",
        )
        rename = {
            (entry["pr"], entry["created_at"], entry["unverifiable"])
            for entry in held
            if entry.get("kind") == "rename"
            and entry.get("id") == VISIBLE_PATH
            and entry.get("path") == "src/renamed.py"
        }
        self.assertEqual(rename, {(FIX_PR, None, True), (LATE_PR, None, True)})
        undated_comments = {
            (entry["pr"], entry["created_at"], entry["unverifiable"])
            for entry in held
            if entry.get("kind") == "comment" and entry.get("id") == MALFORMED_COMMENT_ID
        }
        self.assertEqual(undated_comments, {(FIX_PR, None, True), (LATE_PR, None, True)})

        stamp = "2027-01-25T00:00:00Z"
        revision_id = self.conn.execute(
            "SELECT id FROM revisions WHERE repo = ? AND number = ?"
            " AND entity = 'item_body' AND valid_from = ?",
            (REPO, TARGET_ISSUE, stamp),
        ).fetchone()[0]
        revisions = {
            (entry["pr"], entry["created_at"], entry["unverifiable"])
            for entry in held
            if entry.get("kind") == "revision" and entry.get("id") == revision_id
        }
        self.assertEqual(revisions, {(FIX_PR, stamp, False), (LATE_PR, stamp, False)})

        for entry in held:
            self.assertIn(
                "created_at",
                entry,
                "AC7-HELD-OUT-STAMP: a held-out identity carries no"
                " `created_at` — the instant it arrived (or its absence)"
                " must be reported",
            )
            stamp = entry.get("created_at")
            if stamp is None:
                self.assertIs(entry.get("unverifiable"), True)
            else:
                self.assertIsInstance(
                    stamp,
                    str,
                    "AC7-HELD-OUT-STAMP: a held-out identity's created_at is"
                    " neither a string nor null",
                )

    def test_per_mode_denominators_are_keyed_by_the_modes(self) -> None:
        """The denominators each mode used must be reported."""
        visibility = self._visibility()
        denominators = visibility["per_mode_denominators"]
        self.assertIsInstance(
            denominators, dict, "AC7-PER-MODE-DENOMINATORS: not a mapping"
        )
        self.assertTrue(
            denominators,
            "AC7-PER-MODE-DENOMINATORS: data.visibility.per_mode_denominators"
            " is empty — the denominators used after the controls ran are"
            " not reported",
        )
        for mode in EVAL_MODES:
            self.assertIn(
                mode,
                denominators,
                "AC7-PER-MODE-DENOMINATORS: the per-mode denominators carry"
                f" no {mode!r} entry",
            )
            self.assertIsInstance(
                denominators[mode],
                int,
                "AC7-PER-MODE-DENOMINATORS: a denominator is not a count",
            )

    def test_post_cutoff_text_stays_marked_unverifiable(self) -> None:
        """The revised item stays disclosed as revised after the cutoff."""
        leakage = self.payload.get("with_leakage") or {}
        notes = leakage.get(str(TARGET_ISSUE)) or []
        self.assertIn(
            "item_revised_after_cutoff",
            notes,
            "AC7-UNVERIFIABLE-TEXT: the item revised after the cutoff is no"
            f" longer marked unverifiable (leakage notes: {notes})",
        )

    def test_the_late_closing_link_does_not_change_the_earlier_case(self) -> None:
        """The case measured at the earlier cutoff is unaffected."""
        matching = [
            row for row in _held_out(self._visibility()["held_out_identities"])
            if row.get("pr") == FIX_PR and row.get("kind") == "closing_link"
            and row.get("id") == f"{LATE_PR}:{TARGET_ISSUE}:closes"
        ]
        self.assertEqual(len(matching), 1)
        self.assertEqual(matching[0]["created_at"], "2027-01-22T00:00:00Z")
        self.assertEqual(matching[0]["time_basis"], "timeline_event_created_at")
        entries = {e["pr"]: e for e in self.payload.get("per_fix_pr") or []}
        self.assertIn(
            FIX_PR,
            entries,
            "AC7-LATE-CLOSING-LINK: the case measured at the earlier cutoff"
            " is missing from the payload",
        )
        entry = entries[FIX_PR]
        self.assertEqual(
            entry["closed_issues"],
            [TARGET_ISSUE],
            "AC7-LATE-CLOSING-LINK: the earlier case's ground truth changed",
        )
        self.assertTrue(
            entry.get("scoreable"),
            "AC7-LATE-CLOSING-LINK: the earlier case stopped being scoreable"
            " — the post-cutoff closing link leaked into it",
        )


    def test_case_visibility_uses_the_historical_issue_body(self) -> None:
        """A later live body edit cannot replace the path seen at either cutoff."""
        visibility = self._visibility()
        per_case = _per_case(visibility["visible_files"])
        for pr in (FIX_PR, LATE_PR):
            with self.subTest(pr=pr):
                self.assertIn(VISIBLE_PATH, per_case[str(pr)])
                self.assertNotIn(
                    HELD_OUT_PATH,
                    per_case[str(pr)],
                    f"AC7-HISTORICAL-BODY-PATH: PR {pr} reports a path from the "
                    "later live body instead of the body preserved at its cutoff",
                )


if __name__ == "__main__":
    unittest.main()
