"""Learning feedback bridge between executed evolution decisions / postmortems and persona memory."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional
from urllib.parse import quote

from services.runtime_auth import resolve_runtime_manager_auth
from services.service_token_file import configured_service_token


class BindingOwnerResolutionError(ValueError):
    """Fail-closed error when a persona_capital_binding_id owner cannot be resolved."""


def _clean_optional_str(value: Any, field_name: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise BindingOwnerResolutionError(
            f"{field_name} must be a string, got {type(value).__name__!r}"
        )
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise BindingOwnerResolutionError(
            f"{field_name} contains invalid control characters"
        )
    if value != value.strip():
        raise BindingOwnerResolutionError(
            f"{field_name} must not have leading or trailing whitespace: {value!r}"
        )
    return value


def _clean_binding_id(value: Any, field_name: str) -> str:
    if value is None:
        return ""
    cleaned = _clean_optional_str(value, field_name)
    if not cleaned:
        raise BindingOwnerResolutionError(
            f"{field_name} must not be empty"
        )
    if any(ch.isspace() for ch in cleaned):
        raise BindingOwnerResolutionError(
            f"{field_name} must not contain whitespace: {value!r}"
        )
    return cleaned


def _merge_consistent_field(field_name: str, *values: Any) -> str:
    distinct: List[str] = []
    for raw in values:
        cleaned = _clean_optional_str(raw, field_name)
        if cleaned and cleaned not in distinct:
            distinct.append(cleaned)
    if len(distinct) > 1:
        raise BindingOwnerResolutionError(
            f"conflicting {field_name} values: {distinct!r}"
        )
    return distinct[0] if distinct else ""


def _memory_headers() -> Dict[str, str]:
    return {"Content-Type": "application/json", **resolve_runtime_manager_auth(
        token_env_key="PANTHEON_MEMORY_AUTH_TOKEN",
        token_file_env_key="PANTHEON_MEMORY_AUTH_TOKEN_FILE",
        default_token="",
    ).headers()}


def _postmortems_auth_headers() -> Dict[str, str]:
    """Postmortems-only read credential and tenant; anonymous when no credential is set."""
    token = configured_service_token("POSTMORTEMS_AUTH_TOKEN")
    if not token:
        return {}
    if not token.isascii() or not token.isprintable() or " " in token:
        # http.client would echo the whole header value in its own error.
        raise RuntimeError("POSTMORTEMS_AUTH_TOKEN is malformed")
    headers = {"Authorization": f"Bearer {token}"}
    tenant = os.getenv("POSTMORTEMS_DEFAULT_TENANT_ID", "").strip()
    if tenant:
        headers["X-Tenant-Id"] = tenant
    return headers


def _resolve_capital_token() -> str:
    for variable in (
        "PANTHEON_CAPITAL_AUTH_TOKEN",
        "DEPLOYMENT_CAPITAL_SERVICE_TOKEN",
        "AUTO_CONSUMER_CAPITAL_TOKEN",
    ):
        try:
            token = configured_service_token(variable)
        except RuntimeError as exc:
            raise BindingOwnerResolutionError(f"{variable} credential unavailable: {exc}") from exc
        if token:
            return token
    return ""


def _capital_headers(*, tenant_id: str = "") -> Dict[str, str]:
    token = _resolve_capital_token()
    if not token:
        raise BindingOwnerResolutionError(
            "Capital binding reader credential unavailable "
            "(PANTHEON_CAPITAL_AUTH_TOKEN / DEPLOYMENT_CAPITAL_SERVICE_TOKEN / AUTO_CONSUMER_CAPITAL_TOKEN)"
        )
    headers = {
        "Accept": "application/json",
        "Authorization": f"Bearer {token}",
    }
    clean_tenant = str(tenant_id or "").strip()
    if clean_tenant:
        headers["X-Tenant-Id"] = clean_tenant
    return headers


def _validate_capital_binding_row(
    row: Any,
    *,
    binding_key: str,
    expected_tenant: str,
) -> Dict[str, str]:
    """Strictly validate a Capital binding response before comparison or caching."""
    if not isinstance(row, Mapping):
        raise BindingOwnerResolutionError(
            f"Capital binding owner returned malformed payload for {binding_key!r}"
        )
    actual_binding_id = _clean_binding_id(row.get("binding_id"), "binding_id")
    if actual_binding_id != binding_key:
        raise BindingOwnerResolutionError(
            f"Capital binding key mismatch: expected {binding_key!r}, got {actual_binding_id!r}"
        )
    actual_tenant_id = _clean_optional_str(row.get("tenant_id"), "tenant_id")
    if not actual_tenant_id:
        raise BindingOwnerResolutionError(
            f"Capital binding {binding_key!r} has no non-empty tenant_id"
        )
    if expected_tenant and actual_tenant_id != expected_tenant:
        raise BindingOwnerResolutionError(
            f"Capital binding tenant mismatch for {binding_key!r}: "
            f"expected {expected_tenant!r}, got {actual_tenant_id!r}"
        )
    actual_pool_id = _clean_optional_str(row.get("capital_pool_id"), "capital_pool_id")
    if not actual_pool_id:
        raise BindingOwnerResolutionError(
            f"Capital binding {binding_key!r} has no non-empty capital_pool_id"
        )
    resolved_persona_id = _clean_optional_str(row.get("persona_id"), "persona_id")
    if not resolved_persona_id:
        raise BindingOwnerResolutionError(
            f"Capital binding {binding_key!r} has no non-empty persona_id"
        )
    return {
        "binding_id": actual_binding_id,
        "persona_id": resolved_persona_id,
        "tenant_id": actual_tenant_id,
        "capital_pool_id": actual_pool_id,
    }


def resolve_persona_owner_for_binding(
    binding_id: str,
    *,
    capital_api_url: str,
    tenant_id: str = "",
    capital_pool_id: str = "",
    expected_persona_id: str = "",
    cache: Optional[Dict[tuple[str, str], Mapping[str, Any]]] = None,
) -> Dict[str, str]:
    """Resolve the real Persona owner of persona_capital_binding_id from Capital.

    Calls the existing Capital binding owner route ``GET /api/bindings/{binding_id}``.
    Never derives a persona_id by stripping ``pcb-`` or other identifier prefixes.
    Fails closed on missing credentials, transport/HTTP errors, malformed payloads,
    or mismatched binding, tenant, capital pool, or claimed persona.
    """
    binding_key = _clean_binding_id(binding_id, "persona_capital_binding_id")
    if not binding_key:
        raise BindingOwnerResolutionError("persona_capital_binding_id is required")
    base_url = str(capital_api_url or "").strip().rstrip("/")
    if not base_url:
        raise BindingOwnerResolutionError("Capital API URL is required for binding owner resolution")

    expected_tenant = _clean_optional_str(tenant_id, "tenant_id")
    expected_pool = _clean_optional_str(capital_pool_id, "capital_pool_id")
    claimed_persona = _clean_optional_str(expected_persona_id, "expected_persona_id")
    cache_key = (expected_tenant, binding_key)

    row: Optional[Mapping[str, Any]] = cache.get(cache_key) if cache is not None else None
    if row is None:
        headers = _capital_headers(tenant_id=expected_tenant)
        url = f"{base_url}/api/bindings/{quote(binding_key, safe='')}"
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                parsed = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            raise BindingOwnerResolutionError(
                f"Capital binding owner lookup failed for {binding_key!r}: {exc}"
            ) from exc
        validated = _validate_capital_binding_row(
            parsed,
            binding_key=binding_key,
            expected_tenant=expected_tenant,
        )
        if cache is not None:
            cache[cache_key] = parsed
    else:
        validated = _validate_capital_binding_row(
            row,
            binding_key=binding_key,
            expected_tenant=expected_tenant,
        )

    actual_pool_id = validated["capital_pool_id"]
    resolved_persona_id = validated["persona_id"]

    if expected_pool and actual_pool_id != expected_pool:
        raise BindingOwnerResolutionError(
            f"Capital binding pool mismatch for {binding_key!r}: "
            f"expected {expected_pool!r}, got {actual_pool_id!r}"
        )
    if claimed_persona and claimed_persona != resolved_persona_id:
        raise BindingOwnerResolutionError(
            f"Capital binding persona mismatch for {binding_key!r}: "
            f"claimed {claimed_persona!r}, owner is {resolved_persona_id!r}"
        )
    return validated


def _resolve_decision_attribution(
    decision: Mapping[str, Any],
    *,
    capital_api_url: str,
    default_tenant_id: str,
    binding_cache: Dict[tuple[str, str], Mapping[str, Any]],
) -> tuple[str, str]:
    """Resolve and verify (persona_id, tenant_id) for an executed EvolutionDecision."""
    raw_metadata = decision.get("metadata")
    if raw_metadata is None:
        metadata: Mapping[str, Any] = {}
    elif isinstance(raw_metadata, Mapping):
        metadata = raw_metadata
    else:
        raise BindingOwnerResolutionError(
            f"metadata must be an object, got {type(raw_metadata).__name__!r}"
        )

    top_tenant_id = _clean_optional_str(decision.get("tenant_id"), "tenant_id")
    meta_tenant_id = _clean_optional_str(metadata.get("tenant_id"), "metadata.tenant_id")
    if top_tenant_id and meta_tenant_id and top_tenant_id != meta_tenant_id:
        raise BindingOwnerResolutionError(
            f"conflicting tenant_id values: {[top_tenant_id, meta_tenant_id]!r}"
        )
    if default_tenant_id and top_tenant_id and top_tenant_id != default_tenant_id:
        raise BindingOwnerResolutionError(
            f"decision tenant_id {top_tenant_id!r} does not match configured tenant {default_tenant_id!r}"
        )
    if default_tenant_id and meta_tenant_id and meta_tenant_id != default_tenant_id:
        raise BindingOwnerResolutionError(
            f"metadata.tenant_id {meta_tenant_id!r} does not match configured tenant {default_tenant_id!r}"
        )
    tenant_id = top_tenant_id or default_tenant_id
    if meta_tenant_id and not tenant_id:
        raise BindingOwnerResolutionError(
            "metadata.tenant_id cannot establish tenant scope without top-level tenant_id or EVOLUTION_DEFAULT_TENANT_ID"
        )

    top_pcb_id = _clean_binding_id(
        decision.get("persona_capital_binding_id"), "persona_capital_binding_id"
    )
    meta_pcb_id = _clean_binding_id(
        metadata.get("persona_capital_binding_id"), "metadata.persona_capital_binding_id"
    )
    if top_pcb_id and meta_pcb_id and top_pcb_id != meta_pcb_id:
        raise BindingOwnerResolutionError(
            f"conflicting persona_capital_binding_id values: {[top_pcb_id, meta_pcb_id]!r}"
        )
    pcb_id = top_pcb_id or meta_pcb_id

    top_pool_id = _clean_optional_str(decision.get("capital_pool_id"), "capital_pool_id")
    meta_pool_id = _clean_optional_str(
        metadata.get("capital_pool_id"), "metadata.capital_pool_id"
    )
    if top_pool_id and meta_pool_id and top_pool_id != meta_pool_id:
        raise BindingOwnerResolutionError(
            f"conflicting capital_pool_id values: {[top_pool_id, meta_pool_id]!r}"
        )
    capital_pool_id = top_pool_id or meta_pool_id

    top_persona_id = _clean_optional_str(decision.get("persona_id"), "persona_id")
    meta_persona_id = _clean_optional_str(metadata.get("persona_id"), "metadata.persona_id")
    raw_pool_member = metadata.get("pool_member")
    if raw_pool_member is None:
        pool_member: Mapping[str, Any] = {}
    elif isinstance(raw_pool_member, Mapping):
        pool_member = raw_pool_member
    else:
        raise BindingOwnerResolutionError(
            f"metadata.pool_member must be an object, got {type(raw_pool_member).__name__!r}"
        )
    pool_member_persona_id = _clean_optional_str(
        pool_member.get("persona_id"), "metadata.pool_member.persona_id"
    )
    claimed_persona_id = _merge_consistent_field(
        "persona_id", top_persona_id, meta_persona_id, pool_member_persona_id
    )

    if pcb_id:
        if not tenant_id:
            raise BindingOwnerResolutionError(
                "tenant_id is required for persona_capital_binding_id owner verification"
            )
        if not capital_pool_id:
            raise BindingOwnerResolutionError(
                "capital_pool_id is required for persona_capital_binding_id owner verification"
            )
        resolved = resolve_persona_owner_for_binding(
            pcb_id,
            capital_api_url=capital_api_url,
            tenant_id=tenant_id,
            capital_pool_id=capital_pool_id,
            expected_persona_id=claimed_persona_id,
            cache=binding_cache,
        )
        return resolved["persona_id"], resolved["tenant_id"]
    if top_persona_id:
        return top_persona_id, tenant_id
    if claimed_persona_id:
        raise BindingOwnerResolutionError(
            "metadata persona_id claim is non-authoritative without persona_capital_binding_id"
        )
    raise BindingOwnerResolutionError("has no persona_id or persona_capital_binding_id")

# Setup logs
log = logging.getLogger("learning-feedback-bridge")
if not log.handlers:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("[%(asctime)s] %(levelname)s [%(name)s]: %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)


# A known attribution conflict is re-sent only when its payload changes, or after
# this interval so that a separately authorized receipt repair is noticed.
CONFLICT_RECHECK_SECONDS = 3600.0

# (tenant_id, source_event_type, source_event_id) -> (payload digest, held at)
HeldConflicts = Dict[tuple[str, str, str], tuple[str, float]]


def _deliver_writeback(
    payload: Mapping[str, Any],
    *,
    memory_api_url: str,
    persona_store: Optional[Any],
    institutional_store: Optional[Any],
    held_conflicts: HeldConflicts,
    report: Dict[str, Any],
) -> Optional[bool]:
    """Return ``created``, or None while an attribution conflict is pending."""
    key = (str(payload["tenant_id"] or ""), payload["source_event_type"], payload["source_event_id"])
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode("utf-8")).hexdigest()
    reason = (
        f"{key[1]} {key[2]} pending: stored receipts attribute it to a different persona; "
        "needs a separately authorized reconciliation"
    )
    pending = {"source_event_type": key[1], "source_event_id": key[2], "tenant_id": key[0], "reason": reason}
    held = held_conflicts.get(key)
    if held and held[0] == digest and time.monotonic() - held[1] < CONFLICT_RECHECK_SECONDS:
        report["pending_conflicts"].append(pending)
        report["errors"].append(reason)
        return None

    from services.memory.learn_feedback_writeback import (
        ATTRIBUTION_CONFLICT_CODE,
        LearnFeedbackAttributionConflictError,
        write_learn_feedback,
    )
    try:
        if persona_store and institutional_store:
            result = write_learn_feedback(
                payload, persona_store=persona_store, institutional_store=institutional_store
            )
        else:
            req = urllib.request.Request(
                f"{memory_api_url}/api/memory/writebacks/learn-feedback",
                data=json.dumps(payload).encode("utf-8"),
                headers=_memory_headers(),
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=5.0) as resp:
                    result = json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                if exc.code != 409:
                    raise
                detail = json.loads(exc.read().decode("utf-8")).get("detail")
                if not isinstance(detail, dict) or detail.get("error") != ATTRIBUTION_CONFLICT_CODE:
                    raise
                raise LearnFeedbackAttributionConflictError(detail.get("message")) from exc
    except LearnFeedbackAttributionConflictError:
        held_conflicts[key] = (digest, time.monotonic())
        report["pending_conflicts"].append(pending)
        report["errors"].append(reason)
        log.warning("%s", reason)
        return None
    held_conflicts.pop(key, None)
    return bool(result.get("created", False))


def load_local_decisions(storage_path: Path) -> List[Dict[str, Any]]:
    """Load decisions from a local EvolutionDecisionStore JSON file."""
    if not storage_path.exists():
        return []
    try:
        text = storage_path.read_text(encoding="utf-8")
        if not text.strip():
            return []
        data = json.loads(text)
        if isinstance(data, dict):
            return list(data.values())
        if isinstance(data, list):
            return data
    except Exception as exc:
        log.warning("Failed to load local decisions from %s: %s", storage_path, exc)
    return []


def load_local_postmortems(storage_path: Path) -> List[Dict[str, Any]]:
    """Load postmortems from a local IncidentStore JSON file."""
    if not storage_path.exists():
        return []
    try:
        text = storage_path.read_text(encoding="utf-8")
        if not text.strip():
            return []
        data = json.loads(text)
        if isinstance(data, dict) and "postmortems" in data:
            return list(data["postmortems"])
    except Exception as exc:
        log.warning("Failed to load local postmortems from %s: %s", storage_path, exc)
    return []


def run_learning_feedback_bridge(
    *,
    evolution_api_url: Optional[str] = None,
    postmortems_api_url: Optional[str] = None,
    memory_api_url: Optional[str] = None,
    capital_api_url: Optional[str] = None,
    decisions_store_path: Optional[Path] = None,
    incidents_store_path: Optional[Path] = None,
    persona_store: Optional[Any] = None,
    institutional_store: Optional[Any] = None,
    skip_openclaw_sync: bool = False,
    held_conflicts: Optional[HeldConflicts] = None,
) -> Dict[str, Any]:
    """Poll executed decisions and published postmortems, post them to memory writeback,

    and run OpenClaw sync to materialize them to persona agent workspaces.
    """
    # 1. Resolve URLs and Paths
    evo_url = (evolution_api_url or os.getenv("EVOLUTION_API_URL", "http://localhost:8093")).strip().rstrip("/")
    pm_url = (postmortems_api_url or os.getenv("POSTMORTEMS_API_URL", "http://localhost:8091")).strip().rstrip("/")
    mem_url = (memory_api_url or os.getenv("MEMORY_API_URL", "http://localhost:8086")).strip().rstrip("/")
    cap_url = (
        capital_api_url
        or os.getenv("CAPITAL_API_URL")
        or os.getenv("PANTHEON_CAPITAL_API_URL")
        or os.getenv("AUTO_CONSUMER_CAPITAL_URL")
        or "http://localhost:8092"
    ).strip().rstrip("/")
    binding_cache: Dict[tuple[str, str], Mapping[str, Any]] = {}
    held_conflicts = {} if held_conflicts is None else held_conflicts

    evo_dir = os.getenv("EVOLUTION_DATA_DIR", "/tmp/pantheon/evolution")
    inc_dir = os.getenv("INCIDENT_DATA_DIR", "/tmp/pantheon/incident")
    default_decisions_path = Path(evo_dir) / "decisions.json"
    default_incidents_path = Path(inc_dir) / "incidents.json"

    dec_path = decisions_store_path or default_decisions_path
    inc_path = incidents_store_path or default_incidents_path
    report = {
        "processed_decisions": 0,
        "processed_postmortems": 0,
        "written_decisions": [],
        "written_postmortems": [],
        "pending_conflicts": [],
        "errors": [],
    }

    listed_sources = set()

    # 2. Fetch/Load Executed Decisions
    decisions: List[Dict[str, Any]] = []
    try:
        url = f"{evo_url}/api/evolution/proposals"
        headers = {"Accept": "application/json"}
        token = os.getenv("EVOLUTION_AUTH_TOKEN", "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        tenant = os.getenv("EVOLUTION_DEFAULT_TENANT_ID", "").strip()
        if tenant:
            headers["X-Tenant-Id"] = tenant
        req = urllib.request.Request(url, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            decisions = data.get("proposals") if isinstance(data, dict) else data
        log.info("Fetched %d decisions from evolution API %s", len(decisions), evo_url)
        listed_sources.add("evolution_decision_approved")
    except Exception as exc:
        report["errors"].append(f"Evolution source unavailable: {exc}")
        log.warning("Could not fetch decisions from evolution API: %s. Falling back to local file %s", exc, dec_path)
        decisions = load_local_decisions(dec_path) if decisions_store_path is not None else []
        log.info("Loaded %d decisions from local file %s", len(decisions), dec_path)

    # Filter executed decisions with non-empty outcome_summary
    executed_decisions: List[Dict[str, Any]] = []
    for d in decisions:
        # Check decision state
        state = str(d.get("decision_state") or "").lower()
        if state != "executed":
            continue
        # Check execution result
        exec_res = d.get("execution_result")
        if not exec_res:
            report["errors"].append(f"Decision {d.get('decision_id')} has no execution result")
            continue
        if not isinstance(exec_res, Mapping):
            report["errors"].append(f"Decision {d.get('decision_id')} has malformed execution result")
            continue
        status = str(exec_res.get("status") or "").lower()
        # Submitted dispatch intent has no terminal outcome and cannot teach memory.
        if status not in {"succeeded", "failed", "noop"}:
            report["errors"].append(f"Decision {d.get('decision_id')} has no terminal execution result")
            continue
        outcome = str(exec_res.get("outcome_summary") or "").strip()
        if not outcome:
            report["errors"].append(f"Decision {d.get('decision_id')} has no outcome summary")
            continue
        executed_decisions.append(d)

    # 3. Fetch/Load Published Postmortems
    postmortems: List[Dict[str, Any]] = []
    try:
        url = f"{pm_url}/api/postmortems?status=published"
        headers = {"Accept": "application/json", **_postmortems_auth_headers()}
        req = urllib.request.Request(url, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            postmortems = json.loads(resp.read().decode("utf-8"))
        log.info("Fetched %d published postmortems from postmortem API %s", len(postmortems), pm_url)
        listed_sources.add("postmortem_published")
    except Exception as exc:
        report["errors"].append(f"Postmortem source unavailable: {exc}")
        log.warning("Could not fetch postmortems from postmortem API: %s. Falling back to local file %s", exc, inc_path)
        pm_all = load_local_postmortems(inc_path) if incidents_store_path is not None else []
        postmortems = [p for p in pm_all if str(p.get("status") or "").lower() == "published"]
        log.info("Loaded %d published postmortems from local file %s", len(postmortems), inc_path)

    # 4. Process Decisions → write feedback to memory plane
    default_tenant_id = os.getenv("EVOLUTION_DEFAULT_TENANT_ID", "").strip()
    for d in executed_decisions:
        decision_id = d["decision_id"]
        try:
            persona_id, tenant_id = _resolve_decision_attribution(
                d,
                capital_api_url=cap_url,
                default_tenant_id=default_tenant_id,
                binding_cache=binding_cache,
            )
        except BindingOwnerResolutionError as exc:
            msg = f"Decision {decision_id} binding owner resolution failed: {exc}"
            report["errors"].append(msg)
            log.warning("%s", msg)
            continue

        exec_res = d["execution_result"]
        outcome = exec_res["outcome_summary"]

        payload = {
            "source_event_type": "evolution_decision_approved",
            "source_event_id": decision_id,
            "write_authority": "evolution-svc",
            "sponsor_persona_id": persona_id,
            "contributing_persona_ids": [persona_id],
            "summary": f"Executed evolution decision: {outcome}",
            "tenant_id": tenant_id or None,
            "runtime_telemetry_evidence": [
                {
                    "type": "evolution_decision",
                    "id": decision_id,
                    "target_id": d.get("target_id"),
                    "action_type": d.get("action_type"),
                    "outcome_summary": outcome,
                }
            ],
            "proposal_ids": [decision_id],
            "tags": ["evolution", "executed_decision", d.get("action_type", "")],
        }

        try:
            created = _deliver_writeback(
                payload,
                memory_api_url=mem_url,
                persona_store=persona_store,
                institutional_store=institutional_store,
                held_conflicts=held_conflicts,
                report=report,
            )
            if created is None:
                continue
            report["processed_decisions"] += 1
            if created:
                report["written_decisions"].append(decision_id)
                log.info("Learning feedback written for executed decision %s", decision_id)
            else:
                log.info("Learning feedback already exists for decision %s (idempotent)", decision_id)
        except Exception as exc:
            msg = f"Failed to write learning feedback for decision {decision_id}: {exc}"
            log.error(msg)
            report["errors"].append(msg)

    # 5. Process Postmortems → write feedback to memory plane
    for pm in postmortems:
        if str(pm.get("status") or "").lower() != "published":
            continue
        pm_id = pm["postmortem_id"]
        try:
            tenant_id = _clean_optional_str(pm.get("tenant_id"), "tenant_id") or default_tenant_id
            pcb_id = _clean_binding_id(
                pm.get("persona_capital_binding_id"), "persona_capital_binding_id"
            )
            claimed_persona_id = _clean_optional_str(pm.get("persona_id"), "persona_id")
            pm_pool_id = _clean_optional_str(pm.get("capital_pool_id"), "capital_pool_id")
            if pcb_id:
                resolved = resolve_persona_owner_for_binding(
                    pcb_id,
                    capital_api_url=cap_url,
                    tenant_id=tenant_id,
                    capital_pool_id=pm_pool_id,
                    expected_persona_id=claimed_persona_id,
                    cache=binding_cache,
                )
                persona_id = resolved["persona_id"]
                tenant_id = resolved["tenant_id"]
            elif claimed_persona_id:
                persona_id = claimed_persona_id
            else:
                report["errors"].append(f"Postmortem {pm_id} has no persona attribution")
                log.warning("Postmortem %s has no persona_id or persona_capital_binding_id; skipping", pm_id)
                continue
        except BindingOwnerResolutionError as exc:
            msg = f"Postmortem {pm_id} binding owner resolution failed: {exc}"
            report["errors"].append(msg)
            log.warning("%s", msg)
            continue

        root_cause = str(pm.get("root_cause") or pm.get("title") or "").strip()
        if not root_cause:
            report["errors"].append(f"Postmortem {pm_id} has no published findings")
            continue
        payload = {
            "source_event_type": "postmortem_published",
            "source_event_id": pm_id,
            "write_authority": "incident-svc",
            "sponsor_persona_id": persona_id,
            "contributing_persona_ids": [persona_id],
            "summary": f"Published postmortem: {root_cause}",
            "tenant_id": tenant_id or None,
            "runtime_telemetry_evidence": [
                {
                    "type": "postmortem",
                    "id": pm_id,
                    "incident_id": pm.get("incident_id"),
                    "root_cause": root_cause,
                }
            ],
            "proposal_ids": [pm_id],
            "tags": ["postmortem", "incident", persona_id],
        }

        try:
            created = _deliver_writeback(
                payload,
                memory_api_url=mem_url,
                persona_store=persona_store,
                institutional_store=institutional_store,
                held_conflicts=held_conflicts,
                report=report,
            )
            if created is None:
                continue
            report["processed_postmortems"] += 1
            if created:
                report["written_postmortems"].append(pm_id)
                log.info("Learning feedback written for postmortem %s", pm_id)
            else:
                log.info("Learning feedback already exists for postmortem %s (idempotent)", pm_id)
        except Exception as exc:
            msg = f"Failed to write learning feedback for postmortem {pm_id}: {exc}"
            log.error(msg)
            report["errors"].append(msg)

    # Forget a hold once its own source stops listing that tenant's record. An
    # expired hold suppresses nothing, so it is dropped even while a source is down.
    default_tenant = os.getenv("EVOLUTION_DEFAULT_TENANT_ID")
    listed = {
        (
            str(
                (row.get("tenant_id") if isinstance(row.get("tenant_id"), str) else "")
                or default_tenant
                or ""
            ).strip(),
            event_type,
            row.get(id_field),
        )
        for event_type, id_field, rows in (
            ("evolution_decision_approved", "decision_id", executed_decisions),
            ("postmortem_published", "postmortem_id", postmortems if "postmortem_published" in listed_sources else []),
        )
        for row in rows
    }
    for key, (_, held_at) in list(held_conflicts.items()):
        # A record without a tenant gets it from Capital, so it matches any tenant.
        dropped = key[1] in listed_sources and key not in listed and ("", *key[1:]) not in listed
        if dropped or time.monotonic() - held_at >= CONFLICT_RECHECK_SECONDS:
            del held_conflicts[key]

    # 6. Trigger OpenClaw Sync (reconcile) if configured and any new entries written
    if not skip_openclaw_sync and (report["written_decisions"] or report["written_postmortems"]):
        # Run sync-persona-agents to force materialization to MEMORY.md
        log.info("New learning feedback written to memory plane. Triggering OpenClaw agent synchronization...")
        try:
            # We can retrieve all personas from bff
            bff_url = os.getenv("BFF_API_URL", "http://localhost:18001").rstrip("/")
            req_url = f"{bff_url}/bff/personas"
            req = urllib.request.Request(req_url, headers=resolve_runtime_manager_auth(
                token_env_key="PANTHEON_BFF_AUTH_TOKEN",
                token_file_env_key="PANTHEON_BFF_AUTH_TOKEN_FILE",
                default_token="",
            ).headers(), method="GET")
            
            personas_list = []
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                personas_list = json.loads(resp.read().decode("utf-8"))
            
            if personas_list:
                # Run the openclaw-sync-persona-agents.py script via docker exec or subprocess
                script_path = Path(__file__).resolve().parents[2] / "scripts" / "openclaw-sync-persona-agents.py"
                if script_path.exists():
                    p = subprocess.Popen(
                        [sys.executable, str(script_path)],
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                    )
                    stdout, stderr = p.communicate(input=json.dumps(personas_list))
                    log.info("OpenClaw sync script exit=%d. stdout: %s. stderr: %s", p.returncode, stdout.strip(), stderr.strip())
        except Exception as exc:
            log.warning("Could not run OpenClaw agent synchronization: %s", exc)

    return report


def main() -> int:
    import argparse
    parser = argparse.ArgumentParser(description="Learning feedback bridge for OpenClaw.")
    parser.add_argument("--skip-openclaw-sync", action="store_true")
    parser.add_argument("--once", action="store_true", help="Run once and exit.")
    parser.add_argument("--poll", type=int, default=0, help="Poll interval in seconds (0 to disable).")
    args = parser.parse_args()

    if args.poll > 0:
        held_conflicts: HeldConflicts = {}
        log.info("Running learning feedback bridge daemon, polling every %ds", args.poll)
        while True:
            try:
                run_learning_feedback_bridge(
                    skip_openclaw_sync=args.skip_openclaw_sync, held_conflicts=held_conflicts
                )
            except Exception as exc:
                log.error("Unhandled error in bridge tick: %s", exc)
            time.sleep(args.poll)
    else:
        report = run_learning_feedback_bridge(skip_openclaw_sync=args.skip_openclaw_sync)
        return 1 if report["errors"] else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
