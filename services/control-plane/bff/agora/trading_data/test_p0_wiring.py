"""P0-2 regressions: tenant scope on decision queue, live store wiring, fail-closed entitlement."""
from __future__ import annotations

from ..router import create_agora_router  # noqa: F401  (import smoke: router wiring still composes)
from ..trading_room.store import TradingRoomStore, make_trading_room_store
from .adapters import SignalDecisionQueueWidgetAdapter
from .models import WidgetDataQueryRequest
from .service import TradingDataService


def _event(eid: str, tenant: str, user: str) -> dict:
    return {
        "decision_event_id": eid,
        "tenant_id": tenant,
        "user_id": user,
        "strategy_id": "s1",
        "event_type": "signal",
        "triggered_at": "2026-12-01T00:00:00+00:00",
        "no_order_route_proof": TradingRoomStore._REQUIRED_PROOF,
    }


def _req(tenant: str, user: str) -> WidgetDataQueryRequest:
    return WidgetDataQueryRequest(
        tenant_id=tenant, user_id=user, widget_type="signal_decision_queue",
        cutoff="2026-12-08T00:00:00+00:00", params={},
    )


def _ids(resp) -> set:
    blob = str(resp.data)
    return {i for i in ("e-a", "e-b", "e-a2") if i in blob}


def test_signal_decision_queue_does_not_leak_across_tenants():
    store = make_trading_room_store()
    store.upsert_decision_event(_event("e-a", "tenant-a", "u1"))
    store.upsert_decision_event(_event("e-b", "tenant-b", "u1"))
    store.upsert_decision_event(_event("e-a2", "tenant-a", "u2"))
    svc = TradingDataService(trading_room_store=store, is_live_profile=False)
    resp = svc.query_widget_data(_req("tenant-a", "u1"), "tenant-a", "u1")
    assert _ids(resp) == {"e-a"}


def test_signal_decision_queue_without_wired_store_returns_no_events():
    svc = TradingDataService(is_live_profile=False)
    resp = svc.query_widget_data(_req("tenant-a", "u1"), "tenant-a", "u1")
    assert _ids(resp) == set()


def test_library_entitlement_fn_fail_closed():
    from ..router import make_fail_closed_entitlement_fn as mk

    assert mk(None)("t", "u") == set()
    assert mk(lambda t, u: None)("t", "u") == set()

    def boom(t, u):
        raise RuntimeError("provider down")

    assert mk(boom)("t", "u") == set()
    assert mk(lambda t, u: ["agora.strategy.summary"])("t", "u") == {"agora.strategy.summary"}


# ── Review round 2: live research-store reads, explicit unavailable, registry pin ──

def _research_store():
    from ..research.store import MemoryResearchPlanStore

    return MemoryResearchPlanStore()


def _rreq(widget_type: str, tenant="tenant-a", user="u1") -> WidgetDataQueryRequest:
    return WidgetDataQueryRequest(
        tenant_id=tenant, user_id=user, widget_type=widget_type,
        cutoff="2026-12-08T00:00:00+00:00", params={},
    )


def test_candidate_funnel_and_ranking_read_live_store_tenant_scoped():
    store = _research_store()
    cands = [{"lifecycle_state": "discovered"}, {"lifecycle_state": "shortlisted"}]
    store.create_candidate_pool({"pool_id": "p1", "tenant_id": "tenant-a", "user_id": "u1",
                                 "candidates": cands, "snapshot_at": "2026-12-01T00:00:00+00:00"})
    store.create_candidate_pool({"pool_id": "p2", "tenant_id": "tenant-b", "user_id": "u1",
                                 "candidates": [{"lifecycle_state": "x"}]})
    svc = TradingDataService(research_store=store, is_live_profile=False)
    f = svc.query_widget_data(_rreq("candidate_funnel"), "tenant-a", "u1")
    assert f.status == "ok" and f.data["total_candidates"] == 2
    r = svc.query_widget_data(_rreq("candidate_ranking_table"), "tenant-a", "u1")
    assert r.status == "ok" and r.data["total"] == 2


def test_evidence_trace_reads_plans_from_live_store():
    store = _research_store()
    store.create_plan({"plan_id": "pl1", "tenant_id": "tenant-a", "user_id": "u1",
                       "evidence_refs": [{"ref": "e1", "recorded_at": "2026-11-01T00:00:00+00:00"},
                                          {"ref": "e2", "recorded_at": "2026-11-02T00:00:00+00:00"}]})
    store.create_plan({"plan_id": "pl2", "tenant_id": "tenant-b", "user_id": "u1",
                       "evidence_refs": [{"ref": "leak"}]})
    svc = TradingDataService(research_store=store, is_live_profile=False)
    resp = svc.query_widget_data(_rreq("evidence_trace"), "tenant-a", "u1")
    assert resp.status == "ok"
    assert [e["ref"] for e in resp.data["evidence_refs"]] == ["e1", "e2"]


def test_unwired_or_failing_store_is_explicit_source_unavailable_non_live():
    svc = TradingDataService(is_live_profile=False)
    for wt in ("signal_decision_queue", "candidate_funnel", "candidate_ranking_table", "evidence_trace"):
        resp = svc.query_widget_data(_rreq(wt), "tenant-a", "u1")
        assert resp.status == "unavailable", wt
        assert resp.unavailable_reason == "SOURCE_UNAVAILABLE", wt

    class Broken:
        def list_research_plans(self, **kw):
            raise ValueError("db down")

    resp = TradingDataService(research_store=Broken(), is_live_profile=False).query_widget_data(
        _rreq("evidence_trace"), "tenant-a", "u1")
    assert resp.status == "unavailable" and resp.unavailable_reason == "SOURCE_UNAVAILABLE"


def test_validate_widget_spec_any_forwards_registry_version():
    from .. import widget_registry as wr

    spec = {"widget_type": "nope", "spec_version": "2.0"}
    assert wr.validate_widget_spec_any(spec)["registry_version"] == "widget_registry.v1"
    bad = wr.validate_widget_spec_any({**spec, "registry_version": "widget_registry.v999"})
    assert bad["valid"] is False and bad["errors"][0]["code"] == "REGISTRY_VERSION_UNKNOWN"
    v2 = wr.validate_widget_spec_any({**spec, "registry_version": "widget_registry.v2"})
    assert v2["registry_version"] == "widget_registry.v2"
    assert v2["schema_hash"] != wr.validate_widget_spec_any(spec)["schema_hash"]

# ── Data V2 / historical cutoff / filter-limit-rank-funnel-denied (Data D1/D2 HTTP probes) ──
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from .. import widget_registry as wr
from ..research.store import MemoryResearchPlanStore
from .router import create_trading_data_router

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


def _client(store):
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


def _factor_query(**over):
    q = {"rule_ref": "r1", "rule_digest": "d1", "evaluator_semantics_version": "factor_rule_eval.v2",
         "dataset_ref": "ds1", "instrument": "2330", "frequency": "1d",
         "window": {"start": "2026-11-01T00:00:00Z", "end": "2026-11-10T00:00:00Z"}}
    q.update(over)
    return q


def test_dataset_not_entitled_maps_to_denied_status_over_http():
    class Rules:
        def get_rule(self, **kw):
            return {"rule_version": "1", "expression": {"ref": "close"}, "parameters": {}}

    class Datasets:
        def get_inputs(self, **kw):
            raise PermissionError("not entitled")

    svc = TradingDataService(research_store=_store(), is_live_profile=False,
                             factor_rule_provider=Rules(), factor_dataset_provider=Datasets())
    app = FastAPI()
    app.include_router(create_trading_data_router(
        extract_identity=lambda a: {"user_id": "u1", "tenant_id": "t1", "roles": ["operator"]},
        require_read_role=lambda _i: None,
        bff_error=lambda st, _c, m, r, **_k: HTTPException(st, detail={"message": m, "reason": r}),
        utc_now=lambda: NOW, service=svc))
    c = TestClient(app)
    from services.registry.factor_rule import factor_rule_digest
    q = _factor_query(rule_digest=factor_rule_digest({"ref": "close"}, {}))
    r, d = _post(c, _v2("factor_series", "agora.factor.series", q, cutoff="2026-12-08T00:00:00Z"))
    assert r.status_code == 200
    assert d["unavailable_reason"] == "DATASET_NOT_ENTITLED", d
    assert d["status"] == "denied"


def test_malformed_factor_query_is_422_not_200_unavailable():
    c = _client(_store())
    for over in ({"frequency": "2h"}, {"window": {"start": "2026-11-01T00:00:00Z"}},
                 {"window": {"start": "2026-11-01T00:00:00Z", "end": "2026-11-10T00:00:00Z", "x": "y"}},
                 {"window": {"start": "yesterday", "end": "today"}}):
        r = c.post(URL, headers=HDR, json=_v2("factor_series", "agora.factor.series", _factor_query(**over)))
        assert r.status_code == 422, over


def test_historical_cutoff_fails_closed_on_post_cutoff_pool_mutation():
    kw = dict(tenant_id="t1", user_id="u1")
    cut = "2026-12-03T00:00:00+00:00"
    late = "2026-12-08T00:00:00+00:00"
    # Real owner mutation path: member update (_updated_at) + pool update.
    st = _store()
    st.update_candidate_member("p-old", "c1", {"lifecycle_state": "shortlisted", "_updated_at": late}, **kw)
    _, d = _post(_client(st), _v2("candidate_funnel", "agora.candidate.members", cutoff=cut))
    assert d["status"] == "unavailable" and d["unavailable_reason"] == "HISTORICAL_CUTOFF_UNSUPPORTED"
    # Review marker on pool metadata only.
    st = _store()
    st.update_candidate_pool("p-old", {"metadata": {"last_reviewed_at": late}}, **kw)
    _, d = _post(_client(st), _v2("candidate_funnel", "agora.candidate.members", cutoff=cut))
    assert d["status"] == "unavailable" and d["unavailable_reason"] == "HISTORICAL_CUTOFF_UNSUPPORTED"
    # Untouched pool still serves true as-of data.
    _, d = _post(_client(_store()), _v2("candidate_funnel", "agora.candidate.members", cutoff=cut))
    assert d["status"] == "ok"


def test_funnel_limit_applies_to_rows_not_counts():
    c = _client(_store())
    _, d = _post(c, _v2("candidate_funnel", "agora.candidate.members", {"limit": 1}))
    f = d["data"]["funnel"]
    assert len(f) == 1 and f[0] == {"status": "discovered", "count": 2}


# ---- production app_factory Factor provider wiring (FACTOR-PROVIDER-WIRE-BE) ----

def _capture_agora_router_kwargs(**deps):
    import pytest
    from unittest.mock import MagicMock
    from services.control_plane.bff.agora import router as agora_router_mod
    from services.control_plane.bff.tests.bff_compose_stand_ins import resolve_with_stand_ins
    from services.control_plane.bff.core.app_factory import mount_bff_routers

    class _Captured(Exception):
        pass

    _deps = MagicMock()
    _deps.decision_journal_write_owner = None
    captured = {}
    original = agora_router_mod.create_agora_router

    def capture(**kw):
        captured.update(kw)
        raise _Captured()

    agora_router_mod.create_agora_router = capture
    try:
        with pytest.raises(_Captured):
            mount_bff_routers(FastAPI(), dependency_resolver=resolve_with_stand_ins,
                              app_deps=_deps,
                              **deps)
    finally:
        agora_router_mod.create_agora_router = original
    return captured


def test_app_factory_wires_governed_factor_callbacks():
    def rule(**kw): return None
    def reader(**kw): return None
    def ent(**kw): return True
    def scope(**kw): return "s"
    kw = _capture_agora_router_kwargs(factor_rule_lookup=rule, factor_dataset_reader=reader,
                                      factor_entitlement_check=ent, factor_entitlement_scope=scope)
    assert kw["factor_rule_lookup"] is rule
    assert kw["factor_dataset_reader"] is reader
    assert kw["factor_entitlement_check"] is ent
    assert kw["factor_entitlement_scope"] is scope


def test_app_factory_defaults_are_real_governed_fail_closed_callbacks():
    kw = _capture_agora_router_kwargs()
    for k in ("factor_rule_lookup", "factor_dataset_reader", "factor_entitlement_check",
              "factor_entitlement_scope"):
        assert callable(kw[k])
    # No caller authorization / owner reachable in this context => fail closed, never synthetic.
    import pytest
    with pytest.raises(Exception):
        kw["factor_rule_lookup"](tenant_id="t", user_id="u", rule_ref="r")
    assert kw["factor_dataset_reader"](tenant_id="t", user_id="u", dataset_ref="tw_price_daily",
                                       rule_inputs=[{"name": "close", "dataset": "tw_price_daily", "field": "close",
                                                     "availability_lag_days": 0}],
                                       instrument="2330", frequency="1d", start=NOW, end=NOW,
                                       cutoff=NOW, warmup_bars=0, limit=1) is None
    assert kw["factor_entitlement_check"](tenant_id="t", user_id="u", dataset_ref="not-governed") is False
    assert kw["factor_entitlement_check"](tenant_id="", user_id="u", dataset_ref="tw_price_1d") is False


def test_default_rule_lookup_maps_registry_alpha_template_entry():
    from ...core.app_factory import make_default_factor_rule_lookup as mk
    inputs = [{"name": "close", "field": "close", "dataset": "tw_price_daily", "availability_lag_days": 0}]
    entry = {"registry_id": "r1", "version": "1.0.0",
             "metadata": {"alpha_template": {"inputs": inputs, "expression": {"op": "x"}, "parameters": {"n": 3}}}}
    look = mk(lambda rid, tid: entry if rid == "r1" else {})
    assert look(tenant_id="t", user_id="u", rule_ref="r1") == {
        "rule_version": "1.0.0", "inputs": inputs, "expression": {"op": "x"}, "parameters": {"n": 3}}
    assert look(tenant_id="t", user_id="u", rule_ref="nope") is None


def test_default_dataset_reader_never_synthesises_from_bare_closes():
    from ...core.app_factory import make_default_factor_dataset_reader as mk
    query = dict(tenant_id="t", user_id="u", dataset_ref="tw_price_daily", instrument="2330",
                 frequency="1d", start="2026-11-02T00:00:00Z", end=NOW, cutoff=NOW, warmup_bars=0, limit=1,
                 rule_inputs=[{"name": "close", "field": "close", "dataset": "tw_price_daily",
                               "availability_lag_days": 0}])
    assert mk(lambda path: {"symbol": "2330", "closes": [1.0, 2.0]})(**query) is None
    assert mk(lambda path: {"factor_dataset": {"timestamps": [NOW]}})(**query) is None
    assert mk(lambda path: {"schema_version": "daily_bars.window.v1", "query": {}, "bars": []})(**query) is None


# ---- Data V2 agora.factor.series HTTP (Factor F1-F4) ----

def _factor_client(rules, data):
    svc = TradingDataService(factor_rule_provider=rules, factor_dataset_provider=data,
                             is_live_profile=False)
    app = FastAPI()
    app.include_router(create_trading_data_router(
        extract_identity=lambda a: {"user_id": "u1", "tenant_id": "t1", "roles": ["operator"]},
        require_read_role=lambda _i: None,
        bff_error=lambda st, _c, m, r, **_k: HTTPException(st, detail={"message": m, "reason": r}),
        utc_now=lambda: NOW, service=svc))
    return TestClient(app), svc


def _factor_body(case, cutoff="2026-11-12T00:00:00+00:00", **q):
    from services.registry import factor_rule as fr
    query = {"rule_ref": "r1", "rule_digest": fr.factor_rule_digest(case["expression"], case["parameters"]),
             "evaluator_semantics_version": fr.EVALUATOR_SEMANTICS_V2, "dataset_ref": "d",
             "instrument": "X", "frequency": "1d",
             "window": {"start": "2026-11-01T00:00:00Z", "end": "2026-11-12T00:00:00Z"}}
    query.update(q)
    return _v2("factor_series", "agora.factor.series", query, cutoff=cutoff)


def _case():
    from .test_factor_series import _FIX
    return _FIX["cases"]["real_ts_mean_3"]


def test_data_v2_factor_series_http_200_ok():
    from .test_factor_series import Data, Rules
    case = _case()
    c, svc = _factor_client(Rules(case), Data())
    r, d = _post(c, _factor_body(case))
    assert r.status_code == 200 and d["status"] == "ok", d
    assert d["data"]["evaluator_semantics_version"] == "factor_rule_eval.v2"
    assert d["data"]["points"]


def test_data_v2_factor_denied_missing_and_unwired_fail_closed():
    from .test_factor_series import Data, Rules
    case = _case()
    c, _ = _factor_client(Rules(case), Data(deny=True))
    _, d = _post(c, _factor_body(case))
    assert d["status"] == "denied" and d["unavailable_reason"] == "DATASET_NOT_ENTITLED"
    c, _ = _factor_client(Rules(case), Data())
    _, d = _post(c, _factor_body(case, rule_ref="missing"))
    assert d["status"] == "unavailable" and d["unavailable_reason"] == "RULE_NOT_FOUND"
    _, d = _post(c, _factor_body(case, rule_digest="sha256:bad"))
    assert d["status"] == "unavailable" and d["unavailable_reason"] == "RULE_DIGEST_MISMATCH"
    c, _ = _factor_client(None, None)
    _, d = _post(c, _factor_body(case))
    assert d["status"] == "unavailable"  # no synthetic fallback when owners are unwired


def test_data_v2_factor_preserves_omitted_cutoff_for_cache_bypass(monkeypatch):
    from .test_factor_series import Data, Rules
    from .factor_series import FactorSeriesWidgetAdapter
    seen = []
    orig = FactorSeriesWidgetAdapter.query

    def spy(self, request, *a, **kw):
        seen.append(request.cutoff)
        return orig(self, request, *a, **kw)

    monkeypatch.setattr(FactorSeriesWidgetAdapter, "query", spy)
    case = _case()
    c, _ = _factor_client(Rules(case), Data())
    _post(c, _factor_body(case, cutoff=None))
    _post(c, _factor_body(case, cutoff="2026-11-12T00:00:00+00:00"))
    assert seen == [None, "2026-11-12T00:00:00+00:00"]


def test_factory_factor_dated_source_and_live_grant(tmp_path, monkeypatch):
    """Dev-login JWT -> real Data V2 wiring -> Source router -> stored daily partitions."""
    from datetime import datetime
    from urllib.parse import urlsplit
    from urllib.error import HTTPError
    from services.control_plane.bff.auth import policy, test_policy
    from services.control_plane.bff.core import owner_reads
    from services.control_plane.bff.agora import router as agora
    from services.source_ingestion.daily_bars_store import DailyBarsStore
    from services.source_ingestion.tests.test_snapshot_min_closes_window import (
        LatestMarketSnapshot, _point, client, rows_for,
    )

    test_policy._configure_dev_login_identities(monkeypatch)
    for name in ("JWT_SECRET", "JWT_ISSUER", "JWT_AUDIENCE"):
        monkeypatch.setenv("PANTHEON_RUNTIME_" + name, getattr(test_policy, "TEST_" + name))
    monkeypatch.setenv("PANTHEON_BFF_TENANT_ID", "tenant-a")
    monkeypatch.setenv("PANTHEON_SOURCE_INGEST_API_URL", "http://source.test")
    monkeypatch.setenv("PANTHEON_REGISTRY_API_URL", "http://registry.test")
    login = TestClient(test_policy._build_standalone_app(
        test_policy.SessionLifecycleStore(str(tmp_path / "sessions.json"))))

    def headers(name):
        token = test_policy._dev_login(login, name).json()["access_token"]
        return {"Authorization": f"Bearer {token}", "X-Tenant-Id": "tenant-a"}

    operator = headers("operator_a")
    symbol = "1000.TWSE"
    store = DailyBarsStore(tmp_path)
    dates = [f"2026-11-0{i}" for i in range(2, 7)]
    for i, day in enumerate(dates):
        rows = rows_for(1, day, i)
        # Wednesday's close was first available on Thursday.
        publication = dates[3] if i == 2 else day
        rows[0]["available_time"] = datetime.fromisoformat(publication + "T05:30:00+00:00")
        store.write_day(day, rows, ingest_run_id="run-" + day)
    snapshot = LatestMarketSnapshot(symbol=symbol, observed_at="2026-11-06T07:00:00Z",
                                    points=tuple(_point(d, 10.5 + i) for i, d in enumerate(dates)))
    source, runtime = client(tmp_path, {symbol: snapshot})
    from services.registry.alpha_template import load_library_templates, validate_alpha_template
    template = next(t for t in load_library_templates() if t["template_id"] == "qlib_alpha158:MA5")
    case = _case()
    template = validate_alpha_template(dict(template, template_id="local:MEAN3", name="Local mean",
                                            expression=case["expression"], parameters=case["parameters"]))
    reads = []

    def local_http(url, *, auth_token, tenant_id, timeout=None):
        target = urlsplit(url)
        if target.hostname == "registry.test" and target.path == "/api/registry/entries/r1":
            return {"entry": {"registry_id": "r1", "version": "1.0.0", "metadata": {
                "alpha_template": template}}}
        assert target.hostname == "source.test"
        response = source.get(target.path + "?" + target.query, headers={
            "Authorization": "Bearer " + auth_token, "X-Tenant-Id": tenant_id})
        reads.append((target.path, dict(response.request.url.params), response.json()))
        if response.status_code != 200:
            raise HTTPError(url, response.status_code, "source", {}, None)
        return response.json()

    monkeypatch.setattr(owner_reads, "http_request_json", local_http)
    app = FastAPI()
    app.add_middleware(owner_reads.OwnerReadContextMiddleware)
    from services.control_plane.bff.agora.trading_data.factor_series import FactorSeriesWidgetAdapter
    adapters = []
    original_query = FactorSeriesWidgetAdapter.query

    def observe(adapter, *args, **kw):
        adapters.append(adapter)
        return original_query(adapter, *args, **kw)

    monkeypatch.setattr(FactorSeriesWidgetAdapter, "query", observe)
    kwargs = _capture_agora_router_kwargs()
    kwargs.update(extract_identity=policy.extract_identity_jwt, require_read_role=policy.require_read_role,
                  bff_error=policy.bff_error, utc_now=lambda: NOW)
    app.include_router(agora.create_agora_router(**kwargs))
    bff = TestClient(app)
    window = {"start": "2026-11-04T05:30:00Z", "end": "2026-11-06T00:00:00Z"}
    body = _factor_body(case, cutoff="2026-11-06T01:00:00Z", window=window,
                        dataset_ref="tw_price_volume", instrument=symbol)

    def query(headers=operator, request=body):
        response = bff.post(URL, headers=headers, json=request)
        assert response.status_code == 200, response.text
        return response.json()["data"]

    first = query()
    assert first["status"] == "ok", (first, reads)
    assert first["data"]["points"] == [
        {"timestamp": "2026-11-04T05:30:00Z", "value": None, "validity_reason": "not_yet_available"},
        {"timestamp": "2026-11-05T05:30:00Z", "value": 12.5, "validity_reason": None},
    ]

    path, params, payload = reads[0]
    assert path == "/api/source-ingest/history/daily-bars"
    assert params == {"dataset_ref": "tw_price_volume", "symbol": symbol, "frequency": "1d",
                      **window, "cutoff": body["cutoff"], "warmup_bars": "2", "limit": "504"}
    assert [b["event_time"][:10] for b in payload["bars"]] == dates[:4]
    assert first["data"]["dataset_version"] == payload["dataset_version"]
    assert first["data"]["calendar_version"] == payload["calendar_version"]
    assert first["data"]["pit_policy_version"] == payload["pit_policy_version"]
    assert first["cutoff"] == body["cutoff"]
    adapter = adapters[0]
    assert query() == first
    assert adapter.cache_stats()["hits"] == 1
    viewer = headers("viewer")
    assert query(viewer)["status"] == "denied"
    assert source.get(path, params=params, headers=viewer).status_code == 403
    assert source.get(path, params={**params, "limit": 505}, headers=operator).status_code == 422
    assert source.get(path, params={**params, "frequency": "1m"}, headers=operator).status_code == 422
    assert bff.post(URL, headers={**operator, "X-Tenant-Id": "tenant-b"}, json=body).status_code == 403
    assert len(reads) == 2

    # The exact same signed JWT remains valid. Change the current issuer grant
    # without losing the required sources, then revoke one while both keys are warm.
    override = "PANTHEON_BFF_DEV_LOGIN_OPERATOR_A_DATA_SOURCES"
    monkeypatch.setenv(override, "agora.factor.series,market.ohlcv")
    revised = query()
    assert revised["data"] == first["data"]
    assert revised["lineage"] != first["lineage"]
    assert adapter.cache_stats()["hits"] == 1 and adapter.cache_stats()["entries"] == 2
    monkeypatch.setenv(override, "agora.factor.series")
    denied = query()
    assert denied["status"] == "denied" and denied["unavailable_reason"] == "DATASET_NOT_ENTITLED"
    assert not denied["data"] and adapter.cache_stats()["entries"] == 0
    assert adapter.cache_stats()["purges"] == 2 and len(reads) == 3
    monkeypatch.setenv(override, "market.ohlcv")
    assert query()["status"] == "denied"
    without_factor = headers("operator_a")
    monkeypatch.delenv(override)
    assert query(without_factor)["status"] == "denied"
    assert query()["status"] == "ok"

    # The rule digest covers AST and parameters only. A stricter saved input
    # lag must invalidate the warm result even under that same digest.
    template["inputs"][0]["availability_lag_days"] = 1
    delayed = query()
    assert [p["validity_reason"] for p in delayed["data"]["points"]] == ["not_yet_available"] * 2
    assert delayed["lineage"] != first["lineage"]
    template["inputs"][0]["availability_lag_days"] = 0
    mismatched = query(request={**body, "query": {**body["query"], "dataset_ref": "tw_price_daily"}})
    assert mismatched["unavailable_reason"] == "DATASET_UNAVAILABLE"
    missing = query(request={**body, "query": {**body["query"], "instrument": "9999"}})
    assert missing["unavailable_reason"] == "DATA_MISSING" and not missing["data"]

    original_read = runtime._min_closes_reader.read_daily_window

    def revoke_during_read(*args, **kwargs):
        result = original_read(*args, **kwargs)
        monkeypatch.setenv(override, "")
        return result

    monkeypatch.setattr(runtime._min_closes_reader, "read_daily_window", revoke_during_read)
    assert query()["status"] == "denied"
    assert adapter.cache_stats()["entries"] == 0
    monkeypatch.delenv(override)
    monkeypatch.setattr(runtime._min_closes_reader, "read_daily_window", original_read)
    assert query()["status"] == "ok"

    # A revision during Registry lookup must not reuse the preceding warm key,
    # even if the new grant still allows this dataset.
    def revise_during_lookup(url, **kwargs):
        if urlsplit(url).hostname == "registry.test":
            monkeypatch.setenv(override, "agora.factor.series,market.ohlcv")
        return local_http(url, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(owner_reads, "http_request_json", revise_during_lookup)
        assert query()["status"] == "denied"
        assert adapter.cache_stats()["entries"] == 0
    monkeypatch.delenv(override)
    assert query()["status"] == "ok"

    def outage(*args, **kwargs):
        raise OSError("store offline")

    monkeypatch.setattr(runtime._min_closes_reader, "read_daily_window", outage)
    unavailable = query()
    assert unavailable["status"] == "unavailable" and not unavailable["data"]
    assert unavailable["unavailable_reason"] == "DATASET_UNAVAILABLE"
    adapter.close()
