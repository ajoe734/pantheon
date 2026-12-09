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
