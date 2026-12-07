"""SQLite WAL policy/slate store, config-hash cache registry, and atomic JSON export."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


class MarshStorageError(RuntimeError):
    """Base error for wetland ranking storage operations."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class StalePolicyVersionError(MarshStorageError):
    """Raised when optimistic lock expected_version mismatches active version."""

    def __init__(self, expected_version: int, actual_version: int) -> None:
        super().__init__(
            code="STALE_POLICY_VERSION",
            message=(
                f"Optimistic lock conflict: expected version {expected_version}, "
                f"active version is {actual_version}"
            ),
        )
        self.expected_version = expected_version
        self.actual_version = actual_version


class StageGraphCycleError(MarshStorageError):
    """Raised when stage dependency edges form a cycle."""

    def __init__(self, cycle_path: list[str]) -> None:
        joined = " -> ".join(cycle_path)
        super().__init__(
            code="STAGE_DAG_CYCLE",
            message=f"Cyclic stage dependency detected: {joined}",
        )
        self.cycle_path = cycle_path


@dataclass(frozen=True)
class ExportArtifactResult:
    """Result descriptor for atomic JSON export with read-only fallback."""

    exported: bool
    output_path: str
    storage_mode: str
    error_code: str = ""
    detail: str = ""
    config_hash: str = ""


def utc_now_iso() -> str:
    """Return canonical UTC timestamp with Z suffix."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def canonical_config_hash(payload: dict[str, Any]) -> str:
    """Compute deterministic SHA-256 digest of a policy payload."""
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class PolicyCacheRegistry:
    """Config-hash keyed stage cache with non-recursive cycle verification."""

    def __init__(self, initial_hash: str = "") -> None:
        self._lock = threading.RLock()
        self._active_hash = initial_hash
        self._entries: dict[tuple[str, str, str], Any] = {}
        self._stage_edges: dict[str, list[str]] = {}
        self._invalidation_log: list[dict[str, Any]] = []

    @property
    def active_config_hash(self) -> str:
        with self._lock:
            return self._active_hash

    def register_stage_dag(self, edges: dict[str, list[str]]) -> list[str]:
        """Validate stage DAG iteratively without recursion and return topological order."""
        normalized: dict[str, list[str]] = {
            str(node): [str(dep) for dep in deps] for node, deps in edges.items()
        }
        for deps in list(normalized.values()):
            for dep in deps:
                normalized.setdefault(dep, [])

        color: dict[str, int] = {}
        parent_stack: list[str] = []
        topo_order: list[str] = []

        for start in sorted(normalized):
            if color.get(start, 0) != 0:
                continue
            work_stack: list[tuple[str, int]] = [(start, 0)]
            color[start] = 1
            parent_stack.append(start)
            while work_stack:
                node, idx = work_stack[-1]
                neighbors = normalized.get(node, [])
                if idx < len(neighbors):
                    work_stack[-1] = (node, idx + 1)
                    nxt = neighbors[idx]
                    state = color.get(nxt, 0)
                    if state == 1:
                        pos = parent_stack.index(nxt) if nxt in parent_stack else 0
                        raise StageGraphCycleError(parent_stack[pos:] + [nxt])
                    if state == 0:
                        color[nxt] = 1
                        parent_stack.append(nxt)
                        work_stack.append((nxt, 0))
                else:
                    work_stack.pop()
                    parent_stack.pop()
                    color[node] = 2
                    topo_order.append(node)

        with self._lock:
            self._stage_edges = normalized
        return topo_order

    def get(self, stage_name: str, request_key: str, config_hash: str | None = None) -> Any | None:
        """Fetch cached entry only if its config_hash matches current active hash."""
        with self._lock:
            target_hash = config_hash or self._active_hash
            if target_hash != self._active_hash:
                return None
            return self._entries.get((stage_name, target_hash, request_key))

    def put(self, stage_name: str, request_key: str, value: Any, config_hash: str | None = None) -> None:
        """Store computed result tagged with config_hash."""
        with self._lock:
            target_hash = config_hash or self._active_hash
            if target_hash != self._active_hash:
                return
            self._entries[(stage_name, target_hash, request_key)] = value

    def publish_config_hash(self, new_hash: str, stages: tuple[str, ...]) -> dict[str, Any]:
        """Advance active config_hash and purge all stale stage cache keys."""
        with self._lock:
            previous_hash = self._active_hash
            if previous_hash == new_hash:
                return {
                    "previous_hash": previous_hash,
                    "new_hash": new_hash,
                    "evicted_entries": 0,
                    "invalidated_stages": [],
                }
            stale_keys = [key for key in self._entries if key[1] != new_hash]
            for key in stale_keys:
                del self._entries[key]
            self._active_hash = new_hash
            event = {
                "previous_hash": previous_hash,
                "new_hash": new_hash,
                "evicted_entries": len(stale_keys),
                "invalidated_stages": list(stages),
                "recorded_at_utc": utc_now_iso(),
            }
            self._invalidation_log.append(event)
            return event

    def invalidation_history(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._invalidation_log)


class MarshWalStore:
    """SQLite WAL backed persistence with optimistic policy locking and memory fallback."""

    def __init__(self, db_path: str | Path, cache_registry: PolicyCacheRegistry | None = None) -> None:
        self._lock = threading.RLock()
        self.requested_db_path = str(db_path)
        self.cache_registry = cache_registry or PolicyCacheRegistry()
        self.storage_mode = "SQLITE_WAL"
        self.fallback_reason = ""
        self._conn = self._open_connection(self.requested_db_path)
        self._init_schema()

    def _open_connection(self, db_path: str) -> sqlite3.Connection:
        if db_path == ":memory:":
            self.storage_mode = "MEMORY"
            conn = sqlite3.connect(":memory:", check_same_thread=False)
            conn.row_factory = sqlite3.Row
            return conn
        target = Path(db_path)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(target), isolation_level=None, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=5000")
            return conn
        except (OSError, sqlite3.Error) as exc:
            self.storage_mode = "MEMORY_FALLBACK"
            self.fallback_reason = f"{type(exc).__name__}: {exc}"
            conn = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            return conn

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS marsh_policy_versions (
                    version INTEGER PRIMARY KEY,
                    policy_id TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    created_at_utc TEXT NOT NULL
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS marsh_policy_state (
                    singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
                    active_version INTEGER NOT NULL,
                    active_config_hash TEXT NOT NULL,
                    updated_at_utc TEXT NOT NULL
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS marsh_rank_slates (
                    slate_id TEXT PRIMARY KEY,
                    request_id TEXT NOT NULL,
                    birder_id TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    policy_version INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    ood_rejected INTEGER NOT NULL,
                    slate_json TEXT NOT NULL,
                    created_at_utc TEXT NOT NULL
                )
                """
            )
            self._create_visit_confirmation_schema()
            row = self._conn.execute(
                "SELECT active_config_hash FROM marsh_policy_state WHERE singleton_id = 1"
            ).fetchone()
            if row is not None and not self.cache_registry.active_config_hash:
                self.cache_registry.publish_config_hash(
                    str(row["active_config_hash"]),
                    ("trail_fine_ranker", "flyway_win_rerank", "birding_rank_log"),
                )

    def _create_visit_confirmation_schema(self) -> None:
        """Create tables for confirmable visit lists, shoal quotas, closures, and occupancy."""
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS visit_quota_versions (
                version INTEGER PRIMARY KEY,
                quota_set_id TEXT NOT NULL,
                config_hash TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                actor TEXT NOT NULL,
                reason TEXT NOT NULL,
                created_at_utc TEXT NOT NULL
            )
            """
        )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS visit_quota_state (
                singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
                active_version INTEGER NOT NULL,
                active_config_hash TEXT NOT NULL,
                updated_at_utc TEXT NOT NULL
            )
            """
        )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS visit_section_closures (
                closure_id TEXT PRIMARY KEY,
                section_id TEXT NOT NULL,
                reason TEXT NOT NULL,
                closed_from_utc TEXT NOT NULL,
                reopen_at_utc TEXT,
                status TEXT NOT NULL,
                actor TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                created_at_utc TEXT NOT NULL
            )
            """
        )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS visit_route_lists (
                list_id TEXT PRIMARY KEY,
                request_id TEXT NOT NULL,
                birder_id TEXT NOT NULL,
                source_slate_id TEXT NOT NULL,
                config_hash TEXT NOT NULL,
                policy_version INTEGER NOT NULL,
                status TEXT NOT NULL,
                list_json TEXT NOT NULL,
                last_receipt_id TEXT NOT NULL DEFAULT '',
                created_at_utc TEXT NOT NULL,
                updated_at_utc TEXT NOT NULL
            )
            """
        )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS visit_confirmation_requests (
                idempotency_key TEXT PRIMARY KEY,
                request_id TEXT NOT NULL,
                birder_id TEXT NOT NULL,
                list_id TEXT NOT NULL,
                request_hash TEXT NOT NULL,
                receipt_id TEXT NOT NULL,
                decision TEXT NOT NULL,
                receipt_json TEXT NOT NULL,
                created_at_utc TEXT NOT NULL
            )
            """
        )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS visit_confirmations (
                receipt_id TEXT PRIMARY KEY,
                idempotency_key TEXT NOT NULL,
                request_id TEXT NOT NULL,
                birder_id TEXT NOT NULL,
                list_id TEXT NOT NULL,
                quota_version INTEGER NOT NULL,
                quota_config_hash TEXT NOT NULL,
                mode TEXT NOT NULL,
                decision TEXT NOT NULL,
                status TEXT NOT NULL,
                confirmed_json TEXT NOT NULL,
                created_at_utc TEXT NOT NULL
            )
            """
        )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS visit_occupancy_ledger (
                ledger_id INTEGER PRIMARY KEY AUTOINCREMENT,
                receipt_id TEXT NOT NULL,
                idempotency_key TEXT NOT NULL,
                request_id TEXT NOT NULL,
                list_id TEXT NOT NULL,
                birder_id TEXT NOT NULL,
                shoal_id TEXT NOT NULL,
                section_id TEXT NOT NULL,
                trail_id TEXT NOT NULL,
                occupancy_delta INTEGER NOT NULL,
                quota_version INTEGER NOT NULL,
                created_at_utc TEXT NOT NULL
            )
            """
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_visit_occupancy_shoal "
            "ON visit_occupancy_ledger(shoal_id)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_visit_confirmation_request "
            "ON visit_confirmation_requests(request_id)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_visit_closures_section "
            "ON visit_section_closures(section_id, status)"
        )

    @contextmanager
    def immediate_transaction(self) -> Iterator[sqlite3.Connection]:
        """Hold the process lock and an immediate write transaction for one adjudication unit."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def ensure_initial_policy(
        self,
        policy_id: str,
        payload: dict[str, Any],
        actor: str = "system-bootstrap",
        reason: str = "initial marsh ranking baseline",
    ) -> dict[str, Any]:
        """Seed version 1 atomically if no policy version exists yet."""
        config_hash = canonical_config_hash(payload)
        now = utc_now_iso()
        serialized = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                state = self._conn.execute(
                    "SELECT active_version, active_config_hash FROM marsh_policy_state WHERE singleton_id = 1"
                ).fetchone()
                if state is not None:
                    self._conn.execute("COMMIT")
                    return self.get_active_policy()
                self._conn.execute(
                    """
                    INSERT INTO marsh_policy_versions
                    (version, policy_id, config_hash, payload_json, actor, reason, created_at_utc)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (1, policy_id, config_hash, serialized, actor, reason, now),
                )
                self._conn.execute(
                    """
                    INSERT INTO marsh_policy_state
                    (singleton_id, active_version, active_config_hash, updated_at_utc)
                    VALUES (1, ?, ?, ?)
                    """,
                    (1, config_hash, now),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            self.cache_registry.publish_config_hash(
                config_hash,
                ("trail_fine_ranker", "flyway_win_rerank", "birding_rank_log"),
            )
            return self.get_active_policy()

    def get_active_policy(self) -> dict[str, Any]:
        """Return currently active policy version, config_hash, and payload."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT v.version, v.policy_id, v.config_hash, v.payload_json,
                       v.actor, v.reason, v.created_at_utc
                FROM marsh_policy_state s
                JOIN marsh_policy_versions v ON v.version = s.active_version
                WHERE s.singleton_id = 1
                """
            ).fetchone()
            if row is None:
                raise MarshStorageError("POLICY_UNINITIALIZED", "No active marsh policy stored")
            return {
                "version": int(row["version"]),
                "policy_id": str(row["policy_id"]),
                "config_hash": str(row["config_hash"]),
                "payload": json.loads(str(row["payload_json"])),
                "actor": str(row["actor"]),
                "reason": str(row["reason"]),
                "created_at_utc": str(row["created_at_utc"]),
                "storage_mode": self.storage_mode,
            }

    def commit_policy_version(
        self,
        expected_version: int,
        policy_id: str,
        payload: dict[str, Any],
        actor: str,
        reason: str,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Publish a new policy version inside BEGIN IMMEDIATE with optimistic lock."""
        config_hash = canonical_config_hash(payload)
        now = utc_now_iso()
        serialized = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                state = self._conn.execute(
                    "SELECT active_version FROM marsh_policy_state WHERE singleton_id = 1"
                ).fetchone()
                if state is None:
                    raise MarshStorageError("POLICY_UNINITIALIZED", "Cannot publish before seed")
                current_version = int(state["active_version"])
                if current_version != expected_version:
                    raise StalePolicyVersionError(expected_version, current_version)
                max_row = self._conn.execute(
                    "SELECT COALESCE(MAX(version), 0) AS max_ver FROM marsh_policy_versions"
                ).fetchone()
                next_version = int(max_row["max_ver"]) + 1
                self._conn.execute(
                    """
                    INSERT INTO marsh_policy_versions
                    (version, policy_id, config_hash, payload_json, actor, reason, created_at_utc)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (next_version, policy_id, config_hash, serialized, actor, reason, now),
                )
                self._conn.execute(
                    """
                    UPDATE marsh_policy_state
                    SET active_version = ?, active_config_hash = ?, updated_at_utc = ?
                    WHERE singleton_id = 1
                    """,
                    (next_version, config_hash, now),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            invalidation = self.cache_registry.publish_config_hash(
                config_hash,
                ("trail_fine_ranker", "flyway_win_rerank", "birding_rank_log"),
            )
            return self.get_active_policy(), invalidation

    def rollback_to_version(
        self,
        expected_version: int,
        target_version: int,
        actor: str,
        reason: str,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Rollback active policy pointer to a historical version with optimistic lock."""
        now = utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                state = self._conn.execute(
                    "SELECT active_version FROM marsh_policy_state WHERE singleton_id = 1"
                ).fetchone()
                if state is None:
                    raise MarshStorageError("POLICY_UNINITIALIZED", "No active policy to rollback")
                current_version = int(state["active_version"])
                if current_version != expected_version:
                    raise StalePolicyVersionError(expected_version, current_version)
                target = self._conn.execute(
                    "SELECT version, config_hash FROM marsh_policy_versions WHERE version = ?",
                    (target_version,),
                ).fetchone()
                if target is None:
                    raise MarshStorageError(
                        "UNKNOWN_POLICY_VERSION",
                        f"Target policy version {target_version} does not exist",
                    )
                target_hash = str(target["config_hash"])
                self._conn.execute(
                    """
                    UPDATE marsh_policy_state
                    SET active_version = ?, active_config_hash = ?, updated_at_utc = ?
                    WHERE singleton_id = 1
                    """,
                    (int(target["version"]), target_hash, now),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            invalidation = self.cache_registry.publish_config_hash(
                target_hash,
                ("trail_fine_ranker", "flyway_win_rerank", "birding_rank_log"),
            )
            active = self.get_active_policy()
            active["rollback_actor"] = actor
            active["rollback_reason"] = reason
            return active, invalidation

    def list_policy_versions(self) -> list[dict[str, Any]]:
        with self._lock:
            state = self._conn.execute(
                "SELECT active_version FROM marsh_policy_state WHERE singleton_id = 1"
            ).fetchone()
            active_ver = int(state["active_version"]) if state else -1
            rows = self._conn.execute(
                """
                SELECT version, policy_id, config_hash, actor, reason, created_at_utc
                FROM marsh_policy_versions
                ORDER BY version DESC
                """
            ).fetchall()
            return [
                {
                    "version": int(r["version"]),
                    "policy_id": str(r["policy_id"]),
                    "config_hash": str(r["config_hash"]),
                    "actor": str(r["actor"]),
                    "reason": str(r["reason"]),
                    "created_at_utc": str(r["created_at_utc"]),
                    "is_active": int(r["version"]) == active_ver,
                }
                for r in rows
            ]

    def append_rank_slate(
        self,
        slate_id: str,
        request_id: str,
        birder_id: str,
        config_hash: str,
        policy_version: int,
        status: str,
        ood_rejected: bool,
        slate_payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Persist ranked slate bound to its active config_hash and policy_version."""
        now = utc_now_iso()
        serialized = json.dumps(slate_payload, sort_keys=True, ensure_ascii=False)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO marsh_rank_slates
                    (slate_id, request_id, birder_id, config_hash, policy_version,
                     status, ood_rejected, slate_json, created_at_utc)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        slate_id,
                        request_id,
                        birder_id,
                        config_hash,
                        policy_version,
                        status,
                        1 if ood_rejected else 0,
                        serialized,
                        now,
                    ),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return {
            "slate_id": slate_id,
            "request_id": request_id,
            "birder_id": birder_id,
            "config_hash": config_hash,
            "policy_version": policy_version,
            "status": status,
            "ood_rejected": ood_rejected,
            "created_at_utc": now,
            "storage_mode": self.storage_mode,
        }

    def query_rank_slates(
        self,
        limit: int = 20,
        config_hash: str | None = None,
    ) -> list[dict[str, Any]]:
        with self._lock:
            if config_hash:
                rows = self._conn.execute(
                    """
                    SELECT slate_id, request_id, birder_id, config_hash, policy_version,
                           status, ood_rejected, slate_json, created_at_utc
                    FROM marsh_rank_slates
                    WHERE config_hash = ?
                    ORDER BY created_at_utc DESC, slate_id DESC
                    LIMIT ?
                    """,
                    (config_hash, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT slate_id, request_id, birder_id, config_hash, policy_version,
                           status, ood_rejected, slate_json, created_at_utc
                    FROM marsh_rank_slates
                    ORDER BY created_at_utc DESC, slate_id DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            return [
                {
                    "slate_id": str(r["slate_id"]),
                    "request_id": str(r["request_id"]),
                    "birder_id": str(r["birder_id"]),
                    "config_hash": str(r["config_hash"]),
                    "policy_version": int(r["policy_version"]),
                    "status": str(r["status"]),
                    "ood_rejected": bool(r["ood_rejected"]),
                    "slate": json.loads(str(r["slate_json"])),
                    "created_at_utc": str(r["created_at_utc"]),
                }
                for r in rows
            ]

    # ------------------------------------------------------------------
    # Visit route confirmation: shoal quotas, section closures, lists
    # ------------------------------------------------------------------

    def seed_visit_quota(
        self,
        quota_set_id: str,
        payload: dict[str, Any],
        actor: str = "system-bootstrap",
        reason: str = "initial shoal visit quota baseline",
    ) -> dict[str, Any]:
        """Seed version 1 of the effective per-shoal visit quota if absent."""
        config_hash = canonical_config_hash(payload)
        now = utc_now_iso()
        serialized = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                state = self._conn.execute(
                    "SELECT active_version FROM visit_quota_state WHERE singleton_id = 1"
                ).fetchone()
                if state is not None:
                    self._conn.execute("COMMIT")
                    active = self.get_active_visit_quota()
                    assert active is not None
                    return active
                self._conn.execute(
                    """
                    INSERT INTO visit_quota_versions
                    (version, quota_set_id, config_hash, payload_json, actor, reason, created_at_utc)
                    VALUES (1, ?, ?, ?, ?, ?, ?)
                    """,
                    (quota_set_id, config_hash, serialized, actor, reason, now),
                )
                self._conn.execute(
                    """
                    INSERT INTO visit_quota_state
                    (singleton_id, active_version, active_config_hash, updated_at_utc)
                    VALUES (1, 1, ?, ?)
                    """,
                    (config_hash, now),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        active = self.get_active_visit_quota()
        assert active is not None
        return active

    def commit_visit_quota(
        self,
        expected_version: int | None,
        quota_set_id: str,
        payload: dict[str, Any],
        actor: str,
        reason: str,
    ) -> dict[str, Any]:
        """Publish a tightened/updated shoal quota version with optional optimistic lock."""
        config_hash = canonical_config_hash(payload)
        now = utc_now_iso()
        serialized = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                state = self._conn.execute(
                    "SELECT active_version FROM visit_quota_state WHERE singleton_id = 1"
                ).fetchone()
                if state is None:
                    raise MarshStorageError(
                        "VISIT_QUOTA_UNINITIALIZED",
                        "No active shoal quota set stored; seed baseline first",
                    )
                current_version = int(state["active_version"])
                if expected_version is not None and current_version != int(expected_version):
                    raise MarshStorageError(
                        "STALE_SHOAL_QUOTA_VERSION",
                        f"Stale shoal quota version: expected {expected_version}, "
                        f"active is {current_version}",
                    )
                max_row = self._conn.execute(
                    "SELECT COALESCE(MAX(version), 0) AS max_ver FROM visit_quota_versions"
                ).fetchone()
                next_version = int(max_row["max_ver"]) + 1
                self._conn.execute(
                    """
                    INSERT INTO visit_quota_versions
                    (version, quota_set_id, config_hash, payload_json, actor, reason, created_at_utc)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (next_version, quota_set_id, config_hash, serialized, actor, reason, now),
                )
                self._conn.execute(
                    """
                    UPDATE visit_quota_state
                    SET active_version = ?, active_config_hash = ?, updated_at_utc = ?
                    WHERE singleton_id = 1
                    """,
                    (next_version, config_hash, now),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        active = self.get_active_visit_quota()
        assert active is not None
        return active

    def get_active_visit_quota(self) -> dict[str, Any] | None:
        """Return the active shoal quota version and normalized payload."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT v.version, v.quota_set_id, v.config_hash, v.payload_json,
                       v.actor, v.reason, v.created_at_utc
                FROM visit_quota_state s
                JOIN visit_quota_versions v ON v.version = s.active_version
                WHERE s.singleton_id = 1
                """
            ).fetchone()
            if row is None:
                return None
            return {
                "version": int(row["version"]),
                "quota_set_id": str(row["quota_set_id"]),
                "config_hash": str(row["config_hash"]),
                "payload": json.loads(str(row["payload_json"])),
                "actor": str(row["actor"]),
                "reason": str(row["reason"]),
                "created_at_utc": str(row["created_at_utc"]),
                "storage_mode": self.storage_mode,
            }

    def list_visit_quota_versions(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT version, quota_set_id, config_hash, actor, reason, created_at_utc
                FROM visit_quota_versions ORDER BY version DESC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def upsert_section_closure(self, closure: dict[str, Any]) -> dict[str, Any]:
        """Insert or replace a conservation-section closure notice."""
        now = utc_now_iso()
        payload_json = json.dumps(closure, sort_keys=True, ensure_ascii=False)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO visit_section_closures
                (closure_id, section_id, reason, closed_from_utc, reopen_at_utc,
                 status, actor, payload_json, created_at_utc)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(closure_id) DO UPDATE SET
                    section_id = excluded.section_id,
                    reason = excluded.reason,
                    closed_from_utc = excluded.closed_from_utc,
                    reopen_at_utc = excluded.reopen_at_utc,
                    status = excluded.status,
                    actor = excluded.actor,
                    payload_json = excluded.payload_json
                """,
                (
                    closure["closure_id"],
                    closure["section_id"],
                    closure.get("reason", ""),
                    closure["closed_from_utc"],
                    closure.get("reopen_at_utc"),
                    closure.get("status", "ACTIVE"),
                    closure.get("actor", "conservation-operator"),
                    payload_json,
                    closure.get("created_at_utc") or now,
                ),
            )
        return self.get_section_closure(closure["closure_id"]) or closure

    def get_section_closure(self, closure_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM visit_section_closures WHERE closure_id = ?",
                (closure_id,),
            ).fetchone()
            return self._closure_row_to_dict(row) if row is not None else None

    def list_section_closures(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM visit_section_closures ORDER BY created_at_utc DESC, closure_id DESC"
            ).fetchall()
            return [self._closure_row_to_dict(r) for r in rows]

    def set_section_closure_status(self, closure_id: str, status: str) -> dict[str, Any] | None:
        with self._lock:
            self._conn.execute(
                "UPDATE visit_section_closures SET status = ? WHERE closure_id = ?",
                (status, closure_id),
            )
        return self.get_section_closure(closure_id)

    @staticmethod
    def _closure_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "closure_id": str(row["closure_id"]),
            "section_id": str(row["section_id"]),
            "reason": str(row["reason"]),
            "closed_from_utc": str(row["closed_from_utc"]),
            "reopen_at_utc": row["reopen_at_utc"] and str(row["reopen_at_utc"]),
            "status": str(row["status"]),
            "actor": str(row["actor"]),
            "created_at_utc": str(row["created_at_utc"]),
            "payload": json.loads(str(row["payload_json"])),
        }

    def upsert_visit_list(self, list_record: dict[str, Any]) -> dict[str, Any]:
        """Insert or replace a confirmable visit route list snapshot."""
        now = utc_now_iso()
        list_id = str(list_record["list_id"])
        serialized = json.dumps(list_record, sort_keys=True, ensure_ascii=False)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO visit_route_lists
                (list_id, request_id, birder_id, source_slate_id, config_hash,
                 policy_version, status, list_json, last_receipt_id,
                 created_at_utc, updated_at_utc)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(list_id) DO UPDATE SET
                    request_id = excluded.request_id,
                    birder_id = excluded.birder_id,
                    source_slate_id = excluded.source_slate_id,
                    config_hash = excluded.config_hash,
                    policy_version = excluded.policy_version,
                    status = excluded.status,
                    list_json = excluded.list_json,
                    last_receipt_id = excluded.last_receipt_id,
                    updated_at_utc = excluded.updated_at_utc
                """,
                (
                    list_id,
                    str(list_record.get("request_id", "")),
                    str(list_record.get("birder_id", "")),
                    str(list_record.get("source_slate_id", "")),
                    str(list_record.get("config_hash", "")),
                    int(list_record.get("policy_version", 0)),
                    str(list_record.get("status", "READY_FOR_CONFIRMATION")),
                    serialized,
                    str(list_record.get("last_receipt_id", "")),
                    list_record.get("created_at_utc") or now,
                    now,
                ),
            )
        return self.get_visit_list_row(list_id) or {"list_id": list_id}

    def get_visit_list_row(self, list_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM visit_route_lists WHERE list_id = ?",
                (list_id,),
            ).fetchone()
            if row is None:
                return None
            return {
                "list_id": str(row["list_id"]),
                "request_id": str(row["request_id"]),
                "birder_id": str(row["birder_id"]),
                "source_slate_id": str(row["source_slate_id"]),
                "config_hash": str(row["config_hash"]),
                "policy_version": int(row["policy_version"]),
                "status": str(row["status"]),
                "last_receipt_id": str(row["last_receipt_id"] or ""),
                "created_at_utc": str(row["created_at_utc"]),
                "updated_at_utc": str(row["updated_at_utc"]),
                "list": json.loads(str(row["list_json"])),
            }

    def list_visit_list_rows(
        self,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        with self._lock:
            if status:
                rows = self._conn.execute(
                    "SELECT * FROM visit_route_lists WHERE status = ? "
                    "ORDER BY created_at_utc DESC, list_id DESC LIMIT ?",
                    (status, max(1, min(500, int(limit)))),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM visit_route_lists ORDER BY created_at_utc DESC, list_id DESC LIMIT ?",
                    (max(1, min(500, int(limit))),),
                ).fetchall()
            return [self._visit_list_row_to_dict(r) for r in rows]

    @staticmethod
    def _visit_list_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "list_id": str(row["list_id"]),
            "request_id": str(row["request_id"]),
            "birder_id": str(row["birder_id"]),
            "source_slate_id": str(row["source_slate_id"]),
            "config_hash": str(row["config_hash"]),
            "policy_version": int(row["policy_version"]),
            "status": str(row["status"]),
            "last_receipt_id": str(row["last_receipt_id"] or ""),
            "created_at_utc": str(row["created_at_utc"]),
            "updated_at_utc": str(row["updated_at_utc"]),
            "list": json.loads(str(row["list_json"])),
        }

    def atomic_export_json(
        self,
        target_path: str | Path,
        payload: dict[str, Any],
        config_hash: str = "",
    ) -> ExportArtifactResult:
        """Atomically write JSON via NamedTemporaryFile + fsync + os.replace with read-only fallback."""
        dest = Path(target_path)
        tmp_path: Path | None = None
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            serialized = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(dest.parent),
                prefix=".marsh_export_",
                suffix=".tmp",
                delete=False,
            ) as handle:
                tmp_path = Path(handle.name)
                handle.write(serialized)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, dest)
            return ExportArtifactResult(
                exported=True,
                output_path=str(dest),
                storage_mode="ATOMIC_FILE",
                config_hash=config_hash,
            )
        except OSError as exc:
            if tmp_path is not None and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
            return ExportArtifactResult(
                exported=False,
                output_path=str(dest),
                storage_mode="READONLY_FALLBACK",
                error_code="EXPORT_IO_DEGRADED",
                detail=f"{type(exc).__name__}: {exc}",
                config_hash=config_hash,
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()
