"""Data V2 + historical-cutoff + filter/limit/rank/funnel/denied HTTP proofs (Data D1/D2)."""
from __future__ import annotations

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from .. import widget_registry as wr
from ..research.store import MemoryResearchPlanStore
from .router import create_trading_data_router
from .service import TradingDataService

URL = "/bff/agora/trading-data/query"
V = "widget_registry.v3"
NOW = "2026-12-09T00:00:00+00:00"
HDR = {"Authorization": "Bearer x"}


def _store():
    st = MemoryResearchPlanStore()
    old = [{"artifact_id": "c1", "instrument": "2330", "lifecycle_state": "discovered"},
           {"artifact_id": "c2", "instrument": "2317", "lifecycle_state": "shortlisted"}]
    new = old + [{"artifact_id": "c3", "instrument": "2454", "lifecycle_state": "discovered"}]
    st.create_candidate_pool({"pool_id": "p-old", "tenant_id": "t1", "user_id": "u1",
                              "snapshot_at": "2026-12-02T00:00:00+00:00", "candidates": old})
    st.create_candidate_pool({"pool_id": "p-new", "tenant_id": "t1", "user_id": "u1",
                              "snapshot_at": "2026-12-08T00:00:00+00:00", "candidates": new})
    scores = {
        "c1": {"candidate_id": "c1", "effective_score": 80.0, "rank": 1, "band": "a", "scored_at": "2026-12-08T01:00:00+00:00",
               "components": [{"component_id": "m", "contribution": 80}]},
        "c2": {"candidate_id": "c2", "effective_score": 90.0, "rank": 2, "band": "a", "scored_at": "2026-12-08T01:00:00+00:00",
               "components": []},
    }
    st.replace_candidate_scores("p-new", scores)
    return st


def _client(store, deny=False):
    svc = TradingDataService(research_store=store, is_live_profile=False)
    app = FastAPI()
    app.include_router(create_trading_data_router(
        extract_identity=lambda a: {"user_id": "u1", "tenant_id": "t1", "roles": ["operator"]},
        require_read_role=lambda _i: None,
        bff_error=lambda st, _c, m, r, **_k: HTTPException(st, detail={"message": m, "reason": r}),
        utc_now=lambda: NOW, service=svc))
    return TestClient(app)


def _v2(widget, source, query=None, cutoff=None, **over):
    b = {"request_version": "2.0", "widget_type": widget, "data_source_id": source, "query": query or {},
         "registry_version": V, "registry_checksum": wr.registry_file_checksum(V)}
    if cutoff:
        b["cutoff"] = cutoff
    b.update(over)
    return b


def _post(c, body):
    r = c.post(URL, headers=HDR, json=body)
    return r, (r.json().get("data") if r.status_code == 200 else None)


def test_v2_members_and_score_components_dispatch_distinct_operations():
    c = _client(_store())
    r1, d1 = _post(c, _v2("candidate_ranking_table", "agora.candidate.members"))
    r2, d2 = _post(c, _v2("candidate_ranking_table", "agora.candidate.score_components"))
    assert r1.status_code == r2.status_code == 200
    assert d1["status"] == d2["status"] == "ok"
    assert "candidates" in d1["data"] and "score_components" in d2["data"]
    assert d2["source"] == "agora.candidate.score_components"
    assert d2["data"]["score_components"][0]["components"]
    assert d1["lineage"][0]["query_hash"] != d2["lineage"][0]["query_hash"]


def test_v2_rejects_bad_pin_source_and_query_without_fallback():
    c = _client(_store())
    assert c.post(URL, headers=HDR, json=_v2("candidate_ranking_table", "agora.candidate.members",
                  registry_checksum="sha256:" + "0" * 64)).status_code == 422
    assert c.post(URL, headers=HDR, json=_v2("candidate_funnel", "agora.candidate.score_components")).status_code == 422
    assert c.post(URL, headers=HDR, json=_v2("candidate_funnel", "agora.candidate.members",
                  {"filter": {"a": 1}})).status_code == 422
    assert c.post(URL, headers=HDR, json=_v2("candidate_funnel", "agora.candidate.members", {"limit": 0})).status_code == 422


def test_historical_cutoff_returns_true_as_of_pool_not_newer_state():
    c = _client(_store())
    _, d = _post(c, _v2("candidate_funnel", "agora.candidate.members", cutoff="2026-12-03T00:00:00+00:00"))
    assert d["status"] == "ok"
    assert d["data"]["total_candidates"] == 2          # p-old, not p-new (3)
    assert d["as_of"] == "2026-12-02T00:00:00+00:00"
    assert d["cutoff"] == "2026-12-03T00:00:00+00:00"


def test_historical_cutoff_fail_closed_when_owner_cannot_prove_state():
    c = _client(_store())
    # Before any snapshot existed
    _, d = _post(c, _v2("candidate_funnel", "agora.candidate.members", cutoff="2026-11-01T00:00:00+00:00"))
    assert d["status"] == "unavailable" and d["unavailable_reason"] == "FILTERED_CUTOFF" and d["data"] == {}
    # Ranking: only the latest score run is retained -> as-of score unprovable
    _, d = _post(c, _v2("candidate_ranking_table", "agora.candidate.members", cutoff="2026-12-08T00:30:00+00:00"))
    assert d["status"] == "unavailable" and d["unavailable_reason"] == "HISTORICAL_CUTOFF_UNSUPPORTED"
    # Evidence refs without own timestamps
    st = _store()
    st.create_plan({"plan_id": "pl", "tenant_id": "t1", "user_id": "u1", "evidence_refs": [{"ref": "x"}]})
    _, d = _post(_client(st), _v2("evidence_trace", "agora.research.evidence_refs", cutoff="2026-12-03T00:00:00+00:00"))
    assert d["status"] == "unavailable" and d["unavailable_reason"] == "HISTORICAL_CUTOFF_UNSUPPORTED"


def test_decision_queue_historical_excludes_later_and_untimed_events():
    from ..trading_room.store import TradingRoomStore, make_trading_room_store

    tr = make_trading_room_store()
    for eid, ts in (("e1", "2026-12-01T00:00:00+00:00"), ("e2", "2026-12-08T00:00:00+00:00")):
        tr.upsert_decision_event({"decision_event_id": eid, "tenant_id": "t1", "user_id": "u1", "strategy_id": "s1",
                                  "event_type": "signal", "triggered_at": ts,
                                  "no_order_route_proof": TradingRoomStore._REQUIRED_PROOF})
    svc = TradingDataService(trading_room_store=tr, is_live_profile=False)
    app = FastAPI()
    app.include_router(create_trading_data_router(
        extract_identity=lambda a: {"user_id": "u1", "tenant_id": "t1", "roles": ["operator"]},
        require_read_role=lambda _i: None, bff_error=lambda st, _c, m, r, **_k: HTTPException(st, detail=m),
        utc_now=lambda: NOW, service=svc))
    _, d = _post(TestClient(app), _v2("signal_decision_queue", "agora.trading.events", cutoff="2026-12-02T00:00:00+00:00"))
    assert [e["decision_event_id"] for e in d["data"]["events"]] == ["e1"]


def test_limit_one_returns_at_most_one_row_and_filter_applies():
    c = _client(_store())
    _, d = _post(c, _v2("candidate_ranking_table", "agora.candidate.members", {"limit": 1}))
    assert len(d["data"]["candidates"]) == 1
    # legacy reader keeps equality filter
    body = {"tenant_id": "t1", "user_id": "u1", "widget_type": "candidate_ranking_table",
            "params": {"filter": {"lifecycle_state": "discovered"}}}
    _, d = _post(c, body)
    assert {x["candidate_id"] for x in d["data"]["candidates"]} == {"c1", "c3"}
    _, d = _post(c, {**body, "params": {"unknown": 1}})
    assert d["status"] == "unavailable" and d["unavailable_reason"] == "INVALID_REQUEST"
    assert c.post(URL, headers=HDR, json={**body, "data_source_id": "agora.candidate.members"}).status_code == 422


def test_ranking_rows_carry_owner_score_rank_fields_sorted_by_rank():
    c = _client(_store())
    _, d = _post(c, _v2("candidate_ranking_table", "agora.candidate.members"))
    rows = d["data"]["candidates"]
    assert [r["candidate_id"] for r in rows] == ["c1", "c2", "c3"]
    assert rows[0]["rank"] == 1 and rows[0]["effective_score"] == 80.0 and rows[0]["instrument"] == "2330"
    assert rows[2].get("effective_score") is None  # unscored: no fabricated score


def test_funnel_rows_are_status_count_not_stage_count():
    c = _client(_store())
    _, d = _post(c, _v2("candidate_funnel", "agora.candidate.members"))
    funnel = d["data"]["funnel"]
    assert all(set(r) == {"status", "count"} for r in funnel)
    assert {r["status"]: r["count"] for r in funnel} == {"discovered": 2, "shortlisted": 1}


def test_dataset_not_entitled_maps_to_denied_status():
    from .models import WidgetDataQueryResponse, WidgetDataStatus
    from .service import _mark_denied

    r = WidgetDataQueryResponse(widget_type="factor_series", status="unavailable", source="s", as_of="a", cutoff="c",
                                unavailable_reason="DATASET_NOT_ENTITLED")
    assert _mark_denied(r).status == WidgetDataStatus.DENIED.value
    r2 = r.model_copy(update={"unavailable_reason": "DATASET_UNAVAILABLE"})
    assert _mark_denied(r2).status == "unavailable"
