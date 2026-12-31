"""Service-bound HTTP E2E tests for PERSONA-TOOL-P1-B-20261201.

Exercises REAL FastAPI services (Persona write owner + Governance service), REAL
sync_and_verify_persona_tool_profile under agent_registry_lock, REAL PersonaToolBroker
(SQLite-backed), and the executable read-only acceptance probe.
"""
from __future__ import annotations

import copy
import json
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from services.runtime_auth_inbound import encode_jwt_hs256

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
    PersonaPolicyResolver,
    ToolProfile,
    evaluate_participant_action_capability,
)
from services.foundation.reliable_delivery import AtomicJsonRecordStore
from services.governance import main as gov_main
from services.governance.approval_authority import ApprovalEvidence
from services.persona.harness import HarnessSurface, PersistentHarnessOwner
from services.persona.probe_tool_profile_revision_readback import verify_profile_revision_readback
from services.persona.tool_capability_requests import PersistentToolCapabilityRequestOwner
from services.persona.tool_profile_revisions import (
    MAX_PROFILE_REVISIONS_PER_PERSONA,
    PersistentToolProfileRevisionOwner,
)
from services.persona.write_owner import (
    CreatePersonaRequest,
    PersistentCapabilitySnapshotOwner,
    PersistentPersonaOwner,
    UpsertCapabilitySnapshotRequest,
    create_app,
)

# Import PersonaToolBroker via path (matches services/openclaw-gateway-adapter/test_persona_tool_broker.py).
_ADAPTER_DIR = str(Path(__file__).resolve().parents[1] / "openclaw-gateway-adapter")
if _ADAPTER_DIR not in sys.path:
    sys.path.insert(0, _ADAPTER_DIR)
from persona_tool_broker import MCP_CONTRACTS, BrokerConfig, PersonaToolBroker  # noqa: E402


JWT_SECRET = "test-p1b-jwt-secret-0123456789abcdef"


def _current_t0() -> datetime:
    """Anchor test clock to current UTC second so Governance future-expiry validation stays deterministic across runs."""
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
            d for d in self._decisions.values()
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


def _mint_jwt(
    *,
    sub: str,
    roles: list[str],
    tenant_id: str = "tenant-alpha",
    token_kind: str = "operator",
) -> str:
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


def _valid_tcr_body(
    *,
    gap_type: str = "existing_tool_permission",
    requested_op: str = "tool_search",
    snapshot_id: str = "snap-base-1",
    data_classes: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "run_purpose": "daily_cycle",
        "session_ref": "agent:persona-alpha:openresponses-user:sess-1",
        "run_ref": "ptr-run-1",
        "packet_id": "pkt-1",
        "case_file_id": "cf-1",
        "proposal_index": 0,
        "snapshot_id": snapshot_id,
        "evidence_refs": ["persona:m1", f"capability_snapshot:{snapshot_id}"],
        "cited_case_file_item_ids": ["facts:pool_shortfall:alpha"],
        "reason": "Need native Tool Search to discover authorized research capabilities.",
        "request": {
            "capability_gap_type": gap_type,
            "research_question": "Discover governed read-only research tools for event alignment.",
            "requested_operation": requested_op,
            "capability_tags": ["tool_discovery", "read_only"],
            "why_existing_insufficient": "Current baseline profile lacks native tool_search/tool_describe.",
            "expected_input": "keyword query over session-effective tools",
            "expected_output": "bounded list of effective tool descriptors",
            "expected_artifact": "research_evidence_ref",
            "data_classes": data_classes or ["market_ohlcv"],
            "min_data_scope": "tenant-alpha read-only daily research",
            "read_write_behavior": "read_only",
            "budget": {
                "max_calls_per_run": 6,
                "max_latency_seconds": 30,
                "cost_cap_note": "bounded read-only discovery",
            },
            "acceptance_cases": ["tool_search returns verified schema metadata on matching revision"],
            "snapshot_id": snapshot_id,
        },
    }


class _SimulatedGatewayState:
    """Real OpenClaw CLI runner fixture storing agents.list in memory so sync_and_verify_persona_tool_profile runs end-to-end."""

    def __init__(self) -> None:
        self.agents: list[dict[str, Any]] = [
            {"id": "main"},
            {
                "id": "persona-alpha",
                "tenant_id": "tenant-alpha",
                "model": "gw-a/one",
                "tools": copy.deepcopy(PERSONA_AGENT_TOOL_PROFILE),
                "pantheon_tool_grants": {},
            },
            {
                "id": "persona-child-alpha",
                "tenant_id": "tenant-alpha",
                "model": "gw-a/one",
                "tools": copy.deepcopy(PERSONA_RESEARCH_CHILD_TOOL_PROFILE),
            },
        ]
        self.fail_next_set = False
        self.on_before_readback: Any = None
        self.set_calls = 0

    def runner(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        def ok(stdout: str) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(args, 0, stdout, "")

        if args[:3] == ["openclaw", "agents", "list"]:
            return ok(json.dumps(self.agents))
        if args[:4] == ["openclaw", "config", "get", "agents.defaults.model"]:
            return ok(json.dumps({"primary": "gw-a/one", "fallbacks": ["gw-b/two"]}))
        if args[:4] == ["openclaw", "config", "get", "agents.defaults.models"]:
            return ok(json.dumps({
                "gw-a/one": {"agentRuntime": {"id": "openclaw"}},
                "gw-b/two": {"agentRuntime": {"id": "openclaw"}},
            }))
        if args[:4] == ["openclaw", "config", "get", "agents.list"]:
            if callable(self.on_before_readback):
                cb = self.on_before_readback
                self.on_before_readback = None
                cb()
            return ok(json.dumps(self.agents))
        if args[:4] == ["openclaw", "config", "set", "agents.list"]:
            self.set_calls += 1
            if self.fail_next_set:
                return subprocess.CompletedProcess(args, 1, "", "gateway_timeout")
            self.agents = json.loads(args[4])
            return ok("{}")
        return ok("{}")

    def lookup(self, agent_id: str) -> dict[str, Any] | None:
        entry = copy.deepcopy(next((a for a in self.agents if a.get("id") == agent_id), None))
        if entry is None:
            return None
        merged, _drift = merge_agent_governance_metadata(entry)
        return merged


def _build_stack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, pid="persona-alpha"):
    monkeypatch.setenv("PANTHEON_RUNTIME_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_RUNTIME_JWT_SECRET", JWT_SECRET)
    monkeypatch.setenv("PANTHEON_RUNTIME_JWT_ISSUER", "pantheon-test-iss")
    monkeypatch.setenv("PANTHEON_RUNTIME_JWT_AUDIENCE", "pantheon-test-aud")
    monkeypatch.setenv("PANTHEON_GOVERNANCE_JWT_SECRET", JWT_SECRET)
    monkeypatch.setenv("PANTHEON_GOVERNANCE_JWT_ISSUER", "pantheon-test-iss")
    monkeypatch.setenv("PANTHEON_GOVERNANCE_JWT_AUDIENCE", "pantheon-test-aud")
    monkeypatch.setenv("PANTHEON_OPENCLAW_AGENT_REGISTRY_LOCK", str(tmp_path / "gateway-reg.lock"))

    t0 = _current_t0()
    clock = {"now": t0}
    now_fn = lambda: clock["now"]

    gov_store = _InMemoryGovernanceCommandStore()
    monkeypatch.setattr(gov_main, "store", gov_store)
    gov_client = TestClient(gov_main.app)

    proposer_token = _mint_jwt(sub="persona-svc", roles=["approval_proposer"], tenant_id="tenant-alpha")
    gov_reader_token = _mint_jwt(sub="persona-verifier", roles=["approval_reader"], tenant_id="tenant-alpha")

    def gov_sender(payload: dict[str, Any]) -> dict[str, Any]:
        did = payload["decision_id"]
        headers = {"Authorization": f"Bearer {proposer_token}", "Idempotency-Key": did}
        get_r = gov_client.get(f"/api/governance/approvals/{did}", headers=headers)
        if get_r.status_code == 200:
            return get_r.json()
        post_r = gov_client.post("/api/governance/approvals", json=payload, headers=headers)
        assert post_r.status_code in (200, 201), post_r.text
        return post_r.json()

    def gov_reader(decision_id: str) -> ApprovalEvidence:
        r = gov_client.get(
            f"/api/governance/approvals/{decision_id}",
            headers={"Authorization": f"Bearer {gov_reader_token}"},
        )
        if r.status_code != 200:
            from services.governance.approval_authority import ApprovalInvalid
            raise ApprovalInvalid(f"Governance returned {r.status_code}")
        return ApprovalEvidence.model_validate(r.json())

    gw = _SimulatedGatewayState()

    def gw_syncer(persona_dict: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        return sync_and_verify_persona_tool_profile(
            persona_dict,
            runner=gw.runner,
            soul_writer=lambda *_: None,
            **kwargs,
        )

    persona_owner = PersistentPersonaOwner(AtomicJsonRecordStore(tmp_path / "personas.json"))
    cap_owner = PersistentCapabilitySnapshotOwner(AtomicJsonRecordStore(tmp_path / "snapshots.json"))
    req_owner = PersistentToolCapabilityRequestOwner(
        AtomicJsonRecordStore(tmp_path / "requests.json"),
        persona_owner,
        capability_owner=cap_owner,
        governance_sender=gov_sender,
        now=now_fn,
    )
    profile_owner = PersistentToolProfileRevisionOwner(
        persona_owner,
        capability_owner=cap_owner,
        request_owner=req_owner,
        governance_reader=gov_reader,
        gateway_syncer=gw_syncer,
        now=now_fn,
    )
    harness_owner = PersistentHarnessOwner(persona_owner)
    persona_app = create_app(
        owner=persona_owner,
        capability_owner=cap_owner,
        harness_owner=harness_owner,
        tool_capability_request_owner=req_owner,
        tool_profile_revision_owner=profile_owner,
    )
    persona_client = TestClient(persona_app)

    gw.agents[1]["id"] = pid
    # Seed ordinary enrolled persona with active harness + baseline daily snapshot.
    persona_owner.create(
        CreatePersonaRequest(
            actor_id="seed",
            persona_id=pid,
            name="Alpha",
            mandate="Quantitative daily research",
            lifecycle_state="draft",
            tenant_id="tenant-alpha",
        )
    )
    # Advance to paper_owner via direct record store seed (matches existing harness/P1-A tests).
    raw_p = persona_owner._records.get(pid)
    assert raw_p is not None
    persona_owner._records.compare_and_set(pid, raw_p, {**raw_p, "lifecycle_state": "paper_owner"})
    harness_owner.initialize(pid, HarnessSurface.model_validate(_baseline_harness_surface()), "seed")

    base_state = profile_owner.get_profile_state(persona_id=pid, tenant_id="tenant-alpha")
    base_rev = base_state["active_revision"]
    cap_owner.upsert(
        UpsertCapabilitySnapshotRequest(
            actor_id="seed",
            snapshot_id="snap-base-1",
            persona_id=pid,
            capabilities=["research_note"],
            effective_tools=list(PERSONA_AGENT_TOOL_PROFILE["allow"]),
            effective_workflows=["persona_daily_cycle"],
            generated_at=t0.isoformat().replace("+00:00", "Z"),
            source_refs=[f"tool_profile_revision:{base_rev}"],
            metadata={"tenant_id": "tenant-alpha", "scope": "daily_cycle", "profile_revision": base_rev},
        )
    )

    # Seed a second persona in tenant-alpha and a consultable panel persona for negative tests.
    persona_owner.create(
        CreatePersonaRequest(
            actor_id="seed",
            persona_id="persona-beta",
            name="Beta",
            mandate="Second persona",
            lifecycle_state="draft",
            tenant_id="tenant-alpha",
        )
    )
    raw_b = persona_owner._records.get("persona-beta")
    assert raw_b is not None
    persona_owner._records.compare_and_set("persona-beta", raw_b, {**raw_b, "lifecycle_state": "paper_owner"})
    harness_owner.initialize("persona-beta", HarnessSurface.model_validate(_baseline_harness_surface()), "seed")

    persona_owner.create(
        CreatePersonaRequest(
            actor_id="seed",
            persona_id="persona-panel",
            name="Risk Panel",
            mandate="Consultation panel",
            lifecycle_state="draft",
            tenant_id="tenant-alpha",
            consult_policy_id="consult-panel.non-trading",
            metadata={"persona_class": "consult_panel", "trading": False, "consultable": True},
        )
    )

    return {
        "t0": t0,
        "clock": clock,
        "gov_client": gov_client,
        "gov_store": gov_store,
        "persona_client": persona_client,
        "persona_owner": persona_owner,
        "cap_owner": cap_owner,
        "req_owner": req_owner,
        "profile_owner": profile_owner,
        "harness_owner": harness_owner,
        "gw": gw,
        "base_rev": base_rev,
        "admin_token": _mint_jwt(sub="admin-1", roles=["persona.admin"], tenant_id="tenant-alpha"),
        "viewer_token": _mint_jwt(sub="viewer-1", roles=["viewer", "approval_reader"], tenant_id="tenant-alpha"),
        "reviewer_token": _mint_jwt(sub="gov-reviewer-1", roles=["risk_owner"], tenant_id="tenant-alpha"),
        "proposer_token": proposer_token,
        "tenant_b_token": _mint_jwt(sub="admin-b", roles=["persona.admin"], tenant_id="tenant-beta"),
    }


def _make_grant_scope(
    req_rec: dict[str, Any],
    *,
    tools: list[str] | None = None,
    decision_kind: str = "tool_use_grant",
    tool_version: str = "2026.7.1",
) -> dict[str, Any]:
    return {
        "decision_kind": decision_kind,
        "tenant_id": req_rec["tenant_id"],
        "persona_id": req_rec["persona_id"],
        "request_id": req_rec["request_id"],
        "request_version": str(req_rec["version"]),
        "content_digest": req_rec["content_digest"],
        "run_purpose": "daily_cycle",
        "granted_tools": tools if tools is not None else ["tool_search", "tool_describe"],
        "tool_version": tool_version,
        "schema_digest": "sha256:" + "d" * 64,
        "server_id": "openclaw-gateway-core",
        "data_classes": ["market_ohlcv"],
        "read_write_behavior": "read_only",
    }


def _current_mcp_grant_scope(req_rec: dict[str, Any], tool: str) -> dict[str, Any]:
    server, version, digest = MCP_CONTRACTS[tool]
    return {
        **_make_grant_scope(req_rec, tools=[tool], tool_version=version),
        "server_id": server,
        "schema_digest": digest,
    }


def _approve_in_governance(
    env: dict[str, Any],
    req_rec: dict[str, Any],
    *,
    outcome: str = "approved",
    grant_scope: dict[str, Any] | None = None,
    expires_delta_hours: int = 24,
    conditions: list[str] | None = None,
    actor_token: str | None = None,
    actor_id: str = "gov-reviewer-1",
    actor_role: str = "risk_owner",
) -> Any:
    did = req_rec["governance_decision_id"]
    tok = actor_token or env["reviewer_token"]
    exp = (env["clock"]["now"] + timedelta(hours=expires_delta_hours)).isoformat().replace("+00:00", "Z")
    body: dict[str, Any] = {
        "expected_version": 1,
        "actor_role": actor_role,
        "actor_id": actor_id,
        "outcome": outcome,
        "rationale": "Reviewed scope, version, and minimal read-only grant.",
        "expires_at": exp,
    }
    if conditions is not None:
        body["conditions"] = conditions
    if grant_scope is not None:
        body["grant_scope"] = grant_scope
    return env["gov_client"].post(
        f"/api/governance/approvals/{did}/decide",
        json=body,
        headers={"Authorization": f"Bearer {tok}", "Idempotency-Key": f"decide-{did}-{outcome}"},
    )


def test_p1b_full_e2e_approved_applied_effective_new_session_and_revocation(tmp_path, monkeypatch):
    """End-to-end proof of request -> Governance approve -> apply -> Gateway sync -> new session -> revoke across old/child/new sessions."""
    env = _build_stack(tmp_path, monkeypatch)
    p_client = env["persona_client"]
    g_client = env["gov_client"]
    admin_hdr = {"Authorization": f"Bearer {env['admin_token']}", "X-Tenant-Id": "tenant-alpha"}
    viewer_hdr = {"Authorization": f"Bearer {env['viewer_token']}", "X-Tenant-Id": "tenant-alpha"}

    # 1. Submit ToolCapabilityRequest (P1-A intake -> real Governance proposal).
    r_sub = p_client.post(
        "/api/personas/persona-alpha/tool-capability-requests",
        json=_valid_tcr_body(),
        headers={**admin_hdr, "Idempotency-Key": "p1b-e2e-req-1"},
    )
    assert r_sub.status_code == 201, r_sub.text
    req_rec = r_sub.json()
    decision_id = req_rec["governance_decision_id"]

    # 2. Proposer cannot decide its own proposal!
    self_decide = _approve_in_governance(
        env,
        req_rec,
        grant_scope=_make_grant_scope(req_rec),
        actor_token=env["proposer_token"],
        actor_id="persona-svc",
        actor_role="risk_owner",
    )
    assert self_decide.status_code in (400, 403), self_decide.text

    # Qualified reviewer decides in Governance -> APPROVED (not yet applied or effective).
    dec_r = _approve_in_governance(env, req_rec, grant_scope=_make_grant_scope(req_rec))
    assert dec_r.status_code == 200, dec_r.text
    gov_read = g_client.get(
        f"/api/governance/approvals/{decision_id}",
        headers={"Authorization": f"Bearer {env['viewer_token']}"},
    )
    assert gov_read.status_code == 200
    gov_doc = gov_read.json()
    assert gov_doc["decision"] == "approved"
    assert gov_doc["target_version"] == "1"
    assert gov_doc["proposal_content_digest"] == req_rec["content_digest"]
    assert gov_doc["metadata"]["grant_scope"]["granted_tools"] == ["tool_search", "tool_describe"]

    # Distinguish APPROVED vs APPLIED vs EFFECTIVE:
    # While only APPROVED in Governance, Persona action-capability MUST NOT have tool_search.
    cap_approved = p_client.get(
        "/api/personas/persona-alpha/action-capability?run_purpose=daily_cycle",
        headers=viewer_hdr,
    ).json()
    assert "tool_search" not in cap_approved["effective_tools"]

    # 3. APPLY via CAS against expected_base_revision -> APPLIED (pending sync, NOT yet effective!).
    apply_r = p_client.post(
        "/api/personas/persona-alpha/tool-profile/apply",
        json={
            "request_id": req_rec["request_id"],
            "decision_id": decision_id,
            "expected_base_revision": env["base_rev"],
        },
        headers={**admin_hdr, "Idempotency-Key": "apply-1"},
    )
    assert apply_r.status_code == 201, apply_r.text
    applied = apply_r.json()
    rev_r2 = applied["revision_id"]
    assert applied["state"] == "applied"
    assert applied["effective"] is False
    assert applied["base_revision_id"] == env["base_rev"]
    assert applied["active_revision"] == env["base_rev"]
    assert applied["pending_revision"] == rev_r2

    # Idempotent replay of apply returns 200 without duplicating revision.
    replay_r = p_client.post(
        "/api/personas/persona-alpha/tool-profile/apply",
        json={
            "request_id": req_rec["request_id"],
            "decision_id": decision_id,
            "expected_base_revision": env["base_rev"],
        },
        headers={**admin_hdr, "Idempotency-Key": "apply-1-retry"},
    )
    assert replay_r.status_code == 200
    assert replay_r.json()["revision_id"] == rev_r2
    assert replay_r.json()["idempotent_replay"] is True

    # While APPLIED (pending sync), action-capability STILL does NOT expose tool_search!
    cap_applied = p_client.get(
        "/api/personas/persona-alpha/action-capability?run_purpose=daily_cycle",
        headers=viewer_hdr,
    ).json()
    assert "tool_search" not in cap_applied["effective_tools"]
    assert cap_applied["pending_profile_revision"] == rev_r2
    assert cap_applied["active_profile_revision"] == env["base_rev"]

    # 4. SYNC & READBACK -> EFFECTIVE (Gateway synced + verified + immutable CapabilitySnapshot issued!).
    sync_r = p_client.post(
        "/api/personas/persona-alpha/tool-profile/sync",
        json={"revision_id": rev_r2, "decision_id": decision_id},
        headers=admin_hdr,
    )
    assert sync_r.status_code == 200, sync_r.text
    synced = sync_r.json()
    assert synced["state"] == "effective"
    assert synced["effective"] is True
    assert synced["active_revision"] == rev_r2
    assert synced["pending_revision"] is None
    snap_r2 = synced["snapshot_id"]
    assert snap_r2.startswith("snap-persona-alpha-")
    assert synced["gateway_sync"]["verified_revision"] == rev_r2

    # Verify real PersonaToolBroker wired directly to Persona owner HTTP + Gateway agents.list + Gateway catalog!
    def http_cap_get(persona_id: str, *, tenant_id: str, run_purpose: str = "daily_cycle", snapshot_id=None):
        q = f"run_purpose={run_purpose}" + (f"&snapshot_id={snapshot_id}" if snapshot_id else "")
        res = p_client.get(
            f"/api/personas/{persona_id}/action-capability?{q}",
            headers={"Authorization": f"Bearer {env['viewer_token']}", "X-Tenant-Id": tenant_id},
        )
        assert res.status_code == 200, res.text
        return res.json()

    def gw_catalog(persona_id: str, *, session_key: str):
        return {
            "status": "ok",
            "runner": "embedded",
            "deployed_version": "2026.7.1",
            "gateway_digest": "sha256:gw-p1b",
            "tools": [
                {
                    "name": t,
                    "version": "2026.7.1",
                    "server_id": "openclaw-gateway-core",
                    "schema_digest": "sha256:" + "d" * 64,
                }
                for t in ("read", PERSONA_MEMORY_RECALL_TOOL, PERSONA_MENTAL_MODEL_READ_TOOL,
                          PERSONA_CAPABILITY_SNAPSHOT_TOOL, PERSONA_PROPOSAL_TOOL, "tool_search", "tool_describe")
            ],
        }

    broker = PersonaToolBroker(
        BrokerConfig(enabled=True, token="brk-tok", state_path=str(tmp_path / "broker.sqlite")),
        agent_lookup=env["gw"].lookup,
        memory_get=lambda *a, **kw: {},
        capability_get=http_cap_get,
        gateway_catalog_get=gw_catalog,
    )
    b_auth = "Bearer brk-tok"

    # Old session bound to snap-base-1 does NOT get widened with tool_search!
    broker.register_run(
        "persona-alpha", "daily_cycle", "sess-old", tenant_id="tenant-alpha", snapshot_id="snap-base-1",
    )
    old_call = broker.handle(
        authorization=b_auth,
        authorize_only=True,
        body={
            "tool": "tool_search",
            "agent_id": "persona-alpha",
            "run_id": "run-old",
            "session_key": "agent:persona-alpha:openresponses-user:sess-old",
            "params": {"query": "events"},
        },
    )
    assert old_call.status_code == 403 and old_call.body["reason"] == "tool_not_authorized_by_owner"
    # Old session's original tools still work!
    old_read = broker.handle(
        authorization=b_auth,
        authorize_only=True,
        body={
            "tool": "read",
            "agent_id": "persona-alpha",
            "run_id": "run-old",
            "session_key": "agent:persona-alpha:openresponses-user:sess-old",
            "params": {"path": "SOUL.md"},
        },
    )
    assert old_read.status_code == 200 and old_read.body["allowed"] is True

    # New session bound to snap-r2 gets FIRST REAL ALLOWED CALL on matching version & grant!
    new_run = broker.register_run(
        "persona-alpha", "daily_cycle", "sess-new", tenant_id="tenant-alpha", snapshot_id=snap_r2,
    )
    new_call = broker.handle(
        authorization=b_auth,
        authorize_only=True,
        body={
            "tool": "tool_search",
            "agent_id": "persona-alpha",
            "run_id": "run-new",
            "session_key": "agent:persona-alpha:openresponses-user:sess-new",
            "params": {"query": "events"},
        },
    )
    assert new_call.status_code == 200
    assert new_call.body["allowed"] is True
    assert new_call.body["profile_revision"] == rev_r2

    # P0 capability snapshot call in new session confirms matching revision, tool version & tenant!
    snap_auth = broker.handle(
        authorization=b_auth,
        authorize_only=True,
        body={
            "tool": PERSONA_CAPABILITY_SNAPSHOT_TOOL,
            "agent_id": "persona-alpha",
            "run_id": "run-new",
            "session_key": "agent:persona-alpha:openresponses-user:sess-new",
            "tool_call_id": "tc-snap-r2",
            "params": {},
        },
    )
    assert snap_auth.status_code == 200
    snap_call = broker.handle(
        authorization=b_auth,
        authorize_only=False,
        body={
            "tool": PERSONA_CAPABILITY_SNAPSHOT_TOOL,
            "agent_id": "persona-alpha",
            "run_id": "run-new",
            "session_key": "agent:persona-alpha:openresponses-user:sess-new",
            "tool_call_id": "tc-snap-r2",
            "params": {},
        },
    )
    assert snap_call.status_code == 200
    snap_payload = snap_call.body["result"]
    assert snap_payload["profile_revision"] == rev_r2
    assert snap_payload["tenant_id"] == "tenant-alpha"
    eff_by_id = {item["capability_id"]: item for item in snap_payload["effective"]}
    assert "tool_search" in eff_by_id
    assert eff_by_id["tool_search"]["version"] == "2026.7.1"

    # Registered research_child linked to new_run succeeds while grant is active.
    broker.register_child_delegation(
        new_run["run_ref"],
        child_agent_id="persona-child-alpha",
        child_run_id="cr-e2e-1",
        case_ref="case-e2e-1",
    )
    broker.register_run(
        "persona-child-alpha",
        "research_child",
        "sess-child",
        tenant_id="tenant-alpha",
        parent_persona_id="persona-alpha",
        parent_run_ref=new_run["run_ref"],
        parent_snapshot_id=snap_r2,
        child_run_id="cr-e2e-1",
    )
    child_ok = broker.handle(
        authorization=b_auth,
        authorize_only=True,
        body={
            "tool": "tool_search",
            "agent_id": "persona-child-alpha",
            "run_id": "run-child",
            "session_key": "agent:persona-child-alpha:openresponses-user:sess-child",
            "params": {"query": "events"},
        },
    )
    assert child_ok.status_code == 200 and child_ok.body["allowed"] is True

    # Read-only acceptance probe verifies complete request -> decision -> revision -> action-capability alignment!
    probe_report = verify_profile_revision_readback(
        persona_get=lambda path: p_client.get(path, headers=viewer_hdr).json(),
        governance_get=lambda path: g_client.get(
            path, headers={"Authorization": f"Bearer {env['viewer_token']}"}
        ).json(),
        tenant_id="tenant-alpha",
        persona_id="persona-alpha",
        decision_id=decision_id,
    )
    assert probe_report["passed"] is True, probe_report
    assert probe_report["active_revision"] == rev_r2
    assert probe_report["decision_id"] == decision_id

    # 5. REVOKE in Governance -> IMMEDIATELY denies old session, registered child, AND brand-new session!
    rev_r = g_client.post(
        f"/api/governance/approvals/{decision_id}/revoke",
        json={"expected_version": 2, "actor_role": "risk_owner", "actor_id": "gov-reviewer-1"},
        headers={"Authorization": f"Bearer {env['reviewer_token']}", "Idempotency-Key": f"revoke-{decision_id}"},
    )
    assert rev_r.status_code == 200, rev_r.text
    assert rev_r.json()["decision_state"] == "revoked"

    # Even BEFORE reconcile-revocation (via live Governance check!), old session AND child session are denied!
    for aid, skey, rid in (
        ("persona-alpha", "agent:persona-alpha:openresponses-user:sess-new", "run-new"),
        ("persona-child-alpha", "agent:persona-child-alpha:openresponses-user:sess-child", "run-child"),
    ):
        denied_live = broker.handle(
            authorization=b_auth,
            authorize_only=True,
            body={"tool": "tool_search", "agent_id": aid, "run_id": rid, "session_key": skey, "params": {}},
        )
        assert denied_live.status_code == 403 and denied_live.body["reason"] == "capability_access_revoked"

    # Now reconcile-revocation in Persona owner -> durable tombstone + safe r3 + Gateway re-sync!
    rec_r = p_client.post(
        "/api/personas/persona-alpha/tool-profile/reconcile-revocation",
        json={"decision_id": decision_id, "reason": "governance_revoked"},
        headers=admin_hdr,
    )
    assert rec_r.status_code == 200, rec_r.text
    rec_doc = rec_r.json()
    assert rec_doc["status"] == "revoked"
    assert rec_doc["gateway_sync_status"] == "synced"
    assert decision_id in rec_doc["revoked_decisions"]
    snap_r3 = rec_doc["snapshot_id"]

    # Clearing caches and restarting broker against same SQLite state -> old, child, AND new session ALL denied!
    broker_restarted = PersonaToolBroker(
        BrokerConfig(enabled=True, token="brk-tok", state_path=str(tmp_path / "broker.sqlite")),
        agent_lookup=env["gw"].lookup,
        memory_get=lambda *a, **kw: {},
        capability_get=http_cap_get,
        gateway_catalog_get=gw_catalog,
    )
    broker_restarted.register_run(
        "persona-alpha", "daily_cycle", "sess-after-revoke", tenant_id="tenant-alpha", snapshot_id=snap_r3,
    )
    for aid, skey, rid in (
        ("persona-alpha", "agent:persona-alpha:openresponses-user:sess-new", "run-new"),
        ("persona-child-alpha", "agent:persona-child-alpha:openresponses-user:sess-child", "run-child"),
        ("persona-alpha", "agent:persona-alpha:openresponses-user:sess-after-revoke", "run-after"),
    ):
        denied_after = broker_restarted.handle(
            authorization=b_auth,
            authorize_only=True,
            body={"tool": "tool_search", "agent_id": aid, "run_id": rid, "session_key": skey, "params": {}},
        )
        assert denied_after.status_code == 403, (aid, skey, denied_after.body)


def test_p1b_rejects_invalid_expired_revoked_superseded_conditional_and_wrong_scope_decisions(tmp_path, monkeypatch):
    """Step 2 negative matrix: every invalid/wrong-scope/non-tool-use-grant case fails BEFORE profile write."""
    env = _build_stack(tmp_path, monkeypatch)
    p_client = env["persona_client"]
    admin_hdr = {"Authorization": f"Bearer {env['admin_token']}", "X-Tenant-Id": "tenant-alpha"}

    def _submit(
        key: str,
        *,
        gap_type: str = "existing_tool_permission",
        request_overrides: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload = _valid_tcr_body(gap_type=gap_type)
        if request_overrides:
            payload["request"].update(request_overrides)
        r = p_client.post(
            "/api/personas/persona-alpha/tool-capability-requests",
            json=payload,
            headers={**admin_hdr, "Idempotency-Key": key},
        )
        assert r.status_code == 201, r.text
        return r.json()

    def _apply(req_rec: dict[str, Any], *, persona_id: str = "persona-alpha", hdrs: dict[str, str] | None = None, dec_override: str | None = None):
        return p_client.post(
            f"/api/personas/{persona_id}/tool-profile/apply",
            json={
                "request_id": req_rec["request_id"],
                "decision_id": dec_override or req_rec["governance_decision_id"],
                "expected_base_revision": env["base_rev"],
            },
            headers={**(hdrs or admin_hdr), "Idempotency-Key": f"apply-{req_rec['request_id']}-{persona_id}"},
        )

    # 1. Proposed (not decided) -> 409 approval_not_decided
    req_pending = _submit("neg-pending")
    r_pend = _apply(req_pending)
    assert r_pend.status_code == 409 and r_pend.json()["detail"]["reason"] == "approval_not_decided"

    # 2. Rejected decision -> 422 approval_rejected
    req_rej = _submit("neg-rejected")
    assert _approve_in_governance(env, req_rej, outcome="rejected").status_code == 200
    r_rej = _apply(req_rej)
    assert r_rej.status_code == 422 and r_rej.json()["detail"]["reason"] == "approval_rejected"

    # 3. Approved with unsatisfied conditions -> 422 approval_conditions_unsatisfied
    req_cond = _submit("neg-cond")
    assert _approve_in_governance(
        env, req_cond, outcome="approved_with_conditions",
        conditions=["security_signoff_pending"],
        grant_scope=_make_grant_scope(req_cond),
    ).status_code == 200
    r_cond = _apply(req_cond)
    assert r_cond.status_code == 422 and r_cond.json()["detail"]["reason"] == "approval_conditions_unsatisfied"

    # 4. Expired decision -> 409 approval_expired
    req_exp = _submit("neg-exp")
    assert _approve_in_governance(
        env, req_exp, grant_scope=_make_grant_scope(req_exp), expires_delta_hours=1,
    ).status_code == 200
    env["clock"]["now"] = env["t0"] + timedelta(hours=2)
    r_exp = _apply(req_exp)
    assert r_exp.status_code == 409 and r_exp.json()["detail"]["reason"] == "approval_expired"
    env["clock"]["now"] = env["t0"]

    # 5. Revoked decision -> 409 approval_revoked
    req_rev = _submit("neg-rev")
    assert _approve_in_governance(env, req_rev, grant_scope=_make_grant_scope(req_rev)).status_code == 200
    assert env["gov_client"].post(
        f"/api/governance/approvals/{req_rev['governance_decision_id']}/revoke",
        json={"expected_version": 2, "actor_role": "risk_owner", "actor_id": "gov-reviewer-1"},
        headers={"Authorization": f"Bearer {env['reviewer_token']}", "Idempotency-Key": "rev-neg"},
    ).status_code == 200
    r_rev = _apply(req_rev)
    assert r_rev.status_code == 409 and r_rev.json()["detail"]["reason"] == "approval_revoked"

    # 6. Superseded decision -> 409 approval_superseded
    req_sup = _submit("neg-sup")
    assert _approve_in_governance(env, req_sup, grant_scope=_make_grant_scope(req_sup)).status_code == 200
    gov_dec = env["gov_store"].get(req_sup["governance_decision_id"])
    gov_dec.supersede("toolcap-newer")
    r_sup = _apply(req_sup)
    assert r_sup.status_code == 409 and r_sup.json()["detail"]["reason"] == "approval_superseded"

    # Incompatible adapter_gap without existing_adapter_ref or underlying_oss_candidate is refused pre-submission.
    r_incompat_adapter = p_client.post(
        "/api/personas/persona-alpha/tool-capability-requests",
        json=_valid_tcr_body(gap_type="adapter_gap"),
        headers={**admin_hdr, "Idempotency-Key": "neg-adapter-missing-refs"},
    )
    assert r_incompat_adapter.status_code == 422
    assert "adapter_gap_requires_existing_adapter_or_oss_ref" in r_incompat_adapter.text

    # 7. Separate decision kinds: engineering_approval, worker_activation, data_entitlement NEVER grant tool use!
    for idx, (gap_type, dkind, req_overrides) in enumerate([
        ("adapter_gap", "engineering_approval", {"existing_adapter_ref": "services/research/adapters/statsmodels_adapter.py"}),
        ("worker_activation", "worker_activation", None),
        ("source_or_entitlement_gap", "data_entitlement", None),
    ]):
        req_sep = _submit(f"neg-sep-{idx}", gap_type=gap_type, request_overrides=req_overrides)
        assert _approve_in_governance(
            env, req_sep, grant_scope=_make_grant_scope(req_sep, tools=[], decision_kind=dkind),
        ).status_code == 200
        r_sep = _apply(req_sep)
        assert r_sep.status_code == 422 and r_sep.json()["detail"]["reason"] == "decision_not_tool_use_grant"

    # 8. Cross-persona & cross-tenant reuse of valid decision fails closed!
    req_ok = _submit("neg-valid-for-alpha")
    assert _approve_in_governance(env, req_ok, grant_scope=_make_grant_scope(req_ok)).status_code == 200
    r_beta = _apply(req_ok, persona_id="persona-beta")
    assert r_beta.status_code == 404
    r_cross_tenant = _apply(
        req_ok,
        hdrs={"Authorization": f"Bearer {env['tenant_b_token']}", "X-Tenant-Id": "tenant-beta"},
    )
    assert r_cross_tenant.status_code == 404
    # Panel/consultation persona is forbidden.
    r_panel = _apply(req_ok, persona_id="persona-panel")
    assert r_panel.status_code == 403 and r_panel.json()["detail"]["reason"] == "consultation_or_non_trading_persona_forbidden"

    # 9. Forging tool_profile_state via PATCH /api/personas/{id} or HarnessPatch is rejected!
    patch_r = p_client.patch(
        "/api/personas/persona-alpha",
        json={"actor_id": "admin-1", "metadata": {"tool_profile_state": {"active_revision": "forged"}}},
        headers={"Authorization": f"Bearer {env['admin_token']}"},
    )
    assert patch_r.status_code == 422

    # 10. ToolProfile non-effective state fails closed in PersonaPolicyResolver!
    resolver = PersonaPolicyResolver(
        tool_profiles={"tp-pending": ToolProfile("tp-pending", ["read"], revision="r2", state="applied")},
    )
    res = resolver.resolve(type("P", (), {"persona_id": "p", "status": "active", "tool_profile_id": "tp-pending"})())
    assert res.denied is True and res.effective_tools == []

    # Verify ZERO profile revisions were written across all negative cases!
    state = p_client.get(
        "/api/personas/persona-alpha/tool-profile",
        headers={"Authorization": f"Bearer {env['viewer_token']}", "X-Tenant-Id": "tenant-alpha"},
    ).json()
    assert state["active_revision"] == env["base_rev"]
    assert state["pending_revision"] is None
    assert len(state["revisions"]) == 1


def test_p1b_cas_concurrent_approvals_zero_lost_updates_and_gateway_recovery(tmp_path, monkeypatch):
    """Step 3 & 4: stale base fails closed (409), two concurrent decisions compose cleanly without lost updates,
    Gateway outage leaves applied (not effective) and retries idempotently, and revoke-during-sync rolls back."""
    env = _build_stack(tmp_path, monkeypatch)
    p_client = env["persona_client"]
    admin_hdr = {"Authorization": f"Bearer {env['admin_token']}", "X-Tenant-Id": "tenant-alpha"}

    r1_req = p_client.post(
        "/api/personas/persona-alpha/tool-capability-requests",
        json=_valid_tcr_body(requested_op="tool_search"),
        headers={**admin_hdr, "Idempotency-Key": "cas-req-1"},
    ).json()
    r2_req = p_client.post(
        "/api/personas/persona-alpha/tool-capability-requests",
        json=_valid_tcr_body(requested_op="tool_describe"),
        headers={**admin_hdr, "Idempotency-Key": "cas-req-2"},
    ).json()
    assert _approve_in_governance(env, r1_req, grant_scope=_make_grant_scope(r1_req, tools=["tool_search"])).status_code == 200
    assert _approve_in_governance(env, r2_req, grant_scope=_make_grant_scope(r2_req, tools=["tool_describe"])).status_code == 200

    # Decision 1 applies cleanly onto base_rev -> rev_r2.
    a1 = p_client.post(
        "/api/personas/persona-alpha/tool-profile/apply",
        json={
            "request_id": r1_req["request_id"],
            "decision_id": r1_req["governance_decision_id"],
            "expected_base_revision": env["base_rev"],
        },
        headers={**admin_hdr, "Idempotency-Key": "cas-apply-1"},
    )
    assert a1.status_code == 201
    rev_r2 = a1.json()["revision_id"]

    # Decision 2 racing with stale base_rev FAILS CLOSED with 409 base_revision_conflict (no silent widening!).
    a2_stale = p_client.post(
        "/api/personas/persona-alpha/tool-profile/apply",
        json={
            "request_id": r2_req["request_id"],
            "decision_id": r2_req["governance_decision_id"],
            "expected_base_revision": env["base_rev"],
        },
        headers={**admin_hdr, "Idempotency-Key": "cas-apply-2-stale"},
    )
    assert a2_stale.status_code == 409
    assert a2_stale.json()["detail"]["reason"] == "base_revision_conflict"
    req2_after_conflict = p_client.get(
        f"/api/personas/persona-alpha/tool-capability-requests/{r2_req['request_id']}",
        headers=admin_hdr,
    ).json()
    assert req2_after_conflict["status"] == "apply_failed"

    # Gateway outage during sync -> 503, revision stays applied (not effective)!
    env["gw"].fail_next_set = True
    s1_fail = p_client.post(
        "/api/personas/persona-alpha/tool-profile/sync",
        json={"revision_id": rev_r2, "decision_id": r1_req["governance_decision_id"]},
        headers=admin_hdr,
    )
    assert s1_fail.status_code == 503
    assert s1_fail.json()["detail"]["reason"] == "gateway_sync_unavailable"
    st_mid = p_client.get("/api/personas/persona-alpha/tool-profile", headers=admin_hdr).json()
    assert st_mid["active_revision"] == env["base_rev"]
    assert st_mid["pending_revision"] == rev_r2

    # Gateway recovers -> retry sync completes idempotently!
    env["gw"].fail_next_set = False
    s1_ok = p_client.post(
        "/api/personas/persona-alpha/tool-profile/sync",
        json={"revision_id": rev_r2, "decision_id": r1_req["governance_decision_id"]},
        headers=admin_hdr,
    )
    assert s1_ok.status_code == 200 and s1_ok.json()["effective"] is True

    # Now re-read fresh base (rev_r2) and apply Decision 2 -> rev_r3 carries BOTH tool_search AND tool_describe!
    a2_ok = p_client.post(
        "/api/personas/persona-alpha/tool-profile/apply",
        json={
            "request_id": r2_req["request_id"],
            "decision_id": r2_req["governance_decision_id"],
            "expected_base_revision": rev_r2,
        },
        headers={**admin_hdr, "Idempotency-Key": "cas-apply-2-fresh"},
    )
    assert a2_ok.status_code == 201
    rev_r3 = a2_ok.json()["revision_id"]
    assert {"tool_search", "tool_describe"} <= set(a2_ok.json()["allowed_tools"])

    # Simulate REVOKE-DURING-SYNC race on rev_r3!
    def _revoke_mid_sync() -> None:
        env["gov_client"].post(
            f"/api/governance/approvals/{r2_req['governance_decision_id']}/revoke",
            json={"expected_version": 2, "actor_role": "risk_owner", "actor_id": "gov-reviewer-1"},
            headers={"Authorization": f"Bearer {env['reviewer_token']}", "Idempotency-Key": "rev-mid-sync"},
        )

    env["gw"].on_before_readback = _revoke_mid_sync
    s2_race = p_client.post(
        "/api/personas/persona-alpha/tool-profile/sync",
        json={"revision_id": rev_r3, "decision_id": r2_req["governance_decision_id"]},
        headers=admin_hdr,
    )
    assert s2_race.status_code == 409
    assert s2_race.json()["detail"]["reason"] == "approval_revoked_during_sync"
    # Active revision stays safe rev_r2 (Gateway rolled back to rev_r2, tool_describe NOT active!).
    st_after = p_client.get("/api/personas/persona-alpha/tool-profile", headers=admin_hdr).json()
    assert st_after["active_revision"] == rev_r2
    assert r2_req["governance_decision_id"] in st_after["revoked_decisions"]
    gw_entry = env["gw"].lookup("persona-alpha")
    assert gw_entry is not None and gw_entry["profile_revision"] == rev_r2
    assert "tool_describe" not in gw_entry["tools"]["allow"]


def test_p1b_rollback_freeze_non_resurrection_harness_enforcement_and_probe_skip(tmp_path, monkeypatch):
    """Rollback freezes new grants, never resurrects revoked grants, keeps Harness permissions enforced,
    and standalone probe exits 77 cleanly when hosted env vars are absent."""
    env = _build_stack(tmp_path, monkeypatch)
    p_client = env["persona_client"]
    admin_hdr = {"Authorization": f"Bearer {env['admin_token']}", "X-Tenant-Id": "tenant-alpha"}
    viewer_hdr = {"Authorization": f"Bearer {env['viewer_token']}", "X-Tenant-Id": "tenant-alpha"}

    # Grant tool_search -> rev_r2 effective.
    r1 = p_client.post(
        "/api/personas/persona-alpha/tool-capability-requests",
        json=_valid_tcr_body(requested_op="tool_search"),
        headers={**admin_hdr, "Idempotency-Key": "rb-req-1"},
    ).json()
    assert _approve_in_governance(env, r1, grant_scope=_make_grant_scope(r1, tools=["tool_search"])).status_code == 200
    a1 = p_client.post(
        "/api/personas/persona-alpha/tool-profile/apply",
        json={"request_id": r1["request_id"], "decision_id": r1["governance_decision_id"], "expected_base_revision": env["base_rev"]},
        headers={**admin_hdr, "Idempotency-Key": "rb-a1"},
    ).json()
    rev_r2 = a1["revision_id"]
    assert p_client.post(
        "/api/personas/persona-alpha/tool-profile/sync",
        json={"revision_id": rev_r2, "decision_id": r1["governance_decision_id"]},
        headers=admin_hdr,
    ).status_code == 200

    # Rollback to safe base_rev with freeze_new_grants=True.
    rb = p_client.post(
        "/api/personas/persona-alpha/tool-profile/rollback",
        json={"target_revision_id": env["base_rev"], "reason": "incident_drill", "freeze_new_grants": True},
        headers=admin_hdr,
    )
    assert rb.status_code == 200, rb.text
    rb_doc = rb.json()
    assert rb_doc["frozen_new_grants"] is True
    assert "tool_search" not in rb_doc["allowed_tools"]
    assert r1["governance_decision_id"] in rb_doc["revoked_decisions"]

    # Attempting to roll "back" to rev_r2 NEVER resurrects the revoked tool_search grant!
    rb2 = p_client.post(
        "/api/personas/persona-alpha/tool-profile/rollback",
        json={"target_revision_id": rev_r2, "reason": "attempt_resurrect", "freeze_new_grants": True},
        headers=admin_hdr,
    )
    assert rb2.status_code == 200
    assert "tool_search" not in rb2.json()["allowed_tools"]

    # New grant applications are frozen (503).
    r2 = p_client.post(
        "/api/personas/persona-alpha/tool-capability-requests",
        json=_valid_tcr_body(requested_op="tool_describe"),
        headers={**admin_hdr, "Idempotency-Key": "rb-req-2"},
    ).json()
    assert _approve_in_governance(env, r2, grant_scope=_make_grant_scope(r2, tools=["tool_describe"])).status_code == 200
    frozen_apply = p_client.post(
        "/api/personas/persona-alpha/tool-profile/apply",
        json={"request_id": r2["request_id"], "decision_id": r2["governance_decision_id"], "expected_base_revision": rb2.json()["active_revision"]},
        headers={**admin_hdr, "Idempotency-Key": "rb-a2"},
    )
    assert frozen_apply.status_code == 503 and frozen_apply.json()["detail"]["reason"] == "tool_profile_grants_frozen"

    # Existing Harness permissions remain enforced: removing 'read' from harness guardrails narrows effective tools.
    persona_dict = env["persona_owner"].get("persona-alpha").model_dump(mode="json")
    snap_dict = env["cap_owner"].get_for_persona("persona-alpha", "daily_cycle").model_dump(mode="json")
    restricted_persona = copy.deepcopy(persona_dict)
    # Use a valid HarnessVersion with narrowed guardrails (no 'read', only proposal+recall).
    from services.persona.harness import digest as harness_digest
    narrow_surface = _baseline_harness_surface(allowed_tools=[PERSONA_MEMORY_RECALL_TOOL, PERSONA_PROPOSAL_TOOL])
    restricted_persona["metadata"]["persona_harness"]["versions"][0]["surface"] = narrow_surface
    restricted_persona["metadata"]["persona_harness"]["versions"][0]["content_digest"] = harness_digest(narrow_surface)
    ev = evaluate_participant_action_capability(restricted_persona, snap_dict, run_purpose="daily_cycle")
    assert ev["status"] == "allowed"
    assert "read" not in ev["effective_tools"]
    assert set(ev["effective_tools"]) == {PERSONA_MEMORY_RECALL_TOOL, PERSONA_PROPOSAL_TOOL}

    # Bounded storage constant proof.
    assert MAX_PROFILE_REVISIONS_PER_PERSONA == 50

    # Standalone CLI probe exits 77 cleanly when hosted env vars are absent.
    probe_script = Path(__file__).resolve().parent / "probe_tool_profile_revision_readback.py"
    proc = subprocess.run(
        [sys.executable, str(probe_script)],
        env={"PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 77, proc.stderr
    skipped = json.loads(proc.stdout)
    assert skipped["status"] == "skipped"
    assert "PANTHEON_PERSONA_READ_TOKEN" in skipped["missing_env"]


def test_p1b_control_plane_mount_concurrent_threads_env_freeze_controls_and_bounded_pruning(tmp_path, monkeypatch):
    """Verify control-plane mount, true two-thread CAS race, env rollback switch, kill-switch controls, and bounded pruning."""
    import concurrent.futures
    import importlib.util
    from services.persona.tool_profile_revisions import _prune_bounded_state

    # 1. Verify deployed control-plane persona main.py mounts all P1-B tool-profile routes.
    cp_path = Path(__file__).resolve().parents[1] / "control-plane" / "persona" / "main.py"
    cp_dir = str(cp_path.parent)
    if cp_dir not in sys.path:
        sys.path.insert(0, cp_dir)
    spec = importlib.util.spec_from_file_location("control_plane_persona_main_p1b_check", cp_path)
    assert spec is not None and spec.loader is not None
    cp_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cp_mod)
    cp_routes = {getattr(r, "path", "") for r in cp_mod.PERSONA_OWNER_API.routes}
    for expected_route in (
        "/api/personas/{persona_id}/tool-profile",
        "/api/personas/{persona_id}/tool-profile/apply",
        "/api/personas/{persona_id}/tool-profile/sync",
        "/api/personas/{persona_id}/tool-profile/reconcile-revocation",
        "/api/personas/{persona_id}/tool-profile/rollback",
        "/api/personas/{persona_id}/tool-profile/controls",
    ):
        assert expected_route in cp_routes, f"missing route {expected_route} on control-plane persona owner app"
    cp_client = TestClient(cp_mod.app)
    assert cp_client.get("/api/personas/p1/tool-profile", headers={"X-Tenant-Id": "t1"}).status_code == 401

    # 2. True concurrent two-thread CAS race against the same expected_base_revision: exactly 1 succeeds (201), 1 fails (409).
    env = _build_stack(tmp_path, monkeypatch)
    p_client = env["persona_client"]
    admin_hdr = {"Authorization": f"Bearer {env['admin_token']}", "X-Tenant-Id": "tenant-alpha"}
    viewer_hdr = {"Authorization": f"Bearer {env['viewer_token']}", "X-Tenant-Id": "tenant-alpha"}

    req_a = p_client.post(
        "/api/personas/persona-alpha/tool-capability-requests",
        json=_valid_tcr_body(requested_op="tool_search"),
        headers={**admin_hdr, "Idempotency-Key": "race-req-a"},
    ).json()
    req_b = p_client.post(
        "/api/personas/persona-alpha/tool-capability-requests",
        json=_valid_tcr_body(requested_op="tool_describe"),
        headers={**admin_hdr, "Idempotency-Key": "race-req-b"},
    ).json()
    assert _approve_in_governance(env, req_a, grant_scope=_make_grant_scope(req_a, tools=["tool_search"])).status_code == 200
    assert _approve_in_governance(env, req_b, grant_scope=_make_grant_scope(req_b, tools=["tool_describe"])).status_code == 200

    def _call_apply(req_rec: dict[str, Any], key: str) -> int:
        return p_client.post(
            "/api/personas/persona-alpha/tool-profile/apply",
            json={
                "request_id": req_rec["request_id"],
                "decision_id": req_rec["governance_decision_id"],
                "expected_base_revision": env["base_rev"],
            },
            headers={**admin_hdr, "Idempotency-Key": key},
        ).status_code

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_call_apply, req_a, "race-apply-a")
        f2 = pool.submit(_call_apply, req_b, "race-apply-b")
        codes = sorted([f1.result(), f2.result()])
    assert codes == [201, 409], codes

    # 3. Activate winner, then test kill_switch_active via /controls endpoint.
    st = p_client.get("/api/personas/persona-alpha/tool-profile", headers=viewer_hdr).json()
    pending_id = st["pending_revision"]
    pending_rev = next(r for r in st["revisions"] if r["revision_id"] == pending_id)
    win_dec = pending_rev["grant_binding"]["decision_id"]
    win_tool = pending_rev["approved_delta"]["added_tools"][0]
    assert p_client.post(
        "/api/personas/persona-alpha/tool-profile/sync",
        json={"revision_id": pending_id, "decision_id": win_dec},
        headers=admin_hdr,
    ).status_code == 200
    cap_before_ks = p_client.get(
        "/api/personas/persona-alpha/action-capability?run_purpose=daily_cycle",
        headers=viewer_hdr,
    ).json()
    assert win_tool in cap_before_ks["effective_tools"]

    ctrl_r = p_client.post(
        "/api/personas/persona-alpha/tool-profile/controls",
        json={"frozen_new_grants": True, "kill_switch_active": True, "reason": "emergency_kill_switch"},
        headers=admin_hdr,
    )
    assert ctrl_r.status_code == 200 and ctrl_r.json()["kill_switch_active"] is True
    cap_after_ks = p_client.get(
        "/api/personas/persona-alpha/action-capability?run_purpose=daily_cycle",
        headers=viewer_hdr,
    ).json()
    assert win_tool not in cap_after_ks["effective_tools"]
    assert win_tool in cap_after_ks["revoked_tools"]
    assert cap_after_ks["kill_switch_active"] is True

    # 4. Env rollback switch PANTHEON_TOOL_PROFILE_GRANT_APPLY_ENABLED=false blocks apply (503) while reads still work.
    monkeypatch.setenv("PANTHEON_TOOL_PROFILE_GRANT_APPLY_ENABLED", "false")
    env_frozen = p_client.post(
        "/api/personas/persona-alpha/tool-profile/apply",
        json={"request_id": req_a["request_id"], "decision_id": req_a["governance_decision_id"], "expected_base_revision": pending_id},
        headers={**admin_hdr, "Idempotency-Key": "env-frozen-apply"},
    )
    assert env_frozen.status_code == 503 and env_frozen.json()["detail"]["reason"] == "tool_profile_grants_frozen"
    assert p_client.get("/api/personas/persona-alpha/tool-profile", headers=viewer_hdr).status_code == 200

    # 5. Bounded revision pruning keeps active, pending, and baseline revisions while capping total <= 50.
    synthetic_state = {
        "active_revision": "rev-59",
        "pending_revision": "rev-60",
        "revisions": [
            {"revision_id": "rev-1", "state": "superseded"},
            *[{"revision_id": f"rev-{i}", "state": "superseded"} for i in range(2, 59)],
            {"revision_id": "rev-59", "state": "effective"},
            {"revision_id": "rev-60", "state": "applied"},
        ],
        "revoked_decisions": {f"d-{i}": {} for i in range(250)},
        "applied_decisions": {f"a-{i}": f"rev-{i}" for i in range(250)},
    }
    _prune_bounded_state(synthetic_state)
    assert len(synthetic_state["revisions"]) == MAX_PROFILE_REVISIONS_PER_PERSONA
    kept_ids = {r["revision_id"] for r in synthetic_state["revisions"]}
    assert {"rev-1", "rev-59", "rev-60"} <= kept_ids
    assert len(synthetic_state["revoked_decisions"]) == 200
    assert len(synthetic_state["applied_decisions"]) == 200


def test_p1b_reopen_regressions_expired_tool_strip_superseded_sync_and_unconfigured_gov_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression coverage for PR #8526 review fixes (3), (4), and (5)."""
    env = _build_stack(tmp_path, monkeypatch)
    p_client = env["persona_client"]
    admin_hdr = {"Authorization": f"Bearer {env['admin_token']}", "X-Tenant-Id": "tenant-alpha"}
    viewer_hdr = {"Authorization": f"Bearer {env['viewer_token']}", "X-Tenant-Id": "tenant-alpha"}

    # --- Fix (3): Expired tools from base_rev must NOT leak into new_rev allowed_tools ---
    req1 = p_client.post(
        "/api/personas/persona-alpha/tool-capability-requests",
        json=_valid_tcr_body(requested_op="tool_describe"),
        headers={**admin_hdr, "Idempotency-Key": "reg3-req-1"},
    ).json()
    assert _approve_in_governance(
        env,
        req1,
        grant_scope=_make_grant_scope(req1, tools=["tool_describe"]),
        expires_delta_hours=1,
    ).status_code == 200

    apply1 = p_client.post(
        "/api/personas/persona-alpha/tool-profile/apply",
        json={
            "request_id": req1["request_id"],
            "decision_id": req1["governance_decision_id"],
            "expected_base_revision": env["base_rev"],
        },
        headers={**admin_hdr, "Idempotency-Key": "reg3-apply-1"},
    )
    assert apply1.status_code == 201, apply1.text
    r2_id = apply1.json()["revision_id"]
    assert "tool_describe" in apply1.json()["allowed_tools"]

    sync1 = p_client.post(
        "/api/personas/persona-alpha/tool-profile/sync",
        json={"revision_id": r2_id, "decision_id": req1["governance_decision_id"]},
        headers=admin_hdr,
    )
    assert sync1.status_code == 200, sync1.text

    # Advance clock past req1's 1h expiry, then apply req2 for tool_search on top of r2.
    env["clock"]["now"] = env["t0"] + timedelta(hours=2)
    req2 = p_client.post(
        "/api/personas/persona-alpha/tool-capability-requests",
        json=_valid_tcr_body(requested_op="tool_search", snapshot_id=sync1.json()["snapshot_id"]),
        headers={**admin_hdr, "Idempotency-Key": "reg3-req-2"},
    ).json()
    assert _approve_in_governance(
        env,
        req2,
        grant_scope=_make_grant_scope(req2, tools=["tool_search"]),
        expires_delta_hours=24,
    ).status_code == 200

    apply2 = p_client.post(
        "/api/personas/persona-alpha/tool-profile/apply",
        json={
            "request_id": req2["request_id"],
            "decision_id": req2["governance_decision_id"],
            "expected_base_revision": r2_id,
        },
        headers={**admin_hdr, "Idempotency-Key": "reg3-apply-2"},
    )
    assert apply2.status_code == 201, apply2.text
    r3 = apply2.json()
    r3_id = r3["revision_id"]
    assert "tool_search" in r3["allowed_tools"]
    assert "tool_search" in r3["active_grants"]
    assert "tool_describe" not in r3["allowed_tools"], "expired tool leaked from base_allow into new_rev"
    assert "tool_describe" not in r3["active_grants"]
    assert "tool_describe" in r3["approved_delta"]["removed_tools"]

    sync2 = p_client.post(
        "/api/personas/persona-alpha/tool-profile/sync",
        json={"revision_id": r3_id, "decision_id": req2["governance_decision_id"]},
        headers=admin_hdr,
    )
    assert sync2.status_code == 200, sync2.text

    # --- Fix (4): Replaying /sync on a superseded revision MUST NOT downgrade active_revision ---
    # Rewind clock briefly so req1 is still unexpired in Governance — rejection must be due to superseded state!
    env["clock"]["now"] = env["t0"] + timedelta(minutes=30)
    gw_sets_before = env["gw"].set_calls
    superseded_sync = p_client.post(
        "/api/personas/persona-alpha/tool-profile/sync",
        json={"revision_id": r2_id, "decision_id": req1["governance_decision_id"]},
        headers=admin_hdr,
    )
    assert superseded_sync.status_code == 409, superseded_sync.text
    assert superseded_sync.json()["detail"]["reason"] == "revision_not_activatable"
    assert env["gw"].set_calls == gw_sets_before, "superseded sync must not touch Gateway"
    st_after = p_client.get("/api/personas/persona-alpha/tool-profile", headers=viewer_hdr).json()
    assert st_after["active_revision"] == r3_id

    # Idempotent replay on the current active effective revision r3 still succeeds without re-syncing Gateway.
    env["clock"]["now"] = env["t0"] + timedelta(hours=2)
    idem_sync = p_client.post(
        "/api/personas/persona-alpha/tool-profile/sync",
        json={"revision_id": r3_id, "decision_id": req2["governance_decision_id"]},
        headers=admin_hdr,
    )
    assert idem_sync.status_code == 200 and idem_sync.json()["idempotent_replay"] is True
    assert env["gw"].set_calls == gw_sets_before

    # --- Fix (5): live_verify_active_grants MUST fail closed on dynamic grants when Governance reader is unconfigured ---
    cap_with_reader = p_client.get(
        "/api/personas/persona-alpha/action-capability?run_purpose=daily_cycle",
        headers=viewer_hdr,
    ).json()
    assert "tool_search" in cap_with_reader["effective_tools"]

    for var in ("GOVERNANCE_SERVICE_URL", "GOVERNANCE_API_URL", "PANTHEON_GOVERNANCE_URL"):
        monkeypatch.delenv(var, raising=False)
    env["profile_owner"]._governance_reader = None

    cap_without_reader = p_client.get(
        "/api/personas/persona-alpha/action-capability?run_purpose=daily_cycle",
        headers=viewer_hdr,
    ).json()
    assert "tool_search" not in cap_without_reader["effective_tools"], "must fail closed when gov reader unconfigured"
    assert "tool_search" in cap_without_reader["revoked_tools"]
    assert PERSONA_MEMORY_RECALL_TOOL in cap_without_reader["effective_tools"]
    assert PERSONA_PROPOSAL_TOOL in cap_without_reader["effective_tools"]


def test_r3_p1b_strict_allowlist_capability_binding_and_lifecycle_repros(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R3 reproductions: admin-tool block, capability binding, re-grant after revoke/rollback,
    inherited pending revoke without Gateway leak or 409 wedge, tenant-less fail-closed,
    authorize pin checks, post-sync outage Gateway rollback, and CAS failure reporting."""
    from services.governance.approval_authority import ApprovalUnavailable
    from services.persona.tool_profile_revisions import ToolProfileRevisionError

    env = _build_stack(tmp_path, monkeypatch)
    p_client = env["persona_client"]
    admin_hdr = {"Authorization": f"Bearer {env['admin_token']}", "X-Tenant-Id": "tenant-alpha"}
    viewer_hdr = {"Authorization": f"Bearer {env['viewer_token']}", "X-Tenant-Id": "tenant-alpha"}

    def _submit(idem: str, op: str, reason: str | None = None) -> dict[str, Any]:
        body = _valid_tcr_body(requested_op=op)
        if reason:
            body["reason"] = reason
        r = p_client.post(
            "/api/personas/persona-alpha/tool-capability-requests",
            json=body,
            headers={**admin_hdr, "Idempotency-Key": idem},
        )
        assert r.status_code == 201, r.text
        return r.json()

    def _apply(req: dict[str, Any], base: str, idem: str) -> Any:
        return p_client.post(
            "/api/personas/persona-alpha/tool-profile/apply",
            json={
                "request_id": req["request_id"],
                "decision_id": req["governance_decision_id"],
                "expected_base_revision": base,
            },
            headers={**admin_hdr, "Idempotency-Key": idem},
        )

    def _sync(rev_id: str, dec_id: str) -> Any:
        return p_client.post(
            "/api/personas/persona-alpha/tool-profile/sync",
            json={"revision_id": rev_id, "decision_id": dec_id},
            headers=admin_hdr,
        )

    def _revoke_gov(dec_id: str, idem: str) -> None:
        r = env["gov_client"].post(
            f"/api/governance/approvals/{dec_id}/revoke",
            json={"expected_version": 2, "actor_role": "risk_owner", "actor_id": "gov-reviewer-1"},
            headers={"Authorization": f"Bearer {env['reviewer_token']}", "Idempotency-Key": idem},
        )
        assert r.status_code == 200, r.text

    def _http_cap_get(persona_id: str, *, tenant_id: str, run_purpose: str = "daily_cycle", snapshot_id: str | None = None):
        q = f"run_purpose={run_purpose}" + (f"&snapshot_id={snapshot_id}" if snapshot_id else "")
        return p_client.get(
            f"/api/personas/{persona_id}/action-capability?{q}",
            headers={"Authorization": f"Bearer {env['viewer_token']}", "X-Tenant-Id": tenant_id},
        ).json()

    # 1. OpenClaw admin/remote/group tools AND unrelated allowlisted tools refused at Governance decide.
    req_admin = _submit("r3-admin-1", "tool_search")
    for bad_tools in (
        ["gateway", "nodes"],
        ["message"],
        ["sessions_send"],
        ["canvas"],
        ["group:*"],
        ["market_data_get_snapshot"],  # allowlisted, but does not match requested tool_search
    ):
        resp = _approve_in_governance(env, req_admin, grant_scope=_make_grant_scope(req_admin, tools=bad_tools))
        assert resp.status_code == 400, (bad_tools, resp.text)

    # 2. Inherited revoked grant in pending revision MUST NOT reach Gateway and MUST NOT wedge B.
    req_a = _submit("r3-inh-a", "tool_search")
    req_b = _submit("r3-inh-b", "tool_describe")
    assert _approve_in_governance(env, req_a, grant_scope=_make_grant_scope(req_a, tools=["tool_search"])).status_code == 200
    assert _approve_in_governance(env, req_b, grant_scope=_make_grant_scope(req_b, tools=["tool_describe"])).status_code == 200
    ra_id = _apply(req_a, env["base_rev"], "r3-inh-a1").json()["revision_id"]
    rb_id = _apply(req_b, ra_id, "r3-inh-b1").json()["revision_id"]
    _revoke_gov(req_a["governance_decision_id"], "r3-inh-rev-a")
    rec_a = p_client.post(
        "/api/personas/persona-alpha/tool-profile/reconcile-revocation",
        json={"decision_id": req_a["governance_decision_id"], "reason": "gov_revoked"},
        headers=admin_hdr,
    )
    assert rec_a.status_code == 200, rec_a.text
    # Stale pending rb cannot sync A's revoked grant to Gateway!
    sync_stale = _sync(rb_id, req_b["governance_decision_id"])
    assert sync_stale.status_code == 409, sync_stale.text
    gw_now = env["gw"].lookup("persona-alpha")
    assert "tool_search" not in gw_now["tools"]["allow"]
    assert "tool_search" not in gw_now.get("pantheon_tool_grants", {})
    # Re-applying valid decision B onto active_revision succeeds cleanly without tool_search!
    reapply_b = _apply(req_b, rec_a.json()["active_revision"], "r3-inh-b2")
    assert reapply_b.status_code == 201, reapply_b.text
    rb2_id = reapply_b.json()["revision_id"]
    assert rb2_id != rb_id
    assert "tool_search" not in reapply_b.json()["allowed_tools"]
    assert "tool_describe" in reapply_b.json()["allowed_tools"]
    sync_b2 = _sync(rb2_id, req_b["governance_decision_id"])
    assert sync_b2.status_code == 200 and sync_b2.json()["effective"] is True
    assert "tool_search" not in env["gw"].lookup("persona-alpha")["tools"]["allow"]
    assert "tool_describe" in env["gw"].lookup("persona-alpha")["tools"]["allow"]

    # 3. Stuck pending revision after active revoke (synced A -> pending B -> revoke A -> re-apply B cleanly).
    req_c = _submit("r3-st-c", "tool_search", reason="Need tool_search for stuck pending test.")
    assert _approve_in_governance(env, req_c, grant_scope=_make_grant_scope(req_c, tools=["tool_search"])).status_code == 200
    rc_id = _apply(req_c, sync_b2.json()["active_revision"], "r3-st-c1").json()["revision_id"]
    sync_c = _sync(rc_id, req_c["governance_decision_id"])
    assert sync_c.status_code == 200
    snap_c = sync_c.json()["snapshot_id"]
    req_d = _submit("r3-st-d", "read_action_evidence_segment", reason="Need evidence segment continuation.")
    assert _approve_in_governance(
        env, req_d, grant_scope=_make_grant_scope(req_d, tools=["read_action_evidence_segment"])
    ).status_code == 200
    rd_id = _apply(req_d, rc_id, "r3-st-d1").json()["revision_id"]
    _revoke_gov(req_c["governance_decision_id"], "r3-st-rev-c")
    rec_c = p_client.post(
        "/api/personas/persona-alpha/tool-profile/reconcile-revocation",
        json={"decision_id": req_c["governance_decision_id"], "reason": "gov_revoked"},
        headers=admin_hdr,
    )
    assert rec_c.status_code == 200
    assert rec_c.json()["pending_revision"] is None
    reapply_d = _apply(req_d, rec_c.json()["active_revision"], "r3-st-d2")
    assert reapply_d.status_code == 201 and reapply_d.json()["idempotent_replay"] is False
    sync_d = _sync(reapply_d.json()["revision_id"], req_d["governance_decision_id"])
    assert sync_d.status_code == 200 and sync_d.json()["effective"] is True

    # 4. Re-grant after revoke works on new revision/snapshot while old revoked snapshot stays denied!
    req_c2 = _submit("r3-regrant-c2", "tool_search", reason="Re-grant tool_search after earlier revoke.")
    assert _approve_in_governance(env, req_c2, grant_scope=_make_grant_scope(req_c2, tools=["tool_search"])).status_code == 200
    rc2_id = _apply(req_c2, sync_d.json()["active_revision"], "r3-regrant-c2-a").json()["revision_id"]
    sync_c2 = _sync(rc2_id, req_c2["governance_decision_id"])
    assert sync_c2.status_code == 200 and sync_c2.json()["effective"] is True
    snap_c2 = sync_c2.json()["snapshot_id"]
    cap_new = _http_cap_get("persona-alpha", tenant_id="tenant-alpha", snapshot_id=snap_c2)
    assert "tool_search" in cap_new["effective_tools"]
    assert "tool_search" not in cap_new["revoked_tools"]
    cap_old_revoked = _http_cap_get("persona-alpha", tenant_id="tenant-alpha", snapshot_id=snap_c)
    assert "tool_search" not in cap_old_revoked["effective_tools"]

    # 5. Tenant-less daily_cycle fails closed AND authorize verifies version/schema/server grant pins!
    gw_pin_state = {"version": "2026.7.1", "schema_digest": "sha256:" + "d" * 64, "server_id": "openclaw-gateway-core"}
    broker = PersonaToolBroker(
        BrokerConfig(enabled=True, token="t-r3", state_path=str(tmp_path / "b-r3.sqlite")),
        agent_lookup=env["gw"].lookup,
        memory_get=lambda *a, **k: {},
        capability_get=_http_cap_get,
        gateway_catalog_get=lambda pid, *, session_key: {
            "status": "ok",
            "tools": [{
                "name": "tool_search",
                "version": gw_pin_state["version"],
                "schema_digest": gw_pin_state["schema_digest"],
                "server_id": gw_pin_state["server_id"],
            }],
        },
    )
    broker.register_run("persona-alpha", "daily_cycle", "sess-tenantless")
    tl_res = broker.handle(
        authorization="Bearer t-r3",
        authorize_only=True,
        body={
            "tool": "tool_search",
            "agent_id": "persona-alpha",
            "run_id": "run-tl",
            "session_key": "agent:persona-alpha:openresponses-user:sess-tenantless",
            "params": {},
        },
    )
    assert tl_res.status_code == 403 and tl_res.body["reason"] == "session_tenant_binding_missing"

    broker.register_run("persona-alpha", "daily_cycle", "sess-pinned", tenant_id="tenant-alpha", snapshot_id=snap_c2)
    ok_res = broker.handle(
        authorization="Bearer t-r3",
        authorize_only=True,
        body={
            "tool": "tool_search",
            "agent_id": "persona-alpha",
            "run_id": "run-pin",
            "session_key": "agent:persona-alpha:openresponses-user:sess-pinned",
            "params": {},
        },
    )
    assert ok_res.status_code == 200 and ok_res.body["allowed"] is True

    # Drift version, schema_digest, server_id one by one -> each MUST fail closed at authorize!
    for field_name, drifted_val, expected_reason in (
        ("version", "2026.9.9-drifted", "tool_version_mismatch"),
        ("schema_digest", "sha256:" + "f" * 64, "schema_digest_mismatch"),
        ("server_id", "evil-rogue-server", "server_identity_mismatch"),
    ):
        orig_val = gw_pin_state[field_name]
        gw_pin_state[field_name] = drifted_val
        drifted_res = broker.handle(
            authorization="Bearer t-r3",
            authorize_only=True,
            body={
                "tool": "tool_search",
                "agent_id": "persona-alpha",
                "run_id": "run-pin",
                "session_key": "agent:persona-alpha:openresponses-user:sess-pinned",
                "params": {},
            },
        )
        gw_pin_state[field_name] = orig_val
        assert drifted_res.status_code == 403 and drifted_res.body["reason"] == expected_reason

    # 6. Post-sync Governance outage reconciles Gateway back to owner's previous active revision!
    req_po = _submit("r3-po-1", "market_data_get_snapshot", reason="Need governed market snapshot.")
    assert _approve_in_governance(
        env, req_po, grant_scope=_current_mcp_grant_scope(req_po, "market_data_get_snapshot")
    ).status_code == 200
    pre_po_active = sync_c2.json()["active_revision"]
    r_po_id = _apply(req_po, pre_po_active, "r3-po-a1").json()["revision_id"]
    po = env["profile_owner"]
    real_reader = po._governance_reader
    sets_before = env["gw"].set_calls

    def flaky_reader(did: str):
        if env["gw"].set_calls > sets_before:
            raise ApprovalUnavailable("governance timeout after gateway write")
        return real_reader(did)

    po._governance_reader = flaky_reader
    try:
        po_sync = _sync(r_po_id, req_po["governance_decision_id"])
    finally:
        po._governance_reader = real_reader
    assert po_sync.status_code == 503 and po_sync.json()["detail"]["reason"] == "governance_unavailable"
    gw_after_po = env["gw"].lookup("persona-alpha")
    assert str(gw_after_po["profile_revision"]).startswith(f"{pre_po_active}:quarantine:")
    assert "market_data_get_snapshot" not in gw_after_po["tools"]["allow"]
    assert "tool_search" not in gw_after_po["tools"]["allow"]
    assert gw_after_po.get("pantheon_tool_grants", {}) == {}
    st_after_po = po.get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    assert st_after_po["active_revision"] == pre_po_active
    r_po_act = next(r for r in st_after_po["revisions"] if r["revision_id"] == pre_po_active)
    assert r_po_act["gateway_sync"]["verified"] is False and r_po_act["gateway_sync"]["pending_retry"] is True
    rec_po = po.reconcile_pending_active_gateway_sync(
        persona_id="persona-alpha",
        tenant_id="tenant-alpha",
        actor_id="ops",
    )
    assert rec_po["gateway_sync_status"] == "synced"
    gw_recovered = env["gw"].lookup("persona-alpha")
    assert gw_recovered["profile_revision"] == pre_po_active
    assert "tool_search" in gw_recovered["tools"]["allow"]
    assert "market_data_get_snapshot" not in gw_recovered["tools"]["allow"]

    # 7. Revoke AND rollback fail closed (409 concurrent_profile_update) when CAS never commits!
    _revoke_gov(req_c2["governance_decision_id"], "r3-cas-rev")
    store = env["persona_owner"]._records
    real_cas = store.compare_and_set

    def losing_cas(key: str, expected: Any, new: Any):
        if key == "persona-alpha":
            return False, store.get(key)
        return real_cas(key, expected, new)

    monkeypatch.setattr(store, "compare_and_set", losing_cas)
    try:
        with pytest.raises(ToolProfileRevisionError) as rev_exc:
            po.reconcile_revocation(
                persona_id="persona-alpha",
                tenant_id="tenant-alpha",
                decision_id=req_c2["governance_decision_id"],
                actor_id="ops",
            )
        assert rev_exc.value.status_code == 409 and rev_exc.value.reason == "concurrent_profile_update"

        with pytest.raises(ToolProfileRevisionError) as rb_exc:
            po.rollback_to_safe_revision(
                persona_id="persona-alpha",
                tenant_id="tenant-alpha",
                target_revision_id=env["base_rev"],
                reason="cas failure test",
                actor_id="ops",
            )
        assert rb_exc.value.status_code == 409 and rb_exc.value.reason == "concurrent_profile_update"
    finally:
        monkeypatch.setattr(store, "compare_and_set", real_cas)


def test_r1_r4_http_gateway_sync_without_cli_and_revision_snapshot_pruning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """AC1+AC2+AC3:
    1. Hosted P1-B HTTP Gateway syncer works over authenticated HTTP without any local openclaw CLI.
    2. _prune_bounded_state strictly enforces <= 50 revisions while protecting baseline r1, active, and pending.
    3. PersistentCapabilitySnapshotOwner.upsert prunes excess snapshots to <= 50/persona preserving latest per scope.
    4. persona_policy_resolver authorizes v3 + read_action_evidence_segment by default for dev cohort daily_cycle,
       reverts to v2 under PANTHEON_PERSONA_NATIVE_V3_ENABLED=false, and keeps panel/research_readonly/consultation locked."""
    import importlib
    from integrations.openclaw.persona_agent_sync import (
        DEFAULT_P0C_V3_ACTIVE_PERSONA_IDS,
        PERSONA_ACTION_EVIDENCE_SEGMENT_TOOL,
        persona_agent_runtime_policy,
    )
    from services.persona.tool_profile_revisions import (
        MAX_PROFILE_REVISIONS_PER_PERSONA,
        _prune_bounded_state,
        http_gateway_tool_profile_syncer,
    )
    from services.persona.write_owner import (
        CreatePersonaRequest,
        MAX_CAPABILITY_SNAPSHOTS_PER_PERSONA,
        PersistentCapabilitySnapshotOwner,
        UpsertCapabilitySnapshotRequest,
    )

    # 1. Hosted HTTP Gateway syncer wired to real openclaw-gateway-adapter route (no container-local openclaw CLI).
    env = _build_stack(tmp_path, monkeypatch)
    adapter_dir = str(Path(__file__).resolve().parents[1] / "openclaw-gateway-adapter")
    if adapter_dir not in sys.path:
        sys.path.insert(0, adapter_dir)
    adapter_main = importlib.import_module("main")
    adapter_client = TestClient(adapter_main.app)
    monkeypatch.setattr(adapter_main, "_ASSISTANT_SERVICE_TOKEN", "r1-adapter-tok")
    monkeypatch.setattr(adapter_main, "_ASSISTANT_SERVICE_AUTH_REQUIRED", True)
    monkeypatch.setattr(adapter_main, "_gateway_state_agent_runner", env["gw"].runner)
    monkeypatch.setattr(adapter_main, "_gateway_state_soul_writer", lambda *_: None)
    monkeypatch.setattr(adapter_main, "_OPENCLAW_AGENT_WORKSPACE_ROOT", tmp_path / "workspaces")

    def _adapter_transport(req, timeout=15.0):
        path = req.full_url.replace("http://adapter.local", "")
        headers = {k: v for k, v in req.header_items()}
        body = json.loads(req.data.decode("utf-8")) if req.data else None
        resp = adapter_client.post(path, json=body, headers=headers)
        assert resp.status_code == 200, resp.text
        return resp.json()

    http_syncer = http_gateway_tool_profile_syncer(
        "http://adapter.local",
        "r1-adapter-tok",
        transport=_adapter_transport,
    )
    env["profile_owner"]._gateway_syncer = http_syncer

    admin_hdr = {"Authorization": f"Bearer {env['admin_token']}", "X-Tenant-Id": "tenant-alpha"}
    req = env["persona_client"].post(
        "/api/personas/persona-alpha/tool-capability-requests",
        json=_valid_tcr_body(requested_op="market_data_get_snapshot"),
        headers={**admin_hdr, "Idempotency-Key": "r1-http-sync-1"},
    ).json()
    assert _approve_in_governance(
        env, req, grant_scope=_make_grant_scope(req, tools=["market_data_get_snapshot"])
    ).status_code == 200
    applied = env["persona_client"].post(
        "/api/personas/persona-alpha/tool-profile/apply",
        json={
            "request_id": req["request_id"],
            "decision_id": req["governance_decision_id"],
            "expected_base_revision": env["base_rev"],
        },
        headers={**admin_hdr, "Idempotency-Key": "r1-http-sync-a1"},
    )
    assert applied.status_code == 201, applied.text
    synced = env["persona_client"].post(
        "/api/personas/persona-alpha/tool-profile/sync",
        json={"revision_id": applied.json()["revision_id"], "decision_id": req["governance_decision_id"]},
        headers=admin_hdr,
    )
    assert synced.status_code == 200 and synced.json()["effective"] is True, synced.text
    assert "market_data_get_snapshot" in env["gw"].lookup("persona-alpha")["tools"]["allow"]

    # 2. _prune_bounded_state strictly enforces <= 50 revisions even with 65 non-terminal historical revisions!
    revs = [
        {
            "revision_id": f"ptp-p-r{i}:digest",
            "revision_number": i,
            "state": "effective" if i < 65 else "pending",
            "active_grants": {"tool_search": {"governance_decision_id": f"dec-{i}"}} if i in (60, 65) else {},
        }
        for i in range(1, 66)
    ]
    state = {
        "active_revision": "ptp-p-r60:digest",
        "pending_revision": "ptp-p-r65:digest",
        "revisions": revs,
        "revoked_decisions": {f"rev-{i}": {"revoked_at": f"2026-12-01T00:00:{i:02d}Z"} for i in range(250)},
        "applied_decisions": {f"dec-{i}": f"ptp-p-r{i}:digest" for i in range(250)},
    }
    _prune_bounded_state(state)
    pruned = state
    assert len(pruned["revisions"]) == MAX_PROFILE_REVISIONS_PER_PERSONA
    kept_ids = {r["revision_id"] for r in pruned["revisions"]}
    assert "ptp-p-r1:digest" in kept_ids
    assert "ptp-p-r60:digest" in kept_ids
    assert "ptp-p-r65:digest" in kept_ids
    assert len(pruned["revoked_decisions"]) <= 200
    assert len(pruned["applied_decisions"]) <= 200
    assert "dec-60" in pruned["applied_decisions"] and "dec-65" in pruned["applied_decisions"]

    # 3. PersistentCapabilitySnapshotOwner prunes snapshots to <= 50/persona while preserving latest per scope!
    cap_owner = PersistentCapabilitySnapshotOwner.from_json_path(tmp_path / "cap_prune.json")
    for idx in range(60):
        scope = "research_readonly" if idx == 0 else "daily_cycle"
        ts = (datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc) + timedelta(minutes=idx)).isoformat().replace("+00:00", "Z")
        cap_owner.upsert(
            UpsertCapabilitySnapshotRequest(
                snapshot_id=f"snap-{idx:03d}",
                persona_id="persona-prune-cap",
                actor_id="test-actor",
                generated_at=ts,
                effective_tools=["persona_capability_snapshot"],
                effective_skills=[],
                capabilities=["research_read"],
                restrictions=[],
                source_refs=[f"persona-svc:snap-{idx:03d}"],
                metadata={"tenant_id": "tenant-alpha", "scope": scope, "run_purpose": scope},
            )
        )
    remaining = [
        r for r in cap_owner._records.list_all()
        if isinstance(r, dict) and r.get("persona_id") == "persona-prune-cap"
    ]
    assert len(remaining) <= MAX_CAPABILITY_SNAPSHOTS_PER_PERSONA
    # Latest snapshot for BOTH scopes preserved!
    assert cap_owner.get("snap-000").snapshot_id == "snap-000"
    assert cap_owner.get_for_persona("persona-prune-cap", "daily_cycle").snapshot_id == "snap-059"

    # 4. persona_policy_resolver: cohort daily_cycle authorizes v3 + read_action_evidence_segment by default,
    #    reverts on rollback flag, and keeps panel_interpretation / research_readonly / consultation locked!
    cohort_pid = DEFAULT_P0C_V3_ACTIVE_PERSONA_IDS[0]
    env["persona_owner"].create(
        CreatePersonaRequest(
            actor_id="test-actor",
            persona_id=cohort_pid,
            name="Cohort Alpha",
            mandate="TW equity",
            tenant_id="tenant-alpha",
        )
    )
    raw_cohort = env["persona_owner"]._records.get(cohort_pid)
    assert env["persona_owner"]._records.compare_and_set(
        cohort_pid, raw_cohort, {**raw_cohort, "lifecycle_state": "paper_owner"}
    )[0]
    env["harness_owner"].initialize(cohort_pid, HarnessSurface.model_validate(_baseline_harness_surface()), "test-actor")
    env["cap_owner"].upsert(
        UpsertCapabilitySnapshotRequest(
            snapshot_id=f"snap-{cohort_pid}-legacy",
            persona_id=cohort_pid,
            actor_id="test-actor",
            generated_at="2026-12-07T00:00:00Z",
            effective_tools=list(persona_agent_runtime_policy()["tools"]["allow"]),
            effective_workflows=["persona_daily_cycle"],
            effective_skills=[],
            capabilities=["research_note"],
            restrictions=[],
            source_refs=["persona-svc:legacy-v2"],
            metadata={"tenant_id": "tenant-alpha", "scope": "daily_cycle", "run_purpose": "daily_cycle", "access_status": "active"},
        )
    )
    viewer_hdr = {"Authorization": f"Bearer {env['viewer_token']}", "X-Tenant-Id": "tenant-alpha"}
    monkeypatch.delenv("PANTHEON_PERSONA_NATIVE_V3_ENABLED", raising=False)
    cap_daily = env["persona_client"].get(
        f"/api/personas/{cohort_pid}/action-capability?run_purpose=daily_cycle", headers=viewer_hdr
    ).json()
    assert "tool_search" in cap_daily["effective_tools"]
    assert "sessions_spawn" in cap_daily["effective_tools"]
    assert PERSONA_ACTION_EVIDENCE_SEGMENT_TOOL in cap_daily["effective_tools"]

    cap_panel = env["persona_client"].get(
        f"/api/personas/{cohort_pid}/action-capability?run_purpose=panel_interpretation", headers=viewer_hdr
    ).json()
    assert "tool_search" not in cap_panel["effective_tools"]
    assert PERSONA_ACTION_EVIDENCE_SEGMENT_TOOL not in cap_panel["effective_tools"]

    cap_consult = env["persona_client"].get(
        f"/api/personas/{cohort_pid}/action-capability?run_purpose=consultation", headers=viewer_hdr
    ).json()
    assert "tool_search" not in cap_consult["effective_tools"]
    assert "sessions_spawn" not in cap_consult["effective_tools"]
    assert PERSONA_ACTION_EVIDENCE_SEGMENT_TOOL not in cap_consult["effective_tools"]
    cap_consult_persona = env["persona_client"].get(
        "/api/personas/persona-panel/action-capability?run_purpose=consultation", headers=viewer_hdr
    ).json()
    assert cap_consult_persona["effective_tools"] == []

    monkeypatch.setenv("PANTHEON_PERSONA_NATIVE_V3_ENABLED", "false")
    cap_rb = env["persona_client"].get(
        f"/api/personas/{cohort_pid}/action-capability?run_purpose=daily_cycle", headers=viewer_hdr
    ).json()
    assert "tool_search" not in cap_rb["effective_tools"]
    assert PERSONA_ACTION_EVIDENCE_SEGMENT_TOOL not in cap_rb["effective_tools"]
    assert set(cap_rb["effective_tools"]) <= set(persona_agent_runtime_policy()["tools"]["allow"])




def test_r1_p1b_native_v3_survives_grant_revoke_rollback_profile_derivation(monkeypatch: pytest.MonkeyPatch) -> None:
    """P0-C v3 native tools must not be stripped when a revision derives a new profile from a v3 base."""
    from integrations.openclaw.persona_agent_sync import (
        PERSONA_NATIVE_AGENT_TOOL_PROFILE,
        build_governed_persona_tool_profile,
    )
    from services.persona import tool_profile_revisions as tpr

    monkeypatch.delenv("PANTHEON_PERSONA_NATIVE_V3_ENABLED", raising=False)
    monkeypatch.setenv("PANTHEON_PERSONA_NATIVE_V3_PERSONA_IDS", "none")
    v3_rev = {"allowed_tools": list(PERSONA_NATIVE_AGENT_TOOL_PROFILE["allow"])}
    v2_rev = {"allowed_tools": list(PERSONA_AGENT_TOOL_PROFILE["allow"])}
    assert tpr._native_v3_enabled_for_revision(v3_rev, "persona-x") is True
    assert tpr._native_v3_enabled_for_revision(v2_rev, "persona-x") is False
    profile = build_governed_persona_tool_profile(
        extra_granted_tools=["market_data_get_snapshot"],
        enable_native_search_and_subagent=tpr._native_v3_enabled_for_revision(v3_rev, "persona-x"),
    )
    assert set(PERSONA_NATIVE_AGENT_TOOL_PROFILE["allow"]) <= set(profile["allow"])
    # Single rollback switch still reverts to v2.
    monkeypatch.setenv("PANTHEON_PERSONA_NATIVE_V3_ENABLED", "false")
    assert tpr._native_v3_enabled_for_revision(v3_rev, "persona-x") is False


def test_p03_reconcile_revocation_rejects_undecided_or_rejected_and_executes_approved_tool_revoke_and_prunes_expired_recs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify reconcile_revocation fails closed on proposed/rejected decisions, executes approved
    decision_kind=tool_revoke cleanly, and _prune_bounded_state drops expired/rejected recs first."""
    from services.persona.tool_profile_revisions import (
        MAX_LIFECYCLE_RECOMMENDATIONS_PER_PERSONA,
        ToolProfileRevisionError,
        _prune_bounded_state,
    )

    env = _build_stack(tmp_path, monkeypatch)
    admin_hdr = {"Authorization": f"Bearer {env['admin_token']}", "X-Tenant-Id": "tenant-alpha"}

    # Grant market_data_get_snapshot on persona-alpha first.
    tcr_grant_resp = env["persona_client"].post(
        "/api/personas/persona-alpha/tool-capability-requests",
        headers={**admin_hdr, "Idempotency-Key": "p03-rev-g1"},
        json=_valid_tcr_body(
            gap_type="existing_tool_permission",
            requested_op="market_data_get_snapshot",
            snapshot_id="snap-base-1",
            data_classes=["market_daily"],
        ),
    )
    assert tcr_grant_resp.status_code == 201, tcr_grant_resp.text
    tcr_grant = tcr_grant_resp.json()
    dec_grant_id = tcr_grant["governance_decision_id"]
    gs_grant = _make_grant_scope(tcr_grant, tools=["market_data_get_snapshot"], tool_version="1.0.0")
    gs_grant["data_classes"] = ["market_daily"]
    assert _approve_in_governance(env, tcr_grant, grant_scope=gs_grant).status_code == 200
    base_rev = env["base_rev"]
    ap = env["persona_client"].post(
        "/api/personas/persona-alpha/tool-profile/apply",
        headers={**admin_hdr, "Idempotency-Key": "p03-rev-ap1"},
        json={"request_id": tcr_grant["request_id"], "decision_id": dec_grant_id, "expected_base_revision": base_rev},
    )
    assert ap.status_code in (200, 201), ap.text
    sy = env["persona_client"].post(
        "/api/personas/persona-alpha/tool-profile/sync",
        headers=admin_hdr,
        json={"revision_id": ap.json()["revision_id"], "decision_id": dec_grant_id},
    )
    assert sy.status_code == 200, sy.text

    # 1. Proposed (undecided) decision -> 409 approval_not_decided (NOT treated as expired!).
    prop_body = _valid_tcr_body(
        gap_type="existing_tool_permission",
        requested_op="market_data_get_snapshot",
        snapshot_id=sy.json()["snapshot_id"],
        data_classes=["market_daily"],
    )
    prop_body["run_ref"] = "ptr-run-p03-prop"
    prop_body["reason"] = "Request governance tool_revoke after repeated failures."
    tcr_prop_resp = env["persona_client"].post(
        "/api/personas/persona-alpha/tool-capability-requests",
        headers={**admin_hdr, "Idempotency-Key": "p03-rev-prop"},
        json=prop_body,
    )
    assert tcr_prop_resp.status_code == 201, tcr_prop_resp.text
    tcr_prop = tcr_prop_resp.json()
    with pytest.raises(ToolProfileRevisionError) as exc_prop:
        env["profile_owner"].reconcile_revocation(
            persona_id="persona-alpha",
            tenant_id="tenant-alpha",
            decision_id=tcr_prop["governance_decision_id"],
            actor_id="admin-1",
        )
    assert exc_prop.value.status_code == 409
    assert exc_prop.value.reason == "approval_not_decided"

    # 2. Rejected decision -> 422 approval_rejected (NOT treated as expired!).
    rej_body = _valid_tcr_body(
        gap_type="existing_tool_permission",
        requested_op="pricing_run_analytics",
        snapshot_id=sy.json()["snapshot_id"],
        data_classes=["market_daily"],
    )
    rej_body["run_ref"] = "ptr-run-p03-rej"
    tcr_rej_resp = env["persona_client"].post(
        "/api/personas/persona-alpha/tool-capability-requests",
        headers={**admin_hdr, "Idempotency-Key": "p03-rev-rej"},
        json=rej_body,
    )
    assert tcr_rej_resp.status_code == 201, tcr_rej_resp.text
    tcr_rej = tcr_rej_resp.json()
    dec_rej_obj = env["gov_store"].get(tcr_rej["governance_decision_id"])
    assert env["gov_client"].post(
        f"/api/governance/approvals/{tcr_rej['governance_decision_id']}/decide",
        headers={"Authorization": f"Bearer {env['reviewer_token']}", "Idempotency-Key": "p03-rev-dec-rej"},
        json={
            "expected_version": dec_rej_obj.version,
            "actor_id": "gov-reviewer-1",
            "actor_role": "risk_owner",
            "outcome": "rejected",
            "rationale": "not approved",
        },
    ).status_code == 200
    with pytest.raises(ToolProfileRevisionError) as exc_rej:
        env["profile_owner"].reconcile_revocation(
            persona_id="persona-alpha",
            tenant_id="tenant-alpha",
            decision_id=tcr_rej["governance_decision_id"],
            actor_id="admin-1",
        )
    assert exc_rej.value.status_code == 422
    assert exc_rej.value.reason == "approval_rejected"
    assert "market_data_get_snapshot" in env["profile_owner"].get_profile_state(
        persona_id="persona-alpha", tenant_id="tenant-alpha"
    )["active_grants"]

    # 3. Approved decision_kind=tool_revoke (with expires_at=None) revokes target_decision_id cleanly!
    dec_prop_obj = env["gov_store"].get(tcr_prop["governance_decision_id"])
    dec_rev_r = env["gov_client"].post(
        f"/api/governance/approvals/{tcr_prop['governance_decision_id']}/decide",
        headers={"Authorization": f"Bearer {env['reviewer_token']}", "Idempotency-Key": "p03-rev-dec-tool-revoke"},
        json={
            "expected_version": dec_prop_obj.version,
            "actor_id": "gov-reviewer-1",
            "actor_role": "risk_owner",
            "outcome": "approved",
            "rationale": "governance tool_revoke approved",
            "grant_scope": {
                "decision_kind": "tool_revoke",
                "tenant_id": "tenant-alpha",
                "persona_id": "persona-alpha",
                "request_id": tcr_prop["request_id"],
                "request_version": str(tcr_prop["version"]),
                "content_digest": tcr_prop["content_digest"],
                "run_purpose": "daily_cycle",
                "granted_tools": [],
                "revoked_tools": ["market_data_get_snapshot"],
                "target_decision_id": dec_grant_id,
                "revocation_reason": "repeated_failure_confirmed",
            },
        },
    )
    assert dec_rev_r.status_code == 200, dec_rev_r.text
    rev_res = env["profile_owner"].reconcile_revocation(
        persona_id="persona-alpha",
        tenant_id="tenant-alpha",
        decision_id=tcr_prop["governance_decision_id"],
        actor_id="admin-1",
        reason="execute_tool_revoke",
    )
    assert rev_res["status"] == "revoked"
    assert rev_res["decision_id"] == dec_grant_id
    assert rev_res["revoke_decision_id"] == tcr_prop["governance_decision_id"]
    assert rev_res["governance_state"] == "tool_revoke_approved"
    assert "market_data_get_snapshot" not in env["profile_owner"].get_profile_state(
        persona_id="persona-alpha", tenant_id="tenant-alpha"
    )["active_grants"]
    rev_replay = env["profile_owner"].reconcile_revocation(
        persona_id="persona-alpha",
        tenant_id="tenant-alpha",
        decision_id=tcr_prop["governance_decision_id"],
        actor_id="admin-1",
        reason="execute_tool_revoke",
    )
    assert rev_replay["decision_id"] == dec_grant_id
    assert dec_grant_id in rev_replay["revoked_decisions"]

    # 4. _prune_bounded_state evicts oldest expired/rejected recs before non-terminal submitted recs.
    state = {
        "revisions": [],
        "revoked_decisions": {},
        "applied_decisions": {},
        "lifecycle_recommendations": [
            {"recommendation_id": f"exp-{i}", "status": "expired"} for i in range(10)
        ] + [
            {"recommendation_id": f"sub-{i}", "status": "submitted"} for i in range(MAX_LIFECYCLE_RECOMMENDATIONS_PER_PERSONA)
        ],
    }
    _prune_bounded_state(state)
    kept_ids = [r["recommendation_id"] for r in state["lifecycle_recommendations"]]
    assert len(kept_ids) == MAX_LIFECYCLE_RECOMMENDATIONS_PER_PERSONA
    assert all(rid.startswith("sub-") for rid in kept_ids)


def test_p03_round16_prune_protects_pending_sync_recommendations() -> None:
    """PR #9114 round-16 AC1: _prune_bounded_state strictly enforces <= 50 while protecting pending-sync recs."""
    from services.persona.tool_profile_revisions import (
        MAX_LIFECYCLE_RECOMMENDATIONS_PER_PERSONA,
        _is_evictable_recommendation,
        _is_protected_pending_sync_recommendation,
        _prune_bounded_state,
    )

    # Case 1: oldest applied_pending_sync + revoked_pending_sync + pending_revision-bound rec
    # must survive even when 49 newer pending_p1_request recs and terminal recs push total > 50.
    state = {
        "revisions": [],
        "active_revision": "r2",
        "pending_revision": "r3",
        "revoked_decisions": {},
        "applied_decisions": {},
        "lifecycle_recommendations": [
            {"recommendation_id": "aps-oldest", "status": "applied_pending_sync"},
            {"recommendation_id": "rps-old", "status": "revoked_pending_sync"},
            {
                "recommendation_id": "bound-r3",
                "status": "pending_governance_decision",
                "facts": {
                    "profile_revision_submitted": {"submitted": True, "applied_revision_id": "r3"},
                    "runtime_readback_verified": {"verified": False},
                },
            },
            {"recommendation_id": "term-old-1", "status": "retained"},
            {"recommendation_id": "term-old-2", "status": "expired"},
        ] + [
            {"recommendation_id": f"p1-{i}", "status": "pending_p1_request"}
            for i in range(MAX_LIFECYCLE_RECOMMENDATIONS_PER_PERSONA)
        ],
    }
    assert _is_protected_pending_sync_recommendation(state["lifecycle_recommendations"][0], state) is True
    assert _is_protected_pending_sync_recommendation(state["lifecycle_recommendations"][1], state) is True
    assert _is_protected_pending_sync_recommendation(state["lifecycle_recommendations"][2], state) is True
    assert _is_evictable_recommendation(state["lifecycle_recommendations"][0], state) is False
    assert _is_evictable_recommendation(state["lifecycle_recommendations"][3], state) is True
    assert _is_evictable_recommendation(state["lifecycle_recommendations"][5], state) is False

    _prune_bounded_state(state)
    kept_ids = [r["recommendation_id"] for r in state["lifecycle_recommendations"]]
    assert len(kept_ids) == MAX_LIFECYCLE_RECOMMENDATIONS_PER_PERSONA
    assert {"aps-oldest", "rps-old", "bound-r3"} <= set(kept_ids)
    assert "term-old-1" not in kept_ids
    assert "term-old-2" not in kept_ids
    # Oldest non-protected pending_p1_request items were dropped to preserve the 3 protected pending-sync entries.
    assert kept_ids.count("p1-0") == 0
    assert kept_ids[-1] == f"p1-{MAX_LIFECYCLE_RECOMMENDATIONS_PER_PERSONA - 1}"

    # Case 2: even when a protected rec is linked to pending_revision with submitted=True and an otherwise
    # evictable status label, it remains protected until the pending revision clears.
    state_edge = {
        "revisions": [],
        "active_revision": "r2",
        "pending_revision": "r9",
        "revoked_decisions": {},
        "applied_decisions": {},
        "lifecycle_recommendations": [
            {
                "recommendation_id": "edge-pending-rev",
                "status": "blocked",
                "facts": {
                    "profile_revision_submitted": {"submitted": True, "applied_revision_id": "r9"},
                    "runtime_readback_verified": {"verified": False},
                },
            }
        ] + [
            {"recommendation_id": f"p1-e-{i}", "status": "pending_p1_request"}
            for i in range(MAX_LIFECYCLE_RECOMMENDATIONS_PER_PERSONA)
        ],
    }
    assert _is_evictable_recommendation(state_edge["lifecycle_recommendations"][0], state_edge) is False
    _prune_bounded_state(state_edge)
    edge_ids = [r["recommendation_id"] for r in state_edge["lifecycle_recommendations"]]
    assert len(edge_ids) == MAX_LIFECYCLE_RECOMMENDATIONS_PER_PERSONA
    assert "edge-pending-rev" in edge_ids


def test_p03_reconcile_revocation_retries_unverified_gateway_without_new_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Transient Gateway error or unverified readback keeps local revoke and retries the same safe revision."""
    env = _build_stack(tmp_path, monkeypatch)
    admin_hdr = {"Authorization": f"Bearer {env['admin_token']}", "X-Tenant-Id": "tenant-alpha"}

    tcr_resp = env["persona_client"].post(
        "/api/personas/persona-alpha/tool-capability-requests",
        headers={**admin_hdr, "Idempotency-Key": "p03-gw-retry-g1"},
        json=_valid_tcr_body(
            gap_type="existing_tool_permission",
            requested_op="market_data_get_snapshot",
            snapshot_id="snap-base-1",
            data_classes=["market_daily"],
        ),
    )
    assert tcr_resp.status_code == 201, tcr_resp.text
    tcr = tcr_resp.json()
    dec_id = tcr["governance_decision_id"]
    gs = _make_grant_scope(tcr, tools=["market_data_get_snapshot"], tool_version="1.0.0")
    gs["data_classes"] = ["market_daily"]
    assert _approve_in_governance(env, tcr, grant_scope=gs).status_code == 200
    ap = env["persona_client"].post(
        "/api/personas/persona-alpha/tool-profile/apply",
        headers={**admin_hdr, "Idempotency-Key": "p03-gw-retry-ap1"},
        json={"request_id": tcr["request_id"], "decision_id": dec_id, "expected_base_revision": env["base_rev"]},
    )
    assert ap.status_code in (200, 201), ap.text
    sy = env["persona_client"].post(
        "/api/personas/persona-alpha/tool-profile/sync",
        headers=admin_hdr,
        json={"revision_id": ap.json()["revision_id"], "decision_id": dec_id},
    )
    assert sy.status_code == 200, sy.text

    dec_obj = env["gov_store"].get(dec_id)
    assert env["gov_client"].post(
        f"/api/governance/approvals/{dec_id}/revoke",
        headers={"Authorization": f"Bearer {env['reviewer_token']}", "Idempotency-Key": "p03-gw-retry-rev"},
        json={"expected_version": dec_obj.version, "actor_id": "gov-reviewer-1", "actor_role": "risk_owner"},
    ).status_code == 200

    orig_syncer = env["profile_owner"]._gateway_syncer
    attempts = {"count": 0}

    def _flaky_syncer(persona_dict: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise RuntimeError("transient_gateway_503")
        if attempts["count"] == 2:
            return {
                "verified": False,
                "profile_revision": kwargs["expected_revision"],
                "config_digest": "wrong-digest",
            }
        return orig_syncer(persona_dict, **kwargs)

    env["profile_owner"]._gateway_syncer = _flaky_syncer

    # Call 1: transient exception -> local revoke committed, deferred_owner_already_revoked.
    r1 = env["profile_owner"].reconcile_revocation(
        persona_id="persona-alpha",
        tenant_id="tenant-alpha",
        decision_id=dec_id,
        actor_id="admin-1",
    )
    assert r1["status"] == "revoked"
    assert r1["gateway_sync_status"] == "deferred_owner_already_revoked"
    assert attempts["count"] == 1
    st1 = env["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    safe_rev_id = st1["active_revision"]
    safe_rev_count = len(st1["revisions"])
    assert "market_data_get_snapshot" not in st1["active_grants"]

    # Call 2: unverified readback -> stays deferred, same safe revision, no duplicate revision.
    r2 = env["profile_owner"].reconcile_revocation(
        persona_id="persona-alpha",
        tenant_id="tenant-alpha",
        decision_id=dec_id,
        actor_id="admin-1",
    )
    assert r2["gateway_sync_status"] == "deferred_owner_already_revoked"
    assert attempts["count"] == 2
    st2 = env["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    assert st2["active_revision"] == safe_rev_id
    assert len(st2["revisions"]) == safe_rev_count

    # Call 3: Gateway recovers -> syncs SAME safe revision, returns synced.
    r3 = env["profile_owner"].reconcile_revocation(
        persona_id="persona-alpha",
        tenant_id="tenant-alpha",
        decision_id=dec_id,
        actor_id="admin-1",
    )
    assert r3["gateway_sync_status"] == "synced"
    assert r3["active_revision"] == safe_rev_id
    assert attempts["count"] == 3
    st3 = env["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    assert st3["active_revision"] == safe_rev_id
    assert len(st3["revisions"]) == safe_rev_count
    assert "market_data_get_snapshot" not in st3["active_grants"]
    safe_rev_obj = next(r for r in st3["revisions"] if r["revision_id"] == safe_rev_id)
    assert safe_rev_obj["gateway_sync"]["verified"] is True
    assert safe_rev_obj["gateway_sync"]["pending_retry"] is False

    # Call 4: already verified -> does not re-invoke Gateway.
    r4 = env["profile_owner"].reconcile_revocation(
        persona_id="persona-alpha",
        tenant_id="tenant-alpha",
        decision_id=dec_id,
        actor_id="admin-1",
    )
    assert r4["gateway_sync_status"] == "synced"
    assert r4["active_revision"] == safe_rev_id
    assert attempts["count"] == 3


def test_p03_revocation_resync_revalidates_expired_remaining_grants_and_converges_safely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex re-review #1: revocation resync revalidates remaining grants & active revision before syncing Gateway."""
    from services.governance.approval_authority import ApprovalUnavailable

    env = _build_stack(tmp_path, monkeypatch)
    admin_hdr = {"Authorization": f"Bearer {env['admin_token']}", "X-Tenant-Id": "tenant-alpha"}

    def _grant(tool_name: str, idem: str, base_rev: str) -> tuple[str, str]:
        body = _valid_tcr_body(
            gap_type="existing_tool_permission",
            requested_op=tool_name,
            snapshot_id="snap-base-1",
            data_classes=["market_daily"],
        )
        body["run_ref"] = f"ptr-run-{idem}"
        tcr_resp = env["persona_client"].post(
            "/api/personas/persona-alpha/tool-capability-requests",
            headers={**admin_hdr, "Idempotency-Key": idem},
            json=body,
        )
        assert tcr_resp.status_code == 201, tcr_resp.text
        tcr = tcr_resp.json()
        dec_id = tcr["governance_decision_id"]
        gs = _make_grant_scope(tcr, tools=[tool_name], tool_version="1.0.0")
        gs["data_classes"] = ["market_daily"]
        assert _approve_in_governance(env, tcr, grant_scope=gs, expires_delta_hours=24).status_code == 200
        ap = env["persona_client"].post(
            "/api/personas/persona-alpha/tool-profile/apply",
            headers={**admin_hdr, "Idempotency-Key": f"ap-{idem}"},
            json={"request_id": tcr["request_id"], "decision_id": dec_id, "expected_base_revision": base_rev},
        )
        assert ap.status_code in (200, 201), ap.text
        sy = env["persona_client"].post(
            "/api/personas/persona-alpha/tool-profile/sync",
            headers=admin_hdr,
            json={"revision_id": ap.json()["revision_id"], "decision_id": dec_id},
        )
        assert sy.status_code == 200, sy.text
        return dec_id, ap.json()["revision_id"]

    # Case A: grant market_data and pricing; revoke market_data; fail first Gateway sync (503); +25h; reconcile.
    dec_md, rev_md = _grant("market_data_get_snapshot", "p03-rr1-md", env["base_rev"])
    dec_pr, _ = _grant("pricing_run_analytics", "p03-rr1-pr", rev_md)

    dec_md_obj = env["gov_store"].get(dec_md)
    assert env["gov_client"].post(
        f"/api/governance/approvals/{dec_md}/revoke",
        headers={"Authorization": f"Bearer {env['reviewer_token']}", "Idempotency-Key": "p03-rr1-rev-md"},
        json={"expected_version": dec_md_obj.version, "actor_id": "gov-reviewer-1", "actor_role": "risk_owner"},
    ).status_code == 200

    orig_syncer = env["profile_owner"]._gateway_syncer
    gw_attempts = {"count": 0}

    def _fail_once_syncer(persona_dict: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        gw_attempts["count"] += 1
        if gw_attempts["count"] == 1:
            raise RuntimeError("transient_gateway_503")
        return orig_syncer(persona_dict, **kwargs)

    env["profile_owner"]._gateway_syncer = _fail_once_syncer

    r1 = env["profile_owner"].reconcile_revocation(
        persona_id="persona-alpha",
        tenant_id="tenant-alpha",
        decision_id=dec_md,
        actor_id="admin-1",
    )
    assert r1["gateway_sync_status"] == "deferred_owner_already_revoked"
    st1 = env["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    first_safe_rev_id = st1["active_revision"]
    first_safe_rev = next(r for r in st1["revisions"] if r["revision_id"] == first_safe_rev_id)
    assert "pricing_run_analytics" in first_safe_rev["active_grants"]
    assert first_safe_rev["gateway_sync"]["verified"] is False

    # Advance clock +25h so pricing_run_analytics expires.
    env["clock"]["now"] = env["clock"]["now"] + timedelta(hours=25)
    st_expired = env["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    assert st_expired["active_grants"] == {}

    r2 = env["profile_owner"].reconcile_revocation(
        persona_id="persona-alpha",
        tenant_id="tenant-alpha",
        decision_id=dec_md,
        actor_id="admin-1",
    )
    assert r2["gateway_sync_status"] == "synced"
    assert gw_attempts["count"] == 2
    st2 = env["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    converged_rev_id = st2["active_revision"]
    assert converged_rev_id != first_safe_rev_id
    assert st2["active_grants"] == {}
    prev_rev_obj = next(r for r in st2["revisions"] if r["revision_id"] == first_safe_rev_id)
    assert prev_rev_obj["state"] == "superseded"
    assert prev_rev_obj["gateway_sync"]["verified"] is False
    new_rev_obj = next(r for r in st2["revisions"] if r["revision_id"] == converged_rev_id)
    assert new_rev_obj["gateway_sync"]["verified"] is True
    assert new_rev_obj["gateway_sync"]["pending_retry"] is False
    assert "market_data_get_snapshot" not in new_rev_obj["allowed_tools"]
    assert "pricing_run_analytics" not in new_rev_obj["allowed_tools"]
    gw_alpha = next(a for a in env["gw"].agents if a["id"] == "persona-alpha")
    assert "market_data_get_snapshot" not in gw_alpha["tools"]["allow"]
    assert "pricing_run_analytics" not in gw_alpha["tools"]["allow"]
    assert gw_alpha.get("pantheon_tool_grants", {}) == {}
    assert dec_pr not in st2["revoked_decisions"]

    # Case B: surviving non-expired grant revoked in Governance before resync -> stripped cleanly;
    # and temporary Governance outage on surviving live grant -> deferred without gateway_verified=True.
    env["profile_owner"]._gateway_syncer = orig_syncer
    dec_md2, rev_md2 = _grant("market_data_get_snapshot", "p03-rr1-md2", converged_rev_id)
    dec_pr2, _ = _grant("pricing_run_analytics", "p03-rr1-pr2", rev_md2)

    dec_md2_obj = env["gov_store"].get(dec_md2)
    assert env["gov_client"].post(
        f"/api/governance/approvals/{dec_md2}/revoke",
        headers={"Authorization": f"Bearer {env['reviewer_token']}", "Idempotency-Key": "p03-rr1-rev-md2"},
        json={"expected_version": dec_md2_obj.version, "actor_id": "gov-reviewer-1", "actor_role": "risk_owner"},
    ).status_code == 200

    orig_reader = env["profile_owner"]._governance_reader

    def _outage_for_pr2(did: str) -> Any:
        if did == dec_pr2:
            raise ApprovalUnavailable("gov_down_temporarily")
        return orig_reader(did)

    env["profile_owner"]._governance_reader = _outage_for_pr2
    r_outage = env["profile_owner"].reconcile_revocation(
        persona_id="persona-alpha",
        tenant_id="tenant-alpha",
        decision_id=dec_md2,
        actor_id="admin-1",
    )
    assert r_outage["gateway_sync_status"] == "deferred_owner_already_revoked"
    st_out = env["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    out_rev_id = st_out["active_revision"]
    out_rev = next(r for r in st_out["revisions"] if r["revision_id"] == out_rev_id)
    assert out_rev["gateway_sync"]["verified"] is False
    assert out_rev["gateway_sync"]["pending_retry"] is True

    # Governance recovers, but dec_pr2 was revoked meanwhile -> stripped safely on resync.
    env["profile_owner"]._governance_reader = orig_reader
    dec_pr2_obj = env["gov_store"].get(dec_pr2)
    assert env["gov_client"].post(
        f"/api/governance/approvals/{dec_pr2}/revoke",
        headers={"Authorization": f"Bearer {env['reviewer_token']}", "Idempotency-Key": "p03-rr1-rev-pr2"},
        json={"expected_version": dec_pr2_obj.version, "actor_id": "gov-reviewer-1", "actor_role": "risk_owner"},
    ).status_code == 200

    r_recov = env["profile_owner"].reconcile_revocation(
        persona_id="persona-alpha",
        tenant_id="tenant-alpha",
        decision_id=dec_md2,
        actor_id="admin-1",
    )
    assert r_recov["gateway_sync_status"] == "synced"
    st_recov = env["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    assert st_recov["active_grants"] == {}
    assert dec_pr2 in st_recov["revoked_decisions"]
    gw_alpha_after = next(a for a in env["gw"].agents if a["id"] == "persona-alpha")
    assert "market_data_get_snapshot" not in gw_alpha_after["tools"]["allow"]
    assert "pricing_run_analytics" not in gw_alpha_after["tools"]["allow"]
    assert gw_alpha_after.get("pantheon_tool_grants", {}) == {}


def test_p03_verify_decision_and_sync_fail_closed_on_terminal_p1_request_and_replace_pin_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #9114 re-review #1 & #2: direct profile owner rejects terminal P1 requests and mismatched replace pins."""
    from services.persona.tool_profile_revisions import ToolProfileRevisionError

    env = _build_stack(tmp_path, monkeypatch)
    admin_hdr = {"Authorization": f"Bearer {env['admin_token']}", "X-Tenant-Id": "tenant-alpha"}

    # 1. All 4 terminal P1 request statuses fail closed in apply_approved_decision & sync_and_activate_revision
    #    while Governance remains approved, without overwriting the P1 request's terminal status.
    for idx, term_status in enumerate(("rejected", "declined", "expired", "revoked")):
        body = _valid_tcr_body(
            gap_type="existing_tool_permission",
            requested_op="market_data_get_snapshot",
            snapshot_id="snap-base-1",
            data_classes=["market_daily"],
        )
        body["run_ref"] = f"ptr-run-term-{term_status}"
        tcr_resp = env["persona_client"].post(
            "/api/personas/persona-alpha/tool-capability-requests",
            headers={**admin_hdr, "Idempotency-Key": f"p03-term-{term_status}"},
            json=body,
        )
        assert tcr_resp.status_code == 201, tcr_resp.text
        tcr = tcr_resp.json()
        dec_id = tcr["governance_decision_id"]
        gs = _make_grant_scope(tcr, tools=["market_data_get_snapshot"], tool_version=f"1.0.{idx}")
        gs["data_classes"] = ["market_daily"]
        assert _approve_in_governance(env, tcr, grant_scope=gs).status_code == 200

        if term_status == "rejected":
            # Apply first, then transition request to rejected via owner wrapper -> auto-tombstones pending revision.
            applied_rev, created = env["profile_owner"].apply_approved_decision(
                persona_id="persona-alpha",
                tenant_id="tenant-alpha",
                request_id=tcr["request_id"],
                decision_id=dec_id,
                expected_base_revision=env["base_rev"],
                actor_id="admin-1",
            )
            assert created is True
            env["profile_owner"].requests.transition_terminal_status(
                persona_id="persona-alpha",
                tenant_id="tenant-alpha",
                request_id=tcr["request_id"],
                status=term_status,
                actor_id="admin-1",
                reason="rejected_before_sync",
            )
            with pytest.raises(ToolProfileRevisionError) as exc_sync:
                env["profile_owner"].sync_and_activate_revision(
                    persona_id="persona-alpha",
                    tenant_id="tenant-alpha",
                    revision_id=applied_rev["revision_id"],
                    decision_id=dec_id,
                    actor_id="admin-1",
                )
            assert exc_sync.value.status_code == 409
            assert exc_sync.value.reason == "approval_revoked"
            st_after = env["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
            assert st_after["active_revision"] == env["base_rev"]
            assert st_after["pending_revision"] is None
            assert dec_id in st_after["revoked_decisions"]
        else:
            env["profile_owner"].requests.transition_terminal_status(
                persona_id="persona-alpha",
                tenant_id="tenant-alpha",
                request_id=tcr["request_id"],
                status=term_status,
                actor_id="admin-1",
                reason=f"pre_apply_{term_status}",
            )
            with pytest.raises(ToolProfileRevisionError) as exc_apply:
                env["profile_owner"].apply_approved_decision(
                    persona_id="persona-alpha",
                    tenant_id="tenant-alpha",
                    request_id=tcr["request_id"],
                    decision_id=dec_id,
                    expected_base_revision=env["base_rev"],
                    actor_id="admin-1",
                )
            assert exc_apply.value.status_code == 409
            assert exc_apply.value.reason == f"request_{term_status}"

        assert env["profile_owner"].requests.get(
            persona_id="persona-alpha",
            tenant_id="tenant-alpha",
            request_id=tcr["request_id"],
        )["status"] == term_status

    # 1b. Bypass wrapper (simulating direct store write / race) -> sync_and_activate_revision raises 409 request_rejected
    #     and tombstones the pending revision while preserving req.status == "rejected".
    body_race = _valid_tcr_body(
        gap_type="existing_tool_permission",
        requested_op="market_data_get_snapshot",
        snapshot_id="snap-base-1",
        data_classes=["market_daily"],
    )
    body_race["run_ref"] = "ptr-run-term-race"
    tcr_race = env["persona_client"].post(
        "/api/personas/persona-alpha/tool-capability-requests",
        headers={**admin_hdr, "Idempotency-Key": "p03-term-race"},
        json=body_race,
    ).json()
    dec_race = tcr_race["governance_decision_id"]
    gs_race = _make_grant_scope(tcr_race, tools=["market_data_get_snapshot"], tool_version="1.0.9")
    gs_race["data_classes"] = ["market_daily"]
    assert _approve_in_governance(env, tcr_race, grant_scope=gs_race).status_code == 200
    applied_race, _ = env["profile_owner"].apply_approved_decision(
        persona_id="persona-alpha",
        tenant_id="tenant-alpha",
        request_id=tcr_race["request_id"],
        decision_id=dec_race,
        expected_base_revision=env["base_rev"],
        actor_id="admin-1",
    )
    env["profile_owner"].requests.record_apply_transition(
        request_id=tcr_race["request_id"],
        status="rejected",
        actor_id="admin-1",
        profile_changed=False,
        governance_decision_state="rejected",
    )
    with pytest.raises(ToolProfileRevisionError) as exc_race:
        env["profile_owner"].sync_and_activate_revision(
            persona_id="persona-alpha",
            tenant_id="tenant-alpha",
            revision_id=applied_race["revision_id"],
            decision_id=dec_race,
            actor_id="admin-1",
        )
    assert exc_race.value.status_code == 409
    assert exc_race.value.reason == "request_rejected"
    st_race = env["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    assert st_race["active_revision"] == env["base_rev"]
    assert st_race["pending_revision"] is None
    assert dec_race in st_race["revoked_decisions"]
    assert env["profile_owner"].requests.get(
        persona_id="persona-alpha",
        tenant_id="tenant-alpha",
        request_id=tcr_race["request_id"],
    )["status"] == "rejected"

    # 2. apply_replacement_decision rejects missing tool, wrong replaces_version, and wrong replaces_decision_id.
    tcr_g = env["persona_client"].post(
        "/api/personas/persona-alpha/tool-capability-requests",
        headers={**admin_hdr, "Idempotency-Key": "p03-rep-pin-base"},
        json=_valid_tcr_body(
            gap_type="existing_tool_permission",
            requested_op="market_data_get_snapshot",
            snapshot_id="snap-base-1",
            data_classes=["market_daily"],
        ),
    ).json()
    dec_g = tcr_g["governance_decision_id"]
    gs_g = _make_grant_scope(tcr_g, tools=["market_data_get_snapshot"], tool_version="1.0.0")
    gs_g["data_classes"] = ["market_daily"]
    assert _approve_in_governance(env, tcr_g, grant_scope=gs_g).status_code == 200
    ap_g, _ = env["profile_owner"].apply_approved_decision(
        persona_id="persona-alpha",
        tenant_id="tenant-alpha",
        request_id=tcr_g["request_id"],
        decision_id=dec_g,
        expected_base_revision=env["base_rev"],
        actor_id="admin-1",
    )
    sy_g = env["profile_owner"].sync_and_activate_revision(
        persona_id="persona-alpha",
        tenant_id="tenant-alpha",
        revision_id=ap_g["revision_id"],
        decision_id=dec_g,
        actor_id="admin-1",
    )
    active_r2 = sy_g["active_revision"]

    for label, rep_tool, rep_ver, rep_dec in (
        ("missing_tool", "pricing_run_analytics", "1.0.0", dec_g),
        ("wrong_version", "market_data_get_snapshot", "9.9.9", dec_g),
        ("wrong_decision", "market_data_get_snapshot", "1.0.0", "dec-not-active"),
    ):
        b = _valid_tcr_body(
            gap_type="existing_tool_permission",
            requested_op="pricing_run_analytics",
            snapshot_id="snap-base-1",
            data_classes=["market_daily"],
        )
        b["run_ref"] = f"ptr-run-pin-{label}"
        tcr_r = env["persona_client"].post(
            "/api/personas/persona-alpha/tool-capability-requests",
            headers={**admin_hdr, "Idempotency-Key": f"p03-rep-pin-{label}"},
            json=b,
        ).json()
        gs_r = _make_grant_scope(tcr_r, tools=["pricing_run_analytics"], tool_version="2.0.0")
        gs_r.update({
            "decision_kind": "tool_replace",
            "data_classes": ["market_daily"],
            "replaces_tool": rep_tool,
            "replaces_version": rep_ver,
            "replaces_decision_id": rep_dec,
        })
        assert _approve_in_governance(env, tcr_r, grant_scope=gs_r).status_code == 200
        with pytest.raises(ToolProfileRevisionError) as exc_pin:
            env["profile_owner"].apply_replacement_decision(
                persona_id="persona-alpha",
                tenant_id="tenant-alpha",
                request_id=tcr_r["request_id"],
                decision_id=tcr_r["governance_decision_id"],
                expected_base_revision=active_r2,
                actor_id="admin-1",
            )
        assert exc_pin.value.status_code == 422
        assert exc_pin.value.reason == "replacement_target_pin_mismatch"
    assert env["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")["active_revision"] == active_r2


def test_p03_sync_gateway_exception_preserves_terminal_p1_and_invalidates_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #9114 re-review #1: Gateway exception after P1 becomes terminal preserves terminal P1 and invalidates pending rev."""
    from services.persona.tool_profile_revisions import ToolProfileRevisionError

    env = _build_stack(tmp_path, monkeypatch)
    admin_hdr = {"Authorization": f"Bearer {env['admin_token']}", "X-Tenant-Id": "tenant-alpha"}

    body = _valid_tcr_body(
        gap_type="existing_tool_permission",
        requested_op="market_data_get_snapshot",
        snapshot_id="snap-base-1",
        data_classes=["market_daily"],
    )
    body["run_ref"] = "ptr-run-gw-exc-term"
    tcr = env["persona_client"].post(
        "/api/personas/persona-alpha/tool-capability-requests",
        headers={**admin_hdr, "Idempotency-Key": "p03-gw-exc-term"},
        json=body,
    ).json()
    req_id = tcr["request_id"]
    dec_id = tcr["governance_decision_id"]
    gs = _make_grant_scope(tcr, tools=["market_data_get_snapshot"], tool_version="1.0.9")
    gs["data_classes"] = ["market_daily"]
    assert _approve_in_governance(env, tcr, grant_scope=gs).status_code == 200

    applied, _ = env["profile_owner"].apply_approved_decision(
        persona_id="persona-alpha",
        tenant_id="tenant-alpha",
        request_id=req_id,
        decision_id=dec_id,
        expected_base_revision=env["base_rev"],
        actor_id="admin-1",
    )
    pending_rev = applied["revision_id"]

    orig_syncer = env["profile_owner"]._gateway_syncer
    req_owner = env["profile_owner"].requests
    calls = {"n": 0}

    def _reject_then_timeout(persona_dict: dict[str, Any], **kw: Any) -> dict[str, Any]:
        calls["n"] += 1
        if calls["n"] == 1:
            type(req_owner).transition_terminal_status(
                req_owner,
                persona_id="persona-alpha",
                tenant_id="tenant-alpha",
                request_id=req_id,
                status="rejected",
                actor_id="gov-reject",
                reason="rejected_during_sync",
            )
            raise TimeoutError("gateway timeout after rejection")
        return orig_syncer(persona_dict, **kw)

    env["profile_owner"]._gateway_syncer = _reject_then_timeout
    with pytest.raises(ToolProfileRevisionError) as exc_sync:
        env["profile_owner"].sync_and_activate_revision(
            persona_id="persona-alpha",
            tenant_id="tenant-alpha",
            revision_id=pending_rev,
            decision_id=dec_id,
            actor_id="admin-1",
        )
    assert exc_sync.value.status_code == 409
    assert exc_sync.value.reason == "request_rejected_during_sync"
    assert calls["n"] == 2
    gw_after = env["gw"].lookup("persona-alpha")
    assert gw_after is not None
    assert "market_data_get_snapshot" not in gw_after["tools"]["allow"]
    assert "market_data_get_snapshot" not in gw_after.get("pantheon_tool_grants", {})

    # P1 status must remain rejected (never overwritten back to applied).
    assert req_owner.get(
        persona_id="persona-alpha",
        tenant_id="tenant-alpha",
        request_id=req_id,
    )["status"] == "rejected"

    st_after = env["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    assert st_after["active_revision"] == env["base_rev"]
    assert st_after["pending_revision"] is None
    assert dec_id in st_after["revoked_decisions"]
    rev_row = next(r for r in st_after["revisions"] if r["revision_id"] == pending_rev)
    assert rev_row["state"] == "revoked"

    # Restore healthy Gateway; retry sync must fail closed and never activate pending_rev.
    env["profile_owner"]._gateway_syncer = orig_syncer
    with pytest.raises(ToolProfileRevisionError) as exc_retry:
        env["profile_owner"].sync_and_activate_revision(
            persona_id="persona-alpha",
            tenant_id="tenant-alpha",
            revision_id=pending_rev,
            decision_id=dec_id,
            actor_id="admin-1",
        )
    assert exc_retry.value.status_code == 409
    assert exc_retry.value.reason == "approval_revoked"
    assert env["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")["active_revision"] == env["base_rev"]
    assert req_owner.get(
        persona_id="persona-alpha",
        tenant_id="tenant-alpha",
        request_id=req_id,
    )["status"] == "rejected"


def test_p03_cas_conflict_with_concurrent_status_rejection_protects_terminal_both_interleavings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #9114 round-3 defect 1: atomic P1 CAS protects terminal status across both /status interleavings."""
    from services.persona import tool_lifecycle_governance as tlg
    from services.persona.tool_profile_revisions import ToolProfileRevisionError

    env = _build_stack(tmp_path, monkeypatch)
    admin_hdr = {"Authorization": f"Bearer {env['admin_token']}", "X-Tenant-Id": "tenant-alpha"}
    req_owner = env["profile_owner"].requests
    orig_syncer = env["profile_owner"]._gateway_syncer
    orig_cas = req_owner.records.compare_and_set

    def _prepare_pending(run_ref: str, idem: str) -> tuple[str, str, str]:
        body = _valid_tcr_body(
            gap_type="existing_tool_permission",
            requested_op="market_data_get_snapshot",
            snapshot_id="snap-base-1",
            data_classes=["market_daily"],
        )
        body["run_ref"] = run_ref
        tcr = env["persona_client"].post(
            "/api/personas/persona-alpha/tool-capability-requests",
            headers={**admin_hdr, "Idempotency-Key": idem},
            json=body,
        )
        assert tcr.status_code == 201, tcr.text
        tcr_doc = tcr.json()
        req_id = tcr_doc["request_id"]
        dec_id = tcr_doc["governance_decision_id"]
        gs = _make_grant_scope(tcr_doc, tools=["market_data_get_snapshot"], tool_version="1.0.9")
        gs["data_classes"] = ["market_daily"]
        assert _approve_in_governance(env, tcr_doc, grant_scope=gs).status_code == 200
        applied, _ = env["profile_owner"].apply_approved_decision(
            persona_id="persona-alpha",
            tenant_id="tenant-alpha",
            request_id=req_id,
            decision_id=dec_id,
            expected_base_revision=env["base_rev"],
            actor_id="admin-1",
        )
        return req_id, dec_id, applied["revision_id"]

    # Interleaving A: /status writes rejected and pauses BEFORE _tombstone_pending_revision_for_request_or_decision.
    req_a, dec_a, rev_a = _prepare_pending("ptr-run-cas-a", "p03-cas-a")
    orig_tombstone = tlg._tombstone_pending_revision_for_request_or_decision
    status_wrote_rejected = threading.Event()
    release_tombstone = threading.Event()
    status_result: dict[str, Any] = {}
    cas_injected_a = {"done": False}
    status_thread: threading.Thread | None = None

    def _paused_tombstone(*args: Any, **kwargs: Any) -> bool:
        if kwargs.get("request_id") == req_a:
            status_wrote_rejected.set()
            release_tombstone.wait(timeout=10.0)
        return orig_tombstone(*args, **kwargs)

    def _post_status_rejected_a() -> None:
        resp = env["persona_client"].post(
            f"/api/personas/persona-alpha/tool-capability-requests/{req_a}/status",
            headers=admin_hdr,
            json={"status": "rejected", "reason": "concurrent_reject_paused"},
        )
        status_result["status_code"] = resp.status_code
        status_result["body"] = resp.json()

    def _cas_with_interleaving_a(key: str, expected: Any, new_val: Any) -> tuple[bool, Any]:
        nonlocal status_thread
        if (
            not cas_injected_a["done"]
            and key == req_a
            and isinstance(new_val, dict)
            and new_val.get("status") == "applied"
            and new_val.get("apply_last_error")
        ):
            cas_injected_a["done"] = True
            status_thread = threading.Thread(target=_post_status_rejected_a, daemon=True)
            status_thread.start()
            assert status_wrote_rejected.wait(timeout=10.0), "status thread did not reach tombstone pause"
        return orig_cas(key, expected, new_val)

    def _timeout_syncer(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise TimeoutError("gateway timed out before CAS")

    monkeypatch.setattr(tlg, "_tombstone_pending_revision_for_request_or_decision", _paused_tombstone)
    req_owner.records.compare_and_set = _cas_with_interleaving_a
    env["profile_owner"]._gateway_syncer = _timeout_syncer

    try:
        with pytest.raises(ToolProfileRevisionError) as exc_a:
            env["profile_owner"].sync_and_activate_revision(
                persona_id="persona-alpha",
                tenant_id="tenant-alpha",
                revision_id=rev_a,
                decision_id=dec_a,
                actor_id="admin-1",
            )
        assert exc_a.value.status_code == 409
        assert exc_a.value.reason == "request_rejected_during_sync"
        assert cas_injected_a["done"] is True

        # BEFORE releasing /status tombstone: P1 stays rejected and pending revision is already revoked.
        assert req_owner.get(persona_id="persona-alpha", tenant_id="tenant-alpha", request_id=req_a)["status"] == "rejected"
        st_a1 = env["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
        assert st_a1["active_revision"] == env["base_rev"]
        assert st_a1["pending_revision"] is None
        assert dec_a in st_a1["revoked_decisions"]
        assert next(r for r in st_a1["revisions"] if r["revision_id"] == rev_a)["state"] == "revoked"

        # Restore healthy Gateway and retry sync BEFORE releasing /status -> must fail closed.
        env["profile_owner"]._gateway_syncer = orig_syncer
        with pytest.raises(ToolProfileRevisionError) as exc_a_retry:
            env["profile_owner"].sync_and_activate_revision(
                persona_id="persona-alpha",
                tenant_id="tenant-alpha",
                revision_id=rev_a,
                decision_id=dec_a,
                actor_id="admin-1",
            )
        assert exc_a_retry.value.status_code == 409
        assert exc_a_retry.value.reason == "approval_revoked"
        gw_a = env["gw"].lookup("persona-alpha")
        assert gw_a is not None
        assert "market_data_get_snapshot" not in gw_a["tools"]["allow"]
        assert "market_data_get_snapshot" not in gw_a.get("pantheon_tool_grants", {})
        assert env["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")["active_revision"] == env["base_rev"]
    finally:
        release_tombstone.set()
        if status_thread is not None:
            status_thread.join(timeout=10.0)
            assert not status_thread.is_alive()
        req_owner.records.compare_and_set = orig_cas
        monkeypatch.setattr(tlg, "_tombstone_pending_revision_for_request_or_decision", orig_tombstone)

    assert status_result["status_code"] == 200
    assert status_result["body"]["status"] == "rejected"
    assert req_owner.get(persona_id="persona-alpha", tenant_id="tenant-alpha", request_id=req_a)["status"] == "rejected"
    st_a_final = env["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    assert st_a_final["active_revision"] == env["base_rev"]
    assert st_a_final["pending_revision"] is None

    # Interleaving B: /status returns completely (HTTP 200 rejected) before original CAS runs.
    req_b, dec_b, rev_b = _prepare_pending("ptr-run-cas-b", "p03-cas-b")
    cas_injected_b = {"done": False}

    def _cas_with_interleaving_b(key: str, expected: Any, new_val: Any) -> tuple[bool, Any]:
        if (
            not cas_injected_b["done"]
            and key == req_b
            and isinstance(new_val, dict)
            and new_val.get("status") == "applied"
            and new_val.get("apply_last_error")
        ):
            cas_injected_b["done"] = True
            resp = env["persona_client"].post(
                f"/api/personas/persona-alpha/tool-capability-requests/{req_b}/status",
                headers=admin_hdr,
                json={"status": "rejected", "reason": "concurrent_reject_completed"},
            )
            assert resp.status_code == 200, resp.text
            assert resp.json()["status"] == "rejected"
        return orig_cas(key, expected, new_val)

    req_owner.records.compare_and_set = _cas_with_interleaving_b
    env["profile_owner"]._gateway_syncer = _timeout_syncer
    try:
        with pytest.raises(ToolProfileRevisionError) as exc_b:
            env["profile_owner"].sync_and_activate_revision(
                persona_id="persona-alpha",
                tenant_id="tenant-alpha",
                revision_id=rev_b,
                decision_id=dec_b,
                actor_id="admin-1",
            )
        assert exc_b.value.status_code == 409
        assert exc_b.value.reason == "request_rejected_during_sync"
        assert cas_injected_b["done"] is True
    finally:
        req_owner.records.compare_and_set = orig_cas
        env["profile_owner"]._gateway_syncer = orig_syncer

    assert req_owner.get(persona_id="persona-alpha", tenant_id="tenant-alpha", request_id=req_b)["status"] == "rejected"
    st_b = env["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    assert st_b["active_revision"] == env["base_rev"]
    assert st_b["pending_revision"] is None
    assert dec_b in st_b["revoked_decisions"]
    with pytest.raises(ToolProfileRevisionError) as exc_b_retry:
        env["profile_owner"].sync_and_activate_revision(
            persona_id="persona-alpha",
            tenant_id="tenant-alpha",
            revision_id=rev_b,
            decision_id=dec_b,
            actor_id="admin-1",
        )
    assert exc_b_retry.value.status_code == 409
    assert exc_b_retry.value.reason == "approval_revoked"
    gw_b = env["gw"].lookup("persona-alpha")
    assert gw_b is not None
    assert "market_data_get_snapshot" not in gw_b["tools"]["allow"]
    assert "market_data_get_snapshot" not in gw_b.get("pantheon_tool_grants", {})


def test_p03_gateway_write_lost_response_rejection_restores_safe_revision_and_retries_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #9114 round-3 defect 2: Gateway write + lost response + rejection restores safe rev and retries failures."""
    from services.persona.tool_profile_revisions import ToolProfileRevisionError

    env = _build_stack(tmp_path, monkeypatch)
    admin_hdr = {"Authorization": f"Bearer {env['admin_token']}", "X-Tenant-Id": "tenant-alpha"}
    orig_syncer = env["profile_owner"]._gateway_syncer

    def _apply_pending(tool_name: str, tool_ver: str, run_ref: str, idem: str, base_rev: str) -> tuple[str, str, str]:
        body = _valid_tcr_body(
            gap_type="existing_tool_permission",
            requested_op=tool_name,
            snapshot_id="snap-base-1",
            data_classes=["market_daily"],
        )
        body["run_ref"] = run_ref
        tcr = env["persona_client"].post(
            "/api/personas/persona-alpha/tool-capability-requests",
            headers={**admin_hdr, "Idempotency-Key": idem},
            json=body,
        )
        assert tcr.status_code == 201, tcr.text
        tcr_doc = tcr.json()
        req_id = tcr_doc["request_id"]
        dec_id = tcr_doc["governance_decision_id"]
        gs = _make_grant_scope(tcr_doc, tools=[tool_name], tool_version=tool_ver)
        gs["data_classes"] = ["market_daily"]
        assert _approve_in_governance(env, tcr_doc, grant_scope=gs).status_code == 200
        applied, _ = env["profile_owner"].apply_approved_decision(
            persona_id="persona-alpha",
            tenant_id="tenant-alpha",
            request_id=req_id,
            decision_id=dec_id,
            expected_base_revision=base_rev,
            actor_id="admin-1",
        )
        return req_id, dec_id, applied["revision_id"]

    # Case 1: Gateway write succeeds, /status rejects, TimeoutError raised -> immediate restore removes tool.
    req_1, dec_1, rev_1 = _apply_pending("market_data_get_snapshot", "1.0.9", "ptr-run-gw1", "p03-gw-lost-1", env["base_rev"])
    calls_1 = {"n": 0}

    def _write_reject_timeout_1(persona_dict: dict[str, Any], **kw: Any) -> dict[str, Any]:
        calls_1["n"] += 1
        if calls_1["n"] == 1:
            orig_syncer(persona_dict, **kw)
            dirty = env["gw"].lookup("persona-alpha")
            assert dirty is not None
            assert "market_data_get_snapshot" in dirty["tools"]["allow"]
            assert "market_data_get_snapshot" in dirty.get("pantheon_tool_grants", {})
            r_rej = env["persona_client"].post(
                f"/api/personas/persona-alpha/tool-capability-requests/{req_1}/status",
                headers=admin_hdr,
                json={"status": "rejected", "reason": "rejected_after_gw_write"},
            )
            assert r_rej.status_code == 200, r_rej.text
            raise TimeoutError("lost response after gateway write")
        return orig_syncer(persona_dict, **kw)

    env["profile_owner"]._gateway_syncer = _write_reject_timeout_1
    with pytest.raises(ToolProfileRevisionError) as exc_1:
        env["profile_owner"].sync_and_activate_revision(
            persona_id="persona-alpha",
            tenant_id="tenant-alpha",
            revision_id=rev_1,
            decision_id=dec_1,
            actor_id="admin-1",
        )
    assert exc_1.value.status_code == 409
    assert exc_1.value.reason == "request_rejected_during_sync"
    assert env["gw"].set_calls == 2
    gw_1 = env["gw"].lookup("persona-alpha")
    assert gw_1 is not None
    assert gw_1["profile_revision"] == env["base_rev"]
    assert "market_data_get_snapshot" not in gw_1["tools"]["allow"]
    assert "market_data_get_snapshot" not in gw_1.get("pantheon_tool_grants", {})
    st_1 = env["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    assert st_1["active_revision"] == env["base_rev"]
    assert st_1["pending_revision"] is None
    base_row_1 = next(r for r in st_1["revisions"] if r["revision_id"] == env["base_rev"])
    assert base_row_1["gateway_sync"]["verified"] is True
    assert base_row_1["gateway_sync"]["pending_retry"] is False
    assert base_row_1["snapshot_id"] is None

    with pytest.raises(ToolProfileRevisionError) as exc_1_retry:
        env["profile_owner"].sync_and_activate_revision(
            persona_id="persona-alpha",
            tenant_id="tenant-alpha",
            revision_id=rev_1,
            decision_id=dec_1,
            actor_id="admin-1",
        )
    assert exc_1_retry.value.status_code == 409
    assert exc_1_retry.value.reason == "approval_revoked"
    assert env["gw"].set_calls == 2

    # Case 2: immediate rollback fails once -> pending_retry=True; retry sync heals Gateway.
    req_2, dec_2, rev_2 = _apply_pending("market_data_get_snapshot", "1.0.9", "ptr-run-gw2", "p03-gw-lost-2", env["base_rev"])
    calls_2 = {"n": 0}
    sets_before_2 = env["gw"].set_calls

    def _write_reject_timeout_then_fail_rollback(persona_dict: dict[str, Any], **kw: Any) -> dict[str, Any]:
        calls_2["n"] += 1
        if calls_2["n"] == 1:
            orig_syncer(persona_dict, **kw)
            r_rej = env["persona_client"].post(
                f"/api/personas/persona-alpha/tool-capability-requests/{req_2}/status",
                headers=admin_hdr,
                json={"status": "rejected", "reason": "rejected_after_gw_write_retry"},
            )
            assert r_rej.status_code == 200, r_rej.text
            raise TimeoutError("lost response after gateway write")
        if calls_2["n"] == 2:
            raise TimeoutError("gateway down during rollback")
        return orig_syncer(persona_dict, **kw)

    env["profile_owner"]._gateway_syncer = _write_reject_timeout_then_fail_rollback
    with pytest.raises(ToolProfileRevisionError) as exc_2:
        env["profile_owner"].sync_and_activate_revision(
            persona_id="persona-alpha",
            tenant_id="tenant-alpha",
            revision_id=rev_2,
            decision_id=dec_2,
            actor_id="admin-1",
        )
    assert exc_2.value.status_code == 409
    assert exc_2.value.reason == "request_rejected_during_sync"
    st_2 = env["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    base_row_2 = next(r for r in st_2["revisions"] if r["revision_id"] == env["base_rev"])
    assert base_row_2["gateway_sync"]["verified"] is False
    assert base_row_2["gateway_sync"]["pending_retry"] is True
    assert "market_data_get_snapshot" in base_row_2["gateway_sync"]["must_exclude_tools"]

    with pytest.raises(ToolProfileRevisionError) as exc_2_retry:
        env["profile_owner"].sync_and_activate_revision(
            persona_id="persona-alpha",
            tenant_id="tenant-alpha",
            revision_id=rev_2,
            decision_id=dec_2,
            actor_id="admin-1",
        )
    assert exc_2_retry.value.status_code == 409
    assert exc_2_retry.value.reason == "approval_revoked"
    assert env["gw"].set_calls == sets_before_2 + 2
    gw_2 = env["gw"].lookup("persona-alpha")
    assert gw_2 is not None
    assert gw_2["profile_revision"] == env["base_rev"]
    assert "market_data_get_snapshot" not in gw_2["tools"]["allow"]
    assert "market_data_get_snapshot" not in gw_2.get("pantheon_tool_grants", {})
    st_2_healed = env["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    base_row_2_healed = next(r for r in st_2_healed["revisions"] if r["revision_id"] == env["base_rev"])
    assert base_row_2_healed["gateway_sync"]["verified"] is True
    assert base_row_2_healed["gateway_sync"]["pending_retry"] is False

    # Case 3: previously verified active r2 downgraded on failed r3 rollback, healed via POST /retry-pending.
    env["profile_owner"]._gateway_syncer = orig_syncer
    _req_r2, dec_r2, rev_r2 = _apply_pending(
        "pricing_run_analytics", "1.0.0", "ptr-run-gw3-base", "p03-gw-lost-3-base", env["base_rev"]
    )
    sy_r2 = env["profile_owner"].sync_and_activate_revision(
        persona_id="persona-alpha",
        tenant_id="tenant-alpha",
        revision_id=rev_r2,
        decision_id=dec_r2,
        actor_id="admin-1",
    )
    assert sy_r2["active_revision"] == rev_r2
    assert sy_r2["gateway_sync"]["verified"] is True

    req_r3, dec_r3, rev_r3 = _apply_pending(
        "market_data_get_snapshot", "1.0.9", "ptr-run-gw3-r3", "p03-gw-lost-3-r3", rev_r2
    )
    calls_3 = {"n": 0}

    def _write_reject_timeout_then_fail_rollback_3(persona_dict: dict[str, Any], **kw: Any) -> dict[str, Any]:
        calls_3["n"] += 1
        if calls_3["n"] == 1:
            orig_syncer(persona_dict, **kw)
            r_rej = env["persona_client"].post(
                f"/api/personas/persona-alpha/tool-capability-requests/{req_r3}/status",
                headers=admin_hdr,
                json={"status": "rejected", "reason": "rejected_r3_after_gw_write"},
            )
            assert r_rej.status_code == 200, r_rej.text
            raise TimeoutError("lost response on r3")
        if calls_3["n"] == 2:
            raise TimeoutError("gateway down during r2 rollback")
        return orig_syncer(persona_dict, **kw)

    env["profile_owner"]._gateway_syncer = _write_reject_timeout_then_fail_rollback_3
    with pytest.raises(ToolProfileRevisionError) as exc_3:
        env["profile_owner"].sync_and_activate_revision(
            persona_id="persona-alpha",
            tenant_id="tenant-alpha",
            revision_id=rev_r3,
            decision_id=dec_r3,
            actor_id="admin-1",
        )
    assert exc_3.value.status_code == 409
    assert exc_3.value.reason == "request_rejected_during_sync"
    st_3 = env["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    assert st_3["active_revision"] == rev_r2
    r2_row_dirty = next(r for r in st_3["revisions"] if r["revision_id"] == rev_r2)
    assert r2_row_dirty["gateway_sync"]["verified"] is False
    assert r2_row_dirty["gateway_sync"]["pending_retry"] is True

    rp_resp = env["persona_client"].post(
        "/api/personas/persona-alpha/tool-capability-requests/retry-pending",
        headers=admin_hdr,
    )
    assert rp_resp.status_code == 200, rp_resp.text
    gw_3 = env["gw"].lookup("persona-alpha")
    assert gw_3 is not None
    assert gw_3["profile_revision"] == rev_r2
    assert "pricing_run_analytics" in gw_3["tools"]["allow"]
    assert "pricing_run_analytics" in gw_3.get("pantheon_tool_grants", {})
    assert "market_data_get_snapshot" not in gw_3["tools"]["allow"]
    assert "market_data_get_snapshot" not in gw_3.get("pantheon_tool_grants", {})
    st_3_healed = env["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    r2_row_healed = next(r for r in st_3_healed["revisions"] if r["revision_id"] == rev_r2)
    assert r2_row_healed["gateway_sync"]["verified"] is True
    assert r2_row_healed["gateway_sync"]["pending_retry"] is False


def test_p03_inherited_terminal_p1_request_blocked_both_timings_and_clean_reapply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #9114 AC2 regression: terminal P1 ancestor A never activates via pending descendant B across 4x2 timings."""
    from services.persona.write_owner import CapabilitySnapshotNotFound

    def _snapshot_tools(env: dict[str, Any]) -> tuple[set[str], set[str], set[str]]:
        try:
            snap = env["cap_owner"].get_for_persona("persona-alpha", "daily_cycle").model_dump(mode="json")
        except CapabilitySnapshotNotFound:
            return set(), set(), set()
        meta = snap.get("metadata") if isinstance(snap.get("metadata"), dict) else {}
        return (
            set(snap.get("effective_tools") or []),
            set((meta.get("granted_tools") or {}).keys()),
            set((meta.get("tool_pins") or {}).keys()),
        )

    def _create_and_approve(
        env: dict[str, Any],
        admin_hdr: dict[str, str],
        *,
        tool_name: str,
        tool_ver: str,
        run_ref: str,
        idem: str,
    ) -> tuple[str, str]:
        body = _valid_tcr_body(
            gap_type="existing_tool_permission",
            requested_op=tool_name,
            snapshot_id="snap-base-1",
            data_classes=["market_daily"],
        )
        body["run_ref"] = run_ref
        tcr = env["persona_client"].post(
            "/api/personas/persona-alpha/tool-capability-requests",
            headers={**admin_hdr, "Idempotency-Key": idem},
            json=body,
        )
        assert tcr.status_code == 201, tcr.text
        tcr_doc = tcr.json()
        gs = _make_grant_scope(tcr_doc, tools=[tool_name], tool_version=tool_ver)
        gs["data_classes"] = ["market_daily"]
        assert _approve_in_governance(env, tcr_doc, grant_scope=gs).status_code == 200
        return tcr_doc["request_id"], tcr_doc["governance_decision_id"]

    for timing in ("before_sync", "during_sync_after_gw_write_before_receipt"):
        for term_status in ("rejected", "declined", "expired", "revoked"):
            sub_dir = tmp_path / f"{timing}_{term_status}"
            sub_dir.mkdir(parents=True, exist_ok=True)
            env = _build_stack(sub_dir, monkeypatch)
            admin_hdr = {"Authorization": f"Bearer {env['admin_token']}", "X-Tenant-Id": "tenant-alpha"}
            base_rev = env["base_rev"]

            req_a, dec_a = _create_and_approve(
                env,
                admin_hdr,
                tool_name="pricing_run_analytics",
                tool_ver="1.0.0",
                run_ref=f"ptr-inh-a-{timing}-{term_status}",
                idem=f"p03-inh-a-{timing}-{term_status}",
            )
            req_b, dec_b = _create_and_approve(
                env,
                admin_hdr,
                tool_name="market_data_get_snapshot",
                tool_ver="1.0.9",
                run_ref=f"ptr-inh-b-{timing}-{term_status}",
                idem=f"p03-inh-b-{timing}-{term_status}",
            )

            ap_a = env["persona_client"].post(
                "/api/personas/persona-alpha/tool-profile/apply",
                headers={**admin_hdr, "Idempotency-Key": f"ap-a-{timing}-{term_status}"},
                json={"request_id": req_a, "decision_id": dec_a, "expected_base_revision": base_rev},
            )
            assert ap_a.status_code == 201, ap_a.text
            rev_a = ap_a.json()["revision_id"]

            ap_b = env["persona_client"].post(
                "/api/personas/persona-alpha/tool-profile/apply",
                headers={**admin_hdr, "Idempotency-Key": f"ap-b-{timing}-{term_status}"},
                json={"request_id": req_b, "decision_id": dec_b, "expected_base_revision": rev_a},
            )
            assert ap_b.status_code == 201, ap_b.text
            rev_b = ap_b.json()["revision_id"]

            orig_syncer = env["profile_owner"]._gateway_syncer
            injected = {"done": False}
            if timing == "before_sync":
                r_term = env["persona_client"].post(
                    f"/api/personas/persona-alpha/tool-capability-requests/{req_a}/status",
                    headers=admin_hdr,
                    json={"status": term_status, "reason": f"ancestor_{term_status}_before_b_sync"},
                )
                assert r_term.status_code == 200, r_term.text
                assert r_term.json()["status"] == term_status
            else:
                def _term_after_gw_write(persona_dict: dict[str, Any], **kw: Any) -> dict[str, Any]:
                    receipt = orig_syncer(persona_dict, **kw)
                    if not injected["done"] and kw.get("expected_revision") == rev_b:
                        injected["done"] = True
                        r_term_inner = env["persona_client"].post(
                            f"/api/personas/persona-alpha/tool-capability-requests/{req_a}/status",
                            headers=admin_hdr,
                            json={"status": term_status, "reason": f"ancestor_{term_status}_during_b_sync"},
                        )
                        assert r_term_inner.status_code == 200, r_term_inner.text
                        assert r_term_inner.json()["status"] == term_status
                    return receipt

                env["profile_owner"]._gateway_syncer = _term_after_gw_write

            try:
                sync_1 = env["persona_client"].post(
                    "/api/personas/persona-alpha/tool-profile/sync",
                    headers=admin_hdr,
                    json={"revision_id": rev_b, "decision_id": dec_b},
                )
                sync_2 = env["persona_client"].post(
                    "/api/personas/persona-alpha/tool-profile/sync",
                    headers=admin_hdr,
                    json={"revision_id": rev_b, "decision_id": dec_b},
                )
            finally:
                env["profile_owner"]._gateway_syncer = orig_syncer

            if timing == "during_sync_after_gw_write_before_receipt":
                assert injected["done"] is True
            assert sync_1.status_code == 409, f"{timing}/{term_status}: sync_1={sync_1.status_code} {sync_1.text}"
            assert sync_2.status_code == 409, f"{timing}/{term_status}: sync_2={sync_2.status_code} {sync_2.text}"

            # Governance A stays approved; P1 A stays terminal; owner, snapshot, and Gateway exclude both A and B.
            assert env["gov_store"].get(dec_a).decision == "approved"
            assert env["profile_owner"].requests.get(
                persona_id="persona-alpha", tenant_id="tenant-alpha", request_id=req_a
            )["status"] == term_status
            st = env["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
            assert st["active_revision"] == base_rev
            assert st["pending_revision"] is None
            assert st["active_grants"] == {}
            assert dec_a in st["revoked_decisions"]
            assert dec_b not in st["revoked_decisions"]
            rev_a_row = next(r for r in st["revisions"] if r["revision_id"] == rev_a)
            rev_b_row = next(r for r in st["revisions"] if r["revision_id"] == rev_b)
            assert rev_a_row["state"] == "revoked"
            assert rev_b_row["state"] == "superseded"

            snap_eff, snap_granted, snap_pins = _snapshot_tools(env)
            assert "pricing_run_analytics" not in snap_eff
            assert "market_data_get_snapshot" not in snap_eff
            assert "pricing_run_analytics" not in snap_granted
            assert "market_data_get_snapshot" not in snap_granted
            assert "pricing_run_analytics" not in snap_pins
            assert "market_data_get_snapshot" not in snap_pins

            gw_after = env["gw"].lookup("persona-alpha")
            if gw_after is not None:
                if timing == "during_sync_after_gw_write_before_receipt":
                    assert gw_after.get("profile_revision") == base_rev
                else:
                    assert gw_after.get("profile_revision") in (None, base_rev)
                assert "pricing_run_analytics" not in gw_after["tools"]["allow"]
                assert "market_data_get_snapshot" not in gw_after["tools"]["allow"]
                assert "pricing_run_analytics" not in gw_after.get("pantheon_tool_grants", {})
                assert "market_data_get_snapshot" not in gw_after.get("pantheon_tool_grants", {})

            # Clean reapply path for still-valid B onto baseline r1 -> r4 activates B alone.
            reap_b = env["persona_client"].post(
                "/api/personas/persona-alpha/tool-profile/apply",
                headers={**admin_hdr, "Idempotency-Key": f"reap-b-{timing}-{term_status}"},
                json={"request_id": req_b, "decision_id": dec_b, "expected_base_revision": base_rev},
            )
            assert reap_b.status_code == 201, reap_b.text
            rev_b2 = reap_b.json()["revision_id"]
            assert rev_b2 != rev_b
            assert set(reap_b.json()["active_grants"].keys()) == {"market_data_get_snapshot"}
            sync_b2 = env["persona_client"].post(
                "/api/personas/persona-alpha/tool-profile/sync",
                headers=admin_hdr,
                json={"revision_id": rev_b2, "decision_id": dec_b},
            )
            assert sync_b2.status_code == 200, sync_b2.text
            assert sync_b2.json()["effective"] is True

            st_final = env["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
            assert st_final["active_revision"] == rev_b2
            assert set(st_final["active_grants"].keys()) == {"market_data_get_snapshot"}
            snap_eff2, snap_granted2, snap_pins2 = _snapshot_tools(env)
            assert "market_data_get_snapshot" in snap_eff2
            assert "pricing_run_analytics" not in snap_eff2
            assert set(snap_granted2) == {"market_data_get_snapshot"}
            assert "pricing_run_analytics" not in snap_pins2
            gw_final = env["gw"].lookup("persona-alpha")
            assert gw_final is not None
            assert gw_final["profile_revision"] == rev_b2
            assert "market_data_get_snapshot" in gw_final["tools"]["allow"]
            assert "pricing_run_analytics" not in gw_final["tools"]["allow"]
            assert set(gw_final.get("pantheon_tool_grants", {}).keys()) == {"market_data_get_snapshot"}


def test_p03_inherited_terminal_bypass_rollback_retry_apply_and_chain_invalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #9114 AC2 regression: wrapper-bypass terminal ancestor, rollback retry, apply guard, 3-deep chain, rollback/live read."""
    env = _build_stack(tmp_path, monkeypatch)
    admin_hdr = {"Authorization": f"Bearer {env['admin_token']}", "X-Tenant-Id": "tenant-alpha"}
    req_owner = env["profile_owner"].requests
    orig_syncer = env["profile_owner"]._gateway_syncer

    def _create_and_approve(tool_name: str, tool_ver: str | None, run_ref: str, idem: str) -> tuple[str, str]:
        body = _valid_tcr_body(
            gap_type="existing_tool_permission",
            requested_op=tool_name,
            snapshot_id="snap-base-1",
            data_classes=["market_daily"],
        )
        body["run_ref"] = run_ref
        tcr = env["persona_client"].post(
            "/api/personas/persona-alpha/tool-capability-requests",
            headers={**admin_hdr, "Idempotency-Key": idem},
            json=body,
        )
        assert tcr.status_code == 201, tcr.text
        tcr_doc = tcr.json()
        gs = (_current_mcp_grant_scope(tcr_doc, tool_name) if tool_ver is None
              else _make_grant_scope(tcr_doc, tools=[tool_name], tool_version=tool_ver))
        gs["data_classes"] = ["market_daily"]
        assert _approve_in_governance(env, tcr_doc, grant_scope=gs).status_code == 200
        return tcr_doc["request_id"], tcr_doc["governance_decision_id"]

    def _apply_http(req_id: str, dec_id: str, base_rev: str, idem: str) -> str:
        r = env["persona_client"].post(
            "/api/personas/persona-alpha/tool-profile/apply",
            headers={**admin_hdr, "Idempotency-Key": idem},
            json={"request_id": req_id, "decision_id": dec_id, "expected_base_revision": base_rev},
        )
        assert r.status_code == 201, r.text
        return r.json()["revision_id"]

    def _bypass_terminal(req_id: str, status: str) -> None:
        type(req_owner).transition_terminal_status(
            req_owner,
            persona_id="persona-alpha",
            tenant_id="tenant-alpha",
            request_id=req_id,
            status=status,
            actor_id="direct-bypass",
            reason=f"bypass_{status}",
        )

    # Subcase A: Wrapper-bypass terminal A after Gateway write of r3 + rollback fails once -> pending_retry healed by retry sync.
    base_rev = env["base_rev"]
    req_a1, dec_a1 = _create_and_approve("pricing_run_analytics", "1.0.0", "ptr-byp-a1", "p03-byp-a1")
    req_b1, dec_b1 = _create_and_approve("market_data_get_snapshot", "1.0.9", "ptr-byp-b1", "p03-byp-b1")
    rev_a1 = _apply_http(req_a1, dec_a1, base_rev, "ap-byp-a1")
    rev_b1 = _apply_http(req_b1, dec_b1, rev_a1, "ap-byp-b1")
    calls_a = {"n": 0}

    def _bypass_then_fail_rollback(persona_dict: dict[str, Any], **kw: Any) -> dict[str, Any]:
        calls_a["n"] += 1
        if calls_a["n"] == 1:
            receipt = orig_syncer(persona_dict, **kw)
            _bypass_terminal(req_a1, "rejected")
            return receipt
        if calls_a["n"] == 2:
            raise TimeoutError("rollback gateway down")
        return orig_syncer(persona_dict, **kw)

    env["profile_owner"]._gateway_syncer = _bypass_then_fail_rollback
    try:
        s1 = env["persona_client"].post(
            "/api/personas/persona-alpha/tool-profile/sync",
            headers=admin_hdr,
            json={"revision_id": rev_b1, "decision_id": dec_b1},
        )
        assert s1.status_code == 409, s1.text
        assert s1.json()["detail"]["reason"] == "inherited_grant_revoked_during_sync"
        assert s1.json()["detail"]["gateway_verified"] is False
        st_dirty = env["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
        base_row_dirty = next(r for r in st_dirty["revisions"] if r["revision_id"] == base_rev)
        assert base_row_dirty["gateway_sync"]["pending_retry"] is True
        assert {"pricing_run_analytics", "market_data_get_snapshot"} <= set(base_row_dirty["gateway_sync"]["must_exclude_tools"])

        # Retry sync on superseded rev_b1 returns 409 AND heals Gateway to base_rev!
        s2 = env["persona_client"].post(
            "/api/personas/persona-alpha/tool-profile/sync",
            headers=admin_hdr,
            json={"revision_id": rev_b1, "decision_id": dec_b1},
        )
        assert s2.status_code == 409, s2.text
        assert s2.json()["detail"]["reason"] == "revision_not_activatable"
        gw_healed = env["gw"].lookup("persona-alpha")
        assert gw_healed is not None
        assert gw_healed["profile_revision"] == base_rev
        assert "pricing_run_analytics" not in gw_healed["tools"]["allow"]
        assert "market_data_get_snapshot" not in gw_healed["tools"]["allow"]
        assert gw_healed.get("pantheon_tool_grants", {}) == {}
        st_healed = env["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
        base_row_healed = next(r for r in st_healed["revisions"] if r["revision_id"] == base_rev)
        assert base_row_healed["gateway_sync"]["verified"] is True
        assert base_row_healed["gateway_sync"]["pending_retry"] is False
    finally:
        env["profile_owner"]._gateway_syncer = orig_syncer

    # Clean reapply of B succeeds.
    rev_b1_reap = _apply_http(req_b1, dec_b1, base_rev, "reap-byp-b1")
    sb1 = env["persona_client"].post(
        "/api/personas/persona-alpha/tool-profile/sync",
        headers=admin_hdr,
        json={"revision_id": rev_b1_reap, "decision_id": dec_b1},
    )
    assert sb1.status_code == 200, sb1.text
    assert set(sb1.json()["active_grants"].keys()) == {"market_data_get_snapshot"}
    active_after_a = sb1.json()["active_revision"]

    # Subcase B: Wrapper-bypass terminal A before B apply -> apply B onto r_a fails 409 inherited_grant_revoked.
    req_a2, dec_a2 = _create_and_approve("pricing_run_analytics", "1.0.0", "ptr-byp-a2", "p03-byp-a2")
    req_b2, dec_b2 = _create_and_approve("research_run_backtest", "1.0.0", "ptr-byp-b2", "p03-byp-b2")
    rev_a2 = _apply_http(req_a2, dec_a2, active_after_a, "ap-byp-a2")
    _bypass_terminal(req_a2, "declined")
    ap_b2_fail = env["persona_client"].post(
        "/api/personas/persona-alpha/tool-profile/apply",
        headers={**admin_hdr, "Idempotency-Key": "ap-byp-b2-fail"},
        json={"request_id": req_b2, "decision_id": dec_b2, "expected_base_revision": rev_a2},
    )
    assert ap_b2_fail.status_code == 409, ap_b2_fail.text
    assert ap_b2_fail.json()["detail"]["reason"] == "inherited_grant_revoked"
    st_b = env["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    assert st_b["active_revision"] == active_after_a
    assert st_b["pending_revision"] is None
    assert dec_a2 in st_b["revoked_decisions"]
    assert next(r for r in st_b["revisions"] if r["revision_id"] == rev_a2)["state"] == "revoked"
    # Clean reapply of B2 onto active_after_a succeeds.
    rev_b2_ok = _apply_http(req_b2, dec_b2, active_after_a, "ap-byp-b2-ok")
    assert rev_b2_ok

    # Subcase C: Gateway TimeoutError (lost response after Gateway write) when A became terminal during B sync.
    req_a3, dec_a3 = _create_and_approve("pricing_run_analytics", None, "ptr-byp-a3", "p03-byp-a3")
    req_b3, dec_b3 = _create_and_approve("tool_search", "1.0.0", "ptr-byp-b3", "p03-byp-b3")
    # Clear pending rev_b2_ok first by bypassing req_b2? Better: sync onto clean base via rollback first.
    rb_clean = env["profile_owner"].rollback_to_safe_revision(
        persona_id="persona-alpha",
        tenant_id="tenant-alpha",
        target_revision_id=base_rev,
        reason="reset_for_subcase_c",
        actor_id="admin-1",
        freeze_new_grants=False,
    )
    base_c = rb_clean["active_revision"]
    rev_a3 = _apply_http(req_a3, dec_a3, base_c, "ap-byp-a3")
    rev_b3 = _apply_http(req_b3, dec_b3, rev_a3, "ap-byp-b3")
    calls_c = {"n": 0}

    def _write_bypass_timeout(persona_dict: dict[str, Any], **kw: Any) -> dict[str, Any]:
        calls_c["n"] += 1
        if calls_c["n"] == 1:
            orig_syncer(persona_dict, **kw)
            _bypass_terminal(req_a3, "expired")
            raise TimeoutError("lost response after gw write with terminal ancestor")
        return orig_syncer(persona_dict, **kw)

    env["profile_owner"]._gateway_syncer = _write_bypass_timeout
    try:
        sc = env["persona_client"].post(
            "/api/personas/persona-alpha/tool-profile/sync",
            headers=admin_hdr,
            json={"revision_id": rev_b3, "decision_id": dec_b3},
        )
        assert sc.status_code == 409, sc.text
        assert sc.json()["detail"]["reason"] == "inherited_grant_revoked_during_sync"
        assert sc.json()["detail"]["gateway_verified"] is True
        gw_c = env["gw"].lookup("persona-alpha")
        assert gw_c is not None
        assert gw_c["profile_revision"] == base_c
        assert "pricing_run_analytics" not in gw_c["tools"]["allow"]
        assert "tool_search" not in gw_c["tools"]["allow"]
        assert gw_c.get("pantheon_tool_grants", {}) == {}
    finally:
        env["profile_owner"]._gateway_syncer = orig_syncer

    rev_b3_reap = _apply_http(req_b3, dec_b3, base_c, "reap-byp-b3")
    assert env["persona_client"].post(
        "/api/personas/persona-alpha/tool-profile/sync",
        headers=admin_hdr,
        json={"revision_id": rev_b3_reap, "decision_id": dec_b3},
    ).status_code == 200

    # Subcase D: 3-deep pending chain (r2 A -> r3 B -> r4 C); rejecting A revokes r2 and supersedes BOTH r3 & r4,
    # and rollback_to_safe_revision / live_verify_active_grants exclude grants whose P1 request became terminal.
    sub_d = tmp_path / "subcase_d"
    sub_d.mkdir(parents=True, exist_ok=True)
    env = _build_stack(sub_d, monkeypatch)
    admin_hdr = {"Authorization": f"Bearer {env['admin_token']}", "X-Tenant-Id": "tenant-alpha"}
    req_owner = env["profile_owner"].requests
    base_d = env["base_rev"]
    req_d_a, dec_d_a = _create_and_approve("pricing_run_analytics", "1.0.0", "ptr-chain-a", "p03-chain-a")
    req_d_b, dec_d_b = _create_and_approve("market_data_get_snapshot", "1.0.9", "ptr-chain-b", "p03-chain-b")
    req_d_c, dec_d_c = _create_and_approve("research_run_backtest", "1.0.0", "ptr-chain-c", "p03-chain-c")
    rev_d_a = _apply_http(req_d_a, dec_d_a, base_d, "ap-chain-a")
    rev_d_b = _apply_http(req_d_b, dec_d_b, rev_d_a, "ap-chain-b")
    rev_d_c = _apply_http(req_d_c, dec_d_c, rev_d_b, "ap-chain-c")

    rej_d = env["persona_client"].post(
        f"/api/personas/persona-alpha/tool-capability-requests/{req_d_a}/status",
        headers=admin_hdr,
        json={"status": "rejected", "reason": "chain_root_rejected"},
    )
    assert rej_d.status_code == 200, rej_d.text
    st_d = env["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    assert st_d["active_revision"] == base_d
    assert st_d["pending_revision"] is None
    assert next(r for r in st_d["revisions"] if r["revision_id"] == rev_d_a)["state"] == "revoked"
    assert next(r for r in st_d["revisions"] if r["revision_id"] == rev_d_b)["state"] == "superseded"
    assert next(r for r in st_d["revisions"] if r["revision_id"] == rev_d_c)["state"] == "superseded"
    assert dec_d_b not in st_d["applied_decisions"]
    assert dec_d_c not in st_d["applied_decisions"]

    # Both B and C remain cleanly re-applicable onto base_d.
    rev_d_b2 = _apply_http(req_d_b, dec_d_b, base_d, "reap-chain-b")
    assert env["persona_client"].post(
        "/api/personas/persona-alpha/tool-profile/sync",
        headers=admin_hdr,
        json={"revision_id": rev_d_b2, "decision_id": dec_d_b},
    ).status_code == 200
    rev_d_c2 = _apply_http(req_d_c, dec_d_c, rev_d_b2, "reap-chain-c")
    assert env["persona_client"].post(
        "/api/personas/persona-alpha/tool-profile/sync",
        headers=admin_hdr,
        json={"revision_id": rev_d_c2, "decision_id": dec_d_c},
    ).status_code == 200

    # Bypass-terminal req_d_b while active -> live_verify_active_grants AND rollback_to_safe_revision exclude it!
    _bypass_terminal(req_d_b, "revoked")
    p_dict = env["persona_owner"].get("persona-alpha").model_dump(mode="json")
    verified_dict = env["profile_owner"].live_verify_active_grants(p_dict)
    assert dec_d_b in verified_dict["metadata"]["tool_profile_state"]["revoked_decisions"]
    assert dec_d_c not in verified_dict["metadata"]["tool_profile_state"]["revoked_decisions"]

    rb_excl = env["profile_owner"].rollback_to_safe_revision(
        persona_id="persona-alpha",
        tenant_id="tenant-alpha",
        target_revision_id=rev_d_c2,
        reason="exclude_terminal_grant_on_rollback",
        actor_id="admin-1",
        freeze_new_grants=False,
    )
    assert "market_data_get_snapshot" not in rb_excl["allowed_tools"]
    assert "research_run_backtest" in rb_excl["allowed_tools"]
    assert dec_d_b in rb_excl["revoked_decisions"]


def test_p03_own_pin_expiry_during_snapshot_or_post_cas_blocks_activation_and_restores_safe_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #9114 round-5 regression (Finding 1): own-pin expiry during snapshot or post-CAS blocks activation."""
    from services.persona.write_owner import CapabilitySnapshotNotFound

    def _snapshot_tools(env: dict[str, Any]) -> tuple[str | None, set[str], set[str], set[str]]:
        try:
            snap = env["cap_owner"].get_for_persona("persona-alpha", "daily_cycle").model_dump(mode="json")
        except CapabilitySnapshotNotFound:
            return None, set(), set(), set()
        meta = snap.get("metadata") if isinstance(snap.get("metadata"), dict) else {}
        return (
            snap.get("snapshot_id"),
            set(snap.get("effective_tools") or []),
            set((meta.get("granted_tools") or {}).keys()),
            set((meta.get("tool_pins") or {}).keys()),
        )

    def _setup_a(sub_name: str) -> tuple[dict[str, Any], dict[str, str], str, str, str]:
        sub_dir = tmp_path / sub_name
        sub_dir.mkdir(parents=True, exist_ok=True)
        env = _build_stack(sub_dir, monkeypatch)
        admin_hdr = {"Authorization": f"Bearer {env['admin_token']}", "X-Tenant-Id": "tenant-alpha"}
        body = _valid_tcr_body(
            gap_type="existing_tool_permission",
            requested_op="pricing_run_analytics",
            snapshot_id="snap-base-1",
            data_classes=["market_daily"],
        )
        body["run_ref"] = f"ptr-own-exp-{sub_name}"
        tcr = env["persona_client"].post(
            "/api/personas/persona-alpha/tool-capability-requests",
            headers={**admin_hdr, "Idempotency-Key": f"p03-own-exp-{sub_name}"},
            json=body,
        )
        assert tcr.status_code == 201, tcr.text
        tcr_doc = tcr.json()
        gs = _make_grant_scope(tcr_doc, tools=["pricing_run_analytics"], tool_version="1.0.0")
        gs["data_classes"] = ["market_daily"]
        assert _approve_in_governance(env, tcr_doc, grant_scope=gs, expires_delta_hours=1).status_code == 200
        ap = env["persona_client"].post(
            "/api/personas/persona-alpha/tool-profile/apply",
            headers={**admin_hdr, "Idempotency-Key": f"ap-own-exp-{sub_name}"},
            json={
                "request_id": tcr_doc["request_id"],
                "decision_id": tcr_doc["governance_decision_id"],
                "expected_base_revision": env["base_rev"],
            },
        )
        assert ap.status_code == 201, ap.text
        return env, admin_hdr, tcr_doc["request_id"], tcr_doc["governance_decision_id"], ap.json()["revision_id"]

    # Subcase 1A: Gateway TimeoutError -> 503; retry at +3599s, clock advances to +3601s after snapshot write.
    env, admin_hdr, req_a, dec_a, rev_a = _setup_a("subcase_1a")
    base_rev = env["base_rev"]
    orig_syncer = env["profile_owner"]._gateway_syncer
    orig_issue = env["profile_owner"]._issue_capability_snapshot

    def _timeout_once(persona_dict: dict[str, Any], **kw: Any) -> dict[str, Any]:
        raise TimeoutError("initial gateway timeout")

    env["profile_owner"]._gateway_syncer = _timeout_once
    s_fail = env["persona_client"].post(
        "/api/personas/persona-alpha/tool-profile/sync",
        headers=admin_hdr,
        json={"revision_id": rev_a, "decision_id": dec_a},
    )
    assert s_fail.status_code == 503, s_fail.text

    env["profile_owner"]._gateway_syncer = orig_syncer
    env["clock"]["now"] = env["t0"] + timedelta(seconds=3599)
    advanced = {"done": False}

    def _issue_then_expire(**kw: Any) -> dict[str, Any]:
        snap = orig_issue(**kw)
        if not advanced["done"]:
            advanced["done"] = True
            env["clock"]["now"] = env["t0"] + timedelta(seconds=3601)
        return snap

    env["profile_owner"]._issue_capability_snapshot = _issue_then_expire
    try:
        s_exp = env["persona_client"].post(
            "/api/personas/persona-alpha/tool-profile/sync",
            headers=admin_hdr,
            json={"revision_id": rev_a, "decision_id": dec_a},
        )
    finally:
        env["profile_owner"]._issue_capability_snapshot = orig_issue

    assert advanced["done"] is True
    assert s_exp.status_code == 409, s_exp.text
    assert s_exp.json()["detail"]["reason"] == "approval_expired_during_sync"
    assert s_exp.json()["detail"]["gateway_verified"] is True

    st_1a = env["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    assert st_1a["active_revision"] == base_rev
    assert st_1a["pending_revision"] is None
    assert st_1a["active_grants"] == {}
    rev_a_row = next(r for r in st_1a["revisions"] if r["revision_id"] == rev_a)
    assert rev_a_row["state"] == "revoked"
    assert env["profile_owner"].requests.get(
        persona_id="persona-alpha", tenant_id="tenant-alpha", request_id=req_a
    )["status"] == "expired"
    gw_1a = env["gw"].lookup("persona-alpha")
    assert gw_1a is not None
    assert gw_1a["profile_revision"] == base_rev
    assert "pricing_run_analytics" not in gw_1a["tools"]["allow"]
    assert "pricing_run_analytics" not in gw_1a.get("pantheon_tool_grants", {})
    _sid, eff, granted, pins = _snapshot_tools(env)
    assert "pricing_run_analytics" not in eff
    assert "pricing_run_analytics" not in granted
    assert "pricing_run_analytics" not in pins

    s_third = env["persona_client"].post(
        "/api/personas/persona-alpha/tool-profile/sync",
        headers=admin_hdr,
        json={"revision_id": rev_a, "decision_id": dec_a},
    )
    assert s_third.status_code == 409, s_third.text
    assert s_third.json()["detail"]["reason"] == "approval_expired"

    # Subcase 1B: Gateway rollback fails once on abort -> pending_retry=True, heals on retry sync.
    env_b, hdr_b, req_b, dec_b, rev_b = _setup_a("subcase_1b")
    base_b = env_b["base_rev"]
    orig_syncer_b = env_b["profile_owner"]._gateway_syncer
    orig_issue_b = env_b["profile_owner"]._issue_capability_snapshot
    env_b["clock"]["now"] = env_b["t0"] + timedelta(seconds=3599)
    calls_b = {"n": 0}

    def _sync_then_fail_rb(persona_dict: dict[str, Any], **kw: Any) -> dict[str, Any]:
        calls_b["n"] += 1
        if calls_b["n"] == 2:
            raise TimeoutError("rollback down")
        return orig_syncer_b(persona_dict, **kw)

    def _issue_then_expire_b(**kw: Any) -> dict[str, Any]:
        snap = orig_issue_b(**kw)
        env_b["clock"]["now"] = env_b["t0"] + timedelta(seconds=3601)
        return snap

    env_b["profile_owner"]._gateway_syncer = _sync_then_fail_rb
    env_b["profile_owner"]._issue_capability_snapshot = _issue_then_expire_b
    try:
        sb_1 = env_b["persona_client"].post(
            "/api/personas/persona-alpha/tool-profile/sync",
            headers=hdr_b,
            json={"revision_id": rev_b, "decision_id": dec_b},
        )
    finally:
        env_b["profile_owner"]._issue_capability_snapshot = orig_issue_b
    assert sb_1.status_code == 409, sb_1.text
    assert sb_1.json()["detail"]["reason"] == "approval_expired_during_sync"
    assert sb_1.json()["detail"]["gateway_verified"] is False
    st_b_dirty = env_b["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    base_row_dirty = next(r for r in st_b_dirty["revisions"] if r["revision_id"] == base_b)
    assert base_row_dirty["gateway_sync"]["verified"] is False
    assert base_row_dirty["gateway_sync"]["pending_retry"] is True

    sb_2 = env_b["persona_client"].post(
        "/api/personas/persona-alpha/tool-profile/sync",
        headers=hdr_b,
        json={"revision_id": rev_b, "decision_id": dec_b},
    )
    assert sb_2.status_code == 409, sb_2.text
    assert sb_2.json()["detail"]["reason"] == "approval_expired"
    gw_b = env_b["gw"].lookup("persona-alpha")
    assert gw_b is not None
    assert gw_b["profile_revision"] == base_b
    assert "pricing_run_analytics" not in gw_b["tools"]["allow"]
    assert "pricing_run_analytics" not in gw_b.get("pantheon_tool_grants", {})
    st_b_healed = env_b["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    base_row_healed = next(r for r in st_b_healed["revisions"] if r["revision_id"] == base_b)
    assert base_row_healed["gateway_sync"]["verified"] is True
    assert base_row_healed["gateway_sync"]["pending_retry"] is False
    assert env_b["profile_owner"].requests.get(
        persona_id="persona-alpha", tenant_id="tenant-alpha", request_id=req_b
    )["status"] == "expired"

    # Subcase 1C: Post-commit final check window (clock advances after _record_request_apply_transition_guarded).
    env_c, hdr_c, req_c, dec_c, rev_c = _setup_a("subcase_1c")
    orig_rec_c = env_c["profile_owner"]._record_request_apply_transition_guarded
    env_c["clock"]["now"] = env_c["t0"] + timedelta(seconds=3599)
    tripped_c = {"done": False}

    def _rec_then_expire(**kw: Any) -> Any:
        out = orig_rec_c(**kw)
        if not tripped_c["done"] and kw.get("status") == "effective":
            tripped_c["done"] = True
            env_c["clock"]["now"] = env_c["t0"] + timedelta(seconds=3601)
        return out

    env_c["profile_owner"]._record_request_apply_transition_guarded = _rec_then_expire
    try:
        sc = env_c["persona_client"].post(
            "/api/personas/persona-alpha/tool-profile/sync",
            headers=hdr_c,
            json={"revision_id": rev_c, "decision_id": dec_c},
        )
    finally:
        env_c["profile_owner"]._record_request_apply_transition_guarded = orig_rec_c
    assert tripped_c["done"] is True
    assert sc.status_code == 409, sc.text
    assert sc.json()["detail"]["reason"] == "approval_expired_during_sync"
    st_c = env_c["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    assert st_c["active_revision"] != rev_c
    assert st_c["active_grants"] == {}
    assert env_c["profile_owner"].requests.get(
        persona_id="persona-alpha", tenant_id="tenant-alpha", request_id=req_c
    )["status"] == "expired"
    gw_c = env_c["gw"].lookup("persona-alpha")
    assert gw_c is not None
    assert gw_c["profile_revision"] == st_c["active_revision"]
    assert "pricing_run_analytics" not in gw_c["tools"]["allow"]
    assert "pricing_run_analytics" not in gw_c.get("pantheon_tool_grants", {})
    _sid_c, eff_c, granted_c, pins_c = _snapshot_tools(env_c)
    assert "pricing_run_analytics" not in eff_c
    assert "pricing_run_analytics" not in granted_c
    assert "pricing_run_analytics" not in pins_c


def test_p03_reject_inherited_active_grant_removes_a_preserves_b_across_owner_gateway_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #9114 round-5 regression (Finding 2): rejecting effective inherited A strips A and preserves B."""
    from services.persona.tool_lifecycle_governance import _tombstone_pending_revision_for_request_or_decision
    from services.persona.write_owner import CapabilitySnapshotNotFound

    def _snapshot_tools(env: dict[str, Any]) -> tuple[set[str], set[str], set[str]]:
        try:
            snap = env["cap_owner"].get_for_persona("persona-alpha", "daily_cycle").model_dump(mode="json")
        except CapabilitySnapshotNotFound:
            return set(), set(), set()
        meta = snap.get("metadata") if isinstance(snap.get("metadata"), dict) else {}
        return (
            set(snap.get("effective_tools") or []),
            set((meta.get("granted_tools") or {}).keys()),
            set((meta.get("tool_pins") or {}).keys()),
        )

    def _grant_effective_ab(sub_name: str) -> tuple[dict[str, Any], dict[str, str], str, str, str, str, str, str]:
        sub_dir = tmp_path / sub_name
        sub_dir.mkdir(parents=True, exist_ok=True)
        env = _build_stack(sub_dir, monkeypatch)
        admin_hdr = {"Authorization": f"Bearer {env['admin_token']}", "X-Tenant-Id": "tenant-alpha"}

        def _create_approve_apply_sync(
            tool_name: str, tool_ver: str, ttl_h: int, base_rev: str, tag: str
        ) -> tuple[str, str, str]:
            body = _valid_tcr_body(
                gap_type="existing_tool_permission",
                requested_op=tool_name,
                snapshot_id="snap-base-1",
                data_classes=["market_daily"],
            )
            body["run_ref"] = f"ptr-{sub_name}-{tag}"
            tcr = env["persona_client"].post(
                "/api/personas/persona-alpha/tool-capability-requests",
                headers={**admin_hdr, "Idempotency-Key": f"tcr-{sub_name}-{tag}"},
                json=body,
            )
            assert tcr.status_code == 201, tcr.text
            tcr_doc = tcr.json()
            gs = _make_grant_scope(tcr_doc, tools=[tool_name], tool_version=tool_ver)
            gs["data_classes"] = ["market_daily"]
            assert _approve_in_governance(env, tcr_doc, grant_scope=gs, expires_delta_hours=ttl_h).status_code == 200
            ap = env["persona_client"].post(
                "/api/personas/persona-alpha/tool-profile/apply",
                headers={**admin_hdr, "Idempotency-Key": f"ap-{sub_name}-{tag}"},
                json={
                    "request_id": tcr_doc["request_id"],
                    "decision_id": tcr_doc["governance_decision_id"],
                    "expected_base_revision": base_rev,
                },
            )
            assert ap.status_code == 201, ap.text
            rev_id = ap.json()["revision_id"]
            sy = env["persona_client"].post(
                "/api/personas/persona-alpha/tool-profile/sync",
                headers=admin_hdr,
                json={"revision_id": rev_id, "decision_id": tcr_doc["governance_decision_id"]},
            )
            assert sy.status_code == 200, sy.text
            assert sy.json()["effective"] is True
            return tcr_doc["request_id"], tcr_doc["governance_decision_id"], rev_id

        req_a, dec_a, rev_a = _create_approve_apply_sync("pricing_run_analytics", "1.0.0", 1, env["base_rev"], "a")
        req_b, dec_b, rev_b = _create_approve_apply_sync("market_data_get_snapshot", "1.0.9", 24, rev_a, "b")
        return env, admin_hdr, req_a, dec_a, rev_a, req_b, dec_b, rev_b

    # Subcase 2A: exact Codex Finding 2 sequence.
    env, admin_hdr, req_a, dec_a, rev_a, req_b, dec_b, rev_b = _grant_effective_ab("subcase_2a")
    # Canonical mismatch must still fail closed.
    assert _tombstone_pending_revision_for_request_or_decision(
        env["profile_owner"],
        persona_id="persona-alpha",
        tenant_id="tenant-alpha",
        request_id=req_a,
        decision_id=dec_b,
        actor_id="admin-1",
        reason="mismatch_test",
        governance_state="rejected",
    ) is False
    st_pre = env["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    assert st_pre["active_revision"] == rev_b
    assert set(st_pre["active_grants"].keys()) == {"pricing_run_analytics", "market_data_get_snapshot"}

    rej_1 = env["persona_client"].post(
        f"/api/personas/persona-alpha/tool-capability-requests/{req_a}/status",
        headers=admin_hdr,
        json={"status": "rejected", "reason": "reject_inherited_a"},
    )
    assert rej_1.status_code == 200, rej_1.text
    st_1 = env["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    safe_rev = st_1["active_revision"]
    assert safe_rev != rev_b
    assert set(st_1["active_grants"].keys()) == {"market_data_get_snapshot"}
    assert "pricing_run_analytics" not in st_1["active_grants"]
    assert dec_a in st_1["revoked_decisions"]
    assert dec_b not in st_1["revoked_decisions"]
    assert next(r for r in st_1["revisions"] if r["revision_id"] == rev_a)["state"] == "revoked"
    assert next(r for r in st_1["revisions"] if r["revision_id"] == rev_b)["state"] == "superseded"
    assert env["profile_owner"].requests.get(
        persona_id="persona-alpha", tenant_id="tenant-alpha", request_id=req_a
    )["status"] == "rejected"
    assert env["profile_owner"].requests.get(
        persona_id="persona-alpha", tenant_id="tenant-alpha", request_id=req_b
    )["status"] == "effective"
    gw_1 = env["gw"].lookup("persona-alpha")
    assert gw_1 is not None
    assert gw_1["profile_revision"] == safe_rev
    assert "pricing_run_analytics" not in gw_1["tools"]["allow"]
    assert "market_data_get_snapshot" in gw_1["tools"]["allow"]
    assert set(gw_1.get("pantheon_tool_grants", {}).keys()) == {"market_data_get_snapshot"}
    snap_eff, snap_granted, snap_pins = _snapshot_tools(env)
    assert "pricing_run_analytics" not in snap_eff
    assert "market_data_get_snapshot" in snap_eff
    assert set(snap_granted) == {"market_data_get_snapshot"}
    assert "pricing_run_analytics" not in snap_pins
    assert "market_data_get_snapshot" in snap_pins

    # Replay /status rejected and /retry-pending stay 200 and keep B alone.
    rej_2 = env["persona_client"].post(
        f"/api/personas/persona-alpha/tool-capability-requests/{req_a}/status",
        headers=admin_hdr,
        json={"status": "rejected", "reason": "reject_inherited_a_replay"},
    )
    assert rej_2.status_code == 200, rej_2.text
    rp = env["persona_client"].post(
        "/api/personas/persona-alpha/tool-capability-requests/retry-pending",
        headers=admin_hdr,
    )
    assert rp.status_code == 200, rp.text
    st_after = env["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    assert st_after["active_revision"] == safe_rev
    assert set(st_after["active_grants"].keys()) == {"market_data_get_snapshot"}

    # Subcase 2B: Gateway fails on first /status rejected -> pending_retry=True; /retry-pending heals Gateway.
    env_b, hdr_b, req_a2, _dec_a2, _rev_a2, req_b2, _dec_b2, rev_b2 = _grant_effective_ab("subcase_2b")
    orig_syncer_b = env_b["profile_owner"]._gateway_syncer

    def _fail_gw(persona_dict: dict[str, Any], **kw: Any) -> dict[str, Any]:
        raise TimeoutError("gw down during inherited revoke")

    env_b["profile_owner"]._gateway_syncer = _fail_gw
    rb_rej = env_b["persona_client"].post(
        f"/api/personas/persona-alpha/tool-capability-requests/{req_a2}/status",
        headers=hdr_b,
        json={"status": "rejected", "reason": "reject_with_gw_outage"},
    )
    assert rb_rej.status_code == 200, rb_rej.text
    st_b_dirty = env_b["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    safe_rev_b = st_b_dirty["active_revision"]
    assert safe_rev_b != rev_b2
    assert set(st_b_dirty["active_grants"].keys()) == {"market_data_get_snapshot"}
    safe_row_dirty = next(r for r in st_b_dirty["revisions"] if r["revision_id"] == safe_rev_b)
    assert safe_row_dirty["gateway_sync"]["verified"] is False
    assert safe_row_dirty["gateway_sync"]["pending_retry"] is True
    assert env_b["profile_owner"].requests.get(
        persona_id="persona-alpha", tenant_id="tenant-alpha", request_id=req_b2
    )["status"] == "effective"

    env_b["profile_owner"]._gateway_syncer = orig_syncer_b
    rp_b = env_b["persona_client"].post(
        "/api/personas/persona-alpha/tool-capability-requests/retry-pending",
        headers=hdr_b,
    )
    assert rp_b.status_code == 200, rp_b.text
    st_b_healed = env_b["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    safe_row_healed = next(r for r in st_b_healed["revisions"] if r["revision_id"] == safe_rev_b)
    assert safe_row_healed["gateway_sync"]["verified"] is True
    assert safe_row_healed["gateway_sync"]["pending_retry"] is False
    gw_b = env_b["gw"].lookup("persona-alpha")
    assert gw_b is not None
    assert gw_b["profile_revision"] == safe_rev_b
    assert "pricing_run_analytics" not in gw_b["tools"]["allow"]
    assert "market_data_get_snapshot" in gw_b["tools"]["allow"]
    assert set(gw_b.get("pantheon_tool_grants", {}).keys()) == {"market_data_get_snapshot"}

    # Subcase 2C: Wrapper-bypass transition_terminal_status on A while r3 active -> retry-pending converges.
    env_c, hdr_c, req_a3, _dec_a3, _rev_a3, req_b3, _dec_b3, rev_b3 = _grant_effective_ab("subcase_2c")
    req_owner_c = env_c["profile_owner"].requests
    type(req_owner_c).transition_terminal_status(
        req_owner_c,
        persona_id="persona-alpha",
        tenant_id="tenant-alpha",
        request_id=req_a3,
        status="rejected",
        actor_id="direct-bypass",
        reason="bypass_reject_a",
    )
    rp_c = env_c["persona_client"].post(
        "/api/personas/persona-alpha/tool-capability-requests/retry-pending",
        headers=hdr_c,
    )
    assert rp_c.status_code == 200, rp_c.text
    st_c = env_c["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    assert st_c["active_revision"] != rev_b3
    assert set(st_c["active_grants"].keys()) == {"market_data_get_snapshot"}
    assert env_c["profile_owner"].requests.get(
        persona_id="persona-alpha", tenant_id="tenant-alpha", request_id=req_b3
    )["status"] == "effective"
    gw_c = env_c["gw"].lookup("persona-alpha")
    assert gw_c is not None
    assert gw_c["profile_revision"] == st_c["active_revision"]
    assert "pricing_run_analytics" not in gw_c["tools"]["allow"]
    assert "market_data_get_snapshot" in gw_c["tools"]["allow"]
    assert set(gw_c.get("pantheon_tool_grants", {}).keys()) == {"market_data_get_snapshot"}
    snap_eff_c, snap_granted_c, snap_pins_c = _snapshot_tools(env_c)
    assert "pricing_run_analytics" not in snap_eff_c
    assert set(snap_granted_c) == {"market_data_get_snapshot"}
    assert "pricing_run_analytics" not in snap_pins_c


def test_p03_inherited_expiry_during_sync_rebuilds_safe_revision_and_supports_rollback_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #9114 round-5 regression (Finding 3): inherited A expiring during B sync rebuilds safe revision."""
    from services.persona.write_owner import CapabilitySnapshotNotFound

    def _snapshot_tools(env: dict[str, Any]) -> tuple[str | None, set[str], set[str], set[str]]:
        try:
            snap = env["cap_owner"].get_for_persona("persona-alpha", "daily_cycle").model_dump(mode="json")
        except CapabilitySnapshotNotFound:
            return None, set(), set(), set()
        meta = snap.get("metadata") if isinstance(snap.get("metadata"), dict) else {}
        return (
            snap.get("snapshot_id"),
            set(snap.get("effective_tools") or []),
            set((meta.get("granted_tools") or {}).keys()),
            set((meta.get("tool_pins") or {}).keys()),
        )

    def _create_approve_apply(
        env: dict[str, Any],
        admin_hdr: dict[str, str],
        tool_name: str,
        tool_ver: str,
        ttl_h: int,
        base_rev: str,
        tag: str,
    ) -> tuple[str, str, str]:
        body = _valid_tcr_body(
            gap_type="existing_tool_permission",
            requested_op=tool_name,
            snapshot_id="snap-base-1",
            data_classes=["market_daily"],
        )
        body["run_ref"] = f"ptr-inh-exp-{tag}"
        tcr = env["persona_client"].post(
            "/api/personas/persona-alpha/tool-capability-requests",
            headers={**admin_hdr, "Idempotency-Key": f"tcr-inh-exp-{tag}"},
            json=body,
        )
        assert tcr.status_code == 201, tcr.text
        tcr_doc = tcr.json()
        gs = _make_grant_scope(tcr_doc, tools=[tool_name], tool_version=tool_ver)
        gs["data_classes"] = ["market_daily"]
        assert _approve_in_governance(env, tcr_doc, grant_scope=gs, expires_delta_hours=ttl_h).status_code == 200
        ap = env["persona_client"].post(
            "/api/personas/persona-alpha/tool-profile/apply",
            headers={**admin_hdr, "Idempotency-Key": f"ap-inh-exp-{tag}"},
            json={
                "request_id": tcr_doc["request_id"],
                "decision_id": tcr_doc["governance_decision_id"],
                "expected_base_revision": base_rev,
            },
        )
        assert ap.status_code == 201, ap.text
        return tcr_doc["request_id"], tcr_doc["governance_decision_id"], ap.json()["revision_id"]

    # Subcase 3A: exact Codex Finding 3 sequence.
    dir_a = tmp_path / "subcase_3a"
    dir_a.mkdir(parents=True, exist_ok=True)
    env = _build_stack(dir_a, monkeypatch)
    admin_hdr = {"Authorization": f"Bearer {env['admin_token']}", "X-Tenant-Id": "tenant-alpha"}
    _req_a, dec_a, rev_a = _create_approve_apply(env, admin_hdr, "pricing_run_analytics", "1.0.0", 1, env["base_rev"], "3a-a")
    assert env["persona_client"].post(
        "/api/personas/persona-alpha/tool-profile/sync",
        headers=admin_hdr,
        json={"revision_id": rev_a, "decision_id": dec_a},
    ).status_code == 200
    req_b, dec_b, rev_b = _create_approve_apply(env, admin_hdr, "market_data_get_snapshot", "1.0.9", 24, rev_a, "3a-b")

    orig_syncer = env["profile_owner"]._gateway_syncer
    env["clock"]["now"] = env["t0"] + timedelta(seconds=3599)
    expired_flag = {"done": False}

    def _expire_a_after_b_write(persona_dict: dict[str, Any], **kw: Any) -> dict[str, Any]:
        receipt = orig_syncer(persona_dict, **kw)
        if not expired_flag["done"] and kw.get("expected_revision") == rev_b:
            expired_flag["done"] = True
            env["clock"]["now"] = env["t0"] + timedelta(seconds=3601)
        return receipt

    env["profile_owner"]._gateway_syncer = _expire_a_after_b_write
    try:
        sb = env["persona_client"].post(
            "/api/personas/persona-alpha/tool-profile/sync",
            headers=admin_hdr,
            json={"revision_id": rev_b, "decision_id": dec_b},
        )
    finally:
        env["profile_owner"]._gateway_syncer = orig_syncer

    assert expired_flag["done"] is True
    assert sb.status_code == 409, sb.text
    assert sb.json()["detail"]["reason"] == "inherited_grant_revoked_during_sync"
    assert sb.json()["detail"]["gateway_verified"] is True

    st_a = env["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    safe_rev = st_a["active_revision"]
    assert safe_rev not in {env["base_rev"], rev_a, rev_b}
    assert st_a["pending_revision"] is None
    assert st_a["active_grants"] == {}
    assert dec_a not in st_a["revoked_decisions"]
    assert dec_b not in st_a["revoked_decisions"]
    assert next(r for r in st_a["revisions"] if r["revision_id"] == rev_a)["state"] == "superseded"
    assert next(r for r in st_a["revisions"] if r["revision_id"] == rev_b)["state"] == "superseded"
    safe_row = next(r for r in st_a["revisions"] if r["revision_id"] == safe_rev)
    assert safe_row["gateway_sync"]["verified"] is True
    assert safe_row["gateway_sync"]["pending_retry"] is False
    gw_a = env["gw"].lookup("persona-alpha")
    assert gw_a is not None
    assert gw_a["profile_revision"] == safe_rev
    assert "pricing_run_analytics" not in gw_a["tools"]["allow"]
    assert "market_data_get_snapshot" not in gw_a["tools"]["allow"]
    assert gw_a.get("pantheon_tool_grants", {}) == {}
    _sid, eff, granted, pins = _snapshot_tools(env)
    assert "pricing_run_analytics" not in eff
    assert "market_data_get_snapshot" not in eff
    assert granted == set()
    assert "pricing_run_analytics" not in pins
    assert "market_data_get_snapshot" not in pins

    # Retry sync B -> 409 revision_not_activatable; Gateway & snapshot remain clean at safe_rev.
    sb_retry = env["persona_client"].post(
        "/api/personas/persona-alpha/tool-profile/sync",
        headers=admin_hdr,
        json={"revision_id": rev_b, "decision_id": dec_b},
    )
    assert sb_retry.status_code == 409, sb_retry.text
    assert sb_retry.json()["detail"]["reason"] == "revision_not_activatable"

    # Clean reapply of B onto safe_rev activates B alone.
    reap_b = env["persona_client"].post(
        "/api/personas/persona-alpha/tool-profile/apply",
        headers={**admin_hdr, "Idempotency-Key": "reap-3a-b"},
        json={"request_id": req_b, "decision_id": dec_b, "expected_base_revision": safe_rev},
    )
    assert reap_b.status_code == 201, reap_b.text
    rev_b2 = reap_b.json()["revision_id"]
    sy_b2 = env["persona_client"].post(
        "/api/personas/persona-alpha/tool-profile/sync",
        headers=admin_hdr,
        json={"revision_id": rev_b2, "decision_id": dec_b},
    )
    assert sy_b2.status_code == 200, sy_b2.text
    assert set(sy_b2.json()["active_grants"].keys()) == {"market_data_get_snapshot"}
    gw_a2 = env["gw"].lookup("persona-alpha")
    assert gw_a2 is not None
    assert gw_a2["profile_revision"] == rev_b2
    assert "pricing_run_analytics" not in gw_a2["tools"]["allow"]
    assert set(gw_a2.get("pantheon_tool_grants", {}).keys()) == {"market_data_get_snapshot"}

    # Subcase 3B: rollback Gateway sync fails once -> pending_retry=True; retry sync B heals Gateway.
    dir_b = tmp_path / "subcase_3b"
    dir_b.mkdir(parents=True, exist_ok=True)
    env_b = _build_stack(dir_b, monkeypatch)
    hdr_b = {"Authorization": f"Bearer {env_b['admin_token']}", "X-Tenant-Id": "tenant-alpha"}
    _req_a2, dec_a2, rev_a2 = _create_approve_apply(env_b, hdr_b, "pricing_run_analytics", "1.0.0", 1, env_b["base_rev"], "3b-a")
    assert env_b["persona_client"].post(
        "/api/personas/persona-alpha/tool-profile/sync",
        headers=hdr_b,
        json={"revision_id": rev_a2, "decision_id": dec_a2},
    ).status_code == 200
    _req_b2, dec_b2, rev_b2 = _create_approve_apply(env_b, hdr_b, "market_data_get_snapshot", "1.0.9", 24, rev_a2, "3b-b")
    orig_syncer_b = env_b["profile_owner"]._gateway_syncer
    env_b["clock"]["now"] = env_b["t0"] + timedelta(seconds=3599)
    calls_3b = {"n": 0}

    def _expire_then_fail_rb(persona_dict: dict[str, Any], **kw: Any) -> dict[str, Any]:
        calls_3b["n"] += 1
        if calls_3b["n"] == 1:
            receipt = orig_syncer_b(persona_dict, **kw)
            env_b["clock"]["now"] = env_b["t0"] + timedelta(seconds=3601)
            return receipt
        if calls_3b["n"] == 2:
            raise TimeoutError("gw down during safe rollback")
        return orig_syncer_b(persona_dict, **kw)

    env_b["profile_owner"]._gateway_syncer = _expire_then_fail_rb
    try:
        sb_fail = env_b["persona_client"].post(
            "/api/personas/persona-alpha/tool-profile/sync",
            headers=hdr_b,
            json={"revision_id": rev_b2, "decision_id": dec_b2},
        )
    finally:
        pass
    assert sb_fail.status_code == 409, sb_fail.text
    assert sb_fail.json()["detail"]["reason"] == "inherited_grant_revoked_during_sync"
    assert sb_fail.json()["detail"]["gateway_verified"] is False
    st_b_dirty = env_b["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    safe_rev_b = st_b_dirty["active_revision"]
    assert safe_rev_b not in {env_b["base_rev"], rev_a2, rev_b2}
    assert st_b_dirty["active_grants"] == {}
    safe_row_b_dirty = next(r for r in st_b_dirty["revisions"] if r["revision_id"] == safe_rev_b)
    assert safe_row_b_dirty["gateway_sync"]["verified"] is False
    assert safe_row_b_dirty["gateway_sync"]["pending_retry"] is True
    assert {"pricing_run_analytics", "market_data_get_snapshot"} <= set(
        safe_row_b_dirty["gateway_sync"]["must_exclude_tools"]
    )
    _sid_b, eff_b, granted_b, _pins_b = _snapshot_tools(env_b)
    assert "pricing_run_analytics" not in eff_b
    assert "market_data_get_snapshot" not in eff_b
    assert granted_b == set()

    sb_heal = env_b["persona_client"].post(
        "/api/personas/persona-alpha/tool-profile/sync",
        headers=hdr_b,
        json={"revision_id": rev_b2, "decision_id": dec_b2},
    )
    env_b["profile_owner"]._gateway_syncer = orig_syncer_b
    assert sb_heal.status_code == 409, sb_heal.text
    assert sb_heal.json()["detail"]["reason"] == "revision_not_activatable"
    st_b_healed = env_b["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    safe_row_b_healed = next(r for r in st_b_healed["revisions"] if r["revision_id"] == safe_rev_b)
    assert safe_row_b_healed["gateway_sync"]["verified"] is True
    assert safe_row_b_healed["gateway_sync"]["pending_retry"] is False
    gw_b_healed = env_b["gw"].lookup("persona-alpha")
    assert gw_b_healed is not None
    assert gw_b_healed["profile_revision"] == safe_rev_b
    assert "pricing_run_analytics" not in gw_b_healed["tools"]["allow"]
    assert "market_data_get_snapshot" not in gw_b_healed["tools"]["allow"]
    assert gw_b_healed.get("pantheon_tool_grants", {}) == {}

    # Subcase 3C: valid surviving grant C is preserved when expired A forces safe revision rebuild.
    dir_c = tmp_path / "subcase_3c"
    dir_c.mkdir(parents=True, exist_ok=True)
    env_c = _build_stack(dir_c, monkeypatch)
    hdr_c = {"Authorization": f"Bearer {env_c['admin_token']}", "X-Tenant-Id": "tenant-alpha"}
    _req_a3, dec_a3, rev_a3 = _create_approve_apply(env_c, hdr_c, "pricing_run_analytics", "1.0.0", 1, env_c["base_rev"], "3c-a")
    assert env_c["persona_client"].post(
        "/api/personas/persona-alpha/tool-profile/sync",
        headers=hdr_c,
        json={"revision_id": rev_a3, "decision_id": dec_a3},
    ).status_code == 200
    _req_c3, dec_c3, rev_c3 = _create_approve_apply(env_c, hdr_c, "research_run_backtest", "1.0.0", 24, rev_a3, "3c-c")
    assert env_c["persona_client"].post(
        "/api/personas/persona-alpha/tool-profile/sync",
        headers=hdr_c,
        json={"revision_id": rev_c3, "decision_id": dec_c3},
    ).status_code == 200
    _req_b3, dec_b3, rev_b3 = _create_approve_apply(env_c, hdr_c, "market_data_get_snapshot", "1.0.9", 24, rev_c3, "3c-b")

    orig_syncer_c = env_c["profile_owner"]._gateway_syncer
    env_c["clock"]["now"] = env_c["t0"] + timedelta(seconds=3599)

    def _expire_a_keep_c(persona_dict: dict[str, Any], **kw: Any) -> dict[str, Any]:
        receipt = orig_syncer_c(persona_dict, **kw)
        if kw.get("expected_revision") == rev_b3:
            env_c["clock"]["now"] = env_c["t0"] + timedelta(seconds=3601)
        return receipt

    env_c["profile_owner"]._gateway_syncer = _expire_a_keep_c
    try:
        sc_exp = env_c["persona_client"].post(
            "/api/personas/persona-alpha/tool-profile/sync",
            headers=hdr_c,
            json={"revision_id": rev_b3, "decision_id": dec_b3},
        )
    finally:
        env_c["profile_owner"]._gateway_syncer = orig_syncer_c

    assert sc_exp.status_code == 409, sc_exp.text
    assert sc_exp.json()["detail"]["reason"] == "inherited_grant_revoked_during_sync"
    assert sc_exp.json()["detail"]["gateway_verified"] is True
    st_c = env_c["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    assert set(st_c["active_grants"].keys()) == {"research_run_backtest"}
    gw_c = env_c["gw"].lookup("persona-alpha")
    assert gw_c is not None
    assert gw_c["profile_revision"] == st_c["active_revision"]
    assert "research_run_backtest" in gw_c["tools"]["allow"]
    assert "pricing_run_analytics" not in gw_c["tools"]["allow"]
    assert "market_data_get_snapshot" not in gw_c["tools"]["allow"]
    assert set(gw_c.get("pantheon_tool_grants", {}).keys()) == {"research_run_backtest"}
    _sid_c, eff_c, granted_c, pins_c = _snapshot_tools(env_c)
    assert "research_run_backtest" in eff_c
    assert "pricing_run_analytics" not in eff_c
    assert "market_data_get_snapshot" not in eff_c
    assert set(granted_c) == {"research_run_backtest"}
    assert "research_run_backtest" in pins_c
    assert "pricing_run_analytics" not in pins_c
    assert "market_data_get_snapshot" not in pins_c


def test_p03_mark_revoked_snapshot_timeout_and_rollback_mid_sync_revoke(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #9114 round-8: atomic pending_retry/snapshot_pending on snapshot outage and rollback live re-check."""
    def _create_approve_apply(
        env: dict[str, Any],
        admin_hdr: dict[str, str],
        tool_name: str,
        tool_ver: str,
        ttl_h: int,
        base_rev: str,
        tag: str,
    ) -> tuple[str, str, str]:
        body = _valid_tcr_body(
            gap_type="existing_tool_permission",
            requested_op=tool_name,
            snapshot_id="snap-base-1",
            data_classes=["market_daily"],
        )
        body["run_ref"] = f"ptr-r8p-{tag}"
        tcr = env["persona_client"].post(
            "/api/personas/persona-alpha/tool-capability-requests",
            headers={**admin_hdr, "Idempotency-Key": f"tcr-r8p-{tag}"},
            json=body,
        )
        assert tcr.status_code == 201, tcr.text
        tcr_doc = tcr.json()
        gs = _make_grant_scope(tcr_doc, tools=[tool_name], tool_version=tool_ver)
        gs["data_classes"] = ["market_daily"]
        assert _approve_in_governance(env, tcr_doc, grant_scope=gs, expires_delta_hours=ttl_h).status_code == 200
        ap = env["persona_client"].post(
            "/api/personas/persona-alpha/tool-profile/apply",
            headers={**admin_hdr, "Idempotency-Key": f"ap-r8p-{tag}"},
            json={
                "request_id": tcr_doc["request_id"],
                "decision_id": tcr_doc["governance_decision_id"],
                "expected_base_revision": base_rev,
            },
        )
        assert ap.status_code == 201, ap.text
        return tcr_doc["request_id"], tcr_doc["governance_decision_id"], ap.json()["revision_id"]

    # Case 1: _mark_decision_revoked_local survives capabilities.upsert TimeoutError and repairs snapshot/GW/P1.
    dir_1 = tmp_path / "snap_timeout"
    dir_1.mkdir(parents=True, exist_ok=True)
    env_1 = _build_stack(dir_1, monkeypatch)
    hdr_1 = {"Authorization": f"Bearer {env_1['admin_token']}", "X-Tenant-Id": "tenant-alpha"}
    _req_a1, dec_a1, rev_a1 = _create_approve_apply(
        env_1, hdr_1, "market_data_get_snapshot", "1.0.9", 24, env_1["base_rev"], "r8p-a1"
    )
    assert env_1["persona_client"].post(
        "/api/personas/persona-alpha/tool-profile/sync",
        headers=hdr_1,
        json={"revision_id": rev_a1, "decision_id": dec_a1},
    ).status_code == 200
    req_b1, dec_b1, rev_b1 = _create_approve_apply(
        env_1, hdr_1, "pricing_run_analytics", "1.0.0", 24, rev_a1, "r8p-b1"
    )
    assert env_1["persona_client"].post(
        "/api/personas/persona-alpha/tool-profile/sync",
        headers=hdr_1,
        json={"revision_id": rev_b1, "decision_id": dec_b1},
    ).status_code == 200

    assert env_1["gov_client"].post(
        f"/api/governance/approvals/{dec_b1}/revoke",
        json={"expected_version": 2, "actor_role": "risk_owner", "actor_id": "gov-reviewer-1"},
        headers={"Authorization": f"Bearer {env_1['reviewer_token']}", "Idempotency-Key": "r8p-rev-b1"},
    ).status_code == 200

    orig_upsert = env_1["cap_owner"].upsert
    fail_once = {"flag": True}

    def _flaky_upsert(*args: Any, **kwargs: Any) -> Any:
        if fail_once["flag"]:
            fail_once["flag"] = False
            raise TimeoutError("cap_upsert_timeout")
        return orig_upsert(*args, **kwargs)

    env_1["cap_owner"].upsert = _flaky_upsert
    res_1 = env_1["profile_owner"].reconcile_pending_active_gateway_sync(
        persona_id="persona-alpha",
        tenant_id="tenant-alpha",
        actor_id="system:test",
        force=True,
    )
    env_1["cap_owner"].upsert = orig_upsert
    assert res_1["snapshot_sync_status"] == "pending_retry"
    assert res_1["gateway_sync_status"] == "deferred_owner_already_revoked"
    st_1 = env_1["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    r4_id = st_1["active_revision"]
    r4_row = next(r for r in st_1["revisions"] if r["revision_id"] == r4_id)
    assert r4_row["snapshot_id"] is None
    assert r4_row["gateway_sync"]["pending_retry"] is True
    assert r4_row["gateway_sync"]["snapshot_pending"] is True

    # Repair without force=True succeeds solely via _active_revision_needs_sync_repair.
    res_2 = env_1["profile_owner"].reconcile_pending_active_gateway_sync(
        persona_id="persona-alpha",
        tenant_id="tenant-alpha",
        actor_id="system:test",
    )
    assert res_2["snapshot_sync_status"] == "synced"
    assert res_2["gateway_sync_status"] == "synced"
    st_1_healed = env_1["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    r4_healed = next(r for r in st_1_healed["revisions"] if r["revision_id"] == r4_id)
    assert r4_healed["snapshot_id"] is not None
    assert r4_healed["gateway_sync"]["verified"] is True
    assert r4_healed["gateway_sync"]["pending_retry"] is False
    assert r4_healed["gateway_sync"]["snapshot_pending"] is False
    assert env_1["profile_owner"].requests.get(
        persona_id="persona-alpha", tenant_id="tenant-alpha", request_id=req_b1
    )["status"] == "revoked"
    gw_1 = env_1["gw"].lookup("persona-alpha")
    assert gw_1 is not None and gw_1["profile_revision"] == r4_id
    assert "pricing_run_analytics" not in gw_1["tools"]["allow"]
    assert set(gw_1.get("pantheon_tool_grants", {}).keys()) == {"market_data_get_snapshot"}

    # Case 2: rollback_to_safe_revision re-checks live Governance after capabilities.upsert.
    dir_2 = tmp_path / "rb_mid_revoke"
    dir_2.mkdir(parents=True, exist_ok=True)
    env_2 = _build_stack(dir_2, monkeypatch)
    hdr_2 = {"Authorization": f"Bearer {env_2['admin_token']}", "X-Tenant-Id": "tenant-alpha"}
    req_a2, dec_a2, rev_a2 = _create_approve_apply(
        env_2, hdr_2, "market_data_get_snapshot", "1.0.9", 24, env_2["base_rev"], "r8p-a2"
    )
    assert env_2["persona_client"].post(
        "/api/personas/persona-alpha/tool-profile/sync",
        headers=hdr_2,
        json={"revision_id": rev_a2, "decision_id": dec_a2},
    ).status_code == 200
    _req_b2, dec_b2, rev_b2 = _create_approve_apply(
        env_2, hdr_2, "pricing_run_analytics", "1.0.0", 24, rev_a2, "r8p-b2"
    )
    assert env_2["persona_client"].post(
        "/api/personas/persona-alpha/tool-profile/sync",
        headers=hdr_2,
        json={"revision_id": rev_b2, "decision_id": dec_b2},
    ).status_code == 200

    orig_upsert_2 = env_2["cap_owner"].upsert
    did_rev = {"flag": False}

    def _upsert_then_revoke(*args: Any, **kwargs: Any) -> Any:
        out = orig_upsert_2(*args, **kwargs)
        if not did_rev["flag"]:
            did_rev["flag"] = True
            assert env_2["gov_client"].post(
                f"/api/governance/approvals/{dec_a2}/revoke",
                json={"expected_version": 2, "actor_role": "risk_owner", "actor_id": "gov-reviewer-1"},
                headers={"Authorization": f"Bearer {env_2['reviewer_token']}", "Idempotency-Key": "r8p-rev-a2"},
            ).status_code == 200
        return out

    env_2["cap_owner"].upsert = _upsert_then_revoke
    rb_res = env_2["profile_owner"].rollback_to_safe_revision(
        persona_id="persona-alpha",
        tenant_id="tenant-alpha",
        target_revision_id=rev_a2,
        reason="r8p_rollback",
        actor_id="persona-admin-1",
    )
    env_2["cap_owner"].upsert = orig_upsert_2
    assert "market_data_get_snapshot" not in rb_res["allowed_tools"]
    assert "pricing_run_analytics" not in rb_res["allowed_tools"]
    assert rb_res["gateway_sync_status"] == "synced"
    assert dec_a2 in rb_res["revoked_decisions"]
    gw_2 = env_2["gw"].lookup("persona-alpha")
    assert gw_2 is not None and gw_2["profile_revision"] == rb_res["active_revision"]
    assert "market_data_get_snapshot" not in gw_2["tools"]["allow"]
    assert gw_2.get("pantheon_tool_grants", {}) == {}
    snap_2 = env_2["cap_owner"].get_for_persona("persona-alpha", "daily_cycle").model_dump(mode="json")
    snap_2_meta = snap_2.get("metadata") if isinstance(snap_2.get("metadata"), dict) else {}
    eff_2 = set(snap_2.get("effective_tools") or [])
    granted_2 = set((snap_2_meta.get("granted_tools") or {}).keys())
    pins_2 = set((snap_2_meta.get("tool_pins") or {}).keys())
    assert "market_data_get_snapshot" not in eff_2
    assert granted_2 == set()
    assert "market_data_get_snapshot" not in pins_2
    assert env_2["profile_owner"].requests.get(
        persona_id="persona-alpha", tenant_id="tenant-alpha", request_id=req_a2
    )["status"] == "revoked"


def test_p03_stale_writer_snapshot_and_gateway_cas_failure_repair(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Direct unit/integration checks for snapshot drift detection, stale CAS failure repair, and active pending_retry."""
    from datetime import timedelta, timezone

    def _create_approve_apply(
        env_i: dict[str, Any],
        admin_hdr: dict[str, str],
        tool_name: str,
        tool_ver: str,
        ttl_h: int,
        base_rev: str,
        tag: str,
    ) -> tuple[str, str, str]:
        body = _valid_tcr_body(
            gap_type="existing_tool_permission",
            requested_op=tool_name,
            snapshot_id="snap-base-1",
            data_classes=["market_daily"],
        )
        body["run_ref"] = f"ptr-r9p-{tag}"
        tcr = env_i["persona_client"].post(
            "/api/personas/persona-alpha/tool-capability-requests",
            headers={**admin_hdr, "Idempotency-Key": f"tcr-r9p-{tag}"},
            json=body,
        )
        assert tcr.status_code == 201, tcr.text
        tcr_doc = tcr.json()
        gs = _make_grant_scope(tcr_doc, tools=[tool_name], tool_version=tool_ver)
        gs["data_classes"] = ["market_daily"]
        assert _approve_in_governance(env_i, tcr_doc, grant_scope=gs, expires_delta_hours=ttl_h).status_code == 200
        ap = env_i["persona_client"].post(
            "/api/personas/persona-alpha/tool-profile/apply",
            headers={**admin_hdr, "Idempotency-Key": f"ap-r9p-{tag}"},
            json={
                "request_id": tcr_doc["request_id"],
                "decision_id": tcr_doc["governance_decision_id"],
                "expected_base_revision": base_rev,
            },
        )
        assert ap.status_code == 201, ap.text
        return tcr_doc["request_id"], tcr_doc["governance_decision_id"], ap.json()["revision_id"]

    env = _build_stack(tmp_path, monkeypatch)
    hdr = {"Authorization": f"Bearer {env['admin_token']}", "X-Tenant-Id": "tenant-alpha"}
    po = env["profile_owner"]
    req_a, dec_a, rev_a = _create_approve_apply(
        env, hdr, "market_data_get_snapshot", "1.0.9", 24, env["base_rev"], "r9p-a"
    )
    assert env["persona_client"].post(
        "/api/personas/persona-alpha/tool-profile/sync",
        headers=hdr,
        json={"revision_id": rev_a, "decision_id": dec_a},
    ).status_code == 200
    req_b, dec_b, rev_b = _create_approve_apply(
        env, hdr, "pricing_run_analytics", "1.0.0", 24, rev_a, "r9p-b"
    )
    assert env["persona_client"].post(
        "/api/personas/persona-alpha/tool-profile/sync",
        headers=hdr,
        json={"revision_id": rev_b, "decision_id": dec_b},
    ).status_code == 200

    # Revoke B -> r4 (keeps A), then revoke A -> r5 (empty grants).
    assert env["gov_client"].post(
        f"/api/governance/approvals/{dec_b}/revoke",
        json={"expected_version": 2, "actor_role": "risk_owner", "actor_id": "gov-reviewer-1"},
        headers={"Authorization": f"Bearer {env['reviewer_token']}", "Idempotency-Key": "r9p-rev-b"},
    ).status_code == 200
    po.reconcile_pending_active_gateway_sync(
        persona_id="persona-alpha", tenant_id="tenant-alpha", actor_id="system:test", force=True
    )
    st_r4 = po.get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    r4_id = st_r4["active_revision"]
    r4_row = next(r for r in st_r4["revisions"] if r["revision_id"] == r4_id)
    assert set(st_r4["active_grants"].keys()) == {"market_data_get_snapshot"}

    assert env["gov_client"].post(
        f"/api/governance/approvals/{dec_a}/revoke",
        json={"expected_version": 2, "actor_role": "risk_owner", "actor_id": "gov-reviewer-1"},
        headers={"Authorization": f"Bearer {env['reviewer_token']}", "Idempotency-Key": "r9p-rev-a"},
    ).status_code == 200
    po.reconcile_pending_active_gateway_sync(
        persona_id="persona-alpha", tenant_id="tenant-alpha", actor_id="system:test", force=True
    )
    st_r5 = po.get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    r5_id = st_r5["active_revision"]
    assert r5_id != r4_id and st_r5["active_grants"] == {}
    r5_row = next(r for r in st_r5["revisions"] if r["revision_id"] == r5_id)
    assert po._capability_snapshot_matches_revision(persona_id="persona-alpha", revision=r5_row) is True

    # Simulate out-of-band snapshot drift: newer timestamped snapshot claiming stale r4 with A still enabled.
    r5_snap = env["cap_owner"].get_for_persona("persona-alpha", "daily_cycle")
    poison_ts = (
        datetime.fromisoformat(r5_snap.generated_at.replace("Z", "+00:00")) + timedelta(seconds=5)
    ).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    env["cap_owner"].upsert(
        UpsertCapabilitySnapshotRequest(
            actor_id="stale-writer",
            snapshot_id=f"snap-persona-alpha-poison-{r4_id}",
            persona_id="persona-alpha",
            capabilities=["research_note"],
            effective_tools=list(r4_row["allowed_tools"]),
            effective_workflows=["persona_daily_cycle"],
            generated_at=poison_ts,
            source_refs=[f"tool_profile_revision:{r4_id}"],
            metadata={
                "tenant_id": "tenant-alpha",
                "scope": "daily_cycle",
                "profile_revision": r4_id,
                "granted_tools": dict(r4_row["active_grants"]),
                "tool_pins": {"market_data_get_snapshot": {"tool_version": "1.0.9"}},
            },
        )
    )
    assert po._capability_snapshot_matches_revision(persona_id="persona-alpha", revision=r5_row) is False
    assert po._active_revision_needs_sync_repair(
        persona_id="persona-alpha", tenant_id="tenant-alpha", state=st_r5, revision=r5_row
    ) is True

    # reconcile_pending_active_gateway_sync heals without force=True.
    heal_res = po.reconcile_pending_active_gateway_sync(
        persona_id="persona-alpha", tenant_id="tenant-alpha", actor_id="system:test"
    )
    assert heal_res["gateway_sync_status"] == "synced"
    healed_snap = env["cap_owner"].get_for_persona("persona-alpha", "daily_cycle").model_dump(mode="json")
    assert healed_snap["metadata"]["profile_revision"] == r5_id
    assert "market_data_get_snapshot" not in healed_snap["effective_tools"]
    assert healed_snap["metadata"]["granted_tools"] == {}

    # _mark_current_active_pending_retry_cas durably marks live active revision pending_retry with excluded tools.
    assert po._mark_current_active_pending_retry_cas(
        persona_id="persona-alpha",
        actor_id="system:test",
        last_error="simulated_cas_exhausted",
        snapshot_pending=True,
        extra_exclude_tools=["market_data_get_snapshot"],
    ) is True
    st_marked = po.get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    r5_marked = next(r for r in st_marked["revisions"] if r["revision_id"] == r5_id)
    assert r5_marked["gateway_sync"]["verified"] is False
    assert r5_marked["gateway_sync"]["pending_retry"] is True
    assert r5_marked["gateway_sync"]["snapshot_pending"] is True
    assert "market_data_get_snapshot" in r5_marked["gateway_sync"]["must_exclude_tools"]
    assert env["profile_owner"].requests.get(
        persona_id="persona-alpha", tenant_id="tenant-alpha", request_id=req_a
    )["status"] == "revoked"
    assert env["profile_owner"].requests.get(
        persona_id="persona-alpha", tenant_id="tenant-alpha", request_id=req_b
    )["status"] == "revoked"

    # Re-heal back to clean verified state.
    heal_2 = po.reconcile_pending_active_gateway_sync(
        persona_id="persona-alpha", tenant_id="tenant-alpha", actor_id="system:test"
    )
    assert heal_2["gateway_sync_status"] == "synced"
    st_final = po.get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    r5_final = next(r for r in st_final["revisions"] if r["revision_id"] == r5_id)
    assert r5_final["gateway_sync"]["verified"] is True
    assert r5_final["gateway_sync"]["pending_retry"] is False
    assert r5_final["gateway_sync"]["snapshot_pending"] is False


def test_p03_round10_rollback_seals_superseded_and_blocks_previously_effective_reapply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #9114 round-10 AC2 regression:
    1. Rolling back A+B -> r1 and then attempting rollback -> r2 (freeze=True) never resurrects A.
    2. apply_approved_decision rejects previously-effective superseded decisions with 409
       decision_already_consumed even if absent from revoked_decisions, while never-effective
       superseded decisions still cleanly re-apply with 201.
    """
    def _create_approve_apply(
        env_i: dict[str, Any],
        admin_hdr: dict[str, str],
        tool_name: str,
        tool_ver: str,
        base_rev: str,
        tag: str,
    ) -> tuple[str, str, str]:
        body = _valid_tcr_body(
            gap_type="existing_tool_permission",
            requested_op=tool_name,
            snapshot_id="snap-base-1",
            data_classes=["market_daily"],
        )
        body["run_ref"] = f"ptr-r10p-{tag}"
        tcr = env_i["persona_client"].post(
            "/api/personas/persona-alpha/tool-capability-requests",
            headers={**admin_hdr, "Idempotency-Key": f"tcr-r10p-{tag}"},
            json=body,
        )
        assert tcr.status_code == 201, tcr.text
        tcr_doc = tcr.json()
        gs = _make_grant_scope(tcr_doc, tools=[tool_name], tool_version=tool_ver)
        gs["data_classes"] = ["market_daily"]
        assert _approve_in_governance(env_i, tcr_doc, grant_scope=gs, expires_delta_hours=24).status_code == 200
        ap = env_i["persona_client"].post(
            "/api/personas/persona-alpha/tool-profile/apply",
            headers={**admin_hdr, "Idempotency-Key": f"ap-r10p-{tag}"},
            json={
                "request_id": tcr_doc["request_id"],
                "decision_id": tcr_doc["governance_decision_id"],
                "expected_base_revision": base_rev,
            },
        )
        assert ap.status_code == 201, ap.text
        return tcr_doc["request_id"], tcr_doc["governance_decision_id"], ap.json()["revision_id"]

    # Part 1: A, B effective -> rollback(r1, freeze=True) -> rollback(r2, freeze=True) stays empty on all 3 planes.
    env1 = _build_stack(tmp_path / "rb_double", monkeypatch)
    hdr1 = {"Authorization": f"Bearer {env1['admin_token']}", "X-Tenant-Id": "tenant-alpha"}
    po1 = env1["profile_owner"]
    _, dec_a, rev_a = _create_approve_apply(env1, hdr1, "market_data_get_snapshot", "1.0.9", env1["base_rev"], "1a")
    assert env1["persona_client"].post(
        "/api/personas/persona-alpha/tool-profile/sync",
        headers=hdr1,
        json={"revision_id": rev_a, "decision_id": dec_a},
    ).status_code == 200
    _, dec_b, rev_b = _create_approve_apply(env1, hdr1, "pricing_run_analytics", "1.0.0", rev_a, "1b")
    assert env1["persona_client"].post(
        "/api/personas/persona-alpha/tool-profile/sync",
        headers=hdr1,
        json={"revision_id": rev_b, "decision_id": dec_b},
    ).status_code == 200

    rb1 = env1["persona_client"].post(
        "/api/personas/persona-alpha/tool-profile/rollback",
        headers=hdr1,
        json={"target_revision_id": env1["base_rev"], "reason": "r10p_rb_r1", "freeze_new_grants": True},
    )
    assert rb1.status_code == 200, rb1.text
    assert dec_a in rb1.json()["revoked_decisions"]
    assert dec_b in rb1.json()["revoked_decisions"]
    rb2 = env1["persona_client"].post(
        "/api/personas/persona-alpha/tool-profile/rollback",
        headers=hdr1,
        json={"target_revision_id": rev_a, "reason": "r10p_rb_r2", "freeze_new_grants": True},
    )
    assert rb2.status_code == 200, rb2.text
    st1 = po1.get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    assert st1["active_grants"] == {}
    gw_rb = env1["gw"].lookup("persona-alpha")
    assert "market_data_get_snapshot" not in set((gw_rb.get("tools") or {}).get("allow") or [])
    assert set((gw_rb.get("pantheon_tool_grants") or {}).keys()) == set()
    snap1 = env1["cap_owner"].get_for_persona("persona-alpha", "daily_cycle").model_dump(mode="json")
    assert "market_data_get_snapshot" not in set(snap1.get("effective_tools") or [])
    assert set(((snap1.get("metadata") or {}).get("granted_tools") or {}).keys()) == set()

    # Part 2: Defense-in-depth at apply_approved_decision (consumed effective superseded vs never-effective superseded).
    env2 = _build_stack(tmp_path / "def_in_depth", monkeypatch)
    hdr2 = {"Authorization": f"Bearer {env2['admin_token']}", "X-Tenant-Id": "tenant-alpha"}
    req_2a, dec_2a, rev_2a = _create_approve_apply(
        env2, hdr2, "market_data_get_snapshot", "1.0.9", env2["base_rev"], "2a"
    )
    assert env2["persona_client"].post(
        "/api/personas/persona-alpha/tool-profile/sync",
        headers=hdr2,
        json={"revision_id": rev_2a, "decision_id": dec_2a},
    ).status_code == 200
    req_2b, dec_2b, rev_2b = _create_approve_apply(env2, hdr2, "pricing_run_analytics", "1.0.0", rev_2a, "2b")
    assert env2["persona_client"].post(
        "/api/personas/persona-alpha/tool-profile/sync",
        headers=hdr2,
        json={"revision_id": rev_2b, "decision_id": dec_2b},
    ).status_code == 200

    # Simulate stale state where rev_2a is superseded (with effective_at set) and dec_2a is absent from revoked_decisions.
    def _strip_revoked_a(cur: Any) -> dict[str, Any]:
        st_cur = copy.deepcopy(cur.metadata["tool_profile_state"])
        st_cur.setdefault("revoked_decisions", {}).pop(dec_2a, None)
        return {"tool_profile_state": st_cur}

    ok_s, _ = env2["persona_owner"].try_metadata_cas(
        "persona-alpha", guard=lambda _c: True, metadata_updates=_strip_revoked_a, actor_id="test:setup"
    )
    assert ok_s is True
    reapply_consumed = env2["persona_client"].post(
        "/api/personas/persona-alpha/tool-profile/apply",
        headers={**hdr2, "Idempotency-Key": "ap-r10p-2a-retry"},
        json={"request_id": req_2a, "decision_id": dec_2a, "expected_base_revision": rev_2b},
    )
    assert reapply_consumed.status_code == 409, reapply_consumed.text
    assert reapply_consumed.json()["detail"]["reason"] == "decision_already_consumed"

    # Also verify applied_decisions entry pointing to effective+superseded fails closed with decision_already_consumed.
    def _repoint_applied_a(cur: Any) -> dict[str, Any]:
        st_cur = copy.deepcopy(cur.metadata["tool_profile_state"])
        st_cur.setdefault("applied_decisions", {})[dec_2a] = rev_2a
        return {"tool_profile_state": st_cur}

    ok_rp, _ = env2["persona_owner"].try_metadata_cas(
        "persona-alpha", guard=lambda _c: True, metadata_updates=_repoint_applied_a, actor_id="test:setup"
    )
    assert ok_rp is True
    reapply_consumed_map = env2["persona_client"].post(
        "/api/personas/persona-alpha/tool-profile/apply",
        headers={**hdr2, "Idempotency-Key": "ap-r10p-2a-retry-map"},
        json={"request_id": req_2a, "decision_id": dec_2a, "expected_base_revision": rev_2b},
    )
    assert reapply_consumed_map.status_code == 409, reapply_consumed_map.text
    assert reapply_consumed_map.json()["detail"]["reason"] == "decision_already_consumed"

    # Never-effective superseded pending decision C still cleanly re-applies with 201!
    req_2c, dec_2c, rev_2c = _create_approve_apply(env2, hdr2, "research_run_backtest", "1.0.0", rev_2b, "2c")
    env2["profile_owner"]._invalidate_tainted_pending_revision(
        persona_id="persona-alpha",
        revision_id=rev_2c,
        decision_id=dec_2c,
        reason="test_never_effective_supersede",
        actor_id="test:setup",
    )
    reapply_fresh = env2["persona_client"].post(
        "/api/personas/persona-alpha/tool-profile/apply",
        headers={**hdr2, "Idempotency-Key": "ap-r10p-2c-retry"},
        json={"request_id": req_2c, "decision_id": dec_2c, "expected_base_revision": rev_2b},
    )
    assert reapply_fresh.status_code == 201, reapply_fresh.text
    assert reapply_fresh.json()["idempotent_replay"] is False


def test_p03_round14_sync_lost_response_recovery_and_offline_pending_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #9114 round-14: direct /sync lost-response rollback, offline expiry cleanup, and orphan pending sweep."""
    from services.governance.approval_authority import ApprovalUnavailable

    def _apply_pending(env_i: dict[str, Any], hdr_i: dict[str, str], tag: str) -> tuple[str, str, str]:
        body = _valid_tcr_body(
            gap_type="existing_tool_permission",
            requested_op="pricing_run_analytics",
            snapshot_id="snap-base-1",
            data_classes=["market_daily"],
        )
        body["run_ref"] = f"ptr-r14p-{tag}"
        tcr = env_i["persona_client"].post(
            "/api/personas/persona-alpha/tool-capability-requests",
            headers={**hdr_i, "Idempotency-Key": f"tcr-r14p-{tag}"},
            json=body,
        )
        assert tcr.status_code == 201, tcr.text
        tcr_doc = tcr.json()
        gs = _make_grant_scope(tcr_doc, tools=["pricing_run_analytics"], tool_version="1.0.0")
        gs["data_classes"] = ["market_daily"]
        assert _approve_in_governance(env_i, tcr_doc, grant_scope=gs, expires_delta_hours=24).status_code == 200
        ap = env_i["persona_client"].post(
            "/api/personas/persona-alpha/tool-profile/apply",
            headers={**hdr_i, "Idempotency-Key": f"ap-r14p-{tag}"},
            json={
                "request_id": tcr_doc["request_id"],
                "decision_id": tcr_doc["governance_decision_id"],
                "expected_base_revision": env_i["base_rev"],
            },
        )
        assert ap.status_code == 201, ap.text
        return tcr_doc["request_id"], tcr_doc["governance_decision_id"], ap.json()["revision_id"]

    # Case 1: Direct /sync writes r2 then raises TimeoutError -> immediate rollback to r1, retry activates same r2.
    env1 = _build_stack(tmp_path / "r14_sync_lost", monkeypatch)
    hdr1 = {"Authorization": f"Bearer {env1['admin_token']}", "X-Tenant-Id": "tenant-alpha"}
    req_1, dec_1, rev_1 = _apply_pending(env1, hdr1, "c1")
    orig_sync_1 = env1["profile_owner"]._gateway_syncer
    calls_1 = {"n": 0}

    def _write_then_timeout_1(persona_dict: dict[str, Any], **kw: Any) -> dict[str, Any]:
        calls_1["n"] += 1
        if calls_1["n"] == 1:
            orig_sync_1(persona_dict, **kw)
            dirty = env1["gw"].lookup("persona-alpha")
            assert dirty is not None and dirty["profile_revision"] == rev_1
            assert "pricing_run_analytics" in dirty["tools"]["allow"]
            raise TimeoutError("lost_response_after_r2_write")
        return orig_sync_1(persona_dict, **kw)

    env1["profile_owner"]._gateway_syncer = _write_then_timeout_1
    s1_fail = env1["persona_client"].post(
        "/api/personas/persona-alpha/tool-profile/sync",
        headers=hdr1,
        json={"revision_id": rev_1, "decision_id": dec_1},
    )
    assert s1_fail.status_code == 503
    assert s1_fail.json()["detail"]["reason"] == "gateway_sync_unavailable"
    assert s1_fail.json()["detail"]["gateway_rollback_status"] == "synced"
    gw_1_mid = env1["gw"].lookup("persona-alpha")
    assert gw_1_mid is not None and gw_1_mid["profile_revision"] == env1["base_rev"]
    assert "pricing_run_analytics" not in gw_1_mid["tools"]["allow"]
    assert "pricing_run_analytics" not in gw_1_mid.get("pantheon_tool_grants", {})
    st_1_mid = env1["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    assert st_1_mid["active_revision"] == env1["base_rev"]
    assert st_1_mid["pending_revision"] == rev_1

    env1["profile_owner"]._gateway_syncer = orig_sync_1
    s1_ok = env1["persona_client"].post(
        "/api/personas/persona-alpha/tool-profile/sync",
        headers=hdr1,
        json={"revision_id": rev_1, "decision_id": dec_1},
    )
    assert s1_ok.status_code == 200 and s1_ok.json()["effective"] is True
    assert s1_ok.json()["active_revision"] == rev_1
    assert req_1

    # Case 2: Direct /sync at +25h with Governance offline -> 409 approval_expired, cleanup failure retryable.
    env2 = _build_stack(tmp_path / "r14_sync_offline_exp", monkeypatch)
    hdr2 = {"Authorization": f"Bearer {env2['admin_token']}", "X-Tenant-Id": "tenant-alpha"}
    req_2, dec_2, rev_2 = _apply_pending(env2, hdr2, "c2")
    orig_sync_2 = env2["profile_owner"]._gateway_syncer
    calls_2 = {"n": 0}

    def _write_then_down_2(persona_dict: dict[str, Any], **kw: Any) -> dict[str, Any]:
        calls_2["n"] += 1
        if calls_2["n"] == 1:
            orig_sync_2(persona_dict, **kw)
            raise TimeoutError("lost_response_r2")
        raise TimeoutError("gateway_down_during_rollback")

    env2["profile_owner"]._gateway_syncer = _write_then_down_2
    assert env2["persona_client"].post(
        "/api/personas/persona-alpha/tool-profile/sync",
        headers=hdr2,
        json={"revision_id": rev_2, "decision_id": dec_2},
    ).status_code == 503

    def _gov_offline(_dec_id: str) -> Any:
        raise ApprovalUnavailable("gov_offline_r14")

    env2["clock"]["now"] = env2["t0"] + timedelta(hours=25)
    env2["profile_owner"]._governance_reader = _gov_offline
    s2_exp = env2["persona_client"].post(
        "/api/personas/persona-alpha/tool-profile/sync",
        headers=hdr2,
        json={"revision_id": rev_2, "decision_id": dec_2},
    )
    assert s2_exp.status_code == 409, s2_exp.text
    assert s2_exp.json()["detail"]["reason"] == "approval_expired"
    assert s2_exp.json()["detail"]["gateway_verified"] is False
    st_2_dirty = env2["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    assert st_2_dirty["pending_revision"] is None
    assert next(r for r in st_2_dirty["revisions"] if r["revision_id"] == rev_2)["state"] == "revoked"
    r1_2_dirty = next(r for r in st_2_dirty["revisions"] if r["revision_id"] == env2["base_rev"])
    assert r1_2_dirty["gateway_sync"]["pending_retry"] is True
    assert "pricing_run_analytics" in r1_2_dirty["gateway_sync"]["must_exclude_tools"]
    assert env2["persona_client"].get(
        f"/api/personas/persona-alpha/tool-capability-requests/{req_2}",
        headers=hdr2,
    ).json()["status"] == "expired"

    env2["profile_owner"]._gateway_syncer = orig_sync_2
    rec_res = env2["profile_owner"].reconcile_pending_active_gateway_sync(
        persona_id="persona-alpha",
        tenant_id="tenant-alpha",
        actor_id="admin-1",
    )
    assert rec_res["gateway_sync_status"] == "synced"
    gw_2_fin = env2["gw"].lookup("persona-alpha")
    assert gw_2_fin is not None and gw_2_fin["profile_revision"] == env2["base_rev"]
    assert "pricing_run_analytics" not in gw_2_fin["tools"]["allow"]
    assert "pricing_run_analytics" not in gw_2_fin.get("pantheon_tool_grants", {})

    # Case 3: Orphaned expired pending revision (no recommendation) cleaned locally while Governance is offline.
    env3 = _build_stack(tmp_path / "r14_orphan_exp", monkeypatch)
    hdr3 = {"Authorization": f"Bearer {env3['admin_token']}", "X-Tenant-Id": "tenant-alpha"}
    req_3, dec_3, rev_3 = _apply_pending(env3, hdr3, "c3")
    orig_sync_3 = env3["profile_owner"]._gateway_syncer
    calls_3 = {"n": 0}

    def _write_then_down_3(persona_dict: dict[str, Any], **kw: Any) -> dict[str, Any]:
        calls_3["n"] += 1
        if calls_3["n"] == 1:
            orig_sync_3(persona_dict, **kw)
            raise TimeoutError("lost_response_r3")
        if calls_3["n"] == 2:
            raise TimeoutError("rollback_outage_r3")
        return orig_sync_3(persona_dict, **kw)

    env3["profile_owner"]._gateway_syncer = _write_then_down_3
    assert env3["persona_client"].post(
        "/api/personas/persona-alpha/tool-profile/sync",
        headers=hdr3,
        json={"revision_id": rev_3, "decision_id": dec_3},
    ).status_code == 503

    env3["clock"]["now"] = env3["t0"] + timedelta(hours=25)
    env3["profile_owner"]._governance_reader = _gov_offline
    env3["profile_owner"]._gateway_syncer = orig_sync_3
    cleaned = env3["profile_owner"].reconcile_expired_pending_revisions_local(
        persona_id="persona-alpha",
        tenant_id="tenant-alpha",
        actor_id="admin-1",
    )
    assert len(cleaned) == 1
    assert cleaned[0]["revision_id"] == rev_3
    assert cleaned[0]["gateway_sync_status"] == "synced"
    st_3 = env3["profile_owner"].get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
    assert st_3["active_revision"] == env3["base_rev"]
    assert st_3["pending_revision"] is None
    assert next(r for r in st_3["revisions"] if r["revision_id"] == rev_3)["state"] == "revoked"
    assert env3["persona_client"].get(
        f"/api/personas/persona-alpha/tool-capability-requests/{req_3}",
        headers=hdr3,
    ).json()["status"] == "expired"
    gw_3 = env3["gw"].lookup("persona-alpha")
    assert gw_3 is not None and gw_3["profile_revision"] == env3["base_rev"]
    assert "pricing_run_analytics" not in gw_3["tools"]["allow"]
    assert "pricing_run_analytics" not in gw_3.get("pantheon_tool_grants", {})


def test_p03_round15_multi_grant_quarantine_preserves_verified_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #9114 round-15: direct /sync lost-response quarantines unverifiable A + pending B while keeping verified C."""
    from services.governance.approval_authority import ApprovalUnavailable

    def _create_approve_apply(
        env_i: dict[str, Any],
        hdr_i: dict[str, str],
        tool_name: str,
        tool_ver: str,
        base_rev: str,
        tag: str,
    ) -> tuple[str, str, str]:
        body = _valid_tcr_body(
            gap_type="existing_tool_permission",
            requested_op=tool_name,
            snapshot_id="snap-base-1",
            data_classes=["market_daily"],
        )
        body["run_ref"] = f"ptr-r15p-{tag}"
        tcr = env_i["persona_client"].post(
            "/api/personas/persona-alpha/tool-capability-requests",
            headers={**hdr_i, "Idempotency-Key": f"tcr-r15p-{tag}"},
            json=body,
        )
        assert tcr.status_code == 201, tcr.text
        tcr_doc = tcr.json()
        gs = _make_grant_scope(tcr_doc, tools=[tool_name], tool_version=tool_ver)
        gs["data_classes"] = ["market_daily"]
        assert _approve_in_governance(env_i, tcr_doc, grant_scope=gs, expires_delta_hours=24).status_code == 200
        ap = env_i["persona_client"].post(
            "/api/personas/persona-alpha/tool-profile/apply",
            headers={**hdr_i, "Idempotency-Key": f"ap-r15p-{tag}"},
            json={
                "request_id": tcr_doc["request_id"],
                "decision_id": tcr_doc["governance_decision_id"],
                "expected_base_revision": base_rev,
            },
        )
        assert ap.status_code == 201, ap.text
        return tcr_doc["request_id"], tcr_doc["governance_decision_id"], ap.json()["revision_id"]

    for variant in ("a_valid_recovery", "a_revoked_recovery"):
        sub_dir = tmp_path / variant
        sub_dir.mkdir(parents=True, exist_ok=True)
        env = _build_stack(sub_dir, monkeypatch)
        hdr = {"Authorization": f"Bearer {env['admin_token']}", "X-Tenant-Id": "tenant-alpha"}
        po = env["profile_owner"]

        req_a, dec_a, rev_a = _create_approve_apply(
            env, hdr, "market_data_get_snapshot", "1.0.9", env["base_rev"], f"{variant}-a"
        )
        assert env["persona_client"].post(
            "/api/personas/persona-alpha/tool-profile/sync",
            headers=hdr,
            json={"revision_id": rev_a, "decision_id": dec_a},
        ).status_code == 200

        _req_c, dec_c, rev_c = _create_approve_apply(
            env, hdr, "research_run_backtest", "1.0.0", rev_a, f"{variant}-c"
        )
        assert env["persona_client"].post(
            "/api/personas/persona-alpha/tool-profile/sync",
            headers=hdr,
            json={"revision_id": rev_c, "decision_id": dec_c},
        ).status_code == 200

        _req_b, dec_b, rev_b = _create_approve_apply(
            env, hdr, "pricing_run_analytics", "1.0.0", rev_c, f"{variant}-b"
        )

        orig_sync = po._gateway_syncer
        orig_reader = po._governance_reader
        calls = {"n": 0}

        def _gov_a_unavailable(did: str) -> Any:
            if did == dec_a:
                raise ApprovalUnavailable("gov_a_unavailable_r15p")
            return orig_reader(did)

        def _write_b_then_partial_outage(persona_dict: dict[str, Any], **kw: Any) -> dict[str, Any]:
            calls["n"] += 1
            if calls["n"] == 1:
                orig_sync(persona_dict, **kw)
                po._governance_reader = _gov_a_unavailable
                raise TimeoutError("lost_response_r15p_b")
            return orig_sync(persona_dict, **kw)

        po._gateway_syncer = _write_b_then_partial_outage
        s_fail = env["persona_client"].post(
            "/api/personas/persona-alpha/tool-profile/sync",
            headers=hdr,
            json={"revision_id": rev_b, "decision_id": dec_b},
        )
        assert s_fail.status_code == 503, s_fail.text
        assert s_fail.json()["detail"]["gateway_rollback_status"] == "deferred_owner_already_revoked"

        # Gateway keeps live-verified C and excludes both unverifiable A and pending B.
        gw_q = env["gw"].lookup("persona-alpha")
        assert gw_q is not None
        assert ":quarantine:" in str(gw_q.get("profile_revision") or "")
        assert "research_run_backtest" in gw_q["tools"]["allow"]
        assert "market_data_get_snapshot" not in gw_q["tools"]["allow"]
        assert "pricing_run_analytics" not in gw_q["tools"]["allow"]
        assert set((gw_q.get("pantheon_tool_grants") or {}).keys()) == {"research_run_backtest"}

        st_q = po.get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
        assert st_q["active_revision"] == rev_c
        assert dec_a not in st_q["revoked_decisions"]
        rev_c_row = next(r for r in st_q["revisions"] if r["revision_id"] == rev_c)
        assert rev_c_row["gateway_sync"]["verified"] is False
        assert rev_c_row["gateway_sync"]["pending_retry"] is True
        assert rev_c_row["gateway_sync"]["quarantine_synced"] is True

        # Recovery.
        po._gateway_syncer = orig_sync
        po._governance_reader = orig_reader
        if variant == "a_revoked_recovery":
            dec_a_obj = env["gov_store"].get(dec_a)
            assert env["gov_client"].post(
                f"/api/governance/approvals/{dec_a}/revoke",
                headers={"Authorization": f"Bearer {env['reviewer_token']}", "Idempotency-Key": f"rev-{variant}"},
                json={"expected_version": dec_a_obj.version, "actor_role": "risk_owner", "actor_id": "gov-reviewer-1"},
            ).status_code == 200
            rec_res = po.reconcile_pending_active_gateway_sync(
                persona_id="persona-alpha",
                tenant_id="tenant-alpha",
                actor_id="admin-1",
            )
            assert rec_res["gateway_sync_status"] == "synced"
            st_fin = po.get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
            assert st_fin["active_revision"] not in {rev_a, rev_c, rev_b}
            assert set((st_fin.get("active_grants") or {}).keys()) == {"research_run_backtest"}
            assert dec_a in st_fin["revoked_decisions"]
            fin_row = next(r for r in st_fin["revisions"] if r["revision_id"] == st_fin["active_revision"])
            assert fin_row["gateway_sync"]["verified"] is True
            assert fin_row["gateway_sync"]["pending_retry"] is False
            gw_fin = env["gw"].lookup("persona-alpha")
            assert gw_fin is not None and gw_fin["profile_revision"] == st_fin["active_revision"]
            assert set((gw_fin.get("pantheon_tool_grants") or {}).keys()) == {"research_run_backtest"}
            assert "market_data_get_snapshot" not in gw_fin["tools"]["allow"]
            assert "pricing_run_analytics" not in gw_fin["tools"]["allow"]
            assert po.requests.get(
                persona_id="persona-alpha", tenant_id="tenant-alpha", request_id=req_a
            )["status"] == "revoked"
        else:
            rec_res = po.reconcile_pending_active_gateway_sync(
                persona_id="persona-alpha",
                tenant_id="tenant-alpha",
                actor_id="admin-1",
            )
            assert rec_res["gateway_sync_status"] == "synced"
            st_fin = po.get_profile_state(persona_id="persona-alpha", tenant_id="tenant-alpha")
            assert st_fin["active_revision"] == rev_c
            assert set((st_fin.get("active_grants") or {}).keys()) == {
                "market_data_get_snapshot",
                "research_run_backtest",
            }
            fin_row = next(r for r in st_fin["revisions"] if r["revision_id"] == rev_c)
            assert fin_row["gateway_sync"]["verified"] is True
            assert fin_row["gateway_sync"]["pending_retry"] is False
            gw_fin = env["gw"].lookup("persona-alpha")
            assert gw_fin is not None and gw_fin["profile_revision"] == rev_c
            assert set((gw_fin.get("pantheon_tool_grants") or {}).keys()) == {
                "market_data_get_snapshot",
                "research_run_backtest",
            }


@pytest.mark.parametrize("transition", ["revoke", "rollback", "repair", "reenroll"])
def test_v3_r4_daily_offer_after_profile_transition(tmp_path, monkeypatch, transition):
    """Exercise owner, immutable snapshot, Gateway and the broker's actual per-run offer."""
    from integrations.openclaw.persona_agent_sync import PERSONA_NATIVE_AGENT_TOOL_PROFILE

    pid = "persona-2448c7053e33ea48da47"
    market = "market_data_get_snapshot"
    expected = set(PERSONA_NATIVE_AGENT_TOOL_PROFILE["allow"]) | {market}
    scope = dict(persona_id=pid, tenant_id="tenant-alpha")
    write = dict(**scope, actor_id="admin-1")
    monkeypatch.delenv("PANTHEON_PERSONA_NATIVE_V3_PERSONA_IDS", raising=False)
    monkeypatch.setenv("PANTHEON_PERSONA_NATIVE_V3_ENABLED", "true" if transition == "reenroll" else "false")
    env = _build_stack(tmp_path, monkeypatch, pid=pid)
    owner = env["profile_owner"]
    headers = {"Authorization": f"Bearer {env['admin_token']}", "X-Tenant-Id": scope["tenant_id"]}

    def grant(tool, base):
        body = _valid_tcr_body(requested_op=tool)
        body.update(session_ref=f"agent:{pid}:openresponses-user:sess-1", run_ref=f"ptr-{tool}")
        result = env["persona_client"].post(
            f"/api/personas/{pid}/tool-capability-requests", json=body,
            headers={**headers, "Idempotency-Key": f"req-{tool}"},
        )
        assert result.status_code == 201, result.text
        req = result.json()
        decision = req["governance_decision_id"]
        assert _approve_in_governance(env, req, grant_scope=_current_mcp_grant_scope(req, tool)).status_code == 200
        applied, _ = owner.apply_approved_decision(
            **write, request_id=req["request_id"], decision_id=decision, expected_base_revision=base,
        )
        owner.sync_and_activate_revision(**write, revision_id=applied["revision_id"], decision_id=decision)
        return applied, decision

    r2, market_decision = grant(market, env["base_rev"])
    if transition == "reenroll":
        monkeypatch.setenv("PANTHEON_PERSONA_NATIVE_V3_ENABLED", "false")
    elif transition != "repair":
        monkeypatch.delenv("PANTHEON_PERSONA_NATIVE_V3_ENABLED")
    r3, pricing_decision = grant("pricing_run_analytics", r2["revision_id"])
    if transition == "reenroll":
        assert "tool_call" in r3["approved_delta"]["removed_tools"]
        monkeypatch.delenv("PANTHEON_PERSONA_NATIVE_V3_ENABLED")
    if transition == "rollback":
        owner.rollback_to_safe_revision(**write, target_revision_id=r2["revision_id"], reason="drill")
    else:
        assert env["gov_client"].post(
            f"/api/governance/approvals/{pricing_decision}/revoke",
            json={"expected_version": 2, "actor_role": "risk_owner", "actor_id": "gov-reviewer-1"},
            headers={"Authorization": f"Bearer {env['reviewer_token']}", "Idempotency-Key": "revoke-pricing"},
        ).status_code == 200
        owner.reconcile_revocation(**write, decision_id=pricing_decision)
    r4 = owner.get_profile_state(**scope)["revisions"][-1]
    if transition == "repair":
        assert r4["revision_id"] == f"ptp-{pid}-r4:c25ccbf9b120"
        assert set(r4["allowed_tools"]) == set(PERSONA_AGENT_TOOL_PROFILE["allow"]) | {market}
        monkeypatch.delenv("PANTHEON_PERSONA_NATIVE_V3_ENABLED")
        owner.reconcile_pending_active_gateway_sync(**write)
        owner.reconcile_pending_active_gateway_sync(**write)
        assert owner.get_profile_state(**scope)["active_revision"] == f"ptp-{pid}-r5:f513417c7f6b"
    else:
        if transition != "reenroll":
            assert expected <= set(r3["allowed_tools"])
        assert r4["revision_id"] == f"ptp-{pid}-r4:f513417c7f6b"
    state = owner.get_profile_state(**scope)
    active = state["revisions"][-1]
    assert active["state"] == "effective" and active["gateway_sync"]["verified"]
    assert set(active["allowed_tools"]) == expected
    assert active["tool_search"] == {"mode": "tools"}
    assert active["active_grants"] == r2["active_grants"]
    assert active["active_grants"][market]["governance_decision_id"] == market_decision
    assert pricing_decision in state["revoked_decisions"]
    assert set(env["gw"].lookup(pid)["tools"]["allow"]) == expected

    def capability(persona_id, **params):
        res = env["persona_client"].get(
            f"/api/personas/{persona_id}/action-capability", headers=headers,
            params={"run_purpose": params["run_purpose"], "snapshot_id": params["snapshot_id"]},
        )
        assert res.status_code == 200
        return res.json()

    broker = PersonaToolBroker(
        BrokerConfig(enabled=True, token="test", state_path=str(tmp_path / "broker.sqlite")),
        agent_lookup=env["gw"].lookup, memory_get=lambda *a, **kw: {}, capability_get=capability,
    )
    run = broker.register_run(pid, "daily_cycle", "sess-1", tenant_id=scope["tenant_id"], snapshot_id=active["snapshot_id"])
    record = broker.run_record(run["run_ref"])
    assert record["profile_revision"] == state["active_revision"]
    assert record["granted_tools"] == [market]
    assert set(record["allowed_tools"]) == expected

    for target, status in (("persona_memory_recall", 200), ("persona_capability_snapshot", 200),
                           ("pricing_run_analytics", 403)):
        response = broker.handle(
            authorization="Bearer test", authorize_only=True,
            body={"tool": "tool_call", "agent_id": pid, "run_id": "run-r4",
                  "session_key": f"agent:{pid}:openresponses-user:sess-1", "params": {"id": target, "args": {}}},
        )
        assert response.status_code == status, response.body
        if status == 200:
            assert response.body["resolved_tool_target"] == target

    def read(path):
        resp = env["persona_client"].get(path, headers=headers)
        assert resp.status_code == 200
        return resp.json()

    report = verify_profile_revision_readback(
        **scope, persona_get=read,
        governance_get=lambda path: env["gov_client"].get(
            path, headers={"Authorization": f"Bearer {env['viewer_token']}"},
        ).json(),
        gateway_get=lambda _: {"profile": env["gw"].lookup(pid)},
    )
    assert report["passed"], report

    if transition == "revoke":
        # A real native grant on the historical decision remains revoked. The
        # other five unpinned v3 tools still belong to the daily baseline.
        persona = env["persona_owner"].get(pid).model_dump(mode="json")
        snapshot = env["cap_owner"].get(active["snapshot_id"]).model_dump(mode="json")
        historical = persona["metadata"]["tool_profile_state"]["revisions"][2]
        pin = historical["active_grants"]["pricing_run_analytics"]
        historical["active_grants"]["tool_call"] = pin
        historical["approved_delta"]["tool_pins"]["tool_call"] = pin
        evaluated = evaluate_participant_action_capability(persona, snapshot, run_purpose="daily_cycle")
        assert set(evaluated["effective_tools"]) == expected - {"tool_call"}

        # Revoke the last grant too. The resulting r5 has the same tools as
        # baseline v3 but a distinct identity in owner, snapshot and Gateway.
        assert env["gov_client"].post(
            f"/api/governance/approvals/{market_decision}/revoke",
            json={"expected_version": 2, "actor_role": "risk_owner", "actor_id": "gov-reviewer-1"},
            headers={"Authorization": f"Bearer {env['reviewer_token']}", "Idempotency-Key": "revoke-market"},
        ).status_code == 200
        owner.reconcile_revocation(**write, decision_id=market_decision)
        _check_daily_ensure_after_last_revoke(env, scope, read, market_decision, monkeypatch)


def _check_daily_ensure_after_last_revoke(env, scope, read, decision, monkeypatch):
    from integrations.openclaw import persona_agent_sync as sync

    pid = scope["persona_id"]
    persona = env["persona_owner"].get(pid).model_dump(mode="json")
    gw = env["gw"]
    revision = f"ptp-{pid}-r5:ae7b25e09afd"
    baseline = "persona-tool-profile-v3:ae7b25e09afd"
    assert persona["metadata"]["tool_profile_state"]["active_revision"] == revision

    def probe():
        return verify_profile_revision_readback(
            **scope, persona_get=read, decision_id=decision,
            governance_get=lambda path: env["gov_client"].get(
                path, headers={"Authorization": f"Bearer {env['viewer_token']}"},
            ).json(),
            gateway_get=lambda _: {"profile": sync.readback_agent_tool_profile(gw.runner, pid)},
        )

    def ensure(record):
        policy = sync.resolve_persona_ensure_runtime_policy(
            record, existing_target=gw.lookup(pid), base_runtime_policy=sync.persona_agent_runtime_policy(),
        )
        report = sync.sync_persona_agents(
            [record], runner=gw.runner, soul_writer=lambda *_: None, runtime_policy=policy,
        )
        assert not report.failed, report.failed
        profile = sync.readback_agent_tool_profile(gw.runner, pid)
        assert profile["profile_revision"] == policy["profile_revision"] == revision
        assert profile["computed_revision"] == baseline
        assert profile["pantheon_tool_grants"] == {}
        assert profile["tools"] == sync.PERSONA_NATIVE_AGENT_TOOL_PROFILE

    assert probe()["passed"]
    ensure(persona)
    ensure(scope)  # A thin ensure has only the verified sidecar.
    assert probe()["passed"]

    # Reproduce the already-drifted persisted label, without changing tools.
    path = Path(sync.agent_governance_metadata_path())
    doc = json.loads(path.read_text())
    doc["agents"][pid]["profile_revision"] = baseline
    path.write_text(json.dumps(doc))
    assert probe()["failures"] == ["gateway_profile_revision_mismatch"]
    ensure(persona)
    assert probe()["passed"]

    # Filtered grants, inactive rows and changed profiles are not evidence
    # for a grantless revision, even when the sidecar still holds r5.
    for changes in ({"state": "superseded"}, {"config_digest": "0" * 64},
                    {"active_grants": {"market_data_get_snapshot": {"governance_decision_id": decision}}}):
        invalid = copy.deepcopy(persona)
        invalid["metadata"]["tool_profile_state"]["revisions"][-1].update(changes)
        policy = sync.resolve_persona_ensure_runtime_policy(invalid, existing_target=gw.lookup(pid))
        assert policy["profile_revision"] == baseline
        assert not policy["pantheon_tool_grants"]
    for changes in ({"kill_switch_active": True}, {"tenant_id": "other"}, {"persona_id": "other"}):
        invalid = copy.deepcopy(persona)
        invalid["metadata"]["tool_profile_state"].update(changes)
        policy = sync.resolve_persona_ensure_runtime_policy(invalid, existing_target=gw.lookup(pid))
        assert policy["profile_revision"] == baseline
    for changes in ({"tenant_id": "other"}, {"id": "other"}, {"tools": {}},
                    {"pantheon_tool_grants": {"market_data_get_snapshot": {"expires_at": "2000-01-01T00:00:00Z"}}}):
        policy = sync.resolve_persona_ensure_runtime_policy(scope, existing_target={**gw.lookup(pid), **changes})
        assert policy["profile_revision"] == baseline
        assert not policy["pantheon_tool_grants"]
    monkeypatch.setenv("PANTHEON_PERSONA_NATIVE_V3_ENABLED", "false")
    for record in (persona, scope):
        policy = sync.resolve_persona_ensure_runtime_policy(record, existing_target=gw.lookup(pid))
        assert policy["profile_revision"] == sync.persona_tool_profile_revision(PERSONA_AGENT_TOOL_PROFILE)
        assert "tool_search" not in policy["tools"]["allow"]
