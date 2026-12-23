"""Daily bars store of record (SD_MARKET_DATA_ONE_WRITE_PER_DAY T1)."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("pyarrow")

from services.source_ingestion import daily_bars_store as dbs
from services.source_ingestion.connectors import SourceRecord
from services.source_ingestion.daily_bars_reader import DailyBarsReader
from services.source_ingestion.daily_bars_store import (
    DAILY_BARS, DailyBarsBudgetExceeded, DailyBarsStore, DatasetKeyDeclaration,
)

DAY = "2026-11-13"


def make_rows(n: int, trade_date: str = DAY, run: str = "run-1", bump: float = 0.0, warrants: int = 0):
    """Hosted-shaped rows: 4-digit shares first, then six-character warrant-like codes."""
    rows = []
    for i in range(n):
        symbol = f"{1000 + i}" if i < n - warrants else f"0{3 + i % 6}{i:04d}"[:6]
        symbol = f"{symbol}.TW" if i < n - warrants else symbol
        ohlcv = {"open": 10.0 + i % 50, "high": 11.0 + i % 50, "low": 9.0, "close": 10.5 + (i % 50) + bump,
                 "volume": float(1000 + i), "adjusted": False}
        rows.append({"market": "TW", "symbol": symbol + ("" if "." in symbol else f"-{i}"), "trade_date": trade_date,
                     **ohlcv, "source_id": f"src-{i}", "ingest_run_id": run, "lineage_ref": run,
                     "content_hash": dbs._sha(ohlcv)})
    return rows


def record(symbol: str, trade_date: str | None, close: float = 10.0, **extra):
    meta = {"symbol": symbol, "close": close, "market": "TW", "dataset": "tw_price_daily", **extra}
    if trade_date:
        meta["trade_date"] = trade_date
    return SourceRecord(source_id=f"s-{symbol}", connector_id="c", source_type="market", title="t",
                        content_ref=f"ref-{symbol}", metadata=meta)


def tree_files(root: Path):
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file() and p.name != ".lock")


def test_one_row_per_key_with_manifest_and_lineage(tmp_path):
    store = DailyBarsStore(tmp_path)
    rows = make_rows(1200)
    assert store.write_day(DAY, rows, ingest_run_id="run-1", connector_id="c")
    manifest = store.read_manifest(DAY)
    assert manifest["row_count"] == 1200 and manifest["symbol_count"] == 1200
    assert manifest["key_fields"] == ["market", "symbol", "trade_date"]
    assert manifest["content_digest"] and manifest["files"]
    lineage = json.loads((tmp_path / "lineage" / f"date={DAY}.json").read_text())
    assert list(lineage["runs"]) == ["run-1"]
    got = DailyBarsReader(tmp_path).read_range(["1000.TW"], DAY, DAY)
    assert len(got["1000.TW"]) == 1


def test_batches_of_500_merge_into_one_manifest_without_duplicate_keys(tmp_path):
    store = DailyBarsStore(tmp_path)
    rows = make_rows(2300)
    for i in range(0, 2300, 500):
        store.write_day(DAY, rows[i:i + 500], ingest_run_id=f"run-{i}")
    assert store.read_manifest(DAY)["row_count"] == 2300
    assert len(list((tmp_path / "daily_bars" / "_manifest").glob("date=*.json"))) == 1
    # only the final generation's files remain
    gens = {Path(f["path"]).name.split("-")[1] for f in store.read_manifest(DAY)["files"]}
    assert len(gens) == 1
    assert len(list((tmp_path / "daily_bars").glob("market=*/date=*/*"))) == len(store.read_manifest(DAY)["files"])


def test_unchanged_rerun_writes_nothing(tmp_path):
    store = DailyBarsStore(tmp_path)
    store.write_day(DAY, make_rows(300), ingest_run_id="run-1")
    before = {p: (tmp_path / p).stat().st_mtime_ns for p in tree_files(tmp_path)}
    assert store.write_day(DAY, make_rows(300, run="run-2"), ingest_run_id="run-2") is False
    assert {p: (tmp_path / p).stat().st_mtime_ns for p in tree_files(tmp_path)} == before
    assert store.counters["days_unchanged"] == 1


def test_changed_rerun_replaces_the_day(tmp_path):
    store = DailyBarsStore(tmp_path)
    store.write_day(DAY, make_rows(300), ingest_run_id="run-1")
    assert store.write_day(DAY, make_rows(300, run="run-2", bump=1.0), ingest_run_id="run-2")
    got = DailyBarsReader(tmp_path).read_range("1000.TW", DAY, DAY)
    assert len(got) == 1 and got[0]["close"] == 11.5
    assert store.read_manifest(DAY)["row_count"] == 300 and store.read_manifest(DAY)["generation"] == 2


@pytest.mark.parametrize("step", ["after_temp_write", "after_fsync", "after_lineage", "before_manifest_rename"])
def test_writer_killed_between_steps_reader_sees_old_complete_set(tmp_path, step):
    DailyBarsStore(tmp_path).write_day(DAY, make_rows(300), ingest_run_id="run-1")
    reader = DailyBarsReader(tmp_path)
    old = reader.read_range(["1000.TW", "1299.TW"], DAY, DAY)

    def kill(name):
        if name == step:
            raise KeyboardInterrupt("writer killed")

    with pytest.raises(KeyboardInterrupt):
        DailyBarsStore(tmp_path, fault=kill).write_day(DAY, make_rows(300, run="run-2", bump=5.0), ingest_run_id="run-2")
    assert DailyBarsReader(tmp_path).read_range(["1000.TW", "1299.TW"], DAY, DAY) == old
    assert DailyBarsStore(tmp_path).read_manifest(DAY)["generation"] == 1
    # a retry completes and replaces; no leftover generation or temp files
    assert DailyBarsStore(tmp_path).write_day(DAY, make_rows(300, run="run-2", bump=5.0), ingest_run_id="run-2")
    new = DailyBarsReader(tmp_path).read_range("1000.TW", DAY, DAY)
    assert new[0]["close"] == 15.5
    names = tree_files(tmp_path / "daily_bars")
    assert not [n for n in names if ".tmp" in n]
    assert len([n for n in names if n.endswith(".parquet")]) == len(DailyBarsStore(tmp_path).read_manifest(DAY)["files"])


def test_writer_killed_on_first_write_leaves_no_visible_day(tmp_path):
    def kill(name):
        if name == "before_manifest_rename":
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        DailyBarsStore(tmp_path, fault=kill).write_day(DAY, make_rows(50), ingest_run_id="r")
    assert DailyBarsReader(tmp_path).trade_dates() == []


def test_record_without_trade_date_is_rejected_and_counted_never_filed_under_ingest_day(tmp_path):
    store = DailyBarsStore(tmp_path)
    out = store.write_records(
        [record("2330.TW", None), record("2317.TW", DAY),
         record("2454.TW", None, available_time="2026-11-16T01:00:00Z")],
        ingest_run_id="run-1")
    assert out["rejected"] == {"no_trade_date": 2}
    assert store.counters["rejected_no_trade_date"] == 2
    assert DailyBarsReader(tmp_path).trade_dates() == [DAY]  # nothing under today's date
    assert store.read_manifest(DAY)["row_count"] == 1


def test_listing_filter_counts_not_listed_and_adds_no_symbol_pattern(tmp_path):
    store = DailyBarsStore(tmp_path)
    recs = [record("2330.TW", DAY), record("2317.TW", DAY), record("037999.TW", DAY)]
    out = store.write_records(recs, ingest_run_id="r", listing={"2330.TW", "037999.TW"})
    assert out["rejected"] == {"skipped_not_listed": 1}
    # without a listing nothing is filtered by symbol shape (a six-character code is kept)
    store2 = DailyBarsStore(tmp_path / "b")
    assert store2.write_records(recs, ingest_run_id="r")["rows"] == 3


def test_missing_or_contradictory_market_fails_closed(tmp_path):
    store = DailyBarsStore(tmp_path)
    bad = SourceRecord(source_id="s", connector_id="c", source_type="market", title="t", content_ref="r",
                       metadata={"symbol": "ABCD", "close": 1.0, "trade_date": DAY})
    out = store.write_records([bad], ingest_run_id="r")
    assert out["rows"] == 0 and sum(out["rejected"].values()) == 1


def test_key_declaration_is_per_dataset(tmp_path):
    decl = DatasetKeyDeclaration("tw_index_daily", ("market", "symbol", "trade_date"), "trade_date")
    store = DailyBarsStore(tmp_path, declaration=decl)
    store.write_day(DAY, make_rows(10), ingest_run_id="r")
    assert (tmp_path / "tw_index_daily" / "_manifest" / f"date={DAY}.json").is_file()
    assert store.read_manifest(DAY)["dataset"] == "tw_index_daily"
    with pytest.raises(ValueError):
        DatasetKeyDeclaration("x", ("a",), "b")
    assert DAILY_BARS.key_fields == ("market", "symbol", "trade_date")


def test_budget_bytes_on_hosted_shaped_day(tmp_path):
    """22,500 symbols incl. 20,200 listed warrants in 500-record batches: day and lineage rows of section 6."""
    store = DailyBarsStore(tmp_path)
    rows = make_rows(22_500, warrants=20_200)
    for i in range(0, len(rows), 500):
        store.write_day(DAY, rows[i:i + 500], ingest_run_id=f"run-{i // 500}", connector_id="c")
    manifest = store.read_manifest(DAY)
    assert manifest["row_count"] == 22_500
    assert manifest["bytes"] <= dbs.DAILY_BARS_DAY_TARGET_BYTES, manifest["bytes"]
    lineage_bytes = (tmp_path / "lineage" / f"date={DAY}.json").stat().st_size
    assert lineage_bytes <= dbs.LINEAGE_DAY_TARGET_BYTES, lineage_bytes
    report = store.enforce_budget()
    assert report["alarms"] == []


def test_budget_alarm_fields_and_enforcement(tmp_path, monkeypatch):
    store = DailyBarsStore(tmp_path)
    store.write_day(DAY, make_rows(2000), ingest_run_id="r")
    monkeypatch.setattr(dbs, "DAILY_BARS_DAY_ALARM_BYTES", 1000)
    monkeypatch.setattr(dbs, "LINEAGE_DAY_ALARM_BYTES", 10)
    report = store.health()
    assert set(report["alarms"]) == {"daily_bars_day_over_6mb", "lineage_day_over_1_5x"}
    with pytest.raises(DailyBarsBudgetExceeded):
        store.enforce_budget()


# --- SOURCE-MARKET-STORE-BACKFILL-AND-CLEANUP-20261118-R2: sweep, verify, symbol stats ----------------------

def test_sweep_interrupted_removes_temp_and_unreferenced_parts_only(tmp_path):
    store = DailyBarsStore(tmp_path)
    store.write_records([record("2330.TW", DAY), record("2317.TW", DAY)], ingest_run_id="r1")
    before = tree_files(tmp_path)
    killed = DailyBarsStore(tmp_path, fault=lambda step: (_ for _ in ()).throw(KeyboardInterrupt()) if step == "before_manifest_rename" else None)
    with pytest.raises(KeyboardInterrupt):
        killed.write_records([record("2330.TW", DAY, 11.0), record("2317.TW", "2026-11-14")], ingest_run_id="r2")
    assert tree_files(tmp_path) != before
    removed = DailyBarsStore(tmp_path).sweep_interrupted()
    assert removed["temp_files"] >= 1 or removed["orphan_parts"] >= 1
    assert [f for f in tree_files(tmp_path) if "2026-11-13" in f and "_manifest" not in f and "lineage" not in f] == [
        f for f in before if "2026-11-13" in f and "_manifest" not in f and "lineage" not in f]
    assert DailyBarsStore(tmp_path).verify_day(DAY)["verified"]


def test_verify_day_names_a_corrupt_or_missing_day(tmp_path):
    store = DailyBarsStore(tmp_path)
    store.write_records([record("2330.TW", DAY)], ingest_run_id="r1")
    assert store.verify_day(DAY)["verified"] is True
    assert store.verify_day("2026-01-01") == {"trade_date": "2026-01-01", "verified": False, "reason": "no_manifest"}
    part = next((tmp_path / "daily_bars").rglob("part-*.parquet"))
    part.write_bytes(b"x")
    out = store.verify_day(DAY)
    assert out["verified"] is False and "different size" in out["reason"]


def test_symbol_stats_counts_days_and_bounds_without_loading_rows(tmp_path):
    store = DailyBarsStore(tmp_path)
    store.write_records([record("2330.TW", "2026-11-12"), record("2317.TW", "2026-11-12")], ingest_run_id="r1")
    store.write_records([record("2330.TW", "2026-11-13")], ingest_run_id="r2")
    assert store.symbol_stats() == {"2330.TW": (2, "2026-11-12", "2026-11-13"), "2317.TW": (1, "2026-11-12", "2026-11-12")}
    assert store.symbol_stats("2026-11-13", "2026-11-13") == {"2330.TW": (1, "2026-11-13", "2026-11-13")}


# --- SOURCE-DAILY-BARS-VALUE-TIME-STATUS-COLUMNS-20261118: traded value, available time, trading status -------
import pyarrow as pa  # noqa: E402
import pyarrow.parquet as pq  # noqa: E402
from datetime import datetime, timezone  # noqa: E402

COLS = ["symbol", "trade_date", "close", "volume", "traded_value", "available_time", "trading_status"]


def read_cols(root, symbols, day=DAY):
    return DailyBarsReader(root).read_range(symbols, day, day, columns=COLS)


def test_columns_follow_the_source_fields_and_null_is_never_zero(tmp_path):
    store = DailyBarsStore(tmp_path)
    store.write_records([
        record("2330.TW", DAY, 10.0, volume=100.0, value=1234.5, available_time="2026-11-13T15:05:06.123456+08:00",
               trading_status="traded"),
        record("2317.TW", DAY, 20.0, volume=50.0, value_thousands=1.0, available_time=DAY),
        record("2454.TW", DAY, 30.0, volume=0.0, value=0.0, available_time=DAY),   # a real zero stays zero
        record("2603.TW", DAY, 40.0, volume=5.0),                                     # the source gave nothing
    ], ingest_run_id="r1")
    got = read_cols(tmp_path, ["2330.TW", "2317.TW", "2454.TW", "2603.TW"])
    a, b, c, d = (got[s][0] for s in ("2330.TW", "2317.TW", "2454.TW", "2603.TW"))
    assert a["traded_value"] == 1234.5 and a["trading_status"] == "traded"
    assert a["available_time"] == datetime(2026, 11, 13, 7, 5, 6, 123456, tzinfo=timezone.utc)
    assert b["traded_value"] == 1000.0 and b["trading_status"] is None
    assert b["available_time"] == datetime(2026, 11, 13, 6, 30, tzinfo=timezone.utc)  # date only: 14:30 +08:00
    assert c["traded_value"] == 0.0
    assert d["traded_value"] is None and d["available_time"] is None and d["trading_status"] is None
    manifest = store.read_manifest(DAY)
    assert manifest["schema_version"] == "daily_bars_manifest.v2"
    assert {"traded_value", "available_time", "trading_status"} <= set(manifest["columns"])
    assert manifest["key_fields"] == ["market", "symbol", "trade_date"]


def test_copies_follow_the_evaluator_rule_and_conflicts_are_rejected(tmp_path):
    store = DailyBarsStore(tmp_path)
    store.write_records([
        record("2330.TW", DAY, 10.0, open=9.0, high=11.0, low=8.0, volume=100.0, value=1000.0, available_time="2026-11-13T14:00:00+08:00"),
        record("2330.TW", DAY, 10.0, open=9.0, high=11.0, low=8.0, volume=300.0, value=3000.0, available_time="2026-11-13T13:00:00+08:00"),
        record("2330.TW", DAY, 10.0, open=9.0, high=11.0, low=8.0, volume=200.0, value=2000.0, available_time="2026-11-13T15:00:00+08:00"),
        record("2317.TW", DAY, 10.0, open=9.0, volume=1.0),
        record("2317.TW", DAY, 11.0, open=9.0, volume=1.0),
    ], ingest_run_id="r1")
    row = read_cols(tmp_path, ["2330.TW"])["2330.TW"][0]
    assert (row["volume"], row["traded_value"]) == (300.0, 3000.0)  # the largest volume supplies both, never mixed
    assert row["available_time"] == datetime(2026, 11, 13, 7, 0, tzinfo=timezone.utc)  # the latest of all copies
    assert read_cols(tmp_path, ["2317.TW"])["2317.TW"] == []
    assert store.last_rejections == {"conflicting_duplicate": 1}


def test_digest_covers_new_columns_so_rerun_is_idempotent_and_adding_a_value_replaces(tmp_path):
    store = DailyBarsStore(tmp_path)
    base = dict(volume=100.0, available_time="2026-11-13T15:00:00+08:00", trading_status="traded")
    assert store.write_records([record("2330.TW", DAY, 10.0, **base)], ingest_run_id="r1")["days_written"] == [DAY]
    digest = store.read_manifest(DAY)["content_digest"]
    again = store.write_records([record("2330.TW", DAY, 10.0, **base)], ingest_run_id="r2")
    assert again["days_unchanged"] == [DAY] and store.read_manifest(DAY)["content_digest"] == digest
    files = tree_files(tmp_path)
    store.write_records([record("2330.TW", DAY, 10.0, value=1000.0, **base)], ingest_run_id="r3")
    assert store.read_manifest(DAY)["content_digest"] != digest
    assert read_cols(tmp_path, ["2330.TW"])["2330.TW"][0]["traded_value"] == 1000.0
    assert tree_files(tmp_path) != files


def test_not_traded_is_stored_with_null_prices_and_price_readers_skip_it(tmp_path):
    store = DailyBarsStore(tmp_path)
    out = store.write_records([
        record("2330.TW", DAY, 10.0, volume=1.0, trading_status="traded"),
        SourceRecord(source_id="s-1101", connector_id="c", source_type="market", title="t", content_ref="r",
                                  metadata={"symbol": "1101.TW", "trade_date": DAY, "market": "TW", "trading_status": "not_traded"}),
        record("1102.TW", DAY, 0.0),  # a zero close without the status is still bad_close
    ], ingest_run_id="r1")
    assert out["rejected"] == {"bad_close": 1}
    reader = DailyBarsReader(tmp_path)
    assert [r["symbol"] for r in reader.read_range(["2330.TW", "1101.TW"], DAY, DAY, columns=["symbol", "trade_date", "close"])["2330.TW"]] == ["2330.TW"]
    assert reader.read_range(["1101.TW"], DAY, DAY)["1101.TW"] == []  # no bar
    asked = reader.read_range(["1101.TW"], DAY, DAY, columns=COLS)["1101.TW"]
    assert len(asked) == 1 and asked[0]["close"] is None and asked[0]["traded_value"] is None
    assert asked[0]["trading_status"] == "not_traded"
    assert [r["symbol"] for r in reader.read_not_traded(DAY)] == ["1101.TW"]
    assert "1101.TW" not in reader.list_symbols() and "1101.TW" not in store.symbol_stats()
    assert reader.availability("1101.TW")["1101.TW"]["count"] == 0
    assert store.verify_day(DAY)["verified"]
    contradictory = store.write_records([record("2412.TW", DAY, 9.0, trading_status="not_traded")], ingest_run_id="r2")
    assert contradictory["rejected"] == {"contradictory_status": 1}


def test_a_caller_that_does_not_ask_reads_no_new_column(tmp_path):
    store = DailyBarsStore(tmp_path)
    store.write_records([record("2330.TW", DAY, 10.0, volume=1.0, value=5.0, available_time=DAY, trading_status="traded")], ingest_run_id="r1")
    seen = []
    original = pq.ParquetFile.read_row_groups

    def spy(self, groups, columns=None, **kw):
        seen.append(list(columns or []))
        return original(self, groups, columns=columns, **kw)

    pq.ParquetFile.read_row_groups = spy
    try:
        reader = DailyBarsReader(tmp_path)
        reader.read_range(["2330.TW"], DAY, DAY)
        reader.read_range(["2330.TW"], DAY, DAY, columns=["symbol", "trade_date", "close"])
        reader.availability("2330.TW")
        reader.read_range(["2330.TW"], DAY, DAY, columns=["symbol", "trade_date", "traded_value"])
    finally:
        pq.ParquetFile.read_row_groups = original
    new = {"traded_value", "available_time", "trading_status"}
    assert all(not (set(c) & new) for c in seen[:-1]), seen
    assert set(seen[-1]) == {"symbol", "trade_date", "traded_value"}


def _write_v1_day(root, trade_date, symbols):
    """A partition as the code before this task wrote it: nine value fields, manifest v1, no new columns."""
    schema = pa.schema([
        ("market", pa.string()), ("symbol", pa.string()), ("trade_date", pa.string()),
        ("open", pa.float64()), ("high", pa.float64()), ("low", pa.float64()), ("close", pa.float64()),
        ("volume", pa.float64()), ("adjusted", pa.bool_()), ("source_id", pa.string()),
        ("ingest_run_id", pa.string()), ("lineage_ref", pa.string()), ("content_hash", pa.string())])
    rows = []
    for s in sorted(symbols):
        ohlcv = {"open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5, "volume": 10.0, "adjusted": False}
        rows.append({"market": "TW", "symbol": s, "trade_date": trade_date, **ohlcv, "source_id": "s",
                     "ingest_run_id": "old", "lineage_ref": "old", "content_hash": dbs._sha(ohlcv)})
    part = root / "daily_bars" / "market=TW" / f"date={trade_date}" / "part-g1-0.parquet"
    part.parent.mkdir(parents=True)
    pq.write_table(pa.Table.from_pylist(rows, schema=schema), part, compression="zstd")
    manifest = {"schema_version": "daily_bars_manifest.v1", "dataset": "daily_bars", "key_fields": ["market", "symbol", "trade_date"],
                "trade_date": trade_date, "generation": 1, "row_count": len(rows), "symbol_count": len(rows),
                "bytes": part.stat().st_size, "content_digest": DailyBarsStore.day_digest(rows),
                "files": [{"path": part.relative_to(root / "daily_bars").as_posix(), "market": "TW", "rows": len(rows),
                           "bytes": part.stat().st_size, "min_symbol": rows[0]["symbol"], "max_symbol": rows[-1]["symbol"]}]}
    (root / "daily_bars" / "_manifest").mkdir(parents=True, exist_ok=True)
    (root / "daily_bars" / "_manifest" / f"date={trade_date}.json").write_text(json.dumps(manifest))
    return rows


def test_v1_partition_reads_nulls_and_is_upgraded_when_the_date_is_next_written(tmp_path):
    _write_v1_day(tmp_path, DAY, ["2330.TW", "2317.TW"])
    got = read_cols(tmp_path, ["2330.TW"])["2330.TW"][0]
    assert got["close"] == 1.5 and got["traded_value"] is None and got["available_time"] is None and got["trading_status"] is None
    store = DailyBarsStore(tmp_path)
    assert store.write_records([record("2330.TW", DAY, 1.5, open=1.0, high=2.0, low=0.5, volume=10.0, value=15.0,
                                       available_time=DAY, trading_status="traded")], ingest_run_id="r1")["days_written"] == [DAY]
    manifest = store.read_manifest(DAY)
    assert manifest["schema_version"] == "daily_bars_manifest.v2" and manifest["generation"] == 2
    assert manifest["row_count"] == 2  # the other v1 row is kept
    new = read_cols(tmp_path, ["2330.TW", "2317.TW"])
    assert new["2330.TW"][0]["traded_value"] == 15.0
    assert new["2317.TW"][0]["close"] == 1.5 and new["2317.TW"][0]["traded_value"] is None
    assert store.verify_day(DAY)["verified"]


def test_v1_row_with_the_same_prices_is_replaced_because_the_hash_covers_the_new_columns(tmp_path):
    _write_v1_day(tmp_path, DAY, ["2330.TW"])
    store = DailyBarsStore(tmp_path)
    out = store.write_records([record("2330.TW", DAY, 1.5, open=1.0, high=2.0, low=0.5, volume=10.0)], ingest_run_id="r1")
    assert out["days_written"] == [DAY]  # the day digest changes once for the upgrade


def test_kill_in_the_middle_of_an_upgrade_leaves_the_previous_complete_partition(tmp_path):
    before_rows = _write_v1_day(tmp_path, DAY, ["2330.TW", "2317.TW"])
    for step in ("after_temp_write", "after_fsync", "after_lineage", "before_manifest_rename"):
        killed = DailyBarsStore(tmp_path, fault=lambda s, step=step: (_ for _ in ()).throw(KeyboardInterrupt()) if s == step else None)
        with pytest.raises(KeyboardInterrupt):
            killed.write_records([record("2330.TW", DAY, 1.5, open=1.0, high=2.0, low=0.5, volume=10.0, value=15.0, available_time=DAY)], ingest_run_id="r9")
        seen = DailyBarsReader(tmp_path).read_range(["2330.TW", "2317.TW"], DAY, DAY, columns=COLS)
        assert [seen[s][0]["close"] for s in ("2330.TW", "2317.TW")] == [1.5, 1.5]
        assert seen["2330.TW"][0]["traded_value"] is None  # still the previous complete partition
        assert DailyBarsStore(tmp_path).verify_day(DAY)["verified"]
        DailyBarsStore(tmp_path).sweep_interrupted()
    assert len(before_rows) == 2


def test_lineage_keeps_source_endpoint_venue_and_bundle_once_per_run(tmp_path):
    store = DailyBarsStore(tmp_path)
    collector = {"source_id": "collector-tw-twse-price-history", "bundle_sha256": "ab" * 32}
    store.write_records([
        record("2330", DAY, 10.0, exchange="TWSE", upstream_endpoint="MI_INDEX", trading_status="traded", collector=collector),
        SourceRecord(source_id="s-1101", connector_id="c", source_type="market", title="t", content_ref="r",
                     metadata={"symbol": "1101", "trade_date": DAY, "market": "TW", "exchange": "TWSE", "upstream_endpoint": "MI_INDEX",
                               "trading_status": "not_traded", "collector": collector}),
    ], ingest_run_id="run-a", default_market="TW")
    lineage = json.loads((tmp_path / "lineage" / f"date={DAY}.json").read_text())
    caps = lineage["runs"]["run-a"]["captures"]
    assert len(caps) == 1  # one per capture fact, not per row; the ids outside the collector form are listed exactly
    assert caps[0]["row_source_ids"] == ["s-1101", "s-2330"]
    assert {c["venue"] for c in caps} == {"TWSE"} and {c["upstream_endpoint"] for c in caps} == {"MI_INDEX"}
    assert {c["collector_source_id"] for c in caps} == {"collector-tw-twse-price-history"}
    assert {c["bundle_sha12"] for c in caps} == {"ab" * 6} and all(c["status_known"] for c in caps)


def test_budget_bytes_at_the_measured_listing_size_and_bytes_per_row(tmp_path):
    """About 53,000 listed symbols (2,075 shares and ETFs, 50,883 warrants) in 500 record batches, with the three
    new columns filled as the hosted shape fills them: the day and lineage limits of the amended section 6."""
    store = DailyBarsStore(tmp_path)
    n, warrants = 52_958, 50_883
    rows = make_rows(n, warrants=warrants)
    for i, row in enumerate(rows):
        row["traded_value"] = float(row["close"] * row["volume"])
        row["available_time"] = datetime(2026, 11, 13, 6, 30, tzinfo=timezone.utc)
        row["trading_status"] = "traded"
        row["content_hash"] = dbs._row_hash(row)
    for i in range(0, n, 500):
        store.write_day(DAY, rows[i:i + 500], ingest_run_id=f"run-{i // 500}", connector_id="c")
    manifest = store.read_manifest(DAY)
    assert manifest["row_count"] == n
    assert manifest["bytes"] <= dbs.DAILY_BARS_DAY_TARGET_BYTES, manifest["bytes"]
    assert manifest["bytes"] / n <= 75, manifest["bytes"] / n  # the design estimate per row
    lineage_bytes = (tmp_path / "lineage" / f"date={DAY}.json").stat().st_size
    assert lineage_bytes <= dbs.LINEAGE_DAY_TARGET_BYTES, lineage_bytes
    assert store.enforce_budget()["alarms"] == []
    for name, value in (("DAILY_BARS_DAY_TARGET_BYTES", 4_000_000), ("DAILY_BARS_DAY_ALARM_BYTES", 6_000_000),
                        ("DAILY_BARS_TOTAL_CEILING_BYTES", 2_500_000_000), ("LINEAGE_DAY_TARGET_BYTES", 400_000),
                        ("LINEAGE_DAY_ALARM_BYTES", 600_000), ("LINEAGE_TOTAL_CEILING_BYTES", 200_000_000)):
        assert getattr(dbs, name) == value


def test_a_day_over_the_limit_is_refused_by_enforce_budget(tmp_path, monkeypatch):
    store = DailyBarsStore(tmp_path)
    store.write_day(DAY, make_rows(3000), ingest_run_id="r")
    size = store.read_manifest(DAY)["bytes"]
    monkeypatch.setattr(dbs, "DAILY_BARS_DAY_ALARM_BYTES", size - 1)
    with pytest.raises(DailyBarsBudgetExceeded):
        store.enforce_budget()


# -- SOURCE-DAILY-BARS-LINEAGE-TWSE-CAPTURE-GAP-20261129 -----------------------------------------------------------
def _venue_record(symbol: str, venue: str, close: float, volume: float = 100.0):
    collector_id, endpoint = {"TWSE": ("collector-tw-twse-price-history", "MI_INDEX"),
                              "TPEx": ("collector-tw-tpex-price-history", "dailyQuotes")}[venue]
    return record(symbol, DAY, close, exchange=venue.upper(), upstream_endpoint=endpoint, volume=volume,
                  collector={"source_id": collector_id, "bundle_sha256": "cd" * 32})


def test_repair_venue_captures_adds_missing_bars_and_capture_without_changing_stored_values(tmp_path):
    store = DailyBarsStore(tmp_path)
    store.write_records([_venue_record("6488", "TPEx", 500.0), _venue_record("2330", "TPEx", 9.0, volume=7.0)],
                        ingest_run_id="ingest-tpex", default_market="TW")
    stored = {k: dict(v) for k, v in store._read_day_rows(store.read_manifest(DAY)).items()}
    rows, _, _ = store.extract_rows([_venue_record("2330", "TWSE", 9.0, volume=999.0), _venue_record("1101", "TWSE", 40.0)],
                                    ingest_run_id="x", default_market="TW")
    assert store.lineage_venues(DAY) == {"TPEx"}
    out = store.repair_venue_captures(DAY, rows, ingest_run_id=f"capture-repair-{DAY}")
    assert out["added_rows"] == 1 and out["kept_existing"] == 1 and out["venues_recorded"] == ["TWSE"] and out["written"]
    after = store._read_day_rows(store.read_manifest(DAY))
    for key, row in stored.items():
        assert after[key] == row  # every stored row is byte for byte what it was
    assert store.lineage_venues(DAY) == {"TWSE", "TPEx"} and store.verify_day(DAY)["verified"]
    again = store.repair_venue_captures(DAY, rows, ingest_run_id=f"capture-repair-{DAY}")
    assert again["written"] is False and again["added_rows"] == 0  # idempotent


def test_repair_venue_captures_does_not_record_a_capture_that_has_no_bars_to_add(tmp_path):
    store = DailyBarsStore(tmp_path)
    store.write_records([_venue_record("2330", "TPEx", 9.0)], ingest_run_id="ingest-tpex", default_market="TW")
    rows, _, _ = store.extract_rows([_venue_record("2330", "TWSE", 9.0)], ingest_run_id="x", default_market="TW")
    manifest = store.read_manifest(DAY)
    out = store.repair_venue_captures(DAY, rows, ingest_run_id="capture-repair")
    assert out["written"] is False and out["venues_unrecorded"] == ["TWSE"] and store.read_manifest(DAY) == manifest
    assert store.lineage_venues(DAY) == {"TPEx"}


# -- SOURCE-DAILY-BARS-LINEAGE-CAPTURE-DEDUP-20261130 ----------------------------------------------------------
_COLLECTORS = {"TWSE": ("collector-tw-twse-price-history", "MI_INDEX"), "TPEx": ("collector-tw-tpex-price-history", "dailyQuotes")}


def _real_record(symbol: str, venue: str, bundle: str = "cd", status: str | None = None):
    """A record as the collector connector mints it: ``collector:<collector id>:<item>:<sha12>`` is the source id."""
    cid, endpoint = _COLLECTORS[venue]
    meta = {"symbol": symbol, "close": 10.0, "market": "TW", "dataset": "tw_price_daily", "trade_date": DAY,
            "exchange": venue.upper(), "upstream_endpoint": endpoint, "volume": 100.0,
            "collector": {"source_id": cid, "bundle_sha256": bundle * 32}}
    if status:
        meta["trading_status"] = status
    return SourceRecord(source_id=f"collector:{cid}:{symbol}.{venue}:{'0123456789ab'}", connector_id="c", source_type="market",
                        title="t", content_ref=f"ref-{symbol}", metadata=meta)


def _lineage(tmp_path):
    return json.loads((tmp_path / "lineage" / f"date={DAY}.json").read_text())


def test_shared_capture_facts_scale_with_runs_not_rows_for_the_two_bundle_day(tmp_path):
    """The measured hosted shape (2026-11-30): two collector bundles, 60 ingest runs, ~15,000 capture rows."""
    store = DailyBarsStore(tmp_path)
    n = 0
    for run in range(60):
        batch = []
        for _ in range(125):
            batch.append(_real_record(f"{1000 + n:04d}", "TWSE", status="traded"))
            batch.append(_real_record(f"{9000 + n:04d}", "TPEx", status="traded"))
            n += 1
        store.write_records(batch, ingest_run_id=f"run-{run}", default_market="TW")
    doc = _lineage(tmp_path)
    caps = [c for run in doc["runs"].values() for c in run["captures"]]
    assert len(doc["runs"]) == 60 and len(caps) == 120  # two per run, however many rows the run carried
    assert all("row_source_id" not in c and "row_source_ids" not in c for c in caps)
    size = (tmp_path / "lineage" / f"date={DAY}.json").stat().st_size
    assert size <= dbs.LINEAGE_DAY_TARGET_BYTES, size
    assert store.lineage_venues(DAY) == {"TWSE", "TPEx"}


def test_overlapping_ingest_of_the_same_run_keeps_one_entry_per_capture(tmp_path):
    store = DailyBarsStore(tmp_path)
    store.write_records([_real_record("1101", "TWSE"), _real_record("6488", "TPEx")], ingest_run_id="r", default_market="TW")
    store.write_records([_real_record("1102", "TWSE", status="traded"), _real_record("6488", "TPEx")], ingest_run_id="r", default_market="TW")
    caps = _lineage(tmp_path)["runs"]["r"]["captures"]
    assert sorted(c["venue"] for c in caps) == ["TPEx", "TWSE"]
    twse = next(c for c in caps if c["venue"] == "TWSE")
    assert twse["status_known"] is True and twse["row_source_prefix"] == "collector:collector-tw-twse-price-history:"


def test_legacy_per_row_captures_stay_readable_and_fold_on_the_next_write(tmp_path):
    store = DailyBarsStore(tmp_path)
    store.write_records([_real_record("1101", "TWSE")], ingest_run_id="r", default_market="TW")
    path = tmp_path / "lineage" / f"date={DAY}.json"
    doc = _lineage(tmp_path)
    cid = _COLLECTORS["TWSE"][0]
    base = {k: v for k, v in doc["runs"]["r"]["captures"][0].items() if not k.startswith("row_source")}
    doc["runs"]["r"]["captures"] = [{**base, "row_source_id": f"collector:{cid}:{i}:x"} for i in range(5)] + [
        {**base, "row_source_id": f"collector:{cid}:1101.TWSE:0123456789ab"}]
    path.write_text(json.dumps(doc))
    assert store.lineage_venues(DAY) == {"TWSE"}
    store.write_records([_real_record("1102", "TWSE")], ingest_run_id="r2", default_market="TW")
    folded = _lineage(tmp_path)["runs"]["r"]["captures"]
    assert len(folded) == 1 and folded[0]["row_source_prefix"] == f"collector:{cid}:" and "row_source_id" not in folded[0]


def test_uncommitted_generation_capture_is_not_counted(tmp_path):
    store = DailyBarsStore(tmp_path)
    store.write_records([_real_record("1101", "TWSE")], ingest_run_id="r", default_market="TW")
    path = tmp_path / "lineage" / f"date={DAY}.json"
    doc = _lineage(tmp_path)
    doc["runs"]["partial"] = {"connector_id": "c", "observed_at": None, "captures": [
        {"venue": "TPEx", "collector_source_id": _COLLECTORS["TPEx"][0], "upstream_endpoint": "dailyQuotes",
         "bundle_sha12": "cd" * 6, "status_known": False, "row_source_prefix": f"collector:{_COLLECTORS['TPEx'][0]}:"}]}
    path.write_text(json.dumps(doc))  # lineage written, manifest swap never happened
    assert store.lineage_venues(DAY) == {"TWSE"}


def test_removing_a_row_keeps_the_capture_while_other_captured_rows_remain(tmp_path):
    store = DailyBarsStore(tmp_path)
    store.write_records([_real_record("1101", "TWSE"), _real_record("1102", "TWSE"), _real_record("6488", "TPEx")],
                        ingest_run_id="r", default_market="TW")
    store.remove_rows(DAY, lambda row: row["symbol"].startswith("1101"))
    assert store.lineage_venues(DAY) == {"TWSE", "TPEx"}
    store.remove_rows(DAY, lambda row: row["symbol"].startswith("6488"))
    # the removed row's evidence stays one generation (it backs the committed generation until the swap); reads only count committed rows
    assert store.lineage_venues(DAY) == {"TWSE"}
    store.write_records([_real_record("1103", "TWSE")], ingest_run_id="r2", default_market="TW")
    caps = _lineage(tmp_path)["runs"]["r"]["captures"]
    assert [c["venue"] for c in caps] == ["TWSE"] and store.lineage_venues(DAY) == {"TWSE"}


def _bundle_ids(tmp_path, run="r"):
    """bundle_sha12 -> row source ids the stored captures of the run attribute to that bundle (committed rows only)."""
    store = DailyBarsStore(tmp_path)
    committed = store._committed_ids(DAY)[run]
    held = {c["bundle_sha12"]: {s for s in committed if dbs.capture_row_matcher(c)(s)}
            for c in _lineage(tmp_path)["runs"][run]["captures"]}
    return {k: v for k, v in held.items() if v}  # an entry with no committed row backing counts for nothing (it ages out)


def test_two_bundles_of_one_collector_keep_exact_per_capture_membership(tmp_path):
    store = DailyBarsStore(tmp_path)
    a, b = _real_record("1101", "TWSE", bundle="aa"), _real_record("1102", "TWSE", bundle="bb")
    store.write_records([a, b], ingest_run_id="r", default_market="TW")
    assert _bundle_ids(tmp_path) == {"aa" * 6: {a.source_id}, "bb" * 6: {b.source_id}}
    store.remove_rows(DAY, lambda row: row["symbol"].startswith("1101"))
    assert _bundle_ids(tmp_path) == {"bb" * 6: {b.source_id}}
    # a later overlapping write of the same run under yet another bundle leaves the earlier attribution intact
    c3 = _real_record("1103", "TWSE", bundle="cc")
    store.write_records([c3], ingest_run_id="r", default_market="TW")
    assert _bundle_ids(tmp_path) == {"bb" * 6: {b.source_id}, "cc" * 6: {c3.source_id}}


def test_same_run_replacement_interrupted_before_manifest_keeps_committed_generation_evidence(tmp_path):
    store = DailyBarsStore(tmp_path)
    old = _real_record("1101", "TWSE", bundle="aa")
    store.write_records([old], ingest_run_id="r", default_market="TW")
    assert store.lineage_venues(DAY) == {"TWSE"}
    new = _real_record("1101", "TWSE", bundle="bb")
    new = SourceRecord(source_id=new.source_id.replace("0123456789ab", "ba9876543210"), connector_id="c", source_type="market",
                       title="t", content_ref="ref-1101", metadata={**new.metadata, "close": 11.0})
    for step in ("after_lineage", "before_manifest_rename"):
        killed = DailyBarsStore(tmp_path, fault=lambda s, step=step: (_ for _ in ()).throw(KeyboardInterrupt()) if s == step else None)
        with pytest.raises(KeyboardInterrupt):
            killed.write_records([new], ingest_run_id="r", default_market="TW")
        assert store.lineage_venues(DAY) == {"TWSE"}
        assert _bundle_ids(tmp_path).get("aa" * 6) == {old.source_id}
    store.write_records([new], ingest_run_id="r", default_market="TW")
    assert store.lineage_venues(DAY) == {"TWSE"} and _bundle_ids(tmp_path) == {"bb" * 6: {new.source_id}}


def _feed_venues(tmp_path):
    from services.source_ingestion import candidate_pool_market_feed as feed
    return {venue for (_, venue) in feed._read_captures_from_daily_bars(tmp_path, [DAY])}


def _kill_at(step):
    def fault(s):
        if s == step:
            raise KeyboardInterrupt()
    return fault


def test_an_uncaptured_row_is_not_claimed_by_another_rows_capture(tmp_path):
    """Review R1: one capture fact must not stand for every committed row under the collector prefix."""
    store = DailyBarsStore(tmp_path)
    bare = _real_record("1102", "TWSE", "bb")
    del bare.metadata["upstream_endpoint"]  # accepted row, no capture fact
    store.write_records([_real_record("1101", "TWSE", "aa"), bare], ingest_run_id="r", default_market="TW")
    cap = _lineage(tmp_path)["runs"]["r"]["captures"][0]
    assert "row_source_prefix" not in cap and len(cap["row_source_ids"]) == 1
    store.remove_rows(DAY, lambda row: row["symbol"].startswith("1101"))
    assert store.lineage_venues(DAY) == set()
    store.write_records([_real_record("1103", "TWSE", "aa")], ingest_run_id="r", default_market="TW")
    store.remove_rows(DAY, lambda row: row["symbol"].startswith("1103"))
    assert store.lineage_venues(DAY) == set()


def test_attestation_reader_counts_only_committed_captures(tmp_path):
    """Review R2: the survivorship capture reader agrees with lineage_venues after removals and interrupted runs."""
    store = DailyBarsStore(tmp_path)
    store.write_records([_real_record("1101", "TWSE", status="traded"), _real_record("6488", "TPEx", status="traded")],
                        ingest_run_id="r", default_market="TW")
    assert _feed_venues(tmp_path) == store.lineage_venues(DAY) == {"TWSE", "TPEx"}
    store.remove_rows(DAY, lambda row: row["symbol"].startswith("1101"))
    assert _feed_venues(tmp_path) == store.lineage_venues(DAY) == {"TPEx"}

    other = tmp_path / "other"
    DailyBarsStore(other).write_records([_real_record("1101", "TWSE", status="traded")], ingest_run_id="r1", default_market="TW")
    with pytest.raises(KeyboardInterrupt):
        DailyBarsStore(other, fault=_kill_at("after_lineage")).write_records(
            [_real_record("6488", "TPEx", status="traded")], ingest_run_id="r2", default_market="TW")
    assert DailyBarsStore(other).lineage_venues(DAY) == {"TWSE"}
    from services.source_ingestion import candidate_pool_market_feed as feed
    assert {v for (_, v) in feed._read_captures_from_daily_bars(other, [DAY])} == {"TWSE"}


def test_interrupted_replacement_keeps_the_committed_generations_run_facts(tmp_path):
    """Review R3: the old run stays in lineage until the manifest swap publishes its replacement."""
    store = DailyBarsStore(tmp_path)
    store.write_records([_real_record("1101", "TWSE", "aa")], ingest_run_id="old", default_market="TW")
    changed = _real_record("1101", "TWSE", "bb")
    changed.metadata["close"] = 11.0
    with pytest.raises(KeyboardInterrupt):
        DailyBarsStore(tmp_path, fault=_kill_at("after_lineage")).write_records([changed], ingest_run_id="new", default_market="TW")
    assert DailyBarsStore(tmp_path).lineage_venues(DAY) == {"TWSE"}
    assert _feed_venues(tmp_path) == {"TWSE"}


def test_same_run_second_venue_interrupted_after_lineage_is_not_attested(tmp_path):
    """Review R1: a capture of a committed run is admitted only when a committed row of that source carries it."""
    store = DailyBarsStore(tmp_path)
    store.write_records([_real_record("1101", "TWSE", status="traded")], ingest_run_id="r", default_market="TW")
    with pytest.raises(KeyboardInterrupt):
        DailyBarsStore(tmp_path, fault=_kill_at("after_lineage")).write_records(
            [_real_record("6488", "TPEx", status="traded")], ingest_run_id="r", default_market="TW")
    assert store.lineage_venues(DAY) == {"TWSE"}
    assert _feed_venues(tmp_path) == {"TWSE"}
    store.write_records([_real_record("6488", "TPEx", status="traded")], ingest_run_id="r", default_market="TW")
    assert _feed_venues(tmp_path) == store.lineage_venues(DAY) == {"TWSE", "TPEx"}


def test_same_run_removal_interrupted_after_manifest_rename_is_not_attested(tmp_path):
    store = DailyBarsStore(tmp_path)
    store.write_records([_real_record("1101", "TWSE", status="traded"), _real_record("6488", "TPEx", status="traded")],
                        ingest_run_id="r", default_market="TW")
    with pytest.raises(KeyboardInterrupt):
        DailyBarsStore(tmp_path, fault=_kill_at("after_manifest_rename")).remove_rows(
            DAY, lambda row: row["symbol"].startswith("1101"))
    assert store.lineage_venues(DAY) == {"TPEx"}
    assert _feed_venues(tmp_path) == {"TPEx"}


def test_retained_manifest_without_lineage_refs_still_reads_captures(tmp_path):
    store = DailyBarsStore(tmp_path)
    store.write_records([_real_record("1101", "TWSE", status="traded")], ingest_run_id="r", default_market="TW")
    path = store._manifest_path(DAY)
    manifest = json.loads(path.read_text())
    manifest.pop("lineage_refs", None)
    path.write_text(json.dumps(manifest))
    assert _feed_venues(tmp_path) == {"TWSE"}


def _strip_manifest(store, *fields):
    path = store._manifest_path(DAY)
    manifest = json.loads(path.read_text())
    for field in fields:
        manifest.pop(field, None)
    path.write_text(json.dumps(manifest))


def test_legacy_manifest_without_both_fields_is_upgraded_before_an_interrupted_same_run_write(tmp_path):
    """Review R1: neither lineage_refs nor lineage_captures; a same-run TPEx write killed after lineage stays unattested."""
    store = DailyBarsStore(tmp_path)
    old = _real_record("1101", "TWSE", status="traded")
    store.write_records([old], ingest_run_id="r", default_market="TW")
    _strip_manifest(store, "lineage_refs", "lineage_captures")
    path = store.lineage_dir / f"date={DAY}.json"
    lineage = json.loads(path.read_text())
    cap = lineage["runs"]["r"]["captures"][0]
    cap.pop("row_source_prefix", None)
    cap["row_source_id"] = old.source_id  # the legacy per-row capture form
    path.write_text(json.dumps(lineage))
    assert _feed_venues(tmp_path) == {"TWSE"}  # retained evidence still reads
    with pytest.raises(KeyboardInterrupt):
        DailyBarsStore(tmp_path, fault=_kill_at("after_lineage")).write_records(
            [_real_record("6488", "TPEx", status="traded")], ingest_run_id="r", default_market="TW")
    assert store.lineage_venues(DAY) == {"TWSE"}
    assert _feed_venues(tmp_path) == {"TWSE"}


def _feed_captures(tmp_path):
    from services.source_ingestion import candidate_pool_market_feed as feed
    return feed._read_captures_from_daily_bars(tmp_path, [DAY], include_symbols=False)


def test_uncommitted_row_status_does_not_upgrade_a_committed_unknown_capture(tmp_path):
    """Review R2: status_known follows the committed rows, not an interrupted write's lineage."""
    store = DailyBarsStore(tmp_path)
    store.write_records([_real_record("1101", "TWSE")], ingest_run_id="r", default_market="TW")
    before = _feed_captures(tmp_path)
    assert "non_traded" not in before[(DAY, "TWSE")]
    with pytest.raises(KeyboardInterrupt):
        DailyBarsStore(tmp_path, fault=_kill_at("after_lineage")).write_records(
            [_real_record("1102", "TWSE", status="traded")], ingest_run_id="r", default_market="TW")
    assert _feed_captures(tmp_path) == before


def test_removing_the_only_row_with_a_status_makes_the_capture_status_unknown(tmp_path):
    store = DailyBarsStore(tmp_path)
    store.write_records([_real_record("1101", "TWSE"), _real_record("1102", "TWSE", status="traded")],
                        ingest_run_id="r", default_market="TW")
    assert "non_traded" in _feed_captures(tmp_path)[(DAY, "TWSE")]
    store.remove_rows(DAY, lambda row: row["symbol"].startswith("1102"))
    assert "non_traded" not in _feed_captures(tmp_path)[(DAY, "TWSE")]

from services.source_ingestion.candidate_pool_market_feed import _read_captures_from_daily_bars as _feed_read  # noqa: E402

def test_chained_failure_interrupted_capture_is_not_adopted_by_later_uncaptured_row(tmp_path):
    store = DailyBarsStore(tmp_path)
    store.write_records([_real_record('1101', 'TWSE', status='traded')], ingest_run_id='r', default_market='TW')
    with pytest.raises(KeyboardInterrupt):
        DailyBarsStore(tmp_path, fault=_kill_at('after_lineage')).write_records(
            [_real_record('6488', 'TPEx', bundle='bb', status='traded'),
             _real_record('6489', 'TPEx', bundle='cc', status='traded')], ingest_run_id='r', default_market='TW')
    assert store.lineage_venues(DAY) == {'TWSE'}
    bare = _real_record('6488', 'TPEx', bundle='bb', status='traded')
    del bare.metadata['upstream_endpoint']
    store.write_records([bare], ingest_run_id='r', default_market='TW')
    actual = _feed_read(tmp_path, [DAY])
    assert store.lineage_venues(DAY) == {v for _, v in actual} == {'TWSE'}, actual


def test_chained_failure_failed_bundle_digest_does_not_survive_next_successful_write(tmp_path):
    store = DailyBarsStore(tmp_path)
    store.write_records([_real_record('6488', 'TPEx', bundle='cc', status='traded')], ingest_run_id='r', default_market='TW')
    with pytest.raises(KeyboardInterrupt):
        DailyBarsStore(tmp_path, fault=_kill_at('after_lineage')).write_records(
            [_real_record('6488', 'TPEx', bundle='aa', status='traded'),
             _real_record('6489', 'TPEx', bundle='aa', status='traded')], ingest_run_id='r', default_market='TW')
    assert {c['bundle_sha12'] for c in store.read_manifest(DAY)['lineage_captures']['r']} == {'cc' * 6}
    store.write_records([_real_record('1101', 'TWSE', status='traded')], ingest_run_id='later', default_market='TW')
    actual = _feed_read(tmp_path, [DAY], include_symbols=False)
    assert actual[(DAY, 'TPEx')]['ref'].endswith('#' + 'cc' * 6), actual


@pytest.mark.parametrize("step", ["after_lineage", "before_manifest_rename"])
def test_first_generation_failure_does_not_authorize_later_uncaptured_row(tmp_path, step):
    with pytest.raises(KeyboardInterrupt):
        DailyBarsStore(tmp_path, fault=_kill_at(step)).write_records(
            [_real_record("6488", "TPEx", bundle="aa", status="traded"),
             _real_record("6489", "TPEx", bundle="bb", status="traded")],
            ingest_run_id="r", default_market="TW")
    store = DailyBarsStore(tmp_path)
    assert store.read_manifest(DAY) is None
    bare = _real_record("6488", "TPEx", bundle="aa", status="traded")
    del bare.metadata["upstream_endpoint"]
    rows, _, _ = store.extract_rows([bare], ingest_run_id="r", default_market="TW")
    assert not rows[0].get("_capture")
    store.write_records([bare], ingest_run_id="r", default_market="TW")
    assert store.read_manifest(DAY)["lineage_captures"] == {}
    assert store.lineage_venues(DAY) == set()
    assert _feed_read(tmp_path, [DAY], include_symbols=False) == {}


# -- SOURCE-DAILY-BARS-NULL-AVAILABLE-TIME-COMPLETION-20261204 --------------------------------------------------------

def test_complete_day_values_fills_null_available_time_and_protects_existing_and_conflicts(tmp_path):
    store = DailyBarsStore(tmp_path)
    store.write_records([
        record("2330", DAY, 100.0, open=99.0, high=101.0, low=98.0, volume=1000.0, value=100_000.0),
        record("2317", DAY, 200.0, open=199.0, high=201.0, low=198.0, volume=None, value=None,
               available_time=f"{DAY}T06:40:31Z"),
        record("2454", DAY, 300.0, open=299.0, high=301.0, low=298.0, volume=500.0, value=150_000.0),
        record("2603", DAY, 40.0, open=39.0, high=41.0, low=38.0, volume=200.0, value=8_000.0),
        SourceRecord(source_id="s-1102", connector_id="c", source_type="market", title="t", content_ref="r",
                     metadata={"symbol": "1102", "trade_date": DAY, "market": "TW", "trading_status": "not_traded"}),
    ], ingest_run_id="r1", default_market="TW")
    before = {r["symbol"]: dict(r) for r in store._read_day_rows(store.read_manifest(DAY)).values()}
    t_late = datetime(2026, 11, 13, 12, 17, 21, tzinfo=timezone.utc)
    out = store.complete_day_values(DAY, [
        # fills null available_time on priced row
        {"market": "TW", "symbol": "2330", "trade_date": DAY, "open": 99.0, "high": 101.0, "low": 98.0,
         "close": 100.0, "volume": 1000.0, "traded_value": 100_000.0, "available_time": t_late},
        # fills null volume/traded_value without overwriting non-null available_time or counting conflict
        {"market": "TW", "symbol": "2317", "trade_date": DAY, "open": 199.0, "high": 201.0, "low": 198.0,
         "close": 200.0, "volume": 500.0, "traded_value": 100_000.0, "available_time": t_late},
        # price conflict refused and counted
        {"market": "TW", "symbol": "2454", "trade_date": DAY, "open": 299.0, "high": 301.0, "low": 298.0,
         "close": 305.0, "volume": 500.0, "traded_value": 152_500.0, "available_time": t_late},
        # naive datetime or None is never invented
        {"market": "TW", "symbol": "2603", "trade_date": DAY, "open": 39.0, "high": 41.0, "low": 38.0,
         "close": 40.0, "volume": 200.0, "traded_value": 8_000.0, "available_time": datetime(2026, 11, 13, 12, 0)},
        # not_traded row is untouched
        {"market": "TW", "symbol": "1102", "trade_date": DAY, "open": None, "high": None, "low": None,
         "close": None, "volume": None, "traded_value": None, "available_time": t_late},
    ])
    assert out["filled_rows"] == 2 and out["conflicts"] == 1 and out["written"] is True
    after = {r["symbol"]: dict(r) for r in store._read_day_rows(store.read_manifest(DAY)).values()}
    assert after["2330"]["available_time"] == t_late
    assert after["2317"]["available_time"] == datetime(2026, 11, 13, 6, 40, 31, tzinfo=timezone.utc)
    assert (after["2317"]["volume"], after["2317"]["traded_value"]) == (500.0, 100_000.0)
    assert after["2454"]["available_time"] is None and after["2454"]["content_hash"] == before["2454"]["content_hash"]
    assert after["2603"]["available_time"] is None and after["2603"]["content_hash"] == before["2603"]["content_hash"]
    assert after["1102"]["available_time"] is None and after["1102"]["content_hash"] == before["1102"]["content_hash"]
    assert store.verify_day(DAY)["verified"] is True


def test_volume_health_reports_null_available_time_without_parquet_reads_or_alarm_changes(tmp_path, monkeypatch):
    from services.source_ingestion import daily_bars_store as dbs

    store = DailyBarsStore(tmp_path)
    for d in ("2026-11-13", "2026-11-14", "2026-11-15", "2026-11-16", "2026-11-17"):
        store.write_records([record("2330", d, 100.0, volume=10.0, value=1000.0)], ingest_run_id="r", default_market="TW")
    digests = {d: store.read_manifest(d)["content_digest"]
               for d in ("2026-11-13", "2026-11-14", "2026-11-15", "2026-11-16", "2026-11-17")}
    (tmp_path / "daily_bars_completion_state.json").write_text(json.dumps({
        "schema_version": "daily_bars_completion_state.v1",
        "days": {
            "2026-11-17": {"status": "complete", "digest": digests["2026-11-17"],
                           "traded_rows": 10, "no_value": 0, "no_available_time": 0},
            "2026-11-16": {"status": "source_has_no_values", "digest": digests["2026-11-16"],
                           "traded_rows": 100, "no_value": 0, "no_available_time": 88},
            "2026-11-15": {"status": "complete", "digest": digests["2026-11-15"],
                           "traded_rows": 10, "no_value": 0},  # old version: unexamined for field
            # 2026-11-14 not in state at all: also unexamined
            "2026-11-13": {"status": "complete", "digest": "stale-digest",
                           "traded_rows": 10, "no_value": 0, "no_available_time": 7},  # stale digest: unexamined
            "2020-01-01": {"status": "unretained", "digest": "orphan-digest",
                           "traded_rows": 5, "no_value": 5, "no_available_time": 5},  # not stored
        },
    }), encoding="utf-8")

    def fail_parquet(*args, **kwargs):
        raise AssertionError("volume_health must not read parquet files")

    monkeypatch.setattr(dbs, "_require_pyarrow", fail_parquet)
    monkeypatch.setattr(pq, "read_table", fail_parquet)
    monkeypatch.setattr(pq, "ParquetFile", fail_parquet)
    vh = store.volume_health()
    assert vh["stored_days"] == 5
    assert vh["examined_days"] == 4 and vh["unexamined_days"] == 1
    assert vh["null_available_time_rows"] == 88
    assert vh["null_available_time_days"] == ["2026-11-16"]
    assert vh["available_time_unexamined_days"] == 3
    assert store.health()["alarms"] == []

    # List of trade dates with null available_time is capped at 500 like `days` while the row total sums all days.
    many_dates = [f"2024-{(i // 28) + 1:02d}-{(i % 28) + 1:02d}" for i in range(300)] + [
        f"2025-{(i // 28) + 1:02d}-{(i % 28) + 1:02d}" for i in range(250)]
    monkeypatch.setattr(store, "read_manifest_dates", lambda: sorted(many_dates))
    monkeypatch.setattr(store, "read_manifest", lambda d: {"content_digest": f"digest-{d}"})
    (tmp_path / "daily_bars_completion_state.json").write_text(json.dumps({
        "schema_version": "daily_bars_completion_state.v1",
        "days": {d: {"status": "unretained", "digest": f"digest-{d}",
                     "traded_rows": 10, "no_value": 0, "no_available_time": 2}
                 for d in many_dates},
    }), encoding="utf-8")
    capped = store.volume_health()
    assert capped["null_available_time_rows"] == 550 * 2
    assert len(capped["null_available_time_days"]) == 500
    assert capped["null_available_time_days"][0] == max(many_dates)
    assert capped["available_time_unexamined_days"] == 0


def test_volume_health_marks_day_unexamined_after_normal_write_changes_manifest(tmp_path, monkeypatch):
    """P1 regression: ordinary write_records advancing manifest generation invalidates cached no_available_time
    until DailyBarsCompleter refreshes the day; volume_health checks manifest identity without parquet reads."""
    from services.source_ingestion import daily_bars_store as dbs
    from services.source_ingestion.daily_bars_completion import DailyBarsCompleter

    store = DailyBarsStore(tmp_path)
    completer = DailyBarsCompleter(store)
    # Generation 1: complete with zero null available_time.
    store.write_records(
        [record("2330", DAY, 1000.0, volume=1000.0, value=1_000_000.0, available_time=f"{DAY}T06:40:31Z")],
        ingest_run_id="r1", default_market="TW",
    )
    assert store.read_manifest(DAY)["generation"] == 1
    first = completer.run(capture_repair=False)
    assert first["examined_days"] == 1 and first["pending_days"] == 0
    vh1 = store.volume_health()
    assert vh1["null_available_time_rows"] == 0
    assert vh1["null_available_time_days"] == []
    assert vh1["available_time_unexamined_days"] == 0

    # Ordinary write_records appends priced 2317 with null available_time -> generation 2.
    store.write_records(
        [record("2317", DAY, 200.0, volume=500.0, value=100_000.0)],
        ingest_run_id="r2", default_market="TW",
    )
    assert store.read_manifest(DAY)["generation"] == 2
    assert completer.missing_values(DAY)["no_available_time"] == 1

    # Patch _require_pyarrow to fail: volume_health and health must not read parquet, and must report stale day unexamined.
    def fail_pyarrow(*args, **kwargs):
        raise AssertionError("volume_health must not require pyarrow or read parquet")

    with monkeypatch.context() as mp:
        mp.setattr(dbs, "_require_pyarrow", fail_pyarrow)
        vh2 = store.volume_health()
        full_health = store.health()
    assert vh2["null_available_time_rows"] == 0
    assert vh2["null_available_time_days"] == []
    assert vh2["available_time_unexamined_days"] == 1
    assert full_health["alarms"] == []

    # Refreshing completion records the generation-2 digest and surfaces the 1 null available_time row.
    refreshed = completer.run(capture_repair=False)
    assert refreshed["examined_days"] == 1 and refreshed["pending_days"] == 0
    with monkeypatch.context() as mp:
        mp.setattr(dbs, "_require_pyarrow", fail_pyarrow)
        vh3 = store.volume_health()
    assert vh3["null_available_time_rows"] == 1
    assert vh3["null_available_time_days"] == [DAY]
    assert vh3["available_time_unexamined_days"] == 0

    # Reverse stale transition: ordinary write_records supplies available_time on generation 3 -> stale 1 is not trusted.
    store.write_records(
        [record("2317", DAY, 200.0, volume=500.0, value=100_000.0, available_time=f"{DAY}T12:17:21Z")],
        ingest_run_id="r3", default_market="TW",
    )
    assert store.read_manifest(DAY)["generation"] == 3
    with monkeypatch.context() as mp:
        mp.setattr(dbs, "_require_pyarrow", fail_pyarrow)
        vh4 = store.volume_health()
    assert vh4["null_available_time_rows"] == 0
    assert vh4["null_available_time_days"] == []
    assert vh4["available_time_unexamined_days"] == 1

    final = completer.run(capture_repair=False)
    assert final["examined_days"] == 1 and final["pending_days"] == 0
    with monkeypatch.context() as mp:
        mp.setattr(dbs, "_require_pyarrow", fail_pyarrow)
        vh5 = store.volume_health()
    assert vh5["null_available_time_rows"] == 0
    assert vh5["null_available_time_days"] == []
    assert vh5["available_time_unexamined_days"] == 0


# -- SOURCE-SURVIVORSHIP-EVIDENCE-AT-WRITE-20261204 --------------------------------------------------------

def test_survivorship_evidence_stays_consistent_across_all_write_paths_and_detects_stale_digests(tmp_path):
    """Acceptance 1: write_day, complete_day_values, repair_venue_captures, remove_rows, and
    summarize_day_survivorship all keep manifest survivorship_evidence consistent and bound to content_digest."""
    from datetime import datetime, timezone

    store = DailyBarsStore(tmp_path)
    # 1. Collector intake (write_records -> write_day): TWSE traded + not_traded
    twse_traded = _real_record("2330", "TWSE", status="traded")
    twse_traded.metadata["volume"] = None
    twse_traded.metadata["value"] = None
    twse_idle = _real_record("2314", "TWSE", status="not_traded")
    twse_idle.metadata["close"] = None
    store.write_records([twse_traded, twse_idle], ingest_run_id="r-twse", default_market="TW")
    m1 = store.read_manifest(DAY)
    ev1 = dbs.valid_day_survivorship_evidence(m1, lineage_path=tmp_path / "lineage" / f"date={DAY}.json")
    assert ev1 is not None and ev1["content_digest"] == m1["content_digest"]
    assert ev1["captures"]["TWSE"]["status_known"] is True
    assert ev1["captures"]["TWSE"]["non_traded"] == ["2314.TWSE"]
    assert "TPEx" not in ev1["captures"]
    assert store.has_fresh_survivorship_evidence(DAY) is True

    # 2. Completion (complete_day_values): updates digest and keeps survivorship_evidence bound to the new digest
    out_comp = store.complete_day_values(DAY, [{
        "market": "TW", "symbol": "2330", "trade_date": DAY,
        "open": None, "high": None, "low": None, "close": 10.0,
        "volume": 100.0, "traded_value": 1000.0,
        "available_time": datetime(2026, 11, 13, 6, 40, tzinfo=timezone.utc),
    }])
    assert out_comp["written"] is True
    m2 = store.read_manifest(DAY)
    assert m2["content_digest"] != m1["content_digest"]
    ev2 = dbs.valid_day_survivorship_evidence(m2)
    assert ev2 is not None and ev2["content_digest"] == m2["content_digest"]
    assert ev2["captures"]["TWSE"]["non_traded"] == ["2314.TWSE"]

    # 3. Venue capture repair (repair_venue_captures): adds TPEx traded + not_traded and updates summary
    tpex_traded = _real_record("6488", "TPEx", status="traded")
    tpex_idle = _real_record("1788", "TPEx", status="not_traded")
    tpex_idle.metadata["close"] = None
    tpex_rows, _, _ = store.extract_rows([tpex_traded, tpex_idle], ingest_run_id="r-tpex", default_market="TW")
    out_rep = store.repair_venue_captures(DAY, tpex_rows, ingest_run_id="r-tpex")
    assert out_rep["written"] is True
    m3 = store.read_manifest(DAY)
    ev3 = dbs.valid_day_survivorship_evidence(m3)
    assert ev3 is not None and ev3["content_digest"] == m3["content_digest"]
    assert ev3["captures"]["TWSE"]["non_traded"] == ["2314.TWSE"]
    assert ev3["captures"]["TPEx"]["non_traded"] == ["1788.TPEx"]

    # 4. Retention row removal (remove_rows): removing 2314 updates non_traded cleanly
    out_rm = store.remove_rows(DAY, lambda r: r["symbol"] == "2314")
    assert out_rm["removed"] == 1
    m4 = store.read_manifest(DAY)
    ev4 = dbs.valid_day_survivorship_evidence(m4)
    assert ev4 is not None and ev4["content_digest"] == m4["content_digest"]
    assert ev4["captures"]["TWSE"]["non_traded"] == []
    assert ev4["captures"]["TPEx"]["non_traded"] == ["1788.TPEx"]

    # 5. Stale bound digest is refused (fail closed)
    stale = dict(m4)
    stale["content_digest"] = "stale-different-digest"
    assert dbs.valid_day_survivorship_evidence(stale) is None

    # 6. summarize_day_survivorship backfills a manifest lacking survivorship_evidence without changing generation/digest
    mp = tmp_path / "daily_bars" / "_manifest" / f"date={DAY}.json"
    stripped = dict(m4)
    stripped.pop("survivorship_evidence")
    mp.write_text(json.dumps(stripped), encoding="utf-8")
    assert store.has_fresh_survivorship_evidence(DAY) is False
    res_sum = store.summarize_day_survivorship(DAY)
    assert res_sum["written"] is True and res_sum["summary_bytes"] > 0
    m5 = store.read_manifest(DAY)
    assert m5["generation"] == m4["generation"] and m5["content_digest"] == m4["content_digest"]
    assert dbs.valid_day_survivorship_evidence(m5)["captures"] == ev4["captures"]
    assert store.summarize_day_survivorship(DAY)["written"] is False  # idempotent second call


# -- SOURCE-SURVIVORSHIP-AUX-DATASETS-KEYED-20261204 -------------------------------------------------------

def test_keyed_aux_datasets_write_time_summaries_coverage_and_stale_refusal(tmp_path):
    """AC1 & AC2: three auxiliary datasets in KEYED_DATASETS maintain digest-bound per-date summaries
    under the existing keyed lock, keep fetch coverage across advancing endDate without rewriting
    unchanged historical partitions, skip identical reruns, and refuse stale summaries."""
    import gzip

    for ds in ("tw_trading_suspension", "tw_trading_holidays", "tw_market_status_capture"):
        decl = dbs.KEYED_DATASETS[ds]
        assert decl.retention_days == 2555
        assert decl.day_budget_bytes and decl.readers

    # 1. tw_trading_suspension: advancing endDate keeps both ranges without rewriting unchanged historical day
    susp_store = dbs.KeyedDatasetStore(tmp_path, dbs.KEYED_DATASETS["tw_trading_suspension"])
    ep1 = "https://www.twse.com.tw/rwd/zh/afterTrading/TWTAWU?startDate=20260101&endDate=20261110&response=json"
    ep2 = "https://www.twse.com.tw/rwd/zh/afterTrading/TWTAWU?startDate=20260101&endDate=20261112&response=json"
    tpex_ep = "https://www.tpex.org.tw/www/zh-tw/bulletin/sprcHis?date=2026&cate=1&response=json"

    row_2314 = {
        "source_id": "s1", "connector_id": "collector-tw-trading-suspension", "dataset": "tw_trading_suspension",
        "metadata": {"dataset": "tw_trading_suspension", "normalized_row": {
            "dataset": "tw_trading_suspension", "venue": "TWSE", "symbol": "2314", "serial_no": 100,
            "trade_date": "2026-11-05", "date": "2026-11-05", "suspended_date": "2026-11-05",
            "resumed_date": "2026-11-06", "api_endpoint": ep1,
        }},
    }
    row_tpex = {
        "source_id": "s2", "connector_id": "collector-tw-trading-suspension", "dataset": "tw_trading_suspension",
        "metadata": {"dataset": "tw_trading_suspension", "normalized_row": {
            "dataset": "tw_trading_suspension", "venue": "TPEx", "symbol": "1788", "serial_no": 1,
            "trade_date": "2026-06-18", "date": "2026-06-18", "suspended_date": "2026-06-18",
            "resumed_date": "2026-06-22", "api_endpoint": tpex_ep,
        }},
    }
    out1 = susp_store.write_records([row_2314, row_tpex], ingest_run_id="r1")
    assert set(out1["partitions_written"]) == {"2026-06-18", "2026-11-05", "2026-11-10", "2026-12-31"}
    m_hist = susp_store.read_manifest("2026-11-05")
    s_hist = dbs.valid_keyed_survivorship_summary(m_hist, base_dir=susp_store.base)
    assert s_hist is not None and s_hist["events"]["TWSE"] == [["2314.TWSE", "2026-11-05", "2026-11-06"]]

    # Re-deliver identical records: zero partitions written, zero bytes changed
    before_mtimes = {p: p.stat().st_mtime_ns for p in susp_store.base.rglob("*") if p.is_file() and p.name != ".lock"}
    out_dup = susp_store.write_records([row_2314, row_tpex], ingest_run_id="r1-dup")
    assert out_dup["partitions_written"] == []
    assert {p: p.stat().st_mtime_ns for p in susp_store.base.rglob("*") if p.is_file() and p.name != ".lock"} == before_mtimes

    # Advance endDate + shift serial_no on unchanged event: historical 2026-11-05 is NOT rewritten,
    # only 2026-11-12 coverage partition is written, and BOTH ep1 and ep2 coverage ranges remain.
    row_2314_next = json.loads(json.dumps(row_2314))
    row_2314_next["metadata"]["normalized_row"]["api_endpoint"] = ep2
    row_2314_next["metadata"]["normalized_row"]["serial_no"] = 101
    out2 = susp_store.write_records([row_2314_next, row_tpex], ingest_run_id="r2")
    assert out2["partitions_written"] == ["2026-11-12"]
    assert "2026-11-05" in out2["partitions_unchanged"]
    m_cov1 = susp_store.read_manifest("2026-11-10")
    m_cov2 = susp_store.read_manifest("2026-11-12")
    assert dbs.valid_keyed_survivorship_summary(m_cov1, base_dir=susp_store.base)["windows"]["TWSE"] == [["2026-01-01", "2026-11-10", ep1]]
    assert dbs.valid_keyed_survivorship_summary(m_cov2, base_dir=susp_store.base)["windows"]["TWSE"] == [["2026-01-01", "2026-11-12", ep2]]

    # Updating resumed_date rewrites ONLY that 1 historical partition
    row_2314_upd = json.loads(json.dumps(row_2314_next))
    row_2314_upd["metadata"]["normalized_row"]["resumed_date"] = "2026-11-09"
    out3 = susp_store.write_records([row_2314_upd], ingest_run_id="r3")
    assert out3["partitions_written"] == ["2026-11-05"]
    s_upd = dbs.valid_keyed_survivorship_summary(susp_store.read_manifest("2026-11-05"), base_dir=susp_store.base)
    assert s_upd["events"]["TWSE"] == [["2314.TWSE", "2026-11-05", "2026-11-09"]]

    # Rewriting part-g*.jsonl.gz in place makes summary stale (refused by valid_keyed_survivorship_summary)
    m_before_tamper = susp_store.read_manifest("2026-11-05")
    part_path = susp_store.base / m_before_tamper["files"][0]["path"]
    raw_gz = part_path.read_bytes()
    part_path.write_bytes(gzip.compress(gzip.decompress(raw_gz) + b"\n", mtime=0))
    assert dbs.valid_keyed_survivorship_summary(m_before_tamper, base_dir=susp_store.base) is None

    # 2. tw_trading_holidays: multi-row TPEx date kept without collision + closed_days summary
    hol_store = dbs.KeyedDatasetStore(tmp_path, dbs.KEYED_DATASETS["tw_trading_holidays"])
    hol_ep_twse = "https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule?date=20260101&response=json"
    hol_ep_tpex = "https://www.tpex.org.tw/www/zh-tw/bulletin/tradingDate?date=2026&response=json"
    hol_rows = [
        {"source_id": "h1", "connector_id": "c", "dataset": "tw_trading_holidays", "metadata": {"normalized_row": {
            "dataset": "tw_trading_holidays", "venue": "TPEx", "trade_date": "2026-02-11", "date": "2026-02-11",
            "holiday_name": "農曆春節前股票交易系統最後交易日", "is_closed": False, "closed": False, "api_endpoint": hol_ep_tpex,
        }}},
        {"source_id": "h2", "connector_id": "c", "dataset": "tw_trading_holidays", "metadata": {"normalized_row": {
            "dataset": "tw_trading_holidays", "venue": "TPEx", "trade_date": "2026-02-11", "date": "2026-02-11",
            "holiday_name": "農曆春節前債券等殖成交系統最後交易日", "is_closed": False, "closed": False, "api_endpoint": hol_ep_tpex,
        }}},
        {"source_id": "h3", "connector_id": "c", "dataset": "tw_trading_holidays", "metadata": {"normalized_row": {
            "dataset": "tw_trading_holidays", "venue": "TWSE", "trade_date": "2026-09-25", "date": "2026-09-25",
            "holiday_name": "中秋節", "is_closed": True, "closed": True, "api_endpoint": hol_ep_twse,
        }}},
        {"source_id": "h4", "connector_id": "c", "dataset": "tw_trading_holidays", "metadata": {"normalized_row": {
            "dataset": "tw_trading_holidays", "venue": "TPEx", "trade_date": "2026-09-25", "date": "2026-09-25",
            "holiday_name": "中秋節", "is_closed": True, "closed": True, "api_endpoint": hol_ep_tpex,
        }}},
    ]
    hol_store.write_records(hol_rows, ingest_run_id="rh1")
    assert len(hol_store.records("2026-02-11")) == 2
    s_hol = dbs.valid_keyed_survivorship_summary(hol_store.read_manifest("2026-09-25"), base_dir=hol_store.base)
    assert set(s_hol["closed_days"]["2026-09-25"]) == {"TWSE", "TPEx"}

    # 3. tw_market_status_capture: status_known and no_data observations summary
    st_store = dbs.KeyedDatasetStore(tmp_path, dbs.KEYED_DATASETS["tw_market_status_capture"])
    sha = "a" * 64
    st_row = {
        "source_id": "st1", "connector_id": "collector-tw-twse-price-history", "dataset": "tw_market_status_capture",
        "metadata": {
            "dataset": "tw_market_status_capture", "available_time": "2026-11-15T09:00:00Z",
            "content_hash": f"sha256:{sha}",
            "collector": {"source_id": "collector-tw-twse-price-history", "bundle_sha256": "b" * 64, "bundle_status": "complete"},
            "normalized_row": {
                "schema_version": "tw_market_status_capture.v1", "dataset": "tw_market_status_capture",
                "trade_date": "2026-11-10", "date": "2026-11-10", "venue": "TWSE", "exchange": "TWSE",
                "upstream_endpoint": "MI_INDEX", "response_sha256": sha,
                "status_known": True, "no_data": False, "row_count": 10, "non_traded": ["2314"],
            },
        },
    }
    st_store.write_records([st_row], ingest_run_id="rst1")
    s_st = dbs.valid_keyed_survivorship_summary(st_store.read_manifest("2026-11-10"), base_dir=st_store.base)
    assert len(s_st["observations"]) == 1
    assert s_st["observations"][0]["status_known"] is True and s_st["observations"][0]["non_traded"] == ["2314"]


# SOURCE-DAILY-BARS-PUBLICATION-AVAILABLE-TIME-20261210: one rule for retained copies in every merge.
def test_old_and_new_collector_copies_merge_to_the_publication_time(tmp_path):
    from scripts.test_restamp_daily_bars_available_time import collector_line, dbs_record, stored, utc

    day = "2025-01-02"
    store = DailyBarsStore(tmp_path)
    old = collector_line("2330", day, 100.0)  # run file written before: available_time is the capture
    new = collector_line("2330", day, 100.0, new_format=True)
    for copies in ([old, new], [new, old], [old]):
        rows, rejected, _ = store.extract_rows(map(dbs_record, copies), ingest_run_id="r", default_market="TW")
        assert not rejected
        assert [r["available_time"] for r in rows] == [utc(f"{day}T06:30:00Z")]
    store.write_records([dbs_record(new)], ingest_run_id="r1", default_market="TW")
    assert store.write_records([dbs_record(old)], ingest_run_id="r2", default_market="TW")["days_written"] == []
    assert stored(store, day)["2330.TWSE"]["available_time"] == utc(f"{day}T06:30:00Z")
    assert store.counters["capture_time_without_publication"] == 0


@pytest.mark.parametrize("publication", [None, "2025-01-02", "2025-01-03T06:30:00Z", "2025-01-02T05:29:59Z",
                                         "2026-11-12T06:30:00Z", "not-a-time"])
def test_collector_copy_without_a_valid_publication_time_is_counted_and_left(tmp_path, publication):
    from scripts.test_restamp_daily_bars_available_time import CAPTURE, collector_line, dbs_record, utc

    store = DailyBarsStore(tmp_path)
    line = collector_line("2330", "2025-01-02", 100.0, publication=publication)
    rows, _, _ = store.extract_rows([dbs_record(line)], ingest_run_id="r", default_market="TW")
    assert rows[0]["available_time"] == utc(CAPTURE)
    assert store.counters["capture_time_without_publication"] == 1


def test_rows_of_other_sources_keep_their_available_time(tmp_path):
    from scripts.test_restamp_daily_bars_available_time import CAPTURE, collector_line, dbs_record, utc

    store = DailyBarsStore(tmp_path)
    line = collector_line("2330", "2025-01-02", 100.0)
    line["metadata"]["collector"]["source_id"] = "collector-other"
    rows, _, _ = store.extract_rows([dbs_record(line)], ingest_run_id="r", default_market="TW")
    assert rows[0]["available_time"] == utc(CAPTURE)
    assert store.counters["capture_time_without_publication"] == 0


# --- TPEX-INSTITUTIONAL-FLOW-HISTORY-20261222-DEV: symbol before market, key version, frozen old partitions ---
FLOW, MARGIN = "tw_institutional_flow", "tw_margin_short_balance"
VERSIONED = (FLOW, MARGIN)
OLD_SYMBOL_ALIASES = ("market", "symbol_canonical", "symbol", "stock_id", "code")


def _official_records(dataset: str, count: int = 5, day: str = "1151118", bump: int = 0):
    """TPEx rows through the real official normalizer (all ``market = TW``)."""
    from datetime import timedelta

    from services.source_ingestion.persona_source_reconciler import chip_profile_provider

    connector = {FLOW: "tw-official-tpex-institutional-flow", MARGIN: "tw-official-tpex-margin-balances"}[dataset]
    values = {FLOW: {"ForeignInvestorsIncludeMainlandAreaInvestors-TotalBuy": "10", "TotalDifference": str(7 + bump)},
              MARGIN: {"MarginPurchase": "1", "MarginPurchaseBalance": str(10 + bump)}}[dataset]
    payload = [{"Date": day, "SecuritiesCompanyCode": f"{3000 + i}", "CompanyName": f"T{i}", **values} for i in range(count)]
    fetched = datetime(2026, 11, 19, 18, 50, tzinfo=timezone(timedelta(hours=8)))
    return chip_profile_provider(connector).records_from_payload(dataset, "TPEx", payload, fetch_time=fetched, trace_id="t")


def _official(dataset: str, *args, **kw) -> list[dict]:
    """The same rows in the shape the keyed writer stores."""
    from services.source_ingestion.market_data_storage import _compact_keyed_record

    return [_compact_keyed_record(r, dataset) for r in _official_records(dataset, *args, **kw)]


def _legacy_store(root: Path, dataset: str) -> dbs.KeyedDatasetStore:
    """The writer as it was: ``market`` before the symbol and no key version in the manifest."""
    from dataclasses import replace

    decl = dbs.KEYED_DATASETS[dataset]
    return dbs.KeyedDatasetStore(root, replace(
        decl, key_aliases=(OLD_SYMBOL_ALIASES, *decl.key_aliases[1:]), key_fallback_aliases=(), key_version=None))


def _keyed(root: Path, dataset: str) -> dbs.KeyedDatasetStore:
    return dbs.KeyedDatasetStore(root, dbs.KEYED_DATASETS[dataset])


def _symbols(store: dbs.KeyedDatasetStore, partition: str) -> list[str]:
    return sorted(r["metadata"]["normalized_row"]["symbol"] for r in store.records(partition))


@pytest.mark.parametrize("dataset", VERSIONED)
def test_official_rows_of_one_market_keep_every_symbol(tmp_path, dataset):
    records = _official(dataset)
    assert {r["metadata"]["normalized_row"]["market"] for r in records} == {"TW"}
    store = _keyed(tmp_path / "new", dataset)
    store.write_records(records)
    assert _symbols(store, "2026-11-18") == ["3000", "3001", "3002", "3003", "3004"]
    legacy = _legacy_store(tmp_path / "old", dataset)  # the defect: the last row wins
    legacy.write_records(records)
    assert _symbols(legacy, "2026-11-18") == ["3004"]


def test_rows_with_an_investor_class_keep_every_symbol_and_class(tmp_path):
    records = []
    for base in _official(FLOW, 3):
        for cls in ("foreign", "trust"):
            row = {**base["metadata"]["normalized_row"], "investor_class": cls}
            records.append({**base, "metadata": {**base["metadata"], "normalized_row": row}})
    store, legacy = _keyed(tmp_path / "new", FLOW), _legacy_store(tmp_path / "old", FLOW)
    store.write_records(records)
    legacy.write_records(records)
    assert len(store.records("2026-11-18")) == 6 and len(legacy.records("2026-11-18")) == 2


@pytest.mark.parametrize("dataset", VERSIONED)
def test_symbol_in_any_source_beats_market_and_an_aggregate_row_stays_writable(tmp_path, dataset):
    store = _keyed(tmp_path, dataset)
    row = {"market": "TW", "date": DAY}

    def symbol_of(record):
        key, partition = store.key_of(record)
        assert partition == DAY
        return key[0]

    assert symbol_of({"metadata": {"symbol_canonical": "6488.TPEX", "normalized_row": row}}) == "6488.TPEX"
    assert symbol_of({"metadata": {"normalized_row": row, "raw_row": {"stock_id": "6488"}}}) == "6488"
    assert symbol_of({"metadata": {"normalized_row": row, "raw_row": {"SecuritiesCompanyCode": "6488"}}}) == "6488"
    # the compact record drops metadata.raw_row when normalized_row already holds the same one
    assert symbol_of({"metadata": {"normalized_row": {**row, "raw_row": {"證券代號": "6488"}}}}) == "6488"
    # a raw row never supplies the partition: an undated row stays rejected
    assert store.key_of({"metadata": {"normalized_row": {"market": "TW", "raw_row": {"date": "1151113"}}}}) is None
    aggregate = {"metadata": {"normalized_row": {**row, "total_net": 1}}}
    assert symbol_of(aggregate) == "TW"
    out = store.write_records([aggregate, {"metadata": {"normalized_row": {"date": DAY, "total_net": 2}}}])
    assert out["partitions_written"] == [DAY] and out["rejected_no_key"] == 0
    assert set(store.verify_partition(DAY)["keys"]) == {k + ("",) * (len(store.declaration.key_fields) - 2)
                                                        for k in (("TW", DAY), ("", DAY))}


def test_only_the_two_datasets_carry_a_key_version_and_other_keys_are_unchanged(tmp_path):
    assert {d for d, decl in dbs.KEYED_DATASETS.items() if decl.key_version or decl.key_fallback_aliases} == set(VERSIONED)
    for dataset in VERSIONED:
        store = _keyed(tmp_path, dataset)
        store.write_records(_official(dataset))
        assert store.read_manifest("2026-11-18")["key_version"] == dbs.KEYED_DATASETS[dataset].key_version
        assert store.verify_partition("2026-11-18")["verified"] is True
    other = _keyed(tmp_path, "tw_market_breadth_daily")  # ``market`` is the key there
    other.write_records([{"metadata": {"symbol": "X", "normalized_row": {"market": m, "date": DAY}}} for m in ("TWSE", "TPEx")])
    manifest = other.read_manifest(DAY)
    assert set(manifest) == {"schema_version", "dataset", "key_fields", "partition", "generation", "row_count", "bytes",
                             "files", "content_digest"}
    assert other.verify_partition(DAY)["keys"] == {("TWSE", DAY), ("TPEx", DAY)}


@pytest.mark.parametrize("dataset", VERSIONED)
def test_partition_without_the_marker_is_preserved_byte_for_byte_and_reported(tmp_path, dataset):
    _legacy_store(tmp_path, dataset).write_records(_official(dataset))
    store = _keyed(tmp_path, dataset)

    def frozen():
        return {p.relative_to(store.base).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns)
                for p in store.base.rglob("*2026-11-18*/*") if p.is_file()} | {
                    "manifest": store._manifest_path("2026-11-18").read_bytes()}

    before = frozen()
    assert len(before) == 2
    records = _official(dataset, bump=1) + _official(dataset, day="1151117") + _official(dataset, day="1151119")
    out = store.write_records(records)
    assert out["partitions_preserved"] == ["2026-11-18"] and out["partitions_preserved_count"] == 1
    assert out["partitions_written"] == ["2026-11-17", "2026-11-19"] and out["partitions_unchanged"] == []
    assert "2026-11-18" not in out["partition_refs"]  # nothing of this write is stored there
    assert store.counters["days_preserved"] == 1 and store.counters["days_written"] == 2
    assert len(store.records("2026-11-17")) == len(store.records("2026-11-19")) == 5
    assert frozen() == before
    verify = store.verify_partition("2026-11-18")
    assert (verify["verified"], verify["reason"], verify["keys"]) == (False, "key_version_mismatch", set())
    again = store.write_records(records)
    assert again["partitions_preserved"] == ["2026-11-18"] and len(again["partitions_unchanged"]) == 2
    assert frozen() == before


def test_a_damaged_old_partition_is_preserved_without_being_read(tmp_path):
    _legacy_store(tmp_path, MARGIN).write_records(_official(MARGIN))
    store = _keyed(tmp_path, MARGIN)
    part = next(store.base.glob("date=*/part-*"))
    part.write_bytes(b"damaged")
    assert store.write_records(_official(MARGIN))["partitions_preserved"] == ["2026-11-18"]
    assert part.read_bytes() == b"damaged"


@pytest.mark.parametrize("dataset", VERSIONED)
def test_storage_run_writes_run_files_when_the_old_partition_is_preserved(tmp_path, dataset, monkeypatch):
    from services.source_ingestion.connectors import SourceConnector
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter

    monkeypatch.delenv("PANTHEON_KEYED_DATASETS_WRITE", raising=False)
    _legacy_store(tmp_path, dataset).write_records(_official(dataset))
    writer = MarketDataStorageWriter(tmp_path)
    writer.write_run(result=SimpleNamespace(records=_official_records(dataset), run=SimpleNamespace(ingest_run_id="run-1")),
                     connector=SourceConnector(connector_id="c1", source_type="market", provider="t",
                                               license_scope="internal", metadata={}))
    assert writer.keyed_errors == {} and writer.keyed_counters["partitions_written"] == 0
    lines = (tmp_path / "normalized" / dataset / "date=2026-11-18" / "run-1.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 5


@pytest.mark.parametrize("dataset", VERSIONED)
def test_retention_still_deletes_a_preserved_partition(tmp_path, dataset):
    _legacy_store(tmp_path, dataset).write_records(_official(dataset))
    store = _keyed(tmp_path, dataset)
    out = store.delete_partition("2026-11-18")
    assert out["deleted"] is True and out["rows"] == 1 and store.partitions() == []
