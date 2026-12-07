"""Welford single-pass online mean/variance reducer immune to cancellation and div-by-zero."""

from __future__ import annotations

import math
from typing import Iterable, Mapping

from .contracts import (
    FLOCK_FEATURE_NAMES,
    FlockNormalizationReport,
    NormalizedFlockVector,
    WelfordFeatureStats,
    WelfordInputError,
)


class WelfordRunningEstimator:
    """Numerically stable single-pass variance accumulator for one continuous feature."""

    def __init__(self, feature_name: str, eps: float = 1e-12) -> None:
        if eps <= 0.0 or not math.isfinite(eps):
            raise WelfordInputError("INVALID_WELFORD_EPS", f"eps must be positive finite: {eps}")
        self.feature_name = feature_name
        self.eps = float(eps)
        self.count = 0
        self.mean = 0.0
        self.m2 = 0.0

    def update(self, value: float) -> None:
        if not math.isfinite(value):
            raise WelfordInputError(
                "NON_FINITE_FEATURE_VALUE",
                f"Feature {self.feature_name} received non-finite value: {value}",
            )
        self.count += 1
        delta = value - self.mean
        self.mean += delta / self.count
        delta2 = value - self.mean
        self.m2 += delta * delta2

    def update_many(self, values: Iterable[float]) -> None:
        for val in values:
            self.update(float(val))

    def merge(self, other: WelfordRunningEstimator) -> WelfordRunningEstimator:
        """Merge two Welford accumulators using Chan's parallel variance update."""
        if other.feature_name != self.feature_name:
            raise WelfordInputError(
                "FEATURE_MISMATCH",
                f"Cannot merge {self.feature_name} with {other.feature_name}",
            )
        merged = WelfordRunningEstimator(self.feature_name, eps=self.eps)
        if self.count == 0:
            merged.count, merged.mean, merged.m2 = other.count, other.mean, other.m2
            return merged
        if other.count == 0:
            merged.count, merged.mean, merged.m2 = self.count, self.mean, self.m2
            return merged
        total = self.count + other.count
        delta = other.mean - self.mean
        merged.count = total
        merged.mean = self.mean + delta * (other.count / total)
        merged.m2 = self.m2 + other.m2 + (delta * delta) * (self.count * other.count / total)
        return merged

    def finalize(self) -> WelfordFeatureStats:
        if self.count <= 0:
            return WelfordFeatureStats(
                feature_name=self.feature_name,
                sample_count=0,
                mean=0.0,
                m2=0.0,
                variance=0.0,
                std_safe=math.sqrt(self.eps),
                is_zero_variance=True,
            )
        raw_var = max(0.0, self.m2 / self.count)
        std_safe = math.sqrt(raw_var + self.eps)
        return WelfordFeatureStats(
            feature_name=self.feature_name,
            sample_count=self.count,
            mean=self.mean,
            m2=self.m2,
            variance=raw_var,
            std_safe=std_safe,
            is_zero_variance=raw_var <= self.eps,
        )

    @staticmethod
    def normalize_scalar(value: float, stats: WelfordFeatureStats) -> float:
        if stats.sample_count == 0:
            return 0.0
        if stats.is_zero_variance:
            return 0.0
        return (value - stats.mean) / stats.std_safe


def extract_feature_mapping(record: object) -> dict[str, float]:
    """Read the four marsh trail features from either a mapping or attribute object."""
    values: dict[str, float] = {}
    for fname in FLOCK_FEATURE_NAMES:
        if isinstance(record, Mapping):
            if fname not in record:
                raise WelfordInputError("MISSING_FEATURE", f"Missing trail feature: {fname}")
            raw_val = record[fname]
        else:
            if not hasattr(record, fname):
                raise WelfordInputError("MISSING_FEATURE", f"Missing trail attribute: {fname}")
            raw_val = getattr(record, fname)
        try:
            numeric = float(raw_val)
        except (TypeError, ValueError) as exc:
            raise WelfordInputError("INVALID_FEATURE_TYPE", f"Non-numeric {fname}: {raw_val}") from exc
        if not math.isfinite(numeric):
            raise WelfordInputError("NON_FINITE_FEATURE_VALUE", f"Non-finite {fname}: {numeric}")
        values[fname] = numeric
    return values


def compute_welford_report(
    request_id: str,
    records: Iterable[object],
    eps: float = 1e-12,
    frozen_stats: Mapping[str, WelfordFeatureStats] | None = None,
) -> FlockNormalizationReport:
    """Fit or apply Welford normalization per trail record while handling empty or constant pools."""
    rows: list[tuple[str, dict[str, float]]] = []
    for idx, rec in enumerate(records):
        is_padded = bool(rec.get("is_padded", False) if isinstance(rec, Mapping) else getattr(rec, "is_padded", False))
        if is_padded:
            continue
        trail_id = (
            str(rec.get("trail_id", f"trail-{idx}"))
            if isinstance(rec, Mapping)
            else str(getattr(rec, "trail_id", f"trail-{idx}"))
        )
        rows.append((trail_id, extract_feature_mapping(rec)))

    if not rows:
        empty_stats = {
            fname: WelfordRunningEstimator(fname, eps=eps).finalize()
            for fname in FLOCK_FEATURE_NAMES
        }
        return FlockNormalizationReport(
            request_id=request_id,
            stats_by_feature=empty_stats,
            normalized_vectors=(),
            status="EMPTY_FEATURE_POOL",
        )

    if frozen_stats is not None:
        stats_map = {fname: frozen_stats[fname] for fname in FLOCK_FEATURE_NAMES}
    else:
        accumulators = {fname: WelfordRunningEstimator(fname, eps=eps) for fname in FLOCK_FEATURE_NAMES}
        for _, feats in rows:
            for fname in FLOCK_FEATURE_NAMES:
                accumulators[fname].update(feats[fname])
        stats_map = {fname: acc.finalize() for fname, acc in accumulators.items()}

    zero_var_names = tuple(fname for fname, st in stats_map.items() if st.is_zero_variance)
    vectors: list[NormalizedFlockVector] = []
    for trail_id, feats in rows:
        z_scores = {
            fname: WelfordRunningEstimator.normalize_scalar(feats[fname], stats_map[fname])
            for fname in FLOCK_FEATURE_NAMES
        }
        vectors.append(
            NormalizedFlockVector(
                trail_id=trail_id,
                z_scores=z_scores,
                raw_values=feats,
                zero_variance_features=zero_var_names,
                is_padded=False,
            )
        )

    status = "ZERO_VARIANCE_GUARDED" if zero_var_names else "NORMALIZED_OK"
    return FlockNormalizationReport(
        request_id=request_id,
        stats_by_feature=stats_map,
        normalized_vectors=tuple(vectors),
        status=status,
    )
