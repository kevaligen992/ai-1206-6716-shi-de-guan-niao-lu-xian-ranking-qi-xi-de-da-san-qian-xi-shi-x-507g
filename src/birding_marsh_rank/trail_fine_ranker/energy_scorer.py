"""Shifted LogSumExp calibration, Helmholtz OOD energy, and masked batch scoring."""

from __future__ import annotations

import math
from decimal import Decimal, ROUND_HALF_UP
from typing import Iterable, Sequence

from birding_marsh_rank.birder_ctx_prep.contracts import BirderTrailContext, CandidateTrail
from birding_marsh_rank.flock_welford.contracts import FLOCK_FEATURE_NAMES, NormalizedFlockVector
from birding_marsh_rank.marsh_pol_store.contracts import MarshPolicySpec

from .contracts import FineRankedTrail, FineRankOutcome, FineRankScoringError, PaddedTrailSlot

PROB_QUANTUM = Decimal("0.000000001")


def shifted_logsumexp_and_softmax(
    logits: Sequence[float],
    mask: Sequence[bool],
    temperature: float,
) -> tuple[float, list[float], list[Decimal]]:
    """Compute masked shifted LogSumExp and Decimal-conserving calibrated probabilities."""
    if temperature <= 0.0 or not math.isfinite(temperature):
        raise FineRankScoringError("INVALID_TEMPERATURE", f"Invalid temperature: {temperature}")
    if len(logits) != len(mask):
        raise FineRankScoringError("MASK_LENGTH_MISMATCH", "logits and mask length mismatch")

    active_indices = [idx for idx, active in enumerate(mask) if active]
    if not active_indices:
        raise FineRankScoringError("ALL_SLOTS_MASKED", "No unmasked candidate trails available")

    scaled = [0.0] * len(logits)
    for idx in active_indices:
        val = float(logits[idx])
        if not math.isfinite(val):
            raise FineRankScoringError("NON_FINITE_LOGIT", f"Non-finite logit at index {idx}: {val}")
        scaled[idx] = val / temperature

    max_scaled = max(scaled[idx] for idx in active_indices)
    exp_terms = [0.0] * len(logits)
    exp_sum = 0.0
    for idx in active_indices:
        diff = scaled[idx] - max_scaled
        term = math.exp(diff) if diff > -745.0 else 0.0
        exp_terms[idx] = term
        exp_sum += term

    if exp_sum <= 0.0 or not math.isfinite(exp_sum):
        raise FineRankScoringError("DEGENERATE_SOFTMAX_SUM", "Softmax denominator underflowed")

    log_z = max_scaled + math.log(exp_sum)
    helmholtz_energy = -temperature * log_z

    float_probs = [0.0] * len(logits)
    dec_probs = [Decimal("0.000000000")] * len(logits)
    for idx in active_indices:
        p = exp_terms[idx] / exp_sum
        float_probs[idx] = p
        dec_probs[idx] = Decimal(f"{p:.12f}").quantize(PROB_QUANTUM, rounding=ROUND_HALF_UP)

    dec_sum = sum(dec_probs[idx] for idx in active_indices)
    residual = Decimal("1.000000000") - dec_sum
    if residual != Decimal("0"):
        anchor_idx = max(active_indices, key=lambda i: (dec_probs[i], -i))
        adjusted = dec_probs[anchor_idx] + residual
        if adjusted >= Decimal("0"):
            dec_probs[anchor_idx] = adjusted
            float_probs[anchor_idx] = float(adjusted)

    return helmholtz_energy, float_probs, dec_probs


def compute_trail_logit(
    trail: CandidateTrail,
    vector: NormalizedFlockVector,
    context: BirderTrailContext,
    policy: MarshPolicySpec,
) -> float:
    """Compute raw pre-softmax logit from normalized features, guild prior, and optics synergy."""
    feat_score = 0.0
    for fname in FLOCK_FEATURE_NAMES:
        weight = policy.feature_weights.get(fname, 0.0)
        feat_score += weight * vector.z_scores.get(fname, 0.0)

    guild_mult = policy.guild_priors.get(trail.primary_guild, 1.0)
    guild_bonus = 0.45 if trail.primary_guild in context.target_guilds else -0.25
    optics_bonus = policy.optics_synergy.get(context.optics_gear, {}).get(trail.habitat_type, 0.0)
    tag_overlap = sum(1 for tok in context.query_tokens if tok in trail.tags)
    lexical_bonus = min(0.6, 0.15 * tag_overlap)
    hide_bonus = min(0.25, 0.05 * trail.hide_count)

    return (
        trail.base_relevance * guild_mult
        + feat_score
        + guild_bonus
        + optics_bonus
        + lexical_bonus
        + hide_bonus
    )


def compute_expected_calibration_error(
    confidences: Sequence[float],
    outcomes: Sequence[int],
    num_bins: int = 5,
) -> float:
    """Compute binned Expected Calibration Error (ECE) over probability predictions."""
    if len(confidences) != len(outcomes) or not confidences:
        raise FineRankScoringError("INVALID_ECE_INPUT", "confidences and outcomes must be equal non-empty")
    total = len(confidences)
    ece = 0.0
    for bin_idx in range(num_bins):
        low = bin_idx / num_bins
        high = (bin_idx + 1) / num_bins
        members = [
            (float(c), int(y))
            for c, y in zip(confidences, outcomes)
            if (low <= c < high) or (bin_idx == num_bins - 1 and c == 1.0)
        ]
        if not members:
            continue
        avg_conf = sum(c for c, _ in members) / len(members)
        avg_acc = sum(y for _, y in members) / len(members)
        ece += (len(members) / total) * abs(avg_conf - avg_acc)
    return ece


def score_masked_slots(
    request_id: str,
    context: BirderTrailContext,
    slots: Sequence[PaddedTrailSlot],
    policy: MarshPolicySpec,
) -> FineRankOutcome:
    """Score a possibly padded list of trail slots with strict mask isolation."""
    active_mask = [not slot.is_padded for slot in slots]
    if not any(active_mask):
        return FineRankOutcome(
            request_id=request_id,
            config_hash=policy.config_hash,
            policy_version=policy.version,
            status="EMPTY_CANDIDATE_POOL",
            ood_rejected=False,
            reason_code="NO_ELIGIBLE_TRAILS",
            helmholtz_energy=0.0,
            domain_alignment_score=context.domain_alignment_score,
            prob_sum_decimal=Decimal("0.000000000"),
            ranked_trails=(),
        )

    raw_logits = [slot.raw_logit for slot in slots]
    helmholtz_energy, float_probs, dec_probs = shifted_logsumexp_and_softmax(
        logits=raw_logits,
        mask=active_mask,
        temperature=policy.temperature,
    )

    is_low_alignment = context.domain_alignment_score < policy.min_birding_alignment
    is_high_energy = helmholtz_energy > policy.ood_energy_threshold
    ood_rejected = is_low_alignment or (
        is_high_energy and context.domain_alignment_score < 0.35
    )

    if ood_rejected:
        return FineRankOutcome(
            request_id=request_id,
            config_hash=policy.config_hash,
            policy_version=policy.version,
            status="OOD_REJECTED",
            ood_rejected=True,
            reason_code="OOD_NON_BIRDING_QUERY",
            helmholtz_energy=helmholtz_energy,
            domain_alignment_score=context.domain_alignment_score,
            prob_sum_decimal=sum(dec_probs[i] for i, act in enumerate(active_mask) if act),
            ranked_trails=(),
        )

    active_items: list[tuple[int, PaddedTrailSlot, float, Decimal]] = [
        (i, slots[i], float_probs[i], dec_probs[i])
        for i, active in enumerate(active_mask)
        if active
    ]
    active_items.sort(key=lambda item: (-item[2], -item[1].raw_logit, item[1].trail_id))

    ranked: list[FineRankedTrail] = []
    for rank_idx, (_, slot, prob, dec_prob) in enumerate(active_items, start=1):
        ranked.append(
            FineRankedTrail(
                trail_id=slot.trail_id,
                trail_name=slot.trail_name,
                zone_id=slot.zone_id,
                habitat_type=slot.habitat_type,
                primary_guild=slot.primary_guild,
                distance_km=slot.distance_km,
                hide_count=slot.hide_count,
                last_sighting_utc_iso=slot.last_sighting_utc_iso,
                raw_logit=slot.raw_logit,
                scaled_logit=slot.raw_logit / policy.temperature,
                calibrated_prob=prob,
                calibrated_prob_decimal=dec_prob,
                fine_rank=rank_idx,
            )
        )

    prob_sum_dec = sum((item.calibrated_prob_decimal for item in ranked), Decimal("0.000000000"))
    return FineRankOutcome(
        request_id=request_id,
        config_hash=policy.config_hash,
        policy_version=policy.version,
        status="FINE_RANKED_OK",
        ood_rejected=False,
        reason_code="OK",
        helmholtz_energy=helmholtz_energy,
        domain_alignment_score=context.domain_alignment_score,
        prob_sum_decimal=prob_sum_dec,
        ranked_trails=tuple(ranked),
    )


def build_padded_slots(
    context: BirderTrailContext,
    trails: Sequence[CandidateTrail],
    vectors: Sequence[NormalizedFlockVector],
    policy: MarshPolicySpec,
    pad_to: int | None = None,
) -> list[PaddedTrailSlot]:
    """Construct unpadded or padded trail slots for batch-invariant scoring."""
    vec_map = {v.trail_id: v for v in vectors}
    slots: list[PaddedTrailSlot] = []
    for trail in trails:
        vec = vec_map[trail.trail_id]
        logit = compute_trail_logit(trail, vec, context, policy)
        slots.append(
            PaddedTrailSlot(
                trail_id=trail.trail_id,
                trail_name=trail.trail_name,
                zone_id=trail.zone_id,
                habitat_type=trail.habitat_type,
                primary_guild=trail.primary_guild,
                distance_km=trail.distance_km,
                hide_count=trail.hide_count,
                last_sighting_utc_iso=trail.last_sighting_utc_iso,
                raw_logit=logit,
                is_padded=False,
            )
        )
    if pad_to is not None and pad_to > len(slots):
        for pad_idx in range(pad_to - len(slots)):
            slots.append(
                PaddedTrailSlot(
                    trail_id=f"__PAD_{pad_idx}__",
                    trail_name="PAD",
                    zone_id="PAD",
                    habitat_type="mudflat",
                    primary_guild="waders",
                    distance_km=0.0,
                    hide_count=0,
                    last_sighting_utc_iso=context.observation_utc_iso,
                    raw_logit=1e4,
                    is_padded=True,
                )
            )
    return slots
