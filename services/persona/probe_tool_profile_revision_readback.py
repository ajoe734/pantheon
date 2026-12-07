#!/usr/bin/env python3
# acceptance-owner: PERSONA-TOOL-P1-B-20261201
"""Read-only hosted acceptance probe for Persona P1-B versioned tool profile revision readback.

Performs strictly HTTP GET reads against the Persona owner and Governance owner.
Verifies request -> Governance decision -> Persona profile revision -> action-capability
readback alignment without mutating any state.

Environment variables (when invoked as a CLI):
  PANTHEON_PERSONA_API_URL        Base URL of the Persona owner service
  PANTHEON_PERSONA_READ_TOKEN     Read-only JWT/token for Persona owner
  PANTHEON_GOVERNANCE_API_URL     Base URL of the Governance service
  PANTHEON_GOVERNANCE_READ_TOKEN  Read-only JWT/token for Governance service
  PANTHEON_PROBE_TENANT_ID        Target tenant_id
  PANTHEON_PROBE_PERSONA_ID       Target ordinary persona_id
  PANTHEON_PROBE_DECISION_ID      Optional specific decision_id (defaults to active revision's decision)
"""
from __future__ import annotations

import json
import os
import sys
from typing import Any, Callable, Mapping
from urllib.parse import quote
from urllib.request import Request, urlopen


def _http_get_json(url: str, headers: Mapping[str, str], *, timeout: float = 10.0) -> dict[str, Any]:
    req = Request(url, headers={**dict(headers), "Accept": "application/json"}, method="GET")
    with urlopen(req, timeout=timeout) as resp:
        raw = resp.read(1048577)
        if len(raw) > 1048576:
            raise ValueError("response_budget_exceeded")
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("response_not_object")
        return data


def verify_profile_revision_readback(
    *,
    persona_get: Callable[[str], dict[str, Any]],
    governance_get: Callable[[str], dict[str, Any]],
    tenant_id: str,
    persona_id: str,
    decision_id: str | None = None,
) -> dict[str, Any]:
    """Read-only verification of Persona tool-profile revision, action-capability, and Governance decision."""
    failures: list[str] = []
    report: dict[str, Any] = {
        "probe": "persona-tool-profile-revision-readback",
        "passed": False,
        "tenant_id": tenant_id,
        "persona_id": persona_id,
        "active_revision": None,
        "pending_revision": None,
        "decision_id": decision_id,
        "request_id": None,
        "snapshot_id": None,
        "failures": failures,
    }
    if not tenant_id or not persona_id:
        failures.append("tenant_and_persona_required")
        return report

    try:
        profile_state = persona_get(f"/api/personas/{quote(persona_id, safe='')}/tool-profile")
    except Exception as exc:
        failures.append(f"persona_tool_profile_read_failed:{type(exc).__name__}")
        return report

    if profile_state.get("tenant_id") != tenant_id or profile_state.get("persona_id") != persona_id:
        failures.append("tool_profile_scope_mismatch")

    active_rev_id = str(profile_state.get("active_revision") or "").strip()
    report["active_revision"] = active_rev_id or None
    report["pending_revision"] = profile_state.get("pending_revision")
    revisions = profile_state.get("revisions") if isinstance(profile_state.get("revisions"), list) else []
    active_rev = next(
        (r for r in revisions if isinstance(r, Mapping) and str(r.get("revision_id") or "") == active_rev_id),
        None,
    )
    if active_rev is None:
        failures.append("active_revision_missing_from_lineage")
        return report
    if active_rev.get("state") != "effective":
        failures.append("active_revision_not_effective")

    try:
        action_cap = persona_get(
            f"/api/personas/{quote(persona_id, safe='')}/action-capability?run_purpose=daily_cycle"
        )
    except Exception as exc:
        failures.append(f"action_capability_read_failed:{type(exc).__name__}")
        return report

    report["snapshot_id"] = action_cap.get("snapshot_id")
    if action_cap.get("active_profile_revision") and action_cap.get("active_profile_revision") != active_rev_id:
        failures.append("action_capability_revision_mismatch")

    # Locate target revision for decision verification.
    target_rev = active_rev
    if decision_id:
        matched = next(
            (
                r for r in revisions
                if isinstance(r, Mapping)
                and isinstance(r.get("grant_binding"), Mapping)
                and str(r["grant_binding"].get("decision_id") or "") == decision_id
            ),
            None,
        )
        if matched is None:
            failures.append("decision_revision_not_found")
            return report
        target_rev = matched
    else:
        binding = active_rev.get("grant_binding") if isinstance(active_rev.get("grant_binding"), Mapping) else {}
        decision_id = str(binding.get("decision_id") or "").strip() or None
        report["decision_id"] = decision_id

    if decision_id:
        binding = target_rev.get("grant_binding") if isinstance(target_rev.get("grant_binding"), Mapping) else {}
        request_id = str(binding.get("request_id") or "").strip() or None
        report["request_id"] = request_id
        try:
            gov_record = governance_get(f"/api/governance/approvals/{quote(decision_id, safe='')}")
        except Exception as exc:
            failures.append(f"governance_readback_failed:{type(exc).__name__}")
            return report

        if gov_record.get("decision_id") != decision_id:
            failures.append("governance_decision_id_mismatch")
        if gov_record.get("tenant_id") != tenant_id:
            failures.append("governance_tenant_mismatch")
        if gov_record.get("persona_id") != persona_id:
            failures.append("governance_persona_mismatch")
        if gov_record.get("target_type") != "tool_capability_request":
            failures.append("governance_target_type_mismatch")
        if request_id and gov_record.get("target_id") != request_id:
            failures.append("governance_target_id_mismatch")
        if binding.get("content_digest") and gov_record.get("proposal_content_digest") != binding.get("content_digest"):
            failures.append("governance_digest_mismatch")

        revoked_in_gov = gov_record.get("decision_state") == "revoked" or bool(gov_record.get("revoked_at"))
        if revoked_in_gov and target_rev.get("state") == "effective":
            # If revoked in Governance, action-capability must already have stripped its granted tools!
            delta = target_rev.get("approved_delta") if isinstance(target_rev.get("approved_delta"), Mapping) else {}
            added = set(delta.get("added_tools") or [])
            eff_tools = set(action_cap.get("effective_tools") or [])
            if added & eff_tools:
                failures.append("revoked_grant_still_in_effective_tools")

        if request_id:
            try:
                req_record = persona_get(
                    f"/api/personas/{quote(persona_id, safe='')}/tool-capability-requests/{quote(request_id, safe='')}"
                )
                if req_record.get("governance_decision_id") != decision_id:
                    failures.append("request_decision_binding_mismatch")
                if req_record.get("content_digest") != gov_record.get("proposal_content_digest"):
                    failures.append("request_governance_digest_mismatch")
            except Exception as exc:
                failures.append(f"request_readback_failed:{type(exc).__name__}")

    report["passed"] = len(failures) == 0
    return report


def main() -> int:
    persona_base = (os.getenv("PANTHEON_PERSONA_API_URL") or "").strip().rstrip("/")
    persona_tok = (os.getenv("PANTHEON_PERSONA_READ_TOKEN") or "").strip()
    gov_base = (os.getenv("PANTHEON_GOVERNANCE_API_URL") or "").strip().rstrip("/")
    gov_tok = (os.getenv("PANTHEON_GOVERNANCE_READ_TOKEN") or "").strip()
    tenant_id = (os.getenv("PANTHEON_PROBE_TENANT_ID") or "").strip()
    persona_id = (os.getenv("PANTHEON_PROBE_PERSONA_ID") or "").strip()
    decision_id = (os.getenv("PANTHEON_PROBE_DECISION_ID") or "").strip() or None

    missing = [
        name
        for name, value in (
            ("PANTHEON_PERSONA_API_URL", persona_base),
            ("PANTHEON_PERSONA_READ_TOKEN", persona_tok),
            ("PANTHEON_GOVERNANCE_API_URL", gov_base),
            ("PANTHEON_GOVERNANCE_READ_TOKEN", gov_tok),
            ("PANTHEON_PROBE_TENANT_ID", tenant_id),
            ("PANTHEON_PROBE_PERSONA_ID", persona_id),
        )
        if not value
    ]
    if missing:
        print(json.dumps({
            "probe": "persona-tool-profile-revision-readback",
            "status": "skipped",
            "reason": "probe_env_incomplete",
            "missing_env": missing,
        }, indent=2, sort_keys=True))
        return 77

    report = verify_profile_revision_readback(
        persona_get=lambda path: _http_get_json(
            persona_base + path,
            {"Authorization": f"Bearer {persona_tok}", "X-Tenant-Id": tenant_id},
        ),
        governance_get=lambda path: _http_get_json(
            gov_base + path,
            {"Authorization": f"Bearer {gov_tok}"},
        ),
        tenant_id=tenant_id,
        persona_id=persona_id,
        decision_id=decision_id,
    )
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
