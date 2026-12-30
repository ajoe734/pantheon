"""candidate_pool_market.v1 is built from the governed normalized tw_price_daily partitions."""
import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.registry.candidate_pool import _market
from services.source_ingestion import candidate_pool_market_feed as feed
from services.source_ingestion.routers.ingest_operations import create_ingest_operations_router

INPUTS = [{"name": "price", "dataset": "tw_price_daily", "field": "close"},
          {"name": "turnover", "dataset": "tw_price_daily", "field": "volume"}]


def _row(symbol, day, close, volume=1000, value=100000, available=None):
    return {"source_id": f"{symbol}-{day}", "dataset": "tw_price_daily", "metadata": {"normalized_row": {
        "date": day, "symbol_canonical": symbol, "symbol": symbol[:4], "venue": "TWSE", "close": close,
        "volume": volume, "value": value, "available_time": available or f"{day}T18:00:00+08:00"}}}


def _write(root, rows, run="run-1"):
    for row in rows:
        day = row["metadata"]["normalized_row"]["date"]
        path = root / "normalized" / "tw_price_daily" / f"date={day}" / f"{run}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as handle:
            handle.write(json.dumps(row) + "\n")


@pytest.fixture(autouse=True)
def _clear():
    feed._CACHE.clear()
    feed._FLOW_CACHE.clear()


def test_builds_a_market_the_screen_accepts(tmp_path):
    _write(tmp_path, [_row(s, d, 100 + i) for s in ("2330.TW", "2317.TW")
                      for i, d in enumerate(["2026-10-29", "2026-10-30"])])
    market = feed.build_candidate_pool_market(tmp_path, INPUTS, decision_day="2026-11-02")
    raw, symbols = _market(market)  # the registry's own validator
    assert raw["scope"] == "all_governed_tw" and set(symbols) == {"2330.TW", "2317.TW"}
    assert market["trading_sessions"] == ["2026-10-29", "2026-10-30"]
    assert market["calendar_coverage_through"] == "2026-11-02"
    bar = symbols["2330.TW"]["bars"][-1]
    assert bar["traded_value"] == 100000 and bar["suspended"] is False and bar["available_time"]


@pytest.mark.parametrize("reader_mode", ["run_files", "daily_bars"])
def test_hosted_shape_lettered_universe_is_identical_in_paper_and_research(tmp_path, monkeypatch, reader_mode):
    """Hosted boundary shape: 1,429 codes, including 144 lettered codes; no alias collides."""
    import re
    from services.research.template_demand_search import market_from_dataset
    from services.research.tests.test_governed_market_dataset import store_from_records

    symbols = [f"{1000 + i}.TW" for i in range(1285)] + [f"{10000 + i}B.TWO" for i in range(144)]
    symbols[0], symbols[1] = "00631.TW", "00631L.TW"
    # Keep the hosted total at 144 lettered codes, including the collision regression above.
    symbols[-1] = "2887.TW"
    days = ["2026-10-29", "2026-10-30"]
    records = [{"instrument": s, "date": d, "open": 99.0, "high": 101.0, "low": 98.0,
                "close": 100.0, "volume": 1000.0, "traded_value": 10_000_000.0,
                "available_time": f"{d}T11:00:00Z"} for s in symbols for d in days]
    dataset = {"records": records, "source_dataset_refs": ["fixture:hosted-boundary-shape"]}
    research = market_from_dataset(dataset, root=tmp_path)
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", reader_mode)
    if reader_mode == "daily_bars":
        store_from_records(tmp_path, records)
    else:
        _write(tmp_path, [_row(r["instrument"], r["date"], r["close"], value=r["traded_value"])
                          for r in records])
    paper = feed.build_candidate_pool_market(tmp_path, INPUTS)
    before = sum(bool(re.fullmatch(r"[0-9]{4,6}\.(TW|TWO)", s)) for s in symbols)
    assert before == 1285 and len(paper["symbols"]) == 1429
    assert set(_market(paper)[1]) == set(_market(research)[1]) == set(symbols)
    assert "00631.TW" in paper["symbols"] and "00631L.TW" in paper["symbols"]


def test_zero_volume_is_suspended_and_missing_volume_is_not_imputed(tmp_path):
    rows = [_row("2330.TW", "2026-10-30", 10, volume=0), _row("2317.TW", "2026-10-30", 10)]
    del rows[1]["metadata"]["normalized_row"]["volume"], rows[1]["metadata"]["normalized_row"]["value"]
    _write(tmp_path, rows)
    bars = {s: p["bars"][-1] for s, p in feed.build_candidate_pool_market(tmp_path, INPUTS)["symbols"].items()}
    assert bars["2330.TW"]["suspended"] is True
    assert "suspended" not in bars["2317.TW"] and "traded_value" not in bars["2317.TW"]


def test_late_revision_replaces_the_earlier_version(tmp_path):
    _write(tmp_path, [_row("2330.TW", "2026-10-30", 10)])
    _write(tmp_path, [_row("2330.TW", "2026-10-30", 11, available="2026-10-31T09:00:00+08:00")], run="run-2")
    [bar] = feed.build_candidate_pool_market(tmp_path, INPUTS)["symbols"]["2330.TW"]["bars"]
    assert bar["close"] == 11


def test_missing_dataset_is_needs_data_naming_it(tmp_path):
    with pytest.raises(feed.CandidatePoolMarketNeedsData) as err:
        feed.build_candidate_pool_market(tmp_path, INPUTS)
    assert err.value.dataset == "tw_price_daily"


def test_missing_feature_dataset_is_needs_data_naming_it(tmp_path):
    _write(tmp_path, [_row("2330.TW", "2026-10-30", 10)])
    inputs = INPUTS + [{"name": "pe", "dataset": "tw_valuation_daily", "field": "pe_ratio"}]
    with pytest.raises(feed.CandidatePoolMarketNeedsData) as err:
        feed.build_candidate_pool_market(tmp_path, inputs)
    assert err.value.dataset == "tw_valuation_daily"


def test_unaccounted_weekday_gap_refuses_rather_than_guess_a_calendar(tmp_path):
    _write(tmp_path, [_row("2330.TW", "2026-10-28", 10)])
    with pytest.raises(feed.CandidatePoolMarketNeedsData, match="no governed holiday evidence"):
        feed.build_candidate_pool_market(tmp_path, INPUTS, decision_day="2026-11-02")
    # a weekend alone is not a gap
    feed.build_candidate_pool_market(tmp_path, INPUTS, decision_day="2026-10-29")


def test_second_call_reads_no_partition_until_one_changes(tmp_path, monkeypatch):
    _write(tmp_path, [_row("2330.TW", "2026-10-30", 10)])
    feed.build_candidate_pool_market(tmp_path, INPUTS, decision_day="2026-11-02")
    monkeypatch.setattr(feed, "_read_bars", lambda *_: (_ for _ in ()).throw(AssertionError("re-read")))
    feed.build_candidate_pool_market(tmp_path, INPUTS, decision_day="2026-11-02")
    _write(tmp_path, [_row("2330.TW", "2026-11-02", 12)])
    with pytest.raises(AssertionError):
        feed.build_candidate_pool_market(tmp_path, INPUTS, decision_day="2026-11-03")


def test_endpoint_serves_market_and_names_missing_dataset(tmp_path):
    app = FastAPI()
    app.include_router(create_ingest_operations_router(SimpleNamespace(MARKET_DATA_STORAGE_ROOT=tmp_path)))
    client = TestClient(app)
    missing = client.post("/api/source-ingest/candidate-pool-market", json={"inputs": INPUTS})
    assert missing.status_code == 404 and missing.json()["detail"] == {
        "code": "needs_data", "dataset": "tw_price_daily", "detail": missing.json()["detail"]["detail"]}
    _write(tmp_path, [_row("2330.TW", "2026-10-30", 10)])
    ok = client.post("/api/source-ingest/candidate-pool-market", json={"inputs": INPUTS})
    assert ok.status_code == 200 and ok.json()["schema_version"] == "candidate_pool_market.v1"
    assert client.post("/api/source-ingest/candidate-pool-market", json={"inputs": "x"}).status_code == 422


def test_market_without_capture_evidence_attests_nothing_and_names_missing_dataset(tmp_path):
    _write(tmp_path, [_row("2330.TW", "2026-10-29", 10), _row("2330.TW", "2026-10-30", 11)])
    market = feed.build_candidate_pool_market(tmp_path, INPUTS)
    assert market["includes_delisted"] is False and market["includes_suspended"] is False
    att = market["survivorship_attestation"]
    assert att["suspended"]["missing_dataset"].startswith("tw_trading_suspension")
    _, _ = _market(market)


# --- SOURCE-MARKET-STORE-BACKFILL-AND-CLEANUP-20261118-R2: bars through DailyBarsReader -----------------

def _bars_state():
    from services.source_ingestion.security_listing import ListingState

    state = ListingState(last_success_date="2026-11-17")
    for sym in ("2330", "2317"):
        state.allowlist[sym] = {"venue": "TWSE", "category": "x", "cfi": "ESVUFR", "is_warrant": False,
                                "first_seen": "2026-01-01", "last_seen": "2026-11-17"}
    return state


def _backfilled(tmp_path):
    pytest.importorskip("pyarrow")
    from scripts import backfill_daily_bars as bf
    from services.source_ingestion.corporate_action_reader import persist_verified_actions

    _write(tmp_path, [_row(s, d, 100 + i, volume=i * 10, value=(100 + i) * i * 10) for s in ("2330.TW", "2317.TW")
                      for i, d in enumerate(["2026-10-29", "2026-10-30"])])
    bf.backfill(tmp_path, _bars_state(), today="2026-11-17", apply=True)
    persist_verified_actions(tmp_path, [])


def _core(market):
    return {s: [{k: b[k] for k in ("event_time", "close", "open", "high", "low", "volume", "suspended") if k in b}
                for b in p["bars"]] for s, p in market["symbols"].items()}


def test_daily_bars_reader_gives_the_same_bars_and_sessions_and_rollback_setting(tmp_path, monkeypatch):
    _backfilled(tmp_path)
    monkeypatch.delenv("PANTHEON_DAILY_PRICE_READER", raising=False)
    old = feed.build_candidate_pool_market(tmp_path, INPUTS, decision_day="2026-11-02")
    feed._CACHE.clear()
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    new = feed.build_candidate_pool_market(tmp_path, INPUTS, decision_day="2026-11-02")
    assert _core(new) == _core(old)
    assert new["trading_sessions"] == old["trading_sessions"]
    assert new["calendar_coverage_through"] == old["calendar_coverage_through"]
    assert new["source_refs"][0].startswith("daily_bars@sha256:")
    _market(new)  # the registry's validator accepts it
    feed._CACHE.clear()
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")  # rollback state
    assert feed.build_candidate_pool_market(tmp_path, INPUTS, decision_day="2026-11-02")["source_refs"][0].startswith("normalized/")


def test_daily_bars_mode_has_no_run_files_needed_for_bars_and_attestation_fails_closed(tmp_path, monkeypatch):
    import shutil

    _backfilled(tmp_path)
    shutil.rmtree(tmp_path / "normalized" / "tw_price_daily")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    market = feed.build_candidate_pool_market(tmp_path, INPUTS)
    assert set(market["symbols"]) == {"2330.TW", "2317.TW"}
    assert market["includes_delisted"] is False  # no capture evidence left: never assumed


def test_daily_bars_mode_names_the_dataset_when_daily_bars_are_empty(tmp_path, monkeypatch):
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    with pytest.raises(feed.CandidatePoolMarketNeedsData) as err:
        feed.build_candidate_pool_market(tmp_path, INPUTS)
    assert err.value.dataset == "tw_price_daily"


def test_daily_bars_mode_cache_follows_the_manifests(tmp_path, monkeypatch):
    _backfilled(tmp_path)
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    first = feed.build_candidate_pool_market(tmp_path, INPUTS)
    assert feed.build_candidate_pool_market(tmp_path, INPUTS) is first


def test_switched_feed_lists_symbols_through_the_reader_not_the_store(tmp_path, monkeypatch):
    from services.source_ingestion import daily_bars_store as dbs

    _backfilled(tmp_path)
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    monkeypatch.setattr(dbs.DailyBarsStore, "symbol_stats",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("DailyBarsStore.symbol_stats used")))
    market = feed.build_candidate_pool_market(tmp_path, INPUTS)
    assert set(market["symbols"]) == {"2330.TW", "2317.TW"}
    assert all(len(p["bars"]) == 2 for p in market["symbols"].values())


def test_survivorship_attestation_reads_daily_bars_and_the_cleanup_guard_marks_it_switched():
    """G2 closed: in daily_bars mode the attestation reads status and lineage from daily bars; the guard lists
    the part as switched, and the old read stays in the file for rollback."""
    from scripts.cleanup_market_run_files import KNOWN_RUN_FILE_READERS

    parts = [r for r in KNOWN_RUN_FILE_READERS if r["file"].endswith("candidate_pool_market_feed.py")]
    assert {r["part"]: r["switched"] for r in parts} == {"bars and sessions": True, "survivorship attestation (G2)": True}
    text = open(feed.__file__, encoding="utf-8").read()
    assert "def _read_bars(" in text and "_read_captures_from_daily_bars" in text
    assert "price_adjustment = _read_bars_from_daily_bars_with_adjustment(root)" in text


# --- SOURCE-DAILY-BARS-VALUE-TIME-STATUS-COLUMNS-20261118: traded value and available time -----------------------

def _instant(text):
    from services.registry.factor_rule import _parse_timestamp_utc

    return _parse_timestamp_utc(text)


def test_daily_bars_feed_available_time_and_traded_value_equal_the_run_file_read(tmp_path, monkeypatch):
    pytest.importorskip("pyarrow")
    from scripts import backfill_daily_bars as bf

    rows = [_row("2330.TW", "2026-10-29", 100, volume=10, value=1234.5, available="2026-10-29T18:05:07.250000+08:00"),
            _row("2330.TW", "2026-10-30", 101, volume=0, value=0.0),  # a suspended day: zero value is a value
            _row("2317.TW", "2026-10-29", 50, volume=5, value=250, available="2026-10-29T16:00:00Z"),
            _row("2317.TW", "2026-10-30", 51, volume=5, value=255)]
    del rows[3]["metadata"]["normalized_row"]["value"]  # the source gave no value: no traded_value, never zero
    _write(tmp_path, rows)
    bf.backfill(tmp_path, _bars_state(), today="2026-11-17", apply=True)
    from services.source_ingestion.corporate_action_reader import persist_verified_actions
    persist_verified_actions(tmp_path, [])
    monkeypatch.delenv("PANTHEON_DAILY_PRICE_READER", raising=False)
    old = feed.build_candidate_pool_market(tmp_path, INPUTS)
    feed._CACHE.clear()
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    new = feed.build_candidate_pool_market(tmp_path, INPUTS)
    mismatches = 0
    for symbol, entry in old["symbols"].items():
        for a, b in zip(entry["bars"], new["symbols"][symbol]["bars"]):
            mismatches += _instant(a["available_time"]) != _instant(b["available_time"]) or a.get("traded_value") != b.get("traded_value")
    assert mismatches == 0
    assert new["symbols"]["2330.TW"]["bars"][0]["traded_value"] == 1234.5
    assert new["symbols"]["2330.TW"]["bars"][1]["traded_value"] == 0.0
    assert "traded_value" not in new["symbols"]["2317.TW"]["bars"][1]
    assert _instant(new["symbols"]["2330.TW"]["bars"][0]["available_time"]) == _instant("2026-10-29T10:05:07.250000Z")


def test_daily_bars_feed_omits_a_bar_with_no_available_time_and_never_invents_1430(tmp_path, monkeypatch):
    pytest.importorskip("pyarrow")
    from services.source_ingestion import daily_bars_store as dbs

    store = dbs.DailyBarsStore(tmp_path)
    store.write_day("2026-10-30", [{"market": "TW", "symbol": "2330.TW", "trade_date": "2026-10-30", "open": 1.0, "high": 1.0,
                                    "low": 1.0, "close": 1.0, "volume": 1.0, "adjusted": False, "source_id": "s",
                                    "ingest_run_id": "r", "lineage_ref": "r", "content_hash": "h"}], ingest_run_id="r")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    with pytest.raises(feed.CandidatePoolMarketNeedsData, match="no usable daily bars"):
        feed.build_candidate_pool_market(tmp_path, INPUTS)


# --- the real collector pages (recorded official responses) through the production storage writer -------------

@pytest.fixture(scope="module")
def _official_files(tmp_path_factory):
    from services.source_ingestion.tests import test_tw_suspension_holidays_intake as intake

    return intake.collector_files(tmp_path_factory.mktemp("official"))


def test_daily_bars_captures_equal_the_run_file_captures_on_the_real_pages(_official_files, tmp_path, monkeypatch):
    """G2: the attestation reads status and lineage from daily bars; ref, source id, upstream endpoint and the
    not traded sets equal the run file read."""
    pytest.importorskip("pyarrow")
    from services.source_ingestion.tests import test_tw_suspension_holidays_intake as intake

    root = tmp_path / "store"
    intake.store_all(_official_files, root, tmp_path, monkeypatch, sources=(intake.TWSE_PRICE, intake.TPEX_PRICE))
    _, _, old = feed._read_bars(feed._partitions(root, "tw_price_daily"), captures_only=True)
    new = feed._read_captures_from_daily_bars(root, sorted({session for session, _ in old}))
    assert set(new) == set(old) == {("2026-11-10", "TWSE"), ("2026-06-18", "TPEx")}
    for key in old:
        assert new[key]["ref"] == old[key]["ref"], key
        assert new[key]["non_traded"] == old[key]["non_traded"], key
    assert len(new[("2026-11-10", "TWSE")]["non_traded"]) == 14
    selected = frozenset({sorted(new[("2026-11-10", "TWSE")]["non_traded"])[0]})
    projected = feed._read_captures_from_daily_bars(root, sorted({s for s, _ in new}), symbols=selected)
    assert projected.keys() == new.keys()
    for key, cap in new.items():
        assert projected[key]['ref'] == cap['ref']
        assert projected[key].get('non_traded') == (
            cap['non_traded'] & selected if cap.get('non_traded') is not None else None)
    assert "@MI_INDEX#" in new[("2026-11-10", "TWSE")]["ref"] and "@dailyQuotes#" in new[("2026-06-18", "TPEx")]["ref"]


def test_survivorship_attestation_in_daily_bars_mode_equals_the_run_file_read_without_run_files(_official_files, tmp_path, monkeypatch):
    pytest.importorskip("pyarrow")
    import shutil

    from services.source_ingestion.tests import test_tw_suspension_holidays_intake as intake

    root = tmp_path / "store"
    intake.store_all(_official_files, root, tmp_path, monkeypatch)
    from services.source_ingestion.corporate_action_reader import persist_verified_actions
    persist_verified_actions(root, [])
    monkeypatch.delenv("PANTHEON_DAILY_PRICE_READER", raising=False)
    old = feed.build_candidate_pool_market(root, INPUTS)["survivorship_attestation"]
    feed._CACHE.clear()
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    shutil.rmtree(root / "normalized" / "tw_price_daily")  # the price run files are gone; the others stay
    new = feed.build_candidate_pool_market(root, INPUTS)["survivorship_attestation"]
    assert new == old


def _status_observation(root, day, venue, *, empty=False, non_traded=(), run='r', observed='2026-11-29T01:00:00Z'):
    source = 'collector-tw-twse-price-history' if venue == 'TWSE' else 'collector-tw-tpex-price-history'
    sha = ('a' if venue == 'TWSE' else 'b') * 64
    path = root / 'normalized' / 'tw_market_status_capture' / f'date={day}' / f'{run}-{venue}.jsonl'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({'metadata': {'content_hash': f'sha256:{sha}', 'available_time': observed,
        'collector': {'source_id': source, 'bundle_sha256': sha, 'bundle_status': 'complete'},
        'normalized_row': {'schema_version': 'tw_market_status_capture.v1', 'dataset': 'tw_market_status_capture',
            'trade_date': day, 'exchange': venue, 'venue': venue,
            'upstream_endpoint': 'MI_INDEX' if venue == 'TWSE' else 'dailyQuotes', 'response_sha256': sha,
            'status_known': not empty, 'no_data': empty, 'row_count': 0 if empty else 2,
            'non_traded': list(non_traded)}}}) + '\n')
    return path


def test_two_dated_empty_responses_close_a_past_weekday_only(tmp_path):
    day = '2026-07-10'
    today = '2026-11-30'
    _status_observation(tmp_path, day, 'TWSE', empty=True)
    assert feed._read_closed_days_from_store(tmp_path, today=today) == {}
    _status_observation(tmp_path, day, 'TPEx', empty=True)
    closed = feed._read_closed_days_from_store(tmp_path, today=today)
    assert day in closed and 'a' * 64 in closed[day]['ref'] and 'b' * 64 in closed[day]['ref']
    assert feed._read_closed_days_from_store(tmp_path, today=day) == {}
    # Even later readers may not convert a same-day empty observation into a closure.
    _status_observation(tmp_path, day, 'TPEx', empty=True, observed=day + 'T01:00:00Z')
    assert feed._read_closed_days_from_store(tmp_path, today=today) == {}
    for other in ('2026-07-11', '2026-12-01'):  # weekend and future weekday
        for venue in ('TWSE', 'TPEx'):
            _status_observation(tmp_path, other, venue, empty=True, observed='2026-12-02T01:00:00Z')
        assert feed._read_closed_days_from_store(tmp_path, today=today) == {}


def test_status_observation_cannot_invent_missing_prices_or_use_an_unrelated_source(tmp_path):
    p = _status_observation(tmp_path, '2026-10-12', 'TWSE', non_traded=['2330'])
    captures = {}
    feed._apply_status_captures(captures, [p])
    assert captures == {}
    captures[('2026-10-12', 'TWSE')] = {'ref': 'old'}
    doc = json.loads(p.read_text()); doc['metadata']['collector']['source_id'] = 'untrusted'
    p.write_text(json.dumps(doc))
    feed._apply_status_captures(captures, [p])
    assert 'non_traded' not in captures[('2026-10-12', 'TWSE')]


def test_daily_bars_pool_market_applies_split_adjustment_refreshes_cache_and_fails_closed(tmp_path, monkeypatch):
    """Acceptance 2 & 3: pool market adjusts history anchored at newest session, keeps newest bar raw,
    invalidates cache the same day when a new action lands, and fails closed if the reader fails."""
    pytest.importorskip("pyarrow")
    import math
    from pathlib import Path
    from services.research.tests.test_governed_market_dataset import store_from_records
    from services.source_ingestion.corporate_action_reader import persist_verified_actions

    fixture = json.loads(
        (Path(__file__).resolve().parents[2] / "research" / "tests" / "fixtures"
         / "price_adjustment" / "recorded_tw_events.json").read_text(encoding="utf-8")
    )
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    store_from_records(tmp_path, fixture["bars"], seed_corporate_actions=False)

    # Missing corporate-action index fails closed (never serves raw prices as adjusted).
    with pytest.raises(feed.CandidatePoolMarketNeedsData) as missing:
        feed.build_candidate_pool_market(tmp_path, INPUTS)
    assert missing.value.dataset == "tw_corporate_action"

    # Empty index -> serves unadjusted bars and caches them.
    persist_verified_actions(tmp_path, [])
    first = feed.build_candidate_pool_market(tmp_path, INPUTS)
    assert feed.build_candidate_pool_market(tmp_path, INPUTS) is first
    raw_0050 = {b["event_time"][:10]: b for b in first["symbols"]["0050.TW"]["bars"]}
    assert raw_0050["2025-06-10"]["close"] == 188.65

    # Ingesting official actions invalidates the cache the same day and refreshes history!
    persist_verified_actions(tmp_path, fixture["actions"])
    refreshed = feed.build_candidate_pool_market(tmp_path, INPUTS)
    assert refreshed is not first
    adj_0050 = {b["event_time"][:10]: b for b in refreshed["symbols"]["0050.TW"]["bars"]}
    assert math.isclose(adj_0050["2025-06-10"]["close"], 47.16, rel_tol=1e-9)
    assert math.isclose(adj_0050["2025-06-18"]["close"], 47.57, rel_tol=1e-9)
    assert adj_0050["2025-06-10"]["traded_value"] == raw_0050["2025-06-10"]["traded_value"]
    # Newest bar at anchor equals stored raw bar.
    assert refreshed["symbols"]["0050.TW"]["bars"][-1] == first["symbols"]["0050.TW"]["bars"][-1]
    assert refreshed["price_adjustment"]["applied_actions"]
    assert any(ref.startswith("tw_corporate_action@sha256:") for ref in refreshed["source_refs"])
    _market(refreshed)


# --- SOURCE-SURVIVORSHIP-AUX-DATASETS-KEYED-20261204: keyed-only auxiliary datasets ---

def test_auxiliary_writers_keep_existing_file_layout_without_new_file_family(tmp_path, monkeypatch):
    """SOURCE-SURVIVORSHIP-AUX-DATASETS-KEYED-20261204: MarketDataStorageWriter writes the three
    auxiliary survivorship datasets keyed-only into KEYED_DATASETS with digest-bound write-time
    per-date summaries and zero new run files, preserving exact suspension/holiday reads without
    decompressing keyed part files."""
    from services.source_ingestion.connectors import SourceConnector, SourceRecord
    from services.source_ingestion.daily_bars_store import KEYED_DATASETS, KeyedDatasetStore, valid_keyed_survivorship_summary
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter

    writer = MarketDataStorageWriter(tmp_path)
    s_conn = SourceConnector(connector_id="collector-tw-trading-suspension", source_type="market",
                             provider="collector", license_scope="internal", metadata={})
    h_conn = SourceConnector(connector_id="collector-tw-trading-holidays", source_type="market",
                             provider="collector", license_scope="internal", metadata={})
    ep1 = "https://www.twse.com.tw/rwd/zh/afterTrading/TWTAWU?startDate=20260101&endDate=20261110&response=json"
    ep2 = "https://www.twse.com.tw/rwd/zh/afterTrading/TWTAWU?startDate=20260101&endDate=20261112&response=json"
    r1 = SourceRecord(
        source_id="s-1", connector_id="c", source_type="market", title="t", content_ref="r",
        metadata={"dataset": "tw_trading_suspension", "date": "2026-11-10", "normalized_row": {
            "dataset": "tw_trading_suspension", "venue": "TWSE", "api_endpoint": ep1,
            "symbol": "2314", "suspended_date": "2026-11-10", "resumed_date": "2026-11-12", "date": "2026-11-10",
        }},
    )
    r2 = SourceRecord(
        source_id="s-2", connector_id="c", source_type="market", title="t", content_ref="r",
        metadata={"dataset": "tw_trading_suspension", "date": "2026-11-10", "normalized_row": {
            "dataset": "tw_trading_suspension", "venue": "TWSE", "api_endpoint": ep2,
            "symbol": "2454", "suspended_date": "2026-11-10", "resumed_date": None, "date": "2026-11-10",
        }},
    )
    writer.write_run(result=SimpleNamespace(records=[r1], run=SimpleNamespace(ingest_run_id="run-001")), connector=s_conn)
    writer.write_run(result=SimpleNamespace(records=[r2], run=SimpleNamespace(ingest_run_id="run-002")), connector=s_conn)
    h_recs = [
        SourceRecord(source_id="h1", connector_id="c", source_type="market", title="t", content_ref="r",
                     metadata={"dataset": "tw_trading_holidays", "date": "2026-11-11", "normalized_row": {
                         "dataset": "tw_trading_holidays", "venue": "TWSE", "date": "2026-11-11", "closed": True,
                         "api_endpoint": "https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule?date=20260101"}}),
        SourceRecord(source_id="h2", connector_id="c", source_type="market", title="t", content_ref="r",
                     metadata={"dataset": "tw_trading_holidays", "date": "2026-11-11", "normalized_row": {
                         "dataset": "tw_trading_holidays", "venue": "TPEx", "date": "2026-11-11", "closed": True,
                         "api_endpoint": "https://www.tpex.org.tw/www/zh-tw/bulletin/tradingDate?date=2026"}}),
    ]
    writer.write_run(result=SimpleNamespace(records=h_recs, run=SimpleNamespace(ingest_run_id="run-h1")), connector=h_conn)

    # Keyed-only: zero new run files under normalized/ or raw/.
    assert not (tmp_path / "normalized").exists()
    assert not (tmp_path / "raw").exists()
    for ds, part in (("tw_trading_suspension", "2026-11-10"), ("tw_trading_suspension", "2026-11-12"),
                     ("tw_trading_holidays", "2026-11-11")):
        st = KeyedDatasetStore(tmp_path, KEYED_DATASETS[ds])
        assert valid_keyed_survivorship_summary(st.read_manifest(part), base_dir=st.base) is not None

    # Summary readers never open keyed part-*.jsonl.gz files.
    with monkeypatch.context() as mp:
        mp.setattr(KeyedDatasetStore, "_read_partition", lambda *a, **k: (_ for _ in ()).throw(AssertionError("read part")))
        windows, events = feed._read_suspension_windows_from_store(tmp_path)
        closed = feed._read_closed_days_from_store(tmp_path)
    assert len(windows["TWSE"]) == 2
    assert {("2314.TWSE", "2026-11-10", "2026-11-12"), ("2454.TWSE", "2026-11-10", None)} == events["TWSE"]
    assert "2026-11-11" in closed


def _write_fund_gz(root, storage_dataset, day, filename, rows):
    import gzip

    path = root / "normalized" / storage_dataset / f"date={day}" / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps({"source_id": row.get("_source_id", "filing"), "metadata": {"normalized_row": {
                k: v for k, v in row.items() if k != "_source_id"
            }}}) + "\n")
    return path


def test_fundamentals_reader_preserves_distinct_available_time_revisions_and_dedups_same_available_time(tmp_path):
    rev = "provider_latest_revision_not_first_release"
    # Partition 1: initial release (10.0) plus earlier-ingest duplicate with UTC-equivalent TZ offset and symbol alias (99.0).
    _write_fund_gz(tmp_path, "tw_monthly_revenue", "2026-05-10", "run-1.jsonl.gz", [
        {
            "dataset": "tw_monthly_revenue",
            "symbol_canonical": "2330.TW",
            "event_time": "2026-04-30",
            "available_time": "2026-05-10T18:00:00+08:00",
            "ingest_time": "2026-05-10T10:30:00Z",
            "yoy": 99.0,
            "value_revision": rev,
        },
        {
            "dataset": "tw_monthly_revenue",
            "symbol_canonical": "2330.TWSE",
            "event_time": "2026-04-30",
            "available_time": "2026-05-10T10:00:00Z",
            "ingest_time": "2026-05-10T11:00:00Z",
            "yoy": 10.0,
            "value_revision": rev,
        },
    ])
    # Partition 2: later restatement (25.0) at a distinct available_time.
    _write_fund_gz(tmp_path, "tw_monthly_revenue", "2026-06-15", "run-1.jsonl.gz", [
        {
            "dataset": "tw_monthly_revenue",
            "symbol_canonical": "2330.TWSE",
            "event_time": "2026-04-30",
            "available_time": "2026-06-15T10:00:00Z",
            "ingest_time": "2026-06-15T11:00:00Z",
            "yoy": 25.0,
            "value_revision": rev,
        },
    ])

    paths = feed._partitions(tmp_path, "tw_monthly_revenue")
    assert len(paths) == 2
    observed = feed._read_observations(paths, "tw_monthly_revenue")
    assert observed == feed._read_observations(paths[::-1], "tw_monthly_revenue")
    assert [(o["available_time"], o["value"]) for o in observed["yoy\x002330.TWSE"]] == [
        ("2026-05-10T10:00:00Z", 10.0),
        ("2026-06-15T10:00:00Z", 25.0),
    ]

    # A later ingest at the exact same available_time replaces only that instant without dropping the 06-15 revision.
    _write_fund_gz(tmp_path, "tw_monthly_revenue", "2026-05-11", "run-2.jsonl.gz", [
        {
            "dataset": "tw_monthly_revenue",
            "symbol_canonical": "2330.TWSE",
            "event_time": "2026-04-30",
            "available_time": "2026-05-10T10:00:00Z",
            "ingest_time": "2026-05-11T09:00:00Z",
            "yoy": 12.0,
            "value_revision": rev,
        },
    ])
    paths_updated = feed._partitions(tmp_path, "tw_monthly_revenue")
    observed_updated = feed._read_observations(paths_updated, "tw_monthly_revenue")
    assert observed_updated == feed._read_observations(paths_updated[::-1], "tw_monthly_revenue")
    assert [(o["available_time"], o["value"]) for o in observed_updated["yoy\x002330.TWSE"]] == [
        ("2026-05-10T10:00:00Z", 12.0),
        ("2026-06-15T10:00:00Z", 25.0),
    ]

    # build_candidate_pool_market forwards both revisions in chronological order.
    _write(tmp_path, [_row("2330.TW", "2026-06-01", 100), _row("2330.TW", "2026-06-16", 101)])
    market = feed.build_candidate_pool_market(
        tmp_path,
        [
            {"name": "price", "dataset": "tw_price_daily", "field": "close"},
            {"name": "rev_yoy", "dataset": "tw_monthly_revenue", "field": "yoy"},
        ],
    )
    assert [(o["available_time"], o["value"]) for o in market["symbols"]["2330.TW"]["features"]["rev_yoy"]] == [
        ("2026-05-10T10:00:00Z", 12.0),
        ("2026-06-15T10:00:00Z", 25.0),
    ]

    # Quarterly statements: distinct available_time revisions kept; exact-ingest tie keeps first sorted path.
    _write_fund_gz(tmp_path, "tw_financial_statement", "2026-05-16", "a.jsonl.gz", [
        {
            "_source_id": "first-path",
            "dataset": "tw_financial_statement",
            "symbol_canonical": "2330.TWSE",
            "event_time": "2026-03-31",
            "available_time": "2026-05-16T10:00:00Z",
            "ingest_time": "2026-05-16T11:00:00Z",
            "eps": 2.0,
            "value_revision": rev,
        },
    ])
    _write_fund_gz(tmp_path, "tw_financial_statement", "2026-05-16", "b.jsonl.gz", [
        {
            "_source_id": "second-path",
            "dataset": "tw_financial_statement",
            "symbol_canonical": "2330.TWSE",
            "event_time": "2026-03-31",
            "available_time": "2026-05-16T18:00:00+08:00",
            "ingest_time": "2026-05-16T11:00:00Z",
            "eps": 9.0,
            "value_revision": rev,
        },
    ])
    _write_fund_gz(tmp_path, "tw_financial_statement", "2026-06-20", "run-1.jsonl.gz", [
        {
            "_source_id": "restated",
            "dataset": "tw_financial_statement",
            "symbol_canonical": "2330.TWSE",
            "event_time": "2026-03-31",
            "available_time": "2026-06-20T10:00:00Z",
            "ingest_time": "2026-06-20T11:00:00Z",
            "eps": 3.5,
            "value_revision": rev,
        },
    ])
    qpaths = feed._partitions(tmp_path, "tw_quarterly_statements")
    qobs = feed._read_observations(qpaths, "tw_quarterly_statements")
    assert qobs == feed._read_observations(qpaths[::-1], "tw_quarterly_statements")
    assert [(o["available_time"], o["value"], o["source_id"]) for o in qobs["eps\x002330.TWSE"]] == [
        ("2026-05-16T10:00:00Z", 2.0, "first-path"),
        ("2026-06-20T10:00:00Z", 3.5, "restated"),
    ]


FLOW_VALUES = {"foreign_net_shares": 6500000, "investment_trust_net_shares": 900000, "dealer_net_shares": -450000}


def _write_flow(root, name, nrow, *, day="2026-11-10", **meta):
    path = root / "normalized" / "tw_institutional_flow" / f"date={day}" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"source_id": name, "dataset": "tw_institutional_flow", "metadata": {
        "dataset": "tw_institutional_flow", **meta, "normalized_row": nrow}}) + "\n", encoding="utf-8")


def _collector_t86(day="2026-11-10"):
    """The collector's stored T86 row: the available_time is in the metadata, never in normalized_row."""
    return {"dataset": "tw_institutional_flow", "exchange": "TWSE", "source_dataset": "T86", "symbol": "2330",
            "security_name": "台積電", "trade_date": day, **FLOW_VALUES, "total_institutional_net_shares": 6950000}


def _flow_at(root, clock, day="2026-11-10"):
    """Values the governed reader serves at ``clock`` Taipei from the stored rows, read by the feed."""
    from services.source_ingestion.feature_catalogue import read_feature_series

    observed = feed._read_observations(feed._partitions(root, "tw_institutional_flow"), "tw_institutional_flows")
    assert {feed._canonical(key.partition("\x00")[2]) for key in observed} == {"2330.TW"}
    return {name: [o["value"] for o in read_feature_series(
        observed[f"{name}_net_shares\x002330.TWSE"], "tw_institutional_flows", f"{name}_net_shares",
        decision_time=f"{day}T{clock}+08:00")] for name in ("foreign", "trust", "dealer")}


NOTHING = {"foreign": [], "trust": [], "dealer": []}
PUBLISHED = {"foreign": [6500000.0], "trust": [900000.0], "dealer": [-450000.0]}


@pytest.mark.parametrize("stored", ["2026-11-10T12:00:00Z", "2026-11-10T20:00:00+08:00", None, "2026-11-10"])
def test_collector_t86_is_hidden_until_its_stored_2000_publication(tmp_path, stored):
    _write_flow(tmp_path, "run-1.jsonl", _collector_t86(), ingest_time="2026-11-11T12:00:00Z",
                event_time="2026-11-10T08:30:00Z", **({"available_time": stored} if stored else {}))
    for clock in ("18:00:00", "19:59:00", "19:59:59"):
        assert _flow_at(tmp_path, clock) == NOTHING
    assert _flow_at(tmp_path, "20:00:00") == PUBLISHED


def test_collector_t86_capture_time_is_kept_and_a_corrected_version_is_read_beside_it(tmp_path):
    old = {"available_time": "2026-12-01T12:00:00Z", "ingest_time": "2026-12-01T12:05:00Z",
           "event_time": "2026-11-10T08:30:00Z"}
    _write_flow(tmp_path, "run-1.jsonl", _collector_t86(), **old)
    assert _flow_at(tmp_path, "20:00:00") == NOTHING  # stored as fetched weeks later: not back-dated to the default
    assert _flow_at(tmp_path, "20:00:00", day="2026-12-01") == PUBLISHED
    _write_flow(tmp_path, "available-time-v2.x.jsonl", _collector_t86(),
                **{**old, "available_time": "2026-11-10T12:00:00Z"})
    assert _flow_at(tmp_path, "19:59:59") == NOTHING
    assert _flow_at(tmp_path, "20:00:00") == PUBLISHED
    assert _flow_at(tmp_path, "20:00:00", day="2026-12-01") == PUBLISHED  # one value per day, not one per version


def test_official_institutional_row_without_a_stored_clock_keeps_its_1800_boundary(tmp_path):
    _write_flow(tmp_path, "run-1.jsonl", {
        "dataset": "tw_institutional_flow", "date": "2026-11-10", "symbol": "2330", "symbol_canonical": "2330.TWSE",
        "venue": "TWSE", "foreign_net": 6500000, "investment_trust_net": 900000, "dealer_net": -450000,
        "available_time": "2026-11-10"}, available_time="2026-11-10T07:00:00Z", ingest_time="2026-11-10T07:00:00Z")
    assert _flow_at(tmp_path, "17:59:59") == NOTHING
    assert _flow_at(tmp_path, "18:00:00") == PUBLISHED


# --- SOURCE-INDEX-T86-AVAILABLE-TIME-VERSION-20261222-DEV-3: per-symbol institutional flows in the market -------

FOREIGN = [{"name": "foreign", "dataset": "tw_institutional_flows", "field": "foreign_net_shares"}]
TPEX_FOREIGN = [{**FOREIGN[0], "name": "otc", "dataset": "tpex_institutional_flows"}]


def _flow(root, day, value, *, symbol="2330", exchange="TWSE", run="run-1", available=None, ingest=None, part=None, **row):
    """Append one collector row; ``part`` is a partition other than the trade date."""
    nrow = {**_collector_t86(day), "symbol": symbol, "exchange": exchange, "foreign_net_shares": value, **row}
    available = available or f"{day}T12:00:00Z"
    path = root / "normalized" / "tw_institutional_flow" / f"date={part or day}" / f"{run}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"metadata": {"symbol": symbol, "available_time": available,
                                              "ingest_time": ingest or available, "normalized_row": nrow}}) + "\n")
    return path


def _unreadable(root, day, dataset="tw_institutional_flow"):
    """A file that raises as soon as anything reads it."""
    path = root / "normalized" / dataset / f"date={day}" / "unreadable.jsonl.gz"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"not gzip")
    return path


def _served(root, symbol="2330.TW", inputs=FOREIGN, symbols=None, **kw):
    market = feed.build_candidate_pool_market(root, inputs, symbols=symbols or [symbol], **kw)
    return [(r["event_time"], r["available_time"], r["value"])
            for r in market["symbols"][symbol]["features"][inputs[0]["name"]]]


def test_real_collector_rows_reach_the_market_from_2000_and_the_two_markets_do_not_mix(tmp_path):
    """The recorded T86 row through the real adapter and writer, with TPEx rows of the same code beside it."""
    from services.registry.factor_rule import _latest_visible_versions
    from services.source_ingestion.connectors.collector_bundle import CollectorBundleAdapter
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter
    from services.source_ingestion.tests import test_collector_bundle_connector as fixtures

    day, source = "2026-11-11", "collector-tw-twse-t86"  # the fixture's fetch time is 20:00 Taipei of this day
    files, entry = fixtures._intake_bundle(source, 3, "tw_institutional_flow", "TWSE", day)
    adapter = CollectorBundleAdapter(
        connector_id=source, source_id=source, source_type="market", dataset="tw_institutional_flow",
        attribution_required=True, raw_root=str(tmp_path / "raw"), transport=fixtures.FakeTransport(
            {**files, "bundles/index.json": json.dumps({"bundles": [entry]}).encode()}))
    MarketDataStorageWriter(tmp_path).write_run(connector=adapter.connector(), result=SimpleNamespace(
        records=list(adapter.pull().records), run=SimpleNamespace(ingest_run_id="run-real")))
    assert [p.parent.name for p in feed._partitions(tmp_path, "tw_institutional_flows")] == [f"date={day}"]
    _flow(tmp_path, day, 7, symbol="10000", exchange="TPEX", run="run-tpex")
    _write(tmp_path, [_row(s, day, 10) for s in ("10000.TW", "10001.TW", "10000.TWO")])

    inputs = INPUTS + FOREIGN + TPEX_FOREIGN
    market = feed.build_candidate_pool_market(tmp_path, inputs, symbols=["10000.TWSE", "10000.TWO"])
    _market(market)  # the registry's validator accepts it
    assert market["source_refs"][1:] == ["normalized/tw_institutional_flow"]
    row = {"event_time": day, "available_time": f"{day}T12:00:00Z"}
    assert market["symbols"]["10000.TW"]["features"] == {"foreign": [{**row, "value": 6500000.0}]}
    assert market["symbols"]["10000.TWO"]["features"] == {"foreign": [{**row, "value": 7.0}],
                                                          "otc": [{**row, "value": 7.0}]}
    assert "features" not in market["symbols"]["10001.TW"]  # not requested; its bars are still there
    series = market["symbols"]["10000.TW"]["features"]["foreign"]
    for clock, visible in (("19:59:59", 0), ("20:00:00", 1)):
        assert len(_latest_visible_versions(
            series, availability_lag_days=0, decision_time=f"{day}T{clock}+08:00")) == visible
    # The TPEx dataset has nothing for a TWSE symbol.
    with pytest.raises(feed.CandidatePoolMarketNeedsData) as err:
        feed.build_candidate_pool_market(tmp_path, TPEX_FOREIGN, symbols=["10000.TW"])
    assert err.value.dataset == "tpex_institutional_flows"


@pytest.mark.parametrize("dataset", ["tw_institutional_flows", "tpex_institutional_flows"])
def test_flows_without_symbols_are_needs_data_before_a_flow_file_is_read(tmp_path, dataset):
    _write(tmp_path, [_row("2330.TW", "2026-11-10", 10)])
    _unreadable(tmp_path, "2026-11-10")
    inputs = [{**FOREIGN[0], "dataset": dataset}]
    for symbols in (None, []):
        with pytest.raises(feed.CandidatePoolMarketNeedsData, match="symbols") as err:
            feed.build_candidate_pool_market(tmp_path, inputs, symbols=symbols)
        assert err.value.dataset == dataset
    with pytest.raises(OSError):  # the file really is unreadable
        feed.build_candidate_pool_market(tmp_path, inputs, symbols=["2330.TW"])


def test_endpoint_symbols_contract(tmp_path):
    app = FastAPI()
    app.include_router(create_ingest_operations_router(SimpleNamespace(MARKET_DATA_STORAGE_ROOT=tmp_path)))
    client = TestClient(app)
    _write(tmp_path, [_row(f"{1101 + i}.TW", "2026-11-10", 10) for i in range(61)])
    for i in range(61):
        _flow(tmp_path, "2026-11-10", i, symbol=str(1101 + i))

    def post(inputs=FOREIGN, **body):
        return client.post("/api/source-ingest/candidate-pool-market", json={"inputs": inputs, **body})

    missing = post()
    assert missing.status_code == 404 and missing.json()["detail"]["code"] == "needs_data"
    assert missing.json()["detail"]["dataset"] == "tw_institutional_flows"
    sixty = [f"{1101 + i}.TW" for i in range(60)]
    # 61 distinct are refused; 60 written in several spellings and repeated are 60.
    for bad in (sixty + ["1161.TW"], ["2330"], ["2330.HK"], [2330], [None], "2330.TW", {"2330.TW": 1}):
        refused = post(symbols=bad)
        assert refused.status_code == 422 and refused.json()["detail"]["code"] == "invalid_symbols", bad
    ok = post(symbols=sixty + ["1101.TWSE", " 1102.tw ", "1103.TW"])
    assert ok.status_code == 200
    symbols = ok.json()["symbols"]
    assert len(symbols) == 61 and {s for s, p in symbols.items() if "features" in p} == set(sixty)
    # Without a flow dataset symbols are not needed and change nothing.
    assert post(INPUTS).json() == post(INPUTS, symbols=["1101.TW"]).json()
    assert not any("features" in p for p in post(INPUTS).json()["symbols"].values())


def test_only_the_newest_504_sessions_are_opened(tmp_path):
    from datetime import date, timedelta

    days = [(date(2024, 1, 1) + timedelta(days=i)).isoformat() for i in range(506)]
    sessions, later = days[:505], days[505]
    _write(tmp_path, [_row("2330.TW", d, 10) for d in sessions])
    for i, day in enumerate(sessions[1:]):
        _flow(tmp_path, day, i)
    _unreadable(tmp_path, sessions[0])  # session 505 from the end
    _unreadable(tmp_path, later)  # after the calendar this market covers
    served = _served(tmp_path)
    assert [d for d, _, _ in served] == sessions[1:] and len(served) == 504
    _unreadable(tmp_path, sessions[1])  # the oldest session of the window is opened
    with pytest.raises(OSError):
        _served(tmp_path)


def test_a_partition_that_is_not_the_trade_date_is_read_by_its_rows(tmp_path):
    """The writer falls back to the event or available date when a record states no trade date in its metadata."""
    from services.source_ingestion.connectors import SourceConnector, SourceRecord
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter

    _write(tmp_path, [_row("2330.TW", d, 10) for d in ("2026-11-05", "2026-11-06", "2026-11-10")])
    connector = SourceConnector(connector_id="c", source_type="market", provider="c", license_scope="internal", metadata={})
    captured = "2026-11-08T12:00:00Z"  # a Sunday between two sessions
    MarketDataStorageWriter(tmp_path).write_run(connector=connector, result=SimpleNamespace(
        run=SimpleNamespace(ingest_run_id="run-old"), records=[SourceRecord(
            source_id=f"old-{day}", connector_id="c", source_type="market", title="t", content_ref="r",
            metadata={"dataset": "tw_institutional_flow", "event_time": captured, "available_time": captured,
                      "ingest_time": captured, "normalized_row": _collector_t86(day)})
            for day in ("2026-11-04", "2026-11-06")]))
    assert [p.parent.name for p in feed._partitions(tmp_path, "tw_institutional_flows")] == ["date=2026-11-08"]
    # The row's own trade date decides: 11-06 is served, 11-04 is outside the window.
    assert _served(tmp_path) == [("2026-11-06", captured, 6500000.0)]
    # A capture after the last session is needed only by a market whose calendar covers it.
    _flow(tmp_path, "2026-11-10", 5, part="2026-11-11", available="2026-11-11T12:00:00Z")
    assert [d for d, _, _ in _served(tmp_path)] == ["2026-11-06"]
    assert [d for d, _, _ in _served(tmp_path, decision_day="2026-11-11")] == ["2026-11-06", "2026-11-10"]


def test_other_symbols_are_skipped_before_parsing_and_no_spelling_is_lost(tmp_path):
    day = "2026-11-10"
    _write(tmp_path, [_row(s, day, 10) for s in ("2330.TW", "00631L.TW")])
    path = _flow(tmp_path, day, 1)
    with path.open("a", encoding="utf-8") as handle:
        handle.write('{"metadata": {"symbol": "12330", "normalized_row": {"symbol": "12330", not json\n')
    _flow(tmp_path, day, 2, symbol="00631l")
    assert _served(tmp_path) == [(day, f"{day}T12:00:00Z", 1.0)]
    assert _served(tmp_path, "00631L.TW") == [(day, f"{day}T12:00:00Z", 2.0)]

    base = json.loads(path.read_text(encoding="utf-8").splitlines()[0])["metadata"]
    row = {k: v for k, v in base["normalized_row"].items() if k != "symbol"}
    spellings = [
        json.dumps({"metadata": {**base, "symbol": s, "normalized_row": {**row, **n}}}, separators=sep)
        for s, n in (("2330", {"symbol": "2330"}), ("2330.TW", {"symbol_canonical": "2330.TW"}), (2330, {"symbol": 2330}),
                     (" 2330 ", {"symbol": " 2330 "}), (None, {"symbol": "2330", "symbol_canonical": "2330.twse"}))
        for sep in ((",", ":"), (" , ", " : "))]
    spellings.append(spellings[0].replace('"2330"', '"\\u0032330"'))
    for text in spellings:
        path.write_text(text + "\n", encoding="utf-8")
        feed._FLOW_CACHE.clear()
        assert _served(tmp_path) == [(day, f"{day}T12:00:00Z", 1.0)], text


def test_equal_copies_merge_to_the_earliest_time_and_revisions_keep_their_order(tmp_path):
    day = "2026-11-10"
    _write(tmp_path, [_row("2330.TW", day, 10)])
    _flow(tmp_path, day, 1, run="run-1", available="2026-12-01T12:00:00Z")  # the old copy: its fetch time
    _flow(tmp_path, day, 1, run="available-time-v2.x", available=f"{day}T12:00:00Z", ingest="2026-12-01T12:00:00Z")
    assert _served(tmp_path) == [(day, f"{day}T12:00:00Z", 1.0)]
    _flow(tmp_path, day, 2, run="run-0", available="2026-12-02T12:00:00Z")
    _flow(tmp_path, day, 2, run="run-3", available="2026-12-03T12:00:00Z")
    _flow(tmp_path, day, 1, run="run-2", available="2026-12-04T12:00:00Z")  # changed back
    assert _served(tmp_path) == [(day, f"{day}T12:00:00Z", 1.0), (day, "2026-12-02T12:00:00Z", 2.0),
                                 (day, "2026-12-04T12:00:00Z", 1.0)]


def test_no_flow_value_is_visible_before_2000_or_before_its_stored_time(tmp_path):
    days = ["2026-11-09", "2026-11-10", "2026-11-11"]
    _write(tmp_path, [_row("2330.TW", d, 10) for d in days])
    official = {"dataset": "tw_institutional_flow", "symbol": "2330", "symbol_canonical": "2330.TWSE", "venue": "TWSE",
                "foreign_net": 1}
    # 18:00 is what the official adapter stores for a T86 row whose source gave no time.
    _write_flow(tmp_path, "a.jsonl", {**official, "date": days[0], "available_time": f"{days[0]}T10:00:00Z"},
                day=days[0], ingest_time=f"{days[0]}T10:00:00Z")
    _write_flow(tmp_path, "a.jsonl", {**official, "date": days[1], "available_time": f"{days[1]}T12:00:00.500000Z"},
                day=days[1], ingest_time=f"{days[1]}T12:00:01Z")
    # Two versions seen before 20:00: both become visible at 20:00 and the later one is the current value.
    _flow(tmp_path, days[2], 9, run="run-1", available=f"{days[2]}T10:30:00Z")
    _flow(tmp_path, days[2], 3, run="run-0", available=f"{days[2]}T11:00:00Z")
    assert _served(tmp_path) == [
        (days[0], f"{days[0]}T12:00:00Z", 1.0), (days[1], f"{days[1]}T12:00:00.500000Z", 1.0),
        (days[2], f"{days[2]}T12:00:00Z", 9.0), (days[2], f"{days[2]}T12:00:00Z", 3.0)]


def test_flow_cache_is_per_symbols_follows_new_files_and_stays_bounded(tmp_path, monkeypatch):
    days = ["2026-11-09", "2026-11-10"]
    names = ["2330", "2317", "2454"]
    _write(tmp_path, [_row(f"{s}.TW", d, 10) for s in names for d in days])
    for i, symbol in enumerate(names):
        for day in days:
            _flow(tmp_path, day, i, symbol=symbol)
    reads = []
    real = feed._read_flow_series
    monkeypatch.setattr(feed, "_read_flow_series", lambda *a: reads.append(a[2]) or real(*a))
    assert [_served(tmp_path, f"{s}.TW")[0][2] for s in names] == [0.0, 1.0, 2.0] and len(reads) == 3
    both = feed.build_candidate_pool_market(tmp_path, FOREIGN, symbols=["2317.TW", "2330.TWSE", "2330.TW"])
    assert {s for s, p in both["symbols"].items() if "features" in p} == {"2330.TW", "2317.TW"}
    # The same set in another order and spelling is a hit; the bars are the one cached copy.
    again = feed.build_candidate_pool_market(tmp_path, FOREIGN, symbols=["2330.tw", "2317.TWSE"])
    assert again == both and len(reads) == 4
    assert again["symbols"]["2454.TW"] is both["symbols"]["2454.TW"]
    assert "features" not in feed.build_candidate_pool_market(tmp_path, [])["symbols"]["2330.TW"]
    _flow(tmp_path, days[1], 50, run="run-2", available="2026-11-20T12:00:00Z")
    assert _served(tmp_path)[-1][2] == 50.0

    # The bound counts stored values: old entries leave first, and a result above it is served but not kept.
    feed._FLOW_CACHE.clear()
    monkeypatch.setattr(feed, "_FLOW_CACHE_MAX_VALUES", 5)
    for symbol in ("2317.TW", "2454.TW", "2330.TW"):  # 2, 2 and 3 values
        _served(tmp_path, symbol)
    assert [key[3] for key in feed._FLOW_CACHE] == [("2454.TW",), ("2330.TW",)]
    assert len(_served(tmp_path, symbols=[f"{s}.TW" for s in names])) == 3
    assert [key[3] for key in feed._FLOW_CACHE] == [("2454.TW",), ("2330.TW",)]


# T86 daily read index. The same adapter/writer path as the historical backfill,
# including the collector's nested metadata, content hashes and ingest clocks.
_FLOW_FIELDS = tuple(("tw_institutional_flows", f"{name}_net_shares") for name in ("foreign", "trust", "dealer"))


def _t86_run(root, monkeypatch, day, count, *, run="run-00", corrected=False):
    from services.source_ingestion.connectors import collector_bundle as cb
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter
    from services.source_ingestion.tests import test_collector_bundle_connector as fixtures

    source, dataset = "collector-tw-twse-t86", "tw_institutional_flow"
    bundle, entry = fixtures._intake_bundle(source, count, dataset, "TWSE", day)
    # The recorded fixture was captured on Nov 11. Later trade dates need a later fetch.
    if day > entry["date"]:
        captured = entry["date"]
        entry = {**entry, "date": day, "finished_at": f"{day}T12:00:00Z"}
        bundle = {k.replace(captured, day): v.replace(captured.encode(), day.encode()) for k, v in bundle.items()}
    adapter = cb.CollectorBundleAdapter(
        connector_id=source, source_id=source, source_type="market", dataset=dataset,
        max_records=2000, read_budget_seconds=None, attribution_required=True, raw_root=str(root / "raw"),
        transport=fixtures.FakeTransport({**bundle, "bundles/index.json": json.dumps({"bundles": [entry]}).encode()}))
    with monkeypatch.context() as patch:
        if not corrected:
            patch.setattr(cb, "publication_available_time", lambda *args: None)
        records = list(adapter.pull().records)
    assert len(records) == count
    MarketDataStorageWriter(root).write_run(connector=adapter.connector(), result=SimpleNamespace(
        records=records, run=SimpleNamespace(ingest_run_id=run)))
    return root / "normalized" / dataset / f"date={day}" / f"{run}.jsonl"


def _all_run_reference(paths, fields, symbols, sessions):
    """Pre-index algorithm: full JSONL scan, catalogue conversion and stable global revision sort."""
    from services.source_ingestion.feature_catalogue import default_available_time, observations_from_row, parse_time

    versions = {}
    for path in sorted(paths):
        for record in feed._iter_normalized_rows(path):
            meta = record["metadata"]
            for dataset in {dataset for dataset, _ in fields}:
                row = feed._with_stored_available_time(dataset, meta["normalized_row"], meta)
                for obs in observations_from_row(dataset, row, ingest_time=meta.get("ingest_time") or meta["available_time"]):
                    field = (dataset, obs["field"])
                    day, symbol = obs["event_time"], feed._canonical(obs["entity"])
                    if day not in sessions or symbol not in symbols or field not in fields:
                        continue
                    stored = parse_time(obs["available_time"])
                    stored = max(stored, feed._parse_stored_available_time(row.get("available_time")) or stored)
                    available = max(stored, parse_time(default_available_time(day, 0, hour=20)))
                    versions.setdefault((field, symbol, day), []).append(
                        (available, stored, obs["ingest_time"], obs["value"]))
    expected = {field: {} for field in fields}
    for field, symbol, day in sorted(versions):
        previous = None
        for available, _, _, value in sorted(versions[field, symbol, day], key=lambda v: v[:3]):
            if value != previous:
                expected[field].setdefault(symbol, []).append({
                    "event_time": day, "available_time": available.isoformat().replace("+00:00", "Z"), "value": value})
                previous = value
    return expected


def _track_flow_opens(monkeypatch):
    import builtins
    from pathlib import Path

    opened = []
    real_open = builtins.open

    def track(path, *args, **kwargs):
        if isinstance(path, (str, Path)) and ".jsonl" in Path(path).name:
            opened.append(Path(path))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", track)
    return opened


@pytest.mark.parametrize("count,day", [(13, "2026-12-17"), (35, "2026-12-18")])
def test_t86_full_window_reopens_one_verified_copy_and_invalidates_same_size_edit(tmp_path, monkeypatch, count, day):
    import os
    from datetime import date, timedelta

    first = _t86_run(tmp_path, monkeypatch, day, 120)
    payload = first.read_bytes()
    for n in range(1, count):
        # Ingest metadata varies between pulls of the same values.
        (first.parent / f"run-{n:02}.jsonl").write_bytes(payload.replace(
            b'"trace_id":""', f'"trace_id":"pull-{n:02}"'.encode()))
    paths = sorted(first.parent.glob("*.jsonl"))
    symbols = tuple(f"{10000 + i * 2}.TW" for i in range(60))
    start = date.fromisoformat(day)
    sessions = sorted((start - timedelta(days=i)).isoformat() for i in range(504))
    expected = _all_run_reference(paths, _FLOW_FIELDS, symbols, sessions)
    opened = _track_flow_opens(monkeypatch)
    # No signature proof yet. A rolling window must reuse the verified day even on a result-cache miss.
    assert feed._read_flow_series(paths, _FLOW_FIELDS, symbols, sessions[1:]) == expected
    assert opened == paths
    opened.clear()
    assert feed._flow_series(tmp_path, _FLOW_FIELDS, symbols, paths, sessions, day) == expected
    assert opened == [first]
    edited = paths[-2]
    stat = edited.stat()
    edited.write_bytes(edited.read_bytes().replace(b'"foreign_net_shares":6500000', b'"foreign_net_shares":6600000'))
    os.utime(edited, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert edited.stat().st_size == stat.st_size
    expected = _all_run_reference(paths, _FLOW_FIELDS, symbols, sessions)
    opened.clear()
    assert feed._flow_series(tmp_path, _FLOW_FIELDS, symbols, paths, sessions, day) == expected
    assert opened == paths
    assert [o["value"] for o in expected[_FLOW_FIELDS[0]]["10000.TW"]] == [6500000, 6600000, 6500000]


def test_t86_replays_corrected_time_partial_revision_and_change_back(tmp_path, monkeypatch):
    from scripts import publish_index_t86_available_time_version as correction

    day = "2024-11-11"
    original = _t86_run(tmp_path, monkeypatch, day, 3)
    rows = list(feed._iter_normalized_rows(original))
    name, data, _ = correction._encode([
        correction.corrected_row(correction._Copy("tw_institutional_flow", day, "collector-tw-twse-t86",
                                                 row, original.relative_to(tmp_path).as_posix(), True))
        for row in rows])
    fixed = original.with_name(name)
    fixed.write_bytes(data)
    for n, value in enumerate([6600000, 6600000, 6500000], 1):
        row = rows[0]
        row["metadata"]["normalized_row"]["foreign_net_shares"] = value
        row["metadata"]["available_time"] = f"2026-11-{11+n}T12:00:00.123456Z"
        original.with_name(f"run-{n:02}.jsonl").write_text(json.dumps(row) + "\n")
    paths = sorted(original.parent.glob("*.jsonl*"))
    symbols = ("10000.TW", "10001.TW", "10002.TW")
    expected = _all_run_reference(paths, _FLOW_FIELDS, symbols, [day])
    assert [v["value"] for v in expected[_FLOW_FIELDS[0]]["10000.TW"]] == [6500000, 6600000, 6500000]
    assert expected[_FLOW_FIELDS[0]]["10000.TW"][0]["available_time"] == f"{day}T12:00:00Z"
    assert feed._read_flow_series(paths, _FLOW_FIELDS, symbols, [day]) == expected
    opened = _track_flow_opens(monkeypatch)
    assert feed._read_flow_series(paths, _FLOW_FIELDS, symbols, [day]) == expected
    assert opened == [fixed, original.with_name("run-01.jsonl"), original.with_name("run-03.jsonl")]


def test_t86_incomplete_keyed_market_and_absent_partition_stay_on_runs(tmp_path, monkeypatch):
    from datetime import datetime
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter
    from services.source_ingestion.persona_source_reconciler import chip_profile_provider

    first, day = "2024-11-11", "2026-11-19"
    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", "run_files")
    _t86_run(tmp_path, monkeypatch, first, 2)
    adapter = chip_profile_provider("tw-official-tpex-institutional-flow")
    records = adapter.records_from_payload(
        "tw_institutional_flow", "TPEx",
        [{"Date": "1151119", "SecuritiesCompanyCode": "3000", "CompanyName": "OTC",
          "ForeignInvestorsIncludeMainlandAreaInvestors-Difference": "215000", "Dealers-Difference": "-41000"}],
        fetch_time=datetime.fromisoformat("2026-11-19T22:00:00+08:00"), trace_id="official")
    MarketDataStorageWriter(tmp_path).write_run(connector=adapter.connector(), result=SimpleNamespace(
        records=records, run=SimpleNamespace(ingest_run_id="run-otc")))
    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", "dual")
    _t86_run(tmp_path, monkeypatch, day, 2)
    monkeypatch.setenv("PANTHEON_KEYED_DATASET_READER", "keyed")
    assert [p.name for p in feed._aux_keyed_manifest_paths(tmp_path, "tw_institutional_flow")] == [f"date={day}.json"]
    _write(tmp_path, [_row(s, d, 10) for s in ("10000.TW", "3000.TWO") for d in (first, day)])
    market = feed.build_candidate_pool_market(tmp_path, INPUTS + FOREIGN + TPEX_FOREIGN, symbols=["10000.TW", "3000.TWO"])
    assert [r["event_time"] for r in market["symbols"]["10000.TW"]["features"]["foreign"]] == [first, day]
    assert market["symbols"]["3000.TWO"]["features"]["otc"][0]["value"] == 215000


def test_t86_late_partition_can_interleave_previously_equal_copies(tmp_path, monkeypatch):
    day, later = "2024-11-11", "2024-11-12"
    first = _t86_run(tmp_path, monkeypatch, day, 1)
    last = first.with_name("run-02.jsonl")
    last.write_bytes(first.read_bytes().replace(b"2026-11-11T12:", b"2026-11-13T12:"))
    symbols = ("10000.TW",)
    # Both copies are equal until a late file puts a different value between them.
    assert feed._read_flow_series([first, last], _FLOW_FIELDS, symbols, [day]) == _all_run_reference(
        [first, last], _FLOW_FIELDS, symbols, [day])
    late = first.parent.parent / f"date={later}" / "run-01.jsonl"
    late.parent.mkdir()
    late.write_bytes(first.read_bytes().replace(b"2026-11-11T12:", b"2026-11-12T12:").replace(
        b'"foreign_net_shares":6500000', b'"foreign_net_shares":6700000'))
    paths = [first, late, last]
    expected = _all_run_reference(paths, _FLOW_FIELDS, symbols, [day, later])
    assert [o["value"] for o in expected[_FLOW_FIELDS[0]]["10000.TW"]] == [6500000, 6700000, 6500000]
    assert feed._read_flow_series(paths, _FLOW_FIELDS, symbols, [day, later]) == expected


def test_t86_rechecks_skipped_copy_if_it_changes_during_indexed_seek(tmp_path, monkeypatch):
    day = "2024-11-11"
    first = _t86_run(tmp_path, monkeypatch, day, 2)
    other = first.with_name("run-01.jsonl")
    other.write_bytes(first.read_bytes())
    paths, symbols = [first, other], ("10000.TW",)
    feed._read_flow_series(paths, _FLOW_FIELDS, symbols, [day])
    scan = feed._iter_flow_rows
    reads = []

    def replace_after_selection(path, codes, offsets=None):
        reads.append(path)
        if offsets is not None:
            other.write_bytes(other.read_bytes().replace(b'"foreign_net_shares":6500000', b'"foreign_net_shares":6800000'))
        yield from scan(path, codes, offsets)

    monkeypatch.setattr(feed, "_iter_flow_rows", replace_after_selection)
    result = feed._read_flow_series(paths, _FLOW_FIELDS, symbols, [day])
    assert reads == [first, first, other]
    assert result == _all_run_reference(paths, _FLOW_FIELDS, symbols, [day])


def test_t86_full_index_rescans_only_latest_day_after_each_new_copy(tmp_path, monkeypatch):
    days = ("2024-11-11", "2024-11-12", "2024-11-13", "2024-11-14", "2024-11-15")
    monkeypatch.setattr(feed, "MAX_BARS_PER_SYMBOL", len(days))
    monkeypatch.setattr(feed, "_FLOW_INDEX", {})
    symbols = tuple(f"{10000 + i}.TW" for i in range(60))
    first = [_t86_run(tmp_path, monkeypatch, day, len(symbols)) for day in days]
    paths = []
    for path in first:
        duplicate = path.with_name("run-01.jsonl")
        duplicate.write_bytes(path.read_bytes())
        paths.extend([path, duplicate])
    opened = _track_flow_opens(monkeypatch)
    feed._read_flow_series(paths, _FLOW_FIELDS, symbols, days)
    assert opened == paths
    assert len(feed._FLOW_INDEX) == len(days)

    for number, value in [(2, b"6600000"), (3, b"6500000")]:
        new = first[-1].with_name(f"run-{number:02}.jsonl")
        new.write_bytes(first[-1].read_bytes().replace(
            b'"foreign_net_shares":6500000', b'"foreign_net_shares":' + value))
        paths.append(new)
        expected = _all_run_reference(paths, _FLOW_FIELDS, symbols, days)
        opened.clear()
        assert feed._read_flow_series(paths, _FLOW_FIELDS, symbols, days) == expected
        assert opened == first[:-1] + [p for p in paths if p.parent == new.parent]
        assert len(feed._FLOW_INDEX) == len(days)


def test_t86_unchanged_keyed_manifest_cannot_prove_earliest_time(tmp_path, monkeypatch):
    day = "2024-11-11"
    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", "dual")
    old = _t86_run(tmp_path, monkeypatch, day, 60)
    manifest, = feed._aux_keyed_manifest_paths(tmp_path, "tw_institutional_flow")
    before = manifest.read_bytes()
    fixed = _t86_run(tmp_path, monkeypatch, day, 60, run="run-01", corrected=True)
    assert manifest.read_bytes() == before
    symbols = tuple(f"{10000 + i}.TW" for i in range(60))
    original = _all_run_reference([old], _FLOW_FIELDS, symbols, [day])
    expected = _all_run_reference([old, fixed], _FLOW_FIELDS, symbols, [day])
    assert original[_FLOW_FIELDS[0]][symbols[0]][0]["available_time"] == "2026-11-11T12:00:00Z"
    assert expected[_FLOW_FIELDS[0]][symbols[0]][0]["available_time"] == f"{day}T12:00:00Z"
    assert feed._read_flow_series([old, fixed], _FLOW_FIELDS, symbols, [day]) == expected
