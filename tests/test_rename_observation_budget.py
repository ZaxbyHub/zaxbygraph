"""Retained diagnostics are bounded independently from current renames."""

from fixtures import REPO, TempDBTest
from test_rename_chain_queries import _file, _record_pr
from zaxbygraph import derive, query


class RenameObservationBudgetTests(TempDBTest):
    def seed_histories(self, retained_count: int) -> None:
        _record_pr(self.conn, REPO, 901, 10, [_file("before.py"), _file("literal.py")])
        _record_pr(
            self.conn, REPO, 902, 20,
            [_file("after.py", previous="before.py"), _file("literal.py")],
        )
        _record_pr(
            self.conn, REPO, 903, 30,
            [_file(f"historical-{n:03}.py", status="renamed") for n in range(retained_count)],
        )
        self.conn.execute(
            "UPDATE pr_files SET file_observation_retained=1 WHERE repo=? AND number=?",
            (REPO, 903),
        )
        self.conn.commit()

    def test_full_diagnostic_budget_preserves_current_history(self) -> None:
        self.seed_histories(400)

        current = query.file_history(self.conn, "after.py", repo=REPO)
        self.assertEqual(
            {entry["number"] for entry in current["entries"]}, {901, 902},
            "retained diagnostic budget disabled current history",
        )
        self.assertFalse(current["rename_lineage"]["limited"])

        historical = query.file_history(self.conn, "historical-399.py", repo=REPO)
        self.assertTrue(historical["rename_lineage"]["retained"])
        self.assertTrue(historical["rename_lineage"]["unresolved"])
        self.assertEqual(historical["rename_lineage"]["witnesses"], [])
        self.assertFalse(historical["rename_lineage"]["limited"])

    def test_diagnostic_overflow_reports_limits_without_disabling_lineage(self) -> None:
        self.seed_histories(401)

        current = query.file_history(self.conn, "after.py", repo=REPO)
        self.assertEqual(
            {entry["number"] for entry in current["entries"]}, {901, 902},
            "retained diagnostic budget disabled current history",
        )
        self.assertTrue(current["rename_lineage"]["limited"])
        self.assertTrue(current["rename_lineage"]["witnesses"])

        historical = query.file_history(self.conn, "historical-400.py", repo=REPO)
        self.assertTrue(historical["entries"][0]["file_observation_retained"])
        self.assertTrue(historical["rename_lineage"]["limited"])

        churn = {row["path"]: row for row in query.churn(self.conn, repo=REPO)}
        self.assertTrue(churn["after.py"]["rename_lineage"]["limited"])
        self.assertTrue(churn["literal.py"]["rename_lineage"]["limited"])

        coupled = derive.coupling(self.conn, REPO, "after.py")
        self.assertTrue(coupled["rename_lineage"]["limited"])
        self.assertTrue(coupled["rename_lineage"]["witnesses"])
