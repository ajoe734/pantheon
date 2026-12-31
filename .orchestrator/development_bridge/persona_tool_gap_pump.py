"""Production caller for DEV-A: Persona tool-gap requests -> signed bridge packets -> owner receipt readback.

PERSONA-TOOL-R1-MCP-RUNTIME-AND-PROBES-20261208 AC2. ``submit_persona_tool_gap_to_bridge`` and
``sync_restricted_receipt_to_owner`` had no production caller. This module is that caller and runs on
the supervisor host, so it talks to the Persona owner and Governance only over their HTTP APIs
(no ``services.*`` import, which the supervisor path cannot satisfy).

Authority stays with Governance: a request is submitted only when its own Governance decision, read
back over HTTP, is bound to it. ``submit_persona_tool_gap_to_bridge`` then re-validates (approval
state, engineering scope, revocation) and signs; a revoked or never-admitted request yields a
``rejected``/``revoked`` receipt and never a task packet.
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import quote
from urllib.request import Request, urlopen

from .persona_tool_gap_intake import (
    TERMINAL_REQUEST_STATES,
    classify_persona_tool_gap,
    reconcile_persona_tool_gap_revocation,
    submit_persona_tool_gap_to_bridge,
    sync_restricted_receipt_to_owner,
)

PUMP_ENABLED_ENV = "PANTHEON_PERSONA_TOOL_GAP_PUMP_ENABLED"
MAX_RESPONSE_BYTES = 1024 * 1024
MAX_REQUESTS_PER_PERSONA = 50
MAX_PERSONAS = 20
# The only statuses the Persona ``engineering-sync`` route accepts.
ENGINEERING_SYNC_STATUSES = frozenset({"approved", "expired", "revoked"})
HttpJson = Callable[[str, str, Mapping[str, str], Mapping[str, Any] | None], dict[str, Any]]


def _http_json(method: str, url: str, headers: Mapping[str, str], body: Mapping[str, Any] | None = None,
               *, timeout: float = 10.0) -> dict[str, Any]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = {**dict(headers), "Accept": "application/json"}
    if data is not None:
        req_headers["Content-Type"] = "application/json"
    req = Request(url, data=data, headers=req_headers, method=method)
    with urlopen(req, timeout=timeout) as resp:  # noqa: S310 - operator-configured service URL
        raw = resp.read(MAX_RESPONSE_BYTES + 1)
    if len(raw) > MAX_RESPONSE_BYTES:
        raise ValueError("response_budget_exceeded")
    parsed = json.loads(raw.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError("response_not_object")
    return parsed


class HttpPersonaRequestOwner:
    """Duck-typed request owner for ``sync_restricted_receipt_to_owner`` over the Persona HTTP API."""

    def __init__(self, base_url: str, token: str, *, http: HttpJson | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self._http = http or (lambda method, url, headers, body: _http_json(method, url, headers, body))

    def _headers(self, tenant_id: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}", "X-Tenant-Id": tenant_id}

    def _request_url(self, persona_id: str, request_id: str = "") -> str:
        base = f"{self.base_url}/api/personas/{quote(persona_id, safe='')}/tool-capability-requests"
        return f"{base}/{quote(request_id, safe='')}" if request_id else base

    def list_for_persona(self, *, persona_id: str, tenant_id: str, limit: int = MAX_REQUESTS_PER_PERSONA) -> list[dict[str, Any]]:
        out = self._http("GET", f"{self._request_url(persona_id)}?limit={int(limit)}", self._headers(tenant_id), None)
        items = out.get("requests")
        return [dict(item) for item in items if isinstance(item, Mapping)] if isinstance(items, list) else []

    def get(self, *, persona_id: str, tenant_id: str, request_id: str) -> dict[str, Any]:
        return self._http("GET", self._request_url(persona_id, request_id), self._headers(tenant_id), None)

    def record_apply_transition(self, *, request_id: str, status: str, actor_id: str,
                                profile_changed: bool | None = None, persona_summary: str | None = None,
                                **_ignored: Any) -> dict[str, Any] | None:
        # The owner route is digest-bound and needs the tenant/persona of the stored request, which the
        # sync helper resolved through ``get`` immediately before this call.
        ctx = self._last_get
        if ctx is None or status not in ENGINEERING_SYNC_STATUSES:
            # A request still waiting for review keeps its owner record; there is nothing to write back.
            return None
        body: dict[str, Any] = {"status": status, "content_digest": ctx["content_digest"]}
        if persona_summary:
            body["persona_summary"] = persona_summary
        url = f"{self._request_url(ctx['persona_id'], request_id)}/engineering-sync"
        return self._http("POST", url, self._headers(ctx["tenant_id"]), body)

    _last_get: dict[str, str] | None = None

    def get_and_remember(self, *, persona_id: str, tenant_id: str, request_id: str) -> dict[str, Any]:
        record = self.get(persona_id=persona_id, tenant_id=tenant_id, request_id=request_id)
        self._last_get = {"persona_id": persona_id, "tenant_id": tenant_id,
                          "content_digest": str(record.get("content_digest") or "")}
        return record


class _RememberingOwner:
    """Adapter so ``sync_restricted_receipt_to_owner`` keeps the get() scope for the digest-bound POST."""

    get_error: Exception | None = None

    def __init__(self, owner: HttpPersonaRequestOwner) -> None:
        self._owner = owner

    def get(self, *, persona_id: str, tenant_id: str, request_id: str) -> dict[str, Any]:
        try:
            return self._owner.get_and_remember(persona_id=persona_id, tenant_id=tenant_id, request_id=request_id)
        except Exception as exc:
            self.get_error = exc
            raise

    def record_apply_transition(self, **kwargs: Any) -> dict[str, Any] | None:
        return self._owner.record_apply_transition(**kwargs)


def sync_receipt_over_http(owner: HttpPersonaRequestOwner, receipt: Mapping[str, Any]) -> dict[str, Any] | None:
    """Write one restricted receipt back to the Persona owner (profile is never mutated).

    Returns ``None`` when there is nothing to write; a failed owner call raises.
    """
    adapter = _RememberingOwner(owner)
    result = sync_restricted_receipt_to_owner(adapter, receipt)
    if adapter.get_error is not None:
        # The shared sync helper turns a failed read into ``None``, which would be reported as ``ok``.
        raise adapter.get_error
    return result


def _token(env: Mapping[str, str], *names: str) -> str:
    for name in names:
        direct = str(env.get(name) or "").strip()
        if direct:
            return direct
        path = str(env.get(f"{name}_FILE") or "").strip()
        if path:
            try:
                value = Path(path).read_text(encoding="utf-8").strip()
            except OSError:
                continue
            if value:
                return value
    return ""


def pump_enabled(env: Mapping[str, str] | None = None) -> bool:
    return str((env or os.environ).get(PUMP_ENABLED_ENV) or "").strip().lower() in {"1", "true", "yes", "on"}


def pump_persona_tool_gaps(
    *,
    repo_root: str | Path,
    env: Mapping[str, str] | None = None,
    inbox_dir: str | None = None,
    http: HttpJson | None = None,
    key_store: dict[str, bytes] | None = None,
    key_id: str | None = None,
    now_fn: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """One bounded pass: submit eligible Governance-bound requests, then sync receipts to the owner.

    Fails closed: an unconfigured pump is ``unconfigured`` (never silently ``ok``); every per-request
    problem is recorded in the summary rather than raised, so one bad request cannot wedge the drain.
    """
    env = env if env is not None else os.environ
    persona_url = str(env.get("PANTHEON_PERSONA_API_URL") or "").strip().rstrip("/")
    gov_url = str(env.get("PANTHEON_GOVERNANCE_API_URL") or "").strip().rstrip("/")
    tenant_id = str(env.get("PANTHEON_PERSONA_TOOL_GAP_TENANT_ID") or "").strip()
    persona_ids = [p.strip() for p in str(env.get("PANTHEON_PERSONA_TOOL_GAP_PERSONA_IDS") or "").split(",") if p.strip()]
    persona_token = _token(env, "PANTHEON_PERSONA_TOOL_GAP_PERSONA_TOKEN")
    gov_token = _token(env, "PANTHEON_PERSONA_TOOL_GAP_GOVERNANCE_TOKEN")
    summary: dict[str, Any] = {"status": "ok", "submitted": 0, "replayed": 0, "rejected": 0,
                               "synced": 0, "skipped": 0, "errors": []}
    missing = [name for name, value in (
        ("PANTHEON_PERSONA_API_URL", persona_url), ("PANTHEON_GOVERNANCE_API_URL", gov_url),
        ("PANTHEON_PERSONA_TOOL_GAP_TENANT_ID", tenant_id), ("PANTHEON_PERSONA_TOOL_GAP_PERSONA_IDS", persona_ids),
        ("PANTHEON_PERSONA_TOOL_GAP_PERSONA_TOKEN", persona_token),
        ("PANTHEON_PERSONA_TOOL_GAP_GOVERNANCE_TOKEN", gov_token)) if not value]
    if missing:
        return {**summary, "status": "unconfigured", "missing": missing}
    call: HttpJson = http or (lambda method, url, headers, body: _http_json(method, url, headers, body))
    owner = HttpPersonaRequestOwner(persona_url, persona_token, http=call)
    for persona_id in persona_ids[:MAX_PERSONAS]:
        try:
            records = owner.list_for_persona(persona_id=persona_id, tenant_id=tenant_id)
        except Exception as exc:  # noqa: BLE001 - recorded, never raised into the drain loop
            summary["errors"].append(f"list:{persona_id}:{type(exc).__name__}")
            continue
        for record in records[:MAX_REQUESTS_PER_PERSONA]:
            request_id = str(record.get("request_id") or "")
            req = record.get("request") if isinstance(record.get("request"), Mapping) else {}
            try:
                eligible = classify_persona_tool_gap(req.get("capability_gap_type"))["engineering_eligible"]
            except ValueError:
                eligible = False
            decision_id = str(record.get("governance_decision_id") or "").strip()
            if not eligible or not decision_id:
                summary["skipped"] += 1
                continue
            try:
                gov = call("GET", f"{gov_url}/api/governance/approvals/{quote(decision_id, safe='')}",
                           {"Authorization": f"Bearer {gov_token}", "X-Tenant-Id": tenant_id}, None)
                record_status = str(record.get("status") or "")
                if record_status in {"declined", "rejected"}:
                    # Terminal and never an engineering task: relabelling it revoked would corrupt the owner record.
                    summary["skipped"] += 1
                    continue
                if record_status in TERMINAL_REQUEST_STATES or \
                        str(gov.get("decision_state") or "") in {"revoked", "expired"}:
                    outcome = "expired" if "expired" in {record_status, gov.get("decision_state")} else "revoked"
                    result = reconcile_persona_tool_gap_revocation(
                        record, repo_root=repo_root, inbox_dir=inbox_dir, key_store=key_store,
                        lifecycle_outcome=outcome, now_fn=now_fn)
                    receipt = result.get("receipt") if isinstance(result, Mapping) else None
                else:
                    result = submit_persona_tool_gap_to_bridge(
                        record, governance_decision=gov, repo_root=repo_root, inbox_dir=inbox_dir,
                        key_store=key_store, key_id=key_id, expected_tenant_id=tenant_id,
                        expected_persona_id=persona_id, now_fn=now_fn)
                    receipt = result.get("receipt")
                    if result.get("status") == "rejected":
                        summary["rejected"] += 1
                    elif result.get("duplicate") or result.get("replayed_existing_signed_bytes"):
                        summary["replayed"] += 1
                    else:
                        summary["submitted"] += 1
                if isinstance(receipt, Mapping) and sync_receipt_over_http(owner, receipt) is not None:
                    summary["synced"] += 1
            except Exception as exc:  # noqa: BLE001
                summary["errors"].append(f"{request_id or 'unknown'}:{type(exc).__name__}")
    if summary["errors"]:
        summary["status"] = "partial"
    return summary


def sync_drained_receipts(receipts: Iterable[Mapping[str, Any]], *, env: Mapping[str, str] | None = None,
                          http: HttpJson | None = None) -> dict[str, Any]:
    """Sync supervisor drain receipts (admitted/reused task outcomes) back to the Persona owner."""
    env = env if env is not None else os.environ
    persona_url = str(env.get("PANTHEON_PERSONA_API_URL") or "").strip().rstrip("/")
    token = _token(env, "PANTHEON_PERSONA_TOOL_GAP_PERSONA_TOKEN")
    if not persona_url or not token:
        return {"status": "unconfigured", "synced": 0}
    owner = HttpPersonaRequestOwner(persona_url, token, http=http)
    synced = 0
    errors: list[str] = []
    for receipt in receipts:
        try:
            if sync_receipt_over_http(owner, receipt) is not None:
                synced += 1
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{receipt.get('request_id')}:{type(exc).__name__}")
    return {"status": "partial" if errors else "ok", "synced": synced, "errors": errors}
