"""Offline acceptance for bounded feed replay cost and explicit progress."""

from __future__ import annotations

import unittest

from change_cursor_support import ChangeCursorSupport
from fixtures import REPO, ts
from zaxbygraph.db import connect


class InventoryRetryCostTests(ChangeCursorSupport, unittest.TestCase):
    def _complete_head(self) -> str:
        code, payload, err = self._changes()
        self.assertEqual(code, 0, err)
        data = self._data(payload)
        self.assertTrue(data["coverage"]["complete"], data)
        return data["next_cursor"]

    def _stored_title(self, number: int) -> str:
        conn = connect(self.db)
        try:
            row = conn.execute(
                "SELECT title FROM items WHERE repo = ? AND number = ?", (REPO, number)
            ).fetchone()
        finally:
            conn.close()
        self.assertIsNotNone(row, f"expected stored item {number}")
        return row[0]

    @staticmethod
    def _is_abstention(data: dict) -> bool:
        return (
            not data["coverage"].get("complete", False)
            or data["has_more"]
            or data["scan_limited"]
            or not data["last_scanned_batch_complete"]
        )

    def test_stable_head_is_terminal_without_retry(self):
        self._seed()
        cursor = self._complete_head()

        requests = 0
        code, payload, err = self._changes(cursor, item=1, scan_budget=1)
        requests += 1
        self.assertEqual(code, 0, err)
        data = self._data(payload)
        self.assertEqual(data["events"], [])
        self.assertEqual(data["next_cursor"], cursor)
        self.assertEqual(data["scanned"], 0)
        self.assertFalse(self._is_abstention(data))
        self.assertEqual(requests, 1)

    def test_four_empty_filtered_pages_progress_with_one_bounded_replay(self):
        source = self._seed((1, 2, 3, 4, 5))
        cursor = self._complete_head()
        for number in (2, 3, 4, 5):
            source.issues[number]["title"] = f"unrelated change {number}"
            source.issues[number]["updated_at"] = ts(2000 + number)
            self._sync_numbers(source, number)
            self.assertEqual(self._stored_title(number), f"unrelated change {number}")

        requests = 0
        retries = 0
        scanned_rows = 0
        progressed_pages = 0
        abstentions = 0
        for page_number in range(4):
            code, payload, err = self._changes(cursor, item=1, scan_budget=1)
            requests += 1
            self.assertEqual(code, 0, err)
            data = self._data(payload)
            scanned_rows += data["scanned"]
            self.assertEqual(data["events"], [])
            self.assertEqual(data["scanned"], 1)
            self.assertNotEqual(data["next_cursor"], cursor)
            progressed_pages += 1
            if self._is_abstention(data):
                abstentions += 1

            # A retry replays the same input cursor once. It must reproduce
            # the page exactly and must not count as a second cursor advance.
            if page_number == 0:
                retry_code, retry_payload, retry_err = self._changes(
                    cursor, item=1, scan_budget=1
                )
                requests += 1
                retries += 1
                self.assertEqual(retry_code, 0, retry_err)
                retry_data = self._data(retry_payload)
                self.assertEqual(retry_data, data)
                if self._is_abstention(retry_data):
                    abstentions += 1

            self.assertEqual(data["has_more"], page_number < 3)
            self.assertEqual(data["scan_limited"], page_number < 3)
            cursor = data["next_cursor"]

        self.assertEqual(progressed_pages, 4)
        self.assertEqual(scanned_rows, 4)
        self.assertEqual(retries, 1)
        self.assertEqual(requests, progressed_pages + retries)
        self.assertLessEqual(requests, 5)
        self.assertEqual(abstentions, 4)
        self.assertEqual(abstentions / requests, 0.8)

    def test_repeated_relevant_writes_survive_one_same_cursor_retry(self):
        source = self._seed()
        cursor = self._complete_head()

        source.issues[1]["title"] = "relevant write one"
        source.issues[1]["updated_at"] = ts(2000)
        self._sync_numbers(source, 1)
        requests = 1
        code, first_payload, err = self._changes(cursor, item=1, limit=1, scan_budget=1)
        self.assertEqual(code, 0, err)
        first = self._data(first_payload)
        self.assertEqual([event["number"] for event in first["events"]], [1])
        first_sequence = first["events"][0]["sequence"]
        self.assertEqual(self._stored_title(1), "relevant write one")

        retry_code, retry_payload, retry_err = self._changes(
            cursor, item=1, limit=1, scan_budget=1
        )
        requests += 1
        self.assertEqual(retry_code, 0, retry_err)
        retry = self._data(retry_payload)
        self.assertEqual(retry, first)

        source.issues[1]["title"] = "relevant write two"
        source.issues[1]["updated_at"] = ts(3000)
        self._sync_numbers(source, 1)
        requests += 1
        code, second_payload, err = self._changes(
            first["next_cursor"], item=1, limit=1, scan_budget=1
        )
        self.assertEqual(code, 0, err)
        second = self._data(second_payload)
        self.assertEqual([event["number"] for event in second["events"]], [1])
        self.assertGreater(second["events"][0]["sequence"], first_sequence)
        self.assertEqual(self._stored_title(1), "relevant write two")
        self.assertFalse(second["has_more"])
        self.assertFalse(self._is_abstention(second))
        self.assertEqual(requests, 3)
        self.assertLessEqual(requests, 2 + 1)


if __name__ == "__main__":
    unittest.main()
