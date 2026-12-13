"""Trigger -> three-persona panel -> memo -> memory, through real entry points.

Real: consultation-svc, its workflow executor, the Persona owner (bootstrap via
``POST /api/personas``), governance handoff intake, evolution health and the
memory service (Learn-feedback writeback). Owner-shaped registry/pool HTTP
fixtures supply case-file facts; provider HTTP stands in for each persona's
own agent.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import socket
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator

import pytest
import uvicorn
from fastapi import FastAPI, Header

from services.consultation import main as consultation_main
from services.consultation.client import ConsultationServiceClient
from services.consultation.provider import HttpContributionProvider
from services.consultation.store import ConsultationStore
from services.consultation.workflow_executor import ExecutorConfig, run_tick
from services.consultation.workflow_state import WorkflowStateStore
from services.memory.test_main import JWT_SECRET, _make_jwt
from services.persona import consult_triggers as triggers

TENANT = "tenant-panel"
SERVICE_TOKEN = "panel-consult-service-token"
PROVIDER_TOKEN = "panel-provider-token"
HANDOFF_TOKEN = "panel-handoff-token"
PERSONA_TOKEN = "panel-persona-token"
INITIATOR = "persona-qinghe"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextmanager
def _serve(app: Any) -> Iterator[str]:
    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        if time.monotonic() >= deadline:
            raise RuntimeError("test server did not start")
        time.sleep(0.01)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


class ProviderFake(ThreadingHTTPServer):
    """Each persona's own agent, reached over provider HTTP."""

    answers: dict[str, str]
    calls: list[dict[str, Any]]


class _ProviderHandler(BaseHTTPRequestHandler):
    server: ProviderFake

    def log_message(self, *_a: object) -> None:
        return

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        if self.path.endswith("/consultation/agents/ensure"):
            raw = json.dumps({"status": "ready", "tenant_id": payload["tenant_id"],
                              "persona_id": payload["persona_id"]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        participant = payload["request"]["participant"]
        persona_id = participant["persona_id"]
        self.server.calls.append(
            {
                "persona_id": persona_id,
                "idempotency_key": self.headers.get("Idempotency-Key"),
                "payload": payload,
            }
        )
        rid = payload["request_id"]
        rec = self.server.answers[persona_id]
        case = payload["request"]["case_file"]
        item_id = case["groups"]["facts"]["items"][0]["item_id"]
        refs = [] if persona_id in self.server.uncited else [item_id]
        body = {
            "status": "completed",
            "contribution": {
                "contribution_id": f"contrib-{rid}-{persona_id}",
                "tenant_id": payload["tenant_id"],
                "request_id": rid,
                "participant_type": "persona",
                "participant_ref": persona_id,
                "summary": f"{persona_id} answered {rec} from its own agent.",
                "recommendation": rec,
                "confidence": 0.7,
                "event_type": "persona_contribution",
                "event_content": {
                    "claims": [{"claim": f"{persona_id} position: {rec}", "evidence_refs": refs}],
                    "summary_evidence_refs": refs,
                    "interpretation": {"mode": "fallback", "reason": "broker_disabled", "citations": []}},
                "evidence": [
                    {
                        "id": item_id,
                        "evidence_type": "persona_review",
                        "link": f"artifact://{rid}/{persona_id}",
                    }
                ],
                "findings": [],
            },
        }
        raw = json.dumps(body).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


@contextmanager
def _provider_fake(answers: dict[str, str], *, uncited: tuple[str, ...] = ()) -> Iterator[ProviderFake]:
    server = ProviderFake(("127.0.0.1", 0), _ProviderHandler)
    server.answers = answers
    server.calls = []
    server.uncited = set(uncited)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def stack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    monkeypatch.setenv("CONSULTATION_AUTH_REQUIRED", "true")
    monkeypatch.setenv("CONSULTATION_SERVICE_TOKEN", SERVICE_TOKEN)
    monkeypatch.setenv("PANTHEON_PERSONA_SERVICE_TOKEN", PERSONA_TOKEN)
    monkeypatch.setenv("PERSONA_STORE_BACKEND", "json")
    monkeypatch.setenv("PERSONA_STORE_PATH", str(tmp_path / "personas.json"))
    # Memory runs strict, exactly as deployed: the writer presents a real JWT.
    monkeypatch.setenv("PANTHEON_MEMORY_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_MEMORY_JWT_SECRET", JWT_SECRET)
    monkeypatch.delenv("PANTHEON_MEMORY_AUTHZ_MODE", raising=False)
    monkeypatch.setenv("PANTHEON_MEMORY_AUTH_TOKEN", _make_jwt(roles=["memory-writer"], tenant_id=TENANT))
    monkeypatch.setenv("PANTHEON_MEMORY_ACTOR_ID", "memory-operator-1")
    monkeypatch.setenv("PANTHEON_MEMORY_ACTOR_ROLES", "memory-writer")
    monkeypatch.setenv("PANTHEON_MEMORY_STORE", str(tmp_path / "institutional.json"))
    monkeypatch.setenv("PANTHEON_PERSONA_MEMORY_STORE", str(tmp_path / "persona.json"))
    monkeypatch.setenv("PANTHEON_MEMORY_DATA_DIR", str(tmp_path / "memory"))
    monkeypatch.setenv("CONSULTATION_HANDOFF_TOKEN", HANDOFF_TOKEN)
    monkeypatch.setenv(
        "CONSULTATION_HANDOFF_ALLOWED_SERVICE_ACTOR", "consultation-workflow-executor"
    )
    monkeypatch.setenv("CONSULTATION_HANDOFF_ALLOWED_TENANTS", TENANT)
    consultation_main.store = ConsultationStore(str(tmp_path / "domain"))
    consultation_main.workflow_state = WorkflowStateStore(tmp_path / "wf.sqlite3")

    from services.governance import main as governance_main
    from services.governance.record_store import JsonGovernanceRecordStore
    from services.memory import main as memory_main
    from services.persona.write_owner import create_app as create_persona_app
    from services.evolution import main as evolution_main

    handoffs = JsonGovernanceRecordStore(
        tmp_path / "handoffs.json", id_fields=("handoff_id",)
    )
    monkeypatch.setattr(governance_main, "consultation_handoff_store", handoffs)
    # The REAL approval ``decide`` command runs; only its PostgreSQL row/CAS
    # storage is replaced by an in-memory double (no database in this env).
    governance_store = _MemoryApprovalStore()
    monkeypatch.setattr(governance_main, "store", governance_store)
    monkeypatch.setenv("PANTHEON_GOVERNANCE_JWT_SECRET", GOV_JWT_SECRET)
    monkeypatch.setenv("PANTHEON_GOVERNANCE_JWT_ISSUER", "panel-gov")
    monkeypatch.setenv("PANTHEON_GOVERNANCE_JWT_AUDIENCE", "panel-gov-aud")
    # Owner-shaped HTTP fixtures supply the subject facts; the actual composer
    # and its HTTP client run unchanged, as do the panel and memory services.
    facts = FastAPI()

    @facts.get("/api/registry/entries/{ref}")
    def registry_entry(ref: str, tenant_id: str = Header(alias="X-Tenant-Id")):
        return {"registry_id": ref, "tenant_id": tenant_id, "strategy_id": "momentum",
                "artifact_type": "strategy_spec", "version": "1", "artifact_state": "candidate",
                "checksum": CANDIDATE_CHECKSUM,
                "metadata": {"underlyings": ["2330"], "instrument_class": "equity"},
                "evaluation_summary": {"sharpe": 1.1}}

    @facts.get("/api/registry/strategies/{family}/entries")
    def history(family: str):
        return []

    @facts.get("/api/personas/{pid}/strategy-pool")
    def pool(pid: str):
        return {"pool_version": 1, "members": [{"artifact_ref": "reg-member", "stage": "active"}]}

    @facts.get("/api/personas/{pid}/strategy-pool/versions")
    def versions(pid: str):
        return {"versions": [], "refusals": []}

    with _serve(facts) as facts_url, _serve(consultation_main.app) as api, _serve(memory_main.app) as memory, _serve(
        governance_main.app
    ) as governance, _serve(evolution_main.app) as evolution, _serve(
        create_persona_app()
    ) as persona:
        monkeypatch.setenv("PANTHEON_REGISTRY_API_URL", facts_url)
        monkeypatch.setenv("PANTHEON_PERSONA_API_URL", facts_url)
        yield {
            "api": api,
            "memory": memory,
            "governance": governance,
            "evolution": evolution,
            "persona": persona,
            "root": tmp_path,
            "handoffs": handoffs,
            "governance_store": governance_store,
            "memory_main": memory_main,
        }


def _config(stack: dict[str, Any], provider_url: str) -> ExecutorConfig:
    return ExecutorConfig(
        api_url=stack["api"],
        tenant_id=TENANT,
        api_token=SERVICE_TOKEN,
        provider_url=provider_url,
        provider_token=PROVIDER_TOKEN,
        provider_service_actor="consultation-workflow-executor",
        handoff_sink_url=stack["governance"] + "/api/governance/consultation-handoffs",
        handoff_token=HANDOFF_TOKEN,
        worker_id="panel-worker",
        state_path=str(stack["root"] / "wf.sqlite3"),
        memory_url=stack["memory"],
        evolution_url=stack["evolution"],
        retry_after_seconds=0,
        timeout_seconds=15.0,
        batch_size=5,
    )


def _provider(cfg: ExecutorConfig) -> HttpContributionProvider:
    return HttpContributionProvider(
        endpoint=cfg.provider_url,
        bearer_token=cfg.provider_token,
        service_actor=cfg.provider_service_actor,
        timeout_seconds=cfg.timeout_seconds,
    )


def _bootstrap(stack: dict[str, Any]) -> dict[str, str]:
    return triggers.bootstrap_consult_personas(
        persona_url=stack["persona"], token=PERSONA_TOKEN, tenant_id=TENANT
    )


def _run_panel(
    stack: dict[str, Any],
    answers: dict[str, str],
    *,
    decision_type: str,
    touches: tuple[str, ...],
    decision_id: str,
) -> tuple[dict[str, Any], dict[str, Any], ProviderFake]:
    # A trial admission (not canary) is about the candidate artifact the request carries.
    candidate, evidence_refs = {}, None
    if decision_type == triggers.DECISION_TRIAL_ADMISSION and "paper_canary_candidacy" not in touches:
        candidate = {"candidate_digest": _candidate_digest()}
        evidence_refs = ["ooda://packet-1", CANDIDATE_REF]
    with _provider_fake(answers) as fake:
        cfg = _config(stack, f"http://127.0.0.1:{fake.server_address[1]}/contribute")
        requirement = triggers.required_consultation(
            decision_type,
            decision_id,
            initiator_persona_id=INITIATOR,
            touches=touches,
            **candidate,
        )
        assert requirement is not None
        client = ConsultationServiceClient(
            base_url=stack["api"], token=SERVICE_TOKEN, tenant_id=TENANT
        )
        created = client.open_persona_panel(
            requirement, persona_id=INITIATOR, trace_id=f"trace-{decision_id}",
            evidence_refs=evidence_refs,
        )
        result = run_tick(config=cfg, state=WorkflowStateStore(cfg.state_path), provider=_provider(cfg))
        return created, result, fake


def _memory_rows(stack: dict[str, Any]) -> tuple[list[Any], list[Any]]:
    mm = stack["memory_main"]
    return (
        mm._persona_store().list_for_persona(INITIATOR)
        if hasattr(mm._persona_store(), "list_for_persona")
        else [],
        mm._store().list(),
    )


def test_trigger_to_three_persona_panel_to_memo_and_memory(stack: dict[str, Any]) -> None:
    created_personas = _bootstrap(stack)
    assert created_personas == {
        triggers.RISK_PERSONA_ID: "created",
        triggers.RED_TEAM_PERSONA_ID: "created",
    }
    # Idempotent: a second bootstrap creates nothing.
    assert set(_bootstrap(stack).values()) == {"exists"}

    answers = {
        INITIATOR: "approve",
        triggers.RISK_PERSONA_ID: "approve_with_conditions",
        triggers.RED_TEAM_PERSONA_ID: "approve_with_conditions",
    }
    created, result, fake = _run_panel(
        stack,
        answers,
        decision_type=triggers.DECISION_HARNESS_PATCH,
        touches=("guardrails",),
        decision_id="patch-1",
    )
    assert result["errors"] == [], result
    assert result["completed"] == 1, result
    request_id = created["request_id"]

    # Each persona was asked separately through its own agent; nobody saw an answer.
    assert sorted(c["persona_id"] for c in fake.calls) == sorted(answers)
    assert len({c["idempotency_key"] for c in fake.calls}) == 3
    for call in fake.calls:
        assert "recommendation" not in json.dumps(call["payload"]["request"]["participant"])
        assert "answered" not in json.dumps(call["payload"])

    api = stack["api"]
    memos = _get(api, "/api/consult/memos?request_id=" + request_id)
    assert len(memos) == 1 and memos[0]["status"] == "published"
    assert "no vote" in memos[0]["summary"].lower()
    assert "Agreements:" in memos[0]["summary"]
    transcript = _get(api, f"/api/consult/requests/{request_id}/transcript")
    actors = {e["actor"]["actor_id"] for e in transcript["events"]}
    assert set(answers) <= actors
    assert any(e["event_type"] == "panel_synthesis" for e in transcript["events"])
    by_target = _get(api, "/api/consult/targets/harness_patch/patch-1/memos")
    assert [m["memo_id"] for m in by_target] == [memos[0]["memo_id"]]

    # Memo linked to the gated decision in governance, acknowledged.
    handoff = _get(api, f"/api/consult/requests/{request_id}/handoffs")[0]
    assert handoff["status"] == "acknowledged"
    assert handoff["target_gate"] == "consultation.panel.harness_patch.reviewed"
    assert f"consultation://memos/{memos[0]['memo_id']}" in handoff["evidence_refs"]
    assert stack["handoffs"].get(handoff["handoff_id"])["memo_ids"] == [memos[0]["memo_id"]]

    # Initiator memory outcome + institutional cross-persona observation.
    mm = stack["memory_main"]
    persona_rows = mm._persona_store().find_by_source_event(
        source_event_type="consultation_closed",
        source_event_id=f"consultation:{request_id}",
        write_authority="consultation-svc",
        active_only=False,
    )
    assert [r.persona_id for r in persona_rows] == [INITIATOR]
    assert persona_rows[0].memory_type == "consultation_outcome"
    inst_rows = mm._store().find_by_source_event(
        source_event_type="consultation_closed",
        source_event_id=f"consultation:{request_id}",
        write_authority="consultation-svc",
        active_only=False,
    )
    assert len(inst_rows) == 1
    assert inst_rows[0].knowledge_type == "cross_persona_observation"


def test_risk_oppose_blocks_auto_adoption_and_becomes_operator_decision(
    stack: dict[str, Any],
) -> None:
    _bootstrap(stack)
    answers = {
        INITIATOR: "approve",
        triggers.RISK_PERSONA_ID: "reject",
    }
    created, result, _fake = _run_panel(
        stack,
        answers,
        decision_type=triggers.DECISION_TRIAL_ADMISSION,
        touches=(),
        decision_id="trial-1",
    )
    assert result["completed"] == 1, result
    request_id = created["request_id"]
    memo = _get(stack["api"], "/api/consult/memos?request_id=" + request_id)[0]
    assert memo["recommendation"] == "escalate"
    assert any(f["category"] == "risk_veto" for f in memo["findings"])
    transcript = _get(stack["api"], f"/api/consult/requests/{request_id}/transcript")
    gate = next(e for e in transcript["events"] if e["event_type"] == "panel_synthesis")["content"]["gate"]
    assert gate["outcome"] == "operator_decision"
    assert gate["operator_decision_required"] is True
    assert gate["vetoed_by"] == triggers.RISK_PERSONA_ID


GOV_JWT_SECRET = "panel-governance-jwt-secret-0123456789abcdef"


class _MemoryApprovalStore:
    """Storage double for ``store.execute_command`` (same mutate contract)."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}

    def execute_command(self, *, command: dict, mutate, audit_store) -> dict:
        from services.governance.main import ApprovalDecision
        from services.governance.pg_store import ApprovalCommandConflict

        base = self.rows.get(command["decision_id"])
        if (base.get("version", 0) if base else 0) != command["expected_version"]:
            raise ApprovalCommandConflict("Approval base version is stale")
        decision = mutate(ApprovalDecision.from_dict(base) if base else None)
        decision.version = command["expected_version"] + 1
        decision.event_id = f"evt-{decision.decision_id}-{decision.version}"
        self.rows[decision.decision_id] = decision.to_dict()
        return dict(self.rows[decision.decision_id])

    def get(self, decision_id: str):
        from services.governance.main import ApprovalDecision

        row = self.rows.get(decision_id)
        return ApprovalDecision.from_dict(row) if row else None


def _gov_token(sub: str, roles: list[str]) -> str:
    enc = lambda raw: base64.urlsafe_b64encode(raw).rstrip(b"=")
    payload = {
        "sub": sub, "tenant_id": TENANT, "roles": roles, "iss": "panel-gov",
        "aud": "panel-gov-aud", "exp": time.time() + 900,
    }
    signed = enc(b'{"alg":"HS256","typ":"JWT"}') + b"." + enc(json.dumps(payload).encode())
    sig = enc(hmac.new(GOV_JWT_SECRET.encode(), signed, hashlib.sha256).digest())
    return (signed + b"." + sig).decode()


def _gov_post(stack: dict[str, Any], path: str, body: dict, sub: str, roles: list[str]):
    req = urllib.request.Request(
        stack["governance"] + "/api/governance/approvals" + path,
        data=json.dumps(body).encode(),
        headers={
            "Authorization": f"Bearer {_gov_token(sub, roles)}",
            "Idempotency-Key": f"{sub}-{path}-{time.time_ns()}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


def _propose_and_review(
    stack: dict[str, Any], decision_id: str, target_id: str,
    target_type: str = "registry_entry", candidate_digest: str = "a" * 64,
) -> None:
    status, body = _gov_post(
        stack, "",
        {
            "decision_id": decision_id, "expected_version": 0,
            "target_type": target_type, "target_id": target_id,
            "target_version": "1", "tenant_id": TENANT,
            "owner_user_id": "proposer-1", "risk_level": "low",
            "candidate_digest": candidate_digest, "expires_at": "2099-01-01T00:00:00Z",
        },
        "proposer-1", ["approval_proposer"],
    )
    assert status == 201, body
    status, body = _gov_post(
        stack, f"/{decision_id}/review",
        {"expected_version": 1, "actor_role": "governance_reviewer", "actor_id": "rev-1"},
        "rev-1", ["governance_reviewer"],
    )
    assert status == 200, body


def _decide(
    stack: dict[str, Any], decision_id: str, *, actor: str, roles: list[str],
    actor_role: str = "governance_reviewer", outcome: str = "approved",
):
    return _gov_post(
        stack, f"/{decision_id}/decide",
        {
            "expected_version": 2, "actor_role": actor_role, "actor_id": actor,
            "outcome": outcome, "rationale": "adoption attempt",
        },
        actor, roles,
    )


def test_risk_veto_refuses_real_auto_adoption_at_decision_owner(
    stack: dict[str, Any],
) -> None:
    _bootstrap(stack)
    _created, result, _fake = _run_panel(
        stack,
        {INITIATOR: "approve", triggers.RISK_PERSONA_ID: "reject"},
        decision_type=triggers.DECISION_TRIAL_ADMISSION,
        touches=(),
        decision_id="trial-veto",
    )
    assert result["completed"] == 1, result
    stored = stack["handoffs"].list_all()[0]
    assert stored["gated_decision"] == {"type": "trial_admission", "id": "trial-veto",
                                        "candidate_digest": _candidate_digest()}
    assert stored["operator_decision"]["status"] == "pending"
    # Real adoption attempts through the owning approval ``decide`` command.
    _propose_and_review(stack, "apv-veto", "trial-veto", candidate_digest=_candidate_digest())
    status, body = _decide(
        stack, "apv-veto", actor="auto-gate", roles=["automated_gate"],
        actor_role="automated_gate",
    )
    assert status == 409, body
    assert "human operator decision required" in json.dumps(body)
    status, body = _decide(stack, "apv-veto", actor="rev-1", roles=["governance_reviewer"])
    assert status == 409, body  # a non-operator reviewer cannot adopt either
    assert stack["handoffs"].list_all()[0]["operator_decision"]["status"] == "pending"
    assert stack["governance_store"].rows["apv-veto"]["decision_state"] == "under_review"
    # The durable operator decision: a human operator adopts, and it is recorded.
    status, body = _decide(
        stack, "apv-veto", actor="op-1", roles=["governance_reviewer", "operator"]
    )
    assert status == 200, body
    resolved = stack["handoffs"].list_all()[0]["operator_decision"]
    assert resolved["status"] == "decided"
    assert resolved["decided_by"] == "op-1"
    assert resolved["approval_decision_id"] == "apv-veto"
    # A target with no veto is adopted by the unchanged owner path.
    _propose_and_review(stack, "apv-clean", "trial-clean", candidate_digest=_candidate_digest())
    status, body = _decide(stack, "apv-clean", actor="rev-1", roles=["governance_reviewer"])
    assert status == 200, body


def test_risk_initiated_patch_keeps_veto_end_to_end(stack: dict[str, Any]) -> None:
    _bootstrap(stack)
    rid = triggers.RISK_PERSONA_ID
    with _provider_fake({rid: "reject", triggers.RED_TEAM_PERSONA_ID: "approve"}) as fake:
        cfg = _config(stack, f"http://127.0.0.1:{fake.server_address[1]}/contribute")
        requirement = triggers.required_consultation(
            triggers.DECISION_HARNESS_PATCH,
            "patch-risk-init",
            initiator_persona_id=rid,
            touches=("guardrails",),
        )
        assert requirement is not None
        assert [p for p in requirement.participants if p.persona_id == rid][0].may_veto
        client = ConsultationServiceClient(
            base_url=stack["api"], token=SERVICE_TOKEN, tenant_id=TENANT
        )
        client.open_persona_panel(requirement, persona_id=rid, trace_id="trace-ri")
        result = run_tick(
            config=cfg, state=WorkflowStateStore(cfg.state_path), provider=_provider(cfg)
        )
    assert result["completed"] == 1, result
    assert stack["handoffs"].list_all()[0]["gate"]["operator_decision_required"] is True
    _propose_and_review(stack, "apv-patch", "patch-risk-init", "evolution_proposal")
    status, _body = _decide(
        stack, "apv-patch", actor="auto-gate", roles=["automated_gate"],
        actor_role="automated_gate",
    )
    assert status == 409


def test_panel_decision_must_match_request_target(stack: dict[str, Any]) -> None:
    requirement = triggers.required_consultation(
        triggers.DECISION_TRIAL_ADMISSION, "trial-x", initiator_persona_id=INITIATOR
    )
    assert requirement is not None
    body = {
        "request_type": "persona_policy",
        "requested_by": {"actor_type": "persona", "actor_id": INITIATOR},
        "from_persona_id": INITIATOR,
        "target_type": "envelope_publication",
        "target_id": "env-other",
        "metadata": {"panel": requirement.to_panel_metadata()},
        "trace_id": "trace-mm",
    }
    req = urllib.request.Request(
        stack["api"] + "/api/consult/requests",
        data=json.dumps(body).encode(),
        headers={
            "Authorization": f"Bearer {SERVICE_TOKEN}",
            "X-Pantheon-Tenant-Id": TENANT,
            "X-Pantheon-Service-Actor": f"persona:{INITIATOR}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with pytest.raises(urllib.error.HTTPError) as err:
        urllib.request.urlopen(req, timeout=10)
    assert err.value.code == 422


def test_panel_open_requires_persona_service_caller_and_policy_complete_panel(
    stack: dict[str, Any],
) -> None:
    requirement = triggers.required_consultation(
        triggers.DECISION_ENVELOPE_PUBLICATION,
        "env-1",
        initiator_persona_id=INITIATOR,
    )
    assert requirement is not None
    payload = {
        "request_type": "persona_policy",
        "requested_by": {"actor_type": "persona", "actor_id": INITIATOR},
        "from_persona_id": INITIATOR,
        "target_type": "envelope_publication",
        "target_id": "env-1",
        "metadata": {"panel": requirement.to_panel_metadata()},
        "trace_id": "trace-env-1",
    }

    def post(actor: str, body: dict[str, Any]) -> int:
        req = urllib.request.Request(
            stack["api"] + "/api/consult/requests",
            data=json.dumps(body).encode(),
            headers={
                "Authorization": f"Bearer {SERVICE_TOKEN}",
                "X-Pantheon-Tenant-Id": TENANT,
                "X-Pantheon-Service-Actor": actor,
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status
        except urllib.error.HTTPError as exc:
            return exc.code

    assert post("some-other-service", payload) == 403
    assert post("persona:persona-someone-else", payload) == 403
    stripped = json.loads(json.dumps(payload))
    stripped["metadata"]["panel"]["participants"] = [
        p for p in stripped["metadata"]["panel"]["participants"]
        if p["persona_id"] != triggers.RISK_PERSONA_ID
    ]
    assert post(f"persona:{INITIATOR}", stripped) == 422
    assert post(f"persona:{INITIATOR}", payload) == 201


def _get(base: str, path: str) -> Any:
    req = urllib.request.Request(
        base + path,
        headers={
            "Authorization": f"Bearer {SERVICE_TOKEN}",
            "X-Pantheon-Tenant-Id": TENANT,
            "X-Pantheon-Service-Actor": "panel-test",
        },
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode())


def test_memory_outage_after_risk_veto_still_holds_adoption_then_retry_adopts(
    stack: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from services.consultation import workflow_executor as wf

    _bootstrap(stack)
    real = wf._write_panel_memory
    calls = {"n": 0}

    def flaky(*args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("memory unavailable")
        return real(*args, **kwargs)

    monkeypatch.setattr(wf, "_write_panel_memory", flaky)
    with _provider_fake({INITIATOR: "approve", triggers.RISK_PERSONA_ID: "reject"}) as fake:
        from dataclasses import replace
        cfg = replace(_config(stack, f"http://127.0.0.1:{fake.server_address[1]}/contribute"), batch_size=1)
        requirement = triggers.required_consultation(
            "trial_admission", "trial-outage", initiator_persona_id=INITIATOR,
            candidate_digest=_candidate_digest(),
        )
        ConsultationServiceClient(
            base_url=stack["api"], token=SERVICE_TOKEN, tenant_id=TENANT
        ).open_persona_panel(requirement, persona_id=INITIATOR, trace_id="trace-outage",
                            evidence_refs=["ooda://packet-1", CANDIDATE_REF])
        first = run_tick(config=cfg, state=WorkflowStateStore(cfg.state_path), provider=_provider(cfg))
        assert first["completed"] == 0
        assert len(fake.calls) == 2
        # A retry must preserve the cited snapshot even if owner data changes
        # or the composer becomes unavailable after the first attempt.
        def no_recomposition(*args, **kwargs):
            raise AssertionError("retry recomposed the decision case file")
        monkeypatch.setattr(wf, "_compose_panel_case_file", no_recomposition)
        # The hold exists even though memory failed.
        held = stack["handoffs"].list_all()
        assert len(held) == 1 and held[0]["operator_decision"]["status"] == "pending"
        _propose_and_review(stack, "apv-outage", "trial-outage", candidate_digest=_candidate_digest())
        status, body = _decide(
            stack, "apv-outage", actor="auto-gate", roles=["automated_gate"],
            actor_role="automated_gate",
        )
        assert status == 409, body
        # Retry adopts the same handoff (no duplicate) and finishes memory.
        retries = []
        for _ in range(5):
            second = run_tick(config=cfg, state=WorkflowStateStore(cfg.state_path), provider=_provider(cfg))
            retries.append(second)
            if second["completed"]:
                break
            time.sleep(0.5)
        assert second["completed"] == 1, json.dumps(retries)
        assert len(fake.calls) == 2
    assert len(stack["handoffs"].list_all()) == 1
    assert stack["handoffs"].list_all()[0]["operator_decision"]["status"] == "pending"
    status, _ = _decide(
        stack, "apv-outage", actor="auto-gate", roles=["automated_gate"],
        actor_role="automated_gate",
    )
    assert status == 409


def test_unrelated_target_type_cannot_consume_or_clear_veto(stack: dict[str, Any]) -> None:
    _bootstrap(stack)
    _c, result, _f = _run_panel(
        stack, {INITIATOR: "approve", triggers.RISK_PERSONA_ID: "reject"},
        decision_type="trial_admission", touches=(), decision_id="shared-id",
    )
    assert result["completed"] == 1, result
    # A human approval of an unmapped target type with the same id is neither
    # blocked by nor resolves the veto.
    _propose_and_review(stack, "model-approval", "shared-id", "model_artifact")
    status, body = _decide(stack, "model-approval", actor="op-1", roles=["governance_reviewer", "operator"])
    assert status == 200, body
    assert stack["handoffs"].list_all()[0]["operator_decision"]["status"] == "pending"
    _propose_and_review(stack, "trial-approval", "shared-id", candidate_digest=_candidate_digest())
    status, body = _decide(
        stack, "trial-approval", actor="auto-gate", roles=["automated_gate"],
        actor_role="automated_gate",
    )
    assert status == 409, body


def test_veto_bound_to_candidate_version(stack: dict[str, Any]) -> None:
    from services.governance import main as gov

    handoff = {
        "tenant_id": TENANT,
        "gated_decision": {"type": "trial_admission", "id": "t-1", "target_version": "2"},
        "gate": {"operator_decision_required": True},
        "operator_decision": {"status": "pending"},
        "handoff_id": "h-1",
    }
    stack["handoffs"].put(handoff)
    assert gov._consultation_veto_block(TENANT, "t-1", "registry_entry", "2", "") is not None
    assert gov._consultation_veto_block(TENANT, "t-1", "registry_entry", "1", "") is None


def test_bootstrap_personas_resolve_consultable_and_non_trading_and_idempotent(
    stack: dict[str, Any],
) -> None:
    import sys
    from types import SimpleNamespace

    first = _bootstrap(stack)
    assert set(first.values()) == {"created"}
    assert set(_bootstrap(stack).values()) == {"exists"}
    request = urllib.request.Request(
        stack["persona"] + "/api/personas", headers={"Authorization": f"Bearer {PERSONA_TOKEN}"}
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        rows = json.loads(response.read())
    assert len(rows) == 2
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "control-plane" / "persona"))
    try:
        from persona_policy_resolver import PersonaPolicyResolver
    finally:
        sys.path.pop(0)
    for row in rows:
        resolved = PersonaPolicyResolver().resolve(SimpleNamespace(**row))
        assert resolved.consultable is True and not resolved.denied
        assert resolved.effective_tools == [] and resolved.effective_workflows == []
        assert row["metadata"]["trading"] is False
        assert row["lifecycle_state"] == "draft"


def test_intake_persists_version_and_digest_bindings(stack: dict[str, Any]) -> None:
    from services.governance import main as gov

    body = {
        "gated_decision": {
            "type": "trial_admission", "id": "t-9",
            "target_version": "2", "candidate_digest": "b" * 64,
        },
        "gate": {"outcome": "operator_decision", "operator_decision_required": True},
    }
    stored = gov._validated_panel_gate(body)["gated_decision"]
    assert stored["target_version"] == "2" and stored["candidate_digest"] == "b" * 64
    stack["handoffs"].put({
        "tenant_id": TENANT, "gated_decision": stored,
        "gate": body["gate"], "operator_decision": {"status": "pending"},
        "handoff_id": "h-9",
    })
    assert gov._consultation_veto_block(TENANT, "t-9", "registry_entry", "2", "b" * 64)
    assert gov._consultation_veto_block(TENANT, "t-9", "registry_entry", "1", "b" * 64) is None
    assert gov._consultation_veto_block(TENANT, "t-9", "registry_entry", "2", "a" * 64) is None


# --- Issued pool-read principal against the REAL persona owner (no facts double for persona) ---

_POOL_SECRET = "pool-principal-secret-0123456789abcdef"
_POOL_CHECKSUM = "sha256:" + "a" * 64
# Registry entry id of the shape PoolAutonomyCycle.candidates() returns, and its checksum.
CANDIDATE_REF = "reg-cand-momentum-v3"
CANDIDATE_CHECKSUM = "sha256:" + "c" * 64


def _candidate_digest(ref=CANDIDATE_REF, checksum=CANDIDATE_CHECKSUM):
    import hashlib
    return hashlib.sha256(f"{ref}|{checksum}".encode()).hexdigest()


def trial_admission_panel(persona_id=None, ref=CANDIDATE_REF, checksum=CANDIDATE_CHECKSUM, pool_version=1):
    """(requirement, open kwargs) built exactly as PoolAutonomyCycle.trial_admission_consultation builds them."""
    from services.persona.consult_triggers import trial_admission_requirement
    persona_id = persona_id or INITIATOR
    requirement = trial_admission_requirement(TENANT, persona_id, ref, checksum, pool_version)
    return requirement, {"persona_id": persona_id, "tenant_id": TENANT,
                         "evidence_refs": ["ooda://packet-1", ref],
                         "request_id": "consult-" + requirement.decision_id}


def _issued_pool_reader_token() -> str:
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
    try:
        import issue_dev_paper_principals as issuer
    finally:
        sys.path.pop(0)
    values = issuer.issue_environment({
        "PANTHEON_ENV": "dev", "PANTHEON_DEV_BFF_TENANT_ID": "tenant-dev",
        "PANTHEON_DEV_PAPER_PRINCIPALS_AUTHORIZED": "true", "PANTHEON_DEV_BFF_JWT_SECRET": _POOL_SECRET,
        "PANTHEON_DEV_BFF_JWT_ISSUER": "pool-iss", "PANTHEON_DEV_BFF_JWT_AUDIENCE": "pool-aud"})
    return values["CONSULTATION_PERSONA_POOL_READ_TOKEN"]


def _http(method: str, url: str, token: str, tenant: str, body: dict | None = None) -> tuple[int, Any]:
    request = urllib.request.Request(
        url, method=method, data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {token}", "X-Tenant-Id": tenant, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read() or "null")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


@pytest.fixture
def real_persona_pool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    import importlib.util
    import sys
    from services.foundation.reliable_delivery import AtomicJsonRecordStore
    from services.persona.write_owner import CreatePersonaRequest
    from services.runtime_auth_inbound import encode_jwt_hs256

    for key, value in {
        "PERSONA_AUTH_MODE": "strict", "PERSONA_JWT_SECRET": _POOL_SECRET,
        "PERSONA_JWT_ISSUER": "pool-iss", "PERSONA_JWT_AUDIENCE": "pool-aud",
        "PERSONA_STORE_PATH": str(tmp_path / "p.json"), "PERSONA_CAPABILITY_STORE_PATH": str(tmp_path / "c.json"),
        "PERSONA_POOL_STORE_PATH": str(tmp_path / "pools.json"),
    }.items():
        monkeypatch.setenv(key, value)
    for key in ("PANTHEON_PERSONA_SERVICE_TOKEN", "PERSONA_SERVICE_TOKEN", "PANTHEON_RUNTIME_JWT_SECRET"):
        monkeypatch.delenv(key, raising=False)
    directory = Path(__file__).resolve().parents[2] / "control-plane" / "persona"
    spec = importlib.util.spec_from_file_location("persona_main_pool_principal_test", directory / "main.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    monkeypatch.syspath_prepend(str(directory))  # the pool store imports sibling modules lazily
    spec.loader.exec_module(module)
    from persona_strategy_pool import PersonaStrategyPoolStore
    entries = {"reg-member": {
        "registry_id": "reg-member", "artifact_state": "approved", "checksum": _POOL_CHECKSUM,
        "approval_decision_id": "b-1", "rollback_target": "rollback-no-trade",
        "approved_at": "2026-11-01T00:00:00+00:00", "owner_tenant": "tenant-dev",
        "metadata": {"persona_id": INITIATOR, "execution_context": "paper", "persona_capital_binding_id": "pcb-1"}}}
    module.POOL_STORE = PersonaStrategyPoolStore(
        AtomicJsonRecordStore(tmp_path / "pools.json"),
        registry_reader=lambda ref, tenant: entries.get(ref, {}),
        owner_lister=lambda persona, tenant: list(entries.values()))
    owner = module.PERSONA_OWNER_API.state.persona_owner
    for persona, tenant in ((INITIATOR, "tenant-dev"), ("persona-foreign", "tenant-other")):
        owner.create(CreatePersonaRequest(actor_id="op", persona_id=persona, name=persona, mandate="m", tenant_id=tenant))

    def jwt(roles: list[str], tenant: str) -> str:
        return encode_jwt_hs256({"sub": "writer", "roles": roles, "tenant_id": tenant, "allowed_tenants": [tenant],
                                 "iss": "pool-iss", "aud": "pool-aud", "exp": 4102444800}, secret=_POOL_SECRET)

    registry = FastAPI()

    @registry.get("/api/registry/entries/{ref}")
    def entry(ref: str, tenant_id: str = Header(alias="X-Tenant-Id")):
        return {"registry_id": ref, "tenant_id": tenant_id, "strategy_id": "momentum",
                "artifact_type": "strategy_spec", "version": "1", "artifact_state": "approved",
                "metadata": {"underlyings": ["2330"], "instrument_class": "equity"}}

    @registry.get("/api/registry/strategies/{family}/entries")
    def history(family: str):
        return []

    with _serve(module.app) as persona_url, _serve(registry) as registry_url:
        status, _ = _http("POST", f"{persona_url}/api/personas/{INITIATOR}/strategy-pool/versions",
                          jwt(["persona.admin"], "tenant-dev"), "tenant-dev", {
                              "expected_version": 0, "change_reason": "seed", "members": [{
                                  "artifact_ref": "reg-member", "checksum": _POOL_CHECKSUM, "stage": "active",
                                  "risk_weight": 0.5, "baseline_ref": "b-1",
                                  "joined_at": "2026-11-12T00:00:00+00:00"}]})
        assert status == 201
        yield {"persona": persona_url, "registry": registry_url, "reader": _issued_pool_reader_token(), "jwt": jwt}


def _panel_inputs():
    request = {"request_id": "req-pool", "from_persona_id": INITIATOR,
               "metadata": {"panel": {"touches": ["paper_canary_candidacy"]}}}
    return request, {"type": "trial_admission", "id": "ranking-1", "target_version": "1"}


def _pool_config(tenant: str = "tenant-dev") -> ExecutorConfig:
    return ExecutorConfig(api_url="http://unused", tenant_id=tenant, api_token="x", provider_url="http://unused",
                          provider_token="x", provider_service_actor="x", handoff_sink_url="http://unused",
                          handoff_token="x", worker_id="w", state_path="unused")


def test_issued_pool_reader_attaches_case_file_and_cannot_write_or_cross_tenant(
        real_persona_pool, monkeypatch, tmp_path):
    from services.consultation import workflow_executor as wf
    env = real_persona_pool
    monkeypatch.setenv("PANTHEON_PERSONA_API_URL", env["persona"])
    monkeypatch.setenv("PANTHEON_REGISTRY_API_URL", env["registry"])
    monkeypatch.delenv("PANTHEON_PERSONA_SERVICE_TOKEN", raising=False)
    monkeypatch.setenv("PANTHEON_MEMORY_ACTOR_ID", "memory-operator-1")
    monkeypatch.setenv("PANTHEON_MEMORY_ACTOR_ROLES", "memory-writer")
    # The executor reads the issued token exactly as compose delivers it: a mode-0600 file.
    path = tmp_path / "CONSULTATION_PERSONA_POOL_READ_TOKEN"
    path.write_text(env["reader"], encoding="utf-8")
    path.chmod(0o600)
    monkeypatch.setenv("PANTHEON_PERSONA_SERVICE_TOKEN_FILE", str(path))
    request, decision = _panel_inputs()
    case = wf._compose_panel_case_file(_pool_config(), request, decision)
    assert case["subject"]["member_artifact_refs"] == ["reg-member"]
    assert case["case_file_id"].startswith("casefile-")

    reader, base = env["reader"], env["persona"]
    pool = f"{base}/api/personas/{INITIATOR}/strategy-pool"
    assert _http("GET", pool, reader, "tenant-dev")[0] == 200
    assert _http("GET", pool + "/versions", reader, "tenant-dev")[0] == 200
    assert _http("GET", pool + "/versions/1", reader, "tenant-dev")[0] == 200
    # Least privilege: no pool writes, no decision/health POSTs, no other persona routes.
    body = {"expected_version": 1, "change_reason": "x", "members": []}
    assert _http("POST", pool + "/versions", reader, "tenant-dev", body)[0] in (401, 403)
    assert _http("POST", pool + "/seed", reader, "tenant-dev", {})[0] in (401, 403)
    assert _http("POST", pool + "/decisions", reader, "tenant-dev",
                 {"expected_version": 1, "execution_context": "paper", "action": "reweight"})[0] in (401, 403)
    assert _http("POST", pool + "/health", reader, "tenant-dev", {})[0] in (401, 403)
    assert _http("GET", f"{base}/api/personas", reader, "tenant-dev")[0] in (401, 403)
    # Dev tenant only: another tenant's persona is hidden, and tenant-other is not an admitted tenant.
    assert _http("GET", f"{base}/api/personas/persona-foreign/strategy-pool", reader, "tenant-dev")[0] == 404
    assert _http("GET", f"{base}/api/personas/persona-foreign/strategy-pool", reader, "tenant-other")[0] == 403
    assert _http("GET", pool, reader, "tenant-other")[0] in (403, 404)


def test_missing_persona_credential_blocks_once_with_named_reason_and_dead_letters_at_cap(
        real_persona_pool, monkeypatch, tmp_path):
    from services.consultation import workflow_executor as wf
    monkeypatch.setenv("PANTHEON_PERSONA_API_URL", real_persona_pool["persona"])
    monkeypatch.setenv("PANTHEON_REGISTRY_API_URL", real_persona_pool["registry"])
    for key in ("PANTHEON_PERSONA_SERVICE_TOKEN", "PANTHEON_PERSONA_SERVICE_TOKEN_FILE"):
        monkeypatch.delenv(key, raising=False)
    request, decision = _panel_inputs()
    with pytest.raises(wf.WorkflowBlocked) as blocked:
        wf._compose_panel_case_file(_pool_config(), request, decision)
    assert "persona owner credential missing: PANTHEON_PERSONA_SERVICE_TOKEN" in str(blocked.value)
    # Same retry accounting as run_tick: the cap is max_blocked_attempts, not unbounded.
    state = WorkflowStateStore(tmp_path / "cap.sqlite3")
    state.ensure_request(tenant_id="tenant-dev", request_id="req-pool")
    statuses = []
    for _ in range(5):
        claim = state.claim_next(tenant_id="tenant-dev", lease_owner="w", lease_seconds=60)
        if claim is None:
            break
        statuses.append(state.block(claim, reason=str(blocked.value), max_blocked_attempts=3, retry_after_seconds=0))
    assert statuses == ["blocked", "blocked", "dead_letter"]


def test_tick_without_persona_credential_stops_at_max_blocked_attempts(stack, monkeypatch):
    """Whole executor tick (real consultation API + state store): the 401 is capped, not endless."""
    _bootstrap(stack)
    refusing = FastAPI()

    @refusing.get("/api/personas/{pid}/strategy-pool")
    def refuse(pid: str):
        from fastapi import HTTPException
        raise HTTPException(status_code=401, detail="Unauthorized: missing Bearer token")

    requirement = triggers.required_consultation(
        "trial_admission", INITIATOR, initiator_persona_id=INITIATOR,
        touches=("paper_canary_candidacy",), target_version="ranking-snapshot-7")
    with _serve(refusing) as refusing_url, _provider_fake({}) as fake:
        monkeypatch.setenv("PANTHEON_PERSONA_API_URL", refusing_url)
        for key in ("PANTHEON_PERSONA_SERVICE_TOKEN", "PANTHEON_PERSONA_SERVICE_TOKEN_FILE"):
            monkeypatch.delenv(key, raising=False)
        config = _config(stack, f"http://127.0.0.1:{fake.server_address[1]}/contribute")
        created = ConsultationServiceClient(
            base_url=stack["api"], token=SERVICE_TOKEN, tenant_id=TENANT
        ).open_persona_panel(requirement, persona_id=INITIATOR, trace_id="trace-401")
        state = WorkflowStateStore(config.state_path)
        for _ in range(8):
            run_tick(config=config, state=state, provider=_provider(config))
    item = state.get(tenant_id=TENANT, request_id=created["request_id"])
    assert item["status"] == "dead_letter"
    assert item["blocked_count"] == config.max_blocked_attempts == 3
    assert item["attempt_count"] == 3
    assert "persona owner credential missing: PANTHEON_PERSONA_SERVICE_TOKEN" in item["last_error"]
