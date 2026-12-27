"""Integration and unit tests for meeting proposal output routing (MEETING-OUTPUT-ROUTING-20261115).

Dispatches one proposal of each of the eight governed kinds to the real owner
routes (in-process FastAPI apps) and reads back live status, proving:
  1. Single idempotent dispatch under the sponsor persona's own identity;
     advisors and private servants never sponsor; ``sponsor_persona_id`` is
     ``None`` only for ``agora_candidate_decision``.
  2. Downstream gates are unchanged: every dispatched proposal enters at its
     entry point's first state and nothing is marked approved or applied.
  3. Dispatch failures are recorded on the proposal and retried idempotently;
     the meeting record carries each proposal's downstream id and live status
     read from the owner.
"""
from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any, Mapping
import urllib.parse
import uuid

from fastapi import FastAPI, Header, HTTPException
from fastapi.testclient import TestClient
import pytest

_TMP_ROOT = tempfile.mkdtemp(prefix="meeting_outputs_test_")
os.environ.setdefault("GOVERNANCE_DATA_DIR", str(Path(_TMP_ROOT) / "gov"))
os.environ.setdefault("EVOLUTION_DATA_DIR", str(Path(_TMP_ROOT) / "evo"))
os.environ.setdefault("INCIDENT_DATA_DIR", str(Path(_TMP_ROOT) / "inc"))
os.environ.setdefault("PANTHEON_MEMORY_DATA_DIR", str(Path(_TMP_ROOT) / "mem"))

from services.consultation.meeting_outputs import (  # noqa: E402
    FORBIDDEN_APPROVED_OR_APPLIED_STATES,
    SUPPORTED_PROPOSAL_KINDS,
    MeetingOutputRoutingError,
    dispatch_proposals,
    list_dispatched_proposals,
    output_routing_context,
    read_downstream_status,
)
from services.consultation.meetings import list_meeting_proposals_view  # noqa: E402
from services.research.research_demand import ResearchDemandStore  # noqa: E402
from services.foundation.reliable_delivery import AtomicJsonRecordStore  # noqa: E402
from services.governance import main as governance_main  # noqa: E402
from services.governance.pg_store import (  # noqa: E402
    ApprovalCommandConflict,
    ApprovalCommandNotFound,
    JsonlGovernanceAuditStore,
)
from services.knowledge import case_file as cf  # noqa: E402
from services.memory import main as memory_main  # noqa: E402
from services.persona.harness import HarnessSurface, PersistentHarnessOwner  # noqa: E402
from services.persona.lesson_governance import (  # noqa: E402
    LessonGovernanceService,
    TradeLessonCandidateStore,
    utc_now,
)
from services.persona.lesson_rule_proposals import LessonRuleConverter  # noqa: E402
from services.persona.test_harness import BASE as HARNESS_BASE_SURFACE  # noqa: E402
from services.persona.write_owner import (  # noqa: E402
    CreatePersonaRequest,
    PersonaAuthorityError,
    PersistentPersonaOwner,
    _AUTHENTICATED_MUTATION_ROLES,
    create_app as create_persona_app,
    resolve_persona_tenant_scope,
)
from services.research.tests.test_research_orchestrator_http_service import (  # noqa: E402
    _load_service_module as load_research_module,
)
from services.runtime_auth_inbound import AuthError, validate_request_auth  # noqa: E402
from services.telemetry import main as telemetry_main  # noqa: E402
from services.telemetry.trade_episode_projection import TradeEpisodeProjectionStore  # noqa: E402

from services.evolution import main as evolution_main  # noqa: E402
sys.modules.pop("models", None)

_REPO_ROOT = Path(__file__).resolve().parents[3]
_PERSONA_DIR = _REPO_ROOT / "services" / "persona"
if str(_PERSONA_DIR) not in sys.path:
    sys.path.insert(0, str(_PERSONA_DIR))
_BFF_ROOT = _REPO_ROOT / "services" / "control-plane" / "bff"
if str(_BFF_ROOT) not in sys.path:
    sys.path.insert(0, str(_BFF_ROOT))
_CP_PERSONA = _REPO_ROOT / "services" / "control-plane" / "persona"
if str(_CP_PERSONA) not in sys.path:
    sys.path.insert(0, str(_CP_PERSONA))
_CP_GOV = _REPO_ROOT / "services" / "control-plane" / "governance"
if str(_CP_GOV) not in sys.path:
    sys.path.insert(0, str(_CP_GOV))

from agora.candidate_decisions.models import CandidateDecisionCommand  # noqa: E402
from agora.candidate_decisions.router import create_candidate_decision_router  # noqa: E402
from agora.candidate_decisions.service import CandidateDecisionService  # noqa: E402
from agora.candidate_decisions.store import CandidateDecisionStore  # noqa: E402
from agora.interaction.provider import (  # noqa: E402
    RecommendedMeasure,
    authority_boundary,
    recommended_measure_sha256,
)
from agora.interaction.store import InteractionLifecycleStore  # noqa: E402
from approval_decision import ApprovalDecision, ApprovalDecisionStore  # noqa: E402
from evolution_decision import EvolutionDecisionStore  # noqa: E402
from models import OperatorIdentity  # noqa: E402
from persona_strategy_pool import (  # noqa: E402
    AppendPoolVersionRequest,
    PersonaStrategyPoolStore,
    PoolDecisionRequest,
    PoolError,
    PoolMember,
)

SECRET = "meeting-output-routing-test-secret-0123456789"
ISSUER = "pantheon-test-issuer"
AUDIENCE = "pantheon-test-audience"
TENANT = "tenant-a"
SPONSOR = "persona-alpha"
MEETING_ID = "mtg-20261116-001"
NOW = datetime(2026, 11, 16, 12, 0, tzinfo=timezone.utc)


class _TransactionalJsonApprovalDecisionStore(ApprovalDecisionStore):
    """In-process ApprovalDecisionStore with the exact execute_command CAS/receipt contract."""

    def __init__(self, storage_path: str) -> None:
        super().__init__(storage_path=storage_path)
        self._receipts: dict[str, dict[str, Any]] = {}

    def execute_command(self, *, command: dict[str, Any], mutate: Any, audit_store: Any) -> dict[str, Any]:
        encoded = json.dumps(command, sort_keys=True, separators=(",", ":"))
        request_digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        scope = [command["tenant_id"], command["actor_id"], command["idempotency_key"]]
        receipt_id = hashlib.sha256(json.dumps(scope).encode("utf-8")).hexdigest()
        existing_receipt = self._receipts.get(receipt_id)
        if existing_receipt is not None:
            if existing_receipt.get("request_digest") != request_digest:
                raise ApprovalCommandConflict("Idempotency key has different command content")
            return copy.deepcopy(existing_receipt["response"])

        base = self.get(command["decision_id"])
        if (base is None and command["operation"] != "propose") or (
            base is not None and base.tenant_id != command["tenant_id"]
        ):
            raise ApprovalCommandNotFound("Approval decision not found")
        if (base.version if base else 0) != command["expected_version"]:
            raise ApprovalCommandConflict("Approval base version is stale")

        decision = mutate(ApprovalDecision.from_dict(base.to_dict()) if base else None)
        decision.version = command["expected_version"] + 1
        decision.event_id = str(uuid.uuid4())
        self.put(decision)
        payload = decision.to_dict()
        audit_store.append_event(
            event_type="approval_decision_created" if command["operation"] == "propose" else "approval_decision_state_changed",
            decision_id=decision.decision_id,
            actor_id=command["actor_id"],
            actor_role=command["actor_role"],
            target_type=str(decision.target_type.value if hasattr(decision.target_type, "value") else decision.target_type),
            target_id=decision.target_id,
            detail={"version": decision.version, "request_digest": request_digest},
        )
        self._receipts[receipt_id] = {
            "request_digest": request_digest,
            "command": copy.deepcopy(command),
            "response": copy.deepcopy(payload),
        }
        return payload


class _ValidationAdapter:
    adapter_id = "validator-prod"

    def readiness(self, *, candidate: Mapping[str, Any]) -> dict[str, Any]:
        return {"ready": True, "reason": None}

    def validate(self, request: Any, *, validation_plan: Any, candidate: Any) -> dict[str, Any]:
        raise NotImplementedError


class _ApprovalStoreStub:
    def readiness(self) -> dict[str, Any]:
        return {"ready": True, "reason": None}

    def get_formal_approval(self, approval_decision_id: str) -> dict[str, Any] | None:
        return None


def _make_case_file(lesson_ids: list[str], persona: str = SPONSOR, tenant: str = TENANT) -> dict[str, Any]:
    items = [
        {
            "item_id": f"lessons:persona:pmem-lesson-{lid}",
            "group": "lessons",
            "kind": "persona",
            "source_owner": "memory",
            "source_id": f"pmem-lesson-{lid}",
            "excerpt": "endorsed lesson excerpt",
            "retrieval_score": 0.92,
            "retrieval_mode": "hybrid",
            "subject_fields": {},
        }
        for lid in lesson_ids
    ]
    empty = {"status": "empty", "items": [], "truncated": False, "unavailable": []}
    body = {
        "schema_version": "decision_case_file.v1",
        "composed_at": "2026-11-16T00:00:00+00:00",
        "subject": {
            "decision_type": "consult",
            "persona_id": persona,
            "tenant_id": tenant,
            "strategy_family": "momentum",
            "underlyings": [],
            "instrument_class": "",
            "member_artifact_refs": [],
            "backtest_run_refs": [],
            "regime_tag": "",
        },
        "caller": {"actor_id": persona, "is_subject_persona": True},
        "lesson_query": {"query": "momentum", "tags": []},
        "budgets": {"max_items_per_group": 8, "max_excerpt_chars": 400, "max_total_chars": 12000},
        "groups": {
            "facts": copy.deepcopy(empty),
            "similar_history": copy.deepcopy(empty),
            "lessons": {"status": "ok", "items": items, "truncated": False, "unavailable": []},
            "evidence": copy.deepcopy(empty),
        },
        "execution_may_read": False,
    }
    digest = cf._digest(body)
    return {"case_file_id": f"casefile-{digest[:24]}", "digest": digest, **body}


def _seed_agora_interaction(interactions: InteractionLifecycleStore) -> None:
    measure_raw = {
        "measure_id": "measure-agora-1",
        "measure_type": "risk_limit_recommendation",
        "target": {
            "kind": "strategy",
            "id": "strategy-1",
            "version": "version-1",
            "path": "risk.max_position",
        },
        "current_value": 0.10,
        "proposed_value": 0.07,
        "rationale": "Reduce single-position risk limit during elevated volatility.",
        "expected_benefit": "Lower paper drawdown tail.",
        "adverse_scenarios": ["Tighter cap may clip upside in strong trends."],
        "confidence": 0.78,
        "evidence_refs": [
            {
                "ref_type": "journal_entry",
                "ref_id": "journal-101",
                "version": "v1",
                "observed_at": NOW.isoformat(),
                "data_cutoff": NOW.isoformat(),
                "freshness": "fresh",
                "summary": "Observed volatility spike across three sessions.",
            }
        ],
        "environment_ceiling": "paper",
        "validation_plan": {
            "validator": "validator-prod",
            "required_checks": ["source_binding", "evidence_freshness", "target_version"],
        },
        "rollback_trigger": "Paper drawdown does not improve.",
        "rollback_action": "Restore prior position cap.",
        "authority": authority_boundary(),
    }
    measure = RecommendedMeasure.model_validate(measure_raw).model_dump(mode="json")
    measure["measure_sha256"] = recommended_measure_sha256(measure)
    opinion = {
        "opinion_id": "opinion-agora-1",
        "interaction_id": MEETING_ID,
        "participant": {"persona_id": "persona-risk-officer", "persona_version": "v1"},
        "provider_invocation_id": "inv-openclaw-1",
        "conclusion": "conditional",
        "rationale": "Recommend lower paper position cap.",
        "recommended_measures": [measure],
        "authority": authority_boundary(),
        "provenance": {
            "content_origin": "selected_persona_provider_response",
            "provider_kind": "openclaw",
            "provider_invocation_id": "inv-openclaw-1",
            "request_correlated": True,
            "response_correlated": True,
            "canned_template": False,
            "magic_topic_trigger": False,
            "simulation": False,
        },
    }
    persisted = {
        "interaction_id": MEETING_ID,
        "tenant_id": TENANT,
        "owner_user_id": "user-a",
        "workshop_id": "workshop-a",
        "status": "completed",
        "created_at": NOW.isoformat(),
        "updated_at": NOW.isoformat(),
        "human_request": {"request_text": "Review strategy risk"},
        "context_snapshot": {"tenant_id": TENANT},
        "opinions": [opinion],
    }
    interactions._requests[MEETING_ID] = persisted
    interactions._invocations[MEETING_ID] = {
        "inv-openclaw-1": {
            "invocation": {
                "invocation_id": "inv-openclaw-1",
                "participant": opinion["participant"],
                "status": "succeeded",
            },
            "opinion": opinion,
            "error": None,
            "status": "succeeded",
        }
    }


def _seed_telemetry_episode(
    store: TradeEpisodeProjectionStore,
    episode_id: str,
    *,
    tenant_id: str = TENANT,
    persona_id: str = SPONSOR,
    regime: str = "bull",
    realized_pnl: float = 125.0,
) -> dict[str, Any]:
    store.project_event(
        {
            "event_id": f"ev-open-{episode_id}",
            "event_type": "trade_episode.opened",
            "trade_episode_id": episode_id,
            "tenant_id": tenant_id,
            "environment": "paper",
            "persona_id": persona_id,
            "strategy_id": "strat-member-1",
            "artifact_id": "strat-member-1",
            "artifact_version": "1.0.0",
            "capital_pool_id": "pool-paper-1",
            "instrument_id": "2330.TW",
            "occurred_at": "2026-11-10T01:00:00Z",
            "sequence_number": 1,
            "payload": {
                "side": "long",
                "status": "open",
                "opened_at": "2026-11-10T01:00:00Z",
                "entry_actor": "persona",
                "requested_quantity": 100.0,
                "filled_quantity": 100.0,
                "remaining_quantity": 0.0,
                "vwap": 580.0,
                "fees": 12.5,
                "confidence": 0.84,
                "thesis": f"Paper momentum trade in {regime} regime",
            },
        }
    )
    projected = store.project_event(
        {
            "event_id": f"ev-close-{episode_id}",
            "event_type": "trade_episode.closed",
            "trade_episode_id": episode_id,
            "tenant_id": tenant_id,
            "environment": "paper",
            "persona_id": persona_id,
            "occurred_at": "2026-11-11T05:30:00Z",
            "sequence_number": 2,
            "payload": {
                "status": "closed",
                "closed_at": "2026-11-11T05:30:00Z",
                "exit_actor": "persona",
                "exit_reason": "target_reached",
                "realized_pnl": realized_pnl,
            },
        }
    )
    assert projected is not None
    return projected


@pytest.fixture
def owner_harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Mount all 7 owner services (covering all 8 proposal kinds + Telemetry episodes) in-process via TestClient."""
    # Common auth configuration
    for prefix in (
        "PANTHEON_RESEARCH_",
        "PANTHEON_MEMORY_",
        "PANTHEON_TELEMETRY_",
        "PANTHEON_GOVERNANCE_",
        "PERSONA_",
        "PANTHEON_BFF_",
    ):
        monkeypatch.setenv(prefix + "AUTH_MODE", "strict")
        monkeypatch.setenv(prefix + "JWT_SECRET", SECRET)
        monkeypatch.setenv(prefix + "JWT_ISSUER", ISSUER)
        monkeypatch.setenv(prefix + "JWT_AUDIENCE", AUDIENCE)
        monkeypatch.setenv(prefix + "MFA_REQUIRED", "false")
    monkeypatch.setenv("EVOLUTION_AUTH_MODE", "disabled")
    monkeypatch.setenv("EVOLUTION_DEFAULT_TENANT_ID", TENANT)
    monkeypatch.setenv("PANTHEON_BFF_TENANT_ID", TENANT)

    # 1. Research owner app
    research_module = load_research_module(data_dir=str(tmp_path / "research"))
    monkeypatch.syspath_prepend(str(_CP_GOV))
    monkeypatch.syspath_prepend(str(_CP_PERSONA))
    monkeypatch.syspath_prepend(str(_BFF_ROOT))
    research_client = TestClient(research_module.app)

    # 2. Evolution owner app
    evo_dir = tmp_path / "evolution"
    evo_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(evolution_main, "store", EvolutionDecisionStore(storage_path=str(evo_dir / "decisions.json")))
    monkeypatch.setattr(
        evolution_main,
        "proposal_inbox",
        evolution_main._EvolutionProposalInbox(evo_dir / "inbox.json"),
    )
    evolution_client = TestClient(evolution_main.app)

    # 3. Governance owner app
    gov_dir = tmp_path / "governance"
    gov_dir.mkdir(parents=True, exist_ok=True)
    gov_store = _TransactionalJsonApprovalDecisionStore(str(gov_dir / "approvals.json"))
    gov_audit = JsonlGovernanceAuditStore(str(gov_dir / "audit.jsonl"))
    monkeypatch.setattr(governance_main, "store", gov_store)
    monkeypatch.setattr(governance_main, "audit_store", gov_audit)
    governance_client = TestClient(governance_main.app)

    # 4. Memory owner app (trade-lessons)
    mem_dir = tmp_path / "memory"
    mem_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PANTHEON_MEMORY_DATA_DIR", str(mem_dir))
    lesson_store = TradeLessonCandidateStore(path=mem_dir / "trade_lesson_candidates.json")
    lesson_gov_service = LessonGovernanceService(lesson_store)
    monkeypatch.setattr(memory_main, "_candidate_store", lambda: lesson_store)
    monkeypatch.setattr(memory_main, "_governance_service", lambda: lesson_gov_service)
    memory_client = TestClient(memory_main.app)

    # Seed one endorsed lesson in Memory so lesson_rule conversion can validate it
    endorsed_lesson_id = str(uuid.uuid4())
    seed_lesson = {
        "lesson_candidate_id": endorsed_lesson_id,
        "reflection_id": str(uuid.uuid4()),
        "trade_episode_ids": [str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())],
        "persona_id": SPONSOR,
        "tenant_id": TENANT,
        "scope": "strategy",
        "proposed_change": "Require dual regime confirmation before entry",
        "confidence": 0.85,
        "review_state": "proposed",
        "created_at": utc_now(),
        "updated_at": utc_now(),
        "expiry": "2099-01-01T00:00:00Z",
        "reflection_version": "v1",
    }
    lesson_gov_service.store.create(seed_lesson)
    episodes = [
        {"trade_episode_id": ep, "tenant_id": TENANT, "persona_id": SPONSOR, "regime": reg}
        for ep, reg in zip(seed_lesson["trade_episode_ids"], ("bull", "bear", "bull"))
    ]
    lesson_gov_service.decide(
        endorsed_lesson_id,
        action="endorse",
        operator_id="op-reviewer",
        reason="passes sample and regime gates",
        audit_receipt_id=str(uuid.uuid4()),
        episodes=episodes,
    )

    # 5. Persona owner app (harness, lesson-rule-proposals, strategy-pool)
    persona_dir = tmp_path / "persona"
    persona_dir.mkdir(parents=True, exist_ok=True)
    persona_owner = PersistentPersonaOwner.from_json_path(persona_dir / "personas.json")
    persona_owner.create(
        CreatePersonaRequest(
            actor_id=SPONSOR,
            persona_id=SPONSOR,
            name="Alpha Momentum",
            mandate="Paper momentum trading",
            tenant_id=TENANT,
        )
    )
    raw_persona = persona_owner._records.get(SPONSOR)
    assert persona_owner._records.compare_and_set(
        SPONSOR, raw_persona, {**raw_persona, "lifecycle_state": "paper_owner", "status": "active"}
    )[0]
    harness_owner = PersistentHarnessOwner(
        persona_owner,
        evidence_verifier=lambda _persona, _ref: True,
    )
    harness_owner.initialize(SPONSOR, HarnessSurface.model_validate(HARNESS_BASE_SURFACE), SPONSOR)

    class _DirectLessonReader:
        def get(self, lesson_id: str, tenant_id: str, authorization: str | None) -> dict[str, Any] | None:
            return lesson_store.get(lesson_id)

    def _in_process_gov_sender(payload: dict[str, Any]) -> dict[str, Any]:
        from services.consultation.meeting_outputs import _auth_headers

        hdrs = _auth_headers(
            kind="governance_approval",
            tenant_id=payload["tenant_id"],
            sponsor_persona_id=payload["owner_user_id"],
            idempotency_key=payload["decision_id"],
        )
        resp = governance_client.post("/api/governance/approvals", headers=hdrs, json=payload)
        assert resp.status_code in (200, 201), resp.text
        return resp.json()

    converter = LessonRuleConverter(
        AtomicJsonRecordStore(persona_dir / "lesson_rule_proposals.json"),
        harness_owner,
        reader=_DirectLessonReader(),
        governance_sender=_in_process_gov_sender,
        proposer_id=SPONSOR,
    )
    persona_app = create_persona_app(
        owner=persona_owner,
        harness_owner=harness_owner,
        lesson_rule_converter=converter,
    )

    # Mount the real strategy-pool routes on persona_app
    pool_store = PersonaStrategyPoolStore(
        records=AtomicJsonRecordStore(persona_dir / "pools.json"),
        registry_reader=lambda ref, _tenant: {
            "registry_id": ref,
            "owner_tenant": TENANT,
            "artifact_type": "strategy_spec",
            "artifact_state": "approved",
            "checksum": "sha256:" + "a" * 64,
            "approval_decision_id": "apv-seed-1",
            "metadata": {
                "persona_id": SPONSOR,
                "strategy_artifact": {"parameters": {"symbols": ["2330.TW"]}},
            },
        },
        now=lambda: NOW.isoformat(),
    )
    pool_store.append(
        SPONSOR,
        TENANT,
        AppendPoolVersionRequest(
            expected_version=0,
            members=[
                PoolMember(
                    artifact_ref="strat-member-1",
                    checksum="sha256:" + "a" * 64,
                    stage="active",
                    risk_weight=0.4,
                    baseline_ref="apv-seed-1",
                    joined_at="2026-10-01T00:00:00Z",
                )
            ],
            change_reason="bootstrap pool v1",
        ),
        actor_id=SPONSOR,
    )

    def _pool_scope(persona_id: str, authorization: str | None, tenant_id: str | None, *, write: bool):
        try:
            authority, admitted = resolve_persona_tenant_scope(
                authorization, tenant_id, *((_AUTHENTICATED_MUTATION_ROLES,) if write else ())
            )
        except PersonaAuthorityError as exc:
            raise HTTPException(status_code=exc.status_code, detail=f"{exc.code}: {exc.message}") from exc
        rec = persona_owner._records.get(persona_id)
        if rec is None or rec.get("tenant_id") != admitted:
            raise HTTPException(status_code=403 if write else 404, detail="persona scope denied")
        return authority, admitted

    @persona_app.post("/api/personas/{persona_id}/strategy-pool/decisions", status_code=201)
    def decide_strategy_pool(
        persona_id: str,
        body: PoolDecisionRequest,
        tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
        authorization: str | None = Header(default=None),
    ):
        authority, admitted = _pool_scope(persona_id, authorization, tenant_id, write=True)
        try:
            return pool_store.decide(persona_id, admitted, body, actor_id=authority.actor_id)
        except PoolError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

    @persona_app.get("/api/personas/{persona_id}/strategy-pool/versions/{pool_version}")
    def get_strategy_pool_version(
        persona_id: str,
        pool_version: int,
        tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
        authorization: str | None = Header(default=None),
    ):
        _, admitted = _pool_scope(persona_id, authorization, tenant_id, write=False)
        return pool_store.version(persona_id, admitted, pool_version)

    persona_client = TestClient(persona_app)

    # 6. Agora candidate-decision owner app
    agora_interactions = InteractionLifecycleStore(backend="memory")
    _seed_agora_interaction(agora_interactions)
    agora_service = CandidateDecisionService(
        CandidateDecisionStore(backend="off"),
        interaction_store=agora_interactions,
        validation_adapter=_ValidationAdapter(),
        approval_store=_ApprovalStoreStub(),
        clock=lambda: NOW,
    )
    agora_identity = OperatorIdentity(
        operator_id="operator-a",
        roles=["operator"],
        claims={"tenant_id": TENANT, "sub": "user-a"},
    )
    agora_app = FastAPI()
    agora_app.include_router(
        create_candidate_decision_router(
            service=agora_service,
            extract_identity=lambda _auth: agora_identity,
            require_read_role=lambda _identity: None,
            require_write_role=lambda _identity: None,
            bff_error=lambda *args, **_kwargs: HTTPException(args[0], detail=str(args[2])),
            utc_now=lambda: NOW.isoformat(),
        )
    )
    agora_client = TestClient(agora_app)

    # 7. Real Telemetry Flask owner app (services.telemetry.main.app)
    telemetry_dir = tmp_path / "telemetry"
    telemetry_dir.mkdir(parents=True, exist_ok=True)
    telemetry_store = TradeEpisodeProjectionStore(
        projections_path=telemetry_dir / "trade_episode_projections.json",
        events_path=telemetry_dir / "trade_episode_events.jsonl",
    )
    for ep_id, reg in zip(seed_lesson["trade_episode_ids"], ("bull", "bear", "bull")):
        _seed_telemetry_episode(telemetry_store, ep_id, regime=reg)
    for ep_id, reg in (
        ("ep-101", "bull"),
        ("ep-102", "bear"),
        ("ep-103", "bull"),
        ("ep-201", "bull"),
        ("ep-202", "bear"),
        ("ep-203", "bull"),
        ("ep-301", "bull"),
        ("ep-302", "bear"),
        ("ep-303", "bull"),
    ):
        _seed_telemetry_episode(telemetry_store, ep_id, regime=reg)

    class _TelemetryServiceStub:
        def get_trade_episode_projection(
            self,
            trade_episode_id: str,
            *,
            as_of: str | None = None,
            as_of_sequence: int | None = None,
            tenant_id: str | None = None,
        ) -> dict[str, Any] | None:
            return telemetry_store.get(
                trade_episode_id,
                as_of=as_of,
                as_of_sequence=as_of_sequence,
                tenant_id=tenant_id,
            )

        def list_runtime_summaries(self, **kwargs: Any) -> list[dict[str, Any]]:
            return []

    monkeypatch.setattr(telemetry_main, "_get_service", lambda: _TelemetryServiceStub())
    telemetry_client = telemetry_main.app.test_client()

    from services.consultation.meeting_outputs import _mint_jwt

    default_telemetry_token = _mint_jwt(
        subject="pantheon-dev-consultation-telemetry-reader",
        tenant_id=TENANT,
        roles=["viewer", "reviewer"],
        secret=SECRET,
        issuer=ISSUER,
        audience=AUDIENCE,
        extra_claims={"allowed_tenants": [TENANT]},
    )
    default_telemetry_token_file = tmp_path / "default_consultation_telemetry_read_token"
    default_telemetry_token_file.write_text(default_telemetry_token, encoding="utf-8")
    os.chmod(default_telemetry_token_file, 0o600)
    monkeypatch.setenv("CONSULTATION_TELEMETRY_READ_TOKEN_FILE", str(default_telemetry_token_file))

    call_log: list[dict[str, Any]] = []

    def in_process_transport(
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: dict[str, Any] | None,
    ) -> tuple[int, dict[str, Any]]:
        parsed = urllib.parse.urlsplit(url)
        path_and_query = parsed.path + (f"?{parsed.query}" if parsed.query else "")
        call_log.append(
            {
                "method": method.upper(),
                "path": path_and_query,
                "headers": dict(headers),
                "body": copy.deepcopy(body),
            }
        )
        if parsed.path.startswith("/api/telemetry/"):
            flask_resp = telemetry_client.open(
                path_and_query,
                method=method.upper(),
                headers=dict(headers),
                json=body if method.upper() == "POST" else None,
            )
            data = flask_resp.get_json(silent=True)
            if not isinstance(data, dict):
                data = {"detail": flask_resp.get_data(as_text=True)}
            return flask_resp.status_code, data

        if parsed.path.startswith("/api/research/"):
            client = research_client
        elif parsed.path.startswith("/api/evolution/"):
            client = evolution_client
        elif parsed.path.startswith("/api/personas/"):
            client = persona_client
        elif parsed.path.startswith("/api/memory/"):
            client = memory_client
        elif parsed.path.startswith("/api/governance/"):
            client = governance_client
        elif parsed.path.startswith("/bff/agora/"):
            client = agora_client
        else:
            raise AssertionError(f"Unrouted path: {parsed.path}")

        if method.upper() == "POST":
            resp = client.post(path_and_query, headers=dict(headers), json=body)
        elif method.upper() == "GET":
            resp = client.get(path_and_query, headers=dict(headers))
        else:
            raise AssertionError(f"Unsupported HTTP method: {method}")

        try:
            data = resp.json()
        except Exception:
            data = {"detail": resp.text}
        return resp.status_code, data if isinstance(data, dict) else {"items": data}

    ledger_path = tmp_path / "meeting_output_dispatches.json"
    with output_routing_context(transport=in_process_transport, store_path=ledger_path):
        yield {
            "research_module": research_module,
            "research_client": research_client,
            "evolution_main": evolution_main,
            "evolution_client": evolution_client,
            "governance_main": governance_main,
            "governance_client": governance_client,
            "memory_main": memory_main,
            "memory_client": memory_client,
            "telemetry_store": telemetry_store,
            "telemetry_client": telemetry_client,
            "lesson_gov_service": lesson_gov_service,
            "endorsed_lesson_id": endorsed_lesson_id,
            "persona_client": persona_client,
            "harness_owner": harness_owner,
            "pool_store": pool_store,
            "agora_service": agora_service,
            "agora_client": agora_client,
            "call_log": call_log,
            "ledger_path": ledger_path,
        }


def _all_eight_proposals(endorsed_lesson_id: str) -> list[dict[str, Any]]:
    case_file = _make_case_file([endorsed_lesson_id])
    return [
        {
            "proposal_id": "prop-research-1",
            "meeting_id": MEETING_ID,
            "kind": "research_demand",
            "sponsor_persona_id": SPONSOR,
            "payload": {
                "mandate": "momentum",
                "missing_datasets": ["tw-institutional-flow"],
                "tried_families": ["momentum", "breakout"],
                "short_measure": "effective_bets",
                "pool_version": 1,
            },
            "citations": ["casefile-item-1"],
        },
        {
            "proposal_id": "prop-evolution-1",
            "meeting_id": MEETING_ID,
            "kind": "evolution_proposal",
            "sponsor_persona_id": SPONSOR,
            "payload": {
                "target_type": "candidate_artifact",
                "target_id": "artifact-alpha-v1",
                "target_version": "1.0.0",
                "action_type": "retrain",
                "rationale": "Retrain momentum model on post-regime window.",
            },
            "citations": ["memo-mt1-001"],
        },
        {
            "proposal_id": "prop-harness-1",
            "meeting_id": MEETING_ID,
            "kind": "harness_patch",
            "sponsor_persona_id": SPONSOR,
            "payload": {
                "base_version": 1,
                "rollback_target": 1,
                "patch_type": "threshold",
                "proposed_change": {
                    "cycle_thresholds": {
                        "minimum_evidence_count": 4,
                        "minimum_confidence": 0.85,
                    }
                },
                "expected_effect": "Raise evidence threshold after optimization review.",
            },
            "citations": [{"kind": "memo", "ref": "memo-mt2-001", "moment": MEETING_ID}],
        },
        {
            "proposal_id": "prop-lesson-cand-1",
            "meeting_id": MEETING_ID,
            "kind": "lesson_candidate",
            "sponsor_persona_id": SPONSOR,
            "payload": {
                "scope": "strategy",
                "proposed_change": "Avoid chasing gap-up openings when breadth is negative.",
                "confidence": 0.82,
            },
            "citations": ["ep-101", "ep-102", "ep-103"],
        },
        {
            "proposal_id": "prop-lesson-rule-1",
            "meeting_id": MEETING_ID,
            "kind": "lesson_rule",
            "sponsor_persona_id": SPONSOR,
            "payload": {
                "kind": "gate_check",
                "lesson_ids": [endorsed_lesson_id],
                "case_file": case_file,
                "expected_effect": "Require dual regime confirmation at validation gate.",
                "gate_check": {
                    "gate": "research_validation",
                    "check_name": "dual_regime_confirmation",
                    "description": "Require positive expectancy across two regimes.",
                    "parameters": {"min_regimes": 2},
                },
            },
            "citations": [endorsed_lesson_id],
        },
        {
            "proposal_id": "prop-pool-dec-1",
            "meeting_id": MEETING_ID,
            "kind": "pool_decision",
            "sponsor_persona_id": SPONSOR,
            "payload": {
                "expected_version": 1,
                "action": "reweight",
                "books": {
                    "strat-member-1": {
                        "checksum": "sha256:" + "a" * 64,
                        "source_ref": "paper-ledger-1",
                        "basis": "underlying_exposure_fraction_net_taiwan_costs_equal_notional",
                        "since_inception": True,
                        "dates": ["2026-10-05", "2026-10-06", "2026-10-07"],
                        "returns": [0.005, -0.002, 0.004],
                    }
                },
                "observations": [
                    {
                        "date": "2026-10-07",
                        "gross_notional": 300000.0,
                        "gross_limit": 1000000.0,
                        "drawdown": 0.01,
                        "drawdown_limit": 0.10,
                    }
                ],
            },
            "citations": ["pool-health-001"],
        },
        {
            "proposal_id": "prop-gov-apv-1",
            "meeting_id": MEETING_ID,
            "kind": "governance_approval",
            "sponsor_persona_id": SPONSOR,
            "payload": {
                "target_type": "strategy_spec",
                "target_id": "strat-spec-quarterly-1",
                "target_version": "1.0.0",
                "risk_level": "medium",
                "rationale": "Propose strategy spec for governance review.",
            },
            "citations": ["memo-mt6-001"],
        },
        {
            "proposal_id": "prop-agora-cand-1",
            "meeting_id": MEETING_ID,
            "kind": "agora_candidate_decision",
            "sponsor_persona_id": None,
            "payload": {
                "interaction_id": MEETING_ID,
                "opinion_id": "opinion-agora-1",
                "measure_id": "measure-agora-1",
                "owner_user_id": "user-a",
            },
            "citations": ["journal-101"],
        },
    ]


def test_dispatch_all_eight_proposal_kinds_to_real_owner_routes_and_read_back_live_status(
    owner_harness: dict[str, Any],
) -> None:
    proposals = _all_eight_proposals(owner_harness["endorsed_lesson_id"])
    assert {p["kind"] for p in proposals} == SUPPORTED_PROPOSAL_KINDS

    meeting = {
        "meeting_id": MEETING_ID,
        "tenant_id": TENANT,
        "meeting_type": "MT-1",
        "chair_persona_id": SPONSOR,
        "participants": [
            {"persona_id": SPONSOR, "role": "chair", "origin": "institutional"},
            {"persona_id": "persona-risk-officer", "role": "risk", "origin": "institutional"},
        ],
        "synthesis": {"proposals": proposals, "outcome": "completed"},
    }

    results = dispatch_proposals(meeting)
    assert len(results) == 8
    by_id = {r["proposal_id"]: r for r in results}

    # 1. Every proposal succeeded, has a downstream_id, and entered at its first state
    expected_initial_states = {
        "prop-research-1": "open",
        "prop-evolution-1": "proposed",
        "prop-harness-1": "draft",
        "prop-lesson-cand-1": "proposed",
        "prop-lesson-rule-1": "pending_governance_decision",
        "prop-pool-dec-1": "requires_approved_envelope",
        "prop-gov-apv-1": "proposed",
        "prop-agora-cand-1": "draft",
    }
    for prop_id, expected_state in expected_initial_states.items():
        res = by_id[prop_id]
        assert res["error"] is None, f"{prop_id} failed: {res['error']}"
        assert res["downstream_id"], f"{prop_id} missing downstream_id"
        assert res["status"] == expected_state
        assert res["status"] not in FORBIDDEN_APPROVED_OR_APPLIED_STATES

    # 2. Verify sponsor persona identity was recorded by each owner
    evo_dec = owner_harness["evolution_main"].store.get(by_id["prop-evolution-1"]["downstream_id"])
    assert evo_dec is not None and evo_dec.created_by_id == SPONSOR
    assert str(getattr(evo_dec.decision_state, "value", evo_dec.decision_state)) == "proposed"

    gov_dec = owner_harness["governance_main"].store.get(by_id["prop-gov-apv-1"]["downstream_id"])
    assert gov_dec is not None and gov_dec.owner_user_id == SPONSOR and gov_dec.persona_id == SPONSOR
    assert str(getattr(gov_dec.decision_state, "value", gov_dec.decision_state)) == "proposed" and gov_dec.decision is None

    harness_state = owner_harness["harness_owner"].read(SPONSOR)
    assert harness_state["active_version"] == 1  # Not activated
    assert harness_state["patches"][by_id["prop-harness-1"]["downstream_id"]]["status"] == "draft"

    pool_v2 = owner_harness["pool_store"].version(SPONSOR, TENANT, 2)
    assert pool_v2["created_by"] == SPONSOR
    assert pool_v2["decision"]["execution_status"] == "requires_approved_envelope"

    # 3. Idempotent replay: calling dispatch_proposals again makes zero new POST calls
    post_count_before = sum(1 for c in owner_harness["call_log"] if c["method"] == "POST")
    replay_results = dispatch_proposals(meeting)
    post_count_after = sum(1 for c in owner_harness["call_log"] if c["method"] == "POST")
    assert post_count_after == post_count_before
    assert replay_results == results

    # 4. Read back live status from each owner route and verify meeting record updates when owner state advances
    for prop in proposals:
        pid = prop["proposal_id"]
        status_info = read_downstream_status(pid)
        assert status_info["downstream_id"] == by_id[pid]["downstream_id"]
        assert status_info["status"] == expected_initial_states[pid]
        assert status_info["updated_at"]

    # Advance several downstream records on their owners and verify read_downstream_status reflects live changes
    # (a) Satisfy research demand via reconcile
    # The member joins strictly after the demand was created, derived from the
    # demand's own created_at so the fixture does not depend on today's date.
    demand_store = owner_harness["research_module"].research_demand_store
    demand = next(
        d for d in demand_store.list(TENANT, SPONSOR) if d["demand_id"] == by_id["prop-research-1"]["downstream_id"]
    )
    created_at = datetime.fromisoformat(demand["created_at"].replace("Z", "+00:00"))
    joined_at = (created_at + timedelta(seconds=1)).isoformat().replace("+00:00", "Z")
    demand_store.reconcile(
        TENANT,
        SPONSOR,
        [{"artifact_ref": "strat-new-1", "joined_at": joined_at}],
    )
    live_research = read_downstream_status("prop-research-1")
    assert live_research["status"] == "satisfied"
    assert meeting["synthesis"]["proposals"][0]["status"] == "satisfied"
    assert meeting["synthesis"]["proposals"][0]["downstream"]["status"] == "satisfied"

    # (b) Precheck harness patch -> previewed
    patch_id = by_id["prop-harness-1"]["downstream_id"]
    owner_harness["harness_owner"].operate(SPONSOR, patch_id, "precheck", SPONSOR)
    live_harness = read_downstream_status("prop-harness-1")
    assert live_harness["status"] == "previewed"
    assert meeting["synthesis"]["proposals"][2]["status"] == "previewed"

    # (c) Submit lesson candidate for review -> pending_review
    lc_id = by_id["prop-lesson-cand-1"]["downstream_id"]
    owner_harness["lesson_gov_service"].submit_review(lc_id, content={"action": "submit_review"})
    live_lesson = read_downstream_status("prop-lesson-cand-1")
    assert live_lesson["status"] == "pending_review"
    assert meeting["synthesis"]["proposals"][3]["status"] == "pending_review"

    # (d) Agora candidate decision -> review_requested
    agora_id = by_id["prop-agora-cand-1"]["downstream_id"]
    cand = owner_harness["agora_service"].store.get(agora_id, TENANT, "user-a")
    assert cand is not None
    owner_harness["agora_service"].decide(
        proposal_id=agora_id,
        command=CandidateDecisionCommand(
            action="accept_for_review",
            reason="Trader accepted candidate for validation review",
            expected_revision=cand["revision"],
            expected_proposal_digest=cand["proposal_digest"],
        ),
        tenant_id=TENANT,
        owner_user_id="user-a",
        actor_id="operator-a",
        expected_etag=owner_harness["agora_service"].store.etag(cand),
        idempotency_key="agora-accept-1",
    )
    live_agora = read_downstream_status("prop-agora-cand-1")
    assert live_agora["status"] == "review_requested"
    assert meeting["synthesis"]["proposals"][7]["status"] == "review_requested"

    listed = list_dispatched_proposals(meeting_id=MEETING_ID)
    assert len(listed) == 8


def test_advisors_and_private_servants_never_sponsor_and_agora_requires_none_sponsor(
    owner_harness: dict[str, Any],
) -> None:
    meeting = {
        "meeting_id": "mtg-sponsor-guard-001",
        "tenant_id": TENANT,
        "participants": [
            {"persona_id": SPONSOR, "role": "chair", "origin": "institutional"},
            {"persona_id": "p-macro-guest", "role": "participant", "origin": "agora_advisor"},
            {
                "persona_id": "p-user-helper",
                "role": "participant",
                "origin": "private_servant",
                "agora_user_id": "user-a",
            },
        ],
        "proposals": [
            {
                "proposal_id": "prop-bad-advisor-roster",
                "meeting_id": "mtg-sponsor-guard-001",
                "kind": "research_demand",
                "sponsor_persona_id": "p-macro-guest",
                "payload": {"mandate": "macro"},
                "citations": ["c1"],
            },
            {
                "proposal_id": "prop-bad-servant-roster",
                "meeting_id": "mtg-sponsor-guard-001",
                "kind": "evolution_proposal",
                "sponsor_persona_id": "p-user-helper",
                "payload": {"target_type": "persona", "target_id": "p-user-helper", "action_type": "retrain"},
                "citations": ["c1"],
            },
            {
                "proposal_id": "prop-bad-advisor-name",
                "meeting_id": "mtg-sponsor-guard-001",
                "kind": "harness_patch",
                "sponsor_persona_id": "agora-advisor-trend",
                "payload": {"base_version": 1},
                "citations": ["c1"],
            },
            {
                "proposal_id": "prop-bad-servant-name",
                "meeting_id": "mtg-sponsor-guard-001",
                "kind": "lesson_candidate",
                "sponsor_persona_id": "private-servant-01",
                "payload": {"scope": "strategy", "proposed_change": "x"},
                "citations": ["c1"],
            },
            {
                "proposal_id": "prop-bad-missing-sponsor",
                "meeting_id": "mtg-sponsor-guard-001",
                "kind": "governance_approval",
                "sponsor_persona_id": None,
                "payload": {"target_type": "strategy_spec", "target_id": "s1"},
                "citations": ["c1"],
            },
            {
                "proposal_id": "prop-bad-agora-with-sponsor",
                "meeting_id": "mtg-sponsor-guard-001",
                "kind": "agora_candidate_decision",
                "sponsor_persona_id": SPONSOR,
                "payload": {"interaction_id": MEETING_ID, "opinion_id": "opinion-agora-1", "measure_id": "measure-agora-1"},
                "citations": ["c1"],
            },
            {
                "proposal_id": "prop-bad-impersonation",
                "meeting_id": "mtg-sponsor-guard-001",
                "kind": "research_demand",
                "sponsor_persona_id": SPONSOR,
                "payload": {"persona_id": "persona-other", "mandate": "momentum"},
                "citations": ["c1"],
            },
        ],
    }

    post_before = sum(1 for c in owner_harness["call_log"] if c["method"] == "POST")
    results = dispatch_proposals(meeting)
    post_after = sum(1 for c in owner_harness["call_log"] if c["method"] == "POST")

    assert post_after == post_before  # Zero owner writes executed for invalid sponsors
    for res in results:
        assert res["status"] == "failed"
        assert res["downstream_id"] is None
        assert res["error"]


def test_dispatch_failure_is_recorded_and_retried_idempotently(
    owner_harness: dict[str, Any],
) -> None:
    base_transport = owner_harness["ledger_path"]
    call_log = owner_harness["call_log"]
    fail_once = {"evolution": True}

    from services.consultation import meeting_outputs as mo_module

    real_transport = mo_module._CONFIGURED_TRANSPORT
    assert real_transport is not None

    def flaky_transport(
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: dict[str, Any] | None,
    ) -> tuple[int, dict[str, Any]]:
        if method == "POST" and "/api/evolution/proposals" in url and fail_once["evolution"]:
            fail_once["evolution"] = False
            call_log.append({"method": "POST", "path": "/api/evolution/proposals", "simulated_failure": True})
            return 503, {"detail": "evolution service temporarily unavailable"}
        return real_transport(method, url, headers, body)

    meeting = {
        "meeting_id": "mtg-retry-001",
        "tenant_id": TENANT,
        "proposals": [
            {
                "proposal_id": "prop-retry-evo-1",
                "meeting_id": "mtg-retry-001",
                "kind": "evolution_proposal",
                "sponsor_persona_id": SPONSOR,
                "payload": {
                    "target_type": "candidate_artifact",
                    "target_id": "artifact-retry-v1",
                    "target_version": "1.0.0",
                    "action_type": "observe",
                    "rationale": "Observe candidate artifact after meeting.",
                },
                "citations": ["memo-retry-001"],
            },
            {
                "proposal_id": "prop-retry-rd-1",
                "meeting_id": "mtg-retry-001",
                "kind": "research_demand",
                "sponsor_persona_id": SPONSOR,
                "payload": {
                    "mandate": "mean_reversion",
                    "missing_datasets": ["tw-borrow"],
                    "tried_families": ["mean_reversion"],
                    "short_measure": "idle_day_share",
                    "pool_version": 1,
                },
                "citations": ["memo-retry-002"],
            },
        ],
    }

    with output_routing_context(transport=flaky_transport, store_path=base_transport):
        # First call: evolution fails, research_demand succeeds
        first_results = dispatch_proposals(meeting)
        by_id_first = {r["proposal_id"]: r for r in first_results}
        assert by_id_first["prop-retry-evo-1"]["status"] == "failed"
        assert by_id_first["prop-retry-evo-1"]["downstream_id"] is None
        assert "503" in str(by_id_first["prop-retry-evo-1"]["error"])
        assert meeting["proposals"][0]["status"] == "failed"
        assert meeting["proposals"][0]["error"] is not None

        assert by_id_first["prop-retry-rd-1"]["status"] == "open"
        assert by_id_first["prop-retry-rd-1"]["downstream_id"] is not None
        rd_id = by_id_first["prop-retry-rd-1"]["downstream_id"]

        failed_read = read_downstream_status("prop-retry-evo-1")
        assert failed_read["status"] == "failed" and failed_read["downstream_id"] is None

        # Second call: retries only the failed evolution proposal and keeps research_demand untouched
        rd_posts_before = sum(1 for c in call_log if c.get("path") == "/api/research/persona-demands" and c["method"] == "POST")
        second_results = dispatch_proposals(meeting)
        rd_posts_after = sum(1 for c in call_log if c.get("path") == "/api/research/persona-demands" and c["method"] == "POST")
        assert rd_posts_after == rd_posts_before  # research_demand was NOT re-dispatched

        by_id_second = {r["proposal_id"]: r for r in second_results}
        assert by_id_second["prop-retry-evo-1"]["status"] == "proposed"
        assert by_id_second["prop-retry-evo-1"]["error"] is None
        assert by_id_second["prop-retry-evo-1"]["downstream_id"] == "evolution-proposal-from-prop-retry-evo-1"
        assert by_id_second["prop-retry-rd-1"]["downstream_id"] == rd_id
        assert meeting["proposals"][0]["status"] == "proposed"
        assert meeting["proposals"][0]["error"] is None


def test_downstream_gates_unchanged_even_when_payload_requests_approved_or_applied(
    owner_harness: dict[str, Any],
) -> None:
    meeting = {
        "meeting_id": "mtg-gate-guard-001",
        "tenant_id": TENANT,
        "proposals": [
            {
                "proposal_id": "prop-gate-lesson-1",
                "meeting_id": "mtg-gate-guard-001",
                "kind": "lesson_candidate",
                "sponsor_persona_id": SPONSOR,
                "payload": {
                    "scope": "strategy",
                    "proposed_change": "Never bypass memory governance gate",
                    "confidence": 0.9,
                    "review_state": "endorsed",
                    "promotion_stage": "live_approved",
                    "target_env": "live",
                },
                "citations": ["ep-201", "ep-202", "ep-203"],
            },
            {
                "proposal_id": "prop-gate-gov-1",
                "meeting_id": "mtg-gate-guard-001",
                "kind": "governance_approval",
                "sponsor_persona_id": SPONSOR,
                "payload": {
                    "target_type": "strategy_spec",
                    "target_id": "strat-spec-gate-1",
                    "target_version": "1.0.0",
                    "risk_level": "high",
                    "decision_state": "decided",
                    "decision": "approved",
                },
                "citations": ["memo-gate-001"],
            },
        ],
    }

    results = dispatch_proposals(meeting)
    by_id = {r["proposal_id"]: r for r in results}
    assert by_id["prop-gate-lesson-1"]["status"] == "proposed"
    assert by_id["prop-gate-gov-1"]["status"] == "proposed"

    lc_record = owner_harness["lesson_gov_service"].store.get(by_id["prop-gate-lesson-1"]["downstream_id"])
    assert lc_record is not None
    assert lc_record["review_state"] == "proposed"
    assert lc_record["promotion_stage"] == "proposed"
    assert lc_record["target_env"] == "paper"

    gov_record = owner_harness["governance_main"].store.get(by_id["prop-gate-gov-1"]["downstream_id"])
    assert gov_record is not None
    assert str(getattr(gov_record.decision_state, "value", gov_record.decision_state)) == "proposed"
    assert gov_record.decision is None


def test_configured_service_tokens_and_real_episode_reference_requirement_for_lesson_candidates(
    owner_harness: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scripts.issue_dev_paper_principals import issue_environment

    dev_tenant = "tenant-dev"
    issued = issue_environment(
        {
            "PANTHEON_ENV": "dev",
            "PANTHEON_DEV_BFF_TENANT_ID": dev_tenant,
            "PANTHEON_DEV_PAPER_PRINCIPALS_AUTHORIZED": "true",
            "PANTHEON_DEV_BFF_JWT_SECRET": SECRET,
            "PANTHEON_DEV_BFF_JWT_ISSUER": ISSUER,
            "PANTHEON_DEV_BFF_JWT_AUDIENCE": AUDIENCE,
        }
    )
    research_jwt = issued["PERSONA_RESEARCH_SERVICE_TOKEN"]
    memory_write_jwt = issued["CONSULTATION_MEMORY_WRITE_TOKEN"]
    memory_read_jwt = issued["CONSULTATION_MEMORY_READ_TOKEN"]
    telemetry_read_jwt = issued["CONSULTATION_TELEMETRY_READ_TOKEN"]

    write_file = tmp_path / "CONSULTATION_MEMORY_WRITE_TOKEN"
    write_file.write_text(memory_write_jwt, encoding="utf-8")
    os.chmod(write_file, 0o600)
    read_file = tmp_path / "CONSULTATION_MEMORY_READ_TOKEN"
    read_file.write_text(memory_read_jwt, encoding="utf-8")
    os.chmod(read_file, 0o600)
    telemetry_read_file = tmp_path / "CONSULTATION_TELEMETRY_READ_TOKEN"
    telemetry_read_file.write_text(telemetry_read_jwt, encoding="utf-8")
    os.chmod(telemetry_read_file, 0o600)

    monkeypatch.setenv("PANTHEON_RESEARCH_SERVICE_TOKEN", research_jwt)
    monkeypatch.setenv("CONSULTATION_MEMORY_WRITE_TOKEN_FILE", str(write_file))
    monkeypatch.setenv("CONSULTATION_MEMORY_READ_TOKEN_FILE", str(read_file))
    monkeypatch.setenv("CONSULTATION_TELEMETRY_READ_TOKEN_FILE", str(telemetry_read_file))

    ep_uuid_1 = str(uuid.uuid4())
    ep_uuid_2 = str(uuid.uuid4())
    ep_uuid_3 = str(uuid.uuid4())
    unverified_full_shape_id = str(uuid.uuid4())
    telemetry_store: TradeEpisodeProjectionStore = owner_harness["telemetry_store"]
    for ep_id, reg in (("ep-dev-301", "bull"), ("ep-dev-302", "bear"), ("ep-dev-303", "bull")):
        _seed_telemetry_episode(telemetry_store, ep_id, tenant_id=dev_tenant, persona_id=SPONSOR, regime=reg)
    verified_ep_1 = _seed_telemetry_episode(telemetry_store, ep_uuid_1, tenant_id=dev_tenant, persona_id=SPONSOR, regime="bull")
    verified_ep_2 = _seed_telemetry_episode(telemetry_store, ep_uuid_2, tenant_id=dev_tenant, persona_id=SPONSOR, regime="bear")
    verified_ep_3 = _seed_telemetry_episode(telemetry_store, ep_uuid_3, tenant_id=dev_tenant, persona_id=SPONSOR, regime="bull")
    foreign_persona_ep = _seed_telemetry_episode(
        telemetry_store,
        "ep-foreign-persona",
        tenant_id=dev_tenant,
        persona_id="persona-other",
        regime="bull",
    )
    _seed_telemetry_episode(
        telemetry_store,
        "ep-foreign-tenant",
        tenant_id="tenant-other",
        persona_id=SPONSOR,
        regime="bear",
    )
    # Full-shape candidate matching TradeEpisodeProjection schema, tenant, and sponsor persona,
    # but NOT present in the authoritative Telemetry store.
    unverified_full_shape_ep = {
        **copy.deepcopy(verified_ep_1),
        "trade_episode_id": unverified_full_shape_id,
    }

    meeting = {
        "meeting_id": "mtg-hosted-tokens-001",
        "tenant_id": dev_tenant,
        "case_file_items": [
            {
                "item_id": "facts:strategy_pool:persona-alpha@1",
                "group": "facts",
                "kind": "strategy_pool",
                "source_owner": "persona",
                "source_id": "persona-alpha@1",
                "excerpt": '{"pool_version":1,"members":[{"artifact_ref":"strat-member-1","stage":"active"}]}',
                "subject_fields": {"pool_version": 1},
            },
            verified_ep_1,
            verified_ep_2,
            verified_ep_3,
            unverified_full_shape_ep,
            foreign_persona_ep,
        ],
        "proposals": [
            {
                "proposal_id": "prop-hosted-rd-1",
                "meeting_id": "mtg-hosted-tokens-001",
                "kind": "research_demand",
                "sponsor_persona_id": SPONSOR,
                "payload": {
                    "mandate": "momentum",
                    "missing_datasets": [],
                    "tried_families": ["momentum"],
                    "short_measure": "effective_bets",
                    "pool_version": 1,
                },
                "citations": ["facts:strategy_pool:persona-alpha@1"],
            },
            {
                "proposal_id": "prop-hosted-lc-valid-citations",
                "meeting_id": "mtg-hosted-tokens-001",
                "kind": "lesson_candidate",
                "sponsor_persona_id": SPONSOR,
                "payload": {
                    "scope": "strategy",
                    "proposed_change": "Lesson candidate citing three real episode references verified via Telemetry",
                    "confidence": 0.84,
                },
                "citations": [
                    "facts:strategy_pool:persona-alpha@1",
                    "ep-dev-301",
                    "ep-dev-302",
                    "ep-dev-301",
                    "ep-dev-303",
                ],
            },
            {
                "proposal_id": "prop-hosted-lc-valid-verified-evidence",
                "meeting_id": "mtg-hosted-tokens-001",
                "kind": "lesson_candidate",
                "sponsor_persona_id": SPONSOR,
                "payload": {
                    "scope": "strategy",
                    "proposed_change": "Lesson candidate passing full-shape TradeEpisodeProjection candidates verified via Telemetry GET",
                    "confidence": 0.86,
                    "trade_episode_ids": [verified_ep_1, verified_ep_2, verified_ep_3],
                },
                "citations": [ep_uuid_1, ep_uuid_2, ep_uuid_3, ep_uuid_1, "ep-foreign-persona"],
            },
            {
                "proposal_id": "prop-hosted-lc-unverified-full-shape",
                "meeting_id": "mtg-hosted-tokens-001",
                "kind": "lesson_candidate",
                "sponsor_persona_id": SPONSOR,
                "payload": {
                    "scope": "strategy",
                    "proposed_change": "Full-shape candidate absent from Telemetry must fail before Memory POST",
                    "confidence": 0.85,
                    "trade_episode_ids": [verified_ep_1, verified_ep_2, unverified_full_shape_ep],
                },
                "citations": [unverified_full_shape_ep],
            },
            {
                "proposal_id": "prop-hosted-lc-non-episode-citation",
                "meeting_id": "mtg-hosted-tokens-001",
                "kind": "lesson_candidate",
                "sponsor_persona_id": SPONSOR,
                "payload": {
                    "scope": "strategy",
                    "proposed_change": "Non-episode strategy-pool citation must not be converted into episode UUIDs",
                    "confidence": 0.84,
                },
                "citations": ["facts:strategy_pool:persona-alpha@1"],
            },
            {
                "proposal_id": "prop-hosted-lc-no-evidence",
                "meeting_id": "mtg-hosted-tokens-001",
                "kind": "lesson_candidate",
                "sponsor_persona_id": SPONSOR,
                "payload": {
                    "scope": "strategy",
                    "proposed_change": "No-evidence lesson candidate must fail closed without placeholder padding",
                    "confidence": 0.81,
                },
                "citations": [],
            },
            {
                "proposal_id": "prop-hosted-lc-insufficient-episodes",
                "meeting_id": "mtg-hosted-tokens-001",
                "kind": "lesson_candidate",
                "sponsor_persona_id": SPONSOR,
                "payload": {
                    "scope": "strategy",
                    "proposed_change": "Two distinct episodes with duplicates must not be padded to three",
                    "confidence": 0.80,
                },
                "citations": ["ep-dev-301", "ep-dev-302", "ep-dev-301", "facts:strategy_pool:persona-alpha@1"],
            },
            {
                "proposal_id": "prop-hosted-lc-missing-and-foreign-episodes",
                "meeting_id": "mtg-hosted-tokens-001",
                "kind": "lesson_candidate",
                "sponsor_persona_id": SPONSOR,
                "payload": {
                    "scope": "strategy",
                    "proposed_change": "Missing, foreign-persona, and foreign-tenant episodes must be rejected before Memory submission",
                    "confidence": 0.83,
                    "trade_episode_ids": [
                        "ep-dev-301",
                        "ep-dev-302",
                        "ep-missing-404",
                        "ep-foreign-persona",
                        "ep-foreign-tenant",
                    ],
                },
                "citations": ["ep-missing-404", "ep-foreign-persona", "ep-foreign-tenant"],
            },
        ],
    }

    candidates_before = len(owner_harness["lesson_gov_service"].store.list())
    owner_harness["call_log"].clear()
    results = dispatch_proposals(meeting)
    by_id = {r["proposal_id"]: r for r in results}

    # 1. Research demand and the two valid lesson_candidate proposals succeed
    assert by_id["prop-hosted-rd-1"]["error"] is None
    assert by_id["prop-hosted-rd-1"]["status"] == "open"
    assert by_id["prop-hosted-lc-valid-citations"]["error"] is None
    assert by_id["prop-hosted-lc-valid-citations"]["status"] == "proposed"
    assert by_id["prop-hosted-lc-valid-verified-evidence"]["error"] is None
    assert by_id["prop-hosted-lc-valid-verified-evidence"]["status"] == "proposed"

    # 2. Unverified full-shape candidate, non-episode citation, no-evidence, <3 distinct episodes, and missing/foreign episodes fail closed before Memory submission
    for failed_pid, expected_count in (
        ("prop-hosted-lc-unverified-full-shape", 2),
        ("prop-hosted-lc-non-episode-citation", 0),
        ("prop-hosted-lc-no-evidence", 0),
        ("prop-hosted-lc-insufficient-episodes", 2),
        ("prop-hosted-lc-missing-and-foreign-episodes", 2),
    ):
        assert by_id[failed_pid]["status"] == "failed"
        assert by_id[failed_pid]["downstream_id"] is None
        assert (
            by_id[failed_pid]["error"]
            == "lesson_candidate requires at least 3 distinct supporting trade_episode_ids "
            f"from input or verified evidence (got {expected_count})"
        )

    rd_call = next(c for c in owner_harness["call_log"] if c["path"] == "/api/research/persona-demands" and c["method"] == "POST")
    assert rd_call["headers"]["Authorization"] == f"Bearer {research_jwt}"
    lc_calls = [c for c in owner_harness["call_log"] if c["path"] == "/api/memory/trade-lessons" and c["method"] == "POST"]
    assert len(lc_calls) == 2
    for lc_call in lc_calls:
        assert lc_call["headers"]["Authorization"] == f"Bearer {memory_write_jwt}"

    telemetry_calls = [c for c in owner_harness["call_log"] if c["path"].startswith("/api/telemetry/trade-episodes/") and c["method"] == "GET"]
    assert telemetry_calls
    for tel_call in telemetry_calls:
        assert tel_call["headers"]["Authorization"] == f"Bearer {telemetry_read_jwt}"
    # Every selected candidate ID (including full-shape candidates) was verified via Telemetry owner GET
    fetched_paths = {c["path"] for c in telemetry_calls}
    assert f"/api/telemetry/trade-episodes/{ep_uuid_1}" in fetched_paths
    assert f"/api/telemetry/trade-episodes/{ep_uuid_2}" in fetched_paths
    assert f"/api/telemetry/trade-episodes/{ep_uuid_3}" in fetched_paths
    assert f"/api/telemetry/trade-episodes/{unverified_full_shape_id}" in fetched_paths

    # Only the two valid candidates were persisted in Memory, with their exact real episode IDs
    assert len(owner_harness["lesson_gov_service"].store.list()) == candidates_before + 2
    lc_id_1 = by_id["prop-hosted-lc-valid-citations"]["downstream_id"]
    lc_record_1 = owner_harness["lesson_gov_service"].store.get(lc_id_1)
    assert lc_record_1 is not None
    assert lc_record_1["trade_episode_ids"] == ["ep-dev-301", "ep-dev-302", "ep-dev-303"]

    lc_id_2 = by_id["prop-hosted-lc-valid-verified-evidence"]["downstream_id"]
    lc_record_2 = owner_harness["lesson_gov_service"].store.get(lc_id_2)
    assert lc_record_2 is not None
    assert lc_record_2["trade_episode_ids"] == [ep_uuid_1, ep_uuid_2, ep_uuid_3]

    # Live readback succeeds using CONSULTATION_MEMORY_READ_TOKEN_FILE
    live_lc = read_downstream_status("prop-hosted-lc-valid-citations")
    assert live_lc["status"] == "proposed"
    assert live_lc["downstream_id"] == lc_id_1
    lc_get_call = next(c for c in owner_harness["call_log"] if c["path"].startswith("/api/memory/trade-lessons/") and c["method"] == "GET")
    assert lc_get_call["headers"]["Authorization"] == f"Bearer {memory_read_jwt}"

    # 3. Issued CONSULTATION_TELEMETRY_READ_TOKEN is denied on all real Telemetry write routes
    telemetry_client = owner_harness["telemetry_client"]
    tel_headers = {"Authorization": f"Bearer {telemetry_read_jwt}", "X-Tenant-Id": dev_tenant}
    for write_path in (
        "/api/telemetry/ingest",
        "/api/telemetry/ingest/batch",
        "/api/v1/telemetry/infrastructure-health",
        "/api/v1/telemetry/heartbeats",
        "/api/telemetry/replay",
    ):
        write_resp = telemetry_client.post(write_path, json={}, headers=tel_headers)
        assert write_resp.status_code == 403
        assert write_resp.get_json()["error"]["code"] == "AUTH_FORBIDDEN"

    # 4. When consultation telemetry read credentials are unconfigured, no fallback JWT is minted
    # and missing configuration reports unavailable evidence before any Memory POST.
    for env_key in (
        "CONSULTATION_TELEMETRY_READ_TOKEN",
        "CONSULTATION_TELEMETRY_READ_TOKEN_FILE",
        "PANTHEON_TELEMETRY_SERVICE_TOKEN",
        "PANTHEON_TELEMETRY_SERVICE_TOKEN_FILE",
    ):
        monkeypatch.delenv(env_key, raising=False)

    unconfigured_meeting = {
        "meeting_id": "mtg-unconfigured-telemetry-001",
        "tenant_id": dev_tenant,
        "proposals": [
            {
                "proposal_id": "prop-lc-unconfigured-telemetry",
                "meeting_id": "mtg-unconfigured-telemetry-001",
                "kind": "lesson_candidate",
                "sponsor_persona_id": SPONSOR,
                "payload": {
                    "scope": "strategy",
                    "proposed_change": "Unconfigured telemetry credential must not mint fallback JWT",
                    "confidence": 0.85,
                    "trade_episode_ids": [verified_ep_1, verified_ep_2, verified_ep_3],
                },
                "citations": ["ep-dev-301", "ep-dev-302", "ep-dev-303"],
            }
        ],
    }
    owner_harness["call_log"].clear()
    unconf_results = dispatch_proposals(unconfigured_meeting)
    assert len(unconf_results) == 1
    assert unconf_results[0]["status"] == "failed"
    assert unconf_results[0]["downstream_id"] is None
    assert (
        unconf_results[0]["error"]
        == "lesson_candidate requires at least 3 distinct supporting trade_episode_ids "
        "from input or verified evidence (got 0)"
    )
    assert owner_harness["call_log"] == []


@pytest.mark.parametrize("failure_mode", ["missing", "unsafe_mode", "revoked_empty"])
def test_configured_token_file_failures_fail_closed_without_alias_or_jwt_fallback(
    owner_harness: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    failure_mode: str,
) -> None:
    """A configured missing, unsafe, or revoked *_FILE credential must fail closed.

    Even when lower-priority alias tokens and JWT signing secrets are present in
    the environment, dispatch_proposals must record a dispatch failure and send
    zero outbound HTTP requests rather than falling back to an alias or minting
    a synthetic JWT.
    """
    from services.consultation.meeting_outputs import MeetingOutputRoutingError, _mint_jwt

    alias_memory_jwt = _mint_jwt(
        subject="pantheon-dev-consultation-memory-writer",
        tenant_id=TENANT,
        roles=["consultation-svc"],
        secret=SECRET,
        issuer=ISSUER,
        audience=AUDIENCE,
        extra_claims={"marker": "alias-memory-token-must-not-be-used"},
    )
    alias_research_jwt = _mint_jwt(
        subject="persona-pool-cycle",
        tenant_id=TENANT,
        roles=["viewer"],
        secret=SECRET,
        issuer=ISSUER,
        audience=AUDIENCE,
        extra_claims={"marker": "alias-research-token-must-not-be-used"},
    )

    bad_mem_file = tmp_path / f"CONSULTATION_MEMORY_WRITE_TOKEN_{failure_mode}"
    bad_res_file = tmp_path / f"PERSONA_RESEARCH_SERVICE_TOKEN_{failure_mode}"
    if failure_mode == "unsafe_mode":
        bad_mem_file.write_text(alias_memory_jwt, encoding="utf-8")
        os.chmod(bad_mem_file, 0o644)
        bad_res_file.write_text(alias_research_jwt, encoding="utf-8")
        os.chmod(bad_res_file, 0o644)
    elif failure_mode == "revoked_empty":
        bad_mem_file.write_text("   \n", encoding="utf-8")
        os.chmod(bad_mem_file, 0o600)
        bad_res_file.write_text("", encoding="utf-8")
        os.chmod(bad_res_file, 0o600)

    # Configure higher-priority *_FILE paths to the broken files while also
    # populating fallback aliases and JWT secrets to prove no fallback occurs.
    monkeypatch.setenv("CONSULTATION_MEMORY_WRITE_TOKEN_FILE", str(bad_mem_file))
    monkeypatch.setenv("PANTHEON_MEMORY_AUTH_TOKEN", alias_memory_jwt)
    monkeypatch.setenv("PANTHEON_MEMORY_JWT_SECRET", SECRET)

    monkeypatch.setenv("PERSONA_RESEARCH_SERVICE_TOKEN_FILE", str(bad_res_file))
    monkeypatch.setenv("PANTHEON_RESEARCH_SERVICE_TOKEN", alias_research_jwt)
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", SECRET)

    meeting = {
        "meeting_id": f"mtg-fail-closed-{failure_mode}",
        "tenant_id": TENANT,
        "proposals": [
            {
                "proposal_id": f"prop-fc-rd-{failure_mode}",
                "meeting_id": f"mtg-fail-closed-{failure_mode}",
                "kind": "research_demand",
                "sponsor_persona_id": SPONSOR,
                "payload": {
                    "mandate": "momentum",
                    "missing_datasets": [],
                    "tried_families": ["momentum"],
                    "short_measure": "effective_bets",
                    "pool_version": 1,
                },
                "citations": ["facts:strategy_pool:persona-alpha@1"],
            },
            {
                "proposal_id": f"prop-fc-lc-{failure_mode}",
                "meeting_id": f"mtg-fail-closed-{failure_mode}",
                "kind": "lesson_candidate",
                "sponsor_persona_id": SPONSOR,
                "payload": {
                    "scope": "strategy",
                    "proposed_change": "Must not mint fallback JWT when token file fails",
                    "confidence": 0.85,
                },
                "citations": ["ep-301", "ep-302", "ep-303"],
            },
        ],
    }

    owner_harness["call_log"].clear()
    results = dispatch_proposals(meeting)
    by_id = {r["proposal_id"]: r for r in results}

    for pid in (f"prop-fc-rd-{failure_mode}", f"prop-fc-lc-{failure_mode}"):
        assert by_id[pid]["status"] == "failed"
        assert by_id[pid]["downstream_id"] is None
        assert by_id[pid]["error"] == "Configured service credential unavailable"

    # Zero HTTP requests were sent to any owner (no alias token, no minted JWT).
    assert owner_harness["call_log"] == []

    # After repairing the configured files in place with valid mode-0600 tokens,
    # retrying dispatch_proposals succeeds and uses the file tokens.
    bad_mem_file.write_text(alias_memory_jwt, encoding="utf-8")
    os.chmod(bad_mem_file, 0o600)
    bad_res_file.write_text(alias_research_jwt, encoding="utf-8")
    os.chmod(bad_res_file, 0o600)

    retry_results = dispatch_proposals(meeting)
    retry_by_id = {r["proposal_id"]: r for r in retry_results}
    assert retry_by_id[f"prop-fc-rd-{failure_mode}"]["status"] == "open"
    assert retry_by_id[f"prop-fc-rd-{failure_mode}"]["error"] is None
    assert retry_by_id[f"prop-fc-lc-{failure_mode}"]["status"] == "proposed"
    assert retry_by_id[f"prop-fc-lc-{failure_mode}"]["error"] is None

    # Configuring a broken CONSULTATION_MEMORY_READ_TOKEN_FILE also fails closed
    # on read_downstream_status even when CONSULTATION_MEMORY_WRITE_TOKEN_FILE is valid.
    bad_read_file = tmp_path / f"CONSULTATION_MEMORY_READ_TOKEN_{failure_mode}"
    if failure_mode == "unsafe_mode":
        bad_read_file.write_text(alias_memory_jwt, encoding="utf-8")
        os.chmod(bad_read_file, 0o644)
    elif failure_mode == "revoked_empty":
        bad_read_file.write_text("", encoding="utf-8")
        os.chmod(bad_read_file, 0o600)
    monkeypatch.setenv("CONSULTATION_MEMORY_READ_TOKEN_FILE", str(bad_read_file))

    owner_harness["call_log"].clear()
    with pytest.raises(MeetingOutputRoutingError, match="Configured service credential unavailable"):
        read_downstream_status(f"prop-fc-lc-{failure_mode}")
    assert owner_harness["call_log"] == []


# --- CONSULT-PROPOSAL-LIST-OWNER-READS-20261224: one owner read per question ---

_LIST_T0 = datetime(2026, 11, 1, tzinfo=timezone.utc)


class _Meetings:
    def __init__(self, proposals: list[dict[str, Any]]) -> None:
        self.meeting = {"meeting_id": MEETING_ID, "tenant_id": TENANT, "synthesis": {"proposals": proposals}}

    def list_meetings(self) -> list[dict[str, Any]]:
        return [copy.deepcopy(self.meeting)]


def _ledger_row(pid: str, persona: str, demand_id: str | None, status: str, at: str) -> dict[str, Any]:
    return {
        "proposal_id": pid, "meeting_id": MEETING_ID, "tenant_id": TENANT, "kind": "research_demand",
        "sponsor_persona_id": persona, "downstream_target": "/api/research/persona-demands",
        "downstream_id": demand_id, "status": status, "error": None if demand_id else "owner refused",
        "updated_at": at, "dispatched_at": at if demand_id else None, "attempt_count": 1,
        "idempotency_key": f"meeting-output:{MEETING_ID}:{pid}", "request_meta": {},
    }


def _hosted_shape(tmp_path: Path) -> dict[str, Any]:
    """The hosted ledger of 2026-12-24: 6 research_demand proposals and 17 action receipts."""
    clock = {"now": _LIST_T0}
    demands = ResearchDemandStore(tmp_path / "research_demands.json", now=lambda: clock["now"])

    def open_demand(persona: str) -> dict[str, Any]:
        return demands.open(TENANT, {
            "persona_id": persona, "mandate": "paper mandate", "missing_datasets": ["tw_intraday_kbar"],
            "tried_families": [], "short_measure": "effective_bets", "pool_version": 0})

    a, b = open_demand("persona-a"), open_demand("persona-b")
    clock["now"] = _LIST_T0 + timedelta(days=40)
    c = open_demand("persona-c")
    rows = [_ledger_row(f"prop-a{n}", "persona-a", a["demand_id"], "expired", a["created_at"]) for n in (1, 2, 3)]
    rows += [
        _ledger_row("prop-b", "persona-b", b["demand_id"], "expired", b["created_at"]),
        _ledger_row("prop-c-failed", "persona-c", None, "failed", c["created_at"]),
        _ledger_row("prop-c-open", "persona-c", c["demand_id"], "open", c["created_at"]),
    ]
    records = {row["proposal_id"]: row for row in rows}
    records.update({
        f"action-receipt-{n}": {"request": {"review": n}, "receipt": {"status": "recorded"}} for n in range(17)
    })
    ledger = tmp_path / "meeting_output_dispatches.json"
    ledger.write_text(json.dumps({"proposals": records}, indent=2, sort_keys=True), encoding="utf-8")
    proposals = [
        {
            "proposal_id": row["proposal_id"], "meeting_id": MEETING_ID, "kind": row["kind"],
            "sponsor_persona_id": row["sponsor_persona_id"], "payload": {"short_measure": "effective_bets"},
            "citations": ["ooda://packet-1"],
            "downstream": {"target": row["downstream_target"], "id": row["downstream_id"], "status": row["status"]},
        }
        for row in rows
    ]
    urls: list[str] = []
    failures: dict[str, Any] = {}

    def transport(method: str, url: str, headers: Mapping[str, str], body: Any) -> tuple[int, dict[str, Any]]:
        assert method == "GET"
        urls.append(url)
        persona = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["persona_id"][0]
        if persona in failures:
            if isinstance(failures[persona], Exception):
                raise failures[persona]
            return failures[persona], {"detail": "owner unavailable"}
        return 200, {"demands": demands.list(TENANT, persona)}

    return {
        "clock": clock, "demands": demands, "store": _Meetings(proposals), "ledger": ledger, "urls": urls,
        "failures": failures, "transport": transport, "c_demand": c,
    }


def _list(shape: Mapping[str, Any], **filters: Any) -> list[dict[str, Any]]:
    shape["urls"].clear()
    with output_routing_context(transport=shape["transport"], store_path=shape["ledger"]):
        return list_meeting_proposals_view(shape["store"], tenant_id=TENANT, **filters)["items"]


def _statuses(items: list[dict[str, Any]]) -> dict[str, str]:
    return {item["proposal_id"]: item["downstream"]["status"] for item in items}


_HOSTED_STATUSES = {
    "prop-a1": "expired", "prop-a2": "expired", "prop-a3": "expired", "prop-b": "expired",
    "prop-c-failed": "failed", "prop-c-open": "open",
}


def test_hosted_shape_list_read_sends_one_owner_request_and_keeps_the_body(tmp_path: Path) -> None:
    shape = _hosted_shape(tmp_path)

    items = _list(shape)

    assert len(shape["urls"]) == 1 and shape["urls"][0].endswith("persona_id=persona-c")
    assert items == shape["store"].meeting["synthesis"]["proposals"]
    assert _statuses(items) == _HOSTED_STATUSES
    assert set(_statuses(_list(shape, status="open"))) == {"prop-c-open"}
    assert set(_statuses(_list(shape, status="expired"))) == {"prop-a1", "prop-a2", "prop-a3", "prop-b"}
    assert set(_statuses(_list(shape, persona_id="persona-c"))) == {"prop-c-failed", "prop-c-open"}
    assert len(_list(shape, meeting_id=MEETING_ID)) == 6
    assert _list(shape, meeting_id="another-meeting") == []


@pytest.mark.parametrize("outcome", ["satisfied", "expired"])
def test_open_demand_shows_its_new_status_on_the_next_list_read(tmp_path: Path, outcome: str) -> None:
    shape = _hosted_shape(tmp_path)
    assert _statuses(_list(shape))["prop-c-open"] == "open"
    if outcome == "satisfied":
        joined_at = (shape["clock"]["now"] + timedelta(seconds=1)).isoformat()
        shape["demands"].reconcile(TENANT, "persona-c", [{"artifact_ref": "strat-1", "joined_at": joined_at}])
    else:
        shape["clock"]["now"] += timedelta(days=31)

    assert _statuses(_list(shape, status=outcome))["prop-c-open"] == outcome
    assert len(shape["urls"]) == 1
    # The new status is final, so the read after it needs no owner request at all.
    assert _statuses(_list(shape))["prop-c-open"] == outcome
    assert shape["urls"] == []


def test_ledger_is_rewritten_only_when_the_owner_answer_changes(tmp_path: Path) -> None:
    shape = _hosted_shape(tmp_path)
    ledger = shape["ledger"]
    os.utime(ledger, ns=(1_000_000_000, 1_000_000_000))
    before = ledger.read_bytes()

    _list(shape)
    _list(shape)

    assert ledger.read_bytes() == before and ledger.stat().st_mtime_ns == 1_000_000_000

    shape["clock"]["now"] += timedelta(days=31)
    _list(shape)

    records = json.loads(ledger.read_text(encoding="utf-8"))["proposals"]
    assert records["prop-c-open"]["status"] == "expired" and ledger.stat().st_mtime_ns != 1_000_000_000
    assert [key for key in records if key.startswith("action-receipt-")] and len(records) == 23
    assert records["action-receipt-0"] == {"request": {"review": 0}, "receipt": {"status": "recorded"}}
    os.utime(ledger, ns=(2_000_000_000, 2_000_000_000))
    _list(shape)
    assert ledger.stat().st_mtime_ns == 2_000_000_000


@pytest.mark.parametrize("failure", [TimeoutError("owner timed out"), 503])
def test_failed_owner_url_is_asked_once_and_leaves_other_proposals_alone(tmp_path: Path, failure: Any) -> None:
    shape = _hosted_shape(tmp_path)
    records = json.loads(shape["ledger"].read_text(encoding="utf-8"))["proposals"]
    for n in (1, 2, 3):  # still open in the ledger, so all three need the same failing URL
        records[f"prop-a{n}"]["status"] = "open"
        shape["store"].meeting["synthesis"]["proposals"][n - 1]["downstream"]["status"] = "open"
    shape["ledger"].write_text(json.dumps({"proposals": records}), encoding="utf-8")
    shape["failures"]["persona-a"] = failure

    items = _list(shape)

    assert sorted(url.rsplit("=", 1)[-1] for url in shape["urls"]) == ["persona-a", "persona-c"]
    assert items == shape["store"].meeting["synthesis"]["proposals"]
    # The next request asks again: a failure is not remembered across reads.
    del shape["failures"]["persona-a"]
    assert _statuses(_list(shape))["prop-a1"] == "expired"
    assert len(shape["urls"]) == 2


def test_only_owner_final_statuses_are_answered_from_the_ledger(tmp_path: Path) -> None:
    calls: list[str] = []

    def transport(method: str, url: str, headers: Mapping[str, str], body: Any) -> tuple[int, dict[str, Any]]:
        calls.append(url)
        return 503, {"detail": "owner unavailable"}

    ledger = tmp_path / "meeting_output_dispatches.json"
    final = {
        "research_demand": ["expired", "satisfied"],
        "evolution_proposal": ["superseded"],
        "harness_patch": ["rolled_back", "governance_required"],
        "lesson_candidate": ["rejected", "quarantined", "expired", "merged"],
        "lesson_rule": ["harness_proposed", "pending_governance_decision"],
        "pool_decision": ["refused", "applied"],
        "governance_approval": ["revoked", "superseded"],
        "agora_candidate_decision": ["approved", "rejected", "cancelled"],
    }
    live = {
        "research_demand": "open",
        "evolution_proposal": "executed",
        "harness_patch": "observed",
        "lesson_candidate": "endorsed",
        "lesson_rule": "governance_delivery_pending",
        "pool_decision": "requires_approved_envelope",
        "governance_approval": "rejected",
        "agora_candidate_decision": "deferred",
    }
    assert set(final) == set(live) == SUPPORTED_PROPOSAL_KINDS
    cases = [(kind, status, True) for kind, statuses in final.items() for status in statuses]
    cases += [(kind, status, False) for kind, status in live.items()]
    for kind, status, is_final in cases:
        row = {**_ledger_row("prop-1", SPONSOR, "downstream:v1", status, "2026-12-01T00:00:00Z"), "kind": kind}
        ledger.write_text(json.dumps({"proposals": {"prop-1": row}}), encoding="utf-8")
        calls.clear()
        if is_final:
            answer = read_downstream_status("prop-1", store_path=ledger, transport=transport)
            assert (answer["status"], calls) == (status, []), kind
        else:
            with pytest.raises(MeetingOutputRoutingError):
                read_downstream_status("prop-1", store_path=ledger, transport=transport)
            assert len(calls) == 1, (kind, status)


def test_action_source_refs_error_and_dispatch_rejects_prior_work_preserving_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from services.consultation.meeting_outputs import (
        _DispatchLedger,
        action_source_refs_error,
        dispatch_meeting_actions,
    )

    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", "test-action-secret-with-enough-length")
    tid = "rt-action-02c80692d05b699eefcffe7e2a8ee4dc"
    meeting: dict[str, Any] = {
        "tenant_id": "tenant-a",
        "meeting_id": "mtg-refs",
        "meeting_series": {"meeting_type": "MT-1", "subject_ref": "pool:p1"},
        "prior_actions": [{"action_id": tid, "ticket_id": tid}],
        "case_file": {
            "groups": {
                "facts": {"items": [{"item_id": "facts:pool:p1@1"}]},
                "meeting_actions": {
                    "items": [{"item_id": "custom-prior-id", "source_kind": "meeting_action"}]
                },
            }
        },
    }
    assert action_source_refs_error(["facts:pool:p1@1"], meeting) is None
    for bad in (
        [f"meeting_action:{tid}"],
        ["facts:pool:p1@1", f"meeting_action:{tid}"],
        [f"facts:meeting_action_ticket:{tid}"],
        [f"facts:meeting_action_result:{tid}"],
        ["custom-prior-id"],
        [tid],
    ):
        assert action_source_refs_error(bad, meeting) == "prior_submission_not_source_support", bad

    ledger = tmp_path / "dispatch.json"
    hist_tid = "rt-action-" + "a" * 32
    hist_receipt = {
        "action_id": hist_tid,
        "ticket_id": hist_tid,
        "state": "open",
        "downstream": {"target": "research_tickets", "id": hist_tid},
        "dispatch_error": None,
    }
    _DispatchLedger(ledger).put(
        "meeting-action:tenant-a:mtg-refs:hist-mixed", {"receipt": hist_receipt}
    )
    base_action = {
        "assignee": "p1",
        "assignee_kind": "persona",
        "deliverable": "D",
        "acceptance_criterion": "C",
        "due_at": "2026-12-31T00:00:00Z",
    }
    meeting["synthesis"] = {
        "actions": [
            {**base_action, "source_action_id": "hist-mixed", "source_refs": ["facts:pool:p1@1", f"meeting_action:{tid}"]},
            {**base_action, "source_action_id": "new-mixed", "source_refs": ["facts:pool:p1@1", f"meeting_action:{tid}"]},
            {**base_action, "source_action_id": "new-sole", "source_refs": [f"meeting_action:{tid}"]},
        ]
    }
    calls: list[str] = []

    def no_call(method: str, url: str, headers: Mapping[str, str], body: Any) -> tuple[int, dict[str, Any]]:
        calls.append(f"{method} {url}")
        return 500, {}

    results = dispatch_meeting_actions(meeting, transport=no_call, store_path=ledger)
    assert calls == []
    assert results[0]["ticket_id"] == hist_tid and results[0]["state"] == "open"
    assert results[1]["state"] == "rejected"
    assert results[1]["rejection_reason"] == "prior_submission_not_source_support"
    assert results[2]["state"] == "rejected"
    assert results[2]["rejection_reason"] == "prior_submission_not_source_support"


def test_read_meeting_actions_ignores_legacy_completed_lanes_and_keeps_bounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from services.consultation.meeting_outputs import read_meeting_actions

    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", "test-action-secret-with-enough-length")
    seen_states: list[str] = []

    def transport(method: str, url: str, headers: Mapping[str, str], body: Any) -> tuple[int, dict[str, Any]]:
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        seen_states.append(q["action_state"][0])
        return 200, {"data": [], "page_info": {"next_page_token": None}}

    meeting = {
        "tenant_id": "tenant-a",
        "meeting_id": "mtg-legacy",
        "meeting_series": {"meeting_type": "MT-1", "subject_ref": "pool:p1"},
        "action_review_scan": {
            "started_at": "2026-12-17T10:04:35Z",
            "completed_lanes": ["reviewed", "submitted"],
            "page_tokens": {"outstanding": "scope:rt-action-" + "1" * 32, "reviewed": None, "submitted": None},
            "evidence_failed": False,
        },
    }
    res = read_meeting_actions(meeting, transport=transport)
    assert res["status"] == "ok"
    assert seen_states == ["open,in_progress,waiting_for_input,returned", "submitted", "accepted"]
    assert res["scan"]["completed_lanes"] == []
    assert res["scan"]["page_tokens"] == {"outstanding": "scope:rt-action-" + "1" * 32}


def test_partition_action_source_refs_preserves_order_and_deduplicates() -> None:
    from services.consultation.meeting_outputs import partition_action_source_refs, prior_work_visible_refs

    tid = "rt-action-02c80692d05b699eefcffe7e2a8ee4dc"
    meeting = {
        "tenant_id": "tenant-a",
        "prior_actions": [{"action_id": tid, "ticket_id": tid}],
        "case_file": {
            "groups": {
                "facts": {
                    "items": [
                        {"item_id": "facts:pool:p1@1", "kind": "strategy_pool"},
                        {"item_id": "facts:custom-prior", "source_kind": "meeting_action"},
                    ]
                }
            }
        },
    }
    known_items, known_ids = prior_work_visible_refs(meeting)
    assert known_items == {"facts:custom-prior"}
    assert known_ids == {tid}
    prior, non_prior = partition_action_source_refs(
        [
            " facts:pool:p1@1 ",
            f"meeting_action:{tid}",
            "facts:pool:p1@1",
            "facts:custom-prior",
            "facts:registry:r1",
            tid,
            f"meeting_action:{tid}",
        ],
        meeting,
    )
    assert prior == [f"meeting_action:{tid}", "facts:custom-prior", tid]
    assert non_prior == ["facts:pool:p1@1", "facts:registry:r1"]


def test_prior_work_visible_refs_excludes_hidden_foreign_denied_while_refusal_keeps_all() -> None:
    from services.consultation.meeting_outputs import (
        action_source_refs_error,
        partition_action_source_refs,
        prior_work_visible_refs,
    )

    valid_tid = "rt-action-02c80692d05b699eefcffe7e2a8ee4dc"
    foreign_tid = "rt-action-11111111111111111111111111111111"
    denied_tid = "rt-action-22222222222222222222222222222222"
    meeting = {
        "tenant_id": "tenant-a",
        "prior_actions": [
            {"action_id": valid_tid, "ticket_id": valid_tid, "tenant_id": "tenant-a"},
            {"action_id": foreign_tid, "ticket_id": foreign_tid, "tenant_id": "tenant-b"},
            {"action_id": denied_tid, "ticket_id": denied_tid, "tenant_id": "tenant-a", "status": "denied"},
        ],
        "case_file": {
            "tenant_id": "tenant-a",
            "groups": {
                "facts": {
                    "items": [
                        {"item_id": "facts:meeting_action_result:visible-ok", "kind": "meeting_action_result", "excerpt": "ok"},
                        {"item_id": "facts:meeting_action_result:private-hidden", "kind": "meeting_action_result", "visibility": "private", "excerpt": "secret"},
                        {"item_id": "facts:meeting_action_result:foreign-item", "kind": "meeting_action_result", "tenant_id": "tenant-b", "excerpt": "foreign"},
                        {"item_id": "facts:meeting_action_result:denied-item", "kind": "meeting_action_result", "status": "denied", "excerpt": "denied"},
                        {"item_id": "facts:meeting_action_result:unavail-item", "kind": "meeting_action_result", "status": "unavailable", "excerpt": "unavail"},
                        {"item_id": "facts:meeting_action_result:test-item", "kind": "meeting_action_result", "is_test": True, "excerpt": "test"},
                        {"item_id": "facts:meeting_action_result:priv-layer", "kind": "meeting_action_result", "memory_layer": "persona_private", "excerpt": "priv"},
                        {"item_id": "facts:meeting_action_result:dup-item", "kind": "meeting_action_result", "excerpt": "dup1"},
                        {"item_id": "facts:meeting_action_result:dup-item", "kind": "meeting_action_result", "excerpt": "dup2"},
                    ]
                }
            },
        },
    }
    visible_items, visible_ids = prior_work_visible_refs(meeting)
    assert visible_items == {"facts:meeting_action_result:visible-ok"}
    assert visible_ids == {valid_tid}

    stripped_case = {"tenant_id": "tenant-a", "groups": {"facts": {"items": []}}}
    assert prior_work_visible_refs(meeting, screened_case_file=stripped_case) == (set(), {valid_tid})
    assert prior_work_visible_refs(meeting, blocked_aliases={valid_tid}) == (
        {"facts:meeting_action_result:visible-ok"},
        set(),
    )

    all_prior_refs = [
        "facts:meeting_action_result:visible-ok",
        "facts:meeting_action_result:private-hidden",
        "facts:meeting_action_result:foreign-item",
        "facts:meeting_action_result:denied-item",
        "facts:meeting_action_result:unavail-item",
        "facts:meeting_action_result:test-item",
        "facts:meeting_action_result:priv-layer",
        "facts:meeting_action_result:dup-item",
        f"meeting_action:{foreign_tid}",
        f"meeting_action:{denied_tid}",
        "facts:pool:p1@1",
    ]
    prior, non_prior = partition_action_source_refs(all_prior_refs, meeting)
    assert prior == all_prior_refs[:-1]
    assert non_prior == ["facts:pool:p1@1"]
    assert action_source_refs_error(all_prior_refs, meeting) == "prior_submission_not_source_support"


def test_read_meeting_actions_get_upper_bounds_include_source_detail_gets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from services.consultation import meeting_outputs as mo

    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", "test-action-secret-with-enough-length")
    monkeypatch.setattr(mo, "_note_meeting_sources", lambda *args, **kwargs: [{"status": "ok"}])
    series = {"meeting_type": "MT-1", "subject_ref": "pool:p1"}

    def make_ticket(tid: str, state: str, mid: str) -> dict[str, Any]:
        refs = [
            {"kind": "research_note", "artifact_id": f"note-{tid}-{i}", "checksum": f"chk-{tid}-{i}"}
            for i in range(8)
        ]
        return {
            "ticket_id": tid,
            "action_id": tid,
            "tenant_id": "tenant-a",
            "owner": "p1",
            "assignee": "p1",
            "reviewer_id": "consultation-svc",
            "action_state": state,
            "revision": 2,
            "meeting_action": {
                "meeting_id": mid,
                "source_action_id": f"src-{tid}",
                "meeting_type": "MT-1",
                "subject_ref": "pool:p1",
                "assignee_kind": "persona",
                "deliverable": "D",
                "acceptance_criterion": "C",
                "reviewer_id": "consultation-svc",
            },
            "evidence_refs": refs,
            "lifecycle_history": [],
        }

    tickets = {
        "rt-out": make_ticket("rt-out", "returned", "mtg-prev-1"),
        "rt-sub": make_ticket("rt-sub", "submitted", "mtg-prev-2"),
        "rt-acc": make_ticket("rt-acc", "accepted", "mtg-prev-3"),
        "rt-named": make_ticket("rt-named", "submitted", "mtg-prev-4"),
    }

    def run_case(include_named: bool) -> dict[str, int]:
        counts = {"list": 0, "named": 0, "note": 0, "detail": 0, "total": 0}

        def transport(method: str, url: str, headers: Mapping[str, str], body: Any) -> tuple[int, dict[str, Any]]:
            assert method == "GET"
            counts["total"] += 1
            parsed = urllib.parse.urlsplit(url)
            if parsed.path == "/api/research/tickets":
                counts["list"] += 1
                state = urllib.parse.parse_qs(parsed.query)["action_state"][0]
                if "returned" in state:
                    return 200, {"data": [tickets["rt-out"]], "page_info": {"next_page_token": None}}
                if state == "submitted":
                    return 200, {"data": [tickets["rt-sub"]], "page_info": {"next_page_token": None}}
                return 200, {"data": [tickets["rt-acc"]], "page_info": {"next_page_token": None}}
            if parsed.path.startswith("/api/research/tickets/"):
                tid = parsed.path.rsplit("/", 1)[1]
                if include_named and tid == "rt-named" and counts["named"] == 0:
                    counts["named"] += 1
                else:
                    counts["detail"] += 1
                return 200, tickets[tid]
            if parsed.path.startswith("/api/research/notes/"):
                counts["note"] += 1
                nid = parsed.path.rsplit("/", 1)[1]
                tid = nid.split("-")[1] + "-" + nid.split("-")[2]
                idx = nid.split("-")[3]
                return 200, {
                    "note_id": nid,
                    "title": "N",
                    "body": "Body",
                    "source_refs": [{"kind": "meeting_case_item", "artifact_id": "facts:pool:p1@1"}],
                    "_meeting_digest": f"chk-{tid}-{idx}",
                    "_meeting_binding": {"tenant_id": "tenant-a", "ticket_id": tid},
                }
            raise AssertionError(f"unexpected GET {url}")

        meeting: dict[str, Any] = {
            "tenant_id": "tenant-a",
            "meeting_id": "mtg-cur",
            "meeting_series": series,
        }
        if include_named:
            meeting["continue_ticket_id"] = "rt-named"
            meeting["submission_revision"] = 2
        res = mo.read_meeting_actions(meeting, transport=transport)
        assert res["status"] == "ok"
        assert all(ev["status"] == "ok" and ev["source_status"] == "ok" for ev in res["evidence"])
        return counts

    assert run_case(False) == {"list": 3, "named": 0, "note": 24, "detail": 3, "total": 30}
    assert run_case(True) == {"list": 3, "named": 1, "note": 32, "detail": 4, "total": 40}


def test_partition_and_visible_refs_preserve_exact_padded_frozen_item_id() -> None:
    from services.consultation.meeting_outputs import (
        action_source_refs_error,
        partition_action_source_refs,
        prior_work_visible_refs,
    )

    padded_fact = " facts:late "
    padded_prior = " facts:meeting_action_result:padded-prior "
    clean_fact = "facts:clean"
    meeting = {
        "tenant_id": "tenant-a",
        "prior_actions": [],
        "case_file": {
            "tenant_id": "tenant-a",
            "groups": {
                "evidence": {
                    "items": [
                        {"item_id": padded_fact, "excerpt": "Padded late evidence"},
                        {"item_id": clean_fact, "excerpt": "Clean evidence"},
                        {"item_id": padded_prior, "kind": "meeting_action_result", "excerpt": "Padded prior"},
                    ]
                }
            },
        },
    }
    visible_items, visible_ids = prior_work_visible_refs(meeting)
    assert visible_items == {padded_prior}
    assert visible_ids == set()

    prior, non_prior = partition_action_source_refs(
        [padded_fact, "facts:late", f" {clean_fact} ", padded_prior, "facts:meeting_action_result:padded-prior"],
        meeting,
    )
    assert prior == [padded_prior, "facts:meeting_action_result:padded-prior"]
    assert non_prior == [padded_fact, "facts:late", clean_fact]
    assert action_source_refs_error([padded_prior], meeting) == "prior_submission_not_source_support"
    assert action_source_refs_error(["facts:meeting_action_result:padded-prior"], meeting) == "prior_submission_not_source_support"


def test_action_snapshot_omits_long_prose_before_dropping_evidence_refs() -> None:
    from services.consultation.meeting_outputs import (
        ACTION_SNAPSHOT_MAX_BYTES,
        MeetingOutputRoutingError,
        action_snapshot,
    )

    def _make_refs(count: int) -> list[dict[str, str]]:
        return [
            {
                "kind": "research_note",
                "artifact_id": f"note-action-{i:032d}",
                "tenant_id": "tenant-a",
                "checksum": f"{i:064x}",
            }
            for i in range(count)
        ]

    def _make_ticket(
        *,
        deliverable: str = "D",
        criterion: str = "Criterion",
        review_reason: str | None = "ok",
        input_reason: str | None = None,
        refs_count: int = 1,
    ) -> dict[str, Any]:
        ticket: dict[str, Any] = {
            "ticket_id": "rt-action-" + "a" * 32,
            "tenant_id": "tenant-a",
            "owner": "persona-alpha",
            "action_state": "accepted",
            "revision": 6,
            "required_actor": None,
            "updated_at": "2026-12-27T00:00:00Z",
            "submitted_at": "2026-12-26T23:00:00Z",
            "reviewed_at": "2026-12-27T00:00:00Z",
            "evidence_refs": _make_refs(refs_count),
            "meeting_action": {
                "meeting_id": "mtg-origin",
                "assignee_kind": "persona",
                "deliverable": deliverable,
                "acceptance_criterion": criterion,
            },
            "review_decision": (
                None
                if review_reason is None
                else {
                    "decision": "accept",
                    "reason": review_reason,
                    "review_source": "mtg-review",
                    "reviewed_by": "consultation-svc",
                    "reviewed_at": "2026-12-27T00:00:00Z",
                    "submission_revision": 5,
                }
            ),
            "input_request": (
                None
                if input_reason is None
                else {
                    "reason": input_reason,
                    "human_actor_id": "operator",
                    "requested_at": "2026-12-26T12:00:00Z",
                }
            ),
        }
        return ticket

    def _encoded_size(payload: Mapping[str, Any]) -> int:
        return len(json.dumps(payload, ensure_ascii=True).encode())

    # 1. Short normal ticket: unchanged, no omission flags, caller dict not mutated.
    short_ticket = _make_ticket(review_reason="驗" * 8)
    short_before = copy.deepcopy(short_ticket)
    short_snap = action_snapshot(short_ticket)
    assert short_ticket == short_before
    assert _encoded_size(short_snap) <= ACTION_SNAPSHOT_MAX_BYTES
    assert "evidence_omitted" not in short_snap
    assert "deliverable_omitted" not in short_snap
    assert "reason_omitted" not in short_snap["review_decision"]
    assert short_snap["review_decision"]["reason"] == "驗" * 8
    assert short_snap["evidence_refs"] == short_ticket["evidence_refs"]

    # 2. 1400-char CJK review_decision.reason: omit only review_decision.reason, preserve refs & metadata.
    long_reason = "驗" * 1400
    t_rev = _make_ticket(review_reason=long_reason)
    t_rev_before = copy.deepcopy(t_rev)
    s_rev = action_snapshot(t_rev)
    assert t_rev == t_rev_before
    assert _encoded_size(s_rev) <= ACTION_SNAPSHOT_MAX_BYTES
    assert "evidence_omitted" not in s_rev
    assert "deliverable_omitted" not in s_rev
    assert s_rev["evidence_refs"] == t_rev["evidence_refs"]
    assert s_rev["acceptance_criterion"] == "Criterion"
    assert s_rev["deliverable"] == "D"
    assert s_rev["revision"] == 6
    assert "reason" not in s_rev["review_decision"]
    assert s_rev["review_decision"]["reason_omitted"] is True
    for k in ("decision", "review_source", "reviewed_by", "reviewed_at", "submission_revision"):
        assert s_rev["review_decision"][k] == t_rev["review_decision"][k]

    # 3. 1400-char CJK input_request.reason + short review_decision.reason.
    t_inp = _make_ticket(review_reason="ok", input_reason="缺" * 1400)
    s_inp = action_snapshot(t_inp)
    assert _encoded_size(s_inp) <= ACTION_SNAPSHOT_MAX_BYTES
    assert "evidence_omitted" not in s_inp
    assert s_inp["evidence_refs"] == t_inp["evidence_refs"]
    assert s_inp["review_decision"]["reason"] == "ok"
    assert "reason_omitted" not in s_inp["review_decision"]
    assert "reason" not in s_inp["input_request"]
    assert s_inp["input_request"]["reason_omitted"] is True
    assert s_inp["input_request"]["human_actor_id"] == "operator"
    assert s_inp["input_request"]["requested_at"] == "2026-12-26T12:00:00Z"

    # 4. Both 1400-char CJK review_decision.reason and input_request.reason.
    t_both = _make_ticket(review_reason="驗" * 1400, input_reason="缺" * 1400)
    s_both = action_snapshot(t_both)
    assert _encoded_size(s_both) <= ACTION_SNAPSHOT_MAX_BYTES
    assert "evidence_omitted" not in s_both
    assert "deliverable_omitted" not in s_both
    assert s_both["deliverable"] == "D"
    assert s_both["evidence_refs"] == t_both["evidence_refs"]
    assert s_both["review_decision"]["reason_omitted"] is True and "reason" not in s_both["review_decision"]
    assert s_both["input_request"]["reason_omitted"] is True and "reason" not in s_both["input_request"]

    # 5. 1400-char CJK deliverable + short review_decision.reason.
    t_del = _make_ticket(deliverable="交" * 1400, review_reason="ok")
    s_del = action_snapshot(t_del)
    assert _encoded_size(s_del) <= ACTION_SNAPSHOT_MAX_BYTES
    assert "evidence_omitted" not in s_del
    assert s_del["deliverable"] is None
    assert s_del["deliverable_omitted"] is True
    assert s_del["acceptance_criterion"] == "Criterion"
    assert s_del["review_decision"]["reason"] == "ok"
    assert "reason_omitted" not in s_del["review_decision"]
    assert s_del["evidence_refs"] == t_del["evidence_refs"]

    # 6. Still over 8192 B after omitting non-essential prose: fall back to evidence_omitted=True
    #    without bloating short text or altering acceptance_criterion.
    t_over = _make_ticket(deliverable="D", criterion="條" * 1100, review_reason="ok", refs_count=8)
    s_over = action_snapshot(t_over)
    assert _encoded_size(s_over) <= ACTION_SNAPSHOT_MAX_BYTES
    assert s_over["evidence_omitted"] is True
    assert s_over["evidence_refs"] == []
    assert s_over["review_decision"] is None
    assert s_over["input_request"] is None
    assert s_over["acceptance_criterion"] == "條" * 1100
    assert "deliverable_omitted" not in s_over
    assert s_over["deliverable"] == "D"

    # 7. Unfit even without evidence: raise 502 research_ticket_projection_exceeds_budget.
    t_fatal = _make_ticket(criterion="條" * 1400, review_reason="ok", refs_count=1)
    with pytest.raises(MeetingOutputRoutingError, match="research_ticket_projection_exceeds_budget") as exc_info:
        action_snapshot(t_fatal)
    assert exc_info.value.status_code == 502


@pytest.mark.parametrize(
    "criterion,refs_count,expect_ok",
    [
        ("short criterion", 1, True),
        ("核" * 1280, 1, False),  # action_snapshot raises 502
        ("條" * 1100, 8, False),  # evidence_omitted=True fallback
    ],
)
def test_read_same_meeting_waited_ticket_projection_overflow_returns_unavailable(
    monkeypatch, criterion, refs_count, expect_ok
):
    from services.consultation.meeting_outputs import read_same_meeting_waited_ticket

    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", "test-waited-overflow-secret-12345")
    tid = "rt-action-" + "c" * 32
    series = {"meeting_type": "MT-1", "subject_ref": "pool:persona-alpha"}
    refs = [
        {
            "kind": "research_note",
            "artifact_id": f"note-{i}",
            "checksum": f"{i:064x}",
            "tenant_id": "tenant-a",
        }
        for i in range(refs_count)
    ]
    ticket = {
        "ticket_id": tid,
        "tenant_id": "tenant-a",
        "owner": "persona-alpha",
        "action_state": "submitted",
        "revision": 5,
        "required_actor": "consultation-svc",
        "evidence_refs": refs,
        "meeting_action": {
            "meeting_id": "mtg-wait-ovf",
            "source_action_id": "wait-src",
            **series,
            "assignee_kind": "persona",
            "deliverable": "Compare alternatives",
            "acceptance_criterion": criterion,
            "reviewer_id": "consultation-svc",
            "next_review": "next weekly review",
            "source_refs": ["facts:source"],
        },
    }

    def transport(method, url, headers, body):
        assert method == "GET"
        if url.endswith(f"/api/research/tickets/{tid}"):
            return 200, ticket
        idx = int(url.rsplit("note-", 1)[1])
        return 200, {
            "_meeting_binding": {"tenant_id": "tenant-a", "ticket_id": tid},
            "_meeting_digest": f"{idx:064x}",
            "title": f"Note {idx}",
            "body": "Independent measurement",
            "source_refs": [],
        }

    meeting = {"tenant_id": "tenant-a", "meeting_id": "mtg-wait-ovf", "meeting_series": series}
    if refs_count == 8:
        from services.consultation.meeting_outputs import action_snapshot

        assert action_snapshot(ticket).get("evidence_omitted") is True
    got = read_same_meeting_waited_ticket(meeting, tid, expected_revision=5, transport=transport)
    assert got["ticket_id"] == tid and got["revision"] == 5
    if expect_ok:
        assert got["status"] == "ok"
        assert got["snapshot"]["evidence_available"] is True
        assert len(got["evidence_records"]) == 1
    else:
        assert got["status"] == "unavailable"
        assert got["reason"] == "research_ticket_projection_exceeds_budget"
        assert "snapshot" not in got
        assert "evidence_records" not in got
        assert "evidence_items" not in got


@pytest.mark.parametrize("kind,owner,chars,human_req", [
    ("persona", "persona-1", 1280, None),
    ("human", "operator", 1600, "Please verify findings independently."),
])
@pytest.mark.parametrize("lost", [False, True])
def test_dispatch_meeting_actions_bounded_downstream_for_large_valid_and_lost_receipt(
    tmp_path, monkeypatch, kind, owner, chars, human_req, lost
):
    from services.consultation.meeting_outputs import dispatch_meeting_actions
    import hashlib

    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", "test-dispatch-large-secret-12345")
    series = {"meeting_type": "MT-1", "subject_ref": "pool:persona-1"}
    source = "baseline-large"
    tid = "rt-action-" + hashlib.sha256(
        json.dumps(["tenant-a", "mtg-large", source], sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    ).hexdigest()[:32]
    action = {
        "source_action_id": source,
        "assignee": owner,
        "assignee_kind": kind,
        "deliverable": "Complete baseline analysis",
        "acceptance_criterion": "核" * chars,
        "source_refs": ["facts:source"],
        "next_review": "next weekly review",
        "state": "dispatch_pending",
    }
    if human_req is not None:
        action["human_requirement"] = human_req
    meeting = {
        "tenant_id": "tenant-a",
        "meeting_id": "mtg-large",
        "meeting_series": dict(series),
        "synthesis": {"actions": [action]},
    }
    stored_ticket: dict[str, Any] = {}
    calls: list[str] = []

    def transport(method, url, headers, body):
        calls.append(method)
        if method == "POST":
            stored_ticket.update({
                "ticket_id": tid,
                "tenant_id": "tenant-a",
                "owner": body["owner"],
                "description": body["description"],
                "action_state": "open",
                "revision": 0,
                "meeting_action": copy.deepcopy(body["meeting_action"]),
            })
            if lost:
                raise TimeoutError("simulated lost reply after commit")
            return 200, copy.deepcopy(stored_ticket)
        assert method == "GET" and url.endswith(f"/api/research/tickets/{tid}")
        return 200, copy.deepcopy(stored_ticket)

    ledger = tmp_path / "ledger.json"
    first = dispatch_meeting_actions(copy.deepcopy(meeting), transport=transport, store_path=ledger)[0]
    if lost:
        assert first["state"] == "dispatch_pending"
        # Simulate prior-ticket source collision on subsequent reconciliation.
        meeting["prior_actions"] = [{"action_id": source}]
    second = dispatch_meeting_actions(copy.deepcopy(meeting), transport=transport, store_path=ledger)[0]
    third = dispatch_meeting_actions(copy.deepcopy(meeting), transport=transport, store_path=ledger)[0]
    assert second["state"] == "open" and second.get("dispatch_error") is None
    assert second["ticket_id"] == tid and second["downstream"] == {
        "target": "research_tickets",
        "id": tid,
        "href": f"/api/v1/research/tickets/{tid}",
    }
    assert second == third
    assert calls == (["POST", "GET"] if lost else ["POST"])


def test_dispatch_meeting_actions_rejects_oversized_assignment_without_posting_and_preserves_receipt(
    tmp_path, monkeypatch
):
    from services.consultation.meeting_outputs import _DispatchLedger, dispatch_meeting_actions

    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", "test-dispatch-budget-secret-12345")
    series = {"meeting_type": "MT-1", "subject_ref": "pool:persona-1"}
    oversized = {
        "source_action_id": "too-big",
        "assignee": "persona-1",
        "assignee_kind": "persona",
        "deliverable": "D",
        "acceptance_criterion": "核" * 1600,
        "source_refs": ["facts:source"],
        "next_review": "next weekly review",
        "state": "dispatch_pending",
    }
    saved_oversized = {**oversized, "source_action_id": "already-saved"}
    compliant = {
        "source_action_id": "ok-short",
        "assignee": "persona-1",
        "assignee_kind": "persona",
        "deliverable": "Short deliverable",
        "acceptance_criterion": "Short criterion",
        "source_refs": ["facts:source"],
        "next_review": "next weekly review",
        "state": "dispatch_pending",
    }
    ledger_path = tmp_path / "ledger.json"
    saved_tid = "rt-action-" + "9" * 32
    saved_receipt = {
        "action_id": saved_tid,
        "ticket_id": saved_tid,
        "state": "open",
        "downstream": {"target": "research_tickets", "id": saved_tid, "href": f"/api/v1/research/tickets/{saved_tid}"},
        "dispatch_error": None,
    }
    _DispatchLedger(ledger_path).put(
        "meeting-action:tenant-a:mtg-budget:already-saved",
        {"receipt": saved_receipt},
    )
    posts: list[dict[str, Any]] = []

    def transport(method, url, headers, body):
        assert method == "POST"
        posts.append(copy.deepcopy(body))
        tid = "rt-action-" + "1" * 32
        return 200, {
            "ticket_id": tid,
            "tenant_id": "tenant-a",
            "owner": body["owner"],
            "description": body["description"],
            "action_state": "open",
            "revision": 0,
            "meeting_action": copy.deepcopy(body["meeting_action"]),
        }

    meeting = {
        "tenant_id": "tenant-a",
        "meeting_id": "mtg-budget",
        "meeting_series": dict(series),
        "synthesis": {"actions": [oversized, saved_oversized, compliant]},
    }
    out = dispatch_meeting_actions(meeting, transport=transport, store_path=ledger_path)
    assert out[0]["state"] == "rejected"
    assert out[0]["rejection_reason"] == "assignment_exceeds_budget"
    assert out[0]["dispatch_error"] is None
    assert "ticket_id" not in out[0]
    assert out[1]["ticket_id"] == saved_tid and out[1]["state"] == "open"
    assert out[2]["state"] == "open" and out[2]["dispatch_error"] is None
    assert len(posts) == 1 and posts[0]["meeting_action"]["source_action_id"] == "ok-short"


@pytest.mark.parametrize("char", ["Z", " ", "\t", "\u3000"], ids=["control", "space", "tab", "ideographic"])
@pytest.mark.parametrize("target", [16383, 16384, 16385])
def test_assignment_budget_matches_research_title_strip_and_replays_legacy_ledger(
    tmp_path, monkeypatch, char, target
):
    """Normalized sizing matches Research stripping without altering wire body or legacy ledger."""
    import hashlib
    from services.consultation.meeting_outputs import (
        _DispatchLedger,
        action_assignment_body_size_bytes,
        action_assignment_budget_error,
        action_assignment_size_bytes,
        build_meeting_action_ticket_body,
        dispatch_meeting_actions,
    )

    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", "test-cutoff-budget-secret-12345")
    tenant = "tenant-a"
    mid = "mtg-boundary"
    source = "followup"
    payload = "A" * 255 + char + "deliver"
    more = target - 16384 - (len(json.dumps(char)) - 3) - int(not char.isspace())
    desc = "需" * 900 + "x" * (760 + more)
    action = {
        "source_action_id": source,
        "assignee": "operator",
        "assignee_kind": "human",
        "deliverable": payload,
        "acceptance_criterion": "核" * 1550,
        "human_requirement": desc,
        "source_refs": ["facts:source"],
        "due_at": "2026-11-20T00:00:00Z",
        "state": "dispatch_pending",
    }
    meeting = {
        "tenant_id": tenant,
        "meeting_id": mid,
        "meeting_series": {"meeting_type": "MT-1", "subject_ref": "pool-1"},
        "synthesis": {"actions": [action]},
    }
    body = build_meeting_action_ticket_body(action, meeting)
    # Wire body preserves unstripped deliverable slice for legacy ledger equality.
    assert body["title"] == "A" * 255 + char
    assert action_assignment_size_bytes(action, meeting) == target
    assert action_assignment_body_size_bytes(body, tenant) == target
    expected_err = None if target <= 16384 else "assignment_exceeds_budget"
    assert action_assignment_budget_error(action, meeting) == expected_err

    ledger_path = tmp_path / "legacy-ledger.json"
    key = f"meeting-action:{tenant}:{mid}:{source}"
    _DispatchLedger(ledger_path).put(key, {"request": copy.deepcopy(body)})
    tid = "rt-action-" + hashlib.sha256(
        json.dumps([tenant, mid, source], sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    ).hexdigest()[:32]
    posts: list[dict[str, Any]] = []

    def transport(method, url, headers, req_body):
        assert method == "POST"
        posts.append(copy.deepcopy(req_body))
        return 200, {
            "ticket_id": tid,
            "tenant_id": tenant,
            "owner": req_body["owner"],
            "description": req_body["description"],
            "action_state": "open",
            "revision": 0,
            "meeting_action": copy.deepcopy(req_body["meeting_action"]),
        }

    out = dispatch_meeting_actions(copy.deepcopy(meeting), transport=transport, store_path=ledger_path)[0]
    assert _DispatchLedger(ledger_path).get(key)["request"] == body
    if target <= 16384:
        assert len(posts) == 1
        assert out["state"] == "open" and out["ticket_id"] == tid and out.get("dispatch_error") is None
        assert _DispatchLedger(ledger_path).get(key)["receipt"]["ticket_id"] == tid
    else:
        assert posts == []
        assert out["state"] == "rejected"
        assert out["rejection_reason"] == "assignment_exceeds_budget"
        assert out["dispatch_error"] is None
        assert "ticket_id" not in out


def test_final_flag_snapshot_compaction_and_evidence_unavailable_fallback(monkeypatch):
    """Final flags are sized during compaction; +1 B false degrades without over-reserving true."""
    from services.consultation import meeting_outputs as mo

    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", "test-final-flag-secret-12345")
    series = {"meeting_type": "MT-1", "subject_ref": "pool:persona-1"}
    tid = "rt-action-" + "e" * 32
    ref = {
        "kind": "research_note",
        "artifact_id": "note-boundary",
        "checksum": "a" * 64,
        "tenant_id": "tenant-a",
    }

    def _size(obj: Any) -> int:
        return len(json.dumps(obj, ensure_ascii=True).encode())

    def _make_ticket(criterion: str, *, deliverable: str | None = "A" * 200,
                     review_reason: str | None = None, refs: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        return {
            "ticket_id": tid,
            "tenant_id": "tenant-a",
            "owner": "persona-1",
            "action_state": "submitted",
            "revision": 1,
            "required_actor": "consultation-svc",
            "evidence_refs": [copy.deepcopy(ref)] if refs is None else copy.deepcopy(refs),
            "updated_at": "2026-12-27T00:00:00Z",
            "submitted_at": "2026-12-27T00:00:00Z",
            "reviewed_at": None,
            "review_decision": (
                None if review_reason is None else {
                    "decision": "return",
                    "reason": review_reason,
                    "review_source": "mtg-prev",
                    "reviewed_by": "consultation-svc",
                    "reviewed_at": "2026-12-26T00:00:00Z",
                    "submission_revision": 1,
                }
            ),
            "input_request": None,
            "meeting_action": {
                "meeting_id": "mtg-origin",
                "source_action_id": "followup",
                **series,
                "assignee_kind": "persona",
                "deliverable": deliverable,
                "acceptance_criterion": criterion,
                "reviewer_id": "consultation-svc",
                "next_review": "next weekly review",
                "source_refs": ["facts:source"],
            },
        }

    def _fit_criterion(*, named: bool, deliverable: str | None = "A" * 200,
                       review_reason: str | None = None, target: int = mo.ACTION_SNAPSHOT_MAX_BYTES) -> str:
        base_len = _size(mo.action_snapshot(
            _make_ticket("", deliverable=deliverable, review_reason=review_reason),
            named_original=named,
            evidence_available=True,
        ))
        probe = _make_ticket("x", deliverable=deliverable, review_reason=review_reason)
        if deliverable is not None and base_len == _size(mo.action_snapshot(probe, named_original=named, evidence_available=True)):
            # Deliverable already omitted; measure delta directly on a copy with deliverable=None.
            base_len = _size(mo.action_snapshot(
                _make_ticket("", deliverable=None, review_reason=review_reason),
                named_original=named,
                evidence_available=True,
            ))
        # Account for deliverable_omitted=True (+22 B) when deliverable="A"*200 is dropped.
        pad = target - base_len
        if deliverable == "A" * 200:
            # Find exact ASCII criterion length where action_snapshot(..., evidence_available=True) == target.
            lo, hi = 0, 10000
            while lo < hi:
                mid = (lo + hi + 1) // 2
                try:
                    snap = mo.action_snapshot(
                        _make_ticket("x" * mid, deliverable=deliverable, review_reason=review_reason),
                        named_original=named,
                        evidence_available=True,
                    )
                except mo.MeetingOutputRoutingError:
                    hi = mid - 1
                    continue
                if not snap.get("evidence_omitted") and _size(snap) <= target:
                    lo = mid
                else:
                    hi = mid - 1
            return "x" * lo
        return "x" * max(0, pad)

    def _note_reply() -> dict[str, Any]:
        return {
            "_meeting_binding": {"tenant_id": "tenant-a", "ticket_id": tid},
            "_meeting_digest": "a" * 64,
            "title": "Note",
            "body": "Body",
            "source_refs": [],
        }

    # 1. Plain and named exact 8192 B keep evidence_refs on 200, degrade cleanly on 403.
    for named in (False, True):
        crit = _fit_criterion(named=named)
        t = _make_ticket(crit)
        snap_ok = mo.action_snapshot(t, named_original=named, evidence_available=True)
        assert _size(snap_ok) == mo.ACTION_SNAPSHOT_MAX_BYTES
        assert snap_ok["evidence_available"] is True and snap_ok["evidence_refs"]
        assert snap_ok.get("evidence_omitted") is not True
        assert bool(snap_ok.get("named_original")) is named

        def _transport(method, url, headers, body, *, _t=t, _deny=False):
            if "/notes/" in url:
                return (403, {}) if _deny else (200, _note_reply())
            if url.endswith(f"/tickets/{tid}"):
                return 200, copy.deepcopy(_t)
            if "action_state=submitted" in url:
                return 200, {"data": [copy.deepcopy(_t)], "page_info": {"next_page_token": None}}
            return 200, {"data": [], "page_info": {"next_page_token": None}}

        m = {"tenant_id": "tenant-a", "meeting_id": "mtg-next", "meeting_series": dict(series)}
        if named:
            m.update(continue_ticket_id=tid, submission_revision=1)
        ok_view = mo.read_meeting_actions(m, transport=lambda *a: _transport(*a, _deny=False))
        assert len(ok_view["items"]) == 1
        assert _size(ok_view["items"][0]) == mo.ACTION_SNAPSHOT_MAX_BYTES
        assert ok_view["items"][0]["evidence_available"] is True
        assert ok_view["items"][0]["evidence_refs"]

        deny_view = mo.read_meeting_actions(m, transport=lambda *a: _transport(*a, _deny=True))
        assert len(deny_view["items"]) == 1
        assert _size(deny_view["items"][0]) <= mo.ACTION_SNAPSHOT_MAX_BYTES
        assert deny_view["items"][0]["evidence_available"] is False
        assert deny_view["items"][0]["evidence_omitted"] is True
        assert deny_view["items"][0]["evidence_refs"] == []

    # 2. When un-omitted prose remains, +1 B false omits prose first and keeps evidence_refs.
    crit_prose = _fit_criterion(named=False, deliverable=None, review_reason="long review prose " * 8)
    t_prose = _make_ticket(crit_prose, deliverable=None, review_reason="long review prose " * 8)
    assert _size(mo.action_snapshot(t_prose, evidence_available=True)) == mo.ACTION_SNAPSHOT_MAX_BYTES

    def _prose_403(method, url, headers, body):
        if "/notes/" in url:
            return 403, {}
        if "action_state=submitted" in url:
            return 200, {"data": [copy.deepcopy(t_prose)], "page_info": {"next_page_token": None}}
        return 200, {"data": [], "page_info": {"next_page_token": None}}

    prose_view = mo.read_meeting_actions(
        {"tenant_id": "tenant-a", "meeting_id": "mtg-next", "meeting_series": dict(series)},
        transport=_prose_403,
    )
    assert len(prose_view["items"]) == 1
    pitem = prose_view["items"][0]
    assert _size(pitem) <= mo.ACTION_SNAPSHOT_MAX_BYTES
    assert pitem["evidence_available"] is False
    assert pitem.get("evidence_omitted") is not True
    assert pitem["evidence_refs"]
    assert pitem["review_decision"]["reason_omitted"] is True

    # 3. _SHARED_ACTION_CONTEXT_BUDGET_BYTES downgrade on exact-8192-B item stays <= 8192 B and <= shared budget.
    monkeypatch.setattr(mo, "_SHARED_ACTION_CONTEXT_BUDGET_BYTES", 10000)
    crit_shared = _fit_criterion(named=False)
    t_shared = _make_ticket(crit_shared)

    def _shared_200(method, url, headers, body):
        if "/notes/" in url:
            reply = _note_reply()
            reply["body"] = "b" * 3000
            return 200, reply
        if "action_state=submitted" in url:
            return 200, {"data": [copy.deepcopy(t_shared)], "page_info": {"next_page_token": None}}
        return 200, {"data": [], "page_info": {"next_page_token": None}}

    shared_view = mo.read_meeting_actions(
        {"tenant_id": "tenant-a", "meeting_id": "mtg-next", "meeting_series": dict(series)},
        transport=_shared_200,
    )
    assert shared_view["status"] == "degraded"
    assert _size(shared_view) <= mo._SHARED_ACTION_CONTEXT_BUDGET_BYTES
    assert len(shared_view["items"]) == 1
    assert _size(shared_view["items"][0]) <= mo.ACTION_SNAPSHOT_MAX_BYTES
    assert shared_view["items"][0]["evidence_available"] is False
    assert shared_view["items"][0]["evidence_omitted"] is True
    monkeypatch.undo()
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", "test-final-flag-secret-12345")

    # 4. read_same_meeting_waited_ticket: exact 8192 B succeeds; 8193 B returns unavailable with 0 note GETs.
    crit_wait_ok = _fit_criterion(named=False)
    crit_wait_over = crit_wait_ok + "x"
    for crit_w, expect_ok in ((crit_wait_ok, True), (crit_wait_over, False)):
        note_gets = 0
        t_w = _make_ticket(crit_w)

        def _wait_tr(method, url, headers, body, *, _tw=t_w):
            nonlocal note_gets
            if "/notes/" in url:
                note_gets += 1
                return 200, _note_reply()
            return 200, copy.deepcopy(_tw)

        got = mo.read_same_meeting_waited_ticket(
            {"tenant_id": "tenant-a", "meeting_id": "mtg-origin", "meeting_series": dict(series)},
            tid, expected_revision=1, transport=_wait_tr,
        )
        if expect_ok:
            assert got["status"] == "ok" and note_gets == 1
            assert _size(got["snapshot"]) == mo.ACTION_SNAPSHOT_MAX_BYTES
            assert got["snapshot"]["evidence_available"] is True
        else:
            assert got["status"] == "unavailable" and note_gets == 0
            assert got["reason"] == "research_ticket_projection_exceeds_budget"
            assert "snapshot" not in got

    # 5. Adversarial tiny ref where flipping true->false overflows even after evidence_omitted=True:
    #    isolate into unread_tickets / named_original unavailable so items never exceeds 8192 B.
    tiny_ref = {"k": "n"}
    for named in (False, True):
        lo, hi = 0, 10000
        while lo < hi:
            mid = (lo + hi + 1) // 2
            try:
                snap = mo.action_snapshot(
                    _make_ticket("x" * mid, deliverable=None, refs=[tiny_ref]),
                    named_original=named,
                    evidence_available=True,
                )
            except mo.MeetingOutputRoutingError:
                hi = mid - 1
                continue
            if not snap.get("evidence_omitted") and _size(snap) <= mo.ACTION_SNAPSHOT_MAX_BYTES:
                lo = mid
            else:
                hi = mid - 1
        t_tiny = _make_ticket("x" * lo, deliverable=None, refs=[tiny_ref])
        assert _size(mo.action_snapshot(t_tiny, named_original=named, evidence_available=True)) == mo.ACTION_SNAPSHOT_MAX_BYTES

        def _tiny_403(method, url, headers, body, *, _tt=t_tiny):
            if url.endswith(f"/tickets/{tid}"):
                return 200, copy.deepcopy(_tt)
            if "action_state=submitted" in url:
                return 200, {"data": [copy.deepcopy(_tt)], "page_info": {"next_page_token": None}}
            return 200, {"data": [], "page_info": {"next_page_token": None}}

        m_tiny = {"tenant_id": "tenant-a", "meeting_id": "mtg-next", "meeting_series": dict(series)}
        if named:
            m_tiny.update(continue_ticket_id=tid, submission_revision=1)
        tiny_view = mo.read_meeting_actions(m_tiny, transport=_tiny_403)
        assert tiny_view["items"] == []
        assert tiny_view["status"] == "unavailable"
        if named:
            assert tiny_view["named_original"]["status"] == "unavailable"
            assert tiny_view["named_original"]["reason"] == "research_ticket_projection_exceeds_budget"
        else:
            assert tiny_view["pages"]["submitted"]["status"] == "degraded"
            assert tiny_view["pages"]["submitted"]["returned"] == 0
            assert tiny_view["pages"]["submitted"]["unread_tickets"][0]["ticket_id"] == tid
            assert tiny_view["pages"]["submitted"]["unread_tickets"][0]["reason"] == "research_ticket_projection_exceeds_budget"


def test_shared_action_context_budget_strips_nested_source_evidence_preserves_usable_and_refusals(
    monkeypatch,
) -> None:
    """Real 524288 B cap: strip nested source_evidence lowest-priority first, keep usable & explicit refusals."""
    from services.consultation import meeting_outputs as mo

    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", "test-shared-budget-secret-12345")
    series = {"meeting_type": "MT-1", "subject_ref": "pool:p1"}
    case_items = [
        {
            "item_id": "evidence:" + ("核" * 72) + str(i),
            "kind": "chair_new_evidence",
            "excerpt": ("觀測結果" * 90) + str(i),
        }
        for i in range(8)
    ]
    source_meeting = {
        "meeting_id": "mtg-week-47",
        "tenant_id": "tenant-a",
        "status": "closed",
        "meeting_series": dict(series),
        "case_file": {
            "case_file_id": "cf-" + ("4" * 30),
            "digest": "d" * 64,
            "tenant_id": "tenant-a",
            "groups": {"evidence": {"items": case_items}},
        },
    }
    source_refs = [
        mo.source_identity(mo.public_meeting_source(source_meeting, it["item_id"], "tenant-a"))
        for it in case_items
    ]
    monkeypatch.setattr(mo, "_source_meeting", lambda mid, tenant, cache: source_meeting)

    def _size(obj: Any) -> int:
        return len(json.dumps(obj, ensure_ascii=True).encode())

    def _build_fixture(include_named: bool):
        lanes = [
            ("rt-ret", "returned", "mtg-week-47"),
            ("rt-sub", "submitted", "mtg-week-47"),
            ("rt-acc", "accepted", "mtg-week-47"),
        ]
        if include_named:
            lanes.append(("rt-named", "submitted", "mtg-week-47"))
        tickets: dict[str, dict[str, Any]] = {}
        notes: dict[str, dict[str, Any]] = {}
        for tid, state, mid in lanes:
            refs = []
            history = []
            for j in range(8):
                nid = f"note-{tid}-{j}"
                chk = hashlib.sha256(nid.encode()).hexdigest()
                refs.append({"kind": "research_note", "artifact_id": nid, "tenant_id": "tenant-a", "checksum": chk})
                notes[nid] = {
                    "note_id": nid,
                    "title": f"Title {j}",
                    "body": f"Observation {j}",
                    "source_refs": copy.deepcopy(source_refs),
                    "_meeting_digest": chk,
                    "_meeting_binding": {"tenant_id": "tenant-a", "ticket_id": tid},
                }
                history.append({
                    "action": "submit",
                    "revision": j + 1,
                    "evidence_refs": [{"artifact_id": nid, "checksum": chk}],
                })
            tickets[tid] = {
                "ticket_id": tid,
                "action_id": tid,
                "tenant_id": "tenant-a",
                "owner": "persona-1",
                "reviewer_id": "consultation-svc",
                "action_state": state,
                "revision": 8,
                "updated_at": "2026-12-26T00:00:00Z",
                "meeting_action": {
                    "meeting_id": mid,
                    "source_action_id": f"src-{tid}",
                    **series,
                    "assignee_kind": "persona",
                    "deliverable": f"Deliverable {tid}",
                    "acceptance_criterion": "Verify all observations",
                    "reviewer_id": "consultation-svc",
                    "source_refs": [it["item_id"] for it in case_items],
                },
                "evidence_refs": refs,
                "lifecycle_history": history,
            }
        return tickets, notes

    # 1. Three-lane overflow at real 524288 B cap preserves submitted (+ returned) and strips accepted.
    for include_named in (False, True):
        tickets, notes = _build_fixture(include_named)
        get_count = 0

        def _transport(method, url, headers, body, *, _t=tickets, _n=notes):
            nonlocal get_count
            get_count += 1
            parsed = urllib.parse.urlsplit(url)
            q = urllib.parse.parse_qs(parsed.query)
            if parsed.path == "/api/research/tickets":
                st = q["action_state"][0]
                if "returned" in st:
                    return 200, {"data": [copy.deepcopy(_t["rt-ret"])], "page_info": {"next_page_token": "tok-out"}}
                if st == "submitted":
                    return 200, {"data": [copy.deepcopy(_t["rt-sub"])], "page_info": {"next_page_token": "tok-sub"}}
                return 200, {"data": [copy.deepcopy(_t["rt-acc"])], "page_info": {"next_page_token": "tok-rev"}}
            if parsed.path.startswith("/api/research/tickets/"):
                tid = parsed.path.rsplit("/", 1)[1]
                return 200, copy.deepcopy(_t[tid])
            if parsed.path.startswith("/api/research/notes/"):
                nid = parsed.path.rsplit("/", 1)[1]
                return 200, copy.deepcopy(_n[nid])
            raise AssertionError(f"unexpected {url}")

        mtg: dict[str, Any] = {"tenant_id": "tenant-a", "meeting_id": "mtg-w52", "meeting_series": dict(series)}
        if include_named:
            mtg.update(continue_ticket_id="rt-named", submission_revision=8)
        res = mo.read_meeting_actions(mtg, transport=_transport)
        assert res["status"] == "degraded"
        assert _size(res) <= mo._SHARED_ACTION_CONTEXT_BUDGET_BYTES
        assert get_count <= (40 if include_named else 30)
        assert res["pages"]["outstanding"]["next_page_token"] == "tok-out"
        assert res["pages"]["submitted"]["next_page_token"] == "tok-sub"
        assert res["pages"]["reviewed"]["next_page_token"] == "tok-rev"
        by_id = {i["ticket_id"]: i for i in res["items"]}
        assert by_id["rt-sub"]["evidence_available"] is True
        sub_ev = [e for e in res["evidence"] if e["action_id"] == "rt-sub"]
        assert len(sub_ev) == 8 and all(
            e["status"] == "ok" and e["source_status"] == "ok" and len(e["source_evidence"]) == 8 and "content" in e
            for e in sub_ev
        )
        assert by_id["rt-acc"]["evidence_available"] is False
        acc_ev = [e for e in res["evidence"] if e["action_id"] == "rt-acc"]
        assert len(acc_ev) == 8 and all(
            e["status"] == "unavailable"
            and e["source_status"] == "unavailable"
            and e["reason"] == "shared_action_context_byte_budget"
            and "content" not in e
            and "source_evidence" not in e
            for e in acc_ev
        )
        if include_named:
            assert by_id["rt-named"]["evidence_available"] is True
            assert res["named_original"]["status"] == "ok"
            named_ev = [e for e in res["evidence"] if e["action_id"] == "rt-named"]
            assert len(named_ev) == 8 and all(e["status"] == "ok" and e["source_status"] == "ok" for e in named_ev)
            assert by_id["rt-ret"]["evidence_available"] is False
            ret_ev = [e for e in res["evidence"] if e["action_id"] == "rt-ret"]
            assert all(e["reason"] == "shared_action_context_byte_budget" and "source_evidence" not in e for e in ret_ev)

    # 2. Explicit 403 refusal reasons on notes and source detail GETs are preserved across budget degradation.
    tickets, notes = _build_fixture(True)

    def _refusal_transport(method, url, headers, body):
        parsed = urllib.parse.urlsplit(url)
        q = urllib.parse.parse_qs(parsed.query)
        if parsed.path == "/api/research/tickets":
            st = q["action_state"][0]
            if "returned" in st:
                return 200, {"data": [copy.deepcopy(tickets["rt-ret"])], "page_info": {"next_page_token": None}}
            if st == "submitted":
                return 200, {"data": [copy.deepcopy(tickets["rt-sub"])], "page_info": {"next_page_token": None}}
            return 200, {"data": [copy.deepcopy(tickets["rt-acc"])], "page_info": {"next_page_token": None}}
        if parsed.path.endswith("/notes/note-rt-acc-0"):
            return 403, {}
        if parsed.path.endswith("/tickets/rt-acc"):
            return 403, {}
        if parsed.path.startswith("/api/research/tickets/"):
            return 200, copy.deepcopy(tickets[parsed.path.rsplit("/", 1)[1]])
        if parsed.path.startswith("/api/research/notes/"):
            return 200, copy.deepcopy(notes[parsed.path.rsplit("/", 1)[1]])
        raise AssertionError(f"unexpected {url}")

    refusal_res = mo.read_meeting_actions(
        {
            "tenant_id": "tenant-a",
            "meeting_id": "mtg-w52",
            "meeting_series": dict(series),
            "continue_ticket_id": "rt-named",
            "submission_revision": 8,
        },
        transport=_refusal_transport,
    )
    assert refusal_res["status"] == "degraded"
    assert _size(refusal_res) <= mo._SHARED_ACTION_CONTEXT_BUDGET_BYTES
    acc_ev = {e["artifact_id"]: e for e in refusal_res["evidence"] if e["action_id"] == "rt-acc"}
    assert acc_ev["note-rt-acc-0"]["status"] == "unavailable"
    assert acc_ev["note-rt-acc-0"]["reason"] != "shared_action_context_byte_budget"
    assert acc_ev["note-rt-acc-1"]["status"] == "unavailable"
    assert acc_ev["note-rt-acc-1"]["source_status"] == "unavailable"
    assert acc_ev["note-rt-acc-1"]["reason"] != "shared_action_context_byte_budget"
    assert "content" not in acc_ev["note-rt-acc-1"]
    assert "source_evidence" not in acc_ev["note-rt-acc-1"]
    ret_ev = [e for e in refusal_res["evidence"] if e["action_id"] == "rt-ret"]
    assert all(
        e["status"] == "unavailable"
        and e["source_status"] == "unavailable"
        and e["reason"] == "shared_action_context_byte_budget"
        and "source_evidence" not in e
        for e in ret_ev
    )

    # 3. Stage 3 extreme-budget fallback isolates lowest-priority items with shared_action_context_byte_budget.
    tickets, notes = _build_fixture(False)
    monkeypatch.setattr(mo, "_SHARED_ACTION_CONTEXT_BUDGET_BYTES", 8000)

    def _tight_transport(method, url, headers, body):
        parsed = urllib.parse.urlsplit(url)
        q = urllib.parse.parse_qs(parsed.query)
        if parsed.path == "/api/research/tickets":
            st = q["action_state"][0]
            if "returned" in st:
                return 200, {"data": [copy.deepcopy(tickets["rt-ret"])], "page_info": {"next_page_token": "tok-out"}}
            if st == "submitted":
                return 200, {"data": [copy.deepcopy(tickets["rt-sub"])], "page_info": {"next_page_token": None}}
            return 200, {"data": [copy.deepcopy(tickets["rt-acc"])], "page_info": {"next_page_token": None}}
        if parsed.path.startswith("/api/research/tickets/"):
            return 200, copy.deepcopy(tickets[parsed.path.rsplit("/", 1)[1]])
        if parsed.path.startswith("/api/research/notes/"):
            return 200, copy.deepcopy(notes[parsed.path.rsplit("/", 1)[1]])
        raise AssertionError(f"unexpected {url}")

    tight_res = mo.read_meeting_actions(
        {"tenant_id": "tenant-a", "meeting_id": "mtg-w52", "meeting_series": dict(series)},
        transport=_tight_transport,
    )
    assert _size(tight_res) <= 8000
    assert tight_res["status"] in {"degraded", "unavailable"}
    assert tight_res["pages"]["reviewed"]["unread_tickets"][0]["ticket_id"] == "rt-acc"
    assert tight_res["pages"]["reviewed"]["unread_tickets"][0]["reason"] == "shared_action_context_byte_budget"
    assert tight_res["pages"]["outstanding"]["next_page_token"] == "tok-out"


def test_shared_action_context_budget_accounts_for_final_status_bytes(monkeypatch) -> None:
    """Real 524288 B cap: account for 'ok'->'degraded' (+6 B) and 'degraded'->'unavailable' (+3 B)."""
    from services.consultation import meeting_outputs as mo

    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", "test-shared-status-bytes-secret-123")
    series = {"meeting_type": "MT-1", "subject_ref": "pool:p1"}
    case_items = [
        {
            "item_id": "evidence:" + ("核" * 72) + str(i),
            "kind": "chair_new_evidence",
            "excerpt": ("觀測結果" * 90) + str(i),
        }
        for i in range(8)
    ]
    source_meeting = {
        "meeting_id": "mtg-week-47",
        "tenant_id": "tenant-a",
        "status": "closed",
        "meeting_series": dict(series),
        "case_file": {
            "case_file_id": "cf-" + ("4" * 30),
            "digest": "d" * 64,
            "tenant_id": "tenant-a",
            "groups": {"evidence": {"items": case_items}},
        },
    }
    source_refs = [
        mo.source_identity(mo.public_meeting_source(source_meeting, it["item_id"], "tenant-a"))
        for it in case_items
    ]
    monkeypatch.setattr(mo, "_source_meeting", lambda mid, tenant, cache: source_meeting)

    def _size(obj: Any) -> int:
        return len(json.dumps(obj, ensure_ascii=True).encode())

    def _build_padded(extra: int):
        lanes = [("rt-ret", "returned"), ("rt-sub", "submitted"), ("rt-acc", "accepted")]
        tickets: dict[str, dict[str, Any]] = {}
        notes: dict[str, dict[str, Any]] = {}
        pad_idx = 0
        for tid, state in lanes:
            refs, history = [], []
            for j in range(8):
                nid = f"note-{tid}-{j}"
                pad = ""
                if tid in {"rt-ret", "rt-sub"}:
                    pad = "a" * (extra // 16 + int(pad_idx < extra % 16))
                    pad_idx += 1
                chk = hashlib.sha256(f"{nid}:{pad}".encode()).hexdigest()
                refs.append({"kind": "research_note", "artifact_id": nid, "tenant_id": "tenant-a", "checksum": chk})
                notes[nid] = {
                    "note_id": nid,
                    "title": f"Title {j}",
                    "body": f"Observation {j}{pad}",
                    "source_refs": copy.deepcopy(source_refs),
                    "_meeting_digest": chk,
                    "_meeting_binding": {"tenant_id": "tenant-a", "ticket_id": tid},
                }
                history.append({
                    "action": "submit",
                    "revision": j + 1,
                    "evidence_refs": [{"artifact_id": nid, "checksum": chk}],
                })
            tickets[tid] = {
                "ticket_id": tid,
                "action_id": tid,
                "tenant_id": "tenant-a",
                "owner": "persona-1",
                "reviewer_id": "consultation-svc",
                "action_state": state,
                "revision": 8,
                "updated_at": "2026-12-26T00:00:00Z",
                "meeting_action": {
                    "meeting_id": "mtg-week-47",
                    "source_action_id": f"src-{tid}",
                    **series,
                    "assignee_kind": "persona",
                    "deliverable": f"Deliverable {tid}",
                    "acceptance_criterion": "Verify all observations",
                    "reviewer_id": "consultation-svc",
                    "source_refs": [it["item_id"] for it in case_items],
                },
                "evidence_refs": refs,
                "lifecycle_history": history,
            }

        def _transport(method, url, headers, body):
            parsed = urllib.parse.urlsplit(url)
            q = urllib.parse.parse_qs(parsed.query)
            if parsed.path == "/api/research/tickets":
                st = q["action_state"][0]
                if "returned" in st:
                    return 200, {"data": [copy.deepcopy(tickets["rt-ret"])], "page_info": {"next_page_token": "tok-out"}}
                if st == "submitted":
                    return 200, {"data": [copy.deepcopy(tickets["rt-sub"])], "page_info": {"next_page_token": None}}
                return 200, {"data": [copy.deepcopy(tickets["rt-acc"])], "page_info": {"next_page_token": None}}
            if parsed.path.startswith("/api/research/tickets/"):
                return 200, copy.deepcopy(tickets[parsed.path.rsplit("/", 1)[1]])
            if parsed.path.startswith("/api/research/notes/"):
                return 200, copy.deepcopy(notes[parsed.path.rsplit("/", 1)[1]])
            raise AssertionError(f"unexpected {url}")

        return _transport

    mtg = {"tenant_id": "tenant-a", "meeting_id": "mtg-w52", "meeting_series": dict(series)}
    base = mo.read_meeting_actions(mtg, transport=_build_padded(0))
    assert base["status"] == "degraded"
    base_sz = _size(base)

    # 1. Degraded status bytes counted exactly across 524287/524288/524289/524294/524295.
    for target in (524287, 524288, 524289, 524294, 524295):
        res = mo.read_meeting_actions(mtg, transport=_build_padded(target - base_sz))
        sz = _size(res)
        assert sz <= mo._SHARED_ACTION_CONTEXT_BUDGET_BYTES, (target, sz)
        assert res["status"] == "degraded"
        by_id = {i["ticket_id"]: i for i in res["items"]}
        assert by_id["rt-acc"]["evidence_available"] is False
        assert by_id["rt-sub"]["evidence_available"] is True
        sub_ev = [e for e in res["evidence"] if e["action_id"] == "rt-sub"]
        assert len(sub_ev) == 8 and all(e["status"] == "ok" and e.get("content") for e in sub_ev)
        if target <= 524288:
            assert sz == target
            assert by_id["rt-ret"]["evidence_available"] is True
            ret_ev = [e for e in res["evidence"] if e["action_id"] == "rt-ret"]
            assert len(ret_ev) == 8 and all(e["status"] == "ok" and e.get("content") for e in ret_ev)
        else:
            assert by_id["rt-ret"]["evidence_available"] is False
            ret_ev = [e for e in res["evidence"] if e["action_id"] == "rt-ret"]
            assert all(e["status"] == "unavailable" and e["reason"] == "shared_action_context_byte_budget" for e in ret_ev)

    # 2. Exact 524288 B 'ok' response without overflow stays 'ok' and is not degraded.
    ok_ticket = {
        "ticket_id": "rt-ok",
        "action_id": "rt-ok",
        "tenant_id": "tenant-a",
        "owner": "persona-1",
        "reviewer_id": "consultation-svc",
        "action_state": "submitted",
        "revision": 1,
        "updated_at": "2026-12-26T00:00:00Z",
        "meeting_action": {
            "meeting_id": "mtg-week-47",
            "source_action_id": "src-ok",
            **series,
            "assignee_kind": "persona",
            "deliverable": "D",
            "acceptance_criterion": "C",
            "reviewer_id": "consultation-svc",
            "source_refs": [it["item_id"] for it in case_items],
        },
        "evidence_refs": [],
        "lifecycle_history": [],
    }
    monkeypatch.setattr(mo, "_SHARED_ACTION_CONTEXT_BUDGET_BYTES", 524288)
    # Build a single-ticket 'ok' response with 1 note padded to exactly 524288 B (via real cap override? No, real note cap is 16384 B).
    # Use a single submitted ticket whose real size equals the budget exactly.
    def _ok_transport(method, url, headers, body, *, _t=ok_ticket):
        parsed = urllib.parse.urlsplit(url)
        q = urllib.parse.parse_qs(parsed.query)
        if parsed.path == "/api/research/tickets":
            st = q["action_state"][0]
            if st == "submitted":
                return 200, {"data": [copy.deepcopy(_t)], "page_info": {"next_page_token": None}}
            return 200, {"data": [], "page_info": {"next_page_token": None}}
        raise AssertionError(f"unexpected {url}")

    ok_probe = mo.read_meeting_actions(mtg, transport=_ok_transport)
    assert ok_probe["status"] == "ok"
    monkeypatch.setattr(mo, "_SHARED_ACTION_CONTEXT_BUDGET_BYTES", _size(ok_probe))
    exact_ok = mo.read_meeting_actions(mtg, transport=_ok_transport)
    assert exact_ok["status"] == "ok"
    assert _size(exact_ok) == mo._SHARED_ACTION_CONTEXT_BUDGET_BYTES
    assert exact_ok["items"][0]["ticket_id"] == "rt-ok"

    # 3. Stage 3 removing the last item ('degraded' -> 'unavailable', +3 B) must re-check size
    #    before deciding whether to clear leftover orphan evidence records.
    tiny_ref = {"k": "n"}
    lo, hi = 0, 10000
    while lo < hi:
        mid = (lo + hi + 1) // 2
        t_cand = {
            "ticket_id": "rt-orphan",
            "action_id": "rt-orphan",
            "tenant_id": "tenant-a",
            "owner": "persona-1",
            "reviewer_id": "consultation-svc",
            "action_state": "returned",
            "revision": 1,
            "updated_at": "2026-12-26T00:00:00Z",
            "meeting_action": {
                "meeting_id": "mtg-week-47",
                "source_action_id": "src-orphan",
                **series,
                "assignee_kind": "persona",
                "deliverable": None,
                "acceptance_criterion": "x" * mid,
                "reviewer_id": "consultation-svc",
                "source_refs": ["facts:f1"],
            },
            "evidence_refs": [tiny_ref],
            "lifecycle_history": [],
        }
        try:
            snap = mo.action_snapshot(t_cand, evidence_available=True)
        except mo.MeetingOutputRoutingError:
            hi = mid - 1
            continue
        if not snap.get("evidence_omitted") and _size(snap) <= mo.ACTION_SNAPSHOT_MAX_BYTES:
            lo = mid
        else:
            hi = mid - 1
    orphan_ticket = {
        "ticket_id": "rt-orphan",
        "action_id": "rt-orphan",
        "tenant_id": "tenant-a",
        "owner": "persona-1",
        "reviewer_id": "consultation-svc",
        "action_state": "returned",
        "revision": 1,
        "updated_at": "2026-12-26T00:00:00Z",
        "meeting_action": {
            "meeting_id": "mtg-week-47",
            "source_action_id": "src-orphan",
            **series,
            "assignee_kind": "persona",
            "deliverable": None,
            "acceptance_criterion": "x" * lo,
            "reviewer_id": "consultation-svc",
            "source_refs": ["facts:f1"],
        },
        "evidence_refs": [tiny_ref],
        "lifecycle_history": [],
    }

    def _orphan_and_last_transport(method, url, headers, body):
        parsed = urllib.parse.urlsplit(url)
        q = urllib.parse.parse_qs(parsed.query)
        if parsed.path == "/api/research/tickets":
            st = q["action_state"][0]
            if "returned" in st:
                return 200, {"data": [copy.deepcopy(orphan_ticket)], "page_info": {"next_page_token": None}}
            if st == "submitted":
                return 200, {"data": [copy.deepcopy(ok_ticket)], "page_info": {"next_page_token": None}}
            return 200, {"data": [], "page_info": {"next_page_token": None}}
        raise AssertionError(f"unexpected {url}")

    monkeypatch.setattr(mo, "_SHARED_ACTION_CONTEXT_BUDGET_BYTES", 524288)
    probe_orphan = mo.read_meeting_actions(mtg, transport=_orphan_and_last_transport)
    assert len(probe_orphan["items"]) == 1 and probe_orphan["evidence"]
    # Simulate the post-Stage-3 state where rt-ok was isolated while status was still 'degraded',
    # leaving the orphan evidence record in place.
    probe_post = copy.deepcopy(probe_orphan)
    probe_post["items"] = []
    probe_post["pages"]["submitted"]["status"] = "degraded"
    probe_post["pages"]["submitted"]["reason"] = "shared_action_context_byte_budget"
    probe_post["pages"]["submitted"]["returned"] = 0
    probe_post["pages"]["submitted"]["unread_tickets"] = [
        {
            "ticket_id": "rt-ok",
            "state": "submitted",
            "revision": 1,
            "reason": "shared_action_context_byte_budget",
        }
    ]
    probe_post["evidence"][0]["status"] = "unavailable"
    probe_post["evidence"][0]["reason"] = "unsupported_evidence_owner"
    degraded_sz = _size(probe_post)
    probe_post["status"] = "unavailable"
    unavailable_sz = _size(probe_post)
    assert unavailable_sz == degraded_sz + 3

    # Set budget strictly between degraded_sz and unavailable_sz (degraded_sz + 1):
    # without syncing status before the evidence.clear() check, output would be unavailable_sz (> budget).
    monkeypatch.setattr(mo, "_SHARED_ACTION_CONTEXT_BUDGET_BYTES", degraded_sz + 1)
    cleared = mo.read_meeting_actions(mtg, transport=_orphan_and_last_transport)
    assert cleared["items"] == []
    assert cleared["status"] == "unavailable"
    assert cleared["evidence"] == []
    assert _size(cleared) <= mo._SHARED_ACTION_CONTEXT_BUDGET_BYTES
