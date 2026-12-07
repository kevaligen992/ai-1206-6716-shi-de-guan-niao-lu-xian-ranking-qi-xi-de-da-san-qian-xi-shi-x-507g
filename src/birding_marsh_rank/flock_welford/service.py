"""Service facade for online Welford wetland feature normalization."""

from __future__ import annotations

from typing import Iterable, Mapping

from .contracts import (
    FLOCK_FEATURE_NAMES,
    FlockNormalizationReport,
    WelfordFeatureStats,
)
from .welford_scaler import WelfordRunningEstimator, compute_welford_report


class FlockWelfordService:
    """Computes numerically safe trail feature statistics and z-scores."""

    def __init__(self, eps: float = 1e-12) -> None:
        self.eps = float(eps)

    def normalize_trails(
        self,
        request_id: str,
        trails: Iterable[object],
        frozen_stats: Mapping[str, WelfordFeatureStats] | None = None,
    ) -> FlockNormalizationReport:
        """Normalize a single request's trail pool without cross-request leakage."""
        return compute_welford_report(
            request_id=request_id,
            records=trails,
            eps=self.eps,
            frozen_stats=frozen_stats,
        )

    def fit_corpus_stats(self, trails: Iterable[object]) -> dict[str, WelfordFeatureStats]:
        """Fit baseline Welford statistics across historical marsh telemetry."""
        report = compute_welford_report("corpus-fit", trails, eps=self.eps)
        return report.stats_by_feature

    def merge_partitions(
        self,
        feature_name: str,
        partition_a: Iterable[float],
        partition_b: Iterable[float],
    ) -> WelfordFeatureStats:
        """Compute exact combined Welford statistics from two independent observation partitions."""
        if feature_name not in FLOCK_FEATURE_NAMES:
            raise ValueError(f"Unsupported feature: {feature_name}")
        est_a = WelfordRunningEstimator(feature_name, eps=self.eps)
        est_b = WelfordRunningEstimator(feature_name, eps=self.eps)
        est_a.update_many(partition_a)
        est_b.update_many(partition_b)
        return est_a.merge(est_b).finalize()

    def summarize_feature_health(self, report: FlockNormalizationReport) -> dict[str, object]:
        """Inspect normalized feature report for zero-variance guards and sample bounds."""
        zero_var_dims = [
            fname for fname, stat in report.stats_by_feature.items() if stat.is_zero_variance
        ]
        max_abs_z = 0.0
        for vec in report.normalized_vectors:
            for z_val in vec.z_scores.values():
                if abs(z_val) > max_abs_z:
                    max_abs_z = abs(z_val)
        return {
            "request_id": report.request_id,
            "status": report.status,
            "vector_count": len(report.normalized_vectors),
            "zero_variance_features": zero_var_dims,
            "max_abs_z_score": round(max_abs_z, 6),
        }
