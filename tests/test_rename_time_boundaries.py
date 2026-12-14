"""A timestamp tie must not be used to order conflicting rename witnesses."""

from fixtures import REPO, TempDBTest
from tests.test_rename_chain_queries import _file, _record_pr
from zaxbygraph import derive, query


class RenameTimeBoundaryTests(TempDBTest):
    def test_same_merge_time_does_not_bridge_predecessor_generations(self) -> None:
        changes = (
            (731, 10, _file("A.py")),
            (732, 20, _file("B.py", previous="A.py")),
            (733, 20, _file("C.py", previous="B.py")),
            (734, 30, _file("D.py", previous="C.py")),
            (735, 40, _file("D.py")),
        )
        for number, merged_at, record in changes:
            _record_pr(self.conn, REPO, number, merged_at, [record])

        history = query.file_history(self.conn, "D.py", repo=REPO)
        self.assertEqual(
            [row["number"] for row in history["entries"]],
            [735, 734, 733],
            "ordered C→D is usable, but tied A→B→C cannot establish B's generation",
        )
        self.assertTrue(history["rename_lineage"]["ambiguous"])
        churn = next(row for row in query.churn(self.conn, repo=REPO) if row["path"] == "D.py")
        self.assertTrue(churn["rename_lineage"]["ambiguous"])
        self.assertTrue(derive.coupling(self.conn, REPO, "D.py")["rename_lineage"]["ambiguous"])

    def test_previous_name_of_unmerged_rename_reports_unresolved_lineage(self) -> None:
        _record_pr(self.conn, REPO, 736, 50, [_file("draft.py", previous="old.py")])
        self.conn.execute(
            "UPDATE items SET merged_at=NULL WHERE repo=? AND number=736", (REPO,),
        )
        path = query.resolve_file_history_path(self.conn, REPO, "old.py")
        history = query.file_history(self.conn, path, repo=REPO)
        self.assertEqual(history["entries"], [])
        self.assertTrue(history["rename_lineage"]["unresolved"])
