"""Build a confirmable visit route list from the existing fine-ranking entry output.

The builder consumes the pipeline's ``rank_single`` result (whose final
``flyway_rerank.reranked_trails`` are already ordered by final score) together with
the original request payload so that optional ``shoal_id`` / ``section_id`` fields on
raw trails are not lost by the context normalizer's fixed contract.
"""

from __future__ import annotations

import hashlib
from typing import Any

from birding_marsh_rank.core.marsh_wal_store import utc_now_iso

from .contracts import (
    LIST_STATUS_ADJUSTED,
    LIST_STATUS_READY,
    REASON_SECTION_CLOSED,
    VisitRouteItem,
    VisitRouteList,
    build_active_closure_index,
    new_list_id,
)


def item_id_for(list_id: str, trail_id: str) -> str:
    digest = hashlib.sha256(f"{list_id}:{trail_id}".encode("utf-8")).hexdigest()[:12]
    return f"vli-{digest}"


def index_raw_trails(request_payload: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Index raw request trails by trail_id for resource-field enrichment."""
    if not isinstance(request_payload, dict):
        return {}
    raw_trails = request_payload.get("trails")
    if not isinstance(raw_trails, list):
        return {}
    indexed: dict[str, dict[str, Any]] = {}
    for entry in raw_trails:
        if isinstance(entry, dict) and entry.get("trail_id"):
            indexed[str(entry["trail_id"])] = entry
    return indexed


def extract_ranked_trails(rank_output: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract ordered final trails from a pipeline result or a rerank outcome dict."""
    if not isinstance(rank_output, dict):
        return []
    rerank = rank_output.get("flyway_rerank")
    if isinstance(rerank, dict) and isinstance(rerank.get("reranked_trails"), list):
        return [t for t in rerank["reranked_trails"] if isinstance(t, dict)]
    if isinstance(rank_output.get("reranked_trails"), list):
        return [t for t in rank_output["reranked_trails"] if isinstance(t, dict)]
    return []


def build_visit_list(
    rank_output: dict[str, Any],
    request_payload: dict[str, Any] | None = None,
    *,
    quota_payload: dict[str, Any] | None = None,
    closures: list[dict[str, Any]] | None = None,
    as_of_utc: str | None = None,
    storage_mode: str = "SQLITE_WAL",
) -> VisitRouteList:
    """Project a ranked slate into a closure-safe, shoal-aware confirmable route list."""
    as_of = as_of_utc or utc_now_iso()
    closure_index = build_active_closure_index(closures or [], as_of)
    raw_index = index_raw_trails(request_payload)

    ranked_trails = extract_ranked_trails(rank_output)
    request_id = str(rank_output.get("request_id") or request_payload.get("request_id") or "")
    birder_id = ""
    if isinstance(request_payload, dict):
        profile = request_payload.get("birder_profile")
        if isinstance(profile, dict):
            birder_id = str(profile.get("birder_id") or "")
    if not birder_id:
        birder_id = str(rank_output.get("birder_id") or "")

    archive = rank_output.get("archive") if isinstance(rank_output.get("archive"), dict) else {}
    source_slate_id = str(archive.get("slate_id") or rank_output.get("slate_id") or "")
    config_hash = str(rank_output.get("config_hash") or "")
    policy_version = int(rank_output.get("policy_version") or 0)
    observation_utc = ""
    rerank = rank_output.get("flyway_rerank")
    if isinstance(rerank, dict):
        observation_utc = str(rerank.get("observation_utc") or "")
    observation_utc = observation_utc or str(
        (request_payload or {}).get("birder_profile", {}).get("observation_utc") if isinstance(
            (request_payload or {}).get("birder_profile"), dict
        ) else ""
    )

    trail_ids = tuple(str(t.get("trail_id")) for t in ranked_trails)
    list_id = new_list_id(request_id or "unknown-request", config_hash, observation_utc or as_of, trail_ids)
    generated_at = utc_now_iso()

    items: list[VisitRouteItem] = []
    excluded: list[dict[str, Any]] = []
    projection: dict[str, dict[str, Any]] = {}
    active_closure_ids: list[str] = []

    for order, trail in enumerate(ranked_trails, start=1):
        trail_id = str(trail.get("trail_id") or f"trail-{order}")
        raw_trail = raw_index.get(trail_id)
        shoal_id, section_id = resolve_resources(trail, raw_trail, quota_payload)
        closure = closure_index.get(section_id)
        if closure is not None:
            closure_id = str(closure.get("closure_id") or "")
            if closure_id and closure_id not in active_closure_ids:
                active_closure_ids.append(closure_id)
            excluded.append(
                {
                    "trail_id": trail_id,
                    "trail_name": str(trail.get("trail_name") or trail_id),
                    "shoal_id": shoal_id,
                    "section_id": section_id,
                    "reason_code": REASON_SECTION_CLOSED,
                    "closure_id": closure_id,
                    "closure_reason": str(closure.get("reason") or ""),
                }
            )
            continue

        item = VisitRouteItem(
            item_id=item_id_for(list_id, trail_id),
            order=order,
            trail_id=trail_id,
            trail_name=str(trail.get("trail_name") or trail_id),
            shoal_id=shoal_id,
            section_id=section_id,
            habitat_type=str(trail.get("habitat_type") or ""),
            primary_guild=str(trail.get("primary_guild") or ""),
            final_rank=int(trail["final_rank"]) if trail.get("final_rank") is not None else order,
            final_score=float(trail["final_score"]) if trail.get("final_score") is not None else None,
            occupancy=1,
            source="rank_slate",
        )
        items.append(item)
        proj = projection.setdefault(
            shoal_id,
            {"shoal_id": shoal_id, "item_count": 0, "occupancy": 0, "trail_ids": [], "section_ids": []},
        )
        proj["item_count"] += 1
        proj["occupancy"] += item.occupancy
        proj["trail_ids"].append(trail_id)
        if section_id not in proj["section_ids"]:
            proj["section_ids"].append(section_id)

    status = LIST_STATUS_ADJUSTED if excluded else LIST_STATUS_READY
    return VisitRouteList(
        list_id=list_id,
        request_id=request_id,
        birder_id=birder_id,
        source_slate_id=source_slate_id,
        config_hash=config_hash,
        policy_version=policy_version,
        observation_utc=observation_utc,
        generated_at_utc=generated_at,
        status=status,
        items=tuple(items),
        excluded_items=tuple(excluded),
        shoal_projection=projection,
        active_closure_ids=tuple(active_closure_ids),
        storage_mode=storage_mode,
    )


def resolve_resources(
    trail: dict[str, Any],
    raw_trail: dict[str, Any] | None,
    quota_payload: dict[str, Any] | None,
) -> tuple[str, str]:
    """Local wrapper keeping builder imports explicit."""
    from .contracts import resolve_resource_ids

    return resolve_resource_ids(trail, raw_trail, quota_payload)


def lines_from_list_dict(list_payload: dict[str, Any], party_size: int = 1) -> list[dict[str, Any]]:
    """Convert stored list items into adjudication lines with occupancy scaled by party size."""
    lines: list[dict[str, Any]] = []
    for item in list_payload.get("items", []):
        base_occupancy = int(item.get("occupancy") or 1)
        lines.append(
            {
                "order": int(item.get("order") or len(lines) + 1),
                "item_id": item.get("item_id", ""),
                "trail_id": str(item.get("trail_id") or ""),
                "trail_name": str(item.get("trail_name") or ""),
                "shoal_id": str(item.get("shoal_id") or ""),
                "section_id": str(item.get("section_id") or ""),
                "habitat_type": str(item.get("habitat_type") or ""),
                "primary_guild": str(item.get("primary_guild") or ""),
                "final_rank": item.get("final_rank"),
                "final_score": item.get("final_score"),
                "source": str(item.get("source") or "list"),
                "occupancy": max(1, base_occupancy * party_size),
            }
        )
    return lines
