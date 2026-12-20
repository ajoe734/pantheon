"""Offline Research -> cited evidence -> state probe contract, with fixed owner responses."""
from datetime import datetime, timezone
from pathlib import Path
import runpy

import pytest

from services.control_plane.bff.core import owner_reads
from services.control_plane.bff.management_read_models import cited_evidence
from services.control_plane.bff.management_read_models.service import ManagementService
from services.control_plane.bff.models import OperatorIdentity
from services.control_plane.bff.research import client as research_client
from services.knowledge import case_file as cf
from services.research.research_demand import ResearchDemandStore
from services.research.tests.test_persona_demand_routes_auth import BASE, TENANT, _headers
from services.research.tests.test_retrieval_influence_case_file import demand_route, post
from services.search.gateway import GovernedSearchResponse, RetrievalResult

NOW = datetime(2026, 12, 15, 10, tzinfo=timezone.utc)
KO = "ko-evi-1217cd1c8ccc7274-94a73ebc0814"
SEARCH = "/api/search/v2/query"
PROBE = Path(__file__).resolve().parents[3] / "acceptance/probes/case-file-research-demand-evidence"


def _news(request_id, object_id=KO):
    # Gateway uses result_id and answer_context, with no object_id or excerpt on the match.
    result = RetrievalResult(
        result_id=object_id, request_id=request_id, evidence_bundle_id="bundle-news",
        matched_items=[{"knowledge_object_id": object_id, "source_id": "src-news",
                        "evidence_item_id": "evi-1217cd1c8ccc7274", "content_ref": "urn:news:2330",
                        "citation_label": "news-2330", "matched_terms": ["2330"]}],
        answer_context="台積電 (2330) 月營收", citations=["news-2330"], filters_applied={},
        rejected_items_count=0, relevance_score=0.85, created_at=NOW.isoformat(),
    )
    return GovernedSearchResponse(
        request_id=request_id, trace_id=request_id, results=[result], retrieval_mode="hybrid",
        rejected_items_count=0, filters_applied={}, created_at=NOW.isoformat(),
    ).to_dict()


@pytest.fixture
def open_demand(demand_route, monkeypatch):
    module, client, owners = demand_route
    store = module.research_demand_store
    store._now = lambda: NOW
    monkeypatch.delenv(cf.SEARCH_TIMEOUT_ENV, raising=False)
    original = cf.http_json
    requests = []

    def run(response, *, instruments=True):
        def read(endpoint, path, **kwargs):
            if path != SEARCH:
                return original(endpoint, path, **kwargs)
            requests.append(kwargs["body"])
            assert kwargs["timeout"] == 8
            if isinstance(response, str):
                raise cf.OwnerUnavailable(response)
            return response(kwargs["body"]["request_id"]) if callable(response) else response

        monkeypatch.setattr(cf, "http_json", read)
        if not instruments:
            owners.routes["/api/personas/p1/instruments"]["instruments"] = []
        demand = post(client)
        assert len(requests) == int(instruments)
        if requests:
            request = requests[0]
            assert request["request_id"] == "case-file-" + demand["demand_id"]
            assert request["source_event_id"] == demand["demand_id"]
            assert request["top_k"] == 8 and request["require_citations"] is True
        reloaded = ResearchDemandStore(store.path, now=lambda: NOW)
        monkeypatch.setattr(module, "research_demand_store", reloaded)
        saved, = reloaded.list(TENANT)
        assert saved["retrieval_influence"] == demand["retrieval_influence"]
        indexed = reloaded.influence_store.get_record(saved["retrieval_influence_id"])
        assert indexed.to_dict() == saved["retrieval_influence"]
        return saved

    return run


@pytest.fixture
def probe(demand_route, monkeypatch):
    """Isolate the Research source while retaining the BFF's real reader and redaction policy."""
    _, client, _ = demand_route
    module = runpy.run_path(str(PROBE))

    def read_records(url_builder, path, key):
        assert (path, key) == (BASE, "demands")
        response = client.get(path, headers=_headers())
        assert response.status_code == 200
        return response.json()[key]

    monkeypatch.setattr(research_client, "resolve_orchestrator_base_url", lambda: "http://research.invalid")
    monkeypatch.setattr(owner_reads, "read_records", read_records)
    monkeypatch.setattr(cited_evidence, "DEFAULT_SOURCE_READERS",
                        {"research_demands": cited_evidence.read_research_demands})

    def run(role):
        page = ManagementService().get_cited_evidence(
            identity=OperatorIdentity(operator_id="reader", roles=[role]), tenant_id=TENANT,
            is_operator=role == "operator", page_size=100,
        )
        assert page["data"]["sources"]["research_demands"]["status"] == "ok"
        assert not page["page_info"]["next_page_token"]
        report = module["run"](lambda path: page, module["_instant"](module["FIXED_AFTER"]))
        assert report["research_demands_citing_after_release"] == 1 and not report["skipped"]
        return report, [row for row in page["data"]["items"] if row["source_owner"] == "search"]

    return run


def test_same_stored_search_citation_is_visible_or_redacted_by_reader(open_demand, probe):
    demand = open_demand(_news)
    item, = demand["case_file"]["groups"]["evidence"]["items"]
    ref = f"evidence:search_excerpt:{KO}"
    assert (item["item_id"], item["source_owner"], item["source_id"]) == (ref, "search", KO)
    assert item["excerpt"] == "台積電 (2330) 月營收"
    assert item["citations"] == ["news-2330"] and item["evidence_bundle_id"] == "bundle-news"
    assert item["page_ref"] == "urn:news:2330"
    influence = demand["retrieval_influence"]
    assert influence["selected_evidence_refs"] == [KO]
    assert ref in influence["metadata"]["cited_item_ids"]

    visible, (row,) = probe("operator")
    assert row["ref_kind"] == "knowledge_object" and row["cited_as"] == [ref]
    assert row["cited_by"][0]["search_excerpt_status"] == "verified"
    assert item["excerpt"] not in str(row)
    assert visible["passed"] and visible["cited"] == [
        {"demand_id": demand["demand_id"], "excerpt_ref_ids": [ref], "excerpt_count": 1}]
    withheld, (row,) = probe("viewer")
    assert row["ref_id"] == ref and row["redacted"] and row["required_capability"] == "artifact.read"
    assert "search_excerpt_status" not in str(row) and item["excerpt"] not in str(row)
    assert not withheld["passed"] and withheld["research_demands_citing_non_test_excerpt"] == 0


def test_missing_cited_id_is_not_reconstructed_from_case_or_index(open_demand, probe, monkeypatch):
    demand = open_demand(_news)
    assert demand["retrieval_influence"]["selected_evidence_refs"] == [KO]
    read = owner_reads.read_records

    def omit_search_id(*args):
        # Simulate a missing ID only in the deserialized owner response.
        row, = read(*args)
        row["retrieval_influence"]["metadata"]["cited_item_ids"].remove(f"evidence:search_excerpt:{KO}")
        return [row]

    monkeypatch.setattr(owner_reads, "read_records", omit_search_id)
    report, rows = probe("operator")
    assert not rows and not report["passed"]


def test_marked_excerpt_cannot_pass_even_when_visible(open_demand, probe):
    open_demand(lambda request_id: _news(request_id, "ko-l12-e2e-1"))
    report, (row,) = probe("operator")
    assert not row["redacted"]
    assert row["cited_by"][0]["search_excerpt_status"] == "test"
    assert not report["passed"] and report["cited"] == []


@pytest.mark.parametrize(("response", "reason"), [
    ({"results": []}, None),
    ({"results": [], "rejected_by_reason": {"test_origin": 1}, "rejected_items_count": 1}, None),
    ({"results": [], "results_incomplete": True, "incomplete_reason": "refill_time_budget_exceeded"},
     "search_incomplete:refill_time_budget_exceeded"),
    ("http_403:authz_denied", "http_403:authz_denied"),
    ("owner_timeout:8s", "owner_timeout:8s"),
])
def test_no_search_hits_never_promote_other_citations(open_demand, probe, response, reason):
    demand = open_demand(response)
    evidence = demand["case_file"]["groups"]["evidence"]
    assert evidence["status"] == ("unavailable" if reason else "empty")
    assert evidence["items"] == []
    unavailable = [{"owner": "search_gateway", "reason": reason}] if reason else []
    influence = demand["retrieval_influence"]
    assert evidence["unavailable"] == influence["metadata"]["unavailable_sources"]["evidence"] == unavailable
    assert influence["selected_evidence_refs"] == []
    report, rows = probe("operator")
    assert not rows and not report["passed"]


def test_no_question_does_not_call_search(open_demand, probe):
    demand = open_demand(None, instruments=False)
    evidence = demand["case_file"]["groups"]["evidence"]
    assert evidence["reason"] == "no_question" and evidence["items"] == []
    report, rows = probe("operator")
    assert not rows and not report["passed"]
