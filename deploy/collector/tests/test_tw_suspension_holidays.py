"""Tests for COLLECTOR-TW-SUSPENSION-HOLIDAYS-20261115 (AC 1 through AC 6)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from collector_stack.bundle import BundleWriter
from collector_stack.config import (
    DEFAULT_POLICY_PATH,
    EXCHANGE_SURVIVORSHIP_SOURCE_IDS,
    CollectorConfigError,
    load_collector_config,
    validate_collector_config,
)
from collector_stack.fetchers import FetchBackendUnavailableError, FixtureTransport
from collector_stack.privacy import AuthorHasher
from collector_stack.runner import CollectorRunner, SourceDisabledError
from collector_stack.spiders import (
    TpexDailyPriceHistorySpider,
    TwseDailyPriceHistorySpider,
    TwseRegimeParseError,
    TwTradingHolidayScheduleSpider,
    TwTradingSuspensionSpider,
    estimate_two_year_survivorship_recovery_plan,
)

COLLECTOR_DIR = Path(__file__).resolve().parent.parent
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
SURVIVORSHIP_FIXTURES_DIR = FIXTURES_DIR / "tw_suspension_holidays"


def _register_holiday_fixtures(transport: FixtureTransport) -> None:
    for year in (2024, 2025, 2026):
        transport.register(
            TwTradingHolidayScheduleSpider.build_twse_url(year),
            (SURVIVORSHIP_FIXTURES_DIR / f"twse_holiday_schedule_{year}.json").read_bytes(),
        )
        transport.register(
            TwTradingHolidayScheduleSpider.build_tpex_url(year),
            (SURVIVORSHIP_FIXTURES_DIR / f"tpex_trading_date_{year}.json").read_bytes(),
        )


def _register_suspension_fixtures(
    transport: FixtureTransport, *, end_yyyymmdd: str = "20261115"
) -> None:
    transport.register(
        TwTradingSuspensionSpider.build_twse_url(
            start_yyyymmdd="20240101", end_yyyymmdd=end_yyyymmdd
        ),
        (SURVIVORSHIP_FIXTURES_DIR / "twse_twtawu_2024_2026.json").read_bytes(),
    )
    for year in (2024, 2025, 2026):
        transport.register(
            TwTradingSuspensionSpider.build_tpex_url(year),
            (SURVIVORSHIP_FIXTURES_DIR / f"tpex_sprc_his_{year}.json").read_bytes(),
        )


def test_provenance_manifest_matches_recorded_official_fixtures() -> None:
    prov = json.loads((SURVIVORSHIP_FIXTURES_DIR / "provenance.json").read_text(encoding="utf-8"))
    assert prov["task_id"] == "COLLECTOR-TW-SUSPENSION-HOLIDAYS-20261115"
    for entry in prov["files"]:
        fpath = SURVIVORSHIP_FIXTURES_DIR / entry["path"]
        raw = fpath.read_bytes()
        assert len(raw) == entry["size"]
        assert hashlib.sha256(raw).hexdigest() == entry["sha256"]


def test_twse_and_tpex_price_spiders_keep_suspended_and_not_traded_rows_without_inventing_prices(
    tmp_path: Path,
) -> None:
    config = load_collector_config(DEFAULT_POLICY_PATH, env={})
    transport = FixtureTransport()
    twse_url = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date=20261110&type=ALLBUT0999&response=json"
    tpex_url = "https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes?date=2026/06/18&id=&response=json"
    transport.register(twse_url, (FIXTURES_DIR / "twse_mi_index_full_20261110.json").read_bytes())
    transport.register(
        tpex_url,
        (SURVIVORSHIP_FIXTURES_DIR / "tpex_daily_quotes_20260618_excerpt.json").read_bytes(),
    )

    twse_spider = TwseDailyPriceHistorySpider(
        config.get_source("collector-tw-twse-price-history"),
        transport=transport,
        sleep_fn=lambda _: None,
    )
    twse_items = twse_spider.collect(dates=["2026-11-10"], fetched_at="2026-11-10T08:00:00Z")
    # All 1,389 listed securities in tables[8] are retained (1,375 traded + 14 "--" close rows).
    assert len(twse_items) == 1389
    twse_by_symbol = {item.extra_fields["symbol"]: item for item in twse_items}
    not_traded_twse = [item for item in twse_items if item.extra_fields["not_traded"]]
    assert len(not_traded_twse) == 14
    assert {item.extra_fields["symbol"] for item in not_traded_twse} >= {
        "2314",
        "1538",
        "1312A",
        "2891B",
        "6958A",
    }

    halted_2314 = twse_by_symbol["2314"]
    assert halted_2314.extra_fields["security_name"] == "台揚"
    assert halted_2314.extra_fields["open"] is None
    assert halted_2314.extra_fields["high"] is None
    assert halted_2314.extra_fields["low"] is None
    assert halted_2314.extra_fields["close"] is None
    assert halted_2314.extra_fields["change"] is None
    assert halted_2314.extra_fields["not_traded"] is True
    assert halted_2314.extra_fields["suspended_or_not_traded"] is True
    assert halted_2314.extra_fields["trading_status"] == "not_traded"
    assert halted_2314.extra_fields["raw_close"] == "--"
    assert halted_2314.metrics["close"] is None
    assert halted_2314.metrics["not_traded"] is True

    traded_2330 = twse_by_symbol["2330"]
    assert traded_2330.extra_fields["close"] is not None and traded_2330.extra_fields["close"] > 0
    assert traded_2330.extra_fields["not_traded"] is False
    assert traded_2330.extra_fields["suspended_or_not_traded"] is False
    assert traded_2330.extra_fields["trading_status"] == "traded"

    tpex_spider = TpexDailyPriceHistorySpider(
        config.get_source("collector-tw-tpex-price-history"),
        transport=transport,
        sleep_fn=lambda _: None,
    )
    tpex_items = tpex_spider.collect(dates=["2026-06-18"], fetched_at="2026-06-18T08:00:00Z")
    assert len(tpex_items) == 4
    tpex_by_symbol = {item.extra_fields["symbol"]: item for item in tpex_items}
    halted_1788 = tpex_by_symbol["1788"]
    assert halted_1788.extra_fields["security_name"] == "杏昌"
    assert halted_1788.extra_fields["open"] is None
    assert halted_1788.extra_fields["high"] is None
    assert halted_1788.extra_fields["low"] is None
    assert halted_1788.extra_fields["close"] is None
    assert halted_1788.extra_fields["change"] is None
    assert halted_1788.extra_fields["not_traded"] is True
    assert halted_1788.extra_fields["suspended_or_not_traded"] is True
    assert halted_1788.extra_fields["trading_status"] == "not_traded"
    assert halted_1788.extra_fields["raw_close"] == "---"
    assert halted_1788.metrics["close"] is None
    assert halted_1788.metrics["not_traded"] is True

    traded_6488 = tpex_by_symbol["6488"]
    assert traded_6488.extra_fields["close"] == 1110.0
    assert traded_6488.extra_fields["not_traded"] is False
    assert traded_6488.extra_fields["trading_status"] == "traded"


def test_existing_price_consumers_skip_not_traded_rows_with_unchanged_outputs(
    tmp_path: Path,
) -> None:
    from services.source_ingestion.candidate_pool_market_feed import _bar
    from services.source_ingestion.connectors.collector_bundle import (
        CollectorBundleAdapter,
        LocalDirectoryBundleTransport,
    )
    from services.source_ingestion.connectors.taiwan_official import (
        TaiwanOfficialMarketDatasetAdapter,
    )
    from services.source_ingestion.feature_catalogue import observations_from_row
    from services.source_ingestion.requirement_state import LatestMarketSnapshotStore

    config = load_collector_config(DEFAULT_POLICY_PATH, env={})
    transport = FixtureTransport()
    tpex_url = "https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes?date=2026/06/18&id=&response=json"
    transport.register(
        tpex_url,
        (SURVIVORSHIP_FIXTURES_DIR / "tpex_daily_quotes_20260618_excerpt.json").read_bytes(),
    )
    policy = config.get_source("collector-tw-tpex-price-history")
    spider = TpexDailyPriceHistorySpider(policy, transport=transport, sleep_fn=lambda _: None)
    all_items = spider.collect(dates=["2026-06-18"], fetched_at="2026-06-18T08:00:00Z")
    traded_only_items = [item for item in all_items if not item.extra_fields["not_traded"]]
    assert len(all_items) == 4 and len(traded_only_items) == 3

    # Write two bundles: one with all rows (including suspended 1788) and one with traded rows only.
    root_all = tmp_path / "all_rows"
    root_traded = tmp_path / "traded_only"
    BundleWriter(root_all, collector_version=config.collector_version).write_bundle(
        policy=policy,
        run_id="tpex-all",
        items=all_items,
        status="complete",
        started_at="2026-06-18T08:00:00Z",
        finished_at="2026-06-18T08:00:05Z",
    )
    BundleWriter(root_traded, collector_version=config.collector_version).write_bundle(
        policy=policy,
        run_id="tpex-traded",
        items=traded_only_items,
        status="complete",
        started_at="2026-06-18T08:00:00Z",
        finished_at="2026-06-18T08:00:05Z",
    )

    records_all = (
        CollectorBundleAdapter(
            connector_id="collector-tw-tpex-price-history",
            source_id="collector-tw-tpex-price-history",
            source_type="market",
            dataset="tw_price_daily",
            raw_root=str(tmp_path / "raw_all"),
            transport=LocalDirectoryBundleTransport(root_all),
        )
        .pull()
        .records
    )
    records_traded = (
        CollectorBundleAdapter(
            connector_id="collector-tw-tpex-price-history",
            source_id="collector-tw-tpex-price-history",
            source_type="market",
            dataset="tw_price_daily",
            raw_root=str(tmp_path / "raw_traded"),
            transport=LocalDirectoryBundleTransport(root_traded),
        )
        .pull()
        .records
    )
    # CollectorBundleAdapter admits the non-traded record with close=None and not_traded=True.
    assert len(records_all) == 4 and len(records_traded) == 3
    records_traded_same_bundle = [
        r for r in records_all if not r.metadata["normalized_row"]["not_traded"]
    ]
    assert len(records_traded_same_bundle) == 3
    rec_1788 = next(
        r for r in records_all if r.metadata["normalized_row"]["symbol"] == "1788"
    )
    assert rec_1788.metadata["normalized_row"].get("close") is None
    assert rec_1788.metadata["normalized_row"]["not_traded"] is True

    # 1. candidate_pool_market_feed._bar skips the non-traded row and produces identical bars.
    bars_all = [
        b
        for r in records_all
        if (b := _bar(r.metadata, r.metadata["normalized_row"])) is not None
    ]
    bars_traded = [
        b
        for r in records_traded_same_bundle
        if (b := _bar(r.metadata, r.metadata["normalized_row"])) is not None
    ]
    assert len(bars_all) == 3
    assert bars_all == bars_traded

    # 2. LatestMarketSnapshotStore skips the non-traded row and produces identical snapshots.
    snap_all = LatestMarketSnapshotStore(tmp_path / "snap_all.json").append_normalized_records(
        records_all,
        ingest_run_id="run-1",
        observed_at="2026-06-18T08:05:00Z",
    )
    snap_traded = LatestMarketSnapshotStore(
        tmp_path / "snap_traded.json"
    ).append_normalized_records(
        records_traded_same_bundle,
        ingest_run_id="run-1",
        observed_at="2026-06-18T08:05:00Z",
    )
    assert snap_all == snap_traded
    assert snap_all["accepted_record_count"] == 3

    # 3. feature_catalogue.observations_from_row emits no OHLC price observations for close=None.
    obs_1788 = observations_from_row(
        "tw_price_daily",
        {**rec_1788.metadata["normalized_row"], "date": "2026-06-18"},
        ingest_time="2026-06-18T08:05:00Z",
    )
    assert {o["field"] for o in obs_1788}.isdisjoint(
        {"open", "high", "low", "close", "change"}
    )

    # 4. TaiwanOfficialMarketDatasetAdapter.records_from_price_history_payload skips close=None rows.
    official_adapter = TaiwanOfficialMarketDatasetAdapter()
    assert (
        official_adapter.records_from_price_history_payload(
            "1788.TPEX",
            "TPEx",
            {"bundle_records": [r.metadata["normalized_row"] for r in records_all]},
            available_time="2026-06-18T08:05:00Z",
        )
        == ()
    )
    assert official_adapter.records_from_price_history_payload(
        "6488.TPEX",
        "TPEx",
        {"bundle_records": [r.metadata["normalized_row"] for r in records_all]},
        available_time="2026-06-18T08:05:00Z",
    ) == official_adapter.records_from_price_history_payload(
        "6488.TPEX",
        "TPEx",
        {"bundle_records": [r.metadata["normalized_row"] for r in records_traded]},
        available_time="2026-06-18T08:05:00Z",
    )


def test_official_holiday_schedule_spider_and_bundle_2024_through_2026(
    tmp_path: Path,
) -> None:
    from services.execution.market_snapshot_admission import TW_GOVERNED_CALENDAR_PINS

    config = load_collector_config(DEFAULT_POLICY_PATH, env={})
    transport = FixtureTransport()
    _register_holiday_fixtures(transport)

    runner = CollectorRunner(
        config,
        root_dir=tmp_path,
        hasher=AuthorHasher(b"test-salt-holidays-32-bytes-long!"),
        transport=transport,
    )
    # Disabled by default until operator deployment (AC 5)
    with pytest.raises(SourceDisabledError):
        runner.run_source("collector-tw-trading-holidays", run_id="holidays-blocked")

    outcome = runner.run_source(
        "collector-tw-trading-holidays",
        run_id="holidays-2024-2026",
        started_at="2026-11-15T09:00:00Z",
        finished_at="2026-11-15T09:00:35Z",
        allow_disabled=True,
    )
    assert outcome.status == "complete"
    assert outcome.bundle.manifest["status"] == "complete"
    assert len(transport.calls) == 6

    items_lines = [
        json.loads(line)
        for line in (outcome.bundle.bundle_dir / "items.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(items_lines) == 145  # 71 TWSE rows + 74 TPEx rows across 2024, 2025, 2026
    venues = {item["venue"] for item in items_lines}
    years = {item["year"] for item in items_lines}
    assert venues == {"TWSE", "TPEx"}
    assert years == {2024, 2025, 2026}

    # Verify a specific holiday and raw values + official publication reference (AC 3, AC 6)
    twse_lny_2026 = next(
        item
        for item in items_lines
        if item["venue"] == "TWSE" and item["date"] == "2026-02-17"
    )
    assert twse_lny_2026["is_closed"] is True
    assert twse_lny_2026["market_status"] == "closed"
    assert "春節" in twse_lny_2026["holiday_name"]
    assert (
        twse_lny_2026["official_publication_ref"]
        == "https://www.twse.com.tw/zh/trading/holiday.html"
    )
    assert twse_lny_2026["raw_values"]["fields"] == ["日期", "名稱", "說明"]

    tpex_nat_2024 = next(
        item
        for item in items_lines
        if item["venue"] == "TPEx" and item["date"] == "2024-10-10"
    )
    assert tpex_nat_2024["is_closed"] is True
    assert tpex_nat_2024["holiday_name"] == "國慶日"
    assert (
        tpex_nat_2024["official_publication_ref"]
        == "https://www.tpex.org.tw/zh-tw/announce/market/holiday.html"
    )
    assert tpex_nat_2024["raw_values"]["headers"] == ["紀念節日名稱", "日期", "星期", "說明"]

    # Pinned 2026 TWSE schedule for market admission remains unchanged.
    assert "twse-2026-schedule-v1" in TW_GOVERNED_CALENDAR_PINS


def _write_listing_for_fixture_symbols(path: Path, transport: FixtureTransport, *, end_yyyymmdd: str) -> None:
    import re
    from services.source_ingestion import security_listing as sl

    symbols: set[str] = set()
    twse = json.loads((SURVIVORSHIP_FIXTURES_DIR / "twse_twtawu_2024_2026.json").read_text(encoding="utf-8"))
    symbols.update(str(r[1]).strip() for r in twse["data"])
    for year in (2024, 2025, 2026):
        t = json.loads((SURVIVORSHIP_FIXTURES_DIR / f"tpex_sprc_his_{year}.json").read_text(encoding="utf-8"))
        symbols.update(str(r[2]).strip() for r in t["tables"][0]["data"])
    warrant_codes = re.compile(r"^0[3-8]\d{3}[0-9A-Za-z]$")  # test-only: classify the recorded fixture codes
    state = sl.ListingState(last_success_date="2026-11-15")
    for sym in sorted(symbols):
        if not warrant_codes.match(sym):
            state.allowlist[sym] = {"venue": "TWSE", "category": "股票", "cfi": "ESVUFR", "is_warrant": False,
                                    "first_seen": "2026-11-15", "last_seen": "2026-11-15"}
    state.save(path)


def test_official_trading_suspension_spider_and_bundle_2024_through_2026(
    tmp_path: Path,
) -> None:
    config = load_collector_config(DEFAULT_POLICY_PATH, env={})
    transport = FixtureTransport()
    _register_suspension_fixtures(transport, end_yyyymmdd="20261115")

    runner = CollectorRunner(
        config,
        root_dir=tmp_path,
        hasher=AuthorHasher(b"test-salt-suspension-32-bytes-ok!"),
        transport=transport,
    )
    # The exchange listing (not a symbol pattern) decides which codes are collected: list every
    # fixture code that is not a warrant code (the recorded fixtures carry 6-character warrant codes).
    _write_listing_for_fixture_symbols(runner.listing_state_path, transport, end_yyyymmdd="20261115")
    with pytest.raises(SourceDisabledError):
        runner.run_source("collector-tw-trading-suspension", run_id="suspension-blocked")

    outcome = runner.run_source(
        "collector-tw-trading-suspension",
        run_id="suspension-2024-2026",
        started_at="2026-11-15T09:05:00Z",
        finished_at="2026-11-15T09:05:25Z",
        allow_disabled=True,
        collect_kwargs={"end_date": "2026-11-15"},
    )
    assert outcome.status == "complete"
    assert len(transport.calls) == 4

    items_lines = [
        json.loads(line)
        for line in (outcome.bundle.bundle_dir / "items.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(items_lines) == 179  # 62 TWSE non-warrant rows + 117 TPEx rows across 2024-2026
    assert {item["venue"] for item in items_lines} == {"TWSE", "TPEx"}

    # Verify TWSE 2314 台揚 suspended on 2026-11-10 (115/11/10) and resumed 2026-11-11 (115/11/11)
    twse_2314 = next(
        item
        for item in items_lines
        if item["venue"] == "TWSE"
        and item["symbol"] == "2314"
        and item["suspended_date"] == "2026-11-10"
    )
    assert twse_2314["security_name"] == "台揚"
    assert twse_2314["suspended_date_raw"] == "115/11/10"
    assert twse_2314["resumed_date"] == "2026-11-11"
    assert twse_2314["resumed_date_raw"] == "115/11/11"
    assert (
        twse_2314["official_publication_ref"]
        == "https://www.twse.com.tw/zh/trading/historical/twtawu.html"
    )
    assert twse_2314["raw_values"]["fields"] == TwTradingSuspensionSpider.TWSE_FIELDS

    # Verify TPEx 1788 杏昌 suspended on 2026-06-18 (115/06/18) and resumed 2026-06-22 (115/06/22)
    tpex_1788_halt = next(
        item
        for item in items_lines
        if item["venue"] == "TPEx"
        and item["symbol"] == "1788"
        and item["suspended_date"] == "2026-06-18"
    )
    assert tpex_1788_halt["security_name"] == "杏昌"
    assert tpex_1788_halt["suspended_date_raw"] == "115/06/18"
    assert tpex_1788_halt["resumed_date"] is None
    assert (
        tpex_1788_halt["official_publication_ref"]
        == "https://www.tpex.org.tw/zh-tw/announce/market/halt/historical.html"
    )
    tpex_1788_resume = next(
        item
        for item in items_lines
        if item["venue"] == "TPEx"
        and item["symbol"] == "1788"
        and item["resumed_date"] == "2026-06-22"
    )
    assert tpex_1788_resume["suspended_date"] is None
    assert tpex_1788_resume["resumed_date_raw"] == "115/06/22"


@pytest.mark.parametrize(
    ("source_id", "corrupt_target", "corrupt_payload", "expected_match"),
    [
        (
            "collector-tw-trading-holidays",
            "twse_2025",
            {"stat": "ok", "fields": ["日期", "名稱"], "data": [["2025-01-01", "元旦"]]},
            "changed fields",
        ),
        (
            "collector-tw-trading-holidays",
            "tpex_2026",
            {"stat": "ok", "data": {"html": "<table><tr><td>無標題</td></tr></table>"}},
            "missing holiday schedule table",
        ),
        (
            "collector-tw-trading-suspension",
            "twse",
            {"stat": "OK", "fields": ["證券代號", "暫停交易日期"], "data": [["2314", "115/11/10"]]},
            "changed fields",
        ),
        (
            "collector-tw-trading-suspension",
            "tpex_2026",
            {"stat": "ok", "tables": [{"fields": ["代號"], "data": [["1788"]]}]},
            "changed fields",
        ),
    ],
)
def test_holiday_and_suspension_spiders_fail_closed_on_format_change(
    tmp_path: Path,
    source_id: str,
    corrupt_target: str,
    corrupt_payload: dict,
    expected_match: str,
) -> None:
    config = load_collector_config(DEFAULT_POLICY_PATH, env={})
    transport = FixtureTransport()
    _register_holiday_fixtures(transport)
    _register_suspension_fixtures(transport, end_yyyymmdd="20261115")

    corrupt_bytes = json.dumps(corrupt_payload, ensure_ascii=False).encode("utf-8")
    if corrupt_target == "twse_2025":
        transport.register(TwTradingHolidayScheduleSpider.build_twse_url(2025), corrupt_bytes)
    elif corrupt_target == "tpex_2026" and source_id == "collector-tw-trading-holidays":
        transport.register(TwTradingHolidayScheduleSpider.build_tpex_url(2026), corrupt_bytes)
    elif corrupt_target == "twse":
        transport.register(
            TwTradingSuspensionSpider.build_twse_url(
                start_yyyymmdd="20240101", end_yyyymmdd="20261115"
            ),
            corrupt_bytes,
        )
    else:
        transport.register(TwTradingSuspensionSpider.build_tpex_url(2026), corrupt_bytes)

    runner = CollectorRunner(
        config,
        root_dir=tmp_path,
        hasher=AuthorHasher(b"test-salt-fail-closed-32-bytes!!"),
        transport=transport,
        warrants_mode="off",
    )
    collector = runner.build_collector(config.get_source(source_id))
    kwargs = {"end_date": "2026-11-15"} if source_id == "collector-tw-trading-suspension" else {}
    with pytest.raises(TwseRegimeParseError, match=expected_match):
        collector.collect(**kwargs)

    outcome = runner.run_source(
        source_id,
        run_id=f"fail-closed-{corrupt_target}",
        started_at="2026-11-15T09:10:00Z",
        finished_at="2026-11-15T09:10:05Z",
        allow_disabled=True,
        collect_kwargs=kwargs,
    )
    assert outcome.status == "partial"
    assert outcome.bundle.manifest["items"] == []
    assert expected_match in (outcome.bundle.manifest.get("reason") or "")


def test_two_year_recovery_plan_and_policy_and_readme_contracts() -> None:
    plan = estimate_two_year_survivorship_recovery_plan()
    assert plan["recollected_in_this_task"] is False
    assert plan["requests_executed_for_backfill"] == 0
    assert (
        plan["retained_raw_capture_recovery"][
            "per_item_price_bundle_raw_files_recoverable_dates"
        ]
        == 0
    )
    recollect = plan["bounded_recollection_plan"]
    assert recollect["published_rate_limit"] == {
        "max_connections": 1,
        "min_interval_seconds": 5.0,
    }
    assert recollect["price_history_recollection_requests"] == 976
    assert recollect["holiday_and_suspension_requests"] == 10
    assert recollect["total_requests"] == 986
    assert recollect["total_estimated_wall_seconds"] == 4930.0

    partial_plan = estimate_two_year_survivorship_recovery_plan(
        retained_full_page_dates_twse=40,
        retained_full_page_dates_tpex=35,
    )
    assert (
        partial_plan["retained_raw_capture_recovery"]["retained_full_page_new_requests"]
        == 0
    )
    assert (
        partial_plan["bounded_recollection_plan"]["sources"][
            "collector-tw-twse-price-history"
        ]["requests_required"]
        == 448
    )
    assert (
        partial_plan["bounded_recollection_plan"]["sources"][
            "collector-tw-tpex-price-history"
        ]["requests_required"]
        == 453
    )

    config = load_collector_config(DEFAULT_POLICY_PATH, env={})
    for sid in EXCHANGE_SURVIVORSHIP_SOURCE_IDS:
        src = config.get_source(sid)
        assert src.enabled is False
        assert src.max_connections == 1
        assert src.min_interval_seconds >= 5.0
        assert src.offering(env={})["offered"] is False

    raw = json.loads(DEFAULT_POLICY_PATH.read_text(encoding="utf-8"))
    raw["sources"]["collector-tw-trading-holidays"]["min_interval_seconds"] = 2.0
    with pytest.raises(CollectorConfigError, match="min_interval_seconds must be >= 5.0"):
        validate_collector_config(raw, env={})

    readme = (COLLECTOR_DIR / "README.md").read_text(encoding="utf-8")
    for token in (
        "collector-tw-trading-holidays",
        "collector-tw-trading-suspension",
        "pantheon-collector@collector-tw-trading-holidays.service",
        "pantheon-collector@collector-tw-trading-suspension.service",
        "Rollback step",
        "986",
    ):
        assert token in readme


# --- SOURCE-TW-SUSPENSION-SAME-DAY-COVERAGE-BEFORE-SEARCH-20261203 -------------------------------------
# Session D's official suspension lists are asked once after the 15:00 Taipei publish rule by the
# existing capture-close timer, so the D bundle exists at 07:00Z instead of the 12:15Z generic run.

from datetime import datetime, timedelta, timezone  # noqa: E402

from collector_stack.runner import (  # noqa: E402
    POST_CLOSE_SUSPENSION_MAX_REQUESTS,
    capture_post_close_suspension,
)
from collector_stack.spiders import latest_published_trading_date  # noqa: E402

_SUSPENSION_ID = "collector-tw-trading-suspension"


def _taipei_dt(day: str, hhmm: str) -> datetime:
    h, m = map(int, hhmm.split(":"))
    return datetime.fromisoformat(f"{day}T00:00:00+08:00").replace(hour=h, minute=m).astimezone(timezone.utc)


def _enabled_suspension_runner(tmp_path: Path, transport: FixtureTransport, *, enabled: bool = True):
    raw = json.loads(DEFAULT_POLICY_PATH.read_text(encoding="utf-8"))
    raw["sources"][_SUSPENSION_ID]["enabled"] = enabled
    return CollectorRunner(
        validate_collector_config(raw, env={}),
        root_dir=tmp_path,
        hasher=AuthorHasher(b"test-salt-suspension-32-bytes-ok!"),
        transport=transport,
        warrants_mode="off",
    )


def _post_close_transport(day_compact: str) -> FixtureTransport:
    transport = FixtureTransport()
    _register_suspension_fixtures(transport, end_yyyymmdd=day_compact)
    return transport


def _urls(transport: FixtureTransport) -> list[str]:
    return [str(c.get("url") or c.get("requested_url") or c) for c in transport.calls]


def test_generic_run_before_1500_taipei_never_names_session_d() -> None:
    """The defect: every 6-hourly run before 07:00Z (00:15Z, 06:15Z) asks TWTAWU through D-1."""
    assert latest_published_trading_date("2026-12-02T00:16:41Z") == "2026-12-01"
    assert latest_published_trading_date("2026-12-02T06:19:02Z") == "2026-12-01"
    assert latest_published_trading_date("2026-12-02T06:59:59Z") == "2026-12-01"
    assert latest_published_trading_date("2026-12-02T07:00:00Z") == "2026-12-02"
    assert latest_published_trading_date("2026-12-02T12:15:42Z") == "2026-12-02"


def test_post_close_capture_requests_twtawu_with_end_date_d_after_1500_taipei(tmp_path: Path) -> None:
    transport = _post_close_transport("20261110")
    runner = _enabled_suspension_runner(tmp_path, transport)
    sleeps: list[float] = []
    now = _taipei_dt("2026-11-10", "15:00")
    assert now.isoformat().startswith("2026-11-10T07:00")
    result = capture_post_close_suspension(runner, now=now, sleep_fn=sleeps.append, after_requests=True)
    assert result.sources == {f"{_SUSPENSION_ID}:TWSE": "captured", f"{_SUSPENSION_ID}:TPEX": "captured"}
    assert not result.retry_needed
    urls = _urls(transport)
    # exactly two requests: one TWTAWU with endDate = D, one sprcHis for D's year
    assert len(urls) == 2
    assert "TWTAWU?startDate=20240101&endDate=20261110&response=json" in urls[0]
    assert "sprcHis?date=2026&cate=1&response=json" in urls[1]
    # one connection: >= min_interval before each request after the price close requests
    assert sleeps == [5.0, 5.0]
    # each venue its own bundle; the TWSE bundle carries the 2314 halt of D itself
    bundles = sorted((tmp_path / "bundles" / _SUSPENSION_ID).rglob("manifest.json"))
    assert len(bundles) == 2
    twse_dir = next(p.parent for p in bundles if "postclose-twse-2026-11-10-1500" in str(p))
    items = [json.loads(x) for x in (twse_dir / "items.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
    assert {i["venue"] for i in items} == {"TWSE"}
    assert any(i["symbol"] == "2314" and i["suspended_date"] == "2026-11-10" for i in items)
    assert all("endDate=20261110" in i["api_endpoint"] for i in items)
    # once per day: the 15:10 tick makes no request
    again = capture_post_close_suspension(runner, now=_taipei_dt("2026-11-10", "15:10"), sleep_fn=sleeps.append)
    assert set(again.sources.values()) == {"already_captured"} and len(transport.calls) == 2


@pytest.mark.parametrize("day,hhmm,state", [
    ("2026-11-10", "14:40", "outside_window"),   # close capture window, but before the 15:00 publish rule
    ("2026-11-10", "14:59", "outside_window"),
    ("2026-11-10", "23:10", "outside_window"),
    ("2026-11-14", "15:00", "not_trading_day"),  # Saturday
    ("2026-10-09", "15:00", "not_trading_day"),  # official closure (National Day)
])
def test_post_close_capture_makes_no_request_before_publish_rule_or_off_session(tmp_path, day, hhmm, state) -> None:
    transport = _post_close_transport(day.replace("-", ""))
    runner = _enabled_suspension_runner(tmp_path, transport)
    result = capture_post_close_suspension(runner, now=_taipei_dt(day, hhmm), sleep_fn=lambda _s: None)
    assert result.state == state and transport.calls == []


def _run_ticks(runner, ticks, day="2026-11-10"):
    return [capture_post_close_suspension(runner, now=_taipei_dt(day, t), sleep_fn=lambda _s: None) for t in ticks]


_ALL_TICKS = ["15:00", "15:10", "15:20", "15:30", "15:40", "17:20", "23:00"]


def test_post_close_capture_total_cap_is_two_requests_when_one_venue_fails(tmp_path: Path) -> None:
    transport = FixtureTransport()
    # TWSE answers; TPEx keeps failing (format change): TWSE captured, TPEx not retried past the cap
    _register_suspension_fixtures(transport, end_yyyymmdd="20261110")
    transport.register(TwTradingSuspensionSpider.build_tpex_url(2026), b'{"stat": "error"}')
    runner = _enabled_suspension_runner(tmp_path, transport)
    results = _run_ticks(runner, _ALL_TICKS)
    assert results[0].sources[f"{_SUSPENSION_ID}:TWSE"] == "captured"
    assert results[0].sources[f"{_SUSPENSION_ID}:TPEX"].startswith("retry:")
    assert POST_CLOSE_SUSPENSION_MAX_REQUESTS == 2
    assert len(transport.calls) == 2  # whole day, both venues, failures included
    assert results[1].sources == {f"{_SUSPENSION_ID}:TWSE": "already_captured", f"{_SUSPENSION_ID}:TPEX": "gave_up"}
    assert not results[-1].retry_needed


def test_post_close_capture_total_cap_is_two_requests_when_both_venues_fail(tmp_path: Path) -> None:
    transport = FixtureTransport()
    transport.register(TwTradingSuspensionSpider.build_twse_url(end_yyyymmdd="20261110"), b'{"stat": "error"}')
    transport.register(TwTradingSuspensionSpider.build_tpex_url(2026), b'{"stat": "error"}')
    runner = _enabled_suspension_runner(tmp_path, transport)
    results = _run_ticks(runner, _ALL_TICKS)
    assert len(transport.calls) == 2
    assert set(results[-1].sources.values()) == {"gave_up"} and not results[-1].retry_needed


def test_post_close_capture_cap_holds_when_fetch_raises(tmp_path: Path, monkeypatch) -> None:
    transport = _post_close_transport("20261110")
    runner = _enabled_suspension_runner(tmp_path, transport)
    calls: list[str] = []

    def boom(source_id, **kwargs):
        calls.append(kwargs["run_id"])
        raise FetchBackendUnavailableError("http", "down")

    monkeypatch.setattr(runner, "run_source", boom)
    _run_ticks(runner, _ALL_TICKS)
    assert len(calls) == POST_CLOSE_SUSPENSION_MAX_REQUESTS


def test_post_close_capture_cap_persists_before_run_source_on_oserror(tmp_path: Path, monkeypatch) -> None:
    """Unhandled exceptions (e.g. OSError(28) after the HTTP call) must not bypass the 2-request daily cap."""
    transport = _post_close_transport("20261110")
    runner = _enabled_suspension_runner(tmp_path, transport)
    calls: list[tuple[str, int]] = []

    def disk_full(source_id, **kwargs):
        # Attempt count must already be durably persisted on disk BEFORE run_source executes.
        persisted = runner.state_store.close_capture_state(_SUSPENSION_ID, "2026-11-10")
        calls.append((kwargs["run_id"], int(persisted.get("attempt_count", 0))))
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(runner, "run_source", disk_full)
    results = []
    os_errors = 0
    for tick in _ALL_TICKS:
        try:
            results.append(capture_post_close_suspension(runner, now=_taipei_dt("2026-11-10", tick), sleep_fn=lambda _s: None))
        except OSError:
            os_errors += 1
    assert os_errors == POST_CLOSE_SUSPENSION_MAX_REQUESTS
    assert len(calls) == POST_CLOSE_SUSPENSION_MAX_REQUESTS
    assert [count for _, count in calls] == [1, 2]
    assert len(results) == len(_ALL_TICKS) - POST_CLOSE_SUSPENSION_MAX_REQUESTS
    assert set(results[-1].sources.values()) == {"gave_up"} and not results[-1].retry_needed
    snap = runner.state_store.close_capture_state(_SUSPENSION_ID, "2026-11-10")
    assert snap["attempt_count"] == POST_CLOSE_SUSPENSION_MAX_REQUESTS and snap["state"] == "gave_up"

    # Fail-closed: if persisting the attempt itself raises OSError(28), run_source is never called.
    runner_ro = _enabled_suspension_runner(tmp_path / "state-full", _post_close_transport("20261110"))
    ro_calls: list[str] = []
    monkeypatch.setattr(runner_ro, "run_source", lambda source_id, **kw: ro_calls.append(kw["run_id"]))
    monkeypatch.setattr(
        runner_ro.state_store,
        "record_close_capture",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError(28, "No space left on device")),
    )
    with pytest.raises(OSError):
        capture_post_close_suspension(runner_ro, now=_taipei_dt("2026-11-10", "15:00"), sleep_fn=lambda _s: None)
    assert ro_calls == []


def test_post_close_capture_handles_listing_unavailable_without_crashing(tmp_path: Path) -> None:
    """collector-tw-trading-suspension is in LISTING_FILTERED_SOURCES: stale listing returns failed:ListingUnavailable."""
    from services.source_ingestion import security_listing as sl

    transport = _post_close_transport("20261110")
    raw = json.loads(DEFAULT_POLICY_PATH.read_text(encoding="utf-8"))
    raw["sources"][_SUSPENSION_ID]["enabled"] = True
    runner = CollectorRunner(
        validate_collector_config(raw, env={}),
        root_dir=tmp_path,
        hasher=AuthorHasher(b"test-salt-suspension-32-bytes-ok!"),
        transport=transport,
        warrants_mode="listed_only",
    )
    stale = sl.ListingState(last_success_date="2026-11-02")
    stale.allowlist["2330"] = {
        "venue": "TWSE", "category": "股票", "cfi": "ESVUFR", "is_warrant": False,
        "first_seen": "2026-11-02", "last_seen": "2026-11-02",
    }
    stale.save(runner.listing_state_path)

    first = capture_post_close_suspension(runner, now=_taipei_dt("2026-11-10", "15:00"), sleep_fn=lambda _s: None)
    assert first.sources == {
        f"{_SUSPENSION_ID}:TWSE": "failed:ListingUnavailable",
        f"{_SUSPENSION_ID}:TPEX": "failed:ListingUnavailable",
    }
    assert first.retry_needed
    assert transport.calls == []
    snap = runner.state_store.close_capture_state(_SUSPENSION_ID, "2026-11-10")
    assert snap["attempt_count"] == POST_CLOSE_SUSPENSION_MAX_REQUESTS
    assert snap["last_reason"] == "failed:ListingUnavailable" and snap["state"] == "gave_up"
    second = capture_post_close_suspension(runner, now=_taipei_dt("2026-11-10", "15:10"), sleep_fn=lambda _s: None)
    assert set(second.sources.values()) == {"gave_up"} and not second.retry_needed and transport.calls == []


def test_capture_close_cli_isolates_post_close_suspension_exception(
    tmp_path: Path, monkeypatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An unhandled exception from capture_post_close_suspension must not hide the price-close JSON."""
    from collector_stack import runner as runner_mod
    from collector_stack.cli import main as cli_main

    raw = json.loads(DEFAULT_POLICY_PATH.read_text(encoding="utf-8"))
    policy_path = tmp_path / "fetch-policy.json"
    policy_path.write_text(json.dumps(raw), encoding="utf-8")
    salt_path = tmp_path / "salt"
    salt_path.write_bytes(b"test-salt-suspension-32-bytes-ok!")

    price_close = runner_mod.CloseCaptureResult(
        trade_date="2026-11-10",
        state="attempted",
        sources={
            "collector-tw-twse-price-history": "captured",
            "collector-tw-tpex-price-history": "captured",
        },
    )
    monkeypatch.setattr(runner_mod, "capture_same_day_close", lambda *_a, **_kw: price_close)

    def explode(*_a, **_kw):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(runner_mod, "capture_post_close_suspension", explode)
    rc = cli_main([
        "--policy-file", str(policy_path),
        "--root-dir", str(tmp_path),
        "--salt-file", str(salt_path),
        "capture-close",
        "--now", "2026-11-10T15:00:00+08:00",
    ])
    assert rc == 2
    out = json.loads(capsys.readouterr().out)
    assert out == {
        "trade_date": "2026-11-10",
        "state": "attempted",
        "sources": {
            "collector-tw-twse-price-history": "captured",
            "collector-tw-tpex-price-history": "captured",
        },
        "post_close_suspension": {
            "trade_date": "2026-11-10",
            "state": "failed:OSError",
            "sources": {},
        },
    }


def test_post_close_capture_reuses_existing_close_capture_state_and_status_writer(tmp_path: Path) -> None:
    transport = _post_close_transport("20261110")
    runner = _enabled_suspension_runner(tmp_path, transport)
    capture_post_close_suspension(runner, now=_taipei_dt("2026-11-10", "15:00"), sleep_fn=lambda _s: None)
    # no independently persisted ledger file
    assert not (tmp_path / "state" / "same-day-close").exists() or not any(
        "post-close" in p.name for p in (tmp_path / "state" / "same-day-close").iterdir())
    snap = runner.state_store.close_capture_state(_SUSPENSION_ID, "2026-11-10")
    assert snap["state"] == "captured" and snap["attempt_count"] == 2
    assert snap["venues"] == {"TWSE": "captured", "TPEX": "captured"}
    status = json.loads((tmp_path / "status.json").read_text(encoding="utf-8"))
    assert status["close_capture"][_SUSPENSION_ID] == snap
    # next trading day starts a fresh budget
    snap_next = runner.state_store.close_capture_state(_SUSPENSION_ID, "2026-11-11")
    assert snap_next == {}


def test_post_close_capture_respects_disabled_policy(tmp_path: Path) -> None:
    transport = _post_close_transport("20261110")
    runner = _enabled_suspension_runner(tmp_path, transport, enabled=False)
    result = capture_post_close_suspension(runner, now=_taipei_dt("2026-11-10", "15:00"), sleep_fn=lambda _s: None)
    assert set(result.sources.values()) == {"disabled"} and transport.calls == []


def test_capture_close_cli_runs_the_post_close_suspension_on_the_existing_timer() -> None:
    timer = (COLLECTOR_DIR / "systemd" / "pantheon-collector-close.timer").read_text(encoding="utf-8")
    # the 15:00 Taipei tick (07:00Z) of the existing close timer is the post-close capture slot
    assert "15,16:00/10:00 Asia/Taipei" in timer and "Mon..Fri" in timer
    cli = (COLLECTOR_DIR / "collector_stack" / "cli.py").read_text(encoding="utf-8")
    assert "capture_post_close_suspension(" in cli
    generic = (COLLECTOR_DIR / "systemd" / "pantheon-collector@.timer").read_text(encoding="utf-8")
    assert "OnCalendar=*-*-* 00/6:15:00" in generic  # the 6-hourly generic runs are unchanged
