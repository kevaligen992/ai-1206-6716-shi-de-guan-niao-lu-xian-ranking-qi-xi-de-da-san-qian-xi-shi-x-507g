"""Public service facade for migratory flyway & tidal-window reranking."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Sequence

from birding_marsh_rank.core.marsh_wal_store import PolicyCacheRegistry
from birding_marsh_rank.habitat_div_mix.contracts import DiversityMixOutcome
from birding_marsh_rank.marsh_pol_store.contracts import MarshPolicySpec

from .contracts import FlywayRerankOutcome, MigratoryPeakAlert, TidalObservationWindow
from .tidal_decay import build_tidal_windows, load_schedule_file, rerank_with_flyway_windows


class FlywayWindowRerankService:
    """Applies half-open UTC tidal windows and migratory freshness decay with cache invalidation."""

    STAGE_NAME = "flyway_win_rerank"

    def __init__(
        self,
        schedule_path: str | Path | None = None,
        cache_registry: PolicyCacheRegistry | None = None,
    ) -> None:
        self.cache_registry = cache_registry
        windows, alerts = load_schedule_file(schedule_path)
        self._windows: list[TidalObservationWindow] = windows
        self._alerts: list[MigratoryPeakAlert] = alerts

    def load_custom_schedule(self, raw_schedule: dict) -> None:
        """Replace active tidal windows and migratory alerts from a validated mapping."""
        windows, alerts = build_tidal_windows(raw_schedule)
        self._windows = windows
        self._alerts = alerts

    def find_matching_windows(self, observation_utc_iso: str) -> list[str]:
        """Return window IDs containing the UTC instant under half-open [start, end) semantics."""
        from .tidal_decay import parse_utc_instant

        instant = parse_utc_instant(observation_utc_iso, "observation_utc")
        return [w.window_id for w in self._windows if w.contains(instant)]

    @staticmethod
    def _cache_key(mix_outcome: DiversityMixOutcome, observation_utc_iso: str) -> str:
        payload = {
            "request_id": mix_outcome.request_id,
            "obs": observation_utc_iso,
            "status": mix_outcome.status,
            "trails": [(t.trail_id, t.diversity_slot, t.calibrated_prob) for t in mix_outcome.mixed_trails],
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:24]

    def rerank(
        self,
        mix_outcome: DiversityMixOutcome,
        observation_utc_iso: str,
        policy: MarshPolicySpec,
        windows_override: Sequence[TidalObservationWindow] | None = None,
        alerts_override: Sequence[MigratoryPeakAlert] | None = None,
    ) -> FlywayRerankOutcome:
        """Rerank mixed trails by tidal windows and freshness decay, honoring config_hash cache."""
        cache_key = self._cache_key(mix_outcome, observation_utc_iso)
        if self.cache_registry is not None and windows_override is None and alerts_override is None:
            cached = self.cache_registry.get(
                self.STAGE_NAME,
                cache_key,
                config_hash=policy.config_hash,
            )
            if isinstance(cached, FlywayRerankOutcome):
                return FlywayRerankOutcome(
                    request_id=cached.request_id,
                    config_hash=cached.config_hash,
                    policy_version=cached.policy_version,
                    observation_utc_iso=cached.observation_utc_iso,
                    status=cached.status,
                    reranked_trails=cached.reranked_trails,
                    active_tidal_window_ids=cached.active_tidal_window_ids,
                    active_migratory_alert_ids=cached.active_migratory_alert_ids,
                    cache_hit=True,
                )

        windows = windows_override if windows_override is not None else self._windows
        alerts = alerts_override if alerts_override is not None else self._alerts
        outcome = rerank_with_flyway_windows(
            mix_outcome=mix_outcome,
            observation_utc_iso=observation_utc_iso,
            policy=policy,
            tidal_windows=windows,
            migratory_alerts=alerts,
        )
        if self.cache_registry is not None and windows_override is None and alerts_override is None:
            self.cache_registry.put(
                self.STAGE_NAME,
                cache_key,
                outcome,
                config_hash=policy.config_hash,
            )
        return outcome
