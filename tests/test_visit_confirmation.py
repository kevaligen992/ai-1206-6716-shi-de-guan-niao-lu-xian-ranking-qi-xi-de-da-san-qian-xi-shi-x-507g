"""Tests for the confirmable visit route list and shared-shoal quota adjudication subsystem.

Covers the task invariants:
* the existing fine-ranking entry produces a confirmable route list;
* diversified high-score routes can share one shoal and are grouped;
* tightened effective quota + concurrent confirmations never over-commit;
* retries with a lost receipt dedupe by idempotency key without double occupancy;
* conservation-section closures remove blocked sections from pending lists/confirmations;
* confirmation lists reconcile against the archived occupancy ledger;
* HTTP and CLI entry points expose the same behavior.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import http.client
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from birding_marsh_rank.core import MarshWalStore
from birding_marsh_rank.cli import MarshRankingPipeline
from birding_marsh_rank.server import create_http_server
from birding_marsh_rank.visit_confirmation import (
    VisitConfirmationError,
    VisitConfirmationService,
)
from birding_marsh_rank.visit_confirmation.contracts import (
    DECISION_CONFIRMED,
    DECISION_PARTIAL,
    DECISION_REJECTED,
    REASON_SECTION_CLOSED,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
NORMAL_REQUEST = PROJECT_ROOT / "sample_data" / "estuary_trails_normal.json"
SHARED_SHOAL_REQUEST = PROJECT_ROOT / "sample_data" / "visit_shared_shoal_request.json"
QUOTA_PATCH = PROJECT_ROOT / "sample_data" / "visit_quota_patch.json"
CLOSURE_NOTICE = PROJECT_ROOT / "sample_data" / "visit_closure_notice.json"
CONFIRM_EXAMPLE = PROJECT_ROOT / "sample_data" / "visit_confirmation_example.json"


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


class VisitConfirmationServiceTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "visit.sqlite3"
        self.export_dir = Path(self.tmp_dir.name) / "exports"
        self.store = MarshWalStore(self.db_path)
        self.svc = VisitConfirmationService(self.store, export_dir=self.export_dir)

    def tearDown(self) -> None:
        self.store.close()
        self.tmp_dir.cleanup()

    def inline_confirm(self, key: str, shoal: str, trail: str, *, section: str | None = None,
                       occupancy: int = 1, **extra) -> dict:
        body = {
            "idempotency_key": key,
            "request_id": f"req-{key}",
            "birder_id": "birder-test",
            "items": [{
                "trail_id": trail,
                "trail_name": trail,
                "shoal_id": shoal,
                "section_id": section or shoal,
                "occupancy": occupancy,
            }],
        }
        body.update(extra)
        return self.svc.confirm(body).to_dict()


class TestVisitListFromRankEntry(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "pipeline.sqlite3"
        self.export_dir = Path(self.tmp_dir.name) / "exports"
        self.pipeline = MarshRankingPipeline(db_path=self.db_path, export_dir=self.export_dir)

    def tearDown(self) -> None:
        self.pipeline.close()
        self.tmp_dir.cleanup()

    def test_rank_entry_emits_confirmable_list_with_shared_shoal_grouping(self) -> None:
        payload = load_json(NORMAL_REQUEST)
        visit_list = self.pipeline.create_visit_list(payload)

        self.assertEqual(visit_list["status"], "READY_FOR_CONFIRMATION")
        self.assertEqual(visit_list["request_id"], payload["request_id"])
        self.assertTrue(visit_list["list_id"].startswith("vlst-"))
        self.assertEqual(visit_list["item_count"], 6)
        self.assertEqual(len(visit_list["items"]), 6)
        # The three outer-mudflat-sector routes survive diversity mixing yet share one shoal.
        outer = visit_list["shoal_projection"]["outer-mudflat-sector"]
        self.assertEqual(outer["item_count"], 3)
        self.assertEqual(outer["occupancy"], 3)
        self.assertSetEqual(
            set(outer["trail_ids"]),
            {"trail-outer-sandspit-01", "trail-west-siltbank-06", "trail-east-salicornia-03"},
        )
        # The list is persisted and readable through the service.
        stored = self.pipeline.get_visit_list(visit_list["list_id"])
        self.assertIsNotNone(stored)
        self.assertEqual(stored["list_id"], visit_list["list_id"])

        # Regenerating from the same rank result yields the same deterministic list id.
        rank_result = self.pipeline.rank_single(payload)
        again = self.pipeline.build_visit_list_from_rank(rank_result, payload)
        self.assertEqual(again["list_id"], visit_list["list_id"])

    def test_explicit_shoal_and_section_fields_are_honored(self) -> None:
        payload = load_json(SHARED_SHOAL_REQUEST)
        visit_list = self.pipeline.create_visit_list(payload)
        east = [i for i in visit_list["items"] if i["shoal_id"] == "shoal-east-tidal-flat"]
        self.assertGreaterEqual(len(east), 2)
        core = {i["trail_id"]: i["section_id"] for i in east}
        self.assertEqual(core.get("trail-east-flat-a1"), "sec-east-flat-core")
        self.assertEqual(core.get("trail-east-flat-a3"), "sec-east-flat-buffer")
        projection = visit_list["shoal_projection"]["shoal-east-tidal-flat"]
        self.assertEqual(projection["item_count"], len(east))

    def test_alias_import_paths_resolve_to_same_service(self) -> None:
        import importlib

        package_paths = (
            "birding_marsh_rank.visit_confirm",
            "birding_marsh_rank.route_confirmation",
            "birding_marsh_rank.route_confirm",
            "birding_marsh_rank.visit_list",
            "birding_marsh_rank.shoal_quota",
            "birding_marsh_rank.visit_route_confirm",
        )
        for module_path in package_paths:
            module = importlib.import_module(module_path)
            self.assertIs(module.VisitConfirmationService, VisitConfirmationService, module_path)

        for contracts_path in (
            "birding_marsh_rank.visit_confirmation.contracts",
            "birding_marsh_rank.visit_confirm.contracts",
            "birding_marsh_rank.route_confirmation.contracts",
        ):
            contracts = importlib.import_module(contracts_path)
            self.assertTrue(hasattr(contracts, "VisitConfirmationError"), contracts_path)

        alias_pkg = importlib.import_module("birding_marsh_rank.route_confirmation")
        self.assertIs(alias_pkg.VisitConfirmationService, VisitConfirmationService)


class TestQuotaAdjudication(VisitConfirmationServiceTestBase):
    def test_tightened_quota_partially_confirms_in_rank_order(self) -> None:
        self.svc.publish_quota({
            "expected_version": 1,
            "quotas": {"shoal-a": 2},
            "default_quota": 10,
        })
        # Three sequential requests on the same shoal, one slot each.
        r1 = self.inline_confirm("k1", "shoal-a", "trail-1")
        r2 = self.inline_confirm("k2", "shoal-a", "trail-2")
        r3 = self.inline_confirm("k3", "shoal-a", "trail-3")
        self.assertEqual(r1["decision"], DECISION_CONFIRMED)
        self.assertEqual(r2["decision"], DECISION_CONFIRMED)
        self.assertEqual(r3["decision"], DECISION_REJECTED)
        self.assertEqual(r3["rejected_items"][0]["reason_code"], "QUOTA_REMAINING_EXHAUSTED")
        self.assertEqual(r3["rejected_items"][0]["remaining_quota"], 0)

        quota_view = r3["shoal_quota_snapshot"]["shoal-a"]
        self.assertEqual(quota_view["quota"], 2)
        self.assertEqual(quota_view["committed_occupancy"], 2)
        self.assertEqual(quota_view["remaining_quota"], 0)

    def test_greedy_partial_admission_within_one_list(self) -> None:
        self.svc.publish_quota({"quotas": {"shoal-g": 2}, "default_quota": 10})
        receipt = self.svc.confirm({
            "idempotency_key": "greedy-1",
            "request_id": "req-greedy",
            "list_id": "",
            "items": [
                {"trail_id": "g1", "shoal_id": "shoal-g", "section_id": "sec-g", "occupancy": 1},
                {"trail_id": "g2", "shoal_id": "shoal-g", "section_id": "sec-g", "occupancy": 1},
                {"trail_id": "g3", "shoal_id": "shoal-g", "section_id": "sec-g", "occupancy": 1},
            ],
        })
        self.assertEqual(receipt.decision, DECISION_PARTIAL)
        self.assertEqual([i["trail_id"] for i in receipt.confirmed_items], ["g1", "g2"])
        self.assertEqual([i["trail_id"] for i in receipt.rejected_items], ["g3"])

    def test_atomic_mode_is_all_or_nothing(self) -> None:
        self.svc.publish_quota({"quotas": {"shoal-atom": 2}, "default_quota": 10})
        over = self.svc.confirm({
            "idempotency_key": "atom-over",
            "mode": "atomic",
            "items": [
                {"trail_id": "a1", "shoal_id": "shoal-atom", "section_id": "s"},
                {"trail_id": "a2", "shoal_id": "shoal-atom", "section_id": "s"},
                {"trail_id": "a3", "shoal_id": "shoal-atom", "section_id": "s"},
            ],
        })
        self.assertEqual(over.decision, DECISION_REJECTED)
        self.assertEqual(len(over.confirmed_items), 0)
        self.assertEqual(len(over.rejected_items), 3)
        # Nothing occupied: a single slot request still fits.
        fit = self.inline_confirm("atom-fit", "shoal-atom", "a4")
        self.assertEqual(fit["decision"], DECISION_CONFIRMED)

        self.svc.publish_quota({"expected_version": 2, "quotas": {"shoal-atom": 2, "shoal-atom2": 2}})
        exact = self.svc.confirm({
            "idempotency_key": "atom-exact",
            "mode": "atomic",
            "items": [
                {"trail_id": "b1", "shoal_id": "shoal-atom2", "section_id": "s"},
                {"trail_id": "b2", "shoal_id": "shoal-atom2", "section_id": "s"},
            ],
        })
        self.assertEqual(exact.decision, DECISION_CONFIRMED)

    def test_quota_tightening_uses_new_remaining_against_all_committed(self) -> None:
        # v1 generous: confirm 3 slots on shoal-t.
        self.svc.publish_quota({"quotas": {"shoal-t": 10}, "default_quota": 10})
        for i in range(3):
            self.inline_confirm(f"old-{i}", "shoal-t", f"t{i}")
        # Tighten to 2 (< already committed 3). New confirmations must all be refused.
        self.svc.publish_quota({"expected_version": 2, "quotas": {"shoal-t": 2}, "default_quota": 10})
        blocked = self.inline_confirm("new-after-tight", "shoal-t", "t-new")
        self.assertEqual(blocked["decision"], DECISION_REJECTED)
        self.assertEqual(blocked["rejected_items"][0]["remaining_quota"], -1)
        report = self.svc.reconcile(shoal_id="shoal-t")
        row = report.shoals[0]
        self.assertEqual(row["archived_occupancy"], 3)
        self.assertEqual(row["quota"], 2)
        self.assertEqual(row["remaining_quota"], -1)
        self.assertTrue(report.matched)

    def test_invalid_quota_payloads_raise_structured_errors(self) -> None:
        with self.assertRaises(VisitConfirmationError) as ctx:
            self.svc.publish_quota({})
        self.assertEqual(ctx.exception.code, "MISSING_SHOAL_QUOTAS")
        with self.assertRaises(VisitConfirmationError) as ctx:
            self.svc.publish_quota({"quotas": {"s": -1}})
        self.assertEqual(ctx.exception.code, "INVALID_SHOAL_QUOTA")
        with self.assertRaises(VisitConfirmationError) as ctx:
            self.svc.publish_quota({"quotas": {"s": "many"}})
        self.assertEqual(ctx.exception.code, "INVALID_SHOAL_QUOTA")


class TestIdempotencyAndConcurrency(VisitConfirmationServiceTestBase):
    def test_retry_same_request_returns_receipt_without_double_occupancy(self) -> None:
        self.svc.publish_quota({"quotas": {"shoal-idem": 10}, "default_quota": 10})
        body = {
            "idempotency_key": "receipt-lost-001",
            "request_id": "req-idem",
            "birder_id": "birder-idem",
            "items": [{"trail_id": "i1", "shoal_id": "shoal-idem", "section_id": "sec"}],
        }
        first = self.svc.confirm(body)
        # Simulate receipt loss: the client retries the exact same request.
        retry = self.svc.confirm(dict(body))
        self.assertFalse(first.replayed)
        self.assertTrue(retry.replayed)
        self.assertEqual(retry.receipt_id, first.receipt_id)
        self.assertEqual(retry.decision, first.decision)

        report = self.svc.reconcile(shoal_id="shoal-idem")
        row = report.shoals[0]
        self.assertEqual(row["confirmed_list_occupancy"], 1)
        self.assertEqual(row["archived_occupancy"], 1)
        self.assertEqual(report.ledger_row_count, 1)

        # The stored receipt is also fetchable by key.
        fetched = self.svc.get_receipt("receipt-lost-001")
        self.assertIsNotNone(fetched)
        self.assertEqual(fetched.receipt_id, first.receipt_id)

    def test_same_key_different_payload_is_conflict(self) -> None:
        self.svc.publish_quota({"quotas": {"s": 10}})
        self.svc.confirm({
            "idempotency_key": "shared-key", "request_id": "r1",
            "items": [{"trail_id": "t1", "shoal_id": "s", "section_id": "x"}],
        })
        with self.assertRaises(VisitConfirmationError) as ctx:
            self.svc.confirm({
                "idempotency_key": "shared-key", "request_id": "r2",
                "items": [{"trail_id": "t2", "shoal_id": "s", "section_id": "x"}],
            })
        self.assertEqual(ctx.exception.code, "IDEMPOTENCY_KEY_MISMATCH")
        self.assertEqual(ctx.exception.http_status, 409)
        # No second occupancy was written.
        report = self.svc.reconcile(shoal_id="s")
        self.assertEqual(report.shoals[0]["archived_occupancy"], 1)

    def test_concurrent_distinct_confirmations_never_exceed_quota(self) -> None:
        quota = 6
        self.svc.publish_quota({"quotas": {"shoal-race": quota}, "default_quota": 10})
        barrier = threading.Barrier(12)

        def worker(i: int) -> dict:
            barrier.wait()
            return self.inline_confirm(f"race-{i}", "shoal-race", f"race-trail-{i}")

        with ThreadPoolExecutor(max_workers=12) as pool:
            receipts = list(pool.map(worker, range(12)))

        admitted = sum(len(r["confirmed_items"]) for r in receipts)
        self.assertLessEqual(admitted, quota)
        self.assertEqual(admitted, quota)  # quota is fully allocated to first serialized winners
        decisions = sorted(r["decision"] for r in receipts)
        self.assertEqual(decisions.count(DECISION_CONFIRMED), quota)
        self.assertEqual(decisions.count(DECISION_REJECTED), 12 - quota)

        report = self.svc.reconcile(shoal_id="shoal-race")
        row = report.shoals[0]
        self.assertTrue(report.matched)
        self.assertEqual(row["archived_occupancy"], quota)
        self.assertEqual(row["remaining_quota"], 0)

    def test_concurrent_duplicate_retries_occupy_once(self) -> None:
        self.svc.publish_quota({"quotas": {"shoal-dup": 10}, "default_quota": 10})
        barrier = threading.Barrier(8)
        body = {
            "idempotency_key": "duplicate-retry-key",
            "request_id": "dup-request",
            "birder_id": "birder-dup",
            "items": [{"trail_id": "dup-trail", "shoal_id": "shoal-dup", "section_id": "sec"}],
        }

        def worker(_i: int):
            barrier.wait()
            return self.svc.confirm(dict(body)).to_dict()

        with ThreadPoolExecutor(max_workers=8) as pool:
            receipts = list(pool.map(worker, range(8)))

        receipt_ids = {r["receipt_id"] for r in receipts}
        self.assertEqual(len(receipt_ids), 1)
        self.assertEqual(sum(1 for r in receipts if not r["replayed"]), 1)
        report = self.svc.reconcile(shoal_id="shoal-dup")
        self.assertEqual(report.shoals[0]["archived_occupancy"], 1)
        self.assertEqual(report.ledger_row_count, 1)

    def test_concurrent_occupancy_units_respect_remaining(self) -> None:
        # Each request occupies 2 slots; quota 5 admits exactly two such requests (4).
        self.svc.publish_quota({"quotas": {"shoal-units": 5}, "default_quota": 10})
        barrier = threading.Barrier(6)

        def worker(i: int) -> dict:
            barrier.wait()
            return self.inline_confirm(
                f"units-{i}", "shoal-units", f"units-t{i}", occupancy=2,
            )

        with ThreadPoolExecutor(max_workers=6) as pool:
            receipts = list(pool.map(worker, range(6)))
        admitted_occupancy = sum(
            int(item["occupancy"]) for r in receipts for item in r["confirmed_items"]
        )
        self.assertLessEqual(admitted_occupancy, 5)
        self.assertEqual(admitted_occupancy, 4)
        report = self.svc.reconcile(shoal_id="shoal-units")
        self.assertTrue(report.matched)
        self.assertEqual(report.shoals[0]["archived_occupancy"], admitted_occupancy)


class TestConservationClosure(VisitConfirmationServiceTestBase):
    def test_closure_blocks_inline_confirmation_and_writes_no_occupancy(self) -> None:
        self.svc.publish_quota({"quotas": {"shoal-c": 10}})
        outcome = self.svc.publish_closure({
            "closure_id": "clo-1",
            "section_id": "sec-closed",
            "closed_from_utc": "2026-01-01T00:00:00Z",
            "reason": "保育区段封闭",
        })
        self.assertEqual(len(outcome.closures), 1)
        receipt = self.inline_confirm("c1", "shoal-c", "t-c", section="sec-closed")
        self.assertEqual(receipt["decision"], DECISION_REJECTED)
        self.assertEqual(receipt["rejected_items"][0]["reason_code"], REASON_SECTION_CLOSED)
        self.assertEqual(len(receipt["confirmed_items"]), 0)
        report = self.svc.reconcile(shoal_id="shoal-c")
        self.assertEqual(report.shoals[0]["archived_occupancy"], 0)

        # A route in another section of the same shoal is still confirmable.
        ok = self.inline_confirm("c2", "shoal-c", "t-open", section="sec-open")
        self.assertEqual(ok["decision"], DECISION_CONFIRMED)

    def test_expired_closure_does_not_block(self) -> None:
        self.svc.publish_quota({"quotas": {"shoal-old": 10}})
        self.svc.publish_closure({
            "closure_id": "clo-old",
            "section_id": "sec-old",
            "closed_from_utc": "2026-01-01T00:00:00Z",
            "reopen_at_utc": "2026-02-01T00:00:00Z",
        })
        receipt = self.svc.confirm({
            "idempotency_key": "old-window",
            "items": [{
                "trail_id": "t-old", "shoal_id": "shoal-old", "section_id": "sec-old",
            }],
            "visit_utc": "2026-12-07T06:00:00Z",
        })
        self.assertEqual(receipt.decision, DECISION_CONFIRMED)

    def test_closure_sanitizes_still_pending_list(self) -> None:
        self.svc.publish_quota({"quotas": {"shoal-p": 10}})
        list_payload = {
            "list_id": "vlst-pending-closure",
            "request_id": "req-pending",
            "birder_id": "b",
            "source_slate_id": "slate-x",
            "config_hash": "hash-x",
            "policy_version": 1,
            "observation_utc": "2026-12-07T06:30:00Z",
            "generated_at_utc": "2026-12-07T09:00:00Z",
            "status": "READY_FOR_CONFIRMATION",
            "items": [
                {"item_id": "i1", "order": 1, "trail_id": "t-closed", "trail_name": "封闭径",
                 "shoal_id": "shoal-p", "section_id": "sec-p-closed", "occupancy": 1},
                {"item_id": "i2", "order": 2, "trail_id": "t-open", "trail_name": "开放径",
                 "shoal_id": "shoal-p", "section_id": "sec-p-open", "occupancy": 1},
            ],
            "excluded_items": [],
            "shoal_projection": {"shoal-p": {"item_count": 2, "occupancy": 2}},
            "active_closure_ids": [],
        }
        self.svc.ledger.save_list(list_payload)

        outcome = self.svc.publish_closure({
            "section_id": "sec-p-closed",
            "closed_from_utc": "2026-01-01T00:00:00Z",
        })
        self.assertEqual(outcome.sanitized_list_ids, ("vlst-pending-closure",))
        self.assertEqual(outcome.removed_item_count, 1)

        stored = self.svc.get_list("vlst-pending-closure")
        self.assertEqual(stored["status"], "ADJUSTED_BY_CLOSURE")
        self.assertEqual([i["trail_id"] for i in stored["items"]], ["t-open"])
        self.assertEqual(
            [e["trail_id"] for e in stored["excluded_items"]], ["t-closed"],
        )
        self.assertEqual(stored["excluded_items"][0]["reason_code"], REASON_SECTION_CLOSED)

        # Confirming the sanitized list no longer carries the closed section.
        receipt = self.svc.confirm({
            "request_id": "req-pending",
            "list_id": "vlst-pending-closure",
        })
        self.assertEqual(receipt.decision, DECISION_CONFIRMED)
        self.assertEqual([i["trail_id"] for i in receipt.confirmed_items], ["t-open"])

    def test_closure_filters_list_built_from_rank_entry(self) -> None:
        pipeline = MarshRankingPipeline(db_path=self.db_path, export_dir=self.export_dir)
        try:
            payload = load_json(NORMAL_REQUEST)
            rank_result = pipeline.rank_single(payload)
            pipeline.visit_service.publish_closure({
                "section_id": "outer-mudflat-sector",
                "closed_from_utc": "2026-11-14T00:00:00Z",
                "reopen_at_utc": "2026-11-20T00:00:00Z",
            })
            visit_list = pipeline.visit_service.build_list_from_rank(
                rank_result, payload, as_of_utc="2026-11-15T07:00:00Z",
            )
            sections = {i.section_id for i in visit_list.items}
            self.assertNotIn("outer-mudflat-sector", sections)
            excluded_ids = {e["trail_id"] for e in visit_list.excluded_items}
            self.assertIn("trail-outer-sandspit-01", excluded_ids)
            self.assertIn("trail-east-salicornia-03", excluded_ids)
        finally:
            pipeline.close()


class TestReconciliation(VisitConfirmationServiceTestBase):
    def test_confirmation_lists_match_archived_ledger_for_shared_shoal(self) -> None:
        self.svc.publish_quota({"quotas": {"shoal-rec": 4}, "default_quota": 10})
        body = {
            "idempotency_key": "rec-list-1",
            "request_id": "req-rec",
            "birder_id": "b",
            "items": [
                {"trail_id": "r1", "shoal_id": "shoal-rec", "section_id": "sec", "occupancy": 2},
                {"trail_id": "r2", "shoal_id": "shoal-rec", "section_id": "sec", "occupancy": 1},
                {"trail_id": "r3", "shoal_id": "shoal-other", "section_id": "sec2", "occupancy": 1},
            ],
        }
        receipt = self.svc.confirm(body)
        self.assertEqual(receipt.decision, DECISION_CONFIRMED)

        report = self.svc.reconcile()
        self.assertTrue(report.matched)
        self.assertEqual(report.total_confirmed_occupancy, 4)
        self.assertEqual(report.total_archived_occupancy, 4)
        self.assertEqual(report.receipt_count, 1)
        self.assertEqual(report.ledger_row_count, 3)
        by_shoal = {s["shoal_id"]: s for s in report.shoals}
        self.assertEqual(by_shoal["shoal-rec"]["confirmed_list_occupancy"], 3)
        self.assertEqual(by_shoal["shoal-rec"]["archived_occupancy"], 3)
        self.assertTrue(by_shoal["shoal-rec"]["matched"])

        filtered = self.svc.reconcile(shoal_id="shoal-rec")
        self.assertEqual(filtered.total_archived_occupancy, 3)
        self.assertTrue(filtered.matched)

    def test_reconciliation_detects_ledger_drift(self) -> None:
        self.svc.publish_quota({"quotas": {"shoal-drift": 10}})
        self.inline_confirm("drift-1", "shoal-drift", "d1")
        # Inject an archived occupancy row with no matching confirmation list.
        with self.store.immediate_transaction() as conn:
            conn.execute(
                """
                INSERT INTO visit_occupancy_ledger
                (receipt_id, idempotency_key, request_id, list_id, birder_id,
                 shoal_id, section_id, trail_id, occupancy_delta, quota_version, created_at_utc)
                VALUES ('rcpt-stray', 'stray-key', 'req-stray', '', 'b',
                        'shoal-drift', 'sec', 'stray-trail', 2, 1, '2026-12-07T10:00:00Z')
                """
            )
        report = self.svc.reconcile()
        self.assertFalse(report.matched)
        mismatch_types = {d["type"] for d in report.discrepancies}
        self.assertIn("OCCUPANCY_MISMATCH", mismatch_types)
        drift = next(d for d in report.discrepancies if d.get("shoal_id") == "shoal-drift"
                     and d["type"] == "OCCUPANCY_MISMATCH")
        self.assertEqual(drift["confirmed_list_occupancy"], 1)
        self.assertEqual(drift["archived_occupancy"], 3)


class TestHttpVisitEndpoints(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "http.sqlite3"
        self.export_dir = Path(self.tmp_dir.name) / "exports"
        self.pipeline = MarshRankingPipeline(db_path=self.db_path, export_dir=self.export_dir)
        self.server = create_http_server(host="127.0.0.1", port=0, pipeline=self.pipeline)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self.pipeline.close()
        self.tmp_dir.cleanup()

    def _request(self, method: str, path: str, body: dict | bytes | None = None,
                 headers: dict | None = None):
        url = f"{self.base}{path}"
        data = None
        req_headers = dict(headers or {})
        if body is not None:
            data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_http_list_confirm_retry_closure_reconcile_roundtrip(self) -> None:
        with urllib.request.urlopen(f"{self.base}/routes", timeout=5) as resp:
            routes = {r["path"] for r in json.loads(resp.read().decode("utf-8"))["routes"]}
        self.assertIn("/api/birding/visit-lists", routes)
        self.assertIn("/api/birding/visit-confirmations", routes)
        self.assertIn("/api/birding/visit/reconciliation", routes)

        payload = load_json(NORMAL_REQUEST)
        status, visit_list = self._request("POST", "/api/birding/visit-lists", payload)
        self.assertEqual(status, 200)
        list_id = visit_list["list_id"]
        self.assertEqual(visit_list["shoal_projection"]["outer-mudflat-sector"]["item_count"], 3)

        status, quota_out = self._request("POST", "/api/birding/visit/quotas", {
            "expected_version": 1,
            "quotas": {"outer-mudflat-sector": 2},
            "default_quota": 8,
        })
        self.assertEqual(status, 200, quota_out)
        self.assertEqual(quota_out["active_quota"]["version"], 2)

        confirm_body = {
            "request_id": payload["request_id"],
            "birder_id": payload["birder_profile"]["birder_id"],
            "list_id": list_id,
        }
        headers = {"Idempotency-Key": "http-idem-key-1"}
        status, receipt = self._request(
            "POST", "/api/birding/visit-confirmations", confirm_body, headers,
        )
        self.assertEqual(status, 200, receipt)
        self.assertEqual(receipt["decision"], DECISION_PARTIAL)
        self.assertFalse(receipt["replayed"])

        # Lost receipt retry over HTTP with the same Idempotency-Key header.
        status, retry = self._request(
            "POST", "/api/birding/visit-confirmations", dict(confirm_body), headers,
        )
        self.assertEqual(status, 200, retry)
        self.assertTrue(retry["replayed"])
        self.assertEqual(retry["receipt_id"], receipt["receipt_id"])

        status, report = self._request("GET", "/api/birding/visit/reconciliation?shoal_id=outer-mudflat-sector")
        self.assertEqual(status, 200)
        self.assertTrue(report["matched"])
        outer = next(s for s in report["shoals"] if s["shoal_id"] == "outer-mudflat-sector")
        self.assertEqual(outer["archived_occupancy"], 2)

        # Closure then regenerate the same request list: closed section must be gone.
        status, closure_out = self._request("POST", "/api/birding/visit/closures", {
            "closure_id": "http-clo-outer",
            "section_id": "outer-mudflat-sector",
            "closed_from_utc": "2026-01-01T00:00:00Z",
        })
        self.assertEqual(status, 200, closure_out)
        status, adjusted = self._request("POST", "/api/birding/visit-lists", payload)
        self.assertEqual(status, 200)
        self.assertEqual(adjusted["status"], "ADJUSTED_BY_CLOSURE")
        self.assertNotIn(
            "outer-mudflat-sector",
            {i["section_id"] for i in adjusted["items"]},
        )
        self.assertEqual(len(adjusted["excluded_items"]), 3)

        status, fetched = self._request("GET", f"/api/birding/visit/lists/{list_id}")
        self.assertEqual(status, 200)
        self.assertEqual(fetched["status"], "ADJUSTED_BY_CLOSURE")

        status, missing = self._request("GET", "/api/birding/visit/lists/does-not-exist")
        self.assertEqual(status, 404)
        self.assertEqual(missing["error"]["code"], "VISIT_LIST_NOT_FOUND")

        # Reusing the idempotency key with a different intent yields 409.
        status, conflict = self._request(
            "POST", "/api/birding/visit-confirmations",
            {"request_id": "other", "items": [{"trail_id": "x", "shoal_id": "s", "section_id": "outer-mudflat-sector"}]},
            {"Idempotency-Key": "http-idem-key-1"},
        )
        self.assertEqual(status, 409)
        self.assertEqual(conflict["error"]["code"], "IDEMPOTENCY_KEY_MISMATCH")

    def test_http_concurrent_confirmations_respect_quota(self) -> None:
        status, quota_out = self._request("POST", "/api/birding/visit/quotas", {
            "quotas": {"http-race-shoal": 7},
            "default_quota": 10,
        })
        self.assertEqual(status, 200, quota_out)

        barrier = threading.Barrier(16)

        def one(i: int):
            barrier.wait()
            body = {
                "idempotency_key": f"http-race-{i}",
                "request_id": f"http-race-req-{i}",
                "items": [{
                    "trail_id": f"http-race-trail-{i}",
                    "shoal_id": "http-race-shoal",
                    "section_id": "http-race-section",
                }],
            }
            # A transient transport reset under a 16-connection burst is retried; the
            # fixed idempotency key makes every retry safe (no double occupancy).
            last_exc = None
            for attempt in range(4):
                try:
                    return self._request("POST", "/api/birding/visit-confirmations", body)
                except (OSError, urllib.error.URLError, http.client.HTTPException) as exc:
                    last_exc = exc
                    time.sleep(0.05 * (attempt + 1))
            raise last_exc

        with ThreadPoolExecutor(max_workers=16) as pool:
            responses = list(pool.map(one, range(16)))

        self.assertTrue(all(status == 200 for status, _body in responses))
        admitted = sum(len(body["confirmed_items"]) for _status, body in responses)
        self.assertLessEqual(admitted, 7)
        self.assertEqual(admitted, 7)

        status, report = self._request(
            "GET", "/api/birding/visit/reconciliation?shoal_id=http-race-shoal",
        )
        self.assertEqual(status, 200)
        self.assertTrue(report["matched"])
        row = next(s for s in report["shoals"] if s["shoal_id"] == "http-race-shoal")
        self.assertEqual(row["archived_occupancy"], 7)


class TestVisitCliCommands(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "cli.sqlite3"
        self.export_dir = Path(self.tmp_dir.name) / "exports"
        self.env = {**os.environ, "PYTHONPATH": str(PROJECT_ROOT / "src")}

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def run_cli(self, *args: str) -> dict:
        proc = subprocess.run(
            [sys.executable, "-m", "birding_marsh_rank.cli",
             "--db-path", str(self.db_path), "--export-dir", str(self.export_dir),
             *args],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            env=self.env,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, msg=f"CLI failed: {' '.join(args)}\nSTDERR:\n{proc.stderr}")
        return json.loads(proc.stdout)

    def test_visit_demo_command_narrative(self) -> None:
        out = self.run_cli("visit-demo")
        self.assertEqual(out["mode"], "visit-demo")
        self.assertEqual(len(out["initial_list"]["shared_shoal_items"]), 3)
        self.assertEqual(out["quota_after_tighten"], 2)
        self.assertEqual(out["confirmation"]["decision"], DECISION_PARTIAL)
        self.assertTrue(out["retry"]["replayed"])
        self.assertTrue(out["retry"]["same_receipt"])
        self.assertTrue(out["reconciliation_before_closure"]["matched"])
        self.assertEqual(out["list_after_closure"]["status"], "ADJUSTED_BY_CLOSURE")
        self.assertEqual(len(out["list_after_closure"]["excluded"]), 3)
        self.assertTrue(out["reconciliation_final"]["matched"])

    def test_sample_flow_with_cross_process_idempotent_retry_and_aliases(self) -> None:
        listed = self.run_cli("visit-list", "--input", str(SHARED_SHOAL_REQUEST))
        self.assertGreaterEqual(listed["shoal_projection"]["shoal-east-tidal-flat"]["item_count"], 2)

        quota = self.run_cli("shoal-quota", "--input", str(QUOTA_PATCH))  # alias command
        self.assertEqual(quota["active_quota"]["version"], 2)

        first = self.run_cli("visit-confirm", "--input", str(CONFIRM_EXAMPLE))
        self.assertIn(first["decision"], (DECISION_CONFIRMED, DECISION_PARTIAL))
        self.assertFalse(first["replayed"])

        # Retry as a separate process against the same SQLite file.
        retry = self.run_cli("visit-confirm", "--input", str(CONFIRM_EXAMPLE))
        self.assertTrue(retry["replayed"])
        self.assertEqual(retry["receipt_id"], first["receipt_id"])

        recon = self.run_cli("visit-reconcile")
        self.assertTrue(recon["matched"])
        self.assertEqual(recon["total_archived_occupancy"], first["confirmed_count"])

        lists = self.run_cli("route-lists", "--limit", "10")  # alias command
        self.assertGreaterEqual(lists["total_returned"], 1)

        closure = self.run_cli("visit-closure", "--input", str(CLOSURE_NOTICE))
        self.assertEqual(len(closure["closures"]), 1)


if __name__ == "__main__":
    unittest.main()
