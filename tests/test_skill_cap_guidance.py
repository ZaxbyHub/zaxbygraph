import re
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
SKILLS = (
    REPO_ROOT / "skills" / "zaxbygraph" / "SKILL.md",
    REPO_ROOT / "src" / "zaxbygraph" / "skills" / "zaxbygraph" / "SKILL.md",
)


def _flat(text: str) -> str:
    return re.sub(r"\s+", " ", text)


class SkillCapGuidanceTests(unittest.TestCase):
    def test_exit6_row_names_page_cap_and_its_remedy(self) -> None:
        for path in SKILLS:
            with self.subTest(path=path):
                raw = path.read_text(encoding="utf-8")
                row = next(line for line in raw.splitlines() if line.startswith("| `6` |"))
                row = _flat(row)
                self.assertIn('details.kind: "page_cap"', row)
                self.assertIn('details.kind: "text_budget"', row)
                self.assertIn("inspect `details.reason`", row)
                self.assertIn("claims --live --window-only", row)
                self.assertIn("An open-PR-list cap has no targeted CLI override", row)
                self.assertIn("For auth or transport failures", row)

    def test_caps_are_explained_per_command(self) -> None:
        for path in SKILLS:
            with self.subTest(path=path):
                text = _flat(path.read_text(encoding="utf-8"))
                self.assertIn("full comment feed is capped, use `claims --live --window-only`", text)
                self.assertIn("A full comment-feed cap affects `claims --live`", text)
                self.assertIn("not the separate `pr-guard` or per-issue comment reads", text)
                self.assertIn("use `claim N` to attempt work on one named issue", text)
                self.assertIn("`pr-guard N` for a read-only closing-PR check", text)
                self.assertIn("open-PR list itself is capped", text)
                self.assertIn("the CLI has no targeted override", text)
                self.assertIn("Never infer that omitted or unread entries mean work is available", text)


if __name__ == "__main__":
    unittest.main()
