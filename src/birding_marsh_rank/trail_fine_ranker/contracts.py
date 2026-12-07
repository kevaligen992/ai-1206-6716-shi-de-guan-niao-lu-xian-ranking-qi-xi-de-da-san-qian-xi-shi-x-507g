"""Data contracts for calibrated fine-ranking scores, OOD energy, and padded batches."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any


class FineRankScoringError(ValueError):
    """Raised when fine-ranking receives invalid logits, temperature, or empty masks."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class PaddedTrailSlot:
    """Explicit maskable slot allowing rectangular batch scoring without cross-contamination."""

    trail_id: str
    trail_name: str
    zone_id: str
    habitat_type: str
    primary_guild: str
    distance_km: float
    hide_count: int
    last_sighting_utc_iso: str
    raw_logit: float
    is_padded: bool = False


@dataclass(frozen=True)
class FineRankedTrail:
    """Calibrated fine-ranked wetland trail with Decimal probability conservation."""

    trail_id: str
    trail_name: str
    zone_id: str
    habitat_type: str
    primary_guild: str
    distance_km: float
    hide_count: int
    last_sighting_utc_iso: str
    raw_logit: float
    scaled_logit: float
    calibrated_prob: float
    calibrated_prob_decimal: Decimal
    fine_rank: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "trail_id": self.trail_id,
            "trail_name": self.trail_name,
            "zone_id": self.zone_id,
            "habitat_type": self.habitat_type,
            "primary_guild": self.primary_guild,
            "distance_km": self.distance_km,
            "hide_count": self.hide_count,
            "last_sighting_utc": self.last_sighting_utc_iso,
            "raw_logit": round(self.raw_logit, 8),
            "scaled_logit": round(self.scaled_logit, 8),
            "calibrated_prob": self.calibrated_prob,
            "calibrated_prob_str": str(self.calibrated_prob_decimal),
            "fine_rank": self.fine_rank,
        }


@dataclass(frozen=True)
class FineRankOutcome:
    """Complete output of fine-ranking stage for one request."""

    request_id: str
    config_hash: str
    policy_version: int
    status: str
    ood_rejected: bool
    reason_code: str
    helmholtz_energy: float
    domain_alignment_score: float
    prob_sum_decimal: Decimal
    ranked_trails: tuple[FineRankedTrail, ...]
    cache_hit: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "config_hash": self.config_hash,
            "policy_version": self.policy_version,
            "status": self.status,
            "ood_rejected": self.ood_rejected,
            "reason_code": self.reason_code,
            "helmholtz_energy": round(self.helmholtz_energy, 8),
            "domain_alignment_score": round(self.domain_alignment_score, 6),
            "prob_sum_decimal": str(self.prob_sum_decimal),
            "cache_hit": self.cache_hit,
            "ranked_trails": [t.to_dict() for t in self.ranked_trails],
        }
