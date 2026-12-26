"""Paper-only Memory/Knowledge acceptance, with local stores and no hosted services.

Hindsight's retain/recall transport is replaced by an in-process hybrid index.
This exercises projection, ranking and hydration, not hosted model quality.
"""
from __future__ import annotations

import os
import socket
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from services.foundation.reliable_delivery import AtomicJsonRecordStore
from services.knowledge import case_file as cf
from services.knowledge.evidence.models import KnowledgeObject
from services.knowledge.evidence.repository import InMemoryEvidenceRepository
from services.memory import hindsight_index as hs, main as memory
from services.memory.usefulness import usefulness_score
from services.persona import persona_cycle_controller as cycle
from services.persona.case_file_outcomes import CaseFileOutcomes
from services.persona.cron_ooda_closure import append_ooda_packet
from services.persona.lesson_cycle import LessonCycle
from services.persona.lesson_governance import mint_memory_service_authorization
from services.persona.lesson_rule_proposals import LessonRuleConverter, LessonRuleRequest
from services.research.alpha_replication import evolution_executor
from services.research.research_demand import ResearchDemandStore
from services.search.hybrid_retriever import HybridRetriever
from services.search.index_adapter import KeywordIndexAdapter
from services.search.retriever import MockVectorEmbeddingBackend, SemanticRetriever

TENANT, PERSONA = "tenant-panel", "persona-qinghe"
IDENTITY = {"tenant_id": TENANT, "persona_id": PERSONA}
ACTOR = "paper-reviewer"
WRITEBACK = "/api/memory/writebacks/learn-feedback"
CANDIDATES = "/api/memory/trade-lessons"
LESSON = "e83af240-bb16-48d7-971d-31a0e39446d2"
MEMORY_ID = "pmem-lesson-" + LESSON
NEWS_ID = "ko-local-2330"
MEMBER = "reg-member"


def auth(*roles, actor=ACTOR):
    return {"Authorization": mint_memory_service_authorization(
        TENANT, roles=roles or ("operator",), subject=actor, service="isolated-paper")}


class LocalIndex:
    """Only documents retained by the memory writer can become recall candidates."""

    def __init__(self):
        self.banks = {}
        self.ranker = HybridRetriever(semantic_retriever=SemanticRetriever(MockVectorEmbeddingBackend()))
        self.matches = {}

    def retain(self, bank, items):
        for item in items:
            self.banks.setdefault(bank, {})[item["document_id"]] = item["content"]

    def recall(self, bank, body):
        documents = [
            KnowledgeObject(knowledge_object_id=key, source_id=key, evidence_item_id=key,
                            evidence_bundle_id=key, title="記憶", text=text, source_type="internal_note",
                            license_scope="internal", access_scope=("research",))
            for key, text in self.banks.get(bank, {}).items()
        ]
        index = KeywordIndexAdapter(InMemoryEvidenceRepository())
        hits = self.ranker.retrieve(body["query"], index.documents_for(documents), top_k=len(documents))
        self.matches[bank, body["query"]] = hits
        return {"results": [{"document_id": hit.knowledge_object.knowledge_object_id,
                             "scores": {"final": hit.score}} for hit in hits]}


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    # All HTTP boundaries are in-process, including the panel workflow.
    def reject_network(sock, address):
        pytest.fail("unexpected socket connection in isolated acceptance")

    monkeypatch.setattr(socket.socket, "connect", reject_network)
    for name in tuple(os.environ):
        if name.startswith(("PANTHEON_MEMORY_", "PANTHEON_GOVERNANCE_", "CONSULTATION_", "PERSONA_JWT_",
                            "PANTHEON_RUNTIME_JWT_", "PANTHEON_BFF_JWT_")):
            monkeypatch.delenv(name)
    # Importing write_owner constructs the default app and opens all five record stores.
    for prefix in ("PERSONA", "PERSONA_CAPABILITY", "PERSONA_TRAINING_TARGET",
                   "PERSONA_LESSON_RULE", "PERSONA_TOOL_CAPABILITY_REQUEST"):
        monkeypatch.setenv(prefix + "_STORE_BACKEND", "json")
        monkeypatch.setenv(prefix + "_STORE_PATH", str(tmp_path / f"{prefix}.json"))
    for name, value in {
        "PANTHEON_MEMORY_DATA_DIR": tmp_path, "PANTHEON_MEMORY_STORE_BACKEND": "json",
        "PANTHEON_PERSONA_MEMORY_STORE": tmp_path / "persona.json",
        "PANTHEON_PERSONA_MEMORY_STORE_BACKEND": "json",
        "PANTHEON_TRADE_LESSON_CANDIDATE_STORE": tmp_path / "candidates.json",
        "PANTHEON_MEMORY_AUTH_MODE": "strict", "PANTHEON_MEMORY_AUTHZ_MODE": "local",
        "PANTHEON_MEMORY_MFA_REQUIRED": "false",
        "PANTHEON_MEMORY_JWT_SECRET": "isolated-paper-only", "PERSONA_JWT_SECRET": "isolated-paper-only",
        "RESEARCH_CASE_FILE_ACTOR_ID": ACTOR, "RESEARCH_CASE_FILE_ACTOR_ROLES": "operator",
        "CONSULTATION_DATA_DIR": tmp_path / "consultation",
    }.items():
        monkeypatch.setenv(name, str(value))
    index = LocalIndex()
    monkeypatch.setattr(hs, "_GLOBAL_CLIENT", index)
    hs.invalidate_recall_cache()
    client = TestClient(memory.app, headers=auth())
    try:
        yield client, index
    finally:
        client.close()
        assert hs.flush_mirrors()
        hs.invalidate_recall_cache()


def test_decision_writeback_and_traditional_chinese_hybrid_recall(sandbox):
    client, index = sandbox
    query = "流動性 風險控管"
    ids = {}
    for event, text in [("other", "股利 配息 除權息"), ("target", "流動性 風險控管 降低持倉")]:
        response = client.post(WRITEBACK, json={
            "source_event_type": "evolution_decision_approved", "source_event_id": event,
            "write_authority": "evolution-svc", "tenant_id": TENANT, "sponsor_persona_id": PERSONA,
            "contributing_persona_ids": [PERSONA], "summary": text,
            "evidence_refs": [f"paper://decisions/{event}"],
        })
        assert response.status_code == 201, response.text
        ids[event], = response.json()["persona_memory_ids"]
    assert hs.flush_mirrors()
    bank = hs.persona_bank(TENANT, PERSONA)
    assert set(index.banks[bank]) == set(ids.values())
    response = client.get("/api/memory/retrieve", params={
        "actor_id": ACTOR, "actor_roles": "operator", "session_id": "zh-tw",
        "scope": "persona", "persona_id": PERSONA, "query": query, "limit": 1,
    })
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["retrieval_mode"] == "hindsight" and result["fallback_reason"] is None
    hit, = result["hits"]
    assert hit["entry"]["memory_id"] == ids["target"]
    assert hit["entry"]["source_event_id"] == "target"
    first = index.matches[bank, query][0]
    assert first.knowledge_object.knowledge_object_id == ids["target"]
    assert first.component_scores["lexical_rank"] == 1
    assert first.component_scores["semantic_rank"] is not None
    assert first.component_scores["rrf_score"] > 1 / 61


@pytest.fixture
def endorsed(sandbox, monkeypatch):
    client, _ = sandbox
    journal = {
        key: {**IDENTITY, "trade_episode_id": key, "strategy_id": "momentum",
              "instrument_id": "2330.TW", "regime": regime}
        for key, regime in (("ep1", "bull"), ("ep2", "bear"), ("ep3", "bull"))
    }
    monkeypatch.setattr(memory, "_read_journal_episode",
                        lambda key, tenant: journal[key] if tenant == TENANT else None)
    candidate = {
        **IDENTITY, "lesson_candidate_id": LESSON, "trade_episode_ids": list(journal),
        "reflection_id": "7cd1d394-eee6-4e8a-b735-3aa31c96f7cd", "reflection_version": "v1",
        "scope": "strategy", "proposed_change": "流動性不足時降低動能策略曝險", "confidence": 0.8,
        "review_state": "proposed", "target_env": "paper", "expiry": "2099-01-01T00:00:00Z",
        "created_at": "2026-11-10T00:00:00Z", "updated_at": "2026-11-10T00:00:00Z",
    }
    response = client.post(CANDIDATES, json=candidate)
    assert response.status_code == 201, response.text
    path = f"{CANDIDATES}/{LESSON}"
    review = client.post(path + "/risk-review", json={"verdict": "approve"},
                         headers=auth("operator", "risk", actor="risk-persona"))
    assert review.status_code == 201, review.text
    response = client.post(path + "/decide", json={
        "action": "endorse", "operator_id": ACTOR, "reason": "paper review",
        "episodes": list(journal.values()), "audit_receipt_id": review.json()["review_id"],
    })
    assert response.status_code == 200, response.text
    assert response.json()["review_state"] == "endorsed"
    assert memory._persona_store().get(MEMORY_ID) is None

    def transport(method, url, headers, body):
        response = client.request(method, url, headers=headers, json=body)
        return response.status_code, response.json()

    governance = LessonCycle(turn_runner=lambda *args: pytest.fail("unexpected model call"),
                             memory_url="http://testserver", http=transport).govern(IDENTITY)
    assert governance["results"] == [{"lesson_candidate_id": LESSON, "step": "merge", "status": "merged"}], governance
    assert client.get(path).json()["review_state"] == "merged"
    entry = memory._persona_store().require(MEMORY_ID)
    assert entry.content["structured_payload"]["receipt"] == response.json()["receipt"]
    assert "family:momentum" in entry.content["tags"]
    assert hs.flush_mirrors()
    return client


@pytest.fixture
def owners(endorsed, monkeypatch):
    """Serve real Memory reads and fixed registry, pool and research evidence."""
    endpoints = cf.Owners(**{key: cf.OwnerEndpoint(key) for key in ("registry", "pool", "memory", "search")})
    monkeypatch.setattr(cf.Owners, "from_env", lambda *args, **kwargs: endpoints)

    def read(endpoint, path, *, tenant_id, params=None, body=None, **kwargs):
        assert tenant_id == TENANT
        if path == "/api/memory/retrieve":
            response = endorsed.get(path, params=params)
            assert response.status_code == 200, response.text
            return response.json()
        if path == "/api/search/v2/query":
            assert body["retrieval_mode"] == "hybrid" and body["source_event_id"]
            return {"retrieval_mode": "hybrid", "results": [{
                "result_id": "local-news", "citations": [NEWS_ID], "relevance_score": 0.9,
                "matched_items": [{"object_id": NEWS_ID, "excerpt": "台積電 2330 成交量與流動性變化"}],
            }]}
        if path == f"/api/registry/entries/{MEMBER}":
            return {"registry_id": MEMBER, "tenant_id": TENANT, "strategy_id": "momentum",
                    "metadata": {"underlyings": ["2330"]}}
        if path.startswith("/api/registry/strategies/") and path.endswith("/entries"):
            return [{"registry_id": "prior", "strategy_id": "momentum", "artifact_state": "retired"}]
        if path == f"/api/personas/{PERSONA}/instruments":
            return {"instruments": ["2330.TWSE"]}
        if path == f"/api/personas/{PERSONA}/strategy-pool":
            return {"pool_version": 1, "members": [{"artifact_ref": MEMBER, "stage": "active"}]}
        if path == f"/api/personas/{PERSONA}/strategy-pool/versions":
            return {"versions": [], "refusals": []}
        pytest.fail(f"unexpected owner read {path}")

    monkeypatch.setattr(cf, "http_json", read)
    return endorsed


def citations(case, decision_type):
    assert case["subject"]["decision_type"] == decision_type
    assert case["subject"]["persona_id"] == PERSONA and case["subject"]["tenant_id"] == TENANT
    body = {k: v for k, v in case.items() if k not in {"digest", "case_file_id"}}
    assert case["digest"] == cf._digest(body)
    assert case["case_file_id"] == "casefile-" + case["digest"][:24]
    groups = case["groups"]
    assert groups["facts"]["items"] and groups["similar_history"]["items"]
    lesson, = groups["lessons"]["items"]
    assert lesson["source_id"] == MEMORY_ID and lesson["retrieval_mode"] == "hindsight"
    assert lesson["relevance_scope"] == "persona_and_committee"
    evidence, = groups["evidence"]["items"]
    assert evidence["source_id"] == NEWS_ID and evidence["citations"] == [NEWS_ID]
    return [lesson["item_id"], evidence["item_id"]]


@pytest.fixture
def daily_case(owners):
    ports = cycle.CycleOwners(None, None, env={
        "PANTHEON_CYCLE_ACTOR_ID": ACTOR, "PANTHEON_CYCLE_MEMORY_ACTOR_ROLES": "operator"})
    observe = {"cycle_subject": {"families": ["momentum"], "underlyings": ["2330"]}}
    return ports.case_file(IDENTITY, observe, "daily-packet", "member_removal", [MEMBER])


def test_merged_lesson_becomes_a_cited_rule_proposal(owners, daily_case, tmp_path):
    cited = citations(daily_case, "member_removal")
    sent = []

    def propose(payload):
        sent.append(payload)
        return {**payload, "decision_state": "proposed"}

    converter = LessonRuleConverter(
        AtomicJsonRecordStore(tmp_path / "rules.json"), SimpleNamespace(evidence_verifier=None),
        reader=SimpleNamespace(get=lambda key, tenant, token: owners.get(f"{CANDIDATES}/{key}").json()),
        governance_sender=propose)

    def post(method, url, headers, body):
        assert method == "POST" and url.endswith(f"/api/personas/{PERSONA}/lesson-rule-proposals")
        return 201, converter.convert(PERSONA, TENANT, LessonRuleRequest.model_validate(body), ACTOR, None)

    lesson_cycle = LessonCycle(turn_runner=pytest.fail, http=post,
                               env={"PANTHEON_PERSONA_SERVICE_TOKEN": "local-paper"})
    proposal = cycle.CaseFileProposal(
        kind="harness_patch", case_file_item_ids=cited, reason="Review liquidity before entry", evidence_refs=[],
        parameters={"lesson_rule": {"kind": "gate_check", "expected_effect": "Avoid illiquid entries",
                    "spec": {"gate": "research", "check_name": "liquidity", "description": "Check turnover"}}})
    output = cycle.CaseFileTurnOutput(orient="Review paper decision", proposals=[proposal])
    cycle.check_case_file_citations(output, daily_case)
    rule, = lesson_cycle.convert(IDENTITY, output, {}, daily_case)
    assert rule["status"] == "pending_governance_decision", rule
    saved, = converter.list(PERSONA, TENANT)
    assert saved["proposal_id"] == rule["proposal_id"] and saved["lesson_ids"] == [LESSON]
    assert saved["case_file_id"] == daily_case["case_file_id"]
    assert saved["changes_execution_or_limits"] is False
    assert sent[0]["subject"]["lesson_ids"] == LESSON


def test_demand_and_evolution_child_cite_merged_lesson_and_evidence(owners, tmp_path):
    from services.research.alpha_replication.test_evolution_search import FakeGate, _factor_parent

    store = ResearchDemandStore(tmp_path / "demands.json")
    store.open(TENANT, {"persona_id": PERSONA, "mandate": "momentum", "short_measure": "gross_utilisation",
                        "pool_version": 1, "tried_families": ["momentum"], "missing_datasets": ["tw-margin"]})
    demand, = store.list(TENANT)
    assert demand["case_file_unavailable_reason"] is None
    refs = citations(demand["case_file"], "research_demand")
    metadata = demand["retrieval_influence"]["metadata"]
    assert set(refs) <= set(metadata["cited_item_ids"])
    assert metadata["case_file_id"] == demand["case_file"]["case_file_id"] == demand["case_file_id"]
    assert metadata["case_file_digest"] == demand["case_file"]["digest"] == demand["case_file_digest"]

    parent = _factor_parent()
    parent["strategy_id"] = "momentum"
    case = evolution_executor.compose_member_case_file(
        parent, params={"pool_member": IDENTITY}, tenant_id=TENANT, decision_id="evd-5", parent_registry_ref=MEMBER)
    refs = citations(case, "evolution_proposal")
    registered = []
    result = evolution_executor.execute_mutate(
        parent, decision_id="evd-5", family_id="momentum", gate=FakeGate(True), case_file=case,
        parent_registry_ref=MEMBER, request_factory=lambda child: {"family": "momentum"},
        declare_lessons=lambda child, case_file: {"lesson_ids": refs},
        register_child=lambda child, verdict: registered.append(verdict) or child)
    assert result["outcome"] == "candidate_created" and len(registered) == 1, result
    child, = result["detail"]["children"]
    for record in (child, *registered):
        assert record["case_file_id"] == case["case_file_id"] and record["case_file_digest"] == case["digest"]
        assert record["addresses_lessons"] == {"lesson_ids": refs}


def test_panel_publishes_memo_bound_to_participants_cited_case(owners, tmp_path, monkeypatch, request):
    from services.consultation import main as consultation, workflow_executor as workflow
    from services.consultation.client import ConsultationServiceClient
    from services.consultation.provider import QualifiedContribution
    from services.consultation.store import ConsultationStore
    from services.consultation.workflow_state import WorkflowStateStore
    from services.persona.consult_triggers import required_consultation

    config = workflow.ExecutorConfig(
        api_url="http://consult.local", tenant_id=TENANT, api_token="paper-panel",
        provider_url="", provider_token="", provider_service_actor=workflow.CONSUMER_NAME,
        handoff_sink_url="", handoff_token="", worker_id="local", state_path=str(tmp_path / "panel.sqlite3"),
        memory_url="http://memory.local")
    monkeypatch.setenv("CONSULTATION_AUTH_REQUIRED", "true")
    monkeypatch.setenv("CONSULTATION_SERVICE_TOKEN", config.api_token)
    monkeypatch.setenv("PANTHEON_MEMORY_ACTOR_ID", ACTOR)
    monkeypatch.setenv("PANTHEON_MEMORY_ACTOR_ROLES", "operator")
    monkeypatch.setenv("PANTHEON_MEMORY_AUTH_TOKEN", auth()["Authorization"].removeprefix("Bearer "))
    state = WorkflowStateStore(config.state_path)
    monkeypatch.setattr(consultation, "store", ConsultationStore(str(tmp_path / "domain")))
    monkeypatch.setattr(consultation, "workflow_state", state)
    monkeypatch.setattr(workflow, "_dispatch_handoff", lambda *args, **kwargs: "local-consumer")
    api = TestClient(consultation.app, headers=workflow._api_headers(config))
    request.addfinalizer(api.close)

    def transport(url, *, method, headers, payload=None, **kwargs):
        endpoint = owners if url == config.memory_url + WRITEBACK else api
        response = endpoint.request(method, url, headers=headers, json=payload)
        assert response.is_success, response.text
        return response.json()

    def initiate(method, path, payload=None, *, service_actor):
        return transport(config.api_url + path, method=method, payload=payload,
                         headers={"X-Pantheon-Service-Actor": service_actor})

    def contribute(*, tenant_id, request, participant_scope):
        refs = citations(request["case_file"], "consult")
        summary = "Review liquidity before publishing the pool."
        return QualifiedContribution.from_payload({
            "contribution_id": "opinion-" + participant_scope, "tenant_id": tenant_id,
            "request_id": request["request_id"], "participant_type": "persona",
            "participant_ref": participant_scope, "summary": summary, "recommendation": "approve",
            "event_type": "persona_contribution", "event_content": {
                "claims": [{"claim": summary, "evidence_refs": refs}], "summary_evidence_refs": refs,
                "interpretation": {"mode": "fallback", "reason": "broker_disabled", "citations": []}},
            "evidence": [{"id": ref, "evidence_type": "case_file_item", "link": "casefile://" + ref}
                         for ref in refs],
        }, expected_tenant_id=tenant_id, expected_request_id=request["request_id"])

    monkeypatch.setattr(workflow, "_json_request", transport)
    client = ConsultationServiceClient(base_url=config.api_url, tenant_id=TENANT, token=config.api_token)
    monkeypatch.setattr(client, "_request_json", initiate)
    requirement = required_consultation("envelope_publication", "pool-1", initiator_persona_id=PERSONA)
    panel = client.open_persona_panel(requirement, persona_id=PERSONA, trace_id="paper-panel")
    provider = SimpleNamespace(ensure_agents=lambda **kwargs: None, obtain=contribute)
    result = workflow.run_tick(config=config, state=state, provider=provider)
    assert result["completed"] == 1, result
    rid = panel["request_id"]
    events = api.get(f"/api/consult/requests/{rid}/transcript").json()["events"]
    case, = [e["content"]["case_file"] for e in events if e["event_type"] == "panel_case_file_attached"]
    refs = citations(case, "consult")
    opinions = [e for e in events if e["event_type"] == "persona_contribution"]
    assert len(opinions) == len(requirement.participants)
    assert all(e["content"]["claims"][0]["evidence_refs"] == refs for e in opinions)
    memo, = api.get(f"/api/consult/memos?request_id={rid}").json()
    assert memo["status"] == "published"
    assert case["case_file_id"] in memo["summary"] and case["digest"] in memo["summary"]


@pytest.mark.parametrize("daily_return,outcome", [(-0.01, "helped"), (0.01, "hurt")])
def test_daily_packet_marks_only_after_ten_sessions_and_once(owners, daily_case, tmp_path, daily_return, outcome):
    from services.persona.write_owner import CreatePersonaRequest, PersistentPersonaOwner

    path = tmp_path / "packets.jsonl"
    persona_path = tmp_path / "personas.json"
    owner = PersistentPersonaOwner.from_json_path(persona_path)
    owner.create(CreatePersonaRequest(**IDENTITY, actor_id=ACTOR, name="Paper", mandate="momentum"))
    draft = owner._records.get(PERSONA)
    assert owner._records.compare_and_set(PERSONA, draft, {**draft, "lifecycle_state": "paper_owner"})[0]

    member = {"artifact_ref": MEMBER, "checksum": "a" * 64, "risk_weight": 0.5, "stage": "active"}
    versions = {
        1: {"pool_version": 1, "members": [member]},
        2: {"pool_version": 2, "members": [{**member, "stage": "removed", "risk_weight": 0.0}],
            "decision": {"status": "applied"}},
    }

    def version(persona, tenant, number):
        assert (persona, tenant) == (PERSONA, TENANT)
        return versions[number]

    def packet(key, date, **fields):
        stamp = date + "T15:00:00Z"
        append_ooda_packet(path, {
            "packet_id": key, "tenant_id": TENANT, "persona_ids": [PERSONA], "environment": "paper",
            "created_at": stamp, "updated_at": stamp,
            "persona_cycle": {"phase": "terminal", "harness_version": 1, **fields}})

    refs = citations(daily_case, "member_removal")
    proposal = cycle.CaseFileProposal(kind="remove", case_file_item_ids=refs, reason="Low liquidity", evidence_refs=[])
    cycle.check_proposal_citations(proposal, daily_case)
    decision = {**cycle.PersonaCycleController._proposal_case_ref(daily_case, None),
                "kind": proposal.kind, "status": "deterministic_risk_only",
                "cited_case_file_item_ids": proposal.case_file_item_ids}
    packet("daily-packet", "2026-11-13", decisions=[decision], case_files={daily_case["case_file_id"]: daily_case},
           observe_bundle={"pool": versions[1]},
           risk_result={"status": "applied", "receipt_ref": f"/api/personas/{PERSONA}/strategy-pool/versions/2"})

    def observe(days):
        packet("observation-" + days[-1], days[-1], observe_bundle={
            "persona_id": PERSONA, "incidents": {"status": "observed"},
            "observations": [{"date": day, "source_ref": "paper-calendar"} for day in days],
            "books": {MEMBER: {"checksum": member["checksum"], "source_ref": "paper-book",
                               "basis": "underlying_exposure_fraction_net_taiwan_costs_equal_notional",
                               "dates": days, "returns": [daily_return] * len(days)}}})

    def deliver(payload):
        response = owners.post(WRITEBACK, json=payload, headers=auth("persona-svc"))
        assert response.status_code == 201, response.text
        return response.json()

    def reconcile():
        tracker = CaseFileOutcomes(PersistentPersonaOwner.from_json_path(persona_path),
                                   SimpleNamespace(version=version), sender=deliver,
                                   now=lambda: datetime(2026, 11, 28, tzinfo=timezone.utc))
        return tracker.reconcile(PERSONA, cycle.read_packets(path))

    days = [f"2026-11-{day}" for day in (16, 17, 18, 19, 20, 23, 24, 25, 26, 27)]
    observe(days[:-1])
    pending = reconcile()
    row, = pending["decisions"].values()
    assert row["status"] == "pending" and not pending["delivery"]
    assert memory._persona_store().require(MEMORY_ID).usefulness_marks == {}
    observe(days)
    result = reconcile()
    identity, = result["decisions"]
    assert result["delivery"] == [{"status": "delivered", "decision_id": identity}]
    assert result["decisions"][identity]["delta"] == pytest.approx(-5 * daily_return)
    entry = memory._persona_store().require(MEMORY_ID)
    mark, = entry.usefulness_marks.values()
    assert mark["decision_id"] == identity and mark["case_file_id"] == daily_case["case_file_id"]
    assert mark["cited_item_ids"] == [refs[0]] and mark["window_end"] == days[-1]
    assert mark["outcome"] == outcome and "paper-book" in mark["evidence_refs"]
    assert usefulness_score(entry) * daily_return < 0
    assert not reconcile()["delivery"]
    assert memory._persona_store().require(MEMORY_ID).usefulness_marks == {identity: mark}
