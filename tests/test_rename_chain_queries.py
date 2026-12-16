"""Acceptance checks for rename chains in history, churn, and coupling."""

from __future__ import annotations

import unittest

from fixtures import REPO, TempDBTest, issue, pr_file, pull, ts
from zaxbygraph import derive, query, store


def _record_pr(conn, repo: str, number: int, merged_at: int, files: list[dict]) -> None:
    listing = issue(number, kind="pr", updated_at=ts(merged_at + 1000))
    pull_raw = dict(pull(number, merged=True), updated_at=ts(merged_at + 1000))
    pull_raw["merged_at"] = ts(merged_at)
    store.ingest_item(
        conn,
        repo,
        listing,
        pull_raw=pull_raw,
        issue_comments=[],
        review_comments=[],
        reviews=[],
        files=files,
        include_patches=False,
        children_complete={"files": True},
    )
    conn.commit()


def _file(path: str, *, previous: str | None = None, status: str | None = None) -> dict:
    rec = pr_file(path, additions=2, deletions=1)
    rec["status"] = status or ("renamed" if previous is not None else "modified")
    rec["previous_filename"] = previous
    return rec


class RenameChainQueryTests(TempDBTest):
    def test_retained_rename_does_not_consume_current_lineage_budget(self) -> None:
        _record_pr(self.conn, REPO, 801, 10, [_file("before.py")])
        current = [_file("after.py", previous="before.py")]
        current.extend(_file(f"new-{n}", previous=f"old-{n}") for n in range(399))
        _record_pr(self.conn, REPO, 802, 20, current)
        _record_pr(
            self.conn, REPO, 803, 30,
            [_file("retained.py", previous="retained-origin.py")],
        )
        self.conn.execute(
            "UPDATE pr_files SET file_observation_retained=1 WHERE repo=? AND number=?",
            (REPO, 803),
        )
        self.conn.commit()

        history = query.file_history(self.conn, "after.py", repo=REPO)
        self.assertEqual(
            {entry["number"] for entry in history["entries"]}, {801, 802},
            "retained rename consumed the current-lineage budget",
        )
        self.assertFalse(history["rename_lineage"]["limited"])

        historical = query.file_history(self.conn, "retained.py", repo=REPO)
        self.assertTrue(historical["entries"][0]["file_observation_retained"])
        self.assertTrue(historical["rename_lineage"]["retained"])
        self.assertTrue(historical["rename_lineage"]["unresolved"])
        self.assertEqual(historical["rename_lineage"]["witnesses"], [])

    def test_current_rename_overflow_still_returns_literal_history(self) -> None:
        _record_pr(self.conn, REPO, 811, 10, [_file("before.py")])
        current = [_file("after.py", previous="before.py")]
        current.extend(_file(f"new-{n}", previous=f"old-{n}") for n in range(400))
        _record_pr(self.conn, REPO, 812, 20, current)

        history = query.file_history(self.conn, "after.py", repo=REPO)
        self.assertEqual([entry["number"] for entry in history["entries"]], [812])
        self.assertTrue(history["rename_lineage"]["limited"])

    def test_file_history_without_file_observation_retained_column(self) -> None:
        _record_pr(self.conn, REPO, 821, 10, [_file("before.py")])
        _record_pr(self.conn, REPO, 822, 20, [_file("after.py", previous="before.py")])
        self.conn.execute("ALTER TABLE pr_files DROP COLUMN file_observation_retained")

        history = query.file_history(self.conn, "after.py", repo=REPO)
        self.assertEqual({entry["number"] for entry in history["entries"]}, {821, 822})
        self.assertFalse(history["rename_lineage"]["limited"])
        self.assertFalse(history["rename_lineage"]["retained"])

    def test_chain_is_deduplicated_across_history_churn_and_coupling(self) -> None:
        sequence = [
            (701, "A.py", None),
            (702, "B.py", "A.py"),
            (703, "B.py", None),
            (704, "C.py", "B.py"),
            (705, "C.py", None),
        ]
        for merged_at, (number, path, previous) in enumerate(sequence, start=10):
            _record_pr(
                self.conn,
                REPO,
                number,
                merged_at,
                [_file(path, previous=previous), _file("tests/test_x.py")],
            )

        history = query.file_history(self.conn, "C.py", repo=REPO)
        numbers = [row["number"] for row in history["entries"]]
        self.assertEqual(set(numbers), {701, 702, 703, 704, 705})
        self.assertEqual(len(numbers), len(set(numbers)))

        churn = {row["path"]: row for row in query.churn(self.conn, repo=REPO)}
        self.assertEqual(churn["C.py"]["prs"], 5)

        coupled = derive.coupling(self.conn, REPO, "C.py")
        cochange = {row["path"]: row for row in coupled["results"]}
        self.assertEqual(coupled["population_prs"], 5)
        self.assertEqual(cochange["tests/test_x.py"]["support"], 5)
        self.assertNotIn("C.py", cochange)

    def test_deleted_and_recreated_name_starts_a_new_chain(self) -> None:
        records = [
            (711, 10, [_file("A.py"), _file("tests/test_x.py")]),
            (712, 20, [_file("B.py", previous="A.py", status="renamed"), _file("tests/test_x.py")]),
            (713, 30, [_file("B.py", status="removed"), _file("tests/test_x.py")]),
            (714, 40, [_file("B.py", status="added"), _file("tests/test_x.py")]),
            (715, 50, [_file("C.py", previous="B.py", status="renamed"), _file("tests/test_x.py")]),
        ]
        for number, merged_at, files in records:
            _record_pr(self.conn, REPO, number, merged_at, files)

        history = query.file_history(self.conn, "C.py", repo=REPO)
        numbers = [row["number"] for row in history["entries"]]
        self.assertIn(714, numbers)
        self.assertIn(715, numbers)
        self.assertNotIn(711, numbers)
        self.assertNotIn(712, numbers)
        self.assertNotIn(713, numbers)

    def test_repository_boundaries_and_cycles_do_not_duplicate_history(self) -> None:
        for number, merged_at, files in (
            (721, 10, [_file("A.py"), _file("tests/test_x.py")]),
            (722, 20, [_file("B.py", previous="A.py", status="renamed"), _file("tests/test_x.py")]),
            (723, 30, [_file("A.py", previous="B.py", status="renamed"), _file("tests/test_x.py")]),
        ):
            _record_pr(self.conn, REPO, number, merged_at, files)

        _record_pr(
            self.conn,
            "other/repo",
            724,
            40,
            [_file("A.py"), _file("tests/test_x.py")],
        )

        history = query.file_history(self.conn, "A.py", repo=REPO)
        numbers = [row["number"] for row in history["entries"]]
        self.assertEqual(len(numbers), len(set(numbers)))
        self.assertTrue({721, 723}.issubset(numbers))
        self.assertNotIn(724, numbers)
        other_history = query.file_history(self.conn, "A.py", repo="other/repo")
        self.assertEqual(
            [row["number"] for row in other_history["entries"]], [724]
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM items WHERE repo='other/repo' AND number=724"
            ).fetchone()[0],
            1,
        )


if __name__ == "__main__":
    unittest.main()
