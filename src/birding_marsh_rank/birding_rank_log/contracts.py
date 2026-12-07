"""Contracts for config-hash-bound birding rank slates and atomic audit exports."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class BirdingSlateArchiveRecord:
    """Immutable audit archive record for a completed birding ranking invocation."""

    slate_id: str
    request_id: str
    birder_id: str
    config_hash: str
    policy_version: int
    status: str
    ood_rejected: bool
    reason_code: str
    final_trail_ids: tuple[str, ...]
    active_tidal_windows: tuple[str, ...]
    export_status: str
    export_path: str
    storage_mode: str
    created_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "slate_id": self.slate_id,
            "request_id": self.request_id,
            "birder_id": self.birder_id,
            "config_hash": self.config_hash,
            "policy_version": self.policy_version,
            "status": self.status,
            "ood_rejected": self.ood_rejected,
            "reason_code": self.reason_code,
            "final_trail_ids": list(self.final_trail_ids),
            "active_tidal_windows": list(self.active_tidal_windows),
            "export_status": self.export_status,
            "export_path": self.export_path,
            "storage_mode": self.storage_mode,
            "created_at_utc": self.created_at_utc,
        }


@dataclass(frozen=True)
class ArchiveQueryResult:
    """Paginated/filtered audit query summary bound to active policy config_hash."""

    active_config_hash: str
    cache_hit: bool
    total_returned: int
    ood_rejected_count: int
    storage_mode: str
    records: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_config_hash": self.active_config_hash,
            "cache_hit": self.cache_hit,
            "total_returned": self.total_returned,
            "ood_rejected_count": self.ood_rejected_count,
            "storage_mode": self.storage_mode,
            "records": list(self.records),
        }
