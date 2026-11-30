"""A forced full sync advances the derived claims anchor past an older incremental stamp."""
from __future__ import annotations

from unittest.mock import patch

from fixtures import REPO, comment, issue, ts
from test_claims_targeted_anchor import _NumberedSource, _TargetedRefreshBase
from zaxbygraph import claims
from zaxbygraph.cli import _freshness
from zaxbygraph.sync import sync_repo


CLAIMED = 5
TOKEN = "FORCE-ANCHOR-TOKEN-0001"
CLAIM_AT = ts(5400)
INCREMENTAL_FINISH = ts(3600)
FORCED_FINISH = ts(7200)


class ForcedFullSyncAnchorTests(_TargetedRefreshBase):
    def test_forced_full_sync_anchor_matches_status(self) -> None:
        source = _NumberedSource()
        source.add_issue(
            issue(
                CLAIMED,
                title="forced full sync claim",
                state="open",
                created_at=ts(-7200),
                updated_at=ts(-3600),
            )
        )

        with patch("zaxbygraph.store.utcnow", return_value=ts(0)):
            first = sync_repo(self.conn, source, REPO)
        self.assertIsNone(first.get("last_error"), f"FIXTURE: first full sync: {first}")
        with patch("zaxbygraph.store.utcnow", return_value=INCREMENTAL_FINISH):
            incremental = sync_repo(self.conn, source, REPO)
        self.assertIsNone(
            incremental.get("last_error"), f"FIXTURE: incremental sync: {incremental}"
        )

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
        source.issues[CLAIMED]["comments"] = 1
        source.issues[CLAIMED]["updated_at"] = ts(5401)

        with patch("zaxbygraph.store.utcnow", return_value=FORCED_FINISH):
            forced = sync_repo(self.conn, source, REPO, force=True)
        self.assertIsNone(forced.get("last_error"), f"FIXTURE: forced full sync: {forced}")
        self.conn.commit()

        stamps = self.conn.execute(
            "SELECT last_incr_sync_at, last_full_sync_at FROM sync_state WHERE repo = ?",
            (REPO,),
        ).fetchone()
        self.assertEqual(stamps[0], INCREMENTAL_FINISH, "FIXTURE: old incremental stamp")
        self.assertEqual(stamps[1], FORCED_FINISH, "FIXTURE: newer forced-full stamp")
        synced_at = _freshness(self.conn, REPO)["synced_at"]
        derived_anchor = claims._sync_stamp(self.conn, REPO)
        self.assertEqual(synced_at, FORCED_FINISH, "FIXTURE: status reports newer full sync")
        self.assertEqual(
            derived_anchor,
            synced_at,
            "AC1-ANCHOR: derived claims use the same latest stamp as status",
        )

        entries = claims.claims_listing(
            self.conn, REPO, claims.load_claims_config()
        )["claims"]
        self.assertTrue(entries, "FIXTURE: forced full sync stores the claim comment")
        matching = [entry for entry in entries if entry.get("number") == CLAIMED]
        self.assertEqual(len(matching), 1, f"FIXTURE: exactly one stored claim: {entries}")
        entry = matching[0]
        self.assertIs(entry.get("trusted"), True, f"FIXTURE: trusted claim: {entry}")
        self.assertIs(entry.get("active"), True, f"AC1-AGE: claim remains active: {entry}")
        self.assertEqual(
            entry.get("age_hours"),
            0.5,
            "AC1-AGE: claim dated between the two sync stamps is aged from the later stamp",
        )
