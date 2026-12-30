"""Regression controls for bounded review-thread reads and malformed fields."""

from __future__ import annotations

import json
import unittest
from unittest.mock import patch

import test_thread_controls as controls
from zaxbygraph import threads


class ThreadReviewControlTests(unittest.TestCase):
    def read_one_page(self, page: dict) -> dict:
        status, stdout, stderr, called = controls._request(page)
        self.assertEqual(status, 0, (stdout, stderr))
        self.assertEqual(stderr, "")
        called.assert_called_once()
        envelope = json.loads(stdout)
        self.assertIs(envelope["ok"], True)
        return envelope["data"]

    def test_page_cap_is_applied_to_the_graphql_request(self) -> None:
        page = controls._page(controls._row(), total=1)
        page_limit = len(json.dumps(page)) - 1

        with patch.object(threads, "_PAGE_BYTES", page_limit):
            status, stdout, stderr, called = controls._request(page)

        self.assertNotEqual(status, 0, (stdout, stderr))
        called.assert_called_once()
        payload = json.loads(stdout)
        self.assertIsNone(payload.get("data"))
        error = payload.get("error")
        self.assertIsInstance(error, dict)
        self.assertTrue(error.get("code"), payload)

    def test_explicit_null_id_is_incomplete_but_omitted_id_is_accepted(self) -> None:
        explicit_null_id = controls._row()
        explicit_null_id["id"] = None
        null_id_data = self.read_one_page(
            controls._page(explicit_null_id, total=1)
        )
        self.assertIs(null_id_data["incomplete"], True)
        self.assertEqual(null_id_data["total"], 1)

        omitted_id_data = self.read_one_page(
            controls._page(controls._row(None), total=1)
        )
        self.assertIs(omitted_id_data["incomplete"], False)
        self.assertEqual(len(omitted_id_data["threads"]), 1)

    def test_missing_author_key_is_incomplete_but_explicit_null_is_accepted(self) -> None:
        missing_author = controls._row()
        del missing_author["comments"]["nodes"][0]["author"]
        missing_data = self.read_one_page(
            controls._page(missing_author, total=1)
        )
        self.assertIs(missing_data["incomplete"], True)

        deleted_author = controls._row()
        deleted_author["comments"]["nodes"][0]["author"] = None
        deleted_data = self.read_one_page(
            controls._page(deleted_author, total=1)
        )
        self.assertIs(deleted_data["incomplete"], False)
        self.assertIsNone(deleted_data["threads"][0]["author"])

    def test_missing_line_key_is_incomplete_but_explicit_null_is_accepted(self) -> None:
        missing_line = controls._row()
        del missing_line["line"]
        missing_data = self.read_one_page(
            controls._page(missing_line, total=1)
        )
        self.assertIs(missing_data["incomplete"], True)

        null_line = controls._row()
        null_line["line"] = None
        null_line_data = self.read_one_page(
            controls._page(null_line, total=1)
        )
        self.assertIs(null_line_data["incomplete"], False)
        self.assertIsNone(null_line_data["threads"][0]["line"])
