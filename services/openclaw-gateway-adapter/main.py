"""services/openclaw-gateway-adapter — Pantheon-owned boundary facade for the upstream OpenClaw gateway.

This service is the Pantheon adapter layer defined in OPENCLAW_RUNTIME_CONTRACT.md §2.2.
It exposes a controlled health/capability/session-metadata facade and degrades cleanly
when the optional upstream gateway is absent or unhealthy.

Production and live broker execution remain disabled. The paper broker adapter
surface is present but fail-closed unless OPENCLAW_PAPER_ADAPTER_ENABLED is set
and a paper RuntimeBinding can be verified through runtime-manager.

Routes
------
GET  /healthz                          — health probe (dependencies include upstream)
GET  /livez                            — liveness probe (self-only)
GET  /readyz                           — readiness probe; 503 when upstream degraded
GET  /health                           — legacy compatibility alias for /healthz
GET  /metrics                          — minimal service metrics

GET  /api/openclaw-adapter/upstream/status     — upstream gateway reachability
GET  /api/openclaw-adapter/capabilities        — adapter capability metadata plus optional upstream capabilities
GET  /api/openclaw-adapter/sessions            — typed upstream session list; degrades when absent
GET  /api/openclaw-adapter/sessions/{id}       — typed upstream session read; degrades when absent
POST /api/openclaw-adapter/sessions            — typed upstream session create; broker paths remain disabled
POST /api/openclaw-adapter/sessions/{id}/cancel — typed upstream session cancel; broker paths remain disabled

GET  /api/openclaw-adapter/lifecycle/sessions            — Pantheon-owned durable session list
GET  /api/openclaw-adapter/lifecycle/sessions/{id}       — Pantheon-owned session record (refreshes from upstream when active)
POST /api/openclaw-adapter/lifecycle/sessions            — idempotent create; records operator and audit trail
POST /api/openclaw-adapter/lifecycle/sessions/{id}/cancel — operator-owned cancel; preserves state on degraded upstream
GET  /api/openclaw-adapter/lifecycle/sessions/{id}/audit — append-only audit trail for the session

POST /api/openclaw-adapter/search/query              — governed evidence/citation search only
POST /api/openclaw-adapter/broker/paper/orders       — gated paper order simulation handoff
GET  /api/openclaw-adapter/broker/paper/orders       — gated paper order list via broker sidecar
GET  /api/openclaw-adapter/broker/paper/orders/{id}  — gated paper order read via broker sidecar
POST /api/openclaw-adapter/broker/live/orders        — always rejected
POST /api/openclaw-adapter/broker/canary/orders      — always rejected
GET  /api/openclaw-adapter/broker/audit              — paper intent/result audit trail
"""

from __future__ import annotations

import contextlib
import fcntl
import fnmatch
import hashlib
import hmac
import json
import os
import re
import sqlite3
import subprocess
import time
import uuid
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Literal, Mapping, Optional, Tuple

import httpx
from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from fastapi.sse import EventSourceResponse, ServerSentEvent
from pydantic import BaseModel, Field, model_validator

from integrations.openclaw.search_gateway import OpenClawSearchGateway, SearchPolicyError as OpenClawSearchPolicyError
from services.knowledge.evidence import JsonlEvidenceRepository
from memory_llm_bridge import MEMORY_INDEX_AGENT_ID, BridgeConfig, MemoryLlmBridge
from persona_tool_broker import (
    adapter_memory_actor_id,
    adapter_memory_actor_roles,
    adapter_memory_credential,
    BrokerConfig as PersonaToolBrokerConfig,
    BrokerRefusal as PersonaToolBrokerRefusal,
    CapabilityCallError as PersonaToolCapabilityCallError,
    GatewayCatalogError as PersonaToolGatewayCatalogError,
    PURPOSE_RESEARCH_CHILD,
    PURPOSE_RESEARCH_READONLY,
    PersonaToolBroker,
    http_action_evidence_get as _persona_tool_http_action_evidence_get,
    http_capability_get as _persona_tool_http_capability_get,
    http_memory_get as _persona_tool_http_memory_get,
)
from session_lifecycle import (
    LifecycleError,
    SessionLifecycleStore,
    SessionRecord,
)
from tool_workflow_bridge import (
    ASSISTANT_PROVIDER_REGISTER_TOOL_NAME,
    ASSISTANT_PROVIDER_REAUTH_TOOL_NAME,
    BridgeAuditLog,
    BridgeError,
    ToolPolicy,
    ToolWorkflowBridge,
)
from paper_broker_adapter import (
    PaperBrokerAdapter,
    PaperBrokerAdapterError,
    PaperBrokerAuditLog,
)
from live_gate_adapter import (
    LiveGateAdapter,
    LiveGateAuditLog,
    LiveGateError,
)
from assistant_credential_mounts import AssistantCredentialMounts
from assistant_codex_provider import (
    AssistantCodexProvider,
    CODEX_PROVIDER_ID,
    PROVIDER_RUNTIME as CODEX_PROVIDER_RUNTIME,
    CodexProviderError,
)
from assistant_claude_provider import AssistantClaudeProvider, ClaudeProviderError, ClaudeProviderResult
from assistant_openclaw_provider import (
    AssistantOpenClawProvider,
    DEFAULT_AGENT_ID as OPENCLAW_DEFAULT_AGENT_ID,
    STRUCTURED_AGENT_ID as OPENCLAW_STRUCTURED_AGENT_ID,
    STRUCTURED_MAX_OUTPUT_TOKENS_CEILING,
    OpenClawProviderError as GatewayOpenClawProviderError,
    delegates_kernel_mode_to_codex,
    derive_session_user,
)
from assistant_provider_registry import AssistantProviderRegistry, AssistantProviderRegistryError
from assistant_provider_runtime import (
    AssistantProviderRuntime,
    AssistantProviderRuntimeError,
    ProviderInvocationRequest,
)
from integrations.openclaw.adapter.agora_servant import ensure_agora_servant_agent
from integrations.openclaw.persona_agent_sync import (
    PERSONA_ACTION_EVIDENCE_SEGMENT_TOOL,
    agent_registry_lock,
    assert_persona_agent_tool_profile,
    assert_persona_research_readonly_tool_profile,
    GOVERNED_MCP_BROKER_REF_FIELDS,
    GOVERNED_MCP_BROKER_REF_STATES,
    GOVERNED_MCP_SERVERS,
    GOVERNED_MCP_SHAPES,
    GovernedMcpShapeError,
    MCP_CANONICAL_NAMES,
    MCP_TOOL_SERVERS,
    MCP_BROKER_REFS,
    build_governed_mcp_server_entry,
    checked_mcp_servers,
    deny_all_agent_violations,
    desired_agent_spec,
    ensure_governed_mcp_servers,
    governed_mcp_activation,
    persona_agent_runtime_policy,
    persona_native_v3_enabled_for_persona,
    persona_research_child_runtime_policy,
    persona_research_readonly_runtime_policy,
    persona_tool_profile_revision,
    agent_governance_metadata_path,
    gateway_model_registry,
    merge_agent_governance_metadata,
    readback_agent_tool_profile,
    reconcile_pool_default_model_chain,
    readback_agent_tool_profile_from_agents,
    research_child_agent_id,
    resolve_persona_ensure_runtime_policy,
    sync_and_verify_persona_tool_profile,
    sync_persona_agents,
)
from integrations.openclaw.persona_memory_bridge import materialize_persona_memory_from_api

from services.foundation.health import (
    health_payload,
    readiness_status_code,
    register_fastapi_health_routes,
)


OPENCLAW_GATEWAY_URL = os.getenv("OPENCLAW_GATEWAY_URL", "")
_UPSTREAM_TIMEOUT = int(os.getenv("OPENCLAW_UPSTREAM_TIMEOUT", "3"))
_UPSTREAM_RETRIES = int(os.getenv("OPENCLAW_UPSTREAM_RETRIES", "1"))
_ASSISTANT_API_PREFIX = "/api/openclaw-adapter/assistant"
_AGENTS_API_PREFIX = "/api/openclaw-adapter/agents"
_CRON_API_PATH = "/api/openclaw-adapter/gateway/cron"
_ASSISTANT_SERVICE_TOKEN = os.getenv("PANTHEON_OPENCLAW_ADAPTER_SERVICE_TOKEN", "")
_ASSISTANT_SERVICE_AUTH_REQUIRED = os.getenv(
    "PANTHEON_OPENCLAW_ADAPTER_SERVICE_AUTH_REQUIRED",
    "",
).strip().lower() in {"1", "true", "yes", "on"}

# Explicit deferral guards: these env vars must be absent or falsy in all compose configs.
# Production adapter activation is intentionally deferred (no EP5 human gate completed).
_PRODUCTION_BROKER_ENABLED = os.getenv("OPENCLAW_PRODUCTION_BROKER_ENABLED", "").lower() in {"1", "true", "yes"}
_PAPER_ADAPTER_ENABLED = os.getenv("OPENCLAW_PAPER_ADAPTER_ENABLED", "").lower() in {"1", "true", "yes"}
_LIVE_ADAPTER_ENABLED = os.getenv("OPENCLAW_LIVE_ADAPTER_ENABLED", "").lower() in {"1", "true", "yes"}
_CANARY_ADAPTER_ENABLED = os.getenv("OPENCLAW_CANARY_ADAPTER_ENABLED", "").lower() in {"1", "true", "yes"}
_CAPITAL_BINDING_ENABLED = os.getenv("OPENCLAW_CAPITAL_BINDING_ENABLED", "").lower() in {"1", "true", "yes"}
_BROKER_SIDECAR_URL = os.getenv("OPENCLAW_BROKER_SIDECAR_URL", "")
_RUNTIME_MANAGER_URL = os.getenv("OPENCLAW_RUNTIME_MANAGER_URL", "") or os.getenv("PANTHEON_RUNTIME_MANAGER_URL", "")
_SEARCH_EVIDENCE_STORE_PATH = os.getenv(
    "OPENCLAW_SEARCH_EVIDENCE_STORE_PATH",
    os.getenv(
        "SEARCH_EVIDENCE_STORE_PATH",
        os.getenv("SOURCE_INGEST_EVIDENCE_STORE_PATH", "/tmp/pantheon/search/source_evidence.jsonl"),
    ),
)

# Static capability snapshot — reflects the minimum runtime contract from OPENCLAW_RUNTIME_CONTRACT.md §4.
# Returned without a live upstream call so the adapter remains useful in degraded mode.
_CAPABILITY_SNAPSHOT: Dict[str, Any] = {
    "adapter_version": "0.2.0",
    "activation_state": "upstream_client_degraded",
    "broker_execution": "deferred",
    # sandbox_adapter: activation_ready means the fake-paper/sandbox contract is code-complete and
    # can be enabled by setting OPENCLAW_PAPER_ADAPTER_ENABLED=true with a broker sidecar.
    # No real capital or real orders — purely simulated.
    "sandbox_adapter": "activation_ready",
    "paper_adapter": "deferred",
    "live_adapter": "deferred",
    "canary_adapter": "deferred",
    "live_gate_harness": "present_disabled",
    "capital_binding": "deferred",
    "governed_search": "enabled",
    "session_lifecycle_state": "activation_ready",
    "fail_closed": True,
    "supported_session_types": [
        "interactive",
        "trainer",
        "research_task",
        "consult",
        "committee",
        "red_team",
        "background_job",
    ],
    "minimum_runtime_contract": {
        "agent_provisioning": "defined",
        "session_lifecycle": "owned",
        "tool_resolution": "defined",
        "skill_resolution": "defined",
        "multi_agent_consultation": "defined",
        "workflow_cron_hooks": "defined",
    },
    "assistant_openclaw": "enabled",
    "activation_gates": {
        "broker_execution": "OPENCLAW_PRODUCTION_BROKER_ENABLED",
        "sandbox_adapter": "OPENCLAW_PAPER_ADAPTER_ENABLED + OPENCLAW_BROKER_SIDECAR_URL (fake/test-key sidecar)",
        "paper_adapter": "OPENCLAW_PAPER_ADAPTER_ENABLED",
        "live_adapter": "OPENCLAW_LIVE_ADAPTER_ENABLED",
        "canary_adapter": "OPENCLAW_CANARY_ADAPTER_ENABLED",
        "capital_binding": "OPENCLAW_CAPITAL_BINDING_ENABLED",
        "paper_runtime_binding_check": "OPENCLAW_RUNTIME_MANAGER_URL",
        "live_gate_harness": "OPENCLAW_LIVE_ADAPTER_ENABLED + OPENCLAW_LIVE_HUMAN_APPROVAL_TOKEN",
        "governed_search": "SearchGateway ACL/license/available_time filters",
        "assistant_openclaw": "OPENCLAW_GATEWAY_URL (auto-enabled when URL is set)",
    },
    "session_lifecycle": {
        "owner": "pantheon_adapter",
        "store": "durable",
        "state_machine": [
            "pending",
            "active",
            "cancel_requested",
            "canceled",
            "failed",
            "lost",
        ],
        "idempotency_header": "X-Idempotency-Key",
        "operator_header": "X-Operator-Id",
        "degraded_recovery": True,
    },
    "note": (
        "This adapter exposes the Pantheon boundary facade and typed OpenClaw upstream client. "
        "Session lifecycle is Pantheon-owned with durable state, idempotent create, operator "
        "ownership, and degraded recovery. Production/live broker execution remains deferred. "
        "Paper order submission is available only behind the explicit paper gate and requires "
        "a verified active paper RuntimeBinding. Canary broker execution remains disabled and "
        "is exposed only as an explicit fail-closed route. Search is constrained to governed "
        "evidence bundle and citation-pack responses."
    ),
}


def _is_healthy_upstream_response(status: int, body: bytes) -> bool:
    if status != 200:
        return False
    if not body:
        return True
    try:
        payload = json.loads(body.decode("utf-8"))
    except Exception:
        return True
    if isinstance(payload, dict):
        if payload.get("ok") is True:
            return True
        if payload.get("ready") is True:
            return True
        if payload.get("healthy") is True:
            return True
        if str(payload.get("status", "")).lower() == "ok":
            return True
    return False


def _probe_upstream() -> Dict[str, Any]:
    """Probe the upstream OpenClaw gateway health endpoint without raising."""
    if not OPENCLAW_GATEWAY_URL:
        return {"reachable": False, "reason": "OPENCLAW_GATEWAY_URL not configured"}
    last_error: Dict[str, Any] = {}
    for path in ("/readyz", "/healthz"):
        try:
            req = urllib.request.Request(
                f"{OPENCLAW_GATEWAY_URL}{path}",
                headers={"Accept": "application/json"},
                method="GET",
            )
            with urllib.request.urlopen(req, timeout=_UPSTREAM_TIMEOUT) as resp:
                status = resp.getcode()
                body = resp.read()
                return {
                    "reachable": _is_healthy_upstream_response(status, body),
                    "http_status": status,
                    "probe": path,
                }
        except urllib.error.HTTPError as exc:
            last_error = {"http_status": exc.code, "reason": str(exc), "probe": path}
            if exc.code != 404:
                break
        except Exception as exc:  # noqa: BLE001
            return {"reachable": False, "reason": str(exc), "probe": path}
    return {"reachable": False, **last_error}


def _upstream_health_dep() -> Dict[str, Any]:
    probe = _probe_upstream()
    return {"status": "ok" if probe.get("reachable") else "degraded", **probe}


def _assistant_service_auth_health_dep() -> Dict[str, Any]:
    configured = bool(_ASSISTANT_SERVICE_TOKEN)
    if _ASSISTANT_SERVICE_AUTH_REQUIRED and not configured:
        return {
            "status": "error",
            "configured": False,
            "required": True,
            "reason": "PANTHEON_OPENCLAW_ADAPTER_SERVICE_TOKEN is required but not configured.",
        }
    return {
        "status": "ok",
        "configured": configured,
        "required": _ASSISTANT_SERVICE_AUTH_REQUIRED,
    }


def _assistant_service_token_matches(presented_token: Optional[str]) -> bool:
    """Compare fixed-size token digests without exposing the configured secret."""

    if not _ASSISTANT_SERVICE_TOKEN:
        return False
    expected_digest = hashlib.sha256(_ASSISTANT_SERVICE_TOKEN.encode("utf-8")).digest()
    presented_digest = hashlib.sha256((presented_token or "").encode("utf-8")).digest()
    return hmac.compare_digest(presented_digest, expected_digest)


@dataclass
class UpstreamClientError(Exception):
    status_code: int
    error_code: str
    message: str
    retryable: bool
    owner_plane: str = "openclaw_runtime"
    error_layer: str = "upstream"
    upstream_status: Optional[int] = None
    details: Optional[Dict[str, Any]] = None

    def to_payload(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "status": "upstream_error",
            "error_code": self.error_code,
            "message": self.message,
            "retryable": self.retryable,
            "owner_plane": self.owner_plane,
            "error_layer": self.error_layer,
        }
        if self.upstream_status is not None:
            payload["upstream_status"] = self.upstream_status
        if self.details:
            payload["details"] = self.details
        return payload


class OpenClawUpstreamClient:
    """Small typed client for the OpenClaw-compatible gateway HTTP contract."""

    def __init__(self, base_url: str, *, timeout: int, retries: int) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.retries = max(0, retries)

    def get_capabilities(self) -> Dict[str, Any]:
        return self._request("GET", "/api/capabilities")

    def list_sessions(self) -> List[Dict[str, Any]]:
        payload = self._request("GET", "/api/sessions")
        if isinstance(payload, list):
            return [self._normalize_session(item) for item in payload if isinstance(item, dict)]
        if isinstance(payload, dict):
            sessions = payload.get("sessions", [])
            if isinstance(sessions, list):
                return [self._normalize_session(item) for item in sessions if isinstance(item, dict)]
        raise UpstreamClientError(
            status_code=502,
            error_code="UPSTREAM_SCHEMA_ERROR",
            message="OpenClaw session list response did not match the expected schema.",
            retryable=False,
            error_layer="schema",
            details={"payload_type": type(payload).__name__},
        )

    def get_session(self, session_id: str) -> Dict[str, Any]:
        payload = self._request("GET", f"/api/sessions/{session_id}")
        if not isinstance(payload, dict):
            raise UpstreamClientError(
                status_code=502,
                error_code="UPSTREAM_SCHEMA_ERROR",
                message="OpenClaw session response did not match the expected schema.",
                retryable=False,
                error_layer="schema",
                details={"payload_type": type(payload).__name__},
            )
        return self._normalize_session(payload)

    def create_session(self, req: "CreateSessionRequest") -> Dict[str, Any]:
        payload = self._request(
            "POST",
            "/api/sessions",
            json_payload={
                "agent_id": req.agent_id,
                "session_type": req.session_type,
                "context_bundle": req.context_bundle or {},
            },
            expected_statuses={200, 201, 202},
        )
        if not isinstance(payload, dict):
            raise UpstreamClientError(
                status_code=502,
                error_code="UPSTREAM_SCHEMA_ERROR",
                message="OpenClaw session create response did not match the expected schema.",
                retryable=False,
                error_layer="schema",
                details={"payload_type": type(payload).__name__},
            )
        return self._normalize_session(payload)

    def list_tools(self, *, agent_id: str) -> List[Dict[str, Any]]:
        payload = self._request("GET", f"/api/tools?agent_id={agent_id}")
        if isinstance(payload, list):
            return payload
        if isinstance(payload, dict):
            tools = payload.get("tools", [])
            if isinstance(tools, list):
                return tools
        raise UpstreamClientError(
            status_code=502,
            error_code="UPSTREAM_SCHEMA_ERROR",
            message="OpenClaw tool list response did not match the expected schema.",
            retryable=False,
            error_layer="schema",
            details={"payload_type": type(payload).__name__},
        )

    def resolve_tools(self, *, agent_id: str, session_id: str) -> List[Dict[str, Any]]:
        payload = self._request("GET", f"/api/tools/resolve?agent_id={agent_id}&session_id={session_id}")
        if isinstance(payload, list):
            return payload
        if isinstance(payload, dict):
            tools = payload.get("tools", [])
            if isinstance(tools, list):
                return tools
        raise UpstreamClientError(
            status_code=502,
            error_code="UPSTREAM_SCHEMA_ERROR",
            message="OpenClaw tool resolve response did not match the expected schema.",
            retryable=False,
            error_layer="schema",
            details={"payload_type": type(payload).__name__},
        )

    def invoke_tool(
        self,
        *,
        session_id: str,
        tool_name: str,
        args: Any,
        operator_context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        payload = self._request(
            "POST",
            "/api/tools/invoke",
            json_payload={
                "session_id": session_id,
                "tool_name": tool_name,
                "args": args,
                "operator_context": operator_context or {},
            },
            expected_statuses={200, 201, 202},
        )
        if not isinstance(payload, dict):
            raise UpstreamClientError(
                status_code=502,
                error_code="UPSTREAM_SCHEMA_ERROR",
                message="OpenClaw tool invoke response did not match the expected schema.",
                retryable=False,
                error_layer="schema",
                details={"payload_type": type(payload).__name__},
            )
        return payload

    def trigger_workflow(
        self,
        *,
        workflow_ref: str,
        context: Any,
        operator_context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        payload = self._request(
            "POST",
            "/api/workflows/trigger",
            json_payload={
                "workflow_ref": workflow_ref,
                "context": context,
                "operator_context": operator_context or {},
            },
            expected_statuses={200, 201, 202},
        )
        if not isinstance(payload, dict):
            raise UpstreamClientError(
                status_code=502,
                error_code="UPSTREAM_SCHEMA_ERROR",
                message="OpenClaw workflow trigger response did not match the expected schema.",
                retryable=False,
                error_layer="schema",
                details={"payload_type": type(payload).__name__},
            )
        return payload

    def get_job(self, job_id: str) -> Dict[str, Any]:
        payload = self._request("GET", f"/api/jobs/{job_id}")
        if not isinstance(payload, dict):
            raise UpstreamClientError(
                status_code=502,
                error_code="UPSTREAM_SCHEMA_ERROR",
                message="OpenClaw job status response did not match the expected schema.",
                retryable=False,
                error_layer="schema",
                details={"payload_type": type(payload).__name__},
            )
        return payload

    def cancel_session(self, session_id: str) -> Dict[str, Any]:
        payload = self._request(
            "POST",
            f"/api/sessions/{session_id}/cancel",
            expected_statuses={200, 202, 204},
        )
        if payload is None:
            return {"session_id": session_id, "status": "cancel_requested"}
        if not isinstance(payload, dict):
            raise UpstreamClientError(
                status_code=502,
                error_code="UPSTREAM_SCHEMA_ERROR",
                message="OpenClaw session cancel response did not match the expected schema.",
                retryable=False,
                error_layer="schema",
                details={"payload_type": type(payload).__name__},
            )
        return self._normalize_session({"session_id": session_id, **payload})

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_payload: Optional[Dict[str, Any]] = None,
        expected_statuses: Optional[set[int]] = None,
    ) -> Any:
        if not self.base_url:
            raise UpstreamClientError(
                status_code=503,
                error_code="UPSTREAM_NOT_CONFIGURED",
                message="OPENCLAW_GATEWAY_URL is not configured.",
                retryable=False,
                owner_plane="pantheon_adapter",
                error_layer="configuration",
            )
        expected = expected_statuses or {200}
        attempts = self.retries + 1
        last_error: Optional[UpstreamClientError] = None
        for attempt in range(attempts):
            try:
                with httpx.Client(timeout=self.timeout) as client:
                    response = client.request(
                        method,
                        f"{self.base_url}{path}",
                        json=json_payload,
                        headers={"Accept": "application/json"},
                    )
                if response.status_code not in expected:
                    raise self._map_http_status(response)
                if response.status_code == 204 or not response.content:
                    return None
                return response.json()
            except UpstreamClientError as exc:
                last_error = exc
                if not exc.retryable or attempt == attempts - 1:
                    raise
            except httpx.TimeoutException as exc:
                last_error = UpstreamClientError(
                    status_code=504,
                    error_code="UPSTREAM_TIMEOUT",
                    message="Timed out while calling the upstream OpenClaw gateway.",
                    retryable=True,
                    details={"reason": str(exc)},
                )
                if attempt == attempts - 1:
                    raise last_error from exc
            except (httpx.ConnectError, httpx.NetworkError) as exc:
                last_error = UpstreamClientError(
                    status_code=503,
                    error_code="UPSTREAM_UNAVAILABLE",
                    message="The upstream OpenClaw gateway is unavailable.",
                    retryable=True,
                    details={"reason": str(exc)},
                )
                if attempt == attempts - 1:
                    raise last_error from exc
            except (json.JSONDecodeError, ValueError) as exc:
                raise UpstreamClientError(
                    status_code=502,
                    error_code="UPSTREAM_INVALID_JSON",
                    message="The upstream OpenClaw gateway returned invalid JSON.",
                    retryable=False,
                    error_layer="schema",
                    details={"reason": str(exc)},
                ) from exc
        raise last_error or UpstreamClientError(503, "UPSTREAM_UNAVAILABLE", "OpenClaw upstream unavailable.", True)

    def _map_http_status(self, response: httpx.Response) -> UpstreamClientError:
        status = response.status_code
        retryable = status in {408, 409, 425, 429} or status >= 500
        code = "UPSTREAM_HTTP_ERROR"
        adapter_status = 502
        if status in {401, 403}:
            code = "UPSTREAM_AUTH_DENIED"
            retryable = False
        elif status == 404:
            code = "UPSTREAM_NOT_FOUND"
            adapter_status = 404
            retryable = False
        elif status == 409:
            code = "UPSTREAM_CONFLICT"
            adapter_status = 409
            retryable = False
        elif status == 429:
            code = "UPSTREAM_RATE_LIMITED"
            adapter_status = 503
        elif status >= 500:
            code = "UPSTREAM_BAD_RESPONSE"
            adapter_status = 502
        return UpstreamClientError(
            status_code=adapter_status,
            error_code=code,
            message=f"OpenClaw upstream returned HTTP {status}.",
            retryable=retryable,
            upstream_status=status,
        )

    def _normalize_session(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "session_id": str(payload.get("session_id") or payload.get("id") or ""),
            "agent_id": str(payload.get("agent_id") or payload.get("agent") or ""),
            "session_type": str(payload.get("session_type") or payload.get("type") or "unknown"),
            "status": str(payload.get("status") or "unknown"),
            "note": payload.get("note"),
            "upstream": payload,
        }


def _client() -> OpenClawUpstreamClient:
    return OpenClawUpstreamClient(OPENCLAW_GATEWAY_URL, timeout=_UPSTREAM_TIMEOUT, retries=_UPSTREAM_RETRIES)


def _error_response(exc: UpstreamClientError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content=exc.to_payload())


app = FastAPI(
    title="Pantheon OpenClaw Gateway Adapter",
    version="0.1.0",
    description=(
        "Pantheon-owned boundary facade for the upstream OpenClaw-compatible gateway. "
        "Exposes health, capability metadata, and degraded-mode semantics. "
        "Live broker and production adapter paths remain disabled."
    ),
)


@app.middleware("http")
async def require_assistant_service_token(request: Request, call_next):
    """Authenticate BFF-to-adapter assistant, agent, and cron control calls."""

    path = request.url.path.rstrip("/")
    is_assistant_api = path == _ASSISTANT_API_PREFIX or path.startswith(
        f"{_ASSISTANT_API_PREFIX}/"
    )
    is_cron_api = path == _CRON_API_PATH
    is_agents_api = path == _AGENTS_API_PREFIX or path.startswith(
        f"{_AGENTS_API_PREFIX}/"
    )
    if not is_assistant_api and not is_agents_api and not is_cron_api:
        return await call_next(request)

    if not _ASSISTANT_SERVICE_TOKEN:
        # Cron mutations and readback are a privileged control-plane surface,
        # so they always fail closed when the shared service token is absent.
        # The wider assistant boundary retains its existing opt-in requirement
        # for local development compatibility.
        if is_cron_api or is_agents_api or _ASSISTANT_SERVICE_AUTH_REQUIRED:
            return JSONResponse(
                status_code=503,
                content={
                    "status": "service_auth_error",
                    "error_code": (
                        "CRON_SERVICE_AUTH_MISCONFIGURED"
                        if is_cron_api
                        else "AGENT_SERVICE_AUTH_MISCONFIGURED"
                        if is_agents_api
                        else "ASSISTANT_SERVICE_AUTH_MISCONFIGURED"
                    ),
                    "message": (
                        "Adapter service authentication is required, but the "
                        "adapter service token is not configured."
                    ),
                },
            )
        return await call_next(request)

    presented_token = request.headers.get("X-Pantheon-Service-Token")
    if not _assistant_service_token_matches(presented_token):
        return JSONResponse(
            status_code=401,
            content={
                "status": "service_auth_error",
                "error_code": (
                    "CRON_SERVICE_AUTH_DENIED"
                    if is_cron_api
                    else "AGENT_SERVICE_AUTH_DENIED"
                    if is_agents_api
                    else "ASSISTANT_SERVICE_AUTH_DENIED"
                ),
                "message": "A valid X-Pantheon-Service-Token header is required.",
            },
        )
    return await call_next(request)


register_fastapi_health_routes(
    app,
    "openclaw-gateway-adapter",
    dependencies=lambda: {
        "openclaw_gateway": _upstream_health_dep(),
        "assistant_service_auth": _assistant_service_auth_health_dep(),
    },
    details=lambda: {
        "gateway_url": OPENCLAW_GATEWAY_URL or "not_configured",
        "production_broker_enabled": _PRODUCTION_BROKER_ENABLED,
        "paper_adapter_enabled": _PAPER_ADAPTER_ENABLED,
        "live_adapter_enabled": _LIVE_ADAPTER_ENABLED,
        "canary_adapter_enabled": _CANARY_ADAPTER_ENABLED,
        "capital_binding_enabled": _CAPITAL_BINDING_ENABLED,
        "runtime_manager_url": _RUNTIME_MANAGER_URL or "not_configured",
        "assistant_credential_mounts": _ASSISTANT_MOUNTS.get_readiness_metadata(),
    },
)


@app.get("/health")
def health_compat() -> Dict[str, Any]:
    return health_payload(
        "openclaw-gateway-adapter",
        dependencies={
            "openclaw_gateway": _upstream_health_dep(),
            "assistant_service_auth": _assistant_service_auth_health_dep(),
        },
    )


# ---------------------------------------------------------------------------
# Upstream status
# ---------------------------------------------------------------------------


@app.get("/api/openclaw-adapter/upstream/status")
def upstream_status() -> Dict[str, Any]:
    probe = _probe_upstream()
    return {
        "upstream_url": OPENCLAW_GATEWAY_URL or None,
        "reachable": probe.get("reachable", False),
        "details": probe,
    }


# ---------------------------------------------------------------------------
# Capability metadata (static — no live upstream call required)
# ---------------------------------------------------------------------------


@app.get("/api/openclaw-adapter/capabilities")
def get_capabilities() -> Dict[str, Any]:
    payload = dict(_CAPABILITY_SNAPSHOT)
    payload["paper_adapter"] = "enabled" if _PAPER_ADAPTER_ENABLED else "deferred"
    payload["live_gate_harness"] = "enabled" if _LIVE_ADAPTER_ENABLED else "present_disabled"
    # Canary execution remains hard-denied even if a local env var is set; a future
    # activation task must introduce the actual adapter policy and evidence.
    payload["canary_adapter"] = "deferred"
    payload["paper_broker"] = _PAPER_BROKER.capability_snapshot()
    payload["live_gate"] = _LIVE_GATE.capability_snapshot()
    payload["assistant_credential_mounts"] = _ASSISTANT_MOUNTS.get_readiness_metadata()
    payload["assistant_openclaw"] = _OPENCLAW_AGENT_PROVIDER.readiness()["status"]
    try:
        upstream_capabilities = _client().get_capabilities()
        payload["activation_state"] = "upstream_client_ready"
        payload["upstream"] = {
            "status": "ok",
            "capabilities": upstream_capabilities,
        }
    except UpstreamClientError as exc:
        if exc.error_code == "UPSTREAM_NOT_FOUND":
            probe = _probe_upstream()
            if probe.get("reachable"):
                payload["activation_state"] = "upstream_client_ready"
                payload["upstream"] = {
                    "status": "ok",
                    "capabilities": {},
                    "capabilities_status": "not_exposed",
                    "capabilities_available": False,
                    "warning_code": "UPSTREAM_CAPABILITIES_NOT_EXPOSED",
                    "message": (
                        "OpenClaw upstream is reachable, but it does not expose "
                        "the optional /api/capabilities endpoint."
                    ),
                    "details": probe,
                }
                return payload
        payload["activation_state"] = "upstream_client_degraded"
        payload["upstream"] = {**exc.to_payload(), "status": "degraded"}
    return payload


# ---------------------------------------------------------------------------
# Assistant credentials
# ---------------------------------------------------------------------------


@app.get("/api/openclaw-adapter/assistant/credentials")
def get_assistant_credentials() -> Dict[str, Any]:
    """Return sanitized readiness metadata for assistant credential mounts."""
    return _ASSISTANT_MOUNTS.get_readiness_metadata()


# ---------------------------------------------------------------------------
# Assistant readiness
# ---------------------------------------------------------------------------

class PersonaOpinionInvocationAdmission(BaseModel):
    """Exact adapter-side proof for selecting a governed Persona agent."""

    model_config = {"extra": "forbid"}

    persona_id: str
    tenant_id: str
    persona_version: str
    agent_id: str
    workspace_ref: str
    capability_snapshot_id: str
    allowed_capabilities: List[str]
    environment_ceiling: str
    requested_environment: str
    execution_authority: str
    display_name: str
    mandate: Optional[str] = None
    archetype: Optional[str] = None
    strategy_family: Optional[str] = None
    traits: Dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_exact_admission(self) -> "PersonaOpinionInvocationAdmission":
        _validate_persona_opinion_admission(self.model_dump(mode="json"))
        return self


class AssistantProviderInvokeRequest(BaseModel):
    mode: str = "user"
    prompt: str
    agent_id: Optional[str] = None
    persona_admission: Optional[PersonaOpinionInvocationAdmission] = None
    context_pack: Optional[Dict[str, Any]] = None
    metadata: Optional[Dict[str, Any]] = None
    messages: Optional[List[Dict[str, Any]]] = None
    attachments: Optional[List[Dict[str, Any]]] = None
    # An explicit model override is threaded through to the provider's
    # `X-OpenClaw-Model` header (see `_invoke_upstream`/the stream handler
    # below) -- but only when it is an *authorized* override: paired with a
    # governed non-default `agent_id` + `persona_admission` (the same
    # admission gate `validate_agent_selection` already enforces below).
    # Without that pairing there is no authorization surface for a model
    # override on the default Management-AI agent, so it is rejected
    # (`reject_unauthorized_model`) rather than silently ignored, which
    # would let a caller believe an override took effect when it never
    # reached the upstream request at all.
    model: Optional[str] = None

    @model_validator(mode="after")
    def validate_agent_selection(self) -> "AssistantProviderInvokeRequest":
        if self.agent_id is None and self.persona_admission is None:
            return self
        if self.agent_id is None or self.persona_admission is None:
            raise ValueError("agent_id and persona_admission must be supplied together")
        if self.agent_id != self.persona_admission.agent_id:
            raise ValueError("agent_id does not match the governed Persona admission")
        return self

    @model_validator(mode="after")
    def reject_unauthorized_model(self) -> "AssistantProviderInvokeRequest":
        if self.model is not None and self.persona_admission is None:
            raise ValueError(
                "an explicit model override requires a governed non-default agent_id "
                "with a matching persona_admission; the default agent is routed by "
                "agent_id only"
            )
        return self


class AssistantProviderStructuredInvokeRequest(BaseModel):
    """Restricted structured-data extraction request.

    Accepts only a caller-declared JSON-schema `parameters` body
    (`extraction_schema`); the model answers with JSON only and the adapter
    validates it against that schema. A caller may never supply its own `tools`/`tool_choice` — that
    would let it smuggle in an arbitrary shell/tool definition.
    """

    mode: str = "user"
    prompt: str
    agent_id: Optional[str] = None
    session_id: Optional[str] = None
    messages: Optional[List[Dict[str, Any]]] = None
    extraction_schema: Dict[str, Any]
    # Caller deadline for the whole turn (policy check + gateway call). It can
    # only shorten the adapter's own timeout, never extend it.
    timeout_seconds: Optional[float] = None
    # Output token limit for the turn; sent to the Gateway so the model stops
    # there. Bounded by the provider's ceiling; omitted means not stated.
    max_output_tokens: Optional[int] = None
    tools: Optional[Any] = None
    tool_choice: Optional[Any] = None
    # See AssistantProviderInvokeRequest.model's comment -- no mounted route
    # threads an explicit model override through; declared here only so it
    # can be explicitly rejected rather than silently dropped.
    model: Optional[str] = None

    @model_validator(mode="after")
    def reject_caller_supplied_tools(self) -> "AssistantProviderStructuredInvokeRequest":
        if self.tools is not None or self.tool_choice is not None:
            raise ValueError(
                "caller-supplied tool definitions are not accepted; only extraction_schema is allowed"
            )
        return self

    @model_validator(mode="after")
    def reject_explicit_model(self) -> "AssistantProviderStructuredInvokeRequest":
        if self.model is not None:
            raise ValueError(
                "an explicit model override is not supported on this mounted route; "
                "routing is by agent_id only"
            )
        return self

    @model_validator(mode="after")
    def bound_max_output_tokens(self) -> "AssistantProviderStructuredInvokeRequest":
        value = self.max_output_tokens
        if value is not None and not 1 <= value <= STRUCTURED_MAX_OUTPUT_TOKENS_CEILING:
            raise ValueError(
                f"max_output_tokens must be between 1 and {STRUCTURED_MAX_OUTPUT_TOKENS_CEILING}"
            )
        return self


class AssistantSkillAuthorizeRequest(BaseModel):
    mode: Optional[str] = None
    operator_role: Optional[str] = None
    operatorRole: Optional[str] = None
    confirmed: Optional[Any] = None
    confirm_token: Optional[str] = None
    confirmToken: Optional[str] = None
    control_mode: Optional[Dict[str, Any]] = None
    controlMode: Optional[Dict[str, Any]] = None
    session_id: Optional[str] = None
    sessionId: Optional[str] = None
    request_type: Optional[str] = None
    requestType: Optional[str] = None
    audit_extra: Optional[Dict[str, Any]] = None
    auditExtra: Optional[Dict[str, Any]] = None


class AssistantProviderReauthRequest(BaseModel):
    provider: str = "codex"
    mode: Optional[str] = None
    operator_role: Optional[str] = None
    operatorRole: Optional[str] = None
    confirmed: Optional[Any] = None
    confirm_token: Optional[str] = None
    confirmToken: Optional[str] = None
    control_mode: Optional[Dict[str, Any]] = None
    controlMode: Optional[Dict[str, Any]] = None
    reason: Optional[str] = None
    capture_timeout_seconds: Optional[int] = None
    captureTimeoutSeconds: Optional[int] = None
    poll_interval_seconds: Optional[int] = None
    pollIntervalSeconds: Optional[int] = None
    max_wait_seconds: Optional[int] = None
    maxWaitSeconds: Optional[int] = None

    def capture_timeout(self) -> Optional[int]:
        return self.capture_timeout_seconds if self.capture_timeout_seconds is not None else self.captureTimeoutSeconds

    def poll_interval(self) -> Optional[int]:
        return self.poll_interval_seconds if self.poll_interval_seconds is not None else self.pollIntervalSeconds

    def max_wait(self) -> Optional[int]:
        return self.max_wait_seconds if self.max_wait_seconds is not None else self.maxWaitSeconds


class AssistantProviderReauthCodeRequest(BaseModel):
    provider: str = "claude"
    code: Optional[str] = None
    authorization_code: Optional[str] = None
    authorizationCode: Optional[str] = None
    mode: Optional[str] = None
    operator_role: Optional[str] = None
    operatorRole: Optional[str] = None
    confirmed: Optional[Any] = None
    confirm_token: Optional[str] = None
    confirmToken: Optional[str] = None
    control_mode: Optional[Dict[str, Any]] = None
    controlMode: Optional[Dict[str, Any]] = None

    def auth_code(self) -> str:
        return str(self.code or self.authorization_code or self.authorizationCode or "").strip()


class AssistantProviderRegisterRequest(BaseModel):
    provider: str
    provider_name: Optional[str] = None
    providerName: Optional[str] = None
    runtime: Optional[str] = None
    model: Optional[str] = None
    auth_strategy: Optional[str] = None
    authStrategy: Optional[str] = None
    binary: Optional[str] = None
    binary_env: Optional[str] = None
    binaryEnv: Optional[str] = None
    note: Optional[str] = None
    mode: Optional[str] = None
    operator_role: Optional[str] = None
    operatorRole: Optional[str] = None
    confirmed: Optional[Any] = None
    confirm_token: Optional[str] = None
    confirmToken: Optional[str] = None
    control_mode: Optional[Dict[str, Any]] = None
    controlMode: Optional[Dict[str, Any]] = None
    reason: Optional[str] = None

    def registry_payload(self) -> Dict[str, Any]:
        return {
            "provider": self.provider,
            "providerName": self.providerName or self.provider_name,
            "runtime": self.runtime,
            "model": self.model,
            "authStrategy": self.authStrategy or self.auth_strategy,
            "binary": self.binary,
            "binaryEnv": self.binaryEnv or self.binary_env,
            "note": self.note,
        }


def _assistant_provider_runtime_error_response(exc: AssistantProviderRuntimeError) -> JSONResponse:
    return JSONResponse(
        status_code=400,
        content={
            "status": "provider_error",
            "error_code": exc.code,
            "message": str(exc),
            "stage": exc.stage,
            "retryable": False,
        },
    )


@app.get("/api/openclaw-adapter/assistant/readiness/{provider}")
def get_assistant_readiness(provider: str, auth_probe: bool = False) -> Dict[str, Any]:
    """Probes the provider binary and auth mount readiness."""
    normalized_provider = str(provider or "").strip().lower()
    if normalized_provider in {"codex", "codex_cli"}:
        return _with_reauth_support(_CODEX_PROVIDER.readiness(auth_probe=auth_probe), True)
    if normalized_provider in {"claude", "claude_cli"}:
        return _with_reauth_support(_CLAUDE_PROVIDER.readiness(auth_probe=auth_probe), True)
    if normalized_provider in {"openclaw", "openclaw_agent"}:
        return _with_reauth_support(_OPENCLAW_AGENT_PROVIDER.readiness(auth_probe=auth_probe), False)
    registered = _PROVIDER_REGISTRY.get_readiness(normalized_provider)
    if registered is not None:
        return registered
    return _ASSISTANT_RUNTIME.check_readiness(normalized_provider)


@app.get("/api/openclaw-adapter/assistant/providers")
def list_assistant_providers(auth_probe: bool = False) -> Dict[str, Any]:
    return {
        "status": "ok",
        "data": [
            _with_reauth_support(_OPENCLAW_AGENT_PROVIDER.readiness(auth_probe=auth_probe), False),
            _with_reauth_support(_CODEX_PROVIDER.readiness(auth_probe=auth_probe), True),
            _with_reauth_support(_CLAUDE_PROVIDER.readiness(auth_probe=auth_probe), True),
        ] + _PROVIDER_REGISTRY.list_readiness(),
    }


def _with_reauth_support(payload: Dict[str, Any], supported: bool) -> Dict[str, Any]:
    return {**payload, "reauth_supported": supported, "reauthSupported": supported}


@app.post("/api/openclaw-adapter/assistant/providers")
def register_assistant_provider(
    req: AssistantProviderRegisterRequest,
    x_operator_id: Optional[str] = Header(default=None, alias="X-Operator-Id"),
    x_operator_role: Optional[str] = Header(default=None, alias="X-Operator-Role"),
    x_assistant_mode: Optional[str] = Header(default=None, alias="X-Assistant-Mode"),
    x_trace_id: Optional[str] = Header(default=None, alias="X-Trace-Id"),
) -> JSONResponse:
    if not x_operator_id or not x_operator_id.strip():
        return JSONResponse(
            status_code=401,
            content={
                "status": "provider_error",
                "error_code": "OPERATOR_REQUIRED",
                "message": "X-Operator-Id header is required for provider registration.",
            },
        )
    try:
        _BRIDGE.authorize_assistant_skill(
            skill_id=ASSISTANT_PROVIDER_REGISTER_TOOL_NAME,
            operator_id=x_operator_id.strip(),
            mode=req.mode or x_assistant_mode or _mode_from_control_mode(req.control_mode or req.controlMode),
            operator_role=req.operator_role or req.operatorRole or x_operator_role,
            confirmed=req.confirmed is True,
            confirm_token=req.confirm_token or req.confirmToken,
            control_mode=req.control_mode or req.controlMode,
            trace_id=x_trace_id,
            request_type="assistant_provider_register",
            audit_extra={
                "provider": req.provider,
                "reason_hash": _audit_value_hash(req.reason),
            },
        )
    except BridgeError as exc:
        return _bridge_error_response(exc)
    try:
        result = _PROVIDER_REGISTRY.register(
            req.registry_payload(),
            operator_id=x_operator_id.strip(),
            trace_id=x_trace_id,
        )
    except AssistantProviderRegistryError as exc:
        return JSONResponse(status_code=exc.status_code, content=exc.to_payload())
    return JSONResponse(status_code=201, content={"status": "ok", "data": result})


@app.post("/api/openclaw-adapter/assistant/skills/{skill_id}/authorize")
def authorize_assistant_skill(
    skill_id: str,
    req: AssistantSkillAuthorizeRequest,
    x_operator_id: Optional[str] = Header(default=None, alias="X-Operator-Id"),
    x_operator_role: Optional[str] = Header(default=None, alias="X-Operator-Role"),
    x_assistant_mode: Optional[str] = Header(default=None, alias="X-Assistant-Mode"),
    x_trace_id: Optional[str] = Header(default=None, alias="X-Trace-Id"),
) -> JSONResponse:
    if not x_operator_id or not x_operator_id.strip():
        return JSONResponse(
            status_code=401,
            content={
                "status": "skill_authorization_error",
                "error_code": "OPERATOR_REQUIRED",
                "message": "X-Operator-Id header is required for assistant skill authorization.",
            },
        )
    try:
        result = _BRIDGE.authorize_assistant_skill(
            skill_id=skill_id,
            operator_id=x_operator_id.strip(),
            mode=req.mode or x_assistant_mode or _mode_from_control_mode(req.control_mode or req.controlMode),
            operator_role=req.operator_role or req.operatorRole or x_operator_role,
            confirmed=req.confirmed is True,
            confirm_token=req.confirm_token or req.confirmToken,
            control_mode=req.control_mode or req.controlMode,
            trace_id=x_trace_id,
            session_id=req.session_id or req.sessionId,
            request_type=req.request_type or req.requestType or "assistant_skill_authorize",
            audit_extra=req.audit_extra or req.auditExtra,
        )
    except BridgeError as exc:
        return _bridge_error_response(exc)
    return JSONResponse(status_code=200, content={"status": "ok", "data": result})


@app.post("/api/openclaw-adapter/assistant/providers/{provider}/reauth")
def start_assistant_provider_reauth(
    provider: str,
    req: AssistantProviderReauthRequest,
    x_operator_id: Optional[str] = Header(default=None, alias="X-Operator-Id"),
    x_operator_role: Optional[str] = Header(default=None, alias="X-Operator-Role"),
    x_assistant_mode: Optional[str] = Header(default=None, alias="X-Assistant-Mode"),
    x_trace_id: Optional[str] = Header(default=None, alias="X-Trace-Id"),
) -> JSONResponse:
    if not x_operator_id or not x_operator_id.strip():
        return JSONResponse(
            status_code=401,
            content={
                "status": "provider_error",
                "error_code": "OPERATOR_REQUIRED",
                "message": "X-Operator-Id header is required for provider reauth.",
            },
        )
    normalized = str(provider or req.provider or "").strip().lower()
    if normalized not in {"codex", "codex_cli", "claude", "claude_cli"}:
        return JSONResponse(
            status_code=404,
            content={
                "status": "provider_error",
                "error_code": "PROVIDER_REAUTH_UNSUPPORTED",
                "message": "Provider reauth is currently supported only for codex and claude.",
            },
        )
    try:
        _BRIDGE.authorize_assistant_skill(
            skill_id=ASSISTANT_PROVIDER_REAUTH_TOOL_NAME,
            operator_id=x_operator_id.strip(),
            mode=req.mode or x_assistant_mode or _mode_from_control_mode(req.control_mode or req.controlMode) or "user",
            operator_role=req.operator_role or req.operatorRole or x_operator_role,
            confirmed=req.confirmed is True,
            confirm_token=req.confirm_token or req.confirmToken,
            control_mode=req.control_mode or req.controlMode,
            trace_id=x_trace_id,
            request_type="assistant_provider_reauth",
            audit_extra={
                "provider": normalized,
                "reason_hash": _audit_value_hash(req.reason),
            },
        )
    except BridgeError as exc:
        return _bridge_error_response(exc)
    try:
        if normalized in {"claude", "claude_cli"}:
            result = _CLAUDE_PROVIDER.start_device_reauth(
                operator_id=x_operator_id.strip(),
                trace_id=x_trace_id,
                reason=req.reason,
                capture_timeout_seconds=req.capture_timeout(),
                poll_interval_seconds=req.poll_interval(),
                max_wait_seconds=req.max_wait(),
            )
        else:
            result = _CODEX_PROVIDER.start_device_reauth(
                operator_id=x_operator_id.strip(),
                trace_id=x_trace_id,
                reason=req.reason,
                capture_timeout_seconds=req.capture_timeout(),
                poll_interval_seconds=req.poll_interval(),
                max_wait_seconds=req.max_wait(),
            )
    except CodexProviderError as exc:
        return JSONResponse(status_code=exc.status_code, content=exc.to_payload())
    except ClaudeProviderError as exc:
        return JSONResponse(status_code=exc.status_code, content=exc.to_payload())
    return JSONResponse(status_code=202, content={"status": "ok", "data": result})


@app.get("/api/openclaw-adapter/assistant/providers/{provider}/reauth/{session_id}")
def get_assistant_provider_reauth_status(
    provider: str,
    session_id: str,
    x_operator_id: Optional[str] = Header(default=None, alias="X-Operator-Id"),
) -> JSONResponse:
    if not x_operator_id or not x_operator_id.strip():
        return JSONResponse(
            status_code=401,
            content={
                "status": "provider_error",
                "error_code": "OPERATOR_REQUIRED",
                "message": "X-Operator-Id header is required for provider reauth status.",
            },
        )
    normalized = str(provider or "").strip().lower()
    if normalized not in {"codex", "codex_cli", "claude", "claude_cli"}:
        return JSONResponse(
            status_code=404,
            content={
                "status": "provider_error",
                "error_code": "PROVIDER_REAUTH_UNSUPPORTED",
                "message": "Provider reauth is currently supported only for codex and claude.",
            },
        )
    try:
        if normalized in {"claude", "claude_cli"}:
            result = _CLAUDE_PROVIDER.reauth_status(session_id)
        else:
            result = _CODEX_PROVIDER.reauth_status(session_id)
    except CodexProviderError as exc:
        return JSONResponse(status_code=exc.status_code, content=exc.to_payload())
    except ClaudeProviderError as exc:
        return JSONResponse(status_code=exc.status_code, content=exc.to_payload())
    return JSONResponse(status_code=200, content={"status": "ok", "data": result})


@app.post("/api/openclaw-adapter/assistant/providers/{provider}/reauth/{session_id}/code")
def submit_assistant_provider_reauth_code(
    provider: str,
    session_id: str,
    req: AssistantProviderReauthCodeRequest,
    x_operator_id: Optional[str] = Header(default=None, alias="X-Operator-Id"),
    x_operator_role: Optional[str] = Header(default=None, alias="X-Operator-Role"),
    x_assistant_mode: Optional[str] = Header(default=None, alias="X-Assistant-Mode"),
    x_trace_id: Optional[str] = Header(default=None, alias="X-Trace-Id"),
) -> JSONResponse:
    if not x_operator_id or not x_operator_id.strip():
        return JSONResponse(
            status_code=401,
            content={
                "status": "provider_error",
                "error_code": "OPERATOR_REQUIRED",
                "message": "X-Operator-Id header is required for provider reauth code submission.",
            },
        )
    normalized = str(provider or req.provider or "").strip().lower()
    if normalized not in {"claude", "claude_cli"}:
        return JSONResponse(
            status_code=404,
            content={
                "status": "provider_error",
                "error_code": "PROVIDER_REAUTH_CODE_UNSUPPORTED",
                "message": "Provider reauth code submission is currently supported only for Claude.",
            },
        )
    code = req.auth_code()
    if not code:
        return JSONResponse(
            status_code=422,
            content={
                "status": "provider_error",
                "error_code": "CLAUDE_REAUTH_CODE_REQUIRED",
                "message": "Claude provider reauth requires an authorization code.",
            },
        )
    try:
        _BRIDGE.authorize_assistant_skill(
            skill_id=ASSISTANT_PROVIDER_REAUTH_TOOL_NAME,
            operator_id=x_operator_id.strip(),
            mode=req.mode or x_assistant_mode or _mode_from_control_mode(req.control_mode or req.controlMode) or "user",
            operator_role=req.operator_role or req.operatorRole or x_operator_role,
            confirmed=req.confirmed is True,
            confirm_token=req.confirm_token or req.confirmToken,
            control_mode=req.control_mode or req.controlMode,
            trace_id=x_trace_id,
            session_id=session_id,
            request_type="assistant_provider_reauth_code",
            audit_extra={
                "provider": normalized,
                "session_id_hash": _audit_value_hash(session_id),
                "code_hash": _audit_value_hash(code),
            },
        )
    except BridgeError as exc:
        return _bridge_error_response(exc)
    try:
        result = _CLAUDE_PROVIDER.submit_reauth_code(
            session_id,
            code=code,
            operator_id=x_operator_id.strip(),
        )
    except ClaudeProviderError as exc:
        return JSONResponse(status_code=exc.status_code, content=exc.to_payload())
    return JSONResponse(status_code=200, content={"status": "ok", "data": result})


@app.post("/api/openclaw-adapter/assistant/providers/codex/invoke")
def invoke_codex_provider(
    req: AssistantProviderInvokeRequest,
    x_operator_id: Optional[str] = Header(default=None, alias="X-Operator-Id"),
    x_trace_id: Optional[str] = Header(default=None, alias="X-Trace-Id"),
) -> JSONResponse:
    if not x_operator_id or not x_operator_id.strip():
        return JSONResponse(
            status_code=401,
            content={
                "status": "provider_error",
                "error_code": "OPERATOR_REQUIRED",
                "message": "X-Operator-Id header is required for Codex provider invocation.",
            },
        )
    metadata = dict(req.metadata or {})
    metadata["operator_id"] = x_operator_id.strip()
    if x_trace_id:
        metadata.setdefault("trace_id", x_trace_id)
    try:
        result = _invoke_codex_runtime(req, metadata=metadata)
    except CodexProviderError as exc:
        return JSONResponse(status_code=exc.status_code, content=exc.to_payload())
    except AssistantProviderRuntimeError as exc:
        return _assistant_provider_runtime_error_response(exc)
    return JSONResponse(
        status_code=200,
        content={
            "status": "ok",
            "data": {
                "provider": result.provider,
                "mode": result.mode,
                "status": result.status,
                "output": result.output,
                "redaction": result.redaction,
            },
        },
    )


def _invoke_codex_runtime(
    req: AssistantProviderInvokeRequest,
    *,
    metadata: Dict[str, Any],
    mode: Optional[str] = None,
) -> Any:
    return _CODEX_RUNTIME.invoke(
        ProviderInvocationRequest(
            provider=CODEX_PROVIDER_ID,
            mode=mode or req.mode,
            prompt=req.prompt,
            context_pack=req.context_pack or {},
            metadata=metadata,
            messages=req.messages,
            attachments=req.attachments,
        )
    )


def _delegated_codex_result_data(result: Any, *, route: str) -> Dict[str, Any]:
    raw_output = result.output
    output = dict(raw_output) if isinstance(raw_output, dict) else {"result": raw_output}
    runtime = str(output.get("runtime") or CODEX_PROVIDER_RUNTIME)
    delegation = {
        "from_provider": "openclaw",
        "from_route": route,
        "to_provider": str(result.provider or CODEX_PROVIDER_ID),
        "runtime": runtime,
    }
    output["delegated_from"] = "openclaw"
    output["delegated_from_route"] = route
    output["delegation"] = delegation
    return {
        "provider": str(result.provider or CODEX_PROVIDER_ID),
        "runtime": runtime,
        "mode": result.mode,
        "status": result.status,
        "output": output,
        "redaction": result.redaction,
        "delegated_from": "openclaw",
        "delegated_from_route": route,
        "delegation": delegation,
    }


def _delegated_codex_text(value: Any) -> str:
    if isinstance(value, str):
        clean = value.strip()
        if not clean:
            return ""
        for line in reversed(clean.splitlines()):
            try:
                parsed = json.loads(line)
            except (TypeError, ValueError):
                continue
            found = _delegated_codex_text(parsed)
            if found:
                return found
        return clean
    if isinstance(value, list):
        for item in reversed(value):
            found = _delegated_codex_text(item)
            if found:
                return found
        return ""
    if not isinstance(value, dict):
        return ""
    for key in ("answer", "final", "text", "content", "message"):
        found = _delegated_codex_text(value.get(key))
        if found:
            return found
    for key in ("item", "output", "json_events", "stdout"):
        found = _delegated_codex_text(value.get(key))
        if found:
            return found
    return ""


class _PersonaOpinionInvocationConflict(RuntimeError):
    pass


class _PersonaOpinionInvocationInDoubt(RuntimeError):
    pass


def _persona_opinion_admission_error(
    req: "AssistantProviderInvokeRequest",
    *,
    idempotency_key: Optional[str],
    mode: str,
    metadata: Dict[str, Any],
) -> Optional[Tuple[int, Dict[str, Any]]]:
    """Shared Persona-opinion admission/runtime-policy/live-agent/idempotency
    fencing check.

    Every dispatch path that can route a `persona_admission` request to an
    upstream agent (the ordinary `/invoke` endpoint and the `/invoke/stream`
    SSE variant) MUST call this before starting the upstream attempt so a
    caller cannot bypass admission by hitting a different route with the
    same syntactically valid Persona request. Returns `None` and mutates
    `metadata` in place on success; returns `(status_code, content)` on
    rejection.
    """
    if req.persona_admission is None:
        return None
    if not str(idempotency_key or "").strip():
        return 422, {
            "status": "provider_error",
            "error_code": "PERSONA_OPINION_IDEMPOTENCY_REQUIRED",
            "message": "Idempotency-Key is required for governed Persona opinion invocation.",
        }
    if mode != "user":
        return 422, {
            "status": "provider_error",
            "error_code": "PERSONA_OPINION_MODE_DENIED",
            "message": "Governed Persona opinion agents may only run in user mode.",
        }
    try:
        _assert_persona_opinion_admitted(req.persona_admission)
        _assert_persona_opinion_runtime_policy(req.persona_admission.agent_id)
        _require_live_persona_opinion_agent(req.persona_admission.agent_id)
    except _PersonaOpinionAgentNotReady as exc:
        resp = _persona_opinion_agent_not_ready_response(exc)
        return resp.status_code, json.loads(bytes(resp.body))
    except GatewayOpenClawProviderError as exc:
        resp = _persona_opinion_gateway_error_response(exc)
        return resp.status_code, json.loads(bytes(resp.body))
    except (ValueError, RuntimeError) as exc:
        return 403, {
            "status": "provider_error",
            "error_code": "PERSONA_OPINION_ADMISSION_DENIED",
            "message": str(exc),
        }
    requested_tools = metadata.get("allowed_tools")
    if requested_tools not in (None, []):
        return 422, {
            "status": "provider_error",
            "error_code": "PERSONA_OPINION_TOOL_AUTHORITY_DENIED",
            "message": "Governed Persona opinion invocation has an empty tool allowlist.",
        }
    metadata.update({
        "tenant_id": req.persona_admission.tenant_id,
        "allowed_tools": [],
        "execution_authority": "none",
        "order_submitted": False,
        "broker_called": False,
        "capital_changed": False,
        "runtime_bound": False,
        "lifecycle_promoted": False,
        "policy_mutated": False,
        "persona_memory_mutated": False,
    })
    return None


def _claim_persona_opinion_invocation(
    req: AssistantProviderInvokeRequest, *, idempotency_key: str, operator_id: str = "",
) -> tuple[str, Optional[tuple[int, Dict[str, Any]]]]:
    """Commit one exact-attempt claim, or return its durable terminal replay.

    Both routes use the same actor-bound fingerprint and existing ledger.
    Legacy unbound fingerprints fail closed on conflict rather than replaying
    an opinion to a different actor or silently submitting another attempt.
    """
    fingerprint = hashlib.sha256(
        json.dumps({"request": req.model_dump(mode="json"), "operator_id": operator_id},
                   sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    _OPENCLAW_AGENT_IDEMPOTENCY_DB.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(str(_OPENCLAW_AGENT_IDEMPOTENCY_DB), timeout=10.0) as connection:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS persona_opinion_invocation_replays (
                idempotency_key TEXT PRIMARY KEY,
                request_fingerprint TEXT NOT NULL,
                state TEXT NOT NULL,
                http_status INTEGER,
                response_json TEXT,
                claimed_at TEXT NOT NULL,
                completed_at TEXT
            )
        """)
        # Serialize lookup plus insert across connections/processes. Release the
        # transaction before upstream I/O so competing callers see running.
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT request_fingerprint,state,http_status,response_json "
            "FROM persona_opinion_invocation_replays WHERE idempotency_key=?",
            (idempotency_key,),
        ).fetchone()
        if row is not None:
            if row[0] != fingerprint:
                raise _PersonaOpinionInvocationConflict(
                    "Idempotency-Key was already used for different Persona invocation content"
                )
            if row[1] == "completed" and row[2] is not None and row[3]:
                return fingerprint, (int(row[2]), json.loads(str(row[3])))
            raise _PersonaOpinionInvocationInDoubt(
                "The exact provider attempt was already claimed and has no terminal replay; duplicate invocation is fenced"
            )
        connection.execute(
            "INSERT INTO persona_opinion_invocation_replays "
            "(idempotency_key,request_fingerprint,state,claimed_at) VALUES (?,?, 'running', ?)",
            (idempotency_key, fingerprint, datetime.now(timezone.utc).isoformat()),
        )
        connection.commit()

    return fingerprint, None


def _complete_persona_opinion_invocation(
    *, idempotency_key: str, fingerprint: str, payload: Dict[str, Any],
) -> None:
    response_json = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    with sqlite3.connect(str(_OPENCLAW_AGENT_IDEMPOTENCY_DB), timeout=10.0) as connection:
        updated = connection.execute(
            "UPDATE persona_opinion_invocation_replays SET state='completed',http_status=200,"
            "response_json=?,completed_at=? WHERE idempotency_key=? AND request_fingerprint=? AND state='running'",
            (response_json, datetime.now(timezone.utc).isoformat(), idempotency_key, fingerprint),
        ).rowcount
        if updated != 1:
            raise _PersonaOpinionInvocationInDoubt(
                "Provider returned but its durable invocation claim could not be finalized"
            )
        connection.commit()


def _invoke_persona_opinion_idempotently(
    req: AssistantProviderInvokeRequest,
    *,
    idempotency_key: str,
    invoke_fn: Any,
    operator_id: str = "",
) -> tuple[int, Dict[str, Any]]:
    """Fence a crash/in-doubt attempt instead of resubmitting upstream work."""
    fingerprint, replay = _claim_persona_opinion_invocation(
        req, idempotency_key=idempotency_key, operator_id=operator_id,
    )
    if replay is not None:
        return replay
    payload = invoke_fn()
    _complete_persona_opinion_invocation(
        idempotency_key=idempotency_key, fingerprint=fingerprint, payload=payload,
    )
    return 200, payload


def _persona_opinion_session_id(idempotency_key: str) -> str:
    return "pint-" + hashlib.sha256(idempotency_key.strip().encode("utf-8")).hexdigest()[:32]


def _persona_opinion_replay_event(payload: Dict[str, Any]) -> Dict[str, Any]:
    data = payload["data"]
    output = data["output"]
    if data["status"] != "completed":
        event = {"type": "error", "error_code": output["reason"], "message": output["message"]}
        if "status_code" in output:
            event["status_code"] = output["status_code"]
        return event
    text = next((item["item"]["text"] for item in output.get("json_events", [])
                 if isinstance(item.get("item"), dict) and "text" in item["item"]), "")
    event = {
        "type": "done", "text": text,
        "elapsed_ms": output.get("duration_ms", 0), "transport": "responses_http",
    }
    for key in ("usage", "response_id", "function_calls"):
        if key in output:
            event[key] = output[key]
    return event


def _persona_opinion_stream_payload(
    req: AssistantProviderInvokeRequest, event: Dict[str, Any],
) -> Dict[str, Any]:
    """Store stream terminals in the invoke envelope for cross-route replay."""
    if event["type"] == "error":
        status = "degraded"
        output = {"json_events": [], "reason": event["error_code"], "message": event["message"]}
        if "status_code" in event:
            output["status_code"] = event["status_code"]
    else:
        status = "completed"
        output = AssistantOpenClawProvider._build_output(
            text=str(event.get("text") or ""), request_id=str(uuid.uuid4()),
            elapsed_ms=max(0, int(event.get("elapsed_ms") or 0)), stderr="",
            agent_id=req.agent_id or OPENCLAW_DEFAULT_AGENT_ID,
        )
        output["transport"] = "responses_http"
        if req.model:
            output["active_model"] = req.model
        for key in ("usage", "response_id", "function_calls"):
            if key in event:
                output[key] = event[key]
    return {"status": "ok", "data": {
        "provider": "openclaw", "mode": "user", "status": status, "output": output,
        "redaction": {"provider_invocation": {"redacted_fields": 0}},
    }}


def _stream_persona_opinion_idempotently(
    req: AssistantProviderInvokeRequest, *, idempotency_key: str, operator_id: str,
    stream_fn: Any,
) -> Iterator[Dict[str, Any]]:
    fingerprint, replay = _claim_persona_opinion_invocation(
        req, idempotency_key=idempotency_key, operator_id=operator_id,
    )
    if replay is not None:
        yield _persona_opinion_replay_event(replay[1])
        return
    events = stream_fn()
    try:
        for event in events:
            if event.get("type") in ("done", "error"):
                # Persist before publishing the terminal event. A disconnect,
                # crash or failed commit before here leaves a running claim.
                _complete_persona_opinion_invocation(
                    idempotency_key=idempotency_key, fingerprint=fingerprint,
                    payload=_persona_opinion_stream_payload(req, event),
                )
                yield event
                return
            yield event
        raise _PersonaOpinionInvocationInDoubt("Provider stream ended without a durable terminal result")
    finally:
        close = getattr(events, "close", None)
        if close is not None:
            close()


@app.post("/api/openclaw-adapter/assistant/providers/openclaw/invoke")
def invoke_openclaw_provider(
    req: AssistantProviderInvokeRequest,
    x_operator_id: Optional[str] = Header(default=None, alias="X-Operator-Id"),
    x_trace_id: Optional[str] = Header(default=None, alias="X-Trace-Id"),
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
) -> JSONResponse:
    """Invoke the OpenClaw gateway agent as the assistant provider.

    User mode routes through the upstream OpenClaw agent. Kernel debug/repair
    modes delegate to the adapter's Codex runtime so their read-only/task-
    worktree sandbox and repair metadata are enforced at the execution boundary.
    """
    if not x_operator_id or not x_operator_id.strip():
        return JSONResponse(
            status_code=401,
            content={
                "status": "provider_error",
                "error_code": "OPERATOR_REQUIRED",
                "message": "X-Operator-Id header is required for OpenClaw provider invocation.",
            },
        )
    metadata = dict(req.metadata or {})
    metadata["operator_id"] = x_operator_id.strip()
    if x_trace_id:
        metadata.setdefault("trace_id", x_trace_id)
    mode = str(req.mode or "user").strip().lower() or "user"
    if req.persona_admission is not None:
        admission_error = _persona_opinion_admission_error(
            req, idempotency_key=idempotency_key, mode=mode, metadata=metadata,
        )
        if admission_error is not None:
            status_code, content = admission_error
            return JSONResponse(status_code=status_code, content=content)
    if delegates_kernel_mode_to_codex(mode):
        try:
            result = _invoke_codex_runtime(req, metadata=metadata, mode=mode)
        except CodexProviderError as exc:
            return JSONResponse(status_code=exc.status_code, content=exc.to_payload())
        except AssistantProviderRuntimeError as exc:
            return _assistant_provider_runtime_error_response(exc)
        return JSONResponse(
            status_code=200,
            content={
                "status": "ok",
                "data": _delegated_codex_result_data(
                    result,
                    route="/api/openclaw-adapter/assistant/providers/openclaw/invoke",
                ),
            },
        )
    def _invoke_upstream() -> Dict[str, Any]:
        invoke_kwargs: Dict[str, Any] = {
            "mode": mode,
            "context_pack": req.context_pack or {},
            "metadata": metadata,
            "messages": req.messages,
            "attachments": req.attachments,
            "operator_id": x_operator_id.strip(),
            "trace_id": x_trace_id,
        }
        if req.agent_id is not None:
            invoke_kwargs["agent_id"] = req.agent_id
        if req.model is not None:
            # `reject_unauthorized_model` above already guarantees `model`
            # is only set together with an admitted `persona_admission`, so
            # this is the authorized-override path; it reaches the upstream
            # `X-OpenClaw-Model` header verbatim, with no fallback
            # candidate substituted in front of it (see
            # `_resolve_model_candidates`).
            invoke_kwargs["model"] = req.model
        if req.persona_admission is not None:
            # A deterministic session identity makes the upstream attempt
            # auditable.  The invocation ledger below fences a crash/in-doubt
            # attempt instead of invoking the provider a second time.
            invoke_kwargs["session_id"] = _persona_opinion_session_id(str(idempotency_key))
        try:
            result = _OPENCLAW_AGENT_PROVIDER.invoke(req.prompt, **invoke_kwargs)
        except GatewayOpenClawProviderError as exc:
            return {
                "status": "ok",
                "data": {
                    "provider": "openclaw",
                    "mode": mode,
                    "status": "degraded",
                    "output": {
                        "json_events": [],
                        "reason": exc.error_code,
                        "message": exc.message,
                        **({"status_code": exc.status_code} if req.persona_admission is not None else {}),
                    },
                    "redaction": {"provider_invocation": {"redacted_fields": 0}},
                },
            }
        return {
            "status": "ok",
            "data": result.to_dict(),
        }

    if req.persona_admission is not None:
        try:
            status_code, payload = _invoke_persona_opinion_idempotently(
                req,
                idempotency_key=str(idempotency_key).strip(),
                invoke_fn=_invoke_upstream,
                operator_id=x_operator_id.strip(),
            )
        except _PersonaOpinionInvocationConflict as exc:
            return JSONResponse(status_code=409, content={
                "status": "provider_error",
                "error_code": "PERSONA_OPINION_IDEMPOTENCY_CONFLICT",
                "message": str(exc),
            })
        except _PersonaOpinionInvocationInDoubt as exc:
            return JSONResponse(status_code=409, content={
                "status": "provider_error",
                "error_code": "PERSONA_OPINION_INVOCATION_IN_DOUBT",
                "message": str(exc),
            })
        return JSONResponse(status_code=status_code, content=payload)
    return JSONResponse(status_code=200, content=_invoke_upstream())


def _structured_turn_budget_seconds(requested: Optional[float]) -> float:
    """One deadline for the structured turn: the caller's, bounded by ours."""
    ceiling = float(_OPENCLAW_AGENT_PROVIDER._timeout)
    try:
        value = float(requested) if requested is not None else ceiling
    except (TypeError, ValueError):
        value = ceiling
    if not value > 0:  # also rejects NaN
        value = ceiling
    return min(ceiling, value)


@app.post("/api/openclaw-adapter/assistant/providers/openclaw/structured")
def invoke_openclaw_structured_provider(
    req: AssistantProviderStructuredInvokeRequest,
    x_operator_id: Optional[str] = Header(default=None, alias="X-Operator-Id"),
    x_trace_id: Optional[str] = Header(default=None, alias="X-Trace-Id"),
) -> JSONResponse:
    """Restricted, server-approved structured-data extraction turn.

    Accepts only a caller-declared JSON-schema `parameters` body
    (`extraction_schema`) — never a full arbitrary tool/tool-list (rejected
    with 422 by the request model above). The model answers with JSON only,
    which `invoke_structured` validates against the schema; this endpoint
    returns validated structured data only and never executes a domain action.

    Read the selected Gateway's native-tool policy before dispatch. Missing,
    mismatched or unavailable policy denies extraction before model execution.
    """
    if not x_operator_id or not x_operator_id.strip():
        return JSONResponse(
            status_code=401,
            content={
                "status": "provider_error",
                "error_code": "OPERATOR_REQUIRED",
                "message": "X-Operator-Id header is required for OpenClaw provider invocation.",
            },
        )
    mode = str(req.mode or "user").strip().lower() or "user"
    if delegates_kernel_mode_to_codex(mode):
        return JSONResponse(
            status_code=409,
            content={
                "status": "provider_error",
                "error_code": "OPENCLAW_KERNEL_DELEGATION_REQUIRED",
                "message": "OpenClaw kernel modes must be delegated to the adapter Codex runtime.",
            },
        )
    # This endpoint has no Persona-admission mechanism (unlike the ordinary
    # invoke endpoint's agent_id+persona_admission pairing enforced by
    # AssistantProviderInvokeRequest.validate_agent_selection). Structured
    # extraction is a restricted, data-only capability: it must never let a
    # caller route to an arbitrary/persona agent without going through that
    # admission/runtime-policy path, so only the dedicated deny-all extraction
    # agent (provisioned by openclaw-configure-shared-model-pool.sh) is
    # permitted. `main` keeps native tools for ordinary invoke routes.
    if req.agent_id is not None and req.agent_id != OPENCLAW_STRUCTURED_AGENT_ID:
        return JSONResponse(
            status_code=422,
            content={
                "status": "provider_error",
                "error_code": "OPENCLAW_STRUCTURED_AGENT_NOT_ALLOWED",
                "message": (
                    "Structured extraction is restricted to its dedicated agent; "
                    "persona/tool routing requires the admitted invoke endpoint."
                ),
            },
        )
    invoke_kwargs: Dict[str, Any] = {
        "agent_id": OPENCLAW_STRUCTURED_AGENT_ID,
        "extraction_schema": req.extraction_schema,
        "mode": mode,
        "messages": req.messages,
        "operator_id": x_operator_id.strip(),
        "trace_id": x_trace_id,
    }
    if req.max_output_tokens is not None:
        invoke_kwargs["max_output_tokens"] = req.max_output_tokens
    if req.agent_id is not None:
        invoke_kwargs["agent_id"] = req.agent_id
    if req.session_id is not None:
        invoke_kwargs["session_id"] = req.session_id
    try:
        deadline = time.monotonic() + _structured_turn_budget_seconds(req.timeout_seconds)
        _assert_structured_gateway_policy(OPENCLAW_STRUCTURED_AGENT_ID, deadline=deadline)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise GatewayOpenClawProviderError(
                "Structured policy verification exhausted the invocation deadline.",
                status_code=504, error_code="OPENCLAW_STRUCTURED_POLICY_UNAVAILABLE",
            )
        invoke_kwargs["timeout_seconds"] = remaining
        result = _OPENCLAW_AGENT_PROVIDER.invoke_structured(req.prompt, **invoke_kwargs)
    except GatewayOpenClawProviderError as exc:
        return JSONResponse(status_code=exc.status_code, content=exc.to_payload())
    return JSONResponse(status_code=200, content={"status": "ok", "data": result.to_dict()})


_MEMORY_LLM_BRIDGE = MemoryLlmBridge(BridgeConfig.from_env())
_MEMORY_LLM_BRIDGE_PATH = "/internal/memory-llm/v1/chat/completions"


@app.post(_MEMORY_LLM_BRIDGE_PATH)
async def memory_llm_chat_completions(
    request: Request,
    authorization: Optional[str] = Header(default=None),
    x_memory_operation: Optional[str] = Header(default=None, alias="X-Memory-Operation"),
) -> JSONResponse:
    """Internal OpenAI-compatible endpoint for Hindsight's background model calls.

    Runs only the deny-all `memory-index` agent (never the model name sent),
    behind its own internal token; off unless MEMORY_LLM_BRIDGE_ENABLED. Not a
    new privileged route: it adds no tool, no memory read and no gateway token
    exposure to the caller (the gateway token stays in this adapter).
    """
    try:
        body = await request.json()
    except ValueError:
        body = None

    def _invoke(messages: List[Dict[str, Any]], instruction: str, remaining: float) -> Dict[str, Any]:
        result = _OPENCLAW_AGENT_PROVIDER._invoke_via_http(
            "",
            agent_id=MEMORY_INDEX_AGENT_ID,
            session_id=f"memory-index-{uuid.uuid4().hex}",  # one-shot, stateless
            operator_id="memory-index-bridge",
            messages=[{"role": "system", "content": instruction}] + messages,
            timeout_seconds=remaining,
        )
        if result.output.get("function_calls"):
            raise GatewayOpenClawProviderError(
                "memory index must not emit tool calls", status_code=502,
                error_code="OPENCLAW_TOOL_MISMATCH",
            )
        return {"text": _OPENCLAW_AGENT_PROVIDER._result_text(result), "usage": result.output.get("usage")}

    def _verify(agent_id: str, deadline: float) -> None:
        _assert_structured_gateway_policy(agent_id, deadline=deadline)

    response = await run_in_threadpool(
        _MEMORY_LLM_BRIDGE.handle,
        authorization=authorization,
        body=body,
        operation_header=x_memory_operation,
        invoke=_invoke,
        verify_policy=_verify,
    )
    return JSONResponse(status_code=response.status_code, content=response.body, headers=response.headers)


def _config_requires_openclaw_cli(value: Any) -> bool:
    """True when a parsed JSON value contains OpenClaw $include or ${VAR} directives."""
    if isinstance(value, str):
        return "${" in value
    if isinstance(value, list):
        return any(_config_requires_openclaw_cli(item) for item in value)
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "$include" or _config_requires_openclaw_cli(item):
                return True
    return False


def _gateway_governance_metadata_path() -> str:
    # Single source of truth shared with every sync writer (env override / lock dir / workspace parent).
    return agent_governance_metadata_path()


def _read_gateway_state_config_direct() -> Optional[Dict[str, Any]]:
    """Plain-JSON mounted openclaw.json, or None when absent/unparseable/uses $include."""
    try:
        parsed = json.loads((_OPENCLAW_AGENT_STATE_DIR / "openclaw.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(parsed, dict) or "$include" in parsed:
        return None
    return parsed


def _read_gateway_state_agents_list_direct() -> Optional[List[Dict[str, Any]]]:
    """Read agents.list directly from the mounted Gateway openclaw.json (~1 ms vs 4-12 s CLI spawn).

    Returns None when the file is absent, unreadable, non-plain-JSON, missing an
    agents.list array, or contains $include/${VAR} directives so the caller falls
    back to `openclaw config get agents.list --json`.
    """
    config_path = _OPENCLAW_AGENT_STATE_DIR / "openclaw.json"
    try:
        parsed = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(parsed, dict) or "$include" in parsed:
        return None
    agents_cfg = parsed.get("agents")
    if not isinstance(agents_cfg, dict) or "$include" in agents_cfg:
        return None
    agents = agents_cfg.get("list")
    if not isinstance(agents, list) or _config_requires_openclaw_cli(agents):
        return None
    return agents


def _persona_agent_registry_lookup(agent_id: str) -> Optional[Dict[str, Any]]:
    """One agent's entry from the gateway's `agents.list` (the persona agent registry).

    Reads the mounted Gateway state `openclaw.json` directly when the default runner is
    active and the file is plain JSON without $include/${VAR} directives, eliminating
    the 4-12 s OpenClaw CLI cold startup on broker authorize and run registration
    (RC2 WP2.3). Falls back to `_gateway_state_agent_runner` whenever overridden (tests)
    or when CLI parsing/interpolation is needed.
    """
    agents: Optional[List[Any]] = None
    if _gateway_state_agent_runner is _DEFAULT_GATEWAY_STATE_AGENT_RUNNER:
        agents = _read_gateway_state_agents_list_direct()
    if agents is None:
        proc = _gateway_state_agent_runner(["openclaw", "config", "get", "agents.list", "--json"])
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or proc.stdout or "OpenClaw agent config read failed")[:200])
        agents = json.loads(proc.stdout or "[]")
        if not isinstance(agents, list):
            raise RuntimeError("OpenClaw agent config is not a JSON list")
    entry = next((a for a in agents if isinstance(a, dict) and str(a.get("id") or "") == agent_id), None)
    if entry is None:
        return None
    # Strict-schema governance fields live in the verified sidecar; drift restores nothing (fail closed).
    merged, _drift = merge_agent_governance_metadata(entry, path=_gateway_governance_metadata_path())
    return merged


def _gateway_str_list(raw: Any) -> List[str]:
    if not isinstance(raw, list):
        return []
    return [str(item).strip() for item in raw if isinstance(item, (str, int, float)) and str(item).strip()]


def _gateway_pattern_matches(name: str, patterns: List[str]) -> bool:
    needle = name.strip().lower()
    if not needle:
        return False
    for raw_pattern in patterns:
        pat = raw_pattern.strip().lower()
        if not pat:
            continue
        if pat == "*" or pat == needle or fnmatch.fnmatchcase(needle, pat):
            return True
    return False


def _gateway_plugin_enabled(plugins_cfg: Dict[str, Any], plugin_id: str) -> bool:
    if plugins_cfg.get("enabled") is False:
        return False
    deny = _gateway_str_list(plugins_cfg.get("deny"))
    if _gateway_pattern_matches(plugin_id, deny):
        return False
    allow = _gateway_str_list(plugins_cfg.get("allow"))
    if allow and not _gateway_pattern_matches(plugin_id, allow):
        return False
    entries = plugins_cfg.get("entries")
    if isinstance(entries, dict):
        plugin_entry = entries.get(plugin_id)
        if isinstance(plugin_entry, dict) and plugin_entry.get("enabled") is False:
            return False
    return True


def _gateway_policy_layers(config: Dict[str, Any], agent_entry: Dict[str, Any], runner: str) -> List[Dict[str, Any]]:
    layers: List[Dict[str, Any]] = []
    agents_cfg = config.get("agents") if isinstance(config.get("agents"), dict) else {}
    defaults_cfg = agents_cfg.get("defaults") if isinstance(agents_cfg.get("defaults"), dict) else {}
    provider = runner.split("/", 1)[0].strip().lower() if "/" in runner else ""
    runner_lower = runner.strip().lower()

    def _add_tool_layer(raw_layer: Any) -> None:
        if not isinstance(raw_layer, dict):
            return
        layers.append(raw_layer)
        by_provider = raw_layer.get("byProvider")
        if isinstance(by_provider, dict):
            for key, sub in by_provider.items():
                if not isinstance(sub, dict):
                    continue
                k_norm = str(key or "").strip().lower()
                if k_norm and (k_norm == runner_lower or (provider and k_norm == provider)):
                    layers.append(sub)

    global_tools = config.get("tools")
    defaults_tools = defaults_cfg.get("tools")
    agent_tools = agent_entry.get("tools")
    _add_tool_layer(global_tools)
    _add_tool_layer(defaults_tools)
    _add_tool_layer(agent_tools)

    sandbox_cfg = agent_entry.get("sandbox") if isinstance(agent_entry.get("sandbox"), dict) else (
        defaults_cfg.get("sandbox") if isinstance(defaults_cfg.get("sandbox"), dict) else {}
    )
    sandbox_mode = str(sandbox_cfg.get("mode") or "off").strip().lower()
    if sandbox_mode not in {"", "off", "none", "false"}:
        for base in (global_tools, defaults_tools, agent_tools):
            if isinstance(base, dict):
                sb = base.get("sandbox")
                if isinstance(sb, dict) and isinstance(sb.get("tools"), dict):
                    layers.append(sb["tools"])
    return layers


def _gateway_tool_policy_allows(
    tool_name: str, *, config: Dict[str, Any], agent_entry: Dict[str, Any], runner: str
) -> bool:
    layers = _gateway_policy_layers(config, agent_entry, runner)
    # Deny wins across every policy layer (global, defaults, agent, byProvider, sandbox).
    for layer in layers:
        if _gateway_pattern_matches(tool_name, _gateway_str_list(layer.get("deny"))):
            return False
    # Every layer declaring an explicit allow list must permit the tool.
    for layer in layers:
        if isinstance(layer.get("allow"), list):
            allowed = _gateway_str_list(layer.get("allow")) + _gateway_str_list(layer.get("alsoAllow"))
            if not _gateway_pattern_matches(tool_name, allowed):
                return False
    return True


def _extract_runtime_tool_records(
    payload: Any, *, gateway_version: str = ""
) -> Optional[List[Dict[str, Any]]]:
    """Parse genuine runtime tool registrations from Gateway tools.effective / tools.catalog RPC.

    Never invents server_id, version, or schema_digest from adapter-local constants;
    any omitted runtime field stays "unknown".
    """
    if not isinstance(payload, dict):
        return None
    status = str(payload.get("status") or "").strip().lower()
    if status and status != "ok":
        return None
    has_groups = isinstance(payload.get("groups"), list)
    has_tools = isinstance(payload.get("tools"), list)
    if not has_groups and not has_tools:
        return None

    by_name: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []

    def _ingest(item: Any, group_meta: Dict[str, Any]) -> None:
        if not isinstance(item, dict):
            return
        if item.get("enabled") is False:
            return
        name = str(item.get("name") or item.get("id") or "").strip()
        if not name:
            return
        source = str(item.get("source") or group_meta.get("source") or "").strip()
        plugin_id = str(
            item.get("pluginId") or item.get("plugin_id")
            or group_meta.get("pluginId") or group_meta.get("plugin_id") or ""
        ).strip()
        channel_id = str(
            item.get("channelId") or item.get("channel_id")
            or group_meta.get("channelId") or group_meta.get("channel_id") or ""
        ).strip()
        server_id = str(
            item.get("server_id") or item.get("serverId")
            or group_meta.get("server_id") or group_meta.get("serverId")
            or plugin_id or channel_id or ""
        ).strip()
        if not server_id:
            if source.lower() in {"core", "builtin"}:
                server_id = "openclaw-gateway-core"
            elif ":" in source:
                server_id = source
            else:
                server_id = "unknown"
        version = str(
            item.get("version") or item.get("toolVersion") or item.get("tool_version")
            or item.get("pluginVersion") or item.get("plugin_version")
            or group_meta.get("version") or group_meta.get("pluginVersion") or ""
        ).strip()
        if not version and source.lower() in {"core", "builtin"} and gateway_version and gateway_version != "unknown":
            version = gateway_version
        if not version:
            version = "unknown"

        runtime_schema: Optional[Dict[str, Any]] = None
        for skey in ("parameters", "inputSchema", "input_schema", "schema"):
            candidate = item.get(skey)
            if isinstance(candidate, dict):
                runtime_schema = candidate
                break

        schema_digest = str(item.get("schema_digest") or item.get("schemaDigest") or "").strip()
        if not schema_digest and runtime_schema:
            canonical = json.dumps(runtime_schema, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            schema_digest = "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        if not schema_digest:
            schema_digest = "unknown"

        rec: Dict[str, Any] = {
            "name": name,
            "server_id": server_id,
            "version": version,
            "schema_digest": schema_digest,
            "source": source or "unknown",
            "plugin_id": plugin_id,
        }
        desc = str(item.get("description") or "").strip()
        if desc:
            rec["description"] = desc
        if runtime_schema is not None:
            rec["schema"] = runtime_schema

        if name not in by_name:
            order.append(name)
            by_name[name] = rec
        else:
            existing = by_name[name]
            if name in MCP_CANONICAL_NAMES or name in MCP_TOOL_SERVERS:
                # Never assemble a single identity out of conflicting or partial rows.
                if existing != rec:
                    existing["ambiguous"] = True
                return
            for field in ("server_id", "version", "schema_digest", "source"):
                if existing.get(field) in ("", "unknown") and rec.get(field) not in ("", "unknown"):
                    existing[field] = rec[field]
            if not existing.get("plugin_id") and rec.get("plugin_id"):
                existing["plugin_id"] = rec["plugin_id"]
            if not existing.get("description") and rec.get("description"):
                existing["description"] = rec["description"]
            if "schema" not in existing and "schema" in rec:
                existing["schema"] = rec["schema"]

    if has_groups:
        for group in payload.get("groups") or []:
            if not isinstance(group, dict):
                continue
            gmeta = {
                "source": group.get("source") or "",
                "pluginId": group.get("pluginId") or group.get("plugin_id") or "",
                "serverId": group.get("serverId") or group.get("server_id") or "",
                "version": group.get("version") or group.get("pluginVersion") or "",
            }
            for item in group.get("tools") or []:
                _ingest(item, gmeta)
    if has_tools:
        for item in payload.get("tools") or []:
            _ingest(item, {})
    return [by_name[name] for name in order]


_ORIGINAL_PROVIDER_GATEWAY_CALL = AssistantOpenClawProvider._gateway_call
_OPENCLAW_BUNDLED_NODE_BIN = "/opt/openclaw/bin/node"
_PERSONA_GATEWAY_WS_BATCH_TIMEOUT_SECONDS = 10.0

# Single-connection authenticated OpenClaw 2026.7.1 WS RPC batch client (protocol v4,
# read-only `operator.read` scope, existing adapter Ed25519 device identity). Avoids
# 3x sequential 9-12 s `openclaw` CLI bundle startups per capability snapshot call
# while keeping the exact pinned Gateway RPC contract and zero secrets in argv.
_OPENCLAW_WS_BATCH_SCRIPT = r"""
const fs = require("node:fs");
const crypto = require("node:crypto");

function emitAndExit(obj) {
  const payload = JSON.stringify(obj);
  process.stdout.write(payload, () => process.exit(0));
}

(function main() {
let spec;
try {
  spec = JSON.parse(fs.readFileSync(0, "utf8"));
} catch {
  return emitAndExit({ ok: false, stage: "input", error: "invalid_spec", results: {} });
}

if (typeof globalThis.WebSocket !== "function") {
  return emitAndExit({ ok: false, stage: "runtime", error: "websocket_unavailable", results: {} });
}

let dev, privKey, pubRawB64Url;
try {
  dev = JSON.parse(fs.readFileSync(spec.devicePath, "utf8"));
  if (!dev || typeof dev.deviceId !== "string" || !dev.deviceId || !dev.privateKeyPem || !dev.publicKeyPem) {
    throw new Error("incomplete_device_identity");
  }
  privKey = crypto.createPrivateKey(dev.privateKeyPem);
  const pubDer = crypto.createPublicKey(dev.publicKeyPem).export({ type: "spki", format: "der" });
  pubRawB64Url = pubDer.subarray(pubDer.length - 32).toString("base64url");
} catch {
  return emitAndExit({ ok: false, stage: "device_identity", error: "invalid_device_identity", results: {} });
}

const calls = Array.isArray(spec.calls) ? spec.calls : [];
const expected = new Set(calls.map((c) => String(c.id)));
const results = {};
let done = false;
let connectSent = false;
let connected = false;
let ws = null;

function finish(obj) {
  if (done) return;
  done = true;
  clearTimeout(timer);
  try { if (ws) ws.close(); } catch {}
  emitAndExit(obj);
}

const timeoutMs = Math.max(250, Math.min(Number(spec.timeoutMs) || 10000, 25000));
const timer = setTimeout(() => {
  finish({ ok: false, stage: connected ? "rpc" : "connect", error: "TimeoutError", results });
}, timeoutMs);

try {
  ws = new WebSocket(spec.url);
} catch {
  return finish({ ok: false, stage: "connect", error: "invalid_ws_url", results });
}

ws.addEventListener("message", (ev) => {
  let msg;
  try { msg = JSON.parse(String(ev.data)); } catch { return; }
  if (msg.type === "event" && msg.event === "connect.challenge" && !connectSent) {
    connectSent = true;
    const nonce = String((msg.payload && msg.payload.nonce) || "");
    const signedAt = Date.now();
    const scopes = ["operator.read"];
    const payloadStr = [
      "v3", dev.deviceId, "gateway-client", "backend", "operator",
      scopes.join(","), String(signedAt), String(spec.token || ""), nonce, process.platform, ""
    ].join("|");
    let sig;
    try {
      sig = crypto.sign(null, Buffer.from(payloadStr, "utf8"), privKey).toString("base64url");
    } catch {
      finish({ ok: false, stage: "device_identity", error: "sign_failed", results });
      return;
    }
    ws.send(JSON.stringify({
      type: "req",
      id: "__connect__",
      method: "connect",
      params: {
        minProtocol: 4,
        maxProtocol: 4,
        client: { id: "gateway-client", version: "2026.7.1", platform: process.platform, mode: "backend" },
        role: "operator",
        scopes,
        auth: { token: String(spec.token || "") },
        device: { id: dev.deviceId, publicKey: pubRawB64Url, signature: sig, signedAt, nonce },
      },
    }));
    return;
  }
  if (msg.type === "res" && msg.id === "__connect__") {
    if (!msg.ok) {
      const code = (msg.error && (msg.error.code || msg.error.message)) || "connect_failed";
      finish({ ok: false, stage: "connect", error: String(code).slice(0, 120), results });
      return;
    }
    connected = true;
    if (expected.size === 0) {
      finish({ ok: true, results });
      return;
    }
    for (const c of calls) {
      ws.send(JSON.stringify({ type: "req", id: String(c.id), method: String(c.method), params: c.params || {} }));
    }
    return;
  }
  if (msg.type === "res" && expected.has(String(msg.id))) {
    const id = String(msg.id);
    if (msg.ok) {
      results[id] = { ok: true, payload: msg.payload === undefined ? {} : msg.payload };
    } else {
      const code = (msg.error && (msg.error.code || msg.error.message)) || "rpc_error";
      results[id] = { ok: false, error: String(code).slice(0, 120) };
    }
    if (Object.keys(results).length >= expected.size) {
      finish({ ok: true, results });
    }
  }
});

ws.addEventListener("error", () => {
  finish({ ok: false, stage: connected ? "rpc" : "connect", error: "ws_error", results });
});
ws.addEventListener("close", (ev) => {
  finish({ ok: false, stage: connected ? "rpc" : "connect", error: `ws_closed_${ev.code || 0}`, results });
});
})();
"""


def _openclaw_node_binary() -> Optional[str]:
    explicit = os.getenv("OPENCLAW_NODE_BIN", "").strip()
    if explicit and os.path.isfile(explicit) and os.access(explicit, os.X_OK):
        return explicit
    if os.path.isfile(_OPENCLAW_BUNDLED_NODE_BIN) and os.access(_OPENCLAW_BUNDLED_NODE_BIN, os.X_OK):
        return _OPENCLAW_BUNDLED_NODE_BIN
    return None


def _openclaw_adapter_device_identity_path() -> Path:
    explicit = os.getenv("OPENCLAW_DEVICE_IDENTITY_PATH", "").strip()
    if explicit:
        return Path(explicit)
    return Path.home() / ".openclaw" / "identity" / "device.json"


def _can_use_direct_gateway_ws_batch() -> bool:
    """True when production direct WS batching is safe and no test has patched _gateway_call."""
    if "_gateway_call" in _OPENCLAW_AGENT_PROVIDER.__dict__:
        return False
    if getattr(_OPENCLAW_AGENT_PROVIDER._gateway_call, "__func__", None) is not _ORIGINAL_PROVIDER_GATEWAY_CALL:
        return False
    if _OPENCLAW_AGENT_PROVIDER._run is not subprocess.run:
        return False
    if not _OPENCLAW_AGENT_PROVIDER._token:
        return False
    if _openclaw_node_binary() is None:
        return False
    return _openclaw_adapter_device_identity_path().is_file()


def _persona_gateway_ws_batch_call(
    calls: List[Tuple[str, str, Dict[str, Any]]],
    *,
    timeout_seconds: float = _PERSONA_GATEWAY_WS_BATCH_TIMEOUT_SECONDS,
) -> Dict[str, Any]:
    """Execute read-only OpenClaw Gateway RPCs over one authenticated WS connection."""
    node_bin = _openclaw_node_binary()
    if not node_bin:
        return {"ok": False, "stage": "runtime", "error": "node_unavailable", "results": {}}
    raw_url = (_OPENCLAW_AGENT_PROVIDER._gateway_url or "ws://openclaw-gateway:18789").strip()
    if raw_url.startswith("http://"):
        raw_url = "ws://" + raw_url[len("http://"):]
    elif raw_url.startswith("https://"):
        raw_url = "wss://" + raw_url[len("https://"):]
    spec = {
        "url": raw_url,
        "token": _OPENCLAW_AGENT_PROVIDER._token,
        "devicePath": str(_openclaw_adapter_device_identity_path()),
        "timeoutMs": int(max(0.25, float(timeout_seconds)) * 1000),
        "calls": [{"id": cid, "method": method, "params": params} for cid, method, params in calls],
    }
    try:
        proc = subprocess.run(
            [node_bin, "-e", _OPENCLAW_WS_BATCH_SCRIPT],
            input=json.dumps(spec, separators=(",", ":")),
            capture_output=True,
            text=True,
            timeout=max(1.0, float(timeout_seconds) + 2.0),
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "stage": "timeout", "error": "TimeoutExpired", "results": {}}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "stage": "runtime", "error": type(exc).__name__, "results": {}}
    try:
        parsed = json.loads(proc.stdout or "")
    except ValueError:
        return {"ok": False, "stage": "runtime", "error": f"node_exit_{proc.returncode}", "results": {}}
    if not isinstance(parsed, dict):
        return {"ok": False, "stage": "runtime", "error": "invalid_ws_response", "results": {}}
    return parsed


def _registered_mcp_server(config: dict, tool: str) -> Optional[str]:
    """Verify the stdio launch in the same Gateway's config.get, without exposing env."""
    mcp = config.get("mcp")
    servers = mcp.get("servers") if isinstance(mcp, dict) else None
    if not isinstance(servers, dict):
        return None
    server = MCP_TOOL_SERVERS[tool]
    entry = servers.get(server)
    flags = entry.get("env") if isinstance(entry, dict) else None
    if not isinstance(flags, dict):
        return None
    # The bundle truncates server names. A colliding registration invalidates this join.
    if any(key != server and re.sub(r"[^A-Za-z0-9_-]", "-", key.strip())[:30].lower() == server[:30]
           for key in servers):
        return None
    expected = build_governed_mcp_server_entry(server, flags)
    spec = GOVERNED_MCP_SERVERS[server]
    if (flags.get(spec["owner_approval_env"]) != "true"
            or not any(flags.get(flag) == "true" for flag in spec["activation_envs"])
            or set(flags) != set(expected["env"])
            or any(flags.get(k) not in (v, "__OPENCLAW_REDACTED__") for k, v in MCP_BROKER_REFS.items())
            or {**entry, "env": expected["env"]} != expected):
        return None
    return server


def _persona_gateway_catalog_get(agent_id: str, *, session_key: str = "") -> Dict[str, Any]:
    """Read live Gateway effective tool catalog via authenticated OpenClaw 2026.7.1 RPCs.

    Uses only genuine RPCs supported by the pinned deployed OpenClaw commit
    `2d2ddc43d0dcf71f31283d780f9fe9ff4cc04fe4`:
      - `config.get` for layered Gateway/plugin/agent/provider/sandbox policy and runner;
      - `tools.effective` (or `tools.catalog` when no session key is bound) for live tool
        inventory (`id`, `label`, `description`, `rawDescription`, `source`, `pluginId`/`channelId`);
      - `status` (best-effort) for live Gateway `runtimeVersion`.

    Upstream `2d2ddc43` `ToolsEffectiveEntrySchema` and `ToolCatalogEntrySchema` enforce
    `additionalProperties: false` and omit per-tool `parameters`/`schema_digest` and per-plugin
    `version`. Those fields intentionally remain `"unknown"` here (never synthesized from
    adapter constants or masked via a dead `tools.catalog` enrichment call). Preserving genuine
    `source` and `plugin_id` lets `PersonaToolBroker` merge verified session-bound runtime
    metadata for `pantheon-persona-tools`. Bundle MCP rows also require a checked stdio
    registration and independent tools/list evidence. Unverified identities remain unknown.

    In production, all three read-only RPCs are multiplexed over a single authenticated
    Gateway WS session (`_persona_gateway_ws_batch_call`, `operator.read` scope) so cold
    CLI bundle startups (9-12 s each) never exhaust broker/plugin call budgets (RC2 WP2.3).
    """
    from integrations.openclaw.persona_agent_sync import PERSONA_BROKERED_TOOLS

    default_deployed = os.getenv("OPENCLAW_GATEWAY_VERSION") or "unknown"
    gateway_digest = os.getenv("OPENCLAW_GATEWAY_IMAGE_DIGEST") or "unknown"

    rpc_method = "tools.effective" if session_key else "tools.catalog"
    rpc_params: Dict[str, Any] = (
        {"sessionKey": session_key, "agentId": agent_id}
        if session_key
        else {"agentId": agent_id, "includePlugins": True}
    )

    ws_batch: Optional[Dict[str, Any]] = None
    if _can_use_direct_gateway_ws_batch():
        ws_batch = _persona_gateway_ws_batch_call(
            [
                ("config.get", "config.get", {}),
                (rpc_method, rpc_method, rpc_params),
                ("status", "status", {}),
            ],
            timeout_seconds=_PERSONA_GATEWAY_WS_BATCH_TIMEOUT_SECONDS,
        )

    if ws_batch is not None:
        ws_results = ws_batch.get("results") if isinstance(ws_batch.get("results"), dict) else {}
        cfg_res = ws_results.get("config.get")
        if not isinstance(cfg_res, dict) or cfg_res.get("ok") is not True:
            err_label = (
                str(cfg_res.get("error") or "") if isinstance(cfg_res, dict) else ""
            ) or str(ws_batch.get("error") or "ws_unavailable")
            raise PersonaToolGatewayCatalogError(f"gateway_config_unavailable:{err_label}")
        snapshot = cfg_res.get("payload")
    else:
        try:
            snapshot = _OPENCLAW_AGENT_PROVIDER._gateway_call("config.get", timeout_seconds=8.0)
        except Exception as exc:  # noqa: BLE001
            raise PersonaToolGatewayCatalogError(f"gateway_config_unavailable:{type(exc).__name__}") from exc
    if not isinstance(snapshot, dict) or snapshot.get("valid") is not True:
        raise PersonaToolGatewayCatalogError("gateway_config_invalid")
    config = snapshot.get("config") if isinstance(snapshot.get("config"), dict) else {}
    agents_cfg = config.get("agents") if isinstance(config.get("agents"), dict) else {}
    entries = agents_cfg.get("list") if isinstance(agents_cfg.get("list"), list) else []
    matches = [item for item in entries if isinstance(item, dict) and str(item.get("id") or "") == agent_id]
    if len(matches) != 1:
        return {
            "status": "unavailable",
            "reason": "gateway_agent_not_found",
            "tools": [],
            "runner": "unknown",
            "deployed_version": default_deployed,
            "gateway_digest": gateway_digest,
        }
    entry = matches[0]

    def _extract_model(raw: Any) -> str:
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
        if isinstance(raw, dict):
            primary = str(raw.get("primary") or "").strip()
            if primary:
                return primary
        return ""

    defaults_cfg = agents_cfg.get("defaults") if isinstance(agents_cfg.get("defaults"), dict) else {}
    runner = _extract_model(entry.get("model")) or _extract_model(defaults_cfg.get("model")) or "unknown"

    # Query genuine live Gateway runtime tool inventory (`tools.effective` for a session,
    # `tools.catalog` only when no session key is provided).
    if ws_batch is not None:
        ws_results = ws_batch.get("results") if isinstance(ws_batch.get("results"), dict) else {}
        inv_res = ws_results.get(rpc_method)
        if not isinstance(inv_res, dict) or inv_res.get("ok") is not True:
            err_label = (
                str(inv_res.get("error") or "") if isinstance(inv_res, dict) else ""
            ) or str(ws_batch.get("error") or "ws_unavailable")
            return {
                "status": "unavailable",
                "reason": f"gateway_runtime_catalog_unavailable:{err_label}",
                "runner": runner,
                "deployed_version": default_deployed,
                "gateway_digest": gateway_digest,
                "tools": [],
            }
        runtime_payload = inv_res.get("payload")
    else:
        try:
            runtime_payload = _OPENCLAW_AGENT_PROVIDER._gateway_call(rpc_method, rpc_params, timeout_seconds=8.0)
        except Exception as exc:  # noqa: BLE001
            return {
                "status": "unavailable",
                "reason": f"gateway_runtime_catalog_unavailable:{type(exc).__name__}",
                "runner": runner,
                "deployed_version": default_deployed,
                "gateway_digest": gateway_digest,
                "tools": [],
            }

    # Read genuine live Gateway runtimeVersion from the existing `status` RPC (best-effort;
    # omitted/failed status leaves deployed_version at env fallback or "unknown" and core tool
    # version at "unknown").
    live_runtime_version = ""
    if ws_batch is not None:
        ws_results = ws_batch.get("results") if isinstance(ws_batch.get("results"), dict) else {}
        st_res = ws_results.get("status")
        status_payload = st_res.get("payload") if isinstance(st_res, dict) and st_res.get("ok") is True else None
        if isinstance(status_payload, dict):
            live_runtime_version = str(status_payload.get("runtimeVersion") or "").strip()
    else:
        try:
            status_payload = _OPENCLAW_AGENT_PROVIDER._gateway_call("status", timeout_seconds=5.0)
            if isinstance(status_payload, dict):
                live_runtime_version = str(status_payload.get("runtimeVersion") or "").strip()
        except Exception:  # noqa: BLE001 - best-effort; missing version remains "unknown" and fails closed
            live_runtime_version = ""

    deployed_version = live_runtime_version or default_deployed
    records = _extract_runtime_tool_records(runtime_payload, gateway_version=live_runtime_version)
    if records is None:
        return {
            "status": "unavailable",
            "reason": "gateway_runtime_catalog_invalid",
            "runner": runner,
            "deployed_version": deployed_version,
            "gateway_digest": gateway_digest,
            "tools": [],
        }

    plugins_cfg = config.get("plugins") if isinstance(config.get("plugins"), dict) else {}
    persona_plugin_enabled = _gateway_plugin_enabled(plugins_cfg, "pantheon-persona-tools")
    tools_out: List[Dict[str, Any]] = []
    for rec in records:
        tool_name = rec["name"]
        if not _gateway_tool_policy_allows(tool_name, config=config, agent_entry=entry, runner=runner):
            continue
        if (tool_name in PERSONA_BROKERED_TOOLS or tool_name == PERSONA_ACTION_EVIDENCE_SEGMENT_TOOL) and not persona_plugin_enabled:
            continue
        plugin_id = str(rec.get("plugin_id") or "").strip()
        if plugin_id and not _gateway_plugin_enabled(plugins_cfg, plugin_id):
            continue
        item_out: Dict[str, Any] = {
            "name": tool_name,
            "server_id": rec["server_id"],
            "schema_digest": rec["schema_digest"],
            "version": rec["version"],
            "source": rec["source"],
        }
        if rec.get("ambiguous"):
            item_out["ambiguous"] = True
        canonical = MCP_CANONICAL_NAMES.get(tool_name)
        if canonical and rec["source"] == "mcp" and plugin_id == "bundle-mcp":
            item_out["registered_server"] = _registered_mcp_server(config, canonical)
        if plugin_id:
            item_out["plugin_id"] = plugin_id
        if rec.get("description"):
            item_out["description"] = rec["description"]
        if isinstance(rec.get("schema"), dict):
            item_out["schema"] = rec["schema"]
        tools_out.append(item_out)

    return {
        "status": "ok",
        "runner": runner,
        "deployed_version": deployed_version,
        "gateway_digest": gateway_digest,
        "tools": tools_out,
    }


_PERSONA_TOOL_BROKER_CONFIG = PersonaToolBrokerConfig.from_env()
_PERSONA_TOOL_BROKER = PersonaToolBroker(
    _PERSONA_TOOL_BROKER_CONFIG,
    agent_lookup=_persona_agent_registry_lookup,
    memory_get=_persona_tool_http_memory_get(_PERSONA_TOOL_BROKER_CONFIG),
    capability_get=_persona_tool_http_capability_get(_PERSONA_TOOL_BROKER_CONFIG),
    action_evidence_get=_persona_tool_http_action_evidence_get(_PERSONA_TOOL_BROKER_CONFIG),
    gateway_catalog_get=_persona_gateway_catalog_get,
)
_PERSONA_TOOLS_INTERNAL_PREFIX = "/internal/persona-tools/v1"


@app.post(f"{_PERSONA_TOOLS_INTERNAL_PREFIX}/research-worker-descriptor", include_in_schema=False)
def persona_research_worker_descriptor(authorization: Optional[str] = Header(default=None)) -> JSONResponse:
    """Read-only stdio discovery, restricted to the enabled broker and its single RWG owner."""
    if not _PERSONA_TOOL_BROKER._authenticated(authorization):
        return JSONResponse(status_code=403, content={"error": "refused"})
    if not governed_mcp_activation()["pantheon-research-worker-gateway-mcp"]:
        return JSONResponse(status_code=404, content={"error": "disabled"})
    tool = _PERSONA_TOOL_BROKER.research_worker_descriptor()
    return JSONResponse(status_code=200, content={"tool": tool})


@app.post(f"{_PERSONA_TOOLS_INTERNAL_PREFIX}/call")
async def persona_tool_call(request: Request, authorization: Optional[str] = Header(default=None)) -> JSONResponse:
    """Internal endpoint for the gateway `pantheon-persona-tools` plugin (design H9).

    Authenticated by the plugin-config broker secret only. It resolves the calling
    agent to its persona, enforces the tool profile and run purpose, and is the sole
    holder of the memory credential. Not a new privileged route: it only reads one
    persona's own scope or records a proposal, and applies nothing.
    """
    try:
        body = await request.json()
    except ValueError:
        body = None
    response = await run_in_threadpool(_PERSONA_TOOL_BROKER.handle, authorization=authorization, body=body)
    return JSONResponse(status_code=response.status_code, content=response.body)


@app.post(f"{_PERSONA_TOOLS_INTERNAL_PREFIX}/authorize")
async def persona_tool_authorize(request: Request, authorization: Optional[str] = Header(default=None)) -> JSONResponse:
    """Pre-call check for the plugin's before_tool_call hook; no memory read, no call recorded."""
    try:
        body = await request.json()
    except ValueError:
        body = None
    response = await run_in_threadpool(
        _PERSONA_TOOL_BROKER.handle, authorization=authorization, body=body, authorize_only=True
    )
    return JSONResponse(status_code=response.status_code, content=response.body)


class PersonaToolRunRegistration(BaseModel):
    model_config = {"extra": "forbid"}

    persona_id: str = Field(min_length=1, max_length=120)
    purpose: str = Field(min_length=1, max_length=40)
    # The gateway session identity the dispatch will use (the OpenResponses `user` value
    # or the explicit session key); unique per run.
    session_user: str = Field(min_length=1, max_length=400)
    tenant_id: Optional[str] = Field(default=None, max_length=120)
    snapshot_id: Optional[str] = Field(default=None, max_length=160)
    profile_revision: Optional[str] = Field(default=None, max_length=160)


@app.post(f"{_AGENTS_API_PREFIX}/persona-tools/runs")
async def register_persona_tool_run(req: PersonaToolRunRegistration) -> JSONResponse:
    """Register one run's purpose before dispatch; calls from unregistered runs are refused."""
    if not _PERSONA_TOOL_BROKER_CONFIG.enabled:
        return JSONResponse(status_code=404, content={"status": "disabled", "error_code": "PERSONA_TOOL_BROKER_DISABLED"})
    try:
        run = await run_in_threadpool(
            _PERSONA_TOOL_BROKER.register_run,
            req.persona_id,
            req.purpose,
            req.session_user,
            tenant_id=req.tenant_id,
            snapshot_id=req.snapshot_id,
            profile_revision=req.profile_revision,
        )
    except PersonaToolBrokerRefusal as exc:
        return JSONResponse(status_code=exc.status_code, content={
            "status": "refused", "error_code": "PERSONA_TOOL_RUN_REFUSED", "reason": exc.reason, "message": exc.message})
    return JSONResponse(status_code=201, content={"status": "ok", "run": run})


@app.get(f"{_AGENTS_API_PREFIX}/persona-tools/runs/{{run_ref}}")
def read_persona_tool_run(run_ref: str) -> JSONResponse:
    """The per-run tool record (calls and recorded proposals) the daily-cycle controller reads."""
    record = _PERSONA_TOOL_BROKER.run_record(run_ref)
    if record is None:
        return JSONResponse(status_code=404, content={"status": "not_found", "error_code": "PERSONA_TOOL_RUN_NOT_FOUND"})
    return JSONResponse(status_code=200, content={"status": "ok", "record": record})


class PersonaChildAnnounceRequest(BaseModel):
    model_config = {"extra": "forbid"}

    event_type: Literal["announce", "subagent_spawned", "subagent_ended", "spawn_failed"] = "announce"
    parent_run_ref: str = Field(default="", max_length=160)
    child_run_id: str = Field(default="", max_length=160)
    result_id: str = Field(default="", max_length=160)
    case_ref: str = Field(default="", max_length=240)
    artifact_id: str = Field(default="", max_length=200)
    checksum: str = Field(default="", max_length=128)
    status: str = Field(default="completed", max_length=40)
    late: bool = False
    # Native OpenClaw 2026.7.1 subagent_spawned / subagent_ended / after_tool_call correlation fields
    child_session_key: str = Field(default="", max_length=400)
    requester_session_key: str = Field(default="", max_length=400)
    child_agent_id: str = Field(default="", max_length=160)
    spawn_tool_call_id: str = Field(default="", max_length=160)
    spawn_correlation_token: str = Field(default="", max_length=128)
    ticket_id: str = Field(default="", max_length=160)
    mode: str = Field(default="", max_length=40)
    label: str = Field(default="", max_length=200)
    outcome: str = Field(default="", max_length=40)
    reason: str = Field(default="", max_length=200)
    error: str = Field(default="", max_length=400)
    ended_at: Optional[float] = None


@app.post(f"{_PERSONA_TOOLS_INTERNAL_PREFIX}/child-announce")
async def persona_tool_child_announce(
    req: PersonaChildAnnounceRequest,
    authorization: Optional[str] = Header(default=None),
) -> JSONResponse:
    """Native child spawn/end/fail correlation and announce callback across 1h run TTL."""
    if not _PERSONA_TOOL_BROKER._authenticated(authorization):
        return JSONResponse(status_code=401, content={"error": "unauthorized", "reason": "invalid_broker_token"})
    try:
        if req.event_type == "spawn_failed":
            released = await run_in_threadpool(
                _PERSONA_TOOL_BROKER.release_failed_child_spawn,
                requester_session_key=req.requester_session_key,
                child_agent_id=req.child_agent_id,
                spawn_tool_call_id=req.spawn_tool_call_id,
                spawn_correlation_token=req.spawn_correlation_token,
                parent_run_ref=req.parent_run_ref,
                label=req.label,
                error=req.error,
            )
            return JSONResponse(status_code=200, content={"status": "ok", "delegation": released})
        if not req.child_run_id.strip():
            return JSONResponse(
                status_code=422,
                content={"error": "refused", "reason": "invalid_parameters", "message": "child_run_id is required"},
            )
        if req.event_type == "subagent_spawned":
            delegation = await run_in_threadpool(
                _PERSONA_TOOL_BROKER.correlate_native_child_spawn,
                child_run_id=req.child_run_id,
                child_session_key=req.child_session_key,
                requester_session_key=req.requester_session_key,
                child_agent_id=req.child_agent_id,
                spawn_tool_call_id=req.spawn_tool_call_id,
                spawn_correlation_token=req.spawn_correlation_token,
                parent_run_ref=req.parent_run_ref,
                mode=req.mode,
                label=req.label,
            )
            return JSONResponse(status_code=200, content={"status": "ok", "delegation": delegation})
        if req.event_type == "subagent_ended":
            receipt = await run_in_threadpool(
                _PERSONA_TOOL_BROKER.correlate_native_child_end,
                child_run_id=req.child_run_id,
                child_session_key=req.child_session_key,
                requester_session_key=req.requester_session_key,
                outcome=req.outcome or "ok",
                reason=req.reason,
                error=req.error,
                ended_at=req.ended_at,
                result_id=req.result_id,
                artifact_id=req.artifact_id,
                checksum=req.checksum,
                parent_run_ref=req.parent_run_ref,
                case_ref=req.case_ref,
                ticket_id=req.ticket_id,
                late=req.late,
            )
            return JSONResponse(status_code=200, content={"status": "ok", "announce": receipt})
        if not req.parent_run_ref.strip():
            return JSONResponse(
                status_code=422,
                content={"error": "refused", "reason": "invalid_parameters", "message": "parent_run_ref is required"},
            )
        receipt = await run_in_threadpool(
            _PERSONA_TOOL_BROKER.record_child_announce,
            req.parent_run_ref,
            child_run_id=req.child_run_id,
            result_id=req.result_id,
            case_ref=req.case_ref,
            artifact_id=req.artifact_id,
            checksum=req.checksum,
            status=req.status,
            late=req.late,
        )
    except PersonaToolBrokerRefusal as exc:
        return JSONResponse(status_code=exc.status_code, content={"error": "refused", "reason": exc.reason, "message": exc.message})
    return JSONResponse(status_code=200, content={"status": "ok", "announce": receipt})


@app.get(f"{_AGENTS_API_PREFIX}/persona-tools/delegations/recover")
def recover_persona_child_delegations(
    tenant_id: str,
    persona_id: str,
    case_ref: str,
) -> JSONResponse:
    """Durable same-case delegation recovery surviving across 1h run TTL and restarts."""
    if not (tenant_id.strip() and persona_id.strip() and case_ref.strip()):
        return JSONResponse(
            status_code=422,
            content={"status": "refused", "reason": "invalid_parameters", "message": "tenant_id, persona_id, and case_ref are required"},
        )
    result = _PERSONA_TOOL_BROKER.recover_case_delegations(
        tenant_id=tenant_id,
        persona_id=persona_id,
        case_ref=case_ref,
    )
    return JSONResponse(status_code=200, content={"status": "ok", "delegations": result})


# OpenClaw 2026.7.1 replaces args/resumeArgs wholesale from the cliBackends
# override, so the launch is verified as the registered defaults plus ToolSearch
# as the only built-in tool. Must match CLAUDE_TOOLSEARCH_BATCH in
# scripts/openclaw-configure-shared-model-pool.sh.
_CLAUDE_CLI_TOOLSEARCH_ARGS = [
    "-p", "--output-format", "stream-json", "--include-partial-messages", "--verbose",
    "--setting-sources", "user", "--allowedTools", "mcp__openclaw__*",
    "--disallowedTools", "ScheduleWakeup,CronCreate,Bash(run_in_background:true),Monitor",
    "--tools", "ToolSearch",
]
_CLAUDE_CLI_TOOLSEARCH_RESUME_ARGS = _CLAUDE_CLI_TOOLSEARCH_ARGS + ["--resume", "{sessionId}"]


def _assert_structured_gateway_policy(agent_id: str, *, deadline: float) -> None:
    """Read policy from the same authenticated Gateway as the HTTP turn.

    This is an administrative, read-only RPC, not an agent CLI turn. Never
    trust caller metadata, a local config mirror, or a cached successful probe.
    No public arbitrary-RPC route is added. Deny-all takes precedence over
    other tool profiles/allow lists in the pinned Gateway, and the claude-cli
    launch must offer no built-in tool other than ToolSearch.
    """
    try:
        snapshot = _OPENCLAW_AGENT_PROVIDER._gateway_call(
            # CLI startup is part of this read. An independent ten-second
            # cap can reject a healthy Gateway while the turn still has time.
            # The HTTP dispatch receives only what remains of this deadline.
            "config.get", timeout_seconds=deadline - time.monotonic(),
        )
    except GatewayOpenClawProviderError as exc:
        raise GatewayOpenClawProviderError(
            "Cannot verify native-tool denial on the extraction Gateway.",
            status_code=503, error_code="OPENCLAW_STRUCTURED_POLICY_UNAVAILABLE",
        ) from exc
    config = snapshot.get("config") if isinstance(snapshot, dict) else None
    agents = config.get("agents") if isinstance(config, dict) else None
    entries = agents.get("list") if isinstance(agents, dict) else None
    matches = ([item for item in entries if isinstance(item, dict) and item.get("id") == agent_id]
               if isinstance(entries, list) else [])
    tools = matches[0].get("tools") if len(matches) == 1 else None
    exec_cfg = tools.get("exec") if isinstance(tools, dict) else None
    exec_safe = (isinstance(exec_cfg, dict)
                 and exec_cfg.get("security") == "deny"
                 and exec_cfg.get("ask") == "always")
    defaults = agents.get("defaults") if isinstance(agents, dict) else None
    backends = defaults.get("cliBackends") if isinstance(defaults, dict) else None
    claude = backends.get("claude-cli") if isinstance(backends, dict) else None
    launch_limited = (isinstance(claude, dict)
                      and claude.get("command") in (None, "claude")
                      and claude.get("args") == _CLAUDE_CLI_TOOLSEARCH_ARGS
                      and claude.get("resumeArgs") == _CLAUDE_CLI_TOOLSEARCH_RESUME_ARGS)
    if (not isinstance(snapshot, dict) or snapshot.get("valid") is not True or not isinstance(tools, dict)
            or tools.get("deny") != ["*"] or not exec_safe or not launch_limited):
        raise GatewayOpenClawProviderError(
            "Extraction requires one verified Gateway agent with tools.deny=['*'] "
            "and a ToolSearch-only claude-cli launch.",
            status_code=503, error_code="OPENCLAW_STRUCTURED_POLICY_DENIED",
        )


@app.post(
    "/api/openclaw-adapter/assistant/providers/openclaw/invoke/stream",
    response_class=EventSourceResponse,
)
def invoke_openclaw_provider_stream(
    req: AssistantProviderInvokeRequest,
    x_operator_id: Optional[str] = Header(default=None, alias="X-Operator-Id"),
    x_trace_id: Optional[str] = Header(default=None, alias="X-Trace-Id"),
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
) -> Iterator[ServerSentEvent]:
    """Stream an OpenClaw agent turn as SSE via the gateway `POST /v1/responses`.

    Emits normalized events the BFF can relay verbatim to the console:
        data: {"type":"delta","text":"..."}
        data: {"type":"done","text":"...","elapsed_ms":N,"transport":"responses_http"}
        data: {"type":"error","error_code":"...","message":"..."}
        data: [DONE]
    User mode preserves the upstream agent session. Kernel debug/repair modes
    execute through the scoped Codex runtime and emit a terminal SSE event.
    """
    operator = (x_operator_id or "").strip()
    metadata = dict(req.metadata or {})
    mode = str(req.mode or "user").strip().lower() or "user"
    # Stable per-conversation session so multi-turn shares a warm agent
    # session. Derived from authenticated tenant/actor plus the caller's
    # conversation name so two callers cannot collide onto the same upstream
    # session by reusing the same caller-chosen session_user/session_id.
    session_user = derive_session_user(
        operator_id=operator, metadata=metadata
    )

    if not operator:
        yield ServerSentEvent(data={
            "type": "error", "error_code": "OPERATOR_REQUIRED",
            "message": "X-Operator-Id header is required for OpenClaw provider invocation.",
        })
        yield ServerSentEvent(raw_data="[DONE]")
        return
    metadata["operator_id"] = operator
    if x_trace_id:
        metadata.setdefault("trace_id", x_trace_id)
    if req.persona_admission is not None:
        admission_error = _persona_opinion_admission_error(
            req, idempotency_key=idempotency_key, mode=mode, metadata=metadata,
        )
        if admission_error is not None:
            _, content = admission_error
            yield ServerSentEvent(data={
                "type": "error",
                "error_code": content.get("error_code", "PERSONA_OPINION_ADMISSION_DENIED"),
                "message": content.get("message", "Persona opinion admission denied."),
            })
            yield ServerSentEvent(raw_data="[DONE]")
            return
    if delegates_kernel_mode_to_codex(mode):
        try:
            result = _invoke_codex_runtime(req, metadata=metadata, mode=mode)
            data = _delegated_codex_result_data(
                result,
                route="/api/openclaw-adapter/assistant/providers/openclaw/invoke/stream",
            )
            output = data["output"]
            event = {
                "type": "done",
                "text": _delegated_codex_text(output),
                "transport": "codex_runtime",
                "provider": data["provider"],
                "runtime": data["runtime"],
                "mode": data["mode"],
                "delegated_from": "openclaw",
            }
            for key in ("sandbox", "workspace_class"):
                if output.get(key) is not None:
                    event[key] = output[key]
            yield ServerSentEvent(data=event)
        except CodexProviderError as exc:
            yield ServerSentEvent(data={
                "type": "error",
                "error_code": exc.code,
                "message": str(exc),
                "status_code": exc.status_code,
            })
        except AssistantProviderRuntimeError as exc:
            yield ServerSentEvent(data={
                "type": "error",
                "error_code": exc.code,
                "message": str(exc),
                "status_code": 400,
            })
        yield ServerSentEvent(raw_data="[DONE]")
        return
    def upstream_stream():
        scoped_session = session_user
        if req.persona_admission is not None:
            scoped_session = derive_session_user(
                operator_id=operator, metadata=metadata,
                session_id=_persona_opinion_session_id(str(idempotency_key)),
            )
        return _OPENCLAW_AGENT_PROVIDER.stream(
            req.prompt,
            mode=mode,
            operator_id=operator,
            trace_id=x_trace_id,
            session_user=scoped_session,
            model=req.model,
            agent_id=req.agent_id,
            messages=req.messages,
            attachments=req.attachments,
            context_pack=req.context_pack,
        )

    try:
        if req.persona_admission is not None:
            events = _stream_persona_opinion_idempotently(
                req, idempotency_key=str(idempotency_key).strip(),
                operator_id=operator, stream_fn=upstream_stream,
            )
        else:
            events = upstream_stream()
        try:
            for evt in events:
                yield ServerSentEvent(data=evt)
        finally:
            close = getattr(events, "close", None)
            if close is not None:
                close()
    except (_PersonaOpinionInvocationConflict, _PersonaOpinionInvocationInDoubt) as exc:
        code = ("PERSONA_OPINION_IDEMPOTENCY_CONFLICT"
                if isinstance(exc, _PersonaOpinionInvocationConflict)
                else "PERSONA_OPINION_INVOCATION_IN_DOUBT")
        yield ServerSentEvent(data={
            "type": "error", "error_code": code, "message": str(exc), "status_code": 409,
        })
    except Exception as exc:  # noqa: BLE001
        yield ServerSentEvent(data={
            "type": "error", "error_code": "ADAPTER_STREAM_ERROR",
            "message": str(exc)[:200],
        })
    yield ServerSentEvent(raw_data="[DONE]")


class GatewayCronCallRequest(BaseModel):
    method: str
    params: Optional[Dict[str, Any]] = None
    timeout_seconds: Optional[float] = None


def _invoke_gateway_cron_call(
    method: str,
    params: Optional[Dict[str, Any]] = None,
    *,
    timeout_seconds: Optional[float] = None,
) -> Dict[str, Any]:
    if timeout_seconds is not None:
        return _OPENCLAW_AGENT_PROVIDER.gateway_cron_call(
            method,
            params,
            timeout_seconds=timeout_seconds,
        )
    return _OPENCLAW_AGENT_PROVIDER.gateway_cron_call(method, params)


_PERSONA_CRON_CATALOG: Dict[str, Dict[str, str]] = {
    "pantheon.persona.daily-cycle": {
        "schedule": "0 10 * * 1-5",
        "policy_id": "oc002.cron.persona-daily-cycle",
        "upstream_entrypoint": "persona.daily-cycle",
    },
    "pantheon.ingest": {
        "schedule": "0 */6 * * *",
        "policy_id": "oc002.cron.ingest",
        "upstream_entrypoint": "research.ingest",
    },
    "pantheon.review": {
        "schedule": "15 7 * * 1-5",
        "policy_id": "oc002.cron.review",
        "upstream_entrypoint": "governance.review",
    },
    "pantheon.retrain": {
        "schedule": "0 2 * * 1-5",
        "policy_id": "oc002.cron.retrain",
        "upstream_entrypoint": "learning.retrain",
    },
    "pantheon.deploy": {
        "schedule": "*/15 * * * *",
        "policy_id": "oc002.cron.deploy",
        "upstream_entrypoint": "deployment.plan",
    },
    "pantheon.persona.first-evaluation": {
        "schedule": "*/15 * * * *",
        "policy_id": "oc002.cron.persona-first-evaluation",
        "upstream_entrypoint": "evaluation.persona.first",
    },
}


def _canonical_persona_cron_job_name(workflow_id: str, persona_id: str) -> str:
    workflow_slug = re.sub(r"[^a-z0-9]+", "-", workflow_id.lower()).strip("-")
    persona_slug = re.sub(r"[^a-z0-9]+", "-", persona_id.lower()).strip("-")
    prefix = f"pantheon-{workflow_slug}-"
    budget = 60 - len(prefix)
    if len(persona_slug) > budget:
        digest = hashlib.sha1(persona_slug.encode("utf-8")).hexdigest()[:8]
        keep = max(0, budget - len(digest) - 1)
        persona_slug = f"{persona_slug[:keep]}-{digest}"
    return f"{prefix}{persona_slug}"


def _pantheon_persona_cron_owner(job: Dict[str, Any]) -> Optional[tuple[str, str]]:
    """Return a validated Pantheon persona/workflow owner key for a cron row."""

    name = job.get("name")
    payload = job.get("payload")
    if not isinstance(name, str) or not name.startswith("pantheon-"):
        return None
    if not isinstance(payload, dict) or payload.get("kind") != "systemEvent":
        return None
    text = payload.get("text")
    if not isinstance(text, str):
        return None
    try:
        event = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(event, dict) or event.get("kind") != "pantheon.workflow.dispatch":
        return None
    persona_id = event.get("persona_id")
    workflow_id = event.get("workflow_id")
    if not isinstance(persona_id, str) or not persona_id.strip():
        return None
    if not isinstance(workflow_id, str) or not workflow_id.startswith("pantheon."):
        return None
    return persona_id, workflow_id


def _is_well_formed_persona_cron_job(job: Dict[str, Any]) -> bool:
    """Validate the complete adapter-owned Persona cron envelope."""

    owner = _pantheon_persona_cron_owner(job)
    payload = job.get("payload")
    schedule = job.get("schedule")
    delivery = job.get("delivery")
    if owner is None or not isinstance(payload, dict):
        return False
    try:
        event = json.loads(str(payload.get("text") or ""))
    except (TypeError, ValueError):
        return False
    if not isinstance(event, dict):
        return False
    persona_id, workflow_id = owner
    contract = _PERSONA_CRON_CATALOG.get(workflow_id)
    if contract is None:
        return False
    return bool(
        job.get("name")
        == _canonical_persona_cron_job_name(workflow_id, persona_id)
        and job.get("enabled") is True
        and job.get("deleteAfterRun") is False
        and isinstance(schedule, dict)
        and schedule.get("kind") == "cron"
        and schedule.get("expr") == contract["schedule"]
        and job.get("sessionTarget") == "main"
        and job.get("wakeMode") == "next-heartbeat"
        and (delivery is None or delivery == {"mode": "none"})
        and event.get("request_id")
        == f"persona-provisioning:{persona_id}:{workflow_id}"
        and event.get("policy_id") == contract["policy_id"]
        and event.get("upstream_entrypoint") == contract["upstream_entrypoint"]
    )


def _assert_persona_owned_cron_call(
    method: str,
    params: Optional[Dict[str, Any]],
    *,
    deadline: Optional[float] = None,
) -> None:
    """Fence the proxy to the Persona namespace and its required RPC subset."""

    request_params = params if isinstance(params, dict) else {}
    if method == "cron.list":
        return
    if method == "cron.add":
        if not _is_well_formed_persona_cron_job(request_params):
            raise GatewayOpenClawProviderError(
                "cron.add requires a complete Pantheon persona-owned job envelope.",
                status_code=403,
                error_code="OPENCLAW_CRON_TARGET_FORBIDDEN",
            )
        return
    if method == "cron.runs":
        if (set(request_params) - {"id", "limit", "offset"}
                or type(request_params.get("limit", 100)) is not int
                or not 1 <= request_params.get("limit", 100) <= 100
                or type(request_params.get("offset", 0)) is not int
                or request_params.get("offset", 0) < 0):
            raise GatewayOpenClawProviderError(
                "cron.runs requires a bounded persona job read.",
                status_code=403, error_code="OPENCLAW_CRON_TARGET_FORBIDDEN",
            )
    if method not in {"cron.update", "cron.remove", "cron.runs"}:
        raise GatewayOpenClawProviderError(
            f"{method} is outside the Persona cron proxy contract.",
            status_code=403,
            error_code="OPENCLAW_CRON_TARGET_FORBIDDEN",
        )
    target_id = request_params.get("id")
    if not isinstance(target_id, str) or not target_id.strip():
        raise GatewayOpenClawProviderError(
            f"{method} requires a non-empty Pantheon persona cron job id.",
            status_code=403,
            error_code="OPENCLAW_CRON_TARGET_FORBIDDEN",
        )

    matches: list[Dict[str, Any]] = []
    offset = 0
    seen_offsets: set[int] = set()
    while True:
        if offset in seen_offsets:
            raise GatewayOpenClawProviderError(
                "cron.list returned a pagination cycle while authorizing a mutation.",
                status_code=503,
                error_code="OPENCLAW_CRON_AUTHORIZATION_UNAVAILABLE",
            )
        seen_offsets.add(offset)
        remaining: Optional[float] = None
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise GatewayOpenClawProviderError(
                    "cron.list timed out while authorizing a mutation.",
                    status_code=503,
                    error_code="OPENCLAW_CRON_AUTHORIZATION_UNAVAILABLE",
                )
        try:
            listing = _invoke_gateway_cron_call(
                "cron.list",
                {"limit": 200, "offset": offset},
                timeout_seconds=remaining,
            )
        except GatewayOpenClawProviderError as exc:
            raise GatewayOpenClawProviderError(
                f"cron.list failed while authorizing a mutation: {exc.message}",
                status_code=503,
                error_code="OPENCLAW_CRON_AUTHORIZATION_UNAVAILABLE",
            ) from exc

        if deadline is not None and time.monotonic() > deadline:
            raise GatewayOpenClawProviderError(
                "cron.list timed out while authorizing a mutation.",
                status_code=503,
                error_code="OPENCLAW_CRON_AUTHORIZATION_UNAVAILABLE",
            )

        jobs = listing.get("jobs") if isinstance(listing, dict) else None
        if not isinstance(jobs, list):
            raise GatewayOpenClawProviderError(
                "cron.list returned an invalid payload while authorizing a mutation.",
                status_code=503,
                error_code="OPENCLAW_CRON_AUTHORIZATION_UNAVAILABLE",
            )
        matches.extend(
            job
            for job in jobs
            if isinstance(job, dict) and job.get("id") == target_id
        )
        if not listing.get("hasMore"):
            break
        next_offset = listing.get("nextOffset", offset + len(jobs))
        if not isinstance(next_offset, int) or next_offset < 0:
            raise GatewayOpenClawProviderError(
                "cron.list returned an invalid offset while authorizing a mutation.",
                status_code=503,
                error_code="OPENCLAW_CRON_AUTHORIZATION_UNAVAILABLE",
            )
        offset = next_offset

    if len(matches) != 1:
        raise GatewayOpenClawProviderError(
            f"{method} target is not one authoritative Pantheon persona cron row.",
            status_code=403,
            error_code="OPENCLAW_CRON_TARGET_FORBIDDEN",
        )
    current_owner = _pantheon_persona_cron_owner(matches[0])
    if method == "cron.runs" and (
        current_owner is None
        or current_owner[1] != "pantheon.persona.daily-cycle"
        or not _is_well_formed_persona_cron_job(matches[0])
    ):
        raise GatewayOpenClawProviderError(
            "cron.runs is restricted to an exact persona daily-cycle job.",
            status_code=403, error_code="OPENCLAW_CRON_TARGET_FORBIDDEN",
        )
    reserved_name = str(matches[0].get("name") or "").startswith("pantheon-")
    if current_owner is None and not (method == "cron.remove" and reserved_name):
        raise GatewayOpenClawProviderError(
            f"{method} target is outside the Pantheon persona cron namespace.",
            status_code=403,
            error_code="OPENCLAW_CRON_TARGET_FORBIDDEN",
        )

    if method == "cron.update":
        patch = request_params.get("patch")
        if not isinstance(patch, dict):
            raise GatewayOpenClawProviderError(
                "cron.update requires a complete Pantheon persona-owned patch.",
                status_code=403,
                error_code="OPENCLAW_CRON_TARGET_FORBIDDEN",
            )
        patched_owner = _pantheon_persona_cron_owner(patch)
        if (
            current_owner is None
            or patched_owner != current_owner
            or not _is_well_formed_persona_cron_job(patch)
        ):
            raise GatewayOpenClawProviderError(
                "cron.update cannot change or erase the Pantheon persona cron owner key.",
                status_code=403,
                error_code="OPENCLAW_CRON_TARGET_FORBIDDEN",
            )


@app.post("/api/openclaw-adapter/gateway/cron")
def gateway_cron_call(
    req: GatewayCronCallRequest,
) -> JSONResponse:
    """Proxy a whitelisted `cron.*` gateway RPC through the adapter.

    The BFF persona OODA-loop cron registrar cannot reach the gateway directly
    (no docker socket, no openclaw binary in the BFF image). The adapter has the
    openclaw CLI + ws:// reachability, so it registers/inspects the recurring
    persona OODA cron jobs on the BFF's behalf. Only `cron.*` methods are allowed.
    """
    try:
        parsed_body_timeout: Optional[float] = None
        if req.timeout_seconds is not None:
            try:
                parsed_body_timeout = float(req.timeout_seconds)
            except (TypeError, ValueError):
                pass

        effective_timeout = parsed_body_timeout
        deadline = (time.monotonic() + effective_timeout) if effective_timeout is not None else None

        _assert_persona_owned_cron_call(req.method, req.params, deadline=deadline)

        remaining_timeout: Optional[float] = None
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise GatewayOpenClawProviderError(
                    f"schedule deadline exceeded before {req.method}",
                    status_code=504,
                    error_code="OPENCLAW_GATEWAY_TIMEOUT",
                )
            remaining_timeout = remaining

        result = _invoke_gateway_cron_call(req.method, req.params, timeout_seconds=remaining_timeout)
        if deadline is not None and time.monotonic() > deadline:
            raise GatewayOpenClawProviderError(
                f"schedule deadline exceeded after {req.method}",
                status_code=504,
                error_code="OPENCLAW_GATEWAY_TIMEOUT",
            )
        if req.method == "cron.list" and isinstance(result, dict):
            jobs = result.get("jobs")
            if isinstance(jobs, list):
                result = {
                    **result,
                    "jobs": [
                        job
                        for job in jobs
                        if isinstance(job, dict)
                        and isinstance(job.get("name"), str)
                        and job["name"].startswith("pantheon-")
                    ],
                }
    except GatewayOpenClawProviderError as exc:
        return JSONResponse(
            status_code=exc.status_code if exc.status_code in (403, 503, 504) else 200,
            content={"status": "error", "error_code": exc.error_code, "message": exc.message},
        )
    return JSONResponse(status_code=200, content={"status": "ok", "data": result})


class ClaudeInvokeRequest(BaseModel):
    prompt: str
    mode: str = "user"
    context_pack: Optional[Dict[str, Any]] = None


@app.post("/api/openclaw-adapter/assistant/claude/invoke")
def invoke_claude_provider(
    req: ClaudeInvokeRequest,
    x_operator_id: Optional[str] = Header(default=None, alias="X-Operator-Id"),
) -> JSONResponse:
    """Invoke Claude Code CLI through the mounted service-user CLAUDE_CONFIG_DIR.

    Returns a structured result.  Degraded outcomes (missing binary, missing
    auth, timeout, malformed output) produce HTTP 200 with status=degraded so
    callers can apply deterministic fallback rather than treating them as
    transport errors.

    Operators must supply X-Operator-Id; unauthenticated callers are rejected.
    """
    if not x_operator_id:
        return JSONResponse(
            status_code=401,
            content={
                "status": "provider_error",
                "error_code": "OPERATOR_REQUIRED",
                "message": "X-Operator-Id header is required for Claude provider invocation.",
            },
        )
    result: ClaudeProviderResult = _CLAUDE_PROVIDER.invoke(
        req.prompt,
        mode=req.mode,
        context_pack=req.context_pack,
    )
    return JSONResponse(status_code=200, content=result.to_dict())


# ---------------------------------------------------------------------------
# Governed Persona agent reconciliation
# ---------------------------------------------------------------------------


_OPENCLAW_AGENT_STATE_DIR = Path(
    os.getenv("PANTHEON_OPENCLAW_GATEWAY_STATE_DIR", "/home/node/.openclaw")
).resolve()
_OPENCLAW_AGENT_WORKSPACE_ROOT = (_OPENCLAW_AGENT_STATE_DIR / "workspaces").resolve()
_OPENCLAW_AGENT_IDEMPOTENCY_DB = Path(
    os.getenv(
        "PANTHEON_OPENCLAW_AGENT_IDEMPOTENCY_DB",
        "/root/.openclaw/pantheon-agent-ensure.sqlite3",
    )
).resolve()
_FORBIDDEN_SERVANT_CAPABILITIES = frozenset(
    {"runtimebinding", "brokerorder", "capitalbinding"}
)
_ALLOWED_SERVANT_CAPABILITIES = frozenset({"personaopinion"})
_PERSONA_OPINION_AGENT_PREFIX = "persona-opinion-"
_PERSONA_OPINION_ENVIRONMENTS = frozenset({"analysis", "research", "shadow", "paper"})


class OpenClawAgentCapabilitySnapshot(BaseModel):
    model_config = {"extra": "forbid"}

    allowed_capabilities: List[str]
    persona_class: str


class OpenClawAgentEnsureRequest(BaseModel):
    model_config = {"extra": "forbid"}

    persona_registry_ref: str
    workspace_ref: str
    capability_snapshot: OpenClawAgentCapabilitySnapshot


class OpenClawPersonaOpinionEnsureRequest(BaseModel):
    """Frozen Persona/version/capability admission for an advice-only agent."""

    model_config = {"extra": "forbid"}

    persona_id: str
    tenant_id: str
    persona_version: str
    agent_id: str
    workspace_ref: str
    capability_snapshot_id: str
    allowed_capabilities: List[str]
    environment_ceiling: str
    requested_environment: str
    execution_authority: str
    display_name: str
    mandate: Optional[str] = None
    archetype: Optional[str] = None
    strategy_family: Optional[str] = None
    traits: Dict[str, Any] = Field(default_factory=dict)
    model_routing: Optional[Dict[str, Any]] = None

    @model_validator(mode="after")
    def validate_exact_admission(self) -> "OpenClawPersonaOpinionEnsureRequest":
        _validate_persona_opinion_admission(self.model_dump(mode="json"))
        return self


class OpenClawTradingPersonaEnsureRequest(BaseModel):
    """Registry record of one persona to reconcile into its own agent.

    The harness (``metadata.persona_harness``) travels with the Persona owner
    record and is validated by the shared SOUL renderer; it is never invented.
    ``profile_scope`` defaults closed to ``ordinary``; ``research_readonly``
    requires an explicitly opted-in ``research_only`` persona with
    ``execution_authority='none'`` and live Persona owner authorization.
    """

    model_config = {"extra": "forbid"}

    persona: Dict[str, Any]
    workspace_ref: str
    model_routing: Optional[Dict[str, Any]] = None
    profile_scope: Literal["ordinary", "research_readonly", "research_child"] = "ordinary"
    snapshot_id: Optional[str] = Field(default=None, min_length=1, max_length=160)

    @model_validator(mode="after")
    def validate_trading_persona(self) -> "OpenClawTradingPersonaEnsureRequest":
        persona_id = str(self.persona.get("persona_id") or self.persona.get("id") or "").strip()
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", persona_id):
            raise ValueError("trading persona id is not a canonical agent id")
        if persona_id.startswith(("agora-servant-", _PERSONA_OPINION_AGENT_PREFIX)) or persona_id == "main":
            raise ValueError("trading persona agent cannot reuse a servant, opinion or main agent id")
        if self.profile_scope == "research_child":
            expected = (_OPENCLAW_AGENT_WORKSPACE_ROOT / "research-child" / persona_id).resolve()
        else:
            expected = (_OPENCLAW_AGENT_WORKSPACE_ROOT / persona_id).resolve()
        workspace = Path(str(self.workspace_ref or "").strip()).resolve()
        if workspace != expected or _OPENCLAW_AGENT_WORKSPACE_ROOT not in workspace.parents:
            raise ValueError("workspace_ref does not match the trading persona agent")
        persona_meta = self.persona.get("metadata") if isinstance(self.persona.get("metadata"), dict) else {}
        if self.profile_scope == "ordinary":
            if persona_meta.get("research_readonly_enabled") is True:
                raise ValueError("research_readonly persona cannot be provisioned with ordinary trading profile")
            return self
        if self.profile_scope == "research_child":
            if not str(self.persona.get("tenant_id") or "").strip():
                raise ValueError("research_child ensure requires an explicit persona tenant_id")
            return self
        from services.control_plane.persona.persona_policy_resolver import non_trading_identity_source

        if not str(self.persona.get("tenant_id") or "").strip():
            raise ValueError("research_readonly ensure requires an explicit persona tenant_id")
        if str(self.persona.get("lifecycle_state") or "") != "research_only":
            raise ValueError("research_readonly ensure requires lifecycle_state='research_only'")
        if str(self.persona.get("status") or "active") != "active":
            raise ValueError("research_readonly ensure requires status='active'")
        if (
            persona_meta.get("research_readonly_enabled") is not True
            or str(persona_meta.get("execution_authority") or "").strip() != "none"
        ):
            raise ValueError(
                "research_readonly ensure requires metadata.research_readonly_enabled=true and execution_authority='none'"
            )
        if non_trading_identity_source(self.persona) is not None:
            raise ValueError("research_readonly ensure rejects consult_panel and agora_servant personas")
        return self


def _normalized_capability(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").strip().lower())


def _persona_opinion_agent_id(
    tenant_id: str,
    persona_id: str,
    persona_version: str,
    capability_snapshot_id: str,
    requested_environment: str,
) -> str:
    digest = hashlib.sha256(
        f"{tenant_id}\0{persona_id}\0{persona_version}\0{capability_snapshot_id}\0{requested_environment}".encode("utf-8")
    ).hexdigest()[:24]
    return f"{_PERSONA_OPINION_AGENT_PREFIX}{digest}"


def _validate_persona_opinion_admission(admission: Dict[str, Any]) -> None:
    tenant_id = str(admission.get("tenant_id") or "").strip()
    persona_id = str(admission.get("persona_id") or "").strip()
    persona_version = str(admission.get("persona_version") or "").strip()
    snapshot_id = str(admission.get("capability_snapshot_id") or "").strip()
    agent_id = str(admission.get("agent_id") or "").strip()
    requested_environment = str(admission.get("requested_environment") or "").strip()
    if not tenant_id or not persona_id or not persona_version or not snapshot_id:
        raise ValueError("Tenant, Persona id, version, and capability snapshot are required")
    expected_agent_id = _persona_opinion_agent_id(
        tenant_id, persona_id, persona_version, snapshot_id, requested_environment
    )
    if agent_id != expected_agent_id:
        raise ValueError("agent_id does not match the frozen Persona admission")
    if admission.get("allowed_capabilities") != ["persona_opinion"]:
        raise ValueError("Persona opinion admission must grant exactly persona_opinion")
    if str(admission.get("execution_authority") or "") != "none":
        raise ValueError("Persona opinion admission must have execution_authority=none")
    ceiling = str(admission.get("environment_ceiling") or "")
    if ceiling not in _PERSONA_OPINION_ENVIRONMENTS:
        raise ValueError("Persona opinion admission exceeds the advisory environment ceiling")
    environment_order = ("analysis", "research", "shadow", "paper")
    if requested_environment not in environment_order or environment_order.index(requested_environment) > environment_order.index(ceiling):
        raise ValueError("Requested environment exceeds the Persona advisory ceiling")
    expected_workspace = (_OPENCLAW_AGENT_WORKSPACE_ROOT / agent_id).resolve()
    workspace = Path(str(admission.get("workspace_ref") or "").strip()).resolve()
    if workspace != expected_workspace or _OPENCLAW_AGENT_WORKSPACE_ROOT not in workspace.parents:
        raise ValueError("workspace_ref does not match the frozen Persona agent")
    if admission.get("model_routing") is not None:
        raw_routing = admission.get("model_routing")
        if not isinstance(raw_routing, dict):
            raise ValueError("model_routing must be a mapping when supplied")
        desired_agent_spec(
            {
                "persona_id": agent_id,
                "name": str(admission.get("display_name") or agent_id),
                "workspace_ref": str(workspace),
            },
            route_policy=raw_routing,
        )


def _servant_agent_request(req: OpenClawAgentEnsureRequest) -> Dict[str, Any]:
    registry_ref = str(req.persona_registry_ref or "").strip()
    if not registry_ref.startswith("persona:"):
        raise ValueError("persona_registry_ref must use the persona:<id> form")
    persona_id = registry_ref.removeprefix("persona:").strip()
    if not re.fullmatch(r"agora-servant-[0-9a-f]{20}", persona_id):
        raise ValueError("persona_registry_ref is not a canonical Agora servant id")
    if req.capability_snapshot.persona_class != "agora_servant":
        raise ValueError("agent ensure is restricted to agora_servant personas")

    requested_capabilities = req.capability_snapshot.allowed_capabilities
    capabilities = {
        _normalized_capability(capability) for capability in requested_capabilities
    }
    if capabilities & _FORBIDDEN_SERVANT_CAPABILITIES:
        raise ValueError(
            "servant capability snapshot cannot grant runtime, broker, or capital binding"
        )
    if (
        requested_capabilities != ["persona_opinion"]
        or capabilities != _ALLOWED_SERVANT_CAPABILITIES
    ):
        raise ValueError("servant capability snapshot must be exactly persona_opinion")

    expected_workspace = (_OPENCLAW_AGENT_WORKSPACE_ROOT / persona_id).resolve()
    workspace = Path(str(req.workspace_ref or "").strip()).resolve()
    if workspace != expected_workspace or _OPENCLAW_AGENT_WORKSPACE_ROOT not in workspace.parents:
        raise ValueError("workspace_ref is outside the governed Persona workspace root")

    return {
        "persona_id": persona_id,
        "name": "Agora Servant",
        "archetype": "agora_servant",
        "mandate": "user_private_agora_servant",
        "strategy_family": "agora_servant",
        "lifecycle_state": "draft",
        "risk_level": "low",
        "traits": {
            "decision_style": "operator-guided",
            "hard_rules": "no runtime binding, broker order, or capital binding authority",
            "persona_voice": "concise, evidence-grounded",
        },
        "workspace_ref": str(workspace),
        "metadata": {
            "persona_class": "agora_servant",
            "execution_authority": "none",
            "allowed_capabilities": ["persona_opinion"],
        },
    }


_DIRECT_READ_CONFIG_PATHS = (
    "agents.list",
    "agents.defaults.model",
    "agents.defaults.models",
    "tools.toolSearch",
)


def _try_direct_gateway_state_read(args: List[str]) -> "Optional[subprocess.CompletedProcess[str]]":
    """Serve the 5 pure read-only queries from mounted openclaw.json; None -> use the CLI.

    Fails closed: any other command, or a missing/unparseable/$include/${...} source,
    returns None so the caller spawns the real subprocess.
    """
    payload: Any
    if list(args) == ["openclaw", "agents", "list", "--json"]:
        agents = _read_gateway_state_agents_list_direct()
        if agents is None:
            return None
        payload = {"agents": agents}
    elif (
        len(args) == 5
        and list(args[:3]) == ["openclaw", "config", "get"]
        and args[3] in _DIRECT_READ_CONFIG_PATHS
        and args[4] == "--json"
    ):
        node: Any = _read_gateway_state_config_direct()
        for part in args[3].split("."):
            if not isinstance(node, dict) or "$include" in node or part not in node:
                return None
            node = node[part]
        if _config_requires_openclaw_cli(node):
            return None
        payload = node
    else:
        return None
    return subprocess.CompletedProcess(args, 0, stdout=json.dumps(payload), stderr="")


def _gateway_state_agent_runner(args: List[str]) -> "subprocess.CompletedProcess[str]":
    if args == ["openclaw", "config", "get", "mcp.servers", "--json"]:
        # CLI config get resolves and redacts values. Reconciliation must compare the raw
        # references and preserve unrelated entries without writing back redaction markers.
        direct_config = _read_gateway_state_config_direct()
        mcp = direct_config.get("mcp", {}) if direct_config is not None else None
        if not isinstance(mcp, dict) or "$include" in mcp:
            raise RuntimeError("gateway_mcp_raw_config_unavailable")
        servers = checked_mcp_servers(mcp.get("servers", {}))
        if "$include" in servers:
            raise RuntimeError("gateway_mcp_raw_config_unavailable")
        return subprocess.CompletedProcess(args, 0, json.dumps(servers), "")
    direct = _try_direct_gateway_state_read(args)
    if direct is not None:
        return direct
    env = dict(os.environ)
    env["OPENCLAW_STATE_DIR"] = str(_OPENCLAW_AGENT_STATE_DIR)
    env["HOME"] = str(_OPENCLAW_AGENT_STATE_DIR.parent)
    return subprocess.run(
        args,
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
        user=1000,
        group=1000,
        check=False,
    )


_DEFAULT_GATEWAY_STATE_AGENT_RUNNER = _gateway_state_agent_runner


_PERSONA_OPINION_RUNTIME_POLICY = {
    "tools": {"allow": [], "deny": ["*"], "exec": {"security": "deny", "ask": "always"}},
    "skills": [],
    "memorySearch": {
        "enabled": False,
        "sources": [],
        "experimental": {"sessionMemory": False},
        "sync": {"onSessionStart": False, "onSearch": False, "watch": False},
    },
    "contextInjection": "never",
}


def _bounded_float_env(name: str, default: float, *, minimum: float, maximum: float) -> float:
    try:
        value = float(os.getenv(name, str(default)).strip())
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(value, maximum))


_PERSONA_OPINION_AGENT_READY_TIMEOUT_SECONDS = _bounded_float_env(
    "PANTHEON_PERSONA_OPINION_AGENT_READY_TIMEOUT_SECONDS",
    15.0,
    minimum=0.1,
    maximum=60.0,
)
_PERSONA_OPINION_AGENT_READY_POLL_SECONDS = _bounded_float_env(
    "PANTHEON_PERSONA_OPINION_AGENT_READY_POLL_SECONDS",
    0.25,
    minimum=0.01,
    maximum=1.0,
)


class _PersonaOpinionAgentNotReady(RuntimeError):
    pass


def _live_persona_opinion_agent(
    agent_id: str,
    *,
    timeout_seconds: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    return next(
        (
            item
            for item in _OPENCLAW_AGENT_PROVIDER.gateway_agents_list(
                timeout_seconds=timeout_seconds,
            )
            if str(item.get("id") or "") == agent_id
        ),
        None,
    )


def _require_live_persona_opinion_agent(
    agent_id: str,
    *,
    timeout_seconds: Optional[float] = None,
) -> Dict[str, Any]:
    effective_timeout = (
        _PERSONA_OPINION_AGENT_READY_TIMEOUT_SECONDS
        if timeout_seconds is None
        else timeout_seconds
    )
    try:
        agent = _live_persona_opinion_agent(
            agent_id,
            timeout_seconds=effective_timeout,
        )
    except GatewayOpenClawProviderError as exc:
        if exc.error_code != "OPENCLAW_GATEWAY_TIMEOUT":
            raise
        raise _PersonaOpinionAgentNotReady(
            f"Governed Persona agent {agent_id} live visibility probe exhausted its bounded budget."
        ) from exc
    if agent is None:
        raise _PersonaOpinionAgentNotReady(
            f"Governed Persona agent {agent_id} is not visible in the live OpenClaw gateway registry."
        )
    return agent


def _wait_for_live_persona_opinion_agent(
    agent_id: str,
    *,
    timeout_seconds: Optional[float] = None,
    poll_seconds: Optional[float] = None,
    clock: Any = time.monotonic,
    sleeper: Any = time.sleep,
) -> Dict[str, Any]:
    """Bound config reconciliation on the gateway's live agent registry."""

    timeout = (
        _PERSONA_OPINION_AGENT_READY_TIMEOUT_SECONDS
        if timeout_seconds is None
        else max(0.0, float(timeout_seconds))
    )
    poll = (
        _PERSONA_OPINION_AGENT_READY_POLL_SECONDS
        if poll_seconds is None
        else max(0.001, float(poll_seconds))
    )
    deadline = clock() + timeout
    while True:
        remaining = deadline - clock()
        if remaining <= 0:
            raise _PersonaOpinionAgentNotReady(
                f"Governed Persona agent {agent_id} was not visible in the live OpenClaw gateway "
                f"registry within {timeout:g} seconds."
            )
        try:
            agent = _live_persona_opinion_agent(
                agent_id,
                timeout_seconds=remaining,
            )
        except GatewayOpenClawProviderError as exc:
            if exc.error_code != "OPENCLAW_GATEWAY_TIMEOUT":
                raise
            raise _PersonaOpinionAgentNotReady(
                f"Governed Persona agent {agent_id} live visibility probe exhausted its bounded "
                f"{timeout:g}-second budget."
            ) from exc
        if agent is not None:
            return agent
        remaining = deadline - clock()
        if remaining <= 0:
            raise _PersonaOpinionAgentNotReady(
                f"Governed Persona agent {agent_id} was not visible in the live OpenClaw gateway "
                f"registry within {timeout:g} seconds."
            )
        sleeper(min(poll, remaining))


def _persona_opinion_agent_not_ready_response(exc: _PersonaOpinionAgentNotReady) -> JSONResponse:
    return JSONResponse(
        status_code=503,
        content={
            "status": "upstream_unavailable",
            "error_code": "PERSONA_OPINION_AGENT_NOT_READY",
            "message": str(exc),
            "retryable": True,
        },
    )


def _persona_opinion_gateway_error_response(exc: GatewayOpenClawProviderError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={**exc.to_payload(), "retryable": exc.status_code >= 500},
    )


def _persona_opinion_runtime_agent(agent_id: str) -> Dict[str, Any]:
    proc = _gateway_state_agent_runner(["openclaw", "config", "get", "agents.list", "--json"])
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or "OpenClaw agent config read failed")[:300])
    try:
        agents = json.loads(proc.stdout or "[]")
    except (TypeError, ValueError) as exc:
        raise RuntimeError("OpenClaw agent config is not valid JSON") from exc
    match = next(
        (item for item in agents if isinstance(item, dict) and str(item.get("id") or "") == agent_id),
        None,
    )
    if match is None:
        raise RuntimeError("Governed Persona agent is absent from OpenClaw config")
    return match


def _assert_persona_opinion_runtime_policy(
    agent_id: str,
    *,
    expected_model_policy: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    agent = _persona_opinion_runtime_agent(agent_id)
    for key, expected in _PERSONA_OPINION_RUNTIME_POLICY.items():
        if agent.get(key) != expected:
            raise ValueError(f"Persona opinion OpenClaw runtime policy mismatch: {key}")
    if expected_model_policy is not None and agent.get("model") != expected_model_policy:
        raise ValueError("Persona opinion OpenClaw runtime policy mismatch: model")
    return agent


def _apply_persona_opinion_runtime_policy(
    agent_id: str,
    *,
    model_policy: Optional[Dict[str, Any]] = None,
    routing_mode: str = "",
) -> Dict[str, Any]:
    proc = _gateway_state_agent_runner(["openclaw", "config", "get", "agents.list", "--json"])
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or "OpenClaw agent config read failed")[:300])
    try:
        agents = json.loads(proc.stdout or "[]")
    except (TypeError, ValueError) as exc:
        raise RuntimeError("OpenClaw agent config is not valid JSON") from exc
    if not isinstance(agents, list):
        raise RuntimeError("OpenClaw agent config is not a JSON list")
    found = False
    for item in agents:
        if isinstance(item, dict) and str(item.get("id") or "") == agent_id:
            if model_policy is not None:
                raw_model = item.get("model")
                current_primary = (
                    str(raw_model.get("primary") or raw_model.get("model") or "").strip()
                    if isinstance(raw_model, dict)
                    else str(raw_model or "").strip()
                )
                desired_primary = str(model_policy.get("primary") or "").strip()
                if current_primary and desired_primary and current_primary != desired_primary:
                    # A pool-default agent follows the chain the Gateway serves, which can differ from this
                    # process's configured chain. A primary from a persona route policy is not rewritten.
                    chain = gateway_model_registry(_gateway_state_agent_runner)[0] if routing_mode == "pool_default" else None
                    if not chain:
                        raise RuntimeError("model_drift_update_unavailable")
                    model_policy = {"primary": chain[0], "fallbacks": chain[1:]}
                item["model"] = json.loads(json.dumps(model_policy))
            item.update(json.loads(json.dumps(_PERSONA_OPINION_RUNTIME_POLICY)))
            found = True
            break
    if not found:
        raise RuntimeError("Governed Persona agent is absent after reconciliation")
    update = _gateway_state_agent_runner([
        "openclaw", "config", "set", "agents.list",
        json.dumps(agents, sort_keys=True, separators=(",", ":")),
        "--strict-json", "--replace",
    ])
    if update.returncode != 0:
        raise RuntimeError((update.stderr or update.stdout or "OpenClaw runtime policy write failed")[:300])
    return _assert_persona_opinion_runtime_policy(
        agent_id,
        expected_model_policy=model_policy,
    )


def _gateway_state_soul_writer(workspace: str, soul: str) -> None:
    workspace_path = Path(str(workspace or "").strip()).resolve()
    allowed_parents = {
        _OPENCLAW_AGENT_WORKSPACE_ROOT,
        (_OPENCLAW_AGENT_WORKSPACE_ROOT / "research-child").resolve(),
    }
    if (
        workspace_path.parent not in allowed_parents
        or _OPENCLAW_AGENT_WORKSPACE_ROOT not in workspace_path.parents
    ):
        raise ValueError("SOUL workspace is outside the governed Persona workspace root")
    writer = (
        "import pathlib,sys; "
        "workspace=pathlib.Path(sys.argv[1]); "
        "workspace.mkdir(parents=True,exist_ok=True); "
        "(workspace/'SOUL.md').write_text(sys.stdin.read(),encoding='utf-8')"
    )
    proc = subprocess.run(
        ["python3", "-c", writer, str(workspace_path)],
        input=soul,
        capture_output=True,
        text=True,
        timeout=10,
        env={**os.environ, "HOME": str(_OPENCLAW_AGENT_STATE_DIR.parent)},
        user=1000,
        group=1000,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or "SOUL write failed")[:300])


def _sync_servant_agent(req: OpenClawAgentEnsureRequest) -> Dict[str, Any]:
    persona = _servant_agent_request(req)
    return ensure_agora_servant_agent(
        persona,
        runner=_gateway_state_agent_runner,
        soul_writer=_gateway_state_soul_writer,
    )


def _gateway_state_memory_materializer(
    workspace: str, persona: Dict[str, Any], spec: Any, *, query: Optional[str] = None,
    tags: Optional[List[str]] = None,
) -> Any:
    """Materialize this persona's canonical memory into its governed workspace.

    Agent sync keeps the bridge's generic bootstrap query; the daily cycle always
    supplies its own decision-specific query and tags.
    """

    workspace_path = Path(str(workspace)).resolve()
    if workspace_path.parent != _OPENCLAW_AGENT_WORKSPACE_ROOT:
        raise ValueError("memory workspace is outside the governed Persona workspace root")
    memory_url = (
        os.getenv("PANTHEON_MEMORY_API_URL") or os.getenv("PANTHEON_MEMORY_SERVICE_URL") or ""
    ).strip()
    if not memory_url:
        raise RuntimeError("memory_api_unconfigured")
    result = materialize_persona_memory_from_api(
        memory_api_url=memory_url,
        persona_id=spec.persona_id,
        workspace=str(workspace_path),
        actor_id=adapter_memory_actor_id(os.getenv("PANTHEON_MEMORY_ACTOR_ID", "openclaw-persona-sync")),
        actor_roles=[
            part.strip()
            for part in adapter_memory_actor_roles(os.getenv("PANTHEON_MEMORY_ACTOR_ROLES", "operator")).split(",")
            if part.strip()
        ] or ["operator"],
        session_id=os.getenv("PANTHEON_MEMORY_SESSION_ID") or f"openclaw-memory-sync-{spec.persona_id}",
        limit=int(os.getenv("PANTHEON_OPENCLAW_MEMORY_LIMIT", "8")),
        # Must outlast memory-svc's recall queue wait (10 s) plus one recall deadline (8 s).
        timeout_seconds=float(os.getenv("PANTHEON_OPENCLAW_MEMORY_TIMEOUT_SECONDS", "20")),
        auth_token=adapter_memory_credential() or None,
        **({"query": query, "tags": list(tags or [])} if query else {}),
    )
    # The cache files must stay owned by the unprivileged gateway user.
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        for root, dirs, files in os.walk(workspace_path):
            for name in [root, *[os.path.join(root, n) for n in (*dirs, *files)]]:
                os.chown(name, 1000, 1000)
    return result


def _verify_research_readonly_ensure_authority(
    persona_id: str,
    *,
    tenant_id: str,
    snapshot_id: Optional[str] = None,
) -> str:
    """Independently verify bounded research_readonly authority with the real Persona owner."""
    capability_get = getattr(_PERSONA_TOOL_BROKER, "_capability_get", None)
    if capability_get is None:
        raise RuntimeError("persona_owner_unconfigured_for_research_readonly_ensure")
    try:
        owner_payload = capability_get(
            persona_id,
            tenant_id=tenant_id,
            run_purpose=PURPOSE_RESEARCH_READONLY,
            snapshot_id=snapshot_id,
        )
    except PersonaToolCapabilityCallError as exc:
        if exc.status_code in (401, 403, 404):
            raise ValueError(f"research_readonly_owner_authorization_denied:{exc.reason}") from exc
        raise RuntimeError(f"persona_owner_unavailable_for_research_readonly_ensure:{exc.reason}") from exc
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(
            f"persona_owner_unavailable_for_research_readonly_ensure:{type(exc).__name__}"
        ) from exc
    try:
        resolved_snapshot, _ = PersonaToolBroker._verify_research_readonly_owner_payload(
            persona_id,
            owner_payload,
            expected_snapshot_id=str(snapshot_id or "").strip(),
        )
    except PersonaToolBrokerRefusal as exc:
        if exc.status_code >= 500:
            raise RuntimeError(
                f"persona_owner_unavailable_for_research_readonly_ensure:{exc.message or exc.reason}"
            ) from exc
        raise ValueError(
            f"research_readonly_owner_authorization_denied:{exc.message or exc.reason}"
        ) from exc
    return resolved_snapshot


def _sync_trading_persona_agent(req: OpenClawTradingPersonaEnsureRequest) -> Dict[str, Any]:
    """Create/update the persona's own agent; preserves approved P1-B grants and wires P0-C v3 + child."""

    persona = dict(req.persona)
    persona["workspace_ref"] = req.workspace_ref
    persona_id = str(persona.get("persona_id") or persona.get("id") or "").strip()
    tenant_id = str(persona.get("tenant_id") or "").strip()
    is_research_readonly = req.profile_scope == PURPOSE_RESEARCH_READONLY
    is_research_child = req.profile_scope == PURPOSE_RESEARCH_CHILD
    resolved_snapshot_id: Optional[str] = None
    if is_research_readonly:
        resolved_snapshot_id = _verify_research_readonly_ensure_authority(
            persona_id,
            tenant_id=tenant_id,
            snapshot_id=req.snapshot_id,
        )
        runtime_policy = persona_research_readonly_runtime_policy()
        if tenant_id:
            runtime_policy["tenant_id"] = tenant_id
        runtime_policy["profile_revision"] = persona_tool_profile_revision(runtime_policy["tools"])
        materializer = None
    elif is_research_child:
        runtime_policy = persona_research_child_runtime_policy()
        if tenant_id:
            runtime_policy["tenant_id"] = tenant_id
        parent_id = str(persona.get("parent_persona_id") or "").strip()
        if parent_id:
            runtime_policy["parent_persona_id"] = parent_id
        runtime_policy["profile_revision"] = persona_tool_profile_revision(runtime_policy["tools"])
        materializer = None
    else:
        existing_entry: Optional[Mapping[str, Any]] = None
        try:
            existing_entry = _persona_agent_registry_lookup(persona_id)
        except Exception:  # noqa: BLE001 - best-effort lookup before reconcile
            existing_entry = None
        runtime_policy = resolve_persona_ensure_runtime_policy(
            persona,
            existing_target=existing_entry,
            base_runtime_policy=persona_agent_runtime_policy(),
        )
        materializer = _gateway_state_memory_materializer
    spec = desired_agent_spec(
        persona,
        route_policy=req.model_routing,
        profile_scope=req.profile_scope,
    )
    report = sync_persona_agents(
        [persona],
        runner=_gateway_state_agent_runner,
        soul_writer=_gateway_state_soul_writer,
        memory_materializer=materializer,
        route_policy_resolver=(lambda _persona: req.model_routing) if req.model_routing else None,
        runtime_policy=runtime_policy,
        profile_scope=req.profile_scope,
    ).to_dict()
    memory_failures = [
        item for item in report["failed"]
        if str(item.get("error") or "").startswith("memory_materialization_failed")
    ]
    agent_failures = [item for item in report["failed"] if item not in memory_failures]
    if agent_failures:
        raise RuntimeError(str(agent_failures[0].get("error") or "trading persona agent sync failed"))
    _PERSONA_TOOL_BROKER.invalidate_registry_cache(spec.persona_id)
    if spec.persona_id in report["created"]:
        status = "created"
    elif spec.persona_id in report["updated"]:
        status = "updated"
    else:
        status = "unknown"

    ensured_child_id: Optional[str] = None
    if (
        not is_research_readonly
        and not is_research_child
        and persona_native_v3_enabled_for_persona(spec.persona_id, persona)
        and "sessions_spawn" in (runtime_policy.get("tools", {}).get("allow") or [])
    ):
        child_id = research_child_agent_id(spec.persona_id)
        child_workspace = str((_OPENCLAW_AGENT_WORKSPACE_ROOT / "research-child" / child_id).resolve())
        child_persona: Dict[str, Any] = {
            "persona_id": child_id,
            "id": child_id,
            "name": f"{persona.get('name') or spec.persona_id} Research Child",
            "mandate": f"Bounded read-only research child delegated by {spec.persona_id}",
            "tenant_id": tenant_id,
            "parent_persona_id": spec.persona_id,
            "workspace_ref": child_workspace,
            "lifecycle_state": "research_only",
            "status": "active",
        }
        child_policy = persona_research_child_runtime_policy()
        child_policy["profile_scope"] = PURPOSE_RESEARCH_CHILD
        child_policy["profile_revision"] = persona_tool_profile_revision(child_policy["tools"])
        child_policy["parent_persona_id"] = spec.persona_id
        if tenant_id:
            child_policy["tenant_id"] = tenant_id
        child_report = sync_persona_agents(
            [child_persona],
            runner=_gateway_state_agent_runner,
            soul_writer=_gateway_state_soul_writer,
            memory_materializer=None,
            route_policy_resolver=(lambda _persona: req.model_routing) if req.model_routing else None,
            runtime_policy=child_policy,
            profile_scope=PURPOSE_RESEARCH_CHILD,
        ).to_dict()
        if child_report["failed"]:
            raise RuntimeError(
                f"research_child_agent_sync_failed:{child_report['failed'][0].get('error', 'unknown')}"
            )
        _PERSONA_TOOL_BROKER.invalidate_registry_cache(child_id)
        ensured_child_id = child_id

    if is_research_readonly or is_research_child:
        memory: Dict[str, Any] = {"status": f"disabled_for_{req.profile_scope}"}
    else:
        memory = (
            {"status": "degraded", "reason": str(memory_failures[0]["error"])[:300]}
            if memory_failures
            else {"status": "materialized" if spec.persona_id in report["memory_materialized"] else "not_requested"}
        )
    out: Dict[str, Any] = {
        "status": status,
        "agent_id": spec.persona_id,
        "model_id": f"openclaw/{spec.persona_id}",
        "model": spec.model,
        "fallback_models": list(spec.fallback_models),
        "model_policy": spec.model_policy(),
        "routing_mode": spec.routing_mode,
        "workspace_ref": spec.workspace,
        "tool_profile": runtime_policy["tools"],
        "profile_revision": runtime_policy.get("profile_revision") or persona_tool_profile_revision(runtime_policy["tools"]),
        "memory": memory,
    }
    withheld = report.get("unpublished_mcp", {}).get(spec.persona_id)
    if withheld:
        tools = runtime_policy["tools"]
        out["tool_profile"] = {**tools, "allow": [name for name in tools["allow"] if name not in withheld]}
        out["unpublished_mcp"] = withheld
    if ensured_child_id:
        out["research_child_agent_id"] = ensured_child_id
    if is_research_readonly:
        out["profile_scope"] = PURPOSE_RESEARCH_READONLY
        out["snapshot_id"] = resolved_snapshot_id
    elif is_research_child:
        out["profile_scope"] = PURPOSE_RESEARCH_CHILD
    return out


def _refresh_trading_persona_memory(
    persona_id: str, workspace_ref: str, query: Optional[str], tags: List[str]
) -> Dict[str, Any]:
    persona = {"persona_id": persona_id, "id": persona_id}
    result = _gateway_state_memory_materializer(
        workspace_ref, persona, type("Spec", (), {"persona_id": persona_id})(), query=query, tags=tags
    )
    return result.to_dict()


def _persona_opinion_soul(req: OpenClawPersonaOpinionEnsureRequest) -> str:
    """Render the immutable advice-only identity for one frozen Persona agent."""

    traits = json.dumps(req.traits, sort_keys=True, ensure_ascii=False)
    return f"""# Governed Persona opinion agent

You are {req.display_name} (`{req.persona_id}`), frozen at Persona version
`{req.persona_version}` and capability snapshot `{req.capability_snapshot_id}`.

Mandate: {req.mandate or '(not specified)'}
Strategy family: {req.strategy_family or '(not specified)'}
Traits: {traits}

Your only capability is `persona_opinion`. Respond to the supplied immutable
context with the exact JSON schema requested by Pantheon. You have
`execution_authority=none`: do not call tools, submit orders, contact brokers,
change capital, bind runtime, promote lifecycle, mutate policy, or read/write
Persona memory. Never claim that any recommendation was executed.
"""


def _persona_opinion_persona_record(req: OpenClawPersonaOpinionEnsureRequest) -> Dict[str, Any]:
    metadata: Dict[str, Any] = {
        "execution_authority": "none",
        "interaction_capabilities": ["persona_opinion"],
        "source_persona_id": req.persona_id,
        "source_persona_version": req.persona_version,
        "capability_snapshot_id": req.capability_snapshot_id,
    }
    if isinstance(req.model_routing, dict) and req.model_routing:
        metadata["model_routing"] = dict(req.model_routing)
    return {
        "persona_id": req.agent_id,
        "name": req.display_name,
        "mandate": req.mandate or "governed_persona_opinion",
        "strategy_family": req.strategy_family or "governed_persona_opinion",
        "lifecycle_state": "active",
        "workspace_ref": req.workspace_ref,
        "traits": req.traits,
        "metadata": metadata,
    }


def _sync_persona_opinion_agent(req: OpenClawPersonaOpinionEnsureRequest) -> Dict[str, Any]:
    persona = _persona_opinion_persona_record(req)
    spec = desired_agent_spec(persona, route_policy=req.model_routing)

    def constrained_soul_writer(workspace: str, _generic_soul: str) -> None:
        _gateway_state_soul_writer(workspace, _persona_opinion_soul(req))

    agent = ensure_agora_servant_agent(
        persona,
        runner=_gateway_state_agent_runner,
        soul_writer=constrained_soul_writer,
        route_policy=req.model_routing,
    )
    model_policy = _apply_persona_opinion_runtime_policy(
        req.agent_id, model_policy=spec.model_policy(), routing_mode=spec.routing_mode,
    )["model"]
    agent["model"] = model_policy["primary"]
    agent["fallback_models"] = list(model_policy["fallbacks"])
    agent["model_policy"] = model_policy
    agent["routing_mode"] = spec.routing_mode
    agent["runtime_policy"] = json.loads(json.dumps(_PERSONA_OPINION_RUNTIME_POLICY))
    return agent


def _reconcile_persona_opinion_replay(
    connection: sqlite3.Connection,
    req: OpenClawPersonaOpinionEnsureRequest,
    payload: Dict[str, Any],
) -> None:
    agent = payload.get("agent")
    if not isinstance(agent, dict) or "runtime_policy" not in agent:
        return
    persona = _persona_opinion_persona_record(req)
    spec = desired_agent_spec(persona, route_policy=req.model_routing)
    model_policy = _apply_persona_opinion_runtime_policy(
        req.agent_id, model_policy=spec.model_policy(), routing_mode=spec.routing_mode,
    )["model"]
    agent["model"] = model_policy["primary"]
    agent["fallback_models"] = list(model_policy["fallbacks"])
    agent["model_policy"] = model_policy
    agent["routing_mode"] = spec.routing_mode
    response_json = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    connection.execute(
        "UPDATE agent_ensure_replays SET response_json = ? WHERE idempotency_key = ?",
        (response_json, str(payload.get("idempotency_key") or "")),
    )


class _AgentEnsureIdempotencyConflict(RuntimeError):
    pass


def _agent_ensure_fingerprint(req: BaseModel) -> str:
    payload = req.model_dump(mode="json")
    if isinstance(payload, dict) and payload.get("model_routing") is None:
        payload = {key: value for key, value in payload.items() if key != "model_routing"}
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _agent_registry_lock() -> Any:
    """Shared (CLI + adapter) reentrant lock serializing every agents.list writer."""

    return agent_registry_lock()


def _ensure_agent_idempotently(
    req: BaseModel,
    *,
    idempotency_key: str,
    request_id: str,
    sync_fn: Optional[Any] = None,
    preflight_fn: Optional[Any] = None,
    commit_fn: Optional[Any] = None,
    postcondition_fn: Optional[Any] = None,
    replay_fn: Optional[Any] = None,
) -> tuple[int, Dict[str, Any]]:
    """Serialize reconciliation and durably replay an exact request.

    CLI list/add/set-identity sequences are serialized across request threads
    and adapter workers by an advisory file lock beside the SQLite file, NOT by
    a SQLite writer transaction: the same database also holds invocation
    claims/completions, and a writer transaction held over a slow CLI
    reconcile would make another Persona's finished provider result fail with
    "database is locked". SQLite writes here are short and committed
    separately; the replay row and admission are still committed atomically
    after the reconcile succeeds. A crash before that leaves no replay row, and
    the underlying reconcile safely observes any agent created before it.
    """

    fingerprint = _agent_ensure_fingerprint(req)
    with _agent_registry_lock():
        return _ensure_agent_locked(
            req,
            fingerprint=fingerprint,
            idempotency_key=idempotency_key,
            request_id=request_id,
            sync_fn=sync_fn,
            preflight_fn=preflight_fn,
            commit_fn=commit_fn,
            postcondition_fn=postcondition_fn,
            replay_fn=replay_fn,
        )


def _ensure_agent_locked(
    req: BaseModel,
    *,
    fingerprint: str,
    idempotency_key: str,
    request_id: str,
    sync_fn: Optional[Any],
    preflight_fn: Optional[Any],
    commit_fn: Optional[Any],
    postcondition_fn: Optional[Any],
    replay_fn: Optional[Any],
) -> tuple[int, Dict[str, Any]]:
    _OPENCLAW_AGENT_IDEMPOTENCY_DB.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(
        str(_OPENCLAW_AGENT_IDEMPOTENCY_DB),
        timeout=130.0,
        isolation_level=None,
    )
    try:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS agent_ensure_replays (
                idempotency_key TEXT PRIMARY KEY,
                request_fingerprint TEXT NOT NULL,
                http_status INTEGER NOT NULL,
                response_json TEXT NOT NULL
            )
            """
        )
        # Short autocommit statements only: no SQLite writer lock is held
        # across the CLI reconcile or postcondition wait below.
        if preflight_fn is not None:
            preflight_fn(connection, req)
        replay = connection.execute(
            """
            SELECT request_fingerprint, http_status, response_json
            FROM agent_ensure_replays
            WHERE idempotency_key = ?
            """,
            (idempotency_key,),
        ).fetchone()
        if replay is not None:
            replay_fingerprint, replay_status, replay_json = replay
            if replay_fingerprint != fingerprint:
                raise _AgentEnsureIdempotencyConflict(
                    "Idempotency-Key was already used with a different agent request"
                )
            payload = json.loads(str(replay_json))
            if replay_fn is not None:
                replay_fn(connection, req, payload)
            if postcondition_fn is not None:
                postcondition_fn(req)
            return int(replay_status), payload

        agent = (sync_fn or _sync_servant_agent)(req)
        if postcondition_fn is not None:
            postcondition_fn(req)
        status_code = 201 if agent.get("status") == "created" else 200
        payload = {
            "status": "ok",
            "request_id": request_id,
            "idempotency_key": idempotency_key,
            "agent": agent,
        }
        response_json = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        connection.execute("BEGIN IMMEDIATE")
        try:
            connection.execute(
                """
                INSERT INTO agent_ensure_replays (
                    idempotency_key,
                    request_fingerprint,
                    http_status,
                    response_json
                ) VALUES (?, ?, ?, ?)
                """,
                (idempotency_key, fingerprint, status_code, response_json),
            )
            if commit_fn is not None:
                commit_fn(connection, req)
            connection.commit()
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        return status_code, payload
    finally:
        connection.close()


def _persona_admission_fingerprint(admission: Dict[str, Any]) -> str:
    selected = {
        key: admission.get(key)
        for key in (
            "persona_id",
            "tenant_id",
            "persona_version",
            "agent_id",
            "workspace_ref",
            "capability_snapshot_id",
            "allowed_capabilities",
            "environment_ceiling",
            "requested_environment",
            "execution_authority",
            "display_name",
            "mandate",
            "archetype",
            "strategy_family",
            "traits",
        )
    }
    return hashlib.sha256(
        json.dumps(selected, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _preflight_persona_opinion_admission(connection: sqlite3.Connection, req: OpenClawPersonaOpinionEnsureRequest) -> None:
    fingerprint = _persona_admission_fingerprint(req.model_dump(mode="json"))
    connection.execute(
            """
            CREATE TABLE IF NOT EXISTS persona_opinion_admissions (
                agent_id TEXT PRIMARY KEY,
                admission_fingerprint TEXT NOT NULL
            )
            """
        )
    existing = connection.execute(
            "SELECT admission_fingerprint FROM persona_opinion_admissions WHERE agent_id = ?",
            (req.agent_id,),
        ).fetchone()
    if existing is not None and str(existing[0]) != fingerprint:
        raise _AgentEnsureIdempotencyConflict(
            "Persona opinion agent was already admitted with different frozen claims"
        )


def _commit_persona_opinion_admission(connection: sqlite3.Connection, req: OpenClawPersonaOpinionEnsureRequest) -> None:
    fingerprint = _persona_admission_fingerprint(req.model_dump(mode="json"))
    connection.execute(
            """
            INSERT INTO persona_opinion_admissions (agent_id, admission_fingerprint)
            VALUES (?, ?)
            ON CONFLICT(agent_id) DO UPDATE SET admission_fingerprint = excluded.admission_fingerprint
            """,
        (req.agent_id, fingerprint),
    )


def _assert_persona_opinion_admitted(admission: PersonaOpinionInvocationAdmission) -> None:
    fingerprint = _persona_admission_fingerprint(admission.model_dump(mode="json"))
    try:
        with sqlite3.connect(str(_OPENCLAW_AGENT_IDEMPOTENCY_DB), timeout=2.0) as connection:
            row = connection.execute(
                "SELECT admission_fingerprint FROM persona_opinion_admissions WHERE agent_id = ?",
                (admission.agent_id,),
            ).fetchone()
    except (sqlite3.Error, OSError) as exc:
        raise ValueError("Persona opinion admission store is unavailable") from exc
    if row is None or str(row[0]) != fingerprint:
        raise ValueError("Persona opinion agent has not passed exact governed admission")


@app.post("/api/openclaw-adapter/agents/ensure")
def ensure_servant_agent(
    req: OpenClawAgentEnsureRequest,
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    x_request_id: Optional[str] = Header(default=None, alias="X-Request-Id"),
) -> JSONResponse:
    if not str(idempotency_key or "").strip() or not str(x_request_id or "").strip():
        return JSONResponse(
            status_code=400,
            content={
                "status": "invalid_request",
                "error_code": "AGENT_SYNC_HEADERS_REQUIRED",
                "message": "Idempotency-Key and X-Request-Id are required.",
            },
        )
    try:
        status_code, payload = _ensure_agent_idempotently(
            req,
            idempotency_key=str(idempotency_key).strip(),
            request_id=str(x_request_id).strip(),
        )
    except _AgentEnsureIdempotencyConflict as exc:
        return JSONResponse(
            status_code=409,
            content={
                "status": "conflict",
                "error_code": "AGENT_SYNC_IDEMPOTENCY_CONFLICT",
                "message": str(exc),
            },
        )
    except ValueError as exc:
        return JSONResponse(
            status_code=400,
            content={
                "status": "invalid_request",
                "error_code": "AGENT_SYNC_POLICY_DENIED",
                "message": str(exc),
            },
        )
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            status_code=503,
            content={
                "status": "upstream_unavailable",
                "error_code": "OPENCLAW_AGENT_SYNC_FAILED",
                "message": str(exc)[:300],
            },
        )
    return JSONResponse(status_code=status_code, content=payload)


@app.post("/api/openclaw-adapter/agents/persona/ensure")
def ensure_trading_persona_agent(
    req: OpenClawTradingPersonaEnsureRequest,
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    x_request_id: Optional[str] = Header(default=None, alias="X-Request-Id"),
) -> JSONResponse:
    """Reconcile one trading persona into its own read-only+proposal agent."""

    if not str(idempotency_key or "").strip() or not str(x_request_id or "").strip():
        return JSONResponse(
            status_code=400,
            content={
                "status": "invalid_request",
                "error_code": "AGENT_SYNC_HEADERS_REQUIRED",
                "message": "Idempotency-Key and X-Request-Id are required.",
            },
        )
    try:
        # No replay cache: the sync is idempotent and re-renders SOUL/memory from
        # current owner state, so a retry must observe the latest harness/memory.
        with _agent_registry_lock():
            agent = _sync_trading_persona_agent(req)
    except ValueError as exc:
        return JSONResponse(
            status_code=400,
            content={
                "status": "invalid_request",
                "error_code": "AGENT_SYNC_POLICY_DENIED",
                "message": str(exc),
            },
        )
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            status_code=503,
            content={
                "status": "upstream_unavailable",
                "error_code": "OPENCLAW_PERSONA_AGENT_SYNC_FAILED",
                "message": str(exc)[:300],
            },
        )
    return JSONResponse(
        status_code=201 if agent["status"] == "created" else 200,
        content={
            "status": "ok",
            "request_id": str(x_request_id).strip(),
            "idempotency_key": str(idempotency_key).strip(),
            "agent": agent,
        },
    )


# Total time one reconcile may spend on Persona owner reads (each read is capped at 10 s) while it holds the
# registry lock; agents left over are reported unresolved.
_PERSONA_CHAIN_OWNER_READ_BUDGET_SECONDS = 60.0


@app.post("/api/openclaw-adapter/agents/persona/model-chain/reconcile")
def reconcile_persona_model_chain_http() -> JSONResponse:
    """Post-configure: move pool_default persona agents (and research children) onto the Gateway's chain."""
    from consult_agent_provisioning import _persona_record

    try:
        with _agent_registry_lock():
            deadline = time.monotonic() + _PERSONA_CHAIN_OWNER_READ_BUDGET_SECONDS

            def read_persona(tenant_id: str, persona_id: str) -> Dict[str, Any]:
                if time.monotonic() >= deadline:
                    raise TimeoutError("persona_owner_read_budget_exhausted")
                return _persona_record(tenant_id, persona_id)

            receipt = reconcile_pool_default_model_chain(_gateway_state_agent_runner, read_persona)
        for row in receipt["agents"]:
            if row["result"] == "updated":
                _PERSONA_TOOL_BROKER.invalidate_registry_cache(row["agent_id"])
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            status_code=503,
            content={"status": "upstream_unavailable", "error_code": "OPENCLAW_PERSONA_MODEL_CHAIN_RECONCILE_FAILED",
                     "message": str(exc)[:300]},
        )
    return JSONResponse(status_code=200, content={"status": receipt["status"], "receipt": receipt})


class OpenClawPersonaToolProfileSyncRequest(BaseModel):
    """Authenticated HTTP request from Persona owner to atomically sync & verify a P1-B tool profile."""

    model_config = {"extra": "forbid"}

    persona: Dict[str, Any]
    tool_profile: Dict[str, Any]
    expected_revision: str = Field(min_length=1, max_length=160)
    tenant_id: str = Field(min_length=1, max_length=120)
    tool_grants: Dict[str, Any] = Field(default_factory=dict)
    must_exclude_tools: List[str] = Field(default_factory=list, max_length=64)

    @model_validator(mode="after")
    def validate_sync_target(self) -> "OpenClawPersonaToolProfileSyncRequest":
        persona_id = str(self.persona.get("persona_id") or self.persona.get("id") or "").strip()
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", persona_id):
            raise ValueError("persona_id is not a canonical agent id")
        if persona_id.startswith(("agora-servant-", _PERSONA_OPINION_AGENT_PREFIX)) or persona_id == "main":
            raise ValueError("tool-profile sync cannot target servant, opinion, or main agents")
        persona_meta = self.persona.get("metadata") if isinstance(self.persona.get("metadata"), dict) else {}
        if persona_meta.get("research_readonly_enabled") is True:
            raise ValueError("tool-profile sync cannot mutate research_readonly agents")
        persona_tenant = str(self.persona.get("tenant_id") or "").strip()
        if persona_tenant and persona_tenant != self.tenant_id.strip():
            raise ValueError("persona tenant_id does not match request tenant_id")
        return self


@app.post("/api/openclaw-adapter/agents/persona/tool-profile/sync")
def sync_persona_tool_profile_http(req: OpenClawPersonaToolProfileSyncRequest) -> JSONResponse:
    """Atomically sync & readback-verify a governed P1-B persona tool profile over HTTP."""
    persona_id = str(req.persona.get("persona_id") or req.persona.get("id") or "").strip()
    persona_payload = dict(req.persona)
    if not str(persona_payload.get("workspace_ref") or "").strip():
        persona_payload["workspace_ref"] = str((_OPENCLAW_AGENT_WORKSPACE_ROOT / persona_id).resolve())
    try:
        with _agent_registry_lock():
            receipt = sync_and_verify_persona_tool_profile(
                persona_payload,
                tool_profile=req.tool_profile,
                expected_revision=req.expected_revision,
                tenant_id=req.tenant_id,
                tool_grants=req.tool_grants,
                must_exclude_tools=req.must_exclude_tools,
                runner=_gateway_state_agent_runner,
                soul_writer=_gateway_state_soul_writer,
                memory_materializer=None,
            )
            _PERSONA_TOOL_BROKER.invalidate_registry_cache(persona_id)
    except ValueError as exc:
        return JSONResponse(
            status_code=400,
            content={
                "status": "invalid_request",
                "error_code": "TOOL_PROFILE_SYNC_REJECTED",
                "message": str(exc)[:300],
            },
        )
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            status_code=503,
            content={
                "status": "upstream_unavailable",
                "error_code": "OPENCLAW_TOOL_PROFILE_SYNC_FAILED",
                "message": str(exc)[:300],
            },
        )
    return JSONResponse(status_code=200, content={"status": "ok", "receipt": receipt})


GOVERNED_MCP_RECONCILE_INTERVAL_ENV = "PERSONA_MCP_RECONCILE_INTERVAL_SECONDS"
_governed_mcp_reconcile_state: Dict[str, Any] = {"thread": None, "stop": None, "last": None}


def reconcile_governed_mcp_servers_once(
    runner: Optional[Any] = None, env: Optional[Mapping[str, str]] = None
) -> Dict[str, Any]:
    """One reconcile pass; never raises (the loop retries), and records the last outcome."""
    try:
        receipt = ensure_governed_mcp_servers(runner or _gateway_state_agent_runner, env=env)
        outcome: Dict[str, Any] = {"status": "ok", "receipt": receipt}
    except Exception as exc:  # noqa: BLE001
        outcome = {"status": "failed", "error": type(exc).__name__}
    _governed_mcp_reconcile_state["last"] = outcome
    return outcome


def _governed_mcp_reconcile_loop(stop: Any, interval: float, retry: float) -> None:
    while not stop.is_set():
        outcome = reconcile_governed_mcp_servers_once()
        stop.wait(interval if outcome["status"] == "ok" else retry)


@app.on_event("startup")
def start_governed_mcp_reconcile() -> None:
    """Production caller of ensure_governed_mcp_servers: converge Gateway ``mcp.servers`` on boot and on drift.

    Runs in a daemon thread so a slow/unready Gateway never blocks adapter liveness; failures retry quickly.
    """
    import threading

    raw = os.environ.get(GOVERNED_MCP_RECONCILE_INTERVAL_ENV, "900").strip()
    try:
        interval = float(raw)
    except ValueError:
        interval = 900.0
    if interval <= 0 or _governed_mcp_reconcile_state.get("thread") is not None:
        return
    stop = threading.Event()
    thread = threading.Thread(
        target=_governed_mcp_reconcile_loop,
        args=(stop, max(30.0, interval), min(60.0, max(30.0, interval))),
        name="governed-mcp-reconcile",
        daemon=True,
    )
    _governed_mcp_reconcile_state.update(thread=thread, stop=stop)
    thread.start()


@app.on_event("shutdown")
def stop_governed_mcp_reconcile() -> None:
    stop = _governed_mcp_reconcile_state.get("stop")
    if stop is not None:
        stop.set()
    _governed_mcp_reconcile_state.update(thread=None, stop=None)


@app.post("/api/openclaw-adapter/agents/mcp/governed-servers/ensure")
def ensure_governed_mcp_servers_http() -> JSONResponse:
    """Reconcile the governed P2 MCP servers into Gateway ``mcp.servers`` (activation-policy driven)."""
    try:
        receipt = ensure_governed_mcp_servers(_gateway_state_agent_runner)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            status_code=503,
            content={"status": "upstream_unavailable", "error_code": "GOVERNED_MCP_ENSURE_FAILED",
                     "message": type(exc).__name__},
        )
    return JSONResponse(status_code=200, content={"status": "ok", "receipt": receipt})


_SAFE_GOVERNED_MCP_READBACK_REASONS = frozenset({
    "gateway_mcp_raw_config_unavailable",
    "gateway_mcp_servers_not_object",
    "ambiguous_governed_mcp_prefix",
    "invalid_governed_mcp_server",
    "untrusted_persona_mcp_plugin_dist",
    "agents_list_unreadable",
})


@app.get("/api/openclaw-adapter/agents/mcp/governed-servers")
def readback_governed_mcp_servers_http() -> JSONResponse:
    """Live Gateway registration vs the owner activation policy (the DEV-B parity readback)."""
    try:
        direct = (
            _read_gateway_state_config_direct()
            if _gateway_state_agent_runner is _DEFAULT_GATEWAY_STATE_AGENT_RUNNER
            else None
        )
        direct_agents = (
            (direct.get("agents") or {}).get("list")
            if isinstance(direct, dict) and isinstance(direct.get("agents"), dict)
            else None
        )
        if (
            direct is not None
            and isinstance(direct_agents, list)
            and not _config_requires_openclaw_cli(direct_agents)
            and "$include" not in direct["agents"]
        ):
            mcp = direct.get("mcp", {})
            if not isinstance(mcp, dict) or "$include" in mcp:
                raise RuntimeError("gateway_mcp_raw_config_unavailable")
            servers = mcp.get("servers", {})
            agents = direct_agents
        else:
            run = _gateway_state_agent_runner
            servers_proc = run(["openclaw", "config", "get", "mcp.servers", "--json"])
            if servers_proc.returncode != 0:
                raise RuntimeError("gateway_mcp_raw_config_unavailable")
            servers = json.loads(servers_proc.stdout)
            agents_proc = run(["openclaw", "config", "get", "agents.list", "--json"])
            if agents_proc.returncode != 0:
                raise RuntimeError("agents_list_unreadable")
            agents = json.loads(agents_proc.stdout)
        if not isinstance(agents, list):
            raise RuntimeError("agents_list_unreadable")
        checked_mcp_servers(servers)
        if "$include" in servers:
            raise RuntimeError("gateway_mcp_raw_config_unavailable")
    except Exception as exc:  # noqa: BLE001
        reason = "readback_unavailable"
        shape: Dict[str, Any] = {}
        if (type(exc) in (RuntimeError, ValueError, GovernedMcpShapeError) and len(exc.args) == 1
                and isinstance(exc.args[0], str) and exc.args[0] in _SAFE_GOVERNED_MCP_READBACK_REASONS):
            reason = exc.args[0]
        if (type(exc) is GovernedMcpShapeError and reason == "invalid_governed_mcp_server"
                and exc.server_id in GOVERNED_MCP_SERVERS and exc.shape in GOVERNED_MCP_SHAPES):
            shape = {"server_id": exc.server_id, "shape": exc.shape}
            if exc.shape == "broker_refs" and isinstance(getattr(exc, "broker_ref_issues", None), Mapping):
                safe_refs = {
                    field: state
                    for field, _ in GOVERNED_MCP_BROKER_REF_FIELDS
                    if isinstance((state := exc.broker_ref_issues.get(field)), str)
                    and state in GOVERNED_MCP_BROKER_REF_STATES
                }
                if safe_refs:
                    shape["broker_ref_issues"] = safe_refs
        return JSONResponse(
            status_code=503,
            content={"status": "upstream_unavailable", "error_code": "GOVERNED_MCP_READBACK_FAILED",
                     "reason": reason, **shape, "message": "Governed MCP registration unavailable"},
        )
    return JSONResponse(status_code=200, content={
        "status": "ok",
        "desired_active": governed_mcp_activation(),
        "registered": {sid: servers.get(sid) for sid in GOVERNED_MCP_SERVERS if sid in servers},
        "deny_all_violations": deny_all_agent_violations(agents),
    })


@app.get("/api/openclaw-adapter/agents/persona/{persona_id}/tool-profile")
def readback_persona_tool_profile_http(persona_id: str) -> JSONResponse:
    """Read back a persona agent's live persisted Gateway tool profile and revision."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", str(persona_id or "").strip()):
        return JSONResponse(
            status_code=400,
            content={"status": "invalid_request", "error_code": "INVALID_PERSONA_ID"},
        )
    try:
        profile = None
        if _gateway_state_agent_runner is _DEFAULT_GATEWAY_STATE_AGENT_RUNNER:
            # Read openclaw.json and the sidecar under one lock so a concurrent writer cannot
            # produce a spurious digest_mismatch between the two reads.
            with agent_registry_lock():
                direct_agents = _read_gateway_state_agents_list_direct()
                if direct_agents is not None:
                    profile = readback_agent_tool_profile_from_agents(
                        direct_agents, persona_id.strip(), metadata_path=_gateway_governance_metadata_path(),
                    )
        if profile is None:
            profile = readback_agent_tool_profile(_gateway_state_agent_runner, persona_id.strip())
    except RuntimeError as exc:
        msg = str(exc)
        status_code = 404 if "agent_missing" in msg else 503
        return JSONResponse(
            status_code=status_code,
            content={"status": "error", "error_code": "TOOL_PROFILE_READBACK_FAILED", "message": msg[:300]},
        )
    contracts = _PERSONA_TOOL_BROKER.mcp_profile_contracts(profile)
    if contracts:
        profile["mcp_contracts"] = contracts
    return JSONResponse(status_code=200, content={"status": "ok", "profile": profile})


class OpenClawPersonaMemoryRefreshRequest(BaseModel):
    model_config = {"extra": "forbid"}

    persona_id: str
    workspace_ref: str
    # The daily cycle always states its own query. Omitted, the bridge's bootstrap
    # query applies (as for agent sync); a present query must be non-blank.
    query: Optional[str] = Field(default=None, min_length=1, max_length=1000, pattern=r"\S")
    tags: List[str] = Field(default_factory=list, max_length=40)


def _assert_ordinary_persona_memory_authority(persona_id: str) -> None:
    """Positively establish ordinary persona memory authority from the Gateway registry.

    Fail closed on lookup outage (RuntimeError -> 503) and on unregistered,
    mismatched, research_readonly, or malformed/denied tool profiles (ValueError -> 400).
    """
    try:
        agent_entry = _persona_agent_registry_lookup(persona_id)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"persona_agent_registry_unavailable:{type(exc).__name__}") from exc
    if not isinstance(agent_entry, dict) or str(agent_entry.get("id") or "") != persona_id:
        raise ValueError("memory materialization requires a registered ordinary persona agent")
    tools = agent_entry.get("tools")
    if not isinstance(tools, dict):
        raise ValueError("memory materialization requires a valid ordinary persona tool profile")
    if not isinstance(tools.get("allow"), list) or not isinstance(tools.get("deny"), list):
        raise ValueError("memory materialization requires explicit allow/deny tool lists")
    try:
        assert_persona_research_readonly_tool_profile(tools)
    except ValueError:
        pass
    else:
        raise ValueError("memory materialization is denied for research_readonly persona agents")
    extra_grants = (
        list(agent_entry.get("pantheon_tool_grants").keys())
        if isinstance(agent_entry.get("pantheon_tool_grants"), Mapping)
        else None
    )
    assert_persona_agent_tool_profile(tools, allow_legacy=True, extra_allowed_tools=extra_grants or None)
    allow_list = _gateway_str_list(tools.get("allow"))
    deny_list = _gateway_str_list(tools.get("deny"))
    if any(_gateway_pattern_matches(tool, deny_list) for tool in (*allow_list, "read")):
        raise ValueError("memory materialization is denied by persona tool profile")


@app.post("/api/openclaw-adapter/agents/persona/memory/materialize")
def materialize_trading_persona_memory(req: OpenClawPersonaMemoryRefreshRequest) -> JSONResponse:
    """Refresh one persona's workspace memory cache before a cycle turn."""

    try:
        # Reuse the request validator so persona id / workspace binding are identical.
        OpenClawTradingPersonaEnsureRequest(
            persona={"persona_id": req.persona_id}, workspace_ref=req.workspace_ref
        )
        _assert_ordinary_persona_memory_authority(req.persona_id)
        result = _refresh_trading_persona_memory(req.persona_id, req.workspace_ref, req.query, req.tags)
    except ValueError as exc:
        return JSONResponse(
            status_code=400,
            content={"status": "invalid_request", "error_code": "AGENT_MEMORY_POLICY_DENIED", "message": str(exc)},
        )
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            status_code=503,
            content={"status": "upstream_unavailable", "error_code": "PERSONA_MEMORY_MATERIALIZATION_FAILED",
                     "message": str(exc)[:300]},
        )
    return JSONResponse(status_code=200, content={"status": "ok", "memory": result})


@app.post("/api/openclaw-adapter/agents/persona-opinion/ensure")
def ensure_persona_opinion_agent(
    req: OpenClawPersonaOpinionEnsureRequest,
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    x_request_id: Optional[str] = Header(default=None, alias="X-Request-Id"),
) -> JSONResponse:
    """Admit and reconcile one immutable, advice-only Persona agent."""

    if not str(idempotency_key or "").strip() or not str(x_request_id or "").strip():
        return JSONResponse(
            status_code=400,
            content={
                "status": "invalid_request",
                "error_code": "AGENT_SYNC_HEADERS_REQUIRED",
                "message": "Idempotency-Key and X-Request-Id are required.",
            },
        )
    try:
        status_code, payload = _ensure_agent_idempotently(
            req,
            idempotency_key=str(idempotency_key).strip(),
            request_id=str(x_request_id).strip(),
            sync_fn=_sync_persona_opinion_agent,
            preflight_fn=_preflight_persona_opinion_admission,
            commit_fn=_commit_persona_opinion_admission,
            postcondition_fn=lambda request: _wait_for_live_persona_opinion_agent(request.agent_id),
            replay_fn=_reconcile_persona_opinion_replay,
        )
        fingerprint = _persona_admission_fingerprint(req.model_dump(mode="json"))
    except _PersonaOpinionAgentNotReady as exc:
        return _persona_opinion_agent_not_ready_response(exc)
    except GatewayOpenClawProviderError as exc:
        return _persona_opinion_gateway_error_response(exc)
    except _AgentEnsureIdempotencyConflict as exc:
        return JSONResponse(
            status_code=409,
            content={
                "status": "conflict",
                "error_code": "AGENT_SYNC_IDEMPOTENCY_CONFLICT",
                "message": str(exc),
            },
        )
    except ValueError as exc:
        return JSONResponse(
            status_code=400,
            content={
                "status": "invalid_request",
                "error_code": "PERSONA_OPINION_ADMISSION_DENIED",
                "message": str(exc),
            },
        )
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            status_code=503,
            content={
                "status": "upstream_unavailable",
                "error_code": "OPENCLAW_PERSONA_AGENT_SYNC_FAILED",
                "message": str(exc)[:300],
            },
        )
    payload["admission_fingerprint"] = fingerprint
    payload["execution_authority"] = "none"
    return JSONResponse(status_code=status_code, content=payload)


@app.post("/api/openclaw-adapter/shadow-replay/agent/ensure")
def ensure_shadow_replay_agent_route() -> JSONResponse:
    """Ensure the one deny-all agent used by harness shadow replay."""

    from shadow_replay_provisioning import ShadowReplayProvisioningError, ensure_shadow_replay_agent

    try:
        result = ensure_shadow_replay_agent(
            _OPENCLAW_AGENT_PROVIDER,
            policy=_PERSONA_OPINION_RUNTIME_POLICY,
            workspace_root=_OPENCLAW_AGENT_WORKSPACE_ROOT,
        )
    except ShadowReplayProvisioningError as exc:
        return JSONResponse(status_code=503, content={"status": "blocked", "message": str(exc)})
    except Exception:  # noqa: BLE001 - never echo gateway payloads
        return JSONResponse(status_code=503, content={"status": "blocked", "message": "replay agent ensure failed"})
    return JSONResponse(status_code=200, content=result)


@app.get("/api/openclaw-adapter/shadow-replay/policy/{agent_id}")
def shadow_replay_policy_route(agent_id: str) -> JSONResponse:
    """Live deny-all probe consumed by the persona owner before any replay turn."""

    from shadow_replay_provisioning import (
        ShadowReplayProvisioningError, replay_agent_id, shadow_replay_policy,
    )

    if agent_id != replay_agent_id():
        return JSONResponse(status_code=404, content={"status": "unknown_replay_agent"})
    try:
        return JSONResponse(status_code=200, content=shadow_replay_policy(_OPENCLAW_AGENT_PROVIDER, agent_id))
    except ShadowReplayProvisioningError as exc:
        return JSONResponse(status_code=503, content={"status": "blocked", "message": str(exc)})
    except Exception:  # noqa: BLE001
        return JSONResponse(status_code=503, content={"status": "blocked", "message": "replay policy probe failed"})


# ---------------------------------------------------------------------------
# Session metadata facade
# ---------------------------------------------------------------------------


class SessionMetadata(BaseModel):
    session_id: str
    agent_id: str
    session_type: str
    status: str
    note: Optional[str] = None


class CreateSessionRequest(BaseModel):
    agent_id: str
    session_type: str
    context_bundle: Optional[Dict[str, Any]] = None


def _degraded_session_collection_route_error(exc: UpstreamClientError) -> UpstreamClientError:
    """Normalize an absent upstream session collection route to degraded mode.

    The deployed OpenClaw gateway can be healthy while omitting Pantheon's
    optional ``/api/sessions`` compatibility route.  That is a dependency
    capability gap, not a Pantheon facade route miss, so callers must receive
    the documented 503 degraded envelope instead of a passthrough 404.

    This is intentionally limited to the collection route used for list and
    create.  A 404 for ``/api/sessions/{session_id}`` can still mean that the
    requested session itself does not exist and must retain its typed upstream
    semantics.
    """

    if exc.error_code != "UPSTREAM_NOT_FOUND" or exc.upstream_status != 404:
        return exc

    details: Dict[str, Any] = {
        "route": "/api/sessions",
        "upstream_error_code": exc.error_code,
    }
    if exc.details:
        details["upstream_details"] = exc.details
    return UpstreamClientError(
        status_code=503,
        error_code="UPSTREAM_UNAVAILABLE",
        message=(
            "The upstream OpenClaw gateway does not expose the required "
            "session collection API; session work is safely deferred."
        ),
        retryable=True,
        owner_plane=exc.owner_plane,
        error_layer=exc.error_layer,
        upstream_status=exc.upstream_status,
        details=details,
    )


@app.get("/api/openclaw-adapter/sessions")
def list_sessions() -> JSONResponse:
    try:
        return JSONResponse(status_code=200, content={"status": "ok", "sessions": _client().list_sessions()})
    except UpstreamClientError as exc:
        exc = _degraded_session_collection_route_error(exc)
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "status": "upstream_unavailable",
                "sessions": [],
                "note": (
                    "Upstream OpenClaw gateway is absent or unhealthy. "
                    "Session listing is unavailable in degraded mode."
                ),
                "upstream": exc.to_payload(),
            },
        )


@app.get("/api/openclaw-adapter/sessions/{session_id}")
def get_session(session_id: str) -> JSONResponse:
    try:
        return JSONResponse(status_code=200, content={"status": "ok", "session": _client().get_session(session_id)})
    except UpstreamClientError as exc:
        return _error_response(exc)


@app.post("/api/openclaw-adapter/sessions")
def create_session(req: CreateSessionRequest) -> JSONResponse:
    try:
        return JSONResponse(status_code=201, content={"status": "ok", "session": _client().create_session(req)})
    except UpstreamClientError as exc:
        return _error_response(_degraded_session_collection_route_error(exc))


@app.post("/api/openclaw-adapter/sessions/{session_id}/cancel")
def cancel_session(session_id: str) -> JSONResponse:
    try:
        return JSONResponse(status_code=200, content={"status": "ok", "session": _client().cancel_session(session_id)})
    except UpstreamClientError as exc:
        return _error_response(exc)


# ---------------------------------------------------------------------------
# Pantheon-owned session lifecycle (durable state machine + audit + idempotency)
# ---------------------------------------------------------------------------


class _LifecycleUpstreamClient:
    """Adapt the optional collection API for Pantheon-owned lifecycle records."""

    def __init__(self, upstream: OpenClawUpstreamClient) -> None:
        self._upstream = upstream

    def create_session(self, req: Any) -> Dict[str, Any]:
        try:
            return self._upstream.create_session(req)
        except UpstreamClientError as exc:
            degraded = _degraded_session_collection_route_error(exc)
            if degraded is exc:
                raise
            # Only a missing collection route gets one bounded health probe.
            # Auth and other upstream rejections retain their original meaning.
            if not _probe_upstream().get("reachable"):
                raise degraded from exc
            return {
                "mode": "pantheon_owned",
                "compatibility": "gateway_without_session_collection",
                "upstream_session_id": None,
                "route": "/api/sessions",
            }

    def get_session(self, session_id: str) -> Dict[str, Any]:
        return self._upstream.get_session(session_id)

    def cancel_session(self, session_id: str) -> Dict[str, Any]:
        return self._upstream.cancel_session(session_id)

    def list_sessions(self) -> List[Dict[str, Any]]:
        return self._upstream.list_sessions()


def _lifecycle_upstream_factory() -> Optional[_LifecycleUpstreamClient]:
    """Hand the lifecycle a configured upstream client when one exists.

    Returning None signals to the lifecycle that no upstream channel is
    configured; the lifecycle then keeps records in a degraded local-only state
    instead of raising, which is what the SVC-OPENCLAW-SESSION-LIFECYCLE
    acceptance ("degraded upstream recovery preserves known session state")
    requires.
    """
    if not OPENCLAW_GATEWAY_URL:
        return None
    return _LifecycleUpstreamClient(_client())


_LIFECYCLE_STORE = SessionLifecycleStore(upstream_factory=_lifecycle_upstream_factory)


def _serialize_record(record: SessionRecord) -> Dict[str, Any]:
    return record.to_dict()


def _lifecycle_error_response(exc: LifecycleError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content=exc.to_payload())


class LifecycleCreateRequest(BaseModel):
    agent_id: str
    session_type: str
    context_bundle: Optional[Dict[str, Any]] = None


@app.post("/api/openclaw-adapter/lifecycle/sessions")
def lifecycle_create_session(
    req: LifecycleCreateRequest,
    x_operator_id: Optional[str] = Header(default=None, alias="X-Operator-Id"),
    x_idempotency_key: Optional[str] = Header(default=None, alias="X-Idempotency-Key"),
) -> JSONResponse:
    if not x_operator_id:
        return JSONResponse(
            status_code=401,
            content={
                "status": "lifecycle_error",
                "error_code": "LIFECYCLE_OPERATOR_REQUIRED",
                "message": "X-Operator-Id header is required for session lifecycle commands.",
            },
        )
    try:
        record, replayed = _LIFECYCLE_STORE.create_session(
            agent_id=req.agent_id,
            session_type=req.session_type,
            operator_id=x_operator_id,
            idempotency_key=x_idempotency_key,
            context_bundle=req.context_bundle,
        )
    except LifecycleError as exc:
        return _lifecycle_error_response(exc)
    status_code = 200 if replayed else 201
    return JSONResponse(
        status_code=status_code,
        content={
            "status": "ok",
            "replayed": replayed,
            "session": _serialize_record(record),
        },
    )


@app.get("/api/openclaw-adapter/lifecycle/sessions")
def lifecycle_list_sessions(
    operator_id: Optional[str] = None,
    state: Optional[str] = None,
) -> JSONResponse:
    records = _LIFECYCLE_STORE.list_sessions(operator_id=operator_id, state=state)
    return JSONResponse(
        status_code=200,
        content={
            "status": "ok",
            "sessions": [_serialize_record(r) for r in records],
        },
    )


@app.get("/api/openclaw-adapter/lifecycle/sessions/{session_id}")
def lifecycle_get_session(session_id: str) -> JSONResponse:
    try:
        record = _LIFECYCLE_STORE.get_session(session_id)
    except LifecycleError as exc:
        return _lifecycle_error_response(exc)
    return JSONResponse(
        status_code=200,
        content={"status": "ok", "session": _serialize_record(record)},
    )


@app.post("/api/openclaw-adapter/lifecycle/sessions/{session_id}/cancel")
def lifecycle_cancel_session(
    session_id: str,
    x_operator_id: Optional[str] = Header(default=None, alias="X-Operator-Id"),
) -> JSONResponse:
    if not x_operator_id:
        return JSONResponse(
            status_code=401,
            content={
                "status": "lifecycle_error",
                "error_code": "LIFECYCLE_OPERATOR_REQUIRED",
                "message": "X-Operator-Id header is required for session lifecycle commands.",
            },
        )
    try:
        record = _LIFECYCLE_STORE.cancel_session(session_id, operator_id=x_operator_id)
    except LifecycleError as exc:
        return _lifecycle_error_response(exc)
    return JSONResponse(
        status_code=200,
        content={"status": "ok", "session": _serialize_record(record)},
    )


@app.get("/api/openclaw-adapter/lifecycle/sessions/{session_id}/audit")
def lifecycle_session_audit(session_id: str) -> JSONResponse:
    try:
        record = _LIFECYCLE_STORE.get_session(session_id, refresh_from_upstream=False)
    except LifecycleError as exc:
        return _lifecycle_error_response(exc)
    return JSONResponse(
        status_code=200,
        content={
            "status": "ok",
            "session_id": record.session_id,
            "operator_id": record.operator_id,
            "audit_log": record.audit_log,
        },
    )


# ---------------------------------------------------------------------------
# Tool / Workflow bridge
# ---------------------------------------------------------------------------

_BRIDGE_POLICY = ToolPolicy()
_BRIDGE_AUDIT = BridgeAuditLog()
_BRIDGE = ToolWorkflowBridge(policy=_BRIDGE_POLICY, audit_log=_BRIDGE_AUDIT)


def _bridge_error_response(exc: BridgeError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content=exc.to_payload())


def _mode_from_control_mode(control_mode: Optional[Dict[str, Any]]) -> Optional[str]:
    if not isinstance(control_mode, dict):
        return None
    mode = str(control_mode.get("mode") or "").strip()
    return mode or None


def _audit_value_hash(value: Any) -> Optional[str]:
    if value in (None, ""):
        return None
    try:
        blob = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    except Exception:
        blob = repr(value).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:16]


def _upstream_client_or_none() -> Optional[OpenClawUpstreamClient]:
    if not OPENCLAW_GATEWAY_URL:
        return None
    return _client()


_OPENCLAW_SEARCH_REPOSITORY = JsonlEvidenceRepository(_SEARCH_EVIDENCE_STORE_PATH)
_OPENCLAW_SEARCH_GATEWAY = OpenClawSearchGateway(_OPENCLAW_SEARCH_REPOSITORY)


class SearchQueryRequest(BaseModel):
    query: str
    persona_id: str
    workspace_id: str
    request_id: Optional[str] = None
    trace_id: Optional[str] = None
    environment: str = "paper"
    source_types: List[str] = Field(default_factory=list)
    access_scopes: List[str] = Field(default_factory=lambda: ["public"])
    license_scopes: List[str] = Field(default_factory=lambda: ["internal", "open"])
    top_k: int = 5


class ToolInvokeRequest(BaseModel):
    session_id: str
    tool_name: str
    args: Optional[Any] = None
    mode: Optional[str] = None
    operator_role: Optional[str] = None
    operatorRole: Optional[str] = None
    confirmed: Optional[Any] = None
    confirm_token: Optional[str] = None
    confirmToken: Optional[str] = None
    control_mode: Optional[Dict[str, Any]] = None
    controlMode: Optional[Dict[str, Any]] = None


class WorkflowTriggerRequest(BaseModel):
    workflow_ref: str
    context: Optional[Any] = None
    mode: Optional[str] = None
    operator_role: Optional[str] = None
    operatorRole: Optional[str] = None
    confirmed: Optional[Any] = None
    confirm_token: Optional[str] = None
    confirmToken: Optional[str] = None
    control_mode: Optional[Dict[str, Any]] = None
    controlMode: Optional[Dict[str, Any]] = None


@app.post("/api/openclaw-adapter/search/query")
def query_search(
    req: SearchQueryRequest,
    x_operator_id: Optional[str] = Header(default=None, alias="X-Operator-Id"),
    x_trace_id: Optional[str] = Header(default=None, alias="X-Trace-Id"),
) -> JSONResponse:
    if not x_operator_id:
        return JSONResponse(
            status_code=401,
            content={
                "status": "search_error",
                "error_code": "SEARCH_OPERATOR_REQUIRED",
                "message": "X-Operator-Id header is required.",
            },
        )
    try:
        _OPENCLAW_SEARCH_REPOSITORY.reload()
        result = _OPENCLAW_SEARCH_GATEWAY.search(
            {
                "request_id": req.request_id or f"openclaw-search-{x_operator_id}",
                "trace_id": req.trace_id or x_trace_id or f"trace-openclaw-search-{x_operator_id}",
                "query": req.query,
                "persona_id": req.persona_id,
                "workspace_id": req.workspace_id,
                "environment": req.environment,
                "source_types": req.source_types,
                "access_scopes": req.access_scopes,
                "license_scopes": req.license_scopes,
                "top_k": req.top_k,
            }
        )
    except OpenClawSearchPolicyError as exc:
        return JSONResponse(
            status_code=400,
            content={
                "status": "search_error",
                "error_code": "SEARCH_POLICY_ERROR",
                "message": str(exc),
            },
        )
    return JSONResponse(status_code=200, content=result)


@app.get("/api/openclaw-adapter/tools/policy")
def get_tool_policy() -> Dict[str, Any]:
    return _BRIDGE_POLICY.to_dict()


@app.get("/api/openclaw-adapter/tools")
def list_tools(
    agent_id: str,
    session_id: Optional[str] = None,
    mode: Optional[str] = None,
    operator_role: Optional[str] = None,
    x_operator_id: Optional[str] = Header(default=None, alias="X-Operator-Id"),
    x_operator_role: Optional[str] = Header(default=None, alias="X-Operator-Role"),
) -> JSONResponse:
    if not x_operator_id:
        return JSONResponse(
            status_code=401,
            content={
                "status": "bridge_error",
                "error_code": "BRIDGE_OPERATOR_REQUIRED",
                "message": "X-Operator-Id header is required.",
            },
        )
    try:
        result = _BRIDGE.list_effective_tools(
            agent_id=agent_id,
            session_id=session_id,
            operator_id=x_operator_id,
            mode=mode,
            operator_role=operator_role or x_operator_role,
            upstream=_upstream_client_or_none(),
        )
    except BridgeError as exc:
        return _bridge_error_response(exc)
    return JSONResponse(status_code=200, content=result)


@app.post("/api/openclaw-adapter/tools/invoke")
def invoke_tool(
    req: ToolInvokeRequest,
    x_operator_id: Optional[str] = Header(default=None, alias="X-Operator-Id"),
    x_operator_role: Optional[str] = Header(default=None, alias="X-Operator-Role"),
    x_assistant_mode: Optional[str] = Header(default=None, alias="X-Assistant-Mode"),
    x_trace_id: Optional[str] = Header(default=None, alias="X-Trace-Id"),
) -> JSONResponse:
    if not x_operator_id:
        return JSONResponse(
            status_code=401,
            content={
                "status": "bridge_error",
                "error_code": "BRIDGE_OPERATOR_REQUIRED",
                "message": "X-Operator-Id header is required.",
            },
        )
    try:
        result = _BRIDGE.invoke_tool(
            session_id=req.session_id,
            tool_name=req.tool_name,
            args=req.args,
            operator_id=x_operator_id,
            mode=req.mode or x_assistant_mode or _mode_from_control_mode(req.control_mode or req.controlMode),
            operator_role=req.operator_role or req.operatorRole or x_operator_role,
            confirmed=req.confirmed is True,
            confirm_token=req.confirm_token or req.confirmToken,
            control_mode=req.control_mode or req.controlMode,
            trace_id=x_trace_id,
            upstream=_upstream_client_or_none(),
        )
    except BridgeError as exc:
        return _bridge_error_response(exc)
    return JSONResponse(status_code=200, content=result)


@app.post("/api/openclaw-adapter/workflows/trigger")
def trigger_workflow(
    req: WorkflowTriggerRequest,
    x_operator_id: Optional[str] = Header(default=None, alias="X-Operator-Id"),
    x_operator_role: Optional[str] = Header(default=None, alias="X-Operator-Role"),
    x_assistant_mode: Optional[str] = Header(default=None, alias="X-Assistant-Mode"),
    x_trace_id: Optional[str] = Header(default=None, alias="X-Trace-Id"),
) -> JSONResponse:
    if not x_operator_id:
        return JSONResponse(
            status_code=401,
            content={
                "status": "bridge_error",
                "error_code": "BRIDGE_OPERATOR_REQUIRED",
                "message": "X-Operator-Id header is required.",
            },
        )
    try:
        result = _BRIDGE.trigger_workflow(
            workflow_ref=req.workflow_ref,
            context=req.context,
            operator_id=x_operator_id,
            mode=req.mode or x_assistant_mode or _mode_from_control_mode(req.control_mode or req.controlMode),
            operator_role=req.operator_role or req.operatorRole or x_operator_role,
            confirmed=req.confirmed is True,
            confirm_token=req.confirm_token or req.confirmToken,
            control_mode=req.control_mode or req.controlMode,
            trace_id=x_trace_id,
            upstream=_upstream_client_or_none(),
        )
    except BridgeError as exc:
        return _bridge_error_response(exc)
    return JSONResponse(status_code=200, content=result)


@app.get("/api/openclaw-adapter/workflows/jobs/{job_id}")
def get_workflow_job(job_id: str) -> JSONResponse:
    try:
        result = _client().get_job(job_id)
        return JSONResponse(status_code=200, content={"status": "ok", "job": result})
    except UpstreamClientError as exc:
        return _error_response(exc)


@app.get("/api/openclaw-adapter/audit/invocations")
def list_bridge_audit(
    session_id: Optional[str] = None,
    operator_id: Optional[str] = None,
    limit: int = 100,
) -> JSONResponse:
    entries = _BRIDGE_AUDIT.read(session_id=session_id, operator_id=operator_id, limit=limit)
    return JSONResponse(
        status_code=200,
        content={"status": "ok", "count": len(entries), "entries": entries},
    )


# ---------------------------------------------------------------------------
# Paper broker adapter (gated by OPENCLAW_PAPER_ADAPTER_ENABLED)
# Live orders are always rejected regardless of gate state.
# ---------------------------------------------------------------------------

_PAPER_BROKER_AUDIT = PaperBrokerAuditLog()
_PAPER_BROKER = PaperBrokerAdapter(
    enabled=_PAPER_ADAPTER_ENABLED,
    broker_url=_BROKER_SIDECAR_URL,
    runtime_manager_url=_RUNTIME_MANAGER_URL,
    audit_log=_PAPER_BROKER_AUDIT,
)

_LIVE_GATE_AUDIT = LiveGateAuditLog()
_LIVE_GATE = LiveGateAdapter(
    enabled=_LIVE_ADAPTER_ENABLED,
    runtime_manager_url=_RUNTIME_MANAGER_URL,
    audit_log=_LIVE_GATE_AUDIT,
)

def _dummy_runner(payload: Dict[str, Any]) -> Any:
    return {"status": "ok"}

_ASSISTANT_MOUNTS = AssistantCredentialMounts()
_CODEX_PROVIDER = AssistantCodexProvider(mounts=_ASSISTANT_MOUNTS)
_CLAUDE_PROVIDER = AssistantClaudeProvider(mounts=_ASSISTANT_MOUNTS)
_OPENCLAW_AGENT_PROVIDER = AssistantOpenClawProvider()
_PROVIDER_REGISTRY = AssistantProviderRegistry()
_CODEX_RUNTIME = AssistantProviderRuntime(runner=_CODEX_PROVIDER.invoke)
_ASSISTANT_RUNTIME = AssistantProviderRuntime(runner=_dummy_runner)


def _paper_broker_error_response(exc: PaperBrokerAdapterError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content=exc.to_payload())


class PaperOrderRequest(BaseModel):
    capital_pool_id: str
    strategy_id: str
    symbol: str
    qty: float
    side: str
    order_type: str = "market"
    limit_price: Optional[float] = None


@app.post("/api/openclaw-adapter/broker/paper/orders")
def submit_paper_order(
    req: PaperOrderRequest,
    x_operator_id: Optional[str] = Header(default=None, alias="X-Operator-Id"),
    x_trace_id: Optional[str] = Header(default=None, alias="X-Trace-Id"),
) -> JSONResponse:
    if not x_operator_id:
        return JSONResponse(
            status_code=401,
            content={
                "status": "paper_broker_error",
                "error_code": "OPERATOR_REQUIRED",
                "message": "X-Operator-Id header is required for paper order submission.",
            },
        )
    try:
        result = _PAPER_BROKER.submit_paper_order(
            capital_pool_id=req.capital_pool_id,
            strategy_id=req.strategy_id,
            symbol=req.symbol,
            qty=req.qty,
            side=req.side,
            order_type=req.order_type,
            limit_price=req.limit_price,
            operator_id=x_operator_id,
            trace_id=x_trace_id,
        )
    except PaperBrokerAdapterError as exc:
        return _paper_broker_error_response(exc)
    return JSONResponse(status_code=201, content=result)


@app.get("/api/openclaw-adapter/broker/paper/orders")
def list_paper_orders(
    capital_pool_id: Optional[str] = None,
    strategy_id: Optional[str] = None,
    limit: int = 100,
) -> JSONResponse:
    try:
        result = _PAPER_BROKER.list_paper_orders(
            capital_pool_id=capital_pool_id,
            strategy_id=strategy_id,
            limit=limit,
        )
    except PaperBrokerAdapterError as exc:
        return _paper_broker_error_response(exc)
    return JSONResponse(status_code=200, content=result)


@app.get("/api/openclaw-adapter/broker/paper/orders/{order_id}")
def get_paper_order(order_id: str) -> JSONResponse:
    try:
        result = _PAPER_BROKER.get_paper_order(order_id)
    except PaperBrokerAdapterError as exc:
        return _paper_broker_error_response(exc)
    return JSONResponse(status_code=200, content=result)


@app.post("/api/openclaw-adapter/broker/paper/orders/{order_id}/cancel")
def cancel_paper_order(
    order_id: str,
    x_operator_id: Optional[str] = Header(default=None, alias="X-Operator-Id"),
    x_trace_id: Optional[str] = Header(default=None, alias="X-Trace-Id"),
) -> JSONResponse:
    if not x_operator_id:
        return JSONResponse(
            status_code=401,
            content={
                "status": "paper_broker_error",
                "error_code": "OPERATOR_REQUIRED",
                "message": "X-Operator-Id header is required for paper order cancellation.",
            },
        )
    try:
        result = _PAPER_BROKER.cancel_paper_order(
            order_id,
            operator_id=x_operator_id,
            trace_id=x_trace_id,
        )
    except PaperBrokerAdapterError as exc:
        return _paper_broker_error_response(exc)
    return JSONResponse(status_code=200, content=result)


@app.post("/api/openclaw-adapter/broker/live/orders")
def reject_live_order(
    x_operator_id: Optional[str] = Header(default=None, alias="X-Operator-Id"),
) -> JSONResponse:
    try:
        _LIVE_GATE.reject_live_order(operator_id=x_operator_id)
    except LiveGateError as exc:
        return _live_gate_error_response(exc)
    # unreachable — reject_live_order always raises
    return JSONResponse(status_code=403, content={"status": "live_gate_error", "error_code": "LIVE_EXECUTION_DISABLED"})  # pragma: no cover


@app.post("/api/openclaw-adapter/broker/canary/orders")
def reject_canary_order(
    x_operator_id: Optional[str] = Header(default=None, alias="X-Operator-Id"),
) -> JSONResponse:
    _PAPER_BROKER_AUDIT.record(
        {
            "event": "canary_order_rejected",
            "operator_id": x_operator_id or "",
            "is_real_order": False,
            "is_real_capital": False,
            "canary_enabled": False,
            "configured_gate_enabled": _CANARY_ADAPTER_ENABLED,
            "outcome": "rejected",
        }
    )
    return JSONResponse(
        status_code=403,
        content={
            "status": "canary_gate_error",
            "error_code": "CANARY_EXECUTION_DISABLED",
            "message": (
                "Canary broker execution is disabled. OpenClaw canary orders are not accepted "
                "until a separate activation gate explicitly enables this path."
            ),
            "gate": "canary_execution",
            "details": {
                "canary_enabled": False,
                "configured_gate_enabled": _CANARY_ADAPTER_ENABLED,
                "configured_gate": "OPENCLAW_CANARY_ADAPTER_ENABLED",
                "allowed_scope": "canary_gate_not_enabled",
                "is_real_order": False,
                "is_real_capital": False,
            },
        },
    )


# ---------------------------------------------------------------------------
# Live gate harness (gated by OPENCLAW_LIVE_ADAPTER_ENABLED + all gate checks)
# Live execution is always denied — only dry handoff is supported.
# ---------------------------------------------------------------------------


def _live_gate_error_response(exc: LiveGateError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content=exc.to_payload())


class LiveGateValidateRequest(BaseModel):
    capital_pool_id: str


class LiveGateDryHandoffRequest(BaseModel):
    capital_pool_id: str
    strategy_id: str
    symbol: str
    qty: float
    side: str
    order_type: str = "market"
    limit_price: Optional[float] = None


@app.get("/api/openclaw-adapter/broker/live/gate/status")
def live_gate_status() -> JSONResponse:
    """Return current live gate capability and configuration status."""
    return JSONResponse(
        status_code=200,
        content={
            "status": "ok",
            "live_gate_enabled": _LIVE_GATE.enabled,
            "live_execution_enabled": False,
            **_LIVE_GATE.capability_snapshot(),
        },
    )


@app.post("/api/openclaw-adapter/broker/live/gate/validate")
def live_gate_validate(
    req: LiveGateValidateRequest,
    x_operator_id: Optional[str] = Header(default=None, alias="X-Operator-Id"),
    x_human_approval_token: Optional[str] = Header(default=None, alias="X-Human-Approval-Token"),
) -> JSONResponse:
    """Run all live gate checks for a capital pool without performing a handoff.

    Returns 200 with gate attestation when all gates pass.
    Returns 403/409/503 with structured error when any gate fails.
    """
    if not x_operator_id:
        return JSONResponse(
            status_code=401,
            content={
                "status": "live_gate_error",
                "error_code": "OPERATOR_REQUIRED",
                "message": "X-Operator-Id header is required for live gate checks.",
            },
        )
    try:
        attestation = _LIVE_GATE.check_all_gates(
            capital_pool_id=req.capital_pool_id,
            human_approval_token=x_human_approval_token or "",
            operator_id=x_operator_id,
        )
    except LiveGateError as exc:
        return _live_gate_error_response(exc)
    return JSONResponse(status_code=200, content={"status": "ok", "attestation": attestation})


@app.post("/api/openclaw-adapter/broker/live/gate/dry-handoff")
def live_gate_dry_handoff(
    req: LiveGateDryHandoffRequest,
    x_operator_id: Optional[str] = Header(default=None, alias="X-Operator-Id"),
    x_human_approval_token: Optional[str] = Header(default=None, alias="X-Human-Approval-Token"),
    x_trace_id: Optional[str] = Header(default=None, alias="X-Trace-Id"),
) -> JSONResponse:
    """Validate all live gate checks and record a dry handoff intent.

    No real broker execution occurs.  Returns a structured preview payload
    with full gate attestation.  The audit log records the intent regardless
    of gate outcome.
    """
    if not x_operator_id:
        return JSONResponse(
            status_code=401,
            content={
                "status": "live_gate_error",
                "error_code": "OPERATOR_REQUIRED",
                "message": "X-Operator-Id header is required for live gate dry handoff.",
            },
        )
    try:
        result = _LIVE_GATE.dry_handoff(
            capital_pool_id=req.capital_pool_id,
            strategy_id=req.strategy_id,
            symbol=req.symbol,
            qty=req.qty,
            side=req.side,
            order_type=req.order_type,
            limit_price=req.limit_price,
            operator_id=x_operator_id,
            human_approval_token=x_human_approval_token or "",
            trace_id=x_trace_id,
        )
    except LiveGateError as exc:
        return _live_gate_error_response(exc)
    return JSONResponse(status_code=200, content=result)


@app.get("/api/openclaw-adapter/broker/live/gate/audit")
def live_gate_audit(
    operator_id: Optional[str] = None,
    capital_pool_id: Optional[str] = None,
    limit: int = 100,
) -> JSONResponse:
    """Return the append-only live gate intent and outcome audit trail."""
    entries = _LIVE_GATE.read_audit(
        operator_id=operator_id,
        capital_pool_id=capital_pool_id,
        limit=limit,
    )
    return JSONResponse(
        status_code=200,
        content={"status": "ok", "count": len(entries), "entries": entries},
    )


@app.get("/api/openclaw-adapter/broker/audit")
def list_paper_broker_audit(
    operator_id: Optional[str] = None,
    capital_pool_id: Optional[str] = None,
    limit: int = 100,
) -> JSONResponse:
    entries = _PAPER_BROKER.read_audit(
        operator_id=operator_id,
        capital_pool_id=capital_pool_id,
        limit=limit,
    )
    return JSONResponse(
        status_code=200,
        content={"status": "ok", "count": len(entries), "entries": entries},
    )


@app.get("/api/openclaw-adapter/broker/capabilities")
def broker_capabilities() -> JSONResponse:
    paper_snap = _PAPER_BROKER.capability_snapshot()
    return JSONResponse(
        status_code=200,
        content={
            "status": "ok",
            # Explicit capability states for sandbox/paper/canary/live
            "sandbox_adapter_state": paper_snap["sandbox_adapter_state"],
            "sandbox_gate": paper_snap["sandbox_gate"],
            "paper_adapter_state": "enabled" if paper_snap["paper_adapter_enabled"] else "gated",
            "paper_adapter_gate": "OPENCLAW_PAPER_ADAPTER_ENABLED",
            "canary_adapter_state": "fail_closed",
            "canary_adapter_gate": "OPENCLAW_CANARY_ADAPTER_ENABLED",
            "live_adapter_state": "fail_closed",
            "live_adapter_gate": "OPENCLAW_LIVE_ADAPTER_ENABLED",
            # Legacy flat fields
            **paper_snap,
            "canary_adapter_enabled": False,
            "canary_execution_enabled": False,
            "canary_gate": "OPENCLAW_CANARY_ADAPTER_ENABLED",
            "canary_allowed_scope": "canary_gate_not_enabled",
            "live_gate": _LIVE_GATE.capability_snapshot(),
        },
    )
