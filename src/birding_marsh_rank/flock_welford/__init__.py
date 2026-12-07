"""Online Welford feature statistics and zero-variance safe trail normalization."""

from .contracts import (
    FLOCK_FEATURE_NAMES,
    FlockNormalizationReport,
    NormalizedFlockVector,
    WelfordFeatureStats,
    WelfordInputError,
)
from .service import FlockWelfordService

__all__ = [
    "FLOCK_FEATURE_NAMES",
    "FlockNormalizationReport",
    "FlockWelfordService",
    "NormalizedFlockVector",
    "WelfordFeatureStats",
    "WelfordInputError",
]
