"""Durable BFF downstream infrastructure-health controller.

The controller owns only BFF-side observation and delivery intent.  Telemetry
remains authoritative in ``telemetry-ingest-svc`` and incidents remain owned by
the incidents service.

Key guarantees
--------------
* Infrastructure telemetry uses the strict non-trading schema and contains no
  RuntimeBinding, capital, artifact, or execution-stage identity.
* A SQLite WAL ledger persists probe state, incident mappings, probe-window
  leases, error-rate windows, and a delivery outbox.
* Stable observation IDs plus shared window leases deduplicate retries,
  restarts, and replicas that share the BFF data volume.
* Telemetry and incident operations keep the same source event ID.  Delivery is
  at-least-once with bounded exponential backoff, DLQ, and explicit replay.
* Ordering: incident_resolve depends on its incident_open and stays strict
  (never sent before the open is delivered).  A telemetry dependency is
  settled once delivered, dead_letter or quarantined, so an infrastructure
  incident is never held back by a failed telemetry write; the incident is
  sent with its evidence stating telemetry was not delivered.  Pending, retry
  or claimed dependencies still block.  The delivery age bound and quarantine
  remain the last resort.
* An incident mapping is not cleared until the incidents authority confirms the
  recovery transition.
* Undelivered rows with no delivery activity inside the delivery age bound are
  quarantined instead of being delivered as current health truth; quarantine
  releases any incident mapping they held so a new failure opens a new incident.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence

import services.background_worker_health as _background_worker_health
import services.evolution.worker_health as _evolution_worker_health
import services.worker_health as _worker_health
from services.service_token_file import configured_service_token

log = logging.getLogger(__name__)

# Loop 12 controller contract; docs/deployment/loop-catalog.registry.json
# declares the same name and queries for bff_health_monitoring.
LOOP_12_CONTROLLER_NAME = "bff_downstream_health_monitor"
LOOP_12_DESIRED_STATE_QUERY = "configured downstream health target registry"
LOOP_12_ACTUAL_STATE_QUERY = "/bff/v5/downstream-health"

INFRASTRUCTURE_HEALTH_SCHEMA_VERSION = "pantheon.infrastructure-health/1"
INFRASTRUCTURE_HEALTH_PRODUCER = "control-plane-bff"
INFRASTRUCTURE_HEALTH_PATH = "/api/v1/telemetry/infrastructure-health"
INFRASTRUCTURE_INCIDENT_PATH = "/api/incidents/consume-infrastructure-health"
INFRASTRUCTURE_INCIDENT_RECONCILE_PATH = "/api/incidents/reconcile-infrastructure-health"
ORPHAN_RECOVERED_REASON = "orphan_recovered"
_DELIVERY_HISTORY_RETENTION_SECONDS = 7 * 24 * 60 * 60
_DELIVERY_PRUNE_BATCH_SIZE = 3500
# Delivered telemetry rows only need to live while a re-queue of the same
# window is still possible; incident channels, dead letters and the replay
# audit keep the longer history above.
_TELEMETRY_DELIVERED_RETENTION_SECONDS = 24 * 60 * 60
# Unchanged healthy targets emit one "still ok" sample per interval; state
# transitions, recoveries and incident openings always emit.
_TELEMETRY_SAMPLE_INTERVAL_SECONDS = 60 * 60
_STORAGE_MAINTENANCE_INTERVAL_SECONDS = 60.0
_VACUUM_CHUNK_PAGES = 256
_VACUUM_BUDGET_SECONDS = 0.2
_VACUUM_BUSY_TIMEOUT_MS = 250
_AUTO_VACUUM_INCREMENTAL = 2
# One-time rebuild only once the live data is small enough that VACUUM holds
# the writer lock for well under a probe interval.
_REBUILD_MAX_LIVE_BYTES = 192 * 1024 * 1024
_LIST_DELIVERIES_DEFAULT_LIMIT = 500
# Undelivered health rows older than this no longer describe current health.
_DELIVERY_MAX_AGE_SECONDS = 6 * 60 * 60
_STALE_DELIVERY_ERROR = "stale_beyond_delivery_age_bound"
_WINDOW_HISTORY_RETENTION_SECONDS = 24 * 60 * 60

# Compatibility exports.  They are deliberately empty/non-trading and must
# never be copied into an infrastructure event or incident request.
_SENTINEL_BINDING_ID = ""
_SENTINEL_STAGE = ""

_POST_HEADERS: contextvars.ContextVar[Dict[str, str]] = contextvars.ContextVar(
    "bff_health_post_headers",
    default={},
)
_TARGET_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,99}$")

_GLOBAL_HEALTH_MONITOR: Optional[DownstreamHealthMonitor] = None


def get_downstream_health_monitor() -> Optional[DownstreamHealthMonitor]:
    """Return the registered global DownstreamHealthMonitor instance, if any."""
    return _GLOBAL_HEALTH_MONITOR


def set_downstream_health_monitor(monitor: Optional[DownstreamHealthMonitor]) -> None:
    """Set the registered global DownstreamHealthMonitor instance."""
    global _GLOBAL_HEALTH_MONITOR
    _GLOBAL_HEALTH_MONITOR = monitor



@dataclass(frozen=True)
class DownstreamTarget:
    name: str
    base_url: str
    health_path: str = "/__health__"
    component_kind: str = "http_service"
    source_env: str = "explicit"

    def __post_init__(self) -> None:
        if not self.name or not _TARGET_NAME_RE.fullmatch(self.name):
            raise ValueError(f"invalid health target name: {self.name!r}")
        if not self.base_url or not self.base_url.startswith(("http://", "https://", "file://")):
            raise ValueError(f"health target {self.name!r} base_url must use http(s) or file: {self.base_url!r}")
        if self.component_kind != "file_worker" and not self.base_url.startswith(("http://", "https://")):
            raise ValueError(f"health target {self.name!r} base_url must use http(s): {self.base_url!r}")
        if self.component_kind == "http_service" and (not self.health_path or not self.health_path.startswith("/") or " " in self.health_path):
            raise ValueError(f"health target {self.name!r} health_path must start with '/': {self.health_path!r}")
        if not self.component_kind:
            raise ValueError(f"health target {self.name!r} component_kind cannot be empty")

    @property
    def health_url(self) -> str:
        return f"{self.base_url.rstrip('/')}/{self.health_path.lstrip('/')}"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "base_url": self.base_url,
            "health_path": self.health_path,
            "health_url": self.health_url,
            "component_kind": self.component_kind,
            "source_env": self.source_env,
        }


# services/telemetry/telemetry_event.schema.json restricts component.component_kind
# to this set.  Configured target kinds are descriptive labels (for example
# "runtime-owner-api") that only the BFF understands, so events carry the schema
# value and keep the configured label in metadata.configured_component_kind.
_TELEMETRY_COMPONENT_KINDS = frozenset(
    {"http_service", "queue", "database", "cache", "scheduler", "external_api"}
)


def telemetry_component_kind(configured_kind: str) -> str:
    """Map a configured target kind to a telemetry-schema component_kind.

    File-heartbeat workers are periodic background jobs and map to
    ``scheduler``; every other kind is probed over HTTP and maps to
    ``http_service`` unless it is already a schema value.
    """
    if configured_kind in _TELEMETRY_COMPONENT_KINDS:
        return configured_kind
    if configured_kind == "file_worker":
        return "scheduler"
    return "http_service"


# The environment names provisioned on the operator-bff service.  Aliases are
# grouped so a single configured service is probed exactly once.
_DEFAULT_TARGET_SPECS: Sequence[tuple[str, Sequence[str]]] = (
    ("runtime-manager", ("PANTHEON_RUNTIME_MANAGER_URL", "PANTHEON_INTERNAL_API_URL")),
    ("paper-fleet-reconciler", ("PANTHEON_PAPER_FLEET_RECONCILER_URL",)),
    ("governance", ("PANTHEON_GOVERNANCE_APPROVAL_API_URL", "PANTHEON_GOVERNANCE_SERVICE_URL")),
    ("promotion", ("PANTHEON_PROMOTION_API_URL",)),
    ("deployment", ("PANTHEON_DEPLOYMENT_API_URL", "PANTHEON_DEPLOYMENT_SERVICE_URL")),
    ("capital", ("PANTHEON_CAPITAL_API_URL", "PANTHEON_CAPITAL_SERVICE_URL")),
    ("evolution", ("PANTHEON_EVOLUTION_API_URL",)),
    ("incidents", ("PANTHEON_INCIDENTS_API_URL", "PANTHEON_INCIDENTS_URL")),
    ("postmortems", ("PANTHEON_POSTMORTEMS_API_URL",)),
    ("telemetry", ("PANTHEON_TELEMETRY_API_URL", "PANTHEON_TELEMETRY_URL")),
    ("lineage-read", ("PANTHEON_LINEAGE_READ_URL",)),
    ("registry", ("PANTHEON_REGISTRY_API_URL", "PANTHEON_REGISTRY_URL")),
    ("consultation", ("PANTHEON_CONSULTATION_API_URL",)),
    ("source-ingest", ("PANTHEON_SOURCE_INGEST_API_URL", "PANTHEON_SOURCE_INGEST_URL")),
    ("search", ("PANTHEON_SEARCH_API_URL",)),
    ("training-session", ("PANTHEON_TRAINING_SESSION_API_URL",)),
    ("policy-learning", ("PANTHEON_POLICY_LEARNING_API_URL",)),
    ("research-orchestrator", ("PANTHEON_RESEARCH_ORCHESTRATOR_API_URL",)),
    ("research-worker-gateway", ("PANTHEON_RESEARCH_WORKER_GATEWAY_API_URL",)),
    ("reconciliation-drift", ("PANTHEON_RECONCILIATION_DRIFT_API_URL",)),
    ("memory", ("PANTHEON_MEMORY_API_URL", "PANTHEON_MEMORY_SERVICE_URL")),
    ("openclaw-gateway-adapter", ("PANTHEON_OPENCLAW_GATEWAY_ADAPTER_URL",)),
    ("persona", ("PANTHEON_PERSONA_API_URL",)),
)

_DEFAULT_WORKER_SPECS: Sequence[tuple[str, tuple[str, str]]] = (
    ("paper-signal-producer", ("PAPER_PRODUCER_HEALTH_FILE", "/data/health/paper-signal-producer-health.json")),
    ("consultation-workflow-executor", ("CONSULTATION_WORKFLOW_EXECUTOR_HEALTH_FILE", "/data/health/workflow-health.json")),
    ("shadow-eval-scheduler", ("SHADOW_EVAL_SCHEDULER_HEALTH_FILE", "/data/health/policy-learning-shadow-eval-scheduler-health.json")),
    ("deployment-outbox-consumer", ("DEPLOYMENT_OUTBOX_CONSUMER_HEALTH_FILE", "/data/health/deployment-outbox-consumer-health.json")),
    ("reconciliation-drift-consumer", ("RECONCILIATION_DRIFT_CONSUMER_HEALTH_FILE", "/data/health/reconciliation-drift-consumer-health.json")),
    ("reconciliation-drift-scheduler", ("RECONCILIATION_DRIFT_SCHEDULER_HEALTH_FILE", "/data/health/reconciliation-drift-scheduler-health.json")),
    ("reconciliation-drift-incident-listener", ("RECONCILIATION_DRIFT_INCIDENT_LISTENER_HEALTH_FILE", "/data/health/reconciliation-drift-incident-listener-health.json")),
    ("evolution-scheduler", ("EVOLUTION_SCHEDULER_HEALTH_FILE", "/data/health/evolution-scheduler-health.json")),
    ("evolution-dispatch", ("EVOLUTION_DISPATCH_HEALTH_FILE", "/data/health/evolution-dispatch-health.json")),
    ("evolution-threshold-sweep", ("EVOCHAIN_THRESHOLD_SWEEP_HEALTH_FILE", "/data/health/evolution-threshold-sweep-health.json")),
)

_DYNAMIC_URL_EXCLUSIONS = {
    "PANTHEON_BFF_URL",
    "PANTHEON_BFF_OIDC_DISCOVERY_URL",
    "PANTHEON_RUNTIME_OIDC_DISCOVERY_URL",
}


def _utc_now_rfc3339() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _rfc3339_seconds_ago(seconds: float) -> str:
    return (
        datetime.fromtimestamp(time.time() - max(0.0, float(seconds)), tz=timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _parse_rfc3339(value: str) -> datetime:
    normalized = str(value or "").strip()
    if normalized.endswith("Z"):
        normalized = f"{normalized[:-1]}+00:00"
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _window_start(value: str, seconds: float) -> str:
    width = max(1, int(seconds))
    epoch = int(_parse_rfc3339(value).timestamp())
    start = epoch - (epoch % width)
    return (
        datetime.fromtimestamp(start, tz=timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _stable_digest(payload: Mapping[str, Any]) -> str:
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _stable_event_id(
    *,
    tenant_id: str,
    producer: str,
    target_name: str,
    probe_kind: str,
    window_started_at: str,
) -> str:
    digest = _stable_digest(
        {
            "tenant_id": tenant_id,
            "producer": producer,
            "target_name": target_name,
            "probe_kind": probe_kind,
            "window_started_at": window_started_at,
        }
    )
    return f"infra-health-{digest[:32]}"


def _probe_http(url: str, timeout: float) -> tuple[bool, int, str]:
    """Return ``(ok, status_code, failure_reason)`` for one health endpoint.

    Worker functional health overrides process readiness: even when the HTTP
    status code is 200, if the JSON response body indicates the worker is
    not ready, not live, degraded, or unhealthy, the probe fails closed.
    """

    req = urllib.request.Request(
        url,
        headers={"Accept": "application/json"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status_code = int(resp.status)
            if not (200 <= status_code < 300):
                return False, status_code, f"HTTP {status_code}"
            raw_body = resp.read()
            if raw_body:
                try:
                    payload = json.loads(raw_body.decode("utf-8"))
                    if isinstance(payload, dict):
                        is_ready = payload.get("ready")
                        if is_ready is False:
                            reason = payload.get("reason") or payload.get("message") or "worker reported ready=false"
                            return False, status_code, f"functional_unready: {reason}"
                        is_live = payload.get("live")
                        if is_live is False:
                            reason = payload.get("reason") or payload.get("message") or "worker reported live=false"
                            return False, status_code, f"functional_not_live: {reason}"
                        is_ok = payload.get("ok")
                        if is_ok is False:
                            reason = payload.get("reason") or payload.get("message") or "worker reported ok=false"
                            return False, status_code, f"functional_not_ok: {reason}"
                        payload_status = str(payload.get("status") or "").strip().lower()
                        if payload_status in {"degraded", "unhealthy", "failed", "down", "error", "unavailable"}:
                            reason = payload.get("reason") or payload.get("failure_reason") or payload.get("message") or f"worker reported status={payload_status}"
                            return False, status_code, f"functional_degraded: {reason}"
                except (json.JSONDecodeError, UnicodeDecodeError):
                    pass
            return True, status_code, ""
    except urllib.error.HTTPError as exc:
        return False, int(exc.code), f"HTTP {exc.code}"
    except urllib.error.URLError as exc:
        return False, -1, f"URLError: {getattr(exc, 'reason', exc)}"
    except OSError as exc:
        return False, -1, f"OSError: {exc}"
    except Exception as exc:  # noqa: BLE001
        return False, -1, f"unexpected: {exc}"


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
        return val if val > 0 else default
    except ValueError:
        return default


def _probe_file_health(
    file_path: str,
    timeout: float = 0.0,
    *,
    target_name: Optional[str] = None,
) -> tuple[bool, int, str]:
    """Return (ok, status_code, failure_reason) for a file-backed worker health document."""
    resolved_target = target_name or ""
    p = Path(file_path)
    if not p.exists():
        return False, 404, f"worker health file missing: {file_path}"
    try:
        with p.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
        if not isinstance(payload, dict):
            return False, 500, "worker health payload is not an object"

        # General boolean readiness guards with reason extraction
        if payload.get("ready") is False:
            reason = (
                payload.get("reason")
                or payload.get("failure_reason")
                or payload.get("error_code")
                or payload.get("message")
                or "ready=false"
            )
            return False, 500, f"functional_unready: {reason}"
        if payload.get("ok") is False:
            reason = (
                payload.get("reason")
                or payload.get("failure_reason")
                or payload.get("error_code")
                or payload.get("message")
                or "ok=false"
            )
            return False, 500, f"functional_not_ok: {reason}"
        if payload.get("live") is False:
            reason = (
                payload.get("reason")
                or payload.get("failure_reason")
                or payload.get("error_code")
                or payload.get("message")
                or "live=false"
            )
            return False, 500, f"functional_not_live: {reason}"

        status_str = str(payload.get("status") or "").strip().lower()
        if status_str in {"degraded", "unhealthy", "failed", "down", "error", "unavailable"}:
            reason = (
                payload.get("reason")
                or payload.get("failure_reason")
                or payload.get("error_code")
                or payload.get("message")
                or f"status={status_str}"
            )
            return False, 500, f"functional_degraded: {reason}"

        # Consultation workflow executor has its own inline recipe
        if resolved_target in {"consultation-workflow-executor", "consultation-svc"}:
            fh = payload.get("functional_health")
            if not isinstance(fh, Mapping) or fh.get("ready") is not True:
                return False, 500, "consultation-workflow-executor functional_health.ready is false"
            try:
                blocked = int(fh.get("blocked_count") or 0)
                dead_letter = int(fh.get("dead_letter_count") or 0)
            except (ValueError, TypeError):
                return False, 500, "consultation-workflow-executor functional_health counts invalid"
            if blocked != 0:
                return False, 500, f"consultation-workflow-executor functional_degraded: blocked_count={blocked} (must be 0)"
            if dead_letter != 0:
                return False, 500, f"consultation-workflow-executor functional_degraded: dead_letter_count={dead_letter} (must be 0)"
            age_seconds = max(0.0, time.time() - p.stat().st_mtime)
            if age_seconds > 90.0:
                return False, -1, f"consultation-workflow-executor health is stale: age_seconds={age_seconds:.1f} max_age_seconds=90.0"
            return True, 200, ""

        # Fundamental worker contract: status must be ok and ticks >= 1
        status = payload.get("status")
        ticks = payload.get("ticks")
        if status != "ok":
            return False, 500, f"worker health status is not ok: status={status!r}"
        if not isinstance(ticks, (int, float)) or int(ticks) < 1:
            return False, 500, f"worker health has unready ticks: ticks={ticks!r}"

        # Delegate to existing lightweight worker validators for identity, safety, and cadence
        if resolved_target == "paper-signal-producer":
            interval = max(1, int(_env_float("PAPER_PRODUCER_INTERVAL_SECONDS", 60.0)))
            max_age = max(60.0, float(interval * 3))
            rc = _worker_health.healthcheck(
                health_file=str(p),
                interval_seconds=interval,
                worker_name="paper-signal-producer",
                expected={
                    "execution_mode": "paper",
                    "live_capital_enabled": False,
                    "live_order_submission_enabled": False,
                },
            )
            # Docker validates completed-loop liveness above. BFF observes
            # functionality immediately; the release probe owns its own grace.
            # Older producer snapshots have no separate functional status.
            if (rc == 0 and "functional_status" in payload
                    and payload["functional_status"] != "ok"):
                reasons = payload.get("functional_reasons")
                reason = (json.dumps(reasons, sort_keys=True) if reasons
                          else f"functional_status={payload['functional_status']}")
                return False, 500, f"paper-signal-producer functional_degraded: {reason}"
        elif resolved_target in {"shadow-eval-scheduler", "policy-learning-shadow-eval-scheduler"}:
            interval = max(1, int(_env_float("SHADOW_EVAL_SCHEDULER_INTERVAL_SECONDS", 3600.0)))
            max_age = max(60.0, float(interval * 3))
            rc = _worker_health.healthcheck(
                health_file=str(p),
                interval_seconds=interval,
                worker_name="policy-learning-shadow-eval-scheduler",
                expected={
                    "production_training": "fail_closed",
                },
            )
        elif resolved_target == "deployment-outbox-consumer":
            interval = _env_float("DEPLOYMENT_OUTBOX_CONSUMER_INTERVAL_SECONDS", 10.0)
            max_age_env = os.getenv("DEPLOYMENT_OUTBOX_CONSUMER_HEALTH_MAX_AGE_SECONDS", "").strip()
            max_age = float(max_age_env) if max_age_env else max(60.0, interval * 3)
            cname = os.getenv("DEPLOYMENT_OUTBOX_CONSUMER_NAME", "deployment-outbox-consumer")
            import services.deployment.outbox_consumer_worker as _deployment_outbox_worker
            rc = _deployment_outbox_worker.healthcheck(
                health_file=str(p),
                interval_seconds=interval,
                consumer_name=cname,
                max_age_seconds=max_age,
            )
        elif resolved_target == "reconciliation-drift-consumer":
            interval = _env_float("RECONCILIATION_DRIFT_CONSUMER_INTERVAL_SECONDS", 60.0)
            max_age_env = os.getenv("RECONCILIATION_DRIFT_CONSUMER_HEALTH_MAX_AGE_SECONDS", "").strip()
            max_age = float(max_age_env) if max_age_env else max(300.0, interval * 3)
            rc = _background_worker_health.healthcheck(
                health_file=str(p),
                interval_seconds=interval,
                worker_name="reconciliation-drift-consumer",
                max_age_seconds=max_age,
            )
        elif resolved_target == "reconciliation-drift-scheduler":
            interval = _env_float("RECONCILIATION_DRIFT_SCHEDULER_INTERVAL_SECONDS", 300.0)
            max_age_env = os.getenv("RECONCILIATION_DRIFT_SCHEDULER_HEALTH_MAX_AGE_SECONDS", "").strip()
            max_age = float(max_age_env) if max_age_env else max(300.0, interval * 3)
            rc = _background_worker_health.healthcheck(
                health_file=str(p),
                interval_seconds=interval,
                worker_name="reconciliation-drift-scheduler",
                max_age_seconds=max_age,
            )
        elif resolved_target == "reconciliation-drift-incident-listener":
            interval = _env_float("RECONCILIATION_DRIFT_INCIDENT_LISTENER_INTERVAL_SECONDS", 15.0)
            max_age_env = os.getenv("RECONCILIATION_DRIFT_INCIDENT_LISTENER_HEALTH_MAX_AGE_SECONDS", "").strip()
            max_age = float(max_age_env) if max_age_env else max(300.0, interval * 3)
            rc = _background_worker_health.healthcheck(
                health_file=str(p),
                interval_seconds=interval,
                worker_name="reconciliation-drift-incident-listener",
                max_age_seconds=max_age,
            )
        elif resolved_target in {"evolution-scheduler", "evolution-daily-sweep-scheduler"}:
            interval = max(1, int(_env_float("EVOLUTION_SCHEDULER_INTERVAL_SECONDS", 86400.0)))
            max_age = max(60.0, float(interval * 3))
            rc = _evolution_worker_health.healthcheck(
                health_file=str(p),
                interval_seconds=interval,
                worker_name="evolution-scheduler",
            )
        elif resolved_target in {"evolution-dispatch", "evolution-dispatch-worker"}:
            interval = max(1, int(_env_float("EVOLUTION_DISPATCH_INTERVAL_SECONDS", 30.0)))
            max_age = max(60.0, float(interval * 3))
            rc = _evolution_worker_health.healthcheck(
                health_file=str(p),
                interval_seconds=interval,
                worker_name="evolution-dispatch",
            )
        elif resolved_target in {"evolution-threshold-sweep", "evolution-threshold-sweep-producer"}:
            interval = max(1, int(_env_float("EVOCHAIN_THRESHOLD_SWEEP_INTERVAL_SECONDS", 86400.0)))
            max_age = max(60.0, float(interval * 3))
            rc = _evolution_worker_health.healthcheck(
                health_file=str(p),
                interval_seconds=interval,
                worker_name="evolution-threshold-sweep",
            )
        else:
            max_age = 180.0
            age_seconds = max(0.0, time.time() - p.stat().st_mtime)
            if age_seconds > max_age:
                return False, -1, f"worker health file stale (age={age_seconds:.1f}s, max_age={max_age:.1f}s)"
            return True, 200, ""

        if rc != 0:
            age_seconds = max(0.0, time.time() - p.stat().st_mtime)
            if age_seconds > max_age:
                return False, -1, f"{resolved_target} health is stale: age_seconds={age_seconds:.1f} max_age_seconds={max_age:.1f}"
            payload_reason = (
                payload.get("reason")
                or payload.get("failure_reason")
                or payload.get("error_code")
                or payload.get("message")
            )
            if payload_reason:
                return False, 500, f"{resolved_target} functional failure: {payload_reason}"
            return False, 500, f"{resolved_target} healthcheck failed"

        return True, 200, ""
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        return False, 500, f"worker health JSON invalid: {exc}"
    except Exception as exc:
        return False, -1, f"unexpected file probe error: {exc}"


INCIDENT_CHANNELS = frozenset({"incident_open", "incident_resolve"})
INCIDENT_RETRY_WINDOW_SECONDS = 900.0
INCIDENT_MAX_BACKOFF_SECONDS = 60.0


def _post_json(url: str, body: Dict[str, Any], timeout: float) -> tuple[bool, int]:
    """POST JSON using request-scoped headers set by the delivery worker."""

    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        **_POST_HEADERS.get(),
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(body, sort_keys=True).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= int(resp.status) < 300, int(resp.status)
    except urllib.error.HTTPError as exc:
        return False, int(exc.code)
    except (urllib.error.URLError, OSError):
        return False, -1
    except Exception:  # noqa: BLE001
        return False, -1


def _is_legacy_open_body(existing_json: str, new_json: str) -> bool:
    """True when ``existing_json`` equals ``new_json`` minus ``created_at``."""

    try:
        old = json.loads(existing_json)
        new = json.loads(new_json)
    except ValueError:
        return False
    if not isinstance(old, dict) or not isinstance(new, dict):
        return False
    if "created_at" in old or "created_at" not in new:
        return False
    return {k: v for k, v in new.items() if k != "created_at"} == old


class DownstreamProbeResult:
    """Outcome of one interval or error-rate observation."""

    __slots__ = (
        "target_name",
        "ok",
        "status_code",
        "latency_ms",
        "checked_at",
        "failure_reason",
        "consecutive_failures",
        "probe_kind",
        "window_started_at",
        "sample_count",
        "failure_count",
        "error_rate",
    )

    def __init__(
        self,
        *,
        target_name: str,
        ok: bool,
        status_code: int,
        latency_ms: float,
        checked_at: str,
        failure_reason: Optional[str] = None,
        consecutive_failures: int = 0,
        probe_kind: str = "interval_probe",
        window_started_at: Optional[str] = None,
        sample_count: int = 1,
        failure_count: Optional[int] = None,
        error_rate: Optional[float] = None,
    ) -> None:
        self.target_name = target_name
        self.ok = bool(ok)
        self.status_code = int(status_code)
        self.latency_ms = max(0.0, float(latency_ms))
        self.checked_at = checked_at
        self.failure_reason = failure_reason
        self.consecutive_failures = max(0, int(consecutive_failures))
        self.probe_kind = probe_kind
        self.window_started_at = window_started_at or checked_at
        self.sample_count = max(0, int(sample_count))
        self.failure_count = (
            max(0, int(failure_count))
            if failure_count is not None
            else (0 if self.ok else 1)
        )
        self.error_rate = (
            float(error_rate)
            if error_rate is not None
            else (self.failure_count / self.sample_count if self.sample_count else 0.0)
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "target_name": self.target_name,
            "ok": self.ok,
            "status_code": self.status_code,
            "latency_ms": round(self.latency_ms, 1),
            "checked_at": self.checked_at,
            "failure_reason": self.failure_reason,
            "consecutive_failures": self.consecutive_failures,
            "probe_kind": self.probe_kind,
            "window_started_at": self.window_started_at,
            "sample_count": self.sample_count,
            "failure_count": self.failure_count,
            "error_rate": round(self.error_rate, 6),
        }

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "DownstreamProbeResult":
        return cls(
            target_name=str(row["target_name"]),
            ok=bool(row["ok"]),
            status_code=int(row["status_code"]),
            latency_ms=float(row["latency_ms"]),
            checked_at=str(row["checked_at"]),
            failure_reason=row.get("failure_reason"),
            consecutive_failures=int(row["consecutive_failures"]),
            probe_kind=str(row.get("probe_kind") or "interval_probe"),
            window_started_at=str(row.get("window_started_at") or row["checked_at"]),
            sample_count=int(row.get("sample_count") or 1),
            failure_count=int(row.get("failure_count") or 0),
            error_rate=float(row.get("error_rate") or 0.0),
        )


class _DurableHealthStore:
    """SQLite WAL ledger shared by BFF restarts and same-volume replicas."""

    def __init__(self, path: str) -> None:
        self.path = str(path)
        if self.path == ":memory:":
            raise ValueError("durable downstream health state cannot use :memory:")
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    @contextlib.contextmanager
    def _connect(self, busy_timeout_ms: int = 10000) -> Iterator[sqlite3.Connection]:
        """Yield a connection with sqlite's commit/rollback semantics, then close it."""
        connection = sqlite3.connect(
            self.path,
            timeout=busy_timeout_ms / 1000.0,
            isolation_level=None,
        )
        try:
            connection.row_factory = sqlite3.Row
            connection.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA synchronous = FULL")
            try:
                yield connection
            except BaseException:
                if connection.in_transaction:
                    connection.rollback()
                raise
            else:
                if connection.in_transaction:
                    connection.commit()
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._connect() as connection:
            if connection.execute("PRAGMA page_count").fetchone()[0] <= 2:
                # Brand-new file: pick incremental auto-vacuum before any
                # table exists (no rebuild needed).
                connection.execute(
                    f"PRAGMA auto_vacuum = {_AUTO_VACUUM_INCREMENTAL}"
                )
            legacy_table: Optional[str] = None
            existing_columns = {
                str(row["name"])
                for row in connection.execute(
                    "PRAGMA table_info(delivery_outbox)"
                ).fetchall()
            }
            if existing_columns and "delivery_id" not in existing_columns:
                legacy_table = "delivery_outbox_legacy_v0"
                suffix = 0
                while connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                    (legacy_table,),
                ).fetchone():
                    suffix += 1
                    legacy_table = f"delivery_outbox_legacy_v{suffix}"
                # Preserve every prior delivery receipt.  The legacy table has
                # incompatible CHECK constraints, so additive ALTERs cannot
                # safely evolve it to the new dependency/claim model.
                connection.execute(
                    f"ALTER TABLE delivery_outbox RENAME TO {legacy_table}"
                )
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS probe_windows (
                    target_name TEXT NOT NULL,
                    probe_kind TEXT NOT NULL,
                    window_started_at TEXT NOT NULL,
                    owner_id TEXT NOT NULL,
                    lease_until REAL NOT NULL,
                    completed_at TEXT,
                    PRIMARY KEY (target_name, probe_kind, window_started_at)
                );
                CREATE TABLE IF NOT EXISTS probe_state (
                    target_name TEXT PRIMARY KEY,
                    ok INTEGER NOT NULL,
                    status_code INTEGER NOT NULL,
                    latency_ms REAL NOT NULL,
                    checked_at TEXT NOT NULL,
                    failure_reason TEXT,
                    consecutive_failures INTEGER NOT NULL,
                    probe_kind TEXT NOT NULL,
                    window_started_at TEXT NOT NULL,
                    sample_count INTEGER NOT NULL,
                    failure_count INTEGER NOT NULL,
                    error_rate REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS error_windows (
                    target_name TEXT NOT NULL,
                    window_started_at TEXT NOT NULL,
                    sample_count INTEGER NOT NULL,
                    failure_count INTEGER NOT NULL,
                    latency_total_ms REAL NOT NULL,
                    last_status_code INTEGER NOT NULL,
                    last_detail TEXT,
                    last_observed_at TEXT NOT NULL,
                    PRIMARY KEY (target_name, window_started_at)
                );
                CREATE TABLE IF NOT EXISTS incident_mappings (
                    target_name TEXT PRIMARY KEY,
                    incident_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    opening_event_id TEXT NOT NULL,
                    create_delivery_id TEXT NOT NULL,
                    last_event_id TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS incident_recovery (
                    target_name TEXT PRIMARY KEY,
                    ok_streak INTEGER NOT NULL,
                    first_ok_epoch REAL NOT NULL,
                    recovered_epoch REAL
                );
                CREATE TABLE IF NOT EXISTS delivery_outbox (
                    delivery_id TEXT PRIMARY KEY,
                    event_id TEXT NOT NULL,
                    channel TEXT NOT NULL,
                    target_name TEXT NOT NULL,
                    url TEXT NOT NULL,
                    body_json TEXT NOT NULL,
                    dependency_ids_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    attempt_count INTEGER NOT NULL,
                    max_attempts INTEGER NOT NULL,
                    next_attempt_at REAL NOT NULL,
                    claim_owner TEXT,
                    claim_token TEXT,
                    claim_until REAL,
                    last_error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS delivery_outbox_due_idx
                    ON delivery_outbox(status, next_attempt_at, claim_until);
                CREATE INDEX IF NOT EXISTS delivery_outbox_event_idx
                    ON delivery_outbox(event_id);
                CREATE INDEX IF NOT EXISTS delivery_outbox_prune_idx
                    ON delivery_outbox(updated_at)
                    WHERE status IN ('delivered', 'dead_letter', 'quarantined');
                CREATE INDEX IF NOT EXISTS delivery_outbox_deps_idx
                    ON delivery_outbox(status, updated_at, delivery_id, dependency_ids_json)
                    WHERE dependency_ids_json <> '[]';
                CREATE INDEX IF NOT EXISTS probe_windows_completed_idx
                    ON probe_windows(completed_at)
                    WHERE completed_at IS NOT NULL;
                CREATE INDEX IF NOT EXISTS error_windows_observed_idx
                    ON error_windows(last_observed_at);
                CREATE TABLE IF NOT EXISTS delivery_status_counts (
                    status TEXT PRIMARY KEY,
                    count INTEGER NOT NULL
                );
                CREATE TRIGGER IF NOT EXISTS delivery_outbox_count_insert
                AFTER INSERT ON delivery_outbox
                BEGIN
                    INSERT INTO delivery_status_counts(status, count)
                    VALUES (NEW.status, 1)
                    ON CONFLICT(status) DO UPDATE
                    SET count = count + 1;
                END;
                CREATE TRIGGER IF NOT EXISTS delivery_outbox_count_delete
                AFTER DELETE ON delivery_outbox
                BEGIN
                    UPDATE delivery_status_counts
                    SET count = MAX(0, count - 1)
                    WHERE status = OLD.status;
                END;
                CREATE TRIGGER IF NOT EXISTS delivery_outbox_count_status_update
                AFTER UPDATE OF status ON delivery_outbox
                WHEN OLD.status <> NEW.status
                BEGIN
                    UPDATE delivery_status_counts
                    SET count = MAX(0, count - 1)
                    WHERE status = OLD.status;
                    INSERT INTO delivery_status_counts(status, count)
                    VALUES (NEW.status, 1)
                    ON CONFLICT(status) DO UPDATE
                    SET count = count + 1;
                END;
                CREATE TABLE IF NOT EXISTS delivery_replay_audit (
                    replay_id TEXT PRIMARY KEY,
                    actor_id TEXT NOT NULL,
                    approval_ref TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    event_id TEXT,
                    channel TEXT,
                    replayed_count INTEGER NOT NULL,
                    replayed_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS delivery_replay_audit_replayed_idx
                    ON delivery_replay_audit(replayed_at);
                """
            )
            if legacy_table is not None:
                self._migrate_legacy_outbox(connection, legacy_table)
            self._rebuild_delivery_counts(connection)

    def _rebuild_delivery_counts(self, connection: sqlite3.Connection) -> None:
        connection.execute("DELETE FROM delivery_status_counts")
        connection.execute(
            """
            INSERT INTO delivery_status_counts(status, count)
            SELECT status, COUNT(*) AS count
            FROM delivery_outbox INDEXED BY delivery_outbox_due_idx
            GROUP BY status
            """
        )

    def _migrate_legacy_outbox(
        self,
        connection: sqlite3.Connection,
        legacy_table: str,
    ) -> None:
        """Import the pre-L12 outbox without dropping pending delivery intent."""

        rows = connection.execute(
            f"SELECT * FROM {legacy_table} ORDER BY created_at, outbox_id"
        ).fetchall()
        telemetry_by_event = {
            str(row["event_id"]): str(row["outbox_id"])
            for row in rows
            if str(row["channel"]) == "telemetry"
        }
        incident_open_by_target: Dict[str, str] = {}
        for row in rows:
            if (
                str(row["channel"]) == "incident"
                and str(row["operation"]) == "open"
            ):
                incident_open_by_target[str(row["target_name"])] = str(
                    row["outbox_id"]
                )

        for row in rows:
            legacy_channel = str(row["channel"])
            operation = str(row["operation"])
            if legacy_channel == "telemetry":
                channel = "telemetry"
            elif operation == "resolve":
                channel = "incident_resolve"
            else:
                channel = "incident_open"
            event_id = str(row["event_id"])
            dependencies: List[str] = []
            telemetry_delivery = telemetry_by_event.get(event_id)
            if channel != "telemetry" and telemetry_delivery:
                dependencies.append(telemetry_delivery)
            if channel == "incident_resolve":
                opening_delivery = incident_open_by_target.get(
                    str(row["target_name"])
                )
                if opening_delivery:
                    dependencies.append(opening_delivery)

            legacy_status = str(row["status"])
            status = {
                "dlq": "dead_letter",
                "delivered": "delivered",
            }.get(legacy_status, "retry" if int(row["attempt_count"]) else "pending")
            created_epoch = float(row["created_at"])
            created_at = (
                datetime.fromtimestamp(created_epoch, tz=timezone.utc)
                .replace(microsecond=0)
                .isoformat()
                .replace("+00:00", "Z")
            )
            connection.execute(
                """
                INSERT OR IGNORE INTO delivery_outbox(
                    delivery_id, event_id, channel, target_name, url,
                    body_json, dependency_ids_json, status, attempt_count,
                    max_attempts, next_attempt_at, claim_owner, claim_token,
                    claim_until, last_error, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 5, ?, NULL, NULL,
                          NULL, ?, ?, ?)
                """,
                (
                    str(row["outbox_id"]),
                    event_id,
                    channel,
                    str(row["target_name"]),
                    str(row["endpoint"]),
                    str(row["payload_json"]),
                    json.dumps(sorted(set(dependencies))),
                    status,
                    int(row["attempt_count"]),
                    float(row["next_attempt_at"]),
                    row["last_error"],
                    created_at,
                    created_at,
                ),
            )

    def claim_window(
        self,
        *,
        target_name: str,
        probe_kind: str,
        window_started_at: str,
        owner_id: str,
        lease_seconds: float,
    ) -> bool:
        now = time.time()
        lease_until = now + max(1.0, lease_seconds)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT owner_id, lease_until, completed_at
                FROM probe_windows
                WHERE target_name=? AND probe_kind=? AND window_started_at=?
                """,
                (target_name, probe_kind, window_started_at),
            ).fetchone()
            if row is None:
                connection.execute(
                    """
                    INSERT INTO probe_windows(
                        target_name, probe_kind, window_started_at,
                        owner_id, lease_until, completed_at
                    ) VALUES (?, ?, ?, ?, ?, NULL)
                    """,
                    (target_name, probe_kind, window_started_at, owner_id, lease_until),
                )
                connection.commit()
                return True
            if row["completed_at"] is not None:
                connection.rollback()
                return False
            if str(row["owner_id"]) != owner_id and float(row["lease_until"]) > now:
                connection.rollback()
                return False
            connection.execute(
                """
                UPDATE probe_windows
                SET owner_id=?, lease_until=?
                WHERE target_name=? AND probe_kind=? AND window_started_at=?
                """,
                (owner_id, lease_until, target_name, probe_kind, window_started_at),
            )
            connection.commit()
            return True

    def complete_window(
        self,
        *,
        target_name: str,
        probe_kind: str,
        window_started_at: str,
        owner_id: str,
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE probe_windows
                SET completed_at=?, lease_until=0
                WHERE target_name=? AND probe_kind=? AND window_started_at=?
                  AND owner_id=?
                """,
                (
                    _utc_now_rfc3339(),
                    target_name,
                    probe_kind,
                    window_started_at,
                    owner_id,
                ),
            )

    def get_probe(self, target_name: str) -> Optional[DownstreamProbeResult]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM probe_state WHERE target_name=?",
                (target_name,),
            ).fetchone()
        return DownstreamProbeResult.from_row(dict(row)) if row else None

    def list_probes(self) -> Dict[str, DownstreamProbeResult]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM probe_state ORDER BY target_name"
            ).fetchall()
        return {
            str(row["target_name"]): DownstreamProbeResult.from_row(dict(row))
            for row in rows
        }

    def record_probe(self, result: DownstreamProbeResult) -> DownstreamProbeResult:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._record_probe_in(connection, result)
            connection.commit()
        return result

    @staticmethod
    def _record_probe_in(
        connection: sqlite3.Connection, result: DownstreamProbeResult
    ) -> DownstreamProbeResult:
        previous = connection.execute(
            "SELECT ok, consecutive_failures FROM probe_state WHERE target_name=?",
            (result.target_name,),
        ).fetchone()
        if result.ok:
            consecutive_failures = 0
        elif previous is not None and not bool(previous["ok"]):
            consecutive_failures = int(previous["consecutive_failures"]) + 1
        else:
            consecutive_failures = max(1, result.consecutive_failures)
        result.consecutive_failures = consecutive_failures
        connection.execute(
            """
            INSERT INTO probe_state(
                target_name, ok, status_code, latency_ms, checked_at,
                failure_reason, consecutive_failures, probe_kind,
                window_started_at, sample_count, failure_count, error_rate
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(target_name) DO UPDATE SET
                ok=excluded.ok,
                status_code=excluded.status_code,
                latency_ms=excluded.latency_ms,
                checked_at=excluded.checked_at,
                failure_reason=excluded.failure_reason,
                consecutive_failures=excluded.consecutive_failures,
                probe_kind=excluded.probe_kind,
                window_started_at=excluded.window_started_at,
                sample_count=excluded.sample_count,
                failure_count=excluded.failure_count,
                error_rate=excluded.error_rate
            """,
            (
                result.target_name,
                1 if result.ok else 0,
                result.status_code,
                result.latency_ms,
                result.checked_at,
                result.failure_reason,
                result.consecutive_failures,
                result.probe_kind,
                result.window_started_at,
                result.sample_count,
                result.failure_count,
                result.error_rate,
            ),
        )
        return result

    def append_error_sample(
        self,
        *,
        target_name: str,
        window_started_at: str,
        ok: bool,
        latency_ms: float,
        status_code: int,
        detail: Optional[str],
        observed_at: str,
    ) -> Dict[str, Any]:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            value = self._append_error_sample_in(
                connection,
                target_name=target_name,
                window_started_at=window_started_at,
                ok=ok,
                latency_ms=latency_ms,
                status_code=status_code,
                detail=detail,
                observed_at=observed_at,
            )
            connection.commit()
        return value

    def record_outcome(
        self,
        *,
        target_name: str,
        window_started_at: str,
        ok: bool,
        latency_ms: float,
        status_code: int,
        detail: Optional[str],
        observed_at: str,
        probe: DownstreamProbeResult,
    ) -> Dict[str, Any]:
        """Append the error sample and latest probe state in one transaction."""
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            value = self._append_error_sample_in(
                connection,
                target_name=target_name,
                window_started_at=window_started_at,
                ok=ok,
                latency_ms=latency_ms,
                status_code=status_code,
                detail=detail,
                observed_at=observed_at,
            )
            self._record_probe_in(connection, probe)
            connection.commit()
        return value

    def flush_outcomes(
        self,
        *,
        windows: Mapping[tuple, Mapping[str, Any]],
        probes: Mapping[str, Mapping[str, Any]],
        busy_timeout_ms: int = 2000,
    ) -> List[Dict[str, Any]]:
        """Persist aggregated request outcomes in one short transaction.

        Raises sqlite3.OperationalError when the database stays locked so the
        caller can keep the samples for the next flush.
        """
        touched: List[Dict[str, Any]] = []
        with self._connect(busy_timeout_ms) as connection:
            connection.execute("BEGIN IMMEDIATE")
            for (target_name, window_started_at), agg in windows.items():
                connection.execute(
                    """
                    INSERT INTO error_windows(
                        target_name, window_started_at, sample_count,
                        failure_count, latency_total_ms, last_status_code,
                        last_detail, last_observed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(target_name, window_started_at) DO UPDATE SET
                        sample_count=error_windows.sample_count + excluded.sample_count,
                        failure_count=error_windows.failure_count + excluded.failure_count,
                        latency_total_ms=error_windows.latency_total_ms + excluded.latency_total_ms,
                        last_status_code=excluded.last_status_code,
                        last_detail=excluded.last_detail,
                        last_observed_at=excluded.last_observed_at
                    """,
                    (
                        target_name,
                        window_started_at,
                        int(agg["sample_count"]),
                        int(agg["failure_count"]),
                        float(agg["latency_total_ms"]),
                        int(agg["last_status_code"]),
                        agg["last_detail"],
                        str(agg["last_observed_at"]),
                    ),
                )
                row = connection.execute(
                    "SELECT * FROM error_windows WHERE target_name=? AND window_started_at=?",
                    (target_name, window_started_at),
                ).fetchone()
                value = dict(row)
                count = int(value["sample_count"])
                value["error_rate"] = int(value["failure_count"]) / count if count else 0.0
                value["latency_ms"] = float(value["latency_total_ms"]) / count if count else 0.0
                touched.append(value)
            for target_name, probe in probes.items():
                result = DownstreamProbeResult(
                    target_name=target_name,
                    ok=bool(probe["ok"]),
                    status_code=int(probe["status_code"]),
                    latency_ms=float(probe["latency_ms"]),
                    checked_at=str(probe["checked_at"]),
                    failure_reason=probe["failure_reason"],
                    consecutive_failures=0 if probe["ok"] else 1,
                )
                self._record_probe_in(connection, result)
                if not result.ok:
                    run = int(probe["fail_run"])
                    if probe["had_success"]:
                        final = run
                    else:
                        final = result.consecutive_failures + run - 1
                    if final != result.consecutive_failures:
                        connection.execute(
                            "UPDATE probe_state SET consecutive_failures=? WHERE target_name=?",
                            (final, target_name),
                        )
            connection.commit()
        return touched

    @staticmethod
    def _append_error_sample_in(
        connection: sqlite3.Connection,
        *,
        target_name: str,
        window_started_at: str,
        ok: bool,
        latency_ms: float,
        status_code: int,
        detail: Optional[str],
        observed_at: str,
    ) -> Dict[str, Any]:
        connection.execute(
            """
            INSERT INTO error_windows(
                target_name, window_started_at, sample_count, failure_count,
                latency_total_ms, last_status_code, last_detail,
                last_observed_at
            ) VALUES (?, ?, 1, ?, ?, ?, ?, ?)
            ON CONFLICT(target_name, window_started_at) DO UPDATE SET
                sample_count=error_windows.sample_count + 1,
                failure_count=error_windows.failure_count + excluded.failure_count,
                latency_total_ms=error_windows.latency_total_ms + excluded.latency_total_ms,
                last_status_code=excluded.last_status_code,
                last_detail=excluded.last_detail,
                last_observed_at=excluded.last_observed_at
            """,
            (
                target_name,
                window_started_at,
                0 if ok else 1,
                max(0.0, latency_ms),
                status_code,
                detail,
                observed_at,
            ),
        )
        row = connection.execute(
            """
            SELECT * FROM error_windows
            WHERE target_name=? AND window_started_at=?
            """,
            (target_name, window_started_at),
        ).fetchone()
        value = dict(row)
        value["error_rate"] = (
            int(value["failure_count"]) / int(value["sample_count"])
            if int(value["sample_count"])
            else 0.0
        )
        value["latency_ms"] = (
            float(value["latency_total_ms"]) / int(value["sample_count"])
            if int(value["sample_count"])
            else 0.0
        )
        return value

    def get_incident(self, target_name: str) -> Optional[Dict[str, Any]]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM incident_mappings WHERE target_name=?",
                (target_name,),
            ).fetchone()
        return dict(row) if row else None

    def list_incidents(self) -> Dict[str, Dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM incident_mappings ORDER BY target_name"
            ).fetchall()
        return {str(row["target_name"]): dict(row) for row in rows}

    def clear_recovery(self, target_name: str) -> None:
        with self._connect() as connection:
            connection.execute(
                "DELETE FROM incident_recovery WHERE target_name=?",
                (target_name,),
            )

    def advance_recovery(
        self,
        *,
        target_name: str,
        now_epoch: float,
        required_successes: int,
        min_seconds: float,
        reopen_window_seconds: float,
    ) -> bool:
        """Record one OK probe; True once recovery is sustained and quiet.

        Sustained = ``required_successes`` consecutive OK probes spanning at
        least ``min_seconds``.  The incident is then held for
        ``reopen_window_seconds``; a failure inside it (clear_recovery) keeps
        the same incident, so resolve is only confirmed after the window.
        """
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM incident_recovery WHERE target_name=?",
                (target_name,),
            ).fetchone()
            if row is None:
                streak, first, recovered = 1, now_epoch, None
            else:
                streak = int(row["ok_streak"]) + 1
                first = float(row["first_ok_epoch"])
                recovered = row["recovered_epoch"]
            if (
                recovered is None
                and streak >= required_successes
                and now_epoch - first >= min_seconds
            ):
                recovered = now_epoch
            connection.execute(
                """
                INSERT INTO incident_recovery(
                    target_name, ok_streak, first_ok_epoch, recovered_epoch
                ) VALUES (?, ?, ?, ?)
                ON CONFLICT(target_name) DO UPDATE SET
                    ok_streak=excluded.ok_streak,
                    first_ok_epoch=excluded.first_ok_epoch,
                    recovered_epoch=excluded.recovered_epoch
                """,
                (target_name, streak, first, recovered),
            )
            connection.commit()
        return bool(
            recovered is not None
            and now_epoch - float(recovered) >= reopen_window_seconds
        )

    def reserve_incident(
        self,
        *,
        target_name: str,
        event_id: str,
    ) -> tuple[Dict[str, Any], bool]:
        now = _utc_now_rfc3339()
        digest = _stable_digest(
            {"target_name": target_name, "opening_event_id": event_id}
        )[:24]
        incident_id = f"infra-bff-{digest}"
        delivery_id = f"incident-open:{event_id}"
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT * FROM incident_mappings WHERE target_name=?",
                (target_name,),
            ).fetchone()
            if existing is not None and str(existing["status"]) in {
                "opening",
                "open",
                "resolving",
            }:
                if str(existing["status"]) in {"opening", "open"}:
                    # A failure continues the same incident: drop any
                    # in-progress recovery so it must be sustained again.
                    connection.execute(
                        "DELETE FROM incident_recovery WHERE target_name=?",
                        (target_name,),
                    )
                connection.commit()
                return dict(existing), False
            connection.execute(
                "DELETE FROM incident_recovery WHERE target_name=?",
                (target_name,),
            )
            connection.execute(
                """
                INSERT INTO incident_mappings(
                    target_name, incident_id, status, opening_event_id,
                    create_delivery_id, last_event_id, updated_at
                ) VALUES (?, ?, 'opening', ?, ?, ?, ?)
                ON CONFLICT(target_name) DO UPDATE SET
                    incident_id=excluded.incident_id,
                    status='opening',
                    opening_event_id=excluded.opening_event_id,
                    create_delivery_id=excluded.create_delivery_id,
                    last_event_id=excluded.last_event_id,
                    updated_at=excluded.updated_at
                """,
                (
                    target_name,
                    incident_id,
                    event_id,
                    delivery_id,
                    event_id,
                    now,
                ),
            )
            row = connection.execute(
                "SELECT * FROM incident_mappings WHERE target_name=?",
                (target_name,),
            ).fetchone()
            connection.commit()
        return dict(row), True

    def set_incident_status(
        self,
        *,
        target_name: str,
        incident_id: str,
        status: str,
        event_id: str,
    ) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE incident_mappings
                SET status=?, last_event_id=?, updated_at=?
                WHERE target_name=? AND incident_id=?
                """,
                (
                    status,
                    event_id,
                    _utc_now_rfc3339(),
                    target_name,
                    incident_id,
                ),
            )
        return cursor.rowcount == 1

    def has_active_incident_delivery(
        self,
        *,
        target_name: str,
        incident_id: str,
    ) -> bool:
        # An incident_resolve row whose dependency can never be delivered
        # (missing, or a dead_letter/quarantined non-telemetry dependency such
        # as its incident_open) is blocked forever by claim_due, so it is not
        # in-flight work. A failed telemetry dependency is settled and does
        # not block, so such a resolve is active work. Dependencies are looked up
        # by delivery_id (primary key); incident_open is intentionally
        # unchanged.
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT 1 FROM delivery_outbox
                WHERE target_name=?
                  AND channel IN ('incident_open', 'incident_resolve')
                  AND status IN ('pending', 'retry', 'claimed')
                  AND (url LIKE ? OR body_json LIKE ?)
                  AND NOT (
                    channel = 'incident_resolve'
                    AND EXISTS (
                      SELECT 1
                      FROM json_each(delivery_outbox.dependency_ids_json)
                        AS dependency
                      LEFT JOIN delivery_outbox AS upstream
                        ON upstream.delivery_id = dependency.value
                      WHERE upstream.delivery_id IS NULL
                         OR (
                           upstream.status IN ('dead_letter', 'quarantined')
                           AND upstream.channel <> 'telemetry'
                         )
                    )
                  )
                LIMIT 1
                """,
                (
                    target_name,
                    f"%{incident_id}%",
                    f"%{incident_id}%",
                ),
            ).fetchone()
        return row is not None

    def queue_delivery(
        self,
        *,
        delivery_id: str,
        event_id: str,
        channel: str,
        target_name: str,
        url: str,
        body: Mapping[str, Any],
        dependency_ids: Iterable[str],
        max_attempts: int,
    ) -> Dict[str, Any]:
        body_json = json.dumps(body, sort_keys=True, separators=(",", ":"))
        dependency_json = json.dumps(sorted(set(dependency_ids)))
        now_text = _utc_now_rfc3339()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT * FROM delivery_outbox WHERE delivery_id=?",
                (delivery_id,),
            ).fetchone()
            if existing is not None:
                if channel == "incident_open" and _is_legacy_open_body(
                    str(existing["body_json"]), body_json
                ):
                    # Row queued by the previous version without created_at:
                    # keep it as stored instead of raising a conflict.
                    connection.rollback()
                    return dict(existing)
                if (
                    str(existing["event_id"]) != event_id
                    or str(existing["channel"]) != channel
                    or str(existing["url"]) != url
                    or str(existing["body_json"]) != body_json
                    or str(existing["dependency_ids_json"]) != dependency_json
                ):
                    connection.rollback()
                    raise ValueError(
                        f"delivery identity conflict for {delivery_id}"
                    )
                connection.rollback()
                return dict(existing)
            connection.execute(
                """
                INSERT INTO delivery_outbox(
                    delivery_id, event_id, channel, target_name, url,
                    body_json, dependency_ids_json, status, attempt_count,
                    max_attempts, next_attempt_at, claim_owner, claim_token,
                    claim_until, last_error, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', 0, ?, 0,
                          NULL, NULL, NULL, NULL, ?, ?)
                """,
                (
                    delivery_id,
                    event_id,
                    channel,
                    target_name,
                    url,
                    body_json,
                    dependency_json,
                    max(1, int(max_attempts)),
                    now_text,
                    now_text,
                ),
            )
            row = connection.execute(
                "SELECT * FROM delivery_outbox WHERE delivery_id=?",
                (delivery_id,),
            ).fetchone()
            connection.commit()
        return dict(row)

    def quarantine_stale(self, *, max_age_seconds: float) -> List[str]:
        """Quarantine undelivered rows with no delivery activity inside the bound.

        ``updated_at`` is used rather than ``created_at`` so an operator's
        explicit dead-letter replay (which refreshes it) is still attempted.

        Returns the targets whose incident mapping was released because its
        open or resolve delivery was quarantined.
        """

        cutoff = _rfc3339_seconds_ago(max_age_seconds)
        now = time.time()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                """
                UPDATE delivery_outbox
                SET status='quarantined', claim_owner=NULL, claim_token=NULL,
                    claim_until=NULL, last_error=?, updated_at=?
                WHERE updated_at < ?
                  AND (
                    status IN ('pending', 'retry')
                    OR (status='claimed' AND COALESCE(claim_until, 0) <= ?)
                  )
                RETURNING channel, target_name
                """,
                (_STALE_DELIVERY_ERROR, _utc_now_rfc3339(), cutoff, now),
            ).fetchall()
            released: List[str] = []
            for target_name in sorted(
                {
                    str(row["target_name"])
                    for row in rows
                    if str(row["channel"]) in {"incident_open", "incident_resolve"}
                }
            ):
                cursor = connection.execute(
                    """
                    UPDATE incident_mappings
                    SET status='quarantined', updated_at=?
                    WHERE target_name=? AND status IN ('opening', 'resolving')
                    """,
                    (_utc_now_rfc3339(), target_name),
                )
                if cursor.rowcount == 1:
                    released.append(target_name)
            connection.commit()
        if rows:
            log.warning(
                "downstream health quarantined %d stale deliveries older than %.0fs",
                len(rows),
                max_age_seconds,
            )
        return released

    def failed_telemetry_dependencies(
        self, delivery: Mapping[str, Any]
    ) -> List[str]:
        """Event ids of telemetry dependencies that were never delivered."""
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT upstream.event_id AS event_id
                FROM json_each(?) AS dependency
                JOIN delivery_outbox AS upstream
                  ON upstream.delivery_id = dependency.value
                WHERE upstream.channel = 'telemetry'
                  AND upstream.status IN ('dead_letter', 'quarantined')
                ORDER BY upstream.delivery_id
                """,
                (str(delivery["dependency_ids_json"]),),
            ).fetchall()
        return [str(row["event_id"]) for row in rows]

    def claim_due(
        self,
        *,
        owner_id: str,
        lease_seconds: float,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        claimed: List[Dict[str, Any]] = []
        now = time.time()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            # Rows whose dependencies are not delivered are excluded in the
            # query itself, so a blocked oldest window cannot hide newer due
            # rows from the drain.
            rows = connection.execute(
                """
                SELECT * FROM delivery_outbox AS candidate
                WHERE (
                    status IN ('pending', 'retry')
                    OR (status='claimed' AND COALESCE(claim_until, 0) <= ?)
                )
                  AND next_attempt_at <= ?
                  AND NOT EXISTS (
                    SELECT 1
                    FROM json_each(candidate.dependency_ids_json) AS dependency
                    LEFT JOIN delivery_outbox AS upstream
                      ON upstream.delivery_id = dependency.value
                    WHERE upstream.status IS NOT 'delivered'
                      AND NOT (
                        upstream.channel = 'telemetry'
                        AND upstream.status IN ('dead_letter', 'quarantined')
                      )
                  )
                ORDER BY created_at, delivery_id
                LIMIT ?
                """,
                (now, now, max(1, int(limit))),
            ).fetchall()
            for row in rows:
                token = uuid.uuid4().hex
                cursor = connection.execute(
                    """
                    UPDATE delivery_outbox
                    SET status='claimed', claim_owner=?, claim_token=?,
                        claim_until=?, updated_at=?
                    WHERE delivery_id=?
                      AND (
                        status IN ('pending', 'retry')
                        OR (status='claimed' AND COALESCE(claim_until, 0) <= ?)
                      )
                    """,
                    (
                        owner_id,
                        token,
                        now + max(1.0, lease_seconds),
                        _utc_now_rfc3339(),
                        row["delivery_id"],
                        now,
                    ),
                )
                if cursor.rowcount != 1:
                    continue
                value = dict(row)
                value["claim_owner"] = owner_id
                value["claim_token"] = token
                claimed.append(value)
                if len(claimed) >= limit:
                    break
            connection.commit()
        return claimed

    def complete_delivery(self, delivery: Mapping[str, Any]) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE delivery_outbox
                SET status='delivered', claim_owner=NULL, claim_token=NULL,
                    claim_until=NULL, last_error=NULL, updated_at=?
                WHERE delivery_id=? AND status='claimed' AND claim_token=?
                """,
                (
                    _utc_now_rfc3339(),
                    delivery["delivery_id"],
                    delivery["claim_token"],
                ),
            )
        return cursor.rowcount == 1

    def fail_delivery(
        self,
        delivery: Mapping[str, Any],
        *,
        error: str,
        fatal: bool,
        base_backoff_seconds: float,
        incident_retry_window_seconds: float = INCIDENT_RETRY_WINDOW_SECONDS,
        incident_max_backoff_seconds: float = INCIDENT_MAX_BACKOFF_SECONDS,
    ) -> str:
        attempt = int(delivery["attempt_count"]) + 1
        max_attempts = int(delivery["max_attempts"])
        base = max(0.1, base_backoff_seconds)
        if str(delivery["channel"]) in INCIDENT_CHANNELS:
            # Incident deliveries must outlive an incidents-service restart
            # during a deploy: capped exponential backoff, dead-lettered only
            # once the backoff waited so far covers the retry window.  Derived
            # from attempt_count so an explicit replay (attempt_count=0)
            # restarts the window without a schema change.
            cap = min(
                INCIDENT_MAX_BACKOFF_SECONDS,
                max(0.1, incident_max_backoff_seconds),
            )
            # Saturated arithmetic: never form base * 2**k for large k.
            waited = 0.0
            term = base
            saturated_at = None
            for k in range(1, attempt):
                if term >= cap:
                    saturated_at = k
                    break
                waited += term
                term *= 2
            if saturated_at is not None:
                waited += cap * (attempt - saturated_at)
            dead = fatal or waited >= incident_retry_window_seconds
            delay = 0.0 if dead else min(cap, term)
        else:
            dead = fatal or attempt >= max_attempts
            delay = 0.0 if dead else base * (2 ** (attempt - 1))
        status = "dead_letter" if dead else "retry"
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE delivery_outbox
                SET status=?, attempt_count=?, next_attempt_at=?,
                    claim_owner=NULL, claim_token=NULL, claim_until=NULL,
                    last_error=?, updated_at=?
                WHERE delivery_id=? AND status='claimed' AND claim_token=?
                """,
                (
                    status,
                    attempt,
                    time.time() + delay,
                    error[:1000],
                    _utc_now_rfc3339(),
                    delivery["delivery_id"],
                    delivery["claim_token"],
                ),
            )
        return status if cursor.rowcount == 1 else "stale_claim"

    def replay_dead_letters(
        self,
        *,
        actor_id: str,
        approval_ref: str,
        reason: str,
        event_id: Optional[str] = None,
        channel: Optional[str] = None,
        max_age_seconds: Optional[float] = None,
    ) -> int:
        conditions = ["status='dead_letter'"]
        params: List[Any] = []
        if event_id:
            conditions.append("event_id=?")
            params.append(event_id)
        elif max_age_seconds is not None:
            conditions.append("created_at >= ?")
            params.append(_rfc3339_seconds_ago(max_age_seconds))
        if channel:
            conditions.append("channel=?")
            params.append(channel)
        update_params: List[Any] = [
            time.time(),
            _utc_now_rfc3339(),
            *params,
        ]
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                f"""
                UPDATE delivery_outbox
                SET status='retry', attempt_count=0, next_attempt_at=?,
                    claim_owner=NULL, claim_token=NULL, claim_until=NULL,
                    last_error=NULL, updated_at=?
                WHERE {' AND '.join(conditions)}
                """,
                tuple(update_params),
            )
            replayed = cursor.rowcount
            connection.execute(
                """
                INSERT INTO delivery_replay_audit(
                    replay_id, actor_id, approval_ref, reason, event_id,
                    channel, replayed_count, replayed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    f"health-replay-{uuid.uuid4().hex}",
                    actor_id,
                    approval_ref,
                    reason,
                    event_id,
                    channel,
                    replayed,
                    _utc_now_rfc3339(),
                ),
            )
            connection.commit()
        return replayed

    def list_replay_audit(self, *, limit: int = 20) -> List[Dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM delivery_replay_audit
                ORDER BY replayed_at DESC, replay_id DESC
                LIMIT ?
                """,
                (max(1, min(int(limit), 100)),),
            ).fetchall()
        return [dict(row) for row in rows]

    def prune_retained_history(
        self,
        *,
        delivery_history_seconds: float = _DELIVERY_HISTORY_RETENTION_SECONDS,
        window_history_seconds: float = _WINDOW_HISTORY_RETENTION_SECONDS,
        batch_size: int = _DELIVERY_PRUNE_BATCH_SIZE,
        telemetry_history_seconds: float = _TELEMETRY_DELIVERED_RETENTION_SECONDS,
    ) -> Dict[str, int]:
        """Bound durable history that is not required for retry/DLQ recovery."""

        limit = max(1, int(batch_size))
        now = datetime.now(timezone.utc)
        delivery_cutoff = (
            datetime.fromtimestamp(
                now.timestamp() - max(60.0, float(delivery_history_seconds)),
                tz=timezone.utc,
            )
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
        )
        telemetry_cutoff = (
            datetime.fromtimestamp(
                now.timestamp()
                - min(
                    max(60.0, float(telemetry_history_seconds)),
                    max(60.0, float(delivery_history_seconds)),
                ),
                tz=timezone.utc,
            )
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
        )
        window_cutoff = (
            datetime.fromtimestamp(
                now.timestamp() - max(60.0, float(window_history_seconds)),
                tz=timezone.utc,
            )
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
        )
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                CREATE TEMP TABLE IF NOT EXISTS delivery_prune_protected (
                    outbox_rowid INTEGER PRIMARY KEY
                )
                """
            )
            connection.execute("DELETE FROM delivery_prune_protected")
            connection.execute(
                """
                WITH RECURSIVE
                incident_protected_ids(delivery_id) AS (
                    SELECT create_delivery_id
                    FROM incident_mappings
                    WHERE status IN ('opening', 'open', 'resolving')
                      AND create_delivery_id <> ''
                    UNION
                    SELECT outbox.delivery_id
                    FROM incident_mappings AS im
                    CROSS JOIN delivery_outbox AS outbox INDEXED BY delivery_outbox_event_idx
                      ON outbox.event_id IN (im.opening_event_id, im.last_event_id)
                    WHERE im.status IN ('opening', 'open', 'resolving')
                      AND outbox.channel IN ('incident_open', 'incident_resolve')
                ),
                dep_protected_ids(delivery_id) AS (
                    SELECT CAST(dep.value AS TEXT)
                    FROM delivery_outbox AS retained INDEXED BY delivery_outbox_deps_idx
                    CROSS JOIN json_each(retained.dependency_ids_json) AS dep
                    WHERE retained.dependency_ids_json <> '[]'
                      AND retained.status IN ('pending', 'retry', 'claimed')
                    UNION
                    SELECT CAST(dep.value AS TEXT)
                    FROM delivery_outbox AS retained INDEXED BY delivery_outbox_deps_idx
                    CROSS JOIN json_each(retained.dependency_ids_json) AS dep
                    WHERE retained.dependency_ids_json <> '[]'
                      AND retained.status IN ('delivered', 'dead_letter', 'quarantined')
                      AND retained.updated_at >= ?
                    UNION
                    SELECT CAST(dep.value AS TEXT)
                    FROM incident_protected_ids AS ip
                    CROSS JOIN delivery_outbox AS outbox
                      ON outbox.delivery_id = ip.delivery_id
                    CROSS JOIN json_each(outbox.dependency_ids_json) AS dep
                    WHERE outbox.status <> 'delivered'
                      AND outbox.dependency_ids_json <> '[]'
                    UNION
                    SELECT CAST(dep.value AS TEXT)
                    FROM dep_protected_ids AS dp
                    CROSS JOIN delivery_outbox AS outbox
                      ON outbox.delivery_id = dp.delivery_id
                    CROSS JOIN json_each(outbox.dependency_ids_json) AS dep
                    WHERE outbox.dependency_ids_json <> '[]'
                ),
                all_protected_ids(delivery_id) AS (
                    SELECT delivery_id FROM incident_protected_ids
                    UNION
                    SELECT delivery_id FROM dep_protected_ids
                )
                INSERT OR IGNORE INTO delivery_prune_protected(outbox_rowid)
                SELECT outbox.rowid
                FROM all_protected_ids AS p
                CROSS JOIN delivery_outbox AS outbox
                  ON outbox.delivery_id = p.delivery_id
                """,
                (delivery_cutoff,),
            )
            pruned_outbox = connection.execute(
                """
                DELETE FROM delivery_outbox
                WHERE rowid IN (
                    SELECT rowid
                    FROM delivery_outbox INDEXED BY delivery_outbox_prune_idx
                    WHERE status IN ('delivered', 'dead_letter', 'quarantined')
                      AND updated_at < ?
                      AND (
                          updated_at < ?
                          OR (status = 'delivered' AND channel = 'telemetry')
                      )
                      AND rowid NOT IN (
                          SELECT outbox_rowid FROM delivery_prune_protected
                      )
                    ORDER BY updated_at
                    LIMIT ?
                )
                """,
                (telemetry_cutoff, delivery_cutoff, limit),
            ).rowcount
            probe_windows = connection.execute(
                """
                DELETE FROM probe_windows
                WHERE rowid IN (
                    SELECT rowid
                    FROM probe_windows INDEXED BY probe_windows_completed_idx
                    WHERE completed_at IS NOT NULL AND completed_at < ?
                    ORDER BY completed_at
                    LIMIT ?
                )
                """,
                (window_cutoff, limit),
            ).rowcount
            error_windows = connection.execute(
                """
                DELETE FROM error_windows
                WHERE rowid IN (
                    SELECT rowid
                    FROM error_windows INDEXED BY error_windows_observed_idx
                    WHERE last_observed_at < ?
                    ORDER BY last_observed_at
                    LIMIT ?
                )
                """,
                (window_cutoff, limit),
            ).rowcount
            replay_audit = connection.execute(
                """
                DELETE FROM delivery_replay_audit
                WHERE rowid IN (
                    SELECT rowid
                    FROM delivery_replay_audit INDEXED BY delivery_replay_audit_replayed_idx
                    WHERE replayed_at < ?
                    ORDER BY replayed_at
                    LIMIT ?
                )
                """,
                (delivery_cutoff, limit),
            ).rowcount
            connection.commit()
        return {
            "delivery_outbox": max(0, int(pruned_outbox)),
            "probe_windows": max(0, int(probe_windows)),
            "error_windows": max(0, int(error_windows)),
            "delivery_replay_audit": max(0, int(replay_audit)),
        }

    def storage_stats(self) -> Dict[str, int]:
        with self._connect() as connection:
            page_size = int(connection.execute("PRAGMA page_size").fetchone()[0])
            page_count = int(connection.execute("PRAGMA page_count").fetchone()[0])
            freelist = int(connection.execute("PRAGMA freelist_count").fetchone()[0])
            auto_vacuum = int(connection.execute("PRAGMA auto_vacuum").fetchone()[0])
        return {
            "page_size": page_size,
            "page_count": page_count,
            "freelist_pages": freelist,
            "auto_vacuum": auto_vacuum,
            "file_bytes": page_size * page_count,
            "live_bytes": page_size * max(0, page_count - freelist),
        }

    def maintain_storage(
        self,
        *,
        budget_seconds: float = _VACUUM_BUDGET_SECONDS,
        chunk_pages: int = _VACUUM_CHUNK_PAGES,
    ) -> Dict[str, Any]:
        """Shrink the file after pruning without long writer-lock holds.

        Existing files created without auto_vacuum are rebuilt once (VACUUM)
        when their live data is small enough for a short rebuild; afterwards
        freed pages are returned in small incremental_vacuum chunks and the
        WAL is truncated.  Every step uses a short busy timeout and skips
        instead of waiting so a probe window is never delayed by maintenance.
        """

        result: Dict[str, Any] = {
            "rebuilt": False,
            "pages_released": 0,
            "wal_truncated": False,
            "skipped": None,
        }
        stats = self.storage_stats()
        deadline = time.monotonic() + max(0.0, float(budget_seconds))
        try:
            if stats["auto_vacuum"] != _AUTO_VACUUM_INCREMENTAL:
                if stats["live_bytes"] > _REBUILD_MAX_LIVE_BYTES:
                    result["skipped"] = "rebuild_deferred_until_pruned"
                    return result
                free = shutil.disk_usage(Path(self.path).parent).free
                if free < stats["live_bytes"] * 2 + 16 * 1024 * 1024:
                    result["skipped"] = "insufficient_disk_for_rebuild"
                    return result
                with self._connect(_VACUUM_BUSY_TIMEOUT_MS) as connection:
                    connection.execute(
                        f"PRAGMA auto_vacuum = {_AUTO_VACUUM_INCREMENTAL}"
                    )
                    connection.execute("VACUUM")
                result["rebuilt"] = True
            else:
                released = 0
                while (
                    time.monotonic() < deadline
                    and stats["freelist_pages"] - released > 0
                ):
                    with self._connect(_VACUUM_BUSY_TIMEOUT_MS) as connection:
                        connection.execute(
                            f"PRAGMA incremental_vacuum({int(chunk_pages)})"
                        ).fetchall()
                    released += int(chunk_pages)
                result["pages_released"] = min(released, stats["freelist_pages"])
            with self._connect(_VACUUM_BUSY_TIMEOUT_MS) as connection:
                row = connection.execute(
                    "PRAGMA wal_checkpoint(TRUNCATE)"
                ).fetchone()
                result["wal_truncated"] = bool(row is not None and int(row[0]) == 0)
        except sqlite3.OperationalError as exc:
            # Locked by a writer: try again next cycle rather than wait.
            result["skipped"] = f"busy:{exc}"
        return result

    def delivery_counts(self) -> Dict[str, int]:
        counts = {
            "pending": 0,
            "retry": 0,
            "claimed": 0,
            "delivered": 0,
            "dead_letter": 0,
            "quarantined": 0,
        }
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT status, count FROM delivery_status_counts"
            ).fetchall()
        for row in rows:
            counts[str(row["status"])] = int(row["count"])
        counts["backlog"] = (
            counts["pending"] + counts["retry"] + counts["claimed"]
        )
        return counts

    def list_deliveries(
        self,
        *,
        event_id: Optional[str] = None,
        limit: int = _LIST_DELIVERIES_DEFAULT_LIMIT,
    ) -> List[Dict[str, Any]]:
        query = "SELECT * FROM delivery_outbox"
        params: tuple[Any, ...] = ()
        if event_id:
            query += " WHERE event_id=?"
            params = (event_id,)
            query += " ORDER BY created_at, delivery_id"
        else:
            # Unfiltered reads are bounded: never decode the whole table.
            query += " ORDER BY created_at, delivery_id LIMIT ?"
            params = (max(1, int(limit)),)
        with self._connect() as connection:
            rows = connection.execute(query, params).fetchall()
        values: List[Dict[str, Any]] = []
        for row in rows:
            value = dict(row)
            value["body"] = json.loads(value.pop("body_json"))
            value["dependency_ids"] = json.loads(value.pop("dependency_ids_json"))
            values.append(value)
        return values


class DownstreamHealthMonitor:
    """Probe configured BFF dependencies and durably deliver health truth."""

    def __init__(
        self,
        *,
        telemetry_url: Optional[str] = None,
        incidents_url: Optional[str] = None,
        probe_interval_seconds: Optional[float] = None,
        failure_threshold: Optional[int] = None,
        recovery_successes: Optional[int] = None,
        recovery_min_seconds: Optional[float] = None,
        reopen_window_seconds: Optional[float] = None,
        health_path: str = "/__health__",
        http_timeout: float = 3.0,
        state_path: Optional[str] = None,
        instance_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        producer: Optional[str] = None,
        telemetry_service_jwt: Optional[str] = None,
        incident_service_token: Optional[str] = None,
        error_rate_window_seconds: Optional[float] = None,
        error_rate_threshold: Optional[float] = None,
        error_rate_min_samples: Optional[int] = None,
        delivery_max_attempts: Optional[int] = None,
        delivery_backoff_seconds: Optional[float] = None,
        delivery_max_age_seconds: Optional[float] = None,
        pending_outcome_max: Optional[int] = None,
    ) -> None:
        self._telemetry_url = (
            telemetry_url
            if telemetry_url is not None
            else (
                os.getenv("PANTHEON_TELEMETRY_API_URL", "").strip().rstrip("/")
                or os.getenv("PANTHEON_TELEMETRY_URL", "").strip().rstrip("/")
            )
        )
        self._incidents_url = (
            incidents_url
            if incidents_url is not None
            else (
                os.getenv("PANTHEON_INCIDENTS_API_URL", "").strip().rstrip("/")
                or os.getenv("PANTHEON_INCIDENTS_URL", "").strip().rstrip("/")
            )
        )
        self._probe_interval = max(
            0.01,
            float(
                probe_interval_seconds
                if probe_interval_seconds is not None
                else os.getenv("PANTHEON_BFF_HEALTH_PROBE_INTERVAL_SECONDS", "30")
            ),
        )
        self._failure_threshold = max(
            1,
            int(
                failure_threshold
                if failure_threshold is not None
                else os.getenv("PANTHEON_BFF_HEALTH_FAILURE_THRESHOLD", "3")
            ),
        )
        # Recovery must be sustained: N consecutive OK probes spanning at
        # least M seconds, then held for the reopen window.  Defaults: 3 OK
        # probes over >=120s (4+ probes at the 30s interval) and a 600s hold,
        # which absorbs the 5-15 minute flap observed on 2026-11-20.
        self._recovery_successes = max(
            1,
            int(
                recovery_successes
                if recovery_successes is not None
                else os.getenv("PANTHEON_BFF_HEALTH_RECOVERY_SUCCESSES", "3")
            ),
        )
        self._recovery_min_seconds = max(
            0.0,
            float(
                recovery_min_seconds
                if recovery_min_seconds is not None
                else os.getenv("PANTHEON_BFF_HEALTH_RECOVERY_MIN_SECONDS", "120")
            ),
        )
        self._reopen_window_seconds = max(
            0.0,
            float(
                reopen_window_seconds
                if reopen_window_seconds is not None
                else os.getenv("PANTHEON_BFF_HEALTH_REOPEN_WINDOW_SECONDS", "600")
            ),
        )
        self._health_path = health_path
        self._http_timeout = max(0.1, float(http_timeout))
        self._instance_id = instance_id or (
            os.getenv("PANTHEON_BFF_INSTANCE_ID", "").strip()
            or f"bff-health-{uuid.uuid4().hex[:12]}"
        )
        self._tenant_id = (
            tenant_id
            or os.getenv("PANTHEON_BFF_HEALTH_TENANT_ID", "").strip()
            or os.getenv("PANTHEON_BFF_TENANT_ID", "").strip()
            or os.getenv("PANTHEON_BFF_DEFAULT_TENANT_ID", "").strip()
            or os.getenv("PANTHEON_TENANT_ID", "").strip()
            or "tenant-dev"
        )
        self._producer = (
            producer
            or os.getenv("PANTHEON_BFF_HEALTH_PRODUCER", "").strip()
            or INFRASTRUCTURE_HEALTH_PRODUCER
        )
        # None means "read the rotating file principal at delivery time".
        self._telemetry_service_jwt = telemetry_service_jwt
        self._incident_service_token = (
            incident_service_token
            if incident_service_token is not None
            else os.getenv("PANTHEON_BFF_HEALTH_INCIDENT_TOKEN", "").strip()
        )
        self._error_rate_window = max(
            1.0,
            float(
                error_rate_window_seconds
                if error_rate_window_seconds is not None
                else os.getenv("PANTHEON_BFF_HEALTH_ERROR_WINDOW_SECONDS", "300")
            ),
        )
        self._error_rate_threshold = min(
            1.0,
            max(
                0.0,
                float(
                    error_rate_threshold
                    if error_rate_threshold is not None
                    else os.getenv("PANTHEON_BFF_HEALTH_ERROR_RATE_THRESHOLD", "0.25")
                ),
            ),
        )
        self._error_rate_min_samples = max(
            1,
            int(
                error_rate_min_samples
                if error_rate_min_samples is not None
                else os.getenv("PANTHEON_BFF_HEALTH_ERROR_RATE_MIN_SAMPLES", "5")
            ),
        )
        self._delivery_max_attempts = max(
            1,
            int(
                delivery_max_attempts
                if delivery_max_attempts is not None
                else os.getenv("PANTHEON_BFF_HEALTH_DELIVERY_MAX_ATTEMPTS", "5")
            ),
        )
        self._delivery_backoff = max(
            0.1,
            float(
                delivery_backoff_seconds
                if delivery_backoff_seconds is not None
                else os.getenv("PANTHEON_BFF_HEALTH_DELIVERY_BACKOFF_SECONDS", "1")
            ),
        )
        self._incident_retry_window = max(
            INCIDENT_RETRY_WINDOW_SECONDS,
            _env_float(
                "PANTHEON_BFF_HEALTH_INCIDENT_RETRY_WINDOW_SECONDS",
                INCIDENT_RETRY_WINDOW_SECONDS,
            ),
        )
        self._incident_max_backoff = min(
            INCIDENT_MAX_BACKOFF_SECONDS,
            max(
                1.0,
                _env_float(
                    "PANTHEON_BFF_HEALTH_INCIDENT_MAX_BACKOFF_SECONDS",
                    INCIDENT_MAX_BACKOFF_SECONDS,
                ),
            ),
        )
        self._delivery_max_age = max(
            60.0,
            float(
                delivery_max_age_seconds
                if delivery_max_age_seconds is not None
                else os.getenv(
                    "PANTHEON_BFF_HEALTH_DELIVERY_MAX_AGE_SECONDS",
                    str(_DELIVERY_MAX_AGE_SECONDS),
                )
            ),
        )
        configured_state_path = (
            state_path
            or os.getenv("PANTHEON_BFF_HEALTH_STATE_PATH", "").strip()
        )
        if not configured_state_path:
            # Product bootstrap passes an explicit BFF_DATA_DIR path.  The
            # unique fallback prevents unrelated direct unit instances from
            # sharing state accidentally while still exercising real fsync/WAL.
            configured_state_path = os.path.join(
                tempfile.gettempdir(),
                f"pantheon-bff-health-{uuid.uuid4().hex}.sqlite3",
            )
        self._store = _DurableHealthStore(configured_state_path)

        self._state: Dict[str, DownstreamProbeResult] = self._store.list_probes()
        # One immutable configuration view per probe pass, propagated to its
        # worker threads. Independent reads and later passes still resolve
        # current configuration; no cross-tick cache or stale readiness.
        self._probe_registry = contextvars.ContextVar("health_probe_registry", default=None)
        self._open_incident_ids: Dict[str, str] = {
            name: str(value["incident_id"])
            for name, value in self._store.list_incidents().items()
            if str(value["status"]) in {"opening", "open", "resolving"}
        }
        self._error_windows_in_flight: set[tuple[str, str]] = set()
        self._pending_lock = threading.Lock()
        # Serializes flush writers so a cancelled to_thread flush cannot
        # overlap the next one (batch reservation / accounting stay exact).
        self._flush_lock = threading.Lock()
        self._pending_windows: Dict[tuple, Dict[str, Any]] = {}
        self._pending_probes: Dict[str, Dict[str, Any]] = {}
        self._pending_samples = 0
        self._inflight_samples = 0
        self._pending_dropped = 0
        self._pending_max = max(
            1,
            int(
                pending_outcome_max
                if pending_outcome_max is not None
                else os.getenv("PANTHEON_BFF_HEALTH_PENDING_OUTCOME_MAX", "10000")
            ),
        )
        self._flush_failures = 0
        self._error_windows_emitted: Dict[tuple, None] = {}
        self._task: Optional[asyncio.Task[None]] = None
        self._running = False
        self._last_retention_prune_at = 0.0
        self._last_telemetry_at: Dict[str, float] = {}
        # First maintenance runs one interval after start so it never
        # contends with the startup flush/probe burst.
        self._last_storage_maintenance_at = time.monotonic()
        self._maintenance_task: Optional["asyncio.Task[None]"] = None
        self._loop_12_truth: Dict[str, Any] = {
            "status": "not_attempted",
            "error": None,
            "attempted_at": None,
            "published_at": None,
        }
        self._loop_12_truth_task: Optional[asyncio.Task[None]] = None
        self._loop_12_writer: Any = None
        self._loop_12_writer_dsn: Optional[str] = None
        set_downstream_health_monitor(self)

    @property
    def state_path(self) -> str:
        return self._store.path

    @property
    def tenant_id(self) -> str:
        return self._tenant_id

    @property
    def instance_id(self) -> str:
        return self._instance_id

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(
            self._probe_loop(),
            name="downstream-health-monitor",
        )
        log.info(
            "DownstreamHealthMonitor started instance=%s state=%s interval=%.1fs",
            self._instance_id,
            self._store.path,
            self._probe_interval,
        )

    async def stop(self) -> None:
        self._running = False
        for task in (self._task, self._loop_12_truth_task):
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._task = None
        self._loop_12_truth_task = None
        try:
            await asyncio.to_thread(self.flush_outcomes_sync)
        except Exception as exc:  # noqa: BLE001
            log.warning("final outcome flush failed: %s", exc)
        log.info("DownstreamHealthMonitor stopped instance=%s", self._instance_id)

    def _configured_target_json(self) -> List[DownstreamTarget]:
        raw = os.getenv("PANTHEON_BFF_HEALTH_TARGETS_JSON", "").strip()
        if not raw:
            return []
        try:
            value = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(
                "PANTHEON_BFF_HEALTH_TARGETS_JSON must be valid JSON"
            ) from exc
        entries: List[Mapping[str, Any]] = []
        if isinstance(value, dict):
            for name, item in value.items():
                if isinstance(item, str):
                    entries.append({"name": name, "url": item})
                elif isinstance(item, dict):
                    entries.append({"name": name, **item})
                else:
                    raise ValueError("health target values must be strings or objects")
        elif isinstance(value, list):
            if not all(isinstance(item, dict) for item in value):
                raise ValueError("health target list entries must be objects")
            entries = value
        else:
            raise ValueError("health target registry must be an object or list")

        targets: List[DownstreamTarget] = []
        for item in entries:
            name = str(item.get("name") or "").strip().lower()
            url = str(item.get("url") or item.get("base_url") or "").strip().rstrip("/")
            if not _TARGET_NAME_RE.fullmatch(name):
                raise ValueError(f"invalid health target name: {name!r}")
            if not url.startswith(("http://", "https://")):
                raise ValueError(f"health target {name!r} must use http(s)")
            targets.append(
                DownstreamTarget(
                    name=name,
                    base_url=url,
                    health_path=str(item.get("health_path") or self._health_path),
                    component_kind=str(item.get("component_kind") or "http_service"),
                    source_env="PANTHEON_BFF_HEALTH_TARGETS_JSON",
                )
            )
        return targets

    def _resolve_target_registry(self) -> Dict[str, DownstreamTarget]:
        current = self._probe_registry.get()
        if current is not None:
            return current
        targets: Dict[str, DownstreamTarget] = {}
        urls_seen: set[str] = set()
        for target in self._configured_target_json():
            targets[target.name] = target
            urls_seen.add(target.base_url)

        known_envs: set[str] = set()
        for name, env_names in _DEFAULT_TARGET_SPECS:
            known_envs.update(env_names)
            if name in targets:
                continue
            for env_name in env_names:
                base_url = os.getenv(env_name, "").strip().rstrip("/")
                if not base_url:
                    continue
                if not base_url.startswith(("http://", "https://")):
                    continue
                if base_url in urls_seen:
                    break
                health_path = self._health_path
                for path_env in (f"{env_name}_HEALTH_PATH", f"{env_name.removesuffix('_URL')}_HEALTH_PATH"):
                    override = os.getenv(path_env, "").strip()
                    if override:
                        health_path = override
                        break
                targets[name] = DownstreamTarget(
                    name=name,
                    base_url=base_url,
                    health_path=health_path,
                    source_env=env_name,
                )
                urls_seen.add(base_url)
                break

        # Fail open for discovery but not for truth: any additional configured
        # BFF HTTP owner URL is included rather than silently falling outside
        # the registry simply because a new adapter env landed first.
        for env_name, raw_url in sorted(os.environ.items()):
            if env_name in known_envs or env_name in _DYNAMIC_URL_EXCLUSIONS:
                continue
            if not (
                env_name.startswith("PANTHEON_")
                and (env_name.endswith("_API_URL") or env_name.endswith("_SERVICE_URL"))
            ):
                continue
            base_url = str(raw_url or "").strip().rstrip("/")
            if not base_url.startswith(("http://", "https://")) or base_url in urls_seen:
                continue
            name = env_name.removeprefix("PANTHEON_")
            name = name.removesuffix("_API_URL").removesuffix("_SERVICE_URL")
            name = name.lower().replace("_", "-")
            if not _TARGET_NAME_RE.fullmatch(name) or name in targets:
                continue
            health_path = self._health_path
            for path_env in (f"{env_name}_HEALTH_PATH", f"{env_name.removesuffix('_URL')}_HEALTH_PATH"):
                override = os.getenv(path_env, "").strip()
                if override:
                    health_path = override
                    break
            targets[name] = DownstreamTarget(
                name=name,
                base_url=base_url,
                health_path=health_path,
                source_env=env_name,
            )
            urls_seen.add(base_url)

        for name, (env_name, fallback_file) in _DEFAULT_WORKER_SPECS:
            if name in targets:
                continue
            path = os.getenv(env_name, "").strip() or fallback_file
            targets[name] = DownstreamTarget(
                name=name,
                base_url=f"file://{path}",
                health_path=path,
                component_kind="file_worker",
                source_env=env_name,
            )
        return targets

    def _resolve_targets(self) -> Dict[str, str]:
        """Compatibility projection of the complete configured registry."""

        return {
            name: target.base_url
            for name, target in self._resolve_target_registry().items()
        }

    def get_state(self) -> Dict[str, Any]:
        now = time.time()
        if now - self._last_retention_prune_at >= 300.0:
            pruned = self._store.prune_retained_history()
            if any(
                count >= _DELIVERY_PRUNE_BATCH_SIZE
                for count in pruned.values()
            ):
                self._last_retention_prune_at = now - 300.0 + min(
                    300.0, max(1.0, self._probe_interval)
                )
            else:
                self._last_retention_prune_at = now
        persisted = self._store.list_probes()
        self._state = persisted
        registry = self._resolve_target_registry()
        target_payload: Dict[str, Any] = {}
        for name, target in registry.items():
            probe = persisted.get(name)
            target_payload[name] = {
                **(probe.to_dict() if probe else {
                    "target_name": name,
                    "ok": None,
                    "status_code": None,
                    "latency_ms": None,
                    "checked_at": None,
                    "failure_reason": "not_yet_observed",
                    "consecutive_failures": 0,
                    "probe_kind": None,
                    "window_started_at": None,
                    "sample_count": 0,
                    "failure_count": 0,
                    "error_rate": None,
                }),
                "registry": target.to_dict(),
            }
        # Preserve historical targets after a configuration removal so the
        # operator can see the last observation instead of losing evidence.
        for name, probe in persisted.items():
            target_payload.setdefault(
                name,
                {
                    **probe.to_dict(),
                    "registry": {
                        "name": name,
                        "configured": False,
                        "source_env": "removed",
                    },
                },
            )
        observed = [value for value in target_payload.values() if value["ok"] is not None]
        overall_ok: Optional[bool]
        if not observed:
            overall_ok = None
        else:
            overall_ok = all(bool(value["ok"]) for value in observed)
        return {
            "targets": target_payload,
            "overall_ok": overall_ok,
            "configured_target_count": len(registry),
            "observed_target_count": len(observed),
            "probe_interval_seconds": self._probe_interval,
            "failure_threshold": self._failure_threshold,
            "error_rate_policy": {
                "window_seconds": self._error_rate_window,
                "threshold": self._error_rate_threshold,
                "minimum_samples": self._error_rate_min_samples,
            },
            "durability": {
                "backend": "sqlite_wal",
                "state_path": self._store.path,
                "shared_replica_state": True,
                "instance_id": self._instance_id,
            },
            "delivery": self._store.delivery_counts(),
            "delivery_max_age_seconds": self._delivery_max_age,
            "delivery_replays": self._store.list_replay_audit(),
            "incidents": self._store.list_incidents(),
            "loop_12_controller_truth": dict(self._loop_12_truth),
            "pending_outcomes": self.pending_outcome_stats(),
        }

    def pending_outcome_stats(self) -> Dict[str, int]:
        with self._pending_lock:
            return {
                "pending_samples": self._pending_samples + self._inflight_samples,
                "dropped_samples": self._pending_dropped,
                "max_pending_samples": self._pending_max,
                "flush_failures": self._flush_failures,
            }

    def get_degraded_targets(self) -> List[str]:
        return [
            name
            for name, result in self._store.list_probes().items()
            if not result.ok
        ]

    async def _probe_loop(self) -> None:
        next_probe_at = 0.0
        while self._running:
            now = time.monotonic()
            if now >= next_probe_at:
                try:
                    await self._probe_all()
                except Exception as exc:  # noqa: BLE001
                    log.warning("probe_loop: unexpected error: %s", exc)
                next_probe_at = now + self._probe_interval
            try:
                await self.flush_outcomes()
            except Exception as exc:  # noqa: BLE001
                log.warning("outcome_flush: unexpected error: %s", exc)
            try:
                await asyncio.to_thread(self._deliver_due_sync)
            except Exception as exc:  # noqa: BLE001
                log.warning("delivery_loop: unexpected error: %s", exc)
            if (
                time.monotonic() - self._last_storage_maintenance_at
                >= _STORAGE_MAINTENANCE_INTERVAL_SECONDS
            ):
                self._last_storage_maintenance_at = time.monotonic()
                # Run beside the loop so a slow vacuum chunk never delays
                # the probe/flush/delivery cadence.
                if (
                    self._maintenance_task is None
                    or self._maintenance_task.done()
                ):
                    self._maintenance_task = asyncio.create_task(
                        self._run_storage_maintenance()
                    )
            try:
                await asyncio.sleep(min(1.0, self._probe_interval))
            except asyncio.CancelledError:
                break

    async def _run_storage_maintenance(self) -> None:
        try:
            await asyncio.to_thread(self._maintain_storage_sync)
        except Exception as exc:  # noqa: BLE001
            log.warning("storage_maintenance: unexpected error: %s", exc)

    def _maintain_storage_sync(self) -> None:
        """Prune retained history, then return freed pages to the filesystem."""

        pruned = self._store.prune_retained_history()
        if any(count >= _DELIVERY_PRUNE_BATCH_SIZE for count in pruned.values()):
            # Backlog still draining: keep pruning on the next cycle.
            self._last_storage_maintenance_at = 0.0
        self._store.maintain_storage()

    async def _probe_all(self) -> None:
        targets = self._resolve_target_registry()
        token = self._probe_registry.set(targets)
        try:
            await self._probe_targets(targets)
        finally:
            self._probe_registry.reset(token)

    async def _probe_targets(self, targets: Dict[str, DownstreamTarget]) -> None:
        if not targets:
            await asyncio.to_thread(self._deliver_due_sync)
            return
        observed_at = _utc_now_rfc3339()
        window_started_at = _window_start(observed_at, self._probe_interval)
        claimed: List[DownstreamTarget] = []
        for target in targets.values():
            if await asyncio.to_thread(
                self._store.claim_window,
                target_name=target.name,
                probe_kind="interval_probe",
                window_started_at=window_started_at,
                owner_id=self._instance_id,
                lease_seconds=max(self._http_timeout * 2, self._probe_interval),
            ):
                claimed.append(target)
        results = await asyncio.gather(
            *[
                self._probe_one(
                    target.name,
                    target.base_url,
                    health_path=target.health_path,
                    checked_at=observed_at,
                    window_started_at=window_started_at,
                )
                for target in claimed
            ],
            return_exceptions=False,
        )
        for result in results:
            try:
                await self._handle_probe_result(result)
            finally:
                await asyncio.to_thread(
                    self._store.complete_window,
                    target_name=result.target_name,
                    probe_kind="interval_probe",
                    window_started_at=result.window_started_at,
                    owner_id=self._instance_id,
                )
        await asyncio.to_thread(self._deliver_due_sync)
        try:
            await asyncio.to_thread(
                self.reconcile_orphaned_incidents_sync,
                observed_at=observed_at,
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("reconcile_orphaned_incidents error: %s", exc)
        try:
            # get_state reads several durable tables; gather it off-loop and
            # keep only the heartbeat scheduling on the event loop.
            state = await asyncio.to_thread(self.get_state)
            self.publish_loop_12_controller_truth(state=state)
        except Exception as exc:  # noqa: BLE001
            log.warning("publish_loop_12_controller_truth error: %s", exc)

    def publish_loop_12_controller_truth(
        self, *, state: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Publish Loop 12 (bff_health_monitoring) controller truth."""
        now_iso = _utc_now_rfc3339()
        if state is None:
            state = self.get_state()
        overall_ok = state.get("overall_ok", True)
        targets = state.get("targets", {})
        total_targets = len(targets)
        healthy_targets = sum(1 for t in targets.values() if t.get("ok"))
        failing_targets = sorted(name for name, t in targets.items() if t.get("ok") is False)
        status = "ready" if overall_ok else "degraded"
        actual_summary = f"{healthy_targets} of {total_targets} downstream probe targets healthy"
        if failing_targets:
            actual_summary += "; failing: " + ", ".join(failing_targets)
        # schemas/loop-controller-record.schema.json requires present/status,
        # source and checked_at; the projector and BFF only pass summary on.
        desired_state = {
            "present": total_targets > 0,
            "source": "operator-bff.downstream_health_target_registry",
            "checked_at": now_iso,
            "summary": f"{total_targets} downstream probe targets configured",
            "probe_targets_count": total_targets,
        }
        downstream_actual_state = {
            "status": status,
            "source": "operator-bff.downstream_health_probe_store",
            "checked_at": now_iso,
            "summary": actual_summary,
            "healthy_targets_count": healthy_targets,
            "total_targets_count": total_targets,
        }

        dsn = os.environ.get("DATABASE_URL", "").strip()
        self._loop_12_truth["attempted_at"] = now_iso
        if not dsn:
            self._loop_12_truth.update(status="unconfigured", error="DATABASE_URL is not set")
        elif self._loop_12_truth_task is not None and not self._loop_12_truth_task.done():
            pass  # The previous heartbeat is still in flight; do not pile up writers.
        else:
            try:
                heartbeat_coro = self._loop_12_writer_for(dsn).record_heartbeat(
                    loop_id="bff_health_monitoring",
                    truth_level="reconciled_live_proof",
                    desired_state_query=LOOP_12_DESIRED_STATE_QUERY,
                    actual_state_query=LOOP_12_ACTUAL_STATE_QUERY,
                    desired_state=desired_state,
                    downstream_actual_state=downstream_actual_state,
                    evidence_refs=["services/control-plane/bff/downstream_health_monitor.py"],
                )
            except Exception as exc:  # noqa: BLE001 - reported in monitor state
                self._record_loop_12_truth_failure(exc, dsn)
            else:
                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:
                    loop = None
                if loop is None:
                    try:
                        asyncio.run(heartbeat_coro)
                    except Exception as exc:  # noqa: BLE001 - reported in monitor state
                        self._record_loop_12_truth_failure(exc, dsn)
                    else:
                        self._record_loop_12_truth_published()
                else:
                    # The writer uses the explicit state above. Do not let
                    # a slow heartbeat retain the probe pass's registry.
                    registry_token = self._probe_registry.set(None)
                    try:
                        task = loop.create_task(heartbeat_coro, name="bff-loop-12-controller-truth")
                    finally:
                        self._probe_registry.reset(registry_token)
                    task.add_done_callback(
                        lambda done: self._record_loop_12_truth_outcome(done, dsn)
                    )
                    self._loop_12_truth_task = task

        record = {
            "loop_id": "bff_health_monitoring",
            "tenant_id": self.tenant_id,
            "environment": os.environ.get("PANTHEON_ENV", "dev"),
            "controller_id": f"bff_downstream_health_monitor-{self.instance_id}",
            "controller_name": LOOP_12_CONTROLLER_NAME,
            "deployment_sha": os.environ.get("GIT_SHA", "unknown"),
            "last_heartbeat_at": now_iso,
            "last_tick_at": now_iso if (total_targets > 0 and overall_ok) else None,
            "last_success_at": now_iso if (total_targets > 0 and overall_ok) else None,
            "truth_level": "reconciled_live_proof",
            "ready": overall_ok,
            "status": status,
            "desired_state_query": LOOP_12_DESIRED_STATE_QUERY,
            "actual_state_query": LOOP_12_ACTUAL_STATE_QUERY,
            "desired_state": desired_state,
            "downstream_actual_state": downstream_actual_state,
            "evidence_refs": ["services/control-plane/bff/downstream_health_monitor.py"],
        }
        return record

    def _loop_12_writer_for(self, dsn: str) -> Any:
        # One writer per monitor keeps one lease fencing token. A new writer
        # each cycle gets a new token and is rejected while the previous
        # cycle's lease is still active.
        if self._loop_12_writer is None or self._loop_12_writer_dsn != dsn:
            import importlib

            loop_control = importlib.import_module("services.loop-control")
            self._loop_12_writer = loop_control.LoopControllerWriter(
                dsn=dsn,
                tenant_id=self.tenant_id,
                environment=os.environ.get("PANTHEON_ENV", "dev"),
                controller_name=LOOP_12_CONTROLLER_NAME,
            )
            self._loop_12_writer_dsn = dsn
        return self._loop_12_writer

    def _record_loop_12_truth_published(self) -> None:
        self._loop_12_truth.update(
            status="published", error=None, published_at=_utc_now_rfc3339()
        )

    def _record_loop_12_truth_failure(self, exc: BaseException, dsn: str) -> None:
        message = f"{type(exc).__name__}: {exc}".replace(dsn, "<DATABASE_URL>")
        self._loop_12_truth.update(status="failed", error=message[:500])
        log.warning("Failed to publish Loop 12 controller truth: %s", message)

    def _record_loop_12_truth_outcome(self, task: "asyncio.Task[Any]", dsn: str) -> None:
        if task.cancelled():
            self._loop_12_truth.update(status="failed", error="heartbeat cancelled")
        elif task.exception() is not None:
            self._record_loop_12_truth_failure(task.exception(), dsn)
        else:
            self._record_loop_12_truth_published()

    async def _probe_one(
        self,
        name: str,
        base_url: str,
        *,
        health_path: Optional[str] = None,
        checked_at: Optional[str] = None,
        window_started_at: Optional[str] = None,
    ) -> DownstreamProbeResult:
        target = self._resolve_target_registry().get(name)
        kind = target.component_kind if target else "http_service"
        started = time.monotonic()
        if kind == "file_worker":
            file_path = health_path or (target.health_path if target else None) or base_url.removeprefix("file://")
            ok, status_code, failure_reason = await asyncio.to_thread(
                _probe_file_health,
                file_path,
                self._http_timeout,
                target_name=name,
            )
        else:
            path = health_path or self._health_path
            url = f"{base_url.rstrip('/')}/{path.lstrip('/')}"
            ok, status_code, failure_reason = await asyncio.to_thread(
                _probe_http,
                url,
                self._http_timeout,
            )
        latency_ms = (time.monotonic() - started) * 1000.0
        observed_at = checked_at or _utc_now_rfc3339()
        previous = (
            await asyncio.to_thread(self._store.get_probe, name)
        ) or self._state.get(name)
        consecutive = (
            0
            if ok
            else (
                previous.consecutive_failures + 1
                if previous is not None and not previous.ok
                else 1
            )
        )
        return DownstreamProbeResult(
            target_name=name,
            ok=ok,
            status_code=status_code,
            latency_ms=latency_ms,
            checked_at=observed_at,
            failure_reason=failure_reason if not ok else None,
            consecutive_failures=consecutive,
            probe_kind="interval_probe",
            window_started_at=window_started_at
            or _window_start(observed_at, self._probe_interval),
        )

    def _target_for_result(self, result: DownstreamProbeResult) -> DownstreamTarget:
        return self._resolve_target_registry().get(result.target_name) or DownstreamTarget(
            name=result.target_name,
            base_url="http://unconfigured.invalid",
            health_path=self._health_path,
            source_env="historical",
        )

    def _event_for_result(
        self,
        result: DownstreamProbeResult,
        *,
        incident_ref: Optional[str],
    ) -> Dict[str, Any]:
        target = self._target_for_result(result)
        event_id = _stable_event_id(
            tenant_id=self._tenant_id,
            producer=self._producer,
            target_name=result.target_name,
            probe_kind=result.probe_kind,
            window_started_at=result.window_started_at,
        )
        health_status = (
            "ok"
            if result.ok
            else ("unavailable" if result.status_code < 0 else "degraded")
        )
        severity = (
            "info"
            if result.ok
            else (
                "critical"
                if (
                    result.consecutive_failures >= self._failure_threshold
                    or result.error_rate >= self._error_rate_threshold
                )
                else "warning"
            )
        )
        observation: Dict[str, Any] = {
            "probe_kind": result.probe_kind,
            "observed_at": result.window_started_at,
            "window_seconds": (
                self._error_rate_window
                if result.probe_kind == "error_rate"
                else self._probe_interval
            ),
            "sample_count": result.sample_count,
            "failure_count": result.failure_count,
            "consecutive_failures": result.consecutive_failures,
            "error_rate": min(1.0, max(0.0, result.error_rate)),
            "latency_ms": round(result.latency_ms, 1),
            "status_code": result.status_code,
        }
        if result.failure_reason:
            observation["detail"] = result.failure_reason[:1000]
        event: Dict[str, Any] = {
            "schema_version": INFRASTRUCTURE_HEALTH_SCHEMA_VERSION,
            "event_id": event_id,
            "event_type": "infrastructure_health",
            # Window start is part of the observation identity and therefore
            # keeps the full payload identical across replica retries.
            "created_at": result.window_started_at,
            "tenant_id": self._tenant_id,
            "producer": self._producer,
            "component": {
                "service_name": result.target_name,
                "component_kind": telemetry_component_kind(target.component_kind),
                "endpoint": target.health_url,
            },
            "health_status": health_status,
            "severity": severity,
            "observation": observation,
            "metadata": {
                "controller": "bff-downstream-health-monitor",
                "target_registry_source": target.source_env,
                "configured_component_kind": target.component_kind,
            },
        }
        if incident_ref:
            event["incident_ref"] = incident_ref
        return event

    def _incident_body(
        self,
        *,
        result: DownstreamProbeResult,
        incident_id: str,
        event_id: str,
    ) -> Dict[str, Any]:
        target = self._target_for_result(result)
        return {
            "schema_version": "pantheon.infrastructure-incident/1",
            "incident_id": incident_id,
            "tenant_id": self._tenant_id,
            "producer": self._producer,
            "source_event_id": event_id,
            "title": f"BFF downstream degradation: {result.target_name}",
            "status": "open",
            "severity": "high",
            # Source telemetry event time (hashed into the stable event id),
            # so a late delivery never becomes the incident's created_at.
            "created_at": result.window_started_at,
            "component": {
                "service_name": result.target_name,
                "component_kind": target.component_kind,
                "endpoint": target.health_url,
            },
            "telemetry_event_ids": [event_id],
            "evidence_summary": (
                f"{result.probe_kind} observed {result.failure_count}/"
                f"{result.sample_count} failures (rate={result.error_rate:.3f}); "
                f"consecutive_failures={result.consecutive_failures}; "
                f"detail={result.failure_reason or 'none'}"
            ),
        }

    def _telemetry_delivery_url(self) -> str:
        return f"{self._telemetry_url.rstrip('/')}{INFRASTRUCTURE_HEALTH_PATH}"

    def _incident_create_url(self) -> str:
        path = os.getenv(
            "PANTHEON_BFF_HEALTH_INCIDENT_CREATE_PATH",
            INFRASTRUCTURE_INCIDENT_PATH,
        ).strip()
        return f"{self._incidents_url.rstrip('/')}/{path.lstrip('/')}"

    def _incident_reconcile_url(self) -> str:
        path = os.getenv(
            "PANTHEON_BFF_HEALTH_INCIDENT_RECONCILE_PATH",
            INFRASTRUCTURE_INCIDENT_RECONCILE_PATH,
        ).strip()
        return f"{self._incidents_url.rstrip('/')}/{path.lstrip('/')}"

    async def reconcile_orphaned_incidents(
        self,
        *,
        observed_at: Optional[str] = None,
    ) -> bool:
        return await asyncio.to_thread(
            self.reconcile_orphaned_incidents_sync,
            observed_at=observed_at,
        )

    def reconcile_orphaned_incidents_sync(
        self,
        *,
        observed_at: Optional[str] = None,
    ) -> bool:
        if not self._incidents_url:
            return False
        probes = self._store.list_probes()
        healthy_components = sorted(
            name
            for name, probe in probes.items()
            if probe.ok and int(probe.consecutive_failures) == 0
        )
        if not healthy_components:
            return False

        incidents = self._store.list_incidents()
        referenced_incident_ids: List[str] = []
        orphaned_resolving_targets: List[ tuple[str, str] ] = []
        for target_name, row in incidents.items():
            status = str(row.get("status") or "").strip().lower()
            inc_id = str(row.get("incident_id") or "").strip()
            if not inc_id:
                continue
            if status in {"opening", "open"}:
                referenced_incident_ids.append(inc_id)
            elif status == "resolving":
                if self._store.has_active_incident_delivery(
                    target_name=target_name,
                    incident_id=inc_id,
                ):
                    referenced_incident_ids.append(inc_id)
                elif target_name in healthy_components:
                    orphaned_resolving_targets.append((target_name, inc_id))

        now_iso = str(observed_at or _utc_now_rfc3339()).strip() or _utc_now_rfc3339()
        body = {
            "tenant_id": self._tenant_id,
            "producer": self._producer,
            "healthy_components": healthy_components,
            "referenced_incident_ids": sorted(set(referenced_incident_ids)),
            "observed_at": now_iso,
            "resolved_at": now_iso,
            "resolution_reason": ORPHAN_RECOVERED_REASON,
        }
        headers = self._headers_for_delivery(
            {
                "event_id": f"orphan-reconcile:{now_iso}",
                "channel": "incident_reconcile",
            }
        )
        token = _POST_HEADERS.set(headers)
        try:
            ok, _status_code = _post_json(
                self._incident_reconcile_url(),
                body,
                min(self._http_timeout, 2.0),
            )
        finally:
            _POST_HEADERS.reset(token)

        if ok:
            for target_name, inc_id in orphaned_resolving_targets:
                self._store.set_incident_status(
                    target_name=target_name,
                    incident_id=inc_id,
                    status="resolved",
                    event_id=f"orphan-reconcile:{now_iso}",
                )
                self._open_incident_ids.pop(target_name, None)
        return bool(ok)

    async def _handle_probe_result(self, result: DownstreamProbeResult) -> None:
        # Durable SQLite work blocks on the WAL writer lock, so keep it off the
        # event loop that also serves BFF requests.
        error_window = await asyncio.to_thread(
            self._record_probe_result_sync, result
        )
        await asyncio.to_thread(self._deliver_due_sync)

        if (
            int(error_window["sample_count"]) >= self._error_rate_min_samples
            and float(error_window["error_rate"]) >= self._error_rate_threshold
        ):
            await self._emit_error_rate_window(
                target_name=result.target_name,
                window=error_window,
            )

    def _record_probe_result_sync(
        self, result: DownstreamProbeResult
    ) -> Dict[str, Any]:
        previous = self._store.get_probe(result.target_name)
        recorded = self._store.record_probe(result)
        self._state[result.target_name] = recorded

        error_window_start = _window_start(
            recorded.checked_at,
            self._error_rate_window,
        )
        error_window = self._store.append_error_sample(
            target_name=recorded.target_name,
            window_started_at=error_window_start,
            ok=recorded.ok,
            latency_ms=recorded.latency_ms,
            status_code=recorded.status_code,
            detail=recorded.failure_reason,
            observed_at=recorded.checked_at,
        )

        mapped = self._store.get_incident(recorded.target_name) or {}
        mapped_status = mapped.get("status")
        if not recorded.ok:
            self._store.clear_recovery(recorded.target_name)
        if recorded.ok and mapped_status in {"opening", "open"}:
            is_recovery = self._store.advance_recovery(
                target_name=recorded.target_name,
                now_epoch=_parse_rfc3339(recorded.checked_at).timestamp(),
                required_successes=self._recovery_successes,
                min_seconds=self._recovery_min_seconds,
                reopen_window_seconds=self._reopen_window_seconds,
            )
        else:
            is_recovery = bool(
                recorded.ok
                and (
                    (previous is not None and not previous.ok)
                    or recorded.target_name in self._open_incident_ids
                    or mapped_status == "resolving"
                )
            )
        if is_recovery:
            recorded.probe_kind = "recovery"
            recorded.window_started_at = _window_start(
                recorded.checked_at,
                self._probe_interval,
            )

        should_open = bool(
            not recorded.ok
            and recorded.consecutive_failures >= self._failure_threshold
        )
        incident = self._store.get_incident(recorded.target_name)
        incident_created = False

        # Reserve mapping before building the event so telemetry and incident
        # requests share one source event identity and incident reference.
        provisional_event = self._event_for_result(recorded, incident_ref=None)
        event_id = str(provisional_event["event_id"])
        if should_open:
            incident, incident_created = self._store.reserve_incident(
                target_name=recorded.target_name,
                event_id=event_id,
            )
            self._open_incident_ids[recorded.target_name] = str(
                incident["incident_id"]
            )

        event = self._event_for_result(
            recorded,
            incident_ref=str(incident["incident_id"]) if incident else None,
        )
        event_id = str(event["event_id"])
        opens_incident = bool(
            should_open
            and incident is not None
            and self._incidents_url
            and (
                incident_created
                or (
                    str(incident["status"]) == "opening"
                    and str(incident["opening_event_id"]) == event_id
                )
            )
        )
        sample_now = time.time()
        emit_telemetry = bool(
            previous is None
            or previous.ok != recorded.ok
            or is_recovery
            or opens_incident
            or (
                not recorded.ok
                and recorded.consecutive_failures == self._failure_threshold
            )
            or sample_now - self._last_telemetry_at.get(recorded.target_name, 0.0)
            >= _TELEMETRY_SAMPLE_INTERVAL_SECONDS
        )
        telemetry_delivery_id: Optional[str] = None
        if self._telemetry_url and emit_telemetry:
            self._last_telemetry_at[recorded.target_name] = sample_now
            telemetry_delivery_id = f"telemetry:{event_id}"
            self._store.queue_delivery(
                delivery_id=telemetry_delivery_id,
                event_id=event_id,
                channel="telemetry",
                target_name=recorded.target_name,
                url=self._telemetry_delivery_url(),
                body=event,
                dependency_ids=[],
                max_attempts=self._delivery_max_attempts,
            )

        if (
            should_open
            and incident is not None
            and self._incidents_url
            and (
                incident_created
                or (
                    str(incident["status"]) == "opening"
                    and str(incident["opening_event_id"]) == event_id
                )
            )
        ):
            self._store.queue_delivery(
                delivery_id=str(incident["create_delivery_id"]),
                event_id=event_id,
                channel="incident_open",
                target_name=recorded.target_name,
                url=self._incident_create_url(),
                body=self._incident_body(
                    result=recorded,
                    incident_id=str(incident["incident_id"]),
                    event_id=event_id,
                ),
                dependency_ids=[telemetry_delivery_id]
                if telemetry_delivery_id
                else [],
                max_attempts=self._delivery_max_attempts,
            )

        # Queue the resolve only on the opening/open -> resolving transition;
        # a mapping already resolving has its resolve delivery in the outbox.
        if (
            is_recovery
            and incident is not None
            and self._incidents_url
            and str(incident["status"]) in {"opening", "open"}
        ):
            incident_id = str(incident["incident_id"])
            resolve_delivery_id = f"incident-resolve:{event_id}"
            dependencies = [str(incident["create_delivery_id"])]
            if telemetry_delivery_id:
                dependencies.append(telemetry_delivery_id)
            self._store.queue_delivery(
                delivery_id=resolve_delivery_id,
                event_id=event_id,
                channel="incident_resolve",
                target_name=recorded.target_name,
                url=(
                    f"{self._incidents_url.rstrip('/')}/api/incidents/"
                    f"{incident_id}/status"
                ),
                body={
                    "status": "resolved",
                    "resolved_at": recorded.checked_at,
                    "source_event_id": event_id,
                    "telemetry_event_ids": [event_id],
                },
                dependency_ids=dependencies,
                max_attempts=self._delivery_max_attempts,
            )
            self._store.set_incident_status(
                target_name=recorded.target_name,
                incident_id=incident_id,
                status="resolving",
                event_id=event_id,
            )

        return error_window

    async def _emit_error_rate_window(
        self,
        *,
        target_name: str,
        window: Mapping[str, Any],
    ) -> bool:
        """Queue the window event; True only once delivery intent is durable."""
        window_started_at = str(window["window_started_at"])
        flight_key = (target_name, window_started_at)
        if flight_key in self._error_windows_in_flight:
            return False
        self._error_windows_in_flight.add(flight_key)
        claimed = await asyncio.to_thread(
            self._store.claim_window,
            target_name=target_name,
            probe_kind="error_rate",
            window_started_at=window_started_at,
            owner_id=self._instance_id,
            lease_seconds=max(self._http_timeout * 2, self._probe_interval),
        )
        if not claimed:
            self._error_windows_in_flight.discard(flight_key)
            return False
        try:
            await asyncio.to_thread(
                self._queue_error_rate_window_sync, target_name, window
            )
            # Delivery intent is durable from here; complete the window so it
            # is never re-queued, even if the immediate delivery attempt fails.
            await asyncio.to_thread(
                self._store.complete_window,
                target_name=target_name,
                probe_kind="error_rate",
                window_started_at=window_started_at,
                owner_id=self._instance_id,
            )
            try:
                await asyncio.to_thread(self._deliver_due_sync)
            except Exception as exc:  # noqa: BLE001
                log.warning("error-rate delivery deferred: %s", exc)
            return True
        finally:
            self._error_windows_in_flight.discard(flight_key)

    def _queue_error_rate_window_sync(
        self, target_name: str, window: Mapping[str, Any]
    ) -> None:
        window_started_at = str(window["window_started_at"])
        result = DownstreamProbeResult(
            target_name=target_name,
            ok=False,
            status_code=int(window["last_status_code"]),
            latency_ms=float(window["latency_ms"]),
            checked_at=str(window["last_observed_at"]),
            failure_reason=str(window.get("last_detail") or "error-rate threshold exceeded"),
            consecutive_failures=(
                self._store.get_probe(target_name).consecutive_failures
                if self._store.get_probe(target_name)
                else 0
            ),
            probe_kind="error_rate",
            window_started_at=window_started_at,
            sample_count=int(window["sample_count"]),
            failure_count=int(window["failure_count"]),
            error_rate=float(window["error_rate"]),
        )
        # Avoid recording the aggregate as the latest interval state; it is
        # a second trigger over the same durable samples.
        incident, incident_created = self._store.reserve_incident(
            target_name=target_name,
            event_id=str(
                self._event_for_result(result, incident_ref=None)["event_id"]
            ),
        )
        self._open_incident_ids[target_name] = str(incident["incident_id"])
        event = self._event_for_result(
            result,
            incident_ref=str(incident["incident_id"]),
        )
        event_id = str(event["event_id"])
        telemetry_delivery_id: Optional[str] = None
        if self._telemetry_url:
            telemetry_delivery_id = f"telemetry:{event_id}"
            self._store.queue_delivery(
                delivery_id=telemetry_delivery_id,
                event_id=event_id,
                channel="telemetry",
                target_name=target_name,
                url=self._telemetry_delivery_url(),
                body=event,
                dependency_ids=[],
                max_attempts=self._delivery_max_attempts,
            )
        if self._incidents_url and incident_created:
            self._store.queue_delivery(
                delivery_id=str(incident["create_delivery_id"]),
                event_id=event_id,
                channel="incident_open",
                target_name=target_name,
                url=self._incident_create_url(),
                body=self._incident_body(
                    result=result,
                    incident_id=str(incident["incident_id"]),
                    event_id=event_id,
                ),
                dependency_ids=[telemetry_delivery_id]
                if telemetry_delivery_id
                else [],
                max_attempts=self._delivery_max_attempts,
            )

    def record_downstream_outcome(
        self,
        *,
        target_name: str,
        ok: bool,
        status_code: int,
        latency_ms: float = 0.0,
        detail: Optional[str] = None,
        observed_at: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Record an adapter request outcome for the durable error-rate window.

        Adapter layers can call this without waiting for the interval probe.
        Unknown targets fail closed instead of creating an ungoverned component
        name outside the configured registry.
        """

        if target_name not in self._resolve_target_registry():
            raise ValueError(f"unknown downstream health target: {target_name}")
        timestamp = observed_at or _utc_now_rfc3339()
        window_start = _window_start(timestamp, self._error_rate_window)
        latency = max(0.0, float(latency_ms))
        with self._pending_lock:
            if self._pending_samples + self._inflight_samples >= self._pending_max:
                self._pending_dropped += 1
                return None
            agg = self._pending_windows.get((target_name, window_start))
            if agg is None:
                agg = {
                    "sample_count": 0,
                    "failure_count": 0,
                    "latency_total_ms": 0.0,
                }
                self._pending_windows[(target_name, window_start)] = agg
            agg["sample_count"] += 1
            agg["failure_count"] += 0 if ok else 1
            agg["latency_total_ms"] += latency
            agg["last_status_code"] = status_code
            agg["last_detail"] = detail
            agg["last_observed_at"] = timestamp
            probe = self._pending_probes.get(target_name)
            if probe is None:
                probe = {"fail_run": 0, "had_success": False}
                self._pending_probes[target_name] = probe
            if ok:
                probe["fail_run"] = 0
                probe["had_success"] = True
            else:
                probe["fail_run"] += 1
            probe.update(
                ok=ok,
                status_code=status_code,
                latency_ms=latency_ms,
                checked_at=timestamp,
                failure_reason=detail if not ok else None,
            )
            self._pending_samples += 1
        # Persistence and threshold evaluation happen on the monitor loop.
        return None

    def _take_pending(self) -> tuple[Dict[tuple, Dict[str, Any]], Dict[str, Dict[str, Any]], int]:
        with self._pending_lock:
            windows, probes, samples = (
                self._pending_windows,
                self._pending_probes,
                self._pending_samples,
            )
            self._pending_windows = {}
            self._pending_probes = {}
            self._pending_samples = 0
            # Reserve capacity for the in-flight batch until commit/restore.
            self._inflight_samples = samples
        return windows, probes, samples

    def _restore_pending(
        self,
        windows: Dict[tuple, Dict[str, Any]],
        probes: Dict[str, Dict[str, Any]],
        samples: int,
    ) -> None:
        """Put an unflushed batch back in front of anything newer."""
        with self._pending_lock:
            for key, old in windows.items():
                new = self._pending_windows.get(key)
                if new is None:
                    self._pending_windows[key] = old
                    continue
                new["sample_count"] += old["sample_count"]
                new["failure_count"] += old["failure_count"]
                new["latency_total_ms"] += old["latency_total_ms"]
            for name, old in probes.items():
                new = self._pending_probes.get(name)
                if new is None:
                    self._pending_probes[name] = old
                    continue
                if not new["had_success"]:
                    # Newer batch is a pure failure run continuing the old one.
                    new["fail_run"] += old["fail_run"]
                    new["had_success"] = old["had_success"]
            self._pending_samples += samples
            self._inflight_samples = 0
            self._flush_failures += 1

    def flush_outcomes_sync(self) -> List[Dict[str, Any]]:
        """Persist buffered request outcomes; return windows over threshold.

        A locked database keeps the samples for the next flush.
        """
        with self._flush_lock:
            return self._flush_outcomes_locked()

    def _flush_outcomes_locked(self) -> List[Dict[str, Any]]:
        windows, probes, samples = self._take_pending()
        if not windows and not probes:
            with self._pending_lock:
                self._inflight_samples = 0
            return []
        try:
            touched = self._store.flush_outcomes(windows=windows, probes=probes)
        except BaseException as exc:  # noqa: BLE001
            self._restore_pending(windows, probes, samples)
            if not isinstance(exc, Exception):
                raise
            log.warning("outcome flush deferred: %s", exc)
            return []
        with self._pending_lock:
            self._inflight_samples = 0
        return [
            w
            for w in touched
            if int(w["sample_count"]) >= self._error_rate_min_samples
            and float(w["error_rate"]) >= self._error_rate_threshold
        ]

    async def flush_outcomes(self) -> List[Dict[str, Any]]:
        with self._pending_lock:
            if not self._pending_windows and not self._pending_probes:
                return []
        crossed = await asyncio.to_thread(self.flush_outcomes_sync)
        for window in crossed:
            key = (str(window["target_name"]), str(window["window_started_at"]))
            if key in self._error_windows_emitted:
                continue
            try:
                done = await self._emit_error_rate_window(
                    target_name=key[0], window=window
                )
            except Exception as exc:  # noqa: BLE001
                log.warning("error-rate emit deferred: %s", exc)
                continue
            if not done:
                continue  # retried on the next flush that touches the window
            self._error_windows_emitted[key] = None
            while len(self._error_windows_emitted) > 4096:
                self._error_windows_emitted.pop(next(iter(self._error_windows_emitted)))
        return crossed

    def _resolve_telemetry_service_jwt(self) -> str:
        """Explicit override, else the file principal; a configured bad file fails closed."""
        if self._telemetry_service_jwt is not None:
            return str(self._telemetry_service_jwt).strip()
        try:
            return (
                configured_service_token("PANTHEON_BFF_HEALTH_TELEMETRY_JWT")
                or os.getenv("PANTHEON_TELEMETRY_INFRA_SERVICE_JWT", "").strip()
            )
        except RuntimeError:
            raise RuntimeError(
                "PANTHEON_BFF_HEALTH_TELEMETRY_JWT_FILE is absent, unsafe or malformed"
            ) from None

    def _headers_for_delivery(self, delivery: Mapping[str, Any]) -> Dict[str, str]:
        event_id = str(delivery["event_id"])
        channel = str(delivery["channel"])
        headers = {"Idempotency-Key": event_id}
        if channel == "telemetry":
            token = self._resolve_telemetry_service_jwt()
            if not token:
                raise RuntimeError(
                    "PANTHEON_BFF_HEALTH_TELEMETRY_JWT is unconfigured"
                )
            headers["Authorization"] = (
                token if token.lower().startswith("bearer ") else f"Bearer {token}"
            )
            headers["X-Tenant-Id"] = self._tenant_id
        elif self._incident_service_token:
            token = str(self._incident_service_token).strip()
            headers["Authorization"] = (
                token if token.lower().startswith("bearer ") else f"Bearer {token}"
            )
            headers["X-Tenant-Id"] = self._tenant_id
        return headers

    def _deliver_due_sync(self) -> int:
        for target_name in self._store.quarantine_stale(
            max_age_seconds=self._delivery_max_age
        ):
            self._open_incident_ids.pop(target_name, None)
        delivered_count = 0
        # Drain newly unblocked dependency stages in the same cycle.  A bounded
        # loop prevents a malformed graph from monopolizing the worker.
        for _round in range(100):
            batch = self._store.claim_due(
                owner_id=self._instance_id,
                lease_seconds=max(5.0, self._http_timeout * 2),
            )
            if not batch:
                break
            for delivery in batch:
                channel = str(delivery["channel"])
                try:
                    headers = self._headers_for_delivery(delivery)
                except RuntimeError as exc:
                    self._store.fail_delivery(
                        delivery,
                        error=str(exc),
                        fatal=False,
                        base_backoff_seconds=self._delivery_backoff,
                        incident_retry_window_seconds=self._incident_retry_window,
                        incident_max_backoff_seconds=self._incident_max_backoff,
                    )
                    continue
                body = json.loads(str(delivery["body_json"]))
                if channel in {"incident_open", "incident_resolve"}:
                    failed_telemetry = self._store.failed_telemetry_dependencies(
                        delivery
                    )
                    if failed_telemetry and channel == "incident_open":
                        # Sent past a failed telemetry write; only the
                        # evidence text changes, no contract field is added.
                        body["evidence_summary"] = (
                            f"{body.get('evidence_summary', '')}; telemetry "
                            f"event {', '.join(failed_telemetry)} was not "
                            "delivered"
                        )
                token = _POST_HEADERS.set(headers)
                try:
                    ok, status = _post_json(
                        str(delivery["url"]),
                        body,
                        self._http_timeout,
                    )
                finally:
                    _POST_HEADERS.reset(token)

                if ok:
                    if not self._store.complete_delivery(delivery):
                        continue
                    delivered_count += 1
                    if channel in {"incident_open", "incident_resolve"}:
                        mapping = self._store.get_incident(
                            str(delivery["target_name"])
                        )
                        if mapping is not None:
                            next_status = (
                                "open"
                                if channel == "incident_open"
                                else "resolved"
                            )
                            self._store.set_incident_status(
                                target_name=str(delivery["target_name"]),
                                incident_id=str(mapping["incident_id"]),
                                status=next_status,
                                event_id=str(delivery["event_id"]),
                            )
                            if next_status == "resolved":
                                self._open_incident_ids.pop(
                                    str(delivery["target_name"]),
                                    None,
                                )
                            else:
                                self._open_incident_ids[
                                    str(delivery["target_name"])
                                ] = str(mapping["incident_id"])
                    continue

                retryable = (
                    status < 0
                    or status in {408, 425, 429}
                    or status >= 500
                )
                # 409 means a provider-side identity/concurrency conflict for
                # both telemetry and incident authorities.  It is not a
                # successful idempotent delivery receipt; leave it retry/DLQ
                # visible rather than falsely mutating incident mappings.
                self._store.fail_delivery(
                    delivery,
                    error=(
                        f"HTTP {status}"
                        if status >= 0
                        else "network_error"
                    ),
                    fatal=not retryable,
                    base_backoff_seconds=self._delivery_backoff,
                    incident_retry_window_seconds=self._incident_retry_window,
                    incident_max_backoff_seconds=self._incident_max_backoff,
                )
        return delivered_count

    def replay_dead_letters(
        self,
        *,
        actor_id: str,
        approval_ref: str,
        reason: str,
        event_id: Optional[str] = None,
        channel: Optional[str] = None,
    ) -> Dict[str, Any]:
        # Without an explicit event id, only dead letters inside the delivery
        # age bound are redriven; older rows need an explicit event id.
        replayed = self._store.replay_dead_letters(
            actor_id=actor_id,
            approval_ref=approval_ref,
            reason=reason,
            event_id=event_id,
            channel=channel,
            max_age_seconds=None if event_id else self._delivery_max_age,
        )
        delivered = self._deliver_due_sync()
        return {
            "replayed": replayed,
            "delivered_now": delivered,
            "event_id": event_id,
            "channel": channel,
            "delivery_max_age_seconds": None if event_id else self._delivery_max_age,
            "actor_id": actor_id,
            "approval_ref": approval_ref,
            "delivery": self._store.delivery_counts(),
        }

    def list_delivery_records(
        self,
        *,
        event_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        return self._store.list_deliveries(event_id=event_id)

    # Compatibility helpers retained as thin durable-outbox entry points.
    def _emit_telemetry_sync(self, result: DownstreamProbeResult) -> Optional[str]:
        if not self._telemetry_url:
            return None
        event = self._event_for_result(result, incident_ref=None)
        event_id = str(event["event_id"])
        self._store.queue_delivery(
            delivery_id=f"telemetry:{event_id}",
            event_id=event_id,
            channel="telemetry",
            target_name=result.target_name,
            url=self._telemetry_delivery_url(),
            body=event,
            dependency_ids=[],
            max_attempts=self._delivery_max_attempts,
        )
        self._deliver_due_sync()
        return event_id

    def _open_or_update_incident_sync(
        self,
        result: DownstreamProbeResult,
        telemetry_event_id: Optional[str] = None,
    ) -> Optional[str]:
        if not self._incidents_url:
            return None
        event_id = telemetry_event_id or str(
            self._event_for_result(result, incident_ref=None)["event_id"]
        )
        incident, created = self._store.reserve_incident(
            target_name=result.target_name,
            event_id=event_id,
        )
        incident_id = str(incident["incident_id"])
        self._open_incident_ids[result.target_name] = incident_id
        if created or str(incident["status"]) == "opening":
            telemetry_delivery_id = f"telemetry:{event_id}"
            dependencies = [
                telemetry_delivery_id
                for item in self._store.list_deliveries(event_id=event_id)
                if item["delivery_id"] == telemetry_delivery_id
            ]
            self._store.queue_delivery(
                delivery_id=str(incident["create_delivery_id"]),
                event_id=event_id,
                channel="incident_open",
                target_name=result.target_name,
                url=self._incident_create_url(),
                body=self._incident_body(
                    result=result,
                    incident_id=incident_id,
                    event_id=event_id,
                ),
                dependency_ids=dependencies,
                max_attempts=self._delivery_max_attempts,
            )
            self._deliver_due_sync()
        return incident_id

    def _resolve_incident_sync(
        self,
        result: DownstreamProbeResult,
        incident_id: str,
        telemetry_event_id: Optional[str] = None,
    ) -> bool:
        if not self._incidents_url:
            return False
        event_id = telemetry_event_id or str(
            self._event_for_result(result, incident_ref=incident_id)["event_id"]
        )
        mapping = self._store.get_incident(result.target_name)
        dependencies: List[str] = []
        if mapping:
            dependencies.append(str(mapping["create_delivery_id"]))
        telemetry_delivery_id = f"telemetry:{event_id}"
        if any(
            item["delivery_id"] == telemetry_delivery_id
            for item in self._store.list_deliveries(event_id=event_id)
        ):
            dependencies.append(telemetry_delivery_id)
        delivery_id = f"incident-resolve:{event_id}"
        self._store.queue_delivery(
            delivery_id=delivery_id,
            event_id=event_id,
            channel="incident_resolve",
            target_name=result.target_name,
            url=(
                f"{self._incidents_url.rstrip('/')}/api/incidents/"
                f"{incident_id}/status"
            ),
            body={
                "status": "resolved",
                "resolved_at": result.checked_at,
                "source_event_id": event_id,
                "telemetry_event_ids": [event_id],
            },
            dependency_ids=dependencies,
            max_attempts=self._delivery_max_attempts,
        )
        self._deliver_due_sync()
        records = [
            item
            for item in self._store.list_deliveries(event_id=event_id)
            if item["delivery_id"] == delivery_id
        ]
        return bool(records and records[0]["status"] == "delivered")
