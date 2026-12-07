"""Independent unit tests for flock_welford module."""

from __future__ import annotations

import math
import unittest

from birding_marsh_rank.flock_welford import (
    FLOCK_FEATURE_NAMES,
    FlockWelfordService,
    WelfordInputError,
)


def _make_trail(
    trail_id: str,
    flock_density: float,
    wind_gust_stability: float = 0.8,
    trail_accessibility: float = 0.85,
    mudflat_firmness: float = 0.78,
    is_padded: bool = False,
) -> dict:
    return {
        "trail_id": trail_id,
        "flock_density": flock_density,
        "wind_gust_stability": wind_gust_stability,
        "trail_accessibility": trail_accessibility,
        "mudflat_firmness": mudflat_firmness,
        "is_padded": is_padded,
    }


class TestFlockWelford(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = FlockWelfordService(eps=1e-12)

    def test_large_offset_and_zero_variance_safety(self) -> None:
        # Large constant offset 1e7 + tiny spread causes naive E[x^2] - E[x]^2 to lose precision/go negative
        trails = [
            _make_trail("t1", 10_000_000.0 + 0.001, 0.75, 0.8, 0.7),
            _make_trail("t2", 10_000_000.0 + 0.002, 0.75, 0.8, 0.7),
            _make_trail("t3", 10_000_000.0 + 0.003, 0.75, 0.8, 0.7),
        ]
        report = self.svc.normalize_trails("req-offset", trails)
        self.assertEqual(report.status, "ZERO_VARIANCE_GUARDED")
        density_stat = report.stats_by_feature["flock_density"]
        expected_var = ((0.001) ** 2 + 0.0 + (0.001) ** 2) / 3.0
        self.assertAlmostEqual(density_stat.variance, expected_var, places=10)
        self.assertFalse(density_stat.is_zero_variance)
        self.assertTrue(report.stats_by_feature["wind_gust_stability"].is_zero_variance)
        for vec in report.normalized_vectors:
            self.assertEqual(vec.z_scores["wind_gust_stability"], 0.0)
            self.assertTrue(math.isfinite(vec.z_scores["flock_density"]))

    def test_padded_sentinels_do_not_contaminate_welford_stats(self) -> None:
        unpadded = [_make_trail("t1", 10.0), _make_trail("t2", 30.0)]
        padded = unpadded + [
            _make_trail("pad-1", 999999.0, 99.0, 99.0, 99.0, is_padded=True),
            _make_trail("pad-2", -999999.0, -99.0, -99.0, -99.0, is_padded=True),
        ]
        rep_a = self.svc.normalize_trails("req-u", unpadded)
        rep_b = self.svc.normalize_trails("req-p", padded)
        self.assertEqual(rep_a.stats_by_feature["flock_density"].mean, rep_b.stats_by_feature["flock_density"].mean)
        self.assertEqual(
            rep_a.normalized_vectors[0].z_scores["flock_density"],
            rep_b.normalized_vectors[0].z_scores["flock_density"],
        )

    def test_chan_parallel_partition_merge_matches_single_pass(self) -> None:
        vals_a = [12.5, 19.0, 27.3, 44.1]
        vals_b = [31.2, 55.8, 18.4]
        merged = self.svc.merge_partitions("flock_density", vals_a, vals_b)
        combined_trails = [_make_trail(f"t-{i}", v) for i, v in enumerate(vals_a + vals_b)]
        full = self.svc.normalize_trails("req-merge", combined_trails).stats_by_feature["flock_density"]
        self.assertEqual(merged.sample_count, full.sample_count)
        self.assertAlmostEqual(merged.mean, full.mean, places=11)
        self.assertAlmostEqual(merged.variance, full.variance, places=10)

    def test_empty_pool_returns_explicit_empty_status(self) -> None:
        report = self.svc.normalize_trails("req-empty", [])
        self.assertEqual(report.status, "EMPTY_FEATURE_POOL")
        self.assertEqual(len(report.normalized_vectors), 0)
        for fname in FLOCK_FEATURE_NAMES:
            self.assertTrue(report.stats_by_feature[fname].is_zero_variance)

    def test_non_finite_feature_raises_structured_error(self) -> None:
        with self.assertRaises(WelfordInputError) as err:
            self.svc.normalize_trails("req-nan", [_make_trail("t-nan", float("nan"))])
        self.assertEqual(err.exception.code, "NON_FINITE_FEATURE_VALUE")

    def test_frozen_corpus_stats_prevent_request_leakage(self) -> None:
        corpus = [_make_trail("c1", 20.0), _make_trail("c2", 40.0), _make_trail("c3", 60.0)]
        frozen = self.svc.fit_corpus_stats(corpus)
        rep_one = self.svc.normalize_trails("req-1", [_make_trail("q1", 50.0)], frozen_stats=frozen)
        rep_two = self.svc.normalize_trails(
            "req-2",
            [_make_trail("q1", 50.0), _make_trail("q2", 500.0)],
            frozen_stats=frozen,
        )
        self.assertAlmostEqual(
            rep_one.normalized_vectors[0].z_scores["flock_density"],
            rep_two.normalized_vectors[0].z_scores["flock_density"],
            places=12,
        )


if __name__ == "__main__":
    unittest.main()
