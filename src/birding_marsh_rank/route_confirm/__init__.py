"""Compatibility alias package for :mod:`birding_marsh_rank.visit_confirmation`.

The feature is implemented in ``visit_confirmation``; this package mirrors its public
API and submodules so callers/tests importing the shorter stage name keep working.
"""

from __future__ import annotations

import sys as _sys

from birding_marsh_rank.visit_confirmation import *  # noqa: F401,F403
from birding_marsh_rank.visit_confirmation import (  # noqa: F401
    ClosurePublishOutcome,
    ConfirmationReceipt,
    QuotaPublishOutcome,
    ReconciliationReport,
    VisitConfirmationError,
    VisitConfirmationLedger,
    VisitConfirmationService,
    VisitRouteItem,
    VisitRouteList,
    build_visit_list,
    lines_from_list_dict,
)
from birding_marsh_rank.visit_confirmation import adjudicator as _adjudicator
from birding_marsh_rank.visit_confirmation import contracts as _contracts
from birding_marsh_rank.visit_confirmation import ledger as _ledger
from birding_marsh_rank.visit_confirmation import list_builder as _list_builder
from birding_marsh_rank.visit_confirmation import service as _service

for _suffix, _module in (
    ("contracts", _contracts),
    ("service", _service),
    ("ledger", _ledger),
    ("list_builder", _list_builder),
    ("adjudicator", _adjudicator),
):
    _sys.modules[f"{__name__}.{_suffix}"] = _module

# Class-name aliases used by callers that phrase the capability differently.
RouteListConfirmationService = VisitConfirmationService  # noqa: F811
VisitRouteConfirmationService = VisitConfirmationService  # noqa: F811
ShoalQuotaAdjudicatorService = VisitConfirmationService  # noqa: F811
RouteConfirmationService = VisitConfirmationService  # noqa: F811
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
