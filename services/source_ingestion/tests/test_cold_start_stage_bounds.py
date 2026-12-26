"""Cold-start stages whose cost grew with stored data stay bounded (SOURCE-INGEST-COLD-START-BOUNDED-20261130).

Hosted runs the run-file daily price reader, so the pre-/readyz instrument authority warm-up read every
``normalized/tw_price_daily/date=*`` run file the daily-bars manifests do not cover, once per process: the per-file
cache lived only in memory, so each container start re-read the whole store and a day of new data made every later
start longer.  A persisted per-date summary now answers unchanged date directories; only directories that gained or
changed files are read.  Counters only, no wall-clock bound.
"""
from __future__ import annotations

import json
import threading
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from services.source_ingestion import runtime as rt
from services.source_ingestion import scheduler as sched
from services.source_ingestion.main import create_app
from services.source_ingestion.tests.test_schedule_store_load_bound import write_journal

FILES_PER_DATE = 2
# Resolved lazily so this module also runs (and fails on behaviour, not on import) against the code before the repair.
_register = getattr(rt, "register_instrument_authority_summary", lambda root, path: None)
_SCHEMA = getattr(rt, "_INSTRUMENT_AUTHORITY_SUMMARY_SCHEMA", "source_ingest_instrument_authority_summary.v1")
_SCAN = getattr(rt, "_INSTRUMENT_AUTHORITY_SCAN_COUNTER", None)


def _write_date(root: Path, day: int, *, symbols: int = 5) -> None:
    date_dir = root / "normalized" / "tw_price_daily" / f"date=2026-10-{day:02d}"
    date_dir.mkdir(parents=True, exist_ok=True)
    for run in range(FILES_PER_DATE):
        with (date_dir / f"ingest-{day:02d}-{run}.jsonl").open("w", encoding="utf-8") as handle:
            for s in range(symbols):
                code = 1000 + day * 10 + s
                row = {"symbol_canonical": f"{code}.TWSE", "date": f"2026-10-{day:02d}"}
                handle.write(json.dumps({"metadata": {"normalized_row": row}}) + "\n")


def _build(root: Path, dates: int, *, first: int = 1) -> None:
    for day in range(first, first + dates):
        _write_date(root, day)


def _new_process() -> None:
    """Forget every in-memory authority cache, as a container restart does; the persisted summary stays on disk."""
    rt._INSTRUMENT_AUTHORITY_FILE_CACHE.clear()
    rt._INSTRUMENT_AUTHORITY_ROOT_CACHE.clear()
    rt._INSTRUMENT_AUTHORITY_MANIFEST_COVERAGE.clear()
    getattr(rt, "_INSTRUMENT_AUTHORITY_SUMMARIES", {}).clear()


@pytest.fixture
def authority(tmp_path, monkeypatch):
    monkeypatch.delenv("PANTHEON_DAILY_PRICE_READER", raising=False)  # hosted: run_files
    root = tmp_path / "market_data_store"
    summary_path = tmp_path / "instrument_authority_summary.json"
    _register(root, summary_path)
    _new_process()

    def cold_start() -> tuple[dict, dict]:
        _new_process()
        if _SCAN is None:  # before the repair: count opened run files directly
            opened = {"files": 0}
            original = rt._scan_run_file_symbols

            def counting(path):
                opened["files"] += 1
                return original(path)

            monkeypatch.setattr(rt, "_scan_run_file_symbols", counting)
            result = rt._cached_stored_instrument_authority(root)
            monkeypatch.setattr(rt, "_scan_run_file_symbols", original)
            return result, {"files_read": opened["files"], "summary": "absent"}
        result = rt._cached_stored_instrument_authority(root)
        return result, dict(rt._INSTRUMENT_AUTHORITY_LAST_STATS[str(root)])

    yield root, summary_path, cold_start
    _register(root, None)
    _new_process()


def _full_read(root: Path) -> dict:
    paths = getattr(rt, "_INSTRUMENT_AUTHORITY_SUMMARY_PATHS", {})
    path = paths.pop(str(root), None)
    try:
        _new_process()
        return rt._cached_stored_instrument_authority(root)
    finally:
        if path is not None:
            paths[str(root)] = path
        _new_process()


def test_doubled_store_does_not_double_cold_start_reads(authority):
    root, _, cold_start = authority
    reads = {}
    for dates in (8, 16):
        _build(root, dates)  # the store at this size, already summarized by the previous start
        cold_start()
        _write_date(root, 40 + dates)  # one more day of data lands while the service runs
        result, stats = cold_start()
        assert result == _full_read(root)  # same readback answer as a full read
        reads[dates] = stats["files_read"]
    # The store doubled; the next cold start still reads only the new day's files, not the whole store
    # (before the repair: {8: 18, 16: 36}, every run file on every start).
    assert reads == {8: FILES_PER_DATE, 16: FILES_PER_DATE}

    _, stats = cold_start()  # nothing changed since the last write
    assert stats["files_read"] == 0 and stats["bytes_read"] == 0


def test_changed_or_removed_date_is_read_again(authority):
    root, _, cold_start = authority
    _build(root, 4)
    cold_start()
    changed = root / "normalized" / "tw_price_daily" / "date=2026-10-02" / "ingest-02-0.jsonl"
    with changed.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"metadata": {"normalized_row": {"symbol_canonical": "9999.TPEX"}}}) + "\n")
    for f in (root / "normalized" / "tw_price_daily" / "date=2026-10-03").iterdir():
        f.unlink()
    (root / "normalized" / "tw_price_daily" / "date=2026-10-03").rmdir()
    result, stats = cold_start()
    assert stats["files_read"] == FILES_PER_DATE  # only the changed date directory
    assert result == _full_read(root)
    assert result["9999"] == ("9999.TPEX",)
    assert "1030" not in result  # symbols of the removed date are gone, as in a full read
    _, stats = cold_start()
    assert stats["files_read"] == 0


@pytest.mark.parametrize(
    "content, reason",
    [
        (None, "missing"),
        (b"{not json", "corrupt:JSONDecodeError"),
        (json.dumps({"schema_version": "other"}).encode(), "corrupt:schema_version"),
        (json.dumps({"schema_version": _SCHEMA, "root": "/elsewhere",
                     "symbols": [], "dates": {}}).encode(), "corrupt:root"),
        (("symbols", [10_000]), "corrupt:symbols"),
        (("symbols", [-1]), "corrupt:symbols"),
        (("symbols", [0.5]), "corrupt:symbols"),
        (("symbols", [True]), "corrupt:symbols"),
        (("symbols", [float("inf")]), "corrupt:symbols"),
        (("symbols", "0"), "corrupt:symbols"),
        (("files", [["ingest-x.jsonl", -1, 0, 0]]), "corrupt:files"),
        (("files", [["ingest-x.jsonl", 1, 0.5, 0]]), "corrupt:files"),
        (("files", [["ingest-x.jsonl", 1, float("inf"), 0]]), "corrupt:files"),
        (("files", [[7, 1, 0, 0]]), "corrupt:files"),
        (("entry", []), "corrupt:dates"),
    ],
)
def test_corrupt_or_missing_summary_falls_back_to_full_read_and_logs_why(authority, capsys, content, reason):
    root, summary_path, cold_start = authority
    _build(root, 3)
    if isinstance(content, tuple):
        # Corrupt the first date's entry of a valid summary; negative/fractional/bool/infinite indices used to be
        # coerced through int() and silently drop that date's tickers (or raise OverflowError past the fallback).
        field, value = content
        cold_start()
        doc = json.loads(summary_path.read_text())
        if field == "entry":
            doc["dates"]["date=2026-10-01"] = value
        else:
            doc["dates"]["date=2026-10-01"][field] = value
        content = json.dumps(doc).encode()  # allow_nan: float("inf") is written as Infinity
    if content is None:
        summary_path.unlink(missing_ok=True)
    else:
        summary_path.write_bytes(content)
    capsys.readouterr()
    result, stats = cold_start()
    assert stats["files_read"] == 3 * FILES_PER_DATE  # the full read
    assert stats["summary"] == reason
    assert result == _full_read(root)
    logged = [json.loads(line) for line in capsys.readouterr().err.splitlines() if line.startswith("{")]
    fallback = [e for e in logged if e.get("event") == "source_ingest_summary_fallback"]
    assert fallback and fallback[0]["reason"] == reason and fallback[0]["action"] == "full_read"
    # The full read rewrote a valid summary, so the next cold start reads nothing.
    _, stats = cold_start()
    assert stats["summary"] == "loaded" and stats["files_read"] == 0


def test_corrupt_summary_keeps_controller_warm_up_and_readiness(tmp_path, monkeypatch, capsys):
    data = tmp_path / "data"
    _build(data / "market_data_store", 2)
    summary_path = data / "instrument_authority_summary.json"
    summary_path.write_text(
        json.dumps({"schema_version": _SCHEMA, "root": str(data / "market_data_store"), "symbols": ["1001.TW"],
                    "dates": {"date=2026-10-01": {"files": [], "symbols": [float("inf")]}}})
    )
    monkeypatch.setenv("SOURCE_INGEST_DATA_DIR", str(data))
    monkeypatch.delenv("PANTHEON_DAILY_PRICE_READER", raising=False)
    monkeypatch.delenv("SOURCE_INGEST_INSTRUMENT_AUTHORITY_SUMMARY_PATH", raising=False)
    _new_process()
    capsys.readouterr()
    runtime = rt.SourceIngestionRuntime(data_dir=data)
    try:
        assert runtime.controller_readback_ready is True and runtime.controller_readback_warm_error is None
        lines = [json.loads(x) for x in capsys.readouterr().err.splitlines() if x.startswith("{")]
        authority_line = next(e for e in lines if e.get("stage") == "warm_instrument_authority")
        assert authority_line["summary"] == "corrupt:symbols"
        assert authority_line["files_read"] == 2 * FILES_PER_DATE
    finally:
        _register(runtime.MARKET_DATA_STORAGE_ROOT, None)
        runtime.snapshot_universe.stop_background_sweeps()
        _new_process()


def test_unwritable_summary_keeps_the_answer(authority, tmp_path):
    root, _, cold_start = authority
    _build(root, 2)
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")
    _register(root, blocker / "summary.json")  # read-only volume shape
    result, stats = cold_start()
    assert stats["summary_write_error"] is not None
    assert result == _full_read(root)


def test_warm_up_raises_readiness_only_after_it_completes_and_logs_each_stage(tmp_path, monkeypatch, capsys):
    data = tmp_path / "data"
    _build(data / "market_data_store", 3)
    monkeypatch.setenv("SOURCE_INGEST_DATA_DIR", str(data))
    monkeypatch.delenv("PANTHEON_DAILY_PRICE_READER", raising=False)
    monkeypatch.delenv("SOURCE_INGEST_INSTRUMENT_AUTHORITY_SUMMARY_PATH", raising=False)
    _new_process()
    seen: dict = {}

    class Watching(rt.SourceIngestionRuntime):
        def _dlq_readback_summary(self):  # runs inside the controller warm-up
            seen["ready_during"] = self.controller_readback_ready
            seen["reason_during"] = self._source_freshness_readiness().get("reason")
            return super()._dlq_readback_summary()

    capsys.readouterr()
    runtime = Watching(data_dir=data)
    try:
        assert seen == {"ready_during": False, "reason_during": "controller_readback_warming"}
        assert runtime.controller_readback_ready is True and runtime.controller_readback_warm_error is None
        lines = [json.loads(x) for x in capsys.readouterr().err.splitlines() if x.startswith("{")]
        stages = [e["stage"] for e in lines if e.get("event") == "source_ingest_startup_stage"]
        for name in ("schedule_store", "evidence_repository", "dlq_spill_load", "latest_market_snapshot_store",
                     "warm_snapshot_lookup", "warm_grouped_freshness", "warm_latest_record", "warm_dlq_summary",
                     "warm_instrument_authority", "warm_controller_readback"):
            assert name in stages
        assert stages.index("warm_instrument_authority") < stages.index("warm_controller_readback")
        totals = [e for e in lines if e.get("event") == "source_ingest_startup_total"]
        assert [t["scope"] for t in totals] == ["runtime"]
        assert lines.index(totals[0]) > max(
            i for i, e in enumerate(lines) if e.get("stage") == "warm_controller_readback"
        )
        assert set(totals[0]["stages_s"]) == set(stages)
        authority_line = next(e for e in lines if e.get("stage") == "warm_instrument_authority")
        assert authority_line["files_read"] == 3 * FILES_PER_DATE and authority_line["summary"] == "missing"
        assert (data / "instrument_authority_summary.json").is_file()
        assert TestClient(create_app(runtime)).get("/livez").status_code == 200
    finally:
        _register(runtime.MARKET_DATA_STORAGE_ROOT, None)
        runtime.snapshot_universe.stop_background_sweeps()
        _new_process()

# ----- static members stored under their venue key are not re-seeded (dominant hosted stage, 77 s of 125 s) -----
# The persona static members are bare codes (``2330``) and the store holds ``2330.TWSE``; ``store.get("2330")`` is
# None, so every sweep (startup warm-up and each hourly one) re-read thousands of run files per member.
def _static_universe(tmp_path, monkeypatch, *, stored: bool):
    from services.source_ingestion.snapshot_universe import SnapshotUniverse, static_member_symbols
    from services.source_ingestion.tests import test_snapshot_universe as tsu
    from services.source_ingestion.requirement_state import LatestMarketSnapshotStore

    monkeypatch.delenv("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS", raising=False)
    monkeypatch.delenv("PANTHEON_DAILY_PRICE_READER", raising=False)  # hosted: run_files
    statics = [f"{code}.TWSE" for code in static_member_symbols()]
    ref = LatestMarketSnapshotStore(tmp_path / "live.jsonl")
    for i, day in enumerate(tsu._days(12)):
        tsu._ingest(tmp_path / "store", ref if stored else None, statics, day, i)
    reads: list[str] = []
    original = SnapshotUniverse._lines

    def counting(path, code):
        reads.append(path.name)
        return original(path, code)

    monkeypatch.setattr(SnapshotUniverse, "_lines", staticmethod(counting))
    universe = SnapshotUniverse(ref, state_path=tmp_path / "universe.json", storage_root=tmp_path / "store",
                                connector_market=lambda _c: "TW", clock=lambda: tsu.datetime(2026, 11, 16, 2, 0, tzinfo=tsu.timezone.utc))
    return ref, universe, reads, statics


def test_sweep_after_static_members_are_stored_reads_no_run_file(tmp_path, monkeypatch):
    store, universe, reads, statics = _static_universe(tmp_path, monkeypatch, stored=True)
    assert all(store.get(s) is not None for s in statics) and all(store.get(s.split(".")[0]) is None for s in statics)
    result = universe.initialize()  # the startup sweep (runtime warm-up)
    assert reads == [] and result["seeded_static"] == []
    for _ in range(2):  # the hourly background sweeps
        assert universe.sweep(force=True)["seeded_static"] == []
    assert reads == []


def test_static_members_are_seeded_once_and_then_stick(tmp_path, monkeypatch):
    store, universe, reads, statics = _static_universe(tmp_path, monkeypatch, stored=False)
    assert store.live_symbols() == []
    first = universe.initialize()
    assert sorted(first["seeded_static"]) == sorted(s.split(".")[0] for s in statics)  # records > 0 counts as seeded
    assert sorted(store.live_symbols()) == sorted(statics) and reads
    reads.clear()
    for _ in range(2):
        assert universe.sweep(force=True)["seeded_static"] == []
    assert reads == []


def test_static_member_without_any_run_file_is_still_retried(tmp_path, monkeypatch):
    store, universe, reads, statics = _static_universe(tmp_path, monkeypatch, stored=False)
    monkeypatch.setenv("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS", "9999.TWSE")  # no rows anywhere: stays unseeded
    universe.initialize()
    assert store.get("9999.TWSE") is None
    reads.clear()
    assert universe.sweep(force=True)["seeded_static"] == [] and reads  # a miss is read again, as before


# ---------------------------------------------------------------------------------------------------------------
# Manual measurements (not tests; pytest collects only test_* functions).  Numbers are in the evidence file.
#
#   python -m services.source_ingestion.tests.test_cold_start_stage_bounds bench-authority WORKDIR DATES [FILES] [ROWS]
#     Writes WORKDIR/market_data_store/normalized/tw_price_daily/date=*/ingest-*.jsonl (hosted shape on 2026-11-28:
#     8881 run files, 15 GB, about 1.7 MB per file) and times a cold authority call three ways: no persisted summary
#     (the behaviour before this task), summary present and unchanged, and summary present after one more date.
#
#   python -m services.source_ingestion.tests.test_cold_start_stage_bounds bench-evidence-reload DSN SCHEMA SCALE
#     Fills SCHEMA.source_evidence in a throwaway PostgreSQL (never the hosted one) with the 2026-11-30 hosted row
#     count (158971) times SCALE in the 2026-11-25 hosted type mix, then times PostgresSourceEvidenceRepository
#     construction (the full replay at startup).
# ---------------------------------------------------------------------------------------------------------------
import resource  # noqa: E402
import sys  # noqa: E402
import time  # noqa: E402

def _bench_row(code: int, day: int) -> str:
    row = {"symbol": f"{code}", "symbol_canonical": f"{code}.TWSE", "date": f"2026-{1 + day // 28:02d}-{1 + day % 28:02d}",
           "open": 100.5, "high": 101.0, "low": 99.5, "close": 100.0, "volume": 1234567, "turnover": 123456789.0,
           "transactions": 4321, "change": 0.5, "dataset": "tw_price_daily", "provider": "twse"}
    return json.dumps({"metadata": {"normalized_row": row, "dataset": "tw_price_daily",
                                    "source_ingest_run_id": f"ingest-{day}", "available_time": "2026-11-27T08:00:00Z"},
                       "source_id": f"src-{code}-{day}", "connector_id": "collector-tw-twse-daily",
                       "title": f"{code} daily", "content_ref": f"collector://tw/{code}/{day}"})


def _bench_authority_build(root: Path, dates: int, files: int, rows: int, *, first: int = 0) -> int:
    total = 0
    for day in range(first, first + dates):
        d = root / "normalized" / "tw_price_daily" / f"date=d{day:05d}"
        d.mkdir(parents=True, exist_ok=True)
        for f in range(files):
            p = d / f"ingest-{day:05d}-{f}.jsonl"
            with p.open("w", encoding="utf-8") as handle:
                for r in range(rows):
                    handle.write(_bench_row(1000 + (f * rows + r) % 2400, day) + "\n")
            total += p.stat().st_size
    return total


def _bench_authority_cold(rt, root: Path) -> tuple[float, dict]:
    rt._INSTRUMENT_AUTHORITY_FILE_CACHE.clear()
    rt._INSTRUMENT_AUTHORITY_ROOT_CACHE.clear()
    rt._INSTRUMENT_AUTHORITY_MANIFEST_COVERAGE.clear()
    rt._INSTRUMENT_AUTHORITY_SUMMARIES.clear()
    t0 = time.perf_counter()
    result = rt._cached_stored_instrument_authority(root)
    elapsed = time.perf_counter() - t0
    stats = dict(rt._INSTRUMENT_AUTHORITY_LAST_STATS[str(root)])
    stats["tickers"] = len(result)
    return round(elapsed, 2), stats


def bench_authority(argv: list[str]) -> dict:

    work = Path(argv[0])
    dates = int(argv[1])
    files = int(argv[2]) if len(argv) > 2 else 9
    rows = int(argv[3]) if len(argv) > 3 else 3400
    root = work / "market_data_store"
    summary = work / "instrument_authority_summary.json"
    size = _bench_authority_build(root, dates, files, rows)
    out: dict = {"dates": dates, "run_files": dates * files, "store_bytes": size}
    rt.register_instrument_authority_summary(root, None)
    out["no_summary_s"], out["no_summary"] = _bench_authority_cold(rt, root)
    rt.register_instrument_authority_summary(root, summary)
    summary.unlink(missing_ok=True)
    out["first_write_s"], _ = _bench_authority_cold(rt, root)
    out["summary_bytes"] = summary.stat().st_size
    out["summary_unchanged_s"], out["summary_unchanged"] = _bench_authority_cold(rt, root)
    _bench_authority_build(root, 1, files, rows, first=dates)
    out["summary_plus_one_day_s"], out["summary_plus_one_day"] = _bench_authority_cold(rt, root)
    print(json.dumps(out))
    return out


MIX = {"evidence_item": 43409, "knowledge_object": 43409, "source_record": 36619, "evidence_bundle": 8162}
HOSTED_ROWS_20261130 = 158971


def _bench_payload(kind: str, i: int, n: dict[str, int]) -> tuple[str, dict]:
    sid = f"src-{i % n['source_record']:08d}"
    ev = f"ev-{i % n['evidence_item']:08d}"
    eb = f"eb-{i % n['evidence_bundle']:08d}"
    meta = {
        "tenant_id": "pantheon-dev",
        "dataset": "tw_price_daily",
        "symbol": f"{1000 + i % 2000}.TW",
        "source_ingest_run_id": f"ingest-{i // 500:06d}",
        "available_time": "2026-11-27T08:00:00Z",
        "source_dedupe_key": f"dk-{kind}-{i}",
        "evidence_dedupe_key": f"ek-{kind}-{i}",
        "normalized_row": {"date": "2026-11-27", "open": 100.5, "high": 101, "low": 99.5, "close": 100,
                           "volume": 12345, "symbol": f"{1000 + i % 2000}.TW",
                           "symbol_canonical": f"{1000 + i % 2000}.TWSE"},
    }
    if kind == "source_record":
        return sid, {"source_id": sid, "connector_id": f"collector-c{i % 29}", "source_type": "market",
                     "title": f"tw price {i}", "content_ref": f"collector://x/{i}", "status": "normalized",
                     "metadata": meta, "trace_id": f"t-{i}", "created_at": "2026-11-27T08:00:00Z"}
    if kind == "evidence_item":
        eid = f"ev-{i:08d}"
        return eid, {"evidence_item_id": eid, "source_id": sid, "item_type": "market_observation",
                     "content_ref": f"collector://x/{i}", "citation_label": f"c{i}", "body": "x" * 200,
                     "event_time": "2026-11-27T08:00:00Z", "available_time": "2026-11-27T08:00:00Z",
                     "confidence": 1.0, "access_scope": ["public"], "trace_refs": [f"t-{i}"], "metadata": meta}
    if kind == "knowledge_object":
        kid = f"ko-{i:08d}"
        return kid, {"knowledge_object_id": kid, "source_id": sid, "evidence_item_id": ev,
                     "evidence_bundle_id": eb, "title": f"k{i}", "text": "y" * 200,
                     "source_type": "market", "license_scope": "internal", "access_scope": ["public"],
                     "environment_scope": ["dev"], "persona_scope": [], "workspace_scope": [], "keywords": ["tw"],
                     "metadata": meta, "created_at": "2026-11-27T08:00:00Z"}
    bid = f"eb-{i:08d}"
    return bid, {"evidence_bundle_id": bid, "source_ids": [sid], "evidence_item_ids": [ev],
                 "summary": "s" * 100, "citation_refs": [f"c{i}"], "confidence": 1.0, "license_scope": "internal",
                 "access_scope": ["public"], "created_by": "bench", "created_at": "2026-11-27T08:00:00Z",
                 "available_time": "2026-11-27T08:00:00Z", "entitlement_tags": [], "trace_refs": [],
                 "metadata": meta}


def _bench_evidence_fill(dsn: str, table: str, scale: float) -> dict[str, int]:
    import psycopg

    counts: dict[str, int] = {}
    with psycopg.connect(dsn, autocommit=True) as conn:
        with conn.cursor().copy(f"COPY {table} (record_id, record_type, payload) FROM STDIN") as copy:
            n = {k: int(b * scale * HOSTED_ROWS_20261130 / sum(MIX.values())) for k, b in MIX.items()}
            for kind in ("source_record", "evidence_item", "evidence_bundle", "knowledge_object"):
                for i in range(n[kind]):
                    rid, payload = _bench_payload(kind, i, n)
                    copy.write_row((rid, kind, json.dumps(payload, sort_keys=True)))
                counts[kind] = n[kind]
        conn.execute(f"ANALYZE {table}")
    return counts


def bench_evidence_reload(argv: list[str]) -> dict:
    import psycopg

    from services.source_ingestion.pg_store import PostgresSourceEvidenceRepository

    dsn, schema, scale = argv[0], argv[1], float(argv[2])
    table = f"{schema}.source_evidence"
    PostgresSourceEvidenceRepository(dsn, table=table)  # bootstrap the empty table
    counts = _bench_evidence_fill(dsn, table, scale)
    with psycopg.connect(dsn) as conn:
        size = conn.execute("SELECT pg_total_relation_size(%s)", (table,)).fetchone()[0]
    rss0 = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    t0 = time.perf_counter()
    repo = PostgresSourceEvidenceRepository(dsn, table=table, bootstrap=False)
    construct_s = time.perf_counter() - t0
    rss1 = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    result = {"scale": scale, "rows": sum(counts.values()), "rows_by_type": counts, "table_bytes": size,
              "construct_s": round(construct_s, 2), "in_memory_source_records": len(repo._source_records),
              "in_memory_evidence_items": len(repo._evidence_items),
              "maxrss_before_kb": rss0, "maxrss_after_kb": rss1}
    print(json.dumps(result))
    return result


# ---- deferred schedule store replay ----


@pytest.fixture()
def schedule_journal(tmp_path):
    path = tmp_path / "ingest_schedule.jsonl"
    write_journal(path, runs=60, receipts=50, detail=4, side_rows=10)
    return path


def _count_rows_applied(monkeypatch) -> list[int]:
    rows = [0]
    real = sched.JsonlIngestScheduleStore._apply_line_unlocked

    def counting(self, line, line_no):
        rows[0] += 1
        real(self, line, line_no)

    monkeypatch.setattr(sched.JsonlIngestScheduleStore, "_apply_line_unlocked", counting)
    return rows


def _deferred(path):
    return sched.JsonlIngestScheduleStore(path, retention_days=0, defer_replay=True)


def test_deferred_construction_reads_nothing_and_reports_counts_as_unknown(schedule_journal, monkeypatch):
    rows = _count_rows_applied(monkeypatch)
    store = _deferred(schedule_journal)
    stats = sched.JsonlIngestScheduleStore.journal_stats_for_path(schedule_journal)
    assert rows == [0] and not store.loaded
    assert (stats["journal_lines"], stats["run_count"], stats["receipt_count"]) == (None, None, None)
    store.load()
    store.load()
    assert rows == [schedule_journal.read_bytes().count(b"\n")]
    assert (store.journal_stats()["run_count"], store.journal_stats()["receipt_count"]) == (60, 50)


def test_concurrent_first_readers_share_one_replay_and_see_all_of_it(schedule_journal, monkeypatch):
    rows = _count_rows_applied(monkeypatch)
    store = _deferred(schedule_journal)
    seen, start = [], threading.Barrier(6)

    def read(call):
        start.wait()
        seen.append(len(call()))

    calls = [store.list_runs, store.list_receipts] * 3
    threads = [threading.Thread(target=read, args=(call,)) for call in calls]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert sorted(seen) == [50, 50, 50, 60, 60, 60]
    assert rows == [schedule_journal.read_bytes().count(b"\n")]


@pytest.mark.parametrize("first_call", ["load", "get_receipt"])
def test_deferred_start_recovers_an_interrupted_receipt(schedule_journal, first_call):
    writer = sched.JsonlIngestScheduleStore(schedule_journal, retention_days=0)
    stranded = replace(writer.get_receipt("ingest-000000000007"), status="processing")
    writer.upsert_receipt(stranded)
    store = _deferred(schedule_journal)
    if first_call == "load":
        store.load()
    recovered = store.get_receipt("ingest-000000000007")
    assert recovered.typed_failure["code"] == "post_processing_interrupted"
    reopened = sched.JsonlIngestScheduleStore(schedule_journal, retention_days=0)
    assert reopened.get_receipt("ingest-000000000007").status == "failed"


def test_a_failed_deferred_start_stays_unloaded_and_serves_nothing(schedule_journal):
    schedule_journal.write_bytes(schedule_journal.read_bytes() + b"not json\n")
    store = _deferred(schedule_journal)
    for call in (store.load, store.list_runs, store.list_runs):
        with pytest.raises(sched.SourceEvidenceError):
            call()
        assert not store.loaded
        assert store.journal_stats()["run_count"] is None


if __name__ == "__main__":
    _commands = {"bench-authority": bench_authority, "bench-evidence-reload": bench_evidence_reload}
    _commands[sys.argv[1]](sys.argv[2:])
