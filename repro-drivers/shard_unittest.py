"""Run one unittest discovery shard and save its discovered and executed test IDs.

The caller supplies an absolute, fresh result path and runs this script through
the host's bounded process runner. A no-unittest shard exits 5 so the caller
can account for it separately with pytest.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MAX_TESTS = 5000
MAX_ID_LENGTH = 512


def _ids(suite: unittest.TestSuite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from _ids(test)
        else:
            test_id = test.id()
            if not isinstance(test_id, str) or len(test_id) > MAX_ID_LENGTH:
                raise ValueError("invalid or oversized test ID")
            yield test_id


class RecordingResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.started: list[str] = []
        self.outcomes: dict[str, str] = {}

    def startTest(self, test):
        test_id = test.id()
        if len(self.started) >= MAX_TESTS or len(test_id) > MAX_ID_LENGTH:
            raise ValueError("test result exceeds shard bounds")
        self.started.append(test_id)
        super().startTest(test)

    def addSuccess(self, test):
        self.outcomes[test.id()] = "passed"
        super().addSuccess(test)

    def addSkip(self, test, reason):
        self.outcomes[test.id()] = "skipped"
        super().addSkip(test, reason)

    def addFailure(self, test, err):
        self.outcomes[test.id()] = "failed"
        super().addFailure(test, err)

    def addError(self, test, err):
        self.outcomes[test.id()] = "error"
        super().addError(test, err)

    def addExpectedFailure(self, test, err):
        self.outcomes[test.id()] = "expected_failure"
        super().addExpectedFailure(test, err)

    def addUnexpectedSuccess(self, test):
        self.outcomes[test.id()] = "unexpected_success"
        super().addUnexpectedSuccess(test)

    def addSubTest(self, test, subtest, err):
        if err is not None:
            self.outcomes[test.id()] = "subtest_failure"
        super().addSubTest(test, subtest, err)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--pattern", required=True)
    parser.add_argument("--result", required=True, type=Path)
    parser.add_argument("--discover-only", action="store_true")
    args = parser.parse_args()
    if (Path(args.pattern).name != args.pattern or
            not ((args.pattern.startswith("test") and args.pattern.endswith(".py")) or
                 (args.discover_only and args.pattern == "test*.py"))):
        parser.error("pattern must be a test_*.py filename")
    if not args.result.is_absolute():
        parser.error("result must be an absolute fresh path")

    # Open exclusively before loading tests, so a retry cannot overwrite evidence.
    with args.result.open("x", encoding="utf-8", newline="\n") as output:
        sys.path.insert(0, str(ROOT))
        sys.path.insert(0, str(ROOT / "src"))
        sys.path.insert(0, str(ROOT / "tests"))
        suite = unittest.defaultTestLoader.discover(str(ROOT / "tests"), pattern=args.pattern)
        discovered = list(_ids(suite))
        if len(discovered) > MAX_TESTS:
            raise ValueError("discovery exceeds shard bounds")
        if args.discover_only:
            json.dump({"pattern": args.pattern, "discovered": discovered,
                       "counts": {"discovered": len(discovered)}}, output)
            output.write("\n")
            return 0
        start = time.monotonic()
        result = unittest.TextTestRunner(
            verbosity=2, buffer=True, resultclass=RecordingResult
        ).run(suite)
        result_data = {
            "pattern": args.pattern,
            "discovered": discovered,
            "started": result.started,
            "outcomes": result.outcomes,
            "counts": {
                "discovered": len(discovered),
                "run": result.testsRun,
                "failures": len(result.failures),
                "errors": len(result.errors),
                "skips": len(result.skipped),
                "expected_failures": len(result.expectedFailures),
                "unexpected_successes": len(result.unexpectedSuccesses),
            },
            "elapsed_seconds": round(time.monotonic() - start, 6),
        }
        json.dump(result_data, output, ensure_ascii=True, separators=(",", ":"))
        output.write("\n")
        if not discovered:
            return 5
        return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
