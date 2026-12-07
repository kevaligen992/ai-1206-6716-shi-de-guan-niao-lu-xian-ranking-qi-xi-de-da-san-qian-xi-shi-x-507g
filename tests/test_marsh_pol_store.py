"""Independent unit tests for marsh_pol_store module."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from birding_marsh_rank.core import (
    MarshWalStore,
    PolicyCacheRegistry,
    StageGraphCycleError,
    StalePolicyVersionError,
)
from birding_marsh_rank.marsh_pol_store import MarshPolicyService, PolicyValidationError


class TestMarshPolStore(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "marsh_policy.sqlite3"
        self.registry = PolicyCacheRegistry()
        self.store = MarshWalStore(self.db_path, cache_registry=self.registry)
        self.svc = MarshPolicyService(self.store)

    def tearDown(self) -> None:
        self.store.close()
        self.tmp_dir.cleanup()

    def test_initial_seed_and_config_hash_registration(self) -> None:
        active = self.svc.get_active_policy()
        self.assertEqual(active.version, 1)
        self.assertEqual(active.config_hash, self.registry.active_config_hash)
        self.assertEqual(self.store.storage_mode, "SQLITE_WAL")

    def test_optimistic_lock_and_config_hash_invalidation(self) -> None:
        v1 = self.svc.get_active_policy()
        self.registry.put("trail_fine_ranker", "req-1", {"cached": 1}, config_hash=v1.config_hash)
        self.registry.put("flyway_win_rerank", "req-1", {"cached": 2}, config_hash=v1.config_hash)
        self.registry.put("birding_rank_log", "query:20:*", {"cached": 3}, config_hash=v1.config_hash)

        outcome = self.svc.publish_policy({
            "expected_version": 1,
            "actor": "ecologist-lead",
            "reason": "boost wader prior for spring tide",
            "policy": {"policy_id": "marsh-v2", "temperature": 1.1},
        })
        self.assertEqual(outcome.active_policy.version, 2)
        self.assertNotEqual(outcome.active_policy.config_hash, v1.config_hash)
        self.assertEqual(outcome.invalidation["evicted_entries"], 3)
        self.assertEqual(
            set(outcome.invalidation["invalidated_stages"]),
            {"trail_fine_ranker", "flyway_win_rerank", "birding_rank_log"},
        )
        self.assertIsNone(self.registry.get("trail_fine_ranker", "req-1", config_hash=v1.config_hash))

        # Stale submit targeting expected_version=1 must fail
        with self.assertRaises(StalePolicyVersionError) as stale_err:
            self.svc.publish_policy({
                "expected_version": 1,
                "actor": "stale-client",
                "reason": "late overwrite",
                "policy": {"policy_id": "marsh-stale", "temperature": 2.0},
            })
        self.assertEqual(stale_err.exception.code, "STALE_POLICY_VERSION")
        self.assertEqual(self.svc.get_active_policy().version, 2)

    def test_rollback_restores_historical_hash_and_rejects_stale_rollback(self) -> None:
        v1 = self.svc.get_active_policy()
        self.svc.publish_policy({
            "expected_version": 1,
            "actor": "lead",
            "reason": "v2 test",
            "policy": {"policy_id": "marsh-v2", "temperature": 0.9},
        })
        rb = self.svc.rollback_policy({
            "expected_version": 2,
            "target_version": 1,
            "actor": "lead",
            "reason": "revert to v1",
        })
        self.assertEqual(rb.active_policy.version, 1)
        self.assertEqual(rb.active_policy.config_hash, v1.config_hash)

        with self.assertRaises(StalePolicyVersionError):
            self.svc.rollback_policy({
                "expected_version": 2,
                "target_version": 1,
                "actor": "stale",
                "reason": "stale rollback",
            })

    def test_habitat_quota_sum_must_equal_one(self) -> None:
        with self.assertRaises(PolicyValidationError) as err:
            self.svc.publish_policy({
                "expected_version": 1,
                "actor": "operator",
                "reason": "broken quota sum",
                "policy": {
                    "habitat_quota_shares": {
                        "mudflat": "0.50",
                        "reedbed": "0.10",
                        "open_lagoon": "0.10",
                        "saltmarsh": "0.05",
                        "mangrove": "0.05",
                    }
                },
            })
        self.assertEqual(err.exception.code, "HABITAT_QUOTA_SUM_ERROR")

    def test_non_recursive_stage_dag_cycle_detection(self) -> None:
        cyclic = {
            "trail_fine_ranker": ["flyway_win_rerank"],
            "flyway_win_rerank": ["birding_rank_log"],
            "birding_rank_log": ["trail_fine_ranker"],
        }
        with self.assertRaises(StageGraphCycleError) as err:
            self.svc.check_stage_dag(cyclic)
        self.assertEqual(err.exception.code, "STAGE_DAG_CYCLE")
        self.assertGreaterEqual(len(err.exception.cycle_path), 2)

    def test_readonly_path_fallback_uses_regular_file_blocker(self) -> None:
        blocker_file = Path(self.tmp_dir.name) / "regular_file_blocker"
        blocker_file.write_text("not a directory", encoding="utf-8")
        degraded_store = MarshWalStore(blocker_file / "nested.sqlite3")
        try:
            self.assertEqual(degraded_store.storage_mode, "MEMORY_FALLBACK")
            degraded_svc = MarshPolicyService(degraded_store)
            self.assertEqual(degraded_svc.get_active_policy().version, 1)
        finally:
            degraded_store.close()


if __name__ == "__main__":
    unittest.main()
