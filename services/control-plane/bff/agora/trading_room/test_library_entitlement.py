"""Governed Library entitlement: derived from verified identity claims, fail-closed, never allow-all."""
from __future__ import annotations

from ..router import make_fail_closed_entitlement_fn  # noqa: F401  (agora.router)
from .library_entitlement import claimed_data_sources, make_governed_library_entitlement_provider


def test_claims_grant_only_declared_sources_and_ignore_wildcard():
    ident = {"user_id": "u", "tenant_id": "t", "claims": {
        "scope": "agora:data:market_ohlcv agora:data:*", "data_sources": ["paper_book", "bad!id"]}}
    assert claimed_data_sources(ident) == {"market_ohlcv", "paper_book"}
    assert claimed_data_sources({"user_id": "u"}) == frozenset()


def test_provider_positive_negative_and_fail_closed():
    prov = make_governed_library_entitlement_provider(lambda: {"market_ohlcv", "paper_book"})
    fn = make_fail_closed_entitlement_fn(prov)
    assert fn("t", "u", claimed_sources={"market_ohlcv", "secret_src"}) == {"market_ohlcv"}  # positive + unknown denied
    assert fn("t", "u") == set()  # unclaimed => deny
    assert fn("", "u", claimed_sources={"market_ohlcv"}) == set()

    def boom():
        raise RuntimeError("registry down")
    assert make_fail_closed_entitlement_fn(make_governed_library_entitlement_provider(boom))(
        "t", "u", claimed_sources={"market_ohlcv"}) == set()
    assert make_fail_closed_entitlement_fn(None)("t", "u", claimed_sources={"x"}) == set()


def test_workspace_route_translates_receipt_413_429(monkeypatch):
    import pytest
    from .library_models import LibraryError, quota_error
    from .library_test_support import Clock, h, idem, make_app
    from .store import TradingRoomStore

    for exc, status in ((quota_error("library_quota_reached", "q"), 429),
                        (LibraryError(413, "REQUEST_TOO_LARGE", "idempotency_response_too_large", "big"), 413)):
        store = TradingRoomStore()
        client = make_app(store, Clock())
        orig = store._record_receipt

        def boom(*a, _exc=exc, **k):
            raise _exc
        monkeypatch.setattr(store, "_record_receipt", boom)
        r = client.post("/bff/agora/strategies/strat-wb/trading-room/proposals",
                        headers=h("u1", "t1", **{"Idempotency-Key": idem()}), json={"strategyVersion": "V4"})
        assert r.status_code == status, r.text
        monkeypatch.setattr(store, "_record_receipt", orig)


def test_user_retained_payload_bytes_counts_idempotency_receipts():
    from .library_models import IdempotencyContext
    from .store import TradingRoomStore

    store = TradingRoomStore()
    before = store.user_retained_payload_bytes("t1", "u1")
    ctx = IdempotencyContext("library.test", "res", "k1", "sha")
    store.record_idempotency_receipt("t1", "u1", ctx, status=200, etag=None,
                                     body={"x": "y" * 2000}, ref={}, now="2026-06-22T10:00:00Z")
    after = store.user_retained_payload_bytes("t1", "u1")
    assert after - before >= 2000
    assert store.user_retained_payload_bytes("t1", "u2") == 0


def test_dependency_lock_populates_plugins_vega_and_factor_rules():
    import pytest
    from .library_models import LibraryError
    from .library_service import LibraryService

    svc = LibraryService.__new__(LibraryService)
    digest = "a" * 64
    widgets = [
        {"widgetType": "factor_series", "id": "w1", "query": {"rule_ref": "r1", "rule_digest": digest},
         "rendererAdapter": "vega_lite",
         "dependencyPins": {"vega": {"vega_lite": "5.21.0", "vega": "5.30.0", "vega_interpreter": "1.0.0"}}},
        {"widgetType": "plug", "id": "w2", "query": {}, "plugin": {
            "plugin_id": "p", "plugin_version": "1.2.3", "artifact_digest": "sha256:" + "b" * 64,
            "host_api_version": "1.0.0"}},
    ]
    assert svc._factor_rule_pins(widgets)[0]["rule_digest"] == digest
    assert svc._vega_runtime(widgets)["adapter_contract_version"] == "1.0.0"
    assert svc._plugin_pins(widgets, {})[0]["plugin_version"] == "1.2.3"
    assert svc._vega_runtime([{"widgetType": "x", "query": {}}]) is None
    with pytest.raises(LibraryError):
        svc._vega_runtime([{"rendererAdapter": "vega_lite"}])
    with pytest.raises(LibraryError):
        svc._factor_rule_pins([{"query": {"rule_ref": "r", "rule_digest": "latest"}}])


def test_vega_runtime_rejects_unpinned_versions():
    import pytest
    from .library_models import LibraryError
    from .library_service import LibraryService

    svc = LibraryService.__new__(LibraryService)
    for bad in ("latest", "^5.30.0", "*"):
        for key in ("vega_lite", "vega", "vega_interpreter"):
            pins = {"vega_lite": "5.21.0", "vega": "5.30.0", "vega_interpreter": "1.0.0", key: bad}
            with pytest.raises(LibraryError):
                svc._vega_runtime([{"rendererAdapter": "vega_lite", "dependencyPins": {"vega": pins}}])
    with pytest.raises(LibraryError):
        svc._assert_pinned({"registry": {"registry_version": "widget_registry.v3"},
                            "vega_runtime": {"adapter_contract_version": "^1.0.0",
                                             "release_build_manifest_ref": "vega-lite@5.21.0+vega@5.30.0"}})


def test_replay_snapshot_missing_translates_to_409_not_500():
    from .library_models import LibraryError
    err = LibraryError(409, "RESOURCE_CONFLICT", "library_replay_snapshot_missing", "missing")
    assert err.status == 409
    import inspect
    from .routes import library as routes_library
    assert "guard(lambda: library.workspace_for_receipt" in inspect.getsource(routes_library)


def test_library_known_sources_cover_all_registry_releases():
    import inspect
    from ...core import app_factory
    src = inspect.getsource(app_factory)
    assert "for version in REGISTRY_RELEASE_FILES" in src
    from ..widget_registry import REGISTRY_RELEASE_FILES, load_registry
    union = set()
    for v in REGISTRY_RELEASE_FILES:
        entries, _ = load_registry(v)
        union.update(s for e in entries.values() for s in (e.get("allowed_data_sources") or []))
    assert "agora.factor.series" in union
