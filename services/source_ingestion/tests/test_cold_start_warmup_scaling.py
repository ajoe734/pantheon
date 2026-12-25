"""Behaviour baseline and offline growth measurement for two cold-start warm stages.

SOURCE-INGEST-COLD-START-WARMUP-RESIDUAL-20261225-DEV-2 (mother: SOURCE-INGEST-COLD-START-WARMUP-RESIDUAL-20261225).
The tests pin what ``warm_latest_record`` and ``warm_instrument_authority`` read back and how /readyz and the
snapshot query behave, so a later change to ``runtime.py`` can be compared against them.  They assert no duration,
memory or work count.

The same file measures the two stages through ``SourceIngestionRuntime``'s own warm-up, on synthetic data, one
fresh process per sample (local numbers only, never a hosted measurement)::

    python -m services.source_ingestion.tests.test_cold_start_warmup_scaling --measure OUT.json
"""
from __future__ import annotations

import argparse
import contextlib
import cProfile
import datetime as dt
import json
import os
import platform
import pstats
import statistics
import subprocess
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path
from unittest import mock

import pytest

from services.source_ingestion import runtime as rt
from services.source_ingestion.requirement_state import MarketSnapshotStateError
from services.source_ingestion.scheduler import IngestReceipt

STAGES = ("warm_latest_record", "warm_instrument_authority")
SNAPSHOT_URL = "/api/source-ingest/snapshots/latest"
OFFICIAL = "tw-twse-tpex-official-market"
HISTORY = "collector-tw-twse-price-history"
UNRECEIPTED = "synthetic-no-receipt"
_PG_DSN = "postgresql://fake@example/db"


# --- synthetic data ----------------------------------------------------------------------------------------------


def _record(source_id: str, connector_id: str, *, run_id: str, available: str, trade_date: str | None = None) -> dict:
    row = {"dataset": "tw_price_daily", "symbol": "2330", "available_time": available, "close": 940.0,
           "open": 931.0, "high": 944.0, "low": 929.0, "volume": 31_000_000}
    metadata = {"dataset": "tw_price_daily", "symbol": "2330", "source_ingest_run_id": run_id,
                "available_time": available, "normalized_row": row}
    if trade_date:
        metadata["trade_date"] = row["trade_date"] = trade_date
    return {"source_id": source_id, "connector_id": connector_id, "source_type": "market", "title": "synthetic",
            "content_ref": f"synthetic://{source_id}", "status": "normalized", "trace_id": f"trace-{source_id}",
            "created_at": "2026-08-30T01:00:00Z", "metadata": metadata}


def _write_evidence(data_dir: Path, records: list[dict]) -> None:
    """The JSONL evidence log, one upsert per line, as ``JsonlEvidenceRepository`` writes it."""
    with (data_dir / "source_evidence.jsonl").open("w", encoding="utf-8") as handle:
        for payload in records:
            handle.write(json.dumps({"schema_version": "source_evidence_record.v1", "record_type": "source_record",
                                     "record_id": payload["source_id"], "payload": payload}) + "\n")


def _fake_psycopg(payloads: list[str]):
    """Serves the source_record rows to the lazy Postgres repository; every other statement returns nothing."""

    class Cursor:
        def __init__(self, rows):
            self._rows = rows

        def fetchall(self):
            return self._rows

        def fetchone(self):
            return self._rows[0] if self._rows else None

    class Conn:
        closed = False
        autocommit = False

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def close(self):
            self.closed = True

        def execute(self, sql, params=()):
            text = " ".join(sql.split())
            if text.startswith("SELECT COALESCE(MAX(append_id), 0), COUNT(*)"):
                return Cursor([(len(payloads), len(payloads))])
            if text.startswith("SELECT append_id, payload FROM") and "append_id >" not in text:
                return Cursor([(n, payload) for n, payload in enumerate(payloads, start=1)])
            return Cursor([])

    return mock.MagicMock(connect=lambda dsn, **kwargs: Conn())


def _pg_env() -> dict[str, str]:
    return {"SOURCE_INGEST_EVIDENCE_BACKEND": "postgres", "SOURCE_INGEST_EVIDENCE_DSN": _PG_DSN,
            "SOURCE_INGEST_EVIDENCE_BOOTSTRAP": "0", "SOURCE_INGEST_EVIDENCE_STARTUP_REPLAY": "0"}


def _write_run_files(data_dir: Path, *, dates: int, files_per_date: int, rows: int, tickers: int) -> None:
    base = data_dir / "market_data_store" / "normalized" / "tw_price_daily"
    for offset in range(dates):
        day = (dt.date(2025, 1, 1) + dt.timedelta(days=offset)).isoformat()
        directory = base / f"date={day}"
        directory.mkdir(parents=True, exist_ok=True)
        for run in range(files_per_date):
            with (directory / f"ingest-{offset:04d}-{run}.jsonl").open("w", encoding="utf-8") as handle:
                for n in range(rows):
                    row = {"symbol_canonical": f"{1000 + n % tickers}.TWSE", "date": day, "open": 931.0,
                           "high": 944.0, "low": 929.0, "close": 940.0, "volume": 31_000_000 + n}
                    handle.write(json.dumps({"metadata": {"normalized_row": row}}) + "\n")


# --- behaviour baseline ------------------------------------------------------------------------------------------


def _client(runtime):
    # Imported here: ``main`` builds a default runtime at import, which must not happen in a measured process.
    from fastapi.testclient import TestClient

    from services.source_ingestion.main import create_app

    return TestClient(create_app(runtime))


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in [n for n in os.environ if n.startswith(("SOURCE_INGEST_", "MARKET_SNAPSHOT_", "DISTILLATION_"))]:
        monkeypatch.delenv(name)
    monkeypatch.delenv("DAILY_PRICE_READER", raising=False)
    monkeypatch.setenv("SOURCE_INGEST_STARTUP_STAGE_LOG", "0")


def _baseline_records() -> list[dict]:
    return [
        # The accepted receipt run beats a row that became available later.
        _record("official-accepted", OFFICIAL, run_id="run-accepted", available="2026-08-27T05:30:00Z"),
        _record("official-later-unaccepted", OFFICIAL, run_id="run-other", available="2026-08-29T05:30:00Z"),
        # Collector price history: the newest session beats the accepted run's older session.
        _record("history-older-accepted", HISTORY, run_id="run-backfill", available="2026-08-29T05:30:00Z",
                trade_date="2026-08-20"),
        _record("history-newer-session", HISTORY, run_id="run-earlier", available="2026-08-28T05:30:00Z",
                trade_date="2026-08-28"),
        # No receipt: the newest available row.
        _record("plain-older", UNRECEIPTED, run_id="a", available="2026-08-27T05:30:00Z"),
        _record("plain-newer", UNRECEIPTED, run_id="b", available="2026-08-28T05:30:00Z"),
    ]


EXPECTED_LATEST = {OFFICIAL: "official-accepted", HISTORY: "history-newer-session", UNRECEIPTED: "plain-newer"}


def _receipt(connector_id: str, run_id: str) -> IngestReceipt:
    return IngestReceipt(
        ingest_run_id=run_id, connector_id=connector_id, status="completed", trigger_type="manual",
        trace_id=f"trace-{run_id}", started_at="2026-08-30T01:00:00Z", finished_at="2026-08-30T01:01:00Z",
        raw_count=1, normalized_count=1, rejected_count=0, watermark=None,
        source_timestamp="2026-08-28T05:30:00Z", source_timestamp_status="valid",
    )


@pytest.mark.parametrize("backend", ["jsonl", "postgres_fake"])
def test_warm_latest_record_readback_after_restart(tmp_path, monkeypatch, backend):
    records = _baseline_records()
    seed = rt.SourceIngestionRuntime(data_dir=tmp_path)
    seed.store.upsert_receipt(_receipt(OFFICIAL, "run-accepted"))
    seed.store.upsert_receipt(_receipt(HISTORY, "run-backfill"))
    if backend == "jsonl":
        _write_evidence(tmp_path, records)
    else:
        for name, value in _pg_env().items():
            monkeypatch.setenv(name, value)
        monkeypatch.setitem(sys.modules, "psycopg", _fake_psycopg([json.dumps(r) for r in records]))

    runtime = rt.SourceIngestionRuntime(data_dir=tmp_path)

    assert runtime.controller_readback_ready is True and runtime.controller_readback_warm_error is None
    warmed = {cid: record.source_id for cid, record in runtime._latest_record_cache_value.items()}
    assert warmed == EXPECTED_LATEST
    assert {cid: r.source_id for cid, r in runtime._latest_source_record_by_connector().items()} == EXPECTED_LATEST
    assert {r.source_id for r in runtime._sync_and_list_source_records()} == {r["source_id"] for r in records}


def _authority(runtime) -> dict:
    return rt._cached_stored_instrument_authority(runtime.MARKET_DATA_STORAGE_ROOT)


def _forget_process_caches(monkeypatch) -> None:
    """What a new process starts without."""
    for name in ("_INSTRUMENT_AUTHORITY_FILE_CACHE", "_INSTRUMENT_AUTHORITY_ROOT_CACHE",
                 "_INSTRUMENT_AUTHORITY_SUMMARIES", "_INSTRUMENT_AUTHORITY_MANIFEST_COVERAGE",
                 "_INSTRUMENT_AUTHORITY_LAST_STATS"):
        monkeypatch.setattr(rt, name, {})


def test_warm_instrument_authority_readback_cold_restart_and_changed_file(tmp_path, monkeypatch):
    _forget_process_caches(monkeypatch)
    _write_run_files(tmp_path, dates=3, files_per_date=2, rows=4, tickers=4)
    expected = {str(code): (f"{code}.TWSE",) for code in range(1000, 1004)}

    assert _authority(rt.SourceIngestionRuntime(data_dir=tmp_path)) == expected  # no summary yet
    assert (tmp_path / "instrument_authority_summary.json").is_file()

    _forget_process_caches(monkeypatch)
    assert _authority(rt.SourceIngestionRuntime(data_dir=tmp_path)) == expected  # answered with the summary

    changed = tmp_path / "market_data_store" / "normalized" / "tw_price_daily" / "date=2025-01-02" / "ingest-0001-0.jsonl"
    with changed.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"metadata": {"symbol_canonical": "1000.TPEX"}}) + "\n")
    _forget_process_caches(monkeypatch)
    assert _authority(rt.SourceIngestionRuntime(data_dir=tmp_path)) == {**expected, "1000": ("1000.TPEX", "1000.TWSE")}


def test_readyz_is_503_until_the_controller_warm_up_succeeds(tmp_path):
    runtime = rt.SourceIngestionRuntime(data_dir=tmp_path)
    client = _client(runtime)
    assert client.get("/readyz").status_code == 200

    runtime.controller_readback_ready = False
    response = client.get("/readyz")
    freshness = response.json()["dependencies"]["source_freshness"]
    assert response.status_code == 503
    assert freshness["reason"] == "controller_readback_warming" and "warm_error" not in freshness


@pytest.mark.parametrize("target", ["_latest_source_record_by_connector", "_cached_stored_instrument_authority"])
def test_a_failed_warm_stage_keeps_readyz_503_until_a_later_warm_up(tmp_path, monkeypatch, target):
    _forget_process_caches(monkeypatch)
    _write_run_files(tmp_path, dates=1, files_per_date=1, rows=2, tickers=2)

    def boom(*args, **kwargs):
        raise OSError("synthetic warm failure")

    with monkeypatch.context() as broken:
        broken.setattr(rt if target.startswith("_cached") else rt.SourceIngestionRuntime, target, boom)
        runtime = rt.SourceIngestionRuntime(data_dir=tmp_path)
    client = _client(runtime)

    response = client.get("/readyz")
    assert response.status_code == 503
    assert response.json()["dependencies"]["source_freshness"]["warm_error"] == "OSError: synthetic warm failure"

    assert runtime._warm_controller_readback() is True
    assert client.get("/readyz").status_code == 200


def test_snapshot_query_guard_and_readback(tmp_path, monkeypatch):
    from services.source_ingestion.tests.test_ready_covers_snapshot_lookup import _build

    data = _build(tmp_path)
    runtime = rt.SourceIngestionRuntime(data_dir=data)
    client = _client(runtime)
    assert client.get("/readyz").status_code == 200

    found = client.get(SNAPSHOT_URL, params={"symbol": "1001.TWSE"})
    assert found.status_code == 200 and found.json()["symbol"] == "1001.TWSE"
    missing = client.get(SNAPSHOT_URL, params={"symbol": "9999.TWSE"})
    assert missing.status_code == 404 and missing.json()["detail"]["code"] == "market_snapshot_not_found"
    bad = client.get(SNAPSHOT_URL, params={"symbol": "1001.TWSE", "frequency": "7y"})
    assert bad.status_code == 422 and bad.json()["detail"]["code"] == "unsupported_snapshot_frequency"

    # Current behaviour: the warm flags gate /readyz only; the route itself still answers.
    runtime.snapshot_lookup_ready = False
    runtime.controller_readback_ready = False
    assert client.get("/readyz").status_code == 503
    assert client.get(SNAPSHOT_URL, params={"symbol": "1001.TWSE"}).json() == found.json()

    def unavailable(symbol):
        raise MarketSnapshotStateError("synthetic store failure")

    monkeypatch.setattr(runtime.snapshot_universe, "snapshot_for_request", unavailable)
    response = client.get(SNAPSHOT_URL, params={"symbol": "1001.TWSE"})
    assert response.status_code == 503 and response.json()["detail"]["code"] == "market_snapshot_store_unavailable"


# --- offline measurement (not collected by pytest) ---------------------------------------------------------------


def _rss_mb() -> float:
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith("VmRSS:"):
            return int(line.split()[1]) / 1024
    return 0.0


def _top_calls(profile: cProfile.Profile, limit: int = 6) -> list[dict]:
    rows = sorted(pstats.Stats(profile).stats.items(), key=lambda item: item[1][2], reverse=True)[:limit]
    return [{"function": f"{'/'.join(Path(f).parts[-2:])}:{line}({name})", "calls": nc,
             "self_s": round(tt, 4), "cumulative_s": round(ct, 4)}
            for (f, line, name), (_cc, nc, tt, ct, _callers) in rows]


def _sample(data_dir: Path, mode: str) -> dict:
    """Construct the runtime in this process and observe the two stages inside its warm-up."""
    results: dict[str, dict] = {}

    class Probe(rt.StartupClock):
        def stage(self, name, **facts):
            inner = super().stage(name, **facts)
            if name not in STAGES:
                return inner

            @contextlib.contextmanager
            def observed():
                with inner as stage_facts:
                    profile = cProfile.Profile()
                    rss = _rss_mb()
                    if mode == "memory":
                        tracemalloc.start()
                    if mode == "profile":
                        profile.enable()
                    started = time.perf_counter()
                    yield stage_facts
                    elapsed = time.perf_counter() - started
                    profile.disable()
                    out: dict = {}
                    if mode == "time":
                        out = {"seconds": elapsed, "rss_delta_mb": _rss_mb() - rss}
                    elif mode == "memory":
                        retained, peak = tracemalloc.get_traced_memory()
                        tracemalloc.stop()
                        out = {"traced_retained_mb": retained / 2**20, "traced_peak_mb": peak / 2**20}
                    else:
                        out = {"top_calls": _top_calls(profile)}
                    out["facts"] = dict(stage_facts)
                    results[name] = out

            return observed()

    if os.getenv("SOURCE_INGEST_EVIDENCE_BACKEND") == "postgres":
        rows = (data_dir / "pg_rows.jsonl").read_text(encoding="utf-8").splitlines()
        sys.modules["psycopg"] = _fake_psycopg(rows)
    rt.StartupClock = Probe
    runtime = rt.SourceIngestionRuntime(data_dir=data_dir)
    if not runtime.controller_readback_ready:
        raise RuntimeError(f"warm-up failed: {runtime.controller_readback_warm_error}")
    return results


def _child(data_dir: Path, mode: str, env: dict[str, str]) -> dict:
    out = data_dir / "sample.json"
    subprocess.run(
        [sys.executable, "-m", __spec__.name, "--sample", str(data_dir), "--mode", mode, "--out", str(out)],
        env={**os.environ, "SOURCE_INGEST_STARTUP_STAGE_LOG": "0", **env}, check=True, timeout=300,
    )
    return json.loads(out.read_text(encoding="utf-8"))


def _measure_point(data_dir: Path, stage: str, env: dict[str, str], *, keep_summary: bool, repeats: int) -> dict:
    def run(mode: str) -> dict:
        if not keep_summary:
            (data_dir / "instrument_authority_summary.json").unlink(missing_ok=True)
        return _child(data_dir, mode, env)[stage]

    if keep_summary:
        _child(data_dir, "time", env)  # writes the summary the measured starts reuse
    timed = [run("time") for _ in range(repeats)]
    memory, profiled = run("memory"), run("profile")
    return {
        "seconds_median": round(statistics.median(s["seconds"] for s in timed), 4),
        "seconds_samples": [round(s["seconds"], 4) for s in timed],
        "rss_delta_mb_median": round(statistics.median(s["rss_delta_mb"] for s in timed), 1),
        "traced_retained_mb": round(memory["traced_retained_mb"], 2),
        "traced_peak_mb": round(memory["traced_peak_mb"], 2),
        "stage_facts": timed[0]["facts"],
        "top_calls": profiled["top_calls"],
    }


def measure(record_counts: list[int], run_file_shapes: list[tuple[int, int, int, int]], repeats: int) -> dict:
    result: dict = {
        "data": "synthetic",
        "hosted_measurement": False,
        "python": platform.python_version(),
        "cpu_count": os.cpu_count(),
        "repeats_per_timing": repeats,
        "warm_latest_record": [],
        "warm_instrument_authority": [],
    }
    with tempfile.TemporaryDirectory() as tmp:
        for count in record_counts:
            records = [_record(f"synthetic-{n:07d}", f"synthetic-c{n % 7}", run_id=f"run-{n % 50}",
                               available=f"2026-08-{1 + n % 28:02d}T05:30:00Z") for n in range(count)]
            for backend in ("jsonl", "postgres_fake"):
                data_dir = Path(tmp) / f"records-{backend}-{count}"
                data_dir.mkdir()
                env: dict[str, str] = {}
                if backend == "jsonl":
                    _write_evidence(data_dir, records)
                else:
                    env = _pg_env()
                    (data_dir / "pg_rows.jsonl").write_text(
                        "".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
                point = _measure_point(data_dir, "warm_latest_record", env, keep_summary=False, repeats=repeats)
                result["warm_latest_record"].append({"backend": backend, "source_records": count, **point})
        for dates, files, rows, tickers in run_file_shapes:
            data_dir = Path(tmp) / f"runfiles-{dates}-{files}-{rows}-{tickers}"
            _write_run_files(data_dir, dates=dates, files_per_date=files, rows=rows, tickers=tickers)
            total = sum(p.stat().st_size for p in data_dir.rglob("*.jsonl"))
            for state in ("no_summary", "summary_present"):
                point = _measure_point(data_dir, "warm_instrument_authority", {},
                                       keep_summary=state == "summary_present", repeats=repeats)
                result["warm_instrument_authority"].append(
                    {"summary": state, "date_dirs": dates, "files_per_date": files, "rows_per_file": rows,
                     "tickers": tickers, "run_file_bytes": total, **point})
    return result


def _dump(value, indent: int = 0) -> str:
    """JSON with short fields sharing a line, so the committed evidence stays reviewable and under its line cap."""
    flat = json.dumps(value)
    if len(flat) + indent <= 180 or not (isinstance(value, (dict, list)) and value):
        return flat
    pad = " " * (indent + 2)
    if isinstance(value, dict):
        items = [f"{json.dumps(k)}: {_dump(v, indent + 2)}" for k, v in value.items()]
    else:
        items = [_dump(v, indent + 2) for v in value]
    lines: list[str] = []
    for item in items:
        if lines and "\n" not in item + lines[-1] and len(lines[-1]) + len(item) + 2 <= 180:
            lines[-1] += ", " + item
        else:
            lines.append(pad + item)
    opening, closing = ("{", "}") if isinstance(value, dict) else ("[", "]")
    return opening + "\n" + ",\n".join(lines) + "\n" + " " * indent + closing


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--measure", type=Path, help="write measurements under the 'measurements' key of this file")
    parser.add_argument("--sample", type=Path)
    parser.add_argument("--mode", choices=("time", "memory", "profile"))
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    if args.sample:
        args.out.write_text(json.dumps(_sample(args.sample, args.mode), default=str), encoding="utf-8")
        return
    measurements = measure(
        [2_000, 8_000, 32_000],
        # (date dirs, files per date, rows per file, tickers); the last shape grows rows and bytes only.
        [(30, 2, 200, 200), (120, 2, 200, 200), (480, 2, 200, 200), (120, 2, 800, 200)],
        repeats=3,
    )
    document = json.loads(args.measure.read_text(encoding="utf-8")) if args.measure.is_file() else {}
    document["measurements"] = measurements
    args.measure.write_text(_dump(document) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
