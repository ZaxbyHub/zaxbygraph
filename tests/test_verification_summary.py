"""Snapshot sample summaries distinguish drift from unavailable items."""
from __future__ import annotations

import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fixtures import REPO
from test_snapshot import _bare, _build_store
from zaxbygraph.snapshot import (
    SnapshotError,
    _corpus_digest_conn,
    publish,
    pull,
)


class VerificationSummaryTests(unittest.TestCase):
    def test_pull_reports_changed_and_unavailable_samples_separately(self) -> None:
        td = Path(tempfile.mkdtemp(prefix="verify-summary_"))
        try:
            db, seeded = _build_store(td, return_source=True)
            bare = _bare(td)
            publish(db, str(bare), publisher="verify-summary")

            class _MixedSource:
                def get_issues(self, numbers):
                    out = {}
                    for number in numbers:
                        if number == 201:
                            payload = dict(seeded.issues[number])
                            payload["title"] += " (changed upstream)"
                            out[number] = (payload, None)
                        elif number == 202:
                            out[number] = (None, 404)
                        else:
                            out[number] = (seeded.issues[number], None)
                    return out

            with mock.patch(
                "random.sample",
                return_value=[201, 202, 203],
            ):
                result = pull(
                    td / "destination" / "history.db",
                    str(bare),
                    verify_sample=3,
                    source_factory=_MixedSource,
                )

            self.assertEqual(
                result["verify_sample"],
                {
                    "requested": 3,
                    "checked": 2,
                    "matched": 1,
                    "changed": 1,
                    "skipped": 1,
                },
            )
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_sample_comparison_failure_preserves_destination_digest(self) -> None:
        td = Path(tempfile.mkdtemp(prefix="verify-digest_"))
        try:
            db, seeded = _build_store(td, return_source=True)
            bare = _bare(td)
            publish(db, str(bare), publisher="verify-digest")

            destination = td / "destination" / "history.db"
            destination.parent.mkdir()
            shutil.copyfile(db, destination)

            def corpus_digest(path: Path) -> str:
                conn = sqlite3.connect(str(path))
                conn.row_factory = sqlite3.Row
                try:
                    return _corpus_digest_conn(conn, REPO)
                finally:
                    conn.close()

            digest_before = corpus_digest(destination)

            class _MalformedSecondSample:
                def get_issues(self, numbers):
                    changed = dict(seeded.issues[201])
                    changed["title"] += " (changed upstream)"
                    malformed = dict(seeded.issues[202])
                    malformed["labels"] = ["malformed label"]
                    return {
                        201: (changed, None),
                        202: (malformed, None),
                    }

            with (
                mock.patch(
                    "random.sample",
                    return_value=[201, 202],
                ),
                self.assertRaises(SnapshotError) as raised,
            ):
                pull(
                    destination,
                    str(bare),
                    verify_sample=2,
                    source_factory=_MalformedSecondSample,
                )

            self.assertEqual(raised.exception.code, "verify_failed")
            self.assertEqual(corpus_digest(destination), digest_before)
        finally:
            shutil.rmtree(td, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
