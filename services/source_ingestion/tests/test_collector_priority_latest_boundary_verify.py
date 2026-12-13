"""COLLECTOR-INTAKE-PRIORITY-LATEST-BOUNDARY-VERIFY-20261202 regressions.

Verifies caught-up empty pulls on priority-latest TWSE/TPEx ``tw_price_daily``
``run-*`` bundles whose unchanged items live in an earlier verified bundle for
the same trade date, while remaining fail-closed against tampering, missing
local raw files, cross-trade-date/unverified bundles, and non-priority sources.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from services.foundation import DeadLetterQueue
from services.source_ingestion import IngestManager
from services.source_ingestion.configured import ConfiguredConnectorFetcher, JsonlConfiguredConnectorStore
from services.source_ingestion.connectors import collector_bundle as cb
from services.source_ingestion.connectors.collector_bundle import (
    COLLECTOR_BUNDLE_ADAPTER_TOKEN,
    CollectorBundleAdapter,
    compute_bundle_sha256,
)
from services.source_ingestion.scheduler import IngestionScheduler, JsonlIngestScheduleStore
from services.source_ingestion.tests.test_collector_bundle_connector import (
    HOST,
    _CountingTransport,
    _intake_bundle,
)

TWSE = "collector-tw-twse-price-history"
TPEX = "collector-tw-tpex-price-history"
TRADE_DATE = "2026-12-02"


@pytest.fixture(autouse=True)
def _clean_memos():
    for memo in (cb._METADATA_CACHE, cb._PRIORITY_TRADE_DATE_MEMO, cb._PRIORITY_DELIVERED_MEMO):
        memo.clear()
    yield
    for memo in (cb._METADATA_CACHE, cb._PRIORITY_TRADE_DATE_MEMO, cb._PRIORITY_DELIVERED_MEMO):
        memo.clear()


def _make_price_bundle(
    source: str,
    *,
    run_id: str,
    entry_date: str,
    trade_date: str,
    finished_at: str,
    count: int = 8,
    changed_indices: tuple[int, ...] = (),
    change_delta: float = 1.0,
    drop_indices: tuple[int, ...] = (),
    status: str = "complete",
    manifest_trade_date: str | None = None,
) -> tuple[dict[str, bytes], dict[str, str]]:
    exchange = "TPEX" if source == TPEX else "TWSE"
    files, entry = _intake_bundle(source, count, "tw_price_daily", exchange, trade_date, newest=True)
    old_base = f"bundles/{source}/{entry['date']}/{entry['run_id']}"
    base = f"bundles/{source}/{entry_date}/{run_id}"
    files = {k.replace(old_base, base): v for k, v in files.items()}
    manifest = json.loads(files[f"{base}/manifest.json"])
    rows = [json.loads(line) for line in files[f"{base}/items.jsonl"].splitlines()]

    kept_items = []
    kept_rows = []
    for idx, (item, row) in enumerate(zip(manifest["items"], rows)):
        if idx in drop_indices:
            files.pop(f"{base}/{item['raw_path']}", None)
            continue
        row["fetched_at"] = finished_at
        if idx in changed_indices:
            old_raw_key = f"{base}/{item['raw_path']}"
            body = json.loads(files.pop(old_raw_key))
            new_close = float(body["record"]["close"]) + change_delta
            body["record"]["close"] = new_close
            raw = json.dumps(body, ensure_ascii=False, sort_keys=True).encode("utf-8")
            new_sha = hashlib.sha256(raw).hexdigest()
            item = {
                **item,
                "content_sha256": new_sha,
                "bytes": len(raw),
                "raw_path": f"raw/{new_sha}.json",
            }
            files[f"{base}/{item['raw_path']}"] = raw
            row["close"] = new_close
        kept_items.append(item)
        kept_rows.append(row)

    manifest.update(
        run_id=run_id,
        started_at=finished_at,
        finished_at=finished_at,
        status=status,
        items=kept_items,
        bundle_sha256=compute_bundle_sha256([m["content_sha256"] for m in kept_items]),
    )
    if manifest_trade_date is not None:
        manifest["trade_date"] = manifest_trade_date
    files[f"{base}/manifest.json"] = json.dumps(manifest).encode("utf-8")
    files[f"{base}/items.jsonl"] = b"\n".join(json.dumps(r).encode("utf-8") for r in kept_rows)
    entry = {
        "source_id": source,
        "date": entry_date,
        "run_id": run_id,
        "finished_at": finished_at,
        "status": status,
        "bundle_sha256": manifest["bundle_sha256"],
    }
    return files, entry


class _PriceWorld:
    """Drives real ConfiguredConnectorFetcher + IngestionScheduler + DeadLetterQueue."""

    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        source: str,
        *,
        cadence_seconds: int = 600,
        max_records: int = 1000,
        max_attempts: int = 2,
    ) -> None:
        self.tmp = tmp_path
        self.source = source
        self.connector_id = source
        self.raw_root = tmp_path / "market_data_store"
        self.files: dict[str, bytes] = {}
        self.entries: list[dict[str, str]] = []
        self.transport = _CountingTransport(self.files)
        self.max_attempts = max_attempts
        self.now = datetime(2026, 12, 2, 12, 30, tzinfo=timezone.utc)

        monkeypatch.setenv("SOURCE_INGEST_DATA_DIR", str(tmp_path))
        monkeypatch.setattr(CollectorBundleAdapter, "_transport", lambda _self: self.transport)
        real_observed = cb.observed_from_collector_status
        monkeypatch.setattr(
            cb,
            "observed_from_collector_status",
            lambda *a, **kw: real_observed(*a, **{**kw, "now": self.now}),
        )

        self.adapter_cfg = {
            "source_id": source,
            "source_type": "market",
            "dataset": "tw_price_daily",
            "attribution_required": True,
            "cadence_seconds": cadence_seconds,
            "host": HOST,
            "raw_root": str(self.raw_root),
            "max_records": max_records,
        }
        adapter = self.make_adapter()
        self.store = JsonlConfiguredConnectorStore(tmp_path / "configured.jsonl")
        self.store.upsert_config(
            adapter.connector(),
            {
                "mode": "provider_owned_adapter",
                "adapter": COLLECTOR_BUNDLE_ADAPTER_TOKEN,
                "adapter_config": self.adapter_cfg,
                "max_records": max_records,
            },
        )
        self.dlq_path = tmp_path / "source_ingest_dlq.jsonl"
        self.schedule_path = tmp_path / "schedule.jsonl"

    def make_adapter(self) -> CollectorBundleAdapter:
        return CollectorBundleAdapter(
            connector_id=self.connector_id,
            source_id=self.source,
            source_type="market",
            dataset="tw_price_daily",
            attribution_required=True,
            cadence_seconds=int(self.adapter_cfg["cadence_seconds"]),
            host=HOST,
            raw_root=str(self.raw_root),
            max_records=int(self.adapter_cfg["max_records"]),
            transport=self.transport,
        )

    def publish(self, files: dict[str, bytes], entry: dict[str, str]) -> None:
        self.files.update(files)
        self.entries = [e for e in self.entries if e["run_id"] != entry["run_id"]] + [entry]
        self.files["bundles/index.json"] = json.dumps({"bundles": self.entries}).encode("utf-8")
        latest = max(self.entries, key=lambda e: (e["finished_at"], e["run_id"]))
        self.files["status.json"] = json.dumps(
            {
                "sources": {
                    self.source: {
                        "status": "ok",
                        "offered": True,
                        "last_run_at": latest["finished_at"],
                        "last_run_id": latest["run_id"],
                        "cadence_seconds": 21600,
                    }
                }
            }
        ).encode("utf-8")
        self.now = datetime.fromisoformat(latest["finished_at"].replace("Z", "+00:00")) + timedelta(minutes=10)

    def run_tick(self):
        self.transport.reads.clear()
        store = JsonlConfiguredConnectorStore(self.store.path)
        manager = IngestManager()
        manager.register_connector(store.get_config(self.connector_id).connector)
        dlq = DeadLetterQueue(self.dlq_path)
        scheduler = IngestionScheduler(
            manager=manager,
            store=JsonlIngestScheduleStore(self.schedule_path),
            dead_letter_queue=dlq,
            max_attempts=self.max_attempts,
        )
        return scheduler.run_once(
            connector_id=self.connector_id,
            trace_id="trace-boundary-verify",
            fetch_batch=lambda watermark: ConfiguredConnectorFetcher(store).fetch_batch(
                self.connector_id, watermark, trace_id="trace-boundary-verify"
            ),
        )

    def fetch_state(self) -> dict:
        return JsonlConfiguredConnectorStore(self.store.path).get_fetch_state(self.connector_id)

    def dlq_entries(self) -> list:
        return list(DeadLetterQueue(self.dlq_path).entries())

    def bundle_dir(self, entry_date: str, run_id: str) -> Path:
        return (
            self.raw_root
            / "raw"
            / self.connector_id
            / "tw_price_daily"
            / f"date={entry_date}"
            / f"bundle-{run_id}"
        )


def _ingest_close_then_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    *,
    count: int = 8,
    changed_indices: tuple[int, ...] = (1, 5),
    drop_indices: tuple[int, ...] = (),
    run_entry_date: str = TRADE_DATE,
    run_finished_at: str = "2026-12-02T12:20:30Z",
    run_id: str = "run-20261202T122030Z",
) -> tuple[_PriceWorld, dict[str, str], dict[str, str]]:
    world = _PriceWorld(tmp_path, monkeypatch, source)
    close_files, close_entry = _make_price_bundle(
        source,
        run_id=f"close-{TRADE_DATE}-1500",
        entry_date=TRADE_DATE,
        trade_date=TRADE_DATE,
        finished_at=f"{TRADE_DATE}T07:05:00Z",
        count=count,
    )
    world.publish(close_files, close_entry)
    first = world.run_tick()
    assert first.run.status.value == "completed"
    assert first.run.raw_count == count
    assert first.watermark.value == f"{TRADE_DATE}T07:05:00Z#close-{TRADE_DATE}-1500"
    assert not world.dlq_entries()

    run_files, run_entry = _make_price_bundle(
        source,
        run_id=run_id,
        entry_date=run_entry_date,
        trade_date=TRADE_DATE,
        finished_at=run_finished_at,
        count=count,
        changed_indices=changed_indices,
        drop_indices=drop_indices,
    )
    world.publish(run_files, run_entry)
    second = world.run_tick()
    assert second.run.status.value == "completed"
    assert second.run.raw_count == len(changed_indices)
    assert second.watermark.value == f"{run_finished_at}#{run_id}"
    assert not world.dlq_entries()
    return world, close_entry, run_entry


@pytest.mark.parametrize("source", [TWSE, TPEX], ids=["twse", "tpex"])
def test_caught_up_empty_pull_after_priority_latest_run_verifies_without_dlq_or_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    world, close_entry, run_entry = _ingest_close_then_run(
        tmp_path, monkeypatch, source, count=10, changed_indices=(1, 6), drop_indices=(9,)
    )
    run_dir = world.bundle_dir(TRADE_DATE, run_entry["run_id"])
    close_dir = world.bundle_dir(TRADE_DATE, close_entry["run_id"])
    before_run_files = sorted(p.name for p in run_dir.iterdir())
    before_all_files = sorted(str(p.relative_to(world.raw_root)) for p in world.raw_root.rglob("*") if p.is_file())
    # Only the 2 changed raw files + manifest.json + persisted_boundary.json exist in run_dir.
    assert len(before_run_files) == 4
    assert len([p for p in close_dir.iterdir() if p.suffix == ".json" and p.name not in {"manifest.json", "persisted_boundary.json"}]) == 10

    empty = world.run_tick()
    assert empty.run.status.value == "completed", world.fetch_state()
    assert empty.run.raw_count == 0
    assert empty.records == ()
    assert empty.watermark.value == f"{run_entry['finished_at']}#{run_entry['run_id']}"
    assert empty.dlq_entries == ()
    assert world.dlq_entries() == []

    outcome = world.fetch_state()["collector_outcome"]
    assert outcome["no_new_data"] is True
    assert outcome["observed"]["health_state"] == "healthy"
    assert "collector_consumed_boundary_unverified" not in outcome["observed"]["reasons"]
    # Zero network raw reads, zero file copies, zero new state/index files.
    assert not any("/raw/" in path for path in world.transport.reads)
    assert sorted(p.name for p in run_dir.iterdir()) == before_run_files
    assert sorted(str(p.relative_to(world.raw_root)) for p in world.raw_root.rglob("*") if p.is_file()) == before_all_files


def test_zero_change_and_cross_utc_date_and_chained_runs_verify_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, _, run1 = _ingest_close_then_run(
        tmp_path, monkeypatch, TPEX, count=8, changed_indices=(1, 4)
    )
    # Second run changes 2 other items on the next UTC day (same trade date).
    run2_files, run2 = _make_price_bundle(
        TPEX,
        run_id="run-20261203T002030Z",
        entry_date="2026-12-03",
        trade_date=TRADE_DATE,
        finished_at="2026-12-03T00:20:30Z",
        count=8,
        changed_indices=(1, 4, 2, 7),
        change_delta=1.0,
    )
    world.publish(run2_files, run2)
    r2 = world.run_tick()
    assert r2.run.status.value == "completed" and r2.run.raw_count == 2
    assert len(list(world.bundle_dir("2026-12-03", run2["run_id"]).iterdir())) == 4  # 2 raw + manifest + boundary

    # Third run on next UTC day changes 0 items (0 raw files in its own directory).
    run3_files, run3 = _make_price_bundle(
        TPEX,
        run_id="run-20261203T062030Z",
        entry_date="2026-12-03",
        trade_date=TRADE_DATE,
        finished_at="2026-12-03T06:20:30Z",
        count=8,
        changed_indices=(1, 4, 2, 7),
        change_delta=1.0,
    )
    world.publish(run3_files, run3)
    r3 = world.run_tick()
    assert r3.run.status.value == "completed" and r3.run.raw_count == 0
    assert sorted(p.name for p in world.bundle_dir("2026-12-03", run3["run_id"]).iterdir()) == [
        "manifest.json",
        "persisted_boundary.json",
    ]

    empty = world.run_tick()
    assert empty.run.status.value == "completed", world.fetch_state()
    assert empty.dlq_entries == ()
    assert world.dlq_entries() == []
    assert world.fetch_state()["collector_outcome"]["no_new_data"] is True
    assert not any("/raw/" in path for path in world.transport.reads)


@pytest.mark.parametrize("tamper_where", ["close_wrong_sha", "close_wrong_size", "run_wrong_sha", "run_wrong_size"])
def test_tampered_stored_raw_file_still_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tamper_where: str
) -> None:
    world, close_entry, run_entry = _ingest_close_then_run(
        tmp_path, monkeypatch, TWSE, count=6, changed_indices=(0, 3)
    )
    close_dir = world.bundle_dir(TRADE_DATE, close_entry["run_id"])
    run_dir = world.bundle_dir(TRADE_DATE, run_entry["run_id"])
    run_manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    if tamper_where.startswith("close_"):
        # Item index 2 is unchanged and verified from close_dir.
        target_name = Path(run_manifest["items"][2]["raw_path"]).name
        target = close_dir / target_name
    else:
        # Item index 0 was changed and stored in run_dir.
        target_name = Path(run_manifest["items"][0]["raw_path"]).name
        target = run_dir / target_name

    original = target.read_bytes()
    if tamper_where.endswith("wrong_sha"):
        # Same length, flipped byte so size still matches and only sha fails.
        flipped = bytes([original[0] ^ 0x01]) + original[1:]
        assert len(flipped) == len(original)
        target.write_bytes(flipped)
    else:
        target.write_bytes(original + b" ")

    empty = world.run_tick()
    assert empty.run.status.value == "failed"
    assert len(empty.dlq_entries) == 1
    assert "collector_consumed_boundary_unverified" in world.fetch_state()["last_error"]
    assert world.fetch_state()["collector_outcome"]["no_new_data"] is False


def test_unchanged_item_sha_never_stored_anywhere_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, close_entry, run_entry = _ingest_close_then_run(
        tmp_path, monkeypatch, TPEX, count=6, changed_indices=(1, 4)
    )
    close_dir = world.bundle_dir(TRADE_DATE, close_entry["run_id"])
    run_dir = world.bundle_dir(TRADE_DATE, run_entry["run_id"])
    run_manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    # Remove an unchanged item's raw file from close_dir so its sha has no verified local raw file anywhere.
    unchanged_name = Path(run_manifest["items"][2]["raw_path"]).name
    assert not (run_dir / unchanged_name).exists()
    (close_dir / unchanged_name).unlink()

    empty = world.run_tick()
    assert empty.run.status.value == "failed"
    assert len(empty.dlq_entries) == 1
    assert "collector_consumed_boundary_unverified" in world.fetch_state()["last_error"]


@pytest.mark.parametrize("bad_case", ["different_trade_date", "partial_bundle", "later_bundle", "corrupt_manifest"])
def test_unverified_or_wrong_trade_date_sibling_bundle_cannot_satisfy_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_case: str
) -> None:
    world, close_entry, run_entry = _ingest_close_then_run(
        tmp_path, monkeypatch, TWSE, count=4, changed_indices=(0, 2)
    )
    close_dir = world.bundle_dir(TRADE_DATE, close_entry["run_id"])
    run_dir = world.bundle_dir(TRADE_DATE, run_entry["run_id"])
    run_manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    unchanged_item = run_manifest["items"][1]
    unchanged_name = Path(unchanged_item["raw_path"]).name
    raw_bytes = (close_dir / unchanged_name).read_bytes()
    # Delete the genuine close bundle so only the synthetic decoy bundle holds raw_bytes.
    for p in list(close_dir.iterdir()):
        p.unlink()
    close_dir.rmdir()

    if bad_case == "different_trade_date":
        decoy_run_id = "backfill-2026-12-01"
        decoy_finished = "2026-12-02T07:05:00Z"
        decoy_status = "complete"
    elif bad_case == "partial_bundle":
        decoy_run_id = "close-2026-12-02-1450"
        decoy_finished = "2026-12-02T07:05:00Z"
        decoy_status = "partial"
    elif bad_case == "later_bundle":
        decoy_run_id = "run-20261202T182030Z"
        decoy_finished = "2026-12-02T18:20:30Z"
        decoy_status = "complete"
    else:
        decoy_run_id = "close-2026-12-02-1500"
        decoy_finished = "2026-12-02T07:05:00Z"
        decoy_status = "complete"

    decoy_dir = world.bundle_dir(TRADE_DATE, decoy_run_id)
    decoy_dir.mkdir(parents=True, exist_ok=True)
    (decoy_dir / unchanged_name).write_bytes(raw_bytes)
    decoy_manifest = {
        **run_manifest,
        "run_id": decoy_run_id,
        "started_at": decoy_finished,
        "finished_at": decoy_finished,
        "status": decoy_status,
        "items": [unchanged_item],
        "bundle_sha256": (
            "0" * 64 if bad_case == "corrupt_manifest" else compute_bundle_sha256([unchanged_item["content_sha256"]])
        ),
    }
    (decoy_dir / "manifest.json").write_text(json.dumps(decoy_manifest, sort_keys=True), encoding="utf-8")

    empty = world.run_tick()
    assert empty.run.status.value == "failed"
    assert "collector_consumed_boundary_unverified" in world.fetch_state()["last_error"]


def test_tampered_own_dir_file_does_not_fall_back_to_earlier_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, close_entry, run_entry = _ingest_close_then_run(
        tmp_path, monkeypatch, TPEX, count=6, changed_indices=(0, 3)
    )
    close_dir = world.bundle_dir(TRADE_DATE, close_entry["run_id"])
    run_dir = world.bundle_dir(TRADE_DATE, run_entry["run_id"])
    run_manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    # Plant a tampered copy of an unchanged item in run_dir while close_dir still holds the valid file.
    unchanged_name = Path(run_manifest["items"][2]["raw_path"]).name
    valid_bytes = (close_dir / unchanged_name).read_bytes()
    tampered = bytes([valid_bytes[0] ^ 0x01]) + valid_bytes[1:]
    (run_dir / unchanged_name).write_bytes(tampered)

    empty = world.run_tick()
    assert empty.run.status.value == "failed"
    assert len(empty.dlq_entries) == 1
    assert "collector_consumed_boundary_unverified" in world.fetch_state()["last_error"]


def test_earlier_run_bundle_with_different_raw_trade_date_cannot_satisfy_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A pre-close run-* bundle (no date in run_id, no manifest.trade_date) whose raw JSON
    # carries an earlier trade_date must not satisfy a boundary for TRADE_DATE even if
    # an adversarial manifest reuses the same item_id and content_sha256.
    world = _PriceWorld(tmp_path, monkeypatch, TWSE)
    prior_day = "2026-12-01"
    raw_bytes = json.dumps(
        {"date": "20261201", "record": {"symbol": "10000", "trade_date": prior_day, "close": 100.0}},
        sort_keys=True,
    ).encode("utf-8")
    sha = hashlib.sha256(raw_bytes).hexdigest()
    item_id = f"{TWSE}-{TRADE_DATE}-10000"
    item = {
        "item_id": item_id,
        "url": "https://www.twse.com.tw/exchangeReport/MI_INDEX",
        "http_status": 200,
        "content_sha256": sha,
        "bytes": len(raw_bytes),
        "raw_path": f"raw/{sha}.json",
    }
    b_sha = compute_bundle_sha256([sha])
    decoy_run = "run-20261202T061700Z"
    decoy_manifest = {
        "schema_version": "collector_bundle.v1",
        "source_id": TWSE,
        "run_id": decoy_run,
        "collector_version": "1.0.0",
        "started_at": "2026-12-02T06:17:00Z",
        "finished_at": "2026-12-02T06:17:00Z",
        "fetch_policy_hash": "fph",
        "robots_decision": "allowed",
        "terms_ref": "https://example.test/terms",
        "attribution": "TWSE",
        "status": "complete",
        "items": [item],
        "bundle_sha256": b_sha,
    }
    decoy_dir = world.bundle_dir(TRADE_DATE, decoy_run)
    decoy_dir.mkdir(parents=True, exist_ok=True)
    (decoy_dir / f"{sha}.json").write_bytes(raw_bytes)
    (decoy_dir / "manifest.json").write_text(json.dumps(decoy_manifest, sort_keys=True), encoding="utf-8")

    run_id = "run-20261202T122030Z"
    run_manifest = {
        **decoy_manifest,
        "run_id": run_id,
        "started_at": "2026-12-02T12:20:30Z",
        "finished_at": "2026-12-02T12:20:30Z",
    }
    run_dir = world.bundle_dir(TRADE_DATE, run_id)
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "manifest.json").write_text(json.dumps(run_manifest, sort_keys=True), encoding="utf-8")
    adapter = world.make_adapter()
    boundary = cb.VerifiedBundle(
        source_id=TWSE,
        date=TRADE_DATE,
        run_id=run_id,
        finished_at=cb._utc("2026-12-02T12:20:30Z", "finished_at"),
        manifest=run_manifest,
        items=({"id": item_id, "symbol": "10000", "trade_date": TRADE_DATE, "fetched_at": "2026-12-02T12:20:30Z"},),
        manifest_items={item_id: item},
        raw_bytes={},
        cursor=f"2026-12-02T12:20:30Z#{run_id}",
    )
    adapter._acknowledge_boundary(boundary)
    assert adapter._has_verified_boundary(boundary, persisted_only=True) is False


def test_manifest_and_persisted_boundary_checks_remain_strict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, _, run_entry = _ingest_close_then_run(
        tmp_path, monkeypatch, TWSE, count=4, changed_indices=(0, 1)
    )
    run_dir = world.bundle_dir(TRADE_DATE, run_entry["run_id"])
    pb = run_dir / "persisted_boundary.json"
    saved_pb = pb.read_text(encoding="utf-8")
    pb.unlink()
    assert world.run_tick().run.status.value == "failed"
    assert "collector_consumed_boundary_unverified" in world.fetch_state()["last_error"]

    pb.write_text(saved_pb, encoding="utf-8")
    mf = run_dir / "manifest.json"
    tampered_manifest = json.loads(mf.read_text(encoding="utf-8"))
    tampered_manifest["attribution"] = "TAMPERED"
    mf.write_text(json.dumps(tampered_manifest), encoding="utf-8")
    assert world.run_tick().run.status.value == "failed"
    assert "collector_consumed_boundary_unverified" in world.fetch_state()["last_error"]


def test_non_priority_latest_connector_still_requires_own_bundle_raw_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Daily cadence disables _priority_latest_enabled(), so own bundle directory remains mandatory.
    world = _PriceWorld(tmp_path, monkeypatch, TWSE, cadence_seconds=86400)
    close_files, close_entry = _make_price_bundle(
        TWSE,
        run_id=f"close-{TRADE_DATE}-1500",
        entry_date=TRADE_DATE,
        trade_date=TRADE_DATE,
        finished_at=f"{TRADE_DATE}T07:05:00Z",
        count=4,
    )
    world.publish(close_files, close_entry)
    assert world.run_tick().run.status.value == "completed"

    run_files, run_entry = _make_price_bundle(
        TWSE,
        run_id="run-20261202T122030Z",
        entry_date=TRADE_DATE,
        trade_date=TRADE_DATE,
        finished_at="2026-12-02T12:20:30Z",
        count=4,
        changed_indices=(0,),
    )
    world.publish(run_files, run_entry)
    assert world.run_tick().run.status.value == "completed"
    # Delete one unchanged raw file from run_dir (still present in close_dir): daily connector must still fail.
    run_dir = world.bundle_dir(TRADE_DATE, run_entry["run_id"])
    run_manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    (run_dir / Path(run_manifest["items"][1]["raw_path"]).name).unlink()

    empty = world.run_tick()
    assert empty.run.status.value == "failed"
    assert "collector_consumed_boundary_unverified" in world.fetch_state()["last_error"]
