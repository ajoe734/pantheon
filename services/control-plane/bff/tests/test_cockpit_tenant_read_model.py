"""BFF-COCKPIT-TENANT-READ-MODEL-20261209: the overview is served from one tenant read model.

Proved on the calibrated hosted row shapes (175 personas: 3 trading, 1 servant, 171
retired; 3 paper runtimes with 13.5 KB positions; hosted incident, approval and
telemetry rows), not on toy rows. No main imports.
"""
from __future__ import annotations

import copy
import json
import runpy
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from services.control_plane.bff.management_read_models import cockpit_read_model as crm
from services.control_plane.bff.management_read_models import service as msvc
from services.control_plane.bff.management_read_models.cockpit_read_model import COCKPIT_READ_MODEL, CockpitReadModel
from services.control_plane.bff.management_read_models.trading_performance import (
    compute_trading_portfolio_totals, extract_binding_ledger_performance,
)
from services.control_plane.bff.tests import test_cockpit_hosted_scale_routes as hs
from services.control_plane.bff.tests import test_pm12_request_scoped_reads as source

calibrated_control_room_client = hs.calibrated_control_room_client
OVERVIEW = "/bff/management/cockpit?view=overview"
AUTH = {"Authorization": source._make_auth_header()}
SECTIONS = ("trading_pulse", "today", "attention", "capital_snapshot", "runtime_health")
SURFACES = {"trading_pulse": "management_trading_pulse", "today": "today", "attention": "attention",
            "capital_snapshot": "capital_snapshot", "runtime_health": "runtime_health"}


@pytest.fixture(autouse=True)
def _fresh_read_model():
    COCKPIT_READ_MODEL.clear()
    yield
    COCKPIT_READ_MODEL.clear()


@pytest.fixture
def clock(monkeypatch):
    """The read model's own monotonic clock, advanced by tests instead of sleeping."""
    state = {"offset": 0.0}
    monkeypatch.setattr(COCKPIT_READ_MODEL, "clock", lambda: time.monotonic() + state["offset"])
    return state


def get(client, auth=None, path=OVERVIEW):
    response = client.get(path, headers=auth or AUTH)
    assert response.status_code == 200, response.text
    return response.json()


def wait_idle(timeout=20.0):
    end = time.monotonic() + timeout
    while COCKPIT_READ_MODEL.stats()["rebuilding"] and time.monotonic() < end:
        time.sleep(0.02)
    assert COCKPIT_READ_MODEL.stats()["rebuilding"] == 0


def surfaces(payload):
    return payload["meta"]["surfaces"]


def test_first_read_builds_then_warm_read_makes_zero_owner_reads(calibrated_control_room_client):
    client, server = calibrated_control_room_client
    hs._clear_all_caches(server)
    cold = get(client)
    assert cold["meta"]["read_model"]["status"] == "current"
    assert server.snapshot_counts()  # the build read the owners once
    server.reset_counts()
    warm = get(client)
    assert server.snapshot_counts() == {}          # zero owner reads (acceptance 1)
    assert server.ledger.calls == 0
    assert warm["meta"]["read_model"]["built_at"] == cold["meta"]["read_model"]["built_at"]
    assert COCKPIT_READ_MODEL.stats()["rebuilds_started"] == 1


def test_stored_overview_shape_and_built_at(calibrated_control_room_client):
    client, _ = calibrated_control_room_client
    payload = get(client)
    read_model = payload["meta"]["read_model"]
    assert set(read_model) >= {"built_at", "age_seconds", "status", "refresh_after_seconds"}
    assert read_model["status"] == "current" and read_model["age_seconds"] >= 0
    assert 0 < read_model["refresh_after_seconds"] <= 30
    assert payload["meta"]["snapshot_at"] == payload["data"]["snapshot_at"] == read_model["built_at"]
    data = payload["data"]
    for name in ("trading_pulse", "today", "attention", "portfolio_book_summary", "system_health", "runtime_health"):
        assert name in data
    for key in ("management_trading_pulse", "today", "attention", "capital_snapshot", "runtime_health"):
        assert surfaces(payload)[key]["built_at"] == read_model["built_at"], key
    assert not payload["data"]["incomplete_sections"]
    assert "last_good_sections" not in payload["meta"]
    assert "read_timeout" not in json.dumps(payload)


def test_stale_read_returns_at_once_and_seven_concurrent_reads_start_one_rebuild(calibrated_control_room_client, clock, monkeypatch):
    client, server = calibrated_control_room_client
    first = get(client)
    clock["offset"] = 31.0
    gate, entered = threading.Event(), threading.Event()
    original = server.cockpit_service._build_cockpit_overview_sections

    def slow_build(snap):
        entered.set()
        assert gate.wait(30)
        return original(snap)

    monkeypatch.setattr(msvc.ManagementService, "_build_cockpit_overview_sections", lambda self, snap: slow_build(snap))
    started = COCKPIT_READ_MODEL.stats()["rebuilds_started"]
    with ThreadPoolExecutor(max_workers=7) as pool:
        answers = list(pool.map(lambda _: get(client), range(7)))
    assert not gate.is_set()                               # all reads returned while the build was still gated
    assert entered.wait(10)
    assert COCKPIT_READ_MODEL.stats()["rebuilds_started"] - started == 1
    assert {a["meta"]["read_model"]["built_at"] for a in answers} == {first["meta"]["read_model"]["built_at"]}
    assert {a["meta"]["read_model"]["status"] for a in answers} == {"refreshing"}
    gate.set()
    wait_idle()
    refreshed = get(client)
    assert refreshed["meta"]["read_model"]["built_at"] > first["meta"]["read_model"]["built_at"]
    assert refreshed["meta"]["read_model"]["status"] == "current"


def test_nobody_reading_means_no_rebuild(calibrated_control_room_client, clock):
    client, _ = calibrated_control_room_client
    get(client)
    started = COCKPIT_READ_MODEL.stats()["rebuilds_started"]
    clock["offset"] = 3600.0
    time.sleep(0.3)
    assert COCKPIT_READ_MODEL.stats()["rebuilds_started"] == started


def test_cold_read_waits_then_answers_building_while_the_build_continues(calibrated_control_room_client, monkeypatch):
    client, server = calibrated_control_room_client
    monkeypatch.setenv(crm.COLD_WAIT_ENV, "0.3")
    gate = threading.Event()
    original = msvc.ManagementService._build_cockpit_overview_sections

    def slow_build(self, snap):
        assert gate.wait(30)
        return original(self, snap)

    monkeypatch.setattr(msvc.ManagementService, "_build_cockpit_overview_sections", slow_build)
    building = get(client)
    assert building["meta"]["read_model"]["status"] == "building"
    assert building["meta"]["read_model"]["built_at"] is None
    for key in ("management_trading_pulse", "today", "attention", "capital_snapshot", "runtime_health"):
        assert surfaces(building)[key]["status"] == "unavailable"
        assert surfaces(building)[key]["reason"] == "read_model_building", key
    assert building["data"]["portfolio_book_summary"]["totalNav"] is None
    assert "read_timeout" not in json.dumps(building)
    assert COCKPIT_READ_MODEL.stats()["rebuilding"] == 1      # the build continues
    gate.set()
    wait_idle()
    built = get(client)
    assert built["meta"]["read_model"]["status"] == "current"
    assert built["data"]["portfolio_book_summary"]["totalNav"] is not None
    assert COCKPIT_READ_MODEL.stats()["rebuilds_started"] == 1


NO_RUNTIME_COUNTS = ("trading_runtimes_running", "trading_runtimes_total", "trading_runtimes_paused",
                     "session_state")


def assert_system_health_unavailable(payload):
    health = payload["data"]["system_health"]
    assert health["status"] == "unavailable", health
    assert health["summary"] == "System status unavailable."
    assert {key: health[key] for key in NO_RUNTIME_COUNTS} == dict.fromkeys(NO_RUNTIME_COUNTS)


def test_building_answer_never_reports_system_health_ok(calibrated_control_room_client, monkeypatch):
    client, _ = calibrated_control_room_client
    monkeypatch.setenv(crm.COLD_WAIT_ENV, "0.3")
    gate = threading.Event()
    original = msvc.ManagementService._build_cockpit_overview_sections

    def slow_build(self, snap):
        assert gate.wait(30)
        return original(self, snap)

    monkeypatch.setattr(msvc.ManagementService, "_build_cockpit_overview_sections", slow_build)
    try:
        building = get(client)
        assert building["meta"]["read_model"]["status"] == "building"
        assert_system_health_unavailable(building)
    finally:
        gate.set()
        wait_idle()


def test_health_read_failing_on_first_build_never_reports_system_health_ok(
    calibrated_control_room_client, monkeypatch
):
    client, _ = calibrated_control_room_client

    def boom(self, *a, **k):
        raise RuntimeError("health owner failed")

    monkeypatch.setattr(msvc.ManagementService, "get_operator_health_status", boom)
    payload = get(client)
    assert payload["meta"]["read_model"]["status"] == "current"
    assert surfaces(payload)["runtime_health"]["status"] == "unavailable"
    assert "groups" not in payload["data"]["runtime_health"]
    assert_system_health_unavailable(payload)


def health_card(payload):
    return next(c for c in payload["data"]["operator_home"]["cards"] if c["card_id"] == "health")


def test_default_view_health_card_is_unavailable_when_health_was_not_read(
    calibrated_control_room_client, monkeypatch
):
    """The health section fails; operator_home re-reads health itself and still renders its cards."""
    client, server = calibrated_control_room_client
    hs._clear_all_caches(server)
    original = msvc.ManagementService.get_operator_health_status
    calls = []
    lock = threading.Lock()

    def fail_first(self, *a, **k):
        with lock:
            calls.append(1)
            first = len(calls) == 1
        if first:
            raise RuntimeError("health owner failed")
        return original(self, *a, **k)

    monkeypatch.setattr(msvc.ManagementService, "get_operator_health_status", fail_first)
    payload = get(client, path="/bff/management/cockpit")
    assert "groups" not in payload["data"]["runtime_health"]
    card = health_card(payload)
    assert card["status"] == "unavailable", card
    assert card["summary"] == "System health read unavailable."
    assert_system_health_unavailable(payload)


def test_health_card_is_unavailable_when_attention_did_not_finish_either(calibrated_control_room_client):
    """operator_home finished with its own health read; runtime_health and attention did not."""
    _, server = calibrated_control_room_client
    snap = "2026-12-09T03:30:00Z"
    home = server.cockpit_service.get_operator_home(snapshot_at=snap)
    composed = server.cockpit_service.compose_management_cockpit_sections(
        {"operator_home": home}, snapshot_at=snap, incomplete_reason="read_timeout")
    card = health_card(composed)
    assert (card["status"], card["summary"]) == ("unavailable", "System health read unavailable.")
    others = [c for c in composed["data"]["operator_home"]["cards"] if c["card_id"] != "health"]
    assert others == [c for c in home["cards"] if c["card_id"] != "health"]


@pytest.mark.parametrize("group_status,kill_switch_active,expected", [
    ("ok", False, "ok"),
    ("ok", True, "degraded"),
    ("degraded", False, "degraded"),
    ("unavailable", False, "unavailable"),
    ("unavailable", True, "unavailable"),
    (None, False, "unavailable"),
    (None, True, "unavailable"),
    ("missing_group", False, "unavailable"),
    ("missing_group", True, "unavailable"),
])
def test_system_health_status_needs_a_runtime_group_that_was_read(
    calibrated_control_room_client, group_status, kill_switch_active, expected
):
    """Starts from the health payload the owner builds for the calibrated rows."""
    _, server = calibrated_control_room_client
    health = server.cockpit_service.get_operator_health_status(snapshot_at="2026-12-09T03:30:00Z")
    runtime = next(g for g in health["groups"] if g["group_id"] == "runtime")
    if group_status == "missing_group":
        health["groups"] = [g for g in health["groups"] if g is not runtime]
    elif group_status is None:
        del runtime["status"]
    else:
        runtime["status"] = group_status
    health["safe_mode_state"]["active"] = kill_switch_active
    composed = server.cockpit_service.compose_management_cockpit_sections(
        {"runtime_health": health}, snapshot_at="2026-12-09T03:30:00Z")
    assert composed["data"]["system_health"]["status"] == expected


def test_failed_sections_keep_previous_value_and_record_the_error(calibrated_control_room_client, clock, monkeypatch):
    client, server = calibrated_control_room_client
    first = get(client)
    old_pulse = first["data"]["trading_pulse"]["rankings"]
    clock["offset"] = 31.0

    def boom(self, *a, **k):
        raise PermissionError("owner rejected the credential")

    monkeypatch.setattr(msvc.ManagementService, "get_trading_pulse", boom)
    monkeypatch.setattr(msvc.ManagementService, "get_operator_health_status", boom)
    get(client)                 # returns the stored copy and starts the rebuild
    wait_idle()
    second = get(client)
    # Capital did not fail, so it refreshed; the others kept their previous value and built_at.
    assert second["data"]["trading_pulse"]["rankings"] == old_pulse
    for key in ("management_trading_pulse", "today", "attention", "runtime_health"):
        surface = surfaces(second)[key]
        assert surface["built_at"] == first["meta"]["read_model"]["built_at"], key
        assert surface["last_refresh_error"]["reason"] and surface["last_refresh_error"]["at"], key
    assert surfaces(second)["capital_snapshot"]["built_at"] == second["meta"]["read_model"]["built_at"]
    assert "last_refresh_error" not in surfaces(second)["capital_snapshot"]
    assert second["meta"]["read_model"]["built_at"] > first["meta"]["read_model"]["built_at"]
    assert surfaces(second)["management_trading_pulse"]["last_refresh_error"]["reason"] == "section_error"
    assert surfaces(second)["today"]["last_refresh_error"]["reason"] == "dependency_unavailable"


def test_section_never_built_is_unavailable_with_its_reason(calibrated_control_room_client, monkeypatch):
    client, _ = calibrated_control_room_client

    def reject(*a, **k):
        raise PermissionError("rejected")

    monkeypatch.setattr(msvc.ManagementService, "get_trading_pulse", reject)
    payload = get(client)
    assert surfaces(payload)["management_trading_pulse"]["status"] == "unavailable"
    assert surfaces(payload)["management_trading_pulse"]["reason"] == "section_error"
    assert surfaces(payload)["management_trading_pulse"]["built_at"] is None
    assert surfaces(payload)["today"]["reason"] == "dependency_unavailable"
    assert surfaces(payload)["capital_snapshot"]["status"] != "unavailable"


def test_keys_never_mix(calibrated_control_room_client):
    client, _ = calibrated_control_room_client
    one = {"Authorization": source._make_auth_header()}
    two = {"Authorization": source._make_auth_header()}          # a second login, same tenant and roles
    assert one != {} and two != {}
    other_roles = {"Authorization": source._make_auth_header(roles=("read_only", "operator"))}
    first, second = get(client, one), get(client, two)
    assert first["meta"]["read_model"]["built_at"] == second["meta"]["read_model"]["built_at"]
    assert COCKPIT_READ_MODEL.stats()["rebuilds_started"] == 1   # one shared copy
    third = get(client, other_roles)
    assert third["meta"]["read_model"]["built_at"] != first["meta"]["read_model"]["built_at"]
    assert third["meta"]["read_model"]["key"]["roles"] == ["operator", "read_only"]
    assert first["meta"]["read_model"]["key"]["roles"] == ["approver", "operator", "read_only"]
    assert COCKPIT_READ_MODEL.stats()["rebuilds_started"] == 2
    again = get(client, one)
    assert again["meta"]["read_model"]["built_at"] == first["meta"]["read_model"]["built_at"]
    assert len(COCKPIT_READ_MODEL.stats()["keys"] if isinstance(COCKPIT_READ_MODEL.stats()["keys"], list) else
               COCKPIT_READ_MODEL.stats()["bytes"]) == 2


def test_x_tenant_id_header_selects_the_key_and_unauthorized_tenant_is_rejected(calibrated_control_room_client):
    client, _ = calibrated_control_room_client
    default = get(client)
    default_tenant = default["meta"]["read_model"]["key"]["tenant_id"]
    foreign = client.get(OVERVIEW, headers={**AUTH, "X-Tenant-Id": "tenant-not-allowed"})
    assert foreign.status_code == 403, foreign.text          # warm key exists; still rejected
    assert COCKPIT_READ_MODEL.stats()["rebuilds_started"] == 1
    same = client.get(OVERVIEW, headers={**AUTH, "X-Tenant-Id": default_tenant})
    assert same.status_code == 200
    assert same.json()["meta"]["read_model"]["key"]["tenant_id"] == default_tenant


def test_rebuild_reads_only_referenced_personas_and_values_match_the_default_view(calibrated_control_room_client, monkeypatch):
    client, server = calibrated_control_room_client
    full = get(client, path="/bff/management/cockpit")            # per-request default composition
    hs._clear_all_caches(server)
    calls = {"list": 0}
    store = server.cockpit_service._resolve_store()
    original = type(store).list_personas

    def counting(self, *a, **k):
        calls["list"] += 1
        return original(self, *a, **k)

    monkeypatch.setattr(type(store), "list_personas", counting)
    payload = get(client)
    counts = server.snapshot_counts()
    assert calls["list"] == 0 and counts.get("personas_collection", 0) == 0
    # 3 trading personas + 1 servant + the 4 retired personas that the 4 stale drift incidents
    # name; never the 175-row directory.
    assert 4 <= counts["persona_single"] <= 8
    assert not payload["data"]["incomplete_sections"]
    for key in ("system_health", "today"):
        assert _strip(payload["data"][key]) == _strip(full["data"][key])
    assert _strip(payload["data"]["trading_pulse"]["rankings"]) == _strip(full["data"]["trading_pulse"]["rankings"])
    assert _strip(payload["data"]["attention"]["items"]) == _strip(full["data"]["attention"]["items"])
    book = get(client, path="/bff/management/portfolio-book")["data"]
    capital = payload["data"]["portfolio_book_summary"]
    for key in ("totalNav", "totalCash", "grossExposure", "pnlToday", "total_pnl", "currency", "as_of"):
        assert capital[key] == book[key], key


def _strip(value):
    if isinstance(value, dict):
        return {k: ("<T>" if k in {"snapshot_at", "observed_time", "last_known_at", "checked_at", "computed_at"} and isinstance(v, str)
                    else _strip(v)) for k, v in value.items() if k != "built_at"}
    if isinstance(value, list):
        return [_strip(v) for v in value]
    return value


def test_last_fill_at_is_kept_apart_from_as_of(calibrated_control_room_client):
    client, _ = calibrated_control_room_client
    payload = get(client)
    rows = payload["data"]["trading_pulse"]["rankings"]
    assert len(rows) == 3
    for row in rows:
        assert row["last_fill_at"] == row["performance_context"]["last_fill_at"] == "2026-11-28T02:15:00Z"
        assert row["as_of"] != row["last_fill_at"]
    summary = payload["data"]["portfolio_book_summary"]
    assert summary["last_fill_at"] == "2026-11-28T02:15:00Z" and summary["as_of"]
    # The shape the current frontend adapter reads is unchanged: as_of and the existing fields stay.
    assert set(summary) >= {"totalNav", "totalCash", "grossExposure", "pnlToday", "total_pnl", "currency", "as_of", "persona_breakdown"}


def test_last_fill_at_latest_over_rows_with_hosted_fill_times():
    binding = {"persona_id": "p1", "runtime_id": "r1", "runtime_binding_id": "b1", "status": "running", "deployment_stage": "paper"}
    def row(fill, pnl_at):
        raw = {"runtime_binding_id": "b1", "pnl": 10.0, "initial_cash": 100000.0, "equity": 100010.0, "cash": 100010.0,
               "pnl_at": pnl_at, "currency": "TWD", "ledger_fill_count": 1, "last_fill": {"at": fill}}
        return extract_binding_ledger_performance(binding, raw, snapshot_at="2026-12-09T03:30:00Z")
    rows = [row("2026-12-03T23:36:20Z", "2026-12-03T23:36:20Z"), row("2026-12-07T23:35:59Z", "2026-12-07T23:35:59Z")]
    assert [r["last_fill_at"] for r in rows] == ["2026-12-03T23:36:20Z", "2026-12-07T23:35:59Z"]
    assert compute_trading_portfolio_totals(rows)["last_fill_at"] == "2026-12-07T23:35:59Z"
    assert compute_trading_portfolio_totals([])["last_fill_at"] is None


def test_default_cockpit_view_keeps_per_request_composition(calibrated_control_room_client):
    client, server = calibrated_control_room_client
    hs._clear_all_caches(server)
    payload = get(client, path="/bff/management/cockpit")
    assert "read_model" not in payload["meta"] and "view" not in payload["data"]
    assert COCKPIT_READ_MODEL.stats()["rebuilds_started"] == 0
    assert payload["data"]["human_inbox"] and payload["data"]["alerts"]


def test_removed_last_good_machinery_is_gone():
    for name in ("_COCKPIT_SECTION_LAST_GOOD", "_cockpit_remember_section", "_cockpit_last_good_section",
                 "_COCKPIT_CONTINUATIONS", "_cockpit_begin_continuation", "_cockpit_grace_seconds",
                 "_COCKPIT_LAST_GOOD_MAX_AGE_ENV", "_COCKPIT_GRACE_ENV"):
        assert not hasattr(msvc, name), name
    from services.control_plane.bff.core import owner_reads
    assert not hasattr(owner_reads, "ReadGrace") and not hasattr(owner_reads, "management_read_grace")
    source_text = open(msvc.__file__, encoding="utf-8").read()
    for text in ("PANTHEON_BFF_COCKPIT_SECTION_LAST_GOOD_MAX_AGE_SECONDS",
                 "PANTHEON_BFF_COCKPIT_LATE_COMPLETION_GRACE_SECONDS", "last_good_sections"):
        assert text not in source_text


# --- bounds of the read model itself (no HTTP) -------------------------------

class _Inline:
    def submit(self, fn, *args):
        from concurrent.futures import Future
        future = Future()
        threading.Thread(target=lambda: _run(future, fn, args), daemon=True).start()
        return future


def _run(future, fn, args):
    try:
        future.set_result(fn(*args))
    except BaseException as exc:  # pragma: no cover
        future.set_exception(exc)


def _ok(name, at):
    return {"data": {}, "meta": {"surfaces": {crm.SECTION_SURFACES[name]: {"status": "ok", "source": "store", "snapshot_at": at}}}}


def _compose(sections, at):
    return {"data": {"snapshot_at": at}, "meta": {"snapshot_at": at, "surfaces": {}}}


def test_at_most_two_rebuilds_process_wide_and_32_keys_least_recently_read():
    model = CockpitReadModel()
    gate = threading.Event()
    running = []
    lock = threading.Lock()

    def build(snap):
        with lock:
            running.append(1)
        assert gate.wait(30)
        return {name: _ok(name, snap) for name in crm.SECTION_SURFACES}

    ex = _Inline()
    keys = [(f"t{i}", ("operator",), "overview") for i in range(4)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(model.read, key, executor=ex, build=build, compose=_compose, cold_wait=0.5) for key in keys]
        time.sleep(0.3)
        assert model.stats()["rebuilding"] == 2                 # the cap
        gate.set()
        answers = [f.result() for f in futures]
    assert model.stats()["rebuilds_started"] >= 2
    assert {a["meta"]["read_model"]["status"] for a in answers} <= {"current", "building"}
    for i in range(40):
        key = (f"k{i}", ("operator",), "overview")
        model.read(key, executor=ex, build=build, compose=_compose, cold_wait=5)
    stats = model.stats()
    assert stats["keys"] == crm.MAX_KEYS == 32
    assert len(stats["bytes"]) == 32 and all(size > 0 for size in stats["bytes"].values())
    assert "k0|operator|overview" not in stats["bytes"] and "k39|operator|overview" in stats["bytes"]


def test_refresh_interval_is_bounded(monkeypatch):
    for raw, expected in (("", 30.0), ("5", 10.0), ("1000", 300.0), ("45", 45.0), ("junk", 30.0)):
        monkeypatch.setenv(crm.REFRESH_ENV, raw)
        assert crm.refresh_seconds() == expected
    monkeypatch.delenv(crm.COLD_WAIT_ENV, raising=False)
    assert crm.cold_wait_seconds() == 20.0


# --- max serve age (BFF-COCKPIT-READ-MODEL-MAX-AGE-20261212) ------------------

HOSTED_IDLE_SECONDS = 29737.0     # hosted 2026-12-10T16:42Z: age_seconds of the first read after idle
DEV_IDLE_SECONDS = 183.476


def read_model(payload):
    return payload["meta"]["read_model"]


@pytest.fixture
def dev_defaults(monkeypatch):
    monkeypatch.setenv("PANTHEON_ENV", "dev")
    for name in (crm.REFRESH_ENV, crm.MAX_SERVE_AGE_ENV, crm.STALE_WAIT_ENV, crm.COLD_WAIT_ENV):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def idle_clock(dev_defaults, monkeypatch):
    """Advance the model's wall and monotonic clocks together, leaving HTTP and auth alone."""
    start = datetime.now(timezone.utc)
    elapsed = 0.0

    class ModelTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return (start + timedelta(seconds=elapsed)).astimezone(tz)

    def advance(seconds):
        nonlocal elapsed
        elapsed += seconds
        return ModelTime.now(timezone.utc)

    monkeypatch.setattr(crm, "datetime", ModelTime)
    monkeypatch.setattr(COCKPIT_READ_MODEL, "clock", lambda: elapsed)
    return advance


def test_dev_first_read_after_short_idle_passes_roster_probe(calibrated_control_room_client, idle_clock):
    client, _ = calibrated_control_room_client
    probe = Path(__file__).resolve().parents[4] / "acceptance/probes/cockpit-roster-under-concurrent-reads"
    check = runpy.run_path(str(probe))["check"]
    first = get(client)
    now = idle_clock(DEV_IDLE_SECONDS)
    old = check(first, now=now)
    assert old["read_model_age_seconds"] == DEV_IDLE_SECONDS
    assert old["failed"] == ["read_model_age_exceeded"]
    try:
        second = get(client)
        verdict = check(second, now=now)
        assert verdict["passed"], verdict
        assert verdict["roster_personas"] == verdict["roster_runtimes"] == 3
        assert read_model(second)["built_at"] == crm.utc_iso(now) != read_model(first)["built_at"]
        assert read_model(second)["age_seconds"] == verdict["read_model_age_seconds"] == 0
        assert "waited_seconds" in read_model(second)
        assert "rebuild_wait_exhausted" not in read_model(second)
        assert {surfaces(second)[key]["built_at"] for key in SURFACES.values()} == {crm.utc_iso(now)}
        assert COCKPIT_READ_MODEL.stats()["rebuilds_started"] == 2
    finally:
        wait_idle()


def gate_builds(monkeypatch, *, fail=False):
    """Hold every overview build until the returned gate is set; optionally make it raise."""
    gate = threading.Event()
    original = msvc.ManagementService._build_cockpit_overview_sections

    def held(self, snap):
        assert gate.wait(30)
        if fail:
            raise RuntimeError("owners failing")
        return original(self, snap)

    monkeypatch.setattr(msvc.ManagementService, "_build_cockpit_overview_sections", held)
    return gate


def test_first_read_after_hosted_idle_period_returns_a_copy_built_during_that_read(
    calibrated_control_room_client, clock
):
    client, _ = calibrated_control_room_client
    first = get(client)
    clock["offset"] = HOSTED_IDLE_SECONDS
    read_started = crm.utc_iso()
    second = get(client)
    assert read_model(second)["built_at"] > read_started > read_model(first)["built_at"]
    assert read_model(second)["status"] == "current"
    assert read_model(second)["waited_seconds"] >= 0
    assert "rebuild_wait_exhausted" not in read_model(second)
    assert COCKPIT_READ_MODEL.stats()["rebuilds_started"] == 2
    third = get(client)
    assert read_model(third)["built_at"] == read_model(second)["built_at"]
    assert "waited_seconds" not in read_model(third)


def test_copy_younger_than_max_serve_age_is_returned_without_waiting(
    calibrated_control_room_client, clock, monkeypatch
):
    client, _ = calibrated_control_room_client
    first = get(client)
    assert read_model(first)["waited_seconds"] >= 0          # the cold read waited
    gate = gate_builds(monkeypatch)
    try:
        clock["offset"] = 31.0
        second = get(client)
        assert not gate.is_set()
        assert read_model(second)["built_at"] == read_model(first)["built_at"]
        assert read_model(second)["status"] == "refreshing"
        assert not {"waited_seconds", "rebuild_wait_exhausted"} & set(read_model(second))
        assert COCKPIT_READ_MODEL.stats()["rebuilds_started"] == 2
    finally:
        gate.set()
        wait_idle()


def test_exhausted_stale_wait_returns_the_stored_copy_with_every_section(
    calibrated_control_room_client, clock, monkeypatch
):
    client, _ = calibrated_control_room_client
    first = get(client)
    monkeypatch.setenv(crm.STALE_WAIT_ENV, "0.3")
    gate = gate_builds(monkeypatch)
    try:
        clock["offset"] = HOSTED_IDLE_SECONDS
        second = get(client)
        assert read_model(second)["status"] == "refreshing"
        assert read_model(second)["rebuild_wait_exhausted"] is True
        assert read_model(second)["waited_seconds"] >= 0.29
        assert read_model(second)["built_at"] == read_model(first)["built_at"]
        assert second["data"] == first["data"]
        assert surfaces(second) == surfaces(first)
    finally:
        gate.set()
        wait_idle()


def test_failing_rebuild_makes_only_one_read_wait_per_max_serve_age(
    calibrated_control_room_client, clock, monkeypatch
):
    client, _ = calibrated_control_room_client
    first = get(client)
    gate_builds(monkeypatch, fail=True).set()                # every build raises at once
    clock["offset"] = HOSTED_IDLE_SECONDS
    assert "waited_seconds" in read_model(get(client))
    for _ in range(3):
        again = get(client)
        assert "waited_seconds" not in read_model(again)
        assert set(read_model(again)["section_errors"]) == set(SECTIONS)
        assert again["data"]["trading_pulse"]["rankings"] == first["data"]["trading_pulse"]["rankings"]
    assert COCKPIT_READ_MODEL.stats()["rebuilds_started"] == 2
    clock["offset"] += 301.0
    assert "waited_seconds" in read_model(get(client))
    assert COCKPIT_READ_MODEL.stats()["rebuilds_started"] == 3


@pytest.mark.parametrize("idle", [HOSTED_IDLE_SECONDS, DEV_IDLE_SECONDS])
def test_seven_concurrent_over_age_reads_start_one_rebuild_and_all_get_it(
    calibrated_control_room_client, clock, monkeypatch, idle
):
    client, _ = calibrated_control_room_client
    if idle == DEV_IDLE_SECONDS:
        monkeypatch.setenv("PANTHEON_ENV", "dev")
    first = get(client)
    gate = gate_builds(monkeypatch)
    clock["offset"] = idle
    with ThreadPoolExecutor(max_workers=7) as pool:
        pending = [pool.submit(get, client) for _ in range(7)]
        try:
            time.sleep(1.0)
            assert not any(p.done() for p in pending)        # all seven are waiting
            assert COCKPIT_READ_MODEL.cond.acquire(timeout=1)  # and none holds the model lock
            COCKPIT_READ_MODEL.cond.release()
        finally:
            gate.set()
        answers = [p.result(30) for p in pending]
    assert COCKPIT_READ_MODEL.stats()["rebuilds_started"] == 2
    built = {read_model(a)["built_at"] for a in answers}
    assert len(built) == 1 and built.pop() > read_model(first)["built_at"]


@pytest.mark.parametrize("slot_frees", [True, False])
def test_over_age_read_waits_for_a_rebuild_slot_within_the_stale_wait(monkeypatch, slot_frees):
    offset = {"s": 0.0}
    model = CockpitReadModel(clock=lambda: time.monotonic() + offset["s"])
    gate, held = threading.Event(), threading.Event()

    def build(snap):
        if held.is_set():
            assert gate.wait(30)
        return {name: _ok(name, snap) for name in crm.SECTION_SURFACES}

    ex, key = _Inline(), ("t", ("operator",), "overview")
    first = model.read(key, executor=ex, build=build, compose=_compose)
    held.set()
    for other in ("a", "b"):                                  # both MAX_REBUILDS slots busy
        model.read((other, ("operator",), "overview"), executor=ex, build=build, compose=_compose, cold_wait=0)
    assert model.stats()["rebuilding"] == crm.MAX_REBUILDS
    offset["s"] = HOSTED_IDLE_SECONDS
    monkeypatch.setenv(crm.STALE_WAIT_ENV, "5" if slot_frees else "0.3")
    release = threading.Timer(0.3, gate.set)
    if slot_frees:
        release.start()
    try:
        answer = model.read(key, executor=ex, build=build, compose=_compose)
    finally:
        gate.set()
    assert read_model(answer)["waited_seconds"] >= 0.25
    if slot_frees:
        assert read_model(answer)["built_at"] > read_model(first)["built_at"]
        assert "rebuild_wait_exhausted" not in read_model(answer)
        assert model.stats()["rebuilds_started"] == 4
    else:
        assert read_model(answer)["built_at"] == read_model(first)["built_at"]
        assert read_model(answer)["status"] == "refreshing"
        assert read_model(answer)["rebuild_wait_exhausted"] is True
        assert model.stats()["rebuilds_started"] == 3


def test_max_serve_age_and_stale_wait_are_bounded(monkeypatch):
    monkeypatch.delenv("PANTHEON_ENV", raising=False)
    monkeypatch.delenv(crm.REFRESH_ENV, raising=False)
    for raw, expected in (("", 300.0), ("5", 30.0), ("99999", 3600.0), ("600", 600.0), ("junk", 300.0)):
        monkeypatch.setenv(crm.MAX_SERVE_AGE_ENV, raw)
        assert crm.max_serve_age_seconds() == expected
    for raw, expected in (("", 8.0), ("-1", 0.0), ("99", 20.0), ("3", 3.0), ("junk", 8.0)):
        monkeypatch.setenv(crm.STALE_WAIT_ENV, raw)
        assert crm.stale_wait_seconds(20.0) == expected
    monkeypatch.delenv(crm.STALE_WAIT_ENV)
    assert crm.stale_wait_seconds(2.0) == 2.0


@pytest.mark.parametrize("env, override, limit", [
    ("dev", None, 60), ("dev", "120", 120), ("staging", None, 300), ("production", None, 300),
])
@pytest.mark.parametrize("offset", [None, -0.001, 0, 0.001])
def test_healthy_wait_boundary(idle_clock, monkeypatch, env, override, limit, offset):
    monkeypatch.setenv("PANTHEON_ENV", env)
    if override:
        monkeypatch.setenv(crm.MAX_SERVE_AGE_ENV, override)
    assert crm.stale_wait_seconds(crm.cold_wait_seconds()) == 8
    assert crm.max_serve_age_seconds(failed_attempt=True) == (float(override) if override else 300)

    def build(snap):
        return {name: _ok(name, snap) for name in SECTIONS}

    def read():
        return read_model(COCKPIT_READ_MODEL.read(
            crm.cockpit_key("t", ["viewer"]), executor=executor, build=build, compose=_compose,
        ))

    age = 31 if offset is None else limit + offset
    with ThreadPoolExecutor(max_workers=1) as executor:
        first = read()
        now = idle_clock(age)
        answer = read()
        assert ("waited_seconds" in answer) == (age >= limit)
        assert answer["built_at"] == (crm.utc_iso(now) if age >= limit else first["built_at"])
        assert COCKPIT_READ_MODEL.stats()["rebuilds_started"] == 2


@pytest.mark.parametrize("age", [299.999, 300, 300.001])
@pytest.mark.parametrize("problem", ["owners", "partial", "store"])
def test_dev_failed_attempt_protects_readers_until_recovery(idle_clock, age, problem):
    def build(snap):
        if failure == "owners":
            raise RuntimeError("owners unavailable")
        return {name: _ok(name, snap) for name in SECTIONS if failure != "partial" or name != "today"}

    def compose(sections, at):
        if failure == "store":
            raise RuntimeError("composition failed")
        return _compose(sections, at)

    def read():
        return read_model(COCKPIT_READ_MODEL.read(
            crm.cockpit_key("t", ["viewer"]), executor=executor, build=build, compose=compose,
        ))

    with ThreadPoolExecutor(max_workers=1) as executor:
        failure = None
        first = read()
        failure = problem
        idle_clock(DEV_IDLE_SECONDS)
        failed = read()
        assert "waited_seconds" in failed
        if failure != "partial":
            assert failed["built_at"] == first["built_at"]
        if failure != "store":
            assert "today" in failed["section_errors"]
        failure = None
        recovered_at = idle_clock(age)
        answer = read()
        assert ("waited_seconds" in answer) == (age >= 300)
        wait_idle()
        recovered = read()
        assert recovered["built_at"] == crm.utc_iso(recovered_at)
        assert "section_errors" not in recovered
        idle_clock(60)
        assert "waited_seconds" in read()


def test_over_age_read_refreshes_its_lru_position_before_waiting(
    calibrated_control_room_client, clock, monkeypatch
):
    """A key inserted during the wait must not evict the key being rebuilt."""
    client, _ = calibrated_control_room_client
    first = get(client)
    ex = _Inline()

    def insert(name):
        COCKPIT_READ_MODEL.read(
            (name, ("operator",), "overview"), executor=ex, compose=_compose,
            build=lambda snap: {section: _ok(section, snap) for section in crm.SECTION_SURFACES},
        )

    for i in range(crm.MAX_KEYS - 1):                        # full, the target read longest ago
        insert(f"k{i}")
    clock["offset"] = HOSTED_IDLE_SECONDS
    gate = gate_builds(monkeypatch, fail=True)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(get, client)
        try:
            end = time.monotonic() + 10
            while not COCKPIT_READ_MODEL.stats()["rebuilding"] and time.monotonic() < end:
                time.sleep(0.02)
            assert COCKPIT_READ_MODEL.stats()["rebuilding"] == 1
            insert("new")                                    # second slot; evicts one key
        finally:
            gate.set()
        waiting = pending.result(30)
    rankings = first["data"]["trading_pulse"]["rankings"]
    assert len(rankings) == 3
    for answer in (waiting, get(client)):
        assert answer["data"]["trading_pulse"]["rankings"] == rankings
        assert read_model(answer)["built_at"] == read_model(first)["built_at"]
        assert set(read_model(answer)["section_errors"]) == set(SECTIONS)


@pytest.mark.parametrize("slots_busy", [False, True])
def test_zero_cold_wait_never_reports_a_wait(calibrated_control_room_client, monkeypatch, slots_busy):
    """A zero budget is a poll: starting, joining or lacking a slot, the read never waited."""
    client, _ = calibrated_control_room_client
    monkeypatch.setenv(crm.COLD_WAIT_ENV, "0")
    gate = gate_builds(monkeypatch)
    with ThreadPoolExecutor(max_workers=crm.MAX_REBUILDS) as others:
        try:
            if slots_busy:
                for name in ("a", "b"):
                    COCKPIT_READ_MODEL.read(
                        (name, ("operator",), "overview"), executor=others, compose=_compose,
                        build=lambda snap: gate.wait(30) and {}, cold_wait=0,
                    )
            answers = [get(client), get(client)]             # start, then join the same rebuild
            assert not gate.is_set()
        finally:
            gate.set()
            wait_idle()
    for answer in answers:
        assert read_model(answer)["status"] == "building"
        assert "waited_seconds" not in read_model(answer)


@pytest.mark.parametrize("slots_busy", [False, True])
def test_zero_stale_wait_returns_the_stored_copy_without_reporting_a_wait(
    calibrated_control_room_client, clock, monkeypatch, slots_busy
):
    client, _ = calibrated_control_room_client
    first = get(client)
    monkeypatch.setenv(crm.STALE_WAIT_ENV, "0")
    clock["offset"] = HOSTED_IDLE_SECONDS
    gate = gate_builds(monkeypatch)
    with ThreadPoolExecutor(max_workers=crm.MAX_REBUILDS) as others:
        try:
            if slots_busy:
                for name in ("a", "b"):
                    COCKPIT_READ_MODEL.read(
                        (name, ("operator",), "overview"), executor=others, compose=_compose,
                        build=lambda snap: gate.wait(30) and {}, cold_wait=0,
                    )
            answers = [get(client), get(client)]             # start, then join the same rebuild
            assert not gate.is_set()
            assert COCKPIT_READ_MODEL.stats()["rebuilding"] == (crm.MAX_REBUILDS if slots_busy else 1)
        finally:
            gate.set()
            wait_idle()
    for answer in answers:
        assert "waited_seconds" not in read_model(answer)
        assert read_model(answer)["status"] == "refreshing"
        assert read_model(answer)["rebuild_wait_exhausted"] is True
        assert read_model(answer)["built_at"] == read_model(first)["built_at"]
        assert answer["data"] == first["data"]
        assert surfaces(answer) == surfaces(first)


def test_stored_copies_keep_degraded_contributors_and_capital_reasons(calibrated_control_room_client, monkeypatch):
    """BFF-COCKPIT-PNL-TODAY-REASONS-20261215: the stored section copy and the served overview keep both lists."""
    client, server = calibrated_control_room_client
    original = server.cockpit_service.get_trading_pulse
    contributors = [{"surface": "telemetry_summaries", "status": "degraded", "reason": "reason_not_reported"}]

    def degraded_pulse(*args, **kwargs):
        value = original(*args, **kwargs)
        value["meta"]["surfaces"]["management_trading_pulse"].update(
            status="degraded", degraded_contributors=[dict(entry) for entry in contributors])
        return value

    monkeypatch.setattr(server.cockpit_service, "get_trading_pulse", degraded_pulse)
    hs._clear_all_caches(server)
    served = get(client)
    for name in ("management_cockpit", "management_trading_pulse", "trading_pulse"):
        assert surfaces(served)[name]["degraded_contributors"] == contributors, name
    again = get(client)  # the warm read serves the stored copy
    assert surfaces(again)["management_cockpit"]["degraded_contributors"] == contributors
    assert "reason" not in surfaces(again)["capital_snapshot"]


def test_warm_stored_copy_keeps_capital_degraded_reasons(calibrated_control_room_client, monkeypatch):
    """BFF-COCKPIT-PNL-TODAY-REASONS-20261215: the stored capital_snapshot copy keeps degraded_reasons, not only no reason."""
    from services.control_plane.bff.pm12 import service as pm12_service

    client, server = calibrated_control_room_client
    original = pm12_service._control_room_capital_snapshot
    degraded_reasons = [{"field": "totalNav", "reason": "no_nav", "members": [
        {"persona_id": "persona-a", "persona_name": "A", "reason": "no_nav"},
        {"persona_id": "persona-b", "persona_name": "B", "reason": "missing_currency"}]}]

    def degraded_capital(*args, **kwargs):
        value = original(*args, **kwargs)
        value["meta"]["surfaces"]["capital_snapshot"].update(
            status="degraded", degraded_reasons=copy.deepcopy(degraded_reasons))
        return value

    monkeypatch.setattr(pm12_service, "_control_room_capital_snapshot", degraded_capital)
    hs._clear_all_caches(server)
    served = get(client)
    assert surfaces(served)["capital_snapshot"]["degraded_reasons"] == degraded_reasons
    again = get(client)  # the warm read serves the stored copy
    capital = surfaces(again)["capital_snapshot"]
    assert capital["status"] == "degraded"
    assert capital["degraded_reasons"] == degraded_reasons
    assert "reason" not in capital
