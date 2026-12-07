"""Data contracts for tidal observation windows, migratory alerts, and final reranked trails."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any


class FlywayRerankError(ValueError):
    """Raised on malformed half-open UTC intervals or invalid decay parameters."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class TidalObservationWindow:
    """Half-open UTC tidal window [start_utc, end_utc) for a marsh zone and habitat."""

    window_id: str
    zone_id: str
    habitat_type: str
    start_utc: datetime
    end_utc: datetime
    peak_species_guild: str
    peak_multiplier: float
    tide_stage: str

    def contains(self, instant_utc: datetime) -> bool:
        """Evaluate strict half-open membership: start_utc <= instant_utc < end_utc."""
        return self.start_utc <= instant_utc < self.end_utc


@dataclass(frozen=True)
class MigratoryPeakAlert:
    """Half-open UTC migratory surge window [start_utc, end_utc) for a bird guild."""

    alert_id: str
    guild: str
    start_utc: datetime
    end_utc: datetime
    surge_weight: float

    def contains(self, instant_utc: datetime) -> bool:
        return self.start_utc <= instant_utc < self.end_utc


@dataclass(frozen=True)
class RerankedBirdingTrail:
    """Final wetland birding trail entry with tidal match and sighting freshness decay."""

    final_rank: int
    trail_id: str
    trail_name: str
    zone_id: str
    habitat_type: str
    primary_guild: str
    distance_km: float
    hide_count: int
    calibrated_prob: float
    freshness_decay: float
    tidal_multiplier: float
    flyway_multiplier: float
    final_score: float
    matched_window_ids: tuple[str, ...]
    matched_alert_ids: tuple[str, ...]
    diversity_slot: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "final_rank": self.final_rank,
            "trail_id": self.trail_id,
            "trail_name": self.trail_name,
            "zone_id": self.zone_id,
            "habitat_type": self.habitat_type,
            "primary_guild": self.primary_guild,
            "distance_km": self.distance_km,
            "hide_count": self.hide_count,
            "calibrated_prob": round(self.calibrated_prob, 9),
            "freshness_decay": round(self.freshness_decay, 6),
            "tidal_multiplier": round(self.tidal_multiplier, 6),
            "flyway_multiplier": round(self.flyway_multiplier, 6),
            "final_score": round(self.final_score, 9),
            "matched_window_ids": list(self.matched_window_ids),
            "matched_alert_ids": list(self.matched_alert_ids),
            "diversity_slot": self.diversity_slot,
        }


@dataclass(frozen=True)
class FlywayRerankOutcome:
    """Output of tidal-window & migratory-peak reranking stage."""

    request_id: str
    config_hash: str
    policy_version: int
    observation_utc_iso: str
    status: str
    reranked_trails: tuple[RerankedBirdingTrail, ...]
    active_tidal_window_ids: tuple[str, ...]
    active_migratory_alert_ids: tuple[str, ...]
    cache_hit: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "config_hash": self.config_hash,
            "policy_version": self.policy_version,
            "observation_utc": self.observation_utc_iso,
            "status": self.status,
            "cache_hit": self.cache_hit,
            "active_tidal_window_ids": list(self.active_tidal_window_ids),
            "active_migratory_alert_ids": list(self.active_migratory_alert_ids),
            "reranked_trails": [t.to_dict() for t in self.reranked_trails],
        }
