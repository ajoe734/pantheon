from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import logging
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from services.foundation.reliable_delivery import (
    atomic_temp_path,
    sweep_locked_stale_temp_siblings,
    sweep_stale_temp_siblings,
)
from services.background_worker_health import (
    healthcheck as check_worker_health,
    write_health,
)
from services.trade_journey.correlation_envelope import propagate_envelope
from telemetry_client import fetch_runtime_summaries

_RUNTIME_MANAGER_DIR = Path(__file__).resolve().parents[1] / "runtime-manager"
if str(_RUNTIME_MANAGER_DIR) not in sys.path:
    sys.path.insert(0, str(_RUNTIME_MANAGER_DIR))

try:
    from runtime_manager_client import RuntimeManagerClient  # type: ignore
except ImportError:  # pragma: no cover - defensive fallback
    RuntimeManagerClient = None  # type: ignore[assignment]


logger = logging.getLogger(__name__)


DEFAULT_WARNING_RELATIVE_DELTA = 0.2
DEFAULT_CRITICAL_RELATIVE_DELTA = 0.5
DRIFT_STATUSES = {"warning", "critical"}
SUMMARY_NUMERIC_FIELDS = (
    "pnl",
    "drawdown",
    "sharpe_ratio",
    "fill_rate",
    "avg_slippage_bps",
    "total_trades",
    "queue_lag_ms",
    "event_delivery_lag_ms",
)
CONSUMER_STATE_VERSION = 2
_WORKER_NAME = "reconciliation-drift-consumer"
COMPLETED_RETENTION = 2000
_ACTIVE_SUMMARY_STATES = {"active", "running", "healthy"}


class TransientDeliveryError(RuntimeError):
    """Delivery failed for a reason that is expected to clear (DNS, timeout, deploy recreate)."""


class SummaryNotEligible(ValueError):
    """The summary has no lifecycle identity yet (no trace_id); not an invalid summary."""


class ConsumerStateError(RuntimeError):
    """Raised when durable consumer state is corrupt or cannot be checkpointed."""


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _numeric(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _safe_id(value: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", value.strip())
    safe = safe.strip("-._")
    return safe or "unknown"


def _next_id(prefix: str, timestamp: str, existing: set[str]) -> str:
    date_prefix = timestamp[:10].replace("-", "")
    index = len(existing) + 1
    candidate = f"{prefix}-{date_prefix}-{index:03d}"
    while candidate in existing:
        index += 1
        candidate = f"{prefix}-{date_prefix}-{index:03d}"
    return candidate


def _terminal_incident_ids(response: dict[str, Any]) -> list[str]:
    """Extract the durable incident references handed to Evolution.

    Reconciliation can receive either the direct telemetry-consume response
    (``incident_cases``) or a scheduler-shaped response (``incident_ids``).
    Preserve response order while deduplicating so one event retry cannot
    create a second Evolution input reference.
    """
    values: list[Any] = []
    for field in ("terminal_incident_id", "incident_id"):
        values.append(response.get(field))
    for field in ("terminal_incident_ids", "incident_ids"):
        raw = response.get(field)
        if isinstance(raw, list):
            values.extend(raw)
    incident_cases = response.get("incident_cases")
    if isinstance(incident_cases, list):
        for case in incident_cases:
            if isinstance(case, dict):
                values.append(case.get("incident_id") or case.get("id"))

    result: list[str] = []
    for value in values:
        incident_id = str(value or "").strip()
        if incident_id and incident_id not in result:
            result.append(incident_id)
    return result


def _status_rank(status: str) -> int:
    return {"ok": 0, "warning": 1, "critical": 2}.get(status, 0)


def _threshold_for(metric: str, thresholds: dict[str, Any]) -> tuple[float, float]:
    raw = thresholds.get(metric)
    if isinstance(raw, dict):
        warning = _numeric(raw.get("warning_relative_delta"))
        critical = _numeric(raw.get("critical_relative_delta"))
        return (
            DEFAULT_WARNING_RELATIVE_DELTA if warning is None else warning,
            DEFAULT_CRITICAL_RELATIVE_DELTA if critical is None else critical,
        )
    return DEFAULT_WARNING_RELATIVE_DELTA, DEFAULT_CRITICAL_RELATIVE_DELTA


def _drift_type_for_metric(metric: str) -> str:
    normalized = metric.lower()
    if "slippage" in normalized:
        return "slippage"
    if normalized in {"pnl", "profit", "profit_loss", "return", "returns"} or "drawdown" in normalized:
        return "pnl"
    if any(token in normalized for token in ("fee", "cost", "commission")):
        return "cost"
    if any(token in normalized for token in ("health", "heartbeat", "latency")):
        return "runtime_health"
    if "policy" in normalized:
        return "policy"
    return "execution"


def _severity_for_status(status: str) -> str:
    if status == "critical":
        return "critical"
    if status == "warning":
        return "medium"
    return "low"


def _recommended_action(severity: str, deployment_stage: str | None) -> str:
    if severity == "critical":
        if deployment_stage in {"live", "canary"}:
            return "open_incident"
        return "rerun_research"
    if severity in {"high", "medium"}:
        return "rerun_research"
    return "observe"


def _event_payload(payload: dict[str, Any]) -> dict[str, Any]:
    event = payload.get("event")
    if isinstance(event, dict) and not payload.get("metrics"):
        merged = dict(event)
        if payload.get("status") and "source_status" not in merged:
            merged["source_status"] = payload["status"]
        return merged
    return payload


def load_telemetry_events_from_payload(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        events: list[dict[str, Any]] = []
        for item in payload:
            events.extend(load_telemetry_events_from_payload(item))
        return events
    if not isinstance(payload, dict):
        return []
    if isinstance(payload.get("events"), list):
        return load_telemetry_events_from_payload(payload["events"])
    if isinstance(payload.get("telemetry_events"), list):
        return load_telemetry_events_from_payload(payload["telemetry_events"])
    return [_event_payload(payload)]


def load_telemetry_events_from_path(path: str | Path) -> list[dict[str, Any]]:
    source = Path(path)
    if source.is_dir():
        events: list[dict[str, Any]] = []
        for child in sorted(source.iterdir()):
            if child.suffix.lower() in {".json", ".jsonl"}:
                events.extend(load_telemetry_events_from_path(child))
        return events
    if not source.exists():
        raise FileNotFoundError(f"telemetry fixture path not found: {source}")
    if source.suffix.lower() == ".jsonl":
        events = []
        for line in source.read_text(encoding="utf-8").splitlines():
            if line.strip():
                events.extend(load_telemetry_events_from_payload(json.loads(line)))
        return events
    return load_telemetry_events_from_payload(json.loads(source.read_text(encoding="utf-8")))


def _event_metrics(event: dict[str, Any]) -> dict[str, float]:
    raw_metrics = event.get("metrics") or event.get("observed_metrics") or {}
    if not isinstance(raw_metrics, dict):
        return {}
    metrics: dict[str, float] = {}
    for key, raw_value in raw_metrics.items():
        number = _numeric(raw_value)
        if number is not None:
            metrics[str(key)] = number
    return metrics


def _event_baseline_metrics(event: dict[str, Any], fallback: dict[str, Any] | None) -> dict[str, Any]:
    for key in ("baseline_metrics", "baseline"):
        raw = event.get(key)
        if isinstance(raw, dict):
            metrics = raw.get("metrics") if key == "baseline" else raw
            if isinstance(metrics, dict):
                return metrics
    return fallback or {}


def _event_thresholds(event: dict[str, Any], fallback: dict[str, Any] | None) -> dict[str, Any]:
    raw = event.get("thresholds")
    if isinstance(raw, dict):
        return raw
    return fallback or {}


def _build_drift_checks(
    *,
    baseline_metrics: dict[str, Any],
    observed_metrics: dict[str, float],
    thresholds: dict[str, Any],
) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    for metric, baseline_raw in sorted(baseline_metrics.items()):
        baseline = _numeric(baseline_raw)
        if baseline is None:
            continue
        observed = observed_metrics.get(metric)
        if observed is None:
            continue
        denominator = abs(baseline) if baseline != 0 else 1.0
        relative_delta = abs(observed - baseline) / denominator
        warning_threshold, critical_threshold = _threshold_for(metric, thresholds)
        if relative_delta >= critical_threshold:
            status = "critical"
        elif relative_delta >= warning_threshold:
            status = "warning"
        else:
            status = "ok"
        checks.append(
            {
                "metric": metric,
                "status": status,
                "baseline": baseline,
                "observed": observed,
                "relative_delta": relative_delta,
                "warning_relative_delta": warning_threshold,
                "critical_relative_delta": critical_threshold,
            }
        )
    return checks


def build_drift_report_from_event(
    event: dict[str, Any],
    *,
    baseline_metrics: dict[str, Any] | None = None,
    thresholds: dict[str, Any] | None = None,
    generated_at: str | None = None,
    existing_report_ids: set[str] | None = None,
) -> dict[str, Any] | None:
    normalized = _event_payload(event)
    timestamp = generated_at or str(normalized.get("generated_at") or normalized.get("event_time") or utc_now())
    observed_metrics = _event_metrics(normalized)
    baseline = _event_baseline_metrics(normalized, baseline_metrics)
    event_thresholds = _event_thresholds(normalized, thresholds)
    checks = _build_drift_checks(
        baseline_metrics=baseline,
        observed_metrics=observed_metrics,
        thresholds=event_thresholds,
    )
    breached = [check for check in checks if check["status"] in DRIFT_STATUSES]
    if not breached:
        return None

    worst_check = max(breached, key=lambda check: _status_rank(str(check["status"])))
    severity = _severity_for_status(str(worst_check["status"]))
    event_id = str(normalized.get("event_id") or normalized.get("id") or "").strip()
    existing = existing_report_ids or set()
    report_id = str(normalized.get("drift_report_id") or "").strip()
    if not report_id and event_id:
        report_id = f"drift-{_safe_id(event_id)}"
    if not report_id:
        report_id = _next_id("drift", timestamp, existing)

    recon_run_id = str(normalized.get("recon_run_id") or "").strip()
    if not recon_run_id and event_id:
        recon_run_id = f"recon-{_safe_id(event_id)}"
    if not recon_run_id:
        recon_run_id = _next_id("recon", timestamp, existing)

    binding_id = str(
        normalized.get("binding_id")
        or normalized.get("runtime_binding_id")
        or normalized.get("scope_ref")
        or ""
    ).strip()
    runtime_id = str(normalized.get("runtime_id") or "").strip()
    scope_ref = binding_id or runtime_id or event_id or report_id
    deployment_stage = str(normalized.get("deployment_stage") or normalized.get("mode") or "").strip().lower() or None
    deployment_plan_id = str(normalized.get("deployment_plan_id") or normalized.get("plan_id") or "").strip()
    capital_pool_id = str(normalized.get("capital_pool_id") or "").strip()
    persona_capital_binding_id = str(
        normalized.get("persona_capital_binding_id") or normalized.get("persona_binding_id") or ""
    ).strip()
    trace_id = str(normalized.get("trace_id") or "").strip()
    correlation_envelope = normalized.get("correlation_envelope")
    tenant_id = str(
        normalized.get("tenant_id")
        or (
            correlation_envelope.get("tenant_id")
            if isinstance(correlation_envelope, dict)
            else ""
        )
        or ""
    ).strip()
    baseline_ref = str(
        normalized.get("baseline_ref")
        or normalized.get("paper_baseline_ref")
        or "governed-runtime-baseline"
    )
    current_ref = str(normalized.get("current_ref") or normalized.get("actual_ref") or event_id or report_id)

    evidence_refs: list[str] = []
    if event_id:
        evidence_refs.append(f"telemetry_event:{event_id}")
    if binding_id:
        evidence_refs.append(f"runtime_binding:{binding_id}")
    artifact_id = str(normalized.get("artifact_id") or "").strip()
    artifact_version = str(normalized.get("artifact_version") or "").strip()
    if artifact_id:
        artifact_ref = artifact_id if not artifact_version else f"{artifact_id}@{artifact_version}"
        evidence_refs.append(f"artifact:{artifact_ref}")
    evidence_refs.append(f"drift_report:{report_id}")
    evidence_refs.append(f"reconciliation_record:{recon_run_id}")
    for ref in normalized.get("evidence_refs") or []:
        if isinstance(ref, str):
            evidence_refs.append(ref)

    cluster_id = str(normalized.get("incident_cluster_id") or "").strip()
    if not cluster_id:
        cluster_id = f"drift:{_safe_id(str(worst_check['metric']))}"

    result = {
        "id": report_id,
        "drift_report_id": report_id,
        "tenant_id": tenant_id or None,
        "recon_run_id": recon_run_id,
        "drift_type": _drift_type_for_metric(str(worst_check["metric"])),
        "incident_cluster_id": cluster_id,
        "scope_ref": scope_ref,
        "binding_id": binding_id or None,
        "runtime_id": runtime_id or None,
        "deployment_stage": deployment_stage,
        "deployment_plan_id": deployment_plan_id or None,
        "capital_pool_id": capital_pool_id or None,
        "persona_capital_binding_id": persona_capital_binding_id or None,
        "artifact_id": artifact_id or None,
        "artifact_version": artifact_version or None,
        "trace_id": trace_id or None,
        "telemetry_event_ids": [event_id] if event_id else [],
        "baseline_ref": baseline_ref,
        "current_ref": current_ref,
        "severity": severity,
        "metrics": {
            "baseline_metrics": baseline,
            "current_metrics": observed_metrics,
            "drift_checks": checks,
            "breached_metric_ids": [str(check["metric"]) for check in breached],
            "worst_metric": str(worst_check["metric"]),
        },
        "evidence_refs": evidence_refs,
        "recommended_action": _recommended_action(severity, deployment_stage),
        "status": "open",
        "generated_at": timestamp,
        "source_contract": {
            "telemetry_truth_owner": "telemetry-ingest",
            "derived_only": True,
            "emergency_control_chain_affected": False,
        },
    }
    incoming_envelope = correlation_envelope
    if isinstance(incoming_envelope, dict):
        result["correlation_envelope"] = propagate_envelope(
            incoming_envelope,
            producer="reconciliation.drift",
            event_id=recon_run_id,
            event_time=timestamp,
        )
    return result


def _consume_timeout_seconds() -> float:
    """The consume handler synchronously calls the incidents API (up to 90s); wait slightly longer, never unbounded."""
    return float(os.getenv("RECONCILIATION_DRIFT_CONSUMER_POST_TIMEOUT_SECONDS", "100"))


def post_events(service_url: str, events: list[dict[str, Any]]) -> dict[str, Any]:
    url = service_url.rstrip("/") + "/api/reconciliation-drift/telemetry-events/consume"
    tenant_ids = {
        str(
            event.get("tenant_id")
            or (
                event.get("correlation_envelope", {}).get("tenant_id")
                if isinstance(event.get("correlation_envelope"), dict)
                else ""
            )
            or os.getenv("PANTHEON_TENANT_ID")
            or ""
        ).strip()
        for event in events
    }
    tenant_ids.discard("")
    if len(tenant_ids) > 1:
        raise RuntimeError("one consumer delivery cannot span multiple tenants")
    tenant_id = next(iter(tenant_ids), "")
    headers = {"Content-Type": "application/json"}
    if tenant_id:
        headers["X-Tenant-Id"] = tenant_id
    auth_token = os.getenv("RECONCILIATION_DRIFT_AUTH_TOKEN", "")
    if auth_token:
        headers["Authorization"] = f"Bearer {auth_token}"
    request = urllib.request.Request(
        url,
        data=json.dumps(
            {
                "tenant_id": tenant_id or None,
                "worker_id": os.getenv(
                    "RECONCILIATION_DRIFT_CONSUMER_WORKER_ID",
                    f"{os.getenv('HOSTNAME', 'consumer')}:{os.getpid()}",
                ),
                "events": events,
            }
        ).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=_consume_timeout_seconds()) as response:  # noqa: S310 - dev service URL is operator configured.
            body = response.read().decode("utf-8")
            decoded = json.loads(body) if body else {}
            if isinstance(decoded, dict) and decoded.get("status") == "deferred":
                raise TransientDeliveryError("reconciliation-drift consume lease is active")
            return decoded
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        error_cls = TransientDeliveryError if exc.code in {502, 503, 504} else RuntimeError
        raise error_cls(f"reconciliation-drift consume failed: {exc.code} {detail}") from exc
    except urllib.error.URLError as exc:
        raise TransientDeliveryError(f"reconciliation-drift service unavailable: {exc.reason}") from exc
    except OSError as exc:  # read timeouts/resets raise bare TimeoutError/OSError, not URLError
        raise TransientDeliveryError(f"reconciliation-drift service unavailable: {exc!r}") from exc


def runtime_summary_to_event(summary: dict[str, Any]) -> dict[str, Any]:
    """Convert one authoritative summary without fabricating identity or metrics."""
    event_id = str(summary.get("last_event_id") or summary.get("last_heartbeat_event_id") or "").strip()
    binding_id = str(summary.get("binding_id") or summary.get("runtime_binding_id") or "").strip()
    runtime_id = str(summary.get("runtime_id") or summary.get("id") or "").strip()
    deployment_stage = str(summary.get("deployment_stage") or "").strip().lower()
    required = {
        "event_id": event_id,
        "binding_id": binding_id,
        "runtime_id": runtime_id,
        "deployment_stage": deployment_stage,
        "deployment_plan_id": str(summary.get("deployment_plan_id") or summary.get("plan_id") or "").strip(),
        "capital_pool_id": str(summary.get("capital_pool_id") or "").strip(),
        "persona_capital_binding_id": str(summary.get("persona_capital_binding_id") or "").strip(),
        "artifact_id": str(summary.get("artifact_id") or "").strip(),
        "artifact_version": str(summary.get("artifact_version") or "").strip(),
        "trace_id": str(summary.get("trace_id") or "").strip(),
    }
    missing = sorted(key for key, value in required.items() if not value)
    if missing == ["trace_id"]:
        raise SummaryNotEligible("runtime summary has no lifecycle identity: trace_id")
    if missing:
        raise ValueError("runtime summary missing authoritative identity: " + ", ".join(missing))

    metrics: dict[str, float] = {}
    nested_metrics = summary.get("observed_metrics") or summary.get("metrics") or {}
    if isinstance(nested_metrics, dict):
        for key, value in nested_metrics.items():
            numeric = _numeric(value)
            if numeric is not None:
                metrics[str(key)] = numeric
    for field in SUMMARY_NUMERIC_FIELDS:
        numeric = _numeric(summary.get(field))
        if numeric is not None:
            metrics[field] = numeric
    if not metrics:
        raise ValueError("runtime summary has no authoritative numeric actual-state metrics")

    event: dict[str, Any] = {
        **required,
        "event_type": str(summary.get("last_event_type") or "runtime_summary"),
        "created_at": str(summary.get("last_event_at") or summary.get("collected_at") or ""),
        "metrics": metrics,
        "baseline_metrics": summary.get("baseline_metrics") if isinstance(summary.get("baseline_metrics"), dict) else {},
        "thresholds": summary.get("thresholds") if isinstance(summary.get("thresholds"), dict) else {},
        "baseline_ref": str(summary.get("baseline_ref") or ""),
        "current_ref": f"telemetry-runtime-summary:{runtime_id}:{event_id}",
        "telemetry_event_ids": list(
            dict.fromkeys(
                str(value)
                for value in (summary.get("last_event_id"), summary.get("last_heartbeat_event_id"))
                if value
            )
        ),
        "runtime_state": summary.get("state"),
        "health_summary": summary.get("health_summary") if isinstance(summary.get("health_summary"), dict) else {},
        "source_contract": {
            "telemetry_truth_owner": "telemetry-ingest",
            "projection_source": summary.get("projection_source") or "telemetry_ingest",
            "synthetic": False,
        },
    }
    correlation_envelope = summary.get("correlation_envelope")
    if isinstance(correlation_envelope, dict):
        event["correlation_envelope"] = correlation_envelope
    tenant_id = str(
        summary.get("tenant_id")
        or (
            correlation_envelope.get("tenant_id")
            if isinstance(correlation_envelope, dict)
            else ""
        )
        or os.getenv("PANTHEON_TENANT_ID")
        or ""
    ).strip()
    if tenant_id:
        event["tenant_id"] = tenant_id
    return event


def _parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


class ConsumerWorkerState:
    """Fail-closed durable delivery state with a cross-process worker lease."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path else None
        self.pending: dict[str, dict[str, Any]] = {}
        self.dead_letters: dict[str, dict[str, Any]] = {}
        self.completed: dict[str, dict[str, Any]] = {}
        self.last_success_at: str | None = None
        self.last_failure_at: str | None = None
        self.last_failure_error: str | None = None
        self.last_retired_purge: dict[str, Any] | None = None
        self.lease_owner: str | None = None
        self.lease_token: str | None = None
        self.lease_expires_at: str | None = None
        self.load_error: str | None = None
        self._temp_swept = False
        self._held_lease_owner: str | None = None
        self._held_lease_token: str | None = None
        self._held_lease_seconds: float | None = None
        self.reload()
        try:
            self.sweep_stale_temps()
        except OSError:
            pass

    def sweep_stale_temps(self) -> list[Path]:
        """Remove stale temp siblings for this consumer state file under lock."""
        if self.path is None:
            return []
        return sweep_locked_stale_temp_siblings(
            self.path,
            lock_path=self.path.parent / f".{self.path.name}.lock",
            keep_newer=True,
        )

    @contextlib.contextmanager
    def _locked(self):
        if self.path is None:
            yield
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.path.parent / f".{self.path.name}.lock"
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    @staticmethod
    def _parse_document(path: Path, text: str) -> dict[str, Any]:
        def reject_constant(value: str) -> None:
            raise ConsumerStateError(
                f"{path}: non-standard JSON constant {value!r} is not allowed"
            )

        def reject_duplicates(pairs):
            payload: dict[str, Any] = {}
            for key, value in pairs:
                if key in payload:
                    raise ConsumerStateError(
                        f"{path}: duplicate JSON key {key!r} is not allowed"
                    )
                payload[key] = value
            return payload

        try:
            payload = json.loads(
                text,
                parse_constant=reject_constant,
                object_pairs_hook=reject_duplicates,
            )
        except json.JSONDecodeError as exc:
            raise ConsumerStateError(f"{path}: malformed JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise ConsumerStateError(f"{path}: state must be a JSON object")
        if payload.get("version") not in {1, CONSUMER_STATE_VERSION}:
            raise ConsumerStateError(f"{path}: unsupported state version")
        for field in ("pending", "dead_letters", "completed"):
            value = payload.get(field, {})
            if not isinstance(value, dict):
                raise ConsumerStateError(f"{path}: {field} must be an object")
            for identity, record in value.items():
                if not isinstance(record, dict):
                    raise ConsumerStateError(
                        f"{path}: {field}[{identity!r}] must be an object"
                    )
        return payload

    def _apply_document(self, payload: dict[str, Any]) -> None:
        self.pending = dict(payload.get("pending") or {})
        self.dead_letters = dict(payload.get("dead_letters") or {})
        self.completed = dict(payload.get("completed") or {})
        self.last_success_at = payload.get("last_success_at")
        self.last_failure_at = payload.get("last_failure_at")
        self.last_failure_error = payload.get("last_failure_error")
        self.last_retired_purge = payload.get("last_retired_purge")
        self.lease_owner = payload.get("lease_owner")
        self.lease_token = payload.get("lease_token")
        self.lease_expires_at = payload.get("lease_expires_at")

    def _read_document_locked(self) -> dict[str, Any] | None:
        if self.path is None or not self.path.exists():
            return None
        text = self.path.read_text(encoding="utf-8")
        if not text.strip():
            raise ConsumerStateError(f"{self.path}: state file is empty")
        return self._parse_document(self.path, text)

    def _read_locked(self) -> None:
        try:
            payload = self._read_document_locked()
            if payload is not None:
                self._apply_document(payload)
            self.load_error = None
        except (OSError, UnicodeError, TypeError, ValueError, ConsumerStateError) as exc:
            self.load_error = f"{type(exc).__name__}: {exc}"

    def reload(self) -> None:
        with self._locked():
            self._held_lease_owner = None
            self._held_lease_token = None
            self._held_lease_seconds = None
            self._read_locked()

    def _document(self) -> dict[str, Any]:
        return {
            "version": CONSUMER_STATE_VERSION,
            "pending": self.pending,
            "dead_letters": self.dead_letters,
            "completed": self.completed,
            "last_success_at": self.last_success_at,
            "last_failure_at": self.last_failure_at,
            "last_failure_error": self.last_failure_error,
            "last_retired_purge": self.last_retired_purge,
            "lease_owner": self.lease_owner,
            "lease_token": self.lease_token,
            "lease_expires_at": self.lease_expires_at,
            "updated_at": utc_now(),
        }

    def _write_locked(self) -> None:
        if self.path is None:
            return
        temporary_name: str | None = None
        try:
            if not self._temp_swept:
                self._temp_swept = True
                sweep_stale_temp_siblings(self.path, keep_newer=True)
            temporary_name = str(atomic_temp_path(self.path))
            with open(temporary_name, "w", encoding="utf-8") as handle:
                json.dump(
                    self._document(),
                    handle,
                    sort_keys=True,
                    allow_nan=False,
                )
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_name, self.path)
            temporary_name = None
            directory_fd = os.open(str(self.path.parent), os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            if temporary_name:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(temporary_name)

    def save(self) -> None:
        if self.path is None:
            return
        if self.load_error:
            raise ConsumerStateError(
                f"refusing to overwrite unreadable consumer state: {self.load_error}"
            )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._locked():
            try:
                canonical = self._read_document_locked()
            except (
                OSError,
                UnicodeError,
                TypeError,
                ValueError,
                ConsumerStateError,
            ) as exc:
                self.load_error = f"{type(exc).__name__}: {exc}"
                raise ConsumerStateError(self.load_error) from exc
            self._assert_held_lease(canonical)
            canonical_expiry = _parse_timestamp(
                canonical.get("lease_expires_at") if canonical else None
            )
            if canonical_expiry is None or self._held_lease_seconds is None:
                raise ConsumerStateError(
                    "consumer worker lease token has no renewable expiry"
                )
            renewed_expiry = datetime.now(timezone.utc) + timedelta(
                seconds=self._held_lease_seconds
            )
            self.lease_owner = self._held_lease_owner
            self.lease_token = self._held_lease_token
            self.lease_expires_at = max(
                canonical_expiry,
                renewed_expiry,
            ).isoformat().replace("+00:00", "Z")
            self._write_locked()

    def _assert_held_lease(
        self,
        canonical: dict[str, Any] | None,
        *,
        worker_id: str | None = None,
    ) -> None:
        if (
            canonical is None
            or not self._held_lease_owner
            or not self._held_lease_token
            or canonical.get("lease_owner") != self._held_lease_owner
            or canonical.get("lease_token") != self._held_lease_token
            or (
                worker_id is not None
                and worker_id != self._held_lease_owner
            )
        ):
            raise ConsumerStateError(
                "consumer worker lease token changed or was not acquired"
            )

    def acquire_lease(
        self,
        *,
        worker_id: str,
        lease_seconds: float,
        now: datetime,
    ) -> bool:
        if not worker_id.strip():
            raise ValueError("worker_id is required")
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be > 0")
        current = now.astimezone(timezone.utc)
        with self._locked():
            self._read_locked()
            if self.load_error:
                raise ConsumerStateError(self.load_error)
            expiry = _parse_timestamp(self.lease_expires_at)
            if (
                self.lease_owner
                and self.lease_token
                and expiry is not None
                and expiry > current
            ):
                self._held_lease_owner = None
                self._held_lease_token = None
                self._held_lease_seconds = None
                return False
            self.lease_owner = worker_id
            self.lease_token = uuid.uuid4().hex
            self.lease_expires_at = (
                current + timedelta(seconds=lease_seconds)
            ).isoformat().replace("+00:00", "Z")
            self._write_locked()
            self._held_lease_owner = worker_id
            self._held_lease_token = self.lease_token
            self._held_lease_seconds = lease_seconds
            return True

    def release_lease(self, *, worker_id: str) -> None:
        if self.path is None:
            if (
                self._held_lease_owner != worker_id
                or not self._held_lease_token
                or self.lease_token != self._held_lease_token
            ):
                raise ConsumerStateError(
                    "consumer worker lease token changed or was not acquired"
                )
            self.lease_owner = None
            self.lease_token = None
            self.lease_expires_at = None
            self._held_lease_owner = None
            self._held_lease_token = None
            self._held_lease_seconds = None
            return
        with self._locked():
            try:
                canonical = self._read_document_locked()
            except (
                OSError,
                UnicodeError,
                TypeError,
                ValueError,
                ConsumerStateError,
            ) as exc:
                self.load_error = f"{type(exc).__name__}: {exc}"
                raise ConsumerStateError(self.load_error) from exc
            self._assert_held_lease(canonical, worker_id=worker_id)
            self._apply_document(canonical)
            self.lease_owner = None
            self.lease_token = None
            self.lease_expires_at = None
            self._write_locked()
            self._held_lease_owner = None
            self._held_lease_token = None
            self._held_lease_seconds = None

    @staticmethod
    def event_key(event: dict[str, Any]) -> str:
        event_id = str(event["event_id"])
        envelope = event.get("correlation_envelope")
        tenant_id = str(
            event.get("tenant_id")
            or (
                envelope.get("tenant_id")
                if isinstance(envelope, dict)
                else ""
            )
            or ""
        ).strip()
        if tenant_id:
            digest = hashlib.sha256(
                f"{tenant_id}\0{event_id}".encode("utf-8")
            ).hexdigest()
            return f"tenant-event-{digest}"
        return event_id

    def enqueue(self, event: dict[str, Any], *, observed_at: str) -> bool:
        key = self.event_key(event)
        if key in self.completed or key in self.pending or key in self.dead_letters:
            return False
        self.pending[key] = {
            "event": event,
            "attempt_count": 0,
            "first_seen_at": observed_at,
            "last_attempt_at": None,
            "last_error": None,
        }
        return True

    def replay_dead_letters(self) -> int:
        replayed = 0
        for key, record in list(self.dead_letters.items()):
            restored = dict(record)
            restored["attempt_count"] = 0
            restored["last_error"] = None
            self.pending[key] = restored
            del self.dead_letters[key]
            replayed += 1
        return replayed

    def trim_completed(self, *, protected: Iterable[str] = ()) -> None:
        """Keep the newest completions by completed_at; never evict protected keys."""
        if len(self.completed) <= COMPLETED_RETENTION:
            return
        protected_keys = set(protected)
        floor = datetime.min.replace(tzinfo=timezone.utc)
        ordered = sorted(
            self.completed.items(),
            key=lambda item: _parse_timestamp(item[1].get("completed_at")) or floor,
        )
        excess = len(ordered) - COMPLETED_RETENTION
        evict: set[str] = set()
        for key, _ in ordered:
            if len(evict) >= excess:
                break
            if key not in protected_keys:
                evict.add(key)
        self.completed = {k: v for k, v in ordered if k not in evict}

    def oldest_backlog_lag_seconds(self, *, now: datetime) -> float:
        timestamps = [
            parsed
            for record in [*self.pending.values(), *self.dead_letters.values()]
            if (parsed := _parse_timestamp(record.get("first_seen_at"))) is not None
        ]
        if not timestamps:
            return 0.0
        return max(0.0, (now - min(timestamps)).total_seconds())


def _binding_retired(binding: dict[str, Any] | None, observed_at: str | None) -> bool:
    """Same rule as the scheduler: retired, and the event is not before retired_at."""
    if not binding:
        return False
    retired_at = _parse_timestamp(binding.get("retired_at"))
    if retired_at is None:
        return str(binding.get("status") or "").strip().lower() == "retired"
    observed = _parse_timestamp(observed_at)
    return observed is None or observed > retired_at


def _binding_status_retired(binding: dict[str, Any] | None) -> bool:
    """Authoritative retirement status, independent of any event time (record cleanup)."""
    return bool(binding) and str(binding.get("status") or "").strip().lower() == "retired"


def _lookup_runtime_binding(binding_id: str, *, timeout_seconds: float = 5.0) -> dict[str, Any] | None:
    """Read one RuntimeBinding from runtime-manager; None when it is not configured."""
    if not os.getenv("PANTHEON_RUNTIME_MANAGER_URL", "").strip():
        return None
    if RuntimeManagerClient is None:
        raise RuntimeError("runtime_manager_client is not importable")
    try:
        binding = RuntimeManagerClient(
            require_remote=True, timeout_seconds=max(1, int(timeout_seconds))
        ).get(binding_id)
    except Exception as exc:  # noqa: BLE001 - lifecycle lookup is best-effort
        raise RuntimeError(f"runtime-manager lookup failed: {exc}") from exc
    return dict(binding) if isinstance(binding, dict) else None


def _transient_backoff_seconds(cycles: int, base: float, cap: float) -> float:
    return min(cap, base * (2 ** max(0, cycles - 1)))


def run_runtime_summary_consumer_once(
    *,
    service_url: str,
    telemetry_url: str,
    state: ConsumerWorkerState,
    max_attempts: int = 3,
    retry_backoff_seconds: float = 0.0,
    replay_dead_letters: bool = False,
    worker_id: str = "reconciliation-consumer",
    lease_seconds: float = 120.0,
    tick_budget_seconds: float = 120.0,
    sleep_fn: Callable[[float], None] = time.sleep,
    now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    transient_backoff_base_seconds: float = 30.0,
    transient_backoff_cap_seconds: float = 900.0,
    transient_max_age_seconds: float = 86400.0,
) -> dict[str, Any]:
    """Fetch real summaries, durably deliver them, and expose controller truth."""
    if max_attempts < 1:
        raise ValueError("max_attempts must be >= 1")
    if lease_seconds <= 0:
        raise ValueError("lease_seconds must be > 0")
    now = now_fn().astimezone(timezone.utc)
    observed_at = now.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    try:
        acquired = state.acquire_lease(
            worker_id=worker_id,
            lease_seconds=lease_seconds,
            now=now,
        )
    except ConsumerStateError as exc:
        return {
            "status": "failure",
            "controller_status": "unhealthy",
            "summary_count": 0,
            "pending_count": len(state.pending),
            "dead_letter_count": len(state.dead_letters),
            "backlog_count": len(state.pending) + len(state.dead_letters),
            "source_error": f"consumer state unavailable: {exc}",
            "worker_id": worker_id,
            "lease_status": "state_error",
        }
    if not acquired:
        return {
            "status": "deferred",
            "controller_status": "degraded",
            "summary_count": 0,
            "pending_count": len(state.pending),
            "dead_letter_count": len(state.dead_letters),
            "backlog_count": len(state.pending) + len(state.dead_letters),
            "source_error": None,
            "worker_id": worker_id,
            "lease_status": "lease_active",
            "lease_owner": state.lease_owner,
            "lease_expires_at": state.lease_expires_at,
        }
    replayed_count = state.replay_dead_letters() if replay_dead_letters else 0
    # Stop starting attempts once the budget is spent so a slow downstream cannot
    # outlast the health max age; leftover events stay pending for the next tick.
    tick_deadline = time.monotonic() + tick_budget_seconds
    binding_cache: dict[str, dict[str, Any] | None] = {}
    binding_lookup_failed = False

    def lookup_binding(binding_id: str) -> tuple[dict[str, Any] | None, bool]:
        """One runtime-manager read per binding per pass; (binding, usable)."""
        nonlocal binding_lookup_failed
        if binding_id in binding_cache:
            return binding_cache[binding_id], True
        if binding_lookup_failed or time.monotonic() >= tick_deadline:
            return None, False
        try:
            binding = _lookup_runtime_binding(binding_id)
        except RuntimeError:
            binding_lookup_failed = True  # stop further lookups this pass; fail open
            logger.warning("runtime-manager binding lookup failed", exc_info=True)
            return None, False
        binding_cache[binding_id] = binding
        return binding, True

    purged_retired: list[dict[str, Any]] = []
    for bucket_name, bucket in (("dead_letter", state.dead_letters), ("pending", state.pending)):
        for key, record in list(bucket.items()):
            event = record.get("event") if isinstance(record, dict) else None
            binding_id = str((event or {}).get("binding_id") or "").strip()
            if not binding_id:
                continue
            binding, usable = lookup_binding(binding_id)
            if usable and _binding_status_retired(binding):
                del bucket[key]
                purged_retired.append(
                    {"binding_id": binding_id, "event_id": event.get("event_id"), "from": bucket_name}
                )
    if purged_retired:
        state.last_retired_purge = {
            "at": observed_at,
            "count": len(purged_retired),
            "binding_ids": sorted({item["binding_id"] for item in purged_retired}),
        }
        state.save()
        logger.info("purged %d retired-binding record(s)", len(purged_retired))
    invalid_summaries: list[dict[str, Any]] = []
    source_error: str | None = None
    summaries: list[dict[str, Any]] = []
    try:
        summaries = fetch_runtime_summaries(telemetry_url)
    except RuntimeError as exc:  # TelemetryError subclasses RuntimeError
        source_error = str(exc)
        state.last_failure_at = observed_at
        state.last_failure_error = source_error

    enqueued_count = 0
    source_lags: list[float] = []
    ineligible_summaries: list[dict[str, Any]] = []
    current_keys: set[str] = set()
    for index, summary in enumerate(summaries):
        try:
            event = runtime_summary_to_event(summary)
        except SummaryNotEligible as exc:
            ineligible_summaries.append({"index": index, "reason": "missing_lifecycle_identity", "detail": str(exc)})
            continue
        except ValueError as exc:
            invalid_summaries.append({"index": index, "detail": str(exc)})
            continue
        summary_state = str(summary.get("state") or "").strip().lower()
        if summary_state not in _ACTIVE_SUMMARY_STATES and event.get("binding_id"):
            binding, usable = lookup_binding(event["binding_id"])
            if usable and _binding_retired(binding, event.get("created_at")):
                ineligible_summaries.append(
                    {"index": index, "reason": "binding_retired", "binding_id": event["binding_id"]}
                )
                continue
        current_keys.add(state.event_key(event))
        event_at = _parse_timestamp(event.get("created_at"))
        if event_at is not None:
            source_lags.append(max(0.0, (now - event_at).total_seconds()))
        if state.enqueue(event, observed_at=observed_at):
            enqueued_count += 1
    state.save()

    delivered_count = 0
    delivery_errors: list[dict[str, Any]] = []
    drift_report_count = 0
    incident_case_count = 0
    terminal_incident_ids: list[str] = []
    transient_failure_count = 0
    for key, record in list(state.pending.items()):
        retry_at = _parse_timestamp(record.get("next_attempt_at"))
        if retry_at is not None and retry_at > now:
            continue
        transient_error = False
        while int(record.get("attempt_count") or 0) < max_attempts:
            if time.monotonic() >= tick_deadline:
                break
            record["attempt_count"] = int(record.get("attempt_count") or 0) + 1
            record["last_attempt_at"] = observed_at
            state.save()
            post_started = time.monotonic()
            try:
                response = post_events(service_url, [record["event"]])
            except RuntimeError as exc:
                logger.warning("consume post failed after %.2fs", time.monotonic() - post_started)
                record["last_error"] = str(exc)
                transient_error = isinstance(exc, TransientDeliveryError)
                if int(record["attempt_count"]) < max_attempts and retry_backoff_seconds > 0:
                    sleep_fn(retry_backoff_seconds)
                continue
            logger.info("consume post ok in %.2fs", time.monotonic() - post_started)
            delivered_count += 1
            drift_report_count += int(response.get("drift_report_count") or 0)
            incident_case_count += int(response.get("incident_case_count") or 0)
            event_terminal_incident_ids = _terminal_incident_ids(response)
            for incident_id in event_terminal_incident_ids:
                if incident_id not in terminal_incident_ids:
                    terminal_incident_ids.append(incident_id)
            state.completed[key] = {
                "completed_at": observed_at,
                "attempt_count": record["attempt_count"],
                "tenant_id": record["event"].get("tenant_id"),
                "event_id": record["event"].get("event_id"),
                "terminal_incident_ids": event_terminal_incident_ids,
            }
            del state.pending[key]
            state.save()
            break
        if key in state.pending and int(record.get("attempt_count") or 0) >= max_attempts:
            first_seen = _parse_timestamp(record.get("first_seen_at")) or now
            if transient_error and (now - first_seen).total_seconds() < transient_max_age_seconds:
                # Transient (DNS/timeout/deploy recreate): keep pending and retry on a later pass.
                cycles = int(record.get("transient_cycles") or 0) + 1
                record["transient_cycles"] = cycles
                record["attempt_count"] = 0
                record["next_attempt_at"] = (
                    (now + timedelta(seconds=_transient_backoff_seconds(
                        cycles, transient_backoff_base_seconds, transient_backoff_cap_seconds
                    )))
                    .replace(microsecond=0)
                    .isoformat()
                    .replace("+00:00", "Z")
                )
                transient_failure_count += 1
                state.save()
                continue
            state.dead_letters[key] = dict(record)
            del state.pending[key]
            delivery_errors.append(
                {
                    "event_id": record["event"].get("event_id"),
                    "tenant_id": record["event"].get("tenant_id"),
                    "detail": record.get("last_error"),
                }
            )
            state.save()

    state.trim_completed(protected=current_keys)

    new_failure = bool(
        source_error or invalid_summaries or delivery_errors or transient_failure_count
    )
    nothing_to_deliver = bool(summaries) and not state.pending
    if not new_failure and (delivered_count or nothing_to_deliver):
        # Older dead letters stay listed (operator decision) but are not a new failure.
        state.last_success_at = observed_at
        state.last_failure_error = None
    elif new_failure:
        state.last_failure_at = observed_at
        state.last_failure_error = source_error or str(
            invalid_summaries[0]
            if invalid_summaries
            else delivery_errors[0] if delivery_errors else f"{transient_failure_count} transient delivery failure(s)"
        )
    state.save()

    if source_error:
        status = "failure"
    elif not summaries:
        status = "degraded"
    elif invalid_summaries or state.dead_letters or delivery_errors:
        status = "degraded"
    else:
        status = "ok"
    backlog_count = len(state.pending) + len(state.dead_letters)
    result = {
        "status": status,
        "source": "telemetry_runtime_summaries",
        "summary_count": len(summaries),
        "invalid_summary_count": len(invalid_summaries),
        "invalid_summaries": invalid_summaries,
        "ineligible_summary_count": len(ineligible_summaries),
        "ineligible_summaries": ineligible_summaries,
        "transient_failure_count": transient_failure_count,
        "enqueued_event_count": enqueued_count,
        "delivered_event_count": delivered_count,
        "drift_report_count": drift_report_count,
        "incident_case_count": incident_case_count,
        "terminal_incident_ids": terminal_incident_ids,
        "terminal_incident_id": (
            terminal_incident_ids[0] if len(terminal_incident_ids) == 1 else None
        ),
        "pending_count": len(state.pending),
        "dead_letter_count": len(state.dead_letters),
        "backlog_count": backlog_count,
        "oldest_backlog_lag_seconds": state.oldest_backlog_lag_seconds(now=now),
        "max_source_lag_seconds": max(source_lags) if source_lags else None,
        "replayed_dead_letter_count": replayed_count,
        "retired_purged_count": len(purged_retired),
        "retired_purged_binding_ids": sorted({item["binding_id"] for item in purged_retired}),
        "retired_purged": purged_retired,
        "source_error": source_error,
        "delivery_errors": delivery_errors,
        "last_success_at": state.last_success_at,
        "last_failure_at": state.last_failure_at,
        "controller_status": "healthy" if status == "ok" and backlog_count == 0 else status,
        "worker_id": worker_id,
        "lease_status": "acquired",
    }
    state.release_lease(worker_id=worker_id)
    result["lease_status"] = "released"
    return result


def _input_paths_from_env() -> list[str]:
    raw = os.getenv("RECONCILIATION_DRIFT_CONSUMER_INPUT") or os.getenv("RECONCILIATION_DRIFT_CONSUMER_FIXTURE")
    if not raw:
        return []
    return [item for item in raw.split(os.pathsep) if item]


def run_consumer_once(*, service_url: str, input_paths: Iterable[str]) -> dict[str, Any]:
    events: list[dict[str, Any]] = []
    for path in input_paths:
        events.extend(load_telemetry_events_from_path(path))
    if not events:
        return {"status": "no_events", "consumed_event_count": 0, "drift_report_count": 0}
    return post_events(service_url, events)


def healthcheck() -> int:
    try:
        interval_seconds = float(
            os.getenv("RECONCILIATION_DRIFT_CONSUMER_INTERVAL_SECONDS", "60")
        )
        max_age_seconds = float(
            os.getenv(
                "RECONCILIATION_DRIFT_CONSUMER_HEALTH_MAX_AGE_SECONDS",
                "300",
            )
        )
    except ValueError:
        return 1
    return check_worker_health(
        health_file=os.getenv(
            "RECONCILIATION_DRIFT_CONSUMER_HEALTH_FILE",
            "",
        ),
        interval_seconds=interval_seconds,
        max_age_seconds=max_age_seconds,
        worker_name=_WORKER_NAME,
    )


def _health_failure_reason(result: dict[str, Any]) -> str | None:
    source_error = result.get("source_error")
    if source_error:
        return str(source_error)
    errors = result.get("errors") or result.get("delivery_errors")
    if isinstance(errors, list) and errors:
        first = errors[0]
        if isinstance(first, dict):
            return str(first.get("detail") or first)
        return str(first)
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Consume authoritative runtime telemetry into reconciliation-drift.")
    parser.add_argument(
        "--service-url",
        default=os.getenv("RECONCILIATION_DRIFT_URL", "http://reconciliation-drift-svc:8102"),
    )
    parser.add_argument("--input", action="append", dest="inputs", default=None)
    parser.add_argument(
        "--telemetry-url",
        default=os.getenv("PANTHEON_TELEMETRY_API_URL", "http://telemetry:8083"),
    )
    parser.add_argument(
        "--state-path",
        default=os.getenv(
            "RECONCILIATION_DRIFT_CONSUMER_WORKER_STATE_PATH",
            "/data/reconciliation-drift/consumer-worker-state.json",
        ),
    )
    parser.add_argument(
        "--interval-seconds",
        type=float,
        default=float(os.getenv("RECONCILIATION_DRIFT_CONSUMER_INTERVAL_SECONDS", "60")),
    )
    parser.add_argument(
        "--max-ticks",
        type=int,
        default=int(os.getenv("RECONCILIATION_DRIFT_CONSUMER_MAX_TICKS", "1")),
    )
    args = parser.parse_args(argv)

    health_file = os.getenv("RECONCILIATION_DRIFT_CONSUMER_HEALTH_FILE", "")
    health: dict[str, Any] = {
        "worker_name": _WORKER_NAME,
        "status": "starting",
        "ticks": 0,
        "last_tick_at": None,
        "last_success_at": None,
        "last_failure_at": None,
        "last_failure_reason": None,
        "controller_status": "starting",
        "pid": os.getpid(),
    }
    write_health(health_file, health)

    inputs = args.inputs or _input_paths_from_env()
    state = ConsumerWorkerState(args.state_path or None)
    max_attempts = int(os.getenv("RECONCILIATION_DRIFT_CONSUMER_MAX_ATTEMPTS", "3"))
    retry_backoff_seconds = float(os.getenv("RECONCILIATION_DRIFT_CONSUMER_RETRY_BACKOFF_SECONDS", "1"))
    replay_dead_letters = os.getenv("RECONCILIATION_DRIFT_CONSUMER_REPLAY_DLQ", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    worker_id = os.getenv(
        "RECONCILIATION_DRIFT_CONSUMER_WORKER_ID",
        f"{os.getenv('HOSTNAME', 'consumer')}:{os.getpid()}",
    ).strip()
    lease_seconds = float(
        os.getenv("RECONCILIATION_DRIFT_CONSUMER_LEASE_SECONDS", "120")
    )
    tenant_id = (
        os.getenv("PANTHEON_TENANT_ID")
        or os.getenv("RECONCILIATION_DRIFT_DEFAULT_TENANT_ID")
        or "default"
    ).strip()
    tick = 0
    while args.max_ticks <= 0 or tick < args.max_ticks:
        try:
            if inputs:
                result = run_consumer_once(
                    service_url=args.service_url,
                    input_paths=inputs,
                )
                result["source"] = "explicit_fixture_input"
            else:
                result = run_runtime_summary_consumer_once(
                    service_url=args.service_url,
                    telemetry_url=args.telemetry_url,
                    state=state,
                    max_attempts=max_attempts,
                    retry_backoff_seconds=retry_backoff_seconds,
                    replay_dead_letters=replay_dead_letters,
                    worker_id=worker_id,
                    lease_seconds=lease_seconds,
                )
        except Exception as exc:
            failed_at = utc_now()
            health.update(
                {
                    "status": "error",
                    "ticks": tick,
                    "last_tick_at": failed_at,
                    "last_failure_at": failed_at,
                    "last_failure_reason": str(exc),
                    "controller_status": "unhealthy",
                }
            )
            write_health(health_file, health)
            raise

        tick += 1
        tick_at = utc_now()
        controller_status = str(
            result.get("controller_status")
            or (
                "healthy"
                if result.get("status") in {"ok", "no_events"}
                else result.get("status")
                or "unknown"
            )
        )
        failure_reason = _health_failure_reason(result)
        health.update(
            {
                "status": "ok",
                "ticks": tick,
                "last_tick_at": tick_at,
                "controller_status": controller_status,
            }
        )
        if controller_status == "healthy":
            health["last_success_at"] = tick_at
            health["last_failure_reason"] = None
        else:
            health["last_failure_at"] = tick_at
            health["last_failure_reason"] = failure_reason
        write_health(health_file, health)
        print(json.dumps(result, sort_keys=True))
        if args.max_ticks == 1:
            break
        time.sleep(args.interval_seconds)
    return 0


if __name__ == "__main__":
    if sys.argv[1:] == ["healthcheck"]:
        raise SystemExit(healthcheck())
    raise SystemExit(main())
