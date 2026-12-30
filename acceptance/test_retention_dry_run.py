"""SOURCE-RETENTION-PINS-WIRED-20261224: retention dry run state probe, on reports a real RetentionSweeper wrote."""
import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from acceptance import retention_dry_run as probe
from services.source_ingestion import retention as ret
from services.source_ingestion.daily_bars_store import DailyBarsStore
from services.source_ingestion.pin_source import PinSource
from services.source_ingestion.requirement_state import LatestMarketSnapshotStore
from services.source_ingestion.retention import RetentionSweeper
from services.source_ingestion.security_listing import ListingState

DAY = "2026-12-28"


@pytest.fixture
def snapshots(tmp_path):
    return LatestMarketSnapshotStore(tmp_path / "snapshots.jsonl", store_mode="dual")


@pytest.fixture
def sweep(tmp_path, snapshots):
    """health() after one real run of the sweeper."""
    def run(*, day=DAY, mode=None, pins=True, listing=True):
        listing_path = tmp_path / "listing.json"
        if listing:
            ListingState(last_success_date=day).save(listing_path)
        evidence = tmp_path / "evidence.json"
        evidence.write_text("{}")
        sweeper = RetentionSweeper(
            daily_bars_store=DailyBarsStore(tmp_path / "bars"), report_path=tmp_path / ret.REPORT_FILENAME,
            listing_state_path=listing_path, snapshot_store=snapshots,
            pin_source=PinSource([str(evidence)]) if pins else None,
            environ={ret.MODE_ENV: mode} if mode else {}, today=lambda: day,
        )
        sweeper.run()
        return sweeper.health()
    return run


def _health(snapshots):
    """The two fields of GET /health the probe reads (services/source_ingestion/main.py)."""
    return {"market_snapshot_store": snapshots.store_mode, "latest_market_snapshot_journal": snapshots.journal_stats()}


@pytest.fixture
def serve(monkeypatch):
    servers = []

    def start(retention, health):
        payloads = {"/api/source-ingest/retention": retention, "/health": health}
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append(("GET", self.path))
                payload = payloads.get(self.path)
                body = json.dumps(payload).encode()
                self.send_response(500 if payload is None else 200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                requests.append(("POST", self.path))
                self.send_error(405)

            def log_message(self, *_):
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        servers.append(server)
        monkeypatch.setenv("ACCEPTANCE_SOURCE_INGEST_URL", f"http://127.0.0.1:{server.server_port}")
        return requests

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def test_passes_on_a_real_dry_run_report_with_dual_snapshots(sweep, snapshots, serve, capsys):
    requests = serve(sweep(), _health(snapshots))
    assert probe.main() == 0
    out = capsys.readouterr().out
    assert f"passed: run_date {DAY}" in out
    assert all(f"{name}: would delete rows 0" in out for name in ret.STORES)
    assert requests == [("GET", "/api/source-ingest/retention"), ("GET", "/health")]


@pytest.mark.parametrize("mode", ["dry_run", "enforce"])
def test_only_a_dry_run_can_supply_cutover_evidence(sweep, snapshots, serve, mode):
    report = sweep(mode=mode)
    requests = serve(report, _health(snapshots))
    script = Path(__file__).parent / "probes" / "source-retention-dry-run"
    state = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=10)
    assert state.returncode == 0 and f"mode {mode}" in state.stdout
    assert ("keyed: deleted rows 0" if mode == "enforce" else "keyed: would delete rows 0") in state.stdout
    strict = subprocess.run([sys.executable, "-m", "acceptance.retention_dry_run"],
                            capture_output=True, text=True, timeout=10)
    assert strict.returncode == (1 if mode == "enforce" else 0)
    assert bool(probe.retention_problems(report)) == (mode == "enforce")
    assert requests == [("GET", "/api/source-ingest/retention"), ("GET", "/health")] * 2


@pytest.mark.parametrize("change", [
    {"last_run_status": "partial"}, {"last_run_status": "failed"}, {"last_run_status": "blocked"},
    {"last_run_mode": "dry_run"}, {"mode": "dry_run"}, {"mode_problem": "unknown setting"},
    {"last_run_mode_problem": True}, {"pins_resolved": False}, {"pins_resolved": 1},
    {"alarm": "retention_not_run_for_2_trading_days"}, {"alarm": "volume_components_capacity_full"},
    {"warrant_step": {"status": "blocked"}},
])
def test_enforcement_needs_a_healthy_matching_report(sweep, snapshots, serve, change):
    serve(sweep(mode="enforce") | change, _health(snapshots))
    assert probe.main() == 1


@pytest.mark.parametrize("change", [
    {"deleted_rows": True}, {"deleted_partitions": -1}, {"deleted_bytes": None},
    {"would_delete_rows": "1"}, {"blocked": "busy"}, {"refused": "over limit"}, {"note": "unavailable"},
])
def test_enforcement_checks_all_store_fields(sweep, snapshots, serve, change):
    report = sweep(mode="enforce")
    report["stores"]["volume_components"].update(change)
    serve(report, _health(snapshots))
    assert probe.main() == 1


def test_enforcement_still_requires_matching_snapshots(sweep, snapshots, serve):
    health = _health(snapshots)
    health["latest_market_snapshot_journal"]["snapshot_current"]["mismatch_count"] = 1
    serve(sweep(mode="enforce"), health)
    assert probe.main() == 1


def test_dry_run_cannot_claim_deletions(sweep, snapshots, serve):
    report = sweep()
    report["stores"]["keyed"]["deleted_rows"] = 1
    serve(report, _health(snapshots))
    assert probe.main(require_dry_run=True) == 1


def test_store_names_match_the_sweeper():
    assert probe.STORES == ret.STORES


def test_unknown_mode_falls_back_but_must_fail_readback(sweep, snapshots, serve, capsys):
    raw = "invalid-setting-" + "x" * 3000
    mode, problem = ret.sweep_mode({ret.MODE_ENV: raw})
    report = sweep(mode=raw)
    assert report["mode"] == report["last_run_mode"] == mode == "dry_run"
    assert problem and report["mode_problem"] == problem
    requests = serve(report, _health(snapshots))
    assert probe.main() == 1
    out = capsys.readouterr().out
    assert "mode_problem" in out and "invalid-setting" not in out
    assert len(out) < 2000
    assert requests == [("GET", "/api/source-ingest/retention"), ("GET", "/health")]


def test_probe_entrypoint_only_reads_the_two_endpoints(sweep, snapshots, serve):
    requests = serve(sweep(mode="mistyped"), _health(snapshots))
    script = Path(__file__).parent / "probes" / "source-retention-dry-run"
    result = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=10)
    assert result.returncode == 1
    assert "mode_problem" in result.stdout and "mistyped" not in result.stdout
    assert requests == [("GET", "/api/source-ingest/retention"), ("GET", "/health")]


@pytest.mark.parametrize("day", [
    "2026-12-32", "2026-02-29", "", "not-a-date", "20261228", "2026-W52-5",
    "2026-12-25T00:00:00Z", "2026-12-25 ", "2026-1-2", None, 20261228,
])
def test_invalid_date_neither_passes_nor_skips(sweep, snapshots, serve, capsys, day):
    report = sweep()
    report["last_run_date"] = day
    serve(report, _health(snapshots))
    assert probe.main() == 1
    out = capsys.readouterr().out
    assert "last_run_date" in out and "failed: run_date invalid" in out


@pytest.mark.parametrize("name", ret.STORES)
@pytest.mark.parametrize("field", ["would_delete_rows", "would_delete_partitions", "would_delete_bytes"])
@pytest.mark.parametrize("value", [-1, True, False, 1.0, "1", None, pytest.param(..., id="missing")])
def test_invalid_store_count_fails_readback(sweep, snapshots, serve, capsys, name, field, value):
    report = sweep()
    store = report["stores"][name]
    if value is ...:
        del store[field]
    else:
        store[field] = value
    serve(report, _health(snapshots))
    assert probe.main() == 1
    out = capsys.readouterr().out
    assert f"stores.{name}.{field}" in out
    assert f"{field.removeprefix('would_delete_')} invalid" in out


@pytest.mark.parametrize("day, expected", [
    ("2024-02-29", 77), ("2026-12-23", 77), ("2026-12-25", 0), ("2028-02-29", 0),
])
def test_valid_dates_and_nonzero_counts(sweep, snapshots, serve, capsys, day, expected):
    report = sweep(day=day)
    for store in report["stores"].values():
        store.update(would_delete_rows=3, would_delete_partitions=1, would_delete_bytes=512)
    requests = serve(report, _health(snapshots))
    assert probe.main() == expected
    if expected == 77:
        assert requests == [("GET", "/api/source-ingest/retention")]
    else:
        out = capsys.readouterr().out
        assert f"passed: run_date {day}" in out
        assert all(f"{name}: would delete rows 3, partitions 1, bytes 512" in out for name in ret.STORES)


@pytest.mark.parametrize("alarm", ["retention_report_unreadable", "retention_never_ran"])
@pytest.mark.parametrize("day", ["2026-12-24", DAY])
def test_error_or_contradictory_alarm_cannot_hide_a_report(sweep, snapshots, serve, alarm, day):
    report = sweep(day=day)
    report["alarm"] = alarm
    serve(report, _health(snapshots))
    assert probe.main() == 1


@pytest.mark.parametrize("marker", ["blocked", "refused", "note"])
def test_store_objections_fail_readback(sweep, snapshots, serve, capsys, marker):
    report = sweep()
    report["stores"]["keyed"][marker] = "unavailable"
    serve(report, _health(snapshots))
    assert probe.main() == 1
    assert f"stores.keyed {marker}" in capsys.readouterr().out


def test_snapshot_shadow_error_fails_readback(sweep, snapshots, serve, capsys):
    health = _health(snapshots)
    health["latest_market_snapshot_journal"]["snapshot_current"]["shadow_error"] = "unavailable"
    serve(sweep(), health)
    assert probe.main() == 1
    assert "snapshot_current.shadow_error" in capsys.readouterr().out


@pytest.mark.parametrize("kwargs, expected", [
    ({"pins": False}, "last_run_status is 'blocked'"),
    ({"mode": "delete"}, "mode is 'delete'"),
    ({"listing": False}, "warrant_step is 'blocked'"),  # status is still dry_run
])
def test_real_reports_that_must_not_pass(sweep, snapshots, serve, capsys, kwargs, expected):
    serve(sweep(**kwargs), _health(snapshots))
    assert probe.main() == 1
    assert expected in capsys.readouterr().out


def test_failed_sweep_does_not_pass(sweep, snapshots, serve, capsys, monkeypatch):
    def boom(*_args, **_kwargs):
        raise OSError("disk gone")

    monkeypatch.setattr(RetentionSweeper, "_sweep", boom)
    serve(sweep(), _health(snapshots))
    assert probe.main() == 1
    assert "last_run_status is 'failed'" in capsys.readouterr().out


@pytest.mark.parametrize("path, value, expected", [
    (("stores", "keyed", "would_delete_rows"), None, "stores.keyed.would_delete_rows is missing"),
    (("stores", "lineage"), None, "stores.lineage is missing"),
    (("warrant_step",), None, "warrant_step is None"),
    (("last_run_date",), None, "last_run_date is missing"),
])
def test_missing_retention_fields_do_not_pass(sweep, path, value, expected):
    report = sweep()
    target = report
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    assert any(expected in p for p in probe.retention_problems(report))


def test_snapshot_conditions(snapshots, tmp_path):
    good = _health(snapshots)
    assert probe.snapshot_problems(good) == []
    snapshots._mismatch_count = 2
    assert probe.snapshot_problems(_health(snapshots)) == ["snapshot_current.mismatch_count is 2"]
    journal = LatestMarketSnapshotStore(tmp_path / "journal.jsonl", store_mode="journal")
    assert len(probe.snapshot_problems(_health(journal))) == 3  # both mode fields and no mismatch count
    unreadable = json.loads(json.dumps(good))
    unreadable["latest_market_snapshot_journal"]["snapshot_current"] = {"state": "unreadable", "reason": "locked"}
    assert probe.snapshot_problems(unreadable) == ["snapshot_current.mismatch_count is missing (reason: locked)"]
    assert probe.snapshot_problems({})


@pytest.mark.parametrize("missing", ["retention", "health"])
def test_read_failure_does_not_pass(sweep, snapshots, serve, capsys, missing):
    payloads = {"retention": sweep(), "health": _health(snapshots), missing: None}
    serve(payloads["retention"], payloads["health"])
    assert probe.main() == 1
    assert "failed: HTTPError" in capsys.readouterr().out


def test_unreadable_report_file_does_not_pass(sweep, snapshots, serve, tmp_path):
    sweep()
    (tmp_path / ret.REPORT_FILENAME).write_text("{")
    sweeper = RetentionSweeper(daily_bars_store=DailyBarsStore(tmp_path / "bars"),
                               report_path=tmp_path / ret.REPORT_FILENAME, environ={}, today=lambda: DAY)
    serve(sweeper.health(), _health(snapshots))
    assert probe.main() == 1


def test_skips_the_report_of_the_old_container(sweep, snapshots, serve):
    requests = serve(sweep(day="2026-12-24", pins=False), _health(snapshots))
    assert probe.main() == 77
    assert requests == [("GET", "/api/source-ingest/retention")]


def test_skips_when_retention_never_ran(snapshots, serve, tmp_path):
    sweeper = RetentionSweeper(daily_bars_store=DailyBarsStore(tmp_path / "bars"),
                               report_path=tmp_path / "none.jsonl", environ={}, today=lambda: DAY)
    serve(sweeper.health(), _health(snapshots))
    assert probe.main() == 77


def test_skips_when_the_url_is_unset(monkeypatch):
    monkeypatch.delenv("ACCEPTANCE_SOURCE_INGEST_URL", raising=False)
    monkeypatch.delenv("SOURCE_INGEST_API_URL", raising=False)
    assert probe.main() == 77
