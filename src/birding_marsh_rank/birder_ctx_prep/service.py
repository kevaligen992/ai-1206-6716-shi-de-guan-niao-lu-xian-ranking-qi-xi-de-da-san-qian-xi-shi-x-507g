"""Public service facade for birdwatcher context and wetland trail pool preparation."""

from __future__ import annotations

from typing import Any

from .contracts import BirderContextError, PreparedTrailPool
from .ctx_normalizer import normalize_birder_context, normalize_candidate_trails


class BirderContextService:
    """Validates birding requests, normalizes UTC timestamps, and filters trail pools."""

    def prepare_request(self, request_payload: dict[str, Any]) -> PreparedTrailPool:
        """Prepare a single wetland birding request and its eligible trail pool."""
        context = normalize_birder_context(request_payload)
        raw_trails = request_payload.get("trails")
        if raw_trails is None:
            raise BirderContextError("MISSING_TRAILS", "Request payload must include trails list")
        return normalize_candidate_trails(raw_trails, context)

    def prepare_batch(self, requests: list[dict[str, Any]]) -> list[PreparedTrailPool]:
        """Prepare a batch of wetland birding requests independently."""
        if not isinstance(requests, list) or not requests:
            raise BirderContextError("INVALID_BATCH_REQUESTS", "requests must be a non-empty list")
        return [self.prepare_request(req) for req in requests]

    def summarize_pool_coverage(self, pool: PreparedTrailPool) -> dict[str, Any]:
        """Summarize habitat and guild coverage across eligible wetland trails."""
        habitat_counts: dict[str, int] = {}
        guild_counts: dict[str, int] = {}
        total_hides = 0
        max_distance = 0.0
        for trail in pool.eligible_trails:
            habitat_counts[trail.habitat_type] = habitat_counts.get(trail.habitat_type, 0) + 1
            guild_counts[trail.primary_guild] = guild_counts.get(trail.primary_guild, 0) + 1
            total_hides += trail.hide_count
            if trail.distance_km > max_distance:
                max_distance = trail.distance_km
        reason_counts: dict[str, int] = {}
        for item in pool.filtered_out:
            code = item.get("reason_code", "UNKNOWN")
            reason_counts[code] = reason_counts.get(code, 0) + 1
        return {
            "request_id": pool.context.request_id,
            "status": pool.status,
            "eligible_count": len(pool.eligible_trails),
            "filtered_count": len(pool.filtered_out),
            "habitat_counts": habitat_counts,
            "guild_counts": guild_counts,
            "total_hide_count": total_hides,
            "max_eligible_distance_km": round(max_distance, 3),
            "filtered_reason_counts": reason_counts,
        }
