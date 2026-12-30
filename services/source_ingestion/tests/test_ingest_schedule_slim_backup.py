"""SOURCE-RECEIPT-SLIM-KEEPS-BACKUP-20261117: the in-service journal rewrite keeps the old file 7 days."""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from services.source_ingestion import scheduler as sched
from services.source_ingestion.scheduler import JsonlIngestScheduleStore
from services.source_ingestion.tests.test_ingest_receipt_snapshot_refs_bounded import (
    _legacy_receipt,
    _mixed_receipt,
    _receipt_row,
)

# dev head this task started from: it already rewrites in place (the candidate hosted ran 2026-11-17).
REWRITE_WITHOUT_BACKUP_SHA = "3f65a8b3e"


def _previous_scheduler_module():
    """The hosted reader at PR time, loaded from git."""
    src = subprocess.run(["git", "show", f"{REWRITE_WITHOUT_BACKUP_SHA}:services/source_ingestion/scheduler.py"],
                         capture_output=True, text=True, cwd=Path(__file__).resolve().parents[3])
    if src.returncode != 0:
        pytest.fail(f"reader {REWRITE_WITHOUT_BACKUP_SHA} is not available from git: {src.stderr.strip()}")
    name = "services.source_ingestion._pre_backup_scheduler"
    module = types.ModuleType(name)
    module.__package__ = "services.source_ingestion"
    sys.modules[name] = module
    exec(compile(src.stdout, "<pre-backup scheduler>", "exec"), module.__dict__)
    return module

NOW = datetime(2026, 11, 17, 3, 0, tzinfo=timezone.utc)
BACKUP = ".pre-migrate.bak"


def _hosted_shape(path: Path, fresh: int = 8, old: int = 4) -> int:
    """Receipts that embed snapshot bodies, `old` of them past the 30 day window (hosted row mix)."""
    with path.open("wb") as handle:
        for index in range(fresh + old):
            payload = _legacy_receipt(index).to_dict()
            if index < old:
                payload["created_at"] = (NOW - timedelta(days=60)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
            else:
                payload["created_at"] = (NOW - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
            handle.write((json.dumps({"schema_version": "ingest_schedule_store.v1", "record_type": "ingest_receipt",
                                      "record_id": payload["ingest_run_id"], "payload": payload},
                                     sort_keys=True, separators=(",", ":")) + "\n").encode())
    return path.stat().st_size


def _open(path: Path, now: datetime = NOW) -> JsonlIngestScheduleStore:
    # Drive the first-load rewrite with a pinned clock.
    real = JsonlIngestScheduleStore._slim_journal_unlocked

    def pinned(self, *, now: datetime | None = None):
        return real(self, now=now or NOW_HOLDER["now"])

    NOW_HOLDER["now"] = now
    JsonlIngestScheduleStore._slim_journal_unlocked = pinned
    try:
        return JsonlIngestScheduleStore(path)
    finally:
        JsonlIngestScheduleStore._slim_journal_unlocked = real


NOW_HOLDER: dict = {"now": NOW}


def _files(path: Path) -> set[str]:
    return {p.name for p in path.parent.iterdir() if p.name != path.name + ".lock"}


def test_reproduce_hosted_deployed_rewrite_left_no_copy(tmp_path):
    """Before this task: first load rewrote in place and nothing of the previous file remained."""
    previous = _previous_scheduler_module()
    path = tmp_path / "ingest_schedule.jsonl"
    before = _hosted_shape(path)
    previous.JsonlIngestScheduleStore(path)
    assert path.stat().st_size < before // 5
    assert _files(path) == {path.name}  # no .pre-migrate.bak: the rewrite could not be undone


def test_first_load_keeps_previous_file_by_hard_link_and_states_the_plan(tmp_path, caplog):
    path = tmp_path / "ingest_schedule.jsonl"
    before = _hosted_shape(path)
    original_bytes = path.read_bytes()
    with caplog.at_level(logging.INFO, logger=sched.logger.name):
        store = _open(path)
    backup = path.with_name(path.name + BACKUP)
    assert backup.read_bytes() == original_bytes and backup.stat().st_nlink == 1
    assert path.stat().st_size < before // 5
    assert _files(path) == {path.name, backup.name}  # exactly one backup, no stray temp
    plan = store.journal_stats()["last_slim_rewrite"]["plan"]
    assert plan["receipts_to_drop_by_retention"] == 4
    assert plan["receipts_to_compact"] == 12
    assert plan["bytes_before"] == before and plan["bytes_after"] == path.stat().st_size
    message = " ".join(r.getMessage() for r in caplog.records)
    assert "compact 12 receipts, drop 4 by retention" in message and str(before) in message
    info = store.journal_stats()["rewrite_backup"]
    assert info["bytes"] == before  # extra disk held == journal size before the rewrite, no more
    assert info["expires_at"] == (datetime.fromtimestamp(backup.stat().st_mtime, timezone.utc)
                                  + timedelta(days=7)).isoformat()
    assert datetime.fromisoformat(info["created_at"]) == NOW


def test_backup_expires_after_seven_days_and_never_earlier(tmp_path):
    path = tmp_path / "ingest_schedule.jsonl"
    _hosted_shape(path)
    store = _open(path)
    backup = path.with_name(path.name + BACKUP)
    assert sched.DEFAULT_RECEIPT_BACKUP_KEEP_DAYS == 7
    store.enforce_retention(now=NOW + timedelta(days=7) - timedelta(seconds=1))
    assert backup.exists()
    store.enforce_retention(now=NOW + timedelta(days=7))
    assert not backup.exists()
    assert store.journal_stats()["rewrite_backup"] is None


def test_keep_days_is_one_named_setting(tmp_path, monkeypatch):
    monkeypatch.setenv(sched.RECEIPT_BACKUP_KEEP_DAYS_ENV, "2")
    path = tmp_path / "ingest_schedule.jsonl"
    _hosted_shape(path)
    store = _open(path)
    store.enforce_retention(now=NOW + timedelta(days=1, hours=23))
    assert path.with_name(path.name + BACKUP).exists()
    store.enforce_retention(now=NOW + timedelta(days=2))
    assert not path.with_name(path.name + BACKUP).exists()


def test_later_rewrite_does_not_replace_existing_backup(tmp_path):
    path = tmp_path / "ingest_schedule.jsonl"
    _hosted_shape(path)
    original = path.read_bytes()
    _open(path)
    backup = path.with_name(path.name + BACKUP)
    # More legacy rows arrive and are rewritten while the first backup is still inside its window.
    with path.open("ab") as handle:
        for row in _legacy_rows(100, 3):
            handle.write(row)
    _open(path, now=NOW + timedelta(days=3))
    assert backup.read_bytes() == original  # oldest complete copy survives the whole window
    assert len([p for p in path.parent.iterdir() if p.name.endswith(BACKUP)]) == 1


def _legacy_rows(start: int, count: int) -> list[bytes]:
    rows = []
    for index in range(start, start + count):
        receipt = _legacy_receipt(index)
        rows.append((json.dumps({"schema_version": "ingest_schedule_store.v1", "record_type": "ingest_receipt",
                                 "record_id": receipt.ingest_run_id, "payload": receipt.to_dict()},
                                sort_keys=True, separators=(",", ":")) + "\n").encode())
    return rows


def test_rollback_by_rename_is_read_by_new_and_previous_reader(tmp_path):
    previous = _previous_scheduler_module()
    path = tmp_path / "ingest_schedule.jsonl"
    _hosted_shape(path)
    _open(path)
    backup = path.with_name(path.name + BACKUP)
    os.replace(backup, path)  # the documented rollback
    restored_bytes = path.read_bytes()
    old_view = previous.JsonlIngestScheduleStore(path, retention_days=0)  # keep every receipt
    assert len(old_view._receipts) == 12  # all rows incl. the ones retention dropped
    path.write_bytes(restored_bytes)
    # The new store reads the restored file too (it rewrites again, keeping a fresh backup).
    restored = _open(path, now=NOW + timedelta(days=1))
    assert set(restored._receipts) <= set(old_view._receipts)
    assert {r for r in old_view._receipts if r not in restored._receipts} == {
        f"ingest-legacy-{i:04d}" for i in range(4)}


def test_crash_between_hard_link_and_rename_leaves_a_complete_journal_and_backup(tmp_path, monkeypatch):
    path = tmp_path / "ingest_schedule.jsonl"
    _hosted_shape(path)
    original = path.read_bytes()

    class Crash(BaseException):
        pass

    def crash(*_a, **_k):
        raise Crash()

    with monkeypatch.context() as patch:
        patch.setattr(sched.os, "replace", crash)
        with pytest.raises(Crash):
            _open(path)
    backup = path.with_name(path.name + BACKUP)
    assert path.read_bytes() == original and backup.read_bytes() == original  # both complete
    # Restart: the stale temp is discarded, the existing backup stays, and the rewrite completes.
    store = _open(path)
    assert backup.read_bytes() == original
    assert path.stat().st_size < len(original) // 5
    assert not path.with_name(path.name + ".slim.tmp").exists()
    assert len(store._receipts) == 8


def test_low_free_disk_skips_the_rewrite_with_a_readable_reason(tmp_path, monkeypatch):
    path = tmp_path / "ingest_schedule.jsonl"
    before = _hosted_shape(path)
    original = path.read_bytes()
    real = sched.shutil.disk_usage
    monkeypatch.setattr(sched.shutil, "disk_usage",
                        lambda p: real(p)._replace(free=before + sched.rewrite_free_margin_bytes() - 1))
    store = _open(path)
    assert path.read_bytes() == original and _files(path) == {path.name}
    slim = store.journal_stats()["last_slim_rewrite"]
    assert slim["rewritten"] is False and "free disk" in slim["skipped_reason"]
    # replay still compacts in memory, so the service stays usable
    assert "closes" not in json.dumps(store.get_receipt("ingest-legacy-0011").evidence_refs)


def test_no_backup_is_made_when_nothing_needs_rewriting(tmp_path):
    path = tmp_path / "ingest_schedule.jsonl"
    path.write_bytes(b"".join(_legacy_rows(0, 2)))
    _open(path)
    path.with_name(path.name + BACKUP).unlink()
    _open(path)
    assert _files(path) == {path.name}


RETENTION_NOW = datetime(2026, 12, 28, tzinfo=timezone.utc)
OLD = "2026-10-01T00:00:00Z"


def _write_receipt(store, run_id, created, *, paired=True, started=None, status="completed", connector="market"):
    started = started or created
    finished = created if status == "completed" else None
    if paired:
        store.upsert_run(sched.IngestRun(
            ingest_run_id=run_id, connector_id=connector, source_type="market", trigger_type="scheduled",
            trace_id=run_id, status=status, started_at=started, finished_at=finished,
        ))
    store.upsert_receipt(sched.IngestReceipt(
        ingest_run_id=run_id, connector_id=connector, trigger_type="scheduled", trace_id=run_id,
        status=status, started_at=started, finished_at=finished, created_at=created,
        raw_count=0, normalized_count=0, rejected_count=0, watermark=None, source_timestamp=None,
    ))


def _check_retention(store, expected, *, now=RETENTION_NOW, pins=()):
    before = {r.ingest_run_id for r in store.list_receipts()}
    scan = sched.scan_journal(store.path, retention_days=30, now=now, extra_pinned_run_ids=pins)
    store.retention_days = 30
    stats = store.enforce_retention(now=now)
    reopened = JsonlIngestScheduleStore(store.path, retention_days=0)
    kept = {r.ingest_run_id for r in reopened.list_receipts()}
    assert (before - scan.drop_ids, kept) == (expected, expected)
    assert stats["expired_rows"] == len(before - expected)


@pytest.mark.parametrize("paired", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
def test_retention_compares_instants_at_thirty_days(tmp_path, paired, reverse):
    store = JsonlIngestScheduleStore(tmp_path / "schedule.jsonl", retention_days=0)
    rows = [
        ("one", "2026-11-28T00:00:00Z"),
        ("two", "2026-11-27T19:00:00-05:00"),
        ("three", "2026-11-28T07:59:59+08:00"),
        ("four", "2026-11-27T23:59:59Z"),
    ]
    for run_id, stamp in reversed(rows) if reverse else rows:
        _write_receipt(store, run_id, stamp, paired=paired)
    if paired:
        _write_receipt(store, "new", "2026-12-27T00:00:00Z")
    _check_retention(store, {"one", "two", "new"} if paired else {"one", "two"})


@pytest.mark.parametrize("reverse", [False, True])
def test_retention_preserves_microseconds_with_an_offset_clock(tmp_path, reverse):
    store = JsonlIngestScheduleStore(tmp_path / "schedule.jsonl", retention_days=0)
    now = datetime.fromisoformat("2026-12-28T08:00:00.500000+08:00")
    rows = [
        ("before", "2026-11-28T08:00:00.499999+08:00"),
        ("equal", "2026-11-27T19:00:00.500000-05:00"),
        ("after", "2026-11-28T00:00:00.500001Z"),
    ]
    for run_id, stamp in reversed(rows) if reverse else rows:
        _write_receipt(store, run_id, stamp)
    # Avoid the newest-run pin masking an early expiry.
    _write_receipt(store, "new", "2026-12-27T00:00:00Z")
    _check_retention(store, {"equal", "after", "new"}, now=now)


@pytest.mark.parametrize("reverse", [False, True])
def test_retention_pins_all_latest_starts_and_uncertain_runs(tmp_path, reverse):
    store = JsonlIngestScheduleStore(tmp_path / "schedule.jsonl", retention_days=0)
    rows = [
        ("earlier", "2026-10-01T07:59:59.999999+08:00"),
        ("latest", "2026-09-30T19:00:00-05:00"),
        ("tied", OLD),
        ("invalid", "bad"),
        ("naive", "2026-09-01T00:00:00"),
    ]
    for run_id, started in reversed(rows) if reverse else rows:
        _write_receipt(store, run_id, OLD, started=started)
    _write_receipt(store, "other", "2026-09-01T00:00:00Z", connector="other")
    _check_retention(store, {"latest", "tied", "invalid", "naive", "other"})


def test_retention_keeps_unknown_receipt_times_and_ignores_nested_dates(tmp_path):
    path = tmp_path / "schedule.jsonl"
    store = JsonlIngestScheduleStore(path, retention_days=0)
    invalid = {
        "empty": "", "naive": "2026-10-01T00:00:00", "date": "2026-10-01",
        "bad": "2026-02-30T00:00:00Z", "bad-offset": "2026-10-01T00:00:00+00:60",
        "overflow": "0001-01-01T00:00:00+08:00",
    }
    for run_id, stamp in invalid.items():
        _write_receipt(store, run_id, stamp, started=OLD, paired=False)
    _write_receipt(store, "expired", OLD, paired=False)
    _write_receipt(store, "missing", OLD, paired=False)
    rows = path.read_bytes().splitlines(keepends=True)
    last = json.loads(rows.pop())
    del last["payload"]["created_at"]
    last["payload"]["evidence_refs"] = {"created_at": OLD}
    path.write_bytes(b"".join(rows) + (json.dumps(last, sort_keys=True, separators=(",", ":")) + "\n").encode())
    assert not sched.scan_journal(path, retention_days=30, now=RETENTION_NOW.replace(tzinfo=None)).drop_ids
    _check_retention(JsonlIngestScheduleStore(path, retention_days=0), set(invalid) | {"missing"})


def test_retention_keeps_each_pin_independently_of_newest_run(tmp_path):
    pins = ("external",)
    store = JsonlIngestScheduleStore(tmp_path / "schedule.jsonl", retention_days=0, pinned_run_ids=lambda: pins)
    for run_id in ("watermark", "frontier", "external", "expired"):
        _write_receipt(store, run_id, OLD)
    _write_receipt(store, "open", OLD, status="fetching")
    _write_receipt(store, "newest", "2026-10-02T00:00:00Z")
    store.update_watermark(sched.SourceWatermark("market", "market", "v", OLD, last_ingest_run_id="watermark"))
    item = store.enqueue_frontier(connector_id="market", trace_id="trace")
    store.claim_frontier(item.frontier_id)
    store.complete_frontier(item.frontier_id, ingest_run_id="frontier")
    _check_retention(store, {"watermark", "frontier", "external", "open", "newest"}, pins=pins)


@pytest.mark.parametrize("now,days", [
    (datetime.min.replace(tzinfo=timezone.utc), 30),
    (RETENTION_NOW, 10**12),
])
def test_retention_keeps_receipts_when_cutoff_predates_datetime_range(tmp_path, now, days):
    path = tmp_path / "schedule.jsonl"
    store = JsonlIngestScheduleStore(path, retention_days=0)
    _write_receipt(store, "old", OLD, paired=False)
    before = path.read_bytes()
    store.retention_days = days
    assert not sched.scan_journal(path, retention_days=days, now=now).drop_ids
    assert store.enforce_retention(now=now)["expired_rows"] == 0
    assert path.read_bytes() == before


@pytest.mark.parametrize("case", ["zero", "missing", "malformed"])
def test_retention_disabled_or_unresolved_drops_nothing(tmp_path, case):
    from services.source_ingestion.pin_source import PinSource

    evidence = tmp_path / "pins.json"
    if case == "malformed":
        evidence.write_text("{")
    path = tmp_path / "schedule.jsonl"
    store = JsonlIngestScheduleStore(path, retention_days=0,
                                     pinned_run_ids=None if case == "zero" else PinSource([evidence]).run_ids)
    _write_receipt(store, "old", OLD)
    _write_receipt(store, "new", "2026-10-02T00:00:00Z")
    before = path.read_bytes()
    if case != "zero":
        store.retention_days = 30
    stats = store.enforce_retention(now=RETENTION_NOW)
    if case != "zero":
        assert stats["pin_source"]["retention_dropped_nothing"]
    assert stats["expired_rows"] == 0 and path.read_bytes() == before


@pytest.mark.parametrize("days", [0, 30])
def test_irreducible_oversize_sweep_never_stages_a_rewrite(tmp_path, monkeypatch, days):
    path = tmp_path / "schedule.jsonl"
    receipt = sched.IngestReceipt.from_dict({
        **_legacy_receipt(1).to_dict(), "created_at": OLD,
        "evidence_refs": {"operator_note": "x" * 20000},
        "storage_refs": {"compact_schema": sched.STORAGE_REFS_COMPACT_SCHEMA},
    })
    original = _receipt_row(receipt)
    path.write_bytes(original)
    before = path.stat()

    def unexpected(*args, **kwargs):
        pytest.fail("no-op sweep entered the backup or rewrite path")

    monkeypatch.setattr(sched, "keep_journal_backup", unexpected)
    monkeypatch.setattr(sched.os, "replace", unexpected)
    store = JsonlIngestScheduleStore(path, retention_days=days, pinned_run_ids=lambda: [receipt.ingest_run_id])
    stats = store.enforce_retention(now=RETENTION_NOW)
    assert not stats["rewritten"] and stats["slimmed_rows"] == stats["expired_rows"] == 0
    assert store.journal_stats()["receipt_lines_over_budget"] == 1
    assert path.read_bytes() == original and _files(path) == {path.name}
    assert (path.stat().st_ino, path.stat().st_mtime_ns) == (before.st_ino, before.st_mtime_ns)


def test_v2_rewrite_keeps_old_pin_and_original_backup_after_low_space(tmp_path, monkeypatch):
    path = tmp_path / "schedule.jsonl"
    store = JsonlIngestScheduleStore(path, retention_days=30, pinned_run_ids=lambda: ["pin"])
    payload = _mixed_receipt(50, 32).to_dict()
    original = b"".join(_receipt_row(sched.IngestReceipt.from_dict(
        {**payload, "created_at": OLD, "ingest_run_id": run_id})) for run_id in ("pin", "drop"))
    path.write_bytes(original)
    with monkeypatch.context() as patch:
        real = sched.shutil.disk_usage
        patch.setattr(sched.shutil, "disk_usage", lambda p: real(p)._replace(free=0))
        assert not store.enforce_retention(now=RETENTION_NOW)["rewritten"]
        assert path.read_bytes() == original and _files(path) == {path.name}
        pinned = store.get_receipt("pin")
        assert len(_receipt_row(pinned)) <= sched.RECEIPT_LINE_BUDGET_BYTES
        assert store.journal_stats()["receipt_lines_over_budget"] == 2
    result = store.enforce_retention(now=RETENTION_NOW)
    assert result["rewritten"] and result["slimmed_rows"] == result["expired_rows"] == 1
    assert path.read_bytes() == _receipt_row(pinned)
    assert store.get_receipt("pin") == pinned and store.get_receipt("drop") is None
    assert sched.journal_backup_path(path).read_bytes() == original
    assert not store.enforce_retention(now=RETENTION_NOW)["rewritten"]
