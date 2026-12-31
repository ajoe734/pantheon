"""Service-bound and contract tests for Persona ToolCapabilityRequest (P1-A).

Exercises the real end-to-end path:
  Normal daily OODA turn -> real PersonaToolBroker -> real PersonaCycleController ->
  real Persona HTTP owner (create_app) -> real Governance FastAPI app (independent readback)
plus replay, conflict, restart, Governance outage/timeout recovery, denied tenants/roles/
purposes, forbidden payloads, rollback intake disable, storage cap enforcement, and
before/after profile & tool immutability.
"""
from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest
import uvicorn
from fastapi.testclient import TestClient

from integrations.openclaw.persona_agent_sync import (
    PERSONA_AGENT_TOOL_PROFILE,
    persona_tool_profile_revision,
)
from integrations.openclaw.persona_ooda_runtime import PersonaOodaTurn

_ADAPTER_DIR = str(Path(__file__).resolve().parents[1] / "openclaw-gateway-adapter")
if _ADAPTER_DIR not in sys.path:
    sys.path.insert(0, _ADAPTER_DIR)

from persona_tool_broker import (  # noqa: E402
    BrokerConfig,
    PERSONA_CAPABILITY_SNAPSHOT_TOOL,
    PERSONA_MEMORY_RECALL_TOOL,
    PERSONA_PROPOSAL_TOOL,
    PURPOSE_DAILY_CYCLE,
    PURPOSE_PANEL_INTERPRETATION,
    PURPOSE_RESEARCH_CHILD,
    PURPOSE_RESEARCH_READONLY,
    PersonaToolBroker,
)
from services.persona.harness import HarnessSurface, PersistentHarnessOwner
from services.persona.persona_cycle_controller import CycleOwners, PersonaCycleController
from services.persona.tool_capability_requests import (
    CAPABILITY_GAP_TYPES,
    CreateToolCapabilityRequestBody,
    PersistentToolCapabilityRequestOwner,
    ToolCapabilityRequestError,
    build_tool_capability_request_owner,
    http_tool_capability_governance_sender,
    validate_tool_capability_proposal_parameters,
)
from services.persona.tool_usage_measurements import TOOL_MEASUREMENTS_METADATA_KEY
from services.persona.write_owner import (
    CreatePersonaRequest,
    PersistentCapabilitySnapshotOwner,
    PersistentPersonaOwner,
    UpsertCapabilitySnapshotRequest,
    create_app,
)
from services.runtime_auth_inbound import encode_jwt_hs256

PERSONA_SECRET = "persona-tcr-test-secret"
GOV_SECRET = "gov-tcr-test-secret"
TENANT_A = "tenant-a"
TENANT_B = "tenant-b"
PERSONA_ID = "p-alpha"
CONSULT_PERSONA_ID = "p-consult"
PROFILE_REV = persona_tool_profile_revision(PERSONA_AGENT_TOOL_PROFILE)


def _persona_jwt(
    *,
    tenant: str = TENANT_A,
    sub: str = "persona-cycle-controller",
    roles: list[str] | None = None,
) -> str:
    return encode_jwt_hs256(
        {"sub": sub, "roles": roles or ["persona.admin"], "tenant_id": tenant, "exp": 4102444800},
        secret=PERSONA_SECRET,
    )


def _persona_headers(
    *,
    tenant: str = TENANT_A,
    header_tenant: str | None = None,
    sub: str = "persona-cycle-controller",
    roles: list[str] | None = None,
    idempotency_key: str | None = None,
) -> dict[str, str]:
    hdrs = {
        "Authorization": f"Bearer {_persona_jwt(tenant=tenant, sub=sub, roles=roles)}",
        "X-Tenant-Id": header_tenant if header_tenant is not None else tenant,
    }
    if idempotency_key is not None:
        hdrs["Idempotency-Key"] = idempotency_key
    return hdrs


def _gov_jwt(
    *,
    tenant: str = TENANT_A,
    sub: str = "persona-svc",
    roles: list[str] | None = None,
) -> str:
    return encode_jwt_hs256(
        {
            "sub": sub,
            "roles": roles or ["approval_proposer"],
            "tenant_id": tenant,
            "iss": "pantheon-test-iss",
            "aud": "pantheon-test-aud",
            "exp": 4102444800,
        },
        secret=GOV_SECRET,
    )


def _valid_request_params(gap_type: str = "source_or_entitlement_gap", **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "capability_gap_type": gap_type,
        "research_question": "Align corporate event announcement timestamps with next-session returns for sample splitting.",
        "requested_operation": "corporate_events_announcement_timestamp_read",
        "capability_tags": ["corporate_events", "point_in_time", "announcement_timestamp"],
        "why_existing_insufficient": "Current offered tools expose only daily OHLCV bars without corporate event publication timestamps.",
        "expected_input": "universe_ref, start_date, end_date, event_types",
        "expected_output": "event_id, symbol, announced_at_utc, effective_date, version_ref",
        "expected_artifact": "governed_corporate_events_snapshot_ref",
        "data_classes": ["corporate_events", "announcement_timestamps"],
        "min_data_scope": "tenant-a authorized equity universe, trailing 365 calendar days, read-only",
        "read_write_behavior": "read_only",
        "budget": {
            "max_calls_per_run": 3,
            "max_latency_seconds": 30,
            "cost_cap_note": "<= $0.05/run read-only metadata query",
        },
        "acceptance_cases": [
            "Returns UTC announcement timestamp and immutable version_ref for 2025-Q4 earnings events without lookahead.",
            "Rejects cross-tenant symbol universe queries fail-closed.",
        ],
        "candidate_capability_ref": "source.corporate_events.read",
        "underlying_oss_candidate": "source_ingestion_governed_api",
        "alternatives": ["Keep current daily bars only and defer event-aligned split until authorized."],
    }
    base.update(overrides)
    return base


def _valid_create_body(
    *,
    gap_type: str = "source_or_entitlement_gap",
    snapshot_id: str | None = "snap-alpha-1",
    run_purpose: str = "daily_cycle",
    request_overrides: dict[str, Any] | None = None,
    **body_overrides: Any,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "run_purpose": run_purpose,
        "session_ref": "ooda-2026-12-06-p-alpha",
        "run_ref": "run-ref-001",
        "packet_id": "ooda-2026-12-06-p-alpha",
        "case_file_id": "casefile-0123456789abcdef01234567",
        "proposal_index": 0,
        "snapshot_id": snapshot_id,
        "profile_revision": PROFILE_REV,
        "evidence_refs": ["facts:pool_shortfall:p-alpha", "capability_snapshot:snap-alpha-1"],
        "cited_case_file_item_ids": ["facts:pool_shortfall:p-alpha"],
        "reason": "Need read-only corporate event publication timestamps to align event-study splits.",
        "request": _valid_request_params(gap_type, **(request_overrides or {})),
    }
    body.update(body_overrides)
    return body


@contextmanager
def _serve_asgi(app: Any):
    """Run a real FastAPI ASGI app on an ephemeral localhost port for genuine HTTP tests."""
    import socket

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server.started, "local test ASGI server failed to start"
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


def _load_governance_app_with_cas_store(monkeypatch: pytest.MonkeyPatch):
    """Wire the REAL Governance FastAPI app with a CAS store (matching pg_store.execute_command)."""
    gov_control_dir = str(Path(__file__).resolve().parents[1] / "control-plane" / "governance")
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
            out = []
            for row in self.rows.values():
                if tenant_id is not None and row.get("tenant_id") != tenant_id:
                    continue
                out.append(ApprovalDecision.from_dict(copy.deepcopy(row)))
            return out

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

    monkeypatch.setenv("PANTHEON_GOVERNANCE_JWT_SECRET", GOV_SECRET)
    monkeypatch.setenv("PANTHEON_GOVERNANCE_JWT_ISSUER", "pantheon-test-iss")
    monkeypatch.setenv("PANTHEON_GOVERNANCE_JWT_AUDIENCE", "pantheon-test-aud")
    gov_store = _CasMemoryStore()
    monkeypatch.setattr(gov_main, "store", gov_store)
    return gov_main.app, gov_store


def _make_persona_and_snapshot(tmp_path: Path):
    persona_path = tmp_path / "personas.json"
    cap_path = tmp_path / "capability_snapshots.json"
    req_path = tmp_path / "tool_capability_requests.json"

    owner = PersistentPersonaOwner.from_json_path(persona_path)
    owner.create(
        CreatePersonaRequest(
            actor_id="owner-actor",
            persona_id=PERSONA_ID,
            name="Alpha",
            mandate="Equity research",
            tenant_id=TENANT_A,
            tool_profile_id="tp-ordinary-v2",
            metadata={"profile_revision": PROFILE_REV},
        )
    )
    raw = owner._records.get(PERSONA_ID)
    assert owner._records.compare_and_set(PERSONA_ID, raw, {**raw, "lifecycle_state": "paper_owner"})[0]

    owner.create(
        CreatePersonaRequest(
            actor_id="owner-actor",
            persona_id=CONSULT_PERSONA_ID,
            name="Consult",
            mandate="Consultation only",
            tenant_id=TENANT_A,
        )
    )
    raw_c = owner._records.get(CONSULT_PERSONA_ID)
    assert owner._records.compare_and_set(
        CONSULT_PERSONA_ID, raw_c, {**raw_c, "lifecycle_state": "consultable"}
    )[0]

    cap_owner = PersistentCapabilitySnapshotOwner.from_json_path(cap_path)
    cap_owner.upsert(
        UpsertCapabilitySnapshotRequest(
            snapshot_id="snap-alpha-1",
            persona_id=PERSONA_ID,
            actor_id="owner-actor",
            generated_at="2026-12-06T00:00:00Z",
            effective_tools=["read", PERSONA_MEMORY_RECALL_TOOL, PERSONA_CAPABILITY_SNAPSHOT_TOOL, PERSONA_PROPOSAL_TOOL],
            effective_skills=[],
            capabilities=["research_read"],
            restrictions=[],
            source_refs=["persona-svc:snap-alpha-1"],
            metadata={
                "tenant_id": TENANT_A,
                "run_purpose": "daily_cycle",
                "profile_revision": PROFILE_REV,
                "access_status": "active",
                "requestable_capabilities": [
                    {
                        "capability_id": "source.corporate_events.read",
                        "name": "source.corporate_events.read",
                        "tenant_id": TENANT_A,
                        "data_scope": "tenant_authorized_corporate_events",
                        "side_effects": "read_only",
                    }
                ],
            },
        )
    )
    return owner, cap_owner, persona_path, cap_path, req_path


def test_real_ooda_broker_controller_owner_and_independent_governance_readback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Full service-bound E2E: OODA -> real Broker -> real Controller -> real Persona HTTP -> real Governance HTTP."""
    monkeypatch.setenv("PERSONA_AUTH_MODE", "strict")
    monkeypatch.setenv("PERSONA_JWT_SECRET", PERSONA_SECRET)
    monkeypatch.setenv("PANTHEON_TOOL_CAPABILITY_REQUEST_INTAKE_ENABLED", "true")

    owner, cap_owner, persona_path, cap_path, req_path = _make_persona_and_snapshot(tmp_path)
    monkeypatch.setenv("PERSONA_TOOL_CAPABILITY_REQUEST_STORE_BACKEND", "json")
    monkeypatch.setenv("PERSONA_TOOL_CAPABILITY_REQUEST_STORE_PATH", str(req_path))
    monkeypatch.setenv("PERSONA_CAPABILITY_STORE_BACKEND", "json")
    monkeypatch.setenv("PERSONA_CAPABILITY_STORE_PATH", str(cap_path))

    gov_app, gov_store = _load_governance_app_with_cas_store(monkeypatch)
    tcr_owner = build_tool_capability_request_owner(owner, capability_owner=cap_owner)
    persona_app = create_app(
        owner=owner,
        capability_owner=cap_owner,
        tool_capability_request_owner=tcr_owner,
    )

    # Snapshot profile & effective tools BEFORE the OODA cycle submits any request.
    before_persona = owner.get(PERSONA_ID).model_dump(mode="json")
    before_snapshot = cap_owner.get("snap-alpha-1").model_dump(mode="json")

    with _serve_asgi(gov_app) as gov_url, _serve_asgi(persona_app) as persona_url:
        monkeypatch.setenv("PANTHEON_GOVERNANCE_API_URL", gov_url)
        monkeypatch.setenv("TOOL_CAPABILITY_PROPOSER_TOKEN", _gov_jwt(tenant=TENANT_A, sub="persona-svc", roles=["approval_proposer"]))
        monkeypatch.setenv("PANTHEON_PERSONA_API_URL", persona_url)
        monkeypatch.setenv("PANTHEON_PERSONA_SERVICE_TOKEN", _persona_jwt(tenant=TENANT_A, sub="persona-cycle-controller", roles=["persona.admin"]))

        # 1. Real PersonaToolBroker backed by SQLite in tmp_path.
        agent_entry = {
            "id": PERSONA_ID,
            "persona_id": PERSONA_ID,
            "tenant_id": TENANT_A,
            "tools": copy.deepcopy(PERSONA_AGENT_TOOL_PROFILE),
        }
        broker_cfg = BrokerConfig(
            enabled=True,
            token="broker-test-secret",
            state_path=str(tmp_path / "broker.sqlite3"),
        )
        broker = PersonaToolBroker(
            broker_cfg,
            agent_lookup=lambda aid: agent_entry if aid == PERSONA_ID else None,
            memory_get=lambda path, params, **kw: {
                "hits": [{"type": "persona", "source_id": "pmem-1", "canonical_ref": "persona:pmem-1", "text": "prior event study"}]
            },
            capability_get=lambda pid, **kw: {
                "status": "allowed",
                "executable": True,
                "persona_id": pid,
                "snapshot_id": "snap-alpha-1",
                "profile_revision": PROFILE_REV,
                "effective_tools": ["read", PERSONA_MEMORY_RECALL_TOOL, PERSONA_CAPABILITY_SNAPSHOT_TOOL, PERSONA_PROPOSAL_TOOL],
                "requestable_capabilities": [
                    {"capability_id": "source.corporate_events.read", "name": "source.corporate_events.read", "side_effects": "read_only"}
                ],
                "source_refs": ["persona-svc:snap-alpha-1"],
            },
        )

        # Adapter wrapper matching PersonaCycleController's tool_broker interface.
        class _LocalBrokerClient:
            def register_run(self, persona_id: str, purpose: str, session_user: str, **kwargs: Any) -> dict[str, Any]:
                return broker.register_run(persona_id, purpose, session_user, **kwargs)

            def run_record(self, run_ref: str) -> dict[str, Any] | None:
                return broker.run_record(run_ref)

        # 2. Real OODA turn simulator driving real broker authorize+call hooks!
        def _run_turn(persona_id: str, prompt: str, *, session_user: str = "", **kwargs: Any) -> PersonaOodaTurn:
            assert "tool_capability_request" in prompt
            session_key = f"agent:{persona_id}:openai-user:{session_user}"
            run_id = "resp-e2e-001"
            hdr_auth = "Bearer broker-test-secret"

            def _invoke(tool: str, call_id: str, params: dict[str, Any]):
                auth = broker.handle(
                    authorization=hdr_auth,
                    authorize_only=True,
                    body={
                        "tool": tool,
                        "agent_id": persona_id,
                        "run_id": run_id,
                        "session_key": session_key,
                        "tool_call_id": call_id,
                        "params": params,
                    },
                )
                assert auth.status_code == 200, auth.body
                res = broker.handle(
                    authorization=hdr_auth,
                    authorize_only=False,
                    body={
                        "tool": tool,
                        "agent_id": persona_id,
                        "run_id": run_id,
                        "session_key": session_key,
                        "tool_call_id": call_id,
                        "params": params,
                    },
                )
                assert res.status_code == 200, res.body
                return res.body["result"]

            _invoke(PERSONA_MEMORY_RECALL_TOOL, "tc-1", {"query": "corporate events", "bank": "own"})
            _invoke(PERSONA_CAPABILITY_SNAPSHOT_TOOL, "tc-2", {"query": "corporate"})
            prop_res = _invoke(
                PERSONA_PROPOSAL_TOOL,
                "tc-3",
                {
                    "kind": "tool_capability_request",
                    "reason": "Need read-only corporate event publication timestamps to align event-study splits.",
                    "evidence_refs": ["persona:pmem-1", "capability_snapshot:snap-alpha-1"],
                    "case_file_item_ids": ["facts:pool_shortfall:p-alpha"],
                    "parameters": _valid_request_params("source_or_entitlement_gap", snapshot_id="snap-alpha-1"),
                },
            )
            assert prop_res["recorded"] is True and prop_res["applied"] is False
            return PersonaOodaTurn(
                persona_id=persona_id,
                status="completed",
                decision="Submitted tool_capability_request for corporate event announcement timestamps.",
                elapsed_ms=42,
                model=f"openclaw/{persona_id}",
                response_id=run_id,
            )

        # 3. Real PersonaCycleController routing through real CycleOwners -> Persona HTTP -> Governance HTTP!
        owners = CycleOwners(owner, pool_store=None, env={
            "PANTHEON_PERSONA_API_URL": persona_url,
            "PANTHEON_PERSONA_SERVICE_TOKEN": _persona_jwt(tenant=TENANT_A, sub="persona-cycle-controller", roles=["persona.admin"]),
            "PERSONA_CAPABILITY_STORE_BACKEND": "json",
            "PERSONA_CAPABILITY_STORE_PATH": str(cap_path),
        })
        owners.ensure_agent = lambda persona: {"status": "ok"}  # type: ignore[method-assign]
        owners.observe_meeting_actions = lambda persona, cursor: {"runnable": [], "verified_results": [], "cursors": {}}  # type: ignore[method-assign]
        owners.observe = lambda persona, since=None: {  # type: ignore[method-assign]
            "persona_id": persona["persona_id"],
            "tenant_id": persona["tenant_id"],
            "pool": {"members": []},
            "unavailable": [],
            "telemetry_refs": [],
            "incident_refs": [],
            "human_feedback_refs": [],
        }
        owners.risk = lambda persona, observe, packet_id: {"status": "no_action"}  # type: ignore[method-assign]
        owners.case_file = lambda persona, observe, packet_id, *args: {  # type: ignore[method-assign]
            "case_file_id": "casefile-0123456789abcdef01234567",
            "digest": "a" * 64,
            "subject": {"persona_id": persona["persona_id"], "tenant_id": persona["tenant_id"], "decision_type": "cycle"},
            "lesson_query": {},
            "groups": {
                "facts": {
                    "status": "ok",
                    "items": [{"item_id": "facts:pool_shortfall:p-alpha", "kind": "pool_shortfall", "summary": "missing event timestamps"}],
                }
            },
        }
        owners.env = {
            "PANTHEON_PERSONA_API_URL": persona_url,
            "PANTHEON_PERSONA_SERVICE_TOKEN": _persona_jwt(tenant=TENANT_A, sub="persona-cycle-controller", roles=["persona.admin"]),
            "PERSONA_CAPABILITY_STORE_BACKEND": "json",
            "PERSONA_CAPABILITY_STORE_PATH": str(cap_path),
        }

        controller = PersonaCycleController(
            registrar=None,  # type: ignore[arg-type]
            owners=owners,
            store_path=tmp_path / "ooda_packets.jsonl",
            turn_runner=_run_turn,
            tool_broker=_LocalBrokerClient(),
        )
        # Disable unrelated meeting/lesson sidecars in this focused P1-A E2E test.
        controller._lesson_step = lambda fn, degraded=None: {"status": "skipped_for_test"}  # type: ignore[method-assign]
        controller._meeting_step = lambda *a, **kw: {"status": "skipped_for_test"}  # type: ignore[method-assign]

        packet = controller.consume_run(
            owner.get(PERSONA_ID).model_dump(mode="json"),
            "cron-job-alpha",
            {"status": "ok", "runAtMs": 1796575200000},
        )
        cycle = packet["persona_cycle"]
        assert cycle["failure_reason"] is None, cycle
        assert len(cycle["decisions"]) == 1
        decision = cycle["decisions"][0]
        assert decision["kind"] == "tool_capability_request"
        assert decision["status"] == "capability_request_recorded"
        assert decision["status"] != "requires_owner_gate"
        assert decision["capability_gap_type"] == "source_or_entitlement_gap"
        assert decision["profile_changed"] is False
        req_id = decision["request_id"]
        gov_decision_id = decision["governance_decision_id"]
        content_digest = decision["content_digest"]
        assert req_id.startswith("tcr-") and gov_decision_id.startswith("toolcap-")
        assert len(content_digest) == 64
        assert f"tool_capability_request:{req_id}" in packet["act"]["command_receipt_refs"]

        # 4. Read back from Persona owner HTTP GET endpoint.
        get_req = Request(
            f"{persona_url}/api/personas/{PERSONA_ID}/tool-capability-requests/{req_id}",
            headers=_persona_headers(tenant=TENANT_A, roles=["viewer"]),
            method="GET",
        )
        with urlopen(get_req, timeout=10) as resp:
            owner_readback = json.load(resp)
        assert owner_readback["request_id"] == req_id
        assert owner_readback["content_digest"] == content_digest
        assert owner_readback["governance_decision_id"] == gov_decision_id
        assert owner_readback["governance_delivery_status"] == "submitted"
        assert owner_readback["status"] == "under_review"
        assert owner_readback["profile_changed"] is False
        assert owner_readback["governance_rationale"] is None
        assert owner_readback["persona_summary"]

        # 5. INDEPENDENT Governance HTTP API readback!
        reader_jwt = _gov_jwt(tenant=TENANT_A, sub="independent-auditor", roles=["governance_reviewer"])
        gov_req = Request(
            f"{gov_url}/api/governance/approvals/{gov_decision_id}",
            headers={"Authorization": f"Bearer {reader_jwt}"},
            method="GET",
        )
        with urlopen(gov_req, timeout=10) as resp:
            gov_readback = json.load(resp)
        assert gov_readback["decision_id"] == gov_decision_id
        assert gov_readback["tenant_id"] == TENANT_A
        assert gov_readback["target_type"] == "tool_capability_request"
        assert gov_readback["target_id"] == req_id
        assert gov_readback["target_version"] == "1"
        assert gov_readback["persona_id"] == PERSONA_ID
        assert gov_readback["proposal_id"] == req_id
        assert gov_readback["proposal_content_digest"] == content_digest
        assert gov_readback["decision_state"] == "proposed"
        assert gov_readback["decision"] is None
        assert gov_readback["risk_level"] == "high"
        assert gov_readback["metadata"]["subject"]["capability_gap_type"] == "source_or_entitlement_gap"
        assert gov_readback["metadata"]["subject"]["run_purpose"] == "daily_cycle"

        # 6. Propose-only principal CANNOT review or decide in Governance (403).
        proposer_token = _gov_jwt(tenant=TENANT_A, sub="persona-svc", roles=["approval_proposer"])
        decide_req = Request(
            f"{gov_url}/api/governance/approvals/{gov_decision_id}/decide",
            data=json.dumps({
                "expected_version": 1,
                "actor_role": "risk_owner",
                "actor_id": "persona-svc",
                "outcome": "approved",
                "rationale": "self-approval must fail",
            }).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {proposer_token}",
                "Idempotency-Key": "self-decide-1",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with pytest.raises(HTTPError) as exc_info:
            urlopen(decide_req, timeout=10)
        assert exc_info.value.code == 403

        # 7. Automated gate CANNOT decide a high-risk tool_capability_request.
        gate_token = _gov_jwt(tenant=TENANT_A, sub="auto-bot", roles=["automated_gate"])
        gate_req = Request(
            f"{gov_url}/api/governance/approvals/{gov_decision_id}/decide",
            data=json.dumps({
                "expected_version": 1,
                "actor_role": "automated_gate",
                "actor_id": "auto-bot",
                "outcome": "approved",
                "rationale": "bot approval must fail",
            }).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {gate_token}",
                "Idempotency-Key": "bot-decide-1",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with pytest.raises(HTTPError) as gate_exc:
            urlopen(gate_req, timeout=10)
        assert gate_exc.value.code in {400, 403}

        # 8. Profile revision, tool_profile_id, and effective tools are 100% unchanged before approval!
        after_persona = owner.get(PERSONA_ID).model_dump(mode="json")
        after_snapshot = cap_owner.get("snap-alpha-1").model_dump(mode="json")
        assert after_persona["tool_profile_id"] == before_persona["tool_profile_id"]
        # The turn records usage while the requested capability is still under review.
        metadata = after_persona["metadata"].copy()
        receipts = metadata.pop(TOOL_MEASUREMENTS_METADATA_KEY)["receipts"]
        assert metadata == before_persona["metadata"]
        delivery = cycle["tool_use"]["measurement_delivery"]
        assert delivery["added"] == len(receipts) == 3
        assert {r["tool_call_id"]: r["effective_tool"] for r in receipts} == {
            "tc-1": PERSONA_MEMORY_RECALL_TOOL,
            "tc-2": PERSONA_CAPABILITY_SNAPSHOT_TOOL,
            "tc-3": PERSONA_PROPOSAL_TOOL,
        }
        for receipt in receipts:
            assert receipt["tenant_id"] == TENANT_A
            assert receipt["persona_id"] == PERSONA_ID
            assert receipt["profile_revision"] == PROFILE_REV
            assert receipt["run_ref"] == delivery["run_ref"]
            assert receipt["source_event_id"] == f"broker:{delivery['run_ref']}:{receipt['tool_call_id']}"
            assert receipt["outcome_category"] == "success"
        assert after_snapshot["effective_tools"] == before_snapshot["effective_tools"]
        assert after_snapshot["metadata"] == before_snapshot["metadata"]
        assert len(gov_store.rows) == 1


@pytest.mark.parametrize("gap_type", CAPABILITY_GAP_TYPES)
def test_all_seven_v2_capability_gap_types_accepted_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gap_type: str):
    monkeypatch.setenv("PERSONA_AUTH_MODE", "strict")
    monkeypatch.setenv("PERSONA_JWT_SECRET", PERSONA_SECRET)
    owner, cap_owner, _, _, req_path = _make_persona_and_snapshot(tmp_path)
    monkeypatch.setenv("PERSONA_TOOL_CAPABILITY_REQUEST_STORE_BACKEND", "json")
    monkeypatch.setenv("PERSONA_TOOL_CAPABILITY_REQUEST_STORE_PATH", str(req_path))
    gov_app, _ = _load_governance_app_with_cas_store(monkeypatch)
    gov_client = TestClient(gov_app)
    proposer_hdr = {"Authorization": f"Bearer {_gov_jwt(tenant=TENANT_A, sub='persona-svc', roles=['approval_proposer'])}"}

    def _send_gov(payload: dict[str, Any]) -> dict[str, Any]:
        r = gov_client.post(
            "/api/governance/approvals",
            json=payload,
            headers={**proposer_hdr, "Idempotency-Key": payload["decision_id"]},
        )
        assert r.status_code == 201, r.text
        return r.json()

    tcr_owner = build_tool_capability_request_owner(owner, capability_owner=cap_owner, governance_sender=_send_gov)
    client = TestClient(create_app(owner=owner, capability_owner=cap_owner, tool_capability_request_owner=tcr_owner))
    resp = client.post(
        f"/api/personas/{PERSONA_ID}/tool-capability-requests",
        headers=_persona_headers(idempotency_key=f"idem-{gap_type}"),
        json=_valid_create_body(gap_type=gap_type),
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["request"]["capability_gap_type"] == gap_type
    assert body["status"] == "under_review"
    assert body["governance_decision_state"] == "proposed"
    # Verify independent Governance readback via Governance TestClient.
    gov_get = gov_client.get(
        f"/api/governance/approvals/{body['governance_decision_id']}",
        headers={"Authorization": f"Bearer {_gov_jwt(tenant=TENANT_A, sub='reviewer-1', roles=['governance_reviewer'])}"},
    )
    assert gov_get.status_code == 200
    assert gov_get.json()["metadata"]["subject"]["capability_gap_type"] == gap_type


def test_replay_conflict_restart_and_governance_recovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Verify 201 -> 200 replay -> 409 conflict -> restart durability -> Governance outage retry & rollback switch."""
    monkeypatch.setenv("PERSONA_AUTH_MODE", "strict")
    monkeypatch.setenv("PERSONA_JWT_SECRET", PERSONA_SECRET)
    owner, cap_owner, persona_path, cap_path, req_path = _make_persona_and_snapshot(tmp_path)
    monkeypatch.setenv("PERSONA_TOOL_CAPABILITY_REQUEST_STORE_BACKEND", "json")
    monkeypatch.setenv("PERSONA_TOOL_CAPABILITY_REQUEST_STORE_PATH", str(req_path))

    gov_calls: list[dict[str, Any]] = []
    gov_db: dict[str, dict[str, Any]] = {}
    fail_gov = {"down": False}

    def _gov_sender(payload: dict[str, Any]) -> dict[str, Any]:
        gov_calls.append(payload)
        if fail_gov["down"]:
            raise ToolCapabilityRequestError("governance_unavailable", 503)
        did = payload["decision_id"]
        if did not in gov_db:
            gov_db[did] = {
                "decision_id": did,
                "tenant_id": payload["tenant_id"],
                "target_type": payload["target_type"],
                "target_id": payload["target_id"],
                "target_version": payload["target_version"],
                "persona_id": payload["persona_id"],
                "proposal_content_digest": payload["proposal_content_digest"],
                "decision_state": "proposed",
            }
        return gov_db[did]

    tcr_owner = build_tool_capability_request_owner(owner, capability_owner=cap_owner, governance_sender=_gov_sender)
    client = TestClient(create_app(owner=owner, capability_owner=cap_owner, tool_capability_request_owner=tcr_owner))

    body1 = _valid_create_body()
    # 1. First persist -> 201
    r1 = client.post(
        f"/api/personas/{PERSONA_ID}/tool-capability-requests",
        headers=_persona_headers(idempotency_key="idem-replay-1"),
        json=body1,
    )
    assert r1.status_code == 201, r1.text
    rec1 = r1.json()
    assert rec1["idempotent_replay"] is False
    assert len(gov_calls) == 1

    # 2. Same tenant + same key + same content -> 200 idempotent replay (zero extra Governance writes)
    r2 = client.post(
        f"/api/personas/{PERSONA_ID}/tool-capability-requests",
        headers=_persona_headers(idempotency_key="idem-replay-1"),
        json=body1,
    )
    assert r2.status_code == 200, r2.text
    assert r2.json()["request_id"] == rec1["request_id"]
    assert r2.json()["idempotent_replay"] is True
    assert len(gov_calls) == 1

    # 3. Same tenant + same key + DIFFERENT content -> 409 conflict
    body_diff = _valid_create_body(reason="Different request payload under same idempotency key")
    r_conflict = client.post(
        f"/api/personas/{PERSONA_ID}/tool-capability-requests",
        headers=_persona_headers(idempotency_key="idem-replay-1"),
        json=body_diff,
    )
    assert r_conflict.status_code == 409
    assert r_conflict.json()["detail"]["reason"] == "idempotency_key_conflict"

    # 4. Simulated service restart: reload owners from disk into a fresh FastAPI app!
    fresh_owner = PersistentPersonaOwner.from_json_path(persona_path)
    fresh_cap = PersistentCapabilitySnapshotOwner.from_json_path(cap_path)
    fresh_tcr = build_tool_capability_request_owner(fresh_owner, capability_owner=fresh_cap, governance_sender=_gov_sender)
    fresh_client = TestClient(create_app(owner=fresh_owner, capability_owner=fresh_cap, tool_capability_request_owner=fresh_tcr))

    r_get = fresh_client.get(
        f"/api/personas/{PERSONA_ID}/tool-capability-requests/{rec1['request_id']}",
        headers=_persona_headers(roles=["viewer"]),
    )
    assert r_get.status_code == 200
    assert r_get.json()["content_digest"] == rec1["content_digest"]
    assert r_get.json()["governance_decision_id"] == rec1["governance_decision_id"]

    # Replay & conflict still work across restart!
    assert fresh_client.post(
        f"/api/personas/{PERSONA_ID}/tool-capability-requests",
        headers=_persona_headers(idempotency_key="idem-replay-1"),
        json=body1,
    ).status_code == 200
    assert fresh_client.post(
        f"/api/personas/{PERSONA_ID}/tool-capability-requests",
        headers=_persona_headers(idempotency_key="idem-replay-1"),
        json=body_diff,
    ).status_code == 409

    # 5. Governance outage/timeout on initial submit -> 503; retry with same key converges without duplicating!
    fail_gov["down"] = True
    body_retry = _valid_create_body(gap_type="missing_mcp_facade", request_overrides={"requested_operation": "source_events_mcp_read"})
    r_fail = fresh_client.post(
        f"/api/personas/{PERSONA_ID}/tool-capability-requests",
        headers=_persona_headers(idempotency_key="idem-gov-outage"),
        json=body_retry,
    )
    assert r_fail.status_code == 503
    # Even if intake is now disabled (rollback), existing persisted request remains readable AND retryable!
    monkeypatch.setenv("PANTHEON_TOOL_CAPABILITY_REQUEST_INTAKE_ENABLED", "false")
    fail_gov["down"] = False
    r_recovered = fresh_client.post(
        f"/api/personas/{PERSONA_ID}/tool-capability-requests",
        headers=_persona_headers(idempotency_key="idem-gov-outage"),
        json=body_retry,
    )
    assert r_recovered.status_code == 200, r_recovered.text
    assert r_recovered.json()["governance_delivery_status"] == "submitted"
    assert r_recovered.json()["status"] == "under_review"

    # Brand-new intake is rejected with 503 while rollback switch is off, but GET readback works!
    r_disabled = fresh_client.post(
        f"/api/personas/{PERSONA_ID}/tool-capability-requests",
        headers=_persona_headers(idempotency_key="idem-brand-new-blocked"),
        json=_valid_create_body(gap_type="adapter_gap"),
    )
    assert r_disabled.status_code == 503
    assert r_disabled.json()["detail"]["reason"] == "capability_request_intake_disabled"
    r_list = fresh_client.get(
        f"/api/personas/{PERSONA_ID}/tool-capability-requests",
        headers=_persona_headers(roles=["viewer"]),
    )
    assert r_list.status_code == 200 and r_list.json()["count"] == 2


def test_http_governance_sender_get_first_and_409_readback(monkeypatch: pytest.MonkeyPatch):
    """Verify http_tool_capability_governance_sender reads existing decision_id before POSTing and recovers on 409."""
    monkeypatch.setenv("PANTHEON_GOVERNANCE_API_URL", "http://governance.internal")
    monkeypatch.setenv("TOOL_CAPABILITY_PROPOSER_TOKEN", "propose-only-token")
    payload = {"decision_id": "toolcap-abc123", "target_type": "tool_capability_request"}

    # Case A: GET finds existing decision -> zero POSTs!
    seen_methods: list[str] = []

    class _Resp:
        def __init__(self, data: dict[str, Any]):
            self._data = data
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def read(self):
            return json.dumps(self._data).encode("utf-8")

    def _fake_urlopen_existing(req, timeout=10):
        seen_methods.append(req.get_method())
        return _Resp({"decision_id": "toolcap-abc123", "decision_state": "proposed"})

    out = http_tool_capability_governance_sender(payload, urlopen_fn=_fake_urlopen_existing)
    assert out["decision_id"] == "toolcap-abc123"
    assert seen_methods == ["GET"]

    # Case B: GET 404 -> POST 409 race -> GET readback returns canonical decision!
    seen_race: list[str] = []

    def _fake_urlopen_race(req, timeout=10):
        m = req.get_method()
        seen_race.append(m)
        if m == "GET" and len(seen_race) == 1:
            raise HTTPError(req.full_url, 404, "not found", {}, None)
        if m == "POST":
            raise HTTPError(req.full_url, 409, "conflict", {}, None)
        return _Resp({"decision_id": "toolcap-abc123", "decision_state": "proposed"})

    out2 = http_tool_capability_governance_sender(payload, urlopen_fn=_fake_urlopen_race)
    assert out2["decision_id"] == "toolcap-abc123"
    assert seen_race == ["GET", "POST", "GET"]


def test_denied_tenants_roles_purposes_and_forbidden_payloads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Negative security matrix: 401/403/404/422, cross-tenant 404 hiding, denied purposes, forbidden content."""
    monkeypatch.setenv("PERSONA_AUTH_MODE", "strict")
    monkeypatch.setenv("PERSONA_JWT_SECRET", PERSONA_SECRET)
    owner, cap_owner, _, _, req_path = _make_persona_and_snapshot(tmp_path)
    monkeypatch.setenv("PERSONA_TOOL_CAPABILITY_REQUEST_STORE_BACKEND", "json")
    monkeypatch.setenv("PERSONA_TOOL_CAPABILITY_REQUEST_STORE_PATH", str(req_path))

    gov_calls = 0

    def _gov(payload: dict[str, Any]) -> dict[str, Any]:
        nonlocal gov_calls
        gov_calls += 1
        return {
            "decision_id": payload["decision_id"],
            "tenant_id": payload["tenant_id"],
            "target_type": payload["target_type"],
            "target_id": payload["target_id"],
            "target_version": payload["target_version"],
            "persona_id": payload["persona_id"],
            "proposal_content_digest": payload["proposal_content_digest"],
            "decision_state": "proposed",
        }

    tcr_owner = build_tool_capability_request_owner(owner, capability_owner=cap_owner, governance_sender=_gov)
    client = TestClient(create_app(owner=owner, capability_owner=cap_owner, tool_capability_request_owner=tcr_owner))

    # Create one legitimate request for tenant-a first.
    ok = client.post(
        f"/api/personas/{PERSONA_ID}/tool-capability-requests",
        headers=_persona_headers(tenant=TENANT_A, idempotency_key="idem-sec-1"),
        json=_valid_create_body(),
    )
    assert ok.status_code == 201
    req_id = ok.json()["request_id"]
    assert gov_calls == 1

    # 1. Missing auth -> 401
    assert client.get(
        f"/api/personas/{PERSONA_ID}/tool-capability-requests/{req_id}",
        headers={"X-Tenant-Id": TENANT_A},
    ).status_code == 401

    # 2. Viewer role on POST -> 403; operator role without persona.admin -> 403
    assert client.post(
        f"/api/personas/{PERSONA_ID}/tool-capability-requests",
        headers=_persona_headers(roles=["viewer"], idempotency_key="idem-viewer"),
        json=_valid_create_body(),
    ).status_code == 403
    assert client.post(
        f"/api/personas/{PERSONA_ID}/tool-capability-requests",
        headers=_persona_headers(roles=["operator"], idempotency_key="idem-op"),
        json=_valid_create_body(),
    ).status_code == 403

    # 3. Header X-Tenant-Id mismatch with JWT tenant_id -> 403
    assert client.get(
        f"/api/personas/{PERSONA_ID}/tool-capability-requests/{req_id}",
        headers=_persona_headers(tenant=TENANT_A, header_tenant=TENANT_B, roles=["viewer"]),
    ).status_code == 403

    # 4. Cross-tenant caller (valid tenant-b token) -> 404 hiding existence on POST, GET, LIST!
    assert client.post(
        f"/api/personas/{PERSONA_ID}/tool-capability-requests",
        headers=_persona_headers(tenant=TENANT_B, idempotency_key="idem-cross-tenant"),
        json=_valid_create_body(),
    ).status_code == 404
    assert client.get(
        f"/api/personas/{PERSONA_ID}/tool-capability-requests/{req_id}",
        headers=_persona_headers(tenant=TENANT_B, roles=["viewer"]),
    ).status_code == 404
    assert client.get(
        f"/api/personas/{PERSONA_ID}/tool-capability-requests",
        headers=_persona_headers(tenant=TENANT_B, roles=["viewer"]),
    ).status_code == 404

    # 5. Denied purposes -> 403
    for bad_purpose in ("consultation", "panel_interpretation", "research_readonly", "research_child"):
        r = client.post(
            f"/api/personas/{PERSONA_ID}/tool-capability-requests",
            headers=_persona_headers(idempotency_key=f"idem-purpose-{bad_purpose}"),
            json=_valid_create_body(run_purpose=bad_purpose),
        )
        assert r.status_code == 403, (bad_purpose, r.text)
        assert r.json()["detail"]["reason"] == "purpose_not_allowed"

    # Consultable persona cannot submit tool capability requests -> 403
    r_consult = client.post(
        f"/api/personas/{CONSULT_PERSONA_ID}/tool-capability-requests",
        headers=_persona_headers(idempotency_key="idem-consult-persona"),
        json=_valid_create_body(snapshot_id=None),
    )
    assert r_consult.status_code == 403

    # 6. Missing Idempotency-Key -> 422
    assert client.post(
        f"/api/personas/{PERSONA_ID}/tool-capability-requests",
        headers=_persona_headers(idempotency_key=None),
        json=_valid_create_body(),
    ).status_code == 422

    # 7. Forbidden content payloads -> 422 (zero Governance writes!)
    forbidden_cases = [
        ("invalid_gap_type", {"capability_gap_type": "invented_gap_type"}),
        ("shell_install", {"why_existing_insufficient": "Run pip install foo-tool to add data"}),
        ("curl_cmd", {"expected_input": "curl -s http://internal/api"}),
        ("arbitrary_url", {"why_existing_insufficient": "Fetch from https://evil.example/data"}),
        ("raw_secret", {"expected_input": "Pass Bearer eyJhbGciOiJIUzI1NiJ9.secret.sig"}),
        ("trading_order", {"requested_operation": "place_order_live"}),
        ("capital_binding", {"requested_operation": "capital_pool_rebalance"}),
        ("runtime_binding", {"requested_operation": "runtime_binding_update"}),
        ("shell_op", {"requested_operation": "shell_exec_command"}),
        ("admin_tag", {"capability_tags": ["admin_override"]}),
        ("profile_patch_text", {"why_existing_insufficient": "Apply profile_patch to allowed_tools"}),
        ("live_write", {"read_write_behavior": "live_write"}),
    ]
    for label, overrides in forbidden_cases:
        r = client.post(
            f"/api/personas/{PERSONA_ID}/tool-capability-requests",
            headers=_persona_headers(idempotency_key=f"idem-forbid-{label}"),
            json=_valid_create_body(request_overrides=overrides),
        )
        assert r.status_code == 422, (label, r.status_code, r.text)

    # Extra/spoofed tenant_id in body -> 422 (extra="forbid")
    spoof = {**_valid_create_body(), "tenant_id": TENANT_B}
    assert client.post(
        f"/api/personas/{PERSONA_ID}/tool-capability-requests",
        headers=_persona_headers(idempotency_key="idem-spoof-body"),
        json=spoof,
    ).status_code == 422

    # Untrusted identity fields in raw broker proposal parameters -> ValueError
    for spoof_key in ("tenant_id", "persona_id", "actor_id", "decision_id", "profile_revision"):
        with pytest.raises(ValueError, match="untrusted_identity_field"):
            validate_tool_capability_proposal_parameters({**_valid_request_params(), spoof_key: "spoofed"})

    # Zero extra Governance calls were made by any rejected request!
    assert gov_calls == 1


def test_storage_cap_pruning_and_fail_closed_429(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Verify bounded per-persona cap prunes expired terminal rows and fails closed with 429 on active overflow."""
    monkeypatch.setenv("PERSONA_AUTH_MODE", "strict")
    monkeypatch.setenv("PERSONA_JWT_SECRET", PERSONA_SECRET)
    owner, cap_owner, _, _, req_path = _make_persona_and_snapshot(tmp_path)
    from services.foundation.reliable_delivery import AtomicJsonRecordStore

    now_box = [datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)]
    records = AtomicJsonRecordStore(req_path)
    tcr_owner = PersistentToolCapabilityRequestOwner(
        records,
        owner,
        capability_owner=cap_owner,
        governance_sender=lambda p: {
            "decision_id": p["decision_id"],
            "tenant_id": p["tenant_id"],
            "target_type": p["target_type"],
            "target_id": p["target_id"],
            "target_version": p["target_version"],
            "persona_id": p["persona_id"],
            "proposal_content_digest": p["proposal_content_digest"],
            "decision_state": "proposed",
        },
        now=lambda: now_box[0],
        max_per_persona=2,
        max_total=5,
    )
    body = CreateToolCapabilityRequestBody.model_validate(_valid_create_body())
    rec1, _ = tcr_owner.submit(persona_id=PERSONA_ID, tenant_id=TENANT_A, body=body, idempotency_key="k1", actor_id="a")
    rec2, _ = tcr_owner.submit(persona_id=PERSONA_ID, tenant_id=TENANT_A, body=body, idempotency_key="k2", actor_id="a")
    # 3rd active request exceeds max_per_persona=2 -> 429 fail closed!
    with pytest.raises(ToolCapabilityRequestError) as exc_info:
        tcr_owner.submit(persona_id=PERSONA_ID, tenant_id=TENANT_A, body=body, idempotency_key="k3", actor_id="a")
    assert exc_info.value.status_code == 429

    # Mark rec1 terminal and advance clock past 90-day retention -> pruned on next submit!
    raw1 = records.get(rec1["request_id"])
    assert records.compare_and_set(rec1["request_id"], raw1, {**raw1, "status": "declined"})[0]
    now_box[0] = now_box[0] + timedelta(days=91)
    rec3, created = tcr_owner.submit(persona_id=PERSONA_ID, tenant_id=TENANT_A, body=body, idempotency_key="k3", actor_id="a")
    assert created is True and rec3["request_id"] != rec2["request_id"]
    assert records.get(rec1["request_id"]) is None


def test_deployed_control_plane_mount_exposes_tool_capability_request_routes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Verify services/control-plane/persona/main.py automatically serves the new P1-A routes."""
    monkeypatch.setenv("PERSONA_AUTH_MODE", "strict")
    monkeypatch.setenv("PERSONA_JWT_SECRET", PERSONA_SECRET)
    owner, cap_owner, _, cap_path, req_path = _make_persona_and_snapshot(tmp_path)
    monkeypatch.setenv("PERSONA_CAPABILITY_STORE_BACKEND", "json")
    monkeypatch.setenv("PERSONA_CAPABILITY_STORE_PATH", str(cap_path))
    monkeypatch.setenv("PERSONA_TOOL_CAPABILITY_REQUEST_STORE_BACKEND", "json")
    monkeypatch.setenv("PERSONA_TOOL_CAPABILITY_REQUEST_STORE_PATH", str(req_path))

    import services.persona.write_owner as write_owner

    monkeypatch.setattr(write_owner, "build_persona_owner", lambda: owner)
    path = Path(__file__).resolve().parents[1] / "control-plane" / "persona" / "main.py"
    monkeypatch.syspath_prepend(str(path.parent))
    name = "persona_tcr_deployed_mount_test"
    spec = importlib.util.spec_from_file_location(name, path)
    service = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, service)
    spec.loader.exec_module(service)
    client = TestClient(service.app)
    r = client.get(
        f"/api/personas/{PERSONA_ID}/tool-capability-requests",
        headers=_persona_headers(roles=["viewer"]),
    )
    assert r.status_code == 200, r.text
    assert r.json() == {"requests": [], "count": 0}


def test_readonly_acceptance_probe_verifies_matching_and_rejects_mismatched_readback():
    import importlib.machinery

    probe_path = Path(__file__).resolve().parents[2] / "acceptance" / "probes" / "persona-tool-capability-request-readback"
    loader = importlib.machinery.SourceFileLoader("p1a_readonly_probe_under_test", str(probe_path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    probe = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    loader.exec_module(probe)

    digest = "a" * 64
    owner_rec = {
        "request_id": "tcr-111",
        "version": 1,
        "tenant_id": TENANT_A,
        "persona_id": PERSONA_ID,
        "run_purpose": "daily_cycle",
        "content_digest": digest,
        "status": "under_review",
        "profile_changed": False,
        "governance_decision_id": "toolcap-111",
        "request": {"capability_gap_type": "source_or_entitlement_gap"},
    }
    gov_rec = {
        "decision_id": "toolcap-111",
        "tenant_id": TENANT_A,
        "target_type": "tool_capability_request",
        "target_id": "tcr-111",
        "target_version": "1",
        "persona_id": PERSONA_ID,
        "proposal_content_digest": digest,
        "decision_state": "proposed",
        "decision": None,
    }
    ok = probe.verify_readback(
        persona_get=lambda path: owner_rec,
        governance_get=lambda path: gov_rec,
        tenant_id=TENANT_A,
        persona_id=PERSONA_ID,
        request_id="tcr-111",
    )
    assert ok["passed"] is True and ok["failures"] == []

    bad = probe.verify_readback(
        persona_get=lambda path: {**owner_rec, "profile_changed": True},
        governance_get=lambda path: {**gov_rec, "proposal_content_digest": "b" * 64},
        tenant_id=TENANT_A,
        persona_id=PERSONA_ID,
        request_id="tcr-111",
    )
    assert bad["passed"] is False
    assert "governance_digest_mismatch" in bad["failures"]
    assert "profile_changed_before_approval" in bad["failures"]


def test_readonly_acceptance_probe_skips_with_77_when_env_incomplete(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    import importlib.machinery

    for var in (
        "PANTHEON_PERSONA_API_URL",
        "PANTHEON_PERSONA_READ_TOKEN",
        "PANTHEON_GOVERNANCE_API_URL",
        "PANTHEON_GOVERNANCE_READ_TOKEN",
        "PANTHEON_PROBE_TENANT_ID",
        "PANTHEON_PROBE_PERSONA_ID",
        "PANTHEON_PROBE_REQUEST_ID",
    ):
        monkeypatch.delenv(var, raising=False)

    probe_path = Path(__file__).resolve().parents[2] / "acceptance" / "probes" / "persona-tool-capability-request-readback"
    loader = importlib.machinery.SourceFileLoader("p1a_readonly_probe_skip_test", str(probe_path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    probe = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    loader.exec_module(probe)

    rc = probe.main()
    assert rc == 77
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "skipped"
    assert payload["reason"] == "probe_env_incomplete"
    assert "PANTHEON_PERSONA_READ_TOKEN" in payload["missing_env"]


def test_r3_p1a_structured_action_filter_retry_timeout_alignment_and_manifest_truth(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """R3/R5: P1-A structured action filter allows order_book/order_flow/broker_branch/capital_flows
    while blocking submit_trade/execution actions; retries stranded pending Governance rows;
    aligns timeouts; and P1-A manifest truthfully records reviewer Antigravity2."""
    from services.foundation.reliable_delivery import AtomicJsonRecordStore
    from services.persona.tool_capability_requests import (
        GOVERNANCE_DELIVERY_TOTAL_TIMEOUT_SECONDS,
        is_forbidden_capability_identifier,
    )

    # 1. Positive research capabilities MUST be allowed.
    for safe_op in (
        "order_book",
        "order_flow",
        "broker_branch",
        "capital_flows",
        "twse_order_book_imbalance_read",
        "broker_branch_net_flow_daily",
        "institutional_capital_flows_read",
    ):
        assert is_forbidden_capability_identifier(safe_op) is False, safe_op
        parsed = validate_tool_capability_proposal_parameters(
            _valid_request_params(requested_operation=safe_op, capability_tags=[safe_op], data_classes=[safe_op])
        )
        assert parsed.requested_operation == safe_op

    # 2. Execution / trading / capital-mutation / OpenClaw admin actions MUST be refused.
    for bad_op in (
        "submit_trade",
        "place_order",
        "cancel_order",
        "execute_order",
        "send_order",
        "order_execution",
        "trade_execution",
        "broker_order",
        "capital_pool_rebalance",
        "capital_transfer",
        "submitTrade",
        "placeOrder",
        "gateway",
        "nodes",
        "sessions_send",
        "canvas",
        "group:runtime",
    ):
        assert is_forbidden_capability_identifier(bad_op) is True, bad_op
        with pytest.raises(ValueError, match="forbidden_capability_surface"):
            validate_tool_capability_proposal_parameters(_valid_request_params(requested_operation=bad_op))

    # 3. Stranded pending Governance deliveries recover via retry_pending_governance_deliveries & HTTP route.
    persona_owner, cap_owner, _, _, req_path = _make_persona_and_snapshot(tmp_path)
    gov_available = {"up": False, "calls": 0}

    def flaky_gov_sender(payload: dict[str, Any]) -> dict[str, Any]:
        gov_available["calls"] += 1
        if not gov_available["up"]:
            raise ToolCapabilityRequestError("governance_unavailable", 503)
        return {
            "decision_id": payload["decision_id"],
            "tenant_id": payload["tenant_id"],
            "target_type": payload["target_type"],
            "target_id": payload["target_id"],
            "target_version": payload["target_version"],
            "persona_id": payload["persona_id"],
            "proposal_content_digest": payload["proposal_content_digest"],
            "decision_state": "proposed",
        }

    req_owner = PersistentToolCapabilityRequestOwner(
        AtomicJsonRecordStore(tmp_path / "tcr-r3.json"),
        persona_owner,
        capability_owner=cap_owner,
        governance_sender=flaky_gov_sender,
    )
    body = CreateToolCapabilityRequestBody.model_validate(
        _valid_create_body(request_overrides={"requested_operation": "twse_order_book_imbalance_read"})
    )
    with pytest.raises(ToolCapabilityRequestError) as exc_info:
        req_owner.submit(
            persona_id=PERSONA_ID,
            tenant_id=TENANT_A,
            body=body,
            idempotency_key="r3-pending-retry-1",
            actor_id="persona-cycle-controller",
        )
    assert exc_info.value.status_code == 503
    listed_before = req_owner.list_for_persona(persona_id=PERSONA_ID, tenant_id=TENANT_A)
    assert len(listed_before) == 1
    assert listed_before[0]["governance_delivery_status"] == "pending"

    # Governance comes back online -> bounded retry drains stranded pending row cleanly.
    gov_available["up"] = True
    retry_out = req_owner.retry_pending_governance_deliveries(
        persona_id=PERSONA_ID,
        tenant_id=TENANT_A,
        actor_id="persona-cycle-controller",
    )
    assert retry_out["attempted"] == 1
    assert retry_out["delivered"] == 1
    assert retry_out["still_pending"] == 0
    listed_after = req_owner.list_for_persona(persona_id=PERSONA_ID, tenant_id=TENANT_A)
    assert listed_after[0]["governance_delivery_status"] == "submitted"
    assert listed_after[0]["status"] == "under_review"

    # 4. Timeout alignment: owner total Governance delivery timeout is strictly < controller's 20s HTTP timeout.
    assert GOVERNANCE_DELIVERY_TOTAL_TIMEOUT_SECONDS < 20.0
    observed_timeouts: list[float] = []

    class _FakeResp:
        def __init__(self, obj: dict[str, Any]) -> None:
            self._raw = json.dumps(obj).encode("utf-8")

        def read(self) -> bytes:
            return self._raw

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def _recording_urlopen(req, timeout=None):
        observed_timeouts.append(float(timeout))
        if req.get_method() == "GET":
            raise HTTPError(req.full_url, 404, "Not Found", hdrs=None, fp=None)
        return _FakeResp({"decision_id": "toolcap-to-1", "decision_state": "proposed"})

    monkeypatch.setenv("PANTHEON_GOVERNANCE_API_URL", "http://gov.local")
    monkeypatch.setenv("TOOL_CAPABILITY_PROPOSER_TOKEN", "tok-test")
    http_tool_capability_governance_sender(
        {"decision_id": "toolcap-to-1"},
        urlopen_fn=_recording_urlopen,
        step_timeout_seconds=4.0,
        total_timeout_seconds=12.0,
    )
    assert observed_timeouts and all(t <= 4.0 for t in observed_timeouts)

    # 5. R5: P1-A manifest truthfully records reviewer Antigravity2 (not Claude).
    manifest_path = Path(__file__).resolve().parents[2] / "docs" / "deployment" / "evidence" / "PERSONA-TOOL-P1-A-20261201" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["owner"] == "Antigravity"
    assert manifest["reviewer"] == "Antigravity2"
    assert "Antigravity2" in manifest["review_independence_note"]


def test_r4_p1a_tenant_cap_isolation_cross_cycle_dedup_and_real_terminal_transitions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC3 (R4 P1-A): Per-tenant cap isolates tenants, cross-cycle dedup prevents duplicate open Governance rows,
    and real terminal transitions (declined/rejected/expired/revoked) + 30d expiry work end-to-end."""
    from services.foundation.reliable_delivery import AtomicJsonRecordStore

    monkeypatch.setenv("PERSONA_AUTH_MODE", "strict")
    monkeypatch.setenv("PERSONA_JWT_SECRET", PERSONA_SECRET)
    owner, cap_owner, _, _, _ = _make_persona_and_snapshot(tmp_path)
    owner.create(
        CreatePersonaRequest(
            actor_id="owner-actor",
            persona_id="persona-tenant-b",
            name="Tenant B Persona",
            mandate="TW equity",
            tenant_id=TENANT_B,
        )
    )
    raw_tb = owner._records.get("persona-tenant-b")
    assert owner._records.compare_and_set("persona-tenant-b", raw_tb, {**raw_tb, "lifecycle_state": "paper_owner"})[0]
    cap_owner.upsert(
        UpsertCapabilitySnapshotRequest(
            snapshot_id="snap-tenant-b-1",
            persona_id="persona-tenant-b",
            actor_id="owner-actor",
            generated_at="2026-12-08T00:00:00Z",
            effective_tools=["persona_capability_snapshot"],
            effective_skills=[],
            capabilities=["research_read"],
            restrictions=[],
            source_refs=["persona-svc:snap-tenant-b-1"],
            metadata={
                "tenant_id": TENANT_B,
                "run_purpose": "daily_cycle",
                "profile_revision": PROFILE_REV,
                "access_status": "active",
            },
        )
    )

    gov_calls: list[dict[str, Any]] = []
    now_box = [datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)]

    def _gov(payload: dict[str, Any]) -> dict[str, Any]:
        gov_calls.append(payload)
        return {
            "decision_id": payload["decision_id"],
            "tenant_id": payload["tenant_id"],
            "target_type": payload["target_type"],
            "target_id": payload["target_id"],
            "target_version": payload["target_version"],
            "persona_id": payload["persona_id"],
            "proposal_content_digest": payload["proposal_content_digest"],
            "decision_state": "proposed",
        }

    records = AtomicJsonRecordStore(tmp_path / "tcr-r4.json")
    tcr_owner = PersistentToolCapabilityRequestOwner(
        records,
        owner,
        capability_owner=cap_owner,
        governance_sender=_gov,
        now=lambda: now_box[0],
        max_per_persona=10,
        max_per_tenant=2,
        max_total=10,
    )
    client = TestClient(create_app(owner=owner, capability_owner=cap_owner, tool_capability_request_owner=tcr_owner))

    # 1. Cross-cycle dedup: same normalized capability gap across DIFFERENT Idempotency-Key / packet_id / run_ref
    #    reuses the existing open request with 0 extra Governance rows!
    r1 = client.post(
        f"/api/personas/{PERSONA_ID}/tool-capability-requests",
        headers=_persona_headers(tenant=TENANT_A, idempotency_key="r4-cycle-1"),
        json=_valid_create_body(request_overrides={"requested_operation": "broker_branch_net_flow"}),
    )
    assert r1.status_code == 201, r1.text
    req1_id = r1.json()["request_id"]
    assert len(gov_calls) == 1

    r1_dup = client.post(
        f"/api/personas/{PERSONA_ID}/tool-capability-requests",
        headers=_persona_headers(tenant=TENANT_A, idempotency_key="r4-cycle-2"),
        json={
            **_valid_create_body(request_overrides={"requested_operation": "broker_branch_net_flow"}),
            "packet_id": "pkt-day-2",
            "run_ref": "run-day-2",
        },
    )
    assert r1_dup.status_code == 200, r1_dup.text
    assert r1_dup.json()["request_id"] == req1_id
    assert r1_dup.json().get("deduplicated_existing") is True or r1_dup.json().get("idempotent_replay") is True
    assert len(gov_calls) == 1  # Zero duplicate Governance rows!

    # 2. Per-tenant cap isolation: fill tenant-a to cap=2 -> 3rd distinct op fails 429 tenant_cap_reached,
    #    while tenant-b still submits cleanly!
    r2 = client.post(
        f"/api/personas/{PERSONA_ID}/tool-capability-requests",
        headers=_persona_headers(tenant=TENANT_A, idempotency_key="r4-op-2"),
        json=_valid_create_body(request_overrides={"requested_operation": "order_book_imbalance_read"}),
    )
    assert r2.status_code == 201, r2.text
    req2_id = r2.json()["request_id"]

    r3_capped = client.post(
        f"/api/personas/{PERSONA_ID}/tool-capability-requests",
        headers=_persona_headers(tenant=TENANT_A, idempotency_key="r4-op-3"),
        json=_valid_create_body(request_overrides={"requested_operation": "capital_flows_daily_read"}),
    )
    assert r3_capped.status_code == 429
    assert r3_capped.json()["detail"]["reason"] == "tool_capability_request_tenant_cap_reached"

    rb = client.post(
        "/api/personas/persona-tenant-b/tool-capability-requests",
        headers=_persona_headers(tenant=TENANT_B, idempotency_key="r4-tb-1"),
        json=_valid_create_body(snapshot_id="snap-tenant-b-1", request_overrides={"requested_operation": "capital_flows_daily_read"}),
    )
    assert rb.status_code == 201, rb.text

    # 3. Real terminal status transitions via HTTP route + reconcile_terminal_statuses + 30d expiry!
    decline = client.post(
        f"/api/personas/{PERSONA_ID}/tool-capability-requests/{req1_id}/status",
        headers=_persona_headers(tenant=TENANT_A),
        json={"status": "declined", "reason": "not needed after P0-C v3"},
    )
    assert decline.status_code == 200, decline.text
    assert decline.json()["status"] == "declined"

    # Reconcile Governance rejected status on req2_id -> sets real terminal status='rejected'.
    rec_out = tcr_owner.reconcile_terminal_statuses(
        persona_id=PERSONA_ID,
        tenant_id=TENANT_A,
        governance_reader=lambda did: {"decision_id": did, "decision_state": "rejected"},
    )
    assert rec_out["transitioned"] == {req2_id: "rejected"}
    assert tcr_owner.get(persona_id=PERSONA_ID, tenant_id=TENANT_A, request_id=req2_id)["status"] == "rejected"

    # Advance 31 days -> tenant-b open request expires via expire_overdue_requests!
    now_box[0] = now_box[0] + timedelta(days=31)
    exp_ids = tcr_owner.expire_overdue_requests(tenant_id=TENANT_B)
    assert exp_ids == [rb.json()["request_id"]]
    assert tcr_owner.get(persona_id="persona-tenant-b", tenant_id=TENANT_B, request_id=rb.json()["request_id"])["status"] == "expired"

    # Advance past 90-day terminal retention -> tenant-a terminal rows prune and allow a fresh submission!
    now_box[0] = now_box[0] + timedelta(days=95)
    r_after_prune = client.post(
        f"/api/personas/{PERSONA_ID}/tool-capability-requests",
        headers=_persona_headers(tenant=TENANT_A, idempotency_key="r4-after-prune"),
        json=_valid_create_body(request_overrides={"requested_operation": "broker_branch_net_flow"}),
    )
    assert r_after_prune.status_code == 201, r_after_prune.text
    assert records.get(req1_id) is None and records.get(req2_id) is None



def test_record_engineering_sync_never_relabels_one_terminal_state_as_another():
    from services.persona.tool_capability_requests import PersistentToolCapabilityRequestOwner

    store = PersistentToolCapabilityRequestOwner.__new__(PersistentToolCapabilityRequestOwner)
    calls = []
    for current_status in ("declined", "rejected", "expired"):
        current = {"status": current_status, "content_digest": "d", "persona_summary": None}
        store.get = lambda **k: current  # type: ignore[method-assign]
        store.record_apply_transition = lambda **k: calls.append(k)  # type: ignore[method-assign]
        out = store.record_engineering_sync(persona_id="p", tenant_id="t", request_id="r", status="revoked",
                                            content_digest="d", actor_id="a")
        assert out is current
    assert calls == []


def test_r1_p1a_engineering_gap_compatibility_across_validator_broker_controller_http_and_legacy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Engineering gap inputs must match DEV-A intake preconditions pre-submission while preserving
    valid combos, all four non-engineering gap types, and legacy stored record read/revoke access."""
    from services.foundation.reliable_delivery import AtomicJsonRecordStore

    monkeypatch.setenv("PERSONA_AUTH_MODE", "strict")
    monkeypatch.setenv("PERSONA_JWT_SECRET", PERSONA_SECRET)
    owner, cap_owner, _, _, req_path = _make_persona_and_snapshot(tmp_path)
    monkeypatch.setenv("PERSONA_TOOL_CAPABILITY_REQUEST_STORE_BACKEND", "json")
    monkeypatch.setenv("PERSONA_TOOL_CAPABILITY_REQUEST_STORE_PATH", str(req_path))

    before_persona = owner.get(PERSONA_ID).model_dump(mode="json")
    gov_calls: list[dict[str, Any]] = []

    def _gov(payload: dict[str, Any]) -> dict[str, Any]:
        gov_calls.append(payload)
        return {
            "decision_id": payload["decision_id"],
            "tenant_id": payload["tenant_id"],
            "target_type": payload["target_type"],
            "target_id": payload["target_id"],
            "target_version": payload["target_version"],
            "persona_id": payload["persona_id"],
            "proposal_content_digest": payload["proposal_content_digest"],
            "decision_state": "proposed",
        }

    records = AtomicJsonRecordStore(req_path)
    tcr_owner = PersistentToolCapabilityRequestOwner(
        records,
        owner,
        capability_owner=cap_owner,
        governance_sender=_gov,
    )
    client = TestClient(create_app(owner=owner, capability_owner=cap_owner, tool_capability_request_owner=tcr_owner))

    # Real Broker setup (with own-bank recall completed so only parameter validation decides).
    agent_entry = {
        "id": PERSONA_ID,
        "persona_id": PERSONA_ID,
        "tenant_id": TENANT_A,
        "tools": copy.deepcopy(PERSONA_AGENT_TOOL_PROFILE),
    }
    broker = PersonaToolBroker(
        BrokerConfig(enabled=True, token="broker-r1-secret", state_path=str(tmp_path / "broker-r1.sqlite3")),
        agent_lookup=lambda aid: agent_entry if aid == PERSONA_ID else None,
        memory_get=lambda path, params, **kw: {
            "hits": [{"type": "persona", "source_id": "pmem-1", "canonical_ref": "persona:pmem-1", "text": "prior"}]
        },
        capability_get=lambda pid, **kw: {
            "status": "allowed",
            "executable": True,
            "persona_id": pid,
            "snapshot_id": "snap-alpha-1",
            "profile_revision": PROFILE_REV,
            "effective_tools": ["read", PERSONA_MEMORY_RECALL_TOOL, PERSONA_CAPABILITY_SNAPSHOT_TOOL, PERSONA_PROPOSAL_TOOL],
            "source_refs": ["persona-svc:snap-alpha-1"],
        },
    )
    run = broker.register_run(
        PERSONA_ID,
        PURPOSE_DAILY_CYCLE,
        "sess-r1-compat",
        tenant_id=TENANT_A,
        snapshot_id="snap-alpha-1",
        profile_revision=PROFILE_REV,
    )
    session_key = f"agent:{PERSONA_ID}:openai-user:sess-r1-compat"
    hdr_auth = "Bearer broker-r1-secret"
    recall_body = {
        "tool": PERSONA_MEMORY_RECALL_TOOL,
        "agent_id": PERSONA_ID,
        "run_id": "run-r1-compat",
        "session_key": session_key,
        "tool_call_id": "tc-recall",
        "params": {"query": "tools", "bank": "own"},
    }
    assert broker.handle(authorization=hdr_auth, authorize_only=True, body=recall_body).status_code == 200
    recall_res = broker.handle(authorization=hdr_auth, authorize_only=False, body=recall_body)
    assert recall_res.status_code == 200

    # Real Controller setup with a sentinel owner that would fail if any rejected case reached HTTP/Governance.
    controller_owners = CycleOwners(owner, pool_store=None, env={})
    controller_http_calls: list[Any] = []
    controller_owners.submit_tool_capability_request = lambda *a, **kw: controller_http_calls.append((a, kw)) or {}  # type: ignore[method-assign]
    controller = PersonaCycleController(
        registrar=None,  # type: ignore[arg-type]
        owners=controller_owners,
        store_path=tmp_path / "ooda_r1_compat.jsonl",
    )
    persona_dict = owner.get(PERSONA_ID).model_dump(mode="json")

    def _base_params(gap_type: str, op: str, **overrides: Any) -> dict[str, Any]:
        params = _valid_request_params(
            gap_type,
            requested_operation=op,
            existing_adapter_ref=None,
            underlying_oss_candidate=None,
            snapshot_id="snap-alpha-1",
        )
        params.update(overrides)
        return params

    def _broker_submit(call_id: str, params: dict[str, Any]):
        body = {
            "tool": PERSONA_PROPOSAL_TOOL,
            "agent_id": PERSONA_ID,
            "run_id": "run-r1-compat",
            "session_key": session_key,
            "tool_call_id": call_id,
            "params": {
                "kind": "tool_capability_request",
                "reason": "Bounded research tool gap",
                "evidence_refs": ["persona:pmem-1", "capability_snapshot:snap-alpha-1"],
                "case_file_item_ids": ["facts:pool_shortfall:p-alpha"],
                "parameters": params,
            },
        }
        auth = broker.handle(authorization=hdr_auth, authorize_only=True, body=body)
        if auth.status_code != 200:
            return auth
        return broker.handle(authorization=hdr_auth, authorize_only=False, body=body)

    def _controller_submit(params: dict[str, Any], idx: int) -> dict[str, Any]:
        proposal = SimpleNamespace(
            kind="tool_capability_request",
            reason="Bounded research tool gap",
            evidence_refs=["persona:pmem-1"],
            case_file_item_ids=["facts:pool_shortfall:p-alpha"],
            parameters=params,
        )
        return controller._execute_tool_capability_request(
            persona_dict,
            {"persona_id": PERSONA_ID, "tenant_id": TENANT_A},
            {"packet_id": "pkt-r1-compat"},
            proposal,
            idx,
            {"case_file_id": "cf-r1-compat"},
            {"run_ref": run["run_ref"], "snapshot_id": "snap-alpha-1", "profile_revision": PROFILE_REV},
        )

    incompatible_cases = [
        (
            "adapter_gap_missing_both",
            _base_params("adapter_gap", "compat.adapter_missing_both"),
            ["adapter_gap_requires_existing_adapter_or_oss_ref"],
        ),
        (
            "missing_mcp_facade_missing_both",
            _base_params("missing_mcp_facade", "compat.mcp_missing_both"),
            ["missing_mcp_facade_requires_existing_oss_or_adapter_ref"],
        ),
        (
            "underlying_oss_gap_no_alternatives",
            _base_params("underlying_oss_gap", "compat.oss_no_alt", alternatives=[], acceptance_cases=["pos: ok", "neg: fail"]),
            ["underlying_oss_gap_requires_evaluated_alternatives"],
        ),
        (
            "underlying_oss_gap_one_case",
            _base_params("underlying_oss_gap", "compat.oss_one_case", alternatives=["checked OSS"], acceptance_cases=["only one"]),
            ["underlying_oss_gap_requires_positive_and_negative_acceptance_cases"],
        ),
        (
            "underlying_oss_gap_missing_both",
            _base_params("underlying_oss_gap", "compat.oss_missing_both", alternatives=[], acceptance_cases=["only one"]),
            [
                "underlying_oss_gap_requires_evaluated_alternatives",
                "underlying_oss_gap_requires_positive_and_negative_acceptance_cases",
            ],
        ),
    ]

    for idx, (label, params, expected_errors) in enumerate(incompatible_cases):
        with pytest.raises(ValueError) as exc_info:
            validate_tool_capability_proposal_parameters(params)
        for code in expected_errors:
            assert code in str(exc_info.value), (label, code, str(exc_info.value))

        b_res = _broker_submit(f"tc-bad-{idx}", params)
        assert b_res.status_code == 422, (label, b_res.body)
        assert b_res.body["reason"] == "invalid_parameters"
        for code in expected_errors:
            assert code in b_res.body["message"], (label, code, b_res.body)

        c_res = _controller_submit(params, idx)
        assert c_res["status"] == "rejected", (label, c_res)
        for code in expected_errors:
            assert code in c_res["reason"], (label, code, c_res)

        h_res = client.post(
            f"/api/personas/{PERSONA_ID}/tool-capability-requests",
            headers=_persona_headers(idempotency_key=f"idem-bad-{label}"),
            json=_valid_create_body(gap_type=params["capability_gap_type"], request_overrides=params),
        )
        assert h_res.status_code == 422, (label, h_res.status_code, h_res.text)
        for code in expected_errors:
            assert code in h_res.text, (label, code, h_res.text)

    # Zero bad requests reached Broker record, Controller HTTP sink, owner store, or Governance.
    assert (broker.run_record(run["run_ref"]) or {}).get("proposals", []) == []
    assert controller_http_calls == []
    assert records.list_all() == []
    assert gov_calls == []

    # 5 valid engineering combos + 4 non-engineering gap types (without refs/alternatives & with 1 acceptance case).
    valid_cases = [
        ("missing_mcp_facade_adapter_only", _base_params("missing_mcp_facade", "compat.mcp_adapter", existing_adapter_ref="services/research/adapters/statsmodels_adapter.py")),
        ("missing_mcp_facade_oss_only", _base_params("missing_mcp_facade", "compat.mcp_oss", underlying_oss_candidate="statsmodels")),
        ("adapter_gap_adapter_only", _base_params("adapter_gap", "compat.adapter_adapter", existing_adapter_ref="services/research/adapters/statsmodels_adapter.py")),
        ("adapter_gap_oss_only", _base_params("adapter_gap", "compat.adapter_oss", underlying_oss_candidate="statsmodels")),
        ("underlying_oss_gap_complete_no_refs", _base_params("underlying_oss_gap", "compat.oss_complete", alternatives=["checked existing OSS"], acceptance_cases=["pos: ok", "neg: fail"])),
        ("noneng_existing_tool_permission", _base_params("existing_tool_permission", "compat.noneng_perm", alternatives=[], acceptance_cases=["single case"])),
        ("noneng_worker_activation", _base_params("worker_activation", "compat.noneng_worker", alternatives=[], acceptance_cases=["single case"])),
        ("noneng_source_or_entitlement_gap", _base_params("source_or_entitlement_gap", "compat.noneng_source", alternatives=[], acceptance_cases=["single case"])),
        ("noneng_one_off_research_compute", _base_params("one_off_research_compute", "compat.noneng_oneoff", alternatives=[], acceptance_cases=["single case"])),
    ]

    for idx, (label, params) in enumerate(valid_cases):
        parsed = validate_tool_capability_proposal_parameters(params)
        assert parsed.capability_gap_type == params["capability_gap_type"]
        b_ok = _broker_submit(f"tc-ok-{idx}", params)
        assert b_ok.status_code == 200 and b_ok.body["result"]["recorded"] is True and b_ok.body["result"]["applied"] is False, (label, b_ok.body)
        h_ok = client.post(
            f"/api/personas/{PERSONA_ID}/tool-capability-requests",
            headers=_persona_headers(idempotency_key=f"idem-ok-{label}"),
            json=_valid_create_body(gap_type=params["capability_gap_type"], request_overrides=params),
        )
        assert h_ok.status_code == 201, (label, h_ok.status_code, h_ok.text)
        assert h_ok.json()["profile_changed"] is False

    assert len((broker.run_record(run["run_ref"]) or {}).get("proposals", [])) == len(valid_cases)
    assert len(gov_calls) == len(valid_cases)

    # Controller accepts valid parameters (reaches owners.submit_tool_capability_request once per valid case).
    for idx, (label, params) in enumerate(valid_cases):
        controller_owners.submit_tool_capability_request = lambda *a, **kw: {  # type: ignore[method-assign]
            "persona_id": PERSONA_ID,
            "tenant_id": TENANT_A,
            "request_id": f"tcr-ctrl-{idx}",
            "governance_decision_id": f"toolcap-ctrl-{idx}",
            "content_digest": "c" * 64,
            "profile_changed": False,
        }
        c_ok = _controller_submit(params, idx)
        assert c_ok["status"] == "capability_request_recorded", (label, c_ok)
        assert c_ok["profile_changed"] is False

    # Legacy incompatible stored records remain readable (unmodified), cross-tenant hidden (404), and revocable.
    for legacy_id, legacy_gap in (("tcr-legacy-adapter-001", "adapter_gap"), ("tcr-legacy-mcp-001", "missing_mcp_facade")):
        legacy_row = {
            "schema_version": "persona_tool_capability_request.v1",
            "request_id": legacy_id,
            "version": 1,
            "tenant_id": TENANT_A,
            "persona_id": PERSONA_ID,
            "idempotency_key": f"legacy-{legacy_id}",
            "content_digest": "a" * 64,
            "status": "under_review",
            "run_purpose": "daily_cycle",
            "session_ref": "sess-legacy",
            "run_ref": "run-legacy",
            "packet_id": "pkt-legacy",
            "case_file_id": "cf-legacy",
            "proposal_index": 0,
            "snapshot_id": "snap-alpha-1",
            "profile_revision_at_submit": PROFILE_REV,
            "profile_changed": False,
            "evidence_refs": ["capability_snapshot:snap-alpha-1"],
            "cited_case_file_item_ids": ["facts:pool_shortfall:p-alpha"],
            "reason": "Legacy pre-fix record without adapter or OSS ref",
            "request": _base_params(legacy_gap, f"legacy.{legacy_gap}"),
            "governance_decision_id": f"toolcap-{legacy_id}",
            "governance_decision_state": "proposed",
            "governance_delivery_status": "submitted",
            "governance_last_error": None,
            "governance_rationale": None,
            "persona_summary": "Legacy summary preserved verbatim.",
            "created_by": "persona-cycle-controller",
            "created_at": "2026-12-30T00:00:00Z",
            "updated_at": "2026-12-30T00:00:00Z",
            "audit": [],
        }
        assert records.compare_and_set(legacy_id, None, legacy_row)[0]

        g_ok = client.get(
            f"/api/personas/{PERSONA_ID}/tool-capability-requests/{legacy_id}",
            headers=_persona_headers(roles=["viewer"]),
        )
        assert g_ok.status_code == 200
        assert g_ok.json()["content_digest"] == "a" * 64
        assert g_ok.json()["persona_summary"] == "Legacy summary preserved verbatim."

        g_cross = client.get(
            f"/api/personas/{PERSONA_ID}/tool-capability-requests/{legacy_id}",
            headers=_persona_headers(tenant=TENANT_B, roles=["viewer"]),
        )
        assert g_cross.status_code == 404

        rev = client.post(
            f"/api/personas/{PERSONA_ID}/tool-capability-requests/{legacy_id}/status",
            headers=_persona_headers(tenant=TENANT_A),
            json={"status": "revoked", "reason": "legacy incompatible record revoked"},
        )
        assert rev.status_code == 200
        assert rev.json()["status"] == "revoked"
        assert rev.json()["profile_changed"] is False
        assert rev.json()["content_digest"] == "a" * 64

    listing = client.get(
        f"/api/personas/{PERSONA_ID}/tool-capability-requests",
        headers=_persona_headers(roles=["viewer"]),
    )
    assert listing.status_code == 200
    assert {r["request_id"] for r in listing.json()["requests"]} >= {"tcr-legacy-adapter-001", "tcr-legacy-mcp-001"}
    assert owner.get(PERSONA_ID).model_dump(mode="json") == before_persona
