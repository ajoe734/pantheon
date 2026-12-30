"""Tests for closing_report_provisional volume basis & one-time re-judgement
(INTRADAY-VOLUME-CLOSING-REPORT-BASIS-20261222, operator decision 2026-12-22).
"""

from __future__ import annotations

import hashlib
import importlib
import json
import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from services.source_ingestion.connectors.base import SourceEvidenceError
from services.source_ingestion.connectors.collector_bundle import CollectorBundleAdapter, LocalDirectoryBundleTransport
from services.source_ingestion.connectors.finmind_taiwan import KBarHourlyBudget
from services.source_ingestion.daily_bars_store import DailyBarsStore
from services.source_ingestion.intraday_backfill import run_post_close_session
from services.source_ingestion.intraday_reconcile import (
    BASIS_CLOSING_REPORT,
    BASIS_OFFICIAL_TOTAL,
    KIND_REJUDGEMENT_FAILED,
    OPERATOR_BASIS_DECISION_DATE,
    QUARANTINE_RESOLUTION_SCHEMA,
    REJUDGE_FAIL_RESOLUTION,
    REJUDGE_RESOLUTION,
    ClosingReportRow,
    OfficialDaily,
    is_rejudgement_eligible,
    load_config,
    read_reconciled_rows,
    read_record,
    readmit_after_refetch,
    reconcile_day,
    reconcile_symbol_day,
    record_path,
    record_waiver,
    rejudge_quarantined_days,
    rejudge_quarantined_symbol_day,
)
from services.source_ingestion.market_data_storage import MarketDataStorageWriter
from services.source_ingestion.intraday_snapshot_projection import project_reconciled_minute_snapshots
from services.source_ingestion.intraday_store import IntradayStore, STATUS_ACCEPTED, STATUS_QUARANTINED
from services.source_ingestion.requirement_state import LatestMarketSnapshotStore, MINUTE_SNAPSHOT_DATASET

CFG = load_config()
TWSE_URL = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date=20261221&type=ALLBUT0999"
TPEX_URL = "https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes?date=2026/12/21"
TWSE_BUNDLE_SHA = "a" * 64
TPEX_BUNDLE_SHA = "b" * 64

DEC15 = "2026-12-15"
DEC16 = "2026-12-16"
DEC17 = "2026-12-17"
DEC18 = "2026-12-18"
DEC21 = "2026-12-21"
DEC22 = "2026-12-22"


def _store(root: Path, clock_dt: datetime) -> IntradayStore:
    return IntradayStore(root, usage_fn=lambda _: SimpleNamespace(free=100 * 1024**3), clock=lambda: clock_dt)


def _bars_total_shares(
    symbol: str,
    day: str,
    total_shares: int,
    *,
    o: float = 100.0,
    h: float = 105.0,
    l: float = 99.0,
    c: float = 104.0,
    fetched: str | None = None,
) -> list[dict[str, Any]]:
    """Build 271 1-minute bars (volumes in lots) summing exactly to ``total_shares`` (multiple of 1000)."""
    assert total_shares % 1000 == 0
    total_lots = total_shares // 1000
    base_lot, rem = divmod(total_lots, 271)
    fetched_ts = fetched or f"{day}T08:00:00Z"
    rows: list[dict[str, Any]] = []
    for i in range(271):
        hh, mm = divmod(9 * 60 + i, 60)
        start = f"{day}T{hh:02d}:{mm:02d}:00+08:00"
        end = (datetime.fromisoformat(start) + timedelta(minutes=1)).isoformat()
        rows.append({
            "symbol": symbol,
            "session_date": day,
            "bar_start": start,
            "bar_end": end,
            "open": o if i == 0 else (o + c) / 2,
            "high": h if i == 5 else max(o, c),
            "low": l if i == 7 else min(o, c),
            "close": c if i == 270 else (o + c) / 2,
            "volume": base_lot + (1 if i < rem else 0),
            "fetched_at": fetched_ts,
        })
    return rows


def _official_line(
    symbol: str,
    day: str,
    *,
    o: float = 100.0,
    h: float = 105.0,
    l: float = 99.0,
    c: float = 104.0,
    volume: int,
    exchange: str = "TWSE",
    available_time: str | None = None,
) -> dict[str, Any]:
    body = {
        "symbol": symbol,
        "symbol_canonical": f"{symbol}.{exchange}",
        "market": exchange,
        "exchange": exchange,
        "trade_date": day,
        "date": day,
        "open": o,
        "high": h,
        "low": l,
        "close": c,
        "volume": volume,
        "available_time": available_time or f"{day}T06:30:00Z",
    }
    return {
        "source_id": f"tw-official:{exchange}:{symbol}:{day}",
        "metadata": {"body": json.dumps(body), "available_time": body["available_time"]},
    }


def _closing_report_line(
    symbol: str,
    day: str,
    *,
    o: float = 100.0,
    h: float = 105.0,
    l: float = 99.0,
    c: float = 104.0,
    volume_shares: int | None = None,
    volume_lots: int | None = None,
    exchange: str = "TWSE",
    available_time: str | None = None,
    collector_capture_time: str | None = None,
    bundle_sha: str | None = None,
    bundle_run_id: str | None = None,
    omit_bundle_run_id: bool = False,
    endpoint: str | None = None,
    collector_source_id: str | None = None,
    market: str = "TW",
    extra_norm: dict[str, Any] | None = None,
    raw_text_body: str | None = None,
    omit_capture_time: bool = False,
) -> dict[str, Any]:
    is_twse = exchange.upper() == "TWSE"
    sid = collector_source_id or ("collector-tw-twse-price-history" if is_twse else "collector-tw-tpex-price-history")
    ep = endpoint or (
        f"https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date={day.replace('-', '')}&type=ALLBUT0999"
        if is_twse
        else f"https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes?date={day.replace('-', '/')}"
    )
    norm_row: dict[str, Any] = {
        "symbol": symbol,
        "symbol_canonical": f"{symbol}.{exchange}",
        "market": market,
        "exchange": exchange,
        "trade_date": day,
        "open": o,
        "high": h,
        "low": l,
        "close": c,
    }
    if volume_shares is not None:
        norm_row["volume_shares"] = volume_shares
    if volume_lots is not None:
        norm_row["volume_lots"] = volume_lots
    if extra_norm:
        norm_row.update(extra_norm)
    avail = available_time if available_time is not None else f"{day}T06:30:00Z"
    cc_meta: dict[str, Any] = {
        "provisional": True,
        "official": False,
        "collector_source_id": sid,
        "exchange_endpoint": ep,
        "bundle_sha256": bundle_sha or (TWSE_BUNDLE_SHA if is_twse else TPEX_BUNDLE_SHA),
        "trade_date": day,
    }
    if not omit_bundle_run_id:
        cc_meta["bundle_run_id"] = bundle_run_id if bundle_run_id is not None else f"close-{day}-1440"
    meta: dict[str, Any] = {
        "normalized_row": norm_row,
        "available_time": avail,
        "collector_close": cc_meta,
    }
    if not omit_capture_time:
        meta["collector_capture_time"] = (
            collector_capture_time if collector_capture_time is not None else f"{day}T06:49:00Z"
        )
    if raw_text_body is not None:
        meta["body"] = raw_text_body
    return {
        "source_id": f"collector:{sid}:{symbol}:{day}",
        "metadata": meta,
    }


def _evening_collector_close_line(
    symbol: str,
    day: str,
    *,
    volume_shares: int,
    exchange: str = "TWSE",
    collector_capture_time: str | None = None,
    bundle_sha: str | None = None,
    bundle_run_id: str | None = None,
) -> dict[str, Any]:
    """Same-Taipei-day evening collector row (``run-<day>T121700Z``) carrying full-day official total."""
    return _closing_report_line(
        symbol,
        day,
        volume_shares=volume_shares,
        exchange=exchange,
        collector_capture_time=collector_capture_time or f"{day}T12:17:00Z",
        bundle_sha=bundle_sha or ("e" * 64),
        bundle_run_id=bundle_run_id or f"run-{day}T121700Z",
        raw_text_body=f"EVENING RAW {symbol} {day}",
    )


def _write_jsonl(root: Path, day: str, lines: list[dict[str, Any]], name: str = "daily.jsonl") -> Path:
    part = root / "normalized" / "tw_price_daily" / f"date={day}"
    part.mkdir(parents=True, exist_ok=True)
    path = part / name
    with path.open("a", encoding="utf-8") as handle:
        for obj in lines:
            handle.write(json.dumps(obj, sort_keys=True) + "\n")
    return path


def _write_daily_bars_rows(root: Path, day: str, rows: list[dict[str, Any]]) -> None:
    bars = []
    for idx, r in enumerate(rows):
        sym = r["symbol"]
        ex = r.get("exchange", "TWSE")
        bars.append({
            "symbol": f"{sym}.{ex}",
            "market": "TW",
            "trade_date": day,
            "open": float(r.get("open", 100.0)),
            "high": float(r.get("high", 105.0)),
            "low": float(r.get("low", 99.0)),
            "close": float(r.get("close", 104.0)),
            "volume": float(r["volume"]),
            "adjusted": False,
            "source_id": f"tw-official:{ex}:{sym}:{day}",
            "lineage_ref": f"run-{day}-{idx}",
            "content_hash": hashlib.sha256(f"{day}|{sym}|{r['volume']}".encode()).hexdigest(),
            "available_time": datetime.fromisoformat(f"{day}T06:30:00+00:00"),
        })
    DailyBarsStore(root).write_day(day, bars, ingest_run_id=f"run-{day}")


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_config_keeps_tolerances_unchanged_and_enables_closing_report_basis():
    assert CFG.volume_basis == BASIS_CLOSING_REPORT
    assert CFG.volume_basis_effective_from == DEC15
    assert CFG.closing_report_lookback_trading_days == 5
    assert CFG.price_tolerance_pct == Decimal("0.001")
    assert CFG.price_tolerance_ticks == 1
    assert CFG.volume_tolerance_pct == Decimal("0.02")
    assert CFG.min_coverage == Decimal("0.95")
    assert CFG.max_gap_minutes == 10
    assert CFG.tolerances() == {
        "price_pct": "0.001",
        "price_ticks": 1,
        "volume_pct": "0.02",
        "min_coverage": "0.95",
        "max_gap_minutes": 10,
        "volume_unit_factor": "1000",
        "volume_unit_status": "inferred_unverified_not_acceptance",
    }
    assert not CFG.uses_closing_report_basis("2026-12-14")
    assert CFG.uses_closing_report_basis(DEC15)
    assert CFG.uses_closing_report_basis(DEC21)


@pytest.mark.parametrize("reader", ["run_files", "daily_bars"])
def test_real_2026_12_15_and_2026_12_21_shapes_pass_with_both_volumes_recorded(tmp_path, reader):
    if reader == "daily_bars":
        pytest.importorskip("pyarrow")
    now = datetime(2026, 12, 22, 17, 0, tzinfo=timezone.utc)
    store = _store(tmp_path / "store", now)
    off_root = tmp_path / "off"

    # Real 2026-12-15 hosted numbers (closing report lots matched minute sums exactly; official higher).
    dec15_specs = [
        ("2330", 32_245_000, 35_400_000),
        ("2317", 25_411_000, 26_100_000),
        ("0050", 187_225_000, 195_000_000),
    ]
    # Real 2026-12-21 hosted numbers (minute short of official by 2.2% to 10.7%, prices equal).
    dec21_specs = [
        ("2330", 25_754_000, 28_841_692),   # -10.7%
        ("0050", 131_314_000, 137_785_525), # -4.7%
        ("2317", 32_640_000, 33_359_668),   # -2.2%
    ]
    # Real 2026-12-18 hosted numbers (2330 -10.1%, 0050 -3.7%).
    dec18_specs = [
        ("2330", 48_878_000, 54_350_348),
        ("0050", 148_241_000, 153_891_949),
    ]

    for day, specs in ((DEC15, dec15_specs), (DEC18, dec18_specs), (DEC21, dec21_specs)):
        cr_lines = []
        off_lines = []
        db_rows = []
        for sym, min_vol, off_vol in specs:
            store.put_symbol_day(sym, day, _bars_total_shares(sym, day, min_vol))
            cr_lines.append(_closing_report_line(
                sym, day,
                volume_shares=min_vol,
                collector_capture_time=f"{day}T06:40:00Z",
                bundle_run_id=f"close-{day}-1440",
                raw_text_body=f"RAW {sym} {day}",
            ))
            # Hosted also has a same-day evening collector row carrying the full-day official total.
            cr_lines.append(_evening_collector_close_line(sym, day, volume_shares=off_vol))
            off_lines.append(_official_line(sym, day, volume=off_vol))
            db_rows.append({"symbol": sym, "exchange": "TWSE", "volume": off_vol})
        if reader == "daily_bars":
            _write_daily_bars_rows(off_root, day, db_rows)
            _write_jsonl(off_root, day, cr_lines, name="collector_close.jsonl")
        else:
            _write_jsonl(off_root, day, [*off_lines, *cr_lines])

        official = OfficialDaily.from_snapshot(
            off_root, reader=reader, session_date=day, symbols=[s for s, _, _ in specs]
        )
        results = reconcile_day(store, official, day, CFG, clock=lambda: now)
        assert {r.symbol: r.outcome for r in results} == {s: "pass" for s, _, _ in specs}
        for sym, min_vol, off_vol in specs:
            rec = read_record(store, sym, day)
            assert rec is not None
            assert rec["official"]["volume"] == str(off_vol)
            vb = rec["source_refs"]["volume_basis"]
            assert vb["basis"] == BASIS_CLOSING_REPORT
            assert vb["status"] == "ok"
            assert vb["official_total_volume"] == str(off_vol)
            assert vb["closing_report_volume"] == str(min_vol)
            assert vb["comparable_volume"] == str(min_vol)
            assert vb["closing_report_provisional"] is True
            assert vb["closing_report_official"] is False
            assert vb["closing_report_market"] == "TWSE"
            assert vb["closing_report_captured_at"] == f"{day}T06:40:00Z"
            assert vb["closing_report_available_at"] == f"{day}T06:40:00Z"
            assert vb["closing_report_ref"]["collector_source_id"] == "collector-tw-twse-price-history"
            assert vb["closing_report_ref"]["bundle_run_id"] == f"close-{day}-1440"
            assert len(read_reconciled_rows(store, sym, day)) == 271


def test_closing_report_volume_disagreement_quarantines_and_keeps_official_separate(tmp_path):
    now = datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc)
    store = _store(tmp_path / "store", now)
    off_root = tmp_path / "off"
    min_vol = 25_754_000
    off_vol = 28_841_692
    bad_cr_vol = 24_000_000  # ~7.3% away from minute bars (> 2% tolerance)
    store.put_symbol_day("2330", DEC21, _bars_total_shares("2330", DEC21, min_vol))
    _write_jsonl(off_root, DEC21, [
        _official_line("2330", DEC21, volume=off_vol),
        _closing_report_line("2330", DEC21, volume_shares=bad_cr_vol),
    ])
    official = OfficialDaily.from_snapshot(off_root, session_date=DEC21, symbols=["2330"])
    res = reconcile_symbol_day(store, official, "2330", DEC21, CFG, clock=lambda: now)
    assert res.outcome == "fail"
    assert res.reason == "volume_outside_tolerance"
    assert store.symbol_day_status("2330", DEC21) == STATUS_QUARANTINED
    assert read_reconciled_rows(store, "2330", DEC21) == []
    qrec = json.loads(store.quarantine_path("2330", DEC21).read_text())
    v = qrec["detail"]["violations"][0]
    assert v["field"] == "volume"
    assert v["basis"] == BASIS_CLOSING_REPORT
    assert v["official"] == str(off_vol)
    assert v["closing_report"] == str(bad_cr_vol)
    assert v["observed"] == str(min_vol)
    assert v["official_total_volume"] == str(off_vol)


def test_matching_closing_report_cannot_override_official_price_mismatch(tmp_path):
    now = datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc)
    store = _store(tmp_path / "store", now)
    off_root = tmp_path / "off"
    min_vol = 32_245_000
    store.put_symbol_day("2330", DEC15, _bars_total_shares("2330", DEC15, min_vol, c=104.0))
    _write_jsonl(off_root, DEC15, [
        _official_line("2330", DEC15, c=110.0, volume=35_400_000),
        _closing_report_line("2330", DEC15, c=104.0, volume_shares=min_vol),
    ])
    official = OfficialDaily.from_snapshot(off_root, session_date=DEC15, symbols=["2330"])
    res = reconcile_symbol_day(store, official, "2330", DEC15, CFG, clock=lambda: now)
    assert res.outcome == "fail"
    assert res.reason == "price_outside_tolerance"
    assert store.symbol_day_status("2330", DEC15) == STATUS_QUARANTINED


def test_provisional_closing_report_alone_is_never_admitted_as_official(tmp_path):
    now = datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc)
    store = _store(tmp_path / "store", now)
    off_root = tmp_path / "off"
    store.put_symbol_day("2330", DEC15, _bars_total_shares("2330", DEC15, 32_245_000))
    _write_jsonl(off_root, DEC15, [_closing_report_line("2330", DEC15, volume_shares=32_245_000)])
    official = OfficialDaily.from_snapshot(off_root, session_date=DEC15, symbols=["2330"])
    assert official.rows_for("2330", DEC15) == []
    assert DEC15 not in official.dates_present
    res = reconcile_symbol_day(store, official, "2330", DEC15, CFG, clock=lambda: now)
    assert res.outcome == "pending_official"
    assert res.reason == "official_partition_not_available"


def test_missing_closing_report_pending_in_lookback_then_quarantines_never_fallback(tmp_path):
    day = DEC15  # Tuesday
    off_root = tmp_path / "off"
    vol = 32_245_000
    # Official total equals minute sum EXACTLY, yet closing report is absent -> must NOT pass!
    _write_jsonl(off_root, day, [_official_line("2330", day, volume=vol)])
    official = OfficialDaily.from_snapshot(off_root, session_date=day, symbols=["2330"])

    # Trading days after 2026-12-15 (Tue): 16 (Wed)=1, 17 (Thu)=2, 18 (Fri)=3, 21 (Mon)=4, 22 (Tue)=5.
    within_store = _store(tmp_path / "within", datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc))
    within_store.put_symbol_day("2330", day, _bars_total_shares("2330", day, vol))
    for check_ts in (
        datetime(2026, 12, 15, 9, 0, tzinfo=timezone.utc),
        datetime(2026, 12, 18, 9, 0, tzinfo=timezone.utc),
        datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc),
    ):
        res = reconcile_symbol_day(within_store, official, "2330", day, CFG, clock=lambda t=check_ts: t)
        assert res.outcome == "pending_official"
        assert res.reason == "closing_report_missing_within_lookback"
        assert within_store.symbol_day_status("2330", day) == STATUS_ACCEPTED
        assert read_reconciled_rows(within_store, "2330", day) == []

    # Elapsed == 5 trading days -> quarantine with named reason closing_report_missing.
    expired_now = datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc)
    expired = reconcile_symbol_day(within_store, official, "2330", day, CFG, clock=lambda: expired_now)
    assert expired.outcome == "fail"
    assert expired.reason == "closing_report_missing"
    assert within_store.symbol_day_status("2330", day) == STATUS_QUARANTINED
    qrec = json.loads(within_store.quarantine_path("2330", day).read_text())
    assert qrec["detail"]["reason"] == "closing_report_missing"
    assert qrec["detail"]["source_refs"]["volume_basis"]["basis"] == BASIS_CLOSING_REPORT


def test_future_closing_report_availability_stays_pending_until_available(tmp_path):
    store = _store(tmp_path / "store", datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc))
    off_root = tmp_path / "off"
    min_vol = 25_754_000
    store.put_symbol_day("2330", DEC21, _bars_total_shares("2330", DEC21, min_vol))
    _write_jsonl(off_root, DEC21, [
        _official_line("2330", DEC21, volume=28_841_692),
        _closing_report_line("2330", DEC21, volume_shares=min_vol, collector_capture_time=f"{DEC21}T10:00:00Z"),
    ])
    official = OfficialDaily.from_snapshot(off_root, session_date=DEC21, symbols=["2330"])
    early = reconcile_symbol_day(store, official, "2330", DEC21, CFG,
                                 clock=lambda: datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc))
    assert early.outcome == "pending_official"
    assert early.reason == "closing_report_not_yet_available"
    late = reconcile_symbol_day(store, official, "2330", DEC21, CFG,
                                clock=lambda: datetime(2026, 12, 21, 10, 5, tzinfo=timezone.utc))
    assert late.outcome == "pass"
    assert late.reconciled_at == "2026-12-21T10:05:00Z"


def test_closing_report_market_mismatch_and_conflict_refused(tmp_path):
    now = datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc)
    store1 = _store(tmp_path / "s1", now)
    off1 = tmp_path / "off1"
    store1.put_symbol_day("2330", DEC21, _bars_total_shares("2330", DEC21, 25_754_000))
    _write_jsonl(off1, DEC21, [
        _official_line("2330", DEC21, exchange="TWSE", volume=28_841_692),
        _closing_report_line("2330", DEC21, exchange="TPEX", volume_shares=25_754_000),
    ])
    res1 = reconcile_symbol_day(
        store1, OfficialDaily.from_snapshot(off1, session_date=DEC21, symbols=["2330"]), "2330", DEC21, CFG, clock=lambda: now
    )
    assert res1.outcome == "fail" and res1.reason == "closing_report_market_mismatch"

    store2 = _store(tmp_path / "s2", now)
    off2 = tmp_path / "off2"
    store2.put_symbol_day("2330", DEC21, _bars_total_shares("2330", DEC21, 25_754_000))
    _write_jsonl(off2, DEC21, [
        _official_line("2330", DEC21, exchange="TWSE", volume=28_841_692),
        _closing_report_line("2330", DEC21, exchange="TWSE", volume_shares=25_754_000, bundle_run_id="close-2026-12-21-1440"),
        _closing_report_line("2330", DEC21, exchange="TWSE", volume_shares=25_999_000, bundle_sha="c" * 64, bundle_run_id="close-2026-12-21-1500"),
    ])
    res2 = reconcile_symbol_day(
        store2, OfficialDaily.from_snapshot(off2, session_date=DEC21, symbols=["2330"]), "2330", DEC21, CFG, clock=lambda: now
    )
    assert res2.outcome == "fail" and res2.reason == "closing_report_conflict"


def test_closing_report_bounded_read_does_not_open_unrelated_dates(tmp_path, monkeypatch):
    pytest.importorskip("pyarrow")
    off_root = tmp_path / "off"
    _write_daily_bars_rows(off_root, DEC21, [{"symbol": "2330", "exchange": "TWSE", "volume": 28_841_692}])
    _write_jsonl(off_root, DEC21, [_closing_report_line("2330", DEC21, volume_shares=25_754_000)])
    # Populate an unrelated older partition; it must never be opened.
    unrelated = _write_jsonl(off_root, "2025-01-02", [_closing_report_line("2330", "2025-01-02", volume_shares=10_000_000)])

    opened: list[Path] = []
    real_open = Path.open

    def tracking_open(self, *args, **kwargs):
        opened.append(self)
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", tracking_open)
    official = OfficialDaily.from_snapshot(off_root, reader="daily_bars", session_date=DEC21, symbols=["2330"])
    assert len(official.closing_reports_for("2330", DEC21)) == 1
    assert unrelated not in opened


def test_one_time_rejudgement_hosted_shape_preserves_immutability_and_projects(tmp_path):
    old_cfg = load_config()
    legacy_cfg = old_cfg.__class__(**{**old_cfg.__dict__, "volume_basis": BASIS_OFFICIAL_TOTAL, "volume_basis_effective_from": None})
    q_clock = datetime(2026, 12, 22, 8, 0, tzinfo=timezone.utc)
    rejudge_clock = datetime(2026, 12, 22, 17, 0, tzinfo=timezone.utc)
    store = _store(tmp_path / "store", q_clock)
    off_root = tmp_path / "off"
    snap = LatestMarketSnapshotStore(tmp_path / "snap.jsonl")

    # Simulate hosted state across 2026-12-15, 16, 17, 18, 21, 22 for 0050, 2317, 2330.
    hosted_days = {
        DEC15: {"2330": (32_245_000, 35_400_000, "no_off"), "2317": (25_411_000, 26_100_000, "no_off"), "0050": (187_225_000, 195_000_000, "no_off")},
        DEC16: {"2330": (30_000_000, 33_000_000, "no_off"), "2317": (22_000_000, 23_500_000, "no_off"), "0050": (140_000_000, 147_000_000, "no_off")},
        DEC17: {"2330": (29_000_000, 31_800_000, "vol"),    "2317": (21_000_000, 22_500_000, "vol"),    "0050": (135_000_000, 142_000_000, "vol")},
        DEC18: {"2330": (48_878_000, 54_350_348, "vol"),    "2317": (24_000_000, 24_200_000, "pass"),   "0050": (148_241_000, 153_891_949, "vol")},
        DEC21: {"2330": (25_754_000, 28_841_692, "vol"),    "2317": (32_640_000, 33_359_668, "vol"),    "0050": (131_314_000, 137_785_525, "vol")},
        DEC22: {"2330": (27_000_000, 29_500_000, "vol"),    "2317": (26_000_000, 27_100_000, "vol"),    "0050": (128_000_000, 134_000_000, "vol")},
    }
    # Add two ineligible controls: a price failure on 2026-12-17 and a pre-2026-12-15 volume failure.
    store.put_symbol_day("2454", DEC17, _bars_total_shares("2454", DEC17, 5_000_000, c=104.0))
    store.put_symbol_day("2330", "2026-12-14", _bars_total_shares("2330", "2026-12-14", 20_000_000))
    _write_jsonl(off_root, "2026-12-14", [
        _official_line("2330", "2026-12-14", volume=22_000_000),
        _closing_report_line("2330", "2026-12-14", volume_shares=20_000_000),
    ])
    reconcile_symbol_day(
        store,
        OfficialDaily.from_snapshot(off_root, session_date="2026-12-14", symbols=["2330"]),
        "2330", "2026-12-14", legacy_cfg, clock=lambda: q_clock,
    )

    for day, sym_map in hosted_days.items():
        all_lines = []
        legacy_lines = []
        for sym, (min_vol, off_vol, state) in sym_map.items():
            store.put_symbol_day(sym, day, _bars_total_shares(sym, day, min_vol))
            all_lines.append(_official_line(sym, day, volume=off_vol))
            all_lines.append(_closing_report_line(
                sym, day, volume_shares=min_vol,
                collector_capture_time=f"{day}T06:40:00Z",
                bundle_run_id=f"close-{day}-1440",
            ))
            # Hosted also has the evening collector row carrying the full-day official total.
            all_lines.append(_evening_collector_close_line(sym, day, volume_shares=off_vol))
            if state != "no_off":
                legacy_lines.append(_official_line(sym, day, volume=off_vol))
            else:
                legacy_lines.append(_official_line("9999", day, volume=1_000_000))  # establish partition
        if day == DEC17:
            all_lines.append(_official_line("2454", day, c=120.0, volume=5_000_000))
            legacy_lines.append(_official_line("2454", day, c=120.0, volume=5_000_000))
        _write_jsonl(off_root, day, all_lines, name="full.jsonl")
        tmp_off = tmp_path / f"legacy_{day}"
        _write_jsonl(tmp_off, day, legacy_lines, name="legacy.jsonl")
        legacy_off = OfficialDaily.from_snapshot(tmp_off)
        reconcile_day(store, legacy_off, day, legacy_cfg, clock=lambda: q_clock)

    assert store.symbol_day_status("2317", DEC18) == STATUS_ACCEPTED
    assert read_reconciled_rows(store, "2317", DEC18) != []

    # Snapshot bytes of EVERY immutable file before re-judgement.
    immutable_before: dict[Path, bytes] = {}
    for sub in ("normalized/tw_price_1m", "raw/tw_price_1m", "normalized/tw_price_1m_quarantine"):
        base = store.root / sub
        if base.is_dir():
            for p in sorted(base.rglob("*")):
                if p.is_file():
                    immutable_before[p] = p.read_bytes()

    full_off = OfficialDaily.from_snapshot(off_root)
    results = rejudge_quarantined_days(
        store, full_off, CFG, clock=lambda: rejudge_clock, snapshot_store=snap
    )
    by_key = {(r.session_date, r.symbol): r for r in results}
    # All 17 quarantined (0050, 2317, 2330) symbol-days pass; 2454 price fail stays quarantined; 2026-12-14 untouched.
    assert ("2026-12-14", "2330") not in by_key
    assert by_key[(DEC17, "2454")].outcome == "already_quarantined"
    assert by_key[(DEC17, "2454")].reason == "non_volume_violation"
    passed_keys = [k for k, r in by_key.items() if r.outcome == "pass"]
    assert len(passed_keys) == 17
    for day, sym in passed_keys:
        assert read_reconciled_rows(store, sym, day) != []
        rec = read_record(store, sym, day)
        assert rec is not None
        assert rec["kind"] == "readmitted"
        assert rec["resolution"] == REJUDGE_RESOLUTION
        assert rec["source_refs"]["volume_basis"]["basis"] == BASIS_CLOSING_REPORT
        assert rec["source_refs"]["volume_basis"]["closing_report_ref"]["bundle_run_id"] == f"close-{day}-1440"
        res_entry = rec["quarantine_resolution"]
        assert res_entry["schema_version"] == QUARANTINE_RESOLUTION_SCHEMA
        assert res_entry["waived"] is False
        assert res_entry["basis_change"]["decision_date"] == OPERATOR_BASIS_DECISION_DATE
        assert res_entry["basis_change"]["to_basis"] == BASIS_CLOSING_REPORT
        assert rec["source_refs"]["quarantine_resolution"]["path"] == (
            record_path(store, sym, day).relative_to(store.root).as_posix()
        )
        assert snap.get(f"{sym}.TWSE", MINUTE_SNAPSHOT_DATASET) is not None

    # No separate .resolution.jsonl sidecar file is ever created.
    assert list(store.root.rglob("*.resolution.jsonl")) == []

    # Every original shard, raw file, manifest, and quarantine JSON is byte-for-byte unchanged!
    for path, raw_bytes in immutable_before.items():
        assert path.read_bytes() == raw_bytes, f"immutable file modified: {path}"

    # Second run is strictly one-time / idempotent.
    results2 = rejudge_quarantined_days(store, full_off, CFG, clock=lambda: rejudge_clock + timedelta(minutes=5))
    assert all(r.unchanged for r in results2 if r.outcome == "pass")
    assert list(store.root.rglob("*.resolution.jsonl")) == []


def test_rejudgement_failure_records_embedded_fail_and_never_retries(tmp_path):
    old_cfg = load_config()
    legacy_cfg = old_cfg.__class__(**{**old_cfg.__dict__, "volume_basis": BASIS_OFFICIAL_TOTAL, "volume_basis_effective_from": None})
    q_clock = datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)
    rj_clock = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
    store = _store(tmp_path / "store", q_clock)
    off_root = tmp_path / "off"
    store.put_symbol_day("2330", DEC21, _bars_total_shares("2330", DEC21, 25_754_000))
    _write_jsonl(off_root, DEC21, [_official_line("2330", DEC21, volume=28_841_692)])
    reconcile_symbol_day(
        store, OfficialDaily.from_snapshot(off_root), "2330", DEC21, legacy_cfg, clock=lambda: q_clock
    )
    assert store.symbol_day_status("2330", DEC21) == STATUS_QUARANTINED
    # Add a disagreeing closing report.
    _write_jsonl(off_root, DEC21, [_closing_report_line("2330", DEC21, volume_shares=23_000_000)], name="cr.jsonl")
    res = rejudge_quarantined_symbol_day(
        store, OfficialDaily.from_snapshot(off_root), "2330", DEC21, CFG, clock=lambda: rj_clock
    )
    assert res.outcome == "fail" and res.reason == "volume_outside_tolerance"
    assert read_reconciled_rows(store, "2330", DEC21) == []
    assert list(store.root.rglob("*.resolution.jsonl")) == []
    rec = read_record(store, "2330", DEC21)
    assert rec is not None
    assert rec["kind"] == KIND_REJUDGEMENT_FAILED
    assert rec["resolution"] == REJUDGE_FAIL_RESOLUTION
    assert rec["waived"] is False and rec["replication_eligible"] is False
    assert rec["reconciled_at"] is None and rec["bar_availability_ts"] is None
    assert rec["quarantine_resolution"]["resolution"] == REJUDGE_FAIL_RESOLUTION
    assert rec["quarantine_resolution"]["resolved_at"] is None
    # Re-calling refuses to re-judge again.
    res2 = rejudge_quarantined_symbol_day(
        store, OfficialDaily.from_snapshot(off_root), "2330", DEC21, CFG, clock=lambda: rj_clock + timedelta(hours=1)
    )
    assert res2.outcome == "already_quarantined" and res2.reason == REJUDGE_FAIL_RESOLUTION
    # A later valid refetch can still readmit the day.
    _write_jsonl(off_root, DEC21, [_closing_report_line("2330", DEC21, volume_shares=25_754_000, bundle_sha="d" * 64)], name="cr2.jsonl")
    refetch_rows = _bars_total_shares("2330", DEC21, 25_754_000, fetched="2026-12-21T12:00:00Z")
    # Remove the earlier bad capture file so only the matching same-day capture is evaluated on refetch.
    (off_root / "normalized" / "tw_price_daily" / f"date={DEC21}" / "cr.jsonl").unlink()
    rf = readmit_after_refetch(
        store, OfficialDaily.from_snapshot(off_root), "2330", DEC21, refetch_rows, CFG,
        clock=lambda: datetime(2026, 12, 21, 12, 5, tzinfo=timezone.utc),
    )
    assert rf.outcome == "pass"
    assert len(read_reconciled_rows(store, "2330", DEC21)) == 271


def test_waived_quarantine_is_never_eligible_for_rejudgement(tmp_path):
    now = datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc)
    store = _store(tmp_path / "store", now)
    store.put_symbol_day("2330", DEC21, _bars_total_shares("2330", DEC21, 25_754_000))
    store.quarantine_symbol_day("2330", DEC21, reason="reconciliation_fail", detail={
        "outcome": "fail",
        "violations": [{"field": "volume", "reason": "volume_outside_tolerance"}],
    })
    record_waiver(store, "2330", DEC21, operator="ops", reason="manual waiver", clock=lambda: now)
    qrec = json.loads(store.quarantine_path("2330", DEC21).read_text())
    eligible, reason = is_rejudgement_eligible(qrec)
    assert not eligible and reason == "already_resolved"


def test_run_post_close_session_triggers_one_time_rejudgement_and_records_summary(tmp_path):
    pytest.importorskip("pyarrow")
    q_clock = datetime(2026, 12, 21, 8, 0, tzinfo=timezone.utc)
    run_clock = datetime(2026, 12, 22, 17, 0, tzinfo=timezone.utc)
    store = _store(tmp_path / "store", q_clock)
    off_root = tmp_path / "off"
    snap = LatestMarketSnapshotStore(tmp_path / "snap.jsonl")
    old_cfg = load_config()
    legacy_cfg = old_cfg.__class__(**{**old_cfg.__dict__, "volume_basis": BASIS_OFFICIAL_TOTAL, "volume_basis_effective_from": None})

    # Quarantined 2026-12-21 under legacy basis.
    store.put_symbol_day("2330", DEC21, _bars_total_shares("2330", DEC21, 25_754_000))
    _write_daily_bars_rows(off_root, DEC21, [{"symbol": "2330", "exchange": "TWSE", "volume": 28_841_692}])
    _write_daily_bars_rows(off_root, DEC22, [{"symbol": "2330", "exchange": "TWSE", "volume": 29_500_000}])
    reconcile_symbol_day(
        store,
        OfficialDaily.from_snapshot(off_root, reader="daily_bars", session_date=DEC21, symbols=["2330"]),
        "2330", DEC21, legacy_cfg, clock=lambda: q_clock,
    )
    q_before = store.quarantine_path("2330", DEC21).read_bytes()

    _write_jsonl(off_root, DEC21, [
        _closing_report_line("2330", DEC21, volume_shares=25_754_000, collector_capture_time=f"{DEC21}T06:40:00Z", bundle_run_id=f"close-{DEC21}-1440"),
        _evening_collector_close_line("2330", DEC21, volume_shares=28_841_692),
    ])
    _write_jsonl(off_root, DEC22, [
        _closing_report_line("2330", DEC22, volume_shares=27_000_000, collector_capture_time=f"{DEC22}T06:40:00Z", bundle_run_id=f"close-{DEC22}-1440"),
        _evening_collector_close_line("2330", DEC22, volume_shares=29_500_000),
    ])

    class _ExactFetcher:
        def fetch_kbar(self, symbol: str, session_date: str):
            total_lots = 27_000
            base, rem = divmod(total_lots, 271)
            rows = []
            for i in range(271):
                hh, mm = divmod(9 * 60 + i, 60)
                rows.append({
                    "date": session_date, "minute": f"{hh:02d}:{mm:02d}:00", "stock_id": symbol,
                    "open": 100.0 if i == 0 else 102.0,
                    "high": 105.0 if i == 5 else 102.0,
                    "low": 99.0 if i == 7 else 102.0,
                    "close": 104.0 if i == 270 else 102.0,
                    "volume": base + (1 if i < rem else 0),
                })
            return {"status": 200, "data": rows}, {"fetched_at": f"{session_date}T08:00:00Z"}

    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
        res = run_post_close_session(
            store=store,
            fetcher=_ExactFetcher(),
            symbols=["2330"],
            session_date=DEC22,
            official_daily_root=off_root,
            snapshot_store=snap,
            budget=KBarHourlyBudget(4500, clock=lambda: 0),
            clock=lambda: run_clock,
        )
    assert res.status == "reconciled"
    assert res.reconciliation_outcomes == {"2330": "pass"}
    assert res.basis_rejudgement == {
        "candidate_symbol_days": 1,
        "rejudged_symbol_days": 1,
        "outcome_counts": {"pass": 1},
        "skipped_official_error_days": {},
    }
    assert res.compact_outcome()["basis_rejudgement"] == res.basis_rejudgement
    assert store.quarantine_path("2330", DEC21).read_bytes() == q_before
    assert read_reconciled_rows(store, "2330", DEC21) != []
    assert list(store.root.rglob("*.resolution.jsonl")) == []


def test_only_later_backfill_capture_never_falls_back_to_official_total(tmp_path):
    """Probe Case A: 2330 2026-12-21, minutes 33,000,000, official 33,359,668;
    only a 2026-12-22T02:00Z backfill capture carrying the official total exists."""
    min_vol = 33_000_000
    off_vol = 33_359_668
    off_root = tmp_path / "off"
    _write_jsonl(off_root, DEC21, [
        _official_line("2330", DEC21, volume=off_vol),
        _closing_report_line(
            "2330", DEC21,
            volume_shares=off_vol,
            collector_capture_time="2026-12-22T02:00:00Z",
            bundle_sha="d" * 64,
        ),
    ])
    official = OfficialDaily.from_snapshot(off_root, session_date=DEC21, symbols=["2330"])
    assert official.closing_reports_for("2330", DEC21) == []

    # Direct ClosingReportRow path also ignores non-session-day captures.
    direct_cr = ClosingReportRow(
        symbol="2330",
        date=DEC21,
        volume=Decimal(off_vol),
        market="TWSE",
        available_at=datetime(2026, 12, 22, 2, 0, tzinfo=timezone.utc),
        captured_at=datetime(2026, 12, 22, 2, 0, tzinfo=timezone.utc),
        ref={
            "path": f"date={DEC21}/collector.jsonl", "line": 1, "line_sha256": "1" * 64,
            "collector_source_id": "collector-tw-twse-price-history",
            "exchange_endpoint": TWSE_URL, "bundle_sha256": "d" * 64,
            "bundle_run_id": f"close-{DEC21}-1440",
        },
        market_claims=("TWSE",),
        bundle_run_id=f"close-{DEC21}-1440",
    )
    direct_off = OfficialDaily(official.rows_for("2330", DEC21), official.dates_present, closing_reports=[direct_cr])

    for label, off_view in (("from_snapshot", official), ("direct_row", direct_off)):
        s = _store(tmp_path / f"s_{label}", datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc))
        s.put_symbol_day("2330", DEC21, _bars_total_shares("2330", DEC21, min_vol))
        within = reconcile_symbol_day(
            s, off_view, "2330", DEC21, CFG,
            clock=lambda: datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc),
        )
        assert within.outcome == "pending_official" and within.reason == "closing_report_missing_within_lookback"
        assert read_reconciled_rows(s, "2330", DEC21) == []
        # After 5 trading days elapsed (2026-12-29 Tue; Dec 25 is a holiday): quarantined with closing_report_missing.
        expired = reconcile_symbol_day(
            s, off_view, "2330", DEC21, CFG,
            clock=lambda: datetime(2026, 12, 29, 9, 0, tzinfo=timezone.utc),
        )
        assert expired.outcome == "fail" and expired.reason == "closing_report_missing"
        assert s.symbol_day_status("2330", DEC21) == STATUS_QUARANTINED


@pytest.mark.parametrize("reader", ["run_files", "daily_bars"])
def test_same_day_capture_plus_later_backfill_capture_ignores_later_without_conflict(tmp_path, reader):
    """Probe Case B: 2330 2026-12-21, minutes 33,000,000, official 33,359,668;
    same-day 2026-12-21T06:49Z capture + later 2026-12-22T02:00Z capture carrying official total."""
    if reader == "daily_bars":
        pytest.importorskip("pyarrow")
    min_vol = 33_000_000
    off_vol = 33_359_668
    q_clock = datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)
    now = datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc)
    off_root = tmp_path / "off"
    cr_lines = [
        _closing_report_line(
            "2330", DEC21, volume_shares=min_vol,
            collector_capture_time="2026-12-21T06:49:00Z", bundle_sha="a" * 64,
        ),
        _closing_report_line(
            "2330", DEC21, volume_shares=off_vol,
            collector_capture_time="2026-12-22T02:00:00Z", bundle_sha="d" * 64,
        ),
    ]
    if reader == "daily_bars":
        _write_daily_bars_rows(off_root, DEC21, [{"symbol": "2330", "exchange": "TWSE", "volume": off_vol}])
        _write_jsonl(off_root, DEC21, cr_lines, name="collector_close.jsonl")
    else:
        _write_jsonl(off_root, DEC21, [_official_line("2330", DEC21, volume=off_vol), *cr_lines])

    official = OfficialDaily.from_snapshot(off_root, reader=reader, session_date=DEC21, symbols=["2330"])
    # 1. Direct reconcile_symbol_day passes using only the same-day capture.
    s1 = _store(tmp_path / "s1", now)
    s1.put_symbol_day("2330", DEC21, _bars_total_shares("2330", DEC21, min_vol))
    r1 = reconcile_symbol_day(s1, official, "2330", DEC21, CFG, clock=lambda: now)
    assert r1.outcome == "pass"
    vb1 = read_record(s1, "2330", DEC21)["source_refs"]["volume_basis"]
    assert vb1["closing_report_volume"] == str(min_vol)
    assert vb1["closing_report_captured_at"] == "2026-12-21T06:49:00Z"

    # 2. Re-judgement also passes without false closing_report_conflict.
    legacy_cfg = CFG.__class__(**{**CFG.__dict__, "volume_basis": BASIS_OFFICIAL_TOTAL, "volume_basis_effective_from": None})
    s2 = _store(tmp_path / "s2", q_clock)
    s2.put_symbol_day("2330", DEC21, _bars_total_shares("2330", DEC21, min_vol))
    s2.quarantine_symbol_day("2330", DEC21, reason="reconciliation_fail", detail={
        "outcome": "fail",
        "violations": [{"field": "volume", "reason": "volume_outside_tolerance"}],
        "source_refs": {"volume_basis": {"basis": BASIS_OFFICIAL_TOTAL}},
    })
    r2 = rejudge_quarantined_symbol_day(s2, official, "2330", DEC21, CFG, clock=lambda: now)
    assert r2.outcome == "pass"
    assert len(read_reconciled_rows(s2, "2330", DEC21)) == 271
    assert legacy_cfg.volume_basis == BASIS_OFFICIAL_TOTAL


def test_taipei_midnight_boundary_and_missing_or_malformed_capture_time(tmp_path):
    min_vol = 25_754_000
    off_vol = 28_841_692
    now = datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc)

    # 2026-12-21T15:59:59Z == 2026-12-21T23:59:59+08:00 (same Taipei day) -> pass.
    off_ok = tmp_path / "off_ok"
    _write_jsonl(off_ok, DEC21, [
        _official_line("2330", DEC21, volume=off_vol),
        _closing_report_line("2330", DEC21, volume_shares=min_vol, collector_capture_time="2026-12-21T15:59:59Z"),
    ])
    s_ok = _store(tmp_path / "s_ok", now)
    s_ok.put_symbol_day("2330", DEC21, _bars_total_shares("2330", DEC21, min_vol))
    assert reconcile_symbol_day(s_ok, OfficialDaily.from_snapshot(off_ok), "2330", DEC21, CFG, clock=lambda: now).outcome == "pass"

    # 2026-12-21T16:00:00Z == 2026-12-22T00:00:00+08:00 (next Taipei day) and prev day -> ignored.
    for tag, cap_ts in (("next_taipei_day", "2026-12-21T16:00:00Z"), ("prev_taipei_day", "2026-12-20T06:49:00Z")):
        off_ign = tmp_path / f"off_{tag}"
        _write_jsonl(off_ign, DEC21, [
            _official_line("2330", DEC21, volume=off_vol),
            _closing_report_line("2330", DEC21, volume_shares=min_vol, collector_capture_time=cap_ts),
        ])
        s_ign = _store(tmp_path / f"s_{tag}", now)
        s_ign.put_symbol_day("2330", DEC21, _bars_total_shares("2330", DEC21, min_vol))
        r = reconcile_symbol_day(s_ign, OfficialDaily.from_snapshot(off_ign), "2330", DEC21, CFG, clock=lambda: now)
        assert r.outcome == "pending_official" and r.reason == "closing_report_missing_within_lookback", (tag, r)

    # Missing, date-only, or naive collector_capture_time -> fail closed closing_report_availability_unknown.
    bad_cases = [
        ("missing", {"omit_capture_time": True}),
        ("date_only", {"collector_capture_time": DEC21}),
        ("naive", {"collector_capture_time": f"{DEC21}T06:49:00"}),
    ]
    for tag, kwargs in bad_cases:
        off_bad = tmp_path / f"off_{tag}"
        _write_jsonl(off_bad, DEC21, [
            _official_line("2330", DEC21, volume=off_vol),
            _closing_report_line("2330", DEC21, volume_shares=min_vol, **kwargs),
        ])
        s_bad = _store(tmp_path / f"s_{tag}", now)
        s_bad.put_symbol_day("2330", DEC21, _bars_total_shares("2330", DEC21, min_vol))
        r = reconcile_symbol_day(s_bad, OfficialDaily.from_snapshot(off_bad), "2330", DEC21, CFG, clock=lambda: now)
        assert r.outcome == "fail" and r.reason == "closing_report_availability_unknown", (tag, r)


def test_rejudgement_write_failure_is_resumable(tmp_path, monkeypatch):
    import services.source_ingestion.intraday_reconcile as mod

    min_vol = 25_754_000
    off_vol = 28_841_692
    q_clock = datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)
    rj_clock = datetime(2026, 12, 22, 15, 0, tzinfo=timezone.utc)
    store = _store(tmp_path / "store", q_clock)
    off_root = tmp_path / "off"
    store.put_symbol_day("2330", DEC21, _bars_total_shares("2330", DEC21, min_vol))
    _write_jsonl(off_root, DEC21, [_official_line("2330", DEC21, volume=off_vol)])
    legacy_cfg = CFG.__class__(**{**CFG.__dict__, "volume_basis": BASIS_OFFICIAL_TOTAL, "volume_basis_effective_from": None})
    reconcile_symbol_day(store, OfficialDaily.from_snapshot(off_root), "2330", DEC21, legacy_cfg, clock=lambda: q_clock)
    _write_jsonl(off_root, DEC21, [_closing_report_line("2330", DEC21, volume_shares=min_vol)], name="cr.jsonl")
    off = OfficialDaily.from_snapshot(off_root)

    def boom(*_args, **_kwargs):
        raise OSError("simulated crash before record write")

    orig_atomic = mod._atomic_write
    monkeypatch.setattr(mod, "_atomic_write", boom)
    with pytest.raises(OSError, match="simulated crash"):
        rejudge_quarantined_symbol_day(store, off, "2330", DEC21, CFG, clock=lambda: rj_clock)
    assert read_record(store, "2330", DEC21) is None
    assert read_reconciled_rows(store, "2330", DEC21) == []

    monkeypatch.setattr(mod, "_atomic_write", orig_atomic)
    retried = rejudge_quarantined_symbol_day(store, off, "2330", DEC21, CFG, clock=lambda: rj_clock + timedelta(minutes=1))
    assert retried.outcome == "pass"
    assert len(read_reconciled_rows(store, "2330", DEC21)) == 271


@pytest.mark.parametrize("reader", ["run_files", "daily_bars"])
def test_hosted_probe_2330_dec21_close_plus_evening_row_daily_and_rejudgement(tmp_path, reader):
    """Exact reviewer probe: 2330 2026-12-21 evaluated at 2026-12-22T17:00Z with BOTH
    close-2026-12-21-1440 (25,754,000 at 06:40Z) and evening run-2026-12-21T121700Z
    (28,841,692 at 12:17Z), official 28,841,692."""
    if reader == "daily_bars":
        pytest.importorskip("pyarrow")
    min_vol = 25_754_000
    off_vol = 28_841_692
    q_clock = datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)
    now = datetime(2026, 12, 22, 17, 0, tzinfo=timezone.utc)
    off_root = tmp_path / "off"
    cr_lines = [
        _closing_report_line(
            "2330", DEC21, volume_shares=min_vol,
            collector_capture_time="2026-12-21T06:40:00Z",
            bundle_run_id="close-2026-12-21-1440", bundle_sha="a" * 64,
        ),
        _evening_collector_close_line(
            "2330", DEC21, volume_shares=off_vol,
            collector_capture_time="2026-12-21T12:17:00Z",
            bundle_run_id="run-2026-12-21T121700Z", bundle_sha="e" * 64,
        ),
    ]
    if reader == "daily_bars":
        _write_daily_bars_rows(off_root, DEC21, [{"symbol": "2330", "exchange": "TWSE", "volume": off_vol}])
        _write_jsonl(off_root, DEC21, cr_lines, name="collector_close.jsonl")
    else:
        _write_jsonl(off_root, DEC21, [_official_line("2330", DEC21, volume=off_vol), *cr_lines])

    official = OfficialDaily.from_snapshot(off_root, reader=reader, session_date=DEC21, symbols=["2330"])
    # Daily path passes using close-2026-12-21-1440; evening row ignored (no closing_report_conflict).
    s_daily = _store(tmp_path / "daily", now)
    s_daily.put_symbol_day("2330", DEC21, _bars_total_shares("2330", DEC21, min_vol))
    daily_res = reconcile_symbol_day(s_daily, official, "2330", DEC21, CFG, clock=lambda: now)
    assert daily_res.outcome == "pass"
    vb = read_record(s_daily, "2330", DEC21)["source_refs"]["volume_basis"]
    assert vb["closing_report_volume"] == str(min_vol)
    assert vb["official_total_volume"] == str(off_vol)
    assert vb["closing_report_captured_at"] == "2026-12-21T06:40:00Z"
    assert vb["closing_report_ref"]["bundle_run_id"] == "close-2026-12-21-1440"

    # Re-judgement passes on 1st attempt and is idempotent (unchanged=True) on 2nd attempt.
    s_rj = _store(tmp_path / "rj", q_clock)
    s_rj.put_symbol_day("2330", DEC21, _bars_total_shares("2330", DEC21, min_vol))
    s_rj.quarantine_symbol_day("2330", DEC21, reason="reconciliation_fail", detail={
        "outcome": "fail",
        "violations": [{"field": "volume", "reason": "volume_outside_tolerance"}],
        "source_refs": {"volume_basis": {"basis": BASIS_OFFICIAL_TOTAL}},
    })
    rj1 = rejudge_quarantined_symbol_day(s_rj, official, "2330", DEC21, CFG, clock=lambda: now)
    assert rj1.outcome == "pass"
    assert read_record(s_rj, "2330", DEC21)["source_refs"]["volume_basis"]["closing_report_ref"]["bundle_run_id"] == (
        "close-2026-12-21-1440"
    )
    assert len(read_reconciled_rows(s_rj, "2330", DEC21)) == 271
    rj2 = rejudge_quarantined_symbol_day(
        s_rj, official, "2330", DEC21, CFG, clock=lambda: now + timedelta(minutes=5)
    )
    assert rj2.outcome == "pass" and rj2.unchanged is True


def test_evening_only_and_non_close_capture_run_ids_never_used_or_conflict(tmp_path):
    """Evening run-..., backfill-..., postclose-..., wrong-date close-..., missing, and malformed
    bundle_run_id rows are neither used as the volume basis nor counted as conflicts."""
    off_vol = 28_841_692
    close_vol = 25_754_000
    evening_close_minutes = 28_800_000  # within 2% of official/evening total (28,841,692)
    now_within = datetime(2026, 12, 22, 17, 0, tzinfo=timezone.utc)
    now_expired = datetime(2026, 12, 29, 9, 0, tzinfo=timezone.utc)  # 5 trading days after Dec 21 (Dec 25 holiday)

    non_close_lines = [
        _evening_collector_close_line("2330", DEC21, volume_shares=off_vol, bundle_run_id="run-2026-12-21T121700Z"),
        _closing_report_line("2330", DEC21, volume_shares=off_vol, omit_bundle_run_id=True, bundle_sha="1" * 64),
        _closing_report_line("2330", DEC21, volume_shares=off_vol, bundle_run_id="close-2026-12-21", bundle_sha="2" * 64),
        _closing_report_line("2330", DEC21, volume_shares=off_vol, bundle_run_id="close-2026-12-21-2499", bundle_sha="3" * 64),
        _closing_report_line("2330", DEC21, volume_shares=off_vol, bundle_run_id="backfill-2026-12-21", bundle_sha="4" * 64),
        _closing_report_line("2330", DEC21, volume_shares=off_vol, bundle_run_id="postclose-twse-2026-12-21-1500", bundle_sha="5" * 64),
        _closing_report_line("2330", DEC21, volume_shares=off_vol, bundle_run_id="close-2026-12-20-1440", bundle_sha="6" * 64),
    ]

    # 1. Evening-only (and other non-close-capture rows) via from_snapshot: never passes!
    off_only = tmp_path / "off_only"
    _write_jsonl(off_only, DEC21, [_official_line("2330", DEC21, volume=off_vol), *non_close_lines])
    official_only = OfficialDaily.from_snapshot(off_only, session_date=DEC21, symbols=["2330"])
    assert official_only.closing_reports_for("2330", DEC21) == []

    # 2. Same check via direct ClosingReportRow objects passed to OfficialDaily (bypasses parser).
    direct_rows = [
        ClosingReportRow(
            symbol="2330", date=DEC21, volume=Decimal(off_vol), market="TWSE",
            available_at=datetime(2026, 12, 21, 12, 17, tzinfo=timezone.utc),
            captured_at=datetime(2026, 12, 21, 12, 17, tzinfo=timezone.utc),
            ref={
                "path": f"date={DEC21}/collector.jsonl", "line": idx + 1,
                "line_sha256": f"{idx + 1:064x}",
                "collector_source_id": "collector-tw-twse-price-history",
                "exchange_endpoint": TWSE_URL, "bundle_sha256": "e" * 64,
                **({} if rid is None else {"bundle_run_id": rid}),
            },
            market_claims=("TWSE",),
            bundle_run_id=rid,
        )
        for idx, rid in enumerate([
            "run-2026-12-21T121700Z",
            None,
            "close-2026-12-21",
            "close-2026-12-21-2499",
            "backfill-2026-12-21",
            "postclose-twse-2026-12-21-1500",
            "close-2026-12-20-1440",
        ])
    ]
    direct_only = OfficialDaily(official_only.rows_for("2330", DEC21), official_only.dates_present, closing_reports=direct_rows)

    for label, off_view in (("from_snapshot", official_only), ("direct_row", direct_only)):
        s = _store(tmp_path / f"only_{label}", now_within)
        s.put_symbol_day("2330", DEC21, _bars_total_shares("2330", DEC21, evening_close_minutes))
        within = reconcile_symbol_day(s, off_view, "2330", DEC21, CFG, clock=lambda: now_within)
        assert within.outcome == "pending_official" and within.reason == "closing_report_missing_within_lookback"
        assert read_reconciled_rows(s, "2330", DEC21) == []
        expired = reconcile_symbol_day(s, off_view, "2330", DEC21, CFG, clock=lambda: now_expired)
        assert expired.outcome == "fail" and expired.reason == "closing_report_missing"
        assert s.symbol_day_status("2330", DEC21) == STATUS_QUARANTINED

    # 3. Alongside a single valid close-2026-12-21-1440 row, non-close-capture rows do not conflict.
    off_mix = tmp_path / "off_mix"
    _write_jsonl(off_mix, DEC21, [
        _official_line("2330", DEC21, volume=off_vol),
        *non_close_lines,
        _closing_report_line(
            "2330", DEC21, volume_shares=close_vol,
            collector_capture_time="2026-12-21T06:40:00Z",
            bundle_run_id="close-2026-12-21-1440",
        ),
    ])
    official_mix = OfficialDaily.from_snapshot(off_mix, session_date=DEC21, symbols=["2330"])
    s_mix_daily = _store(tmp_path / "mix_daily", now_within)
    s_mix_daily.put_symbol_day("2330", DEC21, _bars_total_shares("2330", DEC21, close_vol))
    r_daily = reconcile_symbol_day(s_mix_daily, official_mix, "2330", DEC21, CFG, clock=lambda: now_within)
    assert r_daily.outcome == "pass"
    assert read_record(s_mix_daily, "2330", DEC21)["source_refs"]["volume_basis"]["closing_report_ref"]["bundle_run_id"] == (
        "close-2026-12-21-1440"
    )
    s_mix_rj = _store(tmp_path / "mix_rj", datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc))
    s_mix_rj.put_symbol_day("2330", DEC21, _bars_total_shares("2330", DEC21, close_vol))
    s_mix_rj.quarantine_symbol_day("2330", DEC21, reason="reconciliation_fail", detail={
        "outcome": "fail",
        "violations": [{"field": "volume", "reason": "volume_outside_tolerance"}],
        "source_refs": {"volume_basis": {"basis": BASIS_OFFICIAL_TOTAL}},
    })
    r_rj = rejudge_quarantined_symbol_day(s_mix_rj, official_mix, "2330", DEC21, CFG, clock=lambda: now_within)
    assert r_rj.outcome == "pass"


def test_multiple_close_capture_rows_rule(tmp_path):
    """Rule for multiple close-capture rows: agreeing -> deterministic earliest; disagreeing -> conflict;
    future ignored when an earlier one is available; market mismatch on any available row fails closed."""
    min_vol = 25_754_000
    off_vol = 28_841_692
    now = datetime(2026, 12, 22, 17, 0, tzinfo=timezone.utc)

    row_early = _closing_report_line(
        "2330", DEC21, volume_shares=min_vol,
        collector_capture_time="2026-12-21T06:40:00Z",
        bundle_run_id="close-2026-12-21-1440", bundle_sha="a" * 64,
    )
    row_late = _closing_report_line(
        "2330", DEC21, volume_shares=min_vol,
        collector_capture_time="2026-12-21T07:00:00Z",
        bundle_run_id="close-2026-12-21-1500", bundle_sha="b" * 64,
    )
    # 1. Agreeing close-capture rows in both orders -> deterministically pick close-2026-12-21-1440.
    for tag, ordered in (("early_first", [row_early, row_late]), ("late_first", [row_late, row_early])):
        off_dir = tmp_path / f"agree_{tag}"
        _write_jsonl(off_dir, DEC21, [_official_line("2330", DEC21, volume=off_vol), *ordered])
        s = _store(tmp_path / f"s_agree_{tag}", now)
        s.put_symbol_day("2330", DEC21, _bars_total_shares("2330", DEC21, min_vol))
        r = reconcile_symbol_day(s, OfficialDaily.from_snapshot(off_dir), "2330", DEC21, CFG, clock=lambda: now)
        assert r.outcome == "pass", (tag, r)
        vb = read_record(s, "2330", DEC21)["source_refs"]["volume_basis"]
        assert vb["closing_report_ref"]["bundle_run_id"] == "close-2026-12-21-1440"
        assert vb["closing_report_captured_at"] == "2026-12-21T06:40:00Z"

    # 2. Disagreeing close-capture rows -> closing_report_conflict.
    off_conflict = tmp_path / "conflict"
    _write_jsonl(off_conflict, DEC21, [
        _official_line("2330", DEC21, volume=off_vol),
        row_early,
        _closing_report_line(
            "2330", DEC21, volume_shares=25_999_000,
            collector_capture_time="2026-12-21T07:00:00Z",
            bundle_run_id="close-2026-12-21-1500", bundle_sha="c" * 64,
        ),
    ])
    s_c = _store(tmp_path / "s_conflict", now)
    s_c.put_symbol_day("2330", DEC21, _bars_total_shares("2330", DEC21, min_vol))
    r_c = reconcile_symbol_day(s_c, OfficialDaily.from_snapshot(off_conflict), "2330", DEC21, CFG, clock=lambda: now)
    assert r_c.outcome == "fail" and r_c.reason == "closing_report_conflict"

    # 3. One available + one future close-capture row -> uses the available row (no look-ahead).
    early_now = datetime(2026, 12, 21, 6, 50, tzinfo=timezone.utc)
    off_future = tmp_path / "future"
    _write_jsonl(off_future, DEC21, [
        _official_line("2330", DEC21, volume=off_vol),
        row_early,
        _closing_report_line(
            "2330", DEC21, volume_shares=25_999_000,
            collector_capture_time="2026-12-21T07:00:00Z",
            bundle_run_id="close-2026-12-21-1500", bundle_sha="d" * 64,
        ),
    ])
    s_f = _store(tmp_path / "s_future", early_now)
    s_f.put_symbol_day("2330", DEC21, _bars_total_shares("2330", DEC21, min_vol, fetched="2026-12-21T06:45:00Z"))
    r_f = reconcile_symbol_day(s_f, OfficialDaily.from_snapshot(off_future), "2330", DEC21, CFG, clock=lambda: early_now)
    assert r_f.outcome == "pass"
    assert read_record(s_f, "2330", DEC21)["source_refs"]["volume_basis"]["closing_report_ref"]["bundle_run_id"] == (
        "close-2026-12-21-1440"
    )

    # 4. One valid + one market-mismatched close-capture row -> closing_report_market_mismatch.
    off_mkt = tmp_path / "mkt"
    _write_jsonl(off_mkt, DEC21, [
        _official_line("2330", DEC21, exchange="TWSE", volume=off_vol),
        row_early,
        _closing_report_line(
            "2330", DEC21, exchange="TPEX", volume_shares=min_vol,
            collector_capture_time="2026-12-21T07:00:00Z",
            bundle_run_id="close-2026-12-21-1500", bundle_sha="f" * 64,
        ),
    ])
    s_m = _store(tmp_path / "s_mkt", now)
    s_m.put_symbol_day("2330", DEC21, _bars_total_shares("2330", DEC21, min_vol))
    r_m = reconcile_symbol_day(s_m, OfficialDaily.from_snapshot(off_mkt), "2330", DEC21, CFG, clock=lambda: now)
    assert r_m.outcome == "fail" and r_m.reason == "closing_report_market_mismatch"


# --- close-capture volume that is not a whole number of board lots (from 2026-12-22) ---
# Component figures are the official TWSE report values recorded at anchor 82e441da69
# (TWTC7U / TWT53U / BFT41U / BFIAUU); prices and minute bars are synthetic.
COMPONENT_CATEGORIES = ("intraday_odd", "afterhours_odd", "afterhours_fixed", "block")
ODD_LOT_CASES = {
    "2330": {"total": 23705444, "close": 23081444, "minute": 21921000,
             "components": (1112251, 21193, 27000, 624000)},
    "0050": {"total": 98901290, "close": 98901290, "minute": 93101000,
             "components": (5535737, 70553, 194000, 0)},
}
DEC22_NOW = datetime(2026, 12, 22, 14, 0, tzinfo=timezone.utc)


def _write_components(root: Path, symbol: str, day: str, shares, *, available_time: str | None = None,
                      categories=COMPONENT_CATEGORIES) -> None:
    part = root / "normalized" / "tw_price_daily_volume_components" / day
    part.mkdir(parents=True, exist_ok=True)
    with (part / f"{symbol}.jsonl").open("w", encoding="utf-8") as handle:
        for category, amount in zip(categories, shares):
            handle.write(json.dumps({
                "symbol": symbol, "date": day, "market": "TWSE", "category": category, "volume": amount,
                "unit": "shares", "available_time": available_time or f"{day}T10:00:00Z",
            }) + "\n")


def _odd_lot_case(root: Path, symbol: str, *, minute: int | None = None, close: int | None = None):
    case = ODD_LOT_CASES[symbol]
    _write_jsonl(root, DEC22, [
        _official_line(symbol, DEC22, volume=case["total"]),
        _closing_report_line(symbol, DEC22, volume_shares=case["close"] if close is None else close),
    ])
    store = _store(root, DEC22_NOW)
    bars = _bars_total_shares(symbol, DEC22, case["minute"] if minute is None else minute)
    store.put_symbol_day(symbol, DEC22, bars)
    return store


def _judge(root: Path, store: IntradayStore, symbol: str, *, now: datetime = DEC22_NOW):
    return reconcile_symbol_day(store, OfficialDaily.from_snapshot(root), symbol, DEC22, CFG, clock=lambda: now)


@pytest.mark.parametrize("symbol", sorted(ODD_LOT_CASES))
def test_odd_lot_close_volume_uses_official_total_minus_components(tmp_path, symbol):
    case = ODD_LOT_CASES[symbol]
    store = _odd_lot_case(tmp_path, symbol)
    _write_components(tmp_path, symbol, DEC22, case["components"])
    res = _judge(tmp_path, store, symbol)
    assert res.outcome == "pass", (res.reason, res.violations)
    basis = res.source_refs["volume_basis"]
    assert basis["basis"] == "official_total_minus_non_regular_categories"
    assert Decimal(basis["comparable_volume"]) == case["minute"]
    assert Decimal(basis["closing_report_volume"]) == case["close"]
    assert basis["closing_report_ref"]["bundle_run_id"] == f"close-{DEC22}-1440"
    assert [c["category"] for c in basis["components"]] == list(COMPONENT_CATEGORIES)
    assert all(c["ref"]["line_sha256"] for c in basis["components"])
    assert read_reconciled_rows(store, symbol, DEC22)


@pytest.mark.parametrize("present,reason", [
    (0, "official_volume_components_missing"),
    (3, "component_category_missing:block"),
])
def test_odd_lot_close_volume_without_components_stays_pending_then_passes(tmp_path, present, reason):
    case = ODD_LOT_CASES["2330"]
    store = _odd_lot_case(tmp_path, "2330")
    if present:
        _write_components(tmp_path, "2330", DEC22, case["components"][:present])
    # Long after the closing-report lookback: still pending, never quarantined.
    late = datetime(2027, 1, 29, tzinfo=timezone.utc)
    res = _judge(tmp_path, store, "2330", now=late)
    assert (res.outcome, res.reason) == ("pending_official", reason)
    assert store.symbol_day_status("2330", DEC22) == STATUS_ACCEPTED
    assert not store.quarantine_path("2330", DEC22).exists()
    assert read_record(store, "2330", DEC22) is None
    _write_components(tmp_path, "2330", DEC22, case["components"])
    assert _judge(tmp_path, store, "2330", now=late).outcome == "pass"


def test_odd_lot_close_volume_invalid_or_unpublished_components_stay_pending(tmp_path):
    case = ODD_LOT_CASES["2330"]
    store = _odd_lot_case(tmp_path, "2330")
    _write_components(tmp_path, "2330", DEC22, (*case["components"][:3], -1))
    res = _judge(tmp_path, store, "2330")
    assert (res.outcome, res.reason) == ("pending_official", "component_negative")
    _write_components(tmp_path, "2330", DEC22, case["components"], available_time="2026-12-23T10:00:00Z")
    res = _judge(tmp_path, store, "2330")
    assert (res.outcome, res.reason) == ("pending_official", "official_volume_component_not_yet_available")
    assert store.symbol_day_status("2330", DEC22) == STATUS_ACCEPTED


def test_odd_lot_close_volume_real_minute_gap_still_fails_and_refetch_recovers(tmp_path):
    case = ODD_LOT_CASES["2330"]
    short = case["minute"] * 95 // 100 // 1000 * 1000
    store = _odd_lot_case(tmp_path, "2330", minute=short)
    _write_components(tmp_path, "2330", DEC22, case["components"])
    res = _judge(tmp_path, store, "2330")
    assert res.outcome == "fail"
    assert [v["reason"] for v in res.violations] == ["volume_outside_tolerance"]
    assert res.violations[0]["basis"] == "official_total_minus_non_regular_categories"
    # Already judged under the current rule: not a one-time re-judgement candidate.
    qrec = json.loads(store.quarantine_path("2330", DEC22).read_text())
    assert is_rejudgement_eligible(qrec) == (False, "already_closing_report_basis")
    later = DEC22_NOW + timedelta(days=1)
    refetched = _bars_total_shares("2330", DEC22, case["minute"], fetched="2026-12-23T08:00:00Z")
    res = readmit_after_refetch(store, OfficialDaily.from_snapshot(tmp_path), "2330", DEC22, refetched, CFG,
                                clock=lambda: later)
    assert res.outcome == "pass", res.reason
    assert read_reconciled_rows(store, "2330", DEC22)


@pytest.mark.parametrize("symbol", sorted(ODD_LOT_CASES))
def test_odd_lot_close_volume_missing_bars_holding_five_percent_still_fail(tmp_path, symbol):
    case = ODD_LOT_CASES[symbol]
    _write_jsonl(tmp_path, DEC22, [
        _official_line(symbol, DEC22, volume=case["total"]),
        _closing_report_line(symbol, DEC22, volume_shares=case["close"]),
    ])
    _write_components(tmp_path, symbol, DEC22, case["components"])
    bars = _bars_total_shares(symbol, DEC22, case["minute"])
    # Three mid-session bars carry 5% of the day. Coverage and gap length stay within limits
    # once they are removed, so only the volume comparison can catch the loss.
    gap_lots = case["minute"] // 1000 // 20
    dropped = (60, 120, 180)
    moved = gap_lots - sum(bars[i]["volume"] for i in dropped)
    bars[dropped[0]]["volume"] += moved
    donors = [i for i in range(len(bars)) if i not in dropped]
    share, rest = divmod(moved, len(donors))
    for position, i in enumerate(donors):
        bars[i]["volume"] -= share + (1 if position < rest else 0)
    assert min(bar["volume"] for bar in bars) >= 0
    assert sum(bar["volume"] for bar in bars) * 1000 == case["minute"]
    assert sum(bars[i]["volume"] for i in dropped) == gap_lots
    store = _store(tmp_path, DEC22_NOW)
    store.put_symbol_day(symbol, DEC22, [bar for i, bar in enumerate(bars) if i not in dropped])

    res = _judge(tmp_path, store, symbol)

    assert res.outcome == "fail"
    assert [v["reason"] for v in res.violations] == ["volume_outside_tolerance"]
    assert res.violations[0]["basis"] == "official_total_minus_non_regular_categories"
    assert read_reconciled_rows(store, symbol, DEC22) == []


def test_whole_lot_close_volume_keeps_closing_report_basis_with_components_present(tmp_path):
    case = ODD_LOT_CASES["2330"]
    store = _odd_lot_case(tmp_path, "2330", close=case["minute"])
    _write_components(tmp_path, "2330", DEC22, case["components"][:1])
    res = _judge(tmp_path, store, "2330")
    assert res.outcome == "pass"
    assert res.source_refs["volume_basis"]["basis"] == BASIS_CLOSING_REPORT
    assert res.source_refs["volume_basis"]["components"] == []


@pytest.mark.parametrize("minute,outcome", [(21921000, "pass"), (20824000, "fail")])
def test_one_time_rejudgement_of_odd_lot_day_uses_component_basis(tmp_path, minute, outcome):
    case = ODD_LOT_CASES["2330"]
    store = _odd_lot_case(tmp_path, "2330", minute=minute)
    store.quarantine_symbol_day("2330", DEC22, reason="reconciliation_no_official_row",
                                detail={"reason": "no_official_row_for_symbol_day"})
    now = datetime.now(timezone.utc) + timedelta(days=30)
    args = ("2330", DEC22, CFG)
    res = rejudge_quarantined_symbol_day(store, OfficialDaily.from_snapshot(tmp_path), *args, clock=lambda: now)
    assert (res.outcome, res.reason) == ("pending_official", "official_volume_components_missing")
    assert read_record(store, "2330", DEC22) is None
    _write_components(tmp_path, "2330", DEC22, case["components"])
    res = rejudge_quarantined_symbol_day(store, OfficialDaily.from_snapshot(tmp_path), *args, clock=lambda: now)
    assert res.outcome == outcome, (res.reason, res.violations)
    record = read_record(store, "2330", DEC22)
    assert record["source_refs"]["volume_basis"]["basis"] == "official_total_minus_non_regular_categories"
    assert record["quarantine_resolution"]["basis_change"]["to_basis"] == "official_total_minus_non_regular_categories"
    assert bool(read_reconciled_rows(store, "2330", DEC22)) == (outcome == "pass")


# ---------------------------------------------------------------- collector reports -> connector -> reconcile
# (INTRADAY-CLOSE-CAPTURE-ODD-LOT-BASIS-20261225-DEV-2)
_COLLECTOR_DIR = Path(__file__).resolve().parents[3] / "deploy" / "collector"
_FIXED_SOURCE = "collector-tw-twse-price-history"


@pytest.fixture(autouse=True)
def _minute_symbol_list(monkeypatch):
    # Only symbols on the 1-minute capture list are stored.
    monkeypatch.setenv("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS", "2330.TWSE,0050.TWSE")


def _collector_modules():
    if str(_COLLECTOR_DIR) not in sys.path:
        sys.path.insert(0, str(_COLLECTOR_DIR))
    return (importlib.import_module("collector_stack.bundle"),
            importlib.import_module("collector_stack.config"),
            importlib.import_module("deploy.collector.tests.test_intraday_volume_components"))


def _publish_components(host: Path, items, *, run_id: str = "volume-components-20261222T100000Z") -> None:
    bundle, config, _ = _collector_modules()
    policy = config.load_collector_config(config.DEFAULT_POLICY_PATH, env={}).get_source(_FIXED_SOURCE)
    bundle.BundleWriter(host, policies={_FIXED_SOURCE: policy}).write_bundle(
        policy=policy, run_id=run_id, items=items,
        started_at="2026-12-22T10:00:00Z", finished_at="2026-12-22T10:01:00Z")


def _adapter(host: Path, root: Path) -> CollectorBundleAdapter:
    return CollectorBundleAdapter(
        connector_id=_FIXED_SOURCE, source_id=_FIXED_SOURCE, source_type="market", dataset="tw_price_daily",
        raw_root=str(root), transport=LocalDirectoryBundleTransport(host), attribution_required=True,
        read_budget_seconds=None)


def _ingest(adapter: CollectorBundleAdapter, root: Path, *, cursor: str | None = None, run: str = "components-1"):
    result = adapter.pull(cursor=cursor)
    if result.records:
        MarketDataStorageWriter(root).write_run(
            result=SimpleNamespace(records=result.records, run=SimpleNamespace(ingest_run_id=run)),
            connector=adapter.connector())
    return result


@pytest.mark.parametrize("symbol", sorted(ODD_LOT_CASES))
def test_collected_reports_pass_the_existing_reconciliation_entry(tmp_path, symbol):
    root, host = tmp_path / "root", tmp_path / "host"
    store = _odd_lot_case(root, symbol)
    assert _judge(root, store, symbol).outcome == "pending_official"

    reports = _collector_modules()[2]
    _publish_components(host, reports.collect())
    result = _ingest(_adapter(host, root), root)

    assert result.complete and len(result.records) == 8
    assert result.priority_key is None  # not a price session for the newest-close path
    for record in result.records:
        assert record.metadata["dataset"] == "tw_price_daily_volume_components"
        assert "collector_close" not in record.metadata
        assert record.metadata["available_time"] == "2026-12-22T10:00:00Z"
    res = _judge(root, store, symbol)
    assert res.outcome == "pass", res.violations
    basis = res.source_refs["volume_basis"]
    assert basis["comparable_volume"] == str(ODD_LOT_CASES[symbol]["minute"])
    assert [c["category"] for c in basis["components"]] == list(COMPONENT_CATEGORIES)
    assert [int(c["shares"]) for c in basis["components"]] == list(ODD_LOT_CASES[symbol]["components"])
    stored = [json.loads(line)["metadata"]["normalized_row"] for path in
              (root / "normalized" / "tw_price_daily_volume_components").rglob("*.jsonl")
              for line in path.read_text(encoding="utf-8").splitlines()]
    assert len(stored) == 8
    assert all(len(r["response_sha256"]) == 64 and len(r["item_content_sha256"]) == 64 and r["api_endpoint"]
               for r in stored)


@pytest.mark.parametrize("missing", COMPONENT_CATEGORIES)
def test_collected_reports_missing_any_component_never_pass(tmp_path, missing):
    root, host = tmp_path / "root", tmp_path / "host"
    store = _odd_lot_case(root, "2330")
    items = [i for i in _collector_modules()[2].collect() if i.extra_fields["category"] != missing]
    _publish_components(host, items)
    _ingest(_adapter(host, root), root)

    res = _judge(root, store, "2330")
    assert (res.outcome, res.reason) == ("pending_official", f"component_category_missing:{missing}")


def test_collected_reports_do_not_hide_a_five_percent_minute_gap(tmp_path):
    root, host = tmp_path / "root", tmp_path / "host"
    short = int(ODD_LOT_CASES["2330"]["minute"] * 0.95) // 1000 * 1000
    store = _odd_lot_case(root, "2330", minute=short)
    _publish_components(host, _collector_modules()[2].collect())
    _ingest(_adapter(host, root), root)

    res = _judge(root, store, "2330")
    assert res.outcome == "fail"
    assert [v["reason"] for v in res.violations] == ["volume_outside_tolerance"]


def test_republished_identical_components_are_not_stored_twice(tmp_path):
    root, host = tmp_path / "root", tmp_path / "host"
    store = _odd_lot_case(root, "2330")
    _publish_components(host, _collector_modules()[2].collect())
    adapter = _adapter(host, root)
    first = _ingest(adapter, root)
    assert len(first.records) == 8
    _publish_components(host, _collector_modules()[2].collect(), run_id="volume-components-20261222T110000Z")
    assert not _ingest(adapter, root, cursor=first.next_cursor, run="components-2").records
    assert _judge(root, store, "2330").outcome == "pass"


@pytest.mark.parametrize("field, value", [
    ("volume", -1), ("category", "tender"), ("unit", "lots"), ("response_sha256", "x"),
    ("api_endpoint", "https://example.test/TWTC7U?date=20261222"), ("trade_date", "2026-12-21"),
])
def test_connector_rejects_unproven_component_rows(tmp_path, field, value):
    host, root = tmp_path / "host", tmp_path / "root"
    items = _collector_modules()[2].collect()
    first = items[0]
    assert first.extra_fields["category"] == "intraday_odd"
    items[0] = replace(first, extra_fields={**first.extra_fields, field: value})
    _publish_components(host, items)
    with pytest.raises(SourceEvidenceError):
        _adapter(host, root).pull()


def test_republished_components_that_were_never_stored_are_delivered(tmp_path):
    root, host = tmp_path / "root", tmp_path / "host"
    _publish_components(host, _collector_modules()[2].collect())
    adapter = _adapter(host, root)
    first = adapter.pull()  # read and raw-cached, but the normalized write never happened
    _publish_components(host, _collector_modules()[2].collect(), run_id="volume-components-20261222T110000Z")
    assert len(adapter.pull(cursor=first.next_cursor).records) == 8


@pytest.mark.parametrize("tamper", ["body", "body_and_normalized_row", "raw_item", "metadata_removed"])
def test_collected_component_contradicting_its_source_evidence_never_passes(tmp_path, tamper):
    """A missing-bar gap cannot be closed by raising a stored component amount."""
    root, host = tmp_path / "root", tmp_path / "host"
    # 1,096,000 shares of minute volume are missing; 2,208,251 odd-lot shares would hide them.
    store = _odd_lot_case(root, "2330", minute=20_825_000)
    _publish_components(host, _collector_modules()[2].collect())
    _ingest(_adapter(host, root), root)
    assert _judge(root, store, "2330", now=DEC22_NOW - timedelta(hours=8)).outcome == "pending_official"

    path = next(iter((root / "normalized" / "tw_price_daily_volume_components").rglob("*.jsonl")))
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    record = next(r for r in records if r["metadata"]["normalized_row"]["symbol"] == "2330"
                  and r["metadata"]["normalized_row"]["category"] == "intraday_odd")
    meta = record["metadata"]
    body = {**json.loads(meta["body"]), "volume": 2_208_251}
    if tamper == "metadata_removed":
        record.pop("metadata")
        record.update(body)
    else:
        meta["body"] = json.dumps(body)
    if tamper in ("body_and_normalized_row", "raw_item"):
        meta["normalized_row"]["volume"] = body["volume"]
    if tamper == "raw_item":
        raw = root / meta["raw_uri"]
        raw.write_text(json.dumps({**json.loads(raw.read_bytes()), "volume": body["volume"]}), encoding="utf-8")
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")

    res = _judge(root, store, "2330")

    assert (res.outcome, res.reason) == ("pending_official", "component_unit_or_amount_unsupported")
    assert read_reconciled_rows(store, "2330", DEC22) == []


def _rewrite_stored_components(root: Path, change) -> Path:
    path = next(iter((root / "normalized" / "tw_price_daily_volume_components").rglob("*.jsonl")))
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    for record in records:
        change(record)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return path


def test_collector_identified_row_without_its_evidence_fields_stays_pending(tmp_path):
    """Dropping the normalized row, raw URI and body hashes does not turn a collector row into a flat one."""
    root, host = tmp_path / "root", tmp_path / "host"
    store = _odd_lot_case(root, "2330", minute=20_825_000)
    _publish_components(host, _collector_modules()[2].collect())
    _ingest(_adapter(host, root), root)

    def strip(record):
        meta = record["metadata"]
        body = json.loads(meta["body"])
        if (body["symbol"], body["category"]) != ("2330", "intraday_odd"):
            return
        del meta["normalized_row"], meta["raw_uri"], body["item_content_sha256"], body["response_sha256"]
        meta["body"] = json.dumps({**body, "volume": 2_208_251})

    _rewrite_stored_components(root, strip)
    res = _judge(root, store, "2330")

    assert (res.outcome, res.reason) == ("pending_official", "component_unit_or_amount_unsupported")
    assert read_reconciled_rows(store, "2330", DEC22) == []


@pytest.mark.parametrize("tamper", ["metadata_time", "body_time", "pit_missing", "pit_not_validated"])
def test_collected_component_availability_contradicting_pit_is_never_used(tmp_path, tamper):
    root, host = tmp_path / "root", tmp_path / "host"
    store = _odd_lot_case(root, "2330")
    _publish_components(host, _collector_modules()[2].collect())
    _ingest(_adapter(host, root), root)
    early = DEC22_NOW.replace(hour=9)  # the components are available from 10:00Z
    assert _judge(root, store, "2330", now=early).reason == "official_volume_component_not_yet_available"

    def restate(record):
        meta = record["metadata"]
        if tamper == "metadata_time":
            meta["available_time"] = f"{DEC22}T08:00:00Z"
        elif tamper == "body_time":
            for key in ("body", "normalized_row"):
                body = json.loads(meta[key]) if key == "body" else meta[key]
                body["available_time"] = f"{DEC22}T08:00:00Z"
                meta[key] = json.dumps(body) if key == "body" else body
        elif tamper == "pit_missing":
            del meta["pit"]
        else:
            meta["pit"]["validated"] = False

    _rewrite_stored_components(root, restate)
    res = _judge(root, store, "2330", now=early)

    assert (res.outcome, res.reason) == ("pending_official", "component_unit_or_amount_unsupported")
    assert read_reconciled_rows(store, "2330", DEC22) == []
