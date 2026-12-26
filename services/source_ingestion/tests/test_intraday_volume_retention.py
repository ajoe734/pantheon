"""Pantheon copies of the volume components: retention through the existing sweeper, protection and caps
(INTRADAY-CLOSE-CAPTURE-ODD-LOT-BASIS-20261225-DEV-6). Isolated temporary storage only.
"""

from __future__ import annotations

import gzip
import json
import shutil
from datetime import date, timedelta
from pathlib import Path

import pytest

pytest.importorskip("pyarrow")

from services.source_ingestion import retention as ret
from services.source_ingestion.connectors import collector_bundle as cb
from services.source_ingestion.daily_bars_store import DailyBarsStore
from services.source_ingestion.pin_source import PinSource
from services.source_ingestion.connectors.collector_bundle import volume_components_usage
from services.source_ingestion.retention import RetentionSweeper
from services.source_ingestion.tests.test_intraday_volume_bounds import (  # noqa: F401 - autouse clock
    _cache_dirs,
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
    items = [{"item_id": f"twse-volume-component-{d}-2330-block"} for d in ((fetched,) if days is None else days)]
    (path / "manifest.json").write_text(json.dumps({"items": items}), encoding="utf-8")
    if sealed:
        (path / "persisted_boundary.json").write_text("{}", encoding="utf-8")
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
