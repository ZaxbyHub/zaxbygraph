"""Render separate blind judge packets and the private answer key for #112."""

import argparse
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import random
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from benchmark_decision_fixtures import (
    OBSERVED_AT, answer_key, build_fixtures, missing_store_path, questions,
)
from fixtures import REPO
from zaxbygraph.cli import main as run_cli


class _FixtureClock(datetime):
    @classmethod
    def now(cls, tz=None):
        frozen = cls.fromisoformat(OBSERVED_AT.replace("Z", "+00:00"))
        return frozen.astimezone(tz or timezone.utc)


def _capture(db, tail):
    output = io.StringIO()
    with patch("zaxbygraph.cli.datetime", _FixtureClock), redirect_stdout(output), redirect_stderr(io.StringIO()):
        run_cli([*tail, "--repo", REPO, "--db", str(db), "--format", "compact"])
    envelope = json.loads(output.getvalue())
    envelope.pop("db", None)
    if envelope.get("error"):
        message = envelope["error"]["message"]
        envelope["error"]["message"] = message.replace(str(db), "<fixture database>")
    if isinstance(envelope.get("data"), dict):
        envelope["data"].pop("view", None)
    return envelope


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=False)
    rng = random.Random(112)
    first = []
    second = []
    mappings = []
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        cases = build_fixtures(root)
        for index, (case, prompt) in enumerate(zip(cases, questions(), strict=True), 101):
            views = ["full", "decision"]
            rng.shuffle(views)
            for lane, view in zip((first, second), views, strict=True):
                tail = ["brief", str(index), "--view", view]
                if case.scenario_id == "bot_filter":
                    tail.append("--no-bots")
                if case.scenario_id == "merged_closure":
                    envelopes = [
                        _capture(case.db_path, tail),
                        _capture(case.db_path, ["item", str(index)]),
                        _capture(case.db_path, ["item", "205"]),
                    ]
                elif case.scenario_id == "empty_vs_missing":
                    envelopes = [
                        _capture(case.db_path, ["open", "--kind", "issue"]),
                        _capture(missing_store_path(root), ["open", "--kind", "issue"]),
                    ]
                else:
                    envelopes = [_capture(case.db_path, tail)]
                label = f"{'A' if lane is first else 'B'}-{index}"
                lane.append({
                    "id": label,
                    "question": prompt["question"],
                    "envelopes": envelopes,
                })
                mappings.append({"id": label, "scenario": case.scenario_id, "view": view})
    for name, data in (
        ("judge-a.json", first),
        ("judge-b.json", second),
        ("key.json", {"mapping": mappings, "expected": answer_key()}),
    ):
        (args.output / name).write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
