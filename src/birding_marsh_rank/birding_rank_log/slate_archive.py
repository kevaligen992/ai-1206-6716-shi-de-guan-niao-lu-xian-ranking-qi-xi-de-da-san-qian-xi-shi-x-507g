"""Slate archive persistence, config-hash summary caching, and atomic JSON export."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from birding_marsh_rank.birder_ctx_prep.contracts import BirderTrailContext
from birding_marsh_rank.core.marsh_wal_store import MarshWalStore
from birding_marsh_rank.flyway_win_rerank.contracts import FlywayRerankOutcome
from birding_marsh_rank.marsh_pol_store.contracts import MarshPolicySpec

from .contracts import ArchiveQueryResult, BirdingSlateArchiveRecord


class BirdingSlateArchive:
    """Records ranked birding slates in WAL store and exports atomic JSON audit artifacts."""

    STAGE_NAME = "birding_rank_log"

    def __init__(
        self,
        store: MarshWalStore,
        export_dir: str | Path | None = None,
    ) -> None:
        self.store = store
        self.export_dir = Path(export_dir) if export_dir else None

    @staticmethod
    def build_slate_id(request_id: str, config_hash: str, observation_utc: str) -> str:
        digest = hashlib.sha256(
            f"{request_id}:{config_hash}:{observation_utc}".encode("utf-8")
        ).hexdigest()[:16]
        return f"slate-{digest}"

    def record_slate(
        self,
        context: BirderTrailContext,
        rerank_outcome: FlywayRerankOutcome,
        policy: MarshPolicySpec,
        ood_rejected: bool,
        reason_code: str,
        extra_metadata: dict[str, Any] | None = None,
        export_path_override: str | Path | None = None,
    ) -> BirdingSlateArchiveRecord:
        """Persist slate row to SQLite WAL and optionally export atomic JSON file."""
        slate_id = self.build_slate_id(
            context.request_id,
            policy.config_hash,
            context.observation_utc_iso,
        )
        trail_ids = tuple(t.trail_id for t in rerank_outcome.reranked_trails)
        payload: dict[str, Any] = {
            "slate_id": slate_id,
            "request_id": context.request_id,
            "birder_id": context.birder_id,
            "config_hash": policy.config_hash,
            "policy_version": policy.version,
            "status": rerank_outcome.status,
            "ood_rejected": ood_rejected,
            "reason_code": reason_code,
            "observation_utc": context.observation_utc_iso,
            "active_tidal_window_ids": list(rerank_outcome.active_tidal_window_ids),
            "active_migratory_alert_ids": list(rerank_outcome.active_migratory_alert_ids),
            "reranked_trails": [t.to_dict() for t in rerank_outcome.reranked_trails],
        }
        if extra_metadata:
            payload["metadata"] = dict(extra_metadata)

        db_row = self.store.append_rank_slate(
            slate_id=slate_id,
            request_id=context.request_id,
            birder_id=context.birder_id,
            config_hash=policy.config_hash,
            policy_version=policy.version,
            status=rerank_outcome.status,
            ood_rejected=ood_rejected,
            slate_payload=payload,
        )

        # Invalidate cached archive query summary under current config_hash upon write
        self.store.cache_registry.put(self.STAGE_NAME, "latest_query_dirty", True, config_hash=policy.config_hash)

        target_export: Path | None = None
        if export_path_override is not None:
            target_export = Path(export_path_override)
        elif self.export_dir is not None:
            target_export = self.export_dir / f"{slate_id}.json"

        export_status = "SKIPPED"
        export_path_str = ""
        if target_export is not None:
            export_res = self.store.atomic_export_json(
                target_export,
                payload,
                config_hash=policy.config_hash,
            )
            export_status = export_res.storage_mode
            export_path_str = export_res.output_path

        return BirdingSlateArchiveRecord(
            slate_id=slate_id,
            request_id=context.request_id,
            birder_id=context.birder_id,
            config_hash=policy.config_hash,
            policy_version=policy.version,
            status=rerank_outcome.status,
            ood_rejected=ood_rejected,
            reason_code=reason_code,
            final_trail_ids=trail_ids,
            active_tidal_windows=rerank_outcome.active_tidal_window_ids,
            export_status=export_status,
            export_path=export_path_str,
            storage_mode=db_row["storage_mode"],
            created_at_utc=db_row["created_at_utc"],
        )

    def query_slates(
        self,
        limit: int = 20,
        config_hash_filter: str | None = None,
    ) -> ArchiveQueryResult:
        """Query archived slates, utilizing config_hash-bound summary cache when unchanged."""
        active_hash = self.store.cache_registry.active_config_hash
        cache_key = f"query:{limit}:{config_hash_filter or '*'}"
        dirty = self.store.cache_registry.get(self.STAGE_NAME, "latest_query_dirty", config_hash=active_hash)
        if not dirty:
            cached = self.store.cache_registry.get(self.STAGE_NAME, cache_key, config_hash=active_hash)
            if isinstance(cached, ArchiveQueryResult):
                return ArchiveQueryResult(
                    active_config_hash=cached.active_config_hash,
                    cache_hit=True,
                    total_returned=cached.total_returned,
                    ood_rejected_count=cached.ood_rejected_count,
                    storage_mode=cached.storage_mode,
                    records=cached.records,
                )

        rows = self.store.query_rank_slates(limit=limit, config_hash=config_hash_filter)
        ood_count = sum(1 for row in rows if row.get("ood_rejected"))
        result = ArchiveQueryResult(
            active_config_hash=active_hash,
            cache_hit=False,
            total_returned=len(rows),
            ood_rejected_count=ood_count,
            storage_mode=self.store.storage_mode,
            records=tuple(rows),
        )
        self.store.cache_registry.put(self.STAGE_NAME, "latest_query_dirty", False, config_hash=active_hash)
        self.store.cache_registry.put(self.STAGE_NAME, cache_key, result, config_hash=active_hash)
        return result
