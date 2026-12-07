"""Data contracts for birdwatcher trail request context and wetland trail items."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

ALLOWED_GUILDS: tuple[str, ...] = ("waders", "raptors", "waterfowl", "passerines")
ALLOWED_OPTICS: tuple[str, ...] = ("spotting_scope", "binoculars", "telephoto_lens")
ALLOWED_HABITATS: tuple[str, ...] = (
    "mudflat",
    "reedbed",
    "open_lagoon",
    "saltmarsh",
    "mangrove",
)


class BirderContextError(ValueError):
    """Structured domain validation error for malformed birding requests."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class BirderTrailContext:
    """Normalized birdwatcher profile and UTC observation window anchor."""

    request_id: str
    birder_id: str
    query_text: str
    query_tokens: tuple[str, ...]
    target_guilds: tuple[str, ...]
    optics_gear: str
    max_mudflat_km: float
    observation_utc: datetime
    observation_utc_iso: str
    target_slots: int
    domain_alignment_score: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "birder_id": self.birder_id,
            "query_text": self.query_text,
            "target_guilds": list(self.target_guilds),
            "optics_gear": self.optics_gear,
            "max_mudflat_km": self.max_mudflat_km,
            "observation_utc": self.observation_utc_iso,
            "target_slots": self.target_slots,
            "domain_alignment_score": round(self.domain_alignment_score, 6),
        }


@dataclass(frozen=True)
class CandidateTrail:
    """Normalized wetland birding trail candidate ready for feature extraction."""

    trail_id: str
    trail_name: str
    zone_id: str
    habitat_type: str
    primary_guild: str
    flock_density: float
    wind_gust_stability: float
    trail_accessibility: float
    mudflat_firmness: float
    distance_km: float
    hide_count: int
    base_relevance: float
    last_sighting_utc: datetime
    last_sighting_utc_iso: str
    tags: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "trail_id": self.trail_id,
            "trail_name": self.trail_name,
            "zone_id": self.zone_id,
            "habitat_type": self.habitat_type,
            "primary_guild": self.primary_guild,
            "flock_density": self.flock_density,
            "wind_gust_stability": self.wind_gust_stability,
            "trail_accessibility": self.trail_accessibility,
            "mudflat_firmness": self.mudflat_firmness,
            "distance_km": self.distance_km,
            "hide_count": self.hide_count,
            "base_relevance": self.base_relevance,
            "last_sighting_utc": self.last_sighting_utc_iso,
            "tags": list(self.tags),
        }


@dataclass(frozen=True)
class PreparedTrailPool:
    """Output of context preparation containing eligible and filtered trails."""

    context: BirderTrailContext
    eligible_trails: tuple[CandidateTrail, ...]
    filtered_out: tuple[dict[str, str], ...]
    status: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "context": self.context.to_dict(),
            "eligible_count": len(self.eligible_trails),
            "filtered_count": len(self.filtered_out),
            "filtered_out": list(self.filtered_out),
        }
