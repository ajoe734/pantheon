"""Cold-start stages whose cost grew with stored data stay bounded (SOURCE-INGEST-COLD-START-BOUNDED-20261130).

Hosted runs the run-file daily price reader, so the pre-/readyz instrument authority warm-up read every
``normalized/tw_price_daily/date=*`` run file the daily-bars manifests do not cover, once per process: the per-file
cache lived only in memory, so each container start re-read the whole store and a day of new data made every later
start longer.  A persisted per-date summary now answers unchanged date directories; only directories that gained or
changed files are read.  Counters only, no wall-clock bound.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from services.source_ingestion import runtime as rt
from services.source_ingestion.main import create_app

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
        ("bad-index", "corrupt:IndexError"),
    ],
)
def test_corrupt_or_missing_summary_falls_back_to_full_read_and_logs_why(authority, capsys, content, reason):
    root, summary_path, cold_start = authority
    _build(root, 3)
    if content == "bad-index":
        cold_start()
        doc = json.loads(summary_path.read_text())
        doc["dates"]["date=2026-10-01"]["symbols"] = [10_000]
        content = json.dumps(doc).encode()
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
