"""Supplemental offline controls for the approved #223 draft-closing change.

Pins the live gh selector (PC-3), closure evidence/exclusions, selection, and
historical triage behavior (PC-5). Every GitHub response is an offline fake.
"""
from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fixtures import FakeGitHubSource, REPO, issue, pull
from zaxbygraph.cli import main
from zaxbygraph.db import connect, init_schema
from zaxbygraph.store import insert_edge
from zaxbygraph.sync import sync_repo


class ClosingDraftControls(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = Path(self._tmp.name) / "history.db"

    def _seed(self, source: FakeGitHubSource) -> None:
        conn = connect(self.db_path)
        try:
            init_schema(conn)
            sync_repo(conn, source, REPO)
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _add_pr(
        source: FakeGitHubSource,
        number: int,
        body: str,
        *,
        draft: object = False,
        state: str = "open",
        merged_at: str | None = None,
        created_at: str = "2026-01-01T00:00:00Z",
        updated_at: str = "2026-01-02T00:00:00Z",
    ) -> None:
        raw = issue(
            number, title=f"PR {number}", body=body, kind="pr", state=state,
            created_at=created_at, updated_at=updated_at,
        )
        details = pull(number)
        details["draft"] = draft
        details["state"] = state
        if merged_at is not None:
            details["merged"] = True
            details["merged_at"] = merged_at
        source.add_pr(raw, details)

    def _triage_rows(
        self, *, as_of: str | None = None, include_gated: bool = True
    ) -> dict[int, dict]:
        argv = ["triage", "--db", str(self.db_path), "--repo", REPO, "--format", "json"]
        if include_gated:
            argv.append("--include-gated")
        if as_of is not None:
            argv.extend(["--as-of", as_of])
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(argv)
        self.assertEqual(code, 0, err.getvalue())
        envelope = json.loads(out.getvalue())
        return {row["number"]: row for row in envelope["data"]["rows"]}

    def test_pr_guard_requests_isdraft_and_marks_only_true_collisions(self) -> None:
        """PC-3: an unconditional fake field cannot hide a missing gh selector."""
        response = [
            {"number": 30, "title": "draft closer", "url": "https://e.invalid/30",
             "closingIssuesReferences": [{"number": 5}], "isDraft": True},
            {"number": 31, "title": "ready closer", "url": "https://e.invalid/31",
             "closingIssuesReferences": [{"number": 5}], "isDraft": False},
            {"number": 32, "title": "wrong type", "url": "https://e.invalid/32",
             "closingIssuesReferences": [{"number": 5}], "isDraft": "true"},
            {"number": 33, "title": "omitted", "url": "https://e.invalid/33",
             "closingIssuesReferences": [{"number": 5}]},
            {"number": 34, "title": "other issue", "url": "https://e.invalid/34",
             "closingIssuesReferences": [{"number": 6}], "isDraft": True},
        ]
        calls: list[list[str]] = []

        def fake_gh(argv: list[str]) -> tuple[int, str, str]:
            calls.append(list(argv))
            return 0, json.dumps(response), ""

        out, err = io.StringIO(), io.StringIO()
        with patch("zaxbygraph.claims.run_gh", fake_gh):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = main(["pr-guard", "5", "--repo", REPO, "--format", "json"])

        self.assertNotEqual(code, 0, err.getvalue())
        data = json.loads(out.getvalue())["data"]
        self.assertEqual(data["outcome"], "taken")
        self.assertEqual([row["number"] for row in data["collisions"]], [30, 31, 32, 33])
        self.assertEqual(len(calls), 1)
        fields = calls[0][calls[0].index("--json") + 1].split(",")
        self.assertIn("isDraft", fields, "PC-3: actual gh pr list argv must request isDraft")
        collisions = {row["number"]: row for row in data["collisions"]}
        self.assertIs(collisions[30].get("draft"), True)
        for number in (31, 32, 33):
            self.assertIsNot(collisions[number].get("draft"), True)
        self.assertNotIn(34, collisions)

    def test_current_gate_uses_closure_evidence_and_keeps_selection_out(self) -> None:
        source = FakeGitHubSource()
        for number in range(5, 17):
            source.add_issue(issue(number, title=f"issue {number}"))

        # Mixed draft + ready closers must report both causes.
        self._add_pr(source, 30, "Fixes #5", draft=True)
        self._add_pr(source, 31, "Fixes #5", draft=False)
        self._add_pr(source, 32, "Fixes #6", draft=True)
        self._add_pr(source, 33, "See #7", draft=True)  # mention only
        self._add_pr(source, 34, "", draft=True)  # linked_pr only
        self._add_pr(source, 35, "Fixes #9", draft=True, state="closed")
        # Deliberately open with a merge stamp: merged_at must still exclude it.
        self._add_pr(
            source, 36, "Fixes #10", draft=True, state="open",
            merged_at="2026-01-03T00:00:00Z",
        )
        self._add_pr(source, 37, "Fixes #11", draft=True)
        self._add_pr(source, 38, "", draft=True)
        self._add_pr(source, 39, "", draft=True)
        self._add_pr(source, 40, "", draft=True)
        self._add_pr(source, 41, "", draft=True)
        self._add_pr(source, 42, "Fixes #15", draft=True)
        self._add_pr(source, 43, "", draft=False)
        self._seed(source)

        foreign = FakeGitHubSource()
        other_issue = issue(16, title="foreign issue 16")
        other_issue.update(id=900_016, node_id="FOREIGN_16")
        foreign.add_issue(other_issue)
        self._add_pr(foreign, 50, "Fixes #16", draft=True)

        conn = connect(self.db_path)
        try:
            sync_repo(conn, foreign, "other/repo")
            conn.execute(
                "UPDATE items SET state = 'open' WHERE repo = ? AND number = 36",
                (REPO,),
            )
            merged = conn.execute(
                "SELECT state, merged_at FROM items WHERE repo = ? AND number = 36",
                (REPO,),
            ).fetchone()
            self.assertEqual(merged["state"], "open")
            self.assertIsNotNone(merged["merged_at"])
            insert_edge(
                conn, REPO,
                ("item", "8", "linked_pr", "item", "34", "link:related", "link"),
            )
            insert_edge(
                conn, REPO,
                ("item", "8", "linked_pr", "item", "43", "link:ready", "link"),
            )
            insert_edge(
                conn, REPO,
                ("item", "40", "closes", "item", "13", "timeline:closed", "timeline"),
            )
            insert_edge(
                conn, REPO,
                ("item", "41", "closes", "item", "14", "closing_ref:issue", "closing_ref"),
            )
            # CAST must not turn malformed endpoint strings into local numbers.
            conn.execute(
                "UPDATE edges SET dst_id = ? WHERE repo = ? AND src_id = '37' "
                "AND rel = 'closes_keyword' AND dst_id = '11'",
                ("11garbage", REPO),
            )
            conn.execute(
                "UPDATE edges SET src_id = ? WHERE repo = ? AND src_id = '42' "
                "AND rel = 'closes_keyword' AND dst_id = '15'",
                ("42garbage", REPO),
            )
            insert_edge(
                conn, REPO,
                ("item", "38", "closes", "item", "12", "comment:9001", "timeline"),
            )
            insert_edge(
                conn, REPO,
                ("item", "39", "closes", "item", "12", "review:9002", "timeline"),
            )
            conn.commit()
        finally:
            conn.close()

        rows = self._triage_rows()
        self.assertIn("draft_pr", rows[5]["gates"])
        self.assertTrue(
            any(gate.startswith("linked_pr") for gate in rows[5]["gates"]),
            f"ready closer remains a separate cause: {rows[5]['gates']!r}",
        )
        self.assertFalse(rows[5]["ranked"])
        self.assertIn("draft_pr", rows[6]["gates"])
        self.assertFalse(any(g.startswith("linked_pr") for g in rows[6]["gates"]))
        self.assertNotIn("draft_pr", rows[8]["gates"])
        self.assertIn("linked_pr", rows[8]["gates"])
        for number in (7, 8, 9, 10, 11, 12, 15, 16):
            self.assertNotIn("draft_pr", rows[number]["gates"], f"issue #{number}")
        self.assertIn("draft_pr", rows[13]["gates"])
        self.assertIn("draft_pr", rows[14]["gates"])

        selected = self._triage_rows(include_gated=False)
        self.assertNotIn(5, selected)
        self.assertNotIn(6, selected)
        self.assertIn(7, selected)

    def test_asof_triage_does_not_use_current_draft_status(self) -> None:
        """PC-5: items.draft has no history to replay."""
        source = FakeGitHubSource()
        source.add_issue(
            issue(5, title="historical target", created_at="2025-12-01T00:00:00Z",
                  updated_at="2025-12-02T00:00:00Z")
        )
        self._add_pr(
            source, 30, "Fixes #5", draft=True,
            created_at="2025-12-01T00:00:00Z",
            updated_at="2026-02-01T00:00:00Z",
        )
        self._seed(source)

        # Keep a GitHub-reported closing reference in the historical view;
        # the current draft bit was updated after this as-of cutoff.
        conn = connect(self.db_path)
        try:
            insert_edge(
                conn, REPO,
                ("item", "30", "closes", "item", "5", "closing_ref:issue5", "closing_ref"),
            )
            conn.commit()
        finally:
            conn.close()

        current = self._triage_rows()
        self.assertIn("draft_pr", current[5]["gates"])
        historical = self._triage_rows(as_of="2026-01-01T00:00:00Z")
        self.assertNotIn(
            "draft_pr", historical[5]["gates"],
            "PC-5: a current draft flag cannot gate an earlier snapshot",
        )


if __name__ == "__main__":
    unittest.main()
