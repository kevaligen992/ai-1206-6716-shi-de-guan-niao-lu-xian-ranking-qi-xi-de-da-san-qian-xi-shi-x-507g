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
        return {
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

    args = parser.parse_args(argv)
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
        elif args.command == "rank":
            payload = json.loads(Path(args.input).read_text(encoding="utf-8"))
            output = pipeline.rank_batch(payload["requests"]) if "requests" in payload else pipeline.rank_single(payload)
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
