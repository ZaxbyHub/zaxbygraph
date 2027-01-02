"""Regression for independent per-page and aggregate review-thread limits."""
import json
import os
import subprocess
import unittest
from unittest.mock import patch
import test_thread_controls as fixture
from zaxbygraph import threads

class PageBudgetPrecedenceTests(unittest.TestCase):
    def request(self, *, per_page_overflow, returncode=0, exact_page_boundary=False):
        first_page = fixture._page(fixture._row(), total=2, cursor="next")
        second_page = fixture._page(fixture._row("B"), total=2)
        fixture._connection(second_page)["nodes"][0]["comments"]["nodes"][0]["body"] = "long review " * 400
        first = json.dumps(first_page, ensure_ascii=False).encode("utf-8")
        second = json.dumps(second_page, ensure_ascii=False).encode("utf-8")
        remaining = 32
        page_limit = max(len(first), len(second) // 2) if per_page_overflow else len(second) + 1
        if exact_page_boundary:
            page_limit = len(second)
        self.assertLessEqual(len(first), page_limit)
        self.assertGreater(len(second), remaining)
        self.assertEqual(len(second) > page_limit, per_page_overflow)
        outputs = iter(((first, 0), (second, returncode)))
        def provider(*args, **kwargs):
            data, code = next(outputs)
            view = memoryview(data)
            while view:
                written = os.write(kwargs["stdout"], view)
                self.assertGreater(written, 0)
                view = view[written:]
            return subprocess.CompletedProcess(args, code)
        with patch.object(threads, "_PAGE_BYTES", page_limit), patch.object(
            threads, "_TOTAL_BYTES", len(first) + remaining
        ):
            status, out, err, called = fixture._request(transport=provider)
        self.assertEqual(called.call_count, 2)
        return status, json.loads(out), err

    def test_page_overflow_still_fails_when_aggregate_remainder_is_smaller(self):
        status, payload, err = self.request(per_page_overflow=True)
        self.assertEqual(status, 6, (payload, err))
        self.assertIsNone(payload["data"])
        self.assertEqual(payload["error"]["code"], "github_unreachable")

    def test_aggregate_only_overflow_retains_the_verified_prefix(self):
        status, payload, err = self.request(per_page_overflow=False)
        self.assertEqual(status, 0, (payload, err))
        self.assertEqual(err, "")
        self.assertTrue(payload["data"]["incomplete"])
        self.assertEqual(payload["data"]["total"], 2)
        self.assertEqual(len(payload["data"]["threads"]), 1)

    def test_exact_page_limit_with_aggregate_overflow_keeps_prefix(self):
        status, payload, err = self.request(per_page_overflow=False, exact_page_boundary=True)
        self.assertEqual(status, 0, (payload, err))
        self.assertTrue(payload["data"]["incomplete"])
        self.assertEqual(len(payload["data"]["threads"]), 1)

    def test_provider_failure_precedes_both_byte_limits(self):
        for code, status, key in ((1, 6, "github_unreachable"), (4, 1, "gh_unauthenticated")):
            with self.subTest(returncode=code):
                actual, payload, err = self.request(per_page_overflow=True, returncode=code)
                self.assertEqual(actual, status, (payload, err))
                self.assertIsNone(payload["data"])
                self.assertEqual(payload["error"]["code"], key)
