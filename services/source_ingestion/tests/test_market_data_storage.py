"""Dual write of tw_price_daily into daily_bars by MarketDataStorageWriter."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

pytest.importorskip("pyarrow")

from services.source_ingestion.connectors import SourceConnector, SourceRecord
from services.source_ingestion.daily_bars_reader import DailyBarsReader
from services.source_ingestion.market_data_storage import MarketDataStorageWriter


def _connector():
    return SourceConnector(connector_id="twse-daily", source_type="market", provider="t", license_scope="internal",
                           metadata={"market": "TW"})


def _result(records, run_id="run-1"):
    return SimpleNamespace(records=records, run=SimpleNamespace(ingest_run_id=run_id))


def _rec(symbol, date, close=10.0, dataset="tw_price_daily", with_date=True):
    meta = {"symbol": symbol, "close": close, "dataset": dataset}
    if with_date:
        meta["event_time"] = f"{date}T05:30:00Z"
    return SourceRecord(source_id=f"s-{symbol}-{date}", connector_id="twse-daily", source_type="market",
                        title="t", content_ref=f"r-{symbol}", metadata=meta)


def test_write_run_dual_writes_and_keeps_current_stores(tmp_path):
    writer = MarketDataStorageWriter(tmp_path)
    manifest = writer.write_run(
        result=_result([_rec("2330.TW", "2026-11-13", 900.0), _rec("2317.TW", "2026-11-13"),
                        _rec("2330.TW", "2026-11-13", dataset="tw_index_daily")]),
        connector=_connector()).to_dict()
    # current behaviour unchanged: raw + normalized partitions per dataset, refs unchanged in shape
    assert (tmp_path / "raw" / "twse-daily" / "tw_price_daily" / "date=2026-11-13" / "run-1.jsonl").is_file()
    assert (tmp_path / "normalized" / "tw_price_daily" / "date=2026-11-13" / "run-1.jsonl").is_file()
    assert set(manifest) == {"schema_version", "ingest_run_id", "created_at", "raw_refs", "normalized_refs",
                             "feature_refs", "summary", "keyed_receipts"}  # the last one: tw_index_daily is keyed
    assert [(r["dataset"], r["status"]) for r in manifest["keyed_receipts"]] == [("tw_index_daily", "written")]
    # and the daily bars store also holds exactly the two daily rows (other dataset not included)
    got = DailyBarsReader(tmp_path).read_range(["2330.TW", "2317.TW"], "2026-11-13", "2026-11-13")
    assert [len(v) for v in got.values()] == [1, 1] and got["2330.TW"][0]["close"] == 900.0
    # a re-run with another run id and the same content writes nothing new to daily_bars
    writer.write_run(result=_result([_rec("2330.TW", "2026-11-13", 900.0), _rec("2317.TW", "2026-11-13")], "run-2"),
                     connector=_connector())
    assert writer.daily_bars_store.counters["days_unchanged"] == 1


def test_record_without_date_is_not_filed_in_daily_bars(tmp_path):
    writer = MarketDataStorageWriter(tmp_path)
    writer.write_run(result=_result([_rec("2330.TW", "x", with_date=False)]), connector=_connector())
    assert writer.daily_bars_store.counters["rejected_no_trade_date"] == 1
    assert DailyBarsReader(tmp_path).trade_dates() == []


def test_dual_write_failure_never_breaks_the_current_write(tmp_path):
    writer = MarketDataStorageWriter(tmp_path)

    def boom(*a, **k):
        raise RuntimeError("disk full")

    writer.daily_bars_store.write_records = boom  # type: ignore[assignment]
    writer.write_run(result=_result([_rec("2330.TW", "2026-11-13")]), connector=_connector())
    assert (tmp_path / "normalized" / "tw_price_daily" / "date=2026-11-13" / "run-1.jsonl").is_file()
    health = writer.daily_bars_store.health()
    assert health["counters"]["dual_write_errors"] == 1 and "disk full" in health["last_error"]


def test_health_payload_carries_daily_bars_alarm_fields(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from services.source_ingestion.routers.observability import create_observability_router

    writer = MarketDataStorageWriter(tmp_path)
    writer.write_run(result=_result([_rec("2330.TW", "2026-11-13")]), connector=_connector())
    runtime = SimpleNamespace(
        market_data_storage_writer=writer,
        source_health_store=SimpleNamespace(list=lambda source_kind=None: []),
    )
    app = FastAPI()
    app.include_router(create_observability_router(runtime))
    body = TestClient(app).get("/api/source-ingest/health").json()
    daily = body["daily_bars"]
    assert daily["alarms"] == [] and daily["counters"]["rows_written"] == 1
    assert {"daily_bars_total_bytes", "daily_bars_max_day_bytes", "lineage_max_day_bytes"} <= set(daily["budget"])


# --- SOURCE-MARKET-STORE-BACKFILL-AND-CLEANUP-20261118-R2 -------------------------------------------------

def _files(root):
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*.jsonl*"))


def test_run_files_setting_off_creates_no_tw_price_daily_run_file_and_other_datasets_are_untouched(tmp_path, monkeypatch):
    monkeypatch.setenv("PANTHEON_TW_PRICE_DAILY_RUN_FILES", "off")
    writer = MarketDataStorageWriter(tmp_path)
    manifest = writer.write_run(
        result=_result([_rec("2330.TW", "2026-11-13", 900.0), _rec("2330.TW", "2026-11-13", dataset="tw_index_daily")]),
        connector=_connector()).to_dict()
    names = _files(tmp_path)
    assert not any("tw_price_daily" in n for n in names)  # no raw, no normalized run file for the daily price batch
    assert any("tw_index_daily" in n for n in names) and len([n for n in names if "tw_index_daily" in n and not n.startswith("keyed/")]) == 2  # run files unchanged; keyed copy is separate
    assert {r["dataset"] for r in manifest["raw_refs"] + manifest["normalized_refs"]} == {"tw_index_daily"}
    got = DailyBarsReader(tmp_path).read_range(["2330.TW"], "2026-11-13", "2026-11-13")
    assert got["2330.TW"][0]["close"] == 900.0  # daily bars still written


@pytest.mark.parametrize("value", [None, "on", "1"])
def test_run_files_setting_default_and_on_write_both_as_today(tmp_path, monkeypatch, value):
    if value is None:
        monkeypatch.delenv("PANTHEON_TW_PRICE_DAILY_RUN_FILES", raising=False)
    else:
        monkeypatch.setenv("PANTHEON_TW_PRICE_DAILY_RUN_FILES", value)
    MarketDataStorageWriter(tmp_path).write_run(result=_result([_rec("2330.TW", "2026-11-13")]), connector=_connector())
    names = _files(tmp_path)
    assert any(n.startswith("raw/") and "tw_price_daily" in n for n in names)
    assert any(n.startswith("normalized/tw_price_daily") for n in names)


def test_settings_fail_closed_on_unknown_value(tmp_path, monkeypatch):
    from services.source_ingestion.market_data_storage import daily_price_reader_mode, tw_price_daily_run_files_enabled

    with pytest.raises(ValueError):
        tw_price_daily_run_files_enabled({"PANTHEON_TW_PRICE_DAILY_RUN_FILES": "maybe"})
    with pytest.raises(ValueError):
        daily_price_reader_mode({"PANTHEON_DAILY_PRICE_READER": "maybe"})
    assert daily_price_reader_mode({}) == "run_files"


def test_measure_stored_history_depth_reads_daily_bars_when_switched(tmp_path, monkeypatch):
    from services.source_ingestion.market_data_storage import measure_stored_history_depth

    writer = MarketDataStorageWriter(tmp_path)
    for i, day in enumerate(["2026-11-11", "2026-11-12", "2026-11-13"]):
        writer.write_run(result=_result([_rec("2330.TW", day), _rec("2317.TW", day) if i else _rec("2330.TW", day)], f"r{i}"),
                         connector=_connector())
    monkeypatch.delenv("PANTHEON_DAILY_PRICE_READER", raising=False)
    old = measure_stored_history_depth(tmp_path)["datasets"]["tw_price_daily"]
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    new = measure_stored_history_depth(tmp_path)["datasets"]["tw_price_daily"]
    assert new["per_entity"] == old["per_entity"]
    for key in ("entity_count", "distinct_event_dates", "first_event_date", "last_event_date", "span_days"):
        assert new[key] == old[key]
    # with the run files switched off the old read sees nothing, daily bars still do
    import shutil

    shutil.rmtree(tmp_path / "normalized")
    assert measure_stored_history_depth(tmp_path)["datasets"]["tw_price_daily"]["entity_count"] == 2


def test_switched_depth_lists_symbols_through_the_reader_not_the_store(tmp_path, monkeypatch):
    from services.source_ingestion import daily_bars_store as dbs
    from services.source_ingestion.market_data_storage import measure_stored_history_depth

    writer = MarketDataStorageWriter(tmp_path)
    for i, day in enumerate(["2026-11-11", "2026-11-12"]):
        writer.write_run(result=_result([_rec("2330.TW", day), _rec("2317.TW", day)], f"r{i}"), connector=_connector())
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    monkeypatch.setattr(dbs.DailyBarsStore, "symbol_stats",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("DailyBarsStore.symbol_stats used")))
    depth = measure_stored_history_depth(tmp_path)
    assert depth["datasets"]["tw_price_daily"]["entity_count"] == 2 and depth["daily_bar_symbol_count"] == 2


def test_nothing_is_switched_or_deleted_by_default_and_dual_write_stays_on(tmp_path, monkeypatch):
    """Acceptance 8: every setting default keeps today's behaviour."""
    from services.source_ingestion.market_data_storage import (
        daily_price_reader_mode, feature_files_enabled, keyed_dataset_reader_mode, keyed_datasets_write_mode,
        tw_price_daily_run_files_enabled,
    )

    for name in ("PANTHEON_DAILY_PRICE_READER", "PANTHEON_KEYED_DATASET_READER", "PANTHEON_KEYED_DATASETS_WRITE",
                 "PANTHEON_TW_PRICE_DAILY_RUN_FILES", "PANTHEON_FEATURE_FILES"):
        monkeypatch.delenv(name, raising=False)
    assert daily_price_reader_mode() == "run_files" and keyed_dataset_reader_mode() == "run_files"
    assert tw_price_daily_run_files_enabled() is True and keyed_datasets_write_mode() == "dual"
    assert feature_files_enabled() is True
    writer = MarketDataStorageWriter(tmp_path)  # a default writer: run files AND daily bars (dual write)
    writer.write_run(result=_result([_rec("2330.TW", "2026-11-12")]), connector=_connector())
    assert list((tmp_path / "normalized" / "tw_price_daily").glob("date=*/*.jsonl"))
    assert DailyBarsReader(tmp_path).trade_dates() == ["2026-11-12"]
    # and the cleanup tool deletes nothing without --execute and the report digest, whatever is eligible
    from scripts import cleanup_market_run_files as cl

    before = sorted(p for p in tmp_path.rglob("*") if p.is_file())
    assert cl.main(["--root", str(tmp_path), "--today", "2027-06-01"]) == 0
    assert cl.main(["--root", str(tmp_path), "--today", "2027-06-01", "--execute"]) == 2
    assert sorted(p for p in tmp_path.rglob("*") if p.is_file()) == before


# --- SOURCE-SURVIVORSHIP-AUX-DATASETS-KEYED-20261204 ------------------------------------------------------

def test_survivorship_aux_datasets_write_keyed_only_without_changing_other_datasets_or_defaults(tmp_path, monkeypatch):
    """AC1 & AC3: the three auxiliary survivorship datasets write keyed-only with per-date summaries
    and zero new raw/normalized run files, skip identical reruns, never delete existing run files,
    and leave global defaults and every other dataset's write/read mode untouched."""
    from services.source_ingestion.daily_bars_store import KEYED_DATASETS, KeyedDatasetStore, valid_keyed_survivorship_summary
    from services.source_ingestion.market_data_storage import keyed_dataset_reader_mode, keyed_datasets_write_mode

    for name in ("PANTHEON_KEYED_DATASETS_WRITE", "PANTHEON_KEYED_DATASET_READER"):
        monkeypatch.delenv(name, raising=False)
    assert keyed_datasets_write_mode() == "dual" and keyed_dataset_reader_mode() == "run_files"

    # Pre-existing legacy run file must NOT be deleted by new intakes.
    legacy = tmp_path / "normalized" / "tw_trading_suspension" / "date=2025-01-02" / "legacy-run.jsonl"
    legacy.parent.mkdir(parents=True)
    legacy.write_text('{"legacy": true}\n', encoding="utf-8")

    sha = "c" * 64
    ep = "https://www.twse.com.tw/rwd/zh/afterTrading/TWTAWU?startDate=20260101&endDate=20261113&response=json"
    hol_ep = "https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule?date=20260101&response=json"
    recs = [
        SourceRecord(
            source_id="s-susp", connector_id="collector-tw-trading-suspension", source_type="market", title="t", content_ref="r",
            metadata={"dataset": "tw_trading_suspension", "trade_date": "2026-11-10", "normalized_row": {
                "dataset": "tw_trading_suspension", "venue": "TWSE", "symbol": "2314",
                "trade_date": "2026-11-10", "date": "2026-11-10", "suspended_date": "2026-11-10",
                "resumed_date": "2026-11-11", "api_endpoint": ep,
            }},
        ),
        SourceRecord(
            source_id="s-hol", connector_id="collector-tw-trading-holidays", source_type="market", title="t", content_ref="r",
            metadata={"dataset": "tw_trading_holidays", "trade_date": "2026-09-25", "normalized_row": {
                "dataset": "tw_trading_holidays", "venue": "TWSE", "trade_date": "2026-09-25", "date": "2026-09-25",
                "holiday_name": "中秋節", "is_closed": True, "closed": True, "api_endpoint": hol_ep,
            }},
        ),
        SourceRecord(
            source_id="s-stat", connector_id="collector-tw-twse-price-history", source_type="market", title="t", content_ref="r",
            metadata={
                "dataset": "tw_market_status_capture", "trade_date": "2026-11-10",
                "available_time": "2026-11-15T09:00:00Z", "content_hash": f"sha256:{sha}",
                "collector": {"source_id": "collector-tw-twse-price-history", "bundle_sha256": "d" * 64, "bundle_status": "complete"},
                "normalized_row": {
                    "schema_version": "tw_market_status_capture.v1", "dataset": "tw_market_status_capture",
                    "trade_date": "2026-11-10", "date": "2026-11-10", "venue": "TWSE", "exchange": "TWSE",
                    "upstream_endpoint": "MI_INDEX", "response_sha256": sha,
                    "status_known": True, "no_data": False, "row_count": 5, "non_traded": ["2314"],
                },
            },
        ),
        # Another keyed dataset keeps dual write (both run files and keyed).
        _rec("2330.TW", "2026-11-13", dataset="tw_index_daily"),
    ]
    writer = MarketDataStorageWriter(tmp_path)
    manifest = writer.write_run(result=_result(recs, "run-1"), connector=_connector()).to_dict()

    # Zero new run files under raw/ or normalized/ for the three aux datasets; legacy file untouched.
    assert legacy.is_file() and legacy.read_text(encoding="utf-8") == '{"legacy": true}\n'
    assert not list((tmp_path / "normalized" / "tw_trading_holidays").rglob("*"))
    assert not list((tmp_path / "normalized" / "tw_market_status_capture").rglob("*"))
    assert [p.name for p in (tmp_path / "normalized" / "tw_trading_suspension").rglob("*.jsonl*")] == ["legacy-run.jsonl"]
    assert not list((tmp_path / "raw" / "twse-daily" / "tw_trading_suspension").rglob("*"))
    assert not list((tmp_path / "raw" / "twse-daily" / "tw_trading_holidays").rglob("*"))
    assert not list((tmp_path / "raw" / "twse-daily" / "tw_market_status_capture").rglob("*"))

    # Other dataset (tw_index_daily) still dual-writes raw + normalized + keyed as before.
    assert (tmp_path / "normalized" / "tw_index_daily" / "date=2026-11-13" / "run-1.jsonl").is_file()
    assert (tmp_path / "raw" / "twse-daily" / "tw_index_daily" / "date=2026-11-13" / "run-1.jsonl").is_file()
    assert list((tmp_path / "keyed" / "tw_index_daily" / "_manifest").glob("date=*.json"))

    # All three aux datasets have keyed partitions + valid per-date survivorship summaries.
    for ds, part in (("tw_trading_suspension", "2026-11-10"), ("tw_trading_suspension", "2026-11-13"),
                     ("tw_trading_holidays", "2026-09-25"), ("tw_market_status_capture", "2026-11-10")):
        st = KeyedDatasetStore(tmp_path, KEYED_DATASETS[ds])
        assert valid_keyed_survivorship_summary(st.read_manifest(part), base_dir=st.base) is not None
    assert manifest["summary"]["normalized_row_count"] == 4

    # Identical re-delivery of aux records writes zero new files and zero new bytes.
    aux_before = {p: (p.stat().st_size, p.stat().st_mtime_ns)
                  for ds in ("tw_trading_suspension", "tw_trading_holidays", "tw_market_status_capture")
                  for p in (tmp_path / "keyed" / ds).rglob("*") if p.is_file() and p.name != ".lock"}
    writer.write_run(result=_result(recs[:3], "run-2"), connector=_connector())
    aux_after = {p: (p.stat().st_size, p.stat().st_mtime_ns)
                 for ds in ("tw_trading_suspension", "tw_trading_holidays", "tw_market_status_capture")
                 for p in (tmp_path / "keyed" / ds).rglob("*") if p.is_file() and p.name != ".lock"}
    assert aux_after == aux_before


def test_runtime_collector_market_source_record_readback_supports_keyed_gzip(tmp_path):
    from pathlib import Path
    from services.knowledge.evidence import InMemoryEvidenceRepository
    from services.source_ingestion.runtime import SourceIngestionRuntime

    ep = "https://www.twse.com.tw/rwd/zh/company/suspendListingCsvAndHtml?selectDate=20240101&endDate=20261113&response=json"
    rec = SourceRecord(
        source_id="collector:collector-tw-trading-suspension:2314:2026-11-10",
        connector_id="collector-tw-trading-suspension",
        source_type="market",
        title="2314",
        content_ref="r",
        metadata={
            "tenant_id": "tenant-test",
            "dataset": "tw_trading_suspension",
            "trade_date": "2026-11-10",
            "collector": {"source_id": "collector-tw-trading-suspension"},
            "normalized_row": {
                "dataset": "tw_trading_suspension", "venue": "TWSE", "symbol": "2314",
                "trade_date": "2026-11-10", "date": "2026-11-10", "suspended_date": "2026-11-10",
                "resumed_date": "2026-11-11", "api_endpoint": ep,
            },
        },
    )
    writer = MarketDataStorageWriter(tmp_path)
    connector = _connector()
    stored1 = writer.write_run(result=_result([rec], "run-1"), connector=connector).to_dict()
    keyed_ref = [r for r in stored1["normalized_refs"] if r["date"] == "2026-11-10"][0]
    assert keyed_ref["uri"].endswith(".jsonl.gz") and keyed_ref["storage_mode"] == "keyed"

    summary = SourceRecord(
        source_id="collector-bundle:collector-tw-trading-suspension:2026-11-10",
        connector_id="collector-tw-trading-suspension",
        source_type="market",
        title="bundle",
        content_ref="r",
        metadata={
            "tenant_id": "tenant-test",
            "collector_market_bundle": {"row_count": 1},
            "collector": {"source_id": "collector-tw-trading-suspension"},
            "normalized_partition_refs": [
                {"date": "2026-11-10", "uri": str(Path(keyed_ref["uri"]).parent), "storage_mode": "keyed"}
            ],
        },
    )
    repo = SimpleNamespace(list_source_records=lambda tenant_id=None: [summary])
    fake_receipt = SimpleNamespace(
        status="completed",
        ingest_run_id="run-1",
        storage_refs={"normalized_refs": [keyed_ref]},
    )
    fake_runtime = SimpleNamespace(
        evidence_repository=repo,
        store=SimpleNamespace(read_freshness_snapshot=lambda: {"receipts": [fake_receipt]}),
    )

    got1 = SourceIngestionRuntime.collector_market_record_from_partition(
        fake_runtime, rec.source_id, tenant_id="tenant-test"
    )
    assert got1 is not None and got1.source_id == rec.source_id
    assert got1.metadata["normalized_row"]["resumed_date"] == "2026-11-11"

    # Supersede part-g1.jsonl.gz with part-g2.jsonl.gz; old receipt URI still resolves via active keyed part.
    rec2 = SourceRecord(
        source_id=rec.source_id,
        connector_id=rec.connector_id,
        source_type="market",
        title="2314",
        content_ref="r",
        metadata={
            **rec.metadata,
            "normalized_row": {**rec.metadata["normalized_row"], "resumed_date": "2026-11-12"},
        },
    )
    writer.write_run(result=_result([rec2], "run-2"), connector=connector)
    assert not Path(keyed_ref["uri"]).exists()
    got2 = SourceIngestionRuntime.collector_market_record_from_partition(
        fake_runtime, rec.source_id, tenant_id="tenant-test"
    )
    assert got2 is not None and got2.metadata["normalized_row"]["resumed_date"] == "2026-11-12"

    # An uncommitted higher-generation part left behind by an interrupted write must NOT be read;
    # resolution follows KeyedDatasetStore.read_manifest(day) strictly.
    import gzip
    import json
    part_dir = Path(keyed_ref["uri"]).parent
    uncommitted_part = part_dir / "part-g3.jsonl.gz"
    uncommitted_row = {
        "source_id": rec.source_id,
        "connector_id": rec.connector_id,
        "dataset": "tw_trading_suspension",
        "metadata": {
            **rec.metadata,
            "normalized_row": {**rec.metadata["normalized_row"], "resumed_date": "2099-12-31"},
        },
    }
    with gzip.open(uncommitted_part, "wt", encoding="utf-8") as handle:
        handle.write(json.dumps(uncommitted_row) + "\n")
    got3 = SourceIngestionRuntime.collector_market_record_from_partition(
        fake_runtime, rec.source_id, tenant_id="tenant-test"
    )
    assert got3 is not None and got3.metadata["normalized_row"]["resumed_date"] == "2026-11-12"

    # Missing keyed manifest must fail closed (raises, mapped to HTTP 503 by the router).
    manifest_path = tmp_path / "keyed" / "tw_trading_suspension" / "_manifest" / "date=2026-11-10.json"
    manifest_path.unlink()
    with pytest.raises(FileNotFoundError):
        SourceIngestionRuntime.collector_market_record_from_partition(
            fake_runtime, rec.source_id, tenant_id="tenant-test"
        )


# --- DEV-FIX-5CD5B2E1A96F27F6: history depth reads the source each dataset's reader takes ------------------

from services.source_ingestion.daily_bars_store import KEYED_DATASETS as _KEYED, KeyedDatasetStore as _KeyedStore

_DEPTH_DAYS = ("2026-11-10", "2026-11-13")  # apart, so first, last and count identify the set
_MARKET_ROW_DATASETS = {"tw_market_breadth_daily", "tw_institutional_flow", "tw_margin_short_balance"}


def _keyed_row(dataset, day):
    """A stored row of ``dataset`` on ``day``; the market wide datasets get one that names no symbol or series."""
    decl = _KEYED[dataset]
    nrow = {"dataset": dataset, "date": day, "market": "TW", "venue": "TWSE"}
    if dataset == "tw_market_breadth_daily":
        nrow.update({f"{g}_{k}": 1 for g in ("market", "stocks")
                     for k in ("advancers", "decliners", "limit_up", "limit_down", "unchanged")},
                    available_time=f"{day}T10:00:00Z", ingest_time=f"{day}T10:00:00Z")
    else:
        for name, aliases in zip(decl.key_fields, decl.key_aliases):
            if name != decl.partition_field and not (name == "symbol" and dataset in _MARKET_ROW_DATASETS):
                nrow.setdefault(aliases[0], {"side": "buy", "rank": "1"}.get(name, "X1"))
    return {"source_id": f"{dataset}:{day}", "connector_id": "c", "dataset": dataset,
            "metadata": {"dataset": dataset, "normalized_row": nrow}}


def _run_file(root, dataset, day, rows):
    path = root / "normalized" / dataset / f"date={day}" / "run.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def _reader_dates(root, dataset):
    """Dates the dataset's actual reader sees."""
    if dataset == "tw_market_breadth_daily":
        from services.research.regime.features import load_governed_observations

        observations, _ = load_governed_observations(root, datasets=(dataset,))
        return {str(o["event_time"])[:10] for o in observations}
    if dataset == "tw_broker_top":
        from importlib import import_module

        read = import_module("services.data-plane.taiwan_reference").read_tw_broker_top_rows
        return {r["date"] for r in read(root)}
    from services.source_ingestion.candidate_pool_market_feed import _partitions
    from services.source_ingestion.market_data_storage import _iter_normalized_rows

    return {r["metadata"]["normalized_row"]["date"] for p in _partitions(root, dataset) for r in _iter_normalized_rows(p)
            if r["metadata"]["normalized_row"].get("record_kind") != "fetch_coverage"}


def _tree(root):
    return {p.relative_to(root).as_posix(): (p.stat().st_size, p.stat().st_mtime_ns) for p in root.rglob("*")}


@pytest.mark.parametrize("dataset", sorted(_KEYED))
def test_history_depth_reads_every_keyed_dataset_as_its_reader_does_and_writes_nothing(tmp_path, monkeypatch, dataset):
    from services.source_ingestion import daily_bars_store as dbs
    from services.source_ingestion.market_data_storage import measure_stored_history_depth

    monkeypatch.setenv("PANTHEON_KEYED_DATASET_READER", "keyed")
    monkeypatch.delenv("PANTHEON_DAILY_PRICE_READER", raising=False)
    _KeyedStore(tmp_path, _KEYED[dataset]).write_records([_keyed_row(dataset, d) for d in _DEPTH_DAYS])
    _run_file(tmp_path, dataset, "2026-11-13", [_keyed_row(dataset, "2026-11-13")])  # the run files hold one day
    part = tmp_path / "keyed" / dataset / "date=2026-11-20"  # a part no manifest commits
    part.mkdir()
    (part / "part-g1.jsonl.gz").write_bytes(b"not committed")
    repairs = []
    before = _tree(tmp_path)
    monkeypatch.setattr(dbs, "_repair_keyed_broker_top_if_needed", lambda root: repairs.append(root))
    entry = measure_stored_history_depth(tmp_path)["datasets"][dataset]
    assert _tree(tmp_path) == before and not repairs
    assert (entry["distinct_event_dates"], entry["first_event_date"], entry["last_event_date"]) == (2, *_DEPTH_DAYS)
    assert entry["entity_count"] == 1 and entry["rows_without_entity_or_event_time"] == 0
    (part / "part-g1.jsonl.gz").unlink()  # the generic readers glob parts; the depth above ignored it
    if dataset != "tw_market_breadth_daily":  # its reader needs numpy; compared in its own test below
        assert _reader_dates(tmp_path, dataset) == set(_DEPTH_DAYS)


@pytest.mark.parametrize("dataset", sorted(_KEYED))
def test_history_depth_with_the_default_reader_setting_follows_the_reader(tmp_path, monkeypatch, dataset):
    """Keyed for breadth, broker top and the survivorship aux datasets; run files for the others."""
    from services.source_ingestion.market_data_storage import measure_stored_history_depth

    for name in ("PANTHEON_KEYED_DATASET_READER", "PANTHEON_DAILY_PRICE_READER"):
        monkeypatch.delenv(name, raising=False)
    _KeyedStore(tmp_path, _KEYED[dataset]).write_records([_keyed_row(dataset, d) for d in _DEPTH_DAYS])
    row = _keyed_row(dataset, "2026-11-13")
    row["metadata"]["normalized_row"].setdefault("symbol", "X1")
    _run_file(tmp_path, dataset, "2026-11-13", [row])
    entry = measure_stored_history_depth(tmp_path)["datasets"][dataset]
    expected = len(_DEPTH_DAYS) if dataset == "tw_market_breadth_daily" else len(_reader_dates(tmp_path, dataset))
    assert entry["distinct_event_dates"] == expected


def _backfilled_breadth(root):
    """Two keyed days, the first published twice, and one run file row."""
    dataset = "tw_market_breadth_daily"
    store = _KeyedStore(root, _KEYED[dataset])
    store.write_records([_keyed_row(dataset, d) for d in _DEPTH_DAYS])
    revised = _keyed_row(dataset, _DEPTH_DAYS[0])  # a later publication of a stored date
    revised["metadata"]["normalized_row"].update(market_advancers=2, available_time=f"{_DEPTH_DAYS[0]}T11:00:00Z")
    store.write_records([revised])
    _run_file(root, dataset, "2026-11-13", [_keyed_row(dataset, "2026-11-13")])
    return dataset


def test_history_depth_counts_backfilled_breadth_once_per_date(tmp_path, monkeypatch):
    """The reported gap: the old measure reported 0 days."""
    from services.source_ingestion.market_data_storage import measure_stored_history_depth

    monkeypatch.delenv("PANTHEON_KEYED_DATASET_READER", raising=False)
    dataset = _backfilled_breadth(tmp_path)
    entry = measure_stored_history_depth(tmp_path)["datasets"][dataset]
    assert (entry["row_count"], entry["distinct_event_dates"]) == (2, 2)
    assert (entry["first_event_date"], entry["last_event_date"]) == _DEPTH_DAYS


def test_history_depth_breadth_dates_are_those_load_governed_observations_reads(tmp_path, monkeypatch):
    pytest.importorskip("numpy")  # the regime reader's dependency; source ingestion does not install it
    pytest.importorskip("pandas")
    monkeypatch.delenv("PANTHEON_KEYED_DATASET_READER", raising=False)
    assert _reader_dates(tmp_path, _backfilled_breadth(tmp_path)) == set(_DEPTH_DAYS)


def test_history_depth_ignores_the_date_of_a_suspension_fetch_coverage_row(tmp_path):
    from services.source_ingestion.daily_bars_store import _suspension_coverage_record
    from services.source_ingestion.market_data_storage import measure_stored_history_depth

    dataset = "tw_trading_suspension"
    coverage = _suspension_coverage_record("TWSE", "2026-01-01", "2026-12-31", "https://example.invalid/x")
    _KeyedStore(tmp_path, _KEYED[dataset]).write_records([_keyed_row(dataset, _DEPTH_DAYS[0]), coverage])
    entry = measure_stored_history_depth(tmp_path)["datasets"][dataset]
    assert (entry["distinct_event_dates"], entry["last_event_date"]) == (1, _DEPTH_DAYS[0])
