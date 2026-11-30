"""Claims ingested by numbers-only sync can be anchored by fetch proof."""
from __future__ import annotations

from unittest.mock import patch

from fixtures import REPO, comment, issue, ts
from test_claims_targeted_anchor import _NumberedSource, _TargetedRefreshBase
from zaxbygraph.claims import (
    _sync_stamp,
    claims_gate_by_number,
    claims_listing,
    load_claims_config,
)
from zaxbygraph.sync import sync_repo


CLAIMED = 5
TOKEN = "NOSTAMP-ANCHOR-TOKEN-01"
CLAIM_AT = ts(60)
FETCH_AT = ts(120)


class NoListingStampAnchorTests(_TargetedRefreshBase):
    def _source_with_claim(self, *, include_claim: bool) -> _NumberedSource:
        source = _NumberedSource()
        source.add_issue(
            issue(
                CLAIMED,
                title="numbers only claim",
                state="open",
                created_at=ts(-7200),
                updated_at=ts(61 if include_claim else 30),
                comments=1 if include_claim else 0,
            )
        )
        if include_claim:
            claim = comment(
                9001,
                f"**Agent claim:** session={TOKEN} Working this issue now.",
                author="alice",
                created_at=CLAIM_AT,
            )
            claim["author_association"] = "MEMBER"
            claim["html_url"] = (
                f"https://github.com/{REPO}/issues/{CLAIMED}#issuecomment-9001"
            )
            source.issue_comments[CLAIMED].append(claim)
        return source

    def test_numbers_only_store_claim_is_active_and_gates(self) -> None:
        source = self._source_with_claim(include_claim=True)
        with patch("zaxbygraph.store.utcnow", return_value=FETCH_AT):
            result = sync_repo(self.conn, source, REPO, numbers=[CLAIMED])
        self.assertIsNone(result.get("last_error"), f"FIXTURE: numbers-only sync: {result}")
        self.conn.commit()
        self.assertIsNone(_sync_stamp(self.conn, REPO), "FIXTURE: no listing stamp was created")

        cfg = load_claims_config()
        listing = claims_listing(self.conn, REPO, cfg)["claims"]
        self.assertTrue(listing, "FIXTURE: the trusted claim was ingested")
        matching = [entry for entry in listing if entry.get("number") == CLAIMED]
        self.assertEqual(len(matching), 1, f"FIXTURE: exactly one claim: {listing}")
        entry = matching[0]
        self.assertIs(entry.get("trusted"), True, f"FIXTURE: claim is trusted: {entry}")
        self.assertIs(entry.get("active"), True, f"AC2-ACTIVE: proof anchors the claim: {entry}")
        self.assertAlmostEqual(
            entry["age_hours"],
            1.0 / 60.0,
            places=4,
            msg=f"AC2-AGE: proof-derived age should match the fetch: {entry}",
        )

        gate = claims_gate_by_number(self.conn, REPO, cfg)
        self.assertIn(CLAIMED, gate, f"AC2-GATE: the active claim gates its issue: {gate}")

    def test_numbers_only_claim_without_logged_fetch_stays_inactive(self) -> None:
        source = self._source_with_claim(include_claim=False)
        with patch("zaxbygraph.store.utcnow", return_value=FETCH_AT):
            result = sync_repo(self.conn, source, REPO, numbers=[CLAIMED])
        self.assertIsNone(result.get("last_error"), f"FIXTURE: numbers-only sync: {result}")
        self.conn.execute(
            "DELETE FROM fetch_log WHERE repo = ? AND resource = 'item' AND resource_id = ?",
            (REPO, str(CLAIMED)),
        )

        claim = comment(
            9002,
            f"**Agent claim:** session={TOKEN} Working this issue now.",
            author="alice",
            created_at=CLAIM_AT,
        )
        claim["author_association"] = "MEMBER"
        claim["html_url"] = (
            f"https://github.com/{REPO}/issues/{CLAIMED}#issuecomment-9002"
        )
        self.conn.execute(
            "INSERT INTO comments (github_id, repo, number, kind, author,"
            " author_association, created_at, updated_at, body, html_url, in_reply_to, raw_json)"
            " VALUES (?, ?, ?, 'issue_comment', ?, ?, ?, ?, ?, ?, NULL, '{}')",
            (
                9002, REPO, CLAIMED, "alice", "MEMBER", CLAIM_AT, CLAIM_AT,
                claim["body"], claim["html_url"],
            ),
        )
        self.conn.commit()
        self.assertIsNone(_sync_stamp(self.conn, REPO), "FIXTURE: no listing stamp was created")
        cfg = load_claims_config()
        listing = claims_listing(self.conn, REPO, cfg)["claims"]
        self.assertTrue(listing, "FIXTURE: manually stored trusted claim is visible")
        matching = [entry for entry in listing if entry.get("number") == CLAIMED]
        self.assertEqual(len(matching), 1, f"FIXTURE: exactly one claim: {listing}")
        self.assertIs(matching[0].get("active"), False, f"GUARD: no proof means inactive: {matching[0]}")
        self.assertIsNone(matching[0].get("age_hours"), f"GUARD: no proof means no age: {matching[0]}")
        self.assertNotIn(CLAIMED, claims_gate_by_number(self.conn, REPO, cfg))
