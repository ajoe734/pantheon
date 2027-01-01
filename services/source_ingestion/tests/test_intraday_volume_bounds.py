"""Pantheon stores volume components of the 1-minute capture symbols only
(INTRADAY-CLOSE-CAPTURE-ODD-LOT-BASIS-20261225-DEV-3).

2330 and 0050 report rows are the real 2026-12-22 figures; every other symbol is synthetic.
"""

from __future__ import annotations

import gc
import hashlib
import json
import os
import shutil
from dataclasses import replace
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest

from services.source_ingestion import provider_adapters
from services.source_ingestion.connector_definitions import collector_host
from services.source_ingestion.connectors import collector_bundle
from services.source_ingestion.connectors.base import SourceEvidenceError
from services.source_ingestion.connectors.collector_bundle import deferred_collector_acknowledgement
from services.source_ingestion.market_data_storage import MarketDataStorageWriter
from services.source_ingestion.tests.test_intraday_volume_basis import (
    COMPONENT_CATEGORIES,
    DEC22,
    DEC22_NOW,
    ODD_LOT_CASES,
    _adapter,
    _bars_total_shares,
    _closing_report_line,
    _collector_modules,
    _ingest,
    _judge,
    _odd_lot_case,
    _official_line,
    _publish_components,
    _store,
    _write_jsonl,
)
from services.source_ingestion.connectors.collector_bundle import CollectorBundleAdapter, LocalDirectoryBundleTransport
from services.source_ingestion.tests.test_collector_priority_latest_boundary_verify import (
    _make_price_bundle,
    _PriceWorld,
)

ENV = "SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS"
OTHERS = ("1101", "2317", "6669")
LATER = "volume-components-20261222T110000Z"


@pytest.fixture(autouse=True)
def _status_clock(monkeypatch):
    # The fixture bundles finish on 2026-12-22; judge the collector status as of that evening.
    monkeypatch.setattr(collector_bundle, "observed_from_collector_status", partial(
        collector_bundle.observed_from_collector_status,
        now=datetime(2026, 12, 22, 11, 0, tzinfo=timezone.utc)))


def _items():
    """The four reports with 2330, 0050 and three symbols nobody captures."""
    reports = _collector_modules()[2]
    payload = {}
    for category in COMPONENT_CATEGORIES:
        rows = list(reports.ROWS[category])
        template = next(r for r in rows if r[0] == "2330")
        payload[category] = reports.report_payload(
            category, rows=[*rows, *([code, *template[1:]] for code in OTHERS)])
    return reports.collect(payload)


def _lines(root: Path, layer: str) -> list[str]:
    return [line for path in sorted((root / layer).rglob("*.jsonl"))
            if "tw_price_daily_volume_components" in path.parts
            for line in path.read_text(encoding="utf-8").splitlines()]


def _stored(root: Path) -> list[tuple[str, str]]:
    rows = [json.loads(line)["metadata"]["normalized_row"] for line in _lines(root, "normalized")]
    return sorted((r["symbol"], r["category"]) for r in rows)


def _cache_dirs(root: Path) -> list[Path]:
    return sorted((root / "raw").rglob("bundle-volume-components-*"))


def _expected(*symbols: str) -> list[tuple[str, str]]:
    return sorted((s, c) for s in symbols for c in COMPONENT_CATEGORIES)


def _deliver(adapter, root: Path, *, cursor: str | None = None, run: str):
    """One pull the way the configured scheduler does it: persist, then acknowledge."""
    with deferred_collector_acknowledgement():
        result = _ingest(adapter, root, cursor=cursor, run=run)
    result.delivery.acknowledge()
    return result


def _setup(tmp_path: Path, monkeypatch, symbols: str = "2330.TWSE,0050.TWSE"):
    monkeypatch.setenv(ENV, symbols)
    root, host = tmp_path / "root", tmp_path / "host"
    _publish_components(host, _items())
    return root, host, _adapter(host, root)


def _basis(root: Path, symbol: str):
    res = _judge(root, _odd_lot_case(root, symbol), symbol)
    basis = res.source_refs["volume_basis"]
    return (res.outcome, res.reason, basis["comparable_volume"],
            [(c["category"], c["shares"]) for c in basis["components"]])


@pytest.mark.parametrize("symbol", sorted(ODD_LOT_CASES))
def test_filtered_components_reconcile_the_same_as_the_whole_market(tmp_path, monkeypatch, symbol):
    results = {}
    for name, listed in (("filtered", "2330.TWSE,0050.TWSE"), ("whole", ",".join(("2330", "0050", *OTHERS)))):
        root, _, adapter = _setup(tmp_path / name, monkeypatch, listed)
        _odd_lot_case(root, symbol)
        _ingest(adapter, root)
        results[name] = _basis(root, symbol)

    assert results["filtered"] == results["whole"]
    outcome, _, comparable, components = results["filtered"]
    assert outcome == "pass"
    assert comparable == str(ODD_LOT_CASES[symbol]["minute"])
    assert [int(shares) for _, shares in components] == list(ODD_LOT_CASES[symbol]["components"])


def test_only_listed_symbols_reach_normalized_raw_and_bundle_cache(tmp_path, monkeypatch):
    root, _, adapter = _setup(tmp_path, monkeypatch)
    result = _deliver(adapter, root, run="components-1")

    assert len(result.records) == 8
    assert _stored(root) == _expected("0050", "2330")
    raw = _lines(root, "raw")
    assert len(raw) == 8
    assert not any(code in line for line in raw for code in ('"symbol": "1101"', '"symbol":"1101"'))
    (cache,) = _cache_dirs(root)
    manifest = json.loads((cache / "manifest.json").read_text(encoding="utf-8"))
    cached = {p.name for p in cache.iterdir()} - {"manifest.json", "persisted_boundary.json"}
    assert len(manifest["items"]) == len(cached) == 8
    assert cached == {Path(i["raw_path"]).name for i in manifest["items"]}


@pytest.mark.parametrize("value", [None, "", " , "])
def test_without_a_symbol_list_the_bundle_stays_pending_with_a_reason(tmp_path, monkeypatch, value):
    root, _, adapter = _setup(tmp_path, monkeypatch)
    if value is None:
        monkeypatch.delenv(ENV)
    else:
        monkeypatch.setenv(ENV, value)
    result = _deliver(adapter, root, run="components-1")

    assert not result.records and not result.no_new_data and not result.complete
    assert result.next_cursor is None
    assert result.observed["health_state"] == "degraded"
    assert any(f"intraday_symbol_list_unavailable:{ENV}" in reason for reason in result.observed["reasons"])
    assert not _lines(root, "normalized") and not _lines(root, "raw") and not _cache_dirs(root)

    monkeypatch.setenv(ENV, "2330.TWSE")
    assert len(_deliver(adapter, root, cursor=result.next_cursor, run="components-2").records) == 4


def test_list_lost_after_consumption_is_not_reported_as_no_new_data(tmp_path, monkeypatch):
    root, _, adapter = _setup(tmp_path, monkeypatch)
    first = _deliver(adapter, root, run="components-1")
    monkeypatch.delenv(ENV)
    again = _deliver(adapter, root, cursor=first.next_cursor, run="components-2")

    assert not again.no_new_data and again.observed["health_state"] == "degraded"
    assert any("intraday_symbol_list_unavailable" in reason for reason in again.observed["reasons"])


def _setup_after_price(tmp_path, monkeypatch, symbols="2330.TWSE,0050.TWSE"):
    monkeypatch.setenv(ENV, symbols)
    root, host = tmp_path / "root", tmp_path / "host"
    adapter = _adapter(host, root)
    _publish_price(host)
    price = _deliver(adapter, root, run="price-1")
    _publish_components_after_price(host)
    return root, host, adapter, price.next_cursor


def test_repeat_pulls_and_republished_bundles_write_nothing_new(tmp_path, monkeypatch):
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch)
    first = _deliver(adapter, root, cursor=cursor, run="components-1")
    written = (_lines(root, "normalized"), _lines(root, "raw"))

    again = _deliver(adapter, root, cursor=first.next_cursor, run="components-2")
    assert not again.records and again.no_new_data
    _publish_components(host, _items(), run_id=LATER)
    _host_status(host)
    republished = _deliver(adapter, root, cursor=again.next_cursor, run="components-3")
    assert not republished.records and republished.no_new_data and republished.complete
    assert republished.next_cursor.endswith(LATER)
    settled = _deliver(adapter, root, cursor=republished.next_cursor, run="components-4")
    assert not settled.records and settled.no_new_data
    assert (_lines(root, "normalized"), _lines(root, "raw")) == written


def test_a_grown_list_adds_only_the_new_symbol(tmp_path, monkeypatch):
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch, "2330.TWSE")
    first = _deliver(adapter, root, cursor=cursor, run="components-1")

    monkeypatch.setenv(ENV, "2330.TWSE,0050.TWSE")
    # The already consumed boundary stays accepted.
    assert _deliver(adapter, root, cursor=first.next_cursor, run="components-2").no_new_data
    _publish_components(host, _items(), run_id=LATER)
    _host_status(host)
    second = _deliver(adapter, root, cursor=first.next_cursor, run="components-3")

    assert len(second.records) == 4
    assert _stored(root) == _expected("0050", "2330")
    for symbol in ODD_LOT_CASES:
        assert _basis(root, symbol)[0] == "pass"


def test_capped_pulls_deliver_every_listed_row_once_even_if_the_list_shrinks(tmp_path, monkeypatch):
    root, _, adapter = _setup(tmp_path, monkeypatch, "1101,2317,0050,2330")
    cursor, sizes = None, []
    for attempt in range(8):
        with deferred_collector_acknowledgement():
            result = adapter.pull(cursor=cursor, max_records=3)
        if result.records:
            MarketDataStorageWriter(root).write_run(
                result=SimpleNamespace(records=result.records,
                                       run=SimpleNamespace(ingest_run_id=f"components-{attempt}")),
                connector=adapter.connector())
        result.delivery.acknowledge()
        sizes.append(len(result.records))
        cursor = result.next_cursor
        if attempt == 0:
            monkeypatch.setenv(ENV, "2317,0050,2330")  # 1101 leaves after its first rows
        if result.complete:
            break

    assert result.complete and all(size <= 3 for size in sizes)
    stored = _stored(root)
    assert len(stored) == len(set(stored))
    assert set(_expected("0050", "2317", "2330")) <= set(stored)


def test_list_is_capped_like_the_minute_capture(tmp_path, monkeypatch):
    filler = [f"{n}" for n in range(3000, 3200)]
    root, _, adapter, cursor = _setup_after_price(tmp_path, monkeypatch, ",".join([*filler, "2330"]))
    result = _deliver(adapter, root, cursor=cursor, run="components-1")

    assert not result.records and result.no_new_data
    assert not _lines(root, "normalized")


def test_components_outside_a_components_run_are_rejected(tmp_path, monkeypatch):
    monkeypatch.setenv(ENV, "2330")
    host, root = tmp_path / "host", tmp_path / "root"
    _publish_components(host, _items(), run_id="close-2026-12-22-1800")
    with pytest.raises(SourceEvidenceError):
        _adapter(host, root).pull()


PRICE_RUN = "close-2026-12-22-1440"
PRICE_AT = "2026-12-22T06:40:00Z"
# The collector writes status.json for price runs only; a components run leaves it as it was.
HOST_PRICE = {"status": "complete", "last_run_at": PRICE_AT, "last_run_id": PRICE_RUN}
MISMATCH = {"collector_complete_time_mismatch", "collector_complete_run_mismatch"}


def _publish_price(host: Path, fetched_at: str = PRICE_AT, *, status: str = "complete") -> None:
    bundle, config, reports = _collector_modules()
    source = reports.SOURCE
    policy = config.load_collector_config(config.DEFAULT_POLICY_PATH, env={}).get_source(source)
    spider, transport, _ = reports.make_spider({})
    fields = ["證券代號", "證券名稱", "成交股數", "開盤價", "最高價", "最低價", "收盤價"]
    table = {"fields": fields, "data": [["2330", "台積電", "23,081,444", "2,145", "2,180", "2,135", "2,145"]]}
    transport.register(spider.build_date_url(reports.DAY),
                       json.dumps({"stat": "OK", "date": "20261222", "tables": [table]}))
    writer = bundle.BundleWriter(host, policies={source: policy})
    writer.write_bundle(policy=policy, run_id=PRICE_RUN, items=spider.collect(dates=(reports.DAY,), fetched_at=fetched_at),
                        started_at=PRICE_AT, finished_at=PRICE_AT, status=status)
    _host_status(host)


def _host_status(host: Path, **status) -> None:
    bundle, _, reports = _collector_modules()
    bundle.BundleWriter(host).update_host_status(source_id=reports.SOURCE, **{**HOST_PRICE, **status})


def _publish_components_after_price(host: Path, **status) -> None:
    # This helper's write_bundle also writes status; the runner's components run does not.
    _publish_components(host, _items())
    _host_status(host, **status)


def _health(result) -> tuple[str, tuple[str, ...]]:
    return result.observed["health_state"], tuple(result.observed["reasons"])


# 0 keeps plain cursor order; 1800 is the hosted price cadence with the newest-close path.
@pytest.mark.parametrize("cadence", [0, 1800])
@pytest.mark.parametrize("price_consumed_first", [False, True])
def test_newest_components_bundle_does_not_degrade_the_price_source(
        tmp_path, monkeypatch, price_consumed_first, cadence):
    monkeypatch.setenv(ENV, "2330.TWSE")
    host, root = tmp_path / "host", tmp_path / "root"
    adapter = replace(_adapter(host, root), cadence_seconds=cadence)
    _publish_price(host)
    cursor = None
    if price_consumed_first:
        first = _deliver(adapter, root, run="price-1")
        assert _health(first) == ("healthy", ())
        cursor = first.next_cursor
    _publish_components_after_price(host)

    result = _deliver(adapter, root, cursor=cursor, run="components-1")
    assert result.complete and result.next_cursor.endswith("volume-components-20261222T100000Z")
    assert _health(result) == ("healthy", ())
    idle = _deliver(adapter, root, cursor=result.next_cursor, run="components-2")
    assert idle.no_new_data and _health(idle) == ("healthy", ())


@pytest.mark.parametrize("status, reason", [
    ({"last_run_id": "close-2026-12-22-1500"}, "collector_complete_run_mismatch"),
    ({"last_run_at": "2026-12-22T07:00:00Z"}, "collector_complete_time_mismatch"),
    # Host status naming the components run itself is not a price run.
    ({"last_run_id": "volume-components-20261222T100000Z", "last_run_at": "2026-12-22T10:01:00Z"},
     "collector_complete_run_mismatch"),
    ({"status": "paused", "paused_reason": "http_429"}, "collector_source_paused:http_429"),
    ({"status": "failed"}, "collector_source_failed"),
])
def test_real_price_status_problems_still_degrade_under_a_components_bundle(tmp_path, monkeypatch, status, reason):
    monkeypatch.setenv(ENV, "2330.TWSE")
    host, root = tmp_path / "host", tmp_path / "root"
    _publish_price(host)
    _publish_components_after_price(host, **status)
    adapter = _adapter(host, root)

    result = _deliver(adapter, root, run="components-1")
    idle = _deliver(adapter, root, cursor=result.next_cursor, run="components-2")

    for pulled in (result, idle):
        assert pulled.observed["health_state"] == "degraded" and reason in pulled.observed["reasons"]
    assert not idle.no_new_data


# A rejected newest session raises on the newest-close path (1800), so only cursor order reaches health.
@pytest.mark.parametrize("fetched_at, accepted, cadence", [
    (PRICE_AT, True, 0), (PRICE_AT, True, 1800), ("2026-12-22T05:29:59Z", False, 0)])
def test_price_bundle_from_an_earlier_pull_keeps_its_verdict(tmp_path, monkeypatch, fetched_at, accepted, cadence):
    monkeypatch.setenv(ENV, "2330.TWSE")
    host, root = tmp_path / "host", tmp_path / "root"
    adapter = replace(_adapter(host, root), cadence_seconds=cadence)
    _publish_price(host, fetched_at)
    first = _deliver(adapter, root, run="price-1")
    assert first.next_cursor.endswith(PRICE_RUN)
    assert bool(first.observed.get("rejected_bundles")) is not accepted
    _publish_components_after_price(host)

    # A new adapter, as after a restart: only the persisted cursor and files carry over.
    adapter = replace(_adapter(host, root), cadence_seconds=cadence)
    result = _deliver(adapter, root, cursor=first.next_cursor, run="components-1")
    idle = _deliver(adapter, root, cursor=result.next_cursor, run="components-2")

    for pulled in (result, idle):
        assert "rejected_bundles" not in pulled.observed  # the price bundle is not pulled again
        assert pulled.observed["health_state"] == ("healthy" if accepted else "degraded")
        assert ("collector_price_bundle_unverified" in pulled.observed["reasons"]) is not accepted
    assert idle.no_new_data is accepted


def test_cursor_short_of_the_components_bundle_still_degrades(tmp_path, monkeypatch):
    monkeypatch.setenv(ENV, "2330.TWSE")
    host, root = tmp_path / "host", tmp_path / "root"
    _publish_price(host)
    _publish_components_after_price(host)

    with deferred_collector_acknowledgement():
        result = _adapter(host, root).pull(max_records=2)

    assert not result.complete and result.observed["health_state"] == "degraded"
    assert "collector_complete_boundary_unverified" in result.observed["reasons"]
    assert not MISMATCH & set(result.observed["reasons"])


@pytest.mark.parametrize("claims_components", [False, True])
def test_components_without_any_price_bundle_stay_degraded(tmp_path, monkeypatch, claims_components):
    root, host, adapter = _setup(tmp_path, monkeypatch, "2330.TWSE")
    if not claims_components:
        _host_status(host)

    result = _deliver(adapter, root, run="components-1")
    idle = _deliver(adapter, root, cursor=result.next_cursor, run="components-2")
    for pulled in (result, idle):
        assert pulled.observed["health_state"] == "degraded"
        assert "collector_price_bundle_unverified" in pulled.observed["reasons"]
    assert not idle.no_new_data


@pytest.mark.parametrize("price_status", ["partial", "paused", "wrong_source"])
def test_unverified_price_cannot_back_components_or_idle(tmp_path, monkeypatch, price_status):
    monkeypatch.setenv(ENV, "2330.TWSE")
    host, root = tmp_path / "host", tmp_path / "root"
    adapter = _adapter(host, root)
    _publish_price(host, status="complete" if price_status == "wrong_source" else price_status)
    _publish_components_after_price(host)
    if price_status == "wrong_source":
        # Exercise the consumer's source check even if a metadata provider returns another source.
        verified = type(adapter)._verified_metadata

        def wrong_source(self, *args, **kwargs):
            bundle = verified(self, *args, **kwargs)
            return replace(bundle, source_id="other") if bundle.run_id == PRICE_RUN else bundle

        monkeypatch.setattr(type(adapter), "_verified_metadata", wrong_source)

    result = _deliver(adapter, root, cursor=f"{PRICE_AT}#{PRICE_RUN}", run="components-1")
    idle = _deliver(adapter, root, cursor=result.next_cursor, run="components-2")
    assert result.complete and len(result.records) == 4
    assert (_health(result)[0], _health(idle)[0], idle.no_new_data) == ("degraded", "degraded", False)


@pytest.mark.parametrize("case", ["partial", "paused", "wrong_source", "missing", "components"])
def test_observation_requires_an_independent_complete_price_bundle(tmp_path, monkeypatch, case):
    root, host, adapter = _setup(tmp_path, monkeypatch)
    _publish_price(host)
    entries = json.loads((host / "bundles" / "index.json").read_text())["bundles"]
    bundles = {e["run_id"]: adapter._verified_metadata(adapter.transport, e) for e in entries}
    boundary = bundles["volume-components-20261222T100000Z"]
    price = bundles[PRICE_RUN]
    if case in {"partial", "paused"}:
        price = replace(price, manifest={**price.manifest, "status": case})
    elif case == "wrong_source":
        price = replace(price, source_id="other")
    else:
        price = boundary if case == "components" else None
        _host_status(host, last_run_id=boundary.run_id, last_run_at="2026-12-22T10:01:00Z")
    observed = collector_bundle.observed_from_collector_status(
        adapter.read_status(), source_id=adapter.source_id, cursor=boundary.cursor,
        verified_bundle=boundary, host_run_bundle=price, delivery_complete=True, cadence_seconds=86400)
    assert observed["health_state"] == "degraded"
    assert "collector_price_bundle_unverified" in observed["reasons"]


def test_the_scheduler_acknowledges_a_capacity_refusal_and_replays_it_later(tmp_path, monkeypatch):
    """Formal scheduled path: ConfiguredConnectorFetcher + IngestionScheduler, hosted price cadence."""
    monkeypatch.setenv(ENV, "2330.TWSE")
    bundle, _, reports = _collector_modules()
    host = tmp_path / "host"
    world = _PriceWorld(tmp_path, monkeypatch, reports.SOURCE, cadence_seconds=1800)
    world.transport = LocalDirectoryBundleTransport(host)
    object.__setattr__(world.transport, "reads", [])  # frozen; the world clears it each tick
    world.now = datetime(2026, 12, 22, 11, 0, tzinfo=timezone.utc)

    def tick():
        done = world.run_tick()
        assert done.run.status.value == "completed" and not world.dlq_entries()
        return done, world.fetch_state()["collector_outcome"]["observed"]["health_state"]

    _publish_price(host)
    assert tick()[1] == "healthy"
    monkeypatch.setattr(collector_bundle, "VOLUME_COMPONENTS_MAX_BUNDLES", 0)
    _publish_components_after_price(host)
    for _ in range(2):  # the refusal, then an idle tick while still full
        done, health = tick()
        assert done.run.raw_count == 0 and health == "degraded"
        assert done.watermark.value.endswith("volume-components-20261222T100000Z")
    monkeypatch.setattr(collector_bundle, "VOLUME_COMPONENTS_MAX_BUNDLES", 5)
    done, health = tick()
    assert done.run.raw_count == 4 and done.watermark.value.endswith("volume-components-20261222T100000Z")
    assert tick()[1] == "healthy"


# ---- source consistency: the digest, the item id and the raw response all have to agree ------------


def _component_bundle(host: Path) -> Path:
    (path,) = (host / "bundles").rglob("volume-components-20261222T100000Z")
    return path


def _alter_row(bundle: Path, change: dict, *, legacy: bool) -> None:
    """Change the published 2330 odd-lot row only; ``legacy`` drops the digest older bundles lack."""
    items = bundle / "items.jsonl"
    rows = [json.loads(line) for line in items.read_text(encoding="utf-8").splitlines()]
    next(r for r in rows if r["symbol"] == "2330" and r["category"] == "intraday_odd").update(change)
    items.write_text("".join(json.dumps(r, sort_keys=True, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
    if legacy:
        manifest.pop("items_sha256", None)
    (bundle / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


@pytest.mark.parametrize("legacy, change, reason", [
    (False, {"volume": 42}, "items_sha256"),
    (True, {"volume": 42}, "raw response"),
    (True, {"market": "TPEX"}, "raw response"),
    (True, {"symbol": "9999"}, "item id"),  # would otherwise drop out of the symbol filter unseen
    (True, {"dataset": "tw_price_daily"}, "another dataset"),  # would otherwise pass as a daily close
])
def test_an_altered_items_row_is_neither_published_nor_acknowledged(tmp_path, monkeypatch, legacy, change, reason):
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch)
    _alter_row(_component_bundle(host), change, legacy=legacy)

    with pytest.raises(SourceEvidenceError, match=reason):
        _deliver(adapter, root, cursor=cursor, run="components-1")

    assert not _lines(root, "normalized") and not _lines(root, "raw")
    assert not _cache_dirs(root)


# ---- unstored cached rows stay visible -------------------------------------------------------------


@pytest.mark.parametrize("queue", [600, 0])
def test_cached_rows_the_shrunk_list_leaves_unstored_stay_degraded_until_sealed(tmp_path, monkeypatch, queue):
    monkeypatch.setattr(collector_bundle, "VOLUME_COMPONENTS_MAX_DEFERRED", queue)
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch)
    with deferred_collector_acknowledgement():
        assert len(adapter.pull(cursor=cursor).records) == 8  # cached, stopped before write_run
    del adapter
    gc.collect()

    adapter = _adapter(host, root)
    monkeypatch.setenv(ENV, "2330.TWSE")
    first = _deliver(adapter, root, cursor=cursor, run="shrunk")
    _publish_price_again(host)
    price = _deliver(adapter, root, cursor=first.next_cursor, run="price-2")
    idle = [_deliver(adapter, root, cursor=price.next_cursor, run=f"idle-{i}") for i in (1, 2)]

    assert len(first.records) == 4 and price.records and price.next_cursor != first.next_cursor
    for pull in (first, price, *idle):
        assert pull.observed["health_state"] == "degraded"
        assert "collector_volume_components_rows_unstored:1" in pull.observed["reasons"]

    monkeypatch.setenv(ENV, "2330.TWSE,0050.TWSE")
    _deliver(adapter, root, cursor=price.next_cursor, run="restored")
    (cache,) = _cache_dirs(root)
    assert collector_bundle.sealed_component_cache(cache) and _stored(root) == _expected("0050", "2330")
    assert _deliver(adapter, root, cursor=price.next_cursor, run="settled").observed["health_state"] == "healthy"


def _publish_price_again(host: Path, *, status: str = "complete", run_id: str = PRICE_RUN + "-later",
                         at: str = "2026-12-22T10:30:00Z") -> None:
    """A later complete price run, so a price pull follows the consumed components bundle."""
    bundle, config, reports = _collector_modules()
    (first,) = [p for p in (host / "bundles").rglob("manifest.json") if p.parent.name == PRICE_RUN]
    policy = config.load_collector_config(config.DEFAULT_POLICY_PATH, env={}).get_source(reports.SOURCE)
    spider, transport, _ = reports.make_spider({})
    fields = ["證券代號", "證券名稱", "成交股數", "開盤價", "最高價", "最低價", "收盤價"]
    table = {"fields": fields, "data": [["2330", "台積電", "23,081,444", "2,145", "2,180", "2,135", "2,150"]]}
    transport.register(spider.build_date_url(reports.DAY),
                       json.dumps({"stat": "OK", "date": "20261222", "tables": [table]}))
    bundle.BundleWriter(host, policies={reports.SOURCE: policy}).write_bundle(
        policy=policy, run_id=run_id, items=spider.collect(dates=(reports.DAY,), fetched_at=PRICE_AT),
        started_at=at, finished_at=at, status=status)
    _host_status(host, last_run_id=run_id, last_run_at=at)


@pytest.mark.parametrize("field", ["volume", "symbol", "response_sha256", "fields", "source_rows"])
def test_a_raw_record_lacking_a_field_is_refused_on_both_sides(tmp_path, monkeypatch, field):
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch)
    items = _items()
    (index,) = [i for i, item in enumerate(items) if item.item_id.endswith("-2330-block")]
    record = json.loads(items[index].raw_bytes)
    del record[field]
    items[index] = replace(items[index], raw_bytes=json.dumps(record, ensure_ascii=False).encode("utf-8"))
    _publish_components(host, items, run_id=LATER)
    _publish_price_again(host)
    (bad,) = [p for p in (host / "bundles").rglob(LATER) if p.is_dir()]
    collector = _collector_modules()[0]

    with pytest.raises(collector.BundleIntegrityError, match="required fields"):
        collector.verify_component_bundle_directory(bad)
    # The earlier sound bundle is left out so only the damaged one can deliver component rows.
    index_path = host / "bundles" / "index.json"
    listed = json.loads(index_path.read_text(encoding="utf-8"))
    listed["bundles"] = [e for e in listed["bundles"]
                         if not e["run_id"].startswith("volume-components-") or e["run_id"] == LATER]
    index_path.write_text(json.dumps(listed), encoding="utf-8")

    result = _deliver(adapter, root, cursor=cursor, run="components-1")

    assert [r for r in result.records if r.metadata["dataset"] == "tw_price_daily"]  # the price goes on
    assert not _stored(root) and not _cache_dirs(root)
    assert bad.is_dir() and result.observed["health_state"] == "degraded"
    assert any("collector_volume_components_unreadable" in r for r in result.observed["reasons"])


@pytest.mark.parametrize("cadence", [0, 1800])
@pytest.mark.parametrize("later_price", [False, True])
def test_a_busy_components_store_does_not_hold_back_prices(tmp_path, monkeypatch, cadence, later_price):
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch)
    adapter = replace(adapter, cadence_seconds=cadence)
    if later_price:
        _publish_price_again(host)

    with collector_bundle.lock_volume_components(root):
        first = _deliver(adapter, root, cursor=cursor, run="busy-1")
        second = _deliver(adapter, root, cursor=first.next_cursor, run="busy-2")
        assert not _stored(root) and not _cache_dirs(root)

    assert bool(first.records) == later_price
    assert not later_price or first.next_cursor.endswith("-later")
    assert not second.records and second.no_new_data  # the scheduler's criterion for an empty pull
    for result in (first, second):
        assert "collector_volume_components_store_busy:1" in result.observed["reasons"]
    caught_up = _deliver(adapter, root, cursor=second.next_cursor, run="free")
    assert len(caught_up.records) == 8 and _stored(root) == _expected("0050", "2330")


# ---- consumed bundles are read again within one bounded budget -------------------------------------


class _ClockedTransport(LocalDirectoryBundleTransport):
    """Every read of a components file takes one second of a fixed clock."""

    def __init__(self, host: Path, clock: list[float]):
        super().__init__(host)
        self.clock, self.component_reads, self.reads = clock, [], []

    def read(self, relative_path: str, *, max_bytes: int) -> bytes:
        if "volume-components" in relative_path:
            self.clock[0] += getattr(self, "cost", 1.0)
            self.component_reads.append(relative_path)
        return super().read(relative_path, max_bytes=max_bytes)


def test_consumed_bundles_without_listed_rows_are_reread_in_bounded_steps_once(tmp_path, monkeypatch):
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch, "9999.TWSE")
    for minute in range(1, 19):
        _publish_components(host, _items(), run_id=f"volume-components-20261222T10{minute:02d}00Z")
    _host_status(host)
    cursor = _deliver(adapter, root, cursor=cursor, run="consume").next_cursor
    collector_bundle._COMPONENT_ROWS.clear()  # as after a restart
    collector_bundle._METADATA_CACHE.clear()

    clock = [0.0]
    monkeypatch.setattr(collector_bundle.time, "monotonic", lambda: clock[0])
    transport = _ClockedTransport(host, clock)
    adapter = replace(adapter, transport=transport, read_budget_seconds=15)
    reads = []
    for i in range(6):
        if i == 0:
            _publish_price_again(host)
        transport.component_reads = []
        collector_bundle._METADATA_CACHE.clear()  # only the judged rows may spare a read
        result = _deliver(adapter, root, cursor=cursor, run=f"pull-{i}")
        if i == 0:
            assert result.records  # the price run is not held back
        cursor = result.next_cursor
        reads.append(len(transport.component_reads))

    per_pull = 2 * collector_bundle.VOLUME_COMPONENTS_MAX_REREADS
    # Two more reads: the newest consumed bundle is the boundary an idle pull re-verifies.
    assert max(reads) <= per_pull + 2, reads
    assert reads[-1] <= 2 and result.observed["health_state"] == "healthy", reads


# ---- failed reads, cache completion and unsealed caches stay inside their limits -------------------


def _publish_many(host: Path, count: int) -> list[str]:
    runs = [f"volume-components-20261222T10{minute:02d}00Z" for minute in range(1, count + 1)]
    for run in runs:
        _publish_components(host, _items(), run_id=run)
    _host_status(host)
    return runs


def _restart() -> None:
    collector_bundle._COMPONENT_ROWS.clear()
    collector_bundle._COMPONENT_VERDICTS.clear()
    collector_bundle._COMPONENT_BLOCKED.clear()
    collector_bundle._COMPONENT_RUN_DIGESTS.clear()
    collector_bundle._METADATA_CACHE.clear()


def _clocked(adapter, host: Path, monkeypatch, budget: float):
    clock = [0.0]
    monkeypatch.setattr(collector_bundle.time, "monotonic", lambda: clock[0])
    transport = _ClockedTransport(host, clock)
    return replace(adapter, transport=transport, read_budget_seconds=budget), transport


def test_failed_rereads_are_charged_to_the_read_limit(tmp_path, monkeypatch):
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch, "9999.TWSE")
    _publish_many(host, 11)
    cursor = _deliver(adapter, root, cursor=cursor, run="consume").next_cursor
    _publish_price_again(host)
    cursor = _deliver(adapter, root, cursor=cursor, run="price-2").next_cursor
    _restart()
    for items in (host / "bundles").rglob("volume-components-*/items.jsonl"):
        items.write_bytes(b"")
    adapter, transport = _clocked(adapter, host, monkeypatch, 15)

    result = _deliver(adapter, root, cursor=cursor, run="idle")

    assert len(transport.component_reads) <= 2 * collector_bundle.VOLUME_COMPONENTS_MAX_REREADS
    assert result.observed["health_state"] == "degraded"
    assert any("volume_components_unreadable" in r for r in result.observed["reasons"])


def test_unreadable_bundles_do_not_hold_back_a_complete_one(tmp_path, monkeypatch):
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch, "9999.TWSE")
    runs = _publish_many(host, 8)
    cursor = _deliver(adapter, root, cursor=cursor, run="consume").next_cursor
    for run in ("volume-components-20261222T100000Z", *runs[:-1]):
        (bundle,) = (host / "bundles").rglob(run)
        for raw in (bundle / "raw").iterdir():
            raw.unlink()
    monkeypatch.setenv(ENV, "2330.TWSE")

    pulls = [_deliver(adapter, root, cursor=cursor, run=f"pull-{i}") for i in range(3)]

    assert "collector_volume_components_unreadable:8" in pulls[0].observed["reasons"]
    # Unreadable ones are never called a capacity refusal; the ninth waits its turn in the first pull only.
    assert not any("capacity_full" in r for p in pulls[1:] for r in p.observed["reasons"])
    assert _stored(root) == _expected("2330")  # the ninth, complete one got its turn


def test_more_consumed_bundles_than_the_row_cache_are_all_judged(tmp_path, monkeypatch):
    monkeypatch.setattr(collector_bundle, "_COMPONENT_ROWS_ENTRIES", 4)
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch, "9999.TWSE")
    _publish_many(host, 19)
    cursor = _deliver(adapter, root, cursor=cursor, run="consume").next_cursor
    _publish_price_again(host)
    cursor = _deliver(adapter, root, cursor=cursor, run="price-2").next_cursor
    _restart()

    pulls = [_deliver(adapter, root, cursor=cursor, run=f"idle-{i}") for i in range(4)]

    assert any("volume_components_unjudged" in r for r in pulls[0].observed["reasons"])
    assert not any("capacity_full" in r for p in pulls for r in p.observed["reasons"])
    assert pulls[-1].observed["health_state"] == "healthy", pulls[-1].observed["reasons"]


def _stopped_before_ack(tmp_path, monkeypatch):
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch)
    with deferred_collector_acknowledgement():
        assert len(_ingest(adapter, root, cursor=cursor, run="components-1").records) == 8
    gc.collect()  # releases the store lock, as the stopped process would
    (cache,) = _cache_dirs(root)
    return root, host, _adapter(host, root), cursor, cache


@pytest.mark.parametrize("lost", [0, 8])
def test_completing_a_cache_shares_the_read_budget(tmp_path, monkeypatch, lost):
    root, host, adapter, cursor, cache = _stopped_before_ack(tmp_path, monkeypatch)
    for path in sorted(p for p in cache.iterdir() if p.name != "manifest.json")[:lost]:
        path.unlink()
    adapter, transport = _clocked(adapter, host, monkeypatch, 3)

    raw_reads = []
    for i in range(8):
        transport.component_reads = []
        collector_bundle._METADATA_CACHE.clear()
        cursor = _deliver(adapter, root, cursor=cursor, run=f"seal-{i}").next_cursor
        raw_reads.append(sum("/raw/" in path for path in transport.component_reads))
        if collector_bundle.sealed_component_cache(cache):
            break

    assert collector_bundle.sealed_component_cache(cache), raw_reads
    assert sum(raw_reads) == lost and max(raw_reads) <= 3, raw_reads


def test_a_cache_that_cannot_be_sealed_stays_degraded_while_prices_flow(tmp_path, monkeypatch):
    root, host, adapter, cursor, cache = _stopped_before_ack(tmp_path, monkeypatch)
    limit = collector_bundle.VOLUME_COMPONENTS_MAX_BYTES
    monkeypatch.setattr(collector_bundle, "VOLUME_COMPONENTS_MAX_BYTES",
                        collector_bundle.volume_components_usage(root)["total_bytes"])
    first = _deliver(adapter, root, cursor=cursor, run="full")
    _publish_price_again(host)
    price = _deliver(adapter, root, cursor=first.next_cursor, run="price-2")
    idle = [_deliver(adapter, root, cursor=price.next_cursor, run=f"idle-{i}") for i in (1, 2)]

    assert price.records and price.next_cursor != first.next_cursor
    assert not (cache / "persisted_boundary.json").exists()
    for pull in (first, price, *idle):
        assert pull.observed["health_state"] == "degraded", pull.observed["reasons"]

    monkeypatch.setattr(collector_bundle, "VOLUME_COMPONENTS_MAX_BYTES", limit)
    _deliver(adapter, root, cursor=price.next_cursor, run="room")
    assert collector_bundle.sealed_component_cache(cache)
    assert _deliver(adapter, root, cursor=price.next_cursor, run="settled").observed["health_state"] == "healthy"


# ---- a consumed bundle that turned invalid: controlled, rotated, reported, nothing else held back ----


def _alter_manifest_items(host: Path, run: str, change) -> None:
    (path,) = (host / "bundles").rglob(run)
    manifest = json.loads((path / "manifest.json").read_text(encoding="utf-8"))
    for item in manifest["items"]:
        change(item)
    (path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


def _consumed_twice_then_restarted(tmp_path, monkeypatch, *, price: bool):
    """Two components bundles consumed while no row of them was listed, then a restart."""
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch, "9999.TWSE")
    _publish_components(host, _items(), run_id=LATER)
    _host_status(host)
    cursor = _deliver(adapter, root, cursor=cursor, run="consume").next_cursor
    if price:
        _publish_price_again(host)
        cursor = _deliver(adapter, root, cursor=cursor, run="price-2").next_cursor
    _restart()
    return root, host, _adapter(host, root), cursor


def _first_only(change):
    done = []

    def apply(item):
        if not done:
            done.append(change(item))
    return apply


@pytest.mark.parametrize("cadence", [0, 1800])
@pytest.mark.parametrize("price_first", [False, True])
@pytest.mark.parametrize("fault", [
    lambda item: item.pop("content_sha256"),
    lambda item: item.pop("raw_path"),
    lambda item: item.update(bytes="many"),
    lambda item: item.update(bytes=None),
    lambda item: item.pop("bytes"),
    lambda item: item.update(bytes=0),
    lambda item: item.update(content_sha256=7),
], ids=["no-sha", "no-raw-path", "text-bytes", "null-bytes", "missing-bytes", "zero-bytes", "number-sha"])
def test_a_structurally_broken_consumed_bundle_is_reported_and_holds_nothing_back(
        tmp_path, monkeypatch, cadence, price_first, fault):
    root, host, adapter, cursor = _consumed_twice_then_restarted(tmp_path, monkeypatch, price=price_first)
    adapter = replace(adapter, cadence_seconds=cadence)
    _alter_manifest_items(host, "volume-components-20261222T100000Z", _first_only(fault))
    if not price_first:
        _publish_price_again(host)
        price = _deliver(adapter, root, cursor=cursor, run="price-2")
        assert price.records and "collector_volume_components_unreadable:1" in price.observed["reasons"]
        cursor = price.next_cursor
    monkeypatch.setenv(ENV, "2330.TWSE")

    pulls = []
    for i in range(3):
        pulls.append(_deliver(adapter, root, cursor=cursor, run=f"idle-{i}"))
        cursor = pulls[-1].next_cursor

    assert _stored(root) == _expected("2330")
    assert all("collector_volume_components_unreadable:1" in p.observed["reasons"] for p in pulls)
    assert all(p.observed["health_state"] == "degraded" for p in pulls)


def test_a_broken_newest_components_bundle_does_not_abort_an_idle_pull(tmp_path, monkeypatch):
    root, host, adapter, cursor = _consumed_twice_then_restarted(tmp_path, monkeypatch, price=False)
    _alter_manifest_items(host, LATER, lambda item: item.pop("content_sha256"))

    idle = _deliver(adapter, root, cursor=cursor, run="idle")

    assert not idle.records and not idle.no_new_data and idle.observed["health_state"] == "degraded"
    assert "collector_volume_components_unreadable:1" in idle.observed["reasons"]


def test_a_replayed_bundle_with_invalid_row_evidence_releases_its_claim(tmp_path, monkeypatch):
    root, host, adapter, cursor = _consumed_twice_then_restarted(tmp_path, monkeypatch, price=True)
    _alter_manifest_items(host, "volume-components-20261222T100000Z", lambda item: item.update(http_status=500))
    monkeypatch.setenv(ENV, "2330.TWSE")

    pulls = []
    for i in range(3):
        pulls.append(_deliver(adapter, root, cursor=cursor, run=f"idle-{i}"))
        cursor = pulls[-1].next_cursor

    assert _stored(root) == _expected("2330")  # from the other copy of the same rows
    assert "collector_volume_components_unreadable:1" in pulls[0].observed["reasons"]
    assert pulls[0].observed["health_state"] == "degraded"


def test_a_replayed_bundle_with_invalid_row_evidence_is_never_stored(tmp_path, monkeypatch):
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch, "9999.TWSE")
    cursor = _deliver(adapter, root, cursor=cursor, run="consume").next_cursor
    _publish_price_again(host)
    cursor = _deliver(adapter, root, cursor=cursor, run="price-2").next_cursor
    _restart()
    _alter_manifest_items(host, "volume-components-20261222T100000Z", lambda item: item.update(http_status=500))
    monkeypatch.setenv(ENV, "2330.TWSE")

    for i in range(3):
        pull = _deliver(adapter, root, cursor=cursor, run=f"idle-{i}")
        cursor = pull.next_cursor
        assert "collector_volume_components_unreadable:1" in pull.observed["reasons"]
        assert pull.observed["health_state"] == "degraded"
    assert not _stored(root) and not _cache_dirs(root)


def test_a_damaged_sealed_cache_stays_degraded_while_prices_flow(tmp_path, monkeypatch):
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch)
    cursor = _deliver(adapter, root, cursor=cursor, run="components-1").next_cursor
    (cache,) = _cache_dirs(root)
    raw = next(p for p in sorted(cache.iterdir()) if p.name not in {"manifest.json", "persisted_boundary.json"})
    original = raw.read_bytes()
    raw.write_text("{}")
    _publish_price_again(host)

    price = _deliver(adapter, root, cursor=cursor, run="price-2")
    idle = [_deliver(adapter, root, cursor=price.next_cursor, run=f"idle-{i}") for i in (1, 2)]

    assert price.records and price.next_cursor != cursor
    for pull in (price, *idle):
        assert pull.observed["health_state"] == "degraded", pull.observed["reasons"]
        assert "collector_volume_components_cache_unverified:1" in pull.observed["reasons"]
    raw.write_bytes(original)
    repaired = _deliver(adapter, root, cursor=price.next_cursor, run="repaired")
    assert repaired.observed["health_state"] == "healthy", repaired.observed["reasons"]


# ---- the receipt binds the copy, every cited file is there, a cited cache is not lost ---------------


def _sealed_then_price(tmp_path, monkeypatch):
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch)
    cursor = _deliver(adapter, root, cursor=cursor, run="components-1").next_cursor
    (cache,) = _cache_dirs(root)
    return root, host, adapter, cursor, cache


def _degraded_while_prices_flow(root, host, adapter, cursor):
    """An idle pull, a later price run and the idle pull after it, all degraded."""
    first = _deliver(adapter, root, cursor=cursor, run="idle-before")
    _publish_price_again(host)
    price = _deliver(adapter, root, cursor=cursor, run="price-2")
    last = _deliver(adapter, root, cursor=price.next_cursor, run="idle-after")
    assert price.records and price.next_cursor != cursor
    for pull in (first, price, last):
        assert pull.observed["health_state"] == "degraded", pull.observed["reasons"]
        assert "collector_volume_components_cache_unverified:1" in pull.observed["reasons"]
    return price.next_cursor


@pytest.mark.parametrize("field, value", [
    ("source_id", "other"), ("connector_id", "other"), ("manifest_sha256", "0" * 64), ("cursor", "time"),
])
def test_a_receipt_that_does_not_bind_its_copy_stays_unverified(tmp_path, monkeypatch, field, value):
    root, host, adapter, cursor, cache = _sealed_then_price(tmp_path, monkeypatch)
    path = cache / "persisted_boundary.json"
    receipt = json.loads(path.read_bytes())
    if field == "cursor":
        value = "2026-12-22T00:00:00Z#" + receipt["cursor"].partition("#")[2]
    path.write_text(json.dumps({**receipt, field: value}))

    assert not collector_bundle.sealed_component_cache(cache)
    _degraded_while_prices_flow(root, host, adapter, cursor)


@pytest.mark.parametrize("keep_manifest", [False, True])
def test_a_cache_is_sealed_only_with_every_file_the_stored_rows_name(tmp_path, monkeypatch, keep_manifest):
    root, host, adapter, cursor, cache = _stopped_before_ack(tmp_path, monkeypatch)
    for path in cache.iterdir():
        if path.name != "manifest.json" or not keep_manifest:
            path.unlink()
    adapter, _ = _clocked(adapter, host, monkeypatch, 3)
    cited = [root / json.loads(line)["metadata"]["raw_uri"] for line in _lines(root, "normalized")]
    assert len(cited) == 8

    for i in range(10):
        collector_bundle._METADATA_CACHE.clear()
        result = _deliver(adapter, root, cursor=cursor, run=f"seal-{i}")
        cursor = result.next_cursor
        complete = all(path.is_file() for path in cited)
        assert complete or not (cache / "persisted_boundary.json").exists()
        assert complete or result.observed["health_state"] == "degraded", result.observed["reasons"]

    assert collector_bundle.sealed_component_cache(cache)
    assert all(path.is_file() for path in cited) and result.observed["health_state"] == "healthy"


def test_a_cache_the_stored_rows_name_and_that_is_gone_stays_degraded(tmp_path, monkeypatch):
    root, host, adapter, cursor, cache = _sealed_then_price(tmp_path, monkeypatch)
    aside = tmp_path / "aside"
    cache.rename(aside)

    cursor = _degraded_while_prices_flow(root, host, adapter, cursor)
    _restart()
    again = _deliver(adapter, root, cursor=cursor, run="restarted")
    assert "collector_volume_components_cache_unverified:1" in again.observed["reasons"]

    aside.rename(cache)
    repaired = _deliver(adapter, root, cursor=cursor, run="repaired")
    assert repaired.observed["health_state"] == "healthy", repaired.observed["reasons"]


def test_references_beyond_the_read_budget_are_checked_by_later_pulls(tmp_path, monkeypatch):
    root, host, adapter, cursor, cache = _sealed_then_price(tmp_path, monkeypatch)
    collector_bundle._COMPONENT_CITATIONS.clear()
    monkeypatch.setattr(collector_bundle, "VOLUME_COMPONENTS_REFERENCE_SCAN_BYTES", 0)
    first = _deliver(adapter, root, cursor=cursor, run="unchecked")
    assert first.observed["health_state"] == "degraded"
    assert "collector_volume_components_references_unchecked:1" in first.observed["reasons"]

    monkeypatch.setattr(collector_bundle, "VOLUME_COMPONENTS_REFERENCE_SCAN_BYTES", 1)
    second = _deliver(adapter, root, cursor=cursor, run="checked")
    assert second.observed["health_state"] == "healthy", second.observed["reasons"]


# ---- the cap counts the cache manifest as it is written --------------------------------------------


@pytest.mark.parametrize("mode", ["rebuild_0", "rebuild_20", "rewrite_10"])
def test_completing_a_cache_reserves_the_manifest_as_it_is_written(tmp_path, monkeypatch, mode):
    symbols = ",".join(("2330", "0050", *OTHERS))
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch, symbols)
    with deferred_collector_acknowledgement():
        assert len(_ingest(adapter, root, cursor=cursor, run="components-1").records) == 20
    gc.collect()  # releases the store lock, as the stopped process would
    (cache,) = _cache_dirs(root)
    full_manifest_bytes = (cache / "manifest.json").read_bytes()
    written = len(full_manifest_bytes)
    full_manifest = json.loads(full_manifest_bytes.decode("utf-8"))
    if mode == "rewrite_10":
        kept_items = full_manifest["items"][:10]
        kept_names = {Path(i["raw_path"]).name for i in kept_items}
        partial_manifest = json.dumps({**full_manifest, "items": kept_items}, sort_keys=True).encode("utf-8")
        (cache / "manifest.json").write_bytes(partial_manifest)
        raws = sorted(p for p in cache.iterdir() if p.name != "manifest.json" and p.name not in kept_names)
        for path in raws:
            path.unlink()
        old_manifest_bytes = partial_manifest
    else:
        lost_raw = 0 if mode == "rebuild_0" else 20
        raws = sorted(p for p in cache.iterdir() if p.name != "manifest.json")[:lost_raw]
        for path in (cache / "manifest.json", *raws):
            path.unlink()
        old_manifest_bytes = None
    absent = sum(
        int(i["bytes"]) for i in full_manifest["items"]
        if not (cache / Path(i["raw_path"]).name).exists()
    )
    (path,) = (host / "bundles").rglob("volume-components-20261222T100000Z")
    producer = json.loads((path / "manifest.json").read_text(encoding="utf-8"))
    base = collector_bundle.volume_components_usage(root)["total_bytes"]
    adapter = _adapter(host, root)

    # Room for the raw files and the producer's manifest, but not for the longer one the cache holds.
    short = base + absent + len(json.dumps(producer, sort_keys=True).encode())
    assert short < base + absent + written
    for limit in (short, base + absent + written - 1):
        monkeypatch.setattr(collector_bundle, "VOLUME_COMPONENTS_MAX_BYTES", limit)
        refused = _deliver(adapter, root, cursor=cursor, run=f"full-{limit}")
        assert collector_bundle.volume_components_usage(root)["total_bytes"] <= limit
        if old_manifest_bytes is None:
            assert not (cache / "manifest.json").exists()
        else:
            assert (cache / "manifest.json").read_bytes() == old_manifest_bytes
        assert refused.observed["health_state"] == "degraded"

    limit = base + absent + written + 4096  # the receipt and the queue
    monkeypatch.setattr(collector_bundle, "VOLUME_COMPONENTS_MAX_BYTES", limit)
    peak = 0
    real_replace = os.replace

    def spying_replace(src, dst):
        nonlocal peak
        peak = max(peak, collector_bundle.volume_components_usage(root)["total_bytes"])
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spying_replace)
    _deliver(adapter, root, cursor=cursor, run="room")
    assert peak <= limit
    assert collector_bundle.sealed_component_cache(cache)
    assert (cache / "manifest.json").stat().st_size == written
    assert collector_bundle.volume_components_usage(root)["total_bytes"] <= limit


# ---- only the source that stores components checks them --------------------------------------------


@pytest.mark.parametrize("source", ["collector-tw-tpex-price-history", "collector-tw-twse-price-history"])
@pytest.mark.parametrize("fault", ["unreadable_run_file", "no_read_budget"])
def test_only_the_components_source_is_degraded_by_unchecked_references(tmp_path, monkeypatch, source, fault):
    world = _PriceWorld(tmp_path, monkeypatch, source, cadence_seconds=1800)
    files, entry = _make_price_bundle(
        source, run_id="close-2026-12-02-1500", entry_date="2026-12-02", trade_date="2026-12-02",
        finished_at="2026-12-02T07:05:00Z", count=8)
    world.publish(files, entry)
    day = world.raw_root / "normalized" / "tw_price_daily_volume_components" / "date=2026-12-02"
    day.mkdir(parents=True)
    (day / "ingest-1.jsonl").write_bytes(b"not json\n" if fault == "unreadable_run_file" else b"{}\n")
    if fault == "no_read_budget":
        collector_bundle._COMPONENT_CITATIONS.clear()
        monkeypatch.setattr(collector_bundle, "VOLUME_COMPONENTS_REFERENCE_SCAN_BYTES", 0)

    assert world.run_tick().run.raw_count == 8
    observed = world.fetch_state()["collector_outcome"]["observed"]

    if source == collector_bundle.VOLUME_COMPONENT_SOURCE_ID:
        assert observed["health_state"] == "degraded"
        assert "collector_volume_components_references_unchecked:1" in observed["reasons"]
    else:
        assert observed["health_state"] == "healthy", observed["reasons"]


# ---- consumer, retention and restore judge the same exact connector --------------------------------


@pytest.mark.parametrize("both_files", [False, True])
def test_a_receipt_naming_another_spelling_of_the_connector_is_unverified_everywhere(tmp_path, monkeypatch, both_files):
    root, host, adapter, cursor, cache = _sealed_then_price(tmp_path, monkeypatch)
    path = cache / "persisted_boundary.json"
    receipt = json.loads(path.read_bytes())
    other = receipt["connector_id"].upper()
    assert other != receipt["connector_id"] and collector_bundle._slug(other) == cache.parents[2].name
    if both_files:
        manifest_path = cache / "manifest.json"
        manifest = json.loads(manifest_path.read_bytes())
        manifest_bytes = json.dumps({**manifest, "cache_connector_id": other}, sort_keys=True).encode("utf-8")
        manifest_path.write_bytes(manifest_bytes)
        receipt["cache_manifest_sha256"] = hashlib.sha256(manifest_bytes).hexdigest()
    path.write_text(json.dumps({**receipt, "connector_id": other}))

    assert not collector_bundle.sealed_component_cache(cache)
    _degraded_while_prices_flow(root, host, adapter, cursor)
    renamed = cache.with_name(collector_bundle.VOLUME_COMPONENTS_PRUNING_PREFIX + cache.name)
    cache.rename(renamed)
    collector_bundle.restore_component_leftovers(root)  # not sealed, and nothing asks for it
    assert renamed.is_dir() and not cache.exists()


# ---- committed, protected or unverifiable runs are never renamed to .damaged ------------------------


@pytest.mark.parametrize("cadence", [0, 1800])
def test_committed_mismatched_run_is_preserved_and_keeps_verdict_refs(tmp_path, monkeypatch, cadence):
    root, host, adapter, _ = _setup_after_price(tmp_path, monkeypatch)
    adapter = replace(adapter, cadence_seconds=cadence)
    first = _deliver(adapter, root, run="accepted")
    store = _odd_lot_case(root, "2330")
    verdict = _judge(root, store, "2330")
    assert verdict.outcome == "pass"
    refs = [c["ref"] for c in verdict.source_refs["volume_basis"]["components"]]
    assert len(refs) == 4 and all(r["path"] == "date=2026-12-22/accepted.jsonl" for r in refs)
    (raw,) = root.glob("raw/*/tw_price_daily_volume_components/date=2026-12-22/accepted.jsonl")
    norm = root / "normalized" / "tw_price_daily_volume_components" / "date=2026-12-22" / "accepted.jsonl"
    norm_before = norm.read_bytes()
    original_raw = raw.read_bytes()
    raw.write_bytes(original_raw[:-10])
    raw_before = raw.read_bytes()

    _publish_components(host, _items(), run_id=LATER)
    _host_status(host)
    again = _deliver(adapter, root, cursor=first.next_cursor, run="replay")

    assert not list(root.rglob("*.damaged"))
    assert norm.read_bytes() == norm_before and raw.read_bytes() == raw_before
    assert len(_stored(root)) == 8 and not again.records
    assert again.observed["health_state"] == "degraded"
    assert "collector_volume_components_run_damaged:1" in again.observed["reasons"]
    lines = norm.read_text(encoding="utf-8").splitlines()
    for ref in refs:
        line = lines[ref["line"] - 1]
        assert hashlib.sha256(line.encode("utf-8")).hexdigest() == ref["line_sha256"]

    # Damage stays visible across idle pulls, later price pulls, and restarts; prices keep flowing.
    idle = _deliver(adapter, root, cursor=again.next_cursor, run="idle-after-damaged")
    assert idle.observed["health_state"] == "degraded"
    assert "collector_volume_components_run_damaged:1" in idle.observed["reasons"]

    _publish_price_again(host)
    price = _deliver(adapter, root, cursor=idle.next_cursor, run="price-while-damaged")
    assert price.records and price.next_cursor != idle.next_cursor
    assert price.observed["health_state"] == "degraded"
    assert "collector_volume_components_run_damaged:1" in price.observed["reasons"]

    _restart()
    restarted = replace(_adapter(host, root), cadence_seconds=cadence)
    after_restart = _deliver(restarted, root, cursor=price.next_cursor, run="idle-after-restart")
    assert after_restart.observed["health_state"] == "degraded"
    assert "collector_volume_components_run_damaged:1" in after_restart.observed["reasons"]

    # Restoring the raw copy clears the degradation on the next idle pull.
    raw.write_bytes(original_raw)
    healed = _deliver(restarted, root, cursor=price.next_cursor, run="idle-healed")
    assert healed.observed["health_state"] == "healthy", healed.observed["reasons"]


def test_other_source_is_not_degraded_by_damaged_component_run(tmp_path, monkeypatch):
    world = _PriceWorld(tmp_path, monkeypatch, "collector-tw-tpex-price-history", cadence_seconds=1800)
    files, entry = _make_price_bundle(
        "collector-tw-tpex-price-history", run_id="close-2026-12-02-1500",
        entry_date="2026-12-02", trade_date="2026-12-02", finished_at="2026-12-02T07:05:00Z", count=8)
    world.publish(files, entry)
    day = world.raw_root / "normalized" / "tw_price_daily_volume_components" / "date=2026-12-02"
    day.mkdir(parents=True)
    (day / "ingest-1.jsonl").write_bytes(b"not json")
    assert world.run_tick().run.raw_count == 8
    observed = world.fetch_state()["collector_outcome"]["observed"]
    assert observed["health_state"] == "healthy", observed["reasons"]


@pytest.mark.parametrize("guard", [
    "referenced_by_verdict", "pinned", "unset_pins", "bad_pins", "bad_intraday_root", "unset_intraday_root", "missing_cache",
])
def test_uncommitted_run_is_preserved_when_protected_or_unverifiable(tmp_path, monkeypatch, guard):
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch)
    with deferred_collector_acknowledgement():
        _ingest(adapter, root, cursor=cursor, run="unacked")
    gc.collect()
    (raw,) = root.glob("raw/*/tw_price_daily_volume_components/date=2026-12-22/unacked.jsonl")
    norm = root / "normalized" / "tw_price_daily_volume_components" / "date=2026-12-22" / "unacked.jsonl"
    norm_before = norm.read_bytes()
    raw.write_bytes(raw.read_bytes()[:-10])
    raw_before = raw.read_bytes()
    if guard in {"referenced_by_verdict", "bad_intraday_root", "unset_intraday_root", "missing_cache"}:
        no_pin = tmp_path / "no-pins.json"
        no_pin.write_text(json.dumps({"note": "nothing pinned"}), encoding="utf-8")
        monkeypatch.setenv("SOURCE_INGEST_PIN_EVIDENCE_PATHS", str(no_pin))
    if guard in {"referenced_by_verdict", "pinned", "unset_pins", "bad_pins", "missing_cache"}:
        (root / "normalized" / "tw_price_1m").mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("INTRADAY_STORE_ROOT", str(root))
    if guard == "referenced_by_verdict":
        store = _odd_lot_case(root, "2330")
        assert _judge(root, store, "2330").outcome == "pass"
    elif guard == "pinned":
        pin = tmp_path / "pin.json"
        pin.write_text(json.dumps({"ingest_run_id": "unacked"}), encoding="utf-8")
        monkeypatch.setenv("SOURCE_INGEST_PIN_EVIDENCE_PATHS", str(pin))
    elif guard == "unset_pins":
        monkeypatch.delenv("SOURCE_INGEST_PIN_EVIDENCE_PATHS", raising=False)
    elif guard == "bad_pins":
        bad = tmp_path / "bad.json"
        bad.write_text("{", encoding="utf-8")
        monkeypatch.setenv("SOURCE_INGEST_PIN_EVIDENCE_PATHS", str(bad))
    elif guard == "bad_intraday_root":
        monkeypatch.setenv("INTRADAY_STORE_ROOT", str(tmp_path / "missing-intraday"))
    elif guard == "unset_intraday_root":
        monkeypatch.delenv("INTRADAY_STORE_ROOT", raising=False)
    elif guard == "missing_cache":
        for cache in _cache_dirs(root):
            cache.rename(tmp_path / "moved-cache")

    again = _deliver(_adapter(host, root), root, cursor=cursor, run="retry")

    assert not list(root.rglob("*.damaged"))
    assert norm.read_bytes() == norm_before and raw.read_bytes() == raw_before
    assert again.observed["health_state"] == "degraded"
    assert "collector_volume_components_run_damaged:1" in again.observed["reasons"]


# ---- cross-bundle byte reservation within one pull --------------------------------------------------


def test_cross_bundle_pull_shares_byte_reservation_across_admit_and_settle(tmp_path, monkeypatch):
    reports = _collector_modules()[2]
    codes_b = [str(n) for n in range(1200, 1324)]
    items_b = []
    payload_b = {}
    for category in COMPONENT_CATEGORIES:
        template = next(r for r in reports.ROWS[category] if r[0] == "2330")
        payload_b[category] = reports.report_payload(category, rows=[[c, *template[1:]] for c in codes_b])
    items_b = reports.collect(payload_b)
    payload_a = {}
    for category in COMPONENT_CATEGORIES:
        template = next(r for r in reports.ROWS[category] if r[0] == "2330")
        payload_a[category] = reports.report_payload(category, rows=[["2330", *template[1:]]])
    items_a = reports.collect(payload_a)

    root, host = tmp_path / "root", tmp_path / "host"
    monkeypatch.setenv(ENV, ",".join(["2330", *codes_b]))
    _publish_components(host, items_b, run_id="volume-components-b")
    adapter = _adapter(host, root)
    with deferred_collector_acknowledgement():
        assert len(_ingest(adapter, root, run="components-b").records) == len(codes_b) * 4
    gc.collect()
    cache_b = root / "raw" / "collector-tw-twse-price-history" / "tw_price_daily" / "date=2026-12-22" / "bundle-volume-components-b"
    assert (cache_b / "manifest.json").is_file()
    (cache_b / "manifest.json").unlink()

    _publish_components(host, items_a, run_id="volume-components-a")
    _host_status(host)
    base = collector_bundle.volume_components_usage(root)["total_bytes"]
    cap = base + 205_000
    monkeypatch.setattr(collector_bundle, "VOLUME_COMPONENTS_MAX_BYTES", cap)
    peak = base
    real_replace = os.replace

    def spying_replace(src, dst):
        nonlocal peak
        peak = max(peak, collector_bundle.volume_components_usage(root)["total_bytes"])
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spying_replace)
    adapter = _adapter(host, root)
    first = _deliver(adapter, root, cursor=None, run="pull-both")

    assert peak <= cap
    assert collector_bundle.volume_components_usage(root)["total_bytes"] <= cap
    assert not (cache_b / "persisted_boundary.json").exists()
    assert first.observed["health_state"] == "degraded"

    # Retrying under the same cap still never overflows.
    retry = _deliver(adapter, root, cursor=first.next_cursor, run="retry-tight")
    assert peak <= cap
    assert collector_bundle.volume_components_usage(root)["total_bytes"] <= cap
    assert retry.observed["health_state"] == "degraded"

    # Once capacity allows, the deferred cache finishes and seals within the new cap.
    new_cap = collector_bundle.volume_components_usage(root)["total_bytes"] + 500_000
    monkeypatch.setattr(collector_bundle, "VOLUME_COMPONENTS_MAX_BYTES", new_cap)
    peak = collector_bundle.volume_components_usage(root)["total_bytes"]
    done = _deliver(adapter, root, cursor=retry.next_cursor, run="retry-room")
    assert peak <= new_cap
    assert collector_bundle.volume_components_usage(root)["total_bytes"] <= new_cap
    cache_a = root / "raw" / "collector-tw-twse-price-history" / "tw_price_daily" / "date=2026-12-22" / "bundle-volume-components-a"
    assert collector_bundle.sealed_component_cache(cache_a)
    assert collector_bundle.sealed_component_cache(cache_b)
    assert not any(r.startswith("collector_volume_components_") for r in done.observed["reasons"]), done.observed["reasons"]


# ---- body consistency and malformed persisted field types (PR #9380 @6115991311) --------------------


@pytest.mark.parametrize("tamper_both", [False, True], ids=["body_only", "body_and_normalized_row"])
def test_body_only_tamper_on_committed_run_is_detected_and_preserved(tmp_path, monkeypatch, tamper_both):
    root, host, adapter, _ = _setup_after_price(tmp_path, monkeypatch)
    first = _deliver(adapter, root, run="accepted")
    norm = root / "normalized" / "tw_price_daily_volume_components" / "date=2026-12-22" / "accepted.jsonl"
    (raw,) = root.glob("raw/*/tw_price_daily_volume_components/date=2026-12-22/accepted.jsonl")
    original_norm = norm.read_bytes()
    original_raw = raw.read_bytes()
    assert b"1112251" in original_norm

    if tamper_both:
        # Tamper both body and normalized_row in both run files; only the cached raw copy stays original.
        tampered_norm = original_norm.replace(b"1112251", b"2112251")
        tampered_raw = original_raw.replace(b"1112251", b"2112251")
        raw.write_bytes(tampered_raw)
    else:
        # Exact Codex2 reproduction: change only metadata.body's first 1112251 -> 2112251.
        tampered_norm = original_norm.replace(b"1112251", b"2112251", 1)
    norm.write_bytes(tampered_norm)

    assert "2026-12-22/accepted" in collector_bundle._damaged_component_runs(root)
    idle = _deliver(adapter, root, cursor=first.next_cursor, run="idle")
    assert idle.observed["health_state"] == "degraded"
    assert "collector_volume_components_run_damaged:1" in idle.observed["reasons"]
    assert not list(root.rglob("*.damaged"))
    assert norm.read_bytes() == tampered_norm

    _publish_price_again(host)
    price = _deliver(adapter, root, cursor=idle.next_cursor, run="price-after")
    assert price.records and price.next_cursor.endswith("close-2026-12-22-1440-later")
    assert price.observed["health_state"] == "degraded"
    assert "collector_volume_components_run_damaged:1" in price.observed["reasons"]

    _restart()
    after_restart = _deliver(_adapter(host, root), root, cursor=price.next_cursor, run="idle-restarted")
    assert after_restart.observed["health_state"] == "degraded"
    assert "collector_volume_components_run_damaged:1" in after_restart.observed["reasons"]

    norm.write_bytes(original_norm)
    raw.write_bytes(original_raw)
    healed = _deliver(_adapter(host, root), root, cursor=price.next_cursor, run="idle-healed")
    assert healed.observed["health_state"] == "healthy", healed.observed["reasons"]


def test_body_only_tamper_on_uncommitted_run_is_replayed_and_keeps_5pct_gap_fail(tmp_path, monkeypatch):
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch)
    (root / "normalized" / "tw_price_1m").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("INTRADAY_STORE_ROOT", str(root))
    no_pin = tmp_path / "no-pins.json"
    no_pin.write_text(json.dumps({"note": "nothing pinned"}), encoding="utf-8")
    monkeypatch.setenv("SOURCE_INGEST_PIN_EVIDENCE_PATHS", str(no_pin))
    with deferred_collector_acknowledgement():
        _ingest(adapter, root, cursor=cursor, run="unacked")
    gc.collect()
    norm = root / "normalized" / "tw_price_daily_volume_components" / "date=2026-12-22" / "unacked.jsonl"
    norm.write_bytes(norm.read_bytes().replace(b"1112251", b"2112251", 1))

    replayed = _deliver(_adapter(host, root), root, cursor=cursor, run="replayed")
    assert len(list(root.rglob("*.damaged"))) == 2
    assert len(replayed.records) == 8
    store = _odd_lot_case(root, "2330", minute=20824000)
    verdict = _judge(root, store, "2330")
    assert verdict.outcome == "fail"
    assert verdict.source_refs["volume_basis"]["comparable_volume"] == "21921000"


@pytest.mark.parametrize("cadence", [0, 1800])
@pytest.mark.parametrize("fault", ["metadata_str", "normalized_row_str", "item_sha_list"])
def test_malformed_field_types_in_normalized_run_degrade_without_blocking_prices(
        tmp_path, monkeypatch, cadence, fault):
    root, host, adapter, _ = _setup_after_price(tmp_path, monkeypatch)
    adapter = replace(adapter, cadence_seconds=cadence)
    first = _deliver(adapter, root, run="accepted")
    norm = root / "normalized" / "tw_price_daily_volume_components" / "date=2026-12-22" / "accepted.jsonl"
    lines = norm.read_text(encoding="utf-8").splitlines()
    rec = json.loads(lines[0])
    if fault == "metadata_str":
        rec["metadata"] = "bad"
    elif fault == "normalized_row_str":
        rec["metadata"]["normalized_row"] = "bad"
    else:
        rec["metadata"]["normalized_row"]["item_content_sha256"] = ["bad"]
    lines[0] = json.dumps(rec, sort_keys=True)
    corrupt_bytes = ("\n".join(lines) + "\n").encode("utf-8")
    norm.write_bytes(corrupt_bytes)

    _publish_components(host, _items(), run_id=LATER)
    _host_status(host)
    _publish_price_again(host)

    pull1 = _deliver(adapter, root, cursor=first.next_cursor, run="pull-1")
    pull2 = _deliver(adapter, root, cursor=pull1.next_cursor, run="pull-2")
    assert norm.read_bytes() == corrupt_bytes
    assert not list(root.rglob("*.damaged"))
    assert pull1.observed["health_state"] == "degraded"
    assert pull2.observed["health_state"] == "degraded"
    assert "collector_volume_components_run_damaged:1" in pull1.observed["reasons"]
    assert "collector_volume_components_run_damaged:1" in pull2.observed["reasons"]
    assert any(p.next_cursor and p.next_cursor.endswith("close-2026-12-22-1440-later") for p in (pull1, pull2))
    assert any(p.records for p in (pull1, pull2))

    _restart()
    restarted = replace(_adapter(host, root), cadence_seconds=cadence)
    idle = _deliver(restarted, root, cursor=pull2.next_cursor, run="idle-restarted")
    assert idle.observed["health_state"] == "degraded"
    assert "collector_volume_components_run_damaged:1" in idle.observed["reasons"]


# ---- cc796287e2 regressions: missing raw_uri, market-aware symbol list, bounded cold scan ----------


def test_missing_raw_uri_and_paired_body_norm_tamper_are_detected_and_not_deduped(tmp_path, monkeypatch):
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch)
    first = _deliver(adapter, root, cursor=cursor, run="accepted")
    raw = root / "raw" / "collector-tw-twse-price-history" / "tw_price_daily_volume_components" / "date=2026-12-22" / "accepted.jsonl"
    norm = root / "normalized" / "tw_price_daily_volume_components" / "date=2026-12-22" / "accepted.jsonl"
    orig_raw, orig_norm = raw.read_bytes(), norm.read_bytes()

    def rewrite_target_row(data: bytes, *, missing_uri: bool, tamper_volume: bool) -> bytes:
        out = []
        for line in data.decode("utf-8").splitlines():
            rec = json.loads(line)
            meta = rec["metadata"]
            row = meta["normalized_row"]
            if row.get("symbol") == "2330" and row.get("category") == "intraday_odd":
                if missing_uri:
                    meta["raw_uri"] = str(Path(meta["raw_uri"]).parent / "missing.json")
                if tamper_volume:
                    body = json.loads(meta["body"])
                    body["volume"] = 2112251
                    row["volume"] = 2112251
                    meta["body"] = json.dumps(body, sort_keys=True, separators=(",", ":"))
            out.append(json.dumps(rec, sort_keys=True))
        return ("\n".join(out) + "\n").encode("utf-8")

    # Case A: missing.json in both raw and normalized.
    raw_miss = rewrite_target_row(orig_raw, missing_uri=True, tamper_volume=False)
    norm_miss = rewrite_target_row(orig_norm, missing_uri=True, tamper_volume=False)
    raw.write_bytes(raw_miss)
    norm.write_bytes(norm_miss)
    assert len(adapter._stored_component_shas({"2026-12-22"})) == 7

    _restart()
    _publish_price_again(host)
    price = _deliver(_adapter(host, root), root, cursor=first.next_cursor, run="price-miss")
    assert price.records and price.next_cursor.endswith("close-2026-12-22-1440-later")
    assert price.observed["health_state"] == "degraded"
    assert "collector_volume_components_run_damaged:1" in price.observed["reasons"]
    assert "collector_volume_components_cache_unverified:1" in price.observed["reasons"]
    assert not list(root.rglob("*.damaged"))
    assert raw.read_bytes() == raw_miss and norm.read_bytes() == norm_miss

    # Case B: both body and normalized_row changed 1112251 -> 2112251 with original SHA.
    raw_bad = rewrite_target_row(orig_raw, missing_uri=False, tamper_volume=True)
    norm_bad = rewrite_target_row(orig_norm, missing_uri=False, tamper_volume=True)
    raw.write_bytes(raw_bad)
    norm.write_bytes(norm_bad)
    assert len(adapter._stored_component_shas({"2026-12-22"})) == 7
    _restart()
    tampered = _deliver(_adapter(host, root), root, cursor=price.next_cursor, run="idle-tamper")
    assert tampered.observed["health_state"] == "degraded"
    assert "collector_volume_components_run_damaged:1" in tampered.observed["reasons"]
    assert not list(root.rglob("*.damaged"))


def test_uncommitted_missing_raw_uri_is_replayed_and_keeps_5pct_gap_fail(tmp_path, monkeypatch):
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch)
    (root / "normalized" / "tw_price_1m").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("INTRADAY_STORE_ROOT", str(root))
    no_pin = tmp_path / "no-pins.json"
    no_pin.write_text(json.dumps({"note": "nothing pinned"}), encoding="utf-8")
    monkeypatch.setenv("SOURCE_INGEST_PIN_EVIDENCE_PATHS", str(no_pin))
    with deferred_collector_acknowledgement():
        _ingest(adapter, root, cursor=cursor, run="unacked")
    gc.collect()
    for layer in (f"raw/collector-tw-twse-price-history/tw_price_daily_volume_components",
                  "normalized/tw_price_daily_volume_components"):
        path = root / layer / "date=2026-12-22" / "unacked.jsonl"
        out = []
        for line in path.read_text(encoding="utf-8").splitlines():
            rec = json.loads(line)
            meta = rec["metadata"]
            row = meta["normalized_row"]
            if row.get("symbol") == "2330" and row.get("category") == "intraday_odd":
                meta["raw_uri"] = str(Path(meta["raw_uri"]).parent / "missing.json")
                body = json.loads(meta["body"])
                body["volume"] = 2112251
                row["volume"] = 2112251
                meta["body"] = json.dumps(body, sort_keys=True, separators=(",", ":"))
            out.append(json.dumps(rec, sort_keys=True))
        path.write_text("\n".join(out) + "\n", encoding="utf-8")

    replayed = _deliver(_adapter(host, root), root, cursor=cursor, run="replayed")
    assert len(list(root.rglob("*.damaged"))) == 2
    assert len(replayed.records) == 8
    store = _odd_lot_case(root, "2330", minute=20824000)
    verdict = _judge(root, store, "2330")
    assert verdict.outcome == "fail"
    assert verdict.source_refs["volume_basis"]["comparable_volume"] == "21921000"


@pytest.mark.parametrize("symbols, expected_count, expected_symbols", [
    ("2330.TPEX", 0, set()),
    ("2330.", 0, set()),
    ("2330.TWO,0050.TWSE", 4, {"0050"}),
])
def test_component_receive_and_replay_enforce_market_and_valid_symbols(
        tmp_path, monkeypatch, symbols, expected_count, expected_symbols):
    # Price helper keeps original behavior.
    assert collector_bundle._held_codes(["2330.TPEX", "0050.TWSE"]) == ("0050", "2330")

    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch, symbols)
    result = _deliver(adapter, root, cursor=cursor, run="recv")
    assert len(result.records) == expected_count
    stored = _stored(root)
    assert len(stored) == expected_count
    assert {row[0] for row in stored} == expected_symbols
    if expected_count == 0:
        assert result.observed["health_state"] == "degraded"
        if symbols == "2330.TPEX":
            assert result.no_new_data
            assert any("collector_volume_components_no_twse_symbols" in r for r in result.observed["reasons"])
        else:
            assert not result.no_new_data
            assert any("intraday_symbol_list_invalid" in r for r in result.observed["reasons"])

    # Replay path: consume under 9999.TWSE, then switch list and replay.
    root2, host2, adapter2, cursor2 = _setup_after_price(tmp_path / "replay", monkeypatch, "9999.TWSE")
    consumed = _deliver(adapter2, root2, cursor=cursor2, run="consume")
    assert not consumed.records and not _stored(root2)
    monkeypatch.setenv(ENV, symbols)
    replayed = _deliver(adapter2, root2, cursor=consumed.next_cursor, run="replay")
    assert len(replayed.records) == expected_count
    assert {row[0] for row in _stored(root2)} == expected_symbols

    # 200-symbol cap still applies across mixed venues.
    mixed = [f"{3000 + n}.TWSE" if n % 2 == 0 else f"{3000 + n}.TWO" for n in range(210)]
    monkeypatch.setenv(ENV, ",".join(mixed))
    capped = collector_bundle._intraday_symbol_codes()
    assert len(capped) == 100
    assert all(int(c) % 2 == 0 and 3000 <= int(c) < 3200 for c in capped)


def test_cold_start_reference_and_digest_scan_is_bounded_and_continues(tmp_path, monkeypatch):
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch)
    for page in range(4):
        with deferred_collector_acknowledgement():
            result = adapter.pull(cursor=cursor, max_records=2)
        assert len(result.records) == 2
        MarketDataStorageWriter(root).write_run(
            result=SimpleNamespace(records=result.records,
                                   run=SimpleNamespace(ingest_run_id=f"page-{page}")),
            connector=adapter.connector())
        result.delivery.acknowledge()
        cursor = result.next_cursor
    assert len(list((root / "normalized" / "tw_price_daily_volume_components").rglob("*.jsonl"))) == 4

    _publish_price_again(host)
    _restart()
    collector_bundle._COMPONENT_CITATIONS.clear()
    collector_bundle._COMPONENT_RUN_DIGESTS.clear()
    monkeypatch.setattr(collector_bundle, "VOLUME_COMPONENTS_REFERENCE_SCAN_BYTES", 1)

    orig_read_bytes = Path.read_bytes
    norm_reads: list[str] = []
    raw_reads: list[str] = []

    def spy_read_bytes(self):
        s = str(self)
        if "/normalized/tw_price_daily_volume_components/" in s:
            norm_reads.append(self.name)
        elif "/raw/" in s and "/tw_price_daily_volume_components/" in s:
            raw_reads.append(self.name)
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", spy_read_bytes)

    first = _deliver(_adapter(host, root), root, cursor=cursor, run="cold-1")
    assert first.records and first.next_cursor.endswith("close-2026-12-22-1440-later")
    assert first.observed["health_state"] == "degraded"
    assert "collector_volume_components_references_unchecked:3" in first.observed["reasons"]
    assert len(norm_reads) == 1, norm_reads
    assert len(raw_reads) == 1, raw_reads

    cursor = first.next_cursor
    for expected_unchecked in (2, 1, 0):
        norm_reads.clear()
        raw_reads.clear()
        nxt = _deliver(_adapter(host, root), root, cursor=cursor, run=f"cont-{expected_unchecked}")
        assert len(norm_reads) == 1, norm_reads
        assert len(raw_reads) == 1, raw_reads
        if expected_unchecked:
            assert nxt.observed["health_state"] == "degraded"
            assert f"collector_volume_components_references_unchecked:{expected_unchecked}" in nxt.observed["reasons"]
        else:
            assert nxt.observed["health_state"] == "healthy", nxt.observed["reasons"]

    # Steady-state warm pull reads zero component run files.
    norm_reads.clear()
    raw_reads.clear()
    warm = _deliver(_adapter(host, root), root, cursor=cursor, run="warm")
    assert warm.observed["health_state"] == "healthy", warm.observed["reasons"]
    assert norm_reads == [] and raw_reads == []


# ---- 412238c3 regressions: intraday root modes, non-TWSE list, scan dedup & non-starving -----------


@pytest.mark.parametrize("mode", ["same_root", "separate_root", "unset_root"])
@pytest.mark.parametrize("has_verdict", [True, False])
def test_uncommitted_torn_run_intraday_root_modes(tmp_path, monkeypatch, mode, has_verdict):
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch)
    no_pin = tmp_path / "no-pins.json"
    no_pin.write_text(json.dumps({"note": "nothing pinned"}), encoding="utf-8")
    monkeypatch.setenv("SOURCE_INGEST_PIN_EVIDENCE_PATHS", str(no_pin))
    with deferred_collector_acknowledgement():
        _ingest(adapter, root, cursor=cursor, run="unacked")
    gc.collect()
    (raw,) = root.glob("raw/*/tw_price_daily_volume_components/date=2026-12-22/unacked.jsonl")
    norm = root / "normalized" / "tw_price_daily_volume_components" / "date=2026-12-22" / "unacked.jsonl"
    norm_before = norm.read_bytes()
    raw.write_bytes(raw.read_bytes()[:-10])
    raw_before = raw.read_bytes()

    if mode == "same_root":
        verdict_root = root
        (verdict_root / "normalized" / "tw_price_1m").mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("INTRADAY_STORE_ROOT", str(verdict_root))
    else:
        verdict_root = tmp_path / "intraday_separate"
        (verdict_root / "normalized" / "tw_price_1m").mkdir(parents=True, exist_ok=True)
        if mode == "separate_root":
            monkeypatch.setenv("INTRADAY_STORE_ROOT", str(verdict_root))
        else:
            monkeypatch.delenv("INTRADAY_STORE_ROOT", raising=False)

    refs = []
    if has_verdict:
        if mode == "same_root":
            store = _odd_lot_case(verdict_root, "2330")
        else:
            case = ODD_LOT_CASES["2330"]
            _write_jsonl(root, DEC22, [
                _official_line("2330", DEC22, volume=case["total"]),
                _closing_report_line("2330", DEC22, volume_shares=case["close"]),
            ])
            store = _store(verdict_root, DEC22_NOW)
            store.put_symbol_day("2330", DEC22, _bars_total_shares("2330", DEC22, case["minute"]))
        verdict = _judge(root, store, "2330")
        assert verdict.outcome == "pass"
        refs = [c["ref"] for c in verdict.source_refs["volume_basis"]["components"]]
        assert len(refs) == 4 and all(r["path"] == "date=2026-12-22/unacked.jsonl" for r in refs)

    again = _deliver(_adapter(host, root), root, cursor=cursor, run="retry")
    should_preserve = has_verdict or mode == "unset_root"
    if should_preserve:
        assert not list(root.rglob("*.damaged"))
        assert raw.read_bytes() == raw_before and norm.read_bytes() == norm_before
        assert not again.records
        assert again.observed["health_state"] == "degraded"
        assert "collector_volume_components_run_damaged:1" in again.observed["reasons"]
        if refs:
            lines = norm.read_text(encoding="utf-8").splitlines()
            for ref in refs:
                assert hashlib.sha256(lines[ref["line"] - 1].encode("utf-8")).hexdigest() == ref["line_sha256"]
    else:
        assert len(list(root.rglob("*.damaged"))) == 2
        assert len(again.records) == 8


@pytest.mark.parametrize("cadence", [0, 1800])
def test_non_twse_only_symbol_list_advances_prices_and_replays_later(tmp_path, monkeypatch, cadence):
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch, "2330.TPEX")
    adapter = replace(adapter, cadence_seconds=cadence)
    _publish_price_again(host)

    results = []
    cur = cursor
    for i in range(3):
        res = _deliver(adapter, root, cursor=cur, run=f"pull-{i}")
        results.append(res)
        cur = res.next_cursor

    assert cur and cur.endswith("close-2026-12-22-1440-later"), [r.next_cursor for r in results]
    assert any(r.records for r in results)
    assert not _stored(root) and not _cache_dirs(root)
    assert all(r.observed["health_state"] == "degraded" for r in results)
    assert any("collector_volume_components_no_twse_symbols" in r for res in results for r in res.observed["reasons"])

    monkeypatch.setenv(ENV, "2330.TWSE,2330.TPEX")
    replayed = _deliver(adapter, root, cursor=cur, run="replay-twse")
    assert len(replayed.records) == 4 and _stored(root) == _expected("2330")
    assert collector_bundle.sealed_component_cache(_cache_dirs(root)[0])
    settled = _deliver(adapter, root, cursor=cur, run="settled")
    assert settled.observed["health_state"] == "healthy", settled.observed["reasons"]


def test_damaged_newest_and_oldest_pages_do_not_starve_under_budget_1(tmp_path, monkeypatch):
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch)
    for page in range(4):
        with deferred_collector_acknowledgement():
            result = adapter.pull(cursor=cursor, max_records=2)
        assert len(result.records) == 2
        MarketDataStorageWriter(root).write_run(
            result=SimpleNamespace(records=result.records,
                                   run=SimpleNamespace(ingest_run_id=f"page-{page}")),
            connector=adapter.connector())
        result.delivery.acknowledge()
        cursor = result.next_cursor

    norm_dir = root / "normalized" / "tw_price_daily_volume_components" / "date=2026-12-22"
    p0, p3 = norm_dir / "page-0.jsonl", norm_dir / "page-3.jsonl"
    orig_p0, orig_p3 = p0.read_bytes(), p3.read_bytes()
    p0.write_bytes(orig_p0[:-10])
    p3.write_bytes(orig_p3[:-10])

    _restart()
    collector_bundle._COMPONENT_CITATIONS.clear()
    collector_bundle._COMPONENT_DAMAGED_RUNS.clear()
    monkeypatch.setattr(collector_bundle, "VOLUME_COMPONENTS_REFERENCE_SCAN_BYTES", 1)

    pulls = [_deliver(_adapter(host, root), root, cursor=cursor, run=f"scan-{i}") for i in range(4)]
    assert "collector_volume_components_run_damaged:1" in pulls[0].observed["reasons"]
    assert "collector_volume_components_run_damaged:2" in pulls[3].observed["reasons"]

    _publish_price_again(host)
    price = _deliver(_adapter(host, root), root, cursor=cursor, run="price-with-2-damaged")
    assert price.records and price.next_cursor.endswith("close-2026-12-22-1440-later")
    assert "collector_volume_components_run_damaged:2" in price.observed["reasons"]

    p0.write_bytes(orig_p0)
    p3.write_bytes(orig_p3)
    healed = [_deliver(_adapter(host, root), root, cursor=price.next_cursor, run=f"heal-{i}") for i in range(2)]
    assert healed[-1].observed["health_state"] == "healthy", healed[-1].observed["reasons"]


def test_200_symbol_800_row_scan_dedup_and_set_aside_manifest_reads(tmp_path, monkeypatch):
    reports = _collector_modules()[2]
    codes = [str(n) for n in range(1200, 1400)]
    payload = {}
    for category in COMPONENT_CATEGORIES:
        template = next(r for r in reports.ROWS[category] if r[0] == "2330")
        payload[category] = reports.report_payload(category, rows=[[c, *template[1:]] for c in codes])
    items = reports.collect(payload)
    root, host = tmp_path / "root", tmp_path / "host"
    monkeypatch.setenv(ENV, ",".join(codes))
    _publish_price(host)
    adapter = _adapter(host, root)
    cursor = _deliver(adapter, root, run="price-0").next_cursor
    _publish_components(host, items, run_id="volume-components-20261222T100000Z")
    _host_status(host)

    for page, cap in enumerate((500, 300)):
        with deferred_collector_acknowledgement():
            result = adapter.pull(cursor=cursor, max_records=cap)
        assert len(result.records) == cap
        MarketDataStorageWriter(root).write_run(
            result=SimpleNamespace(records=result.records, run=SimpleNamespace(ingest_run_id=f"bulk-{page}")),
            connector=adapter.connector())
        result.delivery.acknowledge()
        cursor = result.next_cursor

    (cache,) = _cache_dirs(root)
    assert collector_bundle.sealed_component_cache(cache)

    orig_scandir = os.scandir
    orig_read_bytes = Path.read_bytes
    scandir_count = 0
    manifest_reads = 0

    def spy_scandir(path="."):
        nonlocal scandir_count
        if "bundle-volume-components-" in str(path):
            scandir_count += 1
        return orig_scandir(path)

    def spy_read_bytes(self):
        nonlocal manifest_reads
        if self.name == "manifest.json" and "bundle-volume-components-" in str(self):
            manifest_reads += 1
        return orig_read_bytes(self)

    monkeypatch.setattr(os, "scandir", spy_scandir)
    monkeypatch.setattr(Path, "read_bytes", spy_read_bytes)

    # First idle pull populates run-digest/citation/manifest caches; steady-state warm pull reads 0 manifests.
    primed = _deliver(adapter, root, cursor=cursor, run="prime-idle")
    assert primed.observed["health_state"] == "healthy", primed.observed["reasons"]
    # Warm idle pull: 1 _unsealed_caches + 2 pathlib glob + 1 _has_verified_boundary _still_sealed (4, not 803!) and 0 manifest reads.
    scandir_count = manifest_reads = 0
    warm = _deliver(adapter, root, cursor=cursor, run="warm-idle")
    assert warm.observed["health_state"] == "healthy", warm.observed["reasons"]
    assert scandir_count <= 4, scandir_count
    assert manifest_reads == 0, manifest_reads

    # Cold-start bounded _unsealed_caches: publish a later price bundle so _has_verified_boundary
    # checks the price bundle (not the component bundle), then budget=0 reads 0 manifests.
    _publish_price_again(host)
    price_cur = _deliver(adapter, root, cursor=cursor, run="price-after-bulk").next_cursor
    collector_bundle._COMPONENT_SEALED.clear()
    collector_bundle._COMPONENT_CITATIONS.clear()
    collector_bundle._COMPONENT_RUN_DIGESTS.clear()
    collector_bundle._COMPONENT_MANIFEST_ITEMS.clear()
    collector_bundle._COMPONENT_UNVERIFIED_CACHES.clear()
    manifest_reads = 0
    with monkeypatch.context() as patch:
        patch.setattr(collector_bundle, "VOLUME_COMPONENTS_REFERENCE_SCAN_BYTES", 0)
        cold_zero = _deliver(adapter, root, cursor=price_cur, run="cold-zero")
    assert cold_zero.observed["health_state"] == "degraded"
    assert any("collector_volume_components_references_unchecked:" in r for r in cold_zero.observed["reasons"])
    assert manifest_reads == 0, manifest_reads
    converged = _deliver(adapter, root, cursor=price_cur, run="cold-converged")
    assert converged.observed["health_state"] == "healthy", converged.observed["reasons"]

    # Cold set_aside_torn_component_runs: reads manifest.json at most once (not 1600!).
    _restart()
    collector_bundle._COMPONENT_CITATIONS.clear()
    collector_bundle._COMPONENT_MANIFEST_ITEMS.clear()
    collector_bundle._COMPONENT_SEALED.clear()
    manifest_reads = 0
    assert collector_bundle.set_aside_torn_component_runs(root, ["2026-12-22"]) == []
    assert manifest_reads <= 1, manifest_reads

    # Multi-day (2 days, 200 symbols, 1,600 rows, 4 run files, 2 sealed caches) + warm price pull.
    bundle_mod, config_mod, _ = _collector_modules()
    policy = config_mod.load_collector_config(config_mod.DEFAULT_POLICY_PATH, env={}).get_source(reports.SOURCE)
    spider_d2, transport_d2, _ = reports.make_spider({})
    for category in COMPONENT_CATEGORIES:
        template = next(r for r in reports.ROWS[category] if r[0] == "2330")
        payload_d2 = reports.report_payload(
            category, rows=[[c, *template[1:]] for c in codes], day="2026-12-21")
        transport_d2.register(
            reports.component_url(category, "2026-12-21"),
            json.dumps(payload_d2, ensure_ascii=False))
    items_d2 = spider_d2.collect_volume_components(dates=("2026-12-21",), fetched_at="2026-12-22T10:40:00Z")
    bundle_mod.BundleWriter(host, policies={reports.SOURCE: policy}).write_bundle(
        policy=policy, run_id="volume-components-20261221T100000Z", items=items_d2,
        started_at="2026-12-22T10:40:00Z", finished_at="2026-12-22T10:41:00Z")
    # BundleWriter.write_bundle updates status.json; restore it to the latest price run like the runner does.
    _host_status(host, last_run_id=PRICE_RUN + "-later", last_run_at="2026-12-22T10:30:00Z")

    cursor = price_cur
    for page, cap in enumerate((500, 300)):
        with deferred_collector_acknowledgement():
            result = adapter.pull(cursor=cursor, max_records=cap)
        assert len(result.records) == cap
        MarketDataStorageWriter(root).write_run(
            result=SimpleNamespace(records=result.records, run=SimpleNamespace(ingest_run_id=f"bulk-d2-{page}")),
            connector=adapter.connector())
        result.delivery.acknowledge()
        cursor = result.next_cursor

    caches = _cache_dirs(root)
    assert len(caches) == 2 and all(collector_bundle.sealed_component_cache(c) for c in caches)
    primed_d2 = _deliver(adapter, root, cursor=cursor, run="prime-d2")
    assert primed_d2.observed["health_state"] == "healthy", primed_d2.observed["reasons"]

    scandir_count = manifest_reads = 0
    warm_d2 = _deliver(adapter, root, cursor=cursor, run="warm-d2")
    assert warm_d2.observed["health_state"] == "healthy", warm_d2.observed["reasons"]
    assert scandir_count <= 8, scandir_count
    assert manifest_reads == 0, manifest_reads

    # Warm price pull across 2 sealed component days.
    p_spider, p_transport, _ = reports.make_spider({})
    p_fields = ["證券代號", "證券名稱", "成交股數", "開盤價", "最高價", "最低價", "收盤價"]
    p_table = {"fields": p_fields, "data": [["2330", "台積電", "23,081,444", "2,145", "2,180", "2,135", "2,150"]]}
    p_transport.register(p_spider.build_date_url("2026-12-22"),
                         json.dumps({"stat": "OK", "date": "20261222", "tables": [p_table]}))
    bundle_mod.BundleWriter(host, policies={reports.SOURCE: policy}).write_bundle(
        policy=policy, run_id=PRICE_RUN + "-d2-later",
        items=p_spider.collect(dates=("2026-12-22",), fetched_at="2026-12-22T10:50:00Z"),
        started_at="2026-12-22T10:50:00Z", finished_at="2026-12-22T10:50:00Z", skip_unchanged=False)
    _host_status(host, last_run_id=PRICE_RUN + "-d2-later", last_run_at="2026-12-22T10:50:00Z")

    scandir_count = manifest_reads = 0
    warm_price = _deliver(adapter, root, cursor=cursor, run="warm-price-d2")
    assert warm_price.records and warm_price.next_cursor.endswith(PRICE_RUN + "-d2-later")
    assert warm_price.observed["health_state"] == "healthy", warm_price.observed["reasons"]
    assert scandir_count <= 8, scandir_count
    assert manifest_reads == 0, manifest_reads

    # Cold pull across 2 days with budget=0 reads 0 manifests and degrades, then converges.
    collector_bundle._COMPONENT_SEALED.clear()
    collector_bundle._COMPONENT_CITATIONS.clear()
    collector_bundle._COMPONENT_RUN_DIGESTS.clear()
    collector_bundle._COMPONENT_MANIFEST_ITEMS.clear()
    collector_bundle._COMPONENT_UNVERIFIED_CACHES.clear()
    manifest_reads = 0
    with monkeypatch.context() as patch:
        patch.setattr(collector_bundle, "VOLUME_COMPONENTS_REFERENCE_SCAN_BYTES", 0)
        cold_d2_zero = _deliver(adapter, root, cursor=warm_price.next_cursor, run="cold-d2-zero")
    assert cold_d2_zero.observed["health_state"] == "degraded"
    assert any("collector_volume_components_references_unchecked:" in r for r in cold_d2_zero.observed["reasons"])
    assert manifest_reads == 0, manifest_reads
    converged_d2 = _deliver(adapter, root, cursor=warm_price.next_cursor, run="cold-d2-converged")
    assert converged_d2.observed["health_state"] == "healthy", converged_d2.observed["reasons"]

    # Cold set_aside_torn_component_runs across 2 days reads each cache manifest at most once.
    _restart()
    collector_bundle._COMPONENT_CITATIONS.clear()
    collector_bundle._COMPONENT_MANIFEST_ITEMS.clear()
    collector_bundle._COMPONENT_SEALED.clear()
    manifest_reads = 0
    assert collector_bundle.set_aside_torn_component_runs(root, ["2026-12-21", "2026-12-22"]) == []
    assert manifest_reads <= 2, manifest_reads


# ---- da2a473c regressions: legacy run_id, invalid/empty symbol list, fair scan & budget ------------


@pytest.mark.parametrize("cadence", [0, 1800])
def test_legacy_45_char_component_run_id_is_isolated_and_prices_advance(tmp_path, monkeypatch, cadence):
    monkeypatch.setenv(ENV, "2330.TWSE,0050.TWSE")
    root, host = tmp_path / "root", tmp_path / "host"
    adapter = replace(_adapter(host, root), cadence_seconds=cadence)
    _publish_price(host)
    cursor = _deliver(adapter, root, run="price-0").next_cursor

    legacy_run_id = "volume-components-" + "m" * 27
    assert len(legacy_run_id) == 45
    _publish_components(host, _items(), run_id=legacy_run_id)
    _host_status(host)
    _publish_price_again(host)

    # Direct verify_bundle still rejects the oversized run_id.
    index = json.loads((host / "bundles" / "index.json").read_text(encoding="utf-8"))
    legacy_entry = next(e for e in index["bundles"] if e["run_id"] == legacy_run_id)
    with pytest.raises(SourceEvidenceError, match="run_id is invalid"):
        collector_bundle.verify_bundle(
            LocalDirectoryBundleTransport(host),
            expected_source_id=adapter.source_id,
            entry=legacy_entry,
        )

    cur = cursor
    results = []
    for i in range(3):
        res = _deliver(adapter, root, cursor=cur, run=f"pull-{i}")
        results.append(res)
        cur = res.next_cursor

    assert cur and cur.endswith("close-2026-12-22-1440-later"), [r.next_cursor for r in results]
    assert any(r.records for r in results)
    assert not _stored(root) and not _cache_dirs(root)
    for res in results:
        assert res.observed["health_state"] == "degraded", res.observed
        assert "collector_volume_components_unreadable:1" in res.observed["reasons"], res.observed
        assert not res.no_new_data


@pytest.mark.parametrize("cadence", [0, 1800])
@pytest.mark.parametrize("bad_symbols", ["2330.", ""])
def test_invalid_or_empty_symbol_list_with_later_price_advances_and_replays(
        tmp_path, monkeypatch, cadence, bad_symbols):
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch, bad_symbols)
    adapter = replace(adapter, cadence_seconds=cadence)
    _publish_price_again(host)

    expected_tag = "intraday_symbol_list_invalid" if bad_symbols == "2330." else "intraday_symbol_list_unavailable"
    cur = cursor
    results = []
    for i in range(2):
        res = _deliver(adapter, root, cursor=cur, run=f"pull-{i}")
        results.append(res)
        cur = res.next_cursor

    assert cur and cur.endswith("close-2026-12-22-1440-later"), [r.next_cursor for r in results]
    assert any(r.records for r in results)
    assert not _stored(root) and not _cache_dirs(root)
    for res in results:
        assert res.observed["health_state"] == "degraded", res.observed
        assert any(expected_tag in r for r in res.observed["reasons"]), res.observed
        assert not any("capacity_full" in r for r in res.observed["reasons"]), res.observed
        assert not res.no_new_data

    # Restoring a valid symbol list replays all 8 component rows and seals the cache.
    monkeypatch.setenv(ENV, "2330.TWSE,0050.TWSE")
    replayed = _deliver(adapter, root, cursor=cur, run="replay-ok")
    assert len(replayed.records) == 8 and _stored(root) == _expected("0050", "2330")
    assert collector_bundle.sealed_component_cache(_cache_dirs(root)[0])
    settled = _deliver(adapter, root, cursor=cur, run="settled")
    assert settled.observed["health_state"] == "healthy", settled.observed["reasons"]


def test_corrupt_receipt_and_unsealed_dir_do_not_starve_cold_run_under_budget_1(tmp_path, monkeypatch):
    default_budget = collector_bundle.VOLUME_COMPONENTS_REFERENCE_SCAN_BYTES

    def clear_all_scan_caches() -> None:
        _restart()
        collector_bundle._COMPONENT_SEALED.clear()
        collector_bundle._COMPONENT_CITATIONS.clear()
        collector_bundle._COMPONENT_RUN_DIGESTS.clear()
        collector_bundle._COMPONENT_MANIFEST_ITEMS.clear()
        collector_bundle._COMPONENT_UNVERIFIED_CACHES.clear()
        collector_bundle._COMPONENT_DAMAGED_RUNS.clear()
        collector_bundle._COMPONENT_UNSEALED_SCANS.clear()

    # Case A: broken JSON receipt + truncated normalized run file under budget=1.
    root, host, adapter, cursor = _setup_after_price(tmp_path / "corrupt", monkeypatch)
    cursor = _deliver(adapter, root, cursor=cursor, run="comp-1").next_cursor
    _publish_price_again(host)
    price_cur = _deliver(adapter, root, cursor=cursor, run="price-later").next_cursor
    (cache,) = _cache_dirs(root)
    receipt = cache / "persisted_boundary.json"
    norm = root / "normalized" / "tw_price_daily_volume_components" / "date=2026-12-22" / "comp-1.jsonl"
    orig_receipt, orig_norm = receipt.read_bytes(), norm.read_bytes()
    receipt.write_bytes(b"{bad")
    norm.write_bytes(orig_norm[:-10])

    clear_all_scan_caches()
    monkeypatch.setattr(collector_bundle, "VOLUME_COMPONENTS_REFERENCE_SCAN_BYTES", 1)
    pulls = [_deliver(_adapter(host, root), root, cursor=price_cur, run=f"scan-{i}") for i in range(3)]
    assert "collector_volume_components_cache_unverified:1" in pulls[0].observed["reasons"]
    assert "collector_volume_components_run_damaged:1" in pulls[1].observed["reasons"], pulls[1].observed["reasons"]
    assert "collector_volume_components_cache_unverified:1" in pulls[1].observed["reasons"], pulls[1].observed["reasons"]

    # Repairing both heals on subsequent pulls.
    receipt.write_bytes(orig_receipt)
    norm.write_bytes(orig_norm)
    healed = [_deliver(_adapter(host, root), root, cursor=price_cur, run=f"heal-{i}") for i in range(3)]
    assert healed[-1].observed["health_state"] == "healthy", healed[-1].observed["reasons"]

    # Case B: persistent unsealed dir (no receipt) + truncated normalized run file under budget=1.
    def drop_component_index_entries(host_dir: Path) -> None:
        idx_path = host_dir / "bundles" / "index.json"
        doc = json.loads(idx_path.read_text(encoding="utf-8"))
        doc["bundles"] = [
            b for b in doc["bundles"]
            if not str(b.get("run_id") or "").startswith(collector_bundle.VOLUME_COMPONENT_RUN_PREFIX)
        ]
        idx_path.write_text(json.dumps(doc), encoding="utf-8")

    root2, host2, adapter2, cursor2 = _setup_after_price(tmp_path / "unsealed", monkeypatch)
    cursor2 = _deliver(adapter2, root2, cursor=cursor2, run="comp-2").next_cursor
    _publish_price_again(host2)
    price_cur2 = _deliver(adapter2, root2, cursor=cursor2, run="price-later-2").next_cursor
    (cache2,) = _cache_dirs(root2)
    (cache2 / "persisted_boundary.json").unlink()
    drop_component_index_entries(host2)
    norm2 = root2 / "normalized" / "tw_price_daily_volume_components" / "date=2026-12-22" / "comp-2.jsonl"
    norm2.write_bytes(norm2.read_bytes()[:-10])

    clear_all_scan_caches()
    pulls2 = [_deliver(_adapter(host2, root2), root2, cursor=price_cur2, run=f"uscan-{i}") for i in range(3)]
    assert "collector_volume_components_run_damaged:1" not in pulls2[0].observed["reasons"], pulls2[0].observed["reasons"]
    assert "collector_volume_components_references_unchecked:1" in pulls2[0].observed["reasons"], pulls2[0].observed["reasons"]
    assert "collector_volume_components_run_damaged:1" in pulls2[1].observed["reasons"], pulls2[1].observed["reasons"]
    assert "collector_volume_components_rows_unstored:1" in pulls2[1].observed["reasons"], pulls2[1].observed["reasons"]

    # Case C: _stored_component_metadata charges read bytes to scan budget.
    root3, host3, adapter3, cursor3 = _setup_after_price(tmp_path / "budget", monkeypatch)
    for page in range(2):
        with deferred_collector_acknowledgement():
            result = adapter3.pull(cursor=cursor3, max_records=4)
        assert len(result.records) == 4
        MarketDataStorageWriter(root3).write_run(
            result=SimpleNamespace(records=result.records, run=SimpleNamespace(ingest_run_id=f"bpage-{page}")),
            connector=adapter3.connector())
        result.delivery.acknowledge()
        cursor3 = result.next_cursor
    _publish_price_again(host3)
    price_cur3 = _deliver(adapter3, root3, cursor=cursor3, run="price-later-3").next_cursor
    (cache3,) = _cache_dirs(root3)
    (cache3 / "persisted_boundary.json").unlink()
    drop_component_index_entries(host3)
    manifest_len = (cache3 / "manifest.json").stat().st_size
    norm_total = sum(
        p.stat().st_size for p in (root3 / "normalized" / "tw_price_daily_volume_components").rglob("*.jsonl")
    )
    assert norm_total > 100
    clear_all_scan_caches()
    rc = [0]
    _adapter(host3, root3)._scan_component_caches_and_runs(
        set(), set(), read_counter=rc, budget=manifest_len + 100
    )
    assert rc[0] >= manifest_len + norm_total, (rc[0], manifest_len, norm_total)

    clear_all_scan_caches()
    with monkeypatch.context() as patch:
        patch.setattr(collector_bundle, "VOLUME_COMPONENTS_REFERENCE_SCAN_BYTES", manifest_len + 100)
        first_b = _deliver(_adapter(host3, root3), root3, cursor=price_cur3, run="b-1")
        assert len(collector_bundle._COMPONENT_RUN_DIGESTS) == 0
        assert "collector_volume_components_references_unchecked:2" in first_b.observed["reasons"], (
            first_b.observed["reasons"]
        )
        second_b = _deliver(_adapter(host3, root3), root3, cursor=price_cur3, run="b-2")
        assert len(collector_bundle._COMPONENT_RUN_DIGESTS) == 2
        assert "collector_volume_components_references_unchecked:1" in second_b.observed["reasons"], (
            second_b.observed["reasons"]
        )
        third_b = _deliver(_adapter(host3, root3), root3, cursor=price_cur3, run="b-3")
        assert len(collector_bundle._COMPONENT_RUN_DIGESTS) == 4
        assert "collector_volume_components_cache_unverified:1" in third_b.observed["reasons"], (
            third_b.observed["reasons"]
        )
    monkeypatch.setattr(collector_bundle, "VOLUME_COMPONENTS_REFERENCE_SCAN_BYTES", default_budget)
    fourth_b = _deliver(_adapter(host3, root3), root3, cursor=price_cur3, run="b-4")
    assert not any("references_unchecked" in r for r in fourth_b.observed["reasons"]), fourth_b.observed["reasons"]
    assert "collector_volume_components_cache_unverified:1" in fourth_b.observed["reasons"], fourth_b.observed["reasons"]


# ---- 84515564d4 regressions: broken symlink protection, raw run_id isolation, corrupt manifest -----


@pytest.mark.parametrize(
    "mode, target_root",
    [("same_root", "same"), ("separate_root", "intraday"), ("separate_root", "market")],
)
@pytest.mark.parametrize("subdir", ["tw_price_1m_reconciled", "tw_price_1m_quarantine"])
@pytest.mark.parametrize("level", ["subdir", "day"])
@pytest.mark.parametrize("has_verdict", [True, False])
def test_uncommitted_torn_run_broken_symlink_verdict_paths_preserve_and_recover(
    tmp_path, monkeypatch, mode, target_root, subdir, level, has_verdict
):
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch)
    no_pin = tmp_path / "no-pins.json"
    no_pin.write_text(json.dumps({"note": "nothing pinned"}), encoding="utf-8")
    monkeypatch.setenv("SOURCE_INGEST_PIN_EVIDENCE_PATHS", str(no_pin))
    with deferred_collector_acknowledgement():
        _ingest(adapter, root, cursor=cursor, run="unacked")
    gc.collect()
    (raw,) = root.glob("raw/*/tw_price_daily_volume_components/date=2026-12-22/unacked.jsonl")
    norm = root / "normalized" / "tw_price_daily_volume_components" / "date=2026-12-22" / "unacked.jsonl"
    norm_before = norm.read_bytes()
    raw.write_bytes(raw.read_bytes()[:-10])
    raw_before = raw.read_bytes()

    if mode == "same_root":
        verdict_root = root
        broken_root = root
    else:
        verdict_root = tmp_path / "intraday_separate"
        broken_root = verdict_root if target_root == "intraday" else root
    (verdict_root / "normalized" / "tw_price_1m").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("INTRADAY_STORE_ROOT", str(verdict_root))

    refs = []
    if has_verdict:
        if mode == "same_root":
            store = _odd_lot_case(verdict_root, "2330")
        else:
            case = ODD_LOT_CASES["2330"]
            _write_jsonl(root, DEC22, [
                _official_line("2330", DEC22, volume=case["total"]),
                _closing_report_line("2330", DEC22, volume_shares=case["close"]),
            ])
            store = _store(verdict_root, DEC22_NOW)
            store.put_symbol_day("2330", DEC22, _bars_total_shares("2330", DEC22, case["minute"]))
        verdict = _judge(root, store, "2330")
        assert verdict.outcome == "pass"
        refs = [c["ref"] for c in verdict.source_refs["volume_basis"]["components"]]
        assert len(refs) == 4 and all(r["path"] == "date=2026-12-22/unacked.jsonl" for r in refs)

    target_subdir = broken_root / "normalized" / subdir
    target_path = target_subdir if level == "subdir" else target_subdir / DEC22
    backup_path = None
    if level == "day":
        target_subdir.mkdir(parents=True, exist_ok=True)
    if target_path.exists():
        backup_path = tmp_path / f"backup-{subdir}-{level}"
        target_path.rename(backup_path)
    target_path.symlink_to(tmp_path / "does-not-exist-target")

    # While symlink is broken, both roots/subdirs/day levels fail closed and preserve files.
    blocked = _deliver(_adapter(host, root), root, cursor=cursor, run="retry-broken")
    assert not list(root.rglob("*.damaged"))
    assert raw.read_bytes() == raw_before and norm.read_bytes() == norm_before
    assert not blocked.records
    assert blocked.observed["health_state"] == "degraded"
    assert "collector_volume_components_run_damaged:1" in blocked.observed["reasons"]
    if refs and not (target_root in {"same", "intraday"} and subdir == "tw_price_1m_reconciled"):
        lines = norm.read_text(encoding="utf-8").splitlines()
        for ref in refs:
            assert hashlib.sha256(lines[ref["line"] - 1].encode("utf-8")).hexdigest() == ref["line_sha256"]

    # Restore directory, restart, and clear scan caches.
    target_path.unlink()
    if backup_path is not None:
        backup_path.rename(target_path)
    _restart()
    collector_bundle._COMPONENT_SEALED.clear()
    collector_bundle._COMPONENT_CITATIONS.clear()
    collector_bundle._COMPONENT_RUN_DIGESTS.clear()
    collector_bundle._COMPONENT_MANIFEST_ITEMS.clear()
    collector_bundle._COMPONENT_UNVERIFIED_CACHES.clear()

    after = _deliver(_adapter(host, root), root, cursor=cursor, run="retry-restored")
    if has_verdict:
        assert not list(root.rglob("*.damaged"))
        assert raw.read_bytes() == raw_before and norm.read_bytes() == norm_before
        assert not after.records
        assert after.observed["health_state"] == "degraded"
        assert "collector_volume_components_run_damaged:1" in after.observed["reasons"]
        lines = norm.read_text(encoding="utf-8").splitlines()
        for ref in refs:
            assert hashlib.sha256(lines[ref["line"] - 1].encode("utf-8")).hexdigest() == ref["line_sha256"]
    else:
        assert len(list(root.rglob("*.damaged"))) == 2
        assert len(after.records) == 8
        assert collector_bundle.sealed_component_cache(_cache_dirs(root)[0])
        settled = _deliver(_adapter(host, root), root, cursor=cursor, run="settled-after-restore")
        assert settled.observed["health_state"] == "healthy", settled.observed["reasons"]


@pytest.mark.parametrize("cadence", [0, 1800])
def test_trailing_space_component_run_id_is_isolated_and_prices_advance(tmp_path, monkeypatch, cadence):
    monkeypatch.setenv(ENV, "2330.TWSE,0050.TWSE")
    root, host = tmp_path / "root", tmp_path / "host"
    adapter = replace(_adapter(host, root), cadence_seconds=cadence)
    _publish_price(host)
    cursor = _deliver(adapter, root, run="price-0").next_cursor

    _publish_components(host, _items(), run_id="volume-components-manual")
    _host_status(host)
    _publish_price_again(host)
    index_path = host / "bundles" / "index.json"
    index = json.loads(index_path.read_text(encoding="utf-8"))
    for entry in index["bundles"]:
        if entry["run_id"] == "volume-components-manual":
            entry["run_id"] = "volume-components-manual "
    index_path.write_text(json.dumps(index), encoding="utf-8")

    index_after = json.loads(index_path.read_text(encoding="utf-8"))
    bad_entry = next(e for e in index_after["bundles"] if e["run_id"] == "volume-components-manual ")
    with pytest.raises(SourceEvidenceError, match="run_id is invalid"):
        collector_bundle.verify_bundle(
            LocalDirectoryBundleTransport(host),
            expected_source_id=adapter.source_id,
            entry=bad_entry,
        )

    cur = cursor
    results = []
    for i in range(3):
        res = _deliver(adapter, root, cursor=cur, run=f"pull-{i}")
        results.append(res)
        cur = res.next_cursor

    assert cur and cur.endswith("close-2026-12-22-1440-later"), [r.next_cursor for r in results]
    assert any(r.records for r in results)
    assert not _stored(root) and not _cache_dirs(root)
    for res in results:
        assert res.observed["health_state"] == "degraded", res.observed
        assert "collector_volume_components_unreadable:1" in res.observed["reasons"], res.observed
        assert not res.no_new_data


@pytest.mark.parametrize("cadence", [0, 1800])
def test_corrupt_manifest_valid_component_run_id_isolates_advances_prices_and_recovers(
    tmp_path, monkeypatch, cadence
):
    monkeypatch.setenv(ENV, "2330.TWSE,0050.TWSE")
    root, host = tmp_path / "root", tmp_path / "host"
    adapter = replace(_adapter(host, root), cadence_seconds=cadence)
    _publish_price(host)
    cursor = _deliver(adapter, root, run="price-0").next_cursor

    _publish_components(host, _items(), run_id="volume-components-20261222T100000Z")
    manifest_path = _component_bundle(host) / "manifest.json"
    orig_manifest = manifest_path.read_bytes()
    manifest_path.write_text("{", encoding="utf-8")
    _host_status(host)
    _publish_price_again(host)

    index = json.loads((host / "bundles" / "index.json").read_text(encoding="utf-8"))
    bad_entry = next(e for e in index["bundles"] if e["run_id"] == "volume-components-20261222T100000Z")
    with pytest.raises(SourceEvidenceError):
        collector_bundle.verify_bundle(
            LocalDirectoryBundleTransport(host),
            expected_source_id=adapter.source_id,
            entry=bad_entry,
        )

    cur = cursor
    results = []
    for i in range(2):
        res = _deliver(adapter, root, cursor=cur, run=f"pull-{i}")
        results.append(res)
        cur = res.next_cursor

    assert cur and cur.endswith("close-2026-12-22-1440-later"), [r.next_cursor for r in results]
    assert any(r.records for r in results)
    assert not _stored(root) and not _cache_dirs(root)
    for res in results:
        assert res.observed["health_state"] == "degraded", res.observed
        assert "collector_volume_components_unreadable:1" in res.observed["reasons"], res.observed
        assert not res.no_new_data

    # Restore valid manifest.json -> replay succeeds, seals cache, and settles healthy.
    manifest_path.write_bytes(orig_manifest)
    replayed = _deliver(adapter, root, cursor=cur, run="replay-restored")
    assert len(replayed.records) == 8 and _stored(root) == _expected("0050", "2330")
    assert collector_bundle.sealed_component_cache(_cache_dirs(root)[0])
    settled = _deliver(adapter, root, cursor=cur, run="settled")
    assert settled.observed["health_state"] == "healthy", settled.observed["reasons"]


@pytest.mark.parametrize("cadence", [0, 1800])
def test_pipe_items_component_run_id_as_latest_does_not_fail_split_cursor(tmp_path, monkeypatch, cadence):
    monkeypatch.setenv(ENV, "2330.TWSE,0050.TWSE")
    root, host = tmp_path / "root", tmp_path / "host"
    adapter = replace(_adapter(host, root), cadence_seconds=cadence)
    _publish_price(host)
    cursor = _deliver(adapter, root, run="price-0").next_cursor

    _publish_components(host, _items(), run_id="volume-components-manual")
    index_path = host / "bundles" / "index.json"
    index = json.loads(index_path.read_text(encoding="utf-8"))
    for entry in index["bundles"]:
        if entry["run_id"] == "volume-components-manual":
            entry["run_id"] = "volume-components-manual|items=oops"
    index_path.write_text(json.dumps(index), encoding="utf-8")
    _host_status(host)

    index_after = json.loads(index_path.read_text(encoding="utf-8"))
    bad_entry = next(e for e in index_after["bundles"] if e["run_id"] == "volume-components-manual|items=oops")
    with pytest.raises(SourceEvidenceError, match="run_id is invalid"):
        collector_bundle.verify_bundle(
            LocalDirectoryBundleTransport(host),
            expected_source_id=adapter.source_id,
            entry=bad_entry,
        )

    for i in range(2):
        res = _deliver(adapter, root, cursor=cursor, run=f"latest-bad-{i}")
        assert res.next_cursor == cursor, res.next_cursor
        assert not res.records
        assert not _stored(root) and not _cache_dirs(root)
        assert res.observed["health_state"] == "degraded", res.observed
        assert "collector_volume_components_unreadable:1" in res.observed["reasons"], res.observed
        assert not res.no_new_data

    # Later valid price bundle advances past the isolated invalid component entry.
    # Re-attach bad_entry since BundleWriter._update_index prunes component entries whose dir name differs.
    _publish_price_again(host)
    index_with_later = json.loads(index_path.read_text(encoding="utf-8"))
    if not any(e["run_id"] == bad_entry["run_id"] for e in index_with_later["bundles"]):
        index_with_later["bundles"].append(bad_entry)
        index_path.write_text(json.dumps(index_with_later), encoding="utf-8")
    after = _deliver(adapter, root, cursor=cursor, run="after-bad-latest")
    assert after.records and after.next_cursor.endswith("close-2026-12-22-1440-later")
    assert after.observed["health_state"] == "degraded", after.observed
    assert "collector_volume_components_unreadable:1" in after.observed["reasons"], after.observed
    assert not after.no_new_data

    idle = _deliver(adapter, root, cursor=after.next_cursor, run="idle-after-bad-latest")
    assert idle.next_cursor == after.next_cursor
    assert not idle.records
    assert idle.observed["health_state"] == "degraded", idle.observed
    assert "collector_volume_components_unreadable:1" in idle.observed["reasons"], idle.observed
    assert not idle.no_new_data


# ---- f048f87943 regressions: intact raw/broken norm, index time, timeout, latest corrupt -----------


@pytest.mark.parametrize("norm_state", ["missing", "empty", "truncated_10"])
@pytest.mark.parametrize("protected_after_restore", ["none", "pinned", "verdict"])
def test_uncommitted_torn_run_intact_raw_broken_norm_preserves_and_recovers(
    tmp_path, monkeypatch, norm_state, protected_after_restore
):
    root, host, adapter, cursor, cache = _stopped_before_ack(tmp_path, monkeypatch)
    no_pin = tmp_path / "no-pins.json"
    no_pin.write_text(json.dumps({"note": "nothing pinned"}), encoding="utf-8")
    monkeypatch.setenv("SOURCE_INGEST_PIN_EVIDENCE_PATHS", str(no_pin))
    (root / "normalized" / "tw_price_1m").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("INTRADAY_STORE_ROOT", str(root))

    (raw,) = root.glob("raw/*/tw_price_daily_volume_components/date=2026-12-22/components-1.jsonl")
    norm = root / "normalized" / "tw_price_daily_volume_components" / "date=2026-12-22" / "components-1.jsonl"
    raw_before = raw.read_bytes()
    assert len(raw_before.splitlines()) == 8

    refs = []
    if protected_after_restore == "verdict":
        store = _odd_lot_case(root, "2330")
        verdict = _judge(root, store, "2330")
        assert verdict.outcome == "pass"
        refs = [c["ref"] for c in verdict.source_refs["volume_basis"]["components"]]
        assert len(refs) == 4 and all(r["path"] == "date=2026-12-22/components-1.jsonl" for r in refs)

    if norm_state == "missing":
        norm.unlink()
        norm_before = None
    elif norm_state == "empty":
        norm.write_bytes(b"")
        norm_before = b""
    else:
        norm_before = norm.read_bytes()[:10]
        norm.write_bytes(norm_before)

    quarantine = root / "normalized" / "tw_price_1m_quarantine"
    quarantine.symlink_to(tmp_path / "missing-quarantine-target")

    cur = cursor
    for attempt in range(2):
        retry = _deliver(_adapter(host, root), root, cursor=cur, run=f"retry-broken-{attempt}")
        assert not retry.records
        assert not retry.no_new_data
        assert not (cache / "persisted_boundary.json").exists()
        assert not list(root.rglob("*.damaged"))
        assert len(_lines(root, "raw")) == 8
        assert raw.read_bytes() == raw_before
        assert (not norm.exists()) if norm_before is None else (norm.read_bytes() == norm_before)
        assert retry.observed["health_state"] == "degraded"
        assert "collector_volume_components_run_damaged:1" in retry.observed["reasons"]
        cur = retry.next_cursor

    quarantine.unlink()
    if protected_after_restore == "pinned":
        pin = tmp_path / "pin.json"
        pin.write_text(json.dumps({"ingest_run_id": "components-1"}), encoding="utf-8")
        monkeypatch.setenv("SOURCE_INGEST_PIN_EVIDENCE_PATHS", str(pin))
    _restart()
    collector_bundle._COMPONENT_SEALED.clear()
    collector_bundle._COMPONENT_CITATIONS.clear()
    collector_bundle._COMPONENT_RUN_DIGESTS.clear()
    collector_bundle._COMPONENT_MANIFEST_ITEMS.clear()
    collector_bundle._COMPONENT_UNVERIFIED_CACHES.clear()

    first_after = _deliver(_adapter(host, root), root, cursor=cur, run="after-restore-1")
    second_after = _deliver(_adapter(host, root), root, cursor=first_after.next_cursor, run="after-restore-2")
    if protected_after_restore == "none":
        assert len(first_after.records) == 8
        assert not second_after.records
        assert len(_lines(root, "raw")) == 8
        assert len(_lines(root, "normalized")) == 8
        assert collector_bundle.sealed_component_cache(cache)
        assert second_after.observed["health_state"] == "healthy", second_after.observed["reasons"]
    else:
        assert not first_after.records and not second_after.records
        assert not list(root.rglob("*.damaged"))
        assert not (cache / "persisted_boundary.json").exists()
        assert len(_lines(root, "raw")) == 8
        assert raw.read_bytes() == raw_before
        assert (not norm.exists()) if norm_before is None else (norm.read_bytes() == norm_before)
        for res in (first_after, second_after):
            assert res.observed["health_state"] == "degraded"
            assert "collector_volume_components_run_damaged:1" in res.observed["reasons"]


@pytest.mark.parametrize("cadence", [0, 1800])
@pytest.mark.parametrize("bad_finished_at", ["missing", None, "bad"])
def test_component_index_invalid_finished_at_isolates_advances_prices_and_recovers(
    tmp_path, monkeypatch, cadence, bad_finished_at
):
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch)
    adapter = replace(adapter, cadence_seconds=cadence)
    _publish_price_again(host)
    index_path = host / "bundles" / "index.json"
    orig_index = index_path.read_bytes()
    index = json.loads(orig_index)
    bad_entry = None
    for entry in index["bundles"]:
        if entry["run_id"].startswith("volume-components-"):
            if bad_finished_at == "missing":
                entry.pop("finished_at", None)
            else:
                entry["finished_at"] = bad_finished_at
            bad_entry = dict(entry)
    index_path.write_text(json.dumps(index), encoding="utf-8")
    assert bad_entry is not None

    with pytest.raises(SourceEvidenceError):
        collector_bundle.verify_bundle(
            LocalDirectoryBundleTransport(host),
            expected_source_id=adapter.source_id,
            entry=bad_entry,
        )

    cur = cursor
    results = []
    for i in range(2):
        res = _deliver(adapter, root, cursor=cur, run=f"bad-idx-{i}")
        results.append(res)
        cur = res.next_cursor

    assert cur and cur.endswith("close-2026-12-22-1440-later"), [r.next_cursor for r in results]
    assert any(r.records for r in results)
    assert not _stored(root) and not _cache_dirs(root)
    for res in results:
        assert res.observed["health_state"] == "degraded", res.observed
        assert "collector_volume_components_unreadable:1" in res.observed["reasons"], res.observed
        assert not res.no_new_data

    index_path.write_bytes(orig_index)
    replayed = _deliver(adapter, root, cursor=cur, run="replay-idx-fixed")
    assert len(replayed.records) == 8 and _stored(root) == _expected("0050", "2330")
    assert collector_bundle.sealed_component_cache(_cache_dirs(root)[0])
    settled = _deliver(adapter, root, cursor=cur, run="settled-idx-fixed")
    assert settled.observed["health_state"] == "healthy", settled.observed["reasons"]


@pytest.mark.parametrize("cadence", [0, 1800])
def test_component_manifest_timeout_before_budget_isolates_advances_prices_and_recovers(
    tmp_path, monkeypatch, cadence
):
    class _ComponentManifestTimeoutTransport(LocalDirectoryBundleTransport):
        def __init__(self, root_dir: Path):
            super().__init__(root_dir)
            self.fail_component_manifest = True

        def read(self, relative_path: str, *, max_bytes: int) -> bytes:
            if (
                self.fail_component_manifest
                and "volume-components-" in relative_path
                and relative_path.endswith("/manifest.json")
            ):
                raise TimeoutError("simulated component manifest timeout")
            return super().read(relative_path, max_bytes=max_bytes)

    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch)
    _publish_price_again(host)
    transport = _ComponentManifestTimeoutTransport(host)
    adapter = replace(adapter, transport=transport, cadence_seconds=cadence, read_budget_seconds=30)

    cur = cursor
    results = []
    for i in range(3):
        res = _deliver(adapter, root, cursor=cur, run=f"timeout-{i}")
        results.append(res)
        cur = res.next_cursor

    assert cur and cur.endswith("close-2026-12-22-1440-later"), [r.next_cursor for r in results]
    assert any(r.records for r in results)
    assert not _stored(root) and not _cache_dirs(root)
    for res in results:
        assert res.observed["health_state"] == "degraded", res.observed
        assert "collector_volume_components_unreadable:1" in res.observed["reasons"], res.observed
        assert not res.no_new_data

    transport.fail_component_manifest = False
    replayed = _deliver(adapter, root, cursor=cur, run="replay-timeout-fixed")
    assert len(replayed.records) == 8 and _stored(root) == _expected("0050", "2330")
    assert collector_bundle.sealed_component_cache(_cache_dirs(root)[0])
    settled = _deliver(adapter, root, cursor=cur, run="settled-timeout-fixed")
    assert settled.observed["health_state"] == "healthy", settled.observed["reasons"]


@pytest.mark.parametrize("cadence", [0, 1800])
@pytest.mark.parametrize("fault", ["truncated_manifest", "raw_hash_mismatch"])
def test_fresh_store_latest_corrupt_component_delivers_earlier_price_and_recovers(
    tmp_path, monkeypatch, cadence, fault
):
    monkeypatch.setenv(ENV, "2330.TWSE,0050.TWSE")
    root, host = tmp_path / "root", tmp_path / "host"
    adapter = replace(_adapter(host, root), cadence_seconds=cadence)
    _publish_price(host)
    _publish_components_after_price(host)

    comp_dir = _component_bundle(host)
    if fault == "truncated_manifest":
        target = comp_dir / "manifest.json"
        original = target.read_bytes()
        target.write_text("{", encoding="utf-8")
    else:
        manifest_data = json.loads((comp_dir / "manifest.json").read_text(encoding="utf-8"))
        listed_item = next(
            i for i in sorted(manifest_data["items"], key=lambda it: it["item_id"])
            if "-2330-" in i["item_id"]
        )
        target = comp_dir / listed_item["raw_path"]
        original = target.read_bytes()
        target.write_bytes(original + b"x")

    index = json.loads((host / "bundles" / "index.json").read_text(encoding="utf-8"))
    bad_entry = next(e for e in index["bundles"] if e["run_id"].startswith("volume-components-"))
    with pytest.raises(SourceEvidenceError):
        collector_bundle.verify_bundle(
            LocalDirectoryBundleTransport(host),
            expected_source_id=adapter.source_id,
            entry=bad_entry,
        )

    first = _deliver(adapter, root, cursor=None, run="fresh-pull")
    assert first.records
    assert first.next_cursor and first.next_cursor.endswith(PRICE_RUN)
    assert not _stored(root) and not _cache_dirs(root)
    assert first.observed["health_state"] == "degraded", first.observed
    assert "collector_volume_components_unreadable:1" in first.observed["reasons"], first.observed

    # Standalone damaged component (no later bundle, nothing earlier verified) stays strict.
    with pytest.raises(SourceEvidenceError):
        _deliver(adapter, root, cursor=first.next_cursor, run="standalone-bad")

    # A later valid price advances past the damaged component without losing health degradation.
    _publish_price_again(host)
    after = _deliver(adapter, root, cursor=first.next_cursor, run="after-price")
    assert after.records and after.next_cursor.endswith("close-2026-12-22-1440-later")
    assert after.observed["health_state"] == "degraded", after.observed
    assert "collector_volume_components_unreadable:1" in after.observed["reasons"], after.observed

    # Restoring the damaged file replays all 8 rows, seals the cache, and settles healthy.
    target.write_bytes(original)
    replayed = _deliver(adapter, root, cursor=after.next_cursor, run="replay-fresh-fixed")
    assert len(replayed.records) == 8 and _stored(root) == _expected("0050", "2330")
    assert collector_bundle.sealed_component_cache(_cache_dirs(root)[0])
    settled = _deliver(adapter, root, cursor=after.next_cursor, run="settled-fresh-fixed")
    assert settled.observed["health_state"] == "healthy", settled.observed["reasons"]


# ---- 7ac0cf0a1c regressions: partial exclusion, UTC overflow, cross-run_id, slow timeout -----------


@pytest.mark.parametrize("cadence", [0, 1800])
@pytest.mark.parametrize("reason", ["fetch_failed", "parse_failed", "no_data_for_date"])
def test_price_partial_is_never_superseded_by_components_and_recovers_with_real_price(
    tmp_path, monkeypatch, cadence, reason
):
    monkeypatch.setenv(ENV, "2330.TWSE,0050.TWSE")
    root, host = tmp_path / "root", tmp_path / "host"
    adapter = replace(_adapter(host, root), cadence_seconds=cadence)
    bundle_mod, config_mod, reports = _collector_modules()
    source = reports.SOURCE
    policy = config_mod.load_collector_config(config_mod.DEFAULT_POLICY_PATH, env={}).get_source(source)
    writer = bundle_mod.BundleWriter(host, policies={source: policy})
    writer.write_bundle(
        policy=policy, run_id=PRICE_RUN, items=[], status="partial",
        reason=reason, started_at=PRICE_AT, finished_at=PRICE_AT,
    )
    _host_status(host, status="partial", reason=reason)
    _publish_components_after_price(host, status="partial", reason=reason)

    before_price = _deliver(adapter, root, cursor=None, run="before-real-price")
    resolved = before_price.observed.get("resolved_partial_bundles") or []
    assert not any(str(r.get("resolution") or "").startswith("superseded:volume-components-") for r in resolved), resolved
    assert before_price.next_cursor is None or before_price.next_cursor.endswith("|items=0"), before_price.next_cursor
    assert not before_price.records and not _stored(root)

    # Truncating the component manifest must not block a later real price from resolving the partial.
    comp_dir = _component_bundle(host)
    manifest_path = comp_dir / "manifest.json"
    orig_manifest = manifest_path.read_bytes()
    manifest_path.write_text("{", encoding="utf-8")
    _publish_price_again(host)

    after_price = _deliver(adapter, root, cursor=None, run="after-real-price")
    resolved_after = after_price.observed.get("resolved_partial_bundles") or []
    assert any(
        r.get("run_id") == PRICE_RUN and r.get("resolution") == f"superseded:{PRICE_RUN}-later"
        for r in resolved_after
    ), resolved_after
    assert after_price.records
    assert after_price.next_cursor and after_price.next_cursor.endswith(f"{PRICE_RUN}-later")
    assert after_price.observed["health_state"] == "degraded", after_price.observed
    assert "collector_volume_components_unreadable:1" in after_price.observed["reasons"], after_price.observed

    # Restoring the component manifest replays all 8 rows, seals the cache, and settles healthy.
    manifest_path.write_bytes(orig_manifest)
    replayed = _deliver(adapter, root, cursor=after_price.next_cursor, run="replay-after-partial")
    assert len(replayed.records) == 8 and _stored(root) == _expected("0050", "2330")
    assert collector_bundle.sealed_component_cache(_cache_dirs(root)[0])
    settled = _deliver(adapter, root, cursor=after_price.next_cursor, run="settled-after-partial")
    assert settled.observed["health_state"] == "healthy", settled.observed["reasons"]


@pytest.mark.parametrize("truncate_component", [False, True])
def test_legitimate_market_closure_resolves_with_component_bundle_present(
    tmp_path, monkeypatch, truncate_component
):
    from services.source_ingestion.tests.test_collector_partial_bundle_resolution import write_calendar

    monkeypatch.setenv(ENV, "2330.TWSE,0050.TWSE")
    root, host = tmp_path / "root", tmp_path / "host"
    write_calendar(root, ["2026-01-01", "2026-02-17"])
    bundle_mod, config_mod, reports = _collector_modules()
    cfg = config_mod.load_collector_config(config_mod.DEFAULT_POLICY_PATH, env={})
    twse_policy = cfg.get_source(reports.SOURCE)
    tpex_policy = cfg.get_source("collector-tw-tpex-price-history")
    writer = bundle_mod.BundleWriter(host, policies={reports.SOURCE: twse_policy, tpex_policy.source_id: tpex_policy})
    writer.write_bundle(
        policy=twse_policy, run_id=PRICE_RUN, items=[], status="partial",
        reason="no_data_for_date", started_at=PRICE_AT, finished_at=PRICE_AT,
    )
    writer.write_bundle(
        policy=tpex_policy, run_id=PRICE_RUN, items=[], status="partial",
        reason="no_data_for_date", started_at=PRICE_AT, finished_at=PRICE_AT,
    )
    _host_status(host, status="partial", reason="no_data_for_date")
    _publish_components_after_price(host, status="partial", reason="no_data_for_date")
    if truncate_component:
        (_component_bundle(host) / "manifest.json").write_text("{", encoding="utf-8")
    next_day = "2026-12-23"
    spider, transport, _ = reports.make_spider({})
    fields = ["證券代號", "證券名稱", "成交股數", "開盤價", "最高價", "最低價", "收盤價"]
    table = {"fields": fields, "data": [["2330", "台積電", "26,016,548", "2,150", "2,180", "2,140", "2,155"]]}
    transport.register(spider.build_date_url(next_day),
                       json.dumps({"stat": "OK", "date": "20261223", "tables": [table]}))
    writer.write_bundle(
        policy=twse_policy, run_id=f"close-{next_day}-1440",
        items=spider.collect(dates=(next_day,), fetched_at="2026-12-23T06:40:00Z"),
        started_at="2026-12-23T06:40:00Z", finished_at="2026-12-23T06:40:00Z",
    )
    _host_status(host, last_run_id=f"close-{next_day}-1440", last_run_at="2026-12-23T06:40:00Z")
    adapter = replace(_adapter(host, root), cadence_seconds=0)

    res = _deliver(adapter, root, cursor=None, run="closure-with-component")
    resolved = res.observed.get("resolved_partial_bundles") or []
    assert any(
        r.get("run_id") == PRICE_RUN and r.get("resolution") == f"market_closure:{DEC22}"
        for r in resolved
    ), resolved
    assert res.next_cursor and res.next_cursor.endswith(f"close-{next_day}-1440")


@pytest.mark.parametrize("cadence", [0, 1800])
def test_component_index_utc_overflow_finished_at_isolates_advances_prices_and_recovers(
    tmp_path, monkeypatch, cadence
):
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch)
    adapter = replace(adapter, cadence_seconds=cadence)
    _publish_price_again(host)
    index_path = host / "bundles" / "index.json"
    orig_index = index_path.read_bytes()
    index = json.loads(orig_index)
    bad_entry = None
    for entry in index["bundles"]:
        if entry["run_id"].startswith("volume-components-"):
            entry["finished_at"] = "0001-01-01T00:00:00+08:00"
            bad_entry = dict(entry)
    index_path.write_text(json.dumps(index), encoding="utf-8")
    assert bad_entry is not None

    with pytest.raises(SourceEvidenceError):
        collector_bundle.verify_bundle(
            LocalDirectoryBundleTransport(host),
            expected_source_id=adapter.source_id,
            entry=bad_entry,
        )

    res = _deliver(adapter, root, cursor=cursor, run="overflow-idx")
    assert res.records
    assert res.next_cursor and res.next_cursor.endswith(f"{PRICE_RUN}-later")
    assert not _stored(root) and not _cache_dirs(root)
    assert res.observed["health_state"] == "degraded", res.observed
    assert "collector_volume_components_unreadable:1" in res.observed["reasons"], res.observed
    assert not res.no_new_data

    index_path.write_bytes(orig_index)
    replayed = _deliver(adapter, root, cursor=res.next_cursor, run="replay-overflow-fixed")
    assert len(replayed.records) == 8 and _stored(root) == _expected("0050", "2330")
    assert collector_bundle.sealed_component_cache(_cache_dirs(root)[0])
    settled = _deliver(adapter, root, cursor=res.next_cursor, run="settled-overflow-fixed")
    assert settled.observed["health_state"] == "healthy", settled.observed["reasons"]


@pytest.mark.parametrize("norm_damage", ["removed", "emptied", "truncated"])
def test_protected_torn_run_blocks_cross_run_id_republish_keeps_unrelated_and_recovers(
    tmp_path, monkeypatch, norm_damage
):
    root, host, adapter, cursor, cache = _stopped_before_ack(tmp_path, monkeypatch)
    pin = tmp_path / "pin.json"
    pin.write_text(json.dumps({"ingest_run_id": "components-1"}), encoding="utf-8")
    monkeypatch.setenv("SOURCE_INGEST_PIN_EVIDENCE_PATHS", str(pin))
    (root / "normalized" / "tw_price_1m").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("INTRADAY_STORE_ROOT", str(root))

    (raw,) = root.glob("raw/*/tw_price_daily_volume_components/date=2026-12-22/components-1.jsonl")
    norm = root / "normalized" / "tw_price_daily_volume_components" / "date=2026-12-22" / "components-1.jsonl"
    raw_before = raw.read_bytes()
    norm_before = norm.read_bytes()
    assert len(raw_before.splitlines()) == 8

    # Set up 1-minute store for 2330 so reconciliation can be checked directly.
    _odd_lot_case(root, "2330")

    if norm_damage == "removed":
        norm.unlink()
    elif norm_damage == "emptied":
        norm.write_bytes(b"")
    else:
        norm.write_bytes(norm_before[:10])

    # Republish the exact same rows under a different run_id (LATER) plus an unrelated price run.
    _publish_components(host, _items(), run_id=LATER)
    _publish_price_again(host)

    repub = _deliver(_adapter(host, root), root, cursor=cursor, run="repub-later")
    assert not any(r.metadata.get("dataset") == "tw_price_daily_volume_components" for r in repub.records)
    assert any(r.metadata.get("dataset") == "tw_price_daily" for r in repub.records)
    assert len(_lines(root, "raw")) == 8
    assert raw.read_bytes() == raw_before
    assert not list(root.rglob(f"bundle-{LATER}"))
    assert not (cache / "persisted_boundary.json").exists()
    assert not list(root.rglob("*.damaged"))
    assert repub.observed["health_state"] == "degraded", repub.observed
    assert "collector_volume_components_run_damaged:1" in repub.observed["reasons"], repub.observed
    assert not repub.no_new_data

    # Branch A: restoring the original normalized file keeps 8 distinct keys and 2330 pass.
    norm.write_bytes(norm_before)
    _restart()
    collector_bundle._COMPONENT_SEALED.clear()
    collector_bundle._COMPONENT_CITATIONS.clear()
    collector_bundle._COMPONENT_RUN_DIGESTS.clear()
    collector_bundle._COMPONENT_MANIFEST_ITEMS.clear()
    collector_bundle._COMPONENT_UNVERIFIED_CACHES.clear()

    restored_res = _deliver(_adapter(host, root), root, cursor=repub.next_cursor, run="after-restore")
    assert not restored_res.records
    assert len(_lines(root, "raw")) == 8
    assert len(_lines(root, "normalized")) == 8
    assert _stored(root) == _expected("0050", "2330")
    assert _basis(root, "2330")[0] == "pass"
    settled_a = _deliver(_adapter(host, root), root, cursor=repub.next_cursor, run="settled-restore")
    assert settled_a.observed["health_state"] == "healthy", settled_a.observed["reasons"]

    # Branch B: separate run unpinning recovers all 8 rows once with zero duplicates and 2330 pass.
    tmp_b = tmp_path / "unpin"
    root_b, host_b, adapter_b, cursor_b, cache_b = _stopped_before_ack(tmp_b, monkeypatch)
    monkeypatch.setenv("SOURCE_INGEST_PIN_EVIDENCE_PATHS", str(pin))
    (root_b / "normalized" / "tw_price_1m").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("INTRADAY_STORE_ROOT", str(root_b))
    _odd_lot_case(root_b, "2330")
    norm_b = root_b / "normalized" / "tw_price_daily_volume_components" / "date=2026-12-22" / "components-1.jsonl"
    if norm_damage == "removed":
        norm_b.unlink()
    elif norm_damage == "emptied":
        norm_b.write_bytes(b"")
    else:
        norm_b.write_bytes(norm_b.read_bytes()[:10])
    _publish_components(host_b, _items(), run_id=LATER)
    _host_status(host_b)
    blocked_b = _deliver(_adapter(host_b, root_b), root_b, cursor=cursor_b, run="blocked-b")
    assert not blocked_b.records and len(_lines(root_b, "raw")) == 8
    assert not list(root_b.rglob(f"bundle-{LATER}"))

    no_pin = tmp_b / "no-pins.json"
    no_pin.write_text(json.dumps({"note": "unpinned"}), encoding="utf-8")
    monkeypatch.setenv("SOURCE_INGEST_PIN_EVIDENCE_PATHS", str(no_pin))
    _restart()
    collector_bundle._COMPONENT_SEALED.clear()
    collector_bundle._COMPONENT_CITATIONS.clear()
    collector_bundle._COMPONENT_RUN_DIGESTS.clear()
    collector_bundle._COMPONENT_MANIFEST_ITEMS.clear()
    collector_bundle._COMPONENT_UNVERIFIED_CACHES.clear()

    rec_b = _deliver(_adapter(host_b, root_b), root_b, cursor=blocked_b.next_cursor, run="recover-b")
    assert len(rec_b.records) == 8
    assert len(_stored(root_b)) == 8 and _stored(root_b) == _expected("0050", "2330")
    assert _basis(root_b, "2330")[0] == "pass"
    assert len(_cache_dirs(root_b)) == 1
    assert collector_bundle.sealed_component_cache(_cache_dirs(root_b)[0])
    settled_b = _deliver(_adapter(host_b, root_b), root_b, cursor=blocked_b.next_cursor, run="settled-b")
    assert settled_b.observed["health_state"] == "healthy", settled_b.observed["reasons"]


@pytest.mark.parametrize("cadence", [0, 1800])
def test_component_manifest_timeout_over_budget_isolates_across_turns_advances_prices_and_recovers(
    tmp_path, monkeypatch, cadence
):
    clock = [0.0]
    monkeypatch.setattr(collector_bundle.time, "monotonic", lambda: clock[0])

    class _SlowComponentManifestTransport(LocalDirectoryBundleTransport):
        def __init__(self, root_dir: Path):
            super().__init__(root_dir)
            self.fail_component_manifest = True
            self.component_manifest_calls = 0

        def read(self, relative_path: str, *, max_bytes: int) -> bytes:
            if (
                self.fail_component_manifest
                and "volume-components-" in relative_path
                and relative_path.endswith("/manifest.json")
            ):
                self.component_manifest_calls += 1
                clock[0] += 31.0
                raise TimeoutError("simulated slow component manifest timeout")
            return super().read(relative_path, max_bytes=max_bytes)

    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch)
    _publish_price_again(host)
    transport = _SlowComponentManifestTransport(host)
    adapter = replace(adapter, transport=transport, cadence_seconds=cadence, read_budget_seconds=30)

    cur = cursor
    results, before = [], []
    calls_per_pull = []
    for i in range(3):
        clock[0] = i * 100.0
        before_calls = transport.component_manifest_calls
        before.append(cur)
        res = _deliver(adapter, root, cursor=cur, run=f"slow-timeout-{i}")
        calls_per_pull.append(transport.component_manifest_calls - before_calls)
        results.append(res)
        cur = res.next_cursor

    assert cur and cur.endswith(f"{PRICE_RUN}-later"), [r.next_cursor for r in results]
    assert any(r.records for r in results)
    assert not _stored(root) and not _cache_dirs(root)
    # At cadence 1800 the second pull reads no new row, so it reads the held bundle again after the price.
    assert calls_per_pull == [1, 1 if cadence else 0, 1], calls_per_pull
    for start, res in zip(before, results):
        assert res.observed["health_state"] == "degraded", res.observed
        assert "collector_volume_components_unreadable:1" in res.observed["reasons"], res.observed
        # Only the step on to the later price is acknowledged without rows; standing still is not.
        if res.no_new_data:
            assert not res.records and res.next_cursor != start and res.next_cursor.endswith("-later")

    transport.fail_component_manifest = False
    clock[0] = 500.0
    replayed = _deliver(adapter, root, cursor=cur, run="replay-slow-fixed")
    assert len(replayed.records) == 8 and _stored(root) == _expected("0050", "2330")
    assert collector_bundle.sealed_component_cache(_cache_dirs(root)[0])
    settled = _deliver(adapter, root, cursor=cur, run="settled-slow-fixed")
    assert settled.observed["health_state"] == "healthy", settled.observed["reasons"]


# ---- 8410bcbd9d regressions: non-complete status, metadata bloat, Taipei overflow / started_at ----


@pytest.mark.parametrize("cadence", [0, 1800])
@pytest.mark.parametrize("case", ["partial_with_items", "partial_empty_zero_cap", "paused"])
def test_non_complete_component_bundles_are_rejected_isolated_and_replay_once_when_fixed(
    tmp_path, monkeypatch, cadence, case
):
    monkeypatch.setenv(ENV, "2330.TWSE,0050.TWSE")
    root, host = tmp_path / "root", tmp_path / "host"
    adapter = replace(_adapter(host, root), cadence_seconds=cadence)
    _publish_price(host)
    price = _deliver(adapter, root, run="price-1")
    cursor = price.next_cursor

    bundle_mod, config_mod, reports = _collector_modules()
    source = reports.SOURCE
    policy = config_mod.load_collector_config(config_mod.DEFAULT_POLICY_PATH, env={}).get_source(source)
    writer = bundle_mod.BundleWriter(host, policies={source: policy})
    run_id = "volume-components-2026-12-22"
    bad_status = "paused" if case == "paused" else "partial"
    bad_items = [] if case == "partial_empty_zero_cap" else _items()
    if case == "partial_empty_zero_cap":
        monkeypatch.setattr(collector_bundle, "VOLUME_COMPONENTS_MAX_BUNDLES", 0)
    written = writer.write_bundle(
        policy=policy, run_id=run_id, items=bad_items, status=bad_status,
        paused_reason="http_429" if bad_status == "paused" else None,
        started_at="2026-12-22T10:00:00Z", finished_at="2026-12-22T10:01:00Z",
    )
    _host_status(host)

    # Direct verification, admission and raw write all reject non-complete component bundles.
    bad_entry = {
        "source_id": source, "date": written.date, "run_id": run_id,
        "finished_at": "2026-12-22T10:01:00Z", "status": bad_status,
        "bundle_sha256": written.manifest["bundle_sha256"],
    }
    with pytest.raises(SourceEvidenceError, match="complete"):
        collector_bundle.verify_bundle(
            LocalDirectoryBundleTransport(host), expected_source_id=source, entry=bad_entry,
        )
    fake_bundle = collector_bundle.VerifiedBundle(
        source_id=source, date=written.date, run_id=run_id,
        finished_at=datetime(2026, 12, 22, 10, 1, tzinfo=timezone.utc),
        manifest=written.manifest, items=(), manifest_items={}, raw_bytes={},
        cursor=f"2026-12-22T10:01:00Z#{run_id}",
    )
    hold = collector_bundle._ComponentsHold()
    try:
        with pytest.raises(SourceEvidenceError, match="complete"):
            adapter._components_to_store(fake_bundle, hold, transport=LocalDirectoryBundleTransport(host))
        with pytest.raises(SourceEvidenceError, match="complete"):
            adapter._write_raw([(fake_bundle, {})], ())
    finally:
        hold.close()

    _publish_price_again(host)
    cur = cursor
    results = []
    for i in range(3):
        res = _deliver(adapter, root, cursor=cur, run=f"bad-status-{i}")
        results.append(res)
        cur = res.next_cursor

    assert cur and cur.endswith(f"{PRICE_RUN}-later"), [r.next_cursor for r in results]
    assert not _stored(root) and not _cache_dirs(root)
    assert any(r.records for r in results)
    for res in results:
        assert res.observed["health_state"] == "degraded", res.observed
        assert "collector_volume_components_unreadable:1" in res.observed["reasons"], res.observed
        assert not res.no_new_data

    # Replace with a valid complete bundle on host and restore normal bundle cap; replays once.
    import shutil
    shutil.rmtree(written.bundle_dir)
    if case == "partial_empty_zero_cap":
        monkeypatch.setattr(collector_bundle, "VOLUME_COMPONENTS_MAX_BUNDLES", 1500)
    writer.write_bundle(
        policy=policy, run_id=run_id, items=_items(), status="complete",
        started_at="2026-12-22T10:00:00Z", finished_at="2026-12-22T10:01:00Z",
    )
    _host_status(host, last_run_id=PRICE_RUN + "-later", last_run_at="2026-12-22T10:30:00Z")

    replayed = _deliver(adapter, root, cursor=cur, run="replay-complete")
    assert len(replayed.records) == 8 and _stored(root) == _expected("0050", "2330")
    assert _basis(root, "2330")[0] == "pass"
    assert collector_bundle.sealed_component_cache(_cache_dirs(root)[0])
    settled = _deliver(adapter, root, cursor=cur, run="settled-complete")
    assert not settled.records and settled.no_new_data
    assert settled.observed["health_state"] == "healthy", settled.observed["reasons"]


@pytest.mark.parametrize("cadence", [0, 1800])
@pytest.mark.parametrize("bloat", ["metrics", "title"])
def test_bloated_component_metadata_is_refused_before_write_while_prices_flow(
    tmp_path, monkeypatch, cadence, bloat
):
    monkeypatch.setenv(ENV, "2330.TWSE,0050.TWSE")
    root, host = tmp_path / "root", tmp_path / "host"
    adapter = replace(_adapter(host, root), cadence_seconds=cadence)
    _publish_price(host)
    cursor = _deliver(adapter, root, run="price-1").next_cursor

    bundle_mod, config_mod, reports = _collector_modules()
    source = reports.SOURCE
    policy = config_mod.load_collector_config(config_mod.DEFAULT_POLICY_PATH, env={}).get_source(source)
    writer = bundle_mod.BundleWriter(host, policies={source: policy})
    bloated_items = []
    for item in _items():
        if bloat == "metrics":
            bloated_items.append(replace(item, metrics={"note": "a" * 32000}))
        else:
            bloated_items.append(replace(item, extra_fields={**item.extra_fields, "title": "x" * 32000}))
    written = writer.write_bundle(
        policy=policy, run_id="volume-components-2026-12-22", items=bloated_items, status="complete",
        started_at="2026-12-22T10:00:00Z", finished_at="2026-12-22T10:01:00Z",
    )
    bundle_mod.verify_component_bundle_directory(written.bundle_dir)
    _host_status(host)
    _publish_price_again(host)

    monkeypatch.setattr(collector_bundle, "VOLUME_COMPONENTS_MAX_BYTES", 300_000)
    res = _deliver(adapter, root, cursor=cursor, run="bloat-refused")
    assert res.records
    assert res.next_cursor and res.next_cursor.endswith(f"{PRICE_RUN}-later")
    assert not _stored(root) and not _cache_dirs(root)
    assert collector_bundle.volume_components_usage(root)["total_bytes"] <= 300_000
    assert res.observed["health_state"] == "degraded", res.observed
    assert "collector_volume_components_capacity_full:1" in res.observed["reasons"], res.observed

    monkeypatch.setattr(collector_bundle, "VOLUME_COMPONENTS_MAX_BYTES", 2_000_000)
    replayed = _deliver(adapter, root, cursor=res.next_cursor, run="bloat-replay")
    assert len(replayed.records) == 8 and _stored(root) == _expected("0050", "2330")
    assert (_cache_dirs(root)[0] / "persisted_boundary.json").is_file()
    assert collector_bundle.sealed_component_cache(_cache_dirs(root)[0])
    assert collector_bundle.volume_components_usage(root)["total_bytes"] <= 2_000_000
    settled = _deliver(adapter, root, cursor=res.next_cursor, run="bloat-settled")
    assert settled.observed["health_state"] == "healthy", settled.observed["reasons"]


@pytest.mark.parametrize("cadence", [0, 1800])
@pytest.mark.parametrize("case", ["published_at_taipei_overflow", "started_after_finished"])
def test_component_taipei_overflow_and_started_after_finished_isolate_and_recover(
    tmp_path, monkeypatch, cadence, case
):
    monkeypatch.setenv(ENV, "2330.TWSE,0050.TWSE")
    root, host = tmp_path / "root", tmp_path / "host"
    adapter = replace(_adapter(host, root), cadence_seconds=cadence)
    _publish_price(host)
    cursor = _deliver(adapter, root, run="price-1").next_cursor

    bundle_mod, config_mod, reports = _collector_modules()
    source = reports.SOURCE
    policy = config_mod.load_collector_config(config_mod.DEFAULT_POLICY_PATH, env={}).get_source(source)
    writer = bundle_mod.BundleWriter(host, policies={source: policy})
    run_id = "volume-components-2026-12-22"
    if case == "published_at_taipei_overflow":
        bad_items = [replace(item, published_at="9999-12-31T20:00:00Z") for item in _items()]
        written = writer.write_bundle(
            policy=policy, run_id=run_id, items=bad_items, status="complete",
            started_at="2026-12-22T10:00:00Z", finished_at="2026-12-22T10:01:00Z",
        )
        with pytest.raises(SourceEvidenceError, match="Asia/Taipei"):
            adapter._market_event_time(
                "twse-volume-component-2026-12-22-2330-intraday_odd",
                {"trade_date": DEC22, "dataset": "tw_price_daily_volume_components"},
                "9999-12-31T20:00:00Z",
                datetime(9999, 12, 31, 20, 0, tzinfo=timezone.utc),
                datetime(2026, 12, 22, 10, 0, tzinfo=timezone.utc),
            )
    else:
        written = writer.write_bundle(
            policy=policy, run_id=run_id, items=_items(), status="complete",
            started_at="2026-12-22T10:00:00Z", finished_at="2026-12-22T10:01:00Z",
        )
        manifest = json.loads(written.manifest_path.read_text(encoding="utf-8"))
        manifest["started_at"] = "2027-12-22T10:00:00Z"
        written.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(bundle_mod.BundleIntegrityError):
        bundle_mod.verify_component_bundle_directory(written.bundle_dir)

    _host_status(host)
    _publish_price_again(host)
    res = _deliver(adapter, root, cursor=cursor, run="bad-time")
    assert res.records
    assert res.next_cursor and res.next_cursor.endswith(f"{PRICE_RUN}-later")
    assert not _stored(root) and not _cache_dirs(root)
    assert res.observed["health_state"] == "degraded", res.observed
    assert "collector_volume_components_unreadable:1" in res.observed["reasons"], res.observed

    import shutil
    shutil.rmtree(written.bundle_dir)
    writer.write_bundle(
        policy=policy, run_id=run_id, items=_items(), status="complete",
        started_at="2026-12-22T10:00:00Z", finished_at="2026-12-22T10:01:00Z",
    )
    _host_status(host, last_run_id=PRICE_RUN + "-later", last_run_at="2026-12-22T10:30:00Z")

    replayed = _deliver(adapter, root, cursor=res.next_cursor, run="replay-time-fixed")
    assert len(replayed.records) == 8 and _stored(root) == _expected("0050", "2330")
    assert _basis(root, "2330")[0] == "pass"
    assert collector_bundle.sealed_component_cache(_cache_dirs(root)[0])
    settled = _deliver(adapter, root, cursor=res.next_cursor, run="settled-time-fixed")
    assert settled.observed["health_state"] == "healthy", settled.observed["reasons"]


@pytest.mark.parametrize("cadence", [0, 1800])
def test_escaped_attribution_is_refused_before_write_within_headroom(tmp_path, monkeypatch, cadence):
    """Finding 5 (Pantheon): JSON-escaped attribution must be reserved conservatively before writing."""
    monkeypatch.setenv(ENV, "2330.TWSE,0050.TWSE")
    root, host = tmp_path / "root", tmp_path / "host"
    adapter = replace(_adapter(host, root), cadence_seconds=cadence)
    _publish_price(host)
    cursor = _deliver(adapter, root, run="price-1").next_cursor

    bundle_mod, config_mod, reports = _collector_modules()
    source = reports.SOURCE
    raw_cfg = json.loads(config_mod.DEFAULT_POLICY_PATH.read_text(encoding="utf-8"))
    escaped_attr = "aa" + "\n" * 32000 + "zz"
    raw_cfg["sources"][source]["attribution"] = escaped_attr
    policy = config_mod.validate_collector_config(raw_cfg, env={}).get_source(source)
    writer = bundle_mod.BundleWriter(host, policies={source: policy})
    written = writer.write_bundle(
        policy=policy, run_id="volume-components-2026-12-22", items=_items(), status="complete",
        started_at="2026-12-22T10:00:00Z", finished_at="2026-12-22T10:01:00Z",
    )
    bundle_mod.verify_component_bundle_directory(written.bundle_dir)
    _host_status(host)
    _publish_price_again(host)

    # Pre-fill to leave exactly 850,000 bytes under VOLUME_COMPONENTS_MAX_BYTES (4 GiB).
    cap = collector_bundle.VOLUME_COMPONENTS_MAX_BYTES
    headroom = 850_000
    filler_dir = root / "raw" / source / collector_bundle.VOLUME_COMPONENT_DATASET / "date=2026-12-21"
    filler_dir.mkdir(parents=True, exist_ok=True)
    # Match exact usage via a real-sized mock of volume_components_usage (avoids creating a 4 GiB file).
    existing_usage = collector_bundle.volume_components_usage(root)
    base_used = cap - headroom
    real_usage = collector_bundle.volume_components_usage
    monkeypatch.setattr(
        collector_bundle,
        "volume_components_usage",
        lambda r: {**real_usage(r), "total_bytes": base_used + (real_usage(r)["total_bytes"] - existing_usage["total_bytes"])},
    )

    res = _deliver(adapter, root, cursor=cursor, run="escaped-attr-refused")
    assert res.records
    assert res.next_cursor and res.next_cursor.endswith(f"{PRICE_RUN}-later")
    assert not _stored(root) and not _cache_dirs(root)
    assert collector_bundle.volume_components_usage(root)["total_bytes"] <= cap
    assert res.observed["health_state"] == "degraded", res.observed
    assert "collector_volume_components_capacity_full:1" in res.observed["reasons"], res.observed

    # Raise headroom above escaped reservation; replays once and reconciles cleanly.
    monkeypatch.setattr(collector_bundle, "volume_components_usage", real_usage)
    replayed = _deliver(adapter, root, cursor=res.next_cursor, run="escaped-attr-replay")
    assert len(replayed.records) == 8 and _stored(root) == _expected("0050", "2330")
    assert _basis(root, "2330")[0] == "pass"
    settled = _deliver(adapter, root, cursor=res.next_cursor, run="escaped-attr-settled")
    assert settled.observed["health_state"] == "healthy", settled.observed["reasons"]


@pytest.mark.parametrize("cadence", [0, 1800])
@pytest.mark.parametrize("case", [
    "published_after_fetched",
    "daily_run_id_date_mismatch",
    "naive_published_at",
    "complete_empty_manifest",
    "unlisted_symbol_published_after_fetched",
])
def test_component_validation_matches_collector_before_filter_and_replays_once(
    tmp_path, monkeypatch, cadence, case
):
    """Finding 6: align date, timezone, timestamp order, and non-empty manifest rules before filtering."""
    import shutil

    monkeypatch.setenv(ENV, "2330.TWSE,0050.TWSE")
    root, host = tmp_path / "root", tmp_path / "host"
    adapter = replace(_adapter(host, root), cadence_seconds=cadence)
    _publish_price(host)
    cursor = _deliver(adapter, root, run="price-1").next_cursor

    bundle_mod, config_mod, reports = _collector_modules()
    source = reports.SOURCE
    policy = config_mod.load_collector_config(config_mod.DEFAULT_POLICY_PATH, env={}).get_source(source)
    writer = bundle_mod.BundleWriter(host, policies={source: policy})

    run_id = "volume-components-2026-12-21" if case == "daily_run_id_date_mismatch" else "volume-components-2026-12-22"
    if case == "published_after_fetched":
        bad_items = [replace(item, published_at="2026-12-22T11:00:00Z") for item in _items()]
    elif case == "naive_published_at":
        bad_items = [replace(item, published_at="2026-12-22T06:30:00") for item in _items()]
    elif case == "complete_empty_manifest":
        bad_items = []
    elif case == "unlisted_symbol_published_after_fetched":
        bad_items = [
            replace(item, published_at="2026-12-22T11:00:00Z") if item.extra_fields.get("symbol") == "1101" else item
            for item in _items()
        ]
    else:
        bad_items = _items()

    written = writer.write_bundle(
        policy=policy, run_id=run_id, items=bad_items, status="complete",
        started_at="2026-12-22T10:00:00Z", finished_at="2026-12-22T10:01:00Z",
    )
    with pytest.raises(bundle_mod.BundleIntegrityError):
        bundle_mod.verify_component_bundle_directory(written.bundle_dir)

    bad_entry = {
        "source_id": source, "date": written.date, "run_id": run_id,
        "finished_at": "2026-12-22T10:01:00Z", "status": "complete",
        "bundle_sha256": written.manifest["bundle_sha256"],
    }
    with pytest.raises(SourceEvidenceError):
        collector_bundle.verify_bundle(
            LocalDirectoryBundleTransport(host), expected_source_id=source, entry=bad_entry,
        )

    _host_status(host)
    _publish_price_again(host)
    res = _deliver(adapter, root, cursor=cursor, run="bad-component")
    assert res.records
    assert res.next_cursor and res.next_cursor.endswith(f"{PRICE_RUN}-later")
    assert not _stored(root) and not _cache_dirs(root)
    assert res.observed["health_state"] == "degraded", res.observed
    assert "collector_volume_components_unreadable:1" in res.observed["reasons"], res.observed

    # Replace with a valid complete 2026-12-22 bundle; replays once and reconciles 2330 pass.
    shutil.rmtree(written.bundle_dir)
    # Remove stale index entry if run_id changed from 12-21 to 12-22.
    index_path = host / "bundles" / "index.json"
    idx_data = json.loads(index_path.read_text(encoding="utf-8"))
    idx_data["bundles"] = [e for e in idx_data["bundles"] if e["run_id"] != run_id]
    index_path.write_text(json.dumps(idx_data), encoding="utf-8")
    fixed_run_id = "volume-components-2026-12-22"
    writer.write_bundle(
        policy=policy, run_id=fixed_run_id, items=_items(), status="complete",
        started_at="2026-12-22T10:00:00Z", finished_at="2026-12-22T10:01:00Z",
    )
    _host_status(host, last_run_id=PRICE_RUN + "-later", last_run_at="2026-12-22T10:30:00Z")

    replayed = _deliver(adapter, root, cursor=res.next_cursor, run="replay-fixed")
    assert len(replayed.records) == 8 and _stored(root) == _expected("0050", "2330")
    assert _basis(root, "2330")[0] == "pass"
    assert collector_bundle.sealed_component_cache(_cache_dirs(root)[0])
    settled = _deliver(adapter, root, cursor=replayed.next_cursor, run="settled-fixed")
    assert not settled.records and settled.no_new_data
    assert settled.observed["health_state"] == "healthy", settled.observed["reasons"]


def test_normal_price_and_manual_multiday_component_bundle_still_pass(tmp_path, monkeypatch):
    """Finding 6 control: normal price conventional published_at > fetched_at and manual multi-day bundles pass."""
    monkeypatch.setenv(ENV, "2330.TWSE,0050.TWSE")
    root, host = tmp_path / "root", tmp_path / "host"
    adapter = _adapter(host, root)
    # Normal price fetched at 06:00Z (14:00 Taipei) with conventional 06:30Z (14:30 Taipei) publish label.
    bundle_mod, config_mod, reports = _collector_modules()
    source = reports.SOURCE
    policy = config_mod.load_collector_config(config_mod.DEFAULT_POLICY_PATH, env={}).get_source(source)
    writer = bundle_mod.BundleWriter(host, policies={source: policy})
    _publish_price(host, fetched_at="2026-12-22T06:00:00Z")
    price = _deliver(adapter, root, run="price-early")
    assert price.records

    # Manual multi-day component bundle covering 2026-12-21 and 2026-12-22.
    day1_items = []
    from collector_stack.fetchers import FixtureTransport
    from collector_stack.spiders import TwseDailyPriceHistorySpider
    transport = FixtureTransport()
    for category in COMPONENT_CATEGORIES:
        transport.register(
            reports.component_url(category, "2026-12-21"),
            json.dumps(reports.report_payload(category, day="2026-12-21"), ensure_ascii=False),
        )
    spider = TwseDailyPriceHistorySpider(policy, transport=transport, contact_user_agent="test")
    day1_items = spider.collect_volume_components(dates=("2026-12-21",), fetched_at="2026-12-22T10:00:00Z")
    manual_id = "volume-components-20261222T100000Z"
    written = writer.write_bundle(
        policy=policy, run_id=manual_id, items=[*day1_items, *_items()], status="complete",
        started_at="2026-12-22T10:00:00Z", finished_at="2026-12-22T10:01:00Z",
    )
    bundle_mod.verify_component_bundle_directory(written.bundle_dir)
    _host_status(host, last_run_id=PRICE_RUN, last_run_at=PRICE_AT)
    res = _deliver(adapter, root, cursor=price.next_cursor, run="multiday-manual")
    assert len(res.records) == 16
    assert res.observed["health_state"] == "healthy", res.observed["reasons"]
    assert collector_bundle.sealed_component_cache(_cache_dirs(root)[0])


# ---- a refused or repaired components bundle ------------------------------------------------------


def _rewrite_items(host: Path, change) -> tuple[bytes, bytes, Path]:
    """Apply ``change`` to every published component row and rebind items_sha256; returns the originals."""
    (manifest_path,) = [p for p in (host / "bundles").rglob("manifest.json") if "volume-components" in p.parent.name]
    items_path = manifest_path.with_name("items.jsonl")
    original = items_path.read_bytes(), manifest_path.read_bytes(), manifest_path.parent
    rows = [json.loads(line) for line in original[0].splitlines()]
    for row in rows:
        change(row)
    data = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows).encode("utf-8")
    items_path.write_bytes(data)
    manifest = json.loads(original[1])
    manifest["items_sha256"] = hashlib.sha256(data).hexdigest()
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    return original


def test_metrics_that_are_not_an_object_are_refused_by_both_sides_and_prices_advance(tmp_path, monkeypatch):
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch)
    _, _, directory = _rewrite_items(host, lambda row: row.update(metrics=[["x", "a" * 50000]]))
    bundle_mod = _collector_modules()[0]
    with pytest.raises(bundle_mod.BundleIntegrityError, match="metrics"):
        bundle_mod.verify_component_bundle_directory(directory)
    _publish_price_again(host)

    result = _deliver(adapter, root, cursor=cursor, run="list-metrics")
    assert result.records and result.next_cursor.endswith(f"{PRICE_RUN}-later")
    assert not _stored(root) and not _cache_dirs(root)


@pytest.mark.parametrize("cadence", [0, 1800])
@pytest.mark.parametrize("field, value", [
    ("published_at", "2026-12-21T06:30:00Z"), ("volume", 42), ("metrics", "invalid")])
def test_a_repaired_bundle_is_verified_afresh_and_replayed_once(tmp_path, monkeypatch, cadence, field, value):
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch)
    adapter = replace(adapter, cadence_seconds=cadence)

    def damage(row):
        if row["category"] == "intraday_odd" and row["symbol"] == "2330":
            row[field] = value

    items, manifest, directory = _rewrite_items(host, damage)
    _publish_price_again(host)
    for attempt in range(2):
        cursor = _deliver(adapter, root, cursor=cursor, run=f"damaged-{attempt}").next_cursor
    assert cursor.endswith(f"{PRICE_RUN}-later") and not _stored(root)

    (directory / "items.jsonl").write_bytes(items)
    (directory / "manifest.json").write_bytes(manifest)
    replayed = _deliver(adapter, root, cursor=cursor, run="repaired")
    assert len(replayed.records) == 8 and _stored(root) == _expected("0050", "2330")
    assert not _deliver(adapter, root, cursor=replayed.next_cursor, run="settled").records


@pytest.mark.parametrize("prefix", ["", "."])
def test_an_unlistable_root_admits_no_queue_write_and_keeps_the_queue(tmp_path, monkeypatch, prefix):
    if os.geteuid() == 0:
        pytest.skip("root lists every directory")
    root, _, adapter = _setup(tmp_path, monkeypatch)
    old, new = (f"2026-12-22T10:00:00Z#volume-components-{name}" for name in ("old", "new"))
    assert adapter._defer_components(old) is True
    queue = adapter._deferred_components_path()
    if prefix:  # a stopped write leaves the temporary name; it is counted the same way
        queue = queue.rename(queue.with_name(f".{queue.name}.tmp"))
    kept = queue.read_bytes()
    monkeypatch.setattr(collector_bundle, "VOLUME_COMPONENTS_MAX_BYTES", 2 * len(kept))
    mode = root.stat().st_mode
    root.chmod(0o311)
    try:
        with pytest.raises(OSError):
            collector_bundle.volume_components_usage(root)
        assert adapter._defer_components(new) is False
        assert queue.read_bytes() == kept
    finally:
        root.chmod(mode)


def test_price_rows_flow_while_the_market_data_root_cannot_be_listed(tmp_path, monkeypatch):
    if os.geteuid() == 0:
        pytest.skip("root lists every directory")
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch)
    mode = root.stat().st_mode
    root.chmod(0o311)
    try:
        result = _deliver(adapter, root, cursor=cursor, run="components-1")
    finally:
        root.chmod(mode)
    assert not list(root.glob("volume-components-deferred-*"))
    assert not _stored(root)
    later = _deliver(adapter, root, cursor=result.next_cursor, run="components-2")
    assert _stored(root) == _expected("0050", "2330")


# ---- the raw report columns have to prove the row, and its time has to fall inside the run ----------


def _altered(category: str, change: dict, *, fetched_at: str | None = None):
    """The fixture items with one 2330 raw record changed; the row repeats every changed row field."""
    def alter(item):
        if fetched_at:
            return replace(item, fetched_at=fetched_at, published_at=fetched_at)
        record = json.loads(item.raw_bytes)
        if (record["symbol"], record["category"]) != ("2330", category):
            return item
        changed = {k: v(record[k]) if callable(v) else v for k, v in change.items()}
        record.update(changed)
        return replace(item, raw_bytes=json.dumps(record, ensure_ascii=False).encode("utf-8"),
                       extra_fields={**item.extra_fields,
                                     **{k: v for k, v in changed.items() if k in item.extra_fields}})
    return [alter(item) for item in _items()]


@pytest.mark.parametrize("category, change, fetched_at", [
    ("block", {"volume": 1721000}, None),
    ("block", {"fields": []}, None),
    ("block", {"report_total_row": []}, None),
    ("block", {"report_total_row": lambda row: ["總計", "", "", "", "1", ""]}, None),
    ("block", {"source_rows": []}, None),
    ("block", {"source_rows": lambda rows: [["0050", *row[1:]] for row in rows]}, None),
    ("block", {"unit": "unknown"}, None),
    ("intraday_odd", {"source_rows": []}, None),
    ("afterhours_fixed", {"unit": "shares"}, None),
    ("block", {}, "2026-12-22T09:00:00Z"),
], ids=["sum", "fields", "no-total", "small-total", "no-rows", "other-symbol", "unit", "no-odd-rows",
        "lot-unit", "fetched-before-start"])
def test_an_unproven_component_row_is_refused_by_both_ends(tmp_path, monkeypatch, category, change, fetched_at):
    monkeypatch.setenv(ENV, "2330.TWSE")
    root, host = tmp_path / "root", tmp_path / "host"
    _publish_components(host, _altered(category, change, fetched_at=fetched_at))
    (stored,) = (host / "bundles").rglob("volume-components-*")

    with pytest.raises(_collector_modules()[0].BundleIntegrityError):
        _collector_modules()[0].verify_component_bundle_directory(stored)
    with pytest.raises(SourceEvidenceError):
        _ingest(_adapter(host, root), root)
    assert not _stored(root)


def test_both_ends_read_the_same_report_columns():
    _collector_modules()
    spiders = __import__("collector_stack.spiders").spiders
    assert collector_bundle._COMPONENT_REPORT_COLUMNS == {
        category: (spec[2], spec[3]) for category, spec in spiders.TWSE_VOLUME_COMPONENT_REPORTS.items()}


# ---- a busy store is no reason to fail the price run, wherever the cursor stands --------------------


@pytest.mark.parametrize("price_first, max_records, later", [
    (True, 3, False), (True, 500, True), (False, 500, True), (False, 3, False),
], ids=["partial", "later-components", "same-pull-later", "same-pull-partial"])
def test_a_busy_store_passes_a_cursor_that_stands_on_components(
        tmp_path, monkeypatch, price_first, max_records, later):
    monkeypatch.setenv(ENV, "2330.TWSE,0050.TWSE")
    _, _, reports = _collector_modules()
    host = tmp_path / "host"
    world = _PriceWorld(tmp_path, monkeypatch, reports.SOURCE, cadence_seconds=1800, max_records=max_records)
    world.transport = LocalDirectoryBundleTransport(host)
    object.__setattr__(world.transport, "reads", [])  # frozen; the world clears it each tick
    world.now = datetime(2026, 12, 22, 11, 0, tzinfo=timezone.utc)

    def tick():
        done = world.run_tick()
        assert done.run.status.value == "completed" and not world.dlq_entries(), (
            world.fetch_state()["collector_outcome"]["observed"]["reasons"], done.watermark.value)
        return done, world.fetch_state()["collector_outcome"]["observed"]

    _publish_price(host)
    if price_first:
        tick()
    _publish_components_after_price(host)
    held = tick()[0].watermark.value
    if later:
        _publish_components(host, _items(), run_id=LATER)
        _host_status(host)

    with collector_bundle.lock_volume_components(world.raw_root):
        for _ in range(2):
            done, observed = tick()
            assert done.run.raw_count == 0 and done.watermark.value == held
            busy = {r for r in observed["reasons"] if "store_busy" in r}
            # This harness stores no rows, so a sealed-to-be copy may also read as not stored yet.
            assert busy and set(observed["reasons"]) - busy <= {"collector_volume_components_rows_unstored:1"}
    done, observed = tick()  # free again: the scheduled path completes and reads the components
    assert not any("store_busy" in r for r in observed["reasons"])
    adapter = replace(world.make_adapter(), transport=world.transport)
    cursor = done.watermark.value
    for n in range(4):
        cursor = _deliver(adapter, world.raw_root, cursor=cursor, run=f"caught-up-{n}").next_cursor
    assert _stored(world.raw_root) == _expected("0050", "2330")


# ---- rows of one report are judged together --------------------------------------------------------


def _contradicting_items(fault: str) -> list:
    """Every row stays sound on its own; 2330's intraday odd-lot row disagrees with 0050's."""
    items = _items()
    (index,) = [i for i, item in enumerate(items) if item.item_id.endswith("-2330-intraday_odd")]
    record = json.loads(items[index].raw_bytes)
    if fault == "sum":  # 2,209,251 + 5,535,737 > the report total 6,647,988
        record["source_rows"][0][2], record["volume"] = "2,209,251", 2209251
    elif fault == "total_row":
        record["report_total_row"][2] = "9,999,999"
    else:
        record["response_sha256"] = "0" * 64
    items[index] = replace(
        items[index], raw_bytes=json.dumps(record, ensure_ascii=False).encode("utf-8"),
        extra_fields={**items[index].extra_fields, "volume": record["volume"],
                      "response_sha256": record["response_sha256"]})
    return items


@pytest.mark.parametrize("fault, reason", [
    ("sum", "add up to more than its total"),
    ("total_row", "different responses or totals"),
    ("response_sha256", "different responses or totals"),
])
@pytest.mark.parametrize("symbols, page", [("2330.TWSE,0050.TWSE", None), ("2330.TWSE", None), ("2330.TWSE", 1)])
def test_contradicting_rows_of_one_report_are_refused_everywhere(tmp_path, monkeypatch, fault, reason,
                                                                 symbols, page):
    monkeypatch.setenv(ENV, symbols)
    root, host = tmp_path / "root", tmp_path / "host"
    adapter = _adapter(host, root)
    _publish_price(host)
    cursor = _deliver(adapter, root, run="price-1").next_cursor
    if page:
        adapter = replace(adapter, max_records=page)
    items = _contradicting_items(fault)
    _publish_components(host, items)
    _host_status(host)
    collector = _collector_modules()[0]

    with pytest.raises(collector.BundleIntegrityError, match=reason):  # before publishing
        collector.verify_component_items(items, run_id=LATER, started_at="2026-12-22T10:00:00Z",
                                         finished_at="2026-12-22T10:00:00Z")
    with pytest.raises(collector.BundleIntegrityError, match=reason):  # recovery and re-entry
        collector.verify_component_bundle_directory(_component_bundle(host))
    with pytest.raises(SourceEvidenceError, match=reason):
        _deliver(adapter, root, cursor=cursor, run="components-1")

    assert not _stored(root) and not _cache_dirs(root)


def test_a_report_judged_over_several_read_budgets_stores_nothing_until_it_is_whole(tmp_path, monkeypatch):
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch, "2330.TWSE")
    adapter, transport = _clocked(adapter, host, monkeypatch, 3)
    collector_bundle._COMPONENT_REPORT_PROGRESS.clear()

    pulls = []
    for i in range(12):
        collector_bundle._METADATA_CACHE.clear()
        result = _deliver(adapter, root, cursor=cursor, run=f"slow-{i}")
        cursor = result.next_cursor
        pulls.append(result)
        if result.records:
            break
        assert not _stored(root) and not _cache_dirs(root)

    assert len(pulls) > 1 and len(pulls[-1].records) == 4, [len(p.records) for p in pulls]
    assert _stored(root) == _expected("2330")


def _component_writes(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*")
            if p.is_file() and ("volume-components" in str(p.relative_to(root)))
            and p.name != "volume-components.lock"}


@pytest.mark.parametrize("cadence, later_price", [(0, False), (1800, True)])
@pytest.mark.parametrize("stopped", ["cached_only", "persisted"])
def test_a_list_without_twse_symbols_writes_nothing_while_the_store_is_busy(tmp_path, monkeypatch, stopped,
                                                                          cadence, later_price):
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch)
    with deferred_collector_acknowledgement():
        pull = adapter.pull(cursor=cursor) if stopped == "cached_only" else _ingest(
            adapter, root, cursor=cursor, run="components-1")
        assert len(pull.records) == 8
    del pull
    gc.collect()  # stopped before the acknowledgement, which releases the store lock
    adapter = replace(_adapter(host, root), cadence_seconds=cadence)
    if later_price:
        _publish_price_again(host)
    monkeypatch.setenv(ENV, "2330.TPEX")
    before = _component_writes(root)

    with collector_bundle.lock_volume_components(root):
        busy = _deliver(adapter, root, cursor=cursor, run="busy")
        assert _component_writes(root) == before

    assert bool(busy.records) == later_price
    assert "collector_volume_components_store_busy:1" in busy.observed["reasons"]
    monkeypatch.setenv(ENV, "2330.TWSE,0050.TWSE")
    _deliver(adapter, root, cursor=busy.next_cursor, run="free")
    (cache,) = _cache_dirs(root)
    assert collector_bundle.sealed_component_cache(cache) and _stored(root) == _expected("0050", "2330")


# ---- a replay wider than the proof progress cache, a delivery that cannot happen, whole-bundle proof ----


@pytest.mark.parametrize("bad_first", [False, True])
def test_more_unproven_bundles_than_the_progress_cache_holds_still_get_stored(tmp_path, monkeypatch, bad_first):
    monkeypatch.setattr(collector_bundle, "_COMPONENT_REPORT_PROGRESS_ENTRIES", 2)
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch, "9999.TWSE")
    runs = _publish_many(host, 4)
    cursor = _deliver(adapter, root, cursor=cursor, run="consume").next_cursor
    _publish_price_again(host)
    cursor = _deliver(adapter, root, cursor=cursor, run="price-2").next_cursor
    if bad_first:  # its raw files are gone: it is set aside and holds nobody back
        (bundle,) = (host / "bundles").rglob("volume-components-20261222T100000Z")
        for raw in (bundle / "raw").iterdir():
            raw.unlink()
    _restart()
    collector_bundle._COMPONENT_REPORT_PROGRESS.clear()
    monkeypatch.setenv(ENV, "2330.TWSE")
    adapter, _ = _clocked(adapter, host, monkeypatch, 3)

    pulls = []
    for i in range(2 * len(runs) + 2):
        collector_bundle._METADATA_CACHE.clear()
        pulls.append(_deliver(adapter, root, cursor=cursor, run=f"replay-{i}"))
        if pulls[-1].records:
            break

    assert _stored(root) == _expected("2330"), [p.observed["reasons"] for p in pulls]
    # A bundle not judged to the end is never called a capacity refusal.
    assert not any("capacity_full" in r for p in pulls for r in p.observed["reasons"])


def test_a_capacity_refusal_is_still_reported_and_a_restart_does_not_invent_one(tmp_path, monkeypatch):
    root, host, adapter, cursor = _setup_after_price(tmp_path, monkeypatch, "2330.TWSE")
    monkeypatch.setattr(collector_bundle, "VOLUME_COMPONENTS_MAX_BYTES", 0)
    first = _deliver(adapter, root, cursor=cursor, run="full")

    assert "collector_volume_components_capacity_full:1" in first.observed["reasons"]
    collector_bundle._COMPONENT_REFUSED.clear()  # as after a restart
    _publish_price_again(host)  # a new price run: nothing is replayed, so nothing is judged yet
    later = _deliver(adapter, root, cursor=first.next_cursor, run="price-2")

    assert "collector_volume_components_unjudged:1" in later.observed["reasons"]
    assert not any("capacity_full" in r for r in later.observed["reasons"])


def test_a_scheduled_tick_that_cannot_deliver_frees_the_store_lock_itself(tmp_path, monkeypatch):
    monkeypatch.setenv(ENV, "2330.TWSE")
    host = tmp_path / "host"
    reports = _collector_modules()[2]
    world = _PriceWorld(tmp_path, monkeypatch, reports.SOURCE, cadence_seconds=1800)
    clock = [0.0]
    monkeypatch.setattr(collector_bundle.time, "monotonic", lambda: clock[0])
    world.transport = _ClockedTransport(host, clock)
    world.now = datetime(2026, 12, 22, 11, 0, tzinfo=timezone.utc)
    _publish_price(host)
    assert world.run_tick().run.raw_count == 1
    _publish_components_after_price(host)
    collector_bundle._COMPONENT_REPORT_PROGRESS.clear()

    gc.disable()  # only an explicit release may free the lock
    try:
        counts = []
        for _ in range(3):
            counts.append(world.run_tick().run.raw_count)
            lock = collector_bundle.lock_volume_components(world.raw_root)
            assert lock is not None, counts
            lock.close()
            if counts[-1]:
                break
    finally:
        gc.enable()

    # 16 of the 20 rows are judged within the first read budget, the rest by the retry.
    assert counts[-1] == 4, counts


def _unsound_items(fault: str) -> list:
    """0050's intraday odd-lot row, which the list leaves out, is not from the governed response."""
    items = _items()
    (index,) = [i for i, item in enumerate(items) if item.item_id.endswith("-0050-intraday_odd")]
    item = items[index]
    if fault == "arrival":
        items[index] = replace(item, fetched_at="2026-12-22T10:00:50Z")
        return items
    change = {"market": {"market": "TPEX", "exchange": "TPEX"},
              "date": {"api_endpoint": item.url.replace("20261222", "20261221")},
              "report": {"upstream_endpoint": "MI_INDEX"}}[fault]
    record = {**json.loads(item.raw_bytes), **change}
    items[index] = replace(
        item, url=change.get("api_endpoint", item.url),
        raw_bytes=json.dumps(record, ensure_ascii=False).encode("utf-8"),
        extra_fields={**item.extra_fields, **change})
    return items


@pytest.mark.parametrize("fault", ["market", "date", "report", "arrival"])
@pytest.mark.parametrize("page", [None, 1])
def test_a_row_left_out_by_the_list_is_still_judged_by_both_ends(tmp_path, monkeypatch, fault, page):
    monkeypatch.setenv(ENV, "2330.TWSE")
    root, host = tmp_path / "root", tmp_path / "host"
    adapter = _adapter(host, root)
    _publish_price(host)
    cursor = _deliver(adapter, root, run="price-1").next_cursor
    if page:
        adapter = replace(adapter, max_records=page)
    items = _unsound_items(fault)
    _publish_components(host, items)
    _host_status(host)
    collector = _collector_modules()[0]

    with pytest.raises(collector.BundleIntegrityError):
        collector.verify_component_items(items, run_id=LATER, started_at="2026-12-22T10:00:00Z",
                                         finished_at="2026-12-22T10:01:00Z")
    with pytest.raises(collector.BundleIntegrityError):
        collector.verify_component_bundle_directory(_component_bundle(host))
    with pytest.raises(SourceEvidenceError, match="arrival times" if fault == "arrival" else "evidence"):
        _deliver(adapter, root, cursor=cursor, run="components-1")

    assert not _stored(root) and not _cache_dirs(root)


# ---- new ordered bundles keep their place across retries ------------------------------------------


def _ordered_backlog_world(tmp_path, monkeypatch, *, cost: float):
    """A consumed price run, then 17 whole bundles and an 18th listing only 2330, none consumed yet."""
    monkeypatch.setenv(ENV, "2330.TWSE,0050.TWSE,2317.TWSE,6669.TWSE,1101.TWSE")
    host = tmp_path / "host"
    reports = _collector_modules()[2]
    world = _PriceWorld(tmp_path, monkeypatch, reports.SOURCE, cadence_seconds=1800, max_attempts=2)
    clock = [0.0]
    monkeypatch.setattr(collector_bundle.time, "monotonic", lambda: clock[0])
    transport = _ClockedTransport(host, clock)
    transport.cost = cost
    world.transport = transport
    world.now = datetime(2026, 12, 22, 11, 0, tzinfo=timezone.utc)
    _publish_price(host)
    assert world.run_tick().run.raw_count == 1
    _publish_components_after_price(host)
    _publish_many(host, 16)
    only = {c: reports.report_payload(c, rows=[r for r in reports.ROWS[c] if r[0] == "2330"])
            for c in COMPONENT_CATEGORIES}
    last = "volume-components-20261222T110000Z"
    _publish_components(host, reports.collect(only), run_id=last)
    _host_status(host)
    collector_bundle._COMPONENT_REPORT_PROGRESS.clear()
    return world, transport, last


def test_new_refused_bundles_do_not_starve_a_later_deliverable_one(tmp_path, monkeypatch):
    world, transport, last = _ordered_backlog_world(tmp_path, monkeypatch, cost=0.041)
    monkeypatch.setattr(collector_bundle, "VOLUME_COMPONENTS_MAX_BYTES", 300_000)

    seen = []
    for _ in range(8):
        transport.component_reads = []
        done = world.run_tick()
        seen.append((done.run.status.value, done.run.raw_count, done.watermark.value,
                     len(transport.component_reads),
                     len({p.split("/")[3] for p in transport.component_reads}),
                     world.fetch_state()["collector_outcome"]["observed"]["reasons"]))
        if done.run.raw_count:
            break

    for row in seen:
        print(row)
    assert seen[-1][1] == 4 and seen[-1][2].endswith(last), [s[:5] for s in seen]


# cadence 0 keeps plain cursor order; 1800 wraps the ordered delivery in the newest-close one.
@pytest.mark.parametrize("cadence", [0, 1800])
def test_a_delivery_that_fails_before_its_acknowledgement_frees_the_store_lock(tmp_path, monkeypatch, cadence):
    from services.source_ingestion.configured import COLLECTOR_BUNDLE_ADAPTER_TOKEN
    from services.source_ingestion.pipeline import IngestPipelineService
    from services.source_ingestion.runtime import create_runtime

    monkeypatch.setenv(ENV, "2330.TWSE")
    monkeypatch.setenv("SOURCE_INGEST_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("SEARCH_INGEST_NOTIFY_URL", "")
    host, root = tmp_path / "host", tmp_path / "data" / "market_data_store"
    monkeypatch.setattr(collector_bundle.CollectorBundleAdapter, "_transport",
                        lambda _self: LocalDirectoryBundleTransport(host))
    runtime = create_runtime(data_dir=tmp_path / "data")
    adapter = replace(_adapter(host, root), cadence_seconds=cadence)
    connector = adapter.connector()
    runtime.manager.register_connector(connector)
    runtime.connector_store.upsert_config(connector, {
        "mode": "provider_owned_adapter", "adapter": COLLECTOR_BUNDLE_ADAPTER_TOKEN,
        "adapter_config": {"source_id": adapter.source_id, "source_type": "market", "dataset": "tw_price_daily",
                           "attribution_required": True, "cadence_seconds": cadence, "raw_root": str(root)},
        "max_records": 500,
    })

    def run(trace: str):
        return runtime.pipeline.run_job(
            connector=connector, trace_id=trace, trigger_type="scheduled",
            fetch_batch=runtime.pipeline.configured_fetch(connector.connector_id, trace_id=trace))[0]

    _publish_price(host)
    assert run("price").run.raw_count == 1
    _publish_components_after_price(host)
    original = IngestPipelineService._persist_collector_market_storage
    held = []

    def fail(service, result):
        if len(result.records) == 4:
            held.append(collector_bundle.lock_volume_components(root) is None)
            raise OSError("fixture persistence failure")
        return original(service, result)

    gc.disable()  # only dropping the delivery may free the lock
    try:
        monkeypatch.setattr(IngestPipelineService, "_persist_collector_market_storage", fail)
        try:
            run("failed")
        except OSError:
            pass
        else:
            pytest.fail("the injected persistence failure did not surface")
        assert held == [True]  # exclusive until the rows are persisted and acknowledged
        lock = collector_bundle.lock_volume_components(root)
        assert lock is not None
        lock.close()
        monkeypatch.setattr(IngestPipelineService, "_persist_collector_market_storage", original)
        retry = run("retry")
    finally:
        gc.enable()

    assert retry.run.raw_count == 4 and _stored(root) == _expected("2330")


# ---- a damaged replay queue must not hold back a verified prefix -----------------------------------


def test_a_damaged_queue_does_not_hold_back_a_verified_prefix(tmp_path, monkeypatch):
    world, transport, last = _ordered_backlog_world(tmp_path, monkeypatch, cost=0.041)
    queue = world.raw_root / f"volume-components-deferred-{collector_bundle._slug(world.connector_id)}.json"
    queue.parent.mkdir(parents=True, exist_ok=True)
    damaged = '{"cursors": "not-a-list"}'
    queue.write_text(damaged, encoding="utf-8")
    with monkeypatch.context() as patch:
        patch.setattr(collector_bundle, "VOLUME_COMPONENTS_MAX_BYTES", 300_000)
        for _ in range(8):
            done = world.run_tick()
            if str(done.watermark and done.watermark.value).endswith(last):
                break
        reasons = world.fetch_state()["collector_outcome"]["observed"]["reasons"]

    assert done.watermark.value.endswith(last), (done.watermark.value, reasons)
    assert done.run.raw_count == 4, done.run.raw_count  # the bundle behind the refused prefix
    assert "collector_volume_components_queue_damaged:1" in reasons, reasons
    assert queue.read_text(encoding="utf-8") == damaged

    # Nothing passed over is lost: with room again a bundle without a receipt is delivered.
    transport.cost = 0
    assert world.run_tick().run.raw_count > 0
    assert queue.read_text(encoding="utf-8") == damaged


# ---- a failure between the adapter pull and the handover releases the delivery ---------------------


@pytest.mark.parametrize("cadence", [0, 1800])
def test_a_failure_after_the_pull_releases_the_components_store(tmp_path, monkeypatch, cadence):
    root, host, _, cursor = _setup_after_price(tmp_path, monkeypatch)
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(root))
    monkeypatch.setattr(CollectorBundleAdapter, "_transport",
                        lambda self: LocalDirectoryBundleTransport(host))
    adapter = replace(_adapter(host, root), cadence_seconds=cadence)
    config = {"source_id": adapter.source_id, "source_type": adapter.source_type, "dataset": adapter.dataset,
              "attribution_required": True, "cadence_seconds": cadence, "max_records": 200}
    pulled = []
    pull = CollectorBundleAdapter.pull

    def spy(self, **kwargs):
        pulled.append(pull(self, **kwargs))
        return pulled[-1]

    monkeypatch.setattr(CollectorBundleAdapter, "pull", spy)

    def run():
        with deferred_collector_acknowledgement():
            return provider_adapters.execute_provider_owned_adapter(
                connector=adapter.connector(),
                fetch={"adapter": collector_bundle.COLLECTOR_BUNDLE_ADAPTER_TOKEN,
                       "adapter_config": {**config, "host": collector_host()},
                       "request": {"cursor": cursor}, "max_records": 200},
                trace_id="attach-failure", preserve_collector_outcome=True)

    failure = SourceEvidenceError("attach failed")

    def fail(record, **kwargs):
        raise failure

    with monkeypatch.context() as patch:
        patch.setattr(provider_adapters, "_attach_run_metadata", fail)
        with pytest.raises(SourceEvidenceError) as caught:  # keeps the traceback, and with it the pull
            run()
    assert caught.value is failure and caught.traceback
    lock = collector_bundle.lock_volume_components(root)
    assert lock is not None
    lock.close()
    assert not _stored(root)

    retry = run()
    MarketDataStorageWriter(root).write_run(
        result=SimpleNamespace(records=retry.records, run=SimpleNamespace(ingest_run_id="retry")),
        connector=adapter.connector())
    retry.delivery.acknowledge()

    assert [(r.source_id, r.content_ref) for r in retry.records] == [
        (r.source_id, r.content_ref) for r in pulled[0].records]
    assert _stored(root) == _expected("0050", "2330")


# ---- component anomalies degrade health and never hold back the price cursor ------------------------


@pytest.mark.parametrize("cadence", [0, 1800])
@pytest.mark.parametrize("fault", ["list-empty", "list-invalid", "torn-run", "damaged-queue"])
def test_a_component_anomaly_never_holds_back_later_prices_and_replays_once(tmp_path, monkeypatch, fault, cadence):
    """The real scheduler with a read budget that cuts the backlog of 19 component bundles."""
    valid = "2330.TWSE,0050.TWSE"
    symbols = {"list-empty": "", "list-invalid": "2330.", "damaged-queue": "1234.TWO"}.get(fault, valid)
    monkeypatch.setenv(ENV, symbols)
    host = tmp_path / "host"
    reports = _collector_modules()[2]
    world = _PriceWorld(tmp_path, monkeypatch, reports.SOURCE, cadence_seconds=cadence, max_attempts=2)
    clock = [0.0]
    monkeypatch.setattr(collector_bundle.time, "monotonic", lambda: clock[0])
    transport = _ClockedTransport(host, clock)
    transport.cost = 0.42
    world.transport = transport
    world.now = datetime(2026, 12, 22, 11, 0, tzinfo=timezone.utc)

    def deliver(cursor, run):
        return _deliver(replace(world.make_adapter(), transport=transport), world.raw_root, cursor=cursor, run=run)

    _publish_price(host)
    world.run_tick()
    _publish_components_after_price(host)
    if fault == "torn-run":
        transport.cost = 0
        deliver(None, "accepted")
        transport.cost = 0.42
        (torn,) = world.raw_root.glob("raw/*/tw_price_daily_volume_components/date=2026-12-22/accepted.jsonl")
        intact = torn.read_bytes()
        torn.write_bytes(intact[:-10])
    _publish_many(host, 19)
    _publish_price_again(host)
    queue = world.raw_root / f"volume-components-deferred-{collector_bundle._slug(world.connector_id)}.json"
    if fault == "damaged-queue":
        queue.parent.mkdir(parents=True, exist_ok=True)
        queue.write_text('{"cursors": "not-a-list"}', encoding="utf-8")

    for tick in range(2):  # the deadline cuts the first pull; the second reaches the later price
        done = world.run_tick()
        reasons = world.fetch_state()["collector_outcome"]["observed"]["reasons"]
        assert done.run.status.value == "completed" and not world.dlq_entries(), (tick, reasons)
    assert done.watermark.value.endswith("close-2026-12-22-1440-later"), reasons
    assert any("volume_components" in reason for reason in reasons), reasons
    if fault == "damaged-queue":
        assert queue.read_text(encoding="utf-8") == '{"cursors": "not-a-list"}'
    if fault == "torn-run":
        assert torn.read_bytes() == intact[:-10]  # the evidence is kept as it is
    else:
        assert not _stored(world.raw_root)  # nothing was signed off while it could not be judged

    monkeypatch.setenv(ENV, valid)
    if fault == "torn-run":
        torn.write_bytes(intact)
    queue.unlink(missing_ok=True)
    _restart()
    transport.cost = 0
    cursor = done.watermark.value
    for n in range(4):
        cursor = deliver(cursor, f"repaired-{n}").next_cursor
    assert cursor.endswith("close-2026-12-22-1440-later")
    assert _stored(world.raw_root) == _expected("0050", "2330")  # replayed, and each row once


# ---- an unreadable bundle never holds back a verified price cursor, and is collected once repaired --


def _break_bundle(host: Path, run_id: str, fault: str):
    """Damage one components bundle in place; returns what puts it back byte for byte."""
    index = host / "bundles" / "index.json"
    if fault == "index":
        path, intact = index, index.read_bytes()
        document = json.loads(intact)
        (entry,) = [e for e in document["bundles"] if e["run_id"] == run_id]
        entry["finished_at"] = "broken"
        index.write_text(json.dumps(document), encoding="utf-8")
    else:
        (folder,) = [p.parent for p in (host / "bundles").rglob("manifest.json") if p.parent.name == run_id]
        if fault == "raw":
            rows = json.loads((folder / "manifest.json").read_text("utf-8"))["items"]
            path = folder / next(row for row in rows if "-2330-" in row.get("item_id", ""))["raw_path"]
        else:
            path = folder / fault
        intact = path.read_bytes()
        path.unlink()

    def repair() -> None:
        path.write_bytes(intact)

    return repair


def _scheduled_world(tmp_path, monkeypatch, symbols: str, *, cadence: int, max_records: int, cost: float):
    monkeypatch.setenv(ENV, symbols)
    host = tmp_path / "host"
    reports = _collector_modules()[2]
    world = _PriceWorld(tmp_path, monkeypatch, reports.SOURCE, cadence_seconds=cadence,
                        max_records=max_records, max_attempts=2)
    clock = [0.0]
    monkeypatch.setattr(collector_bundle.time, "monotonic", lambda: clock[0])
    transport = _ClockedTransport(host, clock)
    transport.cost = cost
    world.transport = transport
    world.now = datetime(2026, 12, 22, 11, 0, tzinfo=timezone.utc)
    return world, host, transport


@pytest.mark.parametrize("fault", ["manifest.json", "items.jsonl", "index"])
def test_an_unreadable_last_backlog_bundle_does_not_stall_a_deadline_cut_walk(tmp_path, monkeypatch, fault):
    """Nothing is listed, so the walk delivers no row and only the cursor shows progress."""
    world, host, transport = _scheduled_world(
        tmp_path, monkeypatch, "9999.TWSE", cadence=600, max_records=1000, cost=0.42)
    _publish_price(host)
    world.run_tick()
    _publish_components_after_price(host)
    last = _publish_many(host, 19)[-1]
    _publish_price_again(host)
    _break_bundle(host, last, fault)

    seen = []
    for _ in range(4):
        done = world.run_tick()
        observed = world.fetch_state()["collector_outcome"]["observed"]
        seen.append((done.run.status.value, str(done.watermark and done.watermark.value).rpartition("#")[2],
                     observed["health_state"], observed["reasons"]))

    assert [s for s, *_ in seen[:2]] == ["completed"] * 2, seen
    assert seen[1][1] == PRICE_RUN + "-later", seen
    assert seen[0][2] == "degraded", seen


def _runtime_world(tmp_path, monkeypatch, *, cadence: int, max_records: int):
    """The formal pipeline, which stores what a scheduled run delivers before acknowledging it."""
    from services.source_ingestion.configured import COLLECTOR_BUNDLE_ADAPTER_TOKEN
    from services.source_ingestion.runtime import create_runtime

    monkeypatch.setenv(ENV, "2330.TWSE")
    monkeypatch.setenv("SOURCE_INGEST_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("SEARCH_INGEST_NOTIFY_URL", "")
    host, root = tmp_path / "host", tmp_path / "data" / "market_data_store"
    monkeypatch.setattr(collector_bundle.CollectorBundleAdapter, "_transport",
                        lambda _self: LocalDirectoryBundleTransport(host))
    runtime = create_runtime(data_dir=tmp_path / "data")
    adapter = replace(_adapter(host, root), cadence_seconds=cadence)
    connector = adapter.connector()
    runtime.manager.register_connector(connector)
    runtime.connector_store.upsert_config(connector, {
        "mode": "provider_owned_adapter", "adapter": COLLECTOR_BUNDLE_ADAPTER_TOKEN,
        "adapter_config": {"source_id": adapter.source_id, "source_type": "market", "dataset": "tw_price_daily",
                           "attribution_required": True, "cadence_seconds": cadence, "raw_root": str(root),
                           "max_records": max_records},
        "max_records": max_records,
    })

    def tick():
        done = runtime.pipeline.run_job(
            connector=connector, trace_id="unreadable", trigger_type="scheduled",
            fetch_batch=runtime.pipeline.configured_fetch(connector.connector_id, trace_id="unreadable"))[0]
        observed = runtime.connector_store.get_fetch_state(connector.connector_id)["collector_outcome"]["observed"]
        return (done.run.status.value, done.run.raw_count,
                str(done.watermark and done.watermark.value).rpartition("#")[2], observed["reasons"])

    return host, root, tick


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("fault", [None, "manifest.json", "items.jsonl", "raw", "index"])
def test_an_unreadable_bundle_is_passed_then_collected_once_after_repair(tmp_path, monkeypatch, fault, restart):
    host, root, tick = _runtime_world(tmp_path, monkeypatch, cadence=1800, max_records=1)
    _publish_price(host)
    tick()
    tick()
    run_id = "volume-components-20261222T100100Z"
    _publish_components(host, _items(), run_id=run_id)
    _publish_price_again(host)
    repair = _break_bundle(host, run_id, fault) if fault else None

    if repair:
        seen = [tick() for _ in range(5)]
        assert any(mark.startswith(PRICE_RUN + "-later") for _, _, mark, _ in seen), seen
        assert not _stored(root), seen  # nothing unverified is signed off
        assert any("volume_components_unreadable" in r for *_, reasons in seen for r in reasons), seen
        repair()
    if restart:
        _restart()
    seen = [tick() for _ in range(12)]
    assert _stored(root) == _expected("2330"), seen
    assert len(_lines(root, "normalized")) == 4, seen  # collected once, never again
    assert seen[-1][0] == "completed", seen


@pytest.mark.parametrize("fault", ["manifest.json", "items.jsonl", "raw", "index"])
def test_a_bundle_that_breaks_between_its_pages_is_passed_then_finished(tmp_path, monkeypatch, fault):
    host, root, tick = _runtime_world(tmp_path, monkeypatch, cadence=1800, max_records=1)
    _publish_price(host)
    tick()
    tick()
    run_id = "volume-components-20261222T100100Z"
    _publish_components(host, _items(), run_id=run_id)
    _publish_price_again(host)
    seen = []
    for _ in range(5):
        seen.append(tick())
        if "|items=" in seen[-1][2]:
            break
    assert "|items=" in seen[-1][2] and 0 < len(_lines(root, "normalized")) < 4, seen
    repair = _break_bundle(host, run_id, fault)
    _restart()

    seen = [tick() for _ in range(5)]
    assert any(mark.startswith(PRICE_RUN + "-later") for _, _, mark, _ in seen), seen
    repair()
    seen = [tick() for _ in range(12)]
    assert _stored(root) == _expected("2330") and len(_lines(root, "normalized")) == 4, seen
    assert seen[-1][0] == "completed", seen


_FRONT_RUN = "volume-components-20261222T100100Z"
_TAIL_RUN = "volume-components-20261222T103500Z"


def _publish_tail(host: Path) -> None:
    """A components run after the later price run; status.json keeps naming the price run."""
    bundle, config, reports = _collector_modules()
    policy = config.load_collector_config(config.DEFAULT_POLICY_PATH, env={}).get_source(reports.SOURCE)
    bundle.BundleWriter(host, policies={reports.SOURCE: policy}).write_bundle(
        policy=policy, run_id=_TAIL_RUN, items=_items(),
        started_at="2026-12-22T10:00:00Z", finished_at="2026-12-22T10:35:00Z")
    _host_status(host, last_run_id=PRICE_RUN + "-later", last_run_at="2026-12-22T10:30:00Z")


def _publish_same_price_again(host: Path) -> None:
    """The later run repeats the rows already delivered, so it brings no new price record."""
    bundle, config, reports = _collector_modules()
    policy = config.load_collector_config(config.DEFAULT_POLICY_PATH, env={}).get_source(reports.SOURCE)
    spider, transport, _ = reports.make_spider({})
    fields = ["證券代號", "證券名稱", "成交股數", "開盤價", "最高價", "最低價", "收盤價"]
    table = {"fields": fields, "data": [["2330", "台積電", "23,081,444", "2,145", "2,180", "2,135", "2,145"]]}
    transport.register(spider.build_date_url(reports.DAY),
                       json.dumps({"stat": "OK", "date": "20261222", "tables": [table]}))
    bundle.BundleWriter(host, policies={reports.SOURCE: policy}).write_bundle(
        policy=policy, run_id=PRICE_RUN + "-later", items=spider.collect(dates=(reports.DAY,), fetched_at=PRICE_AT),
        started_at="2026-12-22T10:30:00Z", finished_at="2026-12-22T10:30:00Z", skip_unchanged=False)
    _host_status(host, last_run_id=PRICE_RUN + "-later", last_run_at="2026-12-22T10:30:00Z")


@pytest.mark.parametrize("publish", [_publish_price_again, _publish_same_price_again])
@pytest.mark.parametrize("fault", ["manifest.json", "items.jsonl", "raw", "paused", "timeout"])
@pytest.mark.parametrize("max_records", [1, 500])
@pytest.mark.parametrize("cadence", [0, 600, 1800])
def test_the_price_cursor_reaches_a_proven_price_run_before_an_unproven_tail(
        tmp_path, monkeypatch, cadence, max_records, fault, publish):
    host, root, tick = _runtime_world(tmp_path, monkeypatch, cadence=cadence, max_records=max_records)
    _publish_price(host)
    tick()
    tick()
    publish(host)
    _publish_tail(host)
    if fault == "paused":
        monkeypatch.setenv(ENV, "")
    elif fault == "timeout":
        class _TailTimesOut(LocalDirectoryBundleTransport):
            def read(self, path, **kwargs):
                if _TAIL_RUN in path:
                    raise TimeoutError("tail read timed out")
                return super().read(path, **kwargs)

        monkeypatch.setattr(collector_bundle.CollectorBundleAdapter, "_transport",
                            lambda _self: _TailTimesOut(host))
    else:
        _break_bundle(host, _TAIL_RUN, fault)

    seen = [tick() for _ in range(5)]
    reached = [s for s in seen if s[2] == PRICE_RUN + "-later"]
    assert reached and reached[0][0] == "completed", seen
    assert reached[0][3], seen  # degraded, whether or not the output cap let this pull reach the tail
    assert not any(_TAIL_RUN in mark for _, _, mark, _ in seen), seen
    assert not _stored(root), seen
    assert seen[-1][0] == "failed", seen  # nothing moves any more and the tail is still unproven


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("fault", ["manifest.json", "items.jsonl", "raw"])
@pytest.mark.parametrize("max_records", [1, 500])
def test_a_repaired_bundle_is_recovered_once_while_the_tail_stays_unreadable(
        tmp_path, monkeypatch, max_records, fault, restart):
    host, root, tick = _runtime_world(tmp_path, monkeypatch, cadence=1800, max_records=max_records)
    _publish_price(host)
    tick()
    tick()
    _publish_components(host, _items(), run_id=_FRONT_RUN)
    repair = _break_bundle(host, _FRONT_RUN, fault)
    _publish_price_again(host)
    _publish_tail(host)
    repair_tail = _break_bundle(host, _TAIL_RUN, fault)
    seen = [tick() for _ in range(3)]
    assert any(mark == PRICE_RUN + "-later" for _, _, mark, _ in seen), seen
    assert not _stored(root), seen

    repair()
    if restart:
        _restart()
    seen = []
    for _ in range(8):
        seen.append(tick())
        if restart:
            _restart()  # also between the pages of the recovery
    assert _stored(root) == _expected("2330"), seen
    assert len(_lines(root, "normalized")) == 4, seen
    if fault == "raw":
        # Only a raw file of the tail is gone and every row it lists is now stored from the repaired
        # copy, so it has nothing left to prove: the cursor may pass it, without a receipt for it.
        assert all(mark in {PRICE_RUN + "-later", _TAIL_RUN} for _, _, mark, _ in seen), seen
        assert not any(_TAIL_RUN in str(path) for d in _cache_dirs(root) for path in d.rglob("*boundary*")), seen
    else:
        assert all(mark == PRICE_RUN + "-later" for _, _, mark, _ in seen), seen
        assert all(any("volume_components_unreadable" in r for r in reasons)
                   for status, raw, _, reasons in seen if status == "completed" and not raw), seen

    repair_tail()
    seen = [tick() for _ in range(8)]
    assert seen[-1][0] == "completed" and seen[-1][2] == _TAIL_RUN, seen
    assert _stored(root) == _expected("2330"), seen
    assert len(_lines(root, "normalized")) == 4, seen


@pytest.mark.parametrize("publish", [_publish_price_again, _publish_same_price_again])
@pytest.mark.parametrize("max_records", [1, 500])
@pytest.mark.parametrize("cadence", [0, 600, 1800])
def test_an_intact_tail_is_consumed_and_stored_once(tmp_path, monkeypatch, cadence, max_records, publish):
    """Control for the unproven-tail cases: the same sequence with nothing broken."""
    host, root, tick = _runtime_world(tmp_path, monkeypatch, cadence=cadence, max_records=max_records)
    _publish_price(host)
    tick()
    tick()
    publish(host)
    _publish_tail(host)

    seen = [tick() for _ in range(8)]
    assert seen[-1][0] == "completed" and seen[-1][2] == _TAIL_RUN, seen
    assert _stored(root) == _expected("2330") and len(_lines(root, "normalized")) == 4, seen


@pytest.mark.parametrize("hindrance", ["store_busy", "capacity_full"])
@pytest.mark.parametrize("max_records", [1, 500])
@pytest.mark.parametrize("cadence", [0, 600, 1800])
def test_a_held_store_or_full_capacity_beside_an_unproven_tail_recovers_once(
        tmp_path, monkeypatch, cadence, max_records, hindrance):
    host, root, tick = _runtime_world(tmp_path, monkeypatch, cadence=cadence, max_records=max_records)
    _publish_price(host)
    tick()
    tick()
    _publish_components(host, _items(), run_id=_FRONT_RUN)
    _publish_price_again(host)
    _publish_tail(host)
    _break_bundle(host, _TAIL_RUN, "manifest.json")

    with monkeypatch.context() as patch:
        if hindrance == "capacity_full":
            patch.setattr(collector_bundle, "VOLUME_COMPONENTS_MAX_BYTES", 0)
            seen = [tick() for _ in range(3)]
        else:
            with collector_bundle.lock_volume_components(root):
                seen = [tick() for _ in range(3)]
    assert any(mark == PRICE_RUN + "-later" for _, _, mark, _ in seen), seen
    assert not _stored(root), seen
    assert not any(_TAIL_RUN in mark for _, _, mark, _ in seen), seen

    seen = [tick() for _ in range(8)]
    assert _stored(root) == _expected("2330") and len(_lines(root, "normalized")) == 4, seen
    assert not any(_TAIL_RUN in mark for _, _, mark, _ in seen), seen


@pytest.mark.parametrize("fault", ["manifest.json", "items.jsonl", "raw"])
@pytest.mark.parametrize("max_records", [1, 500])
@pytest.mark.parametrize("cadence", [0, 600, 1800])
def test_a_repaired_bundle_is_recovered_with_no_later_price_run_and_a_broken_tail(
        tmp_path, monkeypatch, cadence, max_records, fault):
    """Both components lie past the cursor, and the earlier one already failed a read."""
    host, root, tick = _runtime_world(tmp_path, monkeypatch, cadence=cadence, max_records=max_records)
    _publish_price(host)
    tick()
    tick()
    _publish_components(host, _items(), run_id=_FRONT_RUN)
    _publish_components(host, _items(), run_id=_TAIL_RUN)
    _host_status(host)
    repair = _break_bundle(host, _FRONT_RUN, fault)
    _break_bundle(host, _TAIL_RUN, "manifest.json")
    seen = [tick() for _ in range(2)]
    assert not _stored(root), seen

    repair()
    seen = [tick() for _ in range(9)]
    assert _stored(root) == _expected("2330") and len(_lines(root, "normalized")) == 4, seen
    assert not any(_TAIL_RUN in str(path) for d in _cache_dirs(root) for path in d.rglob("*boundary*")), seen


@pytest.mark.parametrize("symbol", ["0050", "2330"])
@pytest.mark.parametrize("cadence, max_records", [(1800, 500), (600, 500), (0, 1)])
def test_a_component_row_with_an_unparsable_url_never_holds_the_price_cursor(
        tmp_path, monkeypatch, cadence, max_records, symbol):
    """0050 is off the list here, so its row is only judged by the whole-report check."""
    host, root, tick = _runtime_world(tmp_path, monkeypatch, cadence=cadence, max_records=max_records)
    _publish_price(host)
    tick()
    tick()
    intact = _items()
    bad = [replace(item, url="https://[twse")
           if f"-{symbol}-" in item.item_id and "intraday_odd" in item.item_id else item
           for item in intact]
    assert bad != intact
    _publish_components(host, bad, run_id=_FRONT_RUN)
    _publish_price_again(host)

    seen = [tick() for _ in range(5)]
    assert any(mark == PRICE_RUN + "-later" for _, _, mark, _ in seen), seen
    assert not _stored(root), seen
    assert any("volume_components_unreadable" in r for *_, reasons in seen for r in reasons), seen

    shutil.rmtree(next(p.parent for p in (host / "bundles").rglob("manifest.json") if p.parent.name == _FRONT_RUN))
    _publish_components(host, intact, run_id=_FRONT_RUN)
    _host_status(host, last_run_id=PRICE_RUN + "-later", last_run_at="2026-12-22T10:30:00Z")
    seen = [tick() for _ in range(12)]
    assert _stored(root) == _expected("2330") and len(_lines(root, "normalized")) == 4, seen
    assert seen[-1][0] == "completed", seen


@pytest.mark.parametrize("max_records", [1, 500])
@pytest.mark.parametrize("cadence", [0, 600, 1800])
def test_a_repaired_bundle_is_recovered_behind_a_paused_price_run(tmp_path, monkeypatch, cadence, max_records):
    """A paused later run does not move the cursor, so the held read cannot wait for it."""
    host, root, tick = _runtime_world(tmp_path, monkeypatch, cadence=cadence, max_records=max_records)
    _publish_price(host)
    tick()
    tick()
    _publish_components(host, _items(), run_id=_FRONT_RUN)
    repair = _break_bundle(host, _FRONT_RUN, "manifest.json")
    _publish_price_again(host, status="paused")
    seen = [tick() for _ in range(2)]
    assert not _stored(root), seen

    repair()
    seen = [tick() for _ in range(9)]
    assert _stored(root) == _expected("2330") and len(_lines(root, "normalized")) == 4, seen
    assert not any(mark == PRICE_RUN + "-later" for _, _, mark, _ in seen), seen


@pytest.mark.parametrize("blocker", ["fetch_failed", "no_data_for_date", "nonempty", "paused"])
@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("max_records", [1, 500])
@pytest.mark.parametrize("front_at", ["ahead_of_cursor", "behind_cursor"])
def test_an_unresolved_price_run_never_starves_the_components_before_it(
        tmp_path, monkeypatch, front_at, max_records, restart, blocker):
    """The later price run cannot move the cursor; what lies before it is still read again."""
    bundle, _, reports = _collector_modules()
    host, root, tick = _runtime_world(tmp_path, monkeypatch, cadence=1800, max_records=max_records)
    _publish_price(host)
    tick()
    tick()
    _publish_components(host, _items(), run_id=_FRONT_RUN)
    repair = _break_bundle(host, _FRONT_RUN, "manifest.json")
    later = PRICE_RUN + "-later"
    if front_at == "behind_cursor":
        _publish_price_again(host)
        seen = [tick() for _ in range(2)]
        assert any(mark == later for _, _, mark, _ in seen), seen
        later, at = "run-20261222T104000Z", "2026-12-22T10:40:00Z"
    else:
        at = "2026-12-22T10:30:00Z"
    if blocker == "nonempty":
        _publish_price_again(host, status="partial", run_id=later, at=at)
    else:
        config = _collector_modules()[1]
        policy = config.load_collector_config(config.DEFAULT_POLICY_PATH, env={}).get_source(reports.SOURCE)
        status = "paused" if blocker == "paused" else "partial"
        bundle.BundleWriter(host, policies={reports.SOURCE: policy}).write_bundle(
            policy=policy, run_id=later, items=[], status=status, started_at=at, finished_at=at,
            **({"paused_reason": "robots"} if status == "paused" else {"reason": blocker}))
        _host_status(host, status=status, last_run_id=later, last_run_at=at)
    seen = [tick() for _ in range(3)]
    assert not _stored(root), seen
    assert any("volume_components_unreadable" in r for *_, reasons in seen for r in reasons), seen

    repair()
    if restart:
        _restart()
    seen = [tick() for _ in range(9)]
    assert _stored(root) == _expected("2330") and len(_lines(root, "normalized")) == 4, seen
    assert seen[-1][0] != "completed", seen  # the unresolved price run is still not passed off as done

    _publish_price_again(host, run_id=later, at=at)  # the price run itself is now complete
    seen = [tick() for _ in range(6)]
    assert any(status == "completed" and mark == later for status, _, mark, _ in seen), seen
    assert _stored(root) == _expected("2330") and len(_lines(root, "normalized")) == 4, seen


# ---- only progress the schedule can save holds back a replay, and every held bundle gets a turn ----

_PAUSED_AT = "2026-12-22T10:40:00Z"
_PAUSED_RUN = "run-20261222T104000Z"


def _publish_components_at(host: Path, items, second: str) -> str:
    """A components bundle that finished at 10:35:``second``, between the price runs."""
    bundle, config, reports = _collector_modules()
    policy = config.load_collector_config(config.DEFAULT_POLICY_PATH, env={}).get_source(reports.SOURCE)
    run_id = f"volume-components-20261222T1035{second}Z"
    at = f"2026-12-22T10:35:{second}Z"
    bundle.BundleWriter(host, policies={reports.SOURCE: policy}).write_bundle(
        policy=policy, run_id=run_id, items=items, started_at="2026-12-22T10:00:00Z", finished_at=at)
    return run_id


def _publish_unresolved_price(host: Path, blocker: str) -> None:
    bundle, config, reports = _collector_modules()
    if blocker == "nonempty":
        _publish_price_again(host, status="partial", run_id=_PAUSED_RUN, at=_PAUSED_AT)
        return
    policy = config.load_collector_config(config.DEFAULT_POLICY_PATH, env={}).get_source(reports.SOURCE)
    status = "paused" if blocker == "paused" else "partial"
    bundle.BundleWriter(host, policies={reports.SOURCE: policy}).write_bundle(
        policy=policy, run_id=_PAUSED_RUN, items=[], status=status, started_at=_PAUSED_AT, finished_at=_PAUSED_AT,
        **({"paused_reason": "robots"} if status == "paused" else {"reason": blocker}))
    _host_status(host, status=status, last_run_id=_PAUSED_RUN, last_run_at=_PAUSED_AT)


@pytest.mark.parametrize("blocker", ["paused", "no_data_for_date", "fetch_failed"])
@pytest.mark.parametrize("prefix", ["unlisted", "stored"])
@pytest.mark.parametrize("fault", ["broken", "broken_restart", "list_changed", "capacity"])
@pytest.mark.parametrize("front_at,max_records", [("ahead_of_cursor", 1), ("behind_cursor", 500)])
def test_a_prefix_without_rows_never_holds_back_what_lies_before_it(
        tmp_path, monkeypatch, front_at, max_records, fault, prefix, blocker):
    """The schedule cannot save a cursor on a rowless bundle before an unresolved price run."""
    host, root, tick = _runtime_world(tmp_path, monkeypatch, cadence=1800, max_records=max_records)
    others = [item for item in _items() if item.extra_fields["symbol"] == "0050"]
    _publish_price(host)
    tick()
    tick()
    if prefix == "stored":  # the later bundle republishes rows this store already holds
        monkeypatch.setenv(ENV, "0050.TWSE")
        _publish_components(host, others, run_id="volume-components-20261222T100000Z")
        for _ in range(6):
            tick()
        assert _stored(root) == _expected("0050")
        monkeypatch.setenv(ENV, "2330.TWSE,0050.TWSE")
    before = _stored(root)
    _publish_components(host, [item for item in _items() if item.extra_fields["symbol"] == "2330"], run_id=_FRONT_RUN)
    repair = lambda: None  # noqa: E731
    if fault.startswith("broken"):
        repair = _break_bundle(host, _FRONT_RUN, "manifest.json")
    elif fault == "list_changed":
        monkeypatch.setenv(ENV, "9999.TWSE")
    else:
        limit = collector_bundle.VOLUME_COMPONENTS_MAX_BYTES
        monkeypatch.setattr(collector_bundle, "VOLUME_COMPONENTS_MAX_BYTES", 0)
        repair = lambda: monkeypatch.setattr(collector_bundle, "VOLUME_COMPONENTS_MAX_BYTES", limit)  # noqa: E731
    if front_at == "behind_cursor":
        _publish_price_again(host)
        for _ in range(4):
            tick()
    elif fault == "list_changed":
        pytest.skip("an unlisted bundle is only behind the list change once the cursor passed it")
    _publish_components_at(host, others, "00")
    _publish_unresolved_price(host, blocker)
    seen = [tick() for _ in range(3)]
    assert _stored(root) == before, seen

    repair()
    if fault == "list_changed":
        monkeypatch.setenv(ENV, "2330.TWSE")
    if fault in {"broken_restart", "list_changed"}:
        _restart()
    seen = [tick() for _ in range(9)]
    assert _stored(root) == sorted([*before, *_expected("2330")]), seen
    written = len(_lines(root, "normalized"))
    assert written == len(_stored(root)), seen
    assert seen[-1][0] != "completed", seen
    _publish_price_again(host, run_id=_PAUSED_RUN, at=_PAUSED_AT)
    seen = [tick() for _ in range(6)]
    assert any(status == "completed" and mark == _PAUSED_RUN for status, _, mark, _ in seen), seen
    assert len(_lines(root, "normalized")) == written, seen


def _held_world(tmp_path, monkeypatch, *, count: int, max_records: int, blocker: str):
    """A broken bundle behind the cursor, ``count`` broken ones ahead of it and an unresolved price run."""
    host, root, tick = _runtime_world(tmp_path, monkeypatch, cadence=1800, max_records=max_records)
    items = [item for item in _items() if item.extra_fields["symbol"] == "2330"]
    _publish_price(host)
    tick()
    tick()
    _publish_components(host, items, run_id=_FRONT_RUN)
    repair = _break_bundle(host, _FRONT_RUN, "manifest.json")
    _publish_price_again(host)
    for _ in range(4):
        tick()
    ahead = [_publish_components_at(host, items, f"{index:02d}") for index in range(count)]
    for run_id in ahead:
        _break_bundle(host, run_id, "manifest.json")
    _publish_unresolved_price(host, blocker)
    return host, root, tick, repair, ahead


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("max_records", [1, 500])
@pytest.mark.parametrize("blocker", ["paused", "no_data_for_date", "nonempty"])
@pytest.mark.parametrize("count", [1, 7, 8, 9, 17])
def test_held_and_passed_bundles_share_the_reread_turns(
        tmp_path, monkeypatch, count, blocker, max_records, restart):
    _, root, tick, repair, _ = _held_world(
        tmp_path, monkeypatch, count=count, max_records=max_records, blocker=blocker)
    seen = [tick() for _ in range(2)]
    assert not _stored(root), seen
    repair()
    if restart:
        _restart()
    seen = [tick() for _ in range(12)]
    assert _stored(root) == _expected("2330"), seen
    assert len(_lines(root, "normalized")) == 4, seen


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("slow_count", [1, 2])
@pytest.mark.parametrize("behind_cursor", [True, False])
def test_a_slow_bundle_does_not_keep_the_whole_read_budget(
        tmp_path, monkeypatch, behind_cursor, slow_count, restart):
    """Each slow manifest costs more than the budget; the repaired bundle still gets a pull."""
    if behind_cursor:
        _, root, tick, repair, slow = _held_world(
            tmp_path, monkeypatch, count=slow_count, max_records=500, blocker="paused")
    else:  # the other way round: the slow ones are behind the cursor, the repaired one waits ahead
        host, root, tick = _runtime_world(tmp_path, monkeypatch, cadence=1800, max_records=500)
        items = [item for item in _items() if item.extra_fields["symbol"] == "2330"]
        _publish_price(host)
        tick()
        tick()
        slow = [f"volume-components-20261222T10010{index}Z" for index in range(slow_count)]
        for run_id in slow:
            _publish_components(host, items, run_id=run_id)
            _break_bundle(host, run_id, "manifest.json")
        _publish_price_again(host)
        for _ in range(4):
            tick()
        waiting = _publish_components_at(host, items, "00")
        repair = _break_bundle(host, waiting, "manifest.json")
        _publish_unresolved_price(host, "paused")
    clock = [0.0]
    read = LocalDirectoryBundleTransport.read

    def timed_read(self, path, *, max_bytes):
        if path.endswith("manifest.json") and any(f"/{run_id}/" in path for run_id in slow):
            clock[0] += 31.0
            raise TimeoutError("slow manifest")
        return read(self, path, max_bytes=max_bytes)

    monkeypatch.setattr(collector_bundle.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(LocalDirectoryBundleTransport, "read", timed_read)
    seen = [tick() for _ in range(3)]
    assert not _stored(root), seen
    repair()
    if restart:
        _restart()
    seen = [tick() for _ in range(12)]
    assert _stored(root) == _expected("2330"), seen
    assert len(_lines(root, "normalized")) == 4, seen


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("slow_count", [1, 2, 9])
def test_a_waiting_bundle_takes_turns_with_replays_without_a_price_run_ahead(
        tmp_path, monkeypatch, slow_count, restart):
    host, root, tick = _runtime_world(tmp_path, monkeypatch, cadence=1800, max_records=500)
    items = [item for item in _items() if item.extra_fields["symbol"] == "2330"]
    _publish_price(host)
    tick()
    tick()
    slow = [f"volume-components-20261222T10010{index}Z" for index in range(slow_count)]
    for run_id in slow:
        _publish_components(host, items, run_id=run_id)
        _break_bundle(host, run_id, "manifest.json")
    _publish_price_again(host)
    for _ in range(4):
        tick()
    waiting = _publish_components_at(host, items, "00")
    repair = _break_bundle(host, waiting, "manifest.json")
    clock = [0.0]
    read = LocalDirectoryBundleTransport.read

    def timed_read(self, path, *, max_bytes):
        if path.endswith("manifest.json") and any(f"/{run_id}/" in path for run_id in slow):
            clock[0] += 31.0
            raise TimeoutError("slow manifest")
        return read(self, path, max_bytes=max_bytes)

    monkeypatch.setattr(collector_bundle.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(LocalDirectoryBundleTransport, "read", timed_read)
    seen = [tick() for _ in range(3)]
    assert not _stored(root), seen
    repair()
    if restart:
        _restart()
    seen = [tick() for _ in range(12)]
    assert _stored(root) == _expected("2330"), seen
    assert len(_lines(root, "normalized")) == 4, seen


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize(("passed", "slow"), [(1, False), (7, False), (8, False), (9, False), (1, True)])
def test_every_failed_waiting_bundle_gets_its_turn_among_the_replays(
        tmp_path, monkeypatch, passed, slow, restart):
    host, root, tick = _runtime_world(tmp_path, monkeypatch, cadence=1800, max_records=500)
    items = [item for item in _items() if item.extra_fields["symbol"] == "2330"]
    _publish_price(host)
    tick()
    tick()
    broken = [f"volume-components-20261222T1001{index:02d}Z" for index in range(passed)]
    for run_id in broken:
        _publish_components(host, items, run_id=run_id)
        _break_bundle(host, run_id, "manifest.json")
    _publish_price_again(host)
    for _ in range(4):
        tick()
    waiting = _publish_components_at(host, items, "00")
    repair = _break_bundle(host, waiting, "manifest.json")
    _break_bundle(host, _publish_components_at(host, items, "01"), "manifest.json")
    clock = [0.0]
    repaired_reads: list[str] = []
    read = LocalDirectoryBundleTransport.read

    def timed_read(self, path, *, max_bytes):
        if path.endswith("manifest.json"):
            if f"/{waiting}/" in path:
                repaired_reads.append(path)
            if slow and any(f"/{run_id}/" in path for run_id in broken):
                clock[0] += 31.0
                raise TimeoutError("slow manifest")
        return read(self, path, max_bytes=max_bytes)

    monkeypatch.setattr(collector_bundle.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(LocalDirectoryBundleTransport, "read", timed_read)
    seen = [tick() for _ in range(4)]
    assert not _stored(root), seen
    repair()
    if restart:
        _restart()
    repaired_reads.clear()
    seen = [tick() for _ in range(12)]
    assert repaired_reads, seen
    assert _stored(root) == _expected("2330"), seen
    assert len(_lines(root, "normalized")) == 4, seen


@pytest.mark.parametrize("fault", ["manifest.json", "items.jsonl", "raw"])
@pytest.mark.parametrize("prefix", ["unlisted", "stored"])
@pytest.mark.parametrize("cadence,max_records", [(0, 500), (1800, 500), (1800, 1)])
def test_a_rowless_last_bundle_never_passes_off_the_held_one_as_progress(
        tmp_path, monkeypatch, cadence, max_records, prefix, fault):
    """No price lies ahead, so the schedule cannot save a cursor on a rowless last bundle."""
    host, root, tick = _runtime_world(tmp_path, monkeypatch, cadence=cadence, max_records=max_records)
    by_symbol = {s: [i for i in _items() if i.extra_fields["symbol"] == s] for s in ("2330", "0050")}
    _publish_price(host)
    tick()
    tick()
    if prefix == "stored":  # the last bundle republishes rows this store already holds
        monkeypatch.setenv(ENV, "0050.TWSE")
        _publish_components(host, by_symbol["0050"], run_id="volume-components-20261222T100000Z")
        for _ in range(6):
            tick()
        assert _stored(root) == _expected("0050")
        monkeypatch.setenv(ENV, "2330.TWSE,0050.TWSE")
    before = _stored(root)
    first = _publish_components_at(host, by_symbol["2330"], "01")
    repair = _break_bundle(host, first, fault)
    _publish_components_at(host, by_symbol["0050"], "02")
    seen = [tick() for _ in range(3)]
    assert _stored(root) == before, seen
    assert seen[-1][0] != "completed", seen  # nothing unproven is signed off as empty

    repair()  # no restart and no new price
    seen = [tick() for _ in range(12)]
    assert _stored(root) == sorted([*before, *_expected("2330")]), seen
    assert len(_lines(root, "normalized")) == len(_stored(root)), seen
