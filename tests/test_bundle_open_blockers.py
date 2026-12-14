"""Only open prerequisites constrain an otherwise viable bundle."""

from tests import test_triage_bundle as fixtures


class _BlockerFixture(fixtures._StoreTestCase):
    keep_open_blocker = True

    @classmethod
    def _build(cls, conn):
        fixtures.BundlePayloadTests._build(conn)
        # 503 is a distinct stored issue. Close it before adding its edge so
        # 502 has a known, resolved prerequisite in the graph.
        changed = conn.execute(
            "UPDATE items SET state = 'closed' WHERE repo = ? AND number = 503",
            (fixtures.REPO,),
        ).rowcount
        assert changed == 1
        fixtures._insert_edge(conn, fixtures.REPO, 502, "blocked_by", 503)
        if not cls.keep_open_blocker:
            removed = conn.execute(
                "DELETE FROM edges WHERE repo = ? AND src_type = 'item'"
                " AND src_id = '502' AND rel = 'blocked_by'"
                " AND dst_type = 'item' AND dst_id = '501'",
                (fixtures.REPO,),
            ).rowcount
            assert removed >= 1
        conn.commit()

    def bundle(self):
        envelope = fixtures._cli_json(
            "bundle", "--db", str(self.db_path), "--repo", fixtures.REPO,
            "--format", "json", "--pool", "501,502", "--size", "2-2",
        )
        self.assertTrue(envelope["ok"], envelope)
        self.assertFalse(envelope["truncated"])
        bundles = envelope["data"]["bundles"]
        self.assertTrue(bundles, envelope["data"])
        return bundles[0]


class MixedOpenClosedBlockersTests(_BlockerFixture):
    def test_closed_blocker_does_not_prevent_open_blocker_bundle(self):
        bundle = self.bundle()
        self.assertEqual(bundle["order"], [501, 502])
        member = next(member for member in bundle["members"] if member["number"] == 502)
        self.assertTrue(member["gate_relaxed"])


class ClosedBlockersOnlyTests(_BlockerFixture):
    keep_open_blocker = False

    def test_closed_blocker_alone_does_not_relax_a_gate(self):
        bundle = self.bundle()
        self.assertEqual({member["number"] for member in bundle["members"]}, {501, 502})
        member = next(member for member in bundle["members"] if member["number"] == 502)
        self.assertFalse(member.get("gate_relaxed", False))
