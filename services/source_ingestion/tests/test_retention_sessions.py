"""Exercise the hosted retention composition with a temporary Source data directory."""

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

pytest.importorskip("pyarrow")

from acceptance.retention_dry_run import retention_problems, snapshot_problems
from services.source_ingestion import retention, security_listing
from services.source_ingestion.pin_source import PIN_PATHS_ENV
from services.source_ingestion.routers.observability import create_observability_router
from services.source_ingestion.runtime import SourceIngestionRuntime
from services.source_ingestion.tests.test_retention import _row, _state
from services.source_ingestion.tests.test_snapshot_current_record_store import _record

BASE = "/api/source-ingest/retention"
LISTED = "2026-12-24"
MONDAY = "2026-12-28"


@pytest.fixture
def hosted(tmp_path, monkeypatch):
    clock = SimpleNamespace(day=MONDAY)
    monkeypatch.setattr(retention, "_taipei_today", lambda: clock.day)
    monkeypatch.setattr(security_listing, "_taipei_today", lambda: clock.day)
    monkeypatch.delenv(retention.MODE_ENV, raising=False)
    monkeypatch.delenv(retention.ALLOW_LARGE_ENV, raising=False)
    monkeypatch.delenv(security_listing.LISTING_MODE_ENV, raising=False)
    monkeypatch.setenv("MARKET_SNAPSHOT_STORE", "dual")
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path / "market_data_store"))
    pins = tmp_path / "pins.json"
    pins.write_text('{"ingest_run_id":"pinned"}')
    monkeypatch.setenv(PIN_PATHS_ENV, str(pins))
    previous = security_listing.hosted_listing()
    runtime = SourceIngestionRuntime(data_dir=tmp_path)
    try:
        listing = runtime.hosted_listing.state_path
        _state(expired=["040000"], date_=LISTED).save(listing)
        report = tmp_path / retention.REPORT_FILENAME
        report.write_text('{"run_date":"2026-12-24"}\n')
        app = FastAPI()
        app.include_router(create_observability_router(runtime))
        with TestClient(app) as client:
            yield SimpleNamespace(runtime=runtime, client=client, clock=clock, report=report, listing=listing,
                                  headers={"Authorization": f"Bearer {runtime.controller_token}"})
    finally:
        security_listing.set_hosted_listing(previous)


def _run(hosted):
    response = hosted.client.post(f"{BASE}/run", headers=hosted.headers)
    assert response.status_code == 200, response.text
    return response.json()


def _assert_no_writes_to_stores(result):
    assert result["mode"] == "dry_run"
    assert result["max_delete_share"] == 0.20 and not result["large_delete_override"]
    for store in result["stores"].values():
        assert store["deleted_rows"] == store["deleted_partitions"] == store["deleted_bytes"] == 0
        assert store["rewritten_partitions"] == 0


def test_closures_then_one_session_and_one_report(hosted):
    runtime = hosted.runtime
    bars = runtime.market_data_storage_writer.daily_bars_store
    for day, run in [("2026-12-22", "pinned"), ("2026-12-23", "free")]:
        bars.write_day(day, [_row("040000", day, run)], ingest_run_id=run, connector_id="c")
    snapshots = runtime.latest_market_snapshot_store
    record = _record(0, 3)
    record.metadata["normalized_row"]["symbol"] = "040000.TWSE"
    snapshots.append_normalized_records([record], ingest_run_id="free", observed_at="2026-12-23T10:00:00Z")

    def store_files():
        return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in bars.root.rglob("*") if p.is_file()}

    before = store_files()
    original = hosted.report.read_bytes()
    for day in ["2026-12-25", "2026-12-26", "2026-12-27"]:
        hosted.clock.day = day
        assert hosted.client.post(f"{BASE}/run").status_code == 401
        assert _run(hosted) == {"ran": False, "reason": "not_a_trading_day", "run_date": day}
        assert hosted.report.read_bytes() == original
        assert hosted.client.get(BASE).json()["days_since_last_run"] == 0

    hosted.clock.day = MONDAY
    health = hosted.client.get("/api/source-ingest/health").json()["retention"]
    assert health["days_since_last_run"] == 1 and health["alarm"] is None
    listing = runtime.hosted_listing.health()
    assert listing["age_trading_days"] == 1 and listing["expired_warrant_count"] == 1
    result = _run(hosted)
    assert result["ran"] and result["status"] == "dry_run"
    assert result["pins"]["resolved"] and result["pins"]["pinned_run_ids"] == 1
    assert result["warrant_step"] == {"status": "ok", "listing_date": LISTED, "expired_warrants": 1}
    assert result["stores"]["daily_bars"]["would_delete_rows"] == 1
    assert result["stores"]["snapshot_current"]["would_delete_rows"] == 1
    _assert_no_writes_to_stores(result)
    assert store_files() == before
    assert snapshots.live_symbols() == ["040000.TWSE"]
    after = hosted.client.get(BASE).json()
    assert after["days_since_last_run"] == 0 and after["last_run_date"] == MONDAY
    assert not retention_problems(after)
    assert not snapshot_problems({"market_snapshot_store": snapshots.store_mode,
                                  "latest_market_snapshot_journal": snapshots.journal_stats()})
    stat = hosted.report.stat()
    assert stat.st_size == result["report_bytes"] <= retention.REPORT_MAX_BYTES
    assert _run(hosted) == {"ran": False, "reason": "already_ran_today", "run_date": MONDAY, "status": "dry_run"}
    assert hosted.report.stat().st_mtime_ns == stat.st_mtime_ns
    assert list(runtime.DATA_DIR.glob("retention-*")) == [hosted.report]


@pytest.mark.parametrize("problem", ["stale", "unreadable", "missing", "no_pins"])
def test_safety_guards_survive_session_counting(hosted, problem, monkeypatch):
    if problem == "stale":
        hosted.clock.day = "2026-12-29"
        health = hosted.client.get(BASE).json()
        assert health["days_since_last_run"] == 2 and health["alarm"] == "retention_not_run_for_2_trading_days"
        listing = hosted.runtime.hosted_listing.health()
        assert listing["age_trading_days"] == 2 and listing["expired_warrant_count"] == 0
    elif problem == "missing":
        hosted.listing.unlink()
    elif problem == "unreadable":
        hosted.listing.write_text("{")
    else:
        monkeypatch.delenv(PIN_PATHS_ENV)

    result = _run(hosted)
    _assert_no_writes_to_stores(result)
    assert result["warrant_step"]["status"] == "blocked"
    reason = result["warrant_step"]["reason"]
    if problem == "no_pins":
        assert result["status"] == "blocked" and reason.startswith("pins_unresolved")
        assert result["stores"]["keyed"]["blocked"] == reason
    else:
        assert reason.startswith("listing_unavailable")
        assert ("2 trading days old" if problem == "stale" else f"listing_{problem}") in reason
    for store in ("daily_bars", "snapshot_current"):
        assert result["stores"][store]["blocked"] == reason
