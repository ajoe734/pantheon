"""Tests for DEV-FIX-69A8F96939B2BDAD: unified minute snapshot exchange identity.

Covers TWSE/TPEx projection via reconcile_day (run_files and daily_bars readers),
bare/alias/wrong-venue/unknown/conflicting read and write isolation, quarantine
withdrawal and refetch recovery, session/symbol withdrawal and delete_symbols,
legacy bare-key reload compatibility, journal/sqlite/dual parity, daily and other
frequency invariance, to_public_dict checks, and protocol witness compatibility.
"""

from __future__ import annotations

import fcntl
import importlib
from hashlib import sha256
import json
import os
import sqlite3
import sys
import threading
import time
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from services.source_ingestion.intraday_reconcile import (
    OfficialDaily,
    OfficialRow,
    ReconciliationResult,
    load_config,
    read_reconciled_rows,
    read_record,
    readmit_after_refetch,
    reconcile_day,
)
from services.source_ingestion.intraday_snapshot_projection import project_reconciled_minute_snapshots
from services.source_ingestion.requirement_state import (
    DAILY_SNAPSHOT_DATASET,
    MARKET_SNAPSHOT_CHECKSUM_ALGORITHM,
    MARKET_SNAPSHOT_COMPACT_MIN_BYTES,
    MARKET_SNAPSHOT_COMPACT_SCHEMA_VERSION,
    MARKET_SNAPSHOT_SCHEMA_VERSION,
    MINUTE_SNAPSHOT_DATASET,
    LatestMarketSnapshot,
    LatestMarketSnapshotStore,
    MarketSnapshotPoint,
    MarketSnapshotStateError,
    MarketSnapshotWriteBusy,
    _canonical_json,
    _checksum,
    market_snapshot_writer_samples,
)
from services.source_ingestion.tests.test_intraday_official_market_identity import (
    _write_daily_bars,
    _write_run_files,
)
from services.source_ingestion.tests.test_intraday_reconcile import (
    DAY,
    NOW,
    _bars,
    _line,
    _official,
    _quote,
    _store,
)
from services.source_ingestion.snapshot_current_store import SqliteSnapshotBackend, SnapshotWriteBusy
from services.source_ingestion.tests.test_latest_market_snapshot import _ingest_prices
from services.source_ingestion.tw_close_reconcile import taipei_date

CFG = load_config()
MODES = ("journal", "sqlite", "dual")


def _load_source_main(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Each simulated instance needs a fresh runtime, including same-path reopens.

    Importing main already constructs the store and mounts all routes. Reloading
    immediately would seed and open the same store twice before the first read.
    """
    monkeypatch.setenv("SOURCE_INGEST_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SOURCE_INGEST_MAX_RECORDS", "10")
    monkeypatch.setenv("SEARCH_INGEST_NOTIFY_URL", "")
    monkeypatch.setenv("PANTHEON_RUNTIME_JWT_SECRET", "source-test-secret")
    sys.modules.pop("services.source_ingestion.main", None)
    return importlib.import_module("services.source_ingestion.main")


@pytest.fixture(autouse=True)
def _close_sqlite_snapshot_backends(monkeypatch: pytest.MonkeyPatch):
    """Close SQLite snapshot backends created during each test to avoid EMFILE under ulimit -n 1024."""
    opened: list[SqliteSnapshotBackend] = []
    orig_init = SqliteSnapshotBackend.__init__

    def _tracking_init(self: SqliteSnapshotBackend, *args: Any, **kwargs: Any) -> None:
        orig_init(self, *args, **kwargs)
        opened.append(self)

    monkeypatch.setattr(SqliteSnapshotBackend, "__init__", _tracking_init)
    yield
    for thread in threading.enumerate():
        if thread.name == "snapshot-compat-export" and thread.is_alive():
            thread.join(timeout=5.0)
    for backend in opened:
        backend.close()


def _get(client: TestClient, symbol: str, frequency: str | None = "1m"):
    qs = f"symbol={symbol}" + (f"&frequency={frequency}" if frequency else "")
    return client.get(f"/api/source-ingest/snapshots/latest?{qs}")


def _body_without_symbol(payload: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in payload.items() if k != "symbol"}


def _official_with_market(
    symbol: str,
    *,
    market: str | None,
    day: str = DAY,
    c: float = 104.0,
    avail: str = "2026-11-10T06:30:00Z",
) -> OfficialRow:
    base = _official(symbol, day, c=c, avail=avail)
    return OfficialRow(
        symbol,
        base.date,
        base.open,
        base.high,
        base.low,
        base.close,
        base.volume,
        base.available_at,
        base.ref,
        market=market,
    )


def _minute_record(
    symbol: str,
    *,
    day: str = DAY,
    minute_utc: str = "01:01:00Z",
    close: float = 100.0,
    symbol_canonical: str | None = None,
    extra: dict[str, Any] | None = None,
) -> Any:
    norm: dict[str, Any] = {
        "dataset": MINUTE_SNAPSHOT_DATASET,
        "symbol": symbol,
        "close": close,
        "event_time": f"{day}T{minute_utc}",
    }
    if symbol_canonical is not None:
        norm["symbol_canonical"] = symbol_canonical
    if extra:
        norm.update(extra)
    return SimpleNamespace(
        source_id="finmind:TaiwanStockKBar",
        connector_id="tw-finmind-kbar-1m",
        content_ref=f"intraday-store://tw_price_1m/{day}/{symbol}?sha256={'a' * 64}",
        is_rejected=False,
        created_at=f"{day}T08:00:00Z",
        metadata={"normalized_row": norm, "dataset": MINUTE_SNAPSHOT_DATASET},
    )


def _legacy_bare_journal_line(
    bare: str = "2330",
    *,
    day: str = DAY,
    minute_utc: str = "05:31:00Z",
    close: float = 99.0,
    observed_at: str = "2026-11-10T08:00:00Z",
) -> str:
    snap = LatestMarketSnapshot(
        symbol=bare,
        points=(
            MarketSnapshotPoint(
                event_time=f"{day}T{minute_utc}",
                close=close,
                source_id="finmind:TaiwanStockKBar",
                connector_id="tw-finmind-kbar-1m",
                content_ref=f"intraday-store://tw_price_1m/{day}/{bare}?sha256={'0' * 64}",
                ingest_run_id="legacy-run",
            ),
        ),
        observed_at=observed_at,
        dataset=MINUTE_SNAPSHOT_DATASET,
    )
    state = snap.to_dict()
    return json.dumps(
        {"state": state, "checksum_algorithm": "sha256", "checksum": _checksum(state)},
        sort_keys=True,
        separators=(",", ":"),
    )


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("reader", ("run_files", "daily_bars"))
def test_reconcile_day_twse_and_tpex_unify_bare_and_valid_aliases_and_reject_wrong_market(
    tmp_path: Path, monkeypatch: Any, mode: str, reader: str
) -> None:
    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", mode)
    module = _load_source_main(monkeypatch, tmp_path / "svc")
    client = TestClient(module.app)
    snap = module.runtime.latest_market_snapshot_store
    istore = _store(tmp_path / "intraday")

    twse_rows = _bars("2330", DAY, close=104.0)
    tpex_rows = _bars("6488", DAY, close=108.0)
    istore.put_symbol_day("2330", DAY, twse_rows)
    istore.put_symbol_day("6488", DAY, tpex_rows)

    if reader == "run_files":
        off_root = _write_run_files(
            tmp_path / "off",
            [
                _line(_quote("2330.TWSE", close=104.0, high=110.0, low=95.0, open=100.0)),
                _line(_quote("6488.TWO", close=108.0, high=110.0, low=95.0, open=100.0)),
            ],
        )
    else:
        pytest.importorskip("pyarrow")
        off_root = _write_daily_bars(
            tmp_path / "off",
            [
                _quote("2330.TWSE", close=104.0, high=110.0, low=95.0, open=100.0),
                _quote("6488.TWO", close=108.0, high=110.0, low=95.0, open=100.0),
            ],
        )
    official = OfficialDaily.from_snapshot(off_root, reader=reader)

    report: dict[str, Any] = {}
    results = reconcile_day(
        istore,
        official,
        DAY,
        CFG,
        symbols=["2330", "6488"],
        clock=lambda: NOW,
        snapshot_store=snap,
        projection_report=report,
    )
    by_sym = {r.symbol: r for r in results}
    assert by_sym["2330"].outcome == "pass" and by_sym["2330"].official_market == "TWSE"
    assert by_sym["6488"].outcome == "pass" and by_sym["6488"].official_market == "TPEX"
    assert report["projected_symbol_days"] == 2
    assert report["updated_snapshot_count"] == 2
    # Single venue-qualified key per instrument (no bare key, no dual-write).
    assert snap.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TWSE", "6488.TPEX"]

    # Check TWSE: bare + valid TWSE aliases return identical series/time/lineage; TPEx misses.
    twse_base = _get(client, "2330")
    assert twse_base.status_code == 200, twse_base.text
    twse_body = twse_base.json()
    assert twse_body["closes"] == [r["close"] for r in twse_rows][-60:]
    assert twse_body["observed_at"] == by_sym["2330"].bar_availability_ts
    assert twse_body["lineage"]["connector_ids"] == ["tw-finmind-kbar-1m"]
    assert all(f"/{DAY}/2330?sha256=" in ref for ref in twse_body["lineage"]["content_refs"])
    for alias in ("2330.TWSE", "2330.TW"):
        resp = _get(client, alias)
        assert resp.status_code == 200, (mode, reader, alias, resp.text)
        assert resp.json()["symbol"] == alias
        assert _body_without_symbol(resp.json()) == _body_without_symbol(twse_body)
    for wrong in ("2330.TPEX", "2330.TWO"):
        assert _get(client, wrong).status_code == 404

    # Check TPEx: bare + valid TPEx aliases return identical series/time/lineage; TWSE misses.
    tpex_base = _get(client, "6488")
    assert tpex_base.status_code == 200, tpex_base.text
    tpex_body = tpex_base.json()
    assert tpex_body["closes"] == [r["close"] for r in tpex_rows][-60:]
    assert tpex_body["observed_at"] == by_sym["6488"].bar_availability_ts
    assert all(f"/{DAY}/6488?sha256=" in ref for ref in tpex_body["lineage"]["content_refs"])
    for alias in ("6488.TPEX", "6488.TWO"):
        resp = _get(client, alias)
        assert resp.status_code == 200, (mode, reader, alias, resp.text)
        assert resp.json()["symbol"] == alias
        assert _body_without_symbol(resp.json()) == _body_without_symbol(tpex_body)
    for wrong in ("6488.TWSE", "6488.TW"):
        assert _get(client, wrong).status_code == 404

    # Reload parity and zero dual mismatch.
    snap.reload()
    assert snap.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TWSE", "6488.TPEX"]
    assert _body_without_symbol(_get(client, "2330").json()) == _body_without_symbol(_get(client, "2330.TWSE").json())
    assert _body_without_symbol(_get(client, "6488").json()) == _body_without_symbol(_get(client, "6488.TWO").json())
    if mode == "dual":
        assert snap.snapshot_current_stats()["mismatch_count"] == 0


@pytest.mark.parametrize("mode", MODES)
def test_unknown_coarse_and_conflicting_identity_are_withheld_and_never_default_to_twse(
    tmp_path: Path, monkeypatch: Any, mode: str
) -> None:
    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", mode)
    module = _load_source_main(monkeypatch, tmp_path / "svc")
    client = TestClient(module.app)
    snap = module.runtime.latest_market_snapshot_store
    istore = _store(tmp_path / "intraday")

    for sym in ("2330", "2317", "2454", "6488"):
        istore.put_symbol_day(sym, DAY, _bars(sym, DAY))

    official = OfficialDaily(
        [
            _official_with_market("2330", market=None),  # bare, no market
            _official_with_market("2317", market="TW"),  # coarse TW only
            _official_with_market("2454.TWSE", market="TWSE"),
            _official_with_market("2454.TPEX", market="TPEX"),  # cross-market conflict
        ],
        [DAY],
    )
    report: dict[str, Any] = {}
    results = reconcile_day(
        istore,
        official,
        DAY,
        CFG,
        symbols=["2330", "2317", "2454"],
        clock=lambda: NOW,
        snapshot_store=snap,
        projection_report=report,
    )
    by_sym = {r.symbol: r for r in results}
    assert by_sym["2330"].outcome == "pass" and by_sym["2330"].official_market is None
    assert by_sym["2317"].outcome == "pass" and by_sym["2317"].official_market is None
    assert by_sym["2454"].outcome == "official_row_conflict" and by_sym["2454"].official_market is None
    assert report["projected_symbol_days"] == 0
    assert snap.live_symbols(MINUTE_SNAPSHOT_DATASET) == []
    assert {w["symbol"] for w in report["withheld"]} == {"2330", "2317"}
    for sym in ("2330", "2317", "2454"):
        for q in (sym, f"{sym}.TWSE", f"{sym}.TW", f"{sym}.TPEX", f"{sym}.TWO"):
            assert _get(client, q).status_code == 404

    # Direct contradictory symbol vs official_market passed to project_reconciled_minute_snapshots is withheld.
    bad_res = ReconciliationResult(symbol="6488.TPEX", session_date=DAY, outcome="pass", official_market="TWSE")
    bad_report = project_reconciled_minute_snapshots(snap, [bad_res], intraday_store=istore)
    assert bad_report["projected_symbol_days"] == 0
    assert bad_report["withheld"] == [{"symbol": "6488", "session_date": DAY, "reason": "unknown_official_market"}]

    # Direct store writes without proven .TWSE/.TPEX or with conflicting fields are rejected.
    rejected = [
        _minute_record("2330"),
        _minute_record("2330.TW"),
        _minute_record("6488.TWO"),
        _minute_record("2330.TWSE", symbol_canonical="2330.TPEX"),
        _minute_record("2330.TWSE", symbol_canonical="2317.TWSE"),
        _minute_record("2330.TPEX", symbol_canonical="2330.TW"),
    ]
    batch = snap.append_normalized_records(rejected, ingest_run_id="bad-keys", dataset=MINUTE_SNAPSHOT_DATASET)
    assert batch["accepted_record_count"] == 0
    assert batch["updated_snapshot_count"] == 0
    assert snap.live_symbols(MINUTE_SNAPSHOT_DATASET) == []


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(("bare", "venue", "wrong_venue"), [("2330", "TWSE", "TPEX"), ("6488", "TPEX", "TWSE")])
def test_quarantine_withdraw_and_refetch_recovery_across_modes(
    tmp_path: Path, monkeypatch: Any, mode: str, bare: str, venue: str, wrong_venue: str
) -> None:
    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", mode)
    module = _load_source_main(monkeypatch, tmp_path / "svc")
    client = TestClient(module.app)
    snap = module.runtime.latest_market_snapshot_store
    istore = _store(tmp_path / "intraday")
    good_bars = _bars(bare, DAY, close=104.0)
    istore.put_symbol_day(bare, DAY, good_bars)
    qualified = f"{bare}.{venue}"
    wrong_qualified = f"{bare}.{wrong_venue}"

    # 1. Clean pass -> published under single venue key.
    off_good = OfficialDaily([_official_with_market(qualified, market=venue, c=104.0)], [DAY])
    res1 = reconcile_day(istore, off_good, DAY, CFG, symbols=[bare], clock=lambda: NOW, snapshot_store=snap)
    assert res1[0].outcome == "pass" and res1[0].official_market == venue
    assert snap.live_symbols(MINUTE_SNAPSHOT_DATASET) == [qualified]
    assert _get(client, bare).status_code == 200
    assert _get(client, qualified).status_code == 200
    assert _get(client, wrong_qualified).status_code == 404

    # 2. Same day fails reconciliation -> withdrawn even when official row has no market.
    off_bad = OfficialDaily([_official_with_market(bare, market=None, c=150.0)], [DAY])
    report_fail: dict[str, Any] = {}
    res2 = reconcile_day(
        istore, off_bad, DAY, CFG, symbols=[bare], clock=lambda: NOW, snapshot_store=snap, projection_report=report_fail
    )
    assert res2[0].outcome == "fail" and res2[0].official_market is None
    assert report_fail["withdrawn"] == [{"symbol": bare, "session_date": DAY, "outcome": "fail"}]
    assert snap.live_symbols(MINUTE_SNAPSHOT_DATASET) == []
    assert _get(client, bare).status_code == 404
    assert _get(client, qualified).status_code == 404
    snap.reload()
    assert _get(client, bare).status_code == 404
    assert _get(client, qualified).status_code == 404

    # 3. Refetch recovery via readmit_after_refetch + projection restores venue-qualified snapshot.
    later = NOW + timedelta(hours=1)
    refetched = _bars(bare, DAY, close=104.0, fetched=f"{DAY}T09:30:00Z")
    r_res = readmit_after_refetch(istore, off_good, bare, DAY, refetched, CFG, clock=lambda: later)
    assert r_res.outcome == "pass" and r_res.official_market == venue
    report_recover = project_reconciled_minute_snapshots(snap, [r_res], intraday_store=istore)
    assert report_recover["projected_symbol_days"] == 1
    assert snap.live_symbols(MINUTE_SNAPSHOT_DATASET) == [qualified]
    assert _get(client, bare).status_code == 200
    assert _get(client, qualified).status_code == 200
    assert _get(client, wrong_qualified).status_code == 404
    assert _body_without_symbol(_get(client, bare).json()) == _body_without_symbol(_get(client, qualified).json())
    snap.reload()
    assert _get(client, bare).status_code == 200
    assert _get(client, qualified).status_code == 200
    if mode == "dual":
        assert snap.snapshot_current_stats()["mismatch_count"] == 0


@pytest.mark.parametrize("mode", MODES)
def test_withdraw_and_delete_symbols_and_ambiguous_dual_venue_fail_closed(
    tmp_path: Path, mode: str
) -> None:
    snap = LatestMarketSnapshotStore(tmp_path / "snap.jsonl", store_mode=mode, max_closes=400)
    day2 = "2026-11-11"
    snap.append_normalized_records(
        [
            _minute_record("2330.TWSE", day=DAY, minute_utc="05:31:00Z", close=100.0),
            _minute_record("2330.TWSE", day=day2, minute_utc="05:31:00Z", close=101.0),
            _minute_record("6488.TPEX", day=DAY, minute_utc="05:31:00Z", close=500.0),
        ],
        ingest_run_id="seed",
        observed_at="2026-11-11T08:00:00Z",
        dataset=MINUTE_SNAPSHOT_DATASET,
    )

    # Wrong venue withdrawal is a strict no-op.
    assert snap.withdraw_sessions("2330.TPEX", MINUTE_SNAPSHOT_DATASET, [DAY]) is False
    assert snap.withdraw_sessions("2330.TWO", MINUTE_SNAPSHOT_DATASET, [DAY]) is False
    assert snap.withdraw_symbols(["2330.TPEX"], dataset=MINUTE_SNAPSHOT_DATASET) == []
    assert snap.get("2330.TWSE", MINUTE_SNAPSHOT_DATASET) is not None

    # Bare session withdrawal removes DAY only and keeps day2.
    assert snap.withdraw_sessions("2330", MINUTE_SNAPSHOT_DATASET, [DAY]) is True
    kept = snap.get("2330", MINUTE_SNAPSHOT_DATASET)
    assert kept is not None and kept.symbol == "2330.TWSE" and kept.closes == (101.0,)

    # Alias session withdrawal removes day2 cleanly.
    assert snap.withdraw_sessions("2330.TW", MINUTE_SNAPSHOT_DATASET, [day2]) is True
    assert snap.get("2330", MINUTE_SNAPSHOT_DATASET) is None
    assert snap.get("2330.TWSE", MINUTE_SNAPSHOT_DATASET) is None

    # Bare withdraw_symbols removes proven TPEx entry.
    assert snap.withdraw_symbols(["6488"], dataset=MINUTE_SNAPSHOT_DATASET) == ["6488.TPEX"]
    assert snap.get("6488", MINUTE_SNAPSHOT_DATASET) is None

    # delete_symbols with bare code removes minute entry in all modes (including sqlite).
    snap.append_normalized_records(
        [_minute_record("2317.TWSE", day=DAY, minute_utc="05:31:00Z", close=200.0)],
        ingest_run_id="seed2",
        observed_at="2026-11-11T08:00:00Z",
        dataset=MINUTE_SNAPSHOT_DATASET,
    )
    assert snap.delete_symbols(["2317"], reason="delisted") == ["2317.TWSE"]
    assert snap.get("2317", MINUTE_SNAPSHOT_DATASET) is None

    # Ambiguous store containing both 2330.TWSE and 2330.TPEX fails closed on bare read,
    # while explicit venue reads remain unambiguous.
    snap.append_normalized_records(
        [
            _minute_record("2330.TWSE", day=DAY, minute_utc="05:31:00Z", close=104.0),
            _minute_record("2330.TPEX", day=DAY, minute_utc="05:31:00Z", close=208.0),
        ],
        ingest_run_id="dual-venue",
        observed_at="2026-11-11T09:00:00Z",
        dataset=MINUTE_SNAPSHOT_DATASET,
    )
    assert snap.get("2330", MINUTE_SNAPSHOT_DATASET) is None
    assert snap.get("2330.TWSE", MINUTE_SNAPSHOT_DATASET).closes == (104.0,)
    assert snap.get("2330.TPEX", MINUTE_SNAPSHOT_DATASET).closes == (208.0,)
    snap.reload()
    assert snap.get("2330", MINUTE_SNAPSHOT_DATASET) is None
    if mode == "dual":
        assert snap.snapshot_current_stats()["mismatch_count"] == 0


@pytest.mark.parametrize("mode", MODES)
def test_legacy_bare_record_loads_but_is_never_guessed_as_exchange(
    tmp_path: Path, monkeypatch: Any, mode: str
) -> None:
    path = tmp_path / "svc" / "latest_market_snapshots.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_legacy_bare_journal_line("2330", close=99.0) + "\n", encoding="utf-8")

    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", mode)
    module = _load_source_main(monkeypatch, tmp_path / "svc")
    client = TestClient(module.app)
    snap = module.runtime.latest_market_snapshot_store

    # Legacy bare line stays readable on reload without crashing, never guessed or served.
    assert "2330" in snap.live_symbols(MINUTE_SNAPSHOT_DATASET)
    for q in ("2330", "2330.TWSE", "2330.TW", "2330.TPEX", "2330.TWO"):
        assert _get(client, q).status_code == 404

    # Once a proven TWSE snapshot is projected, bare and TWSE aliases serve only 2330.TWSE.
    istore = _store(tmp_path / "intraday")
    istore.put_symbol_day("2330", DAY, _bars("2330", DAY, close=104.0))
    off = OfficialDaily([_official_with_market("2330.TWSE", market="TWSE", c=104.0)], [DAY])
    res = reconcile_day(istore, off, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap)
    assert res[0].outcome == "pass" and res[0].official_market == "TWSE"
    assert _get(client, "2330").json()["closes"][-1] == 104.0
    assert _get(client, "2330.TWSE").json()["closes"][-1] == 104.0
    assert _get(client, "2330.TW").json()["closes"][-1] == 104.0
    assert _get(client, "2330.TPEX").status_code == 404

    # Bare withdrawal clears both the proven key and the legacy bare key.
    assert snap.withdraw_sessions("2330", MINUTE_SNAPSHOT_DATASET, [DAY]) is True
    assert snap.live_symbols(MINUTE_SNAPSHOT_DATASET) == []


@pytest.mark.parametrize("mode", MODES)
def test_exchange_correction_replaces_stale_venue_for_same_day_across_modes(
    tmp_path: Path, monkeypatch: Any, mode: str
) -> None:
    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", mode)
    module = _load_source_main(monkeypatch, tmp_path / "svc")
    client = TestClient(module.app)
    snap = module.runtime.latest_market_snapshot_store
    istore = _store(tmp_path / "intraday")

    rows = _bars("2330", DAY, close=104.0)
    istore.put_symbol_day("2330", DAY, rows)

    off_twse_root = _write_run_files(
        tmp_path / "off_twse",
        [_line(_quote("2330.TWSE", close=104.0, high=110.0, low=95.0, open=100.0))],
        day=DAY,
    )
    off_tpex_root = _write_run_files(
        tmp_path / "off_tpex",
        [_line(_quote("2330.TPEX", close=104.0, high=110.0, low=95.0, open=100.0))],
        day=DAY,
    )

    rep1: dict[str, Any] = {}
    res1 = reconcile_day(
        istore,
        OfficialDaily.from_snapshot(off_twse_root, reader="run_files"),
        DAY,
        CFG,
        symbols=["2330"],
        clock=lambda: NOW,
        snapshot_store=snap,
        projection_report=rep1,
    )
    assert [r.outcome for r in res1] == ["pass"] and res1[0].official_market == "TWSE"
    assert snap.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TWSE"]

    rep2: dict[str, Any] = {}
    res2 = reconcile_day(
        istore,
        OfficialDaily.from_snapshot(off_tpex_root, reader="run_files"),
        DAY,
        CFG,
        symbols=["2330"],
        clock=lambda: NOW + timedelta(minutes=5),
        snapshot_store=snap,
        projection_report=rep2,
    )
    assert [r.outcome for r in res2] == ["pass"] and res2[0].official_market == "TPEX"
    assert rep2["withdrawn"] == [{"symbol": "2330", "session_date": DAY, "outcome": "superseded_market"}]
    assert snap.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TPEX"]

    def _assert_state() -> None:
        assert snap.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TPEX"]
        bare_resp = _get(client, "2330")
        assert bare_resp.status_code == 200, (mode, bare_resp.text)
        bare_body = bare_resp.json()
        assert bare_body["closes"] == [r["close"] for r in rows][-60:]
        assert bare_body["observed_at"] == res2[0].bar_availability_ts
        assert all(f"/{DAY}/2330?sha256=" in ref for ref in bare_body["lineage"]["content_refs"])
        for alias in ("2330.TPEX", "2330.TWO"):
            resp = _get(client, alias)
            assert resp.status_code == 200, (mode, alias, resp.text)
            assert resp.json()["symbol"] == alias
            assert _body_without_symbol(resp.json()) == _body_without_symbol(bare_body)
        for stale in ("2330.TWSE", "2330.TW"):
            assert _get(client, stale).status_code == 404, (mode, stale)
        if mode == "dual":
            assert snap.snapshot_current_stats()["mismatch_count"] == 0

    _assert_state()
    snap.reload()
    _assert_state()


@pytest.mark.parametrize("mode", MODES)
def test_exchange_correction_preserves_other_dates_and_genuine_ambiguity_across_modes(
    tmp_path: Path, monkeypatch: Any, mode: str
) -> None:
    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", mode)
    module = _load_source_main(monkeypatch, tmp_path / "svc")
    client = TestClient(module.app)
    snap = module.runtime.latest_market_snapshot_store
    snap.max_closes = 600
    istore = _store(tmp_path / "intraday")

    day0 = "2026-11-09"
    istore.put_symbol_day("2330", day0, _bars("2330", day0, close=102.0))
    istore.put_symbol_day("2330", DAY, _bars("2330", DAY, close=104.0))

    off_twse_day0 = _write_run_files(
        tmp_path / "off_twse_d0",
        [_line(_quote("2330.TWSE", day=day0, close=102.0, high=110.0, low=95.0, open=100.0))],
        day=day0,
    )
    off_twse_day1 = _write_run_files(
        tmp_path / "off_twse_d1",
        [_line(_quote("2330.TWSE", day=DAY, close=104.0, high=110.0, low=95.0, open=100.0))],
        day=DAY,
    )
    off_tpex_day1 = _write_run_files(
        tmp_path / "off_tpex_d1",
        [_line(_quote("2330.TPEX", day=DAY, close=104.0, high=110.0, low=95.0, open=100.0))],
        day=DAY,
    )
    off_tpex_day0 = _write_run_files(
        tmp_path / "off_tpex_d0",
        [_line(_quote("2330.TPEX", day=day0, close=102.0, high=110.0, low=95.0, open=100.0))],
        day=day0,
    )

    reconcile_day(
        istore,
        OfficialDaily.from_snapshot(off_twse_day0, reader="run_files"),
        day0,
        CFG,
        symbols=["2330"],
        clock=lambda: NOW - timedelta(days=1),
        snapshot_store=snap,
    )
    reconcile_day(
        istore,
        OfficialDaily.from_snapshot(off_twse_day1, reader="run_files"),
        DAY,
        CFG,
        symbols=["2330"],
        clock=lambda: NOW,
        snapshot_store=snap,
    )
    assert snap.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TWSE"]

    # Correct only DAY to TPEX: TWSE retains day0, TPEX holds DAY, bare code is genuinely ambiguous.
    rep_fix1: dict[str, Any] = {}
    res_fix1 = reconcile_day(
        istore,
        OfficialDaily.from_snapshot(off_tpex_day1, reader="run_files"),
        DAY,
        CFG,
        symbols=["2330"],
        clock=lambda: NOW + timedelta(minutes=5),
        snapshot_store=snap,
        projection_report=rep_fix1,
    )
    assert [r.outcome for r in res_fix1] == ["pass"] and res_fix1[0].official_market == "TPEX"
    assert rep_fix1["withdrawn"] == [{"symbol": "2330", "session_date": DAY, "outcome": "superseded_market"}]

    def _assert_partial() -> None:
        assert snap.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TPEX", "2330.TWSE"]
        assert _get(client, "2330").status_code == 404
        twse_resp = _get(client, "2330.TWSE")
        assert twse_resp.status_code == 200, twse_resp.text
        assert twse_resp.json()["event_time"] == "2026-11-09T05:31:00Z"
        assert twse_resp.json()["closes"][-1] == 102.0
        for alias in ("2330.TPEX", "2330.TWO"):
            tpex_resp = _get(client, alias)
            assert tpex_resp.status_code == 200, (mode, alias, tpex_resp.text)
            assert tpex_resp.json()["event_time"] == "2026-11-10T05:31:00Z"
            assert tpex_resp.json()["closes"][-1] == 104.0
        if mode == "dual":
            assert snap.snapshot_current_stats()["mismatch_count"] == 0

    _assert_partial()
    snap.reload()
    _assert_partial()

    # Correct day0 as well: stale TWSE key disappears completely and bare code resolves to TPEX.
    rep_fix0: dict[str, Any] = {}
    res_fix0 = reconcile_day(
        istore,
        OfficialDaily.from_snapshot(off_tpex_day0, reader="run_files"),
        day0,
        CFG,
        symbols=["2330"],
        clock=lambda: NOW + timedelta(minutes=10),
        snapshot_store=snap,
        projection_report=rep_fix0,
    )
    assert [r.outcome for r in res_fix0] == ["pass"] and res_fix0[0].official_market == "TPEX"
    assert rep_fix0["withdrawn"] == [{"symbol": "2330", "session_date": day0, "outcome": "superseded_market"}]

    def _assert_final() -> None:
        assert snap.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TPEX"]
        assert _get(client, "2330.TWSE").status_code == 404
        assert _get(client, "2330").status_code == 200
        assert _get(client, "2330.TPEX").status_code == 200
        if mode == "dual":
            assert snap.snapshot_current_stats()["mismatch_count"] == 0

    _assert_final()
    snap.reload()
    _assert_final()


def test_project_reconciled_minute_snapshots_withholds_same_batch_conflicting_markets(tmp_path: Path) -> None:
    istore = _store(tmp_path / "intraday")
    snap = LatestMarketSnapshotStore(tmp_path / "snap.jsonl", max_closes=400)
    istore.put_symbol_day("2330.TWSE", DAY, _bars("2330.TWSE", DAY))
    istore.put_symbol_day("2330.TPEX", DAY, _bars("2330.TPEX", DAY))
    off_twse = OfficialDaily([_official_with_market("2330.TWSE", market="TWSE")], [DAY])
    off_tpex = OfficialDaily([_official_with_market("2330.TPEX", market="TPEX")], [DAY])
    res_twse = reconcile_day(istore, off_twse, DAY, CFG, symbols=["2330.TWSE"], clock=lambda: NOW)
    res_tpex = reconcile_day(istore, off_tpex, DAY, CFG, symbols=["2330.TPEX"], clock=lambda: NOW)
    assert [r.outcome for r in res_twse] == ["pass"] and res_twse[0].official_market == "TWSE"
    assert [r.outcome for r in res_tpex] == ["pass"] and res_tpex[0].official_market == "TPEX"
    report = project_reconciled_minute_snapshots(snap, [res_twse[0], res_tpex[0]], intraday_store=istore)
    assert report["projected_symbol_days"] == 0
    assert report["updated_snapshot_count"] == 0
    assert all(w["reason"] == "conflicting_official_market" for w in report["withheld"])
    assert snap.live_symbols(MINUTE_SNAPSHOT_DATASET) == []


@pytest.mark.parametrize("mode", MODES)
def test_minute_point_from_record_rejects_contradictory_explicit_exchange_markets_across_modes(
    tmp_path: Path, monkeypatch: Any, mode: str
) -> None:
    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", mode)
    module = _load_source_main(monkeypatch, tmp_path / "svc")
    client = TestClient(module.app)
    snap = module.runtime.latest_market_snapshot_store

    bad_records = [
        _minute_record("6488.TPEX", extra={"market": "TWSE"}),
        _minute_record("6488.TPEX", extra={"market": "TSE"}),
        _minute_record("6488.TPEX", extra={"market": ".TWSE"}),
        _minute_record("6488.TPEX", extra={"market": "TAIFEX"}),
        _minute_record("2330.TWSE", extra={"market": "TPEX"}),
        _minute_record("2330.TWSE", extra={"market": "TWO"}),
        _minute_record("2330.TWSE", extra={"market": "OTC"}),
        _minute_record("2330.TWSE", extra={"market": "TPEx"}),
        _minute_record("2330.TWSE", extra={"market": ".TWO"}),
        _minute_record("2330.TWSE", extra={"market": "TAIFEX"}),
    ]
    meta_conflict = _minute_record("6488.TPEX")
    meta_conflict.metadata["market"] = "TWSE"
    bad_records.append(meta_conflict)

    row_meta_conflict = _minute_record("6488.TPEX", extra={"market": "TPEX"})
    row_meta_conflict.metadata["market"] = "TWSE"
    bad_records.append(row_meta_conflict)

    batch = snap.append_normalized_records(bad_records, ingest_run_id="bad-exch", dataset=MINUTE_SNAPSHOT_DATASET)
    assert batch["accepted_record_count"] == 0
    assert batch["updated_snapshot_count"] == 0

    for kw in (
        {"default_market": "TWSE"},
        {"connector": SimpleNamespace(metadata={"market": "TWSE"})},
        {"record_context": [("rc-1", "TWSE")]},
    ):
        res = snap.append_normalized_records(
            [_minute_record("6488.TPEX")],
            ingest_run_id="bad-ctx",
            dataset=MINUTE_SNAPSHOT_DATASET,
            **kw,
        )
        assert res["accepted_record_count"] == 0, kw
        assert res["updated_snapshot_count"] == 0, kw

    def _assert_empty() -> None:
        assert snap.live_symbols(MINUTE_SNAPSHOT_DATASET) == []
        for q in ("6488", "6488.TPEX", "6488.TWSE", "2330", "2330.TWSE", "2330.TPEX"):
            assert _get(client, q).status_code == 404, (mode, q)

    _assert_empty()
    snap.reload()
    _assert_empty()

    # Defense-in-depth on direct LatestMarketSnapshot construction.
    with pytest.raises(MarketSnapshotStateError, match="contradicts symbol venue"):
        LatestMarketSnapshot(
            symbol="6488.TPEX",
            points=(
                MarketSnapshotPoint(
                    event_time=f"{DAY}T05:31:00Z",
                    close=500.0,
                    source_id="finmind:TaiwanStockKBar",
                    connector_id="tw-finmind-kbar-1m",
                    content_ref=f"intraday-store://tw_price_1m/{DAY}/6488?sha256={'a' * 64}",
                    ingest_run_id="r1",
                ),
            ),
            observed_at="2026-11-10T08:00:00Z",
            market="TWSE",
            dataset=MINUTE_SNAPSHOT_DATASET,
        )

    # Positive controls: matching explicit exchange and coarse 'TW' remain accepted.
    good = [
        _minute_record("6488.TPEX", minute_utc="01:01:00Z", close=500.0, extra={"market": "TPEX"}),
        _minute_record("6488.TPEX", minute_utc="01:02:00Z", close=501.0, extra={"market": "TW"}),
        _minute_record("2330.TWSE", minute_utc="01:01:00Z", close=104.0, extra={"market": "TWSE"}),
    ]
    pos_batch = snap.append_normalized_records(
        good,
        ingest_run_id="good-exch",
        default_market="TW",
        dataset=MINUTE_SNAPSHOT_DATASET,
    )
    assert pos_batch["accepted_record_count"] == 3
    assert pos_batch["updated_snapshot_count"] == 2

    def _assert_good() -> None:
        assert snap.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TWSE", "6488.TPEX"]
        assert _get(client, "6488").status_code == 200
        assert _get(client, "6488").json()["closes"] == [500.0, 501.0]
        assert _get(client, "6488.TPEX").status_code == 200
        assert _get(client, "6488.TWO").status_code == 200
        assert _get(client, "6488.TWSE").status_code == 404
        assert _get(client, "2330").status_code == 200
        assert _get(client, "2330").json()["closes"] == [104.0]
        assert _get(client, "2330.TWSE").status_code == 200
        assert _get(client, "2330.TW").status_code == 200
        assert _get(client, "2330.TPEX").status_code == 404
        if mode == "dual":
            assert snap.snapshot_current_stats()["mismatch_count"] == 0

    _assert_good()
    snap.reload()
    _assert_good()


def test_to_public_dict_and_daily_other_frequencies_unchanged(tmp_path: Path, monkeypatch: Any) -> None:
    snap_twse = LatestMarketSnapshot(
        symbol="2330.TWSE",
        points=(
            MarketSnapshotPoint(
                event_time=f"{DAY}T05:31:00Z",
                close=104.0,
                source_id="finmind:TaiwanStockKBar",
                connector_id="tw-finmind-kbar-1m",
                content_ref=f"intraday-store://tw_price_1m/{DAY}/2330?sha256={'a' * 64}",
                ingest_run_id="r1",
                market="TW",
            ),
        ),
        observed_at="2026-11-10T08:00:00Z",
        dataset=MINUTE_SNAPSHOT_DATASET,
    )
    assert snap_twse.to_public_dict(requested_symbol="2330")["symbol"] == "2330"
    assert snap_twse.to_public_dict(requested_symbol="2330.TW")["symbol"] == "2330.TW"
    assert snap_twse.to_public_dict(requested_symbol="2330.TWSE")["symbol"] == "2330.TWSE"
    for bad in ("2330.TPEX", "2330.TWO", "2330.UNKNOWN", "2330.TAIFEX", "2317", "2317.TWSE"):
        with pytest.raises(MarketSnapshotStateError):
            snap_twse.to_public_dict(requested_symbol=bad)

    # Legacy unverified minute snapshots (market=None or unsupported suffix) fail closed even on exact match.
    for legacy_sym, probes in (
        ("2317.TWSE", ("2317", "2317.TW", "2317.TWSE", "2317.TPEX")),
        ("2330", ("2330", "2330.TWSE", "2330.TW", "2330.TPEX", "2330.TWO")),
        ("2603.TW", ("2603", "2603.TW", "2603.TWSE")),
        ("6488.UNKNOWN", ("6488", "6488.UNKNOWN", "6488.TPEX")),
        ("2454.TAIFEX", ("2454", "2454.TAIFEX", "2454.TWSE")),
    ):
        legacy_snap = LatestMarketSnapshot(
            symbol=legacy_sym,
            points=(
                MarketSnapshotPoint(
                    event_time=f"{DAY}T05:31:00Z",
                    close=104.0,
                    source_id="finmind:TaiwanStockKBar",
                    connector_id="tw-finmind-kbar-1m",
                    content_ref=f"intraday-store://tw_price_1m/{DAY}/{legacy_sym}?sha256={'a' * 64}",
                    ingest_run_id="r-legacy",
                ),
            ),
            observed_at="2026-11-10T08:00:00Z",
            dataset=MINUTE_SNAPSHOT_DATASET,
        )
        for req in probes:
            with pytest.raises(MarketSnapshotStateError):
                legacy_snap.to_public_dict(requested_symbol=req)

    # Daily snapshot keeps exact alias semantics (bare code does NOT match 2330.TWSE).
    snap_daily = LatestMarketSnapshot(
        symbol="2330.TWSE",
        points=(
            MarketSnapshotPoint(
                event_time=f"{DAY}T06:30:00Z",
                close=104.0,
                source_id="twse:official",
                connector_id="tw-twse-tpex-official-market",
                content_ref=f"tw-official://tw_price_daily/TWSE/2330/{DAY}",
                ingest_run_id="r-d",
            ),
        ),
        observed_at="2026-11-10T08:00:00Z",
        dataset=DAILY_SNAPSHOT_DATASET,
    )
    assert snap_daily.to_public_dict(requested_symbol="2330.TW")["symbol"] == "2330.TW"
    with pytest.raises(MarketSnapshotStateError):
        snap_daily.to_public_dict(requested_symbol="2330")

    # API routes for 1d and derived/unsupported frequencies remain unchanged.
    module = _load_source_main(monkeypatch, tmp_path / "svc")
    client = TestClient(module.app)
    _ingest_prices(client)
    daily_before = client.get("/api/source-ingest/snapshots/latest?symbol=AAPL.US").content
    istore = _store(tmp_path / "intraday")
    istore.put_symbol_day("2330", DAY, _bars("2330", DAY))
    reconcile_day(
        istore,
        OfficialDaily([_official_with_market("2330.TWSE", market="TWSE")], [DAY]),
        DAY,
        CFG,
        symbols=["2330"],
        clock=lambda: NOW,
        snapshot_store=module.runtime.latest_market_snapshot_store,
    )
    assert client.get("/api/source-ingest/snapshots/latest?symbol=AAPL.US").content == daily_before
    assert _get(client, "2330", None).status_code == 404
    assert _get(client, "2330", "1d").status_code == 404
    for freq in ("5m", "15m", "30m", "60m"):
        assert _get(client, "2330", freq).status_code == 404
        assert _get(client, "2330", freq).json()["detail"]["code"] == "not_stored_derive_on_read"
    assert _get(client, "2330", "2m").status_code == 422


def test_protocol_witness_samples_remain_valid() -> None:
    samples = market_snapshot_writer_samples()
    assert "tw_price_1m" in samples and "tw_price_1m_withdrawal" in samples
    assert "2330.TWSE" in samples["tw_price_1m"]


def _bars_with_penultimate_close(symbol: str, day: str = DAY, *, penultimate: float, last: float = 104.0):
    rows = _bars(symbol, day, close=last)
    rows[-2]["close"] = penultimate
    return rows


def _crafted_contradictory_v1_state(
    *,
    symbol: str = "2330.TWSE",
    point_market: str = "TPEX",
    snapshot_market: str | None = None,
    day: str = DAY,
) -> dict[str, Any]:
    point = MarketSnapshotPoint(
        event_time=f"{day}T05:31:00Z",
        close=104.0,
        source_id="finmind:TaiwanStockKBar",
        connector_id="tw-finmind-kbar-1m",
        content_ref=f"intraday-store://tw_price_1m/{day}/{symbol}?sha256={'a' * 64}",
        ingest_run_id="r-crafted",
        market=point_market,
    )
    lineage = {
        "source_ids": [point.source_id],
        "connector_ids": [point.connector_id],
        "content_refs": [point.content_ref],
        "ingest_run_ids": [point.ingest_run_id],
    }
    canonical: dict[str, Any] = {
        "schema_version": MARKET_SNAPSHOT_SCHEMA_VERSION,
        "symbol": symbol,
        "event_time": point.event_time,
        "closes": [point.close],
        "lineage": lineage,
        "points": [point.to_dict()],
    }
    if snapshot_market is not None:
        canonical["market"] = snapshot_market
    canonical["dataset"] = MINUTE_SNAPSHOT_DATASET
    snapshot_id = f"mss-{sha256(_canonical_json(canonical).encode('utf-8')).hexdigest()[:24]}"
    state: dict[str, Any] = {
        "schema_version": MARKET_SNAPSHOT_SCHEMA_VERSION,
        "snapshot_id": snapshot_id,
        "symbol": symbol,
        "event_time": point.event_time,
        "observed_at": f"{day}T09:00:00Z",
        "closes": [point.close],
        "lineage": lineage,
        "points": [point.to_dict()],
        "dataset": MINUTE_SNAPSHOT_DATASET,
    }
    if snapshot_market is not None:
        state["market"] = snapshot_market
    return state


def _crafted_contradictory_v2_state(
    *,
    symbol: str = "2330.TWSE",
    point_market: str = "TPEX",
    snapshot_market: str | None = None,
    day: str = DAY,
) -> dict[str, Any]:
    state: dict[str, Any] = {
        "schema_version": MARKET_SNAPSHOT_COMPACT_SCHEMA_VERSION,
        "symbol": symbol,
        "observed_at": f"{day}T09:00:00Z",
        "sources": ["finmind:TaiwanStockKBar"],
        "connectors": ["tw-finmind-kbar-1m"],
        "runs": ["r-crafted"],
        "markets": [point_market],
        "points": [
            [
                f"{day}T05:31:00Z",
                104.0,
                0,
                0,
                f"intraday-store://tw_price_1m/{day}/{symbol}?sha256={'a' * 64}",
                0,
                0,
            ]
        ],
        "dataset": MINUTE_SNAPSHOT_DATASET,
    }
    if snapshot_market is not None:
        state["market"] = snapshot_market
    return state


def _journal_line_for_state(state: dict[str, Any]) -> str:
    return json.dumps(
        {
            "state": state,
            "checksum_algorithm": MARKET_SNAPSHOT_CHECKSUM_ALGORITHM,
            "checksum": _checksum(state),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


@pytest.mark.parametrize("mode", MODES)
def test_suffixed_shard_projects_exact_source_without_bare_fallback_across_modes(
    tmp_path: Path, monkeypatch: Any, mode: str
) -> None:
    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", mode)
    module = _load_source_main(monkeypatch, tmp_path / "svc")
    client = TestClient(module.app)
    snap = module.runtime.latest_market_snapshot_store
    istore = _store(tmp_path / "intraday")

    bars = _bars_with_penultimate_close("2330.TWSE", DAY, penultimate=102.0, last=104.0)
    istore.put_symbol_day("2330.TWSE", DAY, bars)
    assert not istore.shard_path("2330", DAY).exists()

    off = OfficialDaily([_official_with_market("2330.TWSE", market="TWSE")], [DAY])
    report: dict[str, Any] = {}
    results = reconcile_day(
        istore,
        off,
        DAY,
        CFG,
        symbols=["2330.TWSE"],
        clock=lambda: NOW,
        snapshot_store=snap,
        projection_report=report,
    )
    assert [r.outcome for r in results] == ["pass"]
    assert results[0].official_market == "TWSE"
    assert len(read_reconciled_rows(istore, "2330.TWSE", DAY)) == 271
    assert report["projected_symbol_days"] == 1
    assert report["updated_snapshot_count"] == 1

    expected_sha = results[0].source_refs["minute"]["shard_sha256"]
    expected_ref = f"intraday-store://tw_price_1m/{DAY}/2330.TWSE?sha256={expected_sha}"

    def _assert_served() -> None:
        assert snap.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TWSE"]
        base_resp = _get(client, "2330")
        assert base_resp.status_code == 200, (mode, base_resp.text)
        base_body = base_resp.json()
        assert base_body["closes"][-2] == 102.0
        assert base_body["closes"][-1] == 104.0
        assert base_body["observed_at"] == results[0].bar_availability_ts
        assert base_body["lineage"]["content_refs"] == [expected_ref]
        for alias in ("2330.TWSE", "2330.TW"):
            alias_resp = _get(client, alias)
            assert alias_resp.status_code == 200, (mode, alias, alias_resp.text)
            alias_body = alias_resp.json()
            assert alias_body["symbol"] == alias
            assert _body_without_symbol(alias_body) == _body_without_symbol(base_body)
        for bad in ("2330.TPEX", "2330.TWO"):
            assert _get(client, bad).status_code == 404, (mode, bad)
        if mode == "dual":
            assert snap.snapshot_current_stats()["mismatch_count"] == 0

    _assert_served()
    snap.reload()
    _assert_served()


@pytest.mark.parametrize("mode", MODES)
def test_coexisting_bare_shard_never_cross_contaminates_suffixed_projection_across_modes(
    tmp_path: Path, monkeypatch: Any, mode: str
) -> None:
    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", mode)
    module = _load_source_main(monkeypatch, tmp_path / "svc")
    client = TestClient(module.app)
    snap = module.runtime.latest_market_snapshot_store
    istore = _store(tmp_path / "intraday")

    # Separate bare shard (penultimate close 100.5) reconciled earlier without snapshot projection.
    bare_bars = _bars("2330", DAY, close=104.0)
    assert bare_bars[-2]["close"] == 100.5
    istore.put_symbol_day("2330", DAY, bare_bars)
    off = OfficialDaily([_official_with_market("2330.TWSE", market="TWSE")], [DAY])
    res_bare = reconcile_day(
        istore,
        off,
        DAY,
        CFG,
        symbols=["2330"],
        clock=lambda: NOW - timedelta(minutes=10),
    )
    assert [r.outcome for r in res_bare] == ["pass"]

    # Suffixed shard (penultimate close 102.0) reconciled now with snapshot projection.
    twse_bars = _bars_with_penultimate_close("2330.TWSE", DAY, penultimate=102.0, last=104.0)
    istore.put_symbol_day("2330.TWSE", DAY, twse_bars)
    res_twse = reconcile_day(
        istore,
        off,
        DAY,
        CFG,
        symbols=["2330.TWSE"],
        clock=lambda: NOW,
        snapshot_store=snap,
    )
    assert [r.outcome for r in res_twse] == ["pass"]
    assert res_twse[0].official_market == "TWSE"

    bare_sha = res_bare[0].source_refs["minute"]["shard_sha256"]
    twse_sha = res_twse[0].source_refs["minute"]["shard_sha256"]
    assert bare_sha != twse_sha
    assert res_twse[0].bar_availability_ts != res_bare[0].bar_availability_ts
    expected_ref = f"intraday-store://tw_price_1m/{DAY}/2330.TWSE?sha256={twse_sha}"

    def _assert_same_source() -> None:
        assert snap.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TWSE"]
        for alias in ("2330", "2330.TWSE", "2330.TW"):
            resp = _get(client, alias)
            assert resp.status_code == 200, (mode, alias, resp.text)
            body = resp.json()
            assert body["closes"][-2] == 102.0
            assert body["closes"][-1] == 104.0
            assert body["observed_at"] == res_twse[0].bar_availability_ts
            assert body["lineage"]["content_refs"] == [expected_ref]
        if mode == "dual":
            assert snap.snapshot_current_stats()["mismatch_count"] == 0

    _assert_same_source()
    snap.reload()
    _assert_same_source()

    # Tampering the 2330.TWSE shard must withhold and withdraw without falling back to bare 2330.
    shard_twse = istore.shard_path("2330.TWSE", DAY)
    shard_twse.write_bytes(shard_twse.read_bytes() + b"x")
    assert len(read_reconciled_rows(istore, "2330", DAY)) == 271
    report = project_reconciled_minute_snapshots(snap, res_twse, intraday_store=istore)
    assert report["projected_symbol_days"] == 0
    assert report["withheld"] == [{"symbol": "2330.TWSE", "session_date": DAY}]

    def _assert_withdrawn() -> None:
        assert snap.live_symbols(MINUTE_SNAPSHOT_DATASET) == []
        for alias in ("2330", "2330.TWSE", "2330.TW"):
            assert _get(client, alias).status_code == 404, (mode, alias)
        if mode == "dual":
            assert snap.snapshot_current_stats()["mismatch_count"] == 0

    _assert_withdrawn()
    snap.reload()
    _assert_withdrawn()


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("encoding", ("v1", "v2"))
def test_contradictory_point_market_rejected_roundtrip_and_reload_across_modes(
    tmp_path: Path, mode: str, encoding: str
) -> None:
    # Direct construction rejections across snapshot market variants and both venues.
    for sym, bad_point_market, snap_market in (
        ("2330.TWSE", "TPEX", None),
        ("2330.TWSE", "TPEX", "TW"),
        ("2330.TWSE", "TPEX", "TWSE"),
        ("6488.TPEX", "TWSE", None),
        ("6488.TPEX", "TAIFEX", "TW"),
    ):
        with pytest.raises(MarketSnapshotStateError, match="contradicts"):
            LatestMarketSnapshot(
                symbol=sym,
                points=(
                    MarketSnapshotPoint(
                        event_time=f"{DAY}T05:31:00Z",
                        close=104.0,
                        source_id="finmind:TaiwanStockKBar",
                        connector_id="tw-finmind-kbar-1m",
                        content_ref=f"intraday-store://tw_price_1m/{DAY}/{sym}?sha256={'a' * 64}",
                        ingest_run_id="r-bad",
                        market=bad_point_market,
                    ),
                ),
                observed_at=f"{DAY}T09:00:00Z",
                market=snap_market,
                dataset=MINUTE_SNAPSHOT_DATASET,
            )

    # Crafted valid-checksum v1/v2 payloads must fail roundtrip and reload without serving TPEX point.
    if encoding == "v1":
        state = _crafted_contradictory_v1_state(symbol="2330.TWSE", point_market="TPEX", snapshot_market=None)
        with pytest.raises(MarketSnapshotStateError, match="contradicts symbol venue"):
            LatestMarketSnapshot.from_dict(state)
    else:
        state = _crafted_contradictory_v2_state(symbol="2330.TWSE", point_market="TPEX", snapshot_market=None)
        with pytest.raises(MarketSnapshotStateError, match="contradicts symbol venue"):
            LatestMarketSnapshot.from_compact_dict(state)

    bad_path = tmp_path / f"bad-{mode}-{encoding}.jsonl"
    bad_path.write_text(_journal_line_for_state(state) + "\n", encoding="utf-8")
    with pytest.raises(MarketSnapshotStateError, match="contradicts symbol venue"):
        LatestMarketSnapshotStore(bad_path, store_mode=mode)

    if mode != "sqlite":
        clean_path = tmp_path / f"reload-{mode}-{encoding}.jsonl"
        store = LatestMarketSnapshotStore(clean_path, store_mode=mode)
        store.append_normalized_records(
            [_minute_record("2330.TWSE", extra={"market": "TWSE"})],
            ingest_run_id="r-good",
            dataset=MINUTE_SNAPSHOT_DATASET,
        )
        assert store.get("2330.TWSE", MINUTE_SNAPSHOT_DATASET) is not None
        with clean_path.open("a", encoding="utf-8") as handle:
            handle.write(_journal_line_for_state(state) + "\n")
        with pytest.raises(MarketSnapshotStateError, match="contradicts symbol venue"):
            store.reload()
        assert store._latest_by_symbol == {}
        if mode == "journal":
            assert store.get("2330", MINUTE_SNAPSHOT_DATASET) is None
            assert store.get("2330.TWSE", MINUTE_SNAPSHOT_DATASET) is None
        else:
            # Dual mode serves from SQLite which was never resynced with the rejected journal line;
            # the crafted TPEX point must never appear and journal/SQLite mismatch is counted.
            for lookup in ("2330", "2330.TWSE"):
                served = store.get(lookup, MINUTE_SNAPSHOT_DATASET)
                assert served is not None
                assert all(pt.ingest_run_id == "r-good" for pt in served.points)
                assert all(pt.close == 100.0 for pt in served.points)
            assert store.snapshot_current_stats()["mismatch_count"] >= 1
            # Re-opening the store against the corrupted journal fails closed.
            with pytest.raises(MarketSnapshotStateError, match="contradicts symbol venue"):
                LatestMarketSnapshotStore(clean_path, store_mode=mode)

    # Positive controls: matching explicit exchange and coarse 'TW' roundtrip cleanly in v1 and v2.
    for ok_market in ("TWSE", "TW"):
        ok_snap = LatestMarketSnapshot(
            symbol="2330.TWSE",
            points=(
                MarketSnapshotPoint(
                    event_time=f"{DAY}T05:31:00Z",
                    close=104.0,
                    source_id="finmind:TaiwanStockKBar",
                    connector_id="tw-finmind-kbar-1m",
                    content_ref=f"intraday-store://tw_price_1m/{DAY}/2330.TWSE?sha256={'a' * 64}",
                    ingest_run_id="r-ok",
                    market=ok_market,
                ),
            ),
            observed_at=f"{DAY}T09:00:00Z",
            dataset=MINUTE_SNAPSHOT_DATASET,
        )
        assert LatestMarketSnapshot.from_dict(ok_snap.to_dict()) == ok_snap
        assert LatestMarketSnapshot.from_compact_dict(ok_snap.to_compact_dict()) == ok_snap


@pytest.mark.parametrize("mode", MODES)
def test_mixed_market_parameters_reject_conflicts_and_accept_compatible_across_modes(
    tmp_path: Path, monkeypatch: Any, mode: str
) -> None:
    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", mode)
    module = _load_source_main(monkeypatch, tmp_path / "svc")
    client = TestClient(module.app)
    snap = module.runtime.latest_market_snapshot_store

    rejected_cases = (
        {"default_market": "TW", "connector": SimpleNamespace(metadata={"market": "TWSE"})},
        {"default_market": "TPEX", "connector": SimpleNamespace(metadata={"market": "TWSE"})},
        {"default_market": "TWSE", "connector": SimpleNamespace(metadata={"market": "TPEX"})},
        {"record_context": [("rc-1", "TW")], "connector": SimpleNamespace(metadata={"market": "TWSE"})},
        {"record_context": [("rc-1", "TPEX")], "default_market": "TWSE"},
        {"record_context": [("rc-1", None)], "connector": SimpleNamespace(metadata={"market": "TWSE"})},
    )
    for kw in rejected_cases:
        batch = snap.append_normalized_records(
            [_minute_record("6488.TPEX")],
            ingest_run_id="mix-bad",
            dataset=MINUTE_SNAPSHOT_DATASET,
            **kw,
        )
        assert batch["accepted_record_count"] == 0, (mode, kw)
        assert batch["updated_snapshot_count"] == 0, (mode, kw)

    def _assert_rejected() -> None:
        assert snap.live_symbols(MINUTE_SNAPSHOT_DATASET) == []
        for q in ("6488", "6488.TPEX", "6488.TWO", "6488.TWSE"):
            assert _get(client, q).status_code == 404, (mode, q)
        if mode == "dual":
            assert snap.snapshot_current_stats()["mismatch_count"] == 0

    _assert_rejected()
    snap.reload()
    _assert_rejected()

    # Compatible mixed parameters succeed.
    compat_1 = snap.append_normalized_records(
        [_minute_record("6488.TPEX", minute_utc="01:01:00Z", close=500.0)],
        ingest_run_id="mix-ok-1",
        default_market="TW",
        connector=SimpleNamespace(metadata={"market": "TPEX"}),
        dataset=MINUTE_SNAPSHOT_DATASET,
    )
    assert compat_1["accepted_record_count"] == 1
    assert compat_1["updated_snapshot_count"] == 1

    compat_2 = snap.append_normalized_records(
        [_minute_record("6488.TPEX", minute_utc="01:02:00Z", close=501.0)],
        ingest_run_id="mix-ok-2",
        record_context=[("rc-1", "TW")],
        default_market="TW",
        connector=SimpleNamespace(metadata={"market": "TPEX"}),
        dataset=MINUTE_SNAPSHOT_DATASET,
    )
    assert compat_2["accepted_record_count"] == 1
    assert compat_2["updated_snapshot_count"] == 1

    def _assert_accepted() -> None:
        assert snap.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["6488.TPEX"]
        for alias in ("6488", "6488.TPEX", "6488.TWO"):
            resp = _get(client, alias)
            assert resp.status_code == 200, (mode, alias, resp.text)
            assert resp.json()["closes"] == [500.0, 501.0]
        assert _get(client, "6488.TWSE").status_code == 404
        if mode == "dual":
            assert snap.snapshot_current_stats()["mismatch_count"] == 0

    _assert_accepted()
    snap.reload()
    _assert_accepted()


def _daily_record(
    symbol: str,
    *,
    day: str = DAY,
    close: float = 104.0,
    extra: dict[str, Any] | None = None,
) -> Any:
    norm: dict[str, Any] = {
        "symbol": symbol,
        "symbol_canonical": symbol,
        "close": close,
        "event_time": f"{day}T06:30:00Z",
    }
    if extra:
        norm.update(extra)
    return SimpleNamespace(
        source_id="twse:official",
        connector_id="tw-twse-tpex-official-market",
        content_ref=f"tw-official://tw_price_daily/TWSE/2330/{day}",
        is_rejected=False,
        created_at=f"{day}T06:30:00Z",
        metadata={"normalized_row": norm},
    )


def _journal_line_count(store: LatestMarketSnapshotStore) -> int:
    return len(store.path.read_text(encoding="utf-8").splitlines()) if store.path.exists() else 0


@pytest.mark.parametrize("mode", MODES)
def test_same_key_same_day_reprojection_replaces_session_atomically_across_modes(
    tmp_path: Path, monkeypatch: Any, mode: str
) -> None:
    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", mode)
    module = _load_source_main(monkeypatch, tmp_path / "svc")
    client = TestClient(module.app)
    snap = module.runtime.latest_market_snapshot_store
    istore = _store(tmp_path / "intraday")

    off = OfficialDaily([_official_with_market("2330.TWSE", market="TWSE")], [DAY])
    bars1 = _bars("2330", DAY, close=104.0)
    bars1[-2]["close"] = 103.25
    istore.put_symbol_day("2330", DAY, bars1)

    rep1: dict[str, Any] = {}
    res1 = reconcile_day(
        istore,
        off,
        DAY,
        CFG,
        symbols=["2330"],
        clock=lambda: NOW,
        snapshot_store=snap,
        projection_report=rep1,
    )
    assert [r.outcome for r in res1] == ["pass"]
    assert rep1["projected_symbol_days"] == 1
    assert rep1["updated_snapshot_count"] == 1
    assert rep1["withdrawn"] == []
    sha1 = res1[0].source_refs["minute"]["shard_sha256"]
    ref1 = f"intraday-store://tw_price_1m/{DAY}/2330?sha256={sha1}"
    body1 = _get(client, "2330").json()
    assert body1["closes"][-2:] == [103.25, 104.0]
    assert body1["lineage"]["content_refs"] == [ref1]

    # Idempotent rerun of pass 1 produces zero writes and zero withdrawals.
    lines_before_idem1 = _journal_line_count(snap) if mode != "sqlite" else None
    rep1_idem: dict[str, Any] = {}
    res1_idem = reconcile_day(
        istore,
        off,
        DAY,
        CFG,
        symbols=["2330"],
        clock=lambda: NOW + timedelta(minutes=1),
        snapshot_store=snap,
        projection_report=rep1_idem,
    )
    assert [r.outcome for r in res1_idem] == ["pass"]
    assert rep1_idem["updated_snapshot_count"] == 0
    assert rep1_idem["withdrawn"] == []
    if mode != "sqlite":
        assert _journal_line_count(snap) == lines_before_idem1

    # Pass 2: same venue (2330.TWSE) and same day with a missing bar (idx 269) and +100 volume on [-3].
    bars2 = _bars("2330.TWSE", DAY, skip=(269,), close=104.0)
    bars2[-3]["volume"] += 100
    assert len(bars2) == 270
    istore.put_symbol_day("2330.TWSE", DAY, bars2)
    lines_before_pass2 = _journal_line_count(snap) if mode != "sqlite" else None

    rep2: dict[str, Any] = {}
    res2 = reconcile_day(
        istore,
        off,
        DAY,
        CFG,
        symbols=["2330.TWSE"],
        clock=lambda: NOW + timedelta(minutes=5),
        snapshot_store=snap,
        projection_report=rep2,
    )
    assert [r.outcome for r in res2] == ["pass"]
    new_rows = read_reconciled_rows(istore, "2330.TWSE", DAY)
    assert len(new_rows) == 270
    assert [r["close"] for r in new_rows][-2:] == [100.5, 104.0]
    assert rep2["projected_symbol_days"] == 1
    assert rep2["updated_snapshot_count"] == 1
    assert rep2["withdrawn"] == []
    if mode != "sqlite":
        assert _journal_line_count(snap) == lines_before_pass2 + 1

    sha2 = res2[0].source_refs["minute"]["shard_sha256"]
    assert sha2 != sha1
    expected_ref2 = f"intraday-store://tw_price_1m/{DAY}/2330.TWSE?sha256={sha2}"
    expected_closes = [r["close"] for r in new_rows][-60:]

    def _assert_replaced() -> None:
        assert snap.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TWSE"]
        base_resp = _get(client, "2330")
        assert base_resp.status_code == 200, (mode, base_resp.text)
        base_body = base_resp.json()
        assert base_body["closes"] == expected_closes
        assert base_body["closes"][-2:] == [100.5, 104.0]
        assert 103.25 not in base_body["closes"]
        assert base_body["lineage"]["content_refs"] == [expected_ref2]
        assert base_body["observed_at"] == res2[0].bar_availability_ts
        for alias in ("2330.TW", "2330.TWSE"):
            alias_resp = _get(client, alias)
            assert alias_resp.status_code == 200, (mode, alias, alias_resp.text)
            alias_body = alias_resp.json()
            assert alias_body["symbol"] == alias
            assert _body_without_symbol(alias_body) == _body_without_symbol(base_body)
        for bad in ("2330.TPEX", "2330.TWO"):
            assert _get(client, bad).status_code == 404, (mode, bad)
        if mode == "dual":
            assert snap.snapshot_current_stats()["mismatch_count"] == 0

    _assert_replaced()
    snap.reload()
    _assert_replaced()

    # Idempotent rerun of pass 2 produces zero writes and zero withdrawals.
    lines_before_idem2 = _journal_line_count(snap) if mode != "sqlite" else None
    rep2_idem: dict[str, Any] = {}
    res2_idem = reconcile_day(
        istore,
        off,
        DAY,
        CFG,
        symbols=["2330.TWSE"],
        clock=lambda: NOW + timedelta(minutes=10),
        snapshot_store=snap,
        projection_report=rep2_idem,
    )
    assert [r.outcome for r in res2_idem] == ["pass"]
    assert rep2_idem["updated_snapshot_count"] == 0
    assert rep2_idem["withdrawn"] == []
    if mode != "sqlite":
        assert _journal_line_count(snap) == lines_before_idem2

    # Multi-session store: replacing day1 keeps day2 intact, writes once, and never backdates observed_at.
    day2 = "2026-11-11"
    multi_path = tmp_path / f"multi-{mode}.jsonl"
    multi = LatestMarketSnapshotStore(multi_path, max_closes=600, store_mode=mode)
    istore_multi = _store(tmp_path / "intraday-multi")
    d1_old = _bars("2330", DAY, close=104.0)
    d1_old[-2]["close"] = 103.25
    d2_bars = _bars("2330", day2, close=110.0)
    istore_multi.put_symbol_day("2330", DAY, d1_old)
    istore_multi.put_symbol_day("2330", day2, d2_bars)
    off_multi = OfficialDaily(
        [
            _official_with_market("2330.TWSE", market="TWSE", day=DAY, c=104.0),
            _official_with_market(
                "2330.TWSE", market="TWSE", day=day2, c=110.0, avail=f"{day2}T06:30:00Z"
            ),
        ],
        [DAY, day2],
    )
    res_d1 = reconcile_day(
        istore_multi, off_multi, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=multi
    )
    res_d2 = reconcile_day(
        istore_multi,
        off_multi,
        day2,
        CFG,
        symbols=["2330"],
        clock=lambda: NOW + timedelta(days=1),
        snapshot_store=multi,
    )
    assert [r.outcome for r in res_d1] == ["pass"] and [r.outcome for r in res_d2] == ["pass"]
    d1_old_sha = res_d1[0].source_refs["minute"]["shard_sha256"]
    d2_sha = res_d2[0].source_refs["minute"]["shard_sha256"]
    d2_ref = f"intraday-store://tw_price_1m/{day2}/2330?sha256={d2_sha}"

    d1_new = _bars("2330.TWSE", DAY, skip=(269,), close=104.0)
    d1_new[-3]["volume"] += 100
    istore_multi.put_symbol_day("2330.TWSE", DAY, d1_new)
    lines_before_multi_replace = _journal_line_count(multi) if mode != "sqlite" else None
    rep_multi: dict[str, Any] = {}
    res_d1_new = reconcile_day(
        istore_multi,
        off_multi,
        DAY,
        CFG,
        symbols=["2330.TWSE"],
        clock=lambda: NOW + timedelta(minutes=5),
        snapshot_store=multi,
        projection_report=rep_multi,
    )
    assert [r.outcome for r in res_d1_new] == ["pass"]
    assert rep_multi["updated_snapshot_count"] == 1
    assert rep_multi["withdrawn"] == []
    if mode != "sqlite":
        assert _journal_line_count(multi) == lines_before_multi_replace + 1
    d1_new_sha = res_d1_new[0].source_refs["minute"]["shard_sha256"]
    d1_new_ref = f"intraday-store://tw_price_1m/{DAY}/2330.TWSE?sha256={d1_new_sha}"

    def _assert_multi() -> None:
        s = multi.get("2330.TWSE", MINUTE_SNAPSHOT_DATASET)
        assert s is not None
        assert len(s.points) == 541
        d1_pts = [p for p in s.points if taipei_date(p.event_time) == DAY]
        d2_pts = [p for p in s.points if taipei_date(p.event_time) == day2]
        assert len(d1_pts) == 270
        assert len(d2_pts) == 271
        assert [p.close for p in d1_pts][-2:] == [100.5, 104.0]
        assert {p.content_ref for p in d1_pts} == {d1_new_ref}
        assert all(d1_old_sha not in p.content_ref for p in d1_pts)
        assert {p.content_ref for p in d2_pts} == {d2_ref}
        assert s.observed_at == res_d2[0].bar_availability_ts
        if mode == "dual":
            assert multi.snapshot_current_stats()["mismatch_count"] == 0

    _assert_multi()
    multi.reload()
    _assert_multi()

    lines_before_multi_idem = _journal_line_count(multi) if mode != "sqlite" else None
    rep_multi_idem: dict[str, Any] = {}
    reconcile_day(
        istore_multi,
        off_multi,
        DAY,
        CFG,
        symbols=["2330.TWSE"],
        clock=lambda: NOW + timedelta(minutes=8),
        snapshot_store=multi,
        projection_report=rep_multi_idem,
    )
    assert rep_multi_idem["updated_snapshot_count"] == 0
    assert rep_multi_idem["withdrawn"] == []
    if mode != "sqlite":
        assert _journal_line_count(multi) == lines_before_multi_idem

    with pytest.raises(MarketSnapshotStateError, match="daily snapshots are not replaced by session"):
        multi.append_normalized_records(
            [_daily_record("2330.TWSE")],
            ingest_run_id="daily-replace-reject",
            dataset=DAILY_SNAPSHOT_DATASET,
            replace_sessions=(DAY,),
        )


@pytest.mark.parametrize("mode", MODES)
def test_daily_and_other_datasets_preserve_market_precedence_and_whitespace_across_modes(
    tmp_path: Path, mode: str
) -> None:
    store = LatestMarketSnapshotStore(tmp_path / f"daily-{mode}.jsonl", store_mode=mode)

    # 1. Daily with whitespace-only connector.metadata.market strips to empty and succeeds with market=None.
    b1 = store.append_normalized_records(
        [_daily_record("2330.TWSE", day="2026-11-10", close=104.0)],
        ingest_run_id="daily-ws",
        connector=SimpleNamespace(metadata={"market": "  "}),
        dataset=DAILY_SNAPSHOT_DATASET,
    )
    assert b1["accepted_record_count"] == 1
    assert b1["updated_snapshot_count"] == 1

    # 2. Daily with record_context=("rc-tw", "TW") takes precedence over default_market="US" and connector="US".
    b2 = store.append_normalized_records(
        [_daily_record("2330.TWSE", day="2026-11-11", close=105.0)],
        ingest_run_id="daily-rc-fallback",
        record_context=[("rc-tw", "TW")],
        default_market="US",
        connector=SimpleNamespace(metadata={"market": "US"}),
        dataset=DAILY_SNAPSHOT_DATASET,
    )
    assert b2["accepted_record_count"] == 1
    assert b2["updated_snapshot_count"] == 1

    # 3. Daily with default_market="TW" takes precedence over connector.metadata.market="US".
    b3 = store.append_normalized_records(
        [_daily_record("2330.TWSE", day="2026-11-12", close=106.0)],
        ingest_run_id="daily-def-over-conn",
        default_market="TW",
        connector=SimpleNamespace(metadata={"market": "US"}),
        dataset=DAILY_SNAPSHOT_DATASET,
    )
    assert b3["accepted_record_count"] == 1
    assert b3["updated_snapshot_count"] == 1

    def _assert_daily() -> None:
        snap = store.get("2330.TWSE", DAILY_SNAPSHOT_DATASET)
        assert snap is not None
        assert len(snap.points) == 3
        by_run = {p.ingest_run_id: p for p in snap.points}
        assert by_run["daily-ws"].market is None
        assert by_run["rc-tw"].market == "TW"
        assert by_run["daily-def-over-conn"].market == "TW"
        if mode == "dual":
            assert store.snapshot_current_stats()["mismatch_count"] == 0

    _assert_daily()
    store.reload()
    _assert_daily()

    # Contrast: tw_price_1m still rejects whitespace-only connector market and conflicting mixed contexts.
    m1 = store.append_normalized_records(
        [_minute_record("2330.TWSE")],
        ingest_run_id="min-ws",
        connector=SimpleNamespace(metadata={"market": "  "}),
        dataset=MINUTE_SNAPSHOT_DATASET,
    )
    m2 = store.append_normalized_records(
        [_minute_record("2330.TWSE")],
        ingest_run_id="min-mix",
        record_context=[("rc-tw", "TW")],
        default_market="US",
        dataset=MINUTE_SNAPSHOT_DATASET,
    )
    assert m1["accepted_record_count"] == 0
    assert m2["accepted_record_count"] == 0
    assert store.get("2330.TWSE", MINUTE_SNAPSHOT_DATASET) is None
    store.reload()
    assert store.get("2330.TWSE", MINUTE_SNAPSHOT_DATASET) is None


@pytest.mark.parametrize("mode", MODES)
def test_explicit_exchange_failure_isolates_withdrawal_without_touching_other_exchange_across_modes(
    tmp_path: Path, monkeypatch: Any, mode: str
) -> None:
    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", mode)
    module = _load_source_main(monkeypatch, tmp_path / "svc")
    client = TestClient(module.app)
    snap = module.runtime.latest_market_snapshot_store
    istore = _store(tmp_path / "intraday")

    rows_twse = _bars("2330.TWSE", DAY, close=104.0)
    istore.put_symbol_day("2330.TWSE", DAY, rows_twse)
    off_twse_root = _write_run_files(
        tmp_path / "off_twse",
        [_line(_quote("2330.TWSE", day=DAY, close=104.0, high=110.0, low=95.0, open=100.0))],
        day=DAY,
    )
    off_twse = OfficialDaily.from_snapshot(off_twse_root, reader="run_files")
    res_ok = reconcile_day(
        istore,
        off_twse,
        DAY,
        CFG,
        symbols=["2330.TWSE"],
        clock=lambda: NOW,
        snapshot_store=snap,
    )
    assert [r.outcome for r in res_ok] == ["pass"]
    assert res_ok[0].official_market == "TWSE"
    expected_closes = [r["close"] for r in rows_twse][-60:]

    def _assert_twse_live() -> None:
        assert snap.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TWSE"]
        base_resp = _get(client, "2330")
        assert base_resp.status_code == 200, (mode, base_resp.text)
        base_body = base_resp.json()
        assert base_body["closes"] == expected_closes
        assert base_body["observed_at"] == res_ok[0].bar_availability_ts
        for alias in ("2330.TW", "2330.TWSE"):
            resp = _get(client, alias)
            assert resp.status_code == 200, (mode, alias, resp.text)
            assert resp.json()["symbol"] == alias
            assert _body_without_symbol(resp.json()) == _body_without_symbol(base_body)
        for bad in ("2330.TPEX", "2330.TWO"):
            assert _get(client, bad).status_code == 404, (mode, bad)
        if mode == "dual":
            assert snap.snapshot_current_stats()["mismatch_count"] == 0

    _assert_twse_live()

    # Reconciling a missing 2330.TPEX shard yields minute_missing and must not withdraw 2330.TWSE.
    rep_missing: dict[str, Any] = {}
    res_missing = reconcile_day(
        istore,
        off_twse,
        DAY,
        CFG,
        symbols=["2330.TPEX"],
        clock=lambda: NOW + timedelta(minutes=1),
        snapshot_store=snap,
        projection_report=rep_missing,
    )
    assert [r.outcome for r in res_missing] == ["minute_missing"]
    assert len(read_reconciled_rows(istore, "2330.TWSE", DAY)) == 271
    assert rep_missing["withdrawn"] == []
    _assert_twse_live()
    snap.reload()
    _assert_twse_live()

    # Quarantining 2330.TPEX (fail) also stays isolated to TPEX and never touches 2330.TWSE.
    istore.put_symbol_day("2330.TPEX", DAY, _bars("2330.TPEX", DAY, close=104.0))
    off_tpex_fail_root = _write_run_files(
        tmp_path / "off_tpex_fail",
        [_line(_quote("2330.TPEX", day=DAY, close=150.0, high=155.0, low=95.0, open=100.0))],
        day=DAY,
    )
    rep_tpex_fail: dict[str, Any] = {}
    res_tpex_fail = reconcile_day(
        istore,
        OfficialDaily.from_snapshot(off_tpex_fail_root, reader="run_files"),
        DAY,
        CFG,
        symbols=["2330.TPEX"],
        clock=lambda: NOW + timedelta(minutes=2),
        snapshot_store=snap,
        projection_report=rep_tpex_fail,
    )
    assert [r.outcome for r in res_tpex_fail] == ["fail"]
    assert rep_tpex_fail["withdrawn"] == []
    _assert_twse_live()
    snap.reload()
    _assert_twse_live()

    # Failing 2330.TWSE itself withdraws 2330.TWSE durably.
    off_twse_fail_root = _write_run_files(
        tmp_path / "off_twse_fail",
        [_line(_quote("2330.TWSE", day=DAY, close=150.0, high=155.0, low=95.0, open=100.0))],
        day=DAY,
    )
    rep_twse_fail: dict[str, Any] = {}
    res_twse_fail = reconcile_day(
        istore,
        OfficialDaily.from_snapshot(off_twse_fail_root, reader="run_files"),
        DAY,
        CFG,
        symbols=["2330.TWSE"],
        clock=lambda: NOW + timedelta(minutes=3),
        snapshot_store=snap,
        projection_report=rep_twse_fail,
    )
    assert [r.outcome for r in res_twse_fail] == ["fail"]
    assert rep_twse_fail["withdrawn"] == [{"symbol": "2330.TWSE", "session_date": DAY, "outcome": "fail"}]

    def _assert_all_gone() -> None:
        assert snap.live_symbols(MINUTE_SNAPSHOT_DATASET) == []
        for q in ("2330", "2330.TW", "2330.TWSE", "2330.TPEX", "2330.TWO"):
            assert _get(client, q).status_code == 404, (mode, q)
        if mode == "dual":
            assert snap.snapshot_current_stats()["mismatch_count"] == 0

    _assert_all_gone()
    snap.reload()
    _assert_all_gone()


@pytest.mark.parametrize("mode", MODES)
def test_same_key_same_day_multi_source_isolates_ambiguity_with_zero_rerun_rewrites_across_modes(
    tmp_path: Path, monkeypatch: Any, mode: str
) -> None:
    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", mode)
    module = _load_source_main(monkeypatch, tmp_path / "svc")
    client = TestClient(module.app)
    snap = module.runtime.latest_market_snapshot_store
    istore = _store(tmp_path / "intraday")

    off = OfficialDaily([_official_with_market("2330.TWSE", market="TWSE", c=104.0)], [DAY])
    istore.put_symbol_day(
        "2330.TWSE",
        DAY,
        _bars_with_penultimate_close("2330.TWSE", DAY, penultimate=102.0, last=104.0),
    )
    istore.put_symbol_day(
        "2330",
        DAY,
        _bars_with_penultimate_close("2330", DAY, penultimate=103.25, last=104.0),
    )

    res_twse = reconcile_day(
        istore, off, DAY, CFG, symbols=["2330.TWSE"], clock=lambda: NOW, snapshot_store=snap
    )
    assert [r.outcome for r in res_twse] == ["pass"]
    res_bare = reconcile_day(
        istore,
        off,
        DAY,
        CFG,
        symbols=["2330"],
        clock=lambda: NOW + timedelta(minutes=1),
        snapshot_store=snap,
    )
    assert [r.outcome for r in res_bare] == ["pass"]
    assert _get(client, "2330").json()["closes"][-2] == 103.25
    assert _get(client, "2330").json()["observed_at"] == res_bare[0].bar_availability_ts

    # Reconciling both shards together isolates ambiguity instead of overwriting by lexicographic order.
    rep_amb: dict[str, Any] = {}
    res_amb = reconcile_day(
        istore,
        off,
        DAY,
        CFG,
        symbols=None,
        clock=lambda: NOW + timedelta(minutes=2),
        snapshot_store=snap,
        projection_report=rep_amb,
    )
    assert all(r.outcome == "pass" and r.unchanged for r in res_amb)
    assert rep_amb["projected_symbol_days"] == 0
    assert rep_amb["updated_snapshot_count"] == 0
    assert rep_amb["withheld"] == [
        {"symbol": "2330", "session_date": DAY, "reason": "ambiguous_minute_sources"},
        {"symbol": "2330.TWSE", "session_date": DAY, "reason": "ambiguous_minute_sources"},
    ]
    assert rep_amb["withdrawn"] == [
        {"symbol": "2330.TWSE", "session_date": DAY, "outcome": "ambiguous_minute_sources"}
    ]

    def _assert_isolated() -> None:
        assert snap.live_symbols(MINUTE_SNAPSHOT_DATASET) == []
        for q in ("2330", "2330.TW", "2330.TWSE", "2330.TPEX", "2330.TWO"):
            assert _get(client, q).status_code == 404, (mode, q)
        if mode == "dual":
            assert snap.snapshot_current_stats()["mismatch_count"] == 0

    _assert_isolated()
    snap.reload()
    _assert_isolated()

    # Rerun produces zero writes, zero withdrawals, and zero new journal lines.
    lines_before = _journal_line_count(snap) if mode != "sqlite" else None
    rep_rerun: dict[str, Any] = {}
    res_rerun = reconcile_day(
        istore,
        off,
        DAY,
        CFG,
        symbols=None,
        clock=lambda: NOW + timedelta(minutes=3),
        snapshot_store=snap,
        projection_report=rep_rerun,
    )
    assert all(r.outcome == "pass" and r.unchanged for r in res_rerun)
    assert rep_rerun["projected_symbol_days"] == 0
    assert rep_rerun["updated_snapshot_count"] == 0
    assert rep_rerun["withdrawn"] == []
    if mode != "sqlite":
        assert _journal_line_count(snap) == lines_before
    _assert_isolated()
    snap.reload()
    _assert_isolated()

    # Duplicate identical results from a single clean source deduplicate to one write and zero on rerun.
    dup_snap = LatestMarketSnapshotStore(tmp_path / f"dup-{mode}.jsonl", store_mode=mode)
    dup_istore = _store(tmp_path / "intraday-dup")
    dup_istore.put_symbol_day("2330.TWSE", DAY, _bars("2330.TWSE", DAY, close=104.0))
    dup_res = reconcile_day(dup_istore, off, DAY, CFG, symbols=["2330.TWSE"], clock=lambda: NOW)
    rep_dup = project_reconciled_minute_snapshots(dup_snap, [dup_res[0], dup_res[0]], intraday_store=dup_istore)
    assert rep_dup["projected_symbol_days"] == 1
    assert rep_dup["updated_snapshot_count"] == 1
    assert rep_dup["withheld"] == []
    dup_lines = _journal_line_count(dup_snap) if mode != "sqlite" else None
    rep_dup_rerun = project_reconciled_minute_snapshots(dup_snap, [dup_res[0], dup_res[0]], intraday_store=dup_istore)
    assert rep_dup_rerun["projected_symbol_days"] == 1
    assert rep_dup_rerun["updated_snapshot_count"] == 0
    if mode != "sqlite":
        assert _journal_line_count(dup_snap) == dup_lines


@pytest.mark.parametrize("mode", MODES)
def test_stale_reconciliation_result_never_overwrites_current_projection_preserving_readmit_across_modes(
    tmp_path: Path, monkeypatch: Any, mode: str
) -> None:
    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", mode)
    module = _load_source_main(monkeypatch, tmp_path / "svc")
    client = TestClient(module.app)
    snap = module.runtime.latest_market_snapshot_store
    istore = _store(tmp_path / "intraday")

    rows = _bars("2330", DAY, close=104.0)
    istore.put_symbol_day("2330", DAY, rows)
    off_twse_root = _write_run_files(
        tmp_path / "off_twse",
        [_line(_quote("2330.TWSE", day=DAY, close=104.0, high=110.0, low=95.0, open=100.0))],
        day=DAY,
    )
    off_tpex_root = _write_run_files(
        tmp_path / "off_tpex",
        [_line(_quote("2330.TPEX", day=DAY, close=104.0, high=110.0, low=95.0, open=100.0))],
        day=DAY,
    )
    off_tpex = OfficialDaily.from_snapshot(off_tpex_root, reader="run_files")

    res_twse = reconcile_day(
        istore,
        OfficialDaily.from_snapshot(off_twse_root, reader="run_files"),
        DAY,
        CFG,
        symbols=["2330"],
        clock=lambda: NOW,
        snapshot_store=snap,
    )
    assert [r.outcome for r in res_twse] == ["pass"] and res_twse[0].official_market == "TWSE"
    assert snap.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TWSE"]

    res_tpex = reconcile_day(
        istore,
        off_tpex,
        DAY,
        CFG,
        symbols=["2330"],
        clock=lambda: NOW + timedelta(minutes=5),
        snapshot_store=snap,
    )
    assert [r.outcome for r in res_tpex] == ["pass"] and res_tpex[0].official_market == "TPEX"
    tpex_sha = res_tpex[0].source_refs["minute"]["shard_sha256"]
    expected_tpex_ref = f"intraday-store://tw_price_1m/{DAY}/2330?sha256={tpex_sha}"

    def _assert_tpex_live(expected_obs: str, expected_ref: str) -> None:
        assert snap.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TPEX"]
        for alias in ("2330", "2330.TPEX", "2330.TWO"):
            resp = _get(client, alias)
            assert resp.status_code == 200, (mode, alias, resp.text)
            body = resp.json()
            assert body["observed_at"] == expected_obs
            assert body["lineage"]["content_refs"] == [expected_ref]
        for bad in ("2330.TWSE", "2330.TW"):
            assert _get(client, bad).status_code == 404, (mode, bad)
        if mode == "dual":
            assert snap.snapshot_current_stats()["mismatch_count"] == 0

    _assert_tpex_live(res_tpex[0].bar_availability_ts, expected_tpex_ref)

    # Replaying the stale TWSE pass result must neither withdraw TPEX nor resurrect TWSE.
    lines_before_stale = _journal_line_count(snap) if mode != "sqlite" else None
    rep_stale = project_reconciled_minute_snapshots(snap, res_twse, intraday_store=istore)
    assert rep_stale["projected_symbol_days"] == 0
    assert rep_stale["updated_snapshot_count"] == 0
    assert rep_stale["withdrawn"] == []
    assert rep_stale["withheld"] == [
        {"symbol": "2330", "session_date": DAY, "reason": "stale_reconciliation_result"}
    ]
    if mode != "sqlite":
        assert _journal_line_count(snap) == lines_before_stale
    _assert_tpex_live(res_tpex[0].bar_availability_ts, expected_tpex_ref)
    snap.reload()
    _assert_tpex_live(res_tpex[0].bar_availability_ts, expected_tpex_ref)

    # Fail and quarantine bare 2330, then refetch and readmit under TPEX.
    off_fail_root = _write_run_files(
        tmp_path / "off_fail",
        [_line(_quote("2330.TPEX", day=DAY, close=150.0, high=155.0, low=95.0, open=100.0))],
        day=DAY,
    )
    res_fail = reconcile_day(
        istore,
        OfficialDaily.from_snapshot(off_fail_root, reader="run_files"),
        DAY,
        CFG,
        symbols=["2330"],
        clock=lambda: NOW + timedelta(minutes=10),
        snapshot_store=snap,
    )
    assert [r.outcome for r in res_fail] == ["fail"]
    assert snap.live_symbols(MINUTE_SNAPSHOT_DATASET) == []

    refetch_now = NOW + timedelta(hours=1)
    refetched = _bars("2330", DAY, close=104.0, fetched=f"{DAY}T09:30:00Z")
    r_res = readmit_after_refetch(istore, off_tpex, "2330", DAY, refetched, CFG, clock=lambda: refetch_now)
    assert r_res.outcome == "pass" and r_res.official_market == "TPEX"
    rep_readmit = project_reconciled_minute_snapshots(snap, [r_res], intraday_store=istore)
    assert rep_readmit["projected_symbol_days"] == 1
    assert rep_readmit["updated_snapshot_count"] == 1
    readmit_sha = r_res.source_refs["readmitted_rows_sha256"]
    expected_readmit_ref = f"intraday-store://tw_price_1m/{DAY}/2330?sha256={readmit_sha}"
    _assert_tpex_live(r_res.bar_availability_ts, expected_readmit_ref)

    # Running reconcile_day on the readmitted day recognizes it as unchanged with zero rewrites.
    lines_before_readmit_reconcile = _journal_line_count(snap) if mode != "sqlite" else None
    rep_recheck: dict[str, Any] = {}
    res_recheck = reconcile_day(
        istore,
        off_tpex,
        DAY,
        CFG,
        symbols=["2330"],
        clock=lambda: refetch_now + timedelta(minutes=5),
        snapshot_store=snap,
        projection_report=rep_recheck,
    )
    assert [r.outcome for r in res_recheck] == ["pass"] and res_recheck[0].unchanged is True
    assert rep_recheck["projected_symbol_days"] == 1
    assert rep_recheck["updated_snapshot_count"] == 0
    if mode != "sqlite":
        assert _journal_line_count(snap) == lines_before_readmit_reconcile

    # Replaying stale res_fail and pre-quarantine res_twse never disturbs the readmitted TPEX projection.
    rep_replay = project_reconciled_minute_snapshots(snap, [res_fail[0], res_twse[0]], intraday_store=istore)
    assert rep_replay["projected_symbol_days"] == 0
    assert rep_replay["updated_snapshot_count"] == 0
    assert rep_replay["withdrawn"] == []
    assert rep_replay["withheld"] == [
        {"symbol": "2330", "session_date": DAY, "reason": "stale_reconciliation_result"}
    ]
    if mode != "sqlite":
        assert _journal_line_count(snap) == lines_before_readmit_reconcile
    _assert_tpex_live(r_res.bar_availability_ts, expected_readmit_ref)
    snap.reload()
    _assert_tpex_live(r_res.bar_availability_ts, expected_readmit_ref)


@pytest.mark.parametrize("mode", MODES)
def test_invalid_or_tampered_pass_excluded_from_conflict_detection_across_modes(
    tmp_path: Path, monkeypatch: Any, mode: str
) -> None:
    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", mode)
    module = _load_source_main(monkeypatch, tmp_path / "svc")
    client = TestClient(module.app)
    snap = module.runtime.latest_market_snapshot_store
    istore = _store(tmp_path / "intraday")

    # Subcase A: quarantined 2330.TWSE old pass must not fabricate conflicting_official_market against live 2330.TPEX.
    istore.put_symbol_day("2330.TWSE", DAY, _bars("2330.TWSE", DAY, close=104.0))
    off_2330_twse = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "off_2330_twse",
            [_line(_quote("2330.TWSE", day=DAY, close=104.0, high=110.0, low=95.0, open=100.0))],
            day=DAY,
        ),
        reader="run_files",
    )
    old_twse_pass = reconcile_day(
        istore, off_2330_twse, DAY, CFG, symbols=["2330.TWSE"], clock=lambda: NOW, snapshot_store=snap
    )
    assert [r.outcome for r in old_twse_pass] == ["pass"] and old_twse_pass[0].official_market == "TWSE"

    off_2330_twse_fail = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "off_2330_twse_fail",
            [_line(_quote("2330.TWSE", day=DAY, close=150.0, high=155.0, low=95.0, open=100.0))],
            day=DAY,
        ),
        reader="run_files",
    )
    fail_twse = reconcile_day(
        istore,
        off_2330_twse_fail,
        DAY,
        CFG,
        symbols=["2330.TWSE"],
        clock=lambda: NOW + timedelta(minutes=1),
        snapshot_store=snap,
    )
    assert [r.outcome for r in fail_twse] == ["fail"]
    assert read_record(istore, "2330.TWSE", DAY) is None

    istore.put_symbol_day("2330.TPEX", DAY, _bars("2330.TPEX", DAY, close=104.0))
    off_2330_tpex = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "off_2330_tpex",
            [_line(_quote("2330.TPEX", day=DAY, close=104.0, high=110.0, low=95.0, open=100.0))],
            day=DAY,
        ),
        reader="run_files",
    )
    curr_tpex_pass = reconcile_day(
        istore,
        off_2330_tpex,
        DAY,
        CFG,
        symbols=["2330.TPEX"],
        clock=lambda: NOW + timedelta(minutes=2),
        snapshot_store=snap,
    )
    assert [r.outcome for r in curr_tpex_pass] == ["pass"] and curr_tpex_pass[0].official_market == "TPEX"
    tpex_sha = curr_tpex_pass[0].source_refs["minute"]["shard_sha256"]
    expected_tpex_ref = f"intraday-store://tw_price_1m/{DAY}/2330.TPEX?sha256={tpex_sha}"

    lines_a = _journal_line_count(snap) if mode != "sqlite" else None
    rep_a = project_reconciled_minute_snapshots(snap, [old_twse_pass[0], curr_tpex_pass[0]], intraday_store=istore)
    assert rep_a["projected_symbol_days"] == 1
    assert rep_a["updated_snapshot_count"] == 0
    assert rep_a["withdrawn"] == []
    assert rep_a["withheld"] == [{"symbol": "2330.TWSE", "session_date": DAY}]
    if mode != "sqlite":
        assert _journal_line_count(snap) == lines_a

    def _assert_2330_tpex() -> None:
        assert "2330.TPEX" in snap.live_symbols(MINUTE_SNAPSHOT_DATASET)
        assert "2330.TWSE" not in snap.live_symbols(MINUTE_SNAPSHOT_DATASET)
        for alias in ("2330", "2330.TPEX", "2330.TWO"):
            resp = _get(client, alias)
            assert resp.status_code == 200, (mode, alias, resp.text)
            body = resp.json()
            assert body["observed_at"] == curr_tpex_pass[0].bar_availability_ts
            assert body["lineage"]["content_refs"] == [expected_tpex_ref]
        for bad in ("2330.TWSE", "2330.TW"):
            assert _get(client, bad).status_code == 404, (mode, bad)
        if mode == "dual":
            assert snap.snapshot_current_stats()["mismatch_count"] == 0

    _assert_2330_tpex()
    snap.reload()
    _assert_2330_tpex()

    # Subcase B: quarantined 2317.TWSE old pass must not fabricate ambiguous_minute_sources against bare 2317 (TWSE).
    istore.put_symbol_day("2317.TWSE", DAY, _bars("2317.TWSE", DAY, close=104.0))
    off_2317_twse = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "off_2317_twse",
            [_line(_quote("2317.TWSE", day=DAY, close=104.0, high=110.0, low=95.0, open=100.0))],
            day=DAY,
        ),
        reader="run_files",
    )
    old_2317_twse = reconcile_day(
        istore, off_2317_twse, DAY, CFG, symbols=["2317.TWSE"], clock=lambda: NOW, snapshot_store=snap
    )
    assert [r.outcome for r in old_2317_twse] == ["pass"] and old_2317_twse[0].official_market == "TWSE"

    off_2317_fail = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "off_2317_fail",
            [_line(_quote("2317.TWSE", day=DAY, close=150.0, high=155.0, low=95.0, open=100.0))],
            day=DAY,
        ),
        reader="run_files",
    )
    fail_2317 = reconcile_day(
        istore,
        off_2317_fail,
        DAY,
        CFG,
        symbols=["2317.TWSE"],
        clock=lambda: NOW + timedelta(minutes=1),
        snapshot_store=snap,
    )
    assert [r.outcome for r in fail_2317] == ["fail"]
    assert read_record(istore, "2317.TWSE", DAY) is None

    istore.put_symbol_day("2317", DAY, _bars("2317", DAY, close=104.0))
    curr_bare_twse = reconcile_day(
        istore,
        off_2317_twse,
        DAY,
        CFG,
        symbols=["2317"],
        clock=lambda: NOW + timedelta(minutes=2),
        snapshot_store=snap,
    )
    assert [r.outcome for r in curr_bare_twse] == ["pass"] and curr_bare_twse[0].official_market == "TWSE"
    bare_2317_sha = curr_bare_twse[0].source_refs["minute"]["shard_sha256"]
    expected_2317_ref = f"intraday-store://tw_price_1m/{DAY}/2317?sha256={bare_2317_sha}"

    lines_b = _journal_line_count(snap) if mode != "sqlite" else None
    rep_b = project_reconciled_minute_snapshots(snap, [old_2317_twse[0], curr_bare_twse[0]], intraday_store=istore)
    assert rep_b["projected_symbol_days"] == 1
    assert rep_b["updated_snapshot_count"] == 0
    assert rep_b["withdrawn"] == []
    assert rep_b["withheld"] == [{"symbol": "2317.TWSE", "session_date": DAY}]
    if mode != "sqlite":
        assert _journal_line_count(snap) == lines_b

    def _assert_2317_bare_twse() -> None:
        for alias in ("2317", "2317.TWSE", "2317.TW"):
            resp = _get(client, alias)
            assert resp.status_code == 200, (mode, alias, resp.text)
            body = resp.json()
            assert body["observed_at"] == curr_bare_twse[0].bar_availability_ts
            assert body["lineage"]["content_refs"] == [expected_2317_ref]
        for bad in ("2317.TPEX", "2317.TWO"):
            assert _get(client, bad).status_code == 404, (mode, bad)
        if mode == "dual":
            assert snap.snapshot_current_stats()["mismatch_count"] == 0

    _assert_2317_bare_twse()
    snap.reload()
    _assert_2317_bare_twse()

    # Subcase C: tampered 2454.TWSE still withdraws its own stale projection and never conflicts with live 2454.TPEX.
    istore.put_symbol_day("2454.TWSE", DAY, _bars("2454.TWSE", DAY, close=104.0))
    off_2454_twse = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "off_2454_twse",
            [_line(_quote("2454.TWSE", day=DAY, close=104.0, high=110.0, low=95.0, open=100.0))],
            day=DAY,
        ),
        reader="run_files",
    )
    res_2454_twse = reconcile_day(
        istore, off_2454_twse, DAY, CFG, symbols=["2454.TWSE"], clock=lambda: NOW, snapshot_store=snap
    )
    assert [r.outcome for r in res_2454_twse] == ["pass"]
    assert _get(client, "2454.TWSE").status_code == 200

    shard_2454 = istore.shard_path("2454.TWSE", DAY)
    shard_2454.write_bytes(shard_2454.read_bytes() + b"x")
    assert read_reconciled_rows(istore, "2454.TWSE", DAY) == []

    rep_c1 = project_reconciled_minute_snapshots(snap, [res_2454_twse[0]], intraday_store=istore)
    assert rep_c1["projected_symbol_days"] == 0
    assert rep_c1["withheld"] == [{"symbol": "2454.TWSE", "session_date": DAY}]
    assert rep_c1["withdrawn"] == [{"symbol": "2454.TWSE", "session_date": DAY, "outcome": "withheld"}]
    assert _get(client, "2454.TWSE").status_code == 404
    snap.reload()
    assert _get(client, "2454.TWSE").status_code == 404

    istore.put_symbol_day("2454.TPEX", DAY, _bars("2454.TPEX", DAY, close=104.0))
    off_2454_tpex = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "off_2454_tpex",
            [_line(_quote("2454.TPEX", day=DAY, close=104.0, high=110.0, low=95.0, open=100.0))],
            day=DAY,
        ),
        reader="run_files",
    )
    res_2454_tpex = reconcile_day(
        istore,
        off_2454_tpex,
        DAY,
        CFG,
        symbols=["2454.TPEX"],
        clock=lambda: NOW + timedelta(minutes=2),
        snapshot_store=snap,
    )
    assert [r.outcome for r in res_2454_tpex] == ["pass"]
    tpex_2454_sha = res_2454_tpex[0].source_refs["minute"]["shard_sha256"]
    expected_2454_ref = f"intraday-store://tw_price_1m/{DAY}/2454.TPEX?sha256={tpex_2454_sha}"

    lines_c = _journal_line_count(snap) if mode != "sqlite" else None
    rep_c2 = project_reconciled_minute_snapshots(
        snap, [res_2454_twse[0], res_2454_tpex[0]], intraday_store=istore
    )
    assert rep_c2["projected_symbol_days"] == 1
    assert rep_c2["updated_snapshot_count"] == 0
    assert rep_c2["withdrawn"] == []
    assert rep_c2["withheld"] == [{"symbol": "2454.TWSE", "session_date": DAY}]
    if mode != "sqlite":
        assert _journal_line_count(snap) == lines_c

    def _assert_2454_tpex() -> None:
        for alias in ("2454", "2454.TPEX", "2454.TWO"):
            resp = _get(client, alias)
            assert resp.status_code == 200, (mode, alias, resp.text)
            body = resp.json()
            assert body["observed_at"] == res_2454_tpex[0].bar_availability_ts
            assert body["lineage"]["content_refs"] == [expected_2454_ref]
        for bad in ("2454.TWSE", "2454.TW"):
            assert _get(client, bad).status_code == 404, (mode, bad)
        if mode == "dual":
            assert snap.snapshot_current_stats()["mismatch_count"] == 0

    _assert_2454_tpex()
    snap.reload()
    _assert_2454_tpex()


@pytest.mark.parametrize("mode", MODES)
def test_older_shard_rerun_never_clobbers_newer_published_session_allowing_newer_correction_across_modes(
    tmp_path: Path, monkeypatch: Any, mode: str
) -> None:
    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", mode)
    module = _load_source_main(monkeypatch, tmp_path / "svc")
    client = TestClient(module.app)
    snap = module.runtime.latest_market_snapshot_store
    istore = _store(tmp_path / "intraday")

    t_0900 = NOW
    t_0902 = NOW + timedelta(minutes=2)
    t_0905 = NOW + timedelta(minutes=5)
    t_0906 = NOW + timedelta(minutes=6)

    # Subcase A: cross-market 2330.TWSE (09:00Z) -> 2330.TPEX (09:02Z) -> rerun old TWSE (09:05Z) -> revised TWSE (09:06Z).
    istore.put_symbol_day("2330.TWSE", DAY, _bars("2330.TWSE", DAY, close=104.0))
    istore.put_symbol_day("2330.TPEX", DAY, _bars("2330.TPEX", DAY, close=104.0))
    off_2330_twse = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "off_2330_twse",
            [_line(_quote("2330.TWSE", day=DAY, close=104.0, high=110.0, low=95.0, open=100.0))],
            day=DAY,
        ),
        reader="run_files",
    )
    off_2330_tpex = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "off_2330_tpex",
            [_line(_quote("2330.TPEX", day=DAY, close=104.0, high=110.0, low=95.0, open=100.0))],
            day=DAY,
        ),
        reader="run_files",
    )
    off_2330_twse_v2 = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "off_2330_twse_v2",
            [
                _line(
                    _quote(
                        "2330.TWSE",
                        day=DAY,
                        close=104.0,
                        high=110.0,
                        low=95.0,
                        open=100.0,
                        available_time=f"{DAY}T09:04:00Z",
                    )
                )
            ],
            day=DAY,
        ),
        reader="run_files",
    )

    res_a1 = reconcile_day(
        istore, off_2330_twse, DAY, CFG, symbols=["2330.TWSE"], clock=lambda: t_0900, snapshot_store=snap
    )
    assert [r.outcome for r in res_a1] == ["pass"] and res_a1[0].reconciled_at == "2026-11-10T09:00:00Z"
    assert _get(client, "2330.TWSE").status_code == 200

    res_a2 = reconcile_day(
        istore, off_2330_tpex, DAY, CFG, symbols=["2330.TPEX"], clock=lambda: t_0902, snapshot_store=snap
    )
    assert [r.outcome for r in res_a2] == ["pass"] and res_a2[0].reconciled_at == "2026-11-10T09:02:00Z"
    tpex_sha = res_a2[0].source_refs["minute"]["shard_sha256"]
    expected_tpex_ref = f"intraday-store://tw_price_1m/{DAY}/2330.TPEX?sha256={tpex_sha}"

    lines_a = _journal_line_count(snap) if mode != "sqlite" else None
    rep_a_rerun: dict[str, Any] = {}
    res_a_rerun = reconcile_day(
        istore,
        off_2330_twse,
        DAY,
        CFG,
        symbols=["2330.TWSE"],
        clock=lambda: t_0905,
        snapshot_store=snap,
        projection_report=rep_a_rerun,
    )
    assert [r.outcome for r in res_a_rerun] == ["pass"] and res_a_rerun[0].unchanged is True
    assert res_a_rerun[0].reconciled_at == "2026-11-10T09:00:00Z"
    assert rep_a_rerun["projected_symbol_days"] == 0
    assert rep_a_rerun["updated_snapshot_count"] == 0
    assert rep_a_rerun["withdrawn"] == []
    assert rep_a_rerun["withheld"] == [
        {"symbol": "2330.TWSE", "session_date": DAY, "reason": "superseded_by_newer_source"}
    ]
    if mode != "sqlite":
        assert _journal_line_count(snap) == lines_a

    def _assert_a_tpex_kept() -> None:
        for alias in ("2330", "2330.TPEX", "2330.TWO"):
            resp = _get(client, alias)
            assert resp.status_code == 200, (mode, alias, resp.text)
            body = resp.json()
            assert body["observed_at"] == res_a2[0].bar_availability_ts
            assert body["lineage"]["content_refs"] == [expected_tpex_ref]
        for bad in ("2330.TWSE", "2330.TW"):
            assert _get(client, bad).status_code == 404, (mode, bad)
        if mode == "dual":
            assert snap.snapshot_current_stats()["mismatch_count"] == 0

    _assert_a_tpex_kept()
    snap.reload()
    _assert_a_tpex_kept()

    rep_a_fix: dict[str, Any] = {}
    res_a_fix = reconcile_day(
        istore,
        off_2330_twse_v2,
        DAY,
        CFG,
        symbols=["2330.TWSE"],
        clock=lambda: t_0906,
        snapshot_store=snap,
        projection_report=rep_a_fix,
    )
    assert [r.outcome for r in res_a_fix] == ["pass"] and res_a_fix[0].unchanged is False
    assert res_a_fix[0].reconciled_at == "2026-11-10T09:06:00Z"
    assert rep_a_fix["projected_symbol_days"] == 1
    assert rep_a_fix["updated_snapshot_count"] == 1
    assert rep_a_fix["withdrawn"] == [{"symbol": "2330", "session_date": DAY, "outcome": "superseded_market"}]
    twse_sha = res_a_fix[0].source_refs["minute"]["shard_sha256"]
    expected_twse_ref = f"intraday-store://tw_price_1m/{DAY}/2330.TWSE?sha256={twse_sha}"

    def _assert_a_twse_corrected() -> None:
        for alias in ("2330", "2330.TWSE", "2330.TW"):
            resp = _get(client, alias)
            assert resp.status_code == 200, (mode, alias, resp.text)
            body = resp.json()
            assert body["observed_at"] == res_a_fix[0].bar_availability_ts
            assert body["lineage"]["content_refs"] == [expected_twse_ref]
        for bad in ("2330.TPEX", "2330.TWO"):
            assert _get(client, bad).status_code == 404, (mode, bad)
        if mode == "dual":
            assert snap.snapshot_current_stats()["mismatch_count"] == 0

    _assert_a_twse_corrected()
    snap.reload()
    _assert_a_twse_corrected()

    # Subcase B: same-market 2317.TWSE (closes[-2]=102.0, 09:00Z) -> bare 2317 (103.25, 09:02Z) -> rerun old -> newer.
    istore.put_symbol_day(
        "2317.TWSE", DAY, _bars_with_penultimate_close("2317.TWSE", DAY, penultimate=102.0, last=104.0)
    )
    istore.put_symbol_day(
        "2317", DAY, _bars_with_penultimate_close("2317", DAY, penultimate=103.25, last=104.0)
    )
    off_2317_twse = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "off_2317_twse",
            [_line(_quote("2317.TWSE", day=DAY, close=104.0, high=110.0, low=95.0, open=100.0))],
            day=DAY,
        ),
        reader="run_files",
    )
    off_2317_twse_v2 = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "off_2317_twse_v2",
            [
                _line(
                    _quote(
                        "2317.TWSE",
                        day=DAY,
                        close=104.0,
                        high=110.0,
                        low=95.0,
                        open=100.0,
                        available_time=f"{DAY}T09:04:00Z",
                    )
                )
            ],
            day=DAY,
        ),
        reader="run_files",
    )

    res_b1 = reconcile_day(
        istore, off_2317_twse, DAY, CFG, symbols=["2317.TWSE"], clock=lambda: t_0900, snapshot_store=snap
    )
    assert [r.outcome for r in res_b1] == ["pass"]
    assert _get(client, "2317.TWSE").json()["closes"][-2] == 102.0

    res_b2 = reconcile_day(
        istore, off_2317_twse, DAY, CFG, symbols=["2317"], clock=lambda: t_0902, snapshot_store=snap
    )
    assert [r.outcome for r in res_b2] == ["pass"]
    bare_2317_sha = res_b2[0].source_refs["minute"]["shard_sha256"]
    expected_b2_ref = f"intraday-store://tw_price_1m/{DAY}/2317?sha256={bare_2317_sha}"
    assert _get(client, "2317").json()["closes"][-2] == 103.25

    lines_b = _journal_line_count(snap) if mode != "sqlite" else None
    rep_b_rerun: dict[str, Any] = {}
    res_b_rerun = reconcile_day(
        istore,
        off_2317_twse,
        DAY,
        CFG,
        symbols=["2317.TWSE"],
        clock=lambda: t_0905,
        snapshot_store=snap,
        projection_report=rep_b_rerun,
    )
    assert [r.outcome for r in res_b_rerun] == ["pass"] and res_b_rerun[0].unchanged is True
    assert res_b_rerun[0].reconciled_at == "2026-11-10T09:00:00Z"
    assert rep_b_rerun["projected_symbol_days"] == 0
    assert rep_b_rerun["updated_snapshot_count"] == 0
    assert rep_b_rerun["withdrawn"] == []
    assert rep_b_rerun["withheld"] == [
        {"symbol": "2317.TWSE", "session_date": DAY, "reason": "superseded_by_newer_source"}
    ]
    if mode != "sqlite":
        assert _journal_line_count(snap) == lines_b

    def _assert_b_bare_kept() -> None:
        for alias in ("2317", "2317.TWSE", "2317.TW"):
            resp = _get(client, alias)
            assert resp.status_code == 200, (mode, alias, resp.text)
            body = resp.json()
            assert body["closes"][-2] == 103.25
            assert body["observed_at"] == res_b2[0].bar_availability_ts
            assert body["lineage"]["content_refs"] == [expected_b2_ref]
        if mode == "dual":
            assert snap.snapshot_current_stats()["mismatch_count"] == 0

    _assert_b_bare_kept()
    snap.reload()
    _assert_b_bare_kept()

    rep_b_fix: dict[str, Any] = {}
    res_b_fix = reconcile_day(
        istore,
        off_2317_twse_v2,
        DAY,
        CFG,
        symbols=["2317.TWSE"],
        clock=lambda: t_0906,
        snapshot_store=snap,
        projection_report=rep_b_fix,
    )
    assert [r.outcome for r in res_b_fix] == ["pass"] and res_b_fix[0].unchanged is False
    assert res_b_fix[0].reconciled_at == "2026-11-10T09:06:00Z"
    assert rep_b_fix["projected_symbol_days"] == 1
    assert rep_b_fix["updated_snapshot_count"] == 1
    b_twse_sha = res_b_fix[0].source_refs["minute"]["shard_sha256"]
    expected_b_fix_ref = f"intraday-store://tw_price_1m/{DAY}/2317.TWSE?sha256={b_twse_sha}"

    def _assert_b_twse_corrected() -> None:
        for alias in ("2317", "2317.TWSE", "2317.TW"):
            resp = _get(client, alias)
            assert resp.status_code == 200, (mode, alias, resp.text)
            body = resp.json()
            assert body["closes"][-2] == 102.0
            assert body["observed_at"] == res_b_fix[0].bar_availability_ts
            assert body["lineage"]["content_refs"] == [expected_b_fix_ref]
        if mode == "dual":
            assert snap.snapshot_current_stats()["mismatch_count"] == 0

    _assert_b_twse_corrected()
    snap.reload()
    _assert_b_twse_corrected()


@pytest.mark.parametrize("mode", MODES)
def test_shared_path_stale_store_never_clobbers_or_withdraws_across_modes(
    tmp_path: Path, mode: str
) -> None:
    t_0900 = NOW
    t_0902 = NOW + timedelta(minutes=2)
    t_0905 = NOW + timedelta(minutes=5)

    # Subcase A: A publishes 2330.TWSE (09:00Z), B publishes 2330.TPEX (09:02Z),
    # A reruns original TWSE (unchanged=True) at 09:05Z WITHOUT reload().
    path_a = tmp_path / f"shared-a-{mode}.jsonl"
    store_a = LatestMarketSnapshotStore(path_a, store_mode=mode)
    store_b = LatestMarketSnapshotStore(path_a, store_mode=mode)
    istore_a = _store(tmp_path / "intraday-shared-a")
    istore_a.put_symbol_day("2330.TWSE", DAY, _bars("2330.TWSE", DAY, close=104.0))
    istore_a.put_symbol_day("2330.TPEX", DAY, _bars("2330.TPEX", DAY, close=104.0))
    off_twse = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "off_shared_twse",
            [_line(_quote("2330.TWSE", day=DAY, close=104.0, high=110.0, low=95.0, open=100.0))],
            day=DAY,
        ),
        reader="run_files",
    )
    off_tpex = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "off_shared_tpex",
            [_line(_quote("2330.TPEX", day=DAY, close=104.0, high=110.0, low=95.0, open=100.0))],
            day=DAY,
        ),
        reader="run_files",
    )

    res_a1 = reconcile_day(
        istore_a, off_twse, DAY, CFG, symbols=["2330.TWSE"], clock=lambda: t_0900, snapshot_store=store_a
    )
    assert [r.outcome for r in res_a1] == ["pass"] and res_a1[0].reconciled_at == "2026-11-10T09:00:00Z"

    res_b1 = reconcile_day(
        istore_a, off_tpex, DAY, CFG, symbols=["2330.TPEX"], clock=lambda: t_0902, snapshot_store=store_b
    )
    assert [r.outcome for r in res_b1] == ["pass"] and res_b1[0].reconciled_at == "2026-11-10T09:02:00Z"
    tpex_sha = res_b1[0].source_refs["minute"]["shard_sha256"]
    expected_tpex_ref = f"intraday-store://tw_price_1m/{DAY}/2330.TPEX?sha256={tpex_sha}"

    lines_before_a = _journal_line_count(store_a) if mode != "sqlite" else None
    changes_before_a = store_a._backend.total_changes() if mode != "journal" else None
    rep_a_rerun: dict[str, Any] = {}
    res_a_rerun = reconcile_day(
        istore_a,
        off_twse,
        DAY,
        CFG,
        symbols=["2330.TWSE"],
        clock=lambda: t_0905,
        snapshot_store=store_a,
        projection_report=rep_a_rerun,
    )
    assert [r.outcome for r in res_a_rerun] == ["pass"] and res_a_rerun[0].unchanged is True
    assert rep_a_rerun["projected_symbol_days"] == 0
    assert rep_a_rerun["updated_snapshot_count"] == 0
    assert rep_a_rerun["withdrawn"] == []
    assert rep_a_rerun["withheld"] == [
        {"symbol": "2330.TWSE", "session_date": DAY, "reason": "superseded_by_newer_source"}
    ]
    if mode != "sqlite":
        assert _journal_line_count(store_a) == lines_before_a
    if mode != "journal":
        assert store_a._backend.total_changes() == changes_before_a

    fresh_a = LatestMarketSnapshotStore(path_a, store_mode=mode)
    for label, s in (("store_a", store_a), ("store_b", store_b), ("reloaded", fresh_a)):
        assert "2330.TPEX" in s.live_symbols(MINUTE_SNAPSHOT_DATASET), (mode, label)
        assert "2330.TWSE" not in s.live_symbols(MINUTE_SNAPSHOT_DATASET), (mode, label)
        for alias in ("2330", "2330.TPEX", "2330.TWO"):
            got = s.get(alias, MINUTE_SNAPSHOT_DATASET)
            assert got is not None, (mode, label, alias)
            assert got.observed_at == res_b1[0].bar_availability_ts, (mode, label, alias)
            assert got.lineage["content_refs"] == [expected_tpex_ref], (mode, label, alias)
        for bad in ("2330.TWSE", "2330.TW"):
            assert s.get(bad, MINUTE_SNAPSHOT_DATASET) is None, (mode, label, bad)
        if mode == "dual":
            assert s.snapshot_current_stats()["mismatch_count"] == 0, (mode, label)

    # Subcase B: fresh empty A/B; only B publishes 2330.TWSE; A gets minute_missing for bare 2330 WITHOUT reload().
    path_b = tmp_path / f"shared-b-{mode}.jsonl"
    empty_a = LatestMarketSnapshotStore(path_b, store_mode=mode)
    writer_b = LatestMarketSnapshotStore(path_b, store_mode=mode)
    istore_b = _store(tmp_path / "intraday-shared-b")
    istore_b.put_symbol_day("2330.TWSE", DAY, _bars("2330.TWSE", DAY, close=104.0))

    res_b_pub = reconcile_day(
        istore_b, off_twse, DAY, CFG, symbols=["2330.TWSE"], clock=lambda: t_0900, snapshot_store=writer_b
    )
    assert [r.outcome for r in res_b_pub] == ["pass"]
    twse_sha = res_b_pub[0].source_refs["minute"]["shard_sha256"]
    expected_twse_ref = f"intraday-store://tw_price_1m/{DAY}/2330.TWSE?sha256={twse_sha}"

    lines_before_b = _journal_line_count(empty_a) if mode != "sqlite" else None
    changes_before_b = empty_a._backend.total_changes() if mode != "journal" else None
    rep_b_miss: dict[str, Any] = {}
    res_a_miss = reconcile_day(
        istore_b,
        off_twse,
        DAY,
        CFG,
        symbols=["2330"],
        clock=lambda: t_0905,
        snapshot_store=empty_a,
        projection_report=rep_b_miss,
    )
    assert [r.outcome for r in res_a_miss] == ["minute_missing"]
    assert rep_b_miss["projected_symbol_days"] == 0
    assert rep_b_miss["updated_snapshot_count"] == 0
    assert rep_b_miss["withdrawn"] == []
    if mode != "sqlite":
        assert _journal_line_count(empty_a) == lines_before_b
    if mode != "journal":
        assert empty_a._backend.total_changes() == changes_before_b

    fresh_b = LatestMarketSnapshotStore(path_b, store_mode=mode)
    for label, s in (("empty_a", empty_a), ("writer_b", writer_b), ("reloaded", fresh_b)):
        assert s.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TWSE"], (mode, label)
        for alias in ("2330", "2330.TWSE", "2330.TW"):
            got = s.get(alias, MINUTE_SNAPSHOT_DATASET)
            assert got is not None, (mode, label, alias)
            assert got.observed_at == res_b_pub[0].bar_availability_ts, (mode, label, alias)
            assert got.lineage["content_refs"] == [expected_twse_ref], (mode, label, alias)
        for bad in ("2330.TPEX", "2330.TWO"):
            assert s.get(bad, MINUTE_SNAPSHOT_DATASET) is None, (mode, label, bad)
        if mode == "dual":
            assert s.snapshot_current_stats()["mismatch_count"] == 0, (mode, label)


@pytest.mark.parametrize("mode", MODES)
def test_minute_reprojection_updates_observed_at_once_and_preserves_multiday_and_daily_semantics(
    tmp_path: Path, monkeypatch: Any, mode: str
) -> None:
    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", mode)
    module = _load_source_main(monkeypatch, tmp_path / "svc")
    client = TestClient(module.app)
    snap = module.runtime.latest_market_snapshot_store
    istore = _store(tmp_path / "intraday")

    t_0900 = NOW
    t_0906 = NOW + timedelta(minutes=6)
    t_0910 = NOW + timedelta(minutes=10)

    # Subcase A: 271 bars 2330 + 2330.TWSE; only official available_time changes 06:30Z -> 09:04Z.
    istore.put_symbol_day("2330", DAY, _bars("2330", DAY, close=104.0))
    off_v1 = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "off_avail_v1",
            [
                _line(
                    _quote(
                        "2330.TWSE",
                        day=DAY,
                        close=104.0,
                        high=110.0,
                        low=95.0,
                        open=100.0,
                        available_time=f"{DAY}T06:30:00Z",
                    )
                )
            ],
            day=DAY,
        ),
        reader="run_files",
    )
    off_v2 = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "off_avail_v2",
            [
                _line(
                    _quote(
                        "2330.TWSE",
                        day=DAY,
                        close=104.0,
                        high=110.0,
                        low=95.0,
                        open=100.0,
                        available_time=f"{DAY}T09:04:00Z",
                    )
                )
            ],
            day=DAY,
        ),
        reader="run_files",
    )

    rep1: dict[str, Any] = {}
    res1 = reconcile_day(
        istore, off_v1, DAY, CFG, symbols=["2330"], clock=lambda: t_0900, snapshot_store=snap, projection_report=rep1
    )
    assert [r.outcome for r in res1] == ["pass"] and res1[0].unchanged is False
    assert res1[0].bar_availability_ts == f"{DAY}T09:00:00Z"
    assert rep1["updated_snapshot_count"] == 1
    assert _get(client, "2330").json()["observed_at"] == f"{DAY}T09:00:00Z"

    rep2: dict[str, Any] = {}
    res2 = reconcile_day(
        istore, off_v2, DAY, CFG, symbols=["2330"], clock=lambda: t_0906, snapshot_store=snap, projection_report=rep2
    )
    assert [r.outcome for r in res2] == ["pass"] and res2[0].unchanged is False
    assert res2[0].bar_availability_ts == f"{DAY}T09:06:00Z"
    assert rep2["updated_snapshot_count"] == 1
    assert rep2["withdrawn"] == []

    def _assert_obs_0906() -> None:
        for alias in ("2330", "2330.TW", "2330.TWSE"):
            resp = _get(client, alias)
            assert resp.status_code == 200, (mode, alias, resp.text)
            assert resp.json()["observed_at"] == f"{DAY}T09:06:00Z", (mode, alias)
        for bad in ("2330.TPEX", "2330.TWO"):
            assert _get(client, bad).status_code == 404, (mode, bad)
        if mode == "dual":
            assert snap.snapshot_current_stats()["mismatch_count"] == 0

    _assert_obs_0906()
    snap.reload()
    _assert_obs_0906()

    # Identical rerun at 09:10Z writes zero and keeps 09:06Z.
    lines_before_rerun = _journal_line_count(snap) if mode != "sqlite" else None
    changes_before_rerun = snap._backend.total_changes() if mode != "journal" else None
    rep3: dict[str, Any] = {}
    res3 = reconcile_day(
        istore, off_v2, DAY, CFG, symbols=["2330"], clock=lambda: t_0910, snapshot_store=snap, projection_report=rep3
    )
    assert [r.outcome for r in res3] == ["pass"] and res3[0].unchanged is True
    assert res3[0].bar_availability_ts == f"{DAY}T09:06:00Z"
    assert rep3["updated_snapshot_count"] == 0
    assert rep3["withdrawn"] == []
    if mode != "sqlite":
        assert _journal_line_count(snap) == lines_before_rerun
    if mode != "journal":
        assert snap._backend.total_changes() == changes_before_rerun
    snap.reload()
    _assert_obs_0906()

    # Subcase B1: evicted historical day (max_closes=60) never bumps observed_at of retained newer day.
    day2 = "2026-11-11"
    evict_path = tmp_path / f"evict-{mode}.jsonl"
    evict_snap = LatestMarketSnapshotStore(evict_path, max_closes=60, store_mode=mode)
    istore_ev = _store(tmp_path / "intraday-evict")
    istore_ev.put_symbol_day("2330", DAY, _bars("2330", DAY, close=104.0))
    istore_ev.put_symbol_day("2330", day2, _bars("2330", day2, close=110.0))
    off_d2 = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "off_evict_d2",
            [
                _line(
                    _quote(
                        "2330.TWSE",
                        day=day2,
                        close=110.0,
                        high=110.0,
                        low=95.0,
                        open=100.0,
                        available_time=f"{day2}T06:30:00Z",
                    )
                )
            ],
            day=day2,
        ),
        reader="run_files",
    )
    reconcile_day(istore_ev, off_v1, DAY, CFG, symbols=["2330"], clock=lambda: t_0900, snapshot_store=evict_snap)
    res_ev_d2 = reconcile_day(
        istore_ev,
        off_d2,
        day2,
        CFG,
        symbols=["2330"],
        clock=lambda: t_0900 + timedelta(days=1),
        snapshot_store=evict_snap,
    )
    assert [r.outcome for r in res_ev_d2] == ["pass"]
    ev_d2_obs = res_ev_d2[0].bar_availability_ts
    assert ev_d2_obs == f"{day2}T09:00:00Z"

    lines_before_ev = _journal_line_count(evict_snap) if mode != "sqlite" else None
    changes_before_ev = evict_snap._backend.total_changes() if mode != "journal" else None
    rep_ev_old: dict[str, Any] = {}
    res_ev_old = reconcile_day(
        istore_ev,
        off_v2,
        DAY,
        CFG,
        symbols=["2330"],
        clock=lambda: t_0900 + timedelta(days=1, minutes=30),
        snapshot_store=evict_snap,
        projection_report=rep_ev_old,
    )
    assert [r.outcome for r in res_ev_old] == ["pass"] and res_ev_old[0].unchanged is False
    assert rep_ev_old["updated_snapshot_count"] == 0
    if mode != "sqlite":
        assert _journal_line_count(evict_snap) == lines_before_ev
    if mode != "journal":
        assert evict_snap._backend.total_changes() == changes_before_ev
    evict_snap.reload()
    got_ev = evict_snap.get("2330.TWSE", MINUTE_SNAPSHOT_DATASET)
    assert got_ev is not None and got_ev.observed_at == ev_d2_obs
    assert all(taipei_date(pt.event_time) == day2 for pt in got_ev.points)
    if mode == "dual":
        assert evict_snap.snapshot_current_stats()["mismatch_count"] == 0

    # Subcase B2: retained multi-day (max_closes=600) preserves monotonic observed_at without backdating.
    keep_path = tmp_path / f"keep-{mode}.jsonl"
    keep_snap = LatestMarketSnapshotStore(keep_path, max_closes=600, store_mode=mode)
    istore_keep = _store(tmp_path / "intraday-keep")
    istore_keep.put_symbol_day("2330", DAY, _bars("2330", DAY, close=104.0))
    istore_keep.put_symbol_day("2330", day2, _bars("2330", day2, close=110.0))
    off_d1_v3 = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "off_keep_d1_v3",
            [
                _line(
                    _quote(
                        "2330.TWSE",
                        day=DAY,
                        close=104.0,
                        high=110.0,
                        low=95.0,
                        open=100.0,
                        available_time=f"{day2}T09:20:00Z",
                    )
                )
            ],
            day=DAY,
        ),
        reader="run_files",
    )
    reconcile_day(istore_keep, off_v1, DAY, CFG, symbols=["2330"], clock=lambda: t_0900, snapshot_store=keep_snap)
    reconcile_day(
        istore_keep,
        off_d2,
        day2,
        CFG,
        symbols=["2330"],
        clock=lambda: t_0900 + timedelta(days=1),
        snapshot_store=keep_snap,
    )
    # Earlier DAY1 update (09:06Z < DAY2 09:00Z) keeps DAY2's observed_at with 0 writes.
    lines_keep_early = _journal_line_count(keep_snap) if mode != "sqlite" else None
    changes_keep_early = keep_snap._backend.total_changes() if mode != "journal" else None
    rep_keep_early: dict[str, Any] = {}
    reconcile_day(
        istore_keep,
        off_v2,
        DAY,
        CFG,
        symbols=["2330"],
        clock=lambda: t_0906,
        snapshot_store=keep_snap,
        projection_report=rep_keep_early,
    )
    assert rep_keep_early["updated_snapshot_count"] == 0
    if mode != "sqlite":
        assert _journal_line_count(keep_snap) == lines_keep_early
    if mode != "journal":
        assert keep_snap._backend.total_changes() == changes_keep_early
    assert keep_snap.get("2330.TWSE", MINUTE_SNAPSHOT_DATASET).observed_at == f"{day2}T09:00:00Z"

    # Later DAY1 update (DAY2 09:30Z > DAY2 09:00Z) advances observed_at once keeping both days.
    rep_keep_late: dict[str, Any] = {}
    reconcile_day(
        istore_keep,
        off_d1_v3,
        DAY,
        CFG,
        symbols=["2330"],
        clock=lambda: t_0900 + timedelta(days=1, minutes=30),
        snapshot_store=keep_snap,
        projection_report=rep_keep_late,
    )
    assert rep_keep_late["updated_snapshot_count"] == 1
    keep_snap.reload()
    got_keep = keep_snap.get("2330.TWSE", MINUTE_SNAPSHOT_DATASET)
    assert got_keep is not None and len(got_keep.points) == 542
    assert got_keep.observed_at == f"{day2}T09:30:00Z"

    # Identical rerun at DAY2 09:40Z writes zero and keeps DAY2 09:30Z.
    lines_keep_idem = _journal_line_count(keep_snap) if mode != "sqlite" else None
    changes_keep_idem = keep_snap._backend.total_changes() if mode != "journal" else None
    rep_keep_idem: dict[str, Any] = {}
    res_keep_idem = reconcile_day(
        istore_keep,
        off_d1_v3,
        DAY,
        CFG,
        symbols=["2330"],
        clock=lambda: t_0900 + timedelta(days=1, minutes=40),
        snapshot_store=keep_snap,
        projection_report=rep_keep_idem,
    )
    assert [r.outcome for r in res_keep_idem] == ["pass"] and res_keep_idem[0].unchanged is True
    assert rep_keep_idem["updated_snapshot_count"] == 0
    if mode != "sqlite":
        assert _journal_line_count(keep_snap) == lines_keep_idem
    if mode != "journal":
        assert keep_snap._backend.total_changes() == changes_keep_idem
    if mode == "dual":
        assert keep_snap.snapshot_current_stats()["mismatch_count"] == 0

    # Subcase C: tw_price_daily identical re-ingest with later observed_at still writes zero across all 3 modes.
    daily_rec = [_daily_record("2330.TWSE", day=DAY, close=104.0)]
    d1 = keep_snap.append_normalized_records(
        daily_rec,
        ingest_run_id="daily-obs-idem",
        observed_at=f"{DAY}T09:00:00Z",
        dataset=DAILY_SNAPSHOT_DATASET,
    )
    assert d1["updated_snapshot_count"] == 1
    lines_daily = _journal_line_count(keep_snap) if mode != "sqlite" else None
    changes_daily = keep_snap._backend.total_changes() if mode != "journal" else None
    d2 = keep_snap.append_normalized_records(
        daily_rec,
        ingest_run_id="daily-obs-idem",
        observed_at=f"{DAY}T12:00:00Z",
        dataset=DAILY_SNAPSHOT_DATASET,
    )
    assert d2["updated_snapshot_count"] == 0
    if mode != "sqlite":
        assert _journal_line_count(keep_snap) == lines_daily
    if mode != "journal":
        assert keep_snap._backend.total_changes() == changes_daily
    assert keep_snap.get("2330.TWSE", DAILY_SNAPSHOT_DATASET).observed_at == f"{DAY}T09:00:00Z"


@pytest.mark.parametrize("mode", MODES)
def test_interleaved_projection_stale_candidate_rechecked_under_lock_across_modes(
    tmp_path: Path, monkeypatch: Any, mode: str
) -> None:
    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", mode)
    bars = _bars("2330", DAY, close=104.0)
    expected_closes = [r["close"] for r in bars][-60:]
    off_twse = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "off_il_twse",
            [_line(_quote("2330.TWSE", day=DAY, close=104.0, high=110.0, low=95.0, open=100.0))],
            day=DAY,
        ),
        reader="run_files",
    )
    off_tpex = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "off_il_tpex",
            [_line(_quote("2330.TPEX", day=DAY, close=104.0, high=110.0, low=95.0, open=100.0))],
            day=DAY,
        ),
        reader="run_files",
    )
    off_fail = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "off_il_fail",
            [_line(_quote("2330.TWSE", day=DAY, close=150.0, high=150.0, low=95.0, open=100.0))],
            day=DAY,
        ),
        reader="run_files",
    )

    # Subcase 1a: A prepares 2330.TWSE (09:00Z) and pauses right before run_minute_projection_transaction;
    # B corrects to 2330.TPEX (09:05Z) and completes projection; then A resumes.
    module_a = _load_source_main(monkeypatch, tmp_path / "svc_a")
    client_a = TestClient(module_a.app)
    store_b = module_a.runtime.latest_market_snapshot_store
    store_a = LatestMarketSnapshotStore(store_b.path, store_mode=mode)
    istore_a = _store(tmp_path / "intraday_a")
    istore_a.put_symbol_day("2330", DAY, bars)

    rep_b: dict[str, Any] = {}
    res_b_holder: dict[str, Any] = {}
    after_b_counts: dict[str, int | None] = {}
    orig_txn_a = store_a.run_minute_projection_transaction

    def _paused_txn_a(fn: Any, *, may_write: bool = True) -> Any:
        res_b_holder["results"] = reconcile_day(
            istore_a,
            off_tpex,
            DAY,
            CFG,
            symbols=["2330"],
            clock=lambda: NOW + timedelta(minutes=5),
            snapshot_store=store_b,
            projection_report=rep_b,
        )
        after_b_counts["lines"] = _journal_line_count(store_b) if mode != "sqlite" else None
        after_b_counts["changes"] = store_b._backend.total_changes() if mode != "journal" else None
        after_b_counts["changes_a"] = store_a._backend.total_changes() if mode != "journal" else None
        return orig_txn_a(fn, may_write=may_write)

    monkeypatch.setattr(store_a, "run_minute_projection_transaction", _paused_txn_a)
    rep_a: dict[str, Any] = {}
    res_a = reconcile_day(
        istore_a,
        off_twse,
        DAY,
        CFG,
        symbols=["2330"],
        clock=lambda: NOW,
        snapshot_store=store_a,
        projection_report=rep_a,
    )
    assert [r.outcome for r in res_a] == ["pass"] and res_a[0].official_market == "TWSE"
    res_b = res_b_holder["results"]
    assert [r.outcome for r in res_b] == ["pass"] and res_b[0].official_market == "TPEX"
    assert rep_a["projected_symbol_days"] == 0
    assert rep_a["updated_snapshot_count"] == 0
    assert rep_a["withdrawn"] == []
    assert rep_a["withheld"] == [{"symbol": "2330", "session_date": DAY, "reason": "stale_reconciliation_result"}]
    if mode != "sqlite":
        assert _journal_line_count(store_b) == after_b_counts["lines"]
    if mode != "journal":
        assert store_b._backend.total_changes() == after_b_counts["changes"]
        assert store_a._backend.total_changes() == after_b_counts["changes_a"]
    rec_a = read_record(istore_a, "2330", DAY)
    assert rec_a is not None and rec_a["reconciled_at"] == "2026-11-10T09:05:00Z"

    def _assert_1a(stage: str) -> None:
        fresh_a = LatestMarketSnapshotStore(store_b.path, store_mode=mode)
        for label, s in (("store_a", store_a), ("store_b", store_b), ("fresh", fresh_a)):
            assert s.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TPEX"], (mode, stage, label)
            for bad in ("2330.TWSE", "2330.TW"):
                assert s.get(bad, MINUTE_SNAPSHOT_DATASET) is None, (mode, stage, label, bad)
            if mode == "dual":
                assert s.snapshot_current_stats()["mismatch_count"] == 0, (mode, stage, label)
        for alias in ("2330", "2330.TPEX", "2330.TWO"):
            resp = _get(client_a, alias)
            assert resp.status_code == 200, (mode, stage, alias, resp.text)
            body = resp.json()
            assert body["closes"] == expected_closes
            assert body["observed_at"] == res_b[0].bar_availability_ts
        for bad in ("2330.TWSE", "2330.TW"):
            assert _get(client_a, bad).status_code == 404, (mode, stage, bad)

    _assert_1a("before_reload")
    store_a.reload()
    store_b.reload()
    _assert_1a("after_reload")

    # Subcase 1b: TWSE is published; A reruns pass and pauses before run_minute_projection_transaction;
    # B fails with official close=150 (quarantining and withdrawing); then A resumes.
    module_b = _load_source_main(monkeypatch, tmp_path / "svc_b")
    client_b = TestClient(module_b.app)
    store_b2 = module_b.runtime.latest_market_snapshot_store
    store_a2 = LatestMarketSnapshotStore(store_b2.path, store_mode=mode)
    istore_b = _store(tmp_path / "intraday_b")
    istore_b.put_symbol_day("2330", DAY, bars)

    res_pub = reconcile_day(
        istore_b, off_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=store_b2
    )
    assert [r.outcome for r in res_pub] == ["pass"]
    if mode == "sqlite":
        # Wait for the initial throttled compat export so s.jsonl holds the stale 2330.TWSE snapshot
        # before quarantine withdraws the last row from SQLite.
        _wait_for_compat_export(store_b2)
        assert "2330.TWSE" in store_b2.path.read_text(encoding="utf-8")
    for alias in ("2330", "2330.TWSE"):
        resp = _get(client_b, alias)
        assert resp.status_code == 200 and len(resp.json()["closes"]) == 60

    rep_b_fail: dict[str, Any] = {}
    after_fail_counts: dict[str, int | None] = {}
    orig_txn_a2 = store_a2.run_minute_projection_transaction

    def _paused_txn_a2(fn: Any, *, may_write: bool = True) -> Any:
        res_b_fail = reconcile_day(
            istore_b,
            off_fail,
            DAY,
            CFG,
            symbols=["2330"],
            clock=lambda: NOW + timedelta(minutes=5),
            snapshot_store=store_b2,
            projection_report=rep_b_fail,
        )
        assert [r.outcome for r in res_b_fail] == ["fail"]
        assert read_reconciled_rows(istore_b, "2330", DAY) == []
        after_fail_counts["lines"] = _journal_line_count(store_b2) if mode != "sqlite" else None
        after_fail_counts["changes"] = store_b2._backend.total_changes() if mode != "journal" else None
        after_fail_counts["changes_a2"] = store_a2._backend.total_changes() if mode != "journal" else None
        return orig_txn_a2(fn, may_write=may_write)

    monkeypatch.setattr(store_a2, "run_minute_projection_transaction", _paused_txn_a2)
    rep_a_rerun: dict[str, Any] = {}
    res_a_rerun = reconcile_day(
        istore_b,
        off_twse,
        DAY,
        CFG,
        symbols=["2330"],
        clock=lambda: NOW + timedelta(minutes=2),
        snapshot_store=store_a2,
        projection_report=rep_a_rerun,
    )
    assert [r.outcome for r in res_a_rerun] == ["pass"] and res_a_rerun[0].unchanged is True
    assert rep_a_rerun["projected_symbol_days"] == 0
    assert rep_a_rerun["updated_snapshot_count"] == 0
    assert rep_a_rerun["withdrawn"] == []
    assert rep_a_rerun["withheld"] == [{"symbol": "2330", "session_date": DAY}]
    if mode != "sqlite":
        assert _journal_line_count(store_b2) == after_fail_counts["lines"]
    if mode != "journal":
        assert store_b2._backend.total_changes() == after_fail_counts["changes"]
        assert store_a2._backend.total_changes() == after_fail_counts["changes_a2"]
    assert read_reconciled_rows(istore_b, "2330", DAY) == []

    def _assert_1b(stage: str, *, check_fresh: bool) -> None:
        stores: list[tuple[str, LatestMarketSnapshotStore]] = [("store_a2", store_a2), ("store_b2", store_b2)]
        if check_fresh:
            stores.append(("fresh", LatestMarketSnapshotStore(store_b2.path, store_mode=mode)))
        for label, s in stores:
            assert s.live_symbols(MINUTE_SNAPSHOT_DATASET) == [], (mode, stage, label)
            for sym in ("2330", "2330.TWSE", "2330.TW", "2330.TPEX", "2330.TWO"):
                assert s.get(sym, MINUTE_SNAPSHOT_DATASET) is None, (mode, stage, label, sym)
            if mode == "dual":
                assert s.snapshot_current_stats()["mismatch_count"] == 0, (mode, stage, label)
        for sym in ("2330", "2330.TWSE", "2330.TW", "2330.TPEX", "2330.TWO"):
            assert _get(client_b, sym).status_code == 404, (mode, stage, sym)

    _assert_1b("before_reload", check_fresh=False)
    store_a2.reload()
    store_b2.reload()
    # Reopen directly without flush_export(): even in sqlite mode with export_min_interval_seconds=3600
    # and a stale compat export still holding 2330.TWSE, the initialized empty DB must stay empty.
    _assert_1b("after_reload", check_fresh=True)


def test_dual_mode_shadow_apply_serialized_under_flock_across_instances(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", "dual")
    module = _load_source_main(monkeypatch, tmp_path / "svc")
    client = TestClient(module.app)
    store_a = module.runtime.latest_market_snapshot_store
    store_b = LatestMarketSnapshotStore(store_a.path, store_mode="dual")
    istore = _store(tmp_path / "intraday")
    bars = _bars("2330", DAY, close=104.0)
    expected_closes = [r["close"] for r in bars][-60:]
    istore.put_symbol_day("2330", DAY, bars)

    off_twse = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "off_dual_twse",
            [_line(_quote("2330.TWSE", day=DAY, close=104.0, high=110.0, low=95.0, open=100.0))],
            day=DAY,
        ),
        reader="run_files",
    )
    off_tpex = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "off_dual_tpex",
            [_line(_quote("2330.TPEX", day=DAY, close=104.0, high=110.0, low=95.0, open=100.0))],
            day=DAY,
        ),
        reader="run_files",
    )

    a_in_shadow = threading.Event()
    release_a = threading.Event()
    b_entered_txn = threading.Event()
    b_finished = threading.Event()
    apply_order: list[str] = []
    lock_held_in_shadow: list[bool] = []
    thread_results: dict[str, Any] = {}
    thread_errors: list[tuple[str, BaseException]] = []

    orig_shadow_a = store_a._shadow_apply
    orig_shadow_b = store_b._shadow_apply
    orig_txn_b = store_b.run_minute_projection_transaction

    def _wrapped_shadow_a(upserts: Any, deletes: Any) -> None:
        probe_fd = os.open(store_a.path, os.O_RDWR)
        try:
            try:
                fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                lock_held_in_shadow.append(True)
            else:
                fcntl.flock(probe_fd, fcntl.LOCK_UN)
                lock_held_in_shadow.append(False)
        finally:
            os.close(probe_fd)
        a_in_shadow.set()
        release_a.wait(5.0)
        apply_order.append("A")
        orig_shadow_a(upserts, deletes)

    def _wrapped_txn_b(fn: Any, *, may_write: bool = True) -> Any:
        b_entered_txn.set()
        return orig_txn_b(fn, may_write=may_write)

    def _wrapped_shadow_b(upserts: Any, deletes: Any) -> None:
        apply_order.append("B")
        orig_shadow_b(upserts, deletes)

    monkeypatch.setattr(store_a, "_shadow_apply", _wrapped_shadow_a)
    monkeypatch.setattr(store_b, "run_minute_projection_transaction", _wrapped_txn_b)
    monkeypatch.setattr(store_b, "_shadow_apply", _wrapped_shadow_b)

    def _run_a() -> None:
        try:
            thread_results["A"] = reconcile_day(
                istore, off_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=store_a
            )
        except BaseException as exc:  # pragma: no cover - surfaced by assertion below
            thread_errors.append(("A", exc))

    def _run_b() -> None:
        try:
            thread_results["B"] = reconcile_day(
                istore,
                off_tpex,
                DAY,
                CFG,
                symbols=["2330"],
                clock=lambda: NOW + timedelta(minutes=5),
                snapshot_store=store_b,
            )
        except BaseException as exc:  # pragma: no cover - surfaced by assertion below
            thread_errors.append(("B", exc))
        finally:
            b_finished.set()

    t_a = threading.Thread(target=_run_a, name="dual-shadow-a")
    t_b = threading.Thread(target=_run_b, name="dual-shadow-b")
    try:
        t_a.start()
        assert a_in_shadow.wait(5.0), "thread A never entered _shadow_apply"
        t_b.start()
        assert b_entered_txn.wait(5.0), "thread B never entered run_minute_projection_transaction"
        assert not b_finished.wait(0.15), "thread B bypassed flock while thread A was in _shadow_apply"
    finally:
        release_a.set()
        t_a.join(timeout=10.0)
        if t_b.ident is not None:
            t_b.join(timeout=10.0)

    assert not thread_errors, thread_errors
    assert lock_held_in_shadow == [True]
    assert apply_order == ["A", "B"]
    res_b = thread_results["B"]
    assert [r.outcome for r in res_b] == ["pass"] and res_b[0].official_market == "TPEX"

    # Before reload(): SQLite already reflects TPEX only (no stale TWSE resurrection).
    assert store_a.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TPEX"]
    assert store_b.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TPEX"]
    bare_before = _get(client, "2330")
    assert bare_before.status_code == 200, bare_before.text
    bare_before_body = bare_before.json()
    assert bare_before_body["closes"] == expected_closes
    assert bare_before_body["observed_at"] == res_b[0].bar_availability_ts
    for alias in ("2330.TPEX", "2330.TWO"):
        resp = _get(client, alias)
        assert resp.status_code == 200, (alias, resp.text)
        assert _body_without_symbol(resp.json()) == _body_without_symbol(bare_before_body)
    for stale in ("2330.TWSE", "2330.TW"):
        assert _get(client, stale).status_code == 404, stale
    for alias in ("2330", "2330.TPEX", "2330.TWO"):
        got = store_b.get(alias, MINUTE_SNAPSHOT_DATASET)
        assert got is not None and got.observed_at == res_b[0].bar_availability_ts
    for stale in ("2330.TWSE", "2330.TW"):
        assert store_b.get(stale, MINUTE_SNAPSHOT_DATASET) is None
    assert store_b.snapshot_current_stats()["mismatch_count"] == 0

    # After reload(): all instances and HTTP agree with zero mismatches.
    store_a.reload()
    store_b.reload()
    fresh = LatestMarketSnapshotStore(store_a.path, store_mode="dual")
    for label, s in (("store_a", store_a), ("store_b", store_b), ("fresh", fresh)):
        assert s.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TPEX"], label
        assert s.snapshot_current_stats()["mismatch_count"] == 0, label
    for alias in ("2330", "2330.TPEX", "2330.TWO"):
        resp = _get(client, alias)
        assert resp.status_code == 200, ("after_reload", alias, resp.text)
        assert resp.json()["closes"] == expected_closes
        assert resp.json()["observed_at"] == res_b[0].bar_availability_ts
    for stale in ("2330.TWSE", "2330.TW"):
        assert _get(client, stale).status_code == 404, ("after_reload", stale)


def _wait_for_compat_export(store: LatestMarketSnapshotStore, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        stats = store.snapshot_current_stats()
        if stats.get("last_export_at") is not None and not store._export_lock.locked():
            return
        time.sleep(0.02)
    raise AssertionError(f"compat export did not finish within {timeout}s: {store.snapshot_current_stats()}")


@pytest.mark.parametrize("mode", MODES)
def test_out_of_batch_newer_source_protected_from_ambiguous_and_conflicting_withdrawals_across_modes(
    tmp_path: Path, monkeypatch: Any, mode: str
) -> None:
    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", mode)

    # Subcase A: Ambiguity protection when older shards rerun without the newer published owner.
    module_a = _load_source_main(monkeypatch, tmp_path / "svc_a")
    client_a = TestClient(module_a.app)
    snap_a = module_a.runtime.latest_market_snapshot_store
    istore_a = _store(tmp_path / "intraday_a")
    off_twse = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "off_twse",
            [_line(_quote("2330.TWSE", day=DAY, close=104.0, high=110.0, low=95.0, open=100.0))],
            day=DAY,
        ),
        reader="run_files",
    )
    istore_a.put_symbol_day("2330", DAY, _bars_with_penultimate_close("2330", DAY, penultimate=101.0, last=104.0))
    istore_a.put_symbol_day(
        "2330.TW", DAY, _bars_with_penultimate_close("2330.TW", DAY, penultimate=102.0, last=104.0)
    )
    istore_a.put_symbol_day(
        "2330.TWSE", DAY, _bars_with_penultimate_close("2330.TWSE", DAY, penultimate=103.0, last=104.0)
    )

    res_0900 = reconcile_day(
        istore_a, off_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_a
    )
    res_0902 = reconcile_day(
        istore_a,
        off_twse,
        DAY,
        CFG,
        symbols=["2330.TW"],
        clock=lambda: NOW + timedelta(minutes=2),
        snapshot_store=snap_a,
    )
    res_0904 = reconcile_day(
        istore_a,
        off_twse,
        DAY,
        CFG,
        symbols=["2330.TWSE"],
        clock=lambda: NOW + timedelta(minutes=4),
        snapshot_store=snap_a,
    )
    assert [r.outcome for r in res_0900] == ["pass"]
    assert [r.outcome for r in res_0902] == ["pass"]
    assert [r.outcome for r in res_0904] == ["pass"] and res_0904[0].official_market == "TWSE"
    sha_0904 = res_0904[0].source_refs["minute"]["shard_sha256"]
    expected_ref_a = f"intraday-store://{MINUTE_SNAPSHOT_DATASET}/{DAY}/2330.TWSE?sha256={sha_0904}"

    if mode == "sqlite":
        _wait_for_compat_export(snap_a)
    lines_a = _journal_line_count(snap_a) if mode != "sqlite" else None
    changes_a = snap_a._backend.total_changes() if mode != "journal" else None

    rep_old_amb: dict[str, Any] = {}
    res_old_amb = reconcile_day(
        istore_a,
        off_twse,
        DAY,
        CFG,
        symbols=["2330", "2330.TW"],
        clock=lambda: NOW + timedelta(minutes=7),
        snapshot_store=snap_a,
        projection_report=rep_old_amb,
    )
    assert [r.outcome for r in res_old_amb] == ["pass", "pass"]
    assert all(r.unchanged is True for r in res_old_amb)
    assert rep_old_amb["projected_symbol_days"] == 0
    assert rep_old_amb["updated_snapshot_count"] == 0
    assert rep_old_amb["withdrawn"] == []
    assert rep_old_amb["withheld"] == [
        {"symbol": "2330", "session_date": DAY, "reason": "superseded_by_newer_source"},
        {"symbol": "2330.TW", "session_date": DAY, "reason": "superseded_by_newer_source"},
    ]
    if mode != "sqlite":
        assert _journal_line_count(snap_a) == lines_a
    if mode != "journal":
        assert snap_a._backend.total_changes() == changes_a

    def _assert_a_protected(stage: str) -> None:
        fresh = LatestMarketSnapshotStore(snap_a.path, store_mode=mode)
        for label, s in (("snap_a", snap_a), ("fresh", fresh)):
            assert s.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TWSE"], (mode, stage, label)
            if mode == "dual":
                assert s.snapshot_current_stats()["mismatch_count"] == 0, (mode, stage, label)
        for alias in ("2330", "2330.TW", "2330.TWSE"):
            resp = _get(client_a, alias)
            assert resp.status_code == 200, (mode, stage, alias, resp.text)
            body = resp.json()
            assert body["closes"][-2] == 103.0
            assert body["observed_at"] == res_0904[0].bar_availability_ts
            assert body["lineage"]["content_refs"] == [expected_ref_a]
        for wrong in ("2330.TPEX", "2330.TWO"):
            assert _get(client_a, wrong).status_code == 404, (mode, stage, wrong)
        assert len(read_reconciled_rows(istore_a, "2330.TWSE", DAY)) == 271

    _assert_a_protected("before_reload")
    snap_a.reload()
    _assert_a_protected("after_reload")

    # Subcase C: True same-batch ambiguity including the published owner still isolates and withdraws.
    rep_true_amb: dict[str, Any] = {}
    res_true_amb = reconcile_day(
        istore_a,
        off_twse,
        DAY,
        CFG,
        symbols=["2330", "2330.TWSE"],
        clock=lambda: NOW + timedelta(minutes=8),
        snapshot_store=snap_a,
        projection_report=rep_true_amb,
    )
    assert all(r.outcome == "pass" and r.unchanged is True for r in res_true_amb)
    assert rep_true_amb["projected_symbol_days"] == 0
    assert rep_true_amb["updated_snapshot_count"] == 0
    assert rep_true_amb["withheld"] == [
        {"symbol": "2330", "session_date": DAY, "reason": "ambiguous_minute_sources"},
        {"symbol": "2330.TWSE", "session_date": DAY, "reason": "ambiguous_minute_sources"},
    ]
    assert rep_true_amb["withdrawn"] == [
        {"symbol": "2330.TWSE", "session_date": DAY, "outcome": "ambiguous_minute_sources"}
    ]
    for stage in ("before_reload", "after_reload"):
        if stage == "after_reload":
            snap_a.reload()
        assert snap_a.live_symbols(MINUTE_SNAPSHOT_DATASET) == []
        for alias in ("2330", "2330.TW", "2330.TWSE", "2330.TPEX", "2330.TWO"):
            assert _get(client_a, alias).status_code == 404, (mode, stage, alias)
        if mode == "dual":
            assert snap_a.snapshot_current_stats()["mismatch_count"] == 0

    # Subcase B: Conflict protection when older conflicting-market shards rerun without newer published owner.
    module_b = _load_source_main(monkeypatch, tmp_path / "svc_b")
    client_b = TestClient(module_b.app)
    snap_b = module_b.runtime.latest_market_snapshot_store
    istore_b = _store(tmp_path / "intraday_b")
    off_tpex = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "off_tpex",
            [_line(_quote("2330.TPEX", day=DAY, close=104.0, high=110.0, low=95.0, open=100.0))],
            day=DAY,
        ),
        reader="run_files",
    )
    istore_b.put_symbol_day(
        "2330.TWSE", DAY, _bars_with_penultimate_close("2330.TWSE", DAY, penultimate=101.5, last=104.0)
    )
    istore_b.put_symbol_day(
        "2330.TPEX", DAY, _bars_with_penultimate_close("2330.TPEX", DAY, penultimate=102.5, last=104.0)
    )
    istore_b.put_symbol_day(
        "2330", DAY, _bars_with_penultimate_close("2330", DAY, penultimate=103.5, last=104.0)
    )
    res_c_twse = reconcile_day(
        istore_b, off_twse, DAY, CFG, symbols=["2330.TWSE"], clock=lambda: NOW, snapshot_store=snap_b
    )
    res_c_tpex = reconcile_day(
        istore_b,
        off_tpex,
        DAY,
        CFG,
        symbols=["2330.TPEX"],
        clock=lambda: NOW + timedelta(minutes=2),
        snapshot_store=snap_b,
    )
    res_c_bare = reconcile_day(
        istore_b,
        off_twse,
        DAY,
        CFG,
        symbols=["2330"],
        clock=lambda: NOW + timedelta(minutes=4),
        snapshot_store=snap_b,
    )
    assert [r.outcome for r in res_c_twse] == ["pass"] and res_c_twse[0].official_market == "TWSE"
    assert [r.outcome for r in res_c_tpex] == ["pass"] and res_c_tpex[0].official_market == "TPEX"
    assert [r.outcome for r in res_c_bare] == ["pass"] and res_c_bare[0].official_market == "TWSE"
    sha_c_bare = res_c_bare[0].source_refs["minute"]["shard_sha256"]
    expected_ref_b = f"intraday-store://{MINUTE_SNAPSHOT_DATASET}/{DAY}/2330?sha256={sha_c_bare}"

    if mode == "sqlite":
        _wait_for_compat_export(snap_b)
    lines_b = _journal_line_count(snap_b) if mode != "sqlite" else None
    changes_b = snap_b._backend.total_changes() if mode != "journal" else None

    rep_conf_old = project_reconciled_minute_snapshots(
        snap_b, [res_c_twse[0], res_c_tpex[0]], intraday_store=istore_b
    )
    assert rep_conf_old["projected_symbol_days"] == 0
    assert rep_conf_old["updated_snapshot_count"] == 0
    assert rep_conf_old["withdrawn"] == []
    assert rep_conf_old["withheld"] == [
        {"symbol": "2330.TPEX", "session_date": DAY, "reason": "superseded_by_newer_source"},
        {"symbol": "2330.TWSE", "session_date": DAY, "reason": "superseded_by_newer_source"},
    ]
    if mode != "sqlite":
        assert _journal_line_count(snap_b) == lines_b
    if mode != "journal":
        assert snap_b._backend.total_changes() == changes_b

    for stage in ("before_reload", "after_reload"):
        if stage == "after_reload":
            snap_b.reload()
        fresh_b = LatestMarketSnapshotStore(snap_b.path, store_mode=mode)
        for label, s in (("snap_b", snap_b), ("fresh_b", fresh_b)):
            assert s.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TWSE"], (mode, stage, label)
            if mode == "dual":
                assert s.snapshot_current_stats()["mismatch_count"] == 0, (mode, stage, label)
        for alias in ("2330", "2330.TW", "2330.TWSE"):
            resp = _get(client_b, alias)
            assert resp.status_code == 200, (mode, stage, alias, resp.text)
            body = resp.json()
            assert body["closes"][-2] == 103.5
            assert body["observed_at"] == res_c_bare[0].bar_availability_ts
            assert body["lineage"]["content_refs"] == [expected_ref_b]
        for wrong in ("2330.TPEX", "2330.TWO"):
            assert _get(client_b, wrong).status_code == 404, (mode, stage, wrong)
        assert len(read_reconciled_rows(istore_b, "2330", DAY)) == 271


def test_dual_mode_startup_and_reload_resync_share_flock_and_reverify_journal(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", "dual")
    bars = _bars("2330", DAY, close=104.0)
    off_twse = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "off_twse",
            [_line(_quote("2330.TWSE", day=DAY, close=104.0, high=110.0, low=95.0, open=100.0))],
            day=DAY,
        ),
        reader="run_files",
    )
    off_fail = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "off_fail",
            [_line(_quote("2330.TWSE", day=DAY, close=150.0, high=150.0, low=95.0, open=100.0))],
            day=DAY,
        ),
        reader="run_files",
    )

    # Subcase A: B.reload() reads journal, then A fails/quarantines/withdraws right before B._dual_resync().
    module_a = _load_source_main(monkeypatch, tmp_path / "svc_a")
    client_a = TestClient(module_a.app)
    store_a = module_a.runtime.latest_market_snapshot_store
    store_b = LatestMarketSnapshotStore(store_a.path, store_mode="dual")
    istore_a = _store(tmp_path / "intraday_a")
    istore_a.put_symbol_day("2330", DAY, bars)

    res_pub_a = reconcile_day(
        istore_a, off_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=store_a
    )
    assert [r.outcome for r in res_pub_a] == ["pass"]
    store_b.reload()
    assert _get(client_a, "2330").status_code == 200
    assert _get(client_a, "2330.TWSE").status_code == 200

    orig_resync_b = store_b._dual_resync
    lines_after_fail: dict[str, int] = {}

    def _interleaved_resync_b() -> Any:
        res_fail = reconcile_day(
            istore_a,
            off_fail,
            DAY,
            CFG,
            symbols=["2330"],
            clock=lambda: NOW + timedelta(minutes=5),
            snapshot_store=store_a,
        )
        assert [r.outcome for r in res_fail] == ["fail"]
        assert read_reconciled_rows(istore_a, "2330", DAY) == []
        assert _get(client_a, "2330").status_code == 404
        assert _get(client_a, "2330.TWSE").status_code == 404
        lines_after_fail["count"] = _journal_line_count(store_a)
        return orig_resync_b()

    monkeypatch.setattr(store_b, "_dual_resync", _interleaved_resync_b)
    reloaded = store_b.reload()
    monkeypatch.setattr(store_b, "_dual_resync", orig_resync_b)
    assert reloaded == {}
    assert _journal_line_count(store_a) == lines_after_fail["count"]
    assert read_reconciled_rows(istore_a, "2330", DAY) == []
    for stage in ("after_interleaved_reload", "after_second_reload"):
        if stage == "after_second_reload":
            store_a.reload()
            store_b.reload()
        fresh_a = LatestMarketSnapshotStore(store_a.path, store_mode="dual")
        for label, s in (("store_a", store_a), ("store_b", store_b), ("fresh_a", fresh_a)):
            assert s.live_symbols(MINUTE_SNAPSHOT_DATASET) == [], (stage, label)
            assert s.snapshot_current_stats()["mismatch_count"] == 0, (stage, label)
        assert _get(client_a, "2330").status_code == 404, stage
        assert _get(client_a, "2330.TWSE").status_code == 404, stage

    # Subcase B: startup __init__ interleaving between _reload_journal() and _dual_resync().
    module_b = _load_source_main(monkeypatch, tmp_path / "svc_b")
    client_b = TestClient(module_b.app)
    store_b1 = module_b.runtime.latest_market_snapshot_store
    istore_b = _store(tmp_path / "intraday_b")
    istore_b.put_symbol_day("2330", DAY, bars)
    res_pub_b = reconcile_day(
        istore_b, off_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=store_b1
    )
    assert [r.outcome for r in res_pub_b] == ["pass"]
    assert _get(client_b, "2330.TWSE").status_code == 200

    orig_cls_resync = LatestMarketSnapshotStore._dual_resync
    triggered = {"done": False}

    def _startup_interleaved_resync(self_store: LatestMarketSnapshotStore) -> Any:
        if self_store.path == store_b1.path and not triggered["done"]:
            triggered["done"] = True
            res_fail = reconcile_day(
                istore_b,
                off_fail,
                DAY,
                CFG,
                symbols=["2330"],
                clock=lambda: NOW + timedelta(minutes=5),
                snapshot_store=store_b1,
            )
            assert [r.outcome for r in res_fail] == ["fail"]
            assert _get(client_b, "2330").status_code == 404
            assert _get(client_b, "2330.TWSE").status_code == 404
        return orig_cls_resync(self_store)

    monkeypatch.setattr(LatestMarketSnapshotStore, "_dual_resync", _startup_interleaved_resync)
    store_c = LatestMarketSnapshotStore(store_b1.path, store_mode="dual")
    monkeypatch.setattr(LatestMarketSnapshotStore, "_dual_resync", orig_cls_resync)
    assert triggered["done"] is True
    assert store_c.live_symbols(MINUTE_SNAPSHOT_DATASET) == []
    assert store_c.snapshot_current_stats()["mismatch_count"] == 0
    assert store_b1.live_symbols(MINUTE_SNAPSHOT_DATASET) == []
    assert store_b1.snapshot_current_stats()["mismatch_count"] == 0
    assert _get(client_b, "2330").status_code == 404
    assert _get(client_b, "2330.TWSE").status_code == 404

    # Subcase C: multithreaded shared flock serialization between _dual_resync and reconcile_day withdrawal.
    module_c = _load_source_main(monkeypatch, tmp_path / "svc_c")
    client_c = TestClient(module_c.app)
    store_c1 = module_c.runtime.latest_market_snapshot_store
    store_c2 = LatestMarketSnapshotStore(store_c1.path, store_mode="dual")
    istore_c = _store(tmp_path / "intraday_c")
    istore_c.put_symbol_day("2330", DAY, bars)
    res_pub_c = reconcile_day(
        istore_c, off_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=store_c1
    )
    assert [r.outcome for r in res_pub_c] == ["pass"]
    store_c2.reload()

    in_resync = threading.Event()
    release_b = threading.Event()
    a_entered = threading.Event()
    a_finished = threading.Event()
    lock_held: list[bool] = []
    errors: list[tuple[str, BaseException]] = []
    orig_sync_c2 = store_c2._sync_locked

    def _wrapped_sync_c2(fd: int) -> Any:
        if not in_resync.is_set():
            probe_fd = os.open(store_c2.path, os.O_RDWR)
            try:
                try:
                    fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    lock_held.append(True)
                else:
                    fcntl.flock(probe_fd, fcntl.LOCK_UN)
                    lock_held.append(False)
            finally:
                os.close(probe_fd)
            in_resync.set()
            release_b.wait(5.0)
        return orig_sync_c2(fd)

    orig_txn_c1 = store_c1.run_minute_projection_transaction

    def _wrapped_txn_c1(fn: Any, *, may_write: bool = True) -> Any:
        a_entered.set()
        return orig_txn_c1(fn, may_write=may_write)

    monkeypatch.setattr(store_c2, "_sync_locked", _wrapped_sync_c2)
    monkeypatch.setattr(store_c1, "run_minute_projection_transaction", _wrapped_txn_c1)

    def _run_resync_b() -> None:
        try:
            store_c2._dual_resync()
        except BaseException as exc:  # pragma: no cover - surfaced by assertion below
            errors.append(("B", exc))

    def _run_fail_a() -> None:
        try:
            reconcile_day(
                istore_c,
                off_fail,
                DAY,
                CFG,
                symbols=["2330"],
                clock=lambda: NOW + timedelta(minutes=5),
                snapshot_store=store_c1,
            )
        except BaseException as exc:  # pragma: no cover - surfaced by assertion below
            errors.append(("A", exc))
        finally:
            a_finished.set()

    t_b = threading.Thread(target=_run_resync_b, name="dual-resync-b")
    t_a = threading.Thread(target=_run_fail_a, name="dual-fail-a")
    try:
        t_b.start()
        assert in_resync.wait(5.0), "store_c2 never entered _dual_resync lock"
        t_a.start()
        assert a_entered.wait(5.0), "store_c1 never entered projection transaction"
        assert not a_finished.wait(0.15), "store_c1 bypassed flock while _dual_resync held it"
    finally:
        release_b.set()
        t_b.join(timeout=10.0)
        if t_a.ident is not None:
            t_a.join(timeout=10.0)

    assert not errors, errors
    assert lock_held == [True]
    for stage in ("before_reload", "after_reload"):
        if stage == "after_reload":
            store_c1.reload()
            store_c2.reload()
        assert store_c1.live_symbols(MINUTE_SNAPSHOT_DATASET) == [], stage
        assert store_c2.live_symbols(MINUTE_SNAPSHOT_DATASET) == [], stage
        assert store_c1.snapshot_current_stats()["mismatch_count"] == 0, stage
        assert store_c2.snapshot_current_stats()["mismatch_count"] == 0, stage
        assert _get(client_c, "2330").status_code == 404, stage
        assert _get(client_c, "2330.TWSE").status_code == 404, stage


def test_sqlite_mode_reopen_without_flush_distinguishes_first_migration_from_emptied_db(
    tmp_path: Path, monkeypatch: Any
) -> None:
    bars = _bars("2330", DAY, close=104.0)
    off_twse = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "off_twse",
            [_line(_quote("2330.TWSE", day=DAY, close=104.0, high=110.0, low=95.0, open=100.0))],
            day=DAY,
        ),
        reader="run_files",
    )
    off_fail = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "off_fail",
            [_line(_quote("2330.TWSE", day=DAY, close=150.0, high=150.0, low=95.0, open=100.0))],
            day=DAY,
        ),
        reader="run_files",
    )

    # Subcase A: runtime default export_min_interval_seconds=3600; withdraw last key without flush_export().
    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", "sqlite")
    monkeypatch.delenv("MARKET_SNAPSHOT_EXPORT_INTERVAL_SECONDS", raising=False)
    svc_dir = tmp_path / "svc_sqlite"
    module_a = _load_source_main(monkeypatch, svc_dir)
    client_a = TestClient(module_a.app)
    store_a = module_a.runtime.latest_market_snapshot_store
    assert store_a.export_min_interval_seconds == 3600.0
    istore_a = _store(tmp_path / "intraday_a")
    istore_a.put_symbol_day("2330", DAY, bars)

    res_pub = reconcile_day(
        istore_a, off_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=store_a
    )
    assert [r.outcome for r in res_pub] == ["pass"]
    _wait_for_compat_export(store_a)
    assert "2330.TWSE" in store_a.path.read_text(encoding="utf-8")

    res_fail = reconcile_day(
        istore_a,
        off_fail,
        DAY,
        CFG,
        symbols=["2330"],
        clock=lambda: NOW + timedelta(minutes=5),
        snapshot_store=store_a,
    )
    assert [r.outcome for r in res_fail] == ["fail"]
    assert store_a.snapshot_current_stats()["record_count"] == 0
    assert _get(client_a, "2330").status_code == 404
    assert _get(client_a, "2330.TWSE").status_code == 404
    assert "2330.TWSE" in store_a.path.read_text(encoding="utf-8")  # throttled compat export is still stale

    reopened = LatestMarketSnapshotStore(store_a.path, store_mode="sqlite", export_min_interval_seconds=3600)
    assert reopened.snapshot_current_stats()["record_count"] == 0
    assert reopened.live_symbols(MINUTE_SNAPSHOT_DATASET) == []
    assert reopened.get("2330", MINUTE_SNAPSHOT_DATASET) is None
    assert reopened.get("2330.TWSE", MINUTE_SNAPSHOT_DATASET) is None
    module_a2 = _load_source_main(monkeypatch, svc_dir)
    client_a2 = TestClient(module_a2.app)
    assert module_a2.runtime.latest_market_snapshot_store.snapshot_current_stats()["record_count"] == 0
    assert _get(client_a2, "2330").status_code == 404
    assert _get(client_a2, "2330.TWSE").status_code == 404

    # Subcase B: legitimate first migration from journal is preserved, then emptying without flush stays empty.
    mig_path = tmp_path / "mig" / "latest_market_snapshots.jsonl"
    istore_b = _store(tmp_path / "intraday_b")
    istore_b.put_symbol_day("2330", DAY, bars)
    journal_writer = LatestMarketSnapshotStore(mig_path, store_mode="journal")
    res_j = reconcile_day(
        istore_b, off_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=journal_writer
    )
    assert [r.outcome for r in res_j] == ["pass"]
    migrated = LatestMarketSnapshotStore(mig_path, store_mode="sqlite", export_min_interval_seconds=3600)
    assert migrated.snapshot_current_stats()["record_count"] == 1
    assert migrated.get("2330", MINUTE_SNAPSHOT_DATASET) is not None
    assert migrated.get("2330.TWSE", MINUTE_SNAPSHOT_DATASET) is not None
    assert migrated.export_compat() is True
    assert "2330.TWSE" in mig_path.read_text(encoding="utf-8")
    res_b_fail = reconcile_day(
        istore_b,
        off_fail,
        DAY,
        CFG,
        symbols=["2330"],
        clock=lambda: NOW + timedelta(minutes=5),
        snapshot_store=migrated,
    )
    assert [r.outcome for r in res_b_fail] == ["fail"]
    assert migrated.snapshot_current_stats()["record_count"] == 0
    assert "2330.TWSE" in mig_path.read_text(encoding="utf-8")
    reopened_b = LatestMarketSnapshotStore(mig_path, store_mode="sqlite", export_min_interval_seconds=3600)
    assert reopened_b.snapshot_current_stats()["record_count"] == 0
    assert reopened_b.get("2330", MINUTE_SNAPSHOT_DATASET) is None
    assert reopened_b.get("2330.TWSE", MINUTE_SNAPSHOT_DATASET) is None

    # Subcase C: corrupt journal on uninitialized first migration fails closed and does not mark initialized.
    corrupt_path = tmp_path / "corrupt" / "latest_market_snapshots.jsonl"
    corrupt_path.parent.mkdir(parents=True, exist_ok=True)
    corrupt_path.write_text('{"bad": true}\n', encoding="utf-8")
    with pytest.raises(MarketSnapshotStateError):
        LatestMarketSnapshotStore(corrupt_path, store_mode="sqlite")
    corrupt_path.write_text(mig_path.read_text(encoding="utf-8"), encoding="utf-8")
    recovered = LatestMarketSnapshotStore(corrupt_path, store_mode="sqlite")
    assert recovered.snapshot_current_stats()["record_count"] == 1
    assert recovered.get("2330.TWSE", MINUTE_SNAPSHOT_DATASET) is not None

    # Subcase D: dual -> sqlite upgrade with existing row marks initialized; emptying without flush stays empty.
    dual_path = tmp_path / "upgrade" / "latest_market_snapshots.jsonl"
    istore_d = _store(tmp_path / "intraday_d")
    istore_d.put_symbol_day("2330", DAY, bars)
    dual_writer = LatestMarketSnapshotStore(dual_path, store_mode="dual")
    res_d = reconcile_day(
        istore_d, off_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=dual_writer
    )
    assert [r.outcome for r in res_d] == ["pass"]
    upgraded = LatestMarketSnapshotStore(dual_path, store_mode="sqlite", export_min_interval_seconds=3600)
    assert upgraded.snapshot_current_stats()["record_count"] == 1
    assert upgraded.export_compat() is True
    assert "2330.TWSE" in dual_path.read_text(encoding="utf-8")
    res_d_fail = reconcile_day(
        istore_d,
        off_fail,
        DAY,
        CFG,
        symbols=["2330"],
        clock=lambda: NOW + timedelta(minutes=5),
        snapshot_store=upgraded,
    )
    assert [r.outcome for r in res_d_fail] == ["fail"]
    assert upgraded.snapshot_current_stats()["record_count"] == 0
    assert "2330.TWSE" in dual_path.read_text(encoding="utf-8")
    reopened_d = LatestMarketSnapshotStore(dual_path, store_mode="sqlite", export_min_interval_seconds=3600)
    assert reopened_d.snapshot_current_stats()["record_count"] == 0
    assert reopened_d.get("2330", MINUTE_SNAPSHOT_DATASET) is None
    assert reopened_d.get("2330.TWSE", MINUTE_SNAPSHOT_DATASET) is None


@pytest.mark.parametrize("mode", ("sqlite", "dual"))
def test_bare_minute_api_read_atomic_snapshot_during_exchange_correction(
    tmp_path: Path, monkeypatch: Any, mode: str
) -> None:
    day0 = "2026-11-09"
    bars_day0 = _bars("2330", day0, close=102.0)
    bars_day1 = _bars("2330", DAY, close=104.0)
    off_twse_day0 = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "off_twse_d0",
            [_line(_quote("2330.TWSE", day=day0, close=102.0, high=110.0, low=95.0, open=100.0))],
            day=day0,
        ),
        reader="run_files",
    )
    off_twse_day1 = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "off_twse_d1",
            [_line(_quote("2330.TWSE", day=DAY, close=104.0, high=110.0, low=95.0, open=100.0))],
            day=DAY,
        ),
        reader="run_files",
    )
    off_tpex_day1 = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "off_tpex_d1",
            [_line(_quote("2330.TPEX", day=DAY, close=104.0, high=110.0, low=95.0, open=100.0))],
            day=DAY,
        ),
        reader="run_files",
    )

    def _assert_explicit_aliases(client: TestClient, expected_twse_day0_only: bool) -> None:
        twse_resp = _get(client, "2330.TWSE")
        tw_resp = _get(client, "2330.TW")
        assert twse_resp.status_code == 200 and tw_resp.status_code == 200
        if expected_twse_day0_only:
            for resp in (twse_resp, tw_resp):
                body = resp.json()
                assert body["event_time"] == "2026-11-09T05:31:00Z"
                assert body["closes"][-1] == 102.0
                assert len(body["closes"]) == 271
            for alias in ("2330.TPEX", "2330.TWO"):
                tpex_resp = _get(client, alias)
                assert tpex_resp.status_code == 200, (mode, alias, tpex_resp.text)
                body = tpex_resp.json()
                assert body["event_time"] == "2026-11-10T05:31:00Z"
                assert body["closes"][-1] == 104.0
                assert len(body["closes"]) == 271
        else:
            for resp in (twse_resp, tw_resp):
                body = resp.json()
                assert body["event_time"] == "2026-11-10T05:31:00Z"
                assert body["closes"][-1] == 104.0
                assert len(body["closes"]) == 542
            for alias in ("2330.TPEX", "2330.TWO"):
                assert _get(client, alias).status_code == 404

    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", mode)
    module = _load_source_main(monkeypatch, tmp_path / "svc")
    client = TestClient(module.app)
    reader = module.runtime.latest_market_snapshot_store
    reader.max_closes = 600
    writer = LatestMarketSnapshotStore(reader.path, store_mode=mode, max_closes=600)
    istore = _store(tmp_path / "intraday")
    istore.put_symbol_day("2330", day0, bars_day0)
    istore.put_symbol_day("2330", DAY, bars_day1)

    reconcile_day(
        istore, off_twse_day0, day0, CFG, symbols=["2330"], clock=lambda: NOW - timedelta(days=1), snapshot_store=writer
    )
    reconcile_day(
        istore, off_twse_day1, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=writer
    )
    reader.reload()

    # 1. Prove bare-code GET performs a single SQLite SELECT with no backend.keys and no per-market probing.
    selects: list[str] = []
    seen_conns: list[Any] = []
    orig_keys = reader._backend.keys
    orig_rconn = reader._backend._rconn

    def _forbid_keys(*args: Any, **kwargs: Any) -> Any:
        pytest.fail(f"bare-code minute read must not call backend.keys({args}, {kwargs})")

    def _traced_rconn() -> Any:
        conn = orig_rconn()
        if conn not in seen_conns:
            seen_conns.append(conn)
        conn.set_trace_callback(lambda stmt: selects.append(stmt) if "SELECT" in stmt.upper() else None)
        return conn

    reader._backend.keys = _forbid_keys
    reader._backend._rconn = _traced_rconn
    try:
        before_resp = _get(client, "2330")
    finally:
        reader._backend.keys = orig_keys
        reader._backend._rconn = orig_rconn
        for conn in seen_conns:
            conn.set_trace_callback(None)
    assert before_resp.status_code == 200, before_resp.text
    before_body = before_resp.json()
    assert before_body["event_time"] == "2026-11-10T05:31:00Z"
    assert before_body["closes"][-1] == 104.0
    assert len(before_body["closes"]) == 542
    assert len(selects) == 1, selects
    assert "TWSE" not in selects[0] and "TPEX" not in selects[0], selects[0]

    # 2. Deterministic mid-SELECT WAL interleaving: writer commits TWSE->TPEX correction while reader runs SELECT.
    interleave_fired = False
    select_started = False
    select_progress_calls = 0
    writer_report: dict[str, Any] = {}
    writer_errors: list[BaseException] = []
    hooked_conns: list[Any] = []

    def _commit_correction() -> None:
        try:
            reconcile_day(
                istore,
                off_tpex_day1,
                DAY,
                CFG,
                symbols=["2330"],
                clock=lambda: NOW + timedelta(minutes=5),
                snapshot_store=writer,
                projection_report=writer_report,
            )
        except BaseException as exc:  # pragma: no cover - surfaced by assertion below
            writer_errors.append(exc)

    def _trace_cb(stmt: str) -> None:
        nonlocal select_started
        upper = stmt.upper()
        if "SELECT" in upper and "SNAPSHOT_CURRENT" in upper:
            select_started = True

    def _progress_cb() -> int:
        nonlocal interleave_fired, select_progress_calls
        if not select_started:
            return 0
        select_progress_calls += 1
        # Wait until the 5th callback after SELECT starts so OP_Transaction (opcode 22) has pinned the WAL snapshot.
        if select_progress_calls >= 5 and not interleave_fired:
            interleave_fired = True
            for conn in hooked_conns:
                conn.set_progress_handler(None, 0)
                conn.set_trace_callback(None)
            t = threading.Thread(target=_commit_correction, name="mid-select-correction")
            t.start()
            t.join(timeout=10.0)
            if t.is_alive():
                writer_errors.append(TimeoutError("writer correction thread hung"))
        return 0

    def _hooked_rconn() -> Any:
        conn = orig_rconn()
        if conn not in hooked_conns:
            hooked_conns.append(conn)
        if not interleave_fired:
            conn.set_trace_callback(_trace_cb)
            conn.set_progress_handler(_progress_cb, 1)
        return conn

    reader._backend._rconn = _hooked_rconn
    try:
        mid_resp = _get(client, "2330")
    finally:
        reader._backend._rconn = orig_rconn
        for conn in hooked_conns:
            conn.set_progress_handler(None, 0)
            conn.set_trace_callback(None)

    assert interleave_fired, "SQLite progress handler never fired during bare-code SELECT"
    assert not writer_errors, writer_errors
    assert writer_report["withdrawn"] == [{"symbol": "2330", "session_date": DAY, "outcome": "superseded_market"}]
    assert mid_resp.status_code == 200, mid_resp.text
    mid_body = mid_resp.json()
    assert mid_body["event_time"] == "2026-11-10T05:31:00Z"
    assert mid_body["closes"][-1] == 104.0
    assert len(mid_body["closes"]) == 542

    # Subsequent bare-code read sees the committed dual-venue ambiguity (404); explicit aliases stay isolated.
    assert _get(client, "2330").status_code == 404
    _assert_explicit_aliases(client, expected_twse_day0_only=True)
    reader.reload()
    assert _get(client, "2330").status_code == 404
    _assert_explicit_aliases(client, expected_twse_day0_only=True)
    if mode == "dual":
        assert reader.snapshot_current_stats()["mismatch_count"] == 0

    # 3. Lock-free bare read under reader._lock + writer BEGIN IMMEDIATE, plus real concurrent API interleaving.
    module_c = _load_source_main(monkeypatch, tmp_path / "svc_conc")
    reader_c = module_c.runtime.latest_market_snapshot_store
    reader_c.max_closes = 600
    writer_c = LatestMarketSnapshotStore(reader_c.path, store_mode=mode, max_closes=600)
    istore_c = _store(tmp_path / "intraday_conc")
    istore_c.put_symbol_day("2330", day0, bars_day0)
    istore_c.put_symbol_day("2330", DAY, bars_day1)

    reconcile_day(
        istore_c,
        off_twse_day0,
        day0,
        CFG,
        symbols=["2330"],
        clock=lambda: NOW - timedelta(days=1),
        snapshot_store=writer_c,
    )
    reconcile_day(
        istore_c, off_twse_day1, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=writer_c
    )
    reader_c.reload()

    lock_read_result: dict[str, Any] = {}
    writer_conn = writer_c._backend._connect()
    with reader_c._lock:
        writer_conn.execute("BEGIN IMMEDIATE")
        try:
            def _locked_read() -> None:
                try:
                    snap = reader_c.get("2330", MINUTE_SNAPSHOT_DATASET)
                    lock_read_result["snap"] = snap
                except BaseException as exc:  # pragma: no cover - surfaced by assertion below
                    lock_read_result["error"] = exc

            t_lock = threading.Thread(target=_locked_read, name="lock-free-bare-read")
            t_lock.start()
            t_lock.join(timeout=1.5)
            assert not t_lock.is_alive(), "bare-code SQLite read blocked on writer lock"
        finally:
            writer_conn.execute("ROLLBACK")
    assert "error" not in lock_read_result, lock_read_result.get("error")
    locked_snap = lock_read_result["snap"]
    assert locked_snap is not None
    assert locked_snap.points[-1].event_time == "2026-11-10T05:31:00Z"
    assert locked_snap.points[-1].close == 104.0
    assert len(locked_snap.points) == 542

    stop = threading.Event()
    observed: list[tuple[int, str | None, float | None, int | None]] = []
    reader_errors: list[BaseException] = []

    def _concurrent_reader() -> None:
        thread_client = TestClient(module_c.app)
        try:
            while not stop.is_set():
                resp = _get(thread_client, "2330")
                if resp.status_code == 200:
                    body = resp.json()
                    observed.append(
                        (200, body["event_time"], body["closes"][-1], len(body["closes"]))
                    )
                else:
                    observed.append((resp.status_code, None, None, None))
        except BaseException as exc:  # pragma: no cover - surfaced by assertion below
            reader_errors.append(exc)

    t_reader = threading.Thread(target=_concurrent_reader, name="concurrent-bare-api-reader")
    t_reader.start()
    try:
        for step, off in enumerate((off_tpex_day1, off_twse_day1, off_tpex_day1), start=1):
            reconcile_day(
                istore_c,
                off,
                DAY,
                CFG,
                symbols=["2330"],
                clock=lambda s=step: NOW + timedelta(minutes=5 * s),
                snapshot_store=writer_c,
            )
            time.sleep(0.02)
    finally:
        stop.set()
        t_reader.join(timeout=10.0)

    assert not reader_errors, reader_errors
    assert observed, "concurrent API reader recorded no responses"
    allowed = {(200, "2026-11-10T05:31:00Z", 104.0, 542), (404, None, None, None)}
    invalid = [item for item in observed if item not in allowed]
    assert not invalid, f"torn or invalid bare-code responses observed: {invalid[:10]}"
    client_c = TestClient(module_c.app)
    assert _get(client_c, "2330").status_code == 404
    _assert_explicit_aliases(client_c, expected_twse_day0_only=True)


def test_sqlite_multibatch_first_seed_cross_instance_and_busy_recovery(
    tmp_path: Path, monkeypatch: Any
) -> None:
    day0 = "2026-11-09"
    bars_day0 = _bars("2330", day0, close=102.0)
    bars_day1 = _bars("2330", DAY, close=104.0)
    off_twse_day0 = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "off_twse_d0",
            [_line(_quote("2330.TWSE", day=day0, close=102.0, high=110.0, low=95.0, open=100.0))],
            day=day0,
        ),
        reader="run_files",
    )
    off_tpex_day1 = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "off_tpex_d1",
            [_line(_quote("2330.TPEX", day=DAY, close=104.0, high=110.0, low=95.0, open=100.0))],
            day=DAY,
        ),
        reader="run_files",
    )

    def _build_journal(svc_dir: Path, daily_count: int) -> tuple[Path, list[str]]:
        svc_dir.mkdir(parents=True, exist_ok=True)
        journal_path = svc_dir / "latest_market_snapshots.jsonl"
        daily_symbols = [f"D{i:04d}.TWSE" for i in range(daily_count)]
        with journal_path.open("w", encoding="utf-8") as handle:
            for idx, sym in enumerate(daily_symbols):
                snap = LatestMarketSnapshot(
                    symbol=sym,
                    points=(
                        MarketSnapshotPoint(
                            event_time=f"{day0}T05:30:00Z",
                            close=round(10.0 + idx * 0.01, 2),
                            source_id="twse-openapi-stock-day-all",
                            connector_id="tw-twse-price-history",
                            content_ref=f"twse://openapi/STOCK_DAY_ALL/{sym}/{day0}/{'a' * 64}",
                            ingest_run_id="seed-daily",
                            market="TW",
                        ),
                    ),
                    observed_at=f"{day0}T10:00:00Z",
                )
                handle.write(LatestMarketSnapshotStore._envelope_line(snap.to_dict()) + "\n")
        jstore = LatestMarketSnapshotStore(journal_path, store_mode="journal")
        istore = _store(tmp_path / f"intraday_{svc_dir.name}")
        istore.put_symbol_day("2330", day0, bars_day0)
        istore.put_symbol_day("2330", DAY, bars_day1)
        res0 = reconcile_day(
            istore,
            off_twse_day0,
            day0,
            CFG,
            symbols=["2330"],
            clock=lambda: NOW - timedelta(days=1),
            snapshot_store=jstore,
        )
        res1 = reconcile_day(
            istore,
            off_tpex_day1,
            DAY,
            CFG,
            symbols=["2330"],
            clock=lambda: NOW,
            snapshot_store=jstore,
        )
        assert [r.outcome for r in res0] == ["pass"]
        assert [r.outcome for r in res1] == ["pass"]
        assert len(jstore.reload()) == daily_count + 2
        return journal_path, daily_symbols

    def _read_init_meta(sqlite_path: Path) -> str | None:
        conn = sqlite3.connect(sqlite_path)
        try:
            rows = conn.execute("SELECT v FROM snapshot_meta WHERE k='sqlite_initialized'").fetchall()
            return rows[0][0] if rows else None
        finally:
            conn.close()

    def _read_record_count(sqlite_path: Path) -> int:
        conn = sqlite3.connect(sqlite_path)
        try:
            return int(conn.execute("SELECT COUNT(*) FROM snapshot_current").fetchone()[0])
        finally:
            conn.close()

    def _assert_api_404_200_200(client: TestClient, label: str) -> None:
        assert _get(client, "2330").status_code == 404, label
        twse_resp = _get(client, "2330.TWSE")
        tpex_resp = _get(client, "2330.TPEX")
        assert twse_resp.status_code == 200, (label, twse_resp.text)
        assert tpex_resp.status_code == 200, (label, tpex_resp.text)
        assert twse_resp.json()["closes"][-1] == 102.0, label
        assert tpex_resp.json()["closes"][-1] == 104.0, label

    # Baseline journal readback for 501-key fixture.
    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", "journal")
    svc_base = tmp_path / "svc_journal_base"
    _build_journal(svc_base, 499)
    mod_base = _load_source_main(monkeypatch, svc_base)
    _assert_api_404_200_200(TestClient(mod_base.app), "journal_baseline_501")

    # Subcase A: Uninterrupted 500 / 501 / 502 key controls in sqlite mode.
    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", "sqlite")
    for daily_count in (498, 499, 500):
        total = daily_count + 2
        svc_dir = tmp_path / f"svc_ctrl_{total}"
        _build_journal(svc_dir, daily_count)
        mod = _load_source_main(monkeypatch, svc_dir)
        store = mod.runtime.latest_market_snapshot_store
        assert store.snapshot_current_stats()["record_count"] == total, total
        assert store._sqlite_is_initialized() is True, total
        _assert_api_404_200_200(TestClient(mod.app), f"ctrl_{total}")

    # Subcase B: Concurrent SQLite runtime startup between Batch 1 real commit and Batch 2 (501 keys).
    svc_conc = tmp_path / "svc_conc_seed"
    journal_conc, _ = _build_journal(svc_conc, 499)
    sqlite_conc = Path(str(journal_conc) + ".current.sqlite3")
    orig_apply = SqliteSnapshotBackend.apply
    orig_backend_init = SqliteSnapshotBackend.__init__
    short_timeout_tls = threading.local()
    batch1_paused = threading.Event()
    release_batch2 = threading.Event()
    reentrant_error: list[BaseException] = []
    batch1_state: dict[str, Any] = {}
    apply_calls = {"count": 0}
    thread_a_id = threading.get_ident()

    def _timeout_init(self: SqliteSnapshotBackend, *args: Any, **kwargs: Any) -> None:
        override = getattr(short_timeout_tls, "ms", None)
        if override is not None:
            kwargs["busy_timeout_ms"] = override
        orig_backend_init(self, *args, **kwargs)

    def _pause_after_batch1(self: SqliteSnapshotBackend, upserts: Any, deletes: Any = ()) -> dict[str, int]:
        res = orig_apply(self, upserts, deletes)
        if self.path == sqlite_conc and threading.get_ident() == thread_a_id:
            apply_calls["count"] += 1
            if apply_calls["count"] == 1:
                batch1_state["record_count"] = _read_record_count(sqlite_conc)
                batch1_state["init_meta"] = _read_init_meta(sqlite_conc)
                # Same-thread re-entrant startup fails closed immediately without deadlock.
                try:
                    LatestMarketSnapshotStore(journal_conc, store_mode="sqlite")
                except MarketSnapshotWriteBusy as exc:
                    reentrant_error.append(exc)
                batch1_paused.set()
                assert release_batch2.wait(10.0), "timed out waiting to release batch 2"
        return res

    monkeypatch.setattr(SqliteSnapshotBackend, "__init__", _timeout_init)
    monkeypatch.setattr(SqliteSnapshotBackend, "apply", _pause_after_batch1)

    holder_a: dict[str, Any] = {}
    holder_b: dict[str, Any] = {}
    b_done = threading.Event()

    def _run_a() -> None:
        try:
            holder_a["store"] = LatestMarketSnapshotStore(journal_conc, store_mode="sqlite")
        except BaseException as exc:  # pragma: no cover - surfaced below
            holder_a["error"] = exc

    def _run_b() -> None:
        try:
            holder_b["store"] = LatestMarketSnapshotStore(journal_conc, store_mode="sqlite")
        except BaseException as exc:  # pragma: no cover - surfaced below
            holder_b["error"] = exc
        finally:
            b_done.set()

    t_b = threading.Thread(target=_run_b, name="seed-b")
    t_short: threading.Thread | None = None
    short_result: dict[str, Any] = {}

    # Match thread_a_id to the actual seeding thread.
    def _run_a_tracked() -> None:
        nonlocal thread_a_id
        thread_a_id = threading.get_ident()
        _run_a()

    t_a = threading.Thread(target=_run_a_tracked, name="seed-a")
    try:
        t_a.start()
        assert batch1_paused.wait(10.0), "batch 1 did not pause"
        assert batch1_state == {"record_count": 500, "init_meta": "seeding"}, batch1_state
        assert len(reentrant_error) == 1 and reentrant_error[0].retryable is True, reentrant_error

        # Rival SQLite startup must wait rather than serving/marking a partial 500-key DB.
        t_b.start()
        assert not b_done.wait(0.2), "rival SQLite startup completed while batch 1 held seed lock"
        assert _read_init_meta(sqlite_conc) == "seeding"
        assert _read_record_count(sqlite_conc) == 500

        # Short busy_timeout_ms rival fails closed with retryable MarketSnapshotWriteBusy.
        def _run_short() -> None:
            short_timeout_tls.ms = 150
            try:
                LatestMarketSnapshotStore(journal_conc, store_mode="sqlite")
            except BaseException as exc:
                short_result["error"] = exc
            finally:
                short_timeout_tls.ms = None

        t_short = threading.Thread(target=_run_short, name="seed-short-timeout")
        t_short.start()
        t_short.join(timeout=5.0)
        assert not t_short.is_alive(), "short-timeout rival did not return"
        assert isinstance(short_result.get("error"), MarketSnapshotWriteBusy), short_result
        assert short_result["error"].retryable is True
        assert _read_init_meta(sqlite_conc) == "seeding"
    finally:
        release_batch2.set()
        t_a.join(timeout=10.0)
        if t_b.ident is not None:
            t_b.join(timeout=10.0)
        if t_short is not None and t_short.ident is not None:
            t_short.join(timeout=5.0)
        monkeypatch.setattr(SqliteSnapshotBackend, "apply", orig_apply)
        monkeypatch.setattr(SqliteSnapshotBackend, "__init__", orig_backend_init)

    assert "error" not in holder_a, holder_a.get("error")
    assert "error" not in holder_b, holder_b.get("error")
    assert holder_a["store"].snapshot_current_stats()["record_count"] == 501
    assert holder_b["store"].snapshot_current_stats()["record_count"] == 501
    assert holder_a["store"]._sqlite_is_initialized() is True
    assert holder_b["store"]._sqlite_is_initialized() is True
    mod_conc = _load_source_main(monkeypatch, svc_conc)
    _assert_api_404_200_200(TestClient(mod_conc.app), "after_concurrent_seed")

    # Subcase C: Real SQLite BEGIN IMMEDIATE > 2000ms busy failure before Batch 2 + two restarts recovery.
    svc_busy = tmp_path / "svc_busy_seed"
    journal_busy, daily_busy = _build_journal(svc_busy, 499)
    sqlite_busy = Path(str(journal_busy) + ".current.sqlite3")
    busy_calls = {"count": 0}
    busy_timeout_seen: dict[str, int] = {}
    blocker_conn_holder: dict[str, sqlite3.Connection] = {}

    def _hold_write_lock_before_batch2(self: SqliteSnapshotBackend, upserts: Any, deletes: Any = ()) -> dict[str, int]:
        res = orig_apply(self, upserts, deletes)
        if self.path == sqlite_busy:
            busy_calls["count"] += 1
            if busy_calls["count"] == 1:
                assert _read_record_count(sqlite_busy) == 500
                assert _read_init_meta(sqlite_busy) == "seeding"
                busy_timeout_seen["attr"] = self.busy_timeout_ms
                busy_timeout_seen["pragma"] = int(self._connect().execute("PRAGMA busy_timeout").fetchone()[0])
                conn = sqlite3.connect(sqlite_busy, isolation_level=None)
                conn.execute("BEGIN IMMEDIATE")
                blocker_conn_holder["conn"] = conn
        return res

    monkeypatch.setattr(SqliteSnapshotBackend, "apply", _hold_write_lock_before_batch2)
    try:
        with pytest.raises(MarketSnapshotWriteBusy) as raised:
            LatestMarketSnapshotStore(journal_busy, store_mode="sqlite")
    finally:
        monkeypatch.setattr(SqliteSnapshotBackend, "apply", orig_apply)
        blocker = blocker_conn_holder.pop("conn", None)
        if blocker is not None:
            try:
                blocker.execute("ROLLBACK")
            finally:
                blocker.close()

    assert raised.value.retryable is True
    assert busy_timeout_seen == {"attr": 2000, "pragma": 2000}, busy_timeout_seen
    assert "2000 ms" in str(raised.value), raised.value
    assert _read_record_count(sqlite_busy) == 500
    assert _read_init_meta(sqlite_busy) == "seeding"

    for restart_label in ("restart_1", "restart_2"):
        mod_r = _load_source_main(monkeypatch, svc_busy)
        store_r = mod_r.runtime.latest_market_snapshot_store
        assert store_r.snapshot_current_stats()["record_count"] == 501, restart_label
        assert store_r._sqlite_is_initialized() is True, restart_label
        _assert_api_404_200_200(TestClient(mod_r.app), restart_label)

    # Subcase D: Preserved invariants at > 500 keys.
    # D1: Emptied initialized DB does not resurrect from stale compat export without flush_export().
    monkeypatch.delenv("MARKET_SNAPSHOT_EXPORT_INTERVAL_SECONDS", raising=False)
    mod_d1 = _load_source_main(monkeypatch, svc_busy)
    store_d1 = mod_d1.runtime.latest_market_snapshot_store
    assert store_d1.export_min_interval_seconds == 3600.0
    assert store_d1.export_compat() is True
    assert "2330.TPEX" in journal_busy.read_text(encoding="utf-8")
    store_d1.withdraw_symbols(daily_busy, dataset=DAILY_SNAPSHOT_DATASET)
    store_d1.withdraw_symbols(["2330"], dataset=MINUTE_SNAPSHOT_DATASET)
    assert store_d1.snapshot_current_stats()["record_count"] == 0
    assert "2330.TPEX" in journal_busy.read_text(encoding="utf-8")
    mod_d1_reopen = _load_source_main(monkeypatch, svc_busy)
    store_d1_reopen = mod_d1_reopen.runtime.latest_market_snapshot_store
    assert store_d1_reopen.snapshot_current_stats()["record_count"] == 0
    assert store_d1_reopen._sqlite_is_initialized() is True
    client_d1 = TestClient(mod_d1_reopen.app)
    for alias in ("2330", "2330.TWSE", "2330.TPEX"):
        assert _get(client_d1, alias).status_code == 404, alias

    # D2: dual -> sqlite upgrade at 501 keys marks initialized; emptying without flush stays empty.
    svc_dual = tmp_path / "svc_dual_upgrade_501"
    journal_dual, daily_dual = _build_journal(svc_dual, 499)
    dual_store = LatestMarketSnapshotStore(journal_dual, store_mode="dual")
    assert dual_store.snapshot_current_stats()["record_count"] == 501
    assert _read_init_meta(dual_store.sqlite_path) is None
    mod_up = _load_source_main(monkeypatch, svc_dual)
    store_up = mod_up.runtime.latest_market_snapshot_store
    assert store_up.snapshot_current_stats()["record_count"] == 501
    assert store_up._sqlite_is_initialized() is True
    _assert_api_404_200_200(TestClient(mod_up.app), "dual_to_sqlite_501")
    assert store_up.export_compat() is True
    store_up.withdraw_symbols(daily_dual, dataset=DAILY_SNAPSHOT_DATASET)
    store_up.withdraw_symbols(["2330"], dataset=MINUTE_SNAPSHOT_DATASET)
    assert store_up.snapshot_current_stats()["record_count"] == 0
    mod_up_reopen = _load_source_main(monkeypatch, svc_dual)
    assert mod_up_reopen.runtime.latest_market_snapshot_store.snapshot_current_stats()["record_count"] == 0
    client_up = TestClient(mod_up_reopen.app)
    for alias in ("2330", "2330.TWSE", "2330.TPEX"):
        assert _get(client_up, alias).status_code == 404, alias

    # D3: Interrupted seed ('seeding' + 500 rows) with deleted journal fails closed and never marks initialized.
    svc_missing = tmp_path / "svc_missing_journal_seeding"
    journal_missing, _ = _build_journal(svc_missing, 499)
    sqlite_missing = Path(str(journal_missing) + ".current.sqlite3")
    miss_calls = {"count": 0}

    def _stop_after_batch1(self: SqliteSnapshotBackend, upserts: Any, deletes: Any = ()) -> dict[str, int]:
        res = orig_apply(self, upserts, deletes)
        if self.path == sqlite_missing:
            miss_calls["count"] += 1
            if miss_calls["count"] == 1:
                raise RuntimeError("simulated crash after batch 1")
        return res

    monkeypatch.setattr(SqliteSnapshotBackend, "apply", _stop_after_batch1)
    try:
        with pytest.raises(RuntimeError, match="simulated crash after batch 1"):
            LatestMarketSnapshotStore(journal_missing, store_mode="sqlite")
    finally:
        monkeypatch.setattr(SqliteSnapshotBackend, "apply", orig_apply)
    assert _read_record_count(sqlite_missing) == 500
    assert _read_init_meta(sqlite_missing) == "seeding"
    journal_missing.unlink()
    with pytest.raises(MarketSnapshotStateError, match="incomplete and journal is missing"):
        LatestMarketSnapshotStore(journal_missing, store_mode="sqlite")
    assert _read_init_meta(sqlite_missing) == "seeding"


@pytest.mark.parametrize("mode", MODES)
def test_ambiguous_minute_sources_withdraw_old_market_session_bidirectional_across_modes(
    tmp_path: Path, monkeypatch: Any, mode: str
) -> None:
    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", mode)
    day_prev = "2026-11-09"

    def _run_case(name: str):
        mod = _load_source_main(monkeypatch, tmp_path / name)
        return mod, TestClient(mod.app), mod.runtime.latest_market_snapshot_store, _store(tmp_path / f"{name}_intraday")

    def _off(name: str, symbol: str, day: str = DAY, close: float = 104.0) -> OfficialDaily:
        return OfficialDaily.from_snapshot(
            _write_run_files(
                tmp_path / name,
                [_line(_quote(symbol, day=day, close=close, high=110.0, low=95.0, open=100.0))],
                day=day,
            ),
            reader="run_files",
        )

    def _assert_all_404(client: TestClient, snap: LatestMarketSnapshotStore, stage: str) -> None:
        fresh = LatestMarketSnapshotStore(snap.path, store_mode=mode)
        for label, s in (("snap", snap), ("fresh", fresh)):
            assert s.live_symbols(MINUTE_SNAPSHOT_DATASET) == [], (mode, stage, label)
            if mode == "dual":
                assert s.snapshot_current_stats()["mismatch_count"] == 0, (mode, stage, label)
        for alias in ("2330", "2330.TWSE", "2330.TW", "2330.TPEX", "2330.TWO"):
            assert _get(client, alias).status_code == 404, (mode, stage, alias)

    # Subcase A: Forward TWSE -> TPEX with ambiguous ["2330", "2330.TWO"].
    _, client_f, snap_f, istore_f = _run_case("fwd")
    off_twse = _off("off_fwd_twse", "2330.TWSE")
    off_tpex = _off("off_fwd_tpex", "2330.TWO")
    istore_f.put_symbol_day("2330", DAY, _bars_with_penultimate_close("2330", DAY, penultimate=101.0))
    res_f0 = reconcile_day(
        istore_f, off_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_f
    )
    assert [r.outcome for r in res_f0] == ["pass"] and res_f0[0].official_market == "TWSE"
    old_id_f = _get(client_f, "2330").json()["snapshot_id"]
    for alias in ("2330", "2330.TWSE", "2330.TW"):
        resp = _get(client_f, alias)
        assert resp.status_code == 200 and resp.json()["snapshot_id"] == old_id_f, (mode, alias)

    istore_f.put_symbol_day("2330.TWO", DAY, _bars_with_penultimate_close("2330.TWO", DAY, penultimate=102.0))
    rep_f1: dict[str, Any] = {}
    res_f1 = reconcile_day(
        istore_f,
        off_tpex,
        DAY,
        CFG,
        symbols=["2330", "2330.TWO"],
        clock=lambda: NOW + timedelta(minutes=5),
        snapshot_store=snap_f,
        projection_report=rep_f1,
    )
    assert [r.outcome for r in res_f1] == ["pass", "pass"]
    assert all(r.official_market == "TPEX" for r in res_f1)
    assert rep_f1["projected_symbol_days"] == 0
    assert rep_f1["updated_snapshot_count"] == 0
    assert rep_f1["withheld"] == [
        {"symbol": "2330", "session_date": DAY, "reason": "ambiguous_minute_sources"},
        {"symbol": "2330.TWO", "session_date": DAY, "reason": "ambiguous_minute_sources"},
    ]
    assert rep_f1["withdrawn"] == [
        {"symbol": "2330.TWSE", "session_date": DAY, "outcome": "ambiguous_minute_sources"}
    ]
    _assert_all_404(client_f, snap_f, "fwd_before_reload")
    snap_f.reload()
    _assert_all_404(client_f, snap_f, "fwd_after_reload")

    if mode == "sqlite":
        _wait_for_compat_export(snap_f)
    lines_f = _journal_line_count(snap_f) if mode != "sqlite" else None
    changes_f = snap_f._backend.total_changes() if mode != "journal" else None
    rep_f2: dict[str, Any] = {}
    res_f2 = reconcile_day(
        istore_f,
        off_tpex,
        DAY,
        CFG,
        symbols=["2330", "2330.TWO"],
        clock=lambda: NOW + timedelta(minutes=6),
        snapshot_store=snap_f,
        projection_report=rep_f2,
    )
    assert all(r.outcome == "pass" and r.unchanged for r in res_f2)
    assert rep_f2["projected_symbol_days"] == 0
    assert rep_f2["updated_snapshot_count"] == 0
    assert rep_f2["withdrawn"] == []
    assert rep_f2["withheld"] == [
        {"symbol": "2330", "session_date": DAY, "reason": "ambiguous_minute_sources"},
        {"symbol": "2330.TWO", "session_date": DAY, "reason": "ambiguous_minute_sources"},
    ]
    if mode != "sqlite":
        assert _journal_line_count(snap_f) == lines_f
    if mode != "journal":
        assert snap_f._backend.total_changes() == changes_f
    _assert_all_404(client_f, snap_f, "fwd_rerun_before_reload")
    snap_f.reload()
    _assert_all_404(client_f, snap_f, "fwd_rerun_after_reload")

    # Subcase B: Other-date protection (DAY_PREV preserved while DAY is withdrawn).
    _, client_d, snap_d, istore_d = _run_case("other_date")
    snap_d.max_closes = 600
    off_prev_twse = _off("off_prev_twse", "2330.TWSE", day=day_prev, close=102.0)
    istore_d.put_symbol_day("2330", day_prev, _bars("2330", day_prev, close=102.0))
    istore_d.put_symbol_day("2330", DAY, _bars("2330", DAY, close=104.0))
    istore_d.put_symbol_day("2330.TWO", DAY, _bars("2330.TWO", DAY, close=104.0))
    res_d_prev = reconcile_day(
        istore_d, off_prev_twse, day_prev, CFG, symbols=["2330"], clock=lambda: NOW - timedelta(days=1), snapshot_store=snap_d
    )
    res_d_cur = reconcile_day(
        istore_d, off_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_d
    )
    assert [r.outcome for r in res_d_prev] == ["pass"] and [r.outcome for r in res_d_cur] == ["pass"]
    rep_d_amb: dict[str, Any] = {}
    reconcile_day(
        istore_d,
        off_tpex,
        DAY,
        CFG,
        symbols=["2330", "2330.TWO"],
        clock=lambda: NOW + timedelta(minutes=5),
        snapshot_store=snap_d,
        projection_report=rep_d_amb,
    )
    assert rep_d_amb["withdrawn"] == [
        {"symbol": "2330.TWSE", "session_date": DAY, "outcome": "ambiguous_minute_sources"}
    ]

    def _assert_only_prev_day(stage: str) -> None:
        fresh = LatestMarketSnapshotStore(snap_d.path, store_mode=mode, max_closes=600)
        for label, s in (("snap_d", snap_d), ("fresh", fresh)):
            assert s.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TWSE"], (mode, stage, label)
            stored = s.get("2330.TWSE", MINUTE_SNAPSHOT_DATASET)
            assert stored is not None
            assert {taipei_date(pt.event_time) for pt in stored.points} == {day_prev}, (mode, stage, label)
        for alias in ("2330", "2330.TWSE", "2330.TW"):
            resp = _get(client_d, alias)
            assert resp.status_code == 200 and resp.json()["event_time"] == f"{day_prev}T05:31:00Z", (mode, stage, alias)
            assert resp.json()["closes"][-1] == 102.0
        for wrong in ("2330.TPEX", "2330.TWO"):
            assert _get(client_d, wrong).status_code == 404

    _assert_only_prev_day("before_reload")
    snap_d.reload()
    _assert_only_prev_day("after_reload")
    if mode == "sqlite":
        _wait_for_compat_export(snap_d)
    lines_d = _journal_line_count(snap_d) if mode != "sqlite" else None
    changes_d = snap_d._backend.total_changes() if mode != "journal" else None
    rep_d_rerun: dict[str, Any] = {}
    reconcile_day(
        istore_d,
        off_tpex,
        DAY,
        CFG,
        symbols=["2330", "2330.TWO"],
        clock=lambda: NOW + timedelta(minutes=6),
        snapshot_store=snap_d,
        projection_report=rep_d_rerun,
    )
    assert rep_d_rerun["withdrawn"] == []
    assert rep_d_rerun["projected_symbol_days"] == 0
    assert rep_d_rerun["updated_snapshot_count"] == 0
    if mode != "sqlite":
        assert _journal_line_count(snap_d) == lines_d
    if mode != "journal":
        assert snap_d._backend.total_changes() == changes_d

    # Subcase C: Reverse TPEX -> TWSE with ambiguous ["2330", "2330.TWSE"].
    _, client_r, snap_r, istore_r = _run_case("rev")
    istore_r.put_symbol_day("2330", DAY, _bars_with_penultimate_close("2330", DAY, penultimate=101.5))
    res_r0 = reconcile_day(
        istore_r, off_tpex, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_r
    )
    assert [r.outcome for r in res_r0] == ["pass"] and res_r0[0].official_market == "TPEX"
    old_id_r = _get(client_r, "2330").json()["snapshot_id"]
    for alias in ("2330", "2330.TPEX", "2330.TWO"):
        resp = _get(client_r, alias)
        assert resp.status_code == 200 and resp.json()["snapshot_id"] == old_id_r, (mode, alias)

    istore_r.put_symbol_day("2330.TWSE", DAY, _bars_with_penultimate_close("2330.TWSE", DAY, penultimate=102.5))
    rep_r1: dict[str, Any] = {}
    res_r1 = reconcile_day(
        istore_r,
        off_twse,
        DAY,
        CFG,
        symbols=["2330", "2330.TWSE"],
        clock=lambda: NOW + timedelta(minutes=5),
        snapshot_store=snap_r,
        projection_report=rep_r1,
    )
    assert [r.outcome for r in res_r1] == ["pass", "pass"]
    assert all(r.official_market == "TWSE" for r in res_r1)
    assert rep_r1["projected_symbol_days"] == 0
    assert rep_r1["updated_snapshot_count"] == 0
    assert rep_r1["withheld"] == [
        {"symbol": "2330", "session_date": DAY, "reason": "ambiguous_minute_sources"},
        {"symbol": "2330.TWSE", "session_date": DAY, "reason": "ambiguous_minute_sources"},
    ]
    assert rep_r1["withdrawn"] == [
        {"symbol": "2330.TPEX", "session_date": DAY, "outcome": "ambiguous_minute_sources"}
    ]
    _assert_all_404(client_r, snap_r, "rev_before_reload")
    snap_r.reload()
    _assert_all_404(client_r, snap_r, "rev_after_reload")

    if mode == "sqlite":
        _wait_for_compat_export(snap_r)
    lines_r = _journal_line_count(snap_r) if mode != "sqlite" else None
    changes_r = snap_r._backend.total_changes() if mode != "journal" else None
    rep_r2: dict[str, Any] = {}
    res_r2 = reconcile_day(
        istore_r,
        off_twse,
        DAY,
        CFG,
        symbols=["2330", "2330.TWSE"],
        clock=lambda: NOW + timedelta(minutes=6),
        snapshot_store=snap_r,
        projection_report=rep_r2,
    )
    assert all(r.outcome == "pass" and r.unchanged for r in res_r2)
    assert rep_r2["withdrawn"] == []
    assert rep_r2["projected_symbol_days"] == 0
    assert rep_r2["updated_snapshot_count"] == 0
    if mode != "sqlite":
        assert _journal_line_count(snap_r) == lines_r
    if mode != "journal":
        assert snap_r._backend.total_changes() == changes_r

    # Subcase D: Out-of-batch newer source on old market is protected from older ambiguous batch.
    _, client_n, snap_n, istore_n = _run_case("newer_oob")
    istore_n.put_symbol_day("2330", DAY, _bars_with_penultimate_close("2330", DAY, penultimate=101.0))
    istore_n.put_symbol_day("2330.TWO", DAY, _bars_with_penultimate_close("2330.TWO", DAY, penultimate=102.0))
    istore_n.put_symbol_day("2330.TWSE", DAY, _bars_with_penultimate_close("2330.TWSE", DAY, penultimate=103.0))
    reconcile_day(
        istore_n,
        off_tpex,
        DAY,
        CFG,
        symbols=["2330", "2330.TWO"],
        clock=lambda: NOW + timedelta(minutes=5),
        snapshot_store=snap_n,
    )
    res_n_owner = reconcile_day(
        istore_n,
        off_twse,
        DAY,
        CFG,
        symbols=["2330.TWSE"],
        clock=lambda: NOW + timedelta(minutes=10),
        snapshot_store=snap_n,
    )
    assert [r.outcome for r in res_n_owner] == ["pass"] and res_n_owner[0].official_market == "TWSE"
    owner_sha = res_n_owner[0].source_refs["minute"]["shard_sha256"]
    expected_ref = f"intraday-store://{MINUTE_SNAPSHOT_DATASET}/{DAY}/2330.TWSE?sha256={owner_sha}"
    if mode == "sqlite":
        _wait_for_compat_export(snap_n)
    lines_n = _journal_line_count(snap_n) if mode != "sqlite" else None
    changes_n = snap_n._backend.total_changes() if mode != "journal" else None
    rep_n_old: dict[str, Any] = {}
    res_n_old = reconcile_day(
        istore_n,
        off_tpex,
        DAY,
        CFG,
        symbols=["2330", "2330.TWO"],
        clock=lambda: NOW + timedelta(minutes=11),
        snapshot_store=snap_n,
        projection_report=rep_n_old,
    )
    assert all(r.outcome == "pass" and r.unchanged for r in res_n_old)
    assert rep_n_old["projected_symbol_days"] == 0
    assert rep_n_old["updated_snapshot_count"] == 0
    assert rep_n_old["withdrawn"] == []
    assert rep_n_old["withheld"] == [
        {"symbol": "2330", "session_date": DAY, "reason": "superseded_by_newer_source"},
        {"symbol": "2330.TWO", "session_date": DAY, "reason": "superseded_by_newer_source"},
    ]
    if mode != "sqlite":
        assert _journal_line_count(snap_n) == lines_n
    if mode != "journal":
        assert snap_n._backend.total_changes() == changes_n
    for stage in ("before_reload", "after_reload"):
        if stage == "after_reload":
            snap_n.reload()
        assert snap_n.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TWSE"], (mode, stage)
        for alias in ("2330", "2330.TWSE", "2330.TW"):
            resp = _get(client_n, alias)
            assert resp.status_code == 200
            assert resp.json()["closes"][-2] == 103.0
            assert resp.json()["lineage"]["content_refs"] == [expected_ref]
        for wrong in ("2330.TPEX", "2330.TWO"):
            assert _get(client_n, wrong).status_code == 404


def test_dual_withdraw_symbols_retry_cleans_sqlite_residual_after_real_busy(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", "dual")
    day_prev = "2026-11-09"

    def _setup(name: str):
        mod = _load_source_main(monkeypatch, tmp_path / name)
        return TestClient(mod.app), mod.runtime.latest_market_snapshot_store, _store(tmp_path / f"{name}_intraday")

    def _project_twse(istore: Any, snap: LatestMarketSnapshotStore, name: str, symbol: str = "2330.TWSE") -> None:
        off = OfficialDaily.from_snapshot(
            _write_run_files(
                tmp_path / name,
                [_line(_quote(symbol, day=DAY, close=104.0, high=110.0, low=95.0, open=100.0))],
                day=DAY,
            ),
            reader="run_files",
        )
        istore.put_symbol_day(symbol, DAY, _bars(symbol, DAY, close=104.0))
        res = reconcile_day(istore, off, DAY, CFG, symbols=[symbol], clock=lambda: NOW, snapshot_store=snap)
        assert [r.outcome for r in res] == ["pass"]

    def _hold_and_withdraw(
        snap: LatestMarketSnapshotStore, symbols: list[str]
    ) -> tuple[list[str], int]:
        assert snap._backend.busy_timeout_ms == 2000
        assert int(snap._backend._connect().execute("PRAGMA busy_timeout").fetchone()[0]) == 2000
        blocker = sqlite3.connect(snap.sqlite_path, isolation_level=None)
        try:
            blocker.execute("BEGIN IMMEDIATE")
            removed = snap.withdraw_symbols(symbols, dataset=MINUTE_SNAPSHOT_DATASET)
        finally:
            try:
                blocker.execute("ROLLBACK")
            finally:
                blocker.close()
        assert "2000 ms" in (snap._shadow_error or ""), snap._shadow_error
        return removed, _journal_line_count(snap)

    # Subcase A: Bare retry "2330" cleans SQLite residual without touching 6488.TPEX or daily 2330.TWSE.
    client_a, snap_a, istore_a = _setup("bare_retry")
    _project_twse(istore_a, snap_a, "off_a_2330", "2330.TWSE")
    _project_twse(istore_a, snap_a, "off_a_6488", "6488.TWO")
    daily_rec = SimpleNamespace(
        source_id="daily-fixture",
        connector_id="tw-daily",
        content_ref="fixture://daily/2330",
        is_rejected=False,
        created_at="2026-11-10T06:30:00Z",
        metadata={
            "normalized_row": {
                "symbol": "2330.TWSE",
                "symbol_canonical": "2330.TWSE",
                "market": "TWSE",
                "close": 104.0,
                "event_time": "2026-11-10T05:30:00Z",
            }
        },
    )
    snap_a.append_normalized_records([daily_rec], ingest_run_id="daily-run-1", dataset=DAILY_SNAPSHOT_DATASET)
    old_id_a = _get(client_a, "2330").json()["snapshot_id"]
    for alias in ("2330", "2330.TWSE", "2330.TW"):
        assert _get(client_a, alias).json()["snapshot_id"] == old_id_a

    # Before busy withdrawal, verify wrong-exchange withdrawal never touches valid live 2330.TWSE.
    lines_a_before = _journal_line_count(snap_a)
    changes_a_before = snap_a._backend.total_changes()
    for wrong in ("2330.TPEX", "2330.TWO"):
        assert snap_a.withdraw_symbols([wrong], dataset=MINUTE_SNAPSHOT_DATASET) == []
        assert _journal_line_count(snap_a) == lines_a_before
        assert snap_a._backend.total_changes() == changes_a_before
        assert _get(client_a, "2330.TWSE").json()["snapshot_id"] == old_id_a

    removed_a, lines_a = _hold_and_withdraw(snap_a, ["2330"])
    assert removed_a == ["2330.TWSE"]
    # SQLite still holds the stale residual, while HTTP GET refuses to serve the known-invalid row.
    assert snap_a._sqlite_get(("2330.TWSE", MINUTE_SNAPSHOT_DATASET)) is not None
    for alias in ("2330", "2330.TWSE", "2330.TW"):
        assert _get(client_a, alias).status_code == 404, alias

    assert snap_a.withdraw_symbols(["2330"], dataset=MINUTE_SNAPSHOT_DATASET) == []
    assert _journal_line_count(snap_a) == lines_a
    assert snap_a._sqlite_get(("2330.TWSE", MINUTE_SNAPSHOT_DATASET)) is None
    assert snap_a.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["6488.TPEX"]
    for alias in ("2330", "2330.TWSE", "2330.TW"):
        assert _get(client_a, alias).status_code == 404, alias
    assert _get(client_a, "6488.TPEX").status_code == 200
    assert _get(client_a, "2330.TWSE", frequency="1d").status_code == 200

    # Idempotent third call writes neither journal lines nor SQLite changes.
    changes_a = snap_a._backend.total_changes()
    assert snap_a.withdraw_symbols(["2330"], dataset=MINUTE_SNAPSHOT_DATASET) == []
    assert _journal_line_count(snap_a) == lines_a
    assert snap_a._backend.total_changes() == changes_a

    snap_a.reload()
    assert snap_a.snapshot_current_stats()["mismatch_count"] == 0
    assert snap_a._shadow_error is None
    assert snap_a.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["6488.TPEX"]
    for alias in ("2330", "2330.TWSE", "2330.TW"):
        assert _get(client_a, alias).status_code == 404
    assert _get(client_a, "6488.TPEX").status_code == 200
    assert _get(client_a, "2330.TWSE", frequency="1d").status_code == 200

    # Subcase B: Explicit "2330.TWSE" retry clears residual without reload or duplicate tombstone.
    client_b, snap_b, istore_b = _setup("explicit_retry")
    _project_twse(istore_b, snap_b, "off_b_2330", "2330.TWSE")
    old_id_b = _get(client_b, "2330.TWSE").json()["snapshot_id"]
    removed_b, lines_b = _hold_and_withdraw(snap_b, ["2330.TWSE"])
    assert removed_b == ["2330.TWSE"]
    assert snap_b.withdraw_symbols(["2330.TWSE"], dataset=MINUTE_SNAPSHOT_DATASET) == []
    assert _journal_line_count(snap_b) == lines_b
    for alias in ("2330", "2330.TWSE", "2330.TW"):
        assert _get(client_b, alias).status_code == 404, alias
    snap_b.reload()
    assert snap_b.snapshot_current_stats()["mismatch_count"] == 0
    assert snap_b._shadow_error is None
    for alias in ("2330", "2330.TWSE", "2330.TW"):
        assert _get(client_b, alias).status_code == 404, alias

    # Subcase C: Explicit alias "2330.TW" retry removes only 2330.TWSE while preserving sibling 2330.TPEX.
    client_c, snap_c, istore_c = _setup("alias_retry_sibling")
    off_c_twse = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "off_c_twse",
            [_line(_quote("2330.TWSE", day=DAY, close=104.0, high=110.0, low=95.0, open=100.0))],
            day=DAY,
        ),
        reader="run_files",
    )
    off_c_tpex = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "off_c_tpex",
            [_line(_quote("2330.TWO", day=day_prev, close=102.0, high=110.0, low=95.0, open=100.0))],
            day=day_prev,
        ),
        reader="run_files",
    )
    istore_c.put_symbol_day("2330.TWSE", DAY, _bars("2330.TWSE", DAY, close=104.0))
    istore_c.put_symbol_day("2330.TWO", day_prev, _bars("2330.TWO", day_prev, close=102.0))
    assert [r.outcome for r in reconcile_day(istore_c, off_c_twse, DAY, CFG, symbols=["2330.TWSE"], clock=lambda: NOW, snapshot_store=snap_c)] == ["pass"]
    assert [r.outcome for r in reconcile_day(istore_c, off_c_tpex, day_prev, CFG, symbols=["2330.TWO"], clock=lambda: NOW - timedelta(days=1), snapshot_store=snap_c)] == ["pass"]
    tpex_id = _get(client_c, "2330.TPEX").json()["snapshot_id"]
    assert _get(client_c, "2330").status_code == 404  # dual-venue ambiguous before withdrawal

    removed_c, lines_c = _hold_and_withdraw(snap_c, ["2330.TWSE"])
    assert removed_c == ["2330.TWSE"]
    # SQLite still holds stale 2330.TWSE, while HTTP GET reflects the committed journal.
    assert snap_c._sqlite_get(("2330.TWSE", MINUTE_SNAPSHOT_DATASET)) is not None
    assert _get(client_c, "2330.TWSE").status_code == 404
    resp_c_bare = _get(client_c, "2330")
    assert resp_c_bare.status_code == 200 and resp_c_bare.json()["snapshot_id"] == tpex_id
    assert snap_c.withdraw_symbols(["2330.TW"], dataset=MINUTE_SNAPSHOT_DATASET) == []
    assert _journal_line_count(snap_c) == lines_c
    assert snap_c._sqlite_get(("2330.TWSE", MINUTE_SNAPSHOT_DATASET)) is None
    assert snap_c.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TPEX"]
    for alias in ("2330.TWSE", "2330.TW"):
        assert _get(client_c, alias).status_code == 404, alias
    for alias in ("2330", "2330.TPEX", "2330.TWO"):
        resp = _get(client_c, alias)
        assert resp.status_code == 200 and resp.json()["snapshot_id"] == tpex_id, alias
    snap_c.reload()
    assert snap_c.snapshot_current_stats()["mismatch_count"] == 0
    assert snap_c._shadow_error is None
    assert snap_c.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TPEX"]
    assert _get(client_c, "2330.TPEX").json()["snapshot_id"] == tpex_id


def test_dual_busy_retry_reconcile_quarantine_switch_and_first_pass(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", "dual")
    day_prev = "2026-11-09"

    def _setup(name: str, *, max_closes: int | None = None):
        mod = _load_source_main(monkeypatch, tmp_path / name)
        snap = mod.runtime.latest_market_snapshot_store
        if max_closes is not None:
            snap.max_closes = max_closes
        return TestClient(mod.app), snap, _store(tmp_path / f"{name}_intraday")

    def _official(name: str, symbol: str, *, day: str = DAY, close: float = 104.0) -> OfficialDaily:
        return OfficialDaily.from_snapshot(
            _write_run_files(
                tmp_path / name,
                [_line(_quote(symbol, day=day, close=close, high=max(110.0, close), low=95.0, open=100.0))],
                day=day,
            ),
            reader="run_files",
        )

    def _seed_unrelated(snap: LatestMarketSnapshotStore, istore: Any, name: str) -> None:
        off_6488 = _official(f"{name}_off_6488", "6488.TWO", day=DAY, close=104.0)
        istore.put_symbol_day("6488.TWO", DAY, _bars("6488.TWO", DAY, close=104.0))
        res = reconcile_day(istore, off_6488, DAY, CFG, symbols=["6488.TWO"], clock=lambda: NOW, snapshot_store=snap)
        assert [r.outcome for r in res] == ["pass"]
        daily_rec = SimpleNamespace(
            source_id="daily-fixture",
            connector_id="tw-daily",
            content_ref="fixture://daily/2330",
            is_rejected=False,
            created_at="2026-11-10T06:30:00Z",
            metadata={
                "normalized_row": {
                    "symbol": "2330.TWSE",
                    "symbol_canonical": "2330.TWSE",
                    "market": "TWSE",
                    "close": 104.0,
                    "event_time": "2026-11-10T05:30:00Z",
                }
            },
        )
        snap.append_normalized_records([daily_rec], ingest_run_id=f"daily-{name}", dataset=DAILY_SNAPSHOT_DATASET)

    def _run_under_busy(snap: LatestMarketSnapshotStore, action: Any) -> Any:
        snap._shadow_error = None
        assert snap._backend.busy_timeout_ms == 2000
        assert int(snap._backend._connect().execute("PRAGMA busy_timeout").fetchone()[0]) == 2000
        blocker = sqlite3.connect(snap.sqlite_path, isolation_level=None)
        try:
            blocker.execute("BEGIN IMMEDIATE")
            result = action()
        finally:
            try:
                blocker.execute("ROLLBACK")
            finally:
                blocker.close()
        assert "2000 ms" in (snap._shadow_error or ""), snap._shadow_error
        return result

    # Case 1a: TWSE pass -> busy during close 104->150 fail -> retry already_quarantined (single day).
    client_1, snap_1, istore_1 = _setup("case1_single")
    _seed_unrelated(snap_1, istore_1, "c1")
    off_1_twse = _official("c1_twse_ok", "2330.TWSE", close=104.0)
    off_1_fail = _official("c1_twse_fail", "2330.TWSE", close=150.0)
    istore_1.put_symbol_day("2330", DAY, _bars("2330", DAY, close=104.0))
    res_1_0 = reconcile_day(istore_1, off_1_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_1)
    assert [r.outcome for r in res_1_0] == ["pass"]
    res_1_busy = _run_under_busy(
        snap_1,
        lambda: reconcile_day(
            istore_1, off_1_fail, DAY, CFG, symbols=["2330"], clock=lambda: NOW + timedelta(minutes=5), snapshot_store=snap_1
        ),
    )
    assert [r.outcome for r in res_1_busy] == ["fail"]
    lines_1 = _journal_line_count(snap_1)
    assert ("2330.TWSE", MINUTE_SNAPSHOT_DATASET) not in snap_1._latest_by_symbol
    assert snap_1._sqlite_get(("2330.TWSE", MINUTE_SNAPSHOT_DATASET)) is not None
    for alias in ("2330", "2330.TWSE", "2330.TW"):
        assert _get(client_1, alias).status_code == 404, alias
    res_1_retry = reconcile_day(
        istore_1, off_1_fail, DAY, CFG, symbols=["2330"], clock=lambda: NOW + timedelta(minutes=10), snapshot_store=snap_1
    )
    assert [r.outcome for r in res_1_retry] == ["already_quarantined"]
    assert _journal_line_count(snap_1) == lines_1
    assert snap_1._sqlite_get(("2330.TWSE", MINUTE_SNAPSHOT_DATASET)) is None
    for alias in ("2330", "2330.TWSE", "2330.TW"):
        assert _get(client_1, alias).status_code == 404, alias
    assert _get(client_1, "6488.TPEX").status_code == 200
    assert _get(client_1, "2330.TWSE", frequency="1d").status_code == 200
    changes_1 = snap_1._backend.total_changes()
    res_1_third = reconcile_day(
        istore_1, off_1_fail, DAY, CFG, symbols=["2330"], clock=lambda: NOW + timedelta(minutes=15), snapshot_store=snap_1
    )
    assert [r.outcome for r in res_1_third] == ["already_quarantined"]
    assert _journal_line_count(snap_1) == lines_1
    assert snap_1._backend.total_changes() == changes_1
    snap_1.reload()
    assert snap_1.snapshot_current_stats()["mismatch_count"] == 0
    assert snap_1._shadow_error is None

    # Case 1b: Multi-day quarantine retry updates stale SQLite row to day_prev only.
    client_1m, snap_1m, istore_1m = _setup("case1_multi", max_closes=600)
    off_1m_prev = _official("c1m_prev", "2330.TWSE", day=day_prev, close=102.0)
    off_1m_twse = _official("c1m_ok", "2330.TWSE", day=DAY, close=104.0)
    off_1m_fail = _official("c1m_fail", "2330.TWSE", day=DAY, close=150.0)
    istore_1m.put_symbol_day("2330", day_prev, _bars("2330", day_prev, close=102.0))
    istore_1m.put_symbol_day("2330", DAY, _bars("2330", DAY, close=104.0))
    assert [r.outcome for r in reconcile_day(istore_1m, off_1m_prev, day_prev, CFG, symbols=["2330"], clock=lambda: NOW - timedelta(days=1), snapshot_store=snap_1m)] == ["pass"]
    assert [r.outcome for r in reconcile_day(istore_1m, off_1m_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_1m)] == ["pass"]
    res_1m_busy = _run_under_busy(
        snap_1m,
        lambda: reconcile_day(
            istore_1m, off_1m_fail, DAY, CFG, symbols=["2330"], clock=lambda: NOW + timedelta(minutes=5), snapshot_store=snap_1m
        ),
    )
    assert [r.outcome for r in res_1m_busy] == ["fail"]
    lines_1m = _journal_line_count(snap_1m)
    sqlite_1m_stale = snap_1m._sqlite_get(("2330.TWSE", MINUTE_SNAPSHOT_DATASET))
    assert sqlite_1m_stale is not None and sqlite_1m_stale.points[-1].event_time == f"{DAY}T05:31:00Z"
    assert _get(client_1m, "2330.TWSE").json()["event_time"] == f"{day_prev}T05:31:00Z"
    res_1m_retry = reconcile_day(
        istore_1m, off_1m_fail, DAY, CFG, symbols=["2330"], clock=lambda: NOW + timedelta(minutes=10), snapshot_store=snap_1m
    )
    assert [r.outcome for r in res_1m_retry] == ["already_quarantined"]
    assert _journal_line_count(snap_1m) == lines_1m
    sqlite_1m_after = snap_1m._sqlite_get(("2330.TWSE", MINUTE_SNAPSHOT_DATASET))
    assert sqlite_1m_after is not None and sqlite_1m_after.points[-1].event_time == f"{day_prev}T05:31:00Z"
    for alias in ("2330", "2330.TWSE", "2330.TW"):
        resp = _get(client_1m, alias)
        assert resp.status_code == 200 and resp.json()["event_time"] == f"{day_prev}T05:31:00Z", alias
    changes_1m = snap_1m._backend.total_changes()
    reconcile_day(istore_1m, off_1m_fail, DAY, CFG, symbols=["2330"], clock=lambda: NOW + timedelta(minutes=15), snapshot_store=snap_1m)
    assert _journal_line_count(snap_1m) == lines_1m
    assert snap_1m._backend.total_changes() == changes_1m
    snap_1m.reload()
    assert snap_1m.snapshot_current_stats()["mismatch_count"] == 0
    assert snap_1m._shadow_error is None

    # Case 2a: TWSE pass -> busy during TWSE->TPEX switch -> retry pass (single day).
    client_2, snap_2, istore_2 = _setup("case2_single")
    _seed_unrelated(snap_2, istore_2, "c2")
    off_2_twse = _official("c2_twse", "2330.TWSE", close=104.0)
    off_2_tpex = _official("c2_tpex", "2330.TWO", close=104.0)
    istore_2.put_symbol_day("2330", DAY, _bars("2330", DAY, close=104.0))
    assert [r.outcome for r in reconcile_day(istore_2, off_2_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_2)] == ["pass"]
    res_2_busy = _run_under_busy(
        snap_2,
        lambda: reconcile_day(
            istore_2, off_2_tpex, DAY, CFG, symbols=["2330"], clock=lambda: NOW + timedelta(minutes=5), snapshot_store=snap_2
        ),
    )
    assert [r.outcome for r in res_2_busy] == ["pass"] and res_2_busy[0].official_market == "TPEX"
    lines_2 = _journal_line_count(snap_2)
    assert ("2330.TPEX", MINUTE_SNAPSHOT_DATASET) in snap_2._latest_by_symbol
    assert ("2330.TWSE", MINUTE_SNAPSHOT_DATASET) not in snap_2._latest_by_symbol
    assert snap_2._sqlite_get(("2330.TWSE", MINUTE_SNAPSHOT_DATASET)) is not None
    assert snap_2._sqlite_get(("2330.TPEX", MINUTE_SNAPSHOT_DATASET)) is None
    assert _get(client_2, "2330.TWSE").status_code == 404
    assert _get(client_2, "2330.TPEX").status_code == 200
    res_2_retry = reconcile_day(
        istore_2, off_2_tpex, DAY, CFG, symbols=["2330"], clock=lambda: NOW + timedelta(minutes=10), snapshot_store=snap_2
    )
    assert [r.outcome for r in res_2_retry] == ["pass"] and res_2_retry[0].official_market == "TPEX"
    assert _journal_line_count(snap_2) == lines_2
    assert snap_2._sqlite_get(("2330.TWSE", MINUTE_SNAPSHOT_DATASET)) is None
    assert snap_2._sqlite_get(("2330.TPEX", MINUTE_SNAPSHOT_DATASET)) is not None
    tpex_id_2 = _get(client_2, "2330.TPEX").json()["snapshot_id"]
    for alias in ("2330", "2330.TPEX", "2330.TWO"):
        resp = _get(client_2, alias)
        assert resp.status_code == 200 and resp.json()["snapshot_id"] == tpex_id_2, alias
    for wrong in ("2330.TWSE", "2330.TW"):
        assert _get(client_2, wrong).status_code == 404, wrong
    assert _get(client_2, "6488.TPEX").status_code == 200
    assert _get(client_2, "2330.TWSE", frequency="1d").status_code == 200
    changes_2 = snap_2._backend.total_changes()
    reconcile_day(istore_2, off_2_tpex, DAY, CFG, symbols=["2330"], clock=lambda: NOW + timedelta(minutes=15), snapshot_store=snap_2)
    assert _journal_line_count(snap_2) == lines_2
    assert snap_2._backend.total_changes() == changes_2
    snap_2.reload()
    assert snap_2.snapshot_current_stats()["mismatch_count"] == 0
    assert snap_2._shadow_error is None

    # Case 2b: Multi-day TWSE->TPEX switch on DAY updates TWSE to day_prev only and inserts TPEX atomically.
    client_2m, snap_2m, istore_2m = _setup("case2_multi", max_closes=600)
    off_2m_prev = _official("c2m_prev", "2330.TWSE", day=day_prev, close=102.0)
    off_2m_twse = _official("c2m_twse", "2330.TWSE", day=DAY, close=104.0)
    off_2m_tpex = _official("c2m_tpex", "2330.TWO", day=DAY, close=104.0)
    istore_2m.put_symbol_day("2330", day_prev, _bars("2330", day_prev, close=102.0))
    istore_2m.put_symbol_day("2330", DAY, _bars("2330", DAY, close=104.0))
    assert [r.outcome for r in reconcile_day(istore_2m, off_2m_prev, day_prev, CFG, symbols=["2330"], clock=lambda: NOW - timedelta(days=1), snapshot_store=snap_2m)] == ["pass"]
    assert [r.outcome for r in reconcile_day(istore_2m, off_2m_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_2m)] == ["pass"]
    res_2m_busy = _run_under_busy(
        snap_2m,
        lambda: reconcile_day(
            istore_2m, off_2m_tpex, DAY, CFG, symbols=["2330"], clock=lambda: NOW + timedelta(minutes=5), snapshot_store=snap_2m
        ),
    )
    assert [r.outcome for r in res_2m_busy] == ["pass"] and res_2m_busy[0].official_market == "TPEX"
    lines_2m = _journal_line_count(snap_2m)
    sqlite_2m_twse_stale = snap_2m._sqlite_get(("2330.TWSE", MINUTE_SNAPSHOT_DATASET))
    assert sqlite_2m_twse_stale is not None and sqlite_2m_twse_stale.points[-1].event_time == f"{DAY}T05:31:00Z"
    assert snap_2m._sqlite_get(("2330.TPEX", MINUTE_SNAPSHOT_DATASET)) is None
    assert _get(client_2m, "2330.TWSE").json()["event_time"] == f"{day_prev}T05:31:00Z"
    assert _get(client_2m, "2330.TPEX").json()["event_time"] == f"{DAY}T05:31:00Z"
    assert _get(client_2m, "2330").status_code == 404
    res_2m_retry = reconcile_day(
        istore_2m, off_2m_tpex, DAY, CFG, symbols=["2330"], clock=lambda: NOW + timedelta(minutes=10), snapshot_store=snap_2m
    )
    assert [r.outcome for r in res_2m_retry] == ["pass"]
    assert _journal_line_count(snap_2m) == lines_2m
    sqlite_2m_twse_after = snap_2m._sqlite_get(("2330.TWSE", MINUTE_SNAPSHOT_DATASET))
    assert sqlite_2m_twse_after is not None and sqlite_2m_twse_after.points[-1].event_time == f"{day_prev}T05:31:00Z"
    assert snap_2m._sqlite_get(("2330.TPEX", MINUTE_SNAPSHOT_DATASET)) is not None
    assert _get(client_2m, "2330.TWSE").json()["event_time"] == f"{day_prev}T05:31:00Z"
    assert _get(client_2m, "2330.TPEX").json()["event_time"] == f"{DAY}T05:31:00Z"
    assert _get(client_2m, "2330").status_code == 404  # dual-venue across two distinct dates
    changes_2m = snap_2m._backend.total_changes()
    reconcile_day(istore_2m, off_2m_tpex, DAY, CFG, symbols=["2330"], clock=lambda: NOW + timedelta(minutes=15), snapshot_store=snap_2m)
    assert _journal_line_count(snap_2m) == lines_2m
    assert snap_2m._backend.total_changes() == changes_2m
    snap_2m.reload()
    assert snap_2m.snapshot_current_stats()["mismatch_count"] == 0
    assert snap_2m._shadow_error is None

    # Case 3: First-time TWSE pass hits busy -> retry pass repairs missing SQLite row without reload.
    client_3, snap_3, istore_3 = _setup("case3_first_pass")
    off_3_twse = _official("c3_twse", "2330.TWSE", close=104.0)
    istore_3.put_symbol_day("2330", DAY, _bars("2330", DAY, close=104.0))
    res_3_busy = _run_under_busy(
        snap_3,
        lambda: reconcile_day(
            istore_3, off_3_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_3
        ),
    )
    assert [r.outcome for r in res_3_busy] == ["pass"]
    lines_3 = _journal_line_count(snap_3)
    assert ("2330.TWSE", MINUTE_SNAPSHOT_DATASET) in snap_3._latest_by_symbol
    assert snap_3._sqlite_get(("2330.TWSE", MINUTE_SNAPSHOT_DATASET)) is None
    for alias in ("2330", "2330.TWSE", "2330.TW"):
        assert _get(client_3, alias).status_code == 200, alias
    res_3_retry = reconcile_day(
        istore_3, off_3_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW + timedelta(minutes=5), snapshot_store=snap_3
    )
    assert [r.outcome for r in res_3_retry] == ["pass"]
    assert _journal_line_count(snap_3) == lines_3
    assert snap_3._sqlite_get(("2330.TWSE", MINUTE_SNAPSHOT_DATASET)) is not None
    twse_id_3 = _get(client_3, "2330.TWSE").json()["snapshot_id"]
    for alias in ("2330", "2330.TWSE", "2330.TW"):
        resp = _get(client_3, alias)
        assert resp.status_code == 200 and resp.json()["snapshot_id"] == twse_id_3, alias
    for wrong in ("2330.TPEX", "2330.TWO"):
        assert _get(client_3, wrong).status_code == 404, wrong
    changes_3 = snap_3._backend.total_changes()
    reconcile_day(istore_3, off_3_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW + timedelta(minutes=10), snapshot_store=snap_3)
    assert _journal_line_count(snap_3) == lines_3
    assert snap_3._backend.total_changes() == changes_3
    snap_3.reload()
    assert snap_3.snapshot_current_stats()["mismatch_count"] == 0
    assert snap_3._shadow_error is None


def test_dual_busy_retry_withdraw_sessions_and_ambiguous_sources(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", "dual")
    day_prev = "2026-11-09"

    def _setup(name: str, *, max_closes: int | None = None):
        mod = _load_source_main(monkeypatch, tmp_path / name)
        snap = mod.runtime.latest_market_snapshot_store
        if max_closes is not None:
            snap.max_closes = max_closes
        return TestClient(mod.app), snap, _store(tmp_path / f"{name}_intraday")

    def _official(name: str, symbol: str, *, day: str = DAY, close: float = 104.0) -> OfficialDaily:
        return OfficialDaily.from_snapshot(
            _write_run_files(
                tmp_path / name,
                [_line(_quote(symbol, day=day, close=close, high=max(110.0, close), low=95.0, open=100.0))],
                day=day,
            ),
            reader="run_files",
        )

    def _run_under_busy(snap: LatestMarketSnapshotStore, action: Any) -> Any:
        snap._shadow_error = None
        assert snap._backend.busy_timeout_ms == 2000
        assert int(snap._backend._connect().execute("PRAGMA busy_timeout").fetchone()[0]) == 2000
        blocker = sqlite3.connect(snap.sqlite_path, isolation_level=None)
        try:
            blocker.execute("BEGIN IMMEDIATE")
            result = action()
        finally:
            try:
                blocker.execute("ROLLBACK")
            finally:
                blocker.close()
        assert "2000 ms" in (snap._shadow_error or ""), snap._shadow_error
        return result

    # Case 4a: Bare withdraw_sessions hits busy -> wrong-exchange negative -> bare retry False cleans SQLite.
    client_4a, snap_4a, istore_4a = _setup("case4_bare")
    off_4a_2330 = _official("c4a_2330", "2330.TWSE")
    off_4a_6488 = _official("c4a_6488", "6488.TWO")
    istore_4a.put_symbol_day("2330", DAY, _bars("2330", DAY, close=104.0))
    istore_4a.put_symbol_day("6488.TWO", DAY, _bars("6488.TWO", DAY, close=104.0))
    assert [r.outcome for r in reconcile_day(istore_4a, off_4a_2330, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_4a)] == ["pass"]
    assert [r.outcome for r in reconcile_day(istore_4a, off_4a_6488, DAY, CFG, symbols=["6488.TWO"], clock=lambda: NOW, snapshot_store=snap_4a)] == ["pass"]
    daily_rec = SimpleNamespace(
        source_id="daily-fixture",
        connector_id="tw-daily",
        content_ref="fixture://daily/2330",
        is_rejected=False,
        created_at="2026-11-10T06:30:00Z",
        metadata={
            "normalized_row": {
                "symbol": "2330.TWSE",
                "symbol_canonical": "2330.TWSE",
                "market": "TWSE",
                "close": 104.0,
                "event_time": "2026-11-10T05:30:00Z",
            }
        },
    )
    snap_4a.append_normalized_records([daily_rec], ingest_run_id="daily-c4a", dataset=DAILY_SNAPSHOT_DATASET)
    old_id_4a = _get(client_4a, "2330.TWSE").json()["snapshot_id"]
    lines_4a_before = _journal_line_count(snap_4a)
    changes_4a_before = snap_4a._backend.total_changes()
    for wrong in ("2330.TPEX", "2330.TWO"):
        assert snap_4a.withdraw_sessions(wrong, MINUTE_SNAPSHOT_DATASET, [DAY]) is False
        assert _journal_line_count(snap_4a) == lines_4a_before
        assert snap_4a._backend.total_changes() == changes_4a_before
        assert _get(client_4a, "2330.TWSE").json()["snapshot_id"] == old_id_4a
    withdrawn_4a = _run_under_busy(
        snap_4a, lambda: snap_4a.withdraw_sessions("2330", MINUTE_SNAPSHOT_DATASET, [DAY])
    )
    assert withdrawn_4a is True
    lines_4a = _journal_line_count(snap_4a)
    assert snap_4a._sqlite_get(("2330.TWSE", MINUTE_SNAPSHOT_DATASET)) is not None
    for alias in ("2330", "2330.TWSE", "2330.TW"):
        assert _get(client_4a, alias).status_code == 404, alias
    assert snap_4a.withdraw_sessions("2330", MINUTE_SNAPSHOT_DATASET, [DAY]) is False
    assert _journal_line_count(snap_4a) == lines_4a
    assert snap_4a._sqlite_get(("2330.TWSE", MINUTE_SNAPSHOT_DATASET)) is None
    for alias in ("2330", "2330.TWSE", "2330.TW"):
        assert _get(client_4a, alias).status_code == 404, alias
    assert _get(client_4a, "6488.TPEX").status_code == 200
    assert _get(client_4a, "2330.TWSE", frequency="1d").status_code == 200
    changes_4a = snap_4a._backend.total_changes()
    assert snap_4a.withdraw_sessions("2330", MINUTE_SNAPSHOT_DATASET, [DAY]) is False
    assert _journal_line_count(snap_4a) == lines_4a
    assert snap_4a._backend.total_changes() == changes_4a
    snap_4a.reload()
    assert snap_4a.snapshot_current_stats()["mismatch_count"] == 0
    assert snap_4a._shadow_error is None

    # Case 4b: Explicit/alias withdraw_sessions multi-day retry preserves day_prev and sibling 2330.TPEX.
    day_prev2 = "2026-11-06"
    client_4b, snap_4b, istore_4b = _setup("case4_explicit_multi", max_closes=600)
    off_4b_prev = _official("c4b_prev", "2330.TWSE", day=day_prev, close=102.0)
    off_4b_day = _official("c4b_day", "2330.TWSE", day=DAY, close=104.0)
    off_4b_tpex = _official("c4b_tpex", "2330.TWO", day=day_prev2, close=101.0)
    istore_4b.put_symbol_day("2330.TWSE", day_prev, _bars("2330.TWSE", day_prev, close=102.0))
    istore_4b.put_symbol_day("2330.TWSE", DAY, _bars("2330.TWSE", DAY, close=104.0))
    istore_4b.put_symbol_day("2330.TWO", day_prev2, _bars("2330.TWO", day_prev2, close=101.0))
    assert [r.outcome for r in reconcile_day(istore_4b, off_4b_prev, day_prev, CFG, symbols=["2330.TWSE"], clock=lambda: NOW - timedelta(days=1), snapshot_store=snap_4b)] == ["pass"]
    assert [r.outcome for r in reconcile_day(istore_4b, off_4b_day, DAY, CFG, symbols=["2330.TWSE"], clock=lambda: NOW, snapshot_store=snap_4b)] == ["pass"]
    assert [r.outcome for r in reconcile_day(istore_4b, off_4b_tpex, day_prev2, CFG, symbols=["2330.TWO"], clock=lambda: NOW - timedelta(days=4), snapshot_store=snap_4b)] == ["pass"]
    tpex_id_4b = _get(client_4b, "2330.TPEX").json()["snapshot_id"]
    withdrawn_4b = _run_under_busy(
        snap_4b, lambda: snap_4b.withdraw_sessions("2330.TWSE", MINUTE_SNAPSHOT_DATASET, [DAY])
    )
    assert withdrawn_4b is True
    lines_4b = _journal_line_count(snap_4b)
    sqlite_4b_stale = snap_4b._sqlite_get(("2330.TWSE", MINUTE_SNAPSHOT_DATASET))
    assert sqlite_4b_stale is not None and sqlite_4b_stale.points[-1].event_time == f"{DAY}T05:31:00Z"
    assert _get(client_4b, "2330.TWSE").json()["event_time"] == f"{day_prev}T05:31:00Z"
    assert snap_4b.withdraw_sessions("2330.TW", MINUTE_SNAPSHOT_DATASET, [DAY]) is False
    assert _journal_line_count(snap_4b) == lines_4b
    sqlite_4b_after = snap_4b._sqlite_get(("2330.TWSE", MINUTE_SNAPSHOT_DATASET))
    assert sqlite_4b_after is not None and sqlite_4b_after.points[-1].event_time == f"{day_prev}T05:31:00Z"
    assert _get(client_4b, "2330.TWSE").json()["event_time"] == f"{day_prev}T05:31:00Z"
    assert _get(client_4b, "2330.TPEX").json()["snapshot_id"] == tpex_id_4b
    changes_4b = snap_4b._backend.total_changes()
    assert snap_4b.withdraw_sessions("2330.TWSE", MINUTE_SNAPSHOT_DATASET, [DAY]) is False
    assert _journal_line_count(snap_4b) == lines_4b
    assert snap_4b._backend.total_changes() == changes_4b
    snap_4b.reload()
    assert snap_4b.snapshot_current_stats()["mismatch_count"] == 0
    assert snap_4b._shadow_error is None

    # Case 5: Ambiguous minute sources withdrawal hits busy -> retry cleans SQLite residual without reload.
    client_5, snap_5, istore_5 = _setup("case5_ambiguous")
    off_5_twse = _official("c5_twse", "2330.TWSE", close=104.0)
    off_5_tpex = _official("c5_tpex", "2330.TWO", close=104.0)
    istore_5.put_symbol_day("2330", DAY, _bars_with_penultimate_close("2330", DAY, penultimate=101.0))
    assert [r.outcome for r in reconcile_day(istore_5, off_5_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_5)] == ["pass"]
    istore_5.put_symbol_day("2330.TWO", DAY, _bars_with_penultimate_close("2330.TWO", DAY, penultimate=102.0))
    rep_5_busy: dict[str, Any] = {}
    _run_under_busy(
        snap_5,
        lambda: reconcile_day(
            istore_5,
            off_5_tpex,
            DAY,
            CFG,
            symbols=["2330", "2330.TWO"],
            clock=lambda: NOW + timedelta(minutes=5),
            snapshot_store=snap_5,
            projection_report=rep_5_busy,
        ),
    )
    assert rep_5_busy["withdrawn"] == [{"symbol": "2330.TWSE", "session_date": DAY, "outcome": "ambiguous_minute_sources"}]
    lines_5 = _journal_line_count(snap_5)
    assert snap_5._sqlite_get(("2330.TWSE", MINUTE_SNAPSHOT_DATASET)) is not None
    assert _get(client_5, "2330.TWSE").status_code == 404
    rep_5_retry: dict[str, Any] = {}
    reconcile_day(
        istore_5,
        off_5_tpex,
        DAY,
        CFG,
        symbols=["2330", "2330.TWO"],
        clock=lambda: NOW + timedelta(minutes=10),
        snapshot_store=snap_5,
        projection_report=rep_5_retry,
    )
    assert rep_5_retry["withdrawn"] == []
    assert _journal_line_count(snap_5) == lines_5
    assert snap_5._sqlite_get(("2330.TWSE", MINUTE_SNAPSHOT_DATASET)) is None
    for alias in ("2330", "2330.TWSE", "2330.TW", "2330.TPEX", "2330.TWO"):
        assert _get(client_5, alias).status_code == 404, alias
    changes_5 = snap_5._backend.total_changes()
    reconcile_day(
        istore_5,
        off_5_tpex,
        DAY,
        CFG,
        symbols=["2330", "2330.TWO"],
        clock=lambda: NOW + timedelta(minutes=15),
        snapshot_store=snap_5,
    )
    assert _journal_line_count(snap_5) == lines_5
    assert snap_5._backend.total_changes() == changes_5
    snap_5.reload()
    assert snap_5.snapshot_current_stats()["mismatch_count"] == 0
    assert snap_5._shadow_error is None


@pytest.mark.parametrize("mode", MODES)
def test_minute_observed_at_preserves_subsecond_precision_and_pit_admission(
    tmp_path: Path, monkeypatch: Any, mode: str
) -> None:
    from services.execution.lean_runtime.intraday_settlement import (
        REASON_BAR_NOT_AVAILABLE,
        IntradayWindowError,
        plan_next_session_decision,
    )
    from services.source_ingestion.intraday_snapshot_projection import _max_bar_availability_ts

    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", mode)
    exact_ts = f"{DAY}T09:00:00.987654Z"
    mid_ts = f"{DAY}T09:00:00.500000Z"
    whole_ts = f"{DAY}T09:00:00Z"
    later_ts = f"{DAY}T09:00:00.999999Z"
    now_us = NOW.replace(microsecond=987654)

    # 1. Fresh write & reload across run_files (2330.TWSE and 6488.TWO, 271 bars each).
    mod_a = _load_source_main(monkeypatch, tmp_path / "fresh_svc")
    client_a = TestClient(mod_a.app)
    snap_a = mod_a.runtime.latest_market_snapshot_store
    istore_a = _store(tmp_path / "fresh_intraday")
    twse_rows = _bars("2330", DAY, close=104.0)
    tpex_rows = _bars("6488", DAY, close=108.0)
    istore_a.put_symbol_day("2330", DAY, twse_rows)
    istore_a.put_symbol_day("6488", DAY, tpex_rows)
    off_a = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "fresh_off",
            [
                _line(_quote("2330.TWSE", close=104.0, high=110.0, low=95.0, open=100.0)),
                _line(_quote("6488.TWO", close=108.0, high=110.0, low=95.0, open=100.0)),
            ],
        ),
        reader="run_files",
    )
    rep_a: dict[str, Any] = {}
    res_a = reconcile_day(
        istore_a,
        off_a,
        DAY,
        CFG,
        symbols=["2330", "6488"],
        clock=lambda: now_us,
        snapshot_store=snap_a,
        projection_report=rep_a,
    )
    by_sym_a = {r.symbol: r for r in res_a}
    assert by_sym_a["2330"].outcome == "pass" and by_sym_a["2330"].bar_availability_ts == exact_ts
    assert by_sym_a["6488"].outcome == "pass" and by_sym_a["6488"].bar_availability_ts == exact_ts
    assert rep_a["updated_snapshot_count"] == 2

    def _assert_fresh_view(label: str) -> None:
        for base_sym, valid_aliases, wrong_aliases, exp_rows in (
            ("2330", ("2330", "2330.TWSE", "2330.TW"), ("2330.TPEX", "2330.TWO"), twse_rows),
            ("6488", ("6488", "6488.TPEX", "6488.TWO"), ("6488.TWSE", "6488.TW"), tpex_rows),
        ):
            base_resp = _get(client_a, base_sym)
            assert base_resp.status_code == 200, (mode, label, base_sym, base_resp.text)
            base_body = base_resp.json()
            assert base_body["observed_at"] == exact_ts == by_sym_a[base_sym].bar_availability_ts, (
                mode,
                label,
                base_sym,
                base_body["observed_at"],
            )
            assert base_body["closes"] == [r["close"] for r in exp_rows][-60:]
            for alias in valid_aliases:
                resp = _get(client_a, alias)
                assert resp.status_code == 200, (mode, label, alias, resp.text)
                assert resp.json()["symbol"] == alias
                assert resp.json()["observed_at"] == exact_ts
                assert _body_without_symbol(resp.json()) == _body_without_symbol(base_body)
            for wrong in wrong_aliases:
                assert _get(client_a, wrong).status_code == 404, (mode, label, wrong)
            # Both ground-truth bar_availability_ts and API observed_at reject 09:00:00.500000Z.
            for label_ts, avail_ts in (
                ("truth", by_sym_a[base_sym].bar_availability_ts),
                ("api", base_body["observed_at"]),
            ):
                with pytest.raises(IntradayWindowError) as exc_info:
                    plan_next_session_decision(
                        event_time=base_body["event_time"],
                        bar_availability_ts=avail_ts,
                        decision_time=mid_ts,
                        bar_frequency="1m",
                    )
                assert exc_info.value.reason == REASON_BAR_NOT_AVAILABLE, (mode, label, base_sym, label_ts)
            admitted = plan_next_session_decision(
                event_time=base_body["event_time"],
                bar_availability_ts=base_body["observed_at"],
                decision_time=exact_ts,
                bar_frequency="1m",
            )
            assert admitted.bar_frequency == "1m"
        if mode == "dual":
            assert snap_a.snapshot_current_stats()["mismatch_count"] == 0, (mode, label)

    _assert_fresh_view("before_reload")
    snap_a.reload()
    _assert_fresh_view("after_reload")
    reopened_a = LatestMarketSnapshotStore(snap_a.path, store_mode=mode)
    for alias in ("2330", "2330.TWSE", "2330.TW", "6488", "6488.TPEX", "6488.TWO"):
        got = reopened_a.get(alias, MINUTE_SNAPSHOT_DATASET)
        assert got is not None and got.observed_at == exact_ts, (mode, alias)
    for wrong in ("2330.TPEX", "2330.TWO", "6488.TWSE", "6488.TW"):
        assert reopened_a.get(wrong, MINUTE_SNAPSHOT_DATASET) is None, (mode, wrong)

    # 2. Same-second correction once + identical replay zero writes + reload + alias regression.
    mod_b = _load_source_main(monkeypatch, tmp_path / "corr_svc")
    client_b = TestClient(mod_b.app)
    snap_b = mod_b.runtime.latest_market_snapshot_store
    istore_b = _store(tmp_path / "corr_intraday")
    istore_b.put_symbol_day("2330", DAY, _bars("2330", DAY, close=104.0))
    off_b1 = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "corr_off_1",
            [_line(_quote("2330.TWSE", day=DAY, close=104.0, high=110.0, low=95.0, open=100.0, available_time=f"{DAY}T06:30:00Z"))],
            day=DAY,
        ),
        reader="run_files",
    )
    off_b2 = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "corr_off_2",
            [_line(_quote("2330.TWSE", day=DAY, close=104.0, high=110.0, low=95.0, open=100.0, available_time=f"{DAY}T06:31:00Z"))],
            day=DAY,
        ),
        reader="run_files",
    )
    rep_b1: dict[str, Any] = {}
    res_b1 = reconcile_day(
        istore_b, off_b1, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_b, projection_report=rep_b1
    )
    assert [r.outcome for r in res_b1] == ["pass"] and res_b1[0].unchanged is False
    assert res_b1[0].bar_availability_ts == whole_ts
    assert rep_b1["updated_snapshot_count"] == 1
    assert _get(client_b, "2330").json()["observed_at"] == whole_ts

    rep_b2: dict[str, Any] = {}
    res_b2 = reconcile_day(
        istore_b, off_b2, DAY, CFG, symbols=["2330"], clock=lambda: now_us, snapshot_store=snap_b, projection_report=rep_b2
    )
    assert [r.outcome for r in res_b2] == ["pass"] and res_b2[0].unchanged is False
    assert res_b2[0].bar_availability_ts == exact_ts
    assert rep_b2["updated_snapshot_count"] == 1
    assert rep_b2["withdrawn"] == []

    def _assert_corr_view(label: str) -> None:
        for alias in ("2330", "2330.TWSE", "2330.TW"):
            resp = _get(client_b, alias)
            assert resp.status_code == 200, (mode, label, alias, resp.text)
            body = resp.json()
            assert body["observed_at"] == exact_ts, (mode, label, alias, body["observed_at"])
        for wrong in ("2330.TPEX", "2330.TWO"):
            assert _get(client_b, wrong).status_code == 404, (mode, label, wrong)
        event_time = _get(client_b, "2330").json()["event_time"]
        with pytest.raises(IntradayWindowError) as exc_info:
            plan_next_session_decision(
                event_time=event_time,
                bar_availability_ts=exact_ts,
                decision_time=mid_ts,
                bar_frequency="1m",
            )
        assert exc_info.value.reason == REASON_BAR_NOT_AVAILABLE
        assert (
            plan_next_session_decision(
                event_time=event_time,
                bar_availability_ts=exact_ts,
                decision_time=exact_ts,
                bar_frequency="1m",
            ).bar_frequency
            == "1m"
        )
        if mode == "dual":
            assert snap_b.snapshot_current_stats()["mismatch_count"] == 0, (mode, label)

    _assert_corr_view("before_reload")
    snap_b.reload()
    _assert_corr_view("after_reload")

    lines_b = _journal_line_count(snap_b) if mode != "sqlite" else None
    changes_b = snap_b._backend.total_changes() if mode != "journal" else None
    rep_b3: dict[str, Any] = {}
    res_b3 = reconcile_day(
        istore_b,
        off_b2,
        DAY,
        CFG,
        symbols=["2330"],
        clock=lambda: NOW + timedelta(minutes=5),
        snapshot_store=snap_b,
        projection_report=rep_b3,
    )
    assert [r.outcome for r in res_b3] == ["pass"] and res_b3[0].unchanged is True
    assert res_b3[0].bar_availability_ts == exact_ts
    assert rep_b3["updated_snapshot_count"] == 0
    if mode != "sqlite":
        assert _journal_line_count(snap_b) == lines_b
    if mode != "journal":
        assert snap_b._backend.total_changes() == changes_b
    snap_b.reload()
    _assert_corr_view("after_replay_reload")

    # 3. Chronological comparison of fractional vs non-fractional UTC timestamps & non-backdating.
    current_snap = snap_b.get("2330.TWSE", MINUTE_SNAPSHOT_DATASET)
    assert current_snap is not None
    last_pt = current_snap.points[-1]
    replay_rec = SimpleNamespace(
        source_id=last_pt.source_id,
        connector_id=last_pt.connector_id,
        content_ref=last_pt.content_ref,
        is_rejected=False,
        created_at=exact_ts,
        metadata={
            "normalized_row": {
                "dataset": MINUTE_SNAPSHOT_DATASET,
                "symbol": "2330.TWSE",
                "symbol_canonical": "2330.TWSE",
                "close": last_pt.close,
                "event_time": last_pt.event_time,
            },
            "dataset": MINUTE_SNAPSHOT_DATASET,
        },
    )
    for earlier_or_eq in (
        whole_ts,
        mid_ts,
        f"{DAY}T09:00:00.987654+00:00",
        f"{DAY}T17:00:00.987654+08:00",
    ):
        batch_noop = snap_b.append_normalized_records(
            [replay_rec],
            ingest_run_id=last_pt.ingest_run_id,
            observed_at=earlier_or_eq,
            dataset=MINUTE_SNAPSHOT_DATASET,
        )
        assert batch_noop["updated_snapshot_count"] == 0, (mode, earlier_or_eq)
        assert snap_b.get("2330.TWSE", MINUTE_SNAPSHOT_DATASET).observed_at == exact_ts
        if mode != "sqlite":
            assert _journal_line_count(snap_b) == lines_b
        if mode != "journal":
            assert snap_b._backend.total_changes() == changes_b

    batch_later = snap_b.append_normalized_records(
        [replay_rec],
        ingest_run_id=last_pt.ingest_run_id,
        observed_at=later_ts,
        dataset=MINUTE_SNAPSHOT_DATASET,
    )
    assert batch_later["updated_snapshot_count"] == 1
    assert snap_b.get("2330.TWSE", MINUTE_SNAPSHOT_DATASET).observed_at == later_ts
    snap_b.reload()
    assert snap_b.get("2330.TWSE", MINUTE_SNAPSHOT_DATASET).observed_at == later_ts
    lines_after_later = _journal_line_count(snap_b) if mode != "sqlite" else None
    changes_after_later = snap_b._backend.total_changes() if mode != "journal" else None
    assert (
        snap_b.append_normalized_records(
            [replay_rec],
            ingest_run_id=last_pt.ingest_run_id,
            observed_at=later_ts,
            dataset=MINUTE_SNAPSHOT_DATASET,
        )["updated_snapshot_count"]
        == 0
    )
    if mode != "sqlite":
        assert _journal_line_count(snap_b) == lines_after_later
    if mode != "journal":
        assert snap_b._backend.total_changes() == changes_after_later

    assert _max_bar_availability_ts([{"bar_availability_ts": whole_ts}, {"bar_availability_ts": exact_ts}]) == exact_ts
    assert _max_bar_availability_ts([{"bar_availability_ts": exact_ts}, {"bar_availability_ts": whole_ts}]) == exact_ts

    # 4. Daily and other non-1m frequencies keep whole-second observed_at truncation.
    daily_rec = SimpleNamespace(
        source_id="official-fixture",
        connector_id="tw-official-daily",
        content_ref="fixture://daily/2330",
        is_rejected=False,
        created_at=exact_ts,
        metadata={
            "normalized_row": {
                "dataset": DAILY_SNAPSHOT_DATASET,
                "symbol": "2330.TWSE",
                "symbol_canonical": "2330.TWSE",
                "close": 104.0,
                "event_time": f"{DAY}T05:30:00Z",
                "market": "TW",
            },
            "dataset": DAILY_SNAPSHOT_DATASET,
        },
    )
    d1 = snap_b.append_normalized_records([daily_rec], ingest_run_id="daily-r1", observed_at=exact_ts)
    assert d1["updated_snapshot_count"] == 1
    assert snap_b.get("2330.TWSE", DAILY_SNAPSHOT_DATASET).observed_at == whole_ts
    d2 = snap_b.append_normalized_records([daily_rec], ingest_run_id="daily-r1", observed_at=later_ts)
    assert d2["updated_snapshot_count"] == 0
    assert snap_b.get("2330.TWSE", DAILY_SNAPSHOT_DATASET).observed_at == whole_ts

    snap_5m = LatestMarketSnapshot(
        symbol="2330.TWSE",
        points=(
            MarketSnapshotPoint(
                event_time=f"{DAY}T05:30:00Z",
                close=104.0,
                source_id="finmind:TaiwanStockKBar",
                connector_id="tw-finmind-kbar-1m",
                content_ref=f"intraday-store://tw_price_1m/{DAY}/2330?sha256={'a' * 64}",
                ingest_run_id="r5m",
            ),
        ),
        observed_at=exact_ts,
        dataset="tw_price_5m",
    )
    assert snap_5m.observed_at == whole_ts


def test_dual_busy_switch_then_new_market_fail_and_bare_quarantine_no_stale_read(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", "dual")
    day_prev = "2026-11-09"

    def _setup(name: str, *, max_closes: int | None = None):
        mod = _load_source_main(monkeypatch, tmp_path / name)
        snap = mod.runtime.latest_market_snapshot_store
        if max_closes is not None:
            snap.max_closes = max_closes
        return TestClient(mod.app), snap, _store(tmp_path / f"{name}_intraday")

    def _official(name: str, symbol: str, *, day: str = DAY, close: float = 104.0) -> OfficialDaily:
        return OfficialDaily.from_snapshot(
            _write_run_files(
                tmp_path / name,
                [_line(_quote(symbol, day=day, close=close, high=max(110.0, close), low=95.0, open=100.0))],
                day=day,
            ),
            reader="run_files",
        )

    def _run_under_busy(snap: LatestMarketSnapshotStore, action: Any) -> Any:
        snap._shadow_error = None
        assert snap._backend.busy_timeout_ms == 2000
        assert int(snap._backend._connect().execute("PRAGMA busy_timeout").fetchone()[0]) == 2000
        blocker = sqlite3.connect(snap.sqlite_path, isolation_level=None)
        try:
            blocker.execute("BEGIN IMMEDIATE")
            result = action()
        finally:
            try:
                blocker.execute("ROLLBACK")
            finally:
                blocker.close()
        assert "2000 ms" in (snap._shadow_error or ""), snap._shadow_error
        return result

    # Subcase 1: TWSE -> TPEX switch hits real 2000ms busy, then new market fails (no reload).
    client_1, snap_1, istore_1 = _setup("switch_twse_tpex_fail")
    for sym in ("2330", "2330.TWO", "2317"):
        istore_1.put_symbol_day(sym, DAY, _bars(sym, DAY, close=104.0))
    off_1_twse = _official("s1_twse", "2330.TWSE", close=104.0)
    off_1_tpex = _official("s1_tpex", "2330.TWO", close=104.0)
    off_1_tpex_fail = _official("s1_tpex_fail", "2330.TWO", close=150.0)
    off_1_2317 = _official("s1_2317", "2317.TWSE", close=104.0)

    assert [
        r.outcome
        for r in reconcile_day(
            istore_1, off_1_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_1
        )
    ] == ["pass"]
    rep_1_switch: dict[str, Any] = {}
    res_1_switch = _run_under_busy(
        snap_1,
        lambda: reconcile_day(
            istore_1,
            off_1_tpex,
            DAY,
            CFG,
            symbols=["2330.TWO"],
            clock=lambda: NOW + timedelta(minutes=5),
            snapshot_store=snap_1,
            projection_report=rep_1_switch,
        ),
    )
    assert [r.outcome for r in res_1_switch] == ["pass"] and res_1_switch[0].official_market == "TPEX"
    assert rep_1_switch["withdrawn"] == [{"symbol": "2330", "session_date": DAY, "outcome": "superseded_market"}]
    # Immediately after unlock (no retry, no reload): SQLite is stale, HTTP matches committed journal.
    assert snap_1._sqlite_get(("2330.TWSE", MINUTE_SNAPSHOT_DATASET)) is not None
    assert snap_1._sqlite_get(("2330.TPEX", MINUTE_SNAPSHOT_DATASET)) is None
    for stale in ("2330.TWSE", "2330.TW"):
        assert _get(client_1, stale).status_code == 404, stale
    tpex_id_1 = _get(client_1, "2330.TPEX").json()["snapshot_id"]
    for alias in ("2330", "2330.TPEX", "2330.TWO"):
        resp = _get(client_1, alias)
        assert resp.status_code == 200 and resp.json()["snapshot_id"] == tpex_id_1, alias

    res_1_fail = reconcile_day(
        istore_1,
        off_1_tpex_fail,
        DAY,
        CFG,
        symbols=["2330.TWO"],
        clock=lambda: NOW + timedelta(minutes=10),
        snapshot_store=snap_1,
    )
    assert [r.outcome for r in res_1_fail] == ["fail"]
    assert snap_1._sqlite_get(("2330.TWSE", MINUTE_SNAPSHOT_DATASET)) is None
    assert snap_1._sqlite_get(("2330.TPEX", MINUTE_SNAPSHOT_DATASET)) is None
    assert not any(sym.startswith("2330") for sym, ds in snap_1._latest_by_symbol if ds == MINUTE_SNAPSHOT_DATASET)
    for alias in ("2330", "2330.TWSE", "2330.TW", "2330.TPEX", "2330.TWO"):
        assert _get(client_1, alias).status_code == 404, alias

    lines_1 = _journal_line_count(snap_1)
    changes_1 = snap_1._backend.total_changes()
    res_1_retry = reconcile_day(
        istore_1,
        off_1_tpex_fail,
        DAY,
        CFG,
        symbols=["2330.TWO"],
        clock=lambda: NOW + timedelta(minutes=15),
        snapshot_store=snap_1,
    )
    assert [r.outcome for r in res_1_retry] == ["already_quarantined"]
    assert _journal_line_count(snap_1) == lines_1
    assert snap_1._backend.total_changes() == changes_1
    for alias in ("2330", "2330.TWSE", "2330.TW", "2330.TPEX", "2330.TWO"):
        assert _get(client_1, alias).status_code == 404, alias

    res_1_2317 = reconcile_day(
        istore_1,
        off_1_2317,
        DAY,
        CFG,
        symbols=["2317"],
        clock=lambda: NOW + timedelta(minutes=20),
        snapshot_store=snap_1,
    )
    assert [r.outcome for r in res_1_2317] == ["pass"]
    for alias in ("2317", "2317.TWSE", "2317.TW"):
        assert _get(client_1, alias).status_code == 200, alias
    for alias in ("2330", "2330.TWSE", "2330.TW", "2330.TPEX", "2330.TWO"):
        assert _get(client_1, alias).status_code == 404, alias
    lines_1_2317 = _journal_line_count(snap_1)
    changes_1_2317 = snap_1._backend.total_changes()
    assert [
        r.outcome
        for r in reconcile_day(
            istore_1,
            off_1_2317,
            DAY,
            CFG,
            symbols=["2317"],
            clock=lambda: NOW + timedelta(minutes=25),
            snapshot_store=snap_1,
        )
    ] == ["pass"]
    assert _journal_line_count(snap_1) == lines_1_2317
    assert snap_1._backend.total_changes() == changes_1_2317
    snap_1.reload()
    assert snap_1.snapshot_current_stats()["mismatch_count"] == 0
    assert snap_1._shadow_error is None

    # Subcase 2: Reverse TPEX -> TWSE switch hits real 2000ms busy, then TWSE fails (no reload).
    client_2, snap_2, istore_2 = _setup("switch_tpex_twse_fail")
    for sym in ("2330", "2330.TWSE", "2317"):
        istore_2.put_symbol_day(sym, DAY, _bars(sym, DAY, close=104.0))
    off_2_tpex = _official("s2_tpex", "2330.TWO", close=104.0)
    off_2_twse = _official("s2_twse", "2330.TWSE", close=104.0)
    off_2_twse_fail = _official("s2_twse_fail", "2330.TWSE", close=150.0)
    off_2_2317 = _official("s2_2317", "2317.TWSE", close=104.0)

    assert [
        r.outcome
        for r in reconcile_day(
            istore_2, off_2_tpex, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_2
        )
    ] == ["pass"]
    rep_2_switch: dict[str, Any] = {}
    res_2_switch = _run_under_busy(
        snap_2,
        lambda: reconcile_day(
            istore_2,
            off_2_twse,
            DAY,
            CFG,
            symbols=["2330.TWSE"],
            clock=lambda: NOW + timedelta(minutes=5),
            snapshot_store=snap_2,
            projection_report=rep_2_switch,
        ),
    )
    assert [r.outcome for r in res_2_switch] == ["pass"] and res_2_switch[0].official_market == "TWSE"
    assert rep_2_switch["withdrawn"] == [{"symbol": "2330", "session_date": DAY, "outcome": "superseded_market"}]
    assert snap_2._sqlite_get(("2330.TPEX", MINUTE_SNAPSHOT_DATASET)) is not None
    assert snap_2._sqlite_get(("2330.TWSE", MINUTE_SNAPSHOT_DATASET)) is None
    for stale in ("2330.TPEX", "2330.TWO"):
        assert _get(client_2, stale).status_code == 404, stale
    twse_id_2 = _get(client_2, "2330.TWSE").json()["snapshot_id"]
    for alias in ("2330", "2330.TWSE", "2330.TW"):
        resp = _get(client_2, alias)
        assert resp.status_code == 200 and resp.json()["snapshot_id"] == twse_id_2, alias

    assert [
        r.outcome
        for r in reconcile_day(
            istore_2,
            off_2_twse_fail,
            DAY,
            CFG,
            symbols=["2330.TWSE"],
            clock=lambda: NOW + timedelta(minutes=10),
            snapshot_store=snap_2,
        )
    ] == ["fail"]
    assert snap_2._sqlite_get(("2330.TPEX", MINUTE_SNAPSHOT_DATASET)) is None
    assert snap_2._sqlite_get(("2330.TWSE", MINUTE_SNAPSHOT_DATASET)) is None
    for alias in ("2330", "2330.TWSE", "2330.TW", "2330.TPEX", "2330.TWO"):
        assert _get(client_2, alias).status_code == 404, alias
    lines_2 = _journal_line_count(snap_2)
    changes_2 = snap_2._backend.total_changes()
    assert [
        r.outcome
        for r in reconcile_day(
            istore_2,
            off_2_twse_fail,
            DAY,
            CFG,
            symbols=["2330.TWSE"],
            clock=lambda: NOW + timedelta(minutes=15),
            snapshot_store=snap_2,
        )
    ] == ["already_quarantined"]
    assert _journal_line_count(snap_2) == lines_2
    assert snap_2._backend.total_changes() == changes_2
    assert [
        r.outcome
        for r in reconcile_day(
            istore_2,
            off_2_2317,
            DAY,
            CFG,
            symbols=["2317"],
            clock=lambda: NOW + timedelta(minutes=20),
            snapshot_store=snap_2,
        )
    ] == ["pass"]
    lines_2_2317 = _journal_line_count(snap_2)
    changes_2_2317 = snap_2._backend.total_changes()
    assert [
        r.outcome
        for r in reconcile_day(
            istore_2,
            off_2_2317,
            DAY,
            CFG,
            symbols=["2317"],
            clock=lambda: NOW + timedelta(minutes=25),
            snapshot_store=snap_2,
        )
    ] == ["pass"]
    assert _journal_line_count(snap_2) == lines_2_2317
    assert snap_2._backend.total_changes() == changes_2_2317
    snap_2.reload()
    assert snap_2.snapshot_current_stats()["mismatch_count"] == 0
    assert snap_2._shadow_error is None

    # Subcase 3: Multi-day + valid sibling + daily protection, plus explicit wrong-market fail isolation.
    client_3, snap_3, istore_3 = _setup("switch_multiday_protect", max_closes=600)
    istore_3.put_symbol_day("2330.TWSE", day_prev, _bars("2330.TWSE", day_prev, close=102.0))
    istore_3.put_symbol_day("2330.TWSE", DAY, _bars("2330.TWSE", DAY, close=104.0))
    istore_3.put_symbol_day("2330.TWO", DAY, _bars("2330.TWO", DAY, close=104.0))
    istore_3.put_symbol_day("6488.TWO", DAY, _bars("6488.TWO", DAY, close=104.0))
    off_3_prev = _official("s3_prev", "2330.TWSE", day=day_prev, close=102.0)
    off_3_twse = _official("s3_twse", "2330.TWSE", day=DAY, close=104.0)
    off_3_tpex = _official("s3_tpex", "2330.TWO", day=DAY, close=104.0)
    off_3_tpex_fail = _official("s3_tpex_fail", "2330.TWO", day=DAY, close=150.0)
    off_3_6488 = _official("s3_6488", "6488.TWO", day=DAY, close=104.0)
    daily_rec_3 = SimpleNamespace(
        source_id="daily-fixture",
        connector_id="tw-daily",
        content_ref="fixture://daily/2330",
        is_rejected=False,
        created_at="2026-11-10T06:30:00Z",
        metadata={
            "normalized_row": {
                "symbol": "2330.TWSE",
                "symbol_canonical": "2330.TWSE",
                "market": "TWSE",
                "close": 104.0,
                "event_time": "2026-11-10T05:30:00Z",
            }
        },
    )
    snap_3.append_normalized_records([daily_rec_3], ingest_run_id="daily-s3", dataset=DAILY_SNAPSHOT_DATASET)
    assert [
        r.outcome
        for r in reconcile_day(
            istore_3, off_3_6488, DAY, CFG, symbols=["6488.TWO"], clock=lambda: NOW, snapshot_store=snap_3
        )
    ] == ["pass"]
    assert [
        r.outcome
        for r in reconcile_day(
            istore_3, off_3_prev, day_prev, CFG, symbols=["2330.TWSE"], clock=lambda: NOW - timedelta(days=1), snapshot_store=snap_3
        )
    ] == ["pass"]
    assert [
        r.outcome
        for r in reconcile_day(
            istore_3, off_3_twse, DAY, CFG, symbols=["2330.TWSE"], clock=lambda: NOW, snapshot_store=snap_3
        )
    ] == ["pass"]

    # Explicit 2330.TWO failure on DAY while 2330.TWSE is valid must leave 2330.TWSE untouched.
    twse_3_before = _get(client_3, "2330.TWSE").json()["snapshot_id"]
    lines_3_pre = _journal_line_count(snap_3)
    changes_3_pre = snap_3._backend.total_changes()
    assert [
        r.outcome
        for r in reconcile_day(
            istore_3, off_3_tpex_fail, DAY, CFG, symbols=["2330.TWO"], clock=lambda: NOW + timedelta(minutes=2), snapshot_store=snap_3
        )
    ] == ["fail"]
    assert _journal_line_count(snap_3) == lines_3_pre
    assert snap_3._backend.total_changes() == changes_3_pre
    assert _get(client_3, "2330.TWSE").json()["snapshot_id"] == twse_3_before

    # Busy switch DAY to TPEX on a fresh store (avoid quarantine on 2330.TWO).
    client_3b, snap_3b, istore_3b = _setup("switch_multiday_busy", max_closes=600)
    istore_3b.put_symbol_day("2330.TWSE", day_prev, _bars("2330.TWSE", day_prev, close=102.0))
    istore_3b.put_symbol_day("2330.TWSE", DAY, _bars("2330.TWSE", DAY, close=104.0))
    istore_3b.put_symbol_day("2330.TWO", DAY, _bars("2330.TWO", DAY, close=104.0))
    istore_3b.put_symbol_day("6488.TWO", DAY, _bars("6488.TWO", DAY, close=104.0))
    snap_3b.append_normalized_records([daily_rec_3], ingest_run_id="daily-s3b", dataset=DAILY_SNAPSHOT_DATASET)
    assert [
        r.outcome
        for r in reconcile_day(
            istore_3b, off_3_6488, DAY, CFG, symbols=["6488.TWO"], clock=lambda: NOW, snapshot_store=snap_3b
        )
    ] == ["pass"]
    assert [
        r.outcome
        for r in reconcile_day(
            istore_3b, off_3_prev, day_prev, CFG, symbols=["2330.TWSE"], clock=lambda: NOW - timedelta(days=1), snapshot_store=snap_3b
        )
    ] == ["pass"]
    assert [
        r.outcome
        for r in reconcile_day(
            istore_3b, off_3_twse, DAY, CFG, symbols=["2330.TWSE"], clock=lambda: NOW, snapshot_store=snap_3b
        )
    ] == ["pass"]
    _run_under_busy(
        snap_3b,
        lambda: reconcile_day(
            istore_3b, off_3_tpex, DAY, CFG, symbols=["2330.TWO"], clock=lambda: NOW + timedelta(minutes=5), snapshot_store=snap_3b
        ),
    )
    assert _get(client_3b, "2330.TWSE").json()["event_time"] == f"{day_prev}T05:31:00Z"
    assert _get(client_3b, "2330.TPEX").json()["event_time"] == f"{DAY}T05:31:00Z"
    assert _get(client_3b, "2330").status_code == 404

    assert [
        r.outcome
        for r in reconcile_day(
            istore_3b, off_3_tpex_fail, DAY, CFG, symbols=["2330.TWO"], clock=lambda: NOW + timedelta(minutes=10), snapshot_store=snap_3b
        )
    ] == ["fail"]
    sqlite_3b_twse = snap_3b._sqlite_get(("2330.TWSE", MINUTE_SNAPSHOT_DATASET))
    assert sqlite_3b_twse is not None and sqlite_3b_twse.points[-1].event_time == f"{day_prev}T05:31:00Z"
    assert snap_3b._sqlite_get(("2330.TPEX", MINUTE_SNAPSHOT_DATASET)) is None
    for alias in ("2330", "2330.TWSE", "2330.TW"):
        resp = _get(client_3b, alias)
        assert resp.status_code == 200 and resp.json()["event_time"] == f"{day_prev}T05:31:00Z", alias
    for alias in ("2330.TPEX", "2330.TWO"):
        assert _get(client_3b, alias).status_code == 404, alias
    assert _get(client_3b, "6488.TPEX").status_code == 200
    assert _get(client_3b, "2330.TWSE", frequency="1d").status_code == 200
    lines_3b = _journal_line_count(snap_3b)
    changes_3b = snap_3b._backend.total_changes()
    assert [
        r.outcome
        for r in reconcile_day(
            istore_3b, off_3_tpex_fail, DAY, CFG, symbols=["2330.TWO"], clock=lambda: NOW + timedelta(minutes=15), snapshot_store=snap_3b
        )
    ] == ["already_quarantined"]
    assert _journal_line_count(snap_3b) == lines_3b
    assert snap_3b._backend.total_changes() == changes_3b
    snap_3b.reload()
    assert snap_3b.snapshot_current_stats()["mismatch_count"] == 0
    assert snap_3b._shadow_error is None

    # Subcase 4a: Standalone bare quarantine under busy -> immediate 404 -> healed by unrelated 2317 pass.
    client_4a, snap_4a, istore_4a = _setup("bare_quarantine_heal_by_2317")
    for sym in ("2330", "2317"):
        istore_4a.put_symbol_day(sym, DAY, _bars(sym, DAY, close=104.0))
    off_4a_ok = _official("s4a_ok", "2330.TWSE", close=104.0)
    off_4a_fail = _official("s4a_fail", "2330.TWSE", close=150.0)
    off_4a_2317 = _official("s4a_2317", "2317.TWSE", close=104.0)
    assert [
        r.outcome
        for r in reconcile_day(
            istore_4a, off_4a_ok, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_4a
        )
    ] == ["pass"]
    res_4a_fail = _run_under_busy(
        snap_4a,
        lambda: reconcile_day(
            istore_4a, off_4a_fail, DAY, CFG, symbols=["2330"], clock=lambda: NOW + timedelta(minutes=5), snapshot_store=snap_4a
        ),
    )
    assert [r.outcome for r in res_4a_fail] == ["fail"]
    assert snap_4a._sqlite_get(("2330.TWSE", MINUTE_SNAPSHOT_DATASET)) is not None
    for alias in ("2330", "2330.TWSE", "2330.TW"):
        assert _get(client_4a, alias).status_code == 404, alias
    assert [
        r.outcome
        for r in reconcile_day(
            istore_4a, off_4a_2317, DAY, CFG, symbols=["2317"], clock=lambda: NOW + timedelta(minutes=10), snapshot_store=snap_4a
        )
    ] == ["pass"]
    assert snap_4a._sqlite_get(("2330.TWSE", MINUTE_SNAPSHOT_DATASET)) is None
    assert _get(client_4a, "2317").status_code == 200
    for alias in ("2330", "2330.TWSE", "2330.TW"):
        assert _get(client_4a, alias).status_code == 404, alias
    lines_4a = _journal_line_count(snap_4a)
    changes_4a = snap_4a._backend.total_changes()
    assert [
        r.outcome
        for r in reconcile_day(
            istore_4a, off_4a_2317, DAY, CFG, symbols=["2317"], clock=lambda: NOW + timedelta(minutes=15), snapshot_store=snap_4a
        )
    ] == ["pass"]
    assert _journal_line_count(snap_4a) == lines_4a
    assert snap_4a._backend.total_changes() == changes_4a
    snap_4a.reload()
    assert snap_4a.snapshot_current_stats()["mismatch_count"] == 0
    assert snap_4a._shadow_error is None

    # Subcase 4b: Cross-instance same-bare repair when second instance has empty _shadow_dirty_minute_bares.
    client_4b, snap_4b, istore_4b = _setup("cross_instance_same_bare")
    for sym in ("2330", "2330.TWO"):
        istore_4b.put_symbol_day(sym, DAY, _bars(sym, DAY, close=104.0))
    off_4b_twse = _official("s4b_twse", "2330.TWSE", close=104.0)
    off_4b_tpex = _official("s4b_tpex", "2330.TWO", close=104.0)
    off_4b_tpex_fail = _official("s4b_tpex_fail", "2330.TWO", close=150.0)
    assert [
        r.outcome
        for r in reconcile_day(
            istore_4b, off_4b_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_4b
        )
    ] == ["pass"]
    snap_4b_other = LatestMarketSnapshotStore(snap_4b.path, store_mode="dual")
    assert snap_4b_other._shadow_dirty_minute_bares == set()
    _run_under_busy(
        snap_4b,
        lambda: reconcile_day(
            istore_4b, off_4b_tpex, DAY, CFG, symbols=["2330.TWO"], clock=lambda: NOW + timedelta(minutes=5), snapshot_store=snap_4b
        ),
    )
    assert snap_4b._sqlite_get(("2330.TWSE", MINUTE_SNAPSHOT_DATASET)) is not None
    assert snap_4b_other._shadow_dirty_minute_bares == set()
    assert [
        r.outcome
        for r in reconcile_day(
            istore_4b, off_4b_tpex_fail, DAY, CFG, symbols=["2330.TWO"], clock=lambda: NOW + timedelta(minutes=10), snapshot_store=snap_4b_other
        )
    ] == ["fail"]
    assert snap_4b_other._sqlite_get(("2330.TWSE", MINUTE_SNAPSHOT_DATASET)) is None
    assert snap_4b_other._sqlite_get(("2330.TPEX", MINUTE_SNAPSHOT_DATASET)) is None
    for alias in ("2330", "2330.TWSE", "2330.TW", "2330.TPEX", "2330.TWO"):
        assert _get(client_4b, alias).status_code == 404, alias
    snap_4b.reload()
    snap_4b_other.reload()
    assert snap_4b.snapshot_current_stats()["mismatch_count"] == 0
    assert snap_4b_other.snapshot_current_stats()["mismatch_count"] == 0
    assert snap_4b._shadow_error is None
    assert snap_4b_other._shadow_error is None


def test_dual_busy_cross_instance_no_stale_read_before_and_after_unrelated_writes(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", "dual")
    day_prev = "2026-11-09"

    def _setup(name: str, *, max_closes: int | None = None):
        mod = _load_source_main(monkeypatch, tmp_path / name)
        snap = mod.runtime.latest_market_snapshot_store
        if max_closes is not None:
            snap.max_closes = max_closes
        return TestClient(mod.app), snap, _store(tmp_path / f"{name}_intraday")

    def _official(name: str, symbol: str, *, day: str = DAY, close: float = 104.0) -> OfficialDaily:
        return OfficialDaily.from_snapshot(
            _write_run_files(
                tmp_path / name,
                [_line(_quote(symbol, day=day, close=close, high=max(110.0, close), low=95.0, open=100.0))],
                day=day,
            ),
            reader="run_files",
        )

    def _daily_rec(symbol: str, *, close: float = 104.0) -> SimpleNamespace:
        return SimpleNamespace(
            source_id="daily-fixture",
            connector_id="tw-daily",
            content_ref=f"fixture://daily/{symbol}",
            is_rejected=False,
            created_at="2026-11-10T06:30:00Z",
            metadata={
                "normalized_row": {
                    "symbol": symbol,
                    "symbol_canonical": symbol,
                    "market": "TWSE",
                    "close": close,
                    "event_time": "2026-11-10T05:30:00Z",
                }
            },
        )

    def _run_under_busy(snap: LatestMarketSnapshotStore, action: Any) -> Any:
        snap._shadow_error = None
        assert snap._backend.busy_timeout_ms == 2000
        assert int(snap._backend._connect().execute("PRAGMA busy_timeout").fetchone()[0]) == 2000
        blocker = sqlite3.connect(snap.sqlite_path, isolation_level=None)
        try:
            blocker.execute("BEGIN IMMEDIATE")
            result = action()
        finally:
            try:
                blocker.execute("ROLLBACK")
            finally:
                blocker.close()
        assert "2000 ms" in (snap._shadow_error or ""), snap._shadow_error
        return result

    # Subcase A: Quarantine under real 2000ms busy, then B writes only 2317.TWSE minute (no reload).
    client_a, snap_a, istore_a = _setup("xinst_quarantine")
    for sym in ("2330", "2317.TWSE", "6488.TWO"):
        istore_a.put_symbol_day(sym, DAY, _bars(sym, DAY, close=104.0))
    off_a_2330 = _official("xa_2330", "2330.TWSE", close=104.0)
    off_a_2330_fail = _official("xa_2330_fail", "2330.TWSE", close=150.0)
    off_a_2317 = _official("xa_2317", "2317.TWSE", close=104.0)
    off_a_6488 = _official("xa_6488", "6488.TWO", close=104.0)

    snap_a.append_normalized_records([_daily_rec("2330.TWSE")], ingest_run_id="daily-xa", dataset=DAILY_SNAPSHOT_DATASET)
    assert [r.outcome for r in reconcile_day(istore_a, off_a_6488, DAY, CFG, symbols=["6488.TWO"], clock=lambda: NOW, snapshot_store=snap_a)] == ["pass"]
    assert [r.outcome for r in reconcile_day(istore_a, off_a_2330, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_a)] == ["pass"]
    snap_b = LatestMarketSnapshotStore(snap_a.path, store_mode="dual")
    assert snap_b.get("2330.TWSE", MINUTE_SNAPSHOT_DATASET) is not None

    res_a_fail = _run_under_busy(
        snap_a,
        lambda: reconcile_day(
            istore_a, off_a_2330_fail, DAY, CFG, symbols=["2330"], clock=lambda: NOW + timedelta(minutes=5), snapshot_store=snap_a
        ),
    )
    assert [r.outcome for r in res_a_fail] == ["fail"]
    # Raw SQLite still holds stale 2330.TWSE; fresh journal has no 2330; both A and B hide it immediately.
    assert snap_a._sqlite_get(("2330.TWSE", MINUTE_SNAPSHOT_DATASET)) is not None
    fresh_a = LatestMarketSnapshotStore(snap_a.path, store_mode="journal")
    assert not any(sym.startswith("2330") for sym, ds in fresh_a.reload() if ds == MINUTE_SNAPSHOT_DATASET)
    for alias in ("2330", "2330.TW", "2330.TWSE", "2330.TWO", "2330.TPEX"):
        assert _get(client_a, alias).status_code == 404, ("before_b_http", alias)
        assert snap_b.get(alias, MINUTE_SNAPSHOT_DATASET) is None, ("before_b_get", alias)

    # Open a second stale B instance view (matching old map) to verify B writes heal cross-instance SQLite too.
    assert [
        r.outcome
        for r in reconcile_day(
            istore_a, off_a_2317, DAY, CFG, symbols=["2317.TWSE"], clock=lambda: NOW + timedelta(minutes=10), snapshot_store=snap_b
        )
    ] == ["pass"]
    assert snap_a._sqlite_get(("2330.TWSE", MINUTE_SNAPSHOT_DATASET)) is None
    assert snap_a._sqlite_get(("2317.TWSE", MINUTE_SNAPSHOT_DATASET)) is not None
    for alias in ("2330", "2330.TW", "2330.TWSE", "2330.TWO", "2330.TPEX"):
        assert _get(client_a, alias).status_code == 404, ("after_b_http", alias)
        assert snap_b.get(alias, MINUTE_SNAPSHOT_DATASET) is None, ("after_b_get", alias)
    for alias in ("2317", "2317.TW", "2317.TWSE"):
        assert _get(client_a, alias).status_code == 200, ("after_b_2317_http", alias)
        assert snap_b.get(alias, MINUTE_SNAPSHOT_DATASET) is not None, ("after_b_2317_get", alias)
    for alias in ("6488", "6488.TWO", "6488.TPEX"):
        assert _get(client_a, alias).status_code == 200, ("after_b_6488_http", alias)
        assert snap_b.get(alias, MINUTE_SNAPSHOT_DATASET) is not None, ("after_b_6488_get", alias)
    assert _get(client_a, "2330.TWSE", frequency="1d").status_code == 200
    assert snap_b.get("2330.TWSE", DAILY_SNAPSHOT_DATASET) is not None

    lines_a_2317 = _journal_line_count(snap_a)
    changes_a_2317 = snap_b._backend.total_changes()
    assert [
        r.outcome
        for r in reconcile_day(
            istore_a, off_a_2317, DAY, CFG, symbols=["2317.TWSE"], clock=lambda: NOW + timedelta(minutes=15), snapshot_store=snap_b
        )
    ] == ["pass"]
    assert _journal_line_count(snap_a) == lines_a_2317
    assert snap_b._backend.total_changes() == changes_a_2317
    snap_a.reload()
    snap_b.reload()
    assert snap_a.snapshot_current_stats()["mismatch_count"] == 0
    assert snap_b.snapshot_current_stats()["mismatch_count"] == 0
    assert snap_a._shadow_error is None
    assert snap_b._shadow_error is None

    # Subcase B: TWSE -> TPEX switch under busy, then B writes only 2317.TWSE minute (no reload).
    client_sw1, snap_sw1_a, istore_sw1 = _setup("xinst_twse_to_tpex")
    for sym in ("2330", "2330.TWO", "2317.TWSE"):
        istore_sw1.put_symbol_day(sym, DAY, _bars(sym, DAY, close=104.0))
    off_sw1_twse = _official("xsw1_twse", "2330.TWSE", close=104.0)
    off_sw1_tpex = _official("xsw1_tpex", "2330.TWO", close=104.0)
    off_sw1_2317 = _official("xsw1_2317", "2317.TWSE", close=104.0)
    assert [r.outcome for r in reconcile_day(istore_sw1, off_sw1_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_sw1_a)] == ["pass"]
    snap_sw1_b = LatestMarketSnapshotStore(snap_sw1_a.path, store_mode="dual")
    assert snap_sw1_b.get("2330.TWSE", MINUTE_SNAPSHOT_DATASET) is not None

    _run_under_busy(
        snap_sw1_a,
        lambda: reconcile_day(
            istore_sw1, off_sw1_tpex, DAY, CFG, symbols=["2330.TWO"], clock=lambda: NOW + timedelta(minutes=5), snapshot_store=snap_sw1_a
        ),
    )
    assert snap_sw1_a._sqlite_get(("2330.TWSE", MINUTE_SNAPSHOT_DATASET)) is not None
    assert snap_sw1_a._sqlite_get(("2330.TPEX", MINUTE_SNAPSHOT_DATASET)) is None
    tpex_id_sw1 = _get(client_sw1, "2330.TPEX").json()["snapshot_id"]
    for stale in ("2330.TWSE", "2330.TW"):
        assert _get(client_sw1, stale).status_code == 404, ("sw1_before_http", stale)
        assert snap_sw1_b.get(stale, MINUTE_SNAPSHOT_DATASET) is None, ("sw1_before_get", stale)
    for alias in ("2330", "2330.TPEX", "2330.TWO"):
        assert _get(client_sw1, alias).json()["snapshot_id"] == tpex_id_sw1, ("sw1_before_http", alias)
        got = snap_sw1_b.get(alias, MINUTE_SNAPSHOT_DATASET)
        assert got is not None and got.snapshot_id == tpex_id_sw1, ("sw1_before_get", alias)

    assert [
        r.outcome
        for r in reconcile_day(
            istore_sw1, off_sw1_2317, DAY, CFG, symbols=["2317.TWSE"], clock=lambda: NOW + timedelta(minutes=10), snapshot_store=snap_sw1_b
        )
    ] == ["pass"]
    assert snap_sw1_a._sqlite_get(("2330.TWSE", MINUTE_SNAPSHOT_DATASET)) is None
    assert snap_sw1_a._sqlite_get(("2330.TPEX", MINUTE_SNAPSHOT_DATASET)) is not None
    assert snap_sw1_a._sqlite_get(("2317.TWSE", MINUTE_SNAPSHOT_DATASET)) is not None
    for stale in ("2330.TWSE", "2330.TW"):
        assert _get(client_sw1, stale).status_code == 404, ("sw1_after_http", stale)
        assert snap_sw1_b.get(stale, MINUTE_SNAPSHOT_DATASET) is None, ("sw1_after_get", stale)
    for alias in ("2330", "2330.TPEX", "2330.TWO"):
        assert _get(client_sw1, alias).json()["snapshot_id"] == tpex_id_sw1, ("sw1_after_http", alias)
        got = snap_sw1_b.get(alias, MINUTE_SNAPSHOT_DATASET)
        assert got is not None and got.snapshot_id == tpex_id_sw1, ("sw1_after_get", alias)
    for alias in ("2317", "2317.TW", "2317.TWSE"):
        assert _get(client_sw1, alias).status_code == 200, ("sw1_after_2317_http", alias)
        assert snap_sw1_b.get(alias, MINUTE_SNAPSHOT_DATASET) is not None, ("sw1_after_2317_get", alias)
    snap_sw1_a.reload()
    snap_sw1_b.reload()
    assert snap_sw1_a.snapshot_current_stats()["mismatch_count"] == 0
    assert snap_sw1_b.snapshot_current_stats()["mismatch_count"] == 0

    # Subcase C: Reverse TPEX -> TWSE switch under busy, then B writes only 2317.TWSE daily (no reload).
    client_sw2, snap_sw2_a, istore_sw2 = _setup("xinst_tpex_to_twse_daily")
    for sym in ("2330", "2330.TWSE"):
        istore_sw2.put_symbol_day(sym, DAY, _bars(sym, DAY, close=104.0))
    off_sw2_tpex = _official("xsw2_tpex", "2330.TWO", close=104.0)
    off_sw2_twse = _official("xsw2_twse", "2330.TWSE", close=104.0)
    assert [r.outcome for r in reconcile_day(istore_sw2, off_sw2_tpex, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_sw2_a)] == ["pass"]
    snap_sw2_b = LatestMarketSnapshotStore(snap_sw2_a.path, store_mode="dual")
    assert snap_sw2_b.get("2330.TPEX", MINUTE_SNAPSHOT_DATASET) is not None

    _run_under_busy(
        snap_sw2_a,
        lambda: reconcile_day(
            istore_sw2, off_sw2_twse, DAY, CFG, symbols=["2330.TWSE"], clock=lambda: NOW + timedelta(minutes=5), snapshot_store=snap_sw2_a
        ),
    )
    assert snap_sw2_a._sqlite_get(("2330.TPEX", MINUTE_SNAPSHOT_DATASET)) is not None
    assert snap_sw2_a._sqlite_get(("2330.TWSE", MINUTE_SNAPSHOT_DATASET)) is None
    twse_id_sw2 = _get(client_sw2, "2330.TWSE").json()["snapshot_id"]
    for stale in ("2330.TPEX", "2330.TWO"):
        assert _get(client_sw2, stale).status_code == 404, ("sw2_before_http", stale)
        assert snap_sw2_b.get(stale, MINUTE_SNAPSHOT_DATASET) is None, ("sw2_before_get", stale)
    for alias in ("2330", "2330.TWSE", "2330.TW"):
        assert _get(client_sw2, alias).json()["snapshot_id"] == twse_id_sw2, ("sw2_before_http", alias)
        got = snap_sw2_b.get(alias, MINUTE_SNAPSHOT_DATASET)
        assert got is not None and got.snapshot_id == twse_id_sw2, ("sw2_before_get", alias)

    # B writes ONLY 2317.TWSE daily; must heal stale 2330 minute state in SQLite as well.
    snap_sw2_b.append_normalized_records([_daily_rec("2317.TWSE", close=200.0)], ingest_run_id="daily-xsw2-2317", dataset=DAILY_SNAPSHOT_DATASET)
    assert snap_sw2_a._sqlite_get(("2330.TPEX", MINUTE_SNAPSHOT_DATASET)) is None
    assert snap_sw2_a._sqlite_get(("2330.TWSE", MINUTE_SNAPSHOT_DATASET)) is not None
    assert snap_sw2_a._sqlite_get(("2317.TWSE", DAILY_SNAPSHOT_DATASET)) is not None
    for stale in ("2330.TPEX", "2330.TWO"):
        assert _get(client_sw2, stale).status_code == 404, ("sw2_after_http", stale)
        assert snap_sw2_b.get(stale, MINUTE_SNAPSHOT_DATASET) is None, ("sw2_after_get", stale)
    for alias in ("2330", "2330.TWSE", "2330.TW"):
        assert _get(client_sw2, alias).json()["snapshot_id"] == twse_id_sw2, ("sw2_after_http", alias)
        got = snap_sw2_b.get(alias, MINUTE_SNAPSHOT_DATASET)
        assert got is not None and got.snapshot_id == twse_id_sw2, ("sw2_after_get", alias)
    assert _get(client_sw2, "2317.TWSE", frequency="1d").status_code == 200
    assert _get(client_sw2, "2317").status_code == 404
    snap_sw2_a.reload()
    snap_sw2_b.reload()
    assert snap_sw2_a.snapshot_current_stats()["mismatch_count"] == 0
    assert snap_sw2_b.snapshot_current_stats()["mismatch_count"] == 0

    # Subcase D: Multi-day quarantine + double-busy unrelated write + healthy multi-instance read control.
    client_d, snap_d_a, istore_d = _setup("xinst_multiday_double_busy", max_closes=600)
    istore_d.put_symbol_day("2330.TWSE", day_prev, _bars("2330.TWSE", day_prev, close=102.0))
    istore_d.put_symbol_day("2330.TWSE", DAY, _bars("2330.TWSE", DAY, close=104.0))
    istore_d.put_symbol_day("2317.TWSE", DAY, _bars("2317.TWSE", DAY, close=104.0))
    off_d_prev = _official("xd_prev", "2330.TWSE", day=day_prev, close=102.0)
    off_d_twse = _official("xd_twse", "2330.TWSE", day=DAY, close=104.0)
    off_d_fail = _official("xd_fail", "2330.TWSE", day=DAY, close=150.0)
    off_d_2317 = _official("xd_2317", "2317.TWSE", day=DAY, close=104.0)
    assert [r.outcome for r in reconcile_day(istore_d, off_d_prev, day_prev, CFG, symbols=["2330.TWSE"], clock=lambda: NOW - timedelta(days=1), snapshot_store=snap_d_a)] == ["pass"]
    assert [r.outcome for r in reconcile_day(istore_d, off_d_twse, DAY, CFG, symbols=["2330.TWSE"], clock=lambda: NOW, snapshot_store=snap_d_a)] == ["pass"]
    snap_d_b = LatestMarketSnapshotStore(snap_d_a.path, store_mode="dual", max_closes=600)
    assert snap_d_b.get("2330.TWSE", MINUTE_SNAPSHOT_DATASET).points[-1].event_time == f"{DAY}T05:31:00Z"

    _run_under_busy(
        snap_d_a,
        lambda: reconcile_day(
            istore_d, off_d_fail, DAY, CFG, symbols=["2330.TWSE"], clock=lambda: NOW + timedelta(minutes=5), snapshot_store=snap_d_a
        ),
    )
    for alias in ("2330", "2330.TWSE", "2330.TW"):
        assert _get(client_d, alias).json()["event_time"] == f"{day_prev}T05:31:00Z", ("d_before_http", alias)
        got = snap_d_b.get(alias, MINUTE_SNAPSHOT_DATASET)
        assert got is not None and got.points[-1].event_time == f"{day_prev}T05:31:00Z", ("d_before_get", alias)

    # Double busy: B writes 2317.TWSE while SQLite is still locked.
    _run_under_busy(
        snap_d_b,
        lambda: reconcile_day(
            istore_d, off_d_2317, DAY, CFG, symbols=["2317.TWSE"], clock=lambda: NOW + timedelta(minutes=10), snapshot_store=snap_d_b
        ),
    )
    for alias in ("2330", "2330.TWSE", "2330.TW"):
        assert _get(client_d, alias).json()["event_time"] == f"{day_prev}T05:31:00Z", ("d_dbl_http", alias)
        got = snap_d_b.get(alias, MINUTE_SNAPSHOT_DATASET)
        assert got is not None and got.points[-1].event_time == f"{day_prev}T05:31:00Z", ("d_dbl_get", alias)
    for alias in ("2317", "2317.TWSE", "2317.TW"):
        assert _get(client_d, alias).status_code == 200, ("d_dbl_2317_http", alias)
        assert snap_d_b.get(alias, MINUTE_SNAPSHOT_DATASET) is not None, ("d_dbl_2317_get", alias)

    # Unlocked daily write heals SQLite.
    snap_d_b.append_normalized_records([_daily_rec("2317.TWSE", close=200.0)], ingest_run_id="daily-xd-heal", dataset=DAILY_SNAPSHOT_DATASET)
    assert snap_d_a._sqlite_get(("2330.TWSE", MINUTE_SNAPSHOT_DATASET)).points[-1].event_time == f"{day_prev}T05:31:00Z"
    assert snap_d_a._sqlite_get(("2317.TWSE", MINUTE_SNAPSHOT_DATASET)) is not None
    snap_d_a.reload()
    snap_d_b.reload()
    assert snap_d_a.snapshot_current_stats()["mismatch_count"] == 0
    assert snap_d_b.snapshot_current_stats()["mismatch_count"] == 0

    # Healthy multi-instance read control (no busy): D serves fresh TPEX straight from SQLite without journal resync.
    _client_h, snap_h_c, istore_h = _setup("xinst_healthy_control")
    for sym in ("2330", "2330.TWO"):
        istore_h.put_symbol_day(sym, DAY, _bars(sym, DAY, close=104.0))
    off_h_twse = _official("xh_twse", "2330.TWSE", close=104.0)
    off_h_tpex = _official("xh_tpex", "2330.TWO", close=104.0)
    assert [r.outcome for r in reconcile_day(istore_h, off_h_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_h_c)] == ["pass"]
    snap_h_d = LatestMarketSnapshotStore(snap_h_c.path, store_mode="dual")
    assert [r.outcome for r in reconcile_day(istore_h, off_h_tpex, DAY, CFG, symbols=["2330.TWO"], clock=lambda: NOW + timedelta(minutes=5), snapshot_store=snap_h_c)] == ["pass"]
    monkeypatch.setattr(snap_h_d, "_dual_sync_journal_for_read", lambda: pytest.fail("healthy multi-instance read must not resync journal"))
    tpex_id_h = snap_h_c.get("2330.TPEX", MINUTE_SNAPSHOT_DATASET).snapshot_id
    for alias in ("2330", "2330.TPEX", "2330.TWO"):
        got = snap_h_d.get(alias, MINUTE_SNAPSHOT_DATASET)
        assert got is not None and got.snapshot_id == tpex_id_h, ("healthy_d", alias)
    for stale in ("2330.TWSE", "2330.TW"):
        assert snap_h_d.get(stale, MINUTE_SNAPSHOT_DATASET) is None, ("healthy_d_stale", stale)
    assert snap_h_d.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TPEX"]
    assert snap_h_d.snapshot_current_stats()["mismatch_count"] == 0


def test_dual_busy_cross_instance_live_symbols_and_retention_consistency(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Dual ``live_symbols('tw_price_1m')`` matches ``get()`` and ``RetentionSweeper._plan_snapshot``."""
    from services.source_ingestion.daily_bars_store import DailyBarsStore
    from services.source_ingestion.retention import RetentionSweeper

    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", "dual")

    def _setup(name: str):
        mod = _load_source_main(monkeypatch, tmp_path / name)
        snap = mod.runtime.latest_market_snapshot_store
        return snap, _store(tmp_path / f"{name}_intraday")

    def _official(name: str, symbol: str, *, close: float = 104.0) -> OfficialDaily:
        return OfficialDaily.from_snapshot(
            _write_run_files(
                tmp_path / name,
                [_line(_quote(symbol, day=DAY, close=close, high=max(110.0, close), low=95.0, open=100.0))],
                day=DAY,
            ),
            reader="run_files",
        )

    def _sweeper(name: str, snap: LatestMarketSnapshotStore) -> RetentionSweeper:
        return RetentionSweeper(
            daily_bars_store=DailyBarsStore(tmp_path / f"{name}_bars"),
            report_path=tmp_path / f"{name}_retention.jsonl",
            snapshot_store=snap,
        )

    def _run_under_busy(snap: LatestMarketSnapshotStore, action: Any) -> Any:
        snap._shadow_error = None
        assert snap._backend.busy_timeout_ms == 2000
        conn = snap._backend._connect()
        assert int(conn.execute("PRAGMA busy_timeout").fetchone()[0]) == 2000
        blocker = sqlite3.connect(snap.sqlite_path, isolation_level=None)
        try:
            blocker.execute("BEGIN IMMEDIATE")
            result = action()
        finally:
            try:
                blocker.execute("ROLLBACK")
            finally:
                blocker.close()
        assert "2000 ms" in (snap._shadow_error or ""), snap._shadow_error
        return result

    # 1. Cross-instance busy first projection (030001.TWSE) + RetentionSweeper._plan_snapshot.
    snap_a, istore_a = _setup("live_first_proj")
    snap_b = LatestMarketSnapshotStore(snap_a.path, store_mode="dual")
    istore_a.put_symbol_day("030001.TWSE", DAY, _bars("030001.TWSE", DAY, close=104.0))
    off_warrant = _official("off_warrant_030001", "030001.TWSE", close=104.0)

    res = _run_under_busy(
        snap_a,
        lambda: reconcile_day(
            istore_a,
            off_warrant,
            DAY,
            CFG,
            symbols=["030001.TWSE"],
            clock=lambda: NOW,
            snapshot_store=snap_a,
        ),
    )
    assert [r.outcome for r in res] == ["pass"]
    # Raw SQLite has no minute keys yet; fresh journal holds 030001.TWSE.
    assert snap_a._backend.keys(MINUTE_SNAPSHOT_DATASET) == []
    fresh_1 = LatestMarketSnapshotStore(snap_a.path, store_mode="journal")
    fresh_1.reload()
    assert fresh_1.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["030001.TWSE"]

    for label, store in (("A", snap_a), ("B", snap_b)):
        assert store.get("030001", MINUTE_SNAPSHOT_DATASET) is not None, (label, "bare")
        assert store.get("030001.TWSE", MINUTE_SNAPSHOT_DATASET) is not None, (label, "twse")
        assert store.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["030001.TWSE"], label
        plan = _sweeper(f"plan_first_{label}", store)._plan_snapshot(frozenset({"030001"}))
        assert plan["records"] == 1, (label, plan)
        assert plan["expired_symbols"] == ["030001.TWSE"], (label, plan)
        assert plan["total_records"] == 1, (label, plan)

    # Lock-free live_symbols on B while another thread holds snap_b._lock.
    lock_free_out: dict[str, Any] = {}
    with snap_b._lock:
        reader = threading.Thread(
            target=lambda: lock_free_out.update(live=snap_b.live_symbols(MINUTE_SNAPSHOT_DATASET))
        )
        reader.start()
        reader.join(timeout=5)
        assert not reader.is_alive()
    assert lock_free_out["live"] == ["030001.TWSE"]

    # Unlocked delete_symbols cleans both instances and SQLite.
    assert snap_a.delete_symbols(["030001.TWSE"], reason="expired") == ["030001.TWSE"]
    for label, store in (("A", snap_a), ("B", snap_b)):
        assert store.live_symbols(MINUTE_SNAPSHOT_DATASET) == [], (label, "after_delete")
        assert store.get("030001", MINUTE_SNAPSHOT_DATASET) is None, (label, "after_delete")
        store.reload()
        assert store.snapshot_current_stats()["mismatch_count"] == 0, (label, "after_reload")

    # 2. Reverse cross-instance busy withdraw_symbols(["2330"]) + RetentionSweeper + daily invariance.
    snap_w_a, istore_w = _setup("live_busy_withdraw")
    istore_w.put_symbol_day("2330", DAY, _bars("2330", DAY, close=104.0))
    off_w_twse = _official("off_w_2330", "2330.TWSE", close=104.0)
    daily_rec = SimpleNamespace(
        source_id="daily-fixture",
        connector_id="tw-daily",
        content_ref="fixture://daily/2330.TWSE",
        is_rejected=False,
        created_at="2026-11-10T06:30:00Z",
        metadata={
            "normalized_row": {
                "symbol": "2330.TWSE",
                "symbol_canonical": "2330.TWSE",
                "market": "TWSE",
                "close": 104.0,
                "event_time": "2026-11-10T05:30:00Z",
            }
        },
    )
    snap_w_a.append_normalized_records([daily_rec], ingest_run_id="daily-w", dataset=DAILY_SNAPSHOT_DATASET)
    assert [
        r.outcome
        for r in reconcile_day(
            istore_w, off_w_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_w_a
        )
    ] == ["pass"]
    snap_w_b = LatestMarketSnapshotStore(snap_w_a.path, store_mode="dual")
    assert snap_w_a.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TWSE"]
    assert snap_w_b.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TWSE"]

    removed = _run_under_busy(
        snap_w_a,
        lambda: snap_w_a.withdraw_symbols(["2330"], dataset=MINUTE_SNAPSHOT_DATASET),
    )
    assert removed == ["2330.TWSE"]
    # Raw SQLite still holds stale 2330.TWSE; fresh journal is empty.
    assert ("2330.TWSE", MINUTE_SNAPSHOT_DATASET) in snap_w_a._backend.keys(MINUTE_SNAPSHOT_DATASET)
    fresh_2 = LatestMarketSnapshotStore(snap_w_a.path, store_mode="journal")
    fresh_2.reload()
    assert fresh_2.live_symbols(MINUTE_SNAPSHOT_DATASET) == []

    for label, store in (("A", snap_w_a), ("B", snap_w_b)):
        assert store.get("2330", MINUTE_SNAPSHOT_DATASET) is None, (label, "bare")
        assert store.get("2330.TWSE", MINUTE_SNAPSHOT_DATASET) is None, (label, "twse")
        assert store.live_symbols(MINUTE_SNAPSHOT_DATASET) == [], label
        # Daily dataset stays intact and visible in live_symbols(DAILY_SNAPSHOT_DATASET).
        assert store.live_symbols(DAILY_SNAPSHOT_DATASET) == ["2330.TWSE"], (label, "daily")
        plan = _sweeper(f"plan_withdraw_{label}", store)._plan_snapshot(frozenset({"2330"}))
        assert plan["records"] == 1, (label, plan)
        assert plan["expired_symbols"] == ["2330.TWSE"], (label, plan)
        assert plan["total_records"] == 1, (label, plan)

    # Minute-only store plan counts 0 expired after busy withdrawal.
    snap_wm_a, istore_wm = _setup("live_busy_withdraw_minonly")
    istore_wm.put_symbol_day("2330", DAY, _bars("2330", DAY, close=104.0))
    assert [
        r.outcome
        for r in reconcile_day(
            istore_wm, off_w_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_wm_a
        )
    ] == ["pass"]
    snap_wm_b = LatestMarketSnapshotStore(snap_wm_a.path, store_mode="dual")
    assert _run_under_busy(
        snap_wm_a,
        lambda: snap_wm_a.withdraw_symbols(["2330"], dataset=MINUTE_SNAPSHOT_DATASET),
    ) == ["2330.TWSE"]
    for label, store in (("A", snap_wm_a), ("B", snap_wm_b)):
        plan_min = _sweeper(f"plan_minonly_{label}", store)._plan_snapshot(frozenset({"2330"}))
        assert plan_min["records"] == 0, (label, plan_min)
        assert plan_min["expired_symbols"] == [], (label, plan_min)
        assert plan_min["total_records"] == 0, (label, plan_min)

    # Unlocked retry heals SQLite cleanly.
    assert snap_w_a.withdraw_symbols(["2330"], dataset=MINUTE_SNAPSHOT_DATASET) == []
    assert snap_w_a._backend.keys(MINUTE_SNAPSHOT_DATASET) == []
    snap_w_a.reload()
    snap_w_b.reload()
    assert snap_w_a.snapshot_current_stats()["mismatch_count"] == 0
    assert snap_w_b.snapshot_current_stats()["mismatch_count"] == 0
    assert snap_w_a.live_symbols(DAILY_SNAPSHOT_DATASET) == ["2330.TWSE"]

    # 3. Busy TWSE -> TPEX switch + corrupt-journal fallback + healthy multi-instance no-resync control.
    snap_s_a, istore_s = _setup("live_busy_switch_fallback")
    for sym in ("2330", "2330.TWO"):
        istore_s.put_symbol_day(sym, DAY, _bars(sym, DAY, close=104.0))
    off_s_twse = _official("off_s_twse", "2330.TWSE", close=104.0)
    off_s_tpex = _official("off_s_tpex", "2330.TWO", close=104.0)
    assert [
        r.outcome
        for r in reconcile_day(
            istore_s, off_s_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_s_a
        )
    ] == ["pass"]
    snap_s_b = LatestMarketSnapshotStore(snap_s_a.path, store_mode="dual")
    assert snap_s_b.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TWSE"]

    _run_under_busy(
        snap_s_a,
        lambda: reconcile_day(
            istore_s,
            off_s_tpex,
            DAY,
            CFG,
            symbols=["2330.TWO"],
            clock=lambda: NOW + timedelta(minutes=5),
            snapshot_store=snap_s_a,
        ),
    )
    for label, store in (("A", snap_s_a), ("B", snap_s_b)):
        assert store.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TPEX"], (label, "switch")
        assert store.get("2330.TPEX", MINUTE_SNAPSHOT_DATASET) is not None, (label, "switch_tpex")
        assert store.get("2330.TWSE", MINUTE_SNAPSHOT_DATASET) is None, (label, "switch_twse")

    # Healthy unlocked update: B serves updated SQLite list without resyncing the journal.
    snap_h_a, istore_h = _setup("live_healthy_no_resync")
    for sym in ("2330", "2330.TWO"):
        istore_h.put_symbol_day(sym, DAY, _bars(sym, DAY, close=104.0))
    assert [
        r.outcome
        for r in reconcile_day(
            istore_h, off_s_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_h_a
        )
    ] == ["pass"]
    snap_h_b = LatestMarketSnapshotStore(snap_h_a.path, store_mode="dual")
    assert [
        r.outcome
        for r in reconcile_day(
            istore_h,
            off_s_tpex,
            DAY,
            CFG,
            symbols=["2330.TWO"],
            clock=lambda: NOW + timedelta(minutes=5),
            snapshot_store=snap_h_a,
        )
    ] == ["pass"]
    monkeypatch.setattr(
        snap_h_b,
        "_dual_sync_journal_for_read",
        lambda: pytest.fail("healthy multi-instance live_symbols must not resync journal"),
    )
    assert snap_h_b.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TPEX"]
    assert snap_h_b.snapshot_current_stats()["mismatch_count"] == 0

    # Corrupt journal after healthy sync: dual live_symbols falls back cleanly to SQLite.
    snap_c_a, istore_c = _setup("live_corrupt_fallback")
    istore_c.put_symbol_day("2330", DAY, _bars("2330", DAY, close=104.0))
    assert [
        r.outcome
        for r in reconcile_day(
            istore_c, off_s_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_c_a
        )
    ] == ["pass"]
    snap_c_b = LatestMarketSnapshotStore(snap_c_a.path, store_mode="dual")
    with snap_c_a.path.open("a", encoding="utf-8") as handle:
        handle.write("{not-valid-json\n")
    assert snap_c_b.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TWSE"]
    assert snap_c_b._mismatch_count >= 1


def test_dual_mid_read_signature_change_never_leaks_stale_sqlite_or_false_mismatch(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """PR #9080 reopen (head bb03a44057): mid-read journal sig change never leaks stale SQLite rows,
    and healthy pre-opened dual instances never inflate ``mismatch_count`` on ``get()``."""
    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", "dual")

    def _setup(name: str):
        mod = _load_source_main(monkeypatch, tmp_path / name)
        snap = mod.runtime.latest_market_snapshot_store
        return TestClient(mod.app), snap, _store(tmp_path / f"{name}_intraday")

    def _official(name: str, symbol: str, *, close: float = 104.0) -> OfficialDaily:
        return OfficialDaily.from_snapshot(
            _write_run_files(
                tmp_path / name,
                [_line(_quote(symbol, day=DAY, close=close, high=max(110.0, close), low=95.0, open=100.0))],
                day=DAY,
            ),
            reader="run_files",
        )

    def _run_under_busy(snap: LatestMarketSnapshotStore, action: Any) -> Any:
        snap._shadow_error = None
        assert snap._backend.busy_timeout_ms == 2000
        assert int(snap._backend._connect().execute("PRAGMA busy_timeout").fetchone()[0]) == 2000
        blocker = sqlite3.connect(snap.sqlite_path, isolation_level=None)
        try:
            blocker.execute("BEGIN IMMEDIATE")
            result = action()
        finally:
            try:
                blocker.execute("ROLLBACK")
            finally:
                blocker.close()
        assert "2000 ms" in (snap._shadow_error or ""), snap._shadow_error
        return result

    # 1. Exact 4-case P1 deterministic interleaving (each freshly created, shared path dual A/B).
    cases = (
        ("bare", "2330"),
        ("twse", "2330.TWSE"),
        ("tw", "2330.TW"),
        ("live_symbols", None),
    )
    for label, alias in cases:
        client_a, snap_a, istore_a = _setup(f"mid_read_{label}")
        snap_b = LatestMarketSnapshotStore(snap_a.path, store_mode="dual")
        istore_a.put_symbol_day("2330", DAY, _bars("2330", DAY, close=104.0))
        istore_a.put_symbol_day("2317.TWSE", DAY, _bars("2317.TWSE", DAY, close=104.0))
        off_2330_ok = _official(f"mr_{label}_2330_ok", "2330.TWSE", close=104.0)
        off_2330_fail = _official(f"mr_{label}_2330_fail", "2330.TWSE", close=150.0)
        off_2317_ok = _official(f"mr_{label}_2317_ok", "2317.TWSE", close=104.0)

        assert [
            r.outcome
            for r in reconcile_day(
                istore_a, off_2330_ok, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_a
            )
        ] == ["pass"]
        res_fail = _run_under_busy(
            snap_a,
            lambda: reconcile_day(
                istore_a,
                off_2330_fail,
                DAY,
                CFG,
                symbols=["2330"],
                clock=lambda: NOW + timedelta(minutes=5),
                snapshot_store=snap_a,
            ),
        )
        assert [r.outcome for r in res_fail] == ["fail"], label
        assert snap_a._backend.keys(MINUTE_SNAPSHOT_DATASET) == [("2330.TWSE", MINUTE_SNAPSHOT_DATASET)], label

        if alias is not None:
            before_val = _get(client_a, alias).status_code
            assert before_val == 404, (label, before_val)
        else:
            before_live = snap_a.live_symbols(MINUTE_SNAPSHOT_DATASET)
            assert before_live == [], (label, before_live)

        entered = threading.Event()
        release = threading.Event()
        orig_is_current = snap_a._dual_journal_is_current
        outcome: dict[str, Any] = {}
        errors: list[BaseException] = []

        def _paused_is_current(sig: tuple[int, int, int] | None, *, _orig=orig_is_current, _e=entered, _r=release) -> bool:
            _e.set()
            assert _r.wait(timeout=10.0), "release event timed out"
            return _orig(sig)

        def _reader(*, _alias=alias, _client=client_a, _snap=snap_a, _out=outcome, _err=errors) -> None:
            try:
                if _alias is not None:
                    _out["value"] = _get(_client, _alias).status_code
                else:
                    _out["value"] = _snap.live_symbols(MINUTE_SNAPSHOT_DATASET)
            except BaseException as exc:  # pragma: no cover - surfaced below
                _err.append(exc)

        snap_a._dual_journal_is_current = _paused_is_current
        t = threading.Thread(target=_reader, name=f"mid-read-{label}")
        t.start()
        try:
            assert entered.wait(timeout=10.0), f"{label}: reader did not reach _dual_journal_is_current"
            assert [
                r.outcome
                for r in reconcile_day(
                    istore_a,
                    off_2317_ok,
                    DAY,
                    CFG,
                    symbols=["2317.TWSE"],
                    clock=lambda: NOW + timedelta(minutes=10),
                    snapshot_store=snap_b,
                )
            ] == ["pass"], label
            assert snap_b._backend.keys(MINUTE_SNAPSHOT_DATASET) == [("2317.TWSE", MINUTE_SNAPSHOT_DATASET)], label
        finally:
            release.set()
            t.join(timeout=10.0)
            snap_a._dual_journal_is_current = orig_is_current

        assert not t.is_alive(), label
        assert not errors, (label, errors)
        if alias is not None:
            assert outcome["value"] == 404, (label, "during", outcome)
            assert _get(client_a, alias).status_code == 404, (label, "after")
            assert _get(client_a, "2317.TWSE").status_code == 200, (label, "after_2317")
        else:
            assert outcome["value"] == ["2317.TWSE"], (label, "during", outcome)
            assert snap_a.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2317.TWSE"], (label, "after")

    # 2. Double-busy mid-read variant: B writes 2317.TWSE under another real 2000ms busy timeout
    #    while A is paused at _dual_journal_is_current (disk at S3, SQLite still at stale S1 2330.TWSE).
    for label, alias in (("bare", "2330"), ("live_symbols", None)):
        client_d, snap_da, istore_d = _setup(f"mid_read_dblbusy_{label}")
        snap_db = LatestMarketSnapshotStore(snap_da.path, store_mode="dual")
        istore_d.put_symbol_day("2330", DAY, _bars("2330", DAY, close=104.0))
        istore_d.put_symbol_day("2317.TWSE", DAY, _bars("2317.TWSE", DAY, close=104.0))
        off_d_2330_ok = _official(f"mrd_{label}_2330_ok", "2330.TWSE", close=104.0)
        off_d_2330_fail = _official(f"mrd_{label}_2330_fail", "2330.TWSE", close=150.0)
        off_d_2317_ok = _official(f"mrd_{label}_2317_ok", "2317.TWSE", close=104.0)

        assert [
            r.outcome
            for r in reconcile_day(
                istore_d, off_d_2330_ok, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_da
            )
        ] == ["pass"]
        assert [
            r.outcome
            for r in _run_under_busy(
                snap_da,
                lambda: reconcile_day(
                    istore_d,
                    off_d_2330_fail,
                    DAY,
                    CFG,
                    symbols=["2330"],
                    clock=lambda: NOW + timedelta(minutes=5),
                    snapshot_store=snap_da,
                ),
            )
        ] == ["fail"]

        entered = threading.Event()
        release = threading.Event()
        orig_is_current = snap_da._dual_journal_is_current
        outcome = {}
        errors = []

        def _paused_is_current_d(sig: tuple[int, int, int] | None, *, _orig=orig_is_current, _e=entered, _r=release) -> bool:
            _e.set()
            assert _r.wait(timeout=10.0), "release event timed out"
            return _orig(sig)

        def _reader_d(*, _alias=alias, _client=client_d, _snap=snap_da, _out=outcome, _err=errors) -> None:
            try:
                if _alias is not None:
                    _out["value"] = _get(_client, _alias).status_code
                else:
                    _out["value"] = _snap.live_symbols(MINUTE_SNAPSHOT_DATASET)
            except BaseException as exc:  # pragma: no cover - surfaced below
                _err.append(exc)

        snap_da._dual_journal_is_current = _paused_is_current_d
        t = threading.Thread(target=_reader_d, name=f"mid-read-dbl-{label}")
        t.start()
        try:
            assert entered.wait(timeout=10.0), f"{label}: double-busy reader did not pause"
            assert [
                r.outcome
                for r in _run_under_busy(
                    snap_db,
                    lambda: reconcile_day(
                        istore_d,
                        off_d_2317_ok,
                        DAY,
                        CFG,
                        symbols=["2317.TWSE"],
                        clock=lambda: NOW + timedelta(minutes=10),
                        snapshot_store=snap_db,
                    ),
                )
            ] == ["pass"]
            assert snap_db._backend.keys(MINUTE_SNAPSHOT_DATASET) == [("2330.TWSE", MINUTE_SNAPSHOT_DATASET)], label
        finally:
            release.set()
            t.join(timeout=10.0)
            snap_da._dual_journal_is_current = orig_is_current

        assert not t.is_alive(), label
        assert not errors, (label, errors)
        if alias is not None:
            assert outcome["value"] == 404, (label, "dbl_during", outcome)
            assert _get(client_d, alias).status_code == 404, (label, "dbl_after")
            assert _get(client_d, "2317.TWSE").status_code == 200, (label, "dbl_after_2317")
        else:
            assert outcome["value"] == ["2317.TWSE"], (label, "dbl_during", outcome)
            assert snap_da.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2317.TWSE"], (label, "dbl_after")

    # 3. Secondary finding regression: healthy A/B opened BEFORE A writes 2330.
    _client_h, snap_h_a, istore_h = _setup("healthy_preopened_mismatch")
    snap_h_b = LatestMarketSnapshotStore(snap_h_a.path, store_mode="dual")
    istore_h.put_symbol_day("2330", DAY, _bars("2330", DAY, close=104.0))
    off_h_2330 = _official("mrh_2330_ok", "2330.TWSE", close=104.0)
    assert [
        r.outcome
        for r in reconcile_day(
            istore_h, off_h_2330, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_h_a
        )
    ] == ["pass"]
    disk_sig = snap_h_a._disk_journal_signature()
    assert disk_sig is not None
    assert snap_h_b._sqlite_dual_minute_sig() == snap_h_b._format_journal_signature(disk_sig)
    assert snap_h_a._sqlite_dataset_digests(MINUTE_SNAPSHOT_DATASET) == snap_h_b._sqlite_dataset_digests(MINUTE_SNAPSHOT_DATASET)

    monkeypatch.setattr(
        snap_h_b,
        "_dual_sync_journal_for_read",
        lambda: pytest.fail("healthy pre-opened dual instance must not resync journal"),
    )
    assert snap_h_b.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TWSE"]
    assert snap_h_b.snapshot_current_stats()["mismatch_count"] == 0
    expected_id = snap_h_a.get("2330.TWSE", MINUTE_SNAPSHOT_DATASET).snapshot_id
    for alias in ("2330", "2330.TWSE", "2330.TW"):
        got = snap_h_b.get(alias, MINUTE_SNAPSHOT_DATASET)
        assert got is not None and got.snapshot_id == expected_id, ("healthy_preopened", alias)
        assert snap_h_b.snapshot_current_stats()["mismatch_count"] == 0, ("healthy_preopened_mismatch", alias)
    for wrong in ("2330.TPEX", "2330.TWO"):
        assert snap_h_b.get(wrong, MINUTE_SNAPSHOT_DATASET) is None, ("healthy_preopened_wrong", wrong)
        assert snap_h_b.snapshot_current_stats()["mismatch_count"] == 0, ("healthy_preopened_wrong_mismatch", wrong)


@pytest.mark.parametrize("mode", MODES)
def test_cross_instance_read_without_reload_market_correction_quarantine_and_readmission(
    tmp_path: Path, monkeypatch: Any, mode: str
) -> None:
    """PR #9080 reopen (head 205144cd9c): cross-instance reads without manual reload or write
    stay consistent across market correction, quarantine withdrawal, and readmission recovery
    in journal, sqlite, and dual modes while keeping daily snapshots unchanged."""
    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", mode)
    mod_a = _load_source_main(monkeypatch, tmp_path / f"cross_a_{mode}")
    client_a = TestClient(mod_a.app)
    snap_a = mod_a.runtime.latest_market_snapshot_store
    snap_pre = LatestMarketSnapshotStore(snap_a.path, store_mode=mode)
    istore = _store(tmp_path / f"cross_intraday_{mode}")

    # Seed a daily snapshot to verify daily API invariance throughout.
    daily_rec = SimpleNamespace(
        source_id="daily-fixture-cross",
        connector_id="tw-daily",
        content_ref="fixture://daily/2330.TWSE",
        is_rejected=False,
        created_at=f"{DAY}T06:30:00Z",
        metadata={
            "normalized_row": {
                "symbol": "2330.TWSE",
                "symbol_canonical": "2330.TWSE",
                "market": "TWSE",
                "close": 104.0,
                "event_time": f"{DAY}T05:30:00Z",
            }
        },
    )
    snap_a.append_normalized_records([daily_rec], ingest_run_id="daily-cross", dataset=DAILY_SNAPSHOT_DATASET)

    def _official_run_files(name: str, symbol: str, *, close: float) -> OfficialDaily:
        return OfficialDaily.from_snapshot(
            _write_run_files(
                tmp_path / f"{name}_{mode}",
                [_line(_quote(symbol, day=DAY, close=close, high=max(110.0, close), low=95.0, open=100.0))],
                day=DAY,
            ),
            reader="run_files",
        )

    def _assert_daily_intact() -> None:
        resp = _get(client_a, "2330.TWSE", "1d")
        assert resp.status_code == 200, (mode, "daily", resp.text)
        assert resp.json()["closes"][-1] == 104.0, (mode, "daily_close")

    istore.put_symbol_day("2330", DAY, _bars("2330", DAY, close=104.0))
    off_twse = _official_run_files("off_cross_twse", "2330.TWSE", close=104.0)
    off_tpex = _official_run_files("off_cross_tpex", "2330.TPEX", close=104.0)
    off_tpex_fail = _official_run_files("off_cross_tpex_fail", "2330.TPEX", close=150.0)
    aliases = ("2330", "2330.TWSE", "2330.TW", "2330.TPEX", "2330.TWO")

    # Step 1: A publishes 2330.TWSE at 09:00Z; open B sharing A.path.
    t_0900 = NOW
    res1 = reconcile_day(istore, off_twse, DAY, CFG, symbols=["2330"], clock=lambda: t_0900, snapshot_store=snap_a)
    assert [r.outcome for r in res1] == ["pass"] and res1[0].official_market == "TWSE"
    snap_b = LatestMarketSnapshotStore(snap_a.path, store_mode=mode)

    resps_1 = [_get(client_a, sym) for sym in aliases]
    assert [r.status_code for r in resps_1] == [200, 200, 200, 404, 404], (mode, "step1_statuses")
    assert resps_1[0].json()["observed_at"] == res1[0].bar_availability_ts
    assert _body_without_symbol(resps_1[0].json()) == _body_without_symbol(resps_1[1].json())
    assert _body_without_symbol(resps_1[0].json()) == _body_without_symbol(resps_1[2].json())
    assert snap_a.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TWSE"]
    # Pre-write instance (published_sig is None) also sees A's first write without reload().
    assert snap_pre.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TWSE"]
    assert snap_pre.get("2330", MINUTE_SNAPSHOT_DATASET) is not None
    assert snap_pre.get("2330.TWSE", MINUTE_SNAPSHOT_DATASET) is not None
    assert snap_pre.get("2330.TPEX", MINUTE_SNAPSHOT_DATASET) is None
    _assert_daily_intact()

    # Step 2: B corrects market to 2330.TPEX at 09:05Z (superseded_market); A is NOT reloaded or written.
    t_0905 = NOW + timedelta(minutes=5)
    rep_switch: dict[str, Any] = {}
    res2 = reconcile_day(
        istore,
        off_tpex,
        DAY,
        CFG,
        symbols=["2330"],
        clock=lambda: t_0905,
        snapshot_store=snap_b,
        projection_report=rep_switch,
    )
    assert [r.outcome for r in res2] == ["pass"] and res2[0].official_market == "TPEX"
    assert any(item.get("outcome") == "superseded_market" for item in rep_switch["withdrawn"]), rep_switch

    resps_2 = [_get(client_a, sym) for sym in aliases]
    assert [r.status_code for r in resps_2] == [200, 404, 404, 200, 200], (mode, "step2_statuses")
    assert resps_2[0].json()["observed_at"] == res2[0].bar_availability_ts
    assert _body_without_symbol(resps_2[0].json()) == _body_without_symbol(resps_2[3].json())
    assert _body_without_symbol(resps_2[0].json()) == _body_without_symbol(resps_2[4].json())
    assert snap_a.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TPEX"]
    _assert_daily_intact()

    # Separate pre-aligned readers so each entry point is tested as the FIRST read after Step 3.
    snap_live_first = LatestMarketSnapshotStore(snap_a.path, store_mode=mode)
    snap_alias_first = LatestMarketSnapshotStore(snap_a.path, store_mode=mode)

    # Step 3: B triggers TPEX close=150 quarantine fail at 09:10Z; NO reload or write on A or readers.
    t_0910 = NOW + timedelta(minutes=10)
    res3 = reconcile_day(
        istore, off_tpex_fail, DAY, CFG, symbols=["2330"], clock=lambda: t_0910, snapshot_store=snap_b
    )
    assert [r.outcome for r in res3] == ["fail"]
    assert read_reconciled_rows(istore, "2330", DAY) == []
    assert snap_b.live_symbols(MINUTE_SNAPSHOT_DATASET) == []

    assert [_get(client_a, sym).status_code for sym in aliases] == [404, 404, 404, 404, 404], (mode, "step3")
    assert snap_a.live_symbols(MINUTE_SNAPSHOT_DATASET) == []
    assert snap_live_first.live_symbols(MINUTE_SNAPSHOT_DATASET) == []
    assert snap_alias_first.get("2330.TPEX", MINUTE_SNAPSHOT_DATASET) is None
    assert snap_alias_first.get("2330.TWO", MINUTE_SNAPSHOT_DATASET) is None
    _assert_daily_intact()

    # Step 4: B recovers via readmit_after_refetch + projection at 09:15Z; A reads without reload.
    t_0915 = NOW + timedelta(minutes=15)
    refetched = _bars("2330", DAY, close=104.0, fetched=f"{DAY}T09:14:00Z")
    r_res = readmit_after_refetch(istore, off_tpex, "2330", DAY, refetched, CFG, clock=lambda: t_0915)
    assert r_res.outcome == "pass" and r_res.official_market == "TPEX"
    rep_recover = project_reconciled_minute_snapshots(snap_b, [r_res], intraday_store=istore)
    assert rep_recover["projected_symbol_days"] == 1
    expected_readmit_ref = (
        f"intraday-store://tw_price_1m/{DAY}/2330?sha256={r_res.source_refs['readmitted_rows_sha256']}"
    )

    resps_4 = [_get(client_a, sym) for sym in aliases]
    assert [r.status_code for r in resps_4] == [200, 404, 404, 200, 200], (mode, "step4_statuses")
    assert resps_4[0].json()["observed_at"] == r_res.bar_availability_ts
    assert resps_4[0].json()["closes"][-1] == 104.0
    assert expected_readmit_ref in resps_4[0].json()["lineage"]["content_refs"]
    assert _body_without_symbol(resps_4[0].json()) == _body_without_symbol(resps_4[3].json())
    assert _body_without_symbol(resps_4[0].json()) == _body_without_symbol(resps_4[4].json())
    assert snap_a.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TPEX"]
    _assert_daily_intact()

    if mode == "dual":
        for label, st in (
            ("a", snap_a),
            ("b", snap_b),
            ("pre", snap_pre),
            ("live_first", snap_live_first),
            ("alias_first", snap_alias_first),
        ):
            assert st.snapshot_current_stats()["mismatch_count"] == 0, (mode, label)


def test_journal_minute_read_preserves_lock_free_daily_and_corrupt_fail_closed(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Journal-mode _journal_minute_published stays lock-free under _lock and LOCK_EX,
    never runs on daily reads, isolates minute errors from daily/other datasets, and
    fails closed when unaligned under LOCK_EX or when the journal is corrupt/missing."""
    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", "journal")
    mod_a = _load_source_main(monkeypatch, tmp_path / "j_lf_a")
    client_a = TestClient(mod_a.app)
    snap_a = mod_a.runtime.latest_market_snapshot_store
    istore = _store(tmp_path / "j_lf_intraday")

    daily_rec = SimpleNamespace(
        source_id="daily-fixture-lf",
        connector_id="tw-daily",
        content_ref="fixture://daily/2330.TWSE",
        is_rejected=False,
        created_at=f"{DAY}T06:30:00Z",
        metadata={
            "normalized_row": {
                "symbol": "2330.TWSE",
                "symbol_canonical": "2330.TWSE",
                "market": "TWSE",
                "close": 104.0,
                "event_time": f"{DAY}T05:30:00Z",
            }
        },
    )
    snap_a.append_normalized_records([daily_rec], ingest_run_id="daily-lf", dataset=DAILY_SNAPSHOT_DATASET)
    istore.put_symbol_day("2330", DAY, _bars("2330", DAY, close=104.0))
    off_twse = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "j_lf_off_twse",
            [_line(_quote("2330.TWSE", day=DAY, close=104.0, high=110.0, low=95.0, open=100.0))],
            day=DAY,
        ),
        reader="run_files",
    )
    off_tpex = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "j_lf_off_tpex",
            [_line(_quote("2330.TPEX", day=DAY, close=104.0, high=110.0, low=95.0, open=100.0))],
            day=DAY,
        ),
        reader="run_files",
    )
    assert [
        r.outcome
        for r in reconcile_day(istore, off_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_a)
    ] == ["pass"]
    snap_b = LatestMarketSnapshotStore(snap_a.path, store_mode="journal")
    assert [
        r.outcome
        for r in reconcile_day(
            istore,
            off_tpex,
            DAY,
            CFG,
            symbols=["2330"],
            clock=lambda: NOW + timedelta(minutes=5),
            snapshot_store=snap_b,
        )
    ] == ["pass"]

    # 1. Lock-free under store._lock (no LOCK_EX held): sees B's 2330.TPEX update without blocking.
    out_lock: dict[str, Any] = {}
    err_lock: list[BaseException] = []

    def _read_under_store_lock() -> None:
        try:
            out_lock["bare"] = snap_a.get("2330", MINUTE_SNAPSHOT_DATASET)
            out_lock["twse"] = snap_a.get("2330.TWSE", MINUTE_SNAPSHOT_DATASET)
            out_lock["tpex"] = snap_a.get("2330.TPEX", MINUTE_SNAPSHOT_DATASET)
            out_lock["live"] = snap_a.live_symbols(MINUTE_SNAPSHOT_DATASET)
        except BaseException as exc:  # pragma: no cover - surfaced below
            err_lock.append(exc)

    with snap_a._lock:
        t_lock = threading.Thread(target=_read_under_store_lock, name="journal-lock-free-store-lock")
        t_lock.start()
        t_lock.join(timeout=2.0)
        assert not t_lock.is_alive(), "journal minute read blocked on store._lock"
    assert not err_lock, err_lock
    assert out_lock["bare"] is not None and out_lock["bare"].symbol == "2330.TPEX"
    assert out_lock["twse"] is None
    assert out_lock["tpex"] is not None and out_lock["tpex"].symbol == "2330.TPEX"
    assert out_lock["live"] == ["2330.TPEX"]

    # Align snap_a to B's 2330.TPEX state before holding LOCK_EX.
    assert snap_a.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TPEX"]

    # 2a. Aligned reader under LOCK_EX with no disk modification stays non-blocking and returns 2330.TPEX.
    out_aligned: dict[str, Any] = {}
    err_aligned: list[BaseException] = []

    def _read_aligned_under_flock(_tx: Any) -> None:
        def _worker() -> None:
            try:
                out_aligned["bare"] = snap_a.get("2330", MINUTE_SNAPSHOT_DATASET)
                out_aligned["tpex"] = snap_a.get("2330.TPEX", MINUTE_SNAPSHOT_DATASET)
                out_aligned["live"] = snap_a.live_symbols(MINUTE_SNAPSHOT_DATASET)
            except BaseException as exc:  # pragma: no cover - surfaced below
                err_aligned.append(exc)

        t = threading.Thread(target=_worker, name="journal-aligned-lock-ex")
        t.start()
        t.join(timeout=2.0)
        assert not t.is_alive(), "aligned journal minute read blocked on LOCK_EX"

    snap_b.run_minute_projection_transaction(_read_aligned_under_flock, may_write=False)
    assert not err_aligned, err_aligned
    assert out_aligned["bare"] is not None and out_aligned["bare"].symbol == "2330.TPEX"
    assert out_aligned["tpex"] is not None and out_aligned["tpex"].symbol == "2330.TPEX"
    assert out_aligned["live"] == ["2330.TPEX"]

    # 2b. Unaligned reader under LOCK_EX (disk signature changed) stays non-blocking and fails closed.
    out_flock: dict[str, Any] = {}
    err_flock: list[BaseException] = []
    with snap_a.path.open("r+b") as lock_handle:
        orig_size = os.fstat(lock_handle.fileno()).st_size
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
        try:
            lock_handle.seek(0, os.SEEK_END)
            lock_handle.write(b"{in-flight-partial")
            lock_handle.flush()

            def _read_under_flock() -> None:
                try:
                    out_flock["bare"] = snap_a.get("2330", MINUTE_SNAPSHOT_DATASET)
                    out_flock["tpex"] = snap_a.get("2330.TPEX", MINUTE_SNAPSHOT_DATASET)
                    out_flock["live"] = snap_a.live_symbols(MINUTE_SNAPSHOT_DATASET)
                except BaseException as exc:  # pragma: no cover - surfaced below
                    err_flock.append(exc)

            t_flock = threading.Thread(target=_read_under_flock, name="journal-lock-free-flock")
            t_flock.start()
            t_flock.join(timeout=2.0)
            assert not t_flock.is_alive(), "journal minute read blocked on LOCK_EX"
        finally:
            lock_handle.truncate(orig_size)
            lock_handle.flush()
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
    assert not err_flock, err_flock
    assert out_flock["bare"] is None
    assert out_flock["tpex"] is None
    assert out_flock["live"] == []
    # Once LOCK_EX is released and disk is clean, 2330.TPEX is readable again.
    tpex_after = snap_a.get("2330.TPEX", MINUTE_SNAPSHOT_DATASET)
    assert tpex_after is not None and tpex_after.symbol == "2330.TPEX"
    assert snap_a.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TPEX"]

    # 3. Daily read invariance: daily get() and live_symbols() never invoke _journal_minute_published.
    orig_helper = snap_a._journal_minute_published
    monkeypatch.setattr(
        snap_a,
        "_journal_minute_published",
        lambda: pytest.fail("daily reads must not invoke _journal_minute_published"),
    )
    assert snap_a.get("2330.TWSE", DAILY_SNAPSHOT_DATASET) is not None
    assert snap_a.live_symbols(DAILY_SNAPSHOT_DATASET) == ["2330.TWSE"]
    monkeypatch.setattr(snap_a, "_journal_minute_published", orig_helper)

    # 4. P2: External corrupt journal fails closed for 1m WITHOUT clearing 1d cache; explicit reload() still raises.
    daily_before = _get(client_a, "2330.TWSE", "1d")
    assert daily_before.status_code == 200 and daily_before.json()["closes"][-1] == 104.0
    with snap_a.path.open("a", encoding="utf-8") as handle:
        handle.write("{corrupt-json\n")
    assert _get(client_a, "2330.TWSE", "1d").status_code == 200
    assert _get(client_a, "2330").status_code == 404
    assert _get(client_a, "2330.TPEX").status_code == 404
    assert snap_a.live_symbols(MINUTE_SNAPSHOT_DATASET) == []
    daily_after = _get(client_a, "2330.TWSE", "1d")
    assert daily_after.status_code == 200 and daily_after.json()["closes"][-1] == 104.0
    assert snap_a.live_symbols(DAILY_SNAPSHOT_DATASET) == ["2330.TWSE"]
    with pytest.raises(MarketSnapshotStateError):
        snap_a.reload()
    assert _get(client_a, "2330.TWSE", "1d").status_code == 404
    assert snap_a.live_symbols(DAILY_SNAPSHOT_DATASET) == []

    # 5. P2: Deleted journal also isolates 1m errors from 1d cache until explicit reload().
    del_path = tmp_path / "j_del" / "latest_market_snapshots.jsonl"
    del_store = LatestMarketSnapshotStore(del_path, store_mode="journal")
    del_store.append_normalized_records([daily_rec], ingest_run_id="daily-del", dataset=DAILY_SNAPSHOT_DATASET)
    del_store.append_normalized_records(
        [_minute_record("2330.TWSE")],
        ingest_run_id="min-del",
        dataset=MINUTE_SNAPSHOT_DATASET,
    )
    assert del_store.get("2330.TWSE", DAILY_SNAPSHOT_DATASET) is not None
    assert del_store.get("2330.TWSE", MINUTE_SNAPSHOT_DATASET) is not None
    del_path.unlink()
    assert del_store.get("2330.TWSE", MINUTE_SNAPSHOT_DATASET) is None
    assert del_store.live_symbols(MINUTE_SNAPSHOT_DATASET) == []
    assert del_store.get("2330.TWSE", DAILY_SNAPSHOT_DATASET) is not None
    assert del_store.live_symbols(DAILY_SNAPSHOT_DATASET) == ["2330.TWSE"]
    assert del_store.reload() == {}
    assert del_store.get("2330.TWSE", DAILY_SNAPSHOT_DATASET) is None
    assert del_store.live_symbols(DAILY_SNAPSHOT_DATASET) == []


def test_journal_unaligned_reader_under_lock_ex_never_returns_withdrawn_or_superseded_data(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """PR #9080 reopen (head 2b55096766, P1 Finding 1): in journal mode, an unaligned reader
    whose disk signature changed must stay non-blocking and fail closed under LOCK_EX
    (even when held with may_write=False), never returning withdrawn or superseded TWSE rows."""
    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", "journal")
    mod_a = _load_source_main(monkeypatch, tmp_path / "j_lock_ex_a")
    client_a = TestClient(mod_a.app)
    snap_a = mod_a.runtime.latest_market_snapshot_store
    snap_b = LatestMarketSnapshotStore(snap_a.path, store_mode="journal")
    istore = _store(tmp_path / "j_lock_ex_intraday")

    daily_rec = SimpleNamespace(
        source_id="daily-fixture-lock-ex",
        connector_id="tw-daily",
        content_ref="fixture://daily/2330.TWSE",
        is_rejected=False,
        created_at=f"{DAY}T06:30:00Z",
        metadata={
            "normalized_row": {
                "symbol": "2330.TWSE",
                "symbol_canonical": "2330.TWSE",
                "market": "TWSE",
                "close": 104.0,
                "event_time": f"{DAY}T05:30:00Z",
            }
        },
    )
    snap_a.append_normalized_records([daily_rec], ingest_run_id="daily-lock-ex", dataset=DAILY_SNAPSHOT_DATASET)

    def _official_run_files(name: str, symbol: str, *, close: float) -> OfficialDaily:
        return OfficialDaily.from_snapshot(
            _write_run_files(
                tmp_path / name,
                [_line(_quote(symbol, day=DAY, close=close, high=max(110.0, close), low=95.0, open=100.0))],
                day=DAY,
            ),
            reader="run_files",
        )

    aliases = ("2330", "2330.TWSE", "2330.TW", "2330.TPEX")
    off_twse = _official_run_files("off_lex_twse", "2330.TWSE", close=104.0)
    off_fail = _official_run_files("off_lex_fail", "2330.TWSE", close=150.0)
    off_tpex = _official_run_files("off_lex_tpex", "2330.TPEX", close=104.0)

    def _query_under_lock_ex(label: str) -> tuple[list[int], list[str], int]:
        out: dict[str, Any] = {}
        err: list[BaseException] = []

        def _callback(_tx: Any) -> None:
            def _worker() -> None:
                try:
                    out["statuses"] = [_get(client_a, sym).status_code for sym in aliases]
                    out["live"] = snap_a.live_symbols(MINUTE_SNAPSHOT_DATASET)
                    out["daily"] = _get(client_a, "2330.TWSE", "1d").status_code
                except BaseException as exc:  # pragma: no cover - surfaced below
                    err.append(exc)

            t = threading.Thread(target=_worker, name=f"j-lex-{label}")
            t.start()
            t.join(timeout=2.0)
            assert not t.is_alive(), f"{label}: journal reader blocked during LOCK_EX"

        snap_b.run_minute_projection_transaction(_callback, may_write=False)
        assert not err, (label, err)
        return out["statuses"], out["live"], out["daily"]

    # Subcase 1: Quarantine withdrawal while A is unaligned and B holds non-writing LOCK_EX.
    istore.put_symbol_day("2330", DAY, _bars("2330", DAY, close=104.0))
    res1 = reconcile_day(istore, off_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_a)
    assert [r.outcome for r in res1] == ["pass"] and res1[0].official_market == "TWSE"
    assert [_get(client_a, sym).status_code for sym in aliases] == [200, 200, 200, 404]
    assert snap_a.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TWSE"]

    res_fail = reconcile_day(
        istore, off_fail, DAY, CFG, symbols=["2330"], clock=lambda: NOW + timedelta(minutes=5), snapshot_store=snap_b
    )
    assert [r.outcome for r in res_fail] == ["fail"]
    assert read_reconciled_rows(istore, "2330", DAY) == []

    statuses_q, live_q, daily_q = _query_under_lock_ex("quarantine")
    assert statuses_q == [404, 404, 404, 404]
    assert live_q == []
    assert daily_q == 200
    # After LOCK_EX releases, A still sees quarantine.
    assert [_get(client_a, sym).status_code for sym in aliases] == [404, 404, 404, 404]
    assert snap_a.live_symbols(MINUTE_SNAPSHOT_DATASET) == []

    # Subcase 2: TWSE -> TPEx correction while A is unaligned and B holds non-writing LOCK_EX.
    mod_s = _load_source_main(monkeypatch, tmp_path / "j_lock_ex_switch_a")
    client_s = TestClient(mod_s.app)
    snap_s_a = mod_s.runtime.latest_market_snapshot_store
    snap_s_b = LatestMarketSnapshotStore(snap_s_a.path, store_mode="journal")
    istore_s = _store(tmp_path / "j_lock_ex_switch_intraday")
    snap_s_a.append_normalized_records([daily_rec], ingest_run_id="daily-lock-ex-s", dataset=DAILY_SNAPSHOT_DATASET)

    def _query_switch_under_lock_ex(label: str) -> tuple[list[int], list[str], int]:
        out: dict[str, Any] = {}
        err: list[BaseException] = []

        def _callback(_tx: Any) -> None:
            def _worker() -> None:
                try:
                    out["statuses"] = [_get(client_s, sym).status_code for sym in aliases]
                    out["live"] = snap_s_a.live_symbols(MINUTE_SNAPSHOT_DATASET)
                    out["daily"] = _get(client_s, "2330.TWSE", "1d").status_code
                except BaseException as exc:  # pragma: no cover - surfaced below
                    err.append(exc)

            t = threading.Thread(target=_worker, name=f"j-lex-{label}")
            t.start()
            t.join(timeout=2.0)
            assert not t.is_alive(), f"{label}: journal reader blocked during LOCK_EX"

        snap_s_b.run_minute_projection_transaction(_callback, may_write=False)
        assert not err, (label, err)
        return out["statuses"], out["live"], out["daily"]

    istore_s.put_symbol_day("2330", DAY, _bars("2330", DAY, close=104.0))
    res_twse2 = reconcile_day(
        istore_s, off_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_s_a
    )
    assert [r.outcome for r in res_twse2] == ["pass"] and res_twse2[0].official_market == "TWSE"
    assert [_get(client_s, sym).status_code for sym in aliases] == [200, 200, 200, 404]
    assert snap_s_a.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TWSE"]

    res_tpex = reconcile_day(
        istore_s, off_tpex, DAY, CFG, symbols=["2330"], clock=lambda: NOW + timedelta(minutes=5), snapshot_store=snap_s_b
    )
    assert [r.outcome for r in res_tpex] == ["pass"] and res_tpex[0].official_market == "TPEX"

    statuses_sw, live_sw, daily_sw = _query_switch_under_lock_ex("switch_twse_to_tpex")
    assert statuses_sw == [404, 404, 404, 404]
    assert live_sw == []
    assert daily_sw == 200
    # After LOCK_EX releases, A converges to TPEx.
    assert [_get(client_s, sym).status_code for sym in aliases] == [200, 404, 404, 200]
    assert snap_s_a.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TPEX"]

    # Subcase 3: Aligned control under non-writing LOCK_EX keeps returning TPEx immediately.
    statuses_ok, live_ok, daily_ok = _query_switch_under_lock_ex("aligned_control")
    assert statuses_ok == [200, 404, 404, 200]
    assert live_ok == ["2330.TPEX"]
    assert daily_ok == 200


def test_dual_corrupt_journal_never_resurrects_quarantined_rows_from_stale_sqlite(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """PR #9080 reopen (head 2b55096766, P1 Finding 2): in dual mode, appending corrupt JSON
    after a busy-timeout quarantine must not resurrect withdrawn rows from known-lagging SQLite,
    while healthy-sync and healed-after-busy controls still fall back cleanly to SQLite."""
    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", "dual")

    def _setup(name: str):
        mod = _load_source_main(monkeypatch, tmp_path / name)
        snap = mod.runtime.latest_market_snapshot_store
        return TestClient(mod.app), snap, _store(tmp_path / f"{name}_intraday")

    def _official(name: str, symbol: str, *, close: float) -> OfficialDaily:
        return OfficialDaily.from_snapshot(
            _write_run_files(
                tmp_path / name,
                [_line(_quote(symbol, day=DAY, close=close, high=max(110.0, close), low=95.0, open=100.0))],
                day=DAY,
            ),
            reader="run_files",
        )

    def _daily_rec(symbol: str = "2330.TWSE", close: float = 104.0) -> SimpleNamespace:
        return SimpleNamespace(
            source_id="daily-fixture-dual-corrupt",
            connector_id="tw-daily",
            content_ref=f"fixture://daily/{symbol}",
            is_rejected=False,
            created_at=f"{DAY}T06:30:00Z",
            metadata={
                "normalized_row": {
                    "symbol": symbol,
                    "symbol_canonical": symbol,
                    "market": "TWSE",
                    "close": close,
                    "event_time": f"{DAY}T05:30:00Z",
                }
            },
        )

    def _run_under_busy(snap: LatestMarketSnapshotStore, action: Any) -> Any:
        snap._shadow_error = None
        assert snap._backend.busy_timeout_ms == 2000
        assert int(snap._backend._connect().execute("PRAGMA busy_timeout").fetchone()[0]) == 2000
        blocker = sqlite3.connect(snap.sqlite_path, isolation_level=None)
        try:
            blocker.execute("BEGIN IMMEDIATE")
            result = action()
        finally:
            try:
                blocker.execute("ROLLBACK")
            finally:
                blocker.close()
        assert "2000 ms" in (snap._shadow_error or ""), snap._shadow_error
        return result

    aliases = ("2330", "2330.TWSE", "2330.TW", "2330.TPEX")

    # Subcase 1 & 2: Busy quarantine -> A confirmed 404/[] (C unprimed) -> corrupt JSON appended.
    client_a, snap_a, istore_a = _setup("dual_corrupt_quarantine")
    snap_a.append_normalized_records([_daily_rec()], ingest_run_id="daily-dc", dataset=DAILY_SNAPSHOT_DATASET)
    istore_a.put_symbol_day("2330", DAY, _bars("2330", DAY, close=104.0))
    off_twse = _official("off_dc_twse", "2330.TWSE", close=104.0)
    off_fail = _official("off_dc_fail", "2330.TWSE", close=150.0)
    assert [
        r.outcome
        for r in reconcile_day(istore_a, off_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_a)
    ] == ["pass"]
    snap_b = LatestMarketSnapshotStore(snap_a.path, store_mode="dual")
    snap_c = LatestMarketSnapshotStore(snap_a.path, store_mode="dual")

    res_fail = _run_under_busy(
        snap_b,
        lambda: reconcile_day(
            istore_a,
            off_fail,
            DAY,
            CFG,
            symbols=["2330"],
            clock=lambda: NOW + timedelta(minutes=5),
            snapshot_store=snap_b,
        ),
    )
    assert [r.outcome for r in res_fail] == ["fail"]
    assert read_reconciled_rows(istore_a, "2330", DAY) == []
    # Raw SQLite still holds stale 2330.TWSE and watermark lags the published journal.
    assert ("2330.TWSE", MINUTE_SNAPSHOT_DATASET) in snap_a._backend.keys(MINUTE_SNAPSHOT_DATASET)
    disk_sig = snap_a._disk_journal_signature()
    assert disk_sig is not None
    assert snap_a._sqlite_dual_minute_sig() != snap_a._format_journal_signature(disk_sig)

    # A observes quarantine via API and live_symbols BEFORE corruption; C remains unread.
    assert [_get(client_a, sym).status_code for sym in aliases] == [404, 404, 404, 404]
    assert snap_a.live_symbols(MINUTE_SNAPSHOT_DATASET) == []
    assert _get(client_a, "2330.TWSE", "1d").status_code == 200

    # Append corrupt JSON line: neither A, B, nor unread C may resurrect 2330.TWSE from stale SQLite.
    with snap_a.path.open("a", encoding="utf-8") as handle:
        handle.write("{corrupt-json\n")
    assert [_get(client_a, sym).status_code for sym in aliases] == [404, 404, 404, 404]
    assert snap_a.live_symbols(MINUTE_SNAPSHOT_DATASET) == []
    assert snap_b.live_symbols(MINUTE_SNAPSHOT_DATASET) == []
    assert snap_b.get("2330.TWSE", MINUTE_SNAPSHOT_DATASET) is None
    assert snap_a._mismatch_count >= 1
    assert snap_b._mismatch_count >= 1
    assert _get(client_a, "2330.TWSE", "1d").status_code == 200
    for sym in aliases:
        assert snap_c.get(sym, MINUTE_SNAPSHOT_DATASET) is None, ("unprimed_c", sym)
    assert snap_c.live_symbols(MINUTE_SNAPSHOT_DATASET) == []
    assert snap_c._mismatch_count >= 1

    # Subcase 3: Healthy-sync fallback control (sqlite_sig == fmt(disk_sig)) still falls back to SQLite.
    client_h, snap_h, istore_h = _setup("dual_corrupt_healthy_ctrl")
    istore_h.put_symbol_day("2330", DAY, _bars("2330", DAY, close=104.0))
    assert [
        r.outcome
        for r in reconcile_day(istore_h, off_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_h)
    ] == ["pass"]
    snap_h_b = LatestMarketSnapshotStore(snap_h.path, store_mode="dual")
    with snap_h.path.open("a", encoding="utf-8") as handle:
        handle.write("{corrupt-json\n")
    assert [_get(client_h, sym).status_code for sym in aliases] == [200, 200, 200, 404]
    assert snap_h_b.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TWSE"]
    assert snap_h._mismatch_count >= 1
    assert snap_h_b._mismatch_count >= 1

    # Subcase 4: Healed-after-busy fallback control (unrelated write heals SQLite before corruption).
    client_r, snap_r, istore_r = _setup("dual_corrupt_healed_ctrl")
    istore_r.put_symbol_day("2330", DAY, _bars("2330", DAY, close=104.0))
    istore_r.put_symbol_day("2317.TWSE", DAY, _bars("2317.TWSE", DAY, close=104.0))
    off_2317 = _official("off_dc_2317", "2317.TWSE", close=104.0)
    assert [
        r.outcome
        for r in reconcile_day(istore_r, off_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_r)
    ] == ["pass"]
    snap_r_b = LatestMarketSnapshotStore(snap_r.path, store_mode="dual")
    assert [
        r.outcome
        for r in _run_under_busy(
            snap_r_b,
            lambda: reconcile_day(
                istore_r,
                off_fail,
                DAY,
                CFG,
                symbols=["2330"],
                clock=lambda: NOW + timedelta(minutes=5),
                snapshot_store=snap_r_b,
            ),
        )
    ] == ["fail"]
    assert [_get(client_r, sym).status_code for sym in aliases] == [404, 404, 404, 404]
    assert snap_r.live_symbols(MINUTE_SNAPSHOT_DATASET) == []
    # Unlocked write heals SQLite watermark (removes quarantined 2330.TWSE and writes 2317.TWSE).
    assert [
        r.outcome
        for r in reconcile_day(
            istore_r,
            off_2317,
            DAY,
            CFG,
            symbols=["2317.TWSE"],
            clock=lambda: NOW + timedelta(minutes=10),
            snapshot_store=snap_r_b,
        )
    ] == ["pass"]
    assert snap_r._backend.keys(MINUTE_SNAPSHOT_DATASET) == [("2317.TWSE", MINUTE_SNAPSHOT_DATASET)]
    with snap_r.path.open("a", encoding="utf-8") as handle:
        handle.write("{corrupt-json\n")
    assert [_get(client_r, sym).status_code for sym in aliases] == [404, 404, 404, 404]
    assert _get(client_r, "2317").status_code == 200
    assert _get(client_r, "2317.TWSE").status_code == 200
    assert snap_r.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2317.TWSE"]
    assert snap_r_b.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2317.TWSE"]


def test_dual_missing_or_unstatable_journal_never_serves_stale_published_cache(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """PR #9080 reopen (head 39cc346058, P1 Finding 1): in dual mode, a missing or unstatable
    journal must never fall back to the old published minute map, even when SQLite is empty
    after a clean cross-instance quarantine or stale after a busy timeout."""
    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", "dual")

    def _setup(name: str):
        mod = _load_source_main(monkeypatch, tmp_path / name)
        snap = mod.runtime.latest_market_snapshot_store
        return TestClient(mod.app), snap, _store(tmp_path / f"{name}_intraday")

    def _official(name: str, symbol: str, *, close: float) -> OfficialDaily:
        return OfficialDaily.from_snapshot(
            _write_run_files(
                tmp_path / name,
                [_line(_quote(symbol, day=DAY, close=close, high=max(110.0, close), low=95.0, open=100.0))],
                day=DAY,
            ),
            reader="run_files",
        )

    def _daily_rec(symbol: str = "2330.TWSE", close: float = 104.0) -> SimpleNamespace:
        return SimpleNamespace(
            source_id="daily-fixture-dual-missing",
            connector_id="tw-daily",
            content_ref=f"fixture://daily/{symbol}",
            is_rejected=False,
            created_at=f"{DAY}T06:30:00Z",
            metadata={
                "normalized_row": {
                    "symbol": symbol,
                    "symbol_canonical": symbol,
                    "market": "TWSE",
                    "close": close,
                    "event_time": f"{DAY}T05:30:00Z",
                }
            },
        )

    def _run_under_busy(snap: LatestMarketSnapshotStore, action: Any) -> Any:
        snap._shadow_error = None
        assert snap._backend.busy_timeout_ms == 2000
        assert int(snap._backend._connect().execute("PRAGMA busy_timeout").fetchone()[0]) == 2000
        blocker = sqlite3.connect(snap.sqlite_path, isolation_level=None)
        try:
            blocker.execute("BEGIN IMMEDIATE")
            result = action()
        finally:
            try:
                blocker.execute("ROLLBACK")
            finally:
                blocker.close()
        assert "2000 ms" in (snap._shadow_error or ""), snap._shadow_error
        return result

    aliases = ("2330", "2330.TWSE", "2330.TW", "2330.TPEX")
    off_twse = _official("off_dm_twse", "2330.TWSE", close=104.0)
    off_fail = _official("off_dm_fail", "2330.TWSE", close=150.0)

    # Subcase 1: Clean B quarantine (SQLite minute keys empty, A confirmed 404/[]), then unlink journal.
    client_a, snap_a, istore_a = _setup("dual_missing_unlink")
    snap_a.append_normalized_records([_daily_rec()], ingest_run_id="daily-dm", dataset=DAILY_SNAPSHOT_DATASET)
    istore_a.put_symbol_day("2330", DAY, _bars("2330", DAY, close=104.0))
    assert [
        r.outcome
        for r in reconcile_day(istore_a, off_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_a)
    ] == ["pass"]
    snap_b = LatestMarketSnapshotStore(snap_a.path, store_mode="dual")
    assert [
        r.outcome
        for r in reconcile_day(
            istore_a,
            off_fail,
            DAY,
            CFG,
            symbols=["2330"],
            clock=lambda: NOW + timedelta(minutes=5),
            snapshot_store=snap_b,
        )
    ] == ["fail"]
    assert snap_a._backend.keys(MINUTE_SNAPSHOT_DATASET) == []
    assert [_get(client_a, sym).status_code for sym in aliases] == [404, 404, 404, 404]
    assert snap_a.live_symbols(MINUTE_SNAPSHOT_DATASET) == []
    assert _get(client_a, "2330.TWSE", "1d").status_code == 200
    assert snap_a.live_symbols(DAILY_SNAPSHOT_DATASET) == ["2330.TWSE"]

    mismatches_before = snap_a._mismatch_count
    snap_a.path.unlink()
    assert [_get(client_a, sym).status_code for sym in aliases] == [404, 404, 404, 404]
    assert snap_a.live_symbols(MINUTE_SNAPSHOT_DATASET) == []
    assert snap_a._mismatch_count > mismatches_before
    assert snap_b.live_symbols(MINUTE_SNAPSHOT_DATASET) == []
    assert snap_b.get("2330.TWSE", MINUTE_SNAPSHOT_DATASET) is None
    assert _get(client_a, "2330.TWSE", "1d").status_code == 200
    assert snap_a.live_symbols(DAILY_SNAPSHOT_DATASET) == ["2330.TWSE"]

    # Subcase 2: Clean B quarantine, then os.stat failure on the journal path.
    client_s, snap_s, istore_s = _setup("dual_missing_stat_err")
    snap_s.append_normalized_records([_daily_rec()], ingest_run_id="daily-dm-s", dataset=DAILY_SNAPSHOT_DATASET)
    istore_s.put_symbol_day("2330", DAY, _bars("2330", DAY, close=104.0))
    assert [
        r.outcome
        for r in reconcile_day(istore_s, off_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_s)
    ] == ["pass"]
    snap_s_b = LatestMarketSnapshotStore(snap_s.path, store_mode="dual")
    assert [
        r.outcome
        for r in reconcile_day(
            istore_s,
            off_fail,
            DAY,
            CFG,
            symbols=["2330"],
            clock=lambda: NOW + timedelta(minutes=5),
            snapshot_store=snap_s_b,
        )
    ] == ["fail"]
    assert snap_s._backend.keys(MINUTE_SNAPSHOT_DATASET) == []
    assert [_get(client_s, sym).status_code for sym in aliases] == [404, 404, 404, 404]
    assert snap_s.live_symbols(MINUTE_SNAPSHOT_DATASET) == []

    orig_stat = os.stat
    target_path = str(snap_s.path)

    def _failing_stat(path: Any, *args: Any, **kwargs: Any) -> Any:
        if str(path) == target_path:
            raise PermissionError("simulated stat failure")
        return orig_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", _failing_stat)
    try:
        assert [_get(client_s, sym).status_code for sym in aliases] == [404, 404, 404, 404]
        assert snap_s.live_symbols(MINUTE_SNAPSHOT_DATASET) == []
        assert _get(client_s, "2330.TWSE", "1d").status_code == 200
        assert snap_s.live_symbols(DAILY_SNAPSHOT_DATASET) == ["2330.TWSE"]
    finally:
        monkeypatch.setattr(os, "stat", orig_stat)

    # Subcase 3: Busy B quarantine (SQLite still holds 2330.TWSE) + unprimed C, then unlink journal.
    client_u, snap_u, istore_u = _setup("dual_missing_busy_unlink")
    snap_u.append_normalized_records([_daily_rec()], ingest_run_id="daily-dm-u", dataset=DAILY_SNAPSHOT_DATASET)
    istore_u.put_symbol_day("2330", DAY, _bars("2330", DAY, close=104.0))
    assert [
        r.outcome
        for r in reconcile_day(istore_u, off_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_u)
    ] == ["pass"]
    snap_u_b = LatestMarketSnapshotStore(snap_u.path, store_mode="dual")
    snap_u_c = LatestMarketSnapshotStore(snap_u.path, store_mode="dual")
    assert [
        r.outcome
        for r in _run_under_busy(
            snap_u_b,
            lambda: reconcile_day(
                istore_u,
                off_fail,
                DAY,
                CFG,
                symbols=["2330"],
                clock=lambda: NOW + timedelta(minutes=5),
                snapshot_store=snap_u_b,
            ),
        )
    ] == ["fail"]
    assert ("2330.TWSE", MINUTE_SNAPSHOT_DATASET) in snap_u._backend.keys(MINUTE_SNAPSHOT_DATASET)
    snap_u.path.unlink()
    assert [_get(client_u, sym).status_code for sym in aliases] == [404, 404, 404, 404]
    assert snap_u.live_symbols(MINUTE_SNAPSHOT_DATASET) == []
    assert snap_u_b.live_symbols(MINUTE_SNAPSHOT_DATASET) == []
    assert snap_u_b.get("2330.TWSE", MINUTE_SNAPSHOT_DATASET) is None
    for sym in aliases:
        assert snap_u_c.get(sym, MINUTE_SNAPSHOT_DATASET) is None, ("unprimed_c", sym)
    assert snap_u_c.live_symbols(MINUTE_SNAPSHOT_DATASET) == []
    assert _get(client_u, "2330.TWSE", "1d").status_code == 200
    assert snap_u.live_symbols(DAILY_SNAPSHOT_DATASET) == ["2330.TWSE"]


def test_dual_compacted_or_replaced_corrupt_journal_fails_closed_for_unverified_sqlite(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """PR #9080 reopen (head 39cc346058, P1 Finding 2): shortening, auto-compacting, replacing,
    or regrowing a journal past the old SQLite watermark invalidates offset-based freshness proof,
    so appending malformed JSON fails closed for unverified minute reads while preserving daily
    and healthy/healed SQLite fallback controls."""
    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", "dual")

    def _setup(name: str):
        mod = _load_source_main(monkeypatch, tmp_path / name)
        snap = mod.runtime.latest_market_snapshot_store
        return TestClient(mod.app), snap, _store(tmp_path / f"{name}_intraday")

    def _official(name: str, symbol: str, *, close: float) -> OfficialDaily:
        return OfficialDaily.from_snapshot(
            _write_run_files(
                tmp_path / name,
                [_line(_quote(symbol, day=DAY, close=close, high=max(110.0, close), low=95.0, open=100.0))],
                day=DAY,
            ),
            reader="run_files",
        )

    def _daily_rec(symbol: str = "2330.TWSE", close: float = 104.0) -> SimpleNamespace:
        return SimpleNamespace(
            source_id="daily-fixture-dual-compact",
            connector_id="tw-daily",
            content_ref=f"fixture://daily/{symbol}",
            is_rejected=False,
            created_at=f"{DAY}T06:30:00Z",
            metadata={
                "normalized_row": {
                    "symbol": symbol,
                    "symbol_canonical": symbol,
                    "market": "TWSE",
                    "close": close,
                    "event_time": f"{DAY}T05:30:00Z",
                }
            },
        )

    def _run_under_busy(snap: LatestMarketSnapshotStore, action: Any) -> Any:
        snap._shadow_error = None
        assert snap._backend.busy_timeout_ms == 2000
        assert int(snap._backend._connect().execute("PRAGMA busy_timeout").fetchone()[0]) == 2000
        blocker = sqlite3.connect(snap.sqlite_path, isolation_level=None)
        try:
            blocker.execute("BEGIN IMMEDIATE")
            result = action()
        finally:
            try:
                blocker.execute("ROLLBACK")
            finally:
                blocker.close()
        assert "2000 ms" in (snap._shadow_error or ""), snap._shadow_error
        return result

    aliases = ("2330", "2330.TWSE", "2330.TW", "2330.TPEX")
    off_twse = _official("off_dcmp_twse", "2330.TWSE", close=104.0)
    off_fail = _official("off_dcmp_fail", "2330.TWSE", close=150.0)

    # Subcase 1: Busy quarantine -> compact(force=True) -> append malformed JSON before A reads.
    client_1, snap_1a, istore_1 = _setup("dual_compact_force")
    snap_1a.append_normalized_records([_daily_rec()], ingest_run_id="daily-dcmp-1", dataset=DAILY_SNAPSHOT_DATASET)
    istore_1.put_symbol_day("2330", DAY, _bars("2330", DAY, close=104.0))
    assert [
        r.outcome
        for r in reconcile_day(istore_1, off_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_1a)
    ] == ["pass"]
    snap_1b = LatestMarketSnapshotStore(snap_1a.path, store_mode="dual")
    assert [
        r.outcome
        for r in _run_under_busy(
            snap_1b,
            lambda: reconcile_day(
                istore_1,
                off_fail,
                DAY,
                CFG,
                symbols=["2330"],
                clock=lambda: NOW + timedelta(minutes=5),
                snapshot_store=snap_1b,
            ),
        )
    ] == ["fail"]
    assert snap_1b.compact(force=True) is True
    assert ("2330.TWSE", MINUTE_SNAPSHOT_DATASET) in snap_1a._backend.keys(MINUTE_SNAPSHOT_DATASET)
    with snap_1a.path.open("a", encoding="utf-8") as handle:
        handle.write("{corrupt-json\n")
    assert [_get(client_1, sym).status_code for sym in aliases] == [404, 404, 404, 404]
    assert snap_1a.live_symbols(MINUTE_SNAPSHOT_DATASET) == []
    assert snap_1b.get("2330.TWSE", MINUTE_SNAPSHOT_DATASET) is None
    assert snap_1b.live_symbols(MINUTE_SNAPSHOT_DATASET) == []
    assert _get(client_1, "2330.TWSE", "1d").status_code == 200
    assert snap_1a.live_symbols(DAILY_SNAPSHOT_DATASET) == ["2330.TWSE"]

    # Subcase 2: Default 8 MiB auto-compaction using valid repeated fixture lines -> malformed JSON before A reads.
    client_2, snap_2a, istore_2 = _setup("dual_compact_auto_8m")
    assert snap_2a.compact_min_bytes == MARKET_SNAPSHOT_COMPACT_MIN_BYTES == 8 * 1024 * 1024
    snap_2a.append_normalized_records([_daily_rec()], ingest_run_id="daily-dcmp-2", dataset=DAILY_SNAPSHOT_DATASET)
    daily_line = snap_2a.path.read_bytes()
    istore_2.put_symbol_day("2330", DAY, _bars("2330", DAY, close=104.0))
    assert [
        r.outcome
        for r in reconcile_day(istore_2, off_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_2a)
    ] == ["pass"]
    minute_line = snap_2a.path.read_bytes()[len(daily_line) :]
    assert minute_line.endswith(b"\n") and daily_line.endswith(b"\n")
    # Build just under 8 MiB of valid repeated minute + daily lines so withdrawal crosses 8 MiB and auto-compacts.
    buf = bytearray()
    n_min = 0
    while len(buf) + len(minute_line) + len(daily_line) <= MARKET_SNAPSHOT_COMPACT_MIN_BYTES:
        buf.extend(minute_line)
        n_min += 1
        if n_min % 2 == 0:
            buf.extend(daily_line)
    # Adjust minute/daily counts so the final valid-only journal lands within 256 B below 8 MiB.
    n_daily = n_min // 2
    target_min = MARKET_SNAPSHOT_COMPACT_MIN_BYTES - 256
    found_counts: tuple[int, int] | None = None
    for d_count in range(max(n_daily, 1), n_daily + 200):
        rem = MARKET_SNAPSHOT_COMPACT_MIN_BYTES - d_count * len(daily_line)
        if rem < len(minute_line):
            break
        m_count = rem // len(minute_line)
        total = m_count * len(minute_line) + d_count * len(daily_line)
        if target_min <= total <= MARKET_SNAPSHOT_COMPACT_MIN_BYTES:
            found_counts = (m_count, d_count)
            break
    assert found_counts is not None, (len(minute_line), len(daily_line))
    m_count, d_count = found_counts
    buf = bytearray()
    for i in range(max(m_count, d_count)):
        if i < m_count:
            buf.extend(minute_line)
        if i < d_count:
            buf.extend(daily_line)
    snap_2a.path.write_bytes(bytes(buf))
    pre_size = snap_2a.path.stat().st_size
    assert MARKET_SNAPSHOT_COMPACT_MIN_BYTES - 256 <= pre_size <= MARKET_SNAPSHOT_COMPACT_MIN_BYTES
    snap_2a.reload()
    snap_2b = LatestMarketSnapshotStore(snap_2a.path, store_mode="dual")
    assert snap_2b.compact_min_bytes == MARKET_SNAPSHOT_COMPACT_MIN_BYTES
    assert [
        r.outcome
        for r in _run_under_busy(
            snap_2b,
            lambda: reconcile_day(
                istore_2,
                off_fail,
                DAY,
                CFG,
                symbols=["2330"],
                clock=lambda: NOW + timedelta(minutes=5),
                snapshot_store=snap_2b,
            ),
        )
    ] == ["fail"]
    post_size = snap_2a.path.stat().st_size
    assert post_size < 4096, (pre_size, post_size)
    assert ("2330.TWSE", MINUTE_SNAPSHOT_DATASET) in snap_2a._backend.keys(MINUTE_SNAPSHOT_DATASET)
    with snap_2a.path.open("a", encoding="utf-8") as handle:
        handle.write("{corrupt-json\n")
    assert [_get(client_2, sym).status_code for sym in aliases] == [404, 404, 404, 404]
    assert snap_2a.live_symbols(MINUTE_SNAPSHOT_DATASET) == []
    assert snap_2b.get("2330.TWSE", MINUTE_SNAPSHOT_DATASET) is None
    assert snap_2b.live_symbols(MINUTE_SNAPSHOT_DATASET) == []
    assert _get(client_2, "2330.TWSE", "1d").status_code == 200
    assert snap_2a.live_symbols(DAILY_SNAPSHOT_DATASET) == ["2330.TWSE"]

    # Subcase 3: Replaced journal inode padded with valid daily lines past old s_size + malformed JSON.
    client_3, snap_3a, istore_3 = _setup("dual_replaced_inode")
    snap_3a.append_normalized_records([_daily_rec()], ingest_run_id="daily-dcmp-3", dataset=DAILY_SNAPSHOT_DATASET)
    daily_bytes_3 = snap_3a.path.read_bytes()
    istore_3.put_symbol_day("2330", DAY, _bars("2330", DAY, close=104.0))
    assert [
        r.outcome
        for r in reconcile_day(istore_3, off_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_3a)
    ] == ["pass"]
    old_size_3 = snap_3a.path.stat().st_size
    snap_3b = LatestMarketSnapshotStore(snap_3a.path, store_mode="dual")
    assert [
        r.outcome
        for r in _run_under_busy(
            snap_3b,
            lambda: reconcile_day(
                istore_3,
                off_fail,
                DAY,
                CFG,
                symbols=["2330"],
                clock=lambda: NOW + timedelta(minutes=5),
                snapshot_store=snap_3b,
            ),
        )
    ] == ["fail"]
    tmp_replace = snap_3a.path.with_name("replace.jsonl.tmp")
    repeats_3 = (old_size_3 // len(daily_bytes_3)) + 2
    tmp_replace.write_bytes(daily_bytes_3 * repeats_3 + b"{corrupt-json\n")
    os.replace(tmp_replace, snap_3a.path)
    assert snap_3a.path.stat().st_size > old_size_3
    assert [_get(client_3, sym).status_code for sym in aliases] == [404, 404, 404, 404]
    assert snap_3a.live_symbols(MINUTE_SNAPSHOT_DATASET) == []
    assert _get(client_3, "2330.TWSE", "1d").status_code == 200

    # Subcase 4: Compacted then regrown past old s_size on the same inode + malformed JSON.
    client_4, snap_4a, istore_4 = _setup("dual_regrown_same_inode")
    snap_4a.append_normalized_records([_daily_rec()], ingest_run_id="daily-dcmp-4", dataset=DAILY_SNAPSHOT_DATASET)
    daily_bytes_4 = snap_4a.path.read_bytes()
    istore_4.put_symbol_day("2330", DAY, _bars("2330", DAY, close=104.0))
    assert [
        r.outcome
        for r in reconcile_day(istore_4, off_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_4a)
    ] == ["pass"]
    old_size_4 = snap_4a.path.stat().st_size
    old_ino_4 = snap_4a.path.stat().st_ino
    snap_4b = LatestMarketSnapshotStore(snap_4a.path, store_mode="dual")
    assert [
        r.outcome
        for r in _run_under_busy(
            snap_4b,
            lambda: reconcile_day(
                istore_4,
                off_fail,
                DAY,
                CFG,
                symbols=["2330"],
                clock=lambda: NOW + timedelta(minutes=5),
                snapshot_store=snap_4b,
            ),
        )
    ] == ["fail"]
    assert snap_4b.compact(force=True) is True
    repeats_4 = (old_size_4 // len(daily_bytes_4)) + 2
    with snap_4a.path.open("ab") as handle:
        handle.write(daily_bytes_4 * repeats_4 + b"{corrupt-json\n")
    assert snap_4a.path.stat().st_ino == old_ino_4
    assert snap_4a.path.stat().st_size > old_size_4
    assert [_get(client_4, sym).status_code for sym in aliases] == [404, 404, 404, 404]
    assert snap_4a.live_symbols(MINUTE_SNAPSHOT_DATASET) == []
    assert _get(client_4, "2330.TWSE", "1d").status_code == 200

    # Subcase 5: Healthy compact(force=True) + corrupt JSON control & healed-after-busy + corrupt JSON control.
    client_5, snap_5a, istore_5 = _setup("dual_compact_healthy_and_healed")
    snap_5a.append_normalized_records([_daily_rec()], ingest_run_id="daily-dcmp-5", dataset=DAILY_SNAPSHOT_DATASET)
    istore_5.put_symbol_day("2330", DAY, _bars("2330", DAY, close=104.0))
    assert [
        r.outcome
        for r in reconcile_day(istore_5, off_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_5a)
    ] == ["pass"]
    snap_5a.append_normalized_records([_daily_rec(close=105.0)], ingest_run_id="daily-dcmp-5b", dataset=DAILY_SNAPSHOT_DATASET)
    assert snap_5a.compact(force=True) is True
    snap_5b = LatestMarketSnapshotStore(snap_5a.path, store_mode="dual")
    with snap_5a.path.open("a", encoding="utf-8") as handle:
        handle.write("{corrupt-json\n")
    assert [_get(client_5, sym).status_code for sym in aliases] == [200, 200, 200, 404]
    assert snap_5b.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TWSE"]
    assert _get(client_5, "2330.TWSE", "1d").status_code == 200

    client_6, snap_6a, istore_6 = _setup("dual_compact_healed_after_busy")
    snap_6a.append_normalized_records([_daily_rec()], ingest_run_id="daily-dcmp-6", dataset=DAILY_SNAPSHOT_DATASET)
    istore_6.put_symbol_day("2330", DAY, _bars("2330", DAY, close=104.0))
    istore_6.put_symbol_day("2317.TWSE", DAY, _bars("2317.TWSE", DAY, close=104.0))
    off_2317 = _official("off_dcmp_2317", "2317.TWSE", close=104.0)
    assert [
        r.outcome
        for r in reconcile_day(istore_6, off_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_6a)
    ] == ["pass"]
    snap_6b = LatestMarketSnapshotStore(snap_6a.path, store_mode="dual")
    assert [
        r.outcome
        for r in _run_under_busy(
            snap_6b,
            lambda: reconcile_day(
                istore_6,
                off_fail,
                DAY,
                CFG,
                symbols=["2330"],
                clock=lambda: NOW + timedelta(minutes=5),
                snapshot_store=snap_6b,
            ),
        )
    ] == ["fail"]
    assert [
        r.outcome
        for r in reconcile_day(
            istore_6,
            off_2317,
            DAY,
            CFG,
            symbols=["2317.TWSE"],
            clock=lambda: NOW + timedelta(minutes=10),
            snapshot_store=snap_6b,
        )
    ] == ["pass"]
    assert snap_6a._backend.keys(MINUTE_SNAPSHOT_DATASET) == [("2317.TWSE", MINUTE_SNAPSHOT_DATASET)]
    with snap_6a.path.open("a", encoding="utf-8") as handle:
        handle.write("{corrupt-json\n")
    assert [_get(client_6, sym).status_code for sym in aliases] == [404, 404, 404, 404]
    assert _get(client_6, "2317").status_code == 200
    assert _get(client_6, "2317.TWSE").status_code == 200
    assert snap_6a.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2317.TWSE"]
    assert snap_6b.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2317.TWSE"]
    assert _get(client_6, "2330.TWSE", "1d").status_code == 200


def test_dual_unaligned_reader_nonblocking_under_lock_ex_without_stale_fallback(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """PR #9080 reopen (head 39cc346058, P2 Finding 3): in dual mode, unaligned get() and
    live_symbols() must stay non-blocking under LOCK_EX (even when held with may_write=False)
    and fail closed without falling back to stale SQLite rows, while healthy aligned/synced
    controls continue serving normally."""
    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", "dual")

    def _setup(name: str):
        mod = _load_source_main(monkeypatch, tmp_path / name)
        snap = mod.runtime.latest_market_snapshot_store
        return TestClient(mod.app), snap, _store(tmp_path / f"{name}_intraday")

    def _official(name: str, symbol: str, *, close: float) -> OfficialDaily:
        return OfficialDaily.from_snapshot(
            _write_run_files(
                tmp_path / name,
                [_line(_quote(symbol, day=DAY, close=close, high=max(110.0, close), low=95.0, open=100.0))],
                day=DAY,
            ),
            reader="run_files",
        )

    def _daily_rec(symbol: str = "2330.TWSE", close: float = 104.0) -> SimpleNamespace:
        return SimpleNamespace(
            source_id="daily-fixture-dual-lex",
            connector_id="tw-daily",
            content_ref=f"fixture://daily/{symbol}",
            is_rejected=False,
            created_at=f"{DAY}T06:30:00Z",
            metadata={
                "normalized_row": {
                    "symbol": symbol,
                    "symbol_canonical": symbol,
                    "market": "TWSE",
                    "close": close,
                    "event_time": f"{DAY}T05:30:00Z",
                }
            },
        )

    def _run_under_busy(snap: LatestMarketSnapshotStore, action: Any) -> Any:
        snap._shadow_error = None
        assert snap._backend.busy_timeout_ms == 2000
        assert int(snap._backend._connect().execute("PRAGMA busy_timeout").fetchone()[0]) == 2000
        blocker = sqlite3.connect(snap.sqlite_path, isolation_level=None)
        try:
            blocker.execute("BEGIN IMMEDIATE")
            result = action()
        finally:
            try:
                blocker.execute("ROLLBACK")
            finally:
                blocker.close()
        assert "2000 ms" in (snap._shadow_error or ""), snap._shadow_error
        return result

    off_twse = _official("off_dlex_twse", "2330.TWSE", close=104.0)
    off_fail = _official("off_dlex_fail", "2330.TWSE", close=150.0)

    client_a, snap_a, istore_a = _setup("dual_unaligned_lex")
    snap_a.append_normalized_records([_daily_rec()], ingest_run_id="daily-dlex", dataset=DAILY_SNAPSHOT_DATASET)
    istore_a.put_symbol_day("2330", DAY, _bars("2330", DAY, close=104.0))
    assert [
        r.outcome
        for r in reconcile_day(istore_a, off_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_a)
    ] == ["pass"]
    snap_b = LatestMarketSnapshotStore(snap_a.path, store_mode="dual")
    snap_c = LatestMarketSnapshotStore(snap_a.path, store_mode="dual")
    assert snap_c.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TWSE"]

    assert [
        r.outcome
        for r in _run_under_busy(
            snap_b,
            lambda: reconcile_day(
                istore_a,
                off_fail,
                DAY,
                CFG,
                symbols=["2330"],
                clock=lambda: NOW + timedelta(minutes=5),
                snapshot_store=snap_b,
            ),
        )
    ] == ["fail"]
    assert ("2330.TWSE", MINUTE_SNAPSHOT_DATASET) in snap_a._backend.keys(MINUTE_SNAPSHOT_DATASET)

    out: dict[str, Any] = {}
    errors: list[BaseException] = []

    def _hold_lock_ex(_tx: Any) -> None:
        def _worker() -> None:
            try:
                out["c_bare"] = snap_c.get("2330", MINUTE_SNAPSHOT_DATASET)
                out["c_twse"] = snap_c.get("2330.TWSE", MINUTE_SNAPSHOT_DATASET)
                out["c_tw"] = snap_c.get("2330.TW", MINUTE_SNAPSHOT_DATASET)
                out["c_live"] = snap_c.live_symbols(MINUTE_SNAPSHOT_DATASET)
                out["c_daily"] = snap_c.get("2330.TWSE", DAILY_SNAPSHOT_DATASET)
                out["a_statuses"] = [
                    _get(client_a, sym).status_code for sym in ("2330", "2330.TWSE", "2330.TW")
                ]
                out["a_daily"] = _get(client_a, "2330.TWSE", "1d").status_code
            except BaseException as exc:  # pragma: no cover - surfaced below
                errors.append(exc)

        t = threading.Thread(target=_worker, name="dual-unaligned-lock-ex")
        t.start()
        t.join(timeout=1.5)
        assert not t.is_alive(), "unaligned dual minute read blocked under LOCK_EX"

    snap_b.run_minute_projection_transaction(_hold_lock_ex, may_write=False)
    assert not errors, errors
    assert out["c_bare"] is None
    assert out["c_twse"] is None
    assert out["c_tw"] is None
    assert out["c_live"] == []
    assert out["c_daily"] is not None
    assert out["a_statuses"] == [404, 404, 404]
    assert out["a_daily"] == 200

    # After LOCK_EX release, C still fails closed on the quarantined rows while daily stays intact.
    assert snap_c.get("2330", MINUTE_SNAPSHOT_DATASET) is None
    assert snap_c.get("2330.TWSE", MINUTE_SNAPSHOT_DATASET) is None
    assert snap_c.live_symbols(MINUTE_SNAPSHOT_DATASET) == []
    assert snap_c.get("2330.TWSE", DAILY_SNAPSHOT_DATASET) is not None

    # Healthy control under LOCK_EX (sqlite_sig == fmt(disk_sig)): both aligned and unaligned readers serve 2330.TWSE.
    client_h, snap_h_a, istore_h = _setup("dual_aligned_lex_ctrl")
    istore_h.put_symbol_day("2330", DAY, _bars("2330", DAY, close=104.0))
    assert [
        r.outcome
        for r in reconcile_day(istore_h, off_twse, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_h_a)
    ] == ["pass"]
    snap_h_b = LatestMarketSnapshotStore(snap_h_a.path, store_mode="dual")
    snap_h_c = LatestMarketSnapshotStore(snap_h_a.path, store_mode="dual")
    # Update via B so C is unaligned in memory while SQLite watermark already matches disk.
    assert [
        r.outcome
        for r in reconcile_day(
            istore_h,
            _official("off_dlex_tpex", "2330.TPEX", close=104.0),
            DAY,
            CFG,
            symbols=["2330"],
            clock=lambda: NOW + timedelta(minutes=5),
            snapshot_store=snap_h_b,
        )
    ] == ["pass"]
    out_h: dict[str, Any] = {}
    errors_h: list[BaseException] = []

    def _hold_healthy_lock_ex(_tx: Any) -> None:
        def _worker() -> None:
            try:
                out_h["b_tpex"] = snap_h_b.get("2330.TPEX", MINUTE_SNAPSHOT_DATASET)
                out_h["b_live"] = snap_h_b.live_symbols(MINUTE_SNAPSHOT_DATASET)
                out_h["c_tpex"] = snap_h_c.get("2330.TPEX", MINUTE_SNAPSHOT_DATASET)
                out_h["c_live"] = snap_h_c.live_symbols(MINUTE_SNAPSHOT_DATASET)
                out_h["a_tpex"] = _get(client_h, "2330.TPEX").status_code
            except BaseException as exc:  # pragma: no cover - surfaced below
                errors_h.append(exc)

        t = threading.Thread(target=_worker, name="dual-healthy-lock-ex")
        t.start()
        t.join(timeout=1.5)
        assert not t.is_alive(), "healthy dual minute read blocked under LOCK_EX"

    snap_h_b.run_minute_projection_transaction(_hold_healthy_lock_ex, may_write=False)
    assert not errors_h, errors_h
    assert out_h["b_tpex"] is not None and out_h["b_tpex"].symbol == "2330.TPEX"
    assert out_h["b_live"] == ["2330.TPEX"]
    assert out_h["c_tpex"] is not None and out_h["c_tpex"].symbol == "2330.TPEX"
    assert out_h["c_live"] == ["2330.TPEX"]
    assert out_h["a_tpex"] == 200
    assert snap_h_a.snapshot_current_stats()["mismatch_count"] == 0
    assert snap_h_b.snapshot_current_stats()["mismatch_count"] == 0
    assert snap_h_c.snapshot_current_stats()["mismatch_count"] == 0


@pytest.mark.parametrize("mode", MODES)
def test_cross_instance_in_place_compact_then_append_never_resurrects_withdrawn_exchange(
    tmp_path: Path, monkeypatch: Any, mode: str
) -> None:
    """PR #9080 reopen (head a3de2f09ea, P1 AC1/2): after in-place compaction rewrites line 1
    with a corrected exchange while keeping the same inode and trailing 4096 bytes identical,
    followed by an append (or same-size compaction alone), an existing reader must not reuse
    its stale in-memory map on sync/reload or write the withdrawn exchange back into SQLite."""
    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", mode)
    module = _load_source_main(monkeypatch, tmp_path / "svc")
    client = TestClient(module.app)
    reader = module.runtime.latest_market_snapshot_store
    reader_reload_only = LatestMarketSnapshotStore(reader.path, store_mode=mode)
    writer = LatestMarketSnapshotStore(reader.path, store_mode=mode)
    istore = _store(tmp_path / "intraday")

    def _daily_rec(symbol: str = "2330.TWSE", close: float = 104.0) -> SimpleNamespace:
        return SimpleNamespace(
            source_id="daily-fixture-compact-prefix",
            connector_id="tw-daily",
            content_ref=f"fixture://daily/{symbol}",
            is_rejected=False,
            created_at=f"{DAY}T06:30:00Z",
            metadata={
                "normalized_row": {
                    "symbol": symbol,
                    "symbol_canonical": symbol,
                    "market": "TWSE",
                    "close": close,
                    "event_time": f"{DAY}T05:30:00Z",
                }
            },
        )

    def _project(sym: str, market: str, when: Any) -> None:
        qualified = f"{sym}.{market}"
        off = OfficialDaily([_official_with_market(qualified, market=market, c=104.0)], [DAY])
        res = reconcile_day(istore, off, DAY, CFG, symbols=[sym], clock=lambda: when, snapshot_store=writer)
        assert [r.outcome for r in res] == ["pass"]

    def _sqlite_minute_symbols() -> list[tuple[str]]:
        conn = sqlite3.connect(reader.sqlite_path)
        try:
            return conn.execute(
                "SELECT symbol FROM snapshot_current WHERE dataset = ? ORDER BY symbol",
                (MINUTE_SNAPSHOT_DATASET,),
            ).fetchall()
        finally:
            conn.close()

    def _assert_2330_venue(
        target: LatestMarketSnapshotStore,
        *,
        expected_market: str,
        expected_live: list[str],
        check_api: bool,
    ) -> None:
        good_venue = f"2330.{expected_market}"
        good_alias = "2330.TW" if expected_market == "TWSE" else "2330.TWO"
        bad_market = "TPEX" if expected_market == "TWSE" else "TWSE"
        bad_venue = f"2330.{bad_market}"
        bad_alias = "2330.TWO" if expected_market == "TWSE" else "2330.TW"

        bare = target.get("2330", MINUTE_SNAPSHOT_DATASET)
        assert bare is not None and bare.symbol == good_venue
        good_q = target.get(good_venue, MINUTE_SNAPSHOT_DATASET)
        good_a = target.get(good_alias, MINUTE_SNAPSHOT_DATASET)
        assert good_q is not None and good_q.symbol == good_venue
        assert good_a is not None and good_a.symbol == good_venue
        assert target.get(bad_venue, MINUTE_SNAPSHOT_DATASET) is None
        assert target.get(bad_alias, MINUTE_SNAPSHOT_DATASET) is None
        assert target.live_symbols(MINUTE_SNAPSHOT_DATASET) == expected_live
        assert target.get("2330.TWSE", DAILY_SNAPSHOT_DATASET) is not None

        if check_api:
            resp_bare = _get(client, "2330")
            resp_good_q = _get(client, good_venue)
            resp_good_a = _get(client, good_alias)
            assert resp_bare.status_code == 200
            assert resp_good_q.status_code == 200
            assert resp_good_a.status_code == 200
            body_bare = resp_bare.json()
            body_good_q = resp_good_q.json()
            body_good_a = resp_good_a.json()
            assert body_bare["snapshot_id"] == body_good_q["snapshot_id"] == body_good_a["snapshot_id"]
            assert _body_without_symbol(body_bare) == _body_without_symbol(body_good_q)
            assert _body_without_symbol(body_bare) == _body_without_symbol(body_good_a)
            assert _get(client, bad_venue).status_code == 404
            assert _get(client, bad_alias).status_code == 404
            assert _get(client, "2330.TWSE", "1d").status_code == 200

    # Seed daily snapshot and 271 minute bars per symbol.
    writer.append_normalized_records([_daily_rec()], ingest_run_id="daily-compact-prefix", dataset=DAILY_SNAPSHOT_DATASET)
    for sym in ("2330", "2454", "2603"):
        istore.put_symbol_day(sym, DAY, _bars(sym, DAY, close=104.0))

    _project("2330", "TWSE", NOW)
    _project("2454", "TWSE", NOW)

    reader.reload()
    reader_reload_only.reload()
    _assert_2330_venue(
        reader,
        expected_market="TWSE",
        expected_live=["2330.TWSE", "2454.TWSE"],
        check_api=True,
    )

    old_bytes = b""
    old_size = 0
    old_ino = 0
    old_tail_4096 = b""
    if mode in ("journal", "dual"):
        old_bytes = reader.path.read_bytes()
        old_size = len(old_bytes)
        old_ino = reader.path.stat().st_ino
        assert old_size > 4096
        old_tail_4096 = old_bytes[old_size - 4096 : old_size]

    # Writer corrects 2330 -> TPEX, withdraws & re-projects 2454 at original NOW, compacts, then appends 2603.
    _project("2330", "TPEX", NOW + timedelta(minutes=5))
    assert (
        writer.withdraw_sessions(
            "2454",
            MINUTE_SNAPSHOT_DATASET,
            [DAY],
            observed_at=(NOW + timedelta(minutes=6)).isoformat(),
        )
        is True
    )
    _project("2454", "TWSE", NOW)
    compacted = writer.compact()
    assert compacted is (mode != "sqlite")
    _project("2603", "TWSE", NOW)

    if mode in ("journal", "dual"):
        new_bytes = reader.path.read_bytes()
        assert reader.path.stat().st_ino == old_ino
        assert len(new_bytes) > old_size
        assert new_bytes[old_size - 4096 : old_size] == old_tail_4096
        assert new_bytes[:old_size] != old_bytes
        minute_lines = [ln for ln in new_bytes.splitlines() if b'"tw_price_1m"' in ln]
        assert b"2330.TPEX" in minute_lines[0]

    expected_live = ["2330.TPEX", "2454.TWSE", "2603.TWSE"]
    fresh = LatestMarketSnapshotStore(reader.path, store_mode=mode)
    _assert_2330_venue(writer, expected_market="TPEX", expected_live=expected_live, check_api=False)
    _assert_2330_venue(fresh, expected_market="TPEX", expected_live=expected_live, check_api=False)

    # Old reader BEFORE reload.
    _assert_2330_venue(reader, expected_market="TPEX", expected_live=expected_live, check_api=True)
    if mode == "dual":
        assert reader.snapshot_current_stats()["mismatch_count"] == 0

    # Old readers AFTER reload.
    reader.reload()
    reader_reload_only.reload()
    _assert_2330_venue(reader, expected_market="TPEX", expected_live=expected_live, check_api=True)
    _assert_2330_venue(reader_reload_only, expected_market="TPEX", expected_live=expected_live, check_api=False)
    if mode in ("sqlite", "dual"):
        assert _sqlite_minute_symbols() == [("2330.TPEX",), ("2454.TWSE",), ("2603.TWSE",)]
    if mode == "dual":
        assert reader.snapshot_current_stats()["mismatch_count"] == 0
        assert reader_reload_only.snapshot_current_stats()["mismatch_count"] == 0

    # Same-size in-place compaction with NO extra append after compact().
    pre_same_size = reader.path.read_bytes() if mode in ("journal", "dual") else b""
    pre_same_ino = reader.path.stat().st_ino if mode in ("journal", "dual") else 0
    _project("2330", "TWSE", NOW + timedelta(minutes=10))
    assert (
        writer.withdraw_sessions(
            "2454",
            MINUTE_SNAPSHOT_DATASET,
            [DAY],
            observed_at=(NOW + timedelta(minutes=11)).isoformat(),
        )
        is True
    )
    _project("2454", "TWSE", NOW)
    assert (
        writer.withdraw_sessions(
            "2603",
            MINUTE_SNAPSHOT_DATASET,
            [DAY],
            observed_at=(NOW + timedelta(minutes=12)).isoformat(),
        )
        is True
    )
    _project("2603", "TWSE", NOW)
    assert writer.compact() is (mode != "sqlite")
    if mode in ("journal", "dual"):
        post_same_size = reader.path.read_bytes()
        assert reader.path.stat().st_ino == pre_same_ino
        assert len(post_same_size) == len(pre_same_size)
        assert post_same_size != pre_same_size
        assert post_same_size[-4096:] == pre_same_size[-4096:]
        minute_lines_back = [ln for ln in post_same_size.splitlines() if b'"tw_price_1m"' in ln]
        assert b"2330.TWSE" in minute_lines_back[0]
        assert b"2330.TPEX" not in post_same_size

    expected_live_back = ["2330.TWSE", "2454.TWSE", "2603.TWSE"]
    _assert_2330_venue(reader, expected_market="TWSE", expected_live=expected_live_back, check_api=True)
    reader.reload()
    _assert_2330_venue(reader, expected_market="TWSE", expected_live=expected_live_back, check_api=True)
    if mode in ("sqlite", "dual"):
        assert _sqlite_minute_symbols() == [("2330.TWSE",), ("2454.TWSE",), ("2603.TWSE",)]
    if mode == "dual":
        assert reader.snapshot_current_stats()["mismatch_count"] == 0

    # Aligned read remains non-blocking under LOCK_EX, and daily 1d stays lock-free.
    out: dict[str, Any] = {}
    errors: list[BaseException] = []

    def _hold_lock_ex(_tx: Any) -> None:
        def _worker() -> None:
            try:
                out["min"] = reader.get("2330", MINUTE_SNAPSHOT_DATASET)
                out["live"] = reader.live_symbols(MINUTE_SNAPSHOT_DATASET)
                out["daily"] = reader.get("2330.TWSE", DAILY_SNAPSHOT_DATASET)
            except BaseException as exc:  # pragma: no cover - surfaced below
                errors.append(exc)

        t = threading.Thread(target=_worker, name=f"aligned-compact-lock-ex-{mode}")
        t.start()
        t.join(timeout=1.5)
        assert not t.is_alive(), f"aligned {mode} read blocked under LOCK_EX"

    writer.run_minute_projection_transaction(_hold_lock_ex, may_write=False)
    assert not errors, errors
    assert out["min"] is not None and out["min"].symbol == "2330.TWSE"
    assert out["live"] == expected_live_back
    assert out["daily"] is not None


def _seed_legacy_base_minute_snapshot(
    svc_dir: Path,
    *,
    mode: str,
    entries: list[tuple[str, str, list[dict[str, Any]], str]],
    daily_symbol: str = "AAPL.US",
) -> tuple[Path, Path]:
    """Write base-format unverified minute snapshots (market=None, legacy SQLite digest) plus one daily row."""
    import zlib
    from services.source_ingestion.requirement_state import _window_digest

    svc_dir.mkdir(parents=True, exist_ok=True)
    journal_path = svc_dir / "latest_market_snapshots.jsonl"
    sqlite_path = Path(str(journal_path) + ".current.sqlite3")
    daily_snap = LatestMarketSnapshot(
        symbol=daily_symbol,
        points=(
            MarketSnapshotPoint(
                event_time=f"{DAY}T06:30:00Z",
                close=223.0,
                source_id="twse:official",
                connector_id="tw-twse-tpex-official-market",
                content_ref=f"ref://daily/{daily_symbol}/{DAY}",
                ingest_run_id="daily-seed",
            ),
        ),
        observed_at=f"{DAY}T08:00:00Z",
    )
    snaps: list[LatestMarketSnapshot] = [daily_snap]
    for stored_sym, day, rows, sha in entries:
        observed_at = max(
            str(r.get("bar_availability_ts") or NOW.isoformat()) for r in rows
        ).replace("+00:00", "Z")
        pts = tuple(
            sorted(
                (
                    MarketSnapshotPoint(
                        event_time=r["bar_end"],
                        close=float(r["close"]),
                        source_id="finmind:TaiwanStockKBar",
                        connector_id="tw-finmind-kbar-1m",
                        content_ref=f"intraday-store://tw_price_1m/{taipei_date(r['bar_end'])}/{stored_sym}?sha256={sha}",
                        ingest_run_id=f"intraday-reconcile-{taipei_date(r['bar_end'])}",
                    )
                    for r in rows
                ),
                key=lambda pt: pt.key,
            )
        )
        snaps.append(
            LatestMarketSnapshot(
                symbol=stored_sym,
                points=pts,
                observed_at=observed_at,
                dataset=MINUTE_SNAPSHOT_DATASET,
            )
        )
    if mode in ("journal", "dual"):
        lines = [LatestMarketSnapshotStore._envelope_line(s.to_dict()) for s in snaps]
        journal_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if mode in ("sqlite", "dual"):
        backend = SqliteSnapshotBackend(sqlite_path)
        try:
            with backend.transaction() as tx:
                for s in snaps:
                    compact = s.to_compact_dict()
                    digest = _window_digest(compact, include_observed_at=False)
                    blob = zlib.compress(_canonical_json(compact).encode("utf-8"), 6)
                    tx.put((s.symbol, s.dataset), (digest, blob, s.observed_at))
                tx._conn.execute(
                    "INSERT OR REPLACE INTO snapshot_meta(k, v) VALUES (?, ?)",
                    ("sqlite_initialized", "1"),
                )
        finally:
            backend.close()
    return journal_path, sqlite_path


def _sqlite_minute_keys(sqlite_path: Path) -> list[str]:
    conn = sqlite3.connect(sqlite_path)
    try:
        rows = conn.execute(
            "SELECT symbol FROM snapshot_current WHERE dataset=? ORDER BY symbol",
            (MINUTE_SNAPSHOT_DATASET,),
        ).fetchall()
    finally:
        conn.close()
    return [row[0] for row in rows]


@pytest.mark.parametrize("mode", MODES)
def test_upgrade_p1_legacy_unproven_minute_snapshots_fail_closed_before_and_after_rerun(
    tmp_path: Path, monkeypatch: Any, mode: str
) -> None:
    """PR #9080 reopen P1: legacy unproven shards (2317.TWSE, 6488.UNKNOWN, 2454.TAIFEX) fail closed on upgrade."""
    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", mode)
    istore = _store(tmp_path / "intraday")
    day2 = "2026-11-11"
    # Build real 271-bar shards matching the Codex repro.
    legacy_specs = [
        ("2317.TWSE", _bars("2317.TWSE", DAY, close=104.0)),
        ("6488.UNKNOWN", _bars("6488.UNKNOWN", DAY, close=104.0)),
        ("2454.TAIFEX", _bars("2454.TAIFEX", DAY, close=104.0)),
        ("2330", _bars("2330", DAY, close=104.0)),
    ]
    entries: list[tuple[str, str, list[dict[str, Any]], str]] = []
    for sym, bars in legacy_specs:
        istore.put_symbol_day(sym, DAY, bars)
        sha = istore.read_manifest(DAY)["symbols"][sym]["shard_sha256"]
        entries.append((sym, DAY, bars, sha))

    svc_dir = tmp_path / "svc"
    journal_path, sqlite_path = _seed_legacy_base_minute_snapshot(
        svc_dir, mode=mode, entries=entries
    )
    monkeypatch.setenv("SOURCE_INGEST_LATEST_MARKET_SNAPSHOT_PATH", str(journal_path))
    module = _load_source_main(monkeypatch, svc_dir)
    client = TestClient(module.app)
    snap = module.runtime.latest_market_snapshot_store
    actual_sqlite = snap.sqlite_path
    assert snap.path == journal_path
    assert actual_sqlite == sqlite_path
    daily_before = client.get("/api/source-ingest/snapshots/latest?symbol=AAPL.US").content
    assert json.loads(daily_before)["closes"] == [223.0]

    # Before rerun: every legacy unproven key MUST fail closed (store.get None & HTTP 404).
    for probe in (
        "2317",
        "2317.TWSE",
        "2317.TW",
        "6488",
        "6488.UNKNOWN",
        "2454",
        "2454.TAIFEX",
        "2330",
        "2330.TWSE",
        "2330.TW",
    ):
        assert snap.get(probe, MINUTE_SNAPSHOT_DATASET) is None, (mode, probe)
        assert _get(client, probe, "1m").status_code == 404, (mode, probe)

    # Multi-day upgrade hygiene: projecting a new verified day for 2317.TWSE must not promote legacy DAY.
    hygiene_dir = tmp_path / f"hygiene_{mode}"
    _seed_legacy_base_minute_snapshot(
        hygiene_dir, mode=mode, entries=[("2317.TWSE", DAY, legacy_specs[0][1], entries[0][3])]
    )
    h_store = LatestMarketSnapshotStore(hygiene_dir / "latest_market_snapshots.jsonl", store_mode=mode)
    assert h_store.get("2317", MINUTE_SNAPSHOT_DATASET) is None
    assert h_store.get("2317.TWSE", MINUTE_SNAPSHOT_DATASET) is None
    h_bars_day2 = _bars("2317.TWSE", day2, close=104.0)
    h_istore = _store(tmp_path / f"h_intraday_{mode}")
    h_istore.put_symbol_day("2317.TWSE", day2, h_bars_day2)
    h_off = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / f"h_off_{mode}",
            [_line(_quote("2317.TWSE", day=day2, close=104.0, available_time=f"{day2}T06:30:00Z"))],
        ),
        reader="run_files",
    )
    h_report: dict[str, Any] = {}
    h_res = reconcile_day(
        h_istore,
        h_off,
        day2,
        CFG,
        symbols=["2317.TWSE"],
        clock=lambda: NOW + timedelta(days=1),
        snapshot_store=h_store,
        projection_report=h_report,
    )
    assert [r.outcome for r in h_res] == ["pass"]
    assert h_report["projected_symbol_days"] == 1
    upgraded_2317 = h_store.get("2317", MINUTE_SNAPSHOT_DATASET)
    assert upgraded_2317 is not None and upgraded_2317.symbol == "2317.TWSE"
    assert {taipei_date(pt.event_time) for pt in upgraded_2317.points} == {day2}
    assert all(pt.market == "TW" for pt in upgraded_2317.points)

    # Rerun reconcile_day with identical inputs (bare official 2317, no-market 6488.UNKNOWN/2454.TAIFEX, control 2330.TWSE).
    off_root = _write_run_files(
        tmp_path / "off_p1",
        [
            _line(_quote("2317", close=104)),
            _line(_quote("6488.UNKNOWN", close=104)),
            _line(_quote("2454.TAIFEX", close=104)),
            _line(_quote("2330.TWSE", close=104)),
        ],
    )
    official = OfficialDaily.from_snapshot(off_root, reader="run_files")
    proj_report: dict[str, Any] = {}
    results = reconcile_day(
        istore,
        official,
        DAY,
        CFG,
        symbols=["2317.TWSE", "6488.UNKNOWN", "2454.TAIFEX", "2330"],
        clock=lambda: NOW,
        snapshot_store=snap,
        projection_report=proj_report,
    )
    assert [r.outcome for r in results] == ["pass", "pass", "pass", "pass"]
    assert proj_report["projected_symbol_days"] == 1
    withheld_by_sym = {w["symbol"]: w.get("reason") for w in proj_report["withheld"]}
    assert withheld_by_sym == {
        "2317": "unknown_official_market",
        "6488.UNKNOWN": "unknown_official_market",
        "2454.TAIFEX": "unknown_official_market",
    }
    assert snap.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2330.TWSE"]
    if mode in ("sqlite", "dual"):
        assert _sqlite_minute_keys(actual_sqlite) == ["2330.TWSE"]
    if mode == "dual":
        assert snap.snapshot_current_stats()["mismatch_count"] == 0

    for probe in ("2317", "2317.TWSE", "2317.TW", "6488", "6488.UNKNOWN", "2454", "2454.TAIFEX"):
        assert snap.get(probe, MINUTE_SNAPSHOT_DATASET) is None
        assert _get(client, probe, "1m").status_code == 404
    for alias in ("2330", "2330.TW", "2330.TWSE"):
        resp = _get(client, alias, "1m")
        assert resp.status_code == 200, (mode, alias, resp.text)
        assert resp.json()["symbol"] == alias
    assert _get(client, "2330.TPEX", "1m").status_code == 404
    assert _get(client, "2330.TWO", "1m").status_code == 404
    assert client.get("/api/source-ingest/snapshots/latest?symbol=AAPL.US").content == daily_before


@pytest.mark.parametrize("mode", MODES)
def test_upgrade_p2_raw_alias_cleanup_reconcile_withdraw_and_delete_symbols(
    tmp_path: Path, monkeypatch: Any, mode: str
) -> None:
    """PR #9080 reopen P2: separate physical-key cleanup from lookup normalization across all 3 modes."""
    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", mode)
    day_prev = "2026-11-09"

    # Case 1: reconcile_day cleans raw aliases 2603.TW / 8358.TWO when replaced by 2603.TWSE / 8358.TPEX.
    istore = _store(tmp_path / "intraday_p2")
    bars_2603 = _bars("2603.TW", DAY, close=104.0)
    bars_8358 = _bars("8358.TWO", DAY, close=104.0)
    istore.put_symbol_day("2603.TW", DAY, bars_2603)
    istore.put_symbol_day("8358.TWO", DAY, bars_8358)
    sha_2603 = istore.read_manifest(DAY)["symbols"]["2603.TW"]["shard_sha256"]
    sha_8358 = istore.read_manifest(DAY)["symbols"]["8358.TWO"]["shard_sha256"]
    bars_2603_prev = _bars("2603.TW", day_prev, close=99.0)
    bars_2603_tpex = _bars("2603.TPEX", DAY, close=120.0)
    bars_8358_twse = _bars("8358.TWSE", DAY, close=130.0)

    svc1 = tmp_path / "svc1"
    j1_path, s1_sqlite = _seed_legacy_base_minute_snapshot(
        svc1,
        mode=mode,
        entries=[
            ("2603.TW", DAY, bars_2603 + bars_2603_prev, sha_2603),
            ("8358.TWO", DAY, bars_8358, sha_8358),
            ("2603.TPEX", DAY, bars_2603_tpex, "c" * 64),
            ("8358.TWSE", DAY, bars_8358_twse, "d" * 64),
        ],
    )
    monkeypatch.setenv("SOURCE_INGEST_LATEST_MARKET_SNAPSHOT_PATH", str(j1_path))
    mod1 = _load_source_main(monkeypatch, svc1)
    client1 = TestClient(mod1.app)
    s1 = mod1.runtime.latest_market_snapshot_store
    assert s1.path == j1_path and s1.sqlite_path == s1_sqlite

    off_p2 = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "off_p2",
            [_line(_quote("2603.TWSE", close=104)), _line(_quote("8358.TPEX", close=104))],
        ),
        reader="run_files",
    )
    rep1: dict[str, Any] = {}
    res1 = reconcile_day(
        istore,
        off_p2,
        DAY,
        CFG,
        symbols=["2603.TW", "8358.TWO"],
        clock=lambda: NOW,
        snapshot_store=s1,
        projection_report=rep1,
    )
    assert [r.outcome for r in res1] == ["pass", "pass"]
    assert rep1["projected_symbol_days"] == 2
    live1 = s1.live_symbols(MINUTE_SNAPSHOT_DATASET)
    # 8358.TWO had only DAY -> removed completely; 2603.TW still retains day_prev (and DAY was dropped).
    # Same-day exchange correction withdraws legacy wrong-venue 2603.TPEX / 8358.TWSE for DAY.
    assert "8358.TWO" not in live1
    assert "2603.TWSE" in live1 and "8358.TPEX" in live1
    assert "2603.TPEX" not in live1 and "8358.TWSE" not in live1
    raw_2603_tw = s1.reload().get(("2603.TW", MINUTE_SNAPSHOT_DATASET))
    assert raw_2603_tw is not None
    assert {taipei_date(pt.event_time) for pt in raw_2603_tw.points} == {day_prev}
    assert s1.get("2603.TW", MINUTE_SNAPSHOT_DATASET).symbol == "2603.TWSE"
    for alias in ("2603", "2603.TW", "2603.TWSE"):
        r = _get(client1, alias, "1m")
        assert r.status_code == 200 and r.json()["symbol"] == alias
    for bad in ("2603.TPEX", "2603.TWO"):
        assert _get(client1, bad, "1m").status_code == 404
    for alias in ("8358", "8358.TWO", "8358.TPEX"):
        r = _get(client1, alias, "1m")
        assert r.status_code == 200 and r.json()["symbol"] == alias
    for bad in ("8358.TWSE", "8358.TW"):
        assert _get(client1, bad, "1m").status_code == 404
    if mode in ("sqlite", "dual"):
        assert "8358.TWO" not in _sqlite_minute_keys(s1.sqlite_path)
    if mode == "dual":
        assert s1.snapshot_current_stats()["mismatch_count"] == 0

    # Also test Case 1b: single-session raw aliases removed completely on reconcile.
    svc1b = tmp_path / "svc1b"
    j1b_path, s1b_sqlite = _seed_legacy_base_minute_snapshot(
        svc1b,
        mode=mode,
        entries=[
            ("2603.TW", DAY, bars_2603, sha_2603),
            ("8358.TWO", DAY, bars_8358, sha_8358),
        ],
    )
    s1b = LatestMarketSnapshotStore(j1b_path, store_mode=mode)
    reconcile_day(
        istore,
        off_p2,
        DAY,
        CFG,
        symbols=["2603.TW", "8358.TWO"],
        clock=lambda: NOW,
        snapshot_store=s1b,
    )
    assert s1b.compact() is (mode != "sqlite")
    s1b_reloaded = LatestMarketSnapshotStore(j1b_path, store_mode=mode)
    assert s1b_reloaded.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2603.TWSE", "8358.TPEX"]
    if mode in ("sqlite", "dual"):
        assert _sqlite_minute_keys(s1b_sqlite) == ["2603.TWSE", "8358.TPEX"]

    # Case 2: direct withdraw_sessions("2603.TW") and withdraw_symbols(["8358.TWO"]) clean both raw & canonical.
    svc2 = tmp_path / "svc2"
    j2_path, s2_sqlite = _seed_legacy_base_minute_snapshot(
        svc2,
        mode=mode,
        entries=[
            ("2603.TW", DAY, bars_2603 + bars_2603_prev, sha_2603),
            ("2603.TWSE", DAY, bars_2603 + bars_2603_prev, sha_2603),
            ("2603.TPEX", DAY, bars_2603_tpex, "c" * 64),
            ("8358.TWO", DAY, bars_8358, sha_8358),
            ("8358.TPEX", DAY, bars_8358, sha_8358),
            ("8358.TWSE", DAY, bars_8358_twse, "d" * 64),
        ],
    )
    s2 = LatestMarketSnapshotStore(j2_path, store_mode=mode)
    assert s2.withdraw_sessions("2603.TW", MINUTE_SNAPSHOT_DATASET, [DAY]) is True
    after_ws = s2.reload()
    for kept_key in ("2603.TW", "2603.TWSE"):
        kept_snap = after_ws[(kept_key, MINUTE_SNAPSHOT_DATASET)]
        assert {taipei_date(pt.event_time) for pt in kept_snap.points} == {day_prev}
    assert ("2603.TPEX", MINUTE_SNAPSHOT_DATASET) in after_ws
    assert s2.withdraw_sessions("2603.TW", MINUTE_SNAPSHOT_DATASET, [day_prev]) is True
    after_ws2 = s2.reload()
    assert ("2603.TW", MINUTE_SNAPSHOT_DATASET) not in after_ws2
    assert ("2603.TWSE", MINUTE_SNAPSHOT_DATASET) not in after_ws2
    assert ("2603.TPEX", MINUTE_SNAPSHOT_DATASET) in after_ws2

    removed_8358 = s2.withdraw_symbols(["8358.TWO"], dataset=MINUTE_SNAPSHOT_DATASET)
    assert sorted(removed_8358) == ["8358.TPEX", "8358.TWO"]
    assert s2.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2603.TPEX", "8358.TWSE"]
    if mode in ("sqlite", "dual"):
        assert _sqlite_minute_keys(s2_sqlite) == ["2603.TPEX", "8358.TWSE"]
    if mode == "dual":
        assert s2.snapshot_current_stats()["mismatch_count"] == 0

    # Case 3: retention delete_symbols(["2603.TW", "8358.TWO"], reason="expired") removes both raw keys.
    svc3 = tmp_path / "svc3"
    j3_path, s3_sqlite = _seed_legacy_base_minute_snapshot(
        svc3,
        mode=mode,
        entries=[
            ("2603.TW", DAY, bars_2603, sha_2603),
            ("8358.TWO", DAY, bars_8358, sha_8358),
            ("2603.TPEX", DAY, bars_2603_tpex, "c" * 64),
            ("8358.TWSE", DAY, bars_8358_twse, "d" * 64),
        ],
    )
    s3 = LatestMarketSnapshotStore(j3_path, store_mode=mode)
    deleted = s3.delete_symbols(["2603.TW", "8358.TWO"], reason="expired")
    assert deleted == ["2603.TW", "8358.TWO"]
    assert s3.compact() is (mode != "sqlite")
    s3_reloaded = LatestMarketSnapshotStore(j3_path, store_mode=mode)
    assert s3_reloaded.live_symbols(MINUTE_SNAPSHOT_DATASET) == ["2603.TPEX", "8358.TWSE"]
    if mode in ("sqlite", "dual"):
        assert _sqlite_minute_keys(s3_sqlite) == ["2603.TPEX", "8358.TWSE"]
    if mode == "dual":
        assert s3.snapshot_current_stats()["mismatch_count"] == 0


def test_dual_to_sqlite_first_adoption_reconciles_lagging_shadow_and_preserves_invariants(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """PR #9080 reopen P1 (AC1/2/3): first dual -> sqlite startup reconciles lagging shadows and preserves invariants."""
    day0 = "2026-11-09"
    bars_2330 = _bars("2330", DAY, close=104.0)
    assert len(bars_2330) == 271

    def _official(name: str, symbol: str, *, day: str = DAY, close: float = 104.0) -> OfficialDaily:
        return OfficialDaily.from_snapshot(
            _write_run_files(
                tmp_path / name,
                [_line(_quote(symbol, day=day, close=close, high=max(110.0, close), low=95.0, open=100.0))],
                day=day,
            ),
            reader="run_files",
        )

    def _read_meta(sqlite_path: Path) -> dict[str, str]:
        conn = sqlite3.connect(sqlite_path)
        try:
            return {
                str(k): str(v)
                for k, v in conn.execute("SELECT k, v FROM snapshot_meta").fetchall()
            }
        finally:
            conn.close()

    def _seed_daily(snap: LatestMarketSnapshotStore, symbol: str = "2330.TWSE", *, close: float = 104.0) -> None:
        rec = _daily_record(symbol, day=DAY, close=close)
        snap.append_normalized_records([rec], ingest_run_id=f"daily-{symbol}", dataset=DAILY_SNAPSHOT_DATASET)

    def _run_under_busy(snap: LatestMarketSnapshotStore, action: Any) -> Any:
        snap._shadow_error = None
        assert snap._backend.busy_timeout_ms == 2000
        assert int(snap._backend._connect().execute("PRAGMA busy_timeout").fetchone()[0]) == 2000
        blocker = sqlite3.connect(snap.sqlite_path, isolation_level=None)
        try:
            blocker.execute("BEGIN IMMEDIATE")
            return action()
        finally:
            try:
                blocker.execute("ROLLBACK")
            finally:
                blocker.close()

    def _statuses(client: TestClient, aliases: tuple[str, ...]) -> list[int]:
        return [_get(client, alias, "1m").status_code for alias in aliases]

    def _open_dual(svc_dir: Path) -> tuple[Any, TestClient, LatestMarketSnapshotStore]:
        monkeypatch.setenv("MARKET_SNAPSHOT_STORE", "dual")
        monkeypatch.delenv("SOURCE_INGEST_LATEST_MARKET_SNAPSHOT_PATH", raising=False)
        mod = _load_source_main(monkeypatch, svc_dir)
        return mod, TestClient(mod.app), mod.runtime.latest_market_snapshot_store

    def _open_sqlite(svc_dir: Path) -> tuple[Any, TestClient, LatestMarketSnapshotStore]:
        monkeypatch.setenv("MARKET_SNAPSHOT_STORE", "sqlite")
        monkeypatch.delenv("SOURCE_INGEST_LATEST_MARKET_SNAPSHOT_PATH", raising=False)
        mod = _load_source_main(monkeypatch, svc_dir)
        return mod, TestClient(mod.app), mod.runtime.latest_market_snapshot_store

    def _close_store(snap: LatestMarketSnapshotStore) -> None:
        for thread in threading.enumerate():
            if thread.name == "snapshot-compat-export" and thread.is_alive():
                thread.join(timeout=5.0)
        if snap._backend is not None:
            with snap._export_lock:
                snap._backend.close()

    all_aliases = ("2330", "2330.TWSE", "2330.TW", "2330.TPEX", "2330.TWO")
    off_twse_ok = _official("off_twse_ok", "2330.TWSE", close=104.0)
    off_twse_fail = _official("off_twse_fail", "2330.TWSE", close=150.0)
    off_tpex_ok = _official("off_tpex_ok", "2330.TPEX", close=104.0)

    # (A) Lagging dual shadow after quarantine fail/withdrawal -> first sqlite startup (no dual repair).
    svc_a = tmp_path / "svc_a_quarantine"
    _, client_a_dual, snap_a_dual = _open_dual(svc_a)
    _seed_daily(snap_a_dual)
    istore_a = _store(tmp_path / "intraday_a")
    istore_a.put_symbol_day("2330", DAY, bars_2330)
    res_a0 = reconcile_day(istore_a, off_twse_ok, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_a_dual)
    assert [r.outcome for r in res_a0] == ["pass"] and res_a0[0].official_market == "TWSE"
    assert _statuses(client_a_dual, all_aliases) == [200, 200, 200, 404, 404]

    res_a1 = _run_under_busy(
        snap_a_dual,
        lambda: reconcile_day(
            istore_a, off_twse_fail, DAY, CFG, symbols=["2330"], clock=lambda: NOW + timedelta(minutes=1), snapshot_store=snap_a_dual
        ),
    )
    assert [r.outcome for r in res_a1] == ["fail"]
    assert "2000 ms" in (snap_a_dual._shadow_error or ""), snap_a_dual._shadow_error
    assert snap_a_dual._latest_by_symbol.get(("2330.TWSE", MINUTE_SNAPSHOT_DATASET)) is None
    assert _statuses(client_a_dual, ("2330", "2330.TWSE", "2330.TW")) == [404, 404, 404]
    assert _sqlite_minute_keys(snap_a_dual.sqlite_path) == ["2330.TWSE"]
    meta_a_pre = _read_meta(snap_a_dual.sqlite_path)
    assert "dual_minute_journal_sig" in meta_a_pre and "sqlite_initialized" not in meta_a_pre
    jpath_a = snap_a_dual.path
    spath_a = snap_a_dual.sqlite_path
    _close_store(snap_a_dual)

    _, client_a_sql, snap_a_sql = _open_sqlite(svc_a)
    assert snap_a_sql.path == jpath_a and snap_a_sql.sqlite_path == spath_a
    assert _statuses(client_a_sql, all_aliases) == [404, 404, 404, 404, 404]
    assert snap_a_sql.live_symbols(MINUTE_SNAPSHOT_DATASET) == []
    assert _sqlite_minute_keys(spath_a) == []
    assert _get(client_a_sql, "2330.TWSE", "1d").status_code == 200
    meta_a_post = _read_meta(spath_a)
    assert meta_a_post.get("sqlite_initialized") == "1"
    assert "dual_minute_journal_sig" not in meta_a_post
    assert [k for k, _ds in snap_a_sql.reload() if _ds == MINUTE_SNAPSHOT_DATASET] == []
    _close_store(snap_a_sql)

    _, client_a_restart, snap_a_restart = _open_sqlite(svc_a)
    assert _statuses(client_a_restart, all_aliases) == [404, 404, 404, 404, 404]
    assert _sqlite_minute_keys(snap_a_restart.sqlite_path) == []
    assert _get(client_a_restart, "2330.TWSE", "1d").status_code == 200
    _close_store(snap_a_restart)

    # (B) Lagging dual shadow after TWSE -> TPEx supersede -> first sqlite startup (no dual repair).
    svc_b = tmp_path / "svc_b_switch"
    _, client_b_dual, snap_b_dual = _open_dual(svc_b)
    _seed_daily(snap_b_dual)
    istore_b = _store(tmp_path / "intraday_b")
    istore_b.put_symbol_day("2330", DAY, bars_2330)
    res_b0 = reconcile_day(istore_b, off_twse_ok, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_b_dual)
    assert [r.outcome for r in res_b0] == ["pass"] and res_b0[0].official_market == "TWSE"

    res_b1 = _run_under_busy(
        snap_b_dual,
        lambda: reconcile_day(
            istore_b, off_tpex_ok, DAY, CFG, symbols=["2330"], clock=lambda: NOW + timedelta(minutes=1), snapshot_store=snap_b_dual
        ),
    )
    assert [r.outcome for r in res_b1] == ["pass"] and res_b1[0].official_market == "TPEX"
    assert "2000 ms" in (snap_b_dual._shadow_error or ""), snap_b_dual._shadow_error
    assert _statuses(client_b_dual, all_aliases) == [200, 404, 404, 200, 200]
    assert _sqlite_minute_keys(snap_b_dual.sqlite_path) == ["2330.TWSE"]
    meta_b_pre = _read_meta(snap_b_dual.sqlite_path)
    assert "dual_minute_journal_sig" in meta_b_pre and "sqlite_initialized" not in meta_b_pre
    spath_b = snap_b_dual.sqlite_path
    _close_store(snap_b_dual)

    _, client_b_sql, snap_b_sql = _open_sqlite(svc_b)
    assert _statuses(client_b_sql, all_aliases) == [200, 404, 404, 200, 200]
    ids_b = {_get(client_b_sql, alias, "1m").json()["snapshot_id"] for alias in ("2330", "2330.TPEX", "2330.TWO")}
    assert len(ids_b) == 1
    assert _sqlite_minute_keys(spath_b) == ["2330.TPEX"]
    assert _get(client_b_sql, "2330.TWSE", "1d").status_code == 200
    meta_b_post = _read_meta(spath_b)
    assert meta_b_post.get("sqlite_initialized") == "1"
    assert "dual_minute_journal_sig" not in meta_b_post
    assert [k for k, _ds in snap_b_sql.reload() if _ds == MINUTE_SNAPSHOT_DATASET] == ["2330.TPEX"]
    _close_store(snap_b_sql)

    _, client_b_restart, snap_b_restart = _open_sqlite(svc_b)
    assert _statuses(client_b_restart, all_aliases) == [200, 404, 404, 200, 200]
    assert _sqlite_minute_keys(snap_b_restart.sqlite_path) == ["2330.TPEX"]
    assert _get(client_b_restart, "2330.TWSE", "1d").status_code == 200
    _close_store(snap_b_restart)

    # Control 1: No-lock dual TWSE -> TPEx -> sqlite switch.
    svc_c1 = tmp_path / "svc_c1_nolock"
    _, _, snap_c1_dual = _open_dual(svc_c1)
    _seed_daily(snap_c1_dual)
    istore_c1 = _store(tmp_path / "intraday_c1")
    istore_c1.put_symbol_day("2330", DAY, bars_2330)
    assert [r.outcome for r in reconcile_day(istore_c1, off_twse_ok, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_c1_dual)] == ["pass"]
    assert [r.outcome for r in reconcile_day(istore_c1, off_tpex_ok, DAY, CFG, symbols=["2330"], clock=lambda: NOW + timedelta(minutes=1), snapshot_store=snap_c1_dual)] == ["pass"]
    assert snap_c1_dual.snapshot_current_stats()["mismatch_count"] == 0
    _close_store(snap_c1_dual)

    _, client_c1_sql, snap_c1_sql = _open_sqlite(svc_c1)
    assert _statuses(client_c1_sql, all_aliases) == [200, 404, 404, 200, 200]
    assert _sqlite_minute_keys(snap_c1_sql.sqlite_path) == ["2330.TPEX"]
    assert _read_meta(snap_c1_sql.sqlite_path).get("sqlite_initialized") == "1"
    _close_store(snap_c1_sql)
    _, client_c1_re, snap_c1_re = _open_sqlite(svc_c1)
    assert _statuses(client_c1_re, all_aliases) == [200, 404, 404, 200, 200]
    _close_store(snap_c1_re)

    # Control 2: dual.reload() before switch heals lagging shadow before sqlite adoption.
    svc_c2 = tmp_path / "svc_c2_reload"
    _, _, snap_c2_dual = _open_dual(svc_c2)
    istore_c2 = _store(tmp_path / "intraday_c2")
    istore_c2.put_symbol_day("2330", DAY, bars_2330)
    assert [r.outcome for r in reconcile_day(istore_c2, off_twse_ok, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_c2_dual)] == ["pass"]
    _run_under_busy(
        snap_c2_dual,
        lambda: reconcile_day(istore_c2, off_twse_fail, DAY, CFG, symbols=["2330"], clock=lambda: NOW + timedelta(minutes=1), snapshot_store=snap_c2_dual),
    )
    assert "2000 ms" in (snap_c2_dual._shadow_error or "")
    snap_c2_dual.reload()
    assert snap_c2_dual.snapshot_current_stats()["mismatch_count"] == 0
    _close_store(snap_c2_dual)

    _, client_c2_sql, snap_c2_sql = _open_sqlite(svc_c2)
    assert _statuses(client_c2_sql, all_aliases) == [404, 404, 404, 404, 404]
    assert _sqlite_minute_keys(snap_c2_sql.sqlite_path) == []
    _close_store(snap_c2_sql)

    # Control 3: Corrupt or missing journal during first dual shadow adoption fails closed.
    svc_c3 = tmp_path / "svc_c3_corrupt_missing"
    _, _, snap_c3_dual = _open_dual(svc_c3)
    istore_c3 = _store(tmp_path / "intraday_c3")
    istore_c3.put_symbol_day("2330", DAY, bars_2330)
    assert [r.outcome for r in reconcile_day(istore_c3, off_twse_ok, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_c3_dual)] == ["pass"]
    _run_under_busy(
        snap_c3_dual,
        lambda: reconcile_day(istore_c3, off_twse_fail, DAY, CFG, symbols=["2330"], clock=lambda: NOW + timedelta(minutes=1), snapshot_store=snap_c3_dual),
    )
    assert "2000 ms" in (snap_c3_dual._shadow_error or "")
    jpath_c3 = snap_c3_dual.path
    spath_c3 = snap_c3_dual.sqlite_path
    _close_store(snap_c3_dual)
    saved_journal_c3 = jpath_c3.read_bytes()

    jpath_c3.write_text('{"corrupt": true}\n', encoding="utf-8")
    with pytest.raises(MarketSnapshotStateError):
        LatestMarketSnapshotStore(jpath_c3, store_mode="sqlite")
    assert "sqlite_initialized" not in _read_meta(spath_c3)

    jpath_c3.unlink()
    with pytest.raises(MarketSnapshotStateError, match="dual shadow cannot verify freshness"):
        LatestMarketSnapshotStore(jpath_c3, store_mode="sqlite")
    assert "sqlite_initialized" not in _read_meta(spath_c3)

    jpath_c3.write_bytes(saved_journal_c3)
    snap_c3_ok = LatestMarketSnapshotStore(jpath_c3, store_mode="sqlite")
    assert _sqlite_minute_keys(spath_c3) == []
    assert _read_meta(spath_c3).get("sqlite_initialized") == "1"
    assert "dual_minute_journal_sig" not in _read_meta(spath_c3)
    _close_store(snap_c3_ok)

    # Control 4: Pre-existing legacy sqlite DB (no sqlite_initialized, no dual watermark) with stale export keeps SQLite authority.
    svc_c4 = tmp_path / "svc_c4_legacy_sqlite"
    _, _, snap_c4 = _open_sqlite(svc_c4)
    _seed_daily(snap_c4, "2330.TWSE", close=104.0)
    assert snap_c4.export_compat() is True
    stale_export_c4 = snap_c4.path.read_text(encoding="utf-8")
    _seed_daily(snap_c4, "2330.TWSE", close=222.0)
    snap_c4.path.write_text(stale_export_c4, encoding="utf-8")
    conn_c4 = sqlite3.connect(snap_c4.sqlite_path, isolation_level=None)
    try:
        conn_c4.execute("DELETE FROM snapshot_meta WHERE k IN ('sqlite_initialized', 'dual_minute_journal_sig')")
    finally:
        conn_c4.close()
    _close_store(snap_c4)

    _, client_c4_re, snap_c4_re = _open_sqlite(svc_c4)
    assert _get(client_c4_re, "2330.TWSE", "1d").json()["closes"][-1] == 222.0
    assert _read_meta(snap_c4_re.sqlite_path).get("sqlite_initialized") == "1"
    # Emptying initialized DB with stale compat export stays empty on restart.
    snap_c4_re.withdraw_symbols(["2330.TWSE"], dataset=DAILY_SNAPSHOT_DATASET)
    assert snap_c4_re.snapshot_current_stats()["record_count"] == 0
    _close_store(snap_c4_re)
    _, client_c4_empty, snap_c4_empty = _open_sqlite(svc_c4)
    assert snap_c4_empty.snapshot_current_stats()["record_count"] == 0
    assert _get(client_c4_empty, "2330.TWSE", "1d").status_code == 404
    _close_store(snap_c4_empty)

    # Control 5: sqlite -> dual (busy quarantine) -> sqlite rollback & re-upgrade clears sqlite_initialized and reconciles.
    svc_c5 = tmp_path / "svc_c5_roundtrip"
    _, _, snap_c5_sql0 = _open_sqlite(svc_c5)
    istore_c5 = _store(tmp_path / "intraday_c5")
    istore_c5.put_symbol_day("2330", DAY, bars_2330)
    assert [r.outcome for r in reconcile_day(istore_c5, off_twse_ok, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_c5_sql0)] == ["pass"]
    assert snap_c5_sql0.export_compat() is True
    assert _read_meta(snap_c5_sql0.sqlite_path).get("sqlite_initialized") == "1"
    _close_store(snap_c5_sql0)

    _, _, snap_c5_dual = _open_dual(svc_c5)
    meta_c5_dual = _read_meta(snap_c5_dual.sqlite_path)
    assert "sqlite_initialized" not in meta_c5_dual and "dual_minute_journal_sig" in meta_c5_dual
    _run_under_busy(
        snap_c5_dual,
        lambda: reconcile_day(istore_c5, off_twse_fail, DAY, CFG, symbols=["2330"], clock=lambda: NOW + timedelta(minutes=1), snapshot_store=snap_c5_dual),
    )
    assert "2000 ms" in (snap_c5_dual._shadow_error or "")
    assert _sqlite_minute_keys(snap_c5_dual.sqlite_path) == ["2330.TWSE"]
    _close_store(snap_c5_dual)

    _, client_c5_sql1, snap_c5_sql1 = _open_sqlite(svc_c5)
    assert _statuses(client_c5_sql1, all_aliases) == [404, 404, 404, 404, 404]
    assert _sqlite_minute_keys(snap_c5_sql1.sqlite_path) == []
    meta_c5_final = _read_meta(snap_c5_sql1.sqlite_path)
    assert meta_c5_final.get("sqlite_initialized") == "1"
    assert "dual_minute_journal_sig" not in meta_c5_final
    _close_store(snap_c5_sql1)

    # Control 6: Bounded >500-key dual shadow failure after batch 1 leaves pending '' watermark and reconciles cleanly.
    svc_c6 = tmp_path / "svc_c6_multibatch"
    svc_c6.mkdir(parents=True, exist_ok=True)
    jpath_c6 = svc_c6 / "latest_market_snapshots.jsonl"
    with jpath_c6.open("w", encoding="utf-8") as handle:
        for idx in range(501):
            sym = f"D{idx:04d}.TWSE"
            snap = LatestMarketSnapshot(
                symbol=sym,
                points=(
                    MarketSnapshotPoint(
                        event_time=f"{day0}T05:30:00Z",
                        close=round(10.0 + idx * 0.01, 2),
                        source_id="twse-openapi-stock-day-all",
                        connector_id="tw-twse-price-history",
                        content_ref=f"twse://openapi/STOCK_DAY_ALL/{sym}/{day0}/{'a' * 64}",
                        ingest_run_id="seed-daily-501",
                        market="TW",
                    ),
                ),
                observed_at=f"{day0}T10:00:00Z",
            )
            handle.write(LatestMarketSnapshotStore._envelope_line(snap.to_dict()) + "\n")
    orig_apply = SqliteSnapshotBackend.apply
    c6_calls = {"count": 0}
    c6_sqlite = Path(str(jpath_c6) + ".current.sqlite3")

    def _fail_batch2(self: SqliteSnapshotBackend, upserts: Any, deletes: Any = ()) -> dict[str, int]:
        res = orig_apply(self, upserts, deletes)
        if self.path == c6_sqlite:
            c6_calls["count"] += 1
            if c6_calls["count"] == 1:
                raise SnapshotWriteBusy("simulated batch 2 busy")
        return res

    monkeypatch.setattr(SqliteSnapshotBackend, "apply", _fail_batch2)
    try:
        snap_c6_dual = LatestMarketSnapshotStore(jpath_c6, store_mode="dual")
    finally:
        monkeypatch.setattr(SqliteSnapshotBackend, "apply", orig_apply)
    assert snap_c6_dual.snapshot_current_stats()["record_count"] == 500
    meta_c6_mid = _read_meta(c6_sqlite)
    assert meta_c6_mid.get("dual_minute_journal_sig") == ""
    assert "sqlite_initialized" not in meta_c6_mid
    _close_store(snap_c6_dual)

    snap_c6_sql = LatestMarketSnapshotStore(jpath_c6, store_mode="sqlite")
    assert snap_c6_sql.snapshot_current_stats()["record_count"] == 501
    meta_c6_done = _read_meta(c6_sqlite)
    assert meta_c6_done.get("sqlite_initialized") == "1"
    assert "dual_minute_journal_sig" not in meta_c6_done
    _close_store(snap_c6_sql)


def test_dual_mode_switch_persists_before_accepting_writes_and_recovers_on_retry(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """PR #9080 reopen P1 (AC1/2/3): persist dual mode switch before accepting journal writes."""
    bars_2330 = _bars("2330", DAY, close=104.0)
    assert len(bars_2330) == 271
    all_aliases = ("2330", "2330.TWSE", "2330.TW", "2330.TPEX", "2330.TWO")

    def _official(name: str, symbol: str, *, day: str = DAY, close: float = 104.0) -> OfficialDaily:
        return OfficialDaily.from_snapshot(
            _write_run_files(
                tmp_path / name,
                [_line(_quote(symbol, day=day, close=close, high=max(110.0, close), low=95.0, open=100.0))],
                day=day,
            ),
            reader="run_files",
        )

    def _read_meta(sqlite_path: Path) -> dict[str, str]:
        conn = sqlite3.connect(sqlite_path)
        try:
            return {
                str(k): str(v)
                for k, v in conn.execute("SELECT k, v FROM snapshot_meta").fetchall()
            }
        finally:
            conn.close()

    def _seed_daily(snap: LatestMarketSnapshotStore, symbol: str = "2330.TWSE", *, close: float = 104.0) -> None:
        rec = _daily_record(symbol, day=DAY, close=close)
        snap.append_normalized_records([rec], ingest_run_id=f"daily-{symbol}", dataset=DAILY_SNAPSHOT_DATASET)

    def _statuses(client: TestClient, aliases: tuple[str, ...]) -> list[int]:
        return [_get(client, alias, "1m").status_code for alias in aliases]

    def _open_mode(svc_dir: Path, mode: str) -> tuple[Any, TestClient, LatestMarketSnapshotStore]:
        monkeypatch.setenv("MARKET_SNAPSHOT_STORE", mode)
        monkeypatch.delenv("SOURCE_INGEST_LATEST_MARKET_SNAPSHOT_PATH", raising=False)
        mod = _load_source_main(monkeypatch, svc_dir)
        return mod, TestClient(mod.app), mod.runtime.latest_market_snapshot_store

    def _close_store(snap: LatestMarketSnapshotStore) -> None:
        for thread in threading.enumerate():
            if thread.name == "snapshot-compat-export" and thread.is_alive():
                thread.join(timeout=5.0)
        if snap._backend is not None:
            with snap._export_lock:
                snap._backend.close()

    def _run_under_busy(snap: LatestMarketSnapshotStore, action: Any) -> Any:
        snap._shadow_error = None
        assert snap._backend.busy_timeout_ms == 2000
        assert int(snap._backend._connect().execute("PRAGMA busy_timeout").fetchone()[0]) == 2000
        blocker = sqlite3.connect(snap.sqlite_path, isolation_level=None)
        try:
            blocker.execute("BEGIN IMMEDIATE")
            return action()
        finally:
            try:
                blocker.execute("ROLLBACK")
            finally:
                blocker.close()

    def _open_dual_while_locked_mid_startup(
        jpath: Path, spath: Path
    ) -> tuple[BaseException | None, sqlite3.Connection]:
        schema_done = threading.Event()
        entered_reload = threading.Event()
        orig_init_schema = SqliteSnapshotBackend._init_schema
        orig_reload = LatestMarketSnapshotStore._reload_journal

        def _wrapped_init_schema(self: SqliteSnapshotBackend) -> None:
            orig_init_schema(self)
            if self.path == spath:
                schema_done.set()

        def _wrapped_reload(self: LatestMarketSnapshotStore) -> dict[tuple[str, str], LatestMarketSnapshot]:
            if self.path == jpath and schema_done.is_set():
                entered_reload.set()
            return orig_reload(self)

        monkeypatch.setattr(SqliteSnapshotBackend, "_init_schema", _wrapped_init_schema)
        monkeypatch.setattr(LatestMarketSnapshotStore, "_reload_journal", _wrapped_reload)
        outcome: dict[str, Any] = {}
        blocker = sqlite3.connect(spath, isolation_level=None)
        try:
            with jpath.open("rb") as lf:
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX)

                def _opener() -> None:
                    try:
                        store = LatestMarketSnapshotStore(jpath, store_mode="dual")
                    except BaseException as exc:
                        outcome["exc"] = exc
                    else:
                        outcome["store"] = store

                t = threading.Thread(target=_opener)
                t.start()
                assert entered_reload.wait(timeout=10.0)
                blocker.execute("BEGIN IMMEDIATE")
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
            t.join(timeout=30.0)
            assert not t.is_alive()
            if "store" in outcome:
                _close_store(outcome["store"])
            return outcome.get("exc"), blocker
        finally:
            monkeypatch.setattr(SqliteSnapshotBackend, "_init_schema", orig_init_schema)
            monkeypatch.setattr(LatestMarketSnapshotStore, "_reload_journal", orig_reload)

    off_twse_ok = _official("ms_twse_ok", "2330.TWSE", close=104.0)
    off_twse_fail = _official("ms_twse_fail", "2330.TWSE", close=150.0)
    off_tpex_ok = _official("ms_tpex_ok", "2330.TPEX", close=104.0)

    def _seed_sqlite_initial(svc_name: str) -> tuple[Path, Path, Path, Any, str]:
        svc_dir = tmp_path / svc_name
        _, client_sql, snap_sql = _open_mode(svc_dir, "sqlite")
        _seed_daily(snap_sql)
        istore = _store(tmp_path / f"intraday_{svc_name}")
        istore.put_symbol_day("2330", DAY, bars_2330)
        res0 = reconcile_day(
            istore, off_twse_ok, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=snap_sql
        )
        assert [r.outcome for r in res0] == ["pass"] and res0[0].official_market == "TWSE"
        old_id = _get(client_sql, "2330.TWSE", "1m").json()["snapshot_id"]
        assert snap_sql.export_compat() is True
        assert _read_meta(snap_sql.sqlite_path).get("sqlite_initialized") == "1"
        jpath, spath = snap_sql.path, snap_sql.sqlite_path
        _close_store(snap_sql)
        return svc_dir, jpath, spath, istore, old_id

    # Case A: Quarantine fail after blocked dual mode switch fails closed on startup and reconciles on retry.
    svc_a, jpath_a, spath_a, istore_a, _old_id_a = _seed_sqlite_initial("ms_case_a")
    journal_bytes_a0 = jpath_a.read_bytes()
    exc_a, blocker_a = _open_dual_while_locked_mid_startup(jpath_a, spath_a)
    try:
        assert isinstance(exc_a, MarketSnapshotWriteBusy)
        assert exc_a.retryable is True
        assert "2000 ms" in str(exc_a), str(exc_a)
        meta_a_fail = _read_meta(spath_a)
        assert meta_a_fail.get("sqlite_initialized") == "1"
        assert "dual_minute_journal_sig" not in meta_a_fail
        assert jpath_a.read_bytes() == journal_bytes_a0
        assert _sqlite_minute_keys(spath_a) == ["2330.TWSE"]
    finally:
        blocker_a.execute("ROLLBACK")
        blocker_a.close()

    _, _, snap_a_dual = _open_mode(svc_a, "dual")
    meta_a_switched = _read_meta(spath_a)
    assert "sqlite_initialized" not in meta_a_switched
    assert "dual_minute_journal_sig" in meta_a_switched
    res_a1 = _run_under_busy(
        snap_a_dual,
        lambda: reconcile_day(
            istore_a,
            off_twse_fail,
            DAY,
            CFG,
            symbols=["2330"],
            clock=lambda: NOW + timedelta(minutes=1),
            snapshot_store=snap_a_dual,
        ),
    )
    assert [r.outcome for r in res_a1] == ["fail"]
    assert "2000 ms" in (snap_a_dual._shadow_error or ""), snap_a_dual._shadow_error
    assert snap_a_dual._journal_live_symbols(snap_a_dual._latest_by_symbol, MINUTE_SNAPSHOT_DATASET) == []
    assert _sqlite_minute_keys(spath_a) == ["2330.TWSE"]
    _close_store(snap_a_dual)

    _, client_a_sql, snap_a_sql = _open_mode(svc_a, "sqlite")
    assert _statuses(client_a_sql, all_aliases) == [404, 404, 404, 404, 404]
    assert _sqlite_minute_keys(spath_a) == []
    meta_a_final = _read_meta(spath_a)
    assert meta_a_final.get("sqlite_initialized") == "1"
    assert "dual_minute_journal_sig" not in meta_a_final
    assert _get(client_a_sql, "2330.TWSE", "1d").status_code == 200
    _close_store(snap_a_sql)

    # Case B: Same-day TPEx correction pass after blocked dual mode switch fails closed and reconciles on retry.
    svc_b, jpath_b, spath_b, istore_b, old_id_b = _seed_sqlite_initial("ms_case_b")
    journal_bytes_b0 = jpath_b.read_bytes()
    exc_b, blocker_b = _open_dual_while_locked_mid_startup(jpath_b, spath_b)
    try:
        assert isinstance(exc_b, MarketSnapshotWriteBusy)
        assert exc_b.retryable is True
        assert "2000 ms" in str(exc_b), str(exc_b)
        meta_b_fail = _read_meta(spath_b)
        assert meta_b_fail.get("sqlite_initialized") == "1"
        assert "dual_minute_journal_sig" not in meta_b_fail
        assert jpath_b.read_bytes() == journal_bytes_b0
        assert _sqlite_minute_keys(spath_b) == ["2330.TWSE"]
    finally:
        blocker_b.execute("ROLLBACK")
        blocker_b.close()

    _, _, snap_b_dual = _open_mode(svc_b, "dual")
    meta_b_switched = _read_meta(spath_b)
    assert "sqlite_initialized" not in meta_b_switched
    assert "dual_minute_journal_sig" in meta_b_switched
    res_b1 = _run_under_busy(
        snap_b_dual,
        lambda: reconcile_day(
            istore_b,
            off_tpex_ok,
            DAY,
            CFG,
            symbols=["2330"],
            clock=lambda: NOW + timedelta(minutes=1),
            snapshot_store=snap_b_dual,
        ),
    )
    assert [r.outcome for r in res_b1] == ["pass"] and res_b1[0].official_market == "TPEX"
    assert "2000 ms" in (snap_b_dual._shadow_error or ""), snap_b_dual._shadow_error
    assert snap_b_dual._journal_live_symbols(snap_b_dual._latest_by_symbol, MINUTE_SNAPSHOT_DATASET) == ["2330.TPEX"]
    assert _sqlite_minute_keys(spath_b) == ["2330.TWSE"]
    _close_store(snap_b_dual)

    _, client_b_sql, snap_b_sql = _open_mode(svc_b, "sqlite")
    assert _statuses(client_b_sql, all_aliases) == [200, 404, 404, 200, 200]
    ids_b = {_get(client_b_sql, alias, "1m").json()["snapshot_id"] for alias in ("2330", "2330.TPEX", "2330.TWO")}
    assert len(ids_b) == 1 and next(iter(ids_b)) != old_id_b
    assert _sqlite_minute_keys(spath_b) == ["2330.TPEX"]
    assert _get(client_b_sql, "2330.TWSE", "1d").status_code == 200
    _close_store(snap_b_sql)

    # Control 1: Lock acquired only after dual startup succeeds -> quarantine fail reconciles on sqlite reopen.
    svc_c1, _jpath_c1, spath_c1, istore_c1, _old_id_c1 = _seed_sqlite_initial("ms_ctrl_1")
    _, _, snap_c1_dual = _open_mode(svc_c1, "dual")
    res_c1 = _run_under_busy(
        snap_c1_dual,
        lambda: reconcile_day(
            istore_c1,
            off_twse_fail,
            DAY,
            CFG,
            symbols=["2330"],
            clock=lambda: NOW + timedelta(minutes=1),
            snapshot_store=snap_c1_dual,
        ),
    )
    assert [r.outcome for r in res_c1] == ["fail"]
    assert "2000 ms" in (snap_c1_dual._shadow_error or "")
    _close_store(snap_c1_dual)

    _, client_c1_sql, snap_c1_sql = _open_mode(svc_c1, "sqlite")
    assert _statuses(client_c1_sql, all_aliases) == [404, 404, 404, 404, 404]
    assert _sqlite_minute_keys(spath_c1) == []
    _close_store(snap_c1_sql)

    # Control 2: Write-time guard on an already-open dual store rejects all 4 journal write paths without mutation.
    svc_c2, jpath_c2, spath_c2, istore_c2, _old_id_c2 = _seed_sqlite_initial("ms_ctrl_2")
    _, _, snap_c2_dual = _open_mode(svc_c2, "dual")
    raw_c2 = sqlite3.connect(spath_c2, isolation_level=None)
    try:
        raw_c2.execute("INSERT OR REPLACE INTO snapshot_meta(k, v) VALUES ('sqlite_initialized', '1')")
        raw_c2.execute("DELETE FROM snapshot_meta WHERE k='dual_minute_journal_sig'")
    finally:
        raw_c2.close()
    bytes_before_c2 = jpath_c2.read_bytes()
    extra_daily = _daily_record("2317.TWSE", day=DAY, close=200.0)

    def _assert_busy_no_journal_change(action: Any) -> None:
        with pytest.raises(MarketSnapshotWriteBusy) as raised:
            _run_under_busy(snap_c2_dual, action)
        assert raised.value.retryable is True
        assert "2000 ms" in str(raised.value), str(raised.value)
        assert jpath_c2.read_bytes() == bytes_before_c2

    _assert_busy_no_journal_change(
        lambda: reconcile_day(
            istore_c2,
            off_tpex_ok,
            DAY,
            CFG,
            symbols=["2330"],
            clock=lambda: NOW + timedelta(minutes=1),
            snapshot_store=snap_c2_dual,
        )
    )
    _assert_busy_no_journal_change(
        lambda: snap_c2_dual.append_normalized_records(
            [extra_daily], ingest_run_id="c2-daily", dataset=DAILY_SNAPSHOT_DATASET
        )
    )
    _assert_busy_no_journal_change(
        lambda: snap_c2_dual.withdraw_sessions("2330.TWSE", MINUTE_SNAPSHOT_DATASET, [DAY])
    )
    _assert_busy_no_journal_change(
        lambda: snap_c2_dual.withdraw_symbols(["2330.TWSE"], dataset=DAILY_SNAPSHOT_DATASET)
    )
    # Also verify quarantine-fail path raises MarketSnapshotWriteBusy without modifying the journal.
    istore_c2_q = _store(tmp_path / "intraday_ms_ctrl_2_q")
    istore_c2_q.put_symbol_day("2330", DAY, bars_2330)
    assert [
        r.outcome
        for r in reconcile_day(
            istore_c2_q, off_twse_ok, DAY, CFG, symbols=["2330"], clock=lambda: NOW, snapshot_store=None
        )
    ] == ["pass"]
    _assert_busy_no_journal_change(
        lambda: reconcile_day(
            istore_c2_q,
            off_twse_fail,
            DAY,
            CFG,
            symbols=["2330"],
            clock=lambda: NOW + timedelta(minutes=2),
            snapshot_store=snap_c2_dual,
        )
    )

    # Once SQLite lock clears, retry persists dual mode switch and succeeds cleanly.
    res_c2_ok = reconcile_day(
        istore_c2,
        off_tpex_ok,
        DAY,
        CFG,
        symbols=["2330"],
        clock=lambda: NOW + timedelta(minutes=3),
        snapshot_store=snap_c2_dual,
    )
    assert [r.outcome for r in res_c2_ok] == ["pass"] and res_c2_ok[0].official_market == "TPEX"
    meta_c2_after = _read_meta(spath_c2)
    assert "sqlite_initialized" not in meta_c2_after and "dual_minute_journal_sig" in meta_c2_after
    _close_store(snap_c2_dual)
    _, client_c2_sql, snap_c2_sql = _open_mode(svc_c2, "sqlite")
    assert _statuses(client_c2_sql, all_aliases) == [200, 404, 404, 200, 200]
    _close_store(snap_c2_sql)

    # Control 3: Legacy pre-PR SQLite DB (state=None, dual_sig=None, count>0) rejects locked dual switch, keeps sqlite authority.
    svc_c3 = tmp_path / "ms_ctrl_3_legacy"
    _, _, snap_c3 = _open_mode(svc_c3, "sqlite")
    _seed_daily(snap_c3, "2330.TWSE", close=104.0)
    assert snap_c3.export_compat() is True
    stale_export_c3 = snap_c3.path.read_text(encoding="utf-8")
    _seed_daily(snap_c3, "2330.TWSE", close=222.0)
    snap_c3.path.write_text(stale_export_c3, encoding="utf-8")
    raw_c3 = sqlite3.connect(snap_c3.sqlite_path, isolation_level=None)
    try:
        raw_c3.execute("DELETE FROM snapshot_meta WHERE k IN ('sqlite_initialized', 'dual_minute_journal_sig')")
    finally:
        raw_c3.close()
    jpath_c3, spath_c3 = snap_c3.path, snap_c3.sqlite_path
    _close_store(snap_c3)

    exc_c3, blocker_c3 = _open_dual_while_locked_mid_startup(jpath_c3, spath_c3)
    try:
        assert isinstance(exc_c3, MarketSnapshotWriteBusy)
        assert exc_c3.retryable is True
        assert "2000 ms" in str(exc_c3), str(exc_c3)
        assert "sqlite_initialized" not in _read_meta(spath_c3)
        assert "dual_minute_journal_sig" not in _read_meta(spath_c3)
    finally:
        blocker_c3.execute("ROLLBACK")
        blocker_c3.close()

    # Direct sqlite reopen without dual switch still preserves SQLite authority over stale compat export.
    _, client_c3_sql, snap_c3_sql = _open_mode(svc_c3, "sqlite")
    assert _get(client_c3_sql, "2330.TWSE", "1d").json()["closes"][-1] == 222.0
    assert _read_meta(spath_c3).get("sqlite_initialized") == "1"
    _close_store(snap_c3_sql)

    # Control 4: Emptied initialized sqlite DB (sqlite_initialized='1', count=0) with missing journal.
    svc_c4 = tmp_path / "ms_ctrl_4_empty_init"
    _, _, snap_c4 = _open_mode(svc_c4, "sqlite")
    _seed_daily(snap_c4, "2330.TWSE", close=104.0)
    snap_c4.withdraw_symbols(["2330.TWSE"], dataset=DAILY_SNAPSHOT_DATASET)
    assert snap_c4.snapshot_current_stats()["record_count"] == 0
    assert _read_meta(snap_c4.sqlite_path).get("sqlite_initialized") == "1"
    jpath_c4, spath_c4 = snap_c4.path, snap_c4.sqlite_path
    _close_store(snap_c4)
    if jpath_c4.exists():
        jpath_c4.unlink()

    # Acquire BEGIN IMMEDIATE right after _init_schema completes so _dual_resync
    # (not PRAGMA auto_vacuum=INCREMENTAL during _connect) encounters the real 2000 ms busy lock.
    blocker_c4 = sqlite3.connect(spath_c4, isolation_level=None)
    orig_init_schema_c4 = SqliteSnapshotBackend._init_schema

    def _lock_after_init_c4(self: SqliteSnapshotBackend) -> None:
        orig_init_schema_c4(self)
        if self.path == spath_c4:
            blocker_c4.execute("BEGIN IMMEDIATE")

    monkeypatch.setattr(SqliteSnapshotBackend, "_init_schema", _lock_after_init_c4)
    try:
        with pytest.raises(MarketSnapshotWriteBusy) as raised_c4:
            LatestMarketSnapshotStore(jpath_c4, store_mode="dual")
        assert raised_c4.value.retryable is True
        assert "2000 ms" in str(raised_c4.value), str(raised_c4.value)
        assert _read_meta(spath_c4).get("sqlite_initialized") == "1"
    finally:
        monkeypatch.setattr(SqliteSnapshotBackend, "_init_schema", orig_init_schema_c4)
        if blocker_c4.in_transaction:
            blocker_c4.execute("ROLLBACK")
        blocker_c4.close()

    # Retry dual startup succeeds and clears sqlite_initialized; direct sqlite reopen on emptied DB preserves empty authority.
    snap_c4_dual = LatestMarketSnapshotStore(jpath_c4, store_mode="dual")
    assert "sqlite_initialized" not in _read_meta(spath_c4)
    _close_store(snap_c4_dual)
    snap_c4_sql = LatestMarketSnapshotStore(jpath_c4, store_mode="sqlite")
    assert snap_c4_sql.snapshot_current_stats()["record_count"] == 0
    assert _read_meta(spath_c4).get("sqlite_initialized") == "1"
    _close_store(snap_c4_sql)
