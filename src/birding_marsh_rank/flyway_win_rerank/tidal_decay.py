"""Half-open UTC tidal window evaluator and migratory freshness time-decay reranker."""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from birding_marsh_rank.habitat_div_mix.contracts import DiversityMixOutcome, MixedHabitatTrail
from birding_marsh_rank.marsh_pol_store.contracts import MarshPolicySpec

from .contracts import (
    FlywayRerankError,
    FlywayRerankOutcome,
    MigratoryPeakAlert,
    RerankedBirdingTrail,
    TidalObservationWindow,
)


def parse_utc_instant(raw_ts: str, label: str) -> datetime:
    """Parse ISO-8601 timestamp with timezone offset and normalize to UTC."""
    if not isinstance(raw_ts, str) or not raw_ts.strip():
        raise FlywayRerankError("INVALID_UTC_TIMESTAMP", f"Missing UTC timestamp for {label}")
    cleaned = raw_ts.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError as exc:
        raise FlywayRerankError("INVALID_UTC_TIMESTAMP", f"Malformed timestamp {label}: {raw_ts}") from exc
    if dt.tzinfo is None:
        raise FlywayRerankError("NAIVE_UTC_TIMESTAMP", f"Timestamp {label} must include timezone offset")
    return dt.astimezone(timezone.utc)


def build_tidal_windows(raw_schedule: dict[str, Any]) -> tuple[list[TidalObservationWindow], list[MigratoryPeakAlert]]:
    """Parse half-open [start_utc, end_utc) tidal windows and migratory peak alerts."""
    windows: list[TidalObservationWindow] = []
    for item in raw_schedule.get("tide_windows", []):
        start_dt = parse_utc_instant(item["start_utc"], f"{item['window_id']}.start_utc")
        end_dt = parse_utc_instant(item["end_utc"], f"{item['window_id']}.end_utc")
        if end_dt <= start_dt:
            raise FlywayRerankError(
                "INVALID_HALF_OPEN_INTERVAL",
                f"Window {item['window_id']} must satisfy start_utc < end_utc",
            )
        windows.append(
            TidalObservationWindow(
                window_id=str(item["window_id"]),
                zone_id=str(item["zone_id"]),
                habitat_type=str(item["habitat_type"]),
                start_utc=start_dt,
                end_utc=end_dt,
                peak_species_guild=str(item["peak_species_guild"]),
                peak_multiplier=float(item["peak_multiplier"]),
                tide_stage=str(item["tide_stage"]),
            )
        )

    alerts: list[MigratoryPeakAlert] = []
    for item in raw_schedule.get("migratory_peak_alerts", []):
        start_dt = parse_utc_instant(item["start_utc"], f"{item['alert_id']}.start_utc")
        end_dt = parse_utc_instant(item["end_utc"], f"{item['alert_id']}.end_utc")
        if end_dt <= start_dt:
            raise FlywayRerankError(
                "INVALID_HALF_OPEN_INTERVAL",
                f"Alert {item['alert_id']} must satisfy start_utc < end_utc",
            )
        alerts.append(
            MigratoryPeakAlert(
                alert_id=str(item["alert_id"]),
                guild=str(item["guild"]),
                start_utc=start_dt,
                end_utc=end_dt,
                surge_weight=float(item["surge_weight"]),
            )
        )
    return windows, alerts


def load_schedule_file(schedule_path: str | Path | None) -> tuple[list[TidalObservationWindow], list[MigratoryPeakAlert]]:
    """Load default or custom tidal & migratory schedule JSON."""
    if schedule_path is None:
        return [], []
    path = Path(schedule_path)
    if not path.is_file():
        return [], []
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise FlywayRerankError("INVALID_SCHEDULE", "Tidal schedule JSON must be an object")
    return build_tidal_windows(payload)


def compute_freshness_decay(
    observation_utc: datetime,
    last_sighting_utc: datetime,
    half_life_minutes: float,
) -> float:
    """Compute bounded exponential freshness decay from sighting age in minutes."""
    if half_life_minutes <= 0.0:
        raise FlywayRerankError("INVALID_HALF_LIFE", "half_life_minutes must be > 0")
    age_seconds = max(0.0, (observation_utc - last_sighting_utc).total_seconds())
    age_minutes = age_seconds / 60.0
    decay = math.pow(0.5, age_minutes / half_life_minutes)
    return max(0.1, min(1.0, decay))


def rerank_with_flyway_windows(
    mix_outcome: DiversityMixOutcome,
    observation_utc_iso: str,
    policy: MarshPolicySpec,
    tidal_windows: Sequence[TidalObservationWindow],
    migratory_alerts: Sequence[MigratoryPeakAlert],
) -> FlywayRerankOutcome:
    """Apply half-open UTC tidal windows, migratory peak boosts, and sighting freshness decay."""
    obs_utc = parse_utc_instant(observation_utc_iso, "observation_utc")
    active_window_ids = tuple(w.window_id for w in tidal_windows if w.contains(obs_utc))
    active_alert_ids = tuple(a.alert_id for a in migratory_alerts if a.contains(obs_utc))

    if not mix_outcome.mixed_trails:
        return FlywayRerankOutcome(
            request_id=mix_outcome.request_id,
            config_hash=policy.config_hash,
            policy_version=policy.version,
            observation_utc_iso=obs_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            status=mix_outcome.status,
            reranked_trails=(),
            active_tidal_window_ids=active_window_ids,
            active_migratory_alert_ids=active_alert_ids,
        )

    scored_rows: list[tuple[float, MixedHabitatTrail, float, float, float, tuple[str, ...], tuple[str, ...]]] = []
    for item in mix_outcome.mixed_trails:
        sighting_dt = parse_utc_instant(item.last_sighting_utc_iso, f"{item.trail_id}.last_sighting_utc")
        freshness = compute_freshness_decay(
            obs_utc,
            sighting_dt,
            policy.tidal_decay_half_life_minutes,
        )
        matched_windows = [
            w
            for w in tidal_windows
            if w.contains(obs_utc)
            and (w.zone_id == item.zone_id or w.habitat_type == item.habitat_type)
        ]
        if matched_windows:
            best_win_mult = max(w.peak_multiplier for w in matched_windows)
            tidal_mult = max(policy.tide_active_boost, best_win_mult)
        else:
            tidal_mult = policy.off_window_penalty

        matched_alerts = [
            a for a in migratory_alerts if a.contains(obs_utc) and a.guild == item.primary_guild
        ]
        if matched_alerts:
            flyway_mult = max(policy.flyway_peak_boost, max(a.surge_weight for a in matched_alerts))
        else:
            flyway_mult = 1.0

        # Preserve mild diversity slot anchor so tidal uplift respects habitat balance
        slot_anchor = 1.0 + max(0.0, 0.06 * (len(mix_outcome.mixed_trails) - item.diversity_slot))
        final_score = item.calibrated_prob * freshness * tidal_mult * flyway_mult * slot_anchor
        scored_rows.append(
            (
                final_score,
                item,
                freshness,
                tidal_mult,
                flyway_mult,
                tuple(w.window_id for w in matched_windows),
                tuple(a.alert_id for a in matched_alerts),
            )
        )

    scored_rows.sort(key=lambda row: (-row[0], row[1].diversity_slot, row[1].trail_id))
    reranked: list[RerankedBirdingTrail] = []
    for rank_idx, row in enumerate(scored_rows, start=1):
        final_score, item, freshness, tidal_mult, flyway_mult, win_ids, alert_ids = row
        reranked.append(
            RerankedBirdingTrail(
                final_rank=rank_idx,
                trail_id=item.trail_id,
                trail_name=item.trail_name,
                zone_id=item.zone_id,
                habitat_type=item.habitat_type,
                primary_guild=item.primary_guild,
                distance_km=item.distance_km,
                hide_count=item.hide_count,
                calibrated_prob=item.calibrated_prob,
                freshness_decay=freshness,
                tidal_multiplier=tidal_mult,
                flyway_multiplier=flyway_mult,
                final_score=final_score,
                matched_window_ids=win_ids,
                matched_alert_ids=alert_ids,
                diversity_slot=item.diversity_slot,
            )
        )

    return FlywayRerankOutcome(
        request_id=mix_outcome.request_id,
        config_hash=policy.config_hash,
        policy_version=policy.version,
        observation_utc_iso=obs_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        status="FLYWAY_RERANKED_OK",
        reranked_trails=tuple(reranked),
        active_tidal_window_ids=active_window_ids,
        active_migratory_alert_ids=active_alert_ids,
    )
