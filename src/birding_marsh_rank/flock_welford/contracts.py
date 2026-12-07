"""Contracts for Welford online trail feature statistics and normalized vectors."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

FLOCK_FEATURE_NAMES: tuple[str, ...] = (
    "flock_density",
    "wind_gust_stability",
    "trail_accessibility",
    "mudflat_firmness",
)


class WelfordInputError(ValueError):
    """Raised when feature extraction receives non-finite or malformed values."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class WelfordFeatureStats:
    """Single-feature Welford sufficient statistics."""

    feature_name: str
    sample_count: int
    mean: float
    m2: float
    variance: float
    std_safe: float
    is_zero_variance: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "feature_name": self.feature_name,
            "sample_count": self.sample_count,
            "mean": round(self.mean, 8),
            "variance": round(self.variance, 12),
            "std_safe": round(self.std_safe, 12),
            "is_zero_variance": self.is_zero_variance,
        }


@dataclass(frozen=True)
class NormalizedFlockVector:
    """Normalized feature representation for a single wetland trail candidate."""

    trail_id: str
    z_scores: dict[str, float]
    raw_values: dict[str, float]
    zero_variance_features: tuple[str, ...]
    is_padded: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "trail_id": self.trail_id,
            "z_scores": {k: round(v, 8) for k, v in self.z_scores.items()},
            "raw_values": {k: round(v, 6) for k, v in self.raw_values.items()},
            "zero_variance_features": list(self.zero_variance_features),
            "is_padded": self.is_padded,
        }


@dataclass(frozen=True)
class FlockNormalizationReport:
    """Full normalization output with per-feature Welford diagnostics."""

    request_id: str
    stats_by_feature: dict[str, WelfordFeatureStats]
    normalized_vectors: tuple[NormalizedFlockVector, ...]
    status: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "status": self.status,
            "stats_by_feature": {
                name: stat.to_dict() for name, stat in self.stats_by_feature.items()
            },
            "normalized_count": len(self.normalized_vectors),
        }
