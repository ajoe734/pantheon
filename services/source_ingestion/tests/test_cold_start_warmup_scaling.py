"""Behaviour baseline and offline growth measurement for two cold-start warm stages.

SOURCE-INGEST-COLD-START-WARMUP-RESIDUAL-20261225-DEV-2 (mother: SOURCE-INGEST-COLD-START-WARMUP-RESIDUAL-20261225).
The tests pin what ``warm_latest_record`` and ``warm_instrument_authority`` read back and how /readyz and the
snapshot query behave, so a later change to ``runtime.py`` can be compared against them.  The DEV-3 ``test_pg_*`` tests also pin that the
PostgreSQL path holds no history.  No test asserts a duration or a memory size.

The same file measures the two stages through ``SourceIngestionRuntime``'s own warm-up, on synthetic data, one
fresh process per sample (local numbers only, never a hosted measurement)::

    python -m services.source_ingestion.tests.test_cold_start_warmup_scaling --measure OUT.json

Set SOURCE_INGEST_TEST_POSTGRES_DSN (a throwaway server) to measure the PostgreSQL path too.
"""
from __future__ import annotations

import argparse
import contextlib
import cProfile
import datetime as dt
import hashlib
import json
import os
import platform
import pstats
import random
import statistics
import subprocess
import sys
import tempfile
import time
import tracemalloc
import uuid
from pathlib import Path
from unittest import mock

import pytest

from services.source_ingestion import runtime as rt
from services.source_ingestion.connectors.base import SourceRecord
from services.source_ingestion.requirement_state import MarketSnapshotStateError
from services.source_ingestion.scheduler import IngestReceipt

STAGES = ("warm_latest_record", "warm_instrument_authority")
SNAPSHOT_URL = "/api/source-ingest/snapshots/latest"
OFFICIAL = "tw-twse-tpex-official-market"
HISTORY = "collector-tw-twse-price-history"
UNRECEIPTED = "synthetic-no-receipt"
_PG_DSN = "postgresql://fake@example/db"
# Read at import: ``_clean_env`` removes every SOURCE_INGEST_* variable before each test.
_REAL_PG_ENV = os.getenv("SOURCE_INGEST_TEST_POSTGRES_DSN")
_MEASURE_TABLE_ENV = "WARM_MEASURE_PG_TABLE"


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
    """Serves the source_record rows (one page) to the latest-record scan; every other statement returns nothing."""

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
            rows = [json.loads(payload) for payload in payloads]
            if "SUM(xmin" in text:
                return Cursor([(len(rows), len(rows), len(rows))])
            ranked = [(row["source_id"], row["source_id"], row["connector_id"], row["created_at"], row["metadata"])
                      for row in rows]
            if text.startswith("WITH RECURSIVE"):
                return Cursor(ranked)  # every row is a candidate: the real selection is tested on PostgreSQL
            if text.endswith("IS NULL"):
                return Cursor([])
            if text.startswith("SELECT COUNT(*) FROM (SELECT"):
                return Cursor([(len(rows),)])
            if "record_id = ANY(%s)" in text:
                return Cursor([(row["source_id"], row) for row in rows if row["source_id"] in params[0]])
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
    assert runtime._controller_readback_payload()["source_record_count"] == len(records)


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


# --- unchanged run files are not read again (SOURCE-INGEST-COLD-START-WARMUP-RESIDUAL-20261225-DEV-4) -------------


@pytest.fixture
def run_file_store(tmp_path, monkeypatch):
    """A run-file store with a persisted summary, and a restart that reports which run files were hashed or decoded."""
    from services.source_ingestion import daily_bars_store as bars

    _forget_process_caches(monkeypatch)
    # Freshly written test files would otherwise still count as possibly being written to.
    monkeypatch.setattr(rt, "_INSTRUMENT_AUTHORITY_RACY_NS", 20_000_000, raising=False)
    root = tmp_path / "market_data_store"
    summary = tmp_path / "instrument_authority_summary.json"
    hashed: list[str] = []
    real_hash = bars.file_sha256

    def counting_hash(path):
        hashed.append(Path(path).name)
        return real_hash(path)

    monkeypatch.setattr(bars, "file_sha256", counting_hash)

    def build(dates: int) -> Path:
        _write_run_files(tmp_path, dates=dates, files_per_date=2, rows=4, tickers=4)
        time.sleep(0.05)
        return root

    def restart() -> tuple[dict, list[str], int]:
        _forget_process_caches(monkeypatch)
        rt.register_instrument_authority_summary(root, summary)
        hashed.clear()
        before = rt._INSTRUMENT_AUTHORITY_SCAN_COUNTER["files"]
        result = rt._cached_stored_instrument_authority(root)
        return result, list(hashed), rt._INSTRUMENT_AUTHORITY_SCAN_COUNTER["files"] - before

    yield build, restart, summary
    rt.register_instrument_authority_summary(root, None)


def _first_run_file(root: Path) -> Path:
    return root / "normalized" / "tw_price_daily" / "date=2025-01-01" / "ingest-0000-0.jsonl"


@pytest.mark.parametrize("dates", [3, 12])
def test_restart_with_a_complete_summary_reads_no_run_file(run_file_store, dates):
    build, restart, _ = run_file_store
    build(dates)
    expected, _, decoded = restart()
    assert decoded == 2 * dates

    assert restart() == (expected, [], 0)
    stats = rt._INSTRUMENT_AUTHORITY_LAST_STATS[str(build(0))]
    assert (stats["hashed_files"], stats["hashed_bytes"], stats["bytes_read"]) == (0, 0, 0)


@pytest.mark.parametrize("restarted", [True, False])
def test_same_size_rewrite_with_restored_mtime_is_rescanned(run_file_store, restarted):
    build, restart, _ = run_file_store
    root = build(2)
    expected, _, _ = restart()
    changed = _first_run_file(root)
    stat = changed.stat()
    content = changed.read_bytes()
    changed.write_bytes(content.replace(b"1000.TWSE", b"9999.TWSE"))
    os.utime(changed, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    after = changed.stat()
    assert (after.st_size, after.st_mtime_ns, after.st_ino) == (stat.st_size, stat.st_mtime_ns, stat.st_ino)

    result = restart()[0] if restarted else rt._cached_stored_instrument_authority(root)

    assert result == {**expected, "9999": ("9999.TWSE",)}


def test_a_new_file_identity_with_the_same_content_is_hashed_once_and_not_decoded(run_file_store):
    build, restart, _ = run_file_store
    root = build(3)
    expected, _, _ = restart()
    touched = _first_run_file(root)
    os.utime(touched, ns=(1_000_000_000, 1_000_000_000))
    time.sleep(0.05)

    assert restart() == (expected, [touched.name], 0)
    assert restart() == (expected, [], 0)


def test_a_just_written_file_is_not_trusted_by_identity(run_file_store, monkeypatch):
    """A write in the same timestamp tick would leave the identity unchanged, so it is not recorded yet."""
    build, restart, _ = run_file_store
    build(1)
    monkeypatch.setattr(rt, "_INSTRUMENT_AUTHORITY_RACY_NS", 3600 * 10**9, raising=False)
    expected, _, _ = restart()

    result, hashed, decoded = restart()

    assert (result, len(hashed), decoded) == (expected, 2, 0)


def test_a_v2_summary_is_upgraded_by_hashing_once_without_decoding(run_file_store):
    build, restart, summary = run_file_store
    build(3)
    expected, _, _ = restart()
    document = json.loads(summary.read_text(encoding="utf-8"))
    document["schema_version"] = "source_ingest_instrument_authority_summary.v2"
    for entry in document["dates"].values():
        entry["files"] = [f[:3] for f in entry["files"]]
    summary.write_text(json.dumps(document), encoding="utf-8")

    result, hashed, decoded = restart()

    assert (result, len(hashed), decoded) == (expected, 6, 0)
    assert restart() == (expected, [], 0)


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


# --- Postgres owner table: nothing held but the winners (SOURCE-INGEST-COLD-START-WARMUP-RESIDUAL-20261225-DEV-3) --


@pytest.fixture
def pg_table():
    from services.source_ingestion.test_pg_store import _get_test_pg_dsn

    if _REAL_PG_ENV:
        os.environ["SOURCE_INGEST_TEST_POSTGRES_DSN"] = _REAL_PG_ENV
    try:
        dsn = _get_test_pg_dsn()
    finally:
        os.environ.pop("SOURCE_INGEST_TEST_POSTGRES_DSN", None)
    if not dsn:
        pytest.skip("real PostgreSQL required; set SOURCE_INGEST_TEST_POSTGRES_DSN")
    import psycopg

    schema = f"warm_latest_{uuid.uuid4().hex[:12]}"
    try:
        yield dsn, f"{schema}.source_evidence"
    finally:
        with psycopg.connect(dsn) as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


def _pg_repo(pg_table, **kwargs):
    from services.source_ingestion.pg_store import PostgresSourceEvidenceRepository

    return PostgresSourceEvidenceRepository(pg_table[0], table=pg_table[1], startup_replay=False, **kwargs)


def _store(repo, payload: dict, tenant: str | None = None) -> None:
    """One owner write, as another process would make it (nothing mirrored into ``repo``)."""
    if tenant:
        payload = {**payload, "metadata": {**payload["metadata"], "tenant_id": tenant}}
    repo._upsert("source_record", payload["source_id"], payload, tenant_id=tenant)


def _expected_winners(runtime, rows: list[dict], runs: dict[str, str]) -> dict[str, dict]:
    """The full rule over every stored row: per bare source_id the last appended, then the highest rank key."""
    best: dict = {}
    for record in {row["source_id"]: SourceRecord.from_dict(row) for row in rows}.values():
        key = runtime._source_record_rank_key(record, runs.get(record.connector_id, ""), rt._active_contract_symbols())
        if record.connector_id not in best or key > best[record.connector_id][0]:
            best[record.connector_id] = (key, record)
    return {cid: item[1].to_dict() for cid, item in best.items()}


def _winners(runtime) -> dict[str, dict]:
    return {cid: record.to_dict() for cid, record in runtime._latest_source_record_by_connector().items()}


def _lazy_runtime(tmp_path, monkeypatch, repo):
    monkeypatch.setattr(rt, "build_source_evidence_repository", lambda _path: repo)
    runtime = rt.SourceIngestionRuntime(data_dir=tmp_path)
    runtime.snapshot_universe.stop_background_sweeps()
    return runtime


def _held_records(runtime) -> int:
    repo = runtime.evidence_repository
    return (len(repo._source_records) + len(repo._source_records_by_tenant)
            + len(getattr(runtime, "_latest_record_cache_records", ())))


def test_pg_warm_up_and_readback_hold_no_history(tmp_path, monkeypatch, pg_table):
    repo = _pg_repo(pg_table)
    for n in range(2500):
        _store(repo, _record(f"row-{n:05d}", UNRECEIPTED, run_id="a", available="2026-08-27T05:30:00Z"))

    runtime = _lazy_runtime(tmp_path, monkeypatch, repo)
    assert runtime.controller_readback_ready is True, runtime.controller_readback_warm_error
    assert runtime._controller_readback_payload()["source_record_count"] == 2500
    repo.add_source_record(SourceRecord.from_dict(_record("row-new", UNRECEIPTED, run_id="a",
                                                          available="2026-08-28T05:30:00Z")))
    assert _winners(runtime)[UNRECEIPTED]["source_id"] == "row-new"
    assert _held_records(runtime) == 0
    assert len(runtime._latest_record_cache_value) == 1


def _rank_edge_rows() -> list[tuple[dict, str | None]]:
    """Rows where a projected or SQL-side shortcut would pick differently from the full rule."""
    base = dict(run_id="other", available="2026-08-27T05:30:00Z")
    nested = _record("nested-only", UNRECEIPTED, **base)
    nested["metadata"] = {"normalized_row": {"dataset": "tw_price_daily", "symbol": " 2317.twse ",
                                            "date": "2026-08-31"}}
    number = _record("numeric-available", "synthetic-numeric", **base)
    number["metadata"] = {"available_time": 20260831}
    text = _record("text-available", "synthetic-numeric", **base)
    text["metadata"] = {"available_time": "2026"}
    text_row = _record("row-is-not-an-object", "synthetic-numeric", **base)
    text_row["metadata"] = {"normalized_row": "tw_price_daily", "available_time": ""}
    event_only = _record("history-event-time", HISTORY, **base)
    event_only["metadata"] = {"dataset": "tw_price_daily", "event_time": "2026-08-30T06:30:00Z"}
    legacy_run = _record("legacy-run-key", "synthetic-legacy-run", **base)
    legacy_run["metadata"] = {"ingest_run_id": "run-legacy", "dataset": "tw_price_daily"}
    newer = _record("legacy-run-newer", "synthetic-legacy-run", run_id="x", available="2026-08-29T05:30:00Z")
    active = _record("active-symbol", "synthetic-active", **base)
    active["metadata"]["symbol"] = "2317"
    inactive = _record("inactive-later", "synthetic-active", run_id="x", available="2026-08-29T05:30:00Z")
    tie_a = _record("tie-a", "synthetic-tie", **base)
    tie_b = _record("tie-b", "synthetic-tie", **base)
    # One source_id under two tenants: the later appended row stands for it, although the earlier one ranks higher.
    shared_high = _record("shared-id", "synthetic-tenant", run_id="x", available="2026-08-30T05:30:00Z")
    shared_low = _record("shared-id", "synthetic-tenant", run_id="x", available="2026-08-01T05:30:00Z")
    middle = _record("tenant-middle", "synthetic-tenant", run_id="x", available="2026-08-15T05:30:00Z")
    rows = [(row, None) for row in (nested, number, text, text_row, event_only, legacy_run, newer, active, inactive,
                                    tie_b, tie_a, middle)]
    return rows + [(shared_high, "tenant-a"), (shared_low, "tenant-b")]


def test_pg_winners_match_the_full_rank_rule(tmp_path, monkeypatch, pg_table):
    monkeypatch.setenv("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS", "2317.TWSE")
    repo = _pg_repo(pg_table)
    runs = {OFFICIAL: "run-accepted", HISTORY: "run-backfill", "synthetic-legacy-run": "run-legacy"}
    stored: list[dict] = []
    for payload, tenant in [(row, None) for row in _baseline_records()] + _rank_edge_rows():
        _store(repo, payload, tenant)
        stored.append({**payload, "metadata": {**payload["metadata"], **({"tenant_id": tenant} if tenant else {})}})
    runtime = _lazy_runtime(tmp_path, monkeypatch, repo)
    for connector_id, run_id in runs.items():
        runtime.store.upsert_receipt(_receipt(connector_id, run_id))

    winners = _winners(runtime)

    assert winners == _expected_winners(runtime, stored, runs)
    assert winners["synthetic-tenant"]["source_id"] == "tenant-middle"
    assert winners["synthetic-legacy-run"]["source_id"] == "legacy-run-key"
    assert winners["synthetic-active"]["source_id"] == "active-symbol"
    assert winners["synthetic-numeric"]["source_id"] == "numeric-available"
    assert winners[HISTORY]["source_id"] == "history-event-time"
    assert runtime._latest_record_scan_count == len({row["source_id"] for row in stored})
    # A newly accepted run changes the winner with no table write.
    runtime.store.upsert_receipt(_receipt(OFFICIAL, "run-other"))
    assert _winners(runtime)[OFFICIAL]["source_id"] == "official-later-unaccepted"
    assert _held_records(runtime) == 0


def test_pg_readback_follows_other_writers_inserts_updates_and_deletes(tmp_path, monkeypatch, pg_table):
    import psycopg

    repo = _pg_repo(pg_table)
    first = _record("first", UNRECEIPTED, run_id="a", available="2026-08-27T05:30:00Z")
    second = _record("second", UNRECEIPTED, run_id="a", available="2026-08-28T05:30:00Z")
    _store(repo, first)
    runtime = _lazy_runtime(tmp_path, monkeypatch, repo)

    def read() -> tuple[str, str, int]:
        record = _winners(runtime)[UNRECEIPTED]
        return record["source_id"], record["title"], runtime._controller_readback_payload()["source_record_count"]

    assert read() == ("first", "synthetic", 1)
    _store(repo, second)
    assert read() == ("second", "synthetic", 2)
    _store(repo, {**second, "title": "rewritten in place"})  # same append_id, same row count
    assert read() == ("second", "rewritten in place", 2)
    with psycopg.connect(pg_table[0]) as conn:  # an update outside the owner code path
        conn.execute(f"UPDATE {repo.table} SET payload = jsonb_set(payload, '{{title}}', '\"by hand\"') "
                     "WHERE record_id = 'second'")
    assert read() == ("second", "by hand", 2)
    with psycopg.connect(pg_table[0]) as conn:
        conn.execute(f"DELETE FROM {repo.table} WHERE record_id = 'second'")
    assert read() == ("first", "synthetic", 1)


def _random_rows(rng: random.Random, count: int) -> list[tuple[dict, str | None]]:
    """Rows mixing every rank input with the shapes SQL cannot rank (numbers, objects, non-ASCII, separators)."""
    def pick(*values):
        return rng.choice(values)

    rows = []
    for n in range(count):
        connector = pick(OFFICIAL, HISTORY, UNRECEIPTED, "synthetic-b", "synthetic-b-longer")
        metadata: dict = {}
        row: dict = {}
        for target, key, values in (
            (metadata, "source_ingest_run_id", ("run-a", "run-b", "")),
            (metadata, "ingest_run_id", ("run-a", "run-b")),
            (metadata, "dataset", ("tw_price_daily", "us_price_daily", "news", "", "_price_daily")),
            (row, "dataset", ("tw_price_daily", "news")),
            (metadata, "symbol", ("2330", " 2317.twse ", "2317.TWSE", "1101", "")),
            (row, "symbol", ("2330", "1101")),
            (metadata, "available_time", ("2026-08-01", "2026-08-02T05:30:00Z", "2026-08-02", "")),
            (metadata, "date", ("2026-08-03", "2026-07-30")),
            (row, "available_time", ("2026-08-04", "2026-07-01")),
            (row, "date", ("2026-08-05",)),
            (metadata, "trade_date", ("2026-08-01", "2026-08-02", "2026-08-02T09:00:00Z")),
            (row, "trade_date", ("2026-08-03",)),
            (metadata, "event_time", ("2026-08-04T06:30:00Z", "")),
        ):
            if rng.random() < 0.55:
                target[key] = pick(*values)
        if rng.random() < 0.04:
            metadata[pick("available_time", "symbol", "dataset", "trade_date", "source_ingest_run_id")] = pick(
                20260901, 0, False, True, ["x"], {"k": "v"}, "\u00df", "a\u0001b", "z" * 2000)
        metadata["normalized_row"] = row if rng.random() < 0.95 else "not-an-object"
        payload = _record(f"id-{n:04d}", connector, run_id="x", available="x")
        payload["metadata"] = metadata
        payload["created_at"] = pick("2026-08-30T01:00:00Z", "2026-08-31T01:00:00Z")
        tenant = pick(None, None, "tenant-a", "t:2")
        rows.append((payload, tenant))
        if rng.random() < 0.08:  # the same source_id under another tenant: only the last appended counts
            rows.append(({**payload, "connector_id": pick(connector, "synthetic-b"),
                          "metadata": {**metadata, "available_time": pick("2026-01-01", "2027-01-01")}}, "tenant-z"))
    rng.shuffle(rows)
    return rows


@pytest.mark.parametrize("seed", [1, 2, 3, 4])
def test_pg_bounded_winners_match_the_full_rank_rule_on_random_rows(tmp_path, monkeypatch, pg_table, seed):
    import psycopg

    rng = random.Random(seed)
    monkeypatch.setenv("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS", "2317.TWSE,1101" if seed % 2 else "")
    repo = _pg_repo(pg_table)
    stored: dict[tuple[str, str | None], dict] = {}  # in append order, as an upsert keeps its append_id
    for payload, tenant in _random_rows(rng, 160):
        _store(repo, payload, tenant)
        metadata = {**payload["metadata"], **({"tenant_id": tenant} if tenant else {})}
        stored[(payload["source_id"], tenant)] = {**payload, "metadata": metadata}
    runtime = _lazy_runtime(tmp_path, monkeypatch, repo)
    runs = {OFFICIAL: "run-a", HISTORY: "run-b", "synthetic-b": "run-a"}
    for connector_id, run_id in runs.items():
        runtime.store.upsert_receipt(_receipt(connector_id, run_id))

    def check() -> None:
        winners = _winners(runtime)
        accepted = dict(runtime._latest_record_cache_key[2])  # the runs the readback ranked with
        assert set(accepted) >= {HISTORY, "synthetic-b"}
        assert winners == _expected_winners(runtime, list(stored.values()), accepted)
        assert runtime._latest_record_scan_count == len({source_id for source_id, _ in stored})

    check()
    assert repo.irregular_source_record_count > 0
    for _ in range(3):  # delete current winners, then check the runner-up takes over
        for record in list(_winners(runtime).values()):
            source_id = record["source_id"]
            with psycopg.connect(pg_table[0]) as conn:
                conn.execute(f"DELETE FROM {repo.table} WHERE payload->>'source_id' = %s", (source_id,))
            for key in [key for key in stored if key[0] == source_id]:
                del stored[key]
        check()


def test_pg_winner_reads_touch_index_entries_not_history(tmp_path, monkeypatch, pg_table):
    import psycopg

    repo = _pg_repo(pg_table)
    with psycopg.connect(pg_table[0]) as conn:
        conn.cursor().executemany(
            f"INSERT INTO {repo.table} (record_id, record_type, payload) VALUES (%s, 'source_record', %s::jsonb)",
            [(f"row-{n:05d}", json.dumps(_record(f"row-{n:05d}", f"synthetic-c{n % 4}", run_id=f"run-{n % 50}",
                                                 available=f"2026-08-{1 + n % 28:02d}"))) for n in range(4000)])
        conn.execute(f"ANALYZE {repo.table}")
    executed: list[tuple[str, tuple]] = []
    real_query = repo._query_rows

    def spy(sql, params):
        executed.append((sql, params))
        return real_query(sql, params)

    monkeypatch.setattr(repo, "_query_rows", spy)
    rows, count = repo.latest_source_record_candidates({"synthetic-c1": "run-1"}, {"2330"})
    assert count == 4000 and len(rows) <= 4 * 4

    def rows_read(node: dict) -> int:
        own = 0
        if node.get("Relation Name"):
            own = (node["Actual Rows"] + node.get("Rows Removed by Filter", 0)) * node["Actual Loops"]
        return own + sum(rows_read(child) for child in node.get("Plans", ()))

    with psycopg.connect(pg_table[0]) as conn:
        for sql, params in executed[:2]:  # winners, then the unrankable rows
            plan = conn.execute("EXPLAIN (ANALYZE, FORMAT JSON) " + sql, params).fetchone()[0][0]["Plan"]
            assert rows_read(plan) < 400, sql[:80]


def test_pg_rank_key_function_body_is_versioned():
    """The function body is baked into the rank indexes: a change needs a new ``_vN`` function and index names."""
    from services.source_ingestion import pg_store

    digest = hashlib.sha256(pg_store._rank_key_body().encode()).hexdigest()[:16]
    assert (pg_store._RANK_KEY_FUNCTION, digest) == ("source_evidence_rank_key_v1", "cd3b18f91363b5ba")


@pytest.mark.parametrize("failing", ["source_record_revision", "latest_source_record_candidates",
                                     "get_source_records_by_record_id"])
def test_pg_read_failure_is_an_error_not_a_cached_or_empty_answer(tmp_path, monkeypatch, pg_table, failing):
    repo = _pg_repo(pg_table)
    _store(repo, _record("first", UNRECEIPTED, run_id="a", available="2026-08-27T05:30:00Z"))
    runtime = _lazy_runtime(tmp_path, monkeypatch, repo)
    _store(repo, _record("second", UNRECEIPTED, run_id="a", available="2026-08-28T05:30:00Z"))
    real_query = repo._query_rows
    marker = {"source_record_revision": "SUM(xmin", "latest_source_record_candidates": "WITH RECURSIVE",
              "get_source_records_by_record_id": "ANY(%s)"}[failing]

    def broken(sql, params):
        return real_query("SELECT synthetic_failure", ()) if marker in sql else real_query(sql, params)

    with monkeypatch.context() as patch:
        patch.setattr(repo, "_query_rows", broken)
        with pytest.raises(RuntimeError, match="PostgreSQL evidence query failed"):
            runtime._latest_source_record_by_connector()
        assert runtime._warm_controller_readback() is False
        assert _client(runtime).get("/readyz").status_code == 503

    assert _winners(runtime)[UNRECEIPTED]["source_id"] == "second"


def test_pg_scan_projects_every_metadata_key_the_rank_rule_reads():
    from services.source_ingestion import pg_store

    read: dict[str, set] = {"metadata": set(), "normalized_row": set()}

    class Spy(dict):
        def __init__(self, name, **values):
            super().__init__(**values)
            self.name = name

        def get(self, key, default=None):
            read[self.name].add(key)
            return super().get(key, default)

    for connector_id in (OFFICIAL, HISTORY):
        record = SourceRecord.from_dict(_record("spy", connector_id, run_id="a", available=""))
        object.__setattr__(record, "metadata", Spy("metadata", normalized_row=Spy("normalized_row")))
        rt.SourceIngestionRuntime._source_record_rank_key(record, "a", {"2330"})

    assert read["metadata"] - {"normalized_row"} == set(pg_store._SOURCE_RANK_METADATA_KEYS)
    assert read["normalized_row"] == set(pg_store._SOURCE_RANK_NORMALIZED_ROW_KEYS)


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

    table = os.getenv(_MEASURE_TABLE_ENV)
    if table:
        repo = _pg_repo((_REAL_PG_ENV, table))
        rt.build_source_evidence_repository = lambda _path: repo
    rt.StartupClock = Probe
    runtime = rt.SourceIngestionRuntime(data_dir=data_dir)
    if not runtime.controller_readback_ready:
        raise RuntimeError(f"warm-up failed: {runtime.controller_readback_warm_error}")
    if table and mode == "time":
        runtime.snapshot_universe.stop_background_sweeps()

        def read_seconds() -> float:
            started = time.perf_counter()
            runtime._latest_source_record_by_connector()
            return time.perf_counter() - started

        results["warm_latest_record"]["steady_read_seconds"] = read_seconds()
        _store(repo, _record("synthetic-write", "synthetic-c0", run_id="run-0", available="2026-08-29T05:30:00Z"))
        results["warm_latest_record"]["read_after_write_seconds"] = read_seconds()
    return results


def _fill_pg_table(table: str, records: list[dict]) -> None:
    import psycopg

    repo = _pg_repo((_REAL_PG_ENV, table))
    _store(repo, records[0])  # creates the schema
    with psycopg.connect(_REAL_PG_ENV) as conn:
        conn.cursor().executemany(
            f"INSERT INTO {repo.table} (record_id, record_type, payload) VALUES (%s, 'source_record', %s::jsonb) "
            "ON CONFLICT DO NOTHING",
            [(record["source_id"], json.dumps(record)) for record in records[1:]],
        )
        conn.execute(f"ANALYZE {repo.table}")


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
        time.sleep(getattr(rt, "_INSTRUMENT_AUTHORITY_RACY_NS", 0) / 1e9)
        _child(data_dir, "time", env)  # records the identities of files that were too new the first time
    timed = [run("time") for _ in range(repeats)]
    memory, profiled = run("memory"), run("profile")
    return {
        "seconds_median": round(statistics.median(s["seconds"] for s in timed), 4),
        "seconds_samples": [round(s["seconds"], 4) for s in timed],
        "rss_delta_mb_median": round(statistics.median(s["rss_delta_mb"] for s in timed), 1),
        "traced_retained_mb": round(memory["traced_retained_mb"], 2),
        "traced_peak_mb": round(memory["traced_peak_mb"], 2),
        **{f"{key}_median": round(statistics.median(s[key] for s in timed), 4)
           for key in ("steady_read_seconds", "read_after_write_seconds") if key in timed[0]},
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
            for backend in ("jsonl", "postgres") if _REAL_PG_ENV else ("jsonl",):
                data_dir = Path(tmp) / f"records-{backend}-{count}"
                data_dir.mkdir()
                env: dict[str, str] = {}
                if backend == "jsonl":
                    _write_evidence(data_dir, records)
                else:
                    schema = f"warm_measure_{uuid.uuid4().hex[:12]}"
                    env = {_MEASURE_TABLE_ENV: f"{schema}.source_evidence",
                           "SOURCE_INGEST_TEST_POSTGRES_DSN": _REAL_PG_ENV}
                    _fill_pg_table(env[_MEASURE_TABLE_ENV], records)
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
