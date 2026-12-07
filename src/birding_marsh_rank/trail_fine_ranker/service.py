"""Public service facade for fine-ranking, OOD rejection, and config-hash caching."""

from __future__ import annotations

import hashlib
import json
from typing import Sequence

from birding_marsh_rank.birder_ctx_prep.contracts import BirderTrailContext, CandidateTrail
from birding_marsh_rank.core.marsh_wal_store import PolicyCacheRegistry
from birding_marsh_rank.flock_welford.contracts import NormalizedFlockVector
from birding_marsh_rank.marsh_pol_store.contracts import MarshPolicySpec

from .contracts import FineRankOutcome
from .energy_scorer import (
    build_padded_slots,
    compute_expected_calibration_error,
    score_masked_slots,
)


class TrailFineRankerService:
    """Executes calibrated trail fine-ranking with cache-invalidation and batch invariance."""

    STAGE_NAME = "trail_fine_ranker"

    def __init__(self, cache_registry: PolicyCacheRegistry | None = None) -> None:
        self.cache_registry = cache_registry

    @staticmethod
    def _request_cache_key(
        context: BirderTrailContext,
        trails: Sequence[CandidateTrail],
    ) -> str:
        payload = {
            "request_id": context.request_id,
            "query": context.query_text,
            "optics": context.optics_gear,
            "guilds": list(context.target_guilds),
            "obs": context.observation_utc_iso,
            "trails": [(t.trail_id, t.base_relevance, t.flock_density) for t in trails],
        }
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]

    def score_single(
        self,
        context: BirderTrailContext,
        trails: Sequence[CandidateTrail],
        vectors: Sequence[NormalizedFlockVector],
        policy: MarshPolicySpec,
    ) -> FineRankOutcome:
        """Score a single birding trail pool with config_hash-bound stage caching."""
        cache_key = self._request_cache_key(context, trails)
        if self.cache_registry is not None:
            cached = self.cache_registry.get(
                self.STAGE_NAME,
                cache_key,
                config_hash=policy.config_hash,
            )
            if isinstance(cached, FineRankOutcome):
                return FineRankOutcome(
                    request_id=cached.request_id,
                    config_hash=cached.config_hash,
                    policy_version=cached.policy_version,
                    status=cached.status,
                    ood_rejected=cached.ood_rejected,
                    reason_code=cached.reason_code,
                    helmholtz_energy=cached.helmholtz_energy,
                    domain_alignment_score=cached.domain_alignment_score,
                    prob_sum_decimal=cached.prob_sum_decimal,
                    ranked_trails=cached.ranked_trails,
                    cache_hit=True,
                )

        slots = build_padded_slots(context, trails, vectors, policy, pad_to=None)
        outcome = score_masked_slots(context.request_id, context, slots, policy)
        if self.cache_registry is not None:
            self.cache_registry.put(
                self.STAGE_NAME,
                cache_key,
                outcome,
                config_hash=policy.config_hash,
            )
        return outcome

    def score_batch(
        self,
        items: Sequence[tuple[BirderTrailContext, Sequence[CandidateTrail], Sequence[NormalizedFlockVector]]],
        policy: MarshPolicySpec,
    ) -> list[FineRankOutcome]:
        """Score a variable-length batch padded to uniform width with strict batch invariance."""
        if not items:
            return []
        max_len = max(len(trails) for _, trails, _ in items)
        outcomes: list[FineRankOutcome] = []
        for context, trails, vectors in items:
            padded_slots = build_padded_slots(context, trails, vectors, policy, pad_to=max_len)
            outcomes.append(score_masked_slots(context.request_id, context, padded_slots, policy))
        return outcomes

    @staticmethod
    def evaluate_ece(confidences: Sequence[float], outcomes: Sequence[int], num_bins: int = 5) -> float:
        """Measure Expected Calibration Error across predictions."""
        return compute_expected_calibration_error(confidences, outcomes, num_bins=num_bins)
