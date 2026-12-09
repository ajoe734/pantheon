"""TW-OFFICIAL-RECONCILE-AFTER-COLLECTOR-20261117.

A session covered only by provisional collector closes must make the bounded refresh preflight
proceed once the official next-morning publication time has passed, so the existing official
refresh ingests the official rows and the snapshot store reconciles (official wins). Official rows
come from the recorded OpenAPI payload; the collector close from the recorded MI_INDEX page values.
"""

from __future__ import annotations

from typing import Any

from scripts.test_deploy_nonprod_vm import _run_pinned_taiwan_preflight
from services.source_ingestion.requirement_state import LatestMarketSnapshotStore
from services.source_ingestion.tests.test_tw_close_reconcile import (
    _collector_records,
    _official_records,
    _row,
)
from services.source_ingestion.tw_close_reconcile import compare_close  # noqa: F401  (shared comparison)

SYMBOL = "2330.TWSE"
SESSION = "2026-06-10"  # recorded official history: 2330.TWSE close 955.0 on this session


def _served(store: LatestMarketSnapshotStore) -> dict[str, Any]:
    from services.source_ingestion.connectors.taiwan_official import governed_taiwan_calendar_evidence

    public = store.get(SYMBOL).to_public_dict()
    # The governed 2026 calendar was fetched after this June fixture clock; backdate the fetch only.
    public["calendar_evidence"] = {
        **governed_taiwan_calendar_evidence(venue="TWSE", trade_date=SESSION),
        "fetched_at": "2026-06-01T00:00:00Z",
    }
    return public


def _collector_only_store(tmp_path, collector_close: float) -> LatestMarketSnapshotStore:
    store = LatestMarketSnapshotStore(tmp_path / "snapshots.jsonl")
    old = [r for r in _official_records() if r.metadata["normalized_row"]["date"] == "2026-06-09"]
    store.append_normalized_records(old, ingest_run_id="o1", observed_at="2026-06-09T10:00:00Z")
    store.append_normalized_records(
        _collector_records(tmp_path, [_row(SESSION, collector_close)]),
        ingest_run_id="collector", observed_at="2026-06-10T07:00:00Z",
    )
    return store


def _preflight(store, now_utc: str) -> dict[str, Any]:
    out = _run_pinned_taiwan_preflight(now_utc, {SYMBOL: _served(store)}, symbols=SYMBOL)
    return out


def test_collector_covered_session_proceeds_after_official_publication_and_official_wins(tmp_path) -> None:
    store = _collector_only_store(tmp_path, 957.5)  # one injected mismatch vs official 955.0
    assert "collector_close" in store.get(SYMBOL).lineage

    # 2026-06-11 07:30 Taipei: official next-morning publication time (07:00) has passed.
    result = _preflight(store, "2026-06-10T23:30:00Z")
    assert result["status"] == "proceed"
    assert result["reason"] == "official_rows_missing_collector_only"
    assert result["pending_trade_dates"] == [SESSION] and result["session_date"] == SESSION

    # The existing bounded refresh ingests the official rows for the session.
    store.append_normalized_records(_official_records(), ingest_run_id="official", observed_at="2026-06-11T01:00:00Z")
    snap = store.get(SYMBOL)
    assert snap.closes[-1] == 955.0 and "collector_close" not in snap.lineage
    readback = snap.to_public_dict()["close_reconciliation"]
    assert readback["compared"] == 1 and readback["agreed"] == 0 and readback["mismatched"] == 1
    mismatch = readback["mismatches"][0]
    assert mismatch["reason_code"] == "collector_close_mismatch" and mismatch["kept"] == "official"
    assert (mismatch["collector_close"], mismatch["official_close"]) == (957.5, 955.0)
    # agreement ratio over the compared collector symbols
    assert readback["agreed"] / readback["compared"] == 0.0


def test_agreeing_collector_close_is_reported_in_the_ratio(tmp_path) -> None:
    store = _collector_only_store(tmp_path, 955.0)
    store.append_normalized_records(_official_records(), ingest_run_id="official", observed_at="2026-06-11T01:00:00Z")
    readback = store.get(SYMBOL).to_public_dict()["close_reconciliation"]
    assert (readback["compared"], readback["agreed"], readback["mismatched"]) == (1, 1, 0)


def test_session_with_official_rows_is_noop_and_before_publication_does_not_proceed(tmp_path) -> None:
    # Before the official publication time (same evening, 20:00 Taipei): still covered, never proceeds.
    collector_only = _collector_only_store(tmp_path, 957.5)
    early = _preflight(collector_only, "2026-06-10T12:00:00Z")
    assert early["status"] == "noop" and early["reason"] == "already_fresh"
    # Just before 07:00 next morning: before publication (and before close of the new session).
    before_publish = _preflight(collector_only, "2026-06-10T22:59:00Z")
    assert before_publish["status"] != "proceed"

    # A session that already holds official rows stays noop already_fresh.
    held = LatestMarketSnapshotStore(tmp_path / "official.jsonl")
    held.append_normalized_records(_official_records(), ingest_run_id="official", observed_at="2026-06-10T11:00:00Z")
    result = _preflight(held, "2026-06-10T12:00:00Z")
    assert result["status"] == "noop" and result["reason"] == "already_fresh"


def test_monitored_snapshot_universe_pending_closes_proceed_read_only_and_bind_session_symbols(
    tmp_path, monkeypatch
) -> None:
    """TW-OFFICIAL-PENDING-CASH-REQUEST-BINDING-20261204: read-only SnapshotUniverse discovery."""
    import json
    from services.source_ingestion.connectors.taiwan_official import governed_taiwan_calendar_evidence
    from services.source_ingestion.requirement_state import MARKET_SNAPSHOT_STORE_ENV
    from services.source_ingestion.snapshot_universe import STATE_SCHEMA_VERSION
    from services.source_ingestion.tests.test_tw_close_reconcile import DAILY_QUOTES_URL

    for store_mode in ("journal", "sqlite"):
        sub = tmp_path / store_mode
        sub.mkdir()
        snap_path = sub / "latest_market_snapshots.jsonl"
        monkeypatch.setenv(MARKET_SNAPSHOT_STORE_ENV, store_mode)
        monkeypatch.setenv("SOURCE_INGEST_LATEST_MARKET_SNAPSHOT_PATH", str(snap_path))

        store = LatestMarketSnapshotStore(snap_path)
        # Active Paper symbol already holds official close for 2026-06-10.
        store.append_normalized_records(_official_records(), ingest_run_id="official", observed_at="2026-06-10T11:00:00Z")

        # Monitored TPEx symbols outside active Paper hold provisional collector closes for 2026-06-10,
        # plus one older prior-session monitored row (2026-06-08) and one non-universe row (9999.TPEX).
        monitored_same_session = ("4563.TPEX", "6488.TPEX", "8069.TPEX")
        for sym in monitored_same_session:
            code = sym.rsplit(".", 1)[0]
            store.append_normalized_records(
                _collector_records(
                    sub,
                    [{**_row(SESSION, 999.0, url=DAILY_QUOTES_URL), "symbol": code, "exchange": "TPEX"}],
                    source_id="collector-tw-tpex-price-history",
                ),
                ingest_run_id=f"collector-{code}",
                observed_at="2026-06-10T07:00:00Z",
            )
        store.append_normalized_records(
            _collector_records(
                sub,
                [{**_row("2026-06-08", 888.0, url=DAILY_QUOTES_URL), "symbol": "8299", "exchange": "TPEX"}],
                source_id="collector-tw-tpex-price-history",
            ),
            ingest_run_id="collector-8299",
            observed_at="2026-06-08T07:00:00Z",
        )
        store.append_normalized_records(
            _collector_records(
                sub,
                [{**_row(SESSION, 777.0, url=DAILY_QUOTES_URL), "symbol": "9999", "exchange": "TPEX"}],
                source_id="collector-tw-tpex-price-history",
            ),
            ingest_run_id="collector-9999",
            observed_at="2026-06-10T07:00:00Z",
        )

        # Write governed SnapshotUniverse state containing active Paper + monitored TPEx + older 8299,
        # deliberately excluding unmonitored 9999.TPEX.
        universe_path = snap_path.with_name(snap_path.name + ".universe.json")
        universe_payload = {
            "schema_version": STATE_SCHEMA_VERSION,
            "updated_at": "2026-06-10T07:05:00Z",
            "members": {
                "2330": {"symbol": "2330.TWSE", "last_requested_date": SESSION, "origin": "static"},
                "4563": {"symbol": "4563.TPEX", "last_requested_date": SESSION, "origin": "request"},
                "6488": {"symbol": "6488.TPEX", "last_requested_date": SESSION, "origin": "request"},
                "8069": {"symbol": "8069.TPEX", "last_requested_date": SESSION, "origin": "request"},
                "8299": {"symbol": "8299.TPEX", "last_requested_date": "2026-06-08", "origin": "request"},
            },
            "transitions": [],
            "transitions_total": 0,
        }
        universe_bytes = json.dumps(universe_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        universe_path.write_bytes(universe_bytes)
        mtime_before = universe_path.stat().st_mtime_ns

        served_active = store.get(SYMBOL).to_public_dict()
        served_active["calendar_evidence"] = {
            **governed_taiwan_calendar_evidence(venue="TWSE", trade_date=SESSION),
            "fetched_at": "2026-06-01T00:00:00Z",
        }

        # Before 07:00 Taipei next morning: does not proceed for 2026-06-10 (note 2026-06-08 is already due).
        # Verify strictly with only same-session monitored closes for the 07:00 publication gate first:
        early = _run_pinned_taiwan_preflight("2026-06-10T22:59:00Z", {SYMBOL: served_active}, symbols=SYMBOL)
        assert early["status"] == "proceed"
        assert early["pending_session_symbols"] == []
        assert early["prior_session_pending"] == {"2026-06-08": ["8299.TPEX"]}

        # After 07:00 Taipei next morning (07:30 Taipei): exact same-session monitored TPEx symbols bind.
        after = _run_pinned_taiwan_preflight("2026-06-10T23:30:00Z", {SYMBOL: served_active}, symbols=SYMBOL)
        assert after["status"] == "proceed"
        assert after["reason"] == "official_rows_missing_collector_only"
        assert after["session_date"] == SESSION
        assert after["pending_session_symbols"] == ["4563.TPEX", "6488.TPEX", "8069.TPEX"]
        assert after["prior_session_pending"] == {"2026-06-08": ["8299.TPEX"]}
        assert after["pending_trade_dates"] == ["2026-06-08", SESSION]
        assert "9999.TPEX" not in after["symbols"]
        assert "9999.TPEX" not in after["pending_session_symbols"]

        # Read-only guarantee: universe.json was neither touched nor modified.
        assert universe_path.read_bytes() == universe_bytes
        assert universe_path.stat().st_mtime_ns == mtime_before


def test_official_cash_recovery_paths_preserve_pending_session_symbols_and_governed_session(
    tmp_path, monkeypatch
) -> None:
    """Every official-cash proceed recovery path preserves session_date + pending_session_symbols."""
    import json
    from services.source_ingestion.connectors.taiwan_official import governed_taiwan_calendar_evidence
    from services.source_ingestion.requirement_state import MARKET_SNAPSHOT_STORE_ENV
    from services.source_ingestion.snapshot_universe import STATE_SCHEMA_VERSION
    from services.source_ingestion.tests.test_tw_close_reconcile import DAILY_QUOTES_URL

    snap_path = tmp_path / "latest_market_snapshots.jsonl"
    monkeypatch.setenv(MARKET_SNAPSHOT_STORE_ENV, "journal")
    monkeypatch.setenv("SOURCE_INGEST_LATEST_MARKET_SNAPSHOT_PATH", str(snap_path))

    store = LatestMarketSnapshotStore(snap_path)
    store.append_normalized_records(_official_records(), ingest_run_id="official", observed_at="2026-06-10T11:00:00Z")
    store.append_normalized_records(
        _collector_records(
            tmp_path,
            [{**_row(SESSION, 999.0, url=DAILY_QUOTES_URL), "symbol": "4563", "exchange": "TPEX"}],
            source_id="collector-tw-tpex-price-history",
        ),
        ingest_run_id="collector-4563",
        observed_at="2026-06-10T07:00:00Z",
    )
    store.append_normalized_records(
        _collector_records(
            tmp_path,
            [{**_row("2026-06-08", 888.0, url=DAILY_QUOTES_URL), "symbol": "8299", "exchange": "TPEX"}],
            source_id="collector-tw-tpex-price-history",
        ),
        ingest_run_id="collector-8299",
        observed_at="2026-06-08T07:00:00Z",
    )
    store.append_normalized_records(
        _collector_records(
            tmp_path,
            [{**_row(SESSION, 777.0, url=DAILY_QUOTES_URL), "symbol": "9999", "exchange": "TPEX"}],
            source_id="collector-tw-tpex-price-history",
        ),
        ingest_run_id="collector-9999",
        observed_at="2026-06-10T07:00:00Z",
    )

    universe_path = snap_path.with_name(snap_path.name + ".universe.json")
    universe_payload = {
        "schema_version": STATE_SCHEMA_VERSION,
        "updated_at": "2026-06-10T07:05:00Z",
        "members": {
            "2330": {"symbol": "2330.TWSE", "last_requested_date": SESSION, "origin": "static"},
            "4563": {"symbol": "4563.TPEX", "last_requested_date": SESSION, "origin": "request"},
            "8299": {"symbol": "8299.TPEX", "last_requested_date": "2026-06-08", "origin": "request"},
        },
        "transitions": [],
        "transitions_total": 0,
    }
    universe_bytes = json.dumps(universe_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    universe_path.write_bytes(universe_bytes)
    mtime_before = universe_path.stat().st_mtime_ns

    now_utc = "2026-06-10T23:30:00Z"
    valid_active = store.get(SYMBOL).to_public_dict()
    valid_active["calendar_evidence"] = {
        **governed_taiwan_calendar_evidence(venue="TWSE", trade_date=SESSION),
        "fetched_at": "2026-06-01T00:00:00Z",
    }

    # Paired control 1: valid calendar -> official_rows_missing_collector_only
    valid_res = _run_pinned_taiwan_preflight(now_utc, {SYMBOL: valid_active}, symbols=SYMBOL)
    assert (valid_res["status"], valid_res["reason"], valid_res["session_date"]) == (
        "proceed",
        "official_rows_missing_collector_only",
        SESSION,
    )
    assert valid_res["pending_session_symbols"] == ["4563.TPEX"]

    # Paired control 2: removing ONLY active calendar_evidence -> calendar_evidence_refresh_needed
    missing_cal_active = {k: v for k, v in valid_active.items() if k != "calendar_evidence"}
    missing_cal_res = _run_pinned_taiwan_preflight(now_utc, {SYMBOL: missing_cal_active}, symbols=SYMBOL)
    assert (missing_cal_res["status"], missing_cal_res["reason"], missing_cal_res["session_date"]) == (
        "proceed",
        "calendar_evidence_refresh_needed",
        SESSION,
    )
    assert missing_cal_res["pending_session_symbols"] == ["4563.TPEX"]
    assert missing_cal_res["prior_session_pending"] == {"2026-06-08": ["8299.TPEX"]}
    assert "9999.TPEX" not in missing_cal_res["pending_session_symbols"]

    # Paired control 3: corrupt calendar checksum -> calendar validation stays enforced and preserves binding
    bad_cal_active = {
        **valid_active,
        "calendar_evidence": {**valid_active["calendar_evidence"], "checksum": "0" * 64},
    }
    bad_cal_res = _run_pinned_taiwan_preflight(now_utc, {SYMBOL: bad_cal_active}, symbols=SYMBOL)
    assert (bad_cal_res["status"], bad_cal_res["reason"], bad_cal_res["session_date"]) == (
        "proceed",
        "calendar_evidence_refresh_needed",
        SESSION,
    )
    assert bad_cal_res["pending_session_symbols"] == ["4563.TPEX"]

    # Paired control 4: snapshot_missing (normal + force) and forced calendar recovery
    snap_missing_res = _run_pinned_taiwan_preflight(now_utc, {SYMBOL: None}, symbols=SYMBOL)
    assert (snap_missing_res["status"], snap_missing_res["reason"], snap_missing_res["session_date"]) == (
        "proceed",
        "snapshot_missing",
        SESSION,
    )
    assert snap_missing_res["pending_session_symbols"] == ["4563.TPEX"]

    for forced_snaps in ({SYMBOL: None}, {SYMBOL: missing_cal_active}, {SYMBOL: valid_active}):
        forced_res = _run_pinned_taiwan_preflight(now_utc, forced_snaps, symbols=SYMBOL, force=True)
        assert forced_res["status"] == "proceed"
        assert forced_res["session_date"] == SESSION
        assert forced_res["pending_session_symbols"] == ["4563.TPEX"]

    # Governed holiday walk-back under missing calendar: 2026-10-23 is an emergency closure,
    # 2026-10-24/25 weekend -> at 2026-10-26 07:30 Taipei, governed session must be 2026-10-22.
    hol_store = LatestMarketSnapshotStore(tmp_path / "holiday_snaps.jsonl")
    hol_store.append_normalized_records(
        _collector_records(
            tmp_path,
            [{**_row("2026-10-22", 612.0, url=DAILY_QUOTES_URL), "symbol": "4563", "exchange": "TPEX"}],
            source_id="collector-tw-tpex-price-history",
        ),
        ingest_run_id="collector-4563-hol",
        observed_at="2026-10-22T07:00:00Z",
    )
    hol_universe = hol_store.path.with_name(hol_store.path.name + ".universe.json")
    hol_universe.write_text(
        json.dumps(
            {
                "schema_version": STATE_SCHEMA_VERSION,
                "updated_at": "2026-10-22T07:05:00Z",
                "members": {"4563": {"symbol": "4563.TPEX", "last_requested_date": "2026-10-22", "origin": "request"}},
                "transitions": [],
                "transitions_total": 0,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("SOURCE_INGEST_LATEST_MARKET_SNAPSHOT_PATH", str(hol_store.path))
    hol_res = _run_pinned_taiwan_preflight("2026-10-25T23:30:00Z", {SYMBOL: missing_cal_active}, symbols=SYMBOL)
    assert (hol_res["status"], hol_res["reason"], hol_res["session_date"]) == (
        "proceed",
        "calendar_evidence_refresh_needed",
        "2026-10-22",
    )
    assert hol_res["pending_session_symbols"] == ["4563.TPEX"]

    # Read-only guarantee on original universe.json.
    assert universe_path.read_bytes() == universe_bytes
    assert universe_path.stat().st_mtime_ns == mtime_before

