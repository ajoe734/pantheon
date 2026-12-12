"""Collector open kept as provisional open (SOURCE-INGEST-COLLECTOR-OPEN-PROVISIONAL-20261209)."""

from __future__ import annotations

import hashlib

import pytest

from services.source_ingestion import requirement_state as m
from services.source_ingestion.tw_close_reconcile import reconciliation_readback

TWSE = "collector-tw-twse-price-history"
ENDPOINT = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date=20261208&type=ALLBUT0999&response=json"
SHA = hashlib.sha256(b"x").hexdigest()
LINEAGE = {"collector_source_id": TWSE, "exchange_endpoint": ENDPOINT, "bundle_sha256": SHA, "trade_date": "2026-12-08"}


def _point(*, collector: bool, open_=None, close=90.5, event_time=None):
    kw = {}
    if collector:
        kw = {"collector_close": dict(LINEAGE), "provisional_open": open_}
    else:
        kw = {"open": open_}
    return m.MarketSnapshotPoint(
        event_time=event_time or ("2026-12-08T05:30:00Z" if collector else "2026-12-07T16:00:00Z"),
        close=close, source_id="s", connector_id="c", content_ref="r", ingest_run_id="run", market="TW", **kw)


def _snap(*points):
    return m.LatestMarketSnapshot(symbol="0050.TWSE", points=tuple(points), observed_at="2026-12-08T08:00:00Z")


def test_collector_point_keeps_open_as_provisional_not_official():
    p = _point(collector=True, open_=90.4)
    assert p.open is None and p.provisional_open == 90.4 and p.is_provisional
    pub = _snap(p).to_public_dict()
    assert "opens" not in pub
    assert pub["provisional_opens"] == [{"event_time": p.event_time, "open": 90.4, "source_id": TWSE}]


@pytest.mark.parametrize("bad", [None, 0, -1, float("nan"), float("inf"), True, "90"])
def test_invalid_provisional_open_dropped(bad):
    p = _point(collector=True, open_=bad)
    assert p.provisional_open is None
    assert "provisional_opens" not in _snap(p).to_public_dict()


def test_official_point_keeps_open_and_rejects_provisional_open():
    p = _point(collector=False, open_=90.4)
    pub = _snap(p).to_public_dict()
    assert pub["opens"] == [{"event_time": p.event_time, "open": 90.4}]
    assert "provisional_opens" not in pub
    assert m.MarketSnapshotPoint(event_time=p.event_time, close=1.0, source_id="s", connector_id="c",
                                 content_ref="r", ingest_run_id="i", provisional_open=5.0).provisional_open is None


@pytest.mark.parametrize("official_open,outcome", [(90.4, "agree"), (90.6, "mismatch")])
def test_official_replaces_collector_and_records_open_pair(official_open, outcome):
    collector = _point(collector=True, open_=90.4)
    official = _point(collector=False, open_=official_open, event_time="2026-12-07T16:00:00Z")
    by_time = {collector.event_time: (collector, None)}
    reconciled: list = []
    m.LatestMarketSnapshotStore._merge_point(by_time, "0050.TWSE", official, None, reconciled)
    assert list(by_time) == [official.event_time]
    (entry,) = reconciled
    assert entry["collector_open"] == 90.4 and entry["official_open"] == official_open
    assert entry["open_outcome"] == outcome and entry["outcome"] == "agree"
    rb = reconciliation_readback(reconciled)
    assert rb["open_compared"] == 1
    assert rb["open_mismatched"] == (outcome == "mismatch")
    pub = _snap(official).to_public_dict()
    assert "provisional_opens" not in pub and pub["opens"][0]["open"] == official_open


def test_readback_unchanged_without_open_pairs():
    assert set(reconciliation_readback([{"outcome": "agree", "trade_date": "d"}])) == {
        "compared", "agreed", "mismatched", "mismatches"}


def test_compact_round_trip_and_state_round_trip():
    snap = _snap(_point(collector=False, open_=90.0, event_time="2026-12-04T16:00:00Z"),
                 _point(collector=True, open_=90.4))
    back = m.LatestMarketSnapshot.from_dict(snap.to_compact_dict())
    assert back.points == snap.points and back.points[1].provisional_open == 90.4
    assert m.LatestMarketSnapshot.from_dict(snap.to_dict()).points == snap.points


def test_pre_change_compact_row_decodes_without_provisional_open():
    compact = _snap(_point(collector=True, open_=None)).to_compact_dict()
    assert len(compact["points"][0]) <= 8  # pre-change collector rows had no open slot
    back = m.LatestMarketSnapshot.from_dict(compact)
    assert back.points[0].provisional_open is None and back.points[0].open is None
    assert "provisional_opens" not in back.to_public_dict()
