"""Pure per-shoal quota adjudication for concurrent visit confirmations.

The adjudicator never touches SQLite: the ledger opens ``BEGIN IMMEDIATE``, loads the
effective quota, active closures and committed occupancy, then calls into here so the
allocation rules are trivially testable and the transaction boundary stays explicit.

Two modes are supported:

* ``greedy`` (default): lines are admitted in list/rank order while the shoal still has
  remaining quota; admitted lines occupy slots, blocked/overflow lines are returned with
  structured reasons. This is the "system decides which list entries can still be
  honored" behavior and always keeps new occupancy within remaining quota.
* ``atomic``: the whole request is accepted only when every line passes closure and quota
  checks; otherwise zero occupancy is committed and the request is rejected.
"""

from __future__ import annotations

from typing import Any

from .contracts import (
    DECISION_CONFIRMED,
    DECISION_PARTIAL,
    DECISION_REJECTED,
    MODE_ATOMIC,
    REASON_QUOTA_EXCEEDED,
    REASON_QUOTA_EXHAUSTED,
    REASON_SECTION_CLOSED,
)


def effective_quota_for(shoal_id: str, quota_payload: dict[str, Any]) -> int:
    quotas = quota_payload.get("quotas") or {}
    if shoal_id in quotas:
        return int(quotas[shoal_id])
    return int(quota_payload.get("default_quota", 10))


def _snapshot(
    touched: set[str],
    quota_payload: dict[str, Any],
    used: dict[str, int],
) -> dict[str, dict[str, int]]:
    snapshot: dict[str, dict[str, int]] = {}
    for shoal_id in sorted(touched):
        quota = effective_quota_for(shoal_id, quota_payload)
        committed = int(used.get(shoal_id, 0))
        snapshot[shoal_id] = {
            "quota": quota,
            "committed_occupancy": committed,
            "remaining_quota": quota - committed,
        }
    return snapshot


def adjudicate_greedy(
    lines: list[dict[str, Any]],
    quota_payload: dict[str, Any],
    used: dict[str, int],
    closure_index: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, dict[str, int]]]:
    """Admit lines in order against live remaining quota; mutate ``used`` for admits."""
    confirmed: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    touched: set[str] = set()

    for line in lines:
        shoal_id = str(line["shoal_id"])
        section_id = str(line["section_id"])
        occupancy = max(1, int(line.get("occupancy") or 1))
        touched.add(shoal_id)
        quota = effective_quota_for(shoal_id, quota_payload)
        committed_before = int(used.get(shoal_id, 0))
        remaining_before = quota - committed_before

        closure = closure_index.get(section_id)
        if closure is not None:
            rejected.append(
                _rejected_line(
                    line,
                    REASON_SECTION_CLOSED,
                    remaining_before,
                    closure_id=str(closure.get("closure_id") or ""),
                    closure_reason=str(closure.get("reason") or ""),
                )
            )
            continue

        if occupancy > remaining_before:
            rejected.append(
                _rejected_line(
                    line,
                    REASON_QUOTA_EXHAUSTED,
                    remaining_before,
                    required_occupancy=occupancy,
                    quota=quota,
                )
            )
            continue

        used[shoal_id] = committed_before + occupancy
        confirmed.append(
            _confirmed_line(
                line,
                occupancy,
                remaining_before=remaining_before,
                remaining_after=quota - used[shoal_id],
                quota=quota,
            )
        )

    snapshot = _snapshot(touched, quota_payload, used)
    return confirmed, rejected, snapshot


def adjudicate_atomic(
    lines: list[dict[str, Any]],
    quota_payload: dict[str, Any],
    used: dict[str, int],
    closure_index: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, dict[str, int]]]:
    """All-or-nothing request adjudication with per-shoal demand aggregation."""
    touched = {str(line["shoal_id"]) for line in lines}

    # Closure veto applies to the whole request first.
    closure_blocks: dict[int, dict[str, Any]] = {}
    for idx, line in enumerate(lines):
        closure = closure_index.get(str(line["section_id"]))
        if closure is not None:
            closure_blocks[idx] = closure

    demand: dict[str, int] = {}
    for line in lines:
        sid = str(line["shoal_id"])
        demand[sid] = demand.get(sid, 0) + max(1, int(line.get("occupancy") or 1))

    quota_shortfalls: dict[str, dict[str, int]] = {}
    for shoal_id, required in demand.items():
        quota = effective_quota_for(shoal_id, quota_payload)
        remaining = quota - int(used.get(shoal_id, 0))
        if required > remaining:
            quota_shortfalls[shoal_id] = {
                "quota": quota,
                "remaining_quota": remaining,
                "required_occupancy": required,
            }

    if closure_blocks or quota_shortfalls:
        rejected: list[dict[str, Any]] = []
        for idx, line in enumerate(lines):
            shoal_id = str(line["shoal_id"])
            occupancy = max(1, int(line.get("occupancy") or 1))
            quota = effective_quota_for(shoal_id, quota_payload)
            remaining_before = quota - int(used.get(shoal_id, 0))
            closure = closure_blocks.get(idx)
            if closure is not None:
                rejected.append(
                    _rejected_line(
                        line,
                        REASON_SECTION_CLOSED,
                        remaining_before,
                        required_occupancy=occupancy,
                        closure_id=str(closure.get("closure_id") or ""),
                        closure_reason=str(closure.get("reason") or ""),
                    )
                )
            else:
                shortfall = quota_shortfalls.get(shoal_id)
                rejected.append(
                    _rejected_line(
                        line,
                        REASON_QUOTA_EXCEEDED if shortfall else REASON_QUOTA_EXHAUSTED,
                        remaining_before,
                        required_occupancy=occupancy,
                        quota=quota,
                        shoal_demand=demand.get(shoal_id, occupancy),
                    )
                )
        snapshot = _snapshot(touched, quota_payload, used)
        return [], rejected, snapshot

    confirmed: list[dict[str, Any]] = []
    for line in lines:
        shoal_id = str(line["shoal_id"])
        occupancy = max(1, int(line.get("occupancy") or 1))
        quota = effective_quota_for(shoal_id, quota_payload)
        remaining_before = quota - int(used.get(shoal_id, 0))
        used[shoal_id] = int(used.get(shoal_id, 0)) + occupancy
        confirmed.append(
            _confirmed_line(
                line,
                occupancy,
                remaining_before=remaining_before,
                remaining_after=quota - used[shoal_id],
                quota=quota,
            )
        )
    snapshot = _snapshot(touched, quota_payload, used)
    return confirmed, [], snapshot


def adjudicate(
    lines: list[dict[str, Any]],
    quota_payload: dict[str, Any],
    used: dict[str, int],
    closure_index: dict[str, dict[str, Any]],
    mode: str = "greedy",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, dict[str, int]]]:
    """Dispatch to the selected adjudication mode."""
    if mode == MODE_ATOMIC:
        return adjudicate_atomic(lines, quota_payload, used, closure_index)
    return adjudicate_greedy(lines, quota_payload, used, closure_index)


def decide(confirmed_count: int, requested_count: int) -> str:
    if confirmed_count == 0:
        return DECISION_REJECTED
    if confirmed_count >= requested_count:
        return DECISION_CONFIRMED
    return DECISION_PARTIAL


def _line_identity(line: dict[str, Any]) -> dict[str, Any]:
    return {
        "order": int(line.get("order") or 0),
        "item_id": str(line.get("item_id") or ""),
        "trail_id": str(line.get("trail_id") or ""),
        "trail_name": str(line.get("trail_name") or ""),
        "shoal_id": str(line.get("shoal_id") or ""),
        "section_id": str(line.get("section_id") or ""),
        "habitat_type": str(line.get("habitat_type") or ""),
        "primary_guild": str(line.get("primary_guild") or ""),
        "final_rank": line.get("final_rank"),
        "source": str(line.get("source") or ""),
    }


def _confirmed_line(
    line: dict[str, Any],
    occupancy: int,
    *,
    remaining_before: int,
    remaining_after: int,
    quota: int,
) -> dict[str, Any]:
    payload = _line_identity(line)
    payload.update(
        {
            "admitted": True,
            "occupancy": occupancy,
            "quota": quota,
            "remaining_quota_before": remaining_before,
            "remaining_quota_after": remaining_after,
        }
    )
    return payload


def _rejected_line(
    line: dict[str, Any],
    reason_code: str,
    remaining_before: int,
    *,
    required_occupancy: int | None = None,
    quota: int | None = None,
    closure_id: str = "",
    closure_reason: str = "",
    shoal_demand: int | None = None,
) -> dict[str, Any]:
    payload = _line_identity(line)
    payload.update(
        {
            "admitted": False,
            "reason_code": reason_code,
            "remaining_quota": remaining_before,
        }
    )
    if required_occupancy is not None:
        payload["required_occupancy"] = required_occupancy
    if quota is not None:
        payload["quota"] = quota
    if closure_id:
        payload["closure_id"] = closure_id
    if closure_reason:
        payload["closure_reason"] = closure_reason
    if shoal_demand is not None:
        payload["shoal_demand"] = shoal_demand
    return payload
