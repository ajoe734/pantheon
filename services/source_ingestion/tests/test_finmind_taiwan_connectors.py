from __future__ import annotations

import http.client
import io
import json
import os
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from services.source_ingestion.configured import ConfiguredConnectorFetcher, JsonlConfiguredConnectorStore
from services.source_ingestion.connectors.finmind_taiwan import (
    FINMIND_BASE_URL,
    FINMIND_BROKER_REPORT_DATASET,
    FinMindCredentialError,
    FinMindFetchError,
    FinMindLiveFetcher,
    FinMindQuotaError,
    FinMindTaiwanBrokerBulkBackfillAdapter,
    FinMindTaiwanBrokerDailyReportAdapter,
    FinMindTaiwanDatasetAdapter,
    _extract_quota_meta,
    build_finmind_fetch_plan,
)


@pytest.fixture(autouse=True)
def _allow_guarded_urls(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Exercise the FinMind endpoints through the egress guard.

    Every request in this module goes to a mocked ``urlopen``, so nothing
    leaves the process; the guard would otherwise deny the real FinMind host
    the way it does in dev. Isolate the shared FinMind request budget root per
    test so a shard-wide ``SOURCE_INGEST_DATA_DIR`` does not leak HTTP 402
    quota blocks across tests.
    """
    monkeypatch.setenv("PANTHEON_EXTERNAL_EGRESS", "allowlist")
    monkeypatch.setenv("PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS", "api.finmindtrade.com")
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path / "market_data_store"))


BROKER_DAILY_REPORT_PAYLOAD = {
    "msg": "success",
    "status": 200,
    "data": [
        {
            "date": "2026-06-08",
            "stock_id": "2330",
            "securities_trader_id": "9200",
            "securities_trader": "國泰-敦南",
            "price": 950.0,
            "buy": 4000,
            "sell": 300,
        },
        {
            "date": "2026-06-08",
            "stock_id": "2330",
            "securities_trader_id": "9200",
            "securities_trader": "國泰-敦南",
            "price": 951.0,
            "buy": 500,
            "sell": 100,
        },
        {
            "date": "2026-06-08",
            "stock_id": "2330",
            "securities_trader_id": "1020",
            "securities_trader": "合庫-台中",
            "price": 950.0,
            "buy": 1400,
            "sell": 200,
        },
        {
            "date": "2026-06-08",
            "stock_id": "2330",
            "securities_trader_id": "1440",
            "securities_trader": "美林",
            "price": 949.0,
            "buy": 100,
            "sell": 2100,
        },
    ],
}


def test_finmind_broker_daily_report_aggregates_to_top_buy_sell_rows() -> None:
    adapter = FinMindTaiwanBrokerDailyReportAdapter(max_rank=2)
    rows = adapter.top_rows_from_payload(
        BROKER_DAILY_REPORT_PAYLOAD,
        source_url="https://api.finmindtrade.com/api/v4/taiwan_stock_trading_daily_report?data_id=2330&date=2026-06-08",
        available_time="2026-06-08T13:00:00Z",
    )

    assert len(rows) == 3
    assert rows[0]["side"] == "buy"
    assert rows[0]["rank"] == 1
    assert rows[0]["broker"] == "國泰-敦南"
    assert rows[0]["broker_id"] == "9200"
    assert rows[0]["buy_qty"] == 4500
    assert rows[0]["sell_qty"] == 400
    assert rows[0]["net_qty"] == 4100
    assert rows[2]["side"] == "sell"
    assert rows[2]["rank"] == 1
    assert rows[2]["net_qty"] == -2000


def test_finmind_broker_daily_report_adapter_emits_tw_broker_top_records() -> None:
    adapter = FinMindTaiwanBrokerDailyReportAdapter(max_rank=2)
    connector = adapter.connector()
    records = adapter.records_from_daily_report_payload(
        BROKER_DAILY_REPORT_PAYLOAD,
        available_time="2026-06-08T13:00:00Z",
        trace_id="trace-finmind-broker",
    )

    assert connector.provider == "FinMind"
    assert connector.auth_policy.secret_ref.secret_ref_id == "env://FINMIND_API_TOKEN"
    assert connector.metadata["source_plan"] == "finmind_first_low_cost_paid_layer"
    assert "fallback_connector_id" not in connector.metadata
    assert connector.metadata["archive_behavior"] == "skip"
    assert connector.metadata["max_rank_policy"]["default_max_rank"] == 2
    assert connector.metadata["max_rank_policy"]["full_branch_storage_allowed_by_default"] is False
    assert connector.metadata["raw_storage_policy"]["compression"] == "gzip"
    assert len(records) == 3
    assert records[0].connector_id == "tw-finmind-broker-daily-report"
    assert records[0].metadata["dataset"] == "tw_broker_top"
    assert records[0].metadata["source_dataset"] == FINMIND_BROKER_REPORT_DATASET
    assert records[0].metadata["schema_hash"] == "tw_broker_top.v1"


def test_finmind_broker_top_rows_reject_missing_and_stale_dates() -> None:
    """Codex2 R1 Finding 5: adapter must never stamp caller trade_date onto dateless or stale rows."""
    adapter = FinMindTaiwanBrokerDailyReportAdapter(max_rank=2)
    dateless = [{"stock_id": "2330", "securities_trader": "甲", "buy": 1000, "sell": 0}]
    assert adapter.top_rows_from_payload(dateless, symbol="2330", trade_date="2026-12-24") == ()
    stale = [{"date": "2026-12-23", "stock_id": "2317", "securities_trader": "乙", "buy": 0, "sell": 1000}]
    assert adapter.top_rows_from_payload(stale, symbol="2317", trade_date="2026-12-24") == ()
    fresh = [{"date": "2026-12-24", "stock_id": "2330", "securities_trader": "甲", "buy": 1000, "sell": 0}]
    rows = adapter.top_rows_from_payload(fresh, symbol="2330", trade_date="2026-12-24")
    assert len(rows) == 1 and rows[0]["date"] == "2026-12-24" and rows[0]["symbol"] == "2330"


def test_finmind_generic_dataset_adapter_emits_research_records_without_raw_token() -> None:
    adapter = FinMindTaiwanDatasetAdapter(secret_ref_id="env://FINMIND_API_TOKEN")
    records = adapter.records_from_data_payload(
        "TaiwanStockInstitutionalInvestorsBuySell",
        {"data": [{"date": "2026-06-08", "stock_id": "2330", "buy": 1000, "sell": 250}]},
        trace_id="trace-finmind-dataset",
    )

    encoded = json.dumps(records[0].to_dict(), ensure_ascii=False)
    connector = adapter.connector()
    assert connector.metadata["archive_behavior"] == "price_baseline_only_elsewhere"
    assert connector.metadata["raw_storage_policy"]["dataset_overrides"]["TaiwanStockNews"]["retention_days"] == 730
    assert records[0].metadata["provider"] == "FinMind"
    assert records[0].metadata["dataset"] == "TaiwanStockInstitutionalInvestorsBuySell"
    assert "FINMIND_API_TOKEN" not in encoded


def test_finmind_sponsorpro_storage_object_records_redact_signed_url() -> None:
    adapter = FinMindTaiwanBrokerBulkBackfillAdapter()
    connector = adapter.connector()
    records = adapter.records_from_storage_objects_payload(
        {
            "data": [
                {
                    "object_name": "TaiwanStockTradingDailyReport/2026-06-08.parquet",
                    "url": "https://signed.example.test/download?token=raw-signed-token",
                    "expires_at": "2026-06-09T00:00:00Z",
                }
            ]
        },
        date="2026-06-08",
        trace_id="trace-finmind-storage",
    )

    encoded = json.dumps(records[0].to_dict(), ensure_ascii=False)
    assert connector.metadata["raw_storage_policy"]["retention_policy_ref"] == (
        "market-data://raw-retention/tw-broker-bulk-7y"
    )
    assert records[0].metadata["signed_url_present"] is True
    assert records[0].metadata["signed_url_redacted"] is True
    assert records[0].metadata["raw_storage_partition"] == (
        "raw/finmind/TaiwanStockTradingDailyReport/date=2026-06-08/"
    )
    assert "raw-signed-token" not in encoded
    assert "https://signed.example.test" not in encoded


def test_finmind_fetch_config_uses_provider_owned_adapter_contract(tmp_path) -> None:
    adapter = FinMindTaiwanDatasetAdapter(max_records=5)
    fetch_config = dict(adapter.fetch_config())
    fetch_config["request"] = {
        "dataset": "TaiwanStockPrice",
        "payload": {"data": [{"date": "2026-06-08", "stock_id": "2330", "close": 955.0}]},
        "run_date": "2026-06-08",
    }

    store = JsonlConfiguredConnectorStore(tmp_path / "connector_config.jsonl")
    configured = store.upsert_config(adapter.connector(), fetch_config)
    batch = ConfiguredConnectorFetcher(store).fetch_batch(
        configured.connector.connector_id,
        None,
        trace_id="trace-finmind-provider-owned",
    )

    assert configured.fetch["mode"] == "provider_owned_adapter"
    assert configured.fetch["adapter"] == "FinMindTaiwanDatasetAdapter.records_from_data_payload"
    assert configured.fetch["adapter_config"]["secret_ref_id"] == "env://FINMIND_API_TOKEN"
    assert configured.fetch["request"]["dataset"] == "TaiwanStockPrice"
    assert len(batch.records) == 1
    assert batch.records[0].metadata["provider_owned_adapter"] == (
        "FinMindTaiwanDatasetAdapter.records_from_data_payload"
    )
    assert batch.records[0].metadata["ingest_job"]["dataset"] == "TaiwanStockPrice"
    assert "normalized_row" not in batch.records[0].metadata
    assert batch.records[0].metadata["normalized_target"] == "finmind_tw_price_reference"


# ---------------------------------------------------------------------------
# FinMindLiveFetcher: credential resolution
# ---------------------------------------------------------------------------


def test_live_fetcher_credential_unavailable_when_no_env_var(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FINMIND_API_TOKEN", raising=False)
    fetcher = FinMindLiveFetcher()
    assert fetcher.resolve_token() is None
    status = fetcher.credential_status()
    assert status["available"] is False
    assert status["status"] == "credential_unavailable"
    assert "FINMIND_API_TOKEN" in status["note"]
    assert "token" not in str(status).lower().replace("token", "TOKEN")


def test_live_fetcher_credential_ok_when_env_var_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FINMIND_API_TOKEN", "test-api-token-value")
    fetcher = FinMindLiveFetcher()
    assert fetcher.resolve_token() == "test-api-token-value"
    status = fetcher.credential_status()
    assert status["available"] is True
    assert status["status"] == "credential_ok"
    # Token value must not appear in the status dict
    assert "test-api-token-value" not in json.dumps(status)


def test_live_fetcher_raises_credential_error_on_fetch_without_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FINMIND_API_TOKEN", raising=False)
    fetcher = FinMindLiveFetcher()
    with pytest.raises(FinMindCredentialError, match="FINMIND_API_TOKEN"):
        fetcher.fetch_dataset("TaiwanStockPrice", symbol="2330", start_date="2026-06-08")


def test_live_fetcher_raises_credential_error_on_broker_fetch_without_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FINMIND_API_TOKEN", raising=False)
    fetcher = FinMindLiveFetcher()
    with pytest.raises(FinMindCredentialError):
        fetcher.fetch_broker_report("2330", "2026-06-08")


# ---------------------------------------------------------------------------
# FinMindLiveFetcher: HTTP fetch with mocked responses
# ---------------------------------------------------------------------------


def _mock_http_response(body: dict, *, status: int = 200, headers: dict | None = None) -> MagicMock:
    """Build a mock urllib response context manager."""
    raw_bytes = json.dumps(body).encode("utf-8")
    msg = MagicMock(spec=http.client.HTTPMessage)
    header_items = list((headers or {}).items())
    msg.items.return_value = header_items

    mock_resp = MagicMock()
    mock_resp.__enter__ = lambda s: s
    mock_resp.__exit__ = MagicMock(return_value=False)
    mock_resp.status = status
    mock_resp.headers = msg
    mock_resp.read = MagicMock(return_value=raw_bytes)
    mock_resp.geturl = MagicMock(return_value="https://api.finmindtrade.com/api/v4/data")
    return mock_resp


def test_live_fetcher_dataset_returns_payload_and_quota_meta(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FINMIND_API_TOKEN", "valid-token")
    price_body = {
        "msg": "success",
        "status": 200,
        "data": [{"date": "2026-06-08", "stock_id": "2330", "open": 950.0, "close": 955.0}],
    }
    rate_headers = {"X-RateLimit-Limit": "600", "X-RateLimit-Remaining": "597"}
    mock_resp = _mock_http_response(price_body, headers=rate_headers)

    fetcher = FinMindLiveFetcher()
    with patch("services.source_ingestion.connectors.finmind_taiwan.open_external_url", return_value=mock_resp):
        payload, quota_meta = fetcher.fetch_dataset(
            "TaiwanStockPrice", symbol="2330", start_date="2026-06-08", end_date="2026-06-08"
        )

    assert payload["status"] == 200
    assert len(payload["data"]) == 1
    assert quota_meta["ratelimit_limit"] == 600
    assert quota_meta["ratelimit_remaining"] == 597
    assert quota_meta["http_status"] == 200
    assert "api_status" in quota_meta
    # Token must not appear in quota_meta
    assert "valid-token" not in json.dumps(quota_meta)


def test_live_fetcher_sends_token_in_authorization_header_not_request_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FINMIND_API_TOKEN", "secret-token-value")
    price_body = {"msg": "success", "status": 200, "data": []}
    mock_resp = _mock_http_response(price_body)

    captured_requests: list[urllib.request.Request] = []

    def capture_urlopen(request: urllib.request.Request, *, caller: str, timeout: float) -> MagicMock:
        assert caller == "source_ingest.finmind_taiwan"
        captured_requests.append(request)
        return mock_resp

    fetcher = FinMindLiveFetcher()
    with patch("services.source_ingestion.connectors.finmind_taiwan.open_external_url", side_effect=capture_urlopen):
        payload, quota_meta = fetcher.fetch_dataset("TaiwanStockPrice", symbol="2330")

    assert payload["status"] == 200
    headers = {key.lower(): value for key, value in captured_requests[0].header_items()}
    assert headers["authorization"] == "Bearer secret-token-value"
    assert all("secret-token-value" not in request.full_url for request in captured_requests)
    assert "secret-token-value" not in quota_meta["request_url"]
    assert "secret-token-value" not in json.dumps(quota_meta)


def test_live_fetcher_raises_credential_error_on_http_401(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FINMIND_API_TOKEN", "bad-token")
    fetcher = FinMindLiveFetcher()
    exc = urllib.error.HTTPError(
        url="https://api.finmindtrade.com/api/v4/data",
        code=401,
        msg="Unauthorized",
        hdrs=None,
        fp=None,
    )
    with patch("services.source_ingestion.connectors.finmind_taiwan.open_external_url", side_effect=exc):
        with pytest.raises(FinMindCredentialError, match="HTTP 401"):
            fetcher.fetch_dataset("TaiwanStockPrice", symbol="2330")


def test_live_fetcher_raises_quota_error_on_http_402(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FINMIND_API_TOKEN", "valid-token")
    fetcher = FinMindLiveFetcher()
    exc = urllib.error.HTTPError(
        url="https://api.finmindtrade.com/api/v4/data",
        code=402,
        msg="Payment Required",
        hdrs=None,
        fp=None,
    )
    with patch("services.source_ingestion.connectors.finmind_taiwan.open_external_url", side_effect=exc):
        with pytest.raises(FinMindQuotaError, match="HTTP 402"):
            fetcher.fetch_dataset("TaiwanStockPrice", symbol="2330")


def test_live_fetcher_raises_fetch_error_on_app_level_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FINMIND_API_TOKEN", "valid-token")
    error_body = {"msg": "Internal Server Error", "status": 500, "data": []}
    mock_resp = _mock_http_response(error_body)
    fetcher = FinMindLiveFetcher()
    with patch("services.source_ingestion.connectors.finmind_taiwan.open_external_url", return_value=mock_resp):
        with pytest.raises(FinMindFetchError, match="500"):
            fetcher.fetch_dataset("TaiwanStockPrice", symbol="2330")


def test_live_fetcher_broker_report_returns_payload_and_quota_meta(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FINMIND_API_TOKEN", "valid-token")
    broker_body = {"msg": "success", "status": 200, "data": [
        {"date": "2026-06-08", "stock_id": "2330", "securities_trader": "元大-南京",
         "securities_trader_id": "9A00", "buy": 2000, "sell": 100},
    ]}
    mock_resp = _mock_http_response(broker_body)
    fetcher = FinMindLiveFetcher()
    with patch("services.source_ingestion.connectors.finmind_taiwan.open_external_url", return_value=mock_resp):
        payload, quota_meta = fetcher.fetch_broker_report("2330", "2026-06-08")

    assert payload["status"] == 200
    assert quota_meta["http_status"] == 200
    assert "valid-token" not in json.dumps(quota_meta)


def test_live_fetcher_storage_objects_returns_manifest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FINMIND_API_TOKEN", "valid-token")
    manifest_body = {"msg": "success", "status": 200, "data": [
        {"object_name": "TaiwanStockTradingDailyReport/2026-06-08.parquet",
         "url": "https://signed.storage.example/download?token=SHOULD-NOT-BE-STORED"},
    ]}
    mock_resp = _mock_http_response(manifest_body)
    fetcher = FinMindLiveFetcher()
    with patch("services.source_ingestion.connectors.finmind_taiwan.open_external_url", return_value=mock_resp):
        payload, quota_meta = fetcher.fetch_storage_objects(
            FINMIND_BROKER_REPORT_DATASET, "2026-06-08"
        )

    assert len(payload["data"]) == 1
    assert "valid-token" not in json.dumps(quota_meta)


# ---------------------------------------------------------------------------
# _extract_quota_meta
# ---------------------------------------------------------------------------


def test_extract_quota_meta_from_dict_headers() -> None:
    headers = {
        "X-RateLimit-Limit": "600",
        "X-RateLimit-Remaining": "590",
        "X-RateLimit-Reset": "1749340800",
        "Content-Type": "application/json",
    }
    meta = _extract_quota_meta(headers)
    assert meta["ratelimit_limit"] == 600
    assert meta["ratelimit_remaining"] == 590
    assert meta["ratelimit_reset"] == 1749340800
    assert "Content-Type" not in meta


def test_extract_quota_meta_returns_empty_dict_for_none() -> None:
    assert _extract_quota_meta(None) == {}


def test_extract_quota_meta_handles_retry_after() -> None:
    headers = {"retry-after": "30"}
    meta = _extract_quota_meta(headers)
    assert meta.get("retry_after_seconds") == 30


# ---------------------------------------------------------------------------
# build_finmind_fetch_plan: active-universe fanout
# ---------------------------------------------------------------------------


def test_fetch_plan_archive_gets_only_price_baseline() -> None:
    plan = build_finmind_fetch_plan(
        {"core_universe": ["2330"], "candidate_universe": ["6505"],
         "archive_universe": ["2002", "1234"]},
        "2026-06-08",
    )
    archive_specs = [s for s in plan if s["universe_tier"] == "archive_universe"]
    archive_datasets = {s["dataset"] for s in archive_specs}
    assert archive_datasets == {"TaiwanStockPrice"}, (
        "archive symbols must only receive TaiwanStockPrice baseline"
    )


def test_fetch_plan_core_and_candidate_get_chip_and_broker() -> None:
    plan = build_finmind_fetch_plan(
        {"core_universe": ["2330"], "candidate_universe": ["6505"]},
        "2026-06-08",
    )
    core_datasets = {s["dataset"] for s in plan if s["symbol"] == "2330"}
    candidate_datasets = {s["dataset"] for s in plan if s["symbol"] == "6505"}
    assert "TaiwanStockPrice" in core_datasets
    assert "TaiwanStockInstitutionalInvestorsBuySell" in core_datasets
    assert FINMIND_BROKER_REPORT_DATASET in core_datasets
    assert "TaiwanStockNews" in core_datasets
    assert "TaiwanStockPrice" in candidate_datasets
    assert FINMIND_BROKER_REPORT_DATASET in candidate_datasets


def test_fetch_plan_broker_detail_skipped_when_disabled() -> None:
    plan = build_finmind_fetch_plan(
        {"core_universe": ["2330", "2317"]},
        "2026-06-08",
        include_broker_detail=False,
    )
    assert all(s["dataset"] != FINMIND_BROKER_REPORT_DATASET for s in plan)


def test_fetch_plan_broker_specs_use_broker_report_fetcher() -> None:
    plan = build_finmind_fetch_plan({"core_universe": ["2330"]}, "2026-06-08")
    broker_specs = [s for s in plan if s["dataset"] == FINMIND_BROKER_REPORT_DATASET]
    assert all(s["fetcher"] == "broker_report" for s in broker_specs)


def test_fetch_plan_dataset_specs_use_dataset_fetcher() -> None:
    plan = build_finmind_fetch_plan({"core_universe": ["2330"]}, "2026-06-08")
    dataset_specs = [s for s in plan if s["dataset"] != FINMIND_BROKER_REPORT_DATASET]
    assert all(s["fetcher"] == "dataset" for s in dataset_specs)


def test_fetch_plan_symbols_are_uppercased() -> None:
    plan = build_finmind_fetch_plan(
        {"core_universe": ["2330"], "archive_universe": ["tsm"]},
        "2026-06-08",
    )
    assert all(s["symbol"] == s["symbol"].upper() for s in plan)


def test_fetch_plan_empty_tiers_produce_no_specs() -> None:
    plan = build_finmind_fetch_plan({}, "2026-06-08")
    assert plan == []


# ---------------------------------------------------------------------------
# Daily refresh: no-payload scheduler request fetches live per active symbol
# ---------------------------------------------------------------------------

_BROKER_TOKEN_PATH = "services.source_ingestion.connectors.finmind_taiwan.open_external_url"


def _broker_refresh(request: dict):
    from services.source_ingestion.provider_adapters import execute_provider_owned_adapter

    adapter = FinMindTaiwanBrokerDailyReportAdapter()
    return execute_provider_owned_adapter(
        connector=adapter.connector(),
        fetch={**adapter.fetch_config(), "request": request},
        trace_id="trace-refresh",
    )


def test_broker_refresh_without_payload_fetches_per_symbol(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FINMIND_API_TOKEN", "valid-token")
    with patch(_BROKER_TOKEN_PATH, side_effect=lambda *a, **k: _mock_http_response(BROKER_DAILY_REPORT_PAYLOAD)) as opened:
        records = _broker_refresh({"symbols": ["2330"], "run_date": "2026-06-08"})
    assert opened.call_count == 1
    assert records and records[0].metadata["dataset"] == "tw_broker_top"
    assert records[0].metadata["redistribution_allowed"] is False
    assert records[0].metadata["event_time"] and records[0].metadata["available_time"]
    assert "valid-token" not in json.dumps([r.metadata for r in records], default=str)


def test_broker_refresh_missing_credential_makes_no_request(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FINMIND_API_TOKEN", raising=False)
    with patch(_BROKER_TOKEN_PATH) as opened:
        with pytest.raises(FinMindCredentialError):
            _broker_refresh({"symbols": ["2330"], "run_date": "2026-06-08"})
    opened.assert_not_called()


def test_broker_refresh_upstream_failure_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    from services.source_ingestion.connectors.base import SourceEvidenceError

    monkeypatch.setenv("FINMIND_API_TOKEN", "valid-token")
    err = urllib.error.HTTPError("https://api.finmindtrade.com/x", 500, "boom", http.client.HTTPMessage(), None)
    with patch(_BROKER_TOKEN_PATH, side_effect=err):
        with pytest.raises(SourceEvidenceError):
            _broker_refresh({"symbols": ["2330"], "run_date": "2026-06-08"})


def test_broker_refresh_malformed_or_empty_payload_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    from services.source_ingestion.connectors.base import SourceEvidenceError

    monkeypatch.setenv("FINMIND_API_TOKEN", "valid-token")
    with patch(_BROKER_TOKEN_PATH, return_value=_mock_http_response({"msg": "success", "status": 200, "data": []})):
        with pytest.raises((SourceEvidenceError, FinMindFetchError, ValueError)):
            _broker_refresh({"symbols": ["2330"], "run_date": "2026-06-08"})


def test_broker_refresh_requires_symbols_and_bounds_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    from services.source_ingestion.connectors.base import SourceEvidenceError

    monkeypatch.setenv("FINMIND_API_TOKEN", "valid-token")
    with patch(_BROKER_TOKEN_PATH) as opened:
        with pytest.raises(SourceEvidenceError):
            _broker_refresh({"run_date": "2026-06-08"})
        with pytest.raises(SourceEvidenceError):
            _broker_refresh({"symbols": [str(1000 + i) for i in range(201)], "run_date": "2026-06-08"})
    opened.assert_not_called()


def test_broker_refresh_normalizes_resolver_suffixes_to_bare_codes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FINMIND_API_TOKEN", "valid-token")
    seen: list[str] = []

    def fake_fetch(self, symbol, date):
        seen.append(symbol)
        return BROKER_DAILY_REPORT_PAYLOAD, {"request_url": f"https://api.finmindtrade.com/x?data_id={symbol}"}

    with patch.object(FinMindLiveFetcher, "fetch_broker_report", fake_fetch):
        _broker_refresh({"symbols": ["2330.TW", "2330", "2317.TWSE", "6488.TWO"], "run_date": "2026-06-08"})
    assert seen == ["2330", "2317", "6488"]


def test_broker_refresh_marks_partial_coverage_per_symbol(monkeypatch: pytest.MonkeyPatch) -> None:
    from services.source_ingestion.connectors.base import SourceEvidenceError

    monkeypatch.setenv("FINMIND_API_TOKEN", "valid-token")

    def fake_fetch(self, symbol, date):
        payload = BROKER_DAILY_REPORT_PAYLOAD if symbol == "2330" else {"msg": "success", "status": 200, "data": []}
        return payload, {"request_url": "https://api.finmindtrade.com/x"}

    with patch.object(FinMindLiveFetcher, "fetch_broker_report", fake_fetch):
        records = _broker_refresh({"symbols": ["2330.TW", "2317.TW"], "run_date": "2026-06-08"})
        coverage = records[0].metadata["refresh_coverage"]
        assert coverage["status"] == "partial"
        assert coverage["missing_symbols"] == ["2317"]
        assert coverage["covered_symbols"] == ["2330"]
        with pytest.raises(SourceEvidenceError):
            _broker_refresh({"symbols": ["2317.TW"], "run_date": "2026-06-08"})


def test_latest_published_broker_session_boundaries_and_metadata() -> None:
    from datetime import date, datetime, timezone

    from services.source_ingestion.connectors.finmind_taiwan import (
        FinMindTaiwanBrokerDailyReportAdapter,
        latest_published_broker_session,
    )

    utc = timezone.utc
    assert latest_published_broker_session(datetime(2026, 11, 12, 9, 59, tzinfo=utc)) == date(2026, 11, 11)
    assert latest_published_broker_session(datetime(2026, 11, 12, 10, 0, tzinfo=utc)) == date(2026, 11, 12)
    assert latest_published_broker_session(datetime(2026, 11, 15, 20, 0, tzinfo=utc)) == date(2026, 11, 13)
    closed = {date(2026, 11, 12)}
    assert latest_published_broker_session(
        datetime(2026, 11, 12, 11, 0, tzinfo=utc), is_session_day=lambda d: d not in closed
    ) == date(2026, 11, 11)
    with pytest.raises(ValueError):
        latest_published_broker_session(datetime(2026, 11, 12, 11, 0))
    meta = FinMindTaiwanBrokerDailyReportAdapter().connector().metadata
    assert meta["update_cadence"] == "daily_after_close_18_00_taipei"


def test_finmind_broker_top_rows_reject_suffix_alias_conflict_and_wrong_symbol() -> None:
    """Codex2 R2 Finding 4: trailing date text, date/mdate conflict, wrong symbol, and mixed batches."""
    adapter = FinMindTaiwanBrokerDailyReportAdapter(max_rank=2)
    cases = [
        [{"date": "2026-12-24wrong", "stock_id": "2330", "securities_trader": "甲", "buy": 1000, "sell": 0}],
        [{"date": "2026-12-24", "mdate": "2026-12-23", "stock_id": "2330", "securities_trader": "甲", "buy": 1000, "sell": 0}],
        [{"date": "2026-12-24", "stock_id": "2317", "securities_trader": "甲", "buy": 1000, "sell": 0}],
        [
            {"date": "2026-12-24", "stock_id": "2330", "securities_trader": "甲", "buy": 1000, "sell": 0},
            {"date": "2026-12-24wrong", "stock_id": "2330", "securities_trader": "乙", "buy": 0, "sell": 500},
        ],
    ]
    for payload in cases:
        assert adapter.top_rows_from_payload(payload, symbol="2330", trade_date="2026-12-24") == (), payload


@pytest.mark.parametrize("wrap", [lambda rows: rows, lambda rows: {"data": rows}, lambda rows: {"results": rows}])
def test_non_object_row_refuses_the_whole_finmind_batch(wrap) -> None:
    from services.source_ingestion.connectors import SourceEvidenceError
    from services.source_ingestion.connectors.finmind_taiwan import _rows_from_payload

    row = {"date": "2026-12-24", "stock_id": "2330"}
    assert _rows_from_payload(wrap([row])) == (row,)
    with pytest.raises(SourceEvidenceError, match="non-object"):
        _rows_from_payload(wrap([row, None]))


@pytest.mark.parametrize("body", [
    b'{"status": 200, "data": [{"stock_id": "9999", "stock_id": "2330", "date": "2026-12-24"}]}',
    b'{"status": 200, "data": [{"stock_id": "2330", "date": "2026-12-23", "date": "2026-12-24"}]}',
    b'{"status": 500, "status": 200, "data": []}',
])
def test_r10_ordinary_broker_fetch_refuses_duplicate_json_keys(body) -> None:
    fetcher = FinMindLiveFetcher()
    fetcher.resolve_token = lambda: "token-0123456789"
    fetcher._get_raw = lambda url, **kwargs: (body, {"http_status": 200})
    with pytest.raises(FinMindFetchError, match="duplicate keys"):
        fetcher.fetch_broker_report("2330", "2026-12-24")


@pytest.mark.parametrize("wrap", [
    lambda rows: {"data": rows},
    lambda rows: {"data": {"data": rows}},
    lambda rows: {"data": {"results": rows}},
    lambda rows: {"data": {"items": rows}},
    lambda rows: {"results": rows},
    lambda rows: {"items": rows},
])
@pytest.mark.parametrize("envelope,conflicting", [
    ({"date": "2026-12-24", "stock_id": "2330"}, False),
    ({"date": "2026-12-23"}, True),
    ({"stock_id": "2331"}, True),
])
def test_broker_envelope_is_compared_with_rows_in_every_form(wrap, envelope, conflicting) -> None:
    from services.source_ingestion.connectors.finmind_taiwan import broker_envelope_conflicts

    rows = [{"date": "2026-12-24", "stock_id": "2330", "securities_trader_id": "1", "buy": 1, "sell": 0}]
    assert broker_envelope_conflicts({**envelope, **wrap(rows)}) is conflicting


@pytest.mark.parametrize("key", ["date", "mdate", "trade_date", "Date"])
@pytest.mark.parametrize("nested", [False, True])
def test_r21_an_iso_datetime_is_one_date_under_every_name(key: str, nested: bool) -> None:
    from services.source_ingestion.connectors import finmind_taiwan

    adapter = finmind_taiwan.FinMindTaiwanBrokerDailyReportAdapter()
    base = {"stock_id": "2330", "securities_trader": "A", "securities_trader_id": "1", "price": 1, "buy": 5, "sell": 0}
    row = {**base, key: "2026-12-24T00:00:00Z", **({"raw_row": {"date": "2026-12-24"}} if nested else {})}
    got = adapter.top_rows_from_payload({"data": [row]}, symbol="2330", trade_date="2026-12-24")
    assert {r["date"] for r in got} == {"2026-12-24"}
    clash = {**row, "raw_row": {"date": "2026-12-23"}}
    assert adapter.top_rows_from_payload({"data": [clash]}, symbol="2330", trade_date="2026-12-24") == ()


@pytest.mark.parametrize("day", ["2026-12-25", "2026-12-26", "2099-01-05"])
def test_r22_broker_closed_or_unpublished_date_requests_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, day: str,
) -> None:
    from services.source_ingestion.connectors.base import SourceEvidenceError

    monkeypatch.setenv("FINMIND_API_TOKEN", "valid-token")
    rows = [{**row, "date": day} for row in BROKER_DAILY_REPORT_PAYLOAD["data"]]
    payload = {**BROKER_DAILY_REPORT_PAYLOAD, "data": rows}
    with patch(_BROKER_TOKEN_PATH, side_effect=lambda *a, **k: _mock_http_response(payload)) as opened:
        with pytest.raises(SourceEvidenceError, match="refused"):
            _broker_refresh({"symbols": ["2330"], "run_date": day})
    opened.assert_not_called()
    adapter = FinMindTaiwanBrokerDailyReportAdapter()
    for trade_date in (day, None):  # the request's date, or only the rows' own
        with pytest.raises(FinMindFetchError, match="refused"):
            adapter.records_from_daily_report_payload(payload, symbol="2330", trade_date=trade_date)


def test_r22_broker_published_session_is_requested_and_written(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FINMIND_API_TOKEN", "valid-token")
    rows = [{**row, "date": "2026-12-24"} for row in BROKER_DAILY_REPORT_PAYLOAD["data"]]
    payload = {**BROKER_DAILY_REPORT_PAYLOAD, "data": rows}
    with patch(_BROKER_TOKEN_PATH, side_effect=lambda *a, **k: _mock_http_response(payload)) as opened:
        records = _broker_refresh({"symbols": ["2330"], "run_date": "2026-12-24"})
    assert opened.call_count == 1
    assert records and {r.source_id.split(":")[2] for r in records} == {"2026-12-24"}


def test_r23_branch_detail_row_with_two_dates_is_refused() -> None:
    from services.source_ingestion.connectors import SourceEvidenceError
    from services.source_ingestion.connectors.finmind_taiwan import FinMindTaiwanBrokerDailyReportAdapter

    row = {"date": "2026-12-24", "mdate": "2026-12-25", "stock_id": "2330", "securities_trader": "A",
           "securities_trader_id": "1001", "buy": 1, "sell": 0}
    adapter = FinMindTaiwanBrokerDailyReportAdapter()
    with pytest.raises(SourceEvidenceError, match="also states dates"):
        adapter.branch_detail_records_from_payload([row])
    assert adapter.branch_detail_records_from_payload([{**row, "mdate": "2026-12-24"}])


def _broker_job(request: dict, job: dict):
    from services.source_ingestion.provider_adapters import execute_provider_owned_adapter

    adapter = FinMindTaiwanBrokerDailyReportAdapter()
    return execute_provider_owned_adapter(
        connector=adapter.connector(),
        fetch={**adapter.fetch_config(), "request": {"symbols": ["2330"], **request}},
        trace_id="trace-r23",
        job_parameters=job,
    )


@pytest.mark.parametrize("request_dates, job", [
    ({"date": "2026-12-24"}, {"run_date": "2026-12-25"}),
    ({"trade_date": "2026-12-24"}, {"run_date": "2026-12-25"}),
    ({"date": "2026-12-25", "trade_date": "2026-12-24"}, {"run_date": "2026-12-24"}),
    ({"run_date": "2026-12-23"}, {"run_date": "2026-12-24"}),  # the merge would hide this one
    ({"date": "2026-12-23"}, {"date": "2026-12-24"}),
    ({}, {"trade_date": "2026-12-24", "run_date": "2026-12-23"}),
    ({"date": "not-a-date"}, {"run_date": "2026-12-24"}),
])
def test_r23_broker_conflicting_request_dates_make_no_request(
    monkeypatch: pytest.MonkeyPatch, request_dates: dict, job: dict,
) -> None:
    from services.source_ingestion.connectors.base import SourceEvidenceError

    monkeypatch.setenv("FINMIND_API_TOKEN", "valid-token")
    rows = [{**row, "date": "2026-12-24"} for row in BROKER_DAILY_REPORT_PAYLOAD["data"]]
    replay = {"symbol": "2330", "payload": {**BROKER_DAILY_REPORT_PAYLOAD, "data": rows}}
    with patch(_BROKER_TOKEN_PATH) as opened:
        for extra in ({}, replay):  # live fetch and replayed payload
            with pytest.raises(SourceEvidenceError, match="request date"):
                _broker_job({**request_dates, **extra}, job)
    opened.assert_not_called()


@pytest.mark.parametrize("request_dates, job", [
    ({"date": "2026-12-24", "trade_date": "2026-12-24"}, {"run_date": "2026-12-24"}),
    ({"trade_date": "2026-12-24"}, {}),
    ({"date": "2026-12-24", "run_date": ""}, {}),
    ({}, {"run_date": "2026-12-24"}),
])
def test_r23_broker_agreeing_or_single_request_date_fetches_once(
    monkeypatch: pytest.MonkeyPatch, request_dates: dict, job: dict,
) -> None:
    monkeypatch.setenv("FINMIND_API_TOKEN", "valid-token")
    rows = [{**row, "date": "2026-12-24"} for row in BROKER_DAILY_REPORT_PAYLOAD["data"]]
    payload = {**BROKER_DAILY_REPORT_PAYLOAD, "data": rows}
    with patch(_BROKER_TOKEN_PATH, side_effect=lambda *a, **k: _mock_http_response(payload)) as opened:
        records = _broker_job(request_dates, job)
    assert opened.call_count == 1
    assert records and {r.source_id.split(":")[2] for r in records} == {"2026-12-24"}


_R24_ROW = {"date": "2026-12-24", "stock_id": "2330", "securities_trader": "A", "securities_trader_id": "1001",
            "buy": 1, "sell": 0}


@pytest.mark.parametrize("payload", [
    {"date": "2026-12-23", "data": [_R24_ROW]},
    {"trade_date": "2026-12-23", "data": [_R24_ROW]},
    {"data": {"date": "2026-12-23", "data": [_R24_ROW]}},
    {"data": [_R24_ROW], "items": [{**_R24_ROW, "date": "2026-12-23"}]},
    {"stock_id": "2317", "data": [_R24_ROW]},
])
def test_r24_branch_detail_judges_the_whole_envelope(payload) -> None:
    from services.source_ingestion.connectors import SourceEvidenceError
    from services.source_ingestion.connectors.finmind_taiwan import FinMindTaiwanBrokerDailyReportAdapter

    adapter = FinMindTaiwanBrokerDailyReportAdapter()
    with pytest.raises(SourceEvidenceError):
        adapter.branch_detail_records_from_payload(payload)
    agreeing = {"date": "2026-12-24", "stock_id": "2330", "data": [_R24_ROW]}
    assert len(adapter.branch_detail_records_from_payload(agreeing)) == 1


@pytest.mark.parametrize("missing", ["date", "stock_id"])
def test_r25_branch_packet_with_one_unattributable_row_is_refused_whole(missing) -> None:
    from services.source_ingestion.connectors import finmind_taiwan as fm

    good = {"stock_id": "2330", "date": "2026-06-08", "securities_trader": "甲", "buy": 1, "sell": 0}
    bad = {k: v for k, v in good.items() if k != missing}
    adapter = fm.FinMindTaiwanBrokerDailyReportAdapter()
    with pytest.raises(fm.SourceEvidenceError):
        adapter.branch_detail_records_from_payload([good, bad])


@pytest.mark.parametrize("field", ["as_of_date", "event_time"])
def test_r25_date_stated_above_the_rows_must_agree_with_them(field) -> None:
    from services.source_ingestion.connectors import finmind_taiwan as fm

    row = {"stock_id": "2330", "date": "2026-06-08", "securities_trader": "甲", "buy": 1, "sell": 0}
    payload = {"status": 200, "msg": "success", "data": [row], "raw_row": {field: "2026-06-05"}}
    adapter = fm.FinMindTaiwanBrokerDailyReportAdapter()
    assert adapter.top_rows_from_payload(payload) == ()
    with pytest.raises(fm.SourceEvidenceError):
        adapter.branch_detail_records_from_payload(payload)
