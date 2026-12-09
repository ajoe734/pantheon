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
