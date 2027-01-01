"""Portable, offline gh fixture for the live brief subprocess tests."""

from contextlib import contextmanager
import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch
from urllib.parse import urlsplit


BRIEF_HEAD_SHA = "deadbeef" * 5


@contextmanager
def brief_gh(directory: Path, repo: str, number: int):
    """Run a real child using the test interpreter on every supported OS."""
    executable = str(directory / "gh")
    run = subprocess.run

    def invoke(argv, **kwargs):
        if (not isinstance(argv, list) or len(argv) != 3
                or argv[:2] != [executable, "api"] or kwargs.get("shell")):
            raise AssertionError(f"unexpected gh invocation: {argv!r}")
        # The tested code supplies the complete gh argv. The adapter only
        # selects the portable fixture interpreter and its canned data.
        return run(
            [sys.executable, str(Path(__file__).resolve()), repo, str(number), *argv],
            **kwargs,
        )

    with patch.object(subprocess, "run", invoke):
        yield executable


def _serve() -> None:
    repo, number, executable, command, path = sys.argv[1:]
    if command != "api":
        raise SystemExit(2)
    with Path(executable + ".log").open("a", encoding="utf-8") as log:
        print(command, path, file=log)
    root = f"repos/{repo}"
    route = urlsplit(path).path
    if route == root:
        print("{}")
    elif route == f"{root}/commits/{BRIEF_HEAD_SHA}/check-runs":
        print(json.dumps({"total_count": 0, "check_runs": []}))
    else:
        suffix = {
            f"{root}/pulls/{number}": "pr",
            f"{root}/commits/{BRIEF_HEAD_SHA}/status": "status",
            f"{root}/pulls/{number}/reviews": "reviews",
        }.get(route)
        if suffix is None:
            raise SystemExit(3)
        print(Path(executable + "." + suffix).read_text(encoding="utf-8"))


if __name__ == "__main__":
    _serve()
