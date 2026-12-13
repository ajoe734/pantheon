"""Real command execution path for operator commands.

Replaces the stub _process_command_stub in main.py with actual execution
that dispatches to the Protected Internal API and records authoritative
status, result, and audit data.
"""
from __future__ import annotations

import json
import http.client
import logging
import os
import re
import urllib.request
import urllib.error
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple
from urllib.parse import quote

from fastapi import HTTPException

from .models import CommandStatus, CommandType
from .command_adapters import ActionUnavailableError, dispatch_domain_command
from .command_adapters.evolution_adapter import resolve_evolution_actor
from .command_adapters.base import (
    _token_tenant,
    bound_tenant,
    evolution_owner_request,
    get_base_url,
    governance_approval_url,
)

log = logging.getLogger(__name__)

_REQUEST_TIMEOUT = int(os.getenv("PANTHEON_COMMAND_TIMEOUT_SECONDS", "30"))
_RUNTIME_MANAGER_CLIENT = None


def _configured_base_url(primary_env: str, *fallback_envs: str) -> str:
    return get_base_url(primary_env, *fallback_envs)


def _internal_url(path: str) -> str:
    base = _configured_base_url("PANTHEON_INTERNAL_API_URL")
    return f"{base}{path}"


def _evolution_url(path: str) -> str:
    base = _configured_base_url("PANTHEON_EVOLUTION_API_URL")
    return f"{base}{path}"


def _governance_approval_url(path: str) -> str:
    return governance_approval_url(path)


def _write_to_governance(
    path: str,
    payload: Dict[str, Any],
    auth_token: Optional[str] = None,
    mfa_token: Optional[str] = None,
) -> Dict[str, Any]:
    url = _governance_approval_url(path)
    return _post_json(url, payload, auth_token=auth_token, mfa_token=mfa_token)


def _capital_url(path: str) -> str:
    """Resolve the Capital service owner API.

    Rebalance and containment execution must terminate at the Capital service;
    the BFF command store is an audit/receipt surface, not capital authority.
    """
    base = _configured_base_url("PANTHEON_CAPITAL_API_URL", "PANTHEON_CAPITAL_SERVICE_URL")
    return f"{base}{path}"


def _runtime_manager_client():
    global _RUNTIME_MANAGER_CLIENT
    if _RUNTIME_MANAGER_CLIENT is not None:
        return _RUNTIME_MANAGER_CLIENT

    import importlib.util

    module_path = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "..", "runtime-manager", "runtime_manager_client.py")
    )
    spec = importlib.util.spec_from_file_location("pantheon_runtime_manager_client", module_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load runtime_manager_client from {module_path!r}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _RUNTIME_MANAGER_CLIENT = mod.RuntimeManagerClient()
    return _RUNTIME_MANAGER_CLIENT


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_jwt_payload(token: str) -> Dict[str, Any]:
    try:
        parts = token.split(".")
        if len(parts) == 3:
            payload_b64 = parts[1]
            padding = len(payload_b64) % 4
            if padding:
                payload_b64 += "=" * (4 - padding)
            import base64
            payload_bytes = base64.b64decode(payload_b64)
            return json.loads(payload_bytes.decode("utf-8"))
    except Exception:
        pass
    return {}


def _extract_actor_id(auth_token: Optional[str]) -> str:
    if not auth_token:
        return "operator-command"
    token = auth_token.strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    if token.startswith("ey") and "." in token:
        jwt_payload = _parse_jwt_payload(token)
        return jwt_payload.get("sub") or jwt_payload.get("actor_id") or "operator-command"
    parts = token.split(":")
    if parts and parts[0].strip():
        return parts[0].strip()
    return "operator-command"


def _actor_context(
    params: Dict[str, Any],
    auth_token: Optional[str] = None,
    mfa_token: Optional[str] = None,
) -> tuple[str, str]:
    """Resolve actor_id/actor_role for governance-owned evolution commands.

    Both fields are bound to the verified principal; see resolve_evolution_actor.
    """
    return resolve_evolution_actor(params, auth_token, mfa_token=mfa_token)


# The BFF authorizes 'admin' operators to execute evolution mutations
# (_MUTATION_EXECUTION_ROLES / the admin-gated checks in bff/main.py), but
# services/control-plane/governance/evolution_decision.py's EvolutionActorRole
# enum has no 'admin' member — EXECUTION_ROLES only recognizes
# evolution_controller/operator. Sending "admin" straight through used to
# raise an unhandled ValueError inside the evolution service instead of a
# clean 4xx. Map any non-controller user execution role onto "operator" specifically
# for evolution execution payloads.
def _evolution_actor_role(actor_role: str) -> str:
    if actor_role == "evolution_controller":
        return actor_role
    return "operator"


def _record_outcome_for_target(url: str, ok: bool, status_code: int, detail: Optional[str] = None) -> None:
    try:
        from services.control_plane.bff.downstream_health_monitor import DownstreamTarget, get_downstream_health_monitor
        monitor = get_downstream_health_monitor()
        if monitor is None:
            return
        registry = monitor._resolve_target_registry()
        matched_target_name = None
        for name, target in registry.items():
            base_url = target.base_url.rstrip("/")
            if url.startswith(base_url):
                matched_target_name = name
                break
        if matched_target_name:
            monitor.record_downstream_outcome(
                target_name=matched_target_name,
                ok=ok,
                status_code=status_code,
                detail=detail,
            )
    except Exception as exc:
        log.debug("failed to record downstream outcome for %s: %s", url, exc)


def _post_json(
    url: str,
    payload: Dict[str, Any],
    auth_token: Optional[str] = None,
    mfa_token: Optional[str] = None,
    tenant_id: Optional[str] = None,
) -> Dict[str, Any]:
    """POST JSON to url and return parsed response. Raises on HTTP error."""
    data = json.dumps(payload).encode("utf-8")
    headers: Dict[str, str] = {"Content-Type": "application/json", "X-Pantheon-Service": "control-plane-bff"}
    trusted_tenant = bound_tenant(payload, tenant_id, auth_token)
    if trusted_tenant:
        headers["X-Tenant-Id"] = trusted_tenant
    if auth_token:
        headers["Authorization"] = auth_token if auth_token.startswith("Bearer ") else f"Bearer {auth_token}"
    if mfa_token:
        headers["X-MFA-Token"] = mfa_token
    req = urllib.request.Request(
        url,
        data=data,
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=_REQUEST_TIMEOUT) as resp:
            status_code = int(resp.status)
            body = json.loads(resp.read().decode("utf-8"))
            _record_outcome_for_target(url, ok=True, status_code=status_code)
            return body
    except urllib.error.HTTPError as exc:
        _record_outcome_for_target(url, ok=False, status_code=int(exc.code), detail=f"HTTP {exc.code}")
        raise
    except Exception as exc:
        _record_outcome_for_target(url, ok=False, status_code=-1, detail=str(exc))
        raise


def _post_evolution_owner(url: str, payload: Dict[str, Any], auth_token: Optional[str] = None) -> Dict[str, Any]:
    """POST to the Evolution owner with the service credential and the verified caller tenant.

    The operator JWT is only used to bind the tenant; it is never forwarded.
    """
    return evolution_owner_request(
        url, caller_token=auth_token, method="POST", payload=payload, timeout=_REQUEST_TIMEOUT
    )


def _get_json(
    url: str,
    auth_token: Optional[str] = None,
    mfa_token: Optional[str] = None,
    tenant_id: Optional[str] = None,
    timeout: Optional[float] = None,
) -> Any:
    """GET JSON from an owner API for post-error receipt reconciliation."""
    headers: Dict[str, str] = {"Accept": "application/json", "X-Pantheon-Service": "control-plane-bff"}
    trusted = bound_tenant({}, tenant_id, auth_token) if (auth_token or tenant_id) else None
    if trusted:
        headers["X-Tenant-Id"] = trusted
    if auth_token:
        headers["Authorization"] = auth_token if auth_token.startswith("Bearer ") else f"Bearer {auth_token}"
    if mfa_token:
        headers["X-MFA-Token"] = mfa_token
    effective_timeout = _REQUEST_TIMEOUT if timeout is None else min(float(_REQUEST_TIMEOUT), float(timeout))
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        if effective_timeout <= 0.0:
            raise TimeoutError("Owner GET request read budget exhausted")
        with urllib.request.urlopen(req, timeout=effective_timeout) as resp:
            status_code = int(resp.status)
            body = json.loads(resp.read().decode("utf-8"))
            _record_outcome_for_target(url, ok=True, status_code=status_code)
            return body
    except urllib.error.HTTPError as exc:
        _record_outcome_for_target(url, ok=False, status_code=int(exc.code), detail=f"HTTP {exc.code}")
        raise
    except Exception as exc:
        _record_outcome_for_target(url, ok=False, status_code=-1, detail=str(exc))
        raise


def _owner_post_may_have_committed(exc: Exception) -> bool:
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code == 409 or exc.code >= 500
    return isinstance(
        exc,
        (
            urllib.error.URLError,
            TimeoutError,
            ConnectionError,
            http.client.IncompleteRead,
            http.client.RemoteDisconnected,
            http.client.BadStatusLine,
            json.JSONDecodeError,
            UnicodeDecodeError,
            EOFError,
        ),
    )


# The real internal rollback-execute API (services/control-plane/internal/
# internal_api.py::execute_rollback) reports its terminal state as "executed",
# not "completed". The governance canonical status is normalized to
# "completed" for any of these so the same-command replay short-circuit below
# actually recognizes a prior completion instead of re-dispatching the
# rollback action on every retry.
_ROLLBACK_TERMINAL_STATUSES = frozenset({"completed", "executed", "succeeded", "success"})


def _record_matches(record: Dict[str, Any], expected: Dict[str, Any], fields: tuple[str, ...]) -> bool:
    def field_matches(actual: Any, wanted: Any) -> bool:
        # The owner stamps server-bound keys (tenant_id) into metadata; every requested key must match.
        if isinstance(wanted, dict) and isinstance(actual, dict):
            return all(actual.get(key) == value for key, value in wanted.items())
        return actual == wanted

    return all(
        field not in expected
        or expected.get(field) is None
        or field_matches(record.get(field), expected.get(field))
        for field in fields
    )


_CAPITAL_POOL_SEMANTIC_FIELDS = (
    "pool_id", "name", "owner_id", "owner_type", "status", "description",
    "currency", "budget", "risk_policy_ref", "single_runtime_enforced", "metadata",
)

_CAPITAL_BINDING_SEMANTIC_FIELDS = (
    "binding_id", "persona_id", "capital_pool_id", "capital_sleeve_id", "role",
    "allowed_deployment_scope", "mandate", "budget", "effective_from", "effective_to",
    "created_by", "metadata",
)


def _reconcile_create(path: str, entity_id: str, id_key: str, name: str, payload: Dict[str, Any], fields: tuple[str, ...], auth_token: Optional[str], tenant_id: Optional[str]) -> Dict[str, Any]:
    if not entity_id:
        raise ValueError(f"{name} create requires a stable {id_key}")
    kw = {"tenant_id": str(tenant_id).strip()} if tenant_id else {}
    try:
        body = _post_json(_capital_url(path), payload, auth_token=auth_token, **kw)
    except Exception as exc:
        if not _owner_post_may_have_committed(exc):
            raise
        try:
            body = _get_json(_capital_url(f"{path}/{quote(entity_id, safe='')}"), auth_token=auth_token, **kw)
        except Exception:
            raise exc
        if not _record_matches(body, payload, fields):
            raise exc
        body = {**body, "idempotent_replay": True}
    if str(body.get(id_key) or body.get("id") or "").strip() != entity_id:
        raise RuntimeError(f"Capital authority returned a {name.lower()} with the wrong stable identity")
    if not _record_matches(body, payload, fields):
        raise RuntimeError(f"Capital authority returned a {name.lower()} with mismatched create semantics")
    return body


def create_capital_pool(
    payload: Dict[str, Any],
    auth_token: Optional[str] = None,
    tenant_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Create a stable CapitalPool at its owner, reconciling ambiguous outcomes."""
    return _reconcile_create("/api/capital-pools", str(payload.get("pool_id") or "").strip(), "pool_id", "CapitalPool", payload, _CAPITAL_POOL_SEMANTIC_FIELDS, auth_token, tenant_id)


def create_capital_binding(
    payload: Dict[str, Any],
    auth_token: Optional[str] = None,
    tenant_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Create a stable PersonaCapitalBinding at its owner with GET reconciliation."""
    return _reconcile_create("/api/bindings", str(payload.get("binding_id") or "").strip(), "binding_id", "PersonaCapitalBinding", payload, _CAPITAL_BINDING_SEMANTIC_FIELDS, auth_token, tenant_id)


def create_capital_rebalance_proposal(
    payload: Dict[str, Any],
    auth_token: Optional[str] = None,
    tenant_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Persist an auditable proposal through the Capital owner boundary."""
    kw = {"tenant_id": str(tenant_id).strip()} if tenant_id else {}
    body = _post_json(_capital_url("/api/rebalances"), payload, auth_token=auth_token, **kw)
    rebalance_id = str(body.get("rebalance_id") or body.get("id") or "").strip()
    if not rebalance_id:
        raise RuntimeError("Capital authority returned a proposal without rebalance_id")
    return body


def _reconcile_owner_receipt(
    kind: str,
    command_id: str,
    validate: Any,
    auth_token: Optional[str] = None,
    tenant_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Read the owner's committed receipt (``rebalances``/``containments``) after an ambiguous POST."""
    kw = {"tenant_id": str(tenant_id).strip()} if tenant_id else {}
    receipt = _get_json(
        _capital_url(f"/api/{kind}/receipts/{quote(command_id, safe='')}"),
        auth_token=auth_token,
        **kw,
    )
    try:
        return validate(receipt)
    except RuntimeError:
        return None


def _post_owner_with_reconcile(
    path: str,
    payload: Dict[str, Any],
    *,
    kind: str,
    command_id: str,
    validate: Any,
    auth_token: Optional[str] = None,
    **kw: Any,
) -> Dict[str, Any]:
    try:
        body = _post_json(_capital_url(path), payload, auth_token=auth_token, **kw)
    except Exception as exc:
        if not _owner_post_may_have_committed(exc):
            raise
        try:
            reconciled = _reconcile_owner_receipt(kind, command_id, validate, auth_token, **kw)
        except Exception:
            raise exc
        if reconciled is None:
            raise exc
        body = {**reconciled, "owner_receipt_reconciled": True}
    return validate(body)


def _validate_owner_receipt(body: Any, command_id: str, kind: str) -> Dict[str, Any]:
    if not isinstance(body, dict):
        raise RuntimeError(f"Capital authority returned a non-object {kind} receipt")
    if str(body.get("command_id") or "") != command_id:
        raise RuntimeError(f"Capital authority returned a {kind} receipt for the wrong command")
    return body


def _validate_rebalance_apply_receipt(
    body: Any,
    *,
    rebalance_id: str,
    command_id: str,
    approval_ref: str,
) -> Dict[str, Any]:
    body = _validate_owner_receipt(body, command_id, "rebalance")
    if str(body.get("rebalance_id") or "") != rebalance_id:
        raise RuntimeError("Capital authority returned a rebalance receipt for the wrong proposal")
    if str(body.get("approval_ref") or "") != approval_ref:
        raise RuntimeError("Capital authority returned a rebalance receipt for the wrong approval")
    if body.get("authoritative_capital_readback") is not True or body.get("authoritative_capital_state_applied") is not True:
        raise RuntimeError("Capital authority did not confirm atomic rebalance application")
    return body


def _validate_containment_receipt(body: Any, *, command_id: str, persona_id: str) -> Dict[str, Any]:
    body = _validate_owner_receipt(body, command_id, "containment")
    if str(body.get("persona_id") or "") != persona_id:
        raise RuntimeError("Capital authority returned a containment receipt for the wrong Persona")
    st = str(body.get("containment_state") or body.get("state") or "").strip()
    if st not in {"frozen", "suspended", "risk_off", "retired"} or not (body.get("authoritative_containment_readback") and body.get("authoritative_capital_readback") and body.get("authoritative_capital_state_applied")):
        raise RuntimeError("Capital authority did not confirm terminal containment state")
    return body


# --------------------------------------------------------------------------- #
# Command dispatch table
# --------------------------------------------------------------------------- #

def _execute_approve_deployment(
    command_id: str, params: Dict[str, Any],
    auth_token: Optional[str] = None, mfa_token: Optional[str] = None,
) -> Dict[str, Any]:
    """Dispatch ApproveDeployment to internal API /deployments/<plan_id>/approve."""
    plan_id = params.get("deployment_plan_id")
    payload = {
        "approval_decision": params.get("approval_decision"),
        "verification_timestamp": params.get("verification_timestamp", _utc_now()),
    }
    url = _internal_url(f"/api/internal/v1/deployments/{plan_id}/approve")
    body = _post_json(url, payload, auth_token=auth_token, mfa_token=mfa_token)
    return {
        "approval_decision_id": body.get("approval_decision_id"),
        "target_plan_id": body.get("target_plan_id"),
        "state_after": body.get("state_after"),
        "audit_id": body.get("audit_id"),
        "command_id": command_id,
        "verification_timestamp": body.get("verification_timestamp"),
    }


def _execute_pause_runtime(
    command_id: str, params: Dict[str, Any],
    auth_token: Optional[str] = None, mfa_token: Optional[str] = None,
) -> Dict[str, Any]:
    """Dispatch PauseRuntime to internal API /runtimes/<binding_id>/pause."""
    binding_id = params.get("runtime_binding_id") or params.get("binding_id")
    pause_action = params.get("pause_action", "pause")
    payload = {
        "pause_action": pause_action,
        "duration_seconds": params.get("duration_seconds", 3600),
        "reason": params.get("reason", ""),
    }
    if "pause_new_entries" in params:
        payload["pause_new_entries"] = params.get("pause_new_entries")
    if "cancel_open_orders" in params:
        payload["cancel_open_orders"] = params.get("cancel_open_orders")
    url = _internal_url(f"/api/internal/v1/runtimes/{binding_id}/pause")
    body = _post_json(url, payload, auth_token=auth_token, mfa_token=mfa_token)
    return {
        "command_id": command_id,
        "runtime_id": params.get("runtime_id"),
        "runtime_binding_id": body.get("runtime_binding_id"),
        "pause_action": body.get("pause_action", pause_action),
        "pause_expires_at": body.get("pause_expires_at"),
        "status": body.get("status"),
        "status_after": body.get("status_after"),
        "duration_seconds": body.get("duration_seconds"),
        "reason": body.get("reason"),
        "pause_new_entries": params.get("pause_new_entries"),
        "cancel_open_orders": params.get("cancel_open_orders"),
    }


def _execute_rollback(
    command_id: str, params: Dict[str, Any],
    auth_token: Optional[str] = None, mfa_token: Optional[str] = None,
) -> Dict[str, Any]:
    """Dispatch ExecuteRollback to internal API /rollbacks/execute."""
    target_id = params.get("target_id", "unknown")

    # Generate deterministic rollback ID based on command_id
    import hashlib
    h = hashlib.sha256(command_id.encode("utf-8")).hexdigest()[:8]
    rollback_id = f"rb-{target_id}-{h}"

    # Check if this rollback has already been recorded in governance
    existing_gov = None
    try:
        url = _governance_approval_url(f"/api/governance/rollbacks/{rollback_id}")
        existing_gov = _get_json(url, auth_token=auth_token, mfa_token=mfa_token)
    except Exception:
        pass

    if existing_gov and existing_gov.get("status") in _ROLLBACK_TERMINAL_STATUSES:
        return {
            "rollback_id": rollback_id,
            "command_id": command_id,
            "runtime_id": existing_gov.get("runtime_id") or params.get("runtime_id"),
            "runtime_binding_id": existing_gov.get("runtime_binding_id") or params.get("runtime_binding_id") or target_id,
            "target_artifact_id": existing_gov.get("target_artifact_id") or params.get("target_artifact_id"),
            "rollback_action_type": existing_gov.get("action_type") or params.get("rollback_action_type"),
            "status": "completed",
            "tracking_url": f"/api/internal/v1/commands/{command_id}",
        }

    try:
        actor_id, actor_role = _actor_context(params, auth_token=auth_token, mfa_token=mfa_token)
    except Exception:
        actor_id = _extract_actor_id(auth_token)
        actor_role = "operator"

    # The canonical governance record requires runtime_id; callers commonly
    # only supply target_id (see _ROLLBACK_REQUIRED in bff/main.py, which does
    # not list runtime_id). Derive it from the runtime/binding identifiers we
    # already have rather than sending a bare POST that 400s.
    runtime_id = (
        params.get("runtime_id")
        or params.get("runtime_binding_id")
        or params.get("binding_id")
        or target_id
    )

    timestamp = _utc_now()
    gov_payload = {
        "rollback_id": rollback_id,
        "id": rollback_id,
        "runtime_id": runtime_id,
        "runtime_binding_id": params.get("runtime_binding_id") or params.get("target_id") or params.get("binding_id"),
        "action_type": params.get("rollback_action_type") or "replace",
        "status": "initiated",
        "target_artifact_id": params.get("target_artifact_id") or params.get("rollback_to_version"),
        "actor": actor_role,
        "identity": actor_id,
        "initiated_at": timestamp,
        "created_at": timestamp,
        "requested_at": timestamp,
        "source_command_id": command_id,
    }

    # Write initiated to governance first before executing side effects
    if not existing_gov or existing_gov.get("status") != "completed":
        _write_to_governance("/api/governance/rollbacks", gov_payload, auth_token=auth_token, mfa_token=mfa_token)

    payload = {
        "rollback_target_type": params.get("rollback_target_type", "deployment"),
        "target_id": target_id,
        "rollback_to_version": params.get("rollback_to_version", "previous"),
        "rollback_id": rollback_id,
    }
    if "rollback_action_type" in params:
        payload["rollback_action_type"] = params.get("rollback_action_type")
    if "target_artifact_id" in params:
        payload["target_artifact_id"] = params.get("target_artifact_id")

    try:
        url = _internal_url("/api/internal/v1/rollbacks/execute")
        body = _post_json(url, payload, auth_token=auth_token, mfa_token=mfa_token)
    except Exception as exc:
        gov_payload["status"] = "failed"
        try:
            gov_payload["transition_actor"] = actor_role
            gov_payload["transition_identity"] = actor_id
            gov_payload["transition_source_command_id"] = command_id
            _write_to_governance("/api/governance/rollbacks", gov_payload, auth_token=auth_token, mfa_token=mfa_token)
        except Exception:
            pass
        raise exc

    raw_status = body.get("status") or "completed"
    normalized_status = "completed" if raw_status in _ROLLBACK_TERMINAL_STATUSES else raw_status
    gov_payload["status"] = normalized_status
    gov_payload["transition_actor"] = actor_role
    gov_payload["transition_identity"] = actor_id
    gov_payload["transition_source_command_id"] = command_id
    _write_to_governance("/api/governance/rollbacks", gov_payload, auth_token=auth_token, mfa_token=mfa_token)

    return {
        "rollback_id": rollback_id,
        "command_id": command_id,
        "runtime_id": runtime_id,
        "runtime_binding_id": params.get("runtime_binding_id") or params.get("target_id"),
        "target_artifact_id": params.get("target_artifact_id"),
        "rollback_action_type": params.get("rollback_action_type"),
        "status": normalized_status,
        "tracking_url": body.get("tracking_url"),
    }


def _execute_activate_kill_switch(
    command_id: str, params: Dict[str, Any],
    auth_token: Optional[str] = None, mfa_token: Optional[str] = None,
) -> Dict[str, Any]:
    """Dispatch ActivateKillSwitch to internal API /kill-switch."""
    payload = {
        "action": "activate",
        "scope": params.get("scope", "all"),
        "scope_id": params.get("scope_id"),
        "severity": params.get("severity"),
        "reason": params.get("trigger_reason") or params.get("reason", "operator_emergency_stop"),
    }
    if "action_override" in params:
        payload["action_override"] = params.get("action_override")
    url = _internal_url("/api/internal/v1/kill-switch")
    body = _post_json(url, payload, auth_token=auth_token, mfa_token=mfa_token)

    kill_switch_order_id = body.get("kill_switch_order_id") or f"ks-{uuid.uuid4().hex[:12]}"
    try:
        actor_id, actor_role = _actor_context(params, auth_token=auth_token, mfa_token=mfa_token)
    except Exception:
        actor_id = _extract_actor_id(auth_token)
        actor_role = "operator"
    timestamp = _utc_now()
    freeze_order_id = f"freeze-{kill_switch_order_id}"
    freeze_payload = {
        "freeze_order_id": freeze_order_id,
        "id": freeze_order_id,
        "status": "active",
        "scope": params.get("scope") or "all",
        "target_id": params.get("scope_id") or "all",
        "actor": actor_role,
        "identity": actor_id,
        "created_at": timestamp,
        "issued_at": timestamp,
        "source_command_id": command_id,
        "reason": params.get("trigger_reason") or params.get("reason") or "Kill switch activation freeze.",
    }
    _write_to_governance("/api/governance/freeze-orders", freeze_payload, auth_token=auth_token, mfa_token=mfa_token)

    return {
        "kill_switch_order_id": kill_switch_order_id,
        "command_id": command_id,
        "runtime_id": params.get("runtime_id"),
        "runtime_binding_id": params.get("runtime_binding_id"),
        "capital_pool_id": params.get("capital_pool_id") or params.get("scope_id"),
        "reduce_exposure_pct": params.get("reduce_exposure_pct"),
        "action": body.get("action"),
        "scope": body.get("scope"),
        "status": body.get("status"),
        "safe_mode_after": body.get("safe_mode_after"),
        "audit_id": body.get("audit_id"),
    }


def _execute_escalate_diff(
    command_id: str, params: Dict[str, Any],
    auth_token: Optional[str] = None, mfa_token: Optional[str] = None,
) -> Dict[str, Any]:
    """Dispatch EscalateDiff to the deployment-plan governance endpoint."""
    plan_id = str(params.get("plan_id") or "").strip()
    if not plan_id:
        raise ValueError("EscalateDiff requires plan_id.")
    payload = {
        "escalation_reason": params.get("escalation_reason"),
    }
    url = _internal_url(f"/api/internal/v1/deployment-plans/{plan_id}/escalate-diff")
    body = _post_json(url, payload, auth_token=auth_token, mfa_token=mfa_token)
    return {
        "command_id": command_id,
        "plan_id": body.get("plan_id", plan_id),
        "status": body.get("status"),
        "audit_id": body.get("audit_id"),
        "escalated_at": body.get("escalated_at"),
    }


def _execute_issue_safe_mode(
    command_id: str, params: Dict[str, Any],
    auth_token: Optional[str] = None, mfa_token: Optional[str] = None,
) -> Dict[str, Any]:
    """Advance runtime-manager safe mode for IssueSafeMode drawer commands."""
    del auth_token, mfa_token

    capital_pool_id = str(params.get("capital_pool_id") or "").strip()
    if not capital_pool_id:
        raise ValueError("IssueSafeMode requires capital_pool_id.")

    target_state = str(params.get("target_state") or "guarded").strip()
    actor_id = str(params.get("actor_id") or "operator-command").strip()
    client = _runtime_manager_client()
    body = client.advance_safe_mode(
        capital_pool_id,
        target_state,
        actor_id=actor_id,
        note=params.get("reason"),
    )
    return {
        "command_id": command_id,
        "runtime_id": params.get("runtime_id"),
        "capital_pool_id": capital_pool_id,
        "safe_mode_level": params.get("safe_mode_level"),
        "safe_mode_after": body.get("safe_mode_state"),
        "actor_id": actor_id,
        "status": "executed",
    }


_PAPER_OPERATOR_ALLOWED_ROLES = ("operator", "approver")
_PAPER_OPERATOR_ADMISSION_GENERIC_ROLES = frozenset({"admin", "approver", "reviewer", "operator"})


def _paper_operator_actor_context(
    params: Dict[str, Any],
    auth_token: Optional[str] = None,
    mfa_token: Optional[str] = None,
) -> Tuple[str, str]:
    """Bind authenticated actor_id and operator/approver role for a paper operator decision."""
    try:
        from services.control_plane.bff.auth.policy import extract_identity

        raw = str(auth_token or "").strip()
        if not raw:
            raise ValueError("missing token")
        if not raw.lower().startswith("bearer "):
            raw = f"Bearer {raw}"
        identity = extract_identity(raw, mfa_token=mfa_token)
    except Exception as exc:
        raise ActionUnavailableError(
            "Paper operator decision requires a verified authenticated principal.",
            error_code="FORBIDDEN",
            suggestion="Act with an authenticated operator or approver identity.",
            downstream_status=403,
        ) from exc

    principal = str(identity.operator_id or "").strip()
    held = [str(r).strip() for r in (identity.roles or []) if str(r).strip()]
    if not principal:
        raise ActionUnavailableError(
            "Paper operator decision requires a verified authenticated principal.",
            error_code="FORBIDDEN",
            downstream_status=403,
        )
    for key in ("actor_id", "approved_by_id"):
        claimed = str(params.get(key) or "").strip()
        if claimed and claimed != principal:
            raise ActionUnavailableError(
                f"{key} does not match the authenticated principal.",
                error_code="FORBIDDEN",
                downstream_status=403,
            )

    effective_params = params
    if (
        params.get("request_hash")
        and str(params.get("actor_role") or "").strip() in _PAPER_OPERATOR_ADMISSION_GENERIC_ROLES
    ):
        effective_params = {k: v for k, v in params.items() if k != "actor_role"}

    named = {
        str(effective_params.get(key)).strip()
        for key in ("approved_by_role", "actor_role")
        if str(effective_params.get(key) or "").strip()
    }
    if len(named) > 1:
        raise ActionUnavailableError(
            "Conflicting actor_role and approved_by_role.",
            error_code="FORBIDDEN",
            downstream_status=403,
        )
    if named:
        role = next(iter(named))
        if role not in held or role not in _PAPER_OPERATOR_ALLOWED_ROLES:
            raise ActionUnavailableError(
                f"Authenticated principal cannot act with paper operator role {role!r}.",
                error_code="FORBIDDEN",
                downstream_status=403,
            )
        return principal, role

    for preferred in _PAPER_OPERATOR_ALLOWED_ROLES:
        if preferred in held:
            return principal, preferred
    raise ActionUnavailableError(
        "Paper operator decision requires the operator or approver role.",
        error_code="FORBIDDEN",
        downstream_status=403,
    )


def _execute_approve_evolution_decision(
    command_id: str, params: Dict[str, Any],
    auth_token: Optional[str] = None, mfa_token: Optional[str] = None,
) -> Dict[str, Any]:
    """Dispatch ApproveEvolutionDecision to the Evolution owner API."""
    decision_id = str(params.get("evolution_decision_id") or "").strip()
    approval_action = str(params.get("approval_action") or "").strip().lower()
    if not decision_id:
        raise ValueError("ApproveEvolutionDecision requires evolution_decision_id.")
    if approval_action not in {"approve", "reject"}:
        raise ValueError("ApproveEvolutionDecision requires approval_action=approve|reject.")

    approval_decision_id = params.get("approval_decision_id")
    if params.get("paper_operator_decision") is True and not approval_decision_id:
        actor_id, actor_role = _paper_operator_actor_context(
            params, auth_token=auth_token, mfa_token=mfa_token
        )
        memo = str(
            params.get("memo")
            or params.get("approval_rationale")
            or params.get("rationale")
            or params.get("note")
            or ""
        ).strip()
        if not memo:
            raise ValueError("Paper operator decision requires a non-empty memo.")
        payload: Dict[str, Any] = {
            "approval_action": approval_action,
            "actor_id": actor_id,
            "actor_role": actor_role,
            "memo": memo,
        }
        url = _evolution_url(
            f"/api/evolution/proposals/{quote(decision_id, safe='')}/paper-operator-decision"
        )
        body = _post_evolution_owner(url, payload, auth_token=auth_token)
        return {
            "authoritative_readback": body,
            "command_id": command_id,
            "evolution_decision_id": body.get("decision_id", decision_id),
            "approval_action": approval_action,
            "decision_state": body.get("decision_state"),
            "approval_decision_id": body.get("approval_decision_id"),
            "risk_level": body.get("risk_level"),
            "paper_operator_decision": True,
        }

    actor_id, actor_role = _actor_context(params, auth_token=auth_token, mfa_token=mfa_token)
    payload = {
        "actor_id": actor_id,
        "actor_role": actor_role,
    }
    if approval_decision_id:
        payload["approval_decision_id"] = approval_decision_id
    note = (
        params.get("approval_rationale")
        or params.get("rationale")
        or params.get("note")
    )
    if note:
        payload["note"] = note

    url = _evolution_url(f"/api/evolution/proposals/{decision_id}/{approval_action}")
    body = _post_evolution_owner(url, payload, auth_token=auth_token)
    return {
        "authoritative_readback": body,
        "command_id": command_id,
        "evolution_decision_id": body.get("decision_id", decision_id),
        "approval_action": approval_action,
        "decision_state": body.get("decision_state"),
        "approval_decision_id": body.get("approval_decision_id"),
        "risk_level": body.get("risk_level"),
    }


_FREEZE_RECEIPT_KIND = "governance_freeze_order"
_FREEZE_QUARANTINE_NOTICE = (
    "Recorded a governance quarantine (FreezeOrder) only. It does not stop trading: "
    "no runtime, broker or capital call is made and no service enforces it."
)
_FREEZE_BOUND_FIELDS = (
    "tenant_id", "target_id", "target_version", "proposal_content_digest", "approval_decision_id",
)


class EvolutionFreezeUnsupportedError(ValueError):
    """The decision is a freeze outside paper candidate_artifact scope."""


def _freeze_order_id_for(decision_id: str) -> str:
    return f"freeze-{decision_id}"


def _owner_get(path: str, auth_token: Optional[str]) -> Dict[str, Any]:
    return evolution_owner_request(_evolution_url(path), caller_token=auth_token, method="GET")


def _existing_bound_freeze_order(
    freeze_order_id: str, binding: Dict[str, Any], decision_id: str, auth_token: Optional[str]
) -> Optional[Dict[str, Any]]:
    """Return the already-recorded FreezeOrder for this decision, or None.

    A retry after a partial failure reuses it; one that is not bound to this
    exact decision is refused rather than overwritten or duplicated.
    """
    try:
        existing = _get_json(
            _governance_approval_url(f"/api/governance/freeze-orders/{quote(freeze_order_id, safe='')}"),
            auth_token=auth_token,
        )
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise
    if not isinstance(existing, dict):
        return None
    bound_decision = str(existing.get("evolution_decision_id") or existing.get("decision_id") or "").strip()
    mismatched = [
        field for field in _FREEZE_BOUND_FIELDS
        if str(existing.get(field) or "").strip() != str(binding.get(field) or "").strip()
    ]
    if bound_decision != decision_id or mismatched or str(existing.get("scope") or "").lower() != "artifact":
        raise ValueError(
            f"FreezeOrder {freeze_order_id} exists but is not bound to this decision "
            f"(mismatched: {mismatched or ['evolution_decision_id/scope']}); refusing to reuse it."
        )
    if str(existing.get("status") or "").lower() != "active":
        raise ValueError(
            f"FreezeOrder {freeze_order_id} is {existing.get('status')!r}, not active; refusing to reuse it."
        )
    return existing


def _execute_paper_artifact_freeze(
    command_id: str, decision_id: str, params: Dict[str, Any], payload: Dict[str, Any],
    actor_id: str, actor_role: str,
    auth_token: Optional[str], mfa_token: Optional[str],
) -> Dict[str, Any]:
    """Execute an approved paper freeze of a candidate_artifact.

    Order: (1) the owner returns the exact receipt binding after re-running
    require_execution_approval (a failure here means no Governance write at
    all); (2) the FreezeOrder is recorded in Governance, bound to the decision,
    or the existing one is reused; (3) /execute is posted with that
    FreezeOrder as the downstream receipt.  The FreezeOrder is a governance
    quarantine record only; nothing here stops trading.
    """
    freeze_order_id = _freeze_order_id_for(decision_id)
    quoted = quote(decision_id, safe="")
    binding = _owner_get(f"/api/evolution/proposals/{quoted}/receipt-binding", auth_token)
    existing = _existing_bound_freeze_order(freeze_order_id, binding, decision_id, auth_token)
    if existing is None:
        timestamp = _utc_now()
        freeze_payload = {
            "freeze_order_id": freeze_order_id,
            "id": freeze_order_id,
            "status": "active",
            "scope": "artifact",
            "evolution_decision_id": decision_id,
            "tenant_id": binding["tenant_id"],
            "target_id": binding["target_id"],
            "target_version": binding["target_version"],
            "proposal_content_digest": binding["proposal_content_digest"],
            "approval_decision_id": binding["approval_decision_id"],
            "actor": actor_role,
            "identity": actor_id,
            "created_at": timestamp,
            "issued_at": timestamp,
            "source_command_id": command_id,
            "reason": params.get("note") or params.get("rationale") or "Evolution paper artifact freeze.",
        }
        _write_to_governance("/api/governance/freeze-orders", freeze_payload, auth_token=auth_token, mfa_token=mfa_token)

    execute_payload = {
        **payload,
        "freeze_mode": "governance_only",
        "force_stage_freeze": False,
        "execution_receipt": {
            "downstream_kind": _FREEZE_RECEIPT_KIND,
            "downstream_ref_id": freeze_order_id,
        },
    }
    body = _post_evolution_owner(
        _evolution_url(f"/api/evolution/proposals/{quoted}/execute"), execute_payload, auth_token=auth_token
    )
    return _freeze_result(command_id, decision_id, body, freeze_order_id, reused=existing is not None)


def _freeze_result(
    command_id: str, decision_id: str, body: Dict[str, Any], freeze_order_id: str, *, reused: bool = False,
) -> Dict[str, Any]:
    execution_result = body.get("execution_result") or {}
    return {
        "authoritative_readback": body,
        "command_id": command_id,
        "evolution_decision_id": body.get("decision_id", decision_id),
        "action_type": body.get("action_type"),
        "decision_state": body.get("decision_state"),
        "execution_result": execution_result,
        "execution_ref_id": execution_result.get("execution_ref_id"),
        "freeze_order_id": freeze_order_id,
        "freeze_order_reused": reused,
        "cooldown_ends_at": body.get("cooldown_ends_at"),
        "observation_window_ends_at": body.get("observation_window_ends_at"),
        "governance_quarantine_only": True,
        "trading_stopped": False,
        "notice": _FREEZE_QUARANTINE_NOTICE,
    }


def _execute_evolution_action(
    command_id: str, params: Dict[str, Any],
    auth_token: Optional[str] = None, mfa_token: Optional[str] = None,
) -> Dict[str, Any]:
    """Dispatch ExecuteEvolutionAction to the Evolution owner API.

    A paper freeze of a candidate_artifact records its governance FreezeOrder
    first (bound to the decision) and executes on that receipt; any other
    freeze is refused with ``unsupported_freeze_scope`` and writes nothing.
    No FreezeOrder is written after /execute.
    """
    decision_id = str(params.get("evolution_decision_id") or "").strip()
    if not decision_id:
        raise ValueError("ExecuteEvolutionAction requires evolution_decision_id.")

    actor_id, actor_role = _actor_context(params, auth_token=auth_token, mfa_token=mfa_token)
    payload: Dict[str, Any] = {
        "actor_id": actor_id,
        "actor_role": _evolution_actor_role(actor_role),
    }
    for optional_key in (
        "execution_receipt",
        "tenant_id",
        "has_active_runtime",
        "active_binding_id",
        "freeze_mode",
        "rollback_action_type",
        "fallback_artifact_id",
        "fallback_artifact_version",
        "force_stage_freeze",
    ):
        if optional_key in params:
            payload[optional_key] = params.get(optional_key)
    note = params.get("note") or params.get("rationale")
    if note:
        payload["note"] = note

    quoted = quote(decision_id, safe="")
    # A client-named action_type only selects the path; the owner's preflight
    # and /execute still decide from the stored decision, so naming a freeze
    # as something else cannot skip the FreezeOrder receipt.
    if str(params.get("action_type") or "").lower() == "freeze":
        stored = _owner_get(f"/api/evolution/proposals/{quoted}", auth_token)
        if str(stored.get("action_type") or "").lower() != "freeze":
            raise ValueError(
                f"action_type freeze does not match the stored decision ({stored.get('action_type')!r})"
            )
        freeze_order_id = _freeze_order_id_for(decision_id)
        execution_result = stored.get("execution_result") or {}
        if stored.get("decision_state") == "executed" and execution_result.get("execution_ref_id") == freeze_order_id:
            # Retry after the execute committed: report it, never execute twice.
            return _freeze_result(command_id, decision_id, stored, freeze_order_id, reused=True)
        unsupported = (
            str(stored.get("target_type") or "").lower() != "candidate_artifact"
            or str(stored.get("target_stage") or "").lower() != "paper"
        )
        if unsupported:
            raise EvolutionFreezeUnsupportedError(
                "unsupported_freeze_scope: only a paper freeze of a candidate_artifact is supported "
                f"(got target_type={stored.get('target_type')!r}, target_stage={stored.get('target_stage')!r}); "
                "nothing was recorded."
            )
        return _execute_paper_artifact_freeze(
            command_id, decision_id, params, payload, actor_id, actor_role, auth_token, mfa_token
        )

    url = _evolution_url(f"/api/evolution/proposals/{quoted}/execute")
    body = _post_evolution_owner(url, payload, auth_token=auth_token)
    execution_result = body.get("execution_result") or {}
    return {
        "authoritative_readback": body,
        "command_id": command_id,
        "evolution_decision_id": body.get("decision_id", decision_id),
        "action_type": body.get("action_type") or params.get("action_type"),
        "decision_state": body.get("decision_state"),
        "execution_result": execution_result,
        "execution_ref_id": execution_result.get("execution_ref_id"),
        "cooldown_ends_at": body.get("cooldown_ends_at"),
        "observation_window_ends_at": body.get("observation_window_ends_at"),
    }


def _execute_approve_mutation(
    command_id: str, params: Dict[str, Any],
    auth_token: Optional[str] = None, mfa_token: Optional[str] = None,
) -> Dict[str, Any]:
    """Dispatch ApproveMutation to the Evolution owner API."""
    decision_id = str(params.get("decision_id") or params.get("evolution_decision_id") or "").strip()
    if not decision_id:
        raise ValueError("ApproveMutation requires decision_id.")

    actor_id, actor_role = _actor_context(params, auth_token=auth_token, mfa_token=mfa_token)
    payload: Dict[str, Any] = {
        "actor_id": actor_id,
        "actor_role": actor_role,
    }
    approval_decision_id = params.get("approval_decision_id")
    if approval_decision_id:
        payload["approval_decision_id"] = approval_decision_id
    note = params.get("note") or params.get("rationale")
    if note:
        payload["note"] = note

    url = _evolution_url(f"/api/evolution/proposals/{decision_id}/approve")
    body = _post_evolution_owner(url, payload, auth_token=auth_token)
    committed_at = body.get("updated_at") or body.get("decided_at") or _utc_now()
    return {
        "authoritative_readback": body,
        "command_id": command_id,
        "command_accepted": True,
        "decision_id": body.get("decision_id", decision_id),
        "new_state": body.get("decision_state", "approved"),
        "decision_state": body.get("decision_state", "approved"),
        "approval_decision_id": body.get("approval_decision_id"),
        "risk_level": body.get("risk_level"),
        "committed_at": committed_at,
    }


def _execute_reject_mutation(
    command_id: str, params: Dict[str, Any],
    auth_token: Optional[str] = None, mfa_token: Optional[str] = None,
) -> Dict[str, Any]:
    """Dispatch RejectMutation to the Evolution owner API."""
    decision_id = str(params.get("decision_id") or params.get("evolution_decision_id") or "").strip()
    if not decision_id:
        raise ValueError("RejectMutation requires decision_id.")

    actor_id, actor_role = _actor_context(params, auth_token=auth_token, mfa_token=mfa_token)
    payload: Dict[str, Any] = {
        "actor_id": actor_id,
        "actor_role": actor_role,
    }
    approval_decision_id = params.get("approval_decision_id")
    if approval_decision_id:
        payload["approval_decision_id"] = approval_decision_id
    note = params.get("note") or params.get("rationale")
    if note:
        payload["note"] = note

    url = _evolution_url(f"/api/evolution/proposals/{decision_id}/reject")
    body = _post_evolution_owner(url, payload, auth_token=auth_token)
    committed_at = body.get("updated_at") or body.get("decided_at") or _utc_now()
    return {
        "authoritative_readback": body,
        "command_id": command_id,
        "command_accepted": True,
        "decision_id": body.get("decision_id", decision_id),
        "new_state": body.get("decision_state", "rejected"),
        "decision_state": body.get("decision_state", "rejected"),
        "approval_decision_id": body.get("approval_decision_id"),
        "risk_level": body.get("risk_level"),
        "committed_at": committed_at,
    }


_CANCEL_ACTOR_ROLES = ("governance_committee", "risk_owner", "operator")
_CANCELABLE_STATES = {"proposed", "reviewed", "approved"}


def _execute_cancel_mutation(
    command_id: str, params: Dict[str, Any],
    auth_token: Optional[str] = None, mfa_token: Optional[str] = None,
) -> Dict[str, Any]:
    """Dispatch CancelMutation to the Evolution owner cancel route."""
    decision_id = str(params.get("decision_id") or params.get("evolution_decision_id") or "").strip()
    if not decision_id:
        raise ValueError("CancelMutation requires decision_id.")
    note = str(params.get("note") or params.get("rationale") or "").strip()
    if not note:
        raise ValueError("CancelMutation requires a note.")

    actor_id, actor_role = _actor_context(params, auth_token=auth_token, mfa_token=mfa_token)
    claimed_role = str(params.get("actor_role") or "").strip()
    admission_derived = bool(params.get("request_hash")) and claimed_role in {
        "admin", "approver", "reviewer", "operator"
    }
    if actor_role not in _CANCEL_ACTOR_ROLES and (not claimed_role or admission_derived):
        # Preference order may pick a role the owner does not allow to cancel
        # (e.g. admin/approver); re-resolve onto a held cancel-capable role.
        for candidate in _CANCEL_ACTOR_ROLES:
            try:
                actor_id, actor_role = _actor_context(
                    {**{k: v for k, v in params.items() if k != "request_hash"},
                     "actor_role": candidate}, auth_token=auth_token, mfa_token=mfa_token
                )
                break
            except (HTTPException, ActionUnavailableError):
                continue
    payload: Dict[str, Any] = {"actor_id": actor_id, "actor_role": actor_role, "note": note}

    url = _evolution_url(f"/api/evolution/proposals/{decision_id}/cancel")
    body = _post_evolution_owner(url, payload, auth_token=auth_token)
    committed_at = body.get("updated_at") or body.get("decided_at") or _utc_now()
    return {
        "authoritative_readback": body,
        "command_id": command_id,
        "command_accepted": True,
        "decision_id": body.get("decision_id", decision_id),
        "new_state": body.get("decision_state", "canceled"),
        "decision_state": body.get("decision_state", "canceled"),
        "approval_decision_id": body.get("approval_decision_id"),
        "risk_level": body.get("risk_level"),
        "committed_at": committed_at,
    }


def _execute_review_mutation(
    command_id: str, params: Dict[str, Any],
    auth_token: Optional[str] = None, mfa_token: Optional[str] = None,
) -> Dict[str, Any]:
    """Dispatch ReviewMutation to the Evolution owner API."""
    decision_id = str(params.get("decision_id") or params.get("evolution_decision_id") or "").strip()
    if not decision_id:
        raise ValueError("ReviewMutation requires decision_id.")
    approval_decision_id = str(params.get("approval_decision_id") or "").strip()
    if not approval_decision_id:
        raise ValueError("ReviewMutation requires approval_decision_id.")

    actor_id, actor_role = _actor_context(params, auth_token=auth_token, mfa_token=mfa_token)
    payload: Dict[str, Any] = {
        "actor_id": actor_id,
        "actor_role": actor_role,
        "approval_decision_id": approval_decision_id,
    }
    note = params.get("note") or params.get("rationale")
    if note:
        payload["note"] = note

    url = _evolution_url(f"/api/evolution/proposals/{decision_id}/review")
    body = _post_evolution_owner(url, payload, auth_token=auth_token)
    committed_at = body.get("updated_at") or body.get("decided_at") or _utc_now()
    return {
        "authoritative_readback": body,
        "command_id": command_id,
        "command_accepted": True,
        "decision_id": body.get("decision_id", decision_id),
        "new_state": body.get("decision_state", "reviewed"),
        "decision_state": body.get("decision_state", "reviewed"),
        "approval_decision_id": body.get("approval_decision_id", approval_decision_id),
        "risk_level": body.get("risk_level"),
        "committed_at": committed_at,
    }


def _execute_execute_mutation(
    command_id: str, params: Dict[str, Any],
    auth_token: Optional[str] = None, mfa_token: Optional[str] = None,
) -> Dict[str, Any]:
    """Dispatch ExecuteMutation to the Evolution owner API."""
    decision_id = str(params.get("decision_id") or params.get("evolution_decision_id") or "").strip()
    if not decision_id:
        raise ValueError("ExecuteMutation requires decision_id.")

    actor_id, actor_role = _actor_context(params, auth_token=auth_token, mfa_token=mfa_token)
    payload: Dict[str, Any] = {
        "actor_id": actor_id,
        "actor_role": _evolution_actor_role(actor_role),
    }
    for optional_key in (
        "execution_receipt",
        "tenant_id",
        "has_active_runtime",
        "active_binding_id",
        "freeze_mode",
        "rollback_action_type",
        "fallback_artifact_id",
        "fallback_artifact_version",
        "force_stage_freeze",
    ):
        if optional_key in params:
            payload[optional_key] = params.get(optional_key)
    note = params.get("note") or params.get("rationale")
    if note:
        payload["note"] = note

    url = _evolution_url(f"/api/evolution/proposals/{decision_id}/execute")
    body = _post_evolution_owner(url, payload, auth_token=auth_token)
    execution_result = body.get("execution_result") or {}
    committed_at = body.get("updated_at") or execution_result.get("executed_at") or _utc_now()

    freeze_mode = params.get("freeze_mode")
    force_stage_freeze = params.get("force_stage_freeze")
    is_real_freeze = freeze_mode and freeze_mode != "governance_only"
    if is_real_freeze or force_stage_freeze:
        timestamp = _utc_now()
        freeze_order_id = f"freeze-{decision_id}"
        freeze_payload = {
            "freeze_order_id": freeze_order_id,
            "id": freeze_order_id,
            "status": "active",
            "scope": str(freeze_mode or "persona"),
            "target_id": body.get("target_id") or params.get("persona_id") or params.get("target_id") or "unknown",
            "actor": actor_role,
            "identity": actor_id,
            "created_at": timestamp,
            "issued_at": timestamp,
            "source_command_id": command_id,
            "reason": params.get("note") or params.get("rationale") or "Evolution sweep freeze.",
        }
        _write_to_governance("/api/governance/freeze-orders", freeze_payload, auth_token=auth_token, mfa_token=mfa_token)

    return {
        "authoritative_readback": body,
        "command_id": command_id,
        "command_accepted": True,
        "decision_id": body.get("decision_id", decision_id),
        "new_state": body.get("decision_state", "executed"),
        "decision_state": body.get("decision_state", "executed"),
        "execution_result": execution_result,
        "execution_ref_id": execution_result.get("execution_ref_id"),
        "cooldown_ends_at": body.get("cooldown_ends_at"),
        "observation_window_ends_at": body.get("observation_window_ends_at"),
        "committed_at": committed_at,
    }


def _target_entity(params: Dict[str, Any], entity_type: str, id_param: str) -> str:
    entity_id = str(params.get("entity_id") or "").strip()
    req_id = str(params.get(id_param) or "").strip()
    cmd_name = "ApprovedApply" if entity_type == "Rebalance" else "EmergencyContainment"
    if entity_id and req_id and entity_id != req_id:
        raise ValueError(f"{cmd_name} {id_param} does not match trusted target identity")
    if str(params.get("entity_type") or entity_type) != entity_type:
        raise ValueError(f"{cmd_name} requires trusted entity_type={entity_type}")
    target_id = entity_id or req_id
    if not target_id:
        label = "rebalance_id" if id_param == "rebalance_id" else "Persona identity"
        raise ValueError(f"{cmd_name} requires a trusted {label}")
    return target_id


def _base_owner_payload(command_id: str, params: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    payload: Dict[str, Any] = {
        "command_id": command_id,
        "idempotency_key": str(params.get("idempotency_key") or command_id),
        "request_hash": str(params.get("request_hash") or ""),
        "actor_id": str(params.get("actor_id") or "operator-bff"),
        "actor_role": str(params.get("actor_role") or "operator"),
    }
    kw: Dict[str, Any] = {}
    if params.get("tenant_id"):
        tid = str(params["tenant_id"]).strip()
        payload["tenant_id"] = tid
        kw["tenant_id"] = tid
    return payload, kw


def _execute_approved_rebalance_apply(
    command_id: str,
    params: Dict[str, Any],
    auth_token: Optional[str] = None,
    mfa_token: Optional[str] = None,
) -> Dict[str, Any]:
    """Atomically apply the server-persisted proposal at Capital authority."""
    rebalance_id = _target_entity(params, "Rebalance", "rebalance_id")
    approval_ref = str(params.get("approval_ref") or params.get("approval_decision_id") or "").strip()
    if params.get("approval_required") and not approval_ref:
        raise ValueError("ApprovedApply requires approval_ref")

    payload, kw = _base_owner_payload(command_id, params)
    payload["approval_ref"] = approval_ref
    payload["proposal_version"] = params.get("proposal_version")
    body = _post_owner_with_reconcile(
        f"/api/rebalances/{quote(rebalance_id, safe='')}/apply",
        payload,
        kind="rebalances",
        command_id=command_id,
        validate=lambda receipt: _validate_rebalance_apply_receipt(
            receipt, rebalance_id=rebalance_id, command_id=command_id, approval_ref=approval_ref
        ),
        auth_token=auth_token,
        **kw,
    )
    return {
        **body,
        "command_id": command_id,
        "dispatch_path": "capital_service_rebalance_authority",
        "status": body.get("status") or "applied",
        "action_id": "apply",
        "entity_type": "Rebalance",
        "entity_id": rebalance_id,
        "approval_ref": approval_ref,
        "live_capital_side_effects": False,
    }


def _execute_emergency_containment_authority(
    command_id: str,
    params: Dict[str, Any],
    auth_token: Optional[str] = None,
    mfa_token: Optional[str] = None,
) -> Dict[str, Any]:
    """Persist a risk-decreasing containment terminal state at Capital authority."""
    persona_id = _target_entity(params, "Persona", "persona_id")
    two_man_signature_id = str(params.get("two_man_signature_id") or "").strip()
    if not two_man_signature_id:
        raise ValueError("EmergencyContainment requires validated two-man evidence")

    payload, kw = _base_owner_payload(command_id, params)
    for k, v in params.items():
        if k not in {"command_id", "entity_type", "entity_id", "action_id", "actor_id", "actor_role", "tenant_id"}:
            payload.setdefault(k, v)
    payload.update({
        "persona_id": persona_id,
        "two_man_signature_id": two_man_signature_id,
        "entity_type": "Persona",
        "entity_id": persona_id,
    })
    body = _post_owner_with_reconcile(
        "/api/containments",
        payload,
        kind="containments",
        command_id=command_id,
        validate=lambda receipt: _validate_containment_receipt(
            receipt, command_id=command_id, persona_id=persona_id
        ),
        auth_token=auth_token,
        **kw,
    )
    containment_state = str(
        body.get("containment_state") or body.get("state") or ""
    ).strip()
    return {
        **body,
        "command_id": command_id,
        "dispatch_path": "capital_service_containment_authority",
        "status": body.get("status") or "applied",
        "action_id": "EmergencyContainment",
        "entity_type": "Persona",
        "entity_id": persona_id,
        "containment": True,
        "containment_state": containment_state,
        "two_man_signature_id": two_man_signature_id,
        "risk_direction": "decrease_only",
        "live_capital_side_effects": False,
    }


def _make_adapter_executor(cmd_type: CommandType):
    return lambda cid, p, auth_token=None, mfa_token=None: dispatch_domain_command(
        cid, cmd_type, p, auth_token=auth_token, mfa_token=mfa_token
    )


# Dispatch table: CommandType -> execution function
_EXECUTORS = {
    CommandType.ADVANCE_LIFECYCLE: _make_adapter_executor(CommandType.ADVANCE_LIFECYCLE),
    CommandType.APPROVE_DEPLOYMENT: _execute_approve_deployment,
    CommandType.APPROVE_DECISION: _make_adapter_executor(CommandType.APPROVE_DECISION),
    CommandType.REJECT_DECISION: _make_adapter_executor(CommandType.REJECT_DECISION),
    CommandType.PAUSE_RUNTIME: _execute_pause_runtime,
    CommandType.PAUSE_EXECUTION: _execute_pause_runtime,
    CommandType.ESCALATE_DIFF: _execute_escalate_diff,
    CommandType.ISSUE_RISK_OFF: _execute_activate_kill_switch,
    CommandType.LIQUIDATE_ALL: _execute_activate_kill_switch,
    CommandType.HARD_ROLLBACK: _execute_rollback,
    CommandType.ISSUE_SAFE_MODE: _execute_issue_safe_mode,
    CommandType.EXECUTE_ROLLBACK: _execute_rollback,
    CommandType.ACTIVATE_KILL_SWITCH: _execute_activate_kill_switch,
    CommandType.APPROVE_EVOLUTION_DECISION: _execute_approve_evolution_decision,
    CommandType.EXECUTE_EVOLUTION_ACTION: _execute_evolution_action,
    CommandType.APPROVE_MUTATION: _execute_approve_mutation,
    CommandType.REJECT_MUTATION: _execute_reject_mutation,
    CommandType.CANCEL_MUTATION: _execute_cancel_mutation,
    CommandType.REVIEW_MUTATION: _execute_review_mutation,
    CommandType.EXECUTE_MUTATION: _execute_execute_mutation,
    CommandType.CAPITAL_POOL_ACTION: _make_adapter_executor(CommandType.CAPITAL_POOL_ACTION),
    CommandType.REBALANCE_ACTION: _make_adapter_executor(CommandType.REBALANCE_ACTION),
    CommandType.STRATEGY_ACTION: _make_adapter_executor(CommandType.STRATEGY_ACTION),
    CommandType.PERSONA_ACTION: _make_adapter_executor(CommandType.PERSONA_ACTION),
    CommandType.REVIEW_ACTION: _make_adapter_executor(CommandType.REVIEW_ACTION),
    CommandType.DEPLOYMENT_ACTION: _make_adapter_executor(CommandType.DEPLOYMENT_ACTION),
    CommandType.RUNTIME_ACTION: _make_adapter_executor(CommandType.RUNTIME_ACTION),
    CommandType.RISK_ALERT_ACTION: _make_adapter_executor(CommandType.RISK_ALERT_ACTION),
    CommandType.INCIDENT_ACTION: _make_adapter_executor(CommandType.INCIDENT_ACTION),
    CommandType.EVOLUTION_PROGRAM_ACTION: _make_adapter_executor(CommandType.EVOLUTION_PROGRAM_ACTION),
    CommandType.EXPERIMENT_ACTION: _make_adapter_executor(CommandType.EXPERIMENT_ACTION),
    CommandType.JOB_ACTION: _make_adapter_executor(CommandType.JOB_ACTION),
    CommandType.ALERT_ACKNOWLEDGE: _make_adapter_executor(CommandType.ALERT_ACKNOWLEDGE),
    CommandType.HUMAN_GATE_REVOKE: _make_adapter_executor(CommandType.HUMAN_GATE_REVOKE),
    CommandType.PAUSE_PAPER_RUNTIME: _make_adapter_executor(CommandType.PAUSE_PAPER_RUNTIME),
    CommandType.RESUME_PAPER_RUNTIME: _make_adapter_executor(CommandType.RESUME_PAPER_RUNTIME),
    CommandType.REBALANCE_PROPOSAL: _make_adapter_executor(CommandType.REBALANCE_PROPOSAL),
    CommandType.APPROVED_APPLY: _execute_approved_rebalance_apply,
    CommandType.EMERGENCY_CONTAINMENT: _execute_emergency_containment_authority,
    CommandType.RETIRE_PAPER_PERSONA_CASE: _make_adapter_executor(CommandType.RETIRE_PAPER_PERSONA_CASE),
    CommandType.RECORD_SPONSOR_DECISION: _make_adapter_executor(CommandType.RECORD_SPONSOR_DECISION),
    CommandType.DEPLOYMENT_PATCH: _make_adapter_executor(CommandType.DEPLOYMENT_PATCH),
    CommandType.REBALANCE_PATCH: _make_adapter_executor(CommandType.REBALANCE_PATCH),
    CommandType.V5_INTERVENTION_ACTION: _make_adapter_executor(CommandType.V5_INTERVENTION_ACTION),
}


# --------------------------------------------------------------------------- #
# Public execution entry point
# --------------------------------------------------------------------------- #

def execute_command(
    command_id: str,
    command_type: CommandType,
    params: Dict[str, Any],
    auth_token: Optional[str] = None,
    mfa_token: Optional[str] = None,
) -> Dict[str, Any]:
    """Execute a command by dispatching to the appropriate internal API endpoint or domain adapter.

    Returns the result payload on success.
    Raises Exception on any failure (caller should catch and record as FAILED).
    """
    raw_vals = [
        getattr(command_type, "value", str(command_type)),
        params.get("action"),
        params.get("decision"),
        params.get("action_id"),
        params.get("actionId"),
        params.get("verb"),
        params.get("outcome"),
    ]
    if (
        any(re.sub(r"[^a-z0-9]", "", str(v or "").lower()) in {"requestrevision", "requestapprovalrevision", "requestchanges", "requestchange"} for v in raw_vals if v)
        or bool(params.get("revision_notes") or params.get("revisionNotes"))
    ):
        raise HTTPException(status_code=410, detail={"error": {"code": "VALIDATION_FAILED", "message": "RequestApprovalRevision is retired", "reason": "Use RejectDecision with notes"}})
    norm_cmd = re.sub(r"[^a-z0-9]", "", getattr(command_type, "value", str(command_type)).lower())
    if norm_cmd in {"approvedecision", "rejectdecision", "reviewaction"}:
        if any(params.get(k) not in (None, "") for k in ("stage_name", "stageName", "stage_id", "stageId", "stage")) or any(re.sub(r"[^a-z0-9]", "", str(v or "").lower()) in {"stage", "freeze", "escalate"} for v in raw_vals[1:] if v):
            raise HTTPException(status_code=501, detail={"error": {"code": "NOT_IMPLEMENTED", "message": "unsupported approval action", "reason": "Unsupported approval action"}})
    executor = _EXECUTORS.get(command_type)
    if executor is not None:
        return executor(command_id, params, auth_token=auth_token, mfa_token=mfa_token)
    return dispatch_domain_command(command_id, command_type, params, auth_token=auth_token, mfa_token=mfa_token)


def execute_command_with_status(
    command_id: str,
    command_type: CommandType,
    params: Dict[str, Any],
    auth_token: Optional[str] = None,
    mfa_token: Optional[str] = None,
) -> Tuple[CommandStatus, Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Execute a command and return (status, result, error).

    Never raises. On any exception, returns (FAILED/TIMEOUT, None, error_dict).
    On success, returns (EXECUTED, result_dict, None).
    """
    started_at = _utc_now()
    try:
        result = execute_command(
            command_id, command_type, params,
            auth_token=auth_token, mfa_token=mfa_token,
        )
        completed_at = _utc_now()
        result["execution_started_at"] = started_at
        result["execution_completed_at"] = completed_at
        return CommandStatus.EXECUTED, result, None
    except ActionUnavailableError as exc:
        error = {
            "code": exc.error_code,
            "message": exc.message,
            "action_id": exc.action_id,
            "entity_type": exc.entity_type,
            "started_at": started_at,
            "failed_at": _utc_now(),
            "downstream_status": exc.downstream_status,
            "retryable": exc.retryable,
            "userActionable": False,
            "suggestion": exc.suggestion,
        }
        if exc.domain_receipt is not None:
            error["domain_receipt"] = exc.domain_receipt
        log.warning("Command %s action unavailable: %s", command_id, error["message"])
        return CommandStatus.FAILED, None, error
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        owner_error = detail.get("error") or {}
        if not isinstance(owner_error, dict):
            owner_error = {}
        error = {
            "code": owner_error.get("code", "DOWNSTREAM_ERROR"),
            "message": owner_error.get("message", str(exc.detail)),
            "started_at": started_at,
            "failed_at": _utc_now(),
            "downstream_status": exc.status_code,
            "retryable": exc.status_code >= 500,
        }
        return CommandStatus.FAILED, None, error
    except urllib.error.HTTPError as exc:
        retryable = exc.code >= 500
        error = {
            "code": "DOWNSTREAM_ERROR",
            "message": f"Command backend returned {exc.code} for {command_id}",
            "started_at": started_at,
            "failed_at": _utc_now(),
            "downstream_status": exc.code,
            "retryable": retryable,
            "suggestion": "Check internal/governance API health and retry if appropriate",
        }
        log.error("Command %s HTTP error: %s", command_id, error["message"])
        return CommandStatus.FAILED, None, error
    except urllib.error.URLError as exc:
        # Covers connection failures, timeouts, SSL errors
        reason = str(getattr(exc, "reason", exc))
        is_timeout = "timed out" in reason.lower() or "timeout" in reason.lower()
        code = "COMMAND_TIMEOUT" if is_timeout else "DEPENDENCY_UNAVAILABLE"
        status = CommandStatus.TIMEOUT if is_timeout else CommandStatus.FAILED
        error = {
            "code": code,
            "message": f"Command backend unreachable for {command_id}: {reason}",
            "started_at": started_at,
            "failed_at": _utc_now(),
            "retryable": True,
            "suggestion": "Check internal/governance API availability and network connectivity",
        }
        log.error("Command %s URL error: %s", command_id, error["message"])
        return status, None, error
    except TimeoutError:
        error = {
            "code": "COMMAND_TIMEOUT",
            "message": f"Command {command_id} timed out after {_REQUEST_TIMEOUT}s",
            "started_at": started_at,
            "failed_at": _utc_now(),
            "retryable": True,
            "suggestion": "Retry the command or escalate if downstream is unresponsive",
        }
        log.error("Command %s timed out", command_id)
        return CommandStatus.TIMEOUT, None, error
    except (
        ConnectionError,
        http.client.IncompleteRead,
        http.client.RemoteDisconnected,
        http.client.BadStatusLine,
        json.JSONDecodeError,
        UnicodeDecodeError,
        EOFError,
    ) as exc:
        # The owner POST may have committed while its response was truncated,
        # reset, or unparsable.  A failed receipt reconciliation leaves the
        # outcome unknown, so same-key retry must remain available.
        error = {
            "code": "DOWNSTREAM_AMBIGUOUS",
            "message": f"Command owner outcome is ambiguous for {command_id}: {exc}",
            "started_at": started_at,
            "failed_at": _utc_now(),
            "retryable": True,
            "suggestion": "Retry with the same idempotency key so the owner receipt can be reconciled",
        }
        log.error("Command %s ambiguous owner outcome: %s", command_id, exc)
        return CommandStatus.FAILED, None, error
    except RuntimeError as exc:
        error = {
            "code": "COMMAND_BACKEND_UNCONFIGURED",
            "message": f"Command backend is not configured for {command_id}: {exc}",
            "started_at": started_at,
            "failed_at": _utc_now(),
            "retryable": False,
            "suggestion": "Configure the internal/governance API URL or use the secondary control path.",
        }
        log.error("Command %s backend configuration error: %s", command_id, error["message"])
        return CommandStatus.FAILED, None, error
    except Exception as exc:
        error = {
            "code": "EXECUTION_ERROR",
            "message": f"Unexpected error executing command {command_id}: {exc}",
            "started_at": started_at,
            "failed_at": _utc_now(),
            "retryable": False,
            "suggestion": "Review command parameters and retry, or escalate to platform team",
        }
        log.exception("Command %s execution error", command_id)
        return CommandStatus.FAILED, None, error
