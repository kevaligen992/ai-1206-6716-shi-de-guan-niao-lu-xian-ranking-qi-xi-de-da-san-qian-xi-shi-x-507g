"""Transactional ledger for visit confirmations, occupancy writes, and reconciliation."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from birding_marsh_rank.core.marsh_wal_store import MarshWalStore, utc_now_iso

from .adjudicator import adjudicate, decide
from .contracts import (
    DECISION_CONFIRMED,
    DECISION_PARTIAL,
    DECISION_REJECTED,
    LIST_STATUS_ADJUSTED,
    LIST_STATUS_CONFIRMED,
    LIST_STATUS_PARTIAL,
    LIST_STATUS_READY,
    VisitConfirmationError,
    ConfirmationReceipt,
    build_active_closure_index,
    new_receipt_id,
    parse_visit_timestamp,
)

PENDING_LIST_STATUSES = ("READY_FOR_CONFIRMATION", "ADJUSTED_BY_CLOSURE")


class VisitConfirmationLedger:
    """Owns the BEGIN IMMEDIATE adjudication unit and occupancy ledger reads."""

    def __init__(self, store: MarshWalStore) -> None:
        self.store = store

    # ------------------------------------------------------------------
    # Quota and closures
    # ------------------------------------------------------------------

    def seed_quota_if_absent(self, seed_payload: dict[str, Any] | None) -> dict[str, Any]:
        active = self.store.get_active_visit_quota()
        if active is not None:
            return active
        payload = seed_payload or {
            "quota_set_id": "default-estuary-shoal-quota",
            "quotas": {},
            "default_quota": 10,
        }
        return self.store.seed_visit_quota(
            quota_set_id=str(payload.get("quota_set_id") or "default-estuary-shoal-quota"),
            payload=payload,
            actor="system-bootstrap",
            reason="initial effective shoal visit quota",
        )

    def active_quota(self) -> dict[str, Any]:
        quota = self.store.get_active_visit_quota()
        if quota is None:
            raise VisitConfirmationError(
                "VISIT_QUOTA_UNINITIALIZED",
                "No effective shoal quota is published; publish a quota set first",
            )
        return quota

    def list_closures(self) -> list[dict[str, Any]]:
        return self.store.list_section_closures()

    def active_closures(self, as_of_utc: str) -> list[dict[str, Any]]:
        return [
            closure
            for closure in self.store.list_section_closures()
            if closure.get("status") != "LIFTED"
            and self._closure_covers(closure, as_of_utc)
        ]

    @staticmethod
    def _closure_covers(closure: dict[str, Any], as_of_utc: str) -> bool:
        try:
            as_of_dt, _ = parse_visit_timestamp(as_of_utc, "as_of_utc")
            start_raw = closure.get("closed_from_utc") or closure.get("created_at_utc")
            start_dt, _ = parse_visit_timestamp(start_raw, "closed_from_utc")
            reopen_raw = closure.get("reopen_at_utc")
            if reopen_raw:
                end_dt, _ = parse_visit_timestamp(reopen_raw, "reopen_at_utc")
                return start_dt <= as_of_dt < end_dt
            return start_dt <= as_of_dt
        except VisitConfirmationError:
            return False

    def save_list(self, list_payload: dict[str, Any]) -> dict[str, Any]:
        return self.store.upsert_visit_list(list_payload)

    def get_list(self, list_id: str) -> dict[str, Any] | None:
        return self.store.get_visit_list_row(list_id)

    def list_lists(self, status: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        return self.store.list_visit_list_rows(status=status, limit=limit)

    def sanitize_pending_lists(self, closures: list[dict[str, Any]], as_of_utc: str) -> tuple[list[str], int]:
        """Remove closed-section items from every still-pending visit list."""
        closure_index = build_active_closure_index(closures, as_of_utc)
        sanitized_ids: list[str] = []
        removed_total = 0
        if not closure_index:
            return sanitized_ids, removed_total

        with self.store.immediate_transaction() as conn:
            placeholders = ",".join("?" for _ in PENDING_LIST_STATUSES)
            rows = conn.execute(
                f"SELECT list_id, list_json FROM visit_route_lists WHERE status IN ({placeholders})",
                PENDING_LIST_STATUSES,
            ).fetchall()
            for row in rows:
                list_payload = json.loads(str(row["list_json"]))
                changed = False
                kept_items: list[dict[str, Any]] = []
                newly_excluded: list[dict[str, Any]] = []
                for item in list_payload.get("items", []):
                    closure = closure_index.get(str(item.get("section_id") or ""))
                    if closure is None:
                        kept_items.append(item)
                        continue
                    changed = True
                    newly_excluded.append(
                        {
                            "trail_id": item.get("trail_id", ""),
                            "trail_name": item.get("trail_name", ""),
                            "shoal_id": item.get("shoal_id", ""),
                            "section_id": item.get("section_id", ""),
                            "reason_code": "SECTION_CLOSED",
                            "closure_id": str(closure.get("closure_id") or ""),
                            "closure_reason": str(closure.get("reason") or ""),
                        }
                    )
                if not changed:
                    continue
                list_payload["items"] = kept_items
                list_payload.setdefault("excluded_items", []).extend(newly_excluded)
                list_payload["status"] = LIST_STATUS_ADJUSTED
                active_ids = list(dict.fromkeys(
                    list(list_payload.get("active_closure_ids", []))
                    + [c.get("closure_id", "") for c in newly_excluded if c.get("closure_id")]
                ))
                list_payload["active_closure_ids"] = [cid for cid in active_ids if cid]
                projection: dict[str, Any] = {}
                for item in kept_items:
                    sid = str(item.get("shoal_id") or "")
                    proj = projection.setdefault(
                        sid,
                        {"shoal_id": sid, "item_count": 0, "occupancy": 0,
                         "trail_ids": [], "section_ids": []},
                    )
                    proj["item_count"] += 1
                    proj["occupancy"] += int(item.get("occupancy") or 1)
                    proj["trail_ids"].append(item.get("trail_id", ""))
                    if item.get("section_id") not in proj["section_ids"]:
                        proj["section_ids"].append(item.get("section_id"))
                list_payload["shoal_projection"] = projection
                removed_total += len(newly_excluded)
                sanitized_ids.append(str(row["list_id"]))
                now = utc_now_iso()
                conn.execute(
                    "UPDATE visit_route_lists SET status = ?, list_json = ?, updated_at_utc = ? WHERE list_id = ?",
                    (LIST_STATUS_ADJUSTED, json.dumps(list_payload, sort_keys=True, ensure_ascii=False), now, row["list_id"]),
                )
        return sanitized_ids, removed_total

    # ------------------------------------------------------------------
    # Confirmation adjudication (one atomic unit)
    # ------------------------------------------------------------------

    def find_stored_receipt(self, idempotency_key: str) -> ConfirmationReceipt | None:
        with self.store._lock:  # noqa: SLF001 - read-only replay lookup
            row = self.store._conn.execute(  # noqa: SLF001
                "SELECT receipt_json FROM visit_confirmation_requests WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
        if row is None:
            return None
        return self._receipt_from_dict(json.loads(str(row["receipt_json"])), replayed=True)

    def commit_confirmation(self, plan: dict[str, Any]) -> tuple[ConfirmationReceipt, bool]:
        """Adjudicate and persist one confirmation atomically.

        Returns ``(receipt, replayed)``. A retried idempotency key with the same
        request hash returns the original receipt and writes no occupancy. A reused
        key with a different intent raises ``IDEMPOTENCY_KEY_MISMATCH``.
        """
        key = plan["idempotency_key"]
        with self.store.immediate_transaction() as conn:
            existing = conn.execute(
                "SELECT request_hash, receipt_json FROM visit_confirmation_requests "
                "WHERE idempotency_key = ?",
                (key,),
            ).fetchone()
            if existing is not None:
                if str(existing["request_hash"]) != plan["request_hash"]:
                    raise VisitConfirmationError(
                        "IDEMPOTENCY_KEY_MISMATCH",
                        f"Idempotency key {key!r} was already used for a different confirmation request",
                        http_status=409,
                    )
                stored = json.loads(str(existing["receipt_json"]))
                receipt = self._receipt_from_dict(stored, replayed=True)
                return receipt, True

            quota_row = conn.execute(
                """
                SELECT v.version, v.config_hash, v.payload_json
                FROM visit_quota_state s
                JOIN visit_quota_versions v ON v.version = s.active_version
                WHERE s.singleton_id = 1
                """
            ).fetchone()
            if quota_row is None:
                raise VisitConfirmationError(
                    "VISIT_QUOTA_UNINITIALIZED",
                    "No effective shoal quota is published; publish a quota set first",
                )
            quota_version = int(quota_row["version"])
            quota_config_hash = str(quota_row["config_hash"])
            quota_payload = json.loads(str(quota_row["payload_json"]))

            as_of_utc = plan.get("as_of_utc") or utc_now_iso()
            closure_rows = conn.execute("SELECT * FROM visit_section_closures").fetchall()
            closures = [self.store._closure_row_to_dict(r) for r in closure_rows]  # noqa: SLF001
            closure_index = build_active_closure_index(closures, as_of_utc)

            used_rows = conn.execute(
                "SELECT shoal_id, COALESCE(SUM(occupancy_delta), 0) AS used "
                "FROM visit_occupancy_ledger GROUP BY shoal_id"
            ).fetchall()
            used: dict[str, int] = {str(r["shoal_id"]): int(r["used"]) for r in used_rows}

            confirmed, rejected, snapshot = adjudicate(
                plan["lines"],
                quota_payload,
                used,
                closure_index,
                mode=plan.get("mode", "greedy"),
            )
            decision = decide(len(confirmed), len(plan["lines"]))
            now = utc_now_iso()
            receipt_id = new_receipt_id()

            receipt_dict = {
                "receipt_id": receipt_id,
                "idempotency_key": key,
                "request_id": plan["request_id"],
                "birder_id": plan["birder_id"],
                "list_id": plan.get("list_id", ""),
                "mode": plan.get("mode", "greedy"),
                "decision": decision,
                "status": decision,
                "replayed": False,
                "quota_version": quota_version,
                "quota_config_hash": quota_config_hash,
                "created_at_utc": now,
                "confirmed_items": confirmed,
                "rejected_items": rejected,
                "shoal_quota_snapshot": snapshot,
                "request_hash": plan["request_hash"],
            }
            receipt_json = json.dumps(receipt_dict, sort_keys=True, ensure_ascii=False)

            conn.execute(
                """
                INSERT INTO visit_confirmation_requests
                (idempotency_key, request_id, birder_id, list_id, request_hash,
                 receipt_id, decision, receipt_json, created_at_utc)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    key, plan["request_id"], plan["birder_id"], plan.get("list_id", ""),
                    plan["request_hash"], receipt_id, decision, receipt_json, now,
                ),
            )
            conn.execute(
                """
                INSERT INTO visit_confirmations
                (receipt_id, idempotency_key, request_id, birder_id, list_id,
                 quota_version, quota_config_hash, mode, decision, status,
                 confirmed_json, created_at_utc)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    receipt_id, key, plan["request_id"], plan["birder_id"], plan.get("list_id", ""),
                    quota_version, quota_config_hash, plan.get("mode", "greedy"),
                    decision, decision, receipt_json, now,
                ),
            )
            for line in confirmed:
                conn.execute(
                    """
                    INSERT INTO visit_occupancy_ledger
                    (receipt_id, idempotency_key, request_id, list_id, birder_id,
                     shoal_id, section_id, trail_id, occupancy_delta, quota_version, created_at_utc)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        receipt_id, key, plan["request_id"], plan.get("list_id", ""), plan["birder_id"],
                        line["shoal_id"], line["section_id"], line["trail_id"],
                        int(line["occupancy"]), quota_version, now,
                    ),
                )

            list_id = plan.get("list_id", "")
            if list_id:
                list_row = conn.execute(
                    "SELECT list_id, list_json FROM visit_route_lists WHERE list_id = ?",
                    (list_id,),
                ).fetchone()
                if list_row is not None and decision in (DECISION_CONFIRMED, DECISION_PARTIAL):
                    list_payload = json.loads(str(list_row["list_json"]))
                    list_status = LIST_STATUS_CONFIRMED if decision == DECISION_CONFIRMED else LIST_STATUS_PARTIAL
                    list_payload["status"] = list_status
                    list_payload["last_receipt_id"] = receipt_id
                    conn.execute(
                        "UPDATE visit_route_lists SET status = ?, list_json = ?, last_receipt_id = ?, updated_at_utc = ? "
                        "WHERE list_id = ?",
                        (
                            list_status,
                            json.dumps(list_payload, sort_keys=True, ensure_ascii=False),
                            receipt_id, now, list_id,
                        ),
                    )

            receipt = self._receipt_from_dict(receipt_dict, replayed=False)
            return receipt, False

    @staticmethod
    def _receipt_from_dict(data: dict[str, Any], *, replayed: bool) -> ConfirmationReceipt:
        return ConfirmationReceipt(
            receipt_id=str(data["receipt_id"]),
            idempotency_key=str(data["idempotency_key"]),
            request_id=str(data["request_id"]),
            birder_id=str(data["birder_id"]),
            list_id=str(data.get("list_id") or ""),
            mode=str(data.get("mode") or "greedy"),
            decision=str(data["decision"]),
            status=str(data.get("status") or data["decision"]),
            quota_version=int(data["quota_version"]),
            quota_config_hash=str(data["quota_config_hash"]),
            created_at_utc=str(data["created_at_utc"]),
            confirmed_items=tuple(data.get("confirmed_items") or []),
            rejected_items=tuple(data.get("rejected_items") or []),
            shoal_quota_snapshot=dict(data.get("shoal_quota_snapshot") or {}),
            replayed=replayed,
            request_hash=str(data.get("request_hash") or ""),
        )

    # ------------------------------------------------------------------
    # Reconciliation
    # ------------------------------------------------------------------

    def collect_reconciliation(self, shoal_ids: list[str] | None = None) -> dict[str, Any]:
        """Aggregate confirmation-list occupancy and archived ledger occupancy per shoal."""
        with self.store._lock:  # noqa: SLF001
            receipt_rows = self.store._conn.execute(  # noqa: SLF001
                "SELECT receipt_id, decision, confirmed_json, created_at_utc "
                "FROM visit_confirmations ORDER BY created_at_utc ASC, receipt_id ASC"
            ).fetchall()
            ledger_rows = self.store._conn.execute(  # noqa: SLF001
                "SELECT shoal_id, section_id, trail_id, receipt_id, occupancy_delta, created_at_utc "
                "FROM visit_occupancy_ledger ORDER BY ledger_id ASC"
            ).fetchall()
            quota_row = self.store._conn.execute(  # noqa: SLF001
                "SELECT v.version, v.payload_json FROM visit_quota_state s "
                "JOIN visit_quota_versions v ON v.version = s.active_version "
                "WHERE s.singleton_id = 1"
            ).fetchone()

        quota_payload = json.loads(str(quota_row["payload_json"])) if quota_row else {}
        quota_version = int(quota_row["version"]) if quota_row else 0

        confirmed_by_shoal: dict[str, int] = {}
        confirmed_by_receipt: dict[str, int] = {}
        receipt_count = 0
        for row in receipt_rows:
            receipt = json.loads(str(row["confirmed_json"]))
            receipt_count += 1
            total_for_receipt = 0
            for item in receipt.get("confirmed_items", []):
                sid = str(item.get("shoal_id") or "")
                if shoal_ids and sid not in shoal_ids:
                    continue
                occ = int(item.get("occupancy") or 1)
                confirmed_by_shoal[sid] = confirmed_by_shoal.get(sid, 0) + occ
                total_for_receipt += occ
            if not shoal_ids:
                confirmed_by_receipt[str(row["receipt_id"])] = total_for_receipt

        archived_by_shoal: dict[str, int] = {}
        archived_by_receipt: dict[str, int] = {}
        ledger_row_count = 0
        for row in ledger_rows:
            sid = str(row["shoal_id"])
            if shoal_ids and sid not in shoal_ids:
                continue
            delta = int(row["occupancy_delta"])
            archived_by_shoal[sid] = archived_by_shoal.get(sid, 0) + delta
            rid = str(row["receipt_id"])
            archived_by_receipt[rid] = archived_by_receipt.get(rid, 0) + delta
            ledger_row_count += 1

        all_shoals = set(confirmed_by_shoal) | set(archived_by_shoal)
        if quota_payload:
            all_shoals.update(str(s) for s in (quota_payload.get("quotas") or {}).keys())
        if shoal_ids:
            all_shoals.update(shoal_ids)

        shoals_report: list[dict[str, Any]] = []
        discrepancies: list[dict[str, Any]] = []
        for sid in sorted(all_shoals):
            confirmed_occ = int(confirmed_by_shoal.get(sid, 0))
            archived_occ = int(archived_by_shoal.get(sid, 0))
            quota = None
            if quota_payload:
                from .adjudicator import effective_quota_for

                quota = effective_quota_for(sid, quota_payload)
            matched = confirmed_occ == archived_occ
            entry = {
                "shoal_id": sid,
                "confirmed_list_occupancy": confirmed_occ,
                "archived_occupancy": archived_occ,
                "quota": quota,
                "remaining_quota": (quota - archived_occ) if quota is not None else None,
                "quota_version": quota_version,
                "matched": matched,
            }
            shoals_report.append(entry)
            if not matched:
                discrepancies.append(
                    {
                        "type": "OCCUPANCY_MISMATCH",
                        "shoal_id": sid,
                        "confirmed_list_occupancy": confirmed_occ,
                        "archived_occupancy": archived_occ,
                        "delta": confirmed_occ - archived_occ,
                    }
                )

        if not shoal_ids:
            for rid, confirmed_total in confirmed_by_receipt.items():
                archived_total = archived_by_receipt.get(rid, 0)
                if confirmed_total != archived_total:
                    discrepancies.append(
                        {
                            "type": "RECEIPT_LEDGER_MISMATCH",
                            "receipt_id": rid,
                            "confirmed_occupancy": confirmed_total,
                            "archived_occupancy": archived_total,
                            "delta": confirmed_total - archived_total,
                        }
                    )

        total_confirmed = sum(confirmed_by_shoal.values())
        total_archived = sum(archived_by_shoal.values())
        matched = not discrepancies and total_confirmed == total_archived
        return {
            "matched": matched,
            "total_confirmed_occupancy": total_confirmed,
            "total_archived_occupancy": total_archived,
            "receipt_count": receipt_count if not shoal_ids else sum(
                1 for r in receipt_rows
                if any(str(i.get("shoal_id")) in (shoal_ids or []) for i in json.loads(str(r["confirmed_json"])).get("confirmed_items", []))
            ),
            "ledger_row_count": ledger_row_count,
            "shoals": shoals_report,
            "discrepancies": discrepancies,
        }
