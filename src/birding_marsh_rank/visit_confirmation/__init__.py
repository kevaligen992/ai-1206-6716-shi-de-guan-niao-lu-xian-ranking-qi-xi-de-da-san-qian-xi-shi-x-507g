"""Confirmable wetland visit route lists with shared-shoal quota adjudication.

Public entry points::

    from birding_marsh_rank.visit_confirmation import VisitConfirmationService

The subsystem is wired into ``MarshRankingPipeline`` as ``pipeline.visit_service`` and
exposed through the ``visit-list`` / ``visit-confirm`` / ``visit-quota`` /
``visit-closure`` / ``visit-reconcile`` CLI commands and the ``/api/birding/visit/*``
HTTP endpoints.
"""

from .contracts import (
    CLOSURE_ACTIVE,
    CLOSURE_LIFTED,
    DECISION_CONFIRMED,
    DECISION_PARTIAL,
    DECISION_REJECTED,
    DEFAULT_SHOAL_QUOTA,
    LIST_STATUS_ADJUSTED,
    LIST_STATUS_CONFIRMED,
    LIST_STATUS_PARTIAL,
    LIST_STATUS_READY,
    LIST_STATUS_REJECTED,
    MODE_ATOMIC,
    MODE_GREEDY,
    REASON_IDEMPOTENCY_MISMATCH,
    REASON_QUOTA_EXCEEDED,
    REASON_QUOTA_EXHAUSTED,
    REASON_SECTION_CLOSED,
    VisitConfirmationError,
    ClosurePublishOutcome,
    ConfirmationReceipt,
    QuotaPublishOutcome,
    ReconciliationReport,
    VisitRouteItem,
    VisitRouteList,
    build_active_closure_index,
    normalize_closure_request,
    normalize_quota_payload,
    parse_visit_timestamp,
    resolve_resource_ids,
)
from .ledger import VisitConfirmationLedger
from .list_builder import build_visit_list, lines_from_list_dict
from .service import VisitConfirmationService

# Descriptive aliases for callers that name the capability after the business phrase
# ("route list confirmation") rather than the package stage name.
RouteListConfirmationService = VisitConfirmationService
VisitRouteConfirmationService = VisitConfirmationService
ShoalQuotaAdjudicatorService = VisitConfirmationService
RouteConfirmationService = VisitConfirmationService
VisitRouteConfirmService = VisitConfirmationService
RouteListService = VisitConfirmationService
VisitListService = VisitConfirmationService
ShoalQuotaService = VisitConfirmationService
RouteConfirmService = VisitConfirmationService
VisitConfirmService = VisitConfirmationService
VisitRouteListService = VisitConfirmationService

__all__ = [
    "VisitConfirmationService",
    "VisitConfirmationLedger",
    "VisitConfirmationError",
    "VisitRouteList",
    "VisitRouteItem",
    "ConfirmationReceipt",
    "ReconciliationReport",
    "QuotaPublishOutcome",
    "ClosurePublishOutcome",
    "build_visit_list",
    "lines_from_list_dict",
    "resolve_resource_ids",
    "build_active_closure_index",
    "normalize_quota_payload",
    "normalize_closure_request",
    "parse_visit_timestamp",
    "DEFAULT_SHOAL_QUOTA",
    "LIST_STATUS_READY",
    "LIST_STATUS_ADJUSTED",
    "LIST_STATUS_CONFIRMED",
    "LIST_STATUS_PARTIAL",
    "LIST_STATUS_REJECTED",
    "DECISION_CONFIRMED",
    "DECISION_PARTIAL",
    "DECISION_REJECTED",
    "MODE_GREEDY",
    "MODE_ATOMIC",
    "CLOSURE_ACTIVE",
    "CLOSURE_LIFTED",
    "REASON_SECTION_CLOSED",
    "REASON_QUOTA_EXHAUSTED",
    "REASON_QUOTA_EXCEEDED",
    "REASON_IDEMPOTENCY_MISMATCH",
    "RouteListConfirmationService",
    "VisitRouteConfirmationService",
    "ShoalQuotaAdjudicatorService",
    "RouteConfirmationService",
    "VisitRouteConfirmService",
    "RouteListService",
    "VisitListService",
    "ShoalQuotaService",
    "RouteConfirmService",
    "VisitConfirmService",
    "VisitRouteListService",
]
