"""Independent unit tests for trail_fine_ranker module."""

from __future__ import annotations

import math
import unittest
from datetime import datetime, timezone
from decimal import Decimal

from birding_marsh_rank.birder_ctx_prep.contracts import BirderTrailContext, CandidateTrail
from birding_marsh_rank.core import PolicyCacheRegistry
from birding_marsh_rank.flock_welford.contracts import NormalizedFlockVector
from birding_marsh_rank.marsh_pol_store.contracts import DEFAULT_MARSH_POLICY, parse_marsh_policy
from birding_marsh_rank.trail_fine_ranker import FineRankScoringError, TrailFineRankerService


def _make_context(req_id: str, query: str, alignment: float) -> BirderTrailContext:
    obs = datetime(2026, 11, 15, 6, 45, tzinfo=timezone.utc)
    return BirderTrailContext(
        request_id=req_id,
        birder_id="birder-1",
        query_text=query,
        query_tokens=tuple(query.lower().split()),
        target_guilds=("waders",),
        optics_gear="spotting_scope",
        max_mudflat_km=8.0,
        observation_utc=obs,
        observation_utc_iso="2026-11-15T06:45:00Z",
        target_slots=4,
        domain_alignment_score=alignment,
    )


def _make_trail(trail_id: str, habitat: str, base_rel: float) -> tuple[CandidateTrail, NormalizedFlockVector]:
    dt = datetime(2026, 11, 15, 6, 15, tzinfo=timezone.utc)
    t = CandidateTrail(
        trail_id=trail_id,
        trail_name=trail_id,
        zone_id="outer-mudflat-sector",
        habitat_type=habitat,
        primary_guild="waders",
        flock_density=40.0,
        wind_gust_stability=0.8,
        trail_accessibility=0.85,
        mudflat_firmness=0.8,
        distance_km=3.0,
        hide_count=2,
        base_relevance=base_rel,
        last_sighting_utc=dt,
        last_sighting_utc_iso="2026-11-15T06:15:00Z",
        tags=("waders", habitat),
    )
    v = NormalizedFlockVector(
        trail_id=trail_id,
        z_scores={
            "flock_density": 0.5,
            "wind_gust_stability": 0.2,
            "trail_accessibility": 0.1,
            "mudflat_firmness": 0.0,
        },
        raw_values={"flock_density": 40.0},
        zero_variance_features=(),
    )
    return t, v


class TestTrailFineRanker(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = PolicyCacheRegistry("hash-v1")
        self.svc = TrailFineRankerService(cache_registry=self.registry)
        self.policy = parse_marsh_policy(1, "hash-v1", DEFAULT_MARSH_POLICY)

    def test_shifted_logsumexp_extreme_logits_and_decimal_unity(self) -> None:
        ctx = _make_context("req-extreme", "waders mudflat estuary", 0.9)
        t1, v1 = _make_trail("t-high", "mudflat", 500.0)
        t2, v2 = _make_trail("t-mid", "reedbed", 498.5)
        t3, v3 = _make_trail("t-low", "mangrove", -500.0)
        out = self.svc.score_single(ctx, [t1, t2, t3], [v1, v2, v3], self.policy)
        self.assertEqual(out.status, "FINE_RANKED_OK")
        self.assertEqual(out.prob_sum_decimal, Decimal("1.000000000"))
        for item in out.ranked_trails:
            self.assertTrue(math.isfinite(item.calibrated_prob))
        # Verify shifted softmax vs Decimal-precision reference
        logits = [item.scaled_logit for item in out.ranked_trails]
        m = max(logits)
        exps = [math.exp(x - m) for x in logits]
        ref_top = exps[0] / sum(exps)
        self.assertLess(abs(out.ranked_trails[0].calibrated_prob - ref_top), 1e-6)

    def test_ood_non_birding_query_rejected_despite_narrow_pool(self) -> None:
        ctx = _make_context("req-ood", "shopping mall espresso bowling arcade", 0.0)
        t1, v1 = _make_trail("t-a", "mudflat", -3.0)
        t2, v2 = _make_trail("t-b", "reedbed", -3.2)
        out = self.svc.score_single(ctx, [t1, t2], [v1, v2], self.policy)
        self.assertTrue(out.ood_rejected)
        self.assertEqual(out.status, "OOD_REJECTED")
        self.assertEqual(out.reason_code, "OOD_NON_BIRDING_QUERY")
        self.assertEqual(len(out.ranked_trails), 0)

    def test_temperature_calibration_reduces_ece(self) -> None:
        # Uncalibrated overconfident probabilities vs temperature-calibrated probabilities
        raw_logits = [3.5, 3.0, 2.5, 2.0, 1.8]
        labels = [1, 1, 0, 1, 0]
        uncal_probs = [1.0 / (1.0 + math.exp(-x)) for x in raw_logits]
        cal_probs = [1.0 / (1.0 + math.exp(-x / 3.5)) for x in raw_logits]
        ece_before = self.svc.evaluate_ece(uncal_probs, labels, num_bins=5)
        ece_after = self.svc.evaluate_ece(cal_probs, labels, num_bins=5)
        self.assertLess(ece_after, ece_before)

    def test_batch_invariance_with_padding(self) -> None:
        ctx_short = _make_context("req-short", "waders mudflat", 0.9)
        t1, v1 = _make_trail("t-s1", "mudflat", 2.8)
        t2, v2 = _make_trail("t-s2", "reedbed", 2.4)

        ctx_long = _make_context("req-long", "waders mudflat", 0.9)
        long_pairs = [_make_trail(f"t-l{i}", "mudflat", 1.5 + 0.2 * i) for i in range(6)]
        long_trails = [p[0] for p in long_pairs]
        long_vecs = [p[1] for p in long_pairs]

        single_out = self.svc.score_single(ctx_short, [t1, t2], [v1, v2], self.policy)
        batch_outs = self.svc.score_batch(
            [(ctx_short, [t1, t2], [v1, v2]), (ctx_long, long_trails, long_vecs)],
            self.policy,
        )
        batched_short = batch_outs[0]
        self.assertEqual(len(single_out.ranked_trails), len(batched_short.ranked_trails))
        for a, b in zip(single_out.ranked_trails, batched_short.ranked_trails):
            self.assertEqual(a.trail_id, b.trail_id)
            self.assertLess(abs(a.calibrated_prob - b.calibrated_prob), 1e-9)

    def test_config_hash_invalidation_forces_recompute(self) -> None:
        ctx = _make_context("req-cache", "waders mudflat", 0.9)
        t1, v1 = _make_trail("t-1", "mudflat", 3.0)
        t2, v2 = _make_trail("t-2", "reedbed", 2.0)

        first = self.svc.score_single(ctx, [t1, t2], [v1, v2], self.policy)
        second = self.svc.score_single(ctx, [t1, t2], [v1, v2], self.policy)
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)

        new_pol = parse_marsh_policy(2, "hash-v2", {**DEFAULT_MARSH_POLICY, "temperature": 2.4})
        self.registry.publish_config_hash("hash-v2", ("trail_fine_ranker",))
        third = self.svc.score_single(ctx, [t1, t2], [v1, v2], new_pol)
        self.assertFalse(third.cache_hit)
        self.assertEqual(third.config_hash, "hash-v2")
        self.assertNotAlmostEqual(first.ranked_trails[0].calibrated_prob, third.ranked_trails[0].calibrated_prob)

    def test_non_finite_logit_raises_structured_error(self) -> None:
        ctx = _make_context("req-bad", "waders mudflat", 0.9)
        t1, v1 = _make_trail("t-bad", "mudflat", float("inf"))
        with self.assertRaises(FineRankScoringError) as err:
            self.svc.score_single(ctx, [t1], [v1], self.policy)
        self.assertEqual(err.exception.code, "NON_FINITE_LOGIT")


if __name__ == "__main__":
    unittest.main()
