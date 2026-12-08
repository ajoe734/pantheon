"""Overview cockpit: a remembered section newer than the response snapshot is a completed value.

BFF-COCKPIT-LASTGOOD-AFTER-SNAPSHOT-20261208. Runs on the calibrated hosted-shape
control-room fixture (real row shapes); every composed body is also passed to
check() of acceptance/probes/cockpit-roster-under-concurrent-reads.
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

import pytest

from services.control_plane.bff.management_read_models import service as msvc
from services.control_plane.bff.tests import test_cockpit_hosted_scale_routes as hs
from services.control_plane.bff.tests.test_control_room_slim_views import AUTH, get

calibrated_control_room_client = hs.calibrated_control_room_client
OVERVIEW = "/bff/management/cockpit?view=overview"
FOUR = ("trading_pulse", "today", "attention", "capital_snapshot")
CHAIN = ("trading_pulse", "today", "attention")


def _load_probe():
    path = next(p for p in Path(__file__).resolve().parents
                if (p / "acceptance/probes/cockpit-roster-under-concurrent-reads").is_file()
                ) / "acceptance/probes/cockpit-roster-under-concurrent-reads"
    loader = SourceFileLoader("cockpit_roster_probe_newer_than_snapshot", str(path))
    module = module_from_spec(spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


PROBE = _load_probe()


def _stored():
    return {k[3]: v[1] for k, v in msvc._COCKPIT_SECTION_LAST_GOOD.entries.items()}


def _wait(predicate, timeout=15.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def _idle():
    return _wait(lambda: not msvc._COCKPIT_CONTINUATIONS, 30.0)


def _iso(dt):
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _shift_known(delta_seconds):
    for entry in _stored().values():
        entry["last_known_at"] = _iso(datetime.now(timezone.utc) + timedelta(seconds=delta_seconds))


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    assert _idle()
    msvc._COCKPIT_SECTION_LAST_GOOD.clear()
    monkeypatch.setenv("PANTHEON_BFF_COCKPIT_READ_TIMEOUT_SECONDS", "1.0")
    monkeypatch.delenv(msvc._COCKPIT_GRACE_ENV, raising=False)
    yield
    _idle()
    msvc._COCKPIT_SECTION_LAST_GOOD.clear()


def _assert_probe_clean(body):
    result = PROBE.check(body)
    assert not [f for f in result["failed"] if "last_good" in f], result["failed"]
    surfaces = body["meta"]["surfaces"]
    snap = PROBE._parse_ts(body["meta"]["snapshot_at"])
    for name in FOUR:
        staleness = (surfaces.get(name) or {}).get("staleness")
        if isinstance(staleness, dict):
            assert PROBE._parse_ts(staleness["last_known_at"]) <= snap, (name, staleness)


def _assert_completed(body, names=CHAIN):
    meta = body["meta"]
    for name in names:
        assert name not in meta["last_good_sections"], name
        assert name not in body["data"]["incomplete_sections"], name
        surface = meta["surfaces"][name]
        assert "staleness" not in surface and surface.get("status") != "degraded" or surface.get("staleness") is None, surface
    _assert_probe_clean(body)


def _cut_pulse(server, monkeypatch, before=None, delay=2.0):
    original = server.cockpit_service.get_trading_pulse
    calls = []

    def slow(*args, **kwargs):
        calls.append(1)
        result = original(*args, **kwargs)
        if before is not None:
            before()
        time.sleep(delay)
        return result

    monkeypatch.setattr(server.cockpit_service, "get_trading_pulse", slow)
    return calls


def _warm(client):
    first = get(client, OVERVIEW)
    assert first["meta"]["last_good_sections"] == [] and not first["data"]["incomplete_sections"]
    assert set(FOUR) <= set(_stored())
    return first


def test_value_remembered_after_snapshot_by_own_late_section_is_completed(calibrated_control_room_client, monkeypatch):
    client, server = calibrated_control_room_client
    first = _warm(client)
    hs._clear_all_caches(server)
    _cut_pulse(server, monkeypatch, before=lambda: _shift_known(0.0))
    time.sleep(0.01)
    body = client.get(OVERVIEW, headers=AUTH).json()
    assert body["meta"]["last_good_sections"] == []
    _assert_completed(body)
    assert body["data"]["trading_pulse"]["rankings"] == first["data"]["trading_pulse"]["rankings"]
    assert body["data"]["today"]["items"] == first["data"]["today"]["items"]


def test_value_remembered_after_snapshot_by_concurrent_same_credential_read(calibrated_control_room_client, monkeypatch):
    # The hosted route serialises same-credential overview reads, so a concurrent
    # read's completion is applied from another thread through the same store
    # entries (real values from the warm read) while this request is cut.
    client, server = calibrated_control_room_client
    _warm(client)
    hs._clear_all_caches(server)
    started = threading.Event()
    remembered = threading.Event()

    def concurrent_read_completes():
        assert started.wait(10)
        time.sleep(0.05)
        _shift_known(0.0)
        remembered.set()

    thread = threading.Thread(target=concurrent_read_completes)
    thread.start()
    _cut_pulse(server, monkeypatch, before=started.set)
    body = client.get(OVERVIEW, headers=AUTH).json()
    thread.join(timeout=30)
    assert remembered.is_set()
    assert not set(CHAIN) & set(body["data"]["incomplete_sections"])
    _assert_completed(body)


def test_value_remembered_after_snapshot_by_background_continuation(calibrated_control_room_client, monkeypatch):
    client, server = calibrated_control_room_client
    hs._clear_all_caches(server)
    original = server.cockpit_service.get_trading_pulse
    release = threading.Event()
    state = {"n": 0}

    def pulse(*args, **kwargs):
        state["n"] += 1
        if state["n"] == 1:
            result = original(*args, **kwargs)
            assert release.wait(30)
            return result
        # Second request: let the first request's continuation finish, then be cut.
        release.set()
        assert _wait(lambda: set(CHAIN) <= set(_stored()))
        time.sleep(2.5)
        return original(*args, **kwargs)

    monkeypatch.setattr(server.cockpit_service, "get_trading_pulse", pulse)
    first = client.get(OVERVIEW, headers=AUTH).json()
    assert set(CHAIN) <= set(first["data"]["incomplete_sections"])
    body = client.get(OVERVIEW, headers=AUTH).json()
    assert _idle()
    _assert_completed(body)


def test_value_remembered_before_snapshot_keeps_round_eight_label(calibrated_control_room_client, monkeypatch):
    client, server = calibrated_control_room_client
    _warm(client)
    _shift_known(-20.0)
    hs._clear_all_caches(server)
    _cut_pulse(server, monkeypatch)
    body = client.get(OVERVIEW, headers=AUTH).json()
    meta = body["meta"]
    assert set(meta["last_good_sections"]) >= set(CHAIN)
    for name in CHAIN:
        surface = meta["surfaces"][name]
        assert surface["status"] == "degraded"
        assert surface["staleness"]["served_from"] == "cache"
        assert surface["staleness"]["last_known_at"] == _stored()[name]["last_known_at"]
        assert name not in body["data"]["incomplete_sections"]
    assert "runtime_health" not in meta["last_good_sections"]
    _assert_probe_clean(body)
    assert PROBE.check(body)["passed"] is True or all("last_good" not in f for f in PROBE.check(body)["failed"])


def test_value_exactly_at_snapshot_is_still_labelled(monkeypatch):
    msvc._COCKPIT_SECTION_LAST_GOOD.clear()
    when = datetime.now(timezone.utc).replace(microsecond=0)
    value = {"meta": {"surfaces": {"today": {"status": "ok", "source": "persona_cycle_owner"}}}, "items": []}
    key = ("caller-digest", None, "overview", "today")
    monkeypatch.setattr(msvc, "_cockpit_last_good_key", lambda view, name: key)
    msvc._COCKPIT_SECTION_LAST_GOOD.remember(key, {
        "value": value, "last_known_at": _iso(when), "stored_at": msvc._COCKPIT_SECTION_LAST_GOOD.clock(),
    })
    labelled = msvc._cockpit_last_good_section("overview", "today", _iso(when))
    assert labelled["meta"]["surfaces"]["today"]["staleness"]["served_from"] == "cache"
    newer = msvc._cockpit_last_good_section("overview", "today", _iso(when - timedelta(seconds=1)))
    assert "staleness" not in newer["meta"]["surfaces"]["today"]


def test_default_cockpit_without_view_is_unchanged(calibrated_control_room_client):
    client, _ = calibrated_control_room_client
    body = get(client, "/bff/management/cockpit")
    assert "last_good_sections" not in body["meta"] or body["meta"]["last_good_sections"] == []
