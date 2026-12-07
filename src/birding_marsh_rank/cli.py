"""CLI entrypoint and end-to-end wetland birding ranking pipeline coordinator."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from birding_marsh_rank.birder_ctx_prep import BirderContextError, BirderContextService
from birding_marsh_rank.birding_rank_log import BirdingRankLogService
from birding_marsh_rank.core import MarshStorageError, MarshWalStore, PolicyCacheRegistry
from birding_marsh_rank.flock_welford import FlockWelfordService, WelfordInputError
from birding_marsh_rank.flyway_win_rerank import FlywayRerankError, FlywayWindowRerankService
from birding_marsh_rank.habitat_div_mix import DiversityMixError, HabitatDiversityService
from birding_marsh_rank.marsh_pol_store import MarshPolicyService, PolicyValidationError
from birding_marsh_rank.trail_fine_ranker import FineRankScoringError, TrailFineRankerService
from birding_marsh_rank.visit_confirmation import VisitConfirmationError, VisitConfirmationService


_VISIT_CLI_COMMAND_ALIASES: dict[str, str] = {
    "route-demo": "visit-demo",
    "route-list": "visit-list",
    "visit-manifest": "visit-list",
    "route-manifest": "visit-list",
    "route-confirm": "visit-confirm",
    "confirm-visit": "visit-confirm",
    "confirm-list": "visit-confirm",
    "shoal-quota": "visit-quota",
    "quota-publish": "visit-quota",
    "closure": "visit-closure",
    "publish-closure": "visit-closure",
    "section-closure": "visit-closure",
    "reconcile": "visit-reconcile",
    "reconcile-occupancy": "visit-reconcile",
    "route-lists": "visit-lists",
}


def resolve_project_root() -> Path:
    """Locate repository root containing configs/ and sample_data/."""
    here = Path(__file__).resolve()
    for candidate in (here.parent.parent.parent, Path.cwd()):
        if (candidate / "configs").is_dir():
            return candidate
    return Path.cwd()


class MarshRankingPipeline:
    """Coordinates all seven wetland ranking subsystems over a shared WAL store."""

    def __init__(
        self,
        db_path: str | Path,
        config_dir: str | Path | None = None,
        export_dir: str | Path | None = None,
    ) -> None:
        root = resolve_project_root()
        cfg_root = Path(config_dir) if config_dir else root / "configs"
        weights_path = cfg_root / "marsh_ranking_weights.json"
        schedule_path = cfg_root / "tidal_flyway_schedule.json"

        self.cache_registry = PolicyCacheRegistry()
        self.store = MarshWalStore(db_path=db_path, cache_registry=self.cache_registry)
        self.ctx_service = BirderContextService()
        self.policy_service = MarshPolicyService(
            store=self.store,
            seed_config_path=weights_path,
        )
        self.welford_service = FlockWelfordService(
            eps=self.policy_service.get_active_policy().welford_eps
        )
        self.fine_ranker = TrailFineRankerService(cache_registry=self.cache_registry)
        self.diversity_mixer = HabitatDiversityService()
        self.flyway_reranker = FlywayWindowRerankService(
            schedule_path=schedule_path,
            cache_registry=self.cache_registry,
        )
        self.rank_logger = BirdingRankLogService(
            store=self.store,
            export_dir=export_dir,
        )
        self.visit_service = VisitConfirmationService(
            store=self.store,
            export_dir=export_dir,
            quota_seed_path=cfg_root / "shoal_visit_quota.json",
        )
        # Compatibility aliases for callers that name the capability differently.
        self.visit_confirm_service = self.visit_service
        self.route_confirm_service = self.visit_service

    def rank_single(self, request_payload: dict[str, Any]) -> dict[str, Any]:
        """Run full fine-rank -> habitat diversity mix -> flyway rerank -> archive slate."""
        policy = self.policy_service.get_active_policy()
        self.welford_service.eps = policy.welford_eps
        prepared = self.ctx_service.prepare_request(request_payload)
        welford_report = self.welford_service.normalize_trails(
            prepared.context.request_id,
            prepared.eligible_trails,
        )
        fine_outcome = self.fine_ranker.score_single(
            prepared.context,
            prepared.eligible_trails,
            welford_report.normalized_vectors,
            policy,
        )
        mix_outcome = self.diversity_mixer.mix_trails(
            fine_outcome,
            policy,
            target_slots=prepared.context.target_slots,
        )
        rerank_outcome = self.flyway_reranker.rerank(
            mix_outcome,
            prepared.context.observation_utc_iso,
            policy,
        )
        archive_rec = self.rank_logger.archive_slate(
            context=prepared.context,
            rerank_outcome=rerank_outcome,
            policy=policy,
            ood_rejected=fine_outcome.ood_rejected,
            reason_code=fine_outcome.reason_code,
            extra_metadata={
                "filtered_out": list(prepared.filtered_out),
                "quota_plan": mix_outcome.quota_plan.to_dict(),
                "consecutive_habitat_repeats": mix_outcome.consecutive_habitat_repeats,
            },
        )
        result = {
            "request_id": prepared.context.request_id,
            "status": rerank_outcome.status,
            "ood_rejected": fine_outcome.ood_rejected,
            "reason_code": fine_outcome.reason_code,
            "policy_version": policy.version,
            "config_hash": policy.config_hash,
            "prepared": prepared.to_dict(),
            "welford": welford_report.to_dict(),
            "fine_rank": fine_outcome.to_dict(),
            "diversity_mix": mix_outcome.to_dict(),
            "flyway_rerank": rerank_outcome.to_dict(),
            "archive": archive_rec.to_dict(),
        }
        # Optional bridge: callers of the existing rank entry can ask for the
        # confirmable visit route list in the same response.
        if any(request_payload.get(flag) for flag in (
            "include_visit_list", "build_visit_list", "confirmable_visit_list", "visit_list",
        )):
            visit_list = self.visit_service.build_list_from_rank(result, request_payload)
            result["visit_list"] = visit_list.to_dict()
        return result

    def rank_batch(self, requests: list[dict[str, Any]]) -> dict[str, Any]:
        """Score a batch of requests using batch-invariant padded fine-ranking."""
        policy = self.policy_service.get_active_policy()
        self.welford_service.eps = policy.welford_eps
        prepared_list = self.ctx_service.prepare_batch(requests)
        batch_inputs = []
        welford_reports = {}
        for prep in prepared_list:
            wf = self.welford_service.normalize_trails(
                prep.context.request_id,
                prep.eligible_trails,
            )
            welford_reports[prep.context.request_id] = wf
            batch_inputs.append((prep.context, prep.eligible_trails, wf.normalized_vectors))

        fine_outcomes = self.fine_ranker.score_batch(batch_inputs, policy)
        results: list[dict[str, Any]] = []
        for prep, fine_out in zip(prepared_list, fine_outcomes):
            mix_out = self.diversity_mixer.mix_trails(
                fine_out,
                policy,
                target_slots=prep.context.target_slots,
            )
            rerank_out = self.flyway_reranker.rerank(
                mix_out,
                prep.context.observation_utc_iso,
                policy,
            )
            archive_rec = self.rank_logger.archive_slate(
                context=prep.context,
                rerank_outcome=rerank_out,
                policy=policy,
                ood_rejected=fine_out.ood_rejected,
                reason_code=fine_out.reason_code,
            )
            results.append({
                "request_id": prep.context.request_id,
                "status": rerank_out.status,
                "ood_rejected": fine_out.ood_rejected,
                "reason_code": fine_out.reason_code,
                "policy_version": policy.version,
                "config_hash": policy.config_hash,
                "fine_rank": fine_out.to_dict(),
                "diversity_mix": mix_out.to_dict(),
                "flyway_rerank": rerank_out.to_dict(),
                "archive": archive_rec.to_dict(),
            })
        return {
            "batch_size": len(results),
            "policy_version": policy.version,
            "config_hash": policy.config_hash,
            "results": results,
        }

    def close(self) -> None:
        self.store.close()

    # ------------------------------------------------------------------
    # Confirmable visit route list entry point (built on the rank pipeline)
    # ------------------------------------------------------------------

    def create_visit_list(self, request_payload: dict[str, Any]) -> dict[str, Any]:
        """Run the existing fine-ranking entry and emit a confirmable visit route list."""
        rank_result = self.rank_single(request_payload)
        visit_list = self.visit_service.build_list_from_rank(rank_result, request_payload)
        return visit_list.to_dict()

    def build_visit_list_from_rank(
        self,
        rank_result: dict[str, Any],
        request_payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Project an already-computed ``rank_single`` result into a visit route list."""
        return self.visit_service.build_list_from_rank(rank_result, request_payload).to_dict()

    def confirm_visit(
        self,
        confirmation_payload: dict[str, Any],
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Adjudicate one confirmation request against effective shoal quotas (idempotent)."""
        return self.visit_service.confirm(
            confirmation_payload,
            idempotency_key=idempotency_key,
        ).to_dict()

    def publish_visit_quota(self, quota_payload: dict[str, Any]) -> dict[str, Any]:
        """Publish a new effective per-shoal quota version (may tighten remaining slots)."""
        return self.visit_service.publish_quota(quota_payload).to_dict()

    def publish_section_closure(self, closure_payload: dict[str, Any]) -> dict[str, Any]:
        """Publish a conservation-section closure and sanitize pending visit lists."""
        return self.visit_service.publish_closure(closure_payload).to_dict()

    def reconcile_visit_occupancy(
        self,
        shoal_id: str | None = None,
        as_of_utc: str | None = None,
    ) -> dict[str, Any]:
        """Cross-check confirmation lists against archived occupancy ledger per shared shoal."""
        return self.visit_service.reconcile(
            shoal_id=shoal_id,
            as_of_utc=as_of_utc,
        ).to_dict()

    def get_visit_list(self, list_id: str) -> dict[str, Any] | None:
        return self.visit_service.get_list(list_id)

    def list_visit_lists(self, status: str | None = None, limit: int = 50) -> dict[str, Any]:
        return self.visit_service.list_lists(status=status, limit=limit)

    # Alternative vocabulary aliases for the same entry points.
    build_route_list = create_visit_list
    generate_visit_list = create_visit_list
    route_list = create_visit_list
    confirm_route_list = confirm_visit
    submit_confirmation = confirm_visit
    confirm_route = confirm_visit
    publish_shoal_quota = publish_visit_quota
    publish_shoal_quota_version = publish_visit_quota
    publish_section_closure_notice = publish_section_closure
    publish_closure_notice = publish_section_closure
    reconcile_shoal_occupancy = reconcile_visit_occupancy
    reconcile_shoals = reconcile_visit_occupancy
    get_route_list = get_visit_list
    list_route_lists = list_visit_lists


def build_pipeline_from_env(
    db_path: str | None = None,
    config_dir: str | None = None,
    export_dir: str | None = None,
) -> MarshRankingPipeline:
    """Construct pipeline from explicit overrides or BMR_* environment variables."""
    root = resolve_project_root()
    resolved_db = db_path or os.environ.get("BMR_DB_PATH") or str(root / "data" / "birding_marsh_rank.sqlite3")
    resolved_cfg = config_dir or os.environ.get("BMR_CONFIG_DIR") or str(root / "configs")
    resolved_export = export_dir or os.environ.get("BMR_EXPORT_DIR") or str(root / "data" / "exports")
    return MarshRankingPipeline(
        db_path=resolved_db,
        config_dir=resolved_cfg,
        export_dir=resolved_export,
    )


def _run_demo(pipeline: MarshRankingPipeline) -> dict[str, Any]:
    root = resolve_project_root()
    normal_path = root / "sample_data" / "estuary_trails_normal.json"
    payload = json.loads(normal_path.read_text(encoding="utf-8"))
    single_res = pipeline.rank_single(payload)
    batch_res = pipeline.rank_batch([payload])
    return {
        "mode": "demo",
        "single": single_res,
        "batch_size": batch_res["batch_size"],
        "batch_first_top_trail": (
            batch_res["results"][0]["flyway_rerank"]["reranked_trails"][0]["trail_id"]
            if batch_res["results"][0]["flyway_rerank"]["reranked_trails"]
            else None
        ),
    }


def _run_degraded(pipeline: MarshRankingPipeline) -> dict[str, Any]:
    root = resolve_project_root()
    degraded_path = root / "sample_data" / "estuary_trails_degraded.json"
    scenarios = json.loads(degraded_path.read_text(encoding="utf-8"))["scenarios"]
    outputs = {}
    for name, req in scenarios.items():
        outputs[name] = pipeline.rank_single(req)
    return {
        "mode": "degraded",
        "scenarios": outputs,
    }


def _run_visit_demo(pipeline: MarshRankingPipeline) -> dict[str, Any]:
    """End-to-end narrative: shared shoal list -> tightened quota -> concurrent-safe
    confirmation -> lost-receipt retry -> reconciliation -> conservation closure."""
    import copy

    root = resolve_project_root()
    normal_path = root / "sample_data" / "estuary_trails_normal.json"
    payload = json.loads(normal_path.read_text(encoding="utf-8"))

    list_one = pipeline.create_visit_list(payload)
    shared_shoal = "outer-mudflat-sector"
    shared_projection = list_one["shoal_projection"].get(shared_shoal, {})

    quota_tighten = pipeline.publish_visit_quota({
        "expected_version": 1,
        "actor": "wetland-dispatch-lead",
        "reason": "保育高峰前收紧共用浅滩名额（演示）",
        "quotas": {
            shared_shoal: 2,
            "north-reedbed-dyke": 6,
            "inner-lagoon-channel": 6,
            "south-mangrove-boardwalk": 4,
        },
        "default_quota": 8,
    })

    confirmation_body = {
        "idempotency_key": "demo-visit-confirm-0001",
        "request_id": payload["request_id"],
        "birder_id": payload["birder_profile"]["birder_id"],
        "list_id": list_one["list_id"],
        "actor": "birder-wader-042",
    }
    receipt = pipeline.confirm_visit(confirmation_body)
    retry_receipt = pipeline.confirm_visit(confirmation_body)
    reconcile_before_closure = pipeline.reconcile_visit_occupancy()

    closure = pipeline.publish_section_closure({
        "closure_id": "demo-closure-outer-flat",
        "section_id": shared_shoal,
        "reason": "外滩涂保育区段临时封闭（演示）",
        "closed_from_utc": "2026-12-07T00:00:00Z",
        "actor": "reserve-ranger",
    })

    second_payload = copy.deepcopy(payload)
    second_payload["request_id"] = "req-marsh-visit-demo-closure"
    list_two = pipeline.create_visit_list(second_payload)
    reconcile_final = pipeline.reconcile_visit_occupancy()

    return {
        "mode": "visit-demo",
        "shared_shoal": shared_shoal,
        "initial_list": {
            "list_id": list_one["list_id"],
            "status": list_one["status"],
            "item_count": list_one["item_count"],
            "shared_shoal_items": shared_projection.get("trail_ids", []),
        },
        "quota_after_tighten": quota_tighten["active_quota"]["version"],
        "confirmation": {
            "receipt_id": receipt["receipt_id"],
            "decision": receipt["decision"],
            "replayed": receipt["replayed"],
            "confirmed_trails": [i["trail_id"] for i in receipt["confirmed_items"]],
            "rejected": [
                {"trail_id": i["trail_id"], "reason_code": i["reason_code"],
                 "remaining_quota": i.get("remaining_quota")}
                for i in receipt["rejected_items"]
            ],
            "quota_version": receipt["quota_version"],
        },
        "retry": {
            "replayed": retry_receipt["replayed"],
            "same_receipt": retry_receipt["receipt_id"] == receipt["receipt_id"],
            "decision": retry_receipt["decision"],
        },
        "reconciliation_before_closure": {
            "matched": reconcile_before_closure["matched"],
            "confirmed_occupancy": reconcile_before_closure["total_confirmed_occupancy"],
            "archived_occupancy": reconcile_before_closure["total_archived_occupancy"],
        },
        "closure": {
            "closure_id": closure["closures"][0]["closure_id"],
            "sanitized_list_ids": closure["sanitized_list_ids"],
            "removed_item_count": closure["removed_item_count"],
        },
        "list_after_closure": {
            "list_id": list_two["list_id"],
            "status": list_two["status"],
            "items": [i["trail_id"] for i in list_two["items"]],
            "excluded": [
                {"trail_id": e["trail_id"], "reason_code": e["reason_code"]}
                for e in list_two["excluded_items"]
            ],
        },
        "reconciliation_final": {
            "matched": reconcile_final["matched"],
            "confirmed_occupancy": reconcile_final["total_confirmed_occupancy"],
            "archived_occupancy": reconcile_final["total_archived_occupancy"],
            "discrepancies": reconcile_final["discrepancies"],
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="birding_marsh_rank",
        description="Wetland birding trail fine-ranking and tidal-window reranking CLI",
    )
    parser.add_argument("--db-path", default=None, help="Override SQLite WAL database path")
    parser.add_argument("--config-dir", default=None, help="Override configuration directory")
    parser.add_argument("--export-dir", default=None, help="Override atomic JSON export directory")

    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("demo", help="Run normal estuary trail ranking demonstration")
    subparsers.add_parser("degraded", help="Run OOD, zero-variance, extreme-logit, and empty-pool scenarios")

    rank_parser = subparsers.add_parser("rank", help="Rank candidate trails from a request JSON file")
    rank_parser.add_argument("--input", required=True, help="Path to request JSON file")

    pub_parser = subparsers.add_parser("publish", help="Publish a new marsh policy version")
    pub_parser.add_argument("--input", required=True, help="Path to policy publish JSON file")

    rb_parser = subparsers.add_parser("rollback", help="Rollback to a historical policy version")
    rb_parser.add_argument("--expected-version", type=int, required=True)
    rb_parser.add_argument("--target-version", type=int, required=True)
    rb_parser.add_argument("--actor", default="cli-operator")
    rb_parser.add_argument("--reason", default="cli rollback")

    logs_parser = subparsers.add_parser("logs", help="Query archived ranking slates")
    logs_parser.add_argument("--limit", type=int, default=20)
    logs_parser.add_argument("--config-hash", default=None)

    subparsers.add_parser(
        "visit-demo",
        aliases=["route-demo"],
        help="Run shared-shoal confirmation, quota, retry, closure, and reconcile demo",
    )

    visit_list_parser = subparsers.add_parser(
        "visit-list",
        aliases=["route-list", "visit-manifest", "route-manifest"],
        help="Rank a request and emit a confirmable visit route list",
    )
    visit_list_parser.add_argument("--input", required=True, help="Path to birding request JSON file")

    visit_confirm_parser = subparsers.add_parser(
        "visit-confirm",
        aliases=["route-confirm", "confirm-visit", "confirm-list"],
        help="Adjudicate a visit list/items confirmation (idempotent)",
    )
    visit_confirm_parser.add_argument("--input", required=True, help="Path to confirmation request JSON file")
    visit_confirm_parser.add_argument("--idempotency-key", default=None, help="Override idempotency key")

    visit_quota_parser = subparsers.add_parser(
        "visit-quota",
        aliases=["shoal-quota", "quota-publish"],
        help="Publish an effective per-shoal visit quota version",
    )
    visit_quota_parser.add_argument("--input", required=True, help="Path to shoal quota publish JSON file")

    visit_closure_parser = subparsers.add_parser(
        "visit-closure",
        aliases=["closure", "publish-closure", "section-closure"],
        help="Publish a conservation-section temporary closure",
    )
    visit_closure_parser.add_argument("--input", required=True, help="Path to closure notice JSON file")

    visit_reconcile_parser = subparsers.add_parser(
        "visit-reconcile",
        aliases=["reconcile", "reconcile-occupancy"],
        help="Reconcile confirmation lists against archived occupancy per shoal",
    )
    visit_reconcile_parser.add_argument("--shoal-id", default=None)
    visit_reconcile_parser.add_argument("--as-of-utc", default=None)

    visit_lists_parser = subparsers.add_parser(
        "visit-lists",
        aliases=["route-lists"],
        help="List stored confirmable visit route lists",
    )
    visit_lists_parser.add_argument("--status", default=None)
    visit_lists_parser.add_argument("--limit", type=int, default=50)

    args = parser.parse_args(argv)
    args.command = _VISIT_CLI_COMMAND_ALIASES.get(args.command, args.command)
    pipeline = build_pipeline_from_env(
        db_path=args.db_path,
        config_dir=args.config_dir,
        export_dir=args.export_dir,
    )
    try:
        if args.command == "demo":
            output = _run_demo(pipeline)
        elif args.command == "degraded":
            output = _run_degraded(pipeline)
        elif args.command == "visit-demo":
            output = _run_visit_demo(pipeline)
        elif args.command == "rank":
            payload = json.loads(Path(args.input).read_text(encoding="utf-8"))
            output = pipeline.rank_batch(payload["requests"]) if "requests" in payload else pipeline.rank_single(payload)
        elif args.command == "visit-list":
            payload = json.loads(Path(args.input).read_text(encoding="utf-8"))
            if isinstance(payload, dict) and "requests" in payload:
                output = {
                    "mode": "visit-list-batch",
                    "visit_lists": [pipeline.create_visit_list(req) for req in payload["requests"]],
                }
            else:
                output = pipeline.create_visit_list(payload)
        elif args.command == "visit-confirm":
            payload = json.loads(Path(args.input).read_text(encoding="utf-8"))
            output = pipeline.confirm_visit(payload, idempotency_key=args.idempotency_key)
        elif args.command == "visit-quota":
            payload = json.loads(Path(args.input).read_text(encoding="utf-8"))
            output = pipeline.publish_visit_quota(payload)
        elif args.command == "visit-closure":
            payload = json.loads(Path(args.input).read_text(encoding="utf-8"))
            output = pipeline.publish_section_closure(payload)
        elif args.command == "visit-reconcile":
            output = pipeline.reconcile_visit_occupancy(
                shoal_id=args.shoal_id,
                as_of_utc=args.as_of_utc,
            )
        elif args.command == "visit-lists":
            output = pipeline.list_visit_lists(status=args.status, limit=args.limit)
        elif args.command == "publish":
            payload = json.loads(Path(args.input).read_text(encoding="utf-8"))
            output = pipeline.policy_service.publish_policy(payload).to_dict()
        elif args.command == "rollback":
            output = pipeline.policy_service.rollback_policy({
                "expected_version": args.expected_version,
                "target_version": args.target_version,
                "actor": args.actor,
                "reason": args.reason,
            }).to_dict()
        elif args.command == "logs":
            output = pipeline.rank_logger.list_slates(
                limit=args.limit,
                config_hash_filter=args.config_hash,
            ).to_dict()
        else:
            raise ValueError(f"Unsupported command: {args.command}")
        print(json.dumps(output, indent=2, ensure_ascii=False))
        return 0
    except (
        BirderContextError,
        WelfordInputError,
        PolicyValidationError,
        FineRankScoringError,
        DiversityMixError,
        FlywayRerankError,
        VisitConfirmationError,
        MarshStorageError,
        OSError,
        json.JSONDecodeError,
    ) as exc:
        err_code = getattr(exc, "code", type(exc).__name__)
        print(
            json.dumps({"error": {"code": err_code, "message": str(exc)}}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 1
    finally:
        pipeline.close()


if __name__ == "__main__":
    raise SystemExit(main())
