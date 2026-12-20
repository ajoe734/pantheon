"""Offline tests for bounded pending-official recheck in ``run_post_close_session``."""

from __future__ import annotations

import gzip
import hashlib
import json
import subprocess
import sys
import threading
from datetime import datetime, timezone
from decimal import InvalidOperation
from pathlib import Path
from typing import Any, Mapping, Sequence

import pytest

from services.source_ingestion import daily_bars_reader, intraday_backfill, intraday_reconcile
from services.source_ingestion.connectors.base import SourceEvidenceError
from services.source_ingestion.connectors.finmind_taiwan import KBarHourlyBudget
from services.source_ingestion.daily_bars_store import DailyBarsStore
from services.source_ingestion.intraday_backfill import (
    DEFAULT_PENDING_RECHECK_MAX_SYMBOL_DAYS,
    DEFAULT_PENDING_RECHECK_TRADING_DAYS,
    MAX_PENDING_RECHECK_SYMBOL_DAYS,
    MAX_PENDING_RECHECK_TRADING_DAYS,
    _parse_taipei_session_minute,
    run_post_close_session,
)
from services.source_ingestion.intraday_reconcile import (
    OfficialDaily,
    load_config,
    read_record,
    read_reconciled_rows,
    readmit_after_refetch,
    reconcile_day,
    record_path,
    record_waiver,
)
from services.source_ingestion.intraday_store import IntradayStore, STATUS_ACCEPTED, STATUS_QUARANTINED
from services.source_ingestion.requirement_state import LatestMarketSnapshotStore
from services.source_ingestion.tests.test_intraday_backfill import FakeFetcher, GB
from services.source_ingestion.tests.test_intraday_reconcile import (
    _kbar_raw_rows,
    _setup_scheduled_intraday_app,
)

DAY1 = "2026-11-10"  # Tuesday
DAY2 = "2026-11-11"  # Wednesday
DAY3 = "2026-11-12"  # Thursday
FRI = "2026-11-06"
MON = "2026-11-09"
PRE_HOLIDAY = "2026-10-08"  # Thursday before governed holiday 2026-10-09
POST_HOLIDAY = "2026-10-12"  # Monday after governed holiday 2026-10-09

STD_VOLUME = 271 * 5 * 1000


class _DiskUsage:
    free = 100 * GB


class _CloseFetcher:
    """Fake KBar fetcher whose 271 bars match a chosen close/OHLC/volume per (symbol, day)."""

    def __init__(self, prices: Mapping[tuple[str, str], Mapping[str, float]] | None = None) -> None:
        self.prices = dict(prices or {})
        self.calls: list[tuple[str, str]] = []

    def fetch_kbar(self, symbol: str, session_date: str):
        self.calls.append((symbol, session_date))
        spec = self.prices.get((symbol, session_date), {})
        open_p = float(spec.get("open", 100.0))
        high_p = float(spec.get("high", open_p + 1.0))
        low_p = float(spec.get("low", open_p - 1.0))
        close_p = float(spec.get("close", open_p))
        vol_per_bar = int(spec.get("vol_per_bar", 5))
        rows = []
        for i in range(271):
            hh, mm = divmod(9 * 60 + i, 60)
            o = open_p if i == 0 else close_p
            c = close_p if i == 270 else open_p
            rows.append(
                {
                    "date": session_date,
                    "minute": f"{hh:02d}:{mm:02d}:00",
                    "stock_id": symbol,
                    "open": o,
                    "high": high_p,
                    "low": low_p,
                    "close": c,
                    "volume": vol_per_bar,
                }
            )
        return {"status": 200, "data": rows}, {"fetched_at": f"{session_date}T08:00:00Z"}


def _store(tmp_path: Path) -> IntradayStore:
    return IntradayStore(tmp_path, usage_fn=lambda _: _DiskUsage())


def _clock(iso: str):
    dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    return lambda: dt


def _write_run_file_lines(root: Path, partition_day: str, lines: Sequence[Mapping[str, Any]], *, name: str = "official.jsonl") -> None:
    part = root / "normalized" / "tw_price_daily" / f"date={partition_day}"
    part.mkdir(parents=True, exist_ok=True)
    with (part / name).open("a", encoding="utf-8") as handle:
        for line in lines:
            handle.write(json.dumps(line) + "\n")


def _write_official_rows(
    root: Path,
    day: str,
    rows: Sequence[Mapping[str, Any]],
    *,
    mode: str = "run_files",
    partition_day: str | None = None,
) -> None:
    if mode == "daily_bars":
        bars = []
        for idx, row in enumerate(rows):
            sym = str(row["symbol"])
            bar = {
                "symbol": sym,
                "market": str(row.get("market") or "TW"),
                "trade_date": str(row.get("date") or day),
                "open": float(row.get("open", 100.0)),
                "high": float(row.get("high", 101.0)),
                "low": float(row.get("low", 99.0)),
                "close": float(row.get("close", 100.0)),
                "volume": int(row.get("volume", STD_VOLUME)),
                "adjusted": False,
                "source_id": str(row.get("source_id") or "s"),
                "lineage_ref": str(row.get("lineage_ref") or f"run-{idx}"),
                "content_hash": str(row.get("content_hash") or f"{day}-{sym}-{idx}-{row.get('close', 100.0)}"),
            }
            if "available_time" in row and row["available_time"] is not None:
                raw_avail = row["available_time"]
                bar["available_time"] = (
                    datetime.fromisoformat(raw_avail.replace("Z", "+00:00")).astimezone(timezone.utc)
                    if isinstance(raw_avail, str)
                    else raw_avail
                )
            bars.append(bar)
        DailyBarsStore(root).write_day(day, bars, ingest_run_id=f"run-{day}")
        return
    lines = []
    for row in rows:
        body = {
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.0,
            "volume": STD_VOLUME,
            **dict(row),
            "date": str(row.get("date") or day),
        }
        lines.append({"metadata": {"body": json.dumps(body)}})
    _write_run_file_lines(root, partition_day or day, lines)


def _std_official(symbol: str, day: str, *, market: str | None = None, avail: str | None = None, **kw: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "symbol": symbol,
        "date": day,
        "open": 100.0,
        "high": 101.0,
        "low": 99.0,
        "close": 100.0,
        "volume": STD_VOLUME,
        "available_time": f"{day}T06:30:00Z" if avail is None else avail,
        **kw,
    }
    if market is not None:
        row["market"] = market
    return row


def _write_volume_component(root: Path, *, symbol: str, day: str, market: str, category: str, volume: int, available_time: str) -> None:
    d = root / "normalized" / "tw_price_daily_volume_components" / f"date={day}"
    d.mkdir(parents=True, exist_ok=True)
    body = {
        "symbol": symbol,
        "date": day,
        "market": market,
        "category": category,
        "volume": volume,
        "unit": "shares",
        "available_time": available_time,
    }
    with (d / "comp.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"metadata": {"body": json.dumps(body)}}) + "\n")


@pytest.mark.parametrize("mode", ["run_files", "daily_bars"])
def test_consecutive_two_days_rechecks_delayed_official_and_preserves_market_field(tmp_path, monkeypatch, mode):
    if mode == "daily_bars":
        pytest.importorskip("pyarrow")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", mode)
    store = _store(tmp_path / "intraday")
    off_root = tmp_path / "official"
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    fetcher = FakeFetcher()
    syms = ["2330", "6488", "2317"]

    # Day 1: official daily not arrived yet -> accepted & pending_official
    r1 = run_post_close_session(
        store=store,
        fetcher=fetcher,
        symbols=syms,
        session_date=DAY1,
        official_daily_root=off_root,
        budget=budget,
        clock=_clock(f"{DAY1}T08:00:00Z"),
    )
    assert r1.status == "pending_official"
    assert r1.official_daily_status == "unavailable"
    assert r1.reconciliation_outcomes == {s: "pending_official" for s in syms}
    assert r1.reconciliation_official_markets == {s: None for s in syms}
    assert fetcher.calls == [(s, DAY1) for s in syms]
    for s in syms:
        assert store.symbol_day_status(s, DAY1) == STATUS_ACCEPTED
        assert not store.quarantine_path(s, DAY1).exists()
        assert read_record(store, s, DAY1) is None
        assert read_reconciled_rows(store, s, DAY1) == []

    # Day 2: official daily arrives for BOTH Day 1 and Day 2
    for day in (DAY1, DAY2):
        _write_official_rows(
            off_root,
            day,
            [
                _std_official("2330.TWSE", day, market="TWSE"),
                _std_official("6488.TPEX", day, market="TPEX"),
                _std_official("2317.TW", day, market="TW"),
            ],
            mode=mode,
        )
    day2_now = f"{DAY2}T08:00:00Z"
    r2 = run_post_close_session(
        store=store,
        fetcher=fetcher,
        symbols=syms,
        session_date=DAY2,
        official_daily_root=off_root,
        budget=budget,
        clock=_clock(day2_now),
    )
    # Zero extra provider calls for Day 1
    assert fetcher.calls == [(s, DAY1) for s in syms] + [(s, DAY2) for s in syms]
    assert r2.status == "reconciled"
    assert r2.reconciliation_outcomes == {s: "pass" for s in syms}
    assert r2.reconciliation_official_markets == {"2330": "TWSE", "6488": "TPEX", "2317": None}

    pr = r2.pending_recheck
    assert pr["rechecked_days"] == [DAY1]
    assert pr["rechecked_symbol_days"] == 3
    assert pr["deferred_symbol_days"] == 0
    assert pr["cap_reached"] is False
    assert pr["outcome_counts"] == {"pass": 3}
    assert pr["outcomes_by_date"] == {DAY1: {s: "pass" for s in syms}}
    assert pr["official_markets_by_date"] == {DAY1: {"2330": "TWSE", "6488": "TPEX", "2317": None}}

    for s in syms:
        rec = read_record(store, s, DAY1)
        assert rec is not None and rec["outcome"] == "pass"
        assert rec["reconciled_at"] == day2_now
        assert rec["bar_availability_ts"] == day2_now
        assert len(read_reconciled_rows(store, s, DAY1)) == 271

    # Replay Day 2: 0 provider calls, 0 pending rechecks, byte-identical records
    before_bytes = {(s, d): record_path(store, s, d).read_bytes() for s in syms for d in (DAY1, DAY2)}
    r2_replay = run_post_close_session(
        store=store,
        fetcher=fetcher,
        symbols=syms,
        session_date=DAY2,
        official_daily_root=off_root,
        budget=budget,
        clock=_clock(f"{DAY2}T09:00:00Z"),
    )
    assert fetcher.calls == [(s, DAY1) for s in syms] + [(s, DAY2) for s in syms]
    assert r2_replay.pending_recheck["rechecked_days"] == []
    assert r2_replay.pending_recheck["rechecked_symbol_days"] == 0
    assert r2_replay.pending_recheck["candidate_symbol_days"] == 0
    for key, raw in before_bytes.items():
        assert record_path(store, key[0], key[1]).read_bytes() == raw


def test_day1_official_arrives_while_day2_remains_pending(tmp_path):
    store = _store(tmp_path / "intraday")
    off_root = tmp_path / "official"
    snap = LatestMarketSnapshotStore(tmp_path / "snap.jsonl")
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    fetcher = FakeFetcher()

    r1 = run_post_close_session(
        store=store, fetcher=fetcher, symbols=["2330"], session_date=DAY1,
        official_daily_root=off_root, snapshot_store=snap, budget=budget,
        clock=_clock(f"{DAY1}T08:00:00Z"),
    )
    assert r1.status == "pending_official" and snap.get("2330", "tw_price_1m") is None

    _write_official_rows(off_root, DAY1, [_std_official("2330.TWSE", DAY1, market="TWSE")])
    r2 = run_post_close_session(
        store=store, fetcher=fetcher, symbols=["2330"], session_date=DAY2,
        official_daily_root=off_root, snapshot_store=snap, budget=budget,
        clock=_clock(f"{DAY2}T08:00:00Z"),
    )
    # Day 2 itself is still pending_official, while Day 1 resolved and projected
    assert r2.status == "pending_official"
    assert r2.reconciliation_outcomes == {"2330": "pending_official"}
    assert r2.pending_recheck["rechecked_days"] == [DAY1]
    assert r2.pending_recheck["outcome_counts"] == {"pass": 1}
    assert r2.pending_recheck["official_markets_by_date"] == {DAY1: {"2330": "TWSE"}}
    assert r2.pending_recheck["projection"]["projected_symbol_days"] == 1
    assert len(read_reconciled_rows(store, "2330", DAY1)) == 271
    assert read_record(store, "2330", DAY2) is None
    assert snap.get("2330", "tw_price_1m") is not None
    assert snap.get("2330") is None  # daily snapshot untouched
    assert fetcher.calls == [("2330", DAY1), ("2330", DAY2)]


def test_still_pending_future_avail_missing_avail_provisional_and_component_pending(tmp_path):
    store = _store(tmp_path / "intraday")
    off_root = tmp_path / "official"
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    fetcher = FakeFetcher()
    syms = ["2330", "2317", "2412"]

    run_post_close_session(
        store=store, fetcher=fetcher, symbols=syms, session_date=DAY1,
        official_daily_root=off_root, budget=budget, clock=_clock(f"{DAY1}T08:00:00Z"),
    )

    # 2330: future official available_time
    # 2317: missing available_time in run_files
    # 2412: available official row, but future volume component
    _write_run_file_lines(
        off_root,
        DAY1,
        [
            {"metadata": {"body": json.dumps(_std_official("2330.TWSE", DAY1, market="TWSE", avail=f"{DAY2}T12:00:00Z"))}},
            {"metadata": {"body": json.dumps({
                "symbol": "2317.TWSE", "date": DAY1, "market": "TWSE",
                "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": STD_VOLUME,
            })}},
            {"metadata": {"body": json.dumps(_std_official("2412.TWSE", DAY1, market="TWSE", avail=f"{DAY1}T06:30:00Z"))}},
        ],
    )
    cfg = load_config()
    for cat in cfg.volume_component_categories:
        _write_volume_component(
            off_root, symbol="2412.TWSE", day=DAY1, market="TWSE",
            category=cat, volume=0, available_time=f"{DAY2}T10:00:00Z",
        )

    r2 = run_post_close_session(
        store=store, fetcher=fetcher, symbols=syms, session_date=DAY2,
        official_daily_root=off_root, budget=budget, clock=_clock(f"{DAY2}T08:00:00Z"),
    )
    assert r2.pending_recheck["outcome_counts"] == {"pending_official": 3}
    for s in syms:
        assert store.symbol_day_status(s, DAY1) == STATUS_ACCEPTED
        assert not store.quarantine_path(s, DAY1).exists()
        assert read_record(store, s, DAY1) is None

    # Advance clock past component availability (10:00Z) but still before 2330 official (12:00Z)
    pass_now = f"{DAY2}T10:30:00Z"
    r2_later = run_post_close_session(
        store=store, fetcher=fetcher, symbols=syms, session_date=DAY2,
        official_daily_root=off_root, budget=budget, clock=_clock(pass_now),
    )
    assert r2_later.pending_recheck["outcomes_by_date"][DAY1] == {
        "2330": "pending_official",
        "2317": "pending_official",
        "2412": "pass",
    }
    rec_2412 = read_record(store, "2412", DAY1)
    assert rec_2412 is not None and rec_2412["reconciled_at"] == pass_now
    assert rec_2412["bar_availability_ts"] == pass_now

    # Separate isolated store: provisional-only collector close never substitutes for official truth
    prov_store = _store(tmp_path / "prov_intraday")
    prov_off = tmp_path / "prov_official"
    run_post_close_session(
        store=prov_store, fetcher=FakeFetcher(), symbols=["2454"], session_date=DAY1,
        official_daily_root=prov_off, budget=KBarHourlyBudget(4500, clock=lambda: 0),
        clock=_clock(f"{DAY1}T08:00:00Z"),
    )
    prov_body = {
        "symbol": "2454.TWSE", "date": DAY1, "market": "TWSE",
        "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0,
        "volume": STD_VOLUME, "available_time": f"{DAY1}T06:30:00Z",
    }
    _write_run_file_lines(
        prov_off,
        DAY1,
        [{"metadata": {"collector_close": {"provisional": True, "official": False}, "body": json.dumps(prov_body)}}],
    )
    r_prov = run_post_close_session(
        store=prov_store, fetcher=FakeFetcher(), symbols=["2454"], session_date=DAY2,
        official_daily_root=prov_off, budget=KBarHourlyBudget(4500, clock=lambda: 0),
        clock=_clock(f"{DAY2}T08:00:00Z"),
    )
    assert r_prov.pending_recheck["outcomes_by_date"] == {DAY1: {"2454": "pending_official"}}
    assert prov_store.symbol_day_status("2454", DAY1) == STATUS_ACCEPTED
    assert not prov_store.quarantine_path("2454", DAY1).exists()
    assert read_record(prov_store, "2454", DAY1) is None


def test_skips_passed_quarantined_waived_readmitted_and_ambiguous_records(tmp_path):
    store = _store(tmp_path / "intraday")
    off_root = tmp_path / "official"
    cfg = load_config()
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    fetcher = FakeFetcher()
    syms = ["2330", "2317", "2454", "2412", "2881", "2882", "2883"]

    # Seed Day 1 minute data for all 7 symbols with official absent initially
    run_post_close_session(
        store=store, fetcher=fetcher, symbols=syms, session_date=DAY1,
        official_daily_root=off_root, budget=budget, clock=_clock(f"{DAY1}T08:00:00Z"),
    )

    # Prepare Day 1 official for pre-decided symbols (2330 pass, 2317 fail, 2454 waive, 2412 fail->readmit)
    _write_official_rows(
        off_root,
        DAY1,
        [
            _std_official("2330.TWSE", DAY1, market="TWSE", close=100.0),
            _std_official("2317.TWSE", DAY1, market="TWSE", close=150.0),  # mismatch -> quarantine
            _std_official("2454.TWSE", DAY1, market="TWSE", close=150.0),  # mismatch -> quarantine -> waive
            _std_official("2412.TWSE", DAY1, market="TWSE", close=100.0),
        ],
    )
    # 2330 passes normally
    off_initial = OfficialDaily.from_snapshot(off_root, session_date=DAY1, symbols=["2330", "2317", "2454"])
    reconcile_day(store, off_initial, DAY1, cfg, symbols=["2330", "2317", "2454"], clock=_clock(f"{DAY1}T09:00:00Z"), write=True)
    # 2454 waived
    record_waiver(store, "2454", DAY1, operator="ops", reason="manual_waive", clock=_clock(f"{DAY1}T09:10:00Z"))
    # 2412 quarantined then readmitted via fresh refetch
    store.quarantine_symbol_day("2412", DAY1, reason="reconciliation_fail", detail={"test": True})
    fresh_rows = [dict(r, fetched_at=f"{DAY1}T10:00:00Z") for r in store.read_rows("2412", DAY1)] if store.symbol_day_status("2412", DAY1) == STATUS_ACCEPTED else []
    assert fresh_rows == []
    # Re-build valid fresh rows for readmit_after_refetch using FakeFetcher
    from services.source_ingestion.connectors.finmind_taiwan import FinMindTaiwanKBarAdapter
    payload, qmeta = fetcher.fetch_kbar("2412", DAY1)
    norm = FinMindTaiwanKBarAdapter().normalize_kbar_payload(
        payload, symbol="2412", session_date=DAY1, fetched_at=f"{DAY1}T10:00:00Z", quota_meta=qmeta,
    )
    readmit_rows = [dict(r.metadata["normalized_row"], fetched_at=f"{DAY1}T10:00:00Z") for r in norm.records]
    off_2412 = OfficialDaily.from_snapshot(off_root, session_date=DAY1, symbols=["2412"])
    # Make sure quarantine timestamp is earlier than fetched_at
    qrec_2412 = json.loads(store.quarantine_path("2412", DAY1).read_text(encoding="utf-8"))
    qrec_2412["quarantined_at"] = f"{DAY1}T09:30:00Z"
    store.quarantine_path("2412", DAY1).write_text(json.dumps(qrec_2412), encoding="utf-8")
    readmit_res = readmit_after_refetch(
        store, off_2412, "2412", DAY1, readmit_rows, cfg, clock=_clock(f"{DAY1}T10:05:00Z")
    )
    assert readmit_res.outcome == "pass"

    # 2882: ambiguous (manifest says accepted, shard deleted)
    store.shard_path("2882", DAY1).unlink()
    # 2883: ambiguous (manifest says accepted, stray quarantine file exists)
    store.quarantine_path("2883", DAY1).write_text(json.dumps({"reason": "stray"}), encoding="utf-8")

    # Add official rows for 2881, 2882, 2883 and Day 2
    _write_official_rows(
        off_root,
        DAY1,
        [
            _std_official("2881.TWSE", DAY1, market="TWSE"),
            _std_official("2882.TWSE", DAY1, market="TWSE"),
            _std_official("2883.TWSE", DAY1, market="TWSE"),
        ],
    )
    _write_official_rows(off_root, DAY2, [_std_official(f"{s}.TWSE", DAY2, market="TWSE") for s in syms])

    # Snapshot bytes of immutable records before Day 2
    p2330_before = record_path(store, "2330", DAY1).read_bytes()
    q2317_before = store.quarantine_path("2317", DAY1).read_bytes()
    p2454_before = record_path(store, "2454", DAY1).read_bytes()
    q2454_before = store.quarantine_path("2454", DAY1).read_bytes()
    p2412_before = record_path(store, "2412", DAY1).read_bytes()
    q2412_before = store.quarantine_path("2412", DAY1).read_bytes()
    q2883_before = store.quarantine_path("2883", DAY1).read_bytes()

    r2 = run_post_close_session(
        store=store, fetcher=fetcher, symbols=syms, session_date=DAY2,
        official_daily_root=off_root, budget=budget, clock=_clock(f"{DAY2}T08:00:00Z"),
    )
    # Only 2881 is provably pending and eligible for recheck
    assert r2.pending_recheck["rechecked_days"] == [DAY1]
    assert r2.pending_recheck["outcomes_by_date"] == {DAY1: {"2881": "pass"}}
    assert r2.pending_recheck["candidate_symbol_days"] == 1
    assert r2.pending_recheck["rechecked_symbol_days"] == 1

    # Every non-eligible record is byte-for-byte untouched
    assert record_path(store, "2330", DAY1).read_bytes() == p2330_before
    assert store.quarantine_path("2317", DAY1).read_bytes() == q2317_before
    assert read_reconciled_rows(store, "2317", DAY1) == []
    assert record_path(store, "2454", DAY1).read_bytes() == p2454_before
    assert store.quarantine_path("2454", DAY1).read_bytes() == q2454_before
    assert json.loads(record_path(store, "2454", DAY1).read_text(encoding="utf-8"))["replication_eligible"] is False
    assert record_path(store, "2412", DAY1).read_bytes() == p2412_before
    assert store.quarantine_path("2412", DAY1).read_bytes() == q2412_before
    assert not store.quarantine_path("2882", DAY1).exists()
    assert store.quarantine_path("2883", DAY1).read_bytes() == q2883_before


@pytest.mark.parametrize("store_mode,max_closes", [("journal", 60), ("journal", 500), ("sqlite", 60), ("sqlite", 500)])
def test_older_pending_resolution_never_overwrites_newer_snapshot(tmp_path, store_mode, max_closes):
    store = _store(tmp_path / "intraday")
    off_root = tmp_path / "official"
    snap_path = tmp_path / ("snap.sqlite" if store_mode == "sqlite" else "snap.jsonl")
    snap = LatestMarketSnapshotStore(snap_path, store_mode=store_mode, max_closes=max_closes)
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    fetcher = _CloseFetcher(
        prices={
            ("2330", DAY1): {"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0},
            ("2330", DAY2): {"open": 105.0, "high": 106.0, "low": 104.0, "close": 105.0},
            ("2330", DAY3): {"open": 110.0, "high": 111.0, "low": 109.0, "close": 110.0},
        }
    )

    # Day 1 pending
    run_post_close_session(
        store=store, fetcher=fetcher, symbols=["2330"], session_date=DAY1,
        official_daily_root=off_root, snapshot_store=snap, budget=budget,
        clock=_clock(f"{DAY1}T08:00:00Z"),
    )
    # Day 2 passes and projects close=105.0
    _write_official_rows(off_root, DAY2, [_std_official("2330.TWSE", DAY2, market="TWSE", open=105.0, high=106.0, low=104.0, close=105.0)])
    r2 = run_post_close_session(
        store=store, fetcher=fetcher, symbols=["2330"], session_date=DAY2,
        official_daily_root=off_root, snapshot_store=snap, budget=budget,
        clock=_clock(f"{DAY2}T08:00:00Z"),
    )
    assert r2.status == "reconciled"
    before_snap = snap.get("2330", "tw_price_1m")
    assert before_snap is not None and before_snap.closes[-1] == 105.0
    journal_size_before = snap_path.stat().st_size if store_mode == "journal" else None

    # Day 3: Day 1 official finally arrives (Day 3 official absent)
    _write_official_rows(off_root, DAY1, [_std_official("2330.TWSE", DAY1, market="TWSE", open=100.0, high=101.0, low=99.0, close=100.0)])
    r3 = run_post_close_session(
        store=store, fetcher=fetcher, symbols=["2330"], session_date=DAY3,
        official_daily_root=off_root, snapshot_store=snap, budget=budget,
        clock=_clock(f"{DAY3}T08:00:00Z"),
    )
    assert r3.status == "pending_official"
    assert r3.pending_recheck["outcomes_by_date"] == {DAY1: {"2330": "pass"}}
    after_snap = snap.get("2330", "tw_price_1m")
    assert after_snap is not None
    assert after_snap.closes[-1] == 105.0
    assert after_snap.observed_at >= before_snap.observed_at
    if max_closes == 60:
        assert after_snap.closes == before_snap.closes
        if store_mode == "journal":
            assert snap_path.stat().st_size == journal_size_before
    else:
        assert len(after_snap.closes) == max_closes
        assert after_snap.points[0].event_time.startswith(DAY1)
        assert after_snap.points[-1].event_time.startswith(DAY2)
        assert after_snap.closes[0] == 100.0 and after_snap.closes[-1] == 105.0


def test_older_pending_failure_keeps_newer_snapshot_intact(tmp_path):
    store = _store(tmp_path / "intraday")
    off_root = tmp_path / "official"
    snap = LatestMarketSnapshotStore(tmp_path / "snap.jsonl")
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    fetcher = _CloseFetcher(
        prices={
            ("2330", DAY1): {"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0},
            ("2330", DAY2): {"open": 105.0, "high": 106.0, "low": 104.0, "close": 105.0},
            ("2330", DAY3): {"open": 110.0, "high": 111.0, "low": 109.0, "close": 110.0},
        }
    )
    run_post_close_session(
        store=store, fetcher=fetcher, symbols=["2330"], session_date=DAY1,
        official_daily_root=off_root, snapshot_store=snap, budget=budget,
        clock=_clock(f"{DAY1}T08:00:00Z"),
    )
    _write_official_rows(off_root, DAY2, [_std_official("2330.TWSE", DAY2, market="TWSE", open=105.0, high=106.0, low=104.0, close=105.0)])
    run_post_close_session(
        store=store, fetcher=fetcher, symbols=["2330"], session_date=DAY2,
        official_daily_root=off_root, snapshot_store=snap, budget=budget,
        clock=_clock(f"{DAY2}T08:00:00Z"),
    )
    # Day 1 official mismatches -> quarantine Day 1, keep Day 2 snapshot untouched
    _write_official_rows(off_root, DAY1, [_std_official("2330.TWSE", DAY1, market="TWSE", close=199.0)])
    r3 = run_post_close_session(
        store=store, fetcher=fetcher, symbols=["2330"], session_date=DAY3,
        official_daily_root=off_root, snapshot_store=snap, budget=budget,
        clock=_clock(f"{DAY3}T08:00:00Z"),
    )
    assert r3.pending_recheck["outcomes_by_date"] == {DAY1: {"2330": "fail"}}
    assert store.symbol_day_status("2330", DAY1) == STATUS_QUARANTINED
    assert snap.get("2330", "tw_price_1m").closes[-1] == 105.0


@pytest.mark.parametrize("prior_day,next_day", [(FRI, MON), (PRE_HOLIDAY, POST_HOLIDAY)])
def test_cross_weekend_and_holiday_lookback(tmp_path, prior_day, next_day):
    store = _store(tmp_path / "intraday")
    off_root = tmp_path / "official"
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    fetcher = FakeFetcher()

    r1 = run_post_close_session(
        store=store, fetcher=fetcher, symbols=["2330"], session_date=prior_day,
        official_daily_root=off_root, budget=budget, clock=_clock(f"{prior_day}T08:00:00Z"),
    )
    assert r1.status == "pending_official"

    _write_official_rows(off_root, prior_day, [_std_official("2330.TWSE", prior_day, market="TWSE")])
    _write_official_rows(off_root, next_day, [_std_official("2330.TWSE", next_day, market="TWSE")])
    r2 = run_post_close_session(
        store=store, fetcher=fetcher, symbols=["2330"], session_date=next_day,
        official_daily_root=off_root, budget=budget, clock=_clock(f"{next_day}T08:00:00Z"),
    )
    assert r2.status == "reconciled"
    assert r2.pending_recheck["rechecked_days"] == [prior_day]
    assert r2.pending_recheck["outcomes_by_date"] == {prior_day: {"2330": "pass"}}
    assert r2.pending_recheck["official_markets_by_date"] == {prior_day: {"2330": "TWSE"}}
    assert fetcher.calls == [("2330", prior_day), ("2330", next_day)]


@pytest.mark.parametrize("mode", ["run_files", "daily_bars"])
def test_conflicts_missing_row_tolerance_fail_and_same_code_different_market(tmp_path, monkeypatch, mode):
    if mode == "daily_bars":
        pytest.importorskip("pyarrow")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", mode)
    store = _store(tmp_path / "intraday")
    off_root = tmp_path / "official"
    snap = LatestMarketSnapshotStore(tmp_path / "snap.jsonl")
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    fetcher = FakeFetcher()
    syms = ["2330", "2317", "2454", "2412"]

    run_post_close_session(
        store=store, fetcher=fetcher, symbols=syms, session_date=DAY1,
        official_daily_root=off_root, snapshot_store=snap, budget=budget,
        clock=_clock(f"{DAY1}T08:00:00Z"),
    )

    # 2330: same bare code in BOTH TWSE and TPEX -> official_row_conflict, official_market=None
    # 2317: OHLCV conflict on same market -> official_row_conflict, official_market=None
    # 2454: absent from Day 1 official partition -> no_official_row, official_market=None
    # 2412: price outside tolerance -> fail, official_market="TWSE"
    _write_official_rows(
        off_root,
        DAY1,
        [
            _std_official("2330.TWSE", DAY1, market="TWSE", content_hash="h-twse"),
            _std_official("2330.TPEX", DAY1, market="TPEX", content_hash="h-tpex"),
            _std_official("2317.TWSE", DAY1, market="TWSE", close=100.0, content_hash="h-2317-a"),
            _std_official(
                "2317" if mode == "daily_bars" else "2317.TWSE",
                DAY1,
                market="TW" if mode == "daily_bars" else "TWSE",
                close=102.0,
                content_hash="h-2317-b",
            ),
            _std_official("2412.TWSE", DAY1, market="TWSE", close=150.0, content_hash="h-2412"),
        ],
        mode=mode,
    )
    _write_official_rows(
        off_root,
        DAY2,
        [_std_official(f"{s}.TWSE", DAY2, market="TWSE") for s in syms],
        mode=mode,
    )

    r2 = run_post_close_session(
        store=store, fetcher=fetcher, symbols=syms, session_date=DAY2,
        official_daily_root=off_root, snapshot_store=snap, budget=budget,
        clock=_clock(f"{DAY2}T08:00:00Z"),
    )
    assert r2.pending_recheck["outcomes_by_date"] == {
        DAY1: {
            "2330": "official_row_conflict",
            "2317": "official_row_conflict",
            "2454": "no_official_row",
            "2412": "fail",
        }
    }
    assert r2.pending_recheck["official_markets_by_date"] == {
        DAY1: {
            "2330": None,
            "2317": None,
            "2454": None,
            "2412": "TWSE",
        }
    }
    for s in syms:
        assert store.symbol_day_status(s, DAY1) == STATUS_QUARANTINED
        assert read_reconciled_rows(store, s, DAY1) == []
    assert json.loads(store.quarantine_path("2330", DAY1).read_text(encoding="utf-8"))["detail"]["reason"] == "conflicting_official_markets"

    # Replay Day 2 skips all newly quarantined Day 1 entries
    q_before = {s: store.quarantine_path(s, DAY1).read_bytes() for s in syms}
    r2_replay = run_post_close_session(
        store=store, fetcher=fetcher, symbols=syms, session_date=DAY2,
        official_daily_root=off_root, snapshot_store=snap, budget=budget,
        clock=_clock(f"{DAY2}T09:00:00Z"),
    )
    assert r2_replay.pending_recheck["rechecked_symbol_days"] == 0
    for s, raw in q_before.items():
        assert store.quarantine_path(s, DAY1).read_bytes() == raw


def test_venue_qualified_manifest_key_conflicts_with_opposite_market_official(tmp_path):
    store = _store(tmp_path / "intraday")
    off_root = tmp_path / "official"
    fetcher = FakeFetcher()
    payload, qmeta = fetcher.fetch_kbar("2330", DAY1)
    from services.source_ingestion.connectors.finmind_taiwan import FinMindTaiwanKBarAdapter

    norm = FinMindTaiwanKBarAdapter().normalize_kbar_payload(
        payload, symbol="2330", session_date=DAY1, fetched_at=f"{DAY1}T08:00:00Z", quota_meta=qmeta,
    )
    rows = [dict(r.metadata["normalized_row"], symbol="2330.TWSE") for r in norm.records]
    assert len(rows) == 271
    store.put_symbol_day("2330.TWSE", DAY1, rows)

    _write_official_rows(off_root, DAY1, [_std_official("2330.TPEX", DAY1, market="TPEX")])
    _write_official_rows(off_root, DAY2, [_std_official("2330.TWSE", DAY2, market="TWSE")])

    r2 = run_post_close_session(
        store=store, fetcher=fetcher, symbols=["2330"], session_date=DAY2,
        official_daily_root=off_root, budget=KBarHourlyBudget(4500, clock=lambda: 0),
        clock=_clock(f"{DAY2}T08:00:00Z"),
    )
    assert r2.pending_recheck["outcomes_by_date"] == {DAY1: {"2330.TWSE": "official_row_conflict"}}
    assert r2.pending_recheck["official_markets_by_date"] == {DAY1: {"2330.TWSE": None}}
    assert store.symbol_day_status("2330.TWSE", DAY1) == STATUS_QUARANTINED


def test_bounds_oldest_first_cap_no_full_store_scan_and_invalid_limits(tmp_path, monkeypatch):
    pytest.importorskip("pyarrow")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    store = _store(tmp_path / "intraday")
    off_root = tmp_path / "official"
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    fetcher = FakeFetcher()

    # Invalid bounds fail closed before any provider call
    for bad_days in (-1, MAX_PENDING_RECHECK_TRADING_DAYS + 1):
        with pytest.raises(SourceEvidenceError, match="pending_recheck_trading_days"):
            run_post_close_session(
                store=store, fetcher=fetcher, symbols=["2330"], session_date=DAY3,
                official_daily_root=off_root, budget=budget, pending_recheck_trading_days=bad_days,
            )
    for bad_cap in (-1, MAX_PENDING_RECHECK_SYMBOL_DAYS + 1):
        with pytest.raises(SourceEvidenceError, match="max_pending_recheck_symbol_days"):
            run_post_close_session(
                store=store, fetcher=fetcher, symbols=["2330"], session_date=DAY3,
                official_daily_root=off_root, budget=budget, max_pending_recheck_symbol_days=bad_cap,
            )
    assert fetcher.calls == []

    # Seed an out-of-window day (2026-10-30), plus DAY1 and DAY2 (2 symbols each)
    old_day = "2026-10-30"
    for d in (old_day, DAY1, DAY2):
        run_post_close_session(
            store=store, fetcher=fetcher, symbols=["2330", "2317"], session_date=d,
            official_daily_root=off_root, budget=budget, clock=_clock(f"{d}T08:00:00Z"),
            pending_recheck_trading_days=0,
        )
    # Write official rows including an unrelated symbol 9999.TW
    for d in (old_day, DAY1, DAY2, DAY3):
        _write_official_rows(
            off_root,
            d,
            [
                _std_official("2330.TWSE", d, market="TWSE"),
                _std_official("2317.TWSE", d, market="TWSE"),
                _std_official("9999.TWSE", d, market="TWSE"),
            ],
            mode="daily_bars",
        )

    reads: list[tuple[str, list[str]]] = []

    class RecordingReader(daily_bars_reader.DailyBarsReader):
        def list_symbols(self, *args, **kwargs):
            pytest.fail("pending recheck enumerated full official universe")

        def _read_one_date(self, trade_date, symbols, columns=None):
            reads.append((trade_date, list(symbols)))
            return super()._read_one_date(trade_date, symbols, columns)

    monkeypatch.setattr(daily_bars_reader, "DailyBarsReader", RecordingReader)

    # First DAY3 run with lookback=2, cap=2: ignores old_day, rechecks DAY1 (oldest in window) only
    r3a = run_post_close_session(
        store=store, fetcher=fetcher, symbols=["2330", "2317"], session_date=DAY3,
        official_daily_root=off_root, budget=budget, clock=_clock(f"{DAY3}T08:00:00Z"),
        pending_recheck_trading_days=2, max_pending_recheck_symbol_days=2,
    )
    assert r3a.pending_recheck["scanned_days"] == [DAY1, DAY2]
    assert r3a.pending_recheck["rechecked_days"] == [DAY1]
    assert r3a.pending_recheck["candidate_symbol_days"] == 4
    assert r3a.pending_recheck["rechecked_symbol_days"] == 2
    assert r3a.pending_recheck["deferred_symbol_days"] == 2
    assert r3a.pending_recheck["cap_reached"] is True
    assert [d for d, _ in reads] == [DAY3, DAY1]
    assert all("9999" not in s for _, syms in reads for s in syms)

    # Second DAY3 run: picks up remaining DAY2, 0 provider calls
    reads.clear()
    calls_before = list(fetcher.calls)
    r3b = run_post_close_session(
        store=store, fetcher=fetcher, symbols=["2330", "2317"], session_date=DAY3,
        official_daily_root=off_root, budget=budget, clock=_clock(f"{DAY3}T09:00:00Z"),
        pending_recheck_trading_days=2, max_pending_recheck_symbol_days=2,
    )
    assert fetcher.calls == calls_before
    assert r3b.pending_recheck["rechecked_days"] == [DAY2]
    assert r3b.pending_recheck["deferred_symbol_days"] == 0
    assert r3b.pending_recheck["cap_reached"] is False
    assert [d for d, _ in reads] == [DAY3, DAY2]

    # Third DAY3 run: zero pending candidates -> reads ONLY DAY3
    reads.clear()
    r3c = run_post_close_session(
        store=store, fetcher=fetcher, symbols=["2330", "2317"], session_date=DAY3,
        official_daily_root=off_root, budget=budget, clock=_clock(f"{DAY3}T10:00:00Z"),
        pending_recheck_trading_days=2, max_pending_recheck_symbol_days=2,
    )
    assert r3c.pending_recheck["rechecked_days"] == []
    assert [d for d, _ in reads] == [DAY3]
    # out-of-window day untouched
    assert read_record(store, "2330", old_day) is None


def test_scheduled_owner_path_rechecks_day1_and_keeps_day2_watermark_truthful(tmp_path, monkeypatch):
    from services.source_ingestion import intraday_backfill as ib
    from services.source_ingestion.connectors.finmind_taiwan import FinMindLiveFetcher

    rt, client, intraday_root, market_root, _budget = _setup_scheduled_intraday_app(tmp_path, monkeypatch)
    daily_before = client.get("/api/source-ingest/snapshots/latest?symbol=2330").content
    now_state = {"dt": datetime(2026, 11, 10, 8, 0, tzinfo=timezone.utc)}
    monkeypatch.setattr(ib, "_utc_now", lambda: now_state["dt"])
    calls: list[tuple[str, str]] = []

    def fake_fetch(self, symbol: str, day: str):
        calls.append((symbol, day))
        return {"status": 200, "data": _kbar_raw_rows(symbol, day)}, {"fetched_at": f"{day}T08:00:00Z"}

    monkeypatch.setattr(FinMindLiveFetcher, "fetch_kbar", fake_fetch)

    # Day 1 scheduled run: official absent -> pending_official, watermark None
    client.post(
        "/api/source-ingest/active-universe/schedule",
        json={"run_date": DAY1, "members": [{"symbol": "2330", "tier": "core_universe"}], "enqueue": True},
    )
    run1 = client.post("/api/source-ingest/run-scheduled", json={})
    assert run1.status_code == 200 and run1.json()["failed"] == []
    assert rt.store.get_watermark("tw-finmind-kbar-1m").value is None
    assert client.get("/api/source-ingest/snapshots/latest?symbol=2330&frequency=1m").status_code == 404

    # Day 2 scheduled run: official arrives for DAY1 only; DAY2 still absent
    _write_official_rows(
        market_root,
        DAY1,
        [_std_official("2330.TWSE", DAY1, market="TWSE", open=100.0, high=110.0, low=95.0, close=104.0, volume=271 * 100 * 1000)],
    )
    now_state["dt"] = datetime(2026, 11, 11, 8, 0, tzinfo=timezone.utc)
    client.post(
        "/api/source-ingest/active-universe/schedule",
        json={"run_date": DAY2, "members": [{"symbol": "2330", "tier": "core_universe"}], "enqueue": True},
    )
    run2 = client.post("/api/source-ingest/run-scheduled", json={})
    assert run2.status_code == 200 and run2.json()["failed"] == []
    outcome2 = rt.connector_store.get_fetch_state("tw-finmind-kbar-1m")["intraday_outcome"]
    assert outcome2["status"] == "pending_official"
    assert outcome2["pending_recheck"]["rechecked_days"] == [DAY1]
    assert outcome2["pending_recheck"]["outcome_counts"] == {"pass": 1}
    assert outcome2["pending_recheck"]["projected_symbol_days"] == 1
    assert outcome2["pending_recheck"]["lookback_trading_days"] == DEFAULT_PENDING_RECHECK_TRADING_DAYS
    assert outcome2["pending_recheck"]["max_symbol_days"] == DEFAULT_PENDING_RECHECK_MAX_SYMBOL_DAYS
    assert rt.store.get_watermark("tw-finmind-kbar-1m").value is None  # Day 2 not yet reconciled
    assert client.get("/api/source-ingest/snapshots/latest?symbol=2330&frequency=1m").status_code == 200
    assert client.get("/api/source-ingest/snapshots/latest?symbol=2330").content == daily_before

    # Replay Day 2 after Day 2 official arrives -> advances watermark, 0 extra calls, 0 rechecks
    _write_official_rows(
        market_root,
        DAY2,
        [_std_official("2330.TWSE", DAY2, market="TWSE", open=100.0, high=110.0, low=95.0, close=104.0, volume=271 * 100 * 1000)],
    )
    client.post(
        "/api/source-ingest/active-universe/schedule",
        json={"run_date": DAY2, "members": [{"symbol": "2330", "tier": "core_universe"}], "enqueue": True},
    )
    run3 = client.post("/api/source-ingest/run-scheduled", json={})
    assert run3.status_code == 200 and run3.json()["failed"] == []
    assert calls == [("2330", DAY1), ("2330", DAY2)]
    outcome3 = rt.connector_store.get_fetch_state("tw-finmind-kbar-1m")["intraday_outcome"]
    assert outcome3["status"] == "reconciled"
    assert outcome3["pending_recheck"]["rechecked_symbol_days"] == 0
    assert rt.store.get_watermark("tw-finmind-kbar-1m").value == DAY2
    assert len(read_reconciled_rows(IntradayStore(intraday_root), "2330", DAY1)) == 271
    assert len(read_reconciled_rows(IntradayStore(intraday_root), "2330", DAY2)) == 271


@pytest.mark.parametrize("mode", ["run_files", "daily_bars"])
def test_pending_recheck_does_not_increase_full_store_scans(tmp_path, monkeypatch, mode):
    if mode == "daily_bars":
        pytest.importorskip("pyarrow")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", mode)
    unrelated_day = "2020-01-02"
    off_root = tmp_path / "official"
    store_base = _store(tmp_path / "intraday_base")
    store_recheck = _store(tmp_path / "intraday_recheck")
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    fetcher = FakeFetcher()
    syms = ["2330"]

    for st in (store_base, store_recheck):
        for d in (DAY1, DAY2):
            run_post_close_session(
                store=st, fetcher=fetcher, symbols=syms, session_date=d,
                official_daily_root=off_root, budget=budget,
                clock=_clock(f"{d}T08:00:00Z"), pending_recheck_trading_days=0,
            )

    cfg = load_config()
    for d in (unrelated_day, DAY1, DAY2, DAY3):
        _write_official_rows(
            off_root, d, [_std_official("2330.TWSE", d, market="TWSE")], mode=mode,
        )
        for cat in cfg.volume_component_categories:
            _write_volume_component(
                off_root, symbol="2330.TWSE", day=d, market="TWSE",
                category=cat, volume=0, available_time=f"{d}T06:30:00Z",
            )

    jsonl_counts: dict[Path, int] = {}
    orig_jsonl_lines = intraday_reconcile._jsonl_lines

    def counting_jsonl_lines(path: Path):
        resolved = Path(path).resolve()
        jsonl_counts[resolved] = jsonl_counts.get(resolved, 0) + 1
        return orig_jsonl_lines(path)

    monkeypatch.setattr(intraday_reconcile, "_jsonl_lines", counting_jsonl_lines)

    parquet_reads: list[tuple[str, list[str]]] = []

    if mode == "daily_bars":
        class CountingReader(daily_bars_reader.DailyBarsReader):
            def _read_one_date(self, trade_date, symbols, columns=None):
                parquet_reads.append((trade_date, list(symbols)))
                return super()._read_one_date(trade_date, symbols, columns)

        monkeypatch.setattr(daily_bars_reader, "DailyBarsReader", CountingReader)

    unrelated_daily_path = (
        off_root / "normalized" / "tw_price_daily" / f"date={unrelated_day}" / "official.jsonl"
    ).resolve()
    unrelated_comp_path = (
        off_root / "normalized" / "tw_price_daily_volume_components" / f"date={unrelated_day}" / "comp.jsonl"
    ).resolve()

    # Baseline with pending recheck disabled
    r_base = run_post_close_session(
        store=store_base, fetcher=fetcher, symbols=syms, session_date=DAY3,
        official_daily_root=off_root, budget=budget,
        clock=_clock(f"{DAY3}T08:00:00Z"), pending_recheck_trading_days=0,
    )
    assert r_base.status == "reconciled"
    base_daily_reads = jsonl_counts.get(unrelated_daily_path, 0)
    base_comp_reads = jsonl_counts.get(unrelated_comp_path, 0)
    assert base_comp_reads == 1
    if mode == "run_files":
        assert base_daily_reads == 1
    else:
        assert base_daily_reads == 0
        assert [d for d, _ in parquet_reads] == [DAY3]

    # With pending recheck enabled for DAY1 and DAY2
    jsonl_counts.clear()
    parquet_reads.clear()
    r_recheck = run_post_close_session(
        store=store_recheck, fetcher=fetcher, symbols=syms, session_date=DAY3,
        official_daily_root=off_root, budget=budget,
        clock=_clock(f"{DAY3}T08:00:00Z"), pending_recheck_trading_days=5,
    )
    assert r_recheck.status == "reconciled"
    assert r_recheck.pending_recheck["rechecked_days"] == [DAY1, DAY2]
    assert r_recheck.pending_recheck["outcomes_by_date"] == {
        DAY1: {"2330": "pass"},
        DAY2: {"2330": "pass"},
    }
    assert len(read_reconciled_rows(store_recheck, "2330", DAY1)) == 271
    assert len(read_reconciled_rows(store_recheck, "2330", DAY2)) == 271
    assert jsonl_counts.get(unrelated_comp_path, 0) == base_comp_reads == 1
    if mode == "run_files":
        assert jsonl_counts.get(unrelated_daily_path, 0) == base_daily_reads == 1
    else:
        assert jsonl_counts.get(unrelated_daily_path, 0) == 0
        assert [d for d, _ in parquet_reads] == [DAY3, DAY1, DAY2]
        assert all(d != unrelated_day for d, _ in parquet_reads)


def test_daily_bars_non_contiguous_pending_skips_reconciled_middle_day(tmp_path, monkeypatch):
    pytest.importorskip("pyarrow")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    unrelated_day = "2020-01-02"
    store = _store(tmp_path / "intraday")
    off_root = tmp_path / "official"
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    fetcher = FakeFetcher()
    syms = ["2330"]
    cfg = load_config()

    for d in (unrelated_day, DAY1, DAY2, DAY3):
        _write_official_rows(
            off_root, d, [_std_official("2330.TWSE", d, market="TWSE")], mode="daily_bars",
        )
        for cat in cfg.volume_component_categories:
            _write_volume_component(
                off_root, symbol="2330.TWSE", day=d, market="TWSE",
                category=cat, volume=0, available_time=f"{d}T06:30:00Z",
            )

    # DAY1 pending (no official at Day1 time -> seed via separate empty dir)
    run_post_close_session(
        store=store, fetcher=fetcher, symbols=syms, session_date=DAY1,
        official_daily_root=tmp_path / "absent_official", budget=budget,
        clock=_clock(f"{DAY1}T08:00:00Z"), pending_recheck_trading_days=0,
    )
    # DAY2 already passed/reconciled
    r2 = run_post_close_session(
        store=store, fetcher=fetcher, symbols=syms, session_date=DAY2,
        official_daily_root=off_root, budget=budget,
        clock=_clock(f"{DAY2}T08:00:00Z"), pending_recheck_trading_days=0,
    )
    assert r2.status == "reconciled"

    jsonl_counts: dict[Path, int] = {}
    orig_jsonl_lines = intraday_reconcile._jsonl_lines

    def counting_jsonl_lines(path: Path):
        resolved = Path(path).resolve()
        jsonl_counts[resolved] = jsonl_counts.get(resolved, 0) + 1
        return orig_jsonl_lines(path)

    parquet_reads: list[str] = []

    class CountingReader(daily_bars_reader.DailyBarsReader):
        def _read_one_date(self, trade_date, symbols, columns=None):
            parquet_reads.append(trade_date)
            return super()._read_one_date(trade_date, symbols, columns)

    monkeypatch.setattr(intraday_reconcile, "_jsonl_lines", counting_jsonl_lines)
    monkeypatch.setattr(daily_bars_reader, "DailyBarsReader", CountingReader)

    r3 = run_post_close_session(
        store=store, fetcher=fetcher, symbols=syms, session_date=DAY3,
        official_daily_root=off_root, budget=budget,
        clock=_clock(f"{DAY3}T08:00:00Z"), pending_recheck_trading_days=5,
    )
    assert r3.status == "reconciled"
    assert r3.pending_recheck["rechecked_days"] == [DAY1]
    assert r3.pending_recheck["outcomes_by_date"] == {DAY1: {"2330": "pass"}}
    assert len(read_reconciled_rows(store, "2330", DAY1)) == 271
    assert parquet_reads == [DAY3, DAY1]
    unrelated_comp_path = (
        off_root / "normalized" / "tw_price_daily_volume_components" / f"date={unrelated_day}" / "comp.jsonl"
    ).resolve()
    assert jsonl_counts.get(unrelated_comp_path, 0) == 1


def test_run_files_cross_write_partition_delayed_row_and_conflict(tmp_path, monkeypatch):
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    store = _store(tmp_path / "intraday")
    off_root = tmp_path / "official"
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    fetcher = FakeFetcher()
    syms = ["2330", "2317"]

    run_post_close_session(
        store=store, fetcher=fetcher, symbols=syms, session_date=DAY1,
        official_daily_root=off_root, budget=budget,
        clock=_clock(f"{DAY1}T08:00:00Z"), pending_recheck_trading_days=0,
    )

    # 2330: DAY1 official row arrives ONLY inside DAY3 write partition
    # 2317: DAY1 official row in DAY1 write partition conflicts with a DAY1 row in DAY3 write partition
    _write_official_rows(
        off_root, DAY1,
        [_std_official("2317.TWSE", DAY1, market="TWSE", close=100.0)],
        mode="run_files", partition_day=DAY1,
    )
    _write_official_rows(
        off_root, DAY1,
        [
            _std_official("2330.TWSE", DAY1, market="TWSE", close=100.0),
            _std_official("2317.TWSE", DAY1, market="TWSE", close=105.0),
        ],
        mode="run_files", partition_day=DAY3,
    )
    _write_official_rows(
        off_root, DAY3,
        [_std_official(f"{s}.TWSE", DAY3, market="TWSE") for s in syms],
        mode="run_files", partition_day=DAY3,
    )

    r3 = run_post_close_session(
        store=store, fetcher=fetcher, symbols=syms, session_date=DAY3,
        official_daily_root=off_root, budget=budget,
        clock=_clock(f"{DAY3}T08:00:00Z"), pending_recheck_trading_days=5,
    )
    assert r3.status == "reconciled"
    assert r3.pending_recheck["outcomes_by_date"] == {
        DAY1: {"2330": "pass", "2317": "official_row_conflict"}
    }
    assert len(read_reconciled_rows(store, "2330", DAY1)) == 271
    assert store.symbol_day_status("2317", DAY1) == STATUS_QUARANTINED
    assert read_reconciled_rows(store, "2317", DAY1) == []


def test_inconsistent_shard_or_manifest_skipped_without_record_quarantine_or_snapshot(tmp_path):
    store = _store(tmp_path / "intraday")
    off_root = tmp_path / "official"
    snap = LatestMarketSnapshotStore(tmp_path / "snap.jsonl")
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    fetcher = FakeFetcher()
    syms = ["2330", "2317", "2454", "2412", "2881", "2882", "2883"]

    run_post_close_session(
        store=store, fetcher=fetcher, symbols=syms, session_date=DAY1,
        official_daily_root=off_root, snapshot_store=snap, budget=budget,
        clock=_clock(f"{DAY1}T08:00:00Z"), pending_recheck_trading_days=0,
    )

    manifest = json.loads(store.manifest_path(DAY1).read_text(encoding="utf-8"))
    # 2330: valid control
    # 2317: shard_sha256 mutated to wrong 64-hex in manifest
    manifest["symbols"]["2317"]["shard_sha256"] = "0" * 64
    # 2454: shard_sha256 removed from manifest
    manifest["symbols"]["2454"].pop("shard_sha256", None)
    # 2412: shard replaced with empty gzip, manifest untouched
    empty_gz = gzip.compress(b"", mtime=0)
    store.shard_path("2412", DAY1).write_bytes(empty_gz)
    # 2881: shard replaced with empty gzip AND shard_sha256 updated to match empty gzip
    store.shard_path("2881", DAY1).write_bytes(empty_gz)
    manifest["symbols"]["2881"]["shard_sha256"] = hashlib.sha256(empty_gz).hexdigest()
    # 2882: shard replaced with corrupt non-gzip bytes AND shard_sha256 updated to match
    corrupt_bytes = b"not-a-gzip-stream"
    store.shard_path("2882", DAY1).write_bytes(corrupt_bytes)
    manifest["symbols"]["2882"]["shard_sha256"] = hashlib.sha256(corrupt_bytes).hexdigest()
    # 2883: shard rewritten with modified close AND shard_sha256 updated (disagrees with content_hash)
    rows_2883 = [json.loads(line) for line in gzip.decompress(store.shard_path("2883", DAY1).read_bytes()).decode("utf-8").splitlines() if line.strip()]
    rows_2883[0]["close"] = 999.0
    tampered_gz = gzip.compress(
        ("\n".join(json.dumps(r, sort_keys=True, separators=(",", ":")) for r in rows_2883) + "\n").encode("utf-8"),
        mtime=0,
    )
    store.shard_path("2883", DAY1).write_bytes(tampered_gz)
    manifest["symbols"]["2883"]["shard_sha256"] = hashlib.sha256(tampered_gz).hexdigest()
    store.manifest_path(DAY1).write_text(json.dumps(manifest, sort_keys=True) + "\n", encoding="utf-8")

    # Write DAY1 official rows only; keep DAY2 official absent so snapshot proves 0 writes for inconsistent syms
    _write_official_rows(
        off_root, DAY1, [_std_official(f"{s}.TWSE", DAY1, market="TWSE") for s in syms],
    )
    r2 = run_post_close_session(
        store=store, fetcher=fetcher, symbols=syms, session_date=DAY2,
        official_daily_root=off_root, snapshot_store=snap, budget=budget,
        clock=_clock(f"{DAY2}T08:00:00Z"), pending_recheck_trading_days=5,
    )
    assert r2.status == "pending_official"
    assert r2.pending_recheck["rechecked_days"] == [DAY1]
    assert r2.pending_recheck["outcomes_by_date"] == {DAY1: {"2330": "pass"}}
    assert r2.pending_recheck["skipped_inconsistent_symbol_days"] == 6
    assert len(read_reconciled_rows(store, "2330", DAY1)) == 271
    assert snap.get("2330", "tw_price_1m") is not None

    for s in syms[1:]:
        assert not record_path(store, s, DAY1).exists()
        assert not store.quarantine_path(s, DAY1).exists()
        assert store.symbol_day_status(s, DAY1) == STATUS_ACCEPTED
        assert read_reconciled_rows(store, s, DAY1) == []
        assert snap.get(s, "tw_price_1m") is None


def test_shard_consistency_verification_respects_max_symbol_days_budget(tmp_path, monkeypatch):
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    fetcher = FakeFetcher()
    syms = ["2330", "2317"]

    # Case A: DAY1 (2 valid) + DAY2 (2 valid), max_symbol_days=2 -> only DAY1's 2 shards verified
    store_a = _store(tmp_path / "intraday_a")
    off_a = tmp_path / "official_a"
    for d in (DAY1, DAY2):
        run_post_close_session(
            store=store_a, fetcher=fetcher, symbols=syms, session_date=d,
            official_daily_root=off_a, budget=budget,
            clock=_clock(f"{d}T08:00:00Z"), pending_recheck_trading_days=0,
        )
        _write_official_rows(off_a, d, [_std_official(f"{s}.TWSE", d, market="TWSE") for s in syms])
    _write_official_rows(off_a, DAY3, [_std_official(f"{s}.TWSE", DAY3, market="TWSE") for s in syms])

    verified: list[tuple[str, str]] = []
    orig_verify = intraday_backfill._verify_pending_shard_consistency

    def spy_verify(store_arg, symbol, day_iso, entry):
        verified.append((symbol, day_iso))
        return orig_verify(store_arg, symbol, day_iso, entry)

    monkeypatch.setattr(intraday_backfill, "_verify_pending_shard_consistency", spy_verify)

    ra = run_post_close_session(
        store=store_a, fetcher=fetcher, symbols=syms, session_date=DAY3,
        official_daily_root=off_a, budget=budget,
        clock=_clock(f"{DAY3}T08:00:00Z"),
        pending_recheck_trading_days=5, max_pending_recheck_symbol_days=2,
    )
    assert verified == [("2317", DAY1), ("2330", DAY1)]
    assert ra.pending_recheck["candidate_symbol_days"] == 4
    assert ra.pending_recheck["rechecked_symbol_days"] == 2
    assert ra.pending_recheck["deferred_symbol_days"] == 2
    assert ra.pending_recheck["skipped_inconsistent_symbol_days"] == 0
    assert ra.pending_recheck["cap_reached"] is True

    # Case B: DAY1 (2 tampered shard_sha256) + DAY2 (2 valid), max_symbol_days=2 -> hard cap of 2 verifications
    store_b = _store(tmp_path / "intraday_b")
    off_b = tmp_path / "official_b"
    for d in (DAY1, DAY2):
        run_post_close_session(
            store=store_b, fetcher=fetcher, symbols=syms, session_date=d,
            official_daily_root=off_b, budget=budget,
            clock=_clock(f"{d}T08:00:00Z"), pending_recheck_trading_days=0,
        )
        _write_official_rows(off_b, d, [_std_official(f"{s}.TWSE", d, market="TWSE") for s in syms])
    _write_official_rows(off_b, DAY3, [_std_official(f"{s}.TWSE", DAY3, market="TWSE") for s in syms])

    manifest_d1 = json.loads(store_b.manifest_path(DAY1).read_text(encoding="utf-8"))
    for s in syms:
        manifest_d1["symbols"][s]["shard_sha256"] = "f" * 64
    store_b.manifest_path(DAY1).write_text(json.dumps(manifest_d1, sort_keys=True) + "\n", encoding="utf-8")

    verified.clear()
    rb = run_post_close_session(
        store=store_b, fetcher=fetcher, symbols=syms, session_date=DAY3,
        official_daily_root=off_b, budget=budget,
        clock=_clock(f"{DAY3}T08:00:00Z"),
        pending_recheck_trading_days=5, max_pending_recheck_symbol_days=2,
    )
    assert verified == [("2317", DAY1), ("2330", DAY1)]
    assert rb.pending_recheck["skipped_inconsistent_symbol_days"] == 2
    assert rb.pending_recheck["rechecked_symbol_days"] == 0
    assert rb.pending_recheck["deferred_symbol_days"] == 2
    assert rb.pending_recheck["cap_reached"] is True


@pytest.mark.parametrize("mode", ["run_files", "daily_bars"])
@pytest.mark.parametrize(
    "case,expected_reason",
    [
        ("truncated_json", "unreadable_manifest"),
        ("json_array", "invalid_manifest_type"),
        ("json_null", "invalid_manifest_type"),
        ("wrong_session_date", "invalid_manifest_identity"),
        ("wrong_dataset", "invalid_manifest_identity"),
        ("wrong_schema_version", "invalid_manifest_identity"),
        ("non_dict_symbols", "invalid_manifest_symbols"),
        ("bad_content_hash", "invalid_manifest_integrity"),
    ],
)
def test_untrusted_prior_manifest_skipped_without_affecting_current_or_other_valid_days(
    tmp_path, monkeypatch, mode, case, expected_reason
):
    if mode == "daily_bars":
        pytest.importorskip("pyarrow")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", mode)
    store = _store(tmp_path / "intraday")
    off_root = tmp_path / "official"
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    fetcher = FakeFetcher()
    syms = ["2330"]

    for d in (MON, DAY1):
        run_post_close_session(
            store=store, fetcher=fetcher, symbols=syms, session_date=d,
            official_daily_root=off_root, budget=budget,
            clock=_clock(f"{d}T08:00:00Z"), pending_recheck_trading_days=0,
        )

    mpath = store.manifest_path(DAY1)
    manifest = json.loads(mpath.read_text(encoding="utf-8"))
    if case == "truncated_json":
        mpath.write_text("{truncated", encoding="utf-8")
    elif case == "json_array":
        mpath.write_text("[1]\n", encoding="utf-8")
    elif case == "json_null":
        mpath.write_text("null\n", encoding="utf-8")
    elif case == "wrong_session_date":
        manifest["session_date"] = DAY2
        mpath.write_text(json.dumps(manifest, sort_keys=True) + "\n", encoding="utf-8")
    elif case == "wrong_dataset":
        manifest["dataset"] = "tw_price_daily"
        mpath.write_text(json.dumps(manifest, sort_keys=True) + "\n", encoding="utf-8")
    elif case == "wrong_schema_version":
        manifest["schema_version"] = "tw_price_1m_manifest.v99"
        mpath.write_text(json.dumps(manifest, sort_keys=True) + "\n", encoding="utf-8")
    elif case == "non_dict_symbols":
        manifest["symbols"] = []
        mpath.write_text(json.dumps(manifest, sort_keys=True) + "\n", encoding="utf-8")
    elif case == "bad_content_hash":
        manifest["content_hash"] = "0" * 64
        mpath.write_text(json.dumps(manifest, sort_keys=True) + "\n", encoding="utf-8")
    day1_manifest_before = mpath.read_bytes()

    for d in (MON, DAY1, DAY2):
        _write_official_rows(off_root, d, [_std_official("2330.TWSE", d, market="TWSE")], mode=mode)

    r2 = run_post_close_session(
        store=store, fetcher=fetcher, symbols=syms, session_date=DAY2,
        official_daily_root=off_root, budget=budget,
        clock=_clock(f"{DAY2}T08:00:00Z"), pending_recheck_trading_days=5,
    )
    assert r2.status == "reconciled"
    assert r2.reconciliation_outcomes == {"2330": "pass"}
    assert len(read_reconciled_rows(store, "2330", DAY2)) == 271
    assert r2.pending_recheck["rechecked_days"] == [MON]
    assert r2.pending_recheck["outcomes_by_date"] == {MON: {"2330": "pass"}}
    assert len(read_reconciled_rows(store, "2330", MON)) == 271
    assert DAY1 not in r2.pending_recheck["rechecked_days"]
    assert r2.pending_recheck["skipped_untrusted_manifest_days"] == {DAY1: expected_reason}
    assert r2.compact_outcome()["pending_recheck"]["skipped_untrusted_manifest_days"] == {
        DAY1: expected_reason
    }
    assert mpath.read_bytes() == day1_manifest_before
    assert not record_path(store, "2330", DAY1).exists()
    assert not store.quarantine_path("2330", DAY1).exists()
    assert read_reconciled_rows(store, "2330", DAY1) == []

    # Replay DAY2: 0 extra provider calls, DAY1 still skipped identically, MON/DAY2 byte-identical
    calls_before = list(fetcher.calls)
    mon_rec_before = record_path(store, "2330", MON).read_bytes()
    day2_rec_before = record_path(store, "2330", DAY2).read_bytes()
    r2_replay = run_post_close_session(
        store=store, fetcher=fetcher, symbols=syms, session_date=DAY2,
        official_daily_root=off_root, budget=budget,
        clock=_clock(f"{DAY2}T09:00:00Z"), pending_recheck_trading_days=5,
    )
    assert fetcher.calls == calls_before
    assert r2_replay.pending_recheck["rechecked_days"] == []
    assert r2_replay.pending_recheck["skipped_untrusted_manifest_days"] == {DAY1: expected_reason}
    assert mpath.read_bytes() == day1_manifest_before
    assert not record_path(store, "2330", DAY1).exists()
    assert not store.quarantine_path("2330", DAY1).exists()
    assert record_path(store, "2330", MON).read_bytes() == mon_rec_before
    assert record_path(store, "2330", DAY2).read_bytes() == day2_rec_before


@pytest.mark.parametrize("mode", ["run_files", "daily_bars"])
@pytest.mark.parametrize("sibling_mutation", ["null_entry", "bad_row_count"])
def test_corrupt_sibling_manifest_entry_prevents_partial_quarantine_write(
    tmp_path, monkeypatch, mode, sibling_mutation
):
    if mode == "daily_bars":
        pytest.importorskip("pyarrow")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", mode)
    store = _store(tmp_path / "intraday")
    off_root = tmp_path / "official"
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    fetcher = FakeFetcher()
    syms = ["2317", "2330"]

    run_post_close_session(
        store=store, fetcher=fetcher, symbols=syms, session_date=DAY1,
        official_daily_root=off_root, budget=budget,
        clock=_clock(f"{DAY1}T08:00:00Z"), pending_recheck_trading_days=0,
    )

    mpath = store.manifest_path(DAY1)
    manifest = json.loads(mpath.read_text(encoding="utf-8"))
    if sibling_mutation == "null_entry":
        manifest["symbols"]["2317"] = None
    else:
        manifest["symbols"]["2317"]["row_count"] = "corrupt"
    mpath.write_text(json.dumps(manifest, sort_keys=True) + "\n", encoding="utf-8")
    manifest_before = mpath.read_bytes()

    _write_official_rows(
        off_root,
        DAY1,
        [
            _std_official("2317.TWSE", DAY1, market="TWSE", close=100.0),
            _std_official("2330.TWSE", DAY1, market="TWSE", close=150.0),
        ],
        mode=mode,
    )
    _write_official_rows(
        off_root,
        DAY2,
        [
            _std_official("2317.TWSE", DAY2, market="TWSE", close=100.0),
            _std_official("2330.TWSE", DAY2, market="TWSE", close=100.0),
        ],
        mode=mode,
    )

    r2 = run_post_close_session(
        store=store, fetcher=fetcher, symbols=syms, session_date=DAY2,
        official_daily_root=off_root, budget=budget,
        clock=_clock(f"{DAY2}T08:00:00Z"), pending_recheck_trading_days=5,
    )
    assert r2.status == "reconciled"
    assert r2.reconciliation_outcomes == {"2317": "pass", "2330": "pass"}
    for s in syms:
        assert len(read_reconciled_rows(store, s, DAY2)) == 271
    assert r2.pending_recheck["rechecked_days"] == []
    assert r2.pending_recheck["skipped_untrusted_manifest_days"] == {DAY1: "invalid_manifest_entry"}
    assert r2.compact_outcome()["pending_recheck"]["skipped_untrusted_manifest_days"] == {
        DAY1: "invalid_manifest_entry"
    }
    assert mpath.read_bytes() == manifest_before
    assert not store.quarantine_path("2330", DAY1).exists()
    assert not store.quarantine_path("2317", DAY1).exists()
    assert not record_path(store, "2330", DAY1).exists()
    assert read_reconciled_rows(store, "2330", DAY1) == []

    # Replay DAY2: zero extra provider calls, still no half-write on DAY1, DAY2 byte-identical
    calls_before = list(fetcher.calls)
    day2_recs_before = {s: record_path(store, s, DAY2).read_bytes() for s in syms}
    r2_replay = run_post_close_session(
        store=store, fetcher=fetcher, symbols=syms, session_date=DAY2,
        official_daily_root=off_root, budget=budget,
        clock=_clock(f"{DAY2}T09:00:00Z"), pending_recheck_trading_days=5,
    )
    assert fetcher.calls == calls_before
    assert r2_replay.pending_recheck["rechecked_days"] == []
    assert r2_replay.pending_recheck["skipped_untrusted_manifest_days"] == {
        DAY1: "invalid_manifest_entry"
    }
    assert mpath.read_bytes() == manifest_before
    assert not store.quarantine_path("2330", DAY1).exists()
    assert not store.quarantine_path("2317", DAY1).exists()
    for s, raw in day2_recs_before.items():
        assert record_path(store, s, DAY2).read_bytes() == raw


def test_daily_bars_missing_available_time_falls_back_to_0630z_while_future_stays_pending(
    tmp_path, monkeypatch
):
    pytest.importorskip("pyarrow")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    store = _store(tmp_path / "intraday")
    off_root = tmp_path / "official"
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    fetcher = FakeFetcher()
    syms = ["2330", "2317"]

    run_post_close_session(
        store=store, fetcher=fetcher, symbols=syms, session_date=DAY1,
        official_daily_root=off_root, budget=budget,
        clock=_clock(f"{DAY1}T08:00:00Z"), pending_recheck_trading_days=0,
    )

    row_2330_no_avail = {
        "symbol": "2330.TWSE",
        "date": DAY1,
        "market": "TWSE",
        "open": 100.0,
        "high": 101.0,
        "low": 99.0,
        "close": 100.0,
        "volume": STD_VOLUME,
    }
    _write_official_rows(
        off_root,
        DAY1,
        [
            row_2330_no_avail,
            _std_official("2317.TWSE", DAY1, market="TWSE", avail=f"{DAY2}T12:00:00Z"),
        ],
        mode="daily_bars",
    )
    _write_official_rows(
        off_root,
        DAY2,
        [_std_official(f"{s}.TWSE", DAY2, market="TWSE", avail=f"{DAY2}T06:30:00Z") for s in syms],
        mode="daily_bars",
    )

    day2_now = f"{DAY2}T08:00:00Z"
    r2 = run_post_close_session(
        store=store, fetcher=fetcher, symbols=syms, session_date=DAY2,
        official_daily_root=off_root, budget=budget,
        clock=_clock(day2_now), pending_recheck_trading_days=5,
    )
    assert r2.status == "reconciled"
    assert r2.pending_recheck["outcomes_by_date"] == {
        DAY1: {"2317": "pending_official", "2330": "pass"}
    }
    rec_2330 = read_record(store, "2330", DAY1)
    assert rec_2330 is not None
    assert rec_2330["official_available_at"] == f"{DAY1}T06:30:00Z"
    assert rec_2330["reconciled_at"] == day2_now
    assert rec_2330["bar_availability_ts"] == day2_now
    assert len(read_reconciled_rows(store, "2330", DAY1)) == 271
    assert read_record(store, "2317", DAY1) is None
    assert not store.quarantine_path("2317", DAY1).exists()
    assert store.symbol_day_status("2317", DAY1) == STATUS_ACCEPTED

    calls_before = list(fetcher.calls)
    rec_2330_before = record_path(store, "2330", DAY1).read_bytes()
    later_now = f"{DAY2}T12:30:00Z"
    r2_later = run_post_close_session(
        store=store, fetcher=fetcher, symbols=syms, session_date=DAY2,
        official_daily_root=off_root, budget=budget,
        clock=_clock(later_now), pending_recheck_trading_days=5,
    )
    assert fetcher.calls == calls_before
    assert r2_later.pending_recheck["outcomes_by_date"] == {DAY1: {"2317": "pass"}}
    rec_2317 = read_record(store, "2317", DAY1)
    assert rec_2317 is not None
    assert rec_2317["official_available_at"] == f"{DAY2}T12:00:00Z"
    assert rec_2317["reconciled_at"] == later_now
    assert record_path(store, "2330", DAY1).read_bytes() == rec_2330_before


@pytest.mark.parametrize("mode", ["run_files", "daily_bars"])
@pytest.mark.parametrize("store_mode", ["journal", "sqlite"])
@pytest.mark.parametrize("mutation", ["future_day_bar_end", "missing_bar_end"])
def test_inconsistent_prior_bar_end_skipped_on_replay_without_overwriting_newer_snapshot(
    tmp_path, monkeypatch, mode, store_mode, mutation
):
    if mode == "daily_bars":
        pytest.importorskip("pyarrow")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", mode)
    from services.source_ingestion.connectors.finmind_taiwan import FinMindTaiwanKBarAdapter

    store = _store(tmp_path / "intraday")
    off_root = tmp_path / "official"
    snap_path = tmp_path / ("snap.sqlite" if store_mode == "sqlite" else "snap.jsonl")
    snap = LatestMarketSnapshotStore(snap_path, store_mode=store_mode, max_closes=60)
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    prices = {
        ("2330", DAY1): {"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0},
        ("2330", DAY2): {"open": 105.0, "high": 106.0, "low": 104.0, "close": 105.0},
    }
    fixture_fetcher = _CloseFetcher(prices=prices)
    fetcher = _CloseFetcher(prices=prices)

    payload, qmeta = fixture_fetcher.fetch_kbar("2330", DAY1)
    norm = FinMindTaiwanKBarAdapter().normalize_kbar_payload(
        payload, symbol="2330", session_date=DAY1, fetched_at=f"{DAY1}T08:00:00Z", quota_meta=qmeta,
    )
    rows = [dict(r.metadata["normalized_row"]) for r in norm.records]
    assert len(rows) == 271
    if mutation == "future_day_bar_end":
        rows[-1]["bar_end"] = f"{DAY2}T13:31:00+08:00"
    else:
        rows[-1].pop("bar_end")
    put_res = store.put_symbol_day("2330", DAY1, rows)
    assert put_res.status == "written"

    _write_official_rows(
        off_root,
        DAY2,
        [_std_official("2330.TWSE", DAY2, market="TWSE", open=105.0, high=106.0, low=104.0, close=105.0)],
        mode=mode,
    )
    r2 = run_post_close_session(
        store=store, fetcher=fetcher, symbols=["2330"], session_date=DAY2,
        official_daily_root=off_root, snapshot_store=snap, budget=budget,
        clock=_clock(f"{DAY2}T08:00:00Z"),
        pending_recheck_trading_days=5, max_pending_recheck_symbol_days=60,
    )
    assert r2.status == "reconciled"
    assert r2.reconciliation_outcomes == {"2330": "pass"}
    assert r2.pending_recheck["rechecked_days"] == []
    assert r2.pending_recheck["rechecked_symbol_days"] == 0
    assert r2.pending_recheck["skipped_inconsistent_symbol_days"] == 1
    assert not record_path(store, "2330", DAY1).exists()
    assert not store.quarantine_path("2330", DAY1).exists()

    before_snap = snap.get("2330", "tw_price_1m")
    assert before_snap is not None
    assert before_snap.points[-1].event_time == f"{DAY2}T05:31:00Z"
    assert before_snap.points[-1].close == 105.0
    assert before_snap.points[-1].ingest_run_id == f"intraday-reconcile-{DAY2}"

    # Late arrival of DAY1 official row, then replay DAY2
    _write_official_rows(
        off_root,
        DAY1,
        [_std_official("2330.TWSE", DAY1, market="TWSE", open=100.0, high=101.0, low=99.0, close=100.0)],
        mode=mode,
    )
    calls_before = list(fetcher.calls)
    day1_manifest_before = store.manifest_path(DAY1).read_bytes()
    day2_rec_before = record_path(store, "2330", DAY2).read_bytes()
    journal_size_before = snap_path.stat().st_size if store_mode == "journal" else None

    r2_replay = run_post_close_session(
        store=store, fetcher=fetcher, symbols=["2330"], session_date=DAY2,
        official_daily_root=off_root, snapshot_store=snap, budget=budget,
        clock=_clock(f"{DAY2}T09:00:00Z"),
        pending_recheck_trading_days=5, max_pending_recheck_symbol_days=60,
    )
    assert fetcher.calls == calls_before
    assert r2_replay.pending_recheck["skipped_inconsistent_symbol_days"] == 1
    assert r2_replay.compact_outcome()["pending_recheck"]["skipped_inconsistent_symbol_days"] == 1
    assert r2_replay.pending_recheck["rechecked_days"] == []
    assert r2_replay.pending_recheck["rechecked_symbol_days"] == 0
    assert r2_replay.pending_recheck["projection"]["projected_symbol_days"] == 0
    assert r2_replay.pending_recheck["projection"]["updated_snapshot_count"] == 0

    assert not record_path(store, "2330", DAY1).exists()
    assert not store.quarantine_path("2330", DAY1).exists()
    assert store.symbol_day_status("2330", DAY1) == STATUS_ACCEPTED
    assert read_reconciled_rows(store, "2330", DAY1) == []
    assert store.manifest_path(DAY1).read_bytes() == day1_manifest_before

    after_snap = snap.get("2330", "tw_price_1m")
    assert after_snap == before_snap
    assert after_snap.points[-1].event_time == f"{DAY2}T05:31:00Z"
    assert after_snap.points[-1].close == 105.0
    assert after_snap.points[-1].ingest_run_id == f"intraday-reconcile-{DAY2}"
    if store_mode == "journal":
        assert snap_path.stat().st_size == journal_size_before
    assert snap.get("2330") is None
    assert record_path(store, "2330", DAY2).read_bytes() == day2_rec_before


def test_parse_taipei_session_minute_strict_format_and_overflow():
    for valid in (
        f"{DAY1}T13:31:00+08:00",
        f"{DAY1}T05:31:00Z",
        f"{DAY1}T13:31:00+0800",
        f"{DAY1} 13:31:00+08:00",
        f"{DAY1}T13:31+08:00",
        f"{DAY1}T13:31:00.000000+08:00",
        f"{DAY1}T13:31:00.0000000+08:00",
    ):
        parsed = _parse_taipei_session_minute(valid, DAY1)
        assert parsed is not None, valid
        assert parsed.date().isoformat() == DAY1
        assert parsed.hour == 13 and parsed.minute == 31
        assert parsed.second == 0 and parsed.microsecond == 0

    for invalid, day in (
        ("9999-12-31T23:59:00Z", "9999-12-31"),
        ("0001-01-01T00:00:00+08:00", DAY1),
        ("0001-01-01T00:00:00+08:00", "0001-01-01"),
        (f"{DAY1}T13:31:00+07:60", DAY1),
        (f"{DAY1}T13:31:00-07:60", DAY1),
        (f"{DAY1}T13:31:00+0760", DAY1),
        (f"{DAY1}T13:31:00+24:00", DAY1),
        (f"{DAY1}T13:31:00.0000001+08:00", DAY1),
        (f"{DAY1}T13:31:00.00000001+08:00", DAY1),
        (f"{DAY1}T13:31:00.000001+08:00", DAY1),
        (f"{DAY1}T13:31:30+08:00", DAY1),
        (f"{DAY1}T13:31:00+08:00:00", DAY1),
        (f"{DAY1}T13:31:00+08:00:00.0000001", DAY1),
        (f"{DAY1}T13:31:00,0000001+08:00", DAY1),
        ("20261110T133100+0800", DAY1),
        ("2026-W46-2T13:31:00+08:00", DAY1),
        (f"{DAY1}t13:31:00+08:00", DAY1),
        (f"{DAY1}T05:31:00z", DAY1),
        (f" {DAY1}T13:31:00+08:00", DAY1),
        (f"{DAY1}T13:31:00+08:00\n", DAY1),
        (f"{DAY1}T13:31:00", DAY1),
        (None, DAY1),
        (123, DAY1),
    ):
        assert _parse_taipei_session_minute(invalid, day) is None, (invalid, day)


@pytest.mark.parametrize("mode", ["run_files", "daily_bars"])
@pytest.mark.parametrize(
    "mutation",
    ["tz_overflow_bar_end", "invalid_offset_minute_bar_end", "sub_microsecond_bar_end"],
)
def test_strict_prior_bar_end_overflow_offset_and_precision_both_readers_and_replay(
    tmp_path, monkeypatch, mode, mutation
):
    if mode == "daily_bars":
        pytest.importorskip("pyarrow")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", mode)
    from services.source_ingestion.connectors.finmind_taiwan import FinMindTaiwanKBarAdapter

    store = _store(tmp_path / "intraday")
    off_root = tmp_path / "official"
    snap_path = tmp_path / "snap.jsonl"
    snap = LatestMarketSnapshotStore(snap_path, max_closes=60)
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    prices = {
        ("2330", DAY1): {"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0},
        ("2317", DAY1): {"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0},
        ("2330", DAY2): {"open": 105.0, "high": 106.0, "low": 104.0, "close": 105.0},
        ("2317", DAY2): {"open": 105.0, "high": 106.0, "low": 104.0, "close": 105.0},
    }
    fixture_fetcher = _CloseFetcher(prices=prices)
    fetcher = _CloseFetcher(prices=prices)
    adapter = FinMindTaiwanKBarAdapter()
    syms = ["2330", "2317"]

    for sym in syms:
        payload, qmeta = fixture_fetcher.fetch_kbar(sym, DAY1)
        norm = adapter.normalize_kbar_payload(
            payload, symbol=sym, session_date=DAY1, fetched_at=f"{DAY1}T08:00:00Z", quota_meta=qmeta,
        )
        rows = [dict(r.metadata["normalized_row"]) for r in norm.records]
        assert len(rows) == 271
        if sym == "2330":
            if mutation == "tz_overflow_bar_end":
                rows[-1]["bar_end"] = "9999-12-31T23:59:00Z"
            elif mutation == "invalid_offset_minute_bar_end":
                rows[-1]["bar_end"] = f"{DAY1}T13:31:00+07:60"
            else:
                rows[-1]["bar_end"] = f"{DAY1}T13:31:00.0000001+08:00"
        assert store.put_symbol_day(sym, DAY1, rows).status == "written"

    r1 = run_post_close_session(
        store=store, fetcher=fetcher, symbols=syms, session_date=DAY1,
        official_daily_root=off_root, snapshot_store=snap, budget=budget,
        clock=_clock(f"{DAY1}T08:00:00Z"),
        pending_recheck_trading_days=5,
    )
    assert r1.status == "pending_official"
    assert r1.reconciliation_outcomes == {"2317": "pending_official", "2330": "pending_official"}
    for sym in syms:
        assert not record_path(store, sym, DAY1).exists()
        assert not store.quarantine_path(sym, DAY1).exists()

    _write_official_rows(
        off_root,
        DAY1,
        [_std_official(f"{s}.TWSE", DAY1, market="TWSE", open=100.0, high=101.0, low=99.0, close=100.0) for s in syms],
        mode=mode,
    )
    _write_official_rows(
        off_root,
        DAY2,
        [_std_official(f"{s}.TWSE", DAY2, market="TWSE", open=105.0, high=106.0, low=104.0, close=105.0) for s in syms],
        mode=mode,
    )

    r2 = run_post_close_session(
        store=store, fetcher=fetcher, symbols=syms, session_date=DAY2,
        official_daily_root=off_root, snapshot_store=snap, budget=budget,
        clock=_clock(f"{DAY2}T08:00:00Z"),
        pending_recheck_trading_days=5,
    )
    assert r2.status == "reconciled"
    assert r2.reconciliation_outcomes == {"2317": "pass", "2330": "pass"}
    for sym in syms:
        assert len(read_reconciled_rows(store, sym, DAY2)) == 271

    assert r2.pending_recheck["rechecked_days"] == [DAY1]
    assert r2.pending_recheck["outcomes_by_date"] == {DAY1: {"2317": "pass"}}
    assert len(read_reconciled_rows(store, "2317", DAY1)) == 271

    assert r2.pending_recheck["skipped_inconsistent_symbol_days"] == 1
    assert r2.compact_outcome()["pending_recheck"]["skipped_inconsistent_symbol_days"] == 1
    assert not record_path(store, "2330", DAY1).exists()
    assert not store.quarantine_path("2330", DAY1).exists()
    assert store.symbol_day_status("2330", DAY1) == STATUS_ACCEPTED
    assert read_reconciled_rows(store, "2330", DAY1) == []

    snap_2330 = snap.get("2330", "tw_price_1m")
    assert snap_2330 is not None
    assert snap_2330.points[-1].event_time == f"{DAY2}T05:31:00Z"
    assert snap_2330.points[-1].close == 105.0
    assert snap_2330.points[-1].ingest_run_id == f"intraday-reconcile-{DAY2}"

    calls_before = list(fetcher.calls)
    day2_recs_before = {s: record_path(store, s, DAY2).read_bytes() for s in syms}
    day1_2317_rec_before = record_path(store, "2317", DAY1).read_bytes()
    journal_size_before = snap_path.stat().st_size

    r2_replay = run_post_close_session(
        store=store, fetcher=fetcher, symbols=syms, session_date=DAY2,
        official_daily_root=off_root, snapshot_store=snap, budget=budget,
        clock=_clock(f"{DAY2}T09:00:00Z"),
        pending_recheck_trading_days=5,
    )
    assert fetcher.calls == calls_before
    assert r2_replay.status == "reconciled"
    assert r2_replay.reconciliation_outcomes == {"2317": "pass", "2330": "pass"}
    assert r2_replay.pending_recheck["rechecked_days"] == []
    assert r2_replay.pending_recheck["skipped_inconsistent_symbol_days"] == 1
    assert not record_path(store, "2330", DAY1).exists()
    assert not store.quarantine_path("2330", DAY1).exists()
    assert read_reconciled_rows(store, "2330", DAY1) == []
    assert len(read_reconciled_rows(store, "2330", DAY2)) == 271
    assert len(read_reconciled_rows(store, "2317", DAY1)) == 271
    for sym, raw in day2_recs_before.items():
        assert record_path(store, sym, DAY2).read_bytes() == raw
    assert record_path(store, "2317", DAY1).read_bytes() == day1_2317_rec_before
    assert snap_path.stat().st_size == journal_size_before


def test_prior_shard_timestamp_and_symbol_boundary_validation(tmp_path):
    from services.source_ingestion.connectors.finmind_taiwan import FinMindTaiwanKBarAdapter

    store = _store(tmp_path / "intraday")
    off_root = tmp_path / "official"
    snap = LatestMarketSnapshotStore(tmp_path / "snap.jsonl", max_closes=60)
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    adapter = FinMindTaiwanKBarAdapter()
    fixture_fetcher = _CloseFetcher()
    fetcher = _CloseFetcher()

    valid_syms = ["2330", "2303"]
    invalid_syms = [
        "2317", "2412", "2454", "2881", "2882", "2883", "2884", "2885", "2886",
        "2887", "2888", "2889", "2890",
    ]
    all_syms = valid_syms + invalid_syms

    for sym in all_syms:
        payload, qmeta = fixture_fetcher.fetch_kbar(sym, DAY1)
        norm = adapter.normalize_kbar_payload(
            payload, symbol=sym, session_date=DAY1, fetched_at=f"{DAY1}T08:00:00Z", quota_meta=qmeta,
        )
        rows = [dict(r.metadata["normalized_row"]) for r in norm.records]
        assert len(rows) == 271
        if sym == "2303":
            for r in rows:
                r["bar_start"] = (
                    datetime.fromisoformat(r["bar_start"]).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
                )
                r["bar_end"] = (
                    datetime.fromisoformat(r["bar_end"]).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
                )
        elif sym == "2317":
            rows[-1]["bar_end"] = f"{DAY1}T13:31:00"
        elif sym == "2412":
            rows[-1]["bar_start"] = f"{DAY1}T13:30:00"
        elif sym == "2454":
            rows[-1]["bar_end"] = f"{DAY1}T13:32:00+08:00"
        elif sym == "2881":
            rows[-1]["bar_end"] = f"{DAY1}T13:31:30+08:00"
        elif sym == "2882":
            rows[0]["bar_start"] = f"{MON}T13:30:00+08:00"
            rows[0]["bar_end"] = f"{MON}T13:31:00+08:00"
        elif sym == "2883":
            rows[-1]["bar_start"] = f"{DAY1}T23:59:00+08:00"
            rows[-1]["bar_end"] = f"{DAY2}T00:00:00+08:00"
        elif sym == "2884":
            rows[-1]["bar_end"] = None
        elif sym == "2885":
            rows[0]["bar_start"] = f"{DAY1}T01:00:00Z"
            rows[0]["bar_end"] = f"{DAY1}T01:01:00Z"
            rows[1]["bar_start"] = f"{DAY1}T09:00:00+08:00"
            rows[1]["bar_end"] = f"{DAY1}T09:01:00+08:00"
        elif sym == "2886":
            rows[0]["symbol"] = 2886
        elif sym == "2887":
            rows[-1]["bar_start"] = "9999-12-31T23:59:00Z"
        elif sym == "2888":
            rows[-1]["bar_end"] = "0001-01-01T00:00:00+08:00"
        elif sym == "2889":
            rows[-1]["bar_start"] = f"{DAY1}T13:30:00+07:60"
        elif sym == "2890":
            rows[-1]["bar_start"] = f"{DAY1}T13:30:00.0000001+08:00"
        assert store.put_symbol_day(sym, DAY1, rows).status == "written"

    # Official rows only for DAY1 so DAY2 stays pending and snapshot proves which DAY1 symbols projected
    _write_official_rows(
        off_root, DAY1, [_std_official(f"{s}.TWSE", DAY1, market="TWSE") for s in all_syms],
    )
    r2 = run_post_close_session(
        store=store, fetcher=fetcher, symbols=all_syms, session_date=DAY2,
        official_daily_root=off_root, snapshot_store=snap, budget=budget,
        clock=_clock(f"{DAY2}T08:00:00Z"),
        pending_recheck_trading_days=5,
    )
    assert r2.status == "pending_official"
    assert r2.pending_recheck["rechecked_days"] == [DAY1]
    assert r2.pending_recheck["outcomes_by_date"] == {DAY1: {s: "pass" for s in valid_syms}}
    assert r2.pending_recheck["skipped_inconsistent_symbol_days"] == len(invalid_syms)

    for s in valid_syms:
        assert len(read_reconciled_rows(store, s, DAY1)) == 271
        assert snap.get(s, "tw_price_1m") is not None
    for s in invalid_syms:
        assert not record_path(store, s, DAY1).exists()
        assert not store.quarantine_path(s, DAY1).exists()
        assert store.symbol_day_status(s, DAY1) == STATUS_ACCEPTED
        assert read_reconciled_rows(store, s, DAY1) == []
        assert snap.get(s, "tw_price_1m") is None


def test_prior_shard_fetched_at_and_stored_at_fallback_validation(tmp_path):
    from services.source_ingestion.connectors.finmind_taiwan import FinMindTaiwanKBarAdapter

    store = _store(tmp_path / "intraday")
    off_root = tmp_path / "official"
    snap = LatestMarketSnapshotStore(tmp_path / "snap.jsonl", max_closes=60)
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    adapter = FinMindTaiwanKBarAdapter()
    fixture_fetcher = _CloseFetcher()
    fetcher = _CloseFetcher()

    pass_syms = ["2303", "2317", "2330"]
    pending_syms = ["2412"]
    overflow_syms = ["2454", "2881", "2882", "2883", "2884"]
    all_syms = pass_syms + pending_syms + overflow_syms
    manifest_stored_at_overrides: dict[str, str | None] = {}

    for sym in all_syms:
        payload, qmeta = fixture_fetcher.fetch_kbar(sym, DAY1)
        norm = adapter.normalize_kbar_payload(
            payload, symbol=sym, session_date=DAY1, fetched_at=f"{DAY1}T08:00:00Z", quota_meta=qmeta,
        )
        rows = [dict(r.metadata["normalized_row"]) for r in norm.records]
        assert len(rows) == 271
        if sym == "2330":
            for row in rows[:-1]:
                row["fetched_at"] = f"{DAY1}T08:00:12.345678Z"
            rows[-1]["fetched_at"] = f"{DAY2}T16:00:12.654321+08:00"
        elif sym == "2303":
            for row in rows:
                row.pop("fetched_at", None)
            manifest_stored_at_overrides[sym] = f"{DAY1}T08:00:12.654321Z"
        elif sym == "2317":
            manifest_stored_at_overrides[sym] = "0001-01-01T00:00:00+08:00"
        elif sym == "2412":
            for row in rows:
                row.pop("fetched_at", None)
            manifest_stored_at_overrides[sym] = None
        elif sym == "2454":
            rows[-1]["fetched_at"] = "0001-01-01T00:00:00+08:00"
        elif sym == "2881":
            rows[-1]["fetched_at"] = "9999-12-31T23:59:59-01:00"
        elif sym == "2882":
            rows[-1]["fetched_at"] = "0001-01-01T00:00:00"
        elif sym == "2883":
            for row in rows:
                row.pop("fetched_at", None)
            manifest_stored_at_overrides[sym] = "0001-01-01T00:00:00+08:00"
        elif sym == "2884":
            for row in rows:
                row["fetched_at"] = "not-a-timestamp"
            manifest_stored_at_overrides[sym] = "9999-12-31T23:59:59-01:00"
        assert store.put_symbol_day(sym, DAY1, rows).status == "written"

    manifest = json.loads(store.manifest_path(DAY1).read_text(encoding="utf-8"))
    for sym, override in manifest_stored_at_overrides.items():
        manifest["symbols"][sym]["stored_at"] = override
    store.manifest_path(DAY1).write_text(
        json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )

    _write_official_rows(
        off_root, DAY1, [_std_official(f"{s}.TWSE", DAY1, market="TWSE") for s in all_syms],
    )
    r2 = run_post_close_session(
        store=store, fetcher=fetcher, symbols=all_syms, session_date=DAY2,
        official_daily_root=off_root, snapshot_store=snap, budget=budget,
        clock=_clock(f"{DAY2}T09:00:00Z"),
        pending_recheck_trading_days=5,
    )
    assert r2.status == "pending_official"
    assert r2.pending_recheck["skipped_untrusted_manifest_days"] == {}
    assert r2.pending_recheck["skipped_inconsistent_symbol_days"] == len(overflow_syms)
    assert r2.pending_recheck["rechecked_days"] == [DAY1]
    assert r2.pending_recheck["outcomes_by_date"] == {
        DAY1: {"2303": "pass", "2317": "pass", "2330": "pass", "2412": "pending_official"}
    }

    assert read_record(store, "2330", DAY1)["fetched_at"] == f"{DAY2}T08:00:12.654321Z"
    assert read_record(store, "2303", DAY1)["fetched_at"] == f"{DAY1}T08:00:12.654321Z"
    for sym in pass_syms:
        assert len(read_reconciled_rows(store, sym, DAY1)) == 271
        assert snap.get(sym, "tw_price_1m") is not None

    for sym in pending_syms + overflow_syms:
        assert not record_path(store, sym, DAY1).exists()
        assert not store.quarantine_path(sym, DAY1).exists()
        assert store.symbol_day_status(sym, DAY1) == STATUS_ACCEPTED
        assert read_reconciled_rows(store, sym, DAY1) == []
        assert snap.get(sym, "tw_price_1m") is None


@pytest.mark.parametrize("mode", ["run_files", "daily_bars"])
@pytest.mark.parametrize("mutation", ["row_fetched_at_overflow", "stored_at_fallback_overflow"])
def test_scheduled_owner_path_skips_prior_fetched_at_overflow_and_advances_watermark(
    tmp_path, monkeypatch, mode, mutation
):
    if mode == "daily_bars":
        pytest.importorskip("pyarrow")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", mode)
    from services.source_ingestion import intraday_backfill as ib
    from services.source_ingestion.connectors.finmind_taiwan import (
        FinMindLiveFetcher,
        FinMindTaiwanKBarAdapter,
    )

    rt, client, intraday_root, market_root, _budget = _setup_scheduled_intraday_app(tmp_path, monkeypatch)
    store = IntradayStore(intraday_root)
    now_state = {"dt": datetime(2026, 11, 10, 8, 0, tzinfo=timezone.utc)}
    monkeypatch.setattr(ib, "_utc_now", lambda: now_state["dt"])

    prices = {
        ("2330", DAY1): {"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0},
        ("2454", DAY1): {"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0},
        ("2330", DAY2): {"open": 105.0, "high": 106.0, "low": 104.0, "close": 105.0},
        ("2454", DAY2): {"open": 105.0, "high": 106.0, "low": 104.0, "close": 105.0},
    }
    fixture_fetcher = _CloseFetcher(prices=prices)
    live_fetcher = _CloseFetcher(prices=prices)
    adapter = FinMindTaiwanKBarAdapter()
    calls: list[tuple[str, str]] = []

    def fake_fetch(self, symbol: str, day: str):
        calls.append((symbol, day))
        return live_fetcher.fetch_kbar(symbol, day)

    monkeypatch.setattr(FinMindLiveFetcher, "fetch_kbar", fake_fetch)

    for sym in ("2330", "2454"):
        payload, qmeta = fixture_fetcher.fetch_kbar(sym, DAY1)
        norm = adapter.normalize_kbar_payload(
            payload, symbol=sym, session_date=DAY1, fetched_at=f"{DAY1}T08:00:00Z", quota_meta=qmeta,
        )
        rows = [dict(r.metadata["normalized_row"]) for r in norm.records]
        assert len(rows) == 271
        if sym == "2330":
            if mutation == "row_fetched_at_overflow":
                rows[-1]["fetched_at"] = "0001-01-01T00:00:00+08:00"
            else:
                for row in rows:
                    row.pop("fetched_at", None)
        assert store.put_symbol_day(sym, DAY1, rows).status == "written"

    if mutation == "stored_at_fallback_overflow":
        manifest = json.loads(store.manifest_path(DAY1).read_text(encoding="utf-8"))
        manifest["symbols"]["2330"]["stored_at"] = "0001-01-01T00:00:00+08:00"
        store.manifest_path(DAY1).write_text(
            json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )

    members = [{"symbol": "2330", "tier": "core_universe"}, {"symbol": "2454", "tier": "core_universe"}]

    # Day 1 scheduled run: official absent -> pending_official, watermark None
    client.post("/api/source-ingest/active-universe/schedule", json={"run_date": DAY1, "members": members, "enqueue": True})
    run1 = client.post("/api/source-ingest/run-scheduled", json={})
    assert run1.status_code == 200 and run1.json()["failed"] == []
    assert rt.store.get_watermark("tw-finmind-kbar-1m").value is None
    for sym in ("2330", "2454"):
        assert not record_path(store, sym, DAY1).exists()
        assert not store.quarantine_path(sym, DAY1).exists()

    # Day 2 scheduled run: official arrives for both DAY1 and DAY2
    _write_official_rows(
        market_root,
        DAY1,
        [_std_official(f"{s}.TWSE", DAY1, market="TWSE", open=100.0, high=101.0, low=99.0, close=100.0) for s in ("2330", "2454")],
        mode=mode,
    )
    _write_official_rows(
        market_root,
        DAY2,
        [_std_official(f"{s}.TWSE", DAY2, market="TWSE", open=105.0, high=106.0, low=104.0, close=105.0) for s in ("2330", "2454")],
        mode=mode,
    )
    now_state["dt"] = datetime(2026, 11, 11, 8, 0, tzinfo=timezone.utc)
    client.post("/api/source-ingest/active-universe/schedule", json={"run_date": DAY2, "members": members, "enqueue": True})
    run2 = client.post("/api/source-ingest/run-scheduled", json={})
    assert run2.status_code == 200 and run2.json()["failed"] == []
    outcome2 = rt.connector_store.get_fetch_state("tw-finmind-kbar-1m")["intraday_outcome"]
    assert outcome2["status"] == "reconciled"
    assert outcome2["pending_recheck"]["rechecked_days"] == [DAY1]
    assert outcome2["pending_recheck"]["outcome_counts"] == {"pass": 1}
    assert outcome2["pending_recheck"]["skipped_inconsistent_symbol_days"] == 1
    assert outcome2["pending_recheck"]["skipped_untrusted_manifest_days"] == {}
    assert rt.store.get_watermark("tw-finmind-kbar-1m").value == DAY2
    assert len(read_reconciled_rows(store, "2330", DAY2)) == 271
    assert len(read_reconciled_rows(store, "2454", DAY2)) == 271
    assert record_path(store, "2454", DAY1).exists()
    assert len(read_reconciled_rows(store, "2454", DAY1)) == 271
    assert not record_path(store, "2330", DAY1).exists()
    assert not store.quarantine_path("2330", DAY1).exists()
    assert store.symbol_day_status("2330", DAY1) == STATUS_ACCEPTED
    assert read_reconciled_rows(store, "2330", DAY1) == []

    snap_2330 = rt.latest_market_snapshot_store.get("2330", "tw_price_1m")
    assert snap_2330 is not None
    assert snap_2330.points[-1].event_time == f"{DAY2}T05:31:00Z"
    assert snap_2330.points[-1].close == 105.0
    assert snap_2330.points[-1].ingest_run_id == f"intraday-reconcile-{DAY2}"

    # Day 2 replay: 0 extra provider calls, abnormal 2330 DAY1 still skipped, watermark stays DAY2
    calls_before = list(calls)
    day1_manifest_before = store.manifest_path(DAY1).read_bytes()
    day2_recs_before = {s: record_path(store, s, DAY2).read_bytes() for s in ("2330", "2454")}
    day1_2454_rec_before = record_path(store, "2454", DAY1).read_bytes()
    snap_2330_before = snap_2330

    now_state["dt"] = datetime(2026, 11, 11, 9, 0, tzinfo=timezone.utc)
    client.post("/api/source-ingest/active-universe/schedule", json={"run_date": DAY2, "members": members, "enqueue": True})
    run3 = client.post("/api/source-ingest/run-scheduled", json={})
    assert run3.status_code == 200 and run3.json()["failed"] == []
    assert calls == calls_before
    outcome3 = rt.connector_store.get_fetch_state("tw-finmind-kbar-1m")["intraday_outcome"]
    assert outcome3["status"] == "reconciled"
    assert outcome3["pending_recheck"]["rechecked_days"] == []
    assert outcome3["pending_recheck"]["rechecked_symbol_days"] == 0
    assert outcome3["pending_recheck"]["skipped_inconsistent_symbol_days"] == 1
    assert rt.store.get_watermark("tw-finmind-kbar-1m").value == DAY2
    assert not record_path(store, "2330", DAY1).exists()
    assert not store.quarantine_path("2330", DAY1).exists()
    assert read_reconciled_rows(store, "2330", DAY1) == []
    assert store.manifest_path(DAY1).read_bytes() == day1_manifest_before
    for sym, raw in day2_recs_before.items():
        assert record_path(store, sym, DAY2).read_bytes() == raw
    assert record_path(store, "2454", DAY1).read_bytes() == day1_2454_rec_before
    assert rt.latest_market_snapshot_store.get("2330", "tw_price_1m") == snap_2330_before


def test_intraday_store_read_verified_shard_rows_integrity_and_bounds(tmp_path):
    """IntradayStore.read_verified_shard_rows verifies bytes, bounds, isolation, and content read-only."""
    from services.source_ingestion.connectors.finmind_taiwan import FinMindTaiwanKBarAdapter
    from services.source_ingestion.intraday_store import _canonical, _content_of, _gz_bytes, _sha256

    store = _store(tmp_path / "intraday")
    adapter = FinMindTaiwanKBarAdapter()
    fetcher = _CloseFetcher({("2330", DAY1): {"close": 100.0}})
    payload, meta = fetcher.fetch_kbar("2330", DAY1)
    norm = adapter.normalize_kbar_payload(payload, symbol="2330", session_date=DAY1, fetched_at=meta["fetched_at"])
    rows = [dict(r.metadata["normalized_row"]) for r in norm.records]
    store.put_symbol_day("2330", DAY1, rows)

    manifest_before = store.manifest_path(DAY1).read_bytes()
    shard_before = store.shard_path("2330", DAY1).read_bytes()
    manifest = store.read_manifest(DAY1)
    entry = dict(manifest["symbols"]["2330"])

    # Valid reads: both manifest_entry=None and explicit manifest_entry, strictly read-only.
    got_auto = store.read_verified_shard_rows("2330", DAY1)
    got_explicit = store.read_verified_shard_rows("2330", DAY1, manifest_entry=entry)
    assert got_auto == got_explicit
    assert len(got_auto) == 271
    assert got_auto[0]["symbol"] == "2330" and got_auto[0]["session_date"] == DAY1
    assert store.manifest_path(DAY1).read_bytes() == manifest_before
    assert store.shard_path("2330", DAY1).read_bytes() == shard_before
    assert not store.quarantine_path("2330", DAY1).exists()

    # Invalid bounds raise ValueError.
    with pytest.raises(ValueError):
        store.read_verified_shard_rows("2330", DAY1, max_compressed_bytes=0)
    with pytest.raises(ValueError):
        store.read_verified_shard_rows("2330", DAY1, max_decompressed_bytes=0)

    # Size caps fail closed without mutation.
    assert store.read_verified_shard_rows("2330", DAY1, max_compressed_bytes=len(shard_before) - 1) is None
    raw_len = len(gzip.decompress(shard_before))
    assert store.read_verified_shard_rows("2330", DAY1, max_decompressed_bytes=raw_len - 1) is None

    # Manifest-level mismatches.
    assert store.read_verified_shard_rows("2330", DAY1, manifest_entry={**entry, "status": STATUS_QUARANTINED}) is None
    assert store.read_verified_shard_rows("2330", DAY1, manifest_entry={**entry, "row_count": 270}) is None
    assert store.read_verified_shard_rows("2330", DAY1, manifest_entry={**entry, "row_count": True}) is None
    assert store.read_verified_shard_rows("2330", DAY1, manifest_entry={**entry, "shard": "OTHER.jsonl.gz"}) is None
    assert store.read_verified_shard_rows("2330", DAY1, manifest_entry={**entry, "first_bar_start": "2026-11-10T09:01:00+08:00"}) is None
    assert store.read_verified_shard_rows("2330", DAY1, manifest_entry={**entry, "last_bar_start": "2026-11-10T13:29:00+08:00"}) is None
    assert store.read_verified_shard_rows("2330", DAY1, manifest_entry={**entry, "content_hash": "0" * 64}) is None
    assert store.read_verified_shard_rows("2330", DAY1, manifest_entry={**entry, "shard_sha256": "0" * 64}) is None

    # Row-level invariants (re-hashed shard so failure proves structural check, not hash mismatch).
    def _rewrite_with_rows(bad_rows: list[dict[str, Any]]) -> dict[str, Any]:
        payload_bytes = _gz_bytes(_canonical(r) for r in bad_rows)
        ch = _sha256(_canonical([[r["bar_start"], *_content_of(r)] for r in bad_rows]))
        store.shard_path("2330", DAY1).write_bytes(payload_bytes)
        return {
            **entry,
            "row_count": len(bad_rows),
            "first_bar_start": bad_rows[0]["bar_start"],
            "last_bar_start": bad_rows[-1]["bar_start"],
            "content_hash": ch,
            "shard_sha256": _sha256(payload_bytes),
        }

    bad_sym = [dict(r) for r in rows]
    bad_sym[0]["symbol"] = "2454"
    assert store.read_verified_shard_rows("2330", DAY1, manifest_entry=_rewrite_with_rows(bad_sym)) is None

    bad_sym_type = [dict(r) for r in rows]
    bad_sym_type[0]["symbol"] = 2330
    assert store.read_verified_shard_rows("2330", DAY1, manifest_entry=_rewrite_with_rows(bad_sym_type)) is None

    bad_day = [dict(r) for r in rows]
    bad_day[0]["session_date"] = DAY2
    assert store.read_verified_shard_rows("2330", DAY1, manifest_entry=_rewrite_with_rows(bad_day)) is None

    unsorted = list(rows)
    unsorted[0], unsorted[1] = unsorted[1], unsorted[0]
    assert store.read_verified_shard_rows("2330", DAY1, manifest_entry=_rewrite_with_rows(unsorted)) is None

    dup = list(rows)
    dup[1] = dict(dup[0])
    assert store.read_verified_shard_rows("2330", DAY1, manifest_entry=_rewrite_with_rows(dup)) is None

    # Tampered shard bytes vs original entry.
    store.shard_path("2330", DAY1).write_bytes(shard_before + b"x")
    assert store.read_verified_shard_rows("2330", DAY1, manifest_entry=entry) is None

    # Symlink shard path rejected.
    target = tmp_path / "outside.jsonl.gz"
    target.write_bytes(shard_before)
    shard_path = store.shard_path("2330", DAY1)
    shard_path.unlink()
    shard_path.symlink_to(target)
    assert store.read_verified_shard_rows("2330", DAY1, manifest_entry=entry) is None

    # Restore real shard, then verify quarantine file and symlink quarantine path reject read.
    shard_path.unlink()
    shard_path.write_bytes(shard_before)
    q_path = store.quarantine_path("2330", DAY1)
    q_path.parent.mkdir(parents=True, exist_ok=True)
    q_path.write_text("{}\n", encoding="utf-8")
    assert store.read_verified_shard_rows("2330", DAY1, manifest_entry=entry) is None
    q_path.unlink()
    q_target = tmp_path / "q.json"
    q_target.write_text("{}\n", encoding="utf-8")
    q_path.symlink_to(q_target)
    assert store.read_verified_shard_rows("2330", DAY1, manifest_entry=entry) is None
    q_path.unlink()

    # Manifest/shard/quarantine unchanged after restoration check.
    assert store.read_verified_shard_rows("2330", DAY1, manifest_entry=entry) == got_explicit
    assert store.manifest_path(DAY1).read_bytes() == manifest_before


def test_daily_bars_direct_dataset_dir_resolves_components_root_once(tmp_path, monkeypatch):
    """Direct normalized/tw_price_daily root resolves volume_components once via OfficialDaily."""
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    store = _store(tmp_path / "intraday")
    market_root = tmp_path / "market"
    direct_daily_root = market_root / "normalized" / "tw_price_daily"
    direct_daily_root.mkdir(parents=True, exist_ok=True)
    comp_dir = market_root / "normalized" / "tw_price_daily_volume_components" / f"date={DAY2}"
    comp_dir.mkdir(parents=True, exist_ok=True)
    comp_lines = [
        json.dumps(
            {
                "source_id": "tw-vol-comp",
                "metadata": {
                    "body": {
                        "symbol": "2330.TWSE",
                        "date": DAY1,
                        "market": "TWSE",
                        "category": category,
                        "volume": 0,
                        "unit": "shares",
                        "available_time": f"{DAY2}T07:00:00Z",
                    }
                },
            }
        )
        for category in ("intraday_odd", "afterhours_odd", "afterhours_fixed", "block")
    ]
    (comp_dir / "components.jsonl").write_text("\n".join(comp_lines) + "\n", encoding="utf-8")
    fetcher = _CloseFetcher({("2330", DAY1): {"close": 100.0}, ("2330", DAY2): {"close": 101.0}})
    budget = KBarHourlyBudget()

    r1 = run_post_close_session(
        store=store,
        fetcher=fetcher,
        symbols=["2330"],
        session_date=DAY1,
        official_daily_root=direct_daily_root,
        budget=budget,
        clock=_clock(f"{DAY1}T08:00:00Z"),
    )
    assert r1.status == "pending_official"

    _write_official_rows(
        market_root,
        DAY1,
        [{"symbol": "2330.TWSE", "close": 100.0, "volume": STD_VOLUME, "available_time": f"{DAY2}T07:00:00Z"}],
        mode="daily_bars",
    )
    _write_official_rows(
        market_root,
        DAY2,
        [{"symbol": "2330.TWSE", "close": 101.0, "volume": STD_VOLUME, "available_time": f"{DAY2}T07:00:00Z"}],
        mode="daily_bars",
    )

    comp_calls: list[Path] = []
    orig_load_components = intraday_reconcile.OfficialDaily._load_components

    def spy_load_components(root: Path, selection: Any = None):
        comp_calls.append(Path(root))
        return orig_load_components(root, selection)

    monkeypatch.setattr(intraday_reconcile.OfficialDaily, "_load_components", staticmethod(spy_load_components))

    r2 = run_post_close_session(
        store=store,
        fetcher=fetcher,
        symbols=["2330"],
        session_date=DAY2,
        official_daily_root=direct_daily_root,
        budget=budget,
        clock=_clock(f"{DAY2}T08:00:00Z"),
    )
    assert r2.status == "reconciled"
    assert r2.reconciliation_outcomes == {"2330": "pass"}
    assert r2.pending_recheck["rechecked_days"] == [DAY1]
    assert r2.pending_recheck["outcomes_by_date"][DAY1] == {"2330": "pass"}
    assert r2.pending_recheck["official_markets_by_date"][DAY1] == {"2330": "TWSE"}
    assert comp_calls == [market_root]
    assert fetcher.calls == [("2330", DAY1), ("2330", DAY2)]


@pytest.mark.parametrize("mode", ["run_files", "daily_bars"])
def test_interleaved_replay_preserves_newer_pass_record_and_snapshot_both_readers(
    tmp_path, monkeypatch, mode
):
    """Exact Codex2 round-6 repro (finding 1): inner pass between DAY2 and recheck must never be dropped."""
    if mode == "daily_bars":
        pytest.importorskip("pyarrow")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", mode)
    store = _store(tmp_path / "intraday")
    off_root = tmp_path / "official"
    snap = LatestMarketSnapshotStore(tmp_path / "snapshots" / "latest.jsonl")
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    fetcher = _CloseFetcher(
        {
            ("2330", DAY1): {"close": 100.0},
            ("2454", DAY1): {"close": 100.0},
            ("2330", DAY2): {"close": 101.0},
            ("2454", DAY2): {"close": 101.0},
        }
    )

    r1 = run_post_close_session(
        store=store,
        fetcher=fetcher,
        symbols=["2330", "2454"],
        session_date=DAY1,
        official_daily_root=off_root,
        snapshot_store=snap,
        budget=budget,
        clock=_clock(f"{DAY1}T08:00:00Z"),
    )
    assert r1.status == "pending_official"
    assert read_reconciled_rows(store, "2330", DAY1) == []

    # Outer DAY2 batch reads only DAY2 official rows.
    _write_official_rows(
        off_root,
        DAY2,
        [
            _std_official("2330.TWSE", DAY2, market="TWSE", open=100.0, high=101.0, low=99.0, close=101.0),
            _std_official("2454.TWSE", DAY2, market="TWSE", open=100.0, high=101.0, low=99.0, close=101.0),
        ],
        mode=mode,
    )

    orig_reconcile_day = intraday_backfill.reconcile_day
    interleaved: dict[str, Any] = {"done": False, "record_bytes": None, "snap_2330": None}

    def interleaving_reconcile_day(*args: Any, **kwargs: Any):
        res = orig_reconcile_day(*args, **kwargs)
        call_day = args[2]
        if call_day == DAY2 and not interleaved["done"]:
            interleaved["done"] = True
            _write_official_rows(
                off_root,
                DAY1,
                [_std_official("2330.TWSE", DAY1, market="TWSE", open=100.0, high=101.0, low=99.0, close=100.0)],
                mode=mode,
            )
            inner = run_post_close_session(
                store=store,
                fetcher=fetcher,
                symbols=["2330"],
                session_date=DAY1,
                official_daily_root=off_root,
                snapshot_store=snap,
                budget=budget,
                clock=_clock(f"{DAY2}T08:05:00Z"),
                pending_recheck_trading_days=0,
            )
            assert inner.status == "reconciled"
            assert inner.reconciliation_outcomes == {"2330": "pass"}
            assert len(read_reconciled_rows(store, "2330", DAY1)) == 271
            interleaved["record_bytes"] = record_path(store, "2330", DAY1).read_bytes()
            interleaved["snap_2330"] = snap.get("2330", "tw_price_1m")
        return res

    monkeypatch.setattr(intraday_backfill, "reconcile_day", interleaving_reconcile_day)

    r2 = run_post_close_session(
        store=store,
        fetcher=fetcher,
        symbols=["2330", "2454"],
        session_date=DAY2,
        official_daily_root=off_root,
        snapshot_store=snap,
        budget=budget,
        clock=_clock(f"{DAY2}T08:00:00Z"),
    )
    assert interleaved["done"] is True
    assert r2.status == "reconciled"
    assert r2.reconciliation_outcomes == {"2330": "pass", "2454": "pass"}
    assert len(read_reconciled_rows(store, "2330", DAY2)) == 271
    # Inner pass record and reconciled rows for 2330 DAY1 remain intact.
    assert record_path(store, "2330", DAY1).read_bytes() == interleaved["record_bytes"]
    assert len(read_reconciled_rows(store, "2330", DAY1)) == 271
    assert not store.quarantine_path("2330", DAY1).exists()
    assert snap.get("2330", "tw_price_1m") == interleaved["snap_2330"]
    # 2330 skipped due to state change; sibling 2454 still processed as pending_official.
    pr = r2.pending_recheck
    assert pr["skipped_state_changed_symbol_days"] == 1
    assert r2.compact_outcome()["pending_recheck"]["skipped_state_changed_symbol_days"] == 1
    assert pr["cap_reached"] is False
    assert pr["deferred_symbol_days"] == 0
    assert pr["outcomes_by_date"] == {DAY1: {"2454": "pending_official"}}
    assert not record_path(store, "2454", DAY1).exists()
    assert not store.quarantine_path("2454", DAY1).exists()
    assert fetcher.calls == [("2330", DAY1), ("2454", DAY1), ("2330", DAY2), ("2454", DAY2)]


@pytest.mark.parametrize("mode", ["run_files", "daily_bars"])
def test_interleaved_quarantine_and_shard_replacement_skipped_during_recheck(
    tmp_path, monkeypatch, mode
):
    """Interleaved quarantine, shard replacement, and pass (even vs conflict) are skipped cleanly."""
    if mode == "daily_bars":
        pytest.importorskip("pyarrow")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", mode)
    from services.source_ingestion.connectors.finmind_taiwan import FinMindTaiwanKBarAdapter
    from services.source_ingestion.intraday_store import _canonical, _content_of, _gz_bytes, _sha256

    store = _store(tmp_path / "intraday")
    off_root = tmp_path / "official"
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    syms = ["2317", "2330", "2412", "2454"]  # quarantine, replaced, pass-vs-conflict, untouched
    fetcher = _CloseFetcher({(s, d): {"close": 100.0} for s in syms for d in (DAY1, DAY2)})

    r1 = run_post_close_session(
        store=store,
        fetcher=fetcher,
        symbols=syms,
        session_date=DAY1,
        official_daily_root=off_root,
        budget=budget,
        clock=_clock(f"{DAY1}T08:00:00Z"),
    )
    assert r1.status == "pending_official"

    # Outer official has DAY1 rows for all 4: 2412 has a conflicting OHLCV pair, others match.
    _write_official_rows(
        off_root,
        DAY1,
        [
            _std_official("2317.TWSE", DAY1, market="TWSE"),
            _std_official("2330.TWSE", DAY1, market="TWSE"),
            _std_official("2412.TWSE", DAY1, market="TWSE", close=100.0),
            _std_official("2412.TWSE", DAY1, market="TWSE", close=102.0),
            _std_official("2454.TWSE", DAY1, market="TWSE"),
        ],
        mode=mode,
    )
    _write_official_rows(
        off_root,
        DAY2,
        [_std_official(f"{s}.TWSE", DAY2, market="TWSE") for s in syms],
        mode=mode,
    )

    orig_reconcile_day = intraday_backfill.reconcile_day
    state: dict[str, Any] = {"done": False}

    def interleaving_reconcile_day(*args: Any, **kwargs: Any):
        res = orig_reconcile_day(*args, **kwargs)
        if args[2] == DAY2 and not state["done"]:
            state["done"] = True
            # 1) Interleaved quarantine on 2317.
            store.quarantine_symbol_day("2317", DAY1, reason="concurrent_quarantine")
            state["q_2317"] = store.quarantine_path("2317", DAY1).read_bytes()

            # 2) Interleaved shard replacement on 2330 (re-hashed manifest + shard).
            adapter = FinMindTaiwanKBarAdapter()
            payload, meta = _CloseFetcher({("2330", DAY1): {"close": 100.0}}).fetch_kbar("2330", DAY1)
            norm = adapter.normalize_kbar_payload(
                payload, symbol="2330", session_date=DAY1, fetched_at=f"{DAY1}T08:02:00Z", quota_meta=meta
            )
            repl_rows = [dict(r.metadata["normalized_row"]) for r in norm.records]
            repl_bytes = _gz_bytes(_canonical(r) for r in repl_rows)
            repl_ch = _sha256(_canonical([[r["bar_start"], *_content_of(r)] for r in repl_rows]))
            store.shard_path("2330", DAY1).write_bytes(repl_bytes)
            manifest = store.read_manifest(DAY1)
            manifest["symbols"]["2330"].update(
                content_hash=repl_ch,
                shard_sha256=_sha256(repl_bytes),
                stored_at=f"{DAY1}T08:02:00Z",
            )
            store._write_manifest(DAY1, manifest)
            state["shard_2330"] = store.shard_path("2330", DAY1).read_bytes()

            # 3) Interleaved pass on 2412 (outer official has a conflict for 2412).
            clean_off = tmp_path / "clean_off_2412"
            _write_official_rows(
                clean_off, DAY1, [_std_official("2412.TWSE", DAY1, market="TWSE")], mode=mode
            )
            inner_2412 = run_post_close_session(
                store=store,
                fetcher=fetcher,
                symbols=["2412"],
                session_date=DAY1,
                official_daily_root=clean_off,
                budget=budget,
                clock=_clock(f"{DAY2}T08:03:00Z"),
                pending_recheck_trading_days=0,
            )
            assert inner_2412.reconciliation_outcomes == {"2412": "pass"}
            state["rec_2412"] = record_path(store, "2412", DAY1).read_bytes()
        return res

    monkeypatch.setattr(intraday_backfill, "reconcile_day", interleaving_reconcile_day)

    r2 = run_post_close_session(
        store=store,
        fetcher=fetcher,
        symbols=syms,
        session_date=DAY2,
        official_daily_root=off_root,
        budget=budget,
        clock=_clock(f"{DAY2}T08:00:00Z"),
    )
    assert state["done"] is True
    pr = r2.pending_recheck
    assert pr["skipped_state_changed_symbol_days"] == 3
    assert pr["cap_reached"] is False
    assert pr["deferred_symbol_days"] == 0
    assert pr["outcomes_by_date"] == {DAY1: {"2454": "pass"}}
    assert len(read_reconciled_rows(store, "2454", DAY1)) == 271
    # All three interleaved symbols untouched.
    assert store.quarantine_path("2317", DAY1).read_bytes() == state["q_2317"]
    assert not record_path(store, "2317", DAY1).exists()
    assert store.shard_path("2330", DAY1).read_bytes() == state["shard_2330"]
    assert not record_path(store, "2330", DAY1).exists()
    assert not store.quarantine_path("2330", DAY1).exists()
    assert record_path(store, "2412", DAY1).read_bytes() == state["rec_2412"]
    assert not store.quarantine_path("2412", DAY1).exists()


def test_daily_bars_corrupt_prior_partition_isolated_while_current_day_fails_closed(
    tmp_path, monkeypatch
):
    """Finding 2: corrupt prior daily_bars manifest/parquet isolates only that day; current day fails closed."""
    pytest.importorskip("pyarrow")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    fetcher = _CloseFetcher({("2330", d): {"close": 100.0} for d in (MON, DAY1, DAY2)})

    # Sub-case A: truncated prior manifest (date=2026-11-10.json)
    store_a = _store(tmp_path / "intraday_a")
    off_a = tmp_path / "official_a"
    for d in (MON, DAY1):
        assert (
            run_post_close_session(
                store=store_a,
                fetcher=fetcher,
                symbols=["2330"],
                session_date=d,
                official_daily_root=off_a,
                budget=budget,
                clock=_clock(f"{d}T08:00:00Z"),
                pending_recheck_trading_days=0,
            ).status
            == "pending_official"
        )
    for d in (MON, DAY1, DAY2):
        _write_official_rows(
            off_a, d, [_std_official("2330.TWSE", d, market="TWSE")], mode="daily_bars"
        )
    (off_a / "daily_bars" / "_manifest" / f"date={DAY1}.json").write_text("{", encoding="utf-8")
    day1_manifest_before = store_a.manifest_path(DAY1).read_bytes()

    ra = run_post_close_session(
        store=store_a,
        fetcher=fetcher,
        symbols=["2330"],
        session_date=DAY2,
        official_daily_root=off_a,
        budget=budget,
        clock=_clock(f"{DAY2}T08:00:00Z"),
    )
    assert ra.status == "reconciled"
    assert ra.reconciliation_outcomes == {"2330": "pass"}
    assert len(read_reconciled_rows(store_a, "2330", DAY2)) == 271
    assert len(read_reconciled_rows(store_a, "2330", MON)) == 271
    assert ra.pending_recheck["rechecked_days"] == [MON]
    assert ra.pending_recheck["skipped_official_error_days"] == {DAY1: "official_daily_read_error"}
    assert ra.compact_outcome()["pending_recheck"]["skipped_official_error_days"] == {
        DAY1: "official_daily_read_error"
    }
    assert ra.pending_recheck["cap_reached"] is False
    assert ra.pending_recheck["deferred_symbol_days"] == 0
    assert not record_path(store_a, "2330", DAY1).exists()
    assert not store_a.quarantine_path("2330", DAY1).exists()
    assert read_reconciled_rows(store_a, "2330", DAY1) == []
    assert store_a.manifest_path(DAY1).read_bytes() == day1_manifest_before

    # Sub-case B: corrupt prior parquet file on DAY1 (manifest intact)
    store_b = _store(tmp_path / "intraday_b")
    off_b = tmp_path / "official_b"
    for d in (MON, DAY1):
        run_post_close_session(
            store=store_b,
            fetcher=fetcher,
            symbols=["2330"],
            session_date=d,
            official_daily_root=off_b,
            budget=budget,
            clock=_clock(f"{d}T08:00:00Z"),
            pending_recheck_trading_days=0,
        )
    for d in (MON, DAY1, DAY2):
        _write_official_rows(
            off_b, d, [_std_official("2330.TWSE", d, market="TWSE")], mode="daily_bars"
        )
    manifest_b = json.loads(
        (off_b / "daily_bars" / "_manifest" / f"date={DAY1}.json").read_text(encoding="utf-8")
    )
    parquet_rel = manifest_b["files"][0]["path"]
    parquet_path = off_b / "daily_bars" / parquet_rel
    parquet_path.write_bytes(b"corrupt")

    rb = run_post_close_session(
        store=store_b,
        fetcher=fetcher,
        symbols=["2330"],
        session_date=DAY2,
        official_daily_root=off_b,
        budget=budget,
        clock=_clock(f"{DAY2}T08:00:00Z"),
    )
    assert rb.status == "reconciled"
    assert len(read_reconciled_rows(store_b, "2330", DAY2)) == 271
    assert len(read_reconciled_rows(store_b, "2330", MON)) == 271
    assert rb.pending_recheck["rechecked_days"] == [MON]
    assert rb.pending_recheck["skipped_official_error_days"] == {DAY1: "official_daily_read_error"}
    assert not record_path(store_b, "2330", DAY1).exists()
    assert not store_b.quarantine_path("2330", DAY1).exists()

    # Sub-case C: corrupt current-day (DAY2) manifest MUST still fail closed with ReconcileError
    store_c = _store(tmp_path / "intraday_c")
    off_c = tmp_path / "official_c"
    run_post_close_session(
        store=store_c,
        fetcher=fetcher,
        symbols=["2330"],
        session_date=DAY1,
        official_daily_root=off_c,
        budget=budget,
        clock=_clock(f"{DAY1}T08:00:00Z"),
        pending_recheck_trading_days=0,
    )
    for d in (DAY1, DAY2):
        _write_official_rows(
            off_c, d, [_std_official("2330.TWSE", d, market="TWSE")], mode="daily_bars"
        )
    (off_c / "daily_bars" / "_manifest" / f"date={DAY2}.json").write_text("{", encoding="utf-8")

    with pytest.raises(intraday_reconcile.ReconcileError):
        run_post_close_session(
            store=store_c,
            fetcher=fetcher,
            symbols=["2330"],
            session_date=DAY2,
            official_daily_root=off_c,
            budget=budget,
            clock=_clock(f"{DAY2}T08:00:00Z"),
        )
    assert not record_path(store_c, "2330", DAY2).exists()
    assert not record_path(store_c, "2330", DAY1).exists()
    assert not store_c.quarantine_path("2330", DAY2).exists()
    assert not store_c.quarantine_path("2330", DAY1).exists()


def test_scheduled_owner_path_isolates_corrupt_prior_daily_bars_and_advances_watermark(
    tmp_path, monkeypatch
):
    """Scheduled owner path succeeds and advances watermark when only a prior daily_bars manifest is corrupt."""
    pytest.importorskip("pyarrow")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    from services.source_ingestion import intraday_backfill as ib
    from services.source_ingestion.connectors.finmind_taiwan import FinMindLiveFetcher

    rt, client, intraday_root, market_root, _budget = _setup_scheduled_intraday_app(tmp_path, monkeypatch)
    store = IntradayStore(intraday_root)
    now_state = {"dt": datetime(2026, 11, 9, 8, 0, tzinfo=timezone.utc)}
    monkeypatch.setattr(ib, "_utc_now", lambda: now_state["dt"])

    prices = {("2330", d): {"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0} for d in (MON, DAY1, DAY2)}
    live_fetcher = _CloseFetcher(prices=prices)
    calls: list[tuple[str, str]] = []

    def fake_fetch(self, symbol: str, day: str):
        calls.append((symbol, day))
        return live_fetcher.fetch_kbar(symbol, day)

    monkeypatch.setattr(FinMindLiveFetcher, "fetch_kbar", fake_fetch)
    members = [{"symbol": "2330", "tier": "core_universe"}]

    for day, dt in (
        (MON, datetime(2026, 11, 9, 8, 0, tzinfo=timezone.utc)),
        (DAY1, datetime(2026, 11, 10, 8, 0, tzinfo=timezone.utc)),
    ):
        now_state["dt"] = dt
        client.post(
            "/api/source-ingest/active-universe/schedule",
            json={"run_date": day, "members": members, "enqueue": True},
        )
        run = client.post("/api/source-ingest/run-scheduled", json={})
        assert run.status_code == 200 and run.json()["failed"] == []
    assert rt.store.get_watermark("tw-finmind-kbar-1m").value is None

    for d in (MON, DAY1, DAY2):
        _write_official_rows(
            market_root, d, [_std_official("2330.TWSE", d, market="TWSE")], mode="daily_bars"
        )
    (market_root / "daily_bars" / "_manifest" / f"date={DAY1}.json").write_text("{", encoding="utf-8")

    now_state["dt"] = datetime(2026, 11, 11, 8, 0, tzinfo=timezone.utc)
    client.post(
        "/api/source-ingest/active-universe/schedule",
        json={"run_date": DAY2, "members": members, "enqueue": True},
    )
    run3 = client.post("/api/source-ingest/run-scheduled", json={})
    assert run3.status_code == 200 and run3.json()["failed"] == []
    assert rt.store.get_watermark("tw-finmind-kbar-1m").value == DAY2
    outcome3 = rt.connector_store.get_fetch_state("tw-finmind-kbar-1m")["intraday_outcome"]
    assert outcome3["status"] == "reconciled"
    assert outcome3["pending_recheck"]["rechecked_days"] == [MON]
    assert outcome3["pending_recheck"]["skipped_official_error_days"] == {
        DAY1: "official_daily_read_error"
    }
    assert len(read_reconciled_rows(store, "2330", DAY2)) == 271
    assert len(read_reconciled_rows(store, "2330", MON)) == 271
    assert not record_path(store, "2330", DAY1).exists()
    assert not store.quarantine_path("2330", DAY1).exists()
    snap = rt.latest_market_snapshot_store.get("2330", "tw_price_1m")
    assert snap is not None and snap.points[-1].event_time == f"{DAY2}T05:31:00Z"

    # Replay DAY2: 0 extra provider calls, watermark stays DAY2, DAY1 still skipped, MON/DAY2 intact.
    calls_before = list(calls)
    rec_mon_before = record_path(store, "2330", MON).read_bytes()
    rec_day2_before = record_path(store, "2330", DAY2).read_bytes()
    now_state["dt"] = datetime(2026, 11, 11, 9, 0, tzinfo=timezone.utc)
    client.post(
        "/api/source-ingest/active-universe/schedule",
        json={"run_date": DAY2, "members": members, "enqueue": True},
    )
    run4 = client.post("/api/source-ingest/run-scheduled", json={})
    assert run4.status_code == 200 and run4.json()["failed"] == []
    assert calls == calls_before
    assert rt.store.get_watermark("tw-finmind-kbar-1m").value == DAY2
    outcome4 = rt.connector_store.get_fetch_state("tw-finmind-kbar-1m")["intraday_outcome"]
    assert outcome4["pending_recheck"]["rechecked_days"] == []
    assert outcome4["pending_recheck"]["skipped_official_error_days"] == {
        DAY1: "official_daily_read_error"
    }
    assert not record_path(store, "2330", DAY1).exists()
    assert not store.quarantine_path("2330", DAY1).exists()
    assert record_path(store, "2330", MON).read_bytes() == rec_mon_before
    assert record_path(store, "2330", DAY2).read_bytes() == rec_day2_before
    assert rt.latest_market_snapshot_store.get("2330", "tw_price_1m") == snap


@pytest.mark.parametrize("mode", ["run_files", "daily_bars"])
def test_concurrent_threads_independent_stores_clock_interleaving_both_readers(
    tmp_path, monkeypatch, mode
):
    """Exact Codex2 round-6 repro: two threads with independent IntradayStore instances."""
    if mode == "daily_bars":
        pytest.importorskip("pyarrow")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", mode)
    intraday_root = tmp_path / "intraday"
    off_root = tmp_path / "official"
    snap = LatestMarketSnapshotStore(tmp_path / "snapshots" / "latest.jsonl")
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    fetcher = _CloseFetcher(
        {
            ("2330", DAY1): {"close": 100.0},
            ("2454", DAY2): {"close": 101.0},
        }
    )

    store_init = _store(intraday_root)
    assert (
        run_post_close_session(
            store=store_init,
            fetcher=fetcher,
            symbols=["2330"],
            session_date=DAY1,
            official_daily_root=off_root,
            snapshot_store=snap,
            budget=budget,
            clock=_clock(f"{DAY1}T08:00:00Z"),
            pending_recheck_trading_days=0,
        ).status
        == "pending_official"
    )
    _write_official_rows(
        off_root,
        DAY1,
        [_std_official("2454.TWSE", DAY1, market="TWSE", close=101.0)],
        mode=mode,
    )
    _write_official_rows(
        off_root,
        DAY2,
        [_std_official("2454.TWSE", DAY2, market="TWSE", close=101.0)],
        mode=mode,
    )
    assert (
        run_post_close_session(
            store=store_init,
            fetcher=fetcher,
            symbols=["2454"],
            session_date=DAY2,
            official_daily_root=off_root,
            snapshot_store=snap,
            budget=budget,
            clock=_clock(f"{DAY2}T08:00:00Z"),
            pending_recheck_trading_days=0,
        ).status
        == "reconciled"
    )
    calls_before = list(fetcher.calls)

    store_outer = _store(intraday_root)
    store_inner = _store(intraday_root)
    at_third_clock = threading.Event()
    release_outer = threading.Event()
    outer_clock_calls = 0
    outer_holder: dict[str, Any] = {}
    inner_holder: dict[str, Any] = {}

    def outer_clock() -> datetime:
        nonlocal outer_clock_calls
        outer_clock_calls += 1
        if outer_clock_calls == 3:
            at_third_clock.set()
            assert release_outer.wait(timeout=10)
        return datetime(2026, 11, 11, 8, 0, tzinfo=timezone.utc)

    def run_outer() -> None:
        try:
            outer_holder["result"] = run_post_close_session(
                store=store_outer,
                fetcher=fetcher,
                symbols=["2454"],
                session_date=DAY2,
                official_daily_root=off_root,
                snapshot_store=snap,
                budget=budget,
                clock=outer_clock,
            )
        except BaseException as exc:  # pragma: no cover - surfaced in assertion
            outer_holder["exc"] = exc

    def run_inner() -> None:
        try:
            inner_holder["result"] = run_post_close_session(
                store=store_inner,
                fetcher=fetcher,
                symbols=["2454"],
                session_date=DAY2,
                official_daily_root=off_root,
                snapshot_store=snap,
                budget=budget,
                clock=_clock(f"{DAY2}T08:05:00Z"),
            )
        except BaseException as exc:  # pragma: no cover - surfaced in assertion
            inner_holder["exc"] = exc

    t_outer = threading.Thread(target=run_outer, name="outer-stale-recheck")
    t_outer.start()
    try:
        assert at_third_clock.wait(timeout=10), "outer thread did not pause at 3rd clock() call"
        _write_official_rows(
            off_root,
            DAY1,
            [
                _std_official("2454.TWSE", DAY1, market="TWSE", close=101.0),
                _std_official("2330.TWSE", DAY1, market="TWSE", close=100.0),
            ],
            mode=mode,
        )
        t_inner = threading.Thread(target=run_inner, name="inner-fresh-recheck")
        t_inner.start()
        t_inner.join(timeout=15)
        assert not t_inner.is_alive()
        assert "exc" not in inner_holder, repr(inner_holder.get("exc"))
        inner_res = inner_holder["result"]
        assert inner_res.pending_recheck["outcomes_by_date"] == {DAY1: {"2330": "pass"}}
        assert len(read_reconciled_rows(store_inner, "2330", DAY1)) == 271
        record_after_inner = record_path(store_inner, "2330", DAY1).read_bytes()
        snap_after_inner = snap.get("2330", "tw_price_1m")
        assert snap_after_inner is not None
    finally:
        release_outer.set()
        t_outer.join(timeout=15)

    assert not t_outer.is_alive()
    assert "exc" not in outer_holder, repr(outer_holder.get("exc"))
    outer_res = outer_holder["result"]
    assert outer_res.pending_recheck["skipped_state_changed_symbol_days"] == 1
    assert outer_res.pending_recheck["projection"]["withdrawn_count"] == 0
    assert outer_res.pending_recheck["outcomes_by_date"] == {}
    assert record_path(store_init, "2330", DAY1).read_bytes() == record_after_inner
    assert len(read_reconciled_rows(store_init, "2330", DAY1)) == 271
    assert not store_init.quarantine_path("2330", DAY1).exists()
    assert snap.get("2330", "tw_price_1m") == snap_after_inner
    assert fetcher.calls == calls_before


@pytest.mark.parametrize("mode", ["run_files", "daily_bars"])
def test_concurrent_threads_mutual_exclusion_after_last_pending_check_both_readers(
    tmp_path, monkeypatch, mode
):
    """Thread B must block before _is_same_pending_target while Thread A holds day_reconcile_lock."""
    if mode == "daily_bars":
        pytest.importorskip("pyarrow")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", mode)
    intraday_root = tmp_path / "intraday"
    off_fresh = tmp_path / "official_fresh"
    off_stale = tmp_path / "official_stale"
    snap = LatestMarketSnapshotStore(tmp_path / "snapshots" / "latest.jsonl")
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    fetcher = _CloseFetcher(
        {
            ("2330", DAY1): {"close": 100.0},
            ("2454", DAY2): {"close": 101.0},
        }
    )

    store_init = _store(intraday_root)
    run_post_close_session(
        store=store_init,
        fetcher=fetcher,
        symbols=["2330"],
        session_date=DAY1,
        official_daily_root=off_stale,
        snapshot_store=snap,
        budget=budget,
        clock=_clock(f"{DAY1}T08:00:00Z"),
        pending_recheck_trading_days=0,
    )
    for root, d1_rows in (
        (
            off_stale,
            [_std_official("2454.TWSE", DAY1, market="TWSE", close=101.0)],
        ),
        (
            off_fresh,
            [
                _std_official("2454.TWSE", DAY1, market="TWSE", close=101.0),
                _std_official("2330.TWSE", DAY1, market="TWSE", close=100.0),
            ],
        ),
    ):
        _write_official_rows(root, DAY1, d1_rows, mode=mode)
        _write_official_rows(
            root,
            DAY2,
            [_std_official("2454.TWSE", DAY2, market="TWSE", close=101.0)],
            mode=mode,
        )
    run_post_close_session(
        store=store_init,
        fetcher=fetcher,
        symbols=["2454"],
        session_date=DAY2,
        official_daily_root=off_fresh,
        snapshot_store=snap,
        budget=budget,
        clock=_clock(f"{DAY2}T08:00:00Z"),
        pending_recheck_trading_days=0,
    )
    calls_before = list(fetcher.calls)

    store_a = _store(intraday_root)
    store_b = _store(intraday_root)
    a_in_reconcile = threading.Event()
    release_a = threading.Event()
    b_at_third_clock = threading.Event()
    b_entered_check = threading.Event()
    b_clock_calls = 0

    orig_reconcile_day = intraday_backfill.reconcile_day
    orig_is_same = intraday_backfill._is_same_pending_target

    def guarded_reconcile_day(*args: Any, **kwargs: Any):
        if args[0] is store_a and args[2] == DAY1:
            a_in_reconcile.set()
            assert release_a.wait(timeout=10)
        return orig_reconcile_day(*args, **kwargs)

    def guarded_is_same(st: IntradayStore, day_iso: str, live_manifest: Mapping[str, Any], target: Any) -> bool:
        if st is store_b and day_iso == DAY1:
            b_entered_check.set()
        return orig_is_same(st, day_iso, live_manifest, target)

    def clock_b() -> datetime:
        nonlocal b_clock_calls
        b_clock_calls += 1
        if b_clock_calls == 3:
            b_at_third_clock.set()
        return datetime(2026, 11, 11, 8, 2, tzinfo=timezone.utc)

    monkeypatch.setattr(intraday_backfill, "reconcile_day", guarded_reconcile_day)
    monkeypatch.setattr(intraday_backfill, "_is_same_pending_target", guarded_is_same)

    holder_a: dict[str, Any] = {}
    holder_b: dict[str, Any] = {}

    def run_a() -> None:
        try:
            holder_a["result"] = run_post_close_session(
                store=store_a,
                fetcher=fetcher,
                symbols=["2454"],
                session_date=DAY2,
                official_daily_root=off_fresh,
                snapshot_store=snap,
                budget=budget,
                clock=_clock(f"{DAY2}T08:05:00Z"),
            )
        except BaseException as exc:  # pragma: no cover - surfaced in assertion
            holder_a["exc"] = exc

    def run_b() -> None:
        try:
            holder_b["result"] = run_post_close_session(
                store=store_b,
                fetcher=fetcher,
                symbols=["2454"],
                session_date=DAY2,
                official_daily_root=off_stale,
                snapshot_store=snap,
                budget=budget,
                clock=clock_b,
            )
        except BaseException as exc:  # pragma: no cover - surfaced in assertion
            holder_b["exc"] = exc

    t_a = threading.Thread(target=run_a, name="thread-a-writer")
    t_b = threading.Thread(target=run_b, name="thread-b-stale")
    t_a.start()
    try:
        assert a_in_reconcile.wait(timeout=10), "Thread A did not reach DAY1 reconcile_day"
        t_b.start()
        assert b_at_third_clock.wait(timeout=10), "Thread B did not reach DAY1 clock()"
        assert not b_entered_check.wait(timeout=0.2), (
            "Thread B entered _is_same_pending_target while Thread A held day_reconcile_lock"
        )
    finally:
        release_a.set()
        t_a.join(timeout=15)
        t_b.join(timeout=15)

    assert not t_a.is_alive() and not t_b.is_alive()
    assert "exc" not in holder_a, repr(holder_a.get("exc"))
    assert "exc" not in holder_b, repr(holder_b.get("exc"))
    assert b_entered_check.is_set()
    res_a = holder_a["result"]
    res_b = holder_b["result"]
    assert res_a.pending_recheck["outcomes_by_date"] == {DAY1: {"2330": "pass"}}
    assert res_b.pending_recheck["skipped_state_changed_symbol_days"] == 1
    assert res_b.pending_recheck["projection"]["withdrawn_count"] == 0
    assert res_b.pending_recheck["outcomes_by_date"] == {}
    assert len(read_reconciled_rows(store_init, "2330", DAY1)) == 271
    assert not store_init.quarantine_path("2330", DAY1).exists()
    assert snap.get("2330", "tw_price_1m") is not None
    assert fetcher.calls == calls_before


def test_day_reconcile_lock_cross_process_and_zero_extra_files(tmp_path):
    """day_reconcile_lock excludes another process via flock on day_dir with zero lock files created."""
    store = _store(tmp_path / "intraday")
    day_dir = store.day_dir(DAY1)
    day_dir.mkdir(parents=True)
    (day_dir / "manifest.json").write_text("{}", encoding="utf-8")
    before = sorted(p.relative_to(store.root).as_posix() for p in store.root.rglob("*"))

    probe_code = (
        "import fcntl, os, sys\n"
        f"fd = os.open({str(day_dir)!r}, os.O_RDONLY | os.O_DIRECTORY)\n"
        "try:\n"
        "    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "    fcntl.flock(fd, fcntl.LOCK_UN)\n"
        "    sys.exit(0)\n"
        "except BlockingIOError:\n"
        "    sys.exit(42)\n"
        "finally:\n"
        "    os.close(fd)\n"
    )
    with store.day_reconcile_lock(DAY1):
        locked = subprocess.run([sys.executable, "-c", probe_code], capture_output=True, text=True, timeout=10)
        assert locked.returncode == 42, (locked.returncode, locked.stdout, locked.stderr)
    unlocked = subprocess.run([sys.executable, "-c", probe_code], capture_output=True, text=True, timeout=10)
    assert unlocked.returncode == 0, (unlocked.returncode, unlocked.stdout, unlocked.stderr)
    after = sorted(p.relative_to(store.root).as_posix() for p in store.root.rglob("*"))
    assert after == before


def test_daily_bars_recheck_single_reader_and_single_manifest_dir_listing(tmp_path, monkeypatch):
    """Finding 2: pending recheck shares one DailyBarsReader and lists daily_bars/_manifest once."""
    pytest.importorskip("pyarrow")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    unrelated_day = "2020-01-02"
    off_root = tmp_path / "official"
    manifest_dir = (off_root / "daily_bars" / "_manifest").resolve()
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    fetcher = _CloseFetcher({("2330", d): {"close": 100.0} for d in (DAY1, DAY2, DAY3)})

    store_base = _store(tmp_path / "intraday_base")
    store_recheck = _store(tmp_path / "intraday_recheck")
    store_gap = _store(tmp_path / "intraday_gap")
    for st in (store_base, store_recheck):
        for d in (DAY1, DAY2):
            assert (
                run_post_close_session(
                    store=st,
                    fetcher=fetcher,
                    symbols=["2330"],
                    session_date=d,
                    official_daily_root=tmp_path / "absent_official",
                    budget=budget,
                    clock=_clock(f"{d}T08:00:00Z"),
                    pending_recheck_trading_days=0,
                ).status
                == "pending_official"
            )
    assert (
        run_post_close_session(
            store=store_gap,
            fetcher=fetcher,
            symbols=["2330"],
            session_date=DAY1,
            official_daily_root=tmp_path / "absent_official",
            budget=budget,
            clock=_clock(f"{DAY1}T08:00:00Z"),
            pending_recheck_trading_days=0,
        ).status
        == "pending_official"
    )
    for d in (unrelated_day, DAY1, DAY2, DAY3):
        _write_official_rows(
            off_root, d, [_std_official("2330.TWSE", d, market="TWSE")], mode="daily_bars"
        )
    assert (
        run_post_close_session(
            store=store_gap,
            fetcher=fetcher,
            symbols=["2330"],
            session_date=DAY2,
            official_daily_root=off_root,
            budget=budget,
            clock=_clock(f"{DAY2}T08:00:00Z"),
            pending_recheck_trading_days=0,
        ).status
        == "reconciled"
    )

    reader_inits = 0
    manifest_listings = 0
    parquet_reads: list[str] = []
    orig_iterdir = Path.iterdir

    class CountingReader(daily_bars_reader.DailyBarsReader):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            nonlocal reader_inits
            reader_inits += 1
            super().__init__(*args, **kwargs)

        def _read_one_date(self, trade_date: str, symbols: list[str], columns: Any = None):
            parquet_reads.append(trade_date)
            return super()._read_one_date(trade_date, symbols, columns)

    def counting_iterdir(self: Path):
        nonlocal manifest_listings
        if self.resolve() == manifest_dir:
            manifest_listings += 1
        return orig_iterdir(self)

    monkeypatch.setattr(daily_bars_reader, "DailyBarsReader", CountingReader)
    monkeypatch.setattr(Path, "iterdir", counting_iterdir)

    # 1) Baseline (lookback=0)
    r_base = run_post_close_session(
        store=store_base,
        fetcher=fetcher,
        symbols=["2330"],
        session_date=DAY3,
        official_daily_root=off_root,
        budget=budget,
        clock=_clock(f"{DAY3}T08:00:00Z"),
        pending_recheck_trading_days=0,
    )
    assert r_base.status == "reconciled"
    assert reader_inits == 1
    assert manifest_listings == 1
    assert parquet_reads == [DAY3]

    # 2) Two prior pending days (DAY1, DAY2) + current DAY3 -> still 1 reader, 1 _manifest listing
    reader_inits = 0
    manifest_listings = 0
    parquet_reads.clear()
    r_recheck = run_post_close_session(
        store=store_recheck,
        fetcher=fetcher,
        symbols=["2330"],
        session_date=DAY3,
        official_daily_root=off_root,
        budget=budget,
        clock=_clock(f"{DAY3}T08:00:00Z"),
        pending_recheck_trading_days=5,
    )
    assert r_recheck.status == "reconciled"
    assert r_recheck.pending_recheck["rechecked_days"] == [DAY1, DAY2]
    assert len(read_reconciled_rows(store_recheck, "2330", DAY1)) == 271
    assert len(read_reconciled_rows(store_recheck, "2330", DAY2)) == 271
    assert reader_inits == 1
    assert manifest_listings == 1
    assert parquet_reads == [DAY3, DAY1, DAY2]

    # 3) Non-contiguous (DAY1 pending, DAY2 already passed, DAY3 current)
    reader_inits = 0
    manifest_listings = 0
    parquet_reads.clear()
    r_gap = run_post_close_session(
        store=store_gap,
        fetcher=fetcher,
        symbols=["2330"],
        session_date=DAY3,
        official_daily_root=off_root,
        budget=budget,
        clock=_clock(f"{DAY3}T08:00:00Z"),
        pending_recheck_trading_days=5,
    )
    assert r_gap.status == "reconciled"
    assert r_gap.pending_recheck["rechecked_days"] == [DAY1]
    assert len(read_reconciled_rows(store_gap, "2330", DAY1)) == 271
    assert reader_inits == 1
    assert manifest_listings == 1
    assert parquet_reads == [DAY3, DAY1]


def test_prior_daily_bars_contradictory_empty_files_skipped_then_passes_on_repair_replay(tmp_path, monkeypatch):
    """PR #9066 round-7 P1 repro: empty files list with nonzero stats must stay pending, not quarantine."""
    pytest.importorskip("pyarrow")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    store = _store(tmp_path / "intraday")
    off_root = tmp_path / "official"
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    syms = ["2330", "2454"]
    fetcher = _CloseFetcher({(s, d): {"close": 100.0} for s in syms for d in (DAY1, DAY2)})

    r1 = run_post_close_session(
        store=store,
        fetcher=fetcher,
        symbols=syms,
        session_date=DAY1,
        official_daily_root=off_root,
        budget=budget,
        clock=_clock(f"{DAY1}T08:00:00Z"),
    )
    assert r1.status == "pending_official"
    assert fetcher.calls == [(s, DAY1) for s in syms]

    for d in (DAY1, DAY2):
        _write_official_rows(
            off_root,
            d,
            [_std_official(f"{s}.TWSE", d, market="TWSE") for s in syms],
            mode="daily_bars",
        )

    day1_off_manifest = off_root / "daily_bars" / "_manifest" / f"date={DAY1}.json"
    orig_off_manifest_bytes = day1_off_manifest.read_bytes()
    corrupted = json.loads(orig_off_manifest_bytes.decode("utf-8"))
    corrupted["files"] = []
    assert corrupted["row_count"] == 2
    assert corrupted["symbol_count"] == 2
    assert corrupted["bytes"] > 0
    day1_off_manifest.write_text(json.dumps(corrupted), encoding="utf-8")

    day1_store_manifest_before = store.manifest_path(DAY1).read_bytes()
    r2 = run_post_close_session(
        store=store,
        fetcher=fetcher,
        symbols=syms,
        session_date=DAY2,
        official_daily_root=off_root,
        budget=budget,
        clock=_clock(f"{DAY2}T08:00:00Z"),
    )
    assert r2.status == "reconciled"
    assert r2.reconciliation_outcomes == {"2330": "pass", "2454": "pass"}
    assert r2.pending_recheck["skipped_official_error_days"] == {DAY1: "official_daily_read_error"}
    assert r2.compact_outcome()["pending_recheck"]["skipped_official_error_days"] == {
        DAY1: "official_daily_read_error"
    }
    assert r2.pending_recheck["rechecked_days"] == []
    assert r2.pending_recheck["rechecked_symbol_days"] == 0
    assert store.manifest_path(DAY1).read_bytes() == day1_store_manifest_before
    for s in syms:
        assert store.symbol_day_status(s, DAY1) == STATUS_ACCEPTED
        assert not store.quarantine_path(s, DAY1).exists()
        assert not record_path(store, s, DAY1).exists()
        assert read_reconciled_rows(store, s, DAY1) == []

    # Restore valid DAY1 manifest and replay -> 0 extra provider calls, both pass.
    day1_off_manifest.write_bytes(orig_off_manifest_bytes)
    calls_before_replay = list(fetcher.calls)
    r2_replay = run_post_close_session(
        store=store,
        fetcher=fetcher,
        symbols=syms,
        session_date=DAY2,
        official_daily_root=off_root,
        budget=budget,
        clock=_clock(f"{DAY2}T08:00:00Z"),
    )
    assert fetcher.calls == calls_before_replay
    assert r2_replay.status == "reconciled"
    assert r2_replay.pending_recheck["skipped_official_error_days"] == {}
    assert r2_replay.pending_recheck["rechecked_days"] == [DAY1]
    assert r2_replay.pending_recheck["rechecked_symbol_days"] == 2
    assert r2_replay.pending_recheck["outcomes_by_date"][DAY1] == {"2330": "pass", "2454": "pass"}
    for s in syms:
        assert len(read_reconciled_rows(store, s, DAY1)) == 271
        assert store.symbol_day_status(s, DAY1) == STATUS_ACCEPTED
        assert not store.quarantine_path(s, DAY1).exists()


@pytest.mark.parametrize(
    "mutation",
    [
        "wrong_trade_date",
        "wrong_dataset",
        "wrong_schema_version",
        "wrong_key_fields",
        "zero_generation",
        "bad_content_digest",
        "empty_files_zero_stats",
        "row_count_mismatch",
        "bytes_mismatch",
        "symbol_count_gt_row_count",
        "file_path_other_day",
        "min_gt_max_symbol",
        "duplicate_file_path",
        "missing_file_outside_range",
    ],
)
def test_prior_daily_bars_manifest_identity_and_stats_contradictions_isolated(tmp_path, monkeypatch, mutation):
    """PR #9066 round-7: contradictory prior daily_bars manifests isolate only that day and recover on replay."""
    pytest.importorskip("pyarrow")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    store = _store(tmp_path / "intraday")
    off_root = tmp_path / "official"
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    syms = ["2330", "2454"]
    fetcher = _CloseFetcher({(s, d): {"close": 100.0} for s in syms for d in (MON, DAY1, DAY2)})

    for d in (MON, DAY1):
        res = run_post_close_session(
            store=store,
            fetcher=fetcher,
            symbols=syms,
            session_date=d,
            official_daily_root=off_root,
            budget=budget,
            clock=_clock(f"{d}T08:00:00Z"),
        )
        assert res.status == "pending_official"

    for d in (MON, DAY1, DAY2):
        _write_official_rows(
            off_root,
            d,
            [_std_official(f"{s}.TWSE", d, market="TWSE") for s in syms],
            mode="daily_bars",
        )

    day1_off_manifest = off_root / "daily_bars" / "_manifest" / f"date={DAY1}.json"
    day2_off_manifest = off_root / "daily_bars" / "_manifest" / f"date={DAY2}.json"
    orig_bytes = day1_off_manifest.read_bytes()
    doc = json.loads(orig_bytes.decode("utf-8"))
    day2_doc = json.loads(day2_off_manifest.read_text(encoding="utf-8"))

    if mutation == "wrong_trade_date":
        doc["trade_date"] = DAY2
    elif mutation == "wrong_dataset":
        doc["dataset"] = "tw_price_weekly"
    elif mutation == "wrong_schema_version":
        doc["schema_version"] = "daily_bars_manifest.v99"
    elif mutation == "wrong_key_fields":
        doc["key_fields"] = ["symbol", "trade_date"]
    elif mutation == "zero_generation":
        doc["generation"] = 0
    elif mutation == "bad_content_digest":
        doc["content_digest"] = "bad-digest"
    elif mutation == "empty_files_zero_stats":
        doc["files"] = []
        doc["row_count"] = 0
        doc["symbol_count"] = 0
        doc["bytes"] = 0
    elif mutation == "row_count_mismatch":
        doc["row_count"] = int(doc["row_count"]) + 1
    elif mutation == "bytes_mismatch":
        doc["bytes"] = int(doc["bytes"]) + 1
    elif mutation == "symbol_count_gt_row_count":
        doc["symbol_count"] = int(doc["row_count"]) + 1
    elif mutation == "file_path_other_day":
        doc["files"][0]["path"] = day2_doc["files"][0]["path"]
    elif mutation == "min_gt_max_symbol":
        doc["files"][0]["min_symbol"] = "9999.TWSE"
        doc["files"][0]["max_symbol"] = "0001.TWSE"
    elif mutation == "duplicate_file_path":
        dup = dict(doc["files"][0])
        doc["files"] = [doc["files"][0], dup]
        doc["row_count"] = int(doc["row_count"]) * 2
        doc["bytes"] = int(doc["bytes"]) * 2
    elif mutation == "missing_file_outside_range":
        extra = {
            "path": f"market=TW/date={DAY1}/part-g1-99.parquet",
            "market": "TW",
            "rows": 1,
            "bytes": 123,
            "min_symbol": "9999.TWSE",
            "max_symbol": "9999.TWSE",
        }
        doc["files"] = [*doc["files"], extra]
        doc["row_count"] = int(doc["row_count"]) + 1
        doc["bytes"] = int(doc["bytes"]) + 123
    else:  # pragma: no cover
        raise AssertionError(mutation)

    day1_off_manifest.write_text(json.dumps(doc), encoding="utf-8")
    day1_store_manifest_before = store.manifest_path(DAY1).read_bytes()

    r2 = run_post_close_session(
        store=store,
        fetcher=fetcher,
        symbols=syms,
        session_date=DAY2,
        official_daily_root=off_root,
        budget=budget,
        clock=_clock(f"{DAY2}T08:00:00Z"),
    )
    assert r2.status == "reconciled"
    assert r2.reconciliation_outcomes == {"2330": "pass", "2454": "pass"}
    assert r2.pending_recheck["skipped_official_error_days"] == {DAY1: "official_daily_read_error"}
    assert r2.pending_recheck["rechecked_days"] == [MON]
    assert r2.pending_recheck["outcomes_by_date"][MON] == {"2330": "pass", "2454": "pass"}
    assert store.manifest_path(DAY1).read_bytes() == day1_store_manifest_before
    for s in syms:
        assert len(read_reconciled_rows(store, s, MON)) == 271
        assert store.symbol_day_status(s, DAY1) == STATUS_ACCEPTED
        assert not store.quarantine_path(s, DAY1).exists()
        assert not record_path(store, s, DAY1).exists()
        assert read_reconciled_rows(store, s, DAY1) == []

    # Restore valid DAY1 manifest and replay -> DAY1 passes with 0 extra provider calls.
    day1_off_manifest.write_bytes(orig_bytes)
    calls_before = list(fetcher.calls)
    r2_replay = run_post_close_session(
        store=store,
        fetcher=fetcher,
        symbols=syms,
        session_date=DAY2,
        official_daily_root=off_root,
        budget=budget,
        clock=_clock(f"{DAY2}T08:00:00Z"),
    )
    assert fetcher.calls == calls_before
    assert r2_replay.pending_recheck["skipped_official_error_days"] == {}
    assert r2_replay.pending_recheck["rechecked_days"] == [DAY1]
    assert r2_replay.pending_recheck["outcomes_by_date"][DAY1] == {"2330": "pass", "2454": "pass"}
    for s in syms:
        assert len(read_reconciled_rows(store, s, DAY1)) == 271


def test_prior_daily_bars_valid_partition_missing_symbol_still_quarantines_no_official_row(tmp_path, monkeypatch):
    """A valid prior daily_bars partition that genuinely lacks a symbol still quarantines it as no_official_row."""
    pytest.importorskip("pyarrow")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    store = _store(tmp_path / "intraday")
    off_root = tmp_path / "official"
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    syms = ["2330", "2454"]
    fetcher = _CloseFetcher({(s, d): {"close": 100.0} for s in syms for d in (DAY1, DAY2)})

    assert (
        run_post_close_session(
            store=store,
            fetcher=fetcher,
            symbols=syms,
            session_date=DAY1,
            official_daily_root=off_root,
            budget=budget,
            clock=_clock(f"{DAY1}T08:00:00Z"),
        ).status
        == "pending_official"
    )
    _write_official_rows(
        off_root,
        DAY1,
        [_std_official("2454.TWSE", DAY1, market="TWSE")],
        mode="daily_bars",
    )
    _write_official_rows(
        off_root,
        DAY2,
        [_std_official(f"{s}.TWSE", DAY2, market="TWSE") for s in syms],
        mode="daily_bars",
    )

    r2 = run_post_close_session(
        store=store,
        fetcher=fetcher,
        symbols=syms,
        session_date=DAY2,
        official_daily_root=off_root,
        budget=budget,
        clock=_clock(f"{DAY2}T08:00:00Z"),
    )
    assert r2.status == "reconciled"
    assert r2.reconciliation_outcomes == {"2330": "pass", "2454": "pass"}
    assert r2.pending_recheck["skipped_official_error_days"] == {}
    assert r2.pending_recheck["rechecked_days"] == [DAY1]
    assert r2.pending_recheck["outcomes_by_date"][DAY1] == {"2330": "no_official_row", "2454": "pass"}
    assert len(read_reconciled_rows(store, "2454", DAY1)) == 271
    assert store.symbol_day_status("2330", DAY1) == STATUS_QUARANTINED
    assert store.quarantine_path("2330", DAY1).exists()
    assert read_reconciled_rows(store, "2330", DAY1) == []


def test_prior_daily_bars_v1_manifest_still_passes_recheck(tmp_path, monkeypatch):
    """Legacy daily_bars_manifest.v1 partitions (without columns/lineage_refs/available_time) remain accepted."""
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    store = _store(tmp_path / "intraday")
    off_root = tmp_path / "official"
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    fetcher = _CloseFetcher({("2330", d): {"close": 100.0} for d in (DAY1, DAY2)})

    assert (
        run_post_close_session(
            store=store,
            fetcher=fetcher,
            symbols=["2330"],
            session_date=DAY1,
            official_daily_root=off_root,
            budget=budget,
            clock=_clock(f"{DAY1}T08:00:00Z"),
        ).status
        == "pending_official"
    )

    v1_schema = pa.schema([
        ("market", pa.string()), ("symbol", pa.string()), ("trade_date", pa.string()),
        ("open", pa.float64()), ("high", pa.float64()), ("low", pa.float64()), ("close", pa.float64()),
        ("volume", pa.float64()), ("adjusted", pa.bool_()), ("source_id", pa.string()),
        ("ingest_run_id", pa.string()), ("lineage_ref", pa.string()), ("content_hash", pa.string()),
    ])
    v1_rows = [{
        "market": "TW",
        "symbol": "2330.TWSE",
        "trade_date": DAY1,
        "open": 100.0,
        "high": 101.0,
        "low": 99.0,
        "close": 100.0,
        "volume": float(STD_VOLUME),
        "adjusted": False,
        "source_id": "s",
        "ingest_run_id": "old",
        "lineage_ref": "old",
        "content_hash": hashlib.sha256(f"v1-{DAY1}".encode("utf-8")).hexdigest(),
    }]
    part = off_root / "daily_bars" / "market=TW" / f"date={DAY1}" / "part-g1-0.parquet"
    part.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.Table.from_pylist(v1_rows, schema=v1_schema), part, compression="zstd")
    v1_manifest = {
        "schema_version": "daily_bars_manifest.v1",
        "dataset": "daily_bars",
        "key_fields": ["market", "symbol", "trade_date"],
        "trade_date": DAY1,
        "generation": 1,
        "row_count": 1,
        "symbol_count": 1,
        "bytes": part.stat().st_size,
        "content_digest": DailyBarsStore.day_digest(v1_rows),
        "files": [{
            "path": part.relative_to(off_root / "daily_bars").as_posix(),
            "market": "TW",
            "rows": 1,
            "bytes": part.stat().st_size,
            "min_symbol": "2330.TWSE",
            "max_symbol": "2330.TWSE",
        }],
    }
    manifest_dir = off_root / "daily_bars" / "_manifest"
    manifest_dir.mkdir(parents=True, exist_ok=True)
    (manifest_dir / f"date={DAY1}.json").write_text(json.dumps(v1_manifest), encoding="utf-8")

    _write_official_rows(
        off_root,
        DAY2,
        [_std_official("2330.TWSE", DAY2, market="TWSE")],
        mode="daily_bars",
    )

    r2 = run_post_close_session(
        store=store,
        fetcher=fetcher,
        symbols=["2330"],
        session_date=DAY2,
        official_daily_root=off_root,
        budget=budget,
        clock=_clock(f"{DAY2}T08:00:00Z"),
    )
    assert r2.status == "reconciled"
    assert r2.pending_recheck["skipped_official_error_days"] == {}
    assert r2.pending_recheck["rechecked_days"] == [DAY1]
    assert r2.pending_recheck["outcomes_by_date"][DAY1] == {"2330": "pass"}
    assert len(read_reconciled_rows(store, "2330", DAY1)) == 271


def _write_raw_daily_bar_day(root: Path, day: str, bars: Sequence[Mapping[str, Any]], *, ingest_run_id: str) -> None:
    DailyBarsStore(root).write_day(day, bars, ingest_run_id=ingest_run_id)


def test_prior_daily_bars_twse_tpex_conflict_control(tmp_path, monkeypatch):
    """Control group for round-8 Finding 1: untampered TWSE(100)+TPEX(99) quarantines official_row_conflict."""
    pytest.importorskip("pyarrow")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    store = _store(tmp_path / "intraday")
    off_root = tmp_path / "official"
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    fetcher = _CloseFetcher({("2330", d): {"close": 100.0} for d in (MON, DAY1, DAY2)})

    for d in (MON, DAY1):
        assert (
            run_post_close_session(
                store=store,
                fetcher=fetcher,
                symbols=["2330"],
                session_date=d,
                official_daily_root=off_root,
                budget=budget,
                clock=_clock(f"{d}T08:00:00Z"),
            ).status
            == "pending_official"
        )

    _write_official_rows(off_root, MON, [_std_official("2330.TWSE", MON, market="TWSE")], mode="daily_bars")
    _write_official_rows(
        off_root,
        DAY1,
        [
            _std_official("2330.TWSE", DAY1, market="TWSE", close=100.0),
            _std_official("2330.TPEX", DAY1, market="TPEX", close=99.0),
        ],
        mode="daily_bars",
    )
    _write_official_rows(off_root, DAY2, [_std_official("2330.TWSE", DAY2, market="TWSE")], mode="daily_bars")

    r2 = run_post_close_session(
        store=store,
        fetcher=fetcher,
        symbols=["2330"],
        session_date=DAY2,
        official_daily_root=off_root,
        budget=budget,
        clock=_clock(f"{DAY2}T08:00:00Z"),
    )
    assert r2.status == "reconciled"
    assert r2.reconciliation_outcomes == {"2330": "pass"}
    assert r2.pending_recheck["skipped_official_error_days"] == {}
    assert r2.pending_recheck["rechecked_days"] == [MON, DAY1]
    assert r2.pending_recheck["outcomes_by_date"][MON] == {"2330": "pass"}
    assert r2.pending_recheck["outcomes_by_date"][DAY1] == {"2330": "official_row_conflict"}
    assert len(read_reconciled_rows(store, "2330", MON)) == 271
    assert len(read_reconciled_rows(store, "2330", DAY2)) == 271
    assert store.symbol_day_status("2330", DAY1) == STATUS_QUARANTINED
    assert read_reconciled_rows(store, "2330", DAY1) == []


@pytest.mark.parametrize("mutation", ["tpex_shifted_bounds", "tpex_status_only"])
def test_prior_daily_bars_tpex_manifest_tamper_isolated_then_conflict_on_replay(tmp_path, monkeypatch, mutation):
    """PR #9066 round-8 Finding 1: manifest-only bounds/kind tamper on TPEX file must not falsely pass DAY1."""
    pytest.importorskip("pyarrow")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    store = _store(tmp_path / "intraday")
    off_root = tmp_path / "official"
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    fetcher = _CloseFetcher({("2330", d): {"close": 100.0} for d in (MON, DAY1, DAY2)})

    for d in (MON, DAY1):
        assert (
            run_post_close_session(
                store=store,
                fetcher=fetcher,
                symbols=["2330"],
                session_date=d,
                official_daily_root=off_root,
                budget=budget,
                clock=_clock(f"{d}T08:00:00Z"),
            ).status
            == "pending_official"
        )

    _write_official_rows(off_root, MON, [_std_official("2330.TWSE", MON, market="TWSE")], mode="daily_bars")
    _write_official_rows(
        off_root,
        DAY1,
        [
            _std_official("2330.TWSE", DAY1, market="TWSE", close=100.0),
            _std_official("2330.TPEX", DAY1, market="TPEX", close=99.0),
        ],
        mode="daily_bars",
    )
    _write_official_rows(off_root, DAY2, [_std_official("2330.TWSE", DAY2, market="TWSE")], mode="daily_bars")

    day1_off_manifest = off_root / "daily_bars" / "_manifest" / f"date={DAY1}.json"
    orig_bytes = day1_off_manifest.read_bytes()
    doc = json.loads(orig_bytes.decode("utf-8"))
    tpex_entries = [e for e in doc["files"] if e["market"] == "TPEX"]
    assert len(tpex_entries) == 1
    if mutation == "tpex_shifted_bounds":
        tpex_entries[0]["min_symbol"] = "9999.TWSE"
        tpex_entries[0]["max_symbol"] = "9999.TWSE"
    elif mutation == "tpex_status_only":
        tpex_entries[0]["kind"] = "status_only"
    else:  # pragma: no cover
        raise AssertionError(mutation)
    day1_off_manifest.write_text(json.dumps(doc), encoding="utf-8")

    day1_store_manifest_before = store.manifest_path(DAY1).read_bytes()
    r2 = run_post_close_session(
        store=store,
        fetcher=fetcher,
        symbols=["2330"],
        session_date=DAY2,
        official_daily_root=off_root,
        budget=budget,
        clock=_clock(f"{DAY2}T08:00:00Z"),
    )
    assert r2.status == "reconciled"
    assert r2.reconciliation_outcomes == {"2330": "pass"}
    assert r2.pending_recheck["skipped_official_error_days"] == {DAY1: "official_daily_read_error"}
    assert r2.pending_recheck["rechecked_days"] == [MON]
    assert r2.pending_recheck["outcomes_by_date"][MON] == {"2330": "pass"}
    assert len(read_reconciled_rows(store, "2330", DAY2)) == 271
    assert len(read_reconciled_rows(store, "2330", MON)) == 271
    assert store.manifest_path(DAY1).read_bytes() == day1_store_manifest_before
    assert store.symbol_day_status("2330", DAY1) == STATUS_ACCEPTED
    assert not store.quarantine_path("2330", DAY1).exists()
    assert not record_path(store, "2330", DAY1).exists()
    assert read_reconciled_rows(store, "2330", DAY1) == []

    # Repair manifest and replay -> 0 extra provider requests, DAY1 detects official_row_conflict.
    day1_off_manifest.write_bytes(orig_bytes)
    calls_before = list(fetcher.calls)
    r2_replay = run_post_close_session(
        store=store,
        fetcher=fetcher,
        symbols=["2330"],
        session_date=DAY2,
        official_daily_root=off_root,
        budget=budget,
        clock=_clock(f"{DAY2}T08:00:00Z"),
    )
    assert fetcher.calls == calls_before
    assert r2_replay.pending_recheck["skipped_official_error_days"] == {}
    assert r2_replay.pending_recheck["rechecked_days"] == [DAY1]
    assert r2_replay.pending_recheck["outcomes_by_date"][DAY1] == {"2330": "official_row_conflict"}
    assert store.symbol_day_status("2330", DAY1) == STATUS_QUARANTINED
    assert store.quarantine_path("2330", DAY1).exists()
    assert read_reconciled_rows(store, "2330", DAY1) == []


@pytest.mark.parametrize("mutation", ["twse_shifted_bounds", "twse_status_only"])
def test_prior_daily_bars_single_twse_manifest_tamper_not_quarantined_then_passes_on_replay(
    tmp_path, monkeypatch, mutation
):
    """PR #9066 round-8 Finding 1: manifest-only tamper on single TWSE file must not quarantine no_official_row."""
    pytest.importorskip("pyarrow")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    store = _store(tmp_path / "intraday")
    off_root = tmp_path / "official"
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    fetcher = _CloseFetcher({("2330", d): {"close": 100.0} for d in (DAY1, DAY2)})

    assert (
        run_post_close_session(
            store=store,
            fetcher=fetcher,
            symbols=["2330"],
            session_date=DAY1,
            official_daily_root=off_root,
            budget=budget,
            clock=_clock(f"{DAY1}T08:00:00Z"),
        ).status
        == "pending_official"
    )
    _write_official_rows(off_root, DAY1, [_std_official("2330.TWSE", DAY1, market="TWSE")], mode="daily_bars")
    _write_official_rows(off_root, DAY2, [_std_official("2330.TWSE", DAY2, market="TWSE")], mode="daily_bars")

    day1_off_manifest = off_root / "daily_bars" / "_manifest" / f"date={DAY1}.json"
    orig_bytes = day1_off_manifest.read_bytes()
    doc = json.loads(orig_bytes.decode("utf-8"))
    assert len(doc["files"]) == 1
    if mutation == "twse_shifted_bounds":
        doc["files"][0]["min_symbol"] = "9999.TWSE"
        doc["files"][0]["max_symbol"] = "9999.TWSE"
    elif mutation == "twse_status_only":
        doc["files"][0]["kind"] = "status_only"
    else:  # pragma: no cover
        raise AssertionError(mutation)
    day1_off_manifest.write_text(json.dumps(doc), encoding="utf-8")

    day1_store_manifest_before = store.manifest_path(DAY1).read_bytes()
    r2 = run_post_close_session(
        store=store,
        fetcher=fetcher,
        symbols=["2330"],
        session_date=DAY2,
        official_daily_root=off_root,
        budget=budget,
        clock=_clock(f"{DAY2}T08:00:00Z"),
    )
    assert r2.status == "reconciled"
    assert r2.reconciliation_outcomes == {"2330": "pass"}
    assert r2.pending_recheck["skipped_official_error_days"] == {DAY1: "official_daily_read_error"}
    assert r2.pending_recheck["rechecked_days"] == []
    assert store.manifest_path(DAY1).read_bytes() == day1_store_manifest_before
    assert store.symbol_day_status("2330", DAY1) == STATUS_ACCEPTED
    assert not store.quarantine_path("2330", DAY1).exists()
    assert not record_path(store, "2330", DAY1).exists()
    assert read_reconciled_rows(store, "2330", DAY1) == []

    # Repair manifest and replay -> 0 extra provider requests, DAY1 passes with 271 rows.
    day1_off_manifest.write_bytes(orig_bytes)
    calls_before = list(fetcher.calls)
    r2_replay = run_post_close_session(
        store=store,
        fetcher=fetcher,
        symbols=["2330"],
        session_date=DAY2,
        official_daily_root=off_root,
        budget=budget,
        clock=_clock(f"{DAY2}T08:00:00Z"),
    )
    assert fetcher.calls == calls_before
    assert r2_replay.pending_recheck["skipped_official_error_days"] == {}
    assert r2_replay.pending_recheck["rechecked_days"] == [DAY1]
    assert r2_replay.pending_recheck["outcomes_by_date"][DAY1] == {"2330": "pass"}
    assert len(read_reconciled_rows(store, "2330", DAY1)) == 271


@pytest.mark.parametrize(
    "mutation",
    [
        "status_only_stripped_kind",
        "parquet_missing_stats",
        "parquet_wrong_trade_date",
        "file_limit_exceeded",
    ],
)
def test_prior_daily_bars_parquet_metadata_contradictions_isolated_and_recover(
    tmp_path, monkeypatch, mutation
):
    """PR #9066 round-8 Finding 1: Parquet metadata contradictions and file caps isolate DAY1 safely."""
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    store = _store(tmp_path / "intraday")
    off_root = tmp_path / "official"
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    syms = ["2330", "2454"]
    fetcher = _CloseFetcher({(s, d): {"close": 100.0} for s in syms for d in (MON, DAY1, DAY2)})

    for d in (MON, DAY1):
        assert (
            run_post_close_session(
                store=store,
                fetcher=fetcher,
                symbols=syms,
                session_date=d,
                official_daily_root=off_root,
                budget=budget,
                clock=_clock(f"{d}T08:00:00Z"),
            ).status
            == "pending_official"
        )

    _write_official_rows(
        off_root, MON, [_std_official(f"{s}.TWSE", MON, market="TWSE") for s in syms], mode="daily_bars"
    )
    _write_official_rows(
        off_root, DAY2, [_std_official(f"{s}.TWSE", DAY2, market="TWSE") for s in syms], mode="daily_bars"
    )
    if mutation == "status_only_stripped_kind":
        _write_raw_daily_bar_day(
            off_root,
            DAY1,
            [
                {
                    "market": "TWSE",
                    "symbol": "2454.TWSE",
                    "trade_date": DAY1,
                    "open": 100.0,
                    "high": 101.0,
                    "low": 99.0,
                    "close": 100.0,
                    "volume": float(STD_VOLUME),
                    "adjusted": False,
                    "source_id": "s",
                    "lineage_ref": "r1",
                    "content_hash": f"{DAY1}-2454-traded",
                    "trading_status": "traded",
                },
                {
                    "market": "TWSE",
                    "symbol": "2330.TWSE",
                    "trade_date": DAY1,
                    "open": None,
                    "high": None,
                    "low": None,
                    "close": None,
                    "volume": None,
                    "adjusted": False,
                    "source_id": "s",
                    "lineage_ref": "r2",
                    "content_hash": f"{DAY1}-2330-status",
                    "trading_status": "not_traded",
                },
            ],
            ingest_run_id=f"run-{DAY1}",
        )
    elif mutation == "file_limit_exceeded":
        _write_official_rows(
            off_root,
            DAY1,
            [
                _std_official("2330.TWSE", DAY1, market="TWSE"),
                _std_official("2454.TPEX", DAY1, market="TPEX"),
            ],
            mode="daily_bars",
        )
    else:
        _write_official_rows(
            off_root, DAY1, [_std_official(f"{s}.TWSE", DAY1, market="TWSE") for s in syms], mode="daily_bars"
        )

    day1_off_manifest = off_root / "daily_bars" / "_manifest" / f"date={DAY1}.json"
    orig_manifest_bytes = day1_off_manifest.read_bytes()
    doc = json.loads(orig_manifest_bytes.decode("utf-8"))
    orig_parquet_path: Path | None = None
    orig_parquet_bytes: bytes | None = None
    orig_file_limit = intraday_backfill._MAX_PRIOR_DAILY_BARS_FILES

    if mutation == "status_only_stripped_kind":
        status_entries = [e for e in doc["files"] if e.get("kind") == "status_only"]
        assert len(status_entries) == 1
        status_entries[0].pop("kind")
        day1_off_manifest.write_text(json.dumps(doc), encoding="utf-8")
    elif mutation == "parquet_missing_stats":
        orig_parquet_path = off_root / "daily_bars" / doc["files"][0]["path"]
        orig_parquet_bytes = orig_parquet_path.read_bytes()
        table = pq.read_table(orig_parquet_path)
        pq.write_table(table, orig_parquet_path, compression="zstd", write_statistics=False)
        new_size = orig_parquet_path.stat().st_size
        doc["files"][0]["bytes"] = new_size
        doc["bytes"] = sum(int(e["bytes"]) for e in doc["files"])
        day1_off_manifest.write_text(json.dumps(doc), encoding="utf-8")
    elif mutation == "parquet_wrong_trade_date":
        orig_parquet_path = off_root / "daily_bars" / doc["files"][0]["path"]
        orig_parquet_bytes = orig_parquet_path.read_bytes()
        table = pq.read_table(orig_parquet_path)
        col_idx = table.schema.get_field_index("trade_date")
        bad_dates = pa.array([DAY2] * table.num_rows, type=pa.string())
        table = table.set_column(col_idx, table.schema.field(col_idx), bad_dates)
        pq.write_table(table, orig_parquet_path, compression="zstd")
        new_size = orig_parquet_path.stat().st_size
        doc["files"][0]["bytes"] = new_size
        doc["bytes"] = sum(int(e["bytes"]) for e in doc["files"])
        day1_off_manifest.write_text(json.dumps(doc), encoding="utf-8")
    elif mutation == "file_limit_exceeded":
        assert len(doc["files"]) == 2
        monkeypatch.setattr(intraday_backfill, "_MAX_PRIOR_DAILY_BARS_FILES", 1)
    else:  # pragma: no cover
        raise AssertionError(mutation)

    day1_store_manifest_before = store.manifest_path(DAY1).read_bytes()
    r2 = run_post_close_session(
        store=store,
        fetcher=fetcher,
        symbols=syms,
        session_date=DAY2,
        official_daily_root=off_root,
        budget=budget,
        clock=_clock(f"{DAY2}T08:00:00Z"),
    )
    assert r2.status == "reconciled"
    assert r2.reconciliation_outcomes == {"2330": "pass", "2454": "pass"}
    assert r2.pending_recheck["skipped_official_error_days"] == {DAY1: "official_daily_read_error"}
    assert r2.pending_recheck["rechecked_days"] == [MON]
    assert r2.pending_recheck["outcomes_by_date"][MON] == {"2330": "pass", "2454": "pass"}
    assert store.manifest_path(DAY1).read_bytes() == day1_store_manifest_before
    for s in syms:
        assert len(read_reconciled_rows(store, s, MON)) == 271
        assert store.symbol_day_status(s, DAY1) == STATUS_ACCEPTED
        assert not store.quarantine_path(s, DAY1).exists()
        assert not record_path(store, s, DAY1).exists()
        assert read_reconciled_rows(store, s, DAY1) == []

    # Restore valid state and replay -> 0 extra provider requests.
    if orig_parquet_path is not None and orig_parquet_bytes is not None:
        orig_parquet_path.write_bytes(orig_parquet_bytes)
    day1_off_manifest.write_bytes(orig_manifest_bytes)
    monkeypatch.setattr(intraday_backfill, "_MAX_PRIOR_DAILY_BARS_FILES", orig_file_limit)
    calls_before = list(fetcher.calls)
    r2_replay = run_post_close_session(
        store=store,
        fetcher=fetcher,
        symbols=syms,
        session_date=DAY2,
        official_daily_root=off_root,
        budget=budget,
        clock=_clock(f"{DAY2}T08:00:00Z"),
    )
    assert fetcher.calls == calls_before
    assert r2_replay.pending_recheck["skipped_official_error_days"] == {}
    assert r2_replay.pending_recheck["rechecked_days"] == [DAY1]
    if mutation == "status_only_stripped_kind":
        assert r2_replay.pending_recheck["outcomes_by_date"][DAY1] == {"2330": "no_official_row", "2454": "pass"}
        assert store.symbol_day_status("2330", DAY1) == STATUS_QUARANTINED
        assert len(read_reconciled_rows(store, "2454", DAY1)) == 271
    else:
        assert r2_replay.pending_recheck["outcomes_by_date"][DAY1] == {"2330": "pass", "2454": "pass"}
        for s in syms:
            assert len(read_reconciled_rows(store, s, DAY1)) == 271


def test_prior_daily_bars_valid_status_only_file_preserves_no_official_row_semantics(tmp_path, monkeypatch):
    """Valid price + status_only Parquet partitions keep existing semantics (2454 passes, 2330 no_official_row)."""
    pytest.importorskip("pyarrow")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    store = _store(tmp_path / "intraday")
    off_root = tmp_path / "official"
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    syms = ["2330", "2454"]
    fetcher = _CloseFetcher({(s, d): {"close": 100.0} for s in syms for d in (DAY1, DAY2)})

    assert (
        run_post_close_session(
            store=store,
            fetcher=fetcher,
            symbols=syms,
            session_date=DAY1,
            official_daily_root=off_root,
            budget=budget,
            clock=_clock(f"{DAY1}T08:00:00Z"),
        ).status
        == "pending_official"
    )
    _write_raw_daily_bar_day(
        off_root,
        DAY1,
        [
            {
                "market": "TWSE",
                "symbol": "2454.TWSE",
                "trade_date": DAY1,
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.0,
                "volume": float(STD_VOLUME),
                "adjusted": False,
                "source_id": "s",
                "lineage_ref": "r1",
                "content_hash": f"{DAY1}-2454-traded",
                "trading_status": "traded",
            },
            {
                "market": "TWSE",
                "symbol": "2330.TWSE",
                "trade_date": DAY1,
                "open": None,
                "high": None,
                "low": None,
                "close": None,
                "volume": None,
                "adjusted": False,
                "source_id": "s",
                "lineage_ref": "r2",
                "content_hash": f"{DAY1}-2330-status",
                "trading_status": "not_traded",
            },
        ],
        ingest_run_id=f"run-{DAY1}",
    )
    _write_official_rows(
        off_root, DAY2, [_std_official(f"{s}.TWSE", DAY2, market="TWSE") for s in syms], mode="daily_bars"
    )

    r2 = run_post_close_session(
        store=store,
        fetcher=fetcher,
        symbols=syms,
        session_date=DAY2,
        official_daily_root=off_root,
        budget=budget,
        clock=_clock(f"{DAY2}T08:00:00Z"),
    )
    assert r2.status == "reconciled"
    assert r2.reconciliation_outcomes == {"2330": "pass", "2454": "pass"}
    assert r2.pending_recheck["skipped_official_error_days"] == {}
    assert r2.pending_recheck["rechecked_days"] == [DAY1]
    assert r2.pending_recheck["outcomes_by_date"][DAY1] == {"2330": "no_official_row", "2454": "pass"}
    assert len(read_reconciled_rows(store, "2454", DAY1)) == 271
    assert store.symbol_day_status("2330", DAY1) == STATUS_QUARANTINED
    assert store.quarantine_path("2330", DAY1).exists()
    assert read_reconciled_rows(store, "2330", DAY1) == []


@pytest.mark.parametrize("field,bad_value", [("close", 1e30), ("volume", 1e30)])
def test_prior_daily_bars_huge_decimal_isolated_then_passes_on_repair_replay(
    tmp_path, monkeypatch, field, bad_value
):
    """PR #9066 round-8 Finding 2: prior-day close/volume=1e30 isolates only DAY1 without aborting DAY2/MON."""
    pytest.importorskip("pyarrow")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    store = _store(tmp_path / "intraday")
    off_root = tmp_path / "official"
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    fetcher = _CloseFetcher({("2330", d): {"close": 100.0} for d in (MON, DAY1, DAY2)})

    for d in (MON, DAY1):
        assert (
            run_post_close_session(
                store=store,
                fetcher=fetcher,
                symbols=["2330"],
                session_date=d,
                official_daily_root=off_root,
                budget=budget,
                clock=_clock(f"{d}T08:00:00Z"),
            ).status
            == "pending_official"
        )

    _write_official_rows(off_root, MON, [_std_official("2330.TWSE", MON, market="TWSE")], mode="daily_bars")
    bad_bar = {
        "market": "TWSE",
        "symbol": "2330.TWSE",
        "trade_date": DAY1,
        "open": 100.0,
        "high": 101.0,
        "low": 99.0,
        "close": 100.0,
        "volume": float(STD_VOLUME),
        "adjusted": False,
        "source_id": "s",
        "lineage_ref": "r-bad",
        "content_hash": f"{DAY1}-2330-bad-{field}",
        "trading_status": "traded",
    }
    bad_bar[field] = bad_value
    _write_raw_daily_bar_day(off_root, DAY1, [bad_bar], ingest_run_id=f"run-{DAY1}-bad")
    _write_official_rows(off_root, DAY2, [_std_official("2330.TWSE", DAY2, market="TWSE")], mode="daily_bars")

    day1_store_manifest_before = store.manifest_path(DAY1).read_bytes()
    r2 = run_post_close_session(
        store=store,
        fetcher=fetcher,
        symbols=["2330"],
        session_date=DAY2,
        official_daily_root=off_root,
        budget=budget,
        clock=_clock(f"{DAY2}T08:00:00Z"),
    )
    assert r2.status == "reconciled"
    assert r2.reconciliation_outcomes == {"2330": "pass"}
    assert r2.pending_recheck["skipped_official_error_days"] == {DAY1: "official_daily_read_error"}
    assert r2.pending_recheck["rechecked_days"] == [MON]
    assert r2.pending_recheck["outcomes_by_date"][MON] == {"2330": "pass"}
    assert record_path(store, "2330", DAY2).exists()
    assert len(read_reconciled_rows(store, "2330", DAY2)) == 271
    assert len(read_reconciled_rows(store, "2330", MON)) == 271
    assert store.manifest_path(DAY1).read_bytes() == day1_store_manifest_before
    assert store.symbol_day_status("2330", DAY1) == STATUS_ACCEPTED
    assert not store.quarantine_path("2330", DAY1).exists()
    assert not record_path(store, "2330", DAY1).exists()
    assert read_reconciled_rows(store, "2330", DAY1) == []

    # Repair DAY1 via normal DailyBarsStore writer and replay -> 0 extra provider requests, DAY1 passes.
    good_bar = dict(bad_bar, close=100.0, volume=float(STD_VOLUME), content_hash=f"{DAY1}-2330-repaired-{field}")
    _write_raw_daily_bar_day(off_root, DAY1, [good_bar], ingest_run_id=f"run-{DAY1}-repair")
    calls_before = list(fetcher.calls)
    r2_replay = run_post_close_session(
        store=store,
        fetcher=fetcher,
        symbols=["2330"],
        session_date=DAY2,
        official_daily_root=off_root,
        budget=budget,
        clock=_clock(f"{DAY2}T08:00:00Z"),
    )
    assert fetcher.calls == calls_before
    assert r2_replay.pending_recheck["skipped_official_error_days"] == {}
    assert r2_replay.pending_recheck["rechecked_days"] == [DAY1]
    assert r2_replay.pending_recheck["outcomes_by_date"][DAY1] == {"2330": "pass"}
    assert len(read_reconciled_rows(store, "2330", DAY1)) == 271


@pytest.mark.parametrize("lookback", [0, 5])
def test_current_day_daily_bars_huge_close_preserves_invalid_operation(tmp_path, monkeypatch, lookback):
    """PR #9066 round-8 Finding 2: current-day close=1e30 still raises InvalidOperation regardless of lookback."""
    pytest.importorskip("pyarrow")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    store = _store(tmp_path / "intraday")
    off_root = tmp_path / "official"
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    fetcher = _CloseFetcher({("2330", d): {"close": 100.0} for d in (DAY1, DAY2)})

    assert (
        run_post_close_session(
            store=store,
            fetcher=fetcher,
            symbols=["2330"],
            session_date=DAY1,
            official_daily_root=off_root,
            budget=budget,
            clock=_clock(f"{DAY1}T08:00:00Z"),
        ).status
        == "pending_official"
    )
    _write_official_rows(off_root, DAY1, [_std_official("2330.TWSE", DAY1, market="TWSE")], mode="daily_bars")
    _write_raw_daily_bar_day(
        off_root,
        DAY2,
        [
            {
                "market": "TWSE",
                "symbol": "2330.TWSE",
                "trade_date": DAY2,
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 1e30,
                "volume": float(STD_VOLUME),
                "adjusted": False,
                "source_id": "s",
                "lineage_ref": "r-cur-bad",
                "content_hash": f"{DAY2}-2330-bad-close",
                "trading_status": "traded",
            }
        ],
        ingest_run_id=f"run-{DAY2}-bad",
    )

    with pytest.raises(InvalidOperation):
        run_post_close_session(
            store=store,
            fetcher=fetcher,
            symbols=["2330"],
            session_date=DAY2,
            official_daily_root=off_root,
            budget=budget,
            clock=_clock(f"{DAY2}T08:00:00Z"),
            pending_recheck_trading_days=lookback,
        )


def _rename_parquet_column(pq: Any, part: Path, old_name: str, new_name: str) -> None:
    table = pq.ParquetFile(part).read()
    names = [new_name if name == old_name else name for name in table.column_names]
    pq.write_table(table.rename_columns(names), part, compression="zstd", row_group_size=1000)


def test_prior_daily_bars_renamed_available_time_column_isolated_then_pending_and_pass_on_replay(
    tmp_path, monkeypatch
):
    """PR #9066 round-9: renaming available_time in prior daily_bars Parquet must not backdate to 06:30Z."""
    pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    store = _store(tmp_path / "intraday")
    off_root = tmp_path / "official"
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    fetcher = _CloseFetcher({("2330", d): {"close": 100.0} for d in (MON, DAY1, DAY2)})

    for d in (MON, DAY1):
        assert (
            run_post_close_session(
                store=store,
                fetcher=fetcher,
                symbols=["2330"],
                session_date=d,
                official_daily_root=off_root,
                budget=budget,
                clock=_clock(f"{d}T08:00:00Z"),
            ).status
            == "pending_official"
        )

    _write_official_rows(off_root, MON, [_std_official("2330.TWSE", MON, market="TWSE")], mode="daily_bars")
    _write_official_rows(
        off_root,
        DAY1,
        [_std_official("2330.TWSE", DAY1, market="TWSE", avail=f"{DAY2}T12:00:00Z")],
        mode="daily_bars",
    )
    _write_official_rows(off_root, DAY2, [_std_official("2330.TWSE", DAY2, market="TWSE")], mode="daily_bars")

    day1_off_manifest = off_root / "daily_bars" / "_manifest" / f"date={DAY1}.json"
    doc = json.loads(day1_off_manifest.read_text(encoding="utf-8"))
    part = off_root / "daily_bars" / doc["files"][0]["path"]
    orig_parquet_bytes = part.read_bytes()
    _rename_parquet_column(pq, part, "available_time", "available_date")
    assert part.stat().st_size == len(orig_parquet_bytes)

    day1_store_manifest_before = store.manifest_path(DAY1).read_bytes()
    r2 = run_post_close_session(
        store=store,
        fetcher=fetcher,
        symbols=["2330"],
        session_date=DAY2,
        official_daily_root=off_root,
        budget=budget,
        clock=_clock(f"{DAY2}T08:00:00Z"),
    )
    assert r2.status == "reconciled"
    assert r2.reconciliation_outcomes == {"2330": "pass"}
    assert r2.pending_recheck["skipped_official_error_days"] == {DAY1: "official_daily_read_error"}
    assert r2.pending_recheck["rechecked_days"] == [MON]
    assert r2.pending_recheck["outcomes_by_date"][MON] == {"2330": "pass"}
    assert len(read_reconciled_rows(store, "2330", MON)) == 271
    assert store.manifest_path(DAY1).read_bytes() == day1_store_manifest_before
    assert store.symbol_day_status("2330", DAY1) == STATUS_ACCEPTED
    assert not store.quarantine_path("2330", DAY1).exists()
    assert not record_path(store, "2330", DAY1).exists()
    assert read_reconciled_rows(store, "2330", DAY1) == []

    # Restore original Parquet and replay at 08:00Z -> still pending_official, 0 extra provider requests.
    part.write_bytes(orig_parquet_bytes)
    calls_before = list(fetcher.calls)
    r2_pending = run_post_close_session(
        store=store,
        fetcher=fetcher,
        symbols=["2330"],
        session_date=DAY2,
        official_daily_root=off_root,
        budget=budget,
        clock=_clock(f"{DAY2}T08:00:00Z"),
    )
    assert fetcher.calls == calls_before
    assert r2_pending.pending_recheck["skipped_official_error_days"] == {}
    assert r2_pending.pending_recheck["outcomes_by_date"][DAY1] == {"2330": "pending_official"}
    assert not record_path(store, "2330", DAY1).exists()
    assert read_reconciled_rows(store, "2330", DAY1) == []

    # Replay at 12:30Z -> pass with exact official_available_at and 0 extra provider requests.
    r2_later = run_post_close_session(
        store=store,
        fetcher=fetcher,
        symbols=["2330"],
        session_date=DAY2,
        official_daily_root=off_root,
        budget=budget,
        clock=_clock(f"{DAY2}T12:30:00Z"),
    )
    assert fetcher.calls == calls_before
    assert r2_later.pending_recheck["skipped_official_error_days"] == {}
    assert r2_later.pending_recheck["outcomes_by_date"][DAY1] == {"2330": "pass"}
    rec_day1 = read_record(store, "2330", DAY1)
    assert rec_day1 is not None
    assert rec_day1["official_available_at"] == f"{DAY2}T12:00:00Z"
    assert len(read_reconciled_rows(store, "2330", DAY1)) == 271


@pytest.mark.parametrize(
    "old_col,new_col",
    [
        ("volume", "shares"),
        ("open", "op_x"),
        ("high", "peak"),
        ("low", "lw0"),
        ("content_hash", "content_sha1"),
    ],
)
def test_prior_daily_bars_renamed_reconcile_column_single_twse_isolated_then_passes_on_replay(
    tmp_path, monkeypatch, old_col, new_col
):
    """PR #9066 round-9: renaming OHLCV/content_hash in single-TWSE prior daily_bars isolates DAY1 safely."""
    pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    store = _store(tmp_path / "intraday")
    off_root = tmp_path / "official"
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    fetcher = _CloseFetcher({("2330", d): {"close": 100.0} for d in (MON, DAY1, DAY2)})

    for d in (MON, DAY1):
        assert (
            run_post_close_session(
                store=store,
                fetcher=fetcher,
                symbols=["2330"],
                session_date=d,
                official_daily_root=off_root,
                budget=budget,
                clock=_clock(f"{d}T08:00:00Z"),
            ).status
            == "pending_official"
        )

    for d in (MON, DAY1, DAY2):
        _write_official_rows(off_root, d, [_std_official("2330.TWSE", d, market="TWSE")], mode="daily_bars")

    day1_off_manifest = off_root / "daily_bars" / "_manifest" / f"date={DAY1}.json"
    orig_manifest_bytes = day1_off_manifest.read_bytes()
    doc = json.loads(orig_manifest_bytes.decode("utf-8"))
    part = off_root / "daily_bars" / doc["files"][0]["path"]
    orig_parquet_bytes = part.read_bytes()
    _rename_parquet_column(pq, part, old_col, new_col)
    new_size = part.stat().st_size
    if new_size != len(orig_parquet_bytes):
        doc["files"][0]["bytes"] = new_size
        doc["bytes"] = sum(int(e["bytes"]) for e in doc["files"])
        day1_off_manifest.write_text(json.dumps(doc), encoding="utf-8")

    day1_store_manifest_before = store.manifest_path(DAY1).read_bytes()
    r2 = run_post_close_session(
        store=store,
        fetcher=fetcher,
        symbols=["2330"],
        session_date=DAY2,
        official_daily_root=off_root,
        budget=budget,
        clock=_clock(f"{DAY2}T08:00:00Z"),
    )
    assert r2.status == "reconciled"
    assert r2.reconciliation_outcomes == {"2330": "pass"}
    assert r2.pending_recheck["skipped_official_error_days"] == {DAY1: "official_daily_read_error"}
    assert r2.pending_recheck["rechecked_days"] == [MON]
    assert r2.pending_recheck["outcomes_by_date"][MON] == {"2330": "pass"}
    assert len(read_reconciled_rows(store, "2330", MON)) == 271
    assert store.manifest_path(DAY1).read_bytes() == day1_store_manifest_before
    assert store.symbol_day_status("2330", DAY1) == STATUS_ACCEPTED
    assert not store.quarantine_path("2330", DAY1).exists()
    assert not record_path(store, "2330", DAY1).exists()
    assert read_reconciled_rows(store, "2330", DAY1) == []

    part.write_bytes(orig_parquet_bytes)
    day1_off_manifest.write_bytes(orig_manifest_bytes)
    calls_before = list(fetcher.calls)
    r2_replay = run_post_close_session(
        store=store,
        fetcher=fetcher,
        symbols=["2330"],
        session_date=DAY2,
        official_daily_root=off_root,
        budget=budget,
        clock=_clock(f"{DAY2}T08:00:00Z"),
    )
    assert fetcher.calls == calls_before
    assert r2_replay.pending_recheck["skipped_official_error_days"] == {}
    assert r2_replay.pending_recheck["rechecked_days"] == [DAY1]
    assert r2_replay.pending_recheck["outcomes_by_date"][DAY1] == {"2330": "pass"}
    assert len(read_reconciled_rows(store, "2330", DAY1)) == 271


@pytest.mark.parametrize("old_col,new_col", [("volume", "shares"), ("high", "peak")])
def test_prior_daily_bars_dual_market_tpex_renamed_column_isolated_then_conflict_on_replay(
    tmp_path, monkeypatch, old_col, new_col
):
    """PR #9066 round-9: renaming volume/high only in TPEX shard must not let TWSE pass over conflict."""
    pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    store = _store(tmp_path / "intraday")
    off_root = tmp_path / "official"
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    fetcher = _CloseFetcher({("2330", d): {"close": 100.0} for d in (DAY1, DAY2)})

    assert (
        run_post_close_session(
            store=store,
            fetcher=fetcher,
            symbols=["2330"],
            session_date=DAY1,
            official_daily_root=off_root,
            budget=budget,
            clock=_clock(f"{DAY1}T08:00:00Z"),
        ).status
        == "pending_official"
    )
    _write_official_rows(
        off_root,
        DAY1,
        [
            _std_official("2330.TWSE", DAY1, market="TWSE", close=100.0),
            _std_official("2330.TPEX", DAY1, market="TPEX", close=99.0),
        ],
        mode="daily_bars",
    )
    _write_official_rows(off_root, DAY2, [_std_official("2330.TWSE", DAY2, market="TWSE")], mode="daily_bars")

    day1_off_manifest = off_root / "daily_bars" / "_manifest" / f"date={DAY1}.json"
    doc = json.loads(day1_off_manifest.read_text(encoding="utf-8"))
    tpex_entries = [e for e in doc["files"] if e["market"] == "TPEX"]
    assert len(tpex_entries) == 1
    tpex_part = off_root / "daily_bars" / tpex_entries[0]["path"]
    orig_tpex_bytes = tpex_part.read_bytes()
    _rename_parquet_column(pq, tpex_part, old_col, new_col)
    assert tpex_part.stat().st_size == len(orig_tpex_bytes)

    day1_store_manifest_before = store.manifest_path(DAY1).read_bytes()
    r2 = run_post_close_session(
        store=store,
        fetcher=fetcher,
        symbols=["2330"],
        session_date=DAY2,
        official_daily_root=off_root,
        budget=budget,
        clock=_clock(f"{DAY2}T08:00:00Z"),
    )
    assert r2.status == "reconciled"
    assert r2.reconciliation_outcomes == {"2330": "pass"}
    assert r2.pending_recheck["skipped_official_error_days"] == {DAY1: "official_daily_read_error"}
    assert r2.pending_recheck["rechecked_days"] == []
    assert store.manifest_path(DAY1).read_bytes() == day1_store_manifest_before
    assert store.symbol_day_status("2330", DAY1) == STATUS_ACCEPTED
    assert not store.quarantine_path("2330", DAY1).exists()
    assert not record_path(store, "2330", DAY1).exists()
    assert read_reconciled_rows(store, "2330", DAY1) == []

    tpex_part.write_bytes(orig_tpex_bytes)
    calls_before = list(fetcher.calls)
    r2_replay = run_post_close_session(
        store=store,
        fetcher=fetcher,
        symbols=["2330"],
        session_date=DAY2,
        official_daily_root=off_root,
        budget=budget,
        clock=_clock(f"{DAY2}T08:00:00Z"),
    )
    assert fetcher.calls == calls_before
    assert r2_replay.pending_recheck["skipped_official_error_days"] == {}
    assert r2_replay.pending_recheck["rechecked_days"] == [DAY1]
    assert r2_replay.pending_recheck["outcomes_by_date"][DAY1] == {"2330": "official_row_conflict"}
    assert store.symbol_day_status("2330", DAY1) == STATUS_QUARANTINED
    assert read_reconciled_rows(store, "2330", DAY1) == []


@pytest.mark.parametrize(
    "mutation",
    [
        "v2_missing_columns_key",
        "v2_columns_drop_available_time_both",
        "v2_columns_drop_volume_both",
        "v2_columns_drop_content_hash_both",
        "v2_manifest_extra_column",
        "v2_wrong_available_time_type",
        "v1_missing_volume_column",
        "v1_missing_content_hash_column",
    ],
)
def test_prior_daily_bars_schema_declaration_and_v1_contradictions_isolated_then_passes_on_replay(
    tmp_path, monkeypatch, mutation
):
    """PR #9066 round-9: version-aware manifest columns and Parquet schema/type contradictions isolate DAY1."""
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    store = _store(tmp_path / "intraday")
    off_root = tmp_path / "official"
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    fetcher = _CloseFetcher({("2330", d): {"close": 100.0} for d in (MON, DAY1, DAY2)})

    for d in (MON, DAY1):
        assert (
            run_post_close_session(
                store=store,
                fetcher=fetcher,
                symbols=["2330"],
                session_date=d,
                official_daily_root=off_root,
                budget=budget,
                clock=_clock(f"{d}T08:00:00Z"),
            ).status
            == "pending_official"
        )

    _write_official_rows(off_root, MON, [_std_official("2330.TWSE", MON, market="TWSE")], mode="daily_bars")
    _write_official_rows(off_root, DAY2, [_std_official("2330.TWSE", DAY2, market="TWSE")], mode="daily_bars")

    day1_off_manifest = off_root / "daily_bars" / "_manifest" / f"date={DAY1}.json"
    if mutation.startswith("v1_"):
        v1_schema = pa.schema([
            ("market", pa.string()), ("symbol", pa.string()), ("trade_date", pa.string()),
            ("open", pa.float64()), ("high", pa.float64()), ("low", pa.float64()), ("close", pa.float64()),
            ("volume", pa.float64()), ("adjusted", pa.bool_()), ("source_id", pa.string()),
            ("ingest_run_id", pa.string()), ("lineage_ref", pa.string()), ("content_hash", pa.string()),
        ])
        v1_rows = [{
            "market": "TW",
            "symbol": "2330.TWSE",
            "trade_date": DAY1,
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.0,
            "volume": float(STD_VOLUME),
            "adjusted": False,
            "source_id": "s",
            "ingest_run_id": "old",
            "lineage_ref": "old",
            "content_hash": hashlib.sha256(f"v1-{DAY1}".encode("utf-8")).hexdigest(),
        }]
        part = off_root / "daily_bars" / "market=TW" / f"date={DAY1}" / "part-g1-0.parquet"
        part.parent.mkdir(parents=True, exist_ok=True)
        pq.write_table(pa.Table.from_pylist(v1_rows, schema=v1_schema), part, compression="zstd", row_group_size=1000)
        orig_parquet_bytes = part.read_bytes()
        v1_manifest = {
            "schema_version": "daily_bars_manifest.v1",
            "dataset": "daily_bars",
            "key_fields": ["market", "symbol", "trade_date"],
            "trade_date": DAY1,
            "generation": 1,
            "row_count": 1,
            "symbol_count": 1,
            "bytes": len(orig_parquet_bytes),
            "content_digest": DailyBarsStore.day_digest(v1_rows),
            "files": [{
                "path": part.relative_to(off_root / "daily_bars").as_posix(),
                "market": "TW",
                "rows": 1,
                "bytes": len(orig_parquet_bytes),
                "min_symbol": "2330.TWSE",
                "max_symbol": "2330.TWSE",
            }],
        }
        day1_off_manifest.parent.mkdir(parents=True, exist_ok=True)
        orig_manifest_bytes = json.dumps(v1_manifest).encode("utf-8")
        day1_off_manifest.write_bytes(orig_manifest_bytes)
        doc = json.loads(orig_manifest_bytes.decode("utf-8"))
        drop_col = "volume" if mutation == "v1_missing_volume_column" else "content_hash"
        table = pq.ParquetFile(part).read().drop_columns([drop_col])
        pq.write_table(table, part, compression="zstd", row_group_size=1000)
        doc["files"][0]["bytes"] = part.stat().st_size
        doc["bytes"] = part.stat().st_size
        day1_off_manifest.write_text(json.dumps(doc), encoding="utf-8")
    else:
        _write_official_rows(off_root, DAY1, [_std_official("2330.TWSE", DAY1, market="TWSE")], mode="daily_bars")
        orig_manifest_bytes = day1_off_manifest.read_bytes()
        doc = json.loads(orig_manifest_bytes.decode("utf-8"))
        part = off_root / "daily_bars" / doc["files"][0]["path"]
        orig_parquet_bytes = part.read_bytes()
        if mutation == "v2_missing_columns_key":
            doc.pop("columns")
        elif mutation == "v2_columns_drop_available_time_both":
            doc["columns"] = [c for c in doc["columns"] if c != "available_time"]
            table = pq.ParquetFile(part).read().drop_columns(["available_time"])
            pq.write_table(table, part, compression="zstd", row_group_size=1000)
            doc["files"][0]["bytes"] = part.stat().st_size
            doc["bytes"] = part.stat().st_size
        elif mutation == "v2_columns_drop_volume_both":
            doc["columns"] = [c for c in doc["columns"] if c != "volume"]
            table = pq.ParquetFile(part).read().drop_columns(["volume"])
            pq.write_table(table, part, compression="zstd", row_group_size=1000)
            doc["files"][0]["bytes"] = part.stat().st_size
            doc["bytes"] = part.stat().st_size
        elif mutation == "v2_columns_drop_content_hash_both":
            doc["columns"] = [c for c in doc["columns"] if c != "content_hash"]
            table = pq.ParquetFile(part).read().drop_columns(["content_hash"])
            pq.write_table(table, part, compression="zstd", row_group_size=1000)
            doc["files"][0]["bytes"] = part.stat().st_size
            doc["bytes"] = part.stat().st_size
        elif mutation == "v2_manifest_extra_column":
            doc["columns"] = [*doc["columns"], "ghost_col"]
        elif mutation == "v2_wrong_available_time_type":
            table = pq.ParquetFile(part).read()
            col_idx = table.schema.get_field_index("available_time")
            table = table.set_column(col_idx, pa.field("available_time", pa.float64()), pa.array([1.0] * table.num_rows))
            pq.write_table(table, part, compression="zstd", row_group_size=1000)
            doc["files"][0]["bytes"] = part.stat().st_size
            doc["bytes"] = part.stat().st_size
        else:  # pragma: no cover
            raise AssertionError(mutation)
        day1_off_manifest.write_text(json.dumps(doc), encoding="utf-8")

    day1_store_manifest_before = store.manifest_path(DAY1).read_bytes()
    r2 = run_post_close_session(
        store=store,
        fetcher=fetcher,
        symbols=["2330"],
        session_date=DAY2,
        official_daily_root=off_root,
        budget=budget,
        clock=_clock(f"{DAY2}T08:00:00Z"),
    )
    assert r2.status == "reconciled"
    assert r2.reconciliation_outcomes == {"2330": "pass"}
    assert r2.pending_recheck["skipped_official_error_days"] == {DAY1: "official_daily_read_error"}
    assert r2.pending_recheck["rechecked_days"] == [MON]
    assert r2.pending_recheck["outcomes_by_date"][MON] == {"2330": "pass"}
    assert len(read_reconciled_rows(store, "2330", MON)) == 271
    assert store.manifest_path(DAY1).read_bytes() == day1_store_manifest_before
    assert store.symbol_day_status("2330", DAY1) == STATUS_ACCEPTED
    assert not store.quarantine_path("2330", DAY1).exists()
    assert not record_path(store, "2330", DAY1).exists()
    assert read_reconciled_rows(store, "2330", DAY1) == []

    part.write_bytes(orig_parquet_bytes)
    day1_off_manifest.write_bytes(orig_manifest_bytes)
    calls_before = list(fetcher.calls)
    r2_replay = run_post_close_session(
        store=store,
        fetcher=fetcher,
        symbols=["2330"],
        session_date=DAY2,
        official_daily_root=off_root,
        budget=budget,
        clock=_clock(f"{DAY2}T08:00:00Z"),
    )
    assert fetcher.calls == calls_before
    assert r2_replay.pending_recheck["skipped_official_error_days"] == {}
    assert r2_replay.pending_recheck["rechecked_days"] == [DAY1]
    assert r2_replay.pending_recheck["outcomes_by_date"][DAY1] == {"2330": "pass"}
    assert len(read_reconciled_rows(store, "2330", DAY1)) == 271


def test_prior_daily_bars_present_columns_with_null_values_and_current_day_preserved(tmp_path, monkeypatch):
    """PR #9066 round-9: columns present with null values and unguarded current-day behavior remain intact."""
    pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")

    # (a) Valid v2 DAY1 with present columns holding null values: available_time=None (2330), volume=None (2454).
    store_a = _store(tmp_path / "intraday_a")
    off_a = tmp_path / "official_a"
    budget_a = KBarHourlyBudget(4500, clock=lambda: 0)
    syms = ["2330", "2454"]
    fetcher_a = _CloseFetcher({(s, d): {"close": 100.0} for s in syms for d in (DAY1, DAY2)})

    assert (
        run_post_close_session(
            store=store_a,
            fetcher=fetcher_a,
            symbols=syms,
            session_date=DAY1,
            official_daily_root=off_a,
            budget=budget_a,
            clock=_clock(f"{DAY1}T08:00:00Z"),
        ).status
        == "pending_official"
    )
    _write_raw_daily_bar_day(
        off_a,
        DAY1,
        [
            {
                "market": "TWSE",
                "symbol": "2330.TWSE",
                "trade_date": DAY1,
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.0,
                "volume": float(STD_VOLUME),
                "adjusted": False,
                "source_id": "s",
                "lineage_ref": "r1",
                "content_hash": f"{DAY1}-2330-null-avail",
                "available_time": None,
                "trading_status": "traded",
            },
            {
                "market": "TWSE",
                "symbol": "2454.TWSE",
                "trade_date": DAY1,
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.0,
                "volume": None,
                "adjusted": False,
                "source_id": "s",
                "lineage_ref": "r2",
                "content_hash": f"{DAY1}-2454-null-vol",
                "available_time": datetime.fromisoformat(f"{DAY1}T06:30:00+00:00"),
                "trading_status": "traded",
            },
        ],
        ingest_run_id=f"run-{DAY1}",
    )
    _write_official_rows(
        off_a, DAY2, [_std_official(f"{s}.TWSE", DAY2, market="TWSE") for s in syms], mode="daily_bars"
    )

    r_a = run_post_close_session(
        store=store_a,
        fetcher=fetcher_a,
        symbols=syms,
        session_date=DAY2,
        official_daily_root=off_a,
        budget=budget_a,
        clock=_clock(f"{DAY2}T08:00:00Z"),
    )
    assert r_a.status == "reconciled"
    assert r_a.pending_recheck["skipped_official_error_days"] == {}
    assert r_a.pending_recheck["rechecked_days"] == [DAY1]
    assert r_a.pending_recheck["outcomes_by_date"][DAY1] == {"2330": "pass", "2454": "no_official_row"}
    rec_2330 = read_record(store_a, "2330", DAY1)
    assert rec_2330 is not None
    assert rec_2330["official_available_at"] == f"{DAY1}T06:30:00Z"
    assert len(read_reconciled_rows(store_a, "2330", DAY1)) == 271
    assert store_a.symbol_day_status("2454", DAY1) == STATUS_QUARANTINED
    assert read_reconciled_rows(store_a, "2454", DAY1) == []

    # (b) Current-day (DAY2) Parquet with available_time renamed keeps exact unguarded behavior for lookback 0 and 5.
    outcomes = {}
    for lookback in (0, 5):
        store_b = _store(tmp_path / f"intraday_b_{lookback}")
        off_b = tmp_path / f"official_b_{lookback}"
        budget_b = KBarHourlyBudget(4500, clock=lambda: 0)
        fetcher_b = _CloseFetcher({("2330", d): {"close": 100.0} for d in (DAY1, DAY2)})
        assert (
            run_post_close_session(
                store=store_b,
                fetcher=fetcher_b,
                symbols=["2330"],
                session_date=DAY1,
                official_daily_root=off_b,
                budget=budget_b,
                clock=_clock(f"{DAY1}T08:00:00Z"),
            ).status
            == "pending_official"
        )
        _write_official_rows(off_b, DAY1, [_std_official("2330.TWSE", DAY1, market="TWSE")], mode="daily_bars")
        _write_official_rows(
            off_b,
            DAY2,
            [_std_official("2330.TWSE", DAY2, market="TWSE", avail=f"{DAY2}T12:00:00Z")],
            mode="daily_bars",
        )
        day2_manifest = off_b / "daily_bars" / "_manifest" / f"date={DAY2}.json"
        doc2 = json.loads(day2_manifest.read_text(encoding="utf-8"))
        part2 = off_b / "daily_bars" / doc2["files"][0]["path"]
        _rename_parquet_column(pq, part2, "available_time", "available_date")
        doc2["files"][0]["bytes"] = part2.stat().st_size
        doc2["bytes"] = part2.stat().st_size
        day2_manifest.write_text(json.dumps(doc2), encoding="utf-8")

        r_b = run_post_close_session(
            store=store_b,
            fetcher=fetcher_b,
            symbols=["2330"],
            session_date=DAY2,
            official_daily_root=off_b,
            budget=budget_b,
            clock=_clock(f"{DAY2}T08:00:00Z"),
            pending_recheck_trading_days=lookback,
        )
        rec_b = read_record(store_b, "2330", DAY2)
        assert rec_b is not None
        outcomes[lookback] = (r_b.status, r_b.reconciliation_outcomes, rec_b["official_available_at"])
    assert outcomes[0] == ("reconciled", {"2330": "pass"}, f"{DAY2}T06:30:00Z")
    assert outcomes[5] == outcomes[0]


def _replace_parquet_available_time_raw(pa, pq, part_path: Path, raw_values: list[int]) -> int:
    """Rewrite a daily_bars Parquet partition with raw integer timestamp values for ``available_time``."""
    table = pq.ParquetFile(part_path).read()
    idx = table.schema.get_field_index("available_time")
    assert idx >= 0, "available_time column missing from daily_bars partition"
    orig_type = table.schema.field(idx).type
    updated = table.set_column(idx, "available_time", pa.array(raw_values, type=orig_type))
    pq.write_table(updated, part_path, compression="zstd", row_group_size=1000)
    return part_path.stat().st_size


@pytest.mark.parametrize("raw_ts", [253402300800000000, -62135596800000001])
def test_scheduled_owner_path_isolates_prior_daily_bars_timestamp_overflow_and_replays(
    tmp_path, monkeypatch, raw_ts
):
    """PR #9066 round-10: scheduled owner path isolates prior-day available_time decode OverflowError."""
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    from services.source_ingestion import intraday_backfill as ib
    from services.source_ingestion.connectors.finmind_taiwan import FinMindLiveFetcher

    rt, client, intraday_root, market_root, _budget = _setup_scheduled_intraday_app(tmp_path, monkeypatch)
    store = IntradayStore(intraday_root)
    now_state = {"dt": datetime(2026, 11, 9, 8, 0, tzinfo=timezone.utc)}
    monkeypatch.setattr(ib, "_utc_now", lambda: now_state["dt"])

    prices = {("2330", d): {"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0} for d in (MON, DAY1, DAY2)}
    live_fetcher = _CloseFetcher(prices=prices)
    calls: list[tuple[str, str]] = []

    def fake_fetch(self, symbol: str, day: str):
        calls.append((symbol, day))
        return live_fetcher.fetch_kbar(symbol, day)

    monkeypatch.setattr(FinMindLiveFetcher, "fetch_kbar", fake_fetch)
    members = [{"symbol": "2330", "tier": "core_universe"}]

    for day, dt in (
        (MON, datetime(2026, 11, 9, 8, 0, tzinfo=timezone.utc)),
        (DAY1, datetime(2026, 11, 10, 8, 0, tzinfo=timezone.utc)),
    ):
        now_state["dt"] = dt
        client.post(
            "/api/source-ingest/active-universe/schedule",
            json={"run_date": day, "members": members, "enqueue": True},
        )
        run = client.post("/api/source-ingest/run-scheduled", json={})
        assert run.status_code == 200 and run.json()["failed"] == []
    assert rt.store.get_watermark("tw-finmind-kbar-1m").value is None

    for d in (MON, DAY1, DAY2):
        _write_official_rows(
            market_root, d, [_std_official("2330.TWSE", d, market="TWSE")], mode="daily_bars"
        )
    day1_manifest_path = market_root / "daily_bars" / "_manifest" / f"date={DAY1}.json"
    orig_day1_manifest = day1_manifest_path.read_bytes()
    doc1 = json.loads(orig_day1_manifest.decode("utf-8"))
    part1 = market_root / "daily_bars" / doc1["files"][0]["path"]
    orig_part1_bytes = part1.read_bytes()
    new_size = _replace_parquet_available_time_raw(pa, pq, part1, [raw_ts])
    if new_size != doc1["files"][0]["bytes"]:
        doc1["files"][0]["bytes"] = new_size
        doc1["bytes"] = new_size
        day1_manifest_path.write_text(json.dumps(doc1), encoding="utf-8")
    day1_intraday_manifest_before = store.manifest_path(DAY1).read_bytes()

    now_state["dt"] = datetime(2026, 11, 11, 8, 0, tzinfo=timezone.utc)
    client.post(
        "/api/source-ingest/active-universe/schedule",
        json={"run_date": DAY2, "members": members, "enqueue": True},
    )
    run3 = client.post("/api/source-ingest/run-scheduled", json={})
    assert run3.status_code == 200 and run3.json()["failed"] == []
    assert rt.store.get_watermark("tw-finmind-kbar-1m").value == DAY2
    outcome3 = rt.connector_store.get_fetch_state("tw-finmind-kbar-1m")["intraday_outcome"]
    assert outcome3["status"] == "reconciled"
    assert outcome3["pending_recheck"]["rechecked_days"] == [MON]
    assert outcome3["pending_recheck"]["skipped_official_error_days"] == {
        DAY1: "official_daily_read_error"
    }
    assert len(read_reconciled_rows(store, "2330", MON)) == 271
    assert len(read_reconciled_rows(store, "2330", DAY2)) == 271
    assert not record_path(store, "2330", DAY1).exists()
    assert not store.quarantine_path("2330", DAY1).exists()
    assert store.symbol_day_status("2330", DAY1) == STATUS_ACCEPTED
    assert store.manifest_path(DAY1).read_bytes() == day1_intraday_manifest_before

    # Restore DAY1 official parquet & manifest, replay DAY2: 0 extra provider requests, all 3 days at 271 rows.
    part1.write_bytes(orig_part1_bytes)
    day1_manifest_path.write_bytes(orig_day1_manifest)
    calls_before = list(calls)
    now_state["dt"] = datetime(2026, 11, 11, 9, 0, tzinfo=timezone.utc)
    client.post(
        "/api/source-ingest/active-universe/schedule",
        json={"run_date": DAY2, "members": members, "enqueue": True},
    )
    run4 = client.post("/api/source-ingest/run-scheduled", json={})
    assert run4.status_code == 200 and run4.json()["failed"] == []
    assert calls == calls_before
    assert rt.store.get_watermark("tw-finmind-kbar-1m").value == DAY2
    outcome4 = rt.connector_store.get_fetch_state("tw-finmind-kbar-1m")["intraday_outcome"]
    assert outcome4["pending_recheck"]["skipped_official_error_days"] == {}
    assert outcome4["pending_recheck"]["rechecked_days"] == [DAY1]
    assert len(read_reconciled_rows(store, "2330", MON)) == 271
    assert len(read_reconciled_rows(store, "2330", DAY1)) == 271
    assert len(read_reconciled_rows(store, "2330", DAY2)) == 271


@pytest.mark.parametrize("raw_ts", [253402300800000000, -62135596800000001])
def test_direct_entry_prior_daily_bars_timestamp_overflow_isolated_and_replays(
    tmp_path, monkeypatch, raw_ts
):
    """PR #9066 round-10: direct run_post_close_session isolates prior-day available_time decode OverflowError."""
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")

    store = _store(tmp_path / "intraday")
    off_root = tmp_path / "official"
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    fetcher = _CloseFetcher({("2330", d): {"close": 100.0} for d in (MON, DAY1, DAY2)})

    for day in (MON, DAY1):
        res = run_post_close_session(
            store=store,
            fetcher=fetcher,
            symbols=["2330"],
            session_date=day,
            official_daily_root=off_root,
            budget=budget,
            clock=_clock(f"{day}T08:00:00Z"),
        )
        assert res.status == "pending_official"

    for d in (MON, DAY1, DAY2):
        _write_official_rows(off_root, d, [_std_official("2330.TWSE", d, market="TWSE")], mode="daily_bars")
    day1_manifest_path = off_root / "daily_bars" / "_manifest" / f"date={DAY1}.json"
    orig_day1_manifest = day1_manifest_path.read_bytes()
    doc1 = json.loads(orig_day1_manifest.decode("utf-8"))
    part1 = off_root / "daily_bars" / doc1["files"][0]["path"]
    orig_part1_bytes = part1.read_bytes()
    new_size = _replace_parquet_available_time_raw(pa, pq, part1, [raw_ts])
    if new_size != doc1["files"][0]["bytes"]:
        doc1["files"][0]["bytes"] = new_size
        doc1["bytes"] = new_size
        day1_manifest_path.write_text(json.dumps(doc1), encoding="utf-8")
    day1_intraday_manifest_before = store.manifest_path(DAY1).read_bytes()

    r2 = run_post_close_session(
        store=store,
        fetcher=fetcher,
        symbols=["2330"],
        session_date=DAY2,
        official_daily_root=off_root,
        budget=budget,
        clock=_clock(f"{DAY2}T08:00:00Z"),
    )
    assert r2.status == "reconciled"
    assert r2.reconciliation_outcomes == {"2330": "pass"}
    assert r2.pending_recheck["rechecked_days"] == [MON]
    assert r2.pending_recheck["outcomes_by_date"] == {MON: {"2330": "pass"}}
    assert r2.pending_recheck["skipped_official_error_days"] == {
        DAY1: "official_daily_read_error"
    }
    assert len(read_reconciled_rows(store, "2330", MON)) == 271
    assert len(read_reconciled_rows(store, "2330", DAY2)) == 271
    assert not record_path(store, "2330", DAY1).exists()
    assert not store.quarantine_path("2330", DAY1).exists()
    assert store.symbol_day_status("2330", DAY1) == STATUS_ACCEPTED
    assert store.manifest_path(DAY1).read_bytes() == day1_intraday_manifest_before

    # Restore DAY1 official parquet & manifest, replay DAY2: 0 extra provider calls, DAY1 passes.
    part1.write_bytes(orig_part1_bytes)
    day1_manifest_path.write_bytes(orig_day1_manifest)
    calls_before = list(fetcher.calls)
    r2_replay = run_post_close_session(
        store=store,
        fetcher=fetcher,
        symbols=["2330"],
        session_date=DAY2,
        official_daily_root=off_root,
        budget=budget,
        clock=_clock(f"{DAY2}T09:00:00Z"),
    )
    assert fetcher.calls == calls_before
    assert r2_replay.pending_recheck["skipped_official_error_days"] == {}
    assert r2_replay.pending_recheck["rechecked_days"] == [DAY1]
    assert r2_replay.pending_recheck["outcomes_by_date"] == {DAY1: {"2330": "pass"}}
    assert len(read_reconciled_rows(store, "2330", DAY1)) == 271


@pytest.mark.parametrize("raw_ts", [253402300800000000, -62135596800000001])
@pytest.mark.parametrize("lookback", [0, 5])
def test_current_day_daily_bars_timestamp_overflow_preserves_overflow_error(
    tmp_path, monkeypatch, raw_ts, lookback
):
    """PR #9066 round-10: current-day available_time decode OverflowError is never swallowed."""
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")

    store = _store(tmp_path / "intraday")
    off_root = tmp_path / "official"
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    fetcher = _CloseFetcher({("2330", d): {"close": 100.0} for d in (DAY1, DAY2)})

    assert (
        run_post_close_session(
            store=store,
            fetcher=fetcher,
            symbols=["2330"],
            session_date=DAY1,
            official_daily_root=off_root,
            budget=budget,
            clock=_clock(f"{DAY1}T08:00:00Z"),
        ).status
        == "pending_official"
    )
    _write_official_rows(off_root, DAY1, [_std_official("2330.TWSE", DAY1, market="TWSE")], mode="daily_bars")
    _write_official_rows(off_root, DAY2, [_std_official("2330.TWSE", DAY2, market="TWSE")], mode="daily_bars")
    day2_manifest_path = off_root / "daily_bars" / "_manifest" / f"date={DAY2}.json"
    doc2 = json.loads(day2_manifest_path.read_text(encoding="utf-8"))
    part2 = off_root / "daily_bars" / doc2["files"][0]["path"]
    new_size = _replace_parquet_available_time_raw(pa, pq, part2, [raw_ts])
    if new_size != doc2["files"][0]["bytes"]:
        doc2["files"][0]["bytes"] = new_size
        doc2["bytes"] = new_size
        day2_manifest_path.write_text(json.dumps(doc2), encoding="utf-8")

    with pytest.raises(OverflowError):
        run_post_close_session(
            store=store,
            fetcher=fetcher,
            symbols=["2330"],
            session_date=DAY2,
            official_daily_root=off_root,
            budget=budget,
            clock=_clock(f"{DAY2}T08:00:00Z"),
            pending_recheck_trading_days=lookback,
        )
    assert not record_path(store, "2330", DAY1).exists()
    assert not store.quarantine_path("2330", DAY1).exists()
    assert not record_path(store, "2330", DAY2).exists()
    assert not store.quarantine_path("2330", DAY2).exists()
