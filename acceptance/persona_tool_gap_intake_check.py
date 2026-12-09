"""DEV-A tool-gap admission/readback verification (PERSONA-TOOL-R1-MCP-RUNTIME-AND-PROBES-20261208 AC3).

HTTP-only, read-only, stdlib-only (bundled into the container probe, and imported by the supervisor-host
receipt probe). Unlike the earlier probe it FAILS for a revoked, expired, rejected or never-admitted
engineering request instead of passing because nothing contradicted it, and for an engineering-eligible
request whose approved outcome never reached the Persona owner.
"""
from __future__ import annotations

from typing import Any, Callable, Mapping
from urllib.parse import quote

ENGINEERING_ELIGIBLE = frozenset({"missing_mcp_facade", "adapter_gap", "underlying_oss_gap"})
NON_ENGINEERING = frozenset({"existing_tool_permission", "worker_activation",
                             "source_or_entitlement_gap", "one_off_research_compute"})
APPROVED_OUTCOMES = frozenset({"approved", "approved_with_conditions"})
DEAD_REQUEST_STATES = frozenset({"declined", "rejected", "expired", "revoked"})


def admission_failures(req: Mapping[str, Any], gov: Mapping[str, Any], *, eligible: bool) -> list[str]:
    """Failures for the Governance admission of one request (no network)."""
    out: list[str] = []
    state = str(gov.get("decision_state") or "")
    approved = (state == "decided" and str(gov.get("decision") or "").lower() in APPROVED_OUTCOMES
                and not gov.get("revoked_at"))
    grant = {}
    meta = gov.get("metadata") if isinstance(gov.get("metadata"), Mapping) else {}
    if isinstance(meta.get("grant_scope"), Mapping):
        grant = meta["grant_scope"]
    if eligible:
        if str(req.get("status") or "") in DEAD_REQUEST_STATES:
            out.append(f"engineering_request_not_live:{req.get('status')}")
        if state == "revoked" or gov.get("revoked_at"):
            out.append("engineering_decision_revoked")
        elif not approved:
            out.append("engineering_gap_not_approved_by_governance")
        if approved and grant.get("decision_kind") != "engineering_approval":
            out.append("engineering_gap_requires_engineering_approval_decision_kind")
        if req.get("profile_changed") is not False:
            out.append("engineering_approval_must_not_mutate_persona_profile")
    else:
        if grant.get("decision_kind") == "engineering_approval":
            out.append("non_engineering_gap_must_not_hold_engineering_approval")
    return out


def verify_tool_gap_intake_http(
    *,
    persona_get: Callable[[str], dict[str, Any]],
    governance_get: Callable[[str], dict[str, Any]],
    tenant_id: str,
    persona_id: str,
    request_id: str | None = None,
) -> dict[str, Any]:
    failures: list[str] = []
    report: dict[str, Any] = {"probe": "persona-tool-gap-intake-readback", "passed": False,
                              "tenant_id": tenant_id, "persona_id": persona_id, "request_id": request_id,
                              "capability_gap_type": None, "engineering_eligible": None, "failures": failures}
    pid = quote(persona_id, safe="")
    try:
        if request_id:
            req = persona_get(f"/api/personas/{pid}/tool-capability-requests/{quote(request_id, safe='')}")
        else:
            listed = persona_get(f"/api/personas/{pid}/tool-capability-requests?limit=50")
            rows = [r for r in (listed.get("requests") or []) if isinstance(r, Mapping) and isinstance(r.get("request"), Mapping)
                    and r["request"].get("capability_gap_type") in ENGINEERING_ELIGIBLE]
            if not rows:
                report.update({"not_applicable": True, "reason": "no_engineering_eligible_request"})
                return report
            req = dict(rows[0])
            report["request_id"] = request_id = str(req.get("request_id") or "")
    except Exception as exc:
        failures.append(f"persona_request_read_failed:{type(exc).__name__}")
        return report
    if req.get("tenant_id") != tenant_id or req.get("persona_id") != persona_id:
        failures.append("request_scope_mismatch")
    gap = str((req.get("request") or {}).get("capability_gap_type") or "")
    report["capability_gap_type"] = gap or None
    if gap not in ENGINEERING_ELIGIBLE and gap not in NON_ENGINEERING:
        failures.append("unknown_capability_gap_type")
        return report
    eligible = gap in ENGINEERING_ELIGIBLE
    report["engineering_eligible"] = eligible
    decision_id = str(req.get("governance_decision_id") or "").strip()
    if not decision_id:
        failures.append("governance_decision_id_missing")
        return report
    try:
        gov = governance_get(f"/api/governance/approvals/{quote(decision_id, safe='')}")
    except Exception as exc:
        failures.append(f"governance_decision_read_failed:{type(exc).__name__}")
        return report
    report["governance_decision_state"] = gov.get("decision_state")
    if gov.get("target_type") != "tool_capability_request":
        failures.append("governance_target_type_mismatch")
    if gov.get("tenant_id") != tenant_id or gov.get("persona_id") != persona_id:
        failures.append("governance_scope_mismatch")
    if gov.get("target_id") != req.get("request_id"):
        failures.append("governance_request_id_mismatch")
    if str(gov.get("target_version") or "") != str(req.get("version") or ""):
        failures.append("governance_revision_mismatch")
    if gov.get("proposal_content_digest") != req.get("content_digest"):
        failures.append("governance_content_digest_mismatch")
    failures.extend(admission_failures(req, gov, eligible=eligible))
    if eligible and not failures:
        # The persona must be able to read the engineering outcome back from its own owner record.
        if "engineering_outcome=" not in str(req.get("persona_summary") or ""):
            failures.append("engineering_receipt_not_synced_to_owner")
    report["passed"] = not failures
    return report
