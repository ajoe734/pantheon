"""Scheduled volume components: once per trading day, refusals, recovery, caps and index cleanup
(INTRADAY-CLOSE-CAPTURE-ODD-LOT-BASIS-20261225-DEV-6). Offline transport, fixed clock, temporary storage.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
import time
from datetime import datetime, timedelta, timezone
from dataclasses import replace
from itertools import chain, repeat
from pathlib import Path

import pytest

from collector_stack import cli, runner as runner_module
from services.source_ingestion.connectors import collector_bundle
from collector_stack.bundle import BundleWriter, pack_bundles, prune_bundles, verify_bundle_directory
from collector_stack.config import CollectorConfigError
from collector_stack.fetchers import FetchAccessBlockedError, FixtureTransport
from collector_stack.state import CollectorStateError
from collector_stack.runner import (
    VOLUME_COMPONENTS_STATE_KEY as KEY,
    VolumeComponentsBusyError,
    VolumeComponentsCapacityError,
    CLOSE_CAPTURE_SOURCES,
    capture_same_day_close,
    capture_volume_components,
    load_volume_component_symbols,
)

from test_intraday_volume_components import CATEGORIES, DAY, ROWS, SOURCE, component_url, report_payload
from test_intraday_volume_components_run import SYMBOLS, bundle_dirs, make_runner, run, transport_with
from test_spiders_and_pollers import _transport as price_transport

RUN_ID = f"volume-components-{DAY}"
OK = {"captured", "already_captured"}


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)


@pytest.fixture
def frozen_clock(monkeypatch):
    """No time passes inside a run, so a refusal is dated exactly at its tick."""
    monkeypatch.setattr(time, "monotonic", lambda: 0.0)


def at(clock: str, day: str = DAY) -> datetime:
    """A Taipei wall clock time."""
    return datetime.fromisoformat(f"{day}T{clock}:00+08:00").astimezone(timezone.utc)


def list_symbols(host: Path, text: str = "2330.TWSE,0050.TWSE") -> None:
    (host / "state").mkdir(parents=True, exist_ok=True)
    (host / "state" / "volume-component-symbols.txt").write_text(text, encoding="utf-8")


def setup(tmp_path: Path, hasher, transport=None, symbols: str | None = "2330.TWSE,0050.TWSE"):
    host = tmp_path / "host"
    if symbols is not None:
        list_symbols(host, symbols)
    transport = transport or transport_with()
    return host, transport, make_runner(host, transport, hasher)


def capture(runner, clock: str, day: str = DAY) -> str:
    return capture_volume_components(runner, now=at(clock, day)).sources.get(KEY, "")


def status(host: Path) -> dict:
    return json.loads((host / "status.json").read_text())["close_capture"][KEY]


def index(host: Path) -> list[str]:
    return [e["run_id"] for e in json.loads((host / "bundles" / "index.json").read_text())["bundles"]]


def test_one_successful_publish_per_day_across_ticks_and_restarts(tmp_path, test_hasher):
    host, transport, runner = setup(tmp_path, test_hasher)
    assert capture(runner, "18:00") == "captured"
    assert [c["url"] for c in transport.calls] == [component_url(c) for c in CATEGORIES]
    (bundle,) = bundle_dirs(host)
    assert bundle.name == RUN_ID and index(host) == [RUN_ID]

    again = make_runner(host, transport, test_hasher)  # a restarted process
    assert [capture(again, clock) for clock in ("18:20", "23:00")] == ["already_captured"] * 2
    assert len(transport.calls) == 4 and bundle_dirs(host) == [bundle]
    assert status(host)["state"] == "captured"


@pytest.mark.parametrize("clock, day, state", [
    ("17:59", DAY, "outside_window"),  # block trading runs to 17:00
    ("23:05", DAY, "outside_window"),
    ("18:00", "2026-12-26", "not_trading_day"),  # Saturday
    ("18:00", "2026-12-25", "not_trading_day"),  # exchange holiday
])
def test_outside_the_window_and_on_closed_days_nothing_happens(tmp_path, test_hasher, clock, day, state):
    host, transport, runner = setup(tmp_path, test_hasher)
    result = capture_volume_components(runner, now=at(clock, day))
    assert (result.state, result.sources, result.retry_needed) == (state, {}, False)
    assert transport.calls == [] and not (host / "status.json").exists()


@pytest.mark.parametrize("text, outcome", [
    (None, "not_configured"),
    ("  \n", "not_configured"),
    ("2330,not-a-code", "failed:invalid_symbol_list"),
    ("2330 " * 4000, "failed:invalid_symbol_list"),  # over the file size cap
])
def test_without_a_usable_list_nothing_is_requested(tmp_path, test_hasher, text, outcome):
    host, transport, runner = setup(tmp_path, test_hasher, symbols=text)
    assert capture(runner, "18:00") == outcome
    assert transport.calls == [] and bundle_dirs(host) == []
    assert status(host)["attempt_count"] == 0


def test_the_list_is_deduplicated_and_capped_at_200(tmp_path, test_hasher):
    codes = [str(1000 + n) for n in range(250)]
    list_symbols(tmp_path, ",".join(["2330.TWSE", "2330", *codes]))
    symbols, problem = load_volume_component_symbols(tmp_path)
    assert problem is None and symbols == ["2330", *codes[:198]]  # both spellings of 2330 take a place

    transport = transport_with()
    runner = make_runner(tmp_path / "host", transport, test_hasher)
    with pytest.raises(CollectorConfigError, match="at most 200"):
        run(runner, codes[:201])
    assert transport.calls == []


@pytest.mark.parametrize("http_status, headers", [(403, {}), (429, {"Retry-After": "259200"})])
def test_a_refusal_is_not_retried_that_day_and_leaves_price_state_alone(tmp_path, test_hasher, http_status, headers):
    transport = transport_with()
    transport.register(component_url("intraday_odd"), "denied", http_status=http_status, headers=headers)
    host, _, runner = setup(tmp_path, test_hasher, transport)
    before = runner.state_store.get_source_state(SOURCE).to_dict()

    assert capture(runner, "18:00") == "gave_up"
    assert [capture(runner, clock) for clock in ("18:20", "23:00")] == ["gave_up"] * 2
    assert len(transport.calls) == 1 and bundle_dirs(host) == []
    assert runner.state_store.get_source_state(SOURCE).to_dict() == before
    assert SOURCE not in json.loads((host / "status.json").read_text()).get("sources", {})

    blocked = runner.state_store.get_source_state(KEY, now=at("23:00"))
    if http_status == 429:  # paused until the provider's Retry-After, manual runs included
        assert blocked.paused and blocked.retry_at.startswith("2026-12-25T10:00")
        assert capture(runner, "18:00", "2026-12-23") == "failed:SourcePausedError"
        with pytest.raises(runner_module.SourcePausedError):
            run(runner)
        assert len(transport.calls) == 1
    else:  # one refusal does not pause; the two day case is below
        assert not blocked.paused


def test_two_days_of_refusals_pause_the_components_only(tmp_path, test_hasher):
    transport = transport_with()
    for day in (DAY, "2026-12-23"):
        transport.register(component_url("intraday_odd", day), "denied", http_status=403)
    host, _, runner = setup(tmp_path, test_hasher, transport)
    assert capture(runner, "18:00") == capture(runner, "18:00", "2026-12-23") == "gave_up"
    assert capture(runner, "18:00", "2026-12-24") == "failed:SourcePausedError"
    assert len(transport.calls) == 2
    assert not runner.state_store.get_source_state(SOURCE).paused


def test_partial_failure_publishes_nothing_and_a_later_tick_succeeds(tmp_path, test_hasher):
    stale = {c: report_payload(c) for c in CATEGORIES}
    stale["block"]["date"] = "20261221"  # the last report is not published yet
    host, transport, runner = setup(tmp_path, test_hasher, transport_with(stale))
    assert capture(runner, "18:00") == "failed:TwseVolumeComponentParseError"
    assert bundle_dirs(host) == [] and status(host)["state"] == "retrying"
    assert capture(runner, "18:05") == "retry:cooldown"  # same 20 minute slot
    assert len(transport.calls) == 4

    transport.register(component_url("block"), json.dumps(report_payload("block"), ensure_ascii=False))
    assert capture(runner, "18:20") == "captured"
    assert len(bundle_dirs(host)) == 1 and status(host)["attempt_count"] == 2


def test_requests_stop_at_the_daily_attempt_cap(tmp_path, test_hasher):
    host, transport, runner = setup(tmp_path, test_hasher, symbols="9999")  # reports hold no listed row
    clocks = [f"{hour}:{minute}" for hour in (18, 19, 20) for minute in ("00", "20", "40")]
    outcomes = [capture(runner, clock) for clock in clocks]
    assert outcomes[:6] == ["failed:VolumeComponentsEmptyError"] * 6
    assert outcomes[6:] == ["gave_up"] * 3
    assert len(transport.calls) == 24 and bundle_dirs(host) == []


@pytest.mark.parametrize("stop_at", ["index", "manifest"])
def test_an_interrupted_publish_is_finished_after_restart(tmp_path, test_hasher, monkeypatch, stop_at):
    host, transport, runner = setup(tmp_path, test_hasher)

    class Killed(BaseException):
        pass

    def die(*_args, **_kwargs):
        raise Killed

    with monkeypatch.context() as patch:
        if stop_at == "index":
            patch.setattr(BundleWriter, "_update_index", die)
        else:
            patch.setattr("collector_stack.bundle._atomic_write_json", die)
        with pytest.raises(Killed):
            capture(runner, "18:00")

    again = make_runner(host, transport, test_hasher)
    assert capture(again, "18:20") == "captured"
    (bundle,) = bundle_dirs(host)
    verify_bundle_directory(bundle)
    assert index(host) == [RUN_ID]
    # A published bundle is reused without a request; an unpublished directory is fetched again.
    assert len(transport.calls) == (4 if stop_at == "index" else 8)


def test_a_damaged_published_bundle_is_reported_and_kept(tmp_path, test_hasher):
    host, transport, runner = setup(tmp_path, test_hasher)
    assert capture(runner, "18:00") == "captured"
    (bundle,) = bundle_dirs(host)
    next((bundle / "raw").iterdir()).write_bytes(b"tampered")
    (host / "state" / "same-day-close" / "volume-components.json").unlink()

    assert capture(runner, "18:20") == "failed:BundleIntegrityError"
    assert bundle.is_dir() and len(transport.calls) == 4


def test_concurrent_runs_publish_once(tmp_path, test_hasher):
    started, release = threading.Event(), threading.Event()
    transport = transport_with()
    first_url = component_url("intraday_odd")
    response = transport._routes[first_url]

    def slow(_url):
        started.set()
        assert release.wait(10)
        return response

    transport.register(first_url, slow)
    host, _, runner = setup(tmp_path, test_hasher, transport)
    results: list[str] = []
    thread = threading.Thread(target=lambda: results.append(capture(runner, "18:00")))
    thread.start()
    assert started.wait(10)
    other = make_runner(host, transport_with(), test_hasher)
    assert capture(other, "18:00") == "retry:busy"
    with pytest.raises(VolumeComponentsBusyError):
        run(other)
    release.set()
    thread.join(10)
    assert results == ["captured"] and len(bundle_dirs(host)) == 1


def test_price_and_components_publishes_do_not_overwrite_each_others_index_entries(tmp_path, test_hasher):
    host = tmp_path / "host"
    writers = [make_runner(host, FixtureTransport(), test_hasher) for _ in range(4)]

    def publish(number: int):
        for n in range(15):
            writers[number].bundle_writer._update_index(
                source_id=SOURCE, date_str=DAY, run_id=f"run-{number}-{n}", finished_at=f"{DAY}T10:00:00Z",
                status="complete", bundle_sha256="0" * 64)

    (host / "bundles").mkdir(parents=True)
    threads = [threading.Thread(target=publish, args=(n,)) for n in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(index(host)) == 60


@pytest.mark.parametrize("limit, value", [
    ("VOLUME_COMPONENTS_MAX_BUNDLES", 1),
    ("VOLUME_COMPONENTS_MAX_BYTES", 1),
])
def test_a_full_store_refuses_before_any_request_and_deletes_nothing(tmp_path, test_hasher, monkeypatch,
                                                                     limit, value):
    host, transport, runner = setup(tmp_path, test_hasher)
    assert capture(runner, "18:00") == "captured"
    kept = sorted(p for p in (host / "bundles").rglob("*") if p.is_file())
    monkeypatch.setattr(runner_module, limit, value)

    assert capture(runner, "18:00", "2026-12-23") == "failed:VolumeComponentsCapacityError"
    assert len(transport.calls) == 4
    assert [p for p in kept if p.name != "index.json" and not p.exists()] == []


@pytest.mark.parametrize("limit", ["VOLUME_COMPONENTS_MAX_BYTES", "VOLUME_COMPONENTS_MAX_BYTES_PER_DATE"])
def test_an_oversized_bundle_is_not_written(tmp_path, test_hasher, monkeypatch, limit):
    monkeypatch.setattr(runner_module, limit, 1000)
    host, _, runner = setup(tmp_path, test_hasher)
    with pytest.raises(VolumeComponentsCapacityError, match="incoming="):
        run(runner, SYMBOLS)
    assert bundle_dirs(host) == []


def test_prune_keeps_unpacked_and_unexpired_bundles_and_drops_only_their_index_entries(tmp_path, test_hasher):
    host, _, runner = setup(tmp_path, test_hasher)
    assert capture(runner, "18:00") == "captured"
    (bundle,) = bundle_dirs(host)
    runner.bundle_writer._update_index(source_id=SOURCE, date_str="2000-01-01", run_id="close-old",
                                       finished_at="2000-01-01T00:00:00Z", status="complete",
                                       bundle_sha256="0" * 64)

    def prune(days: int):
        return prune_bundles(host, archive_sources=(SOURCE,), now=at("18:00") + timedelta(days=days))

    assert prune(800).unpacked_retained == [bundle] and bundle.is_dir()  # never sealed: kept
    pack_bundles(host, sources=(SOURCE,), min_age_days=30, max_bundles=5, max_seconds=60,
                 now=at("18:00") + timedelta(days=31))
    assert prune(729).removed == [] and index(host) == ["close-old", RUN_ID]
    assert prune(731).removed == [bundle]
    assert index(host) == ["close-old"]  # entries of other runs are untouched


def test_prune_finishes_the_index_after_an_interruption(tmp_path, test_hasher):
    host, _, runner = setup(tmp_path, test_hasher)
    assert capture(runner, "18:00") == "captured"
    shutil.rmtree(bundle_dirs(host)[0])  # removed, then stopped before the index step
    prune_bundles(host, archive_sources=(SOURCE,), now=at("18:00"))
    assert index(host) == []


def test_a_publish_after_an_interrupted_prune_keeps_the_index_within_the_cap(tmp_path, test_hasher, monkeypatch):
    monkeypatch.setattr(runner_module, "VOLUME_COMPONENTS_MAX_BUNDLES", 1)
    host, _, runner = setup(tmp_path, test_hasher)
    assert capture(runner, "18:00") == "captured"
    runner.bundle_writer._update_index(source_id=SOURCE, date_str="2000-01-01", run_id="close-old",
                                       finished_at="2000-01-01T00:00:00Z", status="complete",
                                       bundle_sha256="0" * 64)
    shutil.rmtree(bundle_dirs(host)[0])  # pruned, then stopped before the index step

    run(runner, SYMBOLS, run_id=f"{RUN_ID}-manual")

    assert [p.name for p in bundle_dirs(host)] == [f"{RUN_ID}-manual"]
    assert index(host) == ["close-old", f"{RUN_ID}-manual"]


def test_capture_close_cli_runs_the_same_step(tmp_path, monkeypatch, capsys):
    salt = tmp_path / "salt"
    salt.write_bytes(b"host-local-test-salt-9f8e7d6c5b4a3210-never-committed")
    host = tmp_path / "host"
    list_symbols(host)
    transport = transport_with()
    monkeypatch.setattr(runner_module, "LiveScraplingTransport", lambda: transport)
    cli.main(["--root-dir", str(host), "--salt-file", str(salt), "capture-close",
              "--now", at("18:00").isoformat()])
    report = json.loads(capsys.readouterr().out)
    assert report["volume_components"]["sources"] == {KEY: "captured"}
    assert [c["url"] for c in transport.calls][-4:] == [component_url(c) for c in CATEGORIES]
    assert [p.name for p in bundle_dirs(host) if p.name.startswith("volume-")] == [RUN_ID]


def test_a_second_tick_cannot_start_between_recovery_and_publish(tmp_path, test_hasher, monkeypatch):
    host, transport, runner = setup(tmp_path, test_hasher)
    other = make_runner(host, transport, test_hasher)
    recover, seen = runner_module._recover_volume_bundle, []

    def interleaved(*args):
        found = recover(*args)
        if not seen:
            seen.append("")
            seen[0] = capture(other, "18:00")
        return found

    monkeypatch.setattr(runner_module, "_recover_volume_bundle", interleaved)
    assert capture(runner, "18:00") == "captured"
    assert seen == ["retry:busy"] and len(transport.calls) == 4 and status(host)["attempt_count"] == 1


@pytest.mark.parametrize("damage", ["items_missing", "row_changed", "row_dropped"])
def test_recovery_checks_every_row_and_keeps_the_damaged_bundle(tmp_path, test_hasher, damage):
    host, transport, runner = setup(tmp_path, test_hasher)
    assert capture(runner, "18:00") == "captured"
    (bundle,) = bundle_dirs(host)
    items = bundle / "items.jsonl"
    lines = items.read_text().splitlines()
    if damage == "items_missing":
        items.unlink()
    elif damage == "row_changed":
        items.write_text("\n".join([json.dumps({**json.loads(lines[0]), "volume": 1}), *lines[1:]]))
    else:
        items.write_text("\n".join(lines[1:]))
    (host / "state" / "same-day-close" / "volume-components.json").unlink()

    assert capture(runner, "18:20") == "failed:BundleIntegrityError"
    assert (bundle / "manifest.json").is_file() and len(transport.calls) == 4


def test_a_manual_run_cannot_take_the_daily_run_id(tmp_path, test_hasher):
    host, transport, runner = setup(tmp_path, test_hasher)
    with pytest.raises(CollectorConfigError, match="reserved"):
        run(runner, run_id=RUN_ID)
    assert transport.calls == [] and bundle_dirs(host) == []


@pytest.mark.usefixtures("frozen_clock")
def test_ticks_while_paused_use_no_attempt_and_the_day_still_publishes(tmp_path, test_hasher):
    transport = transport_with()
    ok = transport._routes[component_url("intraday_odd", "2026-12-23")] if component_url(
        "intraday_odd", "2026-12-23") in transport._routes else None
    assert ok is None
    for category in CATEGORIES:
        payload = report_payload(category, day="2026-12-23")
        transport.register(component_url(category, "2026-12-23"), json.dumps(payload, ensure_ascii=False))
    transport.register(component_url("intraday_odd"), "slow down", http_status=429,
                       headers={"Retry-After": "86400"})
    host, _, runner = setup(tmp_path, test_hasher, transport)
    assert capture(runner, "20:00") == "gave_up"
    ticks = [f"{hour}:{minute}" for hour in (18, 19) for minute in ("00", "20", "40")]
    assert {capture(runner, clock, "2026-12-23") for clock in ticks} == {"failed:SourcePausedError"}
    assert status(host)["attempt_count"] == 0
    assert capture(runner, "20:00", "2026-12-23") == "captured"


@pytest.mark.parametrize("http_status", [403, 429])
def test_a_manual_refusal_stops_the_scheduled_run(tmp_path, test_hasher, http_status):
    transport = transport_with()
    transport.register(component_url("intraday_odd"), "denied", http_status=http_status)
    host, _, runner = setup(tmp_path, test_hasher, transport)
    with pytest.raises(FetchAccessBlockedError):
        runner.run_volume_components(
            run_id="volume-components-manual", dates=[DAY], symbols_filter=SYMBOLS,
            started_at=at("18:00"), finished_at=at("18:00"))
    assert capture(runner, "18:20") == "failed:SourcePausedError"
    assert len(transport.calls) == 1 and status(host)["attempt_count"] == 0
    assert not runner.state_store.get_source_state(SOURCE).paused


def test_stored_bytes_count_every_copy_and_a_run_id_is_never_overwritten(tmp_path, test_hasher, monkeypatch):
    host, transport, runner = setup(tmp_path, test_hasher)
    run(runner, run_id="volume-components-manual")
    (bundle,) = bundle_dirs(host)
    with pytest.raises(CollectorConfigError, match="not overwritten"):
        runner.run_volume_components(run_id="volume-components-manual", dates=[DAY], symbols_filter=SYMBOLS,
                                     started_at=at("18:00", "2026-12-23"), finished_at=at("18:00", "2026-12-23"))
    bundle.rename(bundle.with_name(f".pruning-{bundle.name}"))  # a prune stopped halfway
    monkeypatch.setattr(runner_module, "VOLUME_COMPONENTS_MAX_BUNDLES", 1)
    with pytest.raises(VolumeComponentsCapacityError, match="bundles=1/1"):
        run(runner, run_id="volume-components-next")
    assert len(transport.calls) == 4


def test_multiday_per_date_byte_cap_and_pack_peak_are_enforced(tmp_path, test_hasher, monkeypatch):
    transport = transport_with()
    day2 = "2026-12-23"
    for category in CATEGORIES:
        # Keep day 2 valid with a single row so total < 2 * per_date_cap while day 1 > per_date_cap.
        payload = report_payload(category, rows=[ROWS[category][0]], day=day2)
        transport.register(component_url(category, day2), json.dumps(payload, ensure_ascii=False))
    host, _, runner = setup(tmp_path, test_hasher, transport)

    def estimate_for(items):
        per_date: dict[str, int] = {}
        for item in items:
            d = str(item.extra_fields.get("trade_date"))
            row_b = len(json.dumps(item.to_jsonl_dict(), sort_keys=True, ensure_ascii=False).encode("utf-8")) + 1
            man_b = len(item.item_id.encode("utf-8")) + len(item.url.encode("utf-8")) + 360
            per_date[d] = per_date.get(d, 0) + len(item.raw_bytes) + row_b + man_b
        return per_date

    # Measure day 1 and day 2 sizes without writing (use the same utc_iso format as run_volume_components).
    policy = runner.config.get_source(SOURCE)
    sample = runner.build_collector(policy).collect_volume_components(
        dates=[DAY, day2], symbols_filter=SYMBOLS, fetched_at=runner_module.utc_iso(at("18:00")))
    per_date = estimate_for(sample)
    assert per_date[DAY] > per_date[day2]
    # Set per-date cap between day 1 size and total size.
    per_date_cap = per_date[DAY] - 1
    assert sum(per_date.values()) < 2 * per_date_cap
    monkeypatch.setattr(runner_module, "VOLUME_COMPONENTS_MAX_BYTES_PER_DATE", per_date_cap)
    with pytest.raises(VolumeComponentsCapacityError, match="incoming="):
        runner.run_volume_components(run_id="volume-components-two-day", dates=[DAY, day2],
                                     symbols_filter=SYMBOLS, started_at=at("18:00"), finished_at=at("18:00"))
    assert bundle_dirs(host) == []

    # Packing peak: pre-fetch (used + largest) fits and used + incoming fits,
    # but used + incoming + max(largest, incoming) overflows.
    monkeypatch.setattr(runner_module, "VOLUME_COMPONENTS_MAX_BYTES_PER_DATE", 4 * 1024 * 1024)
    monkeypatch.setattr(runner_module, "VOLUME_COMPONENTS_MAX_BYTES", 10 * 1024 * 1024)
    run(runner, run_id="volume-components-first")
    _, used, largest = runner_module._volume_components_usage(host)
    day1_incoming = per_date[DAY] + 1024
    assert day1_incoming >= used > 0 and largest > 0
    monkeypatch.setattr(runner_module, "VOLUME_COMPONENTS_MAX_BYTES", used + max(largest, day1_incoming) + 100)
    with pytest.raises(VolumeComponentsCapacityError, match="incoming="):
        runner.run_volume_components(run_id="volume-components-second", dates=[DAY],
                                     symbols_filter=SYMBOLS, started_at=at("18:20"), finished_at=at("18:20"))
    assert [p.name for p in bundle_dirs(host)] == ["volume-components-first"]


@pytest.mark.usefixtures("frozen_clock")
def test_manual_429_retry_after_pauses_scheduled_ticks_until_expiry(tmp_path, test_hasher):
    transport = transport_with()
    day2 = "2026-12-23"
    for category in CATEGORIES:
        payload = report_payload(category, day=day2)
        transport.register(component_url(category, day2), json.dumps(payload, ensure_ascii=False))
    transport.register(component_url("intraday_odd"), "slow down", http_status=429,
                       headers={"Retry-After": "86400"})
    host, _, runner = setup(tmp_path, test_hasher, transport)
    with pytest.raises(FetchAccessBlockedError):
        runner.run_volume_components(
            run_id="volume-components-manual", dates=[DAY], symbols_filter=SYMBOLS,
            started_at=at("20:00"), finished_at=at("20:00"))
    ticks = [f"{hour}:{minute}" for hour in (18, 19) for minute in ("00", "20", "40")]
    assert {capture(runner, clock, day2) for clock in ticks} == {"failed:SourcePausedError"}
    assert status(host)["attempt_count"] == 0 and len(transport.calls) == 1
    assert capture(runner, "20:00", day2) == "captured"
    assert len(transport.calls) == 5


def test_a_published_bundle_without_its_manifest_is_kept_as_evidence(tmp_path, test_hasher):
    host, _, runner = setup(tmp_path, test_hasher)
    assert capture(runner, "18:00") == "captured"
    (bundle,) = bundle_dirs(host)
    (bundle / "manifest.json").unlink()

    pruned = prune_bundles(host, archive_sources=(SOURCE,), now=at("18:00"))
    assert (pruned.removed, pruned.damaged, index(host)) == ([], [bundle], [RUN_ID])
    run(runner, run_id="volume-components-next")  # sweeps unpublished directories only
    assert list((bundle / "raw").iterdir()) and RUN_ID in index(host)


def test_recovery_does_not_clear_a_newer_refusal_and_counts_from_its_arrival(tmp_path, test_hasher, monkeypatch):
    transport = transport_with()
    host, _, runner = setup(tmp_path, test_hasher, transport)
    with monkeypatch.context() as patch:
        patch.setattr(BundleWriter, "_update_index", _index_fails)
        assert capture(runner, "18:00") == "failed:OSError"
    transport.register(component_url("intraday_odd"), "slow down", http_status=429,
                       headers={"Retry-After": "259200"})
    with monkeypatch.context() as patch:
        patch.setattr(runner_module.time, "monotonic", chain([100.0], repeat(130.0)).__next__)
        with pytest.raises(FetchAccessBlockedError):
            runner.run_volume_components(run_id="volume-components-manual", dates=[DAY], symbols_filter=SYMBOLS,
                                         started_at=at("18:05"), finished_at=at("18:05"))
    refused = runner.state_store.get_source_state(KEY, now=at("18:06")).to_dict()
    assert refused["retry_at"] == "2026-12-25T10:05:30Z"

    assert capture(runner, "18:20") == "captured" and index(host) == [RUN_ID]
    assert runner.state_store.get_source_state(KEY, now=at("18:21")).to_dict() == refused


def _index_fails(*_args, **_kwargs):
    raise OSError("index not writable")


def test_the_last_attempt_is_recovered_without_a_request(tmp_path, test_hasher, monkeypatch):
    host, transport, runner = setup(tmp_path, test_hasher, symbols="9999")
    for clock in ("18:00", "18:20", "18:40", "19:00", "19:20"):
        assert capture(runner, clock) == "failed:VolumeComponentsEmptyError"
    list_symbols(host)
    with monkeypatch.context() as patch:
        patch.setattr(BundleWriter, "_update_index", _index_fails)
        assert capture(runner, "19:40") == "failed:OSError"
    assert status(host)["state"] == "gave_up"

    assert capture(make_runner(host, transport, test_hasher), "20:00") == "captured"
    assert len(transport.calls) == 24 and index(host) == [RUN_ID]


def test_a_publish_cut_off_on_the_last_tick_is_indexed_the_next_day(tmp_path, test_hasher, monkeypatch):
    host, transport, runner = setup(tmp_path, test_hasher)
    with monkeypatch.context() as patch:
        patch.setattr(BundleWriter, "_update_index", _index_fails)
        assert capture(runner, "23:00") == "failed:OSError"

    capture(runner, "18:00", "2026-12-23")  # that day's reports are not registered; only recovery matters
    assert index(host) == [RUN_ID]


def test_one_trade_date_has_one_byte_cap_across_runs(tmp_path, test_hasher, monkeypatch):
    # Fits one 8-item bundle plus its worst-case .raw.zip.partial peak (~27 KB), refuses a second (~36 KB).
    monkeypatch.setattr(runner_module, "VOLUME_COMPONENTS_MAX_BYTES_PER_DATE", 28000)
    host, transport, runner = setup(tmp_path, test_hasher)
    for n in range(7):
        try:
            run(runner, run_id=f"volume-components-manual-{n}")
        except VolumeComponentsCapacityError:
            pass
    capture(runner, "18:00")
    stored = sum(p.stat().st_size for bundle in bundle_dirs(host) for p in bundle.rglob("*") if p.is_file())
    # A rerun learns its size only after fetching; the shared request cap bounds those fetches.
    assert len(bundle_dirs(host)) == 1 and stored <= 28000 and len(transport.calls) == 24


def test_manual_and_scheduled_runs_share_one_daily_request_cap(tmp_path, test_hasher):
    host, transport, runner = setup(tmp_path, test_hasher)

    def manual(n: int) -> None:
        runner.run_volume_components(run_id=f"volume-components-manual-{n}", dates=[DAY], symbols_filter=SYMBOLS,
                                     started_at=at("17:00"), finished_at=at("17:00"))

    for n in range(6):
        manual(n)
    with pytest.raises(VolumeComponentsCapacityError, match="request cap"):
        manual(6)
    assert capture(runner, "18:00") == "failed:VolumeComponentsCapacityError"
    assert len(transport.calls) == 24 and status(host)["attempt_count"] == 0
    quota = json.loads((host / "state" / "collector-state.json").read_text())["quotas"][KEY]
    assert quota == {DAY: 24}


@pytest.mark.parametrize("lost", [("index",), ("manifest",), ("index", "manifest")])
def test_a_published_day_that_lost_files_is_never_removed(tmp_path, test_hasher, lost):
    host, _, runner = setup(tmp_path, test_hasher)
    assert capture(runner, "18:00") == "captured"
    (bundle,) = bundle_dirs(host)
    if "manifest" in lost:
        (bundle / "manifest.json").unlink()
    if "index" in lost:
        (host / "bundles" / "index.json").unlink()
    run(runner, run_id="volume-components-manual")
    assert list((bundle / "raw").iterdir())


def test_only_a_directory_proven_unpublished_is_removed(tmp_path, test_hasher):
    host, _, runner = setup(tmp_path, test_hasher)
    source = host / "bundles" / SOURCE / DAY
    stopped, unknown = source / "volume-components-stopped", source / "volume-components-unknown"
    for directory in (stopped, unknown):
        (directory / "raw").mkdir(parents=True)
    (stopped / ".publishing").touch()
    run(runner, run_id="volume-components-manual")
    assert not stopped.exists() and unknown.exists()
    assert not list(source.glob("volume-components-manual/.publishing"))


@pytest.mark.parametrize("archived", [False, True])
def test_prune_removes_only_expired_packed_and_verifiable_components(tmp_path, test_hasher, archived):
    host, _, runner = setup(tmp_path, test_hasher)
    for run_id in ("volume-components-good", "volume-components-torn", "volume-components-loose"):
        run(runner, run_id=run_id)
    good, loose, torn = bundle_dirs(host)
    pack_bundles(host, sources=[SOURCE], min_age_days=0, max_bundles=10, max_seconds=60,
                 now=at("18:00", "2027-02-01"))
    for bundle in (loose,):  # as if never packed
        shutil.rmtree(bundle)
    run(runner, run_id="volume-components-loose")
    (torn / "raw.zip").write_bytes(b"damaged")
    other = good.parent / "close-run"
    other.mkdir()
    sources = (SOURCE,) if archived else ()

    prune_bundles(host, max_age_days=90, archive_sources=sources, now=at("18:00", "2027-04-01"))
    assert good.exists() and torn.exists() and loose.exists()
    assert other.exists() is archived  # other runs keep their own rule

    result = prune_bundles(host, max_age_days=90, archive_sources=sources, now=at("18:00", "2029-01-02"))
    assert not good.exists() and torn.exists() and loose.exists()
    assert torn in result.damaged


def _stored_bytes(*bundles: Path) -> int:
    return sum(p.stat().st_size for bundle in bundles for p in bundle.rglob("*") if p.is_file())


def test_a_two_date_bundle_is_charged_to_each_date_at_least_its_real_bytes(tmp_path, test_hasher):
    host, _, runner = setup(tmp_path, test_hasher, _two_day_transport())
    runner.run_volume_components(
        run_id="volume-components-two", dates=[DAY, "2026-12-23"], symbols_filter=SYMBOLS,
        started_at=at("18:00", "2026-12-23"), finished_at=at("18:00", "2026-12-23"))
    (bundle,) = bundle_dirs(host)
    items = json.loads((bundle / "manifest.json").read_text())["items"]
    raw = {day: sum((bundle / i["raw_path"]).stat().st_size for i in items if day in i["item_id"])
           for day in (DAY, "2026-12-23")}
    shared = _stored_bytes(bundle) - sum(raw.values())
    assert runner_module._volume_components_date_bytes(host) == {day: size + shared for day, size in raw.items()}


def test_a_refusal_late_in_a_tick_waits_the_full_retry_after_from_its_arrival(tmp_path, test_hasher, monkeypatch):
    transport = transport_with()
    transport.register(component_url("intraday_odd"), "slow down", http_status=429,
                       headers={"Retry-After": "86400"})
    host, _, runner = setup(tmp_path, test_hasher, transport)
    elapsed = [500.0]
    monkeypatch.setattr(runner_module.time, "monotonic", lambda: elapsed[0])
    scan = runner_module._volume_components_usage

    def slow_scan(root):
        elapsed[0] += 120.0  # price, suspension and capacity work before the request
        return scan(root)

    monkeypatch.setattr(runner_module, "_volume_components_usage", slow_scan)
    assert capture(runner, "18:00") == "gave_up"
    state = runner.state_store.get_source_state(KEY, now=at("18:03"))
    assert state.retry_at == "2026-12-23T10:02:00Z"


def test_two_date_runs_never_put_more_than_the_date_cap_on_one_date(tmp_path, test_hasher):
    transport = transport_with()
    day2 = "2026-12-23"
    transport.register(component_url("block"), json.dumps(
        report_payload("block", rows=ROWS["block"] * 2100), ensure_ascii=False))
    for category in CATEGORIES:
        transport.register(component_url(category, day2), json.dumps(
            report_payload(category, day=day2), ensure_ascii=False))
    host, _, runner = setup(tmp_path, test_hasher, transport)
    refused = 0
    for n in range(3):
        try:
            runner.run_volume_components(run_id=f"volume-components-{n}", dates=[DAY, day2],
                                         symbols_filter=SYMBOLS, started_at=at("18:00"), finished_at=at("18:00"))
        except VolumeComponentsCapacityError:
            refused += 1
    first_day = sum(item["bytes"] for bundle in bundle_dirs(host)
                    for item in json.loads((bundle / "manifest.json").read_text())["items"] if DAY in item["item_id"])
    assert refused and first_day <= runner_module.VOLUME_COMPONENTS_MAX_BYTES_PER_DATE


def _lose_row(path):
    path.write_bytes(b"".join(path.read_bytes().splitlines(keepends=True)[1:]))


def _change_row(path):
    rows = [json.loads(line) for line in path.read_bytes().splitlines()]
    rows[0]["volume"] += 1
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


@pytest.mark.parametrize("damage", [
    lambda path: path.unlink(), _lose_row, _change_row,
    lambda path: path.write_bytes(path.read_bytes()[:-20])])
@pytest.mark.parametrize("run_id", [None, "volume-components-manual"])
@pytest.mark.parametrize("digest", [True, False])  # bundles written before items_sha256 are judged by their raw
def test_prune_keeps_and_reports_components_whose_items_are_lost(tmp_path, test_hasher, damage, run_id, digest):
    host, _, runner = setup(tmp_path, test_hasher)
    if run_id:
        run(runner, run_id=run_id)
    else:
        assert capture(runner, "18:00") == "captured"
    (bundle,) = bundle_dirs(host)
    if not digest:
        manifest = json.loads((bundle / "manifest.json").read_text())
        del manifest["items_sha256"]
        (bundle / "manifest.json").write_text(json.dumps(manifest))
    pack_bundles(host, sources=(SOURCE,), min_age_days=0, max_bundles=10, max_seconds=60,
                 now=at("18:00", "2027-02-01"))
    listed = index(host)
    damage(bundle / "items.jsonl")

    result = prune_bundles(host, archive_sources=(SOURCE,), now=at("18:00", "2029-01-02"))

    assert result.damaged == [bundle] and result.removed == [] and bundle.is_dir()
    assert index(host) == listed


@pytest.mark.parametrize("field, value", [("market", "TPEX"), ("volume", 42)])
def test_recovery_never_indexes_a_row_that_differs_from_its_digest_or_raw(tmp_path, test_hasher, monkeypatch,
                                                                          field, value):
    host, _, runner = setup(tmp_path, test_hasher)
    with monkeypatch.context() as patch:
        patch.setattr(BundleWriter, "_update_index", _index_fails)
        capture(runner, "18:00")
    (bundle,) = bundle_dirs(host)
    lines = (bundle / "items.jsonl").read_text(encoding="utf-8").splitlines()
    first = {**json.loads(lines[0]), field: value}
    (bundle / "items.jsonl").write_text("\n".join([json.dumps(first), *lines[1:]]) + "\n", encoding="utf-8")

    outcome = capture(runner, "18:20")

    assert outcome == "failed:BundleIntegrityError" and bundle.is_dir()
    assert not (host / "bundles" / "index.json").exists() or RUN_ID not in index(host)


@pytest.mark.parametrize("price_fails", [False, True])
def test_no_other_entry_takes_or_overwrites_a_components_run_id(tmp_path, test_hasher, monkeypatch, price_fails):
    """A price run under the reserved id used to replace the day's bundle with a partial one of 0 rows."""
    host, transport, runner = setup(tmp_path, test_hasher)
    assert capture(runner, "18:00") == "captured"
    (bundle,) = bundle_dirs(host)
    stored = {p: p.read_bytes() for p in [*bundle.rglob("*"), host / "bundles" / "index.json"] if p.is_file()}
    requests = len(transport.calls)
    if price_fails:
        transport = FixtureTransport()  # every price request fails
        runner = make_runner(host, transport, test_hasher)
        requests = 0

    for run_id in (RUN_ID, "volume-components-20261222T100000Z"):
        with pytest.raises(CollectorConfigError, match="reserved"):
            runner.run_source(SOURCE, run_id=run_id)
    monkeypatch.setattr(cli, "CollectorRunner", lambda *_args, **_kwargs: runner)
    salt = tmp_path / "salt"
    salt.write_bytes(b"host-local-test-salt-9f8e7d6c5b4a3210-never-committed")
    with pytest.raises(CollectorConfigError, match="reserved"):
        cli.main(["--root-dir", str(host), "--salt-file", str(salt), "run", "--source", SOURCE, "--run-id", RUN_ID])
    with pytest.raises(ValueError, match="not overwritten"):
        BundleWriter(host).write_bundle(
            policy=runner.config.get_source(SOURCE), run_id=RUN_ID, items=(), status="partial",
            started_at=at("18:10"), finished_at=at("18:10"), run_date=bundle.parent.name)
    with pytest.raises(ValueError, match="not overwritten"):
        BundleWriter(host).write_bundle(
            policy=runner.config.get_source(SOURCE), run_id=RUN_ID, items=(), status="partial",
            started_at=at("18:10"), finished_at=at("18:10"), run_date="2026-12-23")

    damaged_id = "volume-components-2026-12-23"
    damaged_dir = host / "bundles" / SOURCE / "2026-12-23" / damaged_id
    damaged_dir.mkdir(parents=True)
    damaged_items = damaged_dir / "items.jsonl"
    damaged_items.write_bytes(b"damaged\n")
    with pytest.raises(ValueError, match="not overwritten"):
        BundleWriter(host).write_bundle(
            policy=runner.config.get_source(SOURCE), run_id=damaged_id, items=(), status="partial",
            started_at=at("18:10"), finished_at=at("18:10"), run_date="2026-12-23")
    assert damaged_items.read_bytes() == b"damaged\n" and not (damaged_dir / "manifest.json").exists()

    assert len(transport.calls) == requests
    assert {p: p.read_bytes() for p in stored} == stored and bundle_dirs(host) == [bundle]
    assert capture(runner, "18:20") == "already_captured"


def test_per_date_cap_includes_packing_peak_and_restart_after_partial_archive(tmp_path, test_hasher, monkeypatch):
    from collector_stack import bundle as bundle_module

    codes = [str(n) for n in range(1200, 1400)]
    transport = transport_with()
    for category in CATEGORIES:
        template = ROWS[category][0]
        rows = [[code, *template[1:]] for code in codes]
        transport.register(component_url(category), json.dumps(report_payload(category, rows=rows), ensure_ascii=False))
    host, _, runner = setup(tmp_path, test_hasher, transport)

    batches = [("volume-components-b1", codes), ("volume-components-b2", codes), ("volume-components-b3", codes[:98])]
    admitted: list[str] = []
    refused = False
    for run_id, batch in batches:
        try:
            runner.run_volume_components(run_id=run_id, dates=[DAY], symbols_filter=batch,
                                         started_at=at("18:00"), finished_at=at("18:00"))
            admitted.append(run_id)
        except VolumeComponentsCapacityError:
            refused = True
    assert refused and len(admitted) == 2

    cap = runner_module.VOLUME_COMPONENTS_MAX_BYTES_PER_DATE
    peak = 0
    real_verify = bundle_module._verify_archive

    def spying_verify(archive_path, manifest, raw_paths, check):
        nonlocal peak
        peak = max(peak, runner_module._volume_components_date_bytes(host).get(DAY, 0))
        return real_verify(archive_path, manifest, raw_paths, check)

    monkeypatch.setattr(bundle_module, "_verify_archive", spying_verify)
    first_bundle = sorted(bundle_dirs(host))[0]
    bundle_module.pack_bundle(first_bundle)
    assert peak <= cap
    assert runner_module._volume_components_date_bytes(host)[DAY] <= cap

    # Forced interruption leaving .raw.zip.partial on the remaining unpacked bundle, then restart.
    second_bundle = sorted(bundle_dirs(host))[1]
    partial = second_bundle / bundle_module._RAW_ARCHIVE_PARTIAL
    partial.write_bytes(b"p" * 10_000)
    restarted = make_runner(host, transport, test_hasher)
    with pytest.raises(VolumeComponentsCapacityError):
        restarted.run_volume_components(run_id="volume-components-b3", dates=[DAY], symbols_filter=codes[:98],
                                        started_at=at("18:10"), finished_at=at("18:10"))
    peak = 0
    bundle_module.pack_bundle(second_bundle)
    assert peak <= cap
    assert not partial.exists()
    assert runner_module._volume_components_date_bytes(host)[DAY] <= cap


def test_multiday_per_date_cap_reserves_whole_bundle_packing_peak(tmp_path, test_hasher, monkeypatch):
    from collector_stack import bundle as bundle_module

    day2 = "2026-12-23"
    transport = transport_with()
    for category in CATEGORIES:
        transport.register(component_url(category), json.dumps(
            report_payload(category, rows=[ROWS[category][0]]), ensure_ascii=False))
        template = ROWS[category][0]
        rows2 = [[str(n), *template[1:]] for n in range(1200, 1280)]
        transport.register(component_url(category, day2), json.dumps(
            report_payload(category, rows=rows2, day=day2), ensure_ascii=False))
    host, _, runner = setup(tmp_path, test_hasher, transport)

    policy = runner.config.get_source(SOURCE)
    symbols_all = [str(n) for n in range(1200, 1280)] + ["2330"]
    sample = runner.build_collector(policy).collect_volume_components(
        dates=[DAY, day2], symbols_filter=symbols_all,
        fetched_at=runner_module.utc_iso(at("18:00")))
    raw_by_date, shared, loose_raw_sizes = bundle_module.measure_component_bundle_bytes(
        policy=policy,
        collector_version=runner.config.collector_version,
        run_id="volume-components-multiday",
        items=sample,
        started_at=runner_module.utc_iso(at("18:00")),
        finished_at=runner_module.utc_iso(at("18:00")),
        request_scope={"dates": sorted([DAY, day2]), "symbols": sorted(symbols_all)},
    )
    whole_peak = runner_module._pack_archive_peak_bytes(loose_raw_sizes)
    day1_only = raw_by_date[DAY] + shared
    day2_only = raw_by_date[day2] + shared
    assert day1_only < day1_only + whole_peak and whole_peak > 4096
    # Cap comfortably holds day2 + whole_peak, and holds prior + day1_only without whole_peak,
    # so only DAY's whole-bundle packing peak can refuse the run.
    cap = day2_only + whole_peak + 1024
    prior_bytes = day2_only - day1_only + 4096
    # A verified bundle holds DAY alone (an unverified one would count on day2 too); padded to size.
    runner.run_volume_components(run_id="volume-components-prior", dates=[DAY], symbols_filter=["2330"],
                                 started_at=at("18:00"), finished_at=at("18:00"))
    prior = host / "bundles" / SOURCE / DAY / "volume-components-prior"
    bundle_module.pack_bundle(prior)
    real_bytes = _stored_bytes(prior)

    def pad(total: int) -> None:
        (prior / "pad.bin").write_bytes(b"z" * (total - real_bytes))

    pad(prior_bytes)
    assert prior_bytes + day1_only < cap
    assert day2_only + whole_peak < cap
    assert prior_bytes + day1_only + whole_peak > cap
    monkeypatch.setattr(runner_module, "VOLUME_COMPONENTS_MAX_BYTES_PER_DATE", cap)
    with pytest.raises(VolumeComponentsCapacityError, match="incoming="):
        runner.run_volume_components(
            run_id="volume-components-multiday", dates=[DAY, day2],
            symbols_filter=[str(n) for n in range(1200, 1280)] + ["2330"],
            started_at=at("18:00"), finished_at=at("18:00"))
    bdir = host / "bundles" / SOURCE / DAY / "volume-components-multiday"
    assert prior.is_dir() and not bdir.exists()

    # When admitted with the peak reserved, packing never pushes DAY past the cap.
    pad(day2_only - day1_only)
    runner.run_volume_components(
        run_id="volume-components-multiday", dates=[DAY, day2],
        symbols_filter=[str(n) for n in range(1200, 1280)] + ["2330"],
        started_at=at("18:00"), finished_at=at("18:00"))
    assert bdir.is_dir()
    peak = 0
    real_verify = bundle_module._verify_archive

    def spying_verify(archive_path, manifest, raw_paths, check):
        nonlocal peak
        peak = max(peak, runner_module._volume_components_date_bytes(host).get(DAY, 0))
        return real_verify(archive_path, manifest, raw_paths, check)

    monkeypatch.setattr(bundle_module, "_verify_archive", spying_verify)
    bundle_module.pack_bundle(bdir)
    assert peak <= cap


@pytest.mark.parametrize("case", ["quota_cap", "rate_limit_429"])
@pytest.mark.parametrize("corruption", ["truncated_3_bytes", "non_dict_json", "bad_quota_value"])
def test_corrupt_collector_state_is_preserved_and_refuses_component_requests(
        tmp_path, test_hasher, case, corruption):
    from collector_stack.state import CollectorStateError

    transport = transport_with()
    if case == "rate_limit_429":
        transport.register(component_url("intraday_odd"), "slow down", http_status=429,
                           headers={"Retry-After": "172800"})
    host, _, runner = setup(tmp_path, test_hasher, transport)
    runner.state_store.record_run_outcome(
        source_id=SOURCE, run_id="price-prev", finished_at="2026-12-22T06:40:00Z",
        policy_hash="price-policy", block_reason=None)
    if case == "quota_cap":
        for n in range(6):
            runner.run_volume_components(
                run_id=f"volume-components-manual-{n}", dates=[DAY], symbols_filter=SYMBOLS,
                started_at=at("17:00"), finished_at=at("17:00"))
        assert len(transport.calls) == 24
    else:
        assert capture(runner, "18:00") == "gave_up"
        assert len(transport.calls) == 1
    calls_before = len(transport.calls)
    state_file = host / "state" / "collector-state.json"
    if corruption == "truncated_3_bytes":
        state_file.write_bytes(state_file.read_bytes()[:-3])
    elif corruption == "non_dict_json":
        state_file.write_text("[]", encoding="utf-8")
    else:
        if case != "quota_cap":
            return  # bad_quota_value applies to quota map
        data = json.loads(state_file.read_text(encoding="utf-8"))
        data["quotas"][KEY][DAY] = "corrupt"
        state_file.write_text(json.dumps(data), encoding="utf-8")
    corrupt_bytes = state_file.read_bytes()

    restarted = make_runner(host, transport, test_hasher)
    assert capture(restarted, "18:20") == "failed:CollectorStateError"
    with pytest.raises(CollectorStateError):
        restarted.run_volume_components(
            run_id="volume-components-manual-after", dates=[DAY], symbols_filter=SYMBOLS,
            started_at=at("18:20"), finished_at=at("18:20"))
    assert len(transport.calls) == calls_before
    assert state_file.read_bytes() == corrupt_bytes


@pytest.mark.parametrize("field", ["quota_day_null", "quota_source_null"])
def test_explicit_null_quota_refuses_manual_and_scheduled_runs(tmp_path, test_hasher, field):
    from collector_stack.state import CollectorStateError

    host, transport, runner = setup(tmp_path, test_hasher)
    for n in range(6):
        runner.run_volume_components(
            run_id=f"volume-components-manual-{n}", dates=[DAY], symbols_filter=SYMBOLS,
            started_at=at("17:00"), finished_at=at("17:00"))
    assert len(transport.calls) == 24
    state_file = host / "state" / "collector-state.json"
    data = json.loads(state_file.read_text(encoding="utf-8"))
    if field == "quota_day_null":
        data["quotas"][KEY][DAY] = None
    else:
        data["quotas"][KEY] = None
    state_file.write_text(json.dumps(data), encoding="utf-8")
    corrupt_bytes = state_file.read_bytes()

    restarted = make_runner(host, transport, test_hasher)
    assert capture(restarted, "18:00") == "failed:CollectorStateError"
    with pytest.raises(CollectorStateError):
        restarted.run_volume_components(
            run_id="volume-components-manual-after", dates=[DAY], symbols_filter=SYMBOLS,
            started_at=at("18:00"), finished_at=at("18:00"))
    assert len(transport.calls) == 24
    assert state_file.read_bytes() == corrupt_bytes


@pytest.mark.parametrize("field", [
    "source_null", "paused_null", "consecutive_blocks_null",
    "block_history_null", "last_status_null", "close_capture_null",
])
def test_explicit_null_429_pause_state_refuses_early_retry(tmp_path, test_hasher, field):
    from collector_stack.state import CollectorStateError

    transport = transport_with()
    transport.register(component_url("intraday_odd"), "slow down", http_status=429,
                       headers={"Retry-After": "172800"})
    host, _, runner = setup(tmp_path, test_hasher, transport)
    assert capture(runner, "18:00") == "gave_up"
    assert len(transport.calls) == 1

    state_file = host / "state" / "collector-state.json"
    data = json.loads(state_file.read_text(encoding="utf-8"))
    if field == "source_null":
        data["sources"][KEY] = None
    elif field == "paused_null":
        data["sources"][KEY]["paused"] = None
    elif field == "consecutive_blocks_null":
        data["sources"][KEY]["consecutive_blocks"] = None
    elif field == "block_history_null":
        data["sources"][KEY]["block_history"] = None
    elif field == "last_status_null":
        data["sources"][KEY]["last_status"] = None
    else:
        data["close_capture"][KEY] = None
    state_file.write_text(json.dumps(data), encoding="utf-8")
    corrupt_bytes = state_file.read_bytes()

    restarted = make_runner(host, transport, test_hasher)
    assert capture(restarted, "18:00", "2026-12-23") == "failed:CollectorStateError"
    expected_exc = runner_module.SourcePausedError if field == "close_capture_null" else CollectorStateError
    with pytest.raises(expected_exc):
        restarted.run_volume_components(
            run_id="volume-components-manual-after", dates=["2026-12-23"], symbols_filter=SYMBOLS,
            started_at=at("18:00", "2026-12-23"), finished_at=at("18:00", "2026-12-23"))
    assert len(transport.calls) == 1
    assert state_file.read_bytes() == corrupt_bytes


@pytest.mark.parametrize("text, expected_problem, expected_outcome", [
    ("2330.TPEX", "no_symbol_list", "not_configured"),
    ("6488.TWO, 2330.TPEX", "no_symbol_list", "not_configured"),
    ("2330.", "invalid_symbol_list", "failed:invalid_symbol_list"),
    ("2330.TWSE, 2330.", "invalid_symbol_list", "failed:invalid_symbol_list"),
    ("2330.TWSE.X", "invalid_symbol_list", "failed:invalid_symbol_list"),
])
def test_non_twse_only_or_empty_suffix_lists_make_zero_requests(
        tmp_path, test_hasher, text, expected_problem, expected_outcome):
    host, transport, runner = setup(tmp_path, test_hasher, symbols=text)
    symbols, problem = load_volume_component_symbols(host)
    assert (symbols, problem) == ([], expected_problem)
    assert capture(runner, "18:00") == expected_outcome
    assert transport.calls == [] and bundle_dirs(host) == []


def test_mixed_market_list_keeps_twse_only_and_caps_at_200_twse(tmp_path, test_hasher):
    host, transport, runner = setup(tmp_path, test_hasher, symbols="6488.TPEX, 2330.TWSE, 2330.TPEX, 0050.TW, 0050.TWO")
    symbols, problem = load_volume_component_symbols(host)
    assert (symbols, problem) == (["2330", "0050"], None)
    assert capture(runner, "18:00") == "captured"
    (bundle,) = bundle_dirs(host)
    rows = [json.loads(line) for line in (bundle / "items.jsonl").read_text(encoding="utf-8").splitlines()]
    assert {r["symbol"] for r in rows} == {"2330", "0050"}
    assert {r["exchange"] for r in rows} == {"TWSE"}

    tpex_codes = [f"{2000 + n}.TPEX" if n % 2 == 0 else f"{2000 + n}.TWO" for n in range(20)]
    twse_codes = [f"{3000 + n}.TWSE" if n % 3 == 0 else (f"{3000 + n}.TW" if n % 3 == 1 else f"{3000 + n}")
                  for n in range(205)]
    cap_host = tmp_path / "cap"
    list_symbols(cap_host, ",".join([*tpex_codes, *twse_codes]))
    capped, problem = load_volume_component_symbols(cap_host)
    assert problem is None
    assert capped == [f"{3000 + n}" for n in range(180)]  # the 20 TPEx entries are inside the first 200


@pytest.mark.parametrize("listed", [
    [*(f"{3000 + n}.TPEX" for n in range(200)), "2330.TWSE"],  # the only TWSE symbol is the 201st entry
    [*(f"{3000 + n}.TPEX" for n in range(199)), "2330.TWSE", "0050.TWSE"],
    ["2330", "2330.TWSE", "2330.TW", *(str(1000 + n) for n in range(196)), "2330", "0050.TWO", "0050"],
])
def test_the_collector_and_the_pantheon_filter_cut_the_list_at_the_same_entry(tmp_path, test_hasher,
                                                                             monkeypatch, listed):
    host, transport, runner = setup(tmp_path, test_hasher, symbols=",".join(listed))
    monkeypatch.setenv("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS", ",".join(listed))
    consumed, status = collector_bundle._parse_intraday_symbol_list()
    symbols, problem = load_volume_component_symbols(host)

    assert sorted(symbols) == list(consumed)
    assert (problem is None) == (status == "ok")
    if status == "no_twse":
        assert capture(runner, "18:00") == "not_configured"
        assert transport.calls == [] and bundle_dirs(host) == []


@pytest.mark.usefixtures("frozen_clock")
def test_pure_429_pause_ignores_policy_hash_change_and_rejects_explicit_null_retry_at(
        tmp_path, test_hasher):
    from collector_stack.config import DEFAULT_POLICY_PATH, validate_collector_config
    from collector_stack.runner import CollectorRunner
    from collector_stack.state import CollectorStateError

    # Case A: explicit retry_at=null after 429 Retry-After=259200 must fail closed (not 24h migration).
    transport_a = transport_with()
    transport_a.register(component_url("intraday_odd"), "slow down", http_status=429,
                         headers={"Retry-After": "259200"})
    host_a, _, runner_a = setup(tmp_path / "null-retry", test_hasher, transport_a)
    assert capture(runner_a, "18:00", "2026-12-22") == "gave_up"
    assert len(transport_a.calls) == 1
    state_file_a = host_a / "state" / "collector-state.json"
    data_a = json.loads(state_file_a.read_text(encoding="utf-8"))
    assert data_a["sources"][KEY]["retry_at"] == "2026-12-25T10:00:00Z"
    data_a["sources"][KEY]["retry_at"] = None
    state_file_a.write_text(json.dumps(data_a), encoding="utf-8")
    corrupt_bytes = state_file_a.read_bytes()

    restarted_a = make_runner(host_a, transport_a, test_hasher)
    assert capture(restarted_a, "18:20", "2026-12-23") == "failed:CollectorStateError"
    with pytest.raises(CollectorStateError):
        restarted_a.run_volume_components(
            run_id="volume-components-manual-after", dates=["2026-12-23"], symbols_filter=SYMBOLS,
            started_at=at("18:20", "2026-12-23"), finished_at=at("18:20", "2026-12-23"))
    assert len(transport_a.calls) == 1
    assert state_file_a.read_bytes() == corrupt_bytes

    # Case B: changing source raw_config.description (policy_hash) must not unpause pure 429 before retry_at.
    transport_b = transport_with()
    transport_b.register(component_url("intraday_odd"), "slow down", http_status=429,
                         headers={"Retry-After": "259200"})
    host_b, _, runner_b = setup(tmp_path / "policy-change", test_hasher, transport_b)
    cfg_b = runner_b.config
    assert capture(runner_b, "18:00", "2026-12-22") == "gave_up"
    assert len(transport_b.calls) == 1

    raw_policy = json.loads(DEFAULT_POLICY_PATH.read_text(encoding="utf-8"))
    raw_policy["sources"][SOURCE]["description"] = "updated description only"
    updated_cfg = validate_collector_config(raw_policy, env={})
    assert updated_cfg.get_source(SOURCE).policy_hash != cfg_b.get_source(SOURCE).policy_hash
    restarted_b = CollectorRunner(updated_cfg, root_dir=host_b, hasher=test_hasher,
                                  transport=transport_b)

    assert capture(restarted_b, "18:20", "2026-12-23") == "failed:SourcePausedError"
    with pytest.raises(runner_module.SourcePausedError):
        restarted_b.run_volume_components(
            run_id="volume-components-manual-early", dates=["2026-12-23"], symbols_filter=SYMBOLS,
            started_at=at("18:20", "2026-12-23"), finished_at=at("18:20", "2026-12-23"))
    assert len(transport_b.calls) == 1

    # Control without policy change also stays paused.
    control_b = make_runner(host_b, transport_b, test_hasher)
    assert capture(control_b, "18:20", "2026-12-23") == "failed:SourcePausedError"
    assert len(transport_b.calls) == 1

    # Once retry_at passes, normal recovery succeeds (2026-12-28 is the next trading day after 2026-12-25).
    good_transport = transport_with()
    for category in CATEGORIES:
        payload = report_payload(category, day="2026-12-28")
        good_transport.register(component_url(category, "2026-12-28"), json.dumps(payload, ensure_ascii=False))
    recovered_b = CollectorRunner(updated_cfg, root_dir=host_b, hasher=test_hasher,
                                  transport=good_transport)
    assert capture(recovered_b, "18:00", "2026-12-28") == "captured"
    assert len(good_transport.calls) == 4


@pytest.mark.usefixtures("frozen_clock")
def test_mixed_403_and_429_pause_requires_both_policy_change_and_retry_at(tmp_path, test_hasher):
    from collector_stack.config import DEFAULT_POLICY_PATH, validate_collector_config
    from collector_stack.runner import CollectorRunner
    from collector_stack.state import CollectorStateError

    transport = transport_with()
    transport.register(component_url("intraday_odd", "2026-12-22"), "denied", http_status=403)
    transport.register(component_url("intraday_odd", "2026-12-23"), "slow down", http_status=429,
                       headers={"Retry-After": "259200"})
    host, _, runner = setup(tmp_path / "mixed", test_hasher, transport)
    orig_cfg = runner.config

    assert capture(runner, "18:00", "2026-12-22") == "gave_up"
    assert capture(runner, "18:00", "2026-12-23") == "gave_up"
    assert len(transport.calls) == 2

    state_file = host / "state" / "collector-state.json"
    saved = json.loads(state_file.read_text(encoding="utf-8"))
    assert saved["sources"][KEY]["paused"] is True
    assert saved["sources"][KEY]["retry_at"] == "2026-12-26T10:00:00Z"
    assert len(saved["sources"][KEY]["block_history"]) == 2

    # Policy description change before 429 retry_at must not unpause (scheduled or manual).
    raw_policy = json.loads(DEFAULT_POLICY_PATH.read_text(encoding="utf-8"))
    raw_policy["sources"][SOURCE]["description"] = "updated description only"
    updated_cfg = validate_collector_config(raw_policy, env={})
    assert updated_cfg.get_source(SOURCE).policy_hash != orig_cfg.get_source(SOURCE).policy_hash
    restarted = CollectorRunner(updated_cfg, root_dir=host, hasher=test_hasher, transport=transport)
    assert capture(restarted, "18:00", "2026-12-24") == "failed:SourcePausedError"
    with pytest.raises(runner_module.SourcePausedError):
        restarted.run_volume_components(
            run_id="volume-components-manual-early", dates=["2026-12-24"], symbols_filter=SYMBOLS,
            started_at=at("18:00", "2026-12-24"), finished_at=at("18:00", "2026-12-24"))
    assert len(transport.calls) == 2

    # After 429 retry_at expires, original policy hash still stays paused (auth pause unsatisfied).
    orig_after = CollectorRunner(orig_cfg, root_dir=host, hasher=test_hasher, transport=transport)
    assert capture(orig_after, "18:00", "2026-12-28") == "failed:SourcePausedError"
    with pytest.raises(runner_module.SourcePausedError):
        orig_after.run_volume_components(
            run_id="volume-components-manual-auth", dates=["2026-12-28"], symbols_filter=SYMBOLS,
            started_at=at("18:00", "2026-12-28"), finished_at=at("18:00", "2026-12-28"))
    assert len(transport.calls) == 2

    # Both policy change AND retry_at satisfied: succeeds with 4 requests.
    good_transport = transport_with()
    for category in CATEGORIES:
        payload = report_payload(category, day="2026-12-28")
        good_transport.register(component_url(category, "2026-12-28"), json.dumps(payload, ensure_ascii=False))
    recovered = CollectorRunner(updated_cfg, root_dir=host, hasher=test_hasher, transport=good_transport)
    assert capture(recovered, "18:00", "2026-12-28") == "captured"
    assert len(good_transport.calls) == 4

    # Explicit null retry_at on mixed paused [403, 429] state fails closed (use uncaptured day 2026-12-29).
    bad_state = json.loads(json.dumps(saved))
    bad_state["sources"][KEY]["retry_at"] = None
    state_file.write_text(json.dumps(bad_state), encoding="utf-8")
    corrupt_runner = CollectorRunner(updated_cfg, root_dir=host, hasher=test_hasher, transport=good_transport)
    assert capture(corrupt_runner, "18:20", "2026-12-29") == "failed:CollectorStateError"
    with pytest.raises(CollectorStateError):
        corrupt_runner.run_volume_components(
            run_id="volume-components-manual-null", dates=["2026-12-29"], symbols_filter=SYMBOLS,
            started_at=at("18:20", "2026-12-29"), finished_at=at("18:20", "2026-12-29"))


def test_same_day_refusal_survives_policy_change_unpause_and_restart(tmp_path, test_hasher):
    from collector_stack.config import DEFAULT_POLICY_PATH, validate_collector_config
    from collector_stack.runner import CollectorRunner

    raw_policy = json.loads(DEFAULT_POLICY_PATH.read_text(encoding="utf-8"))
    raw_policy["sources"][SOURCE]["description"] = "updated description only"
    updated_cfg = validate_collector_config(raw_policy, env={})

    # Case A: scheduled 403 on 12/22 and 12/23, then policy description change and restart.
    transport_a = transport_with()
    transport_a.register(component_url("intraday_odd", "2026-12-22"), "denied", http_status=403)
    transport_a.register(component_url("intraday_odd", "2026-12-23"), "denied", http_status=403)
    host_a, _, runner_a = setup(tmp_path / "case_a", test_hasher, transport_a)
    assert updated_cfg.get_source(SOURCE).policy_hash != runner_a.config.get_source(SOURCE).policy_hash

    assert capture(runner_a, "18:00", "2026-12-22") == "gave_up"
    assert capture(runner_a, "18:00", "2026-12-23") == "gave_up"
    assert len(transport_a.calls) == 2

    restarted_a = CollectorRunner(updated_cfg, root_dir=host_a, hasher=test_hasher, transport=transport_a)
    with pytest.raises(runner_module.SourcePausedError, match="refused today"):
        restarted_a.run_volume_components(
            run_id="volume-components-manual-a1", dates=["2026-12-23"], symbols_filter=SYMBOLS,
            started_at=at("18:01", "2026-12-23"), finished_at=at("18:01", "2026-12-23"))
    assert capture(restarted_a, "18:20", "2026-12-23") == "gave_up"
    restarted_a2 = CollectorRunner(updated_cfg, root_dir=host_a, hasher=test_hasher, transport=transport_a)
    with pytest.raises(runner_module.SourcePausedError, match="refused today"):
        restarted_a2.run_volume_components(
            run_id="volume-components-manual-a2", dates=["2026-12-23"], symbols_filter=SYMBOLS,
            started_at=at("18:40", "2026-12-23"), finished_at=at("18:40", "2026-12-23"))
    assert len(transport_a.calls) == 2

    good_a = transport_with()
    for category in CATEGORIES:
        payload = report_payload(category, day="2026-12-24")
        good_a.register(component_url(category, "2026-12-24"), json.dumps(payload, ensure_ascii=False))
    next_day_a = CollectorRunner(updated_cfg, root_dir=host_a, hasher=test_hasher, transport=good_a)
    assert capture(next_day_a, "18:00", "2026-12-24") == "captured"
    assert len(good_a.calls) == 4
    state_a = json.loads((host_a / "state" / "collector-state.json").read_text(encoding="utf-8"))
    assert "last_blocked_at" not in state_a["sources"][KEY]

    # Case B: manual 403 on 12/22 and 12/23 (close_capture is NOT gave_up).
    transport_b = transport_with()
    transport_b.register(component_url("intraday_odd", "2026-12-22"), "denied", http_status=403)
    transport_b.register(component_url("intraday_odd", "2026-12-23"), "denied", http_status=403)
    host_b, _, runner_b = setup(tmp_path / "case_b", test_hasher, transport_b)
    with pytest.raises(FetchAccessBlockedError):
        runner_b.run_volume_components(
            run_id="volume-components-manual-b1", dates=["2026-12-22"], symbols_filter=SYMBOLS,
            started_at=at("18:00", "2026-12-22"), finished_at=at("18:00", "2026-12-22"))
    with pytest.raises(FetchAccessBlockedError):
        runner_b.run_volume_components(
            run_id="volume-components-manual-b2", dates=["2026-12-23"], symbols_filter=SYMBOLS,
            started_at=at("18:00", "2026-12-23"), finished_at=at("18:00", "2026-12-23"))
    assert len(transport_b.calls) == 2

    restarted_b = CollectorRunner(updated_cfg, root_dir=host_b, hasher=test_hasher, transport=transport_b)
    with pytest.raises(runner_module.SourcePausedError, match="refused today"):
        restarted_b.run_volume_components(
            run_id="volume-components-manual-b3", dates=["2026-12-23"], symbols_filter=SYMBOLS,
            started_at=at("18:01", "2026-12-23"), finished_at=at("18:01", "2026-12-23"))
    assert capture(restarted_b, "18:20", "2026-12-23") == "failed:SourcePausedError"
    assert len(transport_b.calls) == 2
    snap_b = restarted_b.state_store.close_capture_state(KEY, "2026-12-23")
    assert snap_b["attempt_count"] == 0

    good_b = transport_with()
    for category in CATEGORIES:
        payload = report_payload(category, day="2026-12-24")
        good_b.register(component_url(category, "2026-12-24"), json.dumps(payload, ensure_ascii=False))
    next_day_b = CollectorRunner(updated_cfg, root_dir=host_b, hasher=test_hasher, transport=good_b)
    assert capture(next_day_b, "18:00", "2026-12-24") == "captured"
    assert len(good_b.calls) == 4

    # Case B2: separate host with original policy still stays paused on 12/24.
    transport_b2 = transport_with()
    transport_b2.register(component_url("intraday_odd", "2026-12-22"), "denied", http_status=403)
    transport_b2.register(component_url("intraday_odd", "2026-12-23"), "denied", http_status=403)
    host_b2, _, runner_b2 = setup(tmp_path / "case_b2", test_hasher, transport_b2)
    with pytest.raises(FetchAccessBlockedError):
        runner_b2.run_volume_components(
            run_id="volume-components-manual-b21", dates=["2026-12-22"], symbols_filter=SYMBOLS,
            started_at=at("18:00", "2026-12-22"), finished_at=at("18:00", "2026-12-22"))
    with pytest.raises(FetchAccessBlockedError):
        runner_b2.run_volume_components(
            run_id="volume-components-manual-b22", dates=["2026-12-23"], symbols_filter=SYMBOLS,
            started_at=at("18:00", "2026-12-23"), finished_at=at("18:00", "2026-12-23"))
    assert capture(runner_b2, "18:00", "2026-12-24") == "failed:SourcePausedError"
    assert len(transport_b2.calls) == 2

    # Case C: 403 on 12/22 + 429 (Retry-After: 172800) on 12/23 + policy change + restart.
    transport_c = transport_with()
    transport_c.register(component_url("intraday_odd", "2026-12-22"), "denied", http_status=403)
    transport_c.register(component_url("intraday_odd", "2026-12-23"), "slow down", http_status=429,
                         headers={"Retry-After": "172800"})
    host_c, _, runner_c = setup(tmp_path / "case_c", test_hasher, transport_c)
    assert capture(runner_c, "18:00", "2026-12-22") == "gave_up"
    assert capture(runner_c, "18:00", "2026-12-23") == "gave_up"
    assert len(transport_c.calls) == 2

    restarted_c = CollectorRunner(updated_cfg, root_dir=host_c, hasher=test_hasher, transport=transport_c)
    with pytest.raises(runner_module.SourcePausedError):
        restarted_c.run_volume_components(
            run_id="volume-components-manual-c1", dates=["2026-12-23"], symbols_filter=SYMBOLS,
            started_at=at("18:01", "2026-12-23"), finished_at=at("18:01", "2026-12-23"))
    assert capture(restarted_c, "18:20", "2026-12-23") == "gave_up"
    assert capture(restarted_c, "18:00", "2026-12-24") == "failed:SourcePausedError"
    assert len(transport_c.calls) == 2

    good_c = transport_with()
    for category in CATEGORIES:
        payload = report_payload(category, day="2026-12-28")
        good_c.register(component_url(category, "2026-12-28"), json.dumps(payload, ensure_ascii=False))
    recovered_c = CollectorRunner(updated_cfg, root_dir=host_c, hasher=test_hasher, transport=good_c)
    assert capture(recovered_c, "18:00", "2026-12-28") == "captured"
    assert len(good_c.calls) == 4


@pytest.mark.parametrize("field, value", [
    ("finished_at", "bad"),
    ("finished_at", None),
    ("finished_at", "2027-12-22T10:00:00Z"),
    ("finished_at", "2026-12-22T09:59:59Z"),
    ("finished_at", " 2026-12-22T10:00:00Z "),
    ("finished_at", "2026-12-22T10:05:00Z"),
    ("finished_at", "0001-01-01T00:00:00+08:00"),
    ("started_at", "bad"),
    ("started_at", None),
    ("started_at", " 2026-12-22T10:00:00Z "),
    ("schema_version", 99),
    ("status", "partial"),
    ("source_id", "other-source"),
    ("run_id", "volume-components-other"),
])
def test_recovery_rejects_invalid_manifest_metadata_without_corrupting_index(tmp_path, test_hasher, field, value):
    host, transport, runner = setup(tmp_path, test_hasher)
    assert capture(runner, "18:00") == "captured"
    (bundle,) = bundle_dirs(host)
    index_path = host / "bundles" / "index.json"
    index_before = index_path.read_bytes()
    ledger_path = host / "state" / "same-day-close" / "volume-components.json"
    ledger_path.unlink()
    manifest_path = bundle / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest[field] = value
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    assert capture(runner, "18:20") == "failed:BundleIntegrityError"
    assert index_path.read_bytes() == index_before
    assert not ledger_path.exists()
    assert bundle.is_dir() and len(transport.calls) == 4


def test_recovery_and_pack_reject_non_200_item_and_utc_overflow_without_side_effects(tmp_path, test_hasher):
    host, transport, runner = setup(tmp_path, test_hasher)
    assert capture(runner, "18:00") == "captured"
    (bundle,) = bundle_dirs(host)
    index_path = host / "bundles" / "index.json"
    index_before = index_path.read_bytes()
    ledger_path = host / "state" / "same-day-close" / "volume-components.json"
    ledger_path.unlink()
    manifest_path = bundle / "manifest.json"
    orig_manifest = manifest_path.read_bytes()

    bad_status = json.loads(orig_manifest)
    bad_status["items"][0]["http_status"] = 403
    manifest_path.write_text(json.dumps(bad_status), encoding="utf-8")
    assert capture(runner, "18:20") == "failed:BundleIntegrityError"
    assert index_path.read_bytes() == index_before
    assert not ledger_path.exists()
    pack_bad = pack_bundles(host, sources=(SOURCE,), min_age_days=0, max_bundles=10, max_seconds=60,
                            now=at("18:00", "2027-02-01"))
    assert pack_bad.packed_count == 0 and pack_bad.failed_count == 1
    assert "BundleIntegrityError" in pack_bad.failures[0]["error"]

    overflow = json.loads(orig_manifest)
    overflow["finished_at"] = "0001-01-01T00:00:00+08:00"
    manifest_path.write_text(json.dumps(overflow), encoding="utf-8")
    pack_ovf = pack_bundles(host, sources=(SOURCE,), min_age_days=0, max_bundles=10, max_seconds=60,
                            now=at("18:00", "2027-02-01"))
    assert pack_ovf.packed_count == 0 and pack_ovf.failed_count == 1
    assert "BundleIntegrityError" in pack_ovf.failures[0]["error"]
    assert index_path.read_bytes() == index_before
    assert bundle.is_dir() and len(transport.calls) == 4


@pytest.mark.parametrize("run_id", [None, "volume-components-manual"])
@pytest.mark.parametrize("field, value", [
    ("source_id", "other-source"),
    ("run_id", "volume-components-other"),
    ("status", "partial"),
    ("finished_at", "bad"),
    ("finished_at", None),
    ("finished_at", "2027-12-22T10:00:00Z"),
    ("finished_at", "2026-12-22T09:59:59Z"),
    ("finished_at", " 2026-12-22T10:00:00Z "),
    ("finished_at", "2026-12-22T10:05:00Z"),
    ("finished_at", "0001-01-01T00:00:00+08:00"),
    ("started_at", "bad"),
    ("schema_version", 99),
    ("item_http_status", 403),
])
def test_prune_keeps_and_reports_packed_component_with_tampered_manifest_metadata(
    tmp_path, test_hasher, run_id, field, value
):
    host, _, runner = setup(tmp_path, test_hasher)
    if run_id:
        run(runner, run_id=run_id)
    else:
        assert capture(runner, "18:00") == "captured"
    (bundle,) = bundle_dirs(host)
    pack_bundles(host, sources=(SOURCE,), min_age_days=0, max_bundles=10, max_seconds=60,
                 now=at("18:00", "2027-02-01"))
    index_path = host / "bundles" / "index.json"
    index_before = index_path.read_bytes()
    manifest_path = bundle / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if field == "item_http_status":
        manifest["items"][0]["http_status"] = value
    else:
        manifest[field] = value
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    result = prune_bundles(host, archive_sources=(SOURCE,), now=at("18:00", "2029-01-02"))

    assert result.removed == [] and result.damaged == [bundle]
    assert bundle.is_dir() and index_path.read_bytes() == index_before


def test_manual_multiday_component_bundle_packs_verifies_and_prunes_cleanly(tmp_path, test_hasher):
    day2 = "2026-12-23"
    transport = transport_with()
    for category in CATEGORIES:
        transport.register(component_url(category, day2),
                           json.dumps(report_payload(category, day=day2), ensure_ascii=False))
    host, _, runner = setup(tmp_path, test_hasher, transport)
    runner.run_volume_components(
        run_id="volume-components-two-day",
        dates=[DAY, day2],
        symbols_filter=SYMBOLS,
        started_at=at("18:00"),
        finished_at=at("18:00"),
    )
    (bundle,) = bundle_dirs(host)
    packed = pack_bundles(host, sources=(SOURCE,), min_age_days=0, max_bundles=10, max_seconds=60,
                          now=at("18:00", "2027-02-01"))
    assert packed.packed_count == 1 and packed.failed_count == 0
    result = prune_bundles(host, archive_sources=(SOURCE,), now=at("18:00", "2029-01-02"))
    assert result.removed == [bundle] and result.damaged == []
    assert not bundle.exists()


@pytest.mark.parametrize("field, value", [
    ("published_at", "9999-12-31T20:00:00Z"),
    ("fetched_at", "9999-12-31T20:00:00Z"),
    ("published_at", "2026-12-22T10:05:00Z"),  # after fetched_at
    ("fetched_at", "2026-12-22T10:05:00Z"),    # after finished_at
])
def test_collector_rejects_taipei_overflow_and_inverted_item_timestamps(tmp_path, test_hasher, field, value):
    from collector_stack.bundle import BundleIntegrityError, sha256_hex, verify_component_bundle_directory

    host, transport, runner = setup(tmp_path, test_hasher)
    assert capture(runner, "18:00") == "captured"
    (bundle,) = bundle_dirs(host)
    index_path = host / "bundles" / "index.json"
    index_before = index_path.read_bytes()
    ledger_path = host / "state" / "same-day-close" / "volume-components.json"
    ledger_path.unlink()

    items_path = bundle / "items.jsonl"
    rows = [json.loads(line) for line in items_path.read_text(encoding="utf-8").splitlines()]
    rows[0][field] = value
    new_items_text = "\n".join(json.dumps(r, sort_keys=True, ensure_ascii=False) for r in rows) + "\n"
    items_path.write_text(new_items_text, encoding="utf-8")
    manifest_path = bundle / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["items_sha256"] = sha256_hex(new_items_text.encode("utf-8"))
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(BundleIntegrityError):
        verify_component_bundle_directory(bundle)
    assert capture(runner, "18:20") == "failed:BundleIntegrityError"
    assert index_path.read_bytes() == index_before
    assert not ledger_path.exists()
    pack_res = pack_bundles(host, sources=(SOURCE,), min_age_days=0, max_bundles=10, max_seconds=60,
                            now=at("18:00", "2027-02-01"))
    assert pack_res.packed_count == 0 and pack_res.failed_count == 1
    assert "BundleIntegrityError" in pack_res.failures[0]["error"]
    prune_res = prune_bundles(host, archive_sources=(SOURCE,), now=at("18:00", "2029-01-02"))
    assert prune_res.removed == [] and bundle.is_dir()


@pytest.mark.usefixtures("frozen_clock")
def test_unfinished_manual_publish_recovers_on_same_id_and_scheduled_ticks_without_refetch_or_clearing_refusal(
    tmp_path, test_hasher, monkeypatch
):
    from collector_stack.bundle import PUBLISHING_MARKER

    day2 = "2026-12-23"
    manual_id = "volume-components-20261222T100000Z"

    # Case A: same-ID restart recovery on multi-day manual bundle (default timestamp format).
    transport_a = transport_with()
    for category in CATEGORIES:
        transport_a.register(component_url(category, day2),
                             json.dumps(report_payload(category, day=day2), ensure_ascii=False))
    host_a, _, runner_a = setup(tmp_path / "case_a", test_hasher, transport_a)
    with monkeypatch.context() as patch:
        patch.setattr(BundleWriter, "_update_index", _index_fails)
        with pytest.raises(OSError):
            runner_a.run_volume_components(
                run_id=manual_id, dates=[DAY, day2], symbols_filter=SYMBOLS,
                started_at=at("18:00"), finished_at=at("18:00"),
            )
    (bundle_a,) = bundle_dirs(host_a)
    assert (bundle_a / "manifest.json").is_file() and (bundle_a / PUBLISHING_MARKER).is_file()
    assert not (host_a / "bundles" / "index.json").exists()
    calls_a = len(transport_a.calls)
    files_a = {p: p.read_bytes() for p in bundle_a.rglob("*") if p.is_file() and p.name != PUBLISHING_MARKER}

    # Unfinished .publishing bundle must not be packed or pruned.
    pack_unfin = pack_bundles(host_a, sources=(SOURCE,), min_age_days=0, max_bundles=10, max_seconds=60,
                              now=at("18:00", "2027-02-01"))
    assert pack_unfin.packed_count == 0 and pack_unfin.failed_count == 1
    assert prune_bundles(host_a, archive_sources=(SOURCE,), now=at("18:00", "2029-01-02")).removed == []
    assert bundle_a.is_dir() and (bundle_a / PUBLISHING_MARKER).is_file()

    restarted_a = make_runner(host_a, transport_a, test_hasher)
    recovered_a = restarted_a.run_volume_components(
        run_id=manual_id, dates=[DAY, day2], symbols_filter=SYMBOLS,
        started_at=at("18:10"), finished_at=at("18:10"),
    )
    assert recovered_a.status == "complete" and recovered_a.run_id == manual_id
    assert len(transport_a.calls) == calls_a
    assert index(host_a) == [manual_id]
    assert not (bundle_a / PUBLISHING_MARKER).exists()
    assert {p: p.read_bytes() for p in bundle_a.rglob("*") if p.is_file()} == files_a
    ledger_a = host_a / "state" / "same-day-close" / "volume-components.json"
    assert not ledger_a.exists()

    with pytest.raises(CollectorConfigError, match="not overwritten"):
        restarted_a.run_volume_components(
            run_id=manual_id, dates=[DAY, day2], symbols_filter=SYMBOLS,
            started_at=at("18:20"), finished_at=at("18:20"),
        )
    pack_ok = pack_bundles(host_a, sources=(SOURCE,), min_age_days=0, max_bundles=10, max_seconds=60,
                           now=at("18:00", "2027-02-01"))
    assert pack_ok.packed_count == 1 and pack_ok.failed_count == 0
    prune_ok = prune_bundles(host_a, archive_sources=(SOURCE,), now=at("18:00", "2029-01-02"))
    assert prune_ok.removed == [bundle_a] and prune_ok.damaged == []

    # Case B: same-day and next-day scheduled capture recover manual index without marking daily ledger.
    transport_b = transport_with()
    for category in CATEGORIES:
        transport_b.register(component_url(category, day2),
                             json.dumps(report_payload(category, day=day2), ensure_ascii=False))
    host_b, _, runner_b = setup(tmp_path / "case_b", test_hasher, transport_b)
    with monkeypatch.context() as patch:
        patch.setattr(BundleWriter, "_update_index", _index_fails)
        with pytest.raises(OSError):
            runner_b.run_volume_components(
                run_id=manual_id, dates=[DAY], symbols_filter=SYMBOLS,
                started_at=at("18:00"), finished_at=at("18:00"),
            )
    (bundle_b,) = bundle_dirs(host_b)
    files_b = {p: p.read_bytes() for p in bundle_b.rglob("*") if p.is_file() and p.name != PUBLISHING_MARKER}
    restarted_b = make_runner(host_b, transport_b, test_hasher)
    assert capture(restarted_b, "18:20", DAY) == "captured"
    assert capture(restarted_b, "18:00", day2) == "captured"
    assert index(host_b) == [manual_id, f"volume-components-{DAY}", f"volume-components-{day2}"]
    assert not (bundle_b / PUBLISHING_MARKER).exists()
    assert {p: p.read_bytes() for p in bundle_b.rglob("*") if p.is_file()} == files_b
    assert len(transport_b.calls) == 12  # 4 initial manual + 4 daily DAY + 4 daily day2 (no refetch)

    # Case C: newer 429 refusal stays intact when recovering manual bundle; corrupt manual bundle kept.
    transport_c = transport_with()
    host_c, _, runner_c = setup(tmp_path / "case_c", test_hasher, transport_c)
    with monkeypatch.context() as patch:
        patch.setattr(BundleWriter, "_update_index", _index_fails)
        with pytest.raises(OSError):
            runner_c.run_volume_components(
                run_id=manual_id, dates=[DAY], symbols_filter=SYMBOLS,
                started_at=at("18:00"), finished_at=at("18:00"),
            )
    transport_c.register(component_url("intraday_odd"), "slow down", http_status=429,
                         headers={"Retry-After": "259200"})
    with monkeypatch.context() as patch:
        patch.setattr(BundleWriter, "_update_index", _index_fails)
        with pytest.raises(FetchAccessBlockedError):
            runner_c.run_volume_components(
                run_id="volume-components-refusal", dates=[DAY], symbols_filter=SYMBOLS,
                started_at=at("18:05"), finished_at=at("18:05"),
            )
    refused = runner_c.state_store.get_source_state(KEY, now=at("18:06")).to_dict()
    assert refused["paused"] is True and refused["last_blocked_at"] == "2026-12-22T10:05:00Z"

    calls_c = len(transport_c.calls)
    recovered_c = make_runner(host_c, transport_c, test_hasher).run_volume_components(
        run_id=manual_id, dates=[DAY], symbols_filter=SYMBOLS,
        started_at=at("18:20"), finished_at=at("18:20"),
    )
    assert recovered_c.status == "complete" and index(host_c) == [manual_id]
    assert len(transport_c.calls) == calls_c
    assert runner_c.state_store.get_source_state(KEY, now=at("18:21")).to_dict() == refused
    assert not (host_c / "state" / "same-day-close" / "volume-components.json").exists()

    # Case D: damaged unfinished manual bundle is kept unindexed while daily capture still succeeds.
    host_d, transport_d, runner_d = setup(tmp_path / "case_d", test_hasher)
    with monkeypatch.context() as patch:
        patch.setattr(BundleWriter, "_update_index", _index_fails)
        with pytest.raises(OSError):
            runner_d.run_volume_components(
                run_id=manual_id, dates=[DAY], symbols_filter=SYMBOLS,
                started_at=at("18:00"), finished_at=at("18:00"),
            )
    (bundle_d,) = bundle_dirs(host_d)
    (bundle_d / "manifest.json").write_text("{", encoding="utf-8")
    assert capture(make_runner(host_d, transport_d, test_hasher), "18:20", DAY) == "captured"
    assert index(host_d) == [f"volume-components-{DAY}"]
    assert bundle_d.is_dir() and (bundle_d / PUBLISHING_MARKER).is_file()


def _config_with_source_patch(patch_source: dict):
    from collector_stack.config import DEFAULT_POLICY_PATH, validate_collector_config

    raw = json.loads(DEFAULT_POLICY_PATH.read_text(encoding="utf-8"))
    raw["sources"][SOURCE].update(patch_source)
    return validate_collector_config(raw, env={})


def test_unfinished_manual_recovery_keeps_newer_policy_403_pause_without_unpausing(
    tmp_path, test_hasher, monkeypatch
):
    """Finding 1: recovering an old manual bundle must not pass its historical policy hash to get_source_state."""
    from collector_stack.bundle import PUBLISHING_MARKER
    from collector_stack.runner import CollectorRunner

    manual_id = "volume-components-20261222T100000Z"
    host = tmp_path / "host"
    list_symbols(host)

    # 12/22: manual bundle interrupted before _update_index under old policy.
    old_transport = transport_with()
    old_cfg = _config_with_source_patch({})
    old_runner = CollectorRunner(old_cfg, root_dir=host, transport=old_transport, hasher=test_hasher)
    with monkeypatch.context() as patch:
        patch.setattr(BundleWriter, "_update_index", _index_fails)
        with pytest.raises(OSError):
            old_runner.run_volume_components(
                run_id=manual_id, dates=[DAY], symbols_filter=SYMBOLS,
                started_at=at("18:00", DAY), finished_at=at("18:00", DAY),
            )
    (bundle,) = bundle_dirs(host)
    assert (bundle / PUBLISHING_MARKER).is_file()
    old_hash = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))["fetch_policy_hash"]

    # Policy changes; 12/23 and 12/24 fail _update_index and each hit HTTP 403 -> paused on new_hash.
    new_cfg = _config_with_source_patch({"attribution": "updated TWSE attribution policy"})
    new_hash = new_cfg.get_source(SOURCE).policy_hash
    assert new_hash != old_hash
    t_new = FixtureTransport()
    for d in ("2026-12-23", "2026-12-24", "2026-12-28"):
        t_new.register(component_url("intraday_odd", d), "denied", http_status=403)
    new_runner = CollectorRunner(new_cfg, root_dir=host, transport=t_new, hasher=test_hasher)
    with monkeypatch.context() as patch:
        patch.setattr(BundleWriter, "_update_index", _index_fails)
        assert capture(new_runner, "18:00", "2026-12-23") == "gave_up"
        assert capture(new_runner, "18:00", "2026-12-24") == "gave_up"
    paused = new_runner.state_store.peek_source_state(KEY)
    assert paused.paused is True and paused.paused_policy_hash == new_hash
    assert len(t_new.calls) == 2

    # 12/28: index recovers. Scheduled tick indexes the old manual bundle, sends 0 HTTP requests, stays paused.
    restarted = CollectorRunner(new_cfg, root_dir=host, transport=t_new, hasher=test_hasher)
    outcome = capture(restarted, "18:00", "2026-12-28")
    assert outcome == "failed:SourcePausedError"
    assert len(t_new.calls) == 2
    assert index(host) == [manual_id]
    assert not (bundle / PUBLISHING_MARKER).exists()
    after = restarted.state_store.peek_source_state(KEY)
    assert after.paused is True and after.paused_policy_hash == new_hash


def test_last_tick_interrupted_after_index_write_recovers_marker_and_ledger_next_day(
    tmp_path, test_hasher, monkeypatch
):
    """Finding 2: a 23:00 daily run interrupted after _update_index and before unlink(.publishing) finishes next day."""
    from collector_stack.bundle import PUBLISHING_MARKER

    day2 = "2026-12-23"
    transport = transport_with()
    for category in CATEGORIES:
        transport.register(component_url(category, day2),
                           json.dumps(report_payload(category, day=day2), ensure_ascii=False))
    host, _, runner = setup(tmp_path, test_hasher, transport)

    # Real _update_index writes index.json, then crash before unlinking .publishing and marking ledger.
    real_update_index = BundleWriter._update_index
    orig_unlink = Path.unlink

    def crash_on_publishing_unlink(self: Path, missing_ok: bool = False) -> None:
        if self.name == PUBLISHING_MARKER and self.parent.name == RUN_ID:
            raise OSError("simulated crash before unlink")
        return orig_unlink(self, missing_ok=missing_ok)

    with monkeypatch.context() as patch:
        patch.setattr(BundleWriter, "_update_index", real_update_index)
        patch.setattr(Path, "unlink", crash_on_publishing_unlink)
        res = capture(runner, "23:00", DAY)
    assert res == "failed:OSError"
    bundle = next(p for p in bundle_dirs(host) if p.name == RUN_ID)
    assert index(host) == [RUN_ID] and (bundle / PUBLISHING_MARKER).is_file()
    calls_before = len(transport.calls)
    assert calls_before == 4

    # Next day restart completes recovery (removes .publishing, marks 12/22 ledger) without refetching 12/22.
    restarted = make_runner(host, transport, test_hasher)
    assert capture(restarted, "18:00", day2) == "captured"
    assert not (bundle / PUBLISHING_MARKER).exists()
    ledger = json.loads((host / "state" / "same-day-close" / "volume-components.json").read_text(encoding="utf-8"))
    assert DAY in ledger["completed"] and day2 in ledger["completed"]
    assert len(transport.calls) == 8  # 4 for 12/22 + 4 for 12/23; zero refetch
    assert index(host) == [RUN_ID, f"volume-components-{day2}"]

    pack_res = pack_bundles(host, sources=(SOURCE,), min_age_days=0, max_bundles=10, max_seconds=60,
                            now=at("18:00", "2027-02-01"))
    assert pack_res.packed_count == 2 and pack_res.failed_count == 0
    prune_res = prune_bundles(host, archive_sources=(SOURCE,), now=at("18:00", "2029-01-02"))
    assert set(prune_res.removed) == {p for p in bundle_dirs(host)} or len(prune_res.removed) == 2
    assert prune_res.damaged == []


@pytest.mark.parametrize("kind", ["manual", "daily"])
@pytest.mark.parametrize("bad_key", [KEY, SOURCE])
def test_corrupt_state_refuses_recovery_before_index_write_or_unlink(
    tmp_path, test_hasher, monkeypatch, kind, bad_key
):
    """Finding 3: corrupt collector-state.json must fail closed before writing index.json or removing .publishing."""
    from collector_stack.bundle import PUBLISHING_MARKER

    host, transport, runner = setup(tmp_path, test_hasher)
    run_id = "volume-components-20261222T100000Z" if kind == "manual" else RUN_ID
    with monkeypatch.context() as patch:
        patch.setattr(BundleWriter, "_update_index", _index_fails)
        if kind == "manual":
            with pytest.raises(OSError):
                runner.run_volume_components(
                    run_id=run_id, dates=[DAY], symbols_filter=SYMBOLS,
                    started_at=at("18:00"), finished_at=at("18:00"),
                )
        else:
            assert capture(runner, "18:00", DAY) == "failed:OSError"

    (bundle,) = bundle_dirs(host)
    assert (bundle / PUBLISHING_MARKER).is_file()
    index_path = host / "bundles" / "index.json"
    assert not index_path.exists()

    state_path = host / "state" / "collector-state.json"
    raw_state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {"sources": {}, "quotas": {}}
    raw_state.setdefault("sources", {})[bad_key] = None
    corrupt_text = json.dumps(raw_state)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(corrupt_text, encoding="utf-8")

    restarted = make_runner(host, transport, test_hasher)
    assert capture(restarted, "18:20", DAY) == "failed:CollectorStateError"
    assert not index_path.exists()
    assert (bundle / PUBLISHING_MARKER).is_file()
    assert state_path.read_text(encoding="utf-8") == corrupt_text
    if kind == "manual":
        with pytest.raises(runner_module.CollectorStateError):
            restarted.run_volume_components(
                run_id=run_id, dates=[DAY], symbols_filter=SYMBOLS,
                started_at=at("18:20"), finished_at=at("18:20"),
            )
        assert not index_path.exists()
        assert (bundle / PUBLISHING_MARKER).is_file()
        assert state_path.read_text(encoding="utf-8") == corrupt_text


def test_same_id_manual_recovery_verifies_request_scope_and_rejects_mismatch(
    tmp_path, test_hasher, monkeypatch, capsys
):
    """Finding 4: same-ID manual retry must match requested dates and symbols (and prove scope in manifest)."""
    from collector_stack.bundle import PUBLISHING_MARKER

    manual_id = "volume-components-20261222T100000Z"
    day2 = "2026-12-23"
    transport = transport_with()
    for category in CATEGORIES:
        transport.register(component_url(category, day2),
                           json.dumps(report_payload(category, day=day2), ensure_ascii=False))
    host, _, runner = setup(tmp_path, test_hasher, transport)
    monkeypatch.setattr(runner_module, "LiveScraplingTransport", lambda: transport)

    with monkeypatch.context() as patch:
        patch.setattr(BundleWriter, "_update_index", _index_fails)
        with pytest.raises(OSError):
            runner.run_volume_components(
                run_id=manual_id, dates=[DAY], symbols_filter=SYMBOLS,
                started_at=at("18:00"), finished_at=at("18:00"),
            )
    (bundle,) = bundle_dirs(host)
    calls_before = len(transport.calls)
    index_path = host / "bundles" / "index.json"
    assert not index_path.exists() and (bundle / PUBLISHING_MARKER).is_file()

    # Different date (12/23) and different symbol (2317) via CLI and runner must both fail closed.
    salt_file = tmp_path / "salt"
    salt_file.write_bytes(b"host-local-test-salt-9f8e7d6c5b4a3210-never-committed")
    cli_base = [
        "--root-dir", str(host), "--salt-file", str(salt_file),
        "run", "--source", SOURCE, "--volume-components", "--run-id", manual_id,
    ]
    for bad_args, bad_dates, bad_syms in (
        (["--symbols", "2330,0050", "--start-date", day2, "--end-date", day2], [day2], ["2330", "0050"]),
        (["--symbols", "2317", "--start-date", DAY, "--end-date", DAY], [DAY], ["2317"]),
    ):
        with pytest.raises(CollectorConfigError, match="request scope"):
            cli.main([*cli_base, *bad_args])
        assert capsys.readouterr().out == ""
        with pytest.raises(CollectorConfigError, match="request scope"):
            runner.run_volume_components(
                run_id=manual_id, dates=bad_dates, symbols_filter=bad_syms,
                started_at=at("18:10"), finished_at=at("18:10"),
            )
    assert len(transport.calls) == calls_before
    assert not index_path.exists() and (bundle / PUBLISHING_MARKER).is_file()

    # Unproven legacy unfinished manual bundle (missing request_scope) also fails closed.
    legacy_host = tmp_path / "legacy"
    legacy_id = "volume-components-legacy"
    legacy_runner = make_runner(legacy_host, transport_with(), test_hasher)
    with monkeypatch.context() as patch:
        patch.setattr(BundleWriter, "_update_index", _index_fails)
        with pytest.raises(OSError):
            legacy_runner.run_volume_components(
                run_id=legacy_id, dates=[DAY], symbols_filter=SYMBOLS,
                started_at=at("18:00"), finished_at=at("18:00"),
            )
    (legacy_bundle,) = bundle_dirs(legacy_host)
    legacy_manifest = json.loads((legacy_bundle / "manifest.json").read_text(encoding="utf-8"))
    legacy_manifest.pop("request_scope", None)
    (legacy_bundle / "manifest.json").write_text(json.dumps(legacy_manifest), encoding="utf-8")
    with pytest.raises(CollectorConfigError, match="request scope"):
        legacy_runner.run_volume_components(
            run_id=legacy_id, dates=[DAY], symbols_filter=SYMBOLS,
            started_at=at("18:10"), finished_at=at("18:10"),
        )
    assert not (legacy_host / "bundles" / "index.json").exists()

    # Exact matching retry via CLI recovers cleanly with 0 requests and reports bundle_dates.
    assert cli.main([*cli_base, "--symbols", "2330,0050", "--start-date", DAY, "--end-date", DAY]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "complete"
    assert report["dates"] == [DAY] and report["bundle_dates"] == [DAY]
    assert report["missing_symbols"] == []
    assert len(transport.calls) == calls_before
    assert index(host) == [manual_id] and not (bundle / PUBLISHING_MARKER).exists()


def test_escaped_attribution_enforced_against_per_date_byte_cap(tmp_path, test_hasher):
    """Finding 5 (collector): JSON-escaped attribution length must be counted against the 4 MiB per-date cap."""
    from collector_stack.runner import VOLUME_COMPONENTS_MAX_BYTES_PER_DATE, CollectorRunner, _volume_components_date_usage

    escaped_attr = "aa" + "\n" * 32000 + "zz"
    cfg = _config_with_source_patch({"attribution": escaped_attr})
    host = tmp_path / "host"
    list_symbols(host)
    transport = transport_with()
    runner = CollectorRunner(cfg, root_dir=host, transport=transport, hasher=test_hasher)

    # Pre-fill 12/22 with an existing packed component bundle leaving exactly 40,000 bytes headroom.
    headroom = 40_000
    filler_dir = host / "bundles" / SOURCE / DAY / "volume-components-filler"
    filler_dir.mkdir(parents=True)
    (filler_dir / "raw.zip").write_bytes(b"x" * (VOLUME_COMPONENTS_MAX_BYTES_PER_DATE - headroom))
    stored, peaks = _volume_components_date_usage(host)
    assert stored[DAY] + peaks.get(DAY, 0) == VOLUME_COMPONENTS_MAX_BYTES_PER_DATE - headroom

    assert capture(runner, "18:00", DAY) == "failed:VolumeComponentsCapacityError"
    assert [p.name for p in (host / "bundles" / SOURCE / DAY).iterdir()] == ["volume-components-filler"]
    stored_after, peaks_after = _volume_components_date_usage(host)
    assert stored_after[DAY] + peaks_after.get(DAY, 0) <= VOLUME_COMPONENTS_MAX_BYTES_PER_DATE


def _two_day_transport():
    transport = transport_with()
    for category in CATEGORIES:
        payload = report_payload(category, day="2026-12-23")
        transport.register(component_url(category, "2026-12-23"), json.dumps(payload, ensure_ascii=False))
    return transport


@pytest.mark.parametrize("mode", [0o111, 0o000])
def test_a_store_that_cannot_be_listed_is_refused_before_any_request(tmp_path, test_hasher, monkeypatch, mode):
    if os.geteuid() == 0:
        pytest.skip("root reads every directory")
    monkeypatch.setattr(runner_module, "VOLUME_COMPONENTS_MAX_BUNDLES", 1)
    transport = _two_day_transport()
    host, _, runner = setup(tmp_path, test_hasher, transport)
    assert capture(runner, "18:00") == "captured"
    (first,) = bundle_dirs(host)
    first.parent.chmod(mode)
    try:
        assert capture(runner, "18:00", "2026-12-23") == "failed:VolumeComponentsCapacityError"
        with pytest.raises(runner_module.VolumeComponentsCapacityError, match="cannot be listed"):
            run(runner, SYMBOLS)
    finally:
        first.parent.chmod(0o755)
    assert len(transport.calls) == 4 and bundle_dirs(host) == [first] and index(host) == [RUN_ID]


@pytest.mark.parametrize("manual", [True, False])
def test_a_429_with_a_login_redirect_keeps_both_limits(tmp_path, test_hasher, manual):
    transport = _two_day_transport()
    transport.register(component_url("intraday_odd"), "slow down", http_status=429,
                       headers={"Location": "https://www.twse.com.tw/login", "Retry-After": "259200"})
    host, _, runner = setup(tmp_path, test_hasher, transport)
    if manual:
        with pytest.raises(FetchAccessBlockedError):
            runner.run_volume_components(
                run_id="volume-components-manual", dates=[DAY], symbols_filter=SYMBOLS,
                started_at=at("18:00"), finished_at=at("18:00"))
    else:
        assert capture(runner, "18:00") == "gave_up"

    blocked = runner.state_store.effective_source_state(KEY, now=at("18:00", "2026-12-23"))
    assert blocked.paused and blocked.retry_at and blocked.block_history[0].startswith("login_redirect:")
    assert capture(runner, "18:00", "2026-12-23") == "failed:SourcePausedError"
    assert len(transport.calls) == 1
    # The deadline passing does not lift the login limit; only a policy change does that.
    assert runner.state_store.effective_source_state(KEY, now=at("18:00", "2026-12-31")).paused


@pytest.mark.parametrize("manual", [True, False])
def test_components_judge_the_price_pause_without_rewriting_it(tmp_path, test_hasher, manual):
    host, _, runner = setup(tmp_path, test_hasher, _two_day_transport())
    policy = runner.config.get_source(SOURCE)
    runner.state_store.record_run_outcome(
        source_id=SOURCE, run_id="price", finished_at="2026-12-22T06:40:00Z",
        policy_hash=policy.policy_hash, block_reason="http_429:price")
    before = runner.state_store.peek_source_state(SOURCE).to_dict()
    assert before["paused"]

    if manual:
        runner.run_volume_components(
            run_id="volume-components-manual", dates=["2026-12-23"], symbols_filter=SYMBOLS,
            started_at=at("18:00", "2026-12-23"), finished_at=at("18:00", "2026-12-23"))
    else:
        assert capture(runner, "18:00", "2026-12-23") == "captured"
    assert runner.state_store.peek_source_state(SOURCE).to_dict() == before


def _chmod_manifest(path):
    path.chmod(0o000)


def _truncate_manifest(path):
    path.write_bytes(path.read_bytes()[:100])


def _empty_manifest_items(path):
    path.write_text('{"items": []}', encoding="utf-8")


@pytest.mark.parametrize("packed", [False, True])
@pytest.mark.parametrize("damage", [_chmod_manifest, _truncate_manifest, Path.unlink, _empty_manifest_items])
def test_an_unprovable_bundle_date_never_opens_room_on_a_trade_date(tmp_path, test_hasher, damage, packed):
    """Bundles fetched the day after their trade date: without the manifest their bytes stay on that date."""
    from collector_stack import bundle as bundle_module

    if damage is _chmod_manifest and os.geteuid() == 0:
        pytest.skip("root reads every file")
    codes = [str(n) for n in range(1200, 1400)]
    transport = transport_with()
    for category in CATEGORIES:
        template = ROWS[category][0]
        rows = [[code, *template[1:]] for code in codes]
        transport.register(component_url(category), json.dumps(report_payload(category, rows=rows), ensure_ascii=False))
    host, _, runner = setup(tmp_path, test_hasher, transport)

    def manual(name: str) -> None:
        runner.run_volume_components(
            run_id=f"volume-components-{name}", dates=[DAY], symbols_filter=codes,
            started_at=at("18:00", "2026-12-23"), finished_at=at("18:00", "2026-12-23"))

    manual("b1")
    manual("b2")
    if packed:
        for bundle in bundle_dirs(host):
            bundle_module.pack_bundle(bundle)
    with pytest.raises(VolumeComponentsCapacityError):
        manual("b3")
    before = runner_module._volume_components_date_bytes(host)[DAY]
    calls = len(transport.calls)

    manifest = sorted(bundle_dirs(host))[0] / "manifest.json"
    manifest_bytes = manifest.stat().st_size
    damage(manifest)
    try:
        stored, _ = runner_module._volume_components_date_usage(host, [DAY])
        assert stored[DAY] >= before - manifest_bytes  # every other stored byte stays on the trade date
        with pytest.raises(VolumeComponentsCapacityError):
            manual("b3")
    finally:
        if manifest.exists():
            manifest.chmod(0o644)
    kept = sorted((host / "bundles" / SOURCE).glob("*/volume-components-*"))
    assert [bundle.name for bundle in kept] == ["volume-components-b1", "volume-components-b2"]
    assert all((bundle / "items.jsonl").is_file() for bundle in kept)
    assert len(transport.calls) <= calls + len(CATEGORIES)  # at most the one refused run asked


def _drop_one_date(bundle):
    path = bundle / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["items"] = [item for item in manifest["items"] if DAY not in item["item_id"]]
    path.write_text(json.dumps(manifest), encoding="utf-8")


def _move_ids_to_the_next_date(bundle):
    path = bundle / "manifest.json"
    path.write_text(path.read_text(encoding="utf-8").replace(f"component-{DAY}", "component-2026-12-23"),
                    encoding="utf-8")


def _move_every_listing_to_the_next_date(bundle):
    """Manifest, rows and digest rewritten together; the raw records still name the real date."""
    rows = bundle / "items.jsonl"
    text = rows.read_text(encoding="utf-8").replace(DAY, "2026-12-23").replace("20261222", "20261223")
    rows.write_text(text, encoding="utf-8")
    path = bundle / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8").replace(DAY, "2026-12-23").replace("20261222", "20261223"))
    manifest.update(items_sha256=hashlib.sha256(rows.read_bytes()).hexdigest(),
                    started_at="2026-12-23T10:00:00Z", finished_at="2026-12-23T10:00:00Z")
    path.write_text(json.dumps(manifest), encoding="utf-8")


@pytest.mark.parametrize("packed", [False, True])
@pytest.mark.parametrize("first_dates, damage", [
    ([DAY, "2026-12-23"], _drop_one_date),
    ([DAY], _move_ids_to_the_next_date),
    ([DAY], _move_every_listing_to_the_next_date),
])
def test_a_readable_manifest_that_disagrees_with_its_bundle_assigns_no_date(
        tmp_path, test_hasher, first_dates, damage, packed):
    from collector_stack import bundle as bundle_module

    codes = [str(n) for n in range(1200, 1400 if len(first_dates) == 1 else 1310)]
    transport = transport_with()
    for day in (DAY, "2026-12-23"):
        for category in CATEGORIES:
            rows = [[str(n), *ROWS[category][0][1:]] for n in range(1200, 1400)]
            payload = report_payload(category, rows=rows, day=day)
            transport.register(component_url(category, day), json.dumps(payload, ensure_ascii=False))
    host, _, runner = setup(tmp_path, test_hasher, transport)

    def manual(name: str, dates: list[str], symbols: list[str]) -> None:
        runner.run_volume_components(
            run_id=f"volume-components-{name}", dates=dates, symbols_filter=symbols,
            started_at=at("18:00", "2026-12-23"), finished_at=at("18:00", "2026-12-23"))

    every = [str(n) for n in range(1200, 1400)]
    manual("b1", first_dates, codes)
    manual("b2", [DAY], every)
    bundles = sorted(bundle_dirs(host))
    if packed:
        for bundle in bundles:
            bundle_module.pack_bundle(bundle)
    with pytest.raises(VolumeComponentsCapacityError):
        manual("b3", [DAY], every)
    damage(bundles[0])
    stored, _ = runner_module._volume_components_date_usage(host, [DAY])
    assert stored[DAY] == _stored_bytes(*bundles)  # nothing of the damaged bundle left the trade date
    with pytest.raises(VolumeComponentsCapacityError):
        manual("b3", [DAY], every)
    assert sorted(bundle_dirs(host)) == bundles and all((b / "items.jsonl").is_file() for b in bundles)


def test_a_broken_archive_assigns_no_date_and_does_not_stop_the_count(tmp_path, test_hasher):
    from collector_stack import bundle as bundle_module

    host, _, runner = setup(tmp_path, test_hasher)
    assert capture(runner, "18:00") == "captured"
    (bundle,) = bundle_dirs(host)
    bundle_module.pack_bundle(bundle)
    (bundle / "raw.zip").write_bytes(b"not a zip")
    stored, _ = runner_module._volume_components_date_usage(host, ["2026-12-23"])
    assert stored == {DAY: _stored_bytes(bundle), "2026-12-23": _stored_bytes(bundle)}


def _clocked(monkeypatch, transport):
    """``time.sleep`` moves one shared clock; returns (seconds passed, Taipei day of every request)."""
    passed = [0.0]
    sent: list[str] = []
    origin = at("23:59") + timedelta(seconds=58)
    real_time, real_request = time.time(), transport.request
    monkeypatch.setattr(time, "monotonic", lambda: passed[0])
    monkeypatch.setattr(time, "time", lambda: real_time + passed[0])
    monkeypatch.setattr(time, "sleep", lambda seconds: passed.__setitem__(0, passed[0] + seconds))

    def request(url, **kwargs):
        moment = origin + timedelta(seconds=passed[0])
        sent.append(moment.astimezone(timezone(timedelta(hours=8))).date().isoformat())
        return real_request(url, **kwargs)

    monkeypatch.setattr(transport, "request", request)
    return origin, passed, sent


def test_requests_are_capped_on_the_day_they_are_sent_across_midnight_and_restarts(
        tmp_path, test_hasher, monkeypatch):
    host, transport, runner = setup(tmp_path, test_hasher)
    origin, passed, sent = _clocked(monkeypatch, transport)

    def manual(active, n: int) -> None:
        moment = origin + timedelta(seconds=passed[0])
        active.run_volume_components(run_id=f"volume-components-manual-{n}", dates=[DAY], symbols_filter=SYMBOLS,
                                     started_at=moment, finished_at=moment)

    manual(runner, 0)  # one request before midnight, three after their pauses
    assert sent == [DAY, *["2026-12-23"] * 3]
    for n in range(1, 6):
        time.sleep(120)
        manual(make_runner(host, transport, test_hasher), n)
    time.sleep(120)
    with pytest.raises(VolumeComponentsCapacityError, match="request cap"):
        manual(make_runner(host, transport, test_hasher), 6)
    assert sent.count("2026-12-23") == 23 <= runner_module.VOLUME_COMPONENTS_MAX_REQUESTS_PER_DAY
    quota = json.loads((host / "state" / "collector-state.json").read_text())["quotas"][KEY]
    assert quota == {"2026-12-23": 23}


def test_a_request_past_the_cap_of_its_own_day_is_not_sent_and_nothing_is_published(
        tmp_path, test_hasher, monkeypatch):
    host, transport, runner = setup(tmp_path, test_hasher)
    origin, _, sent = _clocked(monkeypatch, transport)
    monkeypatch.setattr(runner_module, "VOLUME_COMPONENTS_MAX_REQUESTS_PER_DAY", 4)
    real_reserve = runner.state_store.reserve_daily_units

    def reserve(key, day, units, cap):  # the new day's allowance is nearly used up
        if day == "2026-12-23" and not sent[1:]:
            assert real_reserve(key, day, 3, cap)
        return real_reserve(key, day, units, cap)

    monkeypatch.setattr(runner.state_store, "reserve_daily_units", reserve)
    with pytest.raises(VolumeComponentsCapacityError, match="request cap"):
        runner.run_volume_components(run_id="volume-components-manual", dates=[DAY], symbols_filter=SYMBOLS,
                                     started_at=origin, finished_at=origin)
    assert sent == [DAY, "2026-12-23"]
    assert bundle_dirs(host) == [] and not (host / "bundles" / "index.json").exists()


@pytest.mark.parametrize("manual", [True, False])
def test_a_429_login_redirect_keeps_its_deadline_across_restart_and_policy_change(tmp_path, test_hasher, manual):
    transport = _two_day_transport()
    transport.register(component_url("intraday_odd"), "slow down", http_status=429,
                       headers={"Location": "https://www.twse.com.tw/login", "Retry-After": "259200"})
    host, _, runner = setup(tmp_path, test_hasher, transport)
    if manual:
        with pytest.raises(FetchAccessBlockedError):
            runner.run_volume_components(
                run_id="volume-components-manual", dates=[DAY], symbols_filter=SYMBOLS,
                started_at=at("18:00"), finished_at=at("18:00"))
    else:
        assert capture(runner, "18:00") == "gave_up"
    saved = runner.state_store.peek_source_state(KEY)
    assert saved.rate_limited and saved.retry_at
    changed = "another-policy"
    assert runner.state_store.effective_source_state(
        KEY, current_policy_hash=changed, now=at("18:00", "2026-12-23")).paused
    assert not runner.state_store.effective_source_state(
        KEY, current_policy_hash=changed, now=at("19:00", "2026-12-25")).paused

    state_file = runner.state_store.state_file
    good = json.loads(state_file.read_text(encoding="utf-8"))
    for damage in ({"retry_at": None}, {"retry_at": "soon"}, {"retry_at": ...}, {"rate_limited": "yes"}):
        data = json.loads(json.dumps(good))
        entry = data["sources"][KEY]
        for field, value in damage.items():
            if value is ...:
                del entry[field]
            else:
                entry[field] = value
        state_file.write_text(json.dumps(data), encoding="utf-8")
        restarted = make_runner(host, transport, test_hasher)
        with pytest.raises(CollectorStateError):
            restarted.state_store.get_source_state(KEY, current_policy_hash=changed, now=at("18:00", "2026-12-23"))
        assert capture(restarted, "18:00", "2026-12-23") == "failed:CollectorStateError"
        with pytest.raises(CollectorStateError):
            restarted.run_volume_components(
                run_id="volume-components-again", dates=["2026-12-23"], symbols_filter=SYMBOLS,
                started_at=at("18:00", "2026-12-23"), finished_at=at("18:00", "2026-12-23"))
    assert len(transport.calls) == 1


def _manual(runner, run_id: str, moment: datetime):
    return runner.run_volume_components(run_id=run_id, dates=[DAY], symbols_filter=SYMBOLS,
                                        started_at=moment, finished_at=moment)


def test_a_day_that_turns_while_the_unit_is_persisted_is_charged_before_sending(tmp_path, test_hasher, monkeypatch):
    host, transport, runner = setup(tmp_path, test_hasher)
    origin, passed, sent = _clocked(monkeypatch, transport)
    save = runner.state_store._save_all
    delays = [3.0]

    def slow_save(data):
        save(data)
        passed[0] += delays.pop() if delays else 0.0

    monkeypatch.setattr(runner.state_store, "_save_all", slow_save)

    def quota() -> dict:
        return json.loads((host / "state" / "collector-state.json").read_text())["quotas"][KEY]

    def manual(n: int) -> None:
        _manual(make_runner(host, transport, test_hasher) if n else runner,
                f"volume-components-manual-{n}", origin + timedelta(seconds=passed[0]))

    manual(0)
    assert sent == ["2026-12-23"] * 4 and quota() == {"2026-12-23": 4}

    good = json.dumps(report_payload(CATEGORIES[0]), ensure_ascii=False)
    transport.register(component_url(CATEGORIES[0]), "broken", http_status=500)
    time.sleep(120)
    with pytest.raises(ValueError, match="HTTP 200"):
        manual(1)
    transport.register(component_url(CATEGORIES[0]), good)
    for n in range(2, 6):
        time.sleep(120)
        manual(n)
    time.sleep(120)
    with pytest.raises(VolumeComponentsCapacityError, match="request cap"):
        manual(6)
    assert sent.count("2026-12-23") == 21 and quota() == {"2026-12-23": 21}


def _fake_wall_clock(monkeypatch, origin: datetime, passed: list[float]) -> None:
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromisoformat((origin + timedelta(seconds=passed[0])).isoformat())

    monkeypatch.setattr(runner_module, "datetime", Clock)
    monkeypatch.setattr("collector_stack.bundle.datetime", Clock)


def test_a_manual_run_without_times_stays_ordered_across_a_lock_wait(tmp_path, test_hasher, monkeypatch):
    host, transport, runner = setup(tmp_path, test_hasher)
    passed = [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: passed[0])
    _fake_wall_clock(monkeypatch, at("23:59") + timedelta(seconds=59), passed)
    lock = runner_module._volume_components_lock

    def slow_lock(root):
        passed[0] += 1.05
        return lock(root)

    monkeypatch.setattr(runner_module, "_volume_components_lock", slow_lock)
    outcome = runner.run_volume_components(run_id="volume-components-manual", dates=[DAY], symbols_filter=SYMBOLS)
    manifest = outcome.bundle.manifest
    assert manifest["started_at"] == "2026-12-22T15:59:59Z"
    assert manifest["finished_at"] == "2026-12-22T16:00:00Z"  # after the responses, which follow the wait
    runner_module.verify_component_bundle_directory(outcome.bundle.bundle_dir)
    assert index(host) == ["volume-components-manual"]


def test_inverted_manual_times_are_refused_before_any_request(tmp_path, test_hasher):
    host, transport, runner = setup(tmp_path, test_hasher)
    with pytest.raises(CollectorConfigError, match="earlier than started_at"):
        runner.run_volume_components(run_id="volume-components-manual", dates=[DAY], symbols_filter=SYMBOLS,
                                     started_at=at("18:01"), finished_at=at("18:00"))
    assert transport.calls == [] and bundle_dirs(host) == []


@pytest.mark.parametrize("http_status, headers", [(403, {}), (429, {"Retry-After": "172800"})])
def test_a_refusal_just_after_midnight_keeps_its_day_and_full_deadline(
        tmp_path, test_hasher, monkeypatch, http_status, headers):
    transport = transport_with()
    transport.register(component_url(CATEGORIES[0]), "denied", http_status=http_status, headers=headers)
    host, _, runner = setup(tmp_path, test_hasher, transport)
    passed = [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: passed[0])
    request = transport.request

    def slow_request(url, **kwargs):
        passed[0] += 0.4
        return request(url, **kwargs)

    monkeypatch.setattr(transport, "request", slow_request)
    with pytest.raises(FetchAccessBlockedError):
        _manual(runner, "volume-components-manual", at("23:59") + timedelta(seconds=59.8))
    saved = runner.state_store.peek_source_state(KEY)
    assert saved.last_blocked_at == "2026-12-22T16:00:00.200000Z"

    later = [at("18:00", "2026-12-23")]
    if http_status == 429:
        assert saved.retry_at == "2026-12-24T16:00:00.200000Z"
        later.append(at("00:00", "2026-12-25"))
    for moment in later:
        with pytest.raises(runner_module.SourcePausedError):
            _manual(make_runner(host, transport, test_hasher), "volume-components-again", moment)
    assert len(transport.calls) == 1


def _manual_scope(runner, name: str, *, dates, started, finished, symbols=SYMBOLS):
    return runner.run_volume_components(
        run_id=f"volume-components-{name}", dates=dates, symbols_filter=symbols,
        started_at=started, finished_at=finished)


@pytest.mark.parametrize("alias", ["20261222", "2026/12/22", "2026.12.22", "115/12/22"])
def test_a_date_alias_shares_the_cap_of_its_trade_date(tmp_path, test_hasher, alias):
    codes = [str(n) for n in range(1200, 1400)]
    transport = transport_with()
    for category in CATEGORIES:
        template = ROWS[category][0]
        rows = [[code, *template[1:]] for code in codes]
        transport.register(component_url(category), json.dumps(report_payload(category, rows=rows), ensure_ascii=False))
    host, _, runner = setup(tmp_path, test_hasher, transport)
    later = at("18:00", "2026-12-23")
    for name in ("b1", "b2"):
        _manual_scope(runner, name, dates=[DAY], symbols=codes, started=later, finished=later)
    for bundle in bundle_dirs(host):
        (bundle / "manifest.json").write_text('{"items": []}', encoding="utf-8")
    calls = len(transport.calls)

    with pytest.raises(VolumeComponentsCapacityError):
        _manual_scope(runner, "b3", dates=[alias], symbols=codes, started=later, finished=later)
    assert len(transport.calls) <= calls + len(CATEGORIES)
    assert [p.name for p in bundle_dirs(host)] == ["volume-components-b1", "volume-components-b2"]


def test_date_aliases_are_one_request_and_one_scope_for_a_same_id_retry(tmp_path, test_hasher):
    host, transport, runner = setup(tmp_path, test_hasher)
    when = at("18:00")
    first = _manual_scope(runner, "alias", dates=[DAY, "20261222"], started=when, finished=when)
    assert len(transport.calls) == len(CATEGORIES)
    assert first.bundle.manifest["request_scope"]["dates"] == [DAY]

    (first.bundle.bundle_dir / ".publishing").touch()
    again = _manual_scope(runner, "alias", dates=["2026/12/22"], started=when, finished=when)
    assert again.status == "complete" and len(transport.calls) == len(CATEGORIES)


@pytest.mark.parametrize("bad", ["", "2026-13-01", "20261232", "yesterday"])
def test_a_date_that_is_not_a_calendar_date_is_refused_before_any_request(tmp_path, test_hasher, bad):
    host, transport, runner = setup(tmp_path, test_hasher)
    with pytest.raises(CollectorConfigError):
        _manual_scope(runner, "bad", dates=[DAY, bad], started=at("18:00"), finished=at("18:00"))
    assert transport.calls == [] and bundle_dirs(host) == []


@pytest.mark.parametrize("stamp", [
    "2026-12-23T00:05:00+08:00",
    datetime.fromisoformat("2026-12-23T00:05:00+08:00"),
])
def test_an_offset_timestamp_publishes_on_its_utc_date_and_verifies(tmp_path, test_hasher, stamp):
    host, transport, runner = setup(tmp_path, test_hasher)
    written = _manual_scope(runner, "offset", dates=[DAY], started=stamp, finished=stamp).bundle

    assert written.date == "2026-12-22" == written.bundle_dir.parent.name
    assert written.manifest["finished_at"] == "2026-12-22T16:05:00Z"
    runner_module.verify_component_bundle_directory(
        written.bundle_dir, index_path=host / "bundles" / "index.json")
    (written.bundle_dir / ".publishing").touch()
    assert _manual_scope(runner, "offset", dates=[DAY], started=stamp, finished=stamp).status == "complete"
    assert len(transport.calls) == len(CATEGORIES)
    packed = pack_bundles(host, sources=(SOURCE,), min_age_days=30, max_bundles=5, max_seconds=60,
                          now=at("18:00", "2027-01-30"))
    assert packed.packed_count == 1 and packed.failed_count == 0


@pytest.mark.parametrize("started, finished", [
    (("23:59", DAY), ("00:06", "2026-12-23")),  # started before the refused day, sent on it
    (("23:59", DAY), ("23:59", DAY)),  # a stale clock, from before the refusal
    (("00:06", "2026-12-23"), ("00:06", "2026-12-23")),
])
def test_a_refusal_blocks_by_the_day_a_request_would_be_sent(tmp_path, test_hasher, frozen_clock, started, finished):
    transport = transport_with()
    transport.register(component_url(CATEGORIES[0]), "denied", http_status=403)
    host, _, runner = setup(tmp_path, test_hasher, transport)
    refused = at("00:05", "2026-12-23")
    with pytest.raises(FetchAccessBlockedError):
        _manual_scope(runner, "first", dates=[DAY], started=refused, finished=refused)
    before = runner.state_store.peek_source_state(KEY).to_dict()

    with pytest.raises(runner_module.SourcePausedError):
        _manual_scope(make_runner(host, transport, test_hasher), "second", dates=[DAY],
                started=at(*started), finished=at(*finished))
    assert len(transport.calls) == 1
    assert runner.state_store.peek_source_state(KEY).to_dict() == before


def test_a_tick_replayed_for_an_earlier_day_cannot_reset_a_later_days_quota(tmp_path, test_hasher, frozen_clock):
    transport = _two_day_transport()
    host, _, runner = setup(tmp_path, test_hasher, transport)
    for n in range(6):
        when = at(f"18:{n}0", "2026-12-23")
        _manual_scope(runner, f"m{n}", dates=[DAY], started=when, finished=when)

    assert capture(make_runner(host, transport, test_hasher), "18:00") == "failed:VolumeComponentsCapacityError"
    assert capture(runner, "19:20", "2026-12-23") == "failed:VolumeComponentsCapacityError"

    assert len(transport.calls) == 24
    assert runner.state_store.get_daily_quota_usage(KEY, "2026-12-23") == 24


def test_a_tick_replayed_for_an_earlier_day_cannot_overwrite_a_later_days_snapshot(tmp_path, test_hasher):
    transport = _two_day_transport()
    transport.register(component_url(CATEGORIES[0], "2026-12-23"), "error", http_status=500)
    host, _, runner = setup(tmp_path, test_hasher, transport)
    assert capture(runner, "18:00") == "captured"
    for clock in ("18:00", "18:20", "18:40", "19:00", "19:20", "19:40", "20:00"):
        capture(runner, clock, "2026-12-23")
    newer, published = status(host), (host / "status.json").read_bytes()
    assert (newer["state"], newer["attempt_count"]) == ("gave_up", 6)

    assert capture(make_runner(host, transport, test_hasher), "18:00") == "already_captured"

    assert (host / "status.json").read_bytes() == published
    assert runner.state_store.close_capture_status()[KEY] == newer
    assert capture(runner, "20:20", "2026-12-23") == "gave_up"
    assert len(transport.calls) == 4 + 6


def test_a_stale_tick_for_an_uncaptured_day_sends_nothing_once_a_later_day_is_stored(tmp_path, test_hasher):
    host, transport, runner = setup(tmp_path, test_hasher, symbols=None)
    assert capture(runner, "18:00", "2026-12-23") == "not_configured"
    list_symbols(host)

    assert capture(runner, "18:00") == "gave_up"

    assert transport.calls == []
    assert status(host)["trade_date"] == "2026-12-23"


def test_the_state_store_never_replaces_a_later_days_snapshot(tmp_path):
    store = runner_module.CollectorStateStore(tmp_path / "state.json")
    assert store.record_close_capture(SOURCE, {"trade_date": "2026-12-23", "attempt_count": 2})

    assert not store.record_close_capture(SOURCE, {"trade_date": DAY, "attempt_count": 0})

    assert store.close_capture_status()[SOURCE] == {"trade_date": "2026-12-23", "attempt_count": 2}


def _price_429(runner) -> None:
    """Another process's price run is told to back off for three days."""
    runner.state_store.record_run_outcome(
        source_id=SOURCE, run_id="price", finished_at="2026-12-22T10:00:00Z",
        policy_hash=runner.config.get_source(SOURCE).policy_hash,
        block_reason="http_429: rate limited", retry_after="259200", http_status=429)


@pytest.mark.parametrize("sent_before_the_refusal", [0, 1])
def test_a_price_pause_recorded_mid_run_stops_every_later_request(
        tmp_path, test_hasher, monkeypatch, frozen_clock, sent_before_the_refusal):
    host, transport, runner = setup(tmp_path, test_hasher)
    other = make_runner(host, transport, test_hasher)
    if sent_before_the_refusal:
        send = transport.request

        def send_then_refuse(url, **kwargs):
            response = send(url, **kwargs)
            _price_429(other)
            return response

        monkeypatch.setattr(transport, "request", send_then_refuse)
    else:
        scan = runner_module._volume_components_date_usage

        def refuse_during_scan(*args):
            _price_429(other)
            return scan(*args)

        monkeypatch.setattr(runner_module, "_volume_components_date_usage", refuse_during_scan)

    assert capture(runner, "18:00") == "failed:SourcePausedError"

    assert len(transport.calls) == sent_before_the_refusal and bundle_dirs(host) == []
    assert status(host)["attempt_count"] == sent_before_the_refusal
    assert runner.state_store.get_daily_quota_usage(KEY, DAY) == sent_before_the_refusal
    price = runner.state_store.peek_source_state(SOURCE)
    assert price.paused and price.retry_at.startswith("2026-12-25T10:00")


def test_a_403_then_429_pause_without_a_deadline_refuses_until_one_is_set(tmp_path, test_hasher, frozen_clock):
    """The state the earlier collector wrote; the recovery is recorded in the task evidence."""
    host, transport, runner = setup(tmp_path, test_hasher, _two_day_transport())
    state_file = runner.state_store.state_file
    entry = {
        "source_id": SOURCE, "consecutive_blocks": 2, "paused": True, "paused_reason": "blocked",
        "paused_policy_hash": "earlier-policy", "last_run_id": "old", "last_run_at": "2026-12-20T10:00:00Z",
        "last_status": "paused", "block_history": ["http_403: denied", "http_429: slow down"], "retry_at": None,
    }
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps({"sources": {SOURCE: entry}, "quotas": {}}), encoding="utf-8")
    assert capture(runner, "18:00") == "failed:CollectorStateError"

    entry["retry_at"] = "2026-12-23T10:00:00Z"
    state_file.write_text(json.dumps({"sources": {SOURCE: entry}, "quotas": {}}), encoding="utf-8")
    assert capture(runner, "18:20") == "failed:SourcePausedError"
    assert transport.calls == []
    assert capture(runner, "18:00", "2026-12-23") == "captured"  # deadline passed and the policy changed


@pytest.mark.parametrize("new_day_full", [False, True])
def test_a_slow_first_attempt_record_cannot_carry_a_request_past_midnight_uncounted(
        tmp_path, test_hasher, monkeypatch, new_day_full):
    host, transport, runner = setup(tmp_path, test_hasher)
    _, passed, sent = _clocked(monkeypatch, transport)
    record = runner.state_store.record_close_capture
    slowed: list[int] = []

    def slow_record(source_id, snapshot):
        stored = record(source_id, snapshot)
        if snapshot.get("attempt_count") == 1 and not slowed:
            slowed.append(snapshot["attempt_count"])
            passed[0] += 3
            if new_day_full:
                assert runner.state_store.reserve_daily_units(KEY, "2026-12-23", 24, 24)
        return stored

    monkeypatch.setattr(runner.state_store, "record_close_capture", slow_record)
    # The 23:00 tick reaches its first request at 23:59:58.
    result = capture_volume_components(runner, now=at("23:00"), clock_start=-3598.0)

    assert slowed == [1] and status(host)["attempt_count"] == 1
    if new_day_full:
        assert result.sources[KEY] == "failed:VolumeComponentsCapacityError" and sent == []
    else:
        assert result.sources[KEY] == "captured" and sent == ["2026-12-23"] * 4
        assert runner.state_store.get_daily_quota_usage(KEY, "2026-12-23") == 4


def test_the_first_attempt_is_recorded_in_the_transaction_that_checked_the_price_pause(
        tmp_path, test_hasher, monkeypatch, frozen_clock):
    host, transport, runner = setup(tmp_path, test_hasher)
    record = runner.state_store.record_close_capture
    held: list[int] = []

    def watched_record(source_id, snapshot):
        if snapshot.get("attempt_count") == 1 and not held and "state" not in snapshot:
            held.append(runner.state_store._lock_depth)  # this call's own lock is not taken yet
        return record(source_id, snapshot)

    monkeypatch.setattr(runner.state_store, "record_close_capture", watched_record)

    assert capture(runner, "18:00") == "captured"

    assert held == [1]


def test_a_replayed_tick_of_an_earlier_day_keeps_the_price_cooldown_and_host_status(tmp_path, test_hasher):
    transport, calls = price_transport({"twse": False, "tpex": False})
    runner = make_runner(tmp_path, transport, test_hasher)
    source = CLOSE_CAPTURE_SOURCES[0]

    def tick(day: str) -> str:
        return capture_same_day_close(
            runner, now=at("18:00", day), sources=(source,), sleep_fn=lambda _s: None).sources[source]

    assert tick("2026-12-23") == "retry:no_data_for_date"
    published = (tmp_path / "status.json").read_bytes()

    assert [tick(DAY) for _ in range(3)] == ["gave_up"] * 3

    assert len(calls) == 1 and (tmp_path / "status.json").read_bytes() == published
    assert tick("2026-12-23") == "retry:late_cooldown"
    assert len(calls) == 1


@pytest.mark.parametrize("manual", [False, True])
def test_rows_are_dated_when_their_response_arrived(tmp_path, test_hasher, monkeypatch, manual):
    host, transport, runner = setup(tmp_path, test_hasher)
    passed = [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: passed[0])
    send = transport.request

    def slow_send(*args, **kwargs):
        passed[0] += 7.0
        return send(*args, **kwargs)

    monkeypatch.setattr(transport, "request", slow_send)
    if manual:
        runner.run_volume_components(run_id="volume-components-manual", dates=[DAY], symbols_filter=SYMBOLS,
                                     started_at=at("18:00"), finished_at=at("18:00"))
    else:
        assert capture(runner, "18:00") == "captured"

    (bundle,) = bundle_dirs(host)
    rows = [json.loads(line) for line in (bundle / "items.jsonl").read_text(encoding="utf-8").splitlines()]
    assert sorted({r["fetched_at"] for r in rows}) == [f"2026-12-22T10:00:{s:02d}Z" for s in (7, 14, 21, 28)]
    manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["finished_at"] == "2026-12-22T10:00:28Z"
    assert manifest["started_at"] == "2026-12-22T10:00:00Z"
    runner_module.verify_component_bundle_directory(bundle)


# ---- nothing unverified is published, and a price refusal is dated when it arrives -------------------


@pytest.mark.parametrize("manual", [False, True])
@pytest.mark.parametrize("damage", ["volume", "source_rows", "fetched_at"])
def test_an_unverifiable_collection_is_not_published_and_a_later_run_publishes_once(
        tmp_path, test_hasher, monkeypatch, manual, damage):
    host, _, runner = setup(tmp_path, test_hasher)
    spider = runner_module.TwseDailyPriceHistorySpider
    collect = spider.collect_volume_components

    def broken(self, **kwargs):
        first, *rest = collect(self, **kwargs)
        if damage == "fetched_at":
            return [replace(first, fetched_at="2026-12-22T09:00:00Z", published_at=None), *rest]
        record = json.loads(first.raw_bytes)
        record.pop(damage)
        return [replace(first, raw_bytes=json.dumps(record).encode("utf-8")), *rest]

    def collect_once(run_id: str) -> None:
        runner.run_volume_components(run_id=run_id, dates=[DAY], symbols_filter=SYMBOLS,
                                     started_at=at("18:00"), finished_at=at("18:00"))

    monkeypatch.setattr(spider, "collect_volume_components", broken)
    if manual:
        with pytest.raises(runner_module.BundleIntegrityError):
            collect_once("volume-components-manual")
    else:
        assert capture(runner, "18:00") == "failed:BundleIntegrityError"
    assert not bundle_dirs(host) and not (host / "bundles" / "index.json").exists()

    monkeypatch.setattr(spider, "collect_volume_components", collect)
    if manual:
        collect_once("volume-components-manual")
        assert index(host) == ["volume-components-manual"]
    else:
        assert capture(runner, "18:20") == "captured"
        assert capture(runner, "18:40") == "already_captured"
        assert index(host) == [RUN_ID]
    (bundle,) = bundle_dirs(host)
    runner_module.verify_component_bundle_directory(bundle)


def test_a_late_price_refusal_is_dated_when_it_arrived(tmp_path, test_hasher, monkeypatch):
    transport = _two_day_transport()
    spider = runner_module.TwseDailyPriceHistorySpider
    transport.register(spider.build_date_url(DAY), "slow down", http_status=429,
                       headers={"Retry-After": "86400"})
    host, _, runner = setup(tmp_path, test_hasher, transport)
    passed = [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: passed[0])
    send = transport.request

    def slow_send(*args, **kwargs):
        passed[0] += 20.0
        return send(*args, **kwargs)

    monkeypatch.setattr(transport, "request", slow_send)
    capture_same_day_close(runner, now=at("18:00"), sources=(SOURCE,))
    before = runner.state_store.peek_source_state(SOURCE).to_dict()
    assert before["retry_at"] == "2026-12-23T10:00:20Z" and len(transport.calls) == 1

    restarted = make_runner(host, transport, test_hasher)
    assert capture(restarted, "18:00", "2026-12-23") == "failed:SourcePausedError"
    assert len(transport.calls) == 1 and status(host)["attempt_count"] == 0
    assert restarted.state_store.peek_source_state(SOURCE).to_dict() == before


@pytest.mark.parametrize("still_listed", [True, False])
def test_a_short_archive_retention_never_shortens_the_components_retention(tmp_path, test_hasher, still_listed):
    host, _, runner = setup(tmp_path, test_hasher)
    assert capture(runner, "18:00") == "captured"
    (bundle,) = bundle_dirs(host)
    other = bundle.parent / "close-run"
    other.mkdir()
    (other / "manifest.json").write_text("{}", encoding="utf-8")
    (other / "raw.zip").touch()
    pack_bundles(host, sources=(SOURCE,), min_age_days=30, max_bundles=5, max_seconds=60,
                 now=at("18:00") + timedelta(days=31))
    sources = (SOURCE,) if still_listed else ()

    def prune(days: int):
        return prune_bundles(host, archive_sources=sources, archive_retention_days=90,
                             now=at("18:00") + timedelta(days=days))

    for days in (91, 729):
        prune(days)
        assert bundle.is_dir() and index(host) == [RUN_ID]
    assert not other.exists()  # the other runs keep the configured, shorter rule
    assert bundle in prune(731).removed and index(host) == []
