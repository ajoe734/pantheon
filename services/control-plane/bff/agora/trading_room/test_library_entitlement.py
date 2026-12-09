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
