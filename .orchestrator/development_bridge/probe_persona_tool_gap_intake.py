#!/usr/bin/env python3
# acceptance-owner: PERSONA-TOOL-DEV-A-20261202
"""Read-only hosted acceptance probe for Persona TOOL-DEV-A tool-gap classification & bridge receipt readback.

Performs strictly HTTP GET reads against the Persona owner and Governance owner plus
read-only local supervisor receipt / TaskStore inspection without mutating any state.

Environment variables (when invoked as a CLI):
  PANTHEON_PERSONA_API_URL        Base URL of the Persona owner service
  PANTHEON_PERSONA_READ_TOKEN     Read-only JWT/token for Persona owner
  PANTHEON_GOVERNANCE_API_URL     Base URL of the Governance service
  PANTHEON_GOVERNANCE_READ_TOKEN  Read-only JWT/token for Governance service
  PANTHEON_PROBE_TENANT_ID        Target tenant_id
  PANTHEON_PROBE_PERSONA_ID       Target ordinary persona_id
  PANTHEON_PROBE_REQUEST_ID       Target ToolCapabilityRequest request_id
  PANTHEON_PROBE_REPO_ROOT        Optional local status root for read-only supervisor receipt check
  PANTHEON_PROBE_INBOX_DIR        Optional inbox directory override
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import quote
from urllib.request import Request, urlopen

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from acceptance.persona_tool_gap_intake_check import admission_failures
from services.governance.approval_targets import (
    classify_tool_capability_gap,
    grant_scope_errors,
)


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


def verify_tool_gap_intake_readback(
    *,
    persona_get: Callable[[str], dict[str, Any]],
    governance_get: Callable[[str], dict[str, Any]],
    tenant_id: str,
    persona_id: str,
    request_id: str,
    supervisor_receipt_reader: Callable[[str, str, str, int], dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Read-only verification of ToolCapabilityRequest -> Governance decision -> supervisor receipt."""
    failures: list[str] = []
    report: dict[str, Any] = {
        "probe": "persona-tool-gap-intake-readback",
        "passed": False,
        "tenant_id": tenant_id,
        "persona_id": persona_id,
        "request_id": request_id,
        "capability_gap_type": None,
        "engineering_eligible": None,
        "target_owner": None,
        "governance_decision_id": None,
        "governance_decision_state": None,
        "engineering_task_id": None,
        "routing_outcome": None,
        "failures": failures,
    }
    if not tenant_id or not persona_id or not request_id:
        failures.append("tenant_persona_and_request_required")
        return report

    try:
        req_record = persona_get(
            f"/api/personas/{quote(persona_id, safe='')}/tool-capability-requests/{quote(request_id, safe='')}"
        )
    except Exception as exc:
        failures.append(f"persona_request_read_failed:{type(exc).__name__}")
        return report

    if req_record.get("tenant_id") != tenant_id or req_record.get("persona_id") != persona_id:
        failures.append("request_scope_mismatch")
    if req_record.get("run_purpose") != "daily_cycle":
        failures.append("request_run_purpose_not_daily_cycle")

    req_body = req_record.get("request") if isinstance(req_record.get("request"), Mapping) else {}
    gap_type = str(req_body.get("capability_gap_type") or "").strip()
    report["capability_gap_type"] = gap_type or None
    try:
        classification = classify_tool_capability_gap(gap_type)
    except ValueError:
        failures.append("unknown_capability_gap_type")
        return report

    report["engineering_eligible"] = classification["engineering_eligible"]
    report["target_owner"] = classification["target_owner"]

    decision_id = str(req_record.get("governance_decision_id") or "").strip()
    report["governance_decision_id"] = decision_id or None
    if not decision_id:
        failures.append("governance_decision_id_missing")
        return report

    try:
        gov_record = governance_get(f"/api/governance/approvals/{quote(decision_id, safe='')}")
    except Exception as exc:
        failures.append(f"governance_decision_read_failed:{type(exc).__name__}")
        return report

    report["governance_decision_state"] = gov_record.get("decision_state")
    if gov_record.get("target_type") != "tool_capability_request":
        failures.append("governance_target_type_mismatch")
    if gov_record.get("tenant_id") != tenant_id or gov_record.get("persona_id") != persona_id:
        failures.append("governance_scope_mismatch")
    if gov_record.get("target_id") != request_id:
        failures.append("governance_request_id_mismatch")
    if str(gov_record.get("target_version") or "") != str(req_record.get("version") or ""):
        failures.append("governance_revision_mismatch")
    if gov_record.get("proposal_content_digest") != req_record.get("content_digest"):
        failures.append("governance_content_digest_mismatch")

    meta = gov_record.get("metadata") if isinstance(gov_record.get("metadata"), Mapping) else {}
    subj = meta.get("subject") if isinstance(meta.get("subject"), Mapping) else {}
    grant_scope = meta.get("grant_scope") if isinstance(meta.get("grant_scope"), Mapping) else None
    if grant_scope is not None:
        scope_errs = grant_scope_errors(
            grant_scope,
            subject=subj,
            tenant_id=tenant_id,
            persona_id=persona_id,
            target_id=request_id,
            target_version=str(req_record.get("version") or ""),
            content_digest=str(req_record.get("content_digest") or ""),
        )
        failures.extend(f"grant_scope:{err}" for err in scope_errs)

    # Admission is judged on the Governance decision itself, not on the absence of contradictions:
    # a revoked, expired, rejected or never-approved engineering request fails here.
    failures.extend(admission_failures(req_record, gov_record, eligible=bool(classification["engineering_eligible"])))

    if supervisor_receipt_reader is None and classification["engineering_eligible"]:
        # Without the supervisor receipt the engineering outcome is unverified: never a pass.
        report["receipt_unverified"] = True
        failures.append("supervisor_receipt_unverified")
    if supervisor_receipt_reader is not None:
        receipt = supervisor_receipt_reader(
            tenant_id,
            persona_id,
            request_id,
            int(req_record.get("version") or 1),
        )
        if classification["engineering_eligible"]:
            if receipt is None:
                failures.append("supervisor_receipt_missing")
            else:
                report["routing_outcome"] = receipt.get("routing_outcome")
                report["engineering_task_id"] = receipt.get("engineering_task_id")
                if receipt.get("tenant_id") != tenant_id or receipt.get("persona_id") != persona_id:
                    failures.append("supervisor_receipt_scope_mismatch")
                if receipt.get("content_digest") != req_record.get("content_digest"):
                    failures.append("supervisor_receipt_digest_mismatch")
                if receipt.get("profile_changed") is not False:
                    failures.append("supervisor_receipt_must_preserve_profile_unchanged")
        else:
            if receipt is not None and receipt.get("engineering_task_id"):
                failures.append("non_engineering_gap_must_not_have_engineering_task")

    report["passed"] = len(failures) == 0
    return report


def main() -> int:
    persona_url = os.getenv("PANTHEON_PERSONA_API_URL", "").strip().rstrip("/")
    persona_token = os.getenv("PANTHEON_PERSONA_READ_TOKEN", "").strip()
    gov_url = os.getenv("PANTHEON_GOVERNANCE_API_URL", "").strip().rstrip("/")
    gov_token = os.getenv("PANTHEON_GOVERNANCE_READ_TOKEN", "").strip()
    tenant_id = os.getenv("PANTHEON_PROBE_TENANT_ID", "").strip()
    persona_id = os.getenv("PANTHEON_PROBE_PERSONA_ID", "").strip()
    request_id = os.getenv("PANTHEON_PROBE_REQUEST_ID", "").strip()

    missing = [
        name
        for name, val in (
            ("PANTHEON_PERSONA_API_URL", persona_url),
            ("PANTHEON_PERSONA_READ_TOKEN", persona_token),
            ("PANTHEON_GOVERNANCE_API_URL", gov_url),
            ("PANTHEON_GOVERNANCE_READ_TOKEN", gov_token),
            ("PANTHEON_PROBE_TENANT_ID", tenant_id),
            ("PANTHEON_PROBE_PERSONA_ID", persona_id),
            ("PANTHEON_PROBE_REQUEST_ID", request_id),
        )
        if not val
    ]
    if missing:
        print(
            json.dumps(
                {
                    "probe": "persona-tool-gap-intake-readback",
                    "status": "skipped_unconfigured",
                    "missing_env": missing,
                },
                sort_keys=True,
            )
        )
        return 77

    repo_root = os.getenv("PANTHEON_PROBE_REPO_ROOT", "").strip()
    inbox_dir = os.getenv("PANTHEON_PROBE_INBOX_DIR", "").strip() or None
    receipt_reader = None
    if repo_root:
        orch_dir = str(Path(__file__).resolve().parents[1])
        if orch_dir not in sys.path:
            sys.path.insert(0, orch_dir)
        from development_bridge.persona_tool_gap_intake import read_scoped_persona_tool_gap_receipt

        def _read_receipt(tid: str, pid: str, rid: str, ver: int) -> dict[str, Any] | None:
            return read_scoped_persona_tool_gap_receipt(
                tenant_id=tid,
                persona_id=pid,
                request_id=rid,
                version=ver,
                repo_root=repo_root,
                inbox_dir=inbox_dir,
            )

        receipt_reader = _read_receipt

    report = verify_tool_gap_intake_readback(
        persona_get=lambda path: _http_get_json(
            f"{persona_url}{path}",
            {"Authorization": f"Bearer {persona_token}", "X-Tenant-Id": tenant_id},
        ),
        governance_get=lambda path: _http_get_json(
            f"{gov_url}{path}",
            {"Authorization": f"Bearer {gov_token}", "X-Tenant-Id": tenant_id},
        ),
        tenant_id=tenant_id,
        persona_id=persona_id,
        request_id=request_id,
        supervisor_receipt_reader=receipt_reader,
    )
    print(json.dumps(report, indent=2, sort_keys=True))
    if report.get("receipt_unverified") and report["failures"] == ["supervisor_receipt_unverified"]:
        return 77  # everything else verified, but the supervisor receipt could not be read: a skip, never a pass
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
