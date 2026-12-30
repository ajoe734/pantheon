"""Offline Research -> cited evidence -> state probe contract, with fixed owner responses."""
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
import runpy

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.control_plane.bff.core import owner_reads
from services.control_plane.bff.management_read_models import cited_evidence
from services.control_plane.bff.management_read_models.router import create_management_router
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
            assert 7 < kwargs["timeout"] <= 8  # a retry only gets what is left of the demand budget
            if isinstance(response, str):
                raise cf.OwnerUnavailable(response)
            return response(kwargs["body"]["request_id"]) if callable(response) else response

        monkeypatch.setattr(cf, "http_json", read)
        if not instruments:
            owners.routes["/api/personas/p1/instruments"]["instruments"] = []
        demand = post(client)
        attempts = 2 if response == "owner_timeout:8s" else 1  # only a timeout is sent again, once
        assert len(requests) == attempts * int(instruments)
        assert all(sent == requests[0] for sent in requests)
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
        assert report["research_demands_citing_after_release"] == page["data"]["sources"]["research_demands"]["read_count"]
        assert not report["skipped"]
        return report, [row for row in page["data"]["items"] if row["source_owner"] == "search"]

    return run


@pytest.mark.parametrize(("source_id", "kind"), [(KO, "knowledge_object"), ("finding-1", "evidence_item")])
def test_same_stored_search_citation_is_visible_or_redacted_by_reader(open_demand, probe, source_id, kind):
    demand = open_demand(lambda request_id: _news(request_id, source_id))
    item, = demand["case_file"]["groups"]["evidence"]["items"]
    ref = f"evidence:search_excerpt:{source_id}"
    assert (item["item_id"], item["source_owner"], item["source_id"]) == (ref, "search", source_id)
    assert item["excerpt"] == "台積電 (2330) 月營收"
    assert item["citations"] == ["news-2330"] and item["evidence_bundle_id"] == "bundle-news"
    assert item["page_ref"] == "urn:news:2330"
    influence = demand["retrieval_influence"]
    assert influence["selected_evidence_refs"] == [source_id]
    assert ref in influence["metadata"]["cited_item_ids"]

    visible, (row,) = probe("operator")
    assert row["ref_kind"] == kind and row["cited_as"] == [ref]
    assert row["cited_by"][0]["search_excerpt_status"] == "verified"
    assert item["excerpt"] not in str(row)
    assert visible["passed"] and visible["cited"] == [
        {"demand_id": demand["demand_id"], "excerpt_ref_ids": [ref], "excerpt_count": 1}]
    assert visible["citation_counts"]["visible"] == 1
    withheld, (row,) = probe("viewer")
    assert row["ref_id"] == ref and row["redacted"] and row["required_capability"] == "artifact.read"
    assert "search_excerpt_status" not in str(row) and item["excerpt"] not in str(row)
    assert withheld["passed"] and withheld["research_demands_citing_non_test_excerpt"] == 0
    assert withheld["citation_counts"]["redacted"] == 1 and withheld["citation_counts"]["visible"] == 0
    assert withheld["research_demands_with_verified_excerpt_count"] == 1
    assert withheld["verified_search_excerpt_count"] == 1
    assert source_id not in str(withheld) and demand["demand_id"] not in str(withheld)


def test_viewer_redacted_search_citation_with_zero_verified_count_still_fails(open_demand, probe, monkeypatch):
    demand = open_demand(lambda request_id: _news(request_id, KO))
    read = owner_reads.read_records

    def unverified(*args):
        saved, = read(*args)
        saved.pop("case_file")
        return [saved]

    monkeypatch.setattr(owner_reads, "read_records", unverified)
    withheld, (row,) = probe("viewer")
    assert row["ref_id"] == f"evidence:search_excerpt:{KO}" and row["redacted"] is True
    assert row["required_capability"] == "artifact.read"
    assert "search_excerpt_status" not in str(row)
    assert not withheld["passed"] and not withheld["skipped"]
    assert withheld["reason"] == "no_verified_search_excerpt"
    assert withheld["citation_counts"]["redacted"] == 1 and withheld["citation_counts"]["visible"] == 0
    assert withheld["research_demands_citing_non_test_excerpt"] == 0
    assert withheld["research_demands_with_verified_excerpt_count"] == 0
    assert withheld["verified_search_excerpt_count"] == 0
    assert withheld["verified_search_excerpt_counts_present"] is True
    assert KO not in str(withheld) and demand["demand_id"] not in str(withheld)


def test_saved_excerpt_survives_other_sources_filling_global_cap(open_demand, probe, monkeypatch):
    demand = open_demand(_news)
    ref = f"evidence:search_excerpt:{KO}"
    assert ref in demand["retrieval_influence"]["metadata"]["cited_item_ids"]
    item, = demand["case_file"]["groups"]["evidence"]["items"]
    assert item["item_id"] == ref and item["excerpt"].strip()
    newer = [cited_evidence.Citation(
        ref=f"facts:other:{i}", entity_type="meeting_position", entity_ref="mtg-new",
        time="2026-12-16T00:00:00Z", label=None, route_href=None,
    ) for i in range(501)]
    monkeypatch.setitem(cited_evidence.DEFAULT_SOURCE_READERS, "meeting_positions",
                        lambda _: cited_evidence.SourceResult(citations=newer))
    app = FastAPI()
    app.add_middleware(owner_reads.OwnerReadContextMiddleware)
    app.include_router(create_management_router(tenant_payload_fn=lambda _: {"id": TENANT}))
    client = TestClient(app)

    def fetch(path):
        response = client.get(path, headers={"Authorization": "Bearer reader:operator"})
        assert response.status_code == 200
        return response.json()

    path = "/bff/management/evidence?scope=cited&page_size=100"
    global_refs = []
    for offset in range(0, 500, 100):
        page = fetch(path + f"&page_token={offset}")
        assert page["data"]["summary"]["references_truncated"]
        global_refs.extend(row["ref_id"] for row in page["data"]["items"])
    assert page["page_info"]["next_page_token"] is None
    assert len(set(global_refs)) == 500 and ref not in global_refs

    module = runpy.run_path(str(PROBE))
    report = module["run"](fetch, module["_instant"](module["FIXED_AFTER"]))
    assert report["passed"] and not report["references_truncated"], report
    assert report["cited"] == [
        {"demand_id": demand["demand_id"], "excerpt_ref_ids": [ref], "excerpt_count": 1}]


def test_shared_ref_does_not_verify_another_demand(open_demand, probe, monkeypatch):
    demand = open_demand(_news)
    read = owner_reads.read_records

    def shared(*args):
        original, = read(*args)
        missing = deepcopy(original)
        missing.pop("case_file")
        missing["demand_id"] = missing["retrieval_influence"]["metadata"]["demand_id"] = "rd-missing"
        return [missing, original]

    monkeypatch.setattr(owner_reads, "read_records", shared)
    report, (row,) = probe("operator")
    assert len(row["cited_by"]) == 2
    assert report["citation_counts"]["unresolved"] == report["citation_counts"]["visible"] == 1
    assert [c["demand_id"] for c in report["cited"]] == [demand["demand_id"]]


def test_probe_counts_distinct_post_cutoff_pairs_across_pages_without_disclosing_rejections():
    module = runpy.run_path(str(PROBE))
    after = module["_instant"](module["FIXED_AFTER"])
    assert after.isoformat() == "2026-12-08T13:00:00+00:00"

    def row(sid, **extra):
        ref = f"evidence:search_excerpt:{sid}"
        by = {"entity_type": "research_demand", "source": "research_demands", "entity_ref": "rd-one",
              "time": NOW.isoformat(), "search_excerpt_status": "verified"}
        return {"id": ref, "ref_id": ref, "ref_kind": "evidence_item", "source_owner": "search",
                "cited_as": [ref], "redacted": False, "cited_by": [by], **extra}

    boundary = row("boundary")
    boundary["cited_by"][0]["time"] = "2026-12-08T21:00:00+08:00"
    missing = row("missing")
    missing.pop("redacted")
    alias = row("alias", ref_id="evi-alias")
    first = [boundary, row("hidden", redacted=True), row("fixture"), alias, missing,
             row("wrong", source_owner="other"),
             row("other", ref_id="facts:other:x", cited_as=["facts:other:x"], source_owner="registry")]
    page = {"data": {"items": first, "summary": {"complete": True, "references_truncated": False},
                     "sources": {"research_demands": {"status": "ok", "truncated": False}}},
            "page_info": {"total": len(first)}}
    failed = module["run"](lambda _: page, after)
    assert not failed["passed"] and not failed["skipped"] and failed["cited"] == []
    assert failed["citation_counts"] == dict(redacted=1, test=1, unresolved=3, non_search=1, visible=0)
    page["page_info"].update(next_page_token="offset+1", total=2 * len(first) + 1)
    second = deepcopy(page)
    second["page_info"]["next_page_token"] = None
    second["data"]["items"].append(row("news"))
    second["data"]["summary"] = {"complete": False, "references_truncated": True}
    paths = {module["PATH"]: page, module["PATH"] + "&page_token=offset%2B1": second}
    report = module["run"](paths.__getitem__, after)
    assert report["passed"] and report["references_truncated"] and not report["counts_complete"]
    assert report["observed_demands_citing_non_test_excerpt"] == 1
    assert report["citation_counts"] == {**failed["citation_counts"], "visible": 1}
    assert report["cited"][0]["excerpt_ref_ids"] == ["evidence:search_excerpt:news"]
    assert "hidden" not in str(report) and "fixture" not in str(report)
    second["data"]["sources"] = {"research_demands": {"status": "denied"}}
    with pytest.raises(RuntimeError, match="research_demands_source_not_ok"):
        module["run"](paths.__getitem__, after)
    second["data"]["sources"] = page["data"]["sources"]
    second["data"]["summary"] = {"incomplete": True, "sources_not_ok": ["research_demands"]}
    with pytest.raises(RuntimeError, match="research_demands_source_not_ok"):
        module["run"](paths.__getitem__, after)


@pytest.mark.parametrize("change", ["digest", "demand", "blank", "kind", "source_id", "test"])
def test_only_saved_matching_non_test_search_item_verifies(open_demand, probe, monkeypatch, change):
    open_demand(_news)
    read = owner_reads.read_records

    def changed(*args):
        row, = read(*args)
        case = row["case_file"]
        meta = row["retrieval_influence"]["metadata"]
        item, = case["groups"]["evidence"]["items"]
        if change == "digest":
            item["excerpt"] = "different snapshot"
        elif change == "demand":
            meta["demand_id"] = "rd-other"
        else:
            item.update({"blank": {"excerpt": "  "}, "kind": {"kind": "other"},
                         "source_id": {"source_id": "other"}, "test": {"page_ref": "urn:pantheon:l12-e2e:h"}}[change])
            # Isolate semantic mismatches from digest failures in this offline fixture.
            digest = cf._digest({k: v for k, v in case.items() if k not in ("case_file_id", "digest")})
            case["digest"] = row["case_file_digest"] = meta["case_file_digest"] = digest
            case["case_file_id"] = row["case_file_id"] = meta["case_file_id"] = f"casefile-{digest[:24]}"
        return [row]

    monkeypatch.setattr(owner_reads, "read_records", changed)
    report, (row,) = probe("operator")
    assert not report["passed"] and report["cited"] == []
    assert report["citation_counts"]["test" if change == "test" else "unresolved"] == 1
    assert KO not in str(report) and "urn:pantheon" not in str(row)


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
    assert report["citation_counts"]["test"] == 1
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
    assert report["citation_counts"]["non_search"] > 0
    assert report["citation_counts"]["redacted"] == report["citation_counts"]["unresolved"] == 0


def test_no_question_does_not_call_search(open_demand, probe):
    demand = open_demand(None, instruments=False)
    evidence = demand["case_file"]["groups"]["evidence"]
    assert evidence["reason"] == "no_question" and evidence["items"] == []
    report, rows = probe("operator")
    assert not rows and not report["passed"]
