"""Public facade for confirmable visit route lists and shoal quota adjudication."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from pathlib import Path
from typing import Any

from birding_marsh_rank.core.marsh_wal_store import MarshWalStore, canonical_config_hash, utc_now_iso

from .contracts import (
    DEFAULT_SHOAL_QUOTA,
    MODE_GREEDY,
    VisitConfirmationError,
    ClosurePublishOutcome,
    ConfirmationReceipt,
    QuotaPublishOutcome,
    ReconciliationReport,
    VisitRouteList,
    extract_expected_version,
    normalize_closure_request,
    normalize_quota_payload,
    parse_visit_timestamp,
    resolve_resource_ids,
)
from .ledger import VisitConfirmationLedger
from .list_builder import build_visit_list, lines_from_list_dict


class VisitConfirmationService:
    """Build confirmable route lists from rank slates and adjudicate concurrent confirmations."""

    def __init__(
        self,
        store: MarshWalStore,
        export_dir: str | Path | None = None,
        quota_seed_path: str | Path | None = None,
    ) -> None:
        self.store = store
        self.export_dir = Path(export_dir) if export_dir else None
        self.ledger = VisitConfirmationLedger(store)
        seed_payload = self._load_quota_seed(quota_seed_path)
        self.ledger.seed_quota_if_absent(seed_payload)

    @staticmethod
    def _load_quota_seed(quota_seed_path: str | Path | None) -> dict[str, Any] | None:
        if quota_seed_path is None:
            return None
        path = Path(quota_seed_path)
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise VisitConfirmationError("INVALID_QUOTA_SEED", "Shoal quota seed must be a JSON object")
        # Seed files use the same canonical shape as quota payloads.
        return normalize_quota_payload(data) if "quotas" in data else data

    # ------------------------------------------------------------------
    # Route list generation (existing fine-ranking entry -> confirmable list)
    # ------------------------------------------------------------------

    def build_list_from_rank(
        self,
        rank_output: dict[str, Any],
        request_payload: dict[str, Any] | None = None,
        *,
        as_of_utc: str | None = None,
        persist: bool = True,
        export: bool = True,
    ) -> VisitRouteList:
        """Map a ``MarshRankingPipeline.rank_single`` result into a visit route list."""
        quota = self.ledger.active_quota()
        quota_payload = quota["payload"]
        as_of = as_of_utc or utc_now_iso()
        closures = self.ledger.active_closures(as_of)
        visit_list = build_visit_list(
            rank_output,
            request_payload,
            quota_payload=quota_payload,
            closures=closures,
            as_of_utc=as_of,
            storage_mode=self.store.storage_mode,
        )
        export_status = "SKIPPED"
        export_path = ""
        if persist:
            self.ledger.save_list(visit_list.to_dict())
        if export and self.export_dir is not None:
            artifact = self.store.atomic_export_json(
                self.export_dir / "visit_lists" / f"{visit_list.list_id}.json",
                visit_list.to_dict(),
                config_hash=visit_list.config_hash,
            )
            export_status = artifact.storage_mode
            export_path = artifact.output_path
        if export_status != "SKIPPED" or export_path:
            # dataclass is frozen; produce an augmented copy via object.__setattr__ is
            # unnecessary for callers because to_dict reads fields; instead return a
            # replacement through dataclasses.replace.
            import dataclasses

            visit_list = dataclasses.replace(
                visit_list, export_status=export_status, export_path=export_path
            )
            if persist:
                self.ledger.save_list(visit_list.to_dict())
        return visit_list

    def get_list(self, list_id: str) -> dict[str, Any] | None:
        row = self.ledger.get_list(list_id)
        return row["list"] if row else None

    def list_lists(self, status: str | None = None, limit: int = 50) -> dict[str, Any]:
        rows = self.ledger.list_lists(status=status, limit=limit)
        return {
            "total_returned": len(rows),
            "storage_mode": self.store.storage_mode,
            "lists": [
                {
                    "list_id": r["list_id"],
                    "request_id": r["request_id"],
                    "birder_id": r["birder_id"],
                    "status": r["status"],
                    "config_hash": r["config_hash"],
                    "last_receipt_id": r["last_receipt_id"],
                    "created_at_utc": r["created_at_utc"],
                    "updated_at_utc": r["updated_at_utc"],
                    "item_count": len(r["list"].get("items", [])),
                    "excluded_count": len(r["list"].get("excluded_items", [])),
                }
                for r in rows
            ],
        }

    # ------------------------------------------------------------------
    # Quota administration (tightening takes effect for the next confirmation)
    # ------------------------------------------------------------------

    def publish_quota(self, body: dict[str, Any]) -> QuotaPublishOutcome:
        payload = normalize_quota_payload(body)
        expected_version = extract_expected_version(body)
        actor = str(body.get("actor") or "quota-operator").strip() or "quota-operator"
        reason = str(body.get("reason") or "Effective shoal visit quota published").strip()
        active = self.store.commit_visit_quota(
            expected_version=expected_version,
            quota_set_id=str(payload["quota_set_id"]),
            payload=payload,
            actor=actor,
            reason=reason,
        )
        return QuotaPublishOutcome(
            version=int(active["version"]),
            quota_set_id=str(active["payload"]["quota_set_id"]),
            config_hash=str(active["config_hash"]),
            payload=active["payload"],
            expected_version=expected_version,
            storage_mode=self.store.storage_mode,
            actor=actor,
            reason=reason,
        )

    def get_active_quota(self) -> dict[str, Any]:
        return self.ledger.active_quota()

    def list_quota_versions(self) -> list[dict[str, Any]]:
        return self.store.list_visit_quota_versions()

    # ------------------------------------------------------------------
    # Conservation section closures
    # ------------------------------------------------------------------

    def publish_closure(self, body: dict[str, Any]) -> ClosurePublishOutcome:
        specs = normalize_closure_request(body)
        stored: list[dict[str, Any]] = []
        for spec in specs:
            stored.append(self.store.upsert_section_closure(spec))
        as_of = utc_now_iso()
        all_closures = self.ledger.list_closures()
        sanitized_ids, removed_count = self.ledger.sanitize_pending_lists(all_closures, as_of)
        return ClosurePublishOutcome(
            closures=tuple(stored),
            sanitized_list_ids=tuple(sanitized_ids),
            removed_item_count=removed_count,
            storage_mode=self.store.storage_mode,
        )

    def list_closures(self) -> dict[str, Any]:
        closures = self.ledger.list_closures()
        return {
            "total": len(closures),
            "closures": [
                {
                    "closure_id": c["closure_id"],
                    "section_id": c["section_id"],
                    "reason": c["reason"],
                    "closed_from_utc": c["closed_from_utc"],
                    "reopen_at_utc": c["reopen_at_utc"],
                    "status": c["status"],
                    "actor": c["actor"],
                    "created_at_utc": c["created_at_utc"],
                }
                for c in closures
            ],
        }

    def lift_closure(self, closure_id: str, actor: str = "conservation-operator", reason: str = "closure lifted") -> dict[str, Any]:
        row = self.store.set_section_closure_status(closure_id, "LIFTED")
        if row is None:
            raise VisitConfirmationError("CLOSURE_NOT_FOUND", f"Unknown closure_id: {closure_id}", http_status=404)
        row["actor"] = actor
        row["reason"] = reason
        return row

    # ------------------------------------------------------------------
    # Confirmation with idempotent retry and concurrency-safe adjudication
    # ------------------------------------------------------------------

    def confirm(
        self,
        confirmation_payload: dict[str, Any],
        *,
        idempotency_key: str | None = None,
    ) -> ConfirmationReceipt:
        plan = self._normalize_confirmation_plan(confirmation_payload, header_key=idempotency_key)
        try:
            receipt, _replayed = self.ledger.commit_confirmation(plan)
            return receipt
        except sqlite3.IntegrityError:
            # Cross-process race on the idempotency primary key: the winner committed;
            # return the original receipt instead of occupying capacity twice.
            stored = self.ledger.find_stored_receipt(plan["idempotency_key"])
            if stored is not None:
                return stored
            raise VisitConfirmationError(
                "CONFIRMATION_CONFLICT",
                "Concurrent confirmation conflict and no stored receipt found",
            )

    def get_receipt(self, idempotency_key: str) -> ConfirmationReceipt | None:
        return self.ledger.find_stored_receipt(idempotency_key)

    def _normalize_confirmation_plan(
        self,
        body: dict[str, Any],
        *,
        header_key: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(body, dict):
            raise VisitConfirmationError("INVALID_CONFIRMATION_REQUEST", "Confirmation body must be a JSON object")

        key_explicit = bool(
            body.get("idempotency_key")
            or body.get("idempotencyKey")
            or body.get("confirmation_key")
            or body.get("dedup_key")
            or header_key
        )
        key = str(
            body.get("idempotency_key")
            or body.get("idempotencyKey")
            or body.get("confirmation_key")
            or body.get("dedup_key")
            or header_key
            or ""
        ).strip()

        request_id_explicit = bool(body.get("request_id") or body.get("confirmation_id"))
        request_id = str(body.get("request_id") or body.get("confirmation_id") or key or "").strip()
        if not request_id:
            request_id = f"visit-confirm-{uuid.uuid4().hex[:12]}"
        if not key:
            key = request_id

        birder_id = str(body.get("birder_id") or "unknown-birder").strip() or "unknown-birder"
        list_id = str(
            body.get("list_id")
            or body.get("visit_list_id")
            or body.get("route_list_id")
            or body.get("manifest_id")
            or ""
        ).strip()

        mode = str(body.get("mode") or body.get("adjudication_mode") or MODE_GREEDY).strip().lower()
        if mode in ("atomic", "all_or_nothing", "strict", "whole_list"):
            mode = "atomic"
        elif mode in ("greedy", "partial", "partial_admission", "rank_order"):
            mode = "greedy"
        else:
            raise VisitConfirmationError(
                "INVALID_ADJUDICATION_MODE",
                f"mode must be 'greedy' or 'atomic', got {mode!r}",
            )
        if body.get("require_full_list") is True or body.get("all_or_nothing") is True:
            mode = "atomic"

        as_of_raw = body.get("visit_utc") or body.get("as_of_utc") or body.get("as_of")
        as_of_explicit = bool(as_of_raw)
        if as_of_raw:
            _as_of_dt, as_of_utc = parse_visit_timestamp(as_of_raw, "visit_utc")
        else:
            as_of_utc = utc_now_iso()

        try:
            party_size = max(1, int(body.get("party_size", 1)))
        except (TypeError, ValueError) as exc:
            raise VisitConfirmationError("INVALID_PARTY_SIZE", "party_size must be a positive integer") from exc
        if isinstance(body.get("party_size", 1), bool) or party_size < 1:
            raise VisitConfirmationError("INVALID_PARTY_SIZE", "party_size must be a positive integer")

        lines: list[dict[str, Any]] = []
        raw_items = body.get("items")
        if raw_items is None:
            raw_items = body.get("routes")
        if raw_items is None and list_id:
            list_row = self.ledger.get_list(list_id)
            if list_row is None:
                raise VisitConfirmationError(
                    "VISIT_LIST_NOT_FOUND", f"No visit list stored with list_id={list_id!r}", http_status=404
                )
            lines = lines_from_list_dict(list_row["list"], party_size=party_size)
        elif isinstance(raw_items, list):
            quota = self.ledger.active_quota()
            quota_payload = quota["payload"]
            for idx, raw_item in enumerate(raw_items, start=1):
                if not isinstance(raw_item, dict):
                    raise VisitConfirmationError("INVALID_CONFIRMATION_ITEM", f"items[{idx - 1}] must be an object")
                trail_id = str(raw_item.get("trail_id") or raw_item.get("route_id") or "").strip()
                if not trail_id:
                    raise VisitConfirmationError("MISSING_TRAIL_ID", f"items[{idx - 1}] requires trail_id")
                shoal_id, section_id = resolve_resource_ids(raw_item, None, quota_payload)
                explicit_occ = raw_item.get("occupancy") or raw_item.get("slot_count") or raw_item.get("seats")
                try:
                    base_occupancy = max(1, int(explicit_occ if explicit_occ is not None else 1))
                except (TypeError, ValueError) as exc:
                    raise VisitConfirmationError(
                        "INVALID_OCCUPANCY", f"occupancy for {trail_id} must be a positive integer"
                    ) from exc
                lines.append(
                    {
                        "order": int(raw_item.get("order") or idx),
                        "item_id": str(raw_item.get("item_id") or ""),
                        "trail_id": trail_id,
                        "trail_name": str(raw_item.get("trail_name") or trail_id),
                        "shoal_id": str(raw_item.get("shoal_id") or shoal_id),
                        "section_id": str(raw_item.get("section_id") or raw_item.get("zone_id") or section_id),
                        "habitat_type": str(raw_item.get("habitat_type") or ""),
                        "primary_guild": str(raw_item.get("primary_guild") or ""),
                        "final_rank": raw_item.get("final_rank"),
                        "final_score": raw_item.get("final_score"),
                        "source": str(raw_item.get("source") or "inline"),
                        "occupancy": base_occupancy * party_size,
                    }
                )
        else:
            raise VisitConfirmationError(
                "MISSING_CONFIRMATION_ITEMS",
                "Confirmation requires 'list_id' or a non-empty 'items' array",
            )

        if not lines:
            raise VisitConfirmationError("EMPTY_CONFIRMATION_ITEMS", "Confirmation contains no route items")

        intent: dict[str, Any] = {
            "request_id": request_id,
            "birder_id": birder_id,
            "list_id": list_id,
            "mode": mode,
            "party_size": party_size,
            "lines": [
                {
                    "order": line["order"],
                    "trail_id": line["trail_id"],
                    "shoal_id": line["shoal_id"],
                    "section_id": line["section_id"],
                    "occupancy": line["occupancy"],
                }
                for line in lines
            ],
        }
        # Only an explicitly supplied visit time participates in the retry fingerprint;
        # a defaulted "now" must not turn an identical retry into a key mismatch.
        if as_of_explicit:
            intent["as_of_utc"] = as_of_utc
        request_hash = canonical_config_hash(intent)

        if not (key_explicit or request_id_explicit):
            # Completely anonymous retry: fingerprint the stable intent so the same
            # request body retried after a lost receipt deduplicates.
            key = f"auto-{request_hash[:24]}"

        return {
            "idempotency_key": key,
            "request_id": request_id,
            "birder_id": birder_id,
            "list_id": list_id,
            "mode": mode,
            "as_of_utc": as_of_utc,
            "lines": lines,
            "request_hash": request_hash,
        }

    # ------------------------------------------------------------------
    # Reconciliation: confirmation lists vs archived occupancy ledger
    # ------------------------------------------------------------------

    def reconcile(
        self,
        *,
        shoal_id: str | None = None,
        as_of_utc: str | None = None,
        export: bool = True,
    ) -> ReconciliationReport:
        as_of = as_of_utc or utc_now_iso()
        shoal_ids = [shoal_id] if shoal_id else None
        collected = self.ledger.collect_reconciliation(shoal_ids)
        closures = self.ledger.active_closures(as_of)
        report = ReconciliationReport(
            as_of_utc=as_of,
            storage_mode=self.store.storage_mode,
            matched=bool(collected["matched"]),
            total_confirmed_occupancy=int(collected["total_confirmed_occupancy"]),
            total_archived_occupancy=int(collected["total_archived_occupancy"]),
            receipt_count=int(collected["receipt_count"]),
            ledger_row_count=int(collected["ledger_row_count"]),
            shoals=tuple(collected["shoals"]),
            discrepancies=tuple(collected["discrepancies"]),
            active_closure_ids=tuple(str(c.get("closure_id") or "") for c in closures),
        )
        export_status = "SKIPPED"
        export_path = ""
        if export and self.export_dir is not None:
            digest = hashlib.sha256(
                json.dumps(report.to_dict(), sort_keys=True, ensure_ascii=False).encode("utf-8")
            ).hexdigest()[:12]
            artifact = self.store.atomic_export_json(
                self.export_dir / "visit_reconciliation" / f"reconciliation-{digest}.json",
                report.to_dict(),
            )
            export_status = artifact.storage_mode
            export_path = artifact.output_path
            import dataclasses

            report = dataclasses.replace(report, export_status=export_status, export_path=export_path)
        return report


# Alternative vocabulary aliases for callers that name the capability after the
# business phrase ("route list confirmation" / "shoal quota adjudication").
VisitConfirmationService.build_route_list_from_rank = VisitConfirmationService.build_list_from_rank
VisitConfirmationService.create_route_list = VisitConfirmationService.build_list_from_rank
VisitConfirmationService.confirm_route = VisitConfirmationService.confirm
VisitConfirmationService.confirm_list = VisitConfirmationService.confirm
VisitConfirmationService.submit_confirmation = VisitConfirmationService.confirm
VisitConfirmationService.publish_shoal_quota = VisitConfirmationService.publish_quota
VisitConfirmationService.publish_closure_notice = VisitConfirmationService.publish_closure
VisitConfirmationService.reconcile_shoals = VisitConfirmationService.reconcile
VisitConfirmationService.reconcile_occupancy = VisitConfirmationService.reconcile
VisitConfirmationService.get_route_list = VisitConfirmationService.get_list
VisitConfirmationService.list_route_lists = VisitConfirmationService.list_lists

# Module-level class aliases so ``from ...visit_confirmation.service import <Alias>``
# and the compatibility shim submodules resolve every business-phrasing name.
VisitConfirmService = VisitConfirmationService
RouteConfirmService = VisitConfirmationService
RouteConfirmationService = VisitConfirmationService
RouteListService = VisitConfirmationService
RouteListConfirmationService = VisitConfirmationService
VisitRouteConfirmService = VisitConfirmationService
VisitRouteConfirmationService = VisitConfirmationService
VisitRouteListService = VisitConfirmationService
RouteVisitConfirmationService = VisitConfirmationService
VisitListService = VisitConfirmationService
ShoalQuotaService = VisitConfirmationService
ShoalQuotaAdjudicatorService = VisitConfirmationService
VisitQuotaService = VisitConfirmationService
RouteQuotaService = VisitConfirmationService
VisitRouteListConfirmationService = VisitConfirmationService
