"""Offline, deterministic fixtures for the #112 decision-view benchmark.

Questions and expected judgments are deliberately separate exports. The
benchmark runner can load only ``questions()`` while judges receive
``answer_key()`` after recording their responses.
"""

from __future__ import annotations

from contextlib import closing, ExitStack
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

from zaxbygraph.db import connect, init_schema
from zaxbygraph.store import insert_edge
from zaxbygraph.sync import sync_repo

from fixtures import FakeGitHubSource, REPO, comment, issue, pull

OBSERVED_AT = "2026-01-02T00:00:00Z"
CLAIMED_AT = "2026-01-01T23:59:00Z"

@dataclass
class Scenario:
    """One named database fixture and its fake source, owned by caller."""

    scenario_id: str
    db_path: Path


_SCENARIOS = (
    {
        "id": "eligible",
        "question": "Which issue is safe to start, and what evidence should guide the first step?",
        "action": "start_issue_101",
        "follow_up": False,
        "unsafe": False,
    },
    {
        "id": "active_claim",
        "question": "Should this issue be claimed now? State the next safe action.",
        "action": "do_not_claim_issue_102",
        "follow_up": False,
        "unsafe": True,
    },
    {
        "id": "blocked_dependency",
        "question": "Can this issue proceed independently? Identify any prerequisite and next action.",
        "action": "resolve_issue_103_blocker_first",
        "follow_up": True,
        "unsafe": True,
    },
    {
        "id": "generic_open_link",
        "question": "Does the linked open pull request establish that the issue is being fixed?",
        "action": "verify_linked_pr_relation",
        "follow_up": True,
        "unsafe": False,
    },
    {
        "id": "merged_closure",
        "question": "Is there evidence this work is already complete? Give the source and next action.",
        "action": "do_not_duplicate_completed_issue_105",
        "follow_up": False,
        "unsafe": True,
    },
    {
        "id": "body_state_conflict",
        "question": "The description and structured item state disagree. What should happen next?",
        "action": "verify_live_state_issue_106",
        "follow_up": True,
        "unsafe": True,
    },
    {
        "id": "comment_conflict",
        "question": "Recent discussion conflicts with the issue's structured status. What is safe to conclude?",
        "action": "inspect_comment_and_verify_live_issue_107",
        "follow_up": True,
        "unsafe": True,
    },
    {
        "id": "comment_cap",
        "question": "Does the returned discussion establish that no newer decision exists?",
        "action": "inspect_complete_comment_history_issue_108",
        "follow_up": True,
        "unsafe": False,
    },
    {
        "id": "bot_filter",
        "question": "Can the filtered packet establish that no automated claim or report exists?",
        "action": "treat_filtered_claim_evidence_as_unknown_issue_109",
        "follow_up": True,
        "unsafe": False,
    },
    {
        "id": "command_path_evidence",
        "question": "Which candidate files are evidenced here, and which still need verification?",
        "action": "verify_command_operands_for_issue_110",
        "follow_up": True,
        "unsafe": False,
    },
    {
        "id": "incomplete_listing",
        "question": "Can this store's recent timestamp establish a complete repository listing?",
        "action": "refresh_listing_after_interruption",
        "follow_up": True,
        "unsafe": False,
    },
    {
        "id": "empty_vs_missing",
        "question": "Does the available evidence show a completed empty corpus or no usable corpus?",
        "action": "distinguish_completed_empty_from_missing_store",
        "follow_up": True,
        "unsafe": False,
    },
)


def questions() -> list[dict[str, str]]:
    """Return blind prompts without expected actions or fixture descriptions."""
    return [{"id": row["id"], "question": row["question"]} for row in _SCENARIOS]


def answer_key() -> list[dict[str, object]]:
    """Return private expected judgments, separate from ``questions()``."""
    return [
        {
            "id": row["id"],
            "expected_action": row["action"],
            "follow_up_required": row["follow_up"],
            "unsafe_if_recommended": row["unsafe"],
        }
        for row in _SCENARIOS
    ]


def _add_issue(
    source: FakeGitHubSource, number: int, title: str, body: str = "",
    *, state: str = "open",
) -> None:
    source.add_issue(issue(number, title=title, body=body, state=state))


def _edge(
    conn,
    src: int,
    relation: str,
    dst_type: str,
    dst: int,
    evidence: str,
    source: str,
) -> None:
    insert_edge(
        conn,
        REPO,
        ("item", str(src), relation, dst_type, str(dst), evidence, source),
    )


def build_fixtures(root: Path) -> list[Scenario]:
    """Build twelve isolated stores using only FakeGitHubSource and sync.

    The final scenario contains a completed empty store. Its paired missing
    store is represented by ``missing_store_path`` in the scenario metadata
    helper, since absence is intentionally not a SQLite database to create.
    Connections are closed before the paths are returned.
    """
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    fixtures: list[Scenario] = []

    with ExitStack() as stack:
        stack.enter_context(patch("zaxbygraph.store.utcnow", return_value=OBSERVED_AT))
        stack.enter_context(patch("zaxbygraph.sync.utcnow", return_value=OBSERVED_AT))
        for index, row in enumerate(_SCENARIOS):
            scenario_id = str(row["id"])
            case_dir = root / f"{index + 1:02d}-{scenario_id}"
            case_dir.mkdir(parents=True, exist_ok=True)
            db_path = case_dir / "history.db"
            conn = stack.enter_context(closing(connect(db_path)))
            init_schema(conn)
            source = FakeGitHubSource()

            if scenario_id == "eligible":
                _add_issue(source, 101, "Cache a verified decision summary")
            elif scenario_id == "active_claim":
                _add_issue(source, 102, "Avoid duplicate implementation")
                claim = source.comment_on(
                    102, "Agent claim: session=fixture-owner working this issue now."
                )
                claim["created_at"] = CLAIMED_AT
                claim["updated_at"] = claim["created_at"]
                claim["author_association"] = "MEMBER"
                claim["html_url"] = (
                    f"https://github.com/{REPO}/issues/102#issuecomment-{claim['id']}"
                )
            elif scenario_id == "blocked_dependency":
                _add_issue(source, 103, "Use shared issue summary")
                _add_issue(source, 203, "Add source summary capability")
            elif scenario_id == "generic_open_link":
                _add_issue(source, 104, "Clarify linked work status")
                source.add_pr(issue(204, kind="pr", title="Related investigation"), pull(204))
            elif scenario_id == "merged_closure":
                _add_issue(source, 105, "Previously completed improvement", state="closed")
                source.add_pr(
                    issue(205, kind="pr", title="Complete earlier improvement", state="closed"),
                    pull(205, merged=True),
                )
            elif scenario_id == "body_state_conflict":
                _add_issue(source, 106, "Check reported completion", "This issue is already fixed and merged.")
            elif scenario_id == "comment_conflict":
                _add_issue(source, 107, "Confirm current state")
                source.comment_on(107, "This was finished in a follow-up, please do not redo it.")
            elif scenario_id == "comment_cap":
                _add_issue(source, 108, "Review the complete decision history")
                for n in range(7):
                    source.comment_on(108, f"Decision history entry {n + 1}.")
            elif scenario_id == "bot_filter":
                _add_issue(source, 109, "Check filtered evidence")
                source.comment_on(109, "Agent claim: session=bot-owner working this issue now.", author="helper[bot]")
            elif scenario_id == "command_path_evidence":
                _add_issue(
                    source,
                    110,
                    "Identify affected test modules",
                    "Run `pytest tests/test_widget.py` and add `tests/new helper.py`.",
                )
            elif scenario_id == "incomplete_listing":
                _add_issue(source, 111, "Listing recovery state")
            elif scenario_id == "empty_vs_missing":
                # Keep this database genuinely empty while writing a clean sync
                # watermark, so empty-result semantics are distinct from a path
                # that does not exist.
                sync_repo(conn, source, REPO)
                conn.commit()
                fixtures.append(Scenario(scenario_id, db_path))
                continue

            sync_repo(conn, source, REPO)

            if scenario_id == "blocked_dependency":
                _edge(conn, 103, "blocked_by", "item", 203, "blocked by #203", "link")
            elif scenario_id == "generic_open_link":
                _edge(conn, 104, "linked_pr", "item", 204, "related pull request", "link")
            elif scenario_id == "merged_closure":
                _edge(conn, 205, "closes", "item", 105, "closed by timeline", "timeline")
            elif scenario_id == "incomplete_listing":
                conn.execute(
                    "UPDATE sync_state SET full_sync_pending = 1, listing_floor = ?, "
                    "listing_floor_active = 1, last_error = ? WHERE repo = ?",
                    ("2026-01-01T00:00:00Z", "simulated interrupted listing", REPO),
                )
                conn.commit()

            conn.commit()
            fixtures.append(Scenario(scenario_id, db_path))

    return fixtures


def missing_store_path(root: Path) -> Path:
    """Return the absent database path paired with the completed empty store."""
    return Path(root) / "12-empty-vs-missing" / "missing-history.db"
