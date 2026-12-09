"""Overview cockpit serves a section's last complete value when its read misses the budget.

Runs on the calibrated hosted-shape control-room fixture (real row shapes).
"""
from __future__ import annotations

import copy
import time

import pytest

from services.control_plane.bff.core import owner_reads as reads
from services.control_plane.bff.management_read_models import service as msvc
from services.control_plane.bff.tests import test_cockpit_hosted_scale_routes as hs
from services.control_plane.bff.tests import test_pm12_request_scoped_reads as source
from services.control_plane.bff.tests.test_control_room_slim_views import AUTH, get

calibrated_control_room_client = hs.calibrated_control_room_client
OVERVIEW = "/bff/management/cockpit?view=overview"
CACHED = ("trading_pulse", "today", "attention", "capital_snapshot")


SLOW_PULSE_SECONDS = 1.5
_slow_started = []


@pytest.fixture(autouse=True)
def _fresh_store(monkeypatch):
    msvc._COCKPIT_SECTION_LAST_GOOD.clear()
    _slow_started.clear()
    monkeypatch.setenv("PANTHEON_BFF_COCKPIT_READ_TIMEOUT_SECONDS", "0.5")
    yield
    # A late computation keeps running after its response; let it finish so it
    # cannot store into the next test's store.
    if _slow_started:
        time.sleep(max(0.0, _slow_started[-1] + SLOW_PULSE_SECONDS + 0.5 - time.monotonic()))
    msvc._COCKPIT_SECTION_LAST_GOOD.clear()


def _slow_pulse(server, monkeypatch, delay=SLOW_PULSE_SECONDS):
    original = server.cockpit_service.get_trading_pulse

    def slow(*args, **kwargs):
        _slow_started.append(time.monotonic())
        # Read first so the roster is complete, then finish after the deadline.
        result = original(*args, **kwargs)
        time.sleep(delay)
        return result

    monkeypatch.setattr(server.cockpit_service, "get_trading_pulse", slow)


def _next_second():
    """Cross into a new whole second so remembered values predate the next snapshot_at
    (BFF-COCKPIT-LASTGOOD-AFTER-SNAPSHOT-20261208: a value newer than the snapshot is a completed value)."""
    time.sleep(1.0 - (time.time() % 1.0) + 0.02)


def _slow_read(client, server, monkeypatch, headers=AUTH):
    _next_second()
    hs._clear_all_caches(server)
    _slow_pulse(server, monkeypatch)
    response = client.get(OVERVIEW, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def test_timed_out_pulse_and_dependents_served_from_last_good(calibrated_control_room_client, monkeypatch):
    client, server = calibrated_control_room_client
    monkeypatch.setenv("PANTHEON_BFF_COCKPIT_READ_TIMEOUT_SECONDS", "30")
    first = get(client, OVERVIEW)
    assert not first["data"]["incomplete_sections"] and first["meta"]["last_good_sections"] == []
    monkeypatch.setenv("PANTHEON_BFF_COCKPIT_READ_TIMEOUT_SECONDS", "0.5")
    body = _slow_read(client, server, monkeypatch)
    meta = body["meta"]
    assert meta["partial"] is True
    assert set(meta["last_good_sections"]) >= {"trading_pulse", "today", "attention"}
    assert not set(meta["last_good_sections"]) & set(body["data"]["incomplete_sections"])
    for name in ("trading_pulse", "today", "attention"):
        surface = meta["surfaces"][name]
        assert surface["status"] == "degraded"
        assert surface["staleness"]["served_from"] == "cache"
        assert surface["staleness"]["last_known_at"]
    assert body["data"]["trading_pulse"]["rankings"] == first["data"]["trading_pulse"]["rankings"]
    assert body["data"]["today"]["items"] == first["data"]["today"]["items"]
    # Health is never served from the store.
    assert "runtime_health" not in msvc._COCKPIT_LAST_GOOD_SECTIONS
    assert "staleness" not in meta["surfaces"]["runtime_health"]
    assert "runtime_health" not in meta["last_good_sections"]


def test_without_last_good_section_stays_unavailable(calibrated_control_room_client, monkeypatch):
    client, server = calibrated_control_room_client
    body = _slow_read(client, server, monkeypatch)
    assert "trading_pulse" in body["data"]["incomplete_sections"]
    assert body["meta"]["last_good_sections"] == []
    assert body["meta"]["surfaces"]["trading_pulse"]["reason"] == "read_timeout"


def test_late_computation_is_stored_for_next_timed_out_read(calibrated_control_room_client, monkeypatch):
    client, server = calibrated_control_room_client
    cold = _slow_read(client, server, monkeypatch)
    assert "trading_pulse" in cold["data"]["incomplete_sections"]
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not any(
        key[3] == "trading_pulse" for key in msvc._COCKPIT_SECTION_LAST_GOOD.entries
    ):
        time.sleep(0.05)
    hs._clear_all_caches(server)
    _next_second()
    warm = client.get(OVERVIEW, headers=AUTH).json()
    assert warm["meta"]["surfaces"]["trading_pulse"]["staleness"]["served_from"] == "cache"
    assert "trading_pulse" in warm["meta"]["last_good_sections"]


def test_value_older_than_max_age_is_not_served(calibrated_control_room_client, monkeypatch):
    client, server = calibrated_control_room_client
    monkeypatch.setenv("PANTHEON_BFF_COCKPIT_READ_TIMEOUT_SECONDS", "30")
    get(client, OVERVIEW)
    monkeypatch.setenv("PANTHEON_BFF_COCKPIT_READ_TIMEOUT_SECONDS", "0.5")
    monkeypatch.setenv(msvc._COCKPIT_LAST_GOOD_MAX_AGE_ENV, "0.2")
    time.sleep(0.3)
    body = _slow_read(client, server, monkeypatch)
    assert body["meta"]["last_good_sections"] == []
    assert body["meta"]["surfaces"]["trading_pulse"]["reason"] == "read_timeout"


def test_other_caller_is_never_served_first_callers_value(calibrated_control_room_client, monkeypatch):
    client, server = calibrated_control_room_client
    monkeypatch.setenv("PANTHEON_BFF_COCKPIT_READ_TIMEOUT_SECONDS", "30")
    get(client, OVERVIEW)
    monkeypatch.setenv("PANTHEON_BFF_COCKPIT_READ_TIMEOUT_SECONDS", "0.5")
    other = {"Authorization": source._make_auth_header(roles=("read_only", "operator"))}
    body = _slow_read(client, server, monkeypatch, headers=other)
    assert body["meta"]["last_good_sections"] == []


def test_key_is_digest_and_partitioned_by_tenant_and_view():
    token = reads.authorization.set("Bearer secret-token")
    tenant = reads.selected_tenant.set("tenant-a")
    try:
        key_a = msvc._cockpit_last_good_key("overview", "today")
        reads.selected_tenant.set("tenant-b")
        key_b = msvc._cockpit_last_good_key("overview", "today")
        assert msvc._cockpit_last_good_key(None, "today") is None
        assert msvc._cockpit_last_good_key("overview", "runtime_health") is None
    finally:
        reads.selected_tenant.reset(tenant)
        reads.authorization.reset(token)
    assert key_a != key_b
    assert "secret-token" not in repr(key_a)


@pytest.mark.parametrize("surface", [
    {"status": "unavailable", "source": "error", "reason": "section_error"},
    {"status": "unavailable", "source": "incomplete_read", "reason": "read_timeout"},
    {"status": "degraded", "source": "x", "reason": "capital_read_error"},
])
def test_failures_are_never_remembered_and_never_replace(surface):
    token = reads.authorization.set("Bearer t")
    try:
        good = {"data": 1, "meta": {"surfaces": {"today": {"status": "ok", "source": "s"}}}}
        msvc._cockpit_remember_section("overview", "today", good)
        msvc._cockpit_remember_section("overview", "today", {"meta": {"surfaces": {"today": surface}}})
        served = msvc._cockpit_last_good_section("overview", "today")
        assert served["data"] == 1
        # A real data state is remembered unchanged.
        real = {"data": 2, "meta": {"surfaces": {"today": {"status": "degraded", "source": "s", "reason": "no_current_session_valuation"}}}}
        msvc._cockpit_remember_section("overview", "today", real)
        served = msvc._cockpit_last_good_section("overview", "today")
        assert served["data"] == 2 and served["meta"]["surfaces"]["today"]["reason"] == "no_current_session_valuation"
    finally:
        reads.authorization.reset(token)


def test_served_value_mutation_never_changes_remembered(calibrated_control_room_client, monkeypatch):
    client, server = calibrated_control_room_client
    monkeypatch.setenv("PANTHEON_BFF_COCKPIT_READ_TIMEOUT_SECONDS", "30")
    get(client, OVERVIEW)
    snapshot = {k: copy.deepcopy(v[1]) for k, v in msvc._COCKPIT_SECTION_LAST_GOOD.entries.items()}
    assert {k[3] for k in snapshot} == set(CACHED)
    token = reads.authorization.set(AUTH["Authorization"])
    try:
        for name in CACHED:
            served = msvc._cockpit_last_good_section("overview", name)
            served["meta"]["surfaces"].clear()
            served["poison"] = True
    finally:
        reads.authorization.reset(token)
    after = {k: v[1] for k, v in msvc._COCKPIT_SECTION_LAST_GOOD.entries.items()}
    assert after == snapshot


def test_default_cockpit_unchanged(calibrated_control_room_client):
    client, _ = calibrated_control_room_client
    body = get(client, "/bff/management/cockpit")
    assert "last_good_sections" not in body["meta"]
    assert not msvc._COCKPIT_SECTION_LAST_GOOD.entries


def test_failed_runtime_bindings_read_does_not_replace_remembered_pulse(calibrated_control_room_client, monkeypatch):
    client, server = calibrated_control_room_client
    monkeypatch.setenv("PANTHEON_BFF_COCKPIT_READ_TIMEOUT_SECONDS", "30")
    first = get(client, OVERVIEW)
    good_rankings = first["data"]["trading_pulse"]["rankings"]
    assert good_rankings
    hs._clear_all_caches(server)
    store = server.cockpit_service._resolve_store()

    def boom(*args, **kwargs):
        raise TimeoutError("bindings")

    monkeypatch.setattr(store, "list_runtime_bindings", boom, raising=False)
    get(client, OVERVIEW)
    pulses = [v[1]["value"] for k, v in msvc._COCKPIT_SECTION_LAST_GOOD.entries.items() if k[3] == "trading_pulse"]
    assert len(pulses) == 1
    stored = pulses[0].get("data", pulses[0])
    assert stored["rankings"] == good_rankings


def test_last_good_response_is_not_retained_by_cockpit_snapshots():
    body = {"data": {}, "meta": {"last_good_sections": ["capital_snapshot"]}}
    assert reads._is_unretainable_snapshot(body) is True
    assert reads._is_unretainable_snapshot({"data": {}, "meta": {"last_good_sections": []}}) is False


def test_max_age_default_cap_and_zero(monkeypatch):
    env = msvc._COCKPIT_LAST_GOOD_MAX_AGE_ENV
    monkeypatch.delenv(env, raising=False)
    assert msvc._cockpit_last_good_max_age() == 300.0
    monkeypatch.setenv(env, "99999")
    assert msvc._cockpit_last_good_max_age() == 600.0
    monkeypatch.setenv(env, "0")
    assert msvc._cockpit_last_good_max_age() == 0.0


def test_unavailable_operator_scope_pulse_is_not_remembered(monkeypatch):
    monkeypatch.setattr(msvc, "_cockpit_last_good_key", lambda v, n: ("k", None, v, n))
    msvc._COCKPIT_SECTION_LAST_GOOD.clear()
    bad = {"summary": {"operator_scope": {"status": "unavailable"}}, "rankings": [],
           "meta": {"surfaces": {"management_trading_pulse": {"status": "degraded"}}}}
    msvc._cockpit_remember_section("overview", "trading_pulse", bad)
    assert not msvc._COCKPIT_SECTION_LAST_GOOD.entries
