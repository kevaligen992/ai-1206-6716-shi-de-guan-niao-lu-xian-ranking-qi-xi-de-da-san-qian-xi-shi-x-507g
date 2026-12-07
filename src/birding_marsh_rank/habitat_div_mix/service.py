"""Public service facade for wetland habitat diversity mixing and quota conservation."""

from __future__ import annotations

from decimal import Decimal
from typing import Mapping

from birding_marsh_rank.marsh_pol_store.contracts import MarshPolicySpec
from birding_marsh_rank.trail_fine_ranker.contracts import FineRankOutcome

from .contracts import DiversityMixOutcome, QuotaAllocationSummary
from .quota_mixer import allocate_hamilton_quotas, mix_habitat_diversity


class HabitatDiversityService:
    """Applies sliding-window habitat separation and Hamilton quota conservation."""

    def compute_quotas(
        self,
        target_slots: int,
        habitat_quota_shares: Mapping[str, str | float | Decimal],
    ) -> QuotaAllocationSummary:
        """Compute exact integer slot quotas per habitat summing to target_slots."""
        return allocate_hamilton_quotas(target_slots, habitat_quota_shares)

    def mix_trails(
        self,
        fine_outcome: FineRankOutcome,
        policy: MarshPolicySpec,
        target_slots: int | None = None,
    ) -> DiversityMixOutcome:
        """Reorder fine-ranked trails while preventing adjacent habitat runs."""
        return mix_habitat_diversity(fine_outcome, policy, target_slots=target_slots)

    def audit_diversity_balance(self, outcome: DiversityMixOutcome) -> dict[str, object]:
        """Compute realized habitat counts, quota adherence, and window repeat diagnostics."""
        realized_counts: dict[str, int] = {}
        guild_counts: dict[str, int] = {}
        quota_matched_count = 0
        for item in outcome.mixed_trails:
            realized_counts[item.habitat_type] = realized_counts.get(item.habitat_type, 0) + 1
            guild_counts[item.primary_guild] = guild_counts.get(item.primary_guild, 0) + 1
            if item.quota_matched:
                quota_matched_count += 1
        return {
            "request_id": outcome.request_id,
            "status": outcome.status,
            "slot_count": len(outcome.mixed_trails),
            "target_slots": outcome.quota_plan.target_slots,
            "allocated_quota_total": outcome.quota_plan.allocated_total,
            "realized_habitat_counts": realized_counts,
            "realized_guild_counts": guild_counts,
            "quota_matched_count": quota_matched_count,
            "consecutive_habitat_repeats": outcome.consecutive_habitat_repeats,
            "diversity_relaxed_slots": outcome.diversity_relaxed_slots,
        }
