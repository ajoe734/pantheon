"""BFF-COCKPIT-PNL-TODAY-REASONS-20261215: flat-book pnlToday, expected session gaps, named degraded causes.

The three accounts are the hosted dev telemetry rows recorded 2026-12-15 (values copied, never read
from disk): all-cash ledger books whose latest valued sample stays at the last fill.
"""
from __future__ import annotations

import copy
import math
from datetime import datetime
from unittest.mock import Mock

import pytest

from services.control_plane.bff.management_read_models import service as mrs
from services.control_plane.bff.management_read_models.service import ManagementService
from services.control_plane.bff.management_read_models.trading_performance import (
    compute_trading_portfolio_totals,
    extract_binding_ledger_performance,
    taiwan_session_state,
)
from services.control_plane.bff.pm12 import service as pm12
from services.control_plane.bff.ports import create_in_memory_read_surface_ports
from services.control_plane.bff.tests.test_cockpit_trading_overview import (
    OPERATOR_HEADERS,
    _build_client,
    _build_hosted_dev_store,
)

SNAP = "2026-12-15T08:21:00Z"  # Tuesday 16:21 Taipei
BEFORE_OPEN = "2026-12-15T00:30:00Z"  # Tuesday 08:30 Taipei
SUNDAY = "2026-12-13T08:21:00Z"
# (persona, runtime, binding, cash, fills, realized, costs, book event_time, last valued at, sample binding)
ACCOUNTS = (
    ("persona-hengyue", "rt-3b65a843", "rb-2a0ee9b30df6470685761d85511e188f", 116455.28419624998, 8,
     16614.850000000002, 159.56580375, "2026-12-15T08:20:35Z", "2026-12-03T23:36:20Z", "rb-d2ad01c55c6b4d249260c1f93f74def5"),
    ("persona-qinghe", "rt-ad81501b", "rb-202ac7f52a984fbba5553fb68e400ebc", 101905.27712500001, 8,
     1995.0, 89.722875, "2026-12-15T08:05:54Z", "2026-12-07T23:35:59Z", "rb-4da67abc1e0c45479f24a02c7da86bdc"),
    ("persona-chengchuan", "rt-3252fa75", "rb-37140a3325844712be5f795d764d6c69", 99411.2453125, 6,
     -531.0, 57.754687499999996, "2026-12-15T08:12:29Z", "2026-12-07T23:35:59Z", "rb-8d0d3156c98a40f58a3ebacdd4cd73ca"),
)


def _binding(account):
    pid, rt, bid = account[:3]
    return {"id": bid, "binding_id": bid, "runtime_binding_id": bid, "runtime_id": rt, "persona_id": pid,
            "deployment_stage": "paper", "status": "active", "capital_pool_id": f"pool-{rt}"}


def _raw(account):
    pid, rt, bid, cash, fills, realized, costs, event_time, valued_at, sample_bid = account
    return {
        "runtime_binding_id": bid, "runtime_id": rt, "currency": "TWD", "initial_cash": 100000.0,
        "ledger_fill_count": fills, "positions": [], "positions_source": "ledger_book",
        "paper_account_lineage_binding_ids": [sample_bid, bid],
        "collected_at": event_time,
        "quarter_equity_observations": [{
            "schema_version": "quarter_equity.v1", "status": "known", "reason": None, "runtime_id": rt,
            "binding_id": sample_bid, "as_of": valued_at, "period_start_at": "2026-11-10T07:01:46Z",
            "pnl": cash - 100000.0, "equity": cash, "initial_cash": 100000.0, "cash": cash, "currency": "TWD",
            "fill_count": fills, "valuation_method": "fill_cash_ledger_mark_to_market",
        }],
        "ledger_book": {
            "account_facts": {"cash": cash, "fill_count": fills, "initial_cash": 100000.0, "positions": [],
                              "realized_pnl": realized, "total_costs": costs, "unavailable_reason": None},
            "binding_id": bid, "event_time": event_time, "refusal": None,
        },
    }


def _rows(snapshot_at=SNAP, mutate=None):
    rows = []
    for index, account in enumerate(ACCOUNTS):
        raw = _raw(account)
        if mutate is not None and index == 0:
            mutate(raw)
        rows.append(extract_binding_ledger_performance(
            _binding(account), raw, snapshot_at=snapshot_at, persona={"persona_id": account[0], "name": account[0]}))
    return rows


# --- flat-book rule -----------------------------------------------------------------------------

def test_three_hosted_flat_books_serve_zero_and_ok_capital_card(monkeypatch):
    rows = _rows()
    assert [row["pnl_today"] for row in rows] == [0.0, 0.0, 0.0]
    assert all(math.copysign(1.0, row["pnl_today"]) > 0 for row in rows)
    totals = compute_trading_portfolio_totals(rows)
    assert totals["pnlToday"] == 0.0 and totals["unavailable_reasons"] == {}
    assert totals["totalNav"] == totals["totalCash"] == 317771.806634 and totals["grossExposure"] == 0.0
    monkeypatch.setattr(pm12, "_management_trading_capital_snapshot", Mock(return_value=({}, totals, [])))
    store = Mock(spec_set=["list_runtime_bindings", "list_personas", "list_telemetry_summaries"])
    store.list_runtime_bindings.return_value = rows
    store.list_personas.return_value = [{"persona_id": a[0], "name": a[0]} for a in ACCOUNTS]
    store.list_telemetry_summaries.return_value = []
    surface = pm12._control_room_capital_snapshot(store, snapshot_at=SNAP)["meta"]["surfaces"]["capital_snapshot"]
    assert surface["status"] == "ok"
    assert "degraded_reasons" not in surface and "reason" not in surface


def _set(path, value):
    def apply(raw):
        node = raw
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] = value
    return apply


NEGATIVE_CONDITIONS = {
    "positions_source": _set(("positions_source",), "telemetry"),
    "book_refusal": _set(("ledger_book", "refusal"), "ledger_unavailable"),
    "book_unavailable_reason": _set(("ledger_book", "account_facts", "unavailable_reason"), "replay_failed"),
    "book_positions": _set(("ledger_book", "account_facts", "positions"), [{"symbol": "2330.TWSE", "quantity": 1}]),
    "event_time_too_old": _set(("ledger_book", "event_time"), "2026-12-14T08:00:00Z"),
    "telemetry_stale": _set(("staleness",), {"is_stale": True}),
    "fill_count": _set(("ledger_book", "account_facts", "fill_count"), 9),
    "cash": _set(("ledger_book", "account_facts", "cash"), 116455.30),
    "book_missing": _set(("ledger_book",), None),
}


@pytest.mark.parametrize("condition", sorted(NEGATIVE_CONDITIONS))
def test_each_flat_book_condition_alone_keeps_pnl_today_null(condition):
    row = _rows(mutate=NEGATIVE_CONDITIONS[condition])[0]
    assert row["pnl_today"] is None
    assert row["unavailable_reasons"]["pnl_today"] == "no_current_session_valuation"
    assert [r["pnl_today"] for r in _rows(mutate=NEGATIVE_CONDITIONS[condition])[1:]] == [0.0, 0.0]
    totals = compute_trading_portfolio_totals(_rows(mutate=NEGATIVE_CONDITIONS[condition]))
    assert totals["pnlToday"] is None and totals["unavailable_reasons"]["pnlToday"] == "no_current_session_valuation"


def test_raw_positions_condition_and_event_time_window():
    assert _rows(mutate=_set(("positions",), [{"symbol": "2330.TWSE"}]))[0]["pnl_today"] is None
    # Shortly after the 09:00 Taipei open (01:00Z): an event before the open counts only within 30 minutes.
    at = "2026-12-15T01:20:00Z"
    assert _rows(at, _set(("ledger_book", "event_time"), "2026-12-15T00:50:00Z"))[0]["pnl_today"] == 0.0
    assert _rows(at, _set(("ledger_book", "event_time"), "2026-12-15T00:50:00Z"))[0]["unavailable_reasons"] == {}
    assert _rows(at, _set(("ledger_book", "event_time"), "2026-12-15T00:40:00Z"))[0]["pnl_today"] is None
    # Any event at or after the open counts however old the snapshot is.
    assert _rows(SNAP, _set(("ledger_book", "event_time"), "2026-12-15T01:00:00Z"))[0]["pnl_today"] == 0.0


def test_book_with_holdings_and_no_valuation_today_stays_null():
    def holdings(raw):
        raw["positions"] = [{"symbol": "2330.TWSE", "quantity": 3}]
        raw["ledger_book"]["account_facts"]["positions"] = [{"symbol": "2330.TWSE", "quantity": 3}]
    row = _rows(mutate=holdings)[0]
    assert row["pnl_today"] is None and row["unavailable_reasons"]["pnl_today"] == "no_current_session_valuation"


def test_valued_sample_after_open_keeps_arithmetic():
    def traded_today(raw):
        raw["quarter_equity_observations"].append({
            **raw["quarter_equity_observations"][0], "as_of": "2026-12-15T05:30:00Z",
            "pnl": 16955.284196, "equity": 116955.284196, "cash": 116955.284196,
        })
    assert _rows(mutate=traded_today)[0]["pnl_today"] == 500.0


# --- expected session gaps ------------------------------------------------------------------------

def _with_holdings(raw):
    raw["positions"] = [{"symbol": "2330.TWSE", "quantity": 3}]
    raw["ledger_book"]["account_facts"]["positions"] = [{"symbol": "2330.TWSE", "quantity": 3}]


@pytest.mark.parametrize("snapshot_at,code", [(SUNDAY, "not_a_trading_day"), (BEFORE_OPEN, "session_not_open")])
@pytest.mark.parametrize("mutate", [None, _with_holdings], ids=["flat", "holdings"])
def test_closed_day_and_before_open_use_their_own_codes(snapshot_at, code, mutate):
    rows = _rows(snapshot_at, mutate)
    assert all(row["pnl_today"] is None for row in rows)
    assert {row["unavailable_reasons"]["pnl_today"] for row in rows} == {code}
    assert compute_trading_portfolio_totals(rows)["unavailable_reasons"]["pnlToday"] == code


@pytest.mark.parametrize("holiday", ["2026-10-09", "2026-10-23", "2026-12-25", "2027-01-01"])
def test_official_holiday_uses_not_a_trading_day(holiday):
    """Real governed TWSE holiday dates (weekday, 16:21 Taipei), no monkeypatching of the calendar."""
    snapshot_at = f"{holiday}T08:21:00Z"
    assert datetime.fromisoformat(holiday).weekday() < 5
    assert taiwan_session_state(snapshot_at)["is_trading_day"] is False
    rows = _rows(snapshot_at)
    assert all(row["pnl_today"] is None for row in rows)
    assert {row["unavailable_reasons"]["pnl_today"] for row in rows} == {"not_a_trading_day"}
    assert compute_trading_portfolio_totals(rows)["unavailable_reasons"]["pnlToday"] == "not_a_trading_day"


def test_ordinary_weekday_is_a_trading_day():
    assert taiwan_session_state(SNAP)["is_trading_day"] is True


def test_no_series_on_closed_day_is_still_the_expected_code():
    row = extract_binding_ledger_performance(
        _binding(ACCOUNTS[0]), {"runtime_binding_id": ACCOUNTS[0][2], "currency": "TWD"}, snapshot_at=SUNDAY)
    assert row["unavailable_reasons"]["pnl_today"] == "not_a_trading_day"


@pytest.mark.parametrize("snapshot_at,code", [(SUNDAY, "not_a_trading_day"), (BEFORE_OPEN, "session_not_open")])
def test_capital_surface_ok_for_expected_gaps_only(monkeypatch, snapshot_at, code):
    rows = _rows(snapshot_at)
    totals = compute_trading_portfolio_totals(rows)
    monkeypatch.setattr(pm12, "_management_trading_capital_snapshot", Mock(return_value=({}, totals, [])))
    store = Mock(spec_set=["list_runtime_bindings", "list_personas", "list_telemetry_summaries"])
    store.list_runtime_bindings.return_value = rows
    store.list_personas.return_value = [{"persona_id": a[0], "name": a[0]} for a in ACCOUNTS]
    store.list_telemetry_summaries.return_value = []
    result = pm12._control_room_capital_snapshot(store, snapshot_at=snapshot_at)
    assert result["data"]["pnlToday"] is None and result["data"]["unavailable_reasons"] == {"pnlToday": code}
    assert result["meta"]["surfaces"]["capital_snapshot"]["status"] == "ok"
    assert result["data"]["totalNav"] == 317771.806634


# --- degraded_contributors -------------------------------------------------------------------------

def test_aggregate_without_names_is_unchanged_and_ok_carries_no_list():
    surfaces = [{"status": "ok"}, {"status": "degraded", "reason": "x"}]
    out = mrs._aggregate_group_surface("g", surfaces, snapshot_at=SNAP)
    assert out == {"status": "degraded", "source": "bff_composed", "snapshot_at": SNAP,
                   "message": "One or more contributing surfaces for g are degraded."}
    ok = mrs._aggregate_group_surface("g", [{"status": "ok"}], snapshot_at=SNAP, contributor_names=["a"])
    assert ok == {"status": "ok", "source": "bff_composed", "snapshot_at": SNAP}


def test_aggregate_names_lowest_contributor_with_own_or_fixed_reason():
    inner = mrs._aggregate_group_surface(
        "inner", [{"status": "ok"}, {"status": "unavailable", "reason": "read_error"}], snapshot_at=SNAP,
        contributor_names=["a", "b"])
    outer = mrs._aggregate_group_surface(
        "outer", [inner, {"status": "degraded"}, {"status": "ok"}], snapshot_at=SNAP,
        contributor_names=["inner", "c", "d"])
    assert outer["degraded_contributors"] == [
        {"surface": "b", "status": "unavailable", "reason": "read_error"},
        {"surface": "c", "status": "degraded", "reason": "reason_not_reported"},
    ]


HEALTH_GROUPS = {
    "runtime": "list_runtime_bindings", "telemetry": "list_telemetry_summaries", "kill_switch": "get_kill_switch_status",
    "governance": "list_approval_queue_items", "incident": "list_incidents",
}


@pytest.fixture(autouse=True)
def _overview_build():
    token = mrs._NAME_DEGRADED_CONTRIBUTORS.set(True)  # what the overview build sets around its section reads
    yield
    mrs._NAME_DEGRADED_CONTRIBUTORS.reset(token)


def _service(store):
    return ManagementService(read_store=store, utc_now=lambda: SNAP)


def test_outside_the_overview_build_no_contributor_list_is_added():
    token = mrs._NAME_DEGRADED_CONTRIBUTORS.set(False)
    try:
        store = create_in_memory_read_surface_ports()
        health = _service(store).get_operator_health_status(snapshot_at=SNAP)
        assert health["meta"]["surfaces"]["health_status"]["status"] == "degraded"
        assert "degraded_contributors" not in health["meta"]["surfaces"]["health_status"]
        composed = _service(store).compose_management_cockpit_sections(
            {"runtime_health": health}, snapshot_at=SNAP)
        assert "degraded_contributors" not in composed["meta"]["surfaces"]["management_cockpit"]
    finally:
        mrs._NAME_DEGRADED_CONTRIBUTORS.reset(token)


@pytest.mark.parametrize("group", sorted(HEALTH_GROUPS))
def test_health_group_failure_is_named_on_health_and_on_cockpit(group):
    store = create_in_memory_read_surface_ports()

    def boom(*args, **kwargs):
        raise RuntimeError("down")
    assert hasattr(store, HEALTH_GROUPS[group])
    setattr(store, HEALTH_GROUPS[group], boom)
    health = _service(store).get_operator_health_status(snapshot_at=SNAP)
    surface = health["meta"]["surfaces"]["health_status"]
    named = {entry["surface"]: entry for entry in surface["degraded_contributors"]}
    assert named[group] == {"surface": group, "status": "unavailable", "reason": "read_error"}
    ok_groups = [g for g in ("runtime", "telemetry", "incident", "governance", "kill_switch") if g != group]
    assert all(g not in named for g in ok_groups if health["meta"]["surfaces"][g]["status"] == "ok")
    cockpit = _service(store).compose_management_cockpit_sections(
        {"runtime_health": health}, snapshot_at=SNAP, view="overview")["meta"]["surfaces"]
    assert group in {e["surface"] for e in cockpit["management_cockpit"]["degraded_contributors"]}
    assert cockpit["runtime_health"]["degraded_contributors"] == surface["degraded_contributors"]


TRADING_PULSE_CONTRIBUTORS = (
    "runtime_bindings", "telemetry_summaries", "paper_runtime_monitoring_sessions", "paper_live_drift_reports",
)


@pytest.mark.parametrize("dataset", TRADING_PULSE_CONTRIBUTORS)
def test_trading_pulse_dataset_failure_is_named_on_pulse_and_cockpit(monkeypatch, dataset):
    store = _build_hosted_dev_store()  # three paper runtimes, so monitoring coverage applies
    original = store.dataset_source
    store.dataset_source = lambda name: "local_snapshot" if name == dataset else original(name)
    client = _build_client(monkeypatch, store, snapshot_at=SNAP)
    response = client.get("/bff/management/trading-pulse", headers=OPERATOR_HEADERS)
    assert response.status_code == 200, response.text
    pulse = response.json()
    surface = pulse["meta"]["surfaces"]["management_trading_pulse"]
    assert surface["status"] == "degraded"
    assert dataset in {e["surface"] for e in surface["degraded_contributors"]}
    assert all({"surface", "status", "reason"} <= set(e) <= {"surface", "status", "reason", "members"} and e["reason"] != "reason_not_reported"
               for e in surface["degraded_contributors"])  # members now name the affected traders
    cockpit = ManagementService(read_store=store, utc_now=lambda: SNAP).compose_management_cockpit_sections(
        {"trading_pulse": pulse}, snapshot_at=SNAP, view="overview")["meta"]["surfaces"]
    for name in ("management_cockpit", "trading_pulse", "management_trading_pulse"):
        assert dataset in {e["surface"] for e in cockpit[name]["degraded_contributors"]}, name


def test_trading_pulse_row_health_failure_is_named_on_pulse_and_cockpit(monkeypatch):
    store = _build_hosted_dev_store()
    monkeypatch.setattr(mrs, "_trading_pulse_row_health_status", lambda row: "degraded")
    client = _build_client(monkeypatch, store, snapshot_at=SNAP)
    response = client.get("/bff/management/trading-pulse", headers=OPERATOR_HEADERS)
    assert response.status_code == 200, response.text
    pulse = response.json()
    surface = pulse["meta"]["surfaces"]["management_trading_pulse"]
    assert "trading_pulse_row_health" in {e["surface"] for e in surface["degraded_contributors"]}
    cockpit = ManagementService(read_store=store, utc_now=lambda: SNAP).compose_management_cockpit_sections(
        {"trading_pulse": pulse}, snapshot_at=SNAP, view="overview")["meta"]["surfaces"]
    for name in ("management_cockpit", "trading_pulse", "management_trading_pulse"):
        assert "trading_pulse_row_health" in {e["surface"] for e in cockpit[name]["degraded_contributors"]}, name


@pytest.mark.parametrize("name,surface_key", [("today", "today"), ("attention", "attention")])
def test_leaf_overview_surfaces_name_themselves(name, surface_key):
    sections = {name: {"meta": {"surfaces": {surface_key: {"status": "degraded", "reason": "cycle_owner_unconfigured"}}}}}
    surfaces = _service(create_in_memory_read_surface_ports()).compose_management_cockpit_sections(
        sections, snapshot_at=SNAP, view="overview")["meta"]["surfaces"]
    assert surfaces[surface_key]["degraded_contributors"] == [
        {"surface": surface_key, "status": "degraded", "reason": "cycle_owner_unconfigured"}]
    sections[name]["meta"]["surfaces"][surface_key].pop("reason")
    surfaces = _service(create_in_memory_read_surface_ports()).compose_management_cockpit_sections(
        sections, snapshot_at=SNAP, view="overview")["meta"]["surfaces"]
    assert surfaces[surface_key]["degraded_contributors"][0]["reason"] == "reason_not_reported"


def test_ok_overview_surfaces_carry_neither_list():
    ok = {"status": "ok"}
    sections = {n: {"meta": {"surfaces": {k: dict(ok)}}} for n, k in (
        ("runtime_health", "health_status"), ("trading_pulse", "management_trading_pulse"),
        ("today", "today"), ("attention", "attention"))}
    surfaces = _service(create_in_memory_read_surface_ports()).compose_management_cockpit_sections(
        copy.deepcopy(sections), snapshot_at=SNAP, view="overview")["meta"]["surfaces"]
    for name, surface in surfaces.items():
        assert "degraded_contributors" not in surface and "degraded_reasons" not in surface, name
