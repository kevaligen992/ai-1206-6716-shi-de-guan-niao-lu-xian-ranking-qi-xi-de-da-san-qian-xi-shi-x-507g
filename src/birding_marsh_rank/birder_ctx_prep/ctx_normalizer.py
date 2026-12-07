"""Normalization and validation helpers for wetland birding contexts and trails."""

from __future__ import annotations

import math
import re
from datetime import datetime, timezone
from typing import Any

from .contracts import (
    ALLOWED_GUILDS,
    ALLOWED_HABITATS,
    ALLOWED_OPTICS,
    BirderContextError,
    BirderTrailContext,
    CandidateTrail,
    PreparedTrailPool,
)

BIRDING_DOMAIN_LEXICON: frozenset[str] = frozenset({
    "wetland", "marsh", "estuary", "mudflat", "reedbed", "saltmarsh", "mangrove",
    "lagoon", "waders", "wader", "raptors", "raptor", "waterfowl", "passerines",
    "sandpiper", "spoonbill", "harrier", "egret", "heron", "duck", "goose", "plover",
    "curlew", "bird", "birding", "flock", "hide", "boardwalk", "tide", "tidal",
    "flyway", "migratory", "migration", "roost", "trail", "dyke", "watchtower",
    "observation", "scope", "binoculars", "湿地", "观鸟", "滩涂", "涉禽", "猛禽",
    "水鸟", "潮汐", "芦苇", "红树林", "候鸟", "迁徙",
})

NON_BIRDING_DISTRACTORS: frozenset[str] = frozenset({
    "mall", "shopping", "arcade", "bowling", "espresso", "cinema", "karaoke",
    "casino", "supermarket", "subway", "gym", "nightclub", "office",
})

GUILD_ALIASES: dict[str, str] = {
    "wader": "waders",
    "waders": "waders",
    "shorebird": "waders",
    "shorebirds": "waders",
    "raptor": "raptors",
    "raptors": "raptors",
    "waterfowl": "waterfowl",
    "duck": "waterfowl",
    "passerine": "passerines",
    "passerines": "passerines",
    "songbird": "passerines",
}

OPTICS_ALIASES: dict[str, str] = {
    "scope": "spotting_scope",
    "spotting_scope": "spotting_scope",
    "binocular": "binoculars",
    "binoculars": "binoculars",
    "telephoto": "telephoto_lens",
    "telephoto_lens": "telephoto_lens",
}

TOKEN_SPLIT_RE = re.compile(r"[a-z0-9_]+|[\u4e00-\u9fa5]+", re.IGNORECASE)


def parse_utc_timestamp(raw_value: Any, field_name: str) -> tuple[datetime, str]:
    """Parse ISO-8601 timestamp with explicit offset and normalize strictly to UTC."""
    if not isinstance(raw_value, str) or not raw_value.strip():
        raise BirderContextError("INVALID_TIMESTAMP", f"Missing timestamp for {field_name}")
    cleaned = raw_value.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError as exc:
        raise BirderContextError("INVALID_TIMESTAMP", f"Malformed ISO timestamp for {field_name}: {raw_value}") from exc
    if dt.tzinfo is None:
        raise BirderContextError("NAIVE_TIMESTAMP", f"Timestamp for {field_name} must declare timezone offset")
    utc_dt = dt.astimezone(timezone.utc)
    return utc_dt, utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def tokenize_query(text: str) -> tuple[str, ...]:
    """Tokenize bilingual birding query into normalized lowercase terms."""
    tokens = [tok.lower() for tok in TOKEN_SPLIT_RE.findall(text or "")]
    seen: list[str] = []
    for tok in tokens:
        if tok not in seen:
            seen.append(tok)
    return tuple(seen)


def compute_domain_alignment(tokens: tuple[str, ...]) -> float:
    """Compute bounded [0.0, 1.0] alignment score against wetland birding domain terms."""
    if not tokens:
        return 0.0
    hits = sum(1 for tok in tokens if tok in BIRDING_DOMAIN_LEXICON)
    distractors = sum(1 for tok in tokens if tok in NON_BIRDING_DISTRACTORS)
    if hits == 0 and distractors > 0:
        return 0.0
    raw = (hits - 0.8 * distractors) / max(1, len(tokens))
    return max(0.0, min(1.0, raw))


def _coerce_finite_float(raw: Any, field_name: str, minimum: float | None = None) -> float:
    try:
        val = float(raw)
    except (TypeError, ValueError) as exc:
        raise BirderContextError("INVALID_NUMERIC_FIELD", f"Invalid numeric field {field_name}: {raw}") from exc
    if not math.isfinite(val):
        raise BirderContextError("NON_FINITE_NUMERIC", f"Non-finite value for {field_name}")
    if minimum is not None and val < minimum:
        raise BirderContextError("OUT_OF_RANGE_FIELD", f"{field_name} must be >= {minimum}")
    return val


def normalize_birder_context(request_payload: dict[str, Any]) -> BirderTrailContext:
    """Validate and normalize raw birding request payload into BirderTrailContext."""
    if not isinstance(request_payload, dict):
        raise BirderContextError("INVALID_REQUEST_PAYLOAD", "Request payload must be a JSON object")
    profile = request_payload.get("birder_profile")
    if not isinstance(profile, dict):
        raise BirderContextError("MISSING_BIRDER_PROFILE", "birder_profile object is required")

    request_id = str(request_payload.get("request_id") or "").strip()
    if not request_id:
        raise BirderContextError("MISSING_REQUEST_ID", "request_id must be non-empty")

    birder_id = str(profile.get("birder_id") or "").strip()
    if not birder_id:
        raise BirderContextError("MISSING_BIRDER_ID", "birder_profile.birder_id must be non-empty")

    query_text = str(profile.get("query_text") or "").strip()
    tokens = tokenize_query(query_text)
    alignment = compute_domain_alignment(tokens)

    raw_guilds = profile.get("target_guilds") or ["waders"]
    if not isinstance(raw_guilds, list) or not raw_guilds:
        raise BirderContextError("INVALID_TARGET_GUILDS", "target_guilds must be a non-empty list")
    normalized_guilds: list[str] = []
    for item in raw_guilds:
        mapped = GUILD_ALIASES.get(str(item).strip().lower())
        if mapped not in ALLOWED_GUILDS:
            raise BirderContextError("UNKNOWN_BIRD_GUILD", f"Unsupported bird guild: {item}")
        if mapped not in normalized_guilds:
            normalized_guilds.append(mapped)

    raw_optics = str(profile.get("optics_gear") or "binoculars").strip().lower()
    optics = OPTICS_ALIASES.get(raw_optics, raw_optics)
    if optics not in ALLOWED_OPTICS:
        raise BirderContextError("UNKNOWN_OPTICS_GEAR", f"Unsupported optics_gear: {raw_optics}")

    max_mudflat_km = _coerce_finite_float(profile.get("max_mudflat_km", 8.0), "max_mudflat_km", minimum=0.1)
    obs_dt, obs_iso = parse_utc_timestamp(profile.get("observation_utc"), "observation_utc")

    raw_slots = profile.get("target_slots", 6)
    try:
        target_slots = int(raw_slots)
    except (TypeError, ValueError) as exc:
        raise BirderContextError("INVALID_TARGET_SLOTS", f"Invalid target_slots: {raw_slots}") from exc
    if target_slots < 1 or target_slots > 30:
        raise BirderContextError("INVALID_TARGET_SLOTS", "target_slots must be in [1, 30]")

    return BirderTrailContext(
        request_id=request_id,
        birder_id=birder_id,
        query_text=query_text,
        query_tokens=tokens,
        target_guilds=tuple(normalized_guilds),
        optics_gear=optics,
        max_mudflat_km=max_mudflat_km,
        observation_utc=obs_dt,
        observation_utc_iso=obs_iso,
        target_slots=target_slots,
        domain_alignment_score=alignment,
    )


def normalize_candidate_trails(
    raw_trails: Any,
    context: BirderTrailContext,
) -> PreparedTrailPool:
    """Parse candidate trails and filter trails exceeding birder mudflat radius."""
    if not isinstance(raw_trails, list):
        raise BirderContextError("INVALID_TRAILS_LIST", "trails must be a list")

    eligible: list[CandidateTrail] = []
    filtered_out: list[dict[str, str]] = []
    seen_ids: set[str] = set()

    for idx, entry in enumerate(raw_trails):
        if not isinstance(entry, dict):
            raise BirderContextError("INVALID_TRAIL_ITEM", f"trails[{idx}] must be an object")
        trail_id = str(entry.get("trail_id") or "").strip()
        if not trail_id:
            raise BirderContextError("MISSING_TRAIL_ID", f"trails[{idx}].trail_id is required")
        if trail_id in seen_ids:
            filtered_out.append({"trail_id": trail_id, "reason_code": "DUPLICATE_TRAIL_ID"})
            continue
        seen_ids.add(trail_id)

        habitat = str(entry.get("habitat_type") or "").strip().lower()
        if habitat not in ALLOWED_HABITATS:
            raise BirderContextError("UNKNOWN_HABITAT_TYPE", f"Unsupported habitat_type: {habitat}")

        guild = GUILD_ALIASES.get(str(entry.get("primary_guild") or "").strip().lower(), "")
        if guild not in ALLOWED_GUILDS:
            raise BirderContextError("UNKNOWN_BIRD_GUILD", f"Unsupported primary_guild on {trail_id}")

        distance_km = _coerce_finite_float(entry.get("distance_km"), f"{trail_id}.distance_km", minimum=0.0)
        flock_density = _coerce_finite_float(entry.get("flock_density"), f"{trail_id}.flock_density", minimum=0.0)
        wind_stab = _coerce_finite_float(entry.get("wind_gust_stability"), f"{trail_id}.wind_gust_stability", minimum=0.0)
        access = _coerce_finite_float(entry.get("trail_accessibility"), f"{trail_id}.trail_accessibility", minimum=0.0)
        firmness = _coerce_finite_float(entry.get("mudflat_firmness"), f"{trail_id}.mudflat_firmness", minimum=0.0)
        base_rel = _coerce_finite_float(entry.get("base_relevance"), f"{trail_id}.base_relevance")
        sight_dt, sight_iso = parse_utc_timestamp(entry.get("last_sighting_utc"), f"{trail_id}.last_sighting_utc")
        hide_count = max(0, int(entry.get("hide_count", 1)))
        raw_tags = entry.get("tags") or []
        tags = tuple(str(t).strip().lower() for t in raw_tags if str(t).strip())

        if distance_km > context.max_mudflat_km:
            filtered_out.append({"trail_id": trail_id, "reason_code": "EXCEEDS_MUDFLAT_RADIUS"})
            continue

        eligible.append(
            CandidateTrail(
                trail_id=trail_id,
                trail_name=str(entry.get("trail_name") or trail_id),
                zone_id=str(entry.get("zone_id") or "default-wetland-zone"),
                habitat_type=habitat,
                primary_guild=guild,
                flock_density=flock_density,
                wind_gust_stability=wind_stab,
                trail_accessibility=access,
                mudflat_firmness=firmness,
                distance_km=distance_km,
                hide_count=hide_count,
                base_relevance=base_rel,
                last_sighting_utc=sight_dt,
                last_sighting_utc_iso=sight_iso,
                tags=tags,
            )
        )

    status = "EMPTY_CANDIDATE_POOL" if not eligible else "PREPARED_OK"
    return PreparedTrailPool(
        context=context,
        eligible_trails=tuple(eligible),
        filtered_out=tuple(filtered_out),
        status=status,
    )
