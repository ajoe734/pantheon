"""Pantheon stores volume components of the 1-minute capture symbols only
(INTRADAY-CLOSE-CAPTURE-ODD-LOT-BASIS-20261225-DEV-3).

2330 and 0050 report rows are the real 2026-12-22 figures; every other symbol is synthetic.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from functools import partial
from pathlib import Path

import pytest

from services.source_ingestion.connectors import collector_bundle
from services.source_ingestion.connectors.base import SourceEvidenceError
from services.source_ingestion.connectors.collector_bundle import deferred_collector_acknowledgement
from services.source_ingestion.tests.test_intraday_volume_basis import (
    COMPONENT_CATEGORIES,
    ODD_LOT_CASES,
    _adapter,
    _collector_modules,
    _ingest,
    _judge,
    _odd_lot_case,
    _publish_components,
)

ENV = "SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS"
OTHERS = ("1101", "2317", "6669")
LATER = "volume-components-20261222T110000Z"


@pytest.fixture(autouse=True)
def _status_clock(monkeypatch):
    # The fixture bundles finish on 2026-12-22; judge the collector status as of that evening.
    monkeypatch.setattr(collector_bundle, "observed_from_collector_status", partial(
        collector_bundle.observed_from_collector_status,
        now=datetime(2026, 12, 22, 11, 0, tzinfo=timezone.utc)))


def _items():
    """The four reports with 2330, 0050 and three symbols nobody captures."""
    reports = _collector_modules()[2]
    payload = {}
    for category in COMPONENT_CATEGORIES:
        rows = list(reports.ROWS[category])
        template = next(r for r in rows if r[0] == "2330")
        payload[category] = reports.report_payload(
            category, rows=[*rows, *([code, *template[1:]] for code in OTHERS)])
    return reports.collect(payload)


def _lines(root: Path, layer: str) -> list[str]:
    return [line for path in sorted((root / layer).rglob("*.jsonl"))
            if "tw_price_daily_volume_components" in path.parts
            for line in path.read_text(encoding="utf-8").splitlines()]


def _stored(root: Path) -> list[tuple[str, str]]:
    rows = [json.loads(line)["metadata"]["normalized_row"] for line in _lines(root, "normalized")]
    return sorted((r["symbol"], r["category"]) for r in rows)


def _cache_dirs(root: Path) -> list[Path]:
    return sorted((root / "raw").rglob("bundle-volume-components-*"))


def _expected(*symbols: str) -> list[tuple[str, str]]:
    return sorted((s, c) for s in symbols for c in COMPONENT_CATEGORIES)


def _deliver(adapter, root: Path, *, cursor: str | None = None, run: str):
    """One pull the way the configured scheduler does it: persist, then acknowledge."""
    with deferred_collector_acknowledgement():
        result = _ingest(adapter, root, cursor=cursor, run=run)
    result.delivery.acknowledge()
    return result


def _setup(tmp_path: Path, monkeypatch, symbols: str = "2330.TWSE,0050.TWSE"):
    monkeypatch.setenv(ENV, symbols)
    root, host = tmp_path / "root", tmp_path / "host"
    _publish_components(host, _items())
    return root, host, _adapter(host, root)


def _basis(root: Path, symbol: str):
    res = _judge(root, _odd_lot_case(root, symbol), symbol)
    basis = res.source_refs["volume_basis"]
    return (res.outcome, res.reason, basis["comparable_volume"],
            [(c["category"], c["shares"]) for c in basis["components"]])


@pytest.mark.parametrize("symbol", sorted(ODD_LOT_CASES))
def test_filtered_components_reconcile_the_same_as_the_whole_market(tmp_path, monkeypatch, symbol):
    results = {}
    for name, listed in (("filtered", "2330.TWSE,0050.TWSE"), ("whole", ",".join(("2330", "0050", *OTHERS)))):
        root, _, adapter = _setup(tmp_path / name, monkeypatch, listed)
        _odd_lot_case(root, symbol)
        _ingest(adapter, root)
        results[name] = _basis(root, symbol)

    assert results["filtered"] == results["whole"]
    outcome, _, comparable, components = results["filtered"]
    assert outcome == "pass"
    assert comparable == str(ODD_LOT_CASES[symbol]["minute"])
    assert [int(shares) for _, shares in components] == list(ODD_LOT_CASES[symbol]["components"])


def test_only_listed_symbols_reach_normalized_raw_and_bundle_cache(tmp_path, monkeypatch):
    root, _, adapter = _setup(tmp_path, monkeypatch)
    result = _deliver(adapter, root, run="components-1")

    assert len(result.records) == 8
    assert _stored(root) == _expected("0050", "2330")
    raw = _lines(root, "raw")
    assert len(raw) == 8
    assert not any(code in line for line in raw for code in ('"symbol": "1101"', '"symbol":"1101"'))
    (cache,) = _cache_dirs(root)
    manifest = json.loads((cache / "manifest.json").read_text(encoding="utf-8"))
    cached = {p.name for p in cache.iterdir()} - {"manifest.json", "persisted_boundary.json"}
    assert len(manifest["items"]) == len(cached) == 8
    assert cached == {Path(i["raw_path"]).name for i in manifest["items"]}


@pytest.mark.parametrize("value", [None, "", " , "])
def test_without_a_symbol_list_the_bundle_stays_pending_with_a_reason(tmp_path, monkeypatch, value):
    root, _, adapter = _setup(tmp_path, monkeypatch)
    if value is None:
        monkeypatch.delenv(ENV)
    else:
        monkeypatch.setenv(ENV, value)
    result = _deliver(adapter, root, run="components-1")

    assert not result.records and not result.no_new_data and not result.complete
    assert result.next_cursor is None
    assert result.observed["health_state"] == "degraded"
    assert any(f"intraday_symbol_list_unavailable:{ENV}" in reason for reason in result.observed["reasons"])
    assert not _lines(root, "normalized") and not _lines(root, "raw") and not _cache_dirs(root)

    monkeypatch.setenv(ENV, "2330.TWSE")
    assert len(_deliver(adapter, root, cursor=result.next_cursor, run="components-2").records) == 4


def test_list_lost_after_consumption_is_not_reported_as_no_new_data(tmp_path, monkeypatch):
    root, _, adapter = _setup(tmp_path, monkeypatch)
    first = _deliver(adapter, root, run="components-1")
    monkeypatch.delenv(ENV)
    again = _deliver(adapter, root, cursor=first.next_cursor, run="components-2")

    assert not again.no_new_data and again.observed["health_state"] == "degraded"
    assert any("intraday_symbol_list_unavailable" in reason for reason in again.observed["reasons"])


def test_repeat_pulls_and_republished_bundles_write_nothing_new(tmp_path, monkeypatch):
    root, host, adapter = _setup(tmp_path, monkeypatch)
    first = _deliver(adapter, root, run="components-1")
    written = (_lines(root, "normalized"), _lines(root, "raw"))

    again = _deliver(adapter, root, cursor=first.next_cursor, run="components-2")
    assert not again.records and again.no_new_data
    _publish_components(host, _items(), run_id=LATER)
    republished = _deliver(adapter, root, cursor=again.next_cursor, run="components-3")
    assert not republished.records and republished.no_new_data and republished.complete
    assert republished.next_cursor.endswith(LATER)
    settled = _deliver(adapter, root, cursor=republished.next_cursor, run="components-4")
    assert not settled.records and settled.no_new_data
    assert (_lines(root, "normalized"), _lines(root, "raw")) == written


def test_a_grown_list_adds_only_the_new_symbol(tmp_path, monkeypatch):
    root, host, adapter = _setup(tmp_path, monkeypatch, "2330.TWSE")
    first = _deliver(adapter, root, run="components-1")

    monkeypatch.setenv(ENV, "2330.TWSE,0050.TWSE")
    # The already consumed boundary stays accepted.
    assert _deliver(adapter, root, cursor=first.next_cursor, run="components-2").no_new_data
    _publish_components(host, _items(), run_id=LATER)
    second = _deliver(adapter, root, cursor=first.next_cursor, run="components-3")

    assert len(second.records) == 4
    assert _stored(root) == _expected("0050", "2330")
    for symbol in ODD_LOT_CASES:
        assert _basis(root, symbol)[0] == "pass"


def test_capped_pulls_deliver_every_listed_row_once_even_if_the_list_shrinks(tmp_path, monkeypatch):
    root, _, adapter = _setup(tmp_path, monkeypatch, "1101,2317,0050,2330")
    cursor, sizes = None, []
    for attempt in range(8):
        with deferred_collector_acknowledgement():
            result = adapter.pull(cursor=cursor, max_records=3)
        if result.records:
            _ingest_records(adapter, root, result, f"components-{attempt}")
        result.delivery.acknowledge()
        sizes.append(len(result.records))
        cursor = result.next_cursor
        if attempt == 0:
            monkeypatch.setenv(ENV, "2317,0050,2330")  # 1101 leaves after its first rows
        if result.complete:
            break

    assert result.complete and all(size <= 3 for size in sizes)
    stored = _stored(root)
    assert len(stored) == len(set(stored))
    assert set(_expected("0050", "2317", "2330")) <= set(stored)


def _ingest_records(adapter, root, result, run):
    from types import SimpleNamespace

    from services.source_ingestion.market_data_storage import MarketDataStorageWriter

    MarketDataStorageWriter(root).write_run(
        result=SimpleNamespace(records=result.records, run=SimpleNamespace(ingest_run_id=run)),
        connector=adapter.connector())


def test_list_is_capped_like_the_minute_capture(tmp_path, monkeypatch):
    filler = [f"{n}" for n in range(3000, 3200)]
    root, _, adapter = _setup(tmp_path, monkeypatch, ",".join([*filler, "2330"]))
    result = _deliver(adapter, root, run="components-1")

    assert not result.records and result.no_new_data
    assert not _lines(root, "normalized")


def test_components_outside_a_components_run_are_rejected(tmp_path, monkeypatch):
    monkeypatch.setenv(ENV, "2330")
    host, root = tmp_path / "host", tmp_path / "root"
    _publish_components(host, _items(), run_id="close-2026-12-22-1800")
    with pytest.raises(SourceEvidenceError):
        _adapter(host, root).pull()
