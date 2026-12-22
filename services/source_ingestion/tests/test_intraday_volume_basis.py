"""Tests for closing_report_provisional volume basis & one-time re-judgement
(INTRADAY-VOLUME-CLOSING-REPORT-BASIS-20261222, operator decision 2026-12-22).
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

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
    meta: dict[str, Any] = {
        "normalized_row": norm_row,
        "available_time": avail,
        "collector_close": {
            "provisional": True,
            "official": False,
            "collector_source_id": sid,
            "exchange_endpoint": ep,
            "bundle_sha256": bundle_sha or (TWSE_BUNDLE_SHA if is_twse else TPEX_BUNDLE_SHA),
            "trade_date": day,
        },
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
    now = datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc)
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
                collector_capture_time=f"{day}T06:49:00Z",
                raw_text_body=f"RAW {sym} {day}",
            ))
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
            assert vb["closing_report_captured_at"] == f"{day}T06:49:00Z"
            assert vb["closing_report_available_at"] == f"{day}T06:49:00Z"
            assert vb["closing_report_ref"]["collector_source_id"] == "collector-tw-twse-price-history"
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
        _closing_report_line("2330", DEC21, exchange="TWSE", volume_shares=25_754_000),
        _closing_report_line("2330", DEC21, exchange="TWSE", volume_shares=25_999_000, bundle_sha="c" * 64),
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
    rejudge_clock = datetime(2026, 12, 22, 15, 0, tzinfo=timezone.utc)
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
            all_lines.append(_closing_report_line(sym, day, volume_shares=min_vol))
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
    run_clock = datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc)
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

    _write_jsonl(off_root, DEC21, [_closing_report_line("2330", DEC21, volume_shares=25_754_000)])
    _write_jsonl(off_root, DEC22, [_closing_report_line("2330", DEC22, volume_shares=27_000_000)])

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
        },
        market_claims=("TWSE",),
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
