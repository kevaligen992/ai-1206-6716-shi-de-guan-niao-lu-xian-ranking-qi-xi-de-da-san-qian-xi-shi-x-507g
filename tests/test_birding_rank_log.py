"""Independent unit tests for birding_rank_log module."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from birding_marsh_rank.birder_ctx_prep.contracts import BirderTrailContext
from birding_marsh_rank.birding_rank_log import BirdingRankLogService
from birding_marsh_rank.core import MarshWalStore, PolicyCacheRegistry
from birding_marsh_rank.flyway_win_rerank.contracts import FlywayRerankOutcome, RerankedBirdingTrail
from birding_marsh_rank.marsh_pol_store.contracts import DEFAULT_MARSH_POLICY, parse_marsh_policy


def _make_ctx(req_id: str) -> BirderTrailContext:
    obs = datetime(2026, 11, 15, 6, 45, tzinfo=timezone.utc)
    return BirderTrailContext(
        request_id=req_id,
        birder_id="birder-log-test",
        query_text="waders mudflat hide",
        query_tokens=("waders", "mudflat", "hide"),
        target_guilds=("waders",),
        optics_gear="spotting_scope",
        max_mudflat_km=6.0,
        observation_utc=obs,
        observation_utc_iso="2026-11-15T06:45:00Z",
        target_slots=4,
        domain_alignment_score=0.9,
    )


def _make_rerank_outcome(req_id: str, cfg_hash: str, version: int, ood: bool = False) -> FlywayRerankOutcome:
    trails = () if ood else (
        RerankedBirdingTrail(
            final_rank=1,
            trail_id="trail-sandspit-01",
            trail_name="外滩涂观察堤",
            zone_id="outer-mudflat-sector",
            habitat_type="mudflat",
            primary_guild="waders",
            distance_km=3.2,
            hide_count=2,
            calibrated_prob=0.62,
            freshness_decay=0.95,
            tidal_multiplier=1.32,
            flyway_multiplier=1.25,
            final_score=0.97,
            matched_window_ids=("dawn-rising-tide",),
            matched_alert_ids=("spoon-billed-sandpiper-stopover",),
            diversity_slot=1,
        ),
    )
    return FlywayRerankOutcome(
        request_id=req_id,
        config_hash=cfg_hash,
        policy_version=version,
        observation_utc_iso="2026-11-15T06:45:00Z",
        status="OOD_REJECTED" if ood else "FLYWAY_RERANKED_OK",
        reranked_trails=trails,
        active_tidal_window_ids=("dawn-rising-tide",),
        active_migratory_alert_ids=("spoon-billed-sandpiper-stopover",),
    )


class TestBirdingRankLog(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "rank_log.sqlite3"
        self.export_dir = Path(self.tmp_dir.name) / "exports"
        self.registry = PolicyCacheRegistry("hash-v1")
        self.store = MarshWalStore(self.db_path, cache_registry=self.registry)
        self.svc = BirdingRankLogService(self.store, export_dir=self.export_dir)
        self.policy = parse_marsh_policy(1, "hash-v1", DEFAULT_MARSH_POLICY)

    def tearDown(self) -> None:
        self.store.close()
        self.tmp_dir.cleanup()

    def test_archive_and_atomic_json_export(self) -> None:
        ctx = _make_ctx("log-req-1")
        out = _make_rerank_outcome("log-req-1", "hash-v1", 1)
        rec = self.svc.archive_slate(ctx, out, self.policy, ood_rejected=False, reason_code="OK")
        self.assertEqual(rec.export_status, "ATOMIC_FILE")
        exported_path = Path(rec.export_path)
        self.assertTrue(exported_path.is_file())
        parsed = json.loads(exported_path.read_text(encoding="utf-8"))
        self.assertEqual(parsed["config_hash"], "hash-v1")
        self.assertEqual(parsed["reranked_trails"][0]["trail_id"], "trail-sandspit-01")

    def test_readonly_export_fallback_with_file_blocker(self) -> None:
        blocker_file = Path(self.tmp_dir.name) / "file_not_dir"
        blocker_file.write_text("blocker", encoding="utf-8")
        ctx = _make_ctx("log-req-ro")
        out = _make_rerank_outcome("log-req-ro", "hash-v1", 1)
        rec = self.svc.archive_slate(
            ctx,
            out,
            self.policy,
            ood_rejected=False,
            reason_code="OK",
            export_path_override=blocker_file / "cannot_create.json",
        )
        self.assertEqual(rec.export_status, "READONLY_FALLBACK")
        res = self.svc.list_slates(limit=5)
        self.assertEqual(res.total_returned, 1)

    def test_config_hash_filtering_and_ood_counting(self) -> None:
        self.svc.archive_slate(
            _make_ctx("req-ok"),
            _make_rerank_outcome("req-ok", "hash-v1", 1, ood=False),
            self.policy,
            ood_rejected=False,
            reason_code="OK",
        )
        self.svc.archive_slate(
            _make_ctx("req-ood"),
            _make_rerank_outcome("req-ood", "hash-v1", 1, ood=True),
            self.policy,
            ood_rejected=True,
            reason_code="OOD_NON_BIRDING_QUERY",
        )
        pol_v2 = parse_marsh_policy(2, "hash-v2", DEFAULT_MARSH_POLICY)
        self.registry.publish_config_hash("hash-v2", ("birding_rank_log",))
        self.svc.archive_slate(
            _make_ctx("req-v2"),
            _make_rerank_outcome("req-v2", "hash-v2", 2, ood=False),
            pol_v2,
            ood_rejected=False,
            reason_code="OK",
        )
        v1_only = self.svc.list_slates(limit=10, config_hash_filter="hash-v1")
        self.assertEqual(v1_only.total_returned, 2)
        self.assertEqual(v1_only.ood_rejected_count, 1)

    def test_query_cache_hit_and_invalidation_on_config_hash_change(self) -> None:
        self.svc.archive_slate(
            _make_ctx("req-c1"),
            _make_rerank_outcome("req-c1", "hash-v1", 1),
            self.policy,
            ood_rejected=False,
            reason_code="OK",
        )
        q1 = self.svc.list_slates(limit=10)
        q2 = self.svc.list_slates(limit=10)
        self.assertFalse(q1.cache_hit)
        self.assertTrue(q2.cache_hit)

        self.registry.publish_config_hash("hash-v3", ("birding_rank_log",))
        q3 = self.svc.list_slates(limit=10)
        self.assertFalse(q3.cache_hit)
        self.assertEqual(q3.active_config_hash, "hash-v3")

    def test_write_invalidates_stale_query_cache_under_same_hash(self) -> None:
        q1 = self.svc.list_slates(limit=10)
        self.assertFalse(q1.cache_hit)
        self.assertEqual(q1.total_returned, 0)
        self.svc.archive_slate(
            _make_ctx("req-new"),
            _make_rerank_outcome("req-new", "hash-v1", 1),
            self.policy,
            ood_rejected=False,
            reason_code="OK",
        )
        q2 = self.svc.list_slates(limit=10)
        self.assertFalse(q2.cache_hit)
        self.assertEqual(q2.total_returned, 1)

    def test_slate_id_is_deterministic_across_replays(self) -> None:
        ctx = _make_ctx("req-det")
        out = _make_rerank_outcome("req-det", "hash-v1", 1)
        r1 = self.svc.archive_slate(ctx, out, self.policy, ood_rejected=False, reason_code="OK")
        r2 = self.svc.archive_slate(ctx, out, self.policy, ood_rejected=False, reason_code="OK")
        self.assertEqual(r1.slate_id, r2.slate_id)


if __name__ == "__main__":
    unittest.main()
