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

from .cli import MarshRankingPipeline, build_pipeline_from_env

ROUTE_MANIFEST: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "description": "Service health and active policy state"},
    {"method": "GET", "path": "/routes", "description": "Registered HTTP API route list"},
    {"method": "POST", "path": "/api/birding/rank", "description": "Fine-rank and tidal rerank wetland trails"},
    {"method": "POST", "path": "/api/birding/policy/publish", "description": "Publish versioned marsh ranking policy"},
    {"method": "POST", "path": "/api/birding/policy/rollback", "description": "Rollback to historical policy version"},
    {"method": "GET", "path": "/api/birding/logs", "description": "Query config-hash bound birding rank slates"},
]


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

            self._send_error_json(HTTPStatus.NOT_FOUND, "ROUTE_NOT_FOUND", f"Unknown path: {path}")
        except (
            BirderContextError,
            WelfordInputError,
            PolicyValidationError,
            FineRankScoringError,
            DiversityMixError,
            FlywayRerankError,
            MarshStorageError,
        ) as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, getattr(exc, "code", "DOMAIN_ERROR"), str(exc))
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
    server = ThreadingHTTPServer((host, port), BoundMarshHandler)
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
