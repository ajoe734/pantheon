"""Offline publication -> pinned whole-market gate -> persisted template search receipts."""
from __future__ import annotations

import hashlib
import json
import socket
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from services.research import governed_market_dataset as gmd
from services.research.alpha_replication import card_production_wiring as wiring
from services.research.alpha_replication.shared_stores import SharedBacktestRunStore, SharedReplicationGate
from services.research.research_demand import ResearchDemandStore
from services.research.template_demand_search import TemplateDemandSearch
from services.research.tests import test_governed_market_dataset as bars
from services.research.tests.test_governed_market_dataset import row as fixture_row
from services.research.tests.test_template_demand_search import BODY, entries
from services.source_ingestion.daily_bars_reader import DailyBarsReader
from services.source_ingestion.daily_bars_store import DailyBarsStore
from services.source_ingestion.research_store.backends import LocalDirBackend
from services.source_ingestion.research_store.manifest import version_name
from services.source_ingestion.research_store.materialize import evict_cache, materialize
from services.source_ingestion.research_store.publish import DEFAULT_FAMILY, publish
from services.source_ingestion.survivorship_attestation import SUSPENSION_DATASET

CACHE_BYTES = 64 * 1024**2
SYMBOLS = ("2330.TW", "6488.TWO")
POLICY = gmd.MarketPolicy(min_history_days=480, min_history_calendar_days=730)
SESSIONS = 530  # More than 730 calendar days, all within the settled policy's 800-session window.


def _captured_row(symbol, day, close, **kwargs):
    venue, source, endpoint = {
        "2330.TW": ("TWSE", "collector-tw-twse-price-history", "MI_INDEX"),
        "6488.TWO": ("TPEx", "collector-tw-tpex-price-history", "dailyQuotes"),
    }[symbol]
    return {**fixture_row(symbol, day, close, **kwargs), "source_id": source, "lineage_ref": "r-" + day,
            "_capture": {"venue": venue, "collector_source_id": source, "upstream_endpoint": endpoint,
                         "bundle_sha12": "0123456789ab"}}


def _build_market(root, monkeypatch):
    # Supply synthetic inputs to the real survivorship reader. The basic price
    # fixture has neither venue captures nor suspension-list coverage.
    with monkeypatch.context() as fixture:
        fixture.setattr(bars, "row", _captured_row)
        days = bars.build_store(root, days=SESSIONS, symbols=SYMBOLS)

    coverage = root / "normalized" / SUSPENSION_DATASET / f"date={days[-1]}" / "records.jsonl"
    coverage.parent.mkdir(parents=True)
    endpoints = [("TWSE", "https://www.twse.com.tw/rwd/zh/afterTrading/TWTAWU?startDate=20240101&endDate=20261231")]
    endpoints.extend(("TPEx", f"https://www.tpex.org.tw/www/zh-tw/bulletin/sprcHis?date={year}")
                     for year in (2024, 2025, 2026))
    coverage.write_text("".join(json.dumps({"metadata": {"normalized_row": {
        "dataset": SUSPENSION_DATASET, "record_kind": "fetch_coverage", "venue": venue,
        "api_endpoint": endpoint}}}) + "\n" for venue, endpoint in endpoints))
    return days


def _snapshot(backend, version, days, final_close):
    manifest = json.loads((backend.root / version_name(DEFAULT_FAMILY, version)).read_bytes())
    assert manifest["dataset_version_id"] == version
    digests = manifest["dataset_digests"]["daily_bars"]
    assert sorted(digests) == days
    for i, day in enumerate(days):
        close = final_close if day == bars.END else 100.0 + i
        assert digests[day] == DailyBarsStore.day_digest(fixture_row(s, day, close) for s in SYMBOLS)
    body = json.dumps({"days": sorted(digests.items()), "policy": POLICY.as_dict()},
                      sort_keys=True, separators=(",", ":"))
    return f"gmd-{bars.END}-{hashlib.sha256(body.encode()).hexdigest()[:40]}"


def _readonly_files(root):
    files = {}
    for path in (root, *root.rglob("*")):
        assert not path.stat().st_mode & 0o222, path
        if path.is_file():
            files[path.relative_to(root)] = hashlib.sha256(path.read_bytes()).digest()
    return files


def _check_read(root, days, final_close, snapshot, version, output, persona, *, reused=False):
    expected = [(day, final_close if day == bars.END else 100.0 + i) for i, day in enumerate(days)]
    reader = DailyBarsReader(root)
    try:
        assert reader.trade_dates() == days
        raw = reader.read_range(SYMBOLS, days[0], bars.END)
        for symbol in SYMBOLS:
            assert [(r["trade_date"], r["close"]) for r in raw[symbol]] == expected
    finally:
        reader._pool.shutdown(wait=True)

    resolve = wiring.build_gate_dataset_resolver({gmd.STORE_ROOT_ENV: str(root)}, now=lambda: bars.NOW)
    dataset = resolve({"dataset_id": wiring.GOVERNED_MARKET_DATASET_ID, "scope": wiring.WHOLE_MARKET_SCOPE})
    assert dataset["market_boundary"]["policy"] == POLICY.as_dict()
    assert dataset["dataset_id"] == dataset["snapshot_id"] == snapshot
    assert dataset["source_dataset_refs"] == [f"daily_bars:{snapshot}"]
    assert dataset["store_version_id"] == version
    assert [(r["date"], r["instrument"], r["close"]) for r in dataset["records"]] == [
        (day, symbol, close) for day, close in expected for symbol in sorted(SYMBOLS)]

    store = ResearchDemandStore(output / "demands.json", now=lambda: bars.NOW)
    demand = store.open("tenant-a", {**BODY, "persona_id": persona})
    gate = SharedReplicationGate(trial_counter_path=output / "trials.json",
                                 backtest_run_store=SharedBacktestRunStore(output / "runs.json"))
    search = TemplateDemandSearch(
        store=store, gate=gate, lock_path=output / "search.lock", cgroup_memory_max_path=output / "no-cgroup",
        context_loader=lambda _: {
            "dataset": dataset, "universe": list(SYMBOLS), "templates": entries("qlib_alpha158:KMID")})
    search.run(demand)
    [saved] = store.list("tenant-a", persona_id=persona)
    receipt = saved["discovery"]["template_search"]
    assert receipt["attempts"], receipt.get("reason")
    for attempt in receipt["attempts"].values():
        assert ("reused_from" in attempt) == reused
        assert attempt["dataset_id"] == snapshot
        assert attempt["store_version_id"] == version
    return dataset["records"]


@pytest.mark.usefixtures("template_search_memory")
def test_pinned_reads_and_search_receipts_survive_a_same_day_correction(tmp_path, monkeypatch):
    with TemporaryDirectory(dir=tmp_path) as directory:
        base = Path(directory)
        working, cache = base / "working", base / "cache"
        output = base / "research"
        backend = LocalDirBackend(base / "published")
        days = _build_market(working, monkeypatch)
        original, corrected = 100.0 + SESSIONS - 1, 700.0

        first = publish(working, backend, now=bars.NOW)
        assert first.status == "published"
        snapshot = _snapshot(backend, first.version_id, days, original)
        working_id = "working:" + socket.gethostname()
        records = _check_read(working, days, original, snapshot, working_id, output, "plain")
        with materialize(first.version_id, backend, cache, cap_bytes=CACHE_BYTES) as pinned:
            before = _readonly_files(pinned)
            pinned_records = _check_read(pinned, days, original, snapshot, first.version_id, output, "first", reused=True)
            assert pinned_records == records
            assert _readonly_files(pinned) == before

        assert DailyBarsStore(working).write_day(
            bars.END, [_captured_row(s, bars.END, corrected) for s in SYMBOLS], ingest_run_id="r-" + bars.END)
        second = publish(working, backend, now=bars.NOW + timedelta(seconds=1))
        assert second.status == "published" and second.parent_version_id == first.version_id
        assert second.version_id != first.version_id
        changed = _snapshot(backend, second.version_id, days, corrected)
        assert changed != snapshot
        with materialize(second.version_id, backend, cache, cap_bytes=CACHE_BYTES) as pinned:
            second_files = _readonly_files(pinned)
            _check_read(pinned, days, corrected, changed, second.version_id, output, "second")
            assert _readonly_files(pinned) == second_files

        with materialize(first.version_id, backend, cache, cap_bytes=CACHE_BYTES) as pinned:
            assert _readonly_files(pinned) == before
            replay = _check_read(pinned, days, original, snapshot, first.version_id, output, "replay", reused=True)
            assert replay == records
            assert _readonly_files(pinned) == before
        assert evict_cache(cache, cap_bytes=0).within_cap
