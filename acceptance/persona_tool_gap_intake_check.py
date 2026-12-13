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


PENDING_REQUEST_STATES = frozenset({"proposed", "under_review"})
REJECTED_REQUEST_STATES = frozenset({"rejected", "declined"})


def _grant_kind(gov: Mapping[str, Any]) -> Any:
    meta = gov.get("metadata") if isinstance(gov.get("metadata"), Mapping) else {}
    grant = meta.get("grant_scope") if isinstance(meta.get("grant_scope"), Mapping) else {}
    return grant.get("decision_kind")


def governance_disposition(req: Mapping[str, Any], gov: Mapping[str, Any]) -> str:
    """approved | rejected | pending | other, from the Governance decision (no network)."""
    state = str(gov.get("decision_state") or "")
    decision = str(gov.get("decision") or "").lower()
    revoked = state == "revoked" or bool(gov.get("revoked_at"))
    if state == "decided" and not revoked:
        if decision in APPROVED_OUTCOMES:
            return "approved"
        if decision == "rejected":
            return "rejected"
    if (not revoked and state in PENDING_REQUEST_STATES and not decision
            and str(req.get("status") or "") in PENDING_REQUEST_STATES):
        return "pending"
    return "other"


def rejection_reconciliation_failures(req: Mapping[str, Any], gov: Mapping[str, Any]) -> list[str]:
    """A decided, unrevoked rejection must be cleanly reflected on the Persona owner."""
    out: list[str] = []
    if str(req.get("status") or "") not in REJECTED_REQUEST_STATES:
        out.append(f"rejection_not_reconciled_on_owner:{req.get('status')}")
    if req.get("profile_changed") is not False:
        out.append("rejected_request_must_not_mutate_persona_profile")
    if _grant_kind(gov) == "engineering_approval":
        out.append("rejected_request_leaks_engineering_approval")
    if "engineering_outcome=" in str(req.get("persona_summary") or ""):
        out.append("rejected_request_leaks_engineering_outcome")
    return out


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


def _verify_request(req: Mapping[str, Any], *, governance_get: Callable[[str], dict[str, Any]], tenant_id: str,
                    persona_id: str, report: dict[str, Any], sweep: bool = False) -> tuple[list[str], str]:
    """Verify one listed/read request; returns (failures, disposition)."""
    failures: list[str] = []
    if req.get("tenant_id") != tenant_id or req.get("persona_id") != persona_id:
        failures.append("request_scope_mismatch")
    gap = str((req.get("request") or {}).get("capability_gap_type") or "")
    report["capability_gap_type"] = gap or None
    if gap not in ENGINEERING_ELIGIBLE and gap not in NON_ENGINEERING:
        failures.append("unknown_capability_gap_type")
        return failures, "other"
    eligible = gap in ENGINEERING_ELIGIBLE
    report["engineering_eligible"] = eligible
    decision_id = str(req.get("governance_decision_id") or "").strip()
    if not decision_id:
        failures.append("governance_decision_id_missing")
        return failures, "other"
    try:
        gov = governance_get(f"/api/governance/approvals/{quote(decision_id, safe='')}")
    except Exception as exc:
        failures.append(f"governance_decision_read_failed:{type(exc).__name__}")
        return failures, "other"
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
    disposition = governance_disposition(req, gov) if eligible else "other"
    if eligible and disposition == "rejected":
        failures.extend(rejection_reconciliation_failures(req, gov))
        if any(f.startswith("rejection_not_reconciled") for f in failures):
            failures.append("engineering_gap_not_approved_by_governance")
        return failures, "rejected"
    admission = admission_failures(req, gov, eligible=eligible)
    if sweep and disposition == "pending":  # awaiting the operator: honest skip, not a failure (explicit mode stays strict)
        admission = [f for f in admission if f != "engineering_gap_not_approved_by_governance"]
        # a pending request must be clean: any leaked engineering approval/outcome is an anomaly, not a skip
        if _grant_kind(gov) == "engineering_approval":
            admission.append("pending_request_leaks_engineering_approval")
        if "engineering_outcome=" in str(req.get("persona_summary") or ""):
            admission.append("pending_request_leaks_engineering_outcome")
    failures.extend(admission)
    if eligible and not failures:
        # The persona must be able to read the engineering outcome back from its own owner record.
        if disposition == "approved" and "engineering_outcome=" not in str(req.get("persona_summary") or ""):
            failures.append("engineering_receipt_not_synced_to_owner")
    return failures, disposition


def _created_key(r: Mapping[str, Any]) -> str:
    return str(r.get("created_at") or r.get("updated_at") or "")


def verify_tool_gap_intake_http(
    *,
    persona_get: Callable[[str], dict[str, Any]],
    governance_get: Callable[[str], dict[str, Any]],
    tenant_id: str,
    persona_id: str,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Explicit ``request_id``: strict. Sweep (``request_id`` None): inspect every listed request; prefer the newest
    approved live engineering request, else pass on a reconciled Governance rejection, else skip while only clean
    proposed/under_review requests await the operator."""
    failures: list[str] = []
    report: dict[str, Any] = {"probe": "persona-tool-gap-intake-readback", "passed": False,
                              "tenant_id": tenant_id, "persona_id": persona_id, "request_id": request_id,
                              "capability_gap_type": None, "engineering_eligible": None, "failures": failures}
    pid = quote(persona_id, safe="")
    if request_id:
        try:
            req = persona_get(f"/api/personas/{pid}/tool-capability-requests/{quote(request_id, safe='')}")
        except Exception as exc:
            failures.append(f"persona_request_read_failed:{type(exc).__name__}")
            return report
        fails, disposition = _verify_request(req, governance_get=governance_get, tenant_id=tenant_id,
                                             persona_id=persona_id, report=report)
        failures.extend(fails)
        if disposition == "rejected" and not failures:
            report["disposition"] = "rejected_reconciled"
        report["passed"] = not failures
        return report
    try:
        listed = persona_get(f"/api/personas/{pid}/tool-capability-requests?limit=50")
    except Exception as exc:
        failures.append(f"persona_request_read_failed:{type(exc).__name__}")
        return report
    rows = [r for r in (listed.get("requests") or []) if isinstance(r, Mapping) and isinstance(r.get("request"), Mapping)]
    eligible_rows = sorted((r for r in rows if r["request"].get("capability_gap_type") in ENGINEERING_ELIGIBLE),
                           key=_created_key, reverse=True)
    for r in rows:  # non-engineering requests must never hold an engineering approval
        if r["request"].get("capability_gap_type") in NON_ENGINEERING and str(r.get("governance_decision_id") or "").strip():
            scratch: dict[str, Any] = {}
            fails, _ = _verify_request(r, governance_get=governance_get, tenant_id=tenant_id, persona_id=persona_id,
                                       report=scratch)
            failures.extend(f"{f}:{r.get('request_id')}" for f in fails
                            if "engineering" in f or f.startswith("governance_decision_read_failed"))
    if not eligible_rows:
        if failures:
            return report
        report.update({"not_applicable": True, "reason": "no_engineering_eligible_request"})
        return report
    results = []
    for r in eligible_rows:
        scratch = {}
        fails, disp = _verify_request(r, governance_get=governance_get, tenant_id=tenant_id, persona_id=persona_id,
                                      report=scratch, sweep=True)
        results.append((r, fails, disp, scratch))
    chosen = next((x for x in results if x[2] == "approved"), None)
    for r, fails, disp, _s in results:
        # an anomalous request (leak, mismatch, revoked, unreconciled rejection) fails closed; an approved choice
        # must not mask a rejected/pending sibling's anomalies (older dead/approved history stays tolerated)
        if fails and (chosen is None or (disp in ("rejected", "pending") and r is not chosen[0])):
            failures.extend(f"{f}:{r.get('request_id')}" for f in fails)
    if chosen is None:
        if failures:
            return report
        chosen = next((x for x in results if x[2] == "rejected"), None)
        if chosen is not None:
            report.update(chosen[3])
            report["request_id"] = str(chosen[0].get("request_id") or "")
            report["disposition"] = "rejected_reconciled"
            report["passed"] = True
            return report
        report.update({"not_applicable": True, "reason": "pending_governance_disposition"})
        return report
    r, fails, _d, scratch = chosen
    report.update(scratch)
    report["request_id"] = str(r.get("request_id") or "")
    failures.extend(fails)
    report["passed"] = not failures
    return report
