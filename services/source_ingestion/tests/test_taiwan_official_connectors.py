from __future__ import annotations

import os

import pytest

from services.foundation import DeadLetterQueue
from services.source_ingestion import IngestManager
from services.source_ingestion.connectors import (
    TAIWAN_OFFICIAL_ENDPOINTS,
    TW_OFFICIAL_CONNECTOR_ID,
    TaiwanOfficialMarketDatasetAdapter,
)
from services.source_ingestion.connectors.base import SourceEvidenceError
from services.source_ingestion.provider_adapters import execute_provider_owned_adapter, provider_adapter_tokens
from services.source_ingestion.requirement_state import LatestMarketSnapshotStore
from services.source_ingestion.scheduler import IngestBatch, IngestionScheduler, JsonlIngestScheduleStore


TWSE_PRICE_PAYLOAD = [
    {
        "Date": "1150610",
        "Code": "2330",
        "Name": "台積電",
        "TradeVolume": "30000000",
        "TradeValue": "28500000000",
        "OpeningPrice": "950.00",
        "HighestPrice": "960.00",
        "LowestPrice": "945.00",
        "ClosingPrice": "955.00",
        "Change": "+5.00",
        "Transaction": "18000",
    }
]

TPEX_PRICE_PAYLOAD = [
    {
        "Date": "1150610",
        "SecuritiesCompanyCode": "3105",
        "CompanyName": "穩懋",
        "Close": "118.50",
        "Change": "-1.00",
        "Open": "120.00",
        "High": "121.00",
        "Low": "117.50",
        "TradingShares": "3200000",
        "TransactionAmount": "380000000",
        "TransactionNumber": "4200",
    }
]

TWSE_PRICE_HISTORY_PAYLOAD = {
    "stat": "OK",
    "date": "20260610",
    "title": "115年06月 2330 台積電 各日成交資訊",
    "fields": [
        "日期",
        "成交股數",
        "成交金額",
        "開盤價",
        "最高價",
        "最低價",
        "收盤價",
        "漲跌價差",
        "成交筆數",
        "註記",
    ],
    "data": [
        ["115/06/09", "20,000,000", "18,900,000,000", "940.00", "955.00", "938.00", "950.00", "+10.00", "12,000", ""],
        ["115/06/10", "30,000,000", "28,500,000,000", "950.00", "960.00", "945.00", "955.00", "+5.00", "18,000", ""],
    ],
}

TPEX_PRICE_HISTORY_PAYLOAD = {
    "stat": "ok",
    "date": "20260601",
    "code": "3105",
    "name": "穩懋",
    "tables": [
        {
            "title": "個股日成交資訊",
            "subtitle": "3105 穩懋 115年06月",
            "date": "20260601",
            "fields": ["日 期", "成交張數", "成交仟元", "開盤", "最高", "最低", "收盤", "漲跌", "筆數"],
            "data": [
                ["115/06/09", "2,900", "340,000", "116.00", "119.00", "115.50", "117.00", "-1.50", "3,900"],
                ["115/06/10", "3,200", "380,000", "120.00", "121.00", "117.50", "118.50", "+1.50", "4,200"],
            ],
        }
    ],
}

TWSE_INSTITUTIONAL_PAYLOAD = {
    "stat": "OK",
    "date": "20260610",
    "fields": [
        "證券代號",
        "證券名稱",
        "外陸資買進股數(不含外資自營商)",
        "外陸資賣出股數(不含外資自營商)",
        "外陸資買賣超股數(不含外資自營商)",
        "投信買進股數",
        "投信賣出股數",
        "投信買賣超股數",
        "自營商買賣超股數",
        "自營商買進股數(自行買賣)",
        "自營商賣出股數(自行買賣)",
        "三大法人買賣超股數",
    ],
    "data": [
        [
            "2330",
            "台積電",
            "20,000",
            "5,000",
            "15,000",
            "1,000",
            "250",
            "750",
            "-500",
            "200",
            "700",
            "15,250",
        ]
    ],
}

TPEX_INSTITUTIONAL_PAYLOAD = [
    {
        "Date": "1150610",
        "SecuritiesCompanyCode": "3105",
        "CompanyName": "穩懋",
        "ForeignInvestorsIncludeMainlandAreaInvestors-TotalBuy": "12000",
        "ForeignInvestorsIncludeMainlandAreaInvestors-TotalSell": "5000",
        "ForeignInvestorsIncludeMainlandAreaInvestors-Difference": "7000",
        "SecuritiesInvestmentTrustCompanies-TotalBuy": "100",
        "SecuritiesInvestmentTrustCompanies-TotalSell": "0",
        "SecuritiesInvestmentTrustCompanies-Difference": "100",
        "Dealers-TotalBuy": "300",
        "Dealers-TotalSell": "800",
        "Dealers-Difference": "-500",
        "TotalDifference": "6600",
    }
]

TWSE_MARGIN_PAYLOAD = [
    {
        "股票代號": "2330",
        "股票名稱": "台積電",
        "融資買進": "100",
        "融資賣出": "40",
        "融資現金償還": "5",
        "融資前日餘額": "9000",
        "融資今日餘額": "9055",
        "融資限額": "100000",
        "融券買進": "2",
        "融券賣出": "7",
        "融券現券償還": "0",
        "融券前日餘額": "300",
        "融券今日餘額": "305",
        "融券限額": "100000",
        "資券互抵": "1",
        "註記": " ",
    }
]

TPEX_LENDING_PAYLOAD = [
    {
        "Date": "1150610",
        "SecuritiesCompanyCode": "3105",
        "CompanyName": "穩懋",
        "SaleBalanceOfTheMarketDay": "5000",
        "SecuritiesBorrowingSale": "1000",
        "SecuritiesBorrowingBalanceOfTheMarketDay": "94816000",
        "AvailableVolumesForSBLShortSale": "11533671",
        "Note": "",
    }
]

TWSE_DAY_TRADING_PAYLOAD = [
    {"Date": "1150611", "Code": "2330", "Name": "台積電", "Suspension": ""}
]


def test_taiwan_official_connector_catalog_tier_policy_and_auth() -> None:
    adapter = TaiwanOfficialMarketDatasetAdapter()
    connector = adapter.connector()
    fetch = adapter.fetch_config()

    assert connector.connector_id == TW_OFFICIAL_CONNECTOR_ID
    assert connector.provider == "TWSE/TPEx"
    assert connector.auth_policy.auth_type.value == "none"
    assert fetch["mode"] == "provider_owned_adapter"
    assert fetch["adapter"] == "TaiwanOfficialMarketDatasetAdapter.records_from_payload"
    assert fetch["request"]["venues"] == ["TWSE", "TPEx"]
    assert connector.metadata["official_reference_truth"] is True
    assert {"tw_price_daily", "tw_institutional_flow", "tw_margin_short_balance"} <= set(
        connector.metadata["normalized_datasets"]
    )
    assert connector.metadata["tier_policy"]["archive_universe"] == ["tw_price_daily"]
    assert connector.metadata["active_symbol_history_policy"] == {
        "minimum_distinct_closes": 2,
        "max_months_per_symbol": 2,
    }
    assert {
        item["source_dataset"]
        for item in connector.metadata["price_history_endpoint_inventory"]
    } == {"MI_INDEX_ALLBUT0999", "tpex_daily_quotes_all"}
    assert connector.metadata["holiday_calendar_endpoint"] == "https://openapi.twse.com.tw/v1/holidaySchedule/holidaySchedule"
    assert any(endpoint["dataset"] == "tw_holiday_calendar" and endpoint["status"] == "implemented" for endpoint in TAIWAN_OFFICIAL_ENDPOINTS)
    assert any(endpoint["dataset"] == "tdcc_shareholding_distribution" and endpoint["status"] == "implemented" for endpoint in TAIWAN_OFFICIAL_ENDPOINTS)
    assert any(endpoint["dataset"] == "taifex_futures_chip" and endpoint["status"] == "implemented" for endpoint in TAIWAN_OFFICIAL_ENDPOINTS)


def test_taiwan_official_adapter_emits_twse_and_tpex_daily_price_records() -> None:
    adapter = TaiwanOfficialMarketDatasetAdapter()

    twse = adapter.records_from_payload("tw_price_daily", "TWSE", TWSE_PRICE_PAYLOAD, trace_id="trace-twse-price")
    tpex = adapter.records_from_payload("tw_price_daily", "TPEx", TPEX_PRICE_PAYLOAD, trace_id="trace-tpex-price")

    assert twse[0].connector_id == TW_OFFICIAL_CONNECTOR_ID
    assert twse[0].metadata["dataset"] == "tw_price_daily"
    assert twse[0].metadata["normalized_row"]["symbol_canonical"] == "2330.TWSE"
    assert twse[0].metadata["normalized_row"]["close"] == 955.0
    assert twse[0].metadata["normalized_row"]["volume"] == 30000000
    assert tpex[0].metadata["normalized_row"]["symbol_canonical"] == "3105.TPEX"
    assert tpex[0].metadata["normalized_row"]["close"] == 118.5


def test_taiwan_official_adapter_emits_authentic_monthly_history_records() -> None:
    adapter = TaiwanOfficialMarketDatasetAdapter(max_records=10)

    twse = adapter.records_from_price_history_payload(
        "2330.TWSE",
        "TWSE",
        TWSE_PRICE_HISTORY_PAYLOAD,
        api_endpoint="bundle://collector-tw-twse-price-history?date=20260601&symbol=2330",
        trace_id="trace-twse-history",
    )
    tpex = adapter.records_from_price_history_payload(
        "3105.TPEX",
        "TPEx",
        TPEX_PRICE_HISTORY_PAYLOAD,
        api_endpoint="bundle://collector-tw-tpex-price-history?date=20260601&symbol=3105",
        trace_id="trace-tpex-history",
    )

    assert [record.metadata["event_time"] for record in twse] == ["2026-06-09", "2026-06-10"]
    assert [record.metadata["normalized_row"]["close"] for record in twse] == [950.0, 955.0]
    assert twse[0].metadata["source_dataset"] == "MI_INDEX_ALLBUT0999"
    assert twse[0].metadata["history_window"] == "official_monthly"
    assert twse[0].metadata["raw_row"]["日期"] == "115/06/09"
    assert twse[0].source_id.startswith("tw-official:tw_price_daily:TWSE:2330:")
    assert [record.metadata["normalized_row"]["close"] for record in tpex] == [117.0, 118.5]
    assert tpex[0].metadata["normalized_row"]["volume_lots"] == 2900
    assert tpex[0].metadata["raw_row"]["日 期"] == "115/06/09"
    assert twse[-1].metadata["calendar_evidence"]["version"] == "twse-2026-schedule-v1"
    assert "calendar_evidence" not in tpex[-1].metadata


def test_taiwan_official_adapter_binds_exact_governed_twse_calendar_evidence() -> None:
    from services.source_ingestion.connectors.taiwan_official import (
        TWSE_2026_SCHEDULE_CALENDAR_SHA256,
        TWSE_2026_SCHEDULE_CALENDAR_VERSION,
    )

    adapter = TaiwanOfficialMarketDatasetAdapter(max_records=10)
    records = adapter.records_from_payload(
        "tw_price_daily",
        "TWSE",
        [
            {"Date": "1150210", "Code": "2330", "ClosingPrice": "950.00"},
            {"Date": "1150211", "Code": "2330", "ClosingPrice": "955.00"},
            {"Date": "1150223", "Code": "2330", "ClosingPrice": "956.00"},
            {"Date": "1150224", "Code": "2330", "ClosingPrice": "957.00"},
            {"Date": "1151008", "Code": "2330", "ClosingPrice": "960.00"},
        ],
        trace_id="trace-governed-twse-calendar",
    )

    assert "calendar_evidence" not in records[0].metadata
    evidence_lny = records[1].metadata["calendar_evidence"]
    assert evidence_lny["venue"] == "TWSE"
    assert evidence_lny["version"] == "twse-2026-lny-v1"
    assert evidence_lny["coverage_start"] == "2026-02-11"
    assert evidence_lny["coverage_end"] == "2026-02-23"
    assert evidence_lny["trading_days"] == ["2026-02-11", "2026-02-23"]
    assert evidence_lny["checksum"] == (
        "55b2e23b9bd30af666a99c98da2dbbfad568dcd655631b1c6347d12ee8381596"
    )

    evidence_lny_end = records[2].metadata["calendar_evidence"]
    assert evidence_lny_end["version"] == "twse-2026-lny-v1"

    evidence_sched_start = records[3].metadata["calendar_evidence"]
    assert evidence_sched_start["version"] == TWSE_2026_SCHEDULE_CALENDAR_VERSION
    assert evidence_sched_start["coverage_start"] == "2026-02-24"
    assert evidence_sched_start["coverage_end"] == "2026-12-31"

    evidence_oct = records[4].metadata["calendar_evidence"]
    assert evidence_oct["version"] == TWSE_2026_SCHEDULE_CALENDAR_VERSION
    assert evidence_oct["checksum"] == TWSE_2026_SCHEDULE_CALENDAR_SHA256
    assert "2026-10-09" in evidence_oct["holidays"]
    assert "2026-10-26" in evidence_oct["holidays"]
    assert "2026-12-25" in evidence_oct["holidays"]
    assert "2026-10-08" in evidence_oct["trading_days"]

    catalog = adapter.connector().metadata["governed_calendar_evidence"]
    assert len(catalog) == 3
    assert catalog[2]["version"] == "twse-2026-emergency-closure-20261023-v2"
    assert catalog[0]["version"] == "twse-2026-lny-v1"
    assert catalog[0]["sha256"] == evidence_lny["checksum"]
    assert catalog[1]["version"] == TWSE_2026_SCHEDULE_CALENDAR_VERSION
    assert catalog[1]["sha256"] == TWSE_2026_SCHEDULE_CALENDAR_SHA256
    assert catalog[1]["coverage_start"] == "2026-02-24"
    assert catalog[1]["coverage_end"] == "2026-12-31"

    # The production writer never relabels TWSE proof as TPEx proof or extends
    # the bounded catalog to an uncovered record date (e.g. year 2027).
    tpex = adapter.records_from_payload(
        "tw_price_daily",
        "TPEx",
        [{"Date": "1150211", "SecuritiesCompanyCode": "3105", "Close": "118.50"}],
    )
    future_2028 = adapter.records_from_payload(
        "tw_price_daily",
        "TWSE",
        [{"Date": "1170105", "Code": "2330", "ClosingPrice": "970.00"}],
    )
    assert "calendar_evidence" not in tpex[0].metadata
    assert "calendar_evidence" not in future_2028[0].metadata


def test_taiwan_official_history_fetch_is_bounded_and_uses_prior_month(
    monkeypatch,
) -> None:
    calls: list[str] = []

    def fake_fetch(
        self,
        symbol,
        venue,
        *,
        anchor_date,
        timeout_seconds=20.0,
    ):
        del timeout_seconds
        calls.append(anchor_date)
        if anchor_date == "2026-06-01":
            payload = {
                **TWSE_PRICE_HISTORY_PAYLOAD,
                "data": [TWSE_PRICE_HISTORY_PAYLOAD["data"][-1]],
            }
        else:
            payload = {
                **TWSE_PRICE_HISTORY_PAYLOAD,
                "date": "20260501",
                "data": [
                    ["115/05/29", "18,000,000", "16,900,000,000", "930.00", "945.00", "928.00", "940.00", "+5.00", "11,000", ""]
                ],
            }
        return payload, self.price_history_endpoint(
            symbol,
            venue,
            anchor_date=anchor_date,
        )

    monkeypatch.setattr(
        TaiwanOfficialMarketDatasetAdapter,
        "fetch_price_history_payload",
        fake_fetch,
    )
    records = TaiwanOfficialMarketDatasetAdapter(max_records=10).fetch_price_history_records(
        "2330.TWSE",
        "TWSE",
        anchor_date="2026-06-10",
        trace_id="trace-bounded-two-month-history",
        today_provider=lambda: "2026-06-10",
    )

    assert calls == ["2026-06-01", "2026-05-01"]
    assert {record.metadata["event_time"] for record in records} == {
        "2026-05-29",
        "2026-06-10",
    }


def test_taiwan_official_provider_owned_adapter_is_allowlisted_and_emits_both_venues() -> None:
    adapter = TaiwanOfficialMarketDatasetAdapter(max_records=10)
    connector = adapter.connector()
    tokens = set(provider_adapter_tokens())

    records = execute_provider_owned_adapter(
        connector=connector,
        fetch={
            "mode": "provider_owned_adapter",
            "adapter": "TaiwanOfficialMarketDatasetAdapter",
            "adapter_config": {"max_records": 10},
            "request": {
                "dataset": "tw_price_daily",
                "venues": ["TWSE", "TPEx"],
                "payloads": {
                    "TWSE": TWSE_PRICE_PAYLOAD,
                    "TPEx": TPEX_PRICE_PAYLOAD,
                },
            },
            "max_records": 10,
        },
        trace_id="trace-tw-official-provider-owned",
    )

    assert "TaiwanOfficialMarketDatasetAdapter" in tokens
    assert "TaiwanOfficialMarketDatasetAdapter.records_from_payload" in tokens
    assert [record.metadata["venue"] for record in records] == ["TWSE", "TPEx"]
    assert records[0].metadata["provider_owned_adapter"] == "TaiwanOfficialMarketDatasetAdapter.records_from_payload"
    assert records[0].metadata["normalized_row"]["symbol_canonical"] == "2330.TWSE"
    assert records[1].metadata["normalized_row"]["symbol_canonical"] == "3105.TPEX"


def test_bounded_official_refresh_prioritizes_active_symbols_before_global_cap(
    monkeypatch,
    tmp_path,
) -> None:
    monkeypatch.setenv("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS", "2330.TW,3105.TWO")
    adapter = TaiwanOfficialMarketDatasetAdapter(max_records=4)
    connector = adapter.connector()
    twse_payload = [
        {
            **TWSE_PRICE_PAYLOAD[0],
            "Code": f"{index:04d}",
            "Name": f"TWSE {index}",
        }
        for index in range(1, 105)
    ] + TWSE_PRICE_PAYLOAD
    tpex_payload = [
        {
            **TPEX_PRICE_PAYLOAD[0],
            "SecuritiesCompanyCode": f"{index:04d}",
            "CompanyName": f"TPEx {index}",
        }
        for index in range(4001, 4105)
    ] + TPEX_PRICE_PAYLOAD

    records = execute_provider_owned_adapter(
        connector=connector,
        fetch={
            "mode": "provider_owned_adapter",
            "adapter": "TaiwanOfficialMarketDatasetAdapter",
            "adapter_config": {"max_records": 4},
            "request": {
                "dataset": "tw_price_daily",
                "venues": ["TWSE", "TPEx"],
                "payloads": {"TWSE": twse_payload, "TPEx": tpex_payload},
                "history_payloads": {
                    "2330.TWSE": TWSE_PRICE_HISTORY_PAYLOAD,
                    "3105.TPEX": TPEX_PRICE_HISTORY_PAYLOAD,
                },
            },
            "max_records": 4,
        },
        trace_id="trace-active-symbol-priority",
    )

    assert [record.metadata["symbol_canonical"] for record in records] == [
        "2330.TWSE",
        "2330.TWSE",
        "3105.TPEX",
        "3105.TPEX",
    ]
    assert [record.metadata["event_time"] for record in records] == [
        "2026-06-09",
        "2026-06-10",
        "2026-06-09",
        "2026-06-10",
    ]
    snapshot_path = tmp_path / "latest-market-snapshots.jsonl"
    store = LatestMarketSnapshotStore(snapshot_path)
    result = store.append_normalized_records(
        records,
        ingest_run_id="ingest-active-symbol-history",
        observed_at="2026-06-10T08:00:00Z",
    )
    assert result["updated_snapshot_count"] == 2
    reloaded = LatestMarketSnapshotStore(snapshot_path)
    assert reloaded.get("2330.TW").closes == (950.0, 955.0)
    assert reloaded.get("3105.TWO").closes == (117.0, 118.5)
    assert {
        point.event_time for point in reloaded.get("2330.TW").points
    } == {"2026-06-09T00:00:00Z", "2026-06-10T00:00:00Z"}


def test_bounded_official_refresh_fails_when_active_symbols_exceed_cap(monkeypatch) -> None:
    monkeypatch.setenv("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS", "2330.TW,3105.TWO")

    with pytest.raises(SourceEvidenceError, match="cannot hold the minimum closes"):
        execute_provider_owned_adapter(
            connector=TaiwanOfficialMarketDatasetAdapter(max_records=1).connector(),
            fetch={
                "mode": "provider_owned_adapter",
                "adapter": "TaiwanOfficialMarketDatasetAdapter",
                "adapter_config": {"max_records": 1},
                "request": {
                    "dataset": "tw_price_daily",
                    "venues": ["TWSE", "TPEx"],
                    "payloads": {
                        "TWSE": TWSE_PRICE_PAYLOAD,
                        "TPEx": TPEX_PRICE_PAYLOAD,
                    },
                },
                "max_records": 1,
            },
            trace_id="trace-active-symbol-cap",
        )


def test_bounded_official_refresh_fails_closed_without_two_distinct_closes(
    monkeypatch,
) -> None:
    monkeypatch.setenv("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS", "2330.TW")
    one_day_history = {**TWSE_PRICE_HISTORY_PAYLOAD, "data": [TWSE_PRICE_HISTORY_PAYLOAD["data"][-1]]}

    with pytest.raises(SourceEvidenceError, match="distinct finite close history"):
        execute_provider_owned_adapter(
            connector=TaiwanOfficialMarketDatasetAdapter(max_records=2).connector(),
            fetch={
                "mode": "provider_owned_adapter",
                "adapter": "TaiwanOfficialMarketDatasetAdapter",
                "adapter_config": {"max_records": 2},
                "request": {
                    "dataset": "tw_price_daily",
                    "venues": ["TWSE"],
                    "payloads": {"TWSE": TWSE_PRICE_PAYLOAD},
                    "history_payloads": {"2330.TWSE": one_day_history},
                },
                "max_records": 2,
            },
            trace_id="trace-active-symbol-one-close",
        )


def test_taiwan_official_adapter_emits_chip_records_and_skips_archive_detail() -> None:
    adapter = TaiwanOfficialMarketDatasetAdapter(max_records=10)

    institutional = adapter.records_from_payload(
        "tw_institutional_flow",
        "TWSE",
        TWSE_INSTITUTIONAL_PAYLOAD,
        universe_tier="candidate_universe",
        trace_id="trace-inst",
    )
    tpex_institutional = adapter.records_from_payload(
        "tw_institutional_flow",
        "TPEx",
        TPEX_INSTITUTIONAL_PAYLOAD,
        universe_tier="core_universe",
        trace_id="trace-tpex-inst",
    )
    margin = adapter.records_from_payload(
        "tw_margin_short_balance",
        "TWSE",
        TWSE_MARGIN_PAYLOAD,
        trade_date="2026-06-10",
        trace_id="trace-margin",
    )
    lending = adapter.records_from_payload(
        "tw_securities_lending",
        "TPEx",
        TPEX_LENDING_PAYLOAD,
        trace_id="trace-lending",
    )
    day_trading = adapter.records_from_payload(
        "tw_day_trading",
        "TWSE",
        TWSE_DAY_TRADING_PAYLOAD,
        trace_id="trace-day-trading",
    )

    assert institutional[0].metadata["normalized_row"]["foreign_net"] == 15000
    assert institutional[0].metadata["normalized_row"]["total_net"] == 15250
    assert tpex_institutional[0].metadata["normalized_row"]["dealer_net"] == -500
    assert margin[0].metadata["normalized_row"]["margin_balance"] == 9055
    assert margin[0].metadata["normalized_row"]["short_balance"] == 305
    assert lending[0].metadata["normalized_row"]["sbl_short_available_volume"] == 11533671
    assert day_trading[0].metadata["normalized_row"]["short_then_buy_suspended"] is False

    archive_chip = adapter.records_from_payload(
        "tw_institutional_flow",
        "TWSE",
        TWSE_INSTITUTIONAL_PAYLOAD,
        universe_tier="archive_universe",
    )
    archive_price = adapter.records_from_payload(
        "tw_price_daily",
        "TWSE",
        TWSE_PRICE_PAYLOAD,
        universe_tier="archive_universe",
    )
    assert archive_chip == ()
    assert len(archive_price) == 1
    assert archive_price[0].metadata["universe_tier"] == "archive_universe"


def test_taiwan_official_scheduled_run_writes_watermark_and_health(tmp_path) -> None:
    adapter = TaiwanOfficialMarketDatasetAdapter()
    manager = IngestManager()
    manager.register_connector(adapter.connector())
    store = JsonlIngestScheduleStore(tmp_path / "schedule.jsonl")
    scheduler = IngestionScheduler(
        manager=manager,
        store=store,
        dead_letter_queue=DeadLetterQueue(tmp_path / "dlq.jsonl"),
    )
    records = adapter.records_from_payload("tw_price_daily", "TWSE", TWSE_PRICE_PAYLOAD)

    result = scheduler.run_once(
        connector_id=TW_OFFICIAL_CONNECTOR_ID,
        trace_id="trace-tw-official-scheduled",
        fetch_batch=lambda _watermark: IngestBatch(records=records, next_watermark="2026-06-10"),
    )
    health = adapter.source_health_from_result(result)

    assert result.watermark is not None
    assert result.watermark.value == "2026-06-10"
    assert store.get_watermark(TW_OFFICIAL_CONNECTOR_ID).value == "2026-06-10"
    assert health.source_id == TW_OFFICIAL_CONNECTOR_ID
    assert health.status == "ok"
    assert health.latest_watermark == "2026-06-10"
    assert health.row_count_last_run == 1
    assert health.schema_hash == "tw_taiwan_official_market.v1"


@pytest.mark.skipif(
    os.getenv("PANTHEON_TW_OFFICIAL_LIVE_SMOKE") != "1",
    reason="Set PANTHEON_TW_OFFICIAL_LIVE_SMOKE=1 to run read-only official TWSE/TPEx network smoke.",
)
def test_taiwan_official_live_read_only_smoke_for_one_twse_and_tpex_symbol(
    monkeypatch,
) -> None:
    monkeypatch.setenv("PANTHEON_EXTERNAL_EGRESS", "allowlist")
    monkeypatch.setenv(
        "PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS",
        "openapi.twse.com.tw,www.twse.com.tw,www.tpex.org.tw",
    )
    monkeypatch.setenv("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS", "2330.TW,3105.TWO")
    fetch_adapter = TaiwanOfficialMarketDatasetAdapter(max_records=4)
    twse_payload = fetch_adapter.fetch_payload("tw_price_daily", "TWSE")
    tpex_payload = fetch_adapter.fetch_payload("tw_price_daily", "TPEx")

    records = execute_provider_owned_adapter(
        connector=TaiwanOfficialMarketDatasetAdapter(max_records=4).connector(),
        fetch={
            "mode": "provider_owned_adapter",
            "adapter": "TaiwanOfficialMarketDatasetAdapter",
            "adapter_config": {"max_records": 4},
            "request": {
                "dataset": "tw_price_daily",
                "venues": ["TWSE", "TPEx"],
                "payloads": {"TWSE": twse_payload, "TPEx": tpex_payload},
            },
            "max_records": 4,
        },
        trace_id="live-active-symbol-history",
    )

    assert len(records) == 4
    for symbol in ("2330.TWSE", "3105.TPEX"):
        symbol_records = [
            record
            for record in records
            if record.metadata["symbol_canonical"] == symbol
        ]
        assert len(symbol_records) == 2
        assert len({record.metadata["event_time"] for record in symbol_records}) == 2
        assert all(
            str(record.source_id).startswith("tw-official:tw_price_daily:")
            for record in symbol_records
        )


def test_tdcc_shareholding_distribution_adapter_and_pit() -> None:
    from services.source_ingestion.connectors import (
        TDCC_SHAREHOLDING_CONNECTOR_ID,
        TDCC_SHAREHOLDING_SCHEMA_HASH,
        TdccShareholdingDistributionAdapter,
    )

    tdcc_payload = [
        {
            "資料日期": "2026-06-12",
            "證券代號": "2330",
            "持股分級": 15,
            "持股分級說明": "1,000,001以上",
            "人數": "1500",
            "股數": "20000000000",
            "占集保庫存數比例%": "77.12",
        },
        {
            "Date": "1150612",
            "Code": "2330",
            "HoldLevel": 1,
            "LevelDescription": "1-999",
            "PeopleCount": "800000",
            "Shares": "150000000",
            "Percentage": "0.58",
        },
    ]

    adapter = TdccShareholdingDistributionAdapter(max_records=10)
    records = adapter.records_from_payload(
        tdcc_payload,
        available_time="2026-06-12T19:00:00Z",
        trace_id="trace-tdcc-test",
    )

    assert len(records) == 2
    assert records[0].connector_id == TDCC_SHAREHOLDING_CONNECTOR_ID
    assert records[0].source_type == "market"
    assert records[0].metadata["source_class"] == "taiwan_chip"
    assert records[0].metadata["dataset"] == "tdcc_shareholding_distribution"
    assert records[0].metadata["schema_hash"] == TDCC_SHAREHOLDING_SCHEMA_HASH
    assert records[0].metadata["license_scope"] == "official_reference"
    assert records[0].metadata["available_time"] == "2026-06-12T19:00:00Z"

    row0 = records[0].metadata["normalized_row"]
    assert row0["symbol"] == "2330"
    assert row0["symbol_canonical"] == "2330.TWSE"
    assert row0["holder_level"] == 15
    assert row0["people_count"] == 1500
    assert row0["shares"] == 20000000000
    assert row0["percentage"] == 77.12

    row1 = records[1].metadata["normalized_row"]
    assert row1["date"] == "2026-06-12"
    assert row1["holder_level"] == 1
    assert row1["people_count"] == 800000

    # Test via execute_provider_owned_adapter
    dispatched = execute_provider_owned_adapter(
        connector=adapter.connector(),
        fetch={
            "adapter": "TdccShareholdingDistributionAdapter.records_from_payload",
            "request": {"payload": tdcc_payload, "trade_date": "2026-06-12"},
        },
        trace_id="trace-tdcc-dispatch",
    )
    assert len(dispatched) == 2


def test_taifex_derivatives_chip_adapter_and_pit() -> None:
    from services.source_ingestion.connectors import (
        TAIFEX_DERIVATIVES_CONNECTOR_ID,
        TAIFEX_FUTURES_CHIP_SCHEMA_HASH,
        TAIFEX_OPTIONS_CHIP_SCHEMA_HASH,
        TaifexDerivativesChipAdapter,
    )

    futures_payload = [
        {
            "日期": "2026-06-10",
            "契約名稱": "TX",
            "身份別": "foreign_investors",
            "多方交易口數": "15000",
            "空方交易口數": "12000",
            "多空交易口數淨額": "3000",
            "多方未平倉口數": "45000",
            "空方未平倉口數": "50000",
            "多空未平倉口數淨額": "-5000",
        }
    ]
    options_payload = [
        {
            "Date": "1150610",
            "Contract": "TXO",
            "買權成交量": "100000",
            "賣權成交量": "110000",
            "買權未平倉量": "150000",
            "賣權未平倉量": "180000",
            "買賣權未平倉量比率%": "120.00",
        }
    ]

    adapter = TaifexDerivativesChipAdapter(max_records=10)
    futures_records = adapter.records_from_payload(
        futures_payload,
        dataset="taifex_futures_chip",
        available_time="2026-06-10T16:30:00Z",
        trace_id="trace-taifex-fut",
    )
    options_records = adapter.records_from_payload(
        options_payload,
        dataset="taifex_options_chip",
        available_time="2026-06-10T16:30:00Z",
        trace_id="trace-taifex-opt",
    )

    assert len(futures_records) == 1
    assert futures_records[0].connector_id == TAIFEX_DERIVATIVES_CONNECTOR_ID
    assert futures_records[0].metadata["dataset"] == "taifex_futures_chip"
    assert futures_records[0].metadata["schema_hash"] == TAIFEX_FUTURES_CHIP_SCHEMA_HASH
    fut_row = futures_records[0].metadata["normalized_row"]
    assert fut_row["contract"] == "TX"
    assert fut_row["participant_group"] == "foreign_investors"
    assert fut_row["net_volume"] == 3000
    assert fut_row["net_open_interest"] == -5000

    assert len(options_records) == 1
    assert options_records[0].metadata["dataset"] == "taifex_options_chip"
    assert options_records[0].metadata["schema_hash"] == TAIFEX_OPTIONS_CHIP_SCHEMA_HASH
    opt_row = options_records[0].metadata["normalized_row"]
    assert opt_row["date"] == "2026-06-10"
    assert opt_row["put_call_ratio"] == 120.00
    assert opt_row["call_volume"] == 100000
    assert opt_row["put_volume"] == 110000

    # Test via execute_provider_owned_adapter
    dispatched_fut = execute_provider_owned_adapter(
        connector=adapter.connector(),
        fetch={
            "adapter": "TaifexDerivativesChipAdapter.records_from_payload",
            "request": {"payload": futures_payload, "dataset": "taifex_futures_chip"},
        },
        trace_id="trace-taifex-dispatch",
    )
    assert len(dispatched_fut) == 1


def test_tdcc_correction_republication_and_backfill_windows(tmp_path) -> None:
    """Validate TDCC weekly watermark progression, backfill windows, and restatement handling."""
    from services.source_ingestion.connectors import (
        TDCC_SHAREHOLDING_CONNECTOR_ID,
        TdccShareholdingDistributionAdapter,
    )

    adapter = TdccShareholdingDistributionAdapter(max_records=50)

    # 1. Backfill window generation
    weeks = adapter.generate_backfill_weeks("2026-05-01", "2026-05-31")
    assert len(weeks) == 5  # May 1, May 8, May 15, May 22, May 29 (all Fridays in May 2026)
    assert weeks[0] == "2026-05-01"
    assert weeks[-1] == "2026-05-29"

    # 2. Multi-tier level distribution (1 to 15)
    tiers_payload = [
        {"Date": "2026-06-12", "Code": "2330", "HoldLevel": i, "PeopleCount": 100 * (16 - i), "Shares": 1000000 * i, "Percentage": float(i)}
        for i in range(1, 16)
    ]
    records = adapter.records_from_payload(tiers_payload, available_time="2026-06-12T19:00:00Z")
    assert len(records) == 15
    assert records[0].metadata["normalized_row"]["holder_level"] == 1
    assert records[14].metadata["normalized_row"]["holder_level"] == 15

    # 3. Correction / restatement handling
    corrected_payload = [
        {"Date": "2026-06-12", "Code": "2330", "HoldLevel": 15, "PeopleCount": 1520, "Shares": 20100000000, "Percentage": 77.50, "is_correction": True}
    ]
    corr_records = adapter.records_from_payload(
        corrected_payload,
        is_correction=True,
        correction_reason="TDCC official restatement",
        available_time="2026-06-13T10:00:00Z",
    )
    assert len(corr_records) == 1
    assert corr_records[0].metadata["is_correction"] is True
    assert corr_records[0].metadata["correction_reason"] == "TDCC official restatement"
    assert corr_records[0].metadata["available_time"] == "2026-06-13T10:00:00Z"

    # 4. Scheduled ingestion watermark progression
    manager = IngestManager()
    manager.register_connector(adapter.connector())
    store = JsonlIngestScheduleStore(tmp_path / "schedule.jsonl")
    scheduler = IngestionScheduler(
        manager=manager,
        store=store,
        dead_letter_queue=DeadLetterQueue(tmp_path / "dlq.jsonl"),
    )
    result = scheduler.run_once(
        connector_id=TDCC_SHAREHOLDING_CONNECTOR_ID,
        trace_id="trace-tdcc-watermark",
        fetch_batch=lambda _watermark: IngestBatch(records=records, next_watermark="2026-06-12"),
    )
    assert result.watermark is not None
    assert result.watermark.value == "2026-06-12"
    assert store.get_watermark(TDCC_SHAREHOLDING_CONNECTOR_ID).value == "2026-06-12"


def test_taifex_contract_roll_and_calendar_policy(tmp_path) -> None:
    """Validate TAIFEX calendar settlement (3rd Wednesday roll) and daily watermark progression."""
    from services.source_ingestion.connectors import (
        TAIFEX_DERIVATIVES_CONNECTOR_ID,
        TaifexDerivativesChipAdapter,
    )

    adapter = TaifexDerivativesChipAdapter(max_records=10)

    # 1. 3rd Wednesday settlement detection for June 2026 (June 1 = Monday; Wednesdays: June 3 (1st), 10 (2nd), 17 (3rd), 24 (4th))
    assert adapter.is_contract_roll_day("2026-06-17") is True
    assert adapter.is_contract_roll_day("2026-06-10") is False
    assert adapter.is_contract_roll_day("2026-06-24") is False
    assert adapter.is_contract_roll_day("2026-06-18") is False

    # 2. Front-month contract resolution
    assert adapter.resolve_front_month_contract("2026-06-10", "TX") == "TX202606"
    assert adapter.resolve_front_month_contract("2026-06-17", "TX") == "TX202606"
    assert adapter.resolve_front_month_contract("2026-06-18", "TX") == "TX202607"

    # 3. Payload normalization with contract roll flag
    roll_payload = [
        {"Date": "2026-06-17", "Contract": "TX", "ParticipantGroup": "dealers", "LongVolume": 5000, "ShortVolume": 4000, "LongOpenInterest": 10000, "ShortOpenInterest": 8000}
    ]
    roll_records = adapter.records_from_payload(roll_payload, available_time="2026-06-17T16:30:00Z")
    assert len(roll_records) == 1
    assert roll_records[0].metadata["contract_roll_day"] is True
    assert roll_records[0].metadata["front_month_contract"] == "TX202606"

    # 4. Scheduled ingestion daily watermark progression
    manager = IngestManager()
    manager.register_connector(adapter.connector())
    store = JsonlIngestScheduleStore(tmp_path / "schedule.jsonl")
    scheduler = IngestionScheduler(
        manager=manager,
        store=store,
        dead_letter_queue=DeadLetterQueue(tmp_path / "dlq.jsonl"),
    )
    result = scheduler.run_once(
        connector_id=TAIFEX_DERIVATIVES_CONNECTOR_ID,
        trace_id="trace-taifex-watermark",
        fetch_batch=lambda _watermark: IngestBatch(records=roll_records, next_watermark="2026-06-17"),
    )
    assert result.watermark is not None
    assert result.watermark.value == "2026-06-17"
    assert store.get_watermark(TAIFEX_DERIVATIVES_CONNECTOR_ID).value == "2026-06-17"


def test_tdcc_and_taifex_evidence_and_search_canary_readback(tmp_path, monkeypatch) -> None:
    """Validate durable source->evidence->search canary readback for TDCC and TAIFEX."""
    from pathlib import Path
    from services.knowledge.evidence import (
        EvidenceBundleBuilder,
        EvidenceItem,
        InMemoryEvidenceRepository,
        JsonlEvidenceRepository,
    )
    monkeypatch.setenv("PANTHEON_SEARCH_BACKEND", "jsonl")  # explicit non-production fallback
    from services.search.main import create_app as create_search_app
    from services.source_ingestion.connectors import (
        TaifexDerivativesChipAdapter,
        TdccShareholdingDistributionAdapter,
    )
    from fastapi.testclient import TestClient

    # 1. Generate normalized records
    tdcc_adapter = TdccShareholdingDistributionAdapter()
    taifex_adapter = TaifexDerivativesChipAdapter()

    tdcc_records = tdcc_adapter.records_from_payload(
        [{"Date": "2026-06-12", "Code": "2330", "HoldLevel": 15, "PeopleCount": 1500, "Shares": 20000000000, "Percentage": 77.12}],
        available_time="2026-06-12T19:00:00Z",
    )
    taifex_records = taifex_adapter.records_from_payload(
        [{"Date": "2026-06-10", "Contract": "TX", "ParticipantGroup": "foreign_investors", "LongVolume": 15000, "ShortVolume": 12000, "LongOpenInterest": 45000, "ShortOpenInterest": 50000}],
        dataset="taifex_futures_chip",
        available_time="2026-06-10T16:30:00Z",
    )

    # 2. Build Evidence Bundles and persist to durable evidence store
    evidence_path = Path(tmp_path) / "source_evidence.jsonl"
    repo = JsonlEvidenceRepository(evidence_path)
    builder = EvidenceBundleBuilder(repo)

    tdcc_item = EvidenceItem(
        evidence_item_id="evi-tdcc-2330-w24",
        source_id=tdcc_records[0].source_id,
        item_type="shareholding_distribution",
        content_ref=tdcc_records[0].content_ref,
        citation_label="TDCC Shareholding 2330 Level 15 2026-06-12",
        body="TDCC 2330 Level 15 top shareholders control 77.12% with 20000000000 shares.",
        event_time="2026-06-12T00:00:00Z",
        available_time="2026-06-12T19:00:00Z",
        confidence=1.0,
        access_scope=("research",),
        metadata={"entitlement_tags": ["official_reference"]},
    )
    tdcc_bundle = builder.build_bundle(
        source_records=[tdcc_records[0]],
        evidence_items=[tdcc_item],
        summary="TDCC official shareholding distribution for 2330",
        created_by="source-ingest",
        evidence_bundle_id="evbundle-tdcc-2330-001",
    )
    builder.build_knowledge_object(
        knowledge_object_id="kobj-tdcc-2330-001",
        source_record=tdcc_records[0],
        evidence_item=tdcc_item,
        evidence_bundle=tdcc_bundle,
        title=tdcc_records[0].title,
        text=tdcc_item.body,
        source_type="market",
        keywords=["TDCC", "2330", "shareholding", "top shareholders"],
    )

    taifex_item = EvidenceItem(
        evidence_item_id="evi-taifex-tx-001",
        source_id=taifex_records[0].source_id,
        item_type="derivatives_chip_flow",
        content_ref=taifex_records[0].content_ref,
        citation_label="TAIFEX TX Foreign Investors 2026-06-10",
        body="TAIFEX TX foreign investors net open interest -5000 contracts on 2026-06-10.",
        event_time="2026-06-10T00:00:00Z",
        available_time="2026-06-10T16:30:00Z",
        confidence=1.0,
        access_scope=("research",),
        metadata={"entitlement_tags": ["official_reference"]},
    )
    taifex_bundle = builder.build_bundle(
        source_records=[taifex_records[0]],
        evidence_items=[taifex_item],
        summary="TAIFEX official derivatives chip context for TX",
        created_by="source-ingest",
        evidence_bundle_id="evbundle-taifex-tx-001",
    )
    builder.build_knowledge_object(
        knowledge_object_id="kobj-taifex-tx-001",
        source_record=taifex_records[0],
        evidence_item=taifex_item,
        evidence_bundle=taifex_bundle,
        title=taifex_records[0].title,
        text=taifex_item.body,
        source_type="market",
        keywords=["TAIFEX", "TX", "foreign investors", "open interest"],
    )

    # 3. Trigger Search Index refresh and execute SearchGateway query
    search_app = create_search_app(
        index_store_path=Path(tmp_path) / "search-index.jsonl",
        evidence_store_path=evidence_path,
        materialize_store_path=Path(tmp_path) / "search-materialize.jsonl",
        pipeline_store_path=Path(tmp_path) / "search-pipeline.jsonl",
        freshness_sla_seconds=60,
    )
    search_client = TestClient(search_app)

    refresh_resp = search_client.post("/api/search/index/refresh", json={"triggered_by": "canary_test"})
    assert refresh_resp.status_code == 200

    # Query TDCC (denied without entitlement, permitted with Source-defined official_reference right)
    tdcc_denied = search_client.post(
        "/api/search/query",
        json={
            "request_id": "req-tdcc-canary-denied",
            "query": "TDCC shareholding top shareholders",
            "persona_id": "operator-workbench",
            "workspace_id": "research-workbench",
            "source_types": ["market"],
            "access_context": {
                "persona_id": "operator-workbench",
                "workspace_id": "research-workbench",
                "environment": "paper",
                "access_scopes": ["research"],
                "license_scopes": ["official_reference"],
            },
            "top_k": 5,
        },
    )
    assert tdcc_denied.status_code == 200
    assert tdcc_denied.json()["results"] == []
    assert tdcc_denied.json()["rejected_by_reason"].get("entitlement", 0) >= 1

    tdcc_query = search_client.post(
        "/api/search/query",
        json={
            "request_id": "req-tdcc-canary",
            "query": "TDCC shareholding top shareholders",
            "persona_id": "operator-workbench",
            "workspace_id": "research-workbench",
            "source_types": ["market"],
            "access_context": {
                "persona_id": "operator-workbench",
                "workspace_id": "research-workbench",
                "environment": "paper",
                "access_scopes": ["research"],
                "license_scopes": ["official_reference"],
                "entitlements": ["official_reference"],
            },
            "top_k": 5,
        },
    )
    assert tdcc_query.status_code == 200
    tdcc_res = tdcc_query.json()
    assert tdcc_res["index_adapter"]["adapter_state"] == "durable"
    assert len(tdcc_res["results"]) >= 1
    assert any("2330" in str(r.get("citations", [])) or "TDCC" in str(r.get("citations", [])) for r in tdcc_res["results"])

    # Query TAIFEX (denied without entitlement, permitted with Source-defined official_reference right)
    taifex_denied = search_client.post(
        "/api/search/query",
        json={
            "request_id": "req-taifex-canary-denied",
            "query": "TAIFEX foreign investors open interest",
            "persona_id": "operator-workbench",
            "workspace_id": "research-workbench",
            "source_types": ["market"],
            "access_context": {
                "persona_id": "operator-workbench",
                "workspace_id": "research-workbench",
                "environment": "paper",
                "access_scopes": ["research"],
                "license_scopes": ["official_reference"],
            },
            "top_k": 5,
        },
    )
    assert taifex_denied.status_code == 200
    assert taifex_denied.json()["results"] == []
    assert taifex_denied.json()["rejected_by_reason"].get("entitlement", 0) >= 1

    taifex_query = search_client.post(
        "/api/search/query",
        json={
            "request_id": "req-taifex-canary",
            "query": "TAIFEX foreign investors open interest",
            "persona_id": "operator-workbench",
            "workspace_id": "research-workbench",
            "source_types": ["market"],
            "access_context": {
                "persona_id": "operator-workbench",
                "workspace_id": "research-workbench",
                "environment": "paper",
                "access_scopes": ["research"],
                "license_scopes": ["official_reference"],
                "entitlements": ["official_reference"],
            },
            "top_k": 5,
        },
    )
    assert taifex_query.status_code == 200
    taifex_res = taifex_query.json()
    assert taifex_res["index_adapter"]["adapter_state"] == "durable"
    assert len(taifex_res["results"]) >= 1
    assert any("TAIFEX" in str(r.get("citations", [])) or "foreign" in str(r.get("citations", [])) for r in taifex_res["results"])


def test_tw_history_trading_days_resolution_and_month_derivation(monkeypatch) -> None:
    from services.source_ingestion.connectors.taiwan_official import (
        derive_tw_history_max_months,
        resolve_tw_history_trading_days,
    )

    monkeypatch.delenv("SOURCE_INGEST_TW_HISTORY_TRADING_DAYS", raising=False)
    assert resolve_tw_history_trading_days() == 40
    assert resolve_tw_history_trading_days(30) == 30
    assert resolve_tw_history_trading_days("45") == 45
    assert resolve_tw_history_trading_days(-5) == 40
    assert resolve_tw_history_trading_days("invalid") == 40

    monkeypatch.setenv("SOURCE_INGEST_TW_HISTORY_TRADING_DAYS", "50")
    assert resolve_tw_history_trading_days() == 50
    assert resolve_tw_history_trading_days(25) == 25

    # Month derivation bounds
    assert derive_tw_history_max_months(1) == 2
    assert derive_tw_history_max_months(2) == 2
    assert derive_tw_history_max_months(30) == 3
    assert derive_tw_history_max_months(40) == 4
    assert derive_tw_history_max_months(60) == 5
    assert derive_tw_history_max_months(200) == 12


def test_tw_official_egress_allowlist_contains_twse_web_host() -> None:
    """Guard test: official connector allowlist no longer contains www.twse.com.tw."""
    from services.source_ingestion.connector_definitions import get_connector_definition

    definition = get_connector_definition("tw-twse-tpex-official-market")
    assert "www.twse.com.tw" not in definition.allowed_host_patterns
    assert set(definition.allowed_host_patterns) == {"openapi.twse.com.tw", "www.tpex.org.tw"}


def test_tw_official_egress_allowlist_excludes_twse_web_host() -> None:
    test_tw_official_egress_allowlist_contains_twse_web_host()


def test_tw_official_records_and_rows_guarantee_aware_available_time() -> None:
    import re
    from services.source_ingestion.connectors.taiwan_official import _tw_price_available_time

    aware_pattern = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$")

    # Direct helper normalization
    assert _tw_price_available_time("2026-06-10", "2026-06-10") == "2026-06-10T14:30:00+08:00"
    assert _tw_price_available_time(None, "115/06/10") == "2026-06-10T14:30:00+08:00"
    assert _tw_price_available_time("2026-06-10T14:30:00+08:00", "2026-06-10") == "2026-06-10T14:30:00+08:00"
    assert aware_pattern.match(_tw_price_available_time("2026-06-10", "2026-06-10"))

    # Adapter records guarantee aware available_time on metadata and normalized_row
    adapter = TaiwanOfficialMarketDatasetAdapter(max_records=10)
    records = adapter.records_from_price_history_payload(
        "2330.TWSE",
        "TWSE",
        TWSE_PRICE_HISTORY_PAYLOAD,
        available_time="2026-06-10",
    )
    assert len(records) == 2
    for record in records:
        avail = record.metadata.get("available_time")
        assert avail is not None
        assert aware_pattern.match(avail), f"available_time is not aware: {avail}"
        assert not re.match(r"^\d{4}-\d{2}-\d{2}$", avail), "available_time must not be a bare date"
        row = record.metadata.get("normalized_row")
        assert isinstance(row, dict)
        row_avail = row.get("available_time")
        assert aware_pattern.match(row_avail), f"row.available_time is not aware: {row_avail}"
        assert not re.match(r"^\d{4}-\d{2}-\d{2}$", row_avail), "row.available_time must not be a bare date"


def test_bounded_official_refresh_unions_active_paper_and_history_symbols(monkeypatch) -> None:
    monkeypatch.setenv("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS", "2330.TW")
    monkeypatch.setenv("SOURCE_INGEST_TW_HISTORY_SYMBOLS", "2317.TW")

    adapter = TaiwanOfficialMarketDatasetAdapter(max_records=10)
    connector = adapter.connector()

    twse_today = [
        {
            "Date": "1150610",
            "Code": "2330",
            "Name": "台積電",
            "TradeVolume": "30000000",
            "TradeValue": "28500000000",
            "OpeningPrice": "950.00",
            "HighestPrice": "960.00",
            "LowestPrice": "945.00",
            "ClosingPrice": "955.00",
            "Change": "+5.00",
            "Transaction": "18000",
        },
        {
            "Date": "1150610",
            "Code": "2317",
            "Name": "鴻海",
            "TradeVolume": "25000000",
            "TradeValue": "5000000000",
            "OpeningPrice": "200.00",
            "HighestPrice": "205.00",
            "LowestPrice": "198.00",
            "ClosingPrice": "202.00",
            "Change": "+2.00",
            "Transaction": "12000",
        },
    ]

    twse_2317_history = {
        "stat": "OK",
        "date": "20260610",
        "title": "115年06月 2317 鴻海 各日成交資訊",
        "fields": TWSE_PRICE_HISTORY_PAYLOAD["fields"],
        "data": [
            ["115/06/09", "15,000,000", "3,000,000,000", "198.00", "201.00", "197.00", "200.00", "+1.00", "10,000", ""],
            ["115/06/10", "25,000,000", "5,000,000,000", "200.00", "205.00", "198.00", "202.00", "+2.00", "12,000", ""],
        ],
    }

    records = execute_provider_owned_adapter(
        connector=connector,
        fetch={
            "mode": "provider_owned_adapter",
            "adapter": "TaiwanOfficialMarketDatasetAdapter",
            "adapter_config": {"max_records": 10},
            "request": {
                "dataset": "tw_price_daily",
                "venues": ["TWSE"],
                "payloads": {"TWSE": twse_today},
                "history_payloads": {
                    "2330.TWSE": TWSE_PRICE_HISTORY_PAYLOAD,
                    "2317.TWSE": twse_2317_history,
                },
            },
            "max_records": 10,
        },
        trace_id="trace-union-symbols",
    )

    symbols = {record.metadata["symbol_canonical"] for record in records}
    assert symbols == {"2330.TWSE", "2317.TWSE"}
    assert len([r for r in records if r.metadata["symbol_canonical"] == "2330.TWSE"]) == 2
    assert len([r for r in records if r.metadata["symbol_canonical"] == "2317.TWSE"]) == 2


def test_bounded_official_refresh_retains_configured_history_depth(monkeypatch) -> None:
    import re
    aware_pattern = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$")

    monkeypatch.setenv("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS", "2330.TW")
    monkeypatch.delenv("SOURCE_INGEST_TW_HISTORY_SYMBOLS", raising=False)

    adapter = TaiwanOfficialMarketDatasetAdapter(max_records=100)
    connector = adapter.connector()

    # Generate 45 trading days across two months: May (22 days) and June (23 days)
    may_data = [
        [f"115/05/{day:02d}", "10,000,000", "9,000,000,000", "900.00", "920.00", "890.00", f"{900.0 + day:.2f}", "+1.00", "8,000", ""]
        for day in range(1, 23)
    ]
    june_data = [
        [f"115/06/{day:02d}", "10,000,000", "9,000,000,000", "920.00", "940.00", "910.00", f"{920.0 + day:.2f}", "+1.00", "8,000", ""]
        for day in range(1, 24)
    ]
    all_history_data = may_data + june_data  # 45 distinct trading days

    multi_month_history = {
        "stat": "OK",
        "date": "20260623",
        "title": "115年06月 2330 台積電 各日成交資訊",
        "fields": TWSE_PRICE_HISTORY_PAYLOAD["fields"],
        "data": all_history_data,
    }

    twse_today = [
        {
            "Date": "1150623",
            "Code": "2330",
            "Name": "台積電",
            "TradeVolume": "10000000",
            "TradeValue": "9000000000",
            "OpeningPrice": "920.00",
            "HighestPrice": "940.00",
            "LowestPrice": "910.00",
            "ClosingPrice": "943.00",
            "Change": "+1.00",
            "Transaction": "8000",
        }
    ]

    records = execute_provider_owned_adapter(
        connector=connector,
        fetch={
            "mode": "provider_owned_adapter",
            "adapter": "TaiwanOfficialMarketDatasetAdapter",
            "adapter_config": {"max_records": 100},
            "request": {
                "dataset": "tw_price_daily",
                "venues": ["TWSE"],
                "payloads": {"TWSE": twse_today},
                "history_payloads": {
                    "2330.TWSE": multi_month_history,
                },
                "history_trading_days": 40,
            },
            "max_records": 100,
        },
        trace_id="trace-depth-40",
    )

    # 40 distinct closes retained (instead of previous 2)
    assert len(records) == 40
    distinct_dates = [record.metadata["event_time"] for record in records]
    assert len(set(distinct_dates)) == 40
    # Chronologically sorted
    assert distinct_dates == sorted(distinct_dates)

    # Every record guarantees finite positive close and aware available_time
    for record in records:
        assert record.metadata["symbol_canonical"] == "2330.TWSE"
        norm = record.metadata["normalized_row"]
        assert isinstance(norm["close"], (int, float)) and norm["close"] > 0
        assert aware_pattern.match(record.metadata["available_time"])
        assert aware_pattern.match(norm["available_time"])
        assert not re.match(r"^\d{4}-\d{2}-\d{2}$", record.metadata["available_time"])



def _incident_20261102_request(max_records: int) -> dict:
    """2026-11-02 hosted shape: three TWSE priority symbols, 40-day history, many daily-all rows."""
    fields = TWSE_PRICE_HISTORY_PAYLOAD["fields"]

    def history(code: str, name: str) -> dict:
        rows = [
            [f"115/05/{day:02d}", "1,000", "1,000", "10.00", "11.00", "9.00", f"{10.0 + day / 100:.2f}", "+0.01", "10", ""]
            for day in range(1, 23)
        ] + [
            [f"115/06/{day:02d}", "1,000", "1,000", "10.00", "11.00", "9.00", f"{11.0 + day / 100:.2f}", "+0.01", "10", ""]
            for day in range(1, 24)
        ]
        return {"stat": "OK", "date": "20260623", "title": f"115年06月 {code} {name} 各日成交資訊", "fields": fields, "data": rows}

    def daily(code: str) -> dict:
        return {
            "Date": "1150623",
            "Code": code,
            "Name": code,
            "TradeVolume": "1000",
            "TradeValue": "1000",
            "OpeningPrice": "10.00",
            "HighestPrice": "11.00",
            "LowestPrice": "9.00",
            "ClosingPrice": "11.23",
            "Change": "+0.01",
            "Transaction": "10",
        }

    codes = ("2330", "2317", "0050")
    return {
        "dataset": "tw_price_daily",
        "venues": ["TWSE"],
        "payloads": {"TWSE": [daily(code) for code in codes] + [daily(f"{index:04d}") for index in range(1101, 1201)]},
        "history_payloads": {f"{code}.TWSE": history(code, code) for code in codes},
        "history_trading_days": 40,
        "max_records": max_records,
    }


def test_bounded_official_refresh_keeps_newest_dates_for_every_priority_symbol_under_hosted_limit(monkeypatch) -> None:
    """Hosted fetch.max_records=100: before the fix 2330=40, 2317=40, 0050=20 (oldest rows only)."""
    monkeypatch.setenv("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS", "2330.TWSE,2317.TWSE,0050.TWSE")
    monkeypatch.delenv("SOURCE_INGEST_TW_HISTORY_SYMBOLS", raising=False)
    request = _incident_20261102_request(100)

    records = execute_provider_owned_adapter(
        connector=TaiwanOfficialMarketDatasetAdapter(max_records=100).connector(),
        fetch={
            "mode": "provider_owned_adapter",
            "adapter": "TaiwanOfficialMarketDatasetAdapter",
            "adapter_config": {"max_records": 100},
            "request": request,
            "max_records": 100,
        },
        trace_id="trace-20261102-three-priority",
    )

    assert len(records) == 100
    for symbol in ("2330.TWSE", "2317.TWSE", "0050.TWSE"):
        times = [r.metadata["event_time"] for r in records if r.metadata["symbol_canonical"] == symbol]
        assert len(times) == 33, symbol
        assert times == sorted(times)
        assert times[-1] == "2026-06-23", symbol
    assert {r.metadata["symbol_canonical"] for r in records[:99]} == {"2330.TWSE", "2317.TWSE", "0050.TWSE"}


def test_bounded_official_refresh_fails_before_fetch_when_budget_cannot_hold_priority_history(monkeypatch) -> None:
    monkeypatch.setenv("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS", "2330.TWSE,2317.TWSE,0050.TWSE")
    monkeypatch.delenv("SOURCE_INGEST_TW_HISTORY_SYMBOLS", raising=False)

    def forbidden_fetch(*args, **kwargs):
        raise AssertionError("provider fetch must not run when the record budget is too small")

    monkeypatch.setattr(TaiwanOfficialMarketDatasetAdapter, "fetch_payload", forbidden_fetch)
    monkeypatch.setattr(TaiwanOfficialMarketDatasetAdapter, "fetch_price_history_records", forbidden_fetch)
    request = _incident_20261102_request(5)
    del request["payloads"]
    del request["history_payloads"]

    with pytest.raises(SourceEvidenceError) as excinfo:
        execute_provider_owned_adapter(
            connector=TaiwanOfficialMarketDatasetAdapter(max_records=5).connector(),
            fetch={
                "mode": "provider_owned_adapter",
                "adapter": "TaiwanOfficialMarketDatasetAdapter",
                "adapter_config": {"max_records": 5},
                "request": request,
                "max_records": 5,
            },
            trace_id="trace-20261102-budget",
        )
    message = str(excinfo.value)
    assert "2330.TWSE,2317.TWSE,0050.TWSE" in message
    assert "required=6" in message
    assert "allowed=5" in message


def _two_venue_cash_request(venues, *, tpex_codes=("3105",), max_records=100):
    request = _incident_20261102_request(max_records)
    request["venues"] = list(venues)
    request["payloads"]["TPEx"] = [
        {**TPEX_PRICE_PAYLOAD[0], "Date": "1150623", "SecuritiesCompanyCode": code}
        for code in tpex_codes
    ]
    return request


def _execute_cash_request(request):
    return execute_provider_owned_adapter(
        connector=TaiwanOfficialMarketDatasetAdapter(max_records=100).connector(),
        fetch={
            "adapter": "TaiwanOfficialMarketDatasetAdapter",
            "adapter_config": {"max_records": 100},
            "request": request,
            "max_records": request["max_records"],
        },
        trace_id="trace-two-venue-cash",
    )


@pytest.fixture
def cash_priorities(monkeypatch):
    monkeypatch.setenv("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS", "2330.TWSE,2317.TWSE,0050.TWSE")
    monkeypatch.delenv("SOURCE_INGEST_TW_HISTORY_SYMBOLS", raising=False)

    def forbidden_fetch(*args, **kwargs):
        raise AssertionError("cash replay must use supplied payloads only")

    monkeypatch.setattr(TaiwanOfficialMarketDatasetAdapter, "fetch_payload", forbidden_fetch)
    monkeypatch.setattr(TaiwanOfficialMarketDatasetAdapter, "fetch_price_history_records", forbidden_fetch)


@pytest.mark.parametrize("venues", [("TWSE", "TPEx"), ("TPEx", "TWSE")])
@pytest.mark.parametrize("history_days", [40, 32])
def test_bounded_cash_preserves_scarce_second_venue_and_priority_history(cash_priorities, venues, history_days):
    request = _two_venue_cash_request(venues)
    request["history_trading_days"] = history_days
    records = _execute_cash_request(request)
    assert len(records) == 100
    assert {r.metadata["venue"] for r in records} == {"TWSE", "TPEx"}
    assert sum(r.metadata["symbol_canonical"] == "3105.TPEX" for r in records) == 1
    for symbol in ("2330.TWSE", "2317.TWSE", "0050.TWSE"):
        times = [r.metadata["event_time"] for r in records if r.metadata["symbol_canonical"] == symbol]
        assert len(times) == min(history_days, 33)
        assert times == sorted(set(times))
        assert times[-1] == "2026-06-23"
    for record in records:
        row = record.metadata["normalized_row"]
        assert record.source_id.startswith(f"tw-official:tw_price_daily:{row['venue']}:")
        assert row["date"] == record.metadata["event_time"]


@pytest.mark.parametrize("venues", [("TWSE", "TPEx"), ("TPEx", "TWSE")])
def test_bounded_cash_exact_requested_rows_reconcile_provisional_closes(cash_priorities, tmp_path, venues):
    from services.source_ingestion.tests.test_tw_close_reconcile import (
        DAILY_QUOTES_URL, MI_INDEX_URL, _collector_records, _row,
    )

    # The three TPEx symbols are the original hosted pending readback, behind
    # >100 unrelated daily rows. They must survive both the per-venue and shared
    # limits; selecting an arbitrary TPEx ticker would not reconcile them.
    desired = ("4563.TPEX", "6488.TPEX", "8069.TPEX")
    tracked = ("2330.TWSE", "2317.TWSE", "0050.TWSE", *desired)
    request = _two_venue_cash_request(venues, tpex_codes=(*map(str, range(4001, 4105)), "4563", "6488", "8069"))
    request["symbols"] = ["4563.TWO", "6488.TPEX", "8069.TWO"]
    store = LatestMarketSnapshotStore(tmp_path / "latest-market-snapshots.jsonl")
    for symbol in tracked:
        venue = symbol.rsplit(".", 1)[1]
        provisional = _collector_records(
            tmp_path,
            [{**_row("2026-06-23", 999.0, url=MI_INDEX_URL if venue == "TWSE" else DAILY_QUOTES_URL),
              "symbol": symbol.rsplit(".", 1)[0], "exchange": venue}],
            source_id=f"collector-tw-{'twse' if venue == 'TWSE' else 'tpex'}-price-history",
        )
        store.append_normalized_records(provisional, ingest_run_id=f"collector-{symbol}", observed_at="2026-06-23T07:00:00Z")
        assert store.get(symbol).closes[-1] == 999.0
        assert store.get(symbol).lineage["collector_close"]

    records = _execute_cash_request(request)
    assert len(records) == 100
    assert set(desired) <= {r.metadata["symbol_canonical"] for r in records}
    for symbol in tracked[:3]:
        times = [r.metadata["event_time"] for r in records if r.metadata["symbol_canonical"] == symbol]
        assert len(times) == 32 and times[-1] == "2026-06-23"
        assert times == sorted(set(times))
    store.append_normalized_records(records, ingest_run_id="next-morning-official", observed_at="2026-06-24T01:00:00Z")
    # Reopen the actual snapshot journal owner, including the retained comparison.
    reloaded = LatestMarketSnapshotStore(store.path)
    for symbol in tracked:
        snap = reloaded.get(symbol)
        assert snap.closes[-1] == (118.5 if symbol in desired else 11.23)
        assert not snap.lineage.get("collector_close")
        comparison = snap.to_public_dict()["close_reconciliation"]
        assert comparison["compared"] == comparison["mismatched"] == 1
        mismatch = comparison["mismatches"][0]
        assert mismatch["trade_date"] == "2026-06-23" and mismatch["kept"] == "official"
        assert mismatch["collector_source_id"] == f"collector-tw-{'tpex' if symbol in desired else 'twse'}-price-history"
        assert len(mismatch["bundle_sha256"]) == 64


def test_bounded_cash_missing_venue_does_not_reconcile_or_claim_coverage(cash_priorities, tmp_path):
    from services.source_ingestion.tests.test_tw_close_reconcile import DAILY_QUOTES_URL, _collector_records, _row

    request = _two_venue_cash_request(("TWSE", "TPEx"), tpex_codes=())
    store = LatestMarketSnapshotStore(tmp_path / "latest-market-snapshots.jsonl")
    provisional = _collector_records(
        tmp_path, [{**_row("2026-06-23", 999.0, url=DAILY_QUOTES_URL), "symbol": "6488", "exchange": "TPEX"}],
        source_id="collector-tw-tpex-price-history",
    )
    store.append_normalized_records(provisional, ingest_run_id="collector", observed_at="2026-06-23T07:00:00Z")
    records = _execute_cash_request(request)
    assert len(records) == 100 and {r.metadata["venue"] for r in records} == {"TWSE"}
    store.append_normalized_records(records, ingest_run_id="official", observed_at="2026-06-24T01:00:00Z")
    snap = LatestMarketSnapshotStore(store.path).get("6488.TPEX")
    assert snap.closes[-1] == 999.0 and snap.lineage["collector_close"]
    assert not snap.close_reconciliation
    request["symbols"] = ["6488.TPEX"]
    with pytest.raises(SourceEvidenceError, match="requested Taiwan daily symbols: 6488.TPEX"):
        _execute_cash_request(request)


@pytest.mark.parametrize("cap,desired", [(6, []), (8, ["4563.TPEX", "6488.TPEX", "8069.TPEX"])])
def test_bounded_cash_insufficient_budget_is_explicit(cash_priorities, cap, desired):
    request = _two_venue_cash_request(("TWSE", "TPEx"), tpex_codes=("4563", "6488", "8069"), max_records=cap)
    request["symbols"] = desired
    with pytest.raises(SourceEvidenceError, match="cannot hold priority history and daily venue coverage"):
        _execute_cash_request(request)


def test_bounded_cash_requested_row_must_pass_existing_listing_filter(cash_priorities):
    from services.source_ingestion.security_listing import ListingFilter

    request = _two_venue_cash_request(("TWSE", "TPEx"), tpex_codes=("4563", "6488"))
    request["listing_filter"] = ListingFilter(listed=frozenset({"2330", "2317", "0050", "4563"}), listing_date="2026-06-23")
    request["symbols"] = ["6488.TPEX"]
    with pytest.raises(SourceEvidenceError, match="requested Taiwan daily symbols: 6488.TPEX"):
        _execute_cash_request(request)


def test_bounded_cash_no_priorities_still_preserves_two_venues(monkeypatch):
    monkeypatch.delenv("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS", raising=False)
    monkeypatch.delenv("SOURCE_INGEST_TW_HISTORY_SYMBOLS", raising=False)
    for venues in (("TWSE", "TPEx"), ("TPEx", "TWSE")):
        records = _execute_cash_request(_two_venue_cash_request(venues, max_records=2))
        assert len(records) == 2 and {r.metadata["venue"] for r in records} == {"TWSE", "TPEx"}
        with pytest.raises(SourceEvidenceError, match="daily venue coverage"):
            _execute_cash_request(_two_venue_cash_request(venues, max_records=1))


@pytest.mark.parametrize("venues", [("TWSE", "TPEx"), ("TPEx", "TWSE")])
def test_bounded_cash_under_cap_keeps_existing_history_and_daily_order(cash_priorities, venues):
    request = _two_venue_cash_request(venues, max_records=500)
    records = _execute_cash_request(request)
    # Existing adapter limit: 100 daily rows per venue, including three priorities;
    # 40 closes per priority replace those three daily rows without any truncation.
    assert len(records) == 218
    for index, symbol in enumerate(("2330.TWSE", "2317.TWSE", "0050.TWSE")):
        history = records[index * 40:(index + 1) * 40]
        assert {r.metadata["symbol_canonical"] for r in history} == {symbol}
        times = [r.metadata["event_time"] for r in history]
        assert times == sorted(set(times)) and times[-1] == "2026-06-23"
    residual = records[120:]
    assert residual[0].metadata["venue"] == venues[0]
    assert residual[-1].metadata["venue"] == venues[-1]


def test_bounded_cash_missing_active_symbol_stays_explicit(cash_priorities):
    request = _two_venue_cash_request(("TWSE", "TPEx"))
    request["payloads"]["TWSE"] = request["payloads"]["TWSE"][1:]
    with pytest.raises(SourceEvidenceError, match="active Taiwan paper symbols: 2330.TWSE"):
        _execute_cash_request(request)


def test_taiwan_official_adapter_binds_emergency_closure_v2_for_oct22_price() -> None:
    adapter = TaiwanOfficialMarketDatasetAdapter(max_records=10)
    records = adapter.records_from_payload(
        "tw_price_daily",
        "TWSE",
        [
            {"Date": "1151021", "Code": "2330", "ClosingPrice": "960.00"},
            {"Date": "1151022", "Code": "2330", "ClosingPrice": "961.00"},
            {"Date": "1151028", "Code": "2330", "ClosingPrice": "962.00"},
            {"Date": "1151029", "Code": "2330", "ClosingPrice": "963.00"},
        ],
        trace_id="trace-emergency-closure",
    )
    # Records outside the verified window keep the retained v1 evidence.
    assert records[0].metadata["calendar_evidence"]["version"] == "twse-2026-schedule-v1"
    assert records[3].metadata["calendar_evidence"]["version"] == "twse-2026-schedule-v1"
    for record in records[1:3]:
        evidence = record.metadata["calendar_evidence"]
        assert evidence["version"] == "twse-2026-emergency-closure-20261023-v2"
        assert evidence["source_url"].startswith("https://www.twse.com.tw/staticFiles/")
        assert "2026-10-23" in evidence["holidays"]
        assert "2026-10-23" not in evidence["trading_days"]
        assert evidence["trading_days"] == ["2026-10-22", "2026-10-27", "2026-10-28"]


_NOV_BOUNDARY_FIELDS = TWSE_PRICE_HISTORY_PAYLOAD["fields"]


def _patch_month_boundary_history(monkeypatch, *, november_rows, calls):
    def fake_fetch(self, symbol, venue, *, anchor_date, timeout_seconds=20.0):
        del timeout_seconds
        calls.append(anchor_date)
        endpoint = self.price_history_endpoint(symbol, venue, anchor_date=anchor_date)
        if anchor_date == "2026-11-01":
            if not november_rows:
                return {"stat": "很抱歉，沒有符合條件的資料!"}, endpoint
            return {
                "stat": "OK",
                "date": "20261102",
                "title": "115年11月 2330 台積電 各日成交資訊",
                "fields": _NOV_BOUNDARY_FIELDS,
                "data": november_rows,
            }, endpoint
        assert anchor_date == "2026-10-01"
        return {
            "stat": "OK",
            "date": "20261001",
            "title": "115年10月 2330 台積電 各日成交資訊",
            "fields": _NOV_BOUNDARY_FIELDS,
            "data": [
                ["115/10/29", "20,000,000", "1", "2,360.00", "2,380.00", "2,350.00", "2,365.00", "+5.00", "1", ""],
                ["115/10/30", "20,000,000", "1", "2,365.00", "2,380.00", "2,360.00", "2,370.00", "+5.00", "1", ""],
            ],
        }, endpoint

    monkeypatch.setattr(TaiwanOfficialMarketDatasetAdapter, "fetch_price_history_payload", fake_fetch)
    monkeypatch.setattr(
        "services.source_ingestion.connectors.taiwan_official._taipei_today",
        lambda: "2026-11-02",
    )


def test_bounded_refresh_fetches_current_month_when_openapi_row_lags(monkeypatch) -> None:
    monkeypatch.setenv("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS", "2330.TW")
    monkeypatch.delenv("SOURCE_INGEST_TW_HISTORY_SYMBOLS", raising=False)
    calls: list[str] = []
    _patch_month_boundary_history(
        monkeypatch,
        november_rows=[
            ["115/11/02", "20,000,000", "1", "2,370.00", "2,380.00", "2,320.00", "2,330.00", "-40.00", "1", ""],
        ],
        calls=calls,
    )
    adapter = TaiwanOfficialMarketDatasetAdapter(max_records=100)
    records = execute_provider_owned_adapter(
        connector=adapter.connector(),
        fetch={
            "mode": "provider_owned_adapter",
            "adapter": "TaiwanOfficialMarketDatasetAdapter",
            "adapter_config": {"max_records": 100},
            "request": {
                "dataset": "tw_price_daily",
                "venues": ["TWSE"],
                "payloads": {
                    "TWSE": [
                        {"Date": "1151030", "Code": "2330", "Name": "台積電", "ClosingPrice": "2370.00"}
                    ]
                },
                "history_trading_days": 3,
            },
            "max_records": 100,
        },
        trace_id="trace-month-boundary",
    )

    assert calls == ["2026-11-01", "2026-10-01"]
    dates = [record.metadata["event_time"] for record in records]
    assert dates == ["2026-10-29", "2026-10-30", "2026-11-02"]
    latest = records[-1].metadata["normalized_row"]
    assert latest["date"] == "2026-11-02"
    assert latest["close"] == 2330.0


def test_bounded_refresh_tolerates_empty_current_month_window(monkeypatch) -> None:
    calls: list[str] = []
    _patch_month_boundary_history(monkeypatch, november_rows=[], calls=calls)
    records = TaiwanOfficialMarketDatasetAdapter(max_records=10).fetch_price_history_records(
        "2330.TWSE",
        "TWSE",
        anchor_date="2026-10-30",
        trace_id="trace-empty-current-month",
    )

    assert calls == ["2026-11-01", "2026-10-01"]
    assert {record.metadata["event_time"] for record in records} == {"2026-10-29", "2026-10-30"}


def test_history_fetch_never_requests_months_after_current_taipei_month(monkeypatch) -> None:
    calls: list[str] = []
    _patch_month_boundary_history(monkeypatch, november_rows=[], calls=calls)
    TaiwanOfficialMarketDatasetAdapter(max_records=10).fetch_price_history_records(
        "2330.TWSE",
        "TWSE",
        anchor_date="2026-10-30",
        trace_id="trace-no-future",
        today_provider=lambda: "2026-10-31",
    )
    assert calls == ["2026-10-01"]


# --- taifex_ssf_contracts (TAIFEX-SSF-CONTRACT-CANDIDATES-20261107) -------------------------------

import csv as _csv
import io as _io
import json as _json
from pathlib import Path as _Path

from services.source_ingestion.connectors import taiwan_official as _tw_official

_SSF_FIXTURES = _Path(__file__).resolve().parents[2] / "execution" / "lean_runtime" / "fixtures" / "taifex_20261106"


def _ssf_payload() -> dict:
    def load(name: str):
        return _json.loads((_SSF_FIXTURES / f"{name}.json").read_text(encoding="utf-8"))

    return {
        "SingleStockFuturesMargining": load("SingleStockFuturesMargining"),
        "SingleStockFuturesETFMargining": load("SingleStockFuturesETFMargining"),
        "DailyMarketReportFut": load("DailyMarketReportFut"),
        "FinalSettlementPriceSSF": load("FinalSettlementPriceSSF"),
        "stockLists": (_SSF_FIXTURES / "stockLists.html").read_text(encoding="utf-8"),
    }


_SSF_LISTS_RECORDED = _Path(__file__).parent / "fixtures" / "taifex_openapi_forms" / "ssf_lists_recorded.json"


def _ssf_lists() -> list:
    return _json.loads(_SSF_LISTS_RECORDED.read_text(encoding="utf-8-sig"))


def _ssf_list_payload() -> dict:
    """The live shape: the same margin and market tables with ``SSFLists`` in place of the page.

    The recorded list is cut to the families of the recorded page, because the market fixture
    holds only those contracts and every listed margin contract needs market evidence.
    """
    payload = _ssf_payload()
    families = set(_tw_official.parse_taifex_stock_lists_units(payload.pop("stockLists")))
    payload["SSFLists"] = [row for row in _ssf_lists() if row["Contract"][:2] in families]
    return payload


def _ssf_row(rows, contract: str, month: str = "202611") -> dict:
    return next(row for row in rows if row["contract"] == contract and row["contract_month"] == month)


def test_taifex_ssf_dataset_is_declared_on_the_connector_definition() -> None:
    from services.source_ingestion.connector_definitions import get_connector_definition

    definition = get_connector_definition("tw-taifex-futures-options-chip")
    assert "taifex_ssf_contracts" in definition.datasets
    assert {"taifex_futures_chip", "taifex_options_chip"} <= set(definition.datasets)
    assert definition.allowed_host_patterns == ("openapi.taifex.com.tw", "www.taifex.com.tw")


def test_taifex_ssf_normalization_joins_margin_market_unit_and_final_settlement() -> None:
    adapter = _tw_official.TaifexDerivativesChipAdapter()
    rows = adapter.normalized_rows_from_payload(_ssf_payload(), dataset="taifex_ssf_contracts")

    qff = _ssf_row(rows, "QFF")
    assert qff["contract_id"] == "ssf:QFF:202611"
    assert (qff["underlying_code"], qff["unit"], qff["kind"], qff["underlying_kind"]) == ("2330", 100, "stock_future", "stock")
    assert (qff["settlement_price"], qff["volume"], qff["open_interest"], qff["date"]) == (2133.0, 126386, 65034, "2026-11-06")
    assert qff["margin_mode"] == "rate" and qff["margin_tier"] == "級距1"
    assert (qff["clearing_margin_rate"], qff["maintenance_margin_rate"], qff["initial_margin_rate"]) == (0.10, 0.1035, 0.135)
    assert qff["last_final_settlement"] == {"day": "2026-10-21", "contract_month": "202610", "price": 2405.59}
    assert qff["last_trading_day"] == "2026-11-18"
    assert _ssf_row(rows, "CDF")["unit"] == 2000 and _ssf_row(rows, "DHF")["settlement_price"] == 225.0

    srf, nyf = _ssf_row(rows, "SRF"), _ssf_row(rows, "NYF")
    assert (srf["margin_mode"], srf["initial_margin_amount"], srf["maintenance_margin_amount"]) == ("fixed", 8700.0, 6700.0)
    assert (nyf["unit"], nyf["initial_margin_amount"], nyf["underlying_kind"]) == (10000, 87000.0, "etf")
    assert srf["unit"] == 1000 and srf["underlying_code"] == "0050"
    # Spread rows and after-hours rows never become contract rows.
    assert all("/" not in row["contract_month"] for row in rows)
    assert all(row["raw_market_row"]["TradingSession"] == "一般" for row in rows)


def test_taifex_ssf_symbol_scope_limits_underlyings() -> None:
    adapter = _tw_official.TaifexDerivativesChipAdapter()
    for raw_code in ("2317", "2317.TW", "2317.TWSE", "eq:2317"):
        rows = adapter.normalized_rows_from_payload(
            _ssf_payload(), dataset="taifex_ssf_contracts", contracts=[raw_code]
        )
        assert {row["underlying_code"] for row in rows} == {"2317"}


def test_taifex_ssf_csv_with_bom_decodes_as_utf8_sig() -> None:
    payload = _ssf_payload()
    buffer = _io.StringIO()
    writer = _csv.DictWriter(buffer, fieldnames=list(payload["SingleStockFuturesETFMargining"][0]))
    writer.writeheader()
    writer.writerows(payload["SingleStockFuturesETFMargining"])
    bom_bytes = b"\xef\xbb\xbf" + buffer.getvalue().encode("utf-8")

    assert _tw_official._decode_taifex_bytes(bom_bytes)[0] == "C"
    for variant in (bom_bytes, bom_bytes.decode("utf-8"), _tw_official._decode_taifex_bytes(bom_bytes)):
        payload["SingleStockFuturesETFMargining"] = variant
        rows = _tw_official.TaifexDerivativesChipAdapter().normalized_rows_from_payload(
            payload, dataset="taifex_ssf_contracts"
        )
        assert _ssf_row(rows, "SRF")["initial_margin_amount"] == 8700.0
        assert _ssf_row(rows, "NYF")["initial_margin_amount"] == 87000.0


def test_taifex_ssf_rows_need_a_unit_and_a_numeric_settlement() -> None:
    payload = _ssf_payload()
    payload["stockLists"] = {}
    with pytest.raises(SourceEvidenceError, match="stockLists"):
        _tw_official.TaifexDerivativesChipAdapter().normalized_rows_from_payload(payload, dataset="taifex_ssf_contracts")
    payload = _ssf_payload()
    payload["DailyMarketReportFut"] = [
        {**row, "SettlementPrice": "NULL"} for row in payload["DailyMarketReportFut"]
    ]
    rows = _tw_official.TaifexDerivativesChipAdapter().normalized_rows_from_payload(
        payload, dataset="taifex_ssf_contracts"
    )
    assert rows
    assert all(row["settlement_price"] is None for row in rows)


def test_taifex_ssf_empty_scoped_snapshot_emits_dated_tombstone_record() -> None:
    adapter = _tw_official.TaifexDerivativesChipAdapter()
    payload = _ssf_payload()
    trimmed = {
        **payload,
        "SingleStockFuturesMargining": [
            r for r in payload["SingleStockFuturesMargining"] if r["Contract"] != "DHF"
        ],
        "DailyMarketReportFut": [
            r for r in payload["DailyMarketReportFut"] if r["Contract"] != "DHF"
        ],
    }
    rows = adapter.normalized_rows_from_payload(
        trimmed,
        dataset="taifex_ssf_contracts",
        contracts=["2317"],
        available_time="2026-11-06T17:00:00Z",
    )
    assert len(rows) == 1
    assert rows[0]["tombstone"] is True
    assert rows[0]["snapshot_scope_mode"] == "scoped"
    assert rows[0]["snapshot_scope"] == ["2317"]
    assert rows[0]["snapshot_observed_underlyings"] == []
    assert rows[0]["snapshot_empty_underlyings"] == ["2317"]
    assert rows[0]["snapshot_record_count"] == 1
    assert rows[0]["snapshot_market_date"] == "2026-11-06"
    assert rows[0]["date"] == "2026-11-06"
    records = adapter.records_from_payload(
        trimmed,
        dataset="taifex_ssf_contracts",
        contracts=["2317"],
        available_time="2026-11-06T17:00:00Z",
    )
    assert len(records) == 1
    assert records[0].metadata["date"] == "2026-11-06"
    assert records[0].metadata["normalized_row"]["tombstone"] is True


def test_taifex_ssf_completeness_fields_and_tombstone_requires_market_date() -> None:
    adapter = _tw_official.TaifexDerivativesChipAdapter()
    payload = _ssf_payload()
    # Mixed coverage: 2330 has contracts, 9999 is legitimately empty.
    mixed = adapter.normalized_rows_from_payload(payload, dataset="taifex_ssf_contracts", contracts=["2330", "9999"])
    assert mixed
    assert all(r["snapshot_scope"] == ["2330", "9999"] for r in mixed)
    # Observed underlyings are derived (scope - empty); the contract mapping is stored as the proof of coverage.
    assert not any("snapshot_observed_underlyings" in r for r in mixed)
    assert all(r["snapshot_contract_underlyings"] == {x["contract"]: "2330" for x in mixed} for r in mixed)
    assert {r["underlying_code"] for r in mixed} == {"2330"}
    assert all(r["snapshot_empty_underlyings"] == ["9999"] for r in mixed)
    assert all(r["snapshot_record_count"] == len(mixed) for r in mixed)
    assert all(r["snapshot_market_date"] == "2026-11-06" for r in mixed)

    # Full-scope tombstone without market date fails closed instead of falling back to trade_date/available_time/ingest_time.
    bad_market = {
        **payload,
        "SingleStockFuturesMargining": [],
        "SingleStockFuturesETFMargining": [],
        "DailyMarketReportFut": [
            {**r, "Date": ""} for r in payload["DailyMarketReportFut"]
        ],
    }
    with pytest.raises(SourceEvidenceError, match="no single-stock futures regular-session row|missing authoritative market date|missing/invalid Date"):
        adapter.normalized_rows_from_payload(
            bad_market, dataset="taifex_ssf_contracts", contracts=["2317"],
            trade_date="2026-11-06", available_time="2026-11-06T17:00:00Z",
        )


def test_taifex_ssf_rejects_join_field_and_html_failures_and_isolates_tombstone_date() -> None:
    """Codex2 R1 Finding 2: missing stockLists entry, missing SettlementPrice, error HTML, and TX after-hours date."""
    adapter = _tw_official.TaifexDerivativesChipAdapter(dataset="taifex_ssf_contracts", max_records=5000)

    def _build_21() -> dict:
        codes = [str(2000 + i) for i in range(21)]
        p: dict = {
            "SingleStockFuturesMargining": [], "SingleStockFuturesETFMargining": [],
            "DailyMarketReportFut": [], "FinalSettlementPriceSSF": [], "stockLists": {},
        }
        for i, code in enumerate(codes):
            fam = "A" + chr(ord("A") + i)
            p["stockLists"][fam] = {"unit": 2000, "underlying_code": code}
            p["SingleStockFuturesMargining"].append({
                "Contract": fam + "F", "UnderlyingSecurityCode": code, "Date": "20261224",
            })
            for m in range(1, 6):
                p["DailyMarketReportFut"].append({
                    "Date": "20261224", "Contract": fam + "F", "ContractMonth(Week)": f"20270{m}",
                    "TradingSession": "一般", "SettlementPrice": "123",
                })
        return p

    codes_21 = [str(2000 + i) for i in range(21)]
    p_no_au = _build_21()
    del p_no_au["stockLists"]["AU"]
    with pytest.raises(SourceEvidenceError, match="stockLists"):
        adapter.normalized_rows_from_payload(p_no_au, dataset="taifex_ssf_contracts", contracts=codes_21)
    p_no_sp = _build_21()
    for row in p_no_sp["DailyMarketReportFut"][-5:]:
        row.pop("SettlementPrice")
    with pytest.raises(SourceEvidenceError, match="SettlementPrice"):
        adapter.normalized_rows_from_payload(p_no_sp, dataset="taifex_ssf_contracts", contracts=codes_21)
    p_html = _build_21()
    p_html["stockLists"] = "<html><body>Error</body></html>"
    with pytest.raises(SourceEvidenceError, match="stockLists"):
        adapter.normalized_rows_from_payload(p_html, dataset="taifex_ssf_contracts", contracts=codes_21)
    p_tomb = {
        "SingleStockFuturesMargining": [],
        "SingleStockFuturesETFMargining": [],
        "FinalSettlementPriceSSF": [],
        "stockLists": {"AA": {"unit": 2000, "underlying_code": "2330"}},
        "DailyMarketReportFut": [
            {"Date": "20261223", "Contract": "AAF", "ContractMonth(Week)": "202701", "TradingSession": "一般", "SettlementPrice": "123"},
            {"Date": "20261224", "Contract": "TX", "ContractMonth(Week)": "202701", "TradingSession": "盤後", "SettlementPrice": "23000"},
        ],
    }
    tomb, = adapter.normalized_rows_from_payload(p_tomb, dataset="taifex_ssf_contracts", contracts=["2330"])
    assert tomb["tombstone"] is True and tomb["date"] == tomb["snapshot_market_date"] == "2026-12-23"
    assert tomb["snapshot_empty_underlyings"] == ["2330"]
    assert tomb["snapshot_contract_underlyings"] == {}
    p_miss_mkt = _build_21()
    p_miss_mkt["DailyMarketReportFut"] = [r for r in p_miss_mkt["DailyMarketReportFut"] if r["Contract"] != "AUF"]
    with pytest.raises(SourceEvidenceError, match="2020"):
        adapter.normalized_rows_from_payload(p_miss_mkt, dataset="taifex_ssf_contracts", contracts=codes_21)


def test_taifex_ssf_rejects_a_non_mapping_payload() -> None:
    with pytest.raises(SourceEvidenceError):
        _tw_official.TaifexDerivativesChipAdapter().normalized_rows_from_payload([], dataset="taifex_ssf_contracts")


def test_taifex_ssf_stock_lists_units() -> None:
    units = _tw_official.parse_taifex_stock_lists_units((_SSF_FIXTURES / "stockLists.html").read_text(encoding="utf-8"))
    assert {family: row["unit"] for family, row in units.items()} == {
        "CA": 2000, "CC": 2000, "CD": 2000, "DH": 2000, "NY": 10000, "QF": 100, "SR": 1000,
    }
    assert units["NY"]["is_etf"] and units["SR"]["is_etf"] and not units["QF"]["is_etf"]
    assert units["QF"]["underlying_code"] == "2330"


def _ssf_rows(payload, **kwargs):
    return _tw_official.TaifexDerivativesChipAdapter().normalized_rows_from_payload(
        payload, dataset="taifex_ssf_contracts", **kwargs
    )


def test_taifex_ssf_list_path_equals_the_stored_page_path() -> None:
    page_units = _tw_official.parse_taifex_stock_lists_units(_ssf_payload()["stockLists"])
    listed = _tw_official._taifex_ssf_list_families(_ssf_lists())
    names = {
        row["Contract"]: row["ContractName"]
        for table in ("SingleStockFuturesMargining", "SingleStockFuturesETFMargining")
        for row in _ssf_payload()[table]
    }
    assert len(page_units) == 7
    for family, page in page_units.items():
        code = family + "F"
        assert listed[family]["underlying_code"] == page["underlying_code"]
        assert listed[family]["underlying_name"] == page["underlying_name"]
        # CCF has no margin row in this small fixture; its full-size name is the only thing assumed.
        name = names.get(code, "聯電期貨")
        assert _tw_official._taifex_ssf_spec_unit(code, name, page["is_etf"]) == page["unit"]

    stamp = {"available_time": "2026-11-06T16:30:00Z"}
    old = {(r["contract"], r["contract_month"]): r for r in _ssf_rows(_ssf_payload(), **stamp)}
    new = {(r["contract"], r["contract_month"]): r for r in _ssf_rows(_ssf_list_payload(), **stamp)}
    assert old.keys() == new.keys()
    assert {r["underlying_code"] for r in new.values()} >= {"2330", "2317", "0050"}
    for key, row in new.items():
        before = dict(old[key])
        after = dict(row)
        assert after.pop("unit_basis") == "contract_specification_rule"
        assert "unit_basis" not in before
        assert before.pop("api_endpoint") == _tw_official.TAIFEX_SSF_STOCK_LISTS_URL
        assert after.pop("api_endpoint") == "https://openapi.taifex.com.tw/v1/SSFLists"
        before.pop("ingest_time"), after.pop("ingest_time")
        assert after == before


@pytest.mark.parametrize("code, name, is_etf, unit", [
    ("CDF", "台積電期貨", False, 2000),
    ("QFF", "小型台積電期貨", False, 100),
    ("NYF", "元大台灣50ETF期貨", True, 10000),
    ("SRF", "小型元大台灣50ETF期貨", True, 1000),
])
def test_taifex_ssf_contract_specification_unit(code, name, is_etf, unit) -> None:
    assert _tw_official._taifex_ssf_spec_unit(code, name, is_etf) == unit


@pytest.mark.parametrize("name", ["", "台積電", "台積電選擇權", "微型台積電期貨", "小型微型台積電期貨", "小型期貨", "期貨"])
def test_taifex_ssf_refuses_a_contract_name_that_fits_no_unit_rule(name) -> None:
    payload = _ssf_list_payload()
    next(r for r in payload["SingleStockFuturesMargining"] if r["Contract"] == "QFF")["ContractName"] = name
    with pytest.raises(SourceEvidenceError, match="no unit rule for contract QFF"):
        _ssf_rows(payload)


def test_taifex_ssf_bond_etf_with_empty_type_takes_the_etf_margin_table() -> None:
    payload = _ssf_list_payload()
    listed = next(r for r in _ssf_lists() if r["Contract"] == "RZF")
    assert listed["Type"] == ""
    payload["SSFLists"].append(listed)
    # RZF has no row in the market fixture; every SRF month is repeated under its code.
    payload["DailyMarketReportFut"] += [
        {**r, "Contract": "RZF"} for r in payload["DailyMarketReportFut"] if r["Contract"] == "SRF"
    ]
    rows = [r for r in _ssf_rows(payload) if r["contract"] == "RZF"]
    assert rows
    assert {(r["underlying_code"], r["underlying_kind"], r["unit"]) for r in rows} == {("00679B", "etf", 10000)}


def test_taifex_ssf_refuses_an_etf_type_in_the_stock_margin_table() -> None:
    payload = _ssf_list_payload()
    next(r for r in payload["SSFLists"] if r["Contract"] == "CDF")["Type"] = "上市ETF標的證券"
    with pytest.raises(SourceEvidenceError, match="CDF.*stock margin table"):
        _ssf_rows(payload)


def test_taifex_ssf_refuses_a_contract_missing_from_or_contradicting_ssf_lists() -> None:
    payload = _ssf_list_payload()
    payload["SSFLists"] = [r for r in payload["SSFLists"] if r["Contract"] != "QFF"]
    with pytest.raises(SourceEvidenceError, match="QFF.*missing from SSFLists"):
        _ssf_rows(payload)
    payload = _ssf_list_payload()
    next(r for r in payload["SSFLists"] if r["Contract"] == "QFF")["StockCode"] = "2317"
    with pytest.raises(SourceEvidenceError, match="join mismatch for QFF"):
        _ssf_rows(payload)
    payload = _ssf_list_payload()
    payload["SSFLists"] = []
    with pytest.raises(SourceEvidenceError, match="SSFLists parse failure"):
        _ssf_rows(payload)


def test_taifex_ssf_list_path_refuses_a_missing_etf_margin_table() -> None:
    payload = _ssf_list_payload()
    assert {"NYF", "SRF"} <= {row["Contract"] for row in payload["SSFLists"]}
    del payload["SingleStockFuturesETFMargining"]
    with pytest.raises(SourceEvidenceError, match="SingleStockFuturesETFMargining missing"):
        _ssf_rows(payload)


def test_taifex_ssf_records_carry_partition_date_and_schema() -> None:
    adapter = _tw_official.TaifexDerivativesChipAdapter()
    records = adapter.records_from_payload(_ssf_payload(), dataset="taifex_ssf_contracts", trace_id="t")
    assert records
    record = next(r for r in records if r.metadata["contract"] == "QFF" and r.metadata["contract_month"] == "202611")
    assert record.metadata["dataset"] == "taifex_ssf_contracts"
    assert record.metadata["date"] == "2026-11-06"
    assert record.metadata["schema_hash"] == "tw_taifex_ssf_contracts.v1"
    assert record.metadata["normalized_row"]["contract_id"] == "ssf:QFF:202611"
    assert record.metadata["raw_row"]["margin"]["Contract"] == "QFF"


def test_taifex_ssf_fetch_reads_only_the_official_api_host(monkeypatch) -> None:
    payload = _ssf_list_payload()
    seen: list[str] = []

    def fake_fetch(request, *, caller, timeout_seconds, max_bytes, parse):
        seen.append(request.full_url)
        name = request.full_url.rsplit("/", 1)[-1]
        return parse(b"\xef\xbb\xbf" + _json.dumps(payload[name]).encode("utf-8"))

    monkeypatch.setattr(_tw_official, "_fetch_official", fake_fetch)
    fetched = _tw_official.TaifexDerivativesChipAdapter().fetch_payload("taifex_ssf_contracts")

    assert sorted(fetched) == sorted(payload)
    hosts = {url.split("/")[2] for url in seen}
    assert "www.taifex.com.tw" not in hosts
    assert hosts == {"openapi.taifex.com.tw"}
    assert len(seen) == 5
    rows = _tw_official.TaifexDerivativesChipAdapter().normalized_rows_from_payload(fetched, dataset="taifex_ssf_contracts")
    assert _ssf_row(rows, "QFF")["settlement_price"] == 2133.0


def _taifex_reconciler(tmp_path):
    from services.source_ingestion.configured import JsonlConfiguredConnectorStore, JsonlConnectorScheduleStore
    from services.source_ingestion.ingest_manager import IngestManager
    from services.source_ingestion.persona_source_reconciler import SourceProvisioningReconciler

    connector_store = JsonlConfiguredConnectorStore(tmp_path / "connector_config.jsonl")
    schedule_store = JsonlConnectorScheduleStore(tmp_path / "connector_schedule.jsonl")
    reconciler = SourceProvisioningReconciler(
        manager=IngestManager(), connector_store=connector_store, schedule_store=schedule_store
    )
    return reconciler, connector_store, schedule_store


def _taifex_ssf_persona(connector_id: str) -> dict:
    return {
        "persona_id": "persona-taifex-gate",
        "name": "TAIFEX gate",
        "mandate": "bounded refresh gate",
        "lifecycle_state": "research_only",
        "created_at": "2026-06-01T00:00:00Z",
        "required_data_sources": [
            {
                "dataset": "taifex_ssf_contracts",
                "market": "TW",
                "cadence": "daily",
                "source_class": "live_pull",
                "connector_candidates": [connector_id],
                "policy_gates": [
                    "require_connector_approved",
                    "require_schedule_active",
                    "require_source_health_ok",
                    "no_live_capital",
                ],
            }
        ],
    }


def test_registered_taifex_ssf_connector_passes_reconcile_approval_gate(tmp_path) -> None:
    from services.source_ingestion.connectors.taiwan_official import TaifexDerivativesChipAdapter

    # Reproducer for nonprod-deploy 42479186876: the bounded TAIFEX refresh registers the
    # public connector and reconcile failed closed with conflicts=1 on require_connector_approved.
    reconciler, connector_store, schedule_store = _taifex_reconciler(tmp_path)
    adapter = TaifexDerivativesChipAdapter(dataset="taifex_ssf_contracts", contracts=("2317", "0050", "2330"))
    connector_store.upsert_config(adapter.connector(), adapter.fetch_config())

    action = reconciler.reconcile_persona(_taifex_ssf_persona(adapter.connector_id)).actions[0]

    assert action.status != "conflict", action.details
    assert schedule_store.get_schedule(adapter.connector_id) is not None


def test_unapproved_custom_derivatives_connector_still_fails_reconcile_approval_gate(tmp_path) -> None:
    from services.source_ingestion.connectors.taiwan_official import TaifexDerivativesChipAdapter

    reconciler, connector_store, _ = _taifex_reconciler(tmp_path)
    adapter = TaifexDerivativesChipAdapter(
        connector_id="custom-unapproved-derivatives",
        dataset="taifex_ssf_contracts",
        connector_metadata={"approval_status": "pending"},
    )
    connector_store.upsert_config(adapter.connector(), adapter.fetch_config())

    action = reconciler.reconcile_persona(_taifex_ssf_persona(adapter.connector_id)).actions[0]

    assert action.status == "conflict"
    assert action.details["failed_policy_gates"] == ["require_connector_approved"]


_SSF_CSV_FIXTURES_20261109 = (
    _Path(__file__).resolve().parents[2] / "execution" / "lean_runtime" / "fixtures" / "taifex_20261109"
)


def _ssf_csv_payload_20261109() -> dict:
    payload = _ssf_payload()
    csv_path = _SSF_CSV_FIXTURES_20261109 / "DailyMarketReportFut.csv"
    raw_bytes = csv_path.read_bytes()
    assert raw_bytes.startswith(b"\xef\xbb\xbf")
    payload["DailyMarketReportFut"] = raw_bytes
    return payload


def test_taifex_ssf_daily_market_report_csv_chinese_headers_normalizes_scoped_contracts() -> None:
    csv_path = _SSF_CSV_FIXTURES_20261109 / "DailyMarketReportFut.csv"
    raw_bytes = csv_path.read_bytes()
    assert raw_bytes.startswith(b"\xef\xbb\xbf")

    for market_input in (raw_bytes, raw_bytes.decode("utf-8"), _tw_official._decode_taifex_bytes(raw_bytes), _tw_official._taifex_text_rows(raw_bytes)):
        payload = _ssf_payload()
        payload["DailyMarketReportFut"] = market_input
        rows = _tw_official.taifex_ssf_normalized_rows(
            payload,
            underlying_codes=["2330", "0050", "2317"],
            available_time="2026-11-06T16:30:00Z",
        )
        assert len(rows) == 10
        assert all(row["kind"] == "stock_future" for row in rows)
        assert not any(row.get("tombstone") for row in rows)
        assert all("/" not in row["contract_month"] for row in rows)
        assert all(row["raw_market_row"]["交易時段"] == "一般" for row in rows)
        assert {(row["contract"], row["contract_month"]) for row in rows} == {
            ("CDF", "202611"),
            ("CDF", "202612"),
            ("QFF", "202611"),
            ("QFF", "202612"),
            ("DHF", "202611"),
            ("DHF", "202612"),
            ("NYF", "202611"),
            ("NYF", "202612"),
            ("SRF", "202611"),
            ("SRF", "202612"),
        }

        qff_202611 = _ssf_row(rows, "QFF", "202611")
        assert (
            qff_202611["settlement_price"],
            qff_202611["volume"],
            qff_202611["open_interest"],
            qff_202611["unit"],
            qff_202611["price_date"],
            qff_202611["underlying_code"],
        ) == (2133.0, 126386, 65034, 100, "2026-11-06", "2330")

        qff_202612 = _ssf_row(rows, "QFF", "202612")
        assert (
            qff_202612["settlement_price"],
            qff_202612["volume"],
            qff_202612["open_interest"],
            qff_202612["unit"],
            qff_202612["price_date"],
        ) == (2139.0, 20930, 30246, 100, "2026-11-06")

        cdf_202611 = _ssf_row(rows, "CDF", "202611")
        assert (
            cdf_202611["settlement_price"],
            cdf_202611["volume"],
            cdf_202611["open_interest"],
            cdf_202611["unit"],
            cdf_202611["price_date"],
        ) == (2133.0, 29709, 21285, 2000, "2026-11-06")

        cdf_202612 = _ssf_row(rows, "CDF", "202612")
        assert (
            cdf_202612["settlement_price"],
            cdf_202612["volume"],
            cdf_202612["open_interest"],
            cdf_202612["unit"],
            cdf_202612["price_date"],
        ) == (2139.0, 5003, 10597, 2000, "2026-11-06")

        dhf_202611 = _ssf_row(rows, "DHF", "202611")
        assert (
            dhf_202611["settlement_price"],
            dhf_202611["volume"],
            dhf_202611["open_interest"],
            dhf_202611["unit"],
            dhf_202611["price_date"],
            dhf_202611["underlying_code"],
        ) == (225.0, 14260, 18116, 2000, "2026-11-06", "2317")

        dhf_202612 = _ssf_row(rows, "DHF", "202612")
        assert (
            dhf_202612["settlement_price"],
            dhf_202612["volume"],
            dhf_202612["open_interest"],
            dhf_202612["unit"],
            dhf_202612["price_date"],
        ) == (226.0, 2635, 4981, 2000, "2026-11-06")

        srf_202611 = _ssf_row(rows, "SRF", "202611")
        assert (
            srf_202611["settlement_price"],
            srf_202611["volume"],
            srf_202611["open_interest"],
            srf_202611["unit"],
            srf_202611["price_date"],
            srf_202611["underlying_code"],
        ) == (92.35, 30754, 22008, 1000, "2026-11-06", "0050")

        srf_202612 = _ssf_row(rows, "SRF", "202612")
        assert (
            srf_202612["settlement_price"],
            srf_202612["volume"],
            srf_202612["open_interest"],
            srf_202612["unit"],
            srf_202612["price_date"],
        ) == (92.5, 5879, 9463, 1000, "2026-11-06")

        nyf_202611 = _ssf_row(rows, "NYF", "202611")
        assert (
            nyf_202611["settlement_price"],
            nyf_202611["volume"],
            nyf_202611["open_interest"],
            nyf_202611["unit"],
            nyf_202611["price_date"],
            nyf_202611["underlying_code"],
        ) == (92.35, 27171, 22056, 10000, "2026-11-06", "0050")

        nyf_202612 = _ssf_row(rows, "NYF", "202612")
        assert (
            nyf_202612["settlement_price"],
            nyf_202612["volume"],
            nyf_202612["open_interest"],
            nyf_202612["unit"],
            nyf_202612["price_date"],
        ) == (92.5, 1152, 3453, 10000, "2026-11-06")


def test_taifex_ssf_daily_market_report_parse_failure_records_failed_ingest_and_preserves_previous_partition(
    tmp_path,
) -> None:
    from services.execution.lean_runtime.instrument_candidates import read_normalized_ssf_rows
    from services.foundation import DeadLetterQueue
    from services.source_ingestion.connectors.base import IngestRunStatus
    from services.source_ingestion.ingest_manager import IngestManager
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter
    from services.source_ingestion.scheduler import IngestionScheduler, JsonlIngestScheduleStore

    adapter = _tw_official.TaifexDerivativesChipAdapter(
        dataset="taifex_ssf_contracts",
        contracts=("2330", "0050", "2317"),
    )
    connector = adapter.connector()
    manager = IngestManager()
    manager.register_connector(connector)
    schedule_store = JsonlIngestScheduleStore(tmp_path / "ingest_schedule.jsonl")
    dlq = DeadLetterQueue()
    scheduler = IngestionScheduler(
        manager=manager,
        store=schedule_store,
        dead_letter_queue=dlq,
        max_attempts=1,
    )
    storage_root = tmp_path / "market_storage"
    writer = MarketDataStorageWriter(storage_root)

    good_payload = _ssf_csv_payload_20261109()
    good_result = scheduler.run_once(
        connector_id=connector.connector_id,
        fetch_batch=lambda _watermark: adapter.records_from_payload(
            good_payload,
            dataset="taifex_ssf_contracts",
            contracts=["2330", "0050", "2317"],
            available_time="2026-11-06T16:30:00Z",
        ),
        trace_id="trace-good-20261109",
    )
    assert good_result.run.status == IngestRunStatus.COMPLETED
    good_manifest = writer.write_run(result=good_result, connector=connector)
    assert len(good_manifest.normalized_refs) == 1
    assert good_manifest.normalized_refs[0]["row_count"] == 10
    partition_dir = storage_root / "normalized" / "taifex_ssf_contracts" / "date=2026-11-06"
    assert len(list(partition_dir.glob("*.jsonl"))) == 1

    bad_market_tables = [
        ("unknown_headers", "\ufeff未知日期,未知契約,未知月份,未知時段,未知結算價\n20261106,QFF,202611,一般,2133\n"),
        ("unknown_settlement_header", "\ufeff日期,契約代號,到期月份(週別),交易時段,未知結算價\n20261106,QFF,202611,一般,2133\n"),
        ("empty_string", ""),
        ("empty_bom_bytes", b"\xef\xbb\xbf"),
        ("header_only_csv", "\ufeff日期,契約代號,到期月份(週別),交易時段,結算價\n"),
        ("html_error_body", "<html><body>503 Service Unavailable</body></html>"),
        ("json_error_body", '{"error": "upstream unavailable"}'),
        (
            "only_after_hours_and_spread",
            "\ufeff日期,契約代號,到期月份(週別),交易時段,結算價\n"
            "20261106,QFF,202611,盤後,NULL\n"
            "20261106,QFF,202611/202612,一般,-\n",
        ),
    ]
    for label, bad_market in bad_market_tables:
        bad_payload = dict(good_payload, DailyMarketReportFut=bad_market)
        with pytest.raises(SourceEvidenceError, match="DailyMarketReportFut"):
            adapter.records_from_payload(
                bad_payload,
                dataset="taifex_ssf_contracts",
                contracts=["2330", "0050", "2317"],
                available_time="2026-11-06T17:00:00Z",
            )
        failed_result = scheduler.run_once(
            connector_id=connector.connector_id,
            fetch_batch=lambda _watermark, bp=bad_payload: adapter.records_from_payload(
                bp,
                dataset="taifex_ssf_contracts",
                contracts=["2330", "0050", "2317"],
                available_time="2026-11-06T17:00:00Z",
            ),
            trace_id=f"trace-bad-{label}",
        )
        assert failed_result.run.status == IngestRunStatus.FAILED
        assert "DailyMarketReportFut" in (failed_result.run.events[-1].message or "")
        assert failed_result.records == ()
        assert failed_result.typed_failure is not None
        assert failed_result.typed_failure["category"] == "validation"
        assert failed_result.typed_failure["code"] == "source_evidence_rejected"
        assert failed_result.dlq_entries and "DailyMarketReportFut" in failed_result.dlq_entries[0].reason

        failed_manifest = writer.write_run(result=failed_result, connector=connector)
        assert failed_manifest.raw_refs == ()
        assert failed_manifest.normalized_refs == ()

    # Previous good partition stays in force with no tombstone and no extra files written.
    assert len(list(partition_dir.glob("*.jsonl"))) == 1
    persisted_rows = read_normalized_ssf_rows(storage_root)
    assert persisted_rows is not None
    assert len(persisted_rows) == 10
    assert not any(r.get("tombstone") for r in persisted_rows)
    assert {(r["contract"], r["contract_month"]) for r in persisted_rows} == {
        ("CDF", "202611"),
        ("CDF", "202612"),
        ("QFF", "202611"),
        ("QFF", "202612"),
        ("DHF", "202611"),
        ("DHF", "202612"),
        ("NYF", "202611"),
        ("NYF", "202612"),
        ("SRF", "202611"),
        ("SRF", "202612"),
    }


def test_taifex_ssf_true_absence_in_chinese_csv_emits_tombstone() -> None:
    payload = _ssf_csv_payload_20261109()
    csv_lines = payload["DailyMarketReportFut"].decode("utf-8-sig").splitlines()
    no_dhf_csv = "\ufeff" + "\n".join(line for line in csv_lines if ",DHF," not in line) + "\n"
    trimmed = {
        **payload,
        "SingleStockFuturesMargining": [
            r for r in payload["SingleStockFuturesMargining"] if r["Contract"] != "DHF"
        ],
        "DailyMarketReportFut": no_dhf_csv.encode("utf-8"),
    }
    rows = _tw_official.TaifexDerivativesChipAdapter().normalized_rows_from_payload(
        trimmed,
        dataset="taifex_ssf_contracts",
        contracts=["2317"],
        available_time="2026-11-06T17:00:00Z",
    )
    assert len(rows) == 1
    assert rows[0]["tombstone"] is True
    assert rows[0]["kind"] == "stock_future_tombstone"
    assert rows[0]["snapshot_scope"] == ["2317"]
    assert rows[0]["date"] == "2026-11-06"


def test_pantheon_blocks_non_openapi_twse_tpex_website_requests() -> None:
    """AC3: Pantheon makes no request to a TWSE or TPEx website endpoint other than OpenAPI paths."""
    from services.source_ingestion.connectors.taiwan_official import (
        _assert_twse_tpex_openapi_only_url,
        _fetch_official,
    )
    import urllib.request

    # OpenAPI paths are allowed by the guard
    _assert_twse_tpex_openapi_only_url("https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL")
    _assert_twse_tpex_openapi_only_url("https://openapi.twse.com.tw/v1/holidaySchedule/holidaySchedule")
    _assert_twse_tpex_openapi_only_url("https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes")

    # Website endpoints on www.twse.com.tw or non-openapi paths on www.tpex.org.tw are blocked
    for forbidden_url in (
        "https://www.twse.com.tw/rwd/zh/fund/T86?response=json&selectType=ALLBUT0999",
        "https://www.twse.com.tw/rwd/zh/afterTrading/STOCK_DAY?date=20261101&stockNo=2330&response=json",
        "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date=20261110&type=ALLBUT0999&response=json",
        "https://www.tpex.org.tw/www/zh-tw/afterTrading/tradingStock?code=3105&date=2026/11/01&id=&response=json",
        "https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes?date=2026/11/10&id=&response=json",
    ):
        with pytest.raises(SourceEvidenceError, match="forbids direct requests"):
            _assert_twse_tpex_openapi_only_url(forbidden_url)
        with pytest.raises(SourceEvidenceError, match="forbids direct requests"):
            _fetch_official(
                urllib.request.Request(forbidden_url),
                caller="source_ingest.taiwan_official",
                timeout_seconds=1.0,
                max_bytes=1024,
                parse=lambda raw: raw,
            )


def test_taiwan_official_reads_t86_and_price_history_from_collector_bundles(tmp_path) -> None:
    """AC1, AC2, AC3: Collector writes T86 and TWSE/TPEx price history bundles; Pantheon reads them without website calls."""
    import sys

    repo_root = _Path(__file__).resolve().parents[3]
    collector_dir = repo_root / "deploy" / "collector"
    if str(collector_dir) not in sys.path:
        sys.path.insert(0, str(collector_dir))
    from collector_stack.config import load_collector_config
    from collector_stack.fetchers import FixtureTransport
    from collector_stack.privacy import AuthorHasher
    from collector_stack.runner import CollectorRunner
    from collector_stack.spiders import TwseDailyPriceHistorySpider

    fixtures_dir = collector_dir / "tests" / "fixtures"
    config = load_collector_config(collector_dir / "fetch-policy.json", env={})

    transport = FixtureTransport()
    transport.register(
        "https://www.twse.com.tw/rwd/zh/fund/T86",
        (fixtures_dir / "twse_t86_20261110.json").read_bytes(),
    )
    transport.register(
        "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX",
        (fixtures_dir / "twse_mi_index_20261110.json").read_bytes(),
    )
    transport.register(
        "https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes",
        (fixtures_dir / "tpex_daily_quotes_20261110.json").read_bytes(),
    )
    hasher = AuthorHasher(b"collector-bundle-test-secret-key-0123456789abcdef")

    # Verify >=5.0s rate limit and single connection header on multi-date collector backfill
    sleeps: list[float] = []
    hist_spider = TwseDailyPriceHistorySpider(
        config.get_source("collector-tw-twse-price-history"),
        transport=transport,
        sleep_fn=sleeps.append,
    )
    hist_items = hist_spider.collect(dates=("2026-11-10", "2026-11-09"))
    assert len(hist_items) == 2
    assert sleeps == [5.0]
    assert transport.calls[-1]["headers"]["Connection"] == "close"

    runner = CollectorRunner(
        config,
        root_dir=tmp_path,
        library_dir=tmp_path / "library" / "books",
        hasher=hasher,
        transport=transport,
    )
    for sid in (
        "collector-tw-twse-t86",
        "collector-tw-twse-price-history",
        "collector-tw-tpex-price-history",
    ):
        outcome = runner.run_source(
            sid,
            run_id=f"run-{sid}",
            started_at="2026-11-10T10:00:00Z",
            finished_at="2026-11-10T10:00:10Z",
        )
        assert outcome.status == "complete"

    adapter = TaiwanOfficialMarketDatasetAdapter(max_records=50, bundle_root=tmp_path)
    t86_records = adapter.records_from_collector_bundle(
        "tw_institutional_flow",
        "TWSE",
        trace_id="trace-bundle-t86",
    )
    assert len(t86_records) == 2
    assert t86_records[0].metadata["api_endpoint"] == "bundle://collector-tw-twse-t86"
    assert t86_records[0].metadata["normalized_row"]["symbol_canonical"] == "2330.TWSE"
    assert t86_records[0].metadata["normalized_row"]["foreign_net"] == 6500000
    assert t86_records[0].metadata["normalized_row"]["total_net"] == 7850000

    twse_hist = adapter.fetch_price_history_records(
        "2330.TWSE",
        "TWSE",
        anchor_date="2026-11-10",
        history_trading_days=1,
        trace_id="trace-bundle-twse-hist",
        today_provider=lambda: "2026-11-10",
    )
    assert len(twse_hist) >= 1
    assert twse_hist[-1].metadata["normalized_row"]["close"] == 1080.0
    assert twse_hist[-1].metadata["api_endpoint"].startswith("bundle://collector-tw-twse-price-history")

    tpex_hist = adapter.fetch_price_history_records(
        "6488.TPEX",
        "TPEx",
        anchor_date="2026-11-10",
        history_trading_days=1,
        trace_id="trace-bundle-tpex-hist",
        today_provider=lambda: "2026-11-10",
    )
    assert len(tpex_hist) >= 1
    assert tpex_hist[-1].metadata["normalized_row"]["close"] == 512.0
    assert tpex_hist[-1].metadata["api_endpoint"].startswith("bundle://collector-tw-tpex-price-history")


def test_openapi_daily_refresh_keeps_running_paper_personas_refreshing_without_gap(
    monkeypatch,
    tmp_path,
) -> None:
    """AC4: Daily price, margin, lending, and day trading keep OpenAPI sources and running paper personas refresh without a gap."""
    monkeypatch.setenv("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS", "2330.TW,3105.TWO")
    monkeypatch.delenv("PANTHEON_COLLECTOR_BUNDLE_ROOT", raising=False)

    # Seed prior session close in LatestMarketSnapshotStore (e.g. from collector bundle or prior session)
    snapshot_path = tmp_path / "latest-market-snapshots.jsonl"
    store = LatestMarketSnapshotStore(snapshot_path)
    adapter = TaiwanOfficialMarketDatasetAdapter(max_records=10)
    prior_records = (
        *adapter.records_from_payload(
            "tw_price_daily",
            "TWSE",
            [{"Date": "1150609", "Code": "2330", "Name": "台積電", "ClosingPrice": "950.00"}],
        ),
        *adapter.records_from_payload(
            "tw_price_daily",
            "TPEx",
            [{"Date": "1150609", "SecuritiesCompanyCode": "3105", "CompanyName": "穩懋", "Close": "117.00"}],
        ),
    )
    store.append_normalized_records(prior_records, ingest_run_id="ingest-prior-day", observed_at="2026-06-09T08:00:00Z")

    # OpenAPI daily refresh with no history_payloads and no website calls refreshes today's close
    openapi_records = execute_provider_owned_adapter(
        connector=adapter.connector(),
        fetch={
            "mode": "provider_owned_adapter",
            "adapter": "TaiwanOfficialMarketDatasetAdapter",
            "adapter_config": {"max_records": 10},
            "request": {
                "dataset": "tw_price_daily",
                "venues": ["TWSE", "TPEx"],
                "payloads": {
                    "TWSE": TWSE_PRICE_PAYLOAD,
                    "TPEx": TPEX_PRICE_PAYLOAD,
                },
            },
            "max_records": 10,
        },
        trace_id="trace-openapi-daily-refresh",
    )
    store.append_normalized_records(openapi_records, ingest_run_id="ingest-today-openapi", observed_at="2026-06-10T08:00:00Z")

    reloaded = LatestMarketSnapshotStore(snapshot_path)
    assert reloaded.get("2330.TW").closes == (950.0, 955.0)
    assert reloaded.get("3105.TWO").closes == (117.0, 118.5)

    # Verify OpenAPI endpoints are retained for daily price, margin, lending, day trading, and TPEx institutional flow
    by_ds_venue = {(ep["dataset"], ep["venue"]): ep["endpoint"] for ep in TAIWAN_OFFICIAL_ENDPOINTS}
    assert by_ds_venue[("tw_price_daily", "TWSE")] == "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL"
    assert by_ds_venue[("tw_price_daily", "TPEx")] == "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"
    assert by_ds_venue[("tw_institutional_flow", "TPEx")] == "https://www.tpex.org.tw/openapi/v1/tpex_3insti_daily_trading"
    assert by_ds_venue[("tw_margin_short_balance", "TWSE")] == "https://openapi.twse.com.tw/v1/exchangeReport/MI_MARGN"
    assert by_ds_venue[("tw_margin_short_balance", "TPEx")] == "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_margin_balance"
    assert by_ds_venue[("tw_securities_lending", "TWSE")] == "https://openapi.twse.com.tw/v1/SBL/TWT96U"
    assert by_ds_venue[("tw_securities_lending", "TPEx")] == "https://www.tpex.org.tw/openapi/v1/tpex_margin_sbl"
    assert by_ds_venue[("tw_day_trading", "TWSE")] == "https://openapi.twse.com.tw/v1/exchangeReport/TWTB4U"
    assert by_ds_venue[("tw_day_trading", "TPEx")] == "https://www.tpex.org.tw/openapi/v1/tpex_securities"


def test_holiday_calendar_is_sourced_from_twse_openapi_endpoint() -> None:
    """AC6: The holiday calendar is sourced from the TWSE OpenAPI endpoint."""
    from services.source_ingestion.connectors.taiwan_official import TWSE_HOLIDAY_SCHEDULE_OPENAPI_ENDPOINT

    adapter = TaiwanOfficialMarketDatasetAdapter(max_records=10)
    assert adapter.holiday_calendar_endpoint() == "https://openapi.twse.com.tw/v1/holidaySchedule/holidaySchedule"
    assert TWSE_HOLIDAY_SCHEDULE_OPENAPI_ENDPOINT == "https://openapi.twse.com.tw/v1/holidaySchedule/holidaySchedule"

    records = adapter.records_from_payload(
        "tw_holiday_calendar",
        "TWSE",
        [
            {"Date": "1150101", "Name": "中華民國開國紀念日", "Weekday": "四", "Description": "休市"},
            {"Date": "1150217", "Name": "農曆除夕及春節", "Weekday": "二", "Description": "休市"},
        ],
        trace_id="trace-holiday-openapi",
    )
    assert len(records) == 2
    assert records[0].metadata["dataset"] == "tw_holiday_calendar"
    assert records[0].metadata["api_endpoint"] == "https://openapi.twse.com.tw/v1/holidaySchedule/holidaySchedule"
    assert records[0].metadata["normalized_row"]["date"] == "2026-01-01"
    assert records[0].metadata["normalized_row"]["name"] == "中華民國開國紀念日"




@pytest.mark.parametrize("venue,fixture,code_key,industry_key", [
    ("TWSE", "twse", "公司代號", "產業別"),
    ("TPEx", "tpex", "SecuritiesCompanyCode", "SecuritiesIndustryCode"),
])
def test_recorded_company_profiles_through_provider_refresh_and_storage(
    tmp_path, monkeypatch, venue, fixture, code_key, industry_key,
):
    from datetime import datetime, timedelta
    import json
    from pathlib import Path
    from types import SimpleNamespace
    from services.source_ingestion.connectors import taiwan_official as tw
    from services.source_ingestion.feature_catalogue import observations_from_row, read_feature_series
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter

    recording = json.loads((Path(__file__).parent / "fixtures" / f"{fixture}_company_profile_recorded.json").read_text())
    stamp = recording["recorded_at"]
    monkeypatch.setattr(tw, "_utc_now", lambda: stamp)

    class RecordedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone(tz)

    monkeypatch.setattr(tw, "datetime", RecordedClock)
    seen = []

    def official(request, **kwargs):
        seen.append(request.full_url)
        return recording["records"]

    monkeypatch.setattr(tw, "_fetch_official", official)
    connector = TaiwanOfficialMarketDatasetAdapter().connector()
    records = execute_provider_owned_adapter(
        connector=connector,
        fetch={"adapter": "TaiwanOfficialMarketDatasetAdapter.records_from_payload",
               "request": {"dataset": "tw_industry_classification", "venues": [venue]}, "max_records": 50},
        trace_id="recorded-industry-refresh",
    )
    assert seen == [recording["source_url"]]
    assert len(records) == len(recording["records"])
    expected = {r[code_key]: int(r[industry_key]) for r in recording["records"]}
    observations = []
    for record in records:
        row = record.metadata["normalized_row"]
        assert row["industry_code"] == expected[row["symbol"]]
        assert row["available_time"] == row["observed_at"] == row["ingest_time"] == stamp
        assert row["event_time"] == "2026-11-12"
        observations.extend(observations_from_row("tw_industry_classification", row))
    assert not read_feature_series(observations, "tw_industry_classification", "industry_code", decision_time="2026-11-11")
    assert not read_feature_series(observations, "tw_industry_classification", "industry_code", decision_time="2026-11-12T14:27:00Z")
    instant = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    assert not read_feature_series(observations, "tw_industry_classification", "industry_code", decision_time=instant - timedelta(microseconds=1))
    assert len(read_feature_series(observations, "tw_industry_classification", "industry_code", decision_time=instant)) == len(records)
    assert len(read_feature_series(observations, "tw_industry_classification", "industry_code", decision_time="2026-11-13")) == len(records)
    writer = MarketDataStorageWriter(tmp_path)
    manifest = writer.write_run(result=SimpleNamespace(records=records, run=SimpleNamespace(ingest_run_id="observed-1")), connector=connector)
    ref = manifest.normalized_refs[0]
    assert ref["date"] == "2026-11-12"
    assert Path(ref["uri"]).is_file()
    stored = [json.loads(line)["metadata"]["normalized_row"] for line in Path(ref["uri"]).read_text().splitlines()]
    assert [r["industry_code"] for r in stored] == [r.metadata["normalized_row"]["industry_code"] for r in records]


def test_company_profile_missing_industry_is_not_imputed():
    import json
    from pathlib import Path
    from services.source_ingestion.connectors.taiwan_official import normalize_industry_classification_rows
    recording = json.loads((Path(__file__).parent / "fixtures/tpex_company_profile_recorded.json").read_text())
    row = dict(recording["records"][0])
    row.pop("SecuritiesIndustryCode")  # explicit missing-field fault on real response
    assert normalize_industry_classification_rows("TPEx", [row], source_dataset="mopsfin_t187ap03_O",
        api_endpoint=recording["source_url"], ingest_time=recording["recorded_at"]) == ()


def test_recorded_chip_profiles_dispatch_existing_adapters_and_store_raw_values(tmp_path, monkeypatch):
    import json
    from pathlib import Path
    from types import SimpleNamespace
    from services.source_ingestion.connector_definitions import TW_CHIP_REFRESH_PROFILES
    from services.source_ingestion.persona_source_reconciler import chip_profile_provider
    from services.source_ingestion.provider_adapters import execute_provider_owned_adapter
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter
    from datetime import datetime as _dt
    from services.source_ingestion.connectors import taiwan_official as tw

    # One second before MI_MARGN starts rebuilding for 12/28: a second clock read could cross the boundary.
    class PinnedClock(_dt):
        @classmethod
        def now(cls, tz=None):
            return _dt.fromisoformat('2026-12-29T05:23:15+08:00').astimezone(tz)

    monkeypatch.setattr(tw, 'datetime', PinnedClock)
    evidence = json.loads((Path(__file__).parents[3] / 'docs/deployment/evidence/REGIME-DATA-TW-CHIP-SCHEDULE-20261114/evidence.json').read_text())
    monkeypatch.delenv('SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS', raising=False)
    monkeypatch.delenv('SOURCE_INGEST_TW_HISTORY_SYMBOLS', raising=False)
    writer = MarketDataStorageWriter(tmp_path / 'market')
    # FinMind fundamentals are symbol-keyed and covered by test_finmind_fundamentals.py.
    chip_profiles = {k: v for k, v in TW_CHIP_REFRESH_PROFILES.items() if v['base'] != 'tw-finmind-fundamentals' and not v.get('company_profile')}
    for index, (cid, profile) in enumerate(chip_profiles.items()):
        adapter = chip_profile_provider(cid)
        fetch = dict(adapter.fetch_config())
        fetch['request'] = {**fetch['request'], **{k: v for k, v in profile.items() if k in ('dataset', 'venues', 'contracts')}}
        venue = profile.get('venues', ['TAIFEX'])[0]
        if profile['dataset'] == 'taifex_tx_daily':  # Recorded by REGIME-DATA-TAIFEX-TX-DAILY-20261114.
            recorded = {'payload': json.loads((Path(__file__).parent / 'fixtures' / 'taifex_daily_market_report_fut_tx_20261113.json').read_text())['payload']}
        else:
            recorded = next(r for r in evidence['recorded_responses'] if (r['dataset'], r['venue']) == (profile['dataset'], venue))
        fetch['request']['payload'] = recorded['payload']
        records = execute_provider_owned_adapter(connector=adapter.connector(), fetch=fetch, trace_id='recorded-chip')
        assert records
        assert all(r.connector_id == cid and r.metadata['dataset'] == profile['dataset'] for r in records)
        assert all(r.metadata['raw_row'] in recorded['payload'] for r in records)
        if venue == 'TWSE':
            # TW-OFFICIAL-CHIP-FULL-MARKET-AND-SESSION-DATE-20261120: a date-less MI_MARGN row takes the session
            # of the shared published-session rule at fetch time (never empty, never the fetch date).
            # 12/24 is the last published session: 12/25 is a holiday, 12/26-27 a weekend.
            assert all(r.metadata['date'] == '2026-12-24' for r in records)
        result = SimpleNamespace(records=records, run=SimpleNamespace(ingest_run_id=f'chip-{index}'))
        # Use the existing persistence contract; no fixture-generated market observations.
        manifest = writer.write_run(connector=adapter.connector(), result=result)
        assert manifest.normalized_refs
        assert manifest.raw_refs


# --- taifex_tx_daily: TX/MTX daily price, volume and open interest -------------------------------

_TX_FIXTURE = (
    _Path(__file__).resolve().parent / "fixtures" / "taifex_daily_market_report_fut_tx_20261113.json"
)


def _tx_recorded() -> list[dict]:
    return _json.loads(_TX_FIXTURE.read_text(encoding="utf-8"))["payload"]


def _tx_row(rows, contract: str, month: str, session: str) -> dict:
    return next(
        r for r in rows
        if (r["contract"], r["contract_month"], r["trading_session"]) == (contract, month, session)
    )


def test_taifex_tx_daily_keeps_regular_and_after_hours_rows_distinct() -> None:
    adapter = _tw_official.TaifexDerivativesChipAdapter(dataset="taifex_tx_daily", contracts=["TX", "MTX"])
    rows = adapter.normalized_rows_from_payload(_tx_recorded())
    assert {r["contract"] for r in rows} == {"TX", "MTX"}
    assert {r["trading_session"] for r in rows} == {"regular", "after_hours"}
    assert all(r["dataset"] == "taifex_tx_daily" and r["date"] == "2026-11-13" for r in rows)
    assert len({r["contract_id"] for r in rows}) == len(rows)
    assert all("/" not in r["contract_month"] for r in rows)

    regular = _tx_row(rows, "TX", "202611", "regular")
    assert (regular["open_price"], regular["high_price"], regular["low_price"], regular["last_price"]) == (
        43925.0, 44824.0, 43692.0, 43834.0,
    )
    assert (regular["settlement_price"], regular["volume"], regular["open_interest"]) == (43839.0, 94919, 105228)
    assert regular["raw_row"]["SettlementPrice"] == "43839"
    after = _tx_row(rows, "TX", "202611", "after_hours")
    # Source values are kept: no settlement or open interest is invented for after-hours.
    assert after["settlement_price"] is None and after["open_interest"] is None
    assert after["volume"] == 79972 and after["raw_row"]["OpenInterest"] == "-"
    assert after["available_time"] > regular["available_time"]
    assert any(r["contract_month_kind"] == "weekly" for r in rows)


def test_taifex_tx_daily_rows_are_selected_before_any_record_cap() -> None:
    payload = _tx_recorded()
    non_tx = [r for r in payload if r["Contract"] not in ("TX", "MTX")]
    tx = [r for r in payload if r["Contract"] in ("TX", "MTX")]
    padded = (non_tx * 200)[:1500] + tx  # TX rows sit after far more than max_records other rows
    adapter = _tw_official.TaifexDerivativesChipAdapter(dataset="taifex_tx_daily", contracts=["TX", "MTX"])
    assert len(adapter.normalized_rows_from_payload(padded, max_records=100)) > 0
    with pytest.raises(SourceEvidenceError, match="refusing to truncate"):
        adapter.normalized_rows_from_payload(tx, max_records=3)


def test_taifex_tx_daily_fetch_filters_before_cap(monkeypatch) -> None:
    payload = _tx_recorded()
    tx = [r for r in payload if r["Contract"] in ("TX", "MTX")]
    padded = [r for r in payload if r["Contract"] not in ("TX", "MTX")] * 50 + tx
    seen: list[str] = []

    def fake_fetch(request, *, caller, timeout_seconds, max_bytes, parse):
        seen.append(request.full_url)
        return parse(_json.dumps(padded).encode("utf-8"))

    monkeypatch.setattr(_tw_official, "_fetch_official", fake_fetch)
    adapter = _tw_official.TaifexDerivativesChipAdapter(dataset="taifex_tx_daily", contracts=["TX", "MTX"])
    fetched = adapter.fetch_payload()
    assert seen == ["https://openapi.taifex.com.tw/v1/DailyMarketReportFut"]
    assert len(fetched) == len(tx) and {r["Contract"] for r in fetched} == {"TX", "MTX"}


def test_taifex_tx_rows_never_enter_the_single_stock_futures_dataset() -> None:
    payload = _ssf_payload()
    baseline = _tw_official.TaifexDerivativesChipAdapter().normalized_rows_from_payload(
        payload, dataset="taifex_ssf_contracts"
    )
    mixed = dict(payload, DailyMarketReportFut=list(payload["DailyMarketReportFut"]) + _tx_recorded())
    rows = _tw_official.TaifexDerivativesChipAdapter().normalized_rows_from_payload(
        mixed, dataset="taifex_ssf_contracts"
    )
    assert {r["contract"] for r in rows}.isdisjoint({"TX", "MTX"})
    assert [r["contract_id"] for r in rows] == [r["contract_id"] for r in baseline]
    assert _tw_official._SSF_CONTRACT_CODE.pattern == "^[A-Z]{2}F$"
    assert not any(_tw_official._SSF_CONTRACT_CODE.match(c) for c in ("TX", "MTX"))


def test_taifex_tx_daily_fails_closed_on_changed_or_missing_tables() -> None:
    adapter = _tw_official.TaifexDerivativesChipAdapter(dataset="taifex_tx_daily", contracts=["TX", "MTX"])
    tx = [r for r in _tx_recorded() if r["Contract"] in ("TX", "MTX")]
    with pytest.raises(SourceEvidenceError, match="no rows"):
        adapter.normalized_rows_from_payload([])
    with pytest.raises(SourceEvidenceError, match="no TX or MTX"):
        adapter.normalized_rows_from_payload([r for r in _tx_recorded() if r["Contract"] not in ("TX", "MTX")])
    dropped = [{k: v for k, v in r.items() if k != "OpenInterest"} for r in tx]
    with pytest.raises(SourceEvidenceError, match="format changed"):
        adapter.normalized_rows_from_payload(dropped)
    with pytest.raises(SourceEvidenceError, match="trading session"):
        adapter.normalized_rows_from_payload([dict(tx[0], TradingSession="X")])
    with pytest.raises(SourceEvidenceError, match="contract month"):
        adapter.normalized_rows_from_payload([dict(tx[0], **{"ContractMonth(Week)": "ABC"})])


def test_taifex_tx_daily_records_carry_schema_and_are_declared() -> None:
    from services.source_ingestion.connector_definitions import TW_CHIP_REFRESH_PROFILES, get_connector_definition

    adapter = _tw_official.TaifexDerivativesChipAdapter(dataset="taifex_tx_daily", contracts=["TX", "MTX"])
    records = adapter.records_from_payload(_tx_recorded())
    assert records and all(r.metadata["schema_hash"] == "tw_taifex_tx_daily.v1" for r in records)
    assert all(r.source_id.startswith("tw-taifex:taifex_tx_daily:") for r in records)
    assert len({r.source_id for r in records}) == len(records)
    assert "taifex_tx_daily" in get_connector_definition("tw-taifex-futures-options-chip").datasets
    assert TW_CHIP_REFRESH_PROFILES["tw-taifex-tx-daily"]["dataset"] == "taifex_tx_daily"
    assert get_connector_definition("tw-taifex-tx-daily").datasets == ("taifex_tx_daily",)


def test_adapter_listing_filter_skips_unlisted_and_counts_and_rollback_restores():
    """SOURCE-WARRANT-LISTING-EXPIRY-20261117: a tw_price_daily row in no current listing is not stored."""
    from services.source_ingestion.security_listing import ListingFilter

    payload = [
        {"Date": "1150210", "Code": "2330", "ClosingPrice": "950.00"},
        {"Date": "1150210", "Code": "030002", "ClosingPrice": "0.50"},  # expired warrant, in no listing
        {"Date": "1150210", "Code": "030001", "ClosingPrice": "0.80"},  # listed warrant
    ]
    flt = ListingFilter(listed=frozenset({"2330", "030001"}), listing_date="2026-11-16")
    adapter = TaiwanOfficialMarketDatasetAdapter(max_records=10, listing_filter=flt)
    recs = adapter.records_from_payload("tw_price_daily", "TWSE", payload, trace_id="t")
    assert sorted(r.metadata["normalized_row"]["symbol_canonical"] for r in recs) == ["030001.TWSE", "2330.TWSE"]
    assert flt.skipped_not_listed_count == 1
    off = TaiwanOfficialMarketDatasetAdapter(max_records=10, listing_filter=ListingFilter(listed=frozenset(), enabled=False))
    assert len(off.records_from_payload("tw_price_daily", "TWSE", payload, trace_id="t")) == 3
    # other datasets are never filtered by the price listing rule
    assert TaiwanOfficialMarketDatasetAdapter(max_records=10).records_from_payload("tw_price_daily", "TWSE", payload, trace_id="t")


def test_bounded_cash_job_parameters_preserve_row_dates_and_leave_older_row_pending(
    cash_priorities, tmp_path
) -> None:
    """TW-OFFICIAL-PENDING-CASH-REQUEST-BINDING-20261204: run_date in job_parameters never stamps as_of_date."""
    from services.source_ingestion.market_data_storage import _date_for_record
    from services.source_ingestion.tests.test_tw_close_reconcile import DAILY_QUOTES_URL, _collector_records, _row

    request = _two_venue_cash_request(("TWSE", "TPEx"), tpex_codes=(*map(str, range(4001, 4105)), "4563", "6488", "8069"))
    # Simulate 8069.TPEX returning only an older official session (2026-06-22) while 4563 & 6488 return 2026-06-23.
    for row in request["payloads"]["TPEx"]:
        if row["SecuritiesCompanyCode"] == "8069":
            row["Date"] = "1150622"

    job_parameters = {
        "schema_version": "active_universe_ingest_job.v1",
        "connector_id": "tw-twse-tpex-official-market",
        "dataset": "tw_price_daily",
        "run_date": "2026-06-23",
        "symbols": ["4563.TPEX", "6488.TPEX", "8069.TPEX"],
    }
    records = execute_provider_owned_adapter(
        connector=TaiwanOfficialMarketDatasetAdapter(max_records=100).connector(),
        fetch={
            "adapter": "TaiwanOfficialMarketDatasetAdapter",
            "adapter_config": {"max_records": 100},
            "request": request,
            "max_records": 100,
        },
        job_parameters=job_parameters,
        trace_id="trace-pending-cash-job-params",
    )
    assert len(records) == 100
    for rec in records:
        row_date = str(rec.metadata["normalized_row"]["date"])
        assert "as_of_date" not in rec.metadata
        assert _date_for_record(rec) == row_date
        assert rec.metadata["ingest_job"]["run_date"] == "2026-06-23"

    older_8069 = next(r for r in records if r.metadata["symbol_canonical"] == "8069.TPEX")
    assert older_8069.metadata["normalized_row"]["date"] == "2026-06-22"
    assert older_8069.metadata["event_time"] == "2026-06-22"

    # Persist into snapshot store holding provisional 2026-06-23 closes for all 3 TPEx symbols:
    # 4563 & 6488 reconcile to official; 8069 keeps its 2026-06-23 collector close truthfully pending.
    store = LatestMarketSnapshotStore(tmp_path / "snapshots.jsonl")
    for sym in ("4563.TPEX", "6488.TPEX", "8069.TPEX"):
        code = sym.rsplit(".", 1)[0]
        store.append_normalized_records(
            _collector_records(
                tmp_path,
                [{**_row("2026-06-23", 999.0, url=DAILY_QUOTES_URL), "symbol": code, "exchange": "TPEX"}],
                source_id="collector-tw-tpex-price-history",
            ),
            ingest_run_id=f"collector-{code}",
            observed_at="2026-06-23T07:00:00Z",
        )
    store.append_normalized_records(records, ingest_run_id="official-bound", observed_at="2026-06-24T01:00:00Z")
    reloaded = LatestMarketSnapshotStore(store.path)
    for reconciled_sym in ("4563.TPEX", "6488.TPEX"):
        snap = reloaded.get(reconciled_sym)
        assert snap.closes[-1] == 118.5
        assert not snap.lineage.get("collector_close")
        comp = snap.to_public_dict()["close_reconciliation"]
        assert comp["compared"] == 1 and comp["mismatched"] == 1 and comp["mismatches"][0]["kept"] == "official"
    pending_snap = reloaded.get("8069.TPEX")
    assert any(entry.get("trade_date") == "2026-06-23" for entry in (pending_snap.lineage.get("collector_close") or []))
    assert pending_snap.closes[-1] == 999.0


def test_bounded_cash_job_parameters_suspended_pending_symbol_raises_typed_error(cash_priorities) -> None:
    """A suspended/unavailable requested pending symbol fails with typed SourceEvidenceError."""
    request = _two_venue_cash_request(("TWSE", "TPEx"), tpex_codes=(*map(str, range(4001, 4105)), "4563", "6488", "8069"))
    for row in request["payloads"]["TPEx"]:
        if row["SecuritiesCompanyCode"] == "8069":
            row["Close"] = "---"

    with pytest.raises(SourceEvidenceError, match="requested Taiwan daily symbols: 8069.TPEX"):
        execute_provider_owned_adapter(
            connector=TaiwanOfficialMarketDatasetAdapter(max_records=100).connector(),
            fetch={
                "adapter": "TaiwanOfficialMarketDatasetAdapter",
                "adapter_config": {"max_records": 100},
                "request": request,
                "max_records": 100,
            },
            job_parameters={
                "connector_id": "tw-twse-tpex-official-market",
                "dataset": "tw_price_daily",
                "run_date": "2026-06-23",
                "symbols": ["4563.TPEX", "6488.TPEX", "8069.TPEX"],
            },
            trace_id="trace-suspended-pending",
        )


def test_governed_calendar_2027_is_twse_only_and_tpex_is_not_relabelled() -> None:
    from services.source_ingestion.connectors.taiwan_official import (
        governed_taiwan_calendar_evidence,
        governed_taiwan_calendar_last_date,
    )

    assert governed_taiwan_calendar_last_date() == "2027-12-31"
    for venue in ("TPEx", "TPEX"):
        assert governed_taiwan_calendar_evidence(venue=venue, trade_date="2026-12-31") is None
        assert governed_taiwan_calendar_evidence(venue=venue, trade_date="2027-06-09") is None
    boundary = governed_taiwan_calendar_evidence(venue="TWSE", trade_date="2026-12-31")
    assert boundary["coverage_end"] >= "2027-01-04" and "2027-01-01" in boundary["holidays"]
    assert "2027-01-04" in boundary["trading_days"]
    assert "2027-06-09" in governed_taiwan_calendar_evidence(venue="TWSE", trade_date="2027-06-09")["holidays"]


import json
from datetime import date, timezone
from pathlib import Path


# --- TW-INDUSTRY-CLASSIFICATION-HOSTED-REFRESH-20261210 ------------------------------------------------------------
_IND_TWSE = "tw-official-twse-industry-classification"
_IND_TPEX = "tw-official-tpex-industry-classification"


def _industry_payload(venue, count, *, report="1151209", code_for=lambda i: f"{(i % 31) + 1:02d}", extra=()):
    """Hosted-shaped provider response: TWSE 33 fields / TPEx 32 fields per company, ~1.2 KB each."""
    rows = []
    for i in range(count):
        if venue == "TWSE":
            row = {"出表日期": report, "公司代號": f"{1101 + i}" if i else "2330", "公司名稱": f"公司{i}",
                   "公司簡稱": f"S{i}", "產業別": code_for(i)}
            row.update({f"欄位{n}": "x" * 30 for n in range(28)})
        else:
            row = {"Date": report, "SecuritiesCompanyCode": f"{3000 + i}" if i else "6488", "CompanyName": f"櫃買{i}",
                   "CompanyAbbreviation": f"T{i}", "SecuritiesIndustryCode": code_for(i)}
            row.update({f"Field{n}": "x" * 30 for n in range(27)})
        rows.append(row)
    for n, bad in enumerate(extra):
        key = ("公司代號", "產業別") if venue == "TWSE" else ("SecuritiesCompanyCode", "SecuritiesIndustryCode")
        rows.append({"出表日期" if venue == "TWSE" else "Date": report, key[0]: f"9{n:03d}", key[1]: bad})
    return rows


class _Clock:
    """Fixed observation clock for normalize_industry_classification_rows (it reads tw.datetime.now)."""

    def __init__(self, tw, monkeypatch):
        from datetime import datetime
        self.value = datetime(2026, 12, 10, 2, 0, tzinfo=timezone.utc)
        clock = self

        class Fixed(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock.value.astimezone(tz) if tz else clock.value

        monkeypatch.setattr(tw, "datetime", Fixed)
        monkeypatch.setattr(tw, "_utc_now", lambda: clock.value.isoformat().replace("+00:00", "Z"))


def _industry_run(cid, payload, writer, run_id, *, max_records=None):
    from types import SimpleNamespace
    from services.source_ingestion.persona_source_reconciler import chip_profile_provider
    from services.source_ingestion.connector_definitions import TW_CHIP_REFRESH_PROFILES

    adapter = chip_profile_provider(cid)
    fetch = dict(adapter.fetch_config())
    fetch["request"] = {**fetch["request"], "dataset": "tw_industry_classification",
                        "venues": TW_CHIP_REFRESH_PROFILES[cid]["venues"], "payload": payload}
    records = execute_provider_owned_adapter(connector=adapter.connector(), fetch=fetch, trace_id=run_id)
    manifest = writer.write_run(result=SimpleNamespace(records=records, run=SimpleNamespace(ingest_run_id=run_id)),
                                connector=adapter.connector())
    return records, manifest


def _tree(root):
    return sorted(p for p in Path(root).rglob("*") if p.is_file())


def test_industry_profiles_are_whole_market_company_profiles_in_the_existing_chip_path():
    from services.source_ingestion.connector_definitions import TW_CHIP_REFRESH_PROFILES, get_connector_definition
    from services.source_ingestion.chip_publication_schedule import (
        CHIP_PUBLICATION_SCHEDULES, COMPANY_PROFILE_CONNECTORS, FULL_MARKET_CHIP_CONNECTORS)
    from services.source_ingestion.persona_source_reconciler import chip_profile_provider

    assert COMPANY_PROFILE_CONNECTORS == {_IND_TWSE, _IND_TPEX}
    assert not COMPANY_PROFILE_CONNECTORS & set(CHIP_PUBLICATION_SCHEDULES)       # no publication schedule
    assert not COMPANY_PROFILE_CONNECTORS & FULL_MARKET_CHIP_CONNECTORS           # not a trading session
    for cid, venue in ((_IND_TWSE, "TWSE"), (_IND_TPEX, "TPEx")):
        profile = TW_CHIP_REFRESH_PROFILES[cid]
        assert (profile["base"], profile["dataset"], profile["venues"]) == (
            "tw-twse-tpex-official-market", "tw_industry_classification", [venue])
        assert profile["max_records"] == 3000
        assert get_connector_definition(cid).default_limits["max_records"] == 3000
        assert chip_profile_provider(cid).fetch_config()["max_records"] == 3000


@pytest.mark.parametrize("cid,venue,count", [(_IND_TWSE, "TWSE", 1098), (_IND_TPEX, "TPEx", 900)])
def test_whole_market_is_stored_in_one_run_and_invalid_codes_are_counted_not_stored(tmp_path, monkeypatch, cid, venue, count):
    from services.source_ingestion.connectors import taiwan_official as tw
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter

    _Clock(tw, monkeypatch)
    payload = _industry_payload(venue, count, extra=("", "00", "A1", "123"))
    records, manifest = _industry_run(cid, payload, MarketDataStorageWriter(tmp_path), "run-1")
    assert len(records) == count                                    # every valid company, none cut at 500
    assert {r.metadata["provider_row_count"] for r in records} == {count + 4}
    assert {r.metadata["rejected_invalid_industry_code_count"] for r in records} == {4}
    assert {r.metadata["provider_listed_count"] for r in records} == {count}
    assert manifest.to_dict()["summary"]["normalized_row_count"] == count
    stored = [json.loads(l) for ref in manifest.normalized_refs for l in Path(ref["uri"]).read_text().splitlines()]
    assert len(stored) == count and not any(s["metadata"]["symbol"].startswith("9") for s in stored)
    # only what the readers need plus provenance is kept (33 provider fields are not stored)
    row = stored[0]["metadata"]["normalized_row"]
    assert "raw_row" not in row and not any(k.startswith(("欄位", "Field")) for k in json.dumps(stored[0], ensure_ascii=False).split('"'))
    assert row["source_dataset"] and row["api_endpoint"] and row["observed_at"]


def test_response_larger_than_the_profile_budget_fails_instead_of_being_cut(tmp_path, monkeypatch):
    from services.source_ingestion.connectors import taiwan_official as tw
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter

    _Clock(tw, monkeypatch)
    with pytest.raises(SourceEvidenceError, match="refusing to truncate"):
        _industry_run(_IND_TWSE, _industry_payload("TWSE", 3001), MarketDataStorageWriter(tmp_path), "run-big")
    assert not _tree(tmp_path)                                       # nothing stored from a failed run
    records, _ = _industry_run(_IND_TWSE, _industry_payload("TWSE", 3000), MarketDataStorageWriter(tmp_path), "run-3000")
    assert len(records) == 3000


def test_unchanged_classification_writes_no_new_file_and_a_change_stores_the_complete_list(tmp_path, monkeypatch):
    from services.source_ingestion.connectors import taiwan_official as tw
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter

    clock = _Clock(tw, monkeypatch)
    writer = MarketDataStorageWriter(tmp_path)
    _, first = _industry_run(_IND_TWSE, _industry_payload("TWSE", 1098), writer, "d1")
    files_after_first = _tree(tmp_path)
    assert len(files_after_first) == 2 and first.normalized_refs[0]["date"] == "2026-12-10"   # raw + normalized
    # next days: the report date and the observation time change, the codes do not -> no new data file
    for day in range(11, 25):
        clock.value = clock.value.replace(day=day)
        _, manifest = _industry_run(_IND_TWSE, _industry_payload("TWSE", 1098, report=f"11512{day:02d}"), writer, f"d{day}")
        assert manifest.normalized_refs == () and manifest.raw_refs == ()
        assert manifest.to_dict()["summary"]["unchanged_company_profile_venues"] == ["TWSE"]
    assert _tree(tmp_path) == files_after_first
    # one company changes -> the whole TWSE list is stored under the new observation time
    clock.value = clock.value.replace(day=25)
    changed = _industry_payload("TWSE", 1098, report="1151225", code_for=lambda i: "17" if i == 5 else f"{(i % 31) + 1:02d}")
    _, manifest = _industry_run(_IND_TWSE, changed, writer, "d25")
    assert manifest.normalized_refs[0]["date"] == "2026-12-25" and manifest.normalized_refs[0]["row_count"] == 1098
    # a different venue is judged independently: TPEx has nothing stored yet -> stored
    _, tpex = _industry_run(_IND_TPEX, _industry_payload("TPEx", 900), writer, "t1")
    assert tpex.normalized_refs[0]["row_count"] == 900


def test_point_in_time_and_readers_on_a_hosted_shaped_store_after_30_days(tmp_path, monkeypatch):
    """Criteria 5 and 6: nothing before the first observation, the old code before a change, 2330=24 and a TPEx
    company from the stored form through both readers, unchanged after 30 days without any change."""
    from services.execution.lean_runtime.instrument_candidates import read_industry_classifications
    from services.registry.sector_features import classification_at
    from services.source_ingestion.connectors import taiwan_official as tw
    from services.source_ingestion.feature_catalogue import observations_from_row
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter, normalized_dataset_base

    clock = _Clock(tw, monkeypatch)
    writer = MarketDataStorageWriter(tmp_path)
    for cid, venue, count in ((_IND_TWSE, "TWSE", 1098), (_IND_TPEX, "TPEx", 900)):
        _industry_run(cid, _industry_payload(venue, count, code_for=lambda i: "24" if i == 0 else f"{(i % 20) + 1:02d}"),
                      writer, f"first-{venue}")
    first_observed = "2026-12-10T02:00:00Z"
    for day in range(11, 41):                                         # 30 days, no change
        clock.value = clock.value.replace(month=12 if day <= 31 else 1, day=day if day <= 31 else day - 31,
                                          year=2026 if day <= 31 else 2027)
        for cid, venue, count in ((_IND_TWSE, "TWSE", 1098), (_IND_TPEX, "TPEx", 900)):
            _industry_run(cid, _industry_payload(venue, count, code_for=lambda i: "24" if i == 0 else f"{(i % 20) + 1:02d}"),
                          writer, f"d{day}-{venue}")
    assert len(_tree(tmp_path)) == 4                                  # 2 venues x (raw + normalized), once
    got = read_industry_classifications(tmp_path)
    assert got["2330"] == "24" and got["6488"] == "24" and len(got) == 1098 + 900
    assert read_industry_classifications(tmp_path, underlying="2330") == {"2330": "24"}
    assert read_industry_classifications(tmp_path, as_of_trading_day="2026-12-09") is None   # nothing before the first observation
    assert normalized_dataset_base(tmp_path, "tw_industry_classification").is_dir()
    observations = []
    for path in normalized_dataset_base(tmp_path, "tw_industry_classification").rglob("*.jsonl"):
        for line in path.read_text().splitlines():
            observations.extend(observations_from_row("tw_industry_classification", json.loads(line)["metadata"]["normalized_row"]))
    classified = classification_at(observations, decision_time="2027-01-10")
    assert classified["2330.TWSE"]["value"] == 24 and classified["6488.TPEX"]["value"] == 24
    assert not classification_at(observations, decision_time="2026-12-09")
    assert not classification_at(observations, decision_time="2026-12-10T01:59:59Z")
    assert first_observed  # observation time is the fetch time, not a backfill


def test_point_in_time_read_before_a_change_still_returns_the_old_code(tmp_path, monkeypatch):
    from services.execution.lean_runtime.instrument_candidates import read_industry_classifications
    from services.source_ingestion.connectors import taiwan_official as tw
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter

    clock = _Clock(tw, monkeypatch)
    writer = MarketDataStorageWriter(tmp_path)
    _industry_run(_IND_TWSE, _industry_payload("TWSE", 50, code_for=lambda i: "24" if i == 0 else "01"), writer, "a")
    clock.value = clock.value.replace(day=20)
    _industry_run(_IND_TWSE, _industry_payload("TWSE", 50, code_for=lambda i: "25" if i == 0 else "01"), writer, "b")
    assert read_industry_classifications(tmp_path, underlying="2330") == {"2330": "25"}
    assert read_industry_classifications(tmp_path, underlying="2330", as_of_trading_day="2026-12-19") == {"2330": "24"}
    assert read_industry_classifications(tmp_path, underlying="2330", as_of_trading_day="2026-12-20") == {"2330": "25"}


def test_stored_history_is_capped_per_venue_and_cleaned_with_its_raw_file(tmp_path, monkeypatch):
    from services.source_ingestion.connectors import taiwan_official as tw
    from services.source_ingestion.market_data_storage import INDUSTRY_RETAINED_LISTS_PER_VENUE, MarketDataStorageWriter

    clock = _Clock(tw, monkeypatch)
    writer = MarketDataStorageWriter(tmp_path)
    changes = INDUSTRY_RETAINED_LISTS_PER_VENUE + 3
    for n in range(changes):                                          # one change per day, every day
        clock.value = clock.value.replace(year=2026 + (n // 300), month=1 + (n % 300) // 28, day=1 + (n % 28))
        _industry_run(_IND_TWSE, _industry_payload("TWSE", 20, code_for=lambda i, n=n: f"{(n % 90) + 1:02d}" if i == 3 else "01"),
                      writer, f"r{n}")
    normalized = [p for p in _tree(tmp_path) if "normalized" in p.parts]
    raw = [p for p in _tree(tmp_path) if "raw" in p.parts]
    assert len(normalized) == len(raw) == INDUSTRY_RETAINED_LISTS_PER_VENUE
    assert all(f"r{n}.jsonl" not in {p.name for p in normalized} for n in range(3))   # the oldest three are gone


# --- PAPER-RISK-INDUSTRY-LATEST-LIST-20261210: the reader takes the newest stored list of EACH venue -------------------
_SHAPE = {"TWSE": (_IND_TWSE, 1098, "2330"), "TPEx": (_IND_TPEX, 900, "6488")}


def _code(venue, n=0):
    """Code of one company for change number ``n`` (0 = the first list): 2330 and 6488 are 24, one other company moves."""
    return lambda i: "24" if i == 0 else (f"{n + 10:02d}" if i == 5 and n else f"{(i % 20) + 1:02d}")


def _store(writer, clock, venue, *, n=0, at=None, drop=()):
    cid, count, _ = _SHAPE[venue]
    if at is not None:
        clock.value = at
    payload = _industry_payload(venue, count, code_for=_code(venue, n))
    key = "公司代號" if venue == "TWSE" else "SecuritiesCompanyCode"
    payload = [row for row in payload if row[key] not in drop]
    return _industry_run(cid, payload, writer, f"{venue}-{n}-{clock.value.isoformat()}")[1]


def _both_stored_on_the_first_day(tmp_path, monkeypatch):
    from services.source_ingestion.connectors import taiwan_official as tw
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter

    clock = _Clock(tw, monkeypatch)
    writer = MarketDataStorageWriter(tmp_path)
    _store(writer, clock, "TWSE")
    _store(writer, clock, "TPEx")
    return clock, writer


@pytest.mark.parametrize("changing,steady,steady_symbol", [("TPEx", "TWSE", "2330"), ("TWSE", "TPEx", "6488")])
def test_a_venue_that_did_not_change_is_still_read_after_the_other_changed_on_ten_later_days(
    tmp_path, monkeypatch, changing, steady, steady_symbol
):
    from services.execution.lean_runtime.instrument_candidates import clear_market_fact_cache, read_industry_classifications

    clear_market_fact_cache()
    clock, writer = _both_stored_on_the_first_day(tmp_path, monkeypatch)
    for n in range(1, 11):                                   # ten more days, each a new complete list of one venue
        _store(writer, clock, changing, n=n, at=clock.value.replace(day=10 + n))
    got = read_industry_classifications(tmp_path, as_of_trading_day="2026-12-20")
    assert got[steady_symbol] == "24" and got["2330"] == "24" and got["6488"] == "24"
    assert len(got) == 1098 + 900
    # 90 days without any write: nothing about the lists changes, the newest list of each venue is still the answer
    assert read_industry_classifications(tmp_path, underlying=steady_symbol, as_of_trading_day="2027-03-20") == {steady_symbol: "24"}
    assert len(read_industry_classifications(tmp_path, as_of_trading_day="2027-03-20")) == 1098 + 900


def test_after_90_days_without_a_write_both_venues_are_read(tmp_path, monkeypatch):
    from services.execution.lean_runtime.instrument_candidates import clear_market_fact_cache, read_industry_classifications

    clear_market_fact_cache()
    _both_stored_on_the_first_day(tmp_path, monkeypatch)
    got = read_industry_classifications(tmp_path, as_of_trading_day="2027-03-10")
    assert (got["2330"], got["6488"], len(got)) == ("24", "24", 1098 + 900)


def test_a_reclassification_is_seen_from_its_day_and_a_removed_company_is_gone(tmp_path, monkeypatch):
    from services.execution.lean_runtime.instrument_candidates import clear_market_fact_cache, read_industry_classifications

    clear_market_fact_cache()
    clock, writer = _both_stored_on_the_first_day(tmp_path, monkeypatch)
    _store(writer, clock, "TWSE", n=1, at=clock.value.replace(day=20), drop=("1110",))   # 1106 moves, 1110 delisted
    before = read_industry_classifications(tmp_path, as_of_trading_day="2026-12-19")
    after = read_industry_classifications(tmp_path, as_of_trading_day="2026-12-20")
    assert "1110" in before and "1110" not in after
    old = _industry_payload("TWSE", 1098, code_for=_code("TWSE", 0))[5]["公司代號"]
    assert (before[old], after[old]) == ("06", "11")
    assert before["6488"] == after["6488"] == "24" and len(after) == len(before) - 1


def test_a_list_observed_late_utc_belongs_to_the_next_taipei_day(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from services.execution.lean_runtime.instrument_candidates import clear_market_fact_cache, read_industry_classifications

    clear_market_fact_cache()
    clock, writer = _both_stored_on_the_first_day(tmp_path, monkeypatch)          # observed 2026-12-10T02:00Z
    late = datetime(2026, 12, 10, 22, 30, tzinfo=timezone.utc)                    # 2026-12-11 06:30 in Taipei
    _store(writer, clock, "TWSE", n=1, at=late)
    stored = sorted(p.parent.name for p in Path(tmp_path).rglob("*.jsonl") if "normalized" in p.parts)
    assert stored.count("date=2026-12-10") == 3                                   # partition = UTC date of the observation
    old = _industry_payload("TWSE", 1098)[5]["公司代號"]
    assert read_industry_classifications(tmp_path, underlying=old, as_of_trading_day="2026-12-10") == {old: "06"}
    assert read_industry_classifications(tmp_path, underlying=old, as_of_trading_day="2026-12-11") == {old: "11"}


def test_one_venue_missing_still_returns_the_other_and_warns_once_neither_is_none(tmp_path, monkeypatch, caplog):
    import logging
    from services.execution.lean_runtime.instrument_candidates import clear_market_fact_cache, read_industry_classifications
    from services.source_ingestion.connectors import taiwan_official as tw
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter

    clear_market_fact_cache()
    assert read_industry_classifications(tmp_path, as_of_trading_day="2026-12-10") is None
    clock = _Clock(tw, monkeypatch)
    writer = MarketDataStorageWriter(tmp_path)
    _store(writer, clock, "TWSE")
    with caplog.at_level(logging.WARNING):
        got = read_industry_classifications(tmp_path, as_of_trading_day="2026-12-10")
    assert len(got) == 1098 and got["2330"] == "24"
    warned = [r.getMessage() for r in caplog.records if "no readable industry classification list" in r.getMessage()]
    assert len(warned) == 1 and "TPEx" in warned[0] and "TWSE" not in warned[0]
    assert read_industry_classifications(tmp_path, as_of_trading_day="2026-12-09") is None   # before the first observation


def test_an_unreadable_file_is_logged_with_its_error_class_and_the_result_is_not_cached(tmp_path, monkeypatch, caplog):
    import logging
    from services.execution.lean_runtime.instrument_candidates import (
        clear_market_fact_cache, market_fact_cache_stats, read_industry_classifications)

    clear_market_fact_cache()
    clock, writer = _both_stored_on_the_first_day(tmp_path, monkeypatch)
    _store(writer, clock, "TWSE", n=1, at=clock.value.replace(day=12))
    newest = max((p for p in Path(tmp_path).rglob("*.jsonl") if "normalized" in p.parts), key=lambda p: p.parent.name)
    newest.write_text('{"metadata": {"normalized_row": {"venue": "TWSE"\n', encoding="utf-8")   # cut in the middle of a row
    with caplog.at_level(logging.WARNING):
        got = read_industry_classifications(tmp_path, as_of_trading_day="2026-12-20")
    assert got["2330"] == "24" and got["6488"] == "24"            # the older complete TWSE list answers
    assert any("JSONDecodeError" in r.getMessage() and newest.name in r.getMessage() for r in caplog.records)
    assert market_fact_cache_stats()["entries"] == 0               # not kept: the next call reads again
    newest.unlink()
    assert len(read_industry_classifications(tmp_path, as_of_trading_day="2026-12-20")) == 1098 + 900
    assert market_fact_cache_stats()["entries"] == 1


def test_the_stored_two_digit_text_is_returned_and_the_newest_list_is_the_only_file_opened(tmp_path, monkeypatch):
    from services.execution.lean_runtime.instrument_candidates import clear_market_fact_cache, read_industry_classifications
    from services.source_ingestion.market_data_storage import latest_stored_industry_codes

    clear_market_fact_cache()
    clock, writer = _both_stored_on_the_first_day(tmp_path, monkeypatch)
    for n in range(1, 6):
        _store(writer, clock, "TWSE", n=n, at=clock.value.replace(day=10 + n))
    first = _industry_payload("TWSE", 1098)[1]["公司代號"]                          # code_for(1) == "02"; i = 0 is 2330
    assert latest_stored_industry_codes(tmp_path, "TWSE")[first] == "02"
    opened = []
    real_open = Path.open
    monkeypatch.setattr(Path, "open", lambda self, *a, **k: (opened.append(self.name), real_open(self, *a, **k))[1])
    assert latest_stored_industry_codes(tmp_path, "TWSE") == latest_stored_industry_codes(tmp_path, "twse")
    assert len(opened) == 2                                                            # one file per call, 6 are stored
    opened.clear()
    assert latest_stored_industry_codes(tmp_path, "TWSE", as_of=date(2026, 12, 12))["2330"] == "24"
    assert len(opened) == 1
    codes = read_industry_classifications(tmp_path, as_of_trading_day="2026-12-20")
    assert codes[first] == "02" and codes["2330"] == "24"
    assert all(len(v) == 2 and v.isdigit() for v in codes.values())


def _synthetic_ssf_payload(underlyings: Sequence[str], months: Sequence[str], *, trade_date: str = "20261224", include_contracts: bool = True) -> dict:
    # Deterministic two-letter contract codes (AAF, ABF, ...) unique across >= 600 symbols.
    def _code(idx: int) -> str:
        return f"{chr(65 + idx // 26)}{chr(65 + idx % 26)}F"

    margins, market, units = [], [], {}
    for idx, underlying in enumerate(underlyings):
        code = _code(idx)
        units[code[:2]] = {"underlying_code": underlying, "unit": 2000, "is_etf": False}
        if not include_contracts:
            continue
        margins.append({
            "Date": trade_date,
            "Contract": code,
            "ContractName": f"SYN-{underlying}",
            "UnderlyingSecurityCode": underlying,
            "GroupLevel": "級距1",
            "ClearingMarginRate": "10.00%",
            "MaintenanceMarginRate": "10.35%",
            "InitialMarginRate": "13.50%",
        })
        for month in months:
            market.append({
                "Date": trade_date,
                "Contract": code,
                "ContractMonth(Week)": month,
                "TradingSession": "一般",
                "SettlementPrice": str(100 + idx),
                "Volume": "10",
                "OpenInterest": "5",
            })
    return {
        "SingleStockFuturesMargining": margins,
        "SingleStockFuturesETFMargining": [],
        "DailyMarketReportFut": market if market else [{
            "Date": trade_date,
            "Contract": _code(0),
            "ContractMonth(Week)": months[0],
            "TradingSession": "一般",
            "SettlementPrice": "100",
            "Volume": "1",
            "OpenInterest": "1",
        }],
        "FinalSettlementPriceSSF": [],
        "stockLists": units,
    }


def test_taifex_ssf_defaults_to_full_cap_and_refuses_silent_truncation() -> None:
    from services.source_ingestion.provider_adapters import execute_provider_owned_adapter

    underlyings_21 = [f"{2300 + i}" for i in range(21)]
    months_5 = ["202701", "202702", "202703", "202704", "202705"]
    payload_105 = _synthetic_ssf_payload(underlyings_21, months_5)

    default_adapter = _tw_official.TaifexDerivativesChipAdapter(
        dataset="taifex_ssf_contracts",
        contracts=tuple(underlyings_21),
    )
    assert default_adapter.max_records == _tw_official.TAIFEX_SSF_MAX_RECORDS == 5000
    assert default_adapter.fetch_config()["max_records"] == 5000
    assert default_adapter.fetch_config()["adapter_config"]["max_records"] == 5000
    # Non-SSF default remains 100.
    assert _tw_official.TaifexDerivativesChipAdapter(dataset="taifex_futures_chip").max_records == 100

    # 21 * 5 = 105 qualifying rows succeed through provider-owned adapter with full 21-symbol scope.
    fetch_cfg = {**default_adapter.fetch_config(), "request": {"dataset": "taifex_ssf_contracts", "contracts": underlyings_21, "payload": payload_105}}
    records = execute_provider_owned_adapter(connector=default_adapter.connector(), fetch=fetch_cfg, trace_id="ssf-105")
    assert len(records) == 105
    assert {r.metadata["underlying_code"] for r in records} == set(underlyings_21)
    assert records[0].metadata["normalized_row"]["snapshot_scope_mode"] == "scoped"
    assert records[0].metadata["normalized_row"]["snapshot_scope"] == sorted(underlyings_21)

    # Explicit max_records=100 on 105 rows must fail closed instead of silently truncating to 20 symbols.
    with pytest.raises(SourceEvidenceError, match="refusing to truncate"):
        _tw_official.taifex_ssf_normalized_rows(payload_105, underlying_codes=underlyings_21, max_records=100)
    capped_adapter = _tw_official.TaifexDerivativesChipAdapter(
        dataset="taifex_ssf_contracts",
        contracts=tuple(underlyings_21),
        max_records=100,
    )
    with pytest.raises(SourceEvidenceError, match="refusing to truncate"):
        capped_adapter.records_from_payload(payload_105, dataset="taifex_ssf_contracts", contracts=underlyings_21)

    # Control: 20 * 5 = 100 rows succeed with max_records=100.
    underlyings_20 = [f"{2300 + i}" for i in range(20)]
    payload_100 = _synthetic_ssf_payload(underlyings_20, months_5)
    rows_100 = _tw_official.taifex_ssf_normalized_rows(payload_100, underlying_codes=underlyings_20, max_records=100)
    assert len(rows_100) == 100
    assert {r["underlying_code"] for r in rows_100} == set(underlyings_20)

    # Legitimate no-contract tombstone across 2 underlyings preserves full scoped list.
    tomb_payload = _synthetic_ssf_payload(["2330", "2317"], ["202701"], include_contracts=False)
    tomb_rows = default_adapter.normalized_rows_from_payload(tomb_payload, dataset="taifex_ssf_contracts", contracts=["2330", "2317"])
    assert len(tomb_rows) == 1
    assert tomb_rows[0]["tombstone"] is True
    assert tomb_rows[0]["underlying_code"] == ""
    assert tomb_rows[0]["snapshot_scope_mode"] == "scoped"
    assert tomb_rows[0]["snapshot_scope"] == ["2317", "2330"]


def test_taifex_ssf_r2_missing_underlying_incomplete_contracts_and_error_bodies(monkeypatch) -> None:
    """Codex2 R2 Finding 1: missing UnderlyingSecurityCode, partial multi-contract underlying, and HTML/JSON error objects."""
    adapter = _tw_official.TaifexDerivativesChipAdapter(dataset="taifex_ssf_contracts", max_records=5000)
    codes_21 = [f"{2000 + i}" for i in range(21)]
    payload = _synthetic_ssf_payload(codes_21, ["202701", "202702", "202703", "202704", "202705"])
    del payload["SingleStockFuturesMargining"][-1]["UnderlyingSecurityCode"]
    with pytest.raises(SourceEvidenceError, match="UnderlyingSecurityCode"):
        adapter.normalized_rows_from_payload(payload, dataset="taifex_ssf_contracts", contracts=codes_21)

    two_ct = {
        "SingleStockFuturesMargining": [
            {"Contract": "CDF", "UnderlyingSecurityCode": "2330", "Date": "20261224"},
            {"Contract": "QFF", "UnderlyingSecurityCode": "2330", "Date": "20261224"},
        ],
        "SingleStockFuturesETFMargining": [],
        "FinalSettlementPriceSSF": [],
        "DailyMarketReportFut": [
            {"Date": "20261224", "Contract": "CDF", "ContractMonth(Week)": "202701", "TradingSession": "一般", "SettlementPrice": "1000"},
        ],
        "stockLists": {
            "CD": {"unit": 2000, "underlying_code": "2330"},
            "QF": {"unit": 100, "underlying_code": "2330"},
        },
    }
    with pytest.raises(SourceEvidenceError, match="QFF"):
        adapter.normalized_rows_from_payload(two_ct, dataset="taifex_ssf_contracts", contracts=["2330"])

    # Real 5-endpoint reader rejects HTML error page or JSON error object on SingleStockFuturesMargining.
    valid_tables = {
        "SingleStockFuturesETFMargining": b"[]",
        "FinalSettlementPriceSSF": b"[]",
        "DailyMarketReportFut": (
            '[{"Date":"20261224","Contract":"QFF","ContractMonth(Week)":"202701",'
            '"Open":"1","High":"1","Low":"1","Last":"1","Volume":"1","SettlementPrice":"1","OpenInterest":"1","TradingSession":"一般"}]'
        ).encode("utf-8"),
        "SSFLists": _SSF_LISTS_RECORDED.read_bytes(),
    }
    for bad_margin in (b"<html><body>503 Service Unavailable</body></html>", b'{"error":"rate_limited"}'):
        def _fake_fetch(request, *, caller, timeout_seconds, max_bytes, parse, _bad=bad_margin):
            name = request.full_url.rsplit("/", 1)[-1]
            return parse(_bad if name == "SingleStockFuturesMargining" else valid_tables[name])

        monkeypatch.setattr(_tw_official, "_fetch_official", _fake_fetch)
        with pytest.raises(_tw_official.OfficialBodyNotParseable):
            adapter.fetch_payload("taifex_ssf_contracts")

    # Valid empty JSON array and header-only CSV still parse cleanly for legitimate tombstones.
    for empty_margin in (b"[]", b"Date,Contract,UnderlyingSecurityCode\n"):
        def _fake_empty(request, *, caller, timeout_seconds, max_bytes, parse, _m=empty_margin):
            name = request.full_url.rsplit("/", 1)[-1]
            return parse(_m if name == "SingleStockFuturesMargining" else valid_tables[name])

        monkeypatch.setattr(_tw_official, "_fetch_official", _fake_empty)
        fetched = adapter.fetch_payload("taifex_ssf_contracts")
        assert fetched["SingleStockFuturesMargining"] == ()
        tomb, = adapter.normalized_rows_from_payload(fetched, dataset="taifex_ssf_contracts", contracts=["2330"])
        assert tomb["tombstone"] is True and tomb["date"] == "2026-12-24"


def test_taifex_ssf_r3_row_identity_missing_table_and_tombstone_guards() -> None:
    """Codex2 R3 Finding 1: reject missing Contract on rows 0,5,10,15,20, deleted margin table, and Contract='?'."""
    adapter = _tw_official.TaifexDerivativesChipAdapter(dataset="taifex_ssf_contracts", max_records=5000)
    codes_21 = [f"{2000 + i}" for i in range(21)]
    months_5 = ["202701", "202702", "202703", "202704", "202705"]

    # Removing Contract from rows 0, 5, 10, 15, 20 leaves 100/105 rows; must fail closed instead of accepting 100.
    p_dropped = _synthetic_ssf_payload(codes_21, months_5)
    for idx in (0, 5, 10, 15, 20):
        del p_dropped["DailyMarketReportFut"][idx]["Contract"]
    with pytest.raises(SourceEvidenceError, match="DailyMarketReportFut row missing/invalid Contract"):
        adapter.normalized_rows_from_payload(p_dropped, dataset="taifex_ssf_contracts", contracts=codes_21)

    # Deleting SingleStockFuturesMargining (absent or None) must raise instead of synthesizing a tombstone.
    p_no_margin = _synthetic_ssf_payload(["2330"], months_5)
    del p_no_margin["SingleStockFuturesMargining"]
    with pytest.raises(SourceEvidenceError, match="SingleStockFuturesMargining"):
        adapter.normalized_rows_from_payload(p_no_margin, dataset="taifex_ssf_contracts", contracts=["2330"])
    p_none_margin = _synthetic_ssf_payload(["2330"], months_5)
    p_none_margin["SingleStockFuturesMargining"] = None
    with pytest.raises(SourceEvidenceError, match="SingleStockFuturesMargining"):
        adapter.normalized_rows_from_payload(p_none_margin, dataset="taifex_ssf_contracts", contracts=["2330"])

    # Contract="?" in margin or market table must fail closed instead of synthesizing a tombstone.
    p_bad_margin_code = _synthetic_ssf_payload(["2330"], months_5)
    p_bad_margin_code["SingleStockFuturesMargining"][0]["Contract"] = "?"
    with pytest.raises(SourceEvidenceError, match="missing/invalid Contract"):
        adapter.normalized_rows_from_payload(p_bad_margin_code, dataset="taifex_ssf_contracts", contracts=["2330"])
    p_bad_mkt_code = _synthetic_ssf_payload(["2330"], months_5)
    p_bad_mkt_code["DailyMarketReportFut"][0]["Contract"] = "?"
    with pytest.raises(SourceEvidenceError, match="missing/invalid Contract"):
        adapter.normalized_rows_from_payload(p_bad_mkt_code, dataset="taifex_ssf_contracts", contracts=["2330"])

    # Duplicate regular-session SSF row (code, month) fails closed.
    p_dup = _synthetic_ssf_payload(["2330"], ["202701"])
    p_dup["DailyMarketReportFut"].append(dict(p_dup["DailyMarketReportFut"][0]))
    with pytest.raises(SourceEvidenceError, match="duplicate"):
        adapter.normalized_rows_from_payload(p_dup, dataset="taifex_ssf_contracts", contracts=["2330"])

    # Missing ETF margin table fails closed on tombstone / empty scope / ETF units.
    p_no_etf_tomb = _synthetic_ssf_payload(["2330"], ["202701"])
    p_no_etf_tomb["SingleStockFuturesMargining"] = []
    del p_no_etf_tomb["SingleStockFuturesETFMargining"]
    with pytest.raises(SourceEvidenceError, match="SingleStockFuturesETFMargining"):
        adapter.normalized_rows_from_payload(p_no_etf_tomb, dataset="taifex_ssf_contracts", contracts=["2330"])

    # Valid empty margin tables with non-SSF/spread/after-hours rows still emit a valid tombstone.
    p_valid_tomb = _synthetic_ssf_payload(["2330"], ["202701"])
    p_valid_tomb["SingleStockFuturesMargining"] = []
    p_valid_tomb["SingleStockFuturesETFMargining"] = []
    p_valid_tomb["DailyMarketReportFut"].extend([
        {"Date": "20261224", "Contract": "TX", "ContractMonth(Week)": "202701", "TradingSession": "一般", "SettlementPrice": "23000"},
        {"Date": "20261224", "Contract": "AAF", "ContractMonth(Week)": "202701/202702", "TradingSession": "一般", "SettlementPrice": "1"},
        {"Date": "20261224", "Contract": "AAF", "ContractMonth(Week)": "202701", "TradingSession": "盤後", "SettlementPrice": "100"},
    ])
    tomb, = adapter.normalized_rows_from_payload(p_valid_tomb, dataset="taifex_ssf_contracts", contracts=["2330"])
    assert tomb["tombstone"] is True and tomb["date"] == "2026-12-24"


@pytest.mark.parametrize("table", ["SingleStockFuturesMargining", "SingleStockFuturesETFMargining"])
@pytest.mark.parametrize("margin_date", ["20261223", "20261228"])
def test_ssf_margin_date_must_match_the_market_date(table: str, margin_date: str) -> None:
    from services.source_ingestion.connectors.taiwan_official import taifex_ssf_normalized_rows

    payload = {
        "SingleStockFuturesMargining": [{"Contract": "CAF", "UnderlyingSecurityCode": "1303", "Date": "20261224"}],
        "SingleStockFuturesETFMargining": [{"Contract": "NYF", "UnderlyingSecurityCode": "0050", "Date": "20261224"}],
        "DailyMarketReportFut": [{"Date": "20261224", "Contract": code, "ContractMonth(Week)": "202701",
                                  "TradingSession": "一般", "SettlementPrice": "10"} for code in ("CAF", "NYF")],
        "stockLists": {"CA": {"unit": 2000, "underlying_code": "1303"},
                       "NY": {"unit": 10000, "underlying_code": "0050", "is_etf": True}},
    }
    assert len(taifex_ssf_normalized_rows(payload)) == 2
    payload[table] = [{**payload[table][0], "Date": margin_date}]
    with pytest.raises(SourceEvidenceError, match="margin table dates"):
        taifex_ssf_normalized_rows(payload)


def _two_contract_ssf_payload() -> dict:
    return {
        "SingleStockFuturesMargining": [{"Contract": "CAF", "UnderlyingSecurityCode": "1303", "Date": "20261224"}],
        "SingleStockFuturesETFMargining": [{"Contract": "NYF", "UnderlyingSecurityCode": "0050", "Date": "20261224"}],
        "DailyMarketReportFut": [{"Date": "20261224", "Contract": code, "ContractMonth(Week)": "202701",
                                  "TradingSession": "一般", "SettlementPrice": "10"} for code in ("CAF", "NYF")],
        "stockLists": {"CA": {"unit": 2000, "underlying_code": "1303"},
                       "NY": {"unit": 10000, "underlying_code": "0050", "is_etf": True}},
    }


@pytest.mark.parametrize("table", ["SingleStockFuturesMargining", "SingleStockFuturesETFMargining",
                                   "DailyMarketReportFut"])
def test_ssf_every_date_alias_of_every_row_must_agree(table: str) -> None:
    from services.source_ingestion.connectors.taiwan_official import taifex_ssf_normalized_rows

    payload = _two_contract_ssf_payload()
    payload[table][-1]["PublicationDate"] = "20261223"
    with pytest.raises(SourceEvidenceError, match="conflicting raw date"):
        taifex_ssf_normalized_rows(payload)


@pytest.mark.parametrize("table", ["SingleStockFuturesMargining", "SingleStockFuturesETFMargining"])
def test_ssf_margin_rows_of_one_contract_must_not_conflict(table: str) -> None:
    from services.source_ingestion.connectors.taiwan_official import taifex_ssf_normalized_rows

    payload = _two_contract_ssf_payload()
    payload[table].insert(0, {**payload[table][0], "Date": "20261223"})
    with pytest.raises(SourceEvidenceError, match="conflicting margin rows"):
        taifex_ssf_normalized_rows(payload)


def test_ssf_margin_chinese_column_names_work_end_to_end() -> None:
    from services.source_ingestion.connectors.taiwan_official import taifex_ssf_normalized_rows

    payload = _two_contract_ssf_payload()
    for table in ("SingleStockFuturesMargining", "SingleStockFuturesETFMargining"):
        row = payload[table][0]
        payload[table] = f"契約代號,標的證券代號,日期\n{row['Contract']},{row['UnderlyingSecurityCode']},20261224\n"
    rows = taifex_ssf_normalized_rows(payload)
    assert [(r["contract"], r["date"], r["margin_date"]) for r in rows] == [
        ("CAF", "2026-12-24", "2026-12-24"), ("NYF", "2026-12-24", "2026-12-24")]


@pytest.mark.parametrize("dataset,venue", [("tw_margin_short_balance", "TWSE"), ("tw_margin_short_balance", "TPEx"),
                                           ("tw_institutional_flow", "TPEx")])
def test_malformed_official_rows_are_refused_not_dropped(dataset: str, venue: str) -> None:
    adapter = _tw_official.TaiwanOfficialMarketDatasetAdapter()
    good = {"股票代號": "2330", "Date": "20261224"}
    for payload in ([good, None], {"data": [good, "x"]}, {"fields": ["股票代號", "Date"], "data": [["2330"]]},
                    "股票代號,Date\n2330,20261224\n2317\n"):
        with pytest.raises(SourceEvidenceError):
            adapter.records_from_payload(dataset, venue, payload)
    assert adapter.records_from_payload(dataset, venue, []) == ()


@pytest.mark.parametrize("table,extra", [
    ("SingleStockFuturesMargining", {"契約代號": "BBF"}),
    ("SingleStockFuturesMargining", {"標的證券代號": "9999"}),
    ("DailyMarketReportFut", {"契約代號": "BBF"}),
    ("DailyMarketReportFut", {"結算價": "1"}),
])
def test_taifex_ssf_conflicting_column_aliases_are_refused(table: str, extra: dict) -> None:
    payload = _synthetic_ssf_payload(["2300"], ["202701"])
    payload[table] = [{**payload[table][0], **extra}]
    adapter = _tw_official.TaifexDerivativesChipAdapter(dataset="taifex_ssf_contracts", max_records=5000)
    with pytest.raises(SourceEvidenceError, match="conflicting"):
        adapter.normalized_rows_from_payload(payload, dataset="taifex_ssf_contracts", contracts=["2300"])


@pytest.mark.parametrize("underlyings,contracts,rows", [(76, True, 380), (2, False, 1)])
def test_taifex_ssf_snapshot_is_stored_in_the_keyed_partition(tmp_path, monkeypatch, underlyings, contracts, rows) -> None:
    """The whole snapshot, and a legitimately empty one, must fit and persist in the keyed-only store."""
    from types import SimpleNamespace

    from services.source_ingestion.daily_bars_store import keyed_dataset_store
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter
    from services.source_ingestion.provider_adapters import execute_provider_owned_adapter

    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", "keyed_only")
    scope = [str(2300 + i) for i in range(underlyings)]
    payload = _synthetic_ssf_payload(scope, [f"20270{m}" for m in range(1, 6)], include_contracts=contracts)
    if not contracts:
        payload["stockLists"] = {"ZZ": {"underlying_code": "9999", "unit": 2000, "is_etf": False}}
        payload["DailyMarketReportFut"][0]["Contract"] = "ZZF"
    adapter = _tw_official.TaifexDerivativesChipAdapter(
        connector_id="tw-taifex-futures-options-chip", dataset="taifex_ssf_contracts", contracts=tuple(scope))
    records = execute_provider_owned_adapter(
        connector=adapter.connector(),
        fetch={**adapter.fetch_config(),
               "request": {"dataset": "taifex_ssf_contracts", "contracts": scope, "payload": payload}},
        trace_id="keyed", job_parameters={"dataset": "taifex_ssf_contracts", "contracts": scope, "run_date": "2026-12-24"},
    )
    writer = MarketDataStorageWriter(tmp_path)
    manifest = writer.write_run(
        result=SimpleNamespace(records=records, run=SimpleNamespace(ingest_run_id="run-1")),
        connector=adapter.connector())
    assert "keyed_rejections" not in manifest.to_dict() and writer.keyed_counters["rejected_no_key"] == 0
    stored = keyed_dataset_store(tmp_path, "taifex_ssf_contracts").read_manifest("2026-12-24")
    assert stored["row_count"] == rows and stored["bytes"] < 100_000, stored


def test_r7_ssf_alias_conflict_ignores_column_case() -> None:
    from services.source_ingestion.connectors import taiwan_official

    with pytest.raises(SourceEvidenceError, match="conflicting Contract"):
        taiwan_official._refuse_conflicting_aliases(
            "DailyMarketReportFut", {"Contract": "AAF", "contract": "ZZF"}, taiwan_official._TAIFEX_SSF_COLUMN_ALIASES)


def test_ssf_market_underlying_contradiction_is_refused_before_storage():
    from services.source_ingestion.provider_adapters import execute_provider_owned_adapter
    from services.source_ingestion.tests.test_provider_adapter_chip_session_and_bounds import ssf_call

    call = ssf_call(21, 5000)
    for row in call["fetch"]["request"]["payload"]["DailyMarketReportFut"][50:55]:
        row["UnderlyingSecurityCode"] = "9999"
    with pytest.raises(SourceEvidenceError, match="contradicts"):
        execute_provider_owned_adapter(**call)


@pytest.mark.parametrize("form", ["rows", "json_text", "bytes"])
@pytest.mark.parametrize("nested,accepted", [("20261223", True), ("20261222", False)])
def test_ssf_every_table_form_checks_the_nested_raw_row(form, nested, accepted):
    from services.source_ingestion.provider_adapters import execute_provider_owned_adapter
    from services.source_ingestion.tests.test_provider_adapter_chip_session_and_bounds import ssf_call

    call = ssf_call(21, 5000)
    payload = call["fetch"]["request"]["payload"]
    payload["SingleStockFuturesMargining"][0]["raw_row"] = {"Date": nested}
    text = json.dumps(payload["SingleStockFuturesMargining"])
    if form != "rows":
        payload["SingleStockFuturesMargining"] = text if form == "json_text" else text.encode("utf-8")
    if accepted:
        assert len(execute_provider_owned_adapter(**call)) == 105
    else:
        with pytest.raises(SourceEvidenceError, match="raw_row"):
            execute_provider_owned_adapter(**call)


@pytest.mark.parametrize("old,new", [("Date", "TradingDate"), ("Contract", "contract")])
def test_ssf_accepted_market_column_spellings_are_accepted_on_readback(old, new):
    from services.source_ingestion.chip_publication_schedule import _ssf_raw_rows_error
    from services.source_ingestion.provider_adapters import execute_provider_owned_adapter
    from services.source_ingestion.tests.test_provider_adapter_chip_session_and_bounds import ssf_call

    call = ssf_call(1, 5000)
    payload = call["fetch"]["request"]["payload"]
    payload["DailyMarketReportFut"] = [
        {new if key == old else key: value for key, value in row.items()} for row in payload["DailyMarketReportFut"]
    ]
    for record in execute_provider_owned_adapter(**call):
        assert _ssf_raw_rows_error(record.metadata["normalized_row"], record.metadata, "2026-12-23") is None


def _r10_fetch(connector_id: str, payload: list):
    from services.source_ingestion.persona_source_reconciler import SourceProvisioningReconciler, chip_profile_provider
    from services.source_ingestion.provider_adapters import execute_provider_owned_adapter

    provider = chip_profile_provider(connector_id)
    fetch = SourceProvisioningReconciler._fetch_for_requirement(
        None, dict(provider.fetch_config()), connector_id=connector_id, requirement=None)
    fetch["request"] = {**fetch["request"], "payload": payload}
    return execute_provider_owned_adapter(
        connector=provider.connector(), fetch=fetch, trace_id="r10", job_parameters={})


_R10_OUTER = {"Code": "6488", "Date": "1151224"}


@pytest.mark.parametrize("outer,inner", [
    ({"Date": "1151223"}, {}), ({}, {"Date": "1151223"}), ({}, {"Code": "6489"}), ({}, {"symbol": "6489"}),
    ({"Date": "1151223"}, {"Code": "6489"}), ({}, {"\u65e5\u671f": "1151223"}),
])
def test_r10_institutional_row_and_nested_raw_row_must_agree(outer, inner) -> None:
    row = {**_R10_OUTER, **outer, "raw_row": {**_R10_OUTER, **inner}}
    with pytest.raises(SourceEvidenceError, match="conflict|different dates"):
        _r10_fetch("tw-official-tpex-institutional-flow", [row])


@pytest.mark.parametrize("row", [
    dict(_R10_OUTER), {**_R10_OUTER, "raw_row": {"Code": "6488", "Date": "20261224"}},
    {"Code": "6488", "raw_row": dict(_R10_OUTER)},
])
def test_r10_institutional_agreeing_rows_are_stored_under_one_date(row) -> None:
    records = _r10_fetch("tw-official-tpex-institutional-flow", [row])
    assert [r.metadata["date"] for r in records] == ["2026-12-24"]


_R10_TX = {"Date": "20261224", "Contract": "TX", "ContractMonth(Week)": "202701", "TradingSession": "\u4e00\u822c",
           "Open": "1", "High": "1", "Low": "1", "Last": "1", "Volume": "1", "SettlementPrice": "1",
           "OpenInterest": "1"}


@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize("connector_id", ["tw-taifex-tx-daily", "tw-taifex-institutional-positions"])
def test_r10_single_session_taifex_response_cannot_mix_days(connector_id, mixed) -> None:
    other = "20261223" if mixed else "20261224"
    if connector_id == "tw-taifex-tx-daily":
        rows = [_R10_TX, {**_R10_TX, "Date": other, "ContractMonth(Week)": "202702"}]
    else:
        fixture = Path(__file__).parent / "fixtures/taifex_openapi_forms/institutional_json_derived.json"
        row = json.loads(fixture.read_text(encoding="utf-8-sig"))[0]
        key = "\u65e5\u671f" if "\u65e5\u671f" in row else "Date"
        rows = [{**row, key: "20261224"}, {**row, key: other}]
    if mixed:
        with pytest.raises(SourceEvidenceError, match="mixes session dates"):
            _r10_fetch(connector_id, rows)
    else:
        assert {r.metadata["date"] for r in _r10_fetch(connector_id, rows)} == {"2026-12-24"}


@pytest.mark.parametrize("extra", [
    {"results": [{"Code": "2317", "Date": "1151223"}]},
    {"items": [{"Code": "2317", "Date": "1151223"}]},
    {"raw_row": {"Date": "20261223"}},
])
def test_response_envelope_never_drops_a_second_container(extra):
    from services.source_ingestion.connectors import taiwan_official as to

    data = [{"Code": "2330", "Date": "1151224"}]
    assert len(to._rows_from_payload({"data": data, "results": []})) == 1
    assert len(to._rows_from_payload({"data": [], "results": data})) == 1
    with pytest.raises(to.SourceEvidenceError, match="ambiguous containers"):
        to._rows_from_payload({"data": data, **extra})
    with pytest.raises(to.SourceEvidenceError, match="ambiguous containers"):
        to._tx_daily_source_rows({"DailyMarketReportFut": [], **extra})
    with pytest.raises(to.SourceEvidenceError, match="ambiguous containers"):
        to.taifex_ssf_normalized_rows({"DailyMarketReportFut": [], **extra})


_R16_OTHER_ROWS = [{"Date": "20261223"}]


@pytest.mark.parametrize("row", [
    {"Date": "20261224", "data": _R16_OTHER_ROWS},
    {"Date": "20261224", "results": _R16_OTHER_ROWS},
    {"Date": "20261224", "raw_row": {"items": _R16_OTHER_ROWS}},
    {"Date": "20261224", "raw_row": _R16_OTHER_ROWS},
    {"Date": "20261224", "raw_row": {"Date": False}},
    {"Date": False, "raw_row": {"Date": "20261224"}},
])
def test_r16_a_row_never_drops_nested_rows_or_a_stated_false_date(row: dict) -> None:
    from services.source_ingestion.connectors import taiwan_official as official

    with pytest.raises(SourceEvidenceError):
        official._rows_from_payload([row])
    with pytest.raises(SourceEvidenceError):
        official._taifex_text_rows(json.dumps([row]))


@pytest.mark.parametrize("as_text", [False, True])
@pytest.mark.parametrize("cid,dataset,row", [
    ("tw-official-tpex-institutional-flow", "tw_institutional_flow", {"SecuritiesCompanyCode": "6488"}),
    ("tw-taifex-put-call", "taifex_options_chip", {"PutVolume": "1", "CallVolume": "1"}),
    ("tw-taifex-institutional-positions", "taifex_futures_chip", {"Contract": "TX"}),
])
def test_r16_header_date_is_judged_for_text_and_mapping_bodies(cid: str, dataset: str, row: dict, as_text: bool) -> None:
    from services.source_ingestion.persona_source_reconciler import chip_profile_provider
    from services.source_ingestion.provider_adapters import execute_provider_owned_adapter

    provider = chip_profile_provider(cid)
    body = {"Date": "1151223", "data": [{**row, "Date": "1151224"}]}
    fetch = {**provider.fetch_config(), "request": {
        "dataset": dataset, "payload": json.dumps(body) if as_text else body}}
    with pytest.raises(SourceEvidenceError, match="contradicts|conflicting|different|mixed"):
        execute_provider_owned_adapter(connector=provider.connector(), fetch=fetch, trace_id="r16", job_parameters={})


@pytest.mark.parametrize("as_text", [False, True])
@pytest.mark.parametrize("dataset", [
    "tw_margin_short_balance", "tw_institutional_flow", "tw_securities_lending", "tw_day_trading",
])
def test_r17_official_header_date_is_judged_for_text_and_mapping_bodies(dataset: str, as_text: bool) -> None:
    from services.source_ingestion.provider_adapters import execute_provider_owned_adapter

    provider = TaiwanOfficialMarketDatasetAdapter()
    body = {"date": "20261224", "data": [{"Code": "2330", "Date": "20261223"}]}
    fetch = {**provider.fetch_config(), "request": {
        "dataset": dataset, "venues": ["TPEx"], "payload": json.dumps(body) if as_text else body}}
    with pytest.raises(SourceEvidenceError, match="contradicts|conflicting"):
        execute_provider_owned_adapter(connector=provider.connector(), fetch=fetch, trace_id="r17", job_parameters={})


@pytest.mark.parametrize("as_text", [False, True])
def test_r17_tdcc_header_date_is_judged_for_text_and_mapping_bodies(as_text: bool) -> None:
    from services.source_ingestion.connectors.taiwan_official import TdccShareholdingDistributionAdapter

    body = {"date": "20261223", "data": [{"資料日期": "20261224", "證券代號": "2330", "持股分級": "1"}]}
    with pytest.raises(SourceEvidenceError, match="contradicts"):
        TdccShareholdingDistributionAdapter().records_from_payload(json.dumps(body) if as_text else body)


@pytest.mark.parametrize("header,accepted", [
    ({}, True),
    ({"as_of_date": "2026-12-24"}, True),
    ({"as_of_date": "2026-12-23"}, False),
    ({"price_date": "2026-12-23"}, False),
    ({"event_time": "2026-12-23T00:00:00Z"}, False),
])
def test_r22_tdcc_undated_rows_answer_to_the_whole_header(header, accepted) -> None:
    from services.source_ingestion.connectors import SourceEvidenceError
    from services.source_ingestion.connectors.taiwan_official import TdccShareholdingDistributionAdapter
    from services.source_ingestion.provider_adapters import execute_provider_owned_adapter

    payload = {"Date": "20261224", **header, "data": [{"證券代號": "2330", "持股分級": 1}]}

    def run():
        return execute_provider_owned_adapter(
            connector=TdccShareholdingDistributionAdapter().connector(),
            fetch={"adapter": "TdccShareholdingDistributionAdapter.records_from_payload",
                   "request": {"payload": payload}},
            trace_id="r22",
        )

    if accepted:
        assert [r.metadata["date"] for r in run()] == ["2026-12-24"]
    else:
        with pytest.raises(SourceEvidenceError, match="conflict"):
            run()
