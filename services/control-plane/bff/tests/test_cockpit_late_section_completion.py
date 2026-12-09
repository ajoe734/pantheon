"""Overview cockpit finishes cut sections after the response (BFF-COCKPIT-LATE-SECTION-COMPLETION-20261208).

Runs on the calibrated hosted-shape control-room fixture (real row shapes).
"""
from __future__ import annotations

import time

import pytest

from services.control_plane.bff.core import owner_reads as reads
from services.control_plane.bff.management_read_models import service as msvc
from services.control_plane.bff.tests import test_cockpit_hosted_scale_routes as hs
from services.control_plane.bff.tests import test_pm12_request_scoped_reads as source
from services.control_plane.bff.tests.test_control_room_slim_views import AUTH, get

calibrated_control_room_client = hs.calibrated_control_room_client
OVERVIEW = "/bff/management/cockpit?view=overview"
FOUR = ("trading_pulse", "today", "attention", "capital_snapshot")
PULSE_SECONDS = 1.2


def _stored_names():
    return {key[3] for key in msvc._COCKPIT_SECTION_LAST_GOOD.entries}


def _wait(predicate, timeout=15.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def _idle():
    return _wait(lambda: not msvc._COCKPIT_CONTINUATIONS, 30.0)


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    assert _idle()
    msvc._COCKPIT_SECTION_LAST_GOOD.clear()
    monkeypatch.setenv("PANTHEON_BFF_COCKPIT_READ_TIMEOUT_SECONDS", "0.5")
    monkeypatch.delenv(msvc._COCKPIT_GRACE_ENV, raising=False)
    yield
    _idle()
    msvc._COCKPIT_SECTION_LAST_GOOD.clear()


def _slow_pulse(server, monkeypatch, delay=PULSE_SECONDS, owner_read_after=False):
    original = server.cockpit_service.get_trading_pulse
    seen = {"post_deadline_read": None}

    def slow(*args, **kwargs):
        result = original(*args, **kwargs)
        time.sleep(delay)
        if owner_read_after:
            # An owner read issued after the response deadline, inside the grace window.
            assert reads.management_read_deadline.get() is not None
            assert reads.remaining_management_read_budget() > 0.0
            seen["post_deadline_read"] = reads.submit_owner_read(
                msvc._HEALTH_OWNER_READ_EXECUTOR, lambda: "read",
            ).result(timeout=5)
        return result

    monkeypatch.setattr(server.cockpit_service, "get_trading_pulse", slow)
    return seen


def _next_second():
    """Cross into a new whole second so remembered values predate the next snapshot_at
    (BFF-COCKPIT-LASTGOOD-AFTER-SNAPSHOT-20261208)."""
    time.sleep(1.0 - (time.time() % 1.0) + 0.02)


def _cut_read(client, server, monkeypatch, headers=AUTH, **kw):
    _next_second()
    hs._clear_all_caches(server)
    seen = _slow_pulse(server, monkeypatch, **kw)
    response = client.get(OVERVIEW, headers=headers)
    assert response.status_code == 200, response.text
    return response.json(), seen


def _slow_capital(monkeypatch, delay=PULSE_SECONDS):
    from services.control_plane.bff.pm12 import service as pm12

    original = pm12._control_room_capital_snapshot

    def slow(*args, **kwargs):
        result = original(*args, **kwargs)
        time.sleep(delay)
        return result

    monkeypatch.setattr(pm12, "_control_room_capital_snapshot", slow)


def test_cut_sections_finish_after_response_and_reread_serves_all_four(calibrated_control_room_client, monkeypatch):
    client, server = calibrated_control_room_client
    hs._clear_all_caches(server)
    seen = _slow_pulse(server, monkeypatch, owner_read_after=True)
    _slow_capital(monkeypatch)
    first = client.get(OVERVIEW, headers=AUTH).json()
    assert first["meta"]["partial"] is True
    assert set(FOUR) <= set(first["data"]["incomplete_sections"]), first["data"]["incomplete_sections"]
    assert first["meta"]["last_good_sections"] == []
    assert _wait(lambda: set(FOUR) <= _stored_names()), _stored_names()
    assert seen["post_deadline_read"] == "read"
    stored = {k[3]: v[1]["last_known_at"] for k, v in msvc._COCKPIT_SECTION_LAST_GOOD.entries.items()}
    assert all(stored[name] for name in FOUR)
    # The re-read (cut again) serves all four from their stored values.
    _next_second()
    hs._clear_all_caches(server)
    again = client.get(OVERVIEW, headers=AUTH).json()
    assert set(again["meta"]["last_good_sections"]) >= set(FOUR)
    for name in FOUR:
        staleness = again["meta"]["surfaces"][name]["staleness"]
        assert staleness["served_from"] == "cache" and staleness["last_known_at"] == stored[name]
    assert not set(FOUR) & set(again["data"]["incomplete_sections"])
    assert "runtime_health" not in again["meta"]["last_good_sections"]


def test_tenant_header_isolates_continued_value(calibrated_control_room_client, monkeypatch):
    client, server = calibrated_control_room_client
    _cut_read(client, server, monkeypatch)
    assert _wait(lambda: set(FOUR) <= _stored_names())
    assert {k[1] for k in msvc._COCKPIT_SECTION_LAST_GOOD.entries} == {None}
    hs._clear_all_caches(server)
    response = client.get(OVERVIEW, headers={**AUTH, "X-Tenant-Id": "tenant-other"})
    if response.status_code == 200:
        assert response.json()["meta"]["last_good_sections"] == []
    else:
        assert response.status_code in (400, 403)
    assert _idle()


def test_failed_pulse_inside_grace_spawns_no_dependents_and_keeps_last_good(calibrated_control_room_client, monkeypatch):
    client, server = calibrated_control_room_client
    _cut_read(client, server, monkeypatch)
    assert _wait(lambda: set(FOUR) <= _stored_names())
    assert _idle()
    # capital_snapshot does not depend on the pulse and may legitimately refresh.
    def pulse_chain():
        return {k[3]: v[1]["last_known_at"] for k, v in msvc._COCKPIT_SECTION_LAST_GOOD.entries.items()
                if k[3] != "capital_snapshot"}

    before = pulse_chain()
    hs._clear_all_caches(server)

    def failing(*args, **kwargs):
        time.sleep(PULSE_SECONDS)
        raise TimeoutError("pulse owner read timed out")

    monkeypatch.setattr(server.cockpit_service, "get_trading_pulse", failing)
    assert client.get(OVERVIEW, headers=AUTH).status_code == 200
    assert _idle()
    assert pulse_chain() == before and set(before) == {"trading_pulse", "today", "attention"}


def test_failed_runtime_health_spawns_no_attention(calibrated_control_room_client, monkeypatch):
    client, server = calibrated_control_room_client
    hs._clear_all_caches(server)
    _slow_pulse(server, monkeypatch)

    def failing(*args, **kwargs):
        raise RuntimeError("health owner unavailable")

    monkeypatch.setattr(server.cockpit_service, "get_operator_health_status", failing)
    assert client.get(OVERVIEW, headers=AUTH).status_code == 200
    assert _idle()
    assert "attention" not in _stored_names()
    assert "today" in _stored_names()


def test_section_past_grace_is_not_remembered(calibrated_control_room_client, monkeypatch):
    client, server = calibrated_control_room_client
    monkeypatch.setenv(msvc._COCKPIT_GRACE_ENV, "0.3")
    first, _ = _cut_read(client, server, monkeypatch, delay=1.5)
    assert first["meta"]["partial"] is True
    assert _idle()
    assert not _stored_names() & {"trading_pulse", "today", "attention"}


def test_second_cut_read_for_same_key_starts_no_second_continuation(calibrated_control_room_client, monkeypatch):
    client, server = calibrated_control_room_client
    started = []
    real = msvc._cockpit_begin_continuation

    def spy(view):
        cont = real(view)
        started.append(cont is not None)
        return cont

    monkeypatch.setattr(msvc, "_cockpit_begin_continuation", spy)
    hs._clear_all_caches(server)
    _slow_pulse(server, monkeypatch, delay=2.0)
    assert client.get(OVERVIEW, headers=AUTH).status_code == 200
    assert client.get(OVERVIEW, headers=AUTH).status_code == 200
    assert started == [True, False]
    assert len(msvc._COCKPIT_CONTINUATIONS) <= 1
    assert _idle()


def test_process_wide_cap_is_enforced(monkeypatch):
    monkeypatch.setattr(msvc, "_COCKPIT_CONTINUATION_CAP", 2)
    tokens = []
    granted = []
    try:
        for i in range(4):
            tokens.append(reads.authorization.set(f"Bearer caller-{i}"))
            granted.append(msvc._cockpit_begin_continuation("overview"))
        assert [c is not None for c in granted] == [True, True, False, False]
        assert msvc._cockpit_begin_continuation(None) is None
    finally:
        for token in reversed(tokens):
            reads.authorization.reset(token)
        for cont in granted:
            if cont is not None:
                cont.close()
    assert not msvc._COCKPIT_CONTINUATIONS


def test_other_caller_is_never_served_continued_value(calibrated_control_room_client, monkeypatch):
    client, server = calibrated_control_room_client
    _cut_read(client, server, monkeypatch)
    assert _wait(lambda: set(FOUR) <= _stored_names())
    other = {"Authorization": source._make_auth_header(roles=("read_only", "operator"))}
    hs._clear_all_caches(server)
    body = client.get(OVERVIEW, headers=other).json()
    assert body["meta"]["last_good_sections"] == []
    assert _idle()


def test_grace_default_cap_and_disable(monkeypatch):
    env = msvc._COCKPIT_GRACE_ENV
    monkeypatch.delenv(env, raising=False)
    assert msvc._cockpit_grace_seconds() == 20.0
    monkeypatch.setenv(env, "999")
    assert msvc._cockpit_grace_seconds() == 30.0
    monkeypatch.setenv(env, "0")
    assert msvc._cockpit_grace_seconds() == 0.0


def test_effective_deadline_extends_only_after_response_deadline_and_not_when_denied():
    now = time.monotonic()
    grace = reads.ReadGrace(now - 1.0, now + 5.0)
    dt = reads.management_read_deadline.set(grace.response_deadline)
    gt = reads.management_read_grace.set(grace)
    try:
        assert reads.effective_read_deadline() == grace.grace_deadline
        assert reads.remaining_management_read_budget() > 0.0
        grace.denied = True
        assert reads.effective_read_deadline() == grace.response_deadline
        assert reads.remaining_management_read_budget() == 0.0
    finally:
        reads.management_read_grace.reset(gt)
        reads.management_read_deadline.reset(dt)


def test_default_cockpit_unchanged(calibrated_control_room_client):
    client, _ = calibrated_control_room_client
    body = get(client, "/bff/management/cockpit")
    assert "last_good_sections" not in body["meta"]
    assert not msvc._COCKPIT_CONTINUATIONS and not msvc._COCKPIT_SECTION_LAST_GOOD.entries
