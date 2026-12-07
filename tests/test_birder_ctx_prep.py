"""Independent unit tests for birder_ctx_prep module."""

from __future__ import annotations

import unittest

from birding_marsh_rank.birder_ctx_prep import BirderContextError, BirderContextService


def _sample_request(obs_utc: str = "2026-11-15T14:30:00+08:00", max_km: float = 5.0) -> dict:
    return {
        "request_id": "ctx-req-001",
        "birder_profile": {
            "birder_id": "birder-test-1",
            "query_text": "estuary mudflat waders sandpiper hide",
            "target_guilds": ["shorebird", "raptor"],
            "optics_gear": "scope",
            "max_mudflat_km": max_km,
            "observation_utc": obs_utc,
            "target_slots": 4,
        },
        "trails": [
            {
                "trail_id": "trail-near",
                "trail_name": "近岸滩涂栈道",
                "zone_id": "outer-mudflat-sector",
                "habitat_type": "mudflat",
                "primary_guild": "waders",
                "flock_density": 42.0,
                "wind_gust_stability": 0.82,
                "trail_accessibility": 0.88,
                "mudflat_firmness": 0.79,
                "distance_km": 3.4,
                "hide_count": 2,
                "base_relevance": 2.9,
                "last_sighting_utc": "2026-11-15T06:00:00Z",
                "tags": ["waders", "mudflat"],
            },
            {
                "trail_id": "trail-far",
                "trail_name": "远滩涉禽堤",
                "zone_id": "outer-mudflat-sector",
                "habitat_type": "saltmarsh",
                "primary_guild": "waders",
                "flock_density": 50.0,
                "wind_gust_stability": 0.75,
                "trail_accessibility": 0.65,
                "mudflat_firmness": 0.68,
                "distance_km": 7.2,
                "hide_count": 1,
                "base_relevance": 3.1,
                "last_sighting_utc": "2026-11-15T05:50:00Z",
                "tags": ["waders", "saltmarsh"],
            },
        ],
    }


class TestBirderCtxPrep(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = BirderContextService()

    def test_timezone_offset_normalizes_to_utc(self) -> None:
        pool_plus8 = self.svc.prepare_request(_sample_request("2026-11-15T14:30:00+08:00"))
        pool_z = self.svc.prepare_request(_sample_request("2026-11-15T06:30:00Z"))
        self.assertEqual(pool_plus8.context.observation_utc_iso, "2026-11-15T06:30:00Z")
        self.assertEqual(pool_plus8.context.observation_utc, pool_z.context.observation_utc)

    def test_alias_canonicalization_for_guilds_and_optics(self) -> None:
        pool = self.svc.prepare_request(_sample_request())
        self.assertEqual(pool.context.target_guilds, ("waders", "raptors"))
        self.assertEqual(pool.context.optics_gear, "spotting_scope")

    def test_mudflat_radius_filtering_and_empty_pool_status(self) -> None:
        pool = self.svc.prepare_request(_sample_request(max_km=5.0))
        self.assertEqual(len(pool.eligible_trails), 1)
        self.assertEqual(pool.eligible_trails[0].trail_id, "trail-near")
        self.assertEqual(pool.filtered_out[0]["reason_code"], "EXCEEDS_MUDFLAT_RADIUS")

        empty_pool = self.svc.prepare_request(_sample_request(max_km=1.0))
        self.assertEqual(empty_pool.status, "EMPTY_CANDIDATE_POOL")
        self.assertEqual(len(empty_pool.eligible_trails), 0)

    def test_duplicate_trail_ids_filtered_deterministically(self) -> None:
        req = _sample_request(max_km=10.0)
        req["trails"].append(dict(req["trails"][0]))
        pool = self.svc.prepare_request(req)
        self.assertEqual(len(pool.eligible_trails), 2)
        self.assertEqual(pool.filtered_out[0]["reason_code"], "DUPLICATE_TRAIL_ID")

    def test_naive_timestamp_and_unknown_habitat_rejected(self) -> None:
        with self.assertRaises(BirderContextError) as ctx_err:
            self.svc.prepare_request(_sample_request("2026-11-15T06:30:00"))
        self.assertEqual(ctx_err.exception.code, "NAIVE_TIMESTAMP")

        bad_hab = _sample_request()
        bad_hab["trails"][0]["habitat_type"] = "concrete_plaza"
        with self.assertRaises(BirderContextError) as hab_err:
            self.svc.prepare_request(bad_hab)
        self.assertEqual(hab_err.exception.code, "UNKNOWN_HABITAT_TYPE")

    def test_domain_alignment_distinguishes_birding_vs_non_birding_queries(self) -> None:
        birding = self.svc.prepare_request(_sample_request())
        non_bird = _sample_request()
        non_bird["birder_profile"]["query_text"] = "downtown shopping mall espresso arcade"
        distractor = self.svc.prepare_request(non_bird)
        self.assertGreater(birding.context.domain_alignment_score, 0.5)
        self.assertEqual(distractor.context.domain_alignment_score, 0.0)
        batch = self.svc.prepare_batch([_sample_request(), non_bird])
        self.assertEqual(len(batch), 2)


if __name__ == "__main__":
    unittest.main()
