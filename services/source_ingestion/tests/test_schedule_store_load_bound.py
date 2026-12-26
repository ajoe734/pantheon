"""SOURCE-INGEST-COLD-START-WARMUP-RESIDUAL-20261225-DEV: one JSON parse of the schedule journal per start.

With ``retention_days`` 0 nothing expires, so a start only needs to know whether a receipt row is over the line
budget before it replays the journal. The tests compare against the scheduler at ``BASE_SHA``.

The module is also the offline measurement (synthetic journal, not a hosted measurement)::

    python3 -m services.source_ingestion.tests.test_schedule_store_load_bound generate <journal>
    python3 -m services.source_ingestion.tests.test_schedule_store_load_bound measure <journal> <scan|replay|load> \
        [--ref <git sha of scheduler.py>]
"""
from __future__ import annotations

import argparse
import gc
import hashlib
import json
import resource
import subprocess
import sys
import time
import types
from datetime import datetime, timezone
from pathlib import Path

import pytest

from services.source_ingestion import scheduler as sched
from services.source_ingestion.connectors.base import IngestRun, IngestRunStatus

# dev head this task started from.
BASE_SHA = "9721fff70d"


def _scheduler_at(ref: str) -> types.ModuleType:
    """``scheduler.py`` as of ``ref``, loaded from git."""
    src = subprocess.run(["git", "show", f"{ref}:services/source_ingestion/scheduler.py"],
                         capture_output=True, text=True, cwd=Path(__file__).resolve().parents[3])
    if src.returncode != 0:
        pytest.fail(f"scheduler at {ref} is not available from git: {src.stderr.strip()}")
    name = f"services.source_ingestion._scheduler_at_{ref}"
    module = types.ModuleType(name)
    module.__package__ = "services.source_ingestion"
    sys.modules[name] = module
    exec(compile(src.stdout, name, "exec"), module.__dict__)
    return module


def _row(record_type: str, record_id: str, payload: dict) -> bytes:
    entry = {"schema_version": "ingest_schedule_store.v1", "record_type": record_type,
             "record_id": record_id, "payload": payload}
    return (json.dumps(entry, sort_keys=True, separators=(",", ":")) + "\n").encode()


def _receipt(index: int, run_id: str, connector: str, stamp: str, detail: int) -> dict:
    return sched.IngestReceipt(
        ingest_run_id=run_id, connector_id=connector, status="completed", trigger_type="schedule",
        trace_id=f"trace-{index}", started_at=stamp, finished_at=stamp, raw_count=100, normalized_count=100,
        rejected_count=0, watermark=stamp, source_timestamp=stamp, source_timestamp_status="valid",
        created_at=stamp,
        evidence_refs={"evidence_bundle_id": f"bundle-{index}", "source_id_count": 100,
                       "detail": [{"partition": f"date=2026-01-{n % 28 + 1:02d}", "row_count": n,
                                   "sha256": hashlib.sha256(f"{index}:{n}".encode()).hexdigest()}
                                  for n in range(detail)]},
    ).to_dict()


def write_journal(path: Path, *, runs: int, receipts: int, detail: int, side_rows: int) -> None:
    """Rows in write order: each run, its receipt (the first ``receipts`` runs), some watermarks and frontier."""
    every = max(1, runs // side_rows) if side_rows else 0
    with path.open("wb") as handle:
        for index in range(runs):
            connector = f"connector-{index % 24}"
            run_id = f"ingest-{index:012d}"
            stamp = datetime.fromtimestamp(1_790_000_000 + index * 60, timezone.utc).isoformat()
            run = IngestRun(ingest_run_id=run_id, connector_id=connector, source_type="market",
                            trigger_type="schedule", trace_id=f"trace-{index}", started_at=stamp)
            for status in (IngestRunStatus.FETCHING, IngestRunStatus.NORMALIZING,
                           IngestRunStatus.INDEXING, IngestRunStatus.COMPLETED):
                run.transition(status)
            handle.write(_row("ingest_run", run_id, run.to_dict()))
            if index < receipts:
                handle.write(_row("ingest_receipt", run_id, _receipt(index, run_id, connector, stamp, detail)))
            if every and index % every == 0:
                mark = sched.SourceWatermark(connector_id=connector, source_type="market", value=stamp,
                                             updated_at=stamp, last_ingest_run_id=run_id)
                handle.write(_row("source_watermark", connector, mark.to_dict()))
                item = sched.CrawlFrontierItem.new(connector_id=connector, trace_id=f"trace-{index}")
                handle.write(_row("crawl_frontier_item", item.frontier_id, item.to_dict()))


def _projection(store) -> str:
    """Digest of everything a load exposes: runs, watermarks, frontier and receipts, in store order."""
    digest = hashlib.sha256()
    for table in (store._runs, store._watermarks, store._frontier, store._receipts):
        for key, value in table.items():
            digest.update(json.dumps([key, value.to_dict()], sort_keys=True, default=str).encode())
        digest.update(b"|")
    return digest.hexdigest()


def _file_sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


@pytest.fixture()
def journal(tmp_path) -> Path:
    path = tmp_path / "ingest_schedule.jsonl"
    write_journal(path, runs=60, receipts=50, detail=4, side_rows=10)
    return path


def _count_parses(monkeypatch) -> list[int]:
    calls = [0]
    real = json.loads

    def counting(*args, **kwargs):
        calls[0] += 1
        return real(*args, **kwargs)

    # Only the scheduler's own parses: patching the shared ``json`` module would also count lazy imports.
    monkeypatch.setattr(sched, "json", types.SimpleNamespace(
        loads=counting, dumps=json.dumps, JSONDecodeError=json.JSONDecodeError))
    return calls


@pytest.mark.parametrize("pins", [None, lambda: ["ingest-000000000001"]])
def test_start_without_retention_parses_each_row_once(journal, monkeypatch, pins):
    rows = journal.read_bytes().count(b"\n")
    calls = _count_parses(monkeypatch)
    store = sched.JsonlIngestScheduleStore(journal, retention_days=0, pinned_run_ids=pins)
    assert calls[0] == rows
    if pins:
        assert store.journal_stats()["receipt_pin_source"] == {"resolved": True, "pinned_run_id_count": 1}


def test_unresolved_pins_are_reported_and_nothing_is_rescanned(journal, monkeypatch):
    def broken():
        raise OSError("evidence unreadable")

    before = journal.read_bytes()
    calls = _count_parses(monkeypatch)
    store = sched.JsonlIngestScheduleStore(journal, retention_days=30, pinned_run_ids=broken)
    assert calls[0] == before.count(b"\n")
    assert store.journal_stats()["receipt_pin_source"]["resolved"] is False
    assert journal.read_bytes() == before


def test_load_is_identical_to_base_and_journal_untouched(journal):
    before = journal.read_bytes()
    old = _scheduler_at(BASE_SHA).JsonlIngestScheduleStore(journal, retention_days=0)
    new = sched.JsonlIngestScheduleStore(journal, retention_days=0)
    assert _projection(new) == _projection(old)
    assert journal.read_bytes() == before


@pytest.mark.parametrize("torn_tail", [False, True])
def test_oversize_receipts_are_rewritten_as_before(tmp_path, torn_tail):
    """Retention 0 still compacts over-budget receipt rows, byte for byte as the base code does."""
    results = []
    for name, module in (("old", _scheduler_at(BASE_SHA)), ("new", sched)):
        path = tmp_path / name / "ingest_schedule.jsonl"
        path.parent.mkdir()
        payload = _receipt(0, "ingest-big", "connector-0", "2026-01-01T00:00:00+00:00", 1)
        payload["evidence_refs"] = {"source_ids": [f"source-{n:06d}" for n in range(3000)]}
        row = _row("ingest_receipt", "ingest-big", payload)
        assert len(row) > sched.RECEIPT_LINE_BUDGET_BYTES
        path.write_bytes(row + (row[:-1] if torn_tail else b""))
        size = path.stat().st_size
        module.JsonlIngestScheduleStore(path, retention_days=0)
        assert path.stat().st_size < size
        results.append(path.read_bytes())
    assert results[0] == results[1]


def test_corrupt_journal_still_fails_and_is_left_alone(journal):
    journal.write_bytes(journal.read_bytes() + b"not json\n")
    before = journal.read_bytes()
    with pytest.raises(sched.SourceEvidenceError):
        sched.JsonlIngestScheduleStore(journal, retention_days=0)
    assert journal.read_bytes() == before


@pytest.fixture()
def gc_state():
    was_enabled = gc.isenabled()
    yield
    (gc.enable if was_enabled else gc.disable)()


def _record_gc_in_replay(monkeypatch) -> list[bool]:
    seen: list[bool] = []
    real = sched.JsonlIngestScheduleStore._apply_line_unlocked

    def recording(self, line, line_no):
        seen.append(gc.isenabled())
        real(self, line, line_no)

    monkeypatch.setattr(sched.JsonlIngestScheduleStore, "_apply_line_unlocked", recording)
    return seen


@pytest.mark.parametrize("enabled", [True, False])
def test_full_replay_pauses_cyclic_gc_and_restores_it(journal, monkeypatch, gc_state, enabled):
    (gc.enable if enabled else gc.disable)()
    seen = _record_gc_in_replay(monkeypatch)
    sched.JsonlIngestScheduleStore(journal, retention_days=0)
    assert len(seen) == journal.read_bytes().count(b"\n")
    assert not any(seen)
    assert gc.isenabled() is enabled


def test_a_failed_replay_restores_cyclic_gc(journal, gc_state):
    gc.enable()
    journal.write_bytes(journal.read_bytes() + b"not json\n")
    with pytest.raises(sched.SourceEvidenceError):
        sched.JsonlIngestScheduleStore(journal, retention_days=0)
    assert gc.isenabled()


def test_tail_catch_up_leaves_cyclic_gc_on(journal, monkeypatch, gc_state):
    gc.enable()
    store = sched.JsonlIngestScheduleStore(journal, retention_days=0)
    writer = sched.JsonlIngestScheduleStore(journal, retention_days=0)
    mark = sched.SourceWatermark(connector_id="connector-tail", source_type="market", value="v",
                                 updated_at="2026-12-26T00:00:00Z", last_ingest_run_id="ingest-000000000001")
    writer.update_watermark(mark)
    seen = _record_gc_in_replay(monkeypatch)
    assert store.get_watermark("connector-tail") is not None
    assert seen == [True]


def _status_kib(field: str) -> int:
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith(field + ":"):
            return int(line.split()[1])
    return 0


def _measure(path: Path, phase: str, ref: str | None) -> dict:
    """Run one phase in this (fresh) process. ``ru_maxrss`` is the process peak, imports included."""
    module = _scheduler_at(ref) if ref else sched
    baseline = _status_kib("VmRSS")
    if phase == "replay":
        module.JsonlIngestScheduleStore._slim_journal_unlocked = lambda self, **_: {}
    sha_before = _file_sha256(path)
    wall, cpu = time.perf_counter(), time.process_time()
    if phase == "scan":
        module.scan_journal(path, retention_days=0)
        store = None
    else:
        store = module.JsonlIngestScheduleStore(path, retention_days=0)
    out = {"phase": phase, "ref": ref or "worktree", "seconds": round(time.perf_counter() - wall, 3),
           "cpu_seconds": round(time.process_time() - cpu, 3), "rss_before_kib": baseline,
           "peak_rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss}
    if store is not None:
        out.update(runs=len(store._runs), receipts=len(store._receipts), projection_sha256=_projection(store))
    sha_after = _file_sha256(path)
    out.update(journal_bytes=path.stat().st_size, journal_sha256=sha_after, journal_unchanged=sha_before == sha_after)
    return out


def main() -> None:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    generate = commands.add_parser("generate")
    generate.add_argument("path", type=Path)
    generate.add_argument("--runs", type=int, default=33875)
    generate.add_argument("--receipts", type=int, default=33845)
    generate.add_argument("--detail", type=int, default=55)
    generate.add_argument("--side-rows", type=int, default=2000)
    measure = commands.add_parser("measure")
    measure.add_argument("path", type=Path)
    measure.add_argument("phase", choices=("scan", "replay", "load"))
    measure.add_argument("--ref")
    args = parser.parse_args()
    if args.command == "generate":
        write_journal(args.path, runs=args.runs, receipts=args.receipts, detail=args.detail, side_rows=args.side_rows)
        print(json.dumps({"journal_bytes": args.path.stat().st_size}))
    else:
        print(json.dumps(_measure(args.path, args.phase, args.ref)))


if __name__ == "__main__":
    main()
