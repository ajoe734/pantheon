"""Pantheon copies of the volume components: retention through the existing sweeper, protection and caps
(INTRADAY-CLOSE-CAPTURE-ODD-LOT-BASIS-20261225-DEV-6). Isolated temporary storage only.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import shutil
from datetime import date, timedelta
from pathlib import Path

from dataclasses import replace
from types import SimpleNamespace

import pytest

pytest.importorskip("pyarrow")

from services.source_ingestion import retention as ret
from services.source_ingestion.connectors import collector_bundle as cb
from services.source_ingestion.connectors.collector_bundle import deferred_collector_acknowledgement
from services.source_ingestion.daily_bars_store import DailyBarsStore
from services.source_ingestion.market_data_storage import MarketDataStorageWriter
from services.source_ingestion.pin_source import PinSource
from services.source_ingestion.connectors.collector_bundle import volume_components_usage
from services.source_ingestion.retention import RetentionSweeper
from services.source_ingestion.tests.test_intraday_volume_basis import _adapter, _ingest, _publish_components
from services.source_ingestion.tests.test_intraday_volume_bounds import (  # noqa: F401 - autouse clock
    LATER,
    _cache_dirs,
    _items,
    _setup_after_price,
    _deliver,
    _setup,
    _status_clock,
    _stored,
)

TODAY = "2026-12-28"  # Monday
CUTOFF = (date.fromisoformat(TODAY) - timedelta(days=ret.VOLUME_COMPONENTS_RETENTION_DAYS)).isoformat()
BEFORE = (date.fromisoformat(CUTOFF) - timedelta(days=1)).isoformat()
OLD = "2024-06-03"
DATASET = cb.VOLUME_COMPONENT_DATASET
CONNECTOR = "collector-tw-twse-price-history"


def _run_files(root: Path, day: str, run: str = "ingest-1", text: str = '{"a": 1}\n') -> list[Path]:
    paths = [root / "raw" / CONNECTOR / DATASET / f"date={day}" / f"{run}.jsonl",
             root / "normalized" / DATASET / f"date={day}" / f"{run}.jsonl"]
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return [p.parent for p in paths]


def _bundle(root: Path, fetched: str, *, days: tuple[str, ...] | None = None, sealed: bool = True,
            run: str | None = None) -> Path:
    path = root / "raw" / CONNECTOR / "tw_price_daily" / f"date={fetched}" / f"bundle-volume-components-{run or fetched}"
    path.mkdir(parents=True)
    items = []
    for d in ((fetched,) if days is None else days):
        item_id = f"twse-volume-component-{d}-2330-block"
        (path / f"{item_id}.json").write_text("{}")
        items.append({"item_id": item_id, "raw_path": f"raw/{item_id}.json",
                      "content_sha256": hashlib.sha256(b"{}").hexdigest()})
    manifest = json.dumps({"items": items}).encode()
    (path / "manifest.json").write_bytes(manifest)
    if sealed:
        (path / "persisted_boundary.json").write_text(json.dumps({
            "cursor": f"2024-01-01T00:00:00Z#{path.name.removeprefix('bundle-')}",
            "cache_manifest_sha256": hashlib.sha256(manifest).hexdigest()}), encoding="utf-8")
    return path


class Env:
    def __init__(self, tmp_path: Path):
        self.root = tmp_path / "market"
        self.intraday = tmp_path / "intraday"
        (self.intraday / "normalized" / "tw_price_1m").mkdir(parents=True)
        self.evidence = tmp_path / "evidence"
        self.evidence.mkdir()
        self.report = tmp_path / "retention.jsonl"
        self.tmp = tmp_path

    def pin(self, **doc) -> None:
        (self.evidence / "pin.json").write_text(json.dumps(doc), encoding="utf-8")

    def sweeper(self, *, mode: str = "delete", pins: bool = True, override: bool = True, **kwargs):
        environ = {ret.MODE_ENV: mode, ret.ALLOW_LARGE_ENV: "1" if override else "",
                   "INTRADAY_STORE_ROOT": str(self.intraday)}
        if pins and not list(self.evidence.iterdir()):
            self.pin(note="nothing pinned")
        return RetentionSweeper(
            daily_bars_store=DailyBarsStore(self.root), report_path=self.report, keyed_root=self.root,
            pin_source=PinSource([self.evidence]) if pins else None, environ=environ, today=lambda: TODAY,
            **kwargs)

    def run(self, **kwargs) -> dict:
        return self.sweeper(**kwargs).run()["stores"]["volume_components"]


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def test_only_copies_older_than_the_retention_window_are_deleted(env):
    expired = _run_files(env.root, BEFORE) + [_bundle(env.root, BEFORE)]
    kept = _run_files(env.root, CUTOFF) + [_bundle(env.root, CUTOFF)]
    out = env.run()
    assert out["deleted_partitions"] == 3 and out["cutoff"] == CUTOFF
    assert not any(p.exists() for p in expired) and all(p.exists() for p in kept)
    assert out["bundles"] == 1 and out["run_files"] == 2
    assert env.run()["deleted_partitions"] == 0  # rerun


def test_dry_run_deletes_nothing(env):
    paths = _run_files(env.root, OLD)
    out = env.run(mode="dry_run")
    assert out["would_delete_partitions"] == 2 and out["would_delete_bytes"] > 0
    assert all(p.exists() for p in paths)


@pytest.mark.parametrize("held", ["date", "run_id", "tw_price_1m", "tw_price_1m_quarantine", "tw_price_1m_reconciled"])
def test_pinned_or_still_referenced_copies_stay(env, held):
    paths = _run_files(env.root, OLD) + [_bundle(env.root, OLD, run="older"), _bundle(env.root, CUTOFF)]
    if held == "date":
        env.pin(trade_date=OLD)
    elif held == "run_id":
        env.pin(ingest_run_id="ingest-1")
        paths = paths[:2]
    else:
        (env.intraday / "normalized" / held / OLD).mkdir(parents=True)
    env.run()
    assert all(p.exists() for p in paths)


def test_a_bundle_is_judged_by_the_trade_dates_of_its_rows(env):
    (env.intraday / "normalized" / "tw_price_1m" / "2024-05-31").mkdir(parents=True)
    cited = _bundle(env.root, OLD, days=("2024-05-31",))
    free = _bundle(env.root, "2024-06-04", days=("2024-06-04",))
    receipt = _bundle(env.root, "2024-06-05", days=())  # an empty receipt ages out too
    _bundle(env.root, CUTOFF)
    env.run()
    assert cited.exists() and not free.exists() and not receipt.exists()


def test_unsealed_copies_and_the_newest_boundary_stay(env):
    torn = _run_files(env.root, OLD, text='{"a": 1')
    partial = _run_files(env.root, "2024-06-04")
    for directory in partial:
        (directory / ".ingest-2.tmp").write_text("x")
    unacknowledged = _bundle(env.root, "2024-06-05", sealed=False)
    newest = _bundle(env.root, "2024-06-06")
    unknown = _bundle(env.root, "2024-06-03")
    (unknown / "manifest.json").write_text("not json")
    env.run()
    assert all(p.exists() for p in (*torn, *partial, unacknowledged, newest, unknown))


def test_compressed_run_files_are_sealed_only_when_complete(env):
    good = env.root / "raw" / CONNECTOR / DATASET / f"date={OLD}" / "ingest-1.jsonl.gz"
    torn = env.root / "raw" / CONNECTOR / DATASET / "date=2024-06-04" / "ingest-1.jsonl.gz"
    for path, data in ((good, gzip.compress(b'{"a": 1}\n')), (torn, gzip.compress(b'{"a": 1}\n')[:-6])):
        path.parent.mkdir(parents=True)
        path.write_bytes(data)
    env.run()
    assert not good.exists() and torn.exists()


@pytest.mark.parametrize("missing", ["pins", "intraday"])
def test_missing_protection_information_deletes_nothing(env, missing):
    paths = _run_files(env.root, OLD)
    if missing == "intraday":
        shutil.rmtree(env.intraday)
        out = env.run()
        assert out["blocked"].startswith("protection_unavailable")
    else:
        out = env.run(pins=False)
        assert out["blocked"].startswith("pins_unresolved")
    assert all(p.exists() for p in paths)


def test_the_share_limit_applies_without_the_override(env):
    paths = _run_files(env.root, OLD)
    out = env.run(override=False)
    assert "refused" in out and all(p.exists() for p in paths)


def test_an_interrupted_delete_is_finished_by_the_next_run(env, monkeypatch):
    paths = _run_files(env.root, OLD) + [_bundle(env.root, OLD), _bundle(env.root, CUTOFF)]
    real = shutil.rmtree

    def die(path, *args, **kwargs):
        raise OSError("killed")

    monkeypatch.setattr(ret.shutil, "rmtree", die)
    assert env.sweeper().run()["status"] == "failed"
    monkeypatch.setattr(ret.shutil, "rmtree", real)
    assert volume_components_usage(env.root)["total_bytes"] > 0
    env.run()
    assert not any(p.exists() for p in paths[:3]) and paths[3].exists()
    assert not list(env.root.rglob(".pruning-*"))


def test_a_second_sweep_does_not_run_beside_the_first(env, monkeypatch):
    paths = _run_files(env.root, OLD)
    sweeper = env.sweeper()
    nested: list[dict] = []
    real = shutil.rmtree

    def during_delete(path, *args, **kwargs):
        nested.append(sweeper.run())
        real(path, *args, **kwargs)

    monkeypatch.setattr(ret.shutil, "rmtree", during_delete)
    assert sweeper.run()["status"] == "completed"
    assert {n["reason"] for n in nested} == {"already_running"} and not any(p.exists() for p in paths)


@pytest.mark.parametrize("limit, value", [
    ("VOLUME_COMPONENTS_MAX_BYTES", cb.VOLUME_COMPONENTS_BUNDLE_RESERVE_BYTES),
    ("VOLUME_COMPONENTS_MAX_RUN_FILES", 2),
    ("VOLUME_COMPONENTS_MAX_BUNDLES", 1),
])
def test_a_full_store_is_reported_and_raises_the_alarm(env, monkeypatch, limit, value):
    _run_files(env.root, CUTOFF)
    _bundle(env.root, CUTOFF)
    monkeypatch.setattr(cb, limit, value)
    sweeper = env.sweeper()
    assert sweeper.run()["stores"]["volume_components"]["capacity_full"]
    assert sweeper.health()["alarm"] == "volume_components_capacity_full"


# ---- the connector: the cap is enforced where the rows are stored ---------------------------------


@pytest.mark.parametrize("limit, value", [
    ("VOLUME_COMPONENTS_MAX_BYTES", 1),
    ("VOLUME_COMPONENTS_MAX_RUN_FILES", 1),
    ("VOLUME_COMPONENTS_MAX_BUNDLES", 0),
])
def test_a_full_store_takes_no_more_rows_and_deletes_nothing(tmp_path, monkeypatch, limit, value):
    root, host, adapter = _setup(tmp_path, monkeypatch)
    old = _run_files(root, OLD)
    monkeypatch.setattr(cb, limit, value)
    result = _deliver(adapter, root, run="components-1")

    assert not result.records and _cache_dirs(root) == []
    assert result.complete  # consumed, so price bundles behind it are not held back
    assert result.observed["health_state"] == "degraded"
    assert "collector_volume_components_capacity_full:1" in result.observed["reasons"]
    assert all(p.exists() for p in old)
    assert list(host.rglob("manifest.json"))  # the collector still holds the rows


def test_stored_and_republished_rows_leave_no_empty_receipts(tmp_path, monkeypatch):
    root, _, adapter = _setup(tmp_path, monkeypatch)
    first = _deliver(adapter, root, run="components-1")
    stored, caches = _stored(root), _cache_dirs(root)
    again = _deliver(adapter, root, cursor=None, run="components-2")

    assert len(first.records) == 8 and not again.records
    assert _stored(root) == stored and _cache_dirs(root) == caches
    usage = volume_components_usage(root)
    assert (usage["run_files"], usage["bundles"], usage["capacity_full"]) == (2, 1, False)


@pytest.mark.parametrize("run", ["ingest.1", "ingest.1.retry"])
def test_a_pinned_run_id_with_dots_keeps_its_files(env, run):
    paths = _run_files(env.root, OLD, run=run)
    env.pin(ingest_run_id=run)
    env.run()
    assert all(p.exists() for p in paths)


@pytest.mark.parametrize("damage", ["receipt", "manifest", "raw", "temporary", "not_json"])
def test_a_copy_that_cannot_be_verified_stays(env, damage):
    paths = _run_files(env.root, OLD, text="torn\n" if damage == "not_json" else '{"a": 1}\n')
    bundle = _bundle(env.root, OLD)
    _bundle(env.root, CUTOFF)
    if damage == "receipt":
        (bundle / "persisted_boundary.json").write_text("{")
    elif damage == "manifest":
        (bundle / "manifest.json").write_text('{"items": []}')
    elif damage == "raw":
        next(bundle.glob("twse-*")).write_text("changed")
    elif damage == "temporary":
        (bundle / ".x.tmp").write_text("")
    env.run()
    assert all(p.exists() for p in paths) if damage == "not_json" else bundle.exists()


@pytest.mark.parametrize("change", ["minute_reference", "temporary_file", "pin"])
def test_protection_added_after_the_plan_keeps_the_copy(env, monkeypatch, change):
    paths = _run_files(env.root, OLD)
    plan = RetentionSweeper._plan_components

    def then_change(self, *args):
        doomed = plan(self, *args)
        if change == "minute_reference":
            (env.intraday / "normalized" / "tw_price_1m" / OLD).mkdir()
        elif change == "temporary_file":
            for directory in paths:
                (directory / ".ingest-2.tmp").write_text("x")
        else:
            env.pin(trade_date=OLD)
        return doomed

    monkeypatch.setattr(RetentionSweeper, "_plan_components", then_change)
    assert env.run()["deleted_partitions"] == 0
    assert all(p.exists() for p in paths)


def test_an_interrupted_delete_is_judged_again(env):
    paths = _run_files(env.root, OLD)
    left = [p.rename(p.with_name(f".pruning-{p.name}")) for p in paths]
    env.pin(trade_date=OLD)
    env.run()
    assert all(p.exists() for p in left)


def test_a_sweep_leaves_the_store_alone_while_a_writer_holds_it(env):
    paths = _run_files(env.root, OLD)
    with cb.lock_volume_components(env.root):
        assert env.run()["blocked"].startswith("store_busy")
    assert all(p.exists() for p in paths)
    assert env.run()["deleted_partitions"] == 2


# ---- the connector: reservation, replay and seals ------------------------------------------------


def test_a_second_writer_waits_until_the_first_has_persisted(tmp_path, monkeypatch):
    root, host, adapter = _setup(tmp_path, monkeypatch)
    with deferred_collector_acknowledgement():
        first = _ingest(adapter, root, run="components-1")
        second = _adapter(host, root).pull()
    assert not second.records and not second.complete and second.next_cursor is None
    assert any("volume_components_store_busy" in r for r in second.observed["reasons"])
    first.delivery.acknowledge()
    assert not _deliver(adapter, root, cursor=None, run="components-2").records
    assert len(_stored(root)) == 8


def test_identical_republished_bundles_are_one_cache_and_one_set_of_rows(tmp_path, monkeypatch):
    root, host, adapter = _setup(tmp_path, monkeypatch)
    _publish_components(host, _items(), run_id=LATER)
    monkeypatch.setattr(cb, "VOLUME_COMPONENTS_MAX_BUNDLES", 1)
    first = _deliver(adapter, root, run="components-1")
    second = _deliver(adapter, root, cursor=first.next_cursor, run="components-2")

    assert len(first.records) == 8 and not second.records and second.complete
    assert len(_stored(root)) == 8
    (cache,) = _cache_dirs(root)
    assert ret._sealed_bundle(cache)


def test_capacity_counts_every_date_of_a_bundle(tmp_path, monkeypatch):
    root, host, adapter = _setup(tmp_path, monkeypatch)
    view = cb.CollectorBundleAdapter._components_view

    def two_dates(self, bundle):
        kept = view(self, bundle)
        return replace(kept, items=tuple({**r, "trade_date": "2026-12-21"} if i % 2 else r
                                         for i, r in enumerate(kept.items)))

    monkeypatch.setattr(cb.CollectorBundleAdapter, "_components_view", two_dates)
    monkeypatch.setattr(cb, "VOLUME_COMPONENTS_MAX_RUN_FILES", 3)  # two dates write four files
    assert not _deliver(adapter, root, run="components-1").records and not _stored(root)


def test_paged_delivery_seals_the_finished_cache(tmp_path, monkeypatch):
    root, _, adapter = _setup(tmp_path, monkeypatch)
    cursor = None
    for attempt in range(5):
        with deferred_collector_acknowledgement():
            result = adapter.pull(cursor=cursor, max_records=3)
        MarketDataStorageWriter(root).write_run(
            result=SimpleNamespace(records=result.records,
                                   run=SimpleNamespace(ingest_run_id=f"page-{attempt}")),
            connector=adapter.connector())
        result.delivery.acknowledge()
        cursor = result.next_cursor
        if result.complete:
            break
    (cache,) = _cache_dirs(root)
    assert result.complete and len(_stored(root)) == 8 and ret._sealed_bundle(cache)


def test_refused_rows_are_replayed_and_later_prices_still_flow(tmp_path, monkeypatch):
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch)
    monkeypatch.setattr(cb, "VOLUME_COMPONENTS_MAX_BUNDLES", 0)
    refused = _deliver(adapter, root, cursor=cursor, run="components-1")
    assert not refused.records and refused.next_cursor != cursor
    assert refused.observed["health_state"] == "degraded"
    idle = _deliver(adapter, root, cursor=refused.next_cursor, run="components-2")
    assert idle.observed["health_state"] == "degraded" and idle.next_cursor == refused.next_cursor

    monkeypatch.setattr(cb, "VOLUME_COMPONENTS_MAX_BUNDLES", 5)
    replayed = _deliver(adapter, root, cursor=idle.next_cursor, run="components-3")
    assert len(replayed.records) == 8 and replayed.next_cursor == idle.next_cursor
    assert len(_stored(root)) == 8 and ret._sealed_bundle(_cache_dirs(root)[0])
    settled = _deliver(adapter, root, cursor=replayed.next_cursor, run="components-4")
    assert not settled.records and settled.no_new_data and settled.observed["health_state"] == "healthy"


def test_symbols_listed_after_consumption_are_stored_without_a_receipt_error(tmp_path, monkeypatch):
    root, _, adapter, cursor = _setup_after_price(tmp_path, monkeypatch, "9999")
    first = _deliver(adapter, root, cursor=cursor, run="components-1")
    assert not first.records and _cache_dirs(root) == []

    monkeypatch.setenv("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS", "2330.TWSE")
    second = _deliver(adapter, root, cursor=first.next_cursor, run="components-2")
    assert len(second.records) == 4 and second.next_cursor == first.next_cursor
