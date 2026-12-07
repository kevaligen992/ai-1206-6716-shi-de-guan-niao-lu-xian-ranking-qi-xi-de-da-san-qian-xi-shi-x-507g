"""Optimistic-locked marsh policy ledger and downstream stage cache coordinator."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from birding_marsh_rank.core.marsh_wal_store import MarshWalStore

from .contracts import (
    DEFAULT_MARSH_POLICY,
    MarshPolicySpec,
    PolicyPublishOutcome,
    PolicyValidationError,
    parse_marsh_policy,
    validate_policy_payload,
)

PIPELINE_STAGE_DAG: dict[str, list[str]] = {
    "birder_ctx_prep": [],
    "flock_welford": ["birder_ctx_prep"],
    "marsh_pol_store": [],
    "trail_fine_ranker": ["birder_ctx_prep", "flock_welford", "marsh_pol_store"],
    "habitat_div_mix": ["trail_fine_ranker", "marsh_pol_store"],
    "flyway_win_rerank": ["habitat_div_mix", "marsh_pol_store"],
    "birding_rank_log": ["flyway_win_rerank", "marsh_pol_store"],
}


class MarshPolicyLedger:
    """Manages versioned marsh policies in SQLite WAL and validates stage DAG."""

    def __init__(
        self,
        store: MarshWalStore,
        seed_config_path: str | Path | None = None,
    ) -> None:
        self.store = store
        self.store.cache_registry.register_stage_dag(PIPELINE_STAGE_DAG)
        seed_payload = self._load_seed_payload(seed_config_path)
        validated = validate_policy_payload(seed_payload)
        self.store.ensure_initial_policy(
            policy_id=str(validated["policy_id"]),
            payload=validated,
        )

    @staticmethod
    def _load_seed_payload(seed_config_path: str | Path | None) -> dict[str, Any]:
        if seed_config_path is None:
            return dict(DEFAULT_MARSH_POLICY)
        path = Path(seed_config_path)
        if not path.is_file():
            return dict(DEFAULT_MARSH_POLICY)
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise PolicyValidationError("INVALID_SEED_CONFIG", "Seed policy JSON must be an object")
        return data

    def current_policy(self) -> MarshPolicySpec:
        raw = self.store.get_active_policy()
        return parse_marsh_policy(raw["version"], raw["config_hash"], raw["payload"])

    def publish(
        self,
        expected_version: int,
        policy_patch: dict[str, Any],
        actor: str,
        reason: str,
    ) -> PolicyPublishOutcome:
        if not actor.strip():
            raise PolicyValidationError("MISSING_ACTOR", "actor must be non-empty")
        if not reason.strip():
            raise PolicyValidationError("MISSING_REASON", "reason must be non-empty")
        validated = validate_policy_payload(policy_patch)
        active_raw, invalidation = self.store.commit_policy_version(
            expected_version=int(expected_version),
            policy_id=str(validated["policy_id"]),
            payload=validated,
            actor=actor.strip(),
            reason=reason.strip(),
        )
        spec = parse_marsh_policy(
            active_raw["version"],
            active_raw["config_hash"],
            active_raw["payload"],
        )
        return PolicyPublishOutcome(
            active_policy=spec,
            invalidation=invalidation,
            storage_mode=self.store.storage_mode,
        )

    def rollback(
        self,
        expected_version: int,
        target_version: int,
        actor: str,
        reason: str,
    ) -> PolicyPublishOutcome:
        if not actor.strip():
            raise PolicyValidationError("MISSING_ACTOR", "actor must be non-empty")
        active_raw, invalidation = self.store.rollback_to_version(
            expected_version=int(expected_version),
            target_version=int(target_version),
            actor=actor.strip(),
            reason=reason.strip() or f"rollback to v{target_version}",
        )
        spec = parse_marsh_policy(
            active_raw["version"],
            active_raw["config_hash"],
            active_raw["payload"],
        )
        return PolicyPublishOutcome(
            active_policy=spec,
            invalidation=invalidation,
            storage_mode=self.store.storage_mode,
        )

    def verify_custom_dag(self, edges: dict[str, list[str]]) -> list[str]:
        """Run non-recursive cycle detection on stage dependency definitions."""
        return self.store.cache_registry.register_stage_dag(edges)

    def history(self) -> list[dict[str, Any]]:
        return self.store.list_policy_versions()
