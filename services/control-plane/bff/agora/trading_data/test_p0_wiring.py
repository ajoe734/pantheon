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
