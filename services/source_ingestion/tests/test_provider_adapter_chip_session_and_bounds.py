"""Offline schedule -> provider dispatch -> isolated market storage regressions."""

import io
import json
from collections import Counter
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from services.source_ingestion.active_universe import build_active_universe_job_fanout
from services.source_ingestion.api_models import ActiveUniverseScheduleRequest
from services.source_ingestion.chip_publication_schedule import (
    ChipSessionUndecidable,
    chip_ssf_scope_error,
    stored_margin_session_lookup,
)
from services.source_ingestion import chip_publication_schedule
from services.source_ingestion.connectors import SourceEvidenceError, taiwan_official
from services.source_ingestion.connectors.taiwan_official import TaifexDerivativesChipAdapter
from services.source_ingestion.daily_bars_store import keyed_dataset_store
from services.source_ingestion.market_data_storage import MarketDataStorageWriter, _iter_normalized_rows
from services.source_ingestion.persona_source_reconciler import chip_profile_provider
from services.source_ingestion.provider_adapters import execute_provider_owned_adapter
from services.source_ingestion.scheduler import JsonlIngestScheduleStore

FLOW = "tw-official-tpex-institutional-flow"
SSF = "taifex_ssf_contracts"
TARGET = "2026-12-24"
DELAYED = "2026-12-23"


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path))
    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", "dual")
    monkeypatch.delenv("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS", raising=False)
    monkeypatch.delenv("SOURCE_INGEST_TW_HISTORY_SYMBOLS", raising=False)
    monkeypatch.setattr(taiwan_official, "open_external_url", lambda *a, **kw: pytest.fail("unexpected fetch"))


def pin_clock(monkeypatch, instant):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(instant).astimezone(tz)

    monkeypatch.setattr(taiwan_official, "datetime", Clock)


def scheduled(provider, dataset, payload, *, codes=(), venues=()):
    symbols = [f"{code}.TWSE" for code in codes]
    request = ActiveUniverseScheduleRequest(
        run_date=TARGET,
        members=[{"symbol": symbol, "tier": "core_universe"} for symbol in symbols],
        rules=[{
            "connector_id": provider.connector_id,
            "dataset": dataset,
            "eligible_tiers": ["core_universe"],
            "cadence": "daily_after_taifex_publication" if dataset.startswith("taifex") else "daily",
            "metadata": {
                "symbol_scope": "active_tw_paper_persona_underlyings" if codes else "global_no_symbol_filter",
            },
        }],
    )
    job, = build_active_universe_job_fanout(
        [member.to_domain() for member in request.members],
        rules=[rule.to_domain() for rule in request.rules],
        run_date=request.run_date,
        default_max_symbols_per_job=request.default_max_symbols_per_job,
        active_paper_symbols=symbols,
    )["jobs"]
    if codes:
        assert job["contracts"] == list(codes)
    fetch = provider.fetch_config()
    fetch["request"]["payload"] = payload
    if venues:
        fetch["request"]["venues"] = list(venues)
    return dict(connector=provider.connector(), fetch=fetch, trace_id="replay", job_parameters=job)


def write_and_check(tmp_path, call, session, count):
    records = execute_provider_owned_adapter(**call)
    assert len(records) == count
    writer = MarketDataStorageWriter(tmp_path)
    manifest = writer.write_run(
        result=SimpleNamespace(records=records, run=SimpleNamespace(ingest_run_id="replay")),
        connector=call["connector"],
    )
    assert not writer.keyed_errors and not manifest.keyed_rejections
    for refs in (manifest.raw_refs, manifest.normalized_refs):
        ref, = refs
        assert ref["date"] == session
        path = Path(ref["uri"])
        assert path.parent.name == f"date={session}"
        rows = list(_iter_normalized_rows(path))
        assert len(rows) == count
        for row in rows:
            meta = row["metadata"]
            assert meta["ingest_job"]["run_date"] == TARGET
            assert meta["normalized_row"]["date"] == meta["date"] == session
            assert meta.get("as_of_date", session) == session
    store = keyed_dataset_store(tmp_path, call["job_parameters"]["dataset"])
    if store:
        keyed = store.read_partition(store.read_manifest(session))
        assert len(keyed) == count
        assert {item["metadata"]["normalized_row"]["date"] for item in keyed.values()} == {session}
        if session != TARGET:
            assert store.read_manifest(TARGET) is None
    return records


@pytest.mark.parametrize("instant", ["2026-12-25T06:49:00+08:00", "2026-12-26T08:25:00+08:00"])
@pytest.mark.parametrize("session", [DELAYED, TARGET])
def test_institutional_session_survives_storage(tmp_path, monkeypatch, instant, session):
    pin_clock(monkeypatch, instant)
    payload = [{"Date": session.replace("-", ""), "SecuritiesCompanyCode": "6488"}]
    call = scheduled(chip_profile_provider(FLOW), "tw_institutional_flow", payload, venues=["TPEx"])
    write_and_check(tmp_path, call, session, 1)


def ssf_call(count, cap):
    codes = [str(2000 + i) for i in range(count)]
    payload = {
        "SingleStockFuturesMargining": [], "SingleStockFuturesETFMargining": [],
        "DailyMarketReportFut": [], "FinalSettlementPriceSSF": [], "stockLists": {},
    }
    for i, code in enumerate(codes):
        family = "A" + chr(ord("A") + i)
        payload["stockLists"][family] = {"unit": 2000, "underlying_code": code}
        payload["SingleStockFuturesMargining"].append({
            "Contract": family + "F", "UnderlyingSecurityCode": code, "Date": DELAYED,
        })
        for month in range(1, 6):
            payload["DailyMarketReportFut"].append({
                "Date": DELAYED, "Contract": family + "F", "ContractMonth(Week)": f"20270{month}",
                "TradingSession": "一般", "SettlementPrice": "123",
            })
    provider = TaifexDerivativesChipAdapter(dataset=SSF, max_records=5000)
    call = scheduled(provider, SSF, payload, codes=codes)
    call["fetch"]["max_records"] = cap
    return call


def test_ssf_rejects_partial_snapshot_before_storage():
    with pytest.raises(SourceEvidenceError, match="max_records"):
        execute_provider_owned_adapter(**ssf_call(21, 100))


@pytest.mark.parametrize("count", [20, 21])
def test_ssf_complete_snapshot(tmp_path, count):
    size = count * 5
    records = write_and_check(tmp_path, ssf_call(count, size), DELAYED, size)
    ids = {r.metadata["normalized_row"]["contract_id"] for r in records}
    assert len(ids) == size
    assert all(set(r.metadata["normalized_row"]["snapshot_contract_ids"]) == ids for r in records)


@pytest.mark.parametrize("layer", ["adapter_config", "request", "job"])
def test_ssf_tightest_cap_wins_even_if_overridden(layer):
    call = ssf_call(21, 5000)
    job = call["job_parameters"]
    job.update(max_records=5000, _effective_max_records=5000)
    config = job if layer == "job" else call["fetch"][layer]
    config["max_records"] = 100
    with pytest.raises(SourceEvidenceError, match="refusing to truncate"):
        execute_provider_owned_adapter(**call)


@pytest.mark.parametrize("bad", [None, 0, False, True, -1, 100.5, "unknown", ""])
@pytest.mark.parametrize("layer", ["fetch", "adapter_config", "request", "job"])
def test_invalid_limit_rejected_before_fetch(layer, bad):
    call = ssf_call(1, 5000)
    fetch = call["fetch"]
    del fetch["request"]["payload"]
    layers = {"fetch": fetch, "job": call["job_parameters"], **fetch}
    layers[layer]["max_records"] = bad
    with pytest.raises(SourceEvidenceError, match="max_records"):
        execute_provider_owned_adapter(**call)


def test_ssf_honors_default_bound_and_retains_absences_after_exact_fit():
    call = ssf_call(21, 5000)
    fetch = call["fetch"]
    del fetch["max_records"], fetch["adapter_config"]["max_records"]
    with pytest.raises(SourceEvidenceError, match="max_records"):
        execute_provider_owned_adapter(**call)
    # The last family is absent in the margin table. Even when exactly 100
    # records fit, scanning must continue to collect this absence.
    absent = fetch["request"]["payload"]["SingleStockFuturesMargining"].pop()
    records = execute_provider_owned_adapter(**call)
    assert len(records) == 100
    assert records[0].metadata["normalized_row"]["snapshot_absent_contracts"] == [absent["Contract"]]


def test_ssf_empty_scope_snapshot_is_one_dated_tombstone():
    call = ssf_call(2, 1)
    call["fetch"]["request"]["payload"]["SingleStockFuturesMargining"].clear()
    record, = execute_provider_owned_adapter(**call)
    row = record.metadata["normalized_row"]
    assert row["tombstone"] is True
    assert row["snapshot_contract_ids"] == []
    assert row["snapshot_scope"] == ["2000", "2001"]
    assert row["date"] == record.metadata["date"] == DELAYED
    assert "as_of_date" not in record.metadata


@pytest.mark.parametrize("invalid", [None, "20261232", TARGET])
def test_ssf_missing_invalid_or_mixed_market_dates_fail(invalid):
    call = ssf_call(1, 5)
    call["fetch"]["request"]["payload"]["DailyMarketReportFut"][-1]["Date"] = invalid
    with pytest.raises(SourceEvidenceError):
        execute_provider_owned_adapter(**call)


@pytest.mark.parametrize("row", [
    {}, {"Date": "20261232"}, {"Date": "bad20261223"}, {"Date": False},
    {"Date": DELAYED, "trade_date": TARGET}, {"Date": "1151223", "日期": "1151224"},
])
def test_institutional_missing_or_conflicting_date_is_not_supplied_by_job(row):
    payload = [{"Date": DELAYED, "Code": "1000"}, {"Code": "1001", **row}]
    call = scheduled(chip_profile_provider(FLOW), "tw_institutional_flow", payload, venues=["TPEx"])
    call["job_parameters"].update(date=TARGET, trade_date=TARGET)
    with pytest.raises(SourceEvidenceError):
        execute_provider_owned_adapter(**call)


def test_full_market_header_date_and_effective_cap(tmp_path):
    payload = {"date": "115/12/23", "data": [{"Code": "1000"}, {"Code": "1001"}]}
    call = scheduled(chip_profile_provider(FLOW), "tw_institutional_flow", payload, venues=["TPEx"])
    call["fetch"]["max_records"] = 1
    with pytest.raises(SourceEvidenceError, match="max_records"):
        execute_provider_owned_adapter(**call)
    call["fetch"]["max_records"] = 2
    write_and_check(tmp_path, call, DELAYED, 2)
    payload["data"][0]["Date"] = TARGET
    with pytest.raises(SourceEvidenceError):
        execute_provider_owned_adapter(**call)


@pytest.mark.parametrize("venue", ["TWSE", "TPEx"])
def test_margin_chain_requires_comparable_previous_balances_and_overlap(tmp_path, monkeypatch, venue):
    pin_clock(monkeypatch, "2026-12-26T08:25:00+08:00")
    provider = chip_profile_provider(f"tw-official-{venue.lower()}-margin-balances")
    payload = [{"Code": "2330", "Date": DELAYED, "融資今日餘額": "100", "融券今日餘額": "20"}]
    call = scheduled(provider, "tw_margin_short_balance", payload, venues=[venue])
    write_and_check(tmp_path, call, DELAYED, 1)
    for row in ({"Code": "2330"}, {"Code": "2317", "融資前日餘額": "100", "融券前日餘額": "20"}):
        payload[0] = row
        with pytest.raises(SourceEvidenceError):
            execute_provider_owned_adapter(**call)
    payload[0] = {"Code": "2330", "融資前日餘額": "100", "融券前日餘額": "20", "融資今日餘額": "110", "融券今日餘額": "20"}
    record, = write_and_check(tmp_path, call, TARGET, 1)
    assert record.metadata["normalized_row"]["session_chain"]["status"] == "chain_verified"


@pytest.mark.parametrize("dataset", [
    "tw_margin_short_balance", "tw_securities_lending", "tw_day_trading", "tw_institutional_flow",
])
def test_unprofiled_official_chip_does_not_borrow_job_date(dataset):
    provider = taiwan_official.TaiwanOfficialMarketDatasetAdapter()
    payload = [{"Code": "2330"}]
    call = scheduled(provider, dataset, payload, venues=["TPEx"])
    with pytest.raises(SourceEvidenceError):
        execute_provider_owned_adapter(**call)
    payload[0]["Date"] = DELAYED
    record, = execute_provider_owned_adapter(**call)
    assert record.metadata["date"] == DELAYED
    assert "as_of_date" not in record.metadata


@pytest.mark.parametrize(("connector", "contract"), [
    ("tw-taifex-institutional-positions", "TX"),
    ("tw-taifex-put-call", "TXO"),
    ("tw-taifex-tx-daily", "TX"),
])
def test_taifex_profile_dates_and_overflow(tmp_path, connector, contract):
    provider = chip_profile_provider(connector)
    row = {
        "Date": DELAYED, "Contract": contract, "TradingSession": "一般",
        "ContractMonth(Week)": "202701", "Volume": "20", "OpenInterest": "30",
        "Open": "1", "High": "2", "Low": "1", "Last": "1", "SettlementPrice": "1",
    }
    payload = [row]
    call = scheduled(provider, provider.dataset, payload)
    call["fetch"]["max_records"] = 1
    write_and_check(tmp_path, call, DELAYED, 1)
    payload.append({**row, "ContractMonth(Week)": "202702"})
    with pytest.raises(SourceEvidenceError, match="max_records"):
        execute_provider_owned_adapter(**call)
    payload.pop()
    del row["Date"]
    with pytest.raises(SourceEvidenceError):
        execute_provider_owned_adapter(**call)


def test_put_call_multiple_sessions_are_partitioned_individually(tmp_path):
    provider = chip_profile_provider("tw-taifex-put-call")
    payload = [{"Date": DELAYED}, {"Date": TARGET}]
    call = scheduled(provider, provider.dataset, payload)
    records = execute_provider_owned_adapter(**call)
    manifest = MarketDataStorageWriter(tmp_path).write_run(
        result=SimpleNamespace(records=records, run=SimpleNamespace(ingest_run_id="multi")),
        connector=call["connector"],
    )
    for refs in (manifest.raw_refs, manifest.normalized_refs):
        assert {(ref["date"], ref["row_count"]) for ref in refs} == {(DELAYED, 1), (TARGET, 1)}
    payload[0]["event_time"] = f"{TARGET}T00:00:00Z"
    with pytest.raises(SourceEvidenceError, match="event_time"):
        execute_provider_owned_adapter(**call)


def test_weekly_tdcc_keeps_its_bounded_sample_and_provider_date():
    provider = taiwan_official.TdccShareholdingDistributionAdapter(max_records=1)
    payload = [{"Code": "2330", "Date": DELAYED}, {"Code": "2317", "Date": TARGET}]
    call = scheduled(provider, "tdcc_shareholding_distribution", payload)
    record, = execute_provider_owned_adapter(**call)
    assert record.metadata["date"] == DELAYED
    assert "as_of_date" not in record.metadata


@pytest.mark.parametrize("ssf", [False, True], ids=["PutCallRatio", "SSF"])
def test_request_ceiling_with_frontier_retry(tmp_path, monkeypatch, ssf):
    if ssf:
        call = ssf_call(1, 5)
    else:
        provider = chip_profile_provider("tw-taifex-put-call")
        call = scheduled(provider, provider.dataset, [])
    payload = call["fetch"]["request"].pop("payload")
    attempts = Counter()

    def offline(request, **kwargs):
        name = request.full_url.rsplit("/", 1)[-1]
        attempts[name] += 1
        # Each preceding endpoint succeeds only on its last attempt.
        # The last endpoint exhausts all attempts in both frontier claims.
        if name in {"SSFLists", "PutCallRatio"} or attempts[name] % 3:
            raise TimeoutError("offline transient read failure")
        return io.BytesIO(json.dumps(payload[name]).encode())

    monkeypatch.setattr(taiwan_official, "open_external_url", offline)
    monkeypatch.setattr(taiwan_official.time, "sleep", lambda _: None)
    store = JsonlIngestScheduleStore(tmp_path / "schedule.jsonl")
    item = store.enqueue_frontier(connector_id=call["connector"].connector_id, job_parameters=call["job_parameters"])
    for status in ("retry", "failed"):
        claimed = store.claim_frontier(item.frontier_id)
        call["job_parameters"] = claimed.job_parameters
        with pytest.raises(SourceEvidenceError, match="failed after 3 attempts") as error:
            execute_provider_owned_adapter(**call)
        item = store.fail_frontier(item.frontier_id, error=str(error.value), backoff_seconds=0)
        assert item.status == status
    assert len(attempts) == (5 if ssf else 1)
    assert set(attempts.values()) == {6}


def test_dateless_margin_needs_calendar_and_cannot_verify_null_against_null(tmp_path, monkeypatch):
    provider = chip_profile_provider("tw-official-twse-margin-balances")
    payload = [{"Code": "2330", "融資今日餘額": "100", "融券今日餘額": "50"}]
    call = scheduled(provider, "tw_margin_short_balance", payload, venues=["TWSE"])
    pin_clock(monkeypatch, "2040-12-25T08:25:00+08:00")
    with pytest.raises(SourceEvidenceError):
        execute_provider_owned_adapter(**call)
    pin_clock(monkeypatch, "2026-12-24T08:25:00+08:00")
    write_and_check(tmp_path, call, DELAYED, 1)
    pin_clock(monkeypatch, "2026-12-25T08:25:00+08:00")
    with pytest.raises(SourceEvidenceError):
        execute_provider_owned_adapter(**call)


@pytest.mark.parametrize(("instant", "session"), [
    ("2026-12-25T06:49:00+08:00", DELAYED),
    ("2026-12-25T06:50:00+08:00", TARGET),
    ("2026-12-26T08:25:00+08:00", TARGET),
])
def test_taifex_publication_boundary_and_source_partition(tmp_path, monkeypatch, instant, session):
    from services.source_ingestion.chip_publication_schedule import governed_chip_session_day, latest_published_chip_session

    pin_clock(monkeypatch, instant)
    provider = chip_profile_provider("tw-taifex-put-call")
    expected = latest_published_chip_session(
        provider.connector_id, datetime.fromisoformat(instant), is_session_day=governed_chip_session_day,
    )
    assert expected.isoformat() == session
    call = scheduled(provider, provider.dataset, [{"Date": session}])
    write_and_check(tmp_path, call, session, 1)


@pytest.mark.parametrize("month", ["202603", "202701"])
def test_ssf_margin_row_stating_one_month_refuses_the_other_months(month):
    call = ssf_call(2, 5000)
    call["fetch"]["request"]["payload"]["SingleStockFuturesMargining"][1]["ContractMonth"] = month
    with pytest.raises(SourceEvidenceError, match="ContractMonth"):
        execute_provider_owned_adapter(**call)


@pytest.mark.parametrize("key,value", [
    ("raw_margin_row", {"Contract": "AAF", "UnderlyingSecurityCode": "2000"}),
    ("raw_market_row", {"Contract": "AAF"}),
    ("raw_row", {"margin": {"Contract": "AAF"}, "market": {}}),
    ("raw_row", {"Contract": "AAF"}),
])
def test_ssf_empty_set_refuses_raw_contract_evidence(key, value):
    call = ssf_call(1, 5000)
    payload = call["fetch"]["request"]["payload"]
    payload["SingleStockFuturesMargining"] = []
    payload["DailyMarketReportFut"] += [{**payload["DailyMarketReportFut"][0], "Contract": "ABF"}]
    payload["stockLists"]["AB"] = {"unit": 2000, "underlying_code": "9999"}
    payload["SingleStockFuturesMargining"] = [{"Contract": "ABF", "UnderlyingSecurityCode": "9999", "Date": DELAYED}]
    payload["DailyMarketReportFut"] = [r for r in payload["DailyMarketReportFut"] if r["Contract"] == "ABF"]
    record, = execute_provider_owned_adapter(**call)
    meta = json.loads(json.dumps(dict(record.metadata)))
    receipt = {"ingest_run_id": "r", "status": "completed", "normalized_count": 1}

    def error():
        return chip_ssf_scope_error(meta, ["2000"], receipt, {"source_ingest_run_id": "r"}, meta["date"], record.source_id)

    assert error() is None
    for holder in (meta, meta["normalized_row"]):
        saved = holder.get(key)
        holder[key] = value
        assert "tombstone has contract evidence" in error()
        holder.pop(key) if saved is None else holder.update({key: saved})


@pytest.mark.parametrize("raw,refused", [
    ({}, True),
    ({"payload_raw_dates": {"Date": "1151223"}}, True),  # a wrong chain refutes the row despite a raw date
    ({"session_chain": None}, True),  # dated, no raw date, no chain: the readback refuses it too
    ({"session_chain": None, "raw_row": {"Date": "1151223"}}, False),
])
def test_invalid_stored_chain_cannot_anchor_the_next_margin_session(tmp_path, raw, refused):
    cid = "tw-official-twse-margin-balances"
    chain = {"connector_id": cid, "session": "2026-12-23", "status": "gap_bridged",
             "matched_count": 1, "mismatched_count": 0}
    row = {"symbol": "2330", "date": "2026-12-23", "margin_balance": 1, "session_chain": chain, **raw}
    part = tmp_path / "normalized/tw_margin_short_balance/date=2026-12-23"
    part.mkdir(parents=True)
    (part / "run.jsonl").write_text(json.dumps({"connector_id": cid, "metadata": {"normalized_row": row}}) + "\n")
    lookup = stored_margin_session_lookup(tmp_path)
    if refused:
        with pytest.raises(ChipSessionUndecidable, match="invalid session_chain"):
            lookup(cid, date(2026, 12, 23))
    else:
        assert lookup(cid, date(2026, 12, 23))["2330"]["margin_balance"] == 1


@pytest.mark.parametrize("acquired,refused", [
    (None, True), ("2026-11-17T00:00:00Z", True), ("2026-11-17T17:00:00", True), ("2026-11-18T06:00:00Z", False),
])
def test_dateless_previous_row_needs_an_acquisition_time_of_its_session(tmp_path, acquired, refused):
    cid = "tw-official-twse-margin-balances"
    row = {"symbol": "2330", "date": "2026-11-17", "margin_balance": 1, "margin_previous_balance": 1,
           "ingest_time": acquired,
           "session_chain": {"connector_id": cid, "session": "2026-11-17", "status": "chain_verified",
                             "matched_count": 1, "mismatched_count": 0}}
    part = tmp_path / "normalized/tw_margin_short_balance/date=2026-11-17"
    part.mkdir(parents=True)
    (part / "run.jsonl").write_text(json.dumps({"connector_id": cid, "metadata": {"normalized_row": row}}) + "\n")
    lookup = stored_margin_session_lookup(tmp_path)
    if refused:
        with pytest.raises(ChipSessionUndecidable):
            lookup(cid, date(2026, 11, 17))
    else:
        assert lookup(cid, date(2026, 11, 17))["2330"]["margin_balance"] == 1


@pytest.mark.parametrize("table,column", [
    ("SingleStockFuturesMargining", "ContractMonth"), ("SingleStockFuturesMargining", "UnderlyingSecurityCode"),
    ("DailyMarketReportFut", "UnderlyingSecurityCode"), ("DailyMarketReportFut", "到期月份(週別)"),
])
@pytest.mark.parametrize("value", [0, False, "0"])
def test_r17_ssf_zero_or_false_identity_is_refused(table, column, value):
    call = ssf_call(2, 5000)
    call["fetch"]["request"]["payload"][table][0][column] = value
    with pytest.raises(SourceEvidenceError):
        execute_provider_owned_adapter(**call)


@pytest.mark.parametrize("value", [0, False])
def test_r17_ssf_readback_refuses_a_zero_or_false_identity(value):
    from services.source_ingestion.connectors.taiwan_official import ssf_raw_row_identity

    with pytest.raises(SourceEvidenceError, match="invalid"):
        ssf_raw_row_identity({"Contract": "AAF", "raw_row": {"ContractMonth": value}})


def test_r18_ssf_zero_underlying_with_a_venue_suffix_is_refused():
    call = ssf_call(2, 5000)
    payload = call["fetch"]["request"]["payload"]
    payload["SingleStockFuturesMargining"][0]["UnderlyingSecurityCode"] = "0.TW"
    with pytest.raises(SourceEvidenceError, match="invalid"):
        execute_provider_owned_adapter(**call)


def _dated_call(kind: str, day: str):
    """One scheduled call of each dated chip source, every raw date stating ``day``."""
    compact = day.replace("-", "")
    if kind == "ssf":
        call = ssf_call(2, 5000)
        payload = call["fetch"]["request"]["payload"]
        for table in ("SingleStockFuturesMargining", "DailyMarketReportFut"):
            payload[table] = [{**row, "Date": compact} for row in payload[table]]
        return call, payload["DailyMarketReportFut"]
    cid = {"tx": "tw-taifex-tx-daily", "futures": "tw-taifex-institutional-positions", "put_call": "tw-taifex-put-call",
           "margin": "tw-official-twse-margin-balances"}[kind]
    if kind == "tx":
        row = {"Date": compact, "Contract": "TX", "ContractMonth(Week)": "202701", "TradingSession": "一般",
               **{key: "1" for key in ("Open", "High", "Low", "Last", "Volume", "SettlementPrice", "OpenInterest")}}
    elif kind == "margin":
        row = {"Code": "2330", "Date": compact, "MarginPurchaseBalance": "10", "ShortSaleBalance": "1"}
    else:
        name = "institutional_json_derived.json" if kind == "futures" else "put_call_ratio_json_recorded.json"
        path = Path(__file__).parent / "fixtures/taifex_openapi_forms" / name
        row = json.loads(path.read_text(encoding="utf-8-sig"))[0]
        row = {**row, ("日期" if "日期" in row else "Date"): compact}
    provider = chip_profile_provider(cid)
    payload = [row]
    if kind == "margin":
        return scheduled(provider, "tw_margin_short_balance", payload, venues=["TWSE"]), payload
    return scheduled(provider, provider.dataset, payload), payload


@pytest.mark.parametrize("kind", ["ssf", "tx", "futures", "put_call", "margin"])
@pytest.mark.parametrize("day,instant,refused", [
    ("2026-12-25", "2026-12-26T08:25:00+08:00", "not a trading session"),
    ("2026-12-28", "2026-12-26T08:25:00+08:00", "had not closed"),
    ("2026-12-24", "2026-12-24T12:00:00+08:00", "had not closed"),
    ("2026-12-24", "2026-12-24T14:00:00+08:00", None),
    ("2026-12-23", "2026-12-26T08:25:00+08:00", None),
])
def test_r19_only_closed_sessions_are_written(monkeypatch, kind, day, instant, refused):
    pin_clock(monkeypatch, instant)
    call, _ = _dated_call(kind, day)
    if refused:
        with pytest.raises(SourceEvidenceError, match=refused):
            execute_provider_owned_adapter(**call)
    else:
        assert {record.metadata["date"] for record in execute_provider_owned_adapter(**call)} == {day}


@pytest.mark.parametrize("kind", ["ssf", "tx", "futures", "put_call", "margin"])
@pytest.mark.parametrize("extra", [{"as_of_date": "2026-12-23"}, {"payload_raw_dates": {"Date": "20261223"}}])
def test_r19_any_raw_date_layer_is_checked_before_the_write(monkeypatch, kind, extra):
    pin_clock(monkeypatch, "2026-12-25T08:25:00+08:00")
    call, rows = _dated_call(kind, TARGET)
    rows[0].update(extra)
    with pytest.raises(SourceEvidenceError, match="conflict"):
        execute_provider_owned_adapter(**call)


def _with_envelope(call, kind, rows, extra):
    if kind == "ssf":
        call["fetch"]["request"]["payload"].update(extra)
    else:
        table = "DailyMarketReportFut" if kind == "tx" else "data"
        call["fetch"]["request"]["payload"] = {table: rows, **extra}
    return call


@pytest.mark.parametrize("kind", ["ssf", "tx", "futures", "put_call", "margin"])
@pytest.mark.parametrize("extra", [
    {"as_of_date": DELAYED}, {"payload_raw_dates": {"Date": "20261223"}}, {"event_time": DELAYED},
    {"price_date": DELAYED},
])
def test_r20_response_header_and_row_date_layers(monkeypatch, kind, extra):
    pin_clock(monkeypatch, "2026-12-25T08:25:00+08:00")
    call, rows = _dated_call(kind, TARGET)
    with pytest.raises(SourceEvidenceError, match="conflict|contradict"):
        execute_provider_owned_adapter(**_with_envelope(call, kind, rows, extra))
    call, rows = _dated_call(kind, TARGET)
    rows[0].update(extra)
    with pytest.raises(SourceEvidenceError, match="conflict|contradict"):
        execute_provider_owned_adapter(**call)


@pytest.mark.parametrize("drop", ["clear", "pop"])
def test_r20_ssf_rows_dropped_by_the_join_still_state_their_date(monkeypatch, drop):
    pin_clock(monkeypatch, "2026-12-25T08:25:00+08:00")
    call, rows = _dated_call("ssf", TARGET)
    margins = call["fetch"]["request"]["payload"]["SingleStockFuturesMargining"]
    margins.clear() if drop == "clear" else margins.pop(0)
    rows[0]["payload_raw_dates"] = {"Date": "20261223"}
    with pytest.raises(SourceEvidenceError, match="conflict"):
        execute_provider_owned_adapter(**call)


def test_r20_tx_rows_dropped_by_the_contract_filter_still_state_their_date(monkeypatch):
    pin_clock(monkeypatch, "2026-12-25T08:25:00+08:00")
    call, rows = _dated_call("tx", TARGET)
    rows.append({**rows[0], "ContractMonth(Week)": "202701/202702", "Date": "20261223"})
    with pytest.raises(SourceEvidenceError, match="conflict|mixes"):
        execute_provider_owned_adapter(**call)


@pytest.mark.parametrize("kind,day", [("futures", "20261224"), ("put_call", "20261223")])
def test_r20_a_row_dated_under_another_column_name_is_not_dropped(monkeypatch, kind, day):
    pin_clock(monkeypatch, "2026-12-25T08:25:00+08:00")
    call, rows = _dated_call(kind, TARGET)
    second = {k: v for k, v in rows[0].items() if k not in ("Date", "日期")}
    second["資料日期"] = day
    for name in ("身分別", "身份別", "Item"):
        if name in second:
            second[name] = "another participant"
    rows.append(second)
    records = execute_provider_owned_adapter(**call)
    assert len(records) == 2
    assert {r.metadata["date"].replace("-", "") for r in records} == {"20261224", day}


@pytest.mark.parametrize("dataset", [
    "tw_margin_short_balance", "tw_securities_lending", "tw_day_trading", "tw_institutional_flow",
])
@pytest.mark.parametrize("extra,refused", [
    ({"Date": "20261225"}, "not a trading session"), ({"Date": "20261228"}, "had not closed"),
    ({"Date": "20261224", "as_of_date": DELAYED}, "conflict"), ({"Date": "20261224"}, None),
])
def test_r20_unprofiled_official_chip_shares_the_write_gate(monkeypatch, dataset, extra, refused):
    pin_clock(monkeypatch, "2026-12-25T08:25:00+08:00")
    provider = taiwan_official.TaiwanOfficialMarketDatasetAdapter()
    call = scheduled(provider, dataset, [{"Code": "2330", **extra}], venues=["TPEx"])
    if refused:
        with pytest.raises(SourceEvidenceError, match=refused):
            execute_provider_owned_adapter(**call)
    else:
        record, = execute_provider_owned_adapter(**call)
        assert record.metadata["date"] == TARGET


@pytest.mark.parametrize("cid", [
    "tw-official-tpex-margin-balances", "tw-official-tpex-institutional-flow", "tw-official-tpex-securities-lending",
    "tw-official-tpex-day-trading",
])
@pytest.mark.parametrize("extra,refused", [
    ({}, False), ({"as_of_date": "2026-12-24"}, False), ({"日期": "20261224"}, False),
    ({"as_of_date": "2026-12-23"}, True), ({"price_date": "2026-12-23"}, True), ({"日期": "20261223"}, True),
])
def test_r21_header_dated_rows_judge_every_row_date(cid: str, extra: dict, refused: bool) -> None:
    dataset = {"margin-balances": "tw_margin_short_balance", "institutional-flow": "tw_institutional_flow",
               "securities-lending": "tw_securities_lending", "day-trading": "tw_day_trading"}[cid.split("tpex-")[1]]
    adapter = taiwan_official.TaiwanOfficialMarketDatasetAdapter(connector_id="tw-twse-tpex-official-market")
    row = {"Code": "2330", "SecuritiesCompanyCode": "2330", "MarginPurchaseBalance": "10", "ShortSaleBalance": "1",
           **extra}
    call = lambda: adapter.records_from_payload(
        dataset, "TPEx", {"Date": "20261224", "data": [row]},
        fetch_time=datetime.fromisoformat("2026-12-25T08:25:00+08:00"))
    if refused:
        with pytest.raises(SourceEvidenceError):
            call()
    else:
        assert {r.metadata["date"] for r in call()} == {"2026-12-24"}


def test_r21_tdcc_reads_every_date_spelling_and_keeps_the_sample_limit() -> None:
    adapter = taiwan_official.TdccShareholdingDistributionAdapter()
    base = {"證券代號": "2330", "持股分級": "1", "人數": "1", "股數": "1"}
    rows = [{**base, "Date": "20261223"}, {**base, "TradingDate": "20261223", "持股分級": "2"}]
    got = adapter.normalized_rows_from_payload(rows, max_records=2)
    assert [r["date"] for r in got] == ["2026-12-23", "2026-12-23"]
    assert len(adapter.normalized_rows_from_payload(rows, max_records=1)) == 1
    with pytest.raises(SourceEvidenceError):
        adapter.normalized_rows_from_payload([{**base, "Date": "20261224", "as_of_date": "2026-12-23"}])


@pytest.mark.parametrize("kind", ["futures", "put_call"])
def test_r21_taifex_rows_never_borrow_the_header_or_job_date(kind: str) -> None:
    call, payload = _dated_call(kind, "2026-12-24")
    undated = {k: v for k, v in payload[0].items() if k not in ("Date", "日期")}
    call["fetch"]["request"]["payload"] = {"Date": "20261224", "data": [undated]}
    with pytest.raises(SourceEvidenceError, match="no provider date"):
        execute_provider_owned_adapter(**call)


@pytest.mark.parametrize("source_id,refused", [
    ("tw-taifex:taifex_ssf_contracts:QQF::abc", True), ("tw-taifex:taifex_ssf_contracts::202701:abc", True),
    (None, False),
])
def test_r21_ssf_partial_source_id_is_a_contradiction(source_id, refused: bool) -> None:
    call, _ = _dated_call("ssf", "2026-12-24")
    record = execute_provider_owned_adapter(**call)[0]
    meta = dict(record.metadata)
    error = chip_publication_schedule.chip_ssf_scope_error(
        meta, [meta["normalized_row"]["underlying_code"]],
        {"ingest_run_id": "r", "normalized_count": meta["normalized_row"]["snapshot_record_count"]},
        {"source_ingest_run_id": "r"}, "2026-12-24", source_id or record.source_id)
    assert bool(error) is refused, error


def _other_group(meta):
    for holder in (meta, meta["normalized_row"]):
        for key in ("snapshot_scope", "snapshot_underlyings", "snapshot_empty_underlyings"):
            if key in holder:
                holder[key] = ["3000"]
        if "underlying_code" in holder:
            holder["underlying_code"] = "3000"
    meta["ingest_job"]["symbols"] = ["3000"]
    meta["symbol"] = "3000"


@pytest.mark.parametrize("tamper,active", [
    (lambda m: m["normalized_row"].pop("symbol"), "2000"),
    (lambda m: m["normalized_row"].update(symbol="ssf-empty:0000000000000000"), "2000"),
    (lambda m: m["normalized_row"].update(symbol_canonical="2000"), "2000"),
    (_other_group, "3000"),
])
def test_r24_ssf_empty_set_must_keep_the_key_of_its_scope(tamper, active):
    call = ssf_call(1, 5000)
    payload = call["fetch"]["request"]["payload"]
    payload["SingleStockFuturesMargining"] = [{"Contract": "ABF", "UnderlyingSecurityCode": "9999", "Date": DELAYED}]
    payload["stockLists"]["AB"] = {"unit": 2000, "underlying_code": "9999"}
    payload["DailyMarketReportFut"] = [{**payload["DailyMarketReportFut"][0], "Contract": "ABF"}]
    record, = execute_provider_owned_adapter(**call)
    meta = json.loads(json.dumps(dict(record.metadata)))
    receipt = {"ingest_run_id": "r", "status": "completed", "normalized_count": 1}

    def error(symbols):
        return chip_ssf_scope_error(meta, [symbols], receipt, {"source_ingest_run_id": "r"}, meta["date"],
                                    record.source_id)

    assert error("2000") is None
    tamper(meta)
    assert "tombstone key" in error(active)


def serve(monkeypatch, bodies, headers=None):
    """Answer the official adapter's own HTTP requests; ``bodies`` maps a URL suffix to response bytes."""

    class Response(io.BytesIO):
        status = 200

        def __init__(self, body):
            super().__init__(body)
            self.headers = dict(headers or {})

    def open_url(request, **kwargs):
        body, = [value for key, value in bodies.items() if request.full_url.endswith(key)]
        return Response(body)

    monkeypatch.setattr(taiwan_official, "open_external_url", open_url)


def recorded_ssf(monkeypatch, lines):
    """The recorded 2026-11-17 market CSV, cut after ``lines`` lines, joined for 2330's CDF and QFF."""
    pin_clock(monkeypatch, "2026-11-18T08:25:00+08:00")
    fixture = Path(__file__).parent / "fixtures/taifex_tx_daily/DailyMarketReportFut_csv_recorded.csv"
    listed = [
        {"Contract": code, "UnderlyingStock": "台灣積體電路製造股份有限公司", "StockCode": "2330",
         "StockName": "台積電", "Type": "上市普通股標的證券"}
        for code in ("CDF", "QFF")
    ]
    serve(monkeypatch, {
        "/DailyMarketReportFut": b"".join(fixture.read_bytes().splitlines(keepends=True)[:lines]),
        "/SingleStockFuturesMargining": json.dumps([
            {"Contract": code, "UnderlyingSecurityCode": "2330", "ContractName": name, "Date": "20261117"}
            for code, name in (("CDF", "台積電期貨"), ("QFF", "小型台積電期貨"))
        ]).encode(),
        "/SingleStockFuturesETFMargining": b"[]",
        "/FinalSettlementPriceSSF": b"[]",
        "/SSFLists": json.dumps(listed).encode(),
    })
    call = ssf_call(1, 5000)
    del call["fetch"]["request"]["payload"]
    call["job_parameters"]["contracts"] = ["2330"]
    return call


def test_ssf_recorded_market_file_is_accepted(monkeypatch):
    assert len(execute_provider_owned_adapter(**recorded_ssf(monkeypatch, None))) == 10


@pytest.mark.parametrize("lines", [1935, 1942])
def test_ssf_refuses_market_file_cut_inside_a_contract(monkeypatch, lines):
    with pytest.raises(SourceEvidenceError, match="cut off: CDF"):
        execute_provider_owned_adapter(**recorded_ssf(monkeypatch, lines))


@pytest.mark.parametrize("by_month, kept", [(False, 104), (True, 100)])
def test_ssf_refuses_cut_month_lists(by_month, kept):
    call = ssf_call(21, 5000)
    payload = call["fetch"]["request"]["payload"]
    rows = payload["DailyMarketReportFut"]
    if by_month:
        rows = sorted(rows, key=lambda row: row["ContractMonth(Week)"])
    payload["DailyMarketReportFut"] = rows[:kept]
    with pytest.raises(SourceEvidenceError, match="cut off"):
        execute_provider_owned_adapter(**call)


def test_ssf_keeps_a_shorter_month_list_the_response_moved_past():
    call = ssf_call(3, 5000)
    del call["fetch"]["request"]["payload"]["DailyMarketReportFut"][4]
    assert len(execute_provider_owned_adapter(**call)) == 14


def margin_fetch(monkeypatch, instant, last_modified):
    pin_clock(monkeypatch, instant)
    body = [{
        "Code": str(2000 + i), "MarginPurchaseBalancePreviousDay": str(90 + i), "MarginPurchaseBalance": str(100 + i),
        "ShortSaleBalancePreviousDay": str(50 + i), "ShortSaleBalance": str(50 + i),
    } for i in range(21)]
    serve(monkeypatch, {"/MI_MARGN": json.dumps(body).encode()},
          {"Last-Modified": last_modified} if last_modified else None)
    provider = chip_profile_provider("tw-official-twse-margin-balances")
    call = scheduled(provider, "tw_margin_short_balance", None, venues=["TWSE"])
    del call["fetch"]["request"]["payload"]
    return call


@pytest.mark.parametrize("last_modified, reason", [
    ("Wed, 23 Dec 2026 21:23:16 GMT", "before the 2026-12-24 session close"),
    (None, "no valid Last-Modified"),
    ("not a date", "no valid Last-Modified"),
])
def test_margin_first_load_needs_a_response_built_after_the_close(monkeypatch, last_modified, reason):
    with pytest.raises(SourceEvidenceError, match=reason):
        execute_provider_owned_adapter(**margin_fetch(monkeypatch, "2026-12-25T08:25:00+08:00", last_modified))


def test_margin_first_load_with_evidence_is_stored(monkeypatch, tmp_path):
    call = margin_fetch(monkeypatch, "2026-12-25T08:25:00+08:00", "Thu, 24 Dec 2026 21:23:16 GMT")
    records = write_and_check(tmp_path, call, TARGET, 21)
    assert records[0].metadata["normalized_row"]["session_chain"]["first_load_accepted"] is True
