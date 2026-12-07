"""Independent unit tests for flyway_win_rerank module."""

from __future__ import annotations

import unittest

from birding_marsh_rank.core import PolicyCacheRegistry
from birding_marsh_rank.flyway_win_rerank import FlywayRerankError, FlywayWindowRerankService
from birding_marsh_rank.habitat_div_mix.contracts import (
    DiversityMixOutcome,
    MixedHabitatTrail,
    QuotaAllocationSummary,
)
from birding_marsh_rank.marsh_pol_store.contracts import DEFAULT_MARSH_POLICY, parse_marsh_policy


def _schedule_fixture() -> dict:
    return {
        "tide_windows": [
            {
                "window_id": "dawn-mudflat-win",
                "zone_id": "outer-mudflat-sector",
                "habitat_type": "mudflat",
                "start_utc": "2026-11-15T05:00:00Z",
                "end_utc": "2026-11-15T07:30:00Z",
                "peak_species_guild": "waders",
                "peak_multiplier": 1.35,
                "tide_stage": "rising",
            },
            {
                "window_id": "midmorning-saltmarsh-win",
                "zone_id": "outer-mudflat-sector",
                "habitat_type": "saltmarsh",
                "start_utc": "2026-11-15T07:30:00Z",
                "end_utc": "2026-11-15T10:00:00Z",
                "peak_species_guild": "waders",
                "peak_multiplier": 1.25,
                "tide_stage": "high_roost",
            },
        ],
        "migratory_peak_alerts": [
            {
                "alert_id": "sandpiper-stopover",
                "guild": "waders",
                "start_utc": "2026-11-15T06:00:00Z",
                "end_utc": "2026-11-15T09:00:00Z",
                "surge_weight": 1.28,
            }
        ],
    }


def _mix_fixture(trails: list[tuple[str, str, str, float, str]] | None = None) -> DiversityMixOutcome:
    items = trails or [
        ("t-mud", "mudflat", "waders", 0.45, "2026-11-15T07:10:00Z"),
        ("t-salt", "saltmarsh", "waders", 0.40, "2026-11-15T07:20:00Z"),
        ("t-reed", "reedbed", "raptors", 0.15, "2026-11-15T04:00:00Z"),
    ]
    mixed = tuple(
        MixedHabitatTrail(
            trail_id=tid,
            trail_name=tid,
            zone_id="outer-mudflat-sector" if hab != "reedbed" else "north-reedbed-dyke",
            habitat_type=hab,
            primary_guild=guild,
            distance_km=2.5,
            hide_count=2,
            last_sighting_utc_iso=sight_ts,
            calibrated_prob=prob,
            fine_rank=idx,
            diversity_slot=idx,
            quota_matched=True,
            window_relaxed=False,
        )
        for idx, (tid, hab, guild, prob, sight_ts) in enumerate(items, start=1)
    )
    return DiversityMixOutcome(
        request_id="fly-req-1",
        config_hash="hash-v1",
        status="DIVERSITY_MIXED_OK" if mixed else "EMPTY_CANDIDATE_POOL",
        quota_plan=QuotaAllocationSummary(len(mixed), {"mudflat": len(mixed)}, {}, len(mixed)),
        mixed_trails=mixed,
        consecutive_habitat_repeats=0,
        diversity_relaxed_slots=0,
    )


class TestFlywayWinRerank(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = PolicyCacheRegistry("hash-v1")
        self.svc = FlywayWindowRerankService(cache_registry=self.registry)
        self.svc.load_custom_schedule(_schedule_fixture())
        self.policy = parse_marsh_policy(1, "hash-v1", DEFAULT_MARSH_POLICY)

    def test_half_open_boundary_and_timezone_normalization(self) -> None:
        # 15:30:00+08:00 == 07:30:00Z -> strictly excluded from [05:00Z, 07:30Z), included in [07:30Z, 10:00Z)
        matched_boundary = self.svc.find_matching_windows("2026-11-15T15:30:00+08:00")
        self.assertEqual(matched_boundary, ["midmorning-saltmarsh-win"])

        matched_before = self.svc.find_matching_windows("2026-11-15T07:29:59Z")
        self.assertEqual(matched_before, ["dawn-mudflat-win"])

        matched_end = self.svc.find_matching_windows("2026-11-15T10:00:00Z")
        self.assertEqual(matched_end, [])

    def test_inverted_or_zero_length_interval_rejected(self) -> None:
        bad_sched = {
            "tide_windows": [
                {
                    "window_id": "bad-win",
                    "zone_id": "outer-mudflat-sector",
                    "habitat_type": "mudflat",
                    "start_utc": "2026-11-15T08:00:00Z",
                    "end_utc": "2026-11-15T08:00:00Z",
                    "peak_species_guild": "waders",
                    "peak_multiplier": 1.2,
                    "tide_stage": "rising",
                }
            ]
        }
        with self.assertRaises(FlywayRerankError) as err:
            self.svc.load_custom_schedule(bad_sched)
        self.assertEqual(err.exception.code, "INVALID_HALF_OPEN_INTERVAL")

    def test_freshness_decay_and_migratory_peak_reranking(self) -> None:
        # t-fresh sighted 5 min ago vs t-stale sighted 180 min ago (equal base prob)
        mix = _mix_fixture([
            ("t-stale", "mudflat", "waders", 0.45, "2026-11-15T04:00:00Z"),
            ("t-fresh", "mudflat", "waders", 0.45, "2026-11-15T06:55:00Z"),
        ])
        out = self.svc.rerank(mix, "2026-11-15T07:00:00Z", self.policy)
        self.assertEqual(out.status, "FLYWAY_RERANKED_OK")
        self.assertEqual(out.reranked_trails[0].trail_id, "t-fresh")
        self.assertGreater(out.reranked_trails[0].freshness_decay, out.reranked_trails[1].freshness_decay)
        self.assertIn("sandpiper-stopover", out.reranked_trails[0].matched_alert_ids)

    def test_empty_pool_rerank_returns_safe_status(self) -> None:
        empty_mix = DiversityMixOutcome(
            request_id="empty-req",
            config_hash="hash-v1",
            status="EMPTY_CANDIDATE_POOL",
            quota_plan=QuotaAllocationSummary(4, {"mudflat": 4}, {}, 4),
            mixed_trails=(),
            consecutive_habitat_repeats=0,
            diversity_relaxed_slots=0,
        )
        out = self.svc.rerank(empty_mix, "2026-11-15T07:00:00Z", self.policy)
        self.assertEqual(out.status, "EMPTY_CANDIDATE_POOL")
        self.assertEqual(len(out.reranked_trails), 0)

    def test_config_hash_invalidation_invalidates_flyway_cache(self) -> None:
        mix = _mix_fixture()
        first = self.svc.rerank(mix, "2026-11-15T07:00:00Z", self.policy)
        second = self.svc.rerank(mix, "2026-11-15T07:00:00Z", self.policy)
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)

        new_pol = parse_marsh_policy(
            2,
            "hash-v2",
            {**DEFAULT_MARSH_POLICY, "tidal_decay_half_life_minutes": 30.0},
        )
        self.registry.publish_config_hash("hash-v2", ("flyway_win_rerank",))
        third = self.svc.rerank(mix, "2026-11-15T07:00:00Z", new_pol)
        self.assertFalse(third.cache_hit)
        self.assertEqual(third.config_hash, "hash-v2")

    def test_off_window_penalty_applied_when_outside_tidal_slots(self) -> None:
        mix = _mix_fixture([
            ("t-mud", "mudflat", "waders", 0.5, "2026-11-15T12:00:00Z"),
        ])
        out = self.svc.rerank(mix, "2026-11-15T12:15:00Z", self.policy)
        self.assertAlmostEqual(out.reranked_trails[0].tidal_multiplier, self.policy.off_window_penalty)
        self.assertEqual(out.reranked_trails[0].matched_window_ids, ())


if __name__ == "__main__":
    unittest.main()
