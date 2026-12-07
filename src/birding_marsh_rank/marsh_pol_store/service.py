"""Public service facade for marsh ranking policy management."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from birding_marsh_rank.core.marsh_wal_store import MarshWalStore

from .contracts import MarshPolicySpec, PolicyPublishOutcome, PolicyValidationError
from .policy_ledger import MarshPolicyLedger


class MarshPolicyService:
    """Handles policy retrieval, optimistic-locked updates, rollback, and DAG checks."""

    def __init__(
        self,
        store: MarshWalStore,
        seed_config_path: str | Path | None = None,
    ) -> None:
        self._ledger = MarshPolicyLedger(store=store, seed_config_path=seed_config_path)

    def get_active_policy(self) -> MarshPolicySpec:
        """Return currently active MarshPolicySpec."""
        return self._ledger.current_policy()

    def publish_policy(self, request_body: dict[str, Any]) -> PolicyPublishOutcome:
        """Validate payload and commit new policy version if expected_version matches."""
        if not isinstance(request_body, dict):
            raise PolicyValidationError("INVALID_REQUEST", "Publish body must be a JSON object")
        if "expected_version" not in request_body:
            raise PolicyValidationError("MISSING_EXPECTED_VERSION", "expected_version is required")
        try:
            expected_version = int(request_body["expected_version"])
        except (TypeError, ValueError) as exc:
            raise PolicyValidationError("INVALID_EXPECTED_VERSION", "expected_version must be integer") from exc
        policy_patch = request_body.get("policy")
        if not isinstance(policy_patch, dict):
            raise PolicyValidationError("MISSING_POLICY_BODY", "policy object is required")
        actor = str(request_body.get("actor") or "marsh-operator")
        reason = str(request_body.get("reason") or "policy update")
        return self._ledger.publish(
            expected_version=expected_version,
            policy_patch=policy_patch,
            actor=actor,
            reason=reason,
        )

    def rollback_policy(self, request_body: dict[str, Any]) -> PolicyPublishOutcome:
        """Rollback active policy pointer to target_version with optimistic version lock."""
        if not isinstance(request_body, dict):
            raise PolicyValidationError("INVALID_REQUEST", "Rollback body must be a JSON object")
        if "expected_version" not in request_body or "target_version" not in request_body:
            raise PolicyValidationError(
                "MISSING_VERSION_FIELDS",
                "expected_version and target_version are required",
            )
        try:
            expected_version = int(request_body["expected_version"])
            target_version = int(request_body["target_version"])
        except (TypeError, ValueError) as exc:
            raise PolicyValidationError("INVALID_VERSION_TYPE", "Versions must be integers") from exc
        actor = str(request_body.get("actor") or "marsh-operator")
        reason = str(request_body.get("reason") or "operator rollback")
        return self._ledger.rollback(
            expected_version=expected_version,
            target_version=target_version,
            actor=actor,
            reason=reason,
        )

    def list_versions(self) -> list[dict[str, Any]]:
        """Return policy version history ordered newest first."""
        return self._ledger.history()

    def check_stage_dag(self, edges: dict[str, list[str]]) -> list[str]:
        """Validate custom stage dependency graph for cycles."""
        return self._ledger.verify_custom_dag(edges)
