"""Independent unit tests for habitat_div_mix module."""

from __future__ import annotations

import unittest
from decimal import Decimal

from birding_marsh_rank.habitat_div_mix import DiversityMixError, HabitatDiversityService
from birding_marsh_rank.marsh_pol_store.contracts import DEFAULT_MARSH_POLICY, parse_marsh_policy
from birding_marsh_rank.trail_fine_ranker.contracts import FineRankedTrail, FineRankOutcome


def _make_fine_outcome(items: list[tuple[str, str, str, float]], ood: bool = False) -> FineRankOutcome:
    ranked = tuple(
        FineRankedTrail(
            trail_id=tid,
            trail_name=tid,
            zone_id="outer-mudflat-sector",
            habitat_type=hab,
            primary_guild=guild,
            distance_km=2.5,
            hide_count=2,
            last_sighting_utc_iso="2026-11-15T06:15:00Z",
            raw_logit=2.0,
            scaled_logit=1.5,
            calibrated_prob=prob,
            calibrated_prob_decimal=Decimal(f"{prob:.9f}"),
            fine_rank=idx,
        )
        for idx, (tid, hab, guild, prob) in enumerate(items, start=1)
    )
    return FineRankOutcome(
        request_id="mix-req-1",
        config_hash="hash-v1",
        policy_version=1,
        status="OOD_REJECTED" if ood else ("EMPTY_CANDIDATE_POOL" if not ranked else "FINE_RANKED_OK"),
        ood_rejected=ood,
        reason_code="OOD_NON_BIRDING_QUERY" if ood else "OK",
        helmholtz_energy=-1.5,
        domain_alignment_score=0.8,
        prob_sum_decimal=Decimal("1.000000000") if ranked else Decimal("0"),
        ranked_trails=ranked,
    )


class TestHabitatDivMix(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = HabitatDiversityService()
        self.policy = parse_marsh_policy(1, "hash-v1", DEFAULT_MARSH_POLICY)

    def test_hamilton_quota_conservation_across_prime_slot_counts(self) -> None:
        shares = {
            "mudflat": "0.3333",
            "reedbed": "0.3333",
            "open_lagoon": "0.1667",
            "saltmarsh": "0.1000",
            "mangrove": "0.0667",
        }
        for target in (1, 5, 7, 11, 17, 23):
            plan = self.svc.compute_quotas(target, shares)
            self.assertEqual(plan.allocated_total, target)
            self.assertEqual(sum(plan.quotas_by_habitat.values()), target)
            for q in plan.quotas_by_habitat.values():
                self.assertGreaterEqual(q, 0)

    def test_sliding_window_prevents_consecutive_same_habitat(self) -> None:
        # Top 3 fine-ranked trails are all mudflat; mixer must break consecutive mudflats
        fine = _make_fine_outcome([
            ("t1", "mudflat", "waders", 0.30),
            ("t2", "mudflat", "waders", 0.28),
            ("t3", "mudflat", "waders", 0.22),
            ("t4", "reedbed", "raptors", 0.10),
            ("t5", "open_lagoon", "waterfowl", 0.06),
            ("t6", "saltmarsh", "waders", 0.04),
        ])
        out = self.svc.mix_trails(fine, self.policy, target_slots=6)
        self.assertEqual(out.status, "DIVERSITY_MIXED_OK")
        self.assertEqual(out.consecutive_habitat_repeats, 0)
        habs = [t.habitat_type for t in out.mixed_trails]
        for a, b in zip(habs, habs[1:]):
            self.assertNotEqual(a, b)

    def test_single_habitat_exhaustion_records_relaxed_slots(self) -> None:
        fine = _make_fine_outcome([
            ("t1", "mudflat", "waders", 0.50),
            ("t2", "mudflat", "waders", 0.30),
            ("t3", "mudflat", "waders", 0.20),
        ])
        out = self.svc.mix_trails(fine, self.policy, target_slots=3)
        self.assertEqual(len(out.mixed_trails), 3)
        self.assertEqual(out.diversity_relaxed_slots, 2)
        self.assertTrue(out.mixed_trails[1].window_relaxed)

    def test_ood_and_empty_fine_outcomes_propagate_cleanly(self) -> None:
        ood_out = self.svc.mix_trails(_make_fine_outcome([], ood=True), self.policy, target_slots=4)
        self.assertEqual(ood_out.status, "OOD_REJECTED")
        self.assertEqual(len(ood_out.mixed_trails), 0)

        empty_out = self.svc.mix_trails(_make_fine_outcome([], ood=False), self.policy, target_slots=4)
        self.assertEqual(empty_out.status, "EMPTY_CANDIDATE_POOL")

    def test_invalid_quota_shares_raise_diversity_error(self) -> None:
        with self.assertRaises(DiversityMixError) as err:
            self.svc.compute_quotas(5, {"mudflat": "-0.2", "reedbed": "1.2"})
        self.assertEqual(err.exception.code, "NEGATIVE_SHARE")

    def test_guild_diversity_tie_break_when_habitats_differ(self) -> None:
        fine = _make_fine_outcome([
            ("t1", "mudflat", "waders", 0.34),
            ("t2", "saltmarsh", "waders", 0.33),
            ("t3", "reedbed", "raptors", 0.33),
        ])
        out = self.svc.mix_trails(fine, self.policy, target_slots=3)
        self.assertEqual(out.mixed_trails[0].trail_id, "t1")
        self.assertEqual(out.mixed_trails[1].primary_guild, "raptors")


if __name__ == "__main__":
    unittest.main()
