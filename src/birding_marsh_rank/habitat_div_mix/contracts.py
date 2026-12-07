"""Data contracts for habitat diversity sliding-window mixing and slot quota conservation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class DiversityMixError(ValueError):
    """Raised on invalid quota share definitions or target slot counts."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class QuotaAllocationSummary:
    """Hamilton largest-remainder slot quota plan across wetland habitats."""

    target_slots: int
    quotas_by_habitat: dict[str, int]
    remainders_by_habitat: dict[str, str]
    allocated_total: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_slots": self.target_slots,
            "quotas_by_habitat": dict(self.quotas_by_habitat),
            "remainders_by_habitat": dict(self.remainders_by_habitat),
            "allocated_total": self.allocated_total,
        }


@dataclass(frozen=True)
class MixedHabitatTrail:
    """Trail slotted by diversity mixer with quota and window-relaxation provenance."""

    trail_id: str
    trail_name: str
    zone_id: str
    habitat_type: str
    primary_guild: str
    distance_km: float
    hide_count: int
    last_sighting_utc_iso: str
    calibrated_prob: float
    fine_rank: int
    diversity_slot: int
    quota_matched: bool
    window_relaxed: bool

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
            "calibrated_prob": self.calibrated_prob,
            "fine_rank": self.fine_rank,
            "diversity_slot": self.diversity_slot,
            "quota_matched": self.quota_matched,
            "window_relaxed": self.window_relaxed,
        }


@dataclass(frozen=True)
class DiversityMixOutcome:
    """Output of wetland habitat diversity mixing stage."""

    request_id: str
    config_hash: str
    status: str
    quota_plan: QuotaAllocationSummary
    mixed_trails: tuple[MixedHabitatTrail, ...]
    consecutive_habitat_repeats: int
    diversity_relaxed_slots: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "config_hash": self.config_hash,
            "status": self.status,
            "quota_plan": self.quota_plan.to_dict(),
            "consecutive_habitat_repeats": self.consecutive_habitat_repeats,
            "diversity_relaxed_slots": self.diversity_relaxed_slots,
            "mixed_trails": [t.to_dict() for t in self.mixed_trails],
        }
