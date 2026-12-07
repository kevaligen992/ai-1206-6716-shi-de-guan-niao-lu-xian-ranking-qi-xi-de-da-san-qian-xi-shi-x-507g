"""Hamilton largest-remainder habitat quota allocator and sliding-window mixer."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_FLOOR
from typing import Mapping, Sequence

from birding_marsh_rank.marsh_pol_store.contracts import MarshPolicySpec
from birding_marsh_rank.trail_fine_ranker.contracts import FineRankedTrail, FineRankOutcome

from .contracts import (
    DiversityMixError,
    DiversityMixOutcome,
    MixedHabitatTrail,
    QuotaAllocationSummary,
)


def allocate_hamilton_quotas(
    target_slots: int,
    habitat_quota_shares: Mapping[str, str | float | Decimal],
) -> QuotaAllocationSummary:
    """Allocate integer habitat slot quotas conserving exact sum == target_slots."""
    if target_slots < 0:
        raise DiversityMixError("INVALID_TARGET_SLOTS", f"target_slots must be >= 0: {target_slots}")
    if not habitat_quota_shares:
        raise DiversityMixError("EMPTY_QUOTA_SHARES", "habitat_quota_shares must be non-empty")

    parsed_shares: dict[str, Decimal] = {}
    total_share = Decimal("0")
    for habitat, raw in habitat_quota_shares.items():
        try:
            dec = Decimal(str(raw))
        except (InvalidOperation, ValueError) as exc:
            raise DiversityMixError("INVALID_SHARE", f"Invalid quota share for {habitat}: {raw}") from exc
        if dec < Decimal("0"):
            raise DiversityMixError("NEGATIVE_SHARE", f"Negative share for {habitat}: {raw}")
        parsed_shares[str(habitat)] = dec
        total_share += dec

    if total_share <= Decimal("0"):
        raise DiversityMixError("ZERO_SHARE_SUM", "Sum of habitat quota shares must be > 0")

    quotas: dict[str, int] = {}
    remainders: dict[str, Decimal] = {}
    slots_dec = Decimal(target_slots)

    for habitat, share in parsed_shares.items():
        normalized = share / total_share
        exact = normalized * slots_dec
        floor_val = int(exact.to_integral_value(rounding=ROUND_FLOOR))
        quotas[habitat] = floor_val
        remainders[habitat] = exact - Decimal(floor_val)

    remaining = target_slots - sum(quotas.values())
    ranked_remainders = sorted(
        parsed_shares.keys(),
        key=lambda hab: (-remainders[hab], -parsed_shares[hab], hab),
    )
    for idx in range(remaining):
        chosen_hab = ranked_remainders[idx % len(ranked_remainders)]
        quotas[chosen_hab] += 1

    return QuotaAllocationSummary(
        target_slots=target_slots,
        quotas_by_habitat=quotas,
        remainders_by_habitat={hab: str(rem.normalize()) for hab, rem in remainders.items()},
        allocated_total=sum(quotas.values()),
    )


def mix_habitat_diversity(
    fine_outcome: FineRankOutcome,
    policy: MarshPolicySpec,
    target_slots: int | None = None,
) -> DiversityMixOutcome:
    """Reorder fine-ranked trails using sliding-window habitat separation and quotas."""
    effective_slots = target_slots if target_slots is not None else policy.target_slots
    quota_plan = allocate_hamilton_quotas(effective_slots, policy.habitat_quota_shares)

    if fine_outcome.ood_rejected or not fine_outcome.ranked_trails:
        return DiversityMixOutcome(
            request_id=fine_outcome.request_id,
            config_hash=fine_outcome.config_hash,
            status=fine_outcome.status,
            quota_plan=quota_plan,
            mixed_trails=(),
            consecutive_habitat_repeats=0,
            diversity_relaxed_slots=0,
        )

    pool: list[FineRankedTrail] = list(fine_outcome.ranked_trails)
    remaining_quotas = dict(quota_plan.quotas_by_habitat)
    window_size = max(1, policy.diversity_window_size)

    selected: list[MixedHabitatTrail] = []
    recent_habitats: list[str] = []
    recent_guilds: list[str] = []
    relaxed_slots = 0
    consecutive_repeats = 0

    limit = min(effective_slots, len(pool))
    while len(selected) < limit and pool:
        window_habs = set(recent_habitats[-(window_size - 1) :]) if window_size > 1 else set()
        last_hab = recent_habitats[-1] if recent_habitats else None
        last_guild = recent_guilds[-1] if recent_guilds else None

        # Tier 1: fits remaining habitat quota AND does not repeat habitat in sliding window
        # Tier 2: does not repeat immediate previous habitat (and prefers guild diversity)
        # Tier 3: fits remaining quota even if habitat repeats
        # Tier 4: highest calibrated probability fallback
        best_idx = -1
        best_key: tuple[int, int, int, float, int] | None = None
        for idx, cand in enumerate(pool):
            hab_quota_open = 1 if remaining_quotas.get(cand.habitat_type, 0) > 0 else 0
            no_window_repeat = 1 if cand.habitat_type not in window_habs and cand.habitat_type != last_hab else 0
            no_guild_repeat = 1 if cand.primary_guild != last_guild else 0
            tier_key = (
                no_window_repeat,
                hab_quota_open,
                no_guild_repeat,
                cand.calibrated_prob,
                -cand.fine_rank,
            )
            if best_key is None or tier_key > best_key:
                best_key = tier_key
                best_idx = idx

        chosen = pool.pop(best_idx)
        window_relaxed = last_hab is not None and chosen.habitat_type == last_hab
        if window_relaxed:
            relaxed_slots += 1
            consecutive_repeats += 1

        quota_matched = remaining_quotas.get(chosen.habitat_type, 0) > 0
        if quota_matched:
            remaining_quotas[chosen.habitat_type] -= 1

        selected.append(
            MixedHabitatTrail(
                trail_id=chosen.trail_id,
                trail_name=chosen.trail_name,
                zone_id=chosen.zone_id,
                habitat_type=chosen.habitat_type,
                primary_guild=chosen.primary_guild,
                distance_km=chosen.distance_km,
                hide_count=chosen.hide_count,
                last_sighting_utc_iso=chosen.last_sighting_utc_iso,
                calibrated_prob=chosen.calibrated_prob,
                fine_rank=chosen.fine_rank,
                diversity_slot=len(selected) + 1,
                quota_matched=quota_matched,
                window_relaxed=window_relaxed,
            )
        )
        recent_habitats.append(chosen.habitat_type)
        recent_guilds.append(chosen.primary_guild)

    return DiversityMixOutcome(
        request_id=fine_outcome.request_id,
        config_hash=fine_outcome.config_hash,
        status="DIVERSITY_MIXED_OK",
        quota_plan=quota_plan,
        mixed_trails=tuple(selected),
        consecutive_habitat_repeats=consecutive_repeats,
        diversity_relaxed_slots=relaxed_slots,
    )
