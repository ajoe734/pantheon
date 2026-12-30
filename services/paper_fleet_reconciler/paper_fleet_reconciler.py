"""
Paper Runtime Fleet Reconciler

Polls the runtime-manager for active paper RuntimeBindings and maintains
exactly one worker subprocess per binding. Replaces manual docker run.

Reconcile loop (default every 15 s):
  - fetch all bindings from runtime-manager
  - desired = {binding_id: binding  for each active paper binding}
  - for each desired binding missing a live worker  → start subprocess
  - for each tracked worker whose binding is no longer active → terminate
  - for each tracked worker whose process has exited  → restart (up to cap)

HTTP surface (for health checks and state inspection):
  GET /healthz  → 200 if reconciler loop is alive, else 503
  GET /livez    → always 200 (liveness only)
  GET /readyz   → 200 when at least one reconcile cycle has completed
  GET /api/fleet/state  → full reconciler snapshot

Environment variables consumed by the reconciler:
  PANTHEON_RUNTIME_MANAGER_URL      runtime-manager HTTP base URL
  PANTHEON_RUNTIME_MANAGER_TOKEN    bearer token
  RECONCILER_POLL_INTERVAL_SECONDS  reconcile period (default 15)
  RECONCILER_WORKER_BASE_PORT       first port for spawned workers (default 8020)
  RECONCILER_MAX_RESTARTS           per-binding restart cap (default 5)
  RECONCILER_RESTART_BACKOFF_SECONDS base backoff per restart (default 5)
  RECONCILER_DRAIN_TIMEOUT_SECONDS  SIGTERM→SIGKILL timeout (default 10)
  PANTHEON_TELEMETRY_URL            forwarded to each worker
  PANTHEON_SOURCE_INGEST_URL        market-mark source forwarded to each worker
  PANTHEON_PERFORMANCE_MARK_MAX_AGE_SECONDS
                                     maximum accepted market-mark age (default 172800)
  PANTHEON_PERFORMANCE_STATE_ROOT   persistent paper account ledger directory
  SIGNAL_STORE_URL                  forwarded to each worker
  WORKER_SCRIPT_PATH                override path to paper_runtime.py
  HOST / PORT                       reconciler HTTP interface (default 0.0.0.0/8011)
  RECONCILER_LOOP_CONTROLLER_DSN    Loop 9 controller-record database DSN; the
                                     writer is disabled when empty.  Never
                                     forwarded to worker subprocesses.
  RECONCILER_LOOP_WRITE_INTERVAL_SECONDS
                                     minimum gap between controller writes
                                     (default 30)
  RECONCILER_LOOP_LEASE_SECONDS     requested controller lease (default 120);
                                     raised to cover the write gap when smaller
  RECONCILER_LOOP_ID                loop id written (default capital_pool_execution)
"""
from __future__ import annotations

import asyncio
import codecs
import contextlib
from copy import deepcopy
import errno
import hashlib
import importlib
import json
import logging
import math
import os
import re
import socket
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Set, Tuple, Union

import fcntl

from services.execution.lean_runtime.paper_runtime import (
    LifecycleTelemetryOutbox,
    _extract_verified_bridge,
    paper_account_identity,
    paper_account_state_filename,
)
from services.foundation.reliable_delivery import (
    ORPHAN_STALE_TEMP_MIN_AGE_SECONDS,
    _fd_stat_unchanged,
    _is_stale_temp_candidate,
    _open_regular_readonly,
    _read_exact,
    atomic_write_guard,
    atomic_write_text,
    classify_json_object_file,
    extract_stale_temp_target,
    files_byte_identical,
    inspect_json_object_file,
    sweep_stale_temp_siblings,
)
from services.runtime_auth import RuntimeManagerAuthConfig, resolve_runtime_manager_auth

from services.execution.market_snapshot_admission import (
    SnapshotAdmissionDecision,
    admit_market_snapshot,
    parse_rfc3339 as _admission_parse_rfc3339,
    is_taiwan_symbol as _is_taiwan_symbol,
    validate_taiwan_calendar_evidence as _validate_taiwan_calendar_evidence,
)

_HERE = Path(__file__).resolve().parent
_REPO_ROOT = _HERE.parent.parent
_DEFAULT_WORKER_SCRIPT = str(
    _HERE.parent / "execution" / "lean_runtime" / "paper_runtime.py"
)

log = logging.getLogger(__name__)


# Pool safe modes in which runtime-manager allows paused -> active; mirrors
# runtime_manager.service._FORWARD_DEPLOY_ALLOWED_SAFE_MODES.
_RESUME_ALLOWED_SAFE_MODES = frozenset({"normal", "normal_restored"})
_RETIRED_BINDING_STORE_RE = re.compile(
    r"^[A-Za-z0-9._-]+-[0-9a-f]{12}\.json(?:\.lifecycle-outbox\.json(?:\.member-books\.json)?)?$"
)
OUTBOX_TEMP_RECONCILIATION_RECEIPT_SCHEMA = "paper_outbox_temp_reconciliation_receipt.v1"
_KEPT_RETIRED_TEMP_CACHE_MAX_ENTRIES = 1024
_INACTIVE_TEMP_SWEEP_MAX_RETRIES = 5
_INACTIVE_TEMP_SWEEP_MAX_DEFERRED_TARGETS = 1024

_LOOP_CONTROLLER_NAME = "paper-fleet-reconciler"
_LOOP_DEFAULT_ID = "capital_pool_execution"
_LOOP_DEFAULT_WRITE_INTERVAL_SECONDS = 30.0
_LOOP_DEFAULT_LEASE_SECONDS = 120
_LOOP_DESIRED_SOURCE = "runtime-manager.runtime-fleet.desired-state"
_LOOP_ACTUAL_SOURCE = "paper-fleet-reconciler.worker_inventory"
# Env that must never reach a paper_runtime worker subprocess.
_LOOP_WRITER_ENV_KEY = "RECONCILER_LOOP_CONTROLLER_DSN"
_CONTROLLER_ENV_PREFIX = "PANTHEON_CONTROLLER_"
_REGISTRY_READ_ENV_KEYS = (
    "PAPER_RUNTIME_REGISTRY_READ_TOKEN",
    "PAPER_RUNTIME_REGISTRY_READ_TOKEN_FILE",
    "PERSONA_REGISTRY_BASE_URL",
)


def _build_loop_writer(
    *,
    dsn: str,
    tenant_id: str,
    controller_id: str,
    lease_duration_seconds: int,
) -> Any:
    """Build the one process-wide controller writer; None when no DSN is set."""
    if not dsn:
        return None
    module = importlib.import_module("services.loop-control")
    deployment_sha = str(
        os.getenv("PANTHEON_DEPLOYMENT_SHA") or os.getenv("GIT_SHA") or "unknown"
    )
    return module.LoopControllerWriter(
        dsn,
        tenant_id=tenant_id,
        environment=os.getenv("PANTHEON_ENV", "dev"),
        controller_id=controller_id,
        controller_name=_LOOP_CONTROLLER_NAME,
        deployment_sha=deployment_sha,
        lease_duration_seconds=lease_duration_seconds,
    )


def build_loop_truth(
    *,
    desired_binding_ids: Optional[List[str]],
    workers: List[Dict[str, Any]],
    reconciler_id: str,
    cycle_count: int,
    checked_at: str,
) -> Dict[str, Any]:
    """Derive writer fields from values the reconcile cycle already read.

    ``desired_binding_ids`` is None when the desired-state fetch failed.
    Converged means every desired binding has exactly one running worker.
    """
    evidence = [f"paper-fleet://reconcile-cycles/{reconciler_id}/{cycle_count}"]
    if desired_binding_ids is None:
        return {
            "desired_state": None,
            "downstream_actual_state": None,
            "evidence_refs": evidence,
        }
    running: Dict[str, int] = {}
    for worker in workers:
        if worker.get("status") == "running":
            bid = str(worker.get("binding_id") or "")
            running[bid] = running.get(bid, 0) + 1
    unconverged = sorted(
        bid for bid in desired_binding_ids if running.get(bid, 0) != 1
    )
    total = len(desired_binding_ids)
    return {
        "desired_state": {
            "present": total > 0,
            "source": _LOOP_DESIRED_SOURCE,
            "checked_at": checked_at,
            "summary": f"{total} admitted paper binding(s) desired",
        },
        "downstream_actual_state": {
            "status": "ready" if not unconverged else "degraded",
            "source": _LOOP_ACTUAL_SOURCE,
            "checked_at": checked_at,
            "summary": (
                f"{total - len(unconverged)}/{total} desired binding(s) have "
                "exactly one running worker"
            ),
        },
        "evidence_refs": evidence,
        "backlog": len(unconverged),
    }


def _pool_market_symbols(binding: Dict[str, Any]) -> "list[str]":
    """Symbols a multi-underlying pool binding needs; empty for a single-symbol binding."""
    metadata = binding.get("metadata") if isinstance(binding.get("metadata"), dict) else {}
    if _clean_text(binding.get("symbol") or metadata.get("symbol") or ""):
        return []
    raw = binding.get("symbols") or metadata.get("symbols")
    if not isinstance(raw, (list, tuple)):
        return []
    symbols = [_clean_text(s) for s in raw]
    return symbols if len(symbols) > 1 and all(symbols) and len(set(symbols)) == len(symbols) else []


def _is_official_calendar_correction(
    session_adm: Dict[str, Any],
    snapshot: Any,
) -> bool:
    """True when ``snapshot``'s governed Taiwan calendar overturns the automatic stale pause.

    SD-PAPER-01 §7.3: the same event-time data may become legal again only when
    the snapshot is a Taiwan symbol, its calendar validates against the governed
    pins, was fetched after the pause, and explicitly marks as closures every
    weekday session that had "closed" after the paused event date as of the
    pause (at least one), i.e. the very cause of the stale pause.  An unchanged
    or irrelevant calendar, or a non-Taiwan snapshot, never qualifies.
    """
    if str(session_adm.get("reason_code") or "") != "market_input_stale":
        return False
    if not isinstance(snapshot, dict) or not _is_taiwan_symbol(snapshot.get("symbol")):
        return False
    evidence = snapshot.get("calendar_evidence")
    if not isinstance(evidence, dict):
        return False
    ok, _err, norm = _validate_taiwan_calendar_evidence(evidence)
    if not ok or not isinstance(norm, dict):
        return False
    fetched_dt, _ = _admission_parse_rfc3339(evidence.get("fetched_at"), field_name="calendar_fetched_at")
    observed_dt, _ = _admission_parse_rfc3339(session_adm.get("observed_at"), field_name="pause_observed_at")
    event_dt, _ = _admission_parse_rfc3339(session_adm.get("source_event_time"), field_name="pause_event_time")
    if not (fetched_dt and observed_dt and event_dt and fetched_dt > observed_dt):
        return False

    taipei = timezone(timedelta(hours=8))
    event_date = event_dt.astimezone(taipei).date()
    pause_local = observed_dt.astimezone(taipei)
    holidays = norm.get("holidays") or {}
    start, end = norm.get("coverage_start"), norm.get("coverage_end")
    overturned = 0
    day = event_date + timedelta(days=1)
    while day <= pause_local.date():
        if day.weekday() < 5:
            if day == pause_local.date() and (pause_local.hour, pause_local.minute) < (13, 30):
                break  # that day's session had not closed when the pause was decided
            iso = day.isoformat()
            if (start and iso < start) or (end and iso > end) or iso not in holidays:
                return False
            overturned += 1
        day += timedelta(days=1)
    return overturned > 0


def _iso_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_rfc3339(value: Any) -> Optional[datetime]:
    if value in (None, ""):
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _as_float(value: str | None, default: float) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _as_int(value: str | None, default: int) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _binding_state_filename(binding_id: str) -> str:
    """Return a stable filename without allowing binding IDs to shape paths."""
    normalized = re.sub(r"[^A-Za-z0-9._-]+", "-", binding_id).strip("._-")
    slug = (normalized or "binding")[:48]
    digest = hashlib.sha256(binding_id.encode("utf-8")).hexdigest()[:12]
    return f"{slug}-{digest}.json"


def _clean_text(value: Any) -> str:
    return str(value or "").strip()


def validate_executable_binding(binding: Dict[str, Any]) -> Tuple[bool, Optional[str]]:
    """Validate if a paper RuntimeBinding has all required execution fields.
    
    Returns (is_valid, rejection_reason). If non-executable, rejection_reason
    is a typed string describing the missing field.
    """
    if not isinstance(binding, dict):
        return False, "invalid_binding_payload"
    
    required_fields = {
        "binding_id": "missing_binding_id",
        "runtime_id": "missing_runtime_id",
        "artifact_id": "missing_artifact_id",
        "artifact_version": "missing_artifact_version",
        "capital_pool_id": "missing_capital_pool_id",
        "plan_id": "missing_plan_id",
    }
    
    for field, reason in required_fields.items():
        val = binding.get(field)
        if val is None or not str(val).strip():
            return False, reason

    return True, None


def _binding_persona_id(binding: Dict[str, Any]) -> str:
    metadata = binding.get("metadata") if isinstance(binding.get("metadata"), dict) else {}
    candidates = (
        binding.get("persona_id"),
        binding.get("sponsor_persona_id"),
        metadata.get("persona_id"),
        metadata.get("sponsor_persona_id"),
    )
    for candidate in candidates:
        cleaned = _clean_text(candidate)
        if cleaned:
            return cleaned
    return ""


# ---------------------------------------------------------------------------
# Durable, fenced leader lease
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class FencedLease:
    acquired: bool
    token: int
    expires_at_ms: int


class RedisFencedLeaderStore:
    """Atomic Redis leader lease with a monotonically increasing fence token."""

    kind = "redis_fenced_leader_store"

    _ACQUIRE_OR_RENEW_LUA = """
local clock = redis.call('TIME')
local now_ms = (tonumber(clock[1]) * 1000) + math.floor(tonumber(clock[2]) / 1000)
local holder = redis.call('HGET', KEYS[1], 'holder')
local token = tonumber(redis.call('HGET', KEYS[1], 'token') or '0')
local expires_at_ms = tonumber(redis.call('HGET', KEYS[1], 'expires_at_ms') or '0')
local requested_token = tonumber(ARGV[2] or '0')
local ttl_ms = tonumber(ARGV[3])

if holder == ARGV[1] and token == requested_token and expires_at_ms > now_ms then
  expires_at_ms = now_ms + ttl_ms
  redis.call('HSET', KEYS[1], 'expires_at_ms', expires_at_ms)
  redis.call('PEXPIRE', KEYS[1], ttl_ms * 2)
  return {1, token, expires_at_ms}
end

if (not holder) or expires_at_ms <= now_ms then
  token = redis.call('INCR', KEYS[2])
  expires_at_ms = now_ms + ttl_ms
  redis.call(
    'HSET', KEYS[1],
    'holder', ARGV[1],
    'token', token,
    'expires_at_ms', expires_at_ms
  )
  redis.call('PEXPIRE', KEYS[1], ttl_ms * 2)
  return {1, token, expires_at_ms}
end

return {0, token, expires_at_ms}
"""

    _VALIDATE_LUA = """
local clock = redis.call('TIME')
local now_ms = (tonumber(clock[1]) * 1000) + math.floor(tonumber(clock[2]) / 1000)
local holder = redis.call('HGET', KEYS[1], 'holder')
local token = tonumber(redis.call('HGET', KEYS[1], 'token') or '0')
local expires_at_ms = tonumber(redis.call('HGET', KEYS[1], 'expires_at_ms') or '0')
if holder == ARGV[1] and token == tonumber(ARGV[2]) and expires_at_ms > now_ms then
  return 1
end
return 0
"""

    _RELEASE_LUA = """
local holder = redis.call('HGET', KEYS[1], 'holder')
local token = tonumber(redis.call('HGET', KEYS[1], 'token') or '0')
if holder == ARGV[1] and token == tonumber(ARGV[2]) then
  redis.call('DEL', KEYS[1])
  return 1
end
return 0
"""

    def __init__(
        self,
        client: Any,
        *,
        lease_key: str = "pantheon:paper-fleet-reconciler:leader",
    ) -> None:
        self._client = client
        self._lease_key = lease_key
        self._counter_key = f"{lease_key}:fence-counter"

    def acquire_or_renew(
        self,
        holder: str,
        current_token: int,
        ttl_seconds: float,
    ) -> FencedLease:
        result = self._client.eval(
            self._ACQUIRE_OR_RENEW_LUA,
            2,
            self._lease_key,
            self._counter_key,
            holder,
            int(current_token),
            max(int(ttl_seconds * 1000), 100),
        )
        return FencedLease(
            acquired=bool(int(result[0])),
            token=int(result[1]),
            expires_at_ms=int(result[2]),
        )

    def validate(self, holder: str, token: int) -> bool:
        return bool(
            int(
                self._client.eval(
                    self._VALIDATE_LUA,
                    1,
                    self._lease_key,
                    holder,
                    int(token),
                )
            )
        )

    def release(self, holder: str, token: int) -> bool:
        return bool(
            int(
                self._client.eval(
                    self._RELEASE_LUA,
                    1,
                    self._lease_key,
                    holder,
                    int(token),
                )
            )
        )


class FileFencedLeaderStore:
    """Process-safe file lease for single-host deployments and tests."""

    kind = "file_fenced_leader_store"

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)
        self._lock_path = self._path.with_name(f"{self._path.name}.lock")
        sweep_stale_temp_siblings(self._path)

    def _read(self) -> Dict[str, Any]:
        try:
            payload = json.loads(self._path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return {}
        return payload if isinstance(payload, dict) else {}

    def _write(self, payload: Dict[str, Any]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(self._path, json.dumps(payload, sort_keys=True))

    def _locked(self):
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = self._lock_path.open("a+", encoding="utf-8")
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        return handle

    def acquire_or_renew(
        self,
        holder: str,
        current_token: int,
        ttl_seconds: float,
    ) -> FencedLease:
        lock_handle = self._locked()
        try:
            now_ms = int(time.time() * 1000)
            data = self._read()
            stored_holder = str(data.get("holder") or "")
            stored_token = int(data.get("token") or 0)
            expires_at_ms = int(data.get("expires_at_ms") or 0)
            if (
                stored_holder == holder
                and stored_token == int(current_token)
                and expires_at_ms > now_ms
            ):
                expires_at_ms = now_ms + max(int(ttl_seconds * 1000), 100)
                self._write(
                    {
                        "holder": holder,
                        "token": stored_token,
                        "expires_at_ms": expires_at_ms,
                    }
                )
                return FencedLease(True, stored_token, expires_at_ms)
            if not stored_holder or expires_at_ms <= now_ms:
                next_token = stored_token + 1
                expires_at_ms = now_ms + max(int(ttl_seconds * 1000), 100)
                self._write(
                    {
                        "holder": holder,
                        "token": next_token,
                        "expires_at_ms": expires_at_ms,
                    }
                )
                return FencedLease(True, next_token, expires_at_ms)
            return FencedLease(False, stored_token, expires_at_ms)
        finally:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
            lock_handle.close()

    def validate(self, holder: str, token: int) -> bool:
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_handle = self._lock_path.open("a+", encoding="utf-8")
        locked = False
        try:
            try:
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except BlockingIOError:
                # Avoid AB-BA deadlock when the leader file shares a directory
                # with a cleaner holding atomic_write_guard; _write() uses
                # atomic_write_text rename so direct read is atomic.
                pass
            data = self._read()
            return (
                str(data.get("holder") or "") == holder
                and int(data.get("token") or 0) == int(token)
                and int(data.get("expires_at_ms") or 0) > int(time.time() * 1000)
            )
        finally:
            if locked:
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
            lock_handle.close()

    def release(self, holder: str, token: int) -> bool:
        lock_handle = self._locked()
        try:
            data = self._read()
            if (
                str(data.get("holder") or "") != holder
                or int(data.get("token") or 0) != int(token)
            ):
                return False
            self._write(
                {
                    "holder": "",
                    "token": int(token),
                    "expires_at_ms": 0,
                }
            )
            return True
        finally:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
            lock_handle.close()


class InMemoryFencedLeaderStore:
    """Thread-safe unit-test backend; production uses Redis or a locked file."""

    kind = "memory_fenced_leader_store"

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state: Dict[str, Any] = {}

    def acquire_or_renew(
        self,
        holder: str,
        current_token: int,
        ttl_seconds: float,
    ) -> FencedLease:
        with self._lock:
            now_ms = int(time.time() * 1000)
            stored_holder = str(self._state.get("holder") or "")
            stored_token = int(self._state.get("token") or 0)
            expires_at_ms = int(self._state.get("expires_at_ms") or 0)
            if (
                stored_holder == holder
                and stored_token == int(current_token)
                and expires_at_ms > now_ms
            ):
                expires_at_ms = now_ms + max(int(ttl_seconds * 1000), 100)
                self._state["expires_at_ms"] = expires_at_ms
                return FencedLease(True, stored_token, expires_at_ms)
            if not stored_holder or expires_at_ms <= now_ms:
                stored_token += 1
                expires_at_ms = now_ms + max(int(ttl_seconds * 1000), 100)
                self._state = {
                    "holder": holder,
                    "token": stored_token,
                    "expires_at_ms": expires_at_ms,
                }
                return FencedLease(True, stored_token, expires_at_ms)
            return FencedLease(False, stored_token, expires_at_ms)

    def validate(self, holder: str, token: int) -> bool:
        with self._lock:
            return (
                str(self._state.get("holder") or "") == holder
                and int(self._state.get("token") or 0) == int(token)
                and int(self._state.get("expires_at_ms") or 0)
                > int(time.time() * 1000)
            )

    def release(self, holder: str, token: int) -> bool:
        with self._lock:
            if (
                str(self._state.get("holder") or "") != holder
                or int(self._state.get("token") or 0) != int(token)
            ):
                return False
            self._state["holder"] = ""
            self._state["expires_at_ms"] = 0
            return True


def _coerce_leader_store(store: Any | None) -> Any | None:
    if store is None:
        return None
    if all(hasattr(store, method) for method in ("acquire_or_renew", "validate", "release")):
        return store
    if isinstance(store, (str, Path)):
        return FileFencedLeaderStore(store)
    if hasattr(store, "eval"):
        return RedisFencedLeaderStore(store)
    raise TypeError("leader_store must be a fenced Redis/file lease backend")


# ---------------------------------------------------------------------------
# Worker entry
# ---------------------------------------------------------------------------

@dataclass
class WorkerEntry:
    binding_id: str
    runtime_id: str
    capital_pool_id: str
    port: int
    process: Any  # subprocess.Popen | None
    started_at: str
    monitoring_session_id: Optional[str] = None
    restart_count: int = 0
    last_exit_code: Optional[int] = None
    last_error: Optional[str] = None
    status: str = "running"  # running | dead | restarting | stopped
    dead_at: Optional[float] = None  # time.monotonic() when process last exited
    last_heartbeat_at: Optional[str] = None
    heartbeat_status: Optional[str] = None
    fence_token: Optional[int] = None


# ---------------------------------------------------------------------------
# Reconciler
# ---------------------------------------------------------------------------

class SourceSnapshotUnavailable(Exception):
    """Source snapshot read failed in transport (not 'no snapshot')."""

    def __init__(self, symbol: str, cause: BaseException) -> None:
        super().__init__(f"{symbol}: {type(cause).__name__}: {cause}")
        self.symbol = symbol
        self.cause = cause


class PaperFleetReconciler:
    """Maintain one worker subprocess per active paper RuntimeBinding."""

    def __init__(
        self,
        *,
        runtime_manager_url: Optional[str] = None,
        runtime_manager_token: Optional[str] = None,
        poll_interval_seconds: Optional[float] = None,
        worker_base_port: Optional[int] = None,
        max_restarts: Optional[int] = None,
        restart_backoff_seconds: Optional[float] = None,
        drain_timeout_seconds: Optional[float] = None,
        worker_script_path: Optional[str] = None,
        telemetry_api_url: Optional[str] = None,
        telemetry_service_token: Optional[str] = None,
        telemetry_tenant_id: Optional[str] = None,
        source_ingest_url: Optional[str] = None,
        performance_mark_max_age_seconds: Optional[int] = None,
        performance_state_root: Optional[str] = None,
        monitoring_session_store_path: Optional[str] = None,
        monitoring_heartbeat_stale_after_seconds: Optional[int] = None,
        leader_store: Optional[Any] = None,
        leader_lease_ttl_seconds: Optional[float] = None,
        reconciler_id: Optional[str] = None,
        store: Optional[Any] = None,
        extra_env: Optional[Dict[str, str]] = None,
        market_input_bootstrap_grace_seconds: Optional[float] = None,
        loop_writer: Optional[Any] = None,
    ) -> None:
        self._store = store
        self._url = (
            runtime_manager_url
            or os.getenv("PANTHEON_RUNTIME_MANAGER_URL", "")
        ).rstrip("/")
        self._explicit_runtime_manager_token = (
            str(runtime_manager_token).strip()
            if runtime_manager_token is not None and str(runtime_manager_token).strip()
            else None
        )
        self._runtime_manager_auth: RuntimeManagerAuthConfig = (
            resolve_runtime_manager_auth(token=self._explicit_runtime_manager_token)
        )
        self._poll_interval = poll_interval_seconds or _as_float(
            os.getenv("RECONCILER_POLL_INTERVAL_SECONDS"), 15.0
        )
        self._worker_base_port = worker_base_port or _as_int(
            os.getenv("RECONCILER_WORKER_BASE_PORT"), 8020
        )
        self._max_restarts = max_restarts if max_restarts is not None else _as_int(
            os.getenv("RECONCILER_MAX_RESTARTS"), 5
        )
        self._restart_backoff = restart_backoff_seconds or _as_float(
            os.getenv("RECONCILER_RESTART_BACKOFF_SECONDS"), 5.0
        )
        self._drain_timeout = drain_timeout_seconds or _as_float(
            os.getenv("RECONCILER_DRAIN_TIMEOUT_SECONDS"), 10.0
        )
        self._worker_script = worker_script_path or os.getenv(
            "WORKER_SCRIPT_PATH", _DEFAULT_WORKER_SCRIPT
        )
        self._telemetry_url = (
            telemetry_api_url
            or os.getenv("PANTHEON_TELEMETRY_API_URL", "")
            or os.getenv("PANTHEON_TELEMETRY_URL", "")
        ).rstrip("/")
        self._telemetry_service_token = (
            telemetry_service_token
            if telemetry_service_token is not None
            else os.getenv("PANTHEON_TELEMETRY_SERVICE_TOKEN", "")
        ).strip()
        self._telemetry_tenant_id = (
            telemetry_tenant_id
            if telemetry_tenant_id is not None
            else os.getenv("PANTHEON_TENANT_ID", "default")
        ).strip()
        self._source_ingest_url = (
            source_ingest_url
            or os.getenv("PANTHEON_SOURCE_INGEST_URL", "")
            or os.getenv("PANTHEON_SOURCE_INGEST_API_URL", "")
        ).rstrip("/")
        mark_max_age = (
            performance_mark_max_age_seconds
            if performance_mark_max_age_seconds is not None
            else _as_int(
                os.getenv("PANTHEON_PERFORMANCE_MARK_MAX_AGE_SECONDS"),
                172800,
            )
        )
        self._performance_mark_max_age_seconds = max(int(mark_max_age), 1)
        is_dev = str(os.getenv("PANTHEON_ENV", "")).strip().lower() == "dev"
        default_grace = 120.0 if is_dev else 0.0
        grace_seconds = (
            market_input_bootstrap_grace_seconds
            if market_input_bootstrap_grace_seconds is not None
            else _as_float(
                os.getenv("PANTHEON_MARKET_INPUT_BOOTSTRAP_GRACE_SECONDS"),
                default_grace,
            )
        )
        self._market_input_bootstrap_grace_seconds = max(float(grace_seconds), 0.0)
        self._performance_state_root = Path(
            performance_state_root
            or os.getenv("PANTHEON_PERFORMANCE_STATE_ROOT", "")
            or "/data/runtime/paper-performance"
        )
        store_path = (
            monitoring_session_store_path
            or os.getenv("PANTHEON_PAPER_RUNTIME_MONITORING_SESSION_STORE", "")
            or os.getenv("PAPER_RUNTIME_MONITORING_SESSION_STORE", "")
        )
        self._monitoring_session_store_path = Path(store_path) if store_path else None
        if self._monitoring_session_store_path is not None:
            sweep_stale_temp_siblings(self._monitoring_session_store_path)
        self._inactive_temp_sweep_fence: Optional[int] = None
        self._inactive_temp_sweep_retry_fence: Optional[int] = None
        self._inactive_temp_sweep_retries: int = 0
        self._inactive_temp_sweep_deferred_targets: Set[str] = set()
        self._kept_retired_temp_cache: Dict[str, tuple[Any, ...]] = {}
        stale_after = (
            monitoring_heartbeat_stale_after_seconds
            if monitoring_heartbeat_stale_after_seconds is not None
            else _as_int(
                os.getenv("RECONCILER_MONITORING_HEARTBEAT_STALE_SECONDS")
                or os.getenv("TELEMETRY_RUNTIME_HEARTBEAT_STALE_SECONDS"),
                90,
            )
        )
        self._monitoring_heartbeat_stale_after = max(int(stale_after), 1)
        self._extra_env: Dict[str, str] = dict(extra_env or {})

        # Leader ownership fails closed until a durable backend grants a
        # monotonically fenced lease.  Unit tests opt into the explicit
        # InMemoryFencedLeaderStore; the production singleton always uses Redis
        # (or an explicitly configured locked file backend).
        self._reconciler_id = reconciler_id or f"reconciler-{uuid.uuid4().hex[:8]}"
        # The DSN-built writer's controller_id uses _reconciler_id, so it must
        # be set first; earlier the AttributeError silently disabled the writer.
        self._init_loop_writer(loop_writer)
        self._is_leader = False
        self._leader_store = _coerce_leader_store(leader_store)
        self._leader_lease_ttl = max(
            float(
                leader_lease_ttl_seconds
                if leader_lease_ttl_seconds is not None
                else _as_float(os.getenv("RECONCILER_LEADER_LEASE_TTL_SECONDS"), 30.0)
            ),
            0.1,
        )
        self._fence_token = 0
        self._lease_expires_at_ms = 0

        self._lock = threading.RLock()
        self._safe_mode_skip_logged: set[tuple[str, str]] = set()
        self._workers: Dict[str, WorkerEntry] = {}
        self._monitoring_sessions: Dict[str, Dict[str, Any]] = {}
        self._used_ports: set[int] = set()
        self._reconcile_thread: Optional[threading.Thread] = None
        self._shutdown = threading.Event()
        self._started_at = _iso_now()
        self._cycle_count = 0
        self._last_reconcile_at: Optional[str] = None
        self._last_error: Optional[str] = None
        # Last successfully read Source snapshot per symbol, and consecutive
        # transport-failure counts (read unavailable != no snapshot).
        self._source_snapshot_cache: Dict[str, Dict[str, Any]] = {}
        self._source_unavailable_counts: Dict[str, int] = {}
        self._source_unavailable_errors: Dict[str, str] = {}
        self._last_resolve_unavailable = False
        self._monitoring_last_error: Optional[str] = None
        self._load_monitoring_sessions()
        self._publish_snapshot()

    @property
    def reconciler_id(self) -> str:
        return self._reconciler_id

    @property
    def is_leader(self) -> bool:
        with self._lock:
            return self._is_leader

    def try_acquire_lease(self, leader_store: Any | None = None) -> bool:
        """Atomically acquire or renew the reconciler's token-fenced lease."""
        with self._lock:
            if leader_store is not None:
                self._leader_store = _coerce_leader_store(leader_store)
            store = self._leader_store
            if store is None:
                self._is_leader = False
                self._last_error = "durable fenced leader store is not configured"
                self._publish_snapshot()
                return False
            try:
                lease = store.acquire_or_renew(
                    self._reconciler_id,
                    self._fence_token,
                    self._leader_lease_ttl,
                )
            except Exception as exc:  # noqa: BLE001 - lease failure must fail closed
                self._is_leader = False
                self._last_error = f"leader lease unavailable: {type(exc).__name__}: {exc}"
                self._publish_snapshot()
                return False
            self._is_leader = bool(lease.acquired)
            if self._is_leader:
                self._fence_token = int(lease.token)
                self._lease_expires_at_ms = int(lease.expires_at_ms)
            self._publish_snapshot()
            return self._is_leader

    def _has_current_fence(self) -> bool:
        store = self._leader_store
        if store is None or not self._is_leader or self._fence_token <= 0:
            return False
        try:
            return bool(store.validate(self._reconciler_id, self._fence_token))
        except Exception:  # noqa: BLE001 - any ambiguity fails closed
            return False

    def _require_current_fence(self) -> None:
        if not self.try_acquire_lease():
            raise RuntimeError("reconciler lost fenced leader ownership")

    def _demote_and_stop_workers(self) -> None:
        with self._lock:
            self._is_leader = False
            self._inactive_temp_sweep_retry_fence = None
            self._inactive_temp_sweep_retries = 0
            self._inactive_temp_sweep_deferred_targets.clear()
            for binding_id in list(self._workers):
                self._terminate_worker(
                    binding_id,
                    reason="reconciler lost fenced leader lease",
                    enforce_fence=False,
                )
            self._publish_snapshot()

    # ------------------------------------------------------------------
    # Loop 9 controller truth (leader only)
    # ------------------------------------------------------------------

    def _init_loop_writer(self, loop_writer: Any) -> None:
        self._loop_id = os.getenv("RECONCILER_LOOP_ID") or _LOOP_DEFAULT_ID
        self._loop_write_interval = max(
            _as_float(
                os.getenv("RECONCILER_LOOP_WRITE_INTERVAL_SECONDS"),
                _LOOP_DEFAULT_WRITE_INTERVAL_SECONDS,
            ),
            0.0,
        )
        # The lease must outlive the longest gap between two writes: the
        # throttle interval or the poll period, whichever is larger.
        longest_gap = max(self._loop_write_interval, self._poll_interval)
        self._loop_lease_seconds = max(
            _as_int(
                os.getenv("RECONCILER_LOOP_LEASE_SECONDS"),
                _LOOP_DEFAULT_LEASE_SECONDS,
            ),
            int(longest_gap) + 1,
        )
        self._loop_last_write_monotonic: Optional[float] = None
        if loop_writer is not None:
            self._loop_writer = loop_writer
            return
        try:
            self._loop_writer = _build_loop_writer(
                dsn=os.getenv(_LOOP_WRITER_ENV_KEY, "").strip(),
                tenant_id=self._telemetry_tenant_id or "default",
                controller_id=os.getenv("PANTHEON_CONTROLLER_ID")
                or f"{self._reconciler_id}:{socket.gethostname()}:{os.getpid()}",
                lease_duration_seconds=self._loop_lease_seconds,
            )
        except Exception as exc:  # noqa: BLE001 - writer must not stop reconciling
            log.warning("loop controller writer disabled: %s", exc)
            self._loop_writer = None

    def _publish_loop_truth(
        self,
        desired: Optional[Dict[str, Dict[str, Any]]],
        *,
        failure_reason: Optional[str] = None,
    ) -> None:
        """Leader-only, throttled controller write; never raises."""
        writer = self._loop_writer
        if writer is None or not self._is_leader:
            return
        now = time.monotonic()
        last = self._loop_last_write_monotonic
        if last is not None and now - last < self._loop_write_interval:
            return
        try:
            with self._lock:
                workers = self._snapshot()["workers"] if desired is not None else []
            truth = build_loop_truth(
                desired_binding_ids=(
                    sorted(desired) if desired is not None else None
                ),
                workers=workers,
                reconciler_id=self._reconciler_id,
                cycle_count=self._cycle_count + 1,
                checked_at=_iso_now(),
            )
            if desired is None:
                coro = writer.record_failure(
                    loop_id=self._loop_id,
                    reason=failure_reason or "fleet desired state fetch failed",
                    **truth,
                )
            else:
                coro = writer.record_success(
                    loop_id=self._loop_id,
                    summary="reconcile cycle completed",
                    **truth,
                )
            asyncio.run(coro)
            self._loop_last_write_monotonic = now
        except Exception as exc:  # noqa: BLE001
            log.warning("failed to write loop controller record: %s", exc)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        if self._reconcile_thread is not None:
            return
        self._reconcile_thread = threading.Thread(
            target=self._run_loop, daemon=True, name="fleet-reconciler-loop"
        )
        self._reconcile_thread.start()
        log.info("fleet reconciler started; poll_interval=%.1fs", self._poll_interval)

    def stop(self) -> None:
        log.info("fleet reconciler stopping")
        self._shutdown.set()
        if self._reconcile_thread is not None:
            self._reconcile_thread.join(timeout=max(self._drain_timeout, 5.0))
        with self._lock:
            for binding_id in list(self._workers):
                self._terminate_worker(
                    binding_id,
                    reason="reconciler shutdown",
                    enforce_fence=False,
                )
            if self._leader_store is not None and self._fence_token > 0:
                try:
                    self._leader_store.release(
                        self._reconciler_id,
                        self._fence_token,
                    )
                except Exception:  # noqa: BLE001 - expiry remains the failover path
                    pass
            self._is_leader = False
            self._publish_snapshot()

    # ------------------------------------------------------------------
    # Reconcile
    # ------------------------------------------------------------------

    def reconcile_once(self, leader_store: Any | None = None) -> Dict[str, Any]:
        """Run one reconcile cycle. Returns a snapshot of the fleet state."""
        try:
            return self._reconcile_once(leader_store)
        finally:
            self._publish_snapshot()

    def _reconcile_once(self, leader_store: Any | None = None) -> Dict[str, Any]:
        if not self.try_acquire_lease(leader_store):
            log.info("reconciler %s is follower; skipping worker spawn cycle", self._reconciler_id)
            self._demote_and_stop_workers()
            return self.snapshot()
        original_fence = self._fence_token

        fleet = self._fetch_fleet_state()
        if fleet is None:
            self._publish_loop_truth(None, failure_reason=self._last_error)
        # fleet is None when the fetch failed — must not evict existing workers
        # in that case, since we have no reliable picture of desired state.
        bindings = fleet[0] if fleet is not None else None
        excluded_ids = set(fleet[1]) if fleet is not None and len(fleet) > 1 else set()
        raw_excluded = list(fleet[2]) if fleet is not None and len(fleet) > 2 else []

        runtime_summaries = (
            self._fetch_runtime_summaries()
            if bindings is not None
            else None
        )
        if not self._cleanup_fence_valid(
            require_fence=True,
            expected_fence=original_fence,
        ):
            self._demote_and_stop_workers()
            return self.snapshot()

        with self._lock:
            # Poll live processes for exit — always run, even on fetch failure
            for binding_id, entry in list(self._workers.items()):
                if entry.process is None or entry.status in ("stopped", "dead"):
                    continue
                rc = entry.process.poll()
                if rc is not None:
                    entry.last_exit_code = rc
                    entry.status = "dead"
                    entry.dead_at = time.monotonic()
                    # Free the port so the restart can allocate a clean one
                    self._free_port(entry.port)
                    entry.port = 0
                    self._publish_snapshot()
                    self._end_monitoring_session(
                        entry.monitoring_session_id,
                        reason="worker_exit",
                    )
                    log.warning(
                        "worker for binding %s exited with code %d (restarts=%d)",
                        binding_id,
                        rc,
                        entry.restart_count,
                    )

            if bindings is not None:
                unadmitted_grace_binding_ids: set[str] = set()
                # 1. Admission defense on active bindings (SD-PAPER-01 §7.2)
                for binding in list(bindings):
                    binding_id = str(binding.get("binding_id") or "")
                    decision = self._check_market_admission(binding)
                    if decision is not None and not decision.admitted:
                        is_within_grace = False
                        effective_at_str = (
                            binding.get("effective_at")
                            or (binding.get("metadata") or {}).get("effective_at")
                            or binding.get("created_at")
                        )
                        if self._market_input_bootstrap_grace_seconds > 0 and effective_at_str:
                            eff_dt, eff_err = _admission_parse_rfc3339(effective_at_str, field_name="effective_at")
                            if not eff_err and eff_dt is not None:
                                now_dt = datetime.now(timezone.utc)
                                age_since_effective = (now_dt - eff_dt).total_seconds()
                                if 0 <= age_since_effective < self._market_input_bootstrap_grace_seconds:
                                    is_within_grace = True

                        if is_within_grace:
                            log.info(
                                "deferring pause for binding %s: within market bootstrap grace period (%.1fs < %.1fs) for %s (%s)",
                                binding_id,
                                age_since_effective,
                                self._market_input_bootstrap_grace_seconds,
                                decision.reason_code,
                                decision.detail,
                            )
                            unadmitted_grace_binding_ids.add(binding_id)
                            if binding_id in self._workers:
                                self._terminate_worker(
                                    binding_id,
                                    reason=f"worker deferred pending market admission: {decision.reason_code}",
                                )
                            continue

                        log.warning(
                            "pausing active binding %s due to market admission rejection (%s: %s)",
                            binding_id,
                            decision.reason_code,
                            decision.detail,
                        )
                        metadata = binding.get("metadata") if isinstance(binding.get("metadata"), dict) else {}
                        policy = binding.get("market_data_policy") or metadata.get("market_data_policy") or {}
                        max_age = int(
                            policy.get("max_age_seconds")
                            or self._performance_mark_max_age_seconds
                            or 86400
                        )
                        pause_cmd_ref = f"cmd-stale-pause-{binding_id}-{uuid.uuid4().hex[:8]}"
                        stale_patch = {
                            "session_admission": {
                                "reason_code": decision.reason_code or "market_input_stale",
                                "source_snapshot_id": decision.snapshot_id,
                                "source_event_time": decision.event_time,
                                "observed_at": _iso_now(),
                                "max_age_seconds": max_age,
                                "pause_command_ref": pause_cmd_ref,
                                "resume_snapshot_id": None,
                                "resumed_at": None,
                            }
                        }
                        # active -> pending_pause -> paused
                        self._transition_binding(binding_id, "pending_pause", metadata_patch=stale_patch)
                        self._transition_binding(binding_id, "paused", metadata_patch=stale_patch)
                        self._terminate_worker(binding_id, reason=f"paused due to {decision.reason_code}")
                        bindings.remove(binding)
                        excluded_ids.add(binding_id)
                        binding["status"] = "paused"
                        binding.setdefault("metadata", {})["session_admission"] = stale_patch["session_admission"]
                        raw_excluded.append(binding)

                # 2. Resume defense on paused bindings (SD-PAPER-01 §7.3)
                for eb in list(raw_excluded):
                    if isinstance(eb, dict) and eb.get("status") == "paused":
                        binding_id = str(eb.get("binding_id") or "")
                        metadata = eb.get("metadata") if isinstance(eb.get("metadata"), dict) else {}
                        session_adm = metadata.get("session_admission")
                        # Auto-resume any reconciler-driven admission pause (market_input_* —
                        # covers both an existing snapshot going stale and no snapshot ever
                        # having been admitted, e.g. market_input_missing on a never-provisioned
                        # connector) — never auto-resume operator pauses, which use a distinct
                        # non-"market_input_" reason_code (operator_requested_pause).
                        pause_reason = str(session_adm.get("reason_code") or "") if isinstance(session_adm, dict) else ""
                        if isinstance(session_adm, dict) and pause_reason.startswith("market_input_"):
                            pool_safe_mode = str(eb.get("safe_mode") or "")
                            if pool_safe_mode and pool_safe_mode not in _RESUME_ALLOWED_SAFE_MODES:
                                # runtime-manager would answer 409; do not ask.
                                skip_key = (binding_id, pool_safe_mode)
                                if skip_key not in self._safe_mode_skip_logged:
                                    self._safe_mode_skip_logged.add(skip_key)
                                    log.info(
                                        "skipping resume of paused binding %s: pool safe_mode=%s blocks activation",
                                        binding_id,
                                        pool_safe_mode,
                                    )
                                continue
                            paused_snap_id = session_adm.get("source_snapshot_id")
                            paused_time_str = session_adm.get("source_event_time")
                            self._last_resolve_unavailable = False
                            resume_snapshot = self._resolve_market_snapshot(eb)
                            if self._last_resolve_unavailable:
                                # Never resume on an unavailable read.
                                continue
                            decision = self._check_market_admission(eb, snapshot=resume_snapshot)
                            if decision is not None and decision.admitted:
                                paused_dt, _ = _admission_parse_rfc3339(paused_time_str, field_name="paused_event_time")
                                new_dt, _ = _admission_parse_rfc3339(decision.event_time, field_name="new_event_time")
                                is_different_snap = (decision.snapshot_id != paused_snap_id) if (decision.snapshot_id and paused_snap_id) else True
                                # No prior admitted event_time (e.g. paused for
                                # market_input_missing, which never recorded one) means
                                # there is nothing stale to compare against — any freshly
                                # admitted snapshot is unambiguously newer than "no data".
                                is_later_time = (new_dt > paused_dt) if new_dt and paused_dt else bool(new_dt) and paused_dt is None

                                # Official calendar correction: the same event_time may
                                # resume only a distinct snapshot whose governed calendar
                                # post-dates the automatic stale pause (never older data).
                                is_calendar_correction = bool(
                                    new_dt
                                    and paused_dt
                                    and new_dt == paused_dt
                                    and _is_official_calendar_correction(session_adm, resume_snapshot)
                                )

                                if is_different_snap and (is_later_time or is_calendar_correction):
                                    log.info(
                                        "resuming paused binding %s: new admitted snapshot %s (event_time=%s > %s)",
                                        binding_id,
                                        decision.snapshot_id,
                                        decision.event_time,
                                        paused_time_str,
                                    )
                                    resume_patch = {
                                        "session_admission": {
                                            "resume_snapshot_id": decision.snapshot_id,
                                            "resumed_at": _iso_now(),
                                        }
                                    }
                                    # paused -> active
                                    if self._transition_binding(binding_id, "active", metadata_patch=resume_patch):
                                        eb["status"] = "active"
                                        eb.setdefault("metadata", {})["session_admission"].update(resume_patch["session_admission"])
                                        if binding_id in excluded_ids:
                                            excluded_ids.remove(binding_id)
                                        bindings.append(eb)
                                        raw_excluded.remove(eb)

                desired: Dict[str, Dict[str, Any]] = {
                    b["binding_id"]: b for b in bindings
                }
                self._reap_stale_monitoring_sessions(runtime_summaries)

                # Start workers for new or dead-but-desired active bindings
                for binding_id, binding in desired.items():
                    if binding_id in unadmitted_grace_binding_ids:
                        continue
                    if binding_id not in self._workers:
                        if not self._start_worker(binding):
                            self._demote_and_stop_workers()
                            self._cycle_count += 1
                            self._last_reconcile_at = _iso_now()
                            return self._snapshot()
                    elif self._workers[binding_id].status == "dead":
                        entry = self._workers[binding_id]
                        # SIGKILL (exit 137) signals an infrastructure disruption
                        # such as OOM or a compose recreate that killed workers
                        # while the reconciler kept running.  Do not count these
                        # against the application-failure restart cap so the fleet
                        # recovers automatically after a deploy event.
                        is_sigkill = entry.last_exit_code == 137
                        effective_restarts = 0 if is_sigkill else entry.restart_count
                        if effective_restarts < self._max_restarts:
                            backoff = effective_restarts * self._restart_backoff
                            ready = (
                                entry.dead_at is None
                                or time.monotonic() >= entry.dead_at + backoff
                            )
                            if ready:
                                if not self._start_worker(
                                    binding,
                                    restart_count=effective_restarts + 1,
                                ):
                                    self._demote_and_stop_workers()
                                    self._cycle_count += 1
                                    self._last_reconcile_at = _iso_now()
                                    return self._snapshot()
                        else:
                            log.warning(
                                "binding %s: restart cap reached (%d), not restarting",
                                binding_id,
                                self._max_restarts,
                            )

                # Stop workers for excluded bindings (paused/retired) first,
                # then any remaining workers no longer in the desired fleet.
                for binding_id in list(self._workers):
                    if binding_id in excluded_ids:
                        self._terminate_worker(
                            binding_id,
                            reason="binding excluded from fleet (paused or retired)",
                        )
                    elif binding_id not in desired:
                        self._terminate_worker(
                            binding_id,
                            reason="binding no longer in fleet desired state",
                        )

                active_worker_ids = {
                    bid for bid, w in self._workers.items()
                    if w.status != "stopped"
                    and (w.process is None or w.process.poll() is None)
                }
                if not self._cleanup_fence_valid(
                    require_fence=True,
                    expected_fence=original_fence,
                ):
                    self._demote_and_stop_workers()
                    self._cycle_count += 1
                    self._last_reconcile_at = _iso_now()
                    return self._snapshot()
                cleanup_protected_retired_ids: Set[str] = set()
                self._cleanup_retired_state_files(
                    raw_excluded,
                    desired_ids=set(desired),
                    active_ids=active_worker_ids,
                    require_fence=True,
                    expected_fence=original_fence,
                    protected_retired_ids=cleanup_protected_retired_ids,
                )
                if not self._cleanup_fence_valid(
                    require_fence=True,
                    expected_fence=original_fence,
                ):
                    self._demote_and_stop_workers()
                    self._cycle_count += 1
                    self._last_reconcile_at = _iso_now()
                    return self._snapshot()
                fence_key = original_fence if self._leader_store is not None else 0
                if self._inactive_temp_sweep_fence != fence_key:
                    excluded_protected_ids = {
                        str(b.get("binding_id") or "")
                        for b in (raw_excluded or [])
                        if isinstance(b, dict)
                        and str(b.get("binding_id") or "")
                        and (
                            b.get("status") != "retired"
                            or str(b.get("binding_id") or "") in cleanup_protected_retired_ids
                        )
                    }
                    if self._inactive_temp_sweep_retry_fence != fence_key:
                        self._inactive_temp_sweep_retry_fence = fence_key
                        self._inactive_temp_sweep_retries = 0
                        self._inactive_temp_sweep_deferred_targets.clear()
                    is_retry = bool(self._inactive_temp_sweep_deferred_targets)
                    retry_targets = (
                        set(self._inactive_temp_sweep_deferred_targets)
                        if is_retry
                        else None
                    )
                    next_deferred_targets: Set[str] = set()
                    self._sweep_inactive_binding_stale_temps(
                        desired_bindings=desired,
                        active_ids=active_worker_ids,
                        protected_ids=excluded_protected_ids,
                        require_fence=True,
                        expected_fence=original_fence,
                        only_targets=retry_targets,
                        deferred_targets=next_deferred_targets,
                    )
                    if not self._cleanup_fence_valid(
                        require_fence=True,
                        expected_fence=original_fence,
                    ):
                        self._demote_and_stop_workers()
                        self._cycle_count += 1
                        self._last_reconcile_at = _iso_now()
                        return self._snapshot()
                    if next_deferred_targets:
                        if is_retry:
                            self._inactive_temp_sweep_retries += 1
                        max_retries = max(
                            int(
                                getattr(
                                    self,
                                    "_inactive_temp_sweep_max_retries",
                                    _INACTIVE_TEMP_SWEEP_MAX_RETRIES,
                                )
                            ),
                            0,
                        )
                        if self._inactive_temp_sweep_retries < max_retries:
                            self._inactive_temp_sweep_deferred_targets = set(
                                sorted(next_deferred_targets)[
                                    :_INACTIVE_TEMP_SWEEP_MAX_DEFERRED_TARGETS
                                ]
                            )
                        else:
                            log.warning(
                                "inactive temp sweep retry cap reached (%d) for fence %d; %d target(s) deferred",
                                max_retries,
                                fence_key,
                                len(next_deferred_targets),
                            )
                            self._inactive_temp_sweep_deferred_targets.clear()
                            self._inactive_temp_sweep_fence = fence_key
                    else:
                        self._inactive_temp_sweep_deferred_targets.clear()
                        self._inactive_temp_sweep_retries = 0
                        self._inactive_temp_sweep_fence = fence_key
                self._last_error = None
                self._publish_snapshot()
                self._publish_loop_truth(desired)

            self._cycle_count += 1
            self._last_reconcile_at = _iso_now()
            return self._snapshot()

    def _cleanup_fence_valid(
        self,
        *,
        require_fence: bool = False,
        expected_fence: Optional[int] = None,
    ) -> bool:
        if not require_fence and getattr(self, "_leader_store", None) is None:
            return True
        if expected_fence is not None and (
            expected_fence <= 0 or self._fence_token != expected_fence
        ):
            return False
        return self._has_current_fence()

    @staticmethod
    def _stat_identity_sig(info: os.stat_result) -> tuple[int, int, int, int, int, int]:
        return (
            info.st_dev,
            info.st_ino,
            info.st_mode,
            info.st_mtime_ns,
            info.st_ctime_ns,
            info.st_size,
        )

    @classmethod
    def _lstat_file_state(
        cls,
        path: Path,
    ) -> tuple[str, Optional[tuple[int, int, int, int, int, int]]]:
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            return ("absent", None)
        except OSError:
            return ("unverifiable", None)
        if not stat.S_ISREG(info.st_mode):
            return ("unverifiable", None)
        return ("regular", cls._stat_identity_sig(info))

    @staticmethod
    def _has_lone_surrogate(value: Any) -> bool:
        stack: List[Any] = [value]
        while stack:
            cur = stack.pop()
            if isinstance(cur, str):
                if any(0xD800 <= ord(ch) <= 0xDFFF for ch in cur):
                    return True
            elif isinstance(cur, dict):
                stack.extend(cur.keys())
                stack.extend(cur.values())
            elif isinstance(cur, list):
                stack.extend(cur)
        return False

    @classmethod
    def _outbox_has_list_pending(
        cls,
        path: Path,
        *,
        expected_sig: Optional[tuple[int, int, int, int, int, int]] = None,
    ) -> bool:
        """Stream-verify in O(1) RAM that top-level ``pending`` is a JSON list."""
        opened = _open_regular_readonly(path)
        if opened is None:
            return False
        fd, finfo = opened
        try:
            if expected_sig is not None and cls._stat_identity_sig(finfo) != expected_sig:
                return False
            decoder = codecs.getincrementaldecoder("utf-8")(errors="strict")
            depth = 0
            in_str = False
            escaped = False
            expect_key = False
            capturing_key = False
            key_too_long = False
            key_buf: List[str] = []
            key_len = 0
            expect_colon = False
            expect_pending_val = False
            current_key: Optional[str] = None
            while True:
                raw = os.read(fd, 65536)
                text = decoder.decode(raw, final=not raw)
                for ch in text:
                    if in_str:
                        if capturing_key:
                            if not key_too_long:
                                key_len += 1
                                if key_len <= 16384:
                                    key_buf.append(ch)
                                else:
                                    key_too_long = True
                                    key_buf.clear()
                        if escaped:
                            escaped = False
                        elif ch == "\\":
                            escaped = True
                        elif ch == '"':
                            in_str = False
                            if capturing_key:
                                capturing_key = False
                                if key_too_long:
                                    current_key = None
                                else:
                                    current_key = json.loads("".join(key_buf))
                                key_buf.clear()
                                key_len = 0
                                key_too_long = False
                                expect_colon = True
                        continue
                    if expect_pending_val:
                        if ch in " \t\r\n":
                            continue
                        return ch == "[" and _fd_stat_unchanged(fd, finfo)
                    if expect_colon:
                        if ch in " \t\r\n":
                            continue
                        if ch != ":":
                            return False
                        expect_colon = False
                        if current_key == "pending":
                            expect_pending_val = True
                        continue
                    if ch in " \t\r\n":
                        continue
                    if ch == '"':
                        in_str = True
                        if depth == 1 and expect_key:
                            capturing_key = True
                            key_too_long = False
                            key_buf = ['"']
                            key_len = 1
                            expect_key = False
                    elif ch == "{":
                        depth += 1
                        if depth == 1:
                            expect_key = True
                    elif ch == "[":
                        depth += 1
                    elif ch == "}" or ch == "]":
                        depth -= 1
                        if depth == 0:
                            return False
                    elif ch == "," and depth == 1:
                        expect_key = True
                        current_key = None
                if not raw:
                    return False
        except (OSError, UnicodeDecodeError, ValueError):
            return False
        finally:
            os.close(fd)

    @classmethod
    def _snapshot_retired_file_state(
        cls,
        path: Path,
        keys: tuple[str, ...],
        *,
        expected_schema_version: Optional[str] = None,
    ) -> tuple[str, Optional[tuple[int, int, int, int, int, int]]]:
        kind, lsig = cls._lstat_file_state(path)
        if kind == "absent":
            return ("absent", None)
        if kind != "regular" or lsig is None:
            return ("unverifiable", None)
        opened = _open_regular_readonly(path)
        if opened is None:
            return ("unverifiable", None)
        fd, finfo = opened
        try:
            if cls._stat_identity_sig(finfo) != lsig:
                return ("unverifiable", None)
            read_status, raw = _read_exact(fd, finfo.st_size)
            if read_status != "ok":
                return ("unverifiable", None)
            try:
                extra = os.read(fd, 1)
            except OSError:
                return ("unverifiable", None)
            if extra != b"":
                return ("unverifiable", None)
            if not _fd_stat_unchanged(fd, finfo):
                return ("unverifiable", None)
        finally:
            os.close(fd)

        def _reject_duplicate_pairs(pairs: List[tuple[str, Any]]) -> Dict[str, Any]:
            obj: Dict[str, Any] = {}
            for key, value in pairs:
                if key in obj:
                    raise ValueError(f"duplicate JSON key: {key!r}")
                obj[key] = value
            return obj

        def _reject_constant(value: str) -> Any:
            raise ValueError(f"invalid JSON constant: {value}")

        try:
            payload = json.loads(
                raw.decode("utf-8"),
                object_pairs_hook=_reject_duplicate_pairs,
                parse_constant=_reject_constant,
            )
        except (UnicodeDecodeError, ValueError, TypeError):
            return ("unverifiable", None)
        if not isinstance(payload, dict):
            return ("unverifiable", None)
        if b"\\u" in raw and cls._has_lone_surrogate(payload):
            return ("unverifiable", None)
        effective_schema = expected_schema_version
        if effective_schema is None and (
            path.name.endswith(".lifecycle-outbox.json") or keys == ("pending",)
        ):
            effective_schema = "paper_lifecycle_telemetry_outbox.v1"
        if effective_schema == "paper_lifecycle_telemetry_outbox.v1":
            if "schema_version" in payload:
                if payload["schema_version"] != "paper_lifecycle_telemetry_outbox.v1":
                    return ("unverifiable", None)
            elif set(payload.keys()) != {"pending"}:
                return ("unverifiable", None)
            if "pending" not in payload or not isinstance(payload["pending"], list):
                return ("unverifiable", None)
            return ("pending", lsig) if payload["pending"] else ("clean", lsig)
        if (
            effective_schema == "paper_performance_ledger.v1"
            or keys == ("pending_fill_publications", "pending_performance_pair")
        ):
            if (
                "schema_version" in payload
                and payload["schema_version"] != "paper_performance_ledger.v1"
            ):
                return ("unverifiable", None)
            if "pending_fill_publications" not in payload or not isinstance(
                payload["pending_fill_publications"], list
            ):
                return ("unverifiable", None)
            if (
                "pending_performance_pair" in payload
                and payload["pending_performance_pair"] is not None
                and not isinstance(payload["pending_performance_pair"], dict)
            ):
                return ("unverifiable", None)
            if payload["pending_fill_publications"] or payload.get(
                "pending_performance_pair"
            ):
                return ("pending", lsig)
            return ("clean", lsig)
        if any(payload.get(key) for key in keys):
            return ("pending", lsig)
        return ("clean", lsig)

    @classmethod
    def _json_file_has_pending(cls, path: Path, keys: tuple[str, ...]) -> bool:
        """True when absent-of-pending proof is impossible (unreadable/non-regular)
        or any of ``keys`` holds work; a missing file has nothing pending."""
        return cls._snapshot_retired_file_state(path, keys)[0] not in ("absent", "clean")

    @classmethod
    def _list_temp_sibling_entries(
        cls,
        target: Path,
    ) -> Optional[Dict[str, Optional[tuple[int, int, int, int, int, int]]]]:
        try:
            entries = list(os.scandir(target.parent))
        except OSError:
            return None
        found: Dict[str, Optional[tuple[int, int, int, int, int, int]]] = {}
        for entry in entries:
            if not _is_stale_temp_candidate(target.name, entry.name):
                continue
            try:
                info = os.lstat(entry.path)
            except OSError:
                found[entry.name] = None
                continue
            found[entry.name] = (
                cls._stat_identity_sig(info)
                if stat.S_ISREG(info.st_mode)
                else None
            )
        return found

    def _sweep_safe_retired_temp_siblings(
        self,
        target: Path,
        *,
        min_age_seconds: float = ORPHAN_STALE_TEMP_MIN_AGE_SECONDS,
        now_ns: Optional[int] = None,
        require_fence: bool = False,
        expected_fence: Optional[int] = None,
        deferred: Optional[List[Path]] = None,
        allow_outbox_identical: bool = True,
    ) -> tuple[List[Path], List[Path]]:
        """Sweep temp siblings of a retired/inactive target without mtime bypass.

        Enforces an unconditional age gate (strictly older than ``min_age_seconds``)
        regardless of whether ``target`` exists or is newer. Outbox temps are removed
        only when corrupt/truncated, or valid ``paper_lifecycle_telemetry_outbox.v1``
        with no duplicate top-level keys and either empty ``pending`` or (when
        ``allow_outbox_identical`` is enabled) a verifiable list-typed ``pending``
        that is byte-identical to an existing regular ``target``; other store temps
        are removed only when corrupt/truncated or byte-identical to ``target``.
        Recent, differing-pending, unknown-schema, unverifiable-pending, unreadable,
        and symlink entries are kept.
        """
        effective_expected_fence = expected_fence
        if effective_expected_fence is None and (
            require_fence or getattr(self, "_leader_store", None) is not None
        ):
            effective_expected_fence = getattr(self, "_fence_token", 0)

        try:
            entries = list(os.scandir(target.parent))
        except OSError:
            return ([], [target])
        candidates: List[Path] = []
        unverifiable_entries: List[Path] = []
        for entry in entries:
            if not _is_stale_temp_candidate(target.name, entry.name):
                continue
            try:
                info = os.lstat(entry.path)
            except OSError:
                unverifiable_entries.append(Path(entry.path))
                continue
            if stat.S_ISREG(info.st_mode):
                candidates.append(Path(entry.path))
            else:
                unverifiable_entries.append(Path(entry.path))
        if not candidates:
            return ([], unverifiable_entries)

        pre_target_state = self._lstat_file_state(target)
        if pre_target_state[0] == "unverifiable":
            return ([], unverifiable_entries + candidates)

        if not self._cleanup_fence_valid(
            require_fence=require_fence,
            expected_fence=effective_expected_fence,
        ):
            return ([], unverifiable_entries + candidates)

        lock_fd: Optional[int] = None
        member_books_lock_path: Optional[Path] = (
            target.with_name(f"{target.name}.lock")
            if target.name.endswith(".member-books.json")
            else None
        )
        pre_member_books_lock_state: Optional[
            tuple[str, Optional[tuple[int, int, int, int, int, int]]]
        ] = None
        if member_books_lock_path is not None:
            pre_member_books_lock_state = self._lstat_file_state(
                member_books_lock_path
            )
            if pre_member_books_lock_state[0] == "unverifiable":
                return ([], unverifiable_entries + candidates)
            if pre_member_books_lock_state[0] == "regular":
                # Open only an existing regular lock file without O_CREAT so
                # sweeping orphan member-books temps never creates permanent
                # .lock inodes.
                open_flags = (
                    os.O_RDONLY
                    | getattr(os, "O_NOFOLLOW", 0)
                    | getattr(os, "O_NONBLOCK", 0)
                )
                try:
                    lock_fd = os.open(member_books_lock_path, open_flags)
                    lock_stat = os.fstat(lock_fd)
                    if (
                        not stat.S_ISREG(lock_stat.st_mode)
                        or self._stat_identity_sig(lock_stat)
                        != pre_member_books_lock_state[1]
                    ):
                        os.close(lock_fd)
                        lock_fd = None
                        if deferred is not None:
                            deferred.extend(candidates)
                        return ([], unverifiable_entries + candidates)
                except OSError as exc:
                    if lock_fd is not None:
                        os.close(lock_fd)
                        lock_fd = None
                    if isinstance(exc, FileNotFoundError) and deferred is not None:
                        deferred.extend(candidates)
                    return ([], unverifiable_entries + candidates)
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as exc:
                    os.close(lock_fd)
                    lock_fd = None
                    if deferred is not None and (
                        isinstance(exc, BlockingIOError)
                        or exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK)
                    ):
                        deferred.extend(candidates)
                    return ([], unverifiable_entries + candidates)
                if (
                    self._lstat_file_state(member_books_lock_path)
                    != pre_member_books_lock_state
                ):
                    with contextlib.suppress(OSError):
                        fcntl.flock(lock_fd, fcntl.LOCK_UN)
                    os.close(lock_fd)
                    lock_fd = None
                    if deferred is not None:
                        deferred.extend(candidates)
                    return ([], unverifiable_entries + candidates)

        effective_now_ns = time.time_ns() if now_ns is None else int(now_ns)
        min_age_ns = int(float(min_age_seconds) * 1_000_000_000)
        is_outbox = target.name.endswith(".lifecycle-outbox.json")
        fence_key = (
            getattr(self, "_fence_token", 0)
            if getattr(self, "_leader_store", None) is not None
            else 0
        )
        kept_cache = self.__dict__.setdefault("_kept_retired_temp_cache", {})
        reported = self.__dict__.setdefault("_kept_temp_reported", set())
        target_sig: Optional[tuple[int, int, int, int, int, int]] = (
            pre_target_state[1] if pre_target_state[0] == "regular" else None
        )
        cache_target_sig = target_sig
        removed: List[Path] = []
        kept: List[Path] = list(unverifiable_entries)
        sorted_candidates = sorted(candidates)
        try:
            for idx, temp_path in enumerate(sorted_candidates):
                if not self._cleanup_fence_valid(
                    require_fence=require_fence,
                    expected_fence=effective_expected_fence,
                ):
                    kept.extend(sorted_candidates[idx:])
                    break
                try:
                    info = os.lstat(temp_path)
                except OSError:
                    kept.append(temp_path)
                    continue
                if not stat.S_ISREG(info.st_mode):
                    kept.append(temp_path)
                    continue
                temp_key = str(temp_path)
                if (effective_now_ns - info.st_mtime_ns) <= min_age_ns:
                    kept_cache.pop(temp_key, None)
                    kept.append(temp_path)
                    key = (temp_key, info.st_mtime_ns, info.st_size)
                    if key not in reported:
                        if len(reported) >= _KEPT_RETIRED_TEMP_CACHE_MAX_ENTRIES:
                            reported.pop()
                        reported.add(key)
                        log.warning(
                            "kept recent retired temp file for %s: %s (%d bytes)",
                            target,
                            temp_path,
                            info.st_size,
                        )
                    continue
                temp_sig = self._stat_identity_sig(info)
                cache_sig = (fence_key, temp_sig, cache_target_sig)
                if kept_cache.get(temp_key) == cache_sig:
                    kept.append(temp_path)
                    continue
                reason: Optional[str] = None
                if is_outbox:
                    inspection = inspect_json_object_file(
                        temp_path,
                        inspect_outbox_pending=True,
                    )
                    if inspection["status"] == "invalid":
                        reason = "corrupt"
                    elif (
                        inspection["status"] == "valid"
                        and inspection["schema_version"]
                        == "paper_lifecycle_telemetry_outbox.v1"
                        and inspection["pending_empty"] is True
                        and not inspection["has_duplicate_keys"]
                    ):
                        reason = "empty_pending"
                    elif (
                        allow_outbox_identical
                        and inspection["status"] == "valid"
                        and inspection["schema_version"]
                        == "paper_lifecycle_telemetry_outbox.v1"
                        and not inspection["has_duplicate_keys"]
                        and target_sig is not None
                        and self._outbox_has_list_pending(temp_path, expected_sig=temp_sig)
                        and files_byte_identical(temp_path, target)
                    ):
                        reason = "identical"
                else:
                    status = classify_json_object_file(temp_path)
                    if status == "invalid":
                        reason = "corrupt"
                    elif status == "valid" and files_byte_identical(temp_path, target):
                        reason = "identical"
                if reason is None:
                    if (
                        temp_key not in kept_cache
                        and len(kept_cache) >= _KEPT_RETIRED_TEMP_CACHE_MAX_ENTRIES
                    ):
                        kept_cache.pop(next(iter(kept_cache)), None)
                    kept_cache[temp_key] = cache_sig
                    kept.append(temp_path)
                    key = (temp_key, info.st_mtime_ns, info.st_size)
                    if key not in reported:
                        if len(reported) >= _KEPT_RETIRED_TEMP_CACHE_MAX_ENTRIES:
                            reported.pop()
                        reported.add(key)
                        log.warning(
                            "kept unverifiable/pending retired temp file for %s: %s (%d bytes)",
                            target,
                            temp_path,
                            info.st_size,
                        )
                    continue
                with atomic_write_guard(target, blocking=False) as acquired:
                    if not acquired:
                        kept_cache.pop(temp_key, None)
                        kept.extend(sorted_candidates[idx:])
                        if deferred is not None:
                            deferred.extend(sorted_candidates[idx:])
                        break
                    if not self._cleanup_fence_valid(
                        require_fence=require_fence,
                        expected_fence=effective_expected_fence,
                    ):
                        kept_cache.pop(temp_key, None)
                        kept.extend(sorted_candidates[idx:])
                        break
                    if self._lstat_file_state(target) != pre_target_state:
                        kept_cache.pop(temp_key, None)
                        kept.extend(sorted_candidates[idx:])
                        if deferred is not None:
                            deferred.extend(sorted_candidates[idx:])
                        break
                    if (
                        member_books_lock_path is not None
                        and self._lstat_file_state(member_books_lock_path)
                        != pre_member_books_lock_state
                    ):
                        kept_cache.pop(temp_key, None)
                        kept.extend(sorted_candidates[idx:])
                        if deferred is not None:
                            deferred.extend(sorted_candidates[idx:])
                        break
                    try:
                        current = os.lstat(temp_path)
                        if (
                            stat.S_ISREG(current.st_mode)
                            and self._stat_identity_sig(current) == temp_sig
                        ):
                            os.unlink(temp_path)
                            kept_cache.pop(temp_key, None)
                            removed.append(temp_path)
                            log.warning(
                                "removed %s retired temp file for %s: %s (%d bytes)",
                                reason,
                                target,
                                temp_path,
                                info.st_size,
                            )
                        else:
                            kept_cache.pop(temp_key, None)
                            kept.append(temp_path)
                            if deferred is not None and stat.S_ISREG(current.st_mode):
                                deferred.append(temp_path)
                    except OSError:
                        kept_cache.pop(temp_key, None)
                        kept.append(temp_path)
                        continue
        finally:
            if lock_fd is not None:
                with contextlib.suppress(OSError):
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)
        return (removed, kept)

    def _cleanup_retired_state_files(
        self,
        excluded: List[Dict[str, Any]],
        *,
        desired_ids: Set[str],
        active_ids: Set[str],
        require_fence: bool = False,
        expected_fence: Optional[int] = None,
        protected_retired_ids: Optional[Set[str]] = None,
    ) -> List[str]:
        """Remove state/outbox/temp files of retired bindings with nothing pending.

        Only bindings the runtime-manager reports as ``retired`` (the retirement
        acknowledgement) whose worker is gone are touched; a binding that is
        desired or still has a worker keeps every file, and unreadable or
        non-empty pending state (or any recent, pending, or unverifiable temp
        sibling), any concurrent identity/pending/temp mutation, or loss of
        leader fence stops cleanup and keeps all target files for diagnosis.
        """
        effective_expected_fence = expected_fence
        if effective_expected_fence is None and (
            require_fence or getattr(self, "_leader_store", None) is not None
        ):
            effective_expected_fence = getattr(self, "_fence_token", 0)

        removed_for: List[str] = []
        root = self._performance_state_root
        for binding in excluded or []:
            if not self._cleanup_fence_valid(
                require_fence=require_fence,
                expected_fence=effective_expected_fence,
            ):
                return removed_for
            if not isinstance(binding, dict) or binding.get("status") != "retired":
                continue
            binding_id = str(binding.get("binding_id") or "")
            if not binding_id or binding_id in desired_ids or binding_id in active_ids:
                continue
            state = root / _binding_state_filename(binding_id)
            outbox = state.with_name(f"{state.name}.lifecycle-outbox.json")
            pre_state_status, pre_state_sig = self._snapshot_retired_file_state(
                state,
                ("pending_fill_publications", "pending_performance_pair"),
                expected_schema_version="paper_performance_ledger.v1",
            )
            pre_outbox_status, pre_outbox_sig = self._snapshot_retired_file_state(
                outbox,
                ("pending",),
                expected_schema_version="paper_lifecycle_telemetry_outbox.v1",
            )
            if pre_state_status not in ("absent", "clean") or pre_outbox_status not in (
                "absent",
                "clean",
            ):
                continue
            pre_state_temps = self._list_temp_sibling_entries(state)
            pre_outbox_temps = self._list_temp_sibling_entries(outbox)
            if pre_state_temps is None or pre_outbox_temps is None:
                if protected_retired_ids is not None:
                    protected_retired_ids.add(binding_id)
                continue
            # Legacy per-binding *.lifecycle-outbox.json.member-books.json files
            # are intentionally kept so MemberVirtualBooks can lazily carry in
            # recorded marks after a binding replacement; new books live under
            # member-books/ so no new per-binding book file is written.
            # A retired publication is not a retired account. In particular,
            # protect the legacy ledger until the account file proves it has
            # adopted this binding. A live successor may not have started yet.
            # The shared account file is never a per-binding cleanup target.
            adopted = False
            try:
                account_state = root / paper_account_state_filename(binding)
                account = json.loads(account_state.read_text(encoding="utf-8"))
                adopted = (
                    isinstance(account, dict)
                    and account.get("schema_version") == "paper_performance_ledger.v1"
                    and account.get("paper_account") == paper_account_identity(binding)
                    and binding_id in account.get("binding_lineage", [])
                )
            except (OSError, ValueError, TypeError):
                pass
            targets = [outbox]
            if adopted:
                targets.append(state)
            pre_locks: Dict[
                Path, tuple[str, Optional[tuple[int, int, int, int, int, int]]]
            ] = {}
            lock_unverifiable = False
            for target in targets:
                for lp in (
                    target.with_name(f".{target.name}.lock"),
                    target.with_name(f"{target.name}.lock"),
                ):
                    lp_state = self._lstat_file_state(lp)
                    pre_locks[lp] = lp_state
                    if lp_state[0] == "unverifiable":
                        lock_unverifiable = True
            if lock_unverifiable:
                if protected_retired_ids is not None:
                    protected_retired_ids.add(binding_id)
                continue
            any_kept = False
            for target in targets:
                if not self._cleanup_fence_valid(
                    require_fence=require_fence,
                    expected_fence=effective_expected_fence,
                ):
                    return removed_for
                _removed, kept = self._sweep_safe_retired_temp_siblings(
                    target,
                    require_fence=require_fence,
                    expected_fence=effective_expected_fence,
                    allow_outbox_identical=False,
                )
                if not self._cleanup_fence_valid(
                    require_fence=require_fence,
                    expected_fence=effective_expected_fence,
                ):
                    return removed_for
                if kept:
                    any_kept = True
            if any_kept:
                if protected_retired_ids is not None:
                    protected_retired_ids.add(binding_id)
                continue
            with atomic_write_guard(outbox, blocking=False) as acquired:
                if not acquired:
                    if protected_retired_ids is not None:
                        protected_retired_ids.add(binding_id)
                    continue
                if not self._cleanup_fence_valid(
                    require_fence=require_fence,
                    expected_fence=effective_expected_fence,
                ):
                    return removed_for
                post_state_status, post_state_sig = self._snapshot_retired_file_state(
                    state,
                    ("pending_fill_publications", "pending_performance_pair"),
                    expected_schema_version="paper_performance_ledger.v1",
                )
                post_outbox_status, post_outbox_sig = self._snapshot_retired_file_state(
                    outbox,
                    ("pending",),
                    expected_schema_version="paper_lifecycle_telemetry_outbox.v1",
                )
                if (post_state_status, post_state_sig) != (
                    pre_state_status,
                    pre_state_sig,
                ) or (post_outbox_status, post_outbox_sig) != (
                    pre_outbox_status,
                    pre_outbox_sig,
                ):
                    if protected_retired_ids is not None:
                        protected_retired_ids.add(binding_id)
                    continue
                post_outbox_temps = self._list_temp_sibling_entries(outbox)
                post_state_temps = self._list_temp_sibling_entries(state)
                if post_outbox_temps is None or post_state_temps is None:
                    if protected_retired_ids is not None:
                        protected_retired_ids.add(binding_id)
                    continue
                if post_outbox_temps:
                    if protected_retired_ids is not None:
                        protected_retired_ids.add(binding_id)
                    continue
                if state in targets:
                    if post_state_temps:
                        if protected_retired_ids is not None:
                            protected_retired_ids.add(binding_id)
                        continue
                elif any(
                    name not in pre_state_temps or pre_state_temps[name] != sig
                    for name, sig in post_state_temps.items()
                ):
                    if protected_retired_ids is not None:
                        protected_retired_ids.add(binding_id)
                    continue
                if any(
                    self._lstat_file_state(lp) != pre_lock_state
                    for lp, pre_lock_state in pre_locks.items()
                ):
                    if protected_retired_ids is not None:
                        protected_retired_ids.add(binding_id)
                    continue
                target_pre = {
                    outbox: (pre_outbox_status, pre_outbox_sig),
                    state: (pre_state_status, pre_state_sig),
                }
                binding_aborted = False
                for target in targets:
                    pre_status, pre_sig = target_pre[target]
                    if pre_status == "clean":
                        if not self._cleanup_fence_valid(
                            require_fence=require_fence,
                            expected_fence=effective_expected_fence,
                        ):
                            return removed_for
                        if self._lstat_file_state(target) != ("regular", pre_sig):
                            binding_aborted = True
                            break
                        try:
                            os.unlink(target)
                        except OSError:
                            log.warning("retired state cleanup failed for %s", target)
                            binding_aborted = True
                            break
                    for lp in (
                        target.with_name(f".{target.name}.lock"),
                        target.with_name(f"{target.name}.lock"),
                    ):
                        lk_kind, lk_sig = pre_locks[lp]
                        if lk_kind != "regular":
                            continue
                        if not self._cleanup_fence_valid(
                            require_fence=require_fence,
                            expected_fence=effective_expected_fence,
                        ):
                            return removed_for
                        if self._lstat_file_state(lp) != ("regular", lk_sig):
                            binding_aborted = True
                            break
                        try:
                            os.unlink(lp)
                        except OSError:
                            log.warning("retired state cleanup failed for %s", lp)
                    if binding_aborted:
                        break
                if not binding_aborted:
                    removed_for.append(binding_id)
                elif protected_retired_ids is not None:
                    protected_retired_ids.add(binding_id)
        return removed_for

    def _sweep_inactive_binding_stale_temps(
        self,
        *,
        desired_bindings: Dict[str, Dict[str, Any]],
        active_ids: Set[str],
        protected_ids: Optional[Set[str]] = None,
        min_age_seconds: float = ORPHAN_STALE_TEMP_MIN_AGE_SECONDS,
        now_ns: Optional[int] = None,
        require_fence: bool = False,
        expected_fence: Optional[int] = None,
        only_targets: Optional[Set[str]] = None,
        deferred_targets: Optional[Set[str]] = None,
    ) -> List[Path]:
        """Sweep stale temp siblings for retired/inactive per-binding JSON files.

        Runs once per leadership epoch over a single non-recursive scandir of
        ``_performance_state_root``; when ``only_targets`` is provided (bounded
        same-epoch retry after transient contention), re-checks only those
        targets against the live protection list without re-scanning unrelated
        permanently kept files. Active, desired, and non-retired excluded
        (e.g. paused) bindings plus shared ``paper-account-*`` ledgers are never
        touched. Also discovers orphan ``.tmp`` siblings whose real file is
        already absent. Delegates every target to
        ``_sweep_safe_retired_temp_siblings`` so age, pending, and schema gates
        are never bypassed by a newer real file.
        """
        effective_expected_fence = expected_fence
        if effective_expected_fence is None and (
            require_fence or getattr(self, "_leader_store", None) is not None
        ):
            effective_expected_fence = getattr(self, "_fence_token", 0)
        if not self._cleanup_fence_valid(
            require_fence=require_fence,
            expected_fence=effective_expected_fence,
        ):
            return []
        root = self._performance_state_root
        active_targets: Set[str] = set()
        for bid in set(desired_bindings) | set(active_ids) | set(protected_ids or ()):
            base = _binding_state_filename(bid)
            active_targets.add(base)
            active_targets.add(f"{base}.lifecycle-outbox.json")
            active_targets.add(f"{base}.lifecycle-outbox.json.member-books.json")
        for binding in desired_bindings.values():
            if isinstance(binding, dict):
                try:
                    active_targets.add(paper_account_state_filename(binding))
                except (KeyError, ValueError, TypeError):
                    continue
        candidate_targets: Set[str] = set()
        if only_targets is not None:
            for name in only_targets:
                if (
                    name
                    and name not in active_targets
                    and not name.startswith(".")
                    and not name.startswith("paper-account-")
                    and _RETIRED_BINDING_STORE_RE.fullmatch(name) is not None
                ):
                    candidate_targets.add(name)
            if not candidate_targets:
                return []
        else:
            try:
                entries = list(os.scandir(root))
            except OSError:
                return []
            regular_entries = []
            for entry in entries:
                try:
                    if entry.is_file(follow_symlinks=False):
                        regular_entries.append(entry)
                except OSError:
                    continue
            tmp_names = [e.name for e in regular_entries if e.name.endswith(".tmp")]
            if not tmp_names:
                return []
            for entry in regular_entries:
                name = entry.name
                if (
                    name in active_targets
                    or name.startswith(".")
                    or name.startswith("paper-account-")
                    or not _RETIRED_BINDING_STORE_RE.fullmatch(name)
                    or not any(name in t for t in tmp_names)
                ):
                    continue
                candidate_targets.add(name)
            for tmp_name in tmp_names:
                extracted = extract_stale_temp_target(tmp_name, _RETIRED_BINDING_STORE_RE)
                if (
                    extracted is None
                    or extracted in active_targets
                    or extracted.startswith("paper-account-")
                ):
                    continue
                candidate_targets.add(extracted)

        effective_now_ns = time.time_ns() if now_ns is None else int(now_ns)
        removed: List[Path] = []
        for name in sorted(candidate_targets):
            if not self._cleanup_fence_valid(
                require_fence=require_fence,
                expected_fence=effective_expected_fence,
            ):
                break
            target = root / name
            target_deferred: List[Path] = []
            target_removed, _ = self._sweep_safe_retired_temp_siblings(
                target,
                min_age_seconds=min_age_seconds,
                now_ns=effective_now_ns,
                require_fence=require_fence,
                expected_fence=effective_expected_fence,
                deferred=target_deferred,
            )
            if target_deferred and deferred_targets is not None:
                deferred_targets.add(name)
            removed.extend(target_removed)
        return removed

    def _run_loop(self) -> None:
        while not self._shutdown.is_set():
            try:
                self.reconcile_once(self._leader_store)
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    self._last_error = f"{type(exc).__name__}: {exc}"
                    self._publish_snapshot()
                log.exception("fleet reconciler cycle failed")
            self._shutdown.wait(self._poll_interval)

    # ------------------------------------------------------------------
    # Worker management
    # ------------------------------------------------------------------

    def _allocate_port(self) -> int:
        port = self._worker_base_port
        while port in self._used_ports:
            port += 1
        self._used_ports.add(port)
        return port

    def _free_port(self, port: int) -> None:
        self._used_ports.discard(port)

    def _build_worker_env(self, binding: Dict[str, Any]) -> Dict[str, str]:
        env = dict(os.environ)
        env.update(self._extra_env)
        # The controller-record DSN and identity are the reconciler's alone.
        for key in list(env):
            if key == _LOOP_WRITER_ENV_KEY or key.startswith(_CONTROLLER_ENV_PREFIX):
                del env[key]
        env.update(
            {
                "PANTHEON_RUNTIME_BINDING_ID": str(binding.get("binding_id") or ""),
                "PANTHEON_RUNTIME_ID": str(binding.get("runtime_id") or ""),
                "PANTHEON_DEPLOYMENT_PLAN_ID": str(binding.get("plan_id") or ""),
                "PANTHEON_DEPLOYMENT_STAGE": "paper",
                "PANTHEON_RUNTIME_MODE": "paper",
                "PANTHEON_ARTIFACT_ID": str(binding.get("artifact_id") or ""),
                "PANTHEON_ARTIFACT_VERSION": str(binding.get("artifact_version") or ""),
                "PANTHEON_CAPITAL_POOL_ID": str(binding.get("capital_pool_id") or ""),
                "PANTHEON_PERSONA_CAPITAL_BINDING_ID": str(
                    binding.get("persona_capital_binding_id") or ""
                ),
                "PANTHEON_RECONCILER_ID": self._reconciler_id,
                "PANTHEON_RECONCILER_FENCE_TOKEN": str(self._fence_token),
            }
        )
        persona_id = _binding_persona_id(binding)
        if persona_id:
            env["PANTHEON_PERSONA_ID"] = persona_id
        else:
            # Only a persona-scoped worker has member books to compare; others get no registry read.
            for key in _REGISTRY_READ_ENV_KEYS:
                env.pop(key, None)
        if self._url:
            env["PANTHEON_RUNTIME_MANAGER_URL"] = self._url
        explicit_rm_token = getattr(self, "_explicit_runtime_manager_token", None)
        rm_auth = getattr(self, "_runtime_manager_auth", None)
        if explicit_rm_token:
            env["PANTHEON_RUNTIME_MANAGER_TOKEN"] = explicit_rm_token
        elif (
            rm_auth is not None
            and rm_auth.source == "token_file"
            and rm_auth.token_file_path
        ):
            env["PANTHEON_RUNTIME_MANAGER_TOKEN_FILE"] = (
                rm_auth.token_file_path
            )
        elif (
            rm_auth is not None
            and rm_auth.source in ("env", "default")
            and rm_auth.token
        ):
            env["PANTHEON_RUNTIME_MANAGER_TOKEN"] = str(
                rm_auth.token
            )
        if self._source_ingest_url:
            env["PANTHEON_SOURCE_INGEST_URL"] = self._source_ingest_url
        env["PANTHEON_PERFORMANCE_MARK_MAX_AGE_SECONDS"] = str(
            self._performance_mark_max_age_seconds
        )
        telemetry_url = os.getenv("PANTHEON_TELEMETRY_URL", "")
        if telemetry_url:
            env["PANTHEON_TELEMETRY_URL"] = telemetry_url
        signal_store_url = os.getenv("SIGNAL_STORE_URL", "redis://signal-store:6379")
        env["SIGNAL_STORE_URL"] = signal_store_url
        # Scope the Redis queue key to this binding so workers cannot consume
        # signals belonging to a different binding via the shared default key.
        binding_id = str(binding.get("binding_id") or "")
        if binding_id:
            env["PANTHEON_SIGNAL_QUEUE_KEY"] = f"pantheon:signals:pending:{binding_id}"
            env["PANTHEON_PERFORMANCE_STATE_PATH"] = str(
                self._performance_state_root / paper_account_state_filename(binding)
            )
            env["PANTHEON_PAPER_ACCOUNT_LEDGER"] = "1"
            # Publication delivery remains binding-scoped; a successor must not
            # consume another worker's outbox or race its atomic replacement.
            env["PANTHEON_LIFECYCLE_OUTBOX_PATH"] = str(
                self._performance_state_root / (f"{_binding_state_filename(binding_id)}.lifecycle-outbox.json")
            )
        for k in ("PANTHEON_ENGINE_BRIDGE_REMOTE", "PANTHEON_ENGINE_BRIDGE_REPO", "PANTHEON_ENGINE_BRIDGE_SOURCE_PATH", "PANTHEON_ENGINE_BRIDGE_PATH", "PANTHEON_ENGINE_BRIDGE_COMMIT", "PANTHEON_RUNTIME_ADAPTER_VERSION", "PANTHEON_CONTEXT_SOURCE"):
            env.pop(k, None)
        meta = binding.get("metadata") if isinstance(binding.get("metadata"), dict) else {}
        if b := _extract_verified_bridge(binding):
            env["PANTHEON_ENGINE_BRIDGE_REMOTE"] = env["PANTHEON_ENGINE_BRIDGE_REPO"] = b["engine_bridge_repo"]
            env["PANTHEON_ENGINE_BRIDGE_SOURCE_PATH"] = env["PANTHEON_ENGINE_BRIDGE_PATH"] = b["engine_bridge_path"]
            env["PANTHEON_ENGINE_BRIDGE_COMMIT"] = b["engine_bridge_commit"]
            if ver := b.get("runtime_adapter_version"): env["PANTHEON_RUNTIME_ADAPTER_VERSION"] = ver
            if csrc := b.get("context_source"): env["PANTHEON_CONTEXT_SOURCE"] = csrc
        for k, src in (("PANTHEON_ARTIFACT_CHECKSUM", ("artifact_checksum", "checksum")), ("PANTHEON_STRATEGY_ID", ("strategy_id",)), ("PANTHEON_RUNTIME_ROLE", ("runtime_role",))):
            if val := next((binding[s] for s in src if s in binding and binding[s] not in (None, "")), None) or next((meta[s] for s in src if s in meta and meta[s] not in (None, "")), None):
                env[k] = str(val)
        return env

    def _start_worker(
        self, binding: Dict[str, Any], restart_count: int = 0
    ) -> bool:
        self._require_current_fence()
        is_valid, reason = validate_executable_binding(binding)
        if not is_valid:
            b_id = str(binding.get("binding_id") or "<unknown>") if isinstance(binding, dict) else "<unknown>"
            log.warning("cannot start worker for non-executable binding %s: %s", b_id, reason)
            return True

        binding_id = binding["binding_id"]
        port = self._allocate_port()
        env = self._build_worker_env(binding)
        env["PORT"] = str(port)
        monitoring_session_id = self._open_monitoring_session(
            binding,
            restart_count=restart_count,
        )

        try:
            process = self._spawn(binding_id, port, env)
        except Exception as exc:  # noqa: BLE001
            self._free_port(port)
            self._end_monitoring_session(
                monitoring_session_id,
                reason="spawn_failed",
                error=str(exc),
            )
            log.error("failed to start worker for binding %s: %s", binding_id, exc)
            self._workers[binding_id] = WorkerEntry(
                binding_id=binding_id,
                runtime_id=str(binding.get("runtime_id") or ""),
                capital_pool_id=str(binding.get("capital_pool_id") or ""),
                port=port,
                process=None,
                started_at=_iso_now(),
                monitoring_session_id=monitoring_session_id,
                restart_count=restart_count,
                last_error=str(exc),
                status="dead",
                fence_token=self._fence_token,
            )
            self._publish_snapshot()
            return self._has_current_fence()

        # Spawning is outside the leader store transaction and can block past
        # the lease deadline.  Validate the exact fence again before exposing
        # the child in the worker registry.  A stale leader must compensate by
        # terminating the unregistered child it just created.
        if not self._has_current_fence():
            if process.poll() is None:
                try:
                    process.terminate()
                    try:
                        process.wait(timeout=self._drain_timeout)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)
                except OSError:
                    pass
            self._free_port(port)
            self._end_monitoring_session(
                monitoring_session_id,
                reason="spawn_fence_lost",
                error="leader fence expired while worker spawn was in progress",
            )
            self._is_leader = False
            self._last_error = (
                f"leader fence expired while spawning worker for binding {binding_id}"
            )
            self._publish_snapshot()
            log.error(self._last_error)
            return False

        entry = WorkerEntry(
            binding_id=binding_id,
            runtime_id=str(binding.get("runtime_id") or ""),
            capital_pool_id=str(binding.get("capital_pool_id") or ""),
            port=port,
            process=process,
            started_at=_iso_now(),
            monitoring_session_id=monitoring_session_id,
            restart_count=restart_count,
            status="running",
            fence_token=self._fence_token,
        )
        self._workers[binding_id] = entry
        self._publish_snapshot()
        log.info(
            "started worker for binding %s runtime=%s port=%d restarts=%d",
            binding_id,
            entry.runtime_id,
            port,
            restart_count,
        )
        return True

    def _spawn(
        self, binding_id: str, port: int, env: Dict[str, str]
    ) -> subprocess.Popen:
        """Spawn the paper runtime subprocess. Override in tests."""
        cmd = [sys.executable, self._worker_script]
        return subprocess.Popen(
            cmd,
            env=env,
            close_fds=True,
        )

    def _terminate_worker(
        self,
        binding_id: str,
        reason: str = "",
        *,
        enforce_fence: bool = True,
    ) -> None:
        if enforce_fence:
            self._require_current_fence()
        entry = self._workers.get(binding_id)
        if entry is None:
            return
        proc = entry.process
        if proc is not None and proc.poll() is None:
            log.info(
                "terminating worker for binding %s (reason: %s)", binding_id, reason
            )
            try:
                proc.terminate()
                try:
                    proc.wait(timeout=self._drain_timeout)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
            except OSError:
                pass
            entry.last_exit_code = proc.returncode
        self._end_monitoring_session(
            entry.monitoring_session_id,
            reason=reason or "worker_stopped",
        )
        entry.status = "stopped"
        self._free_port(entry.port)
        del self._workers[binding_id]
        self._publish_snapshot()

    # ------------------------------------------------------------------
    # Monitoring sessions
    # ------------------------------------------------------------------

    def _load_monitoring_sessions(self) -> None:
        path = self._monitoring_session_store_path
        if path is None or not path.exists():
            return
        try:
            payload = json.loads(path.read_text(encoding="utf-8").strip() or "{}")
        except (OSError, json.JSONDecodeError) as exc:
            self._monitoring_last_error = f"monitoring session load failed: {type(exc).__name__}: {exc}"
            return
        records = payload.get("monitoring_sessions") if isinstance(payload, dict) else payload
        if isinstance(records, dict):
            iterable = records.values()
        elif isinstance(records, list):
            iterable = records
        else:
            iterable = []
        normalized: Dict[str, Dict[str, Any]] = {}
        for item in iterable:
            if not isinstance(item, dict):
                continue
            session_id = str(item.get("session_id") or item.get("id") or "").strip()
            if session_id:
                normalized[session_id] = dict(item)
        self._monitoring_sessions = normalized

    def _persist_monitoring_sessions(self) -> None:
        path = self._monitoring_session_store_path
        if path is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        self._prune_ended_monitoring_sessions()
        records = sorted(
            self._monitoring_sessions.values(),
            key=lambda item: (
                str(item.get("started_at") or ""),
                str(item.get("session_id") or ""),
            ),
        )
        payload = {"monitoring_sessions": records}
        atomic_write_text(path, json.dumps(payload, indent=2, sort_keys=True))

    def _prune_ended_monitoring_sessions(self, max_ended: int = 20) -> None:
        ended = [
            (sid, s) for sid, s in self._monitoring_sessions.items()
            if not self._monitoring_session_open(s)
        ]
        if len(ended) > max_ended:
            ended.sort(key=lambda it: (str(it[1].get("ended_at") or it[1].get("started_at") or ""), it[0]))
            for sid, _ in ended[: len(ended) - max_ended]:
                self._monitoring_sessions.pop(sid, None)

    @staticmethod
    def _monitoring_session_staleness_marker(session: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        staleness = session.get("staleness")
        if not isinstance(staleness, dict):
            return None
        marker = dict(staleness)
        status = str(marker.get("status") or "").strip().lower()
        reason = str(marker.get("reason") or "").strip()
        if status == "stale" or reason:
            marker.setdefault("status", "stale")
            return marker
        return None

    @staticmethod
    def _monitoring_session_open(session: Dict[str, Any]) -> bool:
        if session.get("ended_at") not in (None, ""):
            return False
        status = str(session.get("status") or "").strip().lower()
        if status in {"ended", "stale", "failed"}:
            return False
        if PaperFleetReconciler._monitoring_session_staleness_marker(session) is not None:
            return False
        explicit = session.get("active")
        if explicit is not None:
            return bool(explicit)
        return True

    def _open_monitoring_session(
        self,
        binding: Dict[str, Any],
        *,
        restart_count: int,
    ) -> str:
        binding_id = str(binding.get("binding_id") or "")
        now = _iso_now()
        for session_id, session in list(self._monitoring_sessions.items()):
            if str(session.get("binding_id") or session.get("runtime_binding_id") or "") != binding_id:
                continue
            staleness = self._monitoring_session_staleness_marker(session)
            if staleness is not None and session.get("ended_at") in (None, ""):
                self._end_monitoring_session(
                    session_id,
                    reason=str(staleness.get("reason") or "stale_monitoring_session"),
                    ended_at=now,
                    staleness=staleness,
                    force=True,
                )
            elif self._monitoring_session_open(session):
                self._end_monitoring_session(
                    session_id,
                    reason="superseded_by_restart",
                    ended_at=now,
                )
        session_id = f"prmon-{binding_id}-{uuid.uuid4().hex[:8]}"
        session = {
            "id": session_id,
            "session_id": session_id,
            "session_type": "paper_runtime_monitoring",
            "binding_id": binding_id,
            "runtime_binding_id": binding_id,
            "runtime_id": str(binding.get("runtime_id") or ""),
            "capital_pool_id": str(binding.get("capital_pool_id") or ""),
            "deployment_stage": "paper",
            "status": "running",
            "started_at": now,
            "ended_at": None,
            "restart_count": restart_count,
            "stale_after_seconds": self._monitoring_heartbeat_stale_after,
            "last_heartbeat_at": None,
            "ended_reason": None,
        }
        self._monitoring_sessions[session_id] = session
        self._persist_monitoring_sessions()
        self._publish_snapshot()
        return session_id

    def _end_monitoring_session(
        self,
        session_id: Optional[str],
        *,
        reason: str,
        ended_at: Optional[str] = None,
        staleness: Optional[Dict[str, Any]] = None,
        error: Optional[str] = None,
        force: bool = False,
    ) -> None:
        if not session_id:
            return
        session = self._monitoring_sessions.get(session_id)
        if not session:
            return
        if session.get("ended_at") not in (None, ""):
            return
        if not force and not self._monitoring_session_open(session):
            return
        session["ended_at"] = ended_at or _iso_now()
        session["status"] = "ended"
        session["ended_reason"] = reason
        session["terminal_reason"] = reason
        if staleness is not None:
            session["staleness"] = dict(staleness)
        if error:
            session["last_error"] = error
        self._persist_monitoring_sessions()
        self._publish_snapshot()

    def _monitoring_staleness(
        self,
        session: Dict[str, Any],
        summary: Optional[Dict[str, Any]],
        *,
        now: datetime,
    ) -> Optional[Dict[str, Any]]:
        heartbeat_at_raw = None
        if summary:
            heartbeat_at_raw = summary.get("last_heartbeat_at")
        heartbeat_at_raw = heartbeat_at_raw or session.get("last_heartbeat_at")
        heartbeat_at = _parse_rfc3339(heartbeat_at_raw)
        if heartbeat_at is None:
            started_at = _parse_rfc3339(session.get("started_at"))
            if started_at is None:
                return None
            age_seconds = (now - started_at).total_seconds()
            if age_seconds <= self._monitoring_heartbeat_stale_after:
                return None
            return {
                "status": "stale",
                "reason": "missing_heartbeat",
                "last_known_at": session.get("started_at"),
                "age_seconds": int(age_seconds),
                "threshold_seconds": self._monitoring_heartbeat_stale_after,
            }

        age_seconds = (now - heartbeat_at).total_seconds()
        if age_seconds <= self._monitoring_heartbeat_stale_after:
            return None
        return {
            "status": "stale",
            "reason": "stale_heartbeat",
            "last_known_at": str(heartbeat_at_raw),
            "age_seconds": int(age_seconds),
            "threshold_seconds": self._monitoring_heartbeat_stale_after,
        }

    def _reap_stale_monitoring_sessions(
        self,
        summaries: Optional[Dict[str, Dict[str, Any]]],
    ) -> None:
        may_derive_staleness = summaries is not None
        summaries = summaries or {}
        now = datetime.now(timezone.utc)
        stale_binding_ids: List[str] = []
        changed = False
        for session_id, session in list(self._monitoring_sessions.items()):
            existing_staleness = self._monitoring_session_staleness_marker(session)
            if existing_staleness is not None and session.get("ended_at") in (None, ""):
                self._end_monitoring_session(
                    session_id,
                    reason=str(existing_staleness.get("reason") or "stale_monitoring_session"),
                    staleness=existing_staleness,
                    force=True,
                )
                binding_id = str(session.get("binding_id") or session.get("runtime_binding_id") or "")
                if binding_id:
                    stale_binding_ids.append(binding_id)
                continue
            if not self._monitoring_session_open(session):
                continue
            runtime_id = str(session.get("runtime_id") or "")
            summary = summaries.get(runtime_id)
            if summary and summary.get("last_heartbeat_at"):
                session["last_heartbeat_at"] = summary.get("last_heartbeat_at")
                session["heartbeat_status"] = summary.get("state") or summary.get("connectivity_status") or "active"
                binding_id = str(session.get("binding_id") or session.get("runtime_binding_id") or "")
                entry = self._workers.get(binding_id)
                if entry is not None:
                    entry.last_heartbeat_at = str(summary.get("last_heartbeat_at"))
                    entry.heartbeat_status = str(session["heartbeat_status"])
                changed = True
            if not may_derive_staleness:
                continue
            staleness = self._monitoring_staleness(session, summary, now=now)
            if staleness is None:
                continue
            self._end_monitoring_session(
                session_id,
                reason=staleness["reason"],
                staleness=staleness,
            )
            changed = False
            binding_id = str(session.get("binding_id") or session.get("runtime_binding_id") or "")
            if binding_id:
                stale_binding_ids.append(binding_id)
        if changed:
            self._persist_monitoring_sessions()
            self._publish_snapshot()
        for binding_id in stale_binding_ids:
            if binding_id in self._workers:
                self._terminate_worker(
                    binding_id,
                    reason="monitoring heartbeat stale",
                )

    def _fetch_runtime_summaries(self) -> Optional[Dict[str, Dict[str, Any]]]:
        if not self._telemetry_url:
            return None
        try:
            import urllib.request

            headers = {
                "Accept": "application/json",
                "X-Tenant-Id": self._telemetry_tenant_id,
            }
            if self._telemetry_service_token:
                headers["Authorization"] = (
                    f"Bearer {self._telemetry_service_token}"
                )
            req = urllib.request.Request(
                f"{self._telemetry_url}/api/telemetry/runtime-summaries",
                headers=headers,
                method="GET",
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            summaries = payload.get("summaries", []) if isinstance(payload, dict) else []
            normalized = {
                str(item.get("runtime_id") or item.get("id") or ""): item
                for item in summaries
                if isinstance(item, dict) and str(item.get("runtime_id") or item.get("id") or "").strip()
            }
            with self._lock:
                self._monitoring_last_error = None
                self._publish_snapshot()
            return normalized
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self._monitoring_last_error = f"runtime summary fetch failed: {type(exc).__name__}: {exc}"
                self._publish_snapshot()
            log.warning("could not fetch runtime summaries from telemetry: %s", exc)
            return None

    # ------------------------------------------------------------------
    # Runtime-manager polling
    # ------------------------------------------------------------------

    @property
    def _token(self) -> str:
        auth = getattr(self, "_runtime_manager_auth", None)
        if auth is None:
            return str(getattr(self, "_explicit_runtime_manager_token", None) or "")
        try:
            return auth.token
        except OSError:
            return ""

    @_token.setter
    def _token(self, value: Optional[str | RuntimeManagerAuthConfig]) -> None:
        if isinstance(value, RuntimeManagerAuthConfig):
            self._explicit_runtime_manager_token = None
            self._runtime_manager_auth = value
            return
        cleaned = (
            str(value).strip()
            if value is not None and str(value).strip()
            else None
        )
        self._explicit_runtime_manager_token = cleaned
        if cleaned is not None:
            self._runtime_manager_auth = resolve_runtime_manager_auth(token=cleaned)
        else:
            self._runtime_manager_auth = RuntimeManagerAuthConfig(
                token="",
                source="argument",
                used_default=False,
            )

    def _runtime_manager_headers(self) -> Dict[str, str]:
        auth = getattr(self, "_runtime_manager_auth", None)
        if auth is None:
            tok = getattr(self, "_explicit_runtime_manager_token", None)
            return {"Authorization": f"Bearer {tok}"} if tok else {}
        if (
            not auth.configured
            and auth.source != "token_file"
        ):
            return {}
        return auth.headers()

    def _fetch_fleet_state(
        self,
    ) -> Optional[Tuple[List[Dict[str, Any]], Set[str], List[Dict[str, Any]]]]:
        """Fetch the canonical fleet desired state from the runtime-manager or store.

        Calls the LOOP-AUTO-RT-001 stable endpoint:
            GET /api/runtime-fleet/desired-state?stage=paper&include_excluded=true

        Returns
        -------
        (desired_bindings, excluded_binding_ids, excluded_bindings) on success:
            desired_bindings     — list of active paper RuntimeBinding dicts the
                                   reconciler must run exactly one worker for
            excluded_binding_ids — set of binding_ids that must be stopped
                                   (paused, retired, failed, or draining)
            excluded_bindings    — list of excluded RuntimeBinding dicts
        None when the runtime-manager is unreachable or returns an error —
        callers must treat None as "unknown desired state" and must not modify
        the running fleet (no starts, no stops).
        """
        if self._store is not None:
            all_bindings = [b.to_dict() for b in self._store.list_all()]
            valid_bindings: List[Dict[str, Any]] = []
            excluded_ids: Set[str] = set()
            excluded: List[Dict[str, Any]] = []
            for b in all_bindings:
                if b.get("deployment_mode") != "paper":
                    continue
                if b.get("status") == "active":
                    is_valid, _ = validate_executable_binding(b)
                    if is_valid:
                        valid_bindings.append(b)
                    else:
                        excluded_ids.add(str(b.get("binding_id")))
                        excluded.append(b)
                else:
                    excluded_ids.add(str(b.get("binding_id")))
                    excluded.append(b)
            return (valid_bindings, excluded_ids, excluded)

        if not self._url:
            return ([], set(), [])
        try:
            import urllib.request

            headers: Dict[str, str] = {
                "Accept": "application/json",
                **self._runtime_manager_headers(),
            }
            req = urllib.request.Request(
                f"{self._url}/api/runtime-fleet/desired-state"
                "?stage=paper&include_excluded=true",
                headers=headers,
                method="GET",
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            bindings_raw = payload.get("bindings", []) if isinstance(payload, dict) else []
            excluded = payload.get("excluded", []) if isinstance(payload, dict) else []
            excluded_ids: Set[str] = {
                str(e["binding_id"])
                for e in excluded
                if isinstance(e, dict) and e.get("binding_id")
            }
            valid_bindings: List[Dict[str, Any]] = []
            for b in bindings_raw:
                if not isinstance(b, dict):
                    continue
                is_valid, reason = validate_executable_binding(b)
                if is_valid:
                    valid_bindings.append(b)
                else:
                    b_id = str(b.get("binding_id") or "<unknown>")
                    log.warning(
                        "rejecting non-executable paper fleet child binding %s: %s",
                        b_id,
                        reason,
                    )
                    if b.get("binding_id"):
                        excluded_ids.add(str(b["binding_id"]))
                        excluded.append(b)
            return (valid_bindings, excluded_ids, excluded)
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self._last_error = (
                    f"fleet desired state fetch failed: {type(exc).__name__}: {exc}"
                )
                self._publish_snapshot()
            log.warning(
                "could not fetch fleet desired state from runtime-manager: %s", exc
            )
            return None

    def _fetch_source_snapshot(self, symbol: str) -> Optional[Dict[str, Any]]:
        """Fetch latest stored normalized snapshot from Source Ingest.

        Returns None only for a successful response without a snapshot.
        Raises SourceSnapshotUnavailable on transport failure (timeout,
        connection error, HTTP 5xx, invalid JSON).

        Zero recurring pull: only reads from the local Source Ingest read-only
        snapshot endpoint; never pulls from an external provider.
        """
        if not self._source_ingest_url or not symbol:
            return None
        try:
            url = (
                f"{self._source_ingest_url}/api/source-ingest/snapshots/latest"
                f"?symbol={urllib.parse.quote(symbol, safe='')}"
            )
            req = urllib.request.Request(
                url,
                headers={"Accept": "application/json"},
                method="GET",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            return payload if isinstance(payload, dict) else None
        except urllib.error.HTTPError as exc:
            # 4xx (e.g. 404 market_snapshot_not_found) is Source's real
            # "no snapshot" answer; only 5xx is a transport failure.
            if 400 <= exc.code < 500:
                log.info(
                    "Source has no stored snapshot for %s (HTTP %s)", symbol, exc.code
                )
                return None
            log.warning("could not fetch Source stored snapshot for %s: %s", symbol, exc)
            raise SourceSnapshotUnavailable(symbol, exc) from exc
        except Exception as exc:  # noqa: BLE001
            log.warning("could not fetch Source stored snapshot for %s: %s", symbol, exc)
            raise SourceSnapshotUnavailable(symbol, exc) from exc

    def _resolve_market_snapshot(self, binding: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Resolve the latest market snapshot, falling back to the last
        successfully read snapshot for the symbol when the read is unavailable."""
        snapshot, unavailable = self._resolve_market_snapshot_ex(binding)
        self._last_resolve_unavailable = unavailable
        if unavailable:
            symbol = _clean_text(binding.get("symbol") or (binding.get("metadata") or {}).get("symbol") or "")
            return self._source_snapshot_cache.get(symbol)
        return snapshot

    def _resolve_market_snapshot_ex(
        self, binding: Dict[str, Any]
    ) -> "tuple[Optional[Dict[str, Any]], bool]":
        """Resolve the latest snapshot; returns (snapshot, unavailable)."""
        raw = binding.get("market_input")
        if not isinstance(raw, dict):
            metadata = binding.get("metadata") if isinstance(binding.get("metadata"), dict) else {}
            raw = metadata.get("market_input")
        if isinstance(raw, dict):
            return raw, False
        symbol = _clean_text(binding.get("symbol") or (binding.get("metadata") or {}).get("symbol") or "")
        if self._source_ingest_url and symbol:
            try:
                snap = self._fetch_source_snapshot(symbol)
            except SourceSnapshotUnavailable as exc:
                count = self._source_unavailable_counts.get(symbol, 0) + 1
                self._source_unavailable_counts[symbol] = count
                has_cache = symbol in self._source_snapshot_cache
                log.warning(
                    "market input unavailable for %s (%s, consecutive=%d, cached_snapshot=%s)",
                    symbol,
                    type(exc.cause).__name__,
                    count,
                    has_cache,
                )
                self._source_unavailable_errors[symbol] = type(exc.cause).__name__
                self._publish_snapshot()
                return None, True
            self._source_unavailable_counts.pop(symbol, None)
            self._source_unavailable_errors.pop(symbol, None)
            if isinstance(snap, dict):
                self._source_snapshot_cache[symbol] = snap
            self._publish_snapshot()
            return snap, False
        return None, False

    def _check_market_admission(
        self,
        binding: Dict[str, Any],
        *,
        snapshot: Optional[Dict[str, Any]] = None,
    ) -> Optional[SnapshotAdmissionDecision]:
        """Evaluate snapshot admission for a paper runtime binding."""
        metadata = binding.get("metadata") if isinstance(binding.get("metadata"), dict) else {}
        policy = binding.get("market_data_policy") or metadata.get("market_data_policy")
        has_market_requirement = bool(
            policy
            or binding.get("market_input")
            or metadata.get("market_input")
            or metadata.get("session_admission")
        )
        if not has_market_requirement:
            return None

        policy_dict = policy if isinstance(policy, dict) else {}
        session_adm = metadata.get("session_admission") if isinstance(metadata.get("session_admission"), dict) else {}
        max_age = int(
            policy_dict.get("max_age_seconds")
            or session_adm.get("max_age_seconds")
            or self._performance_mark_max_age_seconds
            or 86400
        )
        min_closes = int(policy_dict.get("minimum_closes") or 2)
        symbol = _clean_text(binding.get("symbol") or metadata.get("symbol") or "")
        binding_id = _clean_text(binding.get("binding_id") or "")

        pool_symbols = _pool_market_symbols(binding)
        if pool_symbols:
            return self._check_pool_market_admission(
                binding, pool_symbols, max_age=max_age, min_closes=min_closes, binding_id=binding_id,
            )

        if snapshot is None:
            snapshot = self._resolve_market_snapshot(binding)

        return admit_market_snapshot(
            snapshot,
            expected_symbol=symbol or None,
            max_age_seconds=max_age,
            minimum_closes=min_closes,
            now_iso=_iso_now(),
            binding_id=binding_id,
        )

    def _check_pool_market_admission(
        self,
        binding: Dict[str, Any],
        symbols: "list[str]",
        *,
        max_age: int,
        min_closes: int,
        binding_id: str,
    ) -> SnapshotAdmissionDecision:
        """Admit a pool only when every symbol the envelope needs is admitted at one bar.

        One failing symbol pauses (or keeps paused) the whole pool; a transport
        failure for any symbol is a rejection, never an admission off a cache.
        """
        now_iso = _iso_now()
        first: Optional[SnapshotAdmissionDecision] = None
        bars: Dict[str, Any] = {}
        for symbol in symbols:
            per_symbol = {**binding, "symbol": symbol, "metadata": {
                k: v for k, v in (binding.get("metadata") or {}).items() if k != "symbol"}}
            per_symbol.pop("market_input", None)
            # Same read-failure rule as a single-symbol binding: an unavailable read falls
            # back to that symbol's last read snapshot, which admission then judges by age.
            snap = self._resolve_market_snapshot(per_symbol)
            decision = admit_market_snapshot(
                snap, expected_symbol=symbol, max_age_seconds=max_age, minimum_closes=min_closes,
                now_iso=now_iso, binding_id=binding_id,
            )
            if not decision.admitted:
                return decision
            bars[symbol] = decision.event_time
            first = first or decision
        if len(set(bars.values())) != 1:
            return SnapshotAdmissionDecision(
                admitted=False,
                reason_code="market_input_bar_mismatch",
                detail="pool symbols are not at one common bar: "
                + ", ".join(f"{s}={bars[s]}" for s in symbols),
            )
        return first  # type: ignore[return-value]

    def _transition_binding(
        self,
        binding_id: str,
        new_status: str,
        *,
        metadata_patch: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Execute a binding status transition against the backing store or HTTP endpoint."""
        if hasattr(self, "_store") and self._store is not None:
            try:
                self._store.transition_status(
                    binding_id,
                    new_status,
                    metadata_patch=metadata_patch,
                )
                return True
            except Exception as exc:  # noqa: BLE001
                log.warning("failed store transition for binding %s -> %s: %s", binding_id, new_status, exc)
                return False

        if not self._url:
            return True

        try:
            import urllib.request

            headers: Dict[str, str] = {
                "Accept": "application/json",
                "Content-Type": "application/json",
                **self._runtime_manager_headers(),
            }
            body_dict: Dict[str, Any] = {"new_status": new_status}
            if metadata_patch:
                body_dict["metadata_patch"] = metadata_patch
            data = json.dumps(body_dict).encode("utf-8")
            req = urllib.request.Request(
                f"{self._url}/api/runtime-bindings/{binding_id}/transition",
                data=data,
                headers=headers,
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status in (200, 201)
        except Exception as exc:  # noqa: BLE001
            log.warning("failed HTTP transition for binding %s -> %s: %s", binding_id, new_status, exc)
            return False

    def _fetch_active_paper_bindings(self) -> Optional[List[Dict[str, Any]]]:
        """Return the active paper bindings, or None if the fetch failed.

        Deprecated: use _fetch_fleet_state() to get both desired and excluded
        bindings from the canonical LOOP-AUTO-RT-001 endpoint.  This method is
        retained for subclasses and tests that override it directly.
        """
        result = self._fetch_fleet_state()
        if result is None:
            return None
        return result[0]

    # ------------------------------------------------------------------
    # State snapshot
    # ------------------------------------------------------------------

    def snapshot(self, *, include_ended_monitoring_sessions: bool = True) -> Dict[str, Any]:
        # Capture one published generation. Never acquire the cycle lock here:
        # it may be held across worker spawn/drain and owner-service HTTP calls.
        snap = deepcopy(self._published_snapshot)
        if not include_ended_monitoring_sessions:
            snap["monitoring_sessions"] = [
                session for session in snap["monitoring_sessions"] if session["active"]
            ]
            snap["monitoring_session_count"] = len(snap["monitoring_sessions"])
        return snap

    def _publish_snapshot(self) -> None:
        """Replace the reader view atomically; only writers take the cycle lock."""
        with self._lock:
            # Sessions contain nested staleness metadata. Detach it as well as
            # the outer lists/dicts so later writer changes cannot leak through.
            self._published_snapshot = deepcopy(self._snapshot())

    def _unavailable_summary(self) -> Optional[str]:
        if not self._source_unavailable_counts:
            return None
        return "market input unavailable: " + ", ".join(
            f"{sym} error={self._source_unavailable_errors.get(sym, 'unknown')} consecutive={n}"
            for sym, n in sorted(self._source_unavailable_counts.items())
        )

    def _snapshot(self, *, include_ended_monitoring_sessions: bool = True) -> Dict[str, Any]:
        workers = []
        for entry in self._workers.values():
            pid = entry.process.pid if entry.process is not None else None
            workers.append(
                {
                    "binding_id": entry.binding_id,
                    "runtime_id": entry.runtime_id,
                    "capital_pool_id": entry.capital_pool_id,
                    "port": entry.port,
                    "pid": pid,
                    "status": entry.status,
                    "started_at": entry.started_at,
                    "monitoring_session_id": entry.monitoring_session_id,
                    "restart_count": entry.restart_count,
                    "last_exit_code": entry.last_exit_code,
                    "last_error": entry.last_error,
                    "last_heartbeat_at": entry.last_heartbeat_at,
                    "heartbeat_status": entry.heartbeat_status,
                    "fence_token": entry.fence_token,
                }
            )
        running = sum(1 for w in workers if w["status"] == "running")
        all_sessions = [
            {
                **session,
                "active": self._monitoring_session_open(session),
            }
            for session in sorted(
                self._monitoring_sessions.values(),
                key=lambda item: (
                    str(item.get("started_at") or ""),
                    str(item.get("session_id") or ""),
                ),
            )
        ]
        active_sessions = [s for s in all_sessions if s.get("active")]
        reported_sessions = (
            all_sessions if include_ended_monitoring_sessions else active_sessions
        )
        return {
            "reconciler": "paper_fleet_reconciler",
            "started_at": self._started_at,
            "last_reconcile_at": self._last_reconcile_at,
            "cycle_count": self._cycle_count,
            "last_error": self._last_error or self._unavailable_summary(),
            "market_input_unavailable_counts": dict(self._source_unavailable_counts),
            "monitoring_last_error": self._monitoring_last_error,
            "poll_interval_seconds": self._poll_interval,
            "runtime_manager_url": self._url or None,
            "telemetry_api_url": self._telemetry_url or None,
            "reconciler_id": self._reconciler_id,
            "is_leader": self._is_leader,
            "fence_token": self._fence_token if self._is_leader else None,
            "leader_store_kind": getattr(self._leader_store, "kind", None),
            "leader_lease_expires_at_ms": (
                self._lease_expires_at_ms if self._is_leader else None
            ),
            "monitoring_heartbeat_stale_after_seconds": self._monitoring_heartbeat_stale_after,
            "monitoring_session_store_path": (
                str(self._monitoring_session_store_path)
                if self._monitoring_session_store_path
                else None
            ),
            "worker_count": len(workers),
            "running_count": running,
            "workers": workers,
            "monitoring_session_count": len(reported_sessions),
            "active_monitoring_session_count": len(active_sessions),
            "ended_monitoring_session_count": len(all_sessions) - len(active_sessions),
            "monitoring_sessions": reported_sessions,
        }

    def is_ready(self) -> bool:
        return self._published_snapshot["cycle_count"] > 0


# ---------------------------------------------------------------------------
# Singleton
# ---------------------------------------------------------------------------

_RECONCILER: Optional[PaperFleetReconciler] = None


# ---------------------------------------------------------------------------
# Fail-closed paper lifecycle outbox temp reconciliation
# ---------------------------------------------------------------------------


def _strict_json_loads(raw: bytes) -> Any:
    """Decode strict UTF-8 JSON rejecting duplicate keys, NaN/Inf, overflow, and lone surrogates."""

    def _reject_duplicate_pairs(pairs: List[tuple[str, Any]]) -> Dict[str, Any]:
        obj: Dict[str, Any] = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError(f"duplicate JSON key: {key!r}")
            obj[key] = value
        return obj

    def _reject_constant(value: str) -> Any:
        raise ValueError(f"invalid JSON constant: {value}")

    def _parse_exact_finite_float(value: str) -> float:
        num = float(value)
        if not math.isfinite(num):
            raise ValueError(f"non-finite JSON float: {value!r}")
        mantissa = value.split("e", 1)[0].split("E", 1)[0]
        if num == 0.0:
            if any(ch in "123456789" for ch in mantissa):
                raise ValueError(f"lossy underflowed JSON float: {value!r}")
            return num
        try:
            exact_raw = Decimal(value)
            exact_rt = Decimal(repr(num))
        except InvalidOperation as exc:
            raise ValueError(f"unrepresentable JSON float: {value!r}") from exc
        if exact_raw != exact_rt:
            raise ValueError(f"lossy JSON float conversion: {value!r} -> {num!r}")
        return num

    payload = json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=_reject_duplicate_pairs,
        parse_constant=_reject_constant,
        parse_float=_parse_exact_finite_float,
    )
    if b"\\u" in raw and PaperFleetReconciler._has_lone_surrogate(payload):
        raise ValueError("JSON contains lone surrogate code point")
    return payload


def _canonical_json_sha256(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, allow_nan=False).encode("utf-8")
    ).hexdigest()


def _json_exact_equal(left: Any, right: Any) -> bool:
    """Type-exact JSON value equality (rejects bool/int, int/float, and non-finite floats)."""
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        if len(left) != len(right):
            return False
        return all(k in right and _json_exact_equal(v, right[k]) for k, v in left.items())
    if isinstance(left, list) and isinstance(right, list):
        if len(left) != len(right):
            return False
        return all(_json_exact_equal(lv, rv) for lv, rv in zip(left, right))
    if type(left) is not type(right):
        return False
    if isinstance(left, float):
        return (
            math.isfinite(left)
            and math.isfinite(right)
            and left == right
            and math.copysign(1.0, left) == math.copysign(1.0, right)
        )
    return left == right


def _is_finite_non_negative_number(value: Any) -> bool:
    """Return True only for finite, non-negative int/float values (excluding bool)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        fval = float(value)
    except (OverflowError, ValueError, TypeError):
        return False
    return math.isfinite(fval) and value >= 0


def _format_invalid_age_value(value: Any) -> str:
    """Format an invalid age value without crashing on huge integers."""
    if isinstance(value, int) and not isinstance(value, bool) and value.bit_length() > 1024:
        return f"<int bit_length={value.bit_length()}>"
    return repr(value)


def _stat_protection_source_file_identity(
    path: Union[str, Path],
) -> Optional[
    tuple[
        tuple[int, int, int, int, int, int],
        tuple[int, int, int, int, int, int],
        tuple[int, int],
    ]
]:
    """Capture O(1) (lstat_sig, stat_sig, parent_dev_ino) via current parent traversal."""
    try:
        raw_path = os.fspath(path)
    except TypeError:
        return None
    if not isinstance(raw_path, str) or not raw_path or "\x00" in raw_path:
        return None
    parent_path = os.path.dirname(raw_path) or "."
    try:
        pinfo = os.stat(parent_path)
    except OSError:
        return None
    if not stat.S_ISDIR(pinfo.st_mode):
        return None
    parent_dev_ino = (pinfo.st_dev, pinfo.st_ino)
    try:
        linfo = os.lstat(raw_path)
    except OSError:
        return None
    if stat.S_ISREG(linfo.st_mode):
        sig = PaperFleetReconciler._stat_identity_sig(linfo)
        return (sig, sig, parent_dev_ino)
    if stat.S_ISLNK(linfo.st_mode):
        try:
            sinfo = os.stat(raw_path)
        except OSError:
            return None
        if not stat.S_ISREG(sinfo.st_mode):
            return None
        return (
            PaperFleetReconciler._stat_identity_sig(linfo),
            PaperFleetReconciler._stat_identity_sig(sinfo),
            parent_dev_ino,
        )
    return None


def _read_json_file_checked(
    path: Union[str, Path],
) -> tuple[
    Any,
    Optional[
        tuple[
            tuple[int, int, int, int, int, int],
            tuple[int, int, int, int, int, int],
            tuple[int, int],
        ]
    ],
    Optional[str],
]:
    """Read strict JSON from a regular/symlink-to-regular file, failing closed on mid-read drift."""
    try:
        raw_path = os.fspath(path)
    except TypeError:
        return (None, None, f"invalid protection source file path: {path!r}")
    if not isinstance(raw_path, str) or not raw_path or "\x00" in raw_path:
        return (None, None, f"invalid protection source file path: {path!r}")
    id_before = _stat_protection_source_file_identity(raw_path)
    if id_before is None:
        return (None, None, f"protection source file is missing or not a regular file: {raw_path}")
    open_flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    fd = -1
    try:
        fd = os.open(raw_path, open_flags)
        finfo = os.fstat(fd)
        if (
            not stat.S_ISREG(finfo.st_mode)
            or PaperFleetReconciler._stat_identity_sig(finfo) != id_before[1]
        ):
            return (None, None, f"protection source file changed during open: {raw_path}")
        st, raw = _read_exact(fd, finfo.st_size)
        if st != "ok":
            return (None, None, f"short read on protection source file: {raw_path}")
        extra = os.read(fd, 1)
        if extra != b"" or not _fd_stat_unchanged(fd, finfo):
            return (None, None, f"protection source file changed during read: {raw_path}")
    except OSError as exc:
        return (None, None, f"{type(exc).__name__}: {exc}")
    finally:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)
    id_after = _stat_protection_source_file_identity(raw_path)
    if id_after != id_before:
        return (None, None, f"protection source file changed after read: {raw_path}")
    try:
        parsed = _strict_json_loads(raw)
    except (UnicodeDecodeError, ValueError, TypeError) as exc:
        return (None, None, f"invalid strict JSON: {exc}")
    return (parsed, id_after, None)


def _verify_protection_source_file_identities(
    source_file_identities: Any,
) -> tuple[bool, Optional[str]]:
    """Verify O(1) identities of all recorded protection source files."""
    if source_file_identities is None:
        return (True, None)
    if not isinstance(source_file_identities, Mapping):
        return (False, "source_file_identities must be a mapping")
    for label, entry in source_file_identities.items():
        if not isinstance(entry, tuple) or len(entry) != 2:
            return (False, f"malformed source_file_identities entry for {label!r}")
        src_path, expected_id = entry
        if expected_id is None:
            return (False, f"missing expected identity for protection source {label}")
        current_id = _stat_protection_source_file_identity(src_path)
        if current_id is None or current_id != expected_id:
            return (
                False,
                f"protection source {label} ({src_path}) changed or became unreadable",
            )
    return (True, None)


def _verify_applied_event_checker_sources(
    applied_event_checker: Any,
) -> tuple[bool, Optional[str]]:
    """Verify O(1) identities of any file-backed applied-events proof source."""
    if applied_event_checker is None:
        return (True, None)
    source_ids = getattr(applied_event_checker, "source_file_identities", None)
    if source_ids is not None:
        ok_src, src_err = _verify_protection_source_file_identities(source_ids)
        if not ok_src:
            return (False, src_err or "applied-events proof source changed or became unreadable")
    src_checker = getattr(applied_event_checker, "source_identity_checker", None)
    if callable(src_checker):
        ok_chk, chk_err = src_checker()
        if not ok_chk:
            return (False, chk_err or "applied-events proof source changed or became unreadable")
    return (True, None)


def _verify_target_before_unlink(
    target_path: Path,
    expected_sig: tuple[int, int, int, int, int, int],
    expected_sha256: str,
) -> tuple[bool, Optional[str]]:
    """Verify actual target file identity and SHA-256 right before unlinking temp."""
    if PaperFleetReconciler._lstat_file_state(target_path) != ("regular", expected_sig):
        return (False, "target file identity changed before unlink")
    parsed = parse_strict_paper_outbox_file(target_path)
    if (
        parsed["status"] != "ok"
        or parsed["stat_sig"] != expected_sig
        or parsed["sha256"] != expected_sha256
    ):
        return (
            False,
            f"target failed pre-unlink identity/sha256 check (status={parsed['status']})",
        )
    if PaperFleetReconciler._lstat_file_state(target_path) != ("regular", expected_sig):
        return (False, "target file identity drifted during pre-unlink verification")
    return (True, None)


def _fsync_dir(directory: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    dfd = os.open(directory, flags)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def _raw_path_has_final_dot_or_sep(raw_path: Any) -> bool:
    if not isinstance(raw_path, str) or not raw_path.strip() or "\x00" in raw_path:
        return True
    s = raw_path.replace(os.altsep, os.sep) if os.altsep else raw_path
    raw_parts = s.split(os.sep)
    return raw_parts[-1] in ("", ".", "..")


def _raw_dir_has_final_dot_component(raw_path: Any) -> bool:
    if not isinstance(raw_path, str) or not raw_path.strip() or "\x00" in raw_path:
        return True
    s = raw_path.replace(os.altsep, os.sep) if os.altsep else raw_path
    stripped = s.rstrip(os.sep)
    if not stripped:
        return False
    raw_parts = stripped.split(os.sep)
    return len(raw_parts) > 1 and raw_parts[-1] == "."


_MAX_DIR_SYMLINK_EXPANSIONS = 40


def _step_existing_dir_component(
    cur: Path,
    part: str,
    remaining_symlinks: List[int],
) -> tuple[Optional[Path], str, Optional[str]]:
    if part in ("", "."):
        return (cur, "ok", None)
    if part == "..":
        nxt = cur.parent
        try:
            st = os.stat(nxt)
        except OSError as exc:
            return (None, "error", f"cannot stat parent directory {nxt!r}: {exc}")
        if not stat.S_ISDIR(st.st_mode):
            return (None, "error", f"parent path is not a directory: {nxt!r}")
        return (nxt, "ok", None)
    cand = cur / part
    try:
        lst = os.lstat(cand)
    except FileNotFoundError as exc:
        return (None, "missing", f"directory component does not exist: {cand!r}: {exc}")
    except OSError as exc:
        return (None, "error", f"cannot lstat directory component {cand!r}: {exc}")
    if stat.S_ISLNK(lst.st_mode):
        remaining_symlinks[0] -= 1
        if remaining_symlinks[0] < 0:
            return (None, "error", f"too many levels of symbolic links resolving {cand!r}")
        try:
            link_target = os.readlink(cand)
        except OSError as exc:
            return (None, "error", f"cannot read symlink {cand!r}: {exc}")
        if not link_target or "\x00" in link_target:
            return (None, "error", f"invalid symlink target at {cand!r}: {link_target!r}")
        norm_target = link_target.replace(os.altsep, os.sep) if os.altsep else link_target
        sub_cur = Path(os.sep) if norm_target.startswith(os.sep) else cur
        for sub_part in norm_target.split(os.sep):
            if sub_part in ("", "."):
                continue
            sub_cur, sub_status, sub_err = _step_existing_dir_component(
                sub_cur,
                sub_part,
                remaining_symlinks,
            )
            if sub_status != "ok" or sub_cur is None:
                return (
                    None,
                    "error",
                    f"broken symlink expansion for {cand!r} -> {link_target!r}: {sub_err}",
                )
        try:
            target_st = os.stat(sub_cur)
        except OSError as exc:
            return (None, "error", f"cannot stat symlink target {sub_cur!r}: {exc}")
        if not stat.S_ISDIR(target_st.st_mode):
            return (None, "error", f"symlink target is not a directory: {sub_cur!r}")
        return (sub_cur, "ok", None)
    if stat.S_ISDIR(lst.st_mode):
        return (cand, "ok", None)
    return (None, "error", f"path component is not a directory: {cand}")


def _resolve_dir_path_filesystem_order(
    raw_path: Union[str, Path],
    *,
    allow_missing_tail: bool = False,
) -> tuple[Optional[Path], Optional[str]]:
    try:
        raw_str = os.fspath(raw_path)
    except TypeError as exc:
        return (None, f"invalid directory path: {exc}")
    if not isinstance(raw_str, str) or not raw_str.strip() or "\x00" in raw_str:
        return (None, f"directory path must be non-empty without NUL bytes: {raw_str!r}")
    s = raw_str.replace(os.altsep, os.sep) if os.altsep else raw_str
    is_abs = s.startswith(os.sep)
    if is_abs:
        cur = Path(os.sep)
    else:
        try:
            cwd = os.getcwd()
            cwd_st = os.stat(cwd)
            real_cwd = os.path.realpath(cwd, strict=True)
            real_cwd_st = os.stat(real_cwd)
        except OSError as exc:
            return (None, f"cannot resolve current working directory: {exc}")
        if (
            not stat.S_ISDIR(cwd_st.st_mode)
            or not stat.S_ISDIR(real_cwd_st.st_mode)
            or (cwd_st.st_dev, cwd_st.st_ino) != (real_cwd_st.st_dev, real_cwd_st.st_ino)
        ):
            return (None, f"current working directory resolution mismatch: {cwd!r}")
        cur = Path(real_cwd)

    raw_tokens = [p for p in s.split(os.sep) if p != ""]
    raw_consumed: List[str] = []
    missing_tail: List[str] = []
    remaining_symlinks = [_MAX_DIR_SYMLINK_EXPANSIONS]

    for idx, part in enumerate(raw_tokens):
        nxt, status, err = _step_existing_dir_component(cur, part, remaining_symlinks)
        if status == "ok" and nxt is not None:
            cur = nxt
            raw_consumed.append(part)
            continue
        if status == "error":
            return (None, err or f"cannot resolve directory path {raw_str!r}")
        if not allow_missing_tail:
            return (None, err or f"directory path does not exist: {raw_str!r}")
        tail = raw_tokens[idx:]
        if any(tp in ("", ".", "..") for tp in tail):
            return (
                None,
                f"cannot resolve traversal past missing directory in {raw_str!r}",
            )
        missing_tail = tail
        break

    if is_abs:
        existing_raw_prefix = (os.sep + os.sep.join(raw_consumed)) if raw_consumed else os.sep
    else:
        existing_raw_prefix = os.sep.join(raw_consumed) if raw_consumed else "."

    try:
        kernel_st = os.stat(existing_raw_prefix)
        resolved_st = os.stat(cur)
        strict_real = os.path.realpath(existing_raw_prefix, strict=True)
        strict_real_st = os.stat(strict_real)
    except OSError as exc:
        return (None, f"cannot verify directory identity for {existing_raw_prefix!r}: {exc}")

    if (
        not stat.S_ISDIR(kernel_st.st_mode)
        or not stat.S_ISDIR(resolved_st.st_mode)
        or not stat.S_ISDIR(strict_real_st.st_mode)
        or (kernel_st.st_dev, kernel_st.st_ino) != (resolved_st.st_dev, resolved_st.st_ino)
        or (kernel_st.st_dev, kernel_st.st_ino) != (strict_real_st.st_dev, strict_real_st.st_ino)
    ):
        return (None, f"directory resolution identity mismatch: {existing_raw_prefix!r}")

    resolved_existing = Path(strict_real)
    if missing_tail:
        first_new = missing_tail[0]
        raw_first_new = os.path.join(existing_raw_prefix, first_new)
        resolved_first_new = resolved_existing / first_new
        try:
            os.lstat(resolved_first_new)
            return (
                None,
                f"missing directory component unexpectedly exists at {resolved_first_new!r}",
            )
        except FileNotFoundError:
            pass
        except OSError as exc:
            return (None, f"cannot verify absence of {resolved_first_new!r}: {exc}")
        try:
            os.lstat(raw_first_new)
            return (
                None,
                f"missing directory component unexpectedly exists at {raw_first_new!r}",
            )
        except FileNotFoundError:
            pass
        except OSError as exc:
            return (None, f"cannot verify absence of {raw_first_new!r}: {exc}")
        return (resolved_existing.joinpath(*missing_tail), None)
    return (resolved_existing, None)


def _canonicalize_leaf_path_strict(
    raw_path: Union[str, Path],
    *,
    allow_missing_parent: bool = False,
) -> tuple[Optional[Path], Optional[str]]:
    try:
        raw_str = os.fspath(raw_path)
    except TypeError as exc:
        return (None, f"invalid leaf path: {exc}")
    if _raw_path_has_final_dot_or_sep(raw_str):
        return (
            None,
            f"path must name a leaf file without trailing separator or dot component: {raw_str!r}",
        )
    s = raw_str.replace(os.altsep, os.sep) if os.altsep else raw_str
    idx = s.rfind(os.sep)
    if idx == -1:
        leaf = s
        try:
            cwd = os.getcwd()
        except OSError as exc:
            return (None, f"cannot determine current working directory: {exc}")
        resolved_parent, err = _resolve_dir_path_filesystem_order(
            cwd,
            allow_missing_tail=False,
        )
    else:
        raw_parent = s[:idx] if idx > 0 else os.sep
        leaf = s[idx + 1 :]
        resolved_parent, err = _resolve_dir_path_filesystem_order(
            raw_parent,
            allow_missing_tail=allow_missing_parent,
        )
    if err is not None or resolved_parent is None:
        return (None, err or f"cannot resolve parent directory for {raw_str!r}")
    return (resolved_parent / leaf, None)


def _is_path_within(path: Union[str, Path], parent: Union[str, Path]) -> bool:
    resolved_parent, parent_err = _resolve_dir_path_filesystem_order(
        parent,
        allow_missing_tail=False,
    )
    if parent_err is not None or resolved_parent is None:
        return True
    parent_str = os.path.normpath(str(resolved_parent))
    canon_path, path_err = _canonicalize_leaf_path_strict(
        path,
        allow_missing_parent=True,
    )
    if path_err is not None or canon_path is None:
        canon_path, path_err = _resolve_dir_path_filesystem_order(
            path,
            allow_missing_tail=True,
        )
    if path_err is not None or canon_path is None:
        return True
    try:
        canon_str = os.path.normpath(str(canon_path))
        if os.path.commonpath([canon_str, parent_str]) == parent_str:
            return True
    except ValueError:
        return True
    try:
        lst = os.lstat(canon_path)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if stat.S_ISLNK(lst.st_mode):
        try:
            real_path = os.path.normpath(os.path.realpath(os.fspath(canon_path), strict=False))
            return os.path.commonpath([real_path, parent_str]) == parent_str
        except (OSError, ValueError, TypeError):
            return True
    return False


def _canonicalize_leaf_path(path: Union[str, Path]) -> Path:
    """Return a CWD-independent absolute path resolving parent dirs in filesystem order without dereferencing the leaf."""
    resolved, err = _canonicalize_leaf_path_strict(path)
    if err is not None or resolved is None:
        raise ValueError(err or f"invalid leaf path: {path!r}")
    return resolved


def parse_strict_paper_outbox_file(path: Path) -> Dict[str, Any]:
    """Read and strictly validate a ``paper_lifecycle_telemetry_outbox.v1`` file."""
    path = Path(path)
    kind, lsig = PaperFleetReconciler._lstat_file_state(path)
    if kind == "absent":
        return {"status": "absent", "error": f"file does not exist: {path}"}
    if kind != "regular" or lsig is None:
        return {"status": "non_regular", "error": f"file is not a regular non-symlink file: {path}"}
    opened = _open_regular_readonly(path)
    if opened is None:
        return {"status": "unreadable", "error": f"unable to open regular file read-only: {path}"}
    fd, finfo = opened
    try:
        if PaperFleetReconciler._stat_identity_sig(finfo) != lsig:
            return {"status": "stat_changed", "error": f"file changed during open: {path}"}
        read_status, raw = _read_exact(fd, finfo.st_size)
        if read_status != "ok":
            return {"status": "unreadable", "error": f"short read ({read_status}) on: {path}"}
        try:
            extra = os.read(fd, 1)
        except OSError as exc:
            return {"status": "unreadable", "error": f"trailing read failed: {exc}"}
        if extra != b"":
            return {"status": "stat_changed", "error": f"file grew during read: {path}"}
        if not _fd_stat_unchanged(fd, finfo):
            return {"status": "stat_changed", "error": f"file metadata changed during read: {path}"}
    finally:
        os.close(fd)

    if PaperFleetReconciler._lstat_file_state(path) != ("regular", lsig):
        return {"status": "stat_changed", "error": f"file lstat changed after read: {path}"}

    try:
        payload = _strict_json_loads(raw)
    except (UnicodeDecodeError, ValueError, TypeError) as exc:
        return {"status": "invalid_json", "error": f"invalid strict JSON: {exc}"}

    if not isinstance(payload, dict):
        return {"status": "invalid_schema", "error": "outbox root must be a JSON object"}

    if "admitted_batches" in payload:
        batches = payload["admitted_batches"]
        if not isinstance(batches, list) or any(
            not isinstance(b, str) or not b for b in batches
        ):
            return {
                "status": "invalid_schema",
                "error": "outbox admitted_batches must be a list of non-empty strings",
            }

    try:
        LifecycleTelemetryOutbox._validate_state(payload)
    except (TypeError, ValueError, KeyError) as exc:
        return {"status": "invalid_schema", "error": f"outbox schema validation failed: {exc}"}

    return {
        "status": "ok",
        "payload": payload,
        "stat_sig": lsig,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "bytes": len(raw),
    }


def _validate_strict_binding_id_value(
    value: Any,
    *,
    label: str,
) -> tuple[Optional[str], Optional[str]]:
    """Validate that a binding identifier is a non-empty, already-trimmed string."""
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        return (None, f"{label} must be a non-empty trimmed string without surrounding whitespace")
    return (value, None)


_MAX_SCOPE_CONTAINER_DEPTH = 4
_SCOPE_CONTAINER_KEYS = ("metadata", "policy_envelope", "correlation_envelope")


def _iter_scope_containers(
    obj: Mapping[str, Any],
    *,
    label: str,
    include_correlation: bool = True,
) -> tuple[List[tuple[Mapping[str, Any], str, bool]], Optional[str]]:
    """Collect ``obj`` plus nested ``metadata``/``policy_envelope`` (and optional ``correlation_envelope``) containers."""
    containers: List[tuple[Mapping[str, Any], str, bool]] = []
    sub_keys = _SCOPE_CONTAINER_KEYS if include_correlation else ("metadata", "policy_envelope")
    queue: List[tuple[Mapping[str, Any], str, int, bool]] = [(obj, label, 0, False)]
    seen_ids: Set[int] = {id(obj)}
    q_idx = 0
    while q_idx < len(queue):
        cur, cur_label, depth, is_corr = queue[q_idx]
        q_idx += 1
        containers.append((cur, cur_label, is_corr))
        for sub_key in sub_keys:
            if sub_key in cur and cur[sub_key] is not None:
                sub = cur[sub_key]
                if not isinstance(sub, Mapping):
                    return ([], f"{cur_label}.{sub_key} must be a JSON object")
                if depth >= _MAX_SCOPE_CONTAINER_DEPTH:
                    return (
                        [],
                        f"{cur_label}.{sub_key} exceeds maximum scope container nesting depth",
                    )
                sub_id = id(sub)
                if sub_id in seen_ids:
                    return ([], f"{cur_label}.{sub_key} contains cyclic reference")
                seen_ids.add(sub_id)
                queue.append(
                    (sub, f"{cur_label}.{sub_key}", depth + 1, is_corr or (sub_key == "correlation_envelope"))
                )
    return (containers, None)


def _validate_strict_state_filename_value(
    value: Any,
    *,
    label: str,
) -> tuple[Optional[str], Optional[str]]:
    """Validate that a ``state_filename`` identifier is a safe, non-empty, already-trimmed basename."""
    if (
        not isinstance(value, str)
        or not value.strip()
        or value != value.strip()
        or "\x00" in value
        or value in (".", "..")
        or os.sep in value
        or (os.altsep and os.altsep in value)
    ):
        return (None, f"{label} must be a valid non-empty trimmed state_filename, got {value!r}")
    return (value, None)


def _collect_state_filename_entries(
    obj: Any,
    *,
    source_label: str,
    skip_top_key: Optional[str] = None,
) -> List[tuple[str, str, Any]]:
    found: List[tuple[str, str, Any]] = []
    stack: List[tuple[str, Any, bool]] = [(source_label, obj, True)]
    while stack:
        path_label, node, is_root = stack.pop()
        if isinstance(node, Mapping):
            for key, value in node.items():
                if is_root and skip_top_key is not None and key == skip_top_key:
                    continue
                if key == "state_filename":
                    found.append((f"{path_label}.state_filename", "state_filename", value))
                elif isinstance(value, (Mapping, list, tuple)):
                    stack.append((f"{path_label}.{key}", value, False))
        elif isinstance(node, (list, tuple)):
            for idx, item in enumerate(node):
                if isinstance(item, (Mapping, list, tuple)):
                    stack.append((f"{path_label}[{idx}]", item, False))
    return found


def _validate_optional_binding_aliases(
    entry: Mapping[str, Any],
    *,
    expected_binding_id: str,
    field_label: str,
    allow_null_values: bool = True,
) -> Optional[str]:
    """Require exact agreement for optional state_filename and nested binding aliases."""
    containers, container_err = _iter_scope_containers(
        entry,
        label=field_label,
        include_correlation=True,
    )
    if container_err is not None:
        return container_err
    expected_sf = _binding_state_filename(expected_binding_id)
    for sub, sub_label, _is_corr in containers:
        for key in ("binding_id", "runtime_binding_id"):
            if key in sub and not (allow_null_values and sub[key] is None):
                val, err = _validate_strict_binding_id_value(
                    sub[key],
                    label=f"{sub_label}.{key}",
                )
                if err is not None or val != expected_binding_id:
                    return (
                        err
                        or f"{sub_label}.{key} {val!r} conflicts with {expected_binding_id!r}"
                    )
        if "state_filename" in sub and not (allow_null_values and sub["state_filename"] is None):
            sf_val, sf_err = _validate_strict_state_filename_value(
                sub["state_filename"],
                label=f"{sub_label}.state_filename",
            )
            if sf_err is not None or sf_val != expected_sf:
                return (
                    sf_err
                    or f"{sub_label}.state_filename {sf_val!r} conflicts with {expected_sf!r}"
                )
    return None


def _extract_snapshot_binding_id(
    entry: Mapping[str, Any],
    *,
    field_label: str,
) -> tuple[Optional[str], Optional[str]]:
    bid, bid_err = _validate_strict_binding_id_value(
        entry.get("binding_id"),
        label=f"{field_label} entry binding_id",
    )
    if bid_err is not None or bid is None:
        return (None, bid_err or f"{field_label} entry missing valid string binding_id")
    if "runtime_binding_id" in entry and entry["runtime_binding_id"] is not None:
        raw_rbid, rbid_err = _validate_strict_binding_id_value(
            entry["runtime_binding_id"],
            label=f"{field_label} entry runtime_binding_id",
        )
        if rbid_err is not None or raw_rbid != bid:
            return (
                None,
                rbid_err or f"{field_label} entry has invalid or conflicting runtime_binding_id",
            )
    alias_err = _validate_optional_binding_aliases(
        entry,
        expected_binding_id=bid,
        field_label=field_label,
    )
    if alias_err is not None:
        return (None, alias_err)
    return (bid, None)


def _extract_monitoring_session_binding_id(
    entry: Mapping[str, Any],
    *,
    field_label: str,
) -> tuple[Optional[str], Optional[str]]:
    """Extract and validate binding identity from a monitoring session entry."""
    bid: Optional[str] = None
    if "binding_id" in entry and entry["binding_id"] is not None:
        bid, bid_err = _validate_strict_binding_id_value(
            entry["binding_id"],
            label=f"{field_label} entry binding_id",
        )
        if bid_err is not None or bid is None:
            return (None, bid_err or f"{field_label} entry has invalid binding_id")
    rbid: Optional[str] = None
    if "runtime_binding_id" in entry and entry["runtime_binding_id"] is not None:
        rbid, rbid_err = _validate_strict_binding_id_value(
            entry["runtime_binding_id"],
            label=f"{field_label} entry runtime_binding_id",
        )
        if rbid_err is not None or rbid is None:
            return (None, rbid_err or f"{field_label} entry has invalid runtime_binding_id")
    if bid is not None and rbid is not None and bid != rbid:
        return (None, f"{field_label} entry has conflicting binding_id and runtime_binding_id")
    resolved = bid if bid is not None else rbid
    if resolved is None:
        return (None, f"{field_label} entry missing valid string binding_id or runtime_binding_id")
    alias_err = _validate_optional_binding_aliases(
        entry,
        expected_binding_id=resolved,
        field_label=field_label,
    )
    if alias_err is not None:
        return (None, alias_err)
    return (resolved, None)


def _collect_binding_identity_entries(
    obj: Any,
    *,
    source_label: str,
    skip_top_key: Optional[str] = None,
) -> List[tuple[str, str, Any]]:
    found: List[tuple[str, str, Any]] = []
    stack: List[tuple[str, Any, bool]] = [(source_label, obj, True)]
    while stack:
        path_label, node, is_root = stack.pop()
        if isinstance(node, Mapping):
            for key, value in node.items():
                if is_root and skip_top_key is not None and key == skip_top_key:
                    continue
                if key in ("binding_id", "runtime_binding_id"):
                    found.append((f"{path_label}.{key}", key, value))
                elif isinstance(value, (Mapping, list, tuple)):
                    stack.append((f"{path_label}.{key}", value, False))
        elif isinstance(node, (list, tuple)):
            for idx, item in enumerate(node):
                if isinstance(item, (Mapping, list, tuple)):
                    stack.append((f"{path_label}[{idx}]", item, False))
    return found


def _validate_outbox_payload_binding_identities(
    outbox_payload: Mapping[str, Any],
    *,
    state_filename: str,
    expected_binding_id: Optional[str],
    source_label: str,
) -> List[str]:
    mismatches: List[str] = []
    for path_label, _key, value in _collect_binding_identity_entries(
        outbox_payload,
        source_label=source_label,
    ):
        if not isinstance(value, str) or not value.strip() or value != value.strip():
            mismatches.append(f"{path_label}: invalid binding identity {value!r}")
        elif _binding_state_filename(value) != state_filename or (
            expected_binding_id is not None and value != expected_binding_id
        ):
            mismatches.append(
                f"{path_label}: {value!r} does not match target binding "
                f"{expected_binding_id or state_filename!r}"
            )
    for path_label, _key, value in _collect_state_filename_entries(
        outbox_payload,
        source_label=source_label,
    ):
        sf_val, sf_err = _validate_strict_state_filename_value(value, label=path_label)
        if sf_err is not None or sf_val is None:
            mismatches.append(sf_err or f"{path_label}: invalid state_filename {value!r}")
        elif sf_val != state_filename or (
            expected_binding_id is not None and sf_val != _binding_state_filename(expected_binding_id)
        ):
            mismatches.append(
                f"{path_label}: {sf_val!r} does not match target state_filename "
                f"{state_filename!r}"
            )
    return mismatches


_PAPER_SCOPE_SCALAR_KEYS = (
    "deployment_mode",
    "deployment_stage",
    "execution_mode",
    "stage",
    "environment",
)


def _validate_paper_scope_fields(
    obj: Mapping[str, Any],
    *,
    label: str,
    check_reconciler: bool = False,
) -> Optional[str]:
    """Reject explicit non-paper scope fields on desired/fleet/proof/outbox objects."""
    containers, container_err = _iter_scope_containers(
        obj,
        label=label,
        include_correlation=True,
    )
    if container_err is not None:
        return container_err
    for cur, cur_label, is_corr in containers:
        if "fleet_stages" in cur:
            stages = cur["fleet_stages"]
            if (
                not isinstance(stages, list)
                or not stages
                or any(not isinstance(s, str) or s != "paper" for s in stages)
            ):
                return f"{cur_label}.fleet_stages must be a non-empty list containing only 'paper': {stages!r}"
        for key in _PAPER_SCOPE_SCALAR_KEYS:
            if key in cur and cur[key] != "paper":
                return f"{cur_label}.{key} must be 'paper', got {cur[key]!r}"
        if check_reconciler and "reconciler" in cur and cur["reconciler"] != "paper_fleet_reconciler":
            return f"{cur_label}.reconciler must be 'paper_fleet_reconciler', got {cur['reconciler']!r}"
    return None


def _validate_paper_outbox_payload_scope(
    outbox_payload: Mapping[str, Any],
    *,
    source_label: str,
) -> List[str]:
    """Verify outbox top-level, chain checkpoints, and pending records stay within paper scope."""
    mismatches: List[str] = []
    top_err = _validate_paper_scope_fields(outbox_payload, label=source_label)
    if top_err is not None:
        mismatches.append(top_err)
    chains = outbox_payload.get("chains")
    if isinstance(chains, Mapping):
        for jid, cp in chains.items():
            if not isinstance(cp, Mapping):
                continue
            cp_label = f"{source_label}.chains[{jid!r}]"
            cp_err = _validate_paper_scope_fields(cp, label=cp_label)
            if cp_err is not None:
                mismatches.append(cp_err)
            env = cp.get("correlation_envelope")
            if isinstance(env, Mapping):
                env_val = env.get("environment")
                if env_val != "paper":
                    mismatches.append(
                        f"{cp_label}.correlation_envelope.environment must be 'paper', got {env_val!r}"
                    )
                else:
                    env_err = _validate_paper_scope_fields(env, label=f"{cp_label}.correlation_envelope")
                    if env_err is not None:
                        mismatches.append(env_err)
    pending = outbox_payload.get("pending")
    if isinstance(pending, list):
        for idx, rec in enumerate(pending):
            if not isinstance(rec, Mapping):
                continue
            r_label = f"{source_label}.pending[{idx}]"
            r_err = _validate_paper_scope_fields(rec, label=r_label)
            if r_err is not None:
                mismatches.append(r_err)
            payload = rec.get("payload")
            if not isinstance(payload, Mapping):
                continue
            p_label = f"{r_label}.payload"
            p_err = _validate_paper_scope_fields(payload, label=p_label)
            if p_err is not None:
                mismatches.append(p_err)
            env = payload.get("correlation_envelope")
            if isinstance(env, Mapping):
                env_val = env.get("environment")
                if env_val != "paper":
                    mismatches.append(
                        f"{p_label}.correlation_envelope.environment must be 'paper', got {env_val!r}"
                    )
                else:
                    env_err = _validate_paper_scope_fields(env, label=f"{p_label}.correlation_envelope")
                    if env_err is not None:
                        mismatches.append(env_err)
    return mismatches


def _validate_strict_tenant_id_value(value: Any, *, label: str) -> tuple[Optional[str], Optional[str]]:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        return (None, f"{label} must be a non-empty trimmed string, got {value!r}")
    return (value, None)


def _extract_optional_tenant_ids(
    obj: Mapping[str, Any],
    *,
    label: str,
    include_lookup: bool = True,
    allow_null_top_tenant: bool = False,
) -> tuple[Optional[str], Optional[str]]:
    """Validate and reconcile any tenant identifiers present on a mapping and nested scope containers."""
    containers, container_err = _iter_scope_containers(
        obj,
        label=label,
        include_correlation=True,
    )
    if container_err is not None:
        return (None, container_err)
    found: List[tuple[str, str]] = []
    for cur, cur_label, _is_corr in containers:
        cur_keys = ("tenant_id", "lookup_tenant_id") if include_lookup else ("tenant_id",)
        for key in cur_keys:
            if key not in cur:
                continue
            if allow_null_top_tenant and cur is obj and key == "tenant_id" and cur[key] is None:
                continue
            val, err = _validate_strict_tenant_id_value(cur[key], label=f"{cur_label}.{key}")
            if err is not None or val is None:
                return (None, err or f"invalid {cur_label}.{key}")
            found.append((f"{cur_label}.{key}", val))
    distinct = {val for _path, val in found}
    if len(distinct) > 1:
        return (None, f"{label} has conflicting tenant_id values: {found!r}")
    return (next(iter(distinct)) if distinct else None, None)


def _extract_receipt_tenant_id(receipt: Mapping[str, Any]) -> tuple[Optional[str], Optional[str]]:
    """Validate and reconcile tenant_id values across receipt and binding_protection metadata."""
    rec_tid, rec_err = _extract_optional_tenant_ids(
        receipt,
        label="receipt",
        include_lookup=True,
        allow_null_top_tenant=True,
    )
    if rec_err is not None:
        return (None, rec_err)
    bp = receipt.get("binding_protection")
    bp_tid: Optional[str] = None
    if isinstance(bp, Mapping):
        bp_tid, bp_err = _extract_optional_tenant_ids(
            bp,
            label="receipt.binding_protection",
            include_lookup=True,
            allow_null_top_tenant=True,
        )
        if bp_err is not None:
            return (None, bp_err)
    if rec_tid is not None and bp_tid is not None and rec_tid != bp_tid:
        return (
            None,
            f"receipt has conflicting tenant_id values: receipt={rec_tid!r}, binding_protection={bp_tid!r}",
        )
    return (rec_tid if rec_tid is not None else bp_tid, None)


def extract_strict_event_tenant_id(payload: Mapping[str, Any]) -> tuple[Optional[str], Optional[str]]:
    """Extract and validate one unambiguous tenant_id from a telemetry event payload."""
    if not isinstance(payload, Mapping):
        return (None, "event payload must be a JSON object")
    env = payload.get("correlation_envelope")
    if not isinstance(env, Mapping) or "tenant_id" not in env:
        return (None, "event payload missing correlation_envelope.tenant_id")
    env_tid, env_err = _validate_strict_tenant_id_value(
        env.get("tenant_id"),
        label="event.correlation_envelope.tenant_id",
    )
    if env_err is not None or env_tid is None:
        return (None, env_err or "invalid event.correlation_envelope.tenant_id")
    merged_tid, merged_err = _extract_optional_tenant_ids(
        payload,
        label="event",
        include_lookup=True,
    )
    if merged_err is not None or merged_tid is None:
        return (None, merged_err or "event tenant_id mismatch")
    if merged_tid != env_tid:
        return (None, f"event tenant_id {merged_tid!r} conflicts with correlation_envelope.tenant_id {env_tid!r}")
    return (merged_tid, None)


def _validate_outbox_payload_tenants(
    outbox_payload: Mapping[str, Any],
    *,
    source_label: str,
    expected_tenant_id: Optional[str] = None,
) -> tuple[Set[str], List[str]]:
    distinct_tenants: Set[str] = set()
    mismatches: List[str] = []
    top_tid, top_err = _extract_optional_tenant_ids(
        outbox_payload,
        label=source_label,
        include_lookup=True,
    )
    if top_err is not None:
        mismatches.append(top_err)
    elif top_tid is not None:
        distinct_tenants.add(top_tid)
        if expected_tenant_id is not None and top_tid != expected_tenant_id:
            mismatches.append(
                f"{source_label} tenant_id {top_tid!r} != expected {expected_tenant_id!r}"
            )
    chains = outbox_payload.get("chains")
    if isinstance(chains, Mapping):
        for jid, cp in chains.items():
            if not isinstance(cp, Mapping):
                continue
            env = cp.get("correlation_envelope")
            if not isinstance(env, Mapping) or "tenant_id" not in env:
                mismatches.append(f"{source_label}.chains[{jid!r}] missing correlation_envelope.tenant_id")
                continue
            cp_tid, cp_err = _validate_strict_tenant_id_value(
                env.get("tenant_id"),
                label=f"{source_label}.chains[{jid!r}].correlation_envelope.tenant_id",
            )
            if cp_err is not None or cp_tid is None:
                mismatches.append(cp_err or f"{source_label}.chains[{jid!r}] invalid tenant_id")
                continue
            cp_opt_tid, cp_opt_err = _extract_optional_tenant_ids(
                cp,
                label=f"{source_label}.chains[{jid!r}]",
                include_lookup=True,
            )
            if cp_opt_err is not None:
                mismatches.append(cp_opt_err)
                continue
            if cp_opt_tid is not None and cp_opt_tid != cp_tid:
                mismatches.append(
                    f"{source_label}.chains[{jid!r}] tenant_id {cp_opt_tid!r} conflicts with correlation_envelope.tenant_id {cp_tid!r}"
                )
                continue
            distinct_tenants.add(cp_tid)
            if expected_tenant_id is not None and cp_tid != expected_tenant_id:
                mismatches.append(
                    f"{source_label}.chains[{jid!r}] tenant_id {cp_tid!r} != expected {expected_tenant_id!r}"
                )
    pending = outbox_payload.get("pending")
    if isinstance(pending, list):
        for idx, rec in enumerate(pending):
            if not isinstance(rec, Mapping):
                continue
            wrap_tid, wrap_err = _extract_optional_tenant_ids(
                rec,
                label=f"{source_label}.pending[{idx}]",
                include_lookup=True,
            )
            if wrap_err is not None:
                mismatches.append(wrap_err)
                continue
            payload = rec.get("payload")
            if not isinstance(payload, Mapping):
                continue
            rec_tid, rec_err = extract_strict_event_tenant_id(payload)
            if rec_err is not None or rec_tid is None:
                mismatches.append(f"{source_label}.pending[{idx}]: {rec_err or 'invalid tenant_id'}")
                continue
            if wrap_tid is not None and wrap_tid != rec_tid:
                mismatches.append(
                    f"{source_label}.pending[{idx}] wrapper tenant_id {wrap_tid!r} conflicts with payload tenant_id {rec_tid!r}"
                )
                continue
            distinct_tenants.add(rec_tid)
            if expected_tenant_id is not None and rec_tid != expected_tenant_id:
                mismatches.append(
                    f"{source_label}.pending[{idx}] tenant_id {rec_tid!r} != expected {expected_tenant_id!r}"
                )
    return (distinct_tenants, mismatches)


_PROTECTION_POSITIVE_STATUSES = frozenset(
    {
        "ok",
        "healthy",
        "ready",
        "complete",
        "completed",
        "verified",
        "success",
        "succeeded",
        "active",
        "live",
        "running",
    }
)
_ACTIVE_MONITORING_SESSION_STATUSES = frozenset(
    {
        "running",
        "active",
        "open",
        "live",
        "starting",
        "paused",
        "pending_pause",
        "draining",
        "stopping",
    }
)
_ENDED_MONITORING_SESSION_STATUSES = frozenset({"ended", "stale", "failed"})
_BINDING_STATUS_KEYS = (
    "binding_status",
    "binding_state",
    "runtime_binding_status",
    "runtime_binding_state",
    "lifecycle_status",
    "lifecycle_state",
)
_CONTRADICTORY_BINDING_STATUSES = frozenset(
    {
        "active",
        "live",
        "running",
        "open",
        "starting",
        "paused",
        "pending_pause",
        "pausing",
        "draining",
        "stopping",
    }
)
_ALLOWED_STOPPED_WORKER_BINDING_STATUSES = frozenset({"retired", "stopped"})
_ALLOWED_ENDED_SESSION_BINDING_STATUSES = frozenset({"retired", "stopped", "ended"})
_ENDED_SESSION_CONTRADICTORY_BOOL_KEYS = (
    "active",
    "is_active",
    "running",
    "is_running",
    "alive",
    "is_alive",
    "live",
    "is_live",
    "paused",
    "is_paused",
    "draining",
    "is_draining",
    "pending_pause",
    "starting",
    "stopping",
)
_ENDED_SESSION_ROOT_STATUS_KEYS = (
    "state",
    "session_status",
    "session_state",
)
_ENDED_SESSION_NESTED_STATUS_KEYS = ("status",) + _ENDED_SESSION_ROOT_STATUS_KEYS
_PROTECTION_NEGATIVE_BOOL_KEYS = (
    "failed",
    "partial",
    "truncated",
    "degraded",
    "incomplete",
    "stale",
    "unverified",
    "missing",
    "unavailable",
    "offline",
    "errored",
    "has_more",
    "more_available",
    "paused",
    "is_paused",
    "draining",
    "is_draining",
    "pending_pause",
)
_PROTECTION_POSITIVE_BOOL_KEYS = (
    "verified",
    "ok",
    "valid",
    "success",
    "succeeded",
    "complete",
    "completed",
    "ready",
    "healthy",
    "authoritative",
)


def _validate_binding_status_fields(
    container: Mapping[str, Any],
    *,
    label: str,
    require_retired: bool = False,
    allow_none: bool = False,
    allowed_non_retired: frozenset[str] = frozenset(),
    context_label: str = "binding",
) -> Optional[str]:
    """Shared fail-closed binding/lifecycle status validator across retirement,
    stopped workers, and ended monitoring sessions (root and nested scope containers)."""
    for key in _BINDING_STATUS_KEYS:
        if key not in container:
            continue
        raw_val = container[key]
        if raw_val is None:
            if allow_none and not require_retired:
                continue
            return f"{label} has contradictory {key!r} for {context_label}: {raw_val!r}"
        if not isinstance(raw_val, str):
            return f"{label} has contradictory {key!r} for {context_label}: {raw_val!r}"
        if require_retired:
            if raw_val != "retired":
                return f"{label} has contradictory {key!r} for retired binding: {raw_val!r}"
        else:
            stripped = raw_val.strip()
            norm = stripped.lower()
            if (
                not stripped
                or raw_val != stripped
                or norm in _CONTRADICTORY_BINDING_STATUSES
                or norm not in allowed_non_retired
            ):
                return f"{label} has contradictory {key!r} for {context_label}: {raw_val!r}"
    if "exclusion_reason" in container:
        raw_excl = container["exclusion_reason"]
        if require_retired:
            if raw_excl != "terminal_status":
                return (
                    f"{label} has contradictory exclusion_reason for retired binding: "
                    f"{raw_excl!r}"
                )
        elif raw_excl not in (None, "terminal_status"):
            return (
                f"{label} has contradictory exclusion_reason for {context_label}: "
                f"{raw_excl!r}"
            )
    return None


def _validate_protection_evidence_health(
    obj: Mapping[str, Any],
    *,
    label: str,
    check_root_status: bool = False,
    require_retired_flags: bool = False,
    allow_null_last_error: bool = False,
    allowed_root_retired_statuses: Optional[frozenset[str]] = None,
) -> Optional[str]:
    """Reject explicit failure, incomplete, truncated, or contradictory protection evidence."""
    containers, container_err = _iter_scope_containers(
        obj,
        label=label,
        include_correlation=True,
    )
    if container_err is not None:
        return container_err
    for idx, (cur, cur_label, _is_corr) in enumerate(containers):
        is_root = idx == 0
        for bad_key in ("error", "errors", "failure", "failures", "not_found"):
            if bad_key in cur:
                return f"{cur_label} contains {bad_key!r} field: {cur[bad_key]!r}"
        if "last_error" in cur and not (allow_null_last_error and cur["last_error"] is None):
            return f"{cur_label} contains non-null last_error: {cur['last_error']!r}"
        for neg_key in _PROTECTION_NEGATIVE_BOOL_KEYS:
            if neg_key in cur and cur[neg_key] is not False:
                return f"{cur_label} has non-false {neg_key!r}: {cur[neg_key]!r}"
        for pos_key in _PROTECTION_POSITIVE_BOOL_KEYS:
            if pos_key in cur and cur[pos_key] is not True:
                return f"{cur_label} has non-true {pos_key!r}: {cur[pos_key]!r}"
        for cursor_key in ("next_cursor", "next_page_token"):
            if cursor_key in cur and cur[cursor_key] not in (None, ""):
                return f"{cur_label} is incomplete (non-empty {cursor_key!r}: {cur[cursor_key]!r})"
        for trunc_key in ("truncated_count", "omitted_count", "dropped_count"):
            if trunc_key in cur:
                val = cur[trunc_key]
                if type(val) is not int or val != 0:
                    return f"{cur_label} has non-zero or invalid {trunc_key!r}: {val!r}"
        if check_root_status and not require_retired_flags:
            for status_key in ("status", "health", "state"):
                if status_key in cur:
                    raw_status = cur[status_key]
                    if not isinstance(raw_status, str) or raw_status not in _PROTECTION_POSITIVE_STATUSES:
                        return f"{cur_label} has non-positive {status_key!r}: {raw_status!r}"
        if require_retired_flags:
            for retired_key in ("retired", "is_retired"):
                if retired_key in cur and cur[retired_key] is not True:
                    return f"{cur_label} has non-true {retired_key!r}: {cur[retired_key]!r}"
            for active_key in (
                "active",
                "is_active",
                "paused",
                "is_paused",
                "running",
                "is_running",
                "live",
                "is_live",
                "draining",
                "is_draining",
                "pending_pause",
                "fleet_eligible",
            ):
                if active_key in cur and cur[active_key] is not False:
                    return f"{cur_label} has contradictory {active_key!r}: {cur[active_key]!r}"
            for state_key in ("status", "state"):
                if state_key in cur:
                    if is_root and state_key == "status" and allowed_root_retired_statuses is not None:
                        if (
                            not isinstance(cur[state_key], str)
                            or cur[state_key] not in allowed_root_retired_statuses
                        ):
                            return (
                                f"{cur_label} has contradictory {state_key!r} for retired binding: "
                                f"{cur[state_key]!r}"
                            )
                    elif cur[state_key] != "retired":
                        return (
                            f"{cur_label} has contradictory {state_key!r} for retired binding: "
                            f"{cur[state_key]!r}"
                        )
            bs_err = _validate_binding_status_fields(
                cur,
                label=cur_label,
                require_retired=True,
                allow_none=False,
                context_label="retired binding",
            )
            if bs_err is not None:
                return bs_err
            if "health" in cur:
                raw_health = cur["health"]
                if not isinstance(raw_health, str) or raw_health not in _PROTECTION_POSITIVE_STATUSES:
                    return f"{cur_label} has non-positive 'health': {raw_health!r}"
    return None


def _validate_stopped_worker_evidence(
    worker: Mapping[str, Any],
    *,
    label: str,
) -> Optional[str]:
    """Reject contradictory health, running, or state claims on a stopped worker entry."""
    health_err = _validate_protection_evidence_health(
        worker,
        label=label,
        check_root_status=False,
        require_retired_flags=False,
        allow_null_last_error=True,
    )
    if health_err is not None:
        return health_err
    containers, container_err = _iter_scope_containers(
        worker,
        label=label,
        include_correlation=True,
    )
    if container_err is not None:
        return container_err
    for idx, (src_obj, src_label, _is_corr) in enumerate(containers):
        is_meta = idx > 0
        for stopped_key in ("stopped", "is_stopped"):
            if stopped_key in src_obj and src_obj[stopped_key] is not True:
                return f"{src_label} has non-true {stopped_key!r}: {src_obj[stopped_key]!r}"
        for active_key in (
            "running",
            "is_running",
            "active",
            "is_active",
            "alive",
            "is_alive",
            "live",
            "is_live",
            "draining",
            "is_draining",
            "pending_pause",
            "paused",
            "is_paused",
            "starting",
            "stopping",
        ):
            if active_key in src_obj and src_obj[active_key] is not False:
                return f"{src_label} has contradictory {active_key!r}: {src_obj[active_key]!r}"
        state_keys = (
            ("status", "state", "worker_state", "worker_status", "process_state", "process_status")
            if is_meta
            else ("state", "worker_state", "worker_status", "process_state", "process_status")
        )
        for state_key in state_keys:
            if state_key in src_obj and src_obj[state_key] != "stopped":
                return f"{src_label} has contradictory {state_key!r} for stopped worker: {src_obj[state_key]!r}"
        bs_err = _validate_binding_status_fields(
            src_obj,
            label=src_label,
            require_retired=False,
            allow_none=True,
            allowed_non_retired=_ALLOWED_STOPPED_WORKER_BINDING_STATUSES,
            context_label="stopped worker",
        )
        if bs_err is not None:
            return bs_err
        if "health" in src_obj:
            raw_health = src_obj["health"]
            if not isinstance(raw_health, str) or raw_health not in (_PROTECTION_POSITIVE_STATUSES | {"stopped"}):
                return f"{src_label} has non-positive 'health': {raw_health!r}"
    return None


def _validate_refreshed_protection_binding(
    fresh_prot: Optional[Mapping[str, Any]],
    *,
    expected_binding_id: Optional[str],
    bound_tenant_id: Optional[str],
    initial_protection_tenant_id: Optional[str],
) -> tuple[bool, Optional[str], Optional[str]]:
    """Reject binding_id or tenant_id drift across protection refreshes."""
    if fresh_prot is None or fresh_prot.get("binding_id") != expected_binding_id:
        return (False, "ambiguous_binding_identity", "binding_id changed during protection refresh")
    fresh_tenant = fresh_prot.get("tenant_id")
    if bound_tenant_id is not None and fresh_tenant is not None and fresh_tenant != bound_tenant_id:
        return (
            False,
            "event_tenant_mismatch",
            f"refreshed binding protection tenant_id {fresh_tenant!r} drifted from bound tenant_id {bound_tenant_id!r}",
        )
    if initial_protection_tenant_id is not None and fresh_tenant != initial_protection_tenant_id:
        return (
            False,
            "event_tenant_mismatch",
            f"refreshed binding protection tenant_id {fresh_tenant!r} drifted from initial protection tenant_id {initial_protection_tenant_id!r}",
        )
    return (True, None, None)


def _validate_retirement_proof(
    retirement_proof: Any,
    state_filename: str,
) -> tuple[bool, Optional[str], Optional[str]]:
    if not isinstance(retirement_proof, Mapping):
        return (False, None, "retirement_proof must be a JSON object")
    raw_bid = retirement_proof.get("binding_id")
    if not isinstance(raw_bid, str) or not raw_bid.strip():
        return (False, None, "retirement_proof missing binding_id")
    if raw_bid != raw_bid.strip():
        return (False, None, "retirement_proof binding_id must not contain surrounding whitespace")
    binding_id = raw_bid
    if "runtime_binding_id" in retirement_proof and retirement_proof["runtime_binding_id"] is not None:
        raw_rbid = retirement_proof["runtime_binding_id"]
        if (
            not isinstance(raw_rbid, str)
            or not raw_rbid.strip()
            or raw_rbid != raw_rbid.strip()
            or raw_rbid != binding_id
        ):
            return (False, None, "retirement_proof has invalid or conflicting runtime_binding_id")
    alias_err = _validate_optional_binding_aliases(
        retirement_proof,
        expected_binding_id=binding_id,
        field_label="retirement_proof",
    )
    if alias_err is not None:
        return (False, None, alias_err)
    health_err = _validate_protection_evidence_health(
        retirement_proof,
        label="retirement_proof",
        check_root_status=False,
        require_retired_flags=True,
        allow_null_last_error=False,
    )
    if health_err is not None:
        return (False, binding_id, health_err)
    scope_err = _validate_paper_scope_fields(retirement_proof, label="retirement_proof")
    if scope_err is not None:
        return (False, binding_id, scope_err)
    if _binding_state_filename(binding_id) != state_filename:
        return (False, binding_id, "retirement_proof binding_id does not match target filename")
    if retirement_proof.get("status") != "retired":
        return (False, binding_id, "retirement_proof status must be 'retired'")
    source = retirement_proof.get("source")
    verified_at = retirement_proof.get("verified_at")
    if not isinstance(source, str) or not source.strip() or source != source.strip():
        return (False, binding_id, "retirement_proof missing valid stripped source")
    if not isinstance(verified_at, str) or not verified_at.strip() or verified_at != verified_at.strip():
        return (False, binding_id, "retirement_proof missing valid stripped verified_at")
    _rp_tid, rp_tid_err = _extract_optional_tenant_ids(
        retirement_proof,
        label="retirement_proof",
        include_lookup=True,
    )
    if rp_tid_err is not None:
        return (False, binding_id, rp_tid_err)
    return (True, binding_id, None)


def classify_outbox_binding_protection(
    target_name: str,
    *,
    desired_state: Optional[Mapping[str, Any]],
    fleet_state: Optional[Mapping[str, Any]],
    retirement_proof: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Fail-closed binding protection check for an outbox target filename."""
    base_result: Dict[str, Any] = {
        "eligible": False,
        "status": "invalid_target_name",
        "binding_id": None,
        "state_filename": None,
        "reason": None,
    }
    if (
        not target_name
        or target_name.startswith(".")
        or target_name.startswith("paper-account-")
        or not target_name.endswith(".lifecycle-outbox.json")
        or _RETIRED_BINDING_STORE_RE.fullmatch(target_name) is None
    ):
        base_result["reason"] = f"target is not a recognized per-binding lifecycle outbox: {target_name!r}"
        return base_result

    state_filename = target_name[: -len(".lifecycle-outbox.json")]
    base_result["state_filename"] = state_filename

    if not isinstance(desired_state, Mapping):
        base_result["status"] = "missing_desired_state"
        base_result["reason"] = "desired_state snapshot is required to verify binding status"
        return base_result
    desired_bindings = desired_state.get("bindings")
    excluded_bindings = desired_state.get("excluded")
    if not isinstance(desired_bindings, list) or not isinstance(excluded_bindings, list):
        base_result["status"] = "missing_desired_state"
        base_result["reason"] = "desired_state must contain list 'bindings' and list 'excluded'"
        return base_result
    desired_health_err = _validate_protection_evidence_health(
        desired_state,
        label="desired_state",
        check_root_status=True,
        allow_null_last_error=False,
    )
    if desired_health_err is not None:
        base_result["status"] = "malformed_desired_state"
        base_result["reason"] = desired_health_err
        return base_result
    desired_containers, desired_container_err = _iter_scope_containers(
        desired_state,
        label="desired_state",
        include_correlation=True,
    )
    if desired_container_err is not None:
        base_result["status"] = "malformed_desired_state"
        base_result["reason"] = desired_container_err
        return base_result
    desired_sources: List[tuple[Mapping[str, Any], str]] = [
        (c, lbl) for c, lbl, _is_corr in desired_containers
    ]
    for d_obj, d_label in desired_sources:
        for count_key in ("active_count", "binding_count", "bindings_count"):
            if count_key in d_obj:
                count_val = d_obj[count_key]
                if type(count_val) is not int or count_val != len(desired_bindings):
                    base_result["status"] = "malformed_desired_state"
                    base_result["reason"] = (
                        f"{d_label}.{count_key}={count_val!r} does not match "
                        f"len(bindings)={len(desired_bindings)}"
                    )
                    return base_result
        for excluded_count_key in ("excluded_count", "excluded_binding_count", "excluded_bindings_count"):
            if excluded_count_key in d_obj:
                excluded_count_val = d_obj[excluded_count_key]
                if type(excluded_count_val) is not int or excluded_count_val != len(excluded_bindings):
                    base_result["status"] = "malformed_desired_state"
                    base_result["reason"] = (
                        f"{d_label}.{excluded_count_key}={excluded_count_val!r} does not match "
                        f"len(excluded)={len(excluded_bindings)}"
                    )
                    return base_result
        for total_count_key in ("total_count", "total_bindings", "total_binding_count"):
            if total_count_key in d_obj:
                total_count_val = d_obj[total_count_key]
                expected_total = len(desired_bindings) + len(excluded_bindings)
                if type(total_count_val) is not int or total_count_val != expected_total:
                    base_result["status"] = "malformed_desired_state"
                    base_result["reason"] = (
                        f"{d_label}.{total_count_key}={total_count_val!r} does not match "
                        f"len(bindings)+len(excluded)={expected_total}"
                    )
                    return base_result
        if "include_excluded" in d_obj and d_obj["include_excluded"] is not True:
            base_result["status"] = "malformed_desired_state"
            base_result["reason"] = (
                f"{d_label}.include_excluded must be true, got {d_obj['include_excluded']!r}"
            )
            return base_result
    desired_tid, desired_tid_err = _extract_optional_tenant_ids(
        desired_state,
        label="desired_state",
        include_lookup=True,
    )
    if desired_tid_err is not None:
        base_result["status"] = "malformed_desired_state"
        base_result["reason"] = desired_tid_err
        return base_result
    desired_scope_err = _validate_paper_scope_fields(desired_state, label="desired_state")
    if desired_scope_err is not None:
        base_result["status"] = "non_paper_scope"
        base_result["reason"] = desired_scope_err
        return base_result

    if not isinstance(fleet_state, Mapping):
        base_result["status"] = "missing_fleet_state"
        base_result["reason"] = "fleet_state snapshot is required to verify active workers"
        return base_result
    workers = fleet_state.get("workers")
    if not isinstance(workers, list):
        base_result["status"] = "missing_fleet_state"
        base_result["reason"] = "fleet_state must contain list 'workers'"
        return base_result
    fleet_health_err = _validate_protection_evidence_health(
        fleet_state,
        label="fleet_state",
        check_root_status=True,
        allow_null_last_error=True,
    )
    if fleet_health_err is not None:
        base_result["status"] = "malformed_fleet_state"
        base_result["reason"] = fleet_health_err
        return base_result
    fleet_containers, fleet_container_err = _iter_scope_containers(
        fleet_state,
        label="fleet_state",
        include_correlation=True,
    )
    if fleet_container_err is not None:
        base_result["status"] = "malformed_fleet_state"
        base_result["reason"] = fleet_container_err
        return base_result
    fleet_sources: List[tuple[Mapping[str, Any], str]] = [
        (c, lbl) for c, lbl, _is_corr in fleet_containers
    ]
    for f_obj, f_label in fleet_sources:
        if "cycle_count" in f_obj:
            cycle_val = f_obj["cycle_count"]
            if type(cycle_val) is not int or cycle_val < 1:
                base_result["status"] = "malformed_fleet_state"
                base_result["reason"] = f"{f_label}.cycle_count must be >= 1, got {cycle_val!r}"
                return base_result
        if "is_leader" in f_obj and f_obj["is_leader"] is not True:
            base_result["status"] = "malformed_fleet_state"
            base_result["reason"] = f"{f_label}.is_leader must be true, got {f_obj['is_leader']!r}"
            return base_result
        if "monitoring_last_error" in f_obj and f_obj["monitoring_last_error"] is not None:
            base_result["status"] = "malformed_fleet_state"
            base_result["reason"] = (
                f"{f_label}.monitoring_last_error must be null, got {f_obj['monitoring_last_error']!r}"
            )
            return base_result
        for worker_count_key in ("worker_count", "workers_count", "total_workers", "total_worker_count"):
            if worker_count_key in f_obj:
                worker_count_val = f_obj[worker_count_key]
                if type(worker_count_val) is not int or worker_count_val != len(workers):
                    base_result["status"] = "malformed_fleet_state"
                    base_result["reason"] = (
                        f"{f_label}.{worker_count_key}={worker_count_val!r} does not match "
                        f"len(workers)={len(workers)}"
                    )
                    return base_result
    fleet_tid, fleet_tid_err = _extract_optional_tenant_ids(
        fleet_state,
        label="fleet_state",
        include_lookup=True,
    )
    if fleet_tid_err is not None:
        base_result["status"] = "malformed_fleet_state"
        base_result["reason"] = fleet_tid_err
        return base_result
    fleet_scope_err = _validate_paper_scope_fields(
        fleet_state,
        label="fleet_state",
        check_reconciler=True,
    )
    if fleet_scope_err is not None:
        base_result["status"] = "non_paper_scope"
        base_result["reason"] = fleet_scope_err
        return base_result

    matched_live: List[str] = []
    for item in desired_bindings:
        if not isinstance(item, Mapping):
            base_result["status"] = "malformed_desired_state"
            base_result["reason"] = "desired_state.bindings contains a non-object entry"
            return base_result
        bid, bid_err = _extract_snapshot_binding_id(item, field_label="desired_state.bindings")
        if bid_err is not None or bid is None:
            base_result["status"] = "malformed_desired_state"
            base_result["reason"] = bid_err or "desired_state.bindings entry has invalid binding_id"
            return base_result
        if _binding_state_filename(bid) == state_filename:
            matched_live.append(bid)

    matched_active_workers: List[str] = []
    matched_worker_contra_err: Optional[tuple[str, str]] = None
    matched_worker_scope_err: Optional[tuple[str, str]] = None
    matched_worker_tenants: Set[str] = set()
    matched_worker_tenant_err: Optional[tuple[str, str]] = None
    running_workers = 0
    stopped_workers = 0
    for worker in workers:
        if not isinstance(worker, Mapping):
            base_result["status"] = "malformed_fleet_state"
            base_result["reason"] = "fleet_state.workers contains a non-object entry"
            return base_result
        bid, bid_err = _extract_snapshot_binding_id(worker, field_label="fleet_state.workers")
        if bid_err is not None or bid is None:
            base_result["status"] = "malformed_fleet_state"
            base_result["reason"] = bid_err or "fleet_state.workers entry has invalid binding_id"
            return base_result
        if worker.get("status") == "running":
            running_workers += 1
        elif worker.get("status") == "stopped":
            stopped_workers += 1
        if _binding_state_filename(bid) == state_filename:
            if worker.get("status") != "stopped":
                matched_active_workers.append(bid)
            else:
                if matched_worker_contra_err is None:
                    w_contra_err = _validate_stopped_worker_evidence(
                        worker,
                        label=f"fleet_state.workers[{bid}]",
                    )
                    if w_contra_err is not None:
                        matched_worker_contra_err = (bid, w_contra_err)
                if matched_worker_scope_err is None:
                    w_scope_err = _validate_paper_scope_fields(
                        worker,
                        label=f"fleet_state.workers[{bid}]",
                    )
                    if w_scope_err is not None:
                        matched_worker_scope_err = (bid, w_scope_err)
                w_tid, w_tid_err = _extract_optional_tenant_ids(
                    worker,
                    label=f"fleet_state.workers[{bid}]",
                    include_lookup=True,
                )
                if w_tid_err is not None and matched_worker_tenant_err is None:
                    matched_worker_tenant_err = (bid, w_tid_err)
                elif w_tid is not None:
                    matched_worker_tenants.add(w_tid)
    for f_obj, f_label in fleet_sources:
        for running_count_key in (
            "running_count",
            "running_worker_count",
            "running_workers_count",
            "active_worker_count",
            "active_workers_count",
        ):
            if running_count_key in f_obj:
                running_count_val = f_obj[running_count_key]
                if type(running_count_val) is not int or running_count_val != running_workers:
                    base_result["status"] = "malformed_fleet_state"
                    base_result["reason"] = (
                        f"{f_label}.{running_count_key}={running_count_val!r} does not match "
                        f"running workers count={running_workers}"
                    )
                    return base_result
        for stopped_count_key in ("stopped_count", "stopped_worker_count", "stopped_workers_count"):
            if stopped_count_key in f_obj:
                stopped_count_val = f_obj[stopped_count_key]
                if type(stopped_count_val) is not int or stopped_count_val != stopped_workers:
                    base_result["status"] = "malformed_fleet_state"
                    base_result["reason"] = (
                        f"{f_label}.{stopped_count_key}={stopped_count_val!r} does not match "
                        f"stopped workers count={stopped_workers}"
                    )
                    return base_result

    has_monitoring_sessions = "monitoring_sessions" in fleet_state
    matched_active_monitoring_sessions: List[str] = []
    matched_session_contra_err: Optional[tuple[str, str]] = None
    matched_session_scope_err: Optional[tuple[str, str]] = None
    matched_session_tenants: Set[str] = set()
    matched_session_tenant_err: Optional[tuple[str, str]] = None
    active_monitoring_sessions = 0
    ended_monitoring_sessions = 0
    monitoring_sessions: List[Any] = []
    if has_monitoring_sessions:
        raw_monitoring_sessions = fleet_state.get("monitoring_sessions")
        if not isinstance(raw_monitoring_sessions, list):
            base_result["status"] = "malformed_fleet_state"
            base_result["reason"] = "fleet_state.monitoring_sessions must be a list"
            return base_result
        monitoring_sessions = raw_monitoring_sessions
        for session in monitoring_sessions:
            if not isinstance(session, Mapping):
                base_result["status"] = "malformed_fleet_state"
                base_result["reason"] = "fleet_state.monitoring_sessions contains a non-object entry"
                return base_result
            s_bid, s_bid_err = _extract_monitoring_session_binding_id(
                session,
                field_label="fleet_state.monitoring_sessions",
            )
            if s_bid_err is not None or s_bid is None:
                base_result["status"] = "malformed_fleet_state"
                base_result["reason"] = (
                    s_bid_err or "fleet_state.monitoring_sessions entry has invalid binding_id"
                )
                return base_result
            if "active" in session and session["active"] is not None and not isinstance(session["active"], bool):
                base_result["status"] = "malformed_fleet_state"
                base_result["reason"] = (
                    f"fleet_state.monitoring_sessions[{s_bid}].active must be boolean or null"
                )
                return base_result
            if "status" in session and session["status"] is not None and not isinstance(session["status"], str):
                base_result["status"] = "malformed_fleet_state"
                base_result["reason"] = (
                    f"fleet_state.monitoring_sessions[{s_bid}].status must be string or null"
                )
                return base_result
            if "ended_at" in session and session["ended_at"] is not None and not isinstance(session["ended_at"], str):
                base_result["status"] = "malformed_fleet_state"
                base_result["reason"] = (
                    f"fleet_state.monitoring_sessions[{s_bid}].ended_at must be string or null"
                )
                return base_result
            if "staleness" in session and session["staleness"] is not None and not isinstance(session["staleness"], Mapping):
                base_result["status"] = "malformed_fleet_state"
                base_result["reason"] = (
                    f"fleet_state.monitoring_sessions[{s_bid}].staleness must be object or null"
                )
                return base_result
            session_dict = dict(session)
            explicit_active = session.get("active")
            norm_status = session["status"].strip().lower() if isinstance(session.get("status"), str) else ""
            has_ended_at = isinstance(session.get("ended_at"), str) and bool(session["ended_at"].strip())
            has_staleness = PaperFleetReconciler._monitoring_session_staleness_marker(session_dict) is not None
            reconciler_open = PaperFleetReconciler._monitoring_session_open(session_dict)
            is_session_open = (explicit_active is True) or reconciler_open
            if is_session_open:
                active_monitoring_sessions += 1
            else:
                ended_monitoring_sessions += 1
            if _binding_state_filename(s_bid) == state_filename:
                if is_session_open:
                    matched_active_monitoring_sessions.append(s_bid)
                else:
                    if matched_session_contra_err is None:
                        if explicit_active is False and not (
                            has_ended_at
                            or norm_status in _ENDED_MONITORING_SESSION_STATUSES
                            or has_staleness
                        ):
                            matched_session_contra_err = (
                                s_bid,
                                f"fleet_state.monitoring_sessions[{s_bid}] has active=false without ended_at, ended status, or staleness",
                            )
                        elif norm_status in _ACTIVE_MONITORING_SESSION_STATUSES:
                            matched_session_contra_err = (
                                s_bid,
                                f"fleet_state.monitoring_sessions[{s_bid}] has contradictory active status {norm_status!r}",
                            )
                        else:
                            s_containers, s_container_err = _iter_scope_containers(
                                session,
                                label=f"fleet_state.monitoring_sessions[{s_bid}]",
                                include_correlation=True,
                            )
                            if s_container_err is not None:
                                matched_session_contra_err = (s_bid, s_container_err)
                            else:
                                for s_idx, (s_obj, s_obj_label, _is_corr) in enumerate(s_containers):
                                    for flag_key in _ENDED_SESSION_CONTRADICTORY_BOOL_KEYS:
                                        if s_idx == 0 and flag_key == "active" and s_obj.get(flag_key) is None:
                                            continue
                                        if flag_key in s_obj and s_obj[flag_key] is not False:
                                            matched_session_contra_err = (
                                                s_bid,
                                                f"{s_obj_label} has contradictory {flag_key!r}: {s_obj[flag_key]!r}",
                                            )
                                            break
                                    if matched_session_contra_err is not None:
                                        break
                                    status_keys = (
                                        _ENDED_SESSION_ROOT_STATUS_KEYS
                                        if s_idx == 0
                                        else _ENDED_SESSION_NESTED_STATUS_KEYS
                                    )
                                    for sk in status_keys:
                                        if sk in s_obj and s_obj[sk] is not None:
                                            raw_sk = s_obj[sk]
                                            if (
                                                not isinstance(raw_sk, str)
                                                or raw_sk.strip().lower() in _ACTIVE_MONITORING_SESSION_STATUSES
                                            ):
                                                matched_session_contra_err = (
                                                    s_bid,
                                                    f"{s_obj_label} has contradictory {sk!r}: {raw_sk!r}",
                                                )
                                                break
                                    if matched_session_contra_err is not None:
                                        break
                                    bs_err = _validate_binding_status_fields(
                                        s_obj,
                                        label=s_obj_label,
                                        require_retired=False,
                                        allow_none=True,
                                        allowed_non_retired=_ALLOWED_ENDED_SESSION_BINDING_STATUSES,
                                        context_label="ended monitoring session",
                                    )
                                    if bs_err is not None:
                                        matched_session_contra_err = (s_bid, bs_err)
                                        break
                    if matched_session_scope_err is None:
                        s_scope_err = _validate_paper_scope_fields(
                            session,
                            label=f"fleet_state.monitoring_sessions[{s_bid}]",
                        )
                        if s_scope_err is not None:
                            matched_session_scope_err = (s_bid, s_scope_err)
                    s_tid, s_tid_err = _extract_optional_tenant_ids(
                        session,
                        label=f"fleet_state.monitoring_sessions[{s_bid}]",
                        include_lookup=True,
                    )
                    if s_tid_err is not None and matched_session_tenant_err is None:
                        matched_session_tenant_err = (s_bid, s_tid_err)
                    elif s_tid is not None:
                        matched_session_tenants.add(s_tid)

    for f_obj, f_label in fleet_sources:
        for ms_count_key in ("monitoring_session_count", "monitoring_sessions_count"):
            if ms_count_key in f_obj:
                ms_count_val = f_obj[ms_count_key]
                expected_ms_count = len(monitoring_sessions) if has_monitoring_sessions else 0
                if type(ms_count_val) is not int or ms_count_val != expected_ms_count:
                    base_result["status"] = "malformed_fleet_state"
                    base_result["reason"] = (
                        f"{f_label}.{ms_count_key}={ms_count_val!r} does not match "
                        f"monitoring_sessions count={expected_ms_count}"
                    )
                    return base_result
        for active_ms_count_key in (
            "active_monitoring_session_count",
            "active_monitoring_sessions_count",
        ):
            if active_ms_count_key in f_obj:
                active_ms_count_val = f_obj[active_ms_count_key]
                expected_active_ms = active_monitoring_sessions if has_monitoring_sessions else 0
                if type(active_ms_count_val) is not int or active_ms_count_val != expected_active_ms:
                    base_result["status"] = "malformed_fleet_state"
                    base_result["reason"] = (
                        f"{f_label}.{active_ms_count_key}={active_ms_count_val!r} does not match "
                        f"active monitoring_sessions count={expected_active_ms}"
                    )
                    return base_result
        for ended_ms_count_key in (
            "ended_monitoring_session_count",
            "ended_monitoring_sessions_count",
        ):
            if ended_ms_count_key in f_obj:
                ended_ms_count_val = f_obj[ended_ms_count_key]
                if type(ended_ms_count_val) is not int or ended_ms_count_val < 0:
                    base_result["status"] = "malformed_fleet_state"
                    base_result["reason"] = (
                        f"{f_label}.{ended_ms_count_key}={ended_ms_count_val!r} must be a non-negative integer"
                    )
                    return base_result
                if has_monitoring_sessions and (
                    ended_ms_count_val < ended_monitoring_sessions
                    or (
                        ended_monitoring_sessions > 0
                        and ended_ms_count_val != ended_monitoring_sessions
                    )
                ):
                    base_result["status"] = "malformed_fleet_state"
                    base_result["reason"] = (
                        f"{f_label}.{ended_ms_count_key}={ended_ms_count_val!r} does not match "
                        f"ended monitoring_sessions count={ended_monitoring_sessions}"
                    )
                    return base_result

    matched_excluded: List[tuple[str, Mapping[str, Any]]] = []
    for item in excluded_bindings:
        if not isinstance(item, Mapping):
            base_result["status"] = "malformed_desired_state"
            base_result["reason"] = "desired_state.excluded contains a non-object entry"
            return base_result
        bid, bid_err = _extract_snapshot_binding_id(item, field_label="desired_state.excluded")
        if bid_err is not None or bid is None:
            base_result["status"] = "malformed_desired_state"
            base_result["reason"] = bid_err or "desired_state.excluded entry has invalid binding_id"
            return base_result
        if _binding_state_filename(bid) == state_filename:
            matched_excluded.append((bid, item))

    if matched_live:
        base_result["status"] = "protected_live_binding"
        base_result["binding_id"] = matched_live[0]
        base_result["reason"] = f"binding {matched_live[0]} is live/active in desired_state"
        return base_result

    if matched_active_workers:
        base_result["status"] = "protected_active_worker"
        base_result["binding_id"] = matched_active_workers[0]
        base_result["reason"] = f"binding {matched_active_workers[0]} has a non-stopped worker"
        return base_result

    if matched_active_monitoring_sessions:
        base_result["status"] = "protected_active_monitoring_session"
        base_result["binding_id"] = matched_active_monitoring_sessions[0]
        base_result["reason"] = (
            f"binding {matched_active_monitoring_sessions[0]} has an open/active monitoring session"
        )
        return base_result

    if matched_session_contra_err is not None:
        base_result["status"] = "malformed_fleet_state"
        base_result["binding_id"] = matched_session_contra_err[0]
        base_result["reason"] = matched_session_contra_err[1]
        return base_result

    if matched_session_scope_err is not None:
        base_result["status"] = "non_paper_scope"
        base_result["binding_id"] = matched_session_scope_err[0]
        base_result["reason"] = matched_session_scope_err[1]
        return base_result

    if matched_session_tenant_err is not None:
        base_result["status"] = "malformed_fleet_state"
        base_result["binding_id"] = matched_session_tenant_err[0]
        base_result["reason"] = matched_session_tenant_err[1]
        return base_result

    if matched_worker_contra_err is not None:
        base_result["status"] = "malformed_fleet_state"
        base_result["binding_id"] = matched_worker_contra_err[0]
        base_result["reason"] = matched_worker_contra_err[1]
        return base_result

    if matched_worker_scope_err is not None:
        base_result["status"] = "non_paper_scope"
        base_result["binding_id"] = matched_worker_scope_err[0]
        base_result["reason"] = matched_worker_scope_err[1]
        return base_result

    if matched_worker_tenant_err is not None:
        base_result["status"] = "malformed_fleet_state"
        base_result["binding_id"] = matched_worker_tenant_err[0]
        base_result["reason"] = matched_worker_tenant_err[1]
        return base_result

    base_tenants: Set[str] = set(matched_worker_tenants) | matched_session_tenants
    if desired_tid is not None:
        base_tenants.add(desired_tid)
    if fleet_tid is not None:
        base_tenants.add(fleet_tid)
    if len(base_tenants) > 1:
        base_result["status"] = "malformed_desired_state"
        base_result["reason"] = (
            f"conflicting tenant_ids across protection snapshots: {sorted(base_tenants)}"
        )
        return base_result

    if matched_excluded:
        matched_bids = {bid for bid, _item in matched_excluded}
        if len(matched_bids) != 1:
            base_result["status"] = "ambiguous_binding_identity"
            base_result["reason"] = (
                f"desired_state.excluded has conflicting binding_ids for {state_filename}: "
                f"{sorted(matched_bids)}"
            )
            return base_result
        first_bid = next(iter(matched_bids))
        base_result["binding_id"] = first_bid
        statuses: Set[str] = set()
        excluded_tenants: Set[str] = set()
        for _bid, item in matched_excluded:
            raw_status = item.get("status")
            if not isinstance(raw_status, str) or not raw_status.strip():
                base_result["status"] = "malformed_desired_state"
                base_result["reason"] = (
                    f"desired_state.excluded entry for {first_bid} missing valid string status"
                )
                return base_result
            statuses.add(raw_status.strip())
            item_tid, item_tid_err = _extract_optional_tenant_ids(
                item,
                label=f"desired_state.excluded[{first_bid}]",
                include_lookup=True,
            )
            if item_tid_err is not None:
                base_result["status"] = "malformed_desired_state"
                base_result["reason"] = item_tid_err
                return base_result
            if item_tid is not None:
                excluded_tenants.add(item_tid)
        if "paused" in statuses:
            base_result["status"] = "protected_paused_binding"
            base_result["reason"] = f"binding {first_bid} is paused and strictly protected"
            return base_result
        if statuses != {"retired"}:
            base_result["status"] = "protected_non_retired_binding"
            base_result["reason"] = (
                f"binding {first_bid} has non-retired status(es): {sorted(statuses)}"
            )
            return base_result
        all_excluded_tenants = excluded_tenants | base_tenants
        if len(all_excluded_tenants) > 1:
            base_result["status"] = "malformed_desired_state"
            base_result["reason"] = (
                f"desired_state.excluded has conflicting tenant_ids for {first_bid}: "
                f"{sorted(all_excluded_tenants)}"
            )
            return base_result
        excluded_tenant_id = next(iter(all_excluded_tenants)) if all_excluded_tenants else None
        for _bid, item in matched_excluded:
            item_health_err = _validate_protection_evidence_health(
                item,
                label=f"desired_state.excluded[{first_bid}]",
                check_root_status=False,
                require_retired_flags=True,
                allow_null_last_error=False,
            )
            if item_health_err is not None:
                base_result["status"] = "malformed_desired_state"
                base_result["reason"] = item_health_err
                return base_result
            item_scope_err = _validate_paper_scope_fields(
                item,
                label=f"desired_state.excluded[{first_bid}]",
            )
            if item_scope_err is not None:
                base_result["status"] = "non_paper_scope"
                base_result["reason"] = item_scope_err
                return base_result
        if retirement_proof is not None:
            if not isinstance(retirement_proof, Mapping):
                base_result["status"] = "contradictory_retirement_proof"
                base_result["reason"] = "retirement_proof must be a JSON object"
                return base_result
            rp_health_err = _validate_protection_evidence_health(
                retirement_proof,
                label="retirement_proof",
                check_root_status=False,
                require_retired_flags=True,
                allow_null_last_error=False,
            )
            if rp_health_err is not None:
                base_result["status"] = "contradictory_retirement_proof"
                base_result["reason"] = rp_health_err
                return base_result
            rp_scope_err = _validate_paper_scope_fields(retirement_proof, label="retirement_proof")
            if rp_scope_err is not None:
                base_result["status"] = "non_paper_scope"
                base_result["reason"] = rp_scope_err
                return base_result
            ok_rp, proof_bid, rp_err = _validate_retirement_proof(retirement_proof, state_filename)
            if proof_bid is None:
                base_result["status"] = "contradictory_retirement_proof"
                base_result["reason"] = rp_err or "invalid retirement_proof"
                return base_result
            rp_tid, rp_tid_err = _extract_optional_tenant_ids(
                retirement_proof,
                label="retirement_proof",
                include_lookup=True,
            )
            if rp_tid_err is not None:
                base_result["status"] = "contradictory_retirement_proof"
                base_result["reason"] = rp_tid_err
                return base_result
            if _binding_state_filename(proof_bid) == state_filename:
                if not ok_rp:
                    base_result["status"] = "contradictory_retirement_proof"
                    base_result["reason"] = (
                        f"same-binding retirement_proof contradicts desired_state.excluded: {rp_err}"
                    )
                    return base_result
                if proof_bid != first_bid:
                    base_result["status"] = "ambiguous_binding_identity"
                    base_result["reason"] = (
                        f"retirement_proof binding_id {proof_bid!r} conflicts with "
                        f"desired_state.excluded binding_id {first_bid!r}"
                    )
                    return base_result
                if excluded_tenant_id is not None and rp_tid is not None and rp_tid != excluded_tenant_id:
                    base_result["status"] = "contradictory_retirement_proof"
                    base_result["reason"] = (
                        f"retirement_proof tenant_id {rp_tid!r} conflicts with "
                        f"desired_state.excluded tenant_id {excluded_tenant_id!r}"
                    )
                    return base_result
                if excluded_tenant_id is None and rp_tid is not None:
                    excluded_tenant_id = rp_tid
        if excluded_tenant_id is not None:
            base_result["tenant_id"] = excluded_tenant_id
        base_result["eligible"] = True
        base_result["status"] = "verified_retired"
        base_result["reason"] = f"binding {first_bid} verified retired in desired_state.excluded"
        return base_result

    if retirement_proof is not None:
        if isinstance(retirement_proof, Mapping):
            rp_scope_err = _validate_paper_scope_fields(retirement_proof, label="retirement_proof")
            if rp_scope_err is not None:
                base_result["status"] = "non_paper_scope"
                base_result["reason"] = rp_scope_err
                return base_result
        ok, proof_bid, err = _validate_retirement_proof(retirement_proof, state_filename)
        base_result["binding_id"] = proof_bid
        if ok:
            rp_tid, _rp_tid_err = _extract_optional_tenant_ids(
                retirement_proof,
                label="retirement_proof",
                include_lookup=True,
            )
            all_proof_tenants = set(base_tenants)
            if rp_tid is not None:
                all_proof_tenants.add(rp_tid)
            if len(all_proof_tenants) > 1:
                base_result["status"] = "contradictory_retirement_proof"
                base_result["reason"] = (
                    f"retirement_proof tenant_id conflicts with protection snapshots: {sorted(all_proof_tenants)}"
                )
                return base_result
            if all_proof_tenants:
                base_result["tenant_id"] = next(iter(all_proof_tenants))
            base_result["eligible"] = True
            base_result["status"] = "verified_retired_by_proof"
            base_result["reason"] = f"binding {proof_bid} verified retired by explicit retirement_proof"
            return base_result
        base_result["status"] = "unverified_binding_status"
        base_result["reason"] = err or "invalid retirement_proof"
        return base_result

    base_result["status"] = "unverified_binding_status"
    base_result["reason"] = (
        "binding absent from desired_state and no valid retirement_proof supplied; "
        "absence alone never proves retirement"
    )
    return base_result


_POSITIVE_APPLIED_PROOF_STATUSES = frozenset({"applied", "accepted"})
_POSITIVE_APPLIED_BOOL_KEYS = (
    "applied",
    "found",
    "exists",
    "persisted",
    "committed",
    "verified",
)


def _has_explicit_positive_applied_assertion(
    entry: Mapping[str, Any],
    payload_keys: frozenset[str] = frozenset(),
) -> bool:
    return (
        ("applied" not in payload_keys and entry.get("applied") is True)
        or (
            "status" not in payload_keys
            and isinstance(entry.get("status"), str)
            and entry["status"] in _POSITIVE_APPLIED_PROOF_STATUSES
        )
    )


def validate_positive_applied_event_proof(
    entry: Any,
    *,
    payload_keys: Optional[Set[str] | frozenset[str]] = None,
) -> tuple[bool, Optional[str]]:
    """Strictly validate that an applied-event proof entry asserts positive persistence.

    When ``payload_keys`` is supplied (for an inner event payload object), keys that
    belong to the event payload itself are treated as event data rather than outer
    proof wrapper metadata.
    """
    if not isinstance(entry, Mapping):
        return (False, "proof entry must be a JSON object")
    pk = frozenset(payload_keys) if payload_keys is not None else frozenset()
    proof_containers, proof_container_err = _iter_scope_containers(
        entry,
        label="proof entry",
        include_correlation=True,
    )
    if proof_container_err is not None:
        return (False, proof_container_err)
    proof_bad_keys = ("error", "errors", "failure", "failures", "last_error", "not_found")
    proof_neg_keys = (
        "failed",
        "partial",
        "truncated",
        "incomplete",
        "paused",
        "is_paused",
        "draining",
        "is_draining",
        "pending_pause",
    )
    for c_idx, (cur, cur_label, is_corr) in enumerate(proof_containers):
        if c_idx == 0:
            for bad_key in proof_bad_keys:
                if bad_key not in pk and bad_key in cur:
                    return (False, f"{cur_label} contains {bad_key!r} field")
            for neg_key in proof_neg_keys:
                if neg_key not in pk and neg_key in cur and cur[neg_key] is not False:
                    return (False, f"{cur_label} has non-false {neg_key!r} flag: {cur[neg_key]!r}")
            for flag in _POSITIVE_APPLIED_BOOL_KEYS:
                if flag not in pk and flag in cur and cur[flag] is not True:
                    return (
                        False,
                        f"non-positive or non-boolean {flag!r} flag: {cur[flag]!r}",
                    )
            if "status" not in pk and "status" in cur:
                raw_status = cur["status"]
                if not isinstance(raw_status, str) or raw_status not in _POSITIVE_APPLIED_PROOF_STATUSES:
                    return (False, f"unsupported or non-positive status: {raw_status!r}")
        else:
            top_seg = cur_label[len("proof entry."):].split(".", 1)[0]
            if is_corr or top_seg not in pk:
                for bad_key in proof_bad_keys:
                    if bad_key in cur:
                        return (False, f"{cur_label} contains {bad_key!r} field")
                for neg_key in proof_neg_keys:
                    if neg_key in cur and cur[neg_key] is not False:
                        return (False, f"{cur_label} has non-false {neg_key!r} flag: {cur[neg_key]!r}")
                for flag in _POSITIVE_APPLIED_BOOL_KEYS:
                    if flag in cur and cur[flag] is not True:
                        return (
                            False,
                            f"{cur_label} has non-positive or non-boolean {flag!r} flag: {cur[flag]!r}",
                        )
                if "status" in cur:
                    raw_status = cur["status"]
                    if not isinstance(raw_status, str) or raw_status not in _POSITIVE_APPLIED_PROOF_STATUSES:
                        return (False, f"{cur_label} has unsupported or non-positive status: {raw_status!r}")
    scope_err = _validate_paper_scope_fields(entry, label="proof entry")
    if scope_err is not None:
        return (False, scope_err)
    if "event" not in pk and "event" in entry:
        return (False, "unsupported nested 'event' field in applied event proof")
    has_explicit_positive = _has_explicit_positive_applied_assertion(entry, pk)
    has_complete_persisted_event_shape = (
        isinstance(entry.get("event_id"), str)
        and bool(entry["event_id"].strip())
        and entry["event_id"] == entry["event_id"].strip()
        and isinstance(entry.get("aggregate_type"), str)
        and bool(entry["aggregate_type"].strip())
        and isinstance(entry.get("aggregate_id"), str)
        and bool(entry["aggregate_id"].strip())
        and type(entry.get("sequence_no")) is int
        and entry["sequence_no"] >= 1
        and isinstance(entry.get("causal_parent_id"), str)
        and bool(entry["causal_parent_id"].strip())
        and isinstance(entry.get("correlation_envelope"), Mapping)
        and bool(entry["correlation_envelope"])
    )
    if not (has_explicit_positive or has_complete_persisted_event_shape):
        return (
            False,
            "proof entry lacks explicit positive status/applied flag and complete persisted telemetry event shape",
        )
    if "payload_sha256" not in pk and "payload_sha256" in entry:
        psha = entry["payload_sha256"]
        if not isinstance(psha, str) or not psha or psha != psha.strip():
            return (False, f"proof entry has invalid payload_sha256: {psha!r}")
    if "proof_ref" not in pk and "proof_ref" in entry:
        pref = entry["proof_ref"]
        if not isinstance(pref, str) or not pref.strip() or pref != pref.strip():
            return (False, f"proof entry has invalid proof_ref: {pref!r}")
    seen_bids: Set[str] = set()
    for path_label, _key, val in _collect_binding_identity_entries(entry, source_label="proof"):
        if not isinstance(val, str) or not val.strip() or val != val.strip():
            return (False, f"proof entry {path_label} has invalid binding identity: {val!r}")
        seen_bids.add(val)
    if len(seen_bids) > 1:
        return (False, f"proof entry has contradictory binding identities: {sorted(seen_bids)!r}")
    seen_sfs: Set[str] = set()
    for path_label, _key, val in _collect_state_filename_entries(entry, source_label="proof"):
        sf_val, sf_err = _validate_strict_state_filename_value(val, label=f"proof entry {path_label}")
        if sf_err is not None or sf_val is None:
            return (False, sf_err or f"proof entry {path_label} has invalid state_filename: {val!r}")
        seen_sfs.add(sf_val)
    if len(seen_sfs) > 1:
        return (False, f"proof entry has contradictory state_filename values: {sorted(seen_sfs)!r}")
    if seen_bids and seen_sfs and _binding_state_filename(next(iter(seen_bids))) != next(iter(seen_sfs)):
        return (
            False,
            f"proof entry state_filename {next(iter(seen_sfs))!r} conflicts with binding_id {next(iter(seen_bids))!r}",
        )
    return (True, None)


_OUTER_PROOF_METADATA_KEYS = frozenset(
    {
        "status",
        *_POSITIVE_APPLIED_BOOL_KEYS,
        "source",
        "proof_ref",
        "payload_sha256",
        "event",
        "lookup_tenant_id",
        "state_filename",
    }
)
_INNER_PROOF_ANNOTATION_KEYS = frozenset(
    {
        "status",
        *_POSITIVE_APPLIED_BOOL_KEYS,
        "proof_ref",
        "payload_sha256",
    }
)
_APPLIED_PROOF_WRAPPER_KEYS = _OUTER_PROOF_METADATA_KEYS


def _compare_supplied_immutable_event_fields(
    candidate: Mapping[str, Any],
    temp_payload: Mapping[str, Any],
    *,
    expected_journey_id: str,
    label_prefix: str,
    is_outer_wrapper: bool = False,
    skip_absent_keys: frozenset[str] = _INNER_PROOF_ANNOTATION_KEYS,
) -> Optional[str]:
    """Compare supplied event fields against the pending payload.

    For event objects (``is_outer_wrapper=False``), every key present in
    ``temp_payload`` is compared strictly even if its name overlaps proof
    wrapper metadata (for example ``source``, ``status``, ``verified``,
    ``proof_ref``, or ``payload_sha256``).
    """
    for key, val in candidate.items():
        if is_outer_wrapper:
            if key in _OUTER_PROOF_METADATA_KEYS:
                continue
        if key in temp_payload:
            if not _json_exact_equal(val, temp_payload[key]):
                return f"{label_prefix}{key} does not match pending record payload"
            continue
        if key in skip_absent_keys:
            continue
        if key == "ingested_seq":
            if type(val) is not int or val < 0:
                return f"{label_prefix}ingested_seq has invalid value {val!r}"
            continue
        if key == "journey_id":
            if val != expected_journey_id:
                return f"{label_prefix}journey_id {val!r} does not match expected {expected_journey_id!r}"
            continue
        if key in ("binding_id", "runtime_binding_id", "state_filename"):
            continue
        return f"{label_prefix}{key!r} is absent from pending record payload"
    return None


def _verify_applied_event_result(
    temp_record: Mapping[str, Any],
    result: Any,
    *,
    expected_state_filename: Optional[str] = None,
    expected_binding_id: Optional[str] = None,
) -> tuple[str, str, Optional[str]]:
    if not isinstance(result, Mapping):
        return ("error", "applied_event_checker returned non-mapping result", None)
    temp_tenant, temp_tid_err = extract_strict_event_tenant_id(temp_record["payload"])
    if temp_tid_err is not None or temp_tenant is None:
        return ("error", f"pending event tenant_id invalid: {temp_tid_err}", None)
    wrap_tenant, wrap_tid_err = _extract_optional_tenant_ids(
        temp_record,
        label="pending event",
        include_lookup=True,
    )
    if wrap_tid_err is not None:
        return ("error", f"pending event wrapper tenant_id invalid: {wrap_tid_err}", None)
    if wrap_tenant is not None and wrap_tenant != temp_tenant:
        return (
            "error",
            f"pending event wrapper tenant_id {wrap_tenant!r} conflicts with payload tenant_id {temp_tenant!r}",
            None,
        )
    status = result.get("status")
    if not isinstance(status, str):
        return ("error", "applied_event_checker returned non-string status", None)
    status = status.strip()
    if status == "not_found":
        if "error" in result or any(result.get(flag) is True for flag in _POSITIVE_APPLIED_BOOL_KEYS):
            return ("error", "contradictory not_found applied_event_checker result", None)
        nf_containers, nf_container_err = _iter_scope_containers(
            result,
            label="not_found result",
            include_correlation=True,
        )
        if nf_container_err is not None:
            return ("error", f"contradictory not_found applied_event_checker result: {nf_container_err}", None)
        for cur, cur_label, _is_corr in nf_containers[1:]:
            for bad_key in ("error", "errors", "failure", "failures", "last_error"):
                if bad_key in cur:
                    return ("error", f"contradictory not_found {cur_label} contains {bad_key!r}", None)
            for flag in _POSITIVE_APPLIED_BOOL_KEYS:
                if cur.get(flag) is True:
                    return ("error", f"contradictory not_found {cur_label} has {flag!r}=true", None)
        nf_scope_err = _validate_paper_scope_fields(result, label="not_found result")
        if nf_scope_err is not None:
            return ("error", nf_scope_err, None)
        if "event" in result and result["event"] is not None:
            return ("error", "contradictory not_found applied_event_checker result contains event", None)
        nf_tid, nf_tid_err = _extract_optional_tenant_ids(result, label="not_found result")
        if nf_tid_err is not None:
            return ("error", f"contradictory tenant_id in not_found applied_event_checker result: {nf_tid_err}", None)
        if nf_tid is not None and nf_tid != temp_tenant:
            return (
                "error",
                f"contradictory tenant_id in not_found applied_event_checker result: {nf_tid!r} != {temp_tenant!r}",
                None,
            )
        nf_entries = _collect_binding_identity_entries(
            result,
            source_label="outer",
            skip_top_key="event",
        )
        nf_bids: Set[str] = set()
        for _path_label, _key, val in nf_entries:
            if not isinstance(val, str) or not val.strip() or val != val.strip():
                return (
                    "error",
                    "contradictory binding identity in not_found applied_event_checker result",
                    None,
                )
            nf_bids.add(val)
        if len(nf_bids) > 1:
            return (
                "error",
                "contradictory binding identity in not_found applied_event_checker result",
                None,
            )
        nf_sf_entries = _collect_state_filename_entries(
            result,
            source_label="outer",
            skip_top_key="event",
        )
        nf_sfs: Set[str] = set()
        for path_label, _key, val in nf_sf_entries:
            sf_val, sf_err = _validate_strict_state_filename_value(val, label=path_label)
            if sf_err is not None or sf_val is None:
                return (
                    "error",
                    f"contradictory state_filename in not_found applied_event_checker result: {sf_err}",
                    None,
                )
            nf_sfs.add(sf_val)
        if len(nf_sfs) > 1:
            return (
                "error",
                "contradictory state_filename in not_found applied_event_checker result",
                None,
            )
        if nf_bids:
            nf_bid = next(iter(nf_bids))
            if (
                expected_state_filename is not None
                and _binding_state_filename(nf_bid) != expected_state_filename
            ) or (expected_binding_id is not None and nf_bid != expected_binding_id):
                return (
                    "error",
                    "contradictory binding identity in not_found applied_event_checker result",
                    None,
                )
        if nf_sfs:
            nf_sf = next(iter(nf_sfs))
            if (
                (expected_state_filename is not None and nf_sf != expected_state_filename)
                or (
                    expected_binding_id is not None
                    and nf_sf != _binding_state_filename(expected_binding_id)
                )
                or (nf_bids and _binding_state_filename(next(iter(nf_bids))) != nf_sf)
            ):
                return (
                    "error",
                    "contradictory state_filename in not_found applied_event_checker result",
                    None,
                )
        return ("not_found", "", None)
    if not isinstance(status, str) or status not in _POSITIVE_APPLIED_PROOF_STATUSES:
        reason = str(result.get("reason") or result.get("error") or "telemetry_verification_error")
        return ("error", reason, None)
    if "error" in result or "not_found" in result:
        return ("error", "contradictory applied_event_checker result contains error/not_found", None)
    for flag in _POSITIVE_APPLIED_BOOL_KEYS:
        if flag in result and result[flag] is not True:
            return (
                "error",
                f"contradictory applied_event_checker {flag!r} flag: {result[flag]!r}",
                None,
            )

    if "event" in result:
        if not isinstance(result["event"], Mapping):
            return ("error", "applied_event_checker 'event' must be a mapping", None)
        event_obj = result["event"]
        outer_containers, outer_container_err = _iter_scope_containers(
            result,
            label="outer proof",
            include_correlation=True,
        )
        if outer_container_err is not None:
            return ("error", outer_container_err, None)
        for cur, cur_label, _is_corr in outer_containers[1:]:
            for bad_key in ("error", "errors", "failure", "failures", "last_error", "not_found"):
                if bad_key in cur:
                    return ("error", f"contradictory {cur_label} contains {bad_key!r}", None)
            for flag in _POSITIVE_APPLIED_BOOL_KEYS:
                if flag in cur and cur[flag] is not True:
                    return (
                        "error",
                        f"contradictory {cur_label} {flag!r} flag: {cur[flag]!r}",
                        None,
                    )
    else:
        event_obj = result

    payload_keys = frozenset(temp_record["payload"].keys())
    ok_proof, proof_err = validate_positive_applied_event_proof(
        event_obj,
        payload_keys=payload_keys if event_obj is not result else None,
    )
    if not ok_proof:
        return ("error", proof_err or "invalid applied event proof", None)

    event_tid, event_tid_err = _extract_optional_tenant_ids(event_obj, label="event")
    if event_tid_err is not None:
        return ("error", event_tid_err, None)
    outer_tid: Optional[str] = None
    if event_obj is not result:
        outer_tid, outer_tid_err = _extract_optional_tenant_ids(result, label="outer")
        if outer_tid_err is not None:
            return ("error", outer_tid_err, None)
        if outer_tid is not None and event_tid is not None and outer_tid != event_tid:
            return (
                "mismatch",
                f"contradictory outer tenant_id {outer_tid!r} and event tenant_id {event_tid!r}",
                None,
            )
    for label, tid in (("outer", outer_tid), ("event", event_tid)):
        if tid is not None and tid != temp_tenant:
            return (
                "mismatch",
                f"{label} proof tenant_id {tid!r} does not match pending event tenant_id {temp_tenant!r}",
                None,
            )

    if event_obj is not result:
        outer_scope_err = _validate_paper_scope_fields(result, label="outer proof")
        if outer_scope_err is not None:
            return ("mismatch", outer_scope_err, None)
    ev_scope_err = _validate_paper_scope_fields(event_obj, label="proof")
    if ev_scope_err is not None:
        return ("mismatch", ev_scope_err, None)

    event_entries = _collect_binding_identity_entries(event_obj, source_label="event")
    outer_entries = (
        _collect_binding_identity_entries(result, source_label="outer", skip_top_key="event")
        if event_obj is not result
        else []
    )
    for path_label, _key, val in (*outer_entries, *event_entries):
        if not isinstance(val, str) or not val.strip() or val != val.strip():
            return ("error", f"invalid binding identity at {path_label}: {val!r}", None)
    outer_bids = {val for _, _, val in outer_entries}
    event_bids = {val for _, _, val in event_entries}
    if len(outer_bids) > 1:
        return (
            "mismatch",
            f"contradictory outer binding identities in applied event proof: {sorted(outer_bids)!r}",
            None,
        )
    if len(event_bids) > 1:
        return (
            "mismatch",
            f"contradictory event binding identities in applied event proof: {sorted(event_bids)!r}",
            None,
        )
    if outer_bids and event_bids and outer_bids != event_bids:
        return (
            "mismatch",
            f"contradictory outer {sorted(outer_bids)!r} and event {sorted(event_bids)!r} binding identities in applied event proof",
            None,
        )
    all_proof_bids = outer_bids | event_bids
    if all_proof_bids:
        proof_bid = next(iter(all_proof_bids))
        if expected_state_filename is not None and _binding_state_filename(proof_bid) != expected_state_filename:
            return (
                "mismatch",
                f"proof binding identity {proof_bid!r} does not match target binding {expected_binding_id or expected_state_filename!r}",
                None,
            )
        if expected_binding_id is not None and proof_bid != expected_binding_id:
            return (
                "mismatch",
                f"proof binding identity {proof_bid!r} does not match verified binding {expected_binding_id!r}",
                None,
            )
        temp_bids = {
            val
            for _, _, val in _collect_binding_identity_entries(
                temp_record["payload"],
                source_label="temp",
            )
            if isinstance(val, str) and val.strip() and val == val.strip()
        }
        if temp_bids and proof_bid not in temp_bids:
            return (
                "mismatch",
                f"proof binding identity {proof_bid!r} does not match pending record binding {sorted(temp_bids)!r}",
                None,
            )

    event_sf_entries = _collect_state_filename_entries(event_obj, source_label="event")
    outer_sf_entries = (
        _collect_state_filename_entries(result, source_label="outer", skip_top_key="event")
        if event_obj is not result
        else []
    )
    outer_sfs: Set[str] = set()
    event_sfs: Set[str] = set()
    for path_label, _key, val in outer_sf_entries:
        sf_val, sf_err = _validate_strict_state_filename_value(val, label=path_label)
        if sf_err is not None or sf_val is None:
            return ("error", sf_err or f"invalid state_filename at {path_label}: {val!r}", None)
        outer_sfs.add(sf_val)
    for path_label, _key, val in event_sf_entries:
        sf_val, sf_err = _validate_strict_state_filename_value(val, label=path_label)
        if sf_err is not None or sf_val is None:
            return ("error", sf_err or f"invalid state_filename at {path_label}: {val!r}", None)
        event_sfs.add(sf_val)
    if len(outer_sfs) > 1:
        return (
            "mismatch",
            f"contradictory outer state_filename values in applied event proof: {sorted(outer_sfs)!r}",
            None,
        )
    if len(event_sfs) > 1:
        return (
            "mismatch",
            f"contradictory event state_filename values in applied event proof: {sorted(event_sfs)!r}",
            None,
        )
    if outer_sfs and event_sfs and outer_sfs != event_sfs:
        return (
            "mismatch",
            f"contradictory outer {sorted(outer_sfs)!r} and event {sorted(event_sfs)!r} state_filename values in applied event proof",
            None,
        )
    all_proof_sfs = outer_sfs | event_sfs
    if all_proof_sfs:
        proof_sf = next(iter(all_proof_sfs))
        if expected_state_filename is not None and proof_sf != expected_state_filename:
            return (
                "mismatch",
                f"proof state_filename {proof_sf!r} does not match target state_filename {expected_state_filename!r}",
                None,
            )
        if expected_binding_id is not None and proof_sf != _binding_state_filename(expected_binding_id):
            return (
                "mismatch",
                f"proof state_filename {proof_sf!r} does not match verified binding {expected_binding_id!r}",
                None,
            )
        if all_proof_bids and _binding_state_filename(next(iter(all_proof_bids))) != proof_sf:
            return (
                "mismatch",
                f"proof state_filename {proof_sf!r} conflicts with proof binding_id {next(iter(all_proof_bids))!r}",
                None,
            )
        temp_sfs = {
            val
            for _, _, val in _collect_state_filename_entries(
                temp_record["payload"],
                source_label="temp",
            )
            if isinstance(val, str) and val.strip() and val == val.strip()
        }
        if temp_sfs and proof_sf not in temp_sfs:
            return (
                "mismatch",
                f"proof state_filename {proof_sf!r} does not match pending record state_filename {sorted(temp_sfs)!r}",
                None,
            )

    expected_eid = temp_record["event_id"]
    proof_eid = event_obj.get("event_id")
    if proof_eid != expected_eid:
        return (
            "mismatch",
            f"proof event_id {proof_eid!r} does not match expected {expected_eid!r}",
            None,
        )

    expected_jid = temp_record["journey_id"]
    for key in ("aggregate_id", "journey_id"):
        if key in event_obj and event_obj[key] is not None and event_obj[key] != expected_jid:
            return (
                "mismatch",
                f"proof {key} {event_obj[key]!r} does not match expected {expected_jid!r}",
                None,
            )

    if "sequence_no" in event_obj and event_obj["sequence_no"] is not None:
        proof_seq = event_obj["sequence_no"]
        if type(proof_seq) is not int or proof_seq != temp_record["sequence_no"]:
            return (
                "mismatch",
                f"proof sequence_no {proof_seq!r} does not match expected {temp_record['sequence_no']!r}",
                None,
            )

    if "correlation_envelope" in event_obj and event_obj["correlation_envelope"] is not None:
        if not _json_exact_equal(
            event_obj["correlation_envelope"],
            temp_record["payload"]["correlation_envelope"],
        ):
            return (
                "mismatch",
                "proof correlation_envelope does not match pending record",
                None,
            )

    if event_obj is not result:
        if "event_id" in result and result["event_id"] is not None and result["event_id"] != expected_eid:
            return (
                "mismatch",
                f"outer proof event_id {result['event_id']!r} does not match expected {expected_eid!r}",
                None,
            )
        for key in ("aggregate_id", "journey_id"):
            if key in result and result[key] is not None and result[key] != expected_jid:
                return (
                    "mismatch",
                    f"outer proof {key} {result[key]!r} does not match expected {expected_jid!r}",
                    None,
                )
        if "sequence_no" in result and result["sequence_no"] is not None:
            outer_seq = result["sequence_no"]
            if type(outer_seq) is not int or outer_seq != temp_record["sequence_no"]:
                return (
                    "mismatch",
                    f"outer proof sequence_no {outer_seq!r} does not match expected {temp_record['sequence_no']!r}",
                    None,
                )
        if "correlation_envelope" in result and result["correlation_envelope"] is not None:
            if not _json_exact_equal(
                result["correlation_envelope"],
                temp_record["payload"]["correlation_envelope"],
            ):
                return (
                    "mismatch",
                    "outer proof correlation_envelope does not match pending record",
                    None,
                )

    field_mismatch = _compare_supplied_immutable_event_fields(
        event_obj,
        temp_record["payload"],
        expected_journey_id=expected_jid,
        label_prefix="proof ",
        is_outer_wrapper=False,
        skip_absent_keys=_OUTER_PROOF_METADATA_KEYS if event_obj is result else _INNER_PROOF_ANNOTATION_KEYS,
    )
    if field_mismatch is not None:
        return ("mismatch", field_mismatch, None)
    if event_obj is not result:
        outer_field_mismatch = _compare_supplied_immutable_event_fields(
            result,
            temp_record["payload"],
            expected_journey_id=expected_jid,
            label_prefix="outer proof ",
            is_outer_wrapper=True,
        )
        if outer_field_mismatch is not None:
            return ("mismatch", outer_field_mismatch, None)

    has_outer_sha = (event_obj is not result and "payload_sha256" in result) or (
        event_obj is result and "payload_sha256" not in payload_keys and "payload_sha256" in result
    )
    has_nested_sha = (
        (event_obj is not result)
        and ("payload_sha256" not in payload_keys)
        and ("payload_sha256" in event_obj)
    )
    outer_sha: Optional[str] = None
    nested_sha: Optional[str] = None
    if has_outer_sha:
        raw_outer = result["payload_sha256"]
        if not isinstance(raw_outer, str) or not raw_outer or raw_outer != raw_outer.strip():
            return ("error", f"invalid outer payload_sha256: {raw_outer!r}", None)
        outer_sha = raw_outer
    if has_nested_sha:
        raw_nested = event_obj["payload_sha256"]
        if not isinstance(raw_nested, str) or not raw_nested or raw_nested != raw_nested.strip():
            return ("error", f"invalid nested payload_sha256: {raw_nested!r}", None)
        nested_sha = raw_nested
    if has_outer_sha and has_nested_sha and outer_sha != nested_sha:
        return (
            "mismatch",
            "contradictory outer and nested payload_sha256 in applied event proof",
            None,
        )
    supplied_sha = outer_sha if has_outer_sha else nested_sha
    if supplied_sha is not None:
        expected_sha = _canonical_json_sha256(temp_record["payload"])
        if supplied_sha != expected_sha:
            return (
                "mismatch",
                "proof payload_sha256 does not match pending record payload",
                None,
            )

    if (
        (event_obj is not result or "source" not in payload_keys)
        and "source" in result
        and result["source"] is not None
    ):
        raw_source = result["source"]
        if not isinstance(raw_source, str) or not raw_source.strip() or raw_source != raw_source.strip():
            return ("error", f"invalid applied event proof source: {raw_source!r}", None)
        source = raw_source
    else:
        source = "telemetry"
    entry_has_explicit_positive = _has_explicit_positive_applied_assertion(
        event_obj,
        payload_keys if event_obj is not result else frozenset(),
    )
    if (source == "telemetry_http" and supplied_sha is None) or (not entry_has_explicit_positive):
        for key in temp_record["payload"]:
            if key not in event_obj:
                return (
                    "mismatch",
                    f"applied event proof omits immutable field {key!r} from pending record payload",
                    None,
                )
    has_outer_pref = (event_obj is not result and "proof_ref" in result) or (
        event_obj is result and "proof_ref" not in payload_keys and "proof_ref" in result
    )
    has_nested_pref = (
        (event_obj is not result)
        and ("proof_ref" not in payload_keys)
        and ("proof_ref" in event_obj)
    )
    outer_pref: Optional[str] = None
    nested_pref: Optional[str] = None
    if has_outer_pref:
        raw_outer_pref = result["proof_ref"]
        if (
            not isinstance(raw_outer_pref, str)
            or not raw_outer_pref.strip()
            or raw_outer_pref != raw_outer_pref.strip()
        ):
            return ("error", f"invalid outer proof_ref: {raw_outer_pref!r}", None)
        outer_pref = raw_outer_pref
    if has_nested_pref:
        raw_nested_pref = event_obj["proof_ref"]
        if (
            not isinstance(raw_nested_pref, str)
            or not raw_nested_pref.strip()
            or raw_nested_pref != raw_nested_pref.strip()
        ):
            return ("error", f"invalid nested proof_ref: {raw_nested_pref!r}", None)
        nested_pref = raw_nested_pref
    if has_outer_pref and has_nested_pref and outer_pref != nested_pref:
        return (
            "mismatch",
            "contradictory outer and nested proof_ref in applied event proof",
            None,
        )
    disposition = (
        "already_applied_by_proof"
        if source == "applied_events_file"
        else "already_applied_in_telemetry"
    )
    proof_ref = (
        outer_pref
        if has_outer_pref
        else (nested_pref if has_nested_pref else f"{source}:{expected_eid}")
    )
    return (disposition, proof_ref, source)


def _check_contiguous_records(records: List[Dict[str, Any]]) -> Optional[str]:
    for prev, cur in zip(records, records[1:]):
        if cur["sequence_no"] != prev["sequence_no"] + 1:
            return (
                f"non-contiguous sequence_no for journey {cur['journey_id']}: "
                f"{prev['sequence_no']} -> {cur['sequence_no']}"
            )
        if cur["payload"]["causal_parent_id"] != prev["event_id"]:
            return (
                f"broken causal_parent_id for journey {cur['journey_id']} "
                f"at sequence_no {cur['sequence_no']}"
            )
    return None


def _checkpoint_from_record(record: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "sequence_no": record["sequence_no"],
        "event_id": record["event_id"],
        "correlation_envelope": deepcopy(record["payload"]["correlation_envelope"]),
    }


def _plan_paper_outbox_temp_reconciliation_internal(
    temp_path: Union[str, Path],
    target_path: Union[str, Path],
    *,
    min_age_seconds: float = ORPHAN_STALE_TEMP_MIN_AGE_SECONDS,
    now_ns: Optional[int] = None,
    desired_state: Optional[Mapping[str, Any]] = None,
    fleet_state: Optional[Mapping[str, Any]] = None,
    retirement_proof: Optional[Mapping[str, Any]] = None,
    applied_event_checker: Optional[Callable[[Mapping[str, Any]], Mapping[str, Any]]] = None,
    expected_tenant_id: Optional[str] = None,
) -> tuple[Dict[str, Any], Optional[str]]:
    raw_temp_input = temp_path
    raw_target_input = target_path
    blocking_reasons: List[str] = []
    details: Dict[str, Any] = {}

    plan: Dict[str, Any] = {
        "schema_version": OUTBOX_TEMP_RECONCILIATION_RECEIPT_SCHEMA,
        "temp_path": str(raw_temp_input),
        "target_path": str(raw_target_input),
        "tenant_id": None,
        "eligible_for_apply": False,
        "action": "blocked",
        "blocking_reasons": blocking_reasons,
        "details": details,
        "age_seconds": None,
        "binding_protection": None,
        "temp_before": None,
        "target_before": None,
        "target_after": None,
        "event_summary": {
            "temp_pending_count": 0,
            "target_pending_count": 0,
            "already_in_target_count": 0,
            "already_applied_in_telemetry_count": 0,
            "already_applied_by_proof_count": 0,
            "merged_count": 0,
            "blocked_count": 0,
            "already_in_target_event_ids": [],
            "already_applied_event_ids": [],
            "merged_event_ids": [],
            "merged_admitted_batches": [],
            "proof_refs": {},
        },
    }

    canon_temp, temp_path_err = _canonicalize_leaf_path_strict(raw_temp_input)
    if temp_path_err is not None or canon_temp is None:
        blocking_reasons.append("invalid_temp_path")
        details["invalid_temp_path"] = temp_path_err or f"invalid temp_path: {raw_temp_input!r}"
        return (plan, None)
    canon_target, target_path_err = _canonicalize_leaf_path_strict(raw_target_input)
    if target_path_err is not None or canon_target is None:
        blocking_reasons.append("invalid_target_path")
        details["invalid_target_path"] = target_path_err or f"invalid target_path: {raw_target_input!r}"
        return (plan, None)
    temp_path = canon_temp
    target_path = canon_target
    plan["temp_path"] = str(temp_path)
    plan["target_path"] = str(target_path)

    if not _is_finite_non_negative_number(min_age_seconds) or not math.isfinite(
        float(min_age_seconds) * 1_000_000_000
    ):
        blocking_reasons.append("invalid_min_age_seconds")
        details["invalid_min_age_seconds"] = (
            "min_age_seconds must be a finite non-negative number: "
            f"{_format_invalid_age_value(min_age_seconds)}"
        )
        return (plan, None)

    normalized_expected_tenant: Optional[str] = None
    if expected_tenant_id is not None:
        normalized_expected_tenant, tid_err = _validate_strict_tenant_id_value(
            expected_tenant_id,
            label="expected_tenant_id",
        )
        if tid_err is not None or normalized_expected_tenant is None:
            blocking_reasons.append("invalid_tenant_id")
            details["invalid_tenant_id"] = tid_err or "invalid expected_tenant_id"
            return (plan, None)

    if temp_path.parent != target_path.parent:
        blocking_reasons.append("temp_target_parent_mismatch")
        return (plan, None)

    extracted = extract_stale_temp_target(temp_path.name, _RETIRED_BINDING_STORE_RE)
    if (
        extracted is None
        or extracted != target_path.name
        or not target_path.name.endswith(".lifecycle-outbox.json")
        or target_path.name.startswith(".")
        or target_path.name.startswith("paper-account-")
    ):
        blocking_reasons.append("invalid_temp_target_pair")
        details["invalid_temp_target_pair"] = (
            f"{temp_path.name!r} is not a recognized lifecycle-outbox temp sibling of {target_path.name!r}"
        )
        return (plan, None)

    temp_kind, temp_sig = PaperFleetReconciler._lstat_file_state(temp_path)
    target_kind, target_sig = PaperFleetReconciler._lstat_file_state(target_path)
    if temp_kind != "regular" or temp_sig is None:
        blocking_reasons.append("temp_not_regular")
        details["temp_state"] = temp_kind
        return (plan, None)
    if target_kind != "regular" or target_sig is None:
        blocking_reasons.append("target_not_regular")
        details["target_state"] = target_kind
        return (plan, None)

    effective_now_ns = time.time_ns() if now_ns is None else int(now_ns)
    temp_mtime_ns = temp_sig[3]
    age_ns = effective_now_ns - temp_mtime_ns
    plan["age_seconds"] = age_ns / 1_000_000_000
    min_age_ns = int(float(min_age_seconds) * 1_000_000_000)
    if age_ns <= min_age_ns:
        blocking_reasons.append("temp_too_recent")
        details["temp_too_recent"] = (
            f"age {plan['age_seconds']:.1f}s is not strictly greater than {min_age_seconds}s"
        )

    protection = classify_outbox_binding_protection(
        target_path.name,
        desired_state=desired_state,
        fleet_state=fleet_state,
        retirement_proof=retirement_proof,
    )
    plan["binding_protection"] = protection
    if not protection["eligible"]:
        blocking_reasons.append(protection["status"])
        if protection.get("reason"):
            details[protection["status"]] = protection["reason"]

    parsed_temp = parse_strict_paper_outbox_file(temp_path)
    parsed_target = parse_strict_paper_outbox_file(target_path)
    if parsed_temp["status"] != "ok":
        blocking_reasons.append(f"temp_{parsed_temp['status']}")
        details["temp_parse_error"] = parsed_temp.get("error")
        return (plan, None)
    if parsed_target["status"] != "ok":
        blocking_reasons.append(f"target_{parsed_target['status']}")
        details["target_parse_error"] = parsed_target.get("error")
        return (plan, None)

    if parsed_temp["stat_sig"] != temp_sig or parsed_target["stat_sig"] != target_sig:
        blocking_reasons.append("stat_changed_during_plan")
        return (plan, None)

    plan["temp_before"] = {
        "bytes": parsed_temp["bytes"],
        "sha256": parsed_temp["sha256"],
        "stat_sig": list(parsed_temp["stat_sig"]),
    }
    plan["target_before"] = {
        "bytes": parsed_target["bytes"],
        "sha256": parsed_target["sha256"],
        "stat_sig": list(parsed_target["stat_sig"]),
    }

    temp_payload = parsed_temp["payload"]
    target_payload = parsed_target["payload"]
    scope_mismatches = [
        *_validate_paper_outbox_payload_scope(temp_payload, source_label="temp"),
        *_validate_paper_outbox_payload_scope(target_payload, source_label="target"),
    ]
    if scope_mismatches:
        if "non_paper_scope" not in blocking_reasons:
            blocking_reasons.append("non_paper_scope")
        details.setdefault("non_paper_scope", []).extend(scope_mismatches)
    prot_tenant_id = protection.get("tenant_id") if isinstance(protection, Mapping) else None
    effective_expected_tenant: Optional[str] = normalized_expected_tenant
    if isinstance(prot_tenant_id, str) and prot_tenant_id:
        if effective_expected_tenant is not None and effective_expected_tenant != prot_tenant_id:
            if "event_tenant_mismatch" not in blocking_reasons:
                blocking_reasons.append("event_tenant_mismatch")
            details.setdefault("event_tenant_mismatches", []).append(
                f"expected_tenant_id {effective_expected_tenant!r} conflicts with protection tenant_id {prot_tenant_id!r}"
            )
        else:
            effective_expected_tenant = prot_tenant_id
    temp_tenants, temp_tenant_mismatches = _validate_outbox_payload_tenants(
        temp_payload,
        source_label="temp",
        expected_tenant_id=effective_expected_tenant,
    )
    target_tenants, target_tenant_mismatches = _validate_outbox_payload_tenants(
        target_payload,
        source_label="target",
        expected_tenant_id=effective_expected_tenant,
    )
    tenant_mismatches = [*temp_tenant_mismatches, *target_tenant_mismatches]
    all_outbox_tenants = temp_tenants | target_tenants
    if len(all_outbox_tenants) > 1:
        tenant_mismatches.append(
            f"temp and target outboxes contain conflicting tenant_ids across events/checkpoints: {sorted(all_outbox_tenants)!r}"
        )
    combined_tenants = set(all_outbox_tenants)
    if normalized_expected_tenant is not None:
        combined_tenants.add(normalized_expected_tenant)
    if isinstance(prot_tenant_id, str) and prot_tenant_id:
        combined_tenants.add(prot_tenant_id)
    if len(combined_tenants) > 1:
        if "event_tenant_mismatch" not in blocking_reasons:
            blocking_reasons.append("event_tenant_mismatch")
        details.setdefault("event_tenant_mismatches", []).extend(
            tenant_mismatches
            or [f"conflicting tenant_ids across expected/protection/outbox inputs: {sorted(combined_tenants)!r}"]
        )
    elif tenant_mismatches:
        if "event_tenant_mismatch" not in blocking_reasons:
            blocking_reasons.append("event_tenant_mismatch")
        details.setdefault("event_tenant_mismatches", []).extend(tenant_mismatches)
    elif combined_tenants:
        plan["tenant_id"] = next(iter(combined_tenants))
    prot_state_filename = protection.get("state_filename")
    expected_state_filename = (
        prot_state_filename if isinstance(prot_state_filename, str) and prot_state_filename else None
    )
    prot_bid = protection.get("binding_id")
    expected_bid = prot_bid if isinstance(prot_bid, str) and prot_bid else None
    if expected_state_filename is not None:
        binding_mismatches = [
            *_validate_outbox_payload_binding_identities(
                temp_payload,
                state_filename=expected_state_filename,
                expected_binding_id=expected_bid,
                source_label="temp",
            ),
            *_validate_outbox_payload_binding_identities(
                target_payload,
                state_filename=expected_state_filename,
                expected_binding_id=expected_bid,
                source_label="target",
            ),
        ]
        if binding_mismatches:
            if "payload_binding_identity_mismatch" not in blocking_reasons:
                blocking_reasons.append("payload_binding_identity_mismatch")
            details.setdefault("payload_binding_identity_mismatches", []).extend(binding_mismatches)
    temp_pending = sorted(temp_payload["pending"], key=lambda rec: rec["admission_no"])
    target_pending = sorted(target_payload["pending"], key=lambda rec: rec["admission_no"])
    target_pending_by_id: Dict[str, Dict[str, Any]] = {
        rec["event_id"]: rec for rec in target_pending
    }
    event_summary = plan["event_summary"]
    event_summary["temp_pending_count"] = len(temp_pending)
    event_summary["target_pending_count"] = len(target_pending)

    events_to_merge: List[Dict[str, Any]] = []
    for trec in temp_pending:
        eid = trec["event_id"]
        jid = trec["journey_id"]
        if eid in target_pending_by_id:
            target_rec = target_pending_by_id[eid]
            if (
                target_rec["journey_id"] == jid
                and type(target_rec["sequence_no"]) is int
                and type(trec["sequence_no"]) is int
                and target_rec["sequence_no"] == trec["sequence_no"]
                and _json_exact_equal(target_rec["payload"], trec["payload"])
            ):
                event_summary["already_in_target_count"] += 1
                event_summary["already_in_target_event_ids"].append(eid)
            else:
                event_summary["blocked_count"] += 1
                if "event_payload_conflict" not in blocking_reasons:
                    blocking_reasons.append("event_payload_conflict")
                details.setdefault("event_payload_conflicts", []).append(eid)
            continue

        if applied_event_checker is not None:
            try:
                raw_check = applied_event_checker(trec)
            except Exception as exc:  # noqa: BLE001
                event_summary["blocked_count"] += 1
                if "telemetry_verification_error" not in blocking_reasons:
                    blocking_reasons.append("telemetry_verification_error")
                details.setdefault("telemetry_errors", []).append(f"{eid}: {type(exc).__name__}: {exc}")
                continue
            outcome, info, _source = _verify_applied_event_result(
                trec,
                raw_check,
                expected_state_filename=expected_state_filename,
                expected_binding_id=expected_bid,
            )
            if outcome in ("already_applied_in_telemetry", "already_applied_by_proof"):
                if outcome == "already_applied_in_telemetry":
                    event_summary["already_applied_in_telemetry_count"] += 1
                else:
                    event_summary["already_applied_by_proof_count"] += 1
                event_summary["already_applied_event_ids"].append(eid)
                event_summary["proof_refs"][eid] = info
            elif outcome == "not_found":
                events_to_merge.append(deepcopy(trec))
            elif outcome == "mismatch":
                event_summary["blocked_count"] += 1
                if "telemetry_event_identity_mismatch" not in blocking_reasons:
                    blocking_reasons.append("telemetry_event_identity_mismatch")
                details.setdefault("telemetry_mismatches", []).append(f"{eid}: {info}")
            else:
                event_summary["blocked_count"] += 1
                if (
                    isinstance(raw_check, Mapping)
                    and raw_check.get("error_code") == "applied_events_source_drifted"
                ):
                    if "applied_events_source_drifted" not in blocking_reasons:
                        blocking_reasons.append("applied_events_source_drifted")
                    details["applied_events_source_drifted"] = info
                else:
                    if "telemetry_verification_error" not in blocking_reasons:
                        blocking_reasons.append("telemetry_verification_error")
                    details.setdefault("telemetry_errors", []).append(f"{eid}: {info}")
            continue

        t_chain = target_payload["chains"].get(jid)
        if t_chain is not None and trec["sequence_no"] <= t_chain["sequence_no"]:
            event_summary["blocked_count"] += 1
            if "requires_telemetry_event_id_proof" not in blocking_reasons:
                blocking_reasons.append("requires_telemetry_event_id_proof")
            details.setdefault("events_requiring_proof", []).append(eid)
            continue
        events_to_merge.append(deepcopy(trec))

    raw_temp_batches = temp_payload.get("admitted_batches")
    target_batches = list(target_payload.get("admitted_batches") or [])
    target_batches_set = set(target_batches)
    missing_temp_batches: List[str] = []
    if isinstance(raw_temp_batches, list) and raw_temp_batches:
        seen_missing: Set[str] = set()
        for batch_id in raw_temp_batches:
            if batch_id not in target_batches_set and batch_id not in seen_missing:
                missing_temp_batches.append(batch_id)
                seen_missing.add(batch_id)

    merged_text: Optional[str] = None
    if events_to_merge or missing_temp_batches:
        merged_state: Dict[str, Any] = deepcopy(target_payload)
        spliced_prefixes: Dict[str, List[Dict[str, Any]]] = {}
        appended_records: List[Dict[str, Any]] = []
        target_max_adm = max((r["admission_no"] for r in target_pending), default=0)

        if events_to_merge:
            target_pending_by_jid: Dict[str, List[Dict[str, Any]]] = {}
            for rec in target_pending:
                target_pending_by_jid.setdefault(rec["journey_id"], []).append(rec)
            merge_by_jid: Dict[str, List[Dict[str, Any]]] = {}
            for rec in events_to_merge:
                merge_by_jid.setdefault(rec["journey_id"], []).append(rec)

            for jid, j_records in merge_by_jid.items():
                j_records.sort(key=lambda r: (r["sequence_no"], r["admission_no"]))
                t_chain = target_payload["chains"].get(jid)
                if t_chain is None:
                    err = _check_contiguous_records(j_records)
                    if err is not None:
                        blocking_reasons.append("unmergeable_historical_event")
                        details.setdefault("merge_errors", []).append(err)
                        continue
                    appended_records.extend(j_records)
                    merged_state["chains"][jid] = _checkpoint_from_record(j_records[-1])
                    continue

                prefix_records = [r for r in j_records if r["sequence_no"] <= t_chain["sequence_no"]]
                suffix_records = [r for r in j_records if r["sequence_no"] > t_chain["sequence_no"]]
                chain_tenant_id = t_chain["correlation_envelope"].get("tenant_id")
                if any(
                    r["payload"]["correlation_envelope"].get("tenant_id") != chain_tenant_id
                    for r in (*prefix_records, *suffix_records)
                ):
                    if "event_tenant_mismatch" not in blocking_reasons:
                        blocking_reasons.append("event_tenant_mismatch")
                    details.setdefault("event_tenant_mismatches", []).append(
                        f"journey {jid} merge records tenant_id does not match target chain tenant_id {chain_tenant_id!r}"
                    )
                    continue

                if prefix_records:
                    fork_hit = any(
                        r["sequence_no"] == t_chain["sequence_no"] and r["event_id"] != t_chain["event_id"]
                        for r in prefix_records
                    )
                    if fork_hit:
                        blocking_reasons.append("chain_divergence_conflict")
                        details.setdefault("merge_errors", []).append(
                            f"journey {jid} diverged at sequence_no {t_chain['sequence_no']}"
                        )
                        continue
                    err = _check_contiguous_records(prefix_records)
                    if err is not None:
                        blocking_reasons.append("unmergeable_historical_event")
                        details.setdefault("merge_errors", []).append(err)
                        continue
                    t_j_pending = target_pending_by_jid.get(jid) or []
                    if t_j_pending:
                        earliest = t_j_pending[0]
                        if (
                            prefix_records[-1]["sequence_no"] + 1 != earliest["sequence_no"]
                            or earliest["payload"]["causal_parent_id"] != prefix_records[-1]["event_id"]
                        ):
                            blocking_reasons.append("unmergeable_historical_event")
                            details.setdefault("merge_errors", []).append(
                                f"historical prefix for journey {jid} does not attach cleanly to target pending sequence {earliest['sequence_no']}"
                            )
                            continue
                    else:
                        last_p = prefix_records[-1]
                        if (
                            last_p["sequence_no"] != t_chain["sequence_no"]
                            or last_p["event_id"] != t_chain["event_id"]
                            or not _json_exact_equal(
                                last_p["payload"]["correlation_envelope"],
                                t_chain["correlation_envelope"],
                            )
                        ):
                            blocking_reasons.append("unmergeable_historical_event")
                            details.setdefault("merge_errors", []).append(
                                f"historical prefix for journey {jid} does not match target chain checkpoint"
                            )
                            continue
                    spliced_prefixes[jid] = prefix_records

                if suffix_records:
                    err = _check_contiguous_records(suffix_records)
                    if err is not None:
                        blocking_reasons.append("unmergeable_historical_event")
                        details.setdefault("merge_errors", []).append(err)
                        continue
                    first_s = suffix_records[0]
                    if (
                        first_s["sequence_no"] != t_chain["sequence_no"] + 1
                        or first_s["payload"]["causal_parent_id"] != t_chain["event_id"]
                    ):
                        blocking_reasons.append("unmergeable_historical_event")
                        details.setdefault("merge_errors", []).append(
                            f"suffix for journey {jid} does not chain cleanly from target sequence {t_chain['sequence_no']}"
                        )
                        continue
                    appended_records.extend(suffix_records)
                    merged_state["chains"][jid] = _checkpoint_from_record(suffix_records[-1])

        if not blocking_reasons:
            if events_to_merge:
                new_pending: List[Dict[str, Any]] = []
                inserted_jids: Set[str] = set()
                for rec in merged_state["pending"]:
                    jid = rec["journey_id"]
                    if jid in spliced_prefixes and jid not in inserted_jids:
                        new_pending.extend(spliced_prefixes[jid])
                        inserted_jids.add(jid)
                    new_pending.append(rec)
                for jid, p_records in spliced_prefixes.items():
                    if jid not in inserted_jids:
                        new_pending.extend(p_records)
                        inserted_jids.add(jid)
                appended_records.sort(key=lambda r: (r["admission_no"], r["journey_id"], r["sequence_no"]))
                new_pending.extend(appended_records)

                if spliced_prefixes:
                    # Re-number cleanly while preserving exact causal/admission order.
                    for idx, rec in enumerate(new_pending, start=1):
                        rec["admission_no"] = idx
                else:
                    next_adm = max(int(target_payload["next_admission_no"]), target_max_adm + 1)
                    for rec in appended_records:
                        if rec["admission_no"] < next_adm:
                            rec["admission_no"] = next_adm
                        next_adm = rec["admission_no"] + 1
                    new_pending.sort(key=lambda r: r["admission_no"])

                merged_state["pending"] = new_pending

            max_assigned_adm = max((r["admission_no"] for r in merged_state["pending"]), default=0)
            merged_state["next_admission_no"] = max(
                int(target_payload["next_admission_no"]),
                int(temp_payload["next_admission_no"]),
                max_assigned_adm + 1,
            )

            if missing_temp_batches:
                merged_state["admitted_batches"] = [*target_batches, *missing_temp_batches]

            try:
                LifecycleTelemetryOutbox._validate_state(merged_state)
            except (TypeError, ValueError, KeyError) as exc:
                blocking_reasons.append("merged_state_validation_failed")
                details["merged_state_validation_failed"] = str(exc)
            else:
                merged_text = json.dumps(merged_state, sort_keys=True, allow_nan=False)
                merged_bytes = merged_text.encode("utf-8")
                event_summary["merged_count"] = len(events_to_merge)
                event_summary["merged_event_ids"] = [r["event_id"] for r in events_to_merge]
                event_summary["merged_admitted_batches"] = list(missing_temp_batches)
                plan["target_after"] = {
                    "bytes": len(merged_bytes),
                    "sha256": hashlib.sha256(merged_bytes).hexdigest(),
                    "pending_count": len(merged_state["pending"]),
                }

    if (
        PaperFleetReconciler._lstat_file_state(temp_path) != ("regular", temp_sig)
        or PaperFleetReconciler._lstat_file_state(target_path) != ("regular", target_sig)
    ):
        if "stat_changed_during_plan" not in blocking_reasons:
            blocking_reasons.append("stat_changed_during_plan")

    if applied_event_checker is not None:
        ok_proof_src, proof_src_err = _verify_applied_event_checker_sources(
            applied_event_checker
        )
        if not ok_proof_src:
            if "applied_events_source_drifted" not in blocking_reasons:
                blocking_reasons.append("applied_events_source_drifted")
            details["applied_events_source_drifted"] = (
                proof_src_err or "applied-events proof source drifted during planning"
            )

    if blocking_reasons:
        plan["action"] = "blocked"
        plan["eligible_for_apply"] = False
        return (plan, None)

    plan["eligible_for_apply"] = True
    if merged_text is not None:
        plan["action"] = "merge_and_unlink"
    elif parsed_temp["sha256"] == parsed_target["sha256"]:
        plan["action"] = "unlink_only_identical"
        plan["target_after"] = {
            "bytes": parsed_target["bytes"],
            "sha256": parsed_target["sha256"],
            "pending_count": len(target_pending),
        }
    else:
        plan["action"] = "unlink_only_all_accounted"
        plan["target_after"] = {
            "bytes": parsed_target["bytes"],
            "sha256": parsed_target["sha256"],
            "pending_count": len(target_pending),
        }
    return (plan, merged_text)


def plan_paper_outbox_temp_reconciliation(
    temp_path: Path,
    target_path: Path,
    *,
    min_age_seconds: float = ORPHAN_STALE_TEMP_MIN_AGE_SECONDS,
    now_ns: Optional[int] = None,
    desired_state: Optional[Mapping[str, Any]] = None,
    fleet_state: Optional[Mapping[str, Any]] = None,
    retirement_proof: Optional[Mapping[str, Any]] = None,
    applied_event_checker: Optional[Callable[[Mapping[str, Any]], Mapping[str, Any]]] = None,
    expected_tenant_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Read-only dry-run planner for reconciling a stale paper outbox ``.tmp`` file."""
    plan, _merged_text = _plan_paper_outbox_temp_reconciliation_internal(
        temp_path,
        target_path,
        min_age_seconds=min_age_seconds,
        now_ns=now_ns,
        desired_state=desired_state,
        fleet_state=fleet_state,
        retirement_proof=retirement_proof,
        applied_event_checker=applied_event_checker,
        expected_tenant_id=expected_tenant_id,
    )
    return plan


def _inspect_receipt(receipt_path: Path) -> Dict[str, Any]:
    kind, lsig = PaperFleetReconciler._lstat_file_state(receipt_path)
    if kind == "absent":
        return {"status": "absent", "payload": None, "error": None, "stat_sig": None, "sha256": None}
    if kind != "regular" or lsig is None:
        return {
            "status": "non_regular",
            "payload": None,
            "error": f"receipt path is not a regular non-symlink file: {receipt_path}",
            "stat_sig": None,
            "sha256": None,
        }
    opened = _open_regular_readonly(receipt_path)
    if opened is None:
        return {
            "status": "unreadable",
            "payload": None,
            "error": f"unable to read receipt file: {receipt_path}",
            "stat_sig": None,
            "sha256": None,
        }
    fd, finfo = opened
    try:
        if PaperFleetReconciler._stat_identity_sig(finfo) != lsig:
            return {
                "status": "stat_changed",
                "payload": None,
                "error": f"receipt file changed during open: {receipt_path}",
                "stat_sig": None,
                "sha256": None,
            }
        st, raw = _read_exact(fd, finfo.st_size)
        if st != "ok":
            return {
                "status": "unreadable",
                "payload": None,
                "error": f"short read on receipt file: {receipt_path}",
                "stat_sig": None,
                "sha256": None,
            }
        try:
            extra = os.read(fd, 1)
        except OSError as exc:
            return {
                "status": "unreadable",
                "payload": None,
                "error": f"trailing read failed on receipt file: {exc}",
                "stat_sig": None,
                "sha256": None,
            }
        if extra != b"" or not _fd_stat_unchanged(fd, finfo):
            return {
                "status": "stat_changed",
                "payload": None,
                "error": f"receipt file changed during read: {receipt_path}",
                "stat_sig": None,
                "sha256": None,
            }
    finally:
        os.close(fd)
    if PaperFleetReconciler._lstat_file_state(receipt_path) != ("regular", lsig):
        return {
            "status": "stat_changed",
            "payload": None,
            "error": f"receipt file changed after read: {receipt_path}",
            "stat_sig": None,
            "sha256": None,
        }
    try:
        payload = _strict_json_loads(raw)
    except (UnicodeDecodeError, ValueError, TypeError) as exc:
        return {
            "status": "invalid",
            "payload": None,
            "error": f"invalid receipt JSON: {exc}",
            "stat_sig": lsig,
            "sha256": hashlib.sha256(raw).hexdigest(),
        }
    if not isinstance(payload, dict):
        return {
            "status": "invalid",
            "payload": None,
            "error": "receipt JSON root must be an object",
            "stat_sig": lsig,
            "sha256": hashlib.sha256(raw).hexdigest(),
        }
    return {
        "status": "ok",
        "payload": payload,
        "error": None,
        "stat_sig": lsig,
        "sha256": hashlib.sha256(raw).hexdigest(),
    }


def _read_existing_receipt(receipt_path: Path) -> tuple[str, Optional[Dict[str, Any]], Optional[str]]:
    info = _inspect_receipt(receipt_path)
    return (info["status"], info["payload"], info["error"])


def _unlink_owned_staging_file(
    staging_path: Path,
    owned_inode: Optional[tuple[int, int]],
) -> None:
    if owned_inode is None:
        return
    try:
        info = os.lstat(staging_path)
    except OSError:
        return
    if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) != owned_inode:
        return
    with contextlib.suppress(OSError):
        os.unlink(staging_path)


def _write_all_bytes(fd: int, data: bytes) -> None:
    view = memoryview(data)
    written = 0
    while written < len(data):
        n = os.write(fd, view[written:])
        if n <= 0:
            raise OSError("short write to staging file")
        written += n


def _check_target_locks_intact(
    target_path: Path,
    held_locks: List[tuple[Path, int, tuple[int, int, int, int, int, int]]],
) -> bool:
    held_map = {lp: lsig for lp, _fd, lsig in held_locks}
    for lp in (
        target_path.with_name(f".{target_path.name}.lock"),
        target_path.with_name(f"{target_path.name}.lock"),
    ):
        if lp in held_map:
            if PaperFleetReconciler._lstat_file_state(lp) != ("regular", held_map[lp]):
                return False
        else:
            if PaperFleetReconciler._lstat_file_state(lp)[0] != "absent":
                return False
    return True


def _verify_pending_receipt_before_unlink(
    receipt_path: Path,
    expected_sig: tuple[int, int, int, int, int, int],
    expected_sha256: str,
    *,
    temp_path: Optional[Path] = None,
    target_path: Optional[Path] = None,
) -> tuple[bool, Optional[str]]:
    if PaperFleetReconciler._lstat_file_state(receipt_path) != ("regular", expected_sig):
        return (False, "receipt file identity changed")
    inspected = _inspect_receipt(receipt_path)
    if (
        inspected["status"] != "ok"
        or inspected["stat_sig"] != expected_sig
        or inspected["sha256"] != expected_sha256
        or not isinstance(inspected["payload"], Mapping)
        or inspected["payload"].get("unlink_status") != "pending_unlink"
    ):
        return (
            False,
            f"receipt failed pending_unlink identity/sha256 check (status={inspected['status']})",
        )
    if temp_path is not None and target_path is not None:
        ok_rec_schema, rec_schema_err = _validate_reconciliation_receipt(
            inspected["payload"],
            temp_path=temp_path,
            target_path=target_path,
            allowed_unlink_statuses={"pending_unlink"},
        )
        if not ok_rec_schema:
            return (
                False,
                f"receipt failed audit validation before unlink: {rec_schema_err}",
            )
    if PaperFleetReconciler._lstat_file_state(receipt_path) != ("regular", expected_sig):
        return (False, "receipt file identity drifted during verification")
    return (True, None)


def _check_pre_replace_fast_identities(
    *,
    temp_path: Path,
    target_path: Path,
    receipt_path: Path,
    expected_temp_sig: tuple[int, int, int, int, int, int],
    expected_target_sig: tuple[int, int, int, int, int, int],
    held_locks: List[tuple[Path, int, tuple[int, int, int, int, int, int]]],
    staging_path: Optional[Path] = None,
    expected_staging_sig: Optional[tuple[int, int, int, int, int, int]] = None,
    stat_changed_code: str = "stat_changed_before_replace",
) -> tuple[bool, Optional[str], Optional[str]]:
    if not _check_target_locks_intact(target_path, held_locks):
        return (False, "target_lock_changed", "target lock file changed during pre-replace verification")
    if PaperFleetReconciler._lstat_file_state(target_path) != ("regular", expected_target_sig):
        return (False, stat_changed_code, "target file identity changed during pre-replace verification")
    if PaperFleetReconciler._lstat_file_state(temp_path) != ("regular", expected_temp_sig):
        return (False, stat_changed_code, "temp file identity changed during pre-replace verification")
    if PaperFleetReconciler._lstat_file_state(receipt_path)[0] != "absent":
        return (False, "receipt_path_conflict", f"receipt already exists at {receipt_path}")
    if staging_path is not None and expected_staging_sig is not None:
        if PaperFleetReconciler._lstat_file_state(staging_path) != ("regular", expected_staging_sig):
            return (
                False,
                "staging_changed_before_replace",
                "owned staging file identity changed before replace",
            )
    return (True, None, None)


def _check_pre_unlink_fast_identities(
    *,
    temp_path: Path,
    target_path: Path,
    receipt_path: Path,
    expected_temp_sig: tuple[int, int, int, int, int, int],
    expected_target_sig: tuple[int, int, int, int, int, int],
    expected_receipt_sig: tuple[int, int, int, int, int, int],
    held_locks: List[tuple[Path, int, tuple[int, int, int, int, int, int]]],
) -> tuple[bool, Optional[str], Optional[str]]:
    if not _check_target_locks_intact(target_path, held_locks):
        return (False, "target_lock_changed", "target lock file changed during pre-unlink verification")
    if PaperFleetReconciler._lstat_file_state(target_path) != ("regular", expected_target_sig):
        return (False, "target_changed_before_unlink", "target file identity changed during pre-unlink verification")
    if PaperFleetReconciler._lstat_file_state(receipt_path) != ("regular", expected_receipt_sig):
        return (False, "receipt_changed_before_unlink", "receipt file identity changed during pre-unlink verification")
    if PaperFleetReconciler._lstat_file_state(temp_path) != ("regular", expected_temp_sig):
        return (False, "temp_changed_before_unlink", "temp file identity changed during pre-unlink verification")
    return (True, None, None)


@contextlib.contextmanager
def _archive_dir_guard(
    archive_dir: Path,
    *,
    blocking: bool = False,
) -> Any:
    """Acquire an advisory flock on ``archive_dir`` without creating it.

    Yields ``(ok, state, info)`` where ``state`` is one of:
    - ``"absent"``: ``archive_dir`` does not exist (``ok=True``, ``info=None``).
    - ``"locked"``: ``archive_dir`` is locked (``ok=True``, ``info=(fd, (st_dev, st_ino))``).
    - ``"contended"``: lock held by another caller (``ok=False``, ``info=message``).
    - ``"invalid"``: cannot stat/open/verify ``archive_dir`` (``ok=False``, ``info=message``).
    """
    try:
        os.lstat(archive_dir)
    except FileNotFoundError:
        yield (True, "absent", None)
        return
    except OSError as exc:
        yield (False, "invalid", f"cannot stat archive directory {archive_dir}: {exc}")
        return
    open_flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = -1
    locked = False
    try:
        try:
            fd = os.open(archive_dir, open_flags)
        except FileNotFoundError:
            yield (True, "absent", None)
            return
        except OSError as exc:
            yield (False, "invalid", f"cannot open archive directory {archive_dir}: {exc}")
            return
        mode = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
        try:
            fcntl.flock(fd, mode)
            locked = True
        except OSError as exc:
            if isinstance(exc, BlockingIOError) or exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                yield (False, "contended", "archive directory lock is currently held")
                return
            yield (False, "invalid", f"cannot lock archive directory {archive_dir}: {exc}")
            return
        try:
            finfo = os.fstat(fd)
            cur_stat = os.stat(archive_dir)
        except OSError as exc:
            yield (False, "invalid", f"cannot verify archive directory identity {archive_dir}: {exc}")
            return
        if not stat.S_ISDIR(finfo.st_mode) or (cur_stat.st_dev, cur_stat.st_ino) != (
            finfo.st_dev,
            finfo.st_ino,
        ):
            yield (False, "invalid", "archive directory identity changed while acquiring lock")
            return
        yield (True, "locked", (fd, (finfo.st_dev, finfo.st_ino)))
    finally:
        if fd >= 0:
            if locked:
                with contextlib.suppress(OSError):
                    fcntl.flock(fd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(fd)


def _stat_archive_dir_bounded(
    archive_dir: Path,
    *,
    expected_dir_dev_ino: Optional[tuple[int, int]] = None,
) -> tuple[Any, ...]:
    """Capture O(1) directory metadata for ``archive_dir`` (no scandir or reads)."""
    try:
        dir_lstat = os.lstat(archive_dir)
    except FileNotFoundError:
        if expected_dir_dev_ino is not None:
            return ("error", object())
        return ("absent",)
    except OSError:
        return ("error", object())
    if stat.S_ISLNK(dir_lstat.st_mode):
        try:
            dir_stat = os.stat(archive_dir)
        except OSError:
            return ("error", object())
    else:
        dir_stat = dir_lstat
    if not stat.S_ISDIR(dir_stat.st_mode):
        return ("error", object())
    if (
        expected_dir_dev_ino is not None
        and (dir_stat.st_dev, dir_stat.st_ino) != expected_dir_dev_ino
    ):
        return ("error", object())
    return (
        "dir",
        PaperFleetReconciler._stat_identity_sig(dir_lstat),
        PaperFleetReconciler._stat_identity_sig(dir_stat),
    )


def _verify_pre_unlink_state(
    *,
    temp_path: Path,
    target_path: Path,
    receipt_path: Path,
    expected_temp_sig: tuple[int, int, int, int, int, int],
    expected_target_sig: tuple[int, int, int, int, int, int],
    expected_target_sha256: str,
    expected_receipt_sig: tuple[int, int, int, int, int, int],
    expected_receipt_sha256: str,
    held_locks: List[tuple[Path, int, tuple[int, int, int, int, int, int]]],
) -> tuple[bool, Optional[str], Optional[str]]:
    if not _check_target_locks_intact(target_path, held_locks):
        return (False, "target_lock_changed", "target lock file changed before unlink")
    if PaperFleetReconciler._lstat_file_state(temp_path) != ("regular", expected_temp_sig):
        return (False, "temp_changed_before_unlink", "temp changed before unlink")
    ok_tgt, tgt_err = _verify_target_before_unlink(
        target_path,
        expected_target_sig,
        expected_target_sha256,
    )
    if not ok_tgt:
        return (False, "target_changed_before_unlink", tgt_err)
    ok_rec, rec_err = _verify_pending_receipt_before_unlink(
        receipt_path,
        expected_receipt_sig,
        expected_receipt_sha256,
        temp_path=temp_path,
        target_path=target_path,
    )
    if not ok_rec:
        return (False, "receipt_changed_before_unlink", rec_err)
    # Immediate post-verification recheck with zero file reads between here and os.unlink.
    return _check_pre_unlink_fast_identities(
        temp_path=temp_path,
        target_path=target_path,
        receipt_path=receipt_path,
        expected_temp_sig=expected_temp_sig,
        expected_target_sig=expected_target_sig,
        expected_receipt_sig=expected_receipt_sig,
        held_locks=held_locks,
    )


def _refresh_binding_protection(
    target_name: str,
    protection_state_provider: Callable[[], Mapping[str, Any]],
) -> tuple[bool, Optional[Dict[str, Any]], Optional[str], Optional[str]]:
    try:
        refreshed = protection_state_provider()
    except Exception as exc:  # noqa: BLE001
        return (
            False,
            None,
            "protection_refresh_failed",
            f"failed to refresh binding protection state: {type(exc).__name__}: {exc}",
        )
    if not isinstance(refreshed, Mapping):
        return (
            False,
            None,
            "protection_refresh_failed",
            "protection_state_provider returned non-mapping result",
        )
    errors = refreshed.get("errors")
    if errors:
        return (
            False,
            None,
            str(refreshed.get("error_code") or "protection_refresh_failed"),
            f"binding protection refresh failed: {errors}",
        )
    protection = classify_outbox_binding_protection(
        target_name,
        desired_state=refreshed.get("desired_state"),
        fleet_state=refreshed.get("fleet_state"),
        retirement_proof=refreshed.get("retirement_proof"),
    )
    if not protection["eligible"]:
        return (
            False,
            protection,
            str(protection["status"]),
            str(protection.get("reason") or protection["status"]),
        )
    ok_src, src_err = _verify_protection_source_file_identities(
        refreshed.get("source_file_identities")
    )
    if not ok_src:
        return (
            False,
            protection,
            "protection_source_drifted",
            src_err or "protection source file drifted during refresh",
        )
    src_checker = refreshed.get("source_identity_checker")
    if callable(src_checker):
        ok_chk, chk_err = src_checker()
        if not ok_chk:
            return (
                False,
                protection,
                "protection_source_drifted",
                chk_err or "protection source drifted during refresh",
            )
    return (True, protection, None, None)


def _acquire_existing_target_locks(
    target_path: Path,
) -> tuple[bool, List[tuple[Path, int, tuple[int, int, int, int, int, int]]], Optional[str]]:
    """Acquire non-blocking LOCK_EX on any existing regular target lock files without O_CREAT."""
    held: List[tuple[Path, int, tuple[int, int, int, int, int, int]]] = []
    open_flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    for lp in (
        target_path.with_name(f".{target_path.name}.lock"),
        target_path.with_name(f"{target_path.name}.lock"),
    ):
        kind, sig = PaperFleetReconciler._lstat_file_state(lp)
        if kind == "absent":
            continue
        if kind != "regular" or sig is None:
            _release_target_locks(held)
            return (False, [], "target_lock_unverifiable")
        fd = -1
        try:
            fd = os.open(lp, open_flags)
            finfo = os.fstat(fd)
            if not stat.S_ISREG(finfo.st_mode) or PaperFleetReconciler._stat_identity_sig(finfo) != sig:
                os.close(fd)
                _release_target_locks(held)
                return (False, [], "target_lock_changed")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if fd >= 0:
                os.close(fd)
            _release_target_locks(held)
            if isinstance(exc, BlockingIOError) or exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                return (False, [], "target_lock_contended")
            return (False, [], "target_lock_unverifiable")
        if PaperFleetReconciler._lstat_file_state(lp) != ("regular", sig):
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
            _release_target_locks(held)
            return (False, [], "target_lock_changed")
        held.append((lp, fd, sig))
    return (True, held, None)


def _release_target_locks(
    held: List[tuple[Path, int, tuple[int, int, int, int, int, int]]],
) -> None:
    for _lp, fd, _sig in reversed(held):
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(fd)


def _publish_receipt_no_clobber(
    receipt_path: Path,
    receipt: Mapping[str, Any],
) -> tuple[bool, Optional[str], Optional[str], Optional[tuple[int, int, int, int, int, int]], Optional[str]]:
    serialized = json.dumps(receipt, indent=2, sort_keys=True, allow_nan=False) + "\n"
    data = serialized.encode("utf-8")
    expected_sha = hashlib.sha256(data).hexdigest()
    try:
        receipt_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return (False, "receipt_write_failed", f"receipt directory create failed: {exc}", None, None)

    staging_path = receipt_path.parent / f".{receipt_path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    staging_flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
    )
    staging_fd = -1
    owned_inode: Optional[tuple[int, int]] = None
    with atomic_write_guard(receipt_path, blocking=False) as acquired:
        if not acquired:
            return (
                False,
                "archive_lock_contended",
                "unable to acquire archive directory guard before receipt publish",
                None,
                None,
            )
        try:
            staging_fd = os.open(staging_path, staging_flags, 0o600)
            st = os.fstat(staging_fd)
            owned_inode = (st.st_dev, st.st_ino)
            _write_all_bytes(staging_fd, data)
            os.fsync(staging_fd)
            post_fsync_st = os.fstat(staging_fd)
            if (
                not stat.S_ISREG(post_fsync_st.st_mode)
                or (post_fsync_st.st_dev, post_fsync_st.st_ino) != owned_inode
                or post_fsync_st.st_size != len(data)
            ):
                return (
                    False,
                    "receipt_write_failed",
                    "owned receipt staging file failed post-fsync identity/size check",
                    None,
                    None,
                )
            expected_staging_sig = PaperFleetReconciler._stat_identity_sig(post_fsync_st)
            os.close(staging_fd)
            staging_fd = -1
            verified_staging = _inspect_receipt(staging_path)
            if (
                verified_staging["status"] != "ok"
                or verified_staging["sha256"] != expected_sha
                or verified_staging["stat_sig"] != expected_staging_sig
                or owned_inode is None
                or (verified_staging["stat_sig"][0], verified_staging["stat_sig"][1]) != owned_inode
            ):
                return (
                    False,
                    "receipt_write_failed",
                    "owned receipt staging file failed pre-publish content/sha256 verification",
                    None,
                    None,
                )
            if PaperFleetReconciler._lstat_file_state(staging_path) != ("regular", expected_staging_sig):
                return (
                    False,
                    "receipt_write_failed",
                    "owned receipt staging file identity changed before publish",
                    None,
                    None,
                )
            try:
                os.link(staging_path, receipt_path)
            except FileExistsError:
                return (
                    False,
                    "receipt_path_conflict",
                    f"receipt already exists at {receipt_path}",
                    None,
                    None,
                )
        except OSError as exc:
            return (False, "receipt_write_failed", f"receipt publish failed: {exc}", None, None)
        finally:
            if staging_fd >= 0:
                with contextlib.suppress(OSError):
                    os.close(staging_fd)
            _unlink_owned_staging_file(staging_path, owned_inode)

        try:
            _fsync_dir(receipt_path.parent)
        except OSError as exc:
            return (False, "receipt_write_failed", f"receipt directory fsync failed: {exc}", None, None)

    inspected = _inspect_receipt(receipt_path)
    if (
        inspected["status"] != "ok"
        or inspected["sha256"] != expected_sha
        or inspected["stat_sig"] is None
        or owned_inode is None
        or (inspected["stat_sig"][0], inspected["stat_sig"][1]) != owned_inode
    ):
        return (
            False,
            "receipt_write_failed",
            "receipt durability read-back verification failed",
            None,
            None,
        )
    return (True, None, None, inspected["stat_sig"], expected_sha)


def _finalize_receipt_conditional(
    receipt_path: Path,
    updated_receipt: Mapping[str, Any],
    expected_pending_sig: tuple[int, int, int, int, int, int],
    expected_pending_sha256: str,
    *,
    pre_replace_check: Optional[Callable[[], tuple[bool, Optional[str], Optional[str]]]] = None,
    archive_lock_held: bool = False,
) -> tuple[bool, Optional[str], Optional[str]]:
    serialized = json.dumps(updated_receipt, indent=2, sort_keys=True, allow_nan=False) + "\n"
    data = serialized.encode("utf-8")
    expected_final_sha = hashlib.sha256(data).hexdigest()
    try:
        receipt_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return (False, "receipt_finalize_failed", f"receipt directory create failed: {exc}")

    guard_ctx = (
        contextlib.nullcontext(True)
        if archive_lock_held
        else atomic_write_guard(receipt_path, blocking=True)
    )
    with guard_ctx as acquired:
        if not acquired:
            return (False, "receipt_finalize_failed", "unable to acquire receipt directory guard")
        ok_rec, rec_err = _verify_pending_receipt_before_unlink(
            receipt_path,
            expected_pending_sig,
            expected_pending_sha256,
        )
        if not ok_rec:
            return (
                False,
                "receipt_changed_before_finalize",
                rec_err or "pending receipt changed before conditional finalize",
            )

        staging_path = receipt_path.parent / f".{receipt_path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        staging_flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
        )
        staging_fd = -1
        owned_inode: Optional[tuple[int, int]] = None
        staging_replaced = False
        try:
            staging_fd = os.open(staging_path, staging_flags, 0o600)
            st = os.fstat(staging_fd)
            owned_inode = (st.st_dev, st.st_ino)
            _write_all_bytes(staging_fd, data)
            os.fsync(staging_fd)
            post_fsync_st = os.fstat(staging_fd)
            if (
                not stat.S_ISREG(post_fsync_st.st_mode)
                or (post_fsync_st.st_dev, post_fsync_st.st_ino) != owned_inode
                or post_fsync_st.st_size != len(data)
            ):
                return (
                    False,
                    "receipt_finalize_failed",
                    "owned receipt staging file failed post-fsync identity/size check",
                )
            expected_staging_sig = PaperFleetReconciler._stat_identity_sig(post_fsync_st)
            os.close(staging_fd)
            staging_fd = -1
            verified_staging = _inspect_receipt(staging_path)
            if (
                verified_staging["status"] != "ok"
                or verified_staging["sha256"] != expected_final_sha
                or verified_staging["stat_sig"] != expected_staging_sig
                or owned_inode is None
                or (verified_staging["stat_sig"][0], verified_staging["stat_sig"][1]) != owned_inode
                or not isinstance(verified_staging["payload"], Mapping)
                or verified_staging["payload"].get("unlink_status") != "unlinked"
            ):
                return (
                    False,
                    "receipt_finalize_failed",
                    "owned receipt staging file failed pre-replace content/sha256 verification",
                )
            if PaperFleetReconciler._lstat_file_state(receipt_path) != ("regular", expected_pending_sig):
                return (
                    False,
                    "receipt_changed_before_finalize",
                    "receipt changed before conditional finalize",
                )
            if PaperFleetReconciler._lstat_file_state(staging_path) != ("regular", expected_staging_sig):
                return (
                    False,
                    "receipt_finalize_failed",
                    "owned receipt staging file identity changed before replace",
                )
            if pre_replace_check is not None:
                ok_pre, pre_code, pre_err = pre_replace_check()
                if not ok_pre:
                    return (
                        False,
                        pre_code or "receipt_changed_before_finalize",
                        pre_err or "pre-replace check failed before conditional finalize",
                    )
                if PaperFleetReconciler._lstat_file_state(staging_path) != ("regular", expected_staging_sig):
                    return (
                        False,
                        "receipt_finalize_failed",
                        "owned receipt staging file identity changed before replace",
                    )
            os.replace(staging_path, receipt_path)
            staging_replaced = True
            _fsync_dir(receipt_path.parent)
        except OSError as exc:
            return (False, "receipt_finalize_failed", f"receipt finalize failed: {exc}")
        finally:
            if staging_fd >= 0:
                with contextlib.suppress(OSError):
                    os.close(staging_fd)
            if not staging_replaced:
                _unlink_owned_staging_file(staging_path, owned_inode)

    inspected = _inspect_receipt(receipt_path)
    if (
        inspected["status"] != "ok"
        or inspected["sha256"] != expected_final_sha
        or inspected["stat_sig"] is None
        or owned_inode is None
        or (inspected["stat_sig"][0], inspected["stat_sig"][1]) != owned_inode
    ):
        return (False, "receipt_finalize_failed", "receipt finalize read-back verification failed")
    return (True, None, None)


def _is_lower_sha256(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(ch in "0123456789abcdef" for ch in value)
    )


_VALID_RECONCILIATION_ACTIONS = frozenset(
    {"merge_and_unlink", "unlink_only_identical", "unlink_only_all_accounted"}
)
_VALID_VERIFIED_PROTECTION_STATUSES = frozenset(
    {"verified_retired", "verified_retired_by_proof"}
)


def _validate_event_id_list(value: Any, *, field_name: str, expected_count: int) -> tuple[Optional[Set[str]], Optional[str]]:
    if not isinstance(value, list):
        return (None, f"receipt event_summary.{field_name} must be a list")
    seen: Set[str] = set()
    for item in value:
        if not isinstance(item, str) or not item.strip() or item != item.strip():
            return (None, f"receipt event_summary.{field_name} contains invalid event_id")
        if item in seen:
            return (None, f"receipt event_summary.{field_name} contains duplicate event_id {item!r}")
        seen.add(item)
    if len(seen) != expected_count:
        return (
            None,
            f"receipt event_summary.{field_name} length {len(seen)} != expected {expected_count}",
        )
    return (seen, None)


def _validate_reconciliation_receipt(
    receipt: Any,
    *,
    temp_path: Union[str, Path],
    target_path: Union[str, Path],
    allowed_unlink_statuses: Set[str],
) -> tuple[bool, Optional[str]]:
    canon_temp, temp_path_err = _canonicalize_leaf_path_strict(temp_path)
    if temp_path_err is not None or canon_temp is None:
        return (False, temp_path_err or "invalid temp_path")
    canon_target, target_path_err = _canonicalize_leaf_path_strict(target_path)
    if target_path_err is not None or canon_target is None:
        return (False, target_path_err or "invalid target_path")
    temp_path = canon_temp
    target_path = canon_target
    if not isinstance(receipt, Mapping):
        return (False, "receipt must be a JSON object")
    if receipt.get("schema_version") != OUTBOX_TEMP_RECONCILIATION_RECEIPT_SCHEMA:
        return (False, "receipt schema_version mismatch")
    raw_rec_temp = receipt.get("temp_path")
    raw_rec_target = receipt.get("target_path")
    if (
        not isinstance(raw_rec_temp, str)
        or not isinstance(raw_rec_target, str)
        or _raw_path_has_final_dot_or_sep(raw_rec_temp)
        or _raw_path_has_final_dot_or_sep(raw_rec_target)
        or not Path(raw_rec_temp).is_absolute()
        or not Path(raw_rec_target).is_absolute()
    ):
        return (False, "receipt temp_path and target_path must be absolute canonical leaf paths")
    if raw_rec_temp != str(temp_path) or raw_rec_target != str(target_path):
        return (False, "receipt temp_path or target_path mismatch")
    op_auth = receipt.get("operator_authorization")
    if not isinstance(op_auth, str) or not op_auth.strip():
        return (False, "receipt missing valid operator_authorization")
    reconciled_at = receipt.get("reconciled_at")
    if not isinstance(reconciled_at, str) or not reconciled_at.strip():
        return (False, "receipt missing valid reconciled_at")
    action = receipt.get("action")
    if not isinstance(action, str) or action not in _VALID_RECONCILIATION_ACTIONS:
        return (False, f"receipt has invalid action: {action!r}")
    age_seconds = receipt.get("age_seconds")
    if not _is_finite_non_negative_number(age_seconds):
        return (False, f"receipt has invalid age_seconds: {_format_invalid_age_value(age_seconds)}")
    unlink_status = receipt.get("unlink_status")
    if not isinstance(unlink_status, str) or unlink_status not in allowed_unlink_statuses:
        return (False, f"receipt unlink_status {unlink_status!r} not allowed")
    if unlink_status == "unlinked":
        unlinked_at = receipt.get("unlinked_at")
        if not isinstance(unlinked_at, str) or not unlinked_at.strip():
            return (False, "receipt with unlink_status='unlinked' missing valid unlinked_at")
    elif unlink_status == "pending_unlink":
        if "unlinked_at" not in receipt or receipt["unlinked_at"] is not None:
            return (False, "receipt with unlink_status='pending_unlink' must have unlinked_at=null")

    if not target_path.name.endswith(".lifecycle-outbox.json"):
        return (False, "target_path is not a lifecycle outbox filename")
    expected_state_filename = target_path.name[: -len(".lifecycle-outbox.json")]
    bp = receipt.get("binding_protection")
    if not isinstance(bp, Mapping):
        return (False, "receipt missing valid binding_protection object")
    if bp.get("eligible") is not True:
        return (False, "receipt binding_protection.eligible must be true")
    bp_status = bp.get("status")
    if not isinstance(bp_status, str) or bp_status not in _VALID_VERIFIED_PROTECTION_STATUSES:
        return (False, f"receipt binding_protection.status invalid: {bp_status!r}")
    bp_bid = bp.get("binding_id")
    if not isinstance(bp_bid, str) or not bp_bid.strip() or bp_bid != bp_bid.strip():
        return (False, "receipt binding_protection missing valid binding_id")
    if _binding_state_filename(bp_bid) != expected_state_filename:
        return (False, "receipt binding_protection.binding_id does not match target filename")
    bp_alias_err = _validate_optional_binding_aliases(
        bp,
        expected_binding_id=bp_bid,
        field_label="receipt.binding_protection",
        allow_null_values=False,
    )
    if bp_alias_err is not None:
        return (False, bp_alias_err)
    rec_alias_err = _validate_optional_binding_aliases(
        receipt,
        expected_binding_id=bp_bid,
        field_label="receipt",
        allow_null_values=False,
    )
    if rec_alias_err is not None:
        return (False, rec_alias_err)
    rec_scope_err = _validate_paper_scope_fields(receipt, label="receipt")
    if rec_scope_err is not None:
        return (False, rec_scope_err)
    bp_scope_err = _validate_paper_scope_fields(bp, label="receipt.binding_protection")
    if bp_scope_err is not None:
        return (False, bp_scope_err)
    rec_health_err = _validate_protection_evidence_health(
        receipt,
        label="receipt",
        check_root_status=False,
        require_retired_flags=True,
        allow_null_last_error=False,
    )
    if rec_health_err is not None:
        return (False, rec_health_err)
    bp_health_err = _validate_protection_evidence_health(
        bp,
        label="receipt.binding_protection",
        check_root_status=False,
        require_retired_flags=True,
        allow_null_last_error=False,
        allowed_root_retired_statuses=_VALID_VERIFIED_PROTECTION_STATUSES,
    )
    if bp_health_err is not None:
        return (False, bp_health_err)
    _receipt_tid, rt_err = _extract_receipt_tenant_id(receipt)
    if rt_err is not None:
        return (False, rt_err)

    for snap_key in ("temp_before", "target_before", "target_after"):
        snap = receipt.get(snap_key)
        if not isinstance(snap, Mapping):
            return (False, f"receipt missing valid {snap_key} snapshot")
        if type(snap.get("bytes")) is not int or snap["bytes"] <= 0:
            return (False, f"receipt {snap_key}.bytes must be a positive integer")
        if not _is_lower_sha256(snap.get("sha256")):
            return (False, f"receipt {snap_key}.sha256 must be 64-char lowercase hex")
    temp_before = receipt["temp_before"]
    target_before = receipt["target_before"]
    target_after = receipt["target_after"]
    if type(target_after.get("pending_count")) is not int or target_after["pending_count"] < 0:
        return (False, "receipt target_after.pending_count must be a non-negative integer")

    if action == "unlink_only_identical":
        if (
            temp_before["sha256"] != target_before["sha256"]
            or target_before["sha256"] != target_after["sha256"]
            or target_before["bytes"] != target_after["bytes"]
        ):
            return (False, "receipt unlink_only_identical snapshots do not match")
    elif action == "unlink_only_all_accounted":
        if (
            target_before["sha256"] != target_after["sha256"]
            or target_before["bytes"] != target_after["bytes"]
        ):
            return (False, "receipt unlink_only_all_accounted target snapshots do not match")

    summary = receipt.get("event_summary")
    if not isinstance(summary, Mapping):
        return (False, "receipt missing valid event_summary object")
    int_fields = (
        "temp_pending_count",
        "target_pending_count",
        "already_in_target_count",
        "already_applied_in_telemetry_count",
        "already_applied_by_proof_count",
        "merged_count",
        "blocked_count",
    )
    for field in int_fields:
        val = summary.get(field)
        if type(val) is not int or val < 0:
            return (False, f"receipt event_summary.{field} must be a non-negative integer")
    if summary["blocked_count"] != 0:
        return (False, "receipt event_summary.blocked_count must be 0")

    in_target_ids, err = _validate_event_id_list(
        summary.get("already_in_target_event_ids"),
        field_name="already_in_target_event_ids",
        expected_count=summary["already_in_target_count"],
    )
    if err is not None or in_target_ids is None:
        return (False, err or "invalid already_in_target_event_ids")
    expected_applied_count = (
        summary["already_applied_in_telemetry_count"] + summary["already_applied_by_proof_count"]
    )
    applied_ids, err = _validate_event_id_list(
        summary.get("already_applied_event_ids"),
        field_name="already_applied_event_ids",
        expected_count=expected_applied_count,
    )
    if err is not None or applied_ids is None:
        return (False, err or "invalid already_applied_event_ids")
    merged_ids, err = _validate_event_id_list(
        summary.get("merged_event_ids"),
        field_name="merged_event_ids",
        expected_count=summary["merged_count"],
    )
    if err is not None or merged_ids is None:
        return (False, err or "invalid merged_event_ids")

    if (in_target_ids & applied_ids) or (in_target_ids & merged_ids) or (applied_ids & merged_ids):
        return (False, "receipt event_summary event_id sets must be pairwise disjoint")

    proof_refs = summary.get("proof_refs")
    if not isinstance(proof_refs, Mapping):
        return (False, "receipt event_summary.proof_refs must be a JSON object")
    for pk, pv in proof_refs.items():
        if not isinstance(pk, str) or not pk.strip() or pk != pk.strip():
            return (False, "receipt event_summary.proof_refs contains invalid key")
        if not isinstance(pv, str) or not pv.strip() or pv != pv.strip():
            return (False, f"receipt event_summary.proof_refs[{pk!r}] must be a non-empty string")
    if set(proof_refs.keys()) != applied_ids:
        return (False, "receipt event_summary.proof_refs keys must match already_applied_event_ids")

    merged_admitted_batches: List[str] = []
    if "merged_admitted_batches" in summary:
        raw_merged_batches = summary["merged_admitted_batches"]
        if not isinstance(raw_merged_batches, list):
            return (False, "receipt event_summary.merged_admitted_batches must be a list")
        seen_mb: Set[str] = set()
        for batch_id in raw_merged_batches:
            if not isinstance(batch_id, str) or not batch_id:
                return (False, "receipt event_summary.merged_admitted_batches contains invalid batch_id")
            if batch_id in seen_mb:
                return (False, f"receipt event_summary.merged_admitted_batches contains duplicate batch_id {batch_id!r}")
            seen_mb.add(batch_id)
            merged_admitted_batches.append(batch_id)

    accounted_temp = (
        summary["already_in_target_count"]
        + summary["already_applied_in_telemetry_count"]
        + summary["already_applied_by_proof_count"]
        + summary["merged_count"]
    )
    if accounted_temp != summary["temp_pending_count"]:
        return (False, "receipt event_summary counts do not sum to temp_pending_count")
    if summary["target_pending_count"] + summary["merged_count"] != target_after["pending_count"]:
        return (False, "receipt event_summary target_pending_count + merged_count != target_after.pending_count")
    if action == "merge_and_unlink":
        if summary["merged_count"] <= 0 and not merged_admitted_batches:
            return (False, "receipt merge_and_unlink requires merged_count > 0 or merged_admitted_batches")
        if summary["merged_count"] == 0 and target_before["sha256"] == target_after["sha256"]:
            return (False, "receipt merge_and_unlink with merged_count == 0 must update target snapshot")
    elif summary["merged_count"] != 0 or merged_admitted_batches:
        return (False, f"receipt {action} requires merged_count == 0 and empty merged_admitted_batches")
    return (True, None)


_RECEIPT_SIGNATURE_KEYS = frozenset(
    {
        "temp_path",
        "target_path",
        "unlink_status",
        "unlinked_at",
        "temp_before",
        "target_before",
        "target_after",
        "event_summary",
        "binding_protection",
        "operator_authorization",
        "reconciled_at",
    }
)


def _is_accepted_receipt_filename(name: str) -> bool:
    if not name or name in (".", "..") or os.sep in name:
        return False
    if os.altsep and os.altsep in name:
        return False
    return name.endswith(".json") and name != ".json"


def _classify_receipt_path_root(
    raw_path: Any,
    state_root: Path,
    resolved_state_root: Path,
    state_root_dev_ino: tuple[int, int],
) -> tuple[str, Optional[Path], Optional[str]]:
    if not isinstance(raw_path, str) or not raw_path.strip():
        return ("missing", None, "path is missing or empty")
    if "\x00" in raw_path:
        return ("unresolvable", None, f"path contains NUL byte: {raw_path!r}")
    if not Path(raw_path).is_absolute():
        return ("relative", None, f"path is relative: {raw_path!r}")
    canon_path, err = _canonicalize_leaf_path_strict(raw_path, allow_missing_parent=False)
    if err is not None or canon_path is None:
        return ("unresolvable", None, err or f"cannot resolve path: {raw_path!r}")
    if canon_path.parent in (state_root, resolved_state_root):
        return ("in_root", canon_path, None)
    try:
        parent_st = os.stat(canon_path.parent)
    except OSError as exc:
        return ("unresolvable", None, f"cannot stat parent directory {canon_path.parent!r}: {exc}")
    if not stat.S_ISDIR(parent_st.st_mode):
        return ("unresolvable", None, f"parent path is not a directory: {canon_path.parent!r}")
    if (parent_st.st_dev, parent_st.st_ino) == state_root_dev_ino:
        return ("in_root", canon_path, None)
    return ("verified_foreign", canon_path, None)


def _path_parent_matches_root(path: Union[str, Path], state_root: Path, resolved_state_root: Path) -> bool:
    try:
        raw_str = os.fspath(path)
    except TypeError:
        return False
    try:
        sr_st = os.stat(resolved_state_root)
    except OSError:
        return False
    if not stat.S_ISDIR(sr_st.st_mode):
        return False
    cls, _canon, _err = _classify_receipt_path_root(
        raw_str,
        state_root,
        resolved_state_root,
        (sr_st.st_dev, sr_st.st_ino),
    )
    return cls == "in_root"


def _extract_leaf_for_attribution(raw_path: Any) -> Optional[str]:
    if not isinstance(raw_path, str) or not raw_path.strip() or "\x00" in raw_path:
        return None
    s = raw_path.replace(os.altsep, os.sep) if os.altsep else raw_path
    parts = s.split(os.sep)
    while parts and parts[-1] in ("", "."):
        parts.pop()
    if not parts:
        return None
    leaf = parts[-1]
    if leaf in ("", ".", ".."):
        return None
    return leaf


def _collect_plausible_affected_keys(
    payload: Mapping[str, Any],
    entry_name: str,
    resolved_state_root: Path,
    *,
    temp_cls: str,
    temp_canon: Optional[Path],
    raw_temp_path: Any,
    target_cls: str,
    target_canon: Optional[Path],
    raw_target_path: Any,
) -> tuple[Set[Path], Set[Path], bool]:
    plausible_temps: Set[Path] = set()
    plausible_targets: Set[Path] = set()

    temp_leaf = temp_canon.name if temp_canon is not None else _extract_leaf_for_attribution(raw_temp_path)
    if temp_leaf is not None:
        if temp_cls in ("in_root", "relative", "unresolvable"):
            plausible_temps.add(resolved_state_root / temp_leaf)
        if temp_cls == "in_root" and temp_canon is not None:
            plausible_temps.add(temp_canon)
        inferred_from_temp = extract_stale_temp_target(temp_leaf, _RETIRED_BINDING_STORE_RE)
        if inferred_from_temp and inferred_from_temp.endswith(".lifecycle-outbox.json"):
            plausible_targets.add(resolved_state_root / inferred_from_temp)

    target_leaf = (
        target_canon.name if target_canon is not None else _extract_leaf_for_attribution(raw_target_path)
    )
    if target_leaf is not None and target_leaf.endswith(".lifecycle-outbox.json"):
        plausible_targets.add(resolved_state_root / target_leaf)
        if target_cls == "in_root" and target_canon is not None:
            plausible_targets.add(target_canon)

    def _add_binding_alias_targets(container: Mapping[str, Any]) -> None:
        for bid_key in ("binding_id", "runtime_binding_id"):
            alias_bid = container.get(bid_key)
            if (
                isinstance(alias_bid, str)
                and alias_bid.strip()
                and alias_bid == alias_bid.strip()
                and "\x00" not in alias_bid
            ):
                plausible_targets.add(
                    resolved_state_root / f"{_binding_state_filename(alias_bid)}.lifecycle-outbox.json"
                )
        alias_sf = container.get("state_filename")
        if (
            isinstance(alias_sf, str)
            and alias_sf.strip()
            and alias_sf == alias_sf.strip()
            and "\x00" not in alias_sf
            and alias_sf not in (".", "..")
            and os.sep not in alias_sf
            and not (os.altsep and os.altsep in alias_sf)
        ):
            sf_name = (
                alias_sf
                if alias_sf.endswith(".lifecycle-outbox.json")
                else f"{alias_sf}.lifecycle-outbox.json"
            )
            plausible_targets.add(resolved_state_root / sf_name)

    def _walk_scope_alias_targets(root_container: Mapping[str, Any]) -> None:
        queue: List[tuple[Mapping[str, Any], int]] = [(root_container, 0)]
        seen_ids: Set[int] = {id(root_container)}
        q_idx = 0
        while q_idx < len(queue):
            cur, depth = queue[q_idx]
            q_idx += 1
            _add_binding_alias_targets(cur)
            if depth >= _MAX_SCOPE_CONTAINER_DEPTH:
                continue
            for sub_key in _SCOPE_CONTAINER_KEYS:
                sub = cur.get(sub_key)
                if isinstance(sub, Mapping):
                    sub_id = id(sub)
                    if sub_id not in seen_ids:
                        seen_ids.add(sub_id)
                        queue.append((sub, depth + 1))

    bp = payload.get("binding_protection")
    if isinstance(bp, Mapping):
        _walk_scope_alias_targets(bp)

    _walk_scope_alias_targets(payload)

    if entry_name.endswith(".receipt.json"):
        stem = entry_name[: -len(".receipt.json")]
        dot_idx = stem.rfind(".")
        if (
            dot_idx > 0
            and len(stem) - dot_idx - 1 == 12
            and all(ch in "0123456789abcdef" for ch in stem[dot_idx + 1 :])
        ):
            stem = stem[:dot_idx]
        extracted_from_name = extract_stale_temp_target(stem, _RETIRED_BINDING_STORE_RE)
        if extracted_from_name and extracted_from_name.endswith(".lifecycle-outbox.json"):
            plausible_temps.add(resolved_state_root / stem)
            plausible_targets.add(resolved_state_root / extracted_from_name)

    plausible_outbox_targets = {
        p for p in plausible_targets if p.name.endswith(".lifecycle-outbox.json")
    }
    needs_block_all = (
        (not plausible_outbox_targets)
        or (temp_cls == "unresolvable" and _extract_leaf_for_attribution(raw_temp_path) is None)
        or (target_cls == "unresolvable" and _extract_leaf_for_attribution(raw_target_path) is None)
    )
    return (plausible_temps, plausible_targets, needs_block_all)


def _deterministic_receipt_path(receipt_dir: Path, temp_path: Union[str, Path]) -> Path:
    canonical_temp = _canonicalize_leaf_path(temp_path)
    digest = hashlib.sha256(str(canonical_temp).encode("utf-8")).hexdigest()[:12]
    safe_name = canonical_temp.name.replace(os.sep, "_")
    return receipt_dir / f"{safe_name}.{digest}.receipt.json"


def _discover_pending_receipt_candidates(
    receipt_dir: Path,
    state_root: Path,
    *,
    discovered_temp_paths: Set[Path],
    explicit_receipt_path: Optional[Path] = None,
    excluded_input_paths: Optional[Set[Path]] = None,
) -> Dict[str, Any]:
    """Scan ``receipt_dir`` for pending, malformed, or contradictory receipts.

    Uses the unified accepted receipt filename predicate (``*.json``) and does
    NOT skip leading-dot filenames because sweep-compatible staging temp names
    start with ``.`` and their deterministic receipt names match.
    """
    pending_candidates: List[tuple[Path, Path, Path, bool]] = []
    pending_temp_keys: Dict[Path, str] = {}
    pending_target_keys: Dict[Path, str] = {}
    unresolved_results: List[Dict[str, Any]] = []
    unresolved_temp_keys: Dict[Path, str] = {}
    unresolved_target_keys: Dict[Path, str] = {}
    block_all_reason: Optional[str] = None
    block_all_code: Optional[str] = None
    explicit_receipt_info: Optional[Dict[str, Any]] = None

    def _result() -> Dict[str, Any]:
        pending_candidates.sort(
            key=lambda item: (1 if item[3] else 0, str(item[1]), item[2].name)
        )
        return {
            "pending_candidates": pending_candidates,
            "pending_temp_keys": pending_temp_keys,
            "pending_target_keys": pending_target_keys,
            "unresolved_results": unresolved_results,
            "unresolved_temp_keys": unresolved_temp_keys,
            "unresolved_target_keys": unresolved_target_keys,
            "block_all_reason": block_all_reason,
            "block_all_code": block_all_code,
            "explicit_receipt_info": explicit_receipt_info,
        }

    def _record_block_all(code: str, msg: str) -> None:
        nonlocal block_all_reason, block_all_code
        if block_all_reason is None:
            block_all_reason = msg
            block_all_code = code

    if _raw_dir_has_final_dot_component(os.fspath(state_root)):
        msg = f"invalid state_root path: {state_root!r}"
        _record_block_all("invalid_state_root", msg)
        unresolved_results.append(
            {
                "status": "blocked",
                "action": "blocked",
                "eligible_for_apply": False,
                "receipt_path": str(receipt_dir),
                "blocking_reasons": ["invalid_state_root"],
                "details": {"invalid_state_root": msg},
            }
        )
        return _result()

    resolved_state_root, state_root_err = _resolve_dir_path_filesystem_order(
        state_root,
        allow_missing_tail=False,
    )
    if state_root_err is not None or resolved_state_root is None:
        msg = state_root_err or f"invalid state_root path: {state_root!r}"
        _record_block_all("invalid_state_root", msg)
        unresolved_results.append(
            {
                "status": "blocked",
                "action": "blocked",
                "eligible_for_apply": False,
                "receipt_path": str(receipt_dir),
                "blocking_reasons": ["invalid_state_root"],
                "details": {"invalid_state_root": msg},
            }
        )
        return _result()
    try:
        state_root_st = os.stat(resolved_state_root)
    except OSError as exc:
        msg = f"cannot stat resolved state_root {resolved_state_root!r}: {exc}"
        _record_block_all("invalid_state_root", msg)
        unresolved_results.append(
            {
                "status": "blocked",
                "action": "blocked",
                "eligible_for_apply": False,
                "receipt_path": str(receipt_dir),
                "blocking_reasons": ["invalid_state_root"],
                "details": {"invalid_state_root": msg},
            }
        )
        return _result()
    if not stat.S_ISDIR(state_root_st.st_mode):
        msg = f"resolved state_root is not a directory: {resolved_state_root!r}"
        _record_block_all("invalid_state_root", msg)
        unresolved_results.append(
            {
                "status": "blocked",
                "action": "blocked",
                "eligible_for_apply": False,
                "receipt_path": str(receipt_dir),
                "blocking_reasons": ["invalid_state_root"],
                "details": {"invalid_state_root": msg},
            }
        )
        return _result()
    state_root_dev_ino = (state_root_st.st_dev, state_root_st.st_ino)

    if _raw_dir_has_final_dot_component(os.fspath(receipt_dir)):
        msg = f"--receipt-dir must not end with a dot component: {receipt_dir!r}"
        _record_block_all("receipt_dir_invalid", msg)
        unresolved_results.append(
            {
                "status": "blocked",
                "action": "blocked",
                "eligible_for_apply": False,
                "receipt_path": str(receipt_dir),
                "blocking_reasons": ["receipt_dir_invalid"],
                "details": {"receipt_dir_invalid": msg},
            }
        )
        return _result()

    resolved_receipt_dir, receipt_dir_err = _resolve_dir_path_filesystem_order(
        receipt_dir,
        allow_missing_tail=True,
    )
    if receipt_dir_err is not None or resolved_receipt_dir is None:
        msg = receipt_dir_err or f"--receipt-dir is invalid: {receipt_dir!r}"
        _record_block_all("receipt_dir_invalid", msg)
        unresolved_results.append(
            {
                "status": "blocked",
                "action": "blocked",
                "eligible_for_apply": False,
                "receipt_path": str(receipt_dir),
                "blocking_reasons": ["receipt_dir_invalid"],
                "details": {"receipt_dir_invalid": msg},
            }
        )
        return _result()

    if _is_path_within(receipt_dir, resolved_state_root) or _is_path_within(
        resolved_receipt_dir, resolved_state_root
    ):
        msg = f"receipt_dir {receipt_dir} must be outside state root {resolved_state_root}"
        _record_block_all("receipt_path_inside_state_root", msg)
        unresolved_results.append(
            {
                "status": "blocked",
                "action": "blocked",
                "eligible_for_apply": False,
                "receipt_path": str(receipt_dir),
                "blocking_reasons": ["receipt_path_inside_state_root"],
                "details": {"receipt_path_inside_state_root": msg},
            }
        )
        return _result()

    raw_receipt_dir_for_lstat = os.fspath(receipt_dir).rstrip(os.sep) or os.sep
    try:
        linfo = os.lstat(raw_receipt_dir_for_lstat)
    except FileNotFoundError:
        return _result()
    except OSError as exc:
        msg = f"cannot stat --receipt-dir {receipt_dir}: {exc}"
        _record_block_all("receipt_dir_invalid", msg)
        unresolved_results.append(
            {
                "status": "blocked",
                "action": "blocked",
                "eligible_for_apply": False,
                "receipt_path": str(receipt_dir),
                "blocking_reasons": ["receipt_dir_invalid"],
                "details": {"receipt_dir_invalid": msg},
            }
        )
        return _result()

    if stat.S_ISLNK(linfo.st_mode):
        try:
            dinfo = os.stat(raw_receipt_dir_for_lstat)
        except OSError as exc:
            msg = f"cannot stat --receipt-dir {receipt_dir}: {exc}"
            _record_block_all("receipt_dir_invalid", msg)
            unresolved_results.append(
                {
                    "status": "blocked",
                    "action": "blocked",
                    "eligible_for_apply": False,
                    "receipt_path": str(receipt_dir),
                    "blocking_reasons": ["receipt_dir_invalid"],
                    "details": {"receipt_dir_invalid": msg},
                }
            )
            return _result()
    else:
        dinfo = linfo

    if not stat.S_ISDIR(dinfo.st_mode):
        msg = f"--receipt-dir is not a directory: {receipt_dir}"
        _record_block_all("receipt_dir_invalid", msg)
        unresolved_results.append(
            {
                "status": "blocked",
                "action": "blocked",
                "eligible_for_apply": False,
                "receipt_path": str(receipt_dir),
                "blocking_reasons": ["receipt_dir_invalid"],
                "details": {"receipt_dir_invalid": msg},
            }
        )
        return _result()

    receipt_dir = resolved_receipt_dir
    discovered_resolved: Set[Path] = set()
    for p in discovered_temp_paths:
        cp, c_err = _canonicalize_leaf_path_strict(p)
        if c_err is None and cp is not None:
            discovered_resolved.add(cp)
    explicit_resolved: Optional[Path] = None
    if explicit_receipt_path is not None:
        cp, c_err = _canonicalize_leaf_path_strict(
            explicit_receipt_path,
            allow_missing_parent=True,
        )
        if c_err is not None or cp is None:
            msg = c_err or f"invalid explicit receipt_path: {explicit_receipt_path!r}"
            _record_block_all("receipt_path_conflict", msg)
            unresolved_results.append(
                {
                    "status": "blocked",
                    "action": "blocked",
                    "eligible_for_apply": False,
                    "receipt_path": str(explicit_receipt_path),
                    "blocking_reasons": ["receipt_path_conflict"],
                    "details": {"receipt_path_conflict": msg},
                }
            )
            return _result()
        if not _is_accepted_receipt_filename(cp.name):
            msg = f"receipt_path must use a discoverable receipt filename ending in .json: {explicit_receipt_path!r}"
            _record_block_all("invalid_receipt_filename", msg)
            unresolved_results.append(
                {
                    "status": "blocked",
                    "action": "blocked",
                    "eligible_for_apply": False,
                    "receipt_path": str(explicit_receipt_path),
                    "blocking_reasons": ["invalid_receipt_filename"],
                    "details": {"invalid_receipt_filename": msg},
                }
            )
            return _result()
        explicit_resolved = cp
    excluded: Set[Path] = set()
    if excluded_input_paths:
        for p in excluded_input_paths:
            cp, c_err = _canonicalize_leaf_path_strict(p)
            if c_err is None and cp is not None:
                excluded.add(cp)

    try:
        with os.scandir(receipt_dir) as entries:
            sorted_entries = sorted(entries, key=lambda e: e.name)
    except OSError as exc:
        msg = f"cannot scan --receipt-dir {receipt_dir}: {exc}"
        _record_block_all("receipt_dir_invalid", msg)
        unresolved_results.append(
            {
                "status": "blocked",
                "action": "blocked",
                "eligible_for_apply": False,
                "receipt_path": str(receipt_dir),
                "blocking_reasons": ["receipt_dir_invalid"],
                "details": {"receipt_dir_invalid": msg},
            }
        )
        return _result()

    for entry in sorted_entries:
        if not _is_accepted_receipt_filename(entry.name):
            continue
        receipt_path = receipt_dir / entry.name
        receipt_resolved = _canonicalize_leaf_path(receipt_path)
        if explicit_resolved is not None and receipt_resolved == explicit_resolved:
            explicit_receipt_info = _inspect_receipt(receipt_path)
            continue

        has_receipt_filename = (
            entry.name.endswith(".receipt.json") or ".lifecycle-outbox.json." in entry.name
        )
        is_excluded_input = receipt_resolved in excluded
        inspected = _inspect_receipt(receipt_path)
        payload = inspected.get("payload")
        if inspected.get("status") != "ok" or not isinstance(payload, Mapping):
            if is_excluded_input and not has_receipt_filename:
                continue
            msg = inspected.get("error") or f"invalid receipt file at {receipt_path}"
            _record_block_all(
                "unresolved_pending_receipt",
                f"unattributable invalid receipt {receipt_path}: {msg}",
            )
            unresolved_results.append(
                {
                    "status": "blocked",
                    "action": "blocked",
                    "eligible_for_apply": False,
                    "receipt_path": str(receipt_path),
                    "blocking_reasons": ["unresolved_pending_receipt"],
                    "details": {"unresolved_pending_receipt": msg},
                }
            )
            continue

        raw_temp_path = payload.get("temp_path")
        raw_target_path = payload.get("target_path")
        temp_cls, temp_canon, temp_cls_err = _classify_receipt_path_root(
            raw_temp_path,
            state_root,
            resolved_state_root,
            state_root_dev_ino,
        )
        target_cls, target_canon, target_cls_err = _classify_receipt_path_root(
            raw_target_path,
            state_root,
            resolved_state_root,
            state_root_dev_ino,
        )
        temp_in_root = temp_cls == "in_root"
        target_in_root = target_cls == "in_root"

        has_receipt_schema = payload.get("schema_version") == OUTBOX_TEMP_RECONCILIATION_RECEIPT_SCHEMA
        has_receipt_keys = bool(set(payload.keys()) & _RECEIPT_SIGNATURE_KEYS)
        is_receipt_like = (
            has_receipt_schema
            or has_receipt_filename
            or has_receipt_keys
            or temp_in_root
            or target_in_root
        )
        if not is_receipt_like:
            continue

        def _record_unresolved(msg: str, *, include_raw_paths: bool = False) -> None:
            plausible_temps, plausible_targets, needs_block_all = _collect_plausible_affected_keys(
                payload,
                entry.name,
                resolved_state_root,
                temp_cls=temp_cls,
                temp_canon=temp_canon,
                raw_temp_path=raw_temp_path,
                target_cls=target_cls,
                target_canon=target_canon,
                raw_target_path=raw_target_path,
            )
            for pt in plausible_temps:
                unresolved_temp_keys.setdefault(pt, msg)
            for ptgt in plausible_targets:
                unresolved_target_keys.setdefault(ptgt, msg)
            if needs_block_all:
                _record_block_all("unresolved_pending_receipt", msg)
            diag: Dict[str, Any] = {
                "status": "blocked",
                "action": "blocked",
                "eligible_for_apply": False,
                "receipt_path": str(receipt_path),
                "unlink_status": payload.get("unlink_status"),
                "blocking_reasons": ["unresolved_pending_receipt"],
                "details": {"unresolved_pending_receipt": msg},
            }
            if include_raw_paths or temp_cls in ("in_root", "relative", "unresolvable"):
                if isinstance(raw_temp_path, str) and raw_temp_path.strip():
                    diag["temp_path"] = str(temp_canon) if temp_canon is not None else raw_temp_path
            if include_raw_paths or target_cls in ("in_root", "relative", "unresolvable"):
                if isinstance(raw_target_path, str) and raw_target_path.strip():
                    diag["target_path"] = (
                        str(target_canon) if target_canon is not None else raw_target_path
                    )
            unresolved_results.append(diag)

        unambiguously_foreign = (
            temp_cls == "verified_foreign"
            and target_cls == "verified_foreign"
            and temp_canon is not None
            and target_canon is not None
            and temp_canon.parent == target_canon.parent
        )
        if unambiguously_foreign:
            continue

        if temp_cls == "relative" or target_cls == "relative":
            _record_unresolved(
                f"ambiguous relative-path receipt {receipt_path} "
                f"(temp_path={raw_temp_path!r}, target_path={raw_target_path!r}) "
                "cannot be safely attributed across working directories"
            )
            continue

        if temp_cls == "unresolvable" or target_cls == "unresolvable":
            _record_unresolved(
                f"malformed receipt {receipt_path} with unresolvable temp_path/target_path: "
                f"{temp_cls_err if temp_cls == 'unresolvable' else target_cls_err}",
                include_raw_paths=True,
            )
            continue

        if not has_receipt_schema:
            _record_unresolved(
                f"malformed receipt {receipt_path} with unexpected or missing "
                f"schema_version {payload.get('schema_version')!r}"
            )
            continue

        if temp_cls != "in_root" or target_cls != "in_root":
            _record_unresolved(
                f"receipt {receipt_path} has missing or contradictory temp_path/target_path "
                f"for state root {state_root} (temp_cls={temp_cls}, target_cls={target_cls})"
            )
            continue

        assert temp_canon is not None and target_canon is not None
        temp_key = temp_canon
        target_key = target_canon
        raw_temp_pair_target = extract_stale_temp_target(temp_key.name, _RETIRED_BINDING_STORE_RE)
        has_valid_pair = (
            raw_temp_pair_target == target_key.name
            and target_key.name.endswith(".lifecycle-outbox.json")
            and temp_key.parent == resolved_state_root
            and target_key.parent == resolved_state_root
        )
        if not has_valid_pair:
            _record_unresolved(
                f"contradictory receipt {receipt_path}: temp_path {temp_key} does not match "
                f"target_path {target_key}",
                include_raw_paths=True,
            )
            continue

        temp_disk_kind, _temp_disk_sig = PaperFleetReconciler._lstat_file_state(temp_key)
        temp_exists_on_disk = temp_disk_kind != "absent"
        is_live_temp = (
            temp_key in discovered_temp_paths
            or temp_key in discovered_resolved
            or temp_exists_on_disk
        )
        unlink_status = payload.get("unlink_status")

        if unlink_status == "unlinked":
            ok_unlinked, unlinked_err = _validate_reconciliation_receipt(
                payload,
                temp_path=temp_key,
                target_path=target_key,
                allowed_unlink_statuses={"unlinked"},
            )
            if ok_unlinked and not temp_exists_on_disk:
                continue
            if not ok_unlinked:
                msg = (
                    f"malformed unlinked receipt {receipt_path} for {temp_key}: "
                    f"{unlinked_err}"
                )
            else:
                msg = (
                    f"contradictory receipt {receipt_path}: unlink_status='unlinked' "
                    f"while temp file {temp_key} still exists on disk"
                )
            _record_unresolved(msg, include_raw_paths=True)
            continue

        is_deterministic_name = (
            unlink_status == "pending_unlink"
            and _canonicalize_leaf_path(_deterministic_receipt_path(receipt_dir, temp_key)) == receipt_resolved
        )

        if is_deterministic_name:
            ok_pending, pending_err = _validate_reconciliation_receipt(
                payload,
                temp_path=temp_key,
                target_path=target_key,
                allowed_unlink_statuses={"pending_unlink"},
            )
            if ok_pending:
                pending_candidates.append((temp_key, target_key, receipt_path, is_live_temp))
                pending_msg = (
                    f"pending deterministic receipt {receipt_path} for {temp_key} "
                    f"must be finalized before mutating {target_key}"
                )
                pending_temp_keys.setdefault(temp_key, pending_msg)
                pending_target_keys.setdefault(target_key, pending_msg)
                continue
            _record_unresolved(
                f"malformed pending deterministic receipt {receipt_path} for {temp_key}: "
                f"{pending_err}",
                include_raw_paths=True,
            )
            continue

        _record_unresolved(
            f"unresolved pending receipt {receipt_path} (unlink_status={unlink_status!r}) "
            f"for {temp_key}; reconcile explicitly with --temp-path and --receipt-path",
            include_raw_paths=True,
        )

    return _result()


def _check_archive_blockers_for_candidate(
    archive_dir: Path,
    state_root: Path,
    *,
    temp_path: Path,
    target_path: Path,
    receipt_path: Path,
    excluded_input_paths: Optional[Set[Path]] = None,
) -> tuple[bool, Optional[str], Optional[str]]:
    discovered = _discover_pending_receipt_candidates(
        archive_dir,
        state_root,
        discovered_temp_paths={temp_path},
        explicit_receipt_path=receipt_path,
        excluded_input_paths=excluded_input_paths,
    )
    block_all_reason = discovered.get("block_all_reason")
    if block_all_reason is not None:
        return (
            False,
            discovered.get("block_all_code") or "unresolved_pending_receipt",
            block_all_reason,
        )
    temp_key = _canonicalize_leaf_path(temp_path)
    target_key = _canonicalize_leaf_path(target_path)
    temp_blocker = discovered["unresolved_temp_keys"].get(temp_key) or discovered[
        "pending_temp_keys"
    ].get(temp_key)
    if temp_blocker is not None:
        return (False, "unresolved_pending_receipt", temp_blocker)
    target_blocker = discovered["unresolved_target_keys"].get(target_key) or discovered[
        "pending_target_keys"
    ].get(target_key)
    if target_blocker is not None:
        return (False, "deferred_pending_target_receipt", target_blocker)
    return (True, None, None)


def apply_paper_outbox_temp_reconciliation(
    temp_path: Union[str, Path],
    target_path: Union[str, Path],
    *,
    receipt_path: Union[str, Path],
    operator_authorization: str,
    min_age_seconds: float = ORPHAN_STALE_TEMP_MIN_AGE_SECONDS,
    now_ns: Optional[int] = None,
    desired_state: Optional[Mapping[str, Any]] = None,
    fleet_state: Optional[Mapping[str, Any]] = None,
    retirement_proof: Optional[Mapping[str, Any]] = None,
    applied_event_checker: Optional[Callable[[Mapping[str, Any]], Mapping[str, Any]]] = None,
    protection_state_provider: Optional[Callable[[], Mapping[str, Any]]] = None,
    expected_tenant_id: Optional[str] = None,
    archive_excluded_paths: Optional[Set[Path]] = None,
    _before_lock_hook: Optional[Callable[[], None]] = None,
    _before_unlink_hook: Optional[Callable[[], None]] = None,
) -> Dict[str, Any]:
    """Fail-closed, idempotent, auditable reconciliation of one stale outbox temp."""
    raw_temp_input = temp_path
    raw_target_input = target_path
    raw_receipt_input = receipt_path

    def _blocked_raw(reason: str, message: str = "", **extra: Any) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "status": "blocked",
            "action": "blocked",
            "temp_path": str(raw_temp_input),
            "target_path": str(raw_target_input),
            "receipt_path": str(raw_receipt_input),
            "blocking_reasons": [reason],
            "details": {reason: message} if message else {},
        }
        out.update(extra)
        return out

    canon_temp, temp_path_err = _canonicalize_leaf_path_strict(raw_temp_input)
    if temp_path_err is not None or canon_temp is None:
        return _blocked_raw("invalid_temp_path", temp_path_err or f"invalid temp_path: {raw_temp_input!r}")
    canon_target, target_path_err = _canonicalize_leaf_path_strict(raw_target_input)
    if target_path_err is not None or canon_target is None:
        return _blocked_raw("invalid_target_path", target_path_err or f"invalid target_path: {raw_target_input!r}")
    canon_receipt, receipt_path_err = _canonicalize_leaf_path_strict(
        raw_receipt_input,
        allow_missing_parent=True,
    )
    if receipt_path_err is not None or canon_receipt is None:
        return _blocked_raw("invalid_receipt_path", receipt_path_err or f"invalid receipt_path: {raw_receipt_input!r}")
    if not _is_accepted_receipt_filename(canon_receipt.name):
        return _blocked_raw(
            "invalid_receipt_filename",
            f"receipt_path must use a discoverable receipt filename ending in .json: {raw_receipt_input!r}",
        )

    temp_path = canon_temp
    target_path = canon_target
    receipt_path = canon_receipt

    def _check_archive_under_lock() -> tuple[bool, Optional[str], Optional[str]]:
        return _check_archive_blockers_for_candidate(
            receipt_path.parent,
            target_path.parent,
            temp_path=temp_path,
            target_path=target_path,
            receipt_path=receipt_path,
            excluded_input_paths=archive_excluded_paths,
        )

    def _blocked(reason: str, message: str = "", **extra: Any) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "status": "blocked",
            "action": "blocked",
            "temp_path": str(temp_path),
            "target_path": str(target_path),
            "receipt_path": str(receipt_path),
            "blocking_reasons": [reason],
            "details": {reason: message} if message else {},
        }
        out.update(extra)
        return out

    latest_protection_snapshot: Dict[str, Any] = {}

    def _tracked_protection_provider() -> Mapping[str, Any]:
        assert protection_state_provider is not None
        latest_protection_snapshot.clear()
        refreshed = protection_state_provider()
        if isinstance(refreshed, Mapping):
            if "source_file_identities" in refreshed:
                latest_protection_snapshot["source_file_identities"] = refreshed.get(
                    "source_file_identities"
                )
            if callable(refreshed.get("source_identity_checker")):
                latest_protection_snapshot["source_identity_checker"] = refreshed.get(
                    "source_identity_checker"
                )
        return refreshed

    def _verify_latest_protection_sources() -> tuple[bool, Optional[str]]:
        ok_src, src_err = _verify_protection_source_file_identities(
            latest_protection_snapshot.get("source_file_identities")
        )
        if not ok_src:
            return (False, src_err or "protection source file drifted before mutation")
        src_checker = latest_protection_snapshot.get("source_identity_checker")
        if callable(src_checker):
            ok_chk, chk_err = src_checker()
            if not ok_chk:
                return (False, chk_err or "protection source drifted before mutation")
        return (True, None)

    def _verify_archive_then_protection_gate(
        *,
        fast_check: Callable[[], tuple[bool, Optional[str], Optional[str]]],
        expected_binding_id: Optional[str],
        bound_tenant_id: Optional[str],
        initial_protection_tenant_id: Optional[str],
        protection_fail_msg: str,
        drift_fail_msg: str,
        fast_after_archive_code: str,
        fast_after_archive_msg: str,
        fast_after_protection_code: str,
        fast_after_protection_msg: str,
        extra_blocked: Optional[Dict[str, Any]] = None,
        archive_dir_dev_ino: Optional[tuple[int, int]] = None,
    ) -> tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        extra = dict(extra_blocked) if extra_blocked else {}
        fresh_prot_out: Optional[Dict[str, Any]] = None

        def _run_once() -> tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
            ok_arch, arch_code, arch_err = _check_archive_under_lock()
            if not ok_arch:
                return (
                    None,
                    _blocked(
                        arch_code or "unresolved_pending_receipt",
                        arch_err or "archive contains blocking receipt",
                        **extra,
                    ),
                )
            ok_fast, fast_code, fast_err = fast_check()
            if not ok_fast:
                return (
                    None,
                    _blocked(
                        fast_code or fast_after_archive_code,
                        fast_err or fast_after_archive_msg,
                        **extra,
                    ),
                )
            local_prot: Optional[Dict[str, Any]] = None
            if protection_state_provider is not None:
                latest_protection_snapshot.clear()
                ok_prot, fresh_prot, prot_reason, prot_err = _refresh_binding_protection(
                    target_path.name,
                    _tracked_protection_provider,
                )
                if not ok_prot:
                    prot_extra = dict(extra)
                    if fresh_prot is not None:
                        prot_extra["binding_protection"] = fresh_prot
                    return (
                        None,
                        _blocked(
                            prot_reason or "protection_refresh_failed",
                            prot_err or protection_fail_msg,
                            **prot_extra,
                        ),
                    )
                ok_bind, drift_reason, drift_err = _validate_refreshed_protection_binding(
                    fresh_prot,
                    expected_binding_id=expected_binding_id,
                    bound_tenant_id=bound_tenant_id,
                    initial_protection_tenant_id=initial_protection_tenant_id,
                )
                if not ok_bind:
                    prot_extra = dict(extra)
                    if fresh_prot is not None:
                        prot_extra["binding_protection"] = fresh_prot
                    return (
                        None,
                        _blocked(
                            drift_reason or "ambiguous_binding_identity",
                            drift_err or drift_fail_msg,
                            **prot_extra,
                        ),
                    )
                local_prot = fresh_prot
                ok_fast_p, fast_p_code, fast_p_err = fast_check()
                if not ok_fast_p:
                    return (
                        None,
                        _blocked(
                            fast_p_code or fast_after_protection_code,
                            fast_p_err or fast_after_protection_msg,
                            **extra,
                        ),
                    )
                ok_src_p, src_p_err = _verify_latest_protection_sources()
                if not ok_src_p:
                    return (
                        None,
                        _blocked(
                            "protection_source_drifted",
                            src_p_err or "protection source drifted before mutation",
                            **extra,
                        ),
                    )
            if applied_event_checker is not None:
                ok_proof_g, proof_g_err = _verify_applied_event_checker_sources(
                    applied_event_checker
                )
                if not ok_proof_g:
                    return (
                        None,
                        _blocked(
                            "applied_events_source_drifted",
                            proof_g_err or "applied-events proof source drifted before mutation",
                            **extra,
                        ),
                    )
            return (local_prot, None)

        snap_before = _stat_archive_dir_bounded(
            receipt_path.parent,
            expected_dir_dev_ino=archive_dir_dev_ino,
        )
        if snap_before[0] == "error":
            return (
                None,
                _blocked(
                    "receipt_dir_invalid",
                    "archive directory is invalid or changed before final verification",
                    **extra,
                ),
            )
        local_prot, err_res = _run_once()
        if err_res is not None:
            return (None, err_res)
        fresh_prot_out = local_prot
        snap_after = _stat_archive_dir_bounded(
            receipt_path.parent,
            expected_dir_dev_ino=archive_dir_dev_ino,
        )
        if snap_after != snap_before:
            if archive_dir_dev_ino is None and snap_after[0] == "dir":
                _ok_arch, arch_code, arch_err = _check_archive_under_lock()
                return (
                    None,
                    _blocked(
                        arch_code or "unresolved_pending_receipt",
                        arch_err or "archive directory appeared concurrently during final verification",
                        **extra,
                    ),
                )
            local_prot, err_res = _run_once()
            if err_res is not None:
                return (None, err_res)
            fresh_prot_out = local_prot
            snap_final = _stat_archive_dir_bounded(
                receipt_path.parent,
                expected_dir_dev_ino=archive_dir_dev_ino,
            )
            if snap_final != snap_after:
                return (
                    None,
                    _blocked(
                        "unresolved_pending_receipt",
                        "archive directory changed concurrently during final verification",
                        **extra,
                    ),
                )
        ok_fast_final, fast_final_code, fast_final_err = fast_check()
        if not ok_fast_final:
            return (
                None,
                _blocked(
                    fast_final_code or fast_after_protection_code,
                    fast_final_err or fast_after_protection_msg,
                    **extra,
                ),
            )
        if protection_state_provider is not None:
            ok_src_final, src_final_err = _verify_latest_protection_sources()
            if not ok_src_final:
                return (
                    None,
                    _blocked(
                        "protection_source_drifted",
                        src_final_err or "protection source drifted immediately before mutation",
                        **extra,
                    ),
                )
        if applied_event_checker is not None:
            ok_proof_f, proof_f_err = _verify_applied_event_checker_sources(
                applied_event_checker
            )
            if not ok_proof_f:
                return (
                    None,
                    _blocked(
                        "applied_events_source_drifted",
                        proof_f_err
                        or "applied-events proof source drifted immediately before mutation",
                        **extra,
                    ),
                )
        return (fresh_prot_out, None)

    if not isinstance(operator_authorization, str) or not operator_authorization.strip():
        return _blocked(
            "missing_operator_authorization",
            "explicit non-empty operator_authorization is required for --apply",
        )
    auth_text = operator_authorization.strip()

    normalized_expected_tenant: Optional[str] = None
    if expected_tenant_id is not None:
        normalized_expected_tenant, tid_err = _validate_strict_tenant_id_value(
            expected_tenant_id,
            label="expected_tenant_id",
        )
        if tid_err is not None or normalized_expected_tenant is None:
            return _blocked("invalid_tenant_id", tid_err or "invalid expected_tenant_id")

    if _is_path_within(receipt_path, target_path.parent):
        return _blocked(
            "receipt_path_inside_state_root",
            f"receipt_path {receipt_path} must be outside state root {target_path.parent}",
        )

    receipt_info = _inspect_receipt(receipt_path)
    receipt_state = receipt_info["status"]
    existing_receipt = receipt_info["payload"]
    receipt_err = receipt_info["error"]
    existing_receipt_sig = receipt_info["stat_sig"]
    existing_receipt_sha256 = receipt_info["sha256"]
    if receipt_state in ("non_regular", "unreadable", "invalid", "stat_changed"):
        return _blocked("receipt_path_conflict", receipt_err or "existing receipt is invalid")

    temp_kind, temp_lstat_sig = PaperFleetReconciler._lstat_file_state(temp_path)
    if temp_kind == "absent":
        if receipt_state == "ok" and existing_receipt is not None:
            ok_rec_schema, rec_schema_err = _validate_reconciliation_receipt(
                existing_receipt,
                temp_path=temp_path,
                target_path=target_path,
                allowed_unlink_statuses={"pending_unlink", "unlinked"},
            )
            if not ok_rec_schema:
                return _blocked(
                    "receipt_path_conflict",
                    f"existing receipt failed audit validation: {rec_schema_err}",
                )
            parsed_target = parse_strict_paper_outbox_file(target_path)
            rec_target_after = existing_receipt["target_after"]
            if (
                parsed_target["status"] != "ok"
                or parsed_target["sha256"] != rec_target_after["sha256"]
                or parsed_target["bytes"] != rec_target_after["bytes"]
                or len(parsed_target["payload"]["pending"]) != rec_target_after["pending_count"]
            ):
                return _blocked(
                    "idempotent_target_mismatch",
                    "existing receipt target_after snapshot does not match current target file",
                )
            target_after_ids = {rec["event_id"] for rec in parsed_target["payload"]["pending"]}
            rec_summary = existing_receipt["event_summary"]
            expected_present_ids = set(rec_summary["already_in_target_event_ids"]) | set(
                rec_summary["merged_event_ids"]
            )
            rec_applied_ids = set(rec_summary["already_applied_event_ids"])
            rec_merged_batches = set(rec_summary.get("merged_admitted_batches") or [])
            target_batches_after = set(parsed_target["payload"].get("admitted_batches") or [])
            if (
                not expected_present_ids.issubset(target_after_ids)
                or (target_after_ids & rec_applied_ids)
                or not rec_merged_batches.issubset(target_batches_after)
            ):
                return _blocked(
                    "idempotent_target_mismatch",
                    "current target pending event_ids or admitted_batches do not match receipt accounting",
                )
            target_scope_errs = _validate_paper_outbox_payload_scope(
                parsed_target["payload"],
                source_label="target",
            )
            if target_scope_errs:
                return _blocked("non_paper_scope", "; ".join(target_scope_errs))
            target_tenants_after, target_t_errs_after = _validate_outbox_payload_tenants(
                parsed_target["payload"],
                source_label="target",
                expected_tenant_id=normalized_expected_tenant,
            )
            rec_tid_vals: Set[str] = set(target_tenants_after)
            if normalized_expected_tenant is not None:
                rec_tid_vals.add(normalized_expected_tenant)
            rec_tid_val, rec_tid_err = _extract_receipt_tenant_id(existing_receipt)
            if rec_tid_err is not None:
                return _blocked("event_tenant_mismatch", rec_tid_err)
            if rec_tid_val is not None:
                rec_tid_vals.add(rec_tid_val)
            if target_t_errs_after or len(rec_tid_vals) > 1:
                return _blocked(
                    "event_tenant_mismatch",
                    "; ".join(target_t_errs_after)
                    or f"conflicting tenant_ids across receipt/target/expected: {sorted(rec_tid_vals)!r}",
                )
            if existing_receipt.get("unlink_status") == "pending_unlink":
                if existing_receipt_sig is None or not existing_receipt_sha256:
                    return _blocked("receipt_path_conflict", "existing pending receipt identity is unavailable")
                expected_missing_temp_target_sig = parsed_target["stat_sig"]
                expected_missing_temp_target_sha256 = rec_target_after["sha256"]
                if expected_missing_temp_target_sig is None:
                    return _blocked(
                        "idempotent_target_mismatch",
                        "current target file identity is unavailable",
                        receipt_path=str(receipt_path),
                        unlink_status="pending_unlink",
                    )
                if _before_lock_hook is not None:
                    _before_lock_hook()
                with atomic_write_guard(target_path, blocking=False) as acquired:
                    if not acquired:
                        return _blocked(
                            "directory_lock_contended",
                            "atomic_write_guard is currently held",
                            receipt_path=str(receipt_path),
                            unlink_status="pending_unlink",
                        )
                    ok_locks, held_locks, lock_err = _acquire_existing_target_locks(target_path)
                    if not ok_locks:
                        return _blocked(
                            lock_err or "target_lock_contended",
                            "existing target lock is contended or unverifiable",
                            receipt_path=str(receipt_path),
                            unlink_status="pending_unlink",
                        )
                    try:
                        def _recheck_missing_temp_finalize_identities() -> tuple[bool, Optional[str], Optional[str]]:
                            if not _check_target_locks_intact(target_path, held_locks):
                                return (
                                    False,
                                    "target_lock_changed",
                                    "target lock file changed before finalizing missing-temp receipt",
                                )
                            if PaperFleetReconciler._lstat_file_state(temp_path)[0] != "absent":
                                return (
                                    False,
                                    "temp_recreated_before_finalize",
                                    f"temp file reappeared before finalizing receipt: {temp_path}",
                                )
                            if PaperFleetReconciler._lstat_file_state(target_path) != (
                                "regular",
                                expected_missing_temp_target_sig,
                            ):
                                return (
                                    False,
                                    "idempotent_target_mismatch",
                                    "target file identity changed before finalizing missing-temp receipt",
                                )
                            if PaperFleetReconciler._lstat_file_state(receipt_path) != (
                                "regular",
                                existing_receipt_sig,
                            ):
                                return (
                                    False,
                                    "receipt_changed_before_finalize",
                                    "pending receipt identity changed before finalize",
                                )
                            return (True, None, None)

                        if PaperFleetReconciler._lstat_file_state(temp_path)[0] != "absent":
                            return _blocked(
                                "temp_recreated_before_finalize",
                                f"temp file reappeared before finalizing receipt: {temp_path}",
                                receipt_path=str(receipt_path),
                                unlink_status="pending_unlink",
                            )
                        ok_tgt_fin, tgt_fin_err = _verify_target_before_unlink(
                            target_path,
                            expected_missing_temp_target_sig,
                            expected_missing_temp_target_sha256,
                        )
                        if not ok_tgt_fin:
                            return _blocked(
                                "idempotent_target_mismatch",
                                tgt_fin_err or "target changed before finalizing missing-temp receipt",
                                receipt_path=str(receipt_path),
                                unlink_status="pending_unlink",
                            )
                        ok_rec_fin, rec_fin_err = _verify_pending_receipt_before_unlink(
                            receipt_path,
                            existing_receipt_sig,
                            existing_receipt_sha256,
                            temp_path=temp_path,
                            target_path=target_path,
                        )
                        if not ok_rec_fin:
                            return _blocked(
                                "receipt_path_conflict",
                                rec_fin_err or "pending receipt changed before finalize",
                                receipt_path=str(receipt_path),
                            )
                        with _archive_dir_guard(receipt_path.parent, blocking=False) as (
                            ag_ok,
                            ag_state,
                            ag_info,
                        ):
                            if not ag_ok or ag_state != "locked" or ag_info is None:
                                reason = (
                                    "archive_lock_contended"
                                    if ag_state == "contended"
                                    else "receipt_dir_invalid"
                                )
                                return _blocked(
                                    reason,
                                    str(ag_info)
                                    if not ag_ok and ag_info is not None
                                    else "archive directory unavailable before finalizing missing-temp receipt",
                                    receipt_path=str(receipt_path),
                                    unlink_status="pending_unlink",
                                )
                            expected_arch_dev_ino = ag_info[1]

                            def _recheck_missing_temp_finalize_identities_with_arch() -> tuple[
                                bool, Optional[str], Optional[str]
                            ]:
                                ok_id, id_code, id_err = _recheck_missing_temp_finalize_identities()
                                if not ok_id:
                                    return (False, id_code, id_err)
                                try:
                                    arch_st = os.stat(receipt_path.parent)
                                except OSError as exc:
                                    return (
                                        False,
                                        "receipt_dir_invalid",
                                        f"cannot stat archive directory before finalize: {exc}",
                                    )
                                if (
                                    not stat.S_ISDIR(arch_st.st_mode)
                                    or (arch_st.st_dev, arch_st.st_ino) != expected_arch_dev_ino
                                ):
                                    return (
                                        False,
                                        "receipt_dir_invalid",
                                        "archive directory identity changed before finalize",
                                    )
                                return (True, None, None)

                            ok_arch, arch_code, arch_err = _check_archive_under_lock()
                            if not ok_arch:
                                return _blocked(
                                    arch_code or "unresolved_pending_receipt",
                                    arch_err or "archive contains blocking receipt",
                                    receipt_path=str(receipt_path),
                                    unlink_status="pending_unlink",
                                )
                            ok_fast_fin, fast_fin_code, fast_fin_err = (
                                _recheck_missing_temp_finalize_identities_with_arch()
                            )
                            if not ok_fast_fin:
                                reason = (
                                    "receipt_path_conflict"
                                    if fast_fin_code == "receipt_changed_before_finalize"
                                    else (fast_fin_code or "idempotent_target_mismatch")
                                )
                                extra_fin = (
                                    {}
                                    if fast_fin_code == "receipt_changed_before_finalize"
                                    else {"unlink_status": "pending_unlink"}
                                )
                                return _blocked(
                                    reason,
                                    fast_fin_err or "state changed during missing-temp archive verification",
                                    receipt_path=str(receipt_path),
                                    **extra_fin,
                                )
                            updated = deepcopy(existing_receipt)
                            updated["unlink_status"] = "unlinked"
                            updated["unlinked_at"] = _iso_now()
                            ok_upd, upd_err = _validate_reconciliation_receipt(
                                updated,
                                temp_path=temp_path,
                                target_path=target_path,
                                allowed_unlink_statuses={"unlinked"},
                            )
                            if not ok_upd:
                                return _blocked(
                                    "receipt_path_conflict",
                                    f"updated receipt failed audit validation before finalize: {upd_err}",
                                )
                            ok_w, w_code, w_err = _finalize_receipt_conditional(
                                receipt_path,
                                updated,
                                existing_receipt_sig,
                                existing_receipt_sha256,
                                pre_replace_check=_recheck_missing_temp_finalize_identities_with_arch,
                                archive_lock_held=True,
                            )
                        if not ok_w:
                            if w_code == "receipt_changed_before_finalize":
                                return _blocked(
                                    "receipt_path_conflict",
                                    w_err or "failed to finalize receipt",
                                )
                            if w_code in (
                                "target_lock_changed",
                                "temp_recreated_before_finalize",
                                "idempotent_target_mismatch",
                            ):
                                return _blocked(
                                    w_code,
                                    w_err or "state changed before finalizing receipt",
                                    receipt_path=str(receipt_path),
                                    unlink_status="pending_unlink",
                                )
                            return _blocked(
                                "receipt_write_failed",
                                w_err or "failed to finalize receipt",
                                unlink_status="unlinked_receipt_pending",
                            )
                        existing_receipt = updated
                    finally:
                        _release_target_locks(held_locks)
            return {
                "status": "already_reconciled",
                "action": existing_receipt.get("action"),
                "temp_path": str(temp_path),
                "target_path": str(target_path),
                "receipt_path": str(receipt_path),
                "unlink_status": "unlinked",
                "event_summary": existing_receipt.get("event_summary"),
                "temp_before": existing_receipt.get("temp_before"),
                "target_before": existing_receipt.get("target_before"),
                "target_after": existing_receipt.get("target_after"),
                "binding_protection": existing_receipt.get("binding_protection"),
            }
        return _blocked(
            "temp_absent_without_receipt",
            "temp file is absent and no matching reconciliation receipt exists",
        )

    # Crash-recovery resume when a matching pending_unlink receipt exists and temp is still present.
    resume_pending_unlink = False
    if receipt_state == "ok" and existing_receipt is not None:
        ok_rec_schema, rec_schema_err = _validate_reconciliation_receipt(
            existing_receipt,
            temp_path=temp_path,
            target_path=target_path,
            allowed_unlink_statuses={"pending_unlink"},
        )
        if not ok_rec_schema:
            return _blocked(
                "receipt_path_conflict",
                f"existing receipt failed audit validation for resume: {rec_schema_err}",
            )
        temp_parsed_for_resume = parse_strict_paper_outbox_file(temp_path) if temp_kind == "regular" else None
        existing_temp_before = existing_receipt["temp_before"]
        if (
            temp_parsed_for_resume is not None
            and temp_parsed_for_resume["status"] == "ok"
            and temp_parsed_for_resume["sha256"] == existing_temp_before["sha256"]
            and temp_parsed_for_resume["bytes"] == existing_temp_before["bytes"]
        ):
            resume_pending_unlink = True
        else:
            return _blocked(
                "receipt_path_conflict",
                f"receipt already exists at {receipt_path} and is not a resumable pending_unlink receipt for this exact temp",
            )

    if resume_pending_unlink and existing_receipt is not None:
        if existing_receipt_sig is None or not existing_receipt_sha256:
            return _blocked("receipt_path_conflict", "existing pending receipt identity is unavailable")
        target_parsed_resume = parse_strict_paper_outbox_file(target_path)
        rec_target_after = existing_receipt["target_after"]
        rec_temp_before = existing_receipt["temp_before"]
        rec_summary = existing_receipt["event_summary"]
        rec_binding_id = existing_receipt["binding_protection"]["binding_id"]
        rec_bp_tenant_id = existing_receipt["binding_protection"].get("tenant_id")
        rec_tenant_id, rec_tid_err = _extract_receipt_tenant_id(existing_receipt)
        if rec_tid_err is not None:
            return _blocked(
                "event_tenant_mismatch",
                rec_tid_err,
                receipt_path=str(receipt_path),
                unlink_status="pending_unlink",
            )
        if (
            target_parsed_resume["status"] != "ok"
            or target_parsed_resume["sha256"] != rec_target_after["sha256"]
            or target_parsed_resume["bytes"] != rec_target_after["bytes"]
            or len(target_parsed_resume["payload"]["pending"]) != rec_target_after["pending_count"]
            or not set(rec_summary.get("merged_admitted_batches") or []).issubset(
                set(target_parsed_resume["payload"].get("admitted_batches") or [])
            )
        ):
            return _blocked(
                "resume_target_mismatch",
                "existing pending_unlink receipt target_after snapshot does not match current target file",
                receipt_path=str(receipt_path),
                unlink_status="pending_unlink",
            )
        # Re-verify binding protection, age gate, and zero remaining unmerged
        # events before completing unlink so a stale/tampered pending_unlink
        # receipt can never bypass event-loss verification.
        resume_plan, _resume_merged = _plan_paper_outbox_temp_reconciliation_internal(
            temp_path,
            target_path,
            min_age_seconds=min_age_seconds,
            now_ns=now_ns,
            desired_state=desired_state,
            fleet_state=fleet_state,
            retirement_proof=retirement_proof,
            applied_event_checker=applied_event_checker,
            expected_tenant_id=expected_tenant_id,
        )
        if not resume_plan["eligible_for_apply"]:
            return {
                **resume_plan,
                "status": "blocked",
                "receipt_path": str(receipt_path),
            }
        if (
            resume_plan["temp_before"]["sha256"] != rec_temp_before["sha256"]
            or resume_plan["temp_before"]["bytes"] != rec_temp_before["bytes"]
        ):
            return _blocked(
                "resume_temp_mismatch",
                "temp snapshot drifted from pending_unlink receipt temp_before during resume verification",
                receipt_path=str(receipt_path),
                unlink_status="pending_unlink",
            )
        if (
            resume_plan["target_before"]["sha256"] != rec_target_after["sha256"]
            or resume_plan["target_before"]["bytes"] != rec_target_after["bytes"]
            or resume_plan["event_summary"]["target_pending_count"] != rec_target_after["pending_count"]
        ):
            return _blocked(
                "resume_target_mismatch",
                "target snapshot drifted from pending_unlink receipt target_after during resume verification",
                receipt_path=str(receipt_path),
                unlink_status="pending_unlink",
            )
        if (
            resume_plan["event_summary"]["merged_count"] != 0
            or bool(resume_plan["event_summary"].get("merged_admitted_batches"))
            or _resume_merged is not None
        ):
            return _blocked(
                "resume_event_verification_failed",
                "temp still contains unmerged pending events or admitted_batches not present in target_after",
                receipt_path=str(receipt_path),
                unlink_status="pending_unlink",
            )
        plan_summary = resume_plan["event_summary"]
        expected_present_ids = set(rec_summary["already_in_target_event_ids"]) | set(
            rec_summary["merged_event_ids"]
        )
        if (
            rec_summary["temp_pending_count"] != plan_summary["temp_pending_count"]
            or expected_present_ids != set(plan_summary["already_in_target_event_ids"])
            or set(rec_summary["already_applied_event_ids"]) != set(plan_summary["already_applied_event_ids"])
            or rec_binding_id != resume_plan["binding_protection"].get("binding_id")
        ):
            return _blocked(
                "resume_receipt_audit_mismatch",
                "pending_unlink receipt event accounting or binding_id does not match resume plan",
                receipt_path=str(receipt_path),
                unlink_status="pending_unlink",
            )
        resume_tenant_set: Set[str] = set()
        for t_val in (rec_tenant_id, normalized_expected_tenant, resume_plan.get("tenant_id")):
            if isinstance(t_val, str) and t_val:
                resume_tenant_set.add(t_val)
        if len(resume_tenant_set) > 1:
            return _blocked(
                "event_tenant_mismatch",
                f"pending_unlink receipt tenant_id conflicts with resume plan or expected_tenant_id: {sorted(resume_tenant_set)!r}",
                receipt_path=str(receipt_path),
                unlink_status="pending_unlink",
            )
        resume_bound_tenant = next(iter(resume_tenant_set)) if resume_tenant_set else None
        resume_initial_prot_tenant = (
            rec_bp_tenant_id or resume_plan["binding_protection"].get("tenant_id")
        )
        pre_temp_sig = tuple(resume_plan["temp_before"]["stat_sig"])
        pre_target_sig = tuple(resume_plan["target_before"]["stat_sig"])
        refreshed_resume_protection: Optional[Dict[str, Any]] = None
        if _before_lock_hook is not None:
            _before_lock_hook()
        with atomic_write_guard(target_path, blocking=False) as acquired:
            if not acquired:
                return _blocked("directory_lock_contended", "unable to acquire atomic_write_guard")
            ok_locks, held_locks, lock_err = _acquire_existing_target_locks(target_path)
            if not ok_locks:
                return _blocked(lock_err or "target_lock_contended")
            try:
                if (
                    PaperFleetReconciler._lstat_file_state(target_path) != ("regular", pre_target_sig)
                    or PaperFleetReconciler._lstat_file_state(temp_path) != ("regular", pre_temp_sig)
                ):
                    return _blocked("stat_changed_before_apply", "temp or target changed before resume unlink")
                ok_rec0, rec0_err = _verify_pending_receipt_before_unlink(
                    receipt_path,
                    existing_receipt_sig,
                    existing_receipt_sha256,
                )
                if not ok_rec0:
                    return _blocked(
                        "receipt_path_conflict",
                        rec0_err or "existing pending_unlink receipt changed before resume unlink",
                        receipt_path=str(receipt_path),
                    )
                with _archive_dir_guard(receipt_path.parent, blocking=False) as (
                    ag_ok,
                    ag_state,
                    ag_info,
                ):
                    if not ag_ok or ag_state != "locked" or ag_info is None:
                        reason = (
                            "archive_lock_contended"
                            if ag_state == "contended"
                            else "receipt_dir_invalid"
                        )
                        return _blocked(
                            reason,
                            str(ag_info)
                            if not ag_ok and ag_info is not None
                            else "archive directory unavailable during resume archive verification",
                            receipt_path=str(receipt_path),
                            unlink_status="pending_unlink",
                        )
                    ok_arch, arch_code, arch_err = _check_archive_under_lock()
                    if not ok_arch:
                        return _blocked(
                            arch_code or "unresolved_pending_receipt",
                            arch_err or "archive contains blocking receipt",
                            receipt_path=str(receipt_path),
                            unlink_status="pending_unlink",
                        )
                ok_fast_arch, fast_arch_code, fast_arch_err = _check_pre_unlink_fast_identities(
                    temp_path=temp_path,
                    target_path=target_path,
                    receipt_path=receipt_path,
                    expected_temp_sig=pre_temp_sig,
                    expected_target_sig=pre_target_sig,
                    expected_receipt_sig=existing_receipt_sig,
                    held_locks=held_locks,
                )
                if not ok_fast_arch:
                    return _blocked(
                        fast_arch_code or "stat_changed_before_apply",
                        fast_arch_err or "state changed during resume archive verification",
                        receipt_path=str(receipt_path),
                        unlink_status="pending_unlink",
                    )
                if protection_state_provider is not None:
                    latest_protection_snapshot.clear()
                    ok_prot, fresh_prot, prot_reason, prot_err = _refresh_binding_protection(
                        target_path.name,
                        _tracked_protection_provider,
                    )
                    if not ok_prot:
                        extra_prot = {"binding_protection": fresh_prot} if fresh_prot is not None else {}
                        return _blocked(
                            prot_reason or "protection_refresh_failed",
                            prot_err or "binding protection check failed under guard",
                            receipt_path=str(receipt_path),
                            unlink_status="pending_unlink",
                            **extra_prot,
                        )
                    ok_bind, drift_reason, drift_err = _validate_refreshed_protection_binding(
                        fresh_prot,
                        expected_binding_id=rec_binding_id,
                        bound_tenant_id=resume_bound_tenant,
                        initial_protection_tenant_id=resume_initial_prot_tenant,
                    )
                    if not ok_bind:
                        extra_prot = {"binding_protection": fresh_prot} if fresh_prot is not None else {}
                        return _blocked(
                            drift_reason or "ambiguous_binding_identity",
                            drift_err or "binding identity changed during resume protection refresh",
                            receipt_path=str(receipt_path),
                            unlink_status="pending_unlink",
                            **extra_prot,
                        )
                    refreshed_resume_protection = fresh_prot
                    if (
                        not _check_target_locks_intact(target_path, held_locks)
                        or PaperFleetReconciler._lstat_file_state(target_path) != ("regular", pre_target_sig)
                        or PaperFleetReconciler._lstat_file_state(temp_path) != ("regular", pre_temp_sig)
                        or PaperFleetReconciler._lstat_file_state(receipt_path) != ("regular", existing_receipt_sig)
                    ):
                        return _blocked(
                            "stat_changed_before_apply",
                            "state changed during resume protection refresh",
                            receipt_path=str(receipt_path),
                            unlink_status="pending_unlink",
                        )
                    ok_src_r, src_r_err = _verify_latest_protection_sources()
                    if not ok_src_r:
                        return _blocked(
                            "protection_source_drifted",
                            src_r_err or "protection source drifted during resume protection refresh",
                            receipt_path=str(receipt_path),
                            unlink_status="pending_unlink",
                        )
                if applied_event_checker is not None:
                    ok_proof_r, proof_r_err = _verify_applied_event_checker_sources(
                        applied_event_checker
                    )
                    if not ok_proof_r:
                        return _blocked(
                            "applied_events_source_drifted",
                            proof_r_err
                            or "applied-events proof source drifted before resume unlink",
                            receipt_path=str(receipt_path),
                            unlink_status="pending_unlink",
                        )
                if _before_unlink_hook is not None:
                    _before_unlink_hook()
                ok_pre, pre_code, pre_err = _verify_pre_unlink_state(
                    temp_path=temp_path,
                    target_path=target_path,
                    receipt_path=receipt_path,
                    expected_temp_sig=pre_temp_sig,
                    expected_target_sig=pre_target_sig,
                    expected_target_sha256=rec_target_after["sha256"],
                    expected_receipt_sig=existing_receipt_sig,
                    expected_receipt_sha256=existing_receipt_sha256,
                    held_locks=held_locks,
                )
                if not ok_pre:
                    return _blocked(
                        pre_code or "target_changed_before_unlink",
                        pre_err or "pre-unlink verification failed; receipt left as pending_unlink",
                        receipt_path=str(receipt_path),
                        unlink_status="pending_unlink",
                    )
                with _archive_dir_guard(receipt_path.parent, blocking=False) as (
                    ag_ok,
                    ag_state,
                    ag_info,
                ):
                    if not ag_ok or ag_state != "locked" or ag_info is None:
                        reason = (
                            "archive_lock_contended"
                            if ag_state == "contended"
                            else "receipt_dir_invalid"
                        )
                        return _blocked(
                            reason,
                            str(ag_info)
                            if not ag_ok and ag_info is not None
                            else "archive directory unavailable before resume unlink",
                            receipt_path=str(receipt_path),
                            unlink_status="pending_unlink",
                        )
                    gate_prot, gate_err = _verify_archive_then_protection_gate(
                        fast_check=lambda: _check_pre_unlink_fast_identities(
                            temp_path=temp_path,
                            target_path=target_path,
                            receipt_path=receipt_path,
                            expected_temp_sig=pre_temp_sig,
                            expected_target_sig=pre_target_sig,
                            expected_receipt_sig=existing_receipt_sig,
                            held_locks=held_locks,
                        ),
                        expected_binding_id=rec_binding_id,
                        bound_tenant_id=resume_bound_tenant,
                        initial_protection_tenant_id=resume_initial_prot_tenant,
                        protection_fail_msg="binding protection check failed before resume unlink",
                        drift_fail_msg="binding identity changed during pre-unlink resume protection refresh",
                        fast_after_archive_code="target_changed_before_unlink",
                        fast_after_archive_msg="state changed during pre-unlink resume archive verification",
                        fast_after_protection_code="target_changed_before_unlink",
                        fast_after_protection_msg="state changed during pre-unlink resume protection refresh",
                        extra_blocked={
                            "receipt_path": str(receipt_path),
                            "unlink_status": "pending_unlink",
                        },
                        archive_dir_dev_ino=ag_info[1],
                    )
                    if gate_err is not None:
                        return gate_err
                    if gate_prot is not None:
                        refreshed_resume_protection = gate_prot
                    os.unlink(temp_path)
                    _fsync_dir(target_path.parent)
            except OSError as exc:
                return _blocked("unlink_failed", str(exc))
            finally:
                _release_target_locks(held_locks)
        updated = deepcopy(existing_receipt)
        if resume_bound_tenant is not None:
            updated["tenant_id"] = resume_bound_tenant
        if refreshed_resume_protection is not None:
            updated["binding_protection"] = refreshed_resume_protection
        updated["unlink_status"] = "unlinked"
        updated["unlinked_at"] = _iso_now()
        updated["resumed_from_pending_unlink"] = True
        ok_upd, upd_err = _validate_reconciliation_receipt(
            updated,
            temp_path=temp_path,
            target_path=target_path,
            allowed_unlink_statuses={"unlinked"},
        )
        if not ok_upd:
            return _blocked(
                "receipt_finalize_failed",
                f"resumed receipt failed audit validation before finalize: {upd_err}",
                receipt_path=str(receipt_path),
                unlink_status="unlinked_receipt_pending",
            )
        ok_w, _w_code, w_err = _finalize_receipt_conditional(
            receipt_path,
            updated,
            existing_receipt_sig,
            existing_receipt_sha256,
        )
        if not ok_w:
            return _blocked(
                "receipt_finalize_failed",
                w_err or "failed to finalize resumed receipt",
                receipt_path=str(receipt_path),
                unlink_status="unlinked_receipt_pending",
            )
        return {
            "status": "reconciled",
            "action": updated.get("action"),
            "temp_path": str(temp_path),
            "target_path": str(target_path),
            "receipt_path": str(receipt_path),
            "unlink_status": "unlinked",
            "resumed_from_pending_unlink": True,
            "event_summary": updated.get("event_summary"),
            "temp_before": updated.get("temp_before"),
            "target_before": updated.get("target_before"),
            "target_after": updated.get("target_after"),
            "binding_protection": updated.get("binding_protection"),
        }

    plan, merged_text = _plan_paper_outbox_temp_reconciliation_internal(
        temp_path,
        target_path,
        min_age_seconds=min_age_seconds,
        now_ns=now_ns,
        desired_state=desired_state,
        fleet_state=fleet_state,
        retirement_proof=retirement_proof,
        applied_event_checker=applied_event_checker,
        expected_tenant_id=expected_tenant_id,
    )
    if not plan["eligible_for_apply"]:
        return {
            **plan,
            "status": "blocked",
            "receipt_path": str(receipt_path),
        }

    expected_binding_id = (
        plan["binding_protection"].get("binding_id")
        if isinstance(plan.get("binding_protection"), Mapping)
        else None
    )
    bound_tenant_id = normalized_expected_tenant or plan.get("tenant_id")
    initial_protection_tenant_id = (
        plan["binding_protection"].get("tenant_id")
        if isinstance(plan.get("binding_protection"), Mapping)
        else None
    )
    pre_temp_sig = tuple(plan["temp_before"]["stat_sig"])
    pre_target_sig = tuple(plan["target_before"]["stat_sig"])

    if _before_lock_hook is not None:
        _before_lock_hook()

    pending_receipt: Optional[Dict[str, Any]] = None
    pending_receipt_sig: Optional[tuple[int, int, int, int, int, int]] = None
    pending_receipt_sha256: Optional[str] = None
    refreshed_pre_unlink_protection: Optional[Dict[str, Any]] = None

    def _build_pending_receipt() -> Dict[str, Any]:
        return {
            "schema_version": OUTBOX_TEMP_RECONCILIATION_RECEIPT_SCHEMA,
            "operator_authorization": auth_text,
            "reconciled_at": _iso_now(),
            "action": plan["action"],
            "temp_path": str(temp_path),
            "target_path": str(target_path),
            "tenant_id": plan.get("tenant_id"),
            "age_seconds": plan["age_seconds"],
            "binding_protection": plan["binding_protection"],
            "temp_before": plan["temp_before"],
            "target_before": plan["target_before"],
            "target_after": plan["target_after"],
            "event_summary": plan["event_summary"],
            "unlink_status": "pending_unlink",
            "unlinked_at": None,
        }

    with atomic_write_guard(target_path, blocking=False) as acquired:
        if not acquired:
            return {
                **plan,
                "status": "blocked",
                "action": "blocked",
                "receipt_path": str(receipt_path),
                "blocking_reasons": ["directory_lock_contended"],
                "details": {"directory_lock_contended": "atomic_write_guard is currently held"},
            }
        ok_locks, held_locks, lock_err = _acquire_existing_target_locks(target_path)
        if not ok_locks:
            return {
                **plan,
                "status": "blocked",
                "action": "blocked",
                "receipt_path": str(receipt_path),
                "blocking_reasons": [lock_err or "target_lock_contended"],
            }
        try:
            if (
                PaperFleetReconciler._lstat_file_state(target_path) != ("regular", pre_target_sig)
                or PaperFleetReconciler._lstat_file_state(temp_path) != ("regular", pre_temp_sig)
            ):
                return {
                    **plan,
                    "status": "blocked",
                    "action": "blocked",
                    "receipt_path": str(receipt_path),
                    "blocking_reasons": ["stat_changed_before_apply"],
                    "details": {"stat_changed_before_apply": "temp or target changed before apply lock acquired"},
                }

            # Re-verify receipt absence and archive blockers under guard before any target mutation.
            if PaperFleetReconciler._lstat_file_state(receipt_path)[0] != "absent":
                return _blocked(
                    "receipt_path_conflict",
                    f"receipt already exists at {receipt_path}",
                )
            with _archive_dir_guard(receipt_path.parent, blocking=False) as (
                ag_ok,
                ag_state,
                ag_info,
            ):
                if not ag_ok:
                    return _blocked(
                        "archive_lock_contended" if ag_state == "contended" else "receipt_dir_invalid",
                        str(ag_info) if ag_info is not None else "archive directory unavailable",
                    )
                gate_prot, gate_err = _verify_archive_then_protection_gate(
                    fast_check=lambda: _check_pre_replace_fast_identities(
                        temp_path=temp_path,
                        target_path=target_path,
                        receipt_path=receipt_path,
                        expected_temp_sig=pre_temp_sig,
                        expected_target_sig=pre_target_sig,
                        held_locks=held_locks,
                        stat_changed_code="stat_changed_before_apply",
                    ),
                    expected_binding_id=expected_binding_id,
                    bound_tenant_id=bound_tenant_id,
                    initial_protection_tenant_id=initial_protection_tenant_id,
                    protection_fail_msg="binding protection check failed under guard",
                    drift_fail_msg="binding identity changed during under-guard protection refresh",
                    fast_after_archive_code="stat_changed_before_apply",
                    fast_after_archive_msg="state changed during under-guard archive verification",
                    fast_after_protection_code="stat_changed_before_apply",
                    fast_after_protection_msg="temp, target, or lock changed during protection refresh",
                    archive_dir_dev_ino=ag_info[1] if ag_state == "locked" and ag_info is not None else None,
                )
                if gate_err is not None:
                    return gate_err
                if gate_prot is not None:
                    plan["binding_protection"] = gate_prot

            candidate_receipt = _build_pending_receipt()
            ok_cand, cand_err = _validate_reconciliation_receipt(
                candidate_receipt,
                temp_path=temp_path,
                target_path=target_path,
                allowed_unlink_statuses={"pending_unlink"},
            )
            if not ok_cand:
                return _blocked(
                    "receipt_validation_failed",
                    f"constructed receipt failed audit validation before apply: {cand_err}",
                )

            expected_target_sig = pre_target_sig
            if plan["action"] == "merge_and_unlink":
                if merged_text is None:
                    return _blocked("internal_missing_merged_text", "merge_and_unlink missing merged payload")
                # Never call atomic_write_text() here because atomic_write_guard already holds
                # the parent directory flock and a second blocking flock would deadlock.
                # Naming matches extract_stale_temp_target / _is_stale_temp_candidate so a
                # hard-kill orphan is discoverable by the existing stale-temp sweep.
                staging_path = target_path.parent / f".{target_path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
                staging_fd = -1
                owned_staging_inode: Optional[tuple[int, int]] = None
                staging_replaced = False
                try:
                    staging_flags = (
                        os.O_WRONLY
                        | os.O_CREAT
                        | os.O_EXCL
                        | getattr(os, "O_NOFOLLOW", 0)
                    )
                    staging_fd = os.open(staging_path, staging_flags, 0o600)
                    st_info = os.fstat(staging_fd)
                    owned_staging_inode = (st_info.st_dev, st_info.st_ino)
                    merged_bytes = merged_text.encode("utf-8")
                    _write_all_bytes(staging_fd, merged_bytes)
                    os.fsync(staging_fd)
                    post_fsync_st = os.fstat(staging_fd)
                    if (
                        not stat.S_ISREG(post_fsync_st.st_mode)
                        or (post_fsync_st.st_dev, post_fsync_st.st_ino) != owned_staging_inode
                        or post_fsync_st.st_size != len(merged_bytes)
                    ):
                        return _blocked(
                            "staging_changed_before_replace",
                            "owned staging file failed post-fsync identity/size verification",
                        )
                    expected_staging_sig = PaperFleetReconciler._stat_identity_sig(post_fsync_st)
                    os.close(staging_fd)
                    staging_fd = -1
                    verified_staging = parse_strict_paper_outbox_file(staging_path)
                    if (
                        verified_staging["status"] != "ok"
                        or verified_staging["bytes"] != len(merged_bytes)
                        or verified_staging["sha256"] != plan["target_after"]["sha256"]
                        or verified_staging["stat_sig"] != expected_staging_sig
                        or owned_staging_inode is None
                        or (verified_staging["stat_sig"][0], verified_staging["stat_sig"][1]) != owned_staging_inode
                    ):
                        return _blocked(
                            "staging_changed_before_replace",
                            "owned staging file failed pre-replace content/sha256 verification",
                        )
                    ok_fast_rep0, fast_rep0_code, fast_rep0_err = _check_pre_replace_fast_identities(
                        temp_path=temp_path,
                        target_path=target_path,
                        receipt_path=receipt_path,
                        expected_temp_sig=pre_temp_sig,
                        expected_target_sig=pre_target_sig,
                        held_locks=held_locks,
                        staging_path=staging_path,
                        expected_staging_sig=expected_staging_sig,
                        stat_changed_code="stat_changed_before_replace",
                    )
                    if not ok_fast_rep0:
                        return _blocked(
                            fast_rep0_code or "stat_changed_before_replace",
                            fast_rep0_err or "state changed during staging I/O before replace",
                        )
                    with _archive_dir_guard(receipt_path.parent, blocking=False) as (
                        ag_ok,
                        ag_state,
                        ag_info,
                    ):
                        if not ag_ok:
                            return _blocked(
                                "archive_lock_contended"
                                if ag_state == "contended"
                                else "receipt_dir_invalid",
                                str(ag_info) if ag_info is not None else "archive directory unavailable",
                            )
                        gate_prot, gate_err = _verify_archive_then_protection_gate(
                            fast_check=lambda: _check_pre_replace_fast_identities(
                                temp_path=temp_path,
                                target_path=target_path,
                                receipt_path=receipt_path,
                                expected_temp_sig=pre_temp_sig,
                                expected_target_sig=pre_target_sig,
                                held_locks=held_locks,
                                staging_path=staging_path,
                                expected_staging_sig=expected_staging_sig,
                                stat_changed_code="stat_changed_before_replace",
                            ),
                            expected_binding_id=expected_binding_id,
                            bound_tenant_id=bound_tenant_id,
                            initial_protection_tenant_id=initial_protection_tenant_id,
                            protection_fail_msg="binding protection check failed before replace",
                            drift_fail_msg="binding identity changed during pre-replace protection refresh",
                            fast_after_archive_code="stat_changed_before_replace",
                            fast_after_archive_msg="state changed during pre-replace archive verification",
                            fast_after_protection_code="stat_changed_before_replace",
                            fast_after_protection_msg="state changed during pre-replace protection refresh",
                            archive_dir_dev_ino=ag_info[1]
                            if ag_state == "locked" and ag_info is not None
                            else None,
                        )
                        if gate_err is not None:
                            return gate_err
                        if gate_prot is not None:
                            plan["binding_protection"] = gate_prot
                        os.replace(staging_path, target_path)
                        staging_replaced = True
                        _fsync_dir(target_path.parent)
                except OSError as exc:
                    return _blocked("target_merge_write_failed", str(exc))
                finally:
                    if staging_fd >= 0:
                        with contextlib.suppress(OSError):
                            os.close(staging_fd)
                    if not staging_replaced:
                        _unlink_owned_staging_file(staging_path, owned_staging_inode)

                post_target = parse_strict_paper_outbox_file(target_path)
                if (
                    post_target["status"] != "ok"
                    or post_target["sha256"] != plan["target_after"]["sha256"]
                    or post_target["stat_sig"] is None
                    or owned_staging_inode is None
                    or (post_target["stat_sig"][0], post_target["stat_sig"][1]) != owned_staging_inode
                ):
                    return _blocked(
                        "post_merge_verification_failed",
                        "merged target failed strict post-write verification",
                    )
                expected_target_sig = post_target["stat_sig"]

            if plan["action"] != "merge_and_unlink":
                if protection_state_provider is not None:
                    ok_src_pub, src_pub_err = _verify_latest_protection_sources()
                    if not ok_src_pub:
                        return _blocked(
                            "protection_source_drifted",
                            src_pub_err or "protection source drifted before receipt creation",
                        )
                if applied_event_checker is not None:
                    ok_proof_pub, proof_pub_err = _verify_applied_event_checker_sources(
                        applied_event_checker
                    )
                    if not ok_proof_pub:
                        return _blocked(
                            "applied_events_source_drifted",
                            proof_pub_err
                            or "applied-events proof source drifted before receipt creation",
                        )

            pending_receipt = _build_pending_receipt()
            ok_pend, pend_err = _validate_reconciliation_receipt(
                pending_receipt,
                temp_path=temp_path,
                target_path=target_path,
                allowed_unlink_statuses={"pending_unlink"},
            )
            if not ok_pend:
                return _blocked(
                    "receipt_validation_failed",
                    f"constructed receipt failed audit validation before publish: {pend_err}",
                )
            ok_w, pub_code, pub_err, pending_receipt_sig, pending_receipt_sha256 = _publish_receipt_no_clobber(
                receipt_path,
                pending_receipt,
            )
            if not ok_w or pending_receipt_sig is None or not pending_receipt_sha256:
                return _blocked(
                    pub_code or "receipt_write_failed",
                    pub_err or "failed to persist receipt before unlink",
                )

            if _before_unlink_hook is not None:
                _before_unlink_hook()

            ok_pre, pre_code, pre_err = _verify_pre_unlink_state(
                temp_path=temp_path,
                target_path=target_path,
                receipt_path=receipt_path,
                expected_temp_sig=pre_temp_sig,
                expected_target_sig=expected_target_sig,
                expected_target_sha256=plan["target_after"]["sha256"],
                expected_receipt_sig=pending_receipt_sig,
                expected_receipt_sha256=pending_receipt_sha256,
                held_locks=held_locks,
            )
            if not ok_pre:
                return _blocked(
                    pre_code or "target_changed_before_unlink",
                    pre_err or "pre-unlink verification failed; receipt left as pending_unlink",
                    receipt_path=str(receipt_path),
                    unlink_status="pending_unlink",
                )

            with _archive_dir_guard(receipt_path.parent, blocking=False) as (
                ag_ok,
                ag_state,
                ag_info,
            ):
                if not ag_ok or ag_state != "locked" or ag_info is None:
                    reason = (
                        "archive_lock_contended"
                        if ag_state == "contended"
                        else "receipt_dir_invalid"
                    )
                    return _blocked(
                        reason,
                        str(ag_info)
                        if not ag_ok and ag_info is not None
                        else "archive directory unavailable before unlink",
                        receipt_path=str(receipt_path),
                        unlink_status="pending_unlink",
                    )
                gate_prot, gate_err = _verify_archive_then_protection_gate(
                    fast_check=lambda: _check_pre_unlink_fast_identities(
                        temp_path=temp_path,
                        target_path=target_path,
                        receipt_path=receipt_path,
                        expected_temp_sig=pre_temp_sig,
                        expected_target_sig=expected_target_sig,
                        expected_receipt_sig=pending_receipt_sig,
                        held_locks=held_locks,
                    ),
                    expected_binding_id=expected_binding_id,
                    bound_tenant_id=bound_tenant_id,
                    initial_protection_tenant_id=initial_protection_tenant_id,
                    protection_fail_msg="binding protection check failed before unlink",
                    drift_fail_msg="binding identity changed during pre-unlink protection refresh",
                    fast_after_archive_code="target_changed_before_unlink",
                    fast_after_archive_msg="state changed during pre-unlink archive verification",
                    fast_after_protection_code="target_changed_before_unlink",
                    fast_after_protection_msg="state changed during pre-unlink protection refresh",
                    extra_blocked={
                        "receipt_path": str(receipt_path),
                        "unlink_status": "pending_unlink",
                    },
                    archive_dir_dev_ino=ag_info[1],
                )
                if gate_err is not None:
                    return gate_err
                if gate_prot is not None:
                    refreshed_pre_unlink_protection = gate_prot

                try:
                    os.unlink(temp_path)
                    _fsync_dir(target_path.parent)
                except OSError as exc:
                    return _blocked(
                        "unlink_failed",
                        f"unlink failed after receipt write: {exc}",
                        receipt_path=str(receipt_path),
                        unlink_status="pending_unlink",
                    )
        finally:
            _release_target_locks(held_locks)

    assert pending_receipt is not None
    assert pending_receipt_sig is not None
    assert pending_receipt_sha256 is not None
    final_receipt = deepcopy(pending_receipt)
    if refreshed_pre_unlink_protection is not None:
        final_receipt["binding_protection"] = refreshed_pre_unlink_protection
    final_receipt["unlink_status"] = "unlinked"
    final_receipt["unlinked_at"] = _iso_now()
    ok_fin_val, fin_val_err = _validate_reconciliation_receipt(
        final_receipt,
        temp_path=temp_path,
        target_path=target_path,
        allowed_unlink_statuses={"unlinked"},
    )
    if not ok_fin_val:
        return _blocked(
            "receipt_finalize_failed",
            f"final receipt failed audit validation before finalize: {fin_val_err}",
            receipt_path=str(receipt_path),
            unlink_status="unlinked_receipt_pending",
        )
    ok_final, _final_code, final_err = _finalize_receipt_conditional(
        receipt_path,
        final_receipt,
        pending_receipt_sig,
        pending_receipt_sha256,
    )
    if not ok_final:
        return _blocked(
            "receipt_finalize_failed",
            f"temp was unlinked but updating receipt to unlinked failed: {final_err}",
            receipt_path=str(receipt_path),
            unlink_status="unlinked_receipt_pending",
        )

    return {
        "status": "reconciled",
        "action": plan["action"],
        "temp_path": str(temp_path),
        "target_path": str(target_path),
        "receipt_path": str(receipt_path),
        "unlink_status": "unlinked",
        "age_seconds": plan["age_seconds"],
        "binding_protection": final_receipt["binding_protection"],
        "temp_before": plan["temp_before"],
        "target_before": plan["target_before"],
        "target_after": plan["target_after"],
        "event_summary": plan["event_summary"],
    }


def _build_production_leader_store() -> Any:
    lease_path = str(os.getenv("RECONCILER_LEADER_LEASE_PATH") or "").strip()
    if lease_path:
        return FileFencedLeaderStore(lease_path)

    redis_url = str(
        os.getenv("RECONCILER_LEADER_REDIS_URL")
        or os.getenv("SIGNAL_STORE_URL")
        or "redis://signal-store:6379"
    ).strip()
    if not redis_url.startswith(("redis://", "rediss://")):
        raise RuntimeError(
            "Paper fleet reconciler requires a Redis leader URL or an explicit "
            "RECONCILER_LEADER_LEASE_PATH"
        )
    try:
        import redis
    except ImportError as exc:  # pragma: no cover - runtime image contract
        raise RuntimeError("redis package is required for reconciler leader fencing") from exc
    return RedisFencedLeaderStore(
        redis.Redis.from_url(redis_url, decode_responses=True)
    )


def get_reconciler() -> PaperFleetReconciler:
    global _RECONCILER
    if _RECONCILER is None:
        _RECONCILER = PaperFleetReconciler(
            leader_store=_build_production_leader_store(),
        )
    return _RECONCILER


# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------

class _Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        return

    def _write_json(self, status_code: int, body: Dict[str, Any]) -> None:
        payload = json.dumps(body).encode("utf-8")
        try:
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            log.debug("client disconnected before fleet reply completed: %s", self.path)

    def do_GET(self) -> None:  # noqa: N802
        recon = get_reconciler()
        if self.path in {"/livez"}:
            self._write_json(200, {"status": "live"})
            return
        if self.path in {"/", "/healthz", "/readyz"}:
            snap = recon.snapshot(include_ended_monitoring_sessions=False)
            ready = recon.is_ready() and snap.get("last_error") is None
            code = 200 if ready else 503
            self._write_json(code, {**snap, "ready": ready, "live": True})
            return
        if self.path == "/api/fleet/state":
            self._write_json(200, recon.snapshot())
            return
        self._write_json(404, {"status": "not_found", "path": self.path})


def main() -> None:
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
    recon = get_reconciler()
    recon.start()
    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "8011"))
    server = ThreadingHTTPServer((host, port), _Handler)
    print(
        json.dumps(
            {
                "message": "paper fleet reconciler ready",
                "reconciler": "paper_fleet_reconciler",
                "port": port,
                "runtime_manager_url": recon._url or None,
                "poll_interval_seconds": recon._poll_interval,
            }
        ),
        flush=True,
    )
    try:
        server.serve_forever()
    finally:
        recon.stop()


if __name__ == "__main__":
    main()
