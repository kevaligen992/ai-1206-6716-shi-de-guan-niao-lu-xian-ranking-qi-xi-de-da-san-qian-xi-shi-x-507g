"""Standard-library ThreadingHTTPServer exposing wetland birding ranking endpoints."""

from __future__ import annotations

import json
import os
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from birding_marsh_rank.birder_ctx_prep import BirderContextError
from birding_marsh_rank.core import MarshStorageError
from birding_marsh_rank.flock_welford import WelfordInputError
from birding_marsh_rank.flyway_win_rerank import FlywayRerankError
from birding_marsh_rank.habitat_div_mix import DiversityMixError
from birding_marsh_rank.marsh_pol_store import PolicyValidationError
from birding_marsh_rank.trail_fine_ranker import FineRankScoringError
from birding_marsh_rank.visit_confirmation import VisitConfirmationError

from .cli import MarshRankingPipeline, build_pipeline_from_env

ROUTE_MANIFEST: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "description": "Service health and active policy state"},
    {"method": "GET", "path": "/routes", "description": "Registered HTTP API route list"},
    {"method": "POST", "path": "/api/birding/rank", "description": "Fine-rank and tidal rerank wetland trails"},
    {"method": "POST", "path": "/api/birding/policy/publish", "description": "Publish versioned marsh ranking policy"},
    {"method": "POST", "path": "/api/birding/policy/rollback", "description": "Rollback to historical policy version"},
    {"method": "GET", "path": "/api/birding/logs", "description": "Query config-hash bound birding rank slates"},
    {"method": "POST", "path": "/api/birding/visit-lists", "description": "Rank a request and emit a confirmable visit route list"},
    {"method": "GET", "path": "/api/birding/visit/lists", "description": "List stored confirmable visit route lists"},
    {"method": "GET", "path": "/api/birding/visit/lists/{list_id}", "description": "Fetch one confirmable visit route list"},
    {"method": "POST", "path": "/api/birding/visit-confirmations", "description": "Confirm a visit list against effective shoal quotas (idempotent)"},
    {"method": "POST", "path": "/api/birding/visit/quotas", "description": "Publish effective per-shoal visit quota (tightening)"},
    {"method": "GET", "path": "/api/birding/visit/quotas", "description": "Show active effective shoal quota"},
    {"method": "POST", "path": "/api/birding/visit/closures", "description": "Publish conservation-section temporary closure"},
    {"method": "GET", "path": "/api/birding/visit/closures", "description": "List conservation-section closures"},
    {"method": "GET", "path": "/api/birding/visit/reconciliation", "description": "Reconcile confirmation lists with archived occupancy"},
]

VISIT_LIST_PATHS = {
    "/api/birding/visit-lists",
    "/api/birding/visit/lists",
    "/api/birding/visit/list",
    "/api/birding/route-lists",
    "/api/birding/route/list",
    "/api/birding/route/lists",
}
VISIT_CONFIRM_PATHS = {
    "/api/birding/visit-confirmations",
    "/api/birding/visit-confirm",
    "/api/birding/visit/confirmations",
    "/api/birding/visit/confirm",
    "/api/birding/route-confirmations",
    "/api/birding/route-confirm",
    "/api/birding/route/confirm",
}
VISIT_QUOTA_PATHS = {
    "/api/birding/visit/quotas",
    "/api/birding/visit/quota",
    "/api/birding/visit-quota",
    "/api/birding/shoal-quotas",
    "/api/birding/shoal-quota",
}
VISIT_CLOSURE_PATHS = {
    "/api/birding/visit/closures",
    "/api/birding/visit/closure",
    "/api/birding/visit-closure",
    "/api/birding/section-closures",
    "/api/birding/section-closure",
}
VISIT_RECONCILE_PATHS = {
    "/api/birding/visit/reconciliation",
    "/api/birding/visit/reconcile",
    "/api/birding/visit/occupancy-reconciliation",
    "/api/birding/occupancy/reconciliation",
    "/api/birding/occupancy/reconcile",
}


class MarshHttpServer(ThreadingHTTPServer):
    """Threading HTTP server with a deep accept backlog for concurrent confirmation bursts."""

    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 128


class MarshHttpHandler(BaseHTTPRequestHandler):
    """JSON HTTP request handler backed by MarshRankingPipeline."""

    pipeline: MarshRankingPipeline

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, status_code: int, body: dict[str, Any]) -> None:
        encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def _send_error_json(self, status_code: int, code: str, message: str) -> None:
        self._send_json(status_code, {"error": {"code": code, "message": message}})

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length")
        if not raw_len:
            raise PolicyValidationError("EMPTY_REQUEST_BODY", "Content-Length header is required")
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise PolicyValidationError("INVALID_CONTENT_LENGTH", "Content-Length must be integer") from exc
        if length <= 0 or length > 2_000_000:
            raise PolicyValidationError("INVALID_BODY_SIZE", "Request body size out of bounds")
        raw_bytes = self.rfile.read(length)
        try:
            parsed = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PolicyValidationError("MALFORMED_JSON", f"Malformed JSON payload: {exc}") from exc
        if not isinstance(parsed, dict):
            raise PolicyValidationError("INVALID_JSON_OBJECT", "JSON body must be an object")
        return parsed

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/healthz":
            policy = self.pipeline.policy_service.get_active_policy()
            self._send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "service": "birding_marsh_rank",
                    "active_version": policy.version,
                    "policy_id": policy.policy_id,
                    "config_hash": policy.config_hash,
                    "storage_mode": self.pipeline.store.storage_mode,
                },
            )
            return

        if path == "/routes":
            self._send_json(HTTPStatus.OK, {"routes": ROUTE_MANIFEST})
            return

        if path == "/api/birding/logs":
            qs = parse_qs(parsed.query)
            raw_limit = (qs.get("limit") or ["20"])[0]
            try:
                limit = max(1, min(200, int(raw_limit)))
            except ValueError:
                self._send_error_json(HTTPStatus.BAD_REQUEST, "INVALID_LIMIT", "limit must be integer")
                return
            cfg_filter = (qs.get("config_hash") or [None])[0]
            res = self.pipeline.rank_logger.list_slates(
                limit=limit,
                config_hash_filter=cfg_filter,
            )
            self._send_json(HTTPStatus.OK, res.to_dict())
            return

        if path in VISIT_RECONCILE_PATHS:
            visit_qs = parse_qs(parsed.query)
            shoal_id = (visit_qs.get("shoal_id") or [None])[0]
            as_of = (visit_qs.get("as_of_utc") or visit_qs.get("as_of") or [None])[0]
            report = self.pipeline.reconcile_visit_occupancy(
                shoal_id=shoal_id,
                as_of_utc=as_of,
            )
            self._send_json(HTTPStatus.OK, report)
            return

        if path == "/api/birding/visit/lists":
            visit_qs = parse_qs(parsed.query)
            raw_limit = (visit_qs.get("limit") or ["50"])[0]
            try:
                limit = max(1, min(200, int(raw_limit)))
            except ValueError:
                self._send_error_json(HTTPStatus.BAD_REQUEST, "INVALID_LIMIT", "limit must be integer")
                return
            status_filter = (qs.get("status") or [None])[0]
            self._send_json(
                HTTPStatus.OK,
                self.pipeline.list_visit_lists(status=status_filter, limit=limit),
            )
            return

        if path.startswith("/api/birding/visit/lists/"):
            list_id = path[len("/api/birding/visit/lists/"):].strip("/")
            visit_list = self.pipeline.get_visit_list(list_id)
            if visit_list is None:
                self._send_error_json(
                    HTTPStatus.NOT_FOUND,
                    "VISIT_LIST_NOT_FOUND",
                    f"No visit list with list_id={list_id!r}",
                )
                return
            self._send_json(HTTPStatus.OK, visit_list)
            return

        if path in VISIT_QUOTA_PATHS:
            self._send_json(HTTPStatus.OK, {"active_quota": self.pipeline.visit_service.get_active_quota()})
            return

        if path in VISIT_CLOSURE_PATHS:
            self._send_json(HTTPStatus.OK, self.pipeline.visit_service.list_closures())
            return

        self._send_error_json(HTTPStatus.NOT_FOUND, "ROUTE_NOT_FOUND", f"Unknown path: {path}")

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            payload = self._read_json_body()
            if path == "/api/birding/rank":
                if "requests" in payload:
                    result = self.pipeline.rank_batch(payload["requests"])
                else:
                    result = self.pipeline.rank_single(payload)
                self._send_json(HTTPStatus.OK, result)
                return

            if path == "/api/birding/policy/publish":
                outcome = self.pipeline.policy_service.publish_policy(payload)
                self._send_json(HTTPStatus.OK, outcome.to_dict())
                return

            if path == "/api/birding/policy/rollback":
                outcome = self.pipeline.policy_service.rollback_policy(payload)
                self._send_json(HTTPStatus.OK, outcome.to_dict())
                return

            if path in VISIT_LIST_PATHS:
                if isinstance(payload, dict) and "requests" in payload:
                    result = {
                        "mode": "visit-list-batch",
                        "visit_lists": [
                            self.pipeline.create_visit_list(req) for req in payload["requests"]
                        ],
                    }
                else:
                    result = self.pipeline.create_visit_list(payload)
                self._send_json(HTTPStatus.OK, result)
                return

            if path in VISIT_CONFIRM_PATHS:
                header_key = self.headers.get("Idempotency-Key") or self.headers.get("idempotency-key")
                if header_key and isinstance(payload, dict) and not payload.get("idempotency_key"):
                    payload["idempotency_key"] = header_key
                result = self.pipeline.confirm_visit(
                    payload,
                    idempotency_key=header_key if not payload.get("idempotency_key") else None,
                )
                self._send_json(HTTPStatus.OK, result)
                return

            if path in VISIT_QUOTA_PATHS:
                result = self.pipeline.publish_visit_quota(payload)
                self._send_json(HTTPStatus.OK, result)
                return

            if path in VISIT_CLOSURE_PATHS:
                result = self.pipeline.publish_section_closure(payload)
                self._send_json(HTTPStatus.OK, result)
                return

            if path in VISIT_RECONCILE_PATHS:
                qs = parse_qs(parsed.query)
                shoal_id = (qs.get("shoal_id") or [None])[0]
                as_of = (qs.get("as_of_utc") or qs.get("as_of") or [None])[0]
                result = self.pipeline.reconcile_visit_occupancy(
                    shoal_id=shoal_id,
                    as_of_utc=as_of,
                )
                self._send_json(HTTPStatus.OK, result)
                return

            self._send_error_json(HTTPStatus.NOT_FOUND, "ROUTE_NOT_FOUND", f"Unknown path: {path}")
        except (
            BirderContextError,
            WelfordInputError,
            PolicyValidationError,
            FineRankScoringError,
            DiversityMixError,
            FlywayRerankError,
            VisitConfirmationError,
            MarshStorageError,
        ) as exc:
            status_code = int(getattr(exc, "http_status", HTTPStatus.BAD_REQUEST))
            self._send_error_json(status_code, getattr(exc, "code", "DOMAIN_ERROR"), str(exc))
        except Exception as exc:
            self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, "INTERNAL_ERROR", str(exc))


def create_http_server(
    host: str = "0.0.0.0",
    port: int = 8000,
    pipeline: MarshRankingPipeline | None = None,
) -> ThreadingHTTPServer:
    """Create a configured ThreadingHTTPServer instance with bound pipeline."""
    active_pipeline = pipeline or build_pipeline_from_env()

    class BoundMarshHandler(MarshHttpHandler):
        pass

    BoundMarshHandler.pipeline = active_pipeline
    server = MarshHttpServer((host, port), BoundMarshHandler)
    return server


def main() -> None:
    host = os.environ.get("BMR_HOST", "0.0.0.0")
    port = int(os.environ.get("BMR_PORT", "8000"))
    pipeline = build_pipeline_from_env()
    server = create_http_server(host=host, port=port, pipeline=pipeline)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        pipeline.close()


if __name__ == "__main__":
    main()
