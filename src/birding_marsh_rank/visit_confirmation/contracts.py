"""Contracts for confirmable wetland visit route lists and shoal occupancy adjudication.

The subsystem turns the existing fine-ranked slate into a *confirmable visit route
list*. Diversified routes may still converge on one shared shoal (``shoal_id``), so
confirmation adjudicates occupancy against the *currently effective* per-shoal quota
inside a single ``BEGIN IMMEDIATE`` transaction. Retried confirmation requests are
deduplicated by idempotency key, conservation-section closures remove blocked sections
from pending lists, and the occupancy ledger is reconciled against confirmation lists.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from birding_marsh_rank.core.marsh_wal_store import canonical_config_hash, utc_now_iso

# ---------------------------------------------------------------------------
# Status / reason vocabulary (stable contract surface for HTTP and CLI callers)
# ---------------------------------------------------------------------------

LIST_STATUS_READY = "READY_FOR_CONFIRMATION"
LIST_STATUS_ADJUSTED = "ADJUSTED_BY_CLOSURE"
LIST_STATUS_CONFIRMED = "CONFIRMED"
LIST_STATUS_PARTIAL = "PARTIALLY_CONFIRMED"
LIST_STATUS_REJECTED = "REJECTED"

DECISION_CONFIRMED = "CONFIRMED"
DECISION_PARTIAL = "PARTIALLY_CONFIRMED"
DECISION_REJECTED = "REJECTED"

MODE_GREEDY = "greedy"
MODE_ATOMIC = "atomic"

CLOSURE_ACTIVE = "ACTIVE"
CLOSURE_LIFTED = "LIFTED"

REASON_SECTION_CLOSED = "SECTION_CLOSED"
REASON_QUOTA_EXHAUSTED = "QUOTA_REMAINING_EXHAUSTED"
REASON_QUOTA_EXCEEDED = "SHOAL_QUOTA_EXCEEDED"
REASON_IDEMPOTENCY_MISMATCH = "IDEMPOTENCY_KEY_MISMATCH"
REASON_LIST_NOT_FOUND = "VISIT_LIST_NOT_FOUND"

DEFAULT_SHOAL_QUOTA = 10


class VisitConfirmationError(ValueError):
    """Structured domain error for visit-list confirmation and quota adjudication."""

    def __init__(self, code: str, message: str, http_status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status


# ---------------------------------------------------------------------------
# Time helpers (strict ISO-8601 with explicit offset, UTC canonical output)
# ---------------------------------------------------------------------------


def parse_visit_timestamp(raw_value: Any, field_name: str) -> tuple[datetime, str]:
    """Parse an ISO timestamp requiring an explicit offset and normalize to UTC Z."""
    if not isinstance(raw_value, str) or not raw_value.strip():
        raise VisitConfirmationError("INVALID_TIMESTAMP", f"Missing timestamp for {field_name}")
    cleaned = raw_value.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError as exc:
        raise VisitConfirmationError(
            "INVALID_TIMESTAMP", f"Malformed ISO timestamp for {field_name}: {raw_value}"
        ) from exc
    if dt.tzinfo is None:
        raise VisitConfirmationError(
            "NAIVE_TIMESTAMP", f"Timestamp for {field_name} must declare timezone offset"
        )
    utc_dt = dt.astimezone(timezone.utc)
    return utc_dt, utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_optional_timestamp(raw_value: Any, field_name: str) -> tuple[datetime | None, str]:
    """Parse an optional timestamp; empty/None yields (None, '')."""
    if raw_value is None or (isinstance(raw_value, str) and not raw_value.strip()):
        return None, ""
    return parse_visit_timestamp(raw_value, field_name)


def new_receipt_id() -> str:
    return f"rcpt-{uuid.uuid4().hex[:16]}"


def new_closure_id() -> str:
    return f"clo-{uuid.uuid4().hex[:12]}"


def new_list_id(request_id: str, config_hash: str, observation_utc: str, trail_ids: tuple[str, ...]) -> str:
    digest = canonical_config_hash(
        {"request_id": request_id, "config_hash": config_hash,
         "observation_utc": observation_utc, "trail_ids": list(trail_ids)}
    )[:16]
    return f"vlst-{digest}"


# ---------------------------------------------------------------------------
# Resource resolution: shared shoal vs conservation section
# ---------------------------------------------------------------------------

SHOAL_ID_KEYS = ("shoal_id", "shoal", "shoal_ref", "mudflat_shoal_id", "flat_id", "shoal_resource_id")
SECTION_ID_KEYS = (
    "section_id",
    "conservation_section_id",
    "protect_section_id",
    "reserve_section_id",
    "sector_id",
    "zone_id",
)


def first_present(mapping: dict[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        value = mapping.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def resolve_resource_ids(
    trail_like: dict[str, Any],
    raw_trail: dict[str, Any] | None = None,
    quota_payload: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Resolve ``(shoal_id, section_id)`` for one ranked route.

    Explicit ``shoal_id`` / ``section_id`` fields on the original request trail win;
    the ranked slate only carries ``zone_id``, which is used as the section fallback.
    Otherwise the quota set may provide a ``shoal_group_map`` (zone/section -> shared
    shoal); the section defaults to the route ``zone_id`` so the shipped estuary sample
    already groups its three ``outer-mudflat-sector`` routes onto one shoal.
    """
    merged: dict[str, Any] = {}
    # Ranked trail first, raw request trail second so explicit raw fields take precedence.
    for source in (trail_like, raw_trail):
        if isinstance(source, dict):
            for key, value in source.items():
                if value is not None and str(value).strip():
                    merged[key] = value

    shoal_id = first_present(merged, SHOAL_ID_KEYS)
    section_id = first_present(merged, SECTION_ID_KEYS)

    quota_payload = quota_payload or {}
    group_map = quota_payload.get("shoal_group_map") or quota_payload.get("shoal_zone_map") or {}
    if not isinstance(group_map, dict):
        group_map = {}

    if not section_id:
        section_id = "default-wetland-section"
    if not shoal_id:
        mapped = group_map.get(section_id)
        shoal_id = str(mapped).strip() if mapped else section_id
    return shoal_id, section_id


def build_active_closure_index(
    closures: list[dict[str, Any]],
    as_of_utc: str,
) -> dict[str, dict[str, Any]]:
    """Return ``section_id -> active closure`` for closures covering ``as_of_utc``."""
    as_of_dt, _ = parse_visit_timestamp(as_of_utc, "as_of_utc")
    active: dict[str, dict[str, Any]] = {}
    for closure in closures:
        if str(closure.get("status", CLOSURE_ACTIVE)).upper() == CLOSURE_LIFTED:
            continue
        section_id = str(closure.get("section_id") or "").strip()
        if not section_id:
            continue
        try:
            start_dt, _ = parse_visit_timestamp(
                closure.get("closed_from_utc") or closure.get("created_at_utc"),
                f"closure:{closure.get('closure_id')}.closed_from_utc",
            )
        except VisitConfirmationError:
            continue
        reopen_raw = closure.get("reopen_at_utc")
        end_dt: datetime | None = None
        if reopen_raw:
            try:
                end_dt, _ = parse_visit_timestamp(reopen_raw, f"closure:{closure.get('closure_id')}.reopen_at_utc")
            except VisitConfirmationError:
                end_dt = None
        if start_dt <= as_of_dt and (end_dt is None or as_of_dt < end_dt):
            # Half-open coverage [closed_from, reopen_at); later notices win per section.
            active[section_id] = closure
    return active


# ---------------------------------------------------------------------------
# Domain dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VisitRouteItem:
    """One confirmable route line inside a visit route list."""

    item_id: str
    order: int
    trail_id: str
    trail_name: str
    shoal_id: str
    section_id: str
    habitat_type: str = ""
    primary_guild: str = ""
    final_rank: int | None = None
    final_score: float | None = None
    occupancy: int = 1
    source: str = "rank_slate"
    block_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "order": self.order,
            "trail_id": self.trail_id,
            "trail_name": self.trail_name,
            "shoal_id": self.shoal_id,
            "section_id": self.section_id,
            "habitat_type": self.habitat_type,
            "primary_guild": self.primary_guild,
            "final_rank": self.final_rank,
            "final_score": self.final_score,
            "occupancy": self.occupancy,
            "source": self.source,
            "block_reason": self.block_reason,
        }


@dataclass(frozen=True)
class VisitRouteList:
    """A ranking-slate-derived route checklist that visitors can confirm."""

    list_id: str
    request_id: str
    birder_id: str
    source_slate_id: str
    config_hash: str
    policy_version: int
    observation_utc: str
    generated_at_utc: str
    status: str
    items: tuple[VisitRouteItem, ...] = field(default_factory=tuple)
    excluded_items: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    shoal_projection: dict[str, dict[str, Any]] = field(default_factory=dict)
    active_closure_ids: tuple[str, ...] = field(default_factory=tuple)
    storage_mode: str = "SQLITE_WAL"
    export_status: str = "SKIPPED"
    export_path: str = ""
    last_receipt_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "list_id": self.list_id,
            "request_id": self.request_id,
            "birder_id": self.birder_id,
            "source_slate_id": self.source_slate_id,
            "config_hash": self.config_hash,
            "policy_version": self.policy_version,
            "observation_utc": self.observation_utc,
            "generated_at_utc": self.generated_at_utc,
            "status": self.status,
            "item_count": len(self.items),
            "items": [item.to_dict() for item in self.items],
            "excluded_items": [dict(item) for item in self.excluded_items],
            "shoal_projection": {k: dict(v) for k, v in self.shoal_projection.items()},
            "active_closure_ids": list(self.active_closure_ids),
            "storage_mode": self.storage_mode,
            "export_status": self.export_status,
            "export_path": self.export_path,
            "last_receipt_id": self.last_receipt_id,
        }


@dataclass(frozen=True)
class ConfirmationReceipt:
    """Idempotent adjudication receipt for one confirmation request."""

    receipt_id: str
    idempotency_key: str
    request_id: str
    birder_id: str
    list_id: str
    mode: str
    decision: str
    status: str
    quota_version: int
    quota_config_hash: str
    created_at_utc: str
    confirmed_items: tuple[dict[str, Any], ...]
    rejected_items: tuple[dict[str, Any], ...]
    shoal_quota_snapshot: dict[str, dict[str, Any]]
    replayed: bool = False
    request_hash: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "idempotency_key": self.idempotency_key,
            "request_id": self.request_id,
            "birder_id": self.birder_id,
            "list_id": self.list_id,
            "mode": self.mode,
            "decision": self.decision,
            "status": self.status,
            "replayed": self.replayed,
            "quota_version": self.quota_version,
            "quota_config_hash": self.quota_config_hash,
            "created_at_utc": self.created_at_utc,
            "confirmed_count": len(self.confirmed_items),
            "rejected_count": len(self.rejected_items),
            "confirmed_items": [dict(item) for item in self.confirmed_items],
            "rejected_items": [dict(item) for item in self.rejected_items],
            "shoal_quota_snapshot": {k: dict(v) for k, v in self.shoal_quota_snapshot.items()},
            "request_hash": self.request_hash,
        }


@dataclass(frozen=True)
class ReconciliationReport:
    """Cross-check of confirmation lists against archived occupancy ledger."""

    as_of_utc: str
    storage_mode: str
    matched: bool
    total_confirmed_occupancy: int
    total_archived_occupancy: int
    receipt_count: int
    ledger_row_count: int
    shoals: tuple[dict[str, Any], ...]
    discrepancies: tuple[dict[str, Any], ...]
    active_closure_ids: tuple[str, ...] = field(default_factory=tuple)
    export_status: str = "SKIPPED"
    export_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of_utc": self.as_of_utc,
            "storage_mode": self.storage_mode,
            "matched": self.matched,
            "total_confirmed_occupancy": self.total_confirmed_occupancy,
            "total_archived_occupancy": self.total_archived_occupancy,
            "receipt_count": self.receipt_count,
            "ledger_row_count": self.ledger_row_count,
            "shoals": [dict(s) for s in self.shoals],
            "discrepancies": [dict(d) for d in self.discrepancies],
            "active_closure_ids": list(self.active_closure_ids),
            "export_status": self.export_status,
            "export_path": self.export_path,
        }


@dataclass(frozen=True)
class QuotaPublishOutcome:
    """Result of publishing an effective per-shoal quota version."""

    version: int
    quota_set_id: str
    config_hash: str
    payload: dict[str, Any]
    expected_version: int | None
    storage_mode: str
    actor: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_quota": {
                "version": self.version,
                "quota_set_id": self.quota_set_id,
                "config_hash": self.config_hash,
                "payload": dict(self.payload),
                "expected_version": self.expected_version,
                "actor": self.actor,
                "reason": self.reason,
                "storage_mode": self.storage_mode,
            }
        }


@dataclass(frozen=True)
class ClosurePublishOutcome:
    """Result of publishing conservation-section closures and sanitizing pending lists."""

    closures: tuple[dict[str, Any], ...]
    sanitized_list_ids: tuple[str, ...]
    removed_item_count: int
    storage_mode: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "closures": [dict(c) for c in self.closures],
            "sanitized_list_ids": list(self.sanitized_list_ids),
            "removed_item_count": self.removed_item_count,
            "storage_mode": self.storage_mode,
        }


# ---------------------------------------------------------------------------
# Payload normalization
# ---------------------------------------------------------------------------


def normalize_quota_payload(body: dict[str, Any]) -> dict[str, Any]:
    """Validate and canonicalize a shoal quota publish request.

    Accepted shapes::

        {"expected_version": 1, "quotas": {"shoal-a": 4}, "default_quota": 8}
        {"expected_version": 1, "quota_set": {"quota_set_id": "...", "quotas": {...}}}
        {"expected_version": 1, "quota_rows": [{"shoal_id": "a", "quota": 3}]}
    """
    if not isinstance(body, dict):
        raise VisitConfirmationError("INVALID_QUOTA_PAYLOAD", "Quota publish body must be an object")

    nested = body.get("quota_set")
    source: dict[str, Any] = nested if isinstance(nested, dict) else body

    raw_quotas = source.get("quotas")
    if raw_quotas is None and isinstance(source.get("quota_rows"), list):
        raw_quotas = {}
        for row in source["quota_rows"]:
            if not isinstance(row, dict):
                raise VisitConfirmationError("INVALID_QUOTA_ROW", "Each quota row must be an object")
            sid = str(row.get("shoal_id") or row.get("shoal") or "").strip()
            if not sid:
                raise VisitConfirmationError("MISSING_SHOAL_ID", "Quota row requires shoal_id")
            raw_quotas[sid] = row.get("quota", row.get("capacity", 0))
    if raw_quotas is None:
        raw_quotas = body.get("quotas")
    if not isinstance(raw_quotas, dict) or not raw_quotas:
        raise VisitConfirmationError(
            "MISSING_SHOAL_QUOTAS",
            "Quota payload requires a non-empty 'quotas' object (or quota_rows)",
        )

    quotas: dict[str, int] = {}
    for raw_sid, raw_value in raw_quotas.items():
        sid = str(raw_sid).strip()
        if not sid:
            raise VisitConfirmationError("MISSING_SHOAL_ID", "Quota keys must be non-empty shoal ids")
        try:
            quota = int(raw_value)
        except (TypeError, ValueError) as exc:
            raise VisitConfirmationError(
                "INVALID_SHOAL_QUOTA", f"Quota for shoal {sid} must be an integer, got {raw_value!r}"
            ) from exc
        if isinstance(raw_value, bool) or quota < 0:
            raise VisitConfirmationError(
                "INVALID_SHOAL_QUOTA", f"Quota for shoal {sid} must be a non-negative integer"
            )
        quotas[sid] = quota

    default_raw = source.get("default_quota", body.get("default_quota", DEFAULT_SHOAL_QUOTA))
    try:
        default_quota = int(default_raw)
    except (TypeError, ValueError) as exc:
        raise VisitConfirmationError("INVALID_DEFAULT_QUOTA", "default_quota must be an integer") from exc
    if isinstance(default_raw, bool) or default_quota < 0:
        raise VisitConfirmationError("INVALID_DEFAULT_QUOTA", "default_quota must be non-negative")

    group_map = source.get("shoal_group_map") or body.get("shoal_group_map") or {}
    if not isinstance(group_map, dict):
        raise VisitConfirmationError("INVALID_SHOAL_GROUP_MAP", "shoal_group_map must be an object")
    group_map = {str(k).strip(): str(v).strip() for k, v in group_map.items() if str(k).strip()}

    quota_set_id = str(
        source.get("quota_set_id")
        or body.get("quota_set_id")
        or "estuary-shoal-visit-quota"
    ).strip()
    effective_from = str(source.get("effective_from_utc") or body.get("effective_from_utc") or "").strip()
    if effective_from:
        _, effective_from = parse_visit_timestamp(effective_from, "effective_from_utc")

    payload: dict[str, Any] = {
        "quota_set_id": quota_set_id,
        "quotas": quotas,
        "default_quota": default_quota,
    }
    if group_map:
        payload["shoal_group_map"] = group_map
    if effective_from:
        payload["effective_from_utc"] = effective_from
    return payload


def extract_expected_version(body: dict[str, Any]) -> int | None:
    raw = body.get("expected_version")
    if raw is None:
        nested = body.get("quota_set")
        if isinstance(nested, dict):
            raw = nested.get("expected_version")
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError) as exc:
        raise VisitConfirmationError("INVALID_EXPECTED_VERSION", "expected_version must be integer") from exc


def normalize_closure_spec(body: dict[str, Any], index: int = 0) -> dict[str, Any]:
    """Normalize one closure notice from a publish request."""
    if not isinstance(body, dict):
        raise VisitConfirmationError("INVALID_CLOSURE_PAYLOAD", "Closure notice must be an object")
    section_id = str(
        body.get("section_id")
        or body.get("conservation_section_id")
        or body.get("zone_id")
        or body.get("sector_id")
        or ""
    ).strip()
    if not section_id:
        raise VisitConfirmationError("MISSING_SECTION_ID", f"Closure[{index}] requires section_id")

    closure_id = str(body.get("closure_id") or body.get("id") or "").strip() or new_closure_id()
    reason = str(body.get("reason") or body.get("notice") or "保育区段临时封闭").strip()
    status_raw = str(body.get("status") or CLOSURE_ACTIVE).strip().upper()
    if status_raw in ("CLOSED", "ACTIVE", "OPEN_CLOSURE"):
        status = CLOSURE_ACTIVE
    elif status_raw in ("LIFTED", "REOPENED", "OPEN"):
        status = CLOSURE_LIFTED
    else:
        raise VisitConfirmationError("INVALID_CLOSURE_STATUS", f"Unknown closure status: {status_raw}")

    closed_from_raw = body.get("closed_from_utc") or body.get("effective_from_utc") or body.get("closed_at_utc")
    if closed_from_raw:
        closed_from_dt, closed_from_utc = parse_visit_timestamp(closed_from_raw, "closed_from_utc")
    else:
        closed_from_utc = utc_now_iso()
        closed_from_dt, _ = parse_visit_timestamp(closed_from_utc, "closed_from_utc")

    reopen_raw = body.get("reopen_at_utc") or body.get("reopened_at_utc") or body.get("valid_to_utc")
    reopen_at_utc = ""
    if reopen_raw:
        _, reopen_at_utc = parse_visit_timestamp(reopen_raw, "reopen_at_utc")
        reopen_dt, _ = parse_visit_timestamp(reopen_at_utc, "reopen_at_utc")
        if reopen_dt <= closed_from_dt:
            raise VisitConfirmationError(
                "INVALID_CLOSURE_WINDOW",
                "reopen_at_utc must be strictly after closed_from_utc",
            )

    return {
        "closure_id": closure_id,
        "section_id": section_id,
        "reason": reason,
        "closed_from_utc": closed_from_utc,
        "reopen_at_utc": reopen_at_utc or None,
        "status": status,
        "actor": str(body.get("actor") or "conservation-operator").strip(),
        "created_at_utc": body.get("created_at_utc") or utc_now_iso(),
        "raw": dict(body),
    }


def normalize_closure_request(body: dict[str, Any]) -> list[dict[str, Any]]:
    """Accept a single closure, ``{"closures": [...]}``, or a bare list."""
    if isinstance(body, list):
        return [normalize_closure_spec(item, idx) for idx, item in enumerate(body)]
    if not isinstance(body, dict):
        raise VisitConfirmationError("INVALID_CLOSURE_PAYLOAD", "Closure publish body must be an object or list")
    raw_closures = body.get("closures")
    if isinstance(raw_closures, list):
        specs = [normalize_closure_spec(item, idx) for idx, item in enumerate(raw_closures)]
        actor = str(body.get("actor") or "").strip()
        if actor:
            for spec in specs:
                spec["actor"] = actor
        return specs
    return [normalize_closure_spec(body, 0)]
