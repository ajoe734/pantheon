"""Pantheon copies of the volume components: retention through the existing sweeper, protection and caps
(INTRADAY-CLOSE-CAPTURE-ODD-LOT-BASIS-20261225-DEV-6). Isolated temporary storage only.
"""

from __future__ import annotations

import gc
import gzip
import hashlib
import json
import os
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
from services.source_ingestion.security_listing import ListingState
from services.source_ingestion.tests.test_retention import _row
from services.source_ingestion.tests.test_intraday_volume_basis import (
    _adapter,
    _collector_modules,
    _ingest,
    _judge,
    _odd_lot_case,
    _publish_components,
)
from services.source_ingestion.tests.test_intraday_volume_bounds import (  # noqa: F401 - autouse clock
    LATER,
    _cache_dirs,
    _items,
    _setup_after_price,
    _deliver,
    _host_status,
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
    run_id = path.name.removeprefix("bundle-")
    finished_at = f"{fetched}T00:00:00Z"
    manifest = json.dumps({"items": items, "source_id": CONNECTOR, "run_id": run_id,
                           "finished_at": finished_at, "producer_manifest_sha256": "p",
                           "cache_connector_id": CONNECTOR}).encode()
    (path / "manifest.json").write_bytes(manifest)
    if sealed:
        (path / "persisted_boundary.json").write_text(json.dumps({
            "cursor": f"{finished_at}#{run_id}", "source_id": CONNECTOR, "connector_id": CONNECTOR,
            "manifest_sha256": "p",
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

    def sweeper(self, *, mode: str = "enforce", pins: bool = True, override: bool = True, **kwargs):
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
    kept_bundle = _bundle(env.root, CUTOFF)
    kept_rel = f"raw/{CONNECTOR}/tw_price_daily/date={CUTOFF}/{kept_bundle.name}/twse-volume-component-{CUTOFF}-2330-block.json"
    kept = _run_files(env.root, CUTOFF, text=json.dumps({"metadata": {"raw_uri": kept_rel}}) + "\n") + [kept_bundle]
    out = env.run()
    assert out["deleted_partitions"] == 3 and out["cutoff"] == CUTOFF
    assert not any(p.exists() for p in expired) and all(p.exists() for p in kept)
    assert out["bundles"] == 1 and out["run_files"] == 2
    assert env.run()["deleted_partitions"] == 0  # rerun


def test_enforce_respects_the_share_limit_with_a_pinned_expired_copy(env):
    expired = _run_files(env.root, OLD, "free")
    pinned = _run_files(env.root, BEFORE, "pinned")
    env.pin(ingest_run_id="pinned")
    kept = _run_files(env.root, CUTOFF) + _run_files(env.root, "2026-12-24")

    # Two of eight partitions would exceed the limit. No override in Compose.
    refused = env.run(mode="enforce", override=False)
    assert refused["refused"] and refused["deleted_partitions"] == 0
    assert all(p.exists() for p in expired + pinned + kept)

    kept += _run_files(env.root, TODAY)
    dry = env.run(mode="dry_run", override=False)
    assert dry["would_delete_partitions"] == 2 and dry["delete_share"] == ret.MAX_DELETE_SHARE
    assert all(p.exists() for p in expired + pinned + kept)
    actual = env.run(mode="enforce", override=False)
    assert actual["deleted_partitions"] == 2 and actual["deleted_bytes"] == dry["would_delete_bytes"]
    assert not any(p.exists() for p in expired)
    assert all(p.exists() for p in pinned + kept)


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


@pytest.mark.parametrize("mode", ["dry_run", "delete"])
def test_an_empty_store_is_not_blocked_by_a_missing_minute_store(env, mode):
    shutil.rmtree(env.intraday)
    out = env.run(mode=mode)
    assert "blocked" not in out and out["would_delete_partitions"] == 0 and out["cutoff"] == CUTOFF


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
    assert all(p.exists() for p in paths) and not any(p.exists() for p in left)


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
    assert cb.sealed_component_cache(cache)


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
    assert result.complete and len(_stored(root)) == 8 and cb.sealed_component_cache(cache)


def _publish_later_price(host: Path) -> str:
    bundle_mod, config_mod, reports_mod = _collector_modules()
    source = reports_mod.SOURCE
    policy = config_mod.load_collector_config(config_mod.DEFAULT_POLICY_PATH, env={}).get_source(source)
    spider, transport, _ = reports_mod.make_spider({})
    fields = ["證券代號", "證券名稱", "成交股數", "開盤價", "最高價", "最低價", "收盤價"]
    table = {"fields": fields, "data": [["2330", "台積電", "23,081,444", "2,145", "2,180", "2,135", "2,145"]]}
    transport.register(spider.build_date_url(reports_mod.DAY),
                       json.dumps({"stat": "OK", "date": "20261222", "tables": [table]}))
    later_price_at = "2026-12-22T10:55:00Z"
    later_price_run = "close-2026-12-22-1855"
    bundle_mod.BundleWriter(host, policies={source: policy}).write_bundle(
        policy=policy, run_id=later_price_run,
        items=spider.collect(dates=(reports_mod.DAY,), fetched_at=later_price_at),
        started_at=later_price_at, finished_at=later_price_at, status="complete", skip_unchanged=False)
    return later_price_run


def test_refused_rows_are_replayed_and_later_prices_still_flow(tmp_path, monkeypatch):
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch)
    monkeypatch.setattr(cb, "VOLUME_COMPONENTS_MAX_BUNDLES", 0)
    refused = _deliver(adapter, root, cursor=cursor, run="components-1")
    # A verified traversal the scheduler may acknowledge, still reported as degraded.
    assert not refused.records and refused.no_new_data and refused.next_cursor != cursor
    assert refused.observed["health_state"] == "degraded"
    idle = _deliver(adapter, root, cursor=refused.next_cursor, run="components-2")
    assert idle.no_new_data and idle.observed["health_state"] == "degraded"
    assert idle.next_cursor == refused.next_cursor

    # Publish a later price bundle while components capacity is still full: prices must still flow.
    later_price_run = _publish_later_price(host)
    later_price = _deliver(adapter, root, cursor=idle.next_cursor, run="price-2")
    assert later_price.records and later_price.next_cursor.endswith(later_price_run)
    assert later_price.observed["health_state"] == "degraded"

    monkeypatch.setattr(cb, "VOLUME_COMPONENTS_MAX_BUNDLES", 5)
    replayed = _deliver(adapter, root, cursor=later_price.next_cursor, run="components-3")
    assert len(replayed.records) == 8 and replayed.next_cursor == later_price.next_cursor
    assert len(_stored(root)) == 8 and cb.sealed_component_cache(_cache_dirs(root)[0])
    settled = _deliver(adapter, root, cursor=replayed.next_cursor, run="components-4")
    assert not settled.records and settled.no_new_data and settled.observed["health_state"] == "healthy"
    # Re-delivering from the original pre-component cursor also completes without FileNotFoundError
    # and emits no duplicate component rows (only the later price row is newer than `cursor`).
    orig_replay = _deliver(adapter, root, cursor=cursor, run="components-5")
    assert orig_replay.complete and len(_stored(root)) == 8
    assert all((r.metadata or {}).get("dataset") != DATASET for r in orig_replay.records)
    assert len(orig_replay.records) == 1


def test_symbols_listed_after_consumption_are_stored_without_a_receipt_error(tmp_path, monkeypatch):
    root, _, adapter, cursor = _setup_after_price(tmp_path, monkeypatch, "9999")
    first = _deliver(adapter, root, cursor=cursor, run="components-1")
    assert not first.records and _cache_dirs(root) == []
    repeat = _deliver(adapter, root, cursor=first.next_cursor, run="components-repeat")
    assert not repeat.records and repeat.no_new_data and repeat.observed["health_state"] == "healthy"
    assert _cache_dirs(root) == []

    monkeypatch.setenv("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS", "2330.TWSE")
    second = _deliver(adapter, root, cursor=repeat.next_cursor, run="components-2")
    assert len(second.records) == 4 and second.next_cursor == repeat.next_cursor


def test_paged_delivery_reserves_run_files_across_all_pages(tmp_path, monkeypatch):
    root, _, adapter = _setup(tmp_path, monkeypatch)
    # 8 rows with max_records=3 requires 3 pages = 6 run files (raw + normalized per page).
    monkeypatch.setattr(cb, "VOLUME_COMPONENTS_MAX_RUN_FILES", 5)
    with deferred_collector_acknowledgement():
        refused = adapter.pull(cursor=None, max_records=3)
    refused.delivery.acknowledge()
    assert not refused.records and not _stored(root) and _cache_dirs(root) == []

    monkeypatch.setattr(cb, "VOLUME_COMPONENTS_MAX_RUN_FILES", 6)
    cursor = None
    for attempt in range(5):
        with deferred_collector_acknowledgement():
            result = adapter.pull(cursor=cursor, max_records=3)
        MarketDataStorageWriter(root).write_run(
            result=SimpleNamespace(records=result.records,
                                   run=SimpleNamespace(ingest_run_id=f"tight-page-{attempt}")),
            connector=adapter.connector())
        result.delivery.acknowledge()
        cursor = result.next_cursor
        if result.complete:
            break
    (cache,) = _cache_dirs(root)
    assert result.complete and len(_stored(root)) == 8 and cb.sealed_component_cache(cache)


def test_two_independent_sweeper_instances_do_not_overlap(env, monkeypatch):
    paths = _run_files(env.root, OLD)
    first = env.sweeper()
    second = env.sweeper()
    nested: list[dict] = []
    real_remove = ret._remove_copy

    def during_remove(path, *args):
        nested.append(second.run())
        return real_remove(path, *args)

    monkeypatch.setattr(ret, "_remove_copy", during_remove)
    out = first.run()
    assert out["status"] == "completed" and out["stores"]["volume_components"]["deleted_partitions"] == 2
    assert len(nested) >= 1
    assert all(n["stores"]["volume_components"]["blocked"].startswith("store_busy") for n in nested)
    assert not any(p.exists() for p in paths)


def test_unexpired_pruning_leftover_is_not_deleted(env):
    paths = _run_files(env.root, CUTOFF)
    leftovers = [p.rename(p.with_name(f".pruning-{p.name}")) for p in paths]
    out = env.run()
    assert out["deleted_partitions"] == 0
    assert all(p.exists() for p in paths) and not any(p.exists() for p in leftovers)


@pytest.mark.parametrize("pin", ["run_id", "date", "unresolved"])
@pytest.mark.parametrize("interrupted", [False, True])
def test_a_pin_written_between_two_deletes_keeps_the_rest(env, monkeypatch, pin, interrupted):
    paths = _run_files(env.root, OLD)
    if interrupted:
        for p in paths:
            p.rename(p.with_name(f".pruning-{p.name}"))
    remove = ret._remove_copy

    def then_pin(path, *args):
        removed = remove(path, *args)
        if pin == "unresolved":
            (env.evidence / "pin.json").write_text("{")
        else:
            env.pin(**({"ingest_run_id": "ingest-1"} if pin == "run_id" else {"trade_date": OLD}))
        return removed

    monkeypatch.setattr(ret, "_remove_copy", then_pin)
    out = env.run()
    assert sum(p.exists() for p in paths) == 1
    assert out["blocked"].startswith("pins_unresolved") if pin == "unresolved" else out["kept_at_delete"] == 1


def test_a_run_file_pinned_while_its_partition_is_being_removed_stays(env, monkeypatch):
    partition = _run_files(env.root, OLD)[0]
    (partition / "ingest-2.jsonl").write_text('{"a": 1}\n', encoding="utf-8")
    unlink = Path.unlink

    def then_pin(self, *args, **kwargs):
        unlink(self, *args, **kwargs)
        if self.name.startswith("ingest-"):
            env.pin(ingest_run_id="ingest-2" if self.name.startswith("ingest-1") else "ingest-1")

    monkeypatch.setattr(Path, "unlink", then_pin)
    env.run()
    assert len([p for p in env.root.rglob("ingest-*") if p.parent.name.endswith(f"date={OLD}")]) >= 1


@pytest.mark.parametrize("later_price", [False, True])
def test_a_paged_replay_after_no_match_stores_every_row(tmp_path, monkeypatch, later_price):
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch, "9999")
    cursor = _deliver(adapter, root, cursor=cursor, run="components-1").next_cursor
    monkeypatch.setenv("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS", "2330.TWSE,0050.TWSE")

    def page(n: int):
        nonlocal adapter
        adapter = _adapter(host, root)  # a restarted process
        with deferred_collector_acknowledgement():
            result = adapter.pull(cursor=cursor, max_records=3)
        if result.records:
            MarketDataStorageWriter(root).write_run(
                result=SimpleNamespace(records=result.records, run=SimpleNamespace(ingest_run_id=f"replay-{n}")),
                connector=adapter.connector())
        result.delivery.acknowledge()
        return result

    first = page(0)
    assert len(first.records) == 3 and not first.complete and first.next_cursor == cursor
    assert not cb.sealed_component_cache(_cache_dirs(root)[0])
    if later_price:
        _publish_later_price(host)
        price = page(1)
        assert price.records and price.next_cursor != cursor
        assert price.observed["health_state"] == "degraded"
        cursor = price.next_cursor
    second = page(2)
    assert len(second.records) == 3 and not cb.sealed_component_cache(_cache_dirs(root)[0])
    third = page(3)
    assert len(third.records) == 2 and len(_stored(root)) == 8 and cb.sealed_component_cache(_cache_dirs(root)[0])
    settled = page(4)
    assert not settled.records and settled.no_new_data and settled.observed["health_state"] == "healthy"


@pytest.mark.parametrize("pin", ["date", "run_id"])
def test_a_pin_written_before_the_first_unlink_keeps_a_cached_bundle(env, monkeypatch, pin):
    cache = _bundle(env.root, OLD, run="older")
    _bundle(env.root, CUTOFF)
    before = sorted(p.name for p in cache.iterdir())
    remove = ret._remove_copy

    def pinned_after_rename(path, *args):
        env.pin(**({"trade_date": OLD} if pin == "date" else {"ingest_run_id": "volume-components-older"}))
        return remove(path, *args)

    monkeypatch.setattr(ret, "_remove_copy", pinned_after_rename)
    out = env.run()
    assert out["kept_at_delete"] == 1 and out["deleted_partitions"] == 0
    assert sorted(p.name for p in cache.iterdir()) == before


def _late_component_entry(host: Path) -> tuple[Path, dict]:
    index = host / "bundles" / "index.json"
    entries = json.loads(index.read_text())["bundles"]
    (late,) = [e for e in entries if e["run_id"].startswith(cb.VOLUME_COMPONENT_RUN_PREFIX)]
    index.write_text(json.dumps({"bundles": [e for e in entries if e is not late]}))
    return index, late


def test_a_bundle_indexed_behind_the_cursor_is_still_stored(tmp_path, monkeypatch):
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch)
    index, late = _late_component_entry(host)  # manifest written, index not: the publish stopped
    _publish_later_price(host)
    cursor = _deliver(adapter, root, cursor=cursor, run="price-2").next_cursor
    entries = json.loads(index.read_text())["bundles"]
    index.write_text(json.dumps({"bundles": [*entries, late]}))  # recovery keeps the original time

    adapter = _adapter(host, root)
    found = _deliver(adapter, root, cursor=cursor, run="components-1")
    assert len(found.records) == 8 and found.next_cursor == cursor
    assert cb.sealed_component_cache(_cache_dirs(root)[0])
    settled = _deliver(adapter, root, cursor=cursor, run="components-2")
    assert not settled.records and settled.no_new_data and settled.observed["health_state"] == "healthy"


def _refused_then_price(tmp_path, monkeypatch):
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch)
    with monkeypatch.context() as patch:
        patch.setattr(cb, "VOLUME_COMPONENTS_MAX_BUNDLES", 0)
        cursor = _deliver(adapter, root, cursor=cursor, run="components-1").next_cursor
    _publish_later_price(host)
    return root, host, adapter, _deliver(adapter, root, cursor=cursor, run="price-2").next_cursor


def test_a_replay_stopped_before_its_acknowledgement_is_sealed_after_restart(tmp_path, monkeypatch):
    root, host, adapter, cursor = _refused_then_price(tmp_path, monkeypatch)
    with deferred_collector_acknowledgement():
        stopped = _ingest(adapter, root, cursor=cursor, run="components-2")  # rows written, no acknowledgement
    assert len(_stored(root)) == 8 and not cb.sealed_component_cache(_cache_dirs(root)[0])
    del stopped, adapter  # the process dies and its store lock goes with it
    gc.collect()

    adapter = _adapter(host, root)
    resumed = _deliver(adapter, root, cursor=cursor, run="components-3")
    assert not resumed.records and len(_stored(root)) == 8 and cb.sealed_component_cache(_cache_dirs(root)[0])
    assert not adapter._deferred_components()
    settled = _deliver(adapter, root, cursor=cursor, run="components-4")
    assert settled.no_new_data and settled.observed["health_state"] == "healthy"


def test_a_refused_bundle_keeps_waiting_while_the_list_matches_nothing(tmp_path, monkeypatch):
    root, _, adapter, cursor = _refused_then_price(tmp_path, monkeypatch)
    monkeypatch.setenv("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS", "9999.TWSE")
    for run in ("unmatched-1", "unmatched-2"):
        waiting = _deliver(adapter, root, cursor=cursor, run=run)
        assert not waiting.records and not waiting.no_new_data and waiting.observed["health_state"] == "degraded"
    monkeypatch.setenv("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS", "2330.TWSE,0050.TWSE")
    assert len(_deliver(adapter, root, cursor=cursor, run="matched").records) == 8


def test_the_cap_covers_the_manifest_rewrite_of_the_last_row(tmp_path, monkeypatch):
    root, _, adapter = _setup(tmp_path, monkeypatch)
    listed = [row for row in adapter.pull().records]
    assert len(listed) == 8
    shutil.rmtree(root)
    rows = 8 * cb.VOLUME_COMPONENTS_ROW_RESERVE_BYTES
    monkeypatch.setattr(cb, "VOLUME_COMPONENTS_MAX_BYTES", rows + cb.VOLUME_COMPONENTS_TEMP_RESERVE_BYTES)
    refused = _deliver(adapter, root, run="components-1")  # no room for the manifest beside its old copy
    assert not refused.records and refused.observed["health_state"] == "degraded"


def test_stopped_temporary_writes_are_counted_and_do_not_accumulate(tmp_path, monkeypatch):
    root, _, adapter = _setup(tmp_path, monkeypatch)
    root.mkdir(parents=True)
    old = [root / f".volume-components-deferred-{CONNECTOR}.json.{pid}.tmp" for pid in (1, 2, 3)]
    for path in old:
        path.write_text("x" * 100)
    assert volume_components_usage(root)["total_bytes"] == 300
    adapter._save_deferred_components({"a"})

    def stopped(*_args):
        raise OSError("stopped")

    with monkeypatch.context() as patch:
        patch.setattr(cb.os, "replace", stopped)
        for _ in range(3):
            with pytest.raises(OSError):
                adapter._save_deferred_components({"a", "b"})
    assert len(list(root.glob(".volume-components-deferred-*"))) == 1
    adapter._save_deferred_components({"a"})
    assert not list(root.glob(".volume-components-deferred-*"))


# Review of b7fd5329: tampered caches, caps on every write, the queue, restored names, cut-off writes.
def _sealed_after_one_delivery(tmp_path, monkeypatch):
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch)
    first = _deliver(adapter, root, cursor=cursor, run="components-1")
    (cache,) = _cache_dirs(root)
    assert cb.sealed_component_cache(cache)
    return root, host, adapter, first.next_cursor, cache


@pytest.mark.parametrize("damage", ["emptied_manifest", "extra_file", "changed_raw", "wrong_receipt"])
def test_an_idle_pull_never_signs_a_changed_cache_again(tmp_path, monkeypatch, env, damage):
    root, _, adapter, cursor, cache = _sealed_after_one_delivery(tmp_path, monkeypatch)
    raw = next(p for p in cache.glob("*.json") if p.name not in ("manifest.json", "persisted_boundary.json"))
    if damage == "emptied_manifest":
        (cache / "manifest.json").write_text('{"items":[]}', encoding="utf-8")
    elif damage == "extra_file":
        (cache / "unlisted.json").write_text("{}", encoding="utf-8")
    elif damage == "changed_raw":
        raw.write_text("{}", encoding="utf-8")
    else:
        receipt = json.loads((cache / "persisted_boundary.json").read_text())
        (cache / "persisted_boundary.json").write_text(json.dumps({**receipt, "source_id": "other"}))
    kept = {p.name: p.read_bytes() for p in cache.iterdir()}

    with cb.lock_volume_components(root):  # another writer holds the store: the idle pull must not need it
        idle = _deliver(adapter, root, cursor=cursor, run="components-2")

    assert not idle.no_new_data and idle.observed["health_state"] == "degraded"
    assert {p.name: p.read_bytes() for p in cache.iterdir()} == kept
    if damage != "wrong_receipt":  # retention cannot judge the source; the consumer does
        assert not cb.sealed_component_cache(cache)


def _republished_twice(tmp_path, monkeypatch, cap):
    """A is refused and queued, then B with the same content is stored."""
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch)
    monkeypatch.setattr(cb, "VOLUME_COMPONENTS_MAX_BUNDLES", 0)
    refused = _deliver(adapter, root, cursor=cursor, run="components-1")
    monkeypatch.setattr(cb, "VOLUME_COMPONENTS_MAX_BUNDLES", cap)
    _publish_components(host, _items(), run_id=LATER)
    _host_status(host)
    return root, adapter, refused.next_cursor


def test_settling_a_queued_copy_creates_no_cache_beyond_the_cap(tmp_path, monkeypatch):
    root, adapter, cursor = _republished_twice(tmp_path, monkeypatch, 1)
    stored = _deliver(adapter, root, cursor=cursor, run="components-2")
    assert len(stored.records) == 8 and len(_cache_dirs(root)) == 1
    settled = _deliver(adapter, root, cursor=stored.next_cursor, run="components-3")
    assert len(_cache_dirs(root)) == 1 and len(_stored(root)) == 8
    assert settled.observed["health_state"] == "healthy" and not adapter._deferred_components()


def test_a_full_store_takes_no_queue_receipt_or_temporary_bytes(tmp_path, monkeypatch):
    root, _, adapter, cursor = _setup_after_price(tmp_path, monkeypatch)
    _run_files(root, OLD)
    full = volume_components_usage(root)["total_bytes"]
    monkeypatch.setattr(cb, "VOLUME_COMPONENTS_MAX_BYTES", full)

    refused = _deliver(adapter, root, cursor=cursor, run="components-1")
    again = _deliver(adapter, root, cursor=refused.next_cursor, run="components-2")

    assert volume_components_usage(root)["total_bytes"] == full
    assert not list(root.glob("*volume-components-deferred-*"))
    for result in (refused, again):
        assert result.no_new_data and result.observed["health_state"] == "degraded"


def test_a_full_queue_never_stops_later_bundles_and_expired_entries_leave_it(tmp_path, monkeypatch):
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch)
    monkeypatch.setattr(cb, "VOLUME_COMPONENTS_MAX_DEFERRED", 1)
    monkeypatch.setattr(cb, "VOLUME_COMPONENTS_MAX_BUNDLES", 0)
    refused = _deliver(adapter, root, cursor=cursor, run="components-1")
    queue = adapter._deferred_components_path()
    ghost = "2026-12-22T10:00:30Z#volume-components-gone"  # absent from the index for now: kept
    queue.write_text(json.dumps({"cursors": [ghost]}))
    _publish_components(host, _items(), run_id=LATER)
    _host_status(host)
    later_price_run = _publish_later_price(host)

    flowed = _deliver(adapter, root, cursor=refused.next_cursor, run="price-2")

    assert flowed.records and flowed.next_cursor.endswith(later_price_run) and not flowed.paused_reasons
    assert adapter._deferred_components() == {ghost}
    queue.write_text(json.dumps({"cursors": ["2020-01-02T10:00:00Z#volume-components-gone"]}))
    assert adapter._deferred_components() == set()
    monkeypatch.setattr(cb, "VOLUME_COMPONENTS_MAX_BUNDLES", 5)
    replayed = _deliver(adapter, root, cursor=flowed.next_cursor, run="components-3")
    assert len(replayed.records) == 8 and len(_stored(root)) == 8


@pytest.mark.parametrize("copy", ["partition", "bundle"])
@pytest.mark.parametrize("killed", [False, True])
def test_a_copy_that_lost_nothing_keeps_its_name_when_pins_become_unreadable(env, monkeypatch, copy, killed):
    paths = _run_files(env.root, OLD) if copy == "partition" else [_bundle(env.root, OLD)]
    _bundle(env.root, CUTOFF)  # the newest boundary, kept anyway
    env.pin(note="nothing pinned")
    if killed:  # the earlier run stopped right after the rename, and the pins cannot be read now
        for p in paths:
            p.rename(p.with_name(f".pruning-{p.name}"))
        (env.evidence / "pin.json").write_text("{")
    else:
        rename = Path.rename

        def then_unreadable(self, target):
            done = rename(self, target)
            if Path(target).name.startswith(".pruning-"):
                (env.evidence / "pin.json").write_text("{")
            return done

        monkeypatch.setattr(Path, "rename", then_unreadable)

    out = env.run()

    assert out["blocked"].startswith("pins_unresolved") and out["deleted_partitions"] == 0
    assert all(p.exists() for p in paths) and not list(env.root.rglob(".pruning-*"))


@pytest.mark.parametrize("cut", ["torn_normalized", "torn_raw", "raw_only"])
def test_a_cut_off_write_is_set_aside_and_replayed_once(tmp_path, monkeypatch, cut):
    pin = tmp_path / "no-pins.json"
    pin.write_text(json.dumps({"note": "nothing pinned"}), encoding="utf-8")
    monkeypatch.setenv("SOURCE_INGEST_PIN_EVIDENCE_PATHS", str(pin))
    root, _, adapter, cursor = _setup_after_price(tmp_path, monkeypatch)
    (root / "normalized" / "tw_price_1m").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("INTRADAY_STORE_ROOT", str(root))
    with deferred_collector_acknowledgement():
        _ingest(adapter, root, cursor=cursor, run="components-1")  # never acknowledged
    gc.collect()
    (raw,) = root.glob(f"raw/*/{DATASET}/date=*/*.jsonl")
    (normalized,) = root.glob(f"normalized/{DATASET}/date=*/*.jsonl")
    if cut == "raw_only":
        normalized.unlink()
    else:
        torn = normalized if cut == "torn_normalized" else raw
        torn.write_bytes(torn.read_bytes()[:-10])
    evidence = {p.read_bytes() for p in (raw, normalized) if p.exists()}

    again = _deliver(_adapter(root.parent / "host", root), root, cursor=cursor, run="components-2")

    assert len(again.records) == 8 and len(_stored(root)) == 8
    assert sum(len(p.read_text().splitlines()) for p in root.glob(f"raw/*/{DATASET}/date=*/*.jsonl")) == 8
    damaged = [p for p in root.rglob("*.damaged")]
    assert {p.read_bytes() for p in damaged} == evidence
    assert cb.sealed_component_cache(_cache_dirs(root)[0])
    assert all(ret._sealed_run_file(p) for p in damaged)  # evidence ages out with its date


@pytest.mark.parametrize("pinned", [True, False])
def test_dotted_run_id_preserves_full_id_and_pins_on_torn_write(tmp_path, monkeypatch, pinned):
    run_id = "sample.jsonl.42"
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch)
    intraday = tmp_path / "intraday"
    (intraday / "normalized" / "tw_price_1m").mkdir(parents=True)
    monkeypatch.setenv("INTRADAY_STORE_ROOT", str(intraday))
    evidence_dir = tmp_path / "evidence"
    evidence_dir.mkdir()
    pin_file = evidence_dir / "pin.json"
    pin_file.write_text(
        json.dumps({"ingest_run_id": run_id} if pinned else {"note": "nothing pinned"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("SOURCE_INGEST_PIN_EVIDENCE_PATHS", str(pin_file))
    with deferred_collector_acknowledgement():
        _ingest(adapter, root, cursor=cursor, run=run_id)
    gc.collect()
    (raw,) = root.glob(f"raw/*/{DATASET}/date=2026-12-22/{run_id}.jsonl")
    norm = root / "normalized" / DATASET / "date=2026-12-22" / f"{run_id}.jsonl"
    raw.write_bytes(raw.read_bytes()[:-10])
    raw_before, norm_before = raw.read_bytes(), norm.read_bytes()
    if pinned:
        assert run_id in PinSource.from_env(run_files_root=root).read().run_ids

    again = _deliver(_adapter(host, root), root, cursor=cursor, run="retry-after-torn")

    sweeper = RetentionSweeper(
        daily_bars_store=DailyBarsStore(root), report_path=tmp_path / "retention.jsonl", keyed_root=root,
        pin_source=PinSource([evidence_dir], run_files_root=root),
        environ={ret.MODE_ENV: "delete", ret.ALLOW_LARGE_ENV: "1", "INTRADAY_STORE_ROOT": str(intraday)},
        today=lambda: "2029-01-15",
    )
    if pinned:
        assert not list(root.rglob("*.damaged"))
        assert raw.read_bytes() == raw_before and norm.read_bytes() == norm_before
        assert again.observed["health_state"] == "degraded"
        assert "collector_volume_components_run_damaged:1" in again.observed["reasons"]
        sweeper.run()
        assert raw.read_bytes() == raw_before and norm.read_bytes() == norm_before
    else:
        damaged = sorted(root.rglob("*.damaged"))
        assert len(damaged) == 2
        assert all(p.name.startswith(f"{run_id}.") for p in damaged)
        assert not any(p.name.startswith("sample.") and not p.name.startswith(f"{run_id}.") for p in damaged)
        assert len(again.records) == 8 and len(_stored(root)) == 8
        # Pinning the full run id later still protects the .damaged evidence during retention.
        pin_file.write_text(json.dumps({"ingest_run_id": run_id}), encoding="utf-8")
        sweeper.run()
        assert all(p.is_file() for p in damaged)


def _listing(env) -> Path:
    path = env.tmp / "security-listing.jsonl"
    ListingState(last_success_date=TODAY).save(path)
    return path


@pytest.mark.parametrize("change", ["unreadable_during_component_delete", "written_after_component_delete"])
def test_a_pin_change_during_the_component_delete_reaches_the_other_stores(env, monkeypatch, change):
    day = "2018-01-03"
    store = DailyBarsStore(env.root)
    store.write_day(day, [_row("2330.TWSE", day, "bars-1")], ingest_run_id="bars-1", connector_id="c")
    paths = _run_files(env.root, OLD)
    env.pin(note="nothing pinned")
    rename = Path.rename

    def then_change(self, target):
        done = rename(self, target)
        if Path(target).name.startswith(".pruning-"):
            if change == "written_after_component_delete":
                (env.evidence / "late.json").write_text(json.dumps({"trade_date": day}))
            else:
                (env.evidence / "pin.json").write_text("{")
        return done

    monkeypatch.setattr(Path, "rename", then_change)

    report = env.sweeper(listing_state_path=_listing(env)).run()

    assert store.dates() == [day]
    assert report["stores"]["daily_bars"]["deleted_partitions"] == 0
    if change == "unreadable_during_component_delete":
        assert report["status"] == "blocked" and report["reason"].startswith("pins_unresolved")
        assert not report["pins"]["resolved"] and all(p.exists() for p in paths)
        assert all(report["stores"][n]["blocked"] for n in ("daily_bars", "snapshot_current", "keyed"))
    else:
        assert report["stores"]["daily_bars"]["pinned_dates_kept"] == 1


def test_a_renamed_leftover_is_planned_limited_protected_and_counted(env):
    first, second = _run_files(env.root, OLD)
    renamed = first.rename(first.with_name(f".pruning-{first.name}"))
    (second / "stop.tmp").write_text("x")  # unsealed: protected
    before = volume_components_usage(env.root)["total_bytes"]

    planned = env.run(mode="dry_run")
    assert planned["would_delete_partitions"] == 1 and planned["would_delete_bytes"] > 0
    assert planned["delete_share"] == 0.5 and renamed.exists()

    refused = env.run(override=False)
    assert "refused" in refused and refused["deleted_partitions"] == 0
    assert first.exists() and second.exists() and volume_components_usage(env.root)["total_bytes"] == before

    first.rename(renamed)
    out = env.run()
    assert out["deleted_partitions"] == 1 and out["deleted_bytes"] == planned["would_delete_bytes"]
    assert not renamed.exists() and second.exists()
    assert out["total_bytes"] == before - out["deleted_bytes"]


@pytest.mark.parametrize("restored_list", [True, False])
def test_a_cached_copy_that_was_never_stored_is_not_sealed_by_an_unmatched_list(tmp_path, monkeypatch, restored_list):
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch)
    with deferred_collector_acknowledgement():
        stopped = adapter.pull(cursor=cursor)  # cached, then stopped before write_run and the acknowledgement
    assert len(stopped.records) == 8 and not _stored(root)
    del stopped
    gc.collect()

    monkeypatch.setenv("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS", "9999.TWSE")
    adapter = _adapter(host, root)
    unmatched = _deliver(adapter, root, cursor=cursor, run="components-1")
    assert not unmatched.records and not cb.sealed_component_cache(_cache_dirs(root)[0])
    idle = _deliver(adapter, root, cursor=unmatched.next_cursor, run="components-2")
    assert idle.observed["health_state"] == "degraded" and not cb.sealed_component_cache(_cache_dirs(root)[0])

    monkeypatch.setenv("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS",
                       "2330.TWSE,0050.TWSE" if restored_list else "2330.TWSE")
    found = _deliver(adapter, root, cursor=idle.next_cursor, run="components-3")
    assert len(found.records) == len(_stored(root)) == (8 if restored_list else 4)
    assert cb.sealed_component_cache(_cache_dirs(root)[0]) is restored_list
    settled = _deliver(adapter, root, cursor=found.next_cursor, run="components-4")
    assert not settled.records
    if not restored_list:  # the rows still only in the cache keep it waiting and reported
        assert settled.observed["health_state"] == "degraded"
        monkeypatch.setenv("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS", "2330.TWSE,0050.TWSE")
        assert len(_deliver(adapter, root, cursor=settled.next_cursor, run="components-5").records) == 4
        assert len(_stored(root)) == 8 and cb.sealed_component_cache(_cache_dirs(root)[0])
        settled = _deliver(adapter, root, cursor=settled.next_cursor, run="components-6")
    assert settled.observed["health_state"] == "healthy" and settled.no_new_data


@pytest.mark.parametrize("same_content", [True, False])
def test_an_unreadable_queued_copy_does_not_block_the_next_one(tmp_path, monkeypatch, same_content):
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch)
    items = _items()
    if not same_content:
        items = [replace(i, raw_bytes=i.raw_bytes + b" ") for i in items]
    _publish_components(host, items, run_id=LATER)
    _host_status(host)
    with monkeypatch.context() as patch:
        patch.setattr(cb, "VOLUME_COMPONENTS_MAX_BUNDLES", 0)
        for run in ("refused-1", "refused-2"):
            cursor = _deliver(adapter, root, cursor=cursor, run=run).next_cursor
    _publish_later_price(host)
    cursor = _deliver(adapter, root, cursor=cursor, run="price-2").next_cursor
    assert len(adapter._deferred_components()) == 2
    first = min(adapter._deferred_components()).partition("#")[2]
    (raw,) = host.glob(f"bundles/*/*/{first}/raw")
    shutil.rmtree(raw)

    found = _deliver(adapter, root, cursor=cursor, run="components-1")

    assert len(found.records) == len(_stored(root)) == 8
    settled = _deliver(adapter, root, cursor=cursor, run="components-2")
    assert not settled.records and len(_stored(root)) == 8


# ---- a kept row keeps the cache its raw_uri names --------------------------------------------------


def _pinned_delivery(env, monkeypatch):
    """Eight real rows stored by the pinned run; only its run id is pinned, clock past retention."""
    root, _, adapter, cursor = _setup_after_price(env.tmp, monkeypatch)
    env.root = root
    _deliver(adapter, root, cursor=cursor, run="ingest-pinned")
    for day in ("2028-06-01", "2028-06-02", "2028-06-05"):
        _bundle(root, day)
    (env.intraday / "normalized" / "tw_price_1m").mkdir(parents=True, exist_ok=True)
    env.pin(ingest_run_id="ingest-pinned")
    rows = [json.loads(line) for file in root.glob(f"normalized/{DATASET}/date=*/*.jsonl")
            for line in file.read_text(encoding="utf-8").splitlines()]
    cited = [root / row["metadata"]["raw_uri"] for row in rows]
    assert len(cited) == 8 and all(path.is_file() for path in cited)
    sweeper = lambda mode="delete": replace_today(env.sweeper(mode=mode, override=False), root)
    return root, cited, sweeper


def replace_today(sweeper, root):
    sweeper._today = lambda: "2029-01-02"
    sweeper.pin_source = PinSource(sweeper.pin_source.paths, run_files_root=root)
    return sweeper


@pytest.mark.parametrize("mode", ["dry_run", "delete"])
def test_the_cache_cited_by_a_pinned_run_stays(env, monkeypatch, mode):
    _, cited, sweeper = _pinned_delivery(env, monkeypatch)
    out = sweeper(mode).run()["stores"]["volume_components"]
    assert out["would_delete_partitions"] == 0 and out.get("deleted_bytes", 0) == 0
    assert all(path.is_file() for path in cited)


def test_the_citation_is_read_again_before_the_delete(env, monkeypatch):
    root, cited, sweeper = _pinned_delivery(env, monkeypatch)
    plan = RetentionSweeper._plan_components
    cache = cited[0].parent

    def forgets_citations(self, out, *args):
        doomed = plan(self, out, *args)
        return [*doomed, cache]  # as if planned before the rows naming it were known

    monkeypatch.setattr(RetentionSweeper, "_plan_components", forgets_citations)
    out = sweeper().run()["stores"]["volume_components"]
    assert out["kept_at_delete"] == 1 and all(path.is_file() for path in cited)


def test_a_cited_cache_renamed_by_a_stopped_delete_is_restored(env, monkeypatch):
    _, cited, sweeper = _pinned_delivery(env, monkeypatch)
    cache = cited[0].parent
    cache.rename(cache.with_name(cb.VOLUME_COMPONENTS_PRUNING_PREFIX + cache.name))
    sweeper().run()
    assert all(path.is_file() for path in cited)


@pytest.mark.parametrize("damage", [b'{"a": 1', b"not json\n", b"[1]\n"])
def test_an_unreadable_run_file_keeps_every_cache(env, damage):
    expired = _bundle(env.root, OLD)
    _bundle(env.root, CUTOFF)
    torn = _run_files(env.root, CUTOFF)[1] / "ingest-1.jsonl"
    torn.write_bytes(damage)
    out = env.run()
    assert expired.exists() and out["caches_kept"].startswith("references_unreadable")


# ---- an unfinished cache and an unqueued refusal stay visible --------------------------------------


@pytest.mark.parametrize("shrunk", ["2330.TWSE", "9999.TWSE"])
def test_a_cache_cut_off_before_its_manifest_waits_until_it_is_sealed(tmp_path, monkeypatch, shrunk):
    root, host, adapter, cursor = _refused_then_price(tmp_path, monkeypatch)
    real = cb.os.replace

    def stopped(src, dst):
        if Path(dst).name == "manifest.json":
            raise OSError("killed")
        real(src, dst)

    with monkeypatch.context() as patch:
        patch.setattr(cb.os, "replace", stopped)
        with pytest.raises(OSError, match="killed"):
            _deliver(adapter, root, cursor=cursor, run="components-2")
    del adapter
    gc.collect()

    adapter = _adapter(host, root)
    monkeypatch.setenv("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS", shrunk)
    for run in ("shrunk-1", "shrunk-2", "shrunk-3"):
        waiting = _deliver(adapter, root, cursor=cursor, run=run)
        assert waiting.observed["health_state"] == "degraded", run
        assert adapter._deferred_components()

    monkeypatch.setenv("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS", "2330.TWSE,0050.TWSE")
    _deliver(adapter, root, cursor=cursor, run="restored")
    (cache,) = _cache_dirs(root)
    assert cb.sealed_component_cache(cache) and not adapter._deferred_components()
    stored = _stored(root)
    assert len(stored) == len(set(stored)) == 8
    assert _deliver(adapter, root, cursor=cursor, run="settled").observed["health_state"] == "healthy"


def test_an_unqueued_refusal_stays_visible_while_prices_flow(tmp_path, monkeypatch):
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch)
    _run_files(root, OLD)
    full = volume_components_usage(root)["total_bytes"]
    monkeypatch.setattr(cb, "VOLUME_COMPONENTS_MAX_BYTES", full)
    cursor = _deliver(adapter, root, cursor=cursor, run="components-1").next_cursor
    _publish_later_price(host)

    price = _deliver(adapter, root, cursor=cursor, run="price-2")
    pulls = [price, _deliver(adapter, root, cursor=price.next_cursor, run="idle")]

    assert price.records and price.next_cursor != cursor
    assert [p.observed["health_state"] for p in pulls] == ["degraded", "degraded"]
    assert volume_components_usage(root)["total_bytes"] == full


# ---- a stopped delete never costs a later writer or a new pin its evidence paths -------------------


def _evidence_paths(root: Path) -> list[Path]:
    """The exact raw and normalized files stored now; each must still be a file at this path later."""
    return [p for layer in (f"raw/{CONNECTOR}/{DATASET}", f"normalized/{DATASET}")
            for p in sorted(root.glob(f"{layer}/date=*/ingest-pinned.jsonl*"))]


@pytest.mark.parametrize("layer", [f"raw/{CONNECTOR}/{DATASET}", f"normalized/{DATASET}"])
def test_a_replay_before_the_next_sweep_restores_the_renamed_partition_first(tmp_path, monkeypatch, layer):
    env = Env(tmp_path)
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch)
    cursor = _deliver(adapter, root, cursor=cursor, run="ingest-pinned").next_cursor
    paths = _evidence_paths(root)
    assert len(paths) == 2
    partition = root / layer / "date=2026-12-22"
    partition.rename(partition.with_name(cb.VOLUME_COMPONENTS_PRUNING_PREFIX + partition.name))
    env.pin(ingest_run_id="ingest-pinned")

    _publish_components(host, _items(), run_id=LATER)
    _host_status(host)
    replay = _deliver(adapter, root, cursor=cursor, run="replay")

    assert not replay.records and all(path.is_file() for path in paths)
    assert not list(root.rglob("*.damaged")) and len(_stored(root)) == 8


def test_a_pin_after_the_first_file_of_a_partition_brings_the_rest_back(env, monkeypatch):
    partition = [_run_files(env.root, OLD, run) for run in ("run-a", "run-b")][0][0]  # raw goes first
    unlink = Path.unlink

    def pinned_after_the_first(path, *args, **kwargs):
        unlink(path, *args, **kwargs)
        if path.name == "run-a.jsonl":
            env.pin(ingest_run_id="run-b")

    monkeypatch.setattr(Path, "unlink", pinned_after_the_first)
    env.run()

    assert not (partition / "run-a.jsonl").exists() and (partition / "run-b.jsonl").is_file()


def test_a_partly_removed_cache_named_by_a_pin_returns_and_is_removable_again(env):
    cache = _bundle(env.root, OLD, days=(OLD, BEFORE))
    _bundle(env.root, CUTOFF)
    renamed = cache.with_name(cb.VOLUME_COMPONENTS_PRUNING_PREFIX + cache.name)
    cache.rename(renamed)
    (renamed / f"twse-volume-component-{OLD}-2330-block.json").unlink()
    kept = cache / f"twse-volume-component-{BEFORE}-2330-block.json"
    env.pin(ingest_run_id=cache.name.removeprefix("bundle-"))

    env.run()
    assert kept.is_file()

    env.pin(note="nothing pinned")
    env.run()
    assert not cache.exists() and not renamed.exists()


@pytest.mark.parametrize("store", ["tw_price_1m", "tw_price_1m_quarantine", "tw_price_1m_reconciled"])
def test_a_partly_removed_cache_of_a_session_still_held_returns(env, store):
    cache = _bundle(env.root, OLD, days=(OLD, BEFORE))
    _bundle(env.root, CUTOFF)
    renamed = cache.with_name(cb.VOLUME_COMPONENTS_PRUNING_PREFIX + cache.name)
    cache.rename(renamed)
    (renamed / f"twse-volume-component-{OLD}-2330-block.json").unlink()
    held = env.intraday / "normalized" / store / BEFORE
    held.mkdir(parents=True)

    env.run()
    assert (cache / f"twse-volume-component-{BEFORE}-2330-block.json").is_file() and not renamed.exists()

    held.rmdir()
    env.run()
    assert not cache.exists() and not renamed.exists()


def _tree(root: Path) -> list[tuple[str, int]]:
    return sorted((str(p.relative_to(root)), p.stat().st_mtime_ns) for p in root.rglob("*"))


def test_a_dry_run_over_rows_stored_before_the_lock_existed_writes_nothing(env):
    _run_files(env.root, OLD)
    before = _tree(env.root)

    out = env.run(mode="dry_run")

    assert out["would_delete_partitions"] == 2 and _tree(env.root) == before
    assert env.run()["deleted_partitions"] == 2  # a real delete still takes the lock
    assert (env.root / cb.VOLUME_COMPONENTS_LOCK).is_file()


@pytest.mark.parametrize("field, value", [
    ("source_id", "other"), ("connector_id", "other"), ("manifest_sha256", "other"),
    ("cursor", "2023-12-31T00:00:00Z#volume-components-2024-06-03"),
])
def test_a_copy_whose_receipt_does_not_bind_it_stays(env, field, value):
    cache = _bundle(env.root, OLD)
    _bundle(env.root, CUTOFF)
    path = cache / "persisted_boundary.json"
    path.write_text(json.dumps({**json.loads(path.read_bytes()), field: value}))
    out = replace_today(env.sweeper(), env.root).run()["stores"]["volume_components"]
    assert cache.exists() and out["deleted_partitions"] == 0


@pytest.mark.parametrize("mode", [None, "receipt_only", "receipt_and_manifest"])
def test_retention_keeps_an_expired_cache_whose_receipt_names_another_spelling(env, mode):
    expired = _bundle(env.root, OLD)
    _bundle(env.root, CUTOFF)
    if mode:
        path = expired / "persisted_boundary.json"
        receipt = json.loads(path.read_text(encoding="utf-8"))
        if mode == "receipt_and_manifest":
            manifest_path = expired / "manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest_bytes = json.dumps({**manifest, "cache_connector_id": CONNECTOR.upper()}, sort_keys=True).encode("utf-8")
            manifest_path.write_bytes(manifest_bytes)
            receipt["cache_manifest_sha256"] = hashlib.sha256(manifest_bytes).hexdigest()
        path.write_text(json.dumps({**receipt, "connector_id": CONNECTOR.upper()}), encoding="utf-8")
    env.run()
    assert expired.exists() == bool(mode)


# ---- corrupt/unreadable deferred queue is isolated without blocking prices -------------------------


@pytest.mark.parametrize("cadence", [0, 1800])
@pytest.mark.parametrize("damage", ["truncated_last_byte", "bad_structure", "bad_cursor", "non_utf8"])
def test_corrupt_deferred_queue_preserves_evidence_degrades_and_lets_prices_advance(
        tmp_path, monkeypatch, cadence, damage):
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch)
    adapter = replace(adapter, cadence_seconds=cadence)
    with monkeypatch.context() as patch:
        patch.setattr(cb, "VOLUME_COMPONENTS_MAX_BUNDLES", 0)
        refused = _deliver(adapter, root, cursor=cursor, run="components-refused")
    queue = adapter._deferred_components_path()
    assert queue.is_file()
    if damage == "truncated_last_byte":
        queue.write_bytes(queue.read_bytes()[:-1])
    elif damage == "bad_structure":
        queue.write_text('{"cursors": "not-a-list"}', encoding="utf-8")
    elif damage == "bad_cursor":
        queue.write_text('{"cursors": ["not-a-timestamp"]}', encoding="utf-8")
    else:
        queue.write_bytes(b"\xff\xfe\x00")
    corrupt_bytes = queue.read_bytes()

    later_price_run = _publish_later_price(host)
    flowed = _deliver(adapter, root, cursor=refused.next_cursor, run="price-after-corrupt")

    assert flowed.records and flowed.next_cursor.endswith(later_price_run)
    assert flowed.observed["health_state"] == "degraded"
    assert "collector_volume_components_queue_damaged:1" in flowed.observed["reasons"]
    assert queue.read_bytes() == corrupt_bytes

    # Replay obligation survives: the refused bundle is still replayed and sealed on the next idle pull.
    replayed = _deliver(adapter, root, cursor=flowed.next_cursor, run="replay-after-price")
    assert len(replayed.records) == 8 and len(_stored(root)) == 8
    assert cb.sealed_component_cache(_cache_dirs(root)[0])
    assert replayed.observed["health_state"] == "degraded"
    assert "collector_volume_components_queue_damaged:1" in replayed.observed["reasons"]
    assert queue.read_bytes() == corrupt_bytes

    # Clearing the damaged file restores healthy idle state.
    queue.unlink()
    healthy = _deliver(adapter, root, cursor=replayed.next_cursor, run="settled-after-clear")
    assert healthy.no_new_data and healthy.observed["health_state"] == "healthy", healthy.observed["reasons"]


@pytest.mark.parametrize("cadence", [0, 1800])
@pytest.mark.parametrize("bad_cursor", [
    "2026-12-22T06:40:00Z#close-2026-12-22-1440",
    "2026-12-22T10:00:00Z#volume-components-20261222T100000Z|items=1",
    "2026-12-22T10:00:00+00:00#volume-components-20261222T100000Z",
])
def test_non_component_or_noncanonical_queue_cursor_never_replays_prices(
        tmp_path, monkeypatch, cadence, bad_cursor):
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch)
    adapter = replace(adapter, cadence_seconds=cadence)
    consumed = _deliver(adapter, root, cursor=cursor, run="components-ok")
    assert len(consumed.records) == 8 and len(_stored(root)) == 8
    queue = adapter._deferred_components_path()
    payload = json.dumps({"cursors": [bad_cursor]})
    queue.write_text(payload, encoding="utf-8")

    for i in range(2):
        idle = _deliver(adapter, root, cursor=consumed.next_cursor, run=f"idle-{i}")
        assert not idle.records
        assert idle.observed["health_state"] == "degraded"
        assert "collector_volume_components_queue_damaged:1" in idle.observed["reasons"]
        assert not any("capacity_full" in r for r in idle.observed["reasons"]), idle.observed["reasons"]
        assert queue.read_text(encoding="utf-8") == payload

    later_price_run = _publish_later_price(host)
    flowed = _deliver(adapter, root, cursor=consumed.next_cursor, run="later-price")
    assert flowed.records and flowed.next_cursor.endswith(later_price_run)
    assert flowed.observed["health_state"] == "degraded"
    assert "collector_volume_components_queue_damaged:1" in flowed.observed["reasons"]
    assert not any("capacity_full" in r for r in flowed.observed["reasons"]), flowed.observed["reasons"]
    assert queue.read_text(encoding="utf-8") == payload


# ---- cc796287e2 regressions: non-canonical/untyped raw_uri and full-cursor newest boundary --------


@pytest.mark.parametrize("mutation", ["dotdot", "list", "null", "control"])
def test_noncanonical_or_untyped_raw_uri_keeps_cache_across_plan_delete_and_restore(
        env, monkeypatch, mutation):
    root, cited, sweeper = _pinned_delivery(env, monkeypatch)
    cache = cited[0].parent
    assert len(cited) == 8

    for layer in (f"raw/{CONNECTOR}/{DATASET}", f"normalized/{DATASET}"):
        path = root / layer / "date=2026-12-22" / "ingest-pinned.jsonl"
        out = []
        for line in path.read_text(encoding="utf-8").splitlines():
            rec = json.loads(line)
            uri = rec["metadata"]["raw_uri"]
            if mutation == "dotdot":
                same = root / "raw" / ".." / uri
                assert same.samefile(root / uri)
                rec["metadata"]["raw_uri"] = f"raw/../{uri}"
            elif mutation == "list":
                rec["metadata"]["raw_uri"] = [uri]
            elif mutation == "null":
                rec["metadata"]["raw_uri"] = None
            out.append(json.dumps(rec, sort_keys=True))
        path.write_text("\n".join(out) + "\n", encoding="utf-8")

    # Plan (dry_run)
    dry = sweeper("dry_run").run()["stores"]["volume_components"]
    assert dry["would_delete_partitions"] == 0
    if mutation in {"list", "null"}:
        assert dry["caches_kept"].startswith("references_unreadable")
    assert all(p.is_file() for p in cited)

    # Delete
    real = sweeper("delete").run()["stores"]["volume_components"]
    assert real.get("deleted_partitions", 0) == 0 and real.get("deleted_bytes", 0) == 0
    if mutation in {"list", "null"}:
        assert real["caches_kept"].startswith("references_unreadable")
    assert cache.is_dir() and all(p.is_file() for p in cited)

    # Interrupted recovery (.pruning-* renamed cache)
    renamed = cache.with_name(cb.VOLUME_COMPONENTS_PRUNING_PREFIX + cache.name)
    cache.rename(renamed)
    sweeper("delete").run()
    assert cache.is_dir() and not renamed.exists()
    assert all(p.is_file() for p in cited)


def test_newest_sealed_bundle_uses_verified_full_cursor_order(env):
    def sealed_at(fetched: str, run: str, finished_at: str) -> Path:
        path = _bundle(env.root, fetched, run=run)
        manifest_data = json.loads((path / "manifest.json").read_bytes())
        manifest_data["finished_at"] = finished_at
        raw_manifest = json.dumps(manifest_data).encode("utf-8")
        (path / "manifest.json").write_bytes(raw_manifest)
        (path / "persisted_boundary.json").write_text(json.dumps({
            "cursor": f"{finished_at}#{manifest_data['run_id']}",
            "source_id": CONNECTOR,
            "connector_id": CONNECTOR,
            "manifest_sha256": manifest_data["producer_manifest_sha256"],
            "cache_manifest_sha256": hashlib.sha256(raw_manifest).hexdigest(),
        }), encoding="utf-8")
        return path

    earlier_manual = sealed_at(OLD, "manual", "2024-06-03T10:00:00Z")
    later_daily = sealed_at(OLD, OLD, "2024-06-03T11:00:00Z")
    assert earlier_manual.name > later_daily.name  # directory order contradicts cursor order
    assert cb.newest_sealed_component_cache(env.root) == later_daily

    out = env.run(override=True)
    assert out["deleted_partitions"] == 1
    assert not earlier_manual.exists()
    assert later_daily.exists()


# ---- 412238c3 regressions: conservative citations, run_id & queue byte caps ------------------------


@pytest.mark.parametrize("mutation", ["remove_metadata", "root_missing_raw_uri", "cache_missing_raw_uri", "control"])
def test_pinned_run_missing_metadata_or_raw_uri_keeps_cache_without_override(env, monkeypatch, mutation):
    root, cited, sweeper = _pinned_delivery(env, monkeypatch)
    cache = cited[0].parent
    assert len(cited) == 8

    if mutation != "control":
        for layer in (f"raw/{CONNECTOR}/{DATASET}", f"normalized/{DATASET}"):
            path = root / layer / "date=2026-12-22" / "ingest-pinned.jsonl"
            out = []
            for line in path.read_text(encoding="utf-8").splitlines():
                rec = json.loads(line)
                if mutation == "remove_metadata":
                    rec.pop("metadata", None)
                elif mutation == "root_missing_raw_uri":
                    rec["metadata"]["raw_uri"] = "raw/missing.json"
                else:
                    rec["metadata"]["raw_uri"] = str(Path(rec["metadata"]["raw_uri"]).parent / "missing.json")
                out.append(json.dumps(rec, sort_keys=True))
            path.write_text("\n".join(out) + "\n", encoding="utf-8")

    dry = sweeper("dry_run").run()["stores"]["volume_components"]
    assert dry["would_delete_partitions"] == 0
    if mutation != "control":
        assert dry["caches_kept"].startswith("references_unreadable")
    assert all(p.is_file() for p in cited)

    real = sweeper("delete").run()["stores"]["volume_components"]
    assert real.get("deleted_partitions", 0) == 0 and real.get("deleted_bytes", 0) == 0
    if mutation != "control":
        assert real["caches_kept"].startswith("references_unreadable")
    assert cache.is_dir() and all(p.is_file() for p in cited)

    renamed = cache.with_name(cb.VOLUME_COMPONENTS_PRUNING_PREFIX + cache.name)
    cache.rename(renamed)
    sweeper("delete").run()
    assert cache.is_dir() and not renamed.exists()
    assert all(p.is_file() for p in cited)


def test_deferred_queue_max_length_cursors_and_byte_cap(tmp_path, monkeypatch):
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch)
    pad = cb.VOLUME_COMPONENTS_RUN_ID_MAX_LEN - len(cb.VOLUME_COMPONENT_RUN_PREFIX) - 4
    assert pad > 0
    max_cursors = {
        f"2026-12-22T10:00:00Z#{cb.VOLUME_COMPONENT_RUN_PREFIX}{'x' * pad}{i:04d}"
        for i in range(cb.VOLUME_COMPONENTS_MAX_DEFERRED)
    }
    assert all(len(c.partition("#")[2]) == cb.VOLUME_COMPONENTS_RUN_ID_MAX_LEN for c in max_cursors)
    assert adapter._save_deferred_components(max_cursors) is True
    queue_file = adapter._deferred_components_path()
    assert queue_file.stat().st_size <= cb.VOLUME_COMPONENTS_DEFERRED_MAX_BYTES

    too_long = f"2026-12-22T10:00:00Z#{cb.VOLUME_COMPONENT_RUN_PREFIX}{'x' * 160}"
    assert adapter._defer_components(too_long) is False
    # Writing more than 40 KiB fails closed without overwriting the existing queue.
    before = queue_file.read_bytes()
    oversized = {f"2026-12-22T10:00:00Z#{cb.VOLUME_COMPONENT_RUN_PREFIX}{'x' * 160}{i:04d}" for i in range(600)}
    assert adapter._save_deferred_components(oversized) is False
    assert queue_file.read_bytes() == before

    # Pre-existing abnormal cursor stays untouched, degrades, and prices continue to flow.
    raw_bad = json.dumps({"cursors": [too_long]})
    queue_file.write_text(raw_bad, encoding="utf-8")
    later_price_run = _publish_later_price(host)
    flowed = _deliver(adapter, root, cursor=cursor, run="price-with-long-queue")
    assert flowed.records and flowed.next_cursor.endswith(later_price_run)
    assert flowed.observed["health_state"] == "degraded"
    assert "collector_volume_components_queue_damaged:1" in flowed.observed["reasons"]
    assert queue_file.read_text(encoding="utf-8") == raw_bad


@pytest.mark.parametrize("bad_run", ["manual test", "x" * 50])
def test_preexisting_abnormal_component_cache_is_conservatively_kept(env, bad_run):
    cache = _bundle(env.root, OLD, run=bad_run)
    assert not cb.sealed_component_cache(cache)
    assert cb.newest_sealed_component_cache(env.root) is None
    out = env.run(override=True)
    assert out["deleted_partitions"] == 0
    assert cache.is_dir()


# ---- da2a473c regressions: two-root minute store, abnormal subdirs, queue bounds -------------------


def test_two_root_verdict_on_market_root_keeps_components_across_plan_delete_and_restore(
        tmp_path, monkeypatch):
    root, _host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch)
    _deliver(adapter, root, cursor=cursor, run="actual-1")
    store = _odd_lot_case(root, "2330")
    verdict = _judge(root, store, "2330")
    assert verdict.outcome == "pass"
    verdict_file = root / "normalized" / "tw_price_1m_reconciled" / "2026-12-22" / "2330.json"
    assert verdict_file.is_file()
    refs = [c["ref"] for c in verdict.source_refs["volume_basis"]["components"]]
    assert refs and all(r["path"] == "date=2026-12-22/actual-1.jsonl" for r in refs)

    # Separate valid but empty intraday root (only normalized/tw_price_1m dir).
    (cache,) = _cache_dirs(root)
    empty_intraday = tmp_path / "empty_intraday"
    (empty_intraday / "normalized" / "tw_price_1m").mkdir(parents=True)
    for i in range(14):
        _bundle(root, f"2028-06-{i + 1:02d}")
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    (evidence / "pin.json").write_text(json.dumps({"note": "nothing pinned"}), encoding="utf-8")

    raw_file = root / "raw" / CONNECTOR / DATASET / "date=2026-12-22" / "actual-1.jsonl"
    norm_file = root / "normalized" / DATASET / "date=2026-12-22" / "actual-1.jsonl"
    assert raw_file.is_file() and norm_file.is_file() and cache.is_dir()

    def make_sweeper(mode: str):
        return RetentionSweeper(
            daily_bars_store=DailyBarsStore(root),
            report_path=tmp_path / "retention.jsonl",
            keyed_root=root,
            pin_source=PinSource([evidence]),
            environ={
                ret.MODE_ENV: mode,
                ret.ALLOW_LARGE_ENV: "",
                "INTRADAY_STORE_ROOT": str(empty_intraday),
            },
            today=lambda: "2029-01-02",
        )

    dry = make_sweeper("dry_run").run()["stores"]["volume_components"]
    assert dry["would_delete_partitions"] == 0 and dry["would_delete_bytes"] == 0
    assert raw_file.is_file() and norm_file.is_file() and cache.is_dir()

    real = make_sweeper("delete").run()["stores"]["volume_components"]
    assert real.get("deleted_partitions", 0) == 0 and real.get("deleted_bytes", 0) == 0
    assert raw_file.is_file() and norm_file.is_file() and cache.is_dir()
    lines = norm_file.read_text(encoding="utf-8").splitlines()
    for ref in refs:
        assert hashlib.sha256(lines[ref["line"] - 1].encode("utf-8")).hexdigest() == ref["line_sha256"]

    # Interrupted .pruning-* recovery also respects the verdict on market root.
    renamed = cache.with_name(cb.VOLUME_COMPONENTS_PRUNING_PREFIX + cache.name)
    cache.rename(renamed)
    make_sweeper("delete").run()
    assert cache.is_dir() and not renamed.exists()

    # Verdict added on market root between plan and delete still keeps the copy.
    new_day = "2026-12-23"
    new_paths = _run_files(root, new_day, run="race-1")
    new_cache = _bundle(root, new_day, run="race-1")
    orig_rename = Path.rename
    added = []

    def add_verdict_before_rename(self, target):
        if not added and self == new_paths[0]:
            added.append(True)
            vdir = root / "normalized" / "tw_price_1m_reconciled" / new_day
            vdir.mkdir(parents=True, exist_ok=True)
            (vdir / "2330.json").write_text("{}", encoding="utf-8")
        return orig_rename(self, target)

    monkeypatch.setattr(Path, "rename", add_verdict_before_rename)
    make_sweeper("delete").run()
    assert all(p.exists() for p in (*new_paths, new_cache))


@pytest.mark.parametrize("which_root", ["intraday", "market"])
@pytest.mark.parametrize("subdir", ["tw_price_1m_reconciled", "tw_price_1m_quarantine"])
def test_regular_file_minute_store_subdir_blocks_plan_delete_and_restores(
        env, monkeypatch, which_root, subdir):
    old_paths = _run_files(env.root, OLD)
    old_cache = _bundle(env.root, OLD)
    _bundle(env.root, CUTOFF)
    target_root = env.intraday if which_root == "intraday" else env.root
    bad_path = target_root / "normalized" / subdir
    bad_path.parent.mkdir(parents=True, exist_ok=True)
    bad_path.write_text("not a directory", encoding="utf-8")

    dry = env.run(mode="dry_run")
    assert dry["blocked"].startswith("protection_unavailable")
    assert dry.get("would_delete_partitions", 0) == 0
    assert all(p.exists() for p in (*old_paths, old_cache))

    real = env.run(mode="delete")
    assert real["blocked"].startswith("protection_unavailable")
    assert real.get("deleted_partitions", 0) == 0
    assert all(p.exists() for p in (*old_paths, old_cache))

    # Turning the subdir into a regular file between plan and delete keeps the copy.
    bad_path.unlink()
    orig_rename = Path.rename
    corrupted = []

    def corrupt_before_rename(self, target):
        if not corrupted and self == old_paths[0]:
            corrupted.append(True)
            bad_path.write_text("turned into file", encoding="utf-8")
        return orig_rename(self, target)

    monkeypatch.setattr(Path, "rename", corrupt_before_rename)
    env.run(mode="delete")
    assert all(p.exists() for p in (*old_paths, old_cache))

    # Interrupted .pruning-* leftover is restored when the subdir is a regular file.
    bad_path.write_text("still a file", encoding="utf-8")
    renamed = old_cache.with_name(cb.VOLUME_COMPONENTS_PRUNING_PREFIX + old_cache.name)
    old_cache.rename(renamed)
    env.run(mode="delete")
    assert old_cache.is_dir() and not renamed.exists()


@pytest.mark.parametrize("case", ["601_entries", "oversized_whitespace"])
def test_deferred_queue_bounds_reject_over_count_and_over_bytes_preserving_file(
        tmp_path, monkeypatch, case):
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch)
    queue_file = adapter._deferred_components_path()
    queue_file.parent.mkdir(parents=True, exist_ok=True)
    if case == "601_entries":
        short_cursors = {
            f"2026-12-22T10:00:00Z#{cb.VOLUME_COMPONENT_RUN_PREFIX}{i:04d}"
            for i in range(cb.VOLUME_COMPONENTS_MAX_DEFERRED + 1)
        }
        current_cursor = f"2026-12-22T10:01:00Z#{cb.VOLUME_COMPONENT_RUN_PREFIX}20261222T100000Z"
        raw_payload = json.dumps({"cursors": sorted(short_cursors | {current_cursor})}, separators=(",", ":")).encode("utf-8")
        assert len(raw_payload) <= cb.VOLUME_COMPONENTS_DEFERRED_MAX_BYTES
        assert len(short_cursors) == 601
        queue_file.write_bytes(raw_payload)
        assert adapter._save_deferred_components(short_cursors) is False
        assert queue_file.read_bytes() == raw_payload
    else:
        one_cursor = f"2026-12-22T10:00:00Z#{cb.VOLUME_COMPONENT_RUN_PREFIX}20261222T100000Z"
        base = json.dumps({"cursors": [one_cursor]}, separators=(",", ":")).encode("utf-8")
        raw_payload = base + b" " * (41072 - len(base))
        assert len(raw_payload) == 41072
        queue_file.write_bytes(raw_payload)

    res = _deliver(adapter, root, cursor=cursor, run="components-with-bad-queue")
    assert res.observed["health_state"] == "degraded"
    assert "collector_volume_components_queue_damaged:1" in res.observed["reasons"]
    assert queue_file.read_bytes() == raw_payload

    later_price_run = _publish_later_price(host)
    flowed = _deliver(adapter, root, cursor=res.next_cursor, run="price-after-bad-queue")
    assert flowed.records and flowed.next_cursor.endswith(later_price_run)
    assert flowed.observed["health_state"] == "degraded"
    assert "collector_volume_components_queue_damaged:1" in flowed.observed["reasons"]
    assert queue_file.read_bytes() == raw_payload


# ---- a directory that cannot be listed is not an empty one ----------------------------------------


def _hide(directory: Path, how: str):
    """Make ``directory`` unlistable; the returned call puts it back."""
    if how == "unreadable":
        if os.geteuid() == 0:
            pytest.skip("root reads every directory")
        directory.chmod(0)
        return lambda: directory.chmod(0o755)
    moved = directory.with_name(directory.name + ".moved")
    directory.rename(moved)
    directory.symlink_to(directory.parent / "nowhere")

    def back() -> None:
        directory.unlink()
        moved.rename(directory)

    return back


def _partition_dirs(root: Path) -> list[Path]:
    return [root / "raw" / CONNECTOR / DATASET, root / "normalized" / DATASET]


@pytest.mark.parametrize("how", ["unreadable", "broken_link"])
@pytest.mark.parametrize("mode", ["dry_run", "delete"])
def test_an_unlistable_partition_tree_deletes_nothing(env, monkeypatch, mode, how):
    root, cited, sweeper = _pinned_delivery(env, monkeypatch)
    newer = [_bundle(root, day) for day in ("2028-06-06", "2028-06-07")]
    restore = [_hide(directory, how) for directory in _partition_dirs(root)]
    try:
        out = sweeper(mode).run()["stores"]["volume_components"]
    finally:
        for back in restore:
            back()
    assert out["blocked"].startswith("protection_unavailable")
    assert out["would_delete_partitions"] == 0 and out.get("deleted_bytes", 0) == 0
    assert "total_bytes" not in out
    assert all(path.is_file() for path in cited) and all(path.is_dir() for path in newer)


@pytest.mark.parametrize("how", ["unreadable", "broken_link"])
def test_a_tree_lost_between_the_plan_and_the_delete_keeps_everything(env, monkeypatch, how):
    expired = _bundle(env.root, OLD)
    _bundle(env.root, CUTOFF)
    partition = env.root / "normalized" / DATASET / f"date={CUTOFF}"
    partition.mkdir(parents=True)
    plan = RetentionSweeper._plan_components
    restore = []

    def then_lost(self, out, *args):
        doomed = plan(self, out, *args)
        assert doomed == [expired]
        restore.append(_hide(partition.parent, how))
        return doomed

    monkeypatch.setattr(RetentionSweeper, "_plan_components", then_lost)
    try:
        out = env.run()
    finally:
        restore[0]()
    assert expired.is_dir() and out["kept_at_delete"] == 1 and out["deleted_bytes"] == 0
    assert out["blocked"].startswith("protection_unavailable")


def test_a_renamed_cache_is_named_back_while_the_rows_cannot_be_listed(env, monkeypatch):
    root, cited, sweeper = _pinned_delivery(env, monkeypatch)
    cache = cited[0].parent
    cache.rename(cache.with_name(cb.VOLUME_COMPONENTS_PRUNING_PREFIX + cache.name))
    restore = _hide(root / "normalized" / DATASET, "unreadable")
    try:
        sweeper().run()
    finally:
        restore()
    assert all(path.is_file() for path in cited)


def test_usage_refuses_to_count_a_store_it_cannot_list(env):
    _bundle(env.root, CUTOFF)
    restore = _hide(env.root / "raw" / CONNECTOR / "tw_price_daily" / f"date={CUTOFF}", "unreadable")
    try:
        with pytest.raises(OSError):
            volume_components_usage(env.root)
    finally:
        restore()
