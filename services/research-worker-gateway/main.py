from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import hmac
import json
import os
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from services.foundation.health import register_fastapi_health_routes
from services.foundation.persistence_posture import require_persistence_posture

_SERVICE_DIR = str(Path(__file__).resolve().parent)
if _SERVICE_DIR not in sys.path:
    sys.path.insert(0, _SERVICE_DIR)

from mcp_facade import (  # noqa: E402
    DEFERRED_WORKER_TOOL_MAP,
    MCP_PROTOCOL_VERSION,
    MCP_SERVER_ID,
    MCP_SERVER_VERSION,
    QUANT_DIAGNOSTICS_SCHEMA_DIGEST,
    STATSMODELS_ACTIVATION_EVIDENCE_REF,
    TOOL_QUANT_DIAGNOSTICS,
    TOOL_QUANT_DIAGNOSTICS_VERSION,
    HostInvocationContext,
    McpFacadeRefusal,
    ResearchWorkerMcpFacade,
    validate_diagnostics_arguments,
)
from sandbox import (  # noqa: E402
    DEFAULT_ABS_TOL,
    DEFAULT_REL_TOL,
    SandboxLimits,
    SandboxUnavailableError,
    execute_isolated_worker,
    probe_sandbox_isolation,
)
from store import ResearchWorkerGatewayStore, build_research_worker_gateway_store  # noqa: E402


SAFE_WORKERS = {"stub", "handoff_only", "manual"}
PRODUCTION_WORKERS = {"qlib", "finrl", "rllib", "ray_tune", "vectorbt", "statsmodels", "quantlib", "trl", "rl", "wandb", "openclaw"}
SAFE_DISPATCH_MODES = {"stub", "handoff_only", "manual"}
PRODUCTION_MODES = {"production", "paper", "canary", "live"}
ACTIVE_STATUSES = {"queued", "running", "cancel_requested"}
TERMINAL_STATUSES = {"completed", "failed", "canceled", "rejected"}
FAIL_CLOSED_SCOPE = "capability_metadata_read_only"
OFFLINE_DISPATCH_ENABLED_SCOPE = "offline_worker_dispatch_enabled"

WORKER_REGISTRY: Dict[str, Dict[str, Any]] = {
    "stub": {
        "status": "available",
        "purpose": "safe lifecycle replay and dispatch contract validation",
        "dispatch_modes": sorted(SAFE_DISPATCH_MODES),
    },
    "handoff_only": {
        "status": "available",
        "purpose": "record-only handoff validation without worker execution",
        "dispatch_modes": ["handoff_only"],
    },
    "manual": {
        "status": "available",
        "purpose": "operator-recorded research worker handoff",
        "dispatch_modes": ["manual"],
    },
    "qlib": {
        "status": "deferred",
        "entrypoint": "services/research/qlib/worker.py",
        "activation_gate": "PANTHEON_QLIB_ACTIVATION_READY_ENABLED",
        "gate_state": "fail_closed",
        "allowed_scope": FAIL_CLOSED_SCOPE,
        "preflight": "services/research/qlib/preflight.py",
    },
    "finrl": {
        "status": "deferred",
        "entrypoint": "services/research/finrl/worker.py",
        "activation_gate": "PANTHEON_FINRL_PREP_ENABLED",
        "gate_state": "fail_closed",
        "allowed_scope": FAIL_CLOSED_SCOPE,
    },
    "rllib": {
        "status": "deferred",
        "entrypoint": "services/research/rllib/worker.py",
        "activation_gate": "PANTHEON_RLLIB_PREP_ENABLED",
        "gate_state": "fail_closed",
        "allowed_scope": FAIL_CLOSED_SCOPE,
    },
    "ray_tune": {
        "status": "deferred",
        "entrypoint": "services/research/rllib/ray_tune_worker.py",
        "activation_gate": "PANTHEON_RAYTUNE_PREP_ENABLED",
        "gate_state": "fail_closed",
        "allowed_scope": FAIL_CLOSED_SCOPE,
    },
    "vectorbt": {
        "status": "deferred",
        "entrypoint": "services/research/vectorbt/worker.py",
        "activation_gate": "services/research/vectorbt/ACTIVATION_CRITERIA.md",
    },
    "statsmodels": {
        "status": "deferred",
        "entrypoint": "services/research/statsmodels/worker.py",
        "activation_gate": "services/research/statsmodels/ACTIVATION_CRITERIA.md",
    },
    "quantlib": {
        "status": "deferred",
        "entrypoint": "services/research/quantlib/worker.py",
        "activation_gate": "services/research/quantlib/ACTIVATION_CRITERIA.md",
    },
    "openclaw": {
        "status": "deferred",
        "purpose": "OpenClaw agent runtime substrate (consultation / teaching / workflow)",
        "activation_gate": "OPENCLAW_PRODUCTION_BROKER_ENABLED",
        "gate_state": "fail_closed",
        "allowed_scope": FAIL_CLOSED_SCOPE,
        "note": (
            "OpenClaw is an agent runtime substrate, not a direct research worker. "
            "Dispatch through this gateway is deferred; capability metadata is readable "
            "in fail-closed mode via services/openclaw-gateway-adapter."
        ),
    },
    "trl": {
        "status": "deferred",
        "entrypoint": "services/learning/trl/worker.py",
        "activation_gate": "PANTHEON_TRL_ACTIVATION_READY_ENABLED",
        "gate_state": "fail_closed",
        "allowed_scope": FAIL_CLOSED_SCOPE,
        "preflight": "services/learning/trl/preflight.py",
    },
    "wandb": {
        "status": "deferred",
        "purpose": "optional experiment registry backend",
        "activation_gate": "services/registry/experiments/WANDB_ACTIVATION.md",
        "online_sync_gate": "PANTHEON_WANDB_ONLINE_SYNC_ENABLED",
        "gate_state": "fail_closed",
        "allowed_scope": FAIL_CLOSED_SCOPE,
        "note": (
            "SDK-backed W&B online sync is a registry experiment-backend path only. "
            "This gateway does not dispatch W&B workers and exposes no broker/order/capital route."
        ),
    },
}


OFFLINE_WORKERS: set[str] = {w for w, meta in WORKER_REGISTRY.items() if "entrypoint" in meta}


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _data_dir() -> str:
    return os.getenv("RESEARCH_WORKER_GATEWAY_DATA_DIR", "/tmp/pantheon/research-worker-gateway")


def _max_active_jobs() -> int:
    return int(os.getenv("RESEARCH_WORKER_GATEWAY_MAX_ACTIVE_JOBS", "4"))


def _production_adapters_allowed() -> bool:
    return os.getenv("RESEARCH_WORKER_GATEWAY_ENABLE_PRODUCTION_ADAPTERS", "false").lower() == "true"


def _offline_gate_enabled() -> bool:
    return os.getenv("PANTHEON_OFFLINE_GATE_ENABLED", "false").lower() == "true"


def _orchestrator_url() -> str:
    return os.getenv("RESEARCH_ORCHESTRATOR_URL", "http://research-orchestrator-svc:8101")


def _repo_root() -> str:
    return os.getenv("PANTHEON_REPO_ROOT", str(Path(__file__).resolve().parents[2]))


def _statsmodels_mcp_enabled() -> bool:
    return os.getenv("RESEARCH_WORKER_GATEWAY_STATSMODELS_MCP_ENABLED", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _statsmodels_real_backend_enabled() -> bool:
    return os.getenv("PANTHEON_STATSMODELS_BACKEND", "").strip().lower() == "real"


def _mcp_auth_token() -> str:
    return (os.getenv("RESEARCH_WORKER_GATEWAY_AUTH_TOKEN") or "").strip()


def _sandbox_limits() -> SandboxLimits:
    def _env_int(name: str, default: int) -> int:
        try:
            return int(os.getenv(name, "") or default)
        except ValueError:
            return default

    def _env_float(name: str, default: float) -> float:
        try:
            return float(os.getenv(name, "") or default)
        except ValueError:
            return default

    return SandboxLimits(
        cpu_seconds=_env_int("RESEARCH_WORKER_GATEWAY_SANDBOX_CPU_SECONDS", 30),
        wall_timeout_seconds=_env_float("RESEARCH_WORKER_GATEWAY_SANDBOX_TIMEOUT_SECONDS", 30.0),
        memory_mb=_env_int("RESEARCH_WORKER_GATEWAY_SANDBOX_MEMORY_MB", 2048),
        max_file_bytes=_env_int("RESEARCH_WORKER_GATEWAY_SANDBOX_MAX_FILE_BYTES", 10 * 1024 * 1024),
        max_output_bytes=_env_int("RESEARCH_WORKER_GATEWAY_SANDBOX_MAX_OUTPUT_BYTES", 262_144),
        max_child_processes=_env_int("RESEARCH_WORKER_GATEWAY_SANDBOX_MAX_CHILD_PROCESSES", 32),
        max_open_files=_env_int("RESEARCH_WORKER_GATEWAY_SANDBOX_MAX_OPEN_FILES", 256),
    ).bounded()


def _statsmodels_mcp_readiness() -> Dict[str, Any]:
    isolation = probe_sandbox_isolation()
    mcp_enabled = _statsmodels_mcp_enabled()
    real_backend = _statsmodels_real_backend_enabled()
    if not mcp_enabled:
        return {
            "statsmodels_invocable": False,
            "statsmodels_mcp_enabled": False,
            "statsmodels_real_backend_enabled": real_backend,
            "isolation": isolation.to_dict(),
            "reason": "research_worker_connector_disabled",
            "detail": "RESEARCH_WORKER_GATEWAY_STATSMODELS_MCP_ENABLED is false (fail-closed default).",
        }
    if not real_backend:
        return {
            "statsmodels_invocable": False,
            "statsmodels_mcp_enabled": True,
            "statsmodels_real_backend_enabled": False,
            "isolation": isolation.to_dict(),
            "reason": "activation_deferred",
            "detail": "PANTHEON_STATSMODELS_BACKEND=real is required; stub fallback is forbidden.",
        }
    if not isolation.available:
        return {
            "statsmodels_invocable": False,
            "statsmodels_mcp_enabled": True,
            "statsmodels_real_backend_enabled": True,
            "isolation": isolation.to_dict(),
            "reason": "sandbox_isolation_unavailable",
            "detail": f"OS sandbox isolation is unavailable: {isolation.reason}",
        }
    return {
        "statsmodels_invocable": True,
        "statsmodels_mcp_enabled": True,
        "statsmodels_real_backend_enabled": True,
        "isolation": isolation.to_dict(),
        "reason": "ok",
        "detail": "statsmodels isolated MCP tool is ready.",
    }


def _tenant_tokens() -> Dict[str, str]:
    """Optional per-tenant bearer tokens: ``{"<tenant_id>": "<token>"}`` (JSON env)."""
    raw = (os.getenv("RESEARCH_WORKER_GATEWAY_TENANT_TOKENS") or "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {str(k).strip(): str(v).strip() for k, v in parsed.items() if str(k).strip() and str(v).strip()}


def _verify_internal_auth(authorization: Optional[str]) -> Optional[str]:
    """Fail-closed bearer auth. Returns the tenant bound to the token claim, if any.

    An unset service token is a misconfiguration, never an open door. A tenant-bound token
    pins the caller's tenant; the spoofable tenant header is only honoured for the
    service-wide internal token.
    """
    expected = _mcp_auth_token()
    tenant_tokens = _tenant_tokens()
    if not expected and not tenant_tokens:
        raise HTTPException(status_code=503, detail="internal_auth_not_configured")
    raw = str(authorization or "").strip()
    if not raw.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="missing_bearer_token")
    supplied = raw[7:].strip()
    for tenant, token in tenant_tokens.items():
        if hmac.compare_digest(supplied, token):
            return tenant
    if expected and hmac.compare_digest(supplied, expected):
        return None
    raise HTTPException(status_code=403, detail="invalid_bearer_token")


def _caller_tenant(bound_tenant: Optional[str], header_tenant: Optional[str]) -> str:
    header = str(header_tenant or "").strip()
    if bound_tenant:
        if header and header != bound_tenant:
            raise HTTPException(status_code=403, detail="tenant_isolation_denied")
        return bound_tenant
    return header


def _sha256_canonical(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


DATA_DIR = _data_dir()
MAX_ACTIVE_JOBS = _max_active_jobs()
PRODUCTION_ADAPTERS_ALLOWED = _production_adapters_allowed()
OFFLINE_GATE_ENABLED = _offline_gate_enabled()
ORCHESTRATOR_URL = _orchestrator_url()
STORE_BACKEND = os.getenv("RESEARCH_WORKER_GATEWAY_EVENT_STORE_BACKEND", "jsonl").strip().lower() or "jsonl"
PERSISTENCE_POSTURE = require_persistence_posture("research-worker-gateway")


def _execute_worker(entrypoint: str, parameters: Dict[str, Any]) -> Dict[str, Any]:
    """Execute a declared worker entrypoint as a subprocess when the offline gate is open."""
    entrypoint_abs = os.path.join(_repo_root(), entrypoint)
    # Minimal env: never hand the gateway's secrets (auth tokens, DB URLs) to a worker subprocess.
    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "PYTHONPATH", "TMPDIR") if k in os.environ}
    env.update({str(k): str(v) for k, v in parameters.items() if isinstance(v, (str, int, float, bool))})
    timeout = int(os.getenv("PANTHEON_OFFLINE_WORKER_TIMEOUT", "300"))
    try:
        result = subprocess.run(
            [sys.executable, entrypoint_abs],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
        return {"stdout": result.stdout, "stderr": result.stderr, "exit_code": result.returncode}
    except subprocess.TimeoutExpired:
        return {"stdout": "", "stderr": f"Worker entrypoint timed out after {timeout}s", "exit_code": -1}
    except Exception as exc:
        return {"stdout": "", "stderr": str(exc), "exit_code": -2}


def _next_id(prefix: str, timestamp: str, existing: set[str]) -> str:
    date_prefix = timestamp[:10].replace("-", "")
    index = len(existing) + 1
    candidate = f"{prefix}-{date_prefix}-{index:03d}"
    while candidate in existing:
        index += 1
        candidate = f"{prefix}-{date_prefix}-{index:03d}"
    return candidate


def _event(timestamp: str, event_type: str, summary: str, actor: str, job_id: str | None, events: List[Dict[str, Any]]) -> Dict[str, Any]:
    sequence_number = len(events) + 1
    return {
        "event_id": _next_id("wgevt", timestamp, {str(event.get("event_id") or "") for event in events}),
        "event_type": event_type,
        "summary": summary,
        "actor": actor,
        "job_id": job_id,
        "emitted_at": timestamp,
        "sequence_number": sequence_number,
    }


def _idempotent_match(
    records: List[Dict[str, Any]],
    key: str | None,
    *,
    tenant_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    if not key:
        return None
    for record in records:
        if record.get("idempotency_key") != key:
            continue
        rec_tenant = str(record.get("tenant_id") or "").strip()
        if tenant_id is None:
            if not rec_tenant:
                return record
        elif rec_tenant == tenant_id:
            return record
    return None


def _flatten_request_text(body: "DispatchJobBody") -> str:
    parts = [body.worker, body.requested_mode, body.dispatch_mode, body.objective]
    parts.extend(str(ref.get("type") or "") for ref in body.input_refs)
    parts.extend(str(ref.get("id") or "") for ref in body.input_refs)
    parts.extend(str(key) for key in body.parameters.keys())
    parts.extend(str(value) for value in body.parameters.values())
    return " ".join(parts).lower()


def _rejection_for(body: "DispatchJobBody", worker: str, requested_mode: str, dispatch_mode: str, timestamp: str) -> Optional[Dict[str, Any]]:
    request_text = _flatten_request_text(body)
    # Absolute safety boundaries — always blocked regardless of gate state.
    if "ep5" in request_text or "production_training" in request_text or "production-learning" in request_text:
        return {
            "reason": "learning_activation_disabled",
            "detail": "EP5 and production learning activation are outside the research worker gateway boundary.",
            "rejected_at": timestamp,
            "rejected_by": "research-worker-gateway",
        }
    if any(token in request_text for token in ("lean", "signalstore", "signal_store", "live_trading", "execution-plane")):
        return {
            "reason": "execution_path_disabled",
            "detail": "LEAN, SignalStore, and live execution paths are disabled for research worker gateway jobs.",
            "rejected_at": timestamp,
            "rejected_by": "research-worker-gateway",
        }
    if any(token in request_text for token in ("registry_write", "direct_registry_write", "promote_to_registry")):
        return {
            "reason": "registry_write_disabled",
            "detail": "The gateway may emit output refs only; canonical registry writes are not allowed.",
            "rejected_at": timestamp,
            "rejected_by": "research-worker-gateway",
        }
    if any(token in request_text for token in ("governance_write", "governance_stage", "approve_governance")):
        return {
            "reason": "governance_write_disabled",
            "detail": "The gateway cannot approve governance decisions or change deployment stages.",
            "rejected_at": timestamp,
            "rejected_by": "research-worker-gateway",
        }
    # Production/paper/canary/live modes are always fail-closed, even when offline gate is open.
    if requested_mode in PRODUCTION_MODES:
        return {
            "reason": "production_adapter_disabled",
            "detail": "Production research adapters and paper/canary/live modes are fail-closed in this service boundary.",
            "rejected_at": timestamp,
            "rejected_by": "research-worker-gateway",
        }
    if worker not in WORKER_REGISTRY:
        return {
            "reason": "unknown_worker",
            "detail": f"Worker family '{worker}' is not registered for gateway dispatch.",
            "rejected_at": timestamp,
            "rejected_by": "research-worker-gateway",
        }
    # Offline gate path requires an explicit offline request and offline dispatch.
    if OFFLINE_GATE_ENABLED and dispatch_mode == "offline":
        if requested_mode != "offline":
            return {
                "reason": "offline_mode_required",
                "detail": "Offline worker execution requires requested_mode=offline and dispatch_mode=offline.",
                "rejected_at": timestamp,
                "rejected_by": "research-worker-gateway",
            }
        if worker in OFFLINE_WORKERS:
            return None
        return {
            "reason": "offline_dispatch_not_available",
            "detail": f"Worker '{worker}' has no declared local entrypoint for offline dispatch.",
            "rejected_at": timestamp,
            "rejected_by": "research-worker-gateway",
        }
    # Standard safe dispatch path.
    if dispatch_mode not in SAFE_DISPATCH_MODES:
        return {
            "reason": "dispatch_mode_disabled",
            "detail": "Only stub, handoff_only, and manual dispatch modes are enabled.",
            "rejected_at": timestamp,
            "rejected_by": "research-worker-gateway",
        }
    if worker in PRODUCTION_WORKERS:
        return {
            "reason": "production_adapter_disabled",
            "detail": "Production research adapters and paper/canary/live modes are fail-closed in this service boundary.",
            "rejected_at": timestamp,
            "rejected_by": "research-worker-gateway",
        }
    if worker not in SAFE_WORKERS:
        return {
            "reason": "production_adapter_disabled",
            "detail": "Registered research worker is deferred until a separate activation task approves it.",
            "rejected_at": timestamp,
            "rejected_by": "research-worker-gateway",
        }
    return None


class DispatchJobBody(BaseModel):
    worker: str = "stub"
    requested_mode: str = "stub"
    dispatch_mode: str = "stub"
    objective: str = "Record safe research worker dispatch."
    task_id: Optional[str] = None
    run_id: Optional[str] = None
    input_refs: List[Dict[str, Any]] = Field(default_factory=list)
    parameters: Dict[str, Any] = Field(default_factory=dict)
    actor_id: str = "operator"
    idempotency_key: Optional[str] = None
    requested_at: Optional[str] = None


class CancelJobBody(BaseModel):
    reason: str = "operator_cancel_requested"
    actor_id: str = "operator"
    canceled_at: Optional[str] = None


app = FastAPI(title="Pantheon Research Worker Gateway", version="0.1.0")
store = build_research_worker_gateway_store(DATA_DIR)


def _release_stuck_isolated_jobs(*, older_than_seconds: Optional[float], reason: str) -> int:
    """Fail isolated jobs left 'running' by a dead/crashed worker so they stop eating MAX_ACTIVE_JOBS.

    ``older_than_seconds=None`` releases every in-flight isolated job (process start: nothing
    from a previous process can still be running in this gateway).
    """
    released = 0
    now = datetime.now(timezone.utc)
    for job in list(store.list_jobs()):
        if job.get("dispatch_mode") != "isolated_sandbox":
            continue
        if str(job.get("status") or "").lower() not in {"running", "cancel_requested"}:
            continue
        if older_than_seconds is not None:
            try:
                updated = datetime.fromisoformat(str(job.get("updated_at") or "").replace("Z", "+00:00"))
            except ValueError:
                updated = None
            if updated is not None and (now - updated).total_seconds() < older_than_seconds:
                continue
        job_id = str(job.get("job_id") or "")
        stamp = utc_now()
        appended: List[Dict[str, Any]] = []

        def _mutate(current: Dict[str, Any], _stamp: str = stamp) -> Dict[str, Any]:
            if str(current.get("status") or "").lower() not in {"running", "cancel_requested"}:
                return current
            events = list(current.get("events") or [])
            ev = _event(_stamp, "job_failed", f"released stuck isolated job: {reason}", "system", job_id, events)
            appended.append(ev)
            return {**current, "status": "failed", "error_code": reason, "updated_at": _stamp, "events": events + [ev]}

        if store.update_job(job_id, _mutate) is not None and appended:
            store.append_event(appended[0])
            released += 1
    return released


_release_stuck_isolated_jobs(older_than_seconds=None, reason="gateway_restarted")
register_fastapi_health_routes(
    app,
    "research-worker-gateway",
    dependencies=lambda: {
        "persistence": PERSISTENCE_POSTURE.to_dict(),
        "research_orchestrator": {"status": "ok" if ORCHESTRATOR_URL else "degraded", "url": ORCHESTRATOR_URL}
    },
    metrics=lambda: {
        "job_count": len(store.list_jobs()),
        "active_job_count": len([job for job in store.list_jobs() if str(job.get("status") or "").lower() in ACTIVE_STATUSES]),
    },
    details=lambda: {
        "data_dir": DATA_DIR,
        "store_backend": STORE_BACKEND,
        "max_active_jobs": MAX_ACTIVE_JOBS,
        "production_adapters_enabled": PRODUCTION_ADAPTERS_ALLOWED,
        "persistence_posture": PERSISTENCE_POSTURE.to_dict(),
    },
)


@app.get("/health")
def health() -> Dict[str, Any]:
    active_count = len([job for job in store.list_jobs() if str(job.get("status") or "").lower() in ACTIVE_STATUSES])
    return {
        "status": "ok",
        "service": "research-worker-gateway",
        "data_dir": DATA_DIR,
        "job_count": len(store.list_jobs()),
        "active_job_count": active_count,
        "max_active_jobs": MAX_ACTIVE_JOBS,
        "production_adapters_enabled": PRODUCTION_ADAPTERS_ALLOWED,
        "dependencies": {
            "research_orchestrator": {
                "url": ORCHESTRATOR_URL,
                "required_for_boot": False,
            }
        },
    }


@app.get("/api/research-worker-gateway/capabilities")
def capabilities() -> Dict[str, Any]:
    readiness = _statsmodels_mcp_readiness()

    def _effective_metadata(worker: str, meta: Dict[str, Any]) -> Dict[str, Any]:
        updated = dict(meta)
        if OFFLINE_GATE_ENABLED and worker in OFFLINE_WORKERS:
            updated["gate_state"] = "activation_ready"
            updated["allowed_scope"] = OFFLINE_DISPATCH_ENABLED_SCOPE
            updated["offline_dispatch"] = "enabled"
        if worker == "statsmodels":
            updated["activation_evidence_ref"] = STATSMODELS_ACTIVATION_EVIDENCE_REF
            updated["isolated_mcp_invocable"] = bool(readiness["statsmodels_invocable"])
            updated["isolated_mcp_reason"] = readiness["reason"]
        return updated

    return {
        "service": "research-worker-gateway",
        "default_dispatch_mode": "stub",
        "production_activation": "disabled",
        "offline_gate": "enabled" if OFFLINE_GATE_ENABLED else "disabled",
        "bounded_dispatch": {"max_active_jobs": MAX_ACTIVE_JOBS},
        "sandbox_isolation": readiness["isolation"],
        "mcp_facade": {
            "server_id": MCP_SERVER_ID,
            "server_version": MCP_SERVER_VERSION,
            "protocol_version": MCP_PROTOCOL_VERSION,
            "endpoint": "/mcp",
            "statsmodels_mcp_enabled": readiness["statsmodels_mcp_enabled"],
            "statsmodels_real_backend_enabled": readiness["statsmodels_real_backend_enabled"],
            "statsmodels_invocable": readiness["statsmodels_invocable"],
            "reason": readiness["reason"],
            "invocable_tools": [TOOL_QUANT_DIAGNOSTICS] if readiness["statsmodels_invocable"] else [],
            "pinned_schema_digest": QUANT_DIAGNOSTICS_SCHEMA_DIGEST,
            "deferred_workers": sorted(set(DEFERRED_WORKER_TOOL_MAP.values())),
            "stub_workers_exposed": False,
        },
        "safety_boundary": {
            "registry_writes": "disabled",
            "governance_writes": "disabled",
            "lean_execution": "disabled",
            "ep5_activation": "disabled",
            "paper_canary_live": "disabled",
        },
        "capabilities": [
            {"worker": worker, **_effective_metadata(worker, metadata)}
            for worker, metadata in sorted(WORKER_REGISTRY.items())
        ],
    }


@app.post("/api/research-worker-gateway/jobs", status_code=201)
def dispatch_job(body: DispatchJobBody, authorization: Optional[str] = Header(default=None)) -> Dict[str, Any]:
    if _verify_internal_auth(authorization) is not None:
        # Tenant-bound tokens are for isolated persona jobs only; legacy dispatch is service-wide.
        raise HTTPException(status_code=403, detail="legacy_dispatch_requires_service_token")
    existing = _idempotent_match(store.list_jobs(), body.idempotency_key)
    if existing:
        return existing

    timestamp = body.requested_at or utc_now()
    worker = body.worker.lower().strip()
    requested_mode = body.requested_mode.lower().strip()
    dispatch_mode = body.dispatch_mode.lower().strip()
    rejection = _rejection_for(body, worker, requested_mode, dispatch_mode, timestamp)

    active_count = len([job for job in store.list_jobs() if str(job.get("status") or "").lower() in ACTIVE_STATUSES])
    if rejection is None and active_count >= MAX_ACTIVE_JOBS:
        raise HTTPException(status_code=429, detail=f"active research worker jobs exceed RESEARCH_WORKER_GATEWAY_MAX_ACTIVE_JOBS={MAX_ACTIVE_JOBS}")

    job_id = _next_id("wjob", timestamp, {str(job.get("job_id") or "") for job in store.list_jobs()})
    events: List[Dict[str, Any]] = []
    is_offline_dispatch = rejection is None and OFFLINE_GATE_ENABLED and dispatch_mode == "offline" and worker in OFFLINE_WORKERS
    if rejection:
        status = "rejected"
        summary = rejection["detail"]
    elif is_offline_dispatch:
        status = "running"
        summary = f"Offline-gated worker '{worker}' dispatch started; entrypoint will be executed."
    else:
        status = "queued"
        summary = "Safe research worker gateway job queued for stub dispatch."
    events.append(_event(timestamp, "job_rejected" if rejection else "job_dispatched" if is_offline_dispatch else "job_queued", summary, body.actor_id, job_id, events))

    output_refs: List[Dict[str, Any]] = []
    if rejection is None:
        output_type = "offline_execution_output" if is_offline_dispatch else "dispatch_stub"
        output_id = _next_id("wgout", timestamp, {str(output.get("output_id") or "") for output in store.list_outputs()})
        output = store.put_output(
            {
                "id": output_id,
                "output_id": output_id,
                "job_id": job_id,
                "output_type": output_type,
                "storage_ref": f"research-worker-gateway://jobs/{job_id}",
                "summary": "Offline worker execution output ref." if is_offline_dispatch else "Queued safe stub dispatch; no production worker process was started.",
                "created_at": timestamp,
            }
        )
        output_refs.append({"output_id": output["output_id"], "output_type": output["output_type"]})

    job: Dict[str, Any] = {
        "id": job_id,
        "job_id": job_id,
        "worker": worker,
        "task_id": body.task_id,
        "run_id": body.run_id,
        "objective": body.objective,
        "requested_mode": requested_mode,
        "dispatch_mode": dispatch_mode,
        "status": status,
        "production_activation": "disabled",
        "input_refs": body.input_refs,
        "parameters": body.parameters,
        "output_refs": output_refs,
        "stdout": None,
        "stderr": None,
        "exit_code": None,
        "created_by": body.actor_id,
        "created_at": timestamp,
        "updated_at": timestamp,
        "idempotency_key": body.idempotency_key,
        "rejection": rejection,
        "cancel_reason": None,
        "events": events,
    }

    if is_offline_dispatch:
        entrypoint = WORKER_REGISTRY[worker]["entrypoint"]
        execution = _execute_worker(entrypoint, body.parameters)
        job["stdout"] = execution["stdout"]
        job["stderr"] = execution["stderr"]
        job["exit_code"] = execution["exit_code"]
        completed_at = utc_now()
        job["status"] = "completed" if execution["exit_code"] == 0 else "failed"
        job["updated_at"] = completed_at
        done_event = _event(
            completed_at,
            "job_completed" if execution["exit_code"] == 0 else "job_failed",
            f"Worker exit_code={execution['exit_code']}",
            "system",
            job_id,
            events,
        )
        job["events"] = events + [done_event]
        store.put_job(job)
        store.append_event(events[0])
        store.append_event(done_event)
        return job

    store.put_job(job)
    for event in events:
        store.append_event(event)
    return job


def _project_isolated_receipt(job: Mapping[str, Any], *, idempotent_replay: bool) -> Dict[str, Any]:
    return {
        "job_id": job["job_id"],
        "readback_path": f"/api/research-worker-gateway/jobs/{job['job_id']}",
        "status": job["status"],
        "worker": job["worker"],
        "backend": job.get("backend") or "statsmodels_real",
        "tenant_id": job["tenant_id"],
        "persona_id": job["persona_id"],
        "run_ref": job["run_ref"],
        "governance_decision_id": job["governance_decision_id"],
        "trace_id": job["trace_id"],
        "production_activation": job["production_activation"],
        "real_backend": bool(job.get("real_backend")),
        "stub": bool(job.get("stub")),
        "artifact_id": job.get("artifact_id"),
        "artifact_family": job.get("artifact_family"),
        "artifact_state": job.get("artifact_state"),
        "deployment_stage": job.get("deployment_stage"),
        "analysis_path": job.get("analysis_path"),
        "seed": job.get("seed"),
        "source_dataset_ref": job.get("source_dataset_ref"),
        "dataset_manifest_digest": job.get("dataset_manifest_digest"),
        "snapshot_id": job.get("snapshot_id"),
        "as_of": job.get("as_of"),
        "input_digest": job.get("input_digest"),
        "result_digest": job.get("result_digest"),
        "code_digest": job.get("code_digest"),
        "env_digest": job.get("env_digest"),
        "versions": job.get("versions") or {},
        "results_summary": job.get("results_summary") or {},
        "governance": job.get("governance") or {},
        "sandbox_limits": job.get("sandbox_limits") or {},
        "sandbox_isolation": job.get("sandbox_isolation") or {},
        "workspace_cleaned": bool(job.get("workspace_cleaned")),
        "duration_ms": int(job.get("duration_ms") or 0),
        "output_refs": list(job.get("output_refs") or []),
        "server_id": MCP_SERVER_ID,
        "tool_version": TOOL_QUANT_DIAGNOSTICS_VERSION,
        "schema_digest": QUANT_DIAGNOSTICS_SCHEMA_DIGEST,
        "tolerance_policy": {"abs_tol": DEFAULT_ABS_TOL, "rel_tol": DEFAULT_REL_TOL},
        "idempotent_replay": idempotent_replay,
        "created_at": job.get("created_at"),
        "updated_at": job.get("updated_at"),
    }


def _default_governed_verifier(validated_args: Mapping[str, Any]) -> None:
    """Verify the governed identity against the Source owner (snapshot re-derivation + manifest digest)."""
    try:
        from services.research.governed_market_dataset import snapshot_manifest_digest
    except Exception as exc:  # noqa: BLE001 - owner module/deps unavailable => fail closed
        raise McpFacadeRefusal(
            503, "governed_dataset_unverifiable", "governed dataset owner verification is unavailable in this gateway"
        ) from exc
    try:
        owner_digest = snapshot_manifest_digest(str(validated_args["snapshot_id"]))
    except Exception as exc:  # noqa: BLE001
        raise McpFacadeRefusal(
            503, "governed_dataset_unverifiable", "governed dataset owner verification failed"
        ) from exc
    if owner_digest is None or not hmac.compare_digest(owner_digest, str(validated_args["dataset_manifest_digest"])):
        raise McpFacadeRefusal(
            403, "governed_dataset_mismatch", "snapshot_id/dataset_manifest_digest do not match the governed Source owner"
        )
    _bind_series_to_owner_bars(validated_args)


def _bind_series_to_owner_bars(validated_args: Mapping[str, Any]) -> None:
    """Bind persona-supplied series VALUES to the owner's bars at the verified snapshot (owner-side check)."""
    try:
        from services.research import governed_market_dataset as gmd

        gmd.verify_series_bound_to_owner_bars(
            str(validated_args["snapshot_id"]),
            dict(validated_args["price_series"]),
            dict(validated_args["factor_series"]),
        )
    except McpFacadeRefusal:
        raise
    except Exception as exc:  # noqa: BLE001
        code = getattr(exc, "code", None) or getattr(exc, "reason", None)
        if code in {"governed_series_mismatch", "governed_series_unbound"}:
            raise McpFacadeRefusal(403, str(code), str(exc)) from exc
        raise McpFacadeRefusal(
            503, "governed_dataset_unverifiable", "governed series binding against the owner failed"
        ) from exc


# Overridable seam (tests inject a stub owner); production uses the Source owner module.
_governed_verifier = _default_governed_verifier


def _verify_governed_inputs(validated_args: Mapping[str, Any]) -> None:
    """Persona-typed series are never 'governed' by label: require a verifiable owner-backed snapshot."""
    snapshot_id = str(validated_args.get("snapshot_id") or "").strip()
    digest = str(validated_args.get("dataset_manifest_digest") or "").strip()
    as_of_raw = str(validated_args.get("as_of") or "").strip()
    if not (snapshot_id and digest and as_of_raw):
        raise McpFacadeRefusal(
            403,
            "governed_dataset_unverified",
            "snapshot_id, dataset_manifest_digest and as_of are required; inline series alone are not governed data",
        )
    if str(validated_args.get("source_dataset_ref") or "") != f"daily_bars:{snapshot_id}":
        raise McpFacadeRefusal(
            403, "governed_dataset_mismatch", "source_dataset_ref must be daily_bars:<snapshot_id>"
        )
    try:
        as_of = datetime.fromisoformat(as_of_raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise McpFacadeRefusal(422, "invalid_parameters", "as_of must be an ISO-8601 timestamp") from exc
    if as_of.tzinfo is None:
        as_of = as_of.replace(tzinfo=timezone.utc)
    if as_of > datetime.now(timezone.utc):
        raise McpFacadeRefusal(403, "as_of_in_future", "as_of must not be later than now (look-ahead)")
    parts = snapshot_id.split("-")
    if len(parts) == 5 and parts[0] == "gmd":
        snapshot_day = "-".join(parts[1:4])
        try:
            datetime.fromisoformat(snapshot_day)
        except ValueError:
            snapshot_day = ""
        if snapshot_day and as_of.astimezone(timezone.utc).date().isoformat() <= snapshot_day:
            raise McpFacadeRefusal(403, "as_of_precedes_snapshot", "as_of precedes the snapshot end day (look-ahead)")
    _governed_verifier(validated_args)


def dispatch_isolated_statsmodels_job(
    validated_args: Dict[str, Any],
    host_context: HostInvocationContext,
) -> Dict[str, Any]:
    """Execute one isolated, tenant-scoped statsmodels job on the canonical gateway store."""
    readiness = _statsmodels_mcp_readiness()
    if not readiness["statsmodels_invocable"]:
        reason = str(readiness["reason"])
        status_code = 503 if reason in {"research_worker_connector_disabled", "sandbox_isolation_unavailable"} else 403
        raise McpFacadeRefusal(status_code, reason, str(readiness["detail"]), extra={"isolation": readiness["isolation"]})

    tenant_id = str(host_context.tenant_id or "").strip()
    persona_id = str(host_context.persona_id or "").strip()
    run_ref = str(host_context.run_ref or "").strip()
    decision_id = str(host_context.governance_decision_id or "").strip()
    if not (tenant_id and persona_id and run_ref and decision_id):
        raise McpFacadeRefusal(
            403,
            "host_context_required",
            "verified host tenant_id, persona_id, run_ref, and governance_decision_id are required",
        )

    _verify_governed_inputs(validated_args)
    _release_stuck_isolated_jobs(
        older_than_seconds=float(_sandbox_limits().wall_timeout_seconds) + 60.0, reason="stuck_job_timeout"
    )

    fingerprint_input = {k: v for k, v in validated_args.items() if k != "idempotency_key"}
    request_digest = _sha256_canonical(fingerprint_input)
    idempotency_key = validated_args.get("idempotency_key")

    with store._lock:
        existing_jobs = store.list_jobs()
        if idempotency_key:
            existing = _idempotent_match(existing_jobs, idempotency_key, tenant_id=tenant_id)
            if existing is not None:
                if existing.get("request_digest") != request_digest:
                    raise McpFacadeRefusal(
                        409,
                        "idempotency_conflict",
                        "idempotency_key was already used with different request parameters for this tenant",
                        extra={"existing_job_id": existing.get("job_id")},
                    )
                if str(existing.get("status") or "").lower() == "completed":
                    return _project_isolated_receipt(existing, idempotent_replay=True)
                raise McpFacadeRefusal(
                    409,
                    "idempotent_job_not_completed",
                    f"existing job {existing.get('job_id')} is in status={existing.get('status')}",
                    extra={"job_id": existing.get("job_id"), "status": existing.get("status")},
                )

        active_count = len([j for j in existing_jobs if str(j.get("status") or "").lower() in ACTIVE_STATUSES])
        if active_count >= MAX_ACTIVE_JOBS:
            raise McpFacadeRefusal(
                429,
                "active_jobs_limit_exceeded",
                f"active research worker jobs exceed RESEARCH_WORKER_GATEWAY_MAX_ACTIVE_JOBS={MAX_ACTIVE_JOBS}",
            )

        timestamp = utc_now()
        job_id = _next_id("wjob", timestamp, {str(j.get("job_id") or "") for j in existing_jobs})
        trace_id = str(host_context.trace_id or "").strip() or f"rwg-{job_id}-{uuid.uuid4().hex[:8]}"
        actor_id = str(host_context.actor_id or "").strip() or f"persona:{persona_id}"
        limits = _sandbox_limits()

        events: List[Dict[str, Any]] = []
        start_event = _event(
            timestamp,
            "isolated_job_dispatched",
            f"Isolated statsmodels diagnostics started for tenant={tenant_id} persona={persona_id}",
            actor_id,
            job_id,
            events,
        )
        events.append(start_event)

        input_refs: List[Dict[str, Any]] = [
            {"type": "governed_dataset", "id": validated_args["source_dataset_ref"]},
        ]
        if validated_args.get("snapshot_id"):
            input_refs.append({"type": "market_snapshot", "id": validated_args["snapshot_id"]})

        job: Dict[str, Any] = {
            "id": job_id,
            "job_id": job_id,
            "worker": "statsmodels",
            "task_id": None,
            "run_id": run_ref,
            "run_ref": run_ref,
            "tenant_id": tenant_id,
            "persona_id": persona_id,
            "session_key": str(host_context.session_key or ""),
            "governance_decision_id": decision_id,
            "trace_id": trace_id,
            "objective": validated_args["purpose"],
            "requested_mode": "isolated_research",
            "dispatch_mode": "isolated_sandbox",
            "status": "running",
            "production_activation": "disabled",
            "input_refs": input_refs,
            "parameters": {
                "analysis_paths": validated_args["analysis_paths"],
                "seed": validated_args["seed"],
                "source_dataset_ref": validated_args["source_dataset_ref"],
                "dataset_manifest_digest": validated_args.get("dataset_manifest_digest"),
                "snapshot_id": validated_args.get("snapshot_id"),
                "as_of": validated_args.get("as_of"),
            },
            "source_dataset_ref": validated_args["source_dataset_ref"],
            "dataset_manifest_digest": validated_args.get("dataset_manifest_digest"),
            "snapshot_id": validated_args.get("snapshot_id"),
            "as_of": validated_args.get("as_of"),
            "seed": validated_args["seed"],
            "request_digest": request_digest,
            "output_refs": [],
            "stdout": None,
            "stderr": None,
            "exit_code": None,
            "real_backend": False,
            "stub": False,
            "workspace_cleaned": False,
            "sandbox_limits": limits.to_dict(),
            "sandbox_isolation": readiness["isolation"],
            "created_by": actor_id,
            "created_at": timestamp,
            "updated_at": timestamp,
            "idempotency_key": idempotency_key,
            "rejection": None,
            "cancel_reason": None,
            "events": events,
        }
        store.put_job(job)
        store.append_event(start_event)

    dataset_payload: Dict[str, Any] = {
        "price_series": validated_args["price_series"],
        "factor_series": validated_args["factor_series"],
        "metadata": {
            # Stamped only after _verify_governed_inputs() confirmed the snapshot with the owner.
            "governed": True,
            "source_dataset_ref": validated_args["source_dataset_ref"],
            "tenant_id": tenant_id,
            "purpose": validated_args["purpose"],
            **({"snapshot_id": validated_args["snapshot_id"]} if validated_args.get("snapshot_id") else {}),
            **(
                {"manifest_digest": validated_args["dataset_manifest_digest"]}
                if validated_args.get("dataset_manifest_digest")
                else {}
            ),
            **({"as_of": validated_args["as_of"]} if validated_args.get("as_of") else {}),
        },
    }

    entrypoint_abs = Path(_repo_root()) / WORKER_REGISTRY["statsmodels"]["entrypoint"]

    def _is_canceled() -> bool:
        current = store.get_job(job_id)
        return str((current or {}).get("status") or "").lower() in {"canceled", "cancel_requested"}

    def _commit_job_transition(
        *,
        fields: Dict[str, Any],
        event_type: str,
        event_summary: str,
        event_timestamp: str,
        event_actor: str = "system",
        default_cancel_reason: Optional[str] = None,
        fallback_event_type_when_canceled: Optional[str] = None,
    ) -> tuple[Dict[str, Any], bool]:
        appended_event: Dict[str, Any] = {}
        already_canceled = [False]

        def _mutate(current: Dict[str, Any]) -> Dict[str, Any]:
            current_events = list(current.get("events") or [])
            was_canceled = str(current.get("status") or "").lower() == "canceled"
            existing_cancel_reason = current.get("cancel_reason")
            already_canceled[0] = was_canceled

            merged = dict(current)
            merged.update(fields)

            if existing_cancel_reason:
                merged["cancel_reason"] = existing_cancel_reason
            elif default_cancel_reason and not merged.get("cancel_reason"):
                merged["cancel_reason"] = default_cancel_reason

            effective_event_type = event_type
            if was_canceled:
                merged["status"] = "canceled"
                if fallback_event_type_when_canceled:
                    effective_event_type = fallback_event_type_when_canceled

            new_event = _event(
                event_timestamp,
                effective_event_type,
                event_summary,
                event_actor,
                job_id,
                current_events,
            )
            appended_event.clear()
            appended_event.update(new_event)
            merged["events"] = current_events + [new_event]
            return merged

        updated = store.update_job(job_id, _mutate)
        if updated is None:
            raise RuntimeError(f"isolated job {job_id} missing from store")
        store.append_event(appended_event)
        return updated, already_canceled[0]

    try:
        exec_result = execute_isolated_worker(
            entrypoint=entrypoint_abs,
            repo_root=_repo_root(),
            job_id=job_id,
            input_payload=dataset_payload,
            input_env_var="STATSMODELS_DATASET_PATH",
            worker_env={
                "PANTHEON_STATSMODELS_BACKEND": "real",
                "STATSMODELS_STRICT_GOVERNED_INPUT": "1",
                "STATSMODELS_ANALYSIS_PATHS": ",".join(validated_args["analysis_paths"]),
                "STATSMODELS_SEED": str(validated_args["seed"]),
            },
            limits=limits,
            seed=validated_args["seed"],
            cancel_check=_is_canceled,
        )
    except SandboxUnavailableError as exc:
        failed_at = utc_now()
        _commit_job_transition(
            fields={
                "status": "failed",
                "updated_at": failed_at,
                "error_code": exc.code,
                "stderr": exc.detail,
            },
            event_type="job_failed",
            event_summary=exc.detail,
            event_timestamp=failed_at,
        )
        raise McpFacadeRefusal(503, exc.code, exc.detail, extra={"job_id": job_id}) from exc
    except Exception as exc:  # noqa: BLE001 - never leave a job 'running' (exhausts MAX_ACTIVE_JOBS)
        failed_at = utc_now()
        try:
            _commit_job_transition(
                fields={
                    "status": "failed",
                    "updated_at": failed_at,
                    "error_code": "worker_dispatch_error",
                    "stderr": f"{type(exc).__name__}",
                },
                event_type="job_failed",
                event_summary=f"isolated dispatch raised {type(exc).__name__}",
                event_timestamp=failed_at,
            )
        except Exception:  # noqa: BLE001
            pass
        raise McpFacadeRefusal(500, "worker_dispatch_error", "isolated worker dispatch failed", extra={"job_id": job_id}) from exc

    completed_at = utc_now()
    exec_fields: Dict[str, Any] = {
        "stdout": exec_result.stdout,
        "stderr": exec_result.stderr,
        "exit_code": exec_result.exit_code,
        "duration_ms": exec_result.duration_ms,
        "workspace_cleaned": exec_result.workspace_cleaned,
        "sandbox_limits": exec_result.limits,
        "sandbox_isolation": exec_result.isolation,
        "updated_at": completed_at,
    }

    if exec_result.outcome != "completed":
        is_cancel = exec_result.outcome == "canceled"
        updated_job, was_canceled = _commit_job_transition(
            fields={
                **exec_fields,
                "status": "canceled" if is_cancel else "failed",
                "error_code": exec_result.error_code or "worker_execution_failed",
            },
            event_type="job_canceled" if is_cancel else "job_failed",
            fallback_event_type_when_canceled="isolated_worker_canceled" if is_cancel else None,
            event_summary=(
                f"{exec_result.error_detail or f'outcome={exec_result.outcome}'} "
                f"(workspace_cleaned={exec_result.workspace_cleaned})"
            ),
            event_timestamp=completed_at,
            default_cancel_reason=(exec_result.error_detail or "worker_canceled") if is_cancel else None,
        )
        status_map = {
            "timeout": 504,
            "output_limit_exceeded": 422,
            "canceled": 409,
        }
        effective_outcome = "canceled" if (is_cancel or was_canceled) else exec_result.outcome
        raise McpFacadeRefusal(
            status_map.get(effective_outcome, 502),
            exec_result.error_code or ("worker_canceled" if was_canceled else "worker_execution_failed"),
            exec_result.error_detail or f"isolated worker failed (exit_code={exec_result.exit_code})",
            extra={
                "job_id": job_id,
                "workspace_cleaned": exec_result.workspace_cleaned,
                "duration_ms": exec_result.duration_ms,
                **(
                    {"cancel_reason": updated_job.get("cancel_reason")}
                    if updated_job.get("cancel_reason")
                    else {}
                ),
            },
        )

    try:
        parsed = json.loads(exec_result.stdout)
    except json.JSONDecodeError as exc:
        _commit_job_transition(
            fields={
                **exec_fields,
                "status": "failed",
                "error_code": "worker_invalid_output",
            },
            event_type="job_failed",
            event_summary="worker stdout was not valid JSON",
            event_timestamp=completed_at,
        )
        raise McpFacadeRefusal(502, "worker_invalid_output", "isolated worker returned non-JSON output") from exc

    if (
        not isinstance(parsed, Mapping)
        or parsed.get("real_backend") is not True
        or parsed.get("stub") is not False
        or parsed.get("artifact_state") != "draft"
        or parsed.get("deployment_stage") != "none"
        or (parsed.get("governance") or {}).get("direct_live_influence") is not False
        or not str(parsed.get("result_digest") or "").startswith("sha256:")
    ):
        _commit_job_transition(
            fields={
                **exec_fields,
                "status": "failed",
                "error_code": "worker_contract_violation",
            },
            event_type="job_failed",
            event_summary="worker output failed real-backend/draft-only governance check",
            event_timestamp=completed_at,
        )
        raise McpFacadeRefusal(
            502,
            "worker_contract_violation",
            "isolated worker output failed real-backend or draft-only governance verification",
        )

    with store._lock:
        current_before_output = store.get_job(job_id)
        if current_before_output and str(current_before_output.get("status") or "").lower() == "canceled":
            updated_canceled, _ = _commit_job_transition(
                fields={
                    **exec_fields,
                    "status": "canceled",
                    "error_code": "worker_canceled",
                },
                event_type="isolated_worker_canceled",
                event_summary=(
                    f"Isolated worker finished after cancel was recorded "
                    f"(workspace_cleaned={exec_result.workspace_cleaned})"
                ),
                event_timestamp=completed_at,
            )
            raise McpFacadeRefusal(
                409,
                "worker_canceled",
                "isolated worker job was canceled before completion could be committed",
                extra={
                    "job_id": job_id,
                    "workspace_cleaned": exec_result.workspace_cleaned,
                    "duration_ms": exec_result.duration_ms,
                    **(
                        {"cancel_reason": updated_canceled.get("cancel_reason")}
                        if updated_canceled.get("cancel_reason")
                        else {}
                    ),
                },
            )

        output_id = _next_id("wgout", completed_at, {str(o.get("output_id") or "") for o in store.list_outputs()})
        output_record = store.put_output(
            {
                "id": output_id,
                "output_id": output_id,
                "job_id": job_id,
                "tenant_id": tenant_id,
                "output_type": "isolated_statsmodels_diagnostics",
                "storage_ref": f"research-worker-gateway://jobs/{job_id}",
                "artifact_id": parsed.get("artifact_id"),
                "result_digest": parsed.get("result_digest"),
                "summary": f"Isolated real statsmodels diagnostics ({parsed.get('analysis_path')}).",
                "created_at": completed_at,
            }
        )

        updated_job, _ = _commit_job_transition(
            fields={
                **exec_fields,
                "status": "completed",
                "backend": parsed.get("backend") or "statsmodels_real",
                "real_backend": True,
                "stub": False,
                "artifact_id": parsed.get("artifact_id"),
                "artifact_family": parsed.get("artifact_family"),
                "artifact_state": parsed.get("artifact_state"),
                "deployment_stage": parsed.get("deployment_stage"),
                "analysis_path": parsed.get("analysis_path"),
                "input_digest": parsed.get("input_digest"),
                "result_digest": parsed.get("result_digest"),
                "code_digest": parsed.get("code_digest"),
                "env_digest": parsed.get("env_digest"),
                "versions": parsed.get("versions") or {},
                "results_summary": parsed.get("results_summary") or {},
                "governance": parsed.get("governance") or {},
                "output_refs": [{"output_id": output_record["output_id"], "output_type": output_record["output_type"]}],
            },
            event_type="job_completed",
            event_summary=f"Isolated statsmodels diagnostics completed (artifact_id={parsed.get('artifact_id')})",
            event_timestamp=completed_at,
        )
    return _project_isolated_receipt(updated_job, idempotent_replay=False)


mcp_facade = ResearchWorkerMcpFacade(
    readiness_fn=_statsmodels_mcp_readiness,
    worker_registry_fn=lambda: WORKER_REGISTRY,
    execute_diagnostics_fn=dispatch_isolated_statsmodels_job,
)


def _host_context_from_headers(
    *,
    x_pantheon_tenant_id: Optional[str],
    x_pantheon_persona_id: Optional[str],
    x_pantheon_run_ref: Optional[str],
    x_pantheon_session_key: Optional[str],
    x_pantheon_governance_decision_id: Optional[str],
    x_pantheon_trace_id: Optional[str],
    x_pantheon_actor_id: Optional[str],
) -> Optional[HostInvocationContext]:
    if not any(
        (
            x_pantheon_tenant_id,
            x_pantheon_persona_id,
            x_pantheon_run_ref,
            x_pantheon_governance_decision_id,
        )
    ):
        return None
    return HostInvocationContext(
        tenant_id=str(x_pantheon_tenant_id or "").strip(),
        persona_id=str(x_pantheon_persona_id or "").strip(),
        run_ref=str(x_pantheon_run_ref or "").strip(),
        session_key=str(x_pantheon_session_key or "").strip(),
        governance_decision_id=str(x_pantheon_governance_decision_id or "").strip(),
        trace_id=str(x_pantheon_trace_id or "").strip(),
        actor_id=str(x_pantheon_actor_id or "").strip(),
    )


def _bind_host_context(
    host_ctx: Optional[HostInvocationContext], bound_tenant: Optional[str]
) -> Optional[HostInvocationContext]:
    """A tenant-bound token pins tenant_id; a header naming another tenant is refused."""
    if not bound_tenant:
        return host_ctx
    if host_ctx is None:
        return HostInvocationContext(tenant_id=bound_tenant, persona_id="", run_ref="")
    _caller_tenant(bound_tenant, host_ctx.tenant_id)
    return dataclasses.replace(host_ctx, tenant_id=bound_tenant)


@app.post("/mcp")
async def mcp_jsonrpc_endpoint(
    request: Request,
    authorization: Optional[str] = Header(default=None),
    x_pantheon_tenant_id: Optional[str] = Header(default=None, alias="X-Pantheon-Tenant-Id"),
    x_pantheon_persona_id: Optional[str] = Header(default=None, alias="X-Pantheon-Persona-Id"),
    x_pantheon_run_ref: Optional[str] = Header(default=None, alias="X-Pantheon-Run-Ref"),
    x_pantheon_session_key: Optional[str] = Header(default=None, alias="X-Pantheon-Session-Key"),
    x_pantheon_governance_decision_id: Optional[str] = Header(
        default=None, alias="X-Pantheon-Governance-Decision-Id"
    ),
    x_pantheon_trace_id: Optional[str] = Header(default=None, alias="X-Pantheon-Trace-Id"),
    x_pantheon_actor_id: Optional[str] = Header(default=None, alias="X-Pantheon-Actor-Id"),
) -> JSONResponse:
    bound_tenant = _verify_internal_auth(authorization)
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse(
            status_code=400,
            content=ResearchWorkerMcpFacade._jsonrpc_error(None, -32700, "Parse error: invalid JSON"),
        )
    host_ctx = _host_context_from_headers(
        x_pantheon_tenant_id=x_pantheon_tenant_id,
        x_pantheon_persona_id=x_pantheon_persona_id,
        x_pantheon_run_ref=x_pantheon_run_ref,
        x_pantheon_session_key=x_pantheon_session_key,
        x_pantheon_governance_decision_id=x_pantheon_governance_decision_id,
        x_pantheon_trace_id=x_pantheon_trace_id,
        x_pantheon_actor_id=x_pantheon_actor_id,
    )
    host_ctx = _bind_host_context(host_ctx, bound_tenant)
    resp = await asyncio.to_thread(mcp_facade.handle_jsonrpc, payload, host_context=host_ctx)
    if resp is None:
        return JSONResponse(status_code=202, content={"acknowledged": True})
    return JSONResponse(status_code=200, content=resp)


@app.post("/api/research-worker-gateway/isolated-jobs", status_code=201)
async def create_isolated_job(
    request: Request,
    authorization: Optional[str] = Header(default=None),
    x_pantheon_tenant_id: Optional[str] = Header(default=None, alias="X-Pantheon-Tenant-Id"),
    x_pantheon_persona_id: Optional[str] = Header(default=None, alias="X-Pantheon-Persona-Id"),
    x_pantheon_run_ref: Optional[str] = Header(default=None, alias="X-Pantheon-Run-Ref"),
    x_pantheon_session_key: Optional[str] = Header(default=None, alias="X-Pantheon-Session-Key"),
    x_pantheon_governance_decision_id: Optional[str] = Header(
        default=None, alias="X-Pantheon-Governance-Decision-Id"
    ),
    x_pantheon_trace_id: Optional[str] = Header(default=None, alias="X-Pantheon-Trace-Id"),
    x_pantheon_actor_id: Optional[str] = Header(default=None, alias="X-Pantheon-Actor-Id"),
) -> Dict[str, Any]:
    bound_tenant = _verify_internal_auth(authorization)
    try:
        raw_body = await request.json()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="invalid JSON body") from exc
    host_ctx = _host_context_from_headers(
        x_pantheon_tenant_id=x_pantheon_tenant_id,
        x_pantheon_persona_id=x_pantheon_persona_id,
        x_pantheon_run_ref=x_pantheon_run_ref,
        x_pantheon_session_key=x_pantheon_session_key,
        x_pantheon_governance_decision_id=x_pantheon_governance_decision_id,
        x_pantheon_trace_id=x_pantheon_trace_id,
        x_pantheon_actor_id=x_pantheon_actor_id,
    )
    host_ctx = _bind_host_context(host_ctx, bound_tenant)
    if host_ctx is None:
        raise HTTPException(status_code=403, detail="host_context_required")
    try:
        validated = validate_diagnostics_arguments(raw_body)
        return await asyncio.to_thread(dispatch_isolated_statsmodels_job, validated, host_ctx)
    except McpFacadeRefusal as refusal:
        raise HTTPException(
            status_code=refusal.status_code,
            detail={"reason": refusal.reason, "message": refusal.message, **refusal.extra},
        ) from refusal


def _enforce_job_tenant_access(job: Mapping[str, Any], caller_tenant_id: Optional[str]) -> None:
    job_tenant = str(job.get("tenant_id") or "").strip()
    if not job_tenant:
        return
    supplied = str(caller_tenant_id or "").strip()
    if not supplied or supplied != job_tenant:
        raise HTTPException(status_code=403, detail="tenant_isolation_denied")


@app.get("/api/research-worker-gateway/jobs")
def list_jobs(
    worker: Optional[str] = Query(default=None),
    status: Optional[str] = Query(default=None),
    task_id: Optional[str] = Query(default=None),
    run_id: Optional[str] = Query(default=None),
    tenant_id: Optional[str] = Query(default=None),
    authorization: Optional[str] = Header(default=None),
    x_pantheon_tenant_id: Optional[str] = Header(default=None, alias="X-Pantheon-Tenant-Id"),
) -> List[Dict[str, Any]]:
    bound_tenant = _verify_internal_auth(authorization)
    caller_tenant = _caller_tenant(bound_tenant, x_pantheon_tenant_id)
    query_tenant = str(tenant_id or "").strip()
    if caller_tenant and query_tenant and caller_tenant != query_tenant:
        raise HTTPException(status_code=403, detail="tenant_isolation_denied")
    jobs = store.list_jobs()
    if caller_tenant:
        jobs = [job for job in jobs if str(job.get("tenant_id") or "").strip() == caller_tenant]
    elif query_tenant:
        raise HTTPException(status_code=403, detail="tenant_isolation_denied")
    else:
        # Unscoped legacy reads only see non-tenant jobs; tenant-scoped jobs never leak.
        jobs = [job for job in jobs if not str(job.get("tenant_id") or "").strip()]
    if worker:
        jobs = [job for job in jobs if str(job.get("worker") or "").lower() == worker.lower()]
    if status:
        jobs = [job for job in jobs if str(job.get("status") or "").lower() == status.lower()]
    if task_id:
        jobs = [job for job in jobs if job.get("task_id") == task_id]
    if run_id:
        jobs = [job for job in jobs if job.get("run_id") == run_id]
    return jobs


@app.get("/api/research-worker-gateway/jobs/{job_id}")
def get_job(
    job_id: str,
    authorization: Optional[str] = Header(default=None),
    x_pantheon_tenant_id: Optional[str] = Header(default=None, alias="X-Pantheon-Tenant-Id"),
) -> Dict[str, Any]:
    bound_tenant = _verify_internal_auth(authorization)
    job = store.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="research worker gateway job not found")
    _enforce_job_tenant_access(job, _caller_tenant(bound_tenant, x_pantheon_tenant_id))
    return job


@app.get("/api/research-worker-gateway/jobs/{job_id}/status")
def get_job_status(
    job_id: str,
    authorization: Optional[str] = Header(default=None),
    x_pantheon_tenant_id: Optional[str] = Header(default=None, alias="X-Pantheon-Tenant-Id"),
) -> Dict[str, Any]:
    job = get_job(job_id, authorization=authorization, x_pantheon_tenant_id=x_pantheon_tenant_id)
    payload: Dict[str, Any] = {
        "job_id": job["job_id"],
        "worker": job["worker"],
        "task_id": job.get("task_id"),
        "run_id": job.get("run_id"),
        "status": job["status"],
        "requested_mode": job["requested_mode"],
        "dispatch_mode": job["dispatch_mode"],
        "production_activation": job["production_activation"],
        "rejection": job.get("rejection"),
        "cancel_reason": job.get("cancel_reason"),
        "output_refs": job.get("output_refs", []),
        "stdout": job.get("stdout"),
        "stderr": job.get("stderr"),
        "exit_code": job.get("exit_code"),
        "events": job.get("events", []),
        "updated_at": job.get("updated_at"),
    }
    if job.get("tenant_id"):
        payload.update(
            {
                "tenant_id": job.get("tenant_id"),
                "persona_id": job.get("persona_id"),
                "artifact_id": job.get("artifact_id"),
                "result_digest": job.get("result_digest"),
                "workspace_cleaned": job.get("workspace_cleaned"),
                "real_backend": job.get("real_backend"),
                "stub": job.get("stub"),
            }
        )
    return payload


@app.post("/api/research-worker-gateway/jobs/{job_id}/cancel")
def cancel_job(
    job_id: str,
    body: CancelJobBody,
    authorization: Optional[str] = Header(default=None),
    x_pantheon_tenant_id: Optional[str] = Header(default=None, alias="X-Pantheon-Tenant-Id"),
) -> Dict[str, Any]:
    caller_tenant = _caller_tenant(_verify_internal_auth(authorization), x_pantheon_tenant_id)
    timestamp = body.canceled_at or utc_now()
    cancel_events: List[Dict[str, Any]] = []

    def _mutate(current: Dict[str, Any]) -> Dict[str, Any]:
        _enforce_job_tenant_access(current, caller_tenant)
        status = str(current.get("status") or "").lower()
        if status in TERMINAL_STATUSES:
            return current
        events = list(current.get("events") or [])
        cancel_event = _event(timestamp, "job_canceled", body.reason, body.actor_id, job_id, events)
        cancel_events.append(cancel_event)
        current["status"] = "canceled"
        current["updated_at"] = timestamp
        current["cancel_reason"] = body.reason
        current["events"] = events + [cancel_event]
        return current

    updated = store.update_job(job_id, _mutate)
    if updated is None:
        raise HTTPException(status_code=404, detail="research worker gateway job not found")
    for event in cancel_events:
        store.append_event(event)
    return updated
