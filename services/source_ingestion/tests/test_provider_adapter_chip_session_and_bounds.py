"""Offline schedule -> provider dispatch -> isolated market storage regressions."""

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from services.source_ingestion.active_universe import build_active_universe_job_fanout
from services.source_ingestion.api_models import ActiveUniverseScheduleRequest
from services.source_ingestion.connectors import SourceEvidenceError, taiwan_official
from services.source_ingestion.connectors.taiwan_official import TaifexDerivativesChipAdapter
from services.source_ingestion.daily_bars_store import keyed_dataset_store
from services.source_ingestion.market_data_storage import MarketDataStorageWriter, _iter_normalized_rows
from services.source_ingestion.persona_source_reconciler import chip_profile_provider
from services.source_ingestion.provider_adapters import execute_provider_owned_adapter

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
