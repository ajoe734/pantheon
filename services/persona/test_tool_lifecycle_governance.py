"""Service-bound HTTP E2E tests for PERSONA-TOOL-P3-C-20261201.

Exercises REAL FastAPI services (Persona write owner + Governance service), REAL
sync_and_verify_persona_tool_profile under agent_registry_lock, REAL SQLite-backed
PersonaToolBroker, REAL P3-B tool experience & Harness validation, and the strictly
read-only CLI acceptance probe.
"""
from __future__ import annotations

import copy
import json
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from fastapi.testclient import TestClient

from integrations.openclaw.persona_agent_sync import (
    merge_agent_governance_metadata,
    PERSONA_AGENT_TOOL_PROFILE,
    PERSONA_CAPABILITY_SNAPSHOT_TOOL,
    PERSONA_MEMORY_RECALL_TOOL,
    PERSONA_MENTAL_MODEL_READ_TOOL,
    PERSONA_PROPOSAL_TOOL,
    PERSONA_RESEARCH_CHILD_TOOL_PROFILE,
    sync_and_verify_persona_tool_profile,
)
from services.control_plane.persona.persona_policy_resolver import (
    evaluate_participant_action_capability,
)
from services.foundation.reliable_delivery import AtomicJsonRecordStore
from services.governance import main as gov_main
from services.governance.approval_authority import ApprovalEvidence
from services.persona.harness import HarnessSurface, PersistentHarnessOwner
from services.persona.tool_capability_requests import PersistentToolCapabilityRequestOwner
from services.persona.tool_experience import evaluate_tool_experience_decisions, project_relevant_tool_experiences
from services.persona.tool_lifecycle_governance import (
    PersistentToolLifecycleOwner,
    compare_tool_versions_for_replacement,
    probe_p3c_tool_lifecycle,
    run_replacement_canary_comparison,
    select_approved_fallback_tool,
    validate_deprioritise_harness_preference,
)
from services.persona.tool_profile_revisions import PersistentToolProfileRevisionOwner
from services.persona.tool_usage_measurements import (
    TOOL_MEASUREMENTS_METADATA_KEY,
    PersistentToolMeasurementOwner,
    _prune_bounded_measurement_state,
    validate_and_normalize_replay_receipt,
)
from services.persona.write_owner import (
    CreatePersonaRequest,
    PersistentCapabilitySnapshotOwner,
    PersistentPersonaOwner,
    UpsertCapabilitySnapshotRequest,
    create_app,
)
from services.runtime_auth_inbound import encode_jwt_hs256

_ADAPTER_DIR = str(Path(__file__).resolve().parents[1] / "openclaw-gateway-adapter")
if _ADAPTER_DIR not in sys.path:
    sys.path.insert(0, _ADAPTER_DIR)
from persona_tool_broker import (  # noqa: E402
    BrokerConfig,
    MARKET_DATA_MCP_SERVER_ID,
    MARKET_DATA_SCHEMA_DIGEST,
    PersonaToolBroker,
    PRICING_ANALYTICS_MCP_SERVER_ID,
    PRICING_ANALYTICS_SCHEMA_DIGEST,
    RESEARCH_BACKTEST_SCHEMA_DIGEST,
)


JWT_SECRET = "test-p3c-jwt-secret-0123456789abcdef"


def _t0() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


class _InMemoryGovernanceCommandStore:
    """In-memory command store matching PostgresApprovalStore.execute_command for real Governance FastAPI."""

    def __init__(self) -> None:
        self._decisions: dict[str, Any] = {}
        self._idempotency: dict[tuple[str, str, str], dict[str, Any]] = {}

    def get(self, decision_id: str) -> Any:
        return self._decisions.get(decision_id)

    def list_all(self, **kwargs: Any) -> list[Any]:
        tenant = kwargs.get("tenant_id")
        rows = list(self._decisions.values())
        if tenant:
            rows = [r for r in rows if r.tenant_id == tenant]
        return rows

    def find_by_target(self, target_type: str, target_id: str) -> list[Any]:
        return [
            d
            for d in self._decisions.values()
            if str(getattr(d.target_type, "value", d.target_type)) == str(target_type)
            and d.target_id == target_id
        ]

    def execute_command(self, *, command: dict[str, Any], mutate: Any, audit_store: Any = None) -> dict[str, Any]:
        from services.governance.pg_store import ApprovalCommandConflict

        idem = (command["tenant_id"], command["decision_id"], command["idempotency_key"])
        if idem in self._idempotency:
            return copy.deepcopy(self._idempotency[idem])
        current = copy.deepcopy(self._decisions.get(command["decision_id"]))
        expected_v = int(command["expected_version"])
        actual_v = int(getattr(current, "version", 0) or 0) if current is not None else 0
        if expected_v != actual_v:
            raise ApprovalCommandConflict(f"expected_version={expected_v} != actual={actual_v}")
        updated = mutate(current)
        updated.version = actual_v + 1
        updated.event_id = f"evt-{updated.decision_id}-v{updated.version}"
        self._decisions[updated.decision_id] = copy.deepcopy(updated)
        result = updated.to_dict()
        self._idempotency[idem] = copy.deepcopy(result)
        return result


def _mint_jwt(*, sub: str, roles: list[str], tenant_id: str = "tenant-alpha", token_kind: str = "operator") -> str:
    now_ts = int(datetime.now(timezone.utc).timestamp())
    return encode_jwt_hs256(
        {
            "sub": sub,
            "roles": roles,
            "tenant_id": tenant_id,
            "token_kind": token_kind,
            "iss": "pantheon-test-iss",
            "aud": "pantheon-test-aud",
            "iat": now_ts - 10,
            "exp": now_ts + 3600,
        },
        secret=JWT_SECRET,
    )


def _baseline_harness_surface(allowed_tools: list[str] | None = None) -> dict[str, Any]:
    return {
        "identity_inputs": ["market_regime", "pool_mandate"],
        "guardrails": {
            "forbidden_solo_actions": ["live_order"],
            "allowed_tools": allowed_tools if allowed_tools is not None else list(PERSONA_AGENT_TOOL_PROFILE["allow"]),
        },
        "consult_policy": [{"action": "widen_universe", "required_roles": ["risk_owner"]}],
        "tool_guidance": {"persona_memory_recall": "Recall own memory before proposing."},
        "skills": [],
        "workflow": {
            "cadence_seconds": 3600,
            "steps": ["observe", "orient", "decide", "act", "learn"],
        },
        "cycle_thresholds": {"minimum_evidence_count": 1, "minimum_confidence": 0.6},
        "memory_retrieval_policy": {
            "scopes": ["own_private", "institutional"],
            "max_items": 8,
            "minimum_confidence": 0.5,
        },
    }


def _make_gateway_cli_runner(agents_state: list[dict[str, Any]]):
    def _runner(args: list[str]) -> subprocess.CompletedProcess[str]:
        if args[:4] == ["openclaw", "config", "get", "agents.list"]:
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps(agents_state), stderr="")
        if args[:4] == ["openclaw", "config", "set", "agents.list"]:
            parsed = json.loads(args[4])
            agents_state.clear()
            agents_state.extend(parsed)
            return subprocess.CompletedProcess(args, 0, stdout="ok", stderr="")
        if args[:3] == ["openclaw", "agents", "list"]:
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps(agents_state), stderr="")
        if args[:3] == ["openclaw", "agents", "add"]:
            aid = args[3]
            if not any(a.get("id") == aid for a in agents_state):
                agents_state.append({"id": aid, "workspace": f"/tmp/ws-{aid}"})
            return subprocess.CompletedProcess(args, 0, stdout="ok", stderr="")
        return subprocess.CompletedProcess(args, 0, stdout="{}", stderr="")

    return _runner


def _build_stack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, clock: list[datetime] | None = None) -> dict[str, Any]:
    monkeypatch.setenv("PANTHEON_OPENCLAW_GOVERNANCE_METADATA_PATH", str(tmp_path / "pantheon-agent-governance-metadata.json"))
    monkeypatch.setenv("PERSONA_AUTH_MODE", "strict")
    monkeypatch.setenv("PERSONA_JWT_SECRET", JWT_SECRET)
    monkeypatch.setenv("PERSONA_JWT_ISSUER", "pantheon-test-iss")
    monkeypatch.setenv("PERSONA_JWT_AUDIENCE", "pantheon-test-aud")
    monkeypatch.setenv("GOVERNANCE_AUTH_MODE", "strict")
    monkeypatch.setenv("GOVERNANCE_JWT_SECRET", JWT_SECRET)
    monkeypatch.setenv("GOVERNANCE_JWT_ISSUER", "pantheon-test-iss")
    monkeypatch.setenv("GOVERNANCE_JWT_AUDIENCE", "pantheon-test-aud")
    monkeypatch.setenv("PANTHEON_GOVERNANCE_JWT_SECRET", JWT_SECRET)
    monkeypatch.setenv("PANTHEON_GOVERNANCE_JWT_ISSUER", "pantheon-test-iss")
    monkeypatch.setenv("PANTHEON_GOVERNANCE_JWT_AUDIENCE", "pantheon-test-aud")
    monkeypatch.setenv("PANTHEON_RUNTIME_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_RUNTIME_JWT_SECRET", JWT_SECRET)
    monkeypatch.setenv("PANTHEON_RUNTIME_JWT_ISSUER", "pantheon-test-iss")
    monkeypatch.setenv("PANTHEON_RUNTIME_JWT_AUDIENCE", "pantheon-test-aud")
    monkeypatch.setenv("PANTHEON_OPENCLAW_AGENT_REGISTRY_LOCK", str(tmp_path / "agent-registry.lock"))
    monkeypatch.setenv("PANTHEON_PERSONA_TOOL_GRANTS_KILL_SWITCH", "false")
    monkeypatch.setenv("PANTHEON_TOOL_PROFILE_GRANT_APPLY_ENABLED", "true")
    monkeypatch.setenv("PANTHEON_TOOL_LIFECYCLE_APPLY_ENABLED", "true")
    monkeypatch.setenv("PANTHEON_MARKET_DATA_MCP_ENABLED", "true")
    monkeypatch.setenv("PANTHEON_RESEARCH_PRICING_MCP_ENABLED", "true")
    monkeypatch.setenv("PANTHEON_RESEARCH_BACKTEST_MCP_ENABLED", "true")
    monkeypatch.setenv("OPENCLAW_AGENT_REGISTRY_LOCK_PATH", str(tmp_path / "agent-registry.lock"))

    now_box = clock if clock is not None else [_t0()]
    gov_store = _InMemoryGovernanceCommandStore()
    monkeypatch.setattr(gov_main, "store", gov_store)
    monkeypatch.setattr(gov_main, "audit_store", None)
    gov_client = TestClient(gov_main.app)

    persona_owner = PersistentPersonaOwner(AtomicJsonRecordStore(tmp_path / "personas.json"))
    cap_owner = PersistentCapabilitySnapshotOwner(AtomicJsonRecordStore(tmp_path / "snapshots.json"))
    harness_owner = PersistentHarnessOwner(persona_owner)
    measurement_owner = PersistentToolMeasurementOwner(persona_owner)

    def _gov_proposer(payload: dict[str, Any]) -> dict[str, Any]:
        did = str(payload["decision_id"])
        tok = _mint_jwt(
            sub=str(payload["owner_user_id"]),
            roles=["approval_proposer", "operator"],
            tenant_id=str(payload["tenant_id"]),
        )
        headers = {"Authorization": f"Bearer {tok}", "Idempotency-Key": did}
        get_r = gov_client.get(f"/api/governance/approvals/{did}", headers=headers)
        if get_r.status_code == 200:
            return get_r.json()
        resp = gov_client.post("/api/governance/approvals", json=payload, headers=headers)
        assert resp.status_code in (200, 201), resp.text
        return resp.json()

    def _gov_reader(decision_id: str) -> ApprovalEvidence:
        dec = gov_store.get(decision_id)
        if dec is None:
            from services.governance.approval_authority import ApprovalInvalid
            raise ApprovalInvalid(f"decision {decision_id} not found")
        tok = _mint_jwt(sub="persona-svc-reader", roles=["approval_reader", "viewer"], tenant_id=dec.tenant_id)
        resp = gov_client.get(
            f"/api/governance/approvals/{decision_id}",
            headers={"Authorization": f"Bearer {tok}"},
        )
        if resp.status_code != 200:
            from services.governance.approval_authority import ApprovalInvalid
            raise ApprovalInvalid(f"Governance returned {resp.status_code}")
        return ApprovalEvidence.model_validate(resp.json())

    agents_state: list[dict[str, Any]] = []
    cli_runner = _make_gateway_cli_runner(agents_state)
    soul_writes: list[tuple[str, str]] = []

    def _gateway_syncer(
        persona_dict: dict[str, Any],
        *,
        tool_profile: dict[str, Any],
        expected_revision: str,
        tenant_id: str,
        tool_grants: dict[str, Any],
        must_exclude_tools: list[str] | None = None,
    ) -> dict[str, Any]:
        return sync_and_verify_persona_tool_profile(
            persona_dict,
            tool_profile=tool_profile,
            expected_revision=expected_revision,
            tenant_id=tenant_id,
            tool_grants=tool_grants,
            must_exclude_tools=must_exclude_tools,
            runner=cli_runner,
            soul_writer=lambda ws, soul: soul_writes.append((ws, soul)),
        )

    req_owner = PersistentToolCapabilityRequestOwner(
        AtomicJsonRecordStore(tmp_path / "requests.json"),
        persona_owner,
        capability_owner=cap_owner,
        governance_sender=_gov_proposer,
    )
    profile_owner = PersistentToolProfileRevisionOwner(
        persona_owner,
        capability_owner=cap_owner,
        request_owner=req_owner,
        governance_reader=_gov_reader,
        gateway_syncer=_gateway_syncer,
        now=lambda: now_box[0],
    )

    reconciler_holder: dict[str, Any] = {"fn": None}

    def _broker_reconciler(**kwargs: Any) -> dict[str, Any]:
        if reconciler_holder["fn"] is not None:
            return reconciler_holder["fn"](**kwargs)
        return {"reconciled": False}

    lifecycle_owner = PersistentToolLifecycleOwner(
        persona_owner,
        profile_owner=profile_owner,
        request_owner=req_owner,
        measurement_owner=measurement_owner,
        harness_owner=harness_owner,
        broker_reconciler=_broker_reconciler,
        now=lambda: now_box[0],
    )
    app = create_app(
        owner=persona_owner,
        capability_owner=cap_owner,
        harness_owner=harness_owner,
        tool_capability_request_owner=req_owner,
        tool_profile_revision_owner=profile_owner,
        tool_measurement_owner=measurement_owner,
        tool_lifecycle_owner=lifecycle_owner,
    )
    persona_client = TestClient(app)

    def _seed_persona(persona_id: str, tenant_id: str = "tenant-alpha", lifecycle_state: str = "paper_owner") -> dict[str, Any]:
        is_consult = lifecycle_state == "consultable"
        persona_owner.create(
            CreatePersonaRequest(
                actor_id="admin-seed",
                persona_id=persona_id,
                name=f"Persona {persona_id}",
                mandate="Governed quantitative research",
                lifecycle_state="draft",
                tenant_id=tenant_id,
                status="active",
                consult_policy_id="consult-panel.non-trading" if is_consult else None,
                metadata={"persona_class": "consult_panel", "trading": False, "consultable": True} if is_consult else {},
            )
        )
        if not is_consult:
            raw = persona_owner._records.get(persona_id)
            assert raw is not None
            persona_owner._records.compare_and_set(persona_id, raw, {**raw, "lifecycle_state": "paper_owner"})
            harness_owner.initialize(persona_id, HarnessSurface.model_validate(_baseline_harness_surface()), "admin-seed")
            cap_owner.upsert(
                UpsertCapabilitySnapshotRequest(
                    actor_id="admin-seed",
                    snapshot_id=f"snap-{persona_id}-r1",
                    persona_id=persona_id,
                    capabilities=["research_note"],
                    effective_tools=list(PERSONA_AGENT_TOOL_PROFILE["allow"]),
                    effective_workflows=["persona_daily_cycle"],
                    generated_at=(now_box[0] - timedelta(minutes=5)).isoformat().replace("+00:00", "Z"),
                    source_refs=["tool_profile_revision:r1"],
                    metadata={
                        "tenant_id": tenant_id,
                        "scope": "daily_cycle",
                        "profile_revision": f"ptp-{persona_id}-r1",
                    },
                )
            )
        return persona_owner.get(persona_id).model_dump(mode="json")

    def _make_tcr_body(*, persona_id: str, tenant_id: str, tool_name: str, tool_version: str, dcs: list[str], idem_suffix: str) -> dict[str, Any]:
        snap = cap_owner.get_for_persona(persona_id, "daily_cycle").model_dump(mode="json")
        snap_id = snap["snapshot_id"]
        return {
            "run_purpose": "daily_cycle",
            "session_ref": f"agent:{persona_id}:openresponses-user:sess-{idem_suffix}",
            "run_ref": f"ptr-run-{idem_suffix}",
            "packet_id": f"pkt-{idem_suffix}",
            "case_file_id": f"cf-{idem_suffix}",
            "proposal_index": 0,
            "snapshot_id": snap_id,
            "evidence_refs": [f"hyp:{persona_id}:{tool_name}:{idem_suffix}", f"capability_snapshot:{snap_id}"],
            "cited_case_file_item_ids": [f"facts:pool_shortfall:{persona_id}"],
            "reason": f"Need governed research capability {tool_name} v{tool_version}.",
            "request": {
                "capability_gap_type": "existing_tool_permission",
                "research_question": f"Execute governed research step with {tool_name}.",
                "requested_operation": f"Enable {tool_name} v{tool_version}",
                "capability_tags": [tool_name, "read_only"],
                "why_existing_insufficient": f"Baseline profile lacks {tool_name}.",
                "expected_input": "bounded structured research input",
                "expected_output": "verified owner receipt and artifact ref",
                "expected_artifact": "research_evidence_ref",
                "data_classes": dcs,
                "min_data_scope": f"{tenant_id} read-only daily research",
                "read_write_behavior": "read_only",
                "budget": {
                    "max_calls_per_run": 5,
                    "max_latency_seconds": 30,
                    "cost_cap_note": "bounded read-only research",
                },
                "acceptance_cases": [f"Verify {tool_name} v{tool_version} readback on fixed dataset."],
                "snapshot_id": snap_id,
            },
        }

    def _grant_tool_e2e(
        *,
        persona_id: str,
        tenant_id: str,
        tool_name: str,
        tool_version: str,
        schema_digest: str,
        server_id: str,
        data_classes: list[str] | None = None,
        decision_kind: str = "tool_use_grant",
        extra_grant_scope: dict[str, Any] | None = None,
        idem_suffix: str = "1",
        connector_review_ref: str | None = None,
    ) -> dict[str, Any]:
        admin_tok = _mint_jwt(sub="persona-admin-1", roles=["persona.admin"], tenant_id=tenant_id)
        approver_tok = _mint_jwt(sub="gov-approver-1", roles=["risk_owner", "governance_committee"], tenant_id=tenant_id)
        prof_before = persona_client.get(
            f"/api/personas/{persona_id}/tool-profile",
            headers={"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": tenant_id},
        ).json()
        base_rev = prof_before["active_revision"]
        dcs = data_classes or ["market_daily", "governed_research"]

        req_resp = persona_client.post(
            f"/api/personas/{persona_id}/tool-capability-requests",
            headers={
                "Authorization": f"Bearer {admin_tok}",
                "X-Tenant-Id": tenant_id,
                "Idempotency-Key": f"idem-req-{persona_id}-{tool_name}-{idem_suffix}",
            },
            json=_make_tcr_body(
                persona_id=persona_id,
                tenant_id=tenant_id,
                tool_name=tool_name,
                tool_version=tool_version,
                dcs=dcs,
                idem_suffix=idem_suffix,
            ),
        )
        assert req_resp.status_code in (200, 201), req_resp.text
        req_data = req_resp.json()
        req_id = req_data["request_id"]
        dec_id = req_data["governance_decision_id"]

        grant_scope: dict[str, Any] = {
            "decision_kind": decision_kind,
            "tenant_id": tenant_id,
            "persona_id": persona_id,
            "request_id": req_id,
            "request_version": str(req_data["version"]),
            "content_digest": req_data["content_digest"],
            "run_purpose": "daily_cycle",
            "granted_tools": [tool_name],
            "tool_version": tool_version,
            "schema_digest": schema_digest,
            "server_id": server_id,
            "data_classes": dcs,
            "read_write_behavior": "read_only",
            **(extra_grant_scope or {}),
        }
        if connector_review_ref:
            grant_scope["connector_review_ref"] = connector_review_ref

        dec_cur = gov_store.get(dec_id)
        exp_iso = (now_box[0] + timedelta(hours=24)).isoformat().replace("+00:00", "Z")
        dec_resp = gov_client.post(
            f"/api/governance/approvals/{dec_id}/decide",
            headers={
                "Authorization": f"Bearer {approver_tok}",
                "Idempotency-Key": f"idem-dec-{dec_id}",
            },
            json={
                "expected_version": dec_cur.version,
                "actor_id": "gov-approver-1",
                "actor_role": "risk_owner",
                "outcome": "approved",
                "rationale": f"Approved {decision_kind} for {tool_name} v{tool_version}",
                "expires_at": exp_iso,
                "grant_scope": grant_scope,
            },
        )
        assert dec_resp.status_code == 200, dec_resp.text

        if decision_kind == "tool_use_grant":
            now_box[0] = now_box[0] + timedelta(seconds=1)
            ap = persona_client.post(
                f"/api/personas/{persona_id}/tool-profile/apply",
                headers={
                    "Authorization": f"Bearer {admin_tok}",
                    "X-Tenant-Id": tenant_id,
                    "Idempotency-Key": f"idem-apply-{dec_id}",
                },
                json={"request_id": req_id, "decision_id": dec_id, "expected_base_revision": base_rev},
            )
            assert ap.status_code in (200, 201), ap.text
            rev_id = ap.json()["revision_id"]
            sy = persona_client.post(
                f"/api/personas/{persona_id}/tool-profile/sync",
                headers={"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": tenant_id},
                json={"revision_id": rev_id, "decision_id": dec_id},
            )
            assert sy.status_code == 200, sy.text
            return {
                "request_id": req_id,
                "decision_id": dec_id,
                "revision_id": rev_id,
                "snapshot_id": sy.json()["snapshot_id"],
                "base_revision": base_rev,
            }
        return {
            "request_id": req_id,
            "decision_id": dec_id,
            "base_revision": base_rev,
        }

    def _make_broker(
        *,
        db_path: Path,
        market_data_get: Any = None,
        pricing_analytics_get: Any = None,
    ) -> PersonaToolBroker:
        def _cap_get(persona_id: str, *, tenant_id: str, run_purpose: str, snapshot_id: str | None = None) -> dict[str, Any]:
            tok = _mint_jwt(sub="broker-cap-reader", roles=["viewer"], tenant_id=tenant_id)
            q = f"?run_purpose={run_purpose}" + (f"&snapshot_id={snapshot_id}" if snapshot_id else "")
            resp = persona_client.get(
                f"/api/personas/{persona_id}/action-capability{q}",
                headers={"Authorization": f"Bearer {tok}", "X-Tenant-Id": tenant_id},
            )
            assert resp.status_code == 200, resp.text
            return resp.json()

        def _agent_lookup(agent_id: str) -> dict[str, Any] | None:
            for item in agents_state:
                if item.get("id") == agent_id:
                    merged, _drift = merge_agent_governance_metadata(item)
                    return merged
            return None

        return PersonaToolBroker(
            BrokerConfig(
                enabled=True,
                token="broker-secret-p3c",
                state_path=str(db_path),
                market_data_connector_enabled=True,
                quantlib_pricing_connector_enabled=True,
                research_backtest_connector_enabled=True,
            ),
            agent_lookup=_agent_lookup,
            memory_get=lambda *a, **kw: {"items": []},
            capability_get=_cap_get,
            market_data_get=market_data_get,
            pricing_analytics_call=pricing_analytics_get,
        )

    return {
        "app": app,
        "gov_app": gov_main.app,
        "gov_store": gov_store,
        "gov_client": gov_client,
        "persona_client": persona_client,
        "persona_owner": persona_owner,
        "cap_owner": cap_owner,
        "harness_owner": harness_owner,
        "measurement_owner": measurement_owner,
        "profile_owner": profile_owner,
        "lifecycle_owner": lifecycle_owner,
        "agents_state": agents_state,
        "now_box": now_box,
        "reconciler_holder": reconciler_holder,
        "seed_persona": _seed_persona,
        "make_tcr_body": _make_tcr_body,
        "grant_tool_e2e": _grant_tool_e2e,
        "make_broker": _make_broker,
    }


def test_p3c_retain_deprioritise_consecutive_ooda_selection_and_zero_grant_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify retain & deprioritise across 2 consecutive OODA rounds with zero grant mutation,
    Harness preference permission-amplification rejection, single-failure risk-clue guard,
    stale-revision 409 conflict, and idempotent replay."""
    stack = _build_stack(tmp_path, monkeypatch)
    stack["seed_persona"]("persona-p3c-1", "tenant-alpha")
    admin_tok = _mint_jwt(sub="persona-admin-1", roles=["persona.admin"], tenant_id="tenant-alpha")
    reader_tok = _mint_jwt(sub="independent-auditor", roles=["viewer"], tenant_id="tenant-alpha")

    # Grant TWO authorized tools: market_data_get_snapshot (Tool A) and pricing_run_analytics (Tool B).
    g_a = stack["grant_tool_e2e"](
        persona_id="persona-p3c-1",
        tenant_id="tenant-alpha",
        tool_name="market_data_get_snapshot",
        tool_version="1.0.0",
        schema_digest=MARKET_DATA_SCHEMA_DIGEST,
        server_id=MARKET_DATA_MCP_SERVER_ID,
        idem_suffix="a1",
    )
    g_b = stack["grant_tool_e2e"](
        persona_id="persona-p3c-1",
        tenant_id="tenant-alpha",
        tool_name="pricing_run_analytics",
        tool_version="1.0.0",
        schema_digest=PRICING_ANALYTICS_SCHEMA_DIGEST,
        server_id=PRICING_ANALYTICS_MCP_SERVER_ID,
        idem_suffix="b1",
    )
    active_rev = g_b["revision_id"]
    gov_decisions_before = len(stack["gov_store"].list_all(tenant_id="tenant-alpha"))

    # 1. Stale expected_profile_revision -> 409 conflict (must re-read current profile first).
    stale_resp = stack["persona_client"].post(
        "/api/personas/persona-p3c-1/tool-lifecycle/recommendations",
        headers={
            "Authorization": f"Bearer {admin_tok}",
            "X-Tenant-Id": "tenant-alpha",
            "Idempotency-Key": "idem-stale-1",
        },
        json={
            "action": "retain",
            "current_capability": "market_data_get_snapshot",
            "current_version": "1.0.0",
            "scope": {"tenant_id": "tenant-alpha", "persona_id": "persona-p3c-1", "run_purpose": "daily_cycle"},
            "evidence_refs": ["persona_memory:mem-retain-1", "work_ref:wk-1"],
            "alternatives": ["pricing_run_analytics"],
            "affected_workflows": ["persona_daily_cycle"],
            "expected_effect": "Retain tool A for baseline OHLCV pulls",
            "expected_profile_revision": g_a["revision_id"],  # Stale!
        },
    )
    assert stale_resp.status_code == 409
    assert stale_resp.json()["detail"]["reason"] == "stale_profile_revision"

    # 2. Single failure for disable/revoke produces risk_clue_only (cannot auto-disable!).
    clue_resp = stack["persona_client"].post(
        "/api/personas/persona-p3c-1/tool-lifecycle/recommendations",
        headers={
            "Authorization": f"Bearer {admin_tok}",
            "X-Tenant-Id": "tenant-alpha",
            "Idempotency-Key": "idem-single-fail-1",
        },
        json={
            "action": "disable",
            "current_capability": "market_data_get_snapshot",
            "current_version": "1.0.0",
            "scope": {"tenant_id": "tenant-alpha", "persona_id": "persona-p3c-1", "run_purpose": "daily_cycle"},
            "evidence_refs": ["work_ref:single-failure-1"],
            "alternatives": ["pricing_run_analytics"],
            "affected_workflows": ["persona_daily_cycle"],
            "expected_effect": "Flag single timeout as readable risk clue",
            "expected_profile_revision": active_rev,
            "observed_work_count": 1,
        },
    )
    assert clue_resp.status_code == 201
    clue_body = clue_resp.json()
    assert clue_body["status"] == "risk_clue_recorded"
    assert clue_body["risk_clue_only"] is True
    # Attempting non-emergency execution on a single-failure risk clue fails closed (422).
    exec_clue = stack["persona_client"].post(
        f"/api/personas/persona-p3c-1/tool-lifecycle/recommendations/{clue_body['recommendation_id']}/execute",
        headers={"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha"},
        json={"decision_id": g_a["decision_id"]},
    )
    assert exec_clue.status_code == 422
    assert exec_clue.json()["detail"]["reason"] == "single_failure_risk_clue_only"

    # 3. Round 1 RETAIN on Tool A (citing success + failure refs) + idempotent replay!
    retain_payload = {
        "action": "retain",
        "current_capability": "market_data_get_snapshot",
        "current_version": "1.0.0",
        "scope": {"tenant_id": "tenant-alpha", "persona_id": "persona-p3c-1", "run_purpose": "daily_cycle"},
        "evidence_refs": ["persona_memory:mem-ok-1", "persona_memory:mem-fail-1"],
        "alternatives": ["pricing_run_analytics"],
        "affected_workflows": ["persona_daily_cycle"],
        "expected_effect": "Retain market_data_get_snapshot for Round 1 research with existing budget",
        "expected_profile_revision": active_rev,
        "observed_work_count": 4,
    }
    r1 = stack["persona_client"].post(
        "/api/personas/persona-p3c-1/tool-lifecycle/recommendations",
        headers={"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha", "Idempotency-Key": "idem-retain-1"},
        json=retain_payload,
    )
    assert r1.status_code == 201
    assert r1.json()["status"] == "retained"
    assert r1.json()["grant_mutated"] is False
    # Exact replay returns 200 idempotent_replay=True without duplicating!
    r1_replay = stack["persona_client"].post(
        "/api/personas/persona-p3c-1/tool-lifecycle/recommendations",
        headers={"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha", "Idempotency-Key": "idem-retain-1"},
        json=retain_payload,
    )
    assert r1_replay.status_code == 200
    assert r1_replay.json()["idempotent_replay"] is True
    assert r1_replay.json()["recommendation_id"] == r1.json()["recommendation_id"]

    # 4. Round 2 DE-PRIORITISE Tool A in favor of authorized Tool B; permission amplification via preference MUST fail!
    amp_resp = stack["persona_client"].post(
        "/api/personas/persona-p3c-1/tool-lifecycle/recommendations",
        headers={"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha", "Idempotency-Key": "idem-amp-1"},
        json={
            "action": "de-prioritise",
            "current_capability": "market_data_get_snapshot",
            "current_version": "1.0.0",
            "scope": {"tenant_id": "tenant-alpha", "persona_id": "persona-p3c-1", "run_purpose": "daily_cycle"},
            "evidence_refs": ["persona_memory:mem-ok-1", "persona_memory:mem-slow-2"],
            "alternatives": ["research_run_backtest"],  # NOT granted! Must fail closed!
            "affected_workflows": ["persona_daily_cycle"],
            "expected_effect": "Attempt permission amplification via deprioritise preference",
            "expected_profile_revision": active_rev,
        },
    )
    assert amp_resp.status_code == 422
    assert amp_resp.json()["detail"]["reason"] == "permission_amplification_forbidden"

    depr_resp = stack["persona_client"].post(
        "/api/personas/persona-p3c-1/tool-lifecycle/recommendations",
        headers={"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha", "Idempotency-Key": "idem-depr-1"},
        json={
            "action": "de-prioritise",
            "current_capability": "market_data_get_snapshot",
            "current_version": "1.0.0",
            "scope": {"tenant_id": "tenant-alpha", "persona_id": "persona-p3c-1", "run_purpose": "daily_cycle"},
            "evidence_refs": ["persona_memory:mem-ok-1", "persona_memory:mem-slow-2"],
            "alternatives": ["pricing_run_analytics"],
            "affected_workflows": ["persona_daily_cycle"],
            "expected_effect": "Prefer authorized pricing_run_analytics in Round 2 OODA without changing grants",
            "expected_profile_revision": active_rev,
            "observed_work_count": 3,
        },
    )
    assert depr_resp.status_code == 201
    assert depr_resp.json()["action"] == "deprioritise"
    assert depr_resp.json()["status"] == "deprioritised"
    assert depr_resp.json()["grant_mutated"] is False

    # Validate Harness preference stays inside allowed_tools with zero permission amplification.
    pref_ok = validate_deprioritise_harness_preference(
        allowed_tools=[*PERSONA_AGENT_TOOL_PROFILE["allow"], "market_data_get_snapshot", "pricing_run_analytics"],
        preferred_tools=["pricing_run_analytics"],
        deprioritised_tools=["market_data_get_snapshot"],
    )
    assert pref_ok["valid"] is True and pref_ok["grant_mutated"] is False

    # Governance decision log confirms ZERO grant mutation from retain/deprioritise!
    assert len(stack["gov_store"].list_all(tenant_id="tenant-alpha")) == gov_decisions_before
    prof_after = stack["persona_client"].get(
        "/api/personas/persona-p3c-1/tool-profile",
        headers={"Authorization": f"Bearer {reader_tok}", "X-Tenant-Id": "tenant-alpha"},
    ).json()
    assert prof_after["active_revision"] == active_rev
    assert set(prof_after["active_grants"].keys()) == {"market_data_get_snapshot", "pricing_run_analytics"}

    # 5. Two consecutive OODA rounds: Round 1 executes Tool A (retained); Round 2 reads P3-B experience + latest
    #    effective capability snapshot, switches to authorized Tool B, saves new evidence, and independent consumer reads back!
    executed_tools: list[str] = []

    def _md_exec(**kwargs: Any) -> dict[str, Any]:
        executed_tools.append("market_data_get_snapshot")
        return {
            "tenant_id": kwargs["tenant_id"],
            "entitlement": {"tenant_id": kwargs["tenant_id"], "licensed_scopes": ["market_daily"]},
            "snapshot_id": "gmd-r1-snap-0001",
            "source_id": "twse_bars",
            "dataset_version": "2026-12-07",
            "as_of": kwargs["as_of"],
            "records": [{"instrument": "2330.TW", "trade_date": "2026-12-01", "close": 1020.0, "available_time": "2026-12-01T06:00:00Z"}],
            "artifact_id": "art-ooda-r1",
        }

    def _pricing_exec(**kwargs: Any) -> dict[str, Any]:
        executed_tools.append("pricing_run_analytics")
        return {
            "status": "completed",
            "worker": "quantlib",
            "real_backend": True,
            "stub": False,
            "artifact_state": "draft",
            "deployment_stage": "none",
            "governance": {"direct_live_influence": False},
            "tenant_id": kwargs["tenant_id"],
            "artifact_id": "art-ooda-r2-ql",
            "result_digest": "sha256:" + ("a" * 64),
            "receipt_ref": "rcpt-ooda-r2-ql",
            "metrics": {"npv": 101.25},
        }

    broker = stack["make_broker"](
        db_path=tmp_path / "ooda-broker.sqlite",
        market_data_get=_md_exec,
        pricing_analytics_get=_pricing_exec,
    )
    cap_snap = stack["persona_client"].get(
        "/api/personas/persona-p3c-1/action-capability?run_purpose=daily_cycle",
        headers={"Authorization": f"Bearer {reader_tok}", "X-Tenant-Id": "tenant-alpha"},
    ).json()

    # Round 1 OODA executes Tool A.
    s1 = "agent:persona-p3c-1:openresponses-user:ooda-r1"
    broker.register_run("persona-p3c-1", "daily_cycle", s1, tenant_id="tenant-alpha", snapshot_id=cap_snap["snapshot_id"])
    md_params = {
        "instruments": ["2330.TW"],
        "purpose": "daily_cycle_research",
        "frequency": "1d",
        "start_date": "2026-11-01",
        "end_date": "2026-12-01",
        "as_of": "2026-12-01T08:00:00Z",
    }
    assert broker.handle(
        authorization="Bearer broker-secret-p3c",
        authorize_only=True,
        body={"tool": "market_data_get_snapshot", "agent_id": "persona-p3c-1", "session_key": s1, "run_id": "run-r1", "tool_call_id": "tc-r1", "params": md_params},
    ).status_code == 200
    assert broker.handle(
        authorization="Bearer broker-secret-p3c",
        authorize_only=False,
        body={"tool": "market_data_get_snapshot", "agent_id": "persona-p3c-1", "session_key": s1, "run_id": "run-r1", "tool_call_id": "tc-r1", "params": md_params},
    ).status_code == 200

    # Round 2 OODA reads P3-B tool experience + latest capability snapshot, cites experience ref, executes Tool B!
    projected = project_relevant_tool_experiences(
        [
            {
                "memory_id": "mem-exp-deprioritise-1",
                "persona_id": "persona-p3c-1",
                "tenant_id": "tenant-alpha",
                "relevance_scope": "persona_private",
                "source_event_type": "harness_experience",
                "write_authority": "persona-svc",
                "content": {
                    "structured_payload": {
                        "experience_kind": "tool_usage_experience",
                        "tool_experience": {
                            "schema_version": "persona_tool_experience.v1",
                            "tenant_id": "tenant-alpha",
                            "persona_id": "persona-p3c-1",
                            "hypothesis_class": "yield_curve_pricing",
                            "tool_id": "market_data_get_snapshot",
                            "tool_version": "1.0.0",
                            "profile_revision": active_rev,
                            "work_count": 3,
                            "outcome": "degraded",
                            "recommendation": "deprioritise_use_pricing_run_analytics",
                            "summary": "Deprioritise market_data_get_snapshot; prefer authorized pricing_run_analytics.",
                            "source_refs": ["work_ref:wk-1", "work_ref:wk-2"],
                            "eligible_for_preference_promotion": True,
                        },
                    }
                },
            }
        ],
        persona_id="persona-p3c-1",
        tenant_id="tenant-alpha",
        capability_snapshot=cap_snap,
    )
    assert len(projected) == 1
    assert projected[0]["reread_capability_snapshot_required"] is False

    s2 = "agent:persona-p3c-1:openresponses-user:ooda-r2"
    reg2 = broker.register_run("persona-p3c-1", "daily_cycle", s2, tenant_id="tenant-alpha", snapshot_id=cap_snap["snapshot_id"])
    pricing_params = {
        "worker": "quantlib",
        "purpose": "yield_curve_bond_pricing",
        "dataset_id": "ds-fixed-20261201",
        "source_dataset_refs": ["tw_price_daily:2026-12-01"],
        "valuation_date": "2026-12-01",
        "option_specs": [{"instrument_id": "OPT-1", "strike": 100.0}],
        "bond_specs": [{"instrument_id": "BOND-1", "face_value": 100.0, "coupon_rate": 0.04}],
    }
    assert broker.handle(
        authorization="Bearer broker-secret-p3c",
        authorize_only=True,
        body={"tool": "pricing_run_analytics", "agent_id": "persona-p3c-1", "session_key": s2, "run_id": "run-r2", "tool_call_id": "tc-r2", "params": pricing_params},
    ).status_code == 200
    r2_call = broker.handle(
        authorization="Bearer broker-secret-p3c",
        authorize_only=False,
        body={"tool": "pricing_run_analytics", "agent_id": "persona-p3c-1", "session_key": s2, "run_id": "run-r2", "tool_call_id": "tc-r2", "params": pricing_params},
    )
    assert r2_call.status_code == 200
    assert executed_tools == ["market_data_get_snapshot", "pricing_run_analytics"]

    from types import SimpleNamespace

    dispositions = evaluate_tool_experience_decisions(
        projected,
        SimpleNamespace(
            proposals=[
                SimpleNamespace(
                    evidence_refs=["persona_memory:mem-exp-deprioritise-1"],
                    case_file_item_ids=[],
                    reason="Selected pricing_run_analytics per persona_memory:mem-exp-deprioritise-1",
                    parameters={"tool_experience_ref": "persona_memory:mem-exp-deprioritise-1"},
                )
            ]
        ),
        {"calls": [{"tool": "pricing_run_analytics", "outcome": "ok"}]},
    )
    assert dispositions[0]["disposition"] == "adopted"
    assert dispositions[0]["snapshot_drift_respected"] is True

    # Independent consumer reads back by revision_id and verifies broker execution record!
    indep_recs = stack["persona_client"].get(
        f"/api/personas/persona-p3c-1/tool-lifecycle/recommendations?revision_id={active_rev}",
        headers={"Authorization": f"Bearer {reader_tok}", "X-Tenant-Id": "tenant-alpha"},
    ).json()
    assert indep_recs["count"] >= 2
    assert broker.run_record(reg2["run_ref"])["calls"][0]["tool"] == "pricing_run_analytics"


def test_p3c_revoke_five_contexts_quarantine_sla_separate_service_rollback_and_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify genuine Governance revoke across old/new/cached/queued/child contexts + pre-delivery quarantine,
    SLA breach alerting, separate service rollbacks (Harness, Profile, Broker restart, rollback flag),
    preserved historical evidence, and recovery ONLY via a new Governance decision."""
    now_box = [_t0()]
    stack = _build_stack(tmp_path, monkeypatch, clock=now_box)
    stack["seed_persona"]("persona-rev-1", "tenant-alpha")
    admin_tok = _mint_jwt(sub="persona-admin-1", roles=["persona.admin"], tenant_id="tenant-alpha")
    approver_tok = _mint_jwt(sub="gov-approver-1", roles=["risk_owner", "governance_committee"], tenant_id="tenant-alpha")
    reader_tok = _mint_jwt(sub="independent-auditor", roles=["viewer"], tenant_id="tenant-alpha")

    # 1. Grant market_data_get_snapshot (r2) and provision an approved research_child agent.
    g1 = stack["grant_tool_e2e"](
        persona_id="persona-rev-1",
        tenant_id="tenant-alpha",
        tool_name="market_data_get_snapshot",
        tool_version="1.0.0",
        schema_digest=MARKET_DATA_SCHEMA_DIGEST,
        server_id=MARKET_DATA_MCP_SERVER_ID,
        idem_suffix="rev1",
    )
    child_id = "persona-rev-1-research-child"
    stack["agents_state"].append(
        {
            "id": child_id,
            "tenant_id": "tenant-alpha",
            "profile_scope": "research_child",
            "profile_revision": "research-child-v1",
            "tools": copy.deepcopy(PERSONA_RESEARCH_CHILD_TOOL_PROFILE),
            "pantheon_tool_grants": {},
        }
    )

    in_flight_revoke_triggered = {"done": False}
    md_calls = {"n": 0}

    def _md_exec(**kwargs: Any) -> dict[str, Any]:
        md_calls["n"] += 1
        if md_calls["n"] == 2 and not in_flight_revoke_triggered["done"]:
            in_flight_revoke_triggered["done"] = True
            # Genuine Governance revoke lands WHILE this upstream call is in-flight!
            dec_cur = stack["gov_store"].get(g1["decision_id"])
            rev_gov = stack["gov_client"].post(
                f"/api/governance/approvals/{g1['decision_id']}/revoke",
                headers={"Authorization": f"Bearer {approver_tok}", "Idempotency-Key": "idem-gov-revoke-1"},
                json={"expected_version": dec_cur.version, "actor_id": "gov-approver-1", "actor_role": "risk_owner"},
            )
            assert rev_gov.status_code == 200, rev_gov.text
        return {
            "tenant_id": kwargs["tenant_id"],
            "entitlement": {"tenant_id": kwargs["tenant_id"], "licensed_scopes": ["market_daily"]},
            "snapshot_id": f"gmd-rev-snap-000{md_calls['n']}",
            "source_id": "twse_bars",
            "dataset_version": "2026-12-07",
            "as_of": kwargs["as_of"],
            "records": [{"instrument": "2330.TW", "trade_date": "2026-12-01", "close": 999.0, "available_time": "2026-12-01T06:00:00Z"}],
            "artifact_id": f"art-rev-{md_calls['n']}",
            "receipt_ref": f"rcpt-rev-{md_calls['n']}",
            "cost": {"amount": 0.08, "currency": "USD", "billing_kind": "owner_metered", "source": "source_owner"},
        }

    db_path = tmp_path / "rev-broker.sqlite"
    broker = stack["make_broker"](db_path=db_path, market_data_get=_md_exec)
    stack["reconciler_holder"]["fn"] = broker.reconcile_revoked_work

    old_skey = "agent:persona-rev-1:openresponses-user:old-sess-1"
    reg_old = broker.register_run("persona-rev-1", "daily_cycle", old_skey, tenant_id="tenant-alpha", snapshot_id=g1["snapshot_id"])
    md_params = {
        "instruments": ["2330.TW"],
        "purpose": "daily_cycle_research",
        "frequency": "1d",
        "start_date": "2026-11-01",
        "end_date": "2026-12-01",
        "as_of": "2026-12-01T08:00:00Z",
    }

    # Baseline allowed call succeeds & populates warm registry cache + last_allowed_at!
    assert broker.handle(
        authorization="Bearer broker-secret-p3c",
        authorize_only=True,
        body={"tool": "market_data_get_snapshot", "agent_id": "persona-rev-1", "session_key": old_skey, "run_id": "run-old-1", "tool_call_id": "tc-ok-1", "params": md_params},
    ).status_code == 200
    assert broker.handle(
        authorization="Bearer broker-secret-p3c",
        authorize_only=False,
        body={"tool": "market_data_get_snapshot", "agent_id": "persona-rev-1", "session_key": old_skey, "run_id": "run-old-1", "tool_call_id": "tc-ok-1", "params": md_params},
    ).status_code == 200

    # Pre-authorize: (a) in-flight call tc-inflight-2 and (b) queued call tc-queued-3, plus (c) child delegation!
    assert broker.handle(
        authorization="Bearer broker-secret-p3c",
        authorize_only=True,
        body={"tool": "market_data_get_snapshot", "agent_id": "persona-rev-1", "session_key": old_skey, "run_id": "run-old-1", "tool_call_id": "tc-inflight-2", "params": md_params},
    ).status_code == 200
    assert broker.handle(
        authorization="Bearer broker-secret-p3c",
        authorize_only=True,
        body={"tool": "market_data_get_snapshot", "agent_id": "persona-rev-1", "session_key": old_skey, "run_id": "run-old-1", "tool_call_id": "tc-queued-3", "params": md_params},
    ).status_code == 200
    broker.register_child_delegation(
        reg_old["run_ref"],
        child_agent_id=child_id,
        child_run_id="child-rev-1",
        case_ref="case-rev-1",
        requested_tools=["persona_capability_snapshot"],
    )
    child_skey = f"agent:{child_id}:openresponses-user:child-sess-1"
    broker.register_run(
        child_id,
        "research_child",
        child_skey,
        tenant_id="tenant-alpha",
        parent_persona_id="persona-rev-1",
        parent_run_ref=reg_old["run_ref"],
        parent_snapshot_id=g1["snapshot_id"],
        child_run_id="child-rev-1",
    )

    # Submit P3-C revoke recommendation (before executing revoke) with >= 2 evidence refs.
    rec_resp = stack["persona_client"].post(
        "/api/personas/persona-rev-1/tool-lifecycle/recommendations",
        headers={"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha", "Idempotency-Key": "idem-rev-rec-1"},
        json={
            "action": "revoke",
            "current_capability": "market_data_get_snapshot",
            "current_version": "1.0.0",
            "scope": {"tenant_id": "tenant-alpha", "persona_id": "persona-rev-1", "run_purpose": "daily_cycle"},
            "evidence_refs": ["work_ref:wk-rev-1", "work_ref:wk-rev-2"],
            "alternatives": [],
            "affected_workflows": ["persona_daily_cycle"],
            "expected_effect": "Revoke market_data_get_snapshot across all contexts",
            "expected_profile_revision": g1["revision_id"],
            "governance_decision_id": g1["decision_id"],
            "observed_work_count": 2,
        },
    )
    assert rec_resp.status_code == 201
    rec_id = rec_resp.json()["recommendation_id"]

    # 2. Trigger in-flight call tc-inflight-2 -> Governance revokes mid-flight -> broker quarantines before delivery!
    r_inflight = broker.handle(
        authorization="Bearer broker-secret-p3c",
        authorize_only=False,
        body={"tool": "market_data_get_snapshot", "agent_id": "persona-rev-1", "session_key": old_skey, "run_id": "run-old-1", "tool_call_id": "tc-inflight-2", "params": md_params},
    )
    assert r_inflight.status_code == 403
    assert r_inflight.body["reason"] == "capability_access_revoked_before_delivery"
    assert r_inflight.body["delivery_quarantined"] is True
    assert r_inflight.body["historical_evidence_preserved"] is True

    # 3. Execute P3-C lifecycle revoke (simulating 120s propagation delay > 30s SLA -> triggers SLA alert!).
    now_box[0] = now_box[0] + timedelta(seconds=120)
    exec_rev = stack["persona_client"].post(
        f"/api/personas/persona-rev-1/tool-lifecycle/recommendations/{rec_id}/execute",
        headers={"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha"},
        json={
            "decision_id": g1["decision_id"],
            "reason": "security_revoke_confirmed",
            "policy_sla_seconds": 30.0,
        },
    )
    assert exec_rev.status_code == 200, exec_rev.text
    exec_data = exec_rev.json()
    assert exec_data["status"] == "revoked"
    assert exec_data["facts"]["decision_recorded"]["recorded"] is True
    assert exec_data["facts"]["profile_revision_submitted"]["submitted"] is True
    assert exec_data["facts"]["runtime_readback_verified"]["verified"] is True
    assert exec_data["revocation_timing"]["sla_breached"] is True
    assert exec_data["revocation_timing"]["sla_alert"]["alert_code"] == "tool_revocation_sla_breached"
    assert len(exec_data["work_reconciliation"]["queued_cancelled"]) == 1
    assert exec_data["work_reconciliation"]["queued_cancelled"][0]["tool_call_id"] == "tc-queued-3"
    assert len(exec_data["work_reconciliation"]["completed_undelivered_quarantined"]) == 1
    assert exec_data["work_reconciliation"]["audit_window"]["allowed_count"] == 1
    assert exec_data["work_reconciliation"]["audit_window"]["last_allowed_at"] is not None
    assert exec_data["work_reconciliation"]["audit_window"]["first_denied_at"] is not None

    # Re-executing the same revoke is idempotent (no duplicate revision!).
    rev_count_before = len(
        stack["persona_client"].get(
            "/api/personas/persona-rev-1/tool-profile",
            headers={"Authorization": f"Bearer {reader_tok}", "X-Tenant-Id": "tenant-alpha"},
        ).json()["revisions"]
    )
    exec_replay = stack["persona_client"].post(
        f"/api/personas/persona-rev-1/tool-lifecycle/recommendations/{rec_id}/execute",
        headers={"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha"},
        json={"decision_id": g1["decision_id"]},
    )
    assert exec_replay.status_code == 200
    assert exec_replay.json()["idempotent_replay"] is True
    assert len(
        stack["persona_client"].get(
            "/api/personas/persona-rev-1/tool-profile",
            headers={"Authorization": f"Bearer {reader_tok}", "X-Tenant-Id": "tenant-alpha"},
        ).json()["revisions"]
    ) == rev_count_before

    # 4. Verify ALL 5 contexts denied after revoke:
    # (a) Old session
    old_denied = broker.handle(
        authorization="Bearer broker-secret-p3c",
        authorize_only=True,
        body={"tool": "market_data_get_snapshot", "agent_id": "persona-rev-1", "session_key": old_skey, "run_id": "run-old-1", "tool_call_id": "tc-old-after", "params": md_params},
    )
    assert old_denied.status_code == 403
    # (b) Queued authorization tc-queued-3 was cancelled
    queued_denied = broker.handle(
        authorization="Bearer broker-secret-p3c",
        authorize_only=False,
        body={"tool": "market_data_get_snapshot", "agent_id": "persona-rev-1", "session_key": old_skey, "run_id": "run-old-1", "tool_call_id": "tc-queued-3", "params": md_params},
    )
    assert queued_denied.status_code == 403
    # (c) Child session (revoked tool call denied AND child delegation revoke blocks all child calls + announce)
    child_tool_denied = broker.handle(
        authorization="Bearer broker-secret-p3c",
        authorize_only=True,
        body={"tool": "tool_call", "agent_id": child_id, "session_key": child_skey, "run_id": "run-child-1", "tool_call_id": "tc-ch-revtool", "params": {"name": "market_data_get_snapshot"}},
    )
    assert child_tool_denied.status_code == 403
    broker.revoke_child_delegation(reg_old["run_ref"], child_run_id="child-rev-1", reason="parent_grant_revoked")
    child_denied = broker.handle(
        authorization="Bearer broker-secret-p3c",
        authorize_only=True,
        body={"tool": "persona_capability_snapshot", "agent_id": child_id, "session_key": child_skey, "run_id": "run-child-1", "tool_call_id": "tc-ch-1", "params": {}},
    )
    assert child_denied.status_code == 403
    ann = broker.record_child_announce(
        reg_old["run_ref"],
        child_run_id="child-rev-1",
        result_id="res-ch-1",
        case_ref="case-rev-1",
        artifact_id="art-ch-1",
    )
    assert ann["adopted"] is False and ann["deliverable_to_persona"] is False
    # (d) New session registered after revoke
    new_skey = "agent:persona-rev-1:openresponses-user:new-sess-1"
    broker.register_run("persona-rev-1", "daily_cycle", new_skey, tenant_id="tenant-alpha")
    new_denied = broker.handle(
        authorization="Bearer broker-secret-p3c",
        authorize_only=True,
        body={"tool": "market_data_get_snapshot", "agent_id": "persona-rev-1", "session_key": new_skey, "run_id": "run-new-1", "tool_call_id": "tc-new-1", "params": md_params},
    )
    assert new_denied.status_code == 403

    # 5. SEPARATE SERVICE ROLLBACKS — NONE may resurrect the revoked tool!
    # (5a) Profile rollback to earlier pre-revoke revision g1['revision_id']!
    rb_prof = stack["persona_client"].post(
        "/api/personas/persona-rev-1/tool-profile/rollback",
        headers={"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha"},
        json={"target_revision_id": g1["revision_id"], "reason": "separate_service_rollback_drill", "freeze_new_grants": False},
    )
    assert rb_prof.status_code == 200
    assert "market_data_get_snapshot" not in rb_prof.json()["allowed_tools"]

    # (5b) Separate Broker service restart on persisted SQLite + replaying OLD pre-revoke snapshot_id!
    restarted_broker = stack["make_broker"](db_path=db_path, market_data_get=_md_exec)
    rb_skey = "agent:persona-rev-1:openresponses-user:post-restart-old-snap"
    restarted_broker.register_run("persona-rev-1", "daily_cycle", rb_skey, tenant_id="tenant-alpha", snapshot_id=g1["snapshot_id"])
    rb_denied = restarted_broker.handle(
        authorization="Bearer broker-secret-p3c",
        authorize_only=True,
        body={"tool": "market_data_get_snapshot", "agent_id": "persona-rev-1", "session_key": rb_skey, "run_id": "run-rb-1", "tool_call_id": "tc-rb-1", "params": md_params},
    )
    assert rb_denied.status_code == 403

    # (5c) Separate Harness state / rollback cannot amplify permissions or resurrect revoked tools!
    h_state = stack["harness_owner"].read("persona-rev-1")
    assert "market_data_get_snapshot" not in h_state["versions"][0]["surface"]["guardrails"]["allowed_tools"]
    cap_after_rb = stack["persona_client"].get(
        f"/api/personas/persona-rev-1/action-capability?run_purpose=daily_cycle&snapshot_id={g1['snapshot_id']}",
        headers={"Authorization": f"Bearer {reader_tok}", "X-Tenant-Id": "tenant-alpha"},
    ).json()
    assert "market_data_get_snapshot" not in cap_after_rb["effective_tools"]

    # (5d) Lifecycle rollback switch PANTHEON_TOOL_LIFECYCLE_APPLY_ENABLED=false stops new non-emergency recommendations (503)
    #      while preserving readback & historical evidence!
    monkeypatch.setenv("PANTHEON_TOOL_LIFECYCLE_APPLY_ENABLED", "false")
    paused_resp = stack["persona_client"].post(
        "/api/personas/persona-rev-1/tool-lifecycle/recommendations",
        headers={"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha", "Idempotency-Key": "idem-paused-1"},
        json={
            "action": "retain",
            "current_capability": "persona_memory_recall",
            "current_version": "1.0.0",
            "scope": {"tenant_id": "tenant-alpha", "persona_id": "persona-rev-1", "run_purpose": "daily_cycle"},
            "evidence_refs": ["work_ref:wk-1"],
            "expected_effect": "Paused check",
            "expected_profile_revision": rb_prof.json()["active_revision"],
        },
    )
    assert paused_resp.status_code == 503
    hist_read = stack["persona_client"].get(
        f"/api/personas/persona-rev-1/tool-lifecycle/recommendations/{rec_id}",
        headers={"Authorization": f"Bearer {reader_tok}", "X-Tenant-Id": "tenant-alpha"},
    )
    assert hist_read.status_code == 200
    assert hist_read.json()["status"] == "revoked"
    monkeypatch.setenv("PANTHEON_TOOL_LIFECYCLE_APPLY_ENABLED", "true")

    # 6. RECOVERY: Old revoked decision CANNOT be re-applied (409); ONLY a BRAND-NEW Governance decision restores access!
    old_reapply = stack["persona_client"].post(
        "/api/personas/persona-rev-1/tool-profile/apply",
        headers={"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha", "Idempotency-Key": "idem-reapply-old"},
        json={"request_id": g1["request_id"], "decision_id": g1["decision_id"], "expected_base_revision": rb_prof.json()["active_revision"]},
    )
    assert old_reapply.status_code == 409

    g_recover = stack["grant_tool_e2e"](
        persona_id="persona-rev-1",
        tenant_id="tenant-alpha",
        tool_name="market_data_get_snapshot",
        tool_version="1.0.0",
        schema_digest=MARKET_DATA_SCHEMA_DIGEST,
        server_id=MARKET_DATA_MCP_SERVER_ID,
        idem_suffix="recover2",
    )
    assert g_recover["decision_id"] != g1["decision_id"]
    # New session bound to the NEW recovery snapshot succeeds!
    rec_skey = "agent:persona-rev-1:openresponses-user:post-recovery-1"
    restarted_broker.invalidate_registry_cache("persona-rev-1")
    restarted_broker.register_run("persona-rev-1", "daily_cycle", rec_skey, tenant_id="tenant-alpha", snapshot_id=g_recover["snapshot_id"])
    assert restarted_broker.handle(
        authorization="Bearer broker-secret-p3c",
        authorize_only=True,
        body={"tool": "market_data_get_snapshot", "agent_id": "persona-rev-1", "session_key": rec_skey, "run_id": "run-rec-1", "tool_call_id": "tc-rec-1", "params": md_params},
    ).status_code == 200
    assert restarted_broker.handle(
        authorization="Bearer broker-secret-p3c",
        authorize_only=False,
        body={"tool": "market_data_get_snapshot", "agent_id": "persona-rev-1", "session_key": rec_skey, "run_id": "run-rec-1", "tool_call_id": "tc-rec-1", "params": md_params},
    ).status_code == 200
    # Meanwhile the OLD pre-revoke snapshot (bound to revoked decision g1) STILL cannot invoke the tool!
    old_snap_cap = stack["persona_client"].get(
        f"/api/personas/persona-rev-1/action-capability?run_purpose=daily_cycle&snapshot_id={g1['snapshot_id']}",
        headers={"Authorization": f"Bearer {reader_tok}", "X-Tenant-Id": "tenant-alpha"},
    ).json()
    assert "market_data_get_snapshot" not in old_snap_cap["effective_tools"]


def test_p3c_replace_bounded_canary_blocked_candidate_approved_fallback_and_cross_tenant_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify replacement comparison + bounded approved connector canary, P1 re-review on widening,
    blocked failing candidate + automatic approved fallback, cutover removing old tool & activating new tool,
    and Tenant B's subscription remaining 100% intact after Tenant A's replacement/revoke."""
    stack = _build_stack(tmp_path, monkeypatch)
    stack["seed_persona"]("persona-ta", "tenant-a")
    stack["seed_persona"]("persona-tb", "tenant-b")
    ta_admin = _mint_jwt(sub="admin-a", roles=["persona.admin"], tenant_id="tenant-a")
    tb_reader = _mint_jwt(sub="reader-b", roles=["viewer"], tenant_id="tenant-b")
    ta_reader = _mint_jwt(sub="reader-a", roles=["viewer"], tenant_id="tenant-a")

    # Both Tenant A and Tenant B hold independent grants for market_data_get_snapshot v1.0.0!
    g_ta_old = stack["grant_tool_e2e"](
        persona_id="persona-ta",
        tenant_id="tenant-a",
        tool_name="market_data_get_snapshot",
        tool_version="1.0.0",
        schema_digest=MARKET_DATA_SCHEMA_DIGEST,
        server_id=MARKET_DATA_MCP_SERVER_ID,
        idem_suffix="ta-old",
    )
    g_tb_old = stack["grant_tool_e2e"](
        persona_id="persona-tb",
        tenant_id="tenant-b",
        tool_name="market_data_get_snapshot",
        tool_version="1.0.0",
        schema_digest=MARKET_DATA_SCHEMA_DIGEST,
        server_id=MARKET_DATA_MCP_SERVER_ID,
        idem_suffix="tb-old",
    )

    cur_pin = {
        "tool_id": "market_data_get_snapshot",
        "tool_version": "1.0.0",
        "schema_digest": MARKET_DATA_SCHEMA_DIGEST,
        "server_id": MARKET_DATA_MCP_SERVER_ID,
        "data_classes": ["market_ohlcv"],
        "read_write_behavior": "read_only",
        "egress_endpoints": ["internal://source-api"],
    }
    widening_cand_pin = {
        "tool_id": "pricing_run_analytics",
        "tool_version": "2.0.0",
        "schema_digest": PRICING_ANALYTICS_SCHEMA_DIGEST,
        "server_id": PRICING_ANALYTICS_MCP_SERVER_ID,
        "data_classes": ["market_ohlcv", "corporate_actions"],  # widens data_classes!
        "read_write_behavior": "read_only",
        "egress_endpoints": ["internal://source-api", "https://external-unapproved.example"],  # widens egress!
    }
    clean_cand_pin = {
        "tool_id": "pricing_run_analytics",
        "tool_version": "1.0.0",
        "schema_digest": PRICING_ANALYTICS_SCHEMA_DIGEST,
        "server_id": PRICING_ANALYTICS_MCP_SERVER_ID,
        "data_classes": ["market_ohlcv"],
        "read_write_behavior": "read_only",
        "egress_endpoints": ["internal://source-api"],
    }
    canary_snap = {
        "effective_tools": ["market_data_get_snapshot", "pricing_run_analytics", "persona_memory_recall"],
        "tool_pins": {
            "market_data_get_snapshot": {"tool_version": "1.0.0"},
            "pricing_run_analytics": {"tool_version": "1.0.0"},
        },
        "profile_revision": g_ta_old["revision_id"],
    }
    frozen_input = {"symbols": ["2330.TW"], "as_of": "2026-12-01T08:00:00Z"}

    # 1. Widening candidate triggers requires_p1_re_review=True (status='pending_p1_review').
    diff_widen = compare_tool_versions_for_replacement(current_pin=cur_pin, candidate_pin=widening_cand_pin)
    assert diff_widen["requires_p1_re_review"] is True
    assert "data_classes_widened" in diff_widen["re_review_reasons"]
    assert "egress_endpoints_changed" in diff_widen["re_review_reasons"]

    # 2. Failing candidate canary -> status='blocked', eligible_for_cutover=False!
    bad_canary = run_replacement_canary_comparison(
        persona_id="persona-ta",
        tenant_id="tenant-a",
        capability_snapshot=canary_snap,
        current_pin=cur_pin,
        candidate_pin=clean_cand_pin,
        frozen_input=frozen_input,
        invoke_current=lambda _t, _i: {
            "outcome_category": "success",
            "receipt_ref": "rcpt-cur-1",
            "replay_digest": "sha256:cur-det",
            "cost": {"amount": 0.05, "currency": "USD", "billing_kind": "owner_metered", "source": "source_owner"},
        },
        invoke_candidate=lambda _t, _i: {
            "outcome_category": "upstream_error",
            "receipt_ref": "rcpt-cand-fail",
        },
        repeats=3,
    )
    assert bad_canary["status"] == "blocked"
    assert bad_canary["eligible_for_cutover"] is False

    # Automatic fallback selector refuses blocked/revoked/forbidden tools and selects ONLY approved applicable tool!
    fb = select_approved_fallback_tool(
        candidates=["shell_exec", "pricing_run_analytics", "market_data_get_snapshot"],
        capability_snapshot={
            **canary_snap,
            "active_grants": {"market_data_get_snapshot": {"data_classes": ["market_ohlcv"]}},
        },
        blocked_tools=["pricing_run_analytics"],
        required_data_classes=["market_ohlcv"],
    )
    assert fb["fallback_tool"] == "market_data_get_snapshot"

    # Submit replacement recommendation & attach BLOCKED canary -> execute MUST fail closed (422)!
    rec_resp = stack["persona_client"].post(
        "/api/personas/persona-ta/tool-lifecycle/recommendations",
        headers={"Authorization": f"Bearer {ta_admin}", "X-Tenant-Id": "tenant-a", "Idempotency-Key": "idem-rep-1"},
        json={
            "action": "replace",
            "current_capability": "market_data_get_snapshot",
            "current_version": "1.0.0",
            "candidate_ref": "pricing_run_analytics@1.0.0",
            "scope": {"tenant_id": "tenant-a", "persona_id": "persona-ta", "run_purpose": "daily_cycle"},
            "evidence_refs": ["work_ref:wk-rep-1", "work_ref:wk-rep-2"],
            "alternatives": ["pricing_run_analytics"],
            "affected_workflows": ["persona_daily_cycle"],
            "expected_effect": "Replace v1 market data with v2 pricing analytics after canary",
            "expected_profile_revision": g_ta_old["revision_id"],
            "observed_work_count": 3,
        },
    )
    assert rec_resp.status_code == 201
    rec_id = rec_resp.json()["recommendation_id"]

    c_bad = stack["persona_client"].post(
        f"/api/personas/persona-ta/tool-lifecycle/recommendations/{rec_id}/canary",
        headers={"Authorization": f"Bearer {ta_admin}", "X-Tenant-Id": "tenant-a"},
        json={"canary_result": bad_canary},
    )
    assert c_bad.status_code == 200
    assert c_bad.json()["status"] == "blocked"

    # Governance approves replacement decision (tool_replace), but blocked canary prevents cutover!
    g_replace = stack["grant_tool_e2e"](
        persona_id="persona-ta",
        tenant_id="tenant-a",
        tool_name="pricing_run_analytics",
        tool_version="1.0.0",
        schema_digest=PRICING_ANALYTICS_SCHEMA_DIGEST,
        server_id=PRICING_ANALYTICS_MCP_SERVER_ID,
        decision_kind="tool_replace",
        extra_grant_scope={
            "replaces_tool": "market_data_get_snapshot",
            "replaces_version": "1.0.0",
            "replaces_decision_id": g_ta_old["decision_id"],
        },
        idem_suffix="ta-rep",
    )
    blocked_exec = stack["persona_client"].post(
        f"/api/personas/persona-ta/tool-lifecycle/recommendations/{rec_id}/execute",
        headers={"Authorization": f"Bearer {ta_admin}", "X-Tenant-Id": "tenant-a"},
        json={"decision_id": g_replace["decision_id"], "request_id": g_replace["request_id"]},
    )
    assert blocked_exec.status_code == 422
    assert blocked_exec.json()["detail"]["reason"] == "candidate_canary_blocked"

    # 3. Now run PASSING bounded approved connector canary on identical frozen input -> attach -> execute cutover!
    good_canary = run_replacement_canary_comparison(
        persona_id="persona-ta",
        tenant_id="tenant-a",
        capability_snapshot=canary_snap,
        current_pin=cur_pin,
        candidate_pin=clean_cand_pin,
        frozen_input=frozen_input,
        invoke_current=lambda _t, _i: {
            "outcome_category": "success",
            "receipt_ref": "rcpt-cur-ok",
            "replay_digest": "sha256:cur-det",
            "cost": {"amount": 0.05, "currency": "USD", "billing_kind": "owner_metered", "source": "source_owner"},
        },
        invoke_candidate=lambda _t, _i: {
            "outcome_category": "success",
            "receipt_ref": "rcpt-cand-ok",
            "replay_digest": "sha256:cand-det",
            "cost": {"amount": 0.02, "currency": "USD", "billing_kind": "owner_metered", "source": "research_owner"},
        },
        repeats=3,
    )
    assert good_canary["status"] == "canary_passed"
    assert good_canary["eligible_for_cutover"] is True
    assert good_canary["replay_consistency"]["candidate_consistent"] is True

    c_good = stack["persona_client"].post(
        f"/api/personas/persona-ta/tool-lifecycle/recommendations/{rec_id}/canary",
        headers={"Authorization": f"Bearer {ta_admin}", "X-Tenant-Id": "tenant-a"},
        json={"canary_result": good_canary},
    )
    assert c_good.status_code == 200
    assert c_good.json()["status"] == "canary_passed"

    exec_ok = stack["persona_client"].post(
        f"/api/personas/persona-ta/tool-lifecycle/recommendations/{rec_id}/execute",
        headers={"Authorization": f"Bearer {ta_admin}", "X-Tenant-Id": "tenant-a"},
        json={"decision_id": g_replace["decision_id"], "request_id": g_replace["request_id"], "sync_now": True},
    )
    assert exec_ok.status_code == 200, exec_ok.text
    ex = exec_ok.json()
    assert ex["status"] == "replaced"
    assert ex["facts"]["decision_recorded"]["recorded"] is True
    assert ex["facts"]["profile_revision_submitted"]["submitted"] is True
    assert ex["facts"]["runtime_readback_verified"]["verified"] is True

    # 4. Verify via real SQLite broker: Tenant A's NEW tool succeeds, Tenant A's OLD tool is DENIED,
    #    AND Tenant B's grant for the OLD tool is 100% UNAFFECTED!
    broker = stack["make_broker"](
        db_path=tmp_path / "replace-broker.sqlite",
        market_data_get=lambda **kw: {
            "tenant_id": kw["tenant_id"],
            "entitlement": {"tenant_id": kw["tenant_id"], "licensed_scopes": ["market_daily"]},
            "snapshot_id": "gmd-tb-md-0001",
            "source_id": "twse",
            "dataset_version": "2026-12-07",
            "as_of": kw["as_of"],
            "records": [{"instrument": "2330.TW", "trade_date": "2026-12-01", "close": 1000.0, "available_time": "2026-12-01T06:00:00Z"}],
        },
        pricing_analytics_get=lambda **kw: {
            "status": "completed",
            "worker": "quantlib",
            "real_backend": True,
            "stub": False,
            "artifact_state": "draft",
            "deployment_stage": "none",
            "governance": {"direct_live_influence": False},
            "tenant_id": kw["tenant_id"],
            "artifact_id": "art-ta-ql-v2",
            "result_digest": "sha256:" + ("b" * 64),
            "metrics": {"npv": 105.0},
        },
    )
    ta_cap = stack["persona_client"].get(
        "/api/personas/persona-ta/action-capability?run_purpose=daily_cycle",
        headers={"Authorization": f"Bearer {ta_reader}", "X-Tenant-Id": "tenant-a"},
    ).json()
    assert "pricing_run_analytics" in ta_cap["effective_tools"]
    assert "market_data_get_snapshot" not in ta_cap["effective_tools"]

    ta_skey = "agent:persona-ta:openresponses-user:after-replace"
    broker.register_run("persona-ta", "daily_cycle", ta_skey, tenant_id="tenant-a", snapshot_id=ta_cap["snapshot_id"])
    # Old tool denied on Tenant A!
    ta_old_denied = broker.handle(
        authorization="Bearer broker-secret-p3c",
        authorize_only=True,
        body={"tool": "market_data_get_snapshot", "agent_id": "persona-ta", "session_key": ta_skey, "run_id": "run-ta-1", "tool_call_id": "tc-ta-old", "params": {}},
    )
    assert ta_old_denied.status_code == 403
    # New tool succeeds on Tenant A!
    p_params = {
        "worker": "quantlib",
        "purpose": "yield_curve_bond_pricing",
        "dataset_id": "ds-fixed-20261201",
        "source_dataset_refs": ["tw_price_daily:2026-12-01"],
        "valuation_date": "2026-12-01",
        "option_specs": [{"instrument_id": "OPT-1", "strike": 100.0}],
        "bond_specs": [{"instrument_id": "BOND-1", "face_value": 100.0, "coupon_rate": 0.04}],
    }
    assert broker.handle(
        authorization="Bearer broker-secret-p3c",
        authorize_only=True,
        body={"tool": "pricing_run_analytics", "agent_id": "persona-ta", "session_key": ta_skey, "run_id": "run-ta-1", "tool_call_id": "tc-ta-new", "params": p_params},
    ).status_code == 200
    assert broker.handle(
        authorization="Bearer broker-secret-p3c",
        authorize_only=False,
        body={"tool": "pricing_run_analytics", "agent_id": "persona-ta", "session_key": ta_skey, "run_id": "run-ta-1", "tool_call_id": "tc-ta-new", "params": p_params},
    ).status_code == 200

    # Tenant B's grant for market_data_get_snapshot is completely preserved and callable!
    tb_cap = stack["persona_client"].get(
        "/api/personas/persona-tb/action-capability?run_purpose=daily_cycle",
        headers={"Authorization": f"Bearer {tb_reader}", "X-Tenant-Id": "tenant-b"},
    ).json()
    assert "market_data_get_snapshot" in tb_cap["effective_tools"]
    tb_skey = "agent:persona-tb:openresponses-user:tb-active"
    broker.register_run("persona-tb", "daily_cycle", tb_skey, tenant_id="tenant-b", snapshot_id=g_tb_old["snapshot_id"])
    md_params = {
        "instruments": ["2330.TW"],
        "purpose": "daily_cycle_research",
        "frequency": "1d",
        "start_date": "2026-11-01",
        "end_date": "2026-12-01",
        "as_of": "2026-12-01T08:00:00Z",
    }
    assert broker.handle(
        authorization="Bearer broker-secret-p3c",
        authorize_only=True,
        body={"tool": "market_data_get_snapshot", "agent_id": "persona-tb", "session_key": tb_skey, "run_id": "run-tb-1", "tool_call_id": "tc-tb-ok", "params": md_params},
    ).status_code == 200
    assert broker.handle(
        authorization="Bearer broker-secret-p3c",
        authorize_only=False,
        body={"tool": "market_data_get_snapshot", "agent_id": "persona-tb", "session_key": tb_skey, "run_id": "run-tb-1", "tool_call_id": "tc-tb-ok", "params": md_params},
    ).status_code == 200


def test_p3c_new_connector_proposal_approved_and_rejected_consultable_deny_all_and_readonly_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify new connector proposal (both Governance approved -> bound -> real receipt AND Governance rejected
    preserving rationale & unauthorized state), Consultation deny-all, forbidden surface rejection,
    and live strictly read-only CLI acceptance probe."""
    stack = _build_stack(tmp_path, monkeypatch)
    stack["seed_persona"]("persona-conn-1", "tenant-alpha")
    stack["seed_persona"]("persona-consult-1", "tenant-alpha", lifecycle_state="consultable")
    admin_tok = _mint_jwt(sub="persona-admin-1", roles=["persona.admin"], tenant_id="tenant-alpha")
    approver_tok = _mint_jwt(sub="gov-approver-1", roles=["risk_owner", "governance_committee"], tenant_id="tenant-alpha")
    reader_tok = _mint_jwt(sub="probe-reader", roles=["viewer", "approval_reader"], tenant_id="tenant-alpha")

    # 1. Consultable persona -> 403 deny-all!
    cons_resp = stack["persona_client"].post(
        "/api/personas/persona-consult-1/tool-lifecycle/recommendations",
        headers={"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha", "Idempotency-Key": "idem-cons-1"},
        json={
            "action": "retain",
            "current_capability": "persona_memory_recall",
            "current_version": "1.0.0",
            "scope": {"tenant_id": "tenant-alpha", "persona_id": "persona-consult-1", "run_purpose": "daily_cycle"},
            "evidence_refs": ["work_ref:c-1"],
            "expected_effect": "Consultation must stay deny-all",
            "expected_profile_revision": "r1",
        },
    )
    assert cons_resp.status_code == 403

    # 2. Forbidden capability (shell/order/capital/runtime_binding) rejected!
    prof0 = stack["persona_client"].get(
        "/api/personas/persona-conn-1/tool-profile",
        headers={"Authorization": f"Bearer {reader_tok}", "X-Tenant-Id": "tenant-alpha"},
    ).json()
    for bad_tool in ("shell_exec", "broker_place_order", "runtime_binding_patch", "secrets_read"):
        forb = stack["persona_client"].post(
            "/api/personas/persona-conn-1/tool-lifecycle/recommendations",
            headers={"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha", "Idempotency-Key": f"idem-forb-{bad_tool}"},
            json={
                "action": "propose_new_tool",
                "current_capability": "market_data_get_snapshot",
                "current_version": "1.0.0",
                "candidate_ref": bad_tool,
                "scope": {"tenant_id": "tenant-alpha", "persona_id": "persona-conn-1", "run_purpose": "daily_cycle"},
                "evidence_refs": ["hyp:forbidden-check"],
                "expected_effect": "Must reject forbidden surface",
                "expected_profile_revision": prof0["active_revision"],
            },
        )
        assert forb.status_code == 422

    # 3. New connector proposal -> REJECTED in Governance -> rationale preserved, tool stays unauthorized!
    req_rej_r = stack["persona_client"].post(
        "/api/personas/persona-conn-1/tool-capability-requests",
        headers={"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha", "Idempotency-Key": "idem-conn-rej"},
        json=stack["make_tcr_body"](
            persona_id="persona-conn-1",
            tenant_id="tenant-alpha",
            tool_name="research_run_backtest",
            tool_version="1.0.0",
            dcs=["market_ohlcv"],
            idem_suffix="conn-rej",
        ),
    )
    assert req_rej_r.status_code in (200, 201), req_rej_r.text
    req_rej = req_rej_r.json()
    dec_rej_id = req_rej["governance_decision_id"]
    dec_rej_obj = stack["gov_store"].get(dec_rej_id)
    assert stack["gov_client"].post(
        f"/api/governance/approvals/{dec_rej_id}/decide",
        headers={"Authorization": f"Bearer {approver_tok}", "Idempotency-Key": "idem-dec-rej"},
        json={
            "expected_version": dec_rej_obj.version,
            "actor_id": "gov-approver-1",
            "actor_role": "risk_owner",
            "outcome": "rejected",
            "rationale": "Connector egress provenance not verified",
        },
    ).status_code == 200
    rec_rej = stack["persona_client"].post(
        "/api/personas/persona-conn-1/tool-lifecycle/recommendations",
        headers={"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha", "Idempotency-Key": "idem-rec-conn-rej"},
        json={
            "action": "propose_new_tool",
            "current_capability": "persona_memory_recall",
            "current_version": "1.0.0",
            "candidate_ref": "research_run_backtest@1.0.0",
            "scope": {"tenant_id": "tenant-alpha", "persona_id": "persona-conn-1", "run_purpose": "daily_cycle"},
            "evidence_refs": ["hyp:conn-rej-1"],
            "expected_effect": "Propose backtest connector through P1 Governance",
            "expected_profile_revision": prof0["active_revision"],
            "request_id": req_rej["request_id"],
            "governance_decision_id": dec_rej_id,
        },
    ).json()
    exec_rej = stack["persona_client"].post(
        f"/api/personas/persona-conn-1/tool-lifecycle/recommendations/{rec_rej['recommendation_id']}/execute",
        headers={"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha"},
        json={"decision_id": dec_rej_id, "request_id": req_rej["request_id"]},
    )
    assert exec_rej.status_code == 200
    assert exec_rej.json()["status"] == "rejected"
    assert exec_rej.json()["grant_mutated"] is False
    assert "provenance" in exec_rej.json()["facts"]["decision_recorded"]["rationale"]

    # 4. New connector proposal -> APPROVED with connector_review_ref -> owner binds & syncs -> readback verified!
    req_ok_r = stack["persona_client"].post(
        "/api/personas/persona-conn-1/tool-capability-requests",
        headers={"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha", "Idempotency-Key": "idem-conn-ok"},
        json=stack["make_tcr_body"](
            persona_id="persona-conn-1",
            tenant_id="tenant-alpha",
            tool_name="pricing_run_analytics",
            tool_version="1.0.0",
            dcs=["market_ohlcv"],
            idem_suffix="conn-ok",
        ),
    )
    assert req_ok_r.status_code in (200, 201), req_ok_r.text
    req_ok = req_ok_r.json()
    dec_ok_id = req_ok["governance_decision_id"]
    dec_ok_obj = stack["gov_store"].get(dec_ok_id)
    exp_iso = (stack["now_box"][0] + timedelta(hours=24)).isoformat().replace("+00:00", "Z")
    assert stack["gov_client"].post(
        f"/api/governance/approvals/{dec_ok_id}/decide",
        headers={"Authorization": f"Bearer {approver_tok}", "Idempotency-Key": "idem-dec-ok"},
        json={
            "expected_version": dec_ok_obj.version,
            "actor_id": "gov-approver-1",
            "actor_role": "risk_owner",
            "outcome": "approved",
            "rationale": "Connector provenance, endpoint, and read-only scope verified",
            "expires_at": exp_iso,
            "grant_scope": {
                "decision_kind": "tool_use_grant",
                "tenant_id": "tenant-alpha",
                "persona_id": "persona-conn-1",
                "request_id": req_ok["request_id"],
                "request_version": str(req_ok["version"]),
                "content_digest": req_ok["content_digest"],
                "run_purpose": "daily_cycle",
                "granted_tools": ["pricing_run_analytics"],
                "tool_version": "1.0.0",
                "schema_digest": PRICING_ANALYTICS_SCHEMA_DIGEST,
                "server_id": PRICING_ANALYTICS_MCP_SERVER_ID,
                "data_classes": ["market_ohlcv"],
                "read_write_behavior": "read_only",
                "connector_review_ref": "conn-rev-quantlib-20261207",
            },
        },
    ).status_code == 200
    rec_ok = stack["persona_client"].post(
        "/api/personas/persona-conn-1/tool-lifecycle/recommendations",
        headers={"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha", "Idempotency-Key": "idem-rec-conn-ok"},
        json={
            "action": "propose_new_tool",
            "current_capability": "persona_memory_recall",
            "current_version": "1.0.0",
            "candidate_ref": "pricing_run_analytics@1.0.0",
            "scope": {"tenant_id": "tenant-alpha", "persona_id": "persona-conn-1", "run_purpose": "daily_cycle"},
            "evidence_refs": ["hyp:conn-ok-1"],
            "expected_effect": "Bind vetted QuantLib connector via P1-B profile revision",
            "expected_profile_revision": prof0["active_revision"],
            "request_id": req_ok["request_id"],
            "governance_decision_id": dec_ok_id,
        },
    ).json()
    exec_ok = stack["persona_client"].post(
        f"/api/personas/persona-conn-1/tool-lifecycle/recommendations/{rec_ok['recommendation_id']}/execute",
        headers={"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha"},
        json={"decision_id": dec_ok_id, "request_id": req_ok["request_id"], "sync_now": True},
    )
    assert exec_ok.status_code == 200, exec_ok.text
    assert exec_ok.json()["status"] == "executed"
    assert exec_ok.json()["facts"]["runtime_readback_verified"]["verified"] is True

    # 5. Live read-only CLI acceptance probe against real uvicorn Persona + Governance HTTP servers!
    import socket

    def _free_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            return int(s.getsockname()[1])

    p_port = _free_port()
    g_port = _free_port()
    p_server = uvicorn.Server(uvicorn.Config(stack["app"], host="127.0.0.1", port=p_port, log_level="error"))
    g_server = uvicorn.Server(uvicorn.Config(stack["gov_app"], host="127.0.0.1", port=g_port, log_level="error"))
    t_p = threading.Thread(target=p_server.run, daemon=True)
    t_g = threading.Thread(target=g_server.run, daemon=True)
    t_p.start()
    t_g.start()
    try:
        for _ in range(50):
            if p_server.started and g_server.started:
                break
            time.sleep(0.05)
        probe_res = probe_p3c_tool_lifecycle(
            persona_url=f"http://127.0.0.1:{p_port}",
            persona_id="persona-conn-1",
            tenant_id="tenant-alpha",
            persona_auth_token=reader_tok,
            governance_url=f"http://127.0.0.1:{g_port}",
            governance_auth_token=reader_tok,
            decision_id=dec_ok_id,
            expected_revoked_tool="research_run_backtest",
            expected_active_tool="pricing_run_analytics",
        )
        assert probe_res["passed"] is True, probe_res
        assert probe_res["readonly"] is True
        assert probe_res["recommendation_count"] == 2
        assert probe_res["governance_readback"]["http_status"] == 200
    finally:
        p_server.should_exit = True
        g_server.should_exit = True
        t_p.join(timeout=3)
        t_g.join(timeout=3)

    # Probe exits 77 (skipped) when hosted env vars are absent, even when invoked
    # directly as a script with no PYTHONPATH in a non-editable CI environment.
    proc = subprocess.run(
        [sys.executable, "services/persona/tool_lifecycle_governance.py", "--probe"],
        env={"PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 77, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert "missing_env" in proc.stdout


def _make_p3a_receipt(
    *,
    persona_id: str,
    tenant_id: str,
    source_event_id: str,
    attempt_id: str,
    work_ref: str,
    tool_id: str,
    tool_version: str = "1.0.0",
    outcome: str = "ok",
    reason: str = "",
    strategy_alpha_status: str = "not_applicable",
    producer: str = "persona_tool_broker",
    source_kind: str = "broker_receipt",
    status_code: int | None = None,
    repro_status: str = "unavailable",
    profile_revision: str = "r1",
) -> dict[str, Any]:
    receipt: dict[str, Any] = {
        "source_event_id": source_event_id,
        "attempt_id": attempt_id,
        "work_ref": work_ref,
        "run_ref": f"run-{work_ref}",
        "tenant_id": tenant_id,
        "persona_id": persona_id,
        "producer": producer,
        "producer_revision": "broker-v1",
        "source_kind": source_kind,
        "effective_tool": tool_id,
        "tool_version": tool_version,
        "profile_revision": profile_revision,
        "outcome": outcome,
        "reason": reason,
        "strategy_alpha_status": strategy_alpha_status,
        "cost": {
            "amount": 0.05,
            "currency": "USD",
            "unit": "call",
            "billing_kind": "owner_metered",
            "source": "broker_meter",
        },
        "timing": {"monotonic_duration_ms": 42},
        "reproducibility": {"status": repro_status},
    }
    if status_code is not None:
        receipt["status_code"] = status_code
    return receipt


def test_p03_measurement_producer_wiring_traceable_recommendations_and_zero_self_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify production P3-A -> P3-C producer wiring via HTTP & in-process record_receipts,
    strict zero self-approval/self-grant, simulation filtering, strategy_no_alpha separation,
    evidence scope cross-check fix, idempotent replay, rollback switch, and consultable guard."""
    from services.persona.tool_lifecycle_governance import ToolLifecycleError
    from services.persona.tool_profile_revisions import ToolProfileRevisionError

    stack = _build_stack(tmp_path, monkeypatch)
    stack["seed_persona"]("persona-p03-prod", "tenant-alpha")
    stack["seed_persona"]("persona-p03-cons", "tenant-alpha", lifecycle_state="consultable")
    admin_tok = _mint_jwt(sub="persona-admin-1", roles=["persona.admin"], tenant_id="tenant-alpha")
    reader_tok = _mint_jwt(sub="auditor-1", roles=["viewer"], tenant_id="tenant-alpha")
    mut_hdr = {"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha"}
    read_hdr = {"Authorization": f"Bearer {reader_tok}", "X-Tenant-Id": "tenant-alpha"}

    # Grant 3 dynamic tools to test distinct deterministic lifecycle outcomes.
    g_md = stack["grant_tool_e2e"](
        persona_id="persona-p03-prod",
        tenant_id="tenant-alpha",
        tool_name="market_data_get_snapshot",
        tool_version="1.0.0",
        schema_digest=MARKET_DATA_SCHEMA_DIGEST,
        server_id=MARKET_DATA_MCP_SERVER_ID,
        idem_suffix="p03-md",
    )
    g_pr = stack["grant_tool_e2e"](
        persona_id="persona-p03-prod",
        tenant_id="tenant-alpha",
        tool_name="pricing_run_analytics",
        tool_version="1.0.0",
        schema_digest=PRICING_ANALYTICS_SCHEMA_DIGEST,
        server_id=PRICING_ANALYTICS_MCP_SERVER_ID,
        idem_suffix="p03-pr",
    )
    g_bt = stack["grant_tool_e2e"](
        persona_id="persona-p03-prod",
        tenant_id="tenant-alpha",
        tool_name="research_run_backtest",
        tool_version="1.0.0",
        schema_digest=RESEARCH_BACKTEST_SCHEMA_DIGEST,
        server_id="research-worker-gateway",
        idem_suffix="p03-bt",
    )
    active_rev_before = g_bt["revision_id"]
    gov_count_before = len(stack["gov_store"].list_all(tenant_id="tenant-alpha"))

    # 1. Single failure on dynamic grant -> risk_clue_recorded (no auto-disable).
    r1 = stack["persona_client"].post(
        "/api/personas/persona-p03-prod/tool-measurements/receipts",
        headers={**mut_hdr, "Idempotency-Key": "p03-m1"},
        json={
            "receipts": [
                _make_p3a_receipt(
                    persona_id="persona-p03-prod",
                    tenant_id="tenant-alpha",
                    source_event_id="ev-md-fail-1",
                    attempt_id="att-md-1",
                    work_ref="wk-md-1",
                    tool_id="market_data_get_snapshot",
                    outcome="unavailable",
                    reason="upstream_timeout",
                    status_code=504,
                    profile_revision=active_rev_before,
                )
            ]
        },
    )
    assert r1.status_code == 201, r1.text
    recs_1 = stack["persona_client"].get(
        "/api/personas/persona-p03-prod/tool-lifecycle/recommendations?action=disable",
        headers=read_hdr,
    ).json()["items"]
    md_clue = [r for r in recs_1 if r["current_capability"] == "market_data_get_snapshot"]
    assert len(md_clue) == 1
    assert md_clue[0]["status"] == "risk_clue_recorded"
    assert md_clue[0]["risk_clue_only"] is True
    assert md_clue[0]["grant_mutated"] is False
    assert md_clue[0]["evidence_refs"] == ["work_ref:wk-md-1"]
    # Attempting non-emergency execution on the risk clue fails closed (422).
    clue_exec = stack["persona_client"].post(
        f"/api/personas/persona-p03-prod/tool-lifecycle/recommendations/{md_clue[0]['recommendation_id']}/execute",
        headers=mut_hdr,
        json={"decision_id": g_md["decision_id"]},
    )
    assert clue_exec.status_code == 422
    assert clue_exec.json()["detail"]["reason"] == "single_failure_risk_clue_only"

    # 2. Single success -> no premature recommendation.
    r2 = stack["persona_client"].post(
        "/api/personas/persona-p03-prod/tool-measurements/receipts",
        headers={**mut_hdr, "Idempotency-Key": "p03-m2"},
        json={
            "receipts": [
                _make_p3a_receipt(
                    persona_id="persona-p03-prod",
                    tenant_id="tenant-alpha",
                    source_event_id="ev-pr-ok-1",
                    attempt_id="att-pr-1",
                    work_ref="wk-pr-1",
                    tool_id="pricing_run_analytics",
                    outcome="ok",
                    strategy_alpha_status="strategy_no_alpha",
                    profile_revision=active_rev_before,
                )
            ]
        },
    )
    assert r2.status_code == 201, r2.text
    assert [
        r for r in stack["persona_client"].get(
            "/api/personas/persona-p03-prod/tool-lifecycle/recommendations", headers=read_hdr
        ).json()["items"]
        if r["current_capability"] == "pricing_run_analytics"
    ] == []

    # 3. Simulation-only receipts -> ignored (zero recommendation).
    r_sim = stack["persona_client"].post(
        "/api/personas/persona-p03-prod/tool-measurements/receipts",
        headers={**mut_hdr, "Idempotency-Key": "p03-msim"},
        json={
            "receipts": [
                _make_p3a_receipt(
                    persona_id="persona-p03-prod",
                    tenant_id="tenant-alpha",
                    source_event_id="ev-sim-1",
                    attempt_id="att-sim-1",
                    work_ref="wk-sim-1",
                    tool_id="pricing_run_analytics",
                    producer="sim-harness",
                    outcome="unavailable",
                    reason="upstream_error",
                    status_code=503,
                    profile_revision=active_rev_before,
                ),
                _make_p3a_receipt(
                    persona_id="persona-p03-prod",
                    tenant_id="tenant-alpha",
                    source_event_id="ev-sim-2",
                    attempt_id="att-sim-2",
                    work_ref="wk-sim-2",
                    tool_id="pricing_run_analytics",
                    producer="sim-harness",
                    outcome="unavailable",
                    reason="upstream_error",
                    status_code=503,
                    profile_revision=active_rev_before,
                ),
            ]
        },
    )
    assert r_sim.status_code == 201, r_sim.text
    assert [
        r for r in stack["persona_client"].get(
            "/api/personas/persona-p03-prod/tool-lifecycle/recommendations", headers=read_hdr
        ).json()["items"]
        if r["current_capability"] == "pricing_run_analytics"
    ] == []

    # 4. Second healthy work with strategy_no_alpha -> retain (never misclassified as tool failure!).
    r3 = stack["persona_client"].post(
        "/api/personas/persona-p03-prod/tool-measurements/receipts",
        headers={**mut_hdr, "Idempotency-Key": "p03-m3"},
        json={
            "receipts": [
                _make_p3a_receipt(
                    persona_id="persona-p03-prod",
                    tenant_id="tenant-alpha",
                    source_event_id="ev-pr-ok-2",
                    attempt_id="att-pr-2",
                    work_ref="wk-pr-2",
                    tool_id="pricing_run_analytics",
                    outcome="ok",
                    strategy_alpha_status="strategy_no_alpha",
                    profile_revision=active_rev_before,
                )
            ]
        },
    )
    assert r3.status_code == 201, r3.text
    pr_recs = [
        r for r in stack["persona_client"].get(
            "/api/personas/persona-p03-prod/tool-lifecycle/recommendations", headers=read_hdr
        ).json()["items"]
        if r["current_capability"] == "pricing_run_analytics"
    ]
    assert len(pr_recs) == 1
    assert pr_recs[0]["action"] == "retain"
    assert pr_recs[0]["status"] == "retained"
    assert pr_recs[0]["grant_mutated"] is False
    assert set(pr_recs[0]["evidence_refs"]) == {"work_ref:wk-pr-1", "work_ref:wk-pr-2"}

    # 5. Degraded tool (1 fail + 1 success on market_data_get_snapshot) -> deprioritise (no grant mutation).
    r4 = stack["app"].state.tool_measurement_owner.record_receipts(
        persona_id="persona-p03-prod",
        tenant_id="tenant-alpha",
        receipts=[
            _make_p3a_receipt(
                persona_id="persona-p03-prod",
                tenant_id="tenant-alpha",
                source_event_id="ev-md-ok-2",
                attempt_id="att-md-2",
                work_ref="wk-md-2",
                tool_id="market_data_get_snapshot",
                outcome="ok",
                profile_revision=active_rev_before,
            )
        ],
        actor_id="persona-cycle-controller",
    )
    assert r4["added"] == 1
    md_recs = [
        r for r in stack["persona_client"].get(
            "/api/personas/persona-p03-prod/tool-lifecycle/recommendations", headers=read_hdr
        ).json()["items"]
        if r["current_capability"] == "market_data_get_snapshot"
    ]
    depr = [r for r in md_recs if r["action"] == "deprioritise"]
    assert len(depr) == 1
    assert depr[0]["status"] == "deprioritised"
    assert depr[0]["grant_mutated"] is False
    assert set(depr[0]["evidence_refs"]) == {"work_ref:wk-md-1", "work_ref:wk-md-2"}
    assert "market_data_get_snapshot" not in depr[0]["alternatives"]

    # 6. Persistent failures (>= 75% across >= 2 works) on dynamic grant -> disable submitted (awaiting Governance).
    r5 = stack["persona_client"].post(
        "/api/personas/persona-p03-prod/tool-measurements/receipts",
        headers={**mut_hdr, "Idempotency-Key": "p03-m5"},
        json={
            "receipts": [
                _make_p3a_receipt(
                    persona_id="persona-p03-prod",
                    tenant_id="tenant-alpha",
                    source_event_id="ev-bt-fail-1",
                    attempt_id="att-bt-1",
                    work_ref="wk-bt-1",
                    tool_id="research_run_backtest",
                    outcome="unavailable",
                    reason="gateway_timeout",
                    status_code=504,
                    profile_revision=active_rev_before,
                ),
                _make_p3a_receipt(
                    persona_id="persona-p03-prod",
                    tenant_id="tenant-alpha",
                    source_event_id="ev-bt-fail-2",
                    attempt_id="att-bt-2",
                    work_ref="wk-bt-2",
                    tool_id="research_run_backtest",
                    outcome="unavailable",
                    reason="gateway_error",
                    status_code=503,
                    profile_revision=active_rev_before,
                ),
            ]
        },
    )
    assert r5.status_code == 201, r5.text
    bt_disable = [
        r for r in stack["persona_client"].get(
            "/api/personas/persona-p03-prod/tool-lifecycle/recommendations?action=disable", headers=read_hdr
        ).json()["items"]
        if r["current_capability"] == "research_run_backtest"
    ]
    assert len(bt_disable) == 1
    assert bt_disable[0]["status"] == "submitted"
    assert bt_disable[0]["risk_clue_only"] is False
    assert bt_disable[0]["grant_mutated"] is False
    assert bt_disable[0]["governance_decision_id"] == g_bt["decision_id"]
    assert set(bt_disable[0]["evidence_refs"]) == {"work_ref:wk-bt-1", "work_ref:wk-bt-2"}

    # 7. Diverged replay receipts (via /tool-measurements/replays) -> revoke submitted (awaiting Governance).
    for idx in (1, 2):
        rep_r = stack["persona_client"].post(
            "/api/personas/persona-p03-prod/tool-measurements/replays",
            headers={**mut_hdr, "Idempotency-Key": f"p03-rep-{idx}"},
            json={
                "replay_receipt": {
                    "replay_receipt_id": f"rp-bt-{idx}",
                    "original_attempt_id": f"att-bt-{idx}",
                    "work_ref": f"wk-bt-{idx}",
                    "tenant_id": "tenant-alpha",
                    "persona_id": "persona-p03-prod",
                    "verifier": "replay_verifier_svc",
                    "status": "diverged",
                }
            },
        )
        assert rep_r.status_code == 201, rep_r.text
    bt_revoke = [
        r for r in stack["persona_client"].get(
            "/api/personas/persona-p03-prod/tool-lifecycle/recommendations?action=revoke", headers=read_hdr
        ).json()["items"]
        if r["current_capability"] == "research_run_backtest"
    ]
    assert len(bt_revoke) == 1
    assert bt_revoke[0]["status"] == "submitted"
    assert bt_revoke[0]["grant_mutated"] is False
    assert bt_revoke[0]["governance_decision_id"] == g_bt["decision_id"]

    # 8. ZERO self-approval / self-grant verified!
    assert len(stack["gov_store"].list_all(tenant_id="tenant-alpha")) == gov_count_before
    prof_after = stack["persona_client"].get(
        "/api/personas/persona-p03-prod/tool-profile", headers=read_hdr
    ).json()
    assert prof_after["active_revision"] == active_rev_before
    assert set(prof_after["active_grants"].keys()) == {
        "market_data_get_snapshot",
        "pricing_run_analytics",
        "research_run_backtest",
    }

    # 9. _verify_evidence_refs_belong_to_scope fix: citing Tool A's real P3-A work_ref under Tool B -> 422!
    mismatch_resp = stack["persona_client"].post(
        "/api/personas/persona-p03-prod/tool-lifecycle/recommendations",
        headers={**mut_hdr, "Idempotency-Key": "p03-mismatch-ref"},
        json={
            "action": "retain",
            "current_capability": "pricing_run_analytics",
            "current_version": "1.0.0",
            "scope": {"tenant_id": "tenant-alpha", "persona_id": "persona-p03-prod", "run_purpose": "daily_cycle"},
            "evidence_refs": ["work_ref:wk-md-1"],
            "expected_effect": "Must fail cross-tool evidence check",
            "expected_profile_revision": active_rev_before,
        },
    )
    assert mismatch_resp.status_code == 422
    assert mismatch_resp.json()["detail"]["reason"] == "evidence_scope_mismatch"

    # 10. Idempotent producer replay creates zero duplicates.
    count_before_replay = len(prof_after["lifecycle_recommendations"])
    replay_eval = stack["lifecycle_owner"].produce_recommendations_from_measurements(
        persona_id="persona-p03-prod",
        tenant_id="tenant-alpha",
        actor_id="persona-cycle-controller",
    )
    assert replay_eval["produced_count"] == 0
    assert replay_eval["replayed_count"] >= 3
    assert replay_eval["grant_mutated"] is False
    assert replay_eval["self_approved"] is False
    assert len(
        stack["persona_client"].get(
            "/api/personas/persona-p03-prod/tool-lifecycle/recommendations", headers=read_hdr
        ).json()["items"]
    ) == count_before_replay

    # 11. Rollback switch pauses producer without breaking P3-A measurement ingestion.
    monkeypatch.setenv("PANTHEON_TOOL_LIFECYCLE_APPLY_ENABLED", "false")
    paused_prod = stack["lifecycle_owner"].produce_recommendations_from_measurements(
        persona_id="persona-p03-prod",
        tenant_id="tenant-alpha",
        actor_id="persona-cycle-controller",
    )
    assert paused_prod["status"] == "skipped"
    assert paused_prod["reason"] == "tool_lifecycle_apply_disabled"
    r_still_ok = stack["persona_client"].post(
        "/api/personas/persona-p03-prod/tool-measurements/receipts",
        headers={**mut_hdr, "Idempotency-Key": "p03-paused-meas"},
        json={
            "receipts": [
                _make_p3a_receipt(
                    persona_id="persona-p03-prod",
                    tenant_id="tenant-alpha",
                    source_event_id="ev-paused-1",
                    attempt_id="att-paused-1",
                    work_ref="wk-paused-1",
                    tool_id="pricing_run_analytics",
                    outcome="ok",
                    profile_revision=active_rev_before,
                )
            ]
        },
    )
    assert r_still_ok.status_code == 201
    monkeypatch.setenv("PANTHEON_TOOL_LIFECYCLE_APPLY_ENABLED", "true")

    # 12. Consultable persona remains deny-all (direct 403; measurement ingest non-breaking).
    with pytest.raises((ToolLifecycleError, ToolProfileRevisionError)) as exc_info:
        stack["lifecycle_owner"].produce_recommendations_from_measurements(
            persona_id="persona-p03-cons",
            tenant_id="tenant-alpha",
            actor_id="persona-admin-1",
        )
    assert exc_info.value.status_code == 403
    cons_meas = stack["persona_client"].post(
        "/api/personas/persona-p03-cons/tool-measurements/receipts",
        headers={**mut_hdr, "Idempotency-Key": "p03-cons-meas"},
        json={
            "receipts": [
                _make_p3a_receipt(
                    persona_id="persona-p03-cons",
                    tenant_id="tenant-alpha",
                    source_event_id="ev-cons-1",
                    attempt_id="att-cons-1",
                    work_ref="wk-cons-1",
                    tool_id="persona_memory_recall",
                    outcome="ok",
                )
            ]
        },
    )
    assert cons_meas.status_code == 201


def test_p03_governance_consumer_approve_reject_expire_retry_deterministic_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deterministic replay tests for reconcile & execute across pending, approved (with transient
    Gateway 503 retry), rejected (propose/replace/revoke), expired before apply, expired after apply
    before sync, end-to-end producer -> tool_revoke approval -> reconcile, cap pruning & restart reload."""
    now_box = [_t0()]
    stack = _build_stack(tmp_path, monkeypatch, clock=now_box)
    stack["seed_persona"]("persona-p03-gov", "tenant-alpha")
    admin_tok = _mint_jwt(sub="persona-admin-1", roles=["persona.admin"], tenant_id="tenant-alpha")
    approver_tok = _mint_jwt(sub="gov-approver-1", roles=["risk_owner", "governance_committee"], tenant_id="tenant-alpha")
    reader_tok = _mint_jwt(sub="auditor-1", roles=["viewer"], tenant_id="tenant-alpha")
    mut_hdr = {"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha"}
    read_hdr = {"Authorization": f"Bearer {reader_tok}", "X-Tenant-Id": "tenant-alpha"}

    # Helper to submit a P1 ToolCapabilityRequest and return (req_data, dec_id).
    def _submit_tcr(tool_name: str, idem: str, dcs: list[str] | None = None, tool_version: str = "1.0.0") -> tuple[dict[str, Any], str]:
        resp = stack["persona_client"].post(
            "/api/personas/persona-p03-gov/tool-capability-requests",
            headers={**mut_hdr, "Idempotency-Key": idem},
            json=stack["make_tcr_body"](
                persona_id="persona-p03-gov",
                tenant_id="tenant-alpha",
                tool_name=tool_name,
                tool_version=tool_version,
                dcs=dcs or ["market_daily", "governed_research"],
                idem_suffix=idem,
            ),
        )
        assert resp.status_code in (200, 201), resp.text
        data = resp.json()
        return data, data["governance_decision_id"]

    # Helper to decide a Governance approval.
    def _decide(dec_id: str, *, outcome: str, grant_scope: dict[str, Any] | None = None, ttl_seconds: int = 3600, rationale: str = "deterministic replay") -> None:
        dec_obj = stack["gov_store"].get(dec_id)
        payload: dict[str, Any] = {
            "expected_version": dec_obj.version,
            "actor_id": "gov-approver-1",
            "actor_role": "risk_owner",
            "outcome": outcome,
            "rationale": rationale,
        }
        if outcome == "approved":
            if grant_scope and grant_scope.get("decision_kind") != "tool_revoke":
                payload["expires_at"] = (now_box[0] + timedelta(seconds=ttl_seconds)).isoformat().replace("+00:00", "Z")
            if grant_scope is not None:
                payload["grant_scope"] = grant_scope
        r = stack["gov_client"].post(
            f"/api/governance/approvals/{dec_id}/decide",
            headers={"Authorization": f"Bearer {approver_tok}", "Idempotency-Key": f"idem-dec-{dec_id}-{outcome}"},
            json=payload,
        )
        assert r.status_code == 200, r.text

    def _base_rev() -> str:
        return stack["persona_client"].get(
            "/api/personas/persona-p03-gov/tool-profile", headers=read_hdr
        ).json()["active_revision"]

    # Baseline grant for market_data_get_snapshot (used by replace & tool_revoke cases).
    g_md = stack["grant_tool_e2e"](
        persona_id="persona-p03-gov",
        tenant_id="tenant-alpha",
        tool_name="market_data_get_snapshot",
        tool_version="1.0.0",
        schema_digest=MARKET_DATA_SCHEMA_DIGEST,
        server_id=MARKET_DATA_MCP_SERVER_ID,
        idem_suffix="p03-gov-md",
    )

    # 1. Pending (proposed) decision: reconcile leaves pending, execute returns 409 approval_not_decided.
    req_pend, dec_pend = _submit_tcr("pricing_run_analytics", "p03-pend")
    rec_pend = stack["persona_client"].post(
        "/api/personas/persona-p03-gov/tool-lifecycle/recommendations",
        headers={**mut_hdr, "Idempotency-Key": "p03-rec-pend"},
        json={
            "action": "propose_new_tool",
            "current_capability": "persona_memory_recall",
            "current_version": "1.0.0",
            "candidate_ref": "pricing_run_analytics@1.0.0",
            "scope": {"tenant_id": "tenant-alpha", "persona_id": "persona-p03-gov", "run_purpose": "daily_cycle"},
            "evidence_refs": ["hyp:p03-pend"],
            "expected_effect": "Pending approval check",
            "expected_profile_revision": _base_rev(),
            "request_id": req_pend["request_id"],
            "governance_decision_id": dec_pend,
        },
    ).json()
    reconc_pend = stack["persona_client"].post(
        "/api/personas/persona-p03-gov/tool-lifecycle/recommendations/reconcile",
        headers=mut_hdr,
        json={"recommendation_id": rec_pend["recommendation_id"]},
    )
    assert reconc_pend.status_code == 200
    assert reconc_pend.json()["results"][0]["outcome"] == "pending_governance_decision"
    assert reconc_pend.json()["results"][0]["grant_mutated"] is False
    exec_pend = stack["persona_client"].post(
        f"/api/personas/persona-p03-gov/tool-lifecycle/recommendations/{rec_pend['recommendation_id']}/execute",
        headers=mut_hdr,
        json={"decision_id": dec_pend, "request_id": req_pend["request_id"]},
    )
    assert exec_pend.status_code == 409
    assert exec_pend.json()["detail"]["reason"] == "approval_not_decided"
    assert _base_rev() == g_md["revision_id"]

    # 2. Approved propose_new_tool with transient Gateway sync outage (503) -> applied_pending_sync -> retry succeeds cleanly!
    orig_syncer = stack["profile_owner"]._gateway_syncer
    fail_once = {"flag": True}

    def _flaky_syncer(*args: Any, **kwargs: Any) -> dict[str, Any]:
        if fail_once["flag"]:
            fail_once["flag"] = False
            raise RuntimeError("simulated_gateway_timeout")
        return orig_syncer(*args, **kwargs)

    stack["profile_owner"]._gateway_syncer = _flaky_syncer
    _decide(
        dec_pend,
        outcome="approved",
        grant_scope={
            "decision_kind": "tool_use_grant",
            "tenant_id": "tenant-alpha",
            "persona_id": "persona-p03-gov",
            "request_id": req_pend["request_id"],
            "request_version": str(req_pend["version"]),
            "content_digest": req_pend["content_digest"],
            "run_purpose": "daily_cycle",
            "granted_tools": ["pricing_run_analytics"],
            "tool_version": "1.0.0",
            "schema_digest": PRICING_ANALYTICS_SCHEMA_DIGEST,
            "server_id": PRICING_ANALYTICS_MCP_SERVER_ID,
            "data_classes": ["market_daily", "governed_research"],
            "read_write_behavior": "read_only",
        },
    )
    exec_flaky = stack["persona_client"].post(
        f"/api/personas/persona-p03-gov/tool-lifecycle/recommendations/{rec_pend['recommendation_id']}/execute",
        headers=mut_hdr,
        json={"decision_id": dec_pend, "request_id": req_pend["request_id"], "sync_now": True},
    )
    assert exec_flaky.status_code == 503
    assert exec_flaky.json()["detail"]["reason"] == "gateway_sync_unavailable"
    mid_rec = stack["persona_client"].get(
        f"/api/personas/persona-p03-gov/tool-lifecycle/recommendations/{rec_pend['recommendation_id']}",
        headers=read_hdr,
    ).json()
    assert mid_rec["status"] == "applied_pending_sync"
    assert mid_rec["facts"]["profile_revision_submitted"]["submitted"] is True
    assert mid_rec["facts"]["runtime_readback_verified"]["verified"] is False
    # Active revision has NOT switched yet while Gateway sync failed.
    assert _base_rev() == g_md["revision_id"]
    rev_count_mid = len(
        stack["persona_client"].get("/api/personas/persona-p03-gov/tool-profile", headers=read_hdr).json()["revisions"]
    )
    # Retry via reconcile after Gateway recovers -> activates with ZERO duplicate revision!
    reconc_retry = stack["persona_client"].post(
        "/api/personas/persona-p03-gov/tool-lifecycle/recommendations/reconcile",
        headers=mut_hdr,
        json={"recommendation_id": rec_pend["recommendation_id"]},
    )
    assert reconc_retry.status_code == 200
    assert reconc_retry.json()["results"][0]["status"] == "executed"
    assert len(
        stack["persona_client"].get("/api/personas/persona-p03-gov/tool-profile", headers=read_hdr).json()["revisions"]
    ) == rev_count_mid
    # Replay of execute returns idempotent_replay=True with no mutation.
    replay_ok = stack["persona_client"].post(
        f"/api/personas/persona-p03-gov/tool-lifecycle/recommendations/{rec_pend['recommendation_id']}/execute",
        headers=mut_hdr,
        json={"decision_id": dec_pend, "request_id": req_pend["request_id"]},
    )
    assert replay_ok.status_code == 200
    assert replay_ok.json()["idempotent_replay"] is True
    rev_after_pr = _base_rev()

    # 3. Rejected propose_new_tool: zero profile mutation, idempotent replay, rejects different decision_id (409).
    req_rej, dec_rej = _submit_tcr("research_run_backtest", "p03-rej")
    _decide(dec_rej, outcome="rejected", rationale="egress not approved")
    rec_rej = stack["persona_client"].post(
        "/api/personas/persona-p03-gov/tool-lifecycle/recommendations",
        headers={**mut_hdr, "Idempotency-Key": "p03-rec-rej"},
        json={
            "action": "propose_new_tool",
            "current_capability": "persona_memory_recall",
            "current_version": "1.0.0",
            "candidate_ref": "research_run_backtest@1.0.0",
            "scope": {"tenant_id": "tenant-alpha", "persona_id": "persona-p03-gov", "run_purpose": "daily_cycle"},
            "evidence_refs": ["hyp:p03-rej"],
            "expected_effect": "Rejected proposal check",
            "expected_profile_revision": rev_after_pr,
            "request_id": req_rej["request_id"],
            "governance_decision_id": dec_rej,
        },
    ).json()
    reconc_rej = stack["persona_client"].post(
        "/api/personas/persona-p03-gov/tool-lifecycle/recommendations/reconcile",
        headers=mut_hdr,
        json={"recommendation_id": rec_rej["recommendation_id"]},
    )
    assert reconc_rej.status_code == 200
    assert reconc_rej.json()["results"][0]["outcome"] == "rejected"
    assert reconc_rej.json()["results"][0]["grant_mutated"] is False
    assert _base_rev() == rev_after_pr
    # Same decision_id replay is idempotent with grant_mutated=False.
    rej_replay = stack["persona_client"].post(
        f"/api/personas/persona-p03-gov/tool-lifecycle/recommendations/{rec_rej['recommendation_id']}/execute",
        headers=mut_hdr,
        json={"decision_id": dec_rej, "request_id": req_rej["request_id"]},
    )
    assert rej_replay.status_code == 200
    assert rej_replay.json()["idempotent_replay"] is True
    assert rej_replay.json()["grant_mutated"] is False
    # Retrying with a DIFFERENT decision_id fails closed (409).
    rej_other = stack["persona_client"].post(
        f"/api/personas/persona-p03-gov/tool-lifecycle/recommendations/{rec_rej['recommendation_id']}/execute",
        headers=mut_hdr,
        json={"decision_id": dec_pend, "request_id": req_rej["request_id"]},
    )
    assert rej_other.status_code == 409
    assert rej_other.json()["detail"]["reason"] == "recommendation_already_rejected"

    # 4. Rejected replace recommendation: zero profile mutation even without canary.
    req_rrej, dec_rrej = _submit_tcr("pricing_run_analytics", "p03-rrej")
    _decide(dec_rrej, outcome="rejected", rationale="replace denied")
    rec_rrej = stack["persona_client"].post(
        "/api/personas/persona-p03-gov/tool-lifecycle/recommendations",
        headers={**mut_hdr, "Idempotency-Key": "p03-rec-rrej"},
        json={
            "action": "replace",
            "current_capability": "market_data_get_snapshot",
            "current_version": "1.0.0",
            "candidate_ref": "pricing_run_analytics@1.0.0",
            "scope": {"tenant_id": "tenant-alpha", "persona_id": "persona-p03-gov", "run_purpose": "daily_cycle"},
            "evidence_refs": ["work_ref:wk-rrej-1", "work_ref:wk-rrej-2"],
            "expected_effect": "Rejected replace check",
            "expected_profile_revision": rev_after_pr,
            "request_id": req_rrej["request_id"],
            "governance_decision_id": dec_rrej,
            "observed_work_count": 2,
        },
    ).json()
    reconc_rrej = stack["persona_client"].post(
        "/api/personas/persona-p03-gov/tool-lifecycle/recommendations/reconcile",
        headers=mut_hdr,
        json={"recommendation_id": rec_rrej["recommendation_id"]},
    )
    assert reconc_rrej.status_code == 200
    assert reconc_rrej.json()["results"][0]["status"] == "rejected"
    assert reconc_rrej.json()["results"][0]["grant_mutated"] is False
    assert _base_rev() == rev_after_pr

    # 5. Expired BEFORE apply: reconcile marks expired (grant_mutated=False); retries fail closed (409).
    req_exp1, dec_exp1 = _submit_tcr("research_run_backtest", "p03-exp1", dcs=["market_daily"], tool_version="1.0.1")
    _decide(
        dec_exp1,
        outcome="approved",
        ttl_seconds=30,
        grant_scope={
            "decision_kind": "tool_use_grant",
            "tenant_id": "tenant-alpha",
            "persona_id": "persona-p03-gov",
            "request_id": req_exp1["request_id"],
            "request_version": str(req_exp1["version"]),
            "content_digest": req_exp1["content_digest"],
            "run_purpose": "daily_cycle",
            "granted_tools": ["research_run_backtest"],
            "tool_version": "1.0.1",
            "schema_digest": RESEARCH_BACKTEST_SCHEMA_DIGEST,
            "server_id": "research-worker-gateway",
            "data_classes": ["market_daily"],
            "read_write_behavior": "read_only",
        },
    )
    rec_exp1 = stack["persona_client"].post(
        "/api/personas/persona-p03-gov/tool-lifecycle/recommendations",
        headers={**mut_hdr, "Idempotency-Key": "p03-rec-exp1"},
        json={
            "action": "propose_new_tool",
            "current_capability": "persona_memory_recall",
            "current_version": "1.0.0",
            "candidate_ref": "research_run_backtest@1.0.1",
            "scope": {"tenant_id": "tenant-alpha", "persona_id": "persona-p03-gov", "run_purpose": "daily_cycle"},
            "evidence_refs": ["hyp:p03-exp1"],
            "expected_effect": "Expired before apply check",
            "expected_profile_revision": rev_after_pr,
            "request_id": req_exp1["request_id"],
            "governance_decision_id": dec_exp1,
        },
    ).json()
    now_box[0] = now_box[0] + timedelta(seconds=60)
    reconc_exp1 = stack["persona_client"].post(
        "/api/personas/persona-p03-gov/tool-lifecycle/recommendations/reconcile",
        headers=mut_hdr,
        json={"recommendation_id": rec_exp1["recommendation_id"]},
    )
    assert reconc_exp1.status_code == 200
    assert reconc_exp1.json()["results"][0]["outcome"] == "expired"
    assert reconc_exp1.json()["results"][0]["grant_mutated"] is False
    retry_exp1 = stack["persona_client"].post(
        f"/api/personas/persona-p03-gov/tool-lifecycle/recommendations/{rec_exp1['recommendation_id']}/execute",
        headers=mut_hdr,
        json={"decision_id": dec_exp1, "request_id": req_exp1["request_id"]},
    )
    assert retry_exp1.status_code == 409
    assert retry_exp1.json()["detail"]["reason"] == "approval_expired"
    assert _base_rev() == rev_after_pr

    # 6. Expired AFTER apply (sync_now=False) BEFORE sync: reconcile tombstones pending revision!
    req_exp2, dec_exp2 = _submit_tcr("research_run_backtest", "p03-exp2", dcs=["governed_research"], tool_version="1.0.2")
    _decide(
        dec_exp2,
        outcome="approved",
        ttl_seconds=30,
        grant_scope={
            "decision_kind": "tool_use_grant",
            "tenant_id": "tenant-alpha",
            "persona_id": "persona-p03-gov",
            "request_id": req_exp2["request_id"],
            "request_version": str(req_exp2["version"]),
            "content_digest": req_exp2["content_digest"],
            "run_purpose": "daily_cycle",
            "granted_tools": ["research_run_backtest"],
            "tool_version": "1.0.2",
            "schema_digest": RESEARCH_BACKTEST_SCHEMA_DIGEST,
            "server_id": "research-worker-gateway",
            "data_classes": ["governed_research"],
            "read_write_behavior": "read_only",
        },
    )
    rec_exp2 = stack["persona_client"].post(
        "/api/personas/persona-p03-gov/tool-lifecycle/recommendations",
        headers={**mut_hdr, "Idempotency-Key": "p03-rec-exp2"},
        json={
            "action": "propose_new_tool",
            "current_capability": "persona_memory_recall",
            "current_version": "1.0.0",
            "candidate_ref": "research_run_backtest@1.0.2",
            "scope": {"tenant_id": "tenant-alpha", "persona_id": "persona-p03-gov", "run_purpose": "daily_cycle"},
            "evidence_refs": ["hyp:p03-exp2"],
            "expected_effect": "Expired after apply before sync check",
            "expected_profile_revision": rev_after_pr,
            "request_id": req_exp2["request_id"],
            "governance_decision_id": dec_exp2,
        },
    ).json()
    apply_only = stack["persona_client"].post(
        f"/api/personas/persona-p03-gov/tool-lifecycle/recommendations/{rec_exp2['recommendation_id']}/execute",
        headers=mut_hdr,
        json={"decision_id": dec_exp2, "request_id": req_exp2["request_id"], "sync_now": False},
    )
    assert apply_only.status_code == 200
    assert apply_only.json()["status"] == "applied_pending_sync"
    # Advance past expiry before sync!
    now_box[0] = now_box[0] + timedelta(seconds=60)
    reconc_exp2 = stack["persona_client"].post(
        "/api/personas/persona-p03-gov/tool-lifecycle/recommendations/reconcile",
        headers=mut_hdr,
        json={"recommendation_id": rec_exp2["recommendation_id"]},
    )
    assert reconc_exp2.status_code == 200
    assert reconc_exp2.json()["results"][0]["outcome"] == "expired"
    assert reconc_exp2.json()["results"][0]["grant_mutated"] is False
    prof_after_exp2 = stack["persona_client"].get(
        "/api/personas/persona-p03-gov/tool-profile", headers=read_hdr
    ).json()
    assert prof_after_exp2["active_revision"] == rev_after_pr
    assert prof_after_exp2["pending_revision"] is None
    assert dec_exp2 in prof_after_exp2["revoked_decisions"]
    assert "research_run_backtest" not in prof_after_exp2["active_grants"]

    # 7. End-to-end producer -> Governance tool_revoke approval -> reconcile -> active_grants stripped!
    meas_r = stack["persona_client"].post(
        "/api/personas/persona-p03-gov/tool-measurements/receipts",
        headers={**mut_hdr, "Idempotency-Key": "p03-e2e-rev-meas"},
        json={
            "receipts": [
                _make_p3a_receipt(
                    persona_id="persona-p03-gov",
                    tenant_id="tenant-alpha",
                    source_event_id="ev-e2e-rev-1",
                    attempt_id="att-e2e-rev-1",
                    work_ref="wk-e2e-rev-1",
                    tool_id="market_data_get_snapshot",
                    outcome="refused",
                    reason="denied",
                    status_code=403,
                    profile_revision=rev_after_pr,
                ),
                _make_p3a_receipt(
                    persona_id="persona-p03-gov",
                    tenant_id="tenant-alpha",
                    source_event_id="ev-e2e-rev-2",
                    attempt_id="att-e2e-rev-2",
                    work_ref="wk-e2e-rev-2",
                    tool_id="market_data_get_snapshot",
                    outcome="refused",
                    reason="denied",
                    status_code=403,
                    profile_revision=rev_after_pr,
                ),
            ]
        },
    )
    assert meas_r.status_code == 201, meas_r.text
    auto_rev_recs = [
        r for r in stack["persona_client"].get(
            "/api/personas/persona-p03-gov/tool-lifecycle/recommendations?action=revoke", headers=read_hdr
        ).json()["items"]
        if r["current_capability"] == "market_data_get_snapshot"
    ]
    assert len(auto_rev_recs) == 1
    assert auto_rev_recs[0]["status"] == "submitted"
    assert auto_rev_recs[0]["grant_mutated"] is False
    # While grant is still active in Governance, reconcile does NOT revoke it!
    reconc_active = stack["persona_client"].post(
        "/api/personas/persona-p03-gov/tool-lifecycle/recommendations/reconcile",
        headers=mut_hdr,
        json={"recommendation_id": auto_rev_recs[0]["recommendation_id"]},
    )
    assert reconc_active.status_code == 200
    assert reconc_active.json()["results"][0]["outcome"] == "pending_governance_revocation"
    assert reconc_active.json()["results"][0]["grant_mutated"] is False
    # Now Governance revokes the grant decision -> reconcile executes revocation!
    dec_md_obj = stack["gov_store"].get(g_md["decision_id"])
    gov_rev = stack["gov_client"].post(
        f"/api/governance/approvals/{g_md['decision_id']}/revoke",
        headers={"Authorization": f"Bearer {approver_tok}", "Idempotency-Key": "p03-gov-revoke-md"},
        json={"expected_version": dec_md_obj.version, "actor_id": "gov-approver-1", "actor_role": "risk_owner"},
    )
    assert gov_rev.status_code == 200, gov_rev.text
    reconc_rev = stack["persona_client"].post(
        "/api/personas/persona-p03-gov/tool-lifecycle/recommendations/reconcile",
        headers=mut_hdr,
        json={"recommendation_id": auto_rev_recs[0]["recommendation_id"]},
    )
    assert reconc_rev.status_code == 200
    assert reconc_rev.json()["results"][0]["status"] == "revoked"
    assert reconc_rev.json()["results"][0]["grant_mutated"] is True
    prof_final = stack["persona_client"].get(
        "/api/personas/persona-p03-gov/tool-profile", headers=read_hdr
    ).json()
    assert "market_data_get_snapshot" not in prof_final["active_grants"]
    assert "pricing_run_analytics" in prof_final["active_grants"]

    # 8. Bounded cap (> 50 recommendations) + restart persistence reload from disk.
    cur_rev_for_cap = prof_final["active_revision"]
    for i in range(55):
        cr = stack["persona_client"].post(
            "/api/personas/persona-p03-gov/tool-lifecycle/recommendations",
            headers={**mut_hdr, "Idempotency-Key": f"p03-cap-{i}"},
            json={
                "action": "retain",
                "current_capability": "persona_memory_recall",
                "current_version": "1.0.0",
                "scope": {"tenant_id": "tenant-alpha", "persona_id": "persona-p03-gov", "run_purpose": "daily_cycle"},
                "evidence_refs": [f"work_ref:wk-cap-{i}"],
                "expected_effect": f"Bounded cap verification #{i}",
                "expected_profile_revision": cur_rev_for_cap,
                "observed_work_count": 2,
            },
        )
        assert cr.status_code == 201, cr.text
    reloaded_owner = PersistentPersonaOwner(AtomicJsonRecordStore(tmp_path / "personas.json"))
    reloaded_persona = reloaded_owner.get("persona-p03-gov").model_dump(mode="json")
    reloaded_recs = reloaded_persona["metadata"]["tool_profile_state"]["lifecycle_recommendations"]
    assert len(reloaded_recs) == 50
    serialized_bytes = len(json.dumps(reloaded_recs, ensure_ascii=True, separators=(",", ":")).encode("utf-8"))
    assert serialized_bytes > 0
    assert serialized_bytes < 250_000


def test_p03_rejected_replace_terminal_cas_guards_late_canary_and_rebind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex finding #1: rejected replace cannot be overwritten by a late passing canary or rebound to decision B."""
    from services.persona.tool_lifecycle_governance import ToolLifecycleError

    stack = _build_stack(tmp_path, monkeypatch)
    stack["seed_persona"]("persona-p03-f1", "tenant-alpha")
    admin_tok = _mint_jwt(sub="persona-admin-1", roles=["persona.admin"], tenant_id="tenant-alpha")
    approver_tok = _mint_jwt(sub="gov-approver-1", roles=["risk_owner", "governance_committee"], tenant_id="tenant-alpha")
    reader_tok = _mint_jwt(sub="auditor-1", roles=["viewer"], tenant_id="tenant-alpha")
    mut_hdr = {"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha"}
    read_hdr = {"Authorization": f"Bearer {reader_tok}", "X-Tenant-Id": "tenant-alpha"}

    g_old = stack["grant_tool_e2e"](
        persona_id="persona-p03-f1",
        tenant_id="tenant-alpha",
        tool_name="market_data_get_snapshot",
        tool_version="1.0.0",
        schema_digest=MARKET_DATA_SCHEMA_DIGEST,
        server_id=MARKET_DATA_MCP_SERVER_ID,
        idem_suffix="p03-f1-old",
    )
    rev_r2 = g_old["revision_id"]

    # Request/decision A -> REJECTED in Governance.
    req_a_r = stack["persona_client"].post(
        "/api/personas/persona-p03-f1/tool-capability-requests",
        headers={**mut_hdr, "Idempotency-Key": "p03-f1-req-a"},
        json=stack["make_tcr_body"](
            persona_id="persona-p03-f1",
            tenant_id="tenant-alpha",
            tool_name="pricing_run_analytics",
            tool_version="1.0.0",
            dcs=["market_ohlcv"],
            idem_suffix="f1-a",
        ),
    )
    assert req_a_r.status_code in (200, 201), req_a_r.text
    req_a = req_a_r.json()
    dec_a = req_a["governance_decision_id"]
    dec_a_obj = stack["gov_store"].get(dec_a)
    assert stack["gov_client"].post(
        f"/api/governance/approvals/{dec_a}/decide",
        headers={"Authorization": f"Bearer {approver_tok}", "Idempotency-Key": "p03-f1-dec-a-rej"},
        json={
            "expected_version": dec_a_obj.version,
            "actor_id": "gov-approver-1",
            "actor_role": "risk_owner",
            "outcome": "rejected",
            "rationale": "replace A denied",
        },
    ).status_code == 200

    # Request/decision B -> APPROVED tool_replace for the same tool (distinct request/decision).
    g_b = stack["grant_tool_e2e"](
        persona_id="persona-p03-f1",
        tenant_id="tenant-alpha",
        tool_name="pricing_run_analytics",
        tool_version="1.0.1",
        schema_digest=PRICING_ANALYTICS_SCHEMA_DIGEST,
        server_id=PRICING_ANALYTICS_MCP_SERVER_ID,
        data_classes=["market_ohlcv"],
        decision_kind="tool_replace",
        extra_grant_scope={
            "replaces_tool": "market_data_get_snapshot",
            "replaces_version": "1.0.0",
            "replaces_decision_id": g_old["decision_id"],
        },
        idem_suffix="f1-b",
    )
    req_b = {"request_id": g_b["request_id"]}
    dec_b = g_b["decision_id"]
    assert req_b["request_id"] != req_a["request_id"]
    assert dec_b != dec_a

    rec = stack["persona_client"].post(
        "/api/personas/persona-p03-f1/tool-lifecycle/recommendations",
        headers={**mut_hdr, "Idempotency-Key": "p03-f1-rec-1"},
        json={
            "action": "replace",
            "current_capability": "market_data_get_snapshot",
            "current_version": "1.0.0",
            "candidate_ref": "pricing_run_analytics@1.0.0",
            "scope": {"tenant_id": "tenant-alpha", "persona_id": "persona-p03-f1", "run_purpose": "daily_cycle"},
            "evidence_refs": ["work_ref:wk-f1-1", "work_ref:wk-f1-2"],
            "expected_effect": "Replace bound to A",
            "expected_profile_revision": rev_r2,
            "request_id": req_a["request_id"],
            "governance_decision_id": dec_a,
            "observed_work_count": 2,
        },
    ).json()
    rec_id = rec["recommendation_id"]

    # Before terminal state, executing with mismatched B must fail closed (409).
    pre_mismatch = stack["persona_client"].post(
        f"/api/personas/persona-p03-f1/tool-lifecycle/recommendations/{rec_id}/execute",
        headers=mut_hdr,
        json={"decision_id": dec_b, "request_id": req_b["request_id"], "sync_now": True},
    )
    assert pre_mismatch.status_code == 409
    assert pre_mismatch.json()["detail"]["reason"] == "recommendation_request_binding_mismatch"

    pre_dec_mismatch = stack["persona_client"].post(
        f"/api/personas/persona-p03-f1/tool-lifecycle/recommendations/{rec_id}/execute",
        headers=mut_hdr,
        json={"decision_id": dec_b, "request_id": req_a["request_id"], "sync_now": True},
    )
    assert pre_dec_mismatch.status_code == 409
    assert pre_dec_mismatch.json()["detail"]["reason"] == "recommendation_decision_binding_mismatch"

    # Reconcile A -> terminal rejected.
    reconc_a = stack["persona_client"].post(
        "/api/personas/persona-p03-f1/tool-lifecycle/recommendations/reconcile",
        headers=mut_hdr,
        json={"recommendation_id": rec_id},
    )
    assert reconc_a.status_code == 200
    assert reconc_a.json()["results"][0]["outcome"] == "rejected"

    # Execute B after rejection -> 409.
    exec_b1 = stack["persona_client"].post(
        f"/api/personas/persona-p03-f1/tool-lifecycle/recommendations/{rec_id}/execute",
        headers=mut_hdr,
        json={"decision_id": dec_b, "request_id": req_b["request_id"], "sync_now": True},
    )
    assert exec_b1.status_code == 409
    assert exec_b1.json()["detail"]["reason"] == "recommendation_already_rejected"

    # Late passing canary MUST be rejected by CAS guard (409) and status must remain rejected.
    good_canary = run_replacement_canary_comparison(
        persona_id="persona-p03-f1",
        tenant_id="tenant-alpha",
        capability_snapshot={
            "effective_tools": ["market_data_get_snapshot", "pricing_run_analytics", "persona_memory_recall"],
            "tool_pins": {
                "market_data_get_snapshot": {"tool_version": "1.0.0"},
                "pricing_run_analytics": {"tool_version": "1.0.0"},
            },
            "profile_revision": rev_r2,
        },
        current_pin={
            "tool_id": "market_data_get_snapshot",
            "tool_version": "1.0.0",
            "schema_digest": MARKET_DATA_SCHEMA_DIGEST,
            "server_id": MARKET_DATA_MCP_SERVER_ID,
            "data_classes": ["market_ohlcv"],
            "read_write_behavior": "read_only",
            "egress_endpoints": ["internal://source-api"],
        },
        candidate_pin={
            "tool_id": "pricing_run_analytics",
            "tool_version": "1.0.1",
            "schema_digest": PRICING_ANALYTICS_SCHEMA_DIGEST,
            "server_id": PRICING_ANALYTICS_MCP_SERVER_ID,
            "data_classes": ["market_ohlcv"],
            "read_write_behavior": "read_only",
            "egress_endpoints": ["internal://source-api"],
        },
        frozen_input={"symbols": ["2330.TW"], "as_of": "2026-12-01T08:00:00Z"},
        invoke_current=lambda _t, _i: {"outcome_category": "success", "receipt_ref": "r-c", "replay_digest": "d-c"},
        invoke_candidate=lambda _t, _i: {"outcome_category": "success", "receipt_ref": "r-n", "replay_digest": "d-n"},
        repeats=2,
    )
    assert good_canary["status"] == "canary_passed"

    late_canary = stack["persona_client"].post(
        f"/api/personas/persona-p03-f1/tool-lifecycle/recommendations/{rec_id}/canary",
        headers=mut_hdr,
        json={"canary_result": good_canary},
    )
    assert late_canary.status_code == 409
    assert late_canary.json()["detail"]["reason"] == "recommendation_already_rejected"

    # Re-sending B after late canary still returns 409 and active_revision remains r2.
    exec_b2 = stack["persona_client"].post(
        f"/api/personas/persona-p03-f1/tool-lifecycle/recommendations/{rec_id}/execute",
        headers=mut_hdr,
        json={"decision_id": dec_b, "request_id": req_b["request_id"], "sync_now": True},
    )
    assert exec_b2.status_code == 409
    assert exec_b2.json()["detail"]["reason"] == "recommendation_already_rejected"

    # Direct CAS _persist_recommendation_update also refuses to overwrite terminal row.
    with pytest.raises(ToolLifecycleError) as exc_persist:
        stack["lifecycle_owner"]._persist_recommendation_update(
            persona_id="persona-p03-f1",
            recommendation_id=rec_id,
            decision_id=dec_b,
            request_id=req_b["request_id"],
            status="replaced",
            grant_mutated=True,
            decision_fact={"recorded": True, "governance_decision_id": dec_b},
            rev_fact={"submitted": True},
            rt_fact={"verified": True},
            actor_id="persona-admin-1",
        )
    assert exc_persist.value.status_code == 409
    assert exc_persist.value.reason == "recommendation_already_rejected"

    prof = stack["persona_client"].get("/api/personas/persona-p03-f1/tool-profile", headers=read_hdr).json()
    assert prof["active_revision"] == rev_r2
    assert "market_data_get_snapshot" in prof["active_grants"]
    assert "pricing_run_analytics" not in prof["active_grants"]
    rec_final = stack["persona_client"].get(
        f"/api/personas/persona-p03-f1/tool-lifecycle/recommendations/{rec_id}", headers=read_hdr
    ).json()
    assert rec_final["status"] == "rejected"
    assert rec_final["canary"] is None


def test_p03_revocation_transient_gateway_failure_preserves_local_revoke_and_retries_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex finding #2: transient Gateway sync failure during revoke stays retryable and syncs same safe revision."""
    stack = _build_stack(tmp_path, monkeypatch)
    stack["seed_persona"]("persona-p03-f2", "tenant-alpha")
    admin_tok = _mint_jwt(sub="persona-admin-1", roles=["persona.admin"], tenant_id="tenant-alpha")
    approver_tok = _mint_jwt(sub="gov-approver-1", roles=["risk_owner", "governance_committee"], tenant_id="tenant-alpha")
    reader_tok = _mint_jwt(sub="auditor-1", roles=["viewer"], tenant_id="tenant-alpha")
    mut_hdr = {"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha"}
    read_hdr = {"Authorization": f"Bearer {reader_tok}", "X-Tenant-Id": "tenant-alpha"}

    g_md = stack["grant_tool_e2e"](
        persona_id="persona-p03-f2",
        tenant_id="tenant-alpha",
        tool_name="market_data_get_snapshot",
        tool_version="1.0.0",
        schema_digest=MARKET_DATA_SCHEMA_DIGEST,
        server_id=MARKET_DATA_MCP_SERVER_ID,
        idem_suffix="p03-f2-md",
    )

    meas_r = stack["persona_client"].post(
        "/api/personas/persona-p03-f2/tool-measurements/receipts",
        headers={**mut_hdr, "Idempotency-Key": "p03-f2-meas"},
        json={
            "receipts": [
                _make_p3a_receipt(
                    persona_id="persona-p03-f2",
                    tenant_id="tenant-alpha",
                    source_event_id="ev-f2-1",
                    attempt_id="att-f2-1",
                    work_ref="wk-f2-1",
                    tool_id="market_data_get_snapshot",
                    outcome="refused",
                    reason="denied",
                    status_code=403,
                    profile_revision=g_md["revision_id"],
                ),
                _make_p3a_receipt(
                    persona_id="persona-p03-f2",
                    tenant_id="tenant-alpha",
                    source_event_id="ev-f2-2",
                    attempt_id="att-f2-2",
                    work_ref="wk-f2-2",
                    tool_id="market_data_get_snapshot",
                    outcome="refused",
                    reason="denied",
                    status_code=403,
                    profile_revision=g_md["revision_id"],
                ),
            ]
        },
    )
    assert meas_r.status_code == 201, meas_r.text
    rev_recs = stack["persona_client"].get(
        "/api/personas/persona-p03-f2/tool-lifecycle/recommendations?action=revoke", headers=read_hdr
    ).json()["items"]
    assert len(rev_recs) == 1
    rec_id = rev_recs[0]["recommendation_id"]

    dec_obj = stack["gov_store"].get(g_md["decision_id"])
    assert stack["gov_client"].post(
        f"/api/governance/approvals/{g_md['decision_id']}/revoke",
        headers={"Authorization": f"Bearer {approver_tok}", "Idempotency-Key": "p03-f2-gov-rev"},
        json={"expected_version": dec_obj.version, "actor_id": "gov-approver-1", "actor_role": "risk_owner"},
    ).status_code == 200

    orig_syncer = stack["profile_owner"]._gateway_syncer
    gw_calls = {"count": 0}

    def _flaky_revoke_syncer(persona_dict: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        gw_calls["count"] += 1
        if gw_calls["count"] == 1:
            raise RuntimeError("simulated_gateway_503_on_revoke")
        return orig_syncer(persona_dict, **kwargs)

    stack["profile_owner"]._gateway_syncer = _flaky_revoke_syncer

    # Reconcile #1: local revoke commits, Gateway call #1 fails -> revoked_pending_sync, gateway_verified=False.
    r1 = stack["persona_client"].post(
        "/api/personas/persona-p03-f2/tool-lifecycle/recommendations/reconcile",
        headers=mut_hdr,
        json={"recommendation_id": rec_id},
    )
    assert r1.status_code == 200, r1.text
    row1 = r1.json()["results"][0]
    assert row1["outcome"] == "retryable_error"
    assert row1["reason"] == "gateway_sync_unavailable"
    assert row1["status"] == "revoked_pending_sync"
    assert row1["grant_mutated"] is True
    assert row1["gateway_verified"] is False
    assert gw_calls["count"] == 1

    prof1 = stack["persona_client"].get("/api/personas/persona-p03-f2/tool-profile", headers=read_hdr).json()
    safe_rev_id = prof1["active_revision"]
    safe_rev_count = len(prof1["revisions"])
    assert "market_data_get_snapshot" not in prof1["active_grants"]
    rec1 = stack["persona_client"].get(
        f"/api/personas/persona-p03-f2/tool-lifecycle/recommendations/{rec_id}", headers=read_hdr
    ).json()
    assert rec1["status"] == "revoked_pending_sync"
    assert rec1["facts"]["runtime_readback_verified"]["gateway_verified"] is False

    # Reconcile #2: Gateway recovered -> syncs SAME safe revision (no new revision!), status=revoked, gateway_verified=True.
    r2 = stack["persona_client"].post(
        "/api/personas/persona-p03-f2/tool-lifecycle/recommendations/reconcile",
        headers=mut_hdr,
        json={"recommendation_id": rec_id},
    )
    assert r2.status_code == 200, r2.text
    row2 = r2.json()["results"][0]
    assert row2["outcome"] == "revoked"
    assert row2["status"] == "revoked"
    assert row2["grant_mutated"] is True
    assert gw_calls["count"] == 2

    prof2 = stack["persona_client"].get("/api/personas/persona-p03-f2/tool-profile", headers=read_hdr).json()
    assert prof2["active_revision"] == safe_rev_id
    assert len(prof2["revisions"]) == safe_rev_count
    assert "market_data_get_snapshot" not in prof2["active_grants"]
    rec2 = stack["persona_client"].get(
        f"/api/personas/persona-p03-f2/tool-lifecycle/recommendations/{rec_id}", headers=read_hdr
    ).json()
    assert rec2["status"] == "revoked"
    assert rec2["facts"]["runtime_readback_verified"]["verified"] is True
    assert rec2["facts"]["runtime_readback_verified"]["gateway_verified"] is True
    assert rec2["facts"]["runtime_readback_verified"]["effective_revision_id"] == safe_rev_id

    # Reconcile #3: now terminal -> already_terminal without calling Gateway again.
    r3 = stack["persona_client"].post(
        "/api/personas/persona-p03-f2/tool-lifecycle/recommendations/reconcile",
        headers=mut_hdr,
        json={"recommendation_id": rec_id},
    )
    assert r3.status_code == 200, r3.text
    assert r3.json()["results"][0]["outcome"] == "already_terminal"
    assert gw_calls["count"] == 2


def test_p03_producer_over_16_works_idempotency_and_failure_traceable_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex finding #3: >16 works never hit idempotency_conflict and revoke refs retain triggering failures."""
    now_box = [_t0()]
    stack = _build_stack(tmp_path, monkeypatch, clock=now_box)
    stack["seed_persona"]("persona-p03-f3", "tenant-alpha")
    admin_tok = _mint_jwt(sub="persona-admin-1", roles=["persona.admin"], tenant_id="tenant-alpha")
    reader_tok = _mint_jwt(sub="auditor-1", roles=["viewer"], tenant_id="tenant-alpha")
    mut_hdr = {"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha"}
    read_hdr = {"Authorization": f"Bearer {reader_tok}", "X-Tenant-Id": "tenant-alpha"}

    g_md = stack["grant_tool_e2e"](
        persona_id="persona-p03-f3",
        tenant_id="tenant-alpha",
        tool_name="market_data_get_snapshot",
        tool_version="1.0.0",
        schema_digest=MARKET_DATA_SCHEMA_DIGEST,
        server_id=MARKET_DATA_MCP_SERVER_ID,
        idem_suffix="p03-f3-md",
    )
    rev_id = g_md["revision_id"]

    # 16 successful works z00..z15 (same frozen clock!).
    z_receipts = [
        _make_p3a_receipt(
            persona_id="persona-p03-f3",
            tenant_id="tenant-alpha",
            source_event_id=f"ev-z{i:02d}",
            attempt_id=f"att-z{i:02d}",
            work_ref=f"z{i:02d}",
            tool_id="market_data_get_snapshot",
            outcome="ok",
            profile_revision=rev_id,
        )
        for i in range(16)
    ]
    r_z = stack["persona_client"].post(
        "/api/personas/persona-p03-f3/tool-measurements/receipts",
        headers={**mut_hdr, "Idempotency-Key": "p03-f3-z"},
        json={"receipts": z_receipts},
    )
    assert r_z.status_code == 201, r_z.text

    # Add 17th successful work a0 (lexicographically before z00..z15) -> must NOT raise idempotency_conflict.
    r_a0 = stack["persona_client"].post(
        "/api/personas/persona-p03-f3/tool-measurements/receipts",
        headers={**mut_hdr, "Idempotency-Key": "p03-f3-a0"},
        json={
            "receipts": [
                _make_p3a_receipt(
                    persona_id="persona-p03-f3",
                    tenant_id="tenant-alpha",
                    source_event_id="ev-a0",
                    attempt_id="att-a0",
                    work_ref="a0",
                    tool_id="market_data_get_snapshot",
                    outcome="ok",
                    profile_revision=rev_id,
                )
            ]
        },
    )
    assert r_a0.status_code == 201, r_a0.text

    # Direct recomputation on same 17 works must replay cleanly with zero idempotency_conflict.
    re_17 = stack["lifecycle_owner"].produce_recommendations_from_measurements(
        persona_id="persona-p03-f3",
        tenant_id="tenant-alpha",
        actor_id="persona-cycle-controller",
    )
    assert re_17["produced_count"] == 0
    assert re_17["replayed_count"] >= 1
    retain_17 = [
        r for r in stack["persona_client"].get(
            "/api/personas/persona-p03-f3/tool-lifecycle/recommendations?action=retain", headers=read_hdr
        ).json()["items"]
        if r["observed_work_count"] == 17
    ]
    assert len(retain_17) == 1
    assert "17/17" in retain_17[0]["expected_effect"]
    assert len(retain_17[0]["evidence_refs"]) == 16

    # Add 2 refused works a1, a2 (both lexicographically before z00..z15) -> 2/19 revoke with both failures cited.
    r_fail = stack["persona_client"].post(
        "/api/personas/persona-p03-f3/tool-measurements/receipts",
        headers={**mut_hdr, "Idempotency-Key": "p03-f3-afail"},
        json={
            "receipts": [
                _make_p3a_receipt(
                    persona_id="persona-p03-f3",
                    tenant_id="tenant-alpha",
                    source_event_id="ev-a1",
                    attempt_id="att-a1",
                    work_ref="a1",
                    tool_id="market_data_get_snapshot",
                    outcome="refused",
                    reason="denied",
                    status_code=403,
                    profile_revision=rev_id,
                ),
                _make_p3a_receipt(
                    persona_id="persona-p03-f3",
                    tenant_id="tenant-alpha",
                    source_event_id="ev-a2",
                    attempt_id="att-a2",
                    work_ref="a2",
                    tool_id="market_data_get_snapshot",
                    outcome="refused",
                    reason="denied",
                    status_code=403,
                    profile_revision=rev_id,
                ),
            ]
        },
    )
    assert r_fail.status_code == 201, r_fail.text

    rev_items = stack["persona_client"].get(
        "/api/personas/persona-p03-f3/tool-lifecycle/recommendations?action=revoke", headers=read_hdr
    ).json()["items"]
    assert len(rev_items) == 1
    rev_rec = rev_items[0]
    assert rev_rec["observed_work_count"] == 19
    assert "2/19" in rev_rec["expected_effect"]
    assert len(rev_rec["evidence_refs"]) == 16
    assert "work_ref:a1" in rev_rec["evidence_refs"]
    assert "work_ref:a2" in rev_rec["evidence_refs"]

    # Replay on same 19 works creates zero duplicates and raises no conflict.
    re_19 = stack["lifecycle_owner"].produce_recommendations_from_measurements(
        persona_id="persona-p03-f3",
        tenant_id="tenant-alpha",
        actor_id="persona-cycle-controller",
    )
    assert re_19["produced_count"] == 0
    assert re_19["replayed_count"] >= 1


def test_p03_mixed_real_and_simulated_receipts_exclude_simulation_before_work_eval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex re-review #2: exclude simulated receipts before deriving terminal state, tool, and version."""
    stack = _build_stack(tmp_path, monkeypatch)
    stack["seed_persona"]("persona-p03-r2", "tenant-alpha")
    admin_tok = _mint_jwt(sub="persona-admin-1", roles=["persona.admin"], tenant_id="tenant-alpha")
    reader_tok = _mint_jwt(sub="auditor-1", roles=["viewer"], tenant_id="tenant-alpha")
    mut_hdr = {"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha"}
    read_hdr = {"Authorization": f"Bearer {reader_tok}", "X-Tenant-Id": "tenant-alpha"}

    g_md = stack["grant_tool_e2e"](
        persona_id="persona-p03-r2",
        tenant_id="tenant-alpha",
        tool_name="market_data_get_snapshot",
        tool_version="1.0.0",
        schema_digest=MARKET_DATA_SCHEMA_DIGEST,
        server_id=MARKET_DATA_MCP_SERVER_ID,
        idem_suffix="p03-r2-md",
    )
    rev_id = g_md["revision_id"]

    # Two works each with REAL pending + sim-harness refused -> must NOT generate revoke!
    mix_pending = stack["persona_client"].post(
        "/api/personas/persona-p03-r2/tool-measurements/receipts",
        headers={**mut_hdr, "Idempotency-Key": "p03-r2-pend-sim"},
        json={
            "receipts": [
                _make_p3a_receipt(
                    persona_id="persona-p03-r2",
                    tenant_id="tenant-alpha",
                    source_event_id="ev-r2-real-p1",
                    attempt_id="att-r2-real-p1",
                    work_ref="wk-r2-mix-1",
                    tool_id="market_data_get_snapshot",
                    tool_version="1.0.0",
                    outcome="pending",
                    profile_revision=rev_id,
                ),
                _make_p3a_receipt(
                    persona_id="persona-p03-r2",
                    tenant_id="tenant-alpha",
                    source_event_id="ev-r2-sim-r1",
                    attempt_id="att-r2-sim-r1",
                    work_ref="wk-r2-mix-1",
                    tool_id="market_data_get_snapshot",
                    tool_version="9.9.9",
                    outcome="refused",
                    reason="sim_denied",
                    status_code=403,
                    producer="sim-harness",
                    profile_revision=rev_id,
                ),
                _make_p3a_receipt(
                    persona_id="persona-p03-r2",
                    tenant_id="tenant-alpha",
                    source_event_id="ev-r2-real-p2",
                    attempt_id="att-r2-real-p2",
                    work_ref="wk-r2-mix-2",
                    tool_id="market_data_get_snapshot",
                    tool_version="1.0.0",
                    outcome="pending",
                    profile_revision=rev_id,
                ),
                _make_p3a_receipt(
                    persona_id="persona-p03-r2",
                    tenant_id="tenant-alpha",
                    source_event_id="ev-r2-sim-r2",
                    attempt_id="att-r2-sim-r2",
                    work_ref="wk-r2-mix-2",
                    tool_id="market_data_get_snapshot",
                    tool_version="9.9.9",
                    outcome="refused",
                    reason="sim_denied",
                    status_code=403,
                    producer="sim-harness",
                    profile_revision=rev_id,
                ),
            ]
        },
    )
    assert mix_pending.status_code == 201, mix_pending.text
    recs_after_pend = stack["persona_client"].get(
        "/api/personas/persona-p03-r2/tool-lifecycle/recommendations", headers=read_hdr
    ).json()["items"]
    assert recs_after_pend == []

    # Two works each with REAL refused (v1.0.0) + sim-harness ok (v9.9.9, different tool) ->
    # simulation excluded first, so revoke IS generated for real tool/version 1.0.0!
    mix_real_fail = stack["persona_client"].post(
        "/api/personas/persona-p03-r2/tool-measurements/receipts",
        headers={**mut_hdr, "Idempotency-Key": "p03-r2-fail-sim"},
        json={
            "receipts": [
                _make_p3a_receipt(
                    persona_id="persona-p03-r2",
                    tenant_id="tenant-alpha",
                    source_event_id="ev-r2-real-f1",
                    attempt_id="att-r2-real-f1",
                    work_ref="wk-r2-rf-1",
                    tool_id="market_data_get_snapshot",
                    tool_version="1.0.0",
                    outcome="refused",
                    reason="denied",
                    status_code=403,
                    profile_revision=rev_id,
                ),
                _make_p3a_receipt(
                    persona_id="persona-p03-r2",
                    tenant_id="tenant-alpha",
                    source_event_id="ev-r2-sim-ok1",
                    attempt_id="att-r2-sim-ok1",
                    work_ref="wk-r2-rf-1",
                    tool_id="pricing_run_analytics",
                    tool_version="9.9.9",
                    outcome="ok",
                    producer="sim-harness",
                    profile_revision=rev_id,
                ),
                _make_p3a_receipt(
                    persona_id="persona-p03-r2",
                    tenant_id="tenant-alpha",
                    source_event_id="ev-r2-real-f2",
                    attempt_id="att-r2-real-f2",
                    work_ref="wk-r2-rf-2",
                    tool_id="market_data_get_snapshot",
                    tool_version="1.0.0",
                    outcome="refused",
                    reason="denied",
                    status_code=403,
                    profile_revision=rev_id,
                ),
                _make_p3a_receipt(
                    persona_id="persona-p03-r2",
                    tenant_id="tenant-alpha",
                    source_event_id="ev-r2-sim-ok2",
                    attempt_id="att-r2-sim-ok2",
                    work_ref="wk-r2-rf-2",
                    tool_id="pricing_run_analytics",
                    tool_version="9.9.9",
                    outcome="ok",
                    producer="sim-harness",
                    profile_revision=rev_id,
                ),
            ]
        },
    )
    assert mix_real_fail.status_code == 201, mix_real_fail.text
    rev_recs = stack["persona_client"].get(
        "/api/personas/persona-p03-r2/tool-lifecycle/recommendations?action=revoke", headers=read_hdr
    ).json()["items"]
    assert len(rev_recs) == 1
    assert rev_recs[0]["current_capability"] == "market_data_get_snapshot"
    assert rev_recs[0]["current_version"] == "1.0.0"
    assert sorted(rev_recs[0]["evidence_refs"]) == ["work_ref:wk-r2-rf-1", "work_ref:wk-r2-rf-2"]


def test_p03_multi_tool_work_evidence_scope_verifies_effective_work_and_rejects_cross_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex re-review #3: multi-tool work verifies work_ref against effective work without receipt overwrite."""
    stack = _build_stack(tmp_path, monkeypatch)
    stack["seed_persona"]("persona-p03-r3", "tenant-alpha")
    admin_tok = _mint_jwt(sub="persona-admin-1", roles=["persona.admin"], tenant_id="tenant-alpha")
    reader_tok = _mint_jwt(sub="auditor-1", roles=["viewer"], tenant_id="tenant-alpha")
    mut_hdr = {"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha"}
    read_hdr = {"Authorization": f"Bearer {reader_tok}", "X-Tenant-Id": "tenant-alpha"}

    g_md = stack["grant_tool_e2e"](
        persona_id="persona-p03-r3",
        tenant_id="tenant-alpha",
        tool_name="market_data_get_snapshot",
        tool_version="1.0.0",
        schema_digest=MARKET_DATA_SCHEMA_DIGEST,
        server_id=MARKET_DATA_MCP_SERVER_ID,
        idem_suffix="p03-r3-md",
    )
    g_pr = stack["grant_tool_e2e"](
        persona_id="persona-p03-r3",
        tenant_id="tenant-alpha",
        tool_name="pricing_run_analytics",
        tool_version="2.0.0",
        schema_digest=PRICING_ANALYTICS_SCHEMA_DIGEST,
        server_id=PRICING_ANALYTICS_MCP_SERVER_ID,
        idem_suffix="p03-r3-pr",
    )
    rev_id = g_pr["revision_id"]

    # wa: market_data ok FIRST, then pricing refused LAST; wb: market_data ok.
    resp = stack["persona_client"].post(
        "/api/personas/persona-p03-r3/tool-measurements/receipts",
        headers={**mut_hdr, "Idempotency-Key": "p03-r3-multi"},
        json={
            "receipts": [
                _make_p3a_receipt(
                    persona_id="persona-p03-r3",
                    tenant_id="tenant-alpha",
                    source_event_id="ev-r3-wa-md",
                    attempt_id="att-r3-wa-md",
                    work_ref="wa",
                    tool_id="market_data_get_snapshot",
                    tool_version="1.0.0",
                    outcome="ok",
                    profile_revision=rev_id,
                ),
                _make_p3a_receipt(
                    persona_id="persona-p03-r3",
                    tenant_id="tenant-alpha",
                    source_event_id="ev-r3-wa-pr",
                    attempt_id="att-r3-wa-pr",
                    work_ref="wa",
                    tool_id="pricing_run_analytics",
                    tool_version="2.0.0",
                    outcome="refused",
                    reason="denied",
                    status_code=403,
                    profile_revision=rev_id,
                ),
                _make_p3a_receipt(
                    persona_id="persona-p03-r3",
                    tenant_id="tenant-alpha",
                    source_event_id="ev-r3-wb-md",
                    attempt_id="att-r3-wb-md",
                    work_ref="wb",
                    tool_id="market_data_get_snapshot",
                    tool_version="1.0.0",
                    outcome="ok",
                    profile_revision=rev_id,
                ),
            ]
        },
    )
    assert resp.status_code == 201, resp.text

    retain_recs = stack["persona_client"].get(
        "/api/personas/persona-p03-r3/tool-lifecycle/recommendations?action=retain", headers=read_hdr
    ).json()["items"]
    assert len(retain_recs) == 1
    assert retain_recs[0]["current_capability"] == "market_data_get_snapshot"
    assert sorted(retain_recs[0]["evidence_refs"]) == ["work_ref:wa", "work_ref:wb"]

    # Cross-tool: citing work_ref:wa (effective market_data) for pricing -> 422 evidence_scope_mismatch.
    cross_work = stack["persona_client"].post(
        "/api/personas/persona-p03-r3/tool-lifecycle/recommendations",
        headers={**mut_hdr, "Idempotency-Key": "p03-r3-cross-work"},
        json={
            "action": "disable",
            "current_capability": "pricing_run_analytics",
            "current_version": "2.0.0",
            "scope": {"tenant_id": "tenant-alpha", "persona_id": "persona-p03-r3", "run_purpose": "daily_cycle"},
            "evidence_refs": ["work_ref:wa"],
            "expected_effect": "Cross-tool work ref must fail closed",
            "expected_profile_revision": rev_id,
            "observed_work_count": 2,
        },
    )
    assert cross_work.status_code == 422
    assert cross_work.json()["detail"]["reason"] == "evidence_scope_mismatch"

    # Cross-tool: citing pricing's source_event_id for market_data -> 422 evidence_scope_mismatch.
    cross_ev = stack["persona_client"].post(
        "/api/personas/persona-p03-r3/tool-lifecycle/recommendations",
        headers={**mut_hdr, "Idempotency-Key": "p03-r3-cross-ev"},
        json={
            "action": "disable",
            "current_capability": "market_data_get_snapshot",
            "current_version": "1.0.0",
            "scope": {"tenant_id": "tenant-alpha", "persona_id": "persona-p03-r3", "run_purpose": "daily_cycle"},
            "evidence_refs": ["source_event_id:ev-r3-wa-pr"],
            "expected_effect": "Cross-tool source event ref must fail closed",
            "expected_profile_revision": rev_id,
            "observed_work_count": 2,
        },
    )
    assert cross_ev.status_code == 422
    assert cross_ev.json()["detail"]["reason"] == "evidence_scope_mismatch"


def test_p03_producer_backfills_idempotently_on_deduplicated_receipt_and_replay_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex re-review #4: deduplicated receipt & replay retries idempotently backfill recommendations."""
    from services.persona.tool_lifecycle_governance import ToolLifecycleError

    stack = _build_stack(tmp_path, monkeypatch)
    stack["seed_persona"]("persona-p03-r4", "tenant-alpha")
    admin_tok = _mint_jwt(sub="persona-admin-1", roles=["persona.admin"], tenant_id="tenant-alpha")
    reader_tok = _mint_jwt(sub="auditor-1", roles=["viewer"], tenant_id="tenant-alpha")
    mut_hdr = {"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha"}
    read_hdr = {"Authorization": f"Bearer {reader_tok}", "X-Tenant-Id": "tenant-alpha"}

    g_md = stack["grant_tool_e2e"](
        persona_id="persona-p03-r4",
        tenant_id="tenant-alpha",
        tool_name="market_data_get_snapshot",
        tool_version="1.0.0",
        schema_digest=MARKET_DATA_SCHEMA_DIGEST,
        server_id=MARKET_DATA_MCP_SERVER_ID,
        idem_suffix="p03-r4-md",
    )
    rev_id = g_md["revision_id"]

    # Part A: receipt commit hits one-shot concurrent_lifecycle_update; retry (deduplicated=2) backfills revoke.
    orig_produce = stack["lifecycle_owner"].produce_recommendations_from_measurements
    inject = {"remaining": 1}

    def _flaky_produce(**kwargs: Any) -> dict[str, Any]:
        if inject["remaining"] > 0:
            inject["remaining"] -= 1
            raise ToolLifecycleError("concurrent_lifecycle_update", 409)
        return orig_produce(**kwargs)

    stack["lifecycle_owner"].produce_recommendations_from_measurements = _flaky_produce

    refused_payload = {
        "receipts": [
            _make_p3a_receipt(
                persona_id="persona-p03-r4",
                tenant_id="tenant-alpha",
                source_event_id="ev-r4-f1",
                attempt_id="att-r4-f1",
                work_ref="wk-r4-1",
                tool_id="market_data_get_snapshot",
                outcome="refused",
                reason="denied",
                status_code=403,
                profile_revision=rev_id,
            ),
            _make_p3a_receipt(
                persona_id="persona-p03-r4",
                tenant_id="tenant-alpha",
                source_event_id="ev-r4-f2",
                attempt_id="att-r4-f2",
                work_ref="wk-r4-2",
                tool_id="market_data_get_snapshot",
                outcome="refused",
                reason="denied",
                status_code=403,
                profile_revision=rev_id,
            ),
        ]
    }
    first_post = stack["persona_client"].post(
        "/api/personas/persona-p03-r4/tool-measurements/receipts",
        headers={**mut_hdr, "Idempotency-Key": "p03-r4-rec-1"},
        json=refused_payload,
    )
    assert first_post.status_code == 201, first_post.text
    assert first_post.json()["added"] == 2
    assert stack["persona_client"].get(
        "/api/personas/persona-p03-r4/tool-lifecycle/recommendations", headers=read_hdr
    ).json()["items"] == []

    # Retry exact same 2 receipts -> deduplicated=2, revoke recommendation backfilled!
    second_post = stack["persona_client"].post(
        "/api/personas/persona-p03-r4/tool-measurements/receipts",
        headers={**mut_hdr, "Idempotency-Key": "p03-r4-rec-2"},
        json=refused_payload,
    )
    assert second_post.status_code == 200, second_post.text
    assert second_post.json()["added"] == 0
    assert second_post.json()["deduplicated"] == 2
    recs_after_retry = stack["persona_client"].get(
        "/api/personas/persona-p03-r4/tool-lifecycle/recommendations?action=revoke", headers=read_hdr
    ).json()["items"]
    assert len(recs_after_retry) == 1

    # Third retry -> still exactly 1 recommendation (zero duplicates).
    third_post = stack["persona_client"].post(
        "/api/personas/persona-p03-r4/tool-measurements/receipts",
        headers={**mut_hdr, "Idempotency-Key": "p03-r4-rec-3"},
        json=refused_payload,
    )
    assert third_post.status_code == 200
    assert len(
        stack["persona_client"].get(
            "/api/personas/persona-p03-r4/tool-lifecycle/recommendations?action=revoke", headers=read_hdr
        ).json()["items"]
    ) == 1

    # Part B: replay receipt commit hits one-shot concurrent_lifecycle_update; deduplicated=True retry backfills revoke.
    g_pr = stack["grant_tool_e2e"](
        persona_id="persona-p03-r4",
        tenant_id="tenant-alpha",
        tool_name="pricing_run_analytics",
        tool_version="1.0.0",
        schema_digest=PRICING_ANALYTICS_SCHEMA_DIGEST,
        server_id=PRICING_ANALYTICS_MCP_SERVER_ID,
        idem_suffix="p03-r4-pr",
    )
    rev_id2 = g_pr["revision_id"]
    ok_pr = stack["persona_client"].post(
        "/api/personas/persona-p03-r4/tool-measurements/receipts",
        headers={**mut_hdr, "Idempotency-Key": "p03-r4-pr-ok"},
        json={
            "receipts": [
                _make_p3a_receipt(
                    persona_id="persona-p03-r4",
                    tenant_id="tenant-alpha",
                    source_event_id="ev-r4-pr-1",
                    attempt_id="att-r4-pr-1",
                    work_ref="wk-r4-pr-1",
                    tool_id="pricing_run_analytics",
                    outcome="ok",
                    profile_revision=rev_id2,
                ),
                _make_p3a_receipt(
                    persona_id="persona-p03-r4",
                    tenant_id="tenant-alpha",
                    source_event_id="ev-r4-pr-2",
                    attempt_id="att-r4-pr-2",
                    work_ref="wk-r4-pr-2",
                    tool_id="pricing_run_analytics",
                    outcome="ok",
                    profile_revision=rev_id2,
                ),
            ]
        },
    )
    assert ok_pr.status_code == 201, ok_pr.text

    rp1 = stack["persona_client"].post(
        "/api/personas/persona-p03-r4/tool-measurements/replays",
        headers={**mut_hdr, "Idempotency-Key": "p03-r4-rp-1"},
        json={
            "replay_receipt": {
                "replay_receipt_id": "rp-r4-1",
                "original_attempt_id": "att-r4-pr-1",
                "original_source_event_id": "ev-r4-pr-1",
                "work_ref": "wk-r4-pr-1",
                "tenant_id": "tenant-alpha",
                "persona_id": "persona-p03-r4",
                "verifier": "independent-replay-verifier",
                "status": "diverged",
            }
        },
    )
    assert rp1.status_code == 201, rp1.text

    inject["remaining"] = 1
    rp2_payload = {
        "replay_receipt": {
            "replay_receipt_id": "rp-r4-2",
            "original_attempt_id": "att-r4-pr-2",
            "original_source_event_id": "ev-r4-pr-2",
            "work_ref": "wk-r4-pr-2",
            "tenant_id": "tenant-alpha",
            "persona_id": "persona-p03-r4",
            "verifier": "independent-replay-verifier",
            "status": "diverged",
        }
    }
    rp2_first = stack["persona_client"].post(
        "/api/personas/persona-p03-r4/tool-measurements/replays",
        headers={**mut_hdr, "Idempotency-Key": "p03-r4-rp-2a"},
        json=rp2_payload,
    )
    assert rp2_first.status_code == 201, rp2_first.text
    assert rp2_first.json()["deduplicated"] is False
    pr_rev_before = [
        r for r in stack["persona_client"].get(
            "/api/personas/persona-p03-r4/tool-lifecycle/recommendations?action=revoke", headers=read_hdr
        ).json()["items"]
        if r["current_capability"] == "pricing_run_analytics"
    ]
    assert pr_rev_before == []

    # Deduplicated replay retry -> backfills pricing revoke recommendation!
    rp2_retry = stack["persona_client"].post(
        "/api/personas/persona-p03-r4/tool-measurements/replays",
        headers={**mut_hdr, "Idempotency-Key": "p03-r4-rp-2b"},
        json=rp2_payload,
    )
    assert rp2_retry.status_code == 200, rp2_retry.text
    assert rp2_retry.json()["deduplicated"] is True
    pr_rev_after = [
        r for r in stack["persona_client"].get(
            "/api/personas/persona-p03-r4/tool-lifecycle/recommendations?action=revoke", headers=read_hdr
        ).json()["items"]
        if r["current_capability"] == "pricing_run_analytics"
    ]
    assert len(pr_rev_after) == 1


def test_p03_owner_reconcile_triggers_without_manual_reconcile_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex re-review #5: existing owner paths trigger reconcile_governance_decisions without manual /reconcile POST."""
    now_box = [_t0()]
    stack = _build_stack(tmp_path, monkeypatch, clock=now_box)
    stack["seed_persona"]("persona-p03-r5", "tenant-alpha")
    admin_tok = _mint_jwt(sub="persona-admin-1", roles=["persona.admin"], tenant_id="tenant-alpha")
    approver_tok = _mint_jwt(sub="gov-approver-1", roles=["risk_owner", "governance_committee"], tenant_id="tenant-alpha")
    reader_tok = _mint_jwt(sub="auditor-1", roles=["viewer"], tenant_id="tenant-alpha")
    mut_hdr = {"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha"}
    read_hdr = {"Authorization": f"Bearer {reader_tok}", "X-Tenant-Id": "tenant-alpha"}

    def _submit_tcr(tool_name: str, idem: str, dcs: list[str] | None = None, tool_version: str = "1.0.0") -> tuple[dict[str, Any], str]:
        resp = stack["persona_client"].post(
            "/api/personas/persona-p03-r5/tool-capability-requests",
            headers={**mut_hdr, "Idempotency-Key": idem},
            json=stack["make_tcr_body"](
                persona_id="persona-p03-r5",
                tenant_id="tenant-alpha",
                tool_name=tool_name,
                tool_version=tool_version,
                dcs=dcs or ["market_daily", "governed_research"],
                idem_suffix=idem,
            ),
        )
        assert resp.status_code in (200, 201), resp.text
        data = resp.json()
        return data, data["governance_decision_id"]

    def _decide(dec_id: str, *, outcome: str, grant_scope: dict[str, Any] | None = None, ttl_seconds: int = 3600) -> None:
        dec_obj = stack["gov_store"].get(dec_id)
        payload: dict[str, Any] = {
            "expected_version": dec_obj.version,
            "actor_id": "gov-approver-1",
            "actor_role": "risk_owner",
            "outcome": outcome,
            "rationale": "auto-reconcile replay",
        }
        if outcome == "approved":
            payload["expires_at"] = (now_box[0] + timedelta(seconds=ttl_seconds)).isoformat().replace("+00:00", "Z")
            if grant_scope is not None:
                payload["grant_scope"] = grant_scope
        r = stack["gov_client"].post(
            f"/api/governance/approvals/{dec_id}/decide",
            headers={"Authorization": f"Bearer {approver_tok}", "Idempotency-Key": f"idem-r5-{dec_id}-{outcome}"},
            json=payload,
        )
        assert r.status_code == 200, r.text

    def _cur_rev() -> str:
        return stack["persona_client"].get(
            "/api/personas/persona-p03-r5/tool-profile", headers=read_hdr
        ).json()["active_revision"]

    g_md = stack["grant_tool_e2e"](
        persona_id="persona-p03-r5",
        tenant_id="tenant-alpha",
        tool_name="market_data_get_snapshot",
        tool_version="1.0.0",
        schema_digest=MARKET_DATA_SCHEMA_DIGEST,
        server_id=MARKET_DATA_MCP_SERVER_ID,
        idem_suffix="p03-r5-md",
    )

    # 1. Producer emits revoke recommendation via /tool-measurements/receipts.
    meas_r = stack["persona_client"].post(
        "/api/personas/persona-p03-r5/tool-measurements/receipts",
        headers={**mut_hdr, "Idempotency-Key": "p03-r5-meas-rev"},
        json={
            "receipts": [
                _make_p3a_receipt(
                    persona_id="persona-p03-r5",
                    tenant_id="tenant-alpha",
                    source_event_id="ev-r5-rev-1",
                    attempt_id="att-r5-rev-1",
                    work_ref="wk-r5-rev-1",
                    tool_id="market_data_get_snapshot",
                    outcome="refused",
                    reason="denied",
                    status_code=403,
                    profile_revision=g_md["revision_id"],
                ),
                _make_p3a_receipt(
                    persona_id="persona-p03-r5",
                    tenant_id="tenant-alpha",
                    source_event_id="ev-r5-rev-2",
                    attempt_id="att-r5-rev-2",
                    work_ref="wk-r5-rev-2",
                    tool_id="market_data_get_snapshot",
                    outcome="refused",
                    reason="denied",
                    status_code=403,
                    profile_revision=g_md["revision_id"],
                ),
            ]
        },
    )
    assert meas_r.status_code == 201, meas_r.text
    rev_rec = stack["persona_client"].get(
        "/api/personas/persona-p03-r5/tool-lifecycle/recommendations?action=revoke", headers=read_hdr
    ).json()["items"][0]
    assert rev_rec["status"] == "submitted"
    assert rev_rec["grant_mutated"] is False

    # 2. Existing retry-pending route (called by persona_cycle_controller.py:2916) leaves active grant untouched.
    rp_active = stack["persona_client"].post(
        "/api/personas/persona-p03-r5/tool-capability-requests/retry-pending",
        headers=mut_hdr,
    )
    assert rp_active.status_code == 200
    assert "market_data_get_snapshot" in stack["persona_client"].get(
        "/api/personas/persona-p03-r5/tool-profile", headers=read_hdr
    ).json()["active_grants"]

    # 3. Governance revokes market_data -> retry-pending reconciles WITHOUT calling /reconcile!
    dec_md_obj = stack["gov_store"].get(g_md["decision_id"])
    assert stack["gov_client"].post(
        f"/api/governance/approvals/{g_md['decision_id']}/revoke",
        headers={"Authorization": f"Bearer {approver_tok}", "Idempotency-Key": "p03-r5-gov-rev"},
        json={"expected_version": dec_md_obj.version, "actor_id": "gov-approver-1", "actor_role": "risk_owner"},
    ).status_code == 200
    rp_rev = stack["persona_client"].post(
        "/api/personas/persona-p03-r5/tool-capability-requests/retry-pending",
        headers=mut_hdr,
    )
    assert rp_rev.status_code == 200
    rev_rec_after = stack["persona_client"].get(
        f"/api/personas/persona-p03-r5/tool-lifecycle/recommendations/{rev_rec['recommendation_id']}", headers=read_hdr
    ).json()
    assert rev_rec_after["status"] == "revoked"
    assert rev_rec_after["facts"]["runtime_readback_verified"]["gateway_verified"] is True
    prof_after_rev = stack["persona_client"].get(
        "/api/personas/persona-p03-r5/tool-profile", headers=read_hdr
    ).json()
    assert "market_data_get_snapshot" not in prof_after_rev["active_grants"]
    gw_alpha = next(a for a in stack["agents_state"] if a["id"] == "persona-p03-r5")
    assert "market_data_get_snapshot" not in gw_alpha["tools"]["allow"]

    # 4. Approved propose_new_tool reconciled via existing /tool-measurements/receipts (no /reconcile!).
    req_ap, dec_ap = _submit_tcr("pricing_run_analytics", "p03-r5-ap")
    rec_ap = stack["persona_client"].post(
        "/api/personas/persona-p03-r5/tool-lifecycle/recommendations",
        headers={**mut_hdr, "Idempotency-Key": "p03-r5-rec-ap"},
        json={
            "action": "propose_new_tool",
            "current_capability": "persona_memory_recall",
            "current_version": "1.0.0",
            "candidate_ref": "pricing_run_analytics@1.0.0",
            "scope": {"tenant_id": "tenant-alpha", "persona_id": "persona-p03-r5", "run_purpose": "daily_cycle"},
            "evidence_refs": ["hyp:p03-r5-ap"],
            "expected_effect": "Auto-reconcile approved grant on receipt commit",
            "expected_profile_revision": _cur_rev(),
            "request_id": req_ap["request_id"],
            "governance_decision_id": dec_ap,
        },
    ).json()
    _decide(
        dec_ap,
        outcome="approved",
        grant_scope={
            "decision_kind": "tool_use_grant",
            "tenant_id": "tenant-alpha",
            "persona_id": "persona-p03-r5",
            "request_id": req_ap["request_id"],
            "request_version": str(req_ap["version"]),
            "content_digest": req_ap["content_digest"],
            "run_purpose": "daily_cycle",
            "granted_tools": ["pricing_run_analytics"],
            "tool_version": "1.0.0",
            "schema_digest": PRICING_ANALYTICS_SCHEMA_DIGEST,
            "server_id": PRICING_ANALYTICS_MCP_SERVER_ID,
            "data_classes": ["market_daily", "governed_research"],
            "read_write_behavior": "read_only",
        },
    )
    trigger_meas = stack["persona_client"].post(
        "/api/personas/persona-p03-r5/tool-measurements/receipts",
        headers={**mut_hdr, "Idempotency-Key": "p03-r5-trigger-meas"},
        json={
            "receipts": [
                _make_p3a_receipt(
                    persona_id="persona-p03-r5",
                    tenant_id="tenant-alpha",
                    source_event_id="ev-r5-trig-1",
                    attempt_id="att-r5-trig-1",
                    work_ref="wk-r5-trig-1",
                    tool_id="persona_memory_recall",
                    outcome="ok",
                    profile_revision=_cur_rev(),
                )
            ]
        },
    )
    assert trigger_meas.status_code == 201, trigger_meas.text
    rec_ap_after = stack["persona_client"].get(
        f"/api/personas/persona-p03-r5/tool-lifecycle/recommendations/{rec_ap['recommendation_id']}", headers=read_hdr
    ).json()
    assert rec_ap_after["status"] == "executed"
    assert rec_ap_after["facts"]["runtime_readback_verified"]["gateway_verified"] is True
    assert "pricing_run_analytics" in stack["persona_client"].get(
        "/api/personas/persona-p03-r5/tool-profile", headers=read_hdr
    ).json()["active_grants"]

    # 5. Rejected decision reconciled via existing /tool-capability-requests/{id}/status (no /reconcile!).
    req_rj, dec_rj = _submit_tcr("research_run_backtest", "p03-r5-rj")
    _decide(dec_rj, outcome="rejected")
    rec_rj = stack["persona_client"].post(
        "/api/personas/persona-p03-r5/tool-lifecycle/recommendations",
        headers={**mut_hdr, "Idempotency-Key": "p03-r5-rec-rj"},
        json={
            "action": "propose_new_tool",
            "current_capability": "persona_memory_recall",
            "current_version": "1.0.0",
            "candidate_ref": "research_run_backtest@1.0.0",
            "scope": {"tenant_id": "tenant-alpha", "persona_id": "persona-p03-r5", "run_purpose": "daily_cycle"},
            "evidence_refs": ["hyp:p03-r5-rj"],
            "expected_effect": "Auto-reconcile rejected decision on status transition",
            "expected_profile_revision": _cur_rev(),
            "request_id": req_rj["request_id"],
            "governance_decision_id": dec_rj,
        },
    ).json()
    st_resp = stack["persona_client"].post(
        f"/api/personas/persona-p03-r5/tool-capability-requests/{req_rj['request_id']}/status",
        headers=mut_hdr,
        json={"status": "rejected", "reason": "denied_in_governance"},
    )
    assert st_resp.status_code == 200, st_resp.text
    rec_rj_after = stack["persona_client"].get(
        f"/api/personas/persona-p03-r5/tool-lifecycle/recommendations/{rec_rj['recommendation_id']}", headers=read_hdr
    ).json()
    assert rec_rj_after["status"] == "rejected"
    assert rec_rj_after["grant_mutated"] is False

    # 6. Expired decision reconciled via existing retry-pending (no /reconcile!).
    req_ex, dec_ex = _submit_tcr("research_run_backtest", "p03-r5-ex", tool_version="1.0.1")
    _decide(
        dec_ex,
        outcome="approved",
        ttl_seconds=30,
        grant_scope={
            "decision_kind": "tool_use_grant",
            "tenant_id": "tenant-alpha",
            "persona_id": "persona-p03-r5",
            "request_id": req_ex["request_id"],
            "request_version": str(req_ex["version"]),
            "content_digest": req_ex["content_digest"],
            "run_purpose": "daily_cycle",
            "granted_tools": ["research_run_backtest"],
            "tool_version": "1.0.1",
            "schema_digest": RESEARCH_BACKTEST_SCHEMA_DIGEST,
            "server_id": "research-worker-gateway",
            "data_classes": ["market_daily", "governed_research"],
            "read_write_behavior": "read_only",
        },
    )
    rec_ex = stack["persona_client"].post(
        "/api/personas/persona-p03-r5/tool-lifecycle/recommendations",
        headers={**mut_hdr, "Idempotency-Key": "p03-r5-rec-ex"},
        json={
            "action": "propose_new_tool",
            "current_capability": "persona_memory_recall",
            "current_version": "1.0.0",
            "candidate_ref": "research_run_backtest@1.0.1",
            "scope": {"tenant_id": "tenant-alpha", "persona_id": "persona-p03-r5", "run_purpose": "daily_cycle"},
            "evidence_refs": ["hyp:p03-r5-ex"],
            "expected_effect": "Auto-reconcile expired decision on retry-pending",
            "expected_profile_revision": _cur_rev(),
            "request_id": req_ex["request_id"],
            "governance_decision_id": dec_ex,
        },
    ).json()
    now_box[0] = now_box[0] + timedelta(seconds=60)
    rp_exp = stack["persona_client"].post(
        "/api/personas/persona-p03-r5/tool-capability-requests/retry-pending",
        headers=mut_hdr,
    )
    assert rp_exp.status_code == 200
    rec_ex_after = stack["persona_client"].get(
        f"/api/personas/persona-p03-r5/tool-lifecycle/recommendations/{rec_ex['recommendation_id']}", headers=read_hdr
    ).json()
    assert rec_ex_after["status"] == "expired"
    assert rec_ex_after["grant_mutated"] is False


def test_p03_reconcile_isolates_missing_request_id_and_handles_rejected_pending_p1_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #9114 finding #1: missing request_id never HTTP-500s receipts/retry-pending and never blocks later recs."""
    now_box = [_t0()]
    stack = _build_stack(tmp_path, monkeypatch, clock=now_box)
    stack["seed_persona"]("persona-p03-f1b", "tenant-alpha")
    admin_tok = _mint_jwt(sub="persona-admin-1", roles=["persona.admin"], tenant_id="tenant-alpha")
    approver_tok = _mint_jwt(sub="gov-approver-1", roles=["risk_owner", "governance_committee"], tenant_id="tenant-alpha")
    reader_tok = _mint_jwt(sub="auditor-1", roles=["viewer"], tenant_id="tenant-alpha")
    mut_hdr = {"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha"}
    read_hdr = {"Authorization": f"Bearer {reader_tok}", "X-Tenant-Id": "tenant-alpha"}

    def _submit_tcr(tool_name: str, idem: str, *, tool_version: str = "1.0.0") -> tuple[dict[str, Any], str]:
        resp = stack["persona_client"].post(
            "/api/personas/persona-p03-f1b/tool-capability-requests",
            headers={**mut_hdr, "Idempotency-Key": idem},
            json=stack["make_tcr_body"](
                persona_id="persona-p03-f1b",
                tenant_id="tenant-alpha",
                tool_name=tool_name,
                tool_version=tool_version,
                dcs=["market_daily", "governed_research"],
                idem_suffix=idem,
            ),
        )
        assert resp.status_code in (200, 201), resp.text
        data = resp.json()
        return data, data["governance_decision_id"]

    def _decide(dec_id: str, *, outcome: str, grant_scope: dict[str, Any] | None = None) -> None:
        dec_obj = stack["gov_store"].get(dec_id)
        payload: dict[str, Any] = {
            "expected_version": dec_obj.version,
            "actor_id": "gov-approver-1",
            "actor_role": "risk_owner",
            "outcome": outcome,
            "rationale": f"finding1-{outcome}",
        }
        if outcome == "approved":
            payload["expires_at"] = (now_box[0] + timedelta(seconds=3600)).isoformat().replace("+00:00", "Z")
            if grant_scope is not None:
                payload["grant_scope"] = grant_scope
        r = stack["gov_client"].post(
            f"/api/governance/approvals/{dec_id}/decide",
            headers={"Authorization": f"Bearer {approver_tok}", "Idempotency-Key": f"idem-f1b-{dec_id}-{outcome}"},
            json=payload,
        )
        assert r.status_code == 200, r.text

    def _cur_rev() -> str:
        return stack["persona_client"].get(
            "/api/personas/persona-p03-f1b/tool-profile", headers=read_hdr
        ).json()["active_revision"]

    rev_0 = _cur_rev()
    # 1. propose_new_tool with real rejected governance_decision_id and omitted request_id -> pending_p1_request.
    _req_rej, dec_rej = _submit_tcr("research_run_backtest", "p03-f1b-rej")
    _decide(dec_rej, outcome="rejected")
    rec_rej_no_req = stack["persona_client"].post(
        "/api/personas/persona-p03-f1b/tool-lifecycle/recommendations",
        headers={**mut_hdr, "Idempotency-Key": "p03-f1b-rec-rej-noreq"},
        json={
            "action": "propose_new_tool",
            "current_capability": "persona_memory_recall",
            "current_version": "1.0.0",
            "candidate_ref": "research_run_backtest@1.0.0",
            "scope": {"tenant_id": "tenant-alpha", "persona_id": "persona-p03-f1b", "run_purpose": "daily_cycle"},
            "evidence_refs": ["hyp:p03-f1b-rej"],
            "expected_effect": "Rejected propose_new_tool without request_id",
            "expected_profile_revision": rev_0,
            "governance_decision_id": dec_rej,
        },
    )
    assert rec_rej_no_req.status_code == 201, rec_rej_no_req.text
    rec_rej_no_req = rec_rej_no_req.json()
    assert rec_rej_no_req["status"] == "pending_p1_request"

    # 2. replace with real rejected governance_decision_id, omitted request_id, and no canary.
    _req_rep_rej, dec_rep_rej = _submit_tcr("research_run_backtest", "p03-f1b-rep-rej", tool_version="1.0.1")
    _decide(dec_rep_rej, outcome="rejected")
    rec_rep_rej_no_req = stack["persona_client"].post(
        "/api/personas/persona-p03-f1b/tool-lifecycle/recommendations",
        headers={**mut_hdr, "Idempotency-Key": "p03-f1b-rec-reprej-noreq"},
        json={
            "action": "replace",
            "current_capability": "persona_memory_recall",
            "current_version": "1.0.0",
            "candidate_ref": "research_run_backtest@1.0.1",
            "scope": {"tenant_id": "tenant-alpha", "persona_id": "persona-p03-f1b", "run_purpose": "daily_cycle"},
            "evidence_refs": ["hyp:p03-f1b-rep-rej-1", "hyp:p03-f1b-rep-rej-2"],
            "expected_effect": "Rejected replace without request_id or canary",
            "expected_profile_revision": rev_0,
            "governance_decision_id": dec_rep_rej,
        },
    )
    assert rec_rep_rej_no_req.status_code == 201, rec_rep_rej_no_req.text
    rec_rep_rej_no_req = rec_rep_rej_no_req.json()
    assert rec_rep_rej_no_req["status"] == "submitted"

    # 3. propose_new_tool with real approved governance_decision_id and omitted request_id -> must NOT activate or crash.
    req_app_no_req, dec_app_no_req = _submit_tcr("research_run_backtest", "p03-f1b-app-noreq", tool_version="1.0.2")
    _decide(
        dec_app_no_req,
        outcome="approved",
        grant_scope={
            "decision_kind": "tool_use_grant",
            "tenant_id": "tenant-alpha",
            "persona_id": "persona-p03-f1b",
            "request_id": req_app_no_req["request_id"],
            "request_version": str(req_app_no_req["version"]),
            "content_digest": req_app_no_req["content_digest"],
            "run_purpose": "daily_cycle",
            "granted_tools": ["research_run_backtest"],
            "tool_version": "1.0.2",
            "schema_digest": RESEARCH_BACKTEST_SCHEMA_DIGEST,
            "server_id": "research-worker-gateway",
            "data_classes": ["market_daily", "governed_research"],
            "read_write_behavior": "read_only",
        },
    )
    rec_app_no_req = stack["persona_client"].post(
        "/api/personas/persona-p03-f1b/tool-lifecycle/recommendations",
        headers={**mut_hdr, "Idempotency-Key": "p03-f1b-rec-app-noreq"},
        json={
            "action": "propose_new_tool",
            "current_capability": "persona_memory_recall",
            "current_version": "1.0.0",
            "candidate_ref": "research_run_backtest@1.0.2",
            "scope": {"tenant_id": "tenant-alpha", "persona_id": "persona-p03-f1b", "run_purpose": "daily_cycle"},
            "evidence_refs": ["hyp:p03-f1b-app-noreq"],
            "expected_effect": "Approved propose_new_tool missing request_id",
            "expected_profile_revision": rev_0,
            "governance_decision_id": dec_app_no_req,
        },
    )
    assert rec_app_no_req.status_code == 201, rec_app_no_req.text
    rec_app_no_req = rec_app_no_req.json()
    assert rec_app_no_req["status"] == "pending_p1_request"

    # 4. Subsequent normal propose_new_tool WITH request_id + approved decision -> MUST still execute.
    req_good, dec_good = _submit_tcr("pricing_run_analytics", "p03-f1b-good")
    _decide(
        dec_good,
        outcome="approved",
        grant_scope={
            "decision_kind": "tool_use_grant",
            "tenant_id": "tenant-alpha",
            "persona_id": "persona-p03-f1b",
            "request_id": req_good["request_id"],
            "request_version": str(req_good["version"]),
            "content_digest": req_good["content_digest"],
            "run_purpose": "daily_cycle",
            "granted_tools": ["pricing_run_analytics"],
            "tool_version": "1.0.0",
            "schema_digest": PRICING_ANALYTICS_SCHEMA_DIGEST,
            "server_id": PRICING_ANALYTICS_MCP_SERVER_ID,
            "data_classes": ["market_daily", "governed_research"],
            "read_write_behavior": "read_only",
        },
    )
    rec_good = stack["persona_client"].post(
        "/api/personas/persona-p03-f1b/tool-lifecycle/recommendations",
        headers={**mut_hdr, "Idempotency-Key": "p03-f1b-rec-good"},
        json={
            "action": "propose_new_tool",
            "current_capability": "persona_memory_recall",
            "current_version": "1.0.0",
            "candidate_ref": "pricing_run_analytics@1.0.0",
            "scope": {"tenant_id": "tenant-alpha", "persona_id": "persona-p03-f1b", "run_purpose": "daily_cycle"},
            "evidence_refs": ["hyp:p03-f1b-good"],
            "expected_effect": "Normal propose_new_tool after missing request_id recs",
            "expected_profile_revision": rev_0,
            "request_id": req_good["request_id"],
            "governance_decision_id": dec_good,
        },
    )
    assert rec_good.status_code == 201, rec_good.text
    rec_good = rec_good.json()

    receipt_payload = {
        "receipts": [
            _make_p3a_receipt(
                persona_id="persona-p03-f1b",
                tenant_id="tenant-alpha",
                source_event_id="ev-f1b-1",
                attempt_id="att-f1b-1",
                work_ref="wk-f1b-1",
                tool_id="persona_memory_recall",
                outcome="ok",
                profile_revision=rev_0,
            )
        ]
    }
    # Initial receipts commit, deduplicated retry, and retry-pending must ALL return 2xx (zero HTTP 500).
    r_m1 = stack["persona_client"].post(
        "/api/personas/persona-p03-f1b/tool-measurements/receipts",
        headers={**mut_hdr, "Idempotency-Key": "p03-f1b-m1"},
        json=receipt_payload,
    )
    assert r_m1.status_code == 201, r_m1.text
    r_m2 = stack["persona_client"].post(
        "/api/personas/persona-p03-f1b/tool-measurements/receipts",
        headers={**mut_hdr, "Idempotency-Key": "p03-f1b-m2"},
        json=receipt_payload,
    )
    assert r_m2.status_code in (200, 201), r_m2.text
    r_rp = stack["persona_client"].post(
        "/api/personas/persona-p03-f1b/tool-capability-requests/retry-pending",
        headers=mut_hdr,
    )
    assert r_rp.status_code == 200, r_rp.text

    # Explicit reconcile reports isolated retryable_error for rec_app_no_req without crashing.
    r_rec = stack["persona_client"].post(
        "/api/personas/persona-p03-f1b/tool-lifecycle/recommendations/reconcile",
        headers=mut_hdr,
        json={},
    )
    assert r_rec.status_code == 200, r_rec.text
    by_id = {row["recommendation_id"]: row for row in r_rec.json()["results"]}
    assert by_id[rec_app_no_req["recommendation_id"]]["outcome"] == "retryable_error"
    assert by_id[rec_app_no_req["recommendation_id"]]["reason"] == "request_id_required"
    assert by_id[rec_app_no_req["recommendation_id"]]["grant_mutated"] is False

    got_rej = stack["persona_client"].get(
        f"/api/personas/persona-p03-f1b/tool-lifecycle/recommendations/{rec_rej_no_req['recommendation_id']}",
        headers=read_hdr,
    ).json()
    assert got_rej["status"] == "rejected"
    assert got_rej["grant_mutated"] is False

    got_rep_rej = stack["persona_client"].get(
        f"/api/personas/persona-p03-f1b/tool-lifecycle/recommendations/{rec_rep_rej_no_req['recommendation_id']}",
        headers=read_hdr,
    ).json()
    assert got_rep_rej["status"] == "rejected"
    assert got_rep_rej["grant_mutated"] is False

    got_app_no_req = stack["persona_client"].get(
        f"/api/personas/persona-p03-f1b/tool-lifecycle/recommendations/{rec_app_no_req['recommendation_id']}",
        headers=read_hdr,
    ).json()
    assert got_app_no_req["status"] == "pending_p1_request"
    assert got_app_no_req["grant_mutated"] is False

    got_good = stack["persona_client"].get(
        f"/api/personas/persona-p03-f1b/tool-lifecycle/recommendations/{rec_good['recommendation_id']}",
        headers=read_hdr,
    ).json()
    assert got_good["status"] == "executed"
    assert got_good["grant_mutated"] is True

    prof = stack["persona_client"].get("/api/personas/persona-p03-f1b/tool-profile", headers=read_hdr).json()
    assert "pricing_run_analytics" in prof["active_grants"]
    assert "research_run_backtest" not in prof["active_grants"]


def _inject_legacy_replay(stack: dict[str, Any], replay_body: dict[str, Any]) -> None:
    """Persist the contaminated state the pre-fix P3-A writer produced (RES-P03-003).

    Records stored before the fix keep this shape, so consumers must still defend against it.
    The old writer matched on attempt_id alone and backfilled every receipt sharing it.
    """
    pid, tid = replay_body["persona_id"], replay_body["tenant_id"]
    persona_owner = stack["measurement_owner"]._persona_owner
    replay = validate_and_normalize_replay_receipt(replay_body, expected_tenant_id=tid, expected_persona_id=pid)
    persona = persona_owner.get(pid).model_dump(mode="json")
    state = copy.deepcopy(persona["metadata"][TOOL_MEASUREMENTS_METADATA_KEY])
    for rec in state["receipts"]:
        if rec["attempt_id"] == replay["original_attempt_id"]:
            rec["reproducibility"].update(
                {k: replay[k] for k in ("status", "verifier", "replayed_at", "tolerance", "replay_receipt_ref", "original_attempt_id")}
            )
    state["replay_receipts"].append(replay)
    committed, _ = persona_owner.try_metadata_cas(
        pid,
        guard=lambda snap: True,
        metadata_updates={TOOL_MEASUREMENTS_METADATA_KEY: _prune_bounded_measurement_state(state)},
        actor_id="legacy-writer-fixture",
    )
    assert committed


def _assert_replay_write_rejected(
    stack: dict[str, Any],
    headers: dict[str, str],
    idempotency_key: str,
    replay_body: dict[str, Any],
    reason: str,
) -> None:
    pid, tid = replay_body["persona_id"], replay_body["tenant_id"]
    before = stack["measurement_owner"].get_measurements(persona_id=pid, tenant_id=tid)
    resp = stack["persona_client"].post(
        f"/api/personas/{pid}/tool-measurements/replays",
        headers={**headers, "Idempotency-Key": idempotency_key},
        json={"replay_receipt": replay_body},
    )
    assert resp.status_code == (404 if reason == "original_attempt_not_found" else 409), resp.text
    assert resp.json()["detail"]["reason"] == reason, resp.text
    assert stack["measurement_owner"].get_measurements(persona_id=pid, tenant_id=tid) == before


def test_p03_simulated_replay_backfill_excluded_while_real_replay_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #9114 finding #2: simulated replay backfilled onto receipt.reproducibility never triggers deprioritise/revoke."""
    stack = _build_stack(tmp_path, monkeypatch)
    stack["seed_persona"]("persona-p03-f2b", "tenant-alpha")
    admin_tok = _mint_jwt(sub="persona-admin-1", roles=["persona.admin"], tenant_id="tenant-alpha")
    reader_tok = _mint_jwt(sub="auditor-1", roles=["viewer"], tenant_id="tenant-alpha")
    mut_hdr = {"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha"}
    read_hdr = {"Authorization": f"Bearer {reader_tok}", "X-Tenant-Id": "tenant-alpha"}

    g_md = stack["grant_tool_e2e"](
        persona_id="persona-p03-f2b",
        tenant_id="tenant-alpha",
        tool_name="market_data_get_snapshot",
        tool_version="1.0.0",
        schema_digest=MARKET_DATA_SCHEMA_DIGEST,
        server_id=MARKET_DATA_MCP_SERVER_ID,
        idem_suffix="p03-f2b-md",
    )
    rev_id = g_md["revision_id"]

    meas_r = stack["persona_client"].post(
        "/api/personas/persona-p03-f2b/tool-measurements/receipts",
        headers={**mut_hdr, "Idempotency-Key": "p03-f2b-meas"},
        json={
            "receipts": [
                _make_p3a_receipt(
                    persona_id="persona-p03-f2b",
                    tenant_id="tenant-alpha",
                    source_event_id="ev-f2b-1",
                    attempt_id="att-f2b-1",
                    work_ref="wk-f2b-1",
                    tool_id="market_data_get_snapshot",
                    outcome="ok",
                    profile_revision=rev_id,
                ),
                _make_p3a_receipt(
                    persona_id="persona-p03-f2b",
                    tenant_id="tenant-alpha",
                    source_event_id="ev-f2b-2",
                    attempt_id="att-f2b-2",
                    work_ref="wk-f2b-2",
                    tool_id="market_data_get_snapshot",
                    outcome="ok",
                    profile_revision=rev_id,
                ),
            ]
        },
    )
    assert meas_r.status_code == 201, meas_r.text

    # Simulated replays can no longer verify real receipts; historical records that already
    # carry their backfill must still be ignored by the consumer.
    for idx in (1, 2):
        sim_body = {
            "replay_receipt_id": f"rp-sim-f2b-{idx}",
            "original_attempt_id": f"att-f2b-{idx}",
            "original_source_event_id": f"ev-f2b-{idx}",
            "work_ref": f"wk-f2b-{idx}",
            "tenant_id": "tenant-alpha",
            "persona_id": "persona-p03-f2b",
            "verifier": "sim-harness",
            "status": "diverged",
        }
        _assert_replay_write_rejected(stack, mut_hdr, f"p03-f2b-sim-rp-{idx}", sim_body, "replay_provenance_mismatch")
        _inject_legacy_replay(stack, sim_body)

    # Confirm the historical backfill is present on the stored receipts.
    meas_view = stack["measurement_owner"].get_measurements(
        persona_id="persona-p03-f2b", tenant_id="tenant-alpha"
    )
    assert all(
        r["reproducibility"]["status"] == "diverged" and r["reproducibility"]["verifier"] == "sim-harness"
        for r in meas_view["receipts"]
    )
    recs_after_sim = stack["persona_client"].get(
        "/api/personas/persona-p03-f2b/tool-lifecycle/recommendations", headers=read_hdr
    ).json()["items"]
    assert [r["action"] for r in recs_after_sim] == ["retain"]

    # Real independent diverged replays MUST still be preserved and emit revoke.
    for idx in (1, 2):
        real_rp = stack["persona_client"].post(
            "/api/personas/persona-p03-f2b/tool-measurements/replays",
            headers={**mut_hdr, "Idempotency-Key": f"p03-f2b-real-rp-{idx}"},
            json={
                "replay_receipt": {
                    "replay_receipt_id": f"rp-real-f2b-{idx}",
                    "original_attempt_id": f"att-f2b-{idx}",
                    "original_source_event_id": f"ev-f2b-{idx}",
                    "work_ref": f"wk-f2b-{idx}",
                    "tenant_id": "tenant-alpha",
                    "persona_id": "persona-p03-f2b",
                    "verifier": "independent-replay-verifier",
                    "status": "diverged",
                }
            },
        )
        assert real_rp.status_code == 201, real_rp.text

    recs_after_real = stack["persona_client"].get(
        "/api/personas/persona-p03-f2b/tool-lifecycle/recommendations", headers=read_hdr
    ).json()["items"]
    revokes = [r for r in recs_after_real if r["action"] == "revoke"]
    assert len(revokes) == 1
    assert revokes[0]["status"] == "submitted"
    assert revokes[0]["grant_mutated"] is False
    assert set(revokes[0]["evidence_refs"]) == {"work_ref:wk-f2b-1", "work_ref:wk-f2b-2"}


def test_p03_work_version_matches_deciding_attempt_not_last_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #9114 finding #3: recommendation version matches the deciding effective attempt, never list[-1]."""
    now_box = [_t0()]
    stack = _build_stack(tmp_path, monkeypatch, clock=now_box)
    stack["seed_persona"]("persona-p03-f3b", "tenant-alpha")
    admin_tok = _mint_jwt(sub="persona-admin-1", roles=["persona.admin"], tenant_id="tenant-alpha")
    reader_tok = _mint_jwt(sub="auditor-1", roles=["viewer"], tenant_id="tenant-alpha")
    mut_hdr = {"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha"}
    read_hdr = {"Authorization": f"Bearer {reader_tok}", "X-Tenant-Id": "tenant-alpha"}

    g_md = stack["grant_tool_e2e"](
        persona_id="persona-p03-f3b",
        tenant_id="tenant-alpha",
        tool_name="market_data_get_snapshot",
        tool_version="1.0.0",
        schema_digest=MARKET_DATA_SCHEMA_DIGEST,
        server_id=MARKET_DATA_MCP_SERVER_ID,
        idem_suffix="p03-f3b-md",
    )
    g_pr = stack["grant_tool_e2e"](
        persona_id="persona-p03-f3b",
        tenant_id="tenant-alpha",
        tool_name="pricing_run_analytics",
        tool_version="1.0.0",
        schema_digest=PRICING_ANALYTICS_SCHEMA_DIGEST,
        server_id=PRICING_ANALYTICS_MCP_SERVER_ID,
        idem_suffix="p03-f3b-pr",
    )
    rev_id = g_pr["revision_id"]

    # Case A: 2 works each with v1.0.0 ok followed by v2.0.0 refused (403) -> deciding attempt is v1.0.0 ok -> retain 1.0.0.
    t1 = now_box[0].isoformat().replace("+00:00", "Z")
    t2 = (now_box[0] + timedelta(seconds=10)).isoformat().replace("+00:00", "Z")
    r_md = stack["persona_client"].post(
        "/api/personas/persona-p03-f3b/tool-measurements/receipts",
        headers={**mut_hdr, "Idempotency-Key": "p03-f3b-md-meas"},
        json={
            "receipts": [
                {
                    **_make_p3a_receipt(
                        persona_id="persona-p03-f3b",
                        tenant_id="tenant-alpha",
                        source_event_id=f"ev-f3b-md-{i}-v1",
                        attempt_id=f"att-f3b-md-{i}-v1",
                        work_ref=f"wk-f3b-md-{i}",
                        tool_id="market_data_get_snapshot",
                        tool_version="1.0.0",
                        outcome="ok",
                        profile_revision=g_md["revision_id"],
                    ),
                    "timing": {"started_at": t1, "completed_at": t1, "monotonic_duration_ms": 20},
                }
                for i in (1, 2)
            ]
            + [
                {
                    **_make_p3a_receipt(
                        persona_id="persona-p03-f3b",
                        tenant_id="tenant-alpha",
                        source_event_id=f"ev-f3b-md-{i}-v2",
                        attempt_id=f"att-f3b-md-{i}-v2",
                        work_ref=f"wk-f3b-md-{i}",
                        tool_id="market_data_get_snapshot",
                        tool_version="2.0.0",
                        outcome="refused",
                        reason="denied",
                        status_code=403,
                        profile_revision=g_md["revision_id"],
                    ),
                    "timing": {"started_at": t2, "completed_at": t2, "monotonic_duration_ms": 15},
                }
                for i in (1, 2)
            ]
        },
    )
    assert r_md.status_code == 201, r_md.text

    md_recs = [
        r for r in stack["persona_client"].get(
            "/api/personas/persona-p03-f3b/tool-lifecycle/recommendations", headers=read_hdr
        ).json()["items"]
        if r["current_capability"] == "market_data_get_snapshot"
    ]
    assert len(md_recs) == 1
    assert md_recs[0]["action"] == "retain"
    assert md_recs[0]["current_version"] == "1.0.0"
    assert md_recs[0]["scope"]["tool_version"] == "1.0.0"
    assert "1.0.0" in md_recs[0]["expected_effect"]

    # Manual recommendation citing wk-f3b-md-1 for version 2.0.0 MUST fail closed (422 evidence_scope_mismatch).
    bad_ver = stack["persona_client"].post(
        "/api/personas/persona-p03-f3b/tool-lifecycle/recommendations",
        headers={**mut_hdr, "Idempotency-Key": "p03-f3b-bad-ver"},
        json={
            "action": "retain",
            "current_capability": "market_data_get_snapshot",
            "current_version": "2.0.0",
            "scope": {
                "tenant_id": "tenant-alpha",
                "persona_id": "persona-p03-f3b",
                "run_purpose": "daily_cycle",
                "tool_version": "2.0.0",
            },
            "evidence_refs": ["work_ref:wk-f3b-md-1"],
            "expected_effect": "Should reject mismatched deciding version",
            "expected_profile_revision": rev_id,
        },
    )
    assert bad_ver.status_code == 422, bad_ver.text
    assert bad_ver.json()["detail"]["reason"] == "evidence_scope_mismatch"

    # Case B: 2 works each with v1.0.0 timeout then v2.0.0 refused (403) -> deciding attempt is v2.0.0 refused -> revoke 2.0.0.
    r_pr = stack["persona_client"].post(
        "/api/personas/persona-p03-f3b/tool-measurements/receipts",
        headers={**mut_hdr, "Idempotency-Key": "p03-f3b-pr-meas"},
        json={
            "receipts": [
                {
                    **_make_p3a_receipt(
                        persona_id="persona-p03-f3b",
                        tenant_id="tenant-alpha",
                        source_event_id=f"ev-f3b-pr-{i}-v1",
                        attempt_id=f"att-f3b-pr-{i}-v1",
                        work_ref=f"wk-f3b-pr-{i}",
                        tool_id="pricing_run_analytics",
                        tool_version="1.0.0",
                        outcome="timeout",
                        reason="timeout",
                        status_code=504,
                        profile_revision=rev_id,
                    ),
                    "timing": {"started_at": t1, "completed_at": t1, "monotonic_duration_ms": 5000},
                }
                for i in (1, 2)
            ]
            + [
                {
                    **_make_p3a_receipt(
                        persona_id="persona-p03-f3b",
                        tenant_id="tenant-alpha",
                        source_event_id=f"ev-f3b-pr-{i}-v2",
                        attempt_id=f"att-f3b-pr-{i}-v2",
                        work_ref=f"wk-f3b-pr-{i}",
                        tool_id="pricing_run_analytics",
                        tool_version="2.0.0",
                        outcome="refused",
                        reason="denied",
                        status_code=403,
                        profile_revision=rev_id,
                    ),
                    "timing": {"started_at": t2, "completed_at": t2, "monotonic_duration_ms": 20},
                }
                for i in (1, 2)
            ]
        },
    )
    assert r_pr.status_code == 201, r_pr.text

    pr_recs = [
        r for r in stack["persona_client"].get(
            "/api/personas/persona-p03-f3b/tool-lifecycle/recommendations", headers=read_hdr
        ).json()["items"]
        if r["current_capability"] == "pricing_run_analytics"
    ]
    assert len(pr_recs) == 1
    assert pr_recs[0]["action"] == "revoke"
    assert pr_recs[0]["current_version"] == "2.0.0"
    assert pr_recs[0]["scope"]["tool_version"] == "2.0.0"
    assert pr_recs[0]["governance_decision_id"] is None
    assert set(pr_recs[0]["evidence_refs"]) == {"work_ref:wk-f3b-pr-1", "work_ref:wk-f3b-pr-2"}

    # Reconciling must NOT bind or execute g_pr (1.0.0) against the 2.0.0 revoke recommendation.
    reconc_pr = stack["persona_client"].post(
        "/api/personas/persona-p03-f3b/tool-lifecycle/recommendations/reconcile",
        headers=mut_hdr,
        json={"recommendation_id": pr_recs[0]["recommendation_id"]},
    )
    assert reconc_pr.status_code == 200, reconc_pr.text
    assert reconc_pr.json()["results"][0]["outcome"] == "awaiting_governance_decision_id"
    assert reconc_pr.json()["results"][0]["grant_mutated"] is False
    prof_pr = stack["persona_client"].get("/api/personas/persona-p03-f3b/tool-profile", headers=read_hdr).json()
    assert prof_pr["active_grants"]["pricing_run_analytics"]["tool_version"] == "1.0.0"

    # Direct execute with g_pr (1.0.0) MUST fail closed with 422 decision_version_mismatch.
    bad_exec = stack["persona_client"].post(
        f"/api/personas/persona-p03-f3b/tool-lifecycle/recommendations/{pr_recs[0]['recommendation_id']}/execute",
        headers=mut_hdr,
        json={"decision_id": g_pr["decision_id"]},
    )
    assert bad_exec.status_code == 422, bad_exec.text
    assert bad_exec.json()["detail"]["reason"] == "decision_version_mismatch"
    prof_pr_after = stack["persona_client"].get("/api/personas/persona-p03-f3b/tool-profile", headers=read_hdr).json()
    assert prof_pr_after["active_revision"] == rev_id
    assert "pricing_run_analytics" in prof_pr_after["active_grants"]


def test_p03_p1_terminal_request_status_blocks_apply_replace_sync_and_replays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #9114 re-review #1: P1 terminal request status blocks apply/replace/sync even while Governance is approved."""
    now_box = [_t0()]
    stack = _build_stack(tmp_path, monkeypatch, clock=now_box)
    stack["seed_persona"]("persona-p03-p1term", "tenant-alpha")
    admin_tok = _mint_jwt(sub="persona-admin-1", roles=["persona.admin"], tenant_id="tenant-alpha")
    approver_tok = _mint_jwt(sub="gov-approver-1", roles=["risk_owner", "governance_committee"], tenant_id="tenant-alpha")
    reader_tok = _mint_jwt(sub="auditor-1", roles=["viewer"], tenant_id="tenant-alpha")
    mut_hdr = {"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha"}
    read_hdr = {"Authorization": f"Bearer {reader_tok}", "X-Tenant-Id": "tenant-alpha"}

    def _cur_prof() -> dict[str, Any]:
        return stack["persona_client"].get(
            "/api/personas/persona-p03-p1term/tool-profile", headers=read_hdr
        ).json()

    def _submit_and_approve(tool_name: str, tool_version: str, schema_digest: str, server_id: str, idem: str, *, decision_kind: str = "tool_use_grant", extra_grant_scope: dict[str, Any] | None = None) -> tuple[dict[str, Any], str]:
        resp = stack["persona_client"].post(
            "/api/personas/persona-p03-p1term/tool-capability-requests",
            headers={**mut_hdr, "Idempotency-Key": idem},
            json=stack["make_tcr_body"](
                persona_id="persona-p03-p1term",
                tenant_id="tenant-alpha",
                tool_name=tool_name,
                tool_version=tool_version,
                dcs=["market_daily", "governed_research"],
                idem_suffix=idem,
            ),
        )
        assert resp.status_code in (200, 201), resp.text
        req_data = resp.json()
        dec_id = req_data["governance_decision_id"]
        dec_obj = stack["gov_store"].get(dec_id)
        gs: dict[str, Any] = {
            "decision_kind": decision_kind,
            "tenant_id": "tenant-alpha",
            "persona_id": "persona-p03-p1term",
            "request_id": req_data["request_id"],
            "request_version": str(req_data["version"]),
            "content_digest": req_data["content_digest"],
            "run_purpose": "daily_cycle",
            "granted_tools": [tool_name],
            "tool_version": tool_version,
            "schema_digest": schema_digest,
            "server_id": server_id,
            "data_classes": ["market_daily", "governed_research"],
            "read_write_behavior": "read_only",
            **(extra_grant_scope or {}),
        }
        dr = stack["gov_client"].post(
            f"/api/governance/approvals/{dec_id}/decide",
            headers={"Authorization": f"Bearer {approver_tok}", "Idempotency-Key": f"idem-dec-{idem}"},
            json={
                "expected_version": dec_obj.version,
                "actor_id": "gov-approver-1",
                "actor_role": "risk_owner",
                "outcome": "approved",
                "rationale": f"Approved {idem}",
                "expires_at": (now_box[0] + timedelta(hours=24)).isoformat().replace("+00:00", "Z"),
                "grant_scope": gs,
            },
        )
        assert dr.status_code == 200, dr.text
        return req_data, dec_id

    baseline_rev = _cur_prof()["active_revision"]

    # Part A: Before apply, all 4 terminal P1 statuses prevent activation while Governance remains approved.
    expected_rec_status = {
        "rejected": "rejected",
        "declined": "rejected",
        "expired": "expired",
        "revoked": "revoked",
    }
    for idx, term_status in enumerate(("rejected", "declined", "expired", "revoked")):
        ver = f"1.0.{idx}"
        req_data, dec_id = _submit_and_approve(
            "pricing_run_analytics",
            ver,
            PRICING_ANALYTICS_SCHEMA_DIGEST,
            PRICING_ANALYTICS_MCP_SERVER_ID,
            f"p1term-pre-{term_status}",
        )
        rec = stack["persona_client"].post(
            "/api/personas/persona-p03-p1term/tool-lifecycle/recommendations",
            headers={**mut_hdr, "Idempotency-Key": f"rec-p1term-pre-{term_status}"},
            json={
                "action": "propose_new_tool",
                "current_capability": "persona_memory_recall",
                "current_version": "1.0.0",
                "candidate_ref": f"pricing_run_analytics@{ver}",
                "scope": {"tenant_id": "tenant-alpha", "persona_id": "persona-p03-p1term", "run_purpose": "daily_cycle"},
                "evidence_refs": [f"hyp:p1term-{term_status}"],
                "expected_effect": f"Pre-apply terminal {term_status} test",
                "expected_profile_revision": baseline_rev,
                "request_id": req_data["request_id"],
                "governance_decision_id": dec_id,
            },
        ).json()
        st_resp = stack["persona_client"].post(
            f"/api/personas/persona-p03-p1term/tool-capability-requests/{req_data['request_id']}/status",
            headers=mut_hdr,
            json={"status": term_status, "reason": f"p1_{term_status}"},
        )
        assert st_resp.status_code == 200, st_resp.text
        assert st_resp.json()["status"] == term_status

        req_get = stack["persona_client"].get(
            f"/api/personas/persona-p03-p1term/tool-capability-requests/{req_data['request_id']}",
            headers=read_hdr,
        ).json()
        assert req_get["status"] == term_status
        rec_get = stack["persona_client"].get(
            f"/api/personas/persona-p03-p1term/tool-lifecycle/recommendations/{rec['recommendation_id']}",
            headers=read_hdr,
        ).json()
        assert rec_get["status"] == expected_rec_status[term_status]
        assert rec_get["grant_mutated"] is False
        assert _cur_prof()["active_revision"] == baseline_rev
        assert "pricing_run_analytics" not in _cur_prof()["active_grants"]

        # Replaying /status, retry-pending, receipts, reconcile, execute, and /tool-profile/apply must NEVER activate.
        stack["persona_client"].post(
            f"/api/personas/persona-p03-p1term/tool-capability-requests/{req_data['request_id']}/status",
            headers=mut_hdr,
            json={"status": term_status, "reason": f"replay_{term_status}"},
        )
        stack["persona_client"].post(
            "/api/personas/persona-p03-p1term/tool-capability-requests/retry-pending",
            headers=mut_hdr,
        )
        stack["persona_client"].post(
            "/api/personas/persona-p03-p1term/tool-measurements/receipts",
            headers={**mut_hdr, "Idempotency-Key": f"meas-p1term-{term_status}"},
            json={
                "receipts": [
                    _make_p3a_receipt(
                        persona_id="persona-p03-p1term",
                        tenant_id="tenant-alpha",
                        source_event_id=f"ev-p1term-{term_status}",
                        attempt_id=f"att-p1term-{term_status}",
                        work_ref=f"wk-p1term-{term_status}",
                        tool_id="persona_memory_recall",
                        outcome="ok",
                        profile_revision=baseline_rev,
                    )
                ]
            },
        )
        stack["persona_client"].post(
            "/api/personas/persona-p03-p1term/tool-lifecycle/recommendations/reconcile",
            headers=mut_hdr,
            json={"recommendation_id": rec["recommendation_id"]},
        )
        exec_replay = stack["persona_client"].post(
            f"/api/personas/persona-p03-p1term/tool-lifecycle/recommendations/{rec['recommendation_id']}/execute",
            headers=mut_hdr,
            json={"decision_id": dec_id, "request_id": req_data["request_id"]},
        )
        if term_status == "expired":
            assert exec_replay.status_code == 409
            assert exec_replay.json()["detail"]["reason"] == "approval_expired"
        else:
            assert exec_replay.status_code == 200
            assert exec_replay.json()["idempotent_replay"] is True
            assert exec_replay.json()["grant_mutated"] is False
        apply_direct = stack["persona_client"].post(
            "/api/personas/persona-p03-p1term/tool-profile/apply",
            headers={**mut_hdr, "Idempotency-Key": f"ap-p1term-{term_status}"},
            json={"request_id": req_data["request_id"], "decision_id": dec_id, "expected_base_revision": baseline_rev},
        )
        assert apply_direct.status_code == 409
        assert apply_direct.json()["detail"]["reason"] == f"request_{term_status}"
        assert _cur_prof()["active_revision"] == baseline_rev
        assert "pricing_run_analytics" not in _cur_prof()["active_grants"]
        assert stack["persona_client"].get(
            f"/api/personas/persona-p03-p1term/tool-capability-requests/{req_data['request_id']}",
            headers=read_hdr,
        ).json()["status"] == term_status

    # Part B: applied_pending_sync via reconcile(sync_now=False) -> /status rejected tombstones pending revision!
    req_pend, dec_pend = _submit_and_approve(
        "pricing_run_analytics",
        "1.1.0",
        PRICING_ANALYTICS_SCHEMA_DIGEST,
        PRICING_ANALYTICS_MCP_SERVER_ID,
        "p1term-post-apply",
    )
    rec_pend = stack["persona_client"].post(
        "/api/personas/persona-p03-p1term/tool-lifecycle/recommendations",
        headers={**mut_hdr, "Idempotency-Key": "rec-p1term-post-apply"},
        json={
            "action": "propose_new_tool",
            "current_capability": "persona_memory_recall",
            "current_version": "1.0.0",
            "candidate_ref": "pricing_run_analytics@1.1.0",
            "scope": {"tenant_id": "tenant-alpha", "persona_id": "persona-p03-p1term", "run_purpose": "daily_cycle"},
            "evidence_refs": ["hyp:p1term-post"],
            "expected_effect": "Applied pending sync then rejected test",
            "expected_profile_revision": baseline_rev,
            "request_id": req_pend["request_id"],
            "governance_decision_id": dec_pend,
        },
    ).json()
    reconc_apply = stack["persona_client"].post(
        "/api/personas/persona-p03-p1term/tool-lifecycle/recommendations/reconcile",
        headers=mut_hdr,
        json={"recommendation_id": rec_pend["recommendation_id"], "sync_now": False},
    )
    assert reconc_apply.status_code == 200
    assert reconc_apply.json()["results"][0]["status"] == "applied_pending_sync"
    pending_rev_id = _cur_prof()["pending_revision"]
    assert pending_rev_id is not None

    st_rej = stack["persona_client"].post(
        f"/api/personas/persona-p03-p1term/tool-capability-requests/{req_pend['request_id']}/status",
        headers=mut_hdr,
        json={"status": "rejected", "reason": "rejected_after_apply"},
    )
    assert st_rej.status_code == 200
    assert st_rej.json()["status"] == "rejected"

    prof_after = _cur_prof()
    assert prof_after["active_revision"] == baseline_rev
    assert prof_after["pending_revision"] is None
    assert dec_pend in prof_after["revoked_decisions"]
    assert "pricing_run_analytics" not in prof_after["active_grants"]
    assert stack["persona_client"].get(
        f"/api/personas/persona-p03-p1term/tool-capability-requests/{req_pend['request_id']}",
        headers=read_hdr,
    ).json()["status"] == "rejected"
    rec_pend_after = stack["persona_client"].get(
        f"/api/personas/persona-p03-p1term/tool-lifecycle/recommendations/{rec_pend['recommendation_id']}",
        headers=read_hdr,
    ).json()
    assert rec_pend_after["status"] == "rejected"
    assert rec_pend_after["grant_mutated"] is False

    # Replaying retry-pending, receipts, reconcile, execute, and /tool-profile/sync must NEVER activate.
    stack["persona_client"].post(
        "/api/personas/persona-p03-p1term/tool-capability-requests/retry-pending",
        headers=mut_hdr,
    )
    stack["persona_client"].post(
        "/api/personas/persona-p03-p1term/tool-measurements/receipts",
        headers={**mut_hdr, "Idempotency-Key": "meas-p1term-post-replay"},
        json={
            "receipts": [
                _make_p3a_receipt(
                    persona_id="persona-p03-p1term",
                    tenant_id="tenant-alpha",
                    source_event_id="ev-p1term-post-replay",
                    attempt_id="att-p1term-post-replay",
                    work_ref="wk-p1term-post-replay",
                    tool_id="persona_memory_recall",
                    outcome="ok",
                    profile_revision=baseline_rev,
                )
            ]
        },
    )
    sync_direct = stack["persona_client"].post(
        "/api/personas/persona-p03-p1term/tool-profile/sync",
        headers=mut_hdr,
        json={"revision_id": pending_rev_id, "decision_id": dec_pend},
    )
    assert sync_direct.status_code == 409
    assert _cur_prof()["active_revision"] == baseline_rev
    assert "pricing_run_analytics" not in _cur_prof()["active_grants"]

    # Part C: replace recommendation in applied_pending_sync -> /status rejected tombstones pending revision!
    g_md = stack["grant_tool_e2e"](
        persona_id="persona-p03-p1term",
        tenant_id="tenant-alpha",
        tool_name="market_data_get_snapshot",
        tool_version="1.0.0",
        schema_digest=MARKET_DATA_SCHEMA_DIGEST,
        server_id=MARKET_DATA_MCP_SERVER_ID,
        data_classes=["market_daily", "governed_research"],
        idem_suffix="p1term-md-old",
    )
    rev_r2 = g_md["revision_id"]
    req_rep, dec_rep = _submit_and_approve(
        "pricing_run_analytics",
        "2.0.0",
        PRICING_ANALYTICS_SCHEMA_DIGEST,
        PRICING_ANALYTICS_MCP_SERVER_ID,
        "p1term-rep-post",
        decision_kind="tool_replace",
        extra_grant_scope={
            "replaces_tool": "market_data_get_snapshot",
            "replaces_version": "1.0.0",
            "replaces_decision_id": g_md["decision_id"],
        },
    )
    rec_rep = stack["persona_client"].post(
        "/api/personas/persona-p03-p1term/tool-lifecycle/recommendations",
        headers={**mut_hdr, "Idempotency-Key": "rec-p1term-rep-post"},
        json={
            "action": "replace",
            "current_capability": "market_data_get_snapshot",
            "current_version": "1.0.0",
            "candidate_ref": "pricing_run_analytics@2.0.0",
            "scope": {"tenant_id": "tenant-alpha", "persona_id": "persona-p03-p1term", "run_purpose": "daily_cycle"},
            "evidence_refs": ["work_ref:wk-rep-p1-1", "work_ref:wk-rep-p1-2"],
            "expected_effect": "Replace applied_pending_sync then rejected test",
            "expected_profile_revision": rev_r2,
            "request_id": req_rep["request_id"],
            "governance_decision_id": dec_rep,
            "observed_work_count": 2,
        },
    ).json()
    good_canary = run_replacement_canary_comparison(
        persona_id="persona-p03-p1term",
        tenant_id="tenant-alpha",
        capability_snapshot={
            "effective_tools": ["market_data_get_snapshot", "pricing_run_analytics", "persona_memory_recall"],
            "tool_pins": {
                "market_data_get_snapshot": {"tool_version": "1.0.0"},
                "pricing_run_analytics": {"tool_version": "2.0.0"},
            },
            "profile_revision": rev_r2,
        },
        current_pin={
            "tool_id": "market_data_get_snapshot",
            "tool_version": "1.0.0",
            "schema_digest": MARKET_DATA_SCHEMA_DIGEST,
            "server_id": MARKET_DATA_MCP_SERVER_ID,
            "data_classes": ["market_daily", "governed_research"],
            "read_write_behavior": "read_only",
            "egress_endpoints": ["internal://source-api"],
        },
        candidate_pin={
            "tool_id": "pricing_run_analytics",
            "tool_version": "2.0.0",
            "schema_digest": PRICING_ANALYTICS_SCHEMA_DIGEST,
            "server_id": PRICING_ANALYTICS_MCP_SERVER_ID,
            "data_classes": ["market_daily", "governed_research"],
            "read_write_behavior": "read_only",
            "egress_endpoints": ["internal://source-api"],
        },
        frozen_input={"symbols": ["2330.TW"], "as_of": "2026-12-01T08:00:00Z"},
        invoke_current=lambda _t, _i: {"outcome_category": "success", "receipt_ref": "r-c", "replay_digest": "d-c"},
        invoke_candidate=lambda _t, _i: {"outcome_category": "success", "receipt_ref": "r-n", "replay_digest": "d-n"},
        repeats=2,
    )
    assert stack["persona_client"].post(
        f"/api/personas/persona-p03-p1term/tool-lifecycle/recommendations/{rec_rep['recommendation_id']}/canary",
        headers=mut_hdr,
        json={"canary_result": good_canary},
    ).status_code == 200
    reconc_rep = stack["persona_client"].post(
        "/api/personas/persona-p03-p1term/tool-lifecycle/recommendations/reconcile",
        headers=mut_hdr,
        json={"recommendation_id": rec_rep["recommendation_id"], "sync_now": False},
    )
    assert reconc_rep.status_code == 200
    assert reconc_rep.json()["results"][0]["status"] == "applied_pending_sync"
    assert _cur_prof()["pending_revision"] is not None

    st_rep_rej = stack["persona_client"].post(
        f"/api/personas/persona-p03-p1term/tool-capability-requests/{req_rep['request_id']}/status",
        headers=mut_hdr,
        json={"status": "rejected", "reason": "replace_rejected_after_apply"},
    )
    assert st_rep_rej.status_code == 200
    prof_rep_after = _cur_prof()
    assert prof_rep_after["active_revision"] == rev_r2
    assert prof_rep_after["pending_revision"] is None
    assert "market_data_get_snapshot" in prof_rep_after["active_grants"]
    assert "pricing_run_analytics" not in prof_rep_after["active_grants"]
    assert stack["persona_client"].get(
        f"/api/personas/persona-p03-p1term/tool-lifecycle/recommendations/{rec_rep['recommendation_id']}",
        headers=read_hdr,
    ).json()["status"] == "rejected"


def test_p03_replace_alignment_guards_and_bounded_canary_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #9114 re-review #2 & #4: enforce rec/canary/grant/pin alignment and bound canary summary payload."""
    stack = _build_stack(tmp_path, monkeypatch)
    stack["seed_persona"]("persona-p03-align", "tenant-alpha")
    admin_tok = _mint_jwt(sub="persona-admin-1", roles=["persona.admin"], tenant_id="tenant-alpha")
    reader_tok = _mint_jwt(sub="auditor-1", roles=["viewer"], tenant_id="tenant-alpha")
    mut_hdr = {"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha"}
    read_hdr = {"Authorization": f"Bearer {reader_tok}", "X-Tenant-Id": "tenant-alpha"}

    g_old = stack["grant_tool_e2e"](
        persona_id="persona-p03-align",
        tenant_id="tenant-alpha",
        tool_name="market_data_get_snapshot",
        tool_version="1.0.0",
        schema_digest=MARKET_DATA_SCHEMA_DIGEST,
        server_id=MARKET_DATA_MCP_SERVER_ID,
        data_classes=["market_ohlcv"],
        idem_suffix="align-old",
    )
    rev_r2 = g_old["revision_id"]

    # Governance approves pricing_run_analytics@1.0.0 while rec & canary are for 2.0.0.
    g_replace_v1 = stack["grant_tool_e2e"](
        persona_id="persona-p03-align",
        tenant_id="tenant-alpha",
        tool_name="pricing_run_analytics",
        tool_version="1.0.0",
        schema_digest=PRICING_ANALYTICS_SCHEMA_DIGEST,
        server_id=PRICING_ANALYTICS_MCP_SERVER_ID,
        data_classes=["market_ohlcv"],
        decision_kind="tool_replace",
        extra_grant_scope={
            "replaces_tool": "market_data_get_snapshot",
            "replaces_version": "1.0.0",
            "replaces_decision_id": g_old["decision_id"],
        },
        idem_suffix="align-rep-v1",
    )
    rec = stack["persona_client"].post(
        "/api/personas/persona-p03-align/tool-lifecycle/recommendations",
        headers={**mut_hdr, "Idempotency-Key": "rec-align-v2"},
        json={
            "action": "replace",
            "current_capability": "market_data_get_snapshot",
            "current_version": "1.0.0",
            "candidate_ref": "pricing_run_analytics@2.0.0",
            "scope": {"tenant_id": "tenant-alpha", "persona_id": "persona-p03-align", "run_purpose": "daily_cycle"},
            "evidence_refs": ["work_ref:wk-align-1", "work_ref:wk-align-2"],
            "expected_effect": "Mismatch version must fail closed",
            "expected_profile_revision": rev_r2,
            "request_id": g_replace_v1["request_id"],
            "governance_decision_id": g_replace_v1["decision_id"],
            "observed_work_count": 2,
        },
    ).json()
    rec_id = rec["recommendation_id"]

    def _make_canary(cur_ver: str, cand_ver: str, *, extra_block_reasons: list[str] | None = None) -> dict[str, Any]:
        c = run_replacement_canary_comparison(
            persona_id="persona-p03-align",
            tenant_id="tenant-alpha",
            capability_snapshot={
                "effective_tools": ["market_data_get_snapshot", "pricing_run_analytics", "persona_memory_recall"],
                "tool_pins": {
                    "market_data_get_snapshot": {"tool_version": cur_ver},
                    "pricing_run_analytics": {"tool_version": cand_ver},
                },
                "profile_revision": rev_r2,
            },
            current_pin={
                "tool_id": "market_data_get_snapshot",
                "tool_version": cur_ver,
                "schema_digest": MARKET_DATA_SCHEMA_DIGEST,
                "server_id": MARKET_DATA_MCP_SERVER_ID,
                "data_classes": ["market_ohlcv"],
                "read_write_behavior": "read_only",
                "egress_endpoints": ["internal://source-api"],
            },
            candidate_pin={
                "tool_id": "pricing_run_analytics",
                "tool_version": cand_ver,
                "schema_digest": PRICING_ANALYTICS_SCHEMA_DIGEST,
                "server_id": PRICING_ANALYTICS_MCP_SERVER_ID,
                "data_classes": ["market_ohlcv"],
                "read_write_behavior": "read_only",
                "egress_endpoints": ["internal://source-api"],
            },
            frozen_input={"symbols": ["2330.TW"], "as_of": "2026-12-01T08:00:00Z"},
            invoke_current=lambda _t, _i: {"outcome_category": "success", "receipt_ref": "r-c", "replay_digest": "d-c"},
            invoke_candidate=lambda _t, _i: {"outcome_category": "success", "receipt_ref": "r-n", "replay_digest": "d-n"},
            repeats=2,
        )
        if extra_block_reasons is not None:
            c["status"] = "blocked"
            c["eligible_for_cutover"] = False
            c["block_reasons"] = extra_block_reasons
        return c

    # Repro finding #4: oversized block_reasons=["x"*130000] rejected HTTP 422.
    oversized_canary = _make_canary("1.0.0", "2.0.0", extra_block_reasons=["x" * 130_000])
    r_big = stack["persona_client"].post(
        f"/api/personas/persona-p03-align/tool-lifecycle/recommendations/{rec_id}/canary",
        headers=mut_hdr,
        json={"canary_result": oversized_canary},
    )
    assert r_big.status_code == 422, r_big.text
    assert r_big.json()["detail"]["reason"] == "canary_payload_too_large"
    assert stack["persona_client"].get(
        f"/api/personas/persona-p03-align/tool-lifecycle/recommendations/{rec_id}",
        headers=read_hdr,
    ).json()["canary"] is None

    # Mismatched canary version rejected HTTP 422 canary_recommendation_mismatch.
    bad_ver_canary = _make_canary("1.0.0", "1.0.0")
    r_bad_can = stack["persona_client"].post(
        f"/api/personas/persona-p03-align/tool-lifecycle/recommendations/{rec_id}/canary",
        headers=mut_hdr,
        json={"canary_result": bad_ver_canary},
    )
    assert r_bad_can.status_code == 422, r_bad_can.text
    assert r_bad_can.json()["detail"]["reason"] == "canary_recommendation_mismatch"

    # Matching 2.0.0 canary attaches cleanly.
    good_canary_v2 = _make_canary("1.0.0", "2.0.0")
    r_good_can = stack["persona_client"].post(
        f"/api/personas/persona-p03-align/tool-lifecycle/recommendations/{rec_id}/canary",
        headers=mut_hdr,
        json={"canary_result": good_canary_v2},
    )
    assert r_good_can.status_code == 200, r_good_can.text
    assert r_good_can.json()["status"] == "canary_passed"

    # retry-pending, reconcile, and execute MUST all refuse activating un-canaried 1.0.0!
    assert stack["persona_client"].post(
        "/api/personas/persona-p03-align/tool-capability-requests/retry-pending",
        headers=mut_hdr,
    ).status_code == 200
    reconc_mismatch = stack["persona_client"].post(
        "/api/personas/persona-p03-align/tool-lifecycle/recommendations/reconcile",
        headers=mut_hdr,
        json={"recommendation_id": rec_id},
    )
    assert reconc_mismatch.status_code == 200
    assert reconc_mismatch.json()["results"][0]["outcome"] == "retryable_error"
    assert reconc_mismatch.json()["results"][0]["reason"] == "replacement_identity_mismatch"
    assert reconc_mismatch.json()["results"][0]["grant_mutated"] is False

    exec_mismatch = stack["persona_client"].post(
        f"/api/personas/persona-p03-align/tool-lifecycle/recommendations/{rec_id}/execute",
        headers=mut_hdr,
        json={"decision_id": g_replace_v1["decision_id"], "request_id": g_replace_v1["request_id"], "sync_now": True},
    )
    assert exec_mismatch.status_code == 422, exec_mismatch.text
    assert exec_mismatch.json()["detail"]["reason"] == "replacement_identity_mismatch"

    prof_after = stack["persona_client"].get("/api/personas/persona-p03-align/tool-profile", headers=read_hdr).json()
    assert prof_after["active_revision"] == rev_r2
    assert "market_data_get_snapshot" in prof_after["active_grants"]
    assert "pricing_run_analytics" not in prof_after["active_grants"]
    assert stack["persona_client"].get(
        f"/api/personas/persona-p03-align/tool-lifecycle/recommendations/{rec_id}",
        headers=read_hdr,
    ).json()["status"] == "canary_passed"

    # Mismatched replaced pin version/decision MUST also fail closed.
    g_replace_bad_pin = stack["grant_tool_e2e"](
        persona_id="persona-p03-align",
        tenant_id="tenant-alpha",
        tool_name="pricing_run_analytics",
        tool_version="2.0.0",
        schema_digest=PRICING_ANALYTICS_SCHEMA_DIGEST,
        server_id=PRICING_ANALYTICS_MCP_SERVER_ID,
        data_classes=["market_ohlcv"],
        decision_kind="tool_replace",
        extra_grant_scope={
            "replaces_tool": "market_data_get_snapshot",
            "replaces_version": "1.0.0",
            "replaces_decision_id": "dec-wrong-id",
        },
        idem_suffix="align-rep-badpin",
    )
    rec2 = stack["persona_client"].post(
        "/api/personas/persona-p03-align/tool-lifecycle/recommendations",
        headers={**mut_hdr, "Idempotency-Key": "rec-align-badpin"},
        json={
            "action": "replace",
            "current_capability": "market_data_get_snapshot",
            "current_version": "1.0.0",
            "candidate_ref": "pricing_run_analytics@2.0.0",
            "scope": {"tenant_id": "tenant-alpha", "persona_id": "persona-p03-align", "run_purpose": "daily_cycle"},
            "evidence_refs": ["work_ref:wk-align-3", "work_ref:wk-align-4"],
            "expected_effect": "Mismatch replaced pin decision must fail closed",
            "expected_profile_revision": rev_r2,
            "request_id": g_replace_bad_pin["request_id"],
            "governance_decision_id": g_replace_bad_pin["decision_id"],
            "observed_work_count": 2,
        },
    ).json()
    assert stack["persona_client"].post(
        f"/api/personas/persona-p03-align/tool-lifecycle/recommendations/{rec2['recommendation_id']}/canary",
        headers=mut_hdr,
        json={"canary_result": good_canary_v2},
    ).status_code == 200
    exec_badpin = stack["persona_client"].post(
        f"/api/personas/persona-p03-align/tool-lifecycle/recommendations/{rec2['recommendation_id']}/execute",
        headers=mut_hdr,
        json={"decision_id": g_replace_bad_pin["decision_id"], "request_id": g_replace_bad_pin["request_id"], "sync_now": True},
    )
    assert exec_badpin.status_code == 422, exec_badpin.text
    assert exec_badpin.json()["detail"]["reason"] == "replacement_identity_mismatch"
    assert stack["persona_client"].get(
        "/api/personas/persona-p03-align/tool-profile", headers=read_hdr
    ).json()["active_revision"] == rev_r2


def test_p03_gateway_timeout_after_p1_rejection_protects_terminal_and_blocks_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #9114 re-review #1: Gateway exception after P1 rejection never overwrites terminal status or reactivates r2."""
    # Subcase A: POST /status rejected succeeds inside syncer before Gateway raises TimeoutError.
    stack_a = _build_stack(tmp_path / "case_a", monkeypatch)
    pid_a = "persona-p03-gw-a"
    stack_a["seed_persona"](pid_a, "tenant-alpha")
    admin_tok = _mint_jwt(sub="persona-admin-1", roles=["persona.admin"], tenant_id="tenant-alpha")
    approver_tok = _mint_jwt(sub="gov-approver-1", roles=["risk_owner", "governance_committee"], tenant_id="tenant-alpha")
    read_tok = _mint_jwt(sub="auditor-gw", roles=["viewer"], tenant_id="tenant-alpha")
    mut_hdr = {"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha"}
    read_hdr = {"Authorization": f"Bearer {read_tok}", "X-Tenant-Id": "tenant-alpha"}

    base_rev_a = stack_a["persona_client"].get(f"/api/personas/{pid_a}/tool-profile", headers=read_hdr).json()["active_revision"]
    tcr_a = stack_a["persona_client"].post(
        f"/api/personas/{pid_a}/tool-capability-requests",
        headers={**mut_hdr, "Idempotency-Key": "p03-gwa-tcr"},
        json=stack_a["make_tcr_body"](
            persona_id=pid_a,
            tenant_id="tenant-alpha",
            tool_name="market_data_get_snapshot",
            tool_version="1.0.0",
            dcs=["market_daily"],
            idem_suffix="gwa-1",
        ),
    ).json()
    req_id_a = tcr_a["request_id"]
    dec_id_a = tcr_a["governance_decision_id"]
    dec_doc_a = stack_a["gov_store"].get(dec_id_a)
    assert dec_doc_a is not None
    assert stack_a["gov_client"].post(
        f"/api/governance/approvals/{dec_id_a}/decide",
        headers={
            "Authorization": f"Bearer {approver_tok}",
            "Idempotency-Key": f"idem-dec-{dec_id_a}",
        },
        json={
            "expected_version": dec_doc_a.version,
            "actor_id": "gov-approver-1",
            "actor_role": "risk_owner",
            "outcome": "approved",
            "rationale": "Approve for gw timeout subcase A",
            "expires_at": (stack_a["now_box"][0] + timedelta(hours=24)).isoformat().replace("+00:00", "Z"),
            "grant_scope": {
                "decision_kind": "tool_use_grant",
                "tenant_id": "tenant-alpha",
                "persona_id": pid_a,
                "request_id": req_id_a,
                "request_version": str(tcr_a["version"]),
                "content_digest": tcr_a["content_digest"],
                "run_purpose": "daily_cycle",
                "granted_tools": ["market_data_get_snapshot"],
                "tool_version": "1.0.0",
                "schema_digest": MARKET_DATA_SCHEMA_DIGEST,
                "server_id": MARKET_DATA_MCP_SERVER_ID,
                "data_classes": ["market_daily"],
                "read_write_behavior": "read_only",
            },
        },
    ).status_code == 200

    rec_a = stack_a["persona_client"].post(
        f"/api/personas/{pid_a}/tool-lifecycle/recommendations",
        headers={**mut_hdr, "Idempotency-Key": "p03-gwa-rec"},
        json={
            "action": "propose_new_tool",
            "current_capability": "persona_memory_recall",
            "current_version": "1.0.0",
            "candidate_ref": "market_data_get_snapshot@1.0.0",
            "scope": {"tenant_id": "tenant-alpha", "persona_id": pid_a, "run_purpose": "daily_cycle"},
            "evidence_refs": ["hyp:p03-gwa"],
            "expected_effect": "Propose market_data_get_snapshot",
            "expected_profile_revision": base_rev_a,
            "request_id": req_id_a,
            "governance_decision_id": dec_id_a,
        },
    )
    assert rec_a.status_code == 201, rec_a.text
    rec_id_a = rec_a.json()["recommendation_id"]

    # Put approved propose_new_tool into pending (r2 applied, not synced).
    exec_pend_a = stack_a["persona_client"].post(
        f"/api/personas/{pid_a}/tool-lifecycle/recommendations/{rec_id_a}/execute",
        headers=mut_hdr,
        json={"decision_id": dec_id_a, "request_id": req_id_a, "sync_now": False},
    )
    assert exec_pend_a.status_code == 200, exec_pend_a.text
    assert exec_pend_a.json()["status"] == "applied_pending_sync"
    pending_rev_a = stack_a["persona_client"].get(f"/api/personas/{pid_a}/tool-profile", headers=read_hdr).json()["pending_revision"]
    assert pending_rev_a is not None

    orig_syncer_a = stack_a["profile_owner"]._gateway_syncer
    sync_calls_a = {"n": 0}

    def _reject_via_http_then_timeout(persona_dict: dict[str, Any], **kw: Any) -> dict[str, Any]:
        sync_calls_a["n"] += 1
        if sync_calls_a["n"] == 1:
            r_rej = stack_a["persona_client"].post(
                f"/api/personas/{pid_a}/tool-capability-requests/{req_id_a}/status",
                headers=mut_hdr,
                json={"status": "rejected", "reason": "rejected_during_gateway_sync"},
            )
            assert r_rej.status_code == 200, r_rej.text
            raise TimeoutError("gateway timed out after P1 rejection")
        return orig_syncer_a(persona_dict, **kw)

    stack_a["profile_owner"]._gateway_syncer = _reject_via_http_then_timeout
    reconc_a1 = stack_a["persona_client"].post(
        f"/api/personas/{pid_a}/tool-lifecycle/recommendations/reconcile",
        headers=mut_hdr,
        json={"recommendation_id": rec_id_a},
    )
    assert reconc_a1.status_code == 200, reconc_a1.text
    assert reconc_a1.json()["results"][0]["outcome"] == "request_rejected"
    assert reconc_a1.json()["results"][0]["status"] == "rejected"
    assert reconc_a1.json()["results"][0]["grant_mutated"] is False
    assert sync_calls_a["n"] == 2

    # P1 GET must stay rejected (NEVER overwritten back to applied).
    p1_a = stack_a["persona_client"].get(
        f"/api/personas/{pid_a}/tool-capability-requests/{req_id_a}",
        headers=read_hdr,
    ).json()
    assert p1_a["status"] == "rejected"
    prof_a = stack_a["persona_client"].get(f"/api/personas/{pid_a}/tool-profile", headers=read_hdr).json()
    assert prof_a["active_revision"] == base_rev_a
    assert prof_a["pending_revision"] is None
    assert dec_id_a in prof_a["revoked_decisions"]
    rev_a2 = next(r for r in prof_a["revisions"] if r["revision_id"] == pending_rev_a)
    assert rev_a2["state"] == "revoked"

    # Restore Gateway; retry reconcile, execute, and direct sync must NEVER activate r2.
    stack_a["profile_owner"]._gateway_syncer = orig_syncer_a
    reconc_a2 = stack_a["persona_client"].post(
        f"/api/personas/{pid_a}/tool-lifecycle/recommendations/reconcile",
        headers=mut_hdr,
        json={"recommendation_id": rec_id_a},
    )
    assert reconc_a2.status_code == 200
    assert reconc_a2.json()["results"][0]["outcome"] == "already_terminal"
    assert reconc_a2.json()["results"][0]["status"] == "rejected"
    sync_retry_a = stack_a["persona_client"].post(
        f"/api/personas/{pid_a}/tool-profile/sync",
        headers=mut_hdr,
        json={"revision_id": pending_rev_a, "decision_id": dec_id_a},
    )
    assert sync_retry_a.status_code == 409
    assert stack_a["persona_client"].get(f"/api/personas/{pid_a}/tool-profile", headers=read_hdr).json()["active_revision"] == base_rev_a
    assert stack_a["persona_client"].get(f"/api/personas/{pid_a}/tool-capability-requests/{req_id_a}", headers=read_hdr).json()["status"] == "rejected"

    # Subcase B: P1 rejected bypassing wrapper (pending NOT cleared by wrapper) then Gateway raises TimeoutError.
    stack_b = _build_stack(tmp_path / "case_b", monkeypatch)
    pid_b = "persona-p03-gw-b"
    stack_b["seed_persona"](pid_b, "tenant-alpha")
    base_rev_b = stack_b["persona_client"].get(f"/api/personas/{pid_b}/tool-profile", headers=read_hdr).json()["active_revision"]
    tcr_b = stack_b["persona_client"].post(
        f"/api/personas/{pid_b}/tool-capability-requests",
        headers={**mut_hdr, "Idempotency-Key": "p03-gwb-tcr"},
        json=stack_b["make_tcr_body"](
            persona_id=pid_b,
            tenant_id="tenant-alpha",
            tool_name="market_data_get_snapshot",
            tool_version="1.0.0",
            dcs=["market_daily"],
            idem_suffix="gwb-1",
        ),
    ).json()
    req_id_b = tcr_b["request_id"]
    dec_id_b = tcr_b["governance_decision_id"]
    dec_doc_b = stack_b["gov_store"].get(dec_id_b)
    assert dec_doc_b is not None
    assert stack_b["gov_client"].post(
        f"/api/governance/approvals/{dec_id_b}/decide",
        headers={
            "Authorization": f"Bearer {approver_tok}",
            "Idempotency-Key": f"idem-dec-{dec_id_b}",
        },
        json={
            "expected_version": dec_doc_b.version,
            "actor_id": "gov-approver-1",
            "actor_role": "risk_owner",
            "outcome": "approved",
            "rationale": "Approve for gw timeout subcase B",
            "expires_at": (stack_b["now_box"][0] + timedelta(hours=24)).isoformat().replace("+00:00", "Z"),
            "grant_scope": {
                "decision_kind": "tool_use_grant",
                "tenant_id": "tenant-alpha",
                "persona_id": pid_b,
                "request_id": req_id_b,
                "request_version": str(tcr_b["version"]),
                "content_digest": tcr_b["content_digest"],
                "run_purpose": "daily_cycle",
                "granted_tools": ["market_data_get_snapshot"],
                "tool_version": "1.0.0",
                "schema_digest": MARKET_DATA_SCHEMA_DIGEST,
                "server_id": MARKET_DATA_MCP_SERVER_ID,
                "data_classes": ["market_daily"],
                "read_write_behavior": "read_only",
            },
        },
    ).status_code == 200

    rec_b = stack_b["persona_client"].post(
        f"/api/personas/{pid_b}/tool-lifecycle/recommendations",
        headers={**mut_hdr, "Idempotency-Key": "p03-gwb-rec"},
        json={
            "action": "propose_new_tool",
            "current_capability": "persona_memory_recall",
            "current_version": "1.0.0",
            "candidate_ref": "market_data_get_snapshot@1.0.0",
            "scope": {"tenant_id": "tenant-alpha", "persona_id": pid_b, "run_purpose": "daily_cycle"},
            "evidence_refs": ["hyp:p03-gwb"],
            "expected_effect": "Propose market_data_get_snapshot bypass",
            "expected_profile_revision": base_rev_b,
            "request_id": req_id_b,
            "governance_decision_id": dec_id_b,
        },
    )
    assert rec_b.status_code == 201, rec_b.text
    rec_id_b = rec_b.json()["recommendation_id"]

    exec_pend_b = stack_b["persona_client"].post(
        f"/api/personas/{pid_b}/tool-lifecycle/recommendations/{rec_id_b}/execute",
        headers=mut_hdr,
        json={"decision_id": dec_id_b, "request_id": req_id_b, "sync_now": False},
    )
    assert exec_pend_b.status_code == 200
    pending_rev_b = stack_b["persona_client"].get(f"/api/personas/{pid_b}/tool-profile", headers=read_hdr).json()["pending_revision"]
    assert pending_rev_b is not None

    req_owner_b = stack_b["profile_owner"].requests
    orig_syncer_b = stack_b["profile_owner"]._gateway_syncer
    sync_calls_b = {"n": 0}

    def _reject_bypassing_wrapper_then_timeout(persona_dict: dict[str, Any], **kw: Any) -> dict[str, Any]:
        sync_calls_b["n"] += 1
        if sync_calls_b["n"] == 1:
            type(req_owner_b).transition_terminal_status(
                req_owner_b,
                persona_id=pid_b,
                tenant_id="tenant-alpha",
                request_id=req_id_b,
                status="rejected",
                actor_id="gov-bypass",
                reason="rejected_bypassing_wrapper",
            )
            raise TimeoutError("gateway timed out after wrapper-bypass rejection")
        return orig_syncer_b(persona_dict, **kw)

    stack_b["profile_owner"]._gateway_syncer = _reject_bypassing_wrapper_then_timeout
    reconc_b1 = stack_b["persona_client"].post(
        f"/api/personas/{pid_b}/tool-lifecycle/recommendations/reconcile",
        headers=mut_hdr,
        json={"recommendation_id": rec_id_b},
    )
    assert reconc_b1.status_code == 200, reconc_b1.text
    res_b1 = reconc_b1.json()["results"][0]
    assert res_b1["outcome"] == "request_rejected"
    assert res_b1["status"] == "rejected"
    assert res_b1["grant_mutated"] is False
    assert sync_calls_b["n"] == 2

    # Verify P1 preserved as rejected and pending revision revoked immediately.
    assert stack_b["persona_client"].get(
        f"/api/personas/{pid_b}/tool-capability-requests/{req_id_b}",
        headers=read_hdr,
    ).json()["status"] == "rejected"
    prof_b1 = stack_b["persona_client"].get(f"/api/personas/{pid_b}/tool-profile", headers=read_hdr).json()
    assert prof_b1["active_revision"] == base_rev_b
    assert prof_b1["pending_revision"] is None
    assert dec_id_b in prof_b1["revoked_decisions"]

    # Recover Gateway and reconcile again -> must NOT execute or activate r2.
    stack_b["profile_owner"]._gateway_syncer = orig_syncer_b
    reconc_b2 = stack_b["persona_client"].post(
        f"/api/personas/{pid_b}/tool-lifecycle/recommendations/reconcile",
        headers=mut_hdr,
        json={"recommendation_id": rec_id_b},
    )
    assert reconc_b2.status_code == 200
    assert reconc_b2.json()["results"][0]["outcome"] == "already_terminal"
    assert reconc_b2.json()["results"][0]["status"] == "rejected"
    assert reconc_b2.json()["results"][0]["grant_mutated"] is False
    prof_b2 = stack_b["persona_client"].get(f"/api/personas/{pid_b}/tool-profile", headers=read_hdr).json()
    assert prof_b2["active_revision"] == base_rev_b
    assert prof_b2["pending_revision"] is None
    assert "market_data_get_snapshot" not in prof_b2["active_grants"]
    assert stack_b["persona_client"].get(
        f"/api/personas/{pid_b}/tool-capability-requests/{req_id_b}",
        headers=read_hdr,
    ).json()["status"] == "rejected"


def test_p03_mismatched_request_decision_binding_rejected_and_legacy_isolated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #9114 re-review #2: reject mismatched P1 request/decision pairs, avoid OR tombstone, and isolate legacy rows."""
    from services.persona.tool_lifecycle_governance import _tombstone_pending_revision_for_request_or_decision

    stack = _build_stack(tmp_path, monkeypatch)
    pid = "persona-p03-bind"
    stack["seed_persona"](pid, "tenant-alpha")
    admin_tok = _mint_jwt(sub="persona-admin-1", roles=["persona.admin"], tenant_id="tenant-alpha")
    approver_tok = _mint_jwt(sub="gov-approver-1", roles=["risk_owner", "governance_committee"], tenant_id="tenant-alpha")
    read_tok = _mint_jwt(sub="auditor-bind", roles=["viewer"], tenant_id="tenant-alpha")
    mut_hdr = {"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha"}
    read_hdr = {"Authorization": f"Bearer {read_tok}", "X-Tenant-Id": "tenant-alpha"}

    base_rev = stack["persona_client"].get(f"/api/personas/{pid}/tool-profile", headers=read_hdr).json()["active_revision"]

    def _approve_req(tool_name: str, schema_digest: str, server_id: str, suffix: str) -> tuple[str, str]:
        tcr = stack["persona_client"].post(
            f"/api/personas/{pid}/tool-capability-requests",
            headers={**mut_hdr, "Idempotency-Key": f"p03-bind-{suffix}"},
            json=stack["make_tcr_body"](
                persona_id=pid,
                tenant_id="tenant-alpha",
                tool_name=tool_name,
                tool_version="1.0.0",
                dcs=["market_daily"],
                idem_suffix=suffix,
            ),
        ).json()
        rid = tcr["request_id"]
        did = tcr["governance_decision_id"]
        dec_doc = stack["gov_store"].get(did)
        assert dec_doc is not None
        resp = stack["gov_client"].post(
            f"/api/governance/approvals/{did}/decide",
            headers={
                "Authorization": f"Bearer {approver_tok}",
                "Idempotency-Key": f"idem-dec-{did}",
            },
            json={
                "expected_version": dec_doc.version,
                "actor_id": "gov-approver-1",
                "actor_role": "risk_owner",
                "outcome": "approved",
                "rationale": f"Approve {suffix}",
                "expires_at": (stack["now_box"][0] + timedelta(hours=24)).isoformat().replace("+00:00", "Z"),
                "grant_scope": {
                    "decision_kind": "tool_use_grant",
                    "tenant_id": "tenant-alpha",
                    "persona_id": pid,
                    "request_id": rid,
                    "request_version": str(tcr["version"]),
                    "content_digest": tcr["content_digest"],
                    "run_purpose": "daily_cycle",
                    "granted_tools": [tool_name],
                    "tool_version": "1.0.0",
                    "schema_digest": schema_digest,
                    "server_id": server_id,
                    "data_classes": ["market_daily"],
                    "read_write_behavior": "read_only",
                },
            },
        )
        assert resp.status_code == 200, resp.text
        return rid, did

    req_a, dec_a = _approve_req("market_data_get_snapshot", MARKET_DATA_SCHEMA_DIGEST, MARKET_DATA_MCP_SERVER_ID, "a")
    req_b, dec_b = _approve_req("pricing_run_analytics", PRICING_ANALYTICS_SCHEMA_DIGEST, PRICING_ANALYTICS_MCP_SERVER_ID, "b")

    # Apply B only (no sync) so pending_revision belongs to B.
    applied_b, _ = stack["profile_owner"].apply_approved_decision(
        persona_id=pid,
        tenant_id="tenant-alpha",
        request_id=req_b,
        decision_id=dec_b,
        expected_base_revision=base_rev,
        actor_id="persona-admin-1",
    )
    rev_b = applied_b["revision_id"]

    # New submission mixing request_id=A + governance_decision_id=B MUST fail closed 422.
    bad_submit = stack["persona_client"].post(
        f"/api/personas/{pid}/tool-lifecycle/recommendations",
        headers={**mut_hdr, "Idempotency-Key": "p03-bind-bad-submit"},
        json={
            "action": "propose_new_tool",
            "current_capability": "persona_memory_recall",
            "current_version": "1.0.0",
            "candidate_ref": "pricing_run_analytics@1.0.0",
            "scope": {"tenant_id": "tenant-alpha", "persona_id": pid, "run_purpose": "daily_cycle"},
            "evidence_refs": ["hyp:p03-bind-bad"],
            "expected_effect": "Mismatched request A and decision B",
            "expected_profile_revision": base_rev,
            "request_id": req_a,
            "governance_decision_id": dec_b,
        },
    )
    assert bad_submit.status_code == 422, bad_submit.text
    assert bad_submit.json()["detail"]["reason"] == "decision_request_binding_mismatch"

    # Direct tombstone helper with mismatched (req_a, dec_b) must NOT touch B.
    assert (
        _tombstone_pending_revision_for_request_or_decision(
            stack["profile_owner"],
            persona_id=pid,
            tenant_id="tenant-alpha",
            request_id=req_a,
            decision_id=dec_b,
            actor_id="persona-admin-1",
            reason="request_rejected",
            governance_state="rejected",
        )
        is False
    )

    # Inject a pre-existing mismatched legacy recommendation (request_id=A, governance_decision_id=B).
    legacy_rec_id = f"tlr-{pid}-legacy-mismatch"

    def _inject_legacy(cur: Any) -> dict[str, Any]:
        st = stack["profile_owner"]._ensure_state_dict(cur)
        st["lifecycle_recommendations"] = [
            *list(st.get("lifecycle_recommendations") or []),
            {
                "schema_version": "persona_tool_lifecycle_recommendation.v1",
                "recommendation_id": legacy_rec_id,
                "idempotency_key": "legacy-mismatch-key",
                "content_digest": "legacy-mismatch-digest",
                "persona_id": pid,
                "tenant_id": "tenant-alpha",
                "action": "propose_new_tool",
                "current_capability": "persona_memory_recall",
                "current_version": "1.0.0",
                "candidate_ref": "pricing_run_analytics@1.0.0",
                "scope": {"tenant_id": "tenant-alpha", "persona_id": pid, "run_purpose": "daily_cycle"},
                "evidence_refs": ["hyp:legacy-mismatch"],
                "alternatives": [],
                "affected_workflows": ["persona_daily_cycle"],
                "expected_effect": "Legacy mismatched row",
                "expected_profile_revision": base_rev,
                "request_id": req_a,
                "governance_decision_id": dec_b,
                "emergency": False,
                "risk_clue_only": False,
                "status": "pending_governance_decision",
                "grant_mutated": False,
                "facts": {},
            },
        ]
        return {"tool_profile_state": st}

    ok, _ = stack["persona_owner"].try_metadata_cas(
        pid, guard=lambda _c: True, metadata_updates=_inject_legacy, actor_id="legacy-seed"
    )
    assert ok

    # Rejecting A must NOT revoke B or clear B's pending revision.
    r_rej_a = stack["persona_client"].post(
        f"/api/personas/{pid}/tool-capability-requests/{req_a}/status",
        headers=mut_hdr,
        json={"status": "rejected", "reason": "deny_a_only"},
    )
    assert r_rej_a.status_code == 200, r_rej_a.text

    prof_after_a = stack["persona_client"].get(f"/api/personas/{pid}/tool-profile", headers=read_hdr).json()
    assert prof_after_a["pending_revision"] == rev_b
    assert dec_b not in prof_after_a["revoked_decisions"]
    rev_b_state = next(r for r in prof_after_a["revisions"] if r["revision_id"] == rev_b)
    assert rev_b_state["state"] == "applied"

    # Reconcile isolates the legacy mismatched row without mutating or revoking B.
    reconc = stack["persona_client"].post(
        f"/api/personas/{pid}/tool-lifecycle/recommendations/reconcile",
        headers=mut_hdr,
        json={},
    )
    assert reconc.status_code == 200, reconc.text
    by_id = {row["recommendation_id"]: row for row in reconc.json()["results"]}
    assert by_id[legacy_rec_id]["outcome"] == "decision_request_binding_mismatch"
    assert by_id[legacy_rec_id]["grant_mutated"] is False

    # Executing the legacy mismatched row fails closed 422.
    exec_bad = stack["persona_client"].post(
        f"/api/personas/{pid}/tool-lifecycle/recommendations/{legacy_rec_id}/execute",
        headers=mut_hdr,
        json={"decision_id": dec_b, "request_id": req_a, "sync_now": True},
    )
    assert exec_bad.status_code == 422, exec_bad.text
    assert exec_bad.json()["detail"]["reason"] == "decision_request_binding_mismatch"

    # B can still be cleanly synced and activated.
    sync_b = stack["persona_client"].post(
        f"/api/personas/{pid}/tool-profile/sync",
        headers=mut_hdr,
        json={"revision_id": rev_b, "decision_id": dec_b},
    )
    assert sync_b.status_code == 200, sync_b.text
    assert sync_b.json()["active_revision"] == rev_b
    assert "pricing_run_analytics" in sync_b.json()["active_grants"]


def test_p03_long_persona_id_and_tool_version_bounded_producer_idempotency_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #9114 re-review #3: long persona_id + r2 revision + 64-char tool_version keep producer idempotency_key <= 200."""
    stack = _build_stack(tmp_path, monkeypatch)
    pid = "persona-01234567-89ab-cdef-0123-456789abcdef"
    stack["seed_persona"](pid, "tenant-alpha")
    admin_tok = _mint_jwt(sub="persona-admin-1", roles=["persona.admin"], tenant_id="tenant-alpha")
    read_tok = _mint_jwt(sub="auditor-long", roles=["viewer"], tenant_id="tenant-alpha")
    mut_hdr = {"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha"}
    read_hdr = {"Authorization": f"Bearer {read_tok}", "X-Tenant-Id": "tenant-alpha"}

    stack["grant_tool_e2e"](
        persona_id=pid,
        tenant_id="tenant-alpha",
        tool_name="pricing_run_analytics",
        tool_version="1.0.0",
        schema_digest=PRICING_ANALYTICS_SCHEMA_DIGEST,
        server_id=PRICING_ANALYTICS_MCP_SERVER_ID,
        data_classes=["market_daily"],
        idem_suffix="long-r2",
    )
    long_ver = "a" * 64
    receipts = [
        _make_p3a_receipt(
            source_event_id=f"evt-long-{i}",
            attempt_id=f"att-long-{i}",
            persona_id=pid,
            tenant_id="tenant-alpha",
            work_ref=f"wk-long-{i}",
            tool_id="persona_memory_recall",
            tool_version=long_ver,
            outcome="ok",
        )
        for i in (1, 2)
    ]

    r_first = stack["persona_client"].post(
        f"/api/personas/{pid}/tool-measurements/receipts",
        headers={**mut_hdr, "Idempotency-Key": "p03-long-receipts"},
        json={"receipts": receipts},
    )
    assert r_first.status_code == 201, r_first.text

    r_retry = stack["persona_client"].post(
        f"/api/personas/{pid}/tool-measurements/receipts",
        headers={**mut_hdr, "Idempotency-Key": "p03-long-receipts"},
        json={"receipts": receipts},
    )
    assert r_retry.status_code == 200, r_retry.text

    recs = stack["persona_client"].get(
        f"/api/personas/{pid}/tool-lifecycle/recommendations",
        headers=read_hdr,
    ).json()["items"]
    assert len(recs) == 1
    rec = recs[0]
    assert rec["action"] == "retain"
    assert rec["current_capability"] == "persona_memory_recall"
    assert rec["current_version"] == long_ver
    assert rec["idempotency_key"].startswith("auto-meas:")
    assert len(rec["idempotency_key"]) <= 200
    assert rec["grant_mutated"] is False


def test_p03_governance_revoke_after_snapshot_or_effective_transition_converges_and_preserves_valid_grants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #9114 round-6 regression (AC2): revoking inherited grant A or own grant B in live
    Governance after _issue_capability_snapshot writes or after
    _record_request_apply_transition_guarded(status='effective') writes must never return
    executed/grant_mutated=True, must converge owner/Gateway/snapshot safely while preserving
    valid grants, and must handle /retry-pending and /recommendations/reconcile cleanly."""

    def _setup_case(
        sub_name: str, *, include_surviving_c: bool = False
    ) -> dict[str, Any]:
        sub_dir = tmp_path / sub_name
        sub_dir.mkdir(parents=True, exist_ok=True)
        now_box = [_t0()]
        stack = _build_stack(sub_dir, monkeypatch, clock=now_box)
        pid = f"persona-p03-r6-{sub_name.replace('_', '-')}"
        stack["seed_persona"](pid, "tenant-alpha")
        admin_tok = _mint_jwt(sub="persona-admin-1", roles=["persona.admin"], tenant_id="tenant-alpha")
        approver_tok = _mint_jwt(
            sub="gov-approver-1",
            roles=["risk_owner", "governance_committee"],
            tenant_id="tenant-alpha",
        )
        reader_tok = _mint_jwt(sub="auditor-1", roles=["viewer"], tenant_id="tenant-alpha")
        mut_hdr = {"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha"}
        read_hdr = {"Authorization": f"Bearer {reader_tok}", "X-Tenant-Id": "tenant-alpha"}

        def _submit_tcr(tool_name: str, idem: str) -> tuple[dict[str, Any], str]:
            resp = stack["persona_client"].post(
                f"/api/personas/{pid}/tool-capability-requests",
                headers={**mut_hdr, "Idempotency-Key": idem},
                json=stack["make_tcr_body"](
                    persona_id=pid,
                    tenant_id="tenant-alpha",
                    tool_name=tool_name,
                    tool_version="1.0.0",
                    dcs=["market_daily", "governed_research"],
                    idem_suffix=idem,
                ),
            )
            assert resp.status_code in (200, 201), resp.text
            data = resp.json()
            return data, data["governance_decision_id"]

        def _decide(dec_id: str, *, grant_scope: dict[str, Any]) -> None:
            dec_obj = stack["gov_store"].get(dec_id)
            r = stack["gov_client"].post(
                f"/api/governance/approvals/{dec_id}/decide",
                headers={"Authorization": f"Bearer {approver_tok}", "Idempotency-Key": f"dec-{dec_id}"},
                json={
                    "expected_version": dec_obj.version,
                    "actor_id": "gov-approver-1",
                    "actor_role": "risk_owner",
                    "outcome": "approved",
                    "rationale": "round-6 deterministic replay",
                    "expires_at": (now_box[0] + timedelta(seconds=3600)).isoformat().replace("+00:00", "Z"),
                    "grant_scope": grant_scope,
                },
            )
            assert r.status_code == 200, r.text

        def _revoke_live(dec_id: str, idem: str) -> None:
            dec_obj = stack["gov_store"].get(dec_id)
            r = stack["gov_client"].post(
                f"/api/governance/approvals/{dec_id}/revoke",
                headers={"Authorization": f"Bearer {approver_tok}", "Idempotency-Key": idem},
                json={
                    "expected_version": dec_obj.version,
                    "actor_id": "gov-approver-1",
                    "actor_role": "risk_owner",
                },
            )
            assert r.status_code == 200, r.text
            live_ev = stack["profile_owner"]._read_governance_decision(dec_id)
            assert live_ev.decision_state == "revoked"
            assert live_ev.revoked_at is not None

        def _snap_state() -> tuple[set[str], set[str], set[str]]:
            snap = stack["cap_owner"].get_for_persona(pid, "daily_cycle").model_dump(mode="json")
            meta = snap.get("metadata") if isinstance(snap.get("metadata"), dict) else {}
            return (
                set(snap.get("effective_tools") or []),
                set((meta.get("granted_tools") or {}).keys()),
                set((meta.get("tool_pins") or {}).keys()),
            )

        def _gw_state() -> tuple[str | None, set[str], set[str]]:
            from integrations.openclaw.persona_agent_sync import readback_agent_tool_profile

            rb = readback_agent_tool_profile(_make_gateway_cli_runner(stack["agents_state"]), pid)
            return (
                rb.get("profile_revision"),
                set(((rb.get("tools") or {}).get("allow") or [])),
                set((rb.get("pantheon_tool_grants") or {}).keys()),
            )

        g_a = stack["grant_tool_e2e"](
            persona_id=pid,
            tenant_id="tenant-alpha",
            tool_name="market_data_get_snapshot",
            tool_version="1.0.0",
            schema_digest=MARKET_DATA_SCHEMA_DIGEST,
            server_id=MARKET_DATA_MCP_SERVER_ID,
            idem_suffix=f"r6-a-{sub_name}",
        )
        req_c = None
        dec_c = None
        if include_surviving_c:
            g_c = stack["grant_tool_e2e"](
                persona_id=pid,
                tenant_id="tenant-alpha",
                tool_name="research_run_backtest",
                tool_version="1.0.0",
                schema_digest=RESEARCH_BACKTEST_SCHEMA_DIGEST,
                server_id="research-worker-gateway",
                idem_suffix=f"r6-c-{sub_name}",
            )
            req_c = g_c["request_id"]
            dec_c = g_c["decision_id"]

        base_rev = stack["persona_client"].get(
            f"/api/personas/{pid}/tool-profile", headers=read_hdr
        ).json()["active_revision"]

        req_b, dec_b = _submit_tcr("pricing_run_analytics", f"r6-b-{sub_name}")
        rec_b_resp = stack["persona_client"].post(
            f"/api/personas/{pid}/tool-lifecycle/recommendations",
            headers={**mut_hdr, "Idempotency-Key": f"r6-rec-b-{sub_name}"},
            json={
                "action": "propose_new_tool",
                "current_capability": "persona_memory_recall",
                "current_version": "1.0.0",
                "candidate_ref": "pricing_run_analytics@1.0.0",
                "scope": {"tenant_id": "tenant-alpha", "persona_id": pid, "run_purpose": "daily_cycle"},
                "evidence_refs": [f"hyp:r6-{sub_name}"],
                "expected_effect": "PR #9114 round-6 revoke race check",
                "expected_profile_revision": base_rev,
                "request_id": req_b["request_id"],
                "governance_decision_id": dec_b,
            },
        )
        assert rec_b_resp.status_code == 201, rec_b_resp.text
        rec_b = rec_b_resp.json()

        _decide(
            dec_b,
            grant_scope={
                "decision_kind": "tool_use_grant",
                "tenant_id": "tenant-alpha",
                "persona_id": pid,
                "request_id": req_b["request_id"],
                "request_version": str(req_b["version"]),
                "content_digest": req_b["content_digest"],
                "run_purpose": "daily_cycle",
                "granted_tools": ["pricing_run_analytics"],
                "tool_version": "1.0.0",
                "schema_digest": PRICING_ANALYTICS_SCHEMA_DIGEST,
                "server_id": PRICING_ANALYTICS_MCP_SERVER_ID,
                "data_classes": ["market_daily", "governed_research"],
                "read_write_behavior": "read_only",
            },
        )

        # First execute fails with transient Gateway 503 -> applied_pending_sync with r3 applied.
        orig_syncer = stack["profile_owner"]._gateway_syncer
        fail_once = {"flag": True}

        def _flaky_syncer(*args: Any, **kwargs: Any) -> dict[str, Any]:
            if fail_once["flag"]:
                fail_once["flag"] = False
                raise RuntimeError("simulated_gateway_timeout")
            return orig_syncer(*args, **kwargs)

        stack["profile_owner"]._gateway_syncer = _flaky_syncer
        exec_503 = stack["persona_client"].post(
            f"/api/personas/{pid}/tool-lifecycle/recommendations/{rec_b['recommendation_id']}/execute",
            headers=mut_hdr,
            json={"decision_id": dec_b, "request_id": req_b["request_id"], "sync_now": True},
        )
        assert exec_503.status_code == 503, exec_503.text
        stack["profile_owner"]._gateway_syncer = orig_syncer

        mid_state = stack["profile_owner"].get_profile_state(persona_id=pid, tenant_id="tenant-alpha")
        r3_id = mid_state["pending_revision"]
        assert r3_id is not None and r3_id != base_rev
        mid_rec = stack["persona_client"].get(
            f"/api/personas/{pid}/tool-lifecycle/recommendations/{rec_b['recommendation_id']}",
            headers=read_hdr,
        ).json()
        assert mid_rec["status"] == "applied_pending_sync"

        return {
            "stack": stack,
            "pid": pid,
            "mut_hdr": mut_hdr,
            "read_hdr": read_hdr,
            "req_a": g_a["request_id"],
            "dec_a": g_a["decision_id"],
            "req_b": req_b["request_id"],
            "dec_b": dec_b,
            "req_c": req_c,
            "dec_c": dec_c,
            "rec_b_id": rec_b["recommendation_id"],
            "r3_id": r3_id,
            "base_rev": base_rev,
            "revoke_live": _revoke_live,
            "snap_state": _snap_state,
            "gw_state": _gw_state,
        }

    # 4 combinations: timing x revoke_target
    for timing in ("after_snapshot_before_activate", "after_effective_transition_before_return"):
        for revoke_target in ("A", "B"):
            sub_name = f"{timing}_{revoke_target}"
            ctx = _setup_case(sub_name)
            stack = ctx["stack"]
            pid = ctx["pid"]
            mut_hdr = ctx["mut_hdr"]
            read_hdr = ctx["read_hdr"]
            target_dec = ctx["dec_a"] if revoke_target == "A" else ctx["dec_b"]
            triggered = {"done": False}

            if timing == "after_snapshot_before_activate":
                orig_issue = stack["profile_owner"]._issue_capability_snapshot

                def _issue_then_revoke(**kw: Any) -> dict[str, Any]:
                    snap = orig_issue(**kw)
                    if not triggered["done"]:
                        triggered["done"] = True
                        ctx["revoke_live"](target_dec, f"rev-{sub_name}")
                    return snap

                stack["profile_owner"]._issue_capability_snapshot = _issue_then_revoke
                try:
                    reconc_resp = stack["persona_client"].post(
                        f"/api/personas/{pid}/tool-lifecycle/recommendations/reconcile",
                        headers=mut_hdr,
                        json={"recommendation_id": ctx["rec_b_id"]},
                    )
                finally:
                    stack["profile_owner"]._issue_capability_snapshot = orig_issue
            else:
                orig_rec = stack["profile_owner"]._record_request_apply_transition_guarded

                def _rec_then_revoke(**kw: Any) -> Any:
                    out = orig_rec(**kw)
                    if not triggered["done"] and kw.get("status") == "effective":
                        triggered["done"] = True
                        ctx["revoke_live"](target_dec, f"rev-{sub_name}")
                    return out

                stack["profile_owner"]._record_request_apply_transition_guarded = _rec_then_revoke
                try:
                    reconc_resp = stack["persona_client"].post(
                        f"/api/personas/{pid}/tool-lifecycle/recommendations/reconcile",
                        headers=mut_hdr,
                        json={"recommendation_id": ctx["rec_b_id"]},
                    )
                finally:
                    stack["profile_owner"]._record_request_apply_transition_guarded = orig_rec

            assert triggered["done"] is True
            assert reconc_resp.status_code == 200, reconc_resp.text
            row = reconc_resp.json()["results"][0]
            assert row["outcome"] != "executed", f"{sub_name}: {row}"
            assert row["grant_mutated"] is False, f"{sub_name}: {row}"

            st_now = stack["profile_owner"].get_profile_state(persona_id=pid, tenant_id="tenant-alpha")
            r3_row = next(r for r in st_now["revisions"] if r["revision_id"] == ctx["r3_id"])
            assert r3_row["state"] != "effective", f"{sub_name}: r3 stayed effective"
            gw_rev, gw_allow, gw_grants = ctx["gw_state"]()
            snap_eff, snap_granted, snap_pins = ctx["snap_state"]()
            assert gw_rev == st_now["active_revision"]

            if revoke_target == "B":
                assert row["outcome"] == "decision_revoked", row
                assert row["status"] == "revoked", row
                assert row["reason"] == "approval_revoked_during_sync", row
                assert row.get("gateway_verified") is True, row
                assert r3_row["state"] == "revoked"
                assert ctx["dec_b"] in st_now["revoked_decisions"]
                assert stack["profile_owner"].requests.get(
                    persona_id=pid, tenant_id="tenant-alpha", request_id=ctx["req_b"]
                )["status"] == "revoked"
                # Valid grant A preserved; revoked B absent everywhere.
                assert set(st_now["active_grants"].keys()) == {"market_data_get_snapshot"}
                assert "market_data_get_snapshot" in gw_allow
                assert "pricing_run_analytics" not in gw_allow
                assert gw_grants == {"market_data_get_snapshot"}
                assert "market_data_get_snapshot" in snap_eff
                assert "pricing_run_analytics" not in snap_eff
                assert snap_granted == {"market_data_get_snapshot"}
                assert "market_data_get_snapshot" in snap_pins
                assert "pricing_run_analytics" not in snap_pins

                # Direct sync of r3 fails closed 409 approval_revoked.
                direct_sync = stack["persona_client"].post(
                    f"/api/personas/{pid}/tool-profile/sync",
                    headers=mut_hdr,
                    json={"revision_id": ctx["r3_id"], "decision_id": ctx["dec_b"]},
                )
                assert direct_sync.status_code == 409, direct_sync.text
                assert direct_sync.json()["detail"]["reason"] == "approval_revoked"

                # /retry-pending and replay /reconcile keep B excluded and A preserved.
                rp = stack["persona_client"].post(
                    f"/api/personas/{pid}/tool-capability-requests/retry-pending",
                    headers=mut_hdr,
                )
                assert rp.status_code == 200, rp.text
                reconc_2 = stack["persona_client"].post(
                    f"/api/personas/{pid}/tool-lifecycle/recommendations/reconcile",
                    headers=mut_hdr,
                    json={"recommendation_id": ctx["rec_b_id"]},
                )
                assert reconc_2.status_code == 200, reconc_2.text
                assert reconc_2.json()["results"][0]["status"] == "revoked"
                st_post = stack["profile_owner"].get_profile_state(persona_id=pid, tenant_id="tenant-alpha")
                _, gw_allow_post, gw_grants_post = ctx["gw_state"]()
                snap_eff_post, snap_granted_post, snap_pins_post = ctx["snap_state"]()
                assert set(st_post["active_grants"].keys()) == {"market_data_get_snapshot"}
                assert "market_data_get_snapshot" in gw_allow_post
                assert "pricing_run_analytics" not in gw_allow_post
                assert gw_grants_post == {"market_data_get_snapshot"}
                assert "market_data_get_snapshot" in snap_eff_post
                assert "pricing_run_analytics" not in snap_eff_post
                assert snap_granted_post == {"market_data_get_snapshot"}
                assert "market_data_get_snapshot" in snap_pins_post
                assert "pricing_run_analytics" not in snap_pins_post
            else:
                # revoke_target == "A"
                assert row["status"] == "applied_pending_sync", row
                assert row["reason"] == "inherited_grant_revoked_during_sync", row
                assert row.get("gateway_verified") is True, row
                assert r3_row["state"] == "superseded"
                assert ctx["dec_a"] in st_now["revoked_decisions"]
                assert ctx["dec_b"] not in st_now["revoked_decisions"]
                assert stack["profile_owner"].requests.get(
                    persona_id=pid, tenant_id="tenant-alpha", request_id=ctx["req_a"]
                )["status"] == "revoked"
                # Revoked A absent everywhere; valid B preserved when already activated at timing 2.
                expected_mid = (
                    {"pricing_run_analytics"}
                    if timing == "after_effective_transition_before_return"
                    else set()
                )
                assert set(st_now["active_grants"].keys()) == expected_mid
                assert "market_data_get_snapshot" not in gw_allow
                assert gw_grants == expected_mid
                assert "market_data_get_snapshot" not in snap_eff
                assert snap_granted == expected_mid
                assert "market_data_get_snapshot" not in snap_pins
                if expected_mid:
                    assert "pricing_run_analytics" in gw_allow
                    assert "pricing_run_analytics" in snap_eff
                    assert "pricing_run_analytics" in snap_pins
                else:
                    assert "pricing_run_analytics" not in gw_allow
                    assert "pricing_run_analytics" not in snap_eff
                    assert "pricing_run_analytics" not in snap_pins

                # Direct sync of superseded r3 fails closed 409 revision_not_activatable.
                direct_sync = stack["persona_client"].post(
                    f"/api/personas/{pid}/tool-profile/sync",
                    headers=mut_hdr,
                    json={"revision_id": ctx["r3_id"], "decision_id": ctx["dec_b"]},
                )
                assert direct_sync.status_code == 409, direct_sync.text
                assert direct_sync.json()["detail"]["reason"] == "revision_not_activatable"

                # /retry-pending cleanly converges / executes B on a safe revision without A.
                rp = stack["persona_client"].post(
                    f"/api/personas/{pid}/tool-capability-requests/retry-pending",
                    headers=mut_hdr,
                )
                assert rp.status_code == 200, rp.text
                reconc_2 = stack["persona_client"].post(
                    f"/api/personas/{pid}/tool-lifecycle/recommendations/reconcile",
                    headers=mut_hdr,
                    json={"recommendation_id": ctx["rec_b_id"]},
                )
                assert reconc_2.status_code == 200, reconc_2.text
                st_post = stack["profile_owner"].get_profile_state(persona_id=pid, tenant_id="tenant-alpha")
                assert st_post["active_revision"] != ctx["r3_id"]
                assert set(st_post["active_grants"].keys()) == {"pricing_run_analytics"}
                gw_rev_post, gw_allow_post, gw_grants_post = ctx["gw_state"]()
                snap_eff_post, snap_granted_post, snap_pins_post = ctx["snap_state"]()
                assert gw_rev_post == st_post["active_revision"]
                assert "market_data_get_snapshot" not in gw_allow_post
                assert "pricing_run_analytics" in gw_allow_post
                assert gw_grants_post == {"pricing_run_analytics"}
                assert "market_data_get_snapshot" not in snap_eff_post
                assert "pricing_run_analytics" in snap_eff_post
                assert snap_granted_post == {"pricing_run_analytics"}
                assert "market_data_get_snapshot" not in snap_pins_post
                assert "pricing_run_analytics" in snap_pins_post
                rec_b_post = stack["persona_client"].get(
                    f"/api/personas/{pid}/tool-lifecycle/recommendations/{ctx['rec_b_id']}",
                    headers=read_hdr,
                ).json()
                assert rec_b_post["status"] == "executed"

    # Additional rollback-outage + surviving valid grant C subcase:
    # A & C effective, B retrying after 503; revoke A after snapshot AND fail rollback Gateway once.
    ctx_c = _setup_case("rollback_outage_preserve_c", include_surviving_c=True)
    stack_c = ctx_c["stack"]
    pid_c = ctx_c["pid"]
    orig_syncer_c = stack_c["profile_owner"]._gateway_syncer
    orig_issue_c = stack_c["profile_owner"]._issue_capability_snapshot
    gw_calls = {"n": 0}

    def _sync_then_fail_rollback(persona_dict: dict[str, Any], **kw: Any) -> dict[str, Any]:
        gw_calls["n"] += 1
        if gw_calls["n"] == 2:
            raise TimeoutError("rollback gateway outage")
        return orig_syncer_c(persona_dict, **kw)

    def _issue_then_revoke_a(**kw: Any) -> dict[str, Any]:
        snap = orig_issue_c(**kw)
        ctx_c["revoke_live"](ctx_c["dec_a"], "rev-outage-preserve-c")
        return snap

    stack_c["profile_owner"]._gateway_syncer = _sync_then_fail_rollback
    stack_c["profile_owner"]._issue_capability_snapshot = _issue_then_revoke_a
    try:
        reconc_outage = stack_c["persona_client"].post(
            f"/api/personas/{pid_c}/tool-lifecycle/recommendations/reconcile",
            headers=ctx_c["mut_hdr"],
            json={"recommendation_id": ctx_c["rec_b_id"]},
        )
    finally:
        stack_c["profile_owner"]._issue_capability_snapshot = orig_issue_c

    assert reconc_outage.status_code == 200, reconc_outage.text
    row_out = reconc_outage.json()["results"][0]
    assert row_out["reason"] == "inherited_grant_revoked_during_sync", row_out
    assert row_out["grant_mutated"] is False, row_out
    assert row_out["gateway_verified"] is False, row_out

    st_dirty = stack_c["profile_owner"].get_profile_state(persona_id=pid_c, tenant_id="tenant-alpha")
    assert set(st_dirty["active_grants"].keys()) == {"research_run_backtest"}
    active_dirty = next(r for r in st_dirty["revisions"] if r["revision_id"] == st_dirty["active_revision"])
    assert active_dirty["gateway_sync"]["verified"] is False
    assert active_dirty["gateway_sync"]["pending_retry"] is True
    snap_eff_d, snap_granted_d, snap_pins_d = ctx_c["snap_state"]()
    assert "research_run_backtest" in snap_eff_d
    assert "market_data_get_snapshot" not in snap_eff_d
    assert "pricing_run_analytics" not in snap_eff_d
    assert snap_granted_d == {"research_run_backtest"}
    assert "research_run_backtest" in snap_pins_d
    assert "market_data_get_snapshot" not in snap_pins_d
    assert "pricing_run_analytics" not in snap_pins_d

    # Recover Gateway and call /retry-pending -> both C and B active; A absent everywhere.
    stack_c["profile_owner"]._gateway_syncer = orig_syncer_c
    rp_c = stack_c["persona_client"].post(
        f"/api/personas/{pid_c}/tool-capability-requests/retry-pending",
        headers=ctx_c["mut_hdr"],
    )
    assert rp_c.status_code == 200, rp_c.text
    st_healed = stack_c["profile_owner"].get_profile_state(persona_id=pid_c, tenant_id="tenant-alpha")
    assert set(st_healed["active_grants"].keys()) == {"research_run_backtest", "pricing_run_analytics"}
    gw_rev_h, gw_allow_h, gw_grants_h = ctx_c["gw_state"]()
    snap_eff_h, snap_granted_h, snap_pins_h = ctx_c["snap_state"]()
    assert gw_rev_h == st_healed["active_revision"]
    assert {"research_run_backtest", "pricing_run_analytics"} <= gw_allow_h
    assert "market_data_get_snapshot" not in gw_allow_h
    assert gw_grants_h == {"research_run_backtest", "pricing_run_analytics"}
    assert {"research_run_backtest", "pricing_run_analytics"} <= snap_eff_h
    assert "market_data_get_snapshot" not in snap_eff_h
    assert snap_granted_h == {"research_run_backtest", "pricing_run_analytics"}
    assert {"research_run_backtest", "pricing_run_analytics"} <= snap_pins_h
    assert "market_data_get_snapshot" not in snap_pins_h
    rec_b_h = stack_c["persona_client"].get(
        f"/api/personas/{pid_c}/tool-lifecycle/recommendations/{ctx_c['rec_b_id']}",
        headers=ctx_c["read_hdr"],
    ).json()
    assert rec_b_h["status"] == "executed"


def test_p03_rollback_blocks_pending_verifies_live_gov_and_replay_converges_revoked_active_grants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #9114 round-7 regression (AC1/AC2 Finding 1):
    - rollback_to_safe_revision refuses pending/never-effective target revisions (409 rollback_target_never_effective);
    - rollback to a previously effective revision verifies live Governance (503 approval_unavailable on outage
      for live-grant targets; baseline r1 still succeeds), strips revoked grants, and preserves valid grants across
      owner active_grants, Gateway tools.allow/pantheon_tool_grants, and latest capability snapshot;
    - terminal recommendation replay (/retry-pending and direct /recommendations/reconcile, including one-shot
      Gateway outage recovery) converges live-revoked active grants across all three planes while preserving valid grants.
    """
    from services.governance.approval_authority import ApprovalUnavailable

    def _setup_case(
        sub_name: str, *, include_surviving_c: bool = False
    ) -> dict[str, Any]:
        sub_dir = tmp_path / sub_name
        sub_dir.mkdir(parents=True, exist_ok=True)
        now_box = [_t0()]
        stack = _build_stack(sub_dir, monkeypatch, clock=now_box)
        pid = f"persona-p03-r7-{sub_name.replace('_', '-')}"
        stack["seed_persona"](pid, "tenant-alpha")
        admin_tok = _mint_jwt(sub="persona-admin-1", roles=["persona.admin"], tenant_id="tenant-alpha")
        approver_tok = _mint_jwt(
            sub="gov-approver-1",
            roles=["risk_owner", "governance_committee"],
            tenant_id="tenant-alpha",
        )
        reader_tok = _mint_jwt(sub="auditor-1", roles=["viewer"], tenant_id="tenant-alpha")
        mut_hdr = {"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha"}
        read_hdr = {"Authorization": f"Bearer {reader_tok}", "X-Tenant-Id": "tenant-alpha"}

        def _submit_tcr(tool_name: str, idem: str) -> tuple[dict[str, Any], str]:
            resp = stack["persona_client"].post(
                f"/api/personas/{pid}/tool-capability-requests",
                headers={**mut_hdr, "Idempotency-Key": idem},
                json=stack["make_tcr_body"](
                    persona_id=pid,
                    tenant_id="tenant-alpha",
                    tool_name=tool_name,
                    tool_version="1.0.0",
                    dcs=["market_daily", "governed_research"],
                    idem_suffix=idem,
                ),
            )
            assert resp.status_code in (200, 201), resp.text
            data = resp.json()
            return data, data["governance_decision_id"]

        def _decide(dec_id: str, *, grant_scope: dict[str, Any]) -> None:
            dec_obj = stack["gov_store"].get(dec_id)
            r = stack["gov_client"].post(
                f"/api/governance/approvals/{dec_id}/decide",
                headers={"Authorization": f"Bearer {approver_tok}", "Idempotency-Key": f"dec-{dec_id}"},
                json={
                    "expected_version": dec_obj.version,
                    "actor_id": "gov-approver-1",
                    "actor_role": "risk_owner",
                    "outcome": "approved",
                    "rationale": "round-7 deterministic replay",
                    "expires_at": (now_box[0] + timedelta(seconds=3600)).isoformat().replace("+00:00", "Z"),
                    "grant_scope": grant_scope,
                },
            )
            assert r.status_code == 200, r.text

        def _revoke_live(dec_id: str, idem: str) -> None:
            dec_obj = stack["gov_store"].get(dec_id)
            r = stack["gov_client"].post(
                f"/api/governance/approvals/{dec_id}/revoke",
                headers={"Authorization": f"Bearer {approver_tok}", "Idempotency-Key": idem},
                json={
                    "expected_version": dec_obj.version,
                    "actor_id": "gov-approver-1",
                    "actor_role": "risk_owner",
                },
            )
            assert r.status_code == 200, r.text
            live_ev = stack["profile_owner"]._read_governance_decision(dec_id)
            assert live_ev.decision_state == "revoked"
            assert live_ev.revoked_at is not None

        def _snap_state() -> tuple[set[str], set[str], set[str]]:
            snap = stack["cap_owner"].get_for_persona(pid, "daily_cycle").model_dump(mode="json")
            meta = snap.get("metadata") if isinstance(snap.get("metadata"), dict) else {}
            return (
                set(snap.get("effective_tools") or []),
                set((meta.get("granted_tools") or {}).keys()),
                set((meta.get("tool_pins") or {}).keys()),
            )

        def _gw_state() -> tuple[str | None, set[str], set[str]]:
            from integrations.openclaw.persona_agent_sync import readback_agent_tool_profile

            rb = readback_agent_tool_profile(_make_gateway_cli_runner(stack["agents_state"]), pid)
            return (
                rb.get("profile_revision"),
                set(((rb.get("tools") or {}).get("allow") or [])),
                set((rb.get("pantheon_tool_grants") or {}).keys()),
            )

        init_state = stack["profile_owner"].get_profile_state(persona_id=pid, tenant_id="tenant-alpha")
        baseline_r1 = init_state["active_revision"]

        g_a = stack["grant_tool_e2e"](
            persona_id=pid,
            tenant_id="tenant-alpha",
            tool_name="market_data_get_snapshot",
            tool_version="1.0.0",
            schema_digest=MARKET_DATA_SCHEMA_DIGEST,
            server_id=MARKET_DATA_MCP_SERVER_ID,
            idem_suffix=f"r7-a-{sub_name}",
        )
        req_c = None
        dec_c = None
        if include_surviving_c:
            g_c = stack["grant_tool_e2e"](
                persona_id=pid,
                tenant_id="tenant-alpha",
                tool_name="research_run_backtest",
                tool_version="1.0.0",
                schema_digest=RESEARCH_BACKTEST_SCHEMA_DIGEST,
                server_id="research-worker-gateway",
                idem_suffix=f"r7-c-{sub_name}",
            )
            req_c = g_c["request_id"]
            dec_c = g_c["decision_id"]

        base_r2 = stack["persona_client"].get(
            f"/api/personas/{pid}/tool-profile", headers=read_hdr
        ).json()["active_revision"]

        req_b, dec_b = _submit_tcr("pricing_run_analytics", f"r7-b-{sub_name}")
        rec_b_resp = stack["persona_client"].post(
            f"/api/personas/{pid}/tool-lifecycle/recommendations",
            headers={**mut_hdr, "Idempotency-Key": f"r7-rec-b-{sub_name}"},
            json={
                "action": "propose_new_tool",
                "current_capability": "persona_memory_recall",
                "current_version": "1.0.0",
                "candidate_ref": "pricing_run_analytics@1.0.0",
                "scope": {"tenant_id": "tenant-alpha", "persona_id": pid, "run_purpose": "daily_cycle"},
                "evidence_refs": [f"hyp:r7-{sub_name}"],
                "expected_effect": "PR #9114 round-7 rollback & live governance check",
                "expected_profile_revision": base_r2,
                "request_id": req_b["request_id"],
                "governance_decision_id": dec_b,
            },
        )
        assert rec_b_resp.status_code == 201, rec_b_resp.text
        rec_b = rec_b_resp.json()

        _decide(
            dec_b,
            grant_scope={
                "decision_kind": "tool_use_grant",
                "tenant_id": "tenant-alpha",
                "persona_id": pid,
                "request_id": req_b["request_id"],
                "request_version": str(req_b["version"]),
                "content_digest": req_b["content_digest"],
                "run_purpose": "daily_cycle",
                "granted_tools": ["pricing_run_analytics"],
                "tool_version": "1.0.0",
                "schema_digest": PRICING_ANALYTICS_SCHEMA_DIGEST,
                "server_id": PRICING_ANALYTICS_MCP_SERVER_ID,
                "data_classes": ["market_daily", "governed_research"],
                "read_write_behavior": "read_only",
            },
        )

        # First execute fails with transient Gateway 503 -> applied_pending_sync with r3 pending.
        orig_syncer = stack["profile_owner"]._gateway_syncer
        fail_once = {"flag": True}

        def _flaky_syncer(*args: Any, **kwargs: Any) -> dict[str, Any]:
            if fail_once["flag"]:
                fail_once["flag"] = False
                raise RuntimeError("simulated_gateway_timeout")
            return orig_syncer(*args, **kwargs)

        stack["profile_owner"]._gateway_syncer = _flaky_syncer
        exec_503 = stack["persona_client"].post(
            f"/api/personas/{pid}/tool-lifecycle/recommendations/{rec_b['recommendation_id']}/execute",
            headers=mut_hdr,
            json={"decision_id": dec_b, "request_id": req_b["request_id"], "sync_now": True},
        )
        assert exec_503.status_code == 503, exec_503.text
        stack["profile_owner"]._gateway_syncer = orig_syncer

        mid_state = stack["profile_owner"].get_profile_state(persona_id=pid, tenant_id="tenant-alpha")
        r3_id = mid_state["pending_revision"]
        assert r3_id is not None and r3_id != base_r2

        return {
            "stack": stack,
            "pid": pid,
            "mut_hdr": mut_hdr,
            "read_hdr": read_hdr,
            "baseline_r1": baseline_r1,
            "base_r2": base_r2,
            "r3_id": r3_id,
            "req_a": g_a["request_id"],
            "dec_a": g_a["decision_id"],
            "req_b": req_b["request_id"],
            "dec_b": dec_b,
            "req_c": req_c,
            "dec_c": dec_c,
            "rec_b_id": rec_b["recommendation_id"],
            "revoke_live": _revoke_live,
            "snap_state": _snap_state,
            "gw_state": _gw_state,
        }

    def _assert_three_planes(
        ctx: dict[str, Any],
        *,
        expected_grants: set[str],
        forbidden_tools: set[str],
    ) -> dict[str, Any]:
        st = ctx["stack"]["profile_owner"].get_profile_state(
            persona_id=ctx["pid"], tenant_id="tenant-alpha"
        )
        gw_rev, gw_allow, gw_grants = ctx["gw_state"]()
        snap_eff, snap_granted, snap_pins = ctx["snap_state"]()
        assert set(st["active_grants"].keys()) == expected_grants
        assert gw_rev == st["active_revision"]
        assert gw_grants == expected_grants
        assert expected_grants <= gw_allow
        assert snap_granted == expected_grants
        assert expected_grants <= snap_eff
        assert expected_grants <= snap_pins
        for tool in forbidden_tools:
            assert tool not in st["active_grants"]
            assert tool not in gw_allow
            assert tool not in gw_grants
            assert tool not in snap_eff
            assert tool not in snap_granted
            assert tool not in snap_pins
        return st

    # Subcase 1: Rollback targeting pending/never-effective r3 after Governance revoke B -> 409.
    ctx1 = _setup_case("rb_pending_blocked")
    ctx1["revoke_live"](ctx1["dec_b"], "r7-rev-b-s1")
    rb_pending = ctx1["stack"]["persona_client"].post(
        f"/api/personas/{ctx1['pid']}/tool-profile/rollback",
        headers=ctx1["mut_hdr"],
        json={"target_revision_id": ctx1["r3_id"], "reason": "attempt_promote_pending", "freeze_new_grants": True},
    )
    assert rb_pending.status_code == 409, rb_pending.text
    assert rb_pending.json()["detail"]["reason"] == "rollback_target_never_effective"
    st1 = _assert_three_planes(
        ctx1,
        expected_grants={"market_data_get_snapshot"},
        forbidden_tools={"pricing_run_analytics"},
    )
    assert st1["active_revision"] == ctx1["base_r2"]
    assert ctx1["stack"]["persona_client"].post(
        f"/api/personas/{ctx1['pid']}/tool-capability-requests/retry-pending",
        headers=ctx1["mut_hdr"],
    ).status_code == 200
    assert ctx1["stack"]["persona_client"].post(
        f"/api/personas/{ctx1['pid']}/tool-lifecycle/recommendations/reconcile",
        headers=ctx1["mut_hdr"],
        json={"recommendation_id": ctx1["rec_b_id"]},
    ).status_code == 200
    st1_after = _assert_three_planes(
        ctx1,
        expected_grants={"market_data_get_snapshot"},
        forbidden_tools={"pricing_run_analytics"},
    )
    r3_after = next(r for r in st1_after["revisions"] if r["revision_id"] == ctx1["r3_id"])
    assert r3_after["state"] == "revoked"

    # Subcase 2a: Execute B, revoke A, rollback to previously effective r2 (with surviving valid grant C).
    ctx2c = _setup_case("rb_effective_r2_preserve_c", include_surviving_c=True)
    reconc_2c = ctx2c["stack"]["persona_client"].post(
        f"/api/personas/{ctx2c['pid']}/tool-lifecycle/recommendations/reconcile",
        headers=ctx2c["mut_hdr"],
        json={"recommendation_id": ctx2c["rec_b_id"]},
    )
    assert reconc_2c.status_code == 200, reconc_2c.text
    assert reconc_2c.json()["results"][0]["outcome"] == "executed"
    ctx2c["revoke_live"](ctx2c["dec_a"], "r7-rev-a-s2c")
    rb_2c = ctx2c["stack"]["persona_client"].post(
        f"/api/personas/{ctx2c['pid']}/tool-profile/rollback",
        headers=ctx2c["mut_hdr"],
        json={"target_revision_id": ctx2c["base_r2"], "reason": "rollback_after_revoke_a", "freeze_new_grants": True},
    )
    assert rb_2c.status_code == 200, rb_2c.text
    assert rb_2c.json()["gateway_sync_status"] == "synced"
    st2c = _assert_three_planes(
        ctx2c,
        expected_grants={"research_run_backtest"},
        forbidden_tools={"market_data_get_snapshot", "pricing_run_analytics"},
    )
    assert st2c["active_revision"] != ctx2c["base_r2"]
    assert ctx2c["dec_a"] in st2c["revoked_decisions"]
    assert ctx2c["stack"]["profile_owner"].requests.get(
        persona_id=ctx2c["pid"], tenant_id="tenant-alpha", request_id=ctx2c["req_a"]
    )["status"] == "revoked"
    assert ctx2c["stack"]["persona_client"].post(
        f"/api/personas/{ctx2c['pid']}/tool-capability-requests/retry-pending",
        headers=ctx2c["mut_hdr"],
    ).status_code == 200
    assert ctx2c["stack"]["persona_client"].post(
        f"/api/personas/{ctx2c['pid']}/tool-lifecycle/recommendations/reconcile",
        headers=ctx2c["mut_hdr"],
        json={"recommendation_id": ctx2c["rec_b_id"]},
    ).status_code == 200
    _assert_three_planes(
        ctx2c,
        expected_grants={"research_run_backtest"},
        forbidden_tools={"market_data_get_snapshot", "pricing_run_analytics"},
    )

    # Subcase 2b: Exact 2-grant (A+B only) variant + Governance outage check (503 for r2, 200 for baseline r1).
    ctx2 = _setup_case("rb_effective_r2_ab_only")
    reconc_2 = ctx2["stack"]["persona_client"].post(
        f"/api/personas/{ctx2['pid']}/tool-lifecycle/recommendations/reconcile",
        headers=ctx2["mut_hdr"],
        json={"recommendation_id": ctx2["rec_b_id"]},
    )
    assert reconc_2.status_code == 200, reconc_2.text
    assert reconc_2.json()["results"][0]["outcome"] == "executed"
    ctx2["revoke_live"](ctx2["dec_a"], "r7-rev-a-s2")

    orig_reader_2 = ctx2["stack"]["profile_owner"]._governance_reader
    ctx2["stack"]["profile_owner"]._governance_reader = lambda _did: (_ for _ in ()).throw(
        ApprovalUnavailable("gov_outage_during_rollback")
    )
    try:
        rb_outage = ctx2["stack"]["persona_client"].post(
            f"/api/personas/{ctx2['pid']}/tool-profile/rollback",
            headers=ctx2["mut_hdr"],
            json={"target_revision_id": ctx2["base_r2"], "reason": "rollback_during_outage", "freeze_new_grants": True},
        )
        assert rb_outage.status_code == 503, rb_outage.text
        assert rb_outage.json()["detail"]["reason"] == "approval_unavailable"
        # Baseline r1 has zero dynamic grants so emergency rollback to r1 still succeeds during Governance outage.
        ctx_base = _setup_case("rb_baseline_during_outage")
        ctx_base["stack"]["profile_owner"]._governance_reader = lambda _did: (_ for _ in ()).throw(
            ApprovalUnavailable("gov_outage_baseline_rb")
        )
        rb_base = ctx_base["stack"]["persona_client"].post(
            f"/api/personas/{ctx_base['pid']}/tool-profile/rollback",
            headers=ctx_base["mut_hdr"],
            json={"target_revision_id": ctx_base["baseline_r1"], "reason": "emergency_baseline", "freeze_new_grants": True},
        )
        assert rb_base.status_code == 200, rb_base.text
        assert rb_base.json()["gateway_sync_status"] == "synced"
        _assert_three_planes(
            ctx_base,
            expected_grants=set(),
            forbidden_tools={"market_data_get_snapshot", "pricing_run_analytics"},
        )
    finally:
        ctx2["stack"]["profile_owner"]._governance_reader = orig_reader_2

    rb_2 = ctx2["stack"]["persona_client"].post(
        f"/api/personas/{ctx2['pid']}/tool-profile/rollback",
        headers=ctx2["mut_hdr"],
        json={"target_revision_id": ctx2["base_r2"], "reason": "rollback_ab_after_revoke_a", "freeze_new_grants": True},
    )
    assert rb_2.status_code == 200, rb_2.text
    assert rb_2.json()["gateway_sync_status"] == "synced"
    _assert_three_planes(
        ctx2,
        expected_grants=set(),
        forbidden_tools={"market_data_get_snapshot", "pricing_run_analytics"},
    )
    assert ctx2["stack"]["persona_client"].post(
        f"/api/personas/{ctx2['pid']}/tool-capability-requests/retry-pending",
        headers=ctx2["mut_hdr"],
    ).status_code == 200
    assert ctx2["stack"]["persona_client"].post(
        f"/api/personas/{ctx2['pid']}/tool-lifecycle/recommendations/reconcile",
        headers=ctx2["mut_hdr"],
        json={"recommendation_id": ctx2["rec_b_id"]},
    ).status_code == 200
    _assert_three_planes(
        ctx2,
        expected_grants=set(),
        forbidden_tools={"market_data_get_snapshot", "pricing_run_analytics"},
    )

    # Subcase 3a: Terminal recommendation replay via /retry-pending then /recommendations/reconcile converges revoked B.
    ctx3a = _setup_case("terminal_replay_retry_pending")
    ex_3a = ctx3a["stack"]["persona_client"].post(
        f"/api/personas/{ctx3a['pid']}/tool-lifecycle/recommendations/reconcile",
        headers=ctx3a["mut_hdr"],
        json={"recommendation_id": ctx3a["rec_b_id"]},
    )
    assert ex_3a.status_code == 200 and ex_3a.json()["results"][0]["outcome"] == "executed"
    ctx3a["revoke_live"](ctx3a["dec_b"], "r7-rev-b-s3a")
    assert ctx3a["stack"]["persona_client"].post(
        f"/api/personas/{ctx3a['pid']}/tool-capability-requests/retry-pending",
        headers=ctx3a["mut_hdr"],
    ).status_code == 200
    re_3a = ctx3a["stack"]["persona_client"].post(
        f"/api/personas/{ctx3a['pid']}/tool-lifecycle/recommendations/reconcile",
        headers=ctx3a["mut_hdr"],
        json={"recommendation_id": ctx3a["rec_b_id"]},
    )
    assert re_3a.status_code == 200, re_3a.text
    assert re_3a.json()["results"][0]["outcome"] == "already_terminal"
    st3a = _assert_three_planes(
        ctx3a,
        expected_grants={"market_data_get_snapshot"},
        forbidden_tools={"pricing_run_analytics"},
    )
    assert ctx3a["dec_b"] in st3a["revoked_decisions"]
    assert ctx3a["stack"]["profile_owner"].requests.get(
        persona_id=ctx3a["pid"], tenant_id="tenant-alpha", request_id=ctx3a["req_b"]
    )["status"] == "revoked"

    # Subcase 3b: Direct /recommendations/reconcile WITHOUT calling /retry-pending first converges revoked B.
    ctx3b = _setup_case("terminal_replay_direct_reconcile")
    ex_3b = ctx3b["stack"]["persona_client"].post(
        f"/api/personas/{ctx3b['pid']}/tool-lifecycle/recommendations/reconcile",
        headers=ctx3b["mut_hdr"],
        json={"recommendation_id": ctx3b["rec_b_id"]},
    )
    assert ex_3b.status_code == 200 and ex_3b.json()["results"][0]["outcome"] == "executed"
    ctx3b["revoke_live"](ctx3b["dec_b"], "r7-rev-b-s3b")
    re_3b = ctx3b["stack"]["persona_client"].post(
        f"/api/personas/{ctx3b['pid']}/tool-lifecycle/recommendations/reconcile",
        headers=ctx3b["mut_hdr"],
        json={"recommendation_id": ctx3b["rec_b_id"]},
    )
    assert re_3b.status_code == 200, re_3b.text
    assert re_3b.json()["results"][0]["outcome"] == "already_terminal"
    assert re_3b.json()["active_profile_revision"] != ctx3b["r3_id"]
    st3b = _assert_three_planes(
        ctx3b,
        expected_grants={"market_data_get_snapshot"},
        forbidden_tools={"pricing_run_analytics"},
    )
    assert st3b["active_revision"] == re_3b.json()["active_profile_revision"]
    assert ctx3b["dec_b"] in st3b["revoked_decisions"]
    assert ctx3b["stack"]["profile_owner"].requests.get(
        persona_id=ctx3b["pid"], tenant_id="tenant-alpha", request_id=ctx3b["req_b"]
    )["status"] == "revoked"

    # Subcase 3c: One-shot Gateway failure during convergence marks pending_retry=True and heals on next /retry-pending.
    ctx3c = _setup_case("terminal_replay_gw_outage")
    ex_3c = ctx3c["stack"]["persona_client"].post(
        f"/api/personas/{ctx3c['pid']}/tool-lifecycle/recommendations/reconcile",
        headers=ctx3c["mut_hdr"],
        json={"recommendation_id": ctx3c["rec_b_id"]},
    )
    assert ex_3c.status_code == 200 and ex_3c.json()["results"][0]["outcome"] == "executed"
    ctx3c["revoke_live"](ctx3c["dec_b"], "r7-rev-b-s3c")

    orig_syncer_3c = ctx3c["stack"]["profile_owner"]._gateway_syncer
    ctx3c["stack"]["profile_owner"]._gateway_syncer = lambda *_a, **_kw: (_ for _ in ()).throw(
        TimeoutError("gw outage during live revoke convergence")
    )
    re_3c = ctx3c["stack"]["persona_client"].post(
        f"/api/personas/{ctx3c['pid']}/tool-lifecycle/recommendations/reconcile",
        headers=ctx3c["mut_hdr"],
        json={"recommendation_id": ctx3c["rec_b_id"]},
    )
    assert re_3c.status_code == 200, re_3c.text
    st3c_mid = ctx3c["stack"]["profile_owner"].get_profile_state(
        persona_id=ctx3c["pid"], tenant_id="tenant-alpha"
    )
    assert set(st3c_mid["active_grants"].keys()) == {"market_data_get_snapshot"}
    active_3c_mid = next(r for r in st3c_mid["revisions"] if r["revision_id"] == st3c_mid["active_revision"])
    assert active_3c_mid["gateway_sync"]["verified"] is False
    assert active_3c_mid["gateway_sync"]["pending_retry"] is True
    snap_eff_m, snap_granted_m, snap_pins_m = ctx3c["snap_state"]()
    assert snap_granted_m == {"market_data_get_snapshot"}
    assert "pricing_run_analytics" not in snap_eff_m
    assert "pricing_run_analytics" not in snap_pins_m

    ctx3c["stack"]["profile_owner"]._gateway_syncer = orig_syncer_3c
    rp_3c = ctx3c["stack"]["persona_client"].post(
        f"/api/personas/{ctx3c['pid']}/tool-capability-requests/retry-pending",
        headers=ctx3c["mut_hdr"],
    )
    assert rp_3c.status_code == 200, rp_3c.text
    st3c_healed = _assert_three_planes(
        ctx3c,
        expected_grants={"market_data_get_snapshot"},
        forbidden_tools={"pricing_run_analytics"},
    )
    active_3c_h = next(r for r in st3c_healed["revisions"] if r["revision_id"] == st3c_healed["active_revision"])
    assert active_3c_h["gateway_sync"]["verified"] is True
    assert active_3c_h["gateway_sync"]["pending_retry"] is False


def test_p03_unknown_version_sentinel_case_insensitive_and_real_version_checks_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #9114 round-7 regression (AC1/AC2 Finding 2):
    - Case-insensitive 'unknown' sentinel ('UNKNOWN', 'Unknown', 'unknown') succeeds on both initial POST (201)
      and deduplicated resend (200) of /tool-measurements/receipts, emitting 1 retain recommendation pinned to 1.0.0;
    - Manual recommendation citing an 'UNKNOWN' receipt with current_version='1.0.0' succeeds (201);
    - Actual version mismatch checks remain strict (422 evidence_scope_mismatch for 2.0.0 vs 1.0.0 and V1.0.0 vs v1.0.0).
    """
    for variant in ("UNKNOWN", "Unknown", "unknown"):
        sub_dir = tmp_path / f"sentinel_{variant}"
        sub_dir.mkdir(parents=True, exist_ok=True)
        now_box = [_t0()]
        stack = _build_stack(sub_dir, monkeypatch, clock=now_box)
        pid = f"persona-p03-unk-{variant.lower()}"
        stack["seed_persona"](pid, "tenant-alpha")
        admin_tok = _mint_jwt(sub="persona-admin-1", roles=["persona.admin"], tenant_id="tenant-alpha")
        reader_tok = _mint_jwt(sub="auditor-1", roles=["viewer"], tenant_id="tenant-alpha")
        mut_hdr = {"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha"}
        read_hdr = {"Authorization": f"Bearer {reader_tok}", "X-Tenant-Id": "tenant-alpha"}

        g_a = stack["grant_tool_e2e"](
            persona_id=pid,
            tenant_id="tenant-alpha",
            tool_name="market_data_get_snapshot",
            tool_version="1.0.0",
            schema_digest=MARKET_DATA_SCHEMA_DIGEST,
            server_id=MARKET_DATA_MCP_SERVER_ID,
            idem_suffix=f"unk-{variant}",
        )
        base_rev = g_a["revision_id"]
        payload = {
            "receipts": [
                _make_p3a_receipt(
                    persona_id=pid,
                    tenant_id="tenant-alpha",
                    source_event_id=f"evt-{variant}-1",
                    attempt_id=f"att-{variant}-1",
                    work_ref=f"wk-{variant}-1",
                    tool_id="market_data_get_snapshot",
                    tool_version=variant,
                    outcome="ok",
                    profile_revision=base_rev,
                ),
                _make_p3a_receipt(
                    persona_id=pid,
                    tenant_id="tenant-alpha",
                    source_event_id=f"evt-{variant}-2",
                    attempt_id=f"att-{variant}-2",
                    work_ref=f"wk-{variant}-2",
                    tool_id="market_data_get_snapshot",
                    tool_version=variant,
                    outcome="ok",
                    profile_revision=base_rev,
                ),
            ]
        }

        # Initial POST -> 201 (never 500 evidence_scope_mismatch).
        r_first = stack["persona_client"].post(
            f"/api/personas/{pid}/tool-measurements/receipts",
            headers={**mut_hdr, "Idempotency-Key": f"idem-{variant}-first"},
            json=payload,
        )
        assert r_first.status_code == 201, f"{variant}: {r_first.text}"
        recs_first = stack["persona_client"].get(
            f"/api/personas/{pid}/tool-lifecycle/recommendations",
            headers=read_hdr,
        ).json()["items"]
        assert len(recs_first) == 1
        assert recs_first[0]["action"] == "retain"
        assert recs_first[0]["current_capability"] == "market_data_get_snapshot"
        assert recs_first[0]["current_version"] == "1.0.0"
        assert recs_first[0]["evidence_refs"] == [f"work_ref:wk-{variant}-1", f"work_ref:wk-{variant}-2"]

        # Exact resend -> 200 deduplicated=2, zero duplicate recommendations.
        r_resend = stack["persona_client"].post(
            f"/api/personas/{pid}/tool-measurements/receipts",
            headers={**mut_hdr, "Idempotency-Key": f"idem-{variant}-resend"},
            json=payload,
        )
        assert r_resend.status_code == 200, f"{variant}: {r_resend.text}"
        assert r_resend.json()["deduplicated"] == 2
        recs_second = stack["persona_client"].get(
            f"/api/personas/{pid}/tool-lifecycle/recommendations",
            headers=read_hdr,
        ).json()["items"]
        assert len(recs_second) == 1

        if variant == "UNKNOWN":
            manual_ok = stack["persona_client"].post(
                f"/api/personas/{pid}/tool-lifecycle/recommendations",
                headers={**mut_hdr, "Idempotency-Key": "manual-unk-ok"},
                json={
                    "action": "retain",
                    "current_capability": "market_data_get_snapshot",
                    "current_version": "1.0.0",
                    "scope": {"tenant_id": "tenant-alpha", "persona_id": pid, "run_purpose": "daily_cycle"},
                    "evidence_refs": [f"evt-{variant}-1"],
                    "expected_effect": "manual retain citing UNKNOWN receipt",
                    "expected_profile_revision": base_rev,
                },
            )
            assert manual_ok.status_code == 201, manual_ok.text

    # Negative checks: real version mismatches remain strictly rejected (422 evidence_scope_mismatch).
    neg_dir = tmp_path / "version_mismatch_neg"
    neg_dir.mkdir(parents=True, exist_ok=True)
    neg_stack = _build_stack(neg_dir, monkeypatch, clock=[_t0()])
    neg_pid = "persona-p03-ver-neg"
    neg_stack["seed_persona"](neg_pid, "tenant-alpha")
    neg_admin = _mint_jwt(sub="persona-admin-1", roles=["persona.admin"], tenant_id="tenant-alpha")
    neg_hdr = {"Authorization": f"Bearer {neg_admin}", "X-Tenant-Id": "tenant-alpha"}
    g_neg = neg_stack["grant_tool_e2e"](
        persona_id=neg_pid,
        tenant_id="tenant-alpha",
        tool_name="market_data_get_snapshot",
        tool_version="1.0.0",
        schema_digest=MARKET_DATA_SCHEMA_DIGEST,
        server_id=MARKET_DATA_MCP_SERVER_ID,
        idem_suffix="neg-ver",
    )
    neg_rev = g_neg["revision_id"]

    ing_neg = neg_stack["persona_client"].post(
        f"/api/personas/{neg_pid}/tool-measurements/receipts",
        headers={**neg_hdr, "Idempotency-Key": "neg-ing-v2"},
        json={
            "receipts": [
                _make_p3a_receipt(
                    persona_id=neg_pid,
                    tenant_id="tenant-alpha",
                    source_event_id="evt-neg-v2-1",
                    attempt_id="att-neg-v2-1",
                    work_ref="wk-neg-v2-1",
                    tool_id="market_data_get_snapshot",
                    tool_version="2.0.0",
                    outcome="ok",
                    profile_revision=neg_rev,
                ),
                _make_p3a_receipt(
                    persona_id=neg_pid,
                    tenant_id="tenant-alpha",
                    source_event_id="evt-neg-v2-2",
                    attempt_id="att-neg-v2-2",
                    work_ref="wk-neg-v2-2",
                    tool_id="market_data_get_snapshot",
                    tool_version="2.0.0",
                    outcome="ok",
                    profile_revision=neg_rev,
                ),
                _make_p3a_receipt(
                    persona_id=neg_pid,
                    tenant_id="tenant-alpha",
                    source_event_id="evt-neg-upper-v1",
                    attempt_id="att-neg-upper-v1",
                    work_ref="wk-neg-upper-v1",
                    tool_id="market_data_get_snapshot",
                    tool_version="V1.0.0",
                    outcome="ok",
                    profile_revision=neg_rev,
                ),
            ]
        },
    )
    assert ing_neg.status_code == 201, ing_neg.text

    for idx, (bad_ref, claimed_ver) in enumerate(
        (
            ("work_ref:wk-neg-v2-1", "1.0.0"),
            ("evt-neg-v2-1", "1.0.0"),
            ("work_ref:wk-neg-upper-v1", "v1.0.0"),
        ),
        start=1,
    ):
        bad_resp = neg_stack["persona_client"].post(
            f"/api/personas/{neg_pid}/tool-lifecycle/recommendations",
            headers={**neg_hdr, "Idempotency-Key": f"neg-manual-{idx}"},
            json={
                "action": "retain",
                "current_capability": "market_data_get_snapshot",
                "current_version": claimed_ver,
                "scope": {"tenant_id": "tenant-alpha", "persona_id": neg_pid, "run_purpose": "daily_cycle"},
                "evidence_refs": [bad_ref],
                "expected_effect": "must reject version mismatch",
                "expected_profile_revision": neg_rev,
            },
        )
        assert bad_resp.status_code == 422, f"{bad_ref} vs {claimed_ver}: {bad_resp.text}"
        assert bad_resp.json()["detail"]["reason"] == "evidence_scope_mismatch"


def test_p03_cycle_owners_project_tool_measurements_wires_producer_and_reconcile_without_manual_post(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #9114 round-8 AC1: CycleOwners builds its own measurement owner over the shared persona_owner.

    Writing receipts through persona_cycle_controller._project_tool_measurements must automatically
    produce recommendations and reconcile Governance decisions with zero manual POST calls.
    """
    from services.persona.persona_cycle_controller import CycleOwners, _project_tool_measurements

    # Subcase 1: Two distinct work_refs of successful persona_memory_recall via _project_tool_measurements
    # immediately produce 1 retain recommendation (no manual POST to /receipts, /recommendations, /retry-pending, /reconcile).
    dir_1 = tmp_path / "cycle_retain"
    dir_1.mkdir(parents=True, exist_ok=True)
    now_box = [_t0()]
    stack = _build_stack(dir_1, monkeypatch, clock=now_box)
    pid = "persona-p03-cycle-ac1"
    stack["seed_persona"](pid, "tenant-alpha")
    admin_tok = _mint_jwt(sub="persona-admin-1", roles=["persona.admin"], tenant_id="tenant-alpha")
    reader_tok = _mint_jwt(sub="auditor-1", roles=["viewer"], tenant_id="tenant-alpha")
    mut_hdr = {"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha"}
    read_hdr = {"Authorization": f"Bearer {reader_tok}", "X-Tenant-Id": "tenant-alpha"}

    owners = CycleOwners(stack["persona_owner"], pool_store=None)
    assert owners.tool_measurement_owner is not stack["measurement_owner"]
    persona_dict = stack["persona_owner"].get(pid).model_dump(mode="json")
    init_state = stack["profile_owner"].get_profile_state(persona_id=pid, tenant_id="tenant-alpha")
    base_rev = init_state["active_revision"]
    snap_id = f"snap-{pid}-r1"
    binding = {
        "tenant_id": "tenant-alpha",
        "persona_id": pid,
        "snapshot_id": snap_id,
        "profile_revision": base_rev,
    }

    receipts_written: list[dict[str, Any]] = []
    for idx in (1, 2):
        run_ref = f"run-cycle-ac1-{idx}"
        run_id = f"rid-cycle-ac1-{idx}"
        work_ref = f"wk-cycle-ac1-{idx}"
        receipt = _make_p3a_receipt(
            persona_id=pid,
            tenant_id="tenant-alpha",
            source_event_id=f"ev-cycle-ac1-{idx}",
            attempt_id=f"att-cycle-ac1-{idx}",
            work_ref=work_ref,
            tool_id="persona_memory_recall",
            tool_version="1.0.0",
            outcome="ok",
            profile_revision=base_rev,
        )
        receipt["run_ref"] = run_ref
        receipt["run_id"] = run_id
        receipt["outcome_category"] = "success"
        receipts_written.append(receipt)
        tool_use: dict[str, Any] = {}
        run = {
            "run_ref": run_ref,
            "tenant_id": "tenant-alpha",
            "persona_id": pid,
            "purpose": "daily_cycle",
            "snapshot_id": snap_id,
            "profile_revision": base_rev,
        }
        record = {
            "run_ref": run_ref,
            "run_id": run_id,
            "tenant_id": "tenant-alpha",
            "persona_id": pid,
            "purpose": "daily_cycle",
            "snapshot_id": snap_id,
            "profile_revision": base_rev,
            "calls": [
                {
                    "tool": "persona_memory_recall",
                    "outcome": "ok",
                    "measurement": receipt,
                }
            ],
        }
        delivered = _project_tool_measurements(
            owners.tool_measurement_owner,
            persona_dict,
            binding,
            run,
            record,
            tool_use,
            revision=False,
        )
        assert len(delivered) == 1
        assert tool_use["measurement_delivery"]["added"] == 1

    # Zero manual POSTs: measurements readback has 2 receipts and lifecycle already has 1 retain rec.
    meas_resp = stack["persona_client"].get(f"/api/personas/{pid}/tool-measurements", headers=read_hdr)
    assert meas_resp.status_code == 200, meas_resp.text
    assert len(meas_resp.json()["receipts"]) == 2
    recs_resp = stack["persona_client"].get(
        f"/api/personas/{pid}/tool-lifecycle/recommendations", headers=read_hdr
    )
    assert recs_resp.status_code == 200, recs_resp.text
    recs = recs_resp.json()["items"]
    assert len(recs) == 1
    assert recs[0]["action"] == "retain"
    assert recs[0]["current_capability"] == "persona_memory_recall"
    assert recs[0]["grant_mutated"] is False
    assert set(recs[0]["evidence_refs"]) == {"work_ref:wk-cycle-ac1-1", "work_ref:wk-cycle-ac1-2"}

    # Replaying identical receipts via API deduplicates both without creating duplicate recommendations.
    replay_api = stack["persona_client"].post(
        f"/api/personas/{pid}/tool-measurements/receipts",
        headers={**mut_hdr, "Idempotency-Key": "cycle-ac1-dedup-replay"},
        json={"receipts": receipts_written},
    )
    assert replay_api.status_code == 200, replay_api.text
    assert replay_api.json()["deduplicated"] == 2
    recs_after_replay = stack["persona_client"].get(
        f"/api/personas/{pid}/tool-lifecycle/recommendations", headers=read_hdr
    ).json()["items"]
    assert len(recs_after_replay) == 1

    # Subcase 2: Cycle writes 2 refused receipts -> auto-produces disable (zero self-approval);
    # after Governance revokes the grant, next cycle write reconciles and strips the grant automatically.
    dir_2 = tmp_path / "cycle_revoke"
    dir_2.mkdir(parents=True, exist_ok=True)
    now_box_2 = [_t0()]
    stack2 = _build_stack(dir_2, monkeypatch, clock=now_box_2)
    pid2 = "persona-p03-cycle-ac1-rev"
    stack2["seed_persona"](pid2, "tenant-alpha")
    admin_tok2 = _mint_jwt(sub="persona-admin-1", roles=["persona.admin"], tenant_id="tenant-alpha")
    approver_tok2 = _mint_jwt(
        sub="gov-approver-1",
        roles=["risk_owner", "governance_committee"],
        tenant_id="tenant-alpha",
    )
    read_hdr2 = {"Authorization": f"Bearer {admin_tok2}", "X-Tenant-Id": "tenant-alpha"}
    g_a = stack2["grant_tool_e2e"](
        persona_id=pid2,
        tenant_id="tenant-alpha",
        tool_name="market_data_get_snapshot",
        tool_version="1.0.0",
        schema_digest=MARKET_DATA_SCHEMA_DIGEST,
        server_id=MARKET_DATA_MCP_SERVER_ID,
        idem_suffix="cycle-ac1-rev-a",
    )
    rev_a = g_a["revision_id"]
    snap_a = stack2["cap_owner"].get_for_persona(pid2, "daily_cycle").snapshot_id
    owners2 = CycleOwners(stack2["persona_owner"], pool_store=None)
    p2_dict = stack2["persona_owner"].get(pid2).model_dump(mode="json")
    bind2 = {
        "tenant_id": "tenant-alpha",
        "persona_id": pid2,
        "snapshot_id": snap_a,
        "profile_revision": rev_a,
    }
    for idx in (1, 2):
        r_ref = f"run-cycle-fail-{idx}"
        r_id = f"rid-cycle-fail-{idx}"
        rec_f = _make_p3a_receipt(
            persona_id=pid2,
            tenant_id="tenant-alpha",
            source_event_id=f"ev-cycle-fail-{idx}",
            attempt_id=f"att-cycle-fail-{idx}",
            work_ref=f"wk-cycle-fail-{idx}",
            tool_id="market_data_get_snapshot",
            tool_version="1.0.0",
            outcome="refused",
            reason="denied",
            status_code=403,
            profile_revision=rev_a,
        )
        rec_f["run_ref"] = r_ref
        rec_f["run_id"] = r_id
        rec_f["outcome_category"] = "refused"
        _project_tool_measurements(
            owners2.tool_measurement_owner,
            p2_dict,
            bind2,
            {"run_ref": r_ref, "tenant_id": "tenant-alpha", "persona_id": pid2, "purpose": "daily_cycle", "snapshot_id": snap_a, "profile_revision": rev_a},
            {"run_ref": r_ref, "run_id": r_id, "tenant_id": "tenant-alpha", "persona_id": pid2, "purpose": "daily_cycle", "snapshot_id": snap_a, "profile_revision": rev_a, "calls": [{"tool": "market_data_get_snapshot", "outcome": "refused", "measurement": rec_f}]},
            {},
            revision=False,
        )
    clue_recs = stack2["persona_client"].get(
        f"/api/personas/{pid2}/tool-lifecycle/recommendations?action=disable", headers=read_hdr2
    ).json()["items"]
    assert len(clue_recs) == 1
    assert clue_recs[0]["status"] == "risk_clue_recorded"
    assert clue_recs[0]["risk_clue_only"] is True
    assert clue_recs[0]["grant_mutated"] is False
    fail_recs = stack2["persona_client"].get(
        f"/api/personas/{pid2}/tool-lifecycle/recommendations?action=revoke", headers=read_hdr2
    ).json()["items"]
    assert len(fail_recs) == 1
    assert fail_recs[0]["status"] == "submitted"
    assert fail_recs[0]["grant_mutated"] is False
    assert fail_recs[0]["governance_decision_id"] == g_a["decision_id"]
    # Grant is still active until Governance revokes it (no self-approval).
    assert "market_data_get_snapshot" in stack2["profile_owner"].get_profile_state(persona_id=pid2, tenant_id="tenant-alpha")["active_grants"]

    dec_obj = stack2["gov_store"].get(g_a["decision_id"])
    rev_http = stack2["gov_client"].post(
        f"/api/governance/approvals/{g_a['decision_id']}/revoke",
        headers={"Authorization": f"Bearer {approver_tok2}", "Idempotency-Key": "cycle-ac1-gov-revoke"},
        json={"expected_version": dec_obj.version, "actor_id": "gov-approver-1", "actor_role": "risk_owner"},
    )
    assert rev_http.status_code == 200, rev_http.text

    # Next cycle measurement write for an unrelated tool triggers automatic reconcile and strips revoked grant.
    rec_ok = _make_p3a_receipt(
        persona_id=pid2,
        tenant_id="tenant-alpha",
        source_event_id="ev-cycle-trigger-rec",
        attempt_id="att-cycle-trigger-rec",
        work_ref="wk-cycle-trigger-rec",
        tool_id="persona_memory_recall",
        tool_version="1.0.0",
        outcome="ok",
        profile_revision=rev_a,
    )
    rec_ok["run_ref"] = "run-cycle-trigger"
    rec_ok["run_id"] = "rid-cycle-trigger"
    rec_ok["outcome_category"] = "success"
    _project_tool_measurements(
        owners2.tool_measurement_owner,
        p2_dict,
        bind2,
        {"run_ref": "run-cycle-trigger", "tenant_id": "tenant-alpha", "persona_id": pid2, "purpose": "daily_cycle", "snapshot_id": snap_a, "profile_revision": rev_a},
        {"run_ref": "run-cycle-trigger", "run_id": "rid-cycle-trigger", "tenant_id": "tenant-alpha", "persona_id": pid2, "purpose": "daily_cycle", "snapshot_id": snap_a, "profile_revision": rev_a, "calls": [{"tool": "persona_memory_recall", "outcome": "ok", "measurement": rec_ok}]},
        {},
        revision=False,
    )
    st2 = stack2["profile_owner"].get_profile_state(persona_id=pid2, tenant_id="tenant-alpha")
    assert "market_data_get_snapshot" not in st2["active_grants"]
    assert g_a["decision_id"] in st2["revoked_decisions"]
    snap2 = stack2["cap_owner"].get_for_persona(pid2, "daily_cycle").model_dump(mode="json")
    assert "market_data_get_snapshot" not in (snap2.get("effective_tools") or [])

    # Subcase 3: Receipts recorded while apply switch is disabled are backfilled on reconcile after re-enable.
    dir_3 = tmp_path / "cycle_backfill"
    dir_3.mkdir(parents=True, exist_ok=True)
    stack3 = _build_stack(dir_3, monkeypatch, clock=[_t0()])
    pid3 = "persona-p03-cycle-backfill"
    stack3["seed_persona"](pid3, "tenant-alpha")
    hdr3 = {"Authorization": f"Bearer {_mint_jwt(sub='persona-admin-1', roles=['persona.admin'], tenant_id='tenant-alpha')}", "X-Tenant-Id": "tenant-alpha"}
    base_rev3 = stack3["profile_owner"].get_profile_state(persona_id=pid3, tenant_id="tenant-alpha")["active_revision"]
    snap3 = f"snap-{pid3}-r1"
    owners3 = CycleOwners(stack3["persona_owner"], pool_store=None)
    p3_dict = stack3["persona_owner"].get(pid3).model_dump(mode="json")
    bind3 = {"tenant_id": "tenant-alpha", "persona_id": pid3, "snapshot_id": snap3, "profile_revision": base_rev3}
    monkeypatch.setenv("PANTHEON_TOOL_LIFECYCLE_APPLY_ENABLED", "false")
    for idx in (1, 2):
        rec_bf = _make_p3a_receipt(
            persona_id=pid3,
            tenant_id="tenant-alpha",
            source_event_id=f"ev-bf-{idx}",
            attempt_id=f"att-bf-{idx}",
            work_ref=f"wk-bf-{idx}",
            tool_id="persona_memory_recall",
            tool_version="1.0.0",
            outcome="ok",
            profile_revision=base_rev3,
        )
        rec_bf["run_ref"] = f"run-bf-{idx}"
        rec_bf["run_id"] = f"rid-bf-{idx}"
        rec_bf["outcome_category"] = "success"
        _project_tool_measurements(
            owners3.tool_measurement_owner,
            p3_dict,
            bind3,
            {"run_ref": f"run-bf-{idx}", "tenant_id": "tenant-alpha", "persona_id": pid3, "purpose": "daily_cycle", "snapshot_id": snap3, "profile_revision": base_rev3},
            {"run_ref": f"run-bf-{idx}", "run_id": f"rid-bf-{idx}", "tenant_id": "tenant-alpha", "persona_id": pid3, "purpose": "daily_cycle", "snapshot_id": snap3, "profile_revision": base_rev3, "calls": [{"tool": "persona_memory_recall", "outcome": "ok", "measurement": rec_bf}]},
            {},
            revision=False,
        )
    assert stack3["persona_client"].get(f"/api/personas/{pid3}/tool-lifecycle/recommendations", headers=hdr3).json()["items"] == []
    monkeypatch.setenv("PANTHEON_TOOL_LIFECYCLE_APPLY_ENABLED", "true")
    re_bf = stack3["persona_client"].post(f"/api/personas/{pid3}/tool-lifecycle/recommendations/reconcile", headers=hdr3, json={})
    assert re_bf.status_code == 200, re_bf.text
    bf_recs = stack3["persona_client"].get(f"/api/personas/{pid3}/tool-lifecycle/recommendations", headers=hdr3).json()["items"]
    assert len(bf_recs) == 1
    assert bf_recs[0]["action"] == "retain"


def test_p03_round8_ac2_snapshot_timeout_repair_and_rollback_live_gov_reverify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #9114 round-8 AC2 ① & ②:

    ① capabilities.upsert TimeoutError during live-revocation convergence must atomically record
       pending_retry/snapshot_pending on r4, surface active_revision_reconcile without swallowing,
       and converge snapshot, Gateway, and P1 request status on subsequent retry-pending or reconcile.
    ② rollback_to_safe_revision must re-verify live Governance after capabilities.upsert (before
       Gateway sync) and after Gateway sync (before marking verified=True / returning synced),
       converging safely when grant A is revoked mid-rollback and failing closed on Governance outage.
    """
    from services.governance.approval_authority import ApprovalUnavailable

    def _setup_r8_case(sub_name: str, *, include_surviving_c: bool = False) -> dict[str, Any]:
        sub_dir = tmp_path / sub_name
        sub_dir.mkdir(parents=True, exist_ok=True)
        now_box = [_t0()]
        stack = _build_stack(sub_dir, monkeypatch, clock=now_box)
        pid = f"persona-p03-r8-{sub_name.replace('_', '-')}"
        stack["seed_persona"](pid, "tenant-alpha")
        admin_tok = _mint_jwt(sub="persona-admin-1", roles=["persona.admin"], tenant_id="tenant-alpha")
        approver_tok = _mint_jwt(
            sub="gov-approver-1",
            roles=["risk_owner", "governance_committee"],
            tenant_id="tenant-alpha",
        )
        mut_hdr = {"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha"}

        g_a = stack["grant_tool_e2e"](
            persona_id=pid,
            tenant_id="tenant-alpha",
            tool_name="market_data_get_snapshot",
            tool_version="1.0.0",
            schema_digest=MARKET_DATA_SCHEMA_DIGEST,
            server_id=MARKET_DATA_MCP_SERVER_ID,
            idem_suffix=f"r8-a-{sub_name}",
        )
        req_c = None
        dec_c = None
        if include_surviving_c:
            g_c = stack["grant_tool_e2e"](
                persona_id=pid,
                tenant_id="tenant-alpha",
                tool_name="research_run_backtest",
                tool_version="1.0.0",
                schema_digest=RESEARCH_BACKTEST_SCHEMA_DIGEST,
                server_id="research-worker-gateway",
                idem_suffix=f"r8-c-{sub_name}",
            )
            req_c = g_c["request_id"]
            dec_c = g_c["decision_id"]

        base_r2 = stack["profile_owner"].get_profile_state(persona_id=pid, tenant_id="tenant-alpha")["active_revision"]
        g_b = stack["grant_tool_e2e"](
            persona_id=pid,
            tenant_id="tenant-alpha",
            tool_name="pricing_run_analytics",
            tool_version="1.0.0",
            schema_digest=PRICING_ANALYTICS_SCHEMA_DIGEST,
            server_id=PRICING_ANALYTICS_MCP_SERVER_ID,
            idem_suffix=f"r8-b-{sub_name}",
        )

        def _revoke_live(dec_id: str, idem: str) -> None:
            dec_obj = stack["gov_store"].get(dec_id)
            r = stack["gov_client"].post(
                f"/api/governance/approvals/{dec_id}/revoke",
                headers={"Authorization": f"Bearer {approver_tok}", "Idempotency-Key": idem},
                json={"expected_version": dec_obj.version, "actor_id": "gov-approver-1", "actor_role": "risk_owner"},
            )
            assert r.status_code == 200, r.text

        def _snap_state() -> tuple[set[str], set[str], set[str]]:
            snap = stack["cap_owner"].get_for_persona(pid, "daily_cycle").model_dump(mode="json")
            meta = snap.get("metadata") if isinstance(snap.get("metadata"), dict) else {}
            return (
                set(snap.get("effective_tools") or []),
                set((meta.get("granted_tools") or {}).keys()),
                set((meta.get("tool_pins") or {}).keys()),
            )

        def _gw_state() -> tuple[str | None, set[str], set[str]]:
            from integrations.openclaw.persona_agent_sync import readback_agent_tool_profile

            rb = readback_agent_tool_profile(_make_gateway_cli_runner(stack["agents_state"]), pid)
            return (
                rb.get("profile_revision"),
                set(((rb.get("tools") or {}).get("allow") or [])),
                set((rb.get("pantheon_tool_grants") or {}).keys()),
            )

        return {
            "stack": stack,
            "pid": pid,
            "mut_hdr": mut_hdr,
            "base_r2": base_r2,
            "r3_id": g_b["revision_id"],
            "req_a": g_a["request_id"],
            "dec_a": g_a["decision_id"],
            "req_b": g_b["request_id"],
            "dec_b": g_b["decision_id"],
            "req_c": req_c,
            "dec_c": dec_c,
            "revoke_live": _revoke_live,
            "snap_state": _snap_state,
            "gw_state": _gw_state,
        }

    # ① Snapshot TimeoutError during live-revocation convergence: repair via /retry-pending and via direct /reconcile.
    for repair_mode in ("retry_pending", "direct_reconcile"):
        ctx = _setup_r8_case(f"snap_timeout_{repair_mode}")
        ctx["revoke_live"](ctx["dec_b"], f"r8-rev-b-{repair_mode}")
        orig_upsert = ctx["stack"]["cap_owner"].upsert
        fail_state = {"remaining": 1}

        def _flaky_upsert(*args: Any, **kwargs: Any) -> Any:
            if fail_state["remaining"] > 0:
                fail_state["remaining"] -= 1
                raise TimeoutError("simulated_capabilities_upsert_timeout")
            return orig_upsert(*args, **kwargs)

        ctx["stack"]["cap_owner"].upsert = _flaky_upsert
        re1 = ctx["stack"]["persona_client"].post(
            f"/api/personas/{ctx['pid']}/tool-lifecycle/recommendations/reconcile",
            headers=ctx["mut_hdr"],
            json={},
        )
        ctx["stack"]["cap_owner"].upsert = orig_upsert
        assert re1.status_code == 200, re1.text
        re1_body = re1.json()
        assert re1_body["active_revision_reconcile"]["status"] == "pending_retry"
        assert re1_body["active_revision_reconcile"]["snapshot_sync_status"] == "pending_retry"
        assert re1_body["active_revision_reconcile"]["pending_retry"] is True

        st_mid = ctx["stack"]["profile_owner"].get_profile_state(persona_id=ctx["pid"], tenant_id="tenant-alpha")
        r4_id = st_mid["active_revision"]
        assert r4_id != ctx["r3_id"]
        assert set(st_mid["active_grants"].keys()) == {"market_data_get_snapshot"}
        r4_mid = next(r for r in st_mid["revisions"] if r["revision_id"] == r4_id)
        assert r4_mid["snapshot_id"] is None
        assert r4_mid["gateway_sync"]["verified"] is False
        assert r4_mid["gateway_sync"]["pending_retry"] is True
        assert r4_mid["gateway_sync"]["snapshot_pending"] is True

        if repair_mode == "retry_pending":
            rp = ctx["stack"]["persona_client"].post(
                f"/api/personas/{ctx['pid']}/tool-capability-requests/retry-pending",
                headers=ctx["mut_hdr"],
            )
            assert rp.status_code == 200, rp.text
        else:
            re2 = ctx["stack"]["persona_client"].post(
                f"/api/personas/{ctx['pid']}/tool-lifecycle/recommendations/reconcile",
                headers=ctx["mut_hdr"],
                json={},
            )
            assert re2.status_code == 200, re2.text
            assert re2.json()["active_revision_reconcile"]["status"] == "ok"

        st_healed = ctx["stack"]["profile_owner"].get_profile_state(persona_id=ctx["pid"], tenant_id="tenant-alpha")
        assert st_healed["active_revision"] == r4_id
        assert set(st_healed["active_grants"].keys()) == {"market_data_get_snapshot"}
        r4_healed = next(r for r in st_healed["revisions"] if r["revision_id"] == r4_id)
        assert r4_healed["snapshot_id"] is not None
        assert r4_healed["gateway_sync"]["verified"] is True
        assert r4_healed["gateway_sync"]["pending_retry"] is False
        assert r4_healed["gateway_sync"]["snapshot_pending"] is False
        snap_eff, snap_granted, snap_pins = ctx["snap_state"]()
        assert snap_granted == {"market_data_get_snapshot"}
        assert "pricing_run_analytics" not in snap_eff
        assert "pricing_run_analytics" not in snap_pins
        gw_rev, gw_allow, gw_grants = ctx["gw_state"]()
        assert gw_rev == r4_id
        assert gw_grants == {"market_data_get_snapshot"}
        assert "pricing_run_analytics" not in gw_allow
        req_b_after = ctx["stack"]["profile_owner"].requests.get(
            persona_id=ctx["pid"], tenant_id="tenant-alpha", request_id=ctx["req_b"]
        )
        assert req_b_after["status"] == "revoked"

    # ② Subcase A: Governance revokes A after capabilities.upsert succeeds and before Gateway sync during rollback to r2.
    for include_c in (False, True):
        ctx_a = _setup_r8_case(f"rb_rev_after_snap_c{int(include_c)}", include_surviving_c=include_c)
        orig_upsert_a = ctx_a["stack"]["cap_owner"].upsert
        did_revoke = {"done": False}

        def _upsert_then_revoke_a(*args: Any, **kwargs: Any) -> Any:
            out = orig_upsert_a(*args, **kwargs)
            if not did_revoke["done"]:
                did_revoke["done"] = True
                ctx_a["revoke_live"](ctx_a["dec_a"], f"r8-rev-a-after-snap-{int(include_c)}")
            return out

        ctx_a["stack"]["cap_owner"].upsert = _upsert_then_revoke_a
        rb_a = ctx_a["stack"]["persona_client"].post(
            f"/api/personas/{ctx_a['pid']}/tool-profile/rollback",
            headers=ctx_a["mut_hdr"],
            json={"target_revision_id": ctx_a["base_r2"], "reason": "r8_rb_after_snap"},
        )
        ctx_a["stack"]["cap_owner"].upsert = orig_upsert_a
        assert rb_a.status_code == 200, rb_a.text
        rb_body = rb_a.json()
        expected_surviving = {"research_run_backtest"} if include_c else set()
        assert "market_data_get_snapshot" not in rb_body["allowed_tools"]
        assert "pricing_run_analytics" not in rb_body["allowed_tools"]
        assert ctx_a["dec_a"] in rb_body["revoked_decisions"]
        assert rb_body["gateway_sync_status"] == "synced"
        st_a = ctx_a["stack"]["profile_owner"].get_profile_state(persona_id=ctx_a["pid"], tenant_id="tenant-alpha")
        assert set(st_a["active_grants"].keys()) == expected_surviving
        act_a = next(r for r in st_a["revisions"] if r["revision_id"] == st_a["active_revision"])
        assert act_a["gateway_sync"]["verified"] is True
        snap_eff, snap_granted, snap_pins = ctx_a["snap_state"]()
        assert snap_granted == expected_surviving
        assert "market_data_get_snapshot" not in snap_eff and "pricing_run_analytics" not in snap_eff
        assert "market_data_get_snapshot" not in snap_pins and "pricing_run_analytics" not in snap_pins
        gw_rev, gw_allow, gw_grants = ctx_a["gw_state"]()
        assert gw_rev == st_a["active_revision"]
        assert gw_grants == expected_surviving
        assert "market_data_get_snapshot" not in gw_allow and "pricing_run_analytics" not in gw_allow
        assert ctx_a["stack"]["profile_owner"].requests.get(
            persona_id=ctx_a["pid"], tenant_id="tenant-alpha", request_id=ctx_a["req_a"]
        )["status"] == "revoked"

    # ② Subcase B: Governance revokes A during Gateway sync before reporting verified=True.
    ctx_b = _setup_r8_case("rb_rev_during_gw_sync")
    orig_syncer_b = ctx_b["stack"]["profile_owner"]._gateway_syncer
    did_revoke_b = {"done": False}

    def _sync_then_revoke_a(*args: Any, **kwargs: Any) -> dict[str, Any]:
        receipt = orig_syncer_b(*args, **kwargs)
        if not did_revoke_b["done"]:
            did_revoke_b["done"] = True
            ctx_b["revoke_live"](ctx_b["dec_a"], "r8-rev-a-during-gw")
        return receipt

    ctx_b["stack"]["profile_owner"]._gateway_syncer = _sync_then_revoke_a
    rb_b = ctx_b["stack"]["persona_client"].post(
        f"/api/personas/{ctx_b['pid']}/tool-profile/rollback",
        headers=ctx_b["mut_hdr"],
        json={"target_revision_id": ctx_b["base_r2"], "reason": "r8_rb_during_gw"},
    )
    ctx_b["stack"]["profile_owner"]._gateway_syncer = orig_syncer_b
    assert rb_b.status_code == 200, rb_b.text
    assert "market_data_get_snapshot" not in rb_b.json()["allowed_tools"]
    assert "pricing_run_analytics" not in rb_b.json()["allowed_tools"]
    st_b = ctx_b["stack"]["profile_owner"].get_profile_state(persona_id=ctx_b["pid"], tenant_id="tenant-alpha")
    assert st_b["active_grants"] == {}
    gw_rev_b, gw_allow_b, gw_grants_b = ctx_b["gw_state"]()
    assert gw_rev_b == st_b["active_revision"]
    assert gw_grants_b == set()
    assert "market_data_get_snapshot" not in gw_allow_b and "pricing_run_analytics" not in gw_allow_b
    snap_eff_b, snap_granted_b, snap_pins_b = ctx_b["snap_state"]()
    assert snap_granted_b == set()
    assert "market_data_get_snapshot" not in snap_eff_b and "market_data_get_snapshot" not in snap_pins_b
    assert ctx_b["stack"]["profile_owner"].requests.get(
        persona_id=ctx_b["pid"], tenant_id="tenant-alpha", request_id=ctx_b["req_a"]
    )["status"] == "revoked"

    # ② Subcase C: Governance outage after capabilities.upsert fails closed without pushing unverified A to Gateway.
    ctx_c = _setup_r8_case("rb_gov_outage_after_snap")
    orig_upsert_c = ctx_c["stack"]["cap_owner"].upsert
    orig_reader_c = ctx_c["stack"]["profile_owner"]._governance_reader
    gw_calls_after_upsert = {"count": 0}
    orig_syncer_c = ctx_c["stack"]["profile_owner"]._gateway_syncer

    def _counting_syncer_c(*args: Any, **kwargs: Any) -> dict[str, Any]:
        gw_calls_after_upsert["count"] += 1
        return orig_syncer_c(*args, **kwargs)

    def _upsert_then_gov_outage(*args: Any, **kwargs: Any) -> Any:
        out = orig_upsert_c(*args, **kwargs)
        ctx_c["stack"]["profile_owner"]._governance_reader = lambda _did: (_ for _ in ()).throw(
            ApprovalUnavailable("gov_outage_after_rb_snap")
        )
        return out

    ctx_c["stack"]["cap_owner"].upsert = _upsert_then_gov_outage
    ctx_c["stack"]["profile_owner"]._gateway_syncer = _counting_syncer_c
    rb_c = ctx_c["stack"]["persona_client"].post(
        f"/api/personas/{ctx_c['pid']}/tool-profile/rollback",
        headers=ctx_c["mut_hdr"],
        json={"target_revision_id": ctx_c["base_r2"], "reason": "r8_rb_outage_after_snap"},
    )
    ctx_c["stack"]["cap_owner"].upsert = orig_upsert_c
    ctx_c["stack"]["profile_owner"]._gateway_syncer = orig_syncer_c
    assert rb_c.status_code == 200, rb_c.text
    assert rb_c.json()["gateway_sync_status"] == "deferred_owner_rolled_back"
    assert gw_calls_after_upsert["count"] == 0
    st_c_mid = ctx_c["stack"]["profile_owner"].get_profile_state(persona_id=ctx_c["pid"], tenant_id="tenant-alpha")
    act_c_mid = next(r for r in st_c_mid["revisions"] if r["revision_id"] == st_c_mid["active_revision"])
    assert act_c_mid["gateway_sync"]["verified"] is False
    assert act_c_mid["gateway_sync"]["pending_retry"] is True

    # Governance recovers with A revoked -> /retry-pending converges safely across all three planes.
    ctx_c["stack"]["profile_owner"]._governance_reader = orig_reader_c
    ctx_c["revoke_live"](ctx_c["dec_a"], "r8-rev-a-after-outage")
    assert ctx_c["stack"]["persona_client"].post(
        f"/api/personas/{ctx_c['pid']}/tool-capability-requests/retry-pending",
        headers=ctx_c["mut_hdr"],
    ).status_code == 200
    st_c_healed = ctx_c["stack"]["profile_owner"].get_profile_state(persona_id=ctx_c["pid"], tenant_id="tenant-alpha")
    assert st_c_healed["active_grants"] == {}
    gw_rev_c, gw_allow_c, gw_grants_c = ctx_c["gw_state"]()
    assert gw_rev_c == st_c_healed["active_revision"]
    assert gw_grants_c == set()
    assert "market_data_get_snapshot" not in gw_allow_c and "pricing_run_analytics" not in gw_allow_c
    snap_eff_c, snap_granted_c, snap_pins_c = ctx_c["snap_state"]()
    assert snap_granted_c == set()
    assert "market_data_get_snapshot" not in snap_eff_c and "market_data_get_snapshot" not in snap_pins_c
    assert ctx_c["stack"]["profile_owner"].requests.get(
        persona_id=ctx_c["pid"], tenant_id="tenant-alpha", request_id=ctx_c["req_a"]
    )["status"] == "revoked"


def test_p03_round9_stale_revoke_and_rollback_interleaving_snapshot_and_gateway_repair(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR #9114 round-9 AC2 regression: stale outer revoke/rollback interleaving must not poison snapshot or Gateway."""
    from integrations.openclaw.persona_agent_sync import readback_agent_tool_profile

    def _setup_r9_case(sub_name: str) -> dict[str, Any]:
        sub_dir = tmp_path / sub_name
        sub_dir.mkdir(parents=True, exist_ok=True)
        stack = _build_stack(sub_dir, monkeypatch)
        pid = f"persona-r9-{sub_name}".replace("_", "-")
        stack["seed_persona"](pid)
        mut_tok = _mint_jwt(sub="persona-admin-r9", roles=["persona.admin"], tenant_id="tenant-alpha")
        approver_tok = _mint_jwt(
            sub="gov-approver-r9",
            roles=["risk_owner", "governance_committee"],
            tenant_id="tenant-alpha",
        )
        mut_hdr = {"Authorization": f"Bearer {mut_tok}", "X-Tenant-Id": "tenant-alpha"}

        g_a = stack["grant_tool_e2e"](
            persona_id=pid,
            tenant_id="tenant-alpha",
            tool_name="market_data_get_snapshot",
            tool_version="1.0.0",
            schema_digest=MARKET_DATA_SCHEMA_DIGEST,
            server_id=MARKET_DATA_MCP_SERVER_ID,
            idem_suffix=f"r9-a-{sub_name}",
        )
        base_r2 = stack["profile_owner"].get_profile_state(persona_id=pid, tenant_id="tenant-alpha")["active_revision"]
        g_b = stack["grant_tool_e2e"](
            persona_id=pid,
            tenant_id="tenant-alpha",
            tool_name="pricing_run_analytics",
            tool_version="1.0.0",
            schema_digest=PRICING_ANALYTICS_SCHEMA_DIGEST,
            server_id=PRICING_ANALYTICS_MCP_SERVER_ID,
            idem_suffix=f"r9-b-{sub_name}",
        )

        def _revoke_live(dec_id: str, idem: str) -> None:
            dec_obj = stack["gov_store"].get(dec_id)
            r = stack["gov_client"].post(
                f"/api/governance/approvals/{dec_id}/revoke",
                headers={"Authorization": f"Bearer {approver_tok}", "Idempotency-Key": idem},
                json={"expected_version": dec_obj.version, "actor_id": "gov-approver-r9", "actor_role": "risk_owner"},
            )
            assert r.status_code == 200, r.text

        def _assert_converged_r5(ctx_label: str, *, expected_r5: str, expect_b_revoked: bool) -> None:
            st = stack["profile_owner"].get_profile_state(persona_id=pid, tenant_id="tenant-alpha")
            assert st["active_revision"] == expected_r5, f"{ctx_label}: owner rev {st['active_revision']} != {expected_r5}"
            assert st["active_grants"] == {}, f"{ctx_label}: active_grants={st['active_grants']}"
            act_row = next(r for r in st["revisions"] if r["revision_id"] == expected_r5)
            assert act_row["gateway_sync"]["verified"] is True, f"{ctx_label}: {act_row['gateway_sync']}"
            assert act_row["gateway_sync"]["pending_retry"] is False, f"{ctx_label}: {act_row['gateway_sync']}"
            assert act_row["gateway_sync"].get("snapshot_pending") is not True, f"{ctx_label}: {act_row['gateway_sync']}"

            snap = stack["cap_owner"].get_for_persona(pid, "daily_cycle").model_dump(mode="json")
            snap_meta = snap.get("metadata") if isinstance(snap.get("metadata"), dict) else {}
            assert snap_meta.get("profile_revision") == expected_r5, f"{ctx_label}: snap_rev={snap_meta.get('profile_revision')}"
            assert "market_data_get_snapshot" not in set(snap.get("effective_tools") or []), f"{ctx_label}: snap effective_tools"
            assert "pricing_run_analytics" not in set(snap.get("effective_tools") or []), f"{ctx_label}: snap effective_tools"
            assert set((snap_meta.get("granted_tools") or {}).keys()) == set(), f"{ctx_label}: snap granted_tools"
            assert "market_data_get_snapshot" not in set((snap_meta.get("tool_pins") or {}).keys()), f"{ctx_label}: snap tool_pins"
            assert "pricing_run_analytics" not in set((snap_meta.get("tool_pins") or {}).keys()), f"{ctx_label}: snap tool_pins"

            gw_rb = readback_agent_tool_profile(_make_gateway_cli_runner(stack["agents_state"]), pid)
            assert gw_rb.get("profile_revision") == expected_r5, f"{ctx_label}: gw_rev={gw_rb.get('profile_revision')}"
            gw_allow = set((gw_rb.get("tools") or {}).get("allow") or [])
            gw_grants = set((gw_rb.get("pantheon_tool_grants") or {}).keys())
            assert "market_data_get_snapshot" not in gw_allow, f"{ctx_label}: gw allow={gw_allow}"
            assert "pricing_run_analytics" not in gw_allow, f"{ctx_label}: gw allow={gw_allow}"
            assert gw_grants == set(), f"{ctx_label}: gw grants={gw_grants}"

            assert stack["profile_owner"].requests.get(
                persona_id=pid, tenant_id="tenant-alpha", request_id=g_a["request_id"]
            )["status"] == "revoked", f"{ctx_label}: req_a not revoked"
            if expect_b_revoked:
                assert stack["profile_owner"].requests.get(
                    persona_id=pid, tenant_id="tenant-alpha", request_id=g_b["request_id"]
                )["status"] == "revoked", f"{ctx_label}: req_b not revoked"

        return {
            "stack": stack,
            "pid": pid,
            "mut_hdr": mut_hdr,
            "base_r2": base_r2,
            "r3_id": g_b["revision_id"],
            "req_a": g_a["request_id"],
            "dec_a": g_a["decision_id"],
            "req_b": g_b["request_id"],
            "dec_b": g_b["decision_id"],
            "revoke_live": _revoke_live,
            "assert_converged_r5": _assert_converged_r5,
        }

    # 1. Exact 2x2 Codex replay matrix:
    #    outer in ("revoke_b_retry_pending", "rollback_to_r2")
    #    inject in ("snap_impl_entry", "gw_syncer_write_then_timeout")
    for outer_mode in ("revoke_b_retry_pending", "rollback_to_r2"):
        for inject_mode in ("snap_impl_entry", "gw_syncer_write_then_timeout"):
            case_id = f"{outer_mode}__{inject_mode}"
            ctx = _setup_r9_case(case_id)
            interleaved: dict[str, Any] = {"done": False, "r5_id": None}

            def _interleave_revoke_a() -> None:
                ctx["revoke_live"](ctx["dec_a"], f"r9-rev-a-{case_id}")
                rp_inner = ctx["stack"]["persona_client"].post(
                    f"/api/personas/{ctx['pid']}/tool-capability-requests/retry-pending",
                    headers=ctx["mut_hdr"],
                )
                assert rp_inner.status_code == 200, rp_inner.text
                st_inner = ctx["stack"]["profile_owner"].get_profile_state(persona_id=ctx["pid"], tenant_id="tenant-alpha")
                assert st_inner["active_grants"] == {}, f"{case_id}: inner r5 still has grants: {st_inner['active_grants']}"
                interleaved["r5_id"] = st_inner["active_revision"]

            if inject_mode == "snap_impl_entry":
                orig_impl = ctx["stack"]["profile_owner"]._issue_capability_snapshot_impl

                def _wrap_snap_impl(*args: Any, **kwargs: Any) -> Any:
                    if not interleaved["done"]:
                        interleaved["done"] = True
                        ctx["stack"]["profile_owner"]._issue_capability_snapshot_impl = orig_impl
                        _interleave_revoke_a()
                    return orig_impl(*args, **kwargs)

                ctx["stack"]["profile_owner"]._issue_capability_snapshot_impl = _wrap_snap_impl
            else:
                orig_syncer = ctx["stack"]["profile_owner"]._gateway_syncer

                def _wrap_syncer(*args: Any, **kwargs: Any) -> Any:
                    if not interleaved["done"]:
                        interleaved["done"] = True
                        ctx["stack"]["profile_owner"]._gateway_syncer = orig_syncer
                        _interleave_revoke_a()
                        # Outer stale r4 writes to Gateway and loses its response.
                        orig_syncer(*args, **kwargs)
                        raise TimeoutError(f"simulated_r4_lost_response_{case_id}")
                    return orig_syncer(*args, **kwargs)

                ctx["stack"]["profile_owner"]._gateway_syncer = _wrap_syncer

            if outer_mode == "revoke_b_retry_pending":
                ctx["revoke_live"](ctx["dec_b"], f"r9-rev-b-{case_id}")
                outer_resp = ctx["stack"]["persona_client"].post(
                    f"/api/personas/{ctx['pid']}/tool-capability-requests/retry-pending",
                    headers=ctx["mut_hdr"],
                )
                assert outer_resp.status_code == 200, outer_resp.text
            else:
                outer_resp = ctx["stack"]["persona_client"].post(
                    f"/api/personas/{ctx['pid']}/tool-profile/rollback",
                    headers=ctx["mut_hdr"],
                    json={"target_revision_id": ctx["base_r2"], "reason": f"r9_rb_{case_id}"},
                )
                assert outer_resp.status_code == 200, outer_resp.text

            assert interleaved["done"] is True
            r5_id = str(interleaved["r5_id"])
            b_revoked = outer_mode == "revoke_b_retry_pending"
            ctx["assert_converged_r5"](f"{case_id}:immediate", expected_r5=r5_id, expect_b_revoked=b_revoked)

            # Follow-up retry-pending + recommendations/reconcile {} keep all three planes strictly at r5.
            assert ctx["stack"]["persona_client"].post(
                f"/api/personas/{ctx['pid']}/tool-capability-requests/retry-pending",
                headers=ctx["mut_hdr"],
            ).status_code == 200
            assert ctx["stack"]["persona_client"].post(
                f"/api/personas/{ctx['pid']}/tool-lifecycle/recommendations/reconcile",
                headers=ctx["mut_hdr"],
                json={},
            ).status_code == 200
            ctx["assert_converged_r5"](f"{case_id}:post_replay", expected_r5=r5_id, expect_b_revoked=b_revoked)

    # 2. Persistent Gateway outage during immediate repair of stale r4 lost-response marks r5 pending_retry and heals later.
    ctx_out = _setup_r9_case("gw_repair_outage")
    orig_syncer_out = ctx_out["stack"]["profile_owner"]._gateway_syncer
    out_state: dict[str, Any] = {"interleaved": False, "fail_repair": False, "r5_id": None}

    def _wrap_syncer_outage(*args: Any, **kwargs: Any) -> Any:
        if not out_state["interleaved"]:
            out_state["interleaved"] = True
            ctx_out["revoke_live"](ctx_out["dec_a"], "r9-rev-a-gw-outage")
            rp_in = ctx_out["stack"]["persona_client"].post(
                f"/api/personas/{ctx_out['pid']}/tool-capability-requests/retry-pending",
                headers=ctx_out["mut_hdr"],
            )
            assert rp_in.status_code == 200, rp_in.text
            st_in = ctx_out["stack"]["profile_owner"].get_profile_state(
                persona_id=ctx_out["pid"], tenant_id="tenant-alpha"
            )
            out_state["r5_id"] = st_in["active_revision"]
            # Stale r4 writes to Gateway, then fails response; immediate repair also hits Gateway outage.
            out_state["fail_repair"] = True
            orig_syncer_out(*args, **kwargs)
            raise TimeoutError("simulated_r4_lost_response_outage")
        if out_state["fail_repair"]:
            raise TimeoutError("simulated_r5_repair_outage")
        return orig_syncer_out(*args, **kwargs)

    ctx_out["stack"]["profile_owner"]._gateway_syncer = _wrap_syncer_outage
    ctx_out["revoke_live"](ctx_out["dec_b"], "r9-rev-b-gw-outage")
    assert ctx_out["stack"]["persona_client"].post(
        f"/api/personas/{ctx_out['pid']}/tool-capability-requests/retry-pending",
        headers=ctx_out["mut_hdr"],
    ).status_code == 200
    r5_out = str(out_state["r5_id"])
    st_out_mid = ctx_out["stack"]["profile_owner"].get_profile_state(
        persona_id=ctx_out["pid"], tenant_id="tenant-alpha"
    )
    assert st_out_mid["active_revision"] == r5_out
    r5_mid_row = next(r for r in st_out_mid["revisions"] if r["revision_id"] == r5_out)
    assert r5_mid_row["gateway_sync"]["verified"] is False
    assert r5_mid_row["gateway_sync"]["pending_retry"] is True
    assert "market_data_get_snapshot" in r5_mid_row["gateway_sync"].get("must_exclude_tools", [])

    # Restore Gateway and heal via retry-pending.
    out_state["fail_repair"] = False
    ctx_out["stack"]["profile_owner"]._gateway_syncer = orig_syncer_out
    assert ctx_out["stack"]["persona_client"].post(
        f"/api/personas/{ctx_out['pid']}/tool-capability-requests/retry-pending",
        headers=ctx_out["mut_hdr"],
    ).status_code == 200
    ctx_out["assert_converged_r5"]("gw_repair_outage:healed", expected_r5=r5_out, expect_b_revoked=True)

    # 3. Late capabilities.upsert writes r4 AFTER r5 snapshot; outage during repair marks snapshot_pending and heals via retry-pending.
    ctx_up = _setup_r9_case("late_cap_upsert_repair_outage")
    orig_upsert_up = ctx_up["stack"]["cap_owner"].upsert
    up_state: dict[str, Any] = {"interleaved": False, "fail_repair": False, "r5_id": None}

    def _wrap_upsert_late(*args: Any, **kwargs: Any) -> Any:
        if not up_state["interleaved"]:
            up_state["interleaved"] = True
            ctx_up["revoke_live"](ctx_up["dec_a"], "r9-rev-a-late-upsert")
            rp_in = ctx_up["stack"]["persona_client"].post(
                f"/api/personas/{ctx_up['pid']}/tool-capability-requests/retry-pending",
                headers=ctx_up["mut_hdr"],
            )
            assert rp_in.status_code == 200, rp_in.text
            st_in = ctx_up["stack"]["profile_owner"].get_profile_state(
                persona_id=ctx_up["pid"], tenant_id="tenant-alpha"
            )
            up_state["r5_id"] = st_in["active_revision"]
            # Commit stale r4 snapshot after r5 snapshot, then fail immediate repair upsert.
            up_state["fail_repair"] = True
            r5_snap = ctx_up["stack"]["cap_owner"].get_for_persona(ctx_up["pid"], "daily_cycle")
            req_arg = args[0]
            bumped_ts = (
                datetime.fromisoformat(r5_snap.generated_at.replace("Z", "+00:00")) + timedelta(seconds=1)
            ).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
            return orig_upsert_up(req_arg.model_copy(update={"generated_at": bumped_ts}))
        if up_state["fail_repair"]:
            raise TimeoutError("simulated_snapshot_repair_outage")
        return orig_upsert_up(*args, **kwargs)

    ctx_up["stack"]["cap_owner"].upsert = _wrap_upsert_late
    rb_up = ctx_up["stack"]["persona_client"].post(
        f"/api/personas/{ctx_up['pid']}/tool-profile/rollback",
        headers=ctx_up["mut_hdr"],
        json={"target_revision_id": ctx_up["base_r2"], "reason": "r9_late_upsert"},
    )
    assert rb_up.status_code == 200, rb_up.text
    r5_up = str(up_state["r5_id"])
    st_up_mid = ctx_up["stack"]["profile_owner"].get_profile_state(
        persona_id=ctx_up["pid"], tenant_id="tenant-alpha"
    )
    r5_up_mid_row = next(r for r in st_up_mid["revisions"] if r["revision_id"] == r5_up)
    assert r5_up_mid_row["gateway_sync"]["verified"] is False
    assert r5_up_mid_row["gateway_sync"]["pending_retry"] is True
    assert r5_up_mid_row["gateway_sync"]["snapshot_pending"] is True

    # Restore snapshot store and heal via retry-pending.
    up_state["fail_repair"] = False
    ctx_up["stack"]["cap_owner"].upsert = orig_upsert_up
    assert ctx_up["stack"]["persona_client"].post(
        f"/api/personas/{ctx_up['pid']}/tool-capability-requests/retry-pending",
        headers=ctx_up["mut_hdr"],
    ).status_code == 200
    ctx_up["assert_converged_r5"]("late_cap_upsert_repair_outage:healed", expected_r5=r5_up, expect_b_revoked=False)


def test_p03_round10_rollback_seals_superseded_and_inherited_grants_blocks_old_rec_reactivation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR #9114 round-10 AC2 regression:
    Rollback must seal removed grants (including superseded previously-effective revisions and
    inherited grants), prevent stale recommendation/decision reactivation across all triggers,
    and keep untainted never-effective retries working across owner, Gateway, and daily_cycle.
    """
    from integrations.openclaw.persona_agent_sync import readback_agent_tool_profile

    def _new_ctx(sub_name: str) -> dict[str, Any]:
        sub_dir = tmp_path / sub_name
        sub_dir.mkdir(parents=True, exist_ok=True)
        now_box = [_t0()]
        stack = _build_stack(sub_dir, monkeypatch, clock=now_box)
        pid = f"persona-p03-r10-{sub_name.replace('_', '-')}"
        stack["seed_persona"](pid, "tenant-alpha")
        admin_tok = _mint_jwt(sub="persona-admin-r10", roles=["persona.admin"], tenant_id="tenant-alpha")
        approver_tok = _mint_jwt(
            sub="gov-approver-r10",
            roles=["risk_owner", "governance_committee"],
            tenant_id="tenant-alpha",
        )
        reader_tok = _mint_jwt(sub="auditor-r10", roles=["viewer"], tenant_id="tenant-alpha")
        mut_hdr = {"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha"}
        read_hdr = {"Authorization": f"Bearer {reader_tok}", "X-Tenant-Id": "tenant-alpha"}

        def _submit_tcr(tool_name: str, idem: str, dcs: list[str] | None = None) -> tuple[dict[str, Any], str]:
            use_dcs = dcs or (
                ["market_daily", "governed_research"]
                if tool_name == "pricing_run_analytics"
                else ["market_daily"]
            )
            resp = stack["persona_client"].post(
                f"/api/personas/{pid}/tool-capability-requests",
                headers={**mut_hdr, "Idempotency-Key": idem},
                json=stack["make_tcr_body"](
                    persona_id=pid,
                    tenant_id="tenant-alpha",
                    tool_name=tool_name,
                    tool_version="1.0.0",
                    dcs=use_dcs,
                    idem_suffix=idem,
                ),
            )
            assert resp.status_code in (200, 201), resp.text
            data = resp.json()
            return data, data["governance_decision_id"]

        def _grant_scope(req_doc: dict[str, Any], tool_name: str, schema_digest: str, server_id: str) -> dict[str, Any]:
            dcs = (
                ["market_daily", "governed_research"]
                if tool_name == "pricing_run_analytics"
                else ["market_daily"]
            )
            return {
                "decision_kind": "tool_use_grant",
                "tenant_id": "tenant-alpha",
                "persona_id": pid,
                "request_id": req_doc["request_id"],
                "request_version": str(req_doc["version"]),
                "content_digest": req_doc["content_digest"],
                "run_purpose": "daily_cycle",
                "granted_tools": [tool_name],
                "tool_version": "1.0.0",
                "schema_digest": schema_digest,
                "server_id": server_id,
                "data_classes": dcs,
                "read_write_behavior": "read_only",
            }

        def _decide(dec_id: str, scope: dict[str, Any]) -> None:
            dec_obj = stack["gov_store"].get(dec_id)
            r = stack["gov_client"].post(
                f"/api/governance/approvals/{dec_id}/decide",
                headers={"Authorization": f"Bearer {approver_tok}", "Idempotency-Key": f"dec-{dec_id}"},
                json={
                    "expected_version": dec_obj.version,
                    "actor_id": "gov-approver-r10",
                    "actor_role": "risk_owner",
                    "outcome": "approved",
                    "rationale": "round-10 deterministic replay",
                    "expires_at": (now_box[0] + timedelta(hours=24)).isoformat().replace("+00:00", "Z"),
                    "grant_scope": scope,
                },
            )
            assert r.status_code == 200, r.text

        def _revoke_live(dec_id: str, idem: str) -> None:
            dec_obj = stack["gov_store"].get(dec_id)
            r = stack["gov_client"].post(
                f"/api/governance/approvals/{dec_id}/revoke",
                headers={"Authorization": f"Bearer {approver_tok}", "Idempotency-Key": idem},
                json={
                    "expected_version": dec_obj.version,
                    "actor_id": "gov-approver-r10",
                    "actor_role": "risk_owner",
                },
            )
            assert r.status_code == 200, r.text

        def _submit_rec(req_doc: dict[str, Any], dec_id: str, tool_name: str, base_rev: str, idem: str) -> dict[str, Any]:
            r = stack["persona_client"].post(
                f"/api/personas/{pid}/tool-lifecycle/recommendations",
                headers={**mut_hdr, "Idempotency-Key": idem},
                json={
                    "action": "propose_new_tool",
                    "current_capability": "persona_memory_recall",
                    "current_version": "1.0.0",
                    "candidate_ref": f"{tool_name}@1.0.0",
                    "scope": {"tenant_id": "tenant-alpha", "persona_id": pid, "run_purpose": "daily_cycle"},
                    "evidence_refs": [f"hyp:{idem}"],
                    "expected_effect": f"PR #9114 round-10 {sub_name}",
                    "expected_profile_revision": base_rev,
                    "request_id": req_doc["request_id"],
                    "governance_decision_id": dec_id,
                },
            )
            assert r.status_code == 201, r.text
            return r.json()

        def _assert_three_planes(
            label: str,
            *,
            expected_grants: set[str],
            forbidden_tools: set[str],
            expected_rev: str | None = None,
        ) -> dict[str, Any]:
            st = stack["profile_owner"].get_profile_state(persona_id=pid, tenant_id="tenant-alpha")
            act_rev = str(st["active_revision"])
            if expected_rev is not None:
                assert act_rev == expected_rev, f"{label}: active_rev={act_rev} != {expected_rev}"
            assert set((st.get("active_grants") or {}).keys()) == expected_grants, (
                f"{label}: owner grants={st.get('active_grants')}"
            )
            gw_rb = readback_agent_tool_profile(_make_gateway_cli_runner(stack["agents_state"]), pid)
            assert gw_rb.get("profile_revision") == act_rev, (
                f"{label}: gw rev={gw_rb.get('profile_revision')} != {act_rev}"
            )
            gw_allow = set((gw_rb.get("tools") or {}).get("allow") or [])
            gw_grants = set((gw_rb.get("pantheon_tool_grants") or {}).keys())
            assert gw_grants == expected_grants, f"{label}: gw grants={gw_grants}"
            assert expected_grants <= gw_allow, f"{label}: gw allow missing {expected_grants - gw_allow}"
            assert not (forbidden_tools & gw_allow), f"{label}: gw allow leaked {forbidden_tools & gw_allow}"

            snap = stack["cap_owner"].get_for_persona(pid, "daily_cycle").model_dump(mode="json")
            meta = snap.get("metadata") if isinstance(snap.get("metadata"), dict) else {}
            assert meta.get("profile_revision") == act_rev, (
                f"{label}: snap rev={meta.get('profile_revision')} != {act_rev}"
            )
            snap_eff = set(snap.get("effective_tools") or [])
            snap_grants = set((meta.get("granted_tools") or {}).keys())
            snap_pins = set((meta.get("tool_pins") or {}).keys())
            assert snap_grants == expected_grants, f"{label}: snap grants={snap_grants}"
            assert expected_grants <= snap_eff, f"{label}: snap eff missing {expected_grants - snap_eff}"
            assert not (forbidden_tools & snap_eff), f"{label}: snap eff leaked {forbidden_tools & snap_eff}"
            assert not (forbidden_tools & snap_pins), f"{label}: snap pins leaked {forbidden_tools & snap_pins}"
            return st

        return {
            "stack": stack,
            "pid": pid,
            "mut_hdr": mut_hdr,
            "read_hdr": read_hdr,
            "now_box": now_box,
            "submit_tcr": _submit_tcr,
            "grant_scope": _grant_scope,
            "decide": _decide,
            "revoke_live": _revoke_live,
            "submit_rec": _submit_rec,
            "assert_three_planes": _assert_three_planes,
        }

    def _setup_codex_stale_rec_a_and_b_then_rollback_r1(sub_name: str) -> dict[str, Any]:
        ctx = _new_ctx(sub_name)
        stack = ctx["stack"]
        pid = ctx["pid"]
        r1_id = stack["profile_owner"].get_profile_state(persona_id=pid, tenant_id="tenant-alpha")["active_revision"]

        req_a, dec_a = ctx["submit_tcr"]("market_data_get_snapshot", f"r10-a-{sub_name}")
        ctx["decide"](
            dec_a,
            ctx["grant_scope"](req_a, "market_data_get_snapshot", MARKET_DATA_SCHEMA_DIGEST, MARKET_DATA_MCP_SERVER_ID),
        )
        rec_a = ctx["submit_rec"](req_a, dec_a, "market_data_get_snapshot", r1_id, f"r10-rec-a-{sub_name}")
        rec_a_id = rec_a["recommendation_id"]

        ex_a = stack["persona_client"].post(
            f"/api/personas/{pid}/tool-lifecycle/recommendations/{rec_a_id}/execute",
            headers=ctx["mut_hdr"],
            json={"decision_id": dec_a, "request_id": req_a["request_id"], "sync_now": False},
        )
        assert ex_a.status_code == 200, ex_a.text
        assert ex_a.json()["status"] == "applied_pending_sync"

        ap_a = stack["persona_client"].post(
            f"/api/personas/{pid}/tool-profile/apply",
            headers={**ctx["mut_hdr"], "Idempotency-Key": f"r10-ap-a-{sub_name}"},
            json={"request_id": req_a["request_id"], "decision_id": dec_a, "expected_base_revision": r1_id},
        )
        assert ap_a.status_code in (200, 201), ap_a.text
        r2_id = ap_a.json()["revision_id"]
        sy_a = stack["persona_client"].post(
            f"/api/personas/{pid}/tool-profile/sync",
            headers=ctx["mut_hdr"],
            json={"revision_id": r2_id, "decision_id": dec_a},
        )
        assert sy_a.status_code == 200, sy_a.text

        # Recommendation A remains applied_pending_sync while r2 is effective.
        rec_a_mid = stack["persona_client"].get(
            f"/api/personas/{pid}/tool-lifecycle/recommendations/{rec_a_id}",
            headers=ctx["read_hdr"],
        ).json()
        assert rec_a_mid["status"] == "applied_pending_sync"

        # Approve and activate B -> r3 effective (r2 becomes superseded).
        g_b = stack["grant_tool_e2e"](
            persona_id=pid,
            tenant_id="tenant-alpha",
            tool_name="pricing_run_analytics",
            tool_version="1.0.0",
            schema_digest=PRICING_ANALYTICS_SCHEMA_DIGEST,
            server_id=PRICING_ANALYTICS_MCP_SERVER_ID,
            idem_suffix=f"r10-b-{sub_name}",
        )
        st_r3 = stack["profile_owner"].get_profile_state(persona_id=pid, tenant_id="tenant-alpha")
        r3_id = st_r3["active_revision"]
        r2_row = next(r for r in st_r3["revisions"] if r["revision_id"] == r2_id)
        assert r2_row["state"] == "superseded" and r2_row.get("effective_at")

        # Rollback to r1 (freeze_new_grants=False) -> r4 empty grants.
        rb = stack["persona_client"].post(
            f"/api/personas/{pid}/tool-profile/rollback",
            headers=ctx["mut_hdr"],
            json={"target_revision_id": r1_id, "reason": f"r10_rb_{sub_name}", "freeze_new_grants": False},
        )
        assert rb.status_code == 200, rb.text
        r4_id = rb.json()["active_revision"]
        st_r4 = ctx["assert_three_planes"](
            f"{sub_name}:after_rb",
            expected_grants=set(),
            forbidden_tools={"market_data_get_snapshot", "pricing_run_analytics"},
            expected_rev=r4_id,
        )
        assert dec_a in st_r4["revoked_decisions"]
        assert g_b["decision_id"] in st_r4["revoked_decisions"]
        assert next(r for r in st_r4["revisions"] if r["revision_id"] == r2_id)["state"] == "rolled_back"
        assert next(r for r in st_r4["revisions"] if r["revision_id"] == r3_id)["state"] == "rolled_back"

        return {
            **ctx,
            "r1_id": r1_id,
            "r2_id": r2_id,
            "r3_id": r3_id,
            "r4_id": r4_id,
            "req_a": req_a,
            "dec_a": dec_a,
            "rec_a_id": rec_a_id,
            "dec_b": g_b["decision_id"],
        }

    # ① Trigger 1: POST /tool-measurements/receipts (1 persona_memory_recall ok)
    ctx1 = _setup_codex_stale_rec_a_and_b_then_rollback_r1("trig_receipt")
    rcpt = ctx1["stack"]["persona_client"].post(
        f"/api/personas/{ctx1['pid']}/tool-measurements/receipts",
        headers={**ctx1["mut_hdr"], "Idempotency-Key": "r10-rcpt-mem-1"},
        json={
            "receipts": [
                _make_p3a_receipt(
                    persona_id=ctx1["pid"],
                    tenant_id="tenant-alpha",
                    source_event_id="evt-r10-mem-1",
                    attempt_id="att-r10-mem-1",
                    work_ref="work_ref:r10-mem-1",
                    tool_id="persona_memory_recall",
                    outcome="ok",
                )
            ]
        },
    )
    assert rcpt.status_code in (200, 201), rcpt.text
    ctx1["assert_three_planes"](
        "trig_receipt:after",
        expected_grants=set(),
        forbidden_tools={"market_data_get_snapshot", "pricing_run_analytics"},
        expected_rev=ctx1["r4_id"],
    )
    rec_a_1 = ctx1["stack"]["persona_client"].get(
        f"/api/personas/{ctx1['pid']}/tool-lifecycle/recommendations/{ctx1['rec_a_id']}",
        headers=ctx1["read_hdr"],
    ).json()
    assert rec_a_1["status"] == "revoked" and rec_a_1["grant_mutated"] is False

    # ② Trigger 2: POST /tool-capability-requests/retry-pending
    ctx2 = _setup_codex_stale_rec_a_and_b_then_rollback_r1("trig_retry_pending")
    rp2 = ctx2["stack"]["persona_client"].post(
        f"/api/personas/{ctx2['pid']}/tool-capability-requests/retry-pending",
        headers=ctx2["mut_hdr"],
    )
    assert rp2.status_code == 200, rp2.text
    ctx2["assert_three_planes"](
        "trig_retry_pending:after",
        expected_grants=set(),
        forbidden_tools={"market_data_get_snapshot", "pricing_run_analytics"},
        expected_rev=ctx2["r4_id"],
    )
    rec_a_2 = ctx2["stack"]["persona_client"].get(
        f"/api/personas/{ctx2['pid']}/tool-lifecycle/recommendations/{ctx2['rec_a_id']}",
        headers=ctx2["read_hdr"],
    ).json()
    assert rec_a_2["status"] == "revoked" and rec_a_2["grant_mutated"] is False

    # ③ Trigger 3: POST /tool-lifecycle/recommendations/reconcile {} + direct execute/apply denied 409
    ctx3 = _setup_codex_stale_rec_a_and_b_then_rollback_r1("trig_reconcile")
    rc3 = ctx3["stack"]["persona_client"].post(
        f"/api/personas/{ctx3['pid']}/tool-lifecycle/recommendations/reconcile",
        headers=ctx3["mut_hdr"],
        json={},
    )
    assert rc3.status_code == 200, rc3.text
    ctx3["assert_three_planes"](
        "trig_reconcile:after",
        expected_grants=set(),
        forbidden_tools={"market_data_get_snapshot", "pricing_run_analytics"},
        expected_rev=ctx3["r4_id"],
    )
    rec_a_3 = ctx3["stack"]["persona_client"].get(
        f"/api/personas/{ctx3['pid']}/tool-lifecycle/recommendations/{ctx3['rec_a_id']}",
        headers=ctx3["read_hdr"],
    ).json()
    assert rec_a_3["status"] == "revoked" and rec_a_3["grant_mutated"] is False
    # Direct execute with another decision or direct apply with dec_A fails closed 409.
    dir_exec = ctx3["stack"]["persona_client"].post(
        f"/api/personas/{ctx3['pid']}/tool-lifecycle/recommendations/{ctx3['rec_a_id']}/execute",
        headers=ctx3["mut_hdr"],
        json={"decision_id": ctx3["dec_b"], "request_id": ctx3["req_a"]["request_id"], "sync_now": True},
    )
    assert dir_exec.status_code == 409, dir_exec.text
    dir_apply = ctx3["stack"]["persona_client"].post(
        f"/api/personas/{ctx3['pid']}/tool-profile/apply",
        headers={**ctx3["mut_hdr"], "Idempotency-Key": "r10-direct-apply-a"},
        json={
            "request_id": ctx3["req_a"]["request_id"],
            "decision_id": ctx3["dec_a"],
            "expected_base_revision": ctx3["r4_id"],
        },
    )
    assert dir_apply.status_code == 409, dir_apply.text
    ctx3["assert_three_planes"](
        "trig_reconcile:after_direct_reject",
        expected_grants=set(),
        forbidden_tools={"market_data_get_snapshot", "pricing_run_analytics"},
        expected_rev=ctx3["r4_id"],
    )

    # Control: A only (no B) rollback -> r1 + retry-pending + reconcile stays empty.
    ctx_ctrl = _new_ctx("control_a_only")
    r1_c = ctx_ctrl["stack"]["profile_owner"].get_profile_state(
        persona_id=ctx_ctrl["pid"], tenant_id="tenant-alpha"
    )["active_revision"]
    req_ac, dec_ac = ctx_ctrl["submit_tcr"]("market_data_get_snapshot", "r10-ctrl-a")
    ctx_ctrl["decide"](
        dec_ac,
        ctx_ctrl["grant_scope"](req_ac, "market_data_get_snapshot", MARKET_DATA_SCHEMA_DIGEST, MARKET_DATA_MCP_SERVER_ID),
    )
    rec_ac = ctx_ctrl["submit_rec"](req_ac, dec_ac, "market_data_get_snapshot", r1_c, "r10-ctrl-rec-a")
    assert ctx_ctrl["stack"]["persona_client"].post(
        f"/api/personas/{ctx_ctrl['pid']}/tool-lifecycle/recommendations/{rec_ac['recommendation_id']}/execute",
        headers=ctx_ctrl["mut_hdr"],
        json={"decision_id": dec_ac, "request_id": req_ac["request_id"], "sync_now": False},
    ).status_code == 200
    ap_ac = ctx_ctrl["stack"]["persona_client"].post(
        f"/api/personas/{ctx_ctrl['pid']}/tool-profile/apply",
        headers={**ctx_ctrl["mut_hdr"], "Idempotency-Key": "r10-ctrl-ap-a"},
        json={"request_id": req_ac["request_id"], "decision_id": dec_ac, "expected_base_revision": r1_c},
    ).json()
    assert ctx_ctrl["stack"]["persona_client"].post(
        f"/api/personas/{ctx_ctrl['pid']}/tool-profile/sync",
        headers=ctx_ctrl["mut_hdr"],
        json={"revision_id": ap_ac["revision_id"], "decision_id": dec_ac},
    ).status_code == 200
    rb_ctrl = ctx_ctrl["stack"]["persona_client"].post(
        f"/api/personas/{ctx_ctrl['pid']}/tool-profile/rollback",
        headers=ctx_ctrl["mut_hdr"],
        json={"target_revision_id": r1_c, "reason": "r10_ctrl_rb", "freeze_new_grants": False},
    )
    assert rb_ctrl.status_code == 200, rb_ctrl.text
    assert ctx_ctrl["stack"]["persona_client"].post(
        f"/api/personas/{ctx_ctrl['pid']}/tool-capability-requests/retry-pending",
        headers=ctx_ctrl["mut_hdr"],
    ).status_code == 200
    assert ctx_ctrl["stack"]["persona_client"].post(
        f"/api/personas/{ctx_ctrl['pid']}/tool-lifecycle/recommendations/reconcile",
        headers=ctx_ctrl["mut_hdr"],
        json={},
    ).status_code == 200
    ctx_ctrl["assert_three_planes"](
        "control_a_only:after",
        expected_grants=set(),
        forbidden_tools={"market_data_get_snapshot"},
        expected_rev=rb_ctrl.json()["active_revision"],
    )

    # ④ No recommendation: A, B effective -> rollback r1 (freeze=True) -> rollback r2 (freeze=True) stays empty.
    ctx4 = _new_ctx("double_rollback_no_rec")
    r1_4 = ctx4["stack"]["profile_owner"].get_profile_state(
        persona_id=ctx4["pid"], tenant_id="tenant-alpha"
    )["active_revision"]
    g4_a = ctx4["stack"]["grant_tool_e2e"](
        persona_id=ctx4["pid"],
        tenant_id="tenant-alpha",
        tool_name="market_data_get_snapshot",
        tool_version="1.0.0",
        schema_digest=MARKET_DATA_SCHEMA_DIGEST,
        server_id=MARKET_DATA_MCP_SERVER_ID,
        idem_suffix="r10-4-a",
    )
    r2_4 = ctx4["stack"]["profile_owner"].get_profile_state(
        persona_id=ctx4["pid"], tenant_id="tenant-alpha"
    )["active_revision"]
    g4_b = ctx4["stack"]["grant_tool_e2e"](
        persona_id=ctx4["pid"],
        tenant_id="tenant-alpha",
        tool_name="pricing_run_analytics",
        tool_version="1.0.0",
        schema_digest=PRICING_ANALYTICS_SCHEMA_DIGEST,
        server_id=PRICING_ANALYTICS_MCP_SERVER_ID,
        idem_suffix="r10-4-b",
    )
    rb4_1 = ctx4["stack"]["persona_client"].post(
        f"/api/personas/{ctx4['pid']}/tool-profile/rollback",
        headers=ctx4["mut_hdr"],
        json={"target_revision_id": r1_4, "reason": "r10_rb_r1", "freeze_new_grants": True},
    )
    assert rb4_1.status_code == 200, rb4_1.text
    assert g4_a["decision_id"] in rb4_1.json()["revoked_decisions"]
    assert g4_b["decision_id"] in rb4_1.json()["revoked_decisions"]
    rb4_2 = ctx4["stack"]["persona_client"].post(
        f"/api/personas/{ctx4['pid']}/tool-profile/rollback",
        headers=ctx4["mut_hdr"],
        json={"target_revision_id": r2_4, "reason": "r10_rb_r2", "freeze_new_grants": True},
    )
    assert rb4_2.status_code == 200, rb4_2.text
    ctx4["assert_three_planes"](
        "double_rollback_no_rec:after_r2",
        expected_grants=set(),
        forbidden_tools={"market_data_get_snapshot", "pricing_run_analytics"},
        expected_rev=rb4_2.json()["active_revision"],
    )

    # ⑤ Target-preserving partial rollback: A(r2)->B(r3)->C(r4), rollback(target=r2) keeps A and seals B & C.
    ctx5 = _new_ctx("partial_rollback_keep_a")
    g5_a = ctx5["stack"]["grant_tool_e2e"](
        persona_id=ctx5["pid"],
        tenant_id="tenant-alpha",
        tool_name="market_data_get_snapshot",
        tool_version="1.0.0",
        schema_digest=MARKET_DATA_SCHEMA_DIGEST,
        server_id=MARKET_DATA_MCP_SERVER_ID,
        idem_suffix="r10-5-a",
    )
    r2_5 = ctx5["stack"]["profile_owner"].get_profile_state(
        persona_id=ctx5["pid"], tenant_id="tenant-alpha"
    )["active_revision"]
    g5_b = ctx5["stack"]["grant_tool_e2e"](
        persona_id=ctx5["pid"],
        tenant_id="tenant-alpha",
        tool_name="pricing_run_analytics",
        tool_version="1.0.0",
        schema_digest=PRICING_ANALYTICS_SCHEMA_DIGEST,
        server_id=PRICING_ANALYTICS_MCP_SERVER_ID,
        idem_suffix="r10-5-b",
    )
    g5_c = ctx5["stack"]["grant_tool_e2e"](
        persona_id=ctx5["pid"],
        tenant_id="tenant-alpha",
        tool_name="research_run_backtest",
        tool_version="1.0.0",
        schema_digest=RESEARCH_BACKTEST_SCHEMA_DIGEST,
        server_id="research-worker-gateway",
        idem_suffix="r10-5-c",
    )
    rb5 = ctx5["stack"]["persona_client"].post(
        f"/api/personas/{ctx5['pid']}/tool-profile/rollback",
        headers=ctx5["mut_hdr"],
        json={"target_revision_id": r2_5, "reason": "r10_keep_a", "freeze_new_grants": False},
    )
    assert rb5.status_code == 200, rb5.text
    st5 = ctx5["assert_three_planes"](
        "partial_rollback_keep_a:after_rb",
        expected_grants={"market_data_get_snapshot"},
        forbidden_tools={"pricing_run_analytics", "research_run_backtest"},
        expected_rev=rb5.json()["active_revision"],
    )
    assert g5_a["decision_id"] not in st5["revoked_decisions"]
    assert g5_b["decision_id"] in st5["revoked_decisions"]
    assert g5_c["decision_id"] in st5["revoked_decisions"]
    assert ctx5["stack"]["persona_client"].post(
        f"/api/personas/{ctx5['pid']}/tool-capability-requests/retry-pending",
        headers=ctx5["mut_hdr"],
    ).status_code == 200
    assert ctx5["stack"]["persona_client"].post(
        f"/api/personas/{ctx5['pid']}/tool-lifecycle/recommendations/reconcile",
        headers=ctx5["mut_hdr"],
        json={},
    ).status_code == 200
    ctx5["assert_three_planes"](
        "partial_rollback_keep_a:after_triggers",
        expected_grants={"market_data_get_snapshot"},
        forbidden_tools={"pricing_run_analytics", "research_run_backtest"},
        expected_rev=rb5.json()["active_revision"],
    )

    # ⑥ Pruned intermediate revision inherited grant: remove r2 from revisions while r3 inherits dec_A.
    ctx6b = _new_ctx("pruned_intermediate")
    r1_6 = ctx6b["stack"]["profile_owner"].get_profile_state(
        persona_id=ctx6b["pid"], tenant_id="tenant-alpha"
    )["active_revision"]
    req_6a, dec_6a = ctx6b["submit_tcr"]("market_data_get_snapshot", "r10-6-a")
    ctx6b["decide"](
        dec_6a,
        ctx6b["grant_scope"](req_6a, "market_data_get_snapshot", MARKET_DATA_SCHEMA_DIGEST, MARKET_DATA_MCP_SERVER_ID),
    )
    rec_6a = ctx6b["submit_rec"](req_6a, dec_6a, "market_data_get_snapshot", r1_6, "r10-6-rec-a")
    assert ctx6b["stack"]["persona_client"].post(
        f"/api/personas/{ctx6b['pid']}/tool-lifecycle/recommendations/{rec_6a['recommendation_id']}/execute",
        headers=ctx6b["mut_hdr"],
        json={"decision_id": dec_6a, "request_id": req_6a["request_id"], "sync_now": False},
    ).status_code == 200
    ap_6a = ctx6b["stack"]["persona_client"].post(
        f"/api/personas/{ctx6b['pid']}/tool-profile/apply",
        headers={**ctx6b["mut_hdr"], "Idempotency-Key": "r10-6-ap-a"},
        json={"request_id": req_6a["request_id"], "decision_id": dec_6a, "expected_base_revision": r1_6},
    ).json()
    r2_6 = ap_6a["revision_id"]
    assert ctx6b["stack"]["persona_client"].post(
        f"/api/personas/{ctx6b['pid']}/tool-profile/sync",
        headers=ctx6b["mut_hdr"],
        json={"revision_id": r2_6, "decision_id": dec_6a},
    ).status_code == 200
    ctx6b["stack"]["grant_tool_e2e"](
        persona_id=ctx6b["pid"],
        tenant_id="tenant-alpha",
        tool_name="pricing_run_analytics",
        tool_version="1.0.0",
        schema_digest=PRICING_ANALYTICS_SCHEMA_DIGEST,
        server_id=PRICING_ANALYTICS_MCP_SERVER_ID,
        idem_suffix="r10-6-b",
    )
    # Compact out r2 directly via owner CAS while r3 keeps inherited dec_6a in active_grants.
    def _prune_r2(cur: Any) -> dict[str, Any]:
        st_cur = copy.deepcopy(cur.metadata["tool_profile_state"])
        st_cur["revisions"] = [r for r in st_cur["revisions"] if r.get("revision_id") != r2_6]
        return {"tool_profile_state": st_cur}

    ok_prune, _ = ctx6b["stack"]["persona_owner"].try_metadata_cas(
        ctx6b["pid"], guard=lambda _c: True, metadata_updates=_prune_r2, actor_id="test:prune"
    )
    assert ok_prune is True
    rb6 = ctx6b["stack"]["persona_client"].post(
        f"/api/personas/{ctx6b['pid']}/tool-profile/rollback",
        headers=ctx6b["mut_hdr"],
        json={"target_revision_id": r1_6, "reason": "r10_pruned_rb", "freeze_new_grants": False},
    )
    assert rb6.status_code == 200, rb6.text
    assert dec_6a in rb6.json()["revoked_decisions"]
    assert ctx6b["stack"]["persona_client"].post(
        f"/api/personas/{ctx6b['pid']}/tool-capability-requests/retry-pending",
        headers=ctx6b["mut_hdr"],
    ).status_code == 200
    assert ctx6b["stack"]["persona_client"].post(
        f"/api/personas/{ctx6b['pid']}/tool-lifecycle/recommendations/reconcile",
        headers=ctx6b["mut_hdr"],
        json={},
    ).status_code == 200
    ctx6b["assert_three_planes"](
        "pruned_intermediate:after",
        expected_grants=set(),
        forbidden_tools={"market_data_get_snapshot", "pricing_run_analytics"},
        expected_rev=rb6.json()["active_revision"],
    )

    # ⑦ Untainted never-effective retry preserved: A effective (r2), B applied_pending_sync (r3, effective_at=None),
    # revoke A -> r3 superseded (never effective), r4 empty -> retry-pending cleanly activates B alone (r5).
    ctx7 = _new_ctx("untainted_never_effective_retry")
    g7_a = ctx7["stack"]["grant_tool_e2e"](
        persona_id=ctx7["pid"],
        tenant_id="tenant-alpha",
        tool_name="market_data_get_snapshot",
        tool_version="1.0.0",
        schema_digest=MARKET_DATA_SCHEMA_DIGEST,
        server_id=MARKET_DATA_MCP_SERVER_ID,
        idem_suffix="r10-7-a",
    )
    r2_7 = ctx7["stack"]["profile_owner"].get_profile_state(
        persona_id=ctx7["pid"], tenant_id="tenant-alpha"
    )["active_revision"]
    req_7b, dec_7b = ctx7["submit_tcr"]("pricing_run_analytics", "r10-7-b")
    ctx7["decide"](
        dec_7b,
        ctx7["grant_scope"](req_7b, "pricing_run_analytics", PRICING_ANALYTICS_SCHEMA_DIGEST, PRICING_ANALYTICS_MCP_SERVER_ID),
    )
    rec_7b = ctx7["submit_rec"](req_7b, dec_7b, "pricing_run_analytics", r2_7, "r10-7-rec-b")
    ex_7b = ctx7["stack"]["persona_client"].post(
        f"/api/personas/{ctx7['pid']}/tool-lifecycle/recommendations/{rec_7b['recommendation_id']}/execute",
        headers=ctx7["mut_hdr"],
        json={"decision_id": dec_7b, "request_id": req_7b["request_id"], "sync_now": False},
    )
    assert ex_7b.status_code == 200, ex_7b.text
    r3_7 = ex_7b.json()["facts"]["profile_revision_submitted"]["applied_revision_id"]
    ctx7["revoke_live"](g7_a["decision_id"], "r10-7-rev-a")
    rp7 = ctx7["stack"]["persona_client"].post(
        f"/api/personas/{ctx7['pid']}/tool-capability-requests/retry-pending",
        headers=ctx7["mut_hdr"],
    )
    assert rp7.status_code == 200, rp7.text
    st7_mid = ctx7["stack"]["profile_owner"].get_profile_state(
        persona_id=ctx7["pid"], tenant_id="tenant-alpha"
    )
    r3_7_row = next(r for r in st7_mid["revisions"] if r["revision_id"] == r3_7)
    assert r3_7_row["state"] == "superseded" and not r3_7_row.get("effective_at")
    assert g7_a["decision_id"] in st7_mid["revoked_decisions"]
    assert dec_7b not in st7_mid["revoked_decisions"]
    rp7_2 = ctx7["stack"]["persona_client"].post(
        f"/api/personas/{ctx7['pid']}/tool-capability-requests/retry-pending",
        headers=ctx7["mut_hdr"],
    )
    assert rp7_2.status_code == 200, rp7_2.text
    st7_final = ctx7["assert_three_planes"](
        "untainted_never_effective_retry:after",
        expected_grants={"pricing_run_analytics"},
        forbidden_tools={"market_data_get_snapshot"},
    )
    assert st7_final["active_revision"] not in {r2_7, r3_7}
    assert g7_a["decision_id"] in st7_final["revoked_decisions"]
    assert dec_7b not in st7_final["revoked_decisions"]
    rec_7b_final = ctx7["stack"]["persona_client"].get(
        f"/api/personas/{ctx7['pid']}/tool-lifecycle/recommendations/{rec_7b['recommendation_id']}",
        headers=ctx7["read_hdr"],
    ).json()
    assert rec_7b_final["status"] == "executed"


def test_p03_round11_cycle_pure_dedup_reconcile_and_concurrent_backfill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #9114 round-11 Finding ①: CycleOwners pure-dedup replays trigger producer backfill and reconcile."""
    from integrations.openclaw.persona_agent_sync import readback_agent_tool_profile
    from services.persona.persona_cycle_controller import CycleOwners, _project_tool_measurements
    from services.persona.tool_lifecycle_governance import ToolLifecycleError

    # Subcase A: Pure-dedup replay via CycleOwners reconciles Governance-revoked grant across all three planes.
    dir_a = tmp_path / "r11_cycle_dedup_revoke"
    dir_a.mkdir(parents=True, exist_ok=True)
    stack_a = _build_stack(dir_a, monkeypatch, clock=[_t0()])
    pid_a = "persona-p03-r11-cycle-rev"
    stack_a["seed_persona"](pid_a, "tenant-alpha")
    admin_tok = _mint_jwt(sub="persona-admin-1", roles=["persona.admin"], tenant_id="tenant-alpha")
    approver_tok = _mint_jwt(
        sub="gov-approver-1",
        roles=["risk_owner", "governance_committee"],
        tenant_id="tenant-alpha",
    )
    read_hdr = {"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha"}

    g_md = stack_a["grant_tool_e2e"](
        persona_id=pid_a,
        tenant_id="tenant-alpha",
        tool_name="market_data_get_snapshot",
        tool_version="1.0.0",
        schema_digest=MARKET_DATA_SCHEMA_DIGEST,
        server_id=MARKET_DATA_MCP_SERVER_ID,
        idem_suffix="r11-cycle-rev-md",
    )
    rev_a = g_md["revision_id"]
    snap_a = stack_a["cap_owner"].get_for_persona(pid_a, "daily_cycle").snapshot_id
    owners_a = CycleOwners(stack_a["persona_owner"], pool_store=None)
    assert owners_a.tool_measurement_owner is not stack_a["measurement_owner"]
    p_a_dict = stack_a["persona_owner"].get(pid_a).model_dump(mode="json")
    bind_a = {
        "tenant_id": "tenant-alpha",
        "persona_id": pid_a,
        "snapshot_id": snap_a,
        "profile_revision": rev_a,
    }
    run_a = {
        "run_ref": "run-r11-rev-batch",
        "tenant_id": "tenant-alpha",
        "persona_id": pid_a,
        "purpose": "daily_cycle",
        "snapshot_id": snap_a,
        "profile_revision": rev_a,
    }
    calls_a = []
    for idx in (1, 2):
        rec_f = _make_p3a_receipt(
            persona_id=pid_a,
            tenant_id="tenant-alpha",
            source_event_id=f"ev-r11-rev-{idx}",
            attempt_id=f"att-r11-rev-{idx}",
            work_ref=f"wk-r11-rev-{idx}",
            tool_id="market_data_get_snapshot",
            tool_version="1.0.0",
            outcome="refused",
            reason="denied",
            status_code=403,
            profile_revision=rev_a,
        )
        rec_f["run_ref"] = "run-r11-rev-batch"
        rec_f["run_id"] = "rid-r11-rev-batch"
        rec_f["outcome_category"] = "refused"
        calls_a.append({"tool": "market_data_get_snapshot", "outcome": "refused", "measurement": rec_f})
    record_a = {
        "run_ref": "run-r11-rev-batch",
        "run_id": "rid-r11-rev-batch",
        "tenant_id": "tenant-alpha",
        "persona_id": pid_a,
        "purpose": "daily_cycle",
        "snapshot_id": snap_a,
        "profile_revision": rev_a,
        "calls": calls_a,
    }

    tu_initial: dict[str, Any] = {}
    delivered_init = _project_tool_measurements(
        owners_a.tool_measurement_owner, p_a_dict, bind_a, run_a, record_a, tu_initial, revision=False
    )
    assert len(delivered_init) == 2
    assert tu_initial["measurement_delivery"]["added"] == 2
    assert tu_initial["measurement_delivery"]["replayed"] == 0

    recs_init = stack_a["persona_client"].get(
        f"/api/personas/{pid_a}/tool-lifecycle/recommendations?action=revoke", headers=read_hdr
    ).json()["items"]
    assert len(recs_init) == 1
    assert recs_init[0]["status"] == "submitted"
    assert recs_init[0]["grant_mutated"] is False
    assert recs_init[0]["governance_decision_id"] == g_md["decision_id"]

    # Governance revokes the grant; before replay, all three planes still hold it (zero self-approval).
    dec_obj = stack_a["gov_store"].get(g_md["decision_id"])
    rev_http = stack_a["gov_client"].post(
        f"/api/governance/approvals/{g_md['decision_id']}/revoke",
        headers={"Authorization": f"Bearer {approver_tok}", "Idempotency-Key": "r11-cycle-gov-revoke"},
        json={"expected_version": dec_obj.version, "actor_id": "gov-approver-1", "actor_role": "risk_owner"},
    )
    assert rev_http.status_code == 200, rev_http.text
    assert rev_http.json()["decision_state"].upper() == "REVOKED"

    # Resend exact same 2-call batch via CycleOwners (pure dedup: added=0, replayed=2).
    tu_replay: dict[str, Any] = {}
    delivered_replay = _project_tool_measurements(
        owners_a.tool_measurement_owner, p_a_dict, bind_a, run_a, record_a, tu_replay, revision=False
    )
    assert len(delivered_replay) == 2
    assert tu_replay["measurement_delivery"]["added"] == 0
    assert tu_replay["measurement_delivery"]["replayed"] == 2

    recs_after = stack_a["persona_client"].get(
        f"/api/personas/{pid_a}/tool-lifecycle/recommendations?action=revoke", headers=read_hdr
    ).json()["items"]
    assert len(recs_after) == 1
    assert recs_after[0]["status"] == "revoked"

    st_after = stack_a["profile_owner"].get_profile_state(persona_id=pid_a, tenant_id="tenant-alpha")
    assert "market_data_get_snapshot" not in st_after["active_grants"]
    assert g_md["decision_id"] in st_after["revoked_decisions"]

    gw_after = readback_agent_tool_profile(_make_gateway_cli_runner(stack_a["agents_state"]), pid_a)
    assert "market_data_get_snapshot" not in set((gw_after.get("tools") or {}).get("allow") or [])
    assert "market_data_get_snapshot" not in set((gw_after.get("pantheon_tool_grants") or {}).keys())

    snap_after = stack_a["cap_owner"].get_for_persona(pid_a, "daily_cycle").model_dump(mode="json")
    snap_after_meta = snap_after.get("metadata") if isinstance(snap_after.get("metadata"), dict) else {}
    assert "market_data_get_snapshot" not in set(snap_after.get("effective_tools") or [])
    assert "market_data_get_snapshot" not in set((snap_after_meta.get("granted_tools") or {}).keys())
    assert "market_data_get_snapshot" not in set((snap_after_meta.get("tool_pins") or {}).keys())

    # Second pure-dedup replay stays idempotent with zero duplicates.
    tu_replay_2: dict[str, Any] = {}
    _project_tool_measurements(
        owners_a.tool_measurement_owner, p_a_dict, bind_a, run_a, record_a, tu_replay_2, revision=False
    )
    assert tu_replay_2["measurement_delivery"]["added"] == 0
    assert tu_replay_2["measurement_delivery"]["replayed"] == 2
    recs_after_2 = stack_a["persona_client"].get(
        f"/api/personas/{pid_a}/tool-lifecycle/recommendations?action=revoke", headers=read_hdr
    ).json()["items"]
    assert len(recs_after_2) == 1
    assert recs_after_2[0]["recommendation_id"] == recs_after[0]["recommendation_id"]
    assert recs_after_2[0]["status"] == "revoked"

    # Subcase B: One-shot concurrent_lifecycle_update leaves 0 recs; CycleOwners pure-dedup replay backfills 1 retain.
    dir_b = tmp_path / "r11_cycle_dedup_backfill"
    dir_b.mkdir(parents=True, exist_ok=True)
    stack_b = _build_stack(dir_b, monkeypatch, clock=[_t0()])
    pid_b = "persona-p03-r11-cycle-bf"
    stack_b["seed_persona"](pid_b, "tenant-alpha")
    read_hdr_b = {
        "Authorization": f"Bearer {_mint_jwt(sub='persona-admin-1', roles=['persona.admin'], tenant_id='tenant-alpha')}",
        "X-Tenant-Id": "tenant-alpha",
    }
    base_rev_b = stack_b["profile_owner"].get_profile_state(persona_id=pid_b, tenant_id="tenant-alpha")[
        "active_revision"
    ]
    snap_b = f"snap-{pid_b}-r1"
    owners_b = CycleOwners(stack_b["persona_owner"], pool_store=None)
    assert owners_b.tool_measurement_owner is not stack_b["measurement_owner"]
    p_b_dict = stack_b["persona_owner"].get(pid_b).model_dump(mode="json")
    bind_b = {
        "tenant_id": "tenant-alpha",
        "persona_id": pid_b,
        "snapshot_id": snap_b,
        "profile_revision": base_rev_b,
    }
    run_b = {
        "run_ref": "run-r11-bf-batch",
        "tenant_id": "tenant-alpha",
        "persona_id": pid_b,
        "purpose": "daily_cycle",
        "snapshot_id": snap_b,
        "profile_revision": base_rev_b,
    }
    calls_b = []
    for idx in (1, 2):
        rec_ok = _make_p3a_receipt(
            persona_id=pid_b,
            tenant_id="tenant-alpha",
            source_event_id=f"ev-r11-bf-{idx}",
            attempt_id=f"att-r11-bf-{idx}",
            work_ref=f"wk-r11-bf-{idx}",
            tool_id="persona_memory_recall",
            tool_version="1.0.0",
            outcome="ok",
            profile_revision=base_rev_b,
        )
        rec_ok["run_ref"] = "run-r11-bf-batch"
        rec_ok["run_id"] = "rid-r11-bf-batch"
        rec_ok["outcome_category"] = "success"
        calls_b.append({"tool": "persona_memory_recall", "outcome": "ok", "measurement": rec_ok})
    record_b = {
        "run_ref": "run-r11-bf-batch",
        "run_id": "rid-r11-bf-batch",
        "tenant_id": "tenant-alpha",
        "persona_id": pid_b,
        "purpose": "daily_cycle",
        "snapshot_id": snap_b,
        "profile_revision": base_rev_b,
        "calls": calls_b,
    }

    orig_produce = stack_b["lifecycle_owner"].produce_recommendations_from_measurements
    inject = {"remaining": 1}

    def _flaky_produce(**kwargs: Any) -> dict[str, Any]:
        if inject["remaining"] > 0:
            inject["remaining"] -= 1
            raise ToolLifecycleError("concurrent_lifecycle_update", 409)
        return orig_produce(**kwargs)

    stack_b["lifecycle_owner"].produce_recommendations_from_measurements = _flaky_produce

    tu_bf_1: dict[str, Any] = {}
    _project_tool_measurements(
        owners_b.tool_measurement_owner, p_b_dict, bind_b, run_b, record_b, tu_bf_1, revision=False
    )
    assert tu_bf_1["measurement_delivery"]["added"] == 2
    assert tu_bf_1["measurement_delivery"]["replayed"] == 0
    assert stack_b["persona_client"].get(
        f"/api/personas/{pid_b}/tool-lifecycle/recommendations", headers=read_hdr_b
    ).json()["items"] == []

    # First pure-dedup replay via CycleOwners backfills 1 retain recommendation.
    tu_bf_2: dict[str, Any] = {}
    _project_tool_measurements(
        owners_b.tool_measurement_owner, p_b_dict, bind_b, run_b, record_b, tu_bf_2, revision=False
    )
    assert tu_bf_2["measurement_delivery"]["added"] == 0
    assert tu_bf_2["measurement_delivery"]["replayed"] == 2
    bf_recs = stack_b["persona_client"].get(
        f"/api/personas/{pid_b}/tool-lifecycle/recommendations", headers=read_hdr_b
    ).json()["items"]
    assert len(bf_recs) == 1
    assert bf_recs[0]["action"] == "retain"
    assert bf_recs[0]["current_capability"] == "persona_memory_recall"
    assert bf_recs[0]["grant_mutated"] is False
    assert set(bf_recs[0]["evidence_refs"]) == {"work_ref:wk-r11-bf-1", "work_ref:wk-r11-bf-2"}

    # Second pure-dedup replay stays idempotent with zero duplicates.
    tu_bf_3: dict[str, Any] = {}
    _project_tool_measurements(
        owners_b.tool_measurement_owner, p_b_dict, bind_b, run_b, record_b, tu_bf_3, revision=False
    )
    assert tu_bf_3["measurement_delivery"]["added"] == 0
    assert tu_bf_3["measurement_delivery"]["replayed"] == 2
    bf_recs_2 = stack_b["persona_client"].get(
        f"/api/personas/{pid_b}/tool-lifecycle/recommendations", headers=read_hdr_b
    ).json()["items"]
    assert len(bf_recs_2) == 1
    assert bf_recs_2[0]["recommendation_id"] == bf_recs[0]["recommendation_id"]


def test_p03_round11_over_cap_evaluation_prioritizes_active_pin_risk_and_drains_on_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #9114 round-11 Finding ②: Over-cap evals never starve active-pin risks behind old retains."""
    from integrations.openclaw.persona_agent_sync import readback_agent_tool_profile

    # Subcase A: Single batch of 22 distinct works (0.0.0..0.9.0 ok x2, 1.0.0 refused x2).
    dir_a = tmp_path / "r11_overcap_batch"
    dir_a.mkdir(parents=True, exist_ok=True)
    stack_a = _build_stack(dir_a, monkeypatch, clock=[_t0()])
    pid_a = "persona-p03-r11-cap-a"
    stack_a["seed_persona"](pid_a, "tenant-alpha")
    admin_tok = _mint_jwt(sub="persona-admin-1", roles=["persona.admin"], tenant_id="tenant-alpha")
    approver_tok = _mint_jwt(
        sub="gov-approver-1",
        roles=["risk_owner", "governance_committee"],
        tenant_id="tenant-alpha",
    )
    mut_hdr = {"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha"}

    g_md = stack_a["grant_tool_e2e"](
        persona_id=pid_a,
        tenant_id="tenant-alpha",
        tool_name="market_data_get_snapshot",
        tool_version="1.0.0",
        schema_digest=MARKET_DATA_SCHEMA_DIGEST,
        server_id=MARKET_DATA_MCP_SERVER_ID,
        idem_suffix="r11-cap-a-md",
    )
    rev_a = g_md["revision_id"]

    receipts_22: list[dict[str, Any]] = []
    for minor in range(10):
        ver = f"0.{minor}.0"
        for idx in (1, 2):
            receipts_22.append(
                _make_p3a_receipt(
                    persona_id=pid_a,
                    tenant_id="tenant-alpha",
                    source_event_id=f"ev-r11-old-{minor}-{idx}",
                    attempt_id=f"att-r11-old-{minor}-{idx}",
                    work_ref=f"wk-r11-old-{minor}-{idx}",
                    tool_id="market_data_get_snapshot",
                    tool_version=ver,
                    outcome="ok",
                    profile_revision=rev_a,
                )
            )
    for idx in (1, 2):
        receipts_22.append(
            _make_p3a_receipt(
                persona_id=pid_a,
                tenant_id="tenant-alpha",
                source_event_id=f"ev-r11-cur-{idx}",
                attempt_id=f"att-r11-cur-{idx}",
                work_ref=f"wk-r11-cur-{idx}",
                tool_id="market_data_get_snapshot",
                tool_version="1.0.0",
                outcome="refused",
                reason="denied",
                status_code=403,
                profile_revision=rev_a,
            )
        )
    assert len(receipts_22) == 22

    post_1 = stack_a["persona_client"].post(
        f"/api/personas/{pid_a}/tool-measurements/receipts",
        headers={**mut_hdr, "Idempotency-Key": "r11-cap-batch-1"},
        json={"receipts": receipts_22},
    )
    assert post_1.status_code == 201, post_1.text
    assert post_1.json()["added"] == 22

    recs_1 = stack_a["persona_client"].get(
        f"/api/personas/{pid_a}/tool-lifecycle/recommendations", headers=mut_hdr
    ).json()["items"]
    assert len(recs_1) == 10
    rev_recs_1 = [r for r in recs_1 if r["action"] == "revoke" and r["current_version"] == "1.0.0"]
    assert len(rev_recs_1) == 1
    assert rev_recs_1[0]["status"] == "submitted"
    assert rev_recs_1[0]["grant_mutated"] is False
    assert rev_recs_1[0]["governance_decision_id"] == g_md["decision_id"]
    assert set(rev_recs_1[0]["evidence_refs"]) == {"work_ref:wk-r11-cur-1", "work_ref:wk-r11-cur-2"}
    assert sum(1 for r in recs_1 if r["action"] == "retain") == 9

    # Zero self-approval / self-grant across all three planes.
    assert "market_data_get_snapshot" in stack_a["profile_owner"].get_profile_state(
        persona_id=pid_a, tenant_id="tenant-alpha"
    )["active_grants"]
    gw_pre = readback_agent_tool_profile(_make_gateway_cli_runner(stack_a["agents_state"]), pid_a)
    assert "market_data_get_snapshot" in set((gw_pre.get("tools") or {}).get("allow") or [])
    snap_pre = stack_a["cap_owner"].get_for_persona(pid_a, "daily_cycle").model_dump(mode="json")
    assert "market_data_get_snapshot" in set(snap_pre.get("effective_tools") or [])

    # Pure-dedup replay drains the remaining unprocessed version (0.9.0 retain -> 11 total, zero duplicates).
    post_2 = stack_a["persona_client"].post(
        f"/api/personas/{pid_a}/tool-measurements/receipts",
        headers={**mut_hdr, "Idempotency-Key": "r11-cap-batch-2"},
        json={"receipts": receipts_22},
    )
    assert post_2.status_code == 200, post_2.text
    assert post_2.json()["added"] == 0
    assert post_2.json()["deduplicated"] == 22

    recs_2 = stack_a["persona_client"].get(
        f"/api/personas/{pid_a}/tool-lifecycle/recommendations", headers=mut_hdr
    ).json()["items"]
    assert len(recs_2) == 11
    assert sum(1 for r in recs_2 if r["action"] == "revoke" and r["current_version"] == "1.0.0") == 1
    assert sum(1 for r in recs_2 if r["action"] == "retain") == 10

    re_a = stack_a["persona_client"].post(
        f"/api/personas/{pid_a}/tool-lifecycle/recommendations/reconcile", headers=mut_hdr, json={}
    )
    assert re_a.status_code == 200, re_a.text
    recs_3 = stack_a["persona_client"].get(
        f"/api/personas/{pid_a}/tool-lifecycle/recommendations", headers=mut_hdr
    ).json()["items"]
    assert len(recs_3) == 11
    rev_rec_3 = next(r for r in recs_3 if r["action"] == "revoke" and r["current_version"] == "1.0.0")
    assert rev_rec_3["status"] == "submitted"
    assert rev_rec_3["grant_mutated"] is False
    assert "market_data_get_snapshot" in stack_a["profile_owner"].get_profile_state(
        persona_id=pid_a, tenant_id="tenant-alpha"
    )["active_grants"]

    # After Governance approves revocation, reconcile strips the active grant across all three planes.
    dec_obj = stack_a["gov_store"].get(g_md["decision_id"])
    rev_http = stack_a["gov_client"].post(
        f"/api/governance/approvals/{g_md['decision_id']}/revoke",
        headers={"Authorization": f"Bearer {approver_tok}", "Idempotency-Key": "r11-cap-gov-revoke"},
        json={"expected_version": dec_obj.version, "actor_id": "gov-approver-1", "actor_role": "risk_owner"},
    )
    assert rev_http.status_code == 200, rev_http.text
    re_after_gov = stack_a["persona_client"].post(
        f"/api/personas/{pid_a}/tool-lifecycle/recommendations/reconcile", headers=mut_hdr, json={}
    )
    assert re_after_gov.status_code == 200, re_after_gov.text
    rev_rec_final = next(
        r
        for r in stack_a["persona_client"].get(
            f"/api/personas/{pid_a}/tool-lifecycle/recommendations", headers=mut_hdr
        ).json()["items"]
        if r["action"] == "revoke" and r["current_version"] == "1.0.0"
    )
    assert rev_rec_final["status"] == "revoked"
    assert "market_data_get_snapshot" not in stack_a["profile_owner"].get_profile_state(
        persona_id=pid_a, tenant_id="tenant-alpha"
    )["active_grants"]
    gw_post = readback_agent_tool_profile(_make_gateway_cli_runner(stack_a["agents_state"]), pid_a)
    assert "market_data_get_snapshot" not in set((gw_post.get("tools") or {}).get("allow") or [])
    snap_post = stack_a["cap_owner"].get_for_persona(pid_a, "daily_cycle").model_dump(mode="json")
    assert "market_data_get_snapshot" not in set(snap_post.get("effective_tools") or [])

    # Subcase B: 10 old retains already processed before active-pin 1.0.0 risk and 0.10.0 retain arrive.
    dir_b = tmp_path / "r11_overcap_existing"
    dir_b.mkdir(parents=True, exist_ok=True)
    stack_b = _build_stack(dir_b, monkeypatch, clock=[_t0()])
    pid_b = "persona-p03-r11-cap-b"
    stack_b["seed_persona"](pid_b, "tenant-alpha")
    mut_hdr_b = {
        "Authorization": f"Bearer {_mint_jwt(sub='persona-admin-1', roles=['persona.admin'], tenant_id='tenant-alpha')}",
        "X-Tenant-Id": "tenant-alpha",
    }
    g_md_b = stack_b["grant_tool_e2e"](
        persona_id=pid_b,
        tenant_id="tenant-alpha",
        tool_name="market_data_get_snapshot",
        tool_version="1.0.0",
        schema_digest=MARKET_DATA_SCHEMA_DIGEST,
        server_id=MARKET_DATA_MCP_SERVER_ID,
        idem_suffix="r11-cap-b-md",
    )
    rev_b = g_md_b["revision_id"]

    old_20: list[dict[str, Any]] = []
    for minor in range(10):
        ver = f"0.{minor}.0"
        for idx in (1, 2):
            old_20.append(
                _make_p3a_receipt(
                    persona_id=pid_b,
                    tenant_id="tenant-alpha",
                    source_event_id=f"ev-r11b-old-{minor}-{idx}",
                    attempt_id=f"att-r11b-old-{minor}-{idx}",
                    work_ref=f"wk-r11b-old-{minor}-{idx}",
                    tool_id="market_data_get_snapshot",
                    tool_version=ver,
                    outcome="ok",
                    profile_revision=rev_b,
                )
            )
    p_old = stack_b["persona_client"].post(
        f"/api/personas/{pid_b}/tool-measurements/receipts",
        headers={**mut_hdr_b, "Idempotency-Key": "r11-cap-b-old"},
        json={"receipts": old_20},
    )
    assert p_old.status_code == 201, p_old.text
    assert len(
        stack_b["persona_client"].get(
            f"/api/personas/{pid_b}/tool-lifecycle/recommendations", headers=mut_hdr_b
        ).json()["items"]
    ) == 10

    new_4 = [
        _make_p3a_receipt(
            persona_id=pid_b,
            tenant_id="tenant-alpha",
            source_event_id=f"ev-r11b-cur-{idx}",
            attempt_id=f"att-r11b-cur-{idx}",
            work_ref=f"wk-r11b-cur-{idx}",
            tool_id="market_data_get_snapshot",
            tool_version="1.0.0",
            outcome="refused",
            reason="denied",
            status_code=403,
            profile_revision=rev_b,
        )
        for idx in (1, 2)
    ] + [
        _make_p3a_receipt(
            persona_id=pid_b,
            tenant_id="tenant-alpha",
            source_event_id=f"ev-r11b-extra-{idx}",
            attempt_id=f"att-r11b-extra-{idx}",
            work_ref=f"wk-r11b-extra-{idx}",
            tool_id="market_data_get_snapshot",
            tool_version="0.10.0",
            outcome="ok",
            profile_revision=rev_b,
        )
        for idx in (1, 2)
    ]
    p_new = stack_b["persona_client"].post(
        f"/api/personas/{pid_b}/tool-measurements/receipts",
        headers={**mut_hdr_b, "Idempotency-Key": "r11-cap-b-new"},
        json={"receipts": new_4},
    )
    assert p_new.status_code == 201, p_new.text

    recs_b = stack_b["persona_client"].get(
        f"/api/personas/{pid_b}/tool-lifecycle/recommendations", headers=mut_hdr_b
    ).json()["items"]
    assert len(recs_b) == 12
    rev_b_recs = [r for r in recs_b if r["action"] == "revoke" and r["current_version"] == "1.0.0"]
    assert len(rev_b_recs) == 1
    assert rev_b_recs[0]["status"] == "submitted"
    assert rev_b_recs[0]["grant_mutated"] is False
    assert rev_b_recs[0]["governance_decision_id"] == g_md_b["decision_id"]
    assert any(r["action"] == "retain" and r["current_version"] == "0.10.0" for r in recs_b)
    assert "market_data_get_snapshot" in stack_b["profile_owner"].get_profile_state(
        persona_id=pid_b, tenant_id="tenant-alpha"
    )["active_grants"]
    gw_b = readback_agent_tool_profile(_make_gateway_cli_runner(stack_b["agents_state"]), pid_b)
    assert "market_data_get_snapshot" in set((gw_b.get("tools") or {}).get("allow") or [])
    snap_b = stack_b["cap_owner"].get_for_persona(pid_b, "daily_cycle").model_dump(mode="json")
    assert "market_data_get_snapshot" in set(snap_b.get("effective_tools") or [])

    # Resend + reconcile stay at 12 recommendations with zero duplicates and zero self-approval.
    p_resend = stack_b["persona_client"].post(
        f"/api/personas/{pid_b}/tool-measurements/receipts",
        headers={**mut_hdr_b, "Idempotency-Key": "r11-cap-b-resend"},
        json={"receipts": new_4},
    )
    assert p_resend.status_code == 200, p_resend.text
    assert p_resend.json()["deduplicated"] == 4
    re_b = stack_b["persona_client"].post(
        f"/api/personas/{pid_b}/tool-lifecycle/recommendations/reconcile", headers=mut_hdr_b, json={}
    )
    assert re_b.status_code == 200, re_b.text
    assert len(
        stack_b["persona_client"].get(
            f"/api/personas/{pid_b}/tool-lifecycle/recommendations", headers=mut_hdr_b
        ).json()["items"]
    ) == 12
    assert "market_data_get_snapshot" in stack_b["profile_owner"].get_profile_state(
        persona_id=pid_b, tenant_id="tenant-alpha"
    )["active_grants"]


def test_p03_round12_mixed_batch_covers_added_and_dedup_tools_within_single_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #9114 round-12 Finding ①: Mixed batch evaluates added + dedup tools once within single cap."""
    from integrations.openclaw.persona_agent_sync import readback_agent_tool_profile
    from services.persona.persona_cycle_controller import CycleOwners, _project_tool_measurements
    from services.persona.tool_lifecycle_governance import (
        MAX_AUTO_RECOMMENDATIONS_PER_EVAL,
        ToolLifecycleError,
    )

    def _mk_call(
        *,
        pid: str,
        rev: str,
        run_ref: str,
        run_id: str,
        ev_id: str,
        att_id: str,
        work_ref: str,
        tool_id: str,
        tool_version: str,
        outcome: str,
        reason: str | None = None,
        status_code: int | None = None,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = dict(
            persona_id=pid,
            tenant_id="tenant-alpha",
            source_event_id=ev_id,
            attempt_id=att_id,
            work_ref=work_ref,
            tool_id=tool_id,
            tool_version=tool_version,
            outcome=outcome,
            profile_revision=rev,
        )
        if reason is not None:
            kwargs["reason"] = reason
        if status_code is not None:
            kwargs["status_code"] = status_code
        rec = _make_p3a_receipt(**kwargs)
        rec["run_ref"] = run_ref
        rec["run_id"] = run_id
        rec["outcome_category"] = "refused" if outcome == "refused" else "success"
        return {"tool": tool_id, "outcome": outcome, "measurement": rec}

    def _assert_md_active_all_three(stack: dict[str, Any], pid: str) -> None:
        assert "market_data_get_snapshot" in stack["profile_owner"].get_profile_state(
            persona_id=pid, tenant_id="tenant-alpha"
        )["active_grants"]
        gw = readback_agent_tool_profile(_make_gateway_cli_runner(stack["agents_state"]), pid)
        assert "market_data_get_snapshot" in set((gw.get("tools") or {}).get("allow") or [])
        snap = stack["cap_owner"].get_for_persona(pid, "daily_cycle").model_dump(mode="json")
        assert "market_data_get_snapshot" in set(snap.get("effective_tools") or [])

    # Subcase A (concurrent_lifecycle_update) & Subcase B (apply switch off -> on).
    for mode in ("concurrent_update", "apply_switch"):
        sub_dir = tmp_path / f"r12_mixed_{mode}"
        sub_dir.mkdir(parents=True, exist_ok=True)
        stack = _build_stack(sub_dir, monkeypatch, clock=[_t0()])
        pid = f"persona-p03-r12-mix-{mode.replace('_', '-')}"
        stack["seed_persona"](pid, "tenant-alpha")
        admin_tok = _mint_jwt(sub="persona-admin-1", roles=["persona.admin"], tenant_id="tenant-alpha")
        read_hdr = {"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha"}
        g_md = stack["grant_tool_e2e"](
            persona_id=pid,
            tenant_id="tenant-alpha",
            tool_name="market_data_get_snapshot",
            tool_version="1.0.0",
            schema_digest=MARKET_DATA_SCHEMA_DIGEST,
            server_id=MARKET_DATA_MCP_SERVER_ID,
            idem_suffix=f"r12-mix-{mode}",
        )
        rev = g_md["revision_id"]
        snap_id = stack["cap_owner"].get_for_persona(pid, "daily_cycle").snapshot_id
        owners = CycleOwners(stack["persona_owner"], pool_store=None)
        assert owners.tool_measurement_owner is not stack["measurement_owner"]
        p_dict = stack["persona_owner"].get(pid).model_dump(mode="json")
        bind = {"tenant_id": "tenant-alpha", "persona_id": pid, "snapshot_id": snap_id, "profile_revision": rev}
        run_ref = f"run-r12-mix-{mode}"
        run_id = f"rid-r12-mix-{mode}"
        run = {
            "run_ref": run_ref,
            "tenant_id": "tenant-alpha",
            "persona_id": pid,
            "purpose": "daily_cycle",
            "snapshot_id": snap_id,
            "profile_revision": rev,
        }
        refused_2 = [
            _mk_call(
                pid=pid,
                rev=rev,
                run_ref=run_ref,
                run_id=run_id,
                ev_id=f"ev-r12-{mode}-ref-{idx}",
                att_id=f"att-r12-{mode}-ref-{idx}",
                work_ref=f"wk-r12-{mode}-ref-{idx}",
                tool_id="market_data_get_snapshot",
                tool_version="1.0.0",
                outcome="refused",
                reason="denied",
                status_code=403,
            )
            for idx in (1, 2)
        ]
        ok_2 = [
            _mk_call(
                pid=pid,
                rev=rev,
                run_ref=run_ref,
                run_id=run_id,
                ev_id=f"ev-r12-{mode}-ok-{idx}",
                att_id=f"att-r12-{mode}-ok-{idx}",
                work_ref=f"wk-r12-{mode}-ok-{idx}",
                tool_id="persona_memory_recall",
                tool_version="1.0.0",
                outcome="ok",
            )
            for idx in (1, 2)
        ]

        orig_produce = stack["lifecycle_owner"].produce_recommendations_from_measurements
        produce_calls: list[list[str] | None] = []
        inject = {"remaining": 1 if mode == "concurrent_update" else 0}

        def _counting_produce(**kwargs: Any) -> dict[str, Any]:
            produce_calls.append(kwargs.get("target_tools"))
            if inject["remaining"] > 0:
                inject["remaining"] -= 1
                raise ToolLifecycleError("concurrent_lifecycle_update", 409)
            return orig_produce(**kwargs)

        stack["lifecycle_owner"].produce_recommendations_from_measurements = _counting_produce

        if mode == "apply_switch":
            monkeypatch.setenv("PANTHEON_TOOL_LIFECYCLE_APPLY_ENABLED", "false")
        tu1: dict[str, Any] = {}
        _project_tool_measurements(
            owners.tool_measurement_owner,
            p_dict,
            bind,
            run,
            {**run, "run_id": run_id, "calls": refused_2},
            tu1,
            revision=False,
        )
        assert tu1["measurement_delivery"]["added"] == 2
        assert tu1["measurement_delivery"]["replayed"] == 0
        assert tu1["measurement_delivery"]["pending"] == 0
        assert stack["persona_client"].get(
            f"/api/personas/{pid}/tool-lifecycle/recommendations", headers=read_hdr
        ).json()["items"] == []

        if mode == "apply_switch":
            monkeypatch.setenv("PANTHEON_TOOL_LIFECYCLE_APPLY_ENABLED", "true")
        produce_calls.clear()
        tu2: dict[str, Any] = {}
        _project_tool_measurements(
            owners.tool_measurement_owner,
            p_dict,
            bind,
            run,
            {**run, "run_id": run_id, "calls": [*refused_2, *ok_2]},
            tu2,
            revision=False,
        )
        assert tu2["measurement_delivery"]["added"] == 2
        assert tu2["measurement_delivery"]["replayed"] == 2
        assert tu2["measurement_delivery"]["pending"] == 0
        # Producer ran strictly once covering both added and deduplicated tools.
        assert len(produce_calls) == 1
        assert set(produce_calls[0] or ()) == {"market_data_get_snapshot", "persona_memory_recall"}

        recs_mix = stack["persona_client"].get(
            f"/api/personas/{pid}/tool-lifecycle/recommendations", headers=read_hdr
        ).json()["items"]
        rev_recs = [r for r in recs_mix if r["action"] == "revoke" and r["current_capability"] == "market_data_get_snapshot"]
        ret_recs = [r for r in recs_mix if r["action"] == "retain" and r["current_capability"] == "persona_memory_recall"]
        assert len(rev_recs) == 1
        assert rev_recs[0]["status"] == "submitted"
        assert rev_recs[0]["grant_mutated"] is False
        assert rev_recs[0]["governance_decision_id"] == g_md["decision_id"]
        assert len(ret_recs) == 1
        assert ret_recs[0]["grant_mutated"] is False
        assert len(recs_mix) == 2
        _assert_md_active_all_three(stack, pid)

        # Follow-up pure resend of all 4 stays at exact 2 recommendations with zero grant mutation.
        tu3: dict[str, Any] = {}
        _project_tool_measurements(
            owners.tool_measurement_owner,
            p_dict,
            bind,
            run,
            {**run, "run_id": run_id, "calls": [*refused_2, *ok_2]},
            tu3,
            revision=False,
        )
        assert tu3["measurement_delivery"]["added"] == 0
        assert tu3["measurement_delivery"]["replayed"] == 4
        recs_after = stack["persona_client"].get(
            f"/api/personas/{pid}/tool-lifecycle/recommendations", headers=read_hdr
        ).json()["items"]
        assert len(recs_after) == 2
        assert {r["recommendation_id"] for r in recs_after} == {r["recommendation_id"] for r in recs_mix}
        _assert_md_active_all_three(stack, pid)

    # Subcase C: Single-eval cap (MAX_AUTO_RECOMMENDATIONS_PER_EVAL = 10) is preserved on mixed batch.
    dir_c = tmp_path / "r12_mixed_single_cap"
    dir_c.mkdir(parents=True, exist_ok=True)
    stack_c = _build_stack(dir_c, monkeypatch, clock=[_t0()])
    pid_c = "persona-p03-r12-mix-cap"
    stack_c["seed_persona"](pid_c, "tenant-alpha")
    read_hdr_c = {
        "Authorization": f"Bearer {_mint_jwt(sub='persona-admin-1', roles=['persona.admin'], tenant_id='tenant-alpha')}",
        "X-Tenant-Id": "tenant-alpha",
    }
    g_md_c = stack_c["grant_tool_e2e"](
        persona_id=pid_c,
        tenant_id="tenant-alpha",
        tool_name="market_data_get_snapshot",
        tool_version="1.0.0",
        schema_digest=MARKET_DATA_SCHEMA_DIGEST,
        server_id=MARKET_DATA_MCP_SERVER_ID,
        idem_suffix="r12-mix-cap",
    )
    rev_c = g_md_c["revision_id"]
    snap_c = stack_c["cap_owner"].get_for_persona(pid_c, "daily_cycle").snapshot_id
    owners_c = CycleOwners(stack_c["persona_owner"], pool_store=None)
    p_dict_c = stack_c["persona_owner"].get(pid_c).model_dump(mode="json")
    bind_c = {"tenant_id": "tenant-alpha", "persona_id": pid_c, "snapshot_id": snap_c, "profile_revision": rev_c}
    run_c = {
        "run_ref": "run-r12-mix-cap",
        "tenant_id": "tenant-alpha",
        "persona_id": pid_c,
        "purpose": "daily_cycle",
        "snapshot_id": snap_c,
        "profile_revision": rev_c,
    }
    ref_c = [
        _mk_call(
            pid=pid_c,
            rev=rev_c,
            run_ref="run-r12-mix-cap",
            run_id="rid-r12-mix-cap",
            ev_id=f"ev-r12c-ref-{idx}",
            att_id=f"att-r12c-ref-{idx}",
            work_ref=f"wk-r12c-ref-{idx}",
            tool_id="market_data_get_snapshot",
            tool_version="1.0.0",
            outcome="refused",
            reason="denied",
            status_code=403,
        )
        for idx in (1, 2)
    ]
    new_20_c = [
        _mk_call(
            pid=pid_c,
            rev=rev_c,
            run_ref="run-r12-mix-cap",
            run_id="rid-r12-mix-cap",
            ev_id=f"ev-r12c-ok-{minor}-{idx}",
            att_id=f"att-r12c-ok-{minor}-{idx}",
            work_ref=f"wk-r12c-ok-{minor}-{idx}",
            tool_id="persona_memory_recall",
            tool_version=f"0.{minor}.0",
            outcome="ok",
        )
        for minor in range(10)
        for idx in (1, 2)
    ]
    monkeypatch.setenv("PANTHEON_TOOL_LIFECYCLE_APPLY_ENABLED", "false")
    _project_tool_measurements(
        owners_c.tool_measurement_owner,
        p_dict_c,
        bind_c,
        run_c,
        {**run_c, "run_id": "rid-r12-mix-cap", "calls": ref_c},
        {},
        revision=False,
    )
    assert stack_c["persona_client"].get(
        f"/api/personas/{pid_c}/tool-lifecycle/recommendations", headers=read_hdr_c
    ).json()["items"] == []

    monkeypatch.setenv("PANTHEON_TOOL_LIFECYCLE_APPLY_ENABLED", "true")
    tu_cap: dict[str, Any] = {}
    _project_tool_measurements(
        owners_c.tool_measurement_owner,
        p_dict_c,
        bind_c,
        run_c,
        {**run_c, "run_id": "rid-r12-mix-cap", "calls": [*ref_c, *new_20_c]},
        tu_cap,
        revision=False,
    )
    assert tu_cap["measurement_delivery"]["added"] == 20
    assert tu_cap["measurement_delivery"]["replayed"] == 2
    recs_cap_1 = stack_c["persona_client"].get(
        f"/api/personas/{pid_c}/tool-lifecycle/recommendations", headers=read_hdr_c
    ).json()["items"]
    assert len(recs_cap_1) == MAX_AUTO_RECOMMENDATIONS_PER_EVAL == 10
    rev_cap_1 = [r for r in recs_cap_1 if r["action"] == "revoke" and r["current_capability"] == "market_data_get_snapshot"]
    assert len(rev_cap_1) == 1
    assert rev_cap_1[0]["status"] == "submitted"
    assert rev_cap_1[0]["grant_mutated"] is False
    assert rev_cap_1[0]["governance_decision_id"] == g_md_c["decision_id"]
    assert sum(1 for r in recs_cap_1 if r["action"] == "retain") == 9
    _assert_md_active_all_three(stack_c, pid_c)

    # Pure resend drains the 11th retain with zero duplicates and zero grant mutation.
    tu_cap_2: dict[str, Any] = {}
    _project_tool_measurements(
        owners_c.tool_measurement_owner,
        p_dict_c,
        bind_c,
        run_c,
        {**run_c, "run_id": "rid-r12-mix-cap", "calls": [*ref_c, *new_20_c]},
        tu_cap_2,
        revision=False,
    )
    assert tu_cap_2["measurement_delivery"]["added"] == 0
    assert tu_cap_2["measurement_delivery"]["replayed"] == 22
    recs_cap_2 = stack_c["persona_client"].get(
        f"/api/personas/{pid_c}/tool-lifecycle/recommendations", headers=read_hdr_c
    ).json()["items"]
    assert len(recs_cap_2) == 11
    assert sum(1 for r in recs_cap_2 if r["action"] == "revoke") == 1
    assert sum(1 for r in recs_cap_2 if r["action"] == "retain") == 10
    _assert_md_active_all_three(stack_c, pid_c)


def test_p03_round12_ranking_and_submit_share_content_digest_dedup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #9114 round-12 Finding ②: Verified replays changing eval_digest must not starve version 0.10.0."""
    sub_dir = tmp_path / "r12_content_digest_dedup"
    sub_dir.mkdir(parents=True, exist_ok=True)
    stack = _build_stack(sub_dir, monkeypatch, clock=[_t0()])
    pid = "persona-p03-r12-digest"
    stack["seed_persona"](pid, "tenant-alpha")
    admin_tok = _mint_jwt(sub="persona-admin-1", roles=["persona.admin"], tenant_id="tenant-alpha")
    mut_hdr = {"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha"}
    base_rev = stack["profile_owner"].get_profile_state(persona_id=pid, tenant_id="tenant-alpha")[
        "active_revision"
    ]

    # Step 1: 10 versions (0.00.0..0.09.0), 2 ok works each -> 10 retain recommendations.
    for minor in range(10):
        ver = f"0.{minor:02d}.0"
        receipts = [
            _make_p3a_receipt(
                persona_id=pid,
                tenant_id="tenant-alpha",
                source_event_id=f"ev-r12d-{minor:02d}-{idx}",
                attempt_id=f"att-r12d-{minor:02d}-{idx}",
                work_ref=f"wk-r12d-{minor:02d}-{idx}",
                tool_id="persona_memory_recall",
                tool_version=ver,
                outcome="ok",
                profile_revision=base_rev,
            )
            for idx in (1, 2)
        ]
        r_ing = stack["persona_client"].post(
            f"/api/personas/{pid}/tool-measurements/receipts",
            headers={**mut_hdr, "Idempotency-Key": f"r12d-ing-{minor:02d}"},
            json={"receipts": receipts},
        )
        assert r_ing.status_code == 201, r_ing.text

    recs_10 = stack["persona_client"].get(
        f"/api/personas/{pid}/tool-lifecycle/recommendations", headers=mut_hdr
    ).json()["items"]
    assert len(recs_10) == 10

    # Step 2: Record a verified replay receipt on the first work of each version 0.00.0..0.09.0.
    # This changes eval_digest/idempotency_key while keeping content_digest unchanged.
    for minor in range(10):
        rep_resp = stack["persona_client"].post(
            f"/api/personas/{pid}/tool-measurements/replays",
            headers={**mut_hdr, "Idempotency-Key": f"r12d-rep-{minor:02d}"},
            json={
                "replay_receipt": {
                    "replay_receipt_id": f"rp-r12d-{minor:02d}",
                    "original_attempt_id": f"att-r12d-{minor:02d}-1",
                    "work_ref": f"wk-r12d-{minor:02d}-1",
                    "tenant_id": "tenant-alpha",
                    "persona_id": pid,
                    "verifier": "independent-replay-verifier",
                    "status": "verified",
                }
            },
        )
        assert rep_resp.status_code == 201, rep_resp.text

    recs_after_rep = stack["persona_client"].get(
        f"/api/personas/{pid}/tool-lifecycle/recommendations", headers=mut_hdr
    ).json()["items"]
    assert len(recs_after_rep) == 10

    # Step 3: Ingest 11th version 0.10.0 while apply switch is disabled, then explicitly call producer.
    rec_010 = [
        _make_p3a_receipt(
            persona_id=pid,
            tenant_id="tenant-alpha",
            source_event_id=f"ev-r12d-10-{idx}",
            attempt_id=f"att-r12d-10-{idx}",
            work_ref=f"wk-r12d-10-{idx}",
            tool_id="persona_memory_recall",
            tool_version="0.10.0",
            outcome="ok",
            profile_revision=base_rev,
        )
        for idx in (1, 2)
    ]
    monkeypatch.setenv("PANTHEON_TOOL_LIFECYCLE_APPLY_ENABLED", "false")
    r_010 = stack["persona_client"].post(
        f"/api/personas/{pid}/tool-measurements/receipts",
        headers={**mut_hdr, "Idempotency-Key": "r12d-ing-10"},
        json={"receipts": rec_010},
    )
    assert r_010.status_code == 201, r_010.text
    assert len(
        stack["persona_client"].get(
            f"/api/personas/{pid}/tool-lifecycle/recommendations", headers=mut_hdr
        ).json()["items"]
    ) == 10

    monkeypatch.setenv("PANTHEON_TOOL_LIFECYCLE_APPLY_ENABLED", "true")
    prod_1 = stack["lifecycle_owner"].produce_recommendations_from_measurements(
        persona_id=pid,
        tenant_id="tenant-alpha",
        actor_id="persona-admin-1",
    )
    assert prod_1["produced_count"] == 1
    assert prod_1["replayed_count"] == 9
    assert prod_1["grant_mutated"] is False
    assert prod_1["self_approved"] is False

    recs_11 = stack["persona_client"].get(
        f"/api/personas/{pid}/tool-lifecycle/recommendations", headers=mut_hdr
    ).json()["items"]
    assert len(recs_11) == 11
    rec_010_items = [r for r in recs_11 if r["current_version"] == "0.10.0"]
    assert len(rec_010_items) == 1
    assert rec_010_items[0]["action"] == "retain"
    assert rec_010_items[0]["grant_mutated"] is False
    assert set(rec_010_items[0]["evidence_refs"]) == {"work_ref:wk-r12d-10-1", "work_ref:wk-r12d-10-2"}

    # Step 4: Pure resend of 0.10.0 receipts + second produce stay at 11 with zero duplicates.
    r_010_resend = stack["persona_client"].post(
        f"/api/personas/{pid}/tool-measurements/receipts",
        headers={**mut_hdr, "Idempotency-Key": "r12d-ing-10-resend"},
        json={"receipts": rec_010},
    )
    assert r_010_resend.status_code == 200, r_010_resend.text
    assert r_010_resend.json()["deduplicated"] == 2

    prod_2 = stack["lifecycle_owner"].produce_recommendations_from_measurements(
        persona_id=pid,
        tenant_id="tenant-alpha",
        actor_id="persona-admin-1",
    )
    assert prod_2["produced_count"] == 0
    assert prod_2["replayed_count"] == 10
    assert len(
        stack["persona_client"].get(
            f"/api/personas/{pid}/tool-lifecycle/recommendations", headers=mut_hdr
        ).json()["items"]
    ) == 11

    # Step 5: Automatic ingestion of 12th version 0.11.0 after 0.10.0 also gets verified replay succeeds cleanly.
    rep_010 = stack["persona_client"].post(
        f"/api/personas/{pid}/tool-measurements/replays",
        headers={**mut_hdr, "Idempotency-Key": "r12d-rep-10"},
        json={
            "replay_receipt": {
                "replay_receipt_id": "rp-r12d-10",
                "original_attempt_id": "att-r12d-10-1",
                "work_ref": "wk-r12d-10-1",
                "tenant_id": "tenant-alpha",
                "persona_id": pid,
                "verifier": "independent-replay-verifier",
                "status": "verified",
            }
        },
    )
    assert rep_010.status_code == 201, rep_010.text

    rec_011 = [
        _make_p3a_receipt(
            persona_id=pid,
            tenant_id="tenant-alpha",
            source_event_id=f"ev-r12d-11-{idx}",
            attempt_id=f"att-r12d-11-{idx}",
            work_ref=f"wk-r12d-11-{idx}",
            tool_id="persona_memory_recall",
            tool_version="0.11.0",
            outcome="ok",
            profile_revision=base_rev,
        )
        for idx in (1, 2)
    ]
    r_011 = stack["persona_client"].post(
        f"/api/personas/{pid}/tool-measurements/receipts",
        headers={**mut_hdr, "Idempotency-Key": "r12d-ing-11"},
        json={"receipts": rec_011},
    )
    assert r_011.status_code == 201, r_011.text
    recs_12 = stack["persona_client"].get(
        f"/api/personas/{pid}/tool-lifecycle/recommendations", headers=mut_hdr
    ).json()["items"]
    assert len(recs_12) == 12
    assert sum(1 for r in recs_12 if r["current_version"] == "0.11.0") == 1


def test_p03_round13_stale_expected_profile_revision_blocks_auto_reconcile_and_preserves_safe_retry_and_revoke(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #9114 round-13 Finding ①: first apply/replace keeps expected_profile_revision constraint; retries & revokes work."""
    from integrations.openclaw.persona_agent_sync import readback_agent_tool_profile

    def _new_ctx(sub_name: str) -> dict[str, Any]:
        sub_dir = tmp_path / sub_name
        sub_dir.mkdir(parents=True, exist_ok=True)
        now_box = [_t0()]
        stack = _build_stack(sub_dir, monkeypatch, clock=now_box)
        pid = f"persona-p03-r13-{sub_name.replace('_', '-')}"
        stack["seed_persona"](pid, "tenant-alpha")
        admin_tok = _mint_jwt(sub="persona-admin-r13", roles=["persona.admin"], tenant_id="tenant-alpha")
        approver_tok = _mint_jwt(
            sub="gov-approver-r13",
            roles=["risk_owner", "governance_committee"],
            tenant_id="tenant-alpha",
        )
        reader_tok = _mint_jwt(sub="auditor-r13", roles=["viewer"], tenant_id="tenant-alpha")
        mut_hdr = {"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha"}
        read_hdr = {"Authorization": f"Bearer {reader_tok}", "X-Tenant-Id": "tenant-alpha"}

        def _submit_tcr(tool_name: str, idem: str, dcs: list[str] | None = None) -> tuple[dict[str, Any], str]:
            use_dcs = dcs or (
                ["market_daily", "governed_research"]
                if tool_name == "pricing_run_analytics"
                else ["market_daily"]
            )
            resp = stack["persona_client"].post(
                f"/api/personas/{pid}/tool-capability-requests",
                headers={**mut_hdr, "Idempotency-Key": idem},
                json=stack["make_tcr_body"](
                    persona_id=pid,
                    tenant_id="tenant-alpha",
                    tool_name=tool_name,
                    tool_version="1.0.0",
                    dcs=use_dcs,
                    idem_suffix=idem,
                ),
            )
            assert resp.status_code in (200, 201), resp.text
            data = resp.json()
            return data, data["governance_decision_id"]

        def _decide(dec_id: str, scope: dict[str, Any]) -> None:
            dec_obj = stack["gov_store"].get(dec_id)
            r = stack["gov_client"].post(
                f"/api/governance/approvals/{dec_id}/decide",
                headers={"Authorization": f"Bearer {approver_tok}", "Idempotency-Key": f"dec-{dec_id}"},
                json={
                    "expected_version": dec_obj.version,
                    "actor_id": "gov-approver-r13",
                    "actor_role": "risk_owner",
                    "outcome": "approved",
                    "rationale": f"round-13 {sub_name}",
                    "expires_at": (now_box[0] + timedelta(hours=24)).isoformat().replace("+00:00", "Z"),
                    "grant_scope": scope,
                },
            )
            assert r.status_code == 200, r.text

        def _revoke_live(dec_id: str, idem: str) -> None:
            dec_obj = stack["gov_store"].get(dec_id)
            r = stack["gov_client"].post(
                f"/api/governance/approvals/{dec_id}/revoke",
                headers={"Authorization": f"Bearer {approver_tok}", "Idempotency-Key": idem},
                json={
                    "expected_version": dec_obj.version,
                    "actor_id": "gov-approver-r13",
                    "actor_role": "risk_owner",
                },
            )
            assert r.status_code == 200, r.text

        def _assert_three_planes(
            label: str,
            *,
            expected_grants: set[str],
            forbidden_tools: set[str],
            expected_rev: str | None = None,
        ) -> dict[str, Any]:
            st = stack["profile_owner"].get_profile_state(persona_id=pid, tenant_id="tenant-alpha")
            act_rev = str(st["active_revision"])
            if expected_rev is not None:
                assert act_rev == expected_rev, f"{label}: active_rev={act_rev} != {expected_rev}"
            assert set((st.get("active_grants") or {}).keys()) == expected_grants, (
                f"{label}: owner grants={st.get('active_grants')}"
            )
            gw_rb = readback_agent_tool_profile(_make_gateway_cli_runner(stack["agents_state"]), pid)
            assert gw_rb.get("profile_revision") == act_rev, (
                f"{label}: gw rev={gw_rb.get('profile_revision')} != {act_rev}"
            )
            gw_allow = set((gw_rb.get("tools") or {}).get("allow") or [])
            gw_grants = set((gw_rb.get("pantheon_tool_grants") or {}).keys())
            assert gw_grants == expected_grants, f"{label}: gw grants={gw_grants}"
            assert expected_grants <= gw_allow, f"{label}: gw allow missing {expected_grants - gw_allow}"
            assert not (forbidden_tools & gw_allow), f"{label}: gw allow leaked {forbidden_tools & gw_allow}"

            snap = stack["cap_owner"].get_for_persona(pid, "daily_cycle").model_dump(mode="json")
            meta = snap.get("metadata") if isinstance(snap.get("metadata"), dict) else {}
            assert meta.get("profile_revision") == act_rev, (
                f"{label}: snap rev={meta.get('profile_revision')} != {act_rev}"
            )
            snap_eff = set(snap.get("effective_tools") or [])
            snap_grants = set((meta.get("granted_tools") or {}).keys())
            snap_pins = set((meta.get("tool_pins") or {}).keys())
            assert snap_grants == expected_grants, f"{label}: snap grants={snap_grants}"
            assert expected_grants <= snap_eff, f"{label}: snap eff missing {expected_grants - snap_eff}"
            assert not (forbidden_tools & snap_eff), f"{label}: snap eff leaked {forbidden_tools & snap_eff}"
            assert not (forbidden_tools & snap_pins), f"{label}: snap pins leaked {forbidden_tools & snap_pins}"
            return st

        return {
            "stack": stack,
            "pid": pid,
            "mut_hdr": mut_hdr,
            "read_hdr": read_hdr,
            "now_box": now_box,
            "submit_tcr": _submit_tcr,
            "decide": _decide,
            "revoke_live": _revoke_live,
            "assert_three_planes": _assert_three_planes,
        }

    # Subcase A: Codex exact repro — stale propose_new_tool cannot auto-apply via pure resend, retry-pending, or reconcile.
    ctx_a = _new_ctx("stale_propose")
    st_r1 = ctx_a["stack"]["profile_owner"].get_profile_state(persona_id=ctx_a["pid"], tenant_id="tenant-alpha")
    r1_a = str(st_r1["active_revision"])
    wk_stale_payload = {
        "receipts": [
            _make_p3a_receipt(
                persona_id=ctx_a["pid"],
                tenant_id="tenant-alpha",
                source_event_id="ev-r13-stale-1",
                attempt_id="att-r13-stale-1",
                work_ref="wk-stale",
                tool_id="persona_memory_recall",
                tool_version="1.0.0",
                outcome="ok",
                profile_revision=r1_a,
            )
        ]
    }
    ing_a1 = ctx_a["stack"]["persona_client"].post(
        f"/api/personas/{ctx_a['pid']}/tool-measurements/receipts",
        headers={**ctx_a["mut_hdr"], "Idempotency-Key": "r13-a-ing-1"},
        json=wk_stale_payload,
    )
    assert ing_a1.status_code == 201, ing_a1.text
    assert ing_a1.json()["added"] == 1

    req_pa, dec_pa = ctx_a["submit_tcr"]("pricing_run_analytics", "r13-a-pa")
    rec_pa = ctx_a["stack"]["persona_client"].post(
        f"/api/personas/{ctx_a['pid']}/tool-lifecycle/recommendations",
        headers={**ctx_a["mut_hdr"], "Idempotency-Key": "r13-a-rec-pa"},
        json={
            "action": "propose_new_tool",
            "current_capability": "persona_memory_recall",
            "current_version": "1.0.0",
            "candidate_ref": "pricing_run_analytics@1.0.0",
            "scope": {"tenant_id": "tenant-alpha", "persona_id": ctx_a["pid"], "run_purpose": "daily_cycle"},
            "evidence_refs": ["work_ref:wk-stale"],
            "expected_effect": "Add pricing_run_analytics at r1",
            "expected_profile_revision": r1_a,
            "request_id": req_pa["request_id"],
            "governance_decision_id": dec_pa,
        },
    )
    assert rec_pa.status_code == 201, rec_pa.text
    rec_pa_id = rec_pa.json()["recommendation_id"]
    ctx_a["decide"](
        dec_pa,
        {
            "decision_kind": "tool_use_grant",
            "tenant_id": "tenant-alpha",
            "persona_id": ctx_a["pid"],
            "request_id": req_pa["request_id"],
            "request_version": str(req_pa["version"]),
            "content_digest": req_pa["content_digest"],
            "run_purpose": "daily_cycle",
            "granted_tools": ["pricing_run_analytics"],
            "tool_version": "1.0.0",
            "schema_digest": PRICING_ANALYTICS_SCHEMA_DIGEST,
            "server_id": PRICING_ANALYTICS_MCP_SERVER_ID,
            "data_classes": ["market_daily", "governed_research"],
            "read_write_behavior": "read_only",
        },
    )
    # Profile advances to r2 via market_data_get_snapshot grant.
    g_md_a = ctx_a["stack"]["grant_tool_e2e"](
        persona_id=ctx_a["pid"],
        tenant_id="tenant-alpha",
        tool_name="market_data_get_snapshot",
        tool_version="1.0.0",
        schema_digest=MARKET_DATA_SCHEMA_DIGEST,
        server_id=MARKET_DATA_MCP_SERVER_ID,
        idem_suffix="r13-a-md",
    )
    r2_a = g_md_a["revision_id"]
    assert r2_a != r1_a

    # Direct /execute with explicit r1 and omitted expected_profile_revision both fail closed 409.
    exec_exp_r1 = ctx_a["stack"]["persona_client"].post(
        f"/api/personas/{ctx_a['pid']}/tool-lifecycle/recommendations/{rec_pa_id}/execute",
        headers=ctx_a["mut_hdr"],
        json={"decision_id": dec_pa, "request_id": req_pa["request_id"], "expected_profile_revision": r1_a},
    )
    assert exec_exp_r1.status_code == 409, exec_exp_r1.text
    assert exec_exp_r1.json()["detail"]["reason"] == "stale_profile_revision"

    exec_omit = ctx_a["stack"]["persona_client"].post(
        f"/api/personas/{ctx_a['pid']}/tool-lifecycle/recommendations/{rec_pa_id}/execute",
        headers=ctx_a["mut_hdr"],
        json={"decision_id": dec_pa, "request_id": req_pa["request_id"]},
    )
    assert exec_omit.status_code == 409, exec_omit.text
    assert exec_omit.json()["detail"]["reason"] == "stale_profile_revision"

    # Pure receipt resend (added=0, deduplicated=1) must NOT activate r3.
    ing_a_resend = ctx_a["stack"]["persona_client"].post(
        f"/api/personas/{ctx_a['pid']}/tool-measurements/receipts",
        headers={**ctx_a["mut_hdr"], "Idempotency-Key": "r13-a-ing-resend"},
        json=wk_stale_payload,
    )
    assert ing_a_resend.status_code == 200, ing_a_resend.text
    assert ing_a_resend.json()["added"] == 0
    assert ing_a_resend.json()["deduplicated"] == 1
    ctx_a["assert_three_planes"](
        "stale_propose:after_resend",
        expected_grants={"market_data_get_snapshot"},
        forbidden_tools={"pricing_run_analytics"},
        expected_rev=r2_a,
    )
    rec_pa_after_resend = ctx_a["stack"]["persona_client"].get(
        f"/api/personas/{ctx_a['pid']}/tool-lifecycle/recommendations/{rec_pa_id}",
        headers=ctx_a["read_hdr"],
    ).json()
    assert rec_pa_after_resend["status"] == "pending_governance_decision"
    assert rec_pa_after_resend["grant_mutated"] is False

    # retry-pending also leaves r2 untouched.
    rp_a = ctx_a["stack"]["persona_client"].post(
        f"/api/personas/{ctx_a['pid']}/tool-capability-requests/retry-pending",
        headers=ctx_a["mut_hdr"],
    )
    assert rp_a.status_code == 200, rp_a.text
    ctx_a["assert_three_planes"](
        "stale_propose:after_retry_pending",
        expected_grants={"market_data_get_snapshot"},
        forbidden_tools={"pricing_run_analytics"},
        expected_rev=r2_a,
    )

    # Explicit reconcile reports stale_profile_revision with reconfirm repair_action.
    reconc_a = ctx_a["stack"]["persona_client"].post(
        f"/api/personas/{ctx_a['pid']}/tool-lifecycle/recommendations/reconcile",
        headers=ctx_a["mut_hdr"],
        json={},
    )
    assert reconc_a.status_code == 200, reconc_a.text
    res_pa = next(row for row in reconc_a.json()["results"] if row["recommendation_id"] == rec_pa_id)
    assert res_pa["outcome"] == "stale_profile_revision"
    assert res_pa["reason"] == "stale_profile_revision"
    assert res_pa["grant_mutated"] is False
    assert res_pa["expected_profile_revision"] == r1_a
    assert res_pa["current_active_revision"] == r2_a
    assert res_pa["repair_action"] == "reread_current_profile_and_reconfirm"
    ctx_a["assert_three_planes"](
        "stale_propose:after_reconcile",
        expected_grants={"market_data_get_snapshot"},
        forbidden_tools={"pricing_run_analytics"},
        expected_rev=r2_a,
    )

    # Explicit reconfirmation at r2 succeeds and activates r3 with both grants.
    exec_reconfirm = ctx_a["stack"]["persona_client"].post(
        f"/api/personas/{ctx_a['pid']}/tool-lifecycle/recommendations/{rec_pa_id}/execute",
        headers=ctx_a["mut_hdr"],
        json={
            "decision_id": dec_pa,
            "request_id": req_pa["request_id"],
            "expected_profile_revision": r2_a,
            "sync_now": True,
        },
    )
    assert exec_reconfirm.status_code == 200, exec_reconfirm.text
    assert exec_reconfirm.json()["status"] == "executed"
    assert exec_reconfirm.json()["facts"]["runtime_readback_verified"]["gateway_verified"] is True
    st_a_final = ctx_a["assert_three_planes"](
        "stale_propose:after_reconfirm",
        expected_grants={"market_data_get_snapshot", "pricing_run_analytics"},
        forbidden_tools=set(),
    )
    assert st_a_final["active_revision"] != r2_a

    # Subcase B: Stale replace first apply is blocked across resend, retry-pending, reconcile, and implicit execute.
    ctx_b = _new_ctx("stale_replace")
    g_md_b = ctx_b["stack"]["grant_tool_e2e"](
        persona_id=ctx_b["pid"],
        tenant_id="tenant-alpha",
        tool_name="market_data_get_snapshot",
        tool_version="1.0.0",
        schema_digest=MARKET_DATA_SCHEMA_DIGEST,
        server_id=MARKET_DATA_MCP_SERVER_ID,
        idem_suffix="r13-b-md",
    )
    r2_b = g_md_b["revision_id"]
    rep_rcpt_payload = {
        "receipts": [
            _make_p3a_receipt(
                persona_id=ctx_b["pid"],
                tenant_id="tenant-alpha",
                source_event_id=f"ev-r13-b-fail-{idx}",
                attempt_id=f"att-r13-b-fail-{idx}",
                work_ref=f"wk-r13-b-fail-{idx}",
                tool_id="market_data_get_snapshot",
                tool_version="1.0.0",
                outcome="unavailable",
                reason="upstream_timeout",
                status_code=504,
                profile_revision=r2_b,
            )
            for idx in (1, 2)
        ]
    }
    assert ctx_b["stack"]["persona_client"].post(
        f"/api/personas/{ctx_b['pid']}/tool-measurements/receipts",
        headers={**ctx_b["mut_hdr"], "Idempotency-Key": "r13-b-fail-ing"},
        json=rep_rcpt_payload,
    ).status_code == 201

    req_rep, dec_rep = ctx_b["submit_tcr"]("pricing_run_analytics", "r13-b-rep", dcs=["market_daily", "governed_research"])
    ctx_b["decide"](
        dec_rep,
        {
            "decision_kind": "tool_replace",
            "tenant_id": "tenant-alpha",
            "persona_id": ctx_b["pid"],
            "request_id": req_rep["request_id"],
            "request_version": str(req_rep["version"]),
            "content_digest": req_rep["content_digest"],
            "run_purpose": "daily_cycle",
            "granted_tools": ["pricing_run_analytics"],
            "tool_version": "1.0.0",
            "schema_digest": PRICING_ANALYTICS_SCHEMA_DIGEST,
            "server_id": PRICING_ANALYTICS_MCP_SERVER_ID,
            "data_classes": ["market_daily", "governed_research"],
            "read_write_behavior": "read_only",
            "replaces_tool": "market_data_get_snapshot",
            "replaces_version": "1.0.0",
            "replaces_decision_id": g_md_b["decision_id"],
        },
    )
    rec_rep = ctx_b["stack"]["persona_client"].post(
        f"/api/personas/{ctx_b['pid']}/tool-lifecycle/recommendations",
        headers={**ctx_b["mut_hdr"], "Idempotency-Key": "r13-b-rec-rep"},
        json={
            "action": "replace",
            "current_capability": "market_data_get_snapshot",
            "current_version": "1.0.0",
            "candidate_ref": "pricing_run_analytics@1.0.0",
            "scope": {"tenant_id": "tenant-alpha", "persona_id": ctx_b["pid"], "run_purpose": "daily_cycle"},
            "evidence_refs": ["work_ref:wk-r13-b-fail-1", "work_ref:wk-r13-b-fail-2"],
            "expected_effect": "Replace market_data_get_snapshot at r2",
            "expected_profile_revision": r2_b,
            "request_id": req_rep["request_id"],
            "governance_decision_id": dec_rep,
        },
    )
    assert rec_rep.status_code == 201, rec_rep.text
    rec_rep_id = rec_rep.json()["recommendation_id"]
    good_canary = run_replacement_canary_comparison(
        persona_id=ctx_b["pid"],
        tenant_id="tenant-alpha",
        capability_snapshot={
            "effective_tools": ["market_data_get_snapshot", "pricing_run_analytics", "persona_memory_recall"],
            "tool_pins": {
                "market_data_get_snapshot": {"tool_version": "1.0.0"},
                "pricing_run_analytics": {"tool_version": "1.0.0"},
            },
            "profile_revision": r2_b,
        },
        current_pin={
            "tool_id": "market_data_get_snapshot",
            "tool_version": "1.0.0",
            "schema_digest": MARKET_DATA_SCHEMA_DIGEST,
            "server_id": MARKET_DATA_MCP_SERVER_ID,
            "data_classes": ["market_daily"],
            "read_write_behavior": "read_only",
            "egress_endpoints": ["internal://source-api"],
        },
        candidate_pin={
            "tool_id": "pricing_run_analytics",
            "tool_version": "1.0.0",
            "schema_digest": PRICING_ANALYTICS_SCHEMA_DIGEST,
            "server_id": PRICING_ANALYTICS_MCP_SERVER_ID,
            "data_classes": ["market_daily"],
            "read_write_behavior": "read_only",
            "egress_endpoints": ["internal://source-api"],
        },
        frozen_input={"symbols": ["2330.TW"], "as_of": "2026-12-01T08:00:00Z"},
        invoke_current=lambda _t, _i: {
            "outcome_category": "success",
            "receipt_ref": "rcpt-r13-cur-ok",
            "replay_digest": "sha256:r13-cur",
            "cost": {"amount": 0.05, "currency": "USD", "billing_kind": "owner_metered", "source": "source_owner"},
        },
        invoke_candidate=lambda _t, _i: {
            "outcome_category": "success",
            "receipt_ref": "rcpt-r13-cand-ok",
            "replay_digest": "sha256:r13-cand",
            "cost": {"amount": 0.02, "currency": "USD", "billing_kind": "owner_metered", "source": "research_owner"},
        },
        repeats=3,
    )
    assert ctx_b["stack"]["persona_client"].post(
        f"/api/personas/{ctx_b['pid']}/tool-lifecycle/recommendations/{rec_rep_id}/canary",
        headers=ctx_b["mut_hdr"],
        json={"canary_result": good_canary},
    ).status_code == 200

    # Advance profile to r3 with research_run_backtest grant.
    g_bt_b = ctx_b["stack"]["grant_tool_e2e"](
        persona_id=ctx_b["pid"],
        tenant_id="tenant-alpha",
        tool_name="research_run_backtest",
        tool_version="1.0.0",
        schema_digest=RESEARCH_BACKTEST_SCHEMA_DIGEST,
        server_id="research-worker-gateway",
        idem_suffix="r13-b-bt",
    )
    r3_b = g_bt_b["revision_id"]
    assert r3_b != r2_b

    # Resend, retry-pending, reconcile, and /execute with r2 or omitted revision all stay at r3.
    r_b_resend = ctx_b["stack"]["persona_client"].post(
        f"/api/personas/{ctx_b['pid']}/tool-measurements/receipts",
        headers={**ctx_b["mut_hdr"], "Idempotency-Key": "r13-b-fail-resend"},
        json=rep_rcpt_payload,
    )
    assert r_b_resend.status_code == 200 and r_b_resend.json()["deduplicated"] == 2
    assert ctx_b["stack"]["persona_client"].post(
        f"/api/personas/{ctx_b['pid']}/tool-capability-requests/retry-pending",
        headers=ctx_b["mut_hdr"],
    ).status_code == 200
    reconc_b = ctx_b["stack"]["persona_client"].post(
        f"/api/personas/{ctx_b['pid']}/tool-lifecycle/recommendations/reconcile",
        headers=ctx_b["mut_hdr"],
        json={},
    )
    assert reconc_b.status_code == 200, reconc_b.text
    res_rep = next(row for row in reconc_b.json()["results"] if row["recommendation_id"] == rec_rep_id)
    assert res_rep["outcome"] == "stale_profile_revision"
    assert res_rep["grant_mutated"] is False
    assert res_rep["expected_profile_revision"] == r2_b
    assert res_rep["current_active_revision"] == r3_b
    for payload in (
        {"decision_id": dec_rep, "request_id": req_rep["request_id"], "expected_profile_revision": r2_b},
        {"decision_id": dec_rep, "request_id": req_rep["request_id"]},
    ):
        ex_b_stale = ctx_b["stack"]["persona_client"].post(
            f"/api/personas/{ctx_b['pid']}/tool-lifecycle/recommendations/{rec_rep_id}/execute",
            headers=ctx_b["mut_hdr"],
            json=payload,
        )
        assert ex_b_stale.status_code == 409, ex_b_stale.text
        assert ex_b_stale.json()["detail"]["reason"] == "stale_profile_revision"
    ctx_b["assert_three_planes"](
        "stale_replace:blocked",
        expected_grants={"market_data_get_snapshot", "research_run_backtest"},
        forbidden_tools={"pricing_run_analytics"},
        expected_rev=r3_b,
    )

    # Explicit reconfirmation at r3 executes replace cleanly.
    ex_b_ok = ctx_b["stack"]["persona_client"].post(
        f"/api/personas/{ctx_b['pid']}/tool-lifecycle/recommendations/{rec_rep_id}/execute",
        headers=ctx_b["mut_hdr"],
        json={
            "decision_id": dec_rep,
            "request_id": req_rep["request_id"],
            "expected_profile_revision": r3_b,
            "sync_now": True,
        },
    )
    assert ex_b_ok.status_code == 200, ex_b_ok.text
    assert ex_b_ok.json()["status"] == "replaced"
    ctx_b["assert_three_planes"](
        "stale_replace:after_reconfirm",
        expected_grants={"pricing_run_analytics", "research_run_backtest"},
        forbidden_tools={"market_data_get_snapshot"},
    )

    # Subcase C: Safe retry of an already-submitted revision (applied_pending_sync after Gateway 503) is preserved.
    ctx_c = _new_ctx("safe_retry_submitted")
    r1_c = str(
        ctx_c["stack"]["profile_owner"].get_profile_state(persona_id=ctx_c["pid"], tenant_id="tenant-alpha")[
            "active_revision"
        ]
    )
    wk_c_payload = {
        "receipts": [
            _make_p3a_receipt(
                persona_id=ctx_c["pid"],
                tenant_id="tenant-alpha",
                source_event_id="ev-r13-c-1",
                attempt_id="att-r13-c-1",
                work_ref="wk-r13-c-1",
                tool_id="persona_memory_recall",
                tool_version="1.0.0",
                outcome="ok",
                profile_revision=r1_c,
            )
        ]
    }
    assert ctx_c["stack"]["persona_client"].post(
        f"/api/personas/{ctx_c['pid']}/tool-measurements/receipts",
        headers={**ctx_c["mut_hdr"], "Idempotency-Key": "r13-c-ing"},
        json=wk_c_payload,
    ).status_code == 201
    req_c, dec_c = ctx_c["submit_tcr"]("pricing_run_analytics", "r13-c-pa")
    rec_c = ctx_c["stack"]["persona_client"].post(
        f"/api/personas/{ctx_c['pid']}/tool-lifecycle/recommendations",
        headers={**ctx_c["mut_hdr"], "Idempotency-Key": "r13-c-rec"},
        json={
            "action": "propose_new_tool",
            "current_capability": "persona_memory_recall",
            "current_version": "1.0.0",
            "candidate_ref": "pricing_run_analytics@1.0.0",
            "scope": {"tenant_id": "tenant-alpha", "persona_id": ctx_c["pid"], "run_purpose": "daily_cycle"},
            "evidence_refs": ["work_ref:wk-r13-c-1"],
            "expected_effect": "Apply pending sync retry test",
            "expected_profile_revision": r1_c,
            "request_id": req_c["request_id"],
            "governance_decision_id": dec_c,
        },
    ).json()
    rec_c_id = rec_c["recommendation_id"]
    ctx_c["decide"](
        dec_c,
        {
            "decision_kind": "tool_use_grant",
            "tenant_id": "tenant-alpha",
            "persona_id": ctx_c["pid"],
            "request_id": req_c["request_id"],
            "request_version": str(req_c["version"]),
            "content_digest": req_c["content_digest"],
            "run_purpose": "daily_cycle",
            "granted_tools": ["pricing_run_analytics"],
            "tool_version": "1.0.0",
            "schema_digest": PRICING_ANALYTICS_SCHEMA_DIGEST,
            "server_id": PRICING_ANALYTICS_MCP_SERVER_ID,
            "data_classes": ["market_daily", "governed_research"],
            "read_write_behavior": "read_only",
        },
    )
    orig_sync_c = ctx_c["stack"]["profile_owner"]._gateway_syncer
    fail_c = {"once": True}

    def _flaky_c(*args: Any, **kwargs: Any) -> dict[str, Any]:
        if fail_c["once"]:
            fail_c["once"] = False
            raise RuntimeError("transient_gateway_503")
        return orig_sync_c(*args, **kwargs)

    ctx_c["stack"]["profile_owner"]._gateway_syncer = _flaky_c
    ex_c1 = ctx_c["stack"]["persona_client"].post(
        f"/api/personas/{ctx_c['pid']}/tool-lifecycle/recommendations/{rec_c_id}/execute",
        headers=ctx_c["mut_hdr"],
        json={"decision_id": dec_c, "request_id": req_c["request_id"], "sync_now": True},
    )
    assert ex_c1.status_code == 503, ex_c1.text
    rec_c_mid = ctx_c["stack"]["persona_client"].get(
        f"/api/personas/{ctx_c['pid']}/tool-lifecycle/recommendations/{rec_c_id}",
        headers=ctx_c["read_hdr"],
    ).json()
    assert rec_c_mid["status"] == "applied_pending_sync"
    r2_c_pending = rec_c_mid["facts"]["profile_revision_submitted"]["applied_revision_id"]
    rev_count_c = len(
        ctx_c["stack"]["profile_owner"].get_profile_state(persona_id=ctx_c["pid"], tenant_id="tenant-alpha")[
            "revisions"
        ]
    )
    # Pure resend retries the already-submitted revision cleanly with zero duplicate revisions.
    r_c_resend = ctx_c["stack"]["persona_client"].post(
        f"/api/personas/{ctx_c['pid']}/tool-measurements/receipts",
        headers={**ctx_c["mut_hdr"], "Idempotency-Key": "r13-c-ing-resend"},
        json=wk_c_payload,
    )
    assert r_c_resend.status_code == 200 and r_c_resend.json()["deduplicated"] == 1
    st_c_final = ctx_c["assert_three_planes"](
        "safe_retry_submitted:after_resend",
        expected_grants={"pricing_run_analytics"},
        forbidden_tools=set(),
        expected_rev=r2_c_pending,
    )
    assert len(st_c_final["revisions"]) == rev_count_c
    rec_c_final = ctx_c["stack"]["persona_client"].get(
        f"/api/personas/{ctx_c['pid']}/tool-lifecycle/recommendations/{rec_c_id}",
        headers=ctx_c["read_hdr"],
    ).json()
    assert rec_c_final["status"] == "executed"
    assert rec_c_final["facts"]["runtime_readback_verified"]["gateway_verified"] is True

    # Subcase D: Revocation still executes automatically even after profile_revision advances.
    ctx_d = _new_ctx("revoke_after_advance")
    g_md_d = ctx_d["stack"]["grant_tool_e2e"](
        persona_id=ctx_d["pid"],
        tenant_id="tenant-alpha",
        tool_name="market_data_get_snapshot",
        tool_version="1.0.0",
        schema_digest=MARKET_DATA_SCHEMA_DIGEST,
        server_id=MARKET_DATA_MCP_SERVER_ID,
        idem_suffix="r13-d-md",
    )
    r2_d = g_md_d["revision_id"]
    ref_d_payload = {
        "receipts": [
            _make_p3a_receipt(
                persona_id=ctx_d["pid"],
                tenant_id="tenant-alpha",
                source_event_id=f"ev-r13-d-ref-{idx}",
                attempt_id=f"att-r13-d-ref-{idx}",
                work_ref=f"wk-r13-d-ref-{idx}",
                tool_id="market_data_get_snapshot",
                tool_version="1.0.0",
                outcome="refused",
                reason="denied",
                status_code=403,
                profile_revision=r2_d,
            )
            for idx in (1, 2)
        ]
    }
    assert ctx_d["stack"]["persona_client"].post(
        f"/api/personas/{ctx_d['pid']}/tool-measurements/receipts",
        headers={**ctx_d["mut_hdr"], "Idempotency-Key": "r13-d-ref-ing"},
        json=ref_d_payload,
    ).status_code == 201
    recs_d = ctx_d["stack"]["persona_client"].get(
        f"/api/personas/{ctx_d['pid']}/tool-lifecycle/recommendations",
        headers=ctx_d["read_hdr"],
    ).json()["items"]
    rev_recs_d = [r for r in recs_d if r["action"] == "revoke" and r["current_capability"] == "market_data_get_snapshot"]
    assert len(rev_recs_d) == 1
    assert rev_recs_d[0]["expected_profile_revision"] == r2_d
    assert rev_recs_d[0]["status"] == "submitted"

    # Advance profile to r3 with pricing_run_analytics, then revoke market_data_get_snapshot in Governance.
    g_pa_d = ctx_d["stack"]["grant_tool_e2e"](
        persona_id=ctx_d["pid"],
        tenant_id="tenant-alpha",
        tool_name="pricing_run_analytics",
        tool_version="1.0.0",
        schema_digest=PRICING_ANALYTICS_SCHEMA_DIGEST,
        server_id=PRICING_ANALYTICS_MCP_SERVER_ID,
        idem_suffix="r13-d-pa",
    )
    r3_d = g_pa_d["revision_id"]
    assert r3_d != r2_d
    ctx_d["revoke_live"](g_md_d["decision_id"], "r13-d-rev-md")

    # Pure receipt resend triggers revocation cleanly on r3 -> r4, preserving pricing_run_analytics.
    r_d_resend = ctx_d["stack"]["persona_client"].post(
        f"/api/personas/{ctx_d['pid']}/tool-measurements/receipts",
        headers={**ctx_d["mut_hdr"], "Idempotency-Key": "r13-d-ref-resend"},
        json=ref_d_payload,
    )
    assert r_d_resend.status_code == 200 and r_d_resend.json()["deduplicated"] == 2
    st_d_final = ctx_d["assert_three_planes"](
        "revoke_after_advance:after_resend",
        expected_grants={"pricing_run_analytics"},
        forbidden_tools={"market_data_get_snapshot"},
    )
    assert st_d_final["active_revision"] != r3_d
    rev_rec_d_after = ctx_d["stack"]["persona_client"].get(
        f"/api/personas/{ctx_d['pid']}/tool-lifecycle/recommendations/{rev_recs_d[0]['recommendation_id']}",
        headers=ctx_d["read_hdr"],
    ).json()
    assert rev_rec_d_after["status"] == "revoked"
    assert rev_rec_d_after["grant_mutated"] is True


def test_p03_round13_retry_pending_single_producer_evaluation_matches_cap_and_control(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #9114 round-13 Finding ②: single retry-pending/reconcile trigger runs producer once even with actionable recs."""

    def _run_backlog(sub_name: str, *, include_refused: bool) -> dict[str, Any]:
        sub_dir = tmp_path / sub_name
        sub_dir.mkdir(parents=True, exist_ok=True)
        stack = _build_stack(sub_dir, monkeypatch, clock=[_t0()])
        pid = f"persona-p03-r13-eval-{sub_name.replace('_', '-')}"
        stack["seed_persona"](pid, "tenant-alpha")
        admin_tok = _mint_jwt(sub="persona-admin-r13e", roles=["persona.admin"], tenant_id="tenant-alpha")
        reader_tok = _mint_jwt(sub="auditor-r13e", roles=["viewer"], tenant_id="tenant-alpha")
        mut_hdr = {"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha"}
        read_hdr = {"Authorization": f"Bearer {reader_tok}", "X-Tenant-Id": "tenant-alpha"}

        g_md = stack["grant_tool_e2e"](
            persona_id=pid,
            tenant_id="tenant-alpha",
            tool_name="market_data_get_snapshot",
            tool_version="1.0.0",
            schema_digest=MARKET_DATA_SCHEMA_DIGEST,
            server_id=MARKET_DATA_MCP_SERVER_ID,
            idem_suffix=f"r13e-md-{sub_name}",
        )
        base_rev = g_md["revision_id"]

        receipts: list[dict[str, Any]] = []
        if include_refused:
            for idx in (1, 2):
                receipts.append(
                    _make_p3a_receipt(
                        persona_id=pid,
                        tenant_id="tenant-alpha",
                        source_event_id=f"ev-{sub_name}-ref-{idx}",
                        attempt_id=f"att-{sub_name}-ref-{idx}",
                        work_ref=f"wk-{sub_name}-ref-{idx}",
                        tool_id="market_data_get_snapshot",
                        tool_version="1.0.0",
                        outcome="refused",
                        reason="denied",
                        status_code=403,
                        profile_revision=base_rev,
                    )
                )
            ok_versions = [f"0.{v}.0" for v in range(1, 20)]
        else:
            ok_versions = [f"0.{v}.0" for v in range(1, 21)]
        for ver in ok_versions:
            for idx in (1, 2):
                receipts.append(
                    _make_p3a_receipt(
                        persona_id=pid,
                        tenant_id="tenant-alpha",
                        source_event_id=f"ev-{sub_name}-{ver}-{idx}",
                        attempt_id=f"att-{sub_name}-{ver}-{idx}",
                        work_ref=f"wk-{sub_name}-{ver}-{idx}",
                        tool_id="market_data_get_snapshot",
                        tool_version=ver,
                        outcome="ok",
                        profile_revision=base_rev,
                    )
                )
        assert len(receipts) == 40

        monkeypatch.setenv("PANTHEON_TOOL_LIFECYCLE_APPLY_ENABLED", "false")
        ing = stack["persona_client"].post(
            f"/api/personas/{pid}/tool-measurements/receipts",
            headers={**mut_hdr, "Idempotency-Key": f"r13e-ing-{sub_name}"},
            json={"receipts": receipts},
        )
        assert ing.status_code == 201, ing.text
        assert ing.json()["added"] == 40
        assert (
            len(
                stack["persona_client"].get(
                    f"/api/personas/{pid}/tool-lifecycle/recommendations", headers=read_hdr
                ).json()["items"]
            )
            == 0
        )

        monkeypatch.setenv("PANTHEON_TOOL_LIFECYCLE_APPLY_ENABLED", "true")
        calls: list[int] = []
        orig_produce = stack["lifecycle_owner"].produce_recommendations_from_measurements

        def _spy_produce(*args: Any, **kwargs: Any) -> dict[str, Any]:
            res = orig_produce(*args, **kwargs)
            calls.append(int(res["produced_count"]))
            return res

        monkeypatch.setattr(stack["lifecycle_owner"], "produce_recommendations_from_measurements", _spy_produce)
        return {
            "stack": stack,
            "pid": pid,
            "mut_hdr": mut_hdr,
            "read_hdr": read_hdr,
            "calls": calls,
        }

    # Subcase A: Actionable backlog (1.0.0 refused x2 + 0.1.0..0.19.0 ok x2) via retry-pending runs ONE eval ([10]).
    ctx_a = _run_backlog("actionable_retry_pending", include_refused=True)
    rp_a1 = ctx_a["stack"]["persona_client"].post(
        f"/api/personas/{ctx_a['pid']}/tool-capability-requests/retry-pending",
        headers=ctx_a["mut_hdr"],
    )
    assert rp_a1.status_code == 200, rp_a1.text
    assert ctx_a["calls"] == [10], ctx_a["calls"]
    recs_a1 = ctx_a["stack"]["persona_client"].get(
        f"/api/personas/{ctx_a['pid']}/tool-lifecycle/recommendations", headers=ctx_a["read_hdr"]
    ).json()["items"]
    assert len(recs_a1) == 10
    rev_a1 = [r for r in recs_a1 if r["action"] == "revoke" and r["current_version"] == "1.0.0"]
    assert len(rev_a1) == 1 and rev_a1[0]["status"] == "submitted" and rev_a1[0]["grant_mutated"] is False
    # Zero self-grant/self-revoke: market_data_get_snapshot stays active.
    assert "market_data_get_snapshot" in ctx_a["stack"]["profile_owner"].get_profile_state(
        persona_id=ctx_a["pid"], tenant_id="tenant-alpha"
    )["active_grants"]

    rp_a2 = ctx_a["stack"]["persona_client"].post(
        f"/api/personas/{ctx_a['pid']}/tool-capability-requests/retry-pending",
        headers=ctx_a["mut_hdr"],
    )
    assert rp_a2.status_code == 200, rp_a2.text
    assert ctx_a["calls"] == [10, 10], ctx_a["calls"]
    assert len(
        ctx_a["stack"]["persona_client"].get(
            f"/api/personas/{ctx_a['pid']}/tool-lifecycle/recommendations", headers=ctx_a["read_hdr"]
        ).json()["items"]
    ) == 20

    rp_a3 = ctx_a["stack"]["persona_client"].post(
        f"/api/personas/{ctx_a['pid']}/tool-capability-requests/retry-pending",
        headers=ctx_a["mut_hdr"],
    )
    assert rp_a3.status_code == 200, rp_a3.text
    assert ctx_a["calls"] == [10, 10, 0], ctx_a["calls"]
    assert len(
        ctx_a["stack"]["persona_client"].get(
            f"/api/personas/{ctx_a['pid']}/tool-lifecycle/recommendations", headers=ctx_a["read_hdr"]
        ).json()["items"]
    ) == 20

    # Subcase B: All-ok control matches single-round [10] behavior.
    ctx_b = _run_backlog("all_ok_control", include_refused=False)
    rp_b1 = ctx_b["stack"]["persona_client"].post(
        f"/api/personas/{ctx_b['pid']}/tool-capability-requests/retry-pending",
        headers=ctx_b["mut_hdr"],
    )
    assert rp_b1.status_code == 200, rp_b1.text
    assert ctx_b["calls"] == [10], ctx_b["calls"]
    assert len(
        ctx_b["stack"]["persona_client"].get(
            f"/api/personas/{ctx_b['pid']}/tool-lifecycle/recommendations", headers=ctx_b["read_hdr"]
        ).json()["items"]
    ) == 10

    # Subcase C: Direct POST /recommendations/reconcile {} with actionable backlog also runs ONE eval ([10]).
    ctx_c = _run_backlog("actionable_direct_reconcile", include_refused=True)
    rec_c1 = ctx_c["stack"]["persona_client"].post(
        f"/api/personas/{ctx_c['pid']}/tool-lifecycle/recommendations/reconcile",
        headers=ctx_c["mut_hdr"],
        json={},
    )
    assert rec_c1.status_code == 200, rec_c1.text
    assert ctx_c["calls"] == [10], ctx_c["calls"]
    assert len(
        ctx_c["stack"]["persona_client"].get(
            f"/api/personas/{ctx_c['pid']}/tool-lifecycle/recommendations", headers=ctx_c["read_hdr"]
        ).json()["items"]
    ) == 10


def test_p03_round14_lost_response_recovery_and_offline_gov_pending_expiry_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #9114 round-14: lost-response Gateway recovery and offline-Governance pending expiry cleanup."""
    from integrations.openclaw.persona_agent_sync import readback_agent_tool_profile
    from services.governance.approval_authority import ApprovalUnavailable

    def _new_ctx(sub_name: str) -> dict[str, Any]:
        sub_dir = tmp_path / sub_name
        sub_dir.mkdir(parents=True, exist_ok=True)
        now_box = [_t0()]
        stack = _build_stack(sub_dir, monkeypatch, clock=now_box)
        pid = f"persona-p03-r14-{sub_name.replace('_', '-')}"
        stack["seed_persona"](pid, "tenant-alpha")
        admin_tok = _mint_jwt(sub="persona-admin-r14", roles=["persona.admin"], tenant_id="tenant-alpha")
        approver_tok = _mint_jwt(
            sub="gov-approver-r14",
            roles=["risk_owner", "governance_committee"],
            tenant_id="tenant-alpha",
        )
        reader_tok = _mint_jwt(sub="auditor-r14", roles=["viewer"], tenant_id="tenant-alpha")
        mut_hdr = {"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha"}
        read_hdr = {"Authorization": f"Bearer {reader_tok}", "X-Tenant-Id": "tenant-alpha"}

        r1 = str(
            stack["profile_owner"].get_profile_state(persona_id=pid, tenant_id="tenant-alpha")["active_revision"]
        )
        req_resp = stack["persona_client"].post(
            f"/api/personas/{pid}/tool-capability-requests",
            headers={**mut_hdr, "Idempotency-Key": f"r14-tcr-{sub_name}"},
            json=stack["make_tcr_body"](
                persona_id=pid,
                tenant_id="tenant-alpha",
                tool_name="pricing_run_analytics",
                tool_version="1.0.0",
                dcs=["market_daily", "governed_research"],
                idem_suffix=f"r14-{sub_name}",
            ),
        )
        assert req_resp.status_code in (200, 201), req_resp.text
        req_obj = req_resp.json()
        dec_id = str(req_obj["governance_decision_id"])
        dec_ver = stack["gov_store"].get(dec_id).version
        dec_r = stack["gov_client"].post(
            f"/api/governance/approvals/{dec_id}/decide",
            headers={"Authorization": f"Bearer {approver_tok}", "Idempotency-Key": f"r14-dec-{sub_name}"},
            json={
                "expected_version": dec_ver,
                "actor_id": "gov-approver-r14",
                "actor_role": "risk_owner",
                "outcome": "approved",
                "rationale": f"round-14 {sub_name}",
                "expires_at": (now_box[0] + timedelta(hours=24)).isoformat().replace("+00:00", "Z"),
                "grant_scope": {
                    "decision_kind": "tool_use_grant",
                    "tenant_id": "tenant-alpha",
                    "persona_id": pid,
                    "request_id": req_obj["request_id"],
                    "request_version": str(req_obj["version"]),
                    "content_digest": req_obj["content_digest"],
                    "run_purpose": "daily_cycle",
                    "granted_tools": ["pricing_run_analytics"],
                    "tool_version": "1.0.0",
                    "schema_digest": PRICING_ANALYTICS_SCHEMA_DIGEST,
                    "server_id": PRICING_ANALYTICS_MCP_SERVER_ID,
                    "data_classes": ["market_daily", "governed_research"],
                    "read_write_behavior": "read_only",
                },
            },
        )
        assert dec_r.status_code == 200, dec_r.text

        receipt_payload = {
            "receipts": [
                _make_p3a_receipt(
                    persona_id=pid,
                    tenant_id="tenant-alpha",
                    source_event_id=f"ev-r14-{sub_name}-1",
                    attempt_id=f"att-r14-{sub_name}-1",
                    work_ref=f"wk-r14-{sub_name}-1",
                    tool_id="persona_memory_recall",
                    tool_version="1.0.0",
                    outcome="ok",
                    profile_revision=r1,
                )
            ]
        }
        # Seed receipt with lifecycle apply temporarily disabled so recommendation cites valid evidence.
        monkeypatch.setenv("PANTHEON_TOOL_LIFECYCLE_APPLY_ENABLED", "false")
        ing_seed = stack["persona_client"].post(
            f"/api/personas/{pid}/tool-measurements/receipts",
            headers={**mut_hdr, "Idempotency-Key": f"r14-seed-{sub_name}"},
            json=receipt_payload,
        )
        assert ing_seed.status_code == 201, ing_seed.text
        monkeypatch.setenv("PANTHEON_TOOL_LIFECYCLE_APPLY_ENABLED", "true")
        rec_resp = stack["persona_client"].post(
            f"/api/personas/{pid}/tool-lifecycle/recommendations",
            headers={**mut_hdr, "Idempotency-Key": f"r14-rec-{sub_name}-ok"},
            json={
                "action": "propose_new_tool",
                "current_capability": "persona_memory_recall",
                "current_version": "1.0.0",
                "candidate_ref": "pricing_run_analytics@1.0.0",
                "scope": {"tenant_id": "tenant-alpha", "persona_id": pid, "run_purpose": "daily_cycle"},
                "evidence_refs": [f"work_ref:wk-r14-{sub_name}-1"],
                "expected_effect": "Round 14 lost response & offline expiry",
                "expected_profile_revision": r1,
                "request_id": req_obj["request_id"],
                "governance_decision_id": dec_id,
            },
        )
        assert rec_resp.status_code == 201, rec_resp.text
        rec_id = rec_resp.json()["recommendation_id"]

        orig_syncer = stack["profile_owner"]._gateway_syncer
        orig_gov_reader = stack["profile_owner"]._governance_reader

        def _gov_offline(_dec_id: str) -> Any:
            raise ApprovalUnavailable("governance_offline_simulated")

        def _gw_read() -> dict[str, Any]:
            return readback_agent_tool_profile(_make_gateway_cli_runner(stack["agents_state"]), pid)

        def _assert_clean_r1(label: str) -> None:
            st = stack["profile_owner"].get_profile_state(persona_id=pid, tenant_id="tenant-alpha")
            assert st["active_revision"] == r1, f"{label}: active={st['active_revision']} != {r1}"
            assert st["pending_revision"] is None, f"{label}: pending={st['pending_revision']}"
            assert "pricing_run_analytics" not in (st.get("active_grants") or {}), label
            r1_row = next(r for r in st["revisions"] if r["revision_id"] == r1)
            assert r1_row["gateway_sync"]["verified"] is True, f"{label}: r1_gs={r1_row['gateway_sync']}"
            assert r1_row["gateway_sync"]["pending_retry"] is False, f"{label}: r1_gs={r1_row['gateway_sync']}"
            gw = _gw_read()
            assert gw.get("profile_revision") == r1, f"{label}: gw={gw.get('profile_revision')}"
            assert "pricing_run_analytics" not in set((gw.get("tools") or {}).get("allow") or []), label
            assert "pricing_run_analytics" not in set((gw.get("pantheon_tool_grants") or {}).keys()), label
            snap = stack["cap_owner"].get_for_persona(pid, "daily_cycle").model_dump(mode="json")
            assert "pricing_run_analytics" not in set(snap.get("effective_tools") or []), label
            assert "pricing_run_analytics" not in set(((snap.get("metadata") or {}).get("granted_tools") or {}).keys()), label

        def _setup_lost_response(*, fail_rollback: bool) -> str:
            # First receipt triggers apply -> r2, Gateway fails before write.
            def _fail_before_write(*_a: Any, **_kw: Any) -> dict[str, Any]:
                raise TimeoutError("timeout_before_gateway_write")

            stack["profile_owner"]._gateway_syncer = _fail_before_write
            r_pre = stack["persona_client"].post(
                f"/api/personas/{pid}/tool-measurements/receipts",
                headers={**mut_hdr, "Idempotency-Key": f"r14-pre-{sub_name}"},
                json=receipt_payload,
            )
            assert r_pre.status_code == 200 and r_pre.json()["deduplicated"] == 1
            st_pre = stack["profile_owner"].get_profile_state(persona_id=pid, tenant_id="tenant-alpha")
            r2 = str(st_pre["pending_revision"] or "")
            assert r2 and r2 != r1

            # Pure dedup resend writes r2 to Gateway then raises TimeoutError; optionally fails rollback too.
            calls = {"n": 0}

            def _write_r2_then_timeout(persona_dict: dict[str, Any], **kw: Any) -> dict[str, Any]:
                calls["n"] += 1
                if calls["n"] == 1:
                    orig_syncer(persona_dict, **kw)
                    raise TimeoutError("lost_response_after_r2_write")
                if fail_rollback and calls["n"] == 2:
                    raise TimeoutError("gateway_down_during_r1_rollback")
                return orig_syncer(persona_dict, **kw)

            stack["profile_owner"]._gateway_syncer = _write_r2_then_timeout
            r_lost = stack["persona_client"].post(
                f"/api/personas/{pid}/tool-measurements/receipts",
                headers={**mut_hdr, "Idempotency-Key": f"r14-lost-{sub_name}"},
                json=receipt_payload,
            )
            assert r_lost.status_code == 200 and r_lost.json()["added"] == 0 and r_lost.json()["deduplicated"] == 1
            return r2

        return {
            "stack": stack,
            "pid": pid,
            "r1": r1,
            "req_id": req_obj["request_id"],
            "dec_id": dec_id,
            "rec_id": rec_id,
            "mut_hdr": mut_hdr,
            "read_hdr": read_hdr,
            "now_box": now_box,
            "receipt_payload": receipt_payload,
            "orig_syncer": orig_syncer,
            "orig_gov_reader": orig_gov_reader,
            "gov_offline": _gov_offline,
            "gw_read": _gw_read,
            "assert_clean_r1": _assert_clean_r1,
            "setup_lost_response": _setup_lost_response,
        }

    # Subcase A: Exact Codex repro across resend, retry-pending, and reconcile {} with Governance offline at +25h.
    for trigger in ("resend", "retry_pending", "reconcile"):
        ctx = _new_ctx(f"offline_exp_{trigger}")
        r2 = ctx["setup_lost_response"](fail_rollback=True)
        # Pre-recovery state: Gateway holds unactivated r2; owner keeps active r1 (dirty) and pending r2.
        gw_dirty = ctx["gw_read"]()
        assert gw_dirty.get("profile_revision") == r2
        assert "pricing_run_analytics" in set((gw_dirty.get("tools") or {}).get("allow") or [])
        assert "pricing_run_analytics" in set((gw_dirty.get("pantheon_tool_grants") or {}).keys())
        st_dirty = ctx["stack"]["profile_owner"].get_profile_state(
            persona_id=ctx["pid"], tenant_id="tenant-alpha"
        )
        r1_dirty = next(r for r in st_dirty["revisions"] if r["revision_id"] == ctx["r1"])
        assert r1_dirty["gateway_sync"]["pending_retry"] is True
        assert "pricing_run_analytics" in r1_dirty["gateway_sync"]["must_exclude_tools"]
        r2_dirty = next(r for r in st_dirty["revisions"] if r["revision_id"] == r2)

        # Recover Gateway, advance clock +25h, take Governance offline.
        ctx["stack"]["profile_owner"]._gateway_syncer = ctx["orig_syncer"]
        ctx["now_box"][0] = ctx["now_box"][0] + timedelta(hours=25)
        ctx["stack"]["profile_owner"]._governance_reader = ctx["gov_offline"]
        assert ctx["stack"]["profile_owner"]._is_own_revision_expired(
            r2_dirty, own_decision_id=ctx["dec_id"], now_dt=ctx["now_box"][0]
        ) is True

        if trigger == "resend":
            resp = ctx["stack"]["persona_client"].post(
                f"/api/personas/{ctx['pid']}/tool-measurements/receipts",
                headers={**ctx["mut_hdr"], "Idempotency-Key": f"r14-trig-{trigger}"},
                json=ctx["receipt_payload"],
            )
            assert resp.status_code == 200 and resp.json()["deduplicated"] == 1
        elif trigger == "retry_pending":
            resp = ctx["stack"]["persona_client"].post(
                f"/api/personas/{ctx['pid']}/tool-capability-requests/retry-pending",
                headers=ctx["mut_hdr"],
            )
            assert resp.status_code == 200, resp.text
        else:
            resp = ctx["stack"]["persona_client"].post(
                f"/api/personas/{ctx['pid']}/tool-lifecycle/recommendations/reconcile",
                headers=ctx["mut_hdr"],
                json={},
            )
            assert resp.status_code == 200, resp.text
            row = next(r for r in resp.json()["results"] if r["recommendation_id"] == ctx["rec_id"])
            assert row["outcome"] == "expired"
            assert row["status"] == "expired"
            assert row["grant_mutated"] is False
            assert row["gateway_verified"] is True

        ctx["assert_clean_r1"](f"subcase_a:{trigger}")
        st_fin = ctx["stack"]["profile_owner"].get_profile_state(
            persona_id=ctx["pid"], tenant_id="tenant-alpha"
        )
        r2_fin = next(r for r in st_fin["revisions"] if r["revision_id"] == r2)
        assert r2_fin["state"] == "revoked"
        assert ctx["dec_id"] in st_fin["revoked_decisions"]
        req_fin = ctx["stack"]["persona_client"].get(
            f"/api/personas/{ctx['pid']}/tool-capability-requests/{ctx['req_id']}",
            headers=ctx["read_hdr"],
        ).json()
        assert req_fin["status"] == "expired"
        rec_fin = ctx["stack"]["persona_client"].get(
            f"/api/personas/{ctx['pid']}/tool-lifecycle/recommendations/{ctx['rec_id']}",
            headers=ctx["read_hdr"],
        ).json()
        assert rec_fin["status"] == "expired"
        assert rec_fin["grant_mutated"] is False

    # Subcase B: Immediate lost-response rollback when Gateway accepts rollback on resend.
    ctx_b = _new_ctx("immediate_rollback")
    r2_b = ctx_b["setup_lost_response"](fail_rollback=False)
    ctx_b["stack"]["profile_owner"]._gateway_syncer = ctx_b["orig_syncer"]
    gw_b_imm = ctx_b["gw_read"]()
    assert gw_b_imm.get("profile_revision") == ctx_b["r1"]
    assert "pricing_run_analytics" not in set((gw_b_imm.get("tools") or {}).get("allow") or [])
    assert "pricing_run_analytics" not in set((gw_b_imm.get("pantheon_tool_grants") or {}).keys())
    st_b_imm = ctx_b["stack"]["profile_owner"].get_profile_state(
        persona_id=ctx_b["pid"], tenant_id="tenant-alpha"
    )
    assert st_b_imm["active_revision"] == ctx_b["r1"]
    assert st_b_imm["pending_revision"] == r2_b
    rec_b_imm = ctx_b["stack"]["persona_client"].get(
        f"/api/personas/{ctx_b['pid']}/tool-lifecycle/recommendations/{ctx_b['rec_id']}",
        headers=ctx_b["read_hdr"],
    ).json()
    assert rec_b_imm["status"] == "applied_pending_sync"

    ctx_b["now_box"][0] = ctx_b["now_box"][0] + timedelta(hours=25)
    ctx_b["stack"]["profile_owner"]._governance_reader = ctx_b["gov_offline"]
    re_b = ctx_b["stack"]["persona_client"].post(
        f"/api/personas/{ctx_b['pid']}/tool-lifecycle/recommendations/reconcile",
        headers=ctx_b["mut_hdr"],
        json={},
    )
    assert re_b.status_code == 200, re_b.text
    ctx_b["assert_clean_r1"]("subcase_b:after_expiry")
    st_b_fin = ctx_b["stack"]["profile_owner"].get_profile_state(
        persona_id=ctx_b["pid"], tenant_id="tenant-alpha"
    )
    assert next(r for r in st_b_fin["revisions"] if r["revision_id"] == r2_b)["state"] == "revoked"
    assert ctx_b["stack"]["persona_client"].get(
        f"/api/personas/{ctx_b['pid']}/tool-lifecycle/recommendations/{ctx_b['rec_id']}",
        headers=ctx_b["read_hdr"],
    ).json()["status"] == "expired"

    # Subcase C: Cleanup failure while Governance stays offline remains retryable and heals once Gateway returns.
    ctx_c = _new_ctx("cleanup_retry_offline")
    r2_c = ctx_c["setup_lost_response"](fail_rollback=True)
    ctx_c["now_box"][0] = ctx_c["now_box"][0] + timedelta(hours=25)
    ctx_c["stack"]["profile_owner"]._governance_reader = ctx_c["gov_offline"]

    def _gw_still_down(*_a: Any, **_kw: Any) -> dict[str, Any]:
        raise TimeoutError("gateway_still_down_during_expiry_cleanup")

    ctx_c["stack"]["profile_owner"]._gateway_syncer = _gw_still_down
    re_c1 = ctx_c["stack"]["persona_client"].post(
        f"/api/personas/{ctx_c['pid']}/tool-lifecycle/recommendations/reconcile",
        headers=ctx_c["mut_hdr"],
        json={},
    )
    assert re_c1.status_code == 200, re_c1.text
    row_c1 = next(r for r in re_c1.json()["results"] if r["recommendation_id"] == ctx_c["rec_id"])
    assert row_c1["outcome"] == "expired"
    assert row_c1["gateway_verified"] is False
    st_c1 = ctx_c["stack"]["profile_owner"].get_profile_state(
        persona_id=ctx_c["pid"], tenant_id="tenant-alpha"
    )
    assert st_c1["pending_revision"] is None
    assert next(r for r in st_c1["revisions"] if r["revision_id"] == r2_c)["state"] == "revoked"
    r1_c1 = next(r for r in st_c1["revisions"] if r["revision_id"] == ctx_c["r1"])
    assert r1_c1["gateway_sync"]["verified"] is False
    assert r1_c1["gateway_sync"]["pending_retry"] is True
    assert "pricing_run_analytics" in r1_c1["gateway_sync"]["must_exclude_tools"]
    assert ctx_c["stack"]["persona_client"].get(
        f"/api/personas/{ctx_c['pid']}/tool-capability-requests/{ctx_c['req_id']}",
        headers=ctx_c["read_hdr"],
    ).json()["status"] == "expired"

    # Gateway recovers while Governance is STILL offline -> retry cleans Gateway to r1.
    ctx_c["stack"]["profile_owner"]._gateway_syncer = ctx_c["orig_syncer"]
    rp_c2 = ctx_c["stack"]["persona_client"].post(
        f"/api/personas/{ctx_c['pid']}/tool-capability-requests/retry-pending",
        headers=ctx_c["mut_hdr"],
    )
    assert rp_c2.status_code == 200, rp_c2.text
    ctx_c["assert_clean_r1"]("subcase_c:healed_still_offline")

    # Subcase D: Control group — Governance online at +25h cleans r2, P1 request, recommendation, and Gateway.
    ctx_d = _new_ctx("online_control")
    r2_d = ctx_d["setup_lost_response"](fail_rollback=True)
    ctx_d["stack"]["profile_owner"]._gateway_syncer = ctx_d["orig_syncer"]
    ctx_d["now_box"][0] = ctx_d["now_box"][0] + timedelta(hours=25)
    ctx_d["stack"]["profile_owner"]._governance_reader = ctx_d["orig_gov_reader"]
    re_d = ctx_d["stack"]["persona_client"].post(
        f"/api/personas/{ctx_d['pid']}/tool-lifecycle/recommendations/reconcile",
        headers=ctx_d["mut_hdr"],
        json={},
    )
    assert re_d.status_code == 200, re_d.text
    row_d = next(r for r in re_d.json()["results"] if r["recommendation_id"] == ctx_d["rec_id"])
    assert row_d["outcome"] == "expired"
    assert row_d["status"] == "expired"
    assert row_d["gateway_verified"] is True
    ctx_d["assert_clean_r1"]("subcase_d:online_control")
    st_d_fin = ctx_d["stack"]["profile_owner"].get_profile_state(
        persona_id=ctx_d["pid"], tenant_id="tenant-alpha"
    )
    assert next(r for r in st_d_fin["revisions"] if r["revision_id"] == r2_d)["state"] == "revoked"
    assert ctx_d["stack"]["persona_client"].get(
        f"/api/personas/{ctx_d['pid']}/tool-capability-requests/{ctx_d['req_id']}",
        headers=ctx_d["read_hdr"],
    ).json()["status"] == "expired"

    # Subcase E: Still-valid grant survives lost response + temporary Governance outage and activates same r2 safely.
    ctx_e = _new_ctx("valid_grant_safe_retry")
    r2_e = ctx_e["setup_lost_response"](fail_rollback=True)
    revs_count_e = len(
        ctx_e["stack"]["profile_owner"].get_profile_state(
            persona_id=ctx_e["pid"], tenant_id="tenant-alpha"
        )["revisions"]
    )
    # At +1h (not expired), Gateway recovers while Governance is temporarily offline.
    ctx_e["now_box"][0] = ctx_e["now_box"][0] + timedelta(hours=1)
    ctx_e["stack"]["profile_owner"]._gateway_syncer = ctx_e["orig_syncer"]
    ctx_e["stack"]["profile_owner"]._governance_reader = ctx_e["gov_offline"]
    re_e_mid = ctx_e["stack"]["persona_client"].post(
        f"/api/personas/{ctx_e['pid']}/tool-lifecycle/recommendations/reconcile",
        headers=ctx_e["mut_hdr"],
        json={},
    )
    assert re_e_mid.status_code == 200, re_e_mid.text
    gw_e_mid = ctx_e["gw_read"]()
    assert gw_e_mid.get("profile_revision") == ctx_e["r1"]
    assert "pricing_run_analytics" not in set((gw_e_mid.get("tools") or {}).get("allow") or [])
    assert "pricing_run_analytics" not in set((gw_e_mid.get("pantheon_tool_grants") or {}).keys())
    st_e_mid = ctx_e["stack"]["profile_owner"].get_profile_state(
        persona_id=ctx_e["pid"], tenant_id="tenant-alpha"
    )
    assert st_e_mid["active_revision"] == ctx_e["r1"]
    assert st_e_mid["pending_revision"] == r2_e
    assert ctx_e["dec_id"] not in st_e_mid["revoked_decisions"]
    assert ctx_e["stack"]["persona_client"].get(
        f"/api/personas/{ctx_e['pid']}/tool-lifecycle/recommendations/{ctx_e['rec_id']}",
        headers=ctx_e["read_hdr"],
    ).json()["status"] == "applied_pending_sync"

    # At +2h (still valid), Governance recovers -> pure dedup resend activates the exact same r2!
    ctx_e["now_box"][0] = ctx_e["now_box"][0] + timedelta(hours=1)
    ctx_e["stack"]["profile_owner"]._governance_reader = ctx_e["orig_gov_reader"]
    r_e_ok = ctx_e["stack"]["persona_client"].post(
        f"/api/personas/{ctx_e['pid']}/tool-measurements/receipts",
        headers={**ctx_e["mut_hdr"], "Idempotency-Key": "r14-e-recover"},
        json=ctx_e["receipt_payload"],
    )
    assert r_e_ok.status_code == 200 and r_e_ok.json()["deduplicated"] == 1
    st_e_fin = ctx_e["stack"]["profile_owner"].get_profile_state(
        persona_id=ctx_e["pid"], tenant_id="tenant-alpha"
    )
    assert st_e_fin["active_revision"] == r2_e
    assert st_e_fin["pending_revision"] is None
    assert len(st_e_fin["revisions"]) == revs_count_e
    assert "pricing_run_analytics" in (st_e_fin.get("active_grants") or {})
    gw_e_fin = ctx_e["gw_read"]()
    assert gw_e_fin.get("profile_revision") == r2_e
    assert "pricing_run_analytics" in set((gw_e_fin.get("tools") or {}).get("allow") or [])
    assert "pricing_run_analytics" in set((gw_e_fin.get("pantheon_tool_grants") or {}).keys())
    snap_e_fin = ctx_e["stack"]["cap_owner"].get_for_persona(ctx_e["pid"], "daily_cycle").model_dump(mode="json")
    assert "pricing_run_analytics" in set(snap_e_fin.get("effective_tools") or [])
    assert ctx_e["stack"]["persona_client"].get(
        f"/api/personas/{ctx_e['pid']}/tool-lifecycle/recommendations/{ctx_e['rec_id']}",
        headers=ctx_e["read_hdr"],
    ).json()["status"] == "executed"


def test_p03_round15_multi_grant_unverifiable_rollback_and_offline_expiry_quarantine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #9114 round-15 AC2: multi-grant unverifiable rollback & offline pending expiry quarantine."""
    from integrations.openclaw.persona_agent_sync import readback_agent_tool_profile
    from services.governance.approval_authority import ApprovalUnavailable

    def _new_ctx(sub_name: str, *, b_ttl_hours: int = 1) -> dict[str, Any]:
        sub_dir = tmp_path / sub_name
        sub_dir.mkdir(parents=True, exist_ok=True)
        now_box = [_t0()]
        stack = _build_stack(sub_dir, monkeypatch, clock=now_box)
        pid = f"persona-p03-r15-{sub_name.replace('_', '-')}"
        stack["seed_persona"](pid, "tenant-alpha")
        admin_tok = _mint_jwt(sub="persona-admin-r15", roles=["persona.admin"], tenant_id="tenant-alpha")
        approver_tok = _mint_jwt(
            sub="gov-approver-r15",
            roles=["risk_owner", "governance_committee"],
            tenant_id="tenant-alpha",
        )
        reader_tok = _mint_jwt(sub="auditor-r15", roles=["viewer"], tenant_id="tenant-alpha")
        mut_hdr = {"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha"}
        read_hdr = {"Authorization": f"Bearer {reader_tok}", "X-Tenant-Id": "tenant-alpha"}
        app_hdr = {"Authorization": f"Bearer {approver_tok}"}

        g_a = stack["grant_tool_e2e"](
            persona_id=pid,
            tenant_id="tenant-alpha",
            tool_name="market_data_get_snapshot",
            tool_version="1.0.0",
            schema_digest=MARKET_DATA_SCHEMA_DIGEST,
            server_id=MARKET_DATA_MCP_SERVER_ID,
            idem_suffix=f"r15-a-{sub_name}",
        )
        r2 = str(g_a["revision_id"])
        dec_a = str(g_a["decision_id"])
        req_a = str(g_a["request_id"])

        req_b_resp = stack["persona_client"].post(
            f"/api/personas/{pid}/tool-capability-requests",
            headers={**mut_hdr, "Idempotency-Key": f"r15-tcr-b-{sub_name}"},
            json=stack["make_tcr_body"](
                persona_id=pid,
                tenant_id="tenant-alpha",
                tool_name="pricing_run_analytics",
                tool_version="1.0.0",
                dcs=["market_daily", "governed_research"],
                idem_suffix=f"r15-b-{sub_name}",
            ),
        )
        assert req_b_resp.status_code in (200, 201), req_b_resp.text
        req_b_obj = req_b_resp.json()
        req_b = str(req_b_obj["request_id"])
        dec_b = str(req_b_obj["governance_decision_id"])
        dec_b_ver = stack["gov_store"].get(dec_b).version
        dec_b_r = stack["gov_client"].post(
            f"/api/governance/approvals/{dec_b}/decide",
            headers={**app_hdr, "Idempotency-Key": f"r15-dec-b-{sub_name}"},
            json={
                "expected_version": dec_b_ver,
                "actor_id": "gov-approver-r15",
                "actor_role": "risk_owner",
                "outcome": "approved",
                "rationale": f"round-15 b {sub_name}",
                "expires_at": (now_box[0] + timedelta(hours=b_ttl_hours)).isoformat().replace("+00:00", "Z"),
                "grant_scope": {
                    "decision_kind": "tool_use_grant",
                    "tenant_id": "tenant-alpha",
                    "persona_id": pid,
                    "request_id": req_b,
                    "request_version": str(req_b_obj["version"]),
                    "content_digest": req_b_obj["content_digest"],
                    "run_purpose": "daily_cycle",
                    "granted_tools": ["pricing_run_analytics"],
                    "tool_version": "1.0.0",
                    "schema_digest": PRICING_ANALYTICS_SCHEMA_DIGEST,
                    "server_id": PRICING_ANALYTICS_MCP_SERVER_ID,
                    "data_classes": ["market_daily", "governed_research"],
                    "read_write_behavior": "read_only",
                },
            },
        )
        assert dec_b_r.status_code == 200, dec_b_r.text

        receipt_payload = {
            "receipts": [
                _make_p3a_receipt(
                    persona_id=pid,
                    tenant_id="tenant-alpha",
                    source_event_id=f"ev-r15-{sub_name}-1",
                    attempt_id=f"att-r15-{sub_name}-1",
                    work_ref=f"wk-r15-{sub_name}-1",
                    tool_id="persona_memory_recall",
                    tool_version="1.0.0",
                    outcome="ok",
                    profile_revision=r2,
                )
            ]
        }
        monkeypatch.setenv("PANTHEON_TOOL_LIFECYCLE_APPLY_ENABLED", "false")
        ing_seed = stack["persona_client"].post(
            f"/api/personas/{pid}/tool-measurements/receipts",
            headers={**mut_hdr, "Idempotency-Key": f"r15-seed-{sub_name}"},
            json=receipt_payload,
        )
        assert ing_seed.status_code == 201, ing_seed.text
        monkeypatch.setenv("PANTHEON_TOOL_LIFECYCLE_APPLY_ENABLED", "true")

        rec_resp = stack["persona_client"].post(
            f"/api/personas/{pid}/tool-lifecycle/recommendations",
            headers={**mut_hdr, "Idempotency-Key": f"r15-rec-b-{sub_name}"},
            json={
                "action": "propose_new_tool",
                "current_capability": "persona_memory_recall",
                "current_version": "1.0.0",
                "candidate_ref": "pricing_run_analytics@1.0.0",
                "scope": {"tenant_id": "tenant-alpha", "persona_id": pid, "run_purpose": "daily_cycle"},
                "evidence_refs": [f"work_ref:wk-r15-{sub_name}-1"],
                "expected_effect": "Round 15 multi-grant quarantine replay",
                "expected_profile_revision": r2,
                "request_id": req_b,
                "governance_decision_id": dec_b,
            },
        )
        assert rec_resp.status_code == 201, rec_resp.text
        rec_b = str(rec_resp.json()["recommendation_id"])

        orig_syncer = stack["profile_owner"]._gateway_syncer
        orig_gov_reader = stack["profile_owner"]._governance_reader

        def _gov_offline(_dec_id: str) -> Any:
            raise ApprovalUnavailable("governance_offline_r15")

        def _revoke_a(idem: str) -> None:
            dec_obj = stack["gov_store"].get(dec_a)
            rv = stack["gov_client"].post(
                f"/api/governance/approvals/{dec_a}/revoke",
                headers={**app_hdr, "Idempotency-Key": idem},
                json={
                    "expected_version": dec_obj.version,
                    "actor_id": "gov-approver-r15",
                    "actor_role": "risk_owner",
                },
            )
            assert rv.status_code == 200, rv.text

        def _gw_read() -> dict[str, Any]:
            return readback_agent_tool_profile(_make_gateway_cli_runner(stack["agents_state"]), pid)

        def _assert_three_planes(
            label: str,
            *,
            expected_grants: set[str],
            forbidden_tools: set[str],
            expected_rev: str | None = None,
        ) -> dict[str, Any]:
            st = stack["profile_owner"].get_profile_state(persona_id=pid, tenant_id="tenant-alpha")
            act = str(st["active_revision"])
            if expected_rev is not None:
                assert act == expected_rev, f"{label}: active={act} != {expected_rev}"
            assert set((st.get("active_grants") or {}).keys()) == expected_grants, f"{label}: {st.get('active_grants')}"
            act_row = next(r for r in st["revisions"] if r["revision_id"] == act)
            assert act_row["gateway_sync"]["verified"] is True, f"{label}: {act_row['gateway_sync']}"
            assert act_row["gateway_sync"]["pending_retry"] is False, f"{label}: {act_row['gateway_sync']}"
            gw = _gw_read()
            assert gw.get("profile_revision") == act, f"{label}: gw={gw.get('profile_revision')} != {act}"
            gw_allow = set((gw.get("tools") or {}).get("allow") or [])
            gw_grants = set((gw.get("pantheon_tool_grants") or {}).keys())
            assert gw_grants == expected_grants, f"{label}: gw_grants={gw_grants}"
            assert expected_grants <= gw_allow, f"{label}: gw_allow={gw_allow}"
            assert not (forbidden_tools & gw_allow), f"{label}: gw_allow leaked {forbidden_tools & gw_allow}"
            snap = stack["cap_owner"].get_for_persona(pid, "daily_cycle").model_dump(mode="json")
            snap_meta = snap.get("metadata") if isinstance(snap.get("metadata"), dict) else {}
            assert snap_meta.get("profile_revision") == act, f"{label}: snap rev mismatch"
            assert set((snap_meta.get("granted_tools") or {}).keys()) == expected_grants, label
            assert expected_grants <= set(snap.get("effective_tools") or []), label
            assert not (forbidden_tools & set(snap.get("effective_tools") or [])), label
            return st

        def _apply_r3_fail_before_write() -> str:
            def _fail_pre(*_a: Any, **_kw: Any) -> dict[str, Any]:
                raise TimeoutError("fail_before_r3_write")

            stack["profile_owner"]._gateway_syncer = _fail_pre
            r_pre = stack["persona_client"].post(
                f"/api/personas/{pid}/tool-measurements/receipts",
                headers={**mut_hdr, "Idempotency-Key": f"r15-pre-{sub_name}"},
                json=receipt_payload,
            )
            assert r_pre.status_code == 200 and r_pre.json()["deduplicated"] == 1
            st_pre = stack["profile_owner"].get_profile_state(persona_id=pid, tenant_id="tenant-alpha")
            r3 = str(st_pre["pending_revision"] or "")
            assert r3 and r3 != r2
            return r3

        return {
            "stack": stack,
            "pid": pid,
            "r2": r2,
            "req_a": req_a,
            "dec_a": dec_a,
            "req_b": req_b,
            "dec_b": dec_b,
            "rec_b": rec_b,
            "mut_hdr": mut_hdr,
            "read_hdr": read_hdr,
            "now_box": now_box,
            "receipt_payload": receipt_payload,
            "orig_syncer": orig_syncer,
            "orig_gov_reader": orig_gov_reader,
            "gov_offline": _gov_offline,
            "revoke_a": _revoke_a,
            "gw_read": _gw_read,
            "assert_three_planes": _assert_three_planes,
            "apply_r3_fail_before_write": _apply_r3_fail_before_write,
        }

    # Subcase A: Codex Scenario 1 — lost response after r3 write, Governance /revoke A returns 200,
    # immediately followed by ApprovalUnavailable + TimeoutError. Must NOT resend r2 with A or mark verified.
    ctx_a = _new_ctx("s1_revoke_then_unavail")
    r3_a = ctx_a["apply_r3_fail_before_write"]()
    calls_a = {"n": 0}

    def _write_r3_revoke_a_then_unavail(persona_dict: dict[str, Any], **kw: Any) -> dict[str, Any]:
        calls_a["n"] += 1
        if calls_a["n"] == 1:
            receipt = ctx_a["orig_syncer"](persona_dict, **kw)
            gw_mid = ctx_a["gw_read"]()
            assert gw_mid.get("profile_revision") == r3_a
            assert {"market_data_get_snapshot", "pricing_run_analytics"} <= set(
                (gw_mid.get("pantheon_tool_grants") or {}).keys()
            )
            ctx_a["revoke_a"]("r15-s1a-rev-a")
            ctx_a["stack"]["profile_owner"]._governance_reader = ctx_a["gov_offline"]
            raise TimeoutError("lost_response_after_r3_and_revoke_a")
        return ctx_a["orig_syncer"](persona_dict, **kw)

    ctx_a["stack"]["profile_owner"]._gateway_syncer = _write_r3_revoke_a_then_unavail
    r_lost_a = ctx_a["stack"]["persona_client"].post(
        f"/api/personas/{ctx_a['pid']}/tool-measurements/receipts",
        headers={**ctx_a["mut_hdr"], "Idempotency-Key": "r15-s1a-lost"},
        json=ctx_a["receipt_payload"],
    )
    assert r_lost_a.status_code == 200 and r_lost_a.json()["deduplicated"] == 1
    gw_a_q = ctx_a["gw_read"]()
    assert gw_a_q.get("profile_revision") not in {ctx_a["r2"], r3_a}
    assert ":quarantine:" in str(gw_a_q.get("profile_revision") or "")
    assert "market_data_get_snapshot" not in set((gw_a_q.get("tools") or {}).get("allow") or [])
    assert "pricing_run_analytics" not in set((gw_a_q.get("tools") or {}).get("allow") or [])
    assert gw_a_q.get("pantheon_tool_grants") == {}
    st_a_q = ctx_a["stack"]["profile_owner"].get_profile_state(
        persona_id=ctx_a["pid"], tenant_id="tenant-alpha"
    )
    assert st_a_q["active_revision"] == ctx_a["r2"]
    assert ctx_a["dec_a"] not in st_a_q["revoked_decisions"]
    r2_a_q = next(r for r in st_a_q["revisions"] if r["revision_id"] == ctx_a["r2"])
    assert r2_a_q["gateway_sync"]["verified"] is False
    assert r2_a_q["gateway_sync"]["pending_retry"] is True
    assert r2_a_q["gateway_sync"]["quarantine_synced"] is True

    # Recover Governance and Gateway -> retry-pending converges to r4 with no dynamic grants.
    ctx_a["stack"]["profile_owner"]._governance_reader = ctx_a["orig_gov_reader"]
    ctx_a["stack"]["profile_owner"]._gateway_syncer = ctx_a["orig_syncer"]
    rp_a = ctx_a["stack"]["persona_client"].post(
        f"/api/personas/{ctx_a['pid']}/tool-capability-requests/retry-pending",
        headers=ctx_a["mut_hdr"],
    )
    assert rp_a.status_code == 200, rp_a.text
    st_a_fin = ctx_a["assert_three_planes"](
        "subcase_a:recovered",
        expected_grants=set(),
        forbidden_tools={"market_data_get_snapshot", "pricing_run_analytics"},
    )
    assert st_a_fin["active_revision"] not in {ctx_a["r2"], r3_a}
    assert ctx_a["dec_a"] in st_a_fin["revoked_decisions"]
    assert ctx_a["stack"]["persona_client"].get(
        f"/api/personas/{ctx_a['pid']}/tool-capability-requests/{ctx_a['req_a']}",
        headers=ctx_a["read_hdr"],
    ).json()["status"] == "revoked"

    # Subcase B: Readable control group for Scenario 1 -> converges directly to r4 with no dynamic grants.
    ctx_b = _new_ctx("s1_readable_control")
    r3_b = ctx_b["apply_r3_fail_before_write"]()
    calls_b = {"n": 0}

    def _write_r3_revoke_a_readable(persona_dict: dict[str, Any], **kw: Any) -> dict[str, Any]:
        calls_b["n"] += 1
        if calls_b["n"] == 1:
            ctx_b["orig_syncer"](persona_dict, **kw)
            ctx_b["revoke_a"]("r15-s1b-rev-a")
            raise TimeoutError("lost_response_readable_gov")
        return ctx_b["orig_syncer"](persona_dict, **kw)

    ctx_b["stack"]["profile_owner"]._gateway_syncer = _write_r3_revoke_a_readable
    r_lost_b = ctx_b["stack"]["persona_client"].post(
        f"/api/personas/{ctx_b['pid']}/tool-measurements/receipts",
        headers={**ctx_b["mut_hdr"], "Idempotency-Key": "r15-s1b-lost"},
        json=ctx_b["receipt_payload"],
    )
    assert r_lost_b.status_code == 200 and r_lost_b.json()["deduplicated"] == 1
    st_b_fin = ctx_b["assert_three_planes"](
        "subcase_b:control",
        expected_grants=set(),
        forbidden_tools={"market_data_get_snapshot", "pricing_run_analytics"},
    )
    assert st_b_fin["active_revision"] not in {ctx_b["r2"], r3_b}
    assert ctx_b["dec_a"] in st_b_fin["revoked_decisions"]

    # Subcase C: Transient outage where valid A is NOT revoked -> quarantined, unrevoked, recovers to r3 with A+B.
    ctx_c = _new_ctx("s1_transient_valid_a")
    r3_c = ctx_c["apply_r3_fail_before_write"]()
    calls_c = {"n": 0}

    def _write_r3_then_unavail_no_revoke(persona_dict: dict[str, Any], **kw: Any) -> dict[str, Any]:
        calls_c["n"] += 1
        if calls_c["n"] == 1:
            ctx_c["orig_syncer"](persona_dict, **kw)
            ctx_c["stack"]["profile_owner"]._governance_reader = ctx_c["gov_offline"]
            raise TimeoutError("lost_response_transient_unavail")
        return ctx_c["orig_syncer"](persona_dict, **kw)

    ctx_c["stack"]["profile_owner"]._gateway_syncer = _write_r3_then_unavail_no_revoke
    r_lost_c = ctx_c["stack"]["persona_client"].post(
        f"/api/personas/{ctx_c['pid']}/tool-measurements/receipts",
        headers={**ctx_c["mut_hdr"], "Idempotency-Key": "r15-s1c-lost"},
        json=ctx_c["receipt_payload"],
    )
    assert r_lost_c.status_code == 200 and r_lost_c.json()["deduplicated"] == 1
    gw_c_q = ctx_c["gw_read"]()
    assert ":quarantine:" in str(gw_c_q.get("profile_revision") or "")
    assert gw_c_q.get("pantheon_tool_grants") == {}
    st_c_q = ctx_c["stack"]["profile_owner"].get_profile_state(
        persona_id=ctx_c["pid"], tenant_id="tenant-alpha"
    )
    assert st_c_q["active_revision"] == ctx_c["r2"]
    assert ctx_c["dec_a"] not in st_c_q["revoked_decisions"]
    r2_c_q = next(r for r in st_c_q["revisions"] if r["revision_id"] == ctx_c["r2"])
    assert r2_c_q["gateway_sync"]["verified"] is False
    assert r2_c_q["gateway_sync"]["pending_retry"] is True

    ctx_c["stack"]["profile_owner"]._governance_reader = ctx_c["orig_gov_reader"]
    ctx_c["stack"]["profile_owner"]._gateway_syncer = ctx_c["orig_syncer"]
    rp_c = ctx_c["stack"]["persona_client"].post(
        f"/api/personas/{ctx_c['pid']}/tool-capability-requests/retry-pending",
        headers=ctx_c["mut_hdr"],
    )
    assert rp_c.status_code == 200, rp_c.text
    ctx_c["assert_three_planes"](
        "subcase_c:recovered_r3",
        expected_grants={"market_data_get_snapshot", "pricing_run_analytics"},
        forbidden_tools=set(),
        expected_rev=r3_c,
    )

    # Subcase D: Codex Scenario 2 — r3 rollback fails, Gateway recovers, +2h B expires while Governance stays offline.
    # Both reconcile {} calls must keep Gateway clean (neither B nor unverifiable A), preserve valid A unrevoked on
    # owner, and converge on recovery for both A-valid and A-revoked variants.
    for variant in ("a_still_valid", "a_revoked_while_offline"):
        ctx_d = _new_ctx(f"s2_offline_exp_{variant}", b_ttl_hours=1)
        r3_d = ctx_d["apply_r3_fail_before_write"]()
        calls_d = {"n": 0}

        def _write_r3_then_fail_rollback(persona_dict: dict[str, Any], **kw: Any) -> dict[str, Any]:
            calls_d["n"] += 1
            if calls_d["n"] == 1:
                ctx_d["orig_syncer"](persona_dict, **kw)
                raise TimeoutError("lost_response_r3_d")
            raise TimeoutError("rollback_down_r3_d")

        ctx_d["stack"]["profile_owner"]._gateway_syncer = _write_r3_then_fail_rollback
        r_lost_d = ctx_d["stack"]["persona_client"].post(
            f"/api/personas/{ctx_d['pid']}/tool-measurements/receipts",
            headers={**ctx_d["mut_hdr"], "Idempotency-Key": f"r15-s2-lost-{variant}"},
            json=ctx_d["receipt_payload"],
        )
        assert r_lost_d.status_code == 200 and r_lost_d.json()["deduplicated"] == 1
        assert ctx_d["gw_read"]().get("profile_revision") == r3_d

        # Gateway recovers, +2h B expires, Governance still offline.
        ctx_d["stack"]["profile_owner"]._gateway_syncer = ctx_d["orig_syncer"]
        ctx_d["now_box"][0] = ctx_d["now_box"][0] + timedelta(hours=2)
        ctx_d["stack"]["profile_owner"]._governance_reader = ctx_d["gov_offline"]

        for idx in (1, 2):
            rec_d = ctx_d["stack"]["persona_client"].post(
                f"/api/personas/{ctx_d['pid']}/tool-lifecycle/recommendations/reconcile",
                headers=ctx_d["mut_hdr"],
                json={},
            )
            assert rec_d.status_code == 200, rec_d.text
            if idx == 1:
                row_b = next(r for r in rec_d.json()["results"] if r["recommendation_id"] == ctx_d["rec_b"])
                assert row_b["outcome"] == "expired"
                assert row_b["grant_mutated"] is False
                assert row_b["gateway_verified"] is False
            gw_d = ctx_d["gw_read"]()
            assert gw_d.get("profile_revision") != r3_d
            assert ":quarantine:" in str(gw_d.get("profile_revision") or "")
            assert "pricing_run_analytics" not in set((gw_d.get("tools") or {}).get("allow") or [])
            assert "market_data_get_snapshot" not in set((gw_d.get("tools") or {}).get("allow") or [])
            assert gw_d.get("pantheon_tool_grants") == {}
            st_d = ctx_d["stack"]["profile_owner"].get_profile_state(
                persona_id=ctx_d["pid"], tenant_id="tenant-alpha"
            )
            assert st_d["active_revision"] == ctx_d["r2"]
            assert st_d["pending_revision"] is None
            assert "market_data_get_snapshot" in (st_d.get("active_grants") or {})
            assert ctx_d["dec_a"] not in st_d["revoked_decisions"]
            r2_d = next(r for r in st_d["revisions"] if r["revision_id"] == ctx_d["r2"])
            assert r2_d["gateway_sync"]["verified"] is False
            assert r2_d["gateway_sync"]["pending_retry"] is True
            assert r2_d["gateway_sync"]["quarantine_synced"] is True
            assert next(r for r in st_d["revisions"] if r["revision_id"] == r3_d)["state"] == "revoked"
            assert ctx_d["stack"]["persona_client"].get(
                f"/api/personas/{ctx_d['pid']}/tool-capability-requests/{ctx_d['req_b']}",
                headers=ctx_d["read_hdr"],
            ).json()["status"] == "expired"

        if variant == "a_revoked_while_offline":
            ctx_d["revoke_a"](f"r15-s2-rev-a-{variant}")

        ctx_d["stack"]["profile_owner"]._governance_reader = ctx_d["orig_gov_reader"]
        rp_d = ctx_d["stack"]["persona_client"].post(
            f"/api/personas/{ctx_d['pid']}/tool-capability-requests/retry-pending",
            headers=ctx_d["mut_hdr"],
        )
        assert rp_d.status_code == 200, rp_d.text
        if variant == "a_still_valid":
            ctx_d["assert_three_planes"](
                f"subcase_d:{variant}",
                expected_grants={"market_data_get_snapshot"},
                forbidden_tools={"pricing_run_analytics"},
                expected_rev=ctx_d["r2"],
            )
        else:
            st_d_fin = ctx_d["assert_three_planes"](
                f"subcase_d:{variant}",
                expected_grants=set(),
                forbidden_tools={"market_data_get_snapshot", "pricing_run_analytics"},
            )
            assert st_d_fin["active_revision"] not in {ctx_d["r2"], r3_d}
            assert ctx_d["dec_a"] in st_d_fin["revoked_decisions"]
            assert ctx_d["stack"]["persona_client"].get(
                f"/api/personas/{ctx_d['pid']}/tool-capability-requests/{ctx_d['req_a']}",
                headers=ctx_d["read_hdr"],
            ).json()["status"] == "revoked"


def test_p03_round16_capacity_protects_pending_sync_and_reports_truthfully(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #9114 round-16 AC1: maintain 50-rec cap, protect applied_pending_sync, report capacity_exhausted truthfully."""
    from services.persona.tool_profile_revisions import MAX_LIFECYCLE_RECOMMENDATIONS_PER_PERSONA

    def _setup_r2_and_pending_r3(sub_name: str) -> dict[str, Any]:
        sub_dir = tmp_path / sub_name
        sub_dir.mkdir(parents=True, exist_ok=True)
        now_box = [_t0()]
        stack = _build_stack(sub_dir, monkeypatch, clock=now_box)
        pid = f"persona-p03-r16-cap-{sub_name.replace('_', '-')}"
        stack["seed_persona"](pid, "tenant-alpha")
        admin_tok = _mint_jwt(sub="persona-admin-r16", roles=["persona.admin"], tenant_id="tenant-alpha")
        approver_tok = _mint_jwt(
            sub="gov-approver-r16",
            roles=["risk_owner", "governance_committee"],
            tenant_id="tenant-alpha",
        )
        reader_tok = _mint_jwt(sub="auditor-r16", roles=["viewer"], tenant_id="tenant-alpha")
        mut_hdr = {"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha"}
        read_hdr = {"Authorization": f"Bearer {reader_tok}", "X-Tenant-Id": "tenant-alpha"}
        app_hdr = {"Authorization": f"Bearer {approver_tok}"}

        g_md = stack["grant_tool_e2e"](
            persona_id=pid,
            tenant_id="tenant-alpha",
            tool_name="market_data_get_snapshot",
            tool_version="1.0.0",
            schema_digest=MARKET_DATA_SCHEMA_DIGEST,
            server_id=MARKET_DATA_MCP_SERVER_ID,
            idem_suffix=f"r16-md-{sub_name}",
        )
        r2 = str(g_md["revision_id"])

        req_pr_resp = stack["persona_client"].post(
            f"/api/personas/{pid}/tool-capability-requests",
            headers={**mut_hdr, "Idempotency-Key": f"r16-tcr-pr-{sub_name}"},
            json=stack["make_tcr_body"](
                persona_id=pid,
                tenant_id="tenant-alpha",
                tool_name="pricing_run_analytics",
                tool_version="1.0.0",
                dcs=["market_daily", "governed_research"],
                idem_suffix=f"r16-pr-{sub_name}",
            ),
        )
        assert req_pr_resp.status_code in (200, 201), req_pr_resp.text
        req_pr = req_pr_resp.json()
        dec_pr = str(req_pr["governance_decision_id"])
        dec_pr_ver = stack["gov_store"].get(dec_pr).version
        dec_pr_r = stack["gov_client"].post(
            f"/api/governance/approvals/{dec_pr}/decide",
            headers={**app_hdr, "Idempotency-Key": f"r16-dec-pr-{sub_name}"},
            json={
                "expected_version": dec_pr_ver,
                "actor_id": "gov-approver-r16",
                "actor_role": "risk_owner",
                "outcome": "approved",
                "rationale": f"round-16 pricing {sub_name}",
                "expires_at": (now_box[0] + timedelta(hours=4)).isoformat().replace("+00:00", "Z"),
                "grant_scope": {
                    "decision_kind": "tool_use_grant",
                    "tenant_id": "tenant-alpha",
                    "persona_id": pid,
                    "request_id": req_pr["request_id"],
                    "request_version": str(req_pr["version"]),
                    "content_digest": req_pr["content_digest"],
                    "run_purpose": "daily_cycle",
                    "granted_tools": ["pricing_run_analytics"],
                    "tool_version": "1.0.0",
                    "schema_digest": PRICING_ANALYTICS_SCHEMA_DIGEST,
                    "server_id": PRICING_ANALYTICS_MCP_SERVER_ID,
                    "data_classes": ["market_daily", "governed_research"],
                    "read_write_behavior": "read_only",
                },
            },
        )
        assert dec_pr_r.status_code == 200, dec_pr_r.text

        rec_pr_resp = stack["persona_client"].post(
            f"/api/personas/{pid}/tool-lifecycle/recommendations",
            headers={**mut_hdr, "Idempotency-Key": f"r16-rec-pr-{sub_name}"},
            json={
                "action": "propose_new_tool",
                "current_capability": "persona_memory_recall",
                "current_version": "1.0.0",
                "candidate_ref": "pricing_run_analytics@1.0.0",
                "scope": {"tenant_id": "tenant-alpha", "persona_id": pid, "run_purpose": "daily_cycle"},
                "evidence_refs": [f"work_ref:wk-r16-seed-{sub_name}"],
                "expected_effect": "Round 16 pending sync protection replay",
                "expected_profile_revision": r2,
                "request_id": req_pr["request_id"],
                "governance_decision_id": dec_pr,
            },
        )
        assert rec_pr_resp.status_code == 201, rec_pr_resp.text
        rec_pr_id = str(rec_pr_resp.json()["recommendation_id"])

        orig_syncer = stack["profile_owner"]._gateway_syncer

        def _timeout_gw(_persona_dict: dict[str, Any], **_kw: Any) -> dict[str, Any]:
            raise TimeoutError(f"gateway_timeout_{sub_name}")

        stack["profile_owner"]._gateway_syncer = _timeout_gw
        ex_503 = stack["persona_client"].post(
            f"/api/personas/{pid}/tool-lifecycle/recommendations/{rec_pr_id}/execute",
            headers=mut_hdr,
            json={"decision_id": dec_pr, "request_id": req_pr["request_id"], "sync_now": True},
        )
        assert ex_503.status_code == 503, ex_503.text
        st_pend = stack["profile_owner"].get_profile_state(persona_id=pid, tenant_id="tenant-alpha")
        assert st_pend["active_revision"] == r2
        r3 = str(st_pend["pending_revision"] or "")
        assert r3 and r3 != r2
        rec_row = stack["persona_client"].get(
            f"/api/personas/{pid}/tool-lifecycle/recommendations/{rec_pr_id}",
            headers=read_hdr,
        ).json()
        assert rec_row["status"] == "applied_pending_sync"

        def _add_pending_p1_recs(count: int) -> list[str]:
            ids: list[str] = []
            for i in range(count):
                r = stack["persona_client"].post(
                    f"/api/personas/{pid}/tool-lifecycle/recommendations",
                    headers={**mut_hdr, "Idempotency-Key": f"r16-filler-{sub_name}-{i}"},
                    json={
                        "action": "propose_new_tool",
                        "current_capability": "persona_memory_recall",
                        "current_version": "1.0.0",
                        "candidate_ref": "research_run_backtest@1.0.0",
                        "scope": {"tenant_id": "tenant-alpha", "persona_id": pid, "run_purpose": "daily_cycle"},
                        "evidence_refs": [f"work_ref:wk-r16-fill-{sub_name}-{i}"],
                        "expected_effect": f"Distinct pending P1 filler #{i}",
                        "expected_profile_revision": r2,
                    },
                )
                assert r.status_code == 201, r.text
                assert r.json()["status"] == "pending_p1_request"
                ids.append(str(r.json()["recommendation_id"]))
            return ids

        def _refused_md_receipts() -> dict[str, Any]:
            return {
                "receipts": [
                    _make_p3a_receipt(
                        persona_id=pid,
                        tenant_id="tenant-alpha",
                        source_event_id=f"ev-r16-md-ref-{sub_name}-{i}",
                        attempt_id=f"att-r16-md-ref-{sub_name}-{i}",
                        work_ref=f"wk-r16-md-ref-{sub_name}-{i}",
                        tool_id="market_data_get_snapshot",
                        tool_version="1.0.0",
                        outcome="refused",
                        reason="denied",
                        status_code=403,
                        profile_revision=r2,
                    )
                    for i in (1, 2)
                ]
            }

        return {
            "stack": stack,
            "pid": pid,
            "mut_hdr": mut_hdr,
            "read_hdr": read_hdr,
            "r2": r2,
            "r3": r3,
            "rec_pr_id": rec_pr_id,
            "orig_syncer": orig_syncer,
            "add_pending_p1_recs": _add_pending_p1_recs,
            "refused_md_receipts": _refused_md_receipts,
        }

    # Subcase 1A(i): Exact Codex sequence — 49 pending_p1_request + oldest applied_pending_sync r3 (50 total).
    # Gateway recovers first, then 2 refused market_data_get_snapshot receipts + 2x retry-pending must NOT evict r3
    # and must converge to active=r3, pending=None.
    ctx_a1 = _setup_r2_and_pending_r3("s1a_recover_first")
    ctx_a1["add_pending_p1_recs"](49)
    st_a1_pre = ctx_a1["stack"]["profile_owner"].get_profile_state(
        persona_id=ctx_a1["pid"], tenant_id="tenant-alpha"
    )
    assert len(st_a1_pre["lifecycle_recommendations"]) == MAX_LIFECYCLE_RECOMMENDATIONS_PER_PERSONA

    spy_a1: list[dict[str, Any]] = []
    orig_prod_a1 = ctx_a1["stack"]["lifecycle_owner"].produce_recommendations_from_measurements

    def _spy_prod_a1(**kw: Any) -> dict[str, Any]:
        out = orig_prod_a1(**kw)
        spy_a1.append(out)
        return out

    monkeypatch.setattr(ctx_a1["stack"]["lifecycle_owner"], "produce_recommendations_from_measurements", _spy_prod_a1)
    ctx_a1["stack"]["profile_owner"]._gateway_syncer = ctx_a1["orig_syncer"]

    ing_a1 = ctx_a1["stack"]["persona_client"].post(
        f"/api/personas/{ctx_a1['pid']}/tool-measurements/receipts",
        headers={**ctx_a1["mut_hdr"], "Idempotency-Key": "r16-s1a1-ing"},
        json=ctx_a1["refused_md_receipts"](),
    )
    assert ing_a1.status_code == 201, ing_a1.text
    for idx in (1, 2):
        rp = ctx_a1["stack"]["persona_client"].post(
            f"/api/personas/{ctx_a1['pid']}/tool-capability-requests/retry-pending",
            headers=ctx_a1["mut_hdr"],
        )
        assert rp.status_code == 200, (idx, rp.text)
    st_a1_fin = ctx_a1["stack"]["profile_owner"].get_profile_state(
        persona_id=ctx_a1["pid"], tenant_id="tenant-alpha"
    )
    assert st_a1_fin["active_revision"] == ctx_a1["r3"]
    assert st_a1_fin["pending_revision"] is None
    assert len(st_a1_fin["lifecycle_recommendations"]) == MAX_LIFECYCLE_RECOMMENDATIONS_PER_PERSONA
    # During the initial 50/50 non-evictable call, producer reported capacity_exhausted truthfully (not produced=1),
    # protected applied_pending_sync r3 until it executed, and only after r3 became terminal/executed did the
    # subsequent retry-pending produce the revoke recommendation into the freed slot.
    assert any(
        out["status"] == "capacity_exhausted"
        and out["produced_count"] == 0
        and out["replayed_count"] == 0
        and out["skipped_capacity_count"] == 1
        for out in spy_a1
    ), spy_a1
    assert any(
        r.get("current_capability") == "market_data_get_snapshot" and r.get("action") == "revoke"
        for r in st_a1_fin["lifecycle_recommendations"]
    )

    # Subcase 1A(ii): Receipts arrive while Gateway is STILL down — r3 applied_pending_sync is preserved,
    # producer reports capacity_exhausted (produced=0, replayed=0, skipped=1), then Gateway recovery converges to r3.
    ctx_a2 = _setup_r2_and_pending_r3("s1a_down_first")
    ctx_a2["add_pending_p1_recs"](49)
    spy_a2: list[dict[str, Any]] = []
    orig_prod_a2 = ctx_a2["stack"]["lifecycle_owner"].produce_recommendations_from_measurements

    def _spy_prod_a2(**kw: Any) -> dict[str, Any]:
        out = orig_prod_a2(**kw)
        spy_a2.append(out)
        return out

    monkeypatch.setattr(ctx_a2["stack"]["lifecycle_owner"], "produce_recommendations_from_measurements", _spy_prod_a2)
    ing_a2 = ctx_a2["stack"]["persona_client"].post(
        f"/api/personas/{ctx_a2['pid']}/tool-measurements/receipts",
        headers={**ctx_a2["mut_hdr"], "Idempotency-Key": "r16-s1a2-ing"},
        json=ctx_a2["refused_md_receipts"](),
    )
    assert ing_a2.status_code == 201, ing_a2.text
    assert spy_a2 and spy_a2[0]["status"] == "capacity_exhausted"
    assert spy_a2[0]["reason"] == "lifecycle_recommendation_capacity_exhausted"
    assert spy_a2[0]["produced_count"] == 0
    assert spy_a2[0]["replayed_count"] == 0
    assert spy_a2[0]["skipped_capacity_count"] == 1
    st_a2_mid = ctx_a2["stack"]["profile_owner"].get_profile_state(
        persona_id=ctx_a2["pid"], tenant_id="tenant-alpha"
    )
    assert len(st_a2_mid["lifecycle_recommendations"]) == MAX_LIFECYCLE_RECOMMENDATIONS_PER_PERSONA
    assert any(
        r["recommendation_id"] == ctx_a2["rec_pr_id"] and r["status"] == "applied_pending_sync"
        for r in st_a2_mid["lifecycle_recommendations"]
    )
    ctx_a2["stack"]["profile_owner"]._gateway_syncer = ctx_a2["orig_syncer"]
    for _ in (1, 2):
        rp_a2 = ctx_a2["stack"]["persona_client"].post(
            f"/api/personas/{ctx_a2['pid']}/tool-capability-requests/retry-pending",
            headers=ctx_a2["mut_hdr"],
        )
        assert rp_a2.status_code == 200, rp_a2.text
    st_a2_fin = ctx_a2["stack"]["profile_owner"].get_profile_state(
        persona_id=ctx_a2["pid"], tenant_id="tenant-alpha"
    )
    assert st_a2_fin["active_revision"] == ctx_a2["r3"]
    assert st_a2_fin["pending_revision"] is None
    assert len(st_a2_fin["lifecycle_recommendations"]) <= MAX_LIFECYCLE_RECOMMENDATIONS_PER_PERSONA

    # Control group: 48 pending_p1_request + 1 applied_pending_sync r3 (49 total) also advances to r3.
    ctx_ctrl = _setup_r2_and_pending_r3("s1a_ctrl_48")
    ctx_ctrl["add_pending_p1_recs"](48)
    ctx_ctrl["stack"]["profile_owner"]._gateway_syncer = ctx_ctrl["orig_syncer"]
    ing_ctrl = ctx_ctrl["stack"]["persona_client"].post(
        f"/api/personas/{ctx_ctrl['pid']}/tool-measurements/receipts",
        headers={**ctx_ctrl["mut_hdr"], "Idempotency-Key": "r16-ctrl-ing"},
        json=ctx_ctrl["refused_md_receipts"](),
    )
    assert ing_ctrl.status_code == 201, ing_ctrl.text
    for _ in (1, 2):
        assert ctx_ctrl["stack"]["persona_client"].post(
            f"/api/personas/{ctx_ctrl['pid']}/tool-capability-requests/retry-pending",
            headers=ctx_ctrl["mut_hdr"],
        ).status_code == 200
    st_ctrl_fin = ctx_ctrl["stack"]["profile_owner"].get_profile_state(
        persona_id=ctx_ctrl["pid"], tenant_id="tenant-alpha"
    )
    assert st_ctrl_fin["active_revision"] == ctx_ctrl["r3"]
    assert st_ctrl_fin["pending_revision"] is None
    assert len(st_ctrl_fin["lifecycle_recommendations"]) == MAX_LIFECYCLE_RECOMMENDATIONS_PER_PERSONA

    # Subcase 1B: 50 non-terminal pending_p1_request + 2 successful persona_memory_recall receipts
    # (original send + dedup retry). Producer must report produced=0, replayed=0, skipped_capacity=1 both times,
    # persisted auto recs == 0, direct 51st POST -> 409, replay of existing rec -> 200.
    sub_b = tmp_path / "s1b_full_auto"
    sub_b.mkdir(parents=True, exist_ok=True)
    stack_b = _build_stack(sub_b, monkeypatch, clock=[_t0()])
    pid_b = "persona-p03-r16-s1b"
    stack_b["seed_persona"](pid_b, "tenant-alpha")
    admin_b = _mint_jwt(sub="persona-admin-r16b", roles=["persona.admin"], tenant_id="tenant-alpha")
    mut_b = {"Authorization": f"Bearer {admin_b}", "X-Tenant-Id": "tenant-alpha"}
    r1_b = stack_b["persona_client"].get(f"/api/personas/{pid_b}/tool-profile", headers=mut_b).json()["active_revision"]

    filler_ids_b: list[str] = []
    for i in range(MAX_LIFECYCLE_RECOMMENDATIONS_PER_PERSONA):
        resp_f = stack_b["persona_client"].post(
            f"/api/personas/{pid_b}/tool-lifecycle/recommendations",
            headers={**mut_b, "Idempotency-Key": f"r16-b-fill-{i}"},
            json={
                "action": "propose_new_tool",
                "current_capability": "persona_memory_recall",
                "current_version": "1.0.0",
                "candidate_ref": "research_run_backtest@1.0.0",
                "scope": {"tenant_id": "tenant-alpha", "persona_id": pid_b, "run_purpose": "daily_cycle"},
                "evidence_refs": [f"work_ref:wk-r16-b-fill-{i}"],
                "expected_effect": f"Full queue filler #{i}",
                "expected_profile_revision": r1_b,
            },
        )
        assert resp_f.status_code == 201, resp_f.text
        filler_ids_b.append(str(resp_f.json()["recommendation_id"]))

    # Direct 51st new POST -> 409 lifecycle_recommendation_capacity_exhausted.
    over_cap = stack_b["persona_client"].post(
        f"/api/personas/{pid_b}/tool-lifecycle/recommendations",
        headers={**mut_b, "Idempotency-Key": "r16-b-overflow"},
        json={
            "action": "retain",
            "current_capability": "persona_memory_recall",
            "current_version": "1.0.0",
            "scope": {"tenant_id": "tenant-alpha", "persona_id": pid_b, "run_purpose": "daily_cycle"},
            "evidence_refs": ["work_ref:wk-r16-b-overflow"],
            "expected_effect": "Should fail closed at 50 non-terminal cap",
            "expected_profile_revision": r1_b,
            "observed_work_count": 2,
        },
    )
    assert over_cap.status_code == 409, over_cap.text
    assert over_cap.json()["detail"]["reason"] == "lifecycle_recommendation_capacity_exhausted"
    assert over_cap.json()["detail"]["capacity_limit"] == MAX_LIFECYCLE_RECOMMENDATIONS_PER_PERSONA
    assert over_cap.json()["detail"]["grant_mutated"] is False

    # Replaying an existing rec at 50/50 capacity still returns 200 idempotent replay!
    replay_existing = stack_b["persona_client"].post(
        f"/api/personas/{pid_b}/tool-lifecycle/recommendations",
        headers={**mut_b, "Idempotency-Key": "r16-b-fill-0"},
        json={
            "action": "propose_new_tool",
            "current_capability": "persona_memory_recall",
            "current_version": "1.0.0",
            "candidate_ref": "research_run_backtest@1.0.0",
            "scope": {"tenant_id": "tenant-alpha", "persona_id": pid_b, "run_purpose": "daily_cycle"},
            "evidence_refs": ["work_ref:wk-r16-b-fill-0"],
            "expected_effect": "Full queue filler #0",
            "expected_profile_revision": r1_b,
        },
    )
    assert replay_existing.status_code == 200, replay_existing.text
    assert replay_existing.json()["idempotent_replay"] is True

    spy_b: list[dict[str, Any]] = []
    orig_prod_b = stack_b["lifecycle_owner"].produce_recommendations_from_measurements

    def _spy_prod_b(**kw: Any) -> dict[str, Any]:
        out = orig_prod_b(**kw)
        spy_b.append(out)
        return out

    monkeypatch.setattr(stack_b["lifecycle_owner"], "produce_recommendations_from_measurements", _spy_prod_b)
    ok_payload_b = {
        "receipts": [
            _make_p3a_receipt(
                persona_id=pid_b,
                tenant_id="tenant-alpha",
                source_event_id=f"ev-r16-b-ok-{i}",
                attempt_id=f"att-r16-b-ok-{i}",
                work_ref=f"wk-r16-b-ok-{i}",
                tool_id="persona_memory_recall",
                tool_version="1.0.0",
                outcome="ok",
                profile_revision=r1_b,
            )
            for i in (1, 2)
        ]
    }
    first_send = stack_b["persona_client"].post(
        f"/api/personas/{pid_b}/tool-measurements/receipts",
        headers={**mut_b, "Idempotency-Key": "r16-b-send-1"},
        json=ok_payload_b,
    )
    assert first_send.status_code == 201, first_send.text
    dedup_send = stack_b["persona_client"].post(
        f"/api/personas/{pid_b}/tool-measurements/receipts",
        headers={**mut_b, "Idempotency-Key": "r16-b-send-2"},
        json=ok_payload_b,
    )
    assert dedup_send.status_code == 200 and dedup_send.json()["deduplicated"] == 2, dedup_send.text

    assert len(spy_b) >= 2
    for out in spy_b:
        assert out["status"] == "capacity_exhausted", out
        assert out["reason"] == "lifecycle_recommendation_capacity_exhausted", out
        assert out["produced_count"] == 0, out
        assert out["replayed_count"] == 0, out
        assert out["skipped_capacity_count"] == 1, out
        assert out["produced"] == []
        assert out["replayed"] == []

    st_b_fin = stack_b["profile_owner"].get_profile_state(persona_id=pid_b, tenant_id="tenant-alpha")
    recs_b = st_b_fin["lifecycle_recommendations"]
    assert len(recs_b) == MAX_LIFECYCLE_RECOMMENDATIONS_PER_PERSONA
    assert [r["recommendation_id"] for r in recs_b] == filler_ids_b
    assert [r for r in recs_b if r["status"] == "retained"] == []


def test_p03_round16_propose_and_replace_resolve_p1_decision_id_safely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #9114 round-16 AC2: resolve omitted governance_decision_id from same-tenant same-persona P1 binding."""
    from services.governance.approval_authority import ApprovalUnavailable

    def _new_ctx(sub_name: str) -> dict[str, Any]:
        sub_dir = tmp_path / sub_name
        sub_dir.mkdir(parents=True, exist_ok=True)
        now_box = [_t0()]
        stack = _build_stack(sub_dir, monkeypatch, clock=now_box)
        pid = f"persona-p03-r16-req-{sub_name.replace('_', '-')}"
        stack["seed_persona"](pid, "tenant-alpha")
        admin_tok = _mint_jwt(sub="persona-admin-r16r", roles=["persona.admin"], tenant_id="tenant-alpha")
        approver_tok = _mint_jwt(
            sub="gov-approver-r16r",
            roles=["risk_owner", "governance_committee"],
            tenant_id="tenant-alpha",
        )
        reader_tok = _mint_jwt(sub="auditor-r16r", roles=["viewer"], tenant_id="tenant-alpha")
        mut_hdr = {"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha"}
        read_hdr = {"Authorization": f"Bearer {reader_tok}", "X-Tenant-Id": "tenant-alpha"}
        app_hdr = {"Authorization": f"Bearer {approver_tok}"}
        r1 = stack["persona_client"].get(f"/api/personas/{pid}/tool-profile", headers=read_hdr).json()["active_revision"]

        def _create_tcr(tool_name: str, idem: str) -> dict[str, Any]:
            body = stack["make_tcr_body"](
                persona_id=pid,
                tenant_id="tenant-alpha",
                tool_name=tool_name,
                tool_version="1.0.0",
                dcs=["market_daily", "governed_research"],
                idem_suffix=idem,
            )
            r = stack["persona_client"].post(
                f"/api/personas/{pid}/tool-capability-requests",
                headers={**mut_hdr, "Idempotency-Key": idem},
                json=body,
            )
            assert r.status_code in (200, 201), r.text
            return r.json()

        def _decide_tcr(
            req_obj: dict[str, Any],
            *,
            outcome: str,
            tool_name: str,
            schema_digest: str,
            server_id: str,
            decision_kind: str = "tool_use_grant",
            extra_grant_scope: dict[str, Any] | None = None,
            idem: str,
        ) -> None:
            dec_id = str(req_obj["governance_decision_id"])
            dec_ver = stack["gov_store"].get(dec_id).version
            payload: dict[str, Any] = {
                "expected_version": dec_ver,
                "actor_id": "gov-approver-r16r",
                "actor_role": "risk_owner",
                "outcome": outcome,
                "rationale": f"round-16 {outcome} {idem}",
                "expires_at": (now_box[0] + timedelta(hours=4)).isoformat().replace("+00:00", "Z"),
            }
            if outcome == "approved":
                payload["grant_scope"] = {
                    "decision_kind": decision_kind,
                    "tenant_id": "tenant-alpha",
                    "persona_id": pid,
                    "request_id": req_obj["request_id"],
                    "request_version": str(req_obj["version"]),
                    "content_digest": req_obj["content_digest"],
                    "run_purpose": "daily_cycle",
                    "granted_tools": [tool_name],
                    "tool_version": "1.0.0",
                    "schema_digest": schema_digest,
                    "server_id": server_id,
                    "data_classes": ["market_daily", "governed_research"],
                    "read_write_behavior": "read_only",
                    **(extra_grant_scope or {}),
                }
            r = stack["gov_client"].post(
                f"/api/governance/approvals/{dec_id}/decide",
                headers={**app_hdr, "Idempotency-Key": idem},
                json=payload,
            )
            assert r.status_code == 200, r.text

        return {
            "stack": stack,
            "pid": pid,
            "r1": r1,
            "mut_hdr": mut_hdr,
            "read_hdr": read_hdr,
            "create_tcr": _create_tcr,
            "decide_tcr": _decide_tcr,
            "now_box": now_box,
        }

    # Subcase 2A & 2B: request_id-only propose_new_tool (governance_decision_id omitted) vs both-IDs control,
    # for both approved (-> executed/r2) and rejected (-> rejected/r1).
    for outcome in ("approved", "rejected"):
        for pass_dec_id in (False, True):
            label = f"2ab_{outcome}_{'ctrl' if pass_dec_id else 'omitted'}"
            ctx = _new_ctx(label)
            req_obj = ctx["create_tcr"]("pricing_run_analytics", f"tcr-{label}")
            dec_id = str(req_obj["governance_decision_id"])
            rec_body: dict[str, Any] = {
                "action": "propose_new_tool",
                "current_capability": "persona_memory_recall",
                "current_version": "1.0.0",
                "candidate_ref": "pricing_run_analytics@1.0.0",
                "scope": {"tenant_id": "tenant-alpha", "persona_id": ctx["pid"], "run_purpose": "daily_cycle"},
                "evidence_refs": [f"work_ref:wk-{label}"],
                "expected_effect": f"Round 16 {label}",
                "expected_profile_revision": ctx["r1"],
                "request_id": req_obj["request_id"],
            }
            if pass_dec_id:
                rec_body["governance_decision_id"] = dec_id
            sub_r = ctx["stack"]["persona_client"].post(
                f"/api/personas/{ctx['pid']}/tool-lifecycle/recommendations",
                headers={**ctx["mut_hdr"], "Idempotency-Key": f"idem-{label}"},
                json=rec_body,
            )
            assert sub_r.status_code == 201, sub_r.text
            rec_id = str(sub_r.json()["recommendation_id"])
            assert sub_r.json()["status"] == "pending_governance_decision"
            if not pass_dec_id:
                assert sub_r.json()["governance_decision_id"] is None

            ctx["decide_tcr"](
                req_obj,
                outcome=outcome,
                tool_name="pricing_run_analytics",
                schema_digest=PRICING_ANALYTICS_SCHEMA_DIGEST,
                server_id=PRICING_ANALYTICS_MCP_SERVER_ID,
                idem=f"dec-{label}",
            )

            rp = ctx["stack"]["persona_client"].post(
                f"/api/personas/{ctx['pid']}/tool-capability-requests/retry-pending",
                headers=ctx["mut_hdr"],
            )
            assert rp.status_code == 200, rp.text
            re1 = ctx["stack"]["persona_client"].post(
                f"/api/personas/{ctx['pid']}/tool-lifecycle/recommendations/reconcile",
                headers=ctx["mut_hdr"],
                json={},
            )
            assert re1.status_code == 200, re1.text
            re2 = ctx["stack"]["persona_client"].post(
                f"/api/personas/{ctx['pid']}/tool-lifecycle/recommendations/reconcile",
                headers=ctx["mut_hdr"],
                json={},
            )
            assert re2.status_code == 200, re2.text

            got_rec = ctx["stack"]["persona_client"].get(
                f"/api/personas/{ctx['pid']}/tool-lifecycle/recommendations/{rec_id}",
                headers=ctx["read_hdr"],
            ).json()
            prof = ctx["stack"]["persona_client"].get(
                f"/api/personas/{ctx['pid']}/tool-profile",
                headers=ctx["read_hdr"],
            ).json()
            assert got_rec["governance_decision_id"] == dec_id
            if outcome == "approved":
                assert got_rec["status"] == "executed"
                assert got_rec["grant_mutated"] is True
                assert prof["active_revision"] != ctx["r1"]
                assert "pricing_run_analytics" in prof["active_grants"]
            else:
                assert got_rec["status"] == "rejected"
                assert got_rec["grant_mutated"] is False
                assert prof["active_revision"] == ctx["r1"]
                assert "pricing_run_analytics" not in prof["active_grants"]

            # Re-POSTing the identical original request returns HTTP 200 idempotent replay (never 409 conflict).
            replay_r = ctx["stack"]["persona_client"].post(
                f"/api/personas/{ctx['pid']}/tool-lifecycle/recommendations",
                headers={**ctx["mut_hdr"], "Idempotency-Key": f"idem-{label}"},
                json=rec_body,
            )
            assert replay_r.status_code == 200, replay_r.text
            assert replay_r.json()["idempotent_replay"] is True
            assert replay_r.json()["status"] == got_rec["status"]

    # Subcase 2C: Late P1 delivery binding (Governance down during P1 creation -> 503 governance_unavailable with
    # persisted pending P1 record -> reconcile fails closed / awaiting_governance_decision_id when unpopulated
    # -> Governance recovers -> retry-pending delivers P1 & binds canonical_req_dec -> approve -> reconcile executes r2).
    ctx_c = _new_ctx("2c_late_p1_bind")
    orig_proposer = ctx_c["stack"]["profile_owner"].requests.send_governance

    def _down_proposer(_payload: dict[str, Any]) -> dict[str, Any]:
        raise ApprovalUnavailable("gov_down_during_tcr_create")

    ctx_c["stack"]["profile_owner"].requests.send_governance = _down_proposer
    tcr_down_body = ctx_c["stack"]["make_tcr_body"](
        persona_id=ctx_c["pid"],
        tenant_id="tenant-alpha",
        tool_name="pricing_run_analytics",
        tool_version="1.0.0",
        dcs=["market_daily", "governed_research"],
        idem_suffix="tcr-2c-late",
    )
    r_down = ctx_c["stack"]["persona_client"].post(
        f"/api/personas/{ctx_c['pid']}/tool-capability-requests",
        headers={**ctx_c["mut_hdr"], "Idempotency-Key": "tcr-2c-late"},
        json=tcr_down_body,
    )
    assert r_down.status_code == 503, r_down.text
    assert r_down.json()["detail"]["reason"] == "governance_unavailable"
    listed_c = ctx_c["stack"]["persona_client"].get(
        f"/api/personas/{ctx_c['pid']}/tool-capability-requests",
        headers=ctx_c["read_hdr"],
    )
    assert listed_c.status_code == 200, listed_c.text
    req_items_c = listed_c.json().get("items") or listed_c.json().get("requests") or []
    assert len(req_items_c) == 1
    req_c = req_items_c[0]
    assert req_c["governance_delivery_status"] == "pending"

    sub_c = ctx_c["stack"]["persona_client"].post(
        f"/api/personas/{ctx_c['pid']}/tool-lifecycle/recommendations",
        headers={**ctx_c["mut_hdr"], "Idempotency-Key": "idem-2c-late"},
        json={
            "action": "propose_new_tool",
            "current_capability": "persona_memory_recall",
            "current_version": "1.0.0",
            "candidate_ref": "pricing_run_analytics@1.0.0",
            "scope": {"tenant_id": "tenant-alpha", "persona_id": ctx_c["pid"], "run_purpose": "daily_cycle"},
            "evidence_refs": ["work_ref:wk-2c-late"],
            "expected_effect": "Late P1 binding test",
            "expected_profile_revision": ctx_c["r1"],
            "request_id": req_c["request_id"],
        },
    )
    assert sub_c.status_code == 201, sub_c.text
    rec_c_id = str(sub_c.json()["recommendation_id"])

    # While Governance has not yet received the proposal, reconcile returns retryable_error and does not mutate grants.
    re_retry = ctx_c["stack"]["persona_client"].post(
        f"/api/personas/{ctx_c['pid']}/tool-lifecycle/recommendations/reconcile",
        headers=ctx_c["mut_hdr"],
        json={},
    )
    assert re_retry.status_code == 200, re_retry.text
    row_retry = next(r for r in re_retry.json()["results"] if r["recommendation_id"] == rec_c_id)
    assert row_retry["outcome"] == "retryable_error", row_retry
    assert row_retry["grant_mutated"] is False
    assert ctx_c["stack"]["persona_client"].get(
        f"/api/personas/{ctx_c['pid']}/tool-profile",
        headers=ctx_c["read_hdr"],
    ).json()["active_revision"] == ctx_c["r1"]

    # When the stored P1 request has an unpopulated governance_decision_id, reconcile returns awaiting_governance_decision_id.
    orig_req_get_c = ctx_c["stack"]["lifecycle_owner"].requests.get

    def _unpopulated_dec_get(**kw: Any) -> dict[str, Any]:
        return {**orig_req_get_c(**kw), "governance_decision_id": None}

    ctx_c["stack"]["lifecycle_owner"].requests.get = _unpopulated_dec_get
    re_wait = ctx_c["stack"]["persona_client"].post(
        f"/api/personas/{ctx_c['pid']}/tool-lifecycle/recommendations/reconcile",
        headers=ctx_c["mut_hdr"],
        json={},
    )
    ctx_c["stack"]["lifecycle_owner"].requests.get = orig_req_get_c
    assert re_wait.status_code == 200, re_wait.text
    row_wait = next(r for r in re_wait.json()["results"] if r["recommendation_id"] == rec_c_id)
    assert row_wait["outcome"] == "awaiting_governance_decision_id", row_wait
    assert row_wait["grant_mutated"] is False

    # Governance recovers -> retry-pending delivers the pending P1 proposal -> approve -> reconcile executes r2.
    ctx_c["stack"]["profile_owner"].requests.send_governance = orig_proposer
    assert ctx_c["stack"]["persona_client"].post(
        f"/api/personas/{ctx_c['pid']}/tool-capability-requests/retry-pending",
        headers=ctx_c["mut_hdr"],
    ).status_code == 200
    req_c_bound = ctx_c["stack"]["persona_client"].get(
        f"/api/personas/{ctx_c['pid']}/tool-capability-requests/{req_c['request_id']}",
        headers=ctx_c["read_hdr"],
    ).json()
    assert req_c_bound["governance_decision_id"]
    ctx_c["decide_tcr"](
        req_c_bound,
        outcome="approved",
        tool_name="pricing_run_analytics",
        schema_digest=PRICING_ANALYTICS_SCHEMA_DIGEST,
        server_id=PRICING_ANALYTICS_MCP_SERVER_ID,
        idem="dec-2c-late",
    )
    re_done = ctx_c["stack"]["persona_client"].post(
        f"/api/personas/{ctx_c['pid']}/tool-lifecycle/recommendations/reconcile",
        headers=ctx_c["mut_hdr"],
        json={},
    )
    assert re_done.status_code == 200, re_done.text
    got_c = ctx_c["stack"]["persona_client"].get(
        f"/api/personas/{ctx_c['pid']}/tool-lifecycle/recommendations/{rec_c_id}",
        headers=ctx_c["read_hdr"],
    ).json()
    assert got_c["status"] == "executed"
    assert got_c["governance_decision_id"] == req_c_bound["governance_decision_id"]
    prof_c = ctx_c["stack"]["persona_client"].get(
        f"/api/personas/{ctx_c['pid']}/tool-profile",
        headers=ctx_c["read_hdr"],
    ).json()
    assert "pricing_run_analytics" in prof_c["active_grants"]

    # Subcase 2D: Mismatch refusal, cross-persona/cross-tenant isolation, and replace canary gate with request_id only.
    ctx_d = _new_ctx("2d_guards_and_replace")
    ctx_d["stack"]["seed_persona"]("persona-p03-r16-other", "tenant-alpha")
    req_other = ctx_d["stack"]["persona_client"].post(
        "/api/personas/persona-p03-r16-other/tool-capability-requests",
        headers={**ctx_d["mut_hdr"], "Idempotency-Key": "tcr-2d-other"},
        json=ctx_d["stack"]["make_tcr_body"](
            persona_id="persona-p03-r16-other",
            tenant_id="tenant-alpha",
            tool_name="pricing_run_analytics",
            tool_version="1.0.0",
            dcs=["market_daily", "governed_research"],
            idem_suffix="2d-other",
        ),
    )
    assert req_other.status_code in (200, 201), req_other.text
    cross_sub = ctx_d["stack"]["persona_client"].post(
        f"/api/personas/{ctx_d['pid']}/tool-lifecycle/recommendations",
        headers={**ctx_d["mut_hdr"], "Idempotency-Key": "idem-2d-cross"},
        json={
            "action": "propose_new_tool",
            "current_capability": "persona_memory_recall",
            "current_version": "1.0.0",
            "candidate_ref": "pricing_run_analytics@1.0.0",
            "scope": {"tenant_id": "tenant-alpha", "persona_id": ctx_d["pid"], "run_purpose": "daily_cycle"},
            "evidence_refs": ["work_ref:wk-2d-cross"],
            "expected_effect": "Cross-persona request must be rejected",
            "expected_profile_revision": ctx_d["r1"],
            "request_id": req_other.json()["request_id"],
        },
    )
    assert cross_sub.status_code == 404, cross_sub.text
    assert cross_sub.json()["detail"]["reason"] == "linked_request_not_found"

    # Mismatched explicit governance_decision_id on submit -> 422.
    req_d1 = ctx_d["create_tcr"]("pricing_run_analytics", "tcr-2d-mismatch")
    mismatch_sub = ctx_d["stack"]["persona_client"].post(
        f"/api/personas/{ctx_d['pid']}/tool-lifecycle/recommendations",
        headers={**ctx_d["mut_hdr"], "Idempotency-Key": "idem-2d-mismatch"},
        json={
            "action": "propose_new_tool",
            "current_capability": "persona_memory_recall",
            "current_version": "1.0.0",
            "candidate_ref": "pricing_run_analytics@1.0.0",
            "scope": {"tenant_id": "tenant-alpha", "persona_id": ctx_d["pid"], "run_purpose": "daily_cycle"},
            "evidence_refs": ["work_ref:wk-2d-mismatch"],
            "expected_effect": "Mismatch must fail closed",
            "expected_profile_revision": ctx_d["r1"],
            "request_id": req_d1["request_id"],
            "governance_decision_id": req_other.json()["governance_decision_id"],
        },
    )
    assert mismatch_sub.status_code == 422, mismatch_sub.text
    assert mismatch_sub.json()["detail"]["reason"] == "decision_request_binding_mismatch"

    # Defense-in-depth during reconcile: if a stored rec has mismatched dec_id, reconcile refuses to mutate.
    # Also verify cross-persona request injected by a misbehaving fake reader is ignored (awaiting_governance_decision_id).
    fake_bad_rec = ctx_d["stack"]["persona_client"].post(
        f"/api/personas/{ctx_d['pid']}/tool-lifecycle/recommendations",
        headers={**ctx_d["mut_hdr"], "Idempotency-Key": "idem-2d-stored-bad"},
        json={
            "action": "propose_new_tool",
            "current_capability": "persona_memory_recall",
            "current_version": "1.0.0",
            "candidate_ref": "pricing_run_analytics@1.0.0",
            "scope": {"tenant_id": "tenant-alpha", "persona_id": ctx_d["pid"], "run_purpose": "daily_cycle"},
            "evidence_refs": ["work_ref:wk-2d-stored-bad"],
            "expected_effect": "Stored bad binding guard",
            "expected_profile_revision": ctx_d["r1"],
            "request_id": req_d1["request_id"],
        },
    )
    assert fake_bad_rec.status_code == 201, fake_bad_rec.text
    fake_bad_id = str(fake_bad_rec.json()["recommendation_id"])
    orig_req_get = ctx_d["stack"]["lifecycle_owner"].requests.get

    def _spoofed_other_tenant_get(**kw: Any) -> dict[str, Any]:
        rec_raw = orig_req_get(**kw)
        return {**rec_raw, "tenant_id": "tenant-other"}

    ctx_d["stack"]["lifecycle_owner"].requests.get = _spoofed_other_tenant_get
    re_spoof = ctx_d["stack"]["persona_client"].post(
        f"/api/personas/{ctx_d['pid']}/tool-lifecycle/recommendations/reconcile",
        headers=ctx_d["mut_hdr"],
        json={"recommendation_id": fake_bad_id},
    )
    ctx_d["stack"]["lifecycle_owner"].requests.get = orig_req_get
    assert re_spoof.status_code == 200, re_spoof.text
    assert re_spoof.json()["results"][0]["outcome"] == "awaiting_governance_decision_id"
    assert re_spoof.json()["results"][0]["grant_mutated"] is False

    # Explicit mismatch check during reconcile: if a stored rec carries a different governance_decision_id
    # than the P1 request's canonical_req_dec, reconcile rejects it with decision_request_binding_mismatch.
    def _mismatch_dec_get(**kw: Any) -> dict[str, Any]:
        return {**orig_req_get(**kw), "governance_decision_id": "dec-other-mismatch"}

    ctx_d["stack"]["lifecycle_owner"].requests.get = _mismatch_dec_get
    mismatch_stored_ok, _ = ctx_d["stack"]["persona_owner"].try_metadata_cas(
        ctx_d["pid"],
        guard=lambda _cur: True,
        metadata_updates=lambda cur: {
            "tool_profile_state": {
                **ctx_d["stack"]["profile_owner"]._ensure_state_dict(cur),
                "lifecycle_recommendations": [
                    {**r, "governance_decision_id": req_d1["governance_decision_id"]}
                    if r.get("recommendation_id") == fake_bad_id
                    else r
                    for r in (ctx_d["stack"]["profile_owner"]._ensure_state_dict(cur).get("lifecycle_recommendations") or [])
                ],
            }
        },
        actor_id="test-setup",
    )
    assert mismatch_stored_ok is True
    re_mismatch = ctx_d["stack"]["persona_client"].post(
        f"/api/personas/{ctx_d['pid']}/tool-lifecycle/recommendations/reconcile",
        headers=ctx_d["mut_hdr"],
        json={"recommendation_id": fake_bad_id},
    )
    ctx_d["stack"]["lifecycle_owner"].requests.get = orig_req_get
    assert re_mismatch.status_code == 200, re_mismatch.text
    assert re_mismatch.json()["results"][0]["outcome"] == "decision_request_binding_mismatch"
    assert re_mismatch.json()["results"][0]["reason"] == "decision_request_binding_mismatch"
    assert re_mismatch.json()["results"][0]["grant_mutated"] is False

    # Replace with request_id only: blocked_canary before passing canary, then replaced after canary + approve.
    sub_rep = tmp_path / "2d_replace_only"
    sub_rep.mkdir(parents=True, exist_ok=True)
    ctx_rep = _new_ctx("2d_replace_only")
    g_old = ctx_rep["stack"]["grant_tool_e2e"](
        persona_id=ctx_rep["pid"],
        tenant_id="tenant-alpha",
        tool_name="market_data_get_snapshot",
        tool_version="1.0.0",
        schema_digest=MARKET_DATA_SCHEMA_DIGEST,
        server_id=MARKET_DATA_MCP_SERVER_ID,
        idem_suffix="2d-rep-old",
    )
    r2_rep = str(g_old["revision_id"])
    req_rep = ctx_rep["create_tcr"]("pricing_run_analytics", "tcr-2d-rep")
    ctx_rep["decide_tcr"](
        req_rep,
        outcome="approved",
        tool_name="pricing_run_analytics",
        schema_digest=PRICING_ANALYTICS_SCHEMA_DIGEST,
        server_id=PRICING_ANALYTICS_MCP_SERVER_ID,
        decision_kind="tool_replace",
        extra_grant_scope={
            "replaces_tool": "market_data_get_snapshot",
            "replaces_version": "1.0.0",
            "replaces_decision_id": g_old["decision_id"],
        },
        idem="dec-2d-rep",
    )
    rec_rep = ctx_rep["stack"]["persona_client"].post(
        f"/api/personas/{ctx_rep['pid']}/tool-lifecycle/recommendations",
        headers={**ctx_rep["mut_hdr"], "Idempotency-Key": "idem-2d-rep"},
        json={
            "action": "replace",
            "current_capability": "market_data_get_snapshot",
            "current_version": "1.0.0",
            "candidate_ref": "pricing_run_analytics@1.0.0",
            "scope": {"tenant_id": "tenant-alpha", "persona_id": ctx_rep["pid"], "run_purpose": "daily_cycle"},
            "evidence_refs": ["work_ref:wk-2d-rep-1", "work_ref:wk-2d-rep-2"],
            "expected_effect": "Replace with request_id only",
            "expected_profile_revision": r2_rep,
            "observed_work_count": 2,
            "request_id": req_rep["request_id"],
        },
    )
    assert rec_rep.status_code == 201, rec_rep.text
    rec_rep_id = str(rec_rep.json()["recommendation_id"])
    re_blocked = ctx_rep["stack"]["persona_client"].post(
        f"/api/personas/{ctx_rep['pid']}/tool-lifecycle/recommendations/reconcile",
        headers=ctx_rep["mut_hdr"],
        json={"recommendation_id": rec_rep_id},
    )
    assert re_blocked.status_code == 200, re_blocked.text
    assert re_blocked.json()["results"][0]["outcome"] == "blocked_canary"
    assert re_blocked.json()["results"][0]["grant_mutated"] is False

    cur_pin = {
        "tool_id": "market_data_get_snapshot",
        "tool_version": "1.0.0",
        "schema_digest": MARKET_DATA_SCHEMA_DIGEST,
        "server_id": MARKET_DATA_MCP_SERVER_ID,
        "data_classes": ["market_daily", "governed_research"],
        "read_write_behavior": "read_only",
        "egress_endpoints": ["internal://source-api"],
    }
    cand_pin = {
        "tool_id": "pricing_run_analytics",
        "tool_version": "1.0.0",
        "schema_digest": PRICING_ANALYTICS_SCHEMA_DIGEST,
        "server_id": PRICING_ANALYTICS_MCP_SERVER_ID,
        "data_classes": ["market_daily", "governed_research"],
        "read_write_behavior": "read_only",
        "egress_endpoints": ["internal://source-api"],
    }
    canary_snap = {
        "effective_tools": ["market_data_get_snapshot", "pricing_run_analytics", "persona_memory_recall"],
        "tool_pins": {
            "market_data_get_snapshot": {"tool_version": "1.0.0"},
            "pricing_run_analytics": {"tool_version": "1.0.0"},
        },
        "profile_revision": r2_rep,
    }
    good_canary = run_replacement_canary_comparison(
        persona_id=ctx_rep["pid"],
        tenant_id="tenant-alpha",
        capability_snapshot=canary_snap,
        current_pin=cur_pin,
        candidate_pin=cand_pin,
        frozen_input={"symbols": ["2330.TW"], "as_of": "2026-12-01T08:00:00Z"},
        invoke_current=lambda _t, _i: {
            "outcome_category": "success",
            "receipt_ref": "rcpt-cur-r16",
            "replay_digest": "sha256:cur-r16",
            "cost": {"amount": 0.05, "currency": "USD", "billing_kind": "owner_metered", "source": "source_owner"},
        },
        invoke_candidate=lambda _t, _i: {
            "outcome_category": "success",
            "receipt_ref": "rcpt-cand-r16",
            "replay_digest": "sha256:cand-r16",
            "cost": {"amount": 0.02, "currency": "USD", "billing_kind": "owner_metered", "source": "research_owner"},
        },
        repeats=3,
    )
    assert ctx_rep["stack"]["persona_client"].post(
        f"/api/personas/{ctx_rep['pid']}/tool-lifecycle/recommendations/{rec_rep_id}/canary",
        headers=ctx_rep["mut_hdr"],
        json={"canary_result": good_canary},
    ).status_code == 200

    re_rep_ok = ctx_rep["stack"]["persona_client"].post(
        f"/api/personas/{ctx_rep['pid']}/tool-lifecycle/recommendations/reconcile",
        headers=ctx_rep["mut_hdr"],
        json={"recommendation_id": rec_rep_id},
    )
    assert re_rep_ok.status_code == 200, re_rep_ok.text
    assert re_rep_ok.json()["results"][0]["status"] == "replaced"
    got_rep = ctx_rep["stack"]["persona_client"].get(
        f"/api/personas/{ctx_rep['pid']}/tool-lifecycle/recommendations/{rec_rep_id}",
        headers=ctx_rep["read_hdr"],
    ).json()
    assert got_rep["status"] == "replaced"
    assert got_rep["governance_decision_id"] == req_rep["governance_decision_id"]
    prof_rep = ctx_rep["stack"]["persona_client"].get(
        f"/api/personas/{ctx_rep['pid']}/tool-profile",
        headers=ctx_rep["read_hdr"],
    ).json()
    assert "pricing_run_analytics" in prof_rep["active_grants"]
    assert "market_data_get_snapshot" not in prof_rep["active_grants"]


def test_p03_round17_prefixed_work_ref_isolation_across_orders_and_hash_seeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 17 AC1 regression: raw and typed-prefixed evidence refs stay isolated across orders & hash seeds."""
    import os

    def _run_prefixed_work_ref_batch(
        sub_tmp: Path,
        mp: pytest.MonkeyPatch,
        *,
        pid: str,
        order_name: str,
        order_indices: tuple[int, int, int, int],
    ) -> dict[str, Any]:
        stack = _build_stack(sub_tmp, mp)
        stack["seed_persona"](pid, "tenant-alpha")
        admin_tok = _mint_jwt(sub="persona-admin-1", roles=["persona.admin"], tenant_id="tenant-alpha")
        reader_tok = _mint_jwt(sub="auditor-1", roles=["viewer"], tenant_id="tenant-alpha")
        mut_hdr = {"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha"}
        read_hdr = {"Authorization": f"Bearer {reader_tok}", "X-Tenant-Id": "tenant-alpha"}
        prof = stack["persona_client"].get(f"/api/personas/{pid}/tool-profile", headers=read_hdr).json()
        rev_id = prof["active_revision"]

        base_receipts = [
            _make_p3a_receipt(
                persona_id=pid,
                tenant_id="tenant-alpha",
                source_event_id=f"ev-{order_name}-mem-a",
                attempt_id=f"att-{order_name}-mem-a",
                work_ref="wa",
                tool_id="persona_memory_recall",
                tool_version="1.0.0",
                outcome="ok",
                profile_revision=rev_id,
            ),
            _make_p3a_receipt(
                persona_id=pid,
                tenant_id="tenant-alpha",
                source_event_id=f"ev-{order_name}-mem-b",
                attempt_id=f"att-{order_name}-mem-b",
                work_ref="wb",
                tool_id="persona_memory_recall",
                tool_version="1.0.0",
                outcome="ok",
                profile_revision=rev_id,
            ),
            _make_p3a_receipt(
                persona_id=pid,
                tenant_id="tenant-alpha",
                source_event_id=f"ev-{order_name}-mm-a",
                attempt_id=f"att-{order_name}-mm-a",
                work_ref="work_ref:wa",
                tool_id="persona_mental_model_read",
                tool_version="1.0.0",
                outcome="ok",
                profile_revision=rev_id,
            ),
            _make_p3a_receipt(
                persona_id=pid,
                tenant_id="tenant-alpha",
                source_event_id=f"ev-{order_name}-mm-b",
                attempt_id=f"att-{order_name}-mm-b",
                work_ref="work_ref:wb",
                tool_id="persona_mental_model_read",
                tool_version="1.0.0",
                outcome="ok",
                profile_revision=rev_id,
            ),
        ]
        batch = [base_receipts[i] for i in order_indices]

        first = stack["persona_client"].post(
            f"/api/personas/{pid}/tool-measurements/receipts",
            headers={**mut_hdr, "Idempotency-Key": f"r17-{order_name}-batch"},
            json={"receipts": batch},
        )
        assert first.status_code == 201, first.text
        meas = stack["persona_client"].get(f"/api/personas/{pid}/tool-measurements", headers=read_hdr).json()
        assert len(meas["receipts"]) == 4

        recs_first = stack["persona_client"].get(
            f"/api/personas/{pid}/tool-lifecycle/recommendations", headers=read_hdr
        ).json()["items"]
        assert len(recs_first) == 2, recs_first
        by_tool_first = {r["current_capability"]: r for r in recs_first}
        assert set(by_tool_first.keys()) == {"persona_memory_recall", "persona_mental_model_read"}
        assert by_tool_first["persona_memory_recall"]["action"] == "retain"
        assert sorted(by_tool_first["persona_memory_recall"]["evidence_refs"]) == ["work_ref:wa", "work_ref:wb"]
        assert by_tool_first["persona_memory_recall"]["observed_work_count"] == 2
        assert by_tool_first["persona_mental_model_read"]["action"] == "retain"
        assert sorted(by_tool_first["persona_mental_model_read"]["evidence_refs"]) == [
            "work_ref:work_ref:wa",
            "work_ref:work_ref:wb",
        ]
        assert by_tool_first["persona_mental_model_read"]["observed_work_count"] == 2

        retry = stack["persona_client"].post(
            f"/api/personas/{pid}/tool-measurements/receipts",
            headers={**mut_hdr, "Idempotency-Key": f"r17-{order_name}-batch"},
            json={"receipts": batch},
        )
        assert retry.status_code == 200, retry.text
        meas_retry = stack["persona_client"].get(f"/api/personas/{pid}/tool-measurements", headers=read_hdr).json()
        assert len(meas_retry["receipts"]) == 4

        recs_retry = stack["persona_client"].get(
            f"/api/personas/{pid}/tool-lifecycle/recommendations", headers=read_hdr
        ).json()["items"]
        assert len(recs_retry) == 2
        by_tool_retry = {r["current_capability"]: r for r in recs_retry}
        assert (
            by_tool_retry["persona_memory_recall"]["recommendation_id"]
            == by_tool_first["persona_memory_recall"]["recommendation_id"]
        )
        assert (
            by_tool_retry["persona_mental_model_read"]["recommendation_id"]
            == by_tool_first["persona_mental_model_read"]["recommendation_id"]
        )

        direct_replay = stack["lifecycle_owner"].produce_recommendations_from_measurements(
            persona_id=pid,
            tenant_id="tenant-alpha",
            actor_id="persona-admin-1",
        )
        assert direct_replay["produced_count"] == 0, direct_replay
        assert direct_replay["replayed_count"] == 2, direct_replay
        return {"stack": stack, "mut_hdr": mut_hdr, "read_hdr": read_hdr, "rev_id": rev_id, "pid": pid}

    # 1. Multiple receipt orderings in-process (forward, reverse, interleaved).
    orders = [
        ("fwd", (0, 1, 2, 3)),
        ("rev", (3, 2, 1, 0)),
        ("interleaved", (0, 2, 3, 1)),
    ]
    ctx_fwd: dict[str, Any] | None = None
    for order_name, indices in orders:
        ctx = _run_prefixed_work_ref_batch(
            tmp_path / f"order_{order_name}",
            monkeypatch,
            pid=f"persona-p03-r17-{order_name}",
            order_name=order_name,
            order_indices=indices,
        )
        if order_name == "fwd":
            ctx_fwd = ctx
    assert ctx_fwd is not None

    # 2. Deterministic subprocess checks under PYTHONHASHSEED=1 and PYTHONHASHSEED=10.
    sub_script = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "import pytest\n"
        "from services.persona import test_tool_lifecycle_governance as t\n"
        "sub_dir = Path(sys.argv[1])\n"
        "seed = sys.argv[2]\n"
        "pid = f'persona-p03-r17-seed-{seed}'\n"
        "mp = pytest.MonkeyPatch()\n"
        "try:\n"
        "    stack = t._build_stack(sub_dir, mp)\n"
        "    stack['seed_persona'](pid, 'tenant-alpha')\n"
        "    admin_tok = t._mint_jwt(sub='persona-admin-1', roles=['persona.admin'], tenant_id='tenant-alpha')\n"
        "    reader_tok = t._mint_jwt(sub='auditor-1', roles=['viewer'], tenant_id='tenant-alpha')\n"
        "    mut_hdr = {'Authorization': f'Bearer {admin_tok}', 'X-Tenant-Id': 'tenant-alpha'}\n"
        "    read_hdr = {'Authorization': f'Bearer {reader_tok}', 'X-Tenant-Id': 'tenant-alpha'}\n"
        "    rev_id = stack['persona_client'].get(f'/api/personas/{pid}/tool-profile', headers=read_hdr).json()['active_revision']\n"
        "    batch = [\n"
        "        t._make_p3a_receipt(persona_id=pid, tenant_id='tenant-alpha', source_event_id=f'ev-s{seed}-1', attempt_id=f'att-s{seed}-1', work_ref='wa', tool_id='persona_memory_recall', tool_version='1.0.0', outcome='ok', profile_revision=rev_id),\n"
        "        t._make_p3a_receipt(persona_id=pid, tenant_id='tenant-alpha', source_event_id=f'ev-s{seed}-2', attempt_id=f'att-s{seed}-2', work_ref='wb', tool_id='persona_memory_recall', tool_version='1.0.0', outcome='ok', profile_revision=rev_id),\n"
        "        t._make_p3a_receipt(persona_id=pid, tenant_id='tenant-alpha', source_event_id=f'ev-s{seed}-3', attempt_id=f'att-s{seed}-3', work_ref='work_ref:wa', tool_id='persona_mental_model_read', tool_version='1.0.0', outcome='ok', profile_revision=rev_id),\n"
        "        t._make_p3a_receipt(persona_id=pid, tenant_id='tenant-alpha', source_event_id=f'ev-s{seed}-4', attempt_id=f'att-s{seed}-4', work_ref='work_ref:wb', tool_id='persona_mental_model_read', tool_version='1.0.0', outcome='ok', profile_revision=rev_id),\n"
        "    ]\n"
        "    r1 = stack['persona_client'].post(f'/api/personas/{pid}/tool-measurements/receipts', headers={**mut_hdr, 'Idempotency-Key': f'r17-seed-{seed}'}, json={'receipts': batch})\n"
        "    assert r1.status_code == 201, r1.text\n"
        "    r2 = stack['persona_client'].post(f'/api/personas/{pid}/tool-measurements/receipts', headers={**mut_hdr, 'Idempotency-Key': f'r17-seed-{seed}'}, json={'receipts': batch})\n"
        "    assert r2.status_code == 200, r2.text\n"
        "    meas = stack['persona_client'].get(f'/api/personas/{pid}/tool-measurements', headers=read_hdr).json()\n"
        "    recs = stack['persona_client'].get(f'/api/personas/{pid}/tool-lifecycle/recommendations', headers=read_hdr).json()['items']\n"
        "    direct = stack['lifecycle_owner'].produce_recommendations_from_measurements(persona_id=pid, tenant_id='tenant-alpha', actor_id='persona-admin-1')\n"
        "    assert len(meas['receipts']) == 4\n"
        "    assert len(recs) == 2\n"
        "    by_tool = {r['current_capability']: sorted(r['evidence_refs']) for r in recs}\n"
        "    assert by_tool == {'persona_memory_recall': ['work_ref:wa', 'work_ref:wb'], 'persona_mental_model_read': ['work_ref:work_ref:wa', 'work_ref:work_ref:wb']}, by_tool\n"
        "    assert direct['produced_count'] == 0 and direct['replayed_count'] == 2, direct\n"
        "    print(json.dumps({'seed': seed, 'status': [r1.status_code, r2.status_code], 'by_tool': by_tool}))\n"
        "finally:\n"
        "    mp.undo()\n"
    )
    for seed in ("1", "10"):
        env = dict(os.environ)
        env["PYTHONHASHSEED"] = seed
        proc = subprocess.run(
            [sys.executable, "-c", sub_script, str(tmp_path / f"seed_{seed}"), seed],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert proc.returncode == 0, f"PYTHONHASHSEED={seed} failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"

    # 3. Cross-tool rejection checks on the forward stack (typed & raw work_refs).
    pid_fwd = ctx_fwd["pid"]
    stack_fwd = ctx_fwd["stack"]
    mut_fwd = ctx_fwd["mut_hdr"]
    rev_fwd = ctx_fwd["rev_id"]
    for label, cap, bad_ref in [
        ("mm-citing-typed-wa", "persona_mental_model_read", "work_ref:wa"),
        ("mm-citing-raw-wa", "persona_mental_model_read", "wa"),
        ("mem-citing-double-wa", "persona_memory_recall", "work_ref:work_ref:wa"),
    ]:
        bad_resp = stack_fwd["persona_client"].post(
            f"/api/personas/{pid_fwd}/tool-lifecycle/recommendations",
            headers={**mut_fwd, "Idempotency-Key": f"r17-cross-{label}"},
            json={
                "action": "retain",
                "current_capability": cap,
                "current_version": "1.0.0",
                "scope": {"tenant_id": "tenant-alpha", "persona_id": pid_fwd, "run_purpose": "daily_cycle"},
                "evidence_refs": [bad_ref],
                "expected_effect": "Cross-tool prefixed ref must fail closed",
                "expected_profile_revision": rev_fwd,
                "observed_work_count": 1,
            },
        )
        assert bad_resp.status_code == 422, f"{label}: {bad_resp.status_code} {bad_resp.text}"
        assert bad_resp.json()["detail"]["reason"] == "evidence_scope_mismatch"

    # 4. Cross-version rejection & matching checks (same tool: market_data_get_snapshot v1.0.0 vs v2.0.0).
    pid_ver = "persona-p03-r17-ver"
    stack_ver = _build_stack(tmp_path / "ver_iso", monkeypatch)
    stack_ver["seed_persona"](pid_ver, "tenant-alpha")
    admin_ver = _mint_jwt(sub="persona-admin-1", roles=["persona.admin"], tenant_id="tenant-alpha")
    reader_ver = _mint_jwt(sub="auditor-1", roles=["viewer"], tenant_id="tenant-alpha")
    mut_ver = {"Authorization": f"Bearer {admin_ver}", "X-Tenant-Id": "tenant-alpha"}
    read_ver = {"Authorization": f"Bearer {reader_ver}", "X-Tenant-Id": "tenant-alpha"}
    g_md_ver = stack_ver["grant_tool_e2e"](
        persona_id=pid_ver,
        tenant_id="tenant-alpha",
        tool_name="market_data_get_snapshot",
        tool_version="1.0.0",
        schema_digest=MARKET_DATA_SCHEMA_DIGEST,
        server_id=MARKET_DATA_MCP_SERVER_ID,
        idem_suffix="p03-r17-ver-md",
    )
    rev_ver = g_md_ver["revision_id"]

    ver_resp = stack_ver["persona_client"].post(
        f"/api/personas/{pid_ver}/tool-measurements/receipts",
        headers={**mut_ver, "Idempotency-Key": "r17-ver-batch"},
        json={
            "receipts": [
                _make_p3a_receipt(
                    persona_id=pid_ver,
                    tenant_id="tenant-alpha",
                    source_event_id="ev-iso",
                    attempt_id="att-iso",
                    work_ref="wv1",
                    tool_id="market_data_get_snapshot",
                    tool_version="1.0.0",
                    outcome="ok",
                    profile_revision=rev_ver,
                ),
                _make_p3a_receipt(
                    persona_id=pid_ver,
                    tenant_id="tenant-alpha",
                    source_event_id="ev-ver-2",
                    attempt_id="att-ver-2",
                    work_ref="work_ref:wv1",
                    tool_id="market_data_get_snapshot",
                    tool_version="2.0.0",
                    outcome="ok",
                    profile_revision=rev_ver,
                ),
                _make_p3a_receipt(
                    persona_id=pid_ver,
                    tenant_id="tenant-alpha",
                    source_event_id="source_event_id:ev-iso",
                    attempt_id="attempt_id:att-iso",
                    work_ref="w-mm-prefixed-ids",
                    tool_id="persona_mental_model_read",
                    tool_version="1.0.0",
                    outcome="ok",
                    profile_revision=rev_ver,
                ),
            ]
        },
    )
    assert ver_resp.status_code == 201, ver_resp.text

    for label, cap, ver, ref, expected_status in [
        ("v2-citing-v1", "market_data_get_snapshot", "2.0.0", "work_ref:wv1", 422),
        ("v1-citing-v2", "market_data_get_snapshot", "1.0.0", "work_ref:work_ref:wv1", 422),
        ("v1-matching", "market_data_get_snapshot", "1.0.0", "work_ref:wv1", 201),
        ("v2-matching", "market_data_get_snapshot", "2.0.0", "work_ref:work_ref:wv1", 201),
        ("mm-citing-md-ev", "persona_mental_model_read", "1.0.0", "source_event_id:ev-iso", 422),
        ("md-citing-mm-ev", "market_data_get_snapshot", "1.0.0", "source_event_id:source_event_id:ev-iso", 422),
        ("mm-citing-md-att", "persona_mental_model_read", "1.0.0", "attempt_id:att-iso", 422),
        ("md-citing-mm-att", "market_data_get_snapshot", "1.0.0", "attempt_id:attempt_id:att-iso", 422),
        ("md-matching-ev", "market_data_get_snapshot", "1.0.0", "source_event_id:ev-iso", 201),
        ("mm-matching-ev", "persona_mental_model_read", "1.0.0", "source_event_id:source_event_id:ev-iso", 201),
        ("md-matching-att", "market_data_get_snapshot", "1.0.0", "attempt_id:att-iso", 201),
        ("mm-matching-att", "persona_mental_model_read", "1.0.0", "attempt_id:attempt_id:att-iso", 201),
    ]:
        resp = stack_ver["persona_client"].post(
            f"/api/personas/{pid_ver}/tool-lifecycle/recommendations",
            headers={**mut_ver, "Idempotency-Key": f"r17-iso-{label}"},
            json={
                "action": "retain",
                "current_capability": cap,
                "current_version": ver,
                "scope": {"tenant_id": "tenant-alpha", "persona_id": pid_ver, "run_purpose": "daily_cycle"},
                "evidence_refs": [ref],
                "expected_effect": f"Prefix isolation check {label}",
                "expected_profile_revision": rev_ver,
                "observed_work_count": 1,
            },
        )
        assert resp.status_code == expected_status, f"{label}: {resp.status_code} {resp.text}"
        if expected_status == 422:
            assert resp.json()["detail"]["reason"] == "evidence_scope_mismatch"


def test_p03_round18_mixed_tool_replay_targeting_new_and_dedup_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 18 AC1: replay target_tools derive the real deciding tool across mixed real+sim works."""
    from integrations.openclaw.persona_agent_sync import readback_agent_tool_profile
    from services.persona.tool_lifecycle_governance import ToolLifecycleError

    def _assert_md_grant_unchanged(stack: dict[str, Any], pid: str, decision_id: str) -> None:
        st = stack["profile_owner"].get_profile_state(persona_id=pid, tenant_id="tenant-alpha")
        pin = (st.get("active_grants") or {}).get("market_data_get_snapshot")
        assert isinstance(pin, dict), f"missing market_data_get_snapshot active grant: {st.get('active_grants')}"
        assert pin.get("governance_decision_id") == decision_id
        gw = readback_agent_tool_profile(_make_gateway_cli_runner(stack["agents_state"]), pid)
        assert "market_data_get_snapshot" in set((gw.get("tools") or {}).get("allow") or [])
        assert "market_data_get_snapshot" in set((gw.get("pantheon_tool_grants") or {}).keys())
        snap = stack["cap_owner"].get_for_persona(pid, "daily_cycle").model_dump(mode="json")
        assert "market_data_get_snapshot" in set(snap.get("effective_tools") or [])

    def _setup_mixed_stack(sub_name: str, *, include_sim: bool, reverse_order: bool) -> dict[str, Any]:
        sub_dir = tmp_path / sub_name
        sub_dir.mkdir(parents=True, exist_ok=True)
        stack = _build_stack(sub_dir, monkeypatch, clock=[_t0()])
        pid = f"persona-p03-r18-{sub_name.replace('_', '-')}"
        stack["seed_persona"](pid, "tenant-alpha")
        admin_tok = _mint_jwt(sub="persona-admin-1", roles=["persona.admin"], tenant_id="tenant-alpha")
        reader_tok = _mint_jwt(sub="auditor-1", roles=["viewer"], tenant_id="tenant-alpha")
        mut_hdr = {"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha"}
        read_hdr = {"Authorization": f"Bearer {reader_tok}", "X-Tenant-Id": "tenant-alpha"}
        g_md = stack["grant_tool_e2e"](
            persona_id=pid,
            tenant_id="tenant-alpha",
            tool_name="market_data_get_snapshot",
            tool_version="1.0.0",
            schema_digest=MARKET_DATA_SCHEMA_DIGEST,
            server_id=MARKET_DATA_MCP_SERVER_ID,
            idem_suffix=f"p03-r18-{sub_name}",
        )
        rev_id = g_md["revision_id"]

        orig_produce = stack["lifecycle_owner"].produce_recommendations_from_measurements
        produce_calls: list[list[str] | None] = []
        inject = {"remaining": 0}

        def _counting_produce(**kwargs: Any) -> dict[str, Any]:
            tt = kwargs.get("target_tools")
            produce_calls.append(list(tt) if tt is not None else None)
            if inject["remaining"] > 0:
                inject["remaining"] -= 1
                raise ToolLifecycleError("concurrent_lifecycle_update", 409)
            return orig_produce(**kwargs)

        stack["lifecycle_owner"].produce_recommendations_from_measurements = _counting_produce

        receipts: list[dict[str, Any]] = []
        for idx in (1, 2):
            real_rec = _make_p3a_receipt(
                persona_id=pid,
                tenant_id="tenant-alpha",
                source_event_id=f"ev-r18-{sub_name}-real-w{idx}",
                attempt_id=f"att-r18-{sub_name}-real-w{idx}",
                work_ref=f"w{idx}",
                tool_id="market_data_get_snapshot",
                tool_version="1.0.0",
                outcome="ok",
                producer="persona_tool_broker",
                profile_revision=rev_id,
            )
            real_rec["timing"]["completed_at"] = "2026-12-21T00:00:01Z"
            receipts.append(real_rec)
            if include_sim:
                sim_rec = _make_p3a_receipt(
                    persona_id=pid,
                    tenant_id="tenant-alpha",
                    source_event_id=f"ev-r18-{sub_name}-sim-w{idx}",
                    attempt_id=f"att-r18-{sub_name}-sim-w{idx}",
                    work_ref=f"w{idx}",
                    tool_id="persona_memory_recall",
                    tool_version="1.0.0",
                    outcome="ok",
                    producer="sim-harness",
                    profile_revision=rev_id,
                )
                sim_rec["timing"]["completed_at"] = "2026-12-21T00:00:02Z"
                receipts.append(sim_rec)
        if reverse_order:
            receipts = list(reversed(receipts))

        batch_resp = stack["persona_client"].post(
            f"/api/personas/{pid}/tool-measurements/receipts",
            headers={**mut_hdr, "Idempotency-Key": f"r18-batch-{sub_name}"},
            json={"receipts": receipts},
        )
        assert batch_resp.status_code == 201, batch_resp.text

        meas = stack["persona_client"].get(
            f"/api/personas/{pid}/tool-measurements", headers=read_hdr
        ).json()
        if include_sim:
            assert meas["works"]["w1"]["effective_tool"] == "persona_memory_recall"
            assert meas["works"]["w2"]["effective_tool"] == "persona_memory_recall"
        else:
            assert meas["works"]["w1"]["effective_tool"] == "market_data_get_snapshot"
            assert meas["works"]["w2"]["effective_tool"] == "market_data_get_snapshot"

        assert produce_calls == [["market_data_get_snapshot"]], produce_calls
        recs_init = stack["persona_client"].get(
            f"/api/personas/{pid}/tool-lifecycle/recommendations", headers=read_hdr
        ).json()["items"]
        assert len(recs_init) == 1, recs_init
        assert recs_init[0]["action"] == "retain"
        assert recs_init[0]["current_capability"] == "market_data_get_snapshot"
        assert recs_init[0]["current_version"] == "1.0.0"
        assert sorted(recs_init[0]["evidence_refs"]) == ["work_ref:w1", "work_ref:w2"]
        assert recs_init[0]["observed_work_count"] == 2
        assert recs_init[0]["grant_mutated"] is False
        assert not any(r["current_capability"] == "persona_memory_recall" for r in recs_init)
        _assert_md_grant_unchanged(stack, pid, g_md["decision_id"])

        return {
            "stack": stack,
            "pid": pid,
            "g_md": g_md,
            "mut_hdr": mut_hdr,
            "read_hdr": read_hdr,
            "produce_calls": produce_calls,
            "inject": inject,
            "orig_produce": orig_produce,
            "sub_name": sub_name,
        }

    # Subcases A, B, C: forward, reversed, and without_sim_control.
    ctx_fwd: dict[str, Any] | None = None
    for sub_name, include_sim, reverse_order in (
        ("forward", True, False),
        ("reversed", True, True),
        ("without_sim_control", False, False),
    ):
        ctx = _setup_mixed_stack(sub_name, include_sim=include_sim, reverse_order=reverse_order)
        stack = ctx["stack"]
        pid = ctx["pid"]
        mut_hdr = ctx["mut_hdr"]
        read_hdr = ctx["read_hdr"]
        produce_calls = ctx["produce_calls"]
        g_md = ctx["g_md"]

        rp1_payload = {
            "replay_receipt": {
                "replay_receipt_id": f"rp-r18-{sub_name}-1",
                "original_attempt_id": f"att-r18-{sub_name}-real-w1",
                "original_source_event_id": f"ev-r18-{sub_name}-real-w1",
                "work_ref": "w1",
                "tenant_id": "tenant-alpha",
                "persona_id": pid,
                "verifier": "independent-replay-verifier",
                "status": "diverged",
            }
        }
        produce_calls.clear()
        rp1_new = stack["persona_client"].post(
            f"/api/personas/{pid}/tool-measurements/replays",
            headers={**mut_hdr, "Idempotency-Key": f"r18-{sub_name}-rp1-new"},
            json=rp1_payload,
        )
        assert rp1_new.status_code == 201, rp1_new.text
        assert produce_calls == [["market_data_get_snapshot"]], (sub_name, produce_calls)
        recs_rp1 = stack["persona_client"].get(
            f"/api/personas/{pid}/tool-lifecycle/recommendations", headers=read_hdr
        ).json()["items"]
        dep_rp1 = [r for r in recs_rp1 if r["action"] == "deprioritise"]
        assert len(dep_rp1) == 1, (sub_name, recs_rp1)
        assert dep_rp1[0]["current_capability"] == "market_data_get_snapshot"
        assert sorted(dep_rp1[0]["evidence_refs"]) == ["work_ref:w1", "work_ref:w2"]
        assert dep_rp1[0]["observed_work_count"] == 2
        assert dep_rp1[0]["grant_mutated"] is False
        assert not any(r["action"] == "revoke" for r in recs_rp1)

        produce_calls.clear()
        rp1_retry = stack["persona_client"].post(
            f"/api/personas/{pid}/tool-measurements/replays",
            headers={**mut_hdr, "Idempotency-Key": f"r18-{sub_name}-rp1-retry"},
            json=rp1_payload,
        )
        assert rp1_retry.status_code == 200, rp1_retry.text
        assert rp1_retry.json()["deduplicated"] is True
        assert produce_calls == [["market_data_get_snapshot"]], (sub_name, produce_calls)
        recs_rp1_retry = stack["persona_client"].get(
            f"/api/personas/{pid}/tool-lifecycle/recommendations", headers=read_hdr
        ).json()["items"]
        dep_rp1_retry = [r for r in recs_rp1_retry if r["action"] == "deprioritise"]
        assert len(dep_rp1_retry) == 1
        assert dep_rp1_retry[0]["recommendation_id"] == dep_rp1[0]["recommendation_id"]

        rp2_payload = {
            "replay_receipt": {
                "replay_receipt_id": f"rp-r18-{sub_name}-2",
                "original_attempt_id": f"att-r18-{sub_name}-real-w2",
                "original_source_event_id": f"ev-r18-{sub_name}-real-w2",
                "work_ref": "w2",
                "tenant_id": "tenant-alpha",
                "persona_id": pid,
                "verifier": "independent-replay-verifier",
                "status": "diverged",
            }
        }
        produce_calls.clear()
        rp2_new = stack["persona_client"].post(
            f"/api/personas/{pid}/tool-measurements/replays",
            headers={**mut_hdr, "Idempotency-Key": f"r18-{sub_name}-rp2-new"},
            json=rp2_payload,
        )
        assert rp2_new.status_code == 201, rp2_new.text
        assert produce_calls == [["market_data_get_snapshot"]], (sub_name, produce_calls)
        recs_rp2 = stack["persona_client"].get(
            f"/api/personas/{pid}/tool-lifecycle/recommendations", headers=read_hdr
        ).json()["items"]
        rev_rp2 = [r for r in recs_rp2 if r["action"] == "revoke"]
        assert len(rev_rp2) == 1, (sub_name, recs_rp2)
        assert rev_rp2[0]["status"] == "submitted"
        assert rev_rp2[0]["current_capability"] == "market_data_get_snapshot"
        assert rev_rp2[0]["current_version"] == "1.0.0"
        assert rev_rp2[0]["grant_mutated"] is False
        assert rev_rp2[0]["governance_decision_id"] == g_md["decision_id"]
        assert sorted(rev_rp2[0]["evidence_refs"]) == ["work_ref:w1", "work_ref:w2"]
        assert rev_rp2[0]["observed_work_count"] == 2
        _assert_md_grant_unchanged(stack, pid, g_md["decision_id"])

        produce_calls.clear()
        rp2_retry = stack["persona_client"].post(
            f"/api/personas/{pid}/tool-measurements/replays",
            headers={**mut_hdr, "Idempotency-Key": f"r18-{sub_name}-rp2-retry"},
            json=rp2_payload,
        )
        assert rp2_retry.status_code == 200, rp2_retry.text
        assert rp2_retry.json()["deduplicated"] is True
        assert produce_calls == [["market_data_get_snapshot"]], (sub_name, produce_calls)
        recs_rp2_retry = stack["persona_client"].get(
            f"/api/personas/{pid}/tool-lifecycle/recommendations", headers=read_hdr
        ).json()["items"]
        rev_rp2_retry = [r for r in recs_rp2_retry if r["action"] == "revoke"]
        assert len(rev_rp2_retry) == 1
        assert rev_rp2_retry[0]["recommendation_id"] == rev_rp2[0]["recommendation_id"]
        _assert_md_grant_unchanged(stack, pid, g_md["decision_id"])

        direct = ctx["orig_produce"](
            persona_id=pid,
            tenant_id="tenant-alpha",
            actor_id="persona-admin-1",
        )
        assert direct["produced_count"] == 0, (sub_name, direct)
        assert direct["replayed_count"] == 1, (sub_name, direct)
        assert direct["grant_mutated"] is False
        assert direct["self_approved"] is False

        if sub_name == "forward":
            ctx_fwd = ctx

    # Subcase D: dedup_retry_recovery (transient concurrent_lifecycle_update on rp2 commit, recovered on dedup retry).
    ctx_d = _setup_mixed_stack("dedup_retry_recovery", include_sim=True, reverse_order=False)
    stack_d = ctx_d["stack"]
    pid_d = ctx_d["pid"]
    mut_d = ctx_d["mut_hdr"]
    read_d = ctx_d["read_hdr"]
    calls_d = ctx_d["produce_calls"]
    g_md_d = ctx_d["g_md"]

    rp1_d = stack_d["persona_client"].post(
        f"/api/personas/{pid_d}/tool-measurements/replays",
        headers={**mut_d, "Idempotency-Key": "r18-d-rp1"},
        json={
            "replay_receipt": {
                "replay_receipt_id": "rp-r18-d-1",
                "original_attempt_id": "att-r18-dedup_retry_recovery-real-w1",
                "original_source_event_id": "ev-r18-dedup_retry_recovery-real-w1",
                "work_ref": "w1",
                "tenant_id": "tenant-alpha",
                "persona_id": pid_d,
                "verifier": "independent-replay-verifier",
                "status": "diverged",
            }
        },
    )
    assert rp1_d.status_code == 201, rp1_d.text
    assert any(
        r["action"] == "deprioritise"
        for r in stack_d["persona_client"].get(
            f"/api/personas/{pid_d}/tool-lifecycle/recommendations", headers=read_d
        ).json()["items"]
    )

    rp2_d_payload = {
        "replay_receipt": {
            "replay_receipt_id": "rp-r18-d-2",
            "original_attempt_id": "att-r18-dedup_retry_recovery-real-w2",
            "original_source_event_id": "ev-r18-dedup_retry_recovery-real-w2",
            "work_ref": "w2",
            "tenant_id": "tenant-alpha",
            "persona_id": pid_d,
            "verifier": "independent-replay-verifier",
            "status": "diverged",
        }
    }
    ctx_d["inject"]["remaining"] = 1
    rp2_d_first = stack_d["persona_client"].post(
        f"/api/personas/{pid_d}/tool-measurements/replays",
        headers={**mut_d, "Idempotency-Key": "r18-d-rp2-first"},
        json=rp2_d_payload,
    )
    assert rp2_d_first.status_code == 201, rp2_d_first.text
    assert rp2_d_first.json()["deduplicated"] is False
    recs_d_before = stack_d["persona_client"].get(
        f"/api/personas/{pid_d}/tool-lifecycle/recommendations", headers=read_d
    ).json()["items"]
    assert not any(r["action"] == "revoke" for r in recs_d_before), recs_d_before

    calls_d.clear()
    rp2_d_retry = stack_d["persona_client"].post(
        f"/api/personas/{pid_d}/tool-measurements/replays",
        headers={**mut_d, "Idempotency-Key": "r18-d-rp2-retry"},
        json=rp2_d_payload,
    )
    assert rp2_d_retry.status_code == 200, rp2_d_retry.text
    assert rp2_d_retry.json()["deduplicated"] is True
    assert calls_d == [["market_data_get_snapshot"]], calls_d
    recs_d_after = stack_d["persona_client"].get(
        f"/api/personas/{pid_d}/tool-lifecycle/recommendations", headers=read_d
    ).json()["items"]
    rev_d = [r for r in recs_d_after if r["action"] == "revoke"]
    assert len(rev_d) == 1, recs_d_after
    assert rev_d[0]["status"] == "submitted"
    assert rev_d[0]["grant_mutated"] is False
    assert rev_d[0]["governance_decision_id"] == g_md_d["decision_id"]
    assert sorted(rev_d[0]["evidence_refs"]) == ["work_ref:w1", "work_ref:w2"]
    assert rev_d[0]["observed_work_count"] == 2
    _assert_md_grant_unchanged(stack_d, pid_d, g_md_d["decision_id"])

    direct_d = ctx_d["orig_produce"](
        persona_id=pid_d,
        tenant_id="tenant-alpha",
        actor_id="persona-admin-1",
    )
    assert direct_d["produced_count"] == 0, direct_d
    assert direct_d["replayed_count"] == 1, direct_d
    assert direct_d["grant_mutated"] is False
    assert direct_d["self_approved"] is False

    # Subcase E: sim_replay_no_spurious_eval (simulated diverged replay triggers zero producer evals).
    assert ctx_fwd is not None
    stack_e = ctx_fwd["stack"]
    pid_e = ctx_fwd["pid"]
    mut_e = ctx_fwd["mut_hdr"]
    read_e = ctx_fwd["read_hdr"]
    calls_e = ctx_fwd["produce_calls"]
    recs_e_before = stack_e["persona_client"].get(
        f"/api/personas/{pid_e}/tool-lifecycle/recommendations", headers=read_e
    ).json()["items"]
    ids_e_before = [r["recommendation_id"] for r in recs_e_before]

    sim_rp_payload = {
        "replay_receipt": {
            "replay_receipt_id": "rp-r18-sim-w1",
            "original_attempt_id": "att-r18-forward-real-w1",
            "original_source_event_id": "ev-r18-forward-real-w1",
            "work_ref": "w1",
            "tenant_id": "tenant-alpha",
            "persona_id": pid_e,
            "verifier": "sim-harness",
            "status": "diverged",
        }
    }
    calls_e.clear()
    _assert_replay_write_rejected(
        stack_e, mut_e, "r18-e-sim-new", sim_rp_payload["replay_receipt"], "replay_provenance_mismatch"
    )
    _inject_legacy_replay(stack_e, sim_rp_payload["replay_receipt"])
    sim_rp_retry = stack_e["persona_client"].post(
        f"/api/personas/{pid_e}/tool-measurements/replays",
        headers={**mut_e, "Idempotency-Key": "r18-e-sim-retry"},
        json=sim_rp_payload,
    )
    assert sim_rp_retry.status_code == 200, sim_rp_retry.text
    assert calls_e == [], calls_e
    recs_e_after = stack_e["persona_client"].get(
        f"/api/personas/{pid_e}/tool-lifecycle/recommendations", headers=read_e
    ).json()["items"]
    assert [r["recommendation_id"] for r in recs_e_after] == ids_e_before


def test_p03_round19_replay_attribution_isolation_across_works_sources_and_orders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 19 AC1: replay attribution matches tenant/persona + work_ref + attempt_id + optional source_event_id."""
    from integrations.openclaw.persona_agent_sync import readback_agent_tool_profile
    from services.persona.tool_lifecycle_governance import evaluate_measurement_recommendations

    def _assert_md_grant_unchanged(stack: dict[str, Any], pid: str, decision_id: str) -> None:
        st = stack["profile_owner"].get_profile_state(persona_id=pid, tenant_id="tenant-alpha")
        pin = (st.get("active_grants") or {}).get("market_data_get_snapshot")
        assert isinstance(pin, dict), f"missing market_data_get_snapshot active grant: {st.get('active_grants')}"
        assert pin.get("governance_decision_id") == decision_id
        gw = readback_agent_tool_profile(_make_gateway_cli_runner(stack["agents_state"]), pid)
        assert "market_data_get_snapshot" in set((gw.get("tools") or {}).get("allow") or [])
        assert "market_data_get_snapshot" in set((gw.get("pantheon_tool_grants") or {}).keys())
        snap = stack["cap_owner"].get_for_persona(pid, "daily_cycle").model_dump(mode="json")
        assert "market_data_get_snapshot" in set(snap.get("effective_tools") or [])

    def _new_ctx(sub_name: str) -> dict[str, Any]:
        sub_dir = tmp_path / sub_name
        sub_dir.mkdir(parents=True, exist_ok=True)
        stack = _build_stack(sub_dir, monkeypatch, clock=[_t0()])
        pid = f"persona-p03-r19-{sub_name.replace('_', '-')}"
        stack["seed_persona"](pid, "tenant-alpha")
        admin_tok = _mint_jwt(sub="persona-admin-1", roles=["persona.admin"], tenant_id="tenant-alpha")
        reader_tok = _mint_jwt(sub="auditor-1", roles=["viewer"], tenant_id="tenant-alpha")
        mut_hdr = {"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha"}
        read_hdr = {"Authorization": f"Bearer {reader_tok}", "X-Tenant-Id": "tenant-alpha"}
        g_md = stack["grant_tool_e2e"](
            persona_id=pid,
            tenant_id="tenant-alpha",
            tool_name="market_data_get_snapshot",
            tool_version="1.0.0",
            schema_digest=MARKET_DATA_SCHEMA_DIGEST,
            server_id=MARKET_DATA_MCP_SERVER_ID,
            idem_suffix=f"p03-r19-{sub_name}",
        )
        orig_produce = stack["lifecycle_owner"].produce_recommendations_from_measurements
        produce_calls: list[list[str] | None] = []

        def _counting_produce(**kwargs: Any) -> dict[str, Any]:
            tt = kwargs.get("target_tools")
            produce_calls.append(list(tt) if tt is not None else None)
            return orig_produce(**kwargs)

        stack["lifecycle_owner"].produce_recommendations_from_measurements = _counting_produce
        return {
            "stack": stack,
            "pid": pid,
            "rev_id": g_md["revision_id"],
            "decision_id": g_md["decision_id"],
            "mut_hdr": mut_hdr,
            "read_hdr": read_hdr,
            "produce_calls": produce_calls,
            "orig_produce": orig_produce,
        }

    def _post_receipts(ctx: dict[str, Any], idem: str, receipts: list[dict[str, Any]], expected_status: int) -> None:
        resp = ctx["stack"]["persona_client"].post(
            f"/api/personas/{ctx['pid']}/tool-measurements/receipts",
            headers={**ctx["mut_hdr"], "Idempotency-Key": idem},
            json={"receipts": receipts},
        )
        assert resp.status_code == expected_status, resp.text

    def _post_replay_pair(
        ctx: dict[str, Any],
        idem_prefix: str,
        replay_body: dict[str, Any],
        *,
        expected_calls: list[list[str] | None],
        legacy_reason: str | None = None,
    ) -> None:
        """Write a replay, or with ``legacy_reason`` prove it is rejected and seed it as historical data."""
        ctx["produce_calls"].clear()
        if legacy_reason is None:
            r_new = ctx["stack"]["persona_client"].post(
                f"/api/personas/{ctx['pid']}/tool-measurements/replays",
                headers={**ctx["mut_hdr"], "Idempotency-Key": f"{idem_prefix}-new"},
                json={"replay_receipt": replay_body},
            )
            assert r_new.status_code == 201, r_new.text
            assert r_new.json()["deduplicated"] is False
        else:
            _assert_replay_write_rejected(
                ctx["stack"], ctx["mut_hdr"], f"{idem_prefix}-new", replay_body, legacy_reason
            )
            assert ctx["produce_calls"] == [], (idem_prefix, "rejected", ctx["produce_calls"])
            _inject_legacy_replay(ctx["stack"], replay_body)
        assert ctx["produce_calls"] == expected_calls, (idem_prefix, "new", ctx["produce_calls"])

        ctx["produce_calls"].clear()
        r_dup = ctx["stack"]["persona_client"].post(
            f"/api/personas/{ctx['pid']}/tool-measurements/replays",
            headers={**ctx["mut_hdr"], "Idempotency-Key": f"{idem_prefix}-dup"},
            json={"replay_receipt": replay_body},
        )
        assert r_dup.status_code == 200, r_dup.text
        assert r_dup.json()["deduplicated"] is True
        assert ctx["produce_calls"] == expected_calls, (idem_prefix, "dup", ctx["produce_calls"])

    def _get_recs(ctx: dict[str, Any]) -> list[dict[str, Any]]:
        return ctx["stack"]["persona_client"].get(
            f"/api/personas/{ctx['pid']}/tool-lifecycle/recommendations",
            headers=ctx["read_hdr"],
        ).json()["items"]

    # Subcase A: Codex forward repro (sim w3/ev3/attempt-1 + diverged replay first, then real w1/w2 sharing attempt-1).
    ctx_a = _new_ctx("forward_sim_first")
    sim_w3_a = _make_p3a_receipt(
        persona_id=ctx_a["pid"],
        tenant_id="tenant-alpha",
        source_event_id="ev3",
        attempt_id="attempt-1",
        work_ref="w3",
        tool_id="persona_memory_recall",
        tool_version="1.0.0",
        outcome="ok",
        producer="sim-harness",
        profile_revision=ctx_a["rev_id"],
    )
    real_w12_a = [
        _make_p3a_receipt(
            persona_id=ctx_a["pid"],
            tenant_id="tenant-alpha",
            source_event_id=f"ev{idx}",
            attempt_id="attempt-1",
            work_ref=f"w{idx}",
            tool_id="market_data_get_snapshot",
            tool_version="1.0.0",
            outcome="ok",
            producer="persona_tool_broker",
            profile_revision=ctx_a["rev_id"],
            repro_status="unavailable",
        )
        for idx in (1, 2)
    ]
    _post_receipts(ctx_a, "r19-a-sim", [sim_w3_a], 201)
    _post_replay_pair(
        ctx_a,
        "r19-a-rp-w3",
        {
            "replay_receipt_id": "rp-r19-a-w3",
            "original_attempt_id": "attempt-1",
            "original_source_event_id": "ev3",
            "work_ref": "w3",
            "tenant_id": "tenant-alpha",
            "persona_id": ctx_a["pid"],
            "verifier": "independent-replay-verifier",
            "status": "diverged",
        },
        expected_calls=[],
        legacy_reason="replay_provenance_mismatch",
    )
    ctx_a["produce_calls"].clear()
    _post_receipts(ctx_a, "r19-a-real-new", real_w12_a, 201)
    assert ctx_a["produce_calls"] == [["market_data_get_snapshot"]], ctx_a["produce_calls"]
    ctx_a["produce_calls"].clear()
    _post_receipts(ctx_a, "r19-a-real-dup", real_w12_a, 200)
    assert ctx_a["produce_calls"] == [["market_data_get_snapshot"]], ctx_a["produce_calls"]
    recs_a = _get_recs(ctx_a)
    assert [r["action"] for r in recs_a] == ["retain"], recs_a
    assert recs_a[0]["current_capability"] == "market_data_get_snapshot"
    assert sorted(recs_a[0]["evidence_refs"]) == ["work_ref:w1", "work_ref:w2"]
    assert recs_a[0]["grant_mutated"] is False
    _assert_md_grant_unchanged(ctx_a["stack"], ctx_a["pid"], ctx_a["decision_id"])
    direct_a = ctx_a["orig_produce"](
        persona_id=ctx_a["pid"],
        tenant_id="tenant-alpha",
        actor_id="persona-admin-1",
    )
    assert direct_a["produced_count"] == 0 and direct_a["replayed_count"] == 1
    assert [r["action"] for r in _get_recs(ctx_a)] == ["retain"]

    # Subcase B: Reverse order (real w1/w2 first, then sim w3/ev3 + diverged replay ONLY for w3/ev3).
    ctx_b = _new_ctx("reverse_real_first")
    sim_w3_b = {**sim_w3_a, "persona_id": ctx_b["pid"], "profile_revision": ctx_b["rev_id"]}
    real_w12_b = [
        {**r, "persona_id": ctx_b["pid"], "profile_revision": ctx_b["rev_id"]}
        for r in real_w12_a
    ]
    _post_receipts(ctx_b, "r19-b-real", real_w12_b, 201)
    assert [r["action"] for r in _get_recs(ctx_b)] == ["retain"]
    _post_receipts(ctx_b, "r19-b-sim", [sim_w3_b], 201)
    _post_replay_pair(
        ctx_b,
        "r19-b-rp-w3",
        {
            "replay_receipt_id": "rp-r19-b-w3",
            "original_attempt_id": "attempt-1",
            "original_source_event_id": "ev3",
            "work_ref": "w3",
            "tenant_id": "tenant-alpha",
            "persona_id": ctx_b["pid"],
            "verifier": "independent-replay-verifier",
            "status": "diverged",
        },
        expected_calls=[],
        legacy_reason="replay_provenance_mismatch",
    )
    meas_b = ctx_b["stack"]["measurement_owner"].get_measurements(
        persona_id=ctx_b["pid"], tenant_id="tenant-alpha"
    )
    real_backfilled_b = [r for r in meas_b["receipts"] if r["work_ref"] in {"w1", "w2"}]
    assert len(real_backfilled_b) == 2
    assert all(r["reproducibility"]["status"] == "diverged" for r in real_backfilled_b)
    recs_b = _get_recs(ctx_b)
    assert [r["action"] for r in recs_b] == ["retain"], recs_b
    _assert_md_grant_unchanged(ctx_b["stack"], ctx_b["pid"], ctx_b["decision_id"])
    direct_b = ctx_b["orig_produce"](
        persona_id=ctx_b["pid"],
        tenant_id="tenant-alpha",
        actor_id="persona-admin-1",
    )
    assert direct_b["produced_count"] == 0 and direct_b["replayed_count"] == 1
    assert [r["action"] for r in _get_recs(ctx_b)] == ["retain"]

    # Subcase C: Single real w1/ev1 replay with shared attempt-1 vs distinct-attempt control -> deprioritise 1/2.
    for sub_c, legacy, statuses_c in (
        ("single_real_shared_attempt", False, {"w1": "diverged", "w2": "unavailable"}),
        ("legacy_backfilled_shared_attempt", True, {"w1": "diverged", "w2": "diverged"}),
    ):
        ctx_c = _new_ctx(sub_c)
        real_w12_c = [
            {**r, "persona_id": ctx_c["pid"], "profile_revision": ctx_c["rev_id"]}
            for r in real_w12_a
        ]
        _post_receipts(ctx_c, f"r19-c-real-{sub_c}", real_w12_c, 201)
        _post_replay_pair(
            ctx_c,
            f"r19-c-rp-w1-{sub_c}",
            {
                "replay_receipt_id": f"rp-r19-c-w1-{sub_c}",
                "original_attempt_id": "attempt-1",
                "original_source_event_id": "ev1",
                "work_ref": "w1",
                "tenant_id": "tenant-alpha",
                "persona_id": ctx_c["pid"],
                "verifier": "independent-replay-verifier",
                "status": "diverged",
            },
            expected_calls=[["market_data_get_snapshot"]],
        )
        if legacy:
            # The old writer also backfilled w2; the consumer must still count only w1.
            meas_legacy = ctx_c["stack"]["measurement_owner"].get_measurements(
                persona_id=ctx_c["pid"], tenant_id="tenant-alpha"
            )
            _inject_legacy_replay(
                ctx_c["stack"],
                {**meas_legacy["replay_receipts"][0], "replay_receipt_id": "rp-r19-c-legacy",
                 "replay_receipt_ref": "replay_receipt:rp-r19-c-legacy"},
            )
        meas_c = ctx_c["stack"]["measurement_owner"].get_measurements(
            persona_id=ctx_c["pid"], tenant_id="tenant-alpha"
        )
        assert len(meas_c["receipts"]) == 2
        assert {r["work_ref"]: r["reproducibility"]["status"] for r in meas_c["receipts"]} == statuses_c
        recs_c = _get_recs(ctx_c)
        assert [r["action"] for r in recs_c] == ["retain", "deprioritise"], recs_c
        dep_c = recs_c[1]
        assert dep_c["observed_work_count"] == 2
        assert sorted(dep_c["evidence_refs"]) == ["work_ref:w1", "work_ref:w2"]
        assert dep_c["grant_mutated"] is False
        assert "1/2" in dep_c["expected_effect"]
        _assert_md_grant_unchanged(ctx_c["stack"], ctx_c["pid"], ctx_c["decision_id"])
        direct_c = ctx_c["orig_produce"](
            persona_id=ctx_c["pid"],
            tenant_id="tenant-alpha",
            actor_id="persona-admin-1",
        )
        assert direct_c["produced_count"] == 0 and direct_c["replayed_count"] == 1
        assert [r["action"] for r in _get_recs(ctx_c)] == ["retain", "deprioritise"]

    ctx_ctrl = _new_ctx("distinct_attempt_control")
    real_ctrl = [
        _make_p3a_receipt(
            persona_id=ctx_ctrl["pid"],
            tenant_id="tenant-alpha",
            source_event_id=f"ev{idx}",
            attempt_id=f"att-ctrl-{idx}",
            work_ref=f"w{idx}",
            tool_id="market_data_get_snapshot",
            tool_version="1.0.0",
            outcome="ok",
            producer="persona_tool_broker",
            profile_revision=ctx_ctrl["rev_id"],
            repro_status="unavailable",
        )
        for idx in (1, 2)
    ]
    _post_receipts(ctx_ctrl, "r19-ctrl-real", real_ctrl, 201)
    _post_replay_pair(
        ctx_ctrl,
        "r19-ctrl-rp-w1",
        {
            "replay_receipt_id": "rp-r19-ctrl-w1",
            "original_attempt_id": "att-ctrl-1",
            "original_source_event_id": "ev1",
            "work_ref": "w1",
            "tenant_id": "tenant-alpha",
            "persona_id": ctx_ctrl["pid"],
            "verifier": "independent-replay-verifier",
            "status": "diverged",
        },
        expected_calls=[["market_data_get_snapshot"]],
    )
    recs_ctrl = _get_recs(ctx_ctrl)
    assert [r["action"] for r in recs_ctrl] == [r["action"] for r in recs_c]
    dep_ctrl = recs_ctrl[1]
    assert dep_ctrl["expected_effect"] == dep_c["expected_effect"]
    assert dep_ctrl["observed_work_count"] == dep_c["observed_work_count"]
    assert sorted(dep_ctrl["evidence_refs"]) == sorted(dep_c["evidence_refs"])

    # Subcase D: Same work_ref w1 with different sources (sim + real sharing w1/attempt-1) in both orders.
    for order_name, sim_first in (("same_work_sim_first", True), ("same_work_real_first", False)):
        ctx_d = _new_ctx(order_name)
        sim_w1 = _make_p3a_receipt(
            persona_id=ctx_d["pid"],
            tenant_id="tenant-alpha",
            source_event_id="ev-sim-w1",
            attempt_id="attempt-1",
            work_ref="w1",
            tool_id="persona_memory_recall",
            tool_version="1.0.0",
            outcome="ok",
            producer="sim-harness",
            profile_revision=ctx_d["rev_id"],
        )
        real_w1 = _make_p3a_receipt(
            persona_id=ctx_d["pid"],
            tenant_id="tenant-alpha",
            source_event_id="ev-real-w1",
            attempt_id="attempt-1",
            work_ref="w1",
            tool_id="market_data_get_snapshot",
            tool_version="1.0.0",
            outcome="ok",
            producer="persona_tool_broker",
            profile_revision=ctx_d["rev_id"],
            repro_status="unavailable",
        )
        real_w2 = _make_p3a_receipt(
            persona_id=ctx_d["pid"],
            tenant_id="tenant-alpha",
            source_event_id="ev-real-w2",
            attempt_id="attempt-2",
            work_ref="w2",
            tool_id="market_data_get_snapshot",
            tool_version="1.0.0",
            outcome="ok",
            producer="persona_tool_broker",
            profile_revision=ctx_d["rev_id"],
            repro_status="unavailable",
        )
        ordered_batch = [sim_w1, real_w1, real_w2] if sim_first else [real_w1, real_w2, sim_w1]
        _post_receipts(ctx_d, f"r19-{order_name}-batch", ordered_batch, 201)
        assert [r["action"] for r in _get_recs(ctx_d)] == ["retain"]

        # Replay targeting ev-sim-w1 -> excluded.
        _post_replay_pair(
            ctx_d,
            f"r19-{order_name}-sim",
            {
                "replay_receipt_id": f"rp-{order_name}-sim",
                "original_attempt_id": "attempt-1",
                "original_source_event_id": "ev-sim-w1",
                "work_ref": "w1",
                "tenant_id": "tenant-alpha",
                "persona_id": ctx_d["pid"],
                "verifier": "independent-replay-verifier",
                "status": "diverged",
            },
            expected_calls=[],
            legacy_reason="replay_provenance_mismatch",
        )
        assert [r["action"] for r in _get_recs(ctx_d)] == ["retain"]

        # Replay omitting original_source_event_id on (w1, attempt-1) -> ambiguous with sim receipt -> excluded.
        _post_replay_pair(
            ctx_d,
            f"r19-{order_name}-omitted",
            {
                "replay_receipt_id": f"rp-{order_name}-omitted",
                "original_attempt_id": "attempt-1",
                "work_ref": "w1",
                "tenant_id": "tenant-alpha",
                "persona_id": ctx_d["pid"],
                "verifier": "independent-replay-verifier",
                "status": "diverged",
            },
            expected_calls=[],
            legacy_reason="original_attempt_ambiguous",
        )
        assert [r["action"] for r in _get_recs(ctx_d)] == ["retain"]

        # Replay with mismatched original_source_event_id -> excluded.
        _post_replay_pair(
            ctx_d,
            f"r19-{order_name}-mismatch",
            {
                "replay_receipt_id": f"rp-{order_name}-mismatch",
                "original_attempt_id": "attempt-1",
                "original_source_event_id": "ev-nonexistent",
                "work_ref": "w1",
                "tenant_id": "tenant-alpha",
                "persona_id": ctx_d["pid"],
                "verifier": "independent-replay-verifier",
                "status": "diverged",
            },
            expected_calls=[],
            legacy_reason="original_attempt_not_found",
        )
        assert [r["action"] for r in _get_recs(ctx_d)] == ["retain"]

        # Replay targeting ev-real-w1 -> attributed to real w1 -> deprioritise 1/2.
        _post_replay_pair(
            ctx_d,
            f"r19-{order_name}-real",
            {
                "replay_receipt_id": f"rp-{order_name}-real",
                "original_attempt_id": "attempt-1",
                "original_source_event_id": "ev-real-w1",
                "work_ref": "w1",
                "tenant_id": "tenant-alpha",
                "persona_id": ctx_d["pid"],
                "verifier": "independent-replay-verifier",
                "status": "diverged",
            },
            expected_calls=[["market_data_get_snapshot"]],
        )
        recs_d = _get_recs(ctx_d)
        assert [r["action"] for r in recs_d] == ["retain", "deprioritise"], recs_d
        assert "1/2" in recs_d[1]["expected_effect"]
        assert recs_d[1]["grant_mutated"] is False
        _assert_md_grant_unchanged(ctx_d["stack"], ctx_d["pid"], ctx_d["decision_id"])
        direct_d = ctx_d["orig_produce"](
            persona_id=ctx_d["pid"],
            tenant_id="tenant-alpha",
            actor_id="persona-admin-1",
        )
        assert direct_d["produced_count"] == 0 and direct_d["replayed_count"] == 1

    # Direct evaluation rejects unattributable embedded reproducibility (evicted ref, cross-tenant/persona, unbacked).
    prof_state_a = ctx_a["stack"]["profile_owner"].get_profile_state(
        persona_id=ctx_a["pid"], tenant_id="tenant-alpha"
    )
    unattrib_cases = (
        (
            "evicted_ref",
            {
                "status": "diverged",
                "verifier": "independent-replay-verifier",
                "replayed_at": "2026-12-21T00:05:00Z",
                "replay_receipt_ref": "replay_receipt:rp-evicted",
                "original_attempt_id": "attempt-1",
            },
            [],
        ),
        (
            "cross_tenant",
            {
                "status": "diverged",
                "verifier": "independent-replay-verifier",
                "replayed_at": "2026-12-21T00:05:00Z",
                "replay_receipt_ref": "replay_receipt:rp-other-tenant",
                "original_attempt_id": "attempt-1",
            },
            [
                {
                    "replay_receipt_id": "rp-other-tenant",
                    "replay_receipt_ref": "replay_receipt:rp-other-tenant",
                    "original_attempt_id": "attempt-1",
                    "original_source_event_id": "ev1",
                    "work_ref": "w1",
                    "tenant_id": "tenant-beta",
                    "persona_id": ctx_a["pid"],
                    "verifier": "independent-replay-verifier",
                    "status": "diverged",
                }
            ],
        ),
        (
            "cross_persona",
            {
                "status": "diverged",
                "verifier": "independent-replay-verifier",
                "replayed_at": "2026-12-21T00:05:00Z",
                "replay_receipt_ref": "replay_receipt:rp-other-persona",
                "original_attempt_id": "attempt-1",
            },
            [
                {
                    "replay_receipt_id": "rp-other-persona",
                    "replay_receipt_ref": "replay_receipt:rp-other-persona",
                    "original_attempt_id": "attempt-1",
                    "original_source_event_id": "ev1",
                    "work_ref": "w1",
                    "tenant_id": "tenant-alpha",
                    "persona_id": "persona-other",
                    "verifier": "independent-replay-verifier",
                    "status": "diverged",
                }
            ],
        ),
        (
            "unbacked_diverged",
            {
                "status": "diverged",
                "verifier": "unknown",
                "replayed_at": None,
                "replay_receipt_ref": None,
                "original_attempt_id": None,
            },
            [],
        ),
    )
    for case_name, bad_repro, extra_replays in unattrib_cases:
        recs_bad = [
            {
                **r,
                "outcome_category": "success",
                "reproducibility": dict(bad_repro),
            }
            for r in real_w12_a
        ]
        cands = evaluate_measurement_recommendations(
            persona_id=ctx_a["pid"],
            tenant_id="tenant-alpha",
            measurement_view={"receipts": recs_bad, "replay_receipts": extra_replays},
            profile_state={**prof_state_a, "lifecycle_recommendations": []},
        )
        assert [c["request"].action for c in cands] == ["retain"], (case_name, cands)


def test_p03_round20_replay_tool_and_version_attribution_matches_deciding_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 20 AC1: replays attribute strictly to the deciding receipt's tool and version without ambiguity."""
    from integrations.openclaw.persona_agent_sync import readback_agent_tool_profile
    from services.persona.tool_lifecycle_governance import evaluate_measurement_recommendations

    t1 = "2026-12-21T00:00:01Z"
    t2 = "2026-12-21T00:00:02Z"

    def _with_timing(rec: dict[str, Any], *, ts: str) -> dict[str, Any]:
        return {
            **rec,
            "timing": {"started_at": ts, "completed_at": ts, "monotonic_duration_ms": 20},
        }

    def _assert_md_grant_unchanged(stack: dict[str, Any], pid: str, decision_id: str) -> None:
        st = stack["profile_owner"].get_profile_state(persona_id=pid, tenant_id="tenant-alpha")
        pin = (st.get("active_grants") or {}).get("market_data_get_snapshot")
        assert isinstance(pin, dict), f"missing market_data_get_snapshot active grant: {st.get('active_grants')}"
        assert pin.get("governance_decision_id") == decision_id
        gw = readback_agent_tool_profile(_make_gateway_cli_runner(stack["agents_state"]), pid)
        assert "market_data_get_snapshot" in set((gw.get("tools") or {}).get("allow") or [])
        assert "market_data_get_snapshot" in set((gw.get("pantheon_tool_grants") or {}).keys())
        snap = stack["cap_owner"].get_for_persona(pid, "daily_cycle").model_dump(mode="json")
        assert "market_data_get_snapshot" in set(snap.get("effective_tools") or [])

    def _new_ctx(sub_name: str) -> dict[str, Any]:
        sub_dir = tmp_path / sub_name
        sub_dir.mkdir(parents=True, exist_ok=True)
        stack = _build_stack(sub_dir, monkeypatch, clock=[_t0()])
        pid = f"persona-p03-r20-{sub_name.replace('_', '-')}"
        stack["seed_persona"](pid, "tenant-alpha")
        admin_tok = _mint_jwt(sub="persona-admin-1", roles=["persona.admin"], tenant_id="tenant-alpha")
        reader_tok = _mint_jwt(sub="auditor-1", roles=["viewer"], tenant_id="tenant-alpha")
        mut_hdr = {"Authorization": f"Bearer {admin_tok}", "X-Tenant-Id": "tenant-alpha"}
        read_hdr = {"Authorization": f"Bearer {reader_tok}", "X-Tenant-Id": "tenant-alpha"}
        g_md = stack["grant_tool_e2e"](
            persona_id=pid,
            tenant_id="tenant-alpha",
            tool_name="market_data_get_snapshot",
            tool_version="1.0.0",
            schema_digest=MARKET_DATA_SCHEMA_DIGEST,
            server_id=MARKET_DATA_MCP_SERVER_ID,
            idem_suffix=f"p03-r20-{sub_name}",
        )
        orig_produce = stack["lifecycle_owner"].produce_recommendations_from_measurements
        produce_calls: list[list[str] | None] = []

        def _counting_produce(**kwargs: Any) -> dict[str, Any]:
            tt = kwargs.get("target_tools")
            produce_calls.append(list(tt) if tt is not None else None)
            return orig_produce(**kwargs)

        stack["lifecycle_owner"].produce_recommendations_from_measurements = _counting_produce
        return {
            "stack": stack,
            "pid": pid,
            "rev_id": g_md["revision_id"],
            "decision_id": g_md["decision_id"],
            "mut_hdr": mut_hdr,
            "read_hdr": read_hdr,
            "produce_calls": produce_calls,
            "orig_produce": orig_produce,
        }

    def _post_receipts(ctx: dict[str, Any], idem: str, receipts: list[dict[str, Any]], expected_status: int) -> None:
        resp = ctx["stack"]["persona_client"].post(
            f"/api/personas/{ctx['pid']}/tool-measurements/receipts",
            headers={**ctx["mut_hdr"], "Idempotency-Key": idem},
            json={"receipts": receipts},
        )
        assert resp.status_code == expected_status, resp.text

    def _post_replay_pair(
        ctx: dict[str, Any],
        idem_prefix: str,
        replay_body: dict[str, Any],
        *,
        expected_calls: list[list[str] | None],
        legacy_reason: str | None = None,
    ) -> None:
        """Write a replay, or with ``legacy_reason`` prove it is rejected and seed it as historical data."""
        ctx["produce_calls"].clear()
        if legacy_reason is None:
            r_new = ctx["stack"]["persona_client"].post(
                f"/api/personas/{ctx['pid']}/tool-measurements/replays",
                headers={**ctx["mut_hdr"], "Idempotency-Key": f"{idem_prefix}-new"},
                json={"replay_receipt": replay_body},
            )
            assert r_new.status_code == 201, r_new.text
            assert r_new.json()["deduplicated"] is False
        else:
            _assert_replay_write_rejected(
                ctx["stack"], ctx["mut_hdr"], f"{idem_prefix}-new", replay_body, legacy_reason
            )
            assert ctx["produce_calls"] == [], (idem_prefix, "rejected", ctx["produce_calls"])
            _inject_legacy_replay(ctx["stack"], replay_body)
        assert ctx["produce_calls"] == expected_calls, (idem_prefix, "new", ctx["produce_calls"])

        ctx["produce_calls"].clear()
        r_dup = ctx["stack"]["persona_client"].post(
            f"/api/personas/{ctx['pid']}/tool-measurements/replays",
            headers={**ctx["mut_hdr"], "Idempotency-Key": f"{idem_prefix}-dup"},
            json={"replay_receipt": replay_body},
        )
        assert r_dup.status_code == 200, r_dup.text
        assert r_dup.json()["deduplicated"] is True
        assert ctx["produce_calls"] == expected_calls, (idem_prefix, "dup", ctx["produce_calls"])

    def _get_recs(ctx: dict[str, Any]) -> list[dict[str, Any]]:
        return ctx["stack"]["persona_client"].get(
            f"/api/personas/{ctx['pid']}/tool-lifecycle/recommendations",
            headers=ctx["read_hdr"],
        ).json()["items"]

    def _make_work_pair(
        ctx: dict[str, Any],
        *,
        first_tool: str,
        first_version: str,
        shared_attempt: bool = False,
        tag: str,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        first_recs: list[dict[str, Any]] = []
        second_recs: list[dict[str, Any]] = []
        for idx in (1, 2):
            wref = f"w{idx}"
            att_1 = f"att-{tag}-{idx}-shared" if shared_attempt else f"att-{tag}-{idx}-first"
            att_2 = f"att-{tag}-{idx}-shared" if shared_attempt else f"att-{tag}-{idx}-second"
            first_recs.append(
                _with_timing(
                    _make_p3a_receipt(
                        persona_id=ctx["pid"],
                        tenant_id="tenant-alpha",
                        source_event_id=f"ev-{tag}-{idx}-first",
                        attempt_id=att_1,
                        work_ref=wref,
                        tool_id=first_tool,
                        tool_version=first_version,
                        outcome="ok",
                        producer="persona_tool_broker",
                        profile_revision=ctx["rev_id"],
                        repro_status="unavailable",
                    ),
                    ts=t1,
                )
            )
            second_recs.append(
                _with_timing(
                    _make_p3a_receipt(
                        persona_id=ctx["pid"],
                        tenant_id="tenant-alpha",
                        source_event_id=f"ev-{tag}-{idx}-second",
                        attempt_id=att_2,
                        work_ref=wref,
                        tool_id="market_data_get_snapshot",
                        tool_version="1.0.0",
                        outcome="ok",
                        producer="persona_tool_broker",
                        profile_revision=ctx["rev_id"],
                        repro_status="unavailable",
                    ),
                    ts=t2,
                )
            )
        ordered_forward = [first_recs[0], second_recs[0], first_recs[1], second_recs[1]]
        return ordered_forward, first_recs, second_recs

    def _strip_embedded(receipts: list[dict[str, Any]]) -> list[dict[str, Any]]:
        cleaned: list[dict[str, Any]] = []
        for r in receipts:
            rc = dict(r)
            rc.pop("reproducibility", None)
            cleaned.append(rc)
        return cleaned

    # 1 & 2: Cross-tool and cross-version regressions across forward and reverse receipt orders.
    scenario_specs = (
        ("cross_tool", "persona_memory_recall", "1.0.0"),
        ("cross_version", "market_data_get_snapshot", "2.0.0"),
    )
    for scen_name, first_tool, first_version in scenario_specs:
        for order_name, reverse_order in (("forward", False), ("reverse", True)):
            sub = f"{scen_name}_{order_name}"
            ctx = _new_ctx(sub)
            fwd_batch, first_recs, second_recs = _make_work_pair(
                ctx,
                first_tool=first_tool,
                first_version=first_version,
                tag=sub,
            )
            batch = list(reversed(fwd_batch)) if reverse_order else fwd_batch
            _post_receipts(ctx, f"r20-{sub}-batch", batch, 201)
            init_recs = _get_recs(ctx)
            assert [r["action"] for r in init_recs] == ["retain"], (sub, init_recs)
            assert init_recs[0]["current_capability"] == "market_data_get_snapshot"
            assert init_recs[0]["current_version"] == "1.0.0"

            for idx, first_rec in enumerate(first_recs, start=1):
                _post_replay_pair(
                    ctx,
                    f"r20-{sub}-rp-{idx}",
                    {
                        "replay_receipt_id": f"rp-r20-{sub}-first-{idx}",
                        "original_attempt_id": first_rec["attempt_id"],
                        "original_source_event_id": first_rec["source_event_id"],
                        "work_ref": first_rec["work_ref"],
                        "tenant_id": "tenant-alpha",
                        "persona_id": ctx["pid"],
                        "verifier": "independent-replay-verifier",
                        "status": "diverged",
                    },
                    expected_calls=[],
                )
                recs_now = _get_recs(ctx)
                assert [r["action"] for r in recs_now] == ["retain"], (sub, idx, recs_now)
                assert recs_now[0]["grant_mutated"] is False

            _assert_md_grant_unchanged(ctx["stack"], ctx["pid"], ctx["decision_id"])
            direct = ctx["orig_produce"](
                persona_id=ctx["pid"],
                tenant_id="tenant-alpha",
                actor_id="persona-admin-1",
            )
            assert direct["produced_count"] == 0 and direct["replayed_count"] == 1
            assert [r["action"] for r in _get_recs(ctx)] == ["retain"]

            # Direct eval with embedded reproducibility stripped (independent of RES-P03-003).
            meas = ctx["stack"]["measurement_owner"].get_measurements(
                persona_id=ctx["pid"], tenant_id="tenant-alpha"
            )
            prof_state = ctx["stack"]["profile_owner"].get_profile_state(
                persona_id=ctx["pid"], tenant_id="tenant-alpha"
            )
            stripped_cands = evaluate_measurement_recommendations(
                persona_id=ctx["pid"],
                tenant_id="tenant-alpha",
                measurement_view={
                    "receipts": _strip_embedded(meas["receipts"]),
                    "replay_receipts": meas["replay_receipts"],
                },
                profile_state={**prof_state, "lifecycle_recommendations": []},
            )
            assert [c["request"].action for c in stripped_cands] == ["retain"], (sub, stripped_cands)

            # Direct eval with misplaced embedded diverged verdict on the second receipt pointing to first replay.
            first_rp_by_work = {rp["work_ref"]: rp for rp in meas["replay_receipts"]}
            misplaced_receipts: list[dict[str, Any]] = []
            second_ids = {r["source_event_id"] for r in second_recs}
            for r in meas["receipts"]:
                rc = dict(r)
                if rc.get("source_event_id") in second_ids:
                    bad_rp = first_rp_by_work[rc["work_ref"]]
                    rc["reproducibility"] = {
                        "status": "diverged",
                        "verifier": "independent-replay-verifier",
                        "replayed_at": bad_rp["replayed_at"],
                        "replay_receipt_ref": bad_rp["replay_receipt_ref"],
                        "original_attempt_id": rc["attempt_id"],
                    }
                misplaced_receipts.append(rc)
            misplaced_cands = evaluate_measurement_recommendations(
                persona_id=ctx["pid"],
                tenant_id="tenant-alpha",
                measurement_view={
                    "receipts": misplaced_receipts,
                    "replay_receipts": meas["replay_receipts"],
                },
                profile_state={**prof_state, "lifecycle_recommendations": []},
            )
            assert [c["request"].action for c in misplaced_cands] == ["retain"], (sub, misplaced_cands)

    # 3: Indistinguishable cross-tool / cross-version sources must never be presumed onto the deciding receipt.
    for scen_name, first_tool, first_version in scenario_specs:
        sub = f"ambig_{scen_name}"
        ctx = _new_ctx(sub)
        fwd_batch, first_recs, second_recs = _make_work_pair(
            ctx,
            first_tool=first_tool,
            first_version=first_version,
            shared_attempt=True,
            tag=sub,
        )
        _post_receipts(ctx, f"r20-{sub}-batch", fwd_batch, 201)
        assert [r["action"] for r in _get_recs(ctx)] == ["retain"]

        for idx, rec in enumerate(first_recs, start=1):
            _post_replay_pair(
                ctx,
                f"r20-{sub}-rp-{idx}",
                {
                    "replay_receipt_id": f"rp-r20-{sub}-{idx}",
                    "original_attempt_id": rec["attempt_id"],
                    "work_ref": rec["work_ref"],
                    "tenant_id": "tenant-alpha",
                    "persona_id": ctx["pid"],
                    "verifier": "independent-replay-verifier",
                    "status": "diverged",
                },
                expected_calls=[],
                legacy_reason="original_attempt_ambiguous",
            )
        meas_amb = ctx["stack"]["measurement_owner"].get_measurements(
            persona_id=ctx["pid"], tenant_id="tenant-alpha"
        )
        # Confirm the historical backfill put embedded diverged onto both receipts for each shared attempt.
        assert len(meas_amb["receipts"]) == 4
        assert all(r["reproducibility"]["status"] == "diverged" for r in meas_amb["receipts"])
        assert [r["action"] for r in _get_recs(ctx)] == ["retain"]
        _assert_md_grant_unchanged(ctx["stack"], ctx["pid"], ctx["decision_id"])

        prof_amb = ctx["stack"]["profile_owner"].get_profile_state(
            persona_id=ctx["pid"], tenant_id="tenant-alpha"
        )
        for mode, view_recs in (("with_embedded", meas_amb["receipts"]), ("stripped", _strip_embedded(meas_amb["receipts"]))):
            cands_amb = evaluate_measurement_recommendations(
                persona_id=ctx["pid"],
                tenant_id="tenant-alpha",
                measurement_view={"receipts": view_recs, "replay_receipts": meas_amb["replay_receipts"]},
                profile_state={**prof_amb, "lifecycle_recommendations": []},
            )
            assert [c["request"].action for c in cands_amb] == ["retain"], (sub, mode, cands_amb)

    # Direct eval: distinct producers sharing (work_ref, attempt_id, source_event_id) across tool/version or unknown version.
    ctx_dir = _new_ctx("direct_ambiguity")
    prof_dir = ctx_dir["stack"]["profile_owner"].get_profile_state(
        persona_id=ctx_dir["pid"], tenant_id="tenant-alpha"
    )
    direct_amb_cases = (
        ("same_event_diff_tool", "persona_memory_recall", "1.0.0", "1.0.0", "ev-amb-1"),
        ("same_event_diff_ver", "market_data_get_snapshot", "2.0.0", "1.0.0", "ev-amb-2"),
        ("unknown_vs_known_ver", "market_data_get_snapshot", "unknown", "1.0.0", "ev-amb-3"),
        ("both_unknown_ver", "market_data_get_snapshot", "unknown", "unknown", "ev-amb-4"),
    )
    for case_name, other_tool, other_ver, dec_ver, ev_id in direct_amb_cases:
        w1_other = {
            **_with_timing(
                _make_p3a_receipt(
                    persona_id=ctx_dir["pid"],
                    tenant_id="tenant-alpha",
                    source_event_id=ev_id,
                    attempt_id=f"att-{case_name}",
                    work_ref="w1",
                    tool_id=other_tool,
                    tool_version=other_ver,
                    outcome="ok",
                    producer="producer-a",
                    profile_revision=ctx_dir["rev_id"],
                    repro_status="unavailable",
                ),
                ts=t1,
            ),
            "outcome_category": "success",
        }
        w1_dec = {
            **_with_timing(
                _make_p3a_receipt(
                    persona_id=ctx_dir["pid"],
                    tenant_id="tenant-alpha",
                    source_event_id=ev_id,
                    attempt_id=f"att-{case_name}",
                    work_ref="w1",
                    tool_id="market_data_get_snapshot",
                    tool_version=dec_ver,
                    outcome="ok",
                    producer="producer-b",
                    profile_revision=ctx_dir["rev_id"],
                    repro_status="unavailable",
                ),
                ts=t2,
            ),
            "outcome_category": "success",
        }
        w2_dec = {
            **_with_timing(
                _make_p3a_receipt(
                    persona_id=ctx_dir["pid"],
                    tenant_id="tenant-alpha",
                    source_event_id=f"{ev_id}-w2",
                    attempt_id=f"att-{case_name}-w2",
                    work_ref="w2",
                    tool_id="market_data_get_snapshot",
                    tool_version=dec_ver,
                    outcome="ok",
                    producer="producer-b",
                    profile_revision=ctx_dir["rev_id"],
                    repro_status="unavailable",
                ),
                ts=t2,
            ),
            "outcome_category": "success",
        }
        amb_replays = [
            {
                "replay_receipt_id": f"rp-{case_name}-w1",
                "replay_receipt_ref": f"replay_receipt:rp-{case_name}-w1",
                "original_attempt_id": f"att-{case_name}",
                "original_source_event_id": ev_id,
                "work_ref": "w1",
                "tenant_id": "tenant-alpha",
                "persona_id": ctx_dir["pid"],
                "verifier": "independent-replay-verifier",
                "status": "diverged",
                "replayed_at": "2026-12-21T00:05:00Z",
            }
        ]
        # Test both without embedded and with embedded diverged backfilled on deciding receipt.
        for embedded_mode in (False, True):
            dec_copy = dict(w1_dec)
            if embedded_mode:
                dec_copy["reproducibility"] = {
                    "status": "diverged",
                    "verifier": "independent-replay-verifier",
                    "replayed_at": "2026-12-21T00:05:00Z",
                    "replay_receipt_ref": f"replay_receipt:rp-{case_name}-w1",
                    "original_attempt_id": f"att-{case_name}",
                }
            cands = evaluate_measurement_recommendations(
                persona_id=ctx_dir["pid"],
                tenant_id="tenant-alpha",
                measurement_view={"receipts": [w1_other, dec_copy, w2_dec], "replay_receipts": amb_replays},
                profile_state={**prof_dir, "lifecycle_recommendations": []},
            )
            assert [c["request"].action for c in cands] == ["retain"], (case_name, embedded_mode, cands)

    # 4: Positive controls — replays pointing to the SECOND (deciding) receipt MUST emit deprioritise then revoke.
    for scen_name, first_tool, first_version in scenario_specs:
        sub = f"pos_{scen_name}"
        ctx = _new_ctx(sub)
        fwd_batch, _first_recs, second_recs = _make_work_pair(
            ctx,
            first_tool=first_tool,
            first_version=first_version,
            tag=sub,
        )
        _post_receipts(ctx, f"r20-{sub}-batch", fwd_batch, 201)
        assert [r["action"] for r in _get_recs(ctx)] == ["retain"]

        # First deciding-receipt replay (w1) -> deprioritise 1/2.
        _post_replay_pair(
            ctx,
            f"r20-{sub}-rp-1",
            {
                "replay_receipt_id": f"rp-r20-{sub}-second-1",
                "original_attempt_id": second_recs[0]["attempt_id"],
                "original_source_event_id": second_recs[0]["source_event_id"],
                "work_ref": second_recs[0]["work_ref"],
                "tenant_id": "tenant-alpha",
                "persona_id": ctx["pid"],
                "verifier": "independent-replay-verifier",
                "status": "diverged",
            },
            expected_calls=[["market_data_get_snapshot"]],
        )
        recs_1 = _get_recs(ctx)
        assert [r["action"] for r in recs_1] == ["retain", "deprioritise"], (sub, recs_1)
        assert "1/2" in recs_1[1]["expected_effect"]
        assert recs_1[1]["grant_mutated"] is False

        # Second deciding-receipt replay (w2) -> submitted revoke 2/2 with grant unchanged.
        _post_replay_pair(
            ctx,
            f"r20-{sub}-rp-2",
            {
                "replay_receipt_id": f"rp-r20-{sub}-second-2",
                "original_attempt_id": second_recs[1]["attempt_id"],
                "original_source_event_id": second_recs[1]["source_event_id"],
                "work_ref": second_recs[1]["work_ref"],
                "tenant_id": "tenant-alpha",
                "persona_id": ctx["pid"],
                "verifier": "independent-replay-verifier",
                "status": "diverged",
            },
            expected_calls=[["market_data_get_snapshot"]],
        )
        recs_2 = _get_recs(ctx)
        assert [r["action"] for r in recs_2] == ["retain", "deprioritise", "revoke"], (sub, recs_2)
        rev = recs_2[2]
        assert rev["status"] == "submitted"
        assert rev["current_capability"] == "market_data_get_snapshot"
        assert rev["current_version"] == "1.0.0"
        assert rev["observed_work_count"] == 2
        assert sorted(rev["evidence_refs"]) == ["work_ref:w1", "work_ref:w2"]
        assert rev["grant_mutated"] is False
        _assert_md_grant_unchanged(ctx["stack"], ctx["pid"], ctx["decision_id"])
        direct_pos = ctx["orig_produce"](
            persona_id=ctx["pid"],
            tenant_id="tenant-alpha",
            actor_id="persona-admin-1",
        )
        assert direct_pos["produced_count"] == 0 and direct_pos["replayed_count"] == 1
