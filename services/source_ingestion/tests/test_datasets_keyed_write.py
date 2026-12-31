"""SOURCE-DATASETS-KEYED-WRITE-20261119: every 6A dataset is written once per key through the keyed writer."""
from __future__ import annotations

import gzip
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from services.source_ingestion.connectors import SourceConnector, SourceRecord
from services.source_ingestion.daily_bars_store import (
    KEYED_DATASETS,
    DailyBudgetError,
    KeyedDatasetStore,
    keyed_dataset_dir,
)
from services.source_ingestion.market_data_storage import (
    MarketDataStorageWriter,
    _compact_keyed_record,
    feature_files_enabled,
    keyed_dataset_reader_mode,
    keyed_datasets_write_mode,
    normalized_dataset_base,
)

DAY = "2026-11-13"


def _connector(**meta):
    return SourceConnector(connector_id="c1", source_type="market", provider="t", license_scope="internal", metadata=meta)


def _result(records, run_id="run-1"):
    return SimpleNamespace(records=records, run=SimpleNamespace(ingest_run_id=run_id))


# one sample normalized row per dataset: (row builder taking i and a value)
def _sample(dataset: str, i: int, value: float = 1.0) -> dict:
    base = {"dataset": dataset, "date": DAY, "event_time": f"{DAY}T00:00:00Z", "value": value,
            "available_time": "2026-11-13T10:00:00Z", "ingest_time": f"t{i}"}
    extra = {
        "tw_index_daily": {"index_code": f"IDX{i:02d}"}, "tw_index_ohlc_daily": {"index_code": f"IDX{i:02d}"},
        "tw_market_breadth_daily": {"market": f"M{i}"},
        "tw_institutional_flow": {"symbol": f"{1000 + i // 3}", "investor_class": ("foreign", "trust", "dealer")[i % 3]},
        "tw_margin_short_balance": {"symbol": f"{1000 + i}"},
        "tw_broker_top": {"symbol": f"{1000 + i // 30}", "side": ("buy", "sell")[i % 2], "rank": (i // 2) % 15 + 1},
        "tw_broker_branch_detail": {"symbol": f"{1000 + i // 45}", "broker_id": f"B{i // 3}", "branch_id": f"BR{i % 3}"},
        "taifex_ssf_contracts": {"contract_id": f"ssf:C{i}:202611"}, "taifex_tx_daily": {"contract_id": f"TX{i}"},
        "tw_macro_series": {"series_code": f"M{i:03d}", "date": "2026-10"},
        "tw_community_daily": {"symbol": f"{1000 + i // 2}", "platform": ("ptt", "dcard")[i % 2]},
        "collector_news": {"url": f"https://example.test/n/{i}"}, "collector_social_posts": {"url": f"https://example.test/p/{i}"},
        "tw_trading_suspension": {"venue": "TWSE", "symbol": f"{1000 + i}", "suspended_date": DAY},
        "tw_trading_holidays": {"venue": "TWSE", "holiday_name": f"H{i}", "is_closed": True, "closed": True},
        "tw_market_status_capture": {"venue": f"V{i}", "status_known": True, "no_data": False, "row_count": 10, "non_traded": []},
    }[dataset]
    return {**base, **extra}


def _rec(dataset: str, i: int, value: float = 1.0, run: str = "run-1") -> SourceRecord:
    row = _sample(dataset, i, value)
    return SourceRecord(source_id=f"s-{dataset}-{i}-{run}", connector_id="c1", source_type="market", title="t",
                        content_ref=f"ref-{run}-{i}",
                        metadata={"dataset": dataset, "normalized_dataset": dataset, "normalized_row": row,
                                  "event_time": row["event_time"], "available_time": row["available_time"]})


def _keyed_files(root: Path, dataset: str) -> list[str]:
    return sorted(p.relative_to(root).as_posix() for p in keyed_dataset_dir(root, dataset).rglob("part-*"))


def _keyed_rows(root: Path, dataset: str) -> list[dict]:
    store = KeyedDatasetStore(root, KEYED_DATASETS[dataset])
    return [r for part in store.partitions() for r in store.records(part)]


@pytest.mark.parametrize("dataset", sorted(KEYED_DATASETS))
def test_each_dataset_one_row_per_key_replace_and_unchanged_rerun_writes_nothing(tmp_path, dataset):
    decl = KEYED_DATASETS[dataset]
    assert decl.key_aliases and decl.day_budget_bytes and decl.partition_field in decl.key_fields
    writer = MarketDataStorageWriter(tmp_path)
    n = 6
    writer.write_run(result=_result([_rec(dataset, i) for i in range(n)], "run-1"), connector=_connector())
    files = _keyed_files(tmp_path, dataset)
    assert len(_keyed_rows(tmp_path, dataset)) == n and len(files) == 1
    mtimes = {f: (tmp_path / f).stat().st_mtime_ns for f in files}
    manifests = sorted((keyed_dataset_dir(tmp_path, dataset) / "_manifest").glob("date=*.json"))
    before = [m.read_bytes() for m in manifests]
    # a re-run (new run id, new volatile fields, same content) writes nothing
    writer.write_run(result=_result([_rec(dataset, i, run="run-2") for i in range(n)], "run-2"), connector=_connector())
    assert _keyed_files(tmp_path, dataset) == files
    assert {f: (tmp_path / f).stat().st_mtime_ns for f in files} == mtimes
    assert [m.read_bytes() for m in manifests] == before
    assert writer.keyed_counters["partitions_unchanged"] == 1
    # a changed value for one key replaces it; the row count stays n and nothing is appended after the old copy
    writer.write_run(result=_result([_rec(dataset, 2, value=9.0, run="run-3")], "run-3"), connector=_connector())
    rows = _keyed_rows(tmp_path, dataset)
    assert len(rows) == n
    assert sorted(r["metadata"]["normalized_row"]["value"] for r in rows) == [1.0] * (n - 1) + [9.0]
    assert len(_keyed_files(tmp_path, dataset)) == 1  # superseded generation removed
    assert writer.keyed_errors == {}


def test_record_without_a_key_part_is_rejected_and_counted_not_filed(tmp_path):
    rec = _rec("tw_margin_short_balance", 1)
    rec.metadata["normalized_row"].pop("symbol")
    rec.metadata["normalized_row"].pop("date"); rec.metadata["normalized_row"].pop("event_time")
    rec.metadata.pop("event_time")
    writer = MarketDataStorageWriter(tmp_path)
    writer.write_run(result=_result([rec]), connector=_connector())
    assert writer.keyed_counters["rejected_no_key"] == 1 and _keyed_rows(tmp_path, "tw_margin_short_balance") == []


def test_settings_default_and_unknown_values_fail_closed(monkeypatch):
    for name in ("PANTHEON_KEYED_DATASETS_WRITE", "PANTHEON_KEYED_DATASET_READER", "PANTHEON_FEATURE_FILES"):
        monkeypatch.delenv(name, raising=False)
    assert (keyed_datasets_write_mode(), keyed_dataset_reader_mode(), feature_files_enabled()) == ("dual", "run_files", True)
    for name, bad in (("PANTHEON_KEYED_DATASETS_WRITE", "both"), ("PANTHEON_KEYED_DATASET_READER", "x"), ("PANTHEON_FEATURE_FILES", "maybe")):
        monkeypatch.setenv(name, bad)
    with pytest.raises(ValueError):
        keyed_datasets_write_mode()
    with pytest.raises(ValueError):
        keyed_dataset_reader_mode()
    with pytest.raises(ValueError):
        feature_files_enabled()


def test_write_modes_run_files_dual_keyed_only(tmp_path, monkeypatch):
    ds = "tw_index_daily"
    for mode, run_files, keyed in (("run_files", True, False), ("dual", True, True), ("keyed_only", False, True)):
        root = tmp_path / mode
        monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", mode)
        MarketDataStorageWriter(root).write_run(result=_result([_rec(ds, 1)]), connector=_connector())
        assert (root / "normalized" / ds).is_dir() is run_files
        assert keyed_dataset_dir(root, ds).is_dir() is keyed


def test_features_written_by_default_and_old_write_stoppable(tmp_path, monkeypatch):
    conn = _connector(feature_targets=["returns"])
    monkeypatch.delenv("PANTHEON_FEATURE_FILES", raising=False)
    manifest = MarketDataStorageWriter(tmp_path / "on").write_run(result=_result([_rec("tw_index_daily", 1)]), connector=conn)
    assert (tmp_path / "on" / "features" / "returns").is_dir() and manifest.feature_refs
    monkeypatch.setenv("PANTHEON_FEATURE_FILES", "off")
    manifest = MarketDataStorageWriter(tmp_path / "off").write_run(result=_result([_rec("tw_index_daily", 1)]), connector=conn)
    assert not (tmp_path / "off" / "features").exists() and not manifest.feature_refs


def test_connector_storage_targets_name_no_features_path():
    from services.source_ingestion.active_universe import DEFAULT_SOURCE_UPDATE_RULES
    from services.source_ingestion.connector_definitions import get_connector_definition

    for rule in DEFAULT_SOURCE_UPDATE_RULES:
        assert not [t for t in (rule.metadata or {}).get("storage_targets", ()) if str(t).startswith("features/")]
    defn = get_connector_definition("tw-twse-tpex-official-market")
    assert defn is not None and not [t for t in defn.metadata["storage_targets"] if t.startswith("features/")]


# -- readers: same values before and after, both settings ---------------------------------------
def test_ssf_reader_returns_the_same_rows_from_run_files_and_from_keyed_store(tmp_path, monkeypatch):
    from services.execution.lean_runtime import instrument_candidates as ic
    from services.source_ingestion.connectors.taiwan_official import taifex_ssf_normalized_rows

    fx = Path(__file__).resolve().parents[2] / "execution" / "lean_runtime" / "fixtures" / "taifex_20261106"
    load = lambda n: json.loads((fx / f"{n}.json").read_text(encoding="utf-8"))  # noqa: E731
    payload = {k: load(k) for k in ("SingleStockFuturesMargining", "SingleStockFuturesETFMargining",
                                    "DailyMarketReportFut", "FinalSettlementPriceSSF")}
    payload["stockLists"] = (fx / "stockLists.html").read_text(encoding="utf-8")
    rows = [dict(r) for r in taifex_ssf_normalized_rows(payload)]
    recs = [SourceRecord(source_id=f"s{i}", connector_id="c1", source_type="market", title="t", content_ref="r",
                         metadata={"dataset": "taifex_ssf_contracts", "normalized_row": r}) for i, r in enumerate(rows)]
    MarketDataStorageWriter(tmp_path).write_run(result=_result(recs), connector=_connector())
    monkeypatch.setenv("PANTHEON_KEYED_DATASET_READER", "run_files")
    old = ic.read_normalized_ssf_rows(tmp_path)
    monkeypatch.setenv("PANTHEON_KEYED_DATASET_READER", "keyed")
    new = ic.read_normalized_ssf_rows(tmp_path)
    key = lambda r: (r["contract_id"], r["date"])  # noqa: E731
    assert old and sorted(new, key=key) == sorted(old, key=key)
    assert len(_keyed_rows(tmp_path, "taifex_ssf_contracts")) == len(rows) == 30


def test_regime_observations_equal_from_run_files_and_keyed_store(tmp_path, monkeypatch):
    pytest.importorskip("numpy")
    from services.research.regime.features import load_governed_observations

    rows = [{"dataset": "tw_index_daily", "index_code": "TAIEX", "date": f"2026-11-{d:02d}", "event_time": f"2026-11-{d:02d}T00:00:00Z",
             "close": 20000.0 + d, "available_time": f"2026-11-{d:02d}T10:00:00Z"} for d in range(2, 14)]
    recs = [SourceRecord(source_id=f"i{d}", connector_id="c1", source_type="market", title="t", content_ref="r",
                         metadata={"dataset": "tw_index_daily", "normalized_row": r, "event_time": r["event_time"]})
            for d, r in enumerate(rows)]
    MarketDataStorageWriter(tmp_path).write_run(result=_result(recs), connector=_connector())
    monkeypatch.setenv("PANTHEON_KEYED_DATASET_READER", "run_files")
    old, old_notes = load_governed_observations(tmp_path)
    monkeypatch.setenv("PANTHEON_KEYED_DATASET_READER", "keyed")
    new, new_notes = load_governed_observations(tmp_path)
    ident = lambda o: json.dumps(o, sort_keys=True, default=str)  # noqa: E731
    assert old_notes["tw_index_daily"]["rows"] == new_notes["tw_index_daily"]["rows"] == len(rows)
    assert sorted(map(ident, old)) == sorted(map(ident, new))


def test_candidate_pool_feed_partitions_follow_the_reader_setting(tmp_path, monkeypatch):
    from services.source_ingestion.candidate_pool_market_feed import _partitions

    MarketDataStorageWriter(tmp_path).write_run(result=_result([_rec("tw_margin_short_balance", 1)]), connector=_connector())
    monkeypatch.setenv("PANTHEON_KEYED_DATASET_READER", "run_files")
    assert [p.name for p in _partitions(tmp_path, "tw_margin_short_balance")] == ["run-1.jsonl"]
    monkeypatch.setenv("PANTHEON_KEYED_DATASET_READER", "keyed")
    assert [p.name for p in _partitions(tmp_path, "tw_margin_short_balance")] == ["part-g1.jsonl.gz"]
    assert normalized_dataset_base(tmp_path, "tw_price_daily") == tmp_path / "normalized" / "tw_price_daily"  # undeclared


# -- rollback: the previous reader still reads what the new writer wrote ---------------------------
def test_previous_reader_reads_run_files_unchanged_after_dual_write_and_keyed_tree_is_additive(tmp_path):
    MarketDataStorageWriter(tmp_path).write_run(result=_result([_rec("tw_index_daily", i) for i in range(3)]), connector=_connector())
    old_file = tmp_path / "normalized" / "tw_index_daily" / f"date={DAY}" / "run-1.jsonl"
    lines = [json.loads(x) for x in old_file.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 3 and all("normalized_row" in x["metadata"] for x in lines)  # format unchanged
    with gzip.open(next(keyed_dataset_dir(tmp_path, "tw_index_daily").rglob("part-*.jsonl.gz")), "rt", encoding="utf-8") as h:
        stored = [json.loads(x) for x in h]
    assert all({"source_id", "connector_id", "dataset", "metadata"} <= set(x) for x in stored)  # new reader reads same shape
    # and the keyed store written by the new writer is read by the new reader even when old files are gone
    old_file.unlink()
    assert len(_keyed_rows(tmp_path, "tw_index_daily")) == 3


# -- growth budget, measured on hosted-shaped volume, enforced on bytes ----------------------------
HOSTED_ROWS = {  # section 6A row counts
    "tw_index_daily": 40, "tw_index_ohlc_daily": 40, "tw_market_breadth_daily": 2, "tw_institutional_flow": 1_900 * 3,
    "tw_margin_short_balance": 1_900, "tw_broker_top": 200 * 2 * 15, "tw_broker_branch_detail": 200 * 15 * 3,
    "taifex_ssf_contracts": 600, "taifex_tx_daily": 4, "tw_macro_series": 100, "tw_community_daily": 2_000 * 2,
    "collector_news": 45, "collector_social_posts": 30,
    "tw_trading_suspension": 783, "tw_trading_holidays": 3, "tw_market_status_capture": 2,
}


def _hosted_records(dataset: str, n: int) -> list[dict]:
    out = []
    for i in range(n):
        row = _sample(dataset, i, float(i % 997) + 0.5)
        row.update({"a": i % 977, "b": 300 + i % 97, "c": (i % 211) - 100})
        if dataset.startswith("collector_"):
            row["body"] = f"{i:04d} " + "x" * 3_500  # about 20 MB per day raw upper bound in the design
        rec = SourceRecord(source_id=f"s{i}", connector_id="c1", source_type="market", title="t", content_ref=f"r{i}",
                           metadata={"dataset": dataset, "normalized_row": row, "event_time": row["event_time"],
                                     "available_time": row["available_time"]})
        out.append(_compact_keyed_record(rec, dataset))  # the shape the writer stores
    return out


@pytest.mark.parametrize("dataset", sorted(HOSTED_ROWS))
def test_hosted_shaped_day_is_within_the_section_6a_budget(tmp_path, dataset):
    store = KeyedDatasetStore(tmp_path, KEYED_DATASETS[dataset])
    for start in range(0, HOSTED_ROWS[dataset], 500):  # collector batches of about 500 records
        store.write_records(_hosted_records(dataset, HOSTED_ROWS[dataset])[start:start + 500], ingest_run_id="r")
    report = store.budget_report()
    assert report["max_day_bytes"] <= KEYED_DATASETS[dataset].day_budget_bytes, report
    assert report["alarms"] == [] and len(_keyed_rows(tmp_path, dataset)) == HOSTED_ROWS[dataset]
    print(f"BUDGET {dataset} rows={HOSTED_ROWS[dataset]} day_bytes={report['max_day_bytes']} limit={report['day_budget_bytes']}")


def test_byte_limit_is_enforced_and_nothing_is_published_when_exceeded(tmp_path):
    from dataclasses import replace

    decl = replace(KEYED_DATASETS["tw_margin_short_balance"], day_budget_bytes=2_000)
    store = KeyedDatasetStore(tmp_path, decl)
    with pytest.raises(DailyBudgetError):
        store.write_records(_hosted_records("tw_margin_short_balance", 1_900), ingest_run_id="r")
    assert store.partitions() == [] and _keyed_files(tmp_path, "tw_margin_short_balance") == []


def test_retention_is_declared_next_to_the_key_as_in_section_6a():
    assert {d: KEYED_DATASETS[d].retention_days for d in KEYED_DATASETS} == {
        "tw_index_daily": 2555, "tw_index_ohlc_daily": 2555, "tw_market_breadth_daily": None, "tw_institutional_flow": 2555,
        "tw_margin_short_balance": 2555, "tw_broker_top": 750, "tw_broker_branch_detail": 250, "taifex_ssf_contracts": 750,
        "taifex_tx_daily": 2555, "tw_macro_series": None, "tw_community_daily": 180, "collector_news": 365,
        "collector_social_posts": 365, "tw_trading_suspension": 2555, "tw_trading_holidays": 2555,
        "tw_market_status_capture": 2555}


def test_crash_before_manifest_rename_leaves_the_previous_set_readable(tmp_path):
    decl = KEYED_DATASETS["tw_margin_short_balance"]
    KeyedDatasetStore(tmp_path, decl).write_records(_hosted_records("tw_margin_short_balance", 5), ingest_run_id="r1")

    def boom(step):
        if step == "before_manifest_rename":
            raise RuntimeError("killed")

    changed = _hosted_records("tw_margin_short_balance", 5)
    changed[0]["metadata"]["normalized_row"]["a"] = -1
    with pytest.raises(RuntimeError):
        KeyedDatasetStore(tmp_path, decl, fault=boom).write_records(changed, ingest_run_id="r2")
    rows = _keyed_rows(tmp_path, "tw_margin_short_balance")
    assert len(rows) == 5 and all(r["metadata"]["normalized_row"]["a"] != -1 for r in rows)


# --- SOURCE-DAILY-BARS-READERS-COMPLETE-20261118: partition verification the cleanup of keyed datasets relies on ----
def _flow_records():
    return [{"source_id": f"s{i}", "metadata": {"normalized_row": {
        "symbol": "2330", "trade_date": DAY, "investor_class": cls, "net": i}}} for i, cls in enumerate(("foreign", "trust"))]


def test_verify_partition_confirms_digest_sizes_and_keys_and_detects_damage(tmp_path):
    store = KeyedDatasetStore(tmp_path, KEYED_DATASETS["tw_institutional_flow"])
    store.write_records(_flow_records())
    ok = store.verify_partition(DAY)
    assert ok["verified"] is True and ok["row_count"] == 2 and ok["keys"] == {(("2330", DAY, "foreign")[0], DAY, "foreign"), ("2330", DAY, "trust")}
    assert store.verify_partition("2026-01-01") == {"partition": "2026-01-01", "verified": False, "reason": "no_manifest", "keys": set()}
    manifest = store.manifest_dir / f"date={DAY}.json"
    good = manifest.read_text()
    manifest.write_text(good.replace('"row_count":2', '"row_count":3'))
    bad = store.verify_partition(DAY)
    assert bad["verified"] is False and bad["reason"] == "manifest_mismatch"
    manifest.write_text(good.replace('"content_digest":"', '"content_digest":"0'))
    assert store.verify_partition(DAY)["verified"] is False
    manifest.write_text("{not json")
    assert "not valid JSON" in store.verify_partition(DAY)["reason"]
    manifest.write_text(good)
    part = next((store.base / f"date={DAY}").glob("part-*.jsonl.gz"))
    part.write_bytes(part.read_bytes() + b"x")
    assert "different size" in store.verify_partition(DAY)["reason"]


def test_every_keyed_dataset_reader_routes_through_the_named_reader_setting(tmp_path, monkeypatch):
    """Breadth is always keyed. Other readers still switch together and default to run files."""
    monkeypatch.delenv("PANTHEON_KEYED_DATASET_READER", raising=False)
    for dataset in KEYED_DATASETS:
        tree = "keyed" if dataset == "tw_market_breadth_daily" else "normalized"
        assert normalized_dataset_base(tmp_path, dataset) == tmp_path / tree / dataset
        assert normalized_dataset_base(tmp_path, dataset, env={"PANTHEON_KEYED_DATASET_READER": "run_files"}) == tmp_path / tree / dataset
        assert normalized_dataset_base(tmp_path, dataset, env={"PANTHEON_KEYED_DATASET_READER": "keyed"}) == keyed_dataset_dir(tmp_path, dataset)


# --- SOURCE-BROKER-TOP-KEYED-SIDE-20261127: tw_broker_top key includes side, 20 buy + 20 sell kept, idempotent -----
def _finmind_broker_session_payload(symbol: str = "2330", trade_date: str = "2026-11-26", per_side: int = 20) -> dict:
    rows = []
    for idx in range(1, per_side + 1):
        rows.append({
            "stock_id": symbol,
            "date": trade_date,
            "securities_trader_id": f"B{idx:03d}",
            "securities_trader": f"BuyBroker-{idx:02d}",
            "price": 1000.0 + idx,
            "buy": 50_000 + (per_side - idx + 1) * 1_000,
            "sell": 10_000,
        })
        rows.append({
            "stock_id": symbol,
            "date": trade_date,
            "securities_trader_id": f"S{idx:03d}",
            "securities_trader": f"SellBroker-{idx:02d}",
            "price": 1000.0 + idx,
            "buy": 10_000,
            "sell": 50_000 + (per_side - idx + 1) * 1_000,
        })
    return {"data": rows}


def test_tw_broker_top_key_includes_side_and_keeps_20_buy_and_20_sell_rows(tmp_path):
    from services.source_ingestion.connectors.finmind_taiwan import FinMindTaiwanBrokerDailyReportAdapter

    decl = KEYED_DATASETS["tw_broker_top"]
    assert decl.key_fields == ("symbol", "trade_date", "side", "rank")
    adapter = FinMindTaiwanBrokerDailyReportAdapter(max_rank=20)
    records = adapter.records_from_daily_report_payload(
        _finmind_broker_session_payload("2330", "2026-11-26", 20),
        symbol="2330",
        trade_date="2026-11-26",
        available_time="2026-11-26T10:30:00Z",
    )
    assert len(records) == 40
    writer = MarketDataStorageWriter(tmp_path)
    writer.write_run(result=_result(records, "run-broker-1"), connector=adapter.connector())

    store = KeyedDatasetStore(tmp_path, decl)
    assert store.partitions() == ["2026-11-26"]
    stored = store.records("2026-11-26")
    assert len(stored) == 40
    buy_rows = [r for r in stored if r["metadata"]["side"] == "buy"]
    sell_rows = [r for r in stored if r["metadata"]["side"] == "sell"]
    assert len(buy_rows) == 20 and len(sell_rows) == 20
    assert sorted(int(r["metadata"]["rank"]) for r in buy_rows) == list(range(1, 21))
    assert sorted(int(r["metadata"]["rank"]) for r in sell_rows) == list(range(1, 21))
    verified = store.verify_partition("2026-11-26")
    assert verified["verified"] is True and verified["row_count"] == 40


def test_tw_broker_top_rewriting_same_session_is_idempotent(tmp_path):
    from services.source_ingestion.connectors.finmind_taiwan import FinMindTaiwanBrokerDailyReportAdapter

    adapter = FinMindTaiwanBrokerDailyReportAdapter(max_rank=20)
    payload = _finmind_broker_session_payload("2330", "2026-11-26", 20)
    recs_run1 = adapter.records_from_daily_report_payload(
        payload,
        symbol="2330",
        trade_date="2026-11-26",
        available_time="2026-11-26T10:30:00Z",
    )
    writer = MarketDataStorageWriter(tmp_path)
    writer.write_run(result=_result(recs_run1, "run-1"), connector=adapter.connector())

    store = KeyedDatasetStore(tmp_path, KEYED_DATASETS["tw_broker_top"])
    manifest_before = store.read_manifest("2026-11-26")
    assert manifest_before is not None and manifest_before["generation"] == 1 and manifest_before["row_count"] == 40
    files_before = _keyed_files(tmp_path, "tw_broker_top")
    mtimes_before = {f: (tmp_path / f).stat().st_mtime_ns for f in files_before}

    # Rewrite the exact same session with a new run id and newer available_time
    recs_run2 = adapter.records_from_daily_report_payload(
        payload,
        symbol="2330",
        trade_date="2026-11-26",
        available_time="2026-11-26T11:45:00Z",
    )
    writer.write_run(result=_result(recs_run2, "run-2"), connector=adapter.connector())
    assert writer.keyed_counters["partitions_unchanged"] == 1
    assert _keyed_files(tmp_path, "tw_broker_top") == files_before
    assert {f: (tmp_path / f).stat().st_mtime_ns for f in files_before} == mtimes_before
    manifest_after = store.read_manifest("2026-11-26")
    assert manifest_after == manifest_before
    stored = store.records("2026-11-26")
    assert len(stored) == 40
    assert sum(1 for r in stored if r["metadata"]["side"] == "buy") == 20
    assert sum(1 for r in stored if r["metadata"]["side"] == "sell") == 20


def test_taiwan_reference_reader_returns_both_buy_and_sell_sides(tmp_path):
    import importlib.util

    from services.source_ingestion.connectors.finmind_taiwan import FinMindTaiwanBrokerDailyReportAdapter

    adapter = FinMindTaiwanBrokerDailyReportAdapter(max_rank=20)
    records = adapter.records_from_daily_report_payload(
        _finmind_broker_session_payload("2330", "2026-11-26", 20),
        symbol="2330",
        trade_date="2026-11-26",
        available_time="2026-11-26T10:30:00Z",
    )
    MarketDataStorageWriter(tmp_path).write_run(result=_result(records, "run-1"), connector=adapter.connector())

    ref_path = Path(__file__).resolve().parents[2] / "data-plane" / "taiwan_reference.py"
    spec = importlib.util.spec_from_file_location("taiwan_reference", ref_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    rows = mod.read_tw_broker_top_rows(tmp_path, trade_date="2026-11-26", symbol="2330")
    assert len(rows) == 40
    buy_rows = [r for r in rows if r["side"] == "buy"]
    sell_rows = [r for r in rows if r["side"] == "sell"]
    assert len(buy_rows) == 20 and len(sell_rows) == 20
    assert [r["rank"] for r in buy_rows] == list(range(1, 21))
    assert [r["rank"] for r in sell_rows] == list(range(1, 21))
    assert len(mod.read_tw_broker_top_rows(tmp_path, side="buy")) == 20
    assert len(mod.read_tw_broker_top_rows(tmp_path, side="sell")) == 20


# -- MARKET-KEYED-FLOW-MARGIN-DAY-BUDGET-20261225 --------------------------------------------------
# Full TWSE plus TPEx day sizes of the original card (gzip bytes, estimates) and row counts of 2026-12-23.
_FULL_DAY = {"tw_institutional_flow": (500_000, 866 + 1_341), "tw_margin_short_balance": (440_000, 931 + 1_321)}


def _bulk_rec(dataset: str, i: int, pad: int) -> SourceRecord:
    """A record with ``pad`` incompressible characters, so the partition has a chosen stored size."""
    rec = _rec(dataset, i)
    row = rec.metadata["normalized_row"]
    row["symbol"] = f"{1000 + i}"
    seed, out = f"{dataset}-{i}", ""
    while len(out) < pad:
        seed = hashlib.sha256(seed.encode()).hexdigest()
        out += seed
    row["pad"] = out[:pad]
    return rec


@pytest.mark.parametrize("dataset", sorted(_FULL_DAY))
def test_a_full_twse_plus_tpex_day_fits_the_budget_with_the_required_headroom(tmp_path, dataset):
    estimate, rows = _FULL_DAY[dataset]
    assert KEYED_DATASETS[dataset].day_budget_bytes >= 1.5 * estimate
    writer = MarketDataStorageWriter(tmp_path)
    manifest = writer.write_run(result=_result([_bulk_rec(dataset, i, 400) for i in range(rows)]), connector=_connector())
    store = KeyedDatasetStore(tmp_path, KEYED_DATASETS[dataset])
    assert store.read_manifest(DAY)["row_count"] == rows
    assert store.read_manifest(DAY)["bytes"] >= estimate  # the fixture is at least as large as a real day
    assert "keyed_rejections" not in manifest.to_dict() and writer.keyed_errors == {}


@pytest.mark.parametrize("dataset", sorted(_FULL_DAY))
def test_a_day_over_budget_is_refused_and_reported_in_the_run_result_and_receipt(tmp_path, dataset):
    from services.source_ingestion.scheduler import compact_receipt_storage_refs

    limit = KEYED_DATASETS[dataset].day_budget_bytes
    writer = MarketDataStorageWriter(tmp_path)
    manifest = writer.write_run(result=_result([_bulk_rec(dataset, i, 2_000) for i in range(1_200)]),
                                connector=_connector()).to_dict()
    (refused,) = manifest["keyed_rejections"]
    assert refused == {"dataset": dataset, "partition": DAY, "bytes": refused["bytes"], "day_budget_bytes": limit}
    assert refused["bytes"] > limit
    assert _keyed_files(tmp_path, dataset) == [] and dataset in writer.keyed_errors
    assert manifest["normalized_refs"]  # dual mode: the run files were still written
    assert compact_receipt_storage_refs(manifest)[0]["keyed_rejections"] == [refused]
    # the list belongs to one run: a later run that fits reports nothing
    later = writer.write_run(result=_result([_rec(dataset, 1)], "run-2"), connector=_connector())
    assert "keyed_rejections" not in later.to_dict()


def test_keyed_only_refusal_fails_the_run_with_the_four_values(tmp_path, monkeypatch):
    dataset = "tw_margin_short_balance"
    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", "keyed_only")
    with pytest.raises(DailyBudgetError) as caught:
        MarketDataStorageWriter(tmp_path).write_run(
            result=_result([_bulk_rec(dataset, i, 2_000) for i in range(1_200)]), connector=_connector())
    exc = caught.value
    for value in (dataset, DAY, str(exc.size), str(exc.limit)):
        assert value in str(exc)


_TWO_BATCH_COUNTS = {
    "tw_institutional_flow": (866, 1_341),
    "tw_margin_short_balance": (931, 1_321),
}


@pytest.mark.parametrize("dataset", sorted(_FULL_DAY))
def test_two_batch_tpex_then_twse_merge_and_partial_day_refusal(tmp_path, dataset):
    from services.source_ingestion.scheduler import LazyStorageRefs, compact_receipt_storage_refs

    estimate, total_rows = _FULL_DAY[dataset]
    tpex_n, twse_n = _TWO_BATCH_COUNTS[dataset]
    assert tpex_n + twse_n == total_rows
    limit = KEYED_DATASETS[dataset].day_budget_bytes

    def connector(cid: str) -> SourceConnector:
        return SourceConnector(connector_id=cid, source_type="market", provider="t", license_scope="internal", metadata={})

    # 1. Both realistic batches (TPEx then TWSE) merge into one partition within the budget.
    fit_root = tmp_path / "fit"
    writer = MarketDataStorageWriter(fit_root)
    tpex_recs = [_bulk_rec(dataset, i, 400) for i in range(tpex_n)]
    twse_recs = [_bulk_rec(dataset, i, 400) for i in range(tpex_n, tpex_n + twse_n)]
    first = writer.write_run(result=_result(tpex_recs, "run-tpex"), connector=connector("tpex"))
    assert "keyed_rejections" not in first.to_dict()
    second = writer.write_run(result=_result(twse_recs, "run-twse"), connector=connector("twse"))
    assert "keyed_rejections" not in second.to_dict() and writer.keyed_errors == {}
    fit_store = KeyedDatasetStore(fit_root, KEYED_DATASETS[dataset])
    fit_manifest = fit_store.read_manifest(DAY)
    assert fit_manifest["row_count"] == total_rows
    assert estimate <= fit_manifest["bytes"] <= limit

    # 2. If batch 2 pushes the merged partition over budget, batch 1 stays intact and readback keeps the refusal.
    refuse_root = tmp_path / "refuse"
    refuse_writer = MarketDataStorageWriter(refuse_root)
    ok_first = refuse_writer.write_run(result=_result(tpex_recs, "run-tpex"), connector=connector("tpex"))
    assert "keyed_rejections" not in ok_first.to_dict()
    refuse_store = KeyedDatasetStore(refuse_root, KEYED_DATASETS[dataset])
    before = refuse_store.read_manifest(DAY)
    assert before["row_count"] == tpex_n

    oversized_twse = [_bulk_rec(dataset, i, 2_000) for i in range(tpex_n, tpex_n + twse_n)]
    refused_manifest = refuse_writer.write_run(
        result=_result(oversized_twse, "run-twse-big"), connector=connector("twse")
    ).to_dict()
    (refused,) = refused_manifest["keyed_rejections"]
    assert refused == {"dataset": dataset, "partition": DAY, "bytes": refused["bytes"], "day_budget_bytes": limit}
    assert refused["bytes"] > limit
    assert dataset in refuse_writer.keyed_errors
    after = refuse_store.read_manifest(DAY)
    assert (after["row_count"], after["generation"], after["bytes"], after["content_digest"]) == (
        before["row_count"], before["generation"], before["bytes"], before["content_digest"],
    )
    compact, changed = compact_receipt_storage_refs(refused_manifest)
    assert changed is True and compact["keyed_rejections"] == [refused]
    lazy = LazyStorageRefs(compact)
    assert lazy["keyed_rejections"] == [refused] and lazy.get("keyed_rejections") == [refused]


# -- DEV-FIX-2C1BC973DC0BDB31: per-run keyed receipts and the full-field SSF day ----------------------------------
SSF = "taifex_ssf_contracts"
SSF_DAY = "2026-12-24"


def _ssf_run(monkeypatch, n_underlyings: int, run_id: str, ingest_time: str = "2026-12-26T00:25:00Z"):
    """105/380-row SSF batches from the official adapter; market rows keep every column of the recorded
    DailyMarketReportFut.json (its regular non-spread rows, cycled)."""
    from services.source_ingestion.connectors import taiwan_official
    from services.source_ingestion.provider_adapters import execute_provider_owned_adapter

    monkeypatch.setattr(taiwan_official, "_ssf_ingest_now", lambda: ingest_time)
    fx = Path(__file__).resolve().parents[2] / "execution/lean_runtime/fixtures/taifex_20261106/DailyMarketReportFut.json"
    base = [r for r in json.loads(fx.read_text(encoding="utf-8"))
            if r["TradingSession"] == "一般" and r["ContractMonth(Week)"].isdigit()]
    underlyings = [str(2300 + i) for i in range(n_underlyings)]
    margins, market, units = [], [], {}
    for i, underlying in enumerate(underlyings):
        code = f"{chr(65 + i // 26)}{chr(65 + i % 26)}F"
        units[code[:2]] = {"underlying_code": underlying, "unit": 2000, "is_etf": False}
        margins.append({"Date": "20261224", "Contract": code, "ContractName": f"SYN-{underlying}",
                        "UnderlyingSecurityCode": underlying, "GroupLevel": "級距1", "ClearingMarginRate": "10.00%",
                        "MaintenanceMarginRate": "10.35%", "InitialMarginRate": "13.50%"})
        for month in ("202701", "202702", "202703", "202704", "202705"):
            market.append({**base[len(market) % len(base)], "Date": "20261224", "Contract": code,
                           "ContractMonth(Week)": month, "SettlementPrice": str(100 + i), "Volume": "10",
                           "OpenInterest": "5"})
    payload = {"SingleStockFuturesMargining": margins, "SingleStockFuturesETFMargining": [],
               "DailyMarketReportFut": market, "FinalSettlementPriceSSF": [], "stockLists": units}
    adapter = taiwan_official.TaifexDerivativesChipAdapter(dataset=SSF, contracts=tuple(underlyings), max_records=5000)
    records = execute_provider_owned_adapter(
        connector=adapter.connector(), trace_id="t",
        fetch={**adapter.fetch_config(), "request": {"dataset": SSF, "contracts": underlyings, "payload": payload}})
    assert len(records) == n_underlyings * 5
    return _result(list(records), run_id), adapter.connector()


def _write_ssf(writer, monkeypatch, n: int, run_id: str, **kw) -> dict:
    result, connector = _ssf_run(monkeypatch, n, run_id, **kw)
    return writer.write_run(result=result, connector=connector).to_dict()


@pytest.mark.parametrize("mode", ["dual", "keyed_only"])
def test_preserved_partition_gives_no_proof_although_nothing_was_refused(tmp_path, monkeypatch, mode):
    from services.source_ingestion.scheduler import compact_receipt_storage_refs

    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", mode)
    writer = MarketDataStorageWriter(tmp_path)
    (first,) = _write_ssf(writer, monkeypatch, 20, "run-1")["keyed_receipts"]
    assert (first["status"], first["stored_row_count"], first["run_key_count"]) == ("written", 100, 100)
    store = KeyedDatasetStore(tmp_path, KEYED_DATASETS[SSF])
    manifest_path = store.manifest_dir / f"date={SSF_DAY}.json"
    manifest_path.write_text(json.dumps({**store.read_manifest(SSF_DAY), "key_version": "test-prior-version"}))

    manifest = _write_ssf(writer, monkeypatch, 21, "run-2")
    assert store.read_manifest(SSF_DAY)["row_count"] == 100  # 105 sent, 100 stored
    assert "keyed_rejections" not in manifest and writer.keyed_errors == {}
    preserved = {"dataset": SSF, "ingest_run_id": "run-2", "status": "preserved", "partition": SSF_DAY}
    assert manifest["keyed_receipts"] == [preserved]
    compact, _ = compact_receipt_storage_refs(manifest)
    assert compact["keyed_receipts"] == [preserved]


def test_receipts_tell_written_from_unchanged_and_never_carry_across_runs_or_datasets(tmp_path):
    writer = MarketDataStorageWriter(tmp_path)
    records = [_rec("tw_index_daily", i) for i in range(3)] + [_rec("tw_margin_short_balance", i) for i in range(2)]
    first = writer.write_run(result=_result(records, "run-1"), connector=_connector()).to_dict()["keyed_receipts"]
    by_dataset = {r["dataset"]: r for r in first}
    assert {d: (r["status"], r["partition"], r["stored_row_count"], r["ingest_run_id"]) for d, r in by_dataset.items()} == {
        "tw_index_daily": ("written", DAY, 3, "run-1"), "tw_margin_short_balance": ("written", DAY, 2, "run-1")}
    for dataset, entry in by_dataset.items():
        stored = KeyedDatasetStore(tmp_path, KEYED_DATASETS[dataset]).read_manifest(DAY)
        assert (entry["content_digest"], entry["generation"]) == (stored["content_digest"], stored["generation"])
    (again,) = writer.write_run(result=_result([_rec("tw_index_daily", 0, run="run-2")], "run-2"),
                                connector=_connector()).to_dict()["keyed_receipts"]
    # the partition holds three rows; this run vouches for the one it sent
    assert again == {**by_dataset["tw_index_daily"], "ingest_run_id": "run-2", "status": "unchanged", "run_key_count": 1}


def test_receipts_report_rows_without_a_key_apart_from_the_stored_ones(tmp_path):
    bad = _rec("tw_margin_short_balance", 1)
    bad.metadata["normalized_row"].pop("symbol")
    bad.metadata["normalized_row"].pop("date")
    bad.metadata["normalized_row"].pop("event_time")
    bad.metadata.pop("event_time")
    writer = MarketDataStorageWriter(tmp_path)
    manifest = writer.write_run(result=_result([bad, _rec("tw_margin_short_balance", 2)]), connector=_connector()).to_dict()
    entries = {r["status"]: r for r in manifest["keyed_receipts"]}
    assert sorted(entries) == ["no_key", "written"]
    assert entries["no_key"]["record_count"] == 1 and entries["written"]["run_key_count"] == 1


def test_receipts_report_refusal_and_write_error_without_any_proof(tmp_path, monkeypatch):
    dataset = "tw_margin_short_balance"
    writer = MarketDataStorageWriter(tmp_path / "refused")
    manifest = writer.write_run(result=_result([_bulk_rec(dataset, i, 2_000) for i in range(1_200)]),
                                connector=_connector()).to_dict()
    assert manifest["keyed_receipts"] == [
        {"dataset": dataset, "ingest_run_id": "run-1", "status": "refused", "partition": DAY}]

    def boom(self, records, *, ingest_run_id=""):
        raise OSError("disk full")

    monkeypatch.setattr(KeyedDatasetStore, "write_records", boom)
    manifest = MarketDataStorageWriter(tmp_path / "error").write_run(
        result=_result([_rec(dataset, 1)]), connector=_connector()).to_dict()
    assert manifest["keyed_receipts"] == [{"dataset": dataset, "ingest_run_id": "run-1", "status": "error",
                                           "partition": None, "run_date": DAY, "error_type": "OSError"}]
    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", "keyed_only")
    with pytest.raises(OSError):
        MarketDataStorageWriter(tmp_path / "strict").write_run(result=_result([_rec(dataset, 1)]), connector=_connector())


def test_run_files_mode_and_rows_without_a_keyed_dataset_give_no_receipt(tmp_path, monkeypatch):
    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", "run_files")
    manifest = MarketDataStorageWriter(tmp_path).write_run(
        result=_result([_rec("tw_index_daily", 1)]), connector=_connector()).to_dict()
    assert "keyed_receipts" not in manifest and manifest["normalized_refs"]


def test_receipt_list_is_bounded_and_counts_what_it_leaves_out():
    from services.source_ingestion.market_data_storage import KEYED_RECEIPTS_MAX, MarketDataStorageManifest

    written = tuple({"status": "written", "partition": f"2026-{m:02d}-{d:02d}"} for m in (1, 2) for d in range(1, 29))
    out = MarketDataStorageManifest(ingest_run_id="r", keyed_receipts=written + (
        {"status": "preserved", "partition": "2020-01-01"},)).to_dict()
    assert len(out["keyed_receipts"]) == KEYED_RECEIPTS_MAX
    assert out["keyed_receipts"][0]["status"] == "preserved"  # an old failing partition is not pushed out
    assert out["keyed_receipts"][1]["partition"] == "2026-02-28"
    assert out["keyed_receipts_omitted"] == {"written": len(written) + 1 - KEYED_RECEIPTS_MAX}


def test_receipts_of_a_many_date_run_stay_small_in_the_run_receipt(tmp_path):
    from services.source_ingestion.scheduler import compact_receipt_storage_refs

    records = []
    for i in range(60):
        rec = _rec("tw_institutional_flow", i)
        day = f"2026-{9 + i // 28:02d}-{i % 28 + 1:02d}"
        rec.metadata["normalized_row"].update(date=day, event_time=f"{day}T00:00:00Z")
        records.append(rec)
    manifest = MarketDataStorageWriter(tmp_path).write_run(result=_result(records), connector=_connector()).to_dict()
    compact, _ = compact_receipt_storage_refs(manifest)
    assert compact["keyed_receipts_omitted"] == {"written": 60 - len(compact["keyed_receipts"])}
    assert compact["keyed_receipts"]
    assert len(json.dumps(compact)) < 8_192  # half of the 16 KiB receipt line bound


@pytest.mark.parametrize("mode", ["dual", "keyed_only"])
def test_380_full_field_ssf_rows_fit_the_budget_and_read_back_the_same(tmp_path, monkeypatch, mode):
    from services.execution.lean_runtime import instrument_candidates as ic

    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", mode)
    writer = MarketDataStorageWriter(tmp_path)
    result, connector = _ssf_run(monkeypatch, 76, "run-1")
    (entry,) = writer.write_run(result=result, connector=connector).to_dict()["keyed_receipts"]
    assert (entry["status"], entry["stored_row_count"], entry["run_key_count"]) == ("written", 380, 380)
    store = KeyedDatasetStore(tmp_path, KEYED_DATASETS[SSF])
    assert KEYED_DATASETS[SSF].day_budget_bytes == 100_000
    assert store.read_manifest(SSF_DAY)["bytes"] <= 100_000 and writer.keyed_errors == {}

    # every identity and every normalized field survives; the two dropped copies are restorable byte for byte
    sent = {r.source_id: r for r in result.records}
    stored = store.records(SSF_DAY)
    assert {r["source_id"] for r in stored} == set(sent)
    for item in stored:
        meta, original = item["metadata"], sent[item["source_id"]].metadata
        row = meta["normalized_row"]
        assert row == original["normalized_row"] and "body" not in meta and "raw_row" not in meta
        assert json.dumps(row, ensure_ascii=False, sort_keys=True) == original["body"]
        assert {"margin": row["raw_margin_row"], "market": row["raw_market_row"]} == original["raw_row"]

    monkeypatch.setenv("PANTHEON_KEYED_DATASET_READER", "keyed")
    identity = lambda rows: sorted((r["contract_id"], r["date"], r["settlement_price"]) for r in rows)  # noqa: E731
    keyed_rows = ic.read_normalized_ssf_rows(tmp_path)
    assert len(keyed_rows) == 380
    if mode == "dual":
        monkeypatch.setenv("PANTHEON_KEYED_DATASET_READER", "run_files")
        assert identity(ic.read_normalized_ssf_rows(tmp_path)) == identity(keyed_rows)
        run_file = tmp_path / "normalized" / SSF / f"date={SSF_DAY}" / "run-1.jsonl"
        assert "body" in json.loads(run_file.read_text(encoding="utf-8").splitlines()[0])["metadata"]  # unchanged

    (again,) = _write_ssf(writer, monkeypatch, 76, "run-2", ingest_time="2026-12-26T01:00:00Z")["keyed_receipts"]
    assert again == {**entry, "ingest_run_id": "run-2", "status": "unchanged"}


def _dated(dataset: str, i: int, day: str, **row) -> SourceRecord:
    rec = _rec(dataset, i)
    rec.metadata["normalized_row"].update(date=day, event_time=f"{day}T00:00:00Z", **row)
    rec.metadata["event_time"] = f"{day}T00:00:00Z"
    return rec


@pytest.mark.parametrize("dataset,days,error", [
    ("tw_trading_holidays", 35, None), ("tw_market_status_capture", 35, None), ("tw_index_daily", 16, "無法寫入" * 45)])
def test_receipt_journal_line_stays_within_budget(tmp_path, monkeypatch, dataset, days, error):
    from services.source_ingestion.scheduler import RECEIPT_LINE_BUDGET_BYTES, IngestReceipt, JsonlIngestScheduleStore

    if error:
        def boom(self, records, *, ingest_run_id=""):
            raise OSError(error)

        monkeypatch.setattr(KeyedDatasetStore, "write_records", boom)
    records = [_dated(dataset, i, f"2026-{9 + i // 28:02d}-{i % 28 + 1:02d}") for i in range(days)]
    writer = MarketDataStorageWriter(tmp_path / "market")
    manifest = writer.write_run(result=_result(records), connector=_connector()).to_dict()
    journal = tmp_path / "ingest_schedule.jsonl"
    JsonlIngestScheduleStore(journal).upsert_receipt(IngestReceipt(
        ingest_run_id="run-1", connector_id="c1", status="completed", trigger_type="scheduled", trace_id="t",
        started_at="2026-12-29T00:00:00Z", finished_at="2026-12-29T00:00:01Z", raw_count=days, normalized_count=days,
        rejected_count=0, watermark=None, source_timestamp=None, storage_refs=manifest))
    (line,) = journal.read_bytes().splitlines(keepends=True)
    assert len(line) <= RECEIPT_LINE_BUDGET_BYTES
    stored = json.loads(line)["payload"]["storage_refs"]
    status = "error" if error else "written"
    counted = len(stored.get("keyed_receipts", [])) + stored.get("keyed_receipts_omitted", {}).get(status, 0)
    # The store path is part of the refs: with a long tmp_path not even the counts fit, and nothing is added.
    assert counted in (0, days)
    assert error is None or ("無法" not in json.dumps(stored, ensure_ascii=False))


@pytest.mark.parametrize("root_length", [53, 160])
def test_omitted_counts_are_not_added_when_they_do_not_fit(tmp_path, monkeypatch, root_length):
    from services.source_ingestion.market_data_storage import KEYED_STORAGE_REFS_MAX_BYTES
    from services.source_ingestion.scheduler import (
        RECEIPT_LINE_BUDGET_BYTES, IngestReceipt, JsonlIngestScheduleStore, compact_receipt_storage_refs)

    monkeypatch.chdir(tmp_path)  # a relative root of fixed length: the sizes do not depend on tmp_path
    records = [_dated("tw_market_status_capture", i, f"2026-{9 + i // 28:02d}-{i % 28 + 1:02d}") for i in range(35)]
    writer = MarketDataStorageWriter(Path("m" * root_length))
    manifest = writer.write_run(result=_result(records), connector=_connector()).to_dict()
    assert "keyed_receipts" not in manifest and "keyed_receipts_omitted" not in manifest
    compact = compact_receipt_storage_refs(manifest)[0]
    size = len(json.dumps(compact, sort_keys=True, separators=(",", ":")))
    # 53: the refs fit on their own and stay within the bound. 160: they are over it already and are not grown.
    assert (size <= KEYED_STORAGE_REFS_MAX_BYTES) == (root_length == 53)
    journal = tmp_path / "ingest_schedule.jsonl"
    JsonlIngestScheduleStore(journal).upsert_receipt(IngestReceipt(
        ingest_run_id="run-1", connector_id="c1", status="completed", trigger_type="scheduled", trace_id="t",
        started_at="2026-12-29T00:00:00Z", finished_at="2026-12-29T00:00:01Z", raw_count=35, normalized_count=35,
        rejected_count=0, watermark=None, source_timestamp=None, storage_refs=manifest))
    assert len(journal.read_bytes()) <= RECEIPT_LINE_BUDGET_BYTES


@pytest.mark.parametrize("mode", ["dual", "keyed_only"])
def test_receipts_merge_batches_that_share_an_actual_partition(tmp_path, monkeypatch, mode):
    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", mode)
    second = _rec("tw_macro_series", 2)  # same period (partition), another record date, so another write call
    second.metadata["normalized_row"]["event_time"] = "2026-11-14T00:00:00Z"
    second.metadata["event_time"] = "2026-11-14T00:00:00Z"
    manifest = MarketDataStorageWriter(tmp_path).write_run(
        result=_result([_rec("tw_macro_series", 1), second]), connector=_connector()).to_dict()
    (entry,) = manifest["keyed_receipts"]
    stored = KeyedDatasetStore(tmp_path, KEYED_DATASETS["tw_macro_series"]).read_manifest("2026-10")
    assert (entry["status"], entry["partition"], entry["run_key_count"], entry["stored_row_count"]) == (
        "written", "2026-10", 2, 2)
    assert (entry["generation"], entry["content_digest"]) == (stored["generation"], stored["content_digest"])


@pytest.mark.parametrize("failure", ["refused", "error"])
def test_rows_without_a_key_stay_visible_when_the_write_fails(tmp_path, monkeypatch, failure):
    dataset = "tw_market_breadth_daily"
    missing = _rec(dataset, 99)
    missing.metadata["normalized_row"].pop("market")
    records = [missing] + [_bulk_rec(dataset, i, 2_000) for i in range(10)]
    if failure == "error":
        def boom(self, records, *, ingest_run_id=""):
            raise OSError("disk full")

        monkeypatch.setattr(KeyedDatasetStore, "write_records", boom)
    writer = MarketDataStorageWriter(tmp_path / "dual")
    entries = writer.write_run(result=_result(records), connector=_connector()).to_dict()["keyed_receipts"]
    assert {r["status"]: r.get("record_count") for r in entries} == {failure: None, "no_key": 1}
    assert writer.keyed_counters["rejected_no_key"] == 1
    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", "keyed_only")
    strict = MarketDataStorageWriter(tmp_path / "strict")
    with pytest.raises(DailyBudgetError if failure == "refused" else OSError):
        strict.write_run(result=_result(records), connector=_connector())
    assert strict.keyed_counters["rejected_no_key"] == 1


@pytest.mark.parametrize("value,dropped", [(1, True), (True, False), (1.0, False), (2, False)])
def test_ssf_raw_row_is_dropped_only_when_its_json_is_identical(value, dropped):
    rec = _rec(SSF, 1)
    rec.metadata["normalized_row"]["raw_margin_row"] = {"value": 1}
    rec.metadata["raw_row"] = {"margin": {"value": value}, "market": {}}
    meta = _compact_keyed_record(rec, SSF)["metadata"]
    assert ("raw_row" not in meta) is dropped
    if not dropped:
        assert json.dumps(meta["raw_row"]) == json.dumps(rec.metadata["raw_row"])
