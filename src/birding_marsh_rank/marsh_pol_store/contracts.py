"""Policy specification contracts and validation for marsh ranking weights and tidal config."""

from __future__ import annotations

import copy
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any


class PolicyValidationError(ValueError):
    """Raised when a marsh policy payload violates domain invariants."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


DEFAULT_MARSH_POLICY: dict[str, Any] = {
    "policy_id": "marsh-autumn-flyway-v1",
    "effective_from_utc": "2026-10-01T00:00:00Z",
    "temperature": 1.35,
    "ood_energy_threshold": -1.15,
    "min_birding_alignment": 0.18,
    "diversity_window_size": 2,
    "target_slots": 6,
    "welford_eps": 1e-12,
    "feature_weights": {
        "flock_density": 0.42,
        "wind_gust_stability": 0.24,
        "trail_accessibility": 0.19,
        "mudflat_firmness": 0.15,
    },
    "guild_priors": {
        "waders": 1.15,
        "raptors": 1.12,
        "waterfowl": 1.05,
        "passerines": 0.98,
    },
    "optics_synergy": {
        "spotting_scope": {
            "mudflat": 0.35,
            "open_lagoon": 0.32,
            "saltmarsh": 0.22,
            "reedbed": 0.08,
            "mangrove": 0.10,
        },
        "binoculars": {
            "reedbed": 0.28,
            "mangrove": 0.30,
            "saltmarsh": 0.18,
            "mudflat": 0.14,
            "open_lagoon": 0.16,
        },
        "telephoto_lens": {
            "reedbed": 0.26,
            "mudflat": 0.24,
            "open_lagoon": 0.25,
            "mangrove": 0.22,
            "saltmarsh": 0.20,
        },
    },
    "habitat_quota_shares": {
        "mudflat": "0.30",
        "reedbed": "0.25",
        "open_lagoon": "0.20",
        "saltmarsh": "0.15",
        "mangrove": "0.10",
    },
    "tidal_decay_half_life_minutes": 90.0,
    "flyway_peak_boost": 1.28,
    "tide_active_boost": 1.18,
    "off_window_penalty": 0.72,
}


@dataclass(frozen=True)
class MarshPolicySpec:
    """Validated runtime policy governing all downstream ranking and reranking stages."""

    version: int
    policy_id: str
    config_hash: str
    temperature: float
    ood_energy_threshold: float
    min_birding_alignment: float
    diversity_window_size: int
    target_slots: int
    welford_eps: float
    feature_weights: dict[str, float]
    guild_priors: dict[str, float]
    optics_synergy: dict[str, dict[str, float]]
    habitat_quota_shares: dict[str, str]
    tidal_decay_half_life_minutes: float
    flyway_peak_boost: float
    tide_active_boost: float
    off_window_penalty: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "policy_id": self.policy_id,
            "config_hash": self.config_hash,
            "temperature": self.temperature,
            "ood_energy_threshold": self.ood_energy_threshold,
            "min_birding_alignment": self.min_birding_alignment,
            "diversity_window_size": self.diversity_window_size,
            "target_slots": self.target_slots,
            "welford_eps": self.welford_eps,
            "feature_weights": dict(self.feature_weights),
            "guild_priors": dict(self.guild_priors),
            "optics_synergy": copy.deepcopy(self.optics_synergy),
            "habitat_quota_shares": dict(self.habitat_quota_shares),
            "tidal_decay_half_life_minutes": self.tidal_decay_half_life_minutes,
            "flyway_peak_boost": self.flyway_peak_boost,
            "tide_active_boost": self.tide_active_boost,
            "off_window_penalty": self.off_window_penalty,
        }


@dataclass(frozen=True)
class PolicyPublishOutcome:
    """Result of policy publish or rollback including downstream cache invalidation."""

    active_policy: MarshPolicySpec
    invalidation: dict[str, Any]
    storage_mode: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_policy": self.active_policy.to_dict(),
            "invalidation": self.invalidation,
            "storage_mode": self.storage_mode,
        }


def validate_policy_payload(raw_payload: dict[str, Any]) -> dict[str, Any]:
    """Validate and canonicalize a policy payload merged over defaults."""
    if not isinstance(raw_payload, dict):
        raise PolicyValidationError("INVALID_POLICY_PAYLOAD", "Policy payload must be a JSON object")
    merged = copy.deepcopy(DEFAULT_MARSH_POLICY)
    for key, val in raw_payload.items():
        if key in {"feature_weights", "guild_priors", "habitat_quota_shares"} and isinstance(val, dict):
            merged[key].update(val)
        elif key == "optics_synergy" and isinstance(val, dict):
            for gear, hab_map in val.items():
                if isinstance(hab_map, dict):
                    merged["optics_synergy"].setdefault(gear, {}).update(hab_map)
        elif key != "policy_version":
            merged[key] = val

    policy_id = str(merged.get("policy_id") or "").strip()
    if not policy_id:
        raise PolicyValidationError("MISSING_POLICY_ID", "policy_id must be non-empty")

    temperature = float(merged["temperature"])
    if temperature <= 0.0:
        raise PolicyValidationError("INVALID_TEMPERATURE", "temperature must be > 0")

    half_life = float(merged["tidal_decay_half_life_minutes"])
    if half_life <= 0.0:
        raise PolicyValidationError("INVALID_HALF_LIFE", "tidal_decay_half_life_minutes must be > 0")

    shares = merged.get("habitat_quota_shares", {})
    total_share = Decimal("0")
    normalized_shares: dict[str, str] = {}
    for hab, raw_share in shares.items():
        try:
            dec = Decimal(str(raw_share))
        except (InvalidOperation, ValueError) as exc:
            raise PolicyValidationError("INVALID_HABITAT_SHARE", f"Invalid share for {hab}: {raw_share}") from exc
        if dec < Decimal("0"):
            raise PolicyValidationError("NEGATIVE_HABITAT_SHARE", f"Negative quota share for {hab}")
        total_share += dec
        normalized_shares[str(hab)] = str(dec)
    if total_share != Decimal("1") and abs(total_share - Decimal("1")) > Decimal("1e-6"):
        raise PolicyValidationError(
            "HABITAT_QUOTA_SUM_ERROR",
            f"habitat_quota_shares must sum to 1.0, got {total_share}",
        )
    merged["habitat_quota_shares"] = normalized_shares
    return merged


def parse_marsh_policy(version: int, config_hash: str, payload: dict[str, Any]) -> MarshPolicySpec:
    """Convert validated dictionary into immutable MarshPolicySpec."""
    validated = validate_policy_payload(payload)
    return MarshPolicySpec(
        version=int(version),
        policy_id=str(validated["policy_id"]),
        config_hash=str(config_hash),
        temperature=float(validated["temperature"]),
        ood_energy_threshold=float(validated["ood_energy_threshold"]),
        min_birding_alignment=float(validated["min_birding_alignment"]),
        diversity_window_size=max(1, int(validated["diversity_window_size"])),
        target_slots=max(1, int(validated["target_slots"])),
        welford_eps=float(validated["welford_eps"]),
        feature_weights={str(k): float(v) for k, v in validated["feature_weights"].items()},
        guild_priors={str(k): float(v) for k, v in validated["guild_priors"].items()},
        optics_synergy={
            str(g): {str(h): float(w) for h, w in hm.items()}
            for g, hm in validated["optics_synergy"].items()
        },
        habitat_quota_shares={str(k): str(v) for k, v in validated["habitat_quota_shares"].items()},
        tidal_decay_half_life_minutes=float(validated["tidal_decay_half_life_minutes"]),
        flyway_peak_boost=float(validated["flyway_peak_boost"]),
        tide_active_boost=float(validated["tide_active_boost"]),
        off_window_penalty=float(validated["off_window_penalty"]),
    )
