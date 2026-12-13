"""Offline fixtures for the fundamental observations shared by the pool and gate."""
import gzip
import json

import pytest

from services.source_ingestion import candidate_pool_market_feed as feed


MONTHLY = "tw_monthly_revenue"
QUARTERLY = "tw_quarterly_statements"
STATEMENTS = "tw_financial_statement"
EVENT = "2026-03-31"
AVAILABLE = "2026-05-16T10:00:00Z"
INGEST = "2026-05-20T08:30:00Z"
REVISION = "provider_latest_revision_not_first_release"


def _write(root, dataset, day, *rows):
    path = root / "normalized" / dataset / f"date={day}" / "run.jsonl.gz"
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as output:
        for row in rows:
            output.write(json.dumps(row) + "\n")
    return path


def _filing(dataset, symbol="2330.TWSE", event=EVENT, **fields):
    normalized = {
        "dataset": dataset, "symbol_canonical": symbol, "event_time": event,
        "available_time": AVAILABLE, "ingest_time": INGEST, "value_revision": REVISION,
        **fields,
    }
    return {"source_id": "filing", "metadata": {"normalized_row": normalized}}


@pytest.mark.parametrize("dataset, storage, field, other", [
    (MONTHLY, MONTHLY, "revenue", "yoy"),
    (QUARTERLY, STATEMENTS, "eps", "roe"),
])
def test_latest_filing_per_symbol_field_and_event(tmp_path, dataset, storage, field, other):
    # This timestamp sorts after INGEST as text, but represents an earlier instant.
    old = _filing(storage, ingest_time="2026-05-20T16:00:00+08:00",
                  available_time="2026-05-17T10:00:00Z", **{field: 1, other: 3})
    old["source_id"] = "prior"
    latest = _filing(storage, **{field: 2})
    rows = [latest, _filing(storage, event="2025-12-31", **{field: 4}),
            _filing(storage, symbol="2317.TWSE", **{field: 5})]
    prior_field = _filing(storage, ingest_time="2026-05-20T16:00:00+08:00",
                          available_time="2026-05-17T10:00:00Z", **{other: 3})
    prior_field["source_id"] = "prior"
    replacement = _write(tmp_path / "replacement", storage, "2026-05-20", *rows, prior_field)
    daily = tmp_path / "daily"
    _write(daily, storage, "2026-05-20", old, latest)
    _write(daily, storage, "2026-05-21", *rows, old)
    paths = feed._partitions(daily, dataset)
    assert len(paths) == 2
    observed = feed._read_observations(paths, dataset)
    assert observed == feed._read_observations(paths[::-1], dataset)
    assert observed == feed._read_observations([replacement], dataset)
    earlier, winner = observed[f"{field}\x002330.TWSE"]
    assert (earlier["event_time"], earlier["value"]) == ("2025-12-31", 4)
    assert (winner["dataset"], winner["event_time"], winner["value"]) == (dataset, EVENT, 2)
    assert (winner["available_time"], winner["ingest_time"]) == (AVAILABLE, INGEST)
    assert (winner["source_id"], winner["value_revision"]) == ("filing", REVISION)
    assert [o["value"] for o in observed[f"{field}\x002317.TWSE"]] == [5]
    assert [o["value"] for o in observed[f"{other}\x002330.TWSE"]] == [3]


def test_metadata_ingest_and_symbol_aliases_share_one_filing(tmp_path):
    latest = _filing(MONTHLY, revenue=10, ingest_time=None)
    latest["metadata"].update(ingest_time=INGEST, source_dataset="TaiwanStockMonthRevenue")
    missing = _filing(MONTHLY, revenue=99, ingest_time=None)
    missing["metadata"]["available_time"] = "2026-05-21T08:30:00Z"
    path = _write(tmp_path, MONTHLY, "2026-05-21", latest, missing,
                  _filing(MONTHLY, revenue=98, ingest_time="invalid"),
                  _filing(MONTHLY, symbol="2330.TW", revenue=9, ingest_time="2026-05-19T08:30:00Z"))
    observed = feed._read_observations([path], MONTHLY)
    assert list(observed) == ["revenue\x002330.TWSE"]
    [obs] = observed["revenue\x002330.TWSE"]
    assert (obs["value"], obs["ingest_time"], obs["source_dataset"]) == (10, INGEST, "TaiwanStockMonthRevenue")


def test_pool_reads_stored_statements_and_revenue_without_changing_bars(tmp_path):
    day = "2026-05-21"
    _write(tmp_path, "tw_price_daily", day, {"metadata": {"normalized_row": {
        "symbol_canonical": "2330.TWSE", "date": day, "close": 100, "volume": 1000,
        "available_time": f"{day}T10:00:00Z",
    }}})
    price = {"name": "price", "dataset": "tw_price_daily", "field": "close"}
    price_only = feed.build_candidate_pool_market(tmp_path, [price])
    inputs = [price, {"name": "sales", "dataset": MONTHLY, "field": "revenue"},
              {"name": "earnings", "dataset": QUARTERLY, "field": "eps"}]
    for storage, field, value in [(MONTHLY, "revenue", 200), (STATEMENTS, "eps", 2)]:
        _write(tmp_path, storage, day, _filing(storage, **{field: value}),
               _filing(storage, ingest_time="2026-05-19T10:00:00Z", **{field: 1}))
    market = feed.build_candidate_pool_market(tmp_path, inputs)
    symbol = market["symbols"]["2330.TW"]
    assert symbol["bars"] == price_only["symbols"]["2330.TW"]["bars"]
    assert market["trading_sessions"] == price_only["trading_sessions"]
    assert symbol["features"] == {
        name: [{"event_time": EVENT, "available_time": AVAILABLE, "value": value}]
        for name, value in (("sales", 200), ("earnings", 2))
    }
    assert {f"normalized/{MONTHLY}", f"normalized/{STATEMENTS}"} <= set(market["source_refs"])
