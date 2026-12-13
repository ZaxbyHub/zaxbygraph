"""Acceptance for bundle selection and budget omission accounting."""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path

from fixtures import REPO, issue, pr_file, pull
from test_triage_bundle import (
    BundleDisjointTests,
    _BulkSource,
    _links,
    _node,
    _pin_synced_at,
)
from zaxbygraph import cli
from zaxbygraph.db import connect, init_schema
from zaxbygraph.sync import sync_repo


def _member_numbers(bundle: dict) -> list[int]:
    return [
        int(member["number"]) if isinstance(member, dict) else int(member)
        for member in bundle["members"]
    ]


class BundleBudgetLedgerTests(unittest.TestCase):
    def _store(self) -> tuple[tempfile.TemporaryDirectory, Path]:
        tmp = tempfile.TemporaryDirectory(prefix="zaxbygraph-bundle-ledger-")
        path = Path(tmp.name) / "store.db"
        conn = connect(path)
        try:
            init_schema(conn)
            BundleDisjointTests._build(conn)

            # The first selected group has both an in-group blocker and an
            # open PR collision. Budget shedding must retain those facts with
            # the surviving group.
            source = _BulkSource()
            blocked = issue(
                402,
                title="Crash in module",
                body="see src/alpha.py:2:2",
                created_at="2027-05-01T00:00:00Z",
                updated_at="2027-07-02T00:00:00Z",
            )
            blocked["reactions"] = {"+1": 10, "total_count": 10}
            source.add_issue(blocked)
            source.links[402] = _links(blocked_by=(_node(401),))
            source.add_pr(
                issue(
                    430,
                    title="open collision",
                    kind="pr",
                    updated_at="2027-07-02T00:00:00Z",
                ),
                pull(430, merged=False),
                files=[pr_file("src/alpha.py")],
            )
            sync_repo(conn, source, REPO)
            _pin_synced_at(conn)
        except Exception:
            conn.close()
            tmp.cleanup()
            raise
        conn.close()
        self.addCleanup(tmp.cleanup)
        return tmp, path

    def _run_bundle(
        self, path: Path, cwd: str, budget_tokens: int, exclude: str | None = None
    ) -> tuple[int, dict, str]:
        argv = [
            "bundle",
            "--db",
            str(path),
            "--repo",
            REPO,
            "--count",
            "2",
            "--budget-tokens",
            str(budget_tokens),
            "--format",
            "json",
        ]
        if exclude is not None:
            argv.extend(["--exclude", exclude])
        out, err = io.StringIO(), io.StringIO()
        previous = os.getcwd()
        try:
            os.chdir(cwd)
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = cli.main(argv)
        finally:
            os.chdir(previous)
        return rc, json.loads(out.getvalue()), err.getvalue()

    def test_budget_ledger_reconciles_selected_and_emitted_bundles(self) -> None:
        """A matched budget run reports selections, omissions and retained evidence."""
        tmp, path = self._store()

        rc, wide, err = self._run_bundle(path, tmp.name, 100_000)
        self.assertEqual(rc, 0, err)
        self.assertTrue(wide.get("ok"), wide)
        wide_data = wide["data"]
        self.assertEqual(
            [_member_numbers(bundle) for bundle in wide_data["bundles"]],
            [[401, 402, 403], [404, 405]],
        )
        wide_first = wide_data["bundles"][0]
        wide_members = {
            int(member["number"]): member for member in wide_first["members"]
        }
        self.assertTrue(wide_members[402].get("gate_relaxed"))
        self.assertEqual(wide_first["order"], [401, 402, 403])
        wide_ledger = wide_data["omissions"]
        self.assertEqual(wide_ledger["selected_bundles"], 2)
        self.assertEqual(wide_ledger["emitted_bundles"], 2)
        self.assertEqual(wide_ledger["omitted_bundles"], 0)
        minimum_tokens = wide_ledger["minimum_tokens"]
        self.assertLess(minimum_tokens, wide_ledger["estimated_tokens"])

        rc, floor_packet, err = self._run_bundle(
            path, tmp.name, minimum_tokens
        )
        self.assertEqual(rc, 0, err)
        self.assertTrue(floor_packet.get("ok"), floor_packet)
        floor_data = floor_packet["data"]
        floor_ledger = floor_data["omissions"]
        self.assertEqual(floor_data["bundles"], [])
        self.assertEqual(floor_ledger["selected_bundles"], 2)
        self.assertEqual(floor_ledger["emitted_bundles"], 0)
        self.assertEqual(floor_ledger["omitted_bundles"], 2)
        self.assertLessEqual(floor_ledger["estimated_tokens"], minimum_tokens)

        below_budget = max(1, minimum_tokens - 8)
        rc, below_floor, err = self._run_bundle(path, tmp.name, below_budget)
        self.assertEqual(rc, 0, err)
        self.assertTrue(below_floor.get("ok"), below_floor)
        below_data = below_floor["data"]
        below_ledger = below_data["omissions"]
        self.assertEqual(below_data["bundles"], [])
        self.assertEqual(below_ledger["selected_bundles"], 2)
        self.assertEqual(below_ledger["emitted_bundles"], 0)
        self.assertEqual(below_ledger["omitted_bundles"], 2)
        self.assertEqual(
            below_ledger["estimated_tokens"], below_ledger["minimum_tokens"]
        )
        self.assertGreater(below_ledger["estimated_tokens"], below_budget)

        limited = None
        for budget in (2_000, 1_500, 1_000, 750, 500, 350, 250, 175, 125):
            rc, candidate, err = self._run_bundle(path, tmp.name, budget)
            if rc != 0 or not candidate.get("ok"):
                continue
            data = candidate.get("data") or {}
            ledger = data.get("omissions") or {}
            if ledger.get("omitted_bundles", 0) > 0:
                limited = (budget, data)
                break

        self.assertIsNotNone(
            limited,
            "BUNDLE_BUDGET_LEDGER_MISSING: no bounded result reconciled omitted groups",
        )
        budget, data = limited
        omissions = data["omissions"]
        selected = omissions["selected_bundles"]
        emitted = omissions["emitted_bundles"]
        omitted = omissions["omitted_bundles"]
        self.assertEqual(selected, 2)
        self.assertGreater(emitted, 0)
        self.assertGreater(omitted, 0)
        self.assertEqual(emitted + omitted, selected)
        self.assertEqual(emitted, len(data["bundles"]))
        self.assertIs(data["truncated"], True)
        self.assertLessEqual(omissions["estimated_tokens"], budget)
        self.assertGreater(omissions["minimum_tokens"], 0)
        self.assertIsInstance(omissions["sections"], dict)
        self.assertEqual(omissions["reason"], "budget")

        first = next(
            bundle
            for bundle in data["bundles"]
            if set(_member_numbers(bundle)) == {401, 402, 403}
        )
        members = {
            int(member["number"]): member
            for member in first["members"]
            if isinstance(member, dict)
        }
        self.assertIn("gates", members[402])
        self.assertEqual(members[402].get("gates"), wide_members[402].get("gates"))
        self.assertEqual(
            members[402].get("gate_relaxed"), wide_members[402].get("gate_relaxed")
        )
        self.assertEqual(first["order"], wide_first["order"])
        self.assertTrue(first["open_pr_collisions"])
        self.assertEqual(
            first["open_pr_collisions"][0]["path"], "src/alpha.py"
        )

        rc, empty, err = self._run_bundle(
            path, tmp.name, 100_000, exclude="401,402,403,404,405,406"
        )
        self.assertEqual(rc, 0, err)
        self.assertTrue(empty.get("ok"), empty)
        empty_data = empty["data"]
        empty_ledger = empty_data["omissions"]
        self.assertEqual(empty_data["bundles"], [])
        self.assertEqual(empty_ledger["selected_bundles"], 0)
        self.assertEqual(empty_ledger["emitted_bundles"], 0)
        self.assertEqual(empty_ledger["omitted_bundles"], 0)
        self.assertIs(empty_data["truncated"], False)

        zero_emission = None
        for tiny_budget in (500, 350, 250, 175, 125, 100, 80, 60, 40, 20, 10, 1):
            rc, candidate, err = self._run_bundle(path, tmp.name, tiny_budget)
            if rc != 0 or not candidate.get("ok"):
                continue
            data = candidate.get("data") or {}
            ledger = data.get("omissions") or {}
            if ledger.get("selected_bundles") == 2 and ledger.get("emitted_bundles") == 0:
                zero_emission = (tiny_budget, data)
                break
        self.assertIsNotNone(
            zero_emission,
            "BUNDLE_BUDGET_ZERO_EMISSION: selected groups were indistinguishable from an empty selection",
        )
        _tiny_budget, data = zero_emission
        ledger = data["omissions"]
        self.assertEqual(data["bundles"], [])
        self.assertEqual(ledger["selected_bundles"], 2)
        self.assertEqual(ledger["emitted_bundles"], 0)
        self.assertEqual(ledger["omitted_bundles"], 2)
        self.assertEqual(ledger["reason"], "budget")
        self.assertGreater(ledger["minimum_tokens"], 0)


if __name__ == "__main__":
    unittest.main()
