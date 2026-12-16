"""BFF-COCKPIT-CAUSE-CODES-HOLIDAYS-20261215: every degraded cockpit contributor names a code and its traders.

Rows are the hosted dev store of the cockpit overview tests (three paper runtimes recorded 2026-12-15).
"""
from __future__ import annotations

import copy
import json
from typing import Any, Dict, List

import pytest

from services.control_plane.bff.management_read_models import service as mrs
from services.control_plane.bff.management_read_models.service import COCKPIT_CAUSE_CODES
from unittest.mock import Mock

from services.control_plane.bff.management_read_models.trading_performance import (
    compute_trading_portfolio_totals,
    taiwan_session_state,
)
from services.control_plane.bff.pm12 import service as pm12
from services.control_plane.bff.tests.test_cockpit_pnl_today_reasons import (
    ACCOUNTS,
    SNAP,
    _rows,
    _with_holdings,
)
from services.control_plane.bff.tests.test_cockpit_trading_overview import (
    OPERATOR_HEADERS,
    _build_client,
    _build_hosted_dev_store,
)

CONTRACT = __import__("pathlib").Path(__file__).resolve().parents[1] / "BFF_API_CONTRACT.md"


@pytest.fixture(autouse=True)
def _overview_build():
    token = mrs._NAME_DEGRADED_CONTRIBUTORS.set(True)
    yield
    mrs._NAME_DEGRADED_CONTRIBUTORS.reset(token)
    while _RESTORE:
        mrs.authorization = _RESTORE.pop()
        mrs.verified_caller_tenant = _RESTORE.pop()


def _pulse(monkeypatch, store) -> List[Dict[str, Any]]:
    response = _build_client(monkeypatch, store, snapshot_at=SNAP).get(
        "/bff/management/trading-pulse", headers=OPERATOR_HEADERS)
    assert response.status_code == 200, response.text
    return response.json()["meta"]["surfaces"]["management_trading_pulse"].get("degraded_contributors") or []


def _dataset(name, source):
    def force(store):
        original = store.dataset_source
        store.dataset_source = lambda ds: source if ds == name else original(ds)
    return force


def _no_telemetry(store):
    store.list_telemetry_summaries = lambda *a, **kw: []


def _no_personas(store):
    def boom(*a, **kw):
        raise RuntimeError("down")
    store.list_personas = boom


def _as_live(store):
    original = store.list_runtime_bindings

    def rebind(*a, **kw):
        rows = original(*a, **kw)
        for row in rows:
            if row.get("status") in ("running", "paused") and "probe" not in str(row.get("persona_id")) \
                    and "agora" not in str(row.get("persona_id")):
                row["deployment_stage"] = row["deployment_mode"] = "live"
        return rows
    store.list_runtime_bindings = rebind


def _ended_sessions(store):
    traders = [b for b in store.list_runtime_bindings() if b.get("runtime_id") in {
        "rt-3b65a843", "rt-3252fa75", "rt-ad81501b"}]
    sessions = [{
        "session_id": f"pms-{b['runtime_id']}", "session_type": "paper_runtime_monitoring",
        "binding_id": b["binding_id"], "runtime_binding_id": b["binding_id"], "runtime_id": b["runtime_id"],
        "persona_id": b["persona_id"], "tenant_id": b["tenant_id"], "active": False,
        "started_at": "2026-12-15T01:00:00Z", "ended_at": "2026-12-15T05:00:00Z",
        "last_heartbeat_at": "2026-12-15T04:59:00Z",
    } for b in traders]
    store.list_paper_runtime_monitoring_sessions = lambda *a, **kw: copy.deepcopy(sessions)
    store.list_authoritative_paper_runtime_monitoring_sessions = lambda *a, **kw: copy.deepcopy(sessions)


def _unclaimed_binding(store):
    original = store.list_runtime_bindings

    def rows(*a, **kw):
        out = original(*a, **kw)
        out.append({**copy.deepcopy(out[-1]), "id": "rb-unclaimed", "binding_id": "rb-unclaimed",
                    "runtime_binding_id": "rb-unclaimed", "runtime_id": "rt-unclaimed",
                    "tenant_id": None, "metadata": {}, "status": "paused"})
        return out
    store.list_runtime_bindings = rows


def _bindings_down(store):
    def boom(*a, **kw):
        raise RuntimeError("down")
    store.list_runtime_bindings = boom


_RESTORE: List[Any] = []


def _no_tenant(store):
    """The caller's tenant cannot be verified: the real scope read must refuse it."""
    def refuse():
        raise PermissionError("tenant unverified")
    _RESTORE.append(mrs.verified_caller_tenant)
    mrs.verified_caller_tenant = refuse
    _RESTORE.append(mrs.authorization)

    class _Bearer:
        def get(self, default=None):
            return "Bearer operator"
    mrs.authorization = _Bearer()


CAUSES = [
    ("runtime_bindings", "source_unavailable", _dataset("runtime_bindings", "unavailable")),
    ("telemetry_summaries", "source_unavailable", _dataset("telemetry_summaries", "missing")),
    ("paper_runtime_monitoring_sessions", "source_unavailable", _dataset("paper_runtime_monitoring_sessions", "unavailable")),
    ("paper_live_drift_reports", "source_unavailable", _dataset("paper_live_drift_reports", "unavailable")),
    ("runtime_bindings", "served_from_local_snapshot", _dataset("runtime_bindings", "local_snapshot")),
    ("telemetry_summaries", "served_from_local_snapshot", _dataset("telemetry_summaries", "local_snapshot")),
    ("paper_runtime_monitoring_sessions", "served_from_local_snapshot",
     _dataset("paper_runtime_monitoring_sessions", "local_snapshot")),
    ("paper_live_drift_reports", "served_from_local_snapshot", _dataset("paper_live_drift_reports", "local_snapshot")),
    ("runtime_bindings", "persona_directory_unavailable", _no_personas),
    ("telemetry_summaries", "telemetry_summary_missing", _no_telemetry),
    ("paper_runtime_monitoring_sessions", "monitoring_session_missing", lambda store: None),
    ("trading_pulse_row_health", "monitoring_session_missing", lambda store: None),
    ("trading_pulse_row_health", "monitoring_session_ended", _ended_sessions),
    ("paper_live_drift_reports", "drift_report_missing", _as_live),
    ("runtime_bindings", "binding_identity_unverified", _unclaimed_binding),
    ("runtime_bindings", "runtime_bindings_unavailable", _bindings_down),
    ("runtime_bindings", "tenant_scope_unverified", _no_tenant),
]

MEMBER_CODES = {
    "telemetry_summary_missing", "monitoring_session_missing", "monitoring_session_ended", "drift_report_missing"}
TRADERS = sorted(["衡岳", "澄川", "青禾"])


@pytest.mark.parametrize("surface,code,force", CAUSES, ids=[f"{s}-{c}" for s, c, _ in CAUSES])
def test_each_forced_cause_names_its_exact_surface_and_code(monkeypatch, surface, code, force):
    store = _build_hosted_dev_store()
    force(store)
    named = {e["surface"]: e for e in _pulse(monkeypatch, store)}
    assert surface in named, named
    assert named[surface]["reason"] == code
    assert all(e["reason"] != mrs.REASON_NOT_REPORTED for e in named.values())
    if code in MEMBER_CODES:
        members = named[surface]["members"]
        assert sorted(m["persona_name"] for m in members) == TRADERS
        assert {m["reason"] for m in members} == {code}
        assert all(m["persona_id"] for m in members)
        assert len({(m["persona_id"], m["reason"]) for m in members}) == len(members)
    else:
        assert "members" not in named[surface]


def test_row_health_names_each_runtimes_failed_check_once_per_trader(monkeypatch):
    store = _build_hosted_dev_store()
    _no_telemetry(store)
    named = {e["surface"]: e for e in _pulse(monkeypatch, store)}
    health = named["trading_pulse_row_health"]
    assert health["reason"] == "telemetry_summary_missing"
    assert {m["reason"] for m in health["members"]} <= {
        "telemetry_summary_missing", "monitoring_session_missing", "monitoring_session_ended"}
    keys = [(m["persona_id"], m["reason"]) for m in health["members"]]
    assert keys and len(keys) == len(set(keys))


@pytest.mark.parametrize("check,status,code", [
    ("telemetry_summary", "unavailable", "telemetry_summary_missing"),
    ("paper_runtime_monitoring", "unavailable", "monitoring_session_missing"),
    ("paper_runtime_monitoring", "degraded", "monitoring_session_ended"),
])
def test_row_health_check_maps_to_code(check, status, code):
    row = {"persona_id": "p", "persona_name": "P", "row_health": {"checks": {check: {"status": status}}}}
    assert mrs._row_health_reasons(row) == [code]
    assert mrs._affected_members([row, dict(row)], mrs._row_health_reasons) == [
        {"persona_id": "p", "persona_name": "P", "reason": code}]


def test_attention_names_an_unreadable_incident_source():
    store = _build_hosted_dev_store()

    def boom(*a, **kw):
        raise RuntimeError("down")
    store.list_incidents = boom
    service = mrs.ManagementService(read_store=store, utc_now=lambda: SNAP)
    section = service._build_cockpit_attention_section(
        runtime_health={}, trading_pulse={"data": {"runtime_rows": []}}, snapshot_at=SNAP)
    surface = section["meta"]["surfaces"]["attention"]
    assert (surface["status"], surface["reason"]) == ("unavailable", "source_unavailable")
    token = mrs._NAME_DEGRADED_CONTRIBUTORS.set(False)
    try:
        assert "reason" not in service._build_cockpit_attention_section(
            runtime_health={}, trading_pulse={"data": {"runtime_rows": []}}, snapshot_at=SNAP,
        )["meta"]["surfaces"]["attention"]
    finally:
        mrs._NAME_DEGRADED_CONTRIBUTORS.reset(token)


def test_every_emitted_name_and_code_is_in_the_closed_list(monkeypatch):
    names, codes = set(COCKPIT_CAUSE_CODES["contributors"]), set(COCKPIT_CAUSE_CODES["reasons"])
    for _surface, _code, force in CAUSES:
        store = _build_hosted_dev_store()
        force(store)
        for entry in _pulse(monkeypatch, store):
            assert entry["surface"] in names, entry
            assert entry["reason"] in codes, entry
            assert all(m["reason"] in codes for m in entry.get("members", []))
    store = _build_hosted_dev_store()
    store.list_incidents = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("down"))
    service = mrs.ManagementService(read_store=store, utc_now=lambda: SNAP)
    attention = service._build_cockpit_attention_section(
        runtime_health={}, trading_pulse={"data": {"runtime_rows": []}}, snapshot_at=SNAP,
    )["meta"]["surfaces"]["attention"]
    assert attention["surface" if "surface" in attention else "status"] and "attention" in names
    assert attention["reason"] in codes


def test_contract_shows_the_same_closed_list():
    text = CONTRACT.read_text()
    for value in (*COCKPIT_CAUSE_CODES["contributors"], *COCKPIT_CAUSE_CODES["reasons"]):
        assert f"`{value}`" in text, value
    assert json.dumps(sorted(COCKPIT_CAUSE_CODES)) == '["contributors", "reasons"]'


def test_outside_the_overview_build_surfaces_carry_no_cause(monkeypatch):
    token = mrs._NAME_DEGRADED_CONTRIBUTORS.set(False)
    try:
        store = _build_hosted_dev_store()
        _dataset("telemetry_summaries", "local_snapshot")(store)
        assert _pulse(monkeypatch, store) == []
        response = _build_client(monkeypatch, store, snapshot_at=SNAP).get(
            "/bff/management/trading-pulse", headers=OPERATOR_HEADERS)
        for surface in response.json()["meta"]["surfaces"].values():
            if isinstance(surface, dict):
                assert "reason" not in surface and "members" not in surface, surface
    finally:
        mrs._NAME_DEGRADED_CONTRIBUTORS.reset(token)



def test_real_hosted_rows_name_the_three_traders_with_no_monitoring_session(monkeypatch):
    named = {e["surface"]: e for e in _pulse(monkeypatch, _build_hosted_dev_store())}
    for surface in ("paper_runtime_monitoring_sessions", "trading_pulse_row_health"):
        assert named[surface]["reason"] == "monitoring_session_missing"
        assert sorted(m["persona_name"] for m in named[surface]["members"]) == sorted(["衡岳", "澄川", "青禾"])
        assert {m["reason"] for m in named[surface]["members"]} == {"monitoring_session_missing"}


# --- holidays: the governed calendar, no monkeypatch ---------------------------------------------------

@pytest.mark.parametrize("snapshot_at,trading", [
    ("2026-12-25T02:00:00Z", False),  # Friday, 10:00 Taipei: governed closure
    ("2026-12-24T02:00:00Z", True),
    ("2026-12-28T02:00:00Z", True),
    ("2026-10-23T02:00:00Z", False),  # typhoon closure
])
def test_session_state_uses_the_governed_calendar(snapshot_at, trading):
    state = taiwan_session_state(snapshot_at)
    assert state["is_trading_day"] is trading and state["in_session"] is trading
    if not trading:
        assert state["reason"] == "official_holiday"


@pytest.mark.parametrize("mutate", [None, _with_holdings], ids=["flat", "holdings"])
def test_christmas_pnl_today_is_not_a_trading_day_and_capital_is_ok(monkeypatch, mutate):
    snapshot_at = "2026-12-25T08:21:00Z"
    rows = _rows(snapshot_at, mutate)
    assert all(row["pnl_today"] is None for row in rows)
    totals = compute_trading_portfolio_totals(rows)
    assert totals["unavailable_reasons"]["pnlToday"] == "not_a_trading_day"
    monkeypatch.setattr(pm12, "_management_trading_capital_snapshot", Mock(return_value=({}, totals, [])))
    store = Mock(spec_set=["list_runtime_bindings", "list_personas", "list_telemetry_summaries"])
    store.list_runtime_bindings.return_value = rows
    store.list_personas.return_value = [{"persona_id": a[0], "name": a[0]} for a in ACCOUNTS]
    store.list_telemetry_summaries.return_value = []
    result = pm12._control_room_capital_snapshot(store, snapshot_at=snapshot_at)
    assert result["data"]["pnlToday"] is None
    assert result["data"]["unavailable_reasons"] == {"pnlToday": "not_a_trading_day"}
    assert result["meta"]["surfaces"]["capital_snapshot"]["status"] == "ok"


@pytest.mark.parametrize("snapshot_at,expected", [
    ("2026-12-24T02:00:00Z", "running_in_session"),  # trading day: no running runtime is a fault
    ("2026-12-25T02:00:00Z", "paused_outside_session"),  # holiday: closed session, paused is expected
])
def test_runtime_freshness_treats_a_holiday_as_a_closed_session(snapshot_at, expected):
    store = _build_hosted_dev_store(runtime_status="paused")
    health = mrs.ManagementService(read_store=store, utc_now=lambda: snapshot_at).get_operator_health_status(
        snapshot_at=snapshot_at)
    runtime = next(g for g in health["groups"] if g["group_id"] == "runtime")
    assert runtime["details"].get("expected_state") == expected, runtime["details"]
