"""SOURCE-RETENTION-SWEEPER-20261118-R2: retention sweeper (design SD_MARKET_DATA_ONE_WRITE_PER_DAY section 4.3, 7 step 8, 9 T5).

Logic tests use a 500 day history with a few hundred symbols per day. The size and latency claims of the
evidence run at the hosted shape (22,500 listed symbols of which about 20,200 warrants, 500 trading days, about
10,700 snapshot records, collector batches of 500) and are produced by ``test_hosted_shape_*`` below, which runs only
with ``RETENTION_SHAPED=1`` (set ``RETENTION_EVIDENCE_OUT=<file>`` to dump the measured values).
"""

from __future__ import annotations

import itertools
import json
import os
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("pyarrow")

from services.source_ingestion import daily_bars_store as dbs
from services.source_ingestion import retention as ret
from services.source_ingestion.connectors.base import IngestRun, IngestRunStatus
from services.source_ingestion.daily_bars_reader import DailyBarsReader
from services.source_ingestion.daily_bars_store import DailyBarsStore, KeyedDatasetStore, keyed_dataset_store
from services.source_ingestion.pin_source import PinSource
from services.source_ingestion.retention import RetentionSweeper
from services.source_ingestion.scheduler import IngestReceipt, JsonlIngestScheduleStore
from services.source_ingestion.security_listing import ListingState

TODAY = "2026-11-17"  # Tuesday
LAST_LISTING = "2026-11-16"
RETENTION_CUTOFF = (date.fromisoformat(TODAY) - timedelta(days=2555)).isoformat()
MEASURED: dict = {}

SHARES = [f"{1101 + i}" for i in range(40)]  # four digit ordinary shares
DELISTED_SHARES = ["1234", "1235"]  # in the registry, not in the listing any more
WARRANTS_LISTED = [f"03{i:04d}" for i in range(60)]
WARRANTS_EXPIRED = [f"04{i:04d}" for i in range(8)]


def _weekdays(end: str, n: int) -> list[str]:
    out, d = [], date.fromisoformat(end)
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d -= timedelta(days=1)
    return sorted(out)


def _row(symbol: str, day: str, run: str) -> dict:
    h = int(dbs._sha([symbol, day])[:8], 16)  # varied, deterministic prices: realistic compression
    base = 5 + (h % 9000) / 100
    ohlcv = {"open": round(base, 2), "high": round(base * 1.03, 2), "low": round(base * 0.97, 2),
             "close": round(base * (1 + ((h >> 8) % 200 - 100) / 5000), 2), "volume": float(h % 5_000_000), "adjusted": False}
    return {"market": "TW", "symbol": symbol, "trade_date": day, **ohlcv, "source_id": "s", "ingest_run_id": run,
            "lineage_ref": run, "content_hash": dbs._sha(ohlcv)}


def _state(*, expired=WARRANTS_EXPIRED, date_=LAST_LISTING) -> ListingState:
    s = ListingState(last_success_date=date_)

    def put(sym, warrant, last_seen):
        s.allowlist[sym] = {"venue": "TWSE", "category": "w" if warrant else "s", "cfi": "RWSCCA" if warrant else "ESVUFR",
                            "is_warrant": warrant, "first_seen": "2019-01-01", "last_seen": last_seen}

    for sym in SHARES:
        put(sym, False, date_)
        s.ordinary_share_registry[sym] = {"venue": "TWSE", "first_seen": "2019-01-01"}
    for sym in DELISTED_SHARES:  # delisted: registry only
        s.ordinary_share_registry[sym] = {"venue": "TWSE", "first_seen": "2019-01-01"}
    for sym in WARRANTS_LISTED:
        put(sym, True, date_)
    for sym in expired:
        put(sym, True, "2026-11-10")  # left the listing before the last listing day
    return s


def _symbols_for(day: str) -> list[str]:
    syms = [f"{s}.TW" for s in SHARES]
    if day < RETENTION_CUTOFF:
        syms += [f"{s}.TW" for s in DELISTED_SHARES]
    syms += WARRANTS_LISTED + WARRANTS_EXPIRED
    return syms


@pytest.fixture(scope="module")
def _template(tmp_path_factory):
    """500 trading days ending 2026-11-13, plus 6 days before the retention cutoff; lineage per day. Built once,
    copied per test."""
    base = tmp_path_factory.mktemp("retention_template")
    root = base / "market_data_store"
    bars = DailyBarsStore(root)
    recent = _weekdays("2026-11-13", 500)
    old = _weekdays("2019-11-01", 6)
    for day in old + recent:
        run = f"run-{day}"
        bars.write_day(day, [_row(s, day, run) for s in _symbols_for(day)], ingest_run_id=run, connector_id="c")
    return SimpleNamespace(root=root, old=old, recent=recent)


@pytest.fixture()
def world(tmp_path, _template):
    import shutil

    root = tmp_path / "market_data_store"
    shutil.copytree(_template.root, root)
    listing = tmp_path / "security-listing.jsonl"
    _state().save(listing)
    return SimpleNamespace(root=root, bars=DailyBarsStore(root), listing=listing, report=tmp_path / ret.REPORT_FILENAME,
                           old=_template.old, recent=_template.recent, tmp=tmp_path)


def _sweeper(w, *, mode="enforce", pins=None, snapshot=None, today=TODAY, extra_env=None, **kw):
    env = {ret.MODE_ENV: mode, **(extra_env or {})}
    pin_path = w.tmp / "pins.json"
    if not pin_path.exists():
        pin_path.write_text(json.dumps({"audit": {"ingest_run_id": "gate-proof-run"}}), encoding="utf-8")
    pin_source = pins if pins is not None else PinSource([pin_path])
    return RetentionSweeper(daily_bars_store=w.bars, report_path=w.report, listing_state_path=w.listing, snapshot_store=snapshot,
                            pin_source=pin_source, keyed_root=w.root, environ=env, today=lambda: today, **kw)


def _symbols_in(bars, day) -> set[str]:
    manifest = bars.read_manifest(day)
    if manifest is None:
        return set()
    return set(bars._read_day_rows(manifest) and {k[1] for k in bars._read_day_rows(manifest)})


# ---- 1. reproduce: nothing deletes today, the stock is measured --------------------------------------------


def test_reproduce_nothing_deletes_past_retention_or_expired_warrants_today(world):
    """Before the sweeper: the store holds partitions past retention and expired warrants, and no existing code
    removes them (a dry run measures them and changes nothing)."""
    state = ListingState.load(world.listing)
    stored = world.bars.symbol_stats()
    expired_stored = ret.count_expired_warrant_symbols(state, stored, TODAY)
    before = {d: world.bars.read_manifest(d)["bytes"] for d in world.bars.dates()}
    past = [d for d in world.bars.dates() if d < RETENTION_CUTOFF]
    assert len(past) == 6 and expired_stored == len(WARRANTS_EXPIRED)
    MEASURED["reproduce"] = {"partitions_past_retention": len(past), "bytes_past_retention": sum(before[d] for d in past),
                             "expired_warrant_symbols_in_bars": expired_stored, "partitions": len(before)}
    report = _sweeper(world, mode="dry_run").run()
    assert report["status"] == "dry_run" and report["mode"] == "dry_run"
    assert {d: world.bars.read_manifest(d)["bytes"] for d in world.bars.dates()} == before  # nothing deleted


# ---- 2. retention ----------------------------------------------------------------------------------------------


def test_partitions_past_retention_are_deleted_with_their_lineage_and_kept_bars_keep_theirs(world):
    keep_day = world.recent[0]
    lineage_before = (world.bars.lineage_dir / f"date={keep_day}.json").read_bytes()
    report = _sweeper(world).run()
    assert report["status"] == "completed"
    # old days keep only the delisted ordinary shares; their lineage stays with the kept rows
    for day in world.old:
        assert _symbols_in(world.bars, day) == {f"{s}.TW" for s in DELISTED_SHARES}
        lin = json.loads((world.bars.lineage_dir / f"date={day}.json").read_text())
        assert list(lin["runs"]) == [f"run-{day}"]
    assert (world.bars.lineage_dir / f"date={keep_day}.json").read_bytes() == lineage_before
    assert report["stores"]["daily_bars"]["rewritten_partitions"] == 506  # 6 old days + 500 days that held expired warrants


def test_a_past_retention_partition_with_nothing_to_keep_is_deleted_whole_with_its_lineage(world):
    day = "2019-10-01"
    world.bars.write_day(day, [_row(f"{SHARES[0]}.TW", day, "run-x")], ingest_run_id="run-x", connector_id="c")
    assert (world.bars.lineage_dir / f"date={day}.json").exists()
    report = _sweeper(world).run()
    assert world.bars.read_manifest(day) is None
    assert not (world.bars.lineage_dir / f"date={day}.json").exists()
    assert not list(world.bars.bars_dir.glob(f"market=*/date={day}/*"))
    assert report["stores"]["daily_bars"]["deleted_partitions"] == 1 and report["stores"]["lineage"]["deleted_partitions"] == 1
    assert report["stores"]["lineage"]["deleted_bytes"] > 0


def test_keyed_datasets_expire_by_their_declared_retention_and_macro_never(world):
    assert dbs.KEYED_DATASETS["tw_broker_top"].retention_days == 750
    comm = keyed_dataset_store(world.root, "tw_community_daily")  # 180 days
    macro = keyed_dataset_store(world.root, "tw_macro_series")  # no expiry
    old_day = "2026-01-02"
    rec = lambda day: {"symbol": "2330", "trade_date": day, "platform": "ptt", "metadata": {}}
    recent_days = _weekdays("2026-11-12", 10)  # enough kept partitions that one expiry is under the 20 % share limit
    comm.write_records([rec(old_day), *[rec(d) for d in recent_days]], ingest_run_id="r")
    macro.write_records([{"series_code": "cpi", "date": "2019-01", "value": 1}], ingest_run_id="r")
    report = _sweeper(world).run()
    assert comm.partitions() == sorted(recent_days) and macro.partitions() == ["2019-01"]
    assert report["stores"]["keyed"]["deleted_partitions"] == 1
    assert report["stores"]["keyed"]["datasets"]["tw_community_daily"]["partitions"] == 1


def test_keyed_plan_keeps_breadth_training_history_and_expires_community(world):
    days = _weekdays("2026-01-09", 3660)
    assert days[0] == "2012-01-02"
    breadth = keyed_dataset_store(world.root, "tw_market_breadth_daily")
    breadth.write_records(
        ({"market": market, "trade_date": day} for day in days for market in ("TWSE", "TPEx")),
        ingest_run_id="breadth-history",
    )
    assert breadth.partitions() == days
    community = keyed_dataset_store(world.root, "tw_community_daily")
    community.write_records([{"symbol": "2330", "trade_date": days[0], "platform": "ptt"}], ingest_run_id="old")

    report = _sweeper(world, mode="dry_run").run()
    assert report["status"] == "dry_run" and not report["large_delete_override"]
    keyed = report["stores"]["keyed"]
    assert keyed["total_partitions"] == 3661 and keyed["pinned_dates_kept"] == 0
    assert {name: item["partitions"] for name, item in keyed["datasets"].items()} == {"tw_community_daily": 1}
    assert keyed["would_delete_partitions"] == 1 and keyed["deleted_partitions"] == 0
    assert keyed["delete_share"] == 1 / 3661 < report["max_delete_share"] == 0.20


def test_tw_broker_top_retention_days_is_750_and_sweeper_keeps_full_two_year_backfill_window(tmp_path):
    decl = dbs.KEYED_DATASETS["tw_broker_top"]
    assert decl.retention_days == 750
    root = tmp_path / "store"
    broker = keyed_dataset_store(root, "tw_broker_top")
    assert broker is not None
    budget = broker.budget_report()
    assert budget["retention_days"] == 750 and "retention_" + "sessions" not in budget

    end_day = date.fromisoformat("2026-11-27")
    start_day = end_day - timedelta(days=730)
    backfill_days = []
    cur = start_day
    while cur <= end_day:
        if cur.weekday() < 5:
            backfill_days.append(cur.isoformat())
        cur += timedelta(days=1)
    records = [
        {"symbol": "2330", "trade_date": d, "side": side, "rank": 1, "broker": "A"}
        for d in backfill_days
        for side in ("buy", "sell")
    ]
    broker.write_records(records, ingest_run_id="bf")
    assert broker.partitions() == backfill_days

    pin_path = tmp_path / "pins.json"
    pin_path.write_text(json.dumps({"trade_dates": []}), encoding="utf-8")
    sweeper = RetentionSweeper(
        daily_bars_store=DailyBarsStore(root),
        report_path=tmp_path / ret.REPORT_FILENAME,
        pin_source=PinSource([pin_path]),
        keyed_root=root,
        environ={ret.MODE_ENV: "delete"},
        today=lambda: end_day.isoformat(),
    )
    report = sweeper.run()
    assert report["status"] == "completed"
    assert report["stores"]["keyed"]["would_delete_partitions"] == 0
    assert report["stores"]["keyed"]["deleted_partitions"] == 0
    assert broker.partitions() == backfill_days

    expired_day = (end_day - timedelta(days=751)).isoformat()
    broker.write_records([{"symbol": "2330", "trade_date": expired_day, "side": "buy", "rank": 1, "broker": "A"}], ingest_run_id="bf-old")
    report_expired = RetentionSweeper(
        daily_bars_store=DailyBarsStore(root), report_path=tmp_path / ret.REPORT_FILENAME,
        pin_source=PinSource([pin_path]), keyed_root=root, environ={ret.MODE_ENV: "delete"}, today=lambda: end_day.isoformat(),
    ).run()
    assert report_expired["status"] == "completed"
    assert report_expired["stores"]["keyed"]["would_delete_partitions"] == 1
    assert report_expired["stores"]["keyed"]["deleted_partitions"] == 1
    assert broker.partitions() == backfill_days


def test_a_delisted_ordinary_share_keeps_its_bars_and_a_listed_one_past_retention_does_not(world):
    day = world.old[0]
    assert {f"{s}.TW" for s in DELISTED_SHARES} <= _symbols_in(world.bars, day)
    _sweeper(world).run()
    left = _symbols_in(world.bars, day)
    assert left == {f"{s}.TW" for s in DELISTED_SHARES}
    assert not any(f"{s}.TW" in left for s in SHARES)


# ---- 3. pins -----------------------------------------------------------------------------------------------------


def test_a_pinned_partition_past_retention_is_reported_and_not_deleted(world):
    pinned_day = world.old[1]
    (world.tmp / "pins.json").write_text(json.dumps({"trade_dates": [pinned_day]}), encoding="utf-8")
    before = world.bars.read_manifest(pinned_day)
    report = _sweeper(world).run()
    assert world.bars.read_manifest(pinned_day) == before  # untouched, same generation
    assert pinned_day in report["stores"]["daily_bars"]["pinned_dates_kept_sample"]
    assert report["stores"]["daily_bars"]["pinned_dates_kept"] == 1
    assert world.bars.read_manifest(world.old[0])["row_count"] == len(DELISTED_SHARES)  # the others were swept


def test_bars_of_a_pinned_run_survive_retention_and_expiry(world):
    run = f"run-{world.recent[10]}"
    (world.tmp / "pins.json").write_text(json.dumps({"lineage": {"ingest_run_ids": [run]}}), encoding="utf-8")
    _sweeper(world).run()
    assert {f"{s}.TW" for s in []} <= _symbols_in(world.bars, world.recent[10])
    assert set(WARRANTS_EXPIRED) <= _symbols_in(world.bars, world.recent[10])  # pinned: expired warrants stay too
    assert not set(WARRANTS_EXPIRED) & _symbols_in(world.bars, world.recent[11])


def test_unresolved_pins_delete_nothing_at_all(world, tmp_path):
    before = {d: world.bars.read_manifest(d)["bytes"] for d in world.bars.dates()}
    valid = tmp_path / "valid.json"
    valid.write_text('{"ingest_run_id": "pinned"}')
    unreadable = tmp_path / "unreadable.json"
    unreadable.write_text("{bad json")
    unresolved = tmp_path / "unresolved.json"
    unresolved.write_text(json.dumps({"dataset_id": "gmd-2026-11-14-" + "a" * 40}))
    sources = [PinSource([])] + [
        PinSource([valid, bad], run_files_root=world.root)
        for bad in (tmp_path / "missing.json", unreadable, unresolved)
    ]
    for pins in sources:
        report = _sweeper(world, pins=pins).run()
        assert report["mode"] == "enforce" and not report["pins"]["resolved"]
        assert all(s["deleted_rows"] == s["deleted_partitions"] == s["deleted_bytes"] == 0
                   for s in report["stores"].values())
        assert report["status"] == "blocked" and "pins_unresolved" in report["reason"]
        assert {d: world.bars.read_manifest(d)["bytes"] for d in world.bars.dates()} == before
    assert "pins_unresolved" in _sweeper(world).health()["last_run_reason"]


# ---- 4. expired warrants --------------------------------------------------------------------------------------


def _snapshot_store(tmp_path, n_shares=40, warrants=WARRANTS_EXPIRED, listed=WARRANTS_LISTED[:10]):
    from services.source_ingestion.requirement_state import LatestMarketSnapshotStore
    from services.source_ingestion.tests.test_snapshot_current_record_store import _record

    store = LatestMarketSnapshotStore(tmp_path / "snap.jsonl", store_mode="sqlite", export_min_interval_seconds=10**9)
    store._last_export_monotonic = time.monotonic()
    syms = [*SHARES[:n_shares], *warrants, *listed]
    recs = []
    for i, s in enumerate(syms):
        r = _record(i, 3)
        r.metadata["normalized_row"]["symbol"] = f"{s}.TWSE"
        r.content_ref = f"ref-{s}"
        recs.append(r)
    store.append_normalized_records(recs, ingest_run_id="d", observed_at="2026-11-17T10:00:00Z")
    return store


def test_expired_warrants_lose_bars_snapshot_record_and_lineage_over_a_500_day_history(world):
    snap = _snapshot_store(world.tmp)
    assert snap.snapshot_current_stats()["record_count"] == 40 + len(WARRANTS_EXPIRED) + 10
    report = _sweeper(world, snapshot=snap).run()
    assert report["status"] == "completed", report["reason"]
    for day in world.recent:
        left = _symbols_in(world.bars, day)
        assert not set(WARRANTS_EXPIRED) & left
        assert set(WARRANTS_LISTED) <= left and {f"{s}.TW" for s in SHARES} <= left
    assert snap.snapshot_current_stats()["record_count"] == 40 + 10
    assert not any(bare in snap.live_symbols() for bare in [f"{s}.TWSE" for s in WARRANTS_EXPIRED])
    daily = report["stores"]["daily_bars"]
    assert daily["deleted_rows"] >= 500 * len(WARRANTS_EXPIRED)
    assert report["stores"]["snapshot_current"]["deleted_symbols"] == len(WARRANTS_EXPIRED)
    # nothing is archived: no file mentions an expired warrant anywhere under the root
    for p in world.root.rglob("*"):
        if p.is_file() and p.suffix == ".json":
            assert "040000" not in p.read_text(errors="ignore")
    # after the sweep the stock of warrant bars is at most listed warrants times days listed
    warrant_rows = sum(1 for d in world.recent for s in _symbols_in(world.bars, d) if len(s) == 6 and s[0] == "0")
    assert warrant_rows <= len(WARRANTS_LISTED) * len(world.recent)


def test_dry_run_is_the_default_and_reports_counts_and_bytes_without_deleting(world):
    snap = _snapshot_store(world.tmp)
    before = {d: world.bars.read_manifest(d) for d in world.bars.dates()}
    sweeper = _sweeper(world, mode="", snapshot=snap)  # unset setting
    report = sweeper.run()
    assert report["mode"] == "dry_run"
    daily = report["stores"]["daily_bars"]
    assert daily["would_delete_rows"] >= 500 * len(WARRANTS_EXPIRED) and daily["would_delete_bytes"] > 0
    assert daily["deleted_rows"] == 0
    assert report["stores"]["snapshot_current"]["would_delete_rows"] == len(WARRANTS_EXPIRED)
    assert report["stores"]["snapshot_current"]["expired_warrant_symbols_stored"] == len(WARRANTS_EXPIRED)
    assert snap.snapshot_current_stats()["record_count"] == 40 + len(WARRANTS_EXPIRED) + 10
    assert {d: world.bars.read_manifest(d) for d in world.bars.dates()} == before
    bad = _sweeper(world, mode="yes please", today="2026-11-18")  # unknown value: still a dry run, says so
    r2 = bad.run()
    assert r2["mode"] == "dry_run" and "not one of" in r2["mode_problem"]


def test_a_four_digit_ordinary_share_code_is_never_deleted_by_the_warrant_step(world):
    state = _state()
    # a corrupt listing row marks an ordinary share as a warrant that left the listing
    state.allowlist["1101"] = {**state.allowlist["1101"], "is_warrant": True, "last_seen": "2026-11-10"}
    state.ordinary_share_registry.pop("1101")
    state.save(world.listing)
    report = _sweeper(world).run()
    assert "1101.TW" in _symbols_in(world.bars, world.recent[0])
    assert report["warrant_step"]["expired_warrants"] == len(WARRANTS_EXPIRED)


# ---- 5. fail closed ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("case", ["missing", "unreadable", "stale"])
def test_an_unreadable_or_stale_listing_deletes_nothing_and_health_says_why(world, case):
    snap = _snapshot_store(world.tmp)
    if case == "missing":
        world.listing.unlink()
    elif case == "unreadable":
        world.listing.write_text("{not json", encoding="utf-8")
    else:
        _state(date_="2026-11-12").save(world.listing)  # older than the last trading day
    before = {d: world.bars.read_manifest(d) for d in world.bars.dates()}
    sweeper = _sweeper(world, snapshot=snap)
    report = sweeper.run()
    assert report["warrant_step"]["status"] == "blocked" and "listing_unavailable" in report["warrant_step"]["reason"]
    assert report["stores"]["daily_bars"]["deleted_rows"] == 0 and "listing_unavailable" in report["stores"]["daily_bars"]["blocked"]
    assert {d: world.bars.read_manifest(d) for d in world.bars.dates()} == before
    assert snap.snapshot_current_stats()["record_count"] == 40 + len(WARRANTS_EXPIRED) + 10
    health = sweeper.health()
    assert health["last_run_status"] == "completed" and health["stores"]["daily_bars"]["blocked"]


# ---- 6. atomic rewrite, kill, concurrent reader ----------------------------------------------------------------


def test_a_kill_in_the_middle_leaves_the_previous_complete_date_and_a_rerun_finishes(world):
    day = world.recent[3]
    before = world.bars.read_manifest(day)
    killed = RuntimeError("killed")
    for step in ("after_temp_write", "after_fsync", "after_lineage", "before_manifest_rename"):
        def fault(s, step=step):
            if s == step:
                raise killed
        bars = DailyBarsStore(world.root, fault=fault)
        with pytest.raises(RuntimeError):
            bars.remove_rows(day, lambda r: r["symbol"] in WARRANTS_EXPIRED)
        assert bars.read_manifest(day) == before
        assert bars.verify_day(day)["verified"] and bars.verify_day(day)["row_count"] == before["row_count"]
        assert DailyBarsReader(world.root).read_range([WARRANTS_EXPIRED[0]], day, day)[WARRANTS_EXPIRED[0]]
        bars.sweep_interrupted()  # residue of the killed writer
    assert world.bars.remove_rows(day, lambda r: r["symbol"] in WARRANTS_EXPIRED)["removed"] == len(WARRANTS_EXPIRED)
    assert world.bars.verify_day(day)["verified"]


def test_a_killed_whole_day_delete_leaves_no_partial_date_and_the_next_run_cleans_up(world):
    day = "2019-10-01"
    world.bars.write_day(day, [_row(f"{SHARES[0]}.TW", day, "run-x")], ingest_run_id="run-x", connector_id="c")

    def fault(step):
        if step == "after_manifest_unlink":
            raise RuntimeError("killed")
    with pytest.raises(RuntimeError):
        DailyBarsStore(world.root, fault=fault).delete_day(day)
    assert world.bars.read_manifest(day) is None  # a reader sees no date, never half a date
    _sweeper(world).run()  # orphan parts and lineage go on the next run
    assert not list(world.bars.bars_dir.glob(f"market=*/date={day}/*")) and not (world.bars.lineage_dir / f"date={day}.json").exists()


def test_a_reader_during_the_rewrite_sees_the_old_complete_date_then_the_new_one(world):
    day = world.recent[5]
    full = world.bars.read_manifest(day)["row_count"]
    reader = DailyBarsReader(world.root)
    seen = {}

    def fault(step):
        if step == "before_manifest_rename":
            seen["during"] = sum(len(v) for v in reader.read_range(_symbols_for(day), day, day).values())
        if step == "after_manifest_rename":
            seen["after"] = sum(len(v) for v in reader.read_range(_symbols_for(day), day, day).values())

    bars = DailyBarsStore(world.root, fault=fault)
    bars.remove_rows(day, lambda r: r["symbol"] in WARRANTS_EXPIRED)
    assert seen["during"] == full and seen["after"] == full - len(WARRANTS_EXPIRED)


def test_removing_rows_from_a_date_never_reads_a_mixture_under_concurrent_readers(world):
    day = world.recent[6]
    full = world.bars.read_manifest(day)["row_count"]
    reader = DailyBarsReader(world.root)
    counts, stop = set(), threading.Event()

    def read_loop():
        while not stop.is_set():
            counts.add(sum(len(v) for v in reader.read_range(_symbols_for(day), day, day).values()))
    t = threading.Thread(target=read_loop)
    t.start()
    try:
        world.bars.remove_rows(day, lambda r: r["symbol"] in WARRANTS_EXPIRED)
        time.sleep(0.05)
    finally:
        stop.set()
        t.join()
    assert counts <= {full, full - len(WARRANTS_EXPIRED)}


# ---- 7/8. cadence, alarm, dry run, share limit -----------------------------------------------------------------


def test_the_sweeper_runs_at_most_once_per_trading_day_and_not_on_a_weekend(world):
    s = _sweeper(world, mode="dry_run")
    first = s.run_if_due()
    assert first["ran"] is True
    assert s.run_if_due() == {"ran": False, "reason": "already_ran_today", "run_date": TODAY, "status": "dry_run"}
    assert _sweeper(world, today="2026-11-14").run_if_due()["reason"] == "not_a_trading_day"  # Saturday


def test_no_run_for_two_trading_days_raises_the_alarm_field(world):
    assert _sweeper(world).health()["alarm"] == "retention_never_ran"
    _sweeper(world, mode="dry_run", today="2026-11-16").run()  # Monday
    assert _sweeper(world, today="2026-11-17").health()["alarm"] is None  # 1 trading day
    h = _sweeper(world, today="2026-11-18").health()  # Wednesday: 2 trading days
    assert h["alarm"] == "retention_not_run_for_2_trading_days" and h["days_since_last_run"] == 2
    assert h["last_run_date"] == "2026-11-16" and h["stores"]["daily_bars"] and h["last_run_at"]
    assert "retention_not_run_for_4_trading_days" == _sweeper(world, today="2026-11-20").health()["alarm"]


def test_a_real_run_refuses_to_delete_more_than_the_stated_share_without_the_override(world):
    # a listing that expires 38 of 108 symbols a day (35 %) is far over the 20 % limit
    _state(expired=WARRANTS_EXPIRED + WARRANTS_LISTED[:30]).save(world.listing)
    before = {d: world.bars.read_manifest(d) for d in world.bars.dates()}
    s = _sweeper(world)
    report = s.run()
    daily = report["stores"]["daily_bars"]
    assert report["max_delete_share"] == 0.20
    assert daily["delete_share"] > 0.20 and "over the stated limit" in daily["refused"]
    assert report["status"] == "partial"
    assert {d: world.bars.read_manifest(d) for d in world.bars.dates()} == before
    over = _sweeper(world, extra_env={ret.ALLOW_LARGE_ENV: "1"}).run()
    assert over["large_delete_override"] is True
    assert "refused" not in over["stores"]["daily_bars"] and over["stores"]["daily_bars"]["deleted_rows"] > 0


def test_a_small_share_is_not_refused(world):
    # 8 expired of 108 symbols a day is 7 %; the six old days add rows too but stay far below the limit
    report = _sweeper(world).run()
    assert "refused" not in report["stores"]["daily_bars"] and report["status"] == "completed"


# ---- 10. the only store is one replaced report file -----------------------------------------------------------


def test_the_report_is_one_replaced_file_within_its_stated_bound(world):
    s = _sweeper(world, mode="dry_run")
    s.run()
    first_inode = world.report.stat().st_ino
    _sweeper(world, mode="dry_run", today="2026-11-18").run()
    files = sorted(p.name for p in world.tmp.iterdir() if p.name.startswith("retention-"))
    assert files == [ret.REPORT_FILENAME]  # no history, no temp file left
    size = world.report.stat().st_size
    assert size <= ret.REPORT_MAX_BYTES
    assert len(world.report.read_text().splitlines()) == 1
    MEASURED["report_bytes_500_days"] = size
    assert first_inode is not None


def test_an_oversized_report_is_refused_not_written(world, monkeypatch):
    monkeypatch.setattr(ret, "REPORT_MAX_BYTES", 100)
    report = _sweeper(world, mode="dry_run").run()
    assert report["status"] == "failed" and "report_not_written" in report["reason"]
    assert not world.report.exists()  # nothing half written, no temp file


# ---- controller cadence and health payload ---------------------------------------------------------------------


def test_the_controller_calls_the_sweeper_once_per_day_and_a_failure_never_fails_the_tick(monkeypatch):
    from services.source_ingestion import controller_worker as cw

    calls = []
    monkeypatch.setattr(cw, "_request_json", lambda url, **kw: calls.append(url) or {"ran": True, "status": "completed", "mode": "dry_run"})
    cw._RETENTION_LAST_DAY.clear()
    a = cw.run_retention_sweep(api_url="http://x", controller_token="t", today="2026-11-17")
    b = cw.run_retention_sweep(api_url="http://x", controller_token="t", today="2026-11-17")
    c = cw.run_retention_sweep(api_url="http://x", controller_token="t", today="2026-11-18")
    assert (a["ran"], b["called"], c["called"]) == (True, False, True) and len(calls) == 2
    assert calls[0].endswith("/api/source-ingest/retention/run")

    def boom(url, **kw):
        raise cw.ControllerTickError("controller", "HTTPError: 503")
    monkeypatch.setattr(cw, "_request_json", boom)
    cw._RETENTION_LAST_DAY.clear()
    out = cw.run_retention_sweep(api_url="http://x", controller_token="t", today="2026-11-19")
    assert out["called"] is True and out["ok"] is False and "503" in out["reason"]


def test_the_source_ingest_health_payload_carries_the_retention_fields(world, monkeypatch):
    # The router builds its own sweeper on the real Taipei date, and run_if_due skips weekends: pin a trading day.
    monkeypatch.setattr(ret, "_taipei_today", lambda: TODAY)
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from services.source_ingestion.routers.observability import create_observability_router

    class Empty:
        def list(self, **kw):
            return []

    runtime = SimpleNamespace(
        source_health_store=Empty(), market_data_storage_writer=SimpleNamespace(daily_bars_store=world.bars),
        DATA_DIR=world.tmp, hosted_listing=SimpleNamespace(state_path=world.listing),
        latest_market_snapshot_store=None, MARKET_DATA_STORAGE_ROOT=world.root,
        _require_controller_authorization=lambda authorization, operation: None
        if authorization == "Bearer ok" else (_ for _ in ()).throw(PermissionError("auth")),
    )
    runtime.market_data_storage_writer.daily_bars_store = world.bars
    world.bars.health = lambda: {}
    app = FastAPI()
    app.include_router(create_observability_router(runtime))
    client = TestClient(app, raise_server_exceptions=False)
    assert client.post("/api/source-ingest/retention/run").status_code == 500  # no authorization
    body = client.get("/api/source-ingest/health").json()["retention"]
    assert body["alarm"] == "retention_never_ran" and body["mode"] == "dry_run"
    ran = client.post("/api/source-ingest/retention/run", headers={"Authorization": "Bearer ok"}).json()
    assert ran["mode"] == "dry_run"
    after = client.get("/api/source-ingest/retention").json()
    assert after["last_run_date"] and after["stores"]["daily_bars"] is not None and "alarm" in after


# ---- 9. hosted shape bounds (RETENTION_SHAPED=1) ---------------------------------------------------------------


@pytest.mark.skipif(not os.environ.get("RETENTION_SHAPED"), reason="hosted shape run: set RETENTION_SHAPED=1")
def test_hosted_shape_sweep_of_300_expired_warrants_is_bounded_and_never_blocks_snapshot_io(tmp_path):
    days = int(os.environ.get("RETENTION_SHAPED_DAYS", "500"))
    listed_warrants, shares, expiring = 20200, 2300, 300
    state = ListingState(last_success_date=LAST_LISTING)
    codes = {"share": [f"{1000 + i}" for i in range(shares)], "warrant": [f"{30000 + i:06d}" for i in range(listed_warrants)],
             "expiring": [f"{900000 + i}" for i in range(expiring)]}

    def put(sym, warrant, last):
        state.allowlist[sym] = {"venue": "TWSE", "category": "w" if warrant else "s", "cfi": "RWSCCA" if warrant else "ESVUFR",
                                "is_warrant": warrant, "first_seen": "2025-01-01", "last_seen": last}
    for s in codes["share"]:
        put(s, False, LAST_LISTING)
        state.ordinary_share_registry[s] = {"venue": "TWSE", "first_seen": "2019-01-01"}
    for s in codes["warrant"]:
        put(s, True, LAST_LISTING)
    for s in codes["expiring"]:
        put(s, True, "2026-11-10")
    # RETENTION_SHAPED_ROOT: a persistent directory so the 500 day seed (minutes) and the sweep run in separate bounded
    # batches; days already stored are not rewritten. RETENTION_SEED_ONLY=1 stops after seeding.
    work = Path(os.environ["RETENTION_SHAPED_ROOT"]) if os.environ.get("RETENTION_SHAPED_ROOT") else tmp_path
    work.mkdir(parents=True, exist_ok=True)
    listing = work / "security-listing.jsonl"
    state.save(listing)
    root = work / "store"
    bars = DailyBarsStore(root)
    symbols = [f"{s}.TW" for s in codes["share"]] + codes["warrant"] + codes["expiring"]
    t0 = time.monotonic()
    have = set(bars.dates())
    for day in _weekdays("2026-11-13", days):
        if day in have:
            continue
        run = f"run-{day}"
        bars.write_day(day, [_row(s, day, run) for s in symbols], ingest_run_id=run, connector_id="c")
    if os.environ.get("RETENTION_SEED_ONLY"):
        pytest.skip("seed only")
    MEASURED["seed_seconds"] = round(time.monotonic() - t0, 1)
    snap = _hosted_snapshot(tmp_path, codes)  # always fresh: the snapshot store is small (about 10,700 records)
    before_bytes = sum(bars.read_manifest(d)["bytes"] for d in bars.dates())
    before_lineage = sum(bars._lineage_size(d) for d in bars.lineage_dates())
    pin = tmp_path / "pins.json"
    pin.write_text("{}")
    big = {ret.MODE_ENV: "delete", ret.ALLOW_LARGE_ENV: "1"}
    sweeper = RetentionSweeper(daily_bars_store=bars, report_path=tmp_path / ret.REPORT_FILENAME, listing_state_path=listing,
                               snapshot_store=snap, pin_source=PinSource([pin]), keyed_root=root, environ=big, today=lambda: TODAY)
    dry = RetentionSweeper(daily_bars_store=bars, report_path=tmp_path / "dry.jsonl", listing_state_path=listing,
                           snapshot_store=snap, pin_source=PinSource([pin]), keyed_root=root,
                           environ={ret.MODE_ENV: "dry_run"}, today=lambda: TODAY).run()
    MEASURED["dry_run"] = {k: dry["stores"][k] for k in ("daily_bars", "lineage", "snapshot_current")} | {"duration_seconds": dry["duration_seconds"]}
    read_ms, write_ms, stop = [], [], threading.Event()
    read_at, write_at = [], []
    store_snap = snap
    windows: dict[str, list[float]] = {}
    original_apply = sweeper._apply_snapshot

    def timed_apply(plan, stores):
        windows["snapshot_delete_start"] = [time.monotonic()]
        original_apply(plan, stores)
        windows["snapshot_delete_end"] = [time.monotonic()]
    sweeper._apply_snapshot = timed_apply
    # Lock hold per delete transaction, measured with no other traffic: the longest a snapshot writer can wait for
    # the sweep (60 listed warrants' records, so the bars and the real run below are unaffected).
    batch_ms: list[float] = []
    victims = [f"{c}.TWSE" for c in codes["warrant"][:60]]
    for start in range(0, len(victims), ret.SNAPSHOT_BATCH):
        t = time.monotonic()
        snap.delete_symbols(victims[start:start + ret.SNAPSHOT_BATCH], reason="expired")
        batch_ms.append((time.monotonic() - t) * 1000)
    def reader():
        keys = [f"{s}.TWSE" for s in codes["share"][:50]]
        while not stop.is_set():
            t = time.monotonic()
            for k in keys[:10]:
                store_snap.get(k)
            read_ms.append((time.monotonic() - t) * 1000)
            read_at.append(t)

    # Writer probe: one current record replaced every 20 ms. Its latency is the wait for the snapshot writer lock plus a
    # one row write, so it shows exactly what the sweep adds to a collector batch's wait (the batch's own encoding and
    # 500 row write cost the same with or without a sweep, see ``baseline``).
    key0, row0 = next(iter(snap._backend.iter_records()))

    def writer():
        n = 0
        while not stop.is_set():
            t = time.monotonic()
            try:
                snap._backend.apply({key0: (dbs._sha([row0[0], n]), row0[1], row0[2])})
            except Exception:  # noqa: BLE001 - a retryable busy counts as a measured wait
                pass
            write_ms.append((time.monotonic() - t) * 1000)
            write_at.append(t)
            n += 1
            time.sleep(0.02)
    threads = [threading.Thread(target=reader), threading.Thread(target=writer)]
    for th in threads:
        th.start()
    time.sleep(float(os.environ.get("RETENTION_BASELINE_SECONDS", "6")))  # baseline: same load, no sweep
    base_r, base_w = len(read_ms), len(write_ms)
    swept_from = time.monotonic()
    real = sweeper.run()
    stop.set()
    for th in threads:
        th.join()
    s0, s1 = windows["snapshot_delete_start"][0], windows["snapshot_delete_end"][0]
    in_win = lambda ts, ms: [m for t, m in zip(ts, ms) if t + m / 1000 >= s0 and t <= s1]
    snap_r, snap_w = in_win(read_at, read_ms), in_win(write_at, write_ms)
    MEASURED["snapshot_delete_batches"] = {"count": len(batch_ms), "max_ms": round(max(batch_ms), 1), "symbols_per_batch": ret.SNAPSHOT_BATCH}
    MEASURED["snapshot_delete_window_seconds"] = round(s1 - s0, 3)
    MEASURED["baseline"] = {"reader_max_ms": round(max(read_ms[:base_r]), 1), "writer_max_ms": round(max(write_ms[:base_w]), 1),
                            "reader_samples": base_r, "writer_samples": base_w}
    MEASURED["during_snapshot_delete"] = {"reader_max_ms": round(max(snap_r, default=0), 1), "writer_max_ms": round(max(snap_w, default=0), 1),
                                          "reader_samples": len(snap_r), "writer_samples": len(snap_w)}
    MEASURED["reader_over_100ms_during_sweep"] = sum(1 for m in read_ms[base_r:] if m > 100)
    MEASURED["during_whole_sweep"] = {"reader_max_ms": round(max(read_ms[base_r:], default=0), 1), "writer_max_ms": round(max(write_ms[base_w:], default=0), 1),
                                      "sweep_seconds": round(time.monotonic() - swept_from, 1)}
    after_bytes = sum(bars.read_manifest(d)["bytes"] for d in bars.dates())
    left = bars.symbol_stats()
    warrant_rows = sum(c for s, (c, _a, _b) in left.items() if s.isdigit() and len(s) == 6)
    MEASURED["real_run"] = {"status": real["status"], "duration_seconds": real["duration_seconds"], "days": days,
                            "deleted_rows": real["stores"]["daily_bars"]["deleted_rows"], "deleted_bytes": real["stores"]["daily_bars"]["deleted_bytes"],
                            "lineage_bytes": before_lineage, "bytes_before": before_bytes, "bytes_after": after_bytes,
                            "snapshot_deleted_symbols": real["stores"]["snapshot_current"]["deleted_symbols"],
                            "reader_p100_ms": round(max(read_ms), 1), "writer_p100_ms": round(max(write_ms), 1),
                            "reader_samples": len(read_ms), "writer_samples": len(write_ms),
                            "warrant_rows_after": warrant_rows, "warrant_rows_bound": listed_warrants * days,
                            "report_bytes": real["report_bytes"]}
    out = os.environ.get("RETENTION_EVIDENCE_OUT")
    if out:
        Path(out).write_text(json.dumps(MEASURED, indent=2, sort_keys=True), encoding="utf-8")
    assert real["status"] == "completed", real["reason"]
    assert real["stores"]["snapshot_current"]["deleted_symbols"] == expiring
    assert not [s for s in left if s in codes["expiring"]]
    assert warrant_rows <= listed_warrants * days
    # The sweep's snapshot deletes are the only part that takes the snapshot writer lock, in transactions of at most
    # SNAPSHOT_BATCH symbols. The latencies above are recorded as evidence only; the bound is structural and is
    # asserted by test_snapshot_delete_uses_bounded_transactions_and_never_blocks_readers (no assertion on elapsed time).
    assert real["stores"]["snapshot_current"]["deleted_symbols"] == expiring
    assert real["report_bytes"] <= ret.REPORT_MAX_BYTES


def test_snapshot_delete_uses_bounded_transactions_and_never_blocks_readers(tmp_path):
    """Structural form of the hosted bound: every sweep delete is its own transaction of at most SNAPSHOT_BATCH symbols
    (the longest a snapshot writer waits), and a reader is served while a delete transaction is still open."""
    import contextlib

    n_expired = 2 * ret.SNAPSHOT_BATCH + 5
    expired = [f"05{i:04d}" for i in range(n_expired)]
    snap = _snapshot_store(tmp_path, n_shares=5, warrants=expired, listed=[])
    pin = tmp_path / "pins.json"
    pin.write_text("{}")
    root = tmp_path / "store"
    sweeper = RetentionSweeper(daily_bars_store=DailyBarsStore(root), report_path=tmp_path / ret.REPORT_FILENAME,
                               listing_state_path=tmp_path / "security-listing.jsonl", snapshot_store=snap,
                               pin_source=PinSource([pin]), keyed_root=root, environ={ret.MODE_ENV: "delete"},
                               today=lambda: TODAY)
    backend = snap._backend
    original_transaction = backend.transaction
    transactions: list[set[str]] = []
    in_txn, release = threading.Event(), threading.Event()

    @contextlib.contextmanager
    def recording_transaction():
        symbols: set[str] = set()
        transactions.append(symbols)
        with original_transaction() as tx:
            original_delete = tx.delete

            def delete(key):
                symbols.add(key[0])
                if len(transactions) == 1 and not in_txn.is_set():
                    in_txn.set()
                    release.wait(30)  # the delete transaction stays open; not asserted, failing to release fails the test
                return original_delete(key)

            tx.delete = delete
            yield tx

    backend.transaction = recording_transaction
    plan = {"expired_symbols": [f"{s}.TWSE" for s in expired], "records": n_expired, "bytes": 0}
    stores: dict = {"snapshot_current": {}}
    worker = threading.Thread(target=sweeper._apply_snapshot, args=(plan, stores))
    worker.start()
    try:
        assert in_txn.wait(30)
        # Event proof: the first delete transaction is open (writer lock held) and a reader is still served.
        assert snap.get(f"{SHARES[0]}.TWSE") is not None
        assert snap.get(f"{expired[0]}.TWSE") is not None  # the uncommitted delete is not visible
        assert not release.is_set() and worker.is_alive()
    finally:
        release.set()
        worker.join(30)
    assert not worker.is_alive()
    assert len(transactions) == -(-n_expired // ret.SNAPSHOT_BATCH)
    assert max(len(symbols) for symbols in transactions) <= ret.SNAPSHOT_BATCH
    assert stores["snapshot_current"]["deleted_symbols"] == n_expired


def _hosted_snapshot(tmp_path, codes):
    from services.source_ingestion.requirement_state import LatestMarketSnapshotStore
    from services.source_ingestion.tests.test_snapshot_current_record_store import _record

    store = LatestMarketSnapshotStore(tmp_path / "snap.jsonl", store_mode="sqlite", export_min_interval_seconds=10**9)
    store._last_export_monotonic = time.monotonic()
    syms = codes["share"] + codes["warrant"][:8000] + codes["expiring"]
    for start in range(0, len(syms), 500):
        recs = []
        for i, s in enumerate(syms[start:start + 500], start=start):
            r = _record(i, 3)
            r.metadata["normalized_row"]["symbol"] = f"{s}.TWSE"
            r.content_ref = f"ref-{s}"
            recs.append(r)
        store.append_normalized_records(recs, ingest_run_id=f"seed-{start}", observed_at="2026-11-17T10:00:00Z")
    return store


def test_the_sliced_rewrite_produces_the_same_digest_and_a_readable_verified_date(world):
    rows = [_row(f"{1000 + i}", "2026-01-02", "r") for i in range(5001)]
    assert DailyBarsStore.day_digest(rows) == DailyBarsStore.day_digest(rows, yield_gil=True)
    day = world.recent[7]
    manifest = world.bars.read_manifest(day)
    assert world.bars._read_day_rows(manifest) == world.bars._read_day_rows_sliced(manifest)
    world.bars.remove_rows(day, lambda r: r["symbol"] in WARRANTS_EXPIRED)
    assert world.bars.verify_day(day)["verified"]
    assert world.bars.read_manifest(day)["content_digest"] == DailyBarsStore.day_digest(
        world.bars._read_day_rows(world.bars.read_manifest(day)).values())


# ---- 10. the compose wiring (SOURCE-RETENTION-PINS-WIRED-20261224) ---------------------------------------------


def _compose_source_ingest() -> dict:
    yaml = pytest.importorskip("yaml")
    compose = yaml.safe_load((Path(__file__).resolve().parents[3] / "docker-compose.yml").read_text(encoding="utf-8"))
    return compose["services"]["source-ingest"]


def _compose_default(value: str) -> str:
    """``${NAME:-default}`` -> default."""
    return value[value.index(":-") + 2:-1] if value.startswith("${") else value


def test_compose_enforces_retention_and_mounts_the_evidence_read_only():
    service = _compose_source_ingest()
    env = service["environment"]
    assert env[ret.MODE_ENV] == "enforce"  # fixed, not overridable from the host
    assert env["SOURCE_INGEST_RECEIPT_RETENTION_DAYS"] == "30"
    assert ret.ALLOW_LARGE_ENV not in env
    volumes = service["volumes"]
    assert "runtime-data:/data/runtime:ro" in volumes
    assert "research-orchestrator-data:/data/research-orchestrator:ro" in volumes
    assert [v for v in volumes if not v.endswith(":ro")] == ["source-ingest-data:/data/source-ingest"]
    for entry in _compose_default(env["SOURCE_INGEST_PIN_EVIDENCE_PATHS"]).split(":"):
        assert entry.startswith(("!", "/data/runtime/", "/data/research-orchestrator/")), entry
        assert not entry.endswith((".lock", "research_runs.json")), entry


def _hosted_evidence(data: Path, dataset_end: str, paper_day: str) -> str:
    """The hosted evidence layout under ``data``; returns the compose pin paths re-rooted there."""
    gate = data / "research-orchestrator" / "alpha-replication"
    paper = data / "runtime" / "paper-performance"
    gate.mkdir(parents=True)
    (paper / "member-books").mkdir(parents=True)
    dataset_id = f"gmd-{dataset_end}-2bf5c0d835c4f9357e61e4479a5c232ecef98797"
    ref = f"daily_bars:{dataset_id}"
    row = {"dataset_id": dataset_id, "source_dataset_refs": [ref]}
    (gate / "backtest_runs.json").write_text(json.dumps({"bt-1": row}))
    (gate / "replication_admissions.jsonl").write_text(json.dumps(row) + "\n")
    (gate / "alpha_replication_queue.jsonl").write_text(json.dumps(row) + "\n")
    (gate / "alpha_revalidation_loop_records.json").write_text(json.dumps({"records": [row]}))
    (gate / "research_runs.json").write_text("not scanned")
    source_ref = f"daily_bars:{paper_day}:tw-official:twse_daily_quotes:TWSE:2330:h1"  # member book open source
    (paper / "paper-account-a.json").write_text(json.dumps({
        "schema_version": "paper_performance_ledger.v1", "turnover_by_session": {paper_day: 1.0}}))
    (paper / "rb-a-0123456789ab.json").write_text(json.dumps({"source_dataset_refs": [ref]}))
    (paper / "rb-a-0123456789ab.json.lock").write_text("not json")
    (paper / "rb-a-0123456789ab.json.lifecycle-outbox.json").write_text("not scanned")
    (paper / "member-books" / "book.json").write_text(json.dumps({
        "schema_version": "member_virtual_books.v1",
        "books": {"k": {"observations": [{"event_time": f"{paper_day}T05:30:00Z", "source_ref": source_ref}]}}}))
    configured = _compose_default(_compose_source_ingest()["environment"]["SOURCE_INGEST_PIN_EVIDENCE_PATHS"])
    return configured.replace("/data/", f"{data}/")


def test_the_daily_run_on_hosted_row_shapes_reports_would_delete_counts_per_store(world):
    dataset_end, paper_day = world.recent[-100], world.recent[-50]
    paths = _hosted_evidence(world.tmp / "data", dataset_end, paper_day)
    community = keyed_dataset_store(world.root, "tw_community_daily")  # 180 days
    record = lambda day: {"symbol": "2330", "trade_date": day, "platform": "ptt", "metadata": {}}
    community.write_records([record(d) for d in ("2026-01-02", "2026-01-03", *_weekdays("2026-11-12", 10))], ingest_run_id="r")
    snap = _snapshot_store(world.tmp)
    before = {d: world.bars.read_manifest(d) for d in world.bars.dates()}
    pins = PinSource(paths.split(":"), run_files_root=world.root)

    report = _sweeper(world, mode="dry_run", pins=pins, snapshot=snap).run()

    assert report["status"] == "dry_run" and report["mode"] == "dry_run", report["reason"]
    assert report["pins"]["files_read"] == 7 and report["pins"]["pinned_datasets"] == 1
    stores = report["stores"]
    # days up to the dataset end day and the paper session stay; the other 98 later days lose 8 expired warrants
    assert stores["daily_bars"]["would_delete_rows"] == 98 * len(WARRANTS_EXPIRED)
    assert stores["daily_bars"]["pinned_dates_kept"] == len([d for d in before if d <= dataset_end]) + 1
    assert stores["snapshot_current"]["would_delete_rows"] == len(WARRANTS_EXPIRED)
    # 01-02 is a stored trade day of the gate dataset (kept); 01-03, a Saturday, is in no reference
    assert stores["keyed"]["would_delete_partitions"] == 1 and stores["keyed"]["pinned_dates_kept"] == 1
    assert stores["lineage"]["would_delete_partitions"] == 0
    assert all(s["deleted_rows"] == 0 and s["deleted_partitions"] == 0 for s in stores.values())
    assert {d: world.bars.read_manifest(d) for d in world.bars.dates()} == before
    assert {"2026-01-02", "2026-01-03"} <= set(community.partitions())
    assert snap.snapshot_current_stats()["record_count"] == 40 + len(WARRANTS_EXPIRED) + 10

    mode = _compose_source_ingest()["environment"][ret.MODE_ENV]
    sweeper = _sweeper(world, mode=mode, pins=pins, snapshot=snap)
    applied = sweeper.run()
    assert applied["mode"] == "enforce" and applied["status"] == "completed", applied["reason"]
    assert sweeper.health()["pins_resolved"] is True
    assert applied["stores"]["keyed"]["deleted_partitions"] == 1
    assert set(community.partitions()) == {"2026-01-02", *_weekdays("2026-11-12", 10)}
    assert applied["stores"]["daily_bars"]["deleted_rows"] == stores["daily_bars"]["would_delete_rows"]
    assert all(world.bars.read_manifest(d) == before[d] for d in pins.trade_dates())


# ---- 11. receipt retention bounds what a start loads (SOURCE-INGEST-COLD-START-WARMUP-RESIDUAL-20261225) --------


def _schedule_journal(path: Path, *, old: int, recent: int = 5) -> None:
    """``old`` receipts from 2026-01 and ``recent`` from 2026-11, each with its completed run."""
    stamps = [f"2026-01-01T{i // 60:02d}:{i % 60:02d}:00+00:00" for i in range(old)]
    stamps += [f"2026-11-16T00:{i:02d}:00+00:00" for i in range(recent)]
    with path.open("w") as handle:
        for index, stamp in enumerate(stamps):
            run_id = f"ingest-{index:06d}"
            run = IngestRun(ingest_run_id=run_id, connector_id="connector-a", source_type="market",
                            trigger_type="schedule", trace_id=run_id, started_at=stamp)
            for status in (IngestRunStatus.FETCHING, IngestRunStatus.NORMALIZING,
                           IngestRunStatus.INDEXING, IngestRunStatus.COMPLETED):
                run.transition(status)
            receipt = IngestReceipt(
                ingest_run_id=run_id, connector_id="connector-a", status="completed", trigger_type="schedule",
                trace_id=run_id, started_at=stamp, finished_at=stamp, raw_count=1, normalized_count=1,
                rejected_count=0, watermark=None, source_timestamp=None, created_at=stamp)
            for record_type, payload in (("ingest_run", run.to_dict()), ("ingest_receipt", receipt.to_dict())):
                handle.write(json.dumps({"record_type": record_type, "record_id": run_id, "payload": payload},
                                        sort_keys=True, separators=(",", ":")) + "\n")


def test_unreadable_gate_blocks_both_compose_retention_paths(tmp_path, monkeypatch):
    env = _compose_source_ingest()["environment"]
    paths = _hosted_evidence(tmp_path / "data", "2026-11-13", "2026-11-12")
    pins = PinSource(paths.split(":"), run_files_root=tmp_path)
    gate = tmp_path / "data/research-orchestrator/alpha-replication/replication_admissions.jsonl"

    def denied(path, mode):
        if path == gate:
            raise PermissionError("unreadable gate")
        return open(path, mode)

    monkeypatch.setattr("services.source_ingestion.pin_source.open", denied, raising=False)
    report = RetentionSweeper(daily_bars_store=DailyBarsStore(tmp_path), pin_source=pins,
                              environ=env, report_path=tmp_path / ret.REPORT_FILENAME, today=lambda: TODAY).run()
    assert report["status"] == "blocked" and "unreadable gate" in report["reason"]
    assert all(store["deleted_bytes"] == 0 for store in report["stores"].values())

    path = tmp_path / "ingest_schedule.jsonl"
    _schedule_journal(path, old=2)
    before = path.read_bytes()
    monkeypatch.setenv("SOURCE_INGEST_RECEIPT_RETENTION_DAYS", env["SOURCE_INGEST_RECEIPT_RETENTION_DAYS"])
    store = JsonlIngestScheduleStore(path, pinned_run_ids=pins.run_ids)
    assert store.retention_days == 30
    state = store.journal_stats()["receipt_pin_source"]
    assert state["retention_dropped_nothing"] and "unreadable gate" in state["reason"]
    assert path.read_bytes() == before


@pytest.mark.parametrize("old", [20, 200])
def test_configured_retention_loads_the_same_receipts_however_long_the_history(tmp_path, old):
    path = tmp_path / "ingest_schedule.jsonl"
    _schedule_journal(path, old=old)
    store = JsonlIngestScheduleStore(path, retention_days=0)  # opening with a window would use the real clock
    store.retention_days = 30
    store.enforce_retention(now=datetime(2026, 11, 17, tzinfo=timezone.utc))
    reopened = JsonlIngestScheduleStore(path, retention_days=0)
    assert [r.ingest_run_id for r in reopened.list_receipts()] == [f"ingest-{old + i:06d}" for i in range(5)]
    assert len(reopened.list_runs()) == old + 5  # run rows never expire and still grow with history


@pytest.mark.parametrize("old", [20, 200])
def test_retention_days_zero_keeps_every_receipt(tmp_path, old):
    path = tmp_path / "ingest_schedule.jsonl"
    _schedule_journal(path, old=old)
    before = path.read_bytes()
    assert len(JsonlIngestScheduleStore(path, retention_days=0).list_receipts()) == old + 5
    assert path.read_bytes() == before
