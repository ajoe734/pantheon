"""Service-bound E2E and unit tests for TOOL-DEV-A (PERSONA-TOOL-DEV-A-20261202).

Exercises:
- Canonical 7-gap classification & Governance decision_kind enforcement
- Four negative routing cases (TDA-01 existing_tool_permission, TDA-02 worker_activation,
  TDA-04 source_or_entitlement_gap, one_off_research_compute) -> 0 engineering tasks
- Positive thin-wrapper intake (TDA-03) across real Persona FastAPI owner, real Governance
  FastAPI owner, real PersonaCycleController/CycleOwners, Ed25519 Development Bridge,
  real supervisor.drain_assistant_dev_packet_inbox, and restart-surviving scoped readback
- Positive adapter_gap & approved underlying_oss_gap (TDA-05) with byte-preserving retry
  (identical signed bytes / emittedAt / SHA-256) and conflicting digest fail-closed
- Revision, digest, scope, expiry, tenant, provenance, review-independence, and active-task
  overlap guards
- Pre-admission and post-admission revocation status lifecycle preservation
- Read-only hosted acceptance probe (live TestClient verification + clean-env exit 77)
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from services.foundation.reliable_delivery import build_record_store
from services.governance import approval_targets
from services.persona.persona_cycle_controller import CycleOwners
from services.persona.tool_capability_requests import (
    CreateToolCapabilityRequestBody,
    PersistentToolCapabilityRequestOwner,
    ToolCapabilityProposalParameters,
)
from services.persona.write_owner import (
    CreatePersonaRequest,
    PersistentPersonaOwner,
    create_app as create_persona_app,
)
from services.runtime_auth_inbound import encode_jwt_hs256

from .. import dev_bridge_inbox, persona_tool_gap_intake as intake
from ..probe_persona_tool_gap_intake import verify_tool_gap_intake_readback
from .dev_bridge_test_support import (
    authoritative_test_runtime_env,
    write_materializing_ai_status,
)

_KEY_STORE = {"assistant-bridge-dev": b"persona-tool-gap-test-signing-seed-v1"}
_FIXED_NOW = datetime(2026, 12, 7, 12, 0, 0, tzinfo=timezone.utc)
_PERSONA_SECRET = "tool-dev-a-persona-jwt-secret-0123456789"
_GOV_SECRET = "tool-dev-a-gov-jwt-secret-0123456789"


def _persona_jwt(sub: str, roles: list[str], tenant_id: str) -> str:
    return encode_jwt_hs256(
        {"sub": sub, "roles": roles, "tenant_id": tenant_id, "exp": 4102444800},
        secret=_PERSONA_SECRET,
    )


def _gov_jwt(sub: str, roles: list[str], tenant_id: str) -> str:
    return encode_jwt_hs256(
        {
            "sub": sub,
            "roles": roles,
            "tenant_id": tenant_id,
            "iss": "pantheon-test-iss",
            "aud": "pantheon-test-aud",
            "exp": 4102444800,
        },
        secret=_GOV_SECRET,
    )


def _build_service_stack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Wire real Governance FastAPI app + real Persona FastAPI app + isolated supervisor repo root."""
    monkeypatch.setenv("PANTHEON_PERSONA_JWT_SECRET", _PERSONA_SECRET)
    monkeypatch.setenv("PERSONA_JWT_SECRET", _PERSONA_SECRET)
    monkeypatch.setenv("PANTHEON_GOVERNANCE_JWT_SECRET", _GOV_SECRET)
    monkeypatch.setenv("PANTHEON_GOVERNANCE_JWT_ISSUER", "pantheon-test-iss")
    monkeypatch.setenv("PANTHEON_GOVERNANCE_JWT_AUDIENCE", "pantheon-test-aud")
    monkeypatch.setenv("GOVERNANCE_DATA_DIR", str(tmp_path / "gov_data"))
    monkeypatch.setenv("PERSONA_STORE_BACKEND", "json")
    monkeypatch.setenv("PERSONA_TOOL_CAPABILITY_REQUEST_STORE_BACKEND", "json")
    monkeypatch.setenv("PANTHEON_TOOL_CAPABILITY_REQUEST_INTAKE_ENABLED", "true")
    from ..dev_bridge_signer import public_key_environment

    monkeypatch.setenv("BRIDGE_SIGNING_PUBLIC_KEYS_JSON", public_key_environment(_KEY_STORE))

    gov_control_dir = str(Path(__file__).resolve().parents[3] / "services" / "control-plane" / "governance")
    if gov_control_dir not in sys.path:
        sys.path.insert(0, gov_control_dir)

    from approval_decision import ApprovalDecision  # type: ignore
    from services.governance import main as gov_main
    from services.governance.pg_store import ApprovalCommandConflict, ApprovalCommandNotFound

    class _CasMemoryStore:
        def __init__(self) -> None:
            self.rows: dict[str, dict[str, Any]] = {}
            self.receipts: dict[tuple[str, str, str], tuple[str, dict[str, Any]]] = {}

        def get(self, decision_id: str) -> Any:
            row = self.rows.get(decision_id)
            return ApprovalDecision.from_dict(copy.deepcopy(row)) if row else None

        def list_all(self, tenant_id: str | None = None, **kwargs: Any) -> list[Any]:
            return [
                ApprovalDecision.from_dict(copy.deepcopy(row))
                for row in self.rows.values()
                if tenant_id is None or row.get("tenant_id") == tenant_id
            ]

        def find_by_target(self, target_type: str, target_id: str) -> list[Any]:
            return [d for d in self.list_all() if d.target_id == target_id]

        def execute_command(self, *, command: dict[str, Any], mutate: Any, audit_store: Any) -> dict[str, Any]:
            digest = hashlib.sha256(json.dumps(command, sort_keys=True).encode()).hexdigest()
            key = (command["tenant_id"], command["actor_id"], command["idempotency_key"])
            if key in self.receipts:
                if self.receipts[key][0] != digest:
                    raise ApprovalCommandConflict("Idempotency key has different command content")
                return copy.deepcopy(self.receipts[key][1])
            base = self.rows.get(command["decision_id"])
            if base and base["tenant_id"] != command["tenant_id"]:
                raise ApprovalCommandNotFound("Approval decision not found")
            if (base.get("version", 0) if base else 0) != command["expected_version"]:
                raise ApprovalCommandConflict("Approval base version is stale")
            decision = mutate(ApprovalDecision.from_dict(copy.deepcopy(base)) if base else None)
            decision.version = command["expected_version"] + 1
            decision.event_id = f"evt-{decision.version}"
            payload = decision.to_dict()
            self.rows[decision.decision_id] = payload
            self.receipts[key] = (digest, copy.deepcopy(payload))
            return copy.deepcopy(payload)

    gov_store = _CasMemoryStore()
    monkeypatch.setattr(gov_main, "store", gov_store)
    gov_client = TestClient(gov_main.app)

    proposer_token = _gov_jwt("persona-svc", ["approval_proposer"], "tenant-alpha")
    reviewer_token = _gov_jwt("gov-reviewer-1", ["risk_owner"], "tenant-alpha")
    admin_token = _persona_jwt("persona-cycle-controller", ["persona.admin"], "tenant-alpha")
    viewer_token = _persona_jwt("persona-reader", ["viewer"], "tenant-alpha")
    tenant_b_token = _persona_jwt("tenant-b-reader", ["viewer"], "tenant-beta")

    def _gov_sender(payload: dict[str, Any]) -> dict[str, Any]:
        did = payload["decision_id"]
        headers = {
            "Authorization": f"Bearer {proposer_token}",
            "X-Tenant-Id": payload["tenant_id"],
            "Idempotency-Key": did,
        }
        r = gov_client.get(f"/api/governance/approvals/{did}", headers=headers)
        if r.status_code == 200:
            return r.json()
        r = gov_client.post("/api/governance/approvals", json=payload, headers=headers)
        assert r.status_code in (200, 201), r.text
        return r.json()

    persona_path = tmp_path / "personas.json"
    persona_owner = PersistentPersonaOwner.from_json_path(persona_path)
    for pid, name, tid, state in (
        ("persona-alpha", "Alpha Researcher", "tenant-alpha", "paper_owner"),
        ("persona-beta", "Beta Researcher", "tenant-alpha", "paper_owner"),
        ("persona-panel", "Panel Consultant", "tenant-alpha", "consultable"),
        ("persona-other-tenant", "Other Tenant", "tenant-beta", "paper_owner"),
    ):
        persona_owner.create(
            CreatePersonaRequest(
                actor_id="persona-admin",
                persona_id=pid,
                name=name,
                mandate="Research",
                tenant_id=tid,
            )
        )
        raw = persona_owner._records.get(pid)
        assert persona_owner._records.compare_and_set(pid, raw, {**raw, "lifecycle_state": state})[0]

    req_store_path = tmp_path / "tool_capability_requests.json"
    req_records = build_record_store(
        backend="json",
        dsn=None,
        table_name="persona.tool_capability_requests",
        json_path=str(req_store_path),
        owner_service="persona-svc",
    )
    req_owner = PersistentToolCapabilityRequestOwner(
        req_records,
        persona_owner,
        governance_sender=_gov_sender,
        proposer_id="persona-svc",
        now=lambda: _FIXED_NOW,
    )
    persona_app = create_persona_app(
        owner=persona_owner,
        tool_capability_request_owner=req_owner,
    )
    persona_client = TestClient(persona_app)

    # Isolated supervisor / development-bridge repository root.
    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    write_materializing_ai_status(repo_root)
    (repo_root / "ai-activity-log.jsonl").write_text("", encoding="utf-8")

    return {
        "tmp_path": tmp_path,
        "repo_root": repo_root,
        "persona_path": persona_path,
        "req_store_path": req_store_path,
        "persona_owner": persona_owner,
        "req_owner": req_owner,
        "persona_client": persona_client,
        "gov_client": gov_client,
        "gov_store": gov_store,
        "proposer_token": proposer_token,
        "reviewer_token": reviewer_token,
        "admin_token": admin_token,
        "viewer_token": viewer_token,
        "tenant_b_token": tenant_b_token,
    }


def _make_request_body(
    *,
    gap_type: str = "missing_mcp_facade",
    operation: str = "quant_research.run_diagnostics",
    adapter_ref: str | None = "services/research/adapters/statsmodels_adapter.py",
    oss_candidate: str | None = "statsmodels",
    alternatives: list[str] | None = None,
    acceptance_cases: list[str] | None = None,
    expiry: str | None = "2026-12-20T00:00:00Z",
) -> dict[str, Any]:
    params = ToolCapabilityProposalParameters(
        capability_gap_type=gap_type,  # type: ignore[arg-type]
        research_question="Verify cointegration stability across Taiwan semiconductor pairs",
        requested_operation=operation,
        capability_tags=["econometrics", "diagnostics"],
        why_existing_insufficient="Adapter exists in statsmodels_adapter but lacks an OpenClaw MCP facade",
        expected_input="governed_snapshot_ref + pair_symbols + window_days",
        expected_output="cointegration_pvalue + owner_research_artifact_ref",
        data_classes=["market_ohlcv"],
        min_data_scope="TWSE daily bars 252d read_only",
        read_write_behavior="read_only",
        budget={"max_calls_per_run": 4, "max_latency_seconds": 30, "cost_cap_note": "bounded local compute"},
        acceptance_cases=acceptance_cases or [
            "positive: valid governed snapshot returns statsmodels cointegration receipt",
            "negative: unentitled tenant or stale snapshot fails closed",
        ],
        underlying_oss_candidate=oss_candidate,
        existing_adapter_ref=adapter_ref,
        alternatives=alternatives if alternatives is not None else [
            "checked OpenClaw catalog: no MCP facade exposed",
            "evaluated one-off sandbox compute: reusable across daily cycles",
        ],
        expiry=expiry,
    )
    body = CreateToolCapabilityRequestBody(
        run_purpose="daily_cycle",
        session_ref="sess-alpha-20261207",
        run_ref="run-alpha-20261207-01",
        packet_id="pkt-alpha-20261207-01",
        case_file_id="cf-alpha-20261207-01",
        proposal_index=0,
        evidence_refs=["casefile:cf-alpha-20261207-01", "prototype:research-proto-001"],
        cited_case_file_item_ids=["item-1"],
        reason="Need thin MCP facade over existing statsmodels diagnostics adapter",
        request=params,
    )
    return body.model_dump(mode="json")


def _submit_via_http(
    env: dict[str, Any],
    *,
    idem_key: str,
    persona_id: str = "persona-alpha",
    tenant_id: str = "tenant-alpha",
    **kwargs: Any,
) -> dict[str, Any]:
    body = _make_request_body(**kwargs)
    resp = env["persona_client"].post(
        f"/api/personas/{persona_id}/tool-capability-requests",
        json=body,
        headers={
            "Authorization": f"Bearer {env['admin_token']}",
            "X-Tenant-Id": tenant_id,
            "Idempotency-Key": idem_key,
        },
    )
    assert resp.status_code in (200, 201), resp.text
    return resp.json()


def _approve_in_governance(
    env: dict[str, Any],
    record: dict[str, Any],
    *,
    decision_kind: str = "engineering_approval",
    expires_at: str | None = None,
    allowed_scope: list[str] | None = None,
    target_repo: str = "pantheon",
) -> dict[str, Any]:
    did = record["governance_decision_id"]
    headers = {
        "Authorization": f"Bearer {env['reviewer_token']}",
        "X-Tenant-Id": record["tenant_id"],
    }
    rev = env["gov_client"].post(
        f"/api/governance/approvals/{did}/review",
        json={"expected_version": 1, "actor_role": "risk_owner", "actor_id": "gov-reviewer-1"},
        headers={**headers, "Idempotency-Key": f"rev-{did}"},
    )
    assert rev.status_code == 200, rev.text

    exp = expires_at or (datetime.now(timezone.utc) + timedelta(days=5)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    grant_scope: dict[str, Any] = {
        "decision_kind": decision_kind,
        "tenant_id": record["tenant_id"],
        "persona_id": record["persona_id"],
        "request_id": record["request_id"],
        "request_version": str(record["version"]),
        "content_digest": record["content_digest"],
        "run_purpose": "daily_cycle",
        "granted_tools": [],
    }
    if decision_kind == "engineering_approval":
        grant_scope["target_repo"] = target_repo
        if allowed_scope is not None:
            grant_scope["allowed_scope"] = allowed_scope

    dec = env["gov_client"].post(
        f"/api/governance/approvals/{did}/decide",
        json={
            "expected_version": 2,
            "outcome": "approved",
            "rationale": "Scoped engineering review approved; no tool grant implied",
            "actor_role": "risk_owner",
            "actor_id": "gov-reviewer-1",
            "expires_at": exp,
            "grant_scope": grant_scope,
        },
        headers={**headers, "Idempotency-Key": f"dec-{did}"},
    )
    assert dec.status_code == 200, dec.text
    return dec.json()


def _revoke_in_governance(env: dict[str, Any], record: dict[str, Any]) -> dict[str, Any]:
    did = record["governance_decision_id"]
    headers = {
        "Authorization": f"Bearer {env['reviewer_token']}",
        "X-Tenant-Id": record["tenant_id"],
        "Idempotency-Key": f"revoke-{did}",
    }
    cur = env["gov_client"].get(f"/api/governance/approvals/{did}", headers=headers).json()
    resp = env["gov_client"].post(
        f"/api/governance/approvals/{did}/revoke",
        json={
            "expected_version": cur["version"],
            "actor_role": "risk_owner",
            "actor_id": "gov-reviewer-1",
        },
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_tda_seven_gap_classification_and_governance_decision_kind_enforcement():
    """All 7 documented gap types classify deterministically and enforce strict decision_kind boundaries."""
    assert len(approval_targets.TOOL_CAPABILITY_GAP_TYPES) == 7
    assert approval_targets.ENGINEERING_CAPABILITY_GAP_TYPES == frozenset({
        "missing_mcp_facade",
        "adapter_gap",
        "underlying_oss_gap",
    })
    assert approval_targets.NON_ENGINEERING_CAPABILITY_GAP_TYPES == frozenset({
        "existing_tool_permission",
        "worker_activation",
        "source_or_entitlement_gap",
        "one_off_research_compute",
    })

    for gap in approval_targets.NON_ENGINEERING_CAPABILITY_GAP_TYPES:
        info = intake.classify_persona_tool_gap(gap)
        assert info["engineering_eligible"] is False
    for gap in approval_targets.ENGINEERING_CAPABILITY_GAP_TYPES:
        info = intake.classify_persona_tool_gap(gap)
        assert info["engineering_eligible"] is True
        assert info["expected_decision_kind"] == "engineering_approval"

    digest = "a" * 64
    base_scope = {
        "tenant_id": "t1",
        "persona_id": "p1",
        "request_id": "tcr-1",
        "request_version": "1",
        "content_digest": digest,
        "run_purpose": "daily_cycle",
        "granted_tools": [],
    }

    # engineering_approval MUST be rejected for all 4 non-engineering gap types.
    for non_eng_gap in approval_targets.NON_ENGINEERING_CAPABILITY_GAP_TYPES:
        errs = approval_targets.grant_scope_errors(
            {**base_scope, "decision_kind": "engineering_approval"},
            subject={"capability_gap_type": non_eng_gap, "request_id": "tcr-1", "persona_id": "p1", "content_digest": digest},
        )
        assert any("engineering_approval" in e for e in errs), (non_eng_gap, errs)

    # worker_activation & data_entitlement only match their exact gap types.
    assert approval_targets.grant_scope_errors(
        {**base_scope, "decision_kind": "worker_activation"},
        subject={"capability_gap_type": "worker_activation", "request_id": "tcr-1", "persona_id": "p1", "content_digest": digest},
    ) == []
    assert any(
        "worker_activation" in e
        for e in approval_targets.grant_scope_errors(
            {**base_scope, "decision_kind": "worker_activation"},
            subject={"capability_gap_type": "missing_mcp_facade", "request_id": "tcr-1", "persona_id": "p1", "content_digest": digest},
        )
    )
    assert approval_targets.grant_scope_errors(
        {**base_scope, "decision_kind": "data_entitlement"},
        subject={"capability_gap_type": "source_or_entitlement_gap", "request_id": "tcr-1", "persona_id": "p1", "content_digest": digest},
    ) == []
    assert any(
        "source_or_entitlement_gap" in e
        for e in approval_targets.grant_scope_errors(
            {**base_scope, "decision_kind": "data_entitlement"},
            subject={"capability_gap_type": "one_off_research_compute", "request_id": "tcr-1", "persona_id": "p1", "content_digest": digest},
        )
    )

    # Forbidden engineering scope paths fail closed.
    for bad_path in (
        "services/execution/router.py",
        "services/capital/pool.py",
        "services/governance/main.py",
        ".orchestrator/supervisor.py",
        "../outside",
        "/etc/passwd",
        "ai-status.json",
    ):
        errs = approval_targets.grant_scope_errors(
            {**base_scope, "decision_kind": "engineering_approval", "allowed_scope": [bad_path]},
            subject={"capability_gap_type": "missing_mcp_facade", "request_id": "tcr-1", "persona_id": "p1", "content_digest": digest},
        )
        assert any("forbidden or invalid path" in e for e in errs), (bad_path, errs)


def test_tda01_02_04_and_one_off_four_negative_routing_cases(tmp_path, monkeypatch):
    """TDA-01, TDA-02, TDA-04, and one_off_research_compute stay with existing non-engineering owners."""
    env = _build_service_stack(tmp_path, monkeypatch)
    cases = [
        ("existing_tool_permission", "governance_persona_profile_owner", "route_to_p1_tool_use_grant"),
        ("worker_activation", "oss_worker_activation_owner", "route_to_worker_activation_gate"),
        ("source_or_entitlement_gap", "source_data_owner", "route_to_source_entitlement_owner"),
        ("one_off_research_compute", "existing_sandbox_oss_adapter", "route_to_one_off_research_compute"),
    ]
    for idx, (gap_type, expected_owner, expected_action) in enumerate(cases):
        record = _submit_via_http(
            env,
            idem_key=f"neg-route-{idx}",
            gap_type=gap_type,
            operation=f"research.op_{idx}",
        )
        result = intake.submit_persona_tool_gap_to_bridge(
            record,
            governance_decision=None,
            repo_root=env["repo_root"],
            key_store=_KEY_STORE,
            now_fn=lambda: _FIXED_NOW,
        )
        assert result["status"] == "routed_to_existing_owner"
        assert result["queued"] is False
        assert result["packet_id"] is None
        assert result["task_id"] is None
        receipt = result["receipt"]
        assert receipt["routing_outcome"] == "routed_to_existing_owner"
        assert receipt["target_owner"] == expected_owner
        assert receipt["reason"] == expected_action
        assert receipt["engineering_task_id"] is None
        assert receipt["profile_changed"] is False

    # Zero packets queued and zero engineering tasks created in TaskStore.
    inbox = env["repo_root"] / ".orchestrator" / "assistant-dev-packets"
    assert not (inbox / "pending").exists() or list((inbox / "pending").glob("*.json")) == []
    state = json.loads((env["repo_root"] / "ai-status.json").read_text(encoding="utf-8"))
    assert state["tasks"] == []


def test_tda03_service_bound_thin_wrapper_intake_supervisor_receipt_and_restart_readback(tmp_path, monkeypatch):
    """TDA-03 full E2E: Persona owner -> Governance -> Ed25519 bridge -> supervisor drain -> restart readback -> probe."""
    env = _build_service_stack(tmp_path, monkeypatch)
    record = _submit_via_http(
        env,
        idem_key="tda03-thin-wrapper-001",
        gap_type="missing_mcp_facade",
        operation="quant_research.run_diagnostics",
    )
    assert record["profile_changed"] is False

    gov_decision = _approve_in_governance(
        env,
        record,
        decision_kind="engineering_approval",
        allowed_scope=["services/research-worker-gateway/", "services/research/adapters/"],
    )

    # Queue signed packet via local Development Bridge.
    submit_res = intake.submit_persona_tool_gap_to_bridge(
        record,
        governance_decision=gov_decision,
        repo_root=env["repo_root"],
        key_store=_KEY_STORE,
        engineering_owner="Claude2",
        engineering_reviewer="Codex2",
        now_fn=lambda: _FIXED_NOW,
    )
    assert submit_res["status"] == "queued"
    assert submit_res["queued"] is True
    assert submit_res["task_id"].startswith("PERSONA-TOOL-GAP-")
    assert submit_res["signed_bytes_sha256"]
    assert submit_res["receipt"]["routing_outcome"] == "pending_engineering_pickup"
    assert submit_res["receipt"]["profile_changed"] is False

    # Drain through the real inbox drainer + materializer with authoritative runtime env.
    from ..dev_bridge_signer import public_key_environment

    dispatch_env = {
        **authoritative_test_runtime_env(env["repo_root"]),
        "BRIDGE_SIGNING_PUBLIC_KEYS_JSON": public_key_environment(_KEY_STORE),
    }
    drain = dev_bridge_inbox.drain_task_packet_inbox(
        repo_root=str(env["repo_root"]),
        dispatch_env=dispatch_env,
    )
    assert drain["processedCount"] == 1
    assert drain["errorCount"] == 0
    drained_receipt = drain["packets"][0]
    assert drained_receipt["status"] == "processed"
    gap_receipt = drained_receipt["personaToolGapReceipt"]
    assert gap_receipt["routing_outcome"] == "admitted_engineering_task"
    assert gap_receipt["engineering_task_id"] == submit_res["task_id"]
    assert gap_receipt["request_id"] == record["request_id"]
    assert gap_receipt["tenant_id"] == "tenant-alpha"
    assert gap_receipt["persona_id"] == "persona-alpha"
    assert gap_receipt["profile_changed"] is False

    # Verify single materialized thin-wrapper task in TaskStore.
    state = json.loads((env["repo_root"] / "ai-status.json").read_text(encoding="utf-8"))
    assert len(state["tasks"]) == 1
    mat_task = state["tasks"][0]
    assert mat_task["id"] == submit_res["task_id"]
    assert mat_task["owner"] == "Claude2"
    assert mat_task["reviewer"] == "Codex2"
    assert "Thin MCP facade only" in mat_task["acceptance"][0]
    assert mat_task["dev_bridge"]["tool_capability_intake"]["request_id"] == record["request_id"]
    assert mat_task["dev_bridge"]["tool_capability_intake"]["content_digest"] == record["content_digest"]

    # Sync restricted summary to Persona owner (profile_changed stays False).
    synced = intake.sync_restricted_receipt_to_owner(env["req_owner"], gap_receipt)
    assert synced is not None
    assert synced["profile_changed"] is False
    assert submit_res["task_id"] in synced["persona_summary"]

    # Simulate FULL RESTART: construct fresh owners & CycleOwners from disk only.
    restarted_persona_owner = PersistentPersonaOwner.from_json_path(env["persona_path"])
    restarted_req_owner = PersistentToolCapabilityRequestOwner(
        build_record_store(
            backend="json",
            dsn=None,
            table_name="persona.tool_capability_requests",
            json_path=str(env["req_store_path"]),
            owner_service="persona-svc",
        ),
        restarted_persona_owner,
    )
    restarted_owners = CycleOwners(
        restarted_persona_owner,
        pool_store=None,
        tool_capability_request_owner=restarted_req_owner,
        tool_gap_receipt_reader=lambda *, tenant_id, persona_id, request_id, version: intake.read_scoped_persona_tool_gap_receipt(
            tenant_id=tenant_id,
            persona_id=persona_id,
            request_id=request_id,
            version=version,
            repo_root=env["repo_root"],
        ),
    )

    # Original requester reads back its exact scoped receipt after restart!
    alpha = restarted_persona_owner.get("persona-alpha").model_dump(mode="json")
    alpha_readback = restarted_owners.observe_tool_capability_requests(alpha)
    assert len(alpha_readback) == 1
    row = alpha_readback[0]
    assert row["request_id"] == record["request_id"]
    assert row["engineering_eligible"] is True
    assert row["target_owner"] == "research_worker_gateway_owner"
    assert row["profile_changed"] is False
    assert row["engineering_receipt"]["routing_outcome"] == "admitted_engineering_task"
    assert row["engineering_receipt"]["engineering_task_id"] == submit_res["task_id"]

    # Isolation: other persona in same tenant, different tenant, and Consultation persona see ZERO!
    beta = restarted_persona_owner.get("persona-beta").model_dump(mode="json")
    assert restarted_owners.observe_tool_capability_requests(beta) == []
    other_tenant = restarted_persona_owner.get("persona-other-tenant").model_dump(mode="json")
    assert restarted_owners.observe_tool_capability_requests(other_tenant) == []
    panel = restarted_persona_owner.get("persona-panel").model_dump(mode="json")
    assert restarted_owners.observe_tool_capability_requests(panel) == []
    # Scoped bridge reader also denies cross-persona and cross-tenant reads.
    assert intake.read_scoped_persona_tool_gap_receipt(
        tenant_id="tenant-alpha",
        persona_id="persona-beta",
        request_id=record["request_id"],
        version=1,
        repo_root=env["repo_root"],
    ) is None
    assert intake.read_scoped_persona_tool_gap_receipt(
        tenant_id="tenant-beta",
        persona_id="persona-alpha",
        request_id=record["request_id"],
        version=1,
        repo_root=env["repo_root"],
    ) is None

    # Read-only hosted acceptance probe passes against live TestClients + durable supervisor receipt.
    probe_report = verify_tool_gap_intake_readback(
        persona_get=lambda path: env["persona_client"].get(
            path,
            headers={"Authorization": f"Bearer {env['viewer_token']}", "X-Tenant-Id": "tenant-alpha"},
        ).json(),
        governance_get=lambda path: env["gov_client"].get(
            path,
            headers={"Authorization": f"Bearer {env['reviewer_token']}", "X-Tenant-Id": "tenant-alpha"},
        ).json(),
        tenant_id="tenant-alpha",
        persona_id="persona-alpha",
        request_id=record["request_id"],
        supervisor_receipt_reader=lambda tid, pid, rid, ver: intake.read_scoped_persona_tool_gap_receipt(
            tenant_id=tid,
            persona_id=pid,
            request_id=rid,
            version=ver,
            repo_root=env["repo_root"],
        ),
    )
    assert probe_report["passed"] is True, probe_report
    assert probe_report["engineering_task_id"] == submit_res["task_id"]
    assert probe_report["routing_outcome"] == "admitted_engineering_task"

    # Clean-env probe CLI (with PYTHONPATH stripped too) exits 77 cleanly.
    probe_path = Path(__file__).resolve().parents[1] / "probe_persona_tool_gap_intake.py"
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("PANTHEON_") and k != "PYTHONPATH"
    }
    proc = subprocess.run([sys.executable, str(probe_path)], env=clean_env, capture_output=True, text=True)
    assert proc.returncode == 77, proc.stderr


def test_tda05_adapter_and_underlying_oss_gap_byte_preserving_retry_and_conflict(tmp_path, monkeypatch):
    """TDA-05: new incompatible inputs fail at HTTP POST (0 stored/Governance rows), legacy incompatible
    records remain rejected downstream, valid engineering combos queue once with byte-preserving retry."""
    env = _build_service_stack(tmp_path, monkeypatch)

    def _raw_body(
        *,
        gap_type: str,
        operation: str,
        adapter_ref: str | None = None,
        oss_candidate: str | None = None,
        alternatives: list[str] | None = None,
        acceptance_cases: list[str] | None = None,
    ) -> dict[str, Any]:
        req: dict[str, Any] = {
            "capability_gap_type": gap_type,
            "research_question": "Verify cointegration stability across Taiwan semiconductor pairs",
            "requested_operation": operation,
            "capability_tags": ["econometrics", "diagnostics"],
            "why_existing_insufficient": "Adapter gap cannot be served by currently offered tools",
            "expected_input": "governed_snapshot_ref + pair_symbols + window_days",
            "expected_output": "cointegration_pvalue + owner_research_artifact_ref",
            "data_classes": ["market_ohlcv"],
            "min_data_scope": "TWSE daily bars 252d read_only",
            "read_write_behavior": "read_only",
            "budget": {"max_calls_per_run": 4, "max_latency_seconds": 30, "cost_cap_note": "bounded local compute"},
            "acceptance_cases": acceptance_cases if acceptance_cases is not None else [
                "positive: valid governed snapshot returns statsmodels cointegration receipt",
                "negative: unentitled tenant or stale snapshot fails closed",
            ],
            "alternatives": alternatives if alternatives is not None else [
                "checked OpenClaw catalog: no MCP facade exposed",
                "evaluated one-off sandbox compute: reusable across daily cycles",
            ],
            "expiry": "2026-12-20T00:00:00Z",
        }
        if adapter_ref is not None:
            req["existing_adapter_ref"] = adapter_ref
        if oss_candidate is not None:
            req["underlying_oss_candidate"] = oss_candidate
        return {
            "run_purpose": "daily_cycle",
            "session_ref": "sess-alpha-20261207",
            "run_ref": "run-alpha-20261207-01",
            "packet_id": "pkt-alpha-20261207-01",
            "case_file_id": "cf-alpha-20261207-01",
            "proposal_index": 0,
            "evidence_refs": ["casefile:cf-alpha-20261207-01", "prototype:research-proto-001"],
            "cited_case_file_item_ids": ["item-1"],
            "reason": "Need bounded engineering capability intake",
            "request": req,
        }

    # 1. All new incompatible requests are rejected at HTTP POST before persistence or Governance submission.
    for key, kwargs, expected_codes in (
        (
            "tda05-http-adapter-missing-both",
            {"gap_type": "adapter_gap", "operation": "regime.adapter_missing_both"},
            ["adapter_gap_requires_existing_adapter_or_oss_ref"],
        ),
        (
            "tda05-http-mcp-missing-both",
            {"gap_type": "missing_mcp_facade", "operation": "regime.mcp_missing_both"},
            ["missing_mcp_facade_requires_existing_oss_or_adapter_ref"],
        ),
        (
            "tda05-http-oss-no-alt",
            {
                "gap_type": "underlying_oss_gap",
                "operation": "regime.oss_no_alt",
                "alternatives": [],
                "acceptance_cases": ["positive: ok", "negative: fail"],
            },
            ["underlying_oss_gap_requires_evaluated_alternatives"],
        ),
        (
            "tda05-http-oss-one-case",
            {
                "gap_type": "underlying_oss_gap",
                "operation": "regime.oss_one_case",
                "alternatives": ["evaluated existing OSS"],
                "acceptance_cases": ["single case only"],
            },
            ["underlying_oss_gap_requires_positive_and_negative_acceptance_cases"],
        ),
        (
            "tda05-http-oss-missing-both",
            {
                "gap_type": "underlying_oss_gap",
                "operation": "regime.oss_missing_both",
                "alternatives": [],
                "acceptance_cases": ["single case only"],
            },
            [
                "underlying_oss_gap_requires_evaluated_alternatives",
                "underlying_oss_gap_requires_positive_and_negative_acceptance_cases",
            ],
        ),
    ):
        resp = env["persona_client"].post(
            "/api/personas/persona-alpha/tool-capability-requests",
            json=_raw_body(**kwargs),
            headers={
                "Authorization": f"Bearer {env['admin_token']}",
                "X-Tenant-Id": "tenant-alpha",
                "Idempotency-Key": key,
            },
        )
        assert resp.status_code == 422, (key, resp.status_code, resp.text)
        for code in expected_codes:
            assert code in resp.text, (key, code, resp.text)
    assert env["req_owner"].list_for_persona(persona_id="persona-alpha", tenant_id="tenant-alpha") == []
    assert env["gov_store"].rows == {}

    # 2. Preserve downstream rejection coverage for legacy pre-stored incompatible records.
    def _legacy_record_and_gov(req_id: str, **raw_kwargs: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        raw = _raw_body(**raw_kwargs)
        rec = {
            "request_id": req_id,
            "version": 1,
            "tenant_id": "tenant-alpha",
            "persona_id": "persona-alpha",
            "status": "approved",
            "governance_decision_id": f"toolcap-{req_id}",
            "profile_revision_at_submit": None,
            "snapshot_id": None,
            "profile_changed": False,
            **raw,
        }
        rec["content_digest"] = intake.recompute_tool_capability_content_digest(rec)
        gov = {
            "decision_id": rec["governance_decision_id"],
            "tenant_id": rec["tenant_id"],
            "persona_id": rec["persona_id"],
            "target_type": "tool_capability_request",
            "target_id": rec["request_id"],
            "target_version": "1",
            "proposal_revision": 1,
            "proposal_content_digest": rec["content_digest"],
            "decision_state": "decided",
            "decision": "approved",
            "decided_by": "gov-reviewer-1",
            "reviewer_id": "gov-reviewer-1",
            "reviewed_at": "2026-12-07T10:00:00Z",
            "expires_at": "2026-12-20T00:00:00Z",
            "grant_scope": {
                "decision_kind": "engineering_approval",
                "tenant_id": rec["tenant_id"],
                "persona_id": rec["persona_id"],
                "request_id": rec["request_id"],
                "request_version": "1",
                "content_digest": rec["content_digest"],
                "run_purpose": "daily_cycle",
                "granted_tools": [],
                "target_repo": "pantheon",
            },
        }
        return rec, gov

    for req_id, raw_kwargs, expected_errors in (
        (
            "tcr-legacy-oss-incomplete",
            {
                "gap_type": "underlying_oss_gap",
                "operation": "regime.markov_copula",
                "alternatives": [],
                "acceptance_cases": ["single case only"],
            },
            [
                "underlying_oss_gap_requires_evaluated_alternatives",
                "underlying_oss_gap_requires_positive_and_negative_acceptance_cases",
            ],
        ),
        (
            "tcr-legacy-adapter-missing-refs",
            {"gap_type": "adapter_gap", "operation": "regime.legacy_adapter"},
            ["adapter_gap_requires_existing_adapter_or_oss_ref"],
        ),
        (
            "tcr-legacy-mcp-missing-refs",
            {"gap_type": "missing_mcp_facade", "operation": "regime.legacy_mcp"},
            ["missing_mcp_facade_requires_existing_oss_or_adapter_ref"],
        ),
    ):
        legacy_rec, legacy_gov = _legacy_record_and_gov(req_id, **raw_kwargs)
        res_inc = intake.submit_persona_tool_gap_to_bridge(
            legacy_rec,
            governance_decision=legacy_gov,
            repo_root=env["repo_root"],
            key_store=_KEY_STORE,
            now_fn=lambda: _FIXED_NOW,
        )
        assert res_inc["status"] == "rejected", (req_id, res_inc)
        assert res_inc["queued"] is False
        for code in expected_errors:
            assert code in res_inc["errors"], (req_id, code, res_inc["errors"])

    # 3. Valid approved underlying_oss_gap -> signed and queued once, with byte-preserving retry & conflict guard.
    valid = _submit_via_http(
        env,
        idem_key="tda05-valid-oss-gap",
        gap_type="underlying_oss_gap",
        operation="regime.markov_copula",
        oss_candidate="statsmodels",
        adapter_ref="services/research/adapters/statsmodels_adapter.py",
    )
    gov_valid = _approve_in_governance(env, valid, decision_kind="engineering_approval")

    first = intake.submit_persona_tool_gap_to_bridge(
        valid,
        governance_decision=gov_valid,
        repo_root=env["repo_root"],
        key_store=_KEY_STORE,
        now_fn=lambda: _FIXED_NOW,
    )
    assert first["status"] == "queued"
    assert first["replayed_existing_signed_bytes"] is False

    # Retry 5 minutes later: MUST replay exact first-signed bytes (no new emittedAt / signature!).
    later_now = _FIXED_NOW + timedelta(minutes=5)
    retry = intake.submit_persona_tool_gap_to_bridge(
        valid,
        governance_decision=gov_valid,
        repo_root=env["repo_root"],
        key_store=_KEY_STORE,
        now_fn=lambda: later_now,
    )
    assert retry["status"] == "duplicate_pending"
    assert retry["duplicate"] is True
    assert retry["replayed_existing_signed_bytes"] is True
    assert retry["signed_bytes_sha256"] == first["signed_bytes_sha256"]
    assert retry["signed_packet_bytes"] == first["signed_packet_bytes"]
    assert retry["emitted_at"] == first["emitted_at"]
    assert retry["packet_digest"] == first["packet_digest"]
    assert retry["task_id"] == first["task_id"]

    # Conflicting digest on same (request_id, version): MUST fail closed without overwriting!
    conflicting = copy.deepcopy(valid)
    conflicting["content_digest"] = "f" * 64
    conflict_res = intake.submit_persona_tool_gap_to_bridge(
        conflicting,
        governance_decision=gov_valid,
        repo_root=env["repo_root"],
        key_store=_KEY_STORE,
        now_fn=lambda: later_now,
    )
    assert conflict_res["status"] == "conflict"
    assert conflict_res["queued"] is False
    assert conflict_res["receipt"]["routing_outcome"] == "conflict"
    assert conflict_res["receipt"]["reason"] == "conflicting_request_digest"

    # Original pending signed bytes remain completely untouched.
    pending_leaf = env["repo_root"] / ".orchestrator" / "assistant-dev-packets" / "pending" / f"{first['packet_id']}.json"
    assert hashlib.sha256(pending_leaf.read_bytes()).hexdigest() == first["signed_bytes_sha256"]

    # 4. All 5 valid minimal engineering combinations queue once and replay identically.
    for key, gap_type, operation, adapter_ref, oss_candidate in (
        ("tda05-valid-mcp-adapter", "missing_mcp_facade", "regime.mcp_adapter_only", "services/research/adapters/statsmodels_adapter.py", None),
        ("tda05-valid-mcp-oss", "missing_mcp_facade", "regime.mcp_oss_only", None, "statsmodels"),
        ("tda05-valid-adapter-adapter", "adapter_gap", "regime.adapter_only", "services/research/adapters/statsmodels_adapter.py", None),
        ("tda05-valid-adapter-oss", "adapter_gap", "regime.adapter_oss_only", None, "statsmodels"),
        ("tda05-valid-oss-no-refs", "underlying_oss_gap", "regime.oss_complete_no_refs", None, None),
    ):
        rec = _submit_via_http(
            env,
            idem_key=key,
            gap_type=gap_type,
            operation=operation,
            adapter_ref=adapter_ref,
            oss_candidate=oss_candidate,
        )
        gov = _approve_in_governance(env, rec, decision_kind="engineering_approval")
        q1 = intake.submit_persona_tool_gap_to_bridge(
            rec,
            governance_decision=gov,
            repo_root=env["repo_root"],
            key_store=_KEY_STORE,
            now_fn=lambda: _FIXED_NOW,
        )
        q2 = intake.submit_persona_tool_gap_to_bridge(
            rec,
            governance_decision=gov,
            repo_root=env["repo_root"],
            key_store=_KEY_STORE,
            now_fn=lambda: later_now,
        )
        assert q1["status"] == "queued", (key, q1)
        assert q2["status"] == "duplicate_pending", (key, q2)
        assert q2["signed_bytes_sha256"] == q1["signed_bytes_sha256"]
        assert q2["task_id"] == q1["task_id"]


def test_validation_failures_revision_digest_scope_expiry_tenant_provenance_and_review_independence(tmp_path, monkeypatch):
    """Every pre-admission check fails closed: digest, revision, expiry, stale, tenant, repo/scope, review independence."""
    env = _build_service_stack(tmp_path, monkeypatch)
    record = _submit_via_http(env, idem_key="val-checks-01", gap_type="adapter_gap", operation="alpha.factor_ic")
    gov = _approve_in_governance(env, record, decision_kind="engineering_approval")

    # 1. Tampered request content vs recorded content_digest.
    tampered = copy.deepcopy(record)
    tampered["reason"] = "tampered after submit"
    v_tamper = intake.validate_persona_tool_gap_intake(tampered, governance_decision=gov, now_fn=lambda: _FIXED_NOW)
    assert not v_tamper["admissible"] and "content_digest_mismatch" in v_tamper["errors"]

    # 2. Revision mismatch.
    bad_rev_gov = copy.deepcopy(gov)
    bad_rev_gov["target_version"] = "2"
    v_rev = intake.validate_persona_tool_gap_intake(record, governance_decision=bad_rev_gov, now_fn=lambda: _FIXED_NOW)
    assert not v_rev["admissible"] and "governance_revision_mismatch" in v_rev["errors"]

    # 3. Expired Governance decision.
    future_after_expiry = datetime.now(timezone.utc) + timedelta(days=30)
    v_exp = intake.validate_persona_tool_gap_intake(record, governance_decision=gov, now_fn=lambda: future_after_expiry)
    assert not v_exp["admissible"] and v_exp["routing_outcome"] == "expired"

    # 4. Superseded Governance decision -> stale.
    sup_gov = copy.deepcopy(gov)
    sup_gov["decision_state"] = "superseded"
    v_sup = intake.validate_persona_tool_gap_intake(record, governance_decision=sup_gov, now_fn=lambda: _FIXED_NOW)
    assert not v_sup["admissible"] and v_sup["routing_outcome"] == "stale"

    # 5. Tenant mismatch.
    v_tenant = intake.validate_persona_tool_gap_intake(
        record, governance_decision=gov, expected_tenant_id="tenant-beta", now_fn=lambda: _FIXED_NOW
    )
    assert not v_tenant["admissible"] and "tenant_scope_mismatch" in v_tenant["errors"]

    # 6. Disallowed target_repo and forbidden scope.
    v_repo = intake.validate_persona_tool_gap_intake(
        record, governance_decision=gov, target_repo="unknown-repo", allowed_repos=("pantheon",), now_fn=lambda: _FIXED_NOW
    )
    assert not v_repo["admissible"] and any("target_repo_not_allowed" in e for e in v_repo["errors"])
    v_scope = intake.validate_persona_tool_gap_intake(
        record, governance_decision=gov, artifact_scope=["services/capital/ledger.py"], now_fn=lambda: _FIXED_NOW
    )
    assert not v_scope["admissible"] and any("forbidden_engineering_scope_path" in e for e in v_scope["errors"])

    # 7. Same-family owner/reviewer rejected without explicit capacity exception.
    v_family = intake.validate_persona_tool_gap_intake(
        record,
        governance_decision=gov,
        engineering_owner="Antigravity2",
        engineering_reviewer="Antigravity",
        now_fn=lambda: _FIXED_NOW,
    )
    assert not v_family["admissible"] and "reviewer_must_be_different_model_family" in v_family["errors"]

    # 8. Consultation / non-daily purpose rejected.
    bad_purpose = copy.deepcopy(record)
    bad_purpose["run_purpose"] = "consultation"
    v_purpose = intake.validate_persona_tool_gap_intake(bad_purpose, governance_decision=gov, now_fn=lambda: _FIXED_NOW)
    assert not v_purpose["admissible"] and "purpose_not_allowed" in v_purpose["errors"]


def test_revocation_lifecycle_before_and_after_admission(tmp_path, monkeypatch):
    """Pre-admission revocation stops pending packet; post-admission revocation preserves shared artifacts."""
    env = _build_service_stack(tmp_path, monkeypatch)
    from ..dev_bridge_signer import public_key_environment

    dispatch_env = {
        **authoritative_test_runtime_env(env["repo_root"]),
        "BRIDGE_SIGNING_PUBLIC_KEYS_JSON": public_key_environment(_KEY_STORE),
    }

    # Case A: Pre-admission revocation stops unadmitted pending packet.
    rec_pre = _submit_via_http(env, idem_key="rev-pre-01", gap_type="missing_mcp_facade", operation="quant.pre_rev")
    gov_pre = _approve_in_governance(env, rec_pre, decision_kind="engineering_approval")
    queued_pre = intake.submit_persona_tool_gap_to_bridge(
        rec_pre, governance_decision=gov_pre, repo_root=env["repo_root"], key_store=_KEY_STORE, now_fn=lambda: _FIXED_NOW
    )
    assert queued_pre["queued"] is True

    revoked_gov_pre = _revoke_in_governance(env, rec_pre)
    stop_res = intake.submit_persona_tool_gap_to_bridge(
        rec_pre,
        governance_decision=revoked_gov_pre,
        repo_root=env["repo_root"],
        key_store=_KEY_STORE,
        now_fn=lambda: _FIXED_NOW,
    )
    assert stop_res["status"] == "revoked_before_admission"
    assert stop_res["stopped_pending"] is True
    assert stop_res["receipt"]["routing_outcome"] == "revoked"

    # Supervisor drain MUST NOT materialize the stopped revoked packet.
    drain_pre = dev_bridge_inbox.drain_task_packet_inbox(repo_root=str(env["repo_root"]), dispatch_env=dispatch_env)
    assert drain_pre["processedCount"] == 0
    assert json.loads((env["repo_root"] / "ai-status.json").read_text(encoding="utf-8"))["tasks"] == []

    # Stale retry with old approved decision copy still sees revoked_before_admission receipt!
    stale_retry = intake.submit_persona_tool_gap_to_bridge(
        rec_pre, governance_decision=gov_pre, repo_root=env["repo_root"], key_store=_KEY_STORE, now_fn=lambda: _FIXED_NOW
    )
    assert stale_retry["status"] == "revoked"
    assert stale_retry["queued"] is False

    # Case B: Post-admission revocation preserves TaskStore task & shared artifacts.
    rec_post = _submit_via_http(env, idem_key="rev-post-01", gap_type="adapter_gap", operation="quant.post_rev")
    gov_post = _approve_in_governance(env, rec_post, decision_kind="engineering_approval")
    queued_post = intake.submit_persona_tool_gap_to_bridge(
        rec_post, governance_decision=gov_post, repo_root=env["repo_root"], key_store=_KEY_STORE, now_fn=lambda: _FIXED_NOW
    )
    drain_post = dev_bridge_inbox.drain_task_packet_inbox(repo_root=str(env["repo_root"]), dispatch_env=dispatch_env)
    assert drain_post["processedCount"] == 1

    revoked_gov_post = _revoke_in_governance(env, rec_post)
    post_rev = intake.submit_persona_tool_gap_to_bridge(
        rec_post,
        governance_decision=revoked_gov_post,
        repo_root=env["repo_root"],
        key_store=_KEY_STORE,
        now_fn=lambda: _FIXED_NOW,
    )
    assert post_rev["status"] == "post_admission_revocation_recorded"
    assert post_rev["shared_artifacts_preserved"] is True
    assert post_rev["task_id"] == queued_post["task_id"]
    assert post_rev["receipt"]["routing_outcome"] == "revoked"
    assert post_rev["receipt"]["engineering_task_status"] == "stop_requested_after_admission"

    # Admitted task remains preserved in TaskStore (no silent deletion of shared artifacts).
    tasks_after = json.loads((env["repo_root"] / "ai-status.json").read_text(encoding="utf-8"))["tasks"]
    assert [t["id"] for t in tasks_after] == [queued_post["task_id"]]

    # Owner sync preserves revoked status even if a stale admitted receipt arrives later.
    intake.sync_restricted_receipt_to_owner(env["req_owner"], post_rev["receipt"])
    after_rev = env["req_owner"].get(persona_id="persona-alpha", tenant_id="tenant-alpha", request_id=rec_post["request_id"])
    assert after_rev["status"] == "revoked"
    intake.sync_restricted_receipt_to_owner(
        env["req_owner"],
        {**post_rev["receipt"], "routing_outcome": "admitted_engineering_task"},
    )
    after_stale = env["req_owner"].get(persona_id="persona-alpha", tenant_id="tenant-alpha", request_id=rec_post["request_id"])
    assert after_stale["status"] == "revoked"


def test_prior_active_task_overlap_prevents_duplicate_or_overlapping_tasks(tmp_path, monkeypatch):
    """Active TaskStore task covering the same capability contract or operation is reused (0 overlapping tasks)."""
    env = _build_service_stack(tmp_path, monkeypatch)

    # Seed an active task in ai-status.json (simulating e.g. an active P2 / tool-gap task).
    status_path = env["repo_root"] / "ai-status.json"
    status_path.write_text(
        json.dumps({
            "tasks": [
                {
                    "id": "PERSONA-TOOL-P2-A-20261201",
                    "title": "Read licensed point-in-time market data through an approved read-only MCP",
                    "status": "in_progress",
                    "owner": "Antigravity",
                    "reviewer": "Codex2",
                    "covered_operations": ["market_data.get_snapshot"],
                }
            ]
        }),
        encoding="utf-8",
    )

    record = _submit_via_http(
        env,
        idem_key="overlap-p2a-01",
        gap_type="missing_mcp_facade",
        operation="market_data.get_snapshot",
        adapter_ref="services/research/governed_market_dataset.py",
        oss_candidate="governed_market_dataset",
    )
    gov = _approve_in_governance(env, record, decision_kind="engineering_approval")

    res = intake.submit_persona_tool_gap_to_bridge(
        record,
        governance_decision=gov,
        repo_root=env["repo_root"],
        key_store=_KEY_STORE,
        now_fn=lambda: _FIXED_NOW,
    )
    assert res["status"] == "reused_existing_task"
    assert res["queued"] is False
    assert res["reused_existing_task"] is True
    assert res["task_id"] == "PERSONA-TOOL-P2-A-20261201"
    assert res["receipt"]["routing_outcome"] == "reused_existing_task"
    assert res["receipt"]["engineering_task_id"] == "PERSONA-TOOL-P2-A-20261201"

    # Zero new tasks created and zero packets queued.
    tasks = json.loads(status_path.read_text(encoding="utf-8"))["tasks"]
    assert len(tasks) == 1


def test_existing_inbox_leaf_fails_closed_on_tamper_tenant_missing_gov_and_failed_queue_state(tmp_path, monkeypatch):
    """Regression for PR #8530 finding (1): existing inbox leaf MUST NOT fail-open or leak signed_packet_bytes."""
    env = _build_service_stack(tmp_path, monkeypatch)
    record = _submit_via_http(
        env,
        idem_key="failclosed-existing-leaf-01",
        gap_type="missing_mcp_facade",
        operation="quant.existing_leaf_guard",
    )
    gov = _approve_in_governance(env, record, decision_kind="engineering_approval")

    first = intake.submit_persona_tool_gap_to_bridge(
        record,
        governance_decision=gov,
        repo_root=env["repo_root"],
        key_store=_KEY_STORE,
        now_fn=lambda: _FIXED_NOW,
    )
    assert first["status"] == "queued"
    assert first["queued"] is True

    # 1a. Tampered payload carrying the same claimed content_digest -> rejected, NO signed_packet_bytes leak!
    tampered = copy.deepcopy(record)
    tampered["reason"] = "tampered after first queue"
    res_tamper = intake.submit_persona_tool_gap_to_bridge(
        tampered,
        governance_decision=gov,
        repo_root=env["repo_root"],
        key_store=_KEY_STORE,
        now_fn=lambda: _FIXED_NOW,
    )
    assert res_tamper["status"] == "rejected"
    assert res_tamper["queued"] is False
    assert res_tamper["duplicate"] is False
    assert "content_digest_mismatch" in res_tamper["errors"]
    assert "signed_packet_bytes" not in res_tamper
    assert res_tamper["packet_id"] is None
    assert res_tamper["task_id"] is None
    assert res_tamper["receipt"]["routing_outcome"] == "rejected"

    # 1b. Mismatched expected_tenant_id or expected_persona_id -> rejected, NO signed_packet_bytes leak!
    res_tenant = intake.submit_persona_tool_gap_to_bridge(
        record,
        governance_decision=gov,
        repo_root=env["repo_root"],
        key_store=_KEY_STORE,
        expected_tenant_id="tenant-beta",
        now_fn=lambda: _FIXED_NOW,
    )
    assert res_tenant["status"] == "rejected"
    assert "tenant_scope_mismatch" in res_tenant["errors"]
    assert "signed_packet_bytes" not in res_tenant
    assert res_tenant["packet_id"] is None
    assert res_tenant["task_id"] is None

    res_persona = intake.submit_persona_tool_gap_to_bridge(
        record,
        governance_decision=gov,
        repo_root=env["repo_root"],
        key_store=_KEY_STORE,
        expected_persona_id="persona-beta",
        now_fn=lambda: _FIXED_NOW,
    )
    assert res_persona["status"] == "rejected"
    assert "persona_scope_mismatch" in res_persona["errors"]
    assert "signed_packet_bytes" not in res_persona
    assert res_persona["packet_id"] is None

    # 1c. Missing governance_decision=None -> rejected, NO signed_packet_bytes leak!
    res_no_gov = intake.submit_persona_tool_gap_to_bridge(
        record,
        governance_decision=None,
        repo_root=env["repo_root"],
        key_store=_KEY_STORE,
        now_fn=lambda: _FIXED_NOW,
    )
    assert res_no_gov["status"] == "rejected"
    assert "governance_decision_missing" in res_no_gov["errors"]
    assert "signed_packet_bytes" not in res_no_gov
    assert res_no_gov["packet_id"] is None
    assert res_no_gov["task_id"] is None
    assert res_no_gov["receipt"]["routing_outcome"] == "rejected"

    # 1d. Tampered payload claiming status='revoked' or wrong-target revoked decision MUST NOT stop the pending leaf!
    tampered_rev = copy.deepcopy(record)
    tampered_rev["reason"] = "tampered revoke attempt"
    tampered_rev["status"] = "revoked"
    res_tamper_rev = intake.submit_persona_tool_gap_to_bridge(
        tampered_rev,
        governance_decision=gov,
        repo_root=env["repo_root"],
        key_store=_KEY_STORE,
        now_fn=lambda: _FIXED_NOW,
    )
    assert res_tamper_rev["status"] == "rejected"
    assert "signed_packet_bytes" not in res_tamper_rev

    wrong_gov_rev = copy.deepcopy(gov)
    wrong_gov_rev["decision_state"] = "revoked"
    wrong_gov_rev["target_id"] = "tcr-other-request"
    res_wrong_gov = intake.submit_persona_tool_gap_to_bridge(
        record,
        governance_decision=wrong_gov_rev,
        repo_root=env["repo_root"],
        key_store=_KEY_STORE,
        now_fn=lambda: _FIXED_NOW,
    )
    assert res_wrong_gov["status"] == "rejected"
    assert "signed_packet_bytes" not in res_wrong_gov

    # Original pending leaf must still be intact in pending/.
    inbox = env["repo_root"] / ".orchestrator" / "assistant-dev-packets"
    pending_leaf = inbox / "pending" / f"{first['packet_id']}.json"
    assert pending_leaf.is_file()

    # 1e. queue_state == 'failed' WITHOUT revokedBeforeAdmission MUST NOT report pending_engineering_pickup!
    failed_dir = inbox / "failed"
    failed_dir.mkdir(parents=True, exist_ok=True)
    failed_leaf = failed_dir / f"{first['packet_id']}.json"
    pending_leaf.replace(failed_leaf)

    res_failed = intake.submit_persona_tool_gap_to_bridge(
        record,
        governance_decision=gov,
        repo_root=env["repo_root"],
        key_store=_KEY_STORE,
        now_fn=lambda: _FIXED_NOW,
    )
    assert res_failed["status"] == "duplicate_failed"
    assert res_failed["queued"] is False
    assert res_failed["receipt"]["routing_outcome"] == "rejected"
    assert res_failed["receipt"]["routing_outcome"] != "pending_engineering_pickup"
    assert res_failed["receipt"]["engineering_task_status"] == "failed"

    # Post-restart scoped readback of a bare failed leaf also reports rejected/failed, not pending!
    readback_failed = intake.read_scoped_persona_tool_gap_receipt(
        tenant_id="tenant-alpha",
        persona_id="persona-alpha",
        request_id=record["request_id"],
        version=1,
        repo_root=env["repo_root"],
    )
    assert readback_failed is not None
    assert readback_failed["routing_outcome"] == "rejected"
    assert readback_failed["engineering_task_status"] == "failed"


def test_expired_and_stale_pending_leaves_persist_exact_lifecycle_across_restart(tmp_path, monkeypatch):
    """Regression for PR #8530 finding (2): expired/stale pending leaves persist 'expired'/'stale' (never 'revoked') on disk."""
    env = _build_service_stack(tmp_path, monkeypatch)
    from ..dev_bridge_signer import public_key_environment

    dispatch_env = {
        **authoritative_test_runtime_env(env["repo_root"]),
        "BRIDGE_SIGNING_PUBLIC_KEYS_JSON": public_key_environment(_KEY_STORE),
    }
    inbox = env["repo_root"] / ".orchestrator" / "assistant-dev-packets"

    # Case A: Expired pending leaf.
    rec_exp = _submit_via_http(env, idem_key="exp-persist-01", gap_type="missing_mcp_facade", operation="quant.exp_persist")
    gov_exp = _approve_in_governance(env, rec_exp, decision_kind="engineering_approval")
    q_exp = intake.submit_persona_tool_gap_to_bridge(
        rec_exp, governance_decision=gov_exp, repo_root=env["repo_root"], key_store=_KEY_STORE, now_fn=lambda: _FIXED_NOW
    )
    assert q_exp["queued"] is True

    future_after_expiry = datetime.now(timezone.utc) + timedelta(days=30)
    exp_res = intake.submit_persona_tool_gap_to_bridge(
        rec_exp,
        governance_decision=gov_exp,
        repo_root=env["repo_root"],
        key_store=_KEY_STORE,
        now_fn=lambda: future_after_expiry,
    )
    assert exp_res["status"] == "expired"
    assert exp_res["stopped_pending"] is True
    assert exp_res["receipt"]["routing_outcome"] == "expired"
    assert exp_res["receipt"]["engineering_task_status"] == "expired_before_admission"

    # Verify disk receipt does NOT write routing_outcome='revoked' or revokedBeforeAdmission=True!
    exp_disk = json.loads((inbox / "receipts" / f"{q_exp['packet_id']}.json").read_text(encoding="utf-8"))
    assert exp_disk["stoppedBeforeAdmission"] is True
    assert exp_disk["stoppedOutcome"] == "expired"
    assert exp_disk.get("revokedBeforeAdmission") is not True
    assert exp_disk["personaToolGapReceipt"]["routing_outcome"] == "expired"

    # Post-restart readback returns 'expired', NOT 'revoked'!
    exp_readback = intake.read_scoped_persona_tool_gap_receipt(
        tenant_id="tenant-alpha",
        persona_id="persona-alpha",
        request_id=rec_exp["request_id"],
        version=1,
        repo_root=env["repo_root"],
    )
    assert exp_readback is not None
    assert exp_readback["routing_outcome"] == "expired"
    assert exp_readback["engineering_task_status"] == "expired_before_admission"

    # Subsequent retry with old approved decision copy still returns 'expired', NOT 'revoked'!
    exp_retry = intake.submit_persona_tool_gap_to_bridge(
        rec_exp, governance_decision=gov_exp, repo_root=env["repo_root"], key_store=_KEY_STORE, now_fn=lambda: _FIXED_NOW
    )
    assert exp_retry["status"] == "expired"
    assert exp_retry["receipt"]["routing_outcome"] == "expired"

    # Case B: Superseded (stale) pending leaf.
    rec_stale = _submit_via_http(env, idem_key="stale-persist-01", gap_type="adapter_gap", operation="quant.stale_persist")
    gov_stale = _approve_in_governance(env, rec_stale, decision_kind="engineering_approval")
    q_stale = intake.submit_persona_tool_gap_to_bridge(
        rec_stale, governance_decision=gov_stale, repo_root=env["repo_root"], key_store=_KEY_STORE, now_fn=lambda: _FIXED_NOW
    )
    assert q_stale["queued"] is True

    sup_gov = copy.deepcopy(gov_stale)
    sup_gov["decision_state"] = "superseded"
    stale_res = intake.submit_persona_tool_gap_to_bridge(
        rec_stale,
        governance_decision=sup_gov,
        repo_root=env["repo_root"],
        key_store=_KEY_STORE,
        now_fn=lambda: _FIXED_NOW,
    )
    assert stale_res["status"] == "stale"
    assert stale_res["stopped_pending"] is True
    assert stale_res["receipt"]["routing_outcome"] == "stale"
    assert stale_res["receipt"]["engineering_task_status"] == "stale_before_admission"

    stale_disk = json.loads((inbox / "receipts" / f"{q_stale['packet_id']}.json").read_text(encoding="utf-8"))
    assert stale_disk["stoppedBeforeAdmission"] is True
    assert stale_disk["stoppedOutcome"] == "stale"
    assert stale_disk.get("revokedBeforeAdmission") is not True
    assert stale_disk["personaToolGapReceipt"]["routing_outcome"] == "stale"

    stale_readback = intake.read_scoped_persona_tool_gap_receipt(
        tenant_id="tenant-alpha",
        persona_id="persona-alpha",
        request_id=rec_stale["request_id"],
        version=1,
        repo_root=env["repo_root"],
    )
    assert stale_readback is not None
    assert stale_readback["routing_outcome"] == "stale"
    assert stale_readback["engineering_task_status"] == "stale_before_admission"

    stale_retry = intake.submit_persona_tool_gap_to_bridge(
        rec_stale, governance_decision=gov_stale, repo_root=env["repo_root"], key_store=_KEY_STORE, now_fn=lambda: _FIXED_NOW
    )
    assert stale_retry["status"] == "stale"
    assert stale_retry["receipt"]["routing_outcome"] == "stale"

    # Supervisor drain MUST materialize 0 tasks for stopped expired/stale packets.
    drain = dev_bridge_inbox.drain_task_packet_inbox(repo_root=str(env["repo_root"]), dispatch_env=dispatch_env)
    assert drain["processedCount"] == 0
    assert json.loads((env["repo_root"] / "ai-status.json").read_text(encoding="utf-8"))["tasks"] == []


def test_forbidden_engineering_scope_blocks_all_repo_control_auth_bff_execution_paths(tmp_path, monkeypatch):
    """Regression for PR #8530 finding (3): every real governance/permissions/auth/BFF/RuntimeBinding/execution path is blocked."""
    forbidden_paths = (
        "services/control-plane/governance/",
        "services/control-plane/governance/approvals.py",
        "services/control-plane/permissions/",
        "services/control-plane/permissions/rbac.py",
        "services/control-plane/bff/",
        "services/control-plane/bff/main.py",
        "services/control-plane/internal/",
        "services/control_plane/internal/",
        "services/bff/",
        "services/bff/main.py",
        "services/runtime-manager/",
        "services/runtime-manager/bindings.py",
        "services/runtime_manager/",
        "services/dev-paper-principal-issuer/",
        "services/runtime_auth.py",
        "services/runtime_auth_inbound.py",
        "services/service_token_file.py",
        "services/external_egress.py",
        "services/trade_journey/",
        "services/promotion/",
        "services/paper_fleet_reconciler/",
        "services/reconciliation-drift/",
        "services/deployment/",
        "services/loop-control/",
        "lean/",
        "lean/Algorithm.Python/pantheon_algo/main.py",
        "deploy/",
        "env/",
        # Parent-directory and glob wildcard bypasses MUST also fail closed.
        "services/",
        "services/control-plane/",
        "services/control_plane/",
        "services/*",
        "services/governance*",
    )
    digest = "a" * 64
    base_scope = {
        "decision_kind": "engineering_approval",
        "tenant_id": "t1",
        "persona_id": "p1",
        "request_id": "tcr-1",
        "request_version": "1",
        "content_digest": digest,
        "run_purpose": "daily_cycle",
        "target_repo": "pantheon",
    }
    subject = {
        "capability_gap_type": "missing_mcp_facade",
        "request_id": "tcr-1",
        "persona_id": "p1",
        "content_digest": digest,
    }
    for bad_path in forbidden_paths:
        assert approval_targets.is_forbidden_engineering_scope_path(bad_path) is True, bad_path
        errs = approval_targets.grant_scope_errors(
            {**base_scope, "allowed_scope": [bad_path]},
            subject=subject,
        )
        assert any("forbidden or invalid path" in e for e in errs), (bad_path, errs)

    # Verify legitimate research / adapter / source / gap-evidence scopes remain allowed
    # while persona_tool_broker.py, scripts/ai_status.py, human-ops-status.sh, deploy scripts,
    # ai-task-archive/, services/persona/, and docker-compose.yml are strictly blocked.
    for extra_blocked in (
        "scripts/ai_status.py",
        "scripts/human-ops-status.sh",
        "scripts/deploy_nonprod_vm.sh",
        "ai-task-archive/",
        "ai-task-archive/tasks/T1.json",
        "services/persona/",
        "services/persona/write_owner.py",
        "services/openclaw-gateway-adapter/persona_tool_broker.py",
        "persona_tool_broker.py",
        "docker-compose.yml",
        "docs/operations/example-ops-doc.md",
    ):
        assert approval_targets.is_forbidden_engineering_scope_path(extra_blocked) is True, extra_blocked
        assert intake.is_forbidden_engineering_scope_path(extra_blocked) is True, extra_blocked

    allowed_paths = (
        "services/research-worker-gateway/",
        "services/research/adapters/statsmodels_adapter.py",
        "services/source_ingestion/",
        "docs/deployment/evidence/PERSONA-TOOL-GAP-TEST-V1/evidence.json",
    )
    for good_path in allowed_paths:
        assert approval_targets.is_forbidden_engineering_scope_path(good_path) is False, good_path
        assert intake.is_forbidden_engineering_scope_path(good_path) is False, good_path

    # Also prove end-to-end rejection in validate_persona_tool_gap_intake for one of the newly blocked paths.
    env = _build_service_stack(tmp_path, monkeypatch)
    rec = _submit_via_http(env, idem_key="scope-block-e2e-01", gap_type="missing_mcp_facade", operation="quant.scope_e2e")
    gov = _approve_in_governance(env, rec, decision_kind="engineering_approval")
    v_bad = intake.validate_persona_tool_gap_intake(
        rec,
        governance_decision=gov,
        artifact_scope=["services/control-plane/governance/approvals.py"],
        now_fn=lambda: _FIXED_NOW,
    )
    assert not v_bad["admissible"]
    assert any("forbidden_engineering_scope_path" in e for e in v_bad["errors"])


def test_r3_deva_allowed_scope_upper_bound_processing_revoke_race_real_overlap_and_no_services_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R3/R2 DEV-A fixes: approved allowed_scope is immutable upper bound; processing/ revocation race closed;
    real active-task overlap matches title/brief/artifacts; zero services.* imports so supervisor venv drains cleanly."""
    import subprocess
    import sys

    env = _build_service_stack(tmp_path, monkeypatch)

    # 1. Approved allowed_scope is an immutable upper bound: narrowing passes, widening/replacing fails closed!
    rec_scope = _submit_via_http(
        env,
        idem_key="r3-scope-upper-1",
        gap_type="missing_mcp_facade",
        operation="order_book_imbalance_mcp",
    )
    gov_scope = _approve_in_governance(
        env,
        rec_scope,
        decision_kind="engineering_approval",
        allowed_scope=["services/research-worker-gateway/"],
    )
    narrow_ok = intake.validate_persona_tool_gap_intake(
        rec_scope,
        governance_decision=gov_scope,
        artifact_scope=["services/research-worker-gateway/order_book_mcp.py"],
        now_fn=lambda: _FIXED_NOW,
    )
    assert narrow_ok["admissible"] is True, narrow_ok

    widen_bad = intake.validate_persona_tool_gap_intake(
        rec_scope,
        governance_decision=gov_scope,
        artifact_scope=["services/research/adapters/statsmodels_adapter.py"],
        now_fn=lambda: _FIXED_NOW,
    )
    assert widen_bad["admissible"] is False
    assert any("artifact_scope_exceeds_approved_allowed_scope" in e for e in widen_bad["errors"])

    # 2. Close processing/ revocation race: a packet already moved into processing/ MUST be stopped
    #    and MUST NOT be admitted to TaskStore when drain runs afterwards.
    rec_race = _submit_via_http(
        env,
        idem_key="r3-proc-race-1",
        gap_type="missing_mcp_facade",
        operation="capital_flows_mcp_wrapper",
    )
    gov_race = _approve_in_governance(
        env,
        rec_race,
        decision_kind="engineering_approval",
        allowed_scope=["services/research-worker-gateway/"],
    )
    queued = intake.submit_persona_tool_gap_to_bridge(
        rec_race,
        governance_decision=gov_race,
        repo_root=env["repo_root"],
        key_store=_KEY_STORE,
        engineering_owner="Claude2",
        engineering_reviewer="Codex2",
        now_fn=lambda: _FIXED_NOW,
    )
    assert queued["queued"] is True
    inbox = dev_bridge_inbox._inbox_root(str(env["repo_root"]))
    safe_name = f"{dev_bridge_inbox._safe_packet_id(queued['packet_id'])}.json"
    pending_leaf = inbox / "pending" / safe_name
    processing_leaf = inbox / "processing" / safe_name
    processing_leaf.parent.mkdir(parents=True, exist_ok=True)
    pending_leaf.replace(processing_leaf)
    assert processing_leaf.is_file()

    rev_out = intake.reconcile_persona_tool_gap_revocation(
        rec_race,
        repo_root=env["repo_root"],
        key_store=_KEY_STORE,
        reason="revoked_while_in_processing",
        now_fn=lambda: _FIXED_NOW,
    )
    assert rev_out["status"] == "revoked_before_admission"
    assert rev_out["stopped_pending"] is True
    assert not processing_leaf.exists()
    assert (inbox / "failed" / safe_name).is_file()

    drain_after = dev_bridge_inbox.drain_task_packet_inbox(repo_root=str(env["repo_root"]))
    assert drain_after["processedCount"] == 0
    status_after = json.loads((env["repo_root"] / "ai-status.json").read_text(encoding="utf-8"))
    assert all(t.get("id") != queued["task_id"] for t in status_after.get("tasks", []))

    # 2b. Even if a drainer already claimed processing/ (fence held), writing a stop tombstone prevents admission!
    rec_race2 = _submit_via_http(
        env,
        idem_key="r3-proc-race-2",
        gap_type="missing_mcp_facade",
        operation="broker_branch_flow_mcp_wrapper",
    )
    gov_race2 = _approve_in_governance(
        env,
        rec_race2,
        decision_kind="engineering_approval",
        allowed_scope=["services/research-worker-gateway/"],
    )
    queued2 = intake.submit_persona_tool_gap_to_bridge(
        rec_race2,
        governance_decision=gov_race2,
        repo_root=env["repo_root"],
        key_store=_KEY_STORE,
        engineering_owner="Claude2",
        engineering_reviewer="Codex2",
        now_fn=lambda: _FIXED_NOW,
    )
    safe_name2 = f"{dev_bridge_inbox._safe_packet_id(queued2['packet_id'])}.json"
    proc_leaf2 = inbox / "processing" / safe_name2
    (inbox / "pending" / safe_name2).replace(proc_leaf2)
    fence = dev_bridge_inbox._try_acquire_processing_fence(inbox, proc_leaf2)
    assert fence is not None
    try:
        rev_inflight = intake.reconcile_persona_tool_gap_revocation(
            rec_race2,
            repo_root=env["repo_root"],
            key_store=_KEY_STORE,
            reason="revoked_with_live_fence",
            now_fn=lambda: _FIXED_NOW,
        )
        assert rev_inflight["status"] == "revoked_before_admission"
        assert (inbox / "receipts" / safe_name2).is_file()
    finally:
        dev_bridge_inbox._release_processing_fence(fence)
    # Now drain runs -> sees stoppedBeforeAdmission tombstone BEFORE dispatch and moves leaf to failed/ with 0 admissions!
    drain_after2 = dev_bridge_inbox.drain_task_packet_inbox(repo_root=str(env["repo_root"]))
    assert (inbox / "failed" / safe_name2).is_file()
    status_after2 = json.loads((env["repo_root"] / "ai-status.json").read_text(encoding="utf-8"))
    assert all(t.get("id") != queued2["task_id"] for t in status_after2.get("tasks", []))

    # 3. Real active-task overlap check matches real TaskStore fields (title/brief/artifacts, NO synthetic covered_operations).
    status_path = env["repo_root"] / "ai-status.json"
    st_data = json.loads(status_path.read_text(encoding="utf-8"))
    st_data.setdefault("tasks", []).append({
        "id": "REAL-ACTIVE-TASK-001",
        "title": "Expose twse_order_flow_microstructure MCP facade",
        "brief": "Thin wrapper over services/research/adapters/order_flow_adapter.py",
        "status": "in_progress",
        "owner": "Claude2",
        "reviewer": "Antigravity",
        "artifacts": ["services/research/adapters/order_flow_adapter.py"],
    })
    status_path.write_text(json.dumps(st_data, indent=2), encoding="utf-8")

    rec_overlap = _submit_via_http(
        env,
        idem_key="r3-real-overlap-1",
        gap_type="missing_mcp_facade",
        operation="twse_order_flow_microstructure",
        adapter_ref="services/research/adapters/order_flow_adapter.py",
    )
    gov_overlap = _approve_in_governance(
        env,
        rec_overlap,
        decision_kind="engineering_approval",
        allowed_scope=["services/research-worker-gateway/"],
    )
    overlap_res = intake.submit_persona_tool_gap_to_bridge(
        rec_overlap,
        governance_decision=gov_overlap,
        repo_root=env["repo_root"],
        key_store=_KEY_STORE,
        engineering_owner="Claude2",
        engineering_reviewer="Codex2",
        now_fn=lambda: _FIXED_NOW,
    )
    assert overlap_res["status"] == "reused_existing_task"
    assert overlap_res["task_id"] == "REAL-ACTIVE-TASK-001"
    assert overlap_res["queued"] is False

    # 4. Verify zero services.* imports in persona_tool_gap_intake.py and isolated supervisor-venv import succeeds!
    intake_source = Path(intake.__file__).read_text(encoding="utf-8")
    assert "from services." not in intake_source
    assert "import services." not in intake_source
    orch_dir = str(Path(intake.__file__).resolve().parents[1])
    # Use interpreter's portable stdlib (-I -S skips editable .pth hooks that expose `services`)
    # plus site-packages from current interpreter without repo root on sys.path (matches live supervisor venv).
    site_paths = [p for p in sys.path if "site-packages" in p or "dist-packages" in p]
    isolated_script = (
        "import sys\n"
        f"sys.path = [{orch_dir!r}] + list(sys.path) + {site_paths!r}\n"
        "from development_bridge import persona_tool_gap_intake as m\n"
        "assert 'services' not in sys.modules\n"
        "try:\n"
        "    import services\n"
        "except ModuleNotFoundError:\n"
        "    pass\n"
        "else:\n"
        "    raise AssertionError('services must not be importable in isolated supervisor venv')\n"
        "assert m.is_forbidden_engineering_scope_path('scripts/ai_status.py') is True\n"
        "print('SUPERVISOR_ISOLATED_OK')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-S", "-c", isolated_script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0 and "SUPERVISOR_ISOLATED_OK" in proc.stdout, (proc.stdout, proc.stderr)


def test_r4_deva_inbox_real_pruning_caps_and_pending_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """AC3 (R4 DEV-A): prune_persona_tool_gap_inbox enforces real age+count caps on processed/failed/receipts
    while preserving pending/processing and non-tool-gap files; pending cap fails closed."""
    env = _build_service_stack(tmp_path, monkeypatch)
    inbox = dev_bridge_inbox._inbox_root(str(env["repo_root"]))
    for sub in ("pending", "processing", "processed", "failed", "receipts"):
        (inbox / sub).mkdir(parents=True, exist_ok=True)

    # Seed old (>90d) and recent tool-gap files plus unrelated non-tool-gap files.
    old_ts = (_FIXED_NOW - timedelta(days=95)).timestamp()
    recent_ts = (_FIXED_NOW - timedelta(days=2)).timestamp()

    # Non-tool-gap files MUST NEVER be touched by tool-gap pruning.
    unrelated_proc = inbox / "processed" / "devpkt-unrelated-001.json"
    unrelated_proc.write_text(json.dumps({"packetId": "devpkt-unrelated-001"}), encoding="utf-8")
    os.utime(unrelated_proc, (old_ts, old_ts))

    unrelated_rcpt = inbox / "receipts" / "devpkt-unrelated-001.json"
    unrelated_rcpt.write_text(json.dumps({"packetId": "devpkt-unrelated-001"}), encoding="utf-8")
    os.utime(unrelated_rcpt, (old_ts, old_ts))

    # Active pending & processing tool-gap packets MUST NEVER be pruned.
    pending_pkt = inbox / "pending" / "persona-tool-gap-active-p1.json"
    pending_pkt.write_text(json.dumps({"packetId": "persona-tool-gap-active-p1", "personaToolGap": {"request_id": "tcr-p1"}}), encoding="utf-8")
    os.utime(pending_pkt, (old_ts, old_ts))

    proc_active = inbox / "processing" / "persona-tool-gap-active-p2.json"
    proc_active.write_text(json.dumps({"packetId": "persona-tool-gap-active-p2", "personaToolGap": {"request_id": "tcr-p2"}}), encoding="utf-8")
    os.utime(proc_active, (old_ts, old_ts))

    # 1 expired + 3 recent terminal tool-gap packets across processed/ & failed/ (cap=2 -> 2 pruned!).
    p_old = inbox / "processed" / "persona-tool-gap-old-1.json"
    p_old.write_text(json.dumps({"packetId": "persona-tool-gap-old-1", "personaToolGap": {"request_id": "tcr-old"}}), encoding="utf-8")
    os.utime(p_old, (old_ts, old_ts))

    for idx in range(3):
        f = (inbox / ("processed" if idx < 2 else "failed")) / f"persona-tool-gap-recent-{idx}.json"
        f.write_text(json.dumps({"packetId": f"persona-tool-gap-recent-{idx}", "personaToolGap": {"request_id": f"tcr-r{idx}"}}), encoding="utf-8")
        ts = recent_ts + idx * 10
        os.utime(f, (ts, ts))

    # 1 expired + 3 recent standalone tool-gap receipts (cap=2 -> 2 pruned!).
    r_old = inbox / "receipts" / "persona-tool-gap-rcpt-old-1.json"
    r_old.write_text(json.dumps({"packetId": "persona-tool-gap-rcpt-old-1", "personaToolGapReceipt": {"request_id": "tcr-old"}}), encoding="utf-8")
    os.utime(r_old, (old_ts, old_ts))

    for idx in range(3):
        rf = inbox / "receipts" / f"persona-tool-gap-rcpt-recent-{idx}.json"
        rf.write_text(json.dumps({"packetId": f"persona-tool-gap-rcpt-recent-{idx}", "personaToolGapReceipt": {"request_id": f"tcr-r{idx}"}}), encoding="utf-8")
        ts = recent_ts + idx * 10
        os.utime(rf, (ts, ts))

    stats = intake.prune_persona_tool_gap_inbox(
        repo_root=env["repo_root"],
        now_fn=lambda: _FIXED_NOW,
        max_retained_terminal=2,
        max_retained_receipts=2,
        retention_days=90,
    )
    assert stats["pruned_terminal_packets"] == 2
    assert stats["pruned_receipts"] == 2
    assert stats["remaining_terminal_packets"] == 2
    assert stats["remaining_receipts"] == 2
    assert not p_old.exists()
    assert not (inbox / "processed" / "persona-tool-gap-recent-0.json").exists()
    assert (inbox / "processed" / "persona-tool-gap-recent-1.json").exists()
    assert (inbox / "failed" / "persona-tool-gap-recent-2.json").exists()
    assert not r_old.exists()
    assert not (inbox / "receipts" / "persona-tool-gap-rcpt-recent-0.json").exists()
    assert (inbox / "receipts" / "persona-tool-gap-rcpt-recent-1.json").exists()
    assert (inbox / "receipts" / "persona-tool-gap-rcpt-recent-2.json").exists()
    # Unrelated & active files untouched!
    assert unrelated_proc.exists()
    assert unrelated_rcpt.exists()
    assert pending_pkt.exists()
    assert proc_active.exists()

    # Pending cap enforcement fails closed with status='inbox_cap_reached'.
    rec = _submit_via_http(env, idem_key="r4-cap-01", gap_type="missing_mcp_facade", operation="quant.cap_test")
    gov = _approve_in_governance(env, rec, decision_kind="engineering_approval")
    capped = intake.submit_persona_tool_gap_to_bridge(
        rec,
        governance_decision=gov,
        repo_root=env["repo_root"],
        key_store=_KEY_STORE,
        now_fn=lambda: _FIXED_NOW,
        max_pending_packets=1,  # pending_pkt already occupies 1 slot!
    )
    assert capped["status"] == "inbox_cap_reached"
    assert capped["queued"] is False
    assert capped["prune_stats"]["pending_packets"] == 1

