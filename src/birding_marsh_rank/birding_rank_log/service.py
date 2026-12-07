"""Public service facade for birding trail slate archiving and audit query."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from birding_marsh_rank.birder_ctx_prep.contracts import BirderTrailContext
from birding_marsh_rank.core.marsh_wal_store import MarshWalStore
from birding_marsh_rank.flyway_win_rerank.contracts import FlywayRerankOutcome
from birding_marsh_rank.marsh_pol_store.contracts import MarshPolicySpec

from .contracts import ArchiveQueryResult, BirdingSlateArchiveRecord
from .slate_archive import BirdingSlateArchive


class BirdingRankLogService:
    """Manages audit logging and atomic slate JSON export bound to policy config_hash."""

    def __init__(
        self,
        store: MarshWalStore,
        export_dir: str | Path | None = None,
    ) -> None:
        self._archive = BirdingSlateArchive(store=store, export_dir=export_dir)

    def archive_slate(
        self,
        context: BirderTrailContext,
        rerank_outcome: FlywayRerankOutcome,
        policy: MarshPolicySpec,
        ood_rejected: bool,
        reason_code: str,
        extra_metadata: dict[str, Any] | None = None,
        export_path_override: str | Path | None = None,
    ) -> BirdingSlateArchiveRecord:
        """Archive a completed birding ranking slate and optionally export JSON."""
        return self._archive.record_slate(
            context=context,
            rerank_outcome=rerank_outcome,
            policy=policy,
            ood_rejected=ood_rejected,
            reason_code=reason_code,
            extra_metadata=extra_metadata,
            export_path_override=export_path_override,
        )

    def list_slates(
        self,
        limit: int = 20,
        config_hash_filter: str | None = None,
    ) -> ArchiveQueryResult:
        """Retrieve archived slates and summary counts."""
        return self._archive.query_slates(limit=limit, config_hash_filter=config_hash_filter)

    def verify_hash_lineage(self, expected_config_hash: str, limit: int = 50) -> dict[str, Any]:
        """Check how many recent archived slates align with expected_config_hash."""
        res = self.list_slates(limit=limit)
        matching = sum(1 for row in res.records if row.get("config_hash") == expected_config_hash)
        stale = res.total_returned - matching
        return {
            "expected_config_hash": expected_config_hash,
            "active_config_hash": res.active_config_hash,
            "inspected": res.total_returned,
            "matching_count": matching,
            "historical_count": stale,
            "storage_mode": res.storage_mode,
        }
