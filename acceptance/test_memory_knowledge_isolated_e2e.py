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
from services.persona.write_owner import CreatePersonaRequest, PersistentPersonaOwner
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
    # No inherited owner URLs, credential files or external stores. Only the
    # panel test uses sockets, between its loopback consultation and model fixtures.
    connect = socket.socket.connect

    def local_only(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6) and address[0] not in ("127.0.0.1", "::1"):
            pytest.fail(f"unexpected external connection to {address[0]}")
        return connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", local_only)
    for name in tuple(os.environ):
        if name.startswith(("PANTHEON_MEMORY_", "PANTHEON_GOVERNANCE_", "CONSULTATION_", "PERSONA_JWT_")):
            monkeypatch.delenv(name)
    for name, value in {
        "PANTHEON_MEMORY_DATA_DIR": tmp_path, "PANTHEON_MEMORY_STORE_BACKEND": "json",
        "PANTHEON_PERSONA_MEMORY_STORE": tmp_path / "persona.json",
        "PANTHEON_PERSONA_MEMORY_STORE_BACKEND": "json",
        "PANTHEON_TRADE_LESSON_CANDIDATE_STORE": tmp_path / "candidates.json",
        "PANTHEON_MEMORY_AUTH_MODE": "strict", "PANTHEON_MEMORY_AUTHZ_MODE": "local",
        "PANTHEON_MEMORY_JWT_SECRET": "isolated-paper-only", "PERSONA_JWT_SECRET": "isolated-paper-only",
        "RESEARCH_CASE_FILE_ACTOR_ID": ACTOR, "RESEARCH_CASE_FILE_ACTOR_ROLES": "operator",
        "CONSULTATION_DATA_DIR": tmp_path / "consultation", "NO_PROXY": "127.0.0.1",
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
    assert result["outcome"] == "candidate_created", result
    child, = result["detail"]["children"]
    for record in (child, *registered):
        assert record["case_file_id"] == case["case_file_id"] and record["case_file_digest"] == case["digest"]
        assert record["addresses_lessons"] == {"lesson_ids": refs}
