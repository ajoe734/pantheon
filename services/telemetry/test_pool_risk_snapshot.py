"""PoolRiskSnapshot: one row per paper pool and trading day, from owner valuation facts."""

from __future__ import annotations

import contextlib
import copy
import functools
import importlib
import itertools
import json
import os
import random
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

import pytest

from services.telemetry import pool_risk_snapshot as prs
from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore
from services.telemetry.test_runtime_summary_projection import (
    _RECORDED_2330_CALENDAR_EVIDENCE as CALENDAR,
    _event,
)

POOL = "pool-paper-001"


@pytest.fixture(autouse=True)
def _no_fsync(monkeypatch):
    """These tests write thousands of summaries and assert no durability; fsync only spends the CI time limit."""
    monkeypatch.setattr(os, "fsync", lambda _fd: None)


def _weekdays(count, start=date(2026, 10, 27)):
    days, cursor = [], start
    while len(days) < count:
        if cursor.weekday() < 5:
            days.append(cursor)
        cursor += timedelta(days=1)
    return days


def valuation(day, equity, *, notional=1000.0, limit=2.0, runtime="rt-paper-001", binding="rtb-paper-001",
              created=None, fills=1, risk_off=0.10, digest="d" * 64, warn=None, version="3"):
    """A pnl_snapshot in the recorded Paper shape (mark as_of is the bar date, calendar evidence on the mark)."""
    at = f"{day.isoformat()}T00:00:00Z"
    event = _event("pnl_snapshot", created_at=created or f"{day.isoformat()}T06:00:00Z")
    event.update(runtime_id=runtime, binding_id=binding, event_id=f"v-{runtime}-{day}-{equity}",
                 pnl_as_of=at)
    event["metrics"] = {
        "pnl": equity - 100000.0, "portfolio_value": equity, "initial_cash": 100000.0,
        "cash": equity - notional, "pnl_period_start_at": "2026-10-01T00:00:00Z", "pnl_currency": "TWD",
        "valuation_mark_count": 1, "fill_count": fills,
    }
    event["metadata"].update({
        "valuation_method": "fill_cash_ledger_mark_to_market", "valuation_as_of": at,
        "mark_refs": [{"symbol": "2330.TW", "price": 1000.0, "as_of": at, "source_ref": "owner-daily-bar",
                       "calendar_evidence": copy.deepcopy(CALENDAR)}],
        "position_facts": [{"symbol": "2330.TW", "quantity": notional / 1000.0, "multiplier": 1.0,
                            "mark_price": 1000.0, "notional": notional}],
        "risk_policy_facts": {"risk_policy_id": "pol-1", "risk_policy_version": version,
                              "risk_policy_digest": digest, "gross_limit": limit,
                              "drawdown_risk_off": risk_off,
                              **({"drawdown_warn": warn} if warn is not None else {})},
    })
    return event


def rows_of(store, runtime="rt-paper-001"):
    return store.get(runtime)["pool_risk_snapshots"]


def make(tmp_path):
    return RuntimeSummaryProjectionStore(path=str(tmp_path / "s.json"))


def test_one_row_per_day_across_replay_duplicate_out_of_order_and_restart(tmp_path):
    store = make(tmp_path)
    days = _weekdays(3)
    events = [valuation(d, 100000.0 + i * 100) for i, d in enumerate(days)]
    for event in (events[2], events[0], events[1], events[1], {**events[0], "event_id": "replay-new-id"}):
        store.project_event(event)
    restarted = RuntimeSummaryProjectionStore(path=str(tmp_path / "s.json"))
    restarted.project_event(events[2])
    rows = rows_of(restarted)
    assert [r["as_of"] for r in rows] == [d.isoformat() for d in days]
    assert all(r["pool_id"] == POOL for r in rows)
    assert rows[0]["policy_ref"] == {"risk_policy_id": "pol-1", "risk_policy_version": "3",
                                     "risk_policy_digest": "d" * 64}
    # history dependent fields are order independent
    assert rows[2]["peak_equity"] == 100200.0 and rows[2]["drawdown_pct"] == 0.0


def test_binding_rollover_keeps_one_row_per_pool_day(tmp_path):
    store = make(tmp_path)
    day = _weekdays(1)[0]
    store.project_event(valuation(day, 100000.0, binding="rtb-paper-001"))
    rolled = valuation(day, 100000.0, binding="rtb-paper-002", created=f"{day}T07:00:00Z")
    rolled["persona_capital_binding_id"] = "pcb-paper-001"
    rolled["metadata"]["runtime_binding_effective_at"] = f"{day}T06:30:00Z"
    store.project_event(rolled)
    rows = rows_of(store)
    assert len(rows) == 1


def test_late_correction_replaces_row_and_keeps_previous_digest(tmp_path):
    store = make(tmp_path)
    day = _weekdays(1)[0]
    store.project_event(valuation(day, 100000.0))
    first = rows_of(store)[0]
    corrected = valuation(day, 99000.0, created=f"{day}T09:00:00Z")
    corrected["pnl_as_of"] = f"{day}T00:00:01Z"
    corrected["metadata"]["valuation_as_of"] = corrected["pnl_as_of"]
    corrected["metadata"]["mark_refs"][0]["as_of"] = f"{day}T00:00:00Z"
    store.project_event(corrected)
    rows = rows_of(store)
    assert len(rows) == 1
    assert rows[0]["equity"] == 99000.0
    assert rows[0]["previous_digest"] == first["digest"] and rows[0]["revision"] == 2


def test_before_close_valuation_writes_nothing(tmp_path):
    store = make(tmp_path)
    day = _weekdays(1)[0]
    summary = store.project_event(valuation(day, 100000.0, created=f"{day}T03:00:00Z"))
    assert not summary.get("_pool_risk_snapshot_rows")
    assert summary["pool_risk_snapshot_last_skip"] == "before_market_close"


def test_holiday_is_not_a_trading_day(tmp_path):
    store = make(tmp_path)
    summary = store.project_event(valuation(date(2026, 10, 23), 100000.0))
    assert not summary.get("_pool_risk_snapshot_rows")
    assert summary["pool_risk_snapshot_last_skip"] == "not_a_trading_day"


def test_values_null_with_reason_and_short_series_have_no_vol_or_cvar(tmp_path):
    store = make(tmp_path)
    days = _weekdays(5)
    for i, d in enumerate(days):
        store.project_event(valuation(d, 100000.0 + i * 50))
    row = rows_of(store)[-1]
    assert row["realized_vol_20d"] is None and row["cvar_95"] is None
    assert row["nulls"]["realized_vol_20d"] == "under_20_consecutive_returns"
    assert row["risk_budget_factor"] is None
    for key in ("effective_bets", "turnover_20d", "ladder_state", "breaches"):
        assert row[key] is None and row["nulls"][key]
    assert row["gross_exposure"] == pytest.approx(1000.0 / row["equity"])
    assert row["gross_utilisation"] == pytest.approx(row["gross_exposure"] / 2.0)


def test_missing_policy_limit_is_null_never_zero(tmp_path):
    store = make(tmp_path)
    day = _weekdays(1)[0]
    event = valuation(day, 100000.0)
    event["metadata"]["risk_policy_facts"] = {"unavailable_reason": "RiskPolicyError"}
    store.project_event(event)
    row = rows_of(store)[0]
    assert row["gross_limit"] is None and row["gross_utilisation"] is None
    assert row["nulls"]["gross_limit"] == "policy_gross_limit_missing"
    assert row["policy_ref"] == {"unavailable_reason": "RiskPolicyError"}


def test_twenty_days_give_vol_cvar_and_recorded_risk_budget_factor(tmp_path):
    store = make(tmp_path)
    days = _weekdays(22)
    equity = 100000.0
    for i, d in enumerate(days):
        equity *= 1.0 + (0.01 if i % 2 else -0.005)
        store.project_event(valuation(d, round(equity, 2), notional=100000.0))
    row = rows_of(store)[-1]
    assert row["realized_vol_20d"] > 0 and row["cvar_95"] < 0
    inputs = row["risk_budget_factor_inputs"]
    assert inputs["applied"] is False and inputs["window_rows"] == 20
    assert row["risk_budget_factor"] == pytest.approx(min(1.0, inputs["mean_gross_utilisation"] / 1.0), abs=1e-6)


def test_retention_cap_deletes_overflow_on_write():
    rows = [{"pool_id": "p", "as_of": (date(2020, 1, 1) + timedelta(days=i)).isoformat()} for i in range(405)]
    kept = prs.enforce_retention(rows)
    assert len(kept) == 400 and kept[0]["as_of"] == rows[5]["as_of"]


def test_served_payload_is_bounded_and_row_is_about_one_kb(tmp_path):
    store = make(tmp_path)
    for i, d in enumerate(_weekdays(30)):
        store.project_event(valuation(d, 100000.0 + i))
    served = store.get("rt-paper-001")
    assert len(served["pool_risk_snapshots"]) == 20 and len(served["pool_observations"]) == 20
    assert "_pool_risk_snapshot_rows" not in served
    row_bytes = len(json.dumps(served["pool_risk_snapshots"][-1]))
    assert row_bytes < 2500
    assert len(json.dumps(served["pool_risk_snapshots"])) < 50_000


@functools.lru_cache(maxsize=None)  # the root conftest purges it per test; recompiling it dominated CI time
def _pool_health_module():
    path = str(Path(__file__).resolve().parents[1] / "control-plane" / "persona")
    sys.path.insert(0, path)
    try:
        sys.modules.pop("pool_policy", None)
        return importlib.import_module("pool_policy")
    finally:
        sys.path.remove(path)


def test_real_pool_health_reads_a_real_summary_idle_and_active(tmp_path):
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    store = make(tmp_path)
    for i, d in enumerate(_weekdays(20)):
        store.project_event(valuation(d, 100000.0 + i * 10, notional=50000.0))
    summary = store.get("rt-paper-001")
    health = pool_policy.pool_health([], {}, summary["pool_observations"], policy)
    assert health["gross_utilisation"]["status"] == "known"
    assert health["drawdown_utilisation"]["status"] == "known"
    assert health["idle_day_share"] == {"status": "known", "value": 0.0, "reason": None}

    idle = make(tmp_path / "idle") if (tmp_path / "idle").mkdir() is None else None
    start = _weekdays(1)[0]
    first = _event("heartbeat", created_at=f"{start}T01:00:00Z")
    first.update(runtime_id="rt-idle", event_id="idle-seed")
    seed = valuation(start, 100000.0, notional=0.0, runtime="rt-idle", fills=0)
    seed["metadata"]["position_facts"] = []
    seed["metadata"]["mark_refs"] = []
    seed["metrics"]["valuation_mark_count"] = 0
    seed["metrics"]["cash"] = 100000.0
    # The runtime publishes the never-filled book (no positions, fill_count 0): that is what makes the account flat.
    idle.project_event(_idle_state_snapshot(start, runtime="rt-idle", created=f"{start}T01:00:00Z"))
    idle.project_event(seed)
    for d in _weekdays(21)[1:]:
        beat = _event("heartbeat", created_at=f"{d}T06:00:00Z")
        beat.update(runtime_id="rt-idle", event_id=f"beat-{d}")
        idle.project_event(beat)
    idle_summary = idle.get("rt-idle")
    observations = idle_summary["pool_observations"]
    assert len(observations) == 20
    idle_health = pool_policy.pool_health([], {}, observations, policy)
    assert idle_health["gross_utilisation"]["status"] == "known"
    assert idle_health["gross_utilisation"]["value"] == 0.0
    assert idle_health["idle_day_share"]["value"] == 1.0
    assert "low_risk_budget_utilisation" in idle_health["demand_reasons"]


def test_unvalued_position_after_close_is_a_null_row_not_zero(tmp_path):
    store = make(tmp_path)
    day = _weekdays(1)[0]
    seed = _event("heartbeat", created_at=f"{day}T06:00:00Z")
    seed.update(runtime_id="rt-paper-001")
    store.project_event(seed)
    row = store.get("rt-paper-001")["pool_risk_snapshots"][0]
    assert row["equity"] is None and row["gross_exposure"] is None
    assert row["nulls"]["equity"] == "no_known_owner_valuation"


# No file outside telemetry may read these names: the snapshot is measurement-only. The strategy
# paper-results route reads the compact pool_equity_history instead, so no path is excused.
_PAPER_RESULTS_FILES = ("control-plane/bff/strategies/paper_results.py",
                        "control-plane/bff/strategies/routes/detail.py")
_SNAPSHOT_GUARD_NAMES = ("pool_risk_snapshots", "risk_budget_factor_inputs",
                         "_pool_risk_snapshot_rows", "risk_budget_factor")


def _snapshot_guard_hits(rel, text):
    """Names this file may not read. risk_budget_factor is checked on text with the
    longer guarded names removed, so risk_budget_factor_inputs is not double counted."""
    hits = []
    for name in _SNAPSHOT_GUARD_NAMES:
        if name == "risk_budget_factor":
            # other files legitimately derive their own factor; the strategy paper-results
            # files must not read the snapshot's value
            if rel in _PAPER_RESULTS_FILES and "risk_budget_factor" in text.replace("risk_budget_factor_inputs", ""):
                hits.append(name)
        elif name in text:
            hits.append(name)
    return hits


def test_snapshot_guard_has_no_excused_path_and_the_paper_results_files_are_clean():
    root = Path(__file__).resolve().parents[1]
    for rel in _PAPER_RESULTS_FILES:
        assert _snapshot_guard_hits(rel, "x = d['risk_budget_factor']") == ["risk_budget_factor"]
        assert "pool_risk_snapshots" in _snapshot_guard_hits(rel, "rows = summary['pool_risk_snapshots']")
        text = (root / rel).read_text(encoding="utf-8")
        assert _snapshot_guard_hits(rel, text) == [], rel


def test_risk_budget_factor_changes_nothing_that_sizes_or_allocates():
    root = Path(__file__).resolve().parents[1]
    readers = []
    for path in root.rglob("*.py"):
        text = path.read_text(encoding="utf-8", errors="ignore")
        rel = path.relative_to(root).as_posix()
        if rel.startswith("telemetry/") or "/test_" in rel or rel.split("/")[-1].startswith("test_"):
            continue
        hits = _snapshot_guard_hits(rel, text)
        if hits:
            readers.append((rel, hits))
    assert readers == [], f"snapshot is measurement-only; unexpected readers: {readers}"
    # the allocation consumer derives its own factor from pool health and ignores the snapshot's value
    spec = importlib.util.spec_from_file_location(
        "persona_evaluator_agent", root / "persona-evaluator-agent" / "persona_evaluator_agent.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    health = {"gross_utilisation": {"status": "known", "value": 0.5}}
    baseline = module.pool_health_factors(health, {"budget_full": 1.0})
    polluted = module.pool_health_factors({**health, "risk_budget_factor": 0.01,
                                           "pool_risk_snapshots": [{"risk_budget_factor": 0.01}]},
                                          {"budget_full": 1.0})
    assert baseline == polluted and baseline["risk_budget_factor"] == 0.5


def test_owner_stamps_closing_positions_at_marks_and_policy_facts_on_the_valuation_event():
    from services.execution.lean_runtime.paper_runtime import position_facts_from
    facts = position_facts_from(
        [{"symbol": "2330.TW", "quantity": 90, "multiplier": 1}, {"symbol": "0050.TW", "quantity": -10},
         {"symbol": "FLAT.TW", "quantity": 0}, {"symbol": "NOMARK.TW", "quantity": 5}],
        {"2330.TW": 221.0, "0050.TW": 150.0})
    by_symbol = {f["symbol"]: f for f in facts}
    assert set(by_symbol) == {"2330.TW", "0050.TW", "NOMARK.TW"}
    assert by_symbol["2330.TW"]["notional"] == 19890.0 and by_symbol["0050.TW"]["notional"] == -1500.0
    assert by_symbol["NOMARK.TW"]["notional"] is None  # unmarked stays null, never zero
    base, _ = prs.build_base(valuation={"as_of": "2026-10-27T00:00:00Z", "equity": 100000.0, "cash": 80000.0,
                                        "initial_cash": 100000.0, "mark_refs": [{"as_of": "2026-10-27T00:00:00Z"}]},
                             metadata={"position_facts": facts}, pool_id="p", binding="b",
                             event_created_at="2026-10-27T07:00:00Z")
    assert base["gross_notional"] is None and base["nulls_base"]["gross_notional"] == "position_mark_missing"


OPEN_ROW = {  # the runtime's open 2330.TW row as ledger_book_from_state publishes it
    "instrument_id": "eq:2330", "symbol": "2330.TW", "normalised_underlying": "2330", "kind": "cash_share",
    "contract": None, "contract_month": None, "multiplier": 1.0, "quantity": 10.0,
    "average_entry_price": 100.0, "costs": 0.0, "realized_pnl": 0.0, "status": "open",
    "opened_session": "2026-10-29", "last_fill_session": "2026-10-29"}


def _idle_state_snapshot(day, *, runtime="rt-3252fa75", binding="rtb-paper-001", created=None,
                         initial_cash=100000.0, cash=100000.0, fill_count=0,
                         limit=0.10, risk_off=0.10, digest="e" * 64, effective_at=None, positions=(),
                         account_facts=None):
    created = created or f"{day.isoformat()}T01:00:00Z"
    event = _event("runtime_state_snapshot", created_at=created)
    # The runtime's published book: flat means it lists no positions (never an absent list).
    clock = [int(part) for part in created[11:19].split(":")]
    revision = day.toordinal() * 100000 + clock[0] * 3600 + clock[1] * 60 + clock[2]
    event.update(runtime_id=runtime, binding_id=binding, event_id=f"rss-{runtime}-{day}")
    event["metrics"] = {"state_snapshot": 1}
    event["metadata"].update({
        "runtime_package": "paper_execution_runtime",
        "performance_telemetry": {"status": "no_fills" if fill_count == 0 else "unchanged", "fill_count": fill_count},
        "member_virtual_books": [],
        "account_facts": account_facts if account_facts is not None else {
            "initial_cash": initial_cash, "cash": cash, "fill_count": fill_count, "ledger_revision": revision,
            "realized_pnl": 0.0, "total_costs": 0.0, "positions": [dict(r) for r in positions],
            "binding_lineage": [binding], "turnover_by_session": {}, "unavailable_reason": None},
        "risk_policy_facts": {
            "risk_policy_id": "rp-paper-low-v2",
            "risk_policy_version": "2.0",
            "risk_policy_digest": digest,
            "gross_limit": limit,
            "max_leverage": 1.0,
            "drawdown_risk_off": risk_off,
            "drawdown_warn": 0.05,
        },
    })
    if effective_at:
        event["metadata"]["runtime_binding_effective_at"] = effective_at
    return event


def test_never_filled_runtime_with_only_heartbeats_and_one_state_snapshot_passes_daily_check(tmp_path):
    store = make(tmp_path)
    day = date(2026, 11, 25)
    # Heartbeat before close, one runtime_state_snapshot, and heartbeats after close.
    hb_open = _event("heartbeat", created_at=f"{day.isoformat()}T01:00:00Z")
    hb_open.update(runtime_id="rt-3252fa75", event_id="hb-open")
    snap = _idle_state_snapshot(day, created=f"{day.isoformat()}T01:00:01Z")
    hb_close = _event("heartbeat", created_at=f"{day.isoformat()}T06:00:00Z")
    hb_close.update(runtime_id="rt-3252fa75", event_id="hb-close")
    for ev in (hb_open, snap, hb_close):
        store.project_event(ev)

    served = store.get("rt-3252fa75")
    rows = served["pool_risk_snapshots"]
    assert len(rows) == 1
    row = rows[0]
    assert row["as_of"] == "2026-11-25"
    assert row["equity"] == 100000.0
    assert row["initial_cash"] == 100000.0
    assert row["cash"] == 100000.0
    assert row["equity_basis"] == "flat_never_filled_initial_cash"
    assert row["gross_notional"] == 0.0 and row["net_notional"] == 0.0
    assert row["gross_exposure"] == 0.0 and row["net_exposure"] == 0.0
    assert row["gross_limit"] == 0.10 and row["drawdown_limit"] == 0.10
    assert row["gross_utilisation"] == 0.0 and row["drawdown_utilisation"] == 0.0
    assert row["policy_ref"] == {
        "risk_policy_id": "rp-paper-low-v2",
        "risk_policy_version": "2.0",
        "risk_policy_digest": "e" * 64,
        "basis": "runtime_state_snapshot",
    }

    spec = importlib.util.spec_from_file_location(
        "pool_risk_snapshot_day",
        Path(__file__).resolve().parents[2] / "acceptance" / "pool_risk_snapshot_day.py",
    )
    daily_check = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(daily_check)

    def fetch(path):
        if path.startswith("/bff/personas?"):
            return {"data": [{"id": "persona-0", "owner_lifecycle_state": "paper_running", "status": "active", "tenant_id": "t"}]}
        if path == "/api/v1/runtime-bindings":
            return {"data": [{"persona_id": "persona-0", "runtime_id": "rt-3252fa75", "deployment_stage": "paper", "status": "active"}]}
        if path.startswith("/api/v1/telemetry/"):
            return {"data": served}
        if path.startswith("/bff/management/trade-journeys?"):
            return {"data": {"items": [{"stages": {"trade_decision": {"status": "succeeded", "updated_at": "2026-11-25T06:00:00Z"}}}]}}
        return {"data": {"strategyPool": {"health": {m: {"status": "unknown", "value": None, "reason": "under_20"} for m in daily_check.MEASURES}}}}

    report = daily_check.run(fetch)
    assert report["verdict"] in ("passed", "pending")
    assert report["pools"][0]["passed"] is True
    assert report["pools"][0]["failures"] == []


def test_never_filled_backfill_from_binding_start_and_retention_bound(tmp_path):
    store = make(tmp_path)
    days = _weekdays(5)
    start_at = f"{days[0].isoformat()}T00:00:00Z"
    hb = _event("heartbeat", created_at=f"{days[-1].isoformat()}T06:00:00Z")
    hb.update(runtime_id="rt-3252fa75", event_id="hb-day5")
    snap = _idle_state_snapshot(
        days[-1],
        created=f"{days[-1].isoformat()}T06:00:01Z",
        effective_at=start_at,
    )
    store.project_event(hb)
    store.project_event(snap)

    rows = rows_of(store, "rt-3252fa75")
    assert [r["as_of"] for r in rows] == [d.isoformat() for d in days]
    for r in rows[:-1]:
        assert r["equity"] == 100000.0
        assert r["equity_basis"] == "flat_never_filled_initial_cash"
        assert r["gross_exposure"] == 0.0
        assert r["gross_limit"] is None
        assert r["drawdown_limit"] is None
        assert r["policy_ref"] == {"unavailable_reason": "risk_policy_facts_missing"}
    assert rows[-1]["equity"] == 100000.0
    assert rows[-1]["equity_basis"] == "flat_never_filled_initial_cash"
    assert rows[-1]["gross_exposure"] == 0.0
    assert rows[-1]["gross_limit"] == 0.10
    assert rows[-1]["drawdown_limit"] == 0.10
    assert rows[-1]["policy_ref"]["basis"] == "runtime_state_snapshot"

    # When day 0 has a proven snapshot, gap days 1..3 carry forward day 0's policy.
    fwd_store = RuntimeSummaryProjectionStore(path=str(tmp_path / "fwd-gap.json"))
    fwd_store.project_event(
        _idle_state_snapshot(days[0], runtime="rt-gap", created=f"{days[0].isoformat()}T06:00:00Z", effective_at=start_at)
    )
    fwd_store.project_event(
        {**_event("heartbeat", created_at=f"{days[-1].isoformat()}T06:00:00Z"), "runtime_id": "rt-gap", "event_id": "hb-gap-end"}
    )
    fwd_rows = rows_of(fwd_store, "rt-gap")
    assert [r["as_of"] for r in fwd_rows] == [d.isoformat() for d in days]
    assert all(r["gross_limit"] == 0.10 and r["drawdown_limit"] == 0.10 for r in fwd_rows)

    # Backfill from >400 trading days ago is bounded by RETENTION_TRADING_DAYS (400).
    capped_store = RuntimeSummaryProjectionStore(path=str(tmp_path / "capped.json"))
    capped_snap = _idle_state_snapshot(
        days[-1],
        runtime="rt-capped",
        created=f"{days[-1].isoformat()}T06:00:00Z",
        effective_at="2023-01-02T00:00:00Z",
    )
    summary = capped_store.project_event(capped_snap)
    assert len(summary[prs.ROWS_KEY]) == prs.RETENTION_TRADING_DAYS
    assert capped_store.get("rt-capped")["pool_risk_snapshot_retained_days"] == prs.RETENTION_TRADING_DAYS


def test_idle_facts_replay_idempotence_and_bounded_replacement(tmp_path):
    store = make(tmp_path)
    days = _weekdays(3)
    events = [
        _idle_state_snapshot(days[0], created=f"{days[0].isoformat()}T01:00:00Z", effective_at=f"{days[0].isoformat()}T00:00:00Z"),
        {**_event("heartbeat", created_at=f"{days[0].isoformat()}T06:00:00Z"), "runtime_id": "rt-3252fa75", "event_id": "hb-0"},
        {**_event("heartbeat", created_at=f"{days[1].isoformat()}T06:00:00Z"), "runtime_id": "rt-3252fa75", "event_id": "hb-1"},
        {**_event("heartbeat", created_at=f"{days[2].isoformat()}T06:00:00Z"), "runtime_id": "rt-3252fa75", "event_id": "hb-2"},
    ]
    for ev in events:
        raw_before = store.project_event(ev)
    served_before = store.get("rt-3252fa75")

    # Replay the exact same events (and with a duplicate event_id): summary and rows stay unchanged.
    for ev in events + [{**events[0], "event_id": "rss-replay"}]:
        raw_after = store.project_event(ev)
    served_after = store.get("rt-3252fa75")

    assert raw_before[prs.ACCOUNT_KEY] == raw_after[prs.ACCOUNT_KEY]
    assert raw_before[prs.POLICY_KEY] == raw_after[prs.POLICY_KEY]
    assert raw_before[prs.ROWS_KEY] == raw_after[prs.ROWS_KEY]
    assert served_before["pool_risk_snapshots"] == served_after["pool_risk_snapshots"]
    assert served_before["pool_observations"] == served_after["pool_observations"]

    # A new snapshot replaces account facts and policy facts in place (never appended).
    updated = _idle_state_snapshot(
        days[2],
        created=f"{days[2].isoformat()}T07:00:00Z",
        initial_cash=100000.0,
        cash=99500.0,
        fill_count=2,
        limit=0.20,
        digest="f" * 64,
    )
    raw_updated = store.project_event(updated)
    assert set(raw_updated[prs.ACCOUNT_KEY].keys()) <= {"initial_cash", "cash", "fill_count", "as_of"}
    assert raw_updated[prs.ACCOUNT_KEY]["cash"] == 99500.0
    assert raw_updated[prs.ACCOUNT_KEY]["fill_count"] == 2
    assert set(raw_updated[prs.POLICY_KEY].keys()) <= set(prs._POLICY_FACT_KEYS) | {"_basis"}
    assert raw_updated[prs.POLICY_KEY]["gross_limit"] == 0.20


def test_owner_valuation_wins_over_idle_row_and_filled_pool_writes_no_row_before_account_facts(tmp_path):
    store = make(tmp_path)
    days = _weekdays(3)
    # Day 2: idle row built from runtime_state_snapshot + heartbeat.
    store.project_event(_idle_state_snapshot(days[2], runtime="rt-paper-001", created=f"{days[2].isoformat()}T06:00:00Z"))
    idle_row = rows_of(store, "rt-paper-001")[-1]
    assert idle_row["equity"] == 100000.0 and idle_row["equity_basis"] == "flat_never_filled_initial_cash"

    # Later on Day 2, a known owner valuation arrives and wins over the idle row.
    val = valuation(days[2], 101250.0, runtime="rt-paper-001", created=f"{days[2].isoformat()}T07:00:00Z")
    store.project_event(val)
    valued_row = rows_of(store, "rt-paper-001")[-1]
    assert valued_row["as_of"] == days[2].isoformat()
    assert valued_row["equity"] == 101250.0
    assert valued_row["equity_basis"] == "owner_valuation"
    assert valued_row["previous_digest"] == idle_row["digest"]
    assert valued_row["revision"] == 2

    # Flat pool WITH fills: keeps flat_cash_ledger and writes no row for a day before the account facts existed.
    filled_store = RuntimeSummaryProjectionStore(path=str(tmp_path / "filled.json"))
    # Heartbeat on days[0] before account facts existed.
    hb_early = _event("heartbeat", created_at=f"{days[0].isoformat()}T06:00:00Z")
    hb_early.update(runtime_id="rt-3b65a843", event_id="hb-early")
    filled_store.project_event(hb_early)
    # Two fills on days[1] that open and close a position (flat after 2 fills).
    for idx, (qty, action, cash_after) in enumerate([(10, "buy", 99000.0), (-10, "sell", 99990.01)], start=1):
        fill = _event("paper_fill_simulated", created_at=f"{days[1].isoformat()}T02:0{idx}:00Z")
        fill.update(runtime_id="rt-3b65a843", event_id=f"fill-{idx}")
        fill["metrics"] = {"fill_quantity": qty, "fill_price": 100.0, "action": action, "submitted_to_broker": True}
        fill["metadata"].update({"symbol": "2330.TW", "ledger_fill_count": idx, "ledger_cash": cash_after})
        filled_store.project_event(fill)
    # Account facts arrive on days[2] after close.
    filled_snap = _idle_state_snapshot(
        days[2],
        runtime="rt-3b65a843",
        created=f"{days[2].isoformat()}T06:00:00Z",
        initial_cash=100000.0,
        cash=99990.01,
        fill_count=2,
        limit=0.20,
    )
    raw_filled = filled_store.project_event(filled_snap)
    # Replaying an earlier heartbeat from days[1] (before account facts existed on days[2]) writes no row for days[1].
    hb_before_acc = _event("heartbeat", created_at=f"{days[1].isoformat()}T06:00:00Z")
    hb_before_acc.update(runtime_id="rt-3b65a843", event_id="hb-before-acc")
    raw_filled = filled_store.project_event(hb_before_acc)

    filled_rows = filled_store.get("rt-3b65a843")["pool_risk_snapshots"]
    assert [r["as_of"] for r in filled_rows] == [days[2].isoformat()]
    assert [r["as_of"] for r in raw_filled[prs.ROWS_KEY]] == [days[2].isoformat()]
    assert filled_rows[0]["equity"] == 99990.01
    assert filled_rows[0]["cash"] == 99990.01
    assert filled_rows[0]["equity_basis"] == "flat_cash_ledger"
    assert filled_rows[0]["gross_exposure"] == 0.0
    assert filled_rows[0]["gross_limit"] == 0.20
    assert filled_rows[0]["policy_ref"]["basis"] == "runtime_state_snapshot"

    # A pool with an open position that has no mark stays null with its existing reason even when account_facts exist.
    open_store = RuntimeSummaryProjectionStore(path=str(tmp_path / "open.json"))
    open_fill = _event("paper_fill_simulated", created_at=f"{days[2].isoformat()}T02:00:00Z")
    open_fill.update(runtime_id="rt-open", event_id="fill-open")
    open_fill["metrics"] = {"fill_quantity": 10, "fill_price": 100.0, "action": "buy", "submitted_to_broker": True}
    open_fill["metadata"].update({"symbol": "2330.TW", "ledger_fill_count": 1, "ledger_cash": 99000.0})
    open_store.project_event(open_fill)
    open_snap = _idle_state_snapshot(
        days[2],
        runtime="rt-open",
        created=f"{days[2].isoformat()}T06:00:00Z",
        initial_cash=100000.0,
        cash=99000.0,
        fill_count=1,
        limit=0.20,
        positions=(OPEN_ROW,),
    )
    open_store.project_event(open_snap)
    open_row = open_store.get("rt-open")["pool_risk_snapshots"][0]
    assert open_row["equity"] is None and open_row["gross_exposure"] is None
    assert open_row["nulls"]["equity"] == "no_known_owner_valuation"


def _ladder_series(store, equities, *, warn=0.05, risk_off=0.10, versions=None):
    days = _weekdays(len(equities))
    for i, (day, equity) in enumerate(zip(days, equities)):
        store.project_event(valuation(day, equity, warn=warn, risk_off=risk_off,
                                      version=(versions or {}).get(i, "3")))
    return days


def test_ladder_state_drawdown_limit_and_utilisation_are_recorded_for_a_policy_with_a_ladder(tmp_path):
    store = make(tmp_path)
    _ladder_series(store, [100000.0, 96000.0, 94000.0, 97000.0, 98000.0, 89000.0, 101000.0])
    rows = rows_of(store)
    assert [r["ladder_state"] for r in rows] == [
        "normal", "normal", "halved", "halved", "normal", "reduce_only", "reduce_only"]
    for row in rows:
        assert row["drawdown_limit"] == 0.10 and row["drawdown_warn_limit"] == 0.05
        assert row["drawdown_utilisation"] == pytest.approx(row["drawdown_pct"] / 0.10)
        assert "ladder_state" not in row["nulls"] and "drawdown_utilisation" not in row["nulls"]
    assert rows[2]["drawdown_pct"] == pytest.approx(0.06)
    # the observation rows pool health reads carry the limit
    observed = store.get("rt-paper-001")["pool_observations"]
    assert all(o["drawdown_limit"] == 0.10 for o in observed)


def test_ladder_reduce_only_clears_and_the_peak_resets_only_when_a_new_policy_version_is_bound(tmp_path):
    store = make(tmp_path)
    _ladder_series(store, [100000.0, 89000.0, 95000.0, 99000.0, 99000.0],
                   versions={3: "4", 4: "4"})
    rows = rows_of(store)
    assert [r["ladder_state"] for r in rows] == ["normal", "reduce_only", "reduce_only", "normal", "normal"]
    assert rows[3]["peak_equity"] == 99000.0 and rows[3]["drawdown_pct"] == 0.0  # peak reset at the new version


def test_ladder_replay_and_out_of_order_converge_and_one_event_per_state_change(tmp_path, caplog):
    import logging
    caplog.set_level(logging.INFO, logger=prs.__name__)
    store = make(tmp_path)
    equities = [100000.0, 94000.0, 98000.0, 89000.0]
    days = _weekdays(len(equities))
    events = [valuation(d, e, warn=0.05) for d, e in zip(days, equities)]
    for event in (events[0], events[1], events[2], events[3], events[3], events[1], events[2]):
        store.project_event(event)
    restarted = RuntimeSummaryProjectionStore(path=str(tmp_path / "s.json"))
    restarted.project_event(events[3])
    assert [r["ladder_state"] for r in rows_of(restarted)] == ["normal", "halved", "normal", "reduce_only"]
    emitted = [json.loads(r.getMessage().split(" ", 1)[1]) for r in caplog.records
               if r.getMessage().startswith(prs.LADDER_EVENT_NAME)]
    assert [(e["from"], e["to"]) for e in emitted] == [("normal", "halved"), ("halved", "normal"),
                                                       ("normal", "reduce_only")]
    last = emitted[-1]
    assert last["pool_id"] == POOL and last["as_of"] == days[3].isoformat()
    assert last["drawdown_pct"] == pytest.approx(0.11) and last["peak_equity"] == 100000.0
    assert last["thresholds"] == {"warn": 0.05, "risk_off": 0.10}


def test_pool_health_drawdown_utilisation_is_known_once_twenty_rows_exist(tmp_path):
    pool_policy = _pool_health_module()
    store = make(tmp_path)
    _ladder_series(store, [100000.0 - i * 100 for i in range(20)])
    health = pool_policy.pool_health([], {}, store.get("rt-paper-001")["pool_observations"], pool_policy.load_policy())
    assert health["drawdown_utilisation"]["status"] == "known"


def test_policy_without_a_ladder_keeps_ladder_state_null_with_a_reason(tmp_path):
    store = make(tmp_path)
    for i, d in enumerate(_weekdays(3)):
        store.project_event(valuation(d, 100000.0 - i * 100))
    row = rows_of(store)[-1]
    assert row["ladder_state"] is None and row["nulls"]["ladder_state"] == "policy_drawdown_ladder_missing"


# --- keep the day's resolved policy when a later event could not read it -------------------------

def _unavail(event, reason="CapitalPoolReadError", *, created=None, event_id=None):
    event = copy.deepcopy(event)
    event["metadata"]["risk_policy_facts"] = {"unavailable_reason": reason}
    if created:
        event["created_at"] = created
    event["event_id"] = event_id or event["event_id"] + "-unavail"
    return event


def test_resolved_then_unavailable_same_day_keeps_policy_and_records_reason(tmp_path):
    store = make(tmp_path)
    day = _weekdays(1)[0]
    first = valuation(day, 100000.0, warn=0.05, risk_off=0.10)
    store.project_event(first)
    store.project_event(_unavail(first, created=f"{day.isoformat()}T07:00:00Z"))
    store.project_event(_unavail(first, created=f"{day.isoformat()}T07:00:00Z", event_id="replay"))
    (row,) = rows_of(store)
    assert row["drawdown_limit"] == 0.10 and row["gross_limit"] == 2.0 and row["ladder_state"] == "normal"
    assert row["policy_ref"]["risk_policy_id"] == "pol-1"
    assert row["policy_unavailable"]["reason"] == "CapitalPoolReadError"
    assert row["policy_unavailable"]["observed_at"] == f"{day.isoformat()}T07:00:00Z"


def test_resolved_then_unavailable_for_an_idle_pool_keeps_policy(tmp_path):
    store = make(tmp_path)
    day = date(2026, 11, 25)
    store.project_event(_idle_state_snapshot(day, created=f"{day.isoformat()}T01:00:00Z"))
    bad = _idle_state_snapshot(day, created=f"{day.isoformat()}T06:30:00Z")
    bad["event_id"] = "rss-bad"
    bad["metadata"]["risk_policy_facts"] = {"unavailable_reason": "RiskPolicyError"}
    store.project_event(bad)
    hb = _event("heartbeat", created_at=f"{day.isoformat()}T07:00:00Z")
    hb.update(runtime_id="rt-3252fa75", event_id="hb-after")
    store.project_event(hb)
    served = store.get("rt-3252fa75")
    (row,) = served["pool_risk_snapshots"]
    assert row["drawdown_limit"] == 0.10 and row["ladder_state"] == "normal"
    assert row["policy_ref"]["risk_policy_id"] == "rp-paper-low-v2"
    assert row["policy_unavailable"]["reason"] == "RiskPolicyError"


@pytest.mark.parametrize("failing", ["runtime_state_snapshot", "heartbeat"])
def test_idle_row_written_before_a_failed_policy_read_records_the_failure(tmp_path, failing):
    store = make(tmp_path)
    day = date(2026, 11, 25)
    store.project_event(_idle_state_snapshot(day, created=f"{day.isoformat()}T01:00:00Z"))
    hb0 = _event("heartbeat", created_at=f"{day.isoformat()}T06:00:00Z")
    hb0.update(runtime_id="rt-3252fa75", event_id="hb-before")
    store.project_event(hb0)
    (row,) = store.get("rt-3252fa75")["pool_risk_snapshots"]
    assert row["drawdown_limit"] == 0.10 and row["ladder_state"] == "normal"
    assert row.get("policy_unavailable") is None

    if failing == "runtime_state_snapshot":
        bad = _idle_state_snapshot(day, created=f"{day.isoformat()}T06:30:00Z")
        bad["event_id"] = "rss-bad"
    else:
        bad = _event("heartbeat", created_at=f"{day.isoformat()}T06:30:00Z")
        bad.update(runtime_id="rt-3252fa75", event_id="hb-bad")
    bad["metadata"] = {**(bad.get("metadata") or {}), "risk_policy_facts": {"unavailable_reason": "RiskPolicyError"}}
    store.project_event(bad)

    hb = _event("heartbeat", created_at=f"{day.isoformat()}T07:00:00Z")
    hb.update(runtime_id="rt-3252fa75", event_id="hb-after")
    raw_after = store.project_event(hb)
    (row,) = store.get("rt-3252fa75")["pool_risk_snapshots"]
    assert row["drawdown_limit"] == 0.10 and row["ladder_state"] == "normal"
    assert row["policy_ref"]["risk_policy_id"] == "rp-paper-low-v2"
    assert row["policy_unavailable"] == {
        "reason": "RiskPolicyError",
        "observed_at": f"{day.isoformat()}T06:30:00Z",
    }

    # Replay of the heartbeat stays unchanged (idempotent).
    raw_replay = store.project_event({**hb, "event_id": "hb-replay"})
    assert raw_replay[prs.ROWS_KEY] == raw_after[prs.ROWS_KEY]
    assert raw_replay[prs.LAST_WRITE_KEY] == raw_after[prs.LAST_WRITE_KEY]
    _, outcome = prs.upsert([dict(r) for r in raw_after[prs.ROWS_KEY]], dict(raw_after[prs.ROWS_KEY][0]), rank=1)
    assert outcome == "unchanged"


def test_idle_backfill_does_not_stamp_todays_policy_unavailable_on_past_days(tmp_path):
    days = _weekdays(3)
    start_at = f"{days[0].isoformat()}T00:00:00Z"

    # Case 1: past days newly inserted by backfill on a day whose policy read failed.
    store_new = RuntimeSummaryProjectionStore(path=str(tmp_path / "new.json"))
    store_new.project_event(
        _idle_state_snapshot(days[2], created=f"{days[2].isoformat()}T01:00:00Z", effective_at=start_at)
    )
    bad = _idle_state_snapshot(days[2], created=f"{days[2].isoformat()}T06:30:00Z", effective_at=start_at)
    bad["event_id"] = "rss-bad-new"
    bad["metadata"]["risk_policy_facts"] = {"unavailable_reason": "RiskPolicyError"}
    store_new.project_event(bad)
    rows_new = store_new.get("rt-3252fa75")["pool_risk_snapshots"]
    assert [r["as_of"] for r in rows_new] == [d.isoformat() for d in days]
    assert rows_new[0].get("policy_unavailable") is None
    assert rows_new[1].get("policy_unavailable") is None
    assert rows_new[2]["policy_unavailable"] == {
        "reason": "RiskPolicyError",
        "observed_at": f"{days[2].isoformat()}T06:30:00Z",
    }

    # Case 2: past days already existed before today's resolved read and later failed read.
    store_existing = RuntimeSummaryProjectionStore(path=str(tmp_path / "existing.json"))
    store_existing.project_event(
        _idle_state_snapshot(days[1], created=f"{days[1].isoformat()}T06:00:00Z", effective_at=start_at)
    )
    store_existing.project_event(
        _idle_state_snapshot(days[2], created=f"{days[2].isoformat()}T01:00:00Z", effective_at=start_at)
    )
    hb2 = _event("heartbeat", created_at=f"{days[2].isoformat()}T06:00:00Z")
    hb2.update(runtime_id="rt-3252fa75", event_id="hb-day2-ok")
    store_existing.project_event(hb2)
    bad2 = _idle_state_snapshot(days[2], created=f"{days[2].isoformat()}T06:30:00Z", effective_at=start_at)
    bad2["event_id"] = "rss-bad-existing"
    bad2["metadata"]["risk_policy_facts"] = {"unavailable_reason": "CapitalPoolReadError"}
    store_existing.project_event(bad2)
    rows_existing = store_existing.get("rt-3252fa75")["pool_risk_snapshots"]
    assert [r["as_of"] for r in rows_existing] == [d.isoformat() for d in days]
    assert rows_existing[0].get("policy_unavailable") is None
    assert rows_existing[1].get("policy_unavailable") is None
    assert rows_existing[2]["drawdown_limit"] == 0.10
    assert rows_existing[2]["policy_unavailable"] == {
        "reason": "CapitalPoolReadError",
        "observed_at": f"{days[2].isoformat()}T06:30:00Z",
    }

    # Companion: when days[2] had only a carry-forward heartbeat (no same-day resolved read),
    # a failed policy read on days[2] must fail closed instead of keeping days[1]'s carried policy.
    store_carry = RuntimeSummaryProjectionStore(path=str(tmp_path / "carry.json"))
    store_carry.project_event(
        _idle_state_snapshot(days[1], created=f"{days[1].isoformat()}T06:00:00Z", effective_at=start_at)
    )
    hb2_carry = _event("heartbeat", created_at=f"{days[2].isoformat()}T06:00:00Z")
    hb2_carry.update(runtime_id="rt-3252fa75", event_id="hb-day2-carry")
    store_carry.project_event(hb2_carry)
    bad2_carry = _idle_state_snapshot(days[2], created=f"{days[2].isoformat()}T06:30:00Z", effective_at=start_at)
    bad2_carry["event_id"] = "rss-bad-carry"
    bad2_carry["metadata"]["risk_policy_facts"] = {"unavailable_reason": "CapitalPoolReadError"}
    store_carry.project_event(bad2_carry)
    rows_carry = store_carry.get("rt-3252fa75")["pool_risk_snapshots"]
    assert [r["as_of"] for r in rows_carry] == [d.isoformat() for d in days]
    assert rows_carry[0].get("policy_unavailable") is None
    assert rows_carry[1].get("policy_unavailable") is None
    assert rows_carry[2]["drawdown_limit"] is None
    assert rows_carry[2]["policy_ref"] == {"unavailable_reason": "CapitalPoolReadError"}
    assert "policy_unavailable" not in rows_carry[2]


def test_policy_key_keeps_last_resolved_facts_and_records_unavailability_separately():
    current = {}
    prs._store_policy(current, {"risk_policy_id": "p", "risk_policy_version": "1", "risk_policy_digest": "x",
                                "drawdown_risk_off": 0.1}, "runtime_state_snapshot", "t1")
    prs._store_policy(current, {"unavailable_reason": "RiskPolicyError"}, "runtime_state_snapshot", "t2")
    kept = current[prs.POLICY_KEY]
    assert kept["risk_policy_digest"] == "x" and kept["drawdown_risk_off"] == 0.1
    assert kept["_unavailable"] == {"reason": "RiskPolicyError", "observed_at": "t2"}
    prs._store_policy(current, {"risk_policy_id": "p", "risk_policy_version": "2", "risk_policy_digest": "y"},
                      "runtime_state_snapshot", "t3")
    assert "_unavailable" not in current[prs.POLICY_KEY] and current[prs.POLICY_KEY]["risk_policy_digest"] == "y"
    fresh = {}
    prs._store_policy(fresh, {"unavailable_reason": "E"}, "runtime_state_snapshot", "t")
    assert fresh[prs.POLICY_KEY].get("risk_policy_digest") is None


def test_unavailable_then_resolved_gives_the_resolved_row(tmp_path):
    store = make(tmp_path)
    day = _weekdays(1)[0]
    first = valuation(day, 100000.0, warn=0.05, risk_off=0.10)
    store.project_event(_unavail(first))
    (row,) = rows_of(store)
    assert row["drawdown_limit"] is None
    store.project_event(first)
    (row,) = rows_of(store)
    assert row["drawdown_limit"] == 0.10 and row["ladder_state"] == "normal"
    assert row["policy_ref"].get("unavailable_reason") is None


def test_unavailable_only_stays_null_fail_closed(tmp_path):
    store = make(tmp_path)
    day = _weekdays(1)[0]
    store.project_event(_unavail(valuation(day, 100000.0, warn=0.05, risk_off=0.10)))
    (row,) = rows_of(store)
    assert row["drawdown_limit"] is None and row["gross_limit"] is None and row["ladder_state"] is None
    assert row["policy_ref"]["unavailable_reason"] == "CapitalPoolReadError"
    assert "policy_unavailable" not in row


def test_out_of_order_older_resolved_and_newer_unavailable_converge_in_both_orders(tmp_path):
    day = _weekdays(1)[0]
    older_resolved = valuation(day, 100000.0, warn=0.05, risk_off=0.10, created=f"{day.isoformat()}T06:00:00Z")
    newer_unavail = _unavail(
        valuation(day, 90000.0, warn=0.05, risk_off=0.10, created=f"{day.isoformat()}T07:00:00Z"),
        reason="CapitalPoolReadError",
        created=f"{day.isoformat()}T07:00:00Z",
        event_id="v-newer-unavail",
    )
    newer_unavail["pnl_as_of"] = f"{day.isoformat()}T01:00:00Z"
    newer_unavail["metadata"]["valuation_as_of"] = f"{day.isoformat()}T01:00:00Z"

    store_in_order = RuntimeSummaryProjectionStore(path=str(tmp_path / "in_order.json"))
    store_in_order.project_event(copy.deepcopy(older_resolved))
    store_in_order.project_event(copy.deepcopy(newer_unavail))
    (row_in_order,) = rows_of(store_in_order)

    store_reversed = RuntimeSummaryProjectionStore(path=str(tmp_path / "reversed.json"))
    store_reversed.project_event(copy.deepcopy(newer_unavail))
    store_reversed.project_event(copy.deepcopy(older_resolved))
    (row_reversed,) = rows_of(store_reversed)

    for row in (row_in_order, row_reversed):
        assert row["equity"] == 90000.0
        assert row["valuation_as_of"] == f"{day.isoformat()}T01:00:00Z"
        assert row["drawdown_limit"] == 0.10
        assert row["drawdown_warn_limit"] == 0.05
        assert row["gross_limit"] == 2.0
        assert row["policy_ref"]["risk_policy_id"] == "pol-1"
        assert row["ladder_state"] == "reduce_only"
        assert row["policy_unavailable"] == {
            "reason": "CapitalPoolReadError",
            "observed_at": f"{day.isoformat()}T07:00:00Z",
        }

    # Both arrival orders converge on identical row content (previous_digest depends on revision-1 order).
    comparable = lambda r: {k: v for k, v in r.items() if k != "previous_digest"}
    assert comparable(row_in_order) == comparable(row_reversed)

    # Replaying either event after convergence is idempotent.
    raw_before = store_reversed.project_event({**copy.deepcopy(older_resolved), "event_id": "replay-older"})
    raw_after = store_reversed.project_event({**copy.deepcopy(newer_unavail), "event_id": "replay-newer"})
    assert raw_before[prs.ROWS_KEY] == raw_after[prs.ROWS_KEY]


@pytest.mark.parametrize("failure_time", ["06:30:00Z", "01:00:00Z"])
def test_idle_day_with_only_failed_policy_read_stays_fail_closed_while_heartbeat_only_day_carries(tmp_path, failure_time):
    store = make(tmp_path)
    day1, day2, day3 = date(2026, 11, 25), date(2026, 11, 26), date(2026, 11, 27)
    store.project_event(_idle_state_snapshot(day1, created=f"{day1.isoformat()}T06:00:00Z"))

    # Day 2: only a failed policy read (no resolved policy seen on day2).
    bad_day2 = _idle_state_snapshot(day2, created=f"{day2.isoformat()}T{failure_time}")
    bad_day2["event_id"] = "rss-day2-bad"
    bad_day2["metadata"]["risk_policy_facts"] = {"unavailable_reason": "RiskPolicyError"}
    raw_bad = store.project_event(bad_day2)
    assert raw_bad[prs.POLICY_KEY]["risk_policy_id"] == "rp-paper-low-v2"
    assert raw_bad[prs.POLICY_KEY]["_unavailable"] == {
        "reason": "RiskPolicyError",
        "observed_at": f"{day2.isoformat()}T{failure_time}",
    }

    hb_day2 = _event("heartbeat", created_at=f"{day2.isoformat()}T07:00:00Z")
    hb_day2.update(runtime_id="rt-3252fa75", event_id="hb-day2")
    store.project_event(hb_day2)

    # Day 3: heartbeat-only day with no failed read keeps carrying the last resolved policy cleanly.
    hb_day3 = _event("heartbeat", created_at=f"{day3.isoformat()}T06:00:00Z")
    hb_day3.update(runtime_id="rt-3252fa75", event_id="hb-day3")
    store.project_event(hb_day3)

    rows = store.get("rt-3252fa75")["pool_risk_snapshots"]
    assert [r["as_of"] for r in rows] == [day1.isoformat(), day2.isoformat(), day3.isoformat()]
    r1, r2, r3 = rows
    assert r1["drawdown_limit"] == 0.10 and r1["ladder_state"] == "normal" and r1.get("policy_unavailable") is None
    assert r2["drawdown_limit"] is None and r2["gross_limit"] is None and r2["ladder_state"] is None
    assert r2["policy_ref"] == {"unavailable_reason": "RiskPolicyError"}
    assert "policy_unavailable" not in r2
    assert r3["drawdown_limit"] == 0.10 and r3["ladder_state"] == "normal"
    assert r3["policy_ref"]["risk_policy_id"] == "rp-paper-low-v2"
    assert "policy_unavailable" not in r3


# -- include=pool_equity_history (TELEMETRY-POOL-EQUITY-HISTORY-READ-20261215) -------------------

def _history_store(tmp_path, count, start=date(2026, 12, 3)):
    """Valuation events day by day until the owner retains ``count`` trading days (governed
    calendar holidays write no row, so weekdays alone are not trading days)."""
    store = make(tmp_path)
    for i, d in enumerate(_weekdays(count + 10, start=start)):
        store.project_event(valuation(d, 100000.0 + i * 10))
        if store.get("rt-paper-001")["pool_risk_snapshot_retained_days"] == count:
            break
    assert store.get("rt-paper-001")["pool_risk_snapshot_retained_days"] == count
    return store


def test_sixty_retained_days_from_2026_12_03_are_all_in_the_history_and_the_served_20_cut_it(tmp_path):
    store = _history_store(tmp_path, 60)
    served = store.get("rt-paper-001")
    assert len(served["pool_risk_snapshots"]) == prs.OBSERVATION_ROWS == 20
    assert served["pool_risk_snapshots"][0]["as_of"] != "2026-12-03"  # the old read: start has moved
    assert served["pool_risk_snapshot_retained_days"] == 60
    full = store.get("rt-paper-001", include_pool_equity_history=True)
    history = full["pool_equity_history"]
    assert len(history) == 60 and history[0]["as_of"] == "2026-12-03"
    assert [r["as_of"] for r in history] == sorted(r["as_of"] for r in history)
    assert all(set(r) == {"as_of", "equity", "initial_cash"} for r in history)
    assert history[0]["equity"] == 100000.0 and history[0]["initial_cash"] == 100000.0


def test_default_response_is_identical_with_and_without_the_option_support(tmp_path):
    store = _history_store(tmp_path, 30)
    default = store.get("rt-paper-001")
    assert "pool_equity_history" not in default
    full = store.get("rt-paper-001", include_pool_equity_history=True)
    assert {k: v for k, v in full.items() if k != "pool_equity_history"} == default
    assert [s for s in store.list() if s["runtime_id"] == "rt-paper-001"] == [default]
    assert all("pool_equity_history" not in s for s in store.list())


def test_history_is_bounded_by_the_400_day_retention(tmp_path):
    capped = RuntimeSummaryProjectionStore(path=str(tmp_path / "capped.json"))
    day = _weekdays(1)[0]
    capped.project_event(_idle_state_snapshot(
        day, runtime="rt-capped", created=f"{day.isoformat()}T06:00:00Z",
        effective_at="2023-01-02T00:00:00Z"))
    full = capped.get("rt-capped", include_pool_equity_history=True)
    assert len(full["pool_equity_history"]) == prs.RETENTION_TRADING_DAYS == 400
    assert len(full["pool_risk_snapshots"]) == 20


def test_history_excludes_other_pools_and_drops_superseded_placeholders():
    def row(day, equity, pool="pool-a", cash=100000.0):
        return {"as_of": day, "pool_id": pool, "equity": equity, "initial_cash": cash, "nulls": {}}
    summary = {"capital_pool_id": "pool-a", prs.ROWS_KEY: [
        row("2026-12-03", None),          # placeholder before a valued close: superseded
        row("2026-12-04", 100100.0),
        row("2026-12-04", 5.0, pool="pool-b"),   # another pool never appears
        row("2026-12-07", 100200.0),
        row("2026-12-08", None),          # placeholder after the last valued close: kept
    ]}
    history = prs.equity_history(summary)
    assert [r["as_of"] for r in history] == ["2026-12-04", "2026-12-07", "2026-12-08"]
    assert history[-1]["equity"] is None
    assert history == [{"as_of": r["as_of"], "equity": r["equity"], "initial_cash": r["initial_cash"]}
                       for r in prs.served_rows(summary)]
    assert prs.equity_history({"capital_pool_id": "pool-a"}) is None


def test_history_is_the_same_after_a_cold_restart_and_after_heartbeat_placeholders(tmp_path):
    store = _history_store(tmp_path, 25)
    before = store.get("rt-paper-001", include_pool_equity_history=True)["pool_equity_history"]
    restarted = RuntimeSummaryProjectionStore(path=str(tmp_path / "s.json"))
    assert restarted.get("rt-paper-001", include_pool_equity_history=True)["pool_equity_history"] == before
    # a heartbeat on a day that already holds an owner-valued row adds no row and changes none
    last = date.fromisoformat(before[-1]["as_of"])
    beat = _event("heartbeat", created_at=f"{last.isoformat()}T07:00:00Z")
    beat.update(runtime_id="rt-paper-001", event_id="hb-after-close")
    restarted.project_event(beat)
    assert restarted.get("rt-paper-001", include_pool_equity_history=True)["pool_equity_history"] == before


def _replay_events(days):
    """The event stream of a paper account: a heartbeat each morning, the valuation, a heartbeat after it."""
    events = []
    for i, d in enumerate(days):
        for tag, hour in (("am", "01"), ("pm", "07")):
            beat = _event("heartbeat", created_at=f"{d.isoformat()}T{hour}:00:00Z")
            beat.update(runtime_id="rt-paper-001", binding_id="rtb-paper-001", event_id=f"hb-{tag}-{d}")
            events.append(beat)
        events.insert(len(events) - 1, valuation(d, 100000.0 + i * 10))
    return events


def _all_rows(store):
    return copy.deepcopy(prs.served_rows(next(iter(store._summaries.values()))))


def test_history_rows_are_identical_after_a_cold_rebuild_from_the_original_events(tmp_path):
    days = _weekdays(40)
    events = _replay_events(days)
    live = RuntimeSummaryProjectionStore(path=str(tmp_path / "live.json"))
    for event in events:
        live.project_event(event)
    cold = RuntimeSummaryProjectionStore(path=str(tmp_path / "cold.json"))  # empty store
    for event in events:
        cold.project_event(event)
    live_rows = _all_rows(live)
    assert len(live_rows) == 40 and _all_rows(cold) == live_rows
    assert (cold.get("rt-paper-001", include_pool_equity_history=True)["pool_equity_history"]
            == live.get("rt-paper-001", include_pool_equity_history=True)["pool_equity_history"])
    assert len(cold.get("rt-paper-001", include_pool_equity_history=True)["pool_equity_history"]) == 40


def test_history_rows_are_identical_when_the_old_heartbeats_were_cleaned_before_the_replay(tmp_path):
    days = _weekdays(40)
    events = _replay_events(days)
    live = RuntimeSummaryProjectionStore(path=str(tmp_path / "live.json"))
    for event in events:
        live.project_event(event)
    cutoff = f"{days[-5].isoformat()}T00:00:00Z"  # heartbeat retention removed everything older
    kept = [e for e in events if e["event_type"] != "heartbeat" or e["created_at"] >= cutoff]
    assert len(kept) < len(events)
    cleaned = RuntimeSummaryProjectionStore(path=str(tmp_path / "cleaned.json"))
    for event in kept:
        cleaned.project_event(event)
    assert _all_rows(cleaned) == _all_rows(live)
    assert (cleaned.get("rt-paper-001", include_pool_equity_history=True)["pool_equity_history"]
            == live.get("rt-paper-001", include_pool_equity_history=True)["pool_equity_history"])


def test_history_read_is_taken_from_the_unclipped_rows_not_the_served_view(tmp_path):
    store = _history_store(tmp_path, 40)
    summary = next(iter(store._summaries.values()))
    assert len(prs.served_view(summary)["pool_risk_snapshots"]) == 20
    assert len(prs.equity_history(summary)) == 40


def test_account_with_a_published_book_keeps_its_pool_risk_rows_unchanged(tmp_path):
    """Acceptance 10: an account whose book lists no positions is flat; its row is the same one as before."""
    store = make(tmp_path)
    day = date(2026, 11, 25)
    # never filled: published book with positions [] and fill_count 0
    store.project_event(_idle_state_snapshot(day, runtime="rt-never", created=f"{day}T06:00:00Z"))
    never = rows_of(store, "rt-never")
    assert len(never) == 1
    assert never[0]["equity"] == 100000.0 and never[0]["equity_basis"] == "flat_never_filled_initial_cash"
    assert never[0]["gross_notional"] == 0.0 and never[0]["gross_exposure"] == 0.0
    # filled and closed: book lists no positions with fill_count 2 -> flat from the book cash
    store.project_event(_idle_state_snapshot(day, runtime="rt-closed", created=f"{day}T06:00:00Z",
                                             cash=99990.01, fill_count=2))
    closed = rows_of(store, "rt-closed")
    assert closed[0]["equity"] == 99990.01 and closed[0]["equity_basis"] == "flat_cash_ledger"
    assert closed[0]["gross_exposure"] == 0.0


def test_account_with_an_unavailable_book_writes_no_flat_row(tmp_path):
    store = make(tmp_path)
    day = date(2026, 11, 25)
    refused = {"initial_cash": None, "cash": None, "fill_count": None, "ledger_revision": None, "realized_pnl": None,
               "total_costs": None, "positions": None, "binding_lineage": None, "turnover_by_session": None,
               "unavailable_reason": "paper_ledger_persist_error"}
    store.project_event(_idle_state_snapshot(day, runtime="rt-refused", created=f"{day}T06:00:00Z",
                                             account_facts=refused))
    hb = _event("heartbeat", created_at=f"{day}T06:30:00Z")
    hb.update(runtime_id="rt-refused", event_id="hb-refused")
    store.project_event(hb)
    summary = store.get("rt-refused")
    assert summary["positions_status"] == "unavailable"
    assert summary["positions"] == [] and summary["position_count"] is None
    for row in summary["pool_risk_snapshots"]:  # at most the null row; never a flat valuation
        assert row["equity"] is None and row["gross_notional"] is None
        assert row["equity_basis"] == "owner_valuation_missing"
    # a runtime that published no book at all is not flat either
    bare = _event("heartbeat", created_at=f"{day}T06:00:00Z")
    bare.update(runtime_id="rt-nobook", event_id="hb-nobook")
    store.project_event(bare)
    for row in store.get("rt-nobook").get("pool_risk_snapshots") or []:
        assert row["equity"] is None and row["equity_basis"] == "owner_valuation_missing"


# -- Ladder evidence, upgrade preservation & cross-binding parity (DEV-2) ------------------------

@functools.lru_cache(maxsize=None)  # reloading per case re-parses acceptance/persona_day.py
def _load_daily_check():
    path = Path(__file__).resolve().parents[2] / "acceptance" / "pool_risk_snapshot_day.py"
    spec = importlib.util.spec_from_file_location("pool_risk_snapshot_day_for_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _trading_days_from(start: date, count: int) -> list[date]:
    days: list[date] = []
    cursor = start
    while len(days) < count:
        if cursor.weekday() < 5 and prs.is_trading_day(cursor, set()):
            days.append(cursor)
        cursor += timedelta(days=1)
    return days


def _ladder_event(
    mode: str,
    runtime: str,
    idx: int,
    day: date,
    *,
    binding: str = "rtb-paper-001",
    pool: str = POOL,
    tenant: str = "default",
    created: str | None = None,
    event_id: str | None = None,
    effective_at: str | None = None,
    risk_policy_id: str = "rp-paper-low-v2",
    version: str = "3.0",
    digest: str = "3" * 64,
    limit: float = 0.10,
    risk_off: float | None = 0.05,
    warn: float | None = 0.025,
    fill_count: int = 1,
) -> dict:
    created = created or f"{day.isoformat()}T06:00:00Z"
    if mode == "idle":
        ev = _idle_state_snapshot(
            day,
            runtime=runtime,
            binding=binding,
            created=created,
            fill_count=fill_count,
            limit=limit,
            risk_off=risk_off,
            digest=digest,
            effective_at=effective_at,
        )
        ev["metadata"]["risk_policy_facts"].update(
            risk_policy_id=risk_policy_id,
            risk_policy_version=version,
            risk_policy_digest=digest,
            drawdown_risk_off=risk_off,
            drawdown_warn=warn,
        )
    else:
        ev = valuation(
            day,
            100000.0 + idx * 100.0,
            runtime=runtime,
            binding=binding,
            created=created,
            fills=fill_count,
            limit=limit,
            risk_off=risk_off,
            digest=digest,
            warn=warn,
            version=version,
        )
        ev["metadata"]["risk_policy_facts"].update(
            risk_policy_id=risk_policy_id,
            risk_policy_version=version,
            risk_policy_digest=digest,
            drawdown_risk_off=risk_off,
            drawdown_warn=warn,
        )
        if effective_at:
            ev["metadata"]["runtime_binding_effective_at"] = effective_at
    ev["tenant_id"] = tenant
    ev["capital_pool_id"] = pool
    ev["metadata"]["runtime_binding_id"] = binding
    if event_id:
        ev["event_id"] = event_id
    else:
        ev["event_id"] = f"ld-{mode}-{runtime}-{binding}-{day}-{idx}"
    return ev


_FROZEN_BASE_SHA = "b9495a9d79554e32246543f343f666227137d889"
_PARENT_CANDIDATE_SHA = "1c7e59c1879eb6f78a734748439aa5f5ef8b44af"
_FROZEN_B9495A9D_CACHE: dict[str, Any] = {}


def _git_commit_present(sha: str) -> bool:
    import subprocess

    repo_root = Path(__file__).resolve().parents[2]
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "cat-file", "-e", sha],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return proc.returncode == 0


def _load_frozen_b9495a9d():
    """Load the real frozen b9495a9d RuntimeSummaryProjectionStore and pool_risk_snapshot."""
    import subprocess
    import types

    if "pair" in _FROZEN_B9495A9D_CACHE:
        return _FROZEN_B9495A9D_CACHE["pair"]
    if not _git_commit_present(_FROZEN_BASE_SHA):
        pytest.skip(f"frozen commit {_FROZEN_BASE_SHA[:8]} not available in shallow checkout")
    repo_root = Path(__file__).resolve().parents[2]
    prs_src = subprocess.check_output(
        ["git", "-C", str(repo_root), "show", f"{_FROZEN_BASE_SHA}:services/telemetry/pool_risk_snapshot.py"],
        text=True,
    )
    rs_src = subprocess.check_output(
        ["git", "-C", str(repo_root), "show", f"{_FROZEN_BASE_SHA}:services/telemetry/runtime_summary.py"],
        text=True,
    )
    prs_mod = types.ModuleType("_frozen_b9495a9d_pool_risk_snapshot")
    prs_mod.__package__ = "services.telemetry"
    prs_mod.__file__ = str(repo_root / "services" / "telemetry" / "pool_risk_snapshot.py")
    exec(compile(prs_src, prs_mod.__file__, "exec"), prs_mod.__dict__)

    rs_mod = types.ModuleType("_frozen_b9495a9d_runtime_summary")
    rs_mod.__package__ = "services.telemetry"
    rs_mod.__file__ = str(repo_root / "services" / "telemetry" / "runtime_summary.py")
    patched = rs_src.replace(
        "from services.telemetry import pool_risk_snapshot as _pool_risk_snapshot",
        "_pool_risk_snapshot = __frozen_prs__",
        1,
    )
    assert "_pool_risk_snapshot = __frozen_prs__" in patched
    rs_mod.__dict__["__frozen_prs__"] = prs_mod
    exec(compile(patched, rs_mod.__file__, "exec"), rs_mod.__dict__)
    # Same calendar answer, cached: the frozen copy re-parses the constant catalog per call.
    prs_mod.is_trading_day = prs.is_trading_day
    pair = (rs_mod.RuntimeSummaryProjectionStore, prs_mod)
    _FROZEN_B9495A9D_CACHE["pair"] = pair
    return pair


@functools.lru_cache(maxsize=None)  # reloading per case re-parses acceptance/persona_day.py
def _load_parent_acceptance_check():
    import subprocess
    import types

    if not _git_commit_present(_PARENT_CANDIDATE_SHA):
        return None
    repo_root = Path(__file__).resolve().parents[2]
    src = subprocess.check_output(
        ["git", "-C", str(repo_root), "show", f"{_PARENT_CANDIDATE_SHA}:acceptance/pool_risk_snapshot_day.py"],
        text=True,
    )
    mod = types.ModuleType("_parent_1c7e59c1_pool_risk_snapshot_day")
    mod.__file__ = str(repo_root / "acceptance" / "pool_risk_snapshot_day.py")
    exec(compile(src, mod.__file__, "exec"), mod.__dict__)
    return mod


def _write_real_b9495a9d_summary(store_path: Path, events: list[dict]) -> Any:
    frozen_store_cls, frozen_prs = _load_frozen_b9495a9d()
    store = frozen_store_cls(path=str(store_path))
    for ev in events:
        store.project_event(copy.deepcopy(ev))
    store.close()
    return frozen_prs


def _hosted_shaped_history(index: int, idle: bool, *, fill_count: int = 1) -> list[dict]:
    from services.telemetry import test_runtime_summary_facts_without_recompute as replay

    runtime = replay.HOSTED_ACCOUNTS[index][0]
    bindings = replay.RecordedBookReplay.cases[index][2][-3:]
    switches = [date(2026, 12, 2), date(2026, 12, 9 if index == 1 else 14)]
    days = [date(2026, 12, 24) - timedelta(days=n) for n in range(40)]
    days = sorted(d for d in days if d.weekday() < 5)[-(23, 23, 27)[index]:]
    events = []
    for idx, day in enumerate(days):
        bid = bindings[sum(day >= switch for switch in switches)]
        kwargs = dict(runtime=runtime, binding=bid, created=f"{day}T06:00:00Z")
        if idle:
            kwargs["fill_count"] = fill_count
        ev = _idle_state_snapshot(day, **kwargs) if idle else valuation(day, 100000.0 + idx * 50, **kwargs)
        ev.update(tenant_id="tenant-dev", capital_pool_id=f"pool-{index}")
        meta = ev["metadata"]
        meta["runtime_binding_id"] = bid
        if day in switches:
            meta["runtime_binding_effective_at"] = f"{day}T01:00:00Z"
        if day < date(2026, 11, 27):
            meta.pop("risk_policy_facts", None)
        else:
            ladder = day >= date(2026, 12, 7)
            ver = "3.0" if ladder else "2.0"
            meta["risk_policy_facts"].update(
                risk_policy_id="rp-paper-low-v2",
                risk_policy_version=ver,
                risk_policy_digest=("3" if ladder else "2") * 64,
                drawdown_risk_off=0.05 if ladder else None,
                drawdown_warn=0.025 if ladder else None,
            )
        events.append(ev)
    return events


def _run_daily_main(monkeypatch, daily_check, served, health, session_day):
    def fetch(path):
        if path.startswith("/bff/personas?"):
            return {"data": [{"id": "p-1", "persona_id": "p-1", "tenant_id": served["tenant_id"],
                              "owner_lifecycle_state": "paper_running", "status": "active"}]}
        if path == "/api/v1/runtime-bindings":
            return {"data": [{"persona_id": "p-1", "runtime_id": served["runtime_id"],
                              "deployment_stage": "paper", "status": "active"}]}
        if path == f"/api/v1/telemetry/{served['runtime_id']}/summary":
            return {"data": served}
        if path.startswith("/bff/management/trade-journeys?"):
            return {"data": {"items": [{"stages": {"trade_decision": {
                "status": "succeeded", "updated_at": f"{session_day.isoformat()}T06:00:00Z",
            }}}]}}
        if path == "/bff/personas/p-1":
            return {"data": {"strategyPool": {"health": health}}}
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setenv("ACCEPTANCE_BFF_URL", "http://offline.test")
    monkeypatch.setenv("ACCEPTANCE_VIEWER_CLIENT_ID", "viewer")
    monkeypatch.setenv("ACCEPTANCE_VIEWER_CLIENT_SECRET", "secret")
    monkeypatch.setattr(daily_check.persona_day, "_login", lambda *a: "tok")
    monkeypatch.setattr(daily_check, "_get_capped", lambda _base, path, _tok: fetch(path))
    report = daily_check.run(fetch)
    assert len(report["pools"]) == 1, report
    exit_code = daily_check.main()
    return report, exit_code


def _strip_frozen_upgrade_keys(store_path: Path) -> None:
    """Simulate a store written by the frozen base (no LADDER_EVIDENCE_KEY)."""
    data = json.loads(store_path.read_text(encoding="utf-8"))
    for item in data.values():
        item.pop(prs.LADDER_EVIDENCE_KEY, None)
    store_path.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")


@pytest.mark.parametrize("mode", ["idle", "valuation"])
@pytest.mark.parametrize("order", ["04z_then_06z", "06z_then_04z"])
def test_same_day_pre_close_ladder_read_survives_overwrite_and_upgrade_and_fails_closed(
    tmp_path, monkeypatch, mode, order
):
    """12/08 04Z v3 (0.05/0.025) preserved against 06Z missing thresholds in both orders & across upgrade."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    daily_check = _load_daily_check()

    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = "rt-3252fa75" if mode == "idle" else "rt-paper-001"
    store_path = tmp_path / f"sameday-{mode}-{order}.json"
    store = RuntimeSummaryProjectionStore(path=str(store_path))

    ev_04z = _ladder_event(
        mode, rt, 0, days[0], created="2026-12-08T04:00:00Z", event_id="ev-04z-ladder",
        version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025,
    )
    ev_06z = _ladder_event(
        mode, rt, 0, days[0], created="2026-12-08T06:00:00Z", event_id="ev-06z-missing",
        version="3.0", digest="3" * 64, risk_off=None, warn=None,
    )
    # Persist the frozen-base first event, strip new key to simulate pre-upgrade disk state, close & reopen.
    first_ev, second_ev = (ev_04z, ev_06z) if order == "04z_then_06z" else (ev_06z, ev_04z)
    store.project_event(copy.deepcopy(first_ev))
    store.close()
    _strip_frozen_upgrade_keys(store_path)

    upgraded = RuntimeSummaryProjectionStore(path=str(store_path))
    upgraded.project_event(copy.deepcopy(second_ev))
    for i, d in enumerate(days[1:6], start=1):
        upgraded.project_event(
            _ladder_event(mode, rt, i, d, version="3.0", digest="3" * 64, risk_off=None, warn=None)
        )
    for i, d in enumerate(days[6:], start=6):
        upgraded.project_event(
            _ladder_event(mode, rt, i, d, version="4.0", digest="4" * 64, risk_off=0.05, warn=0.025)
        )
    upgraded.close()
    reopened = RuntimeSummaryProjectionStore(path=str(store_path))

    served = reopened.get(rt)
    assert prs.LADDER_EVIDENCE_KEY not in served
    assert prs.POLICY_RESOLVED_DAY_KEY not in served
    hist = served["pool_drawdown_ladder_history"]
    assert hist["first_ladder_day"] == "2026-12-08"
    assert hist["history_complete"] is False  # unverified upgrade until backfill runs

    # Even if verified backfill replays the full events, first_ladder_day stays 2026-12-08.
    skey = next(iter(reopened._summaries))
    raw = copy.deepcopy(reopened._summaries[skey])
    prs.record_replayed_ladder_events(
        raw, [ev_04z, ev_06z], verified_complete=True, verified_binding_ids=["rtb-paper-001"]
    )
    served_after = prs.served_view(raw)
    assert served_after["pool_drawdown_ladder_history"]["first_ladder_day"] == "2026-12-08"

    health = pool_policy.pool_health([], {}, served["pool_observations"], policy)
    assert health["drawdown_utilisation"]["status"] == "unknown"
    assert health["drawdown_utilisation"]["reason"] == "drawdown_or_drawdown_limit_missing"
    report, exit_code = _run_daily_main(monkeypatch, daily_check, served, health, days[-1])
    assert report["verdict"] == "failed"
    assert exit_code == 1


@pytest.mark.parametrize("mode", ["idle", "valuation"])
def test_cross_binding_rollover_preserves_retired_ladder_evidence_and_no_carryover(
    tmp_path, monkeypatch, mode
):
    """12/07 04Z read on rtb-paper-001 survives 12/16 rollover to rtb-paper-002 across all 3 upgrade cases."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    daily_check = _load_daily_check()

    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = "rt-3252fa75" if mode == "idle" else "rt-paper-001"
    eff_at = "2026-12-16T01:00:00Z"

    def _roll_hb():
        ev = _event("heartbeat", created_at=eff_at)
        ev.update(
            tenant_id="default", runtime_id=rt, binding_id="rtb-paper-002",
            capital_pool_id=POOL, event_id="roll-1216-01z",
            metadata={"runtime_binding_effective_at": eff_at, "runtime_binding_id": "rtb-paper-002"},
        )
        return ev

    def _post_hb():
        ev = _event("heartbeat", created_at="2026-12-16T06:00:00Z")
        ev.update(
            tenant_id="default", runtime_id=rt, binding_id="rtb-paper-002",
            capital_pool_id=POOL, event_id="roll-1216-06z",
            metadata={"runtime_binding_effective_at": eff_at, "runtime_binding_id": "rtb-paper-002"},
        )
        return ev

    pre_read = _ladder_event(
        mode, rt, 0, date(2026, 12, 7), binding="rtb-paper-001", created="2026-12-07T04:00:00Z",
        event_id="ev-1207-04z", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025,
    )
    pre_days = [
        _ladder_event(mode, rt, i, d, binding="rtb-paper-001", version="3.0", digest="3" * 64,
                      risk_off=None, warn=None)
        for i, d in enumerate(days[:6])
    ]
    after_days = [
        _ladder_event(mode, rt, i, d, binding="rtb-paper-002", effective_at=eff_at,
                      version="4.0", digest="4" * 64, risk_off=0.05, warn=0.025)
        for i, d in enumerate(days[6:], start=6)
    ]

    # (a) All-HEAD rollover preserves first_ladder_day=2026-12-07 and does not carry limits over.
    store_a_path = tmp_path / f"rollover-a-{mode}.json"
    store_a = RuntimeSummaryProjectionStore(path=str(store_a_path))
    store_a.project_event(copy.deepcopy(pre_read))
    for ev in pre_days:
        store_a.project_event(copy.deepcopy(ev))
    raw_a_roll = store_a.project_event(_roll_hb())
    assert prs.POLICY_KEY not in raw_a_roll
    assert prs.POLICY_RESOLVED_DAY_KEY not in raw_a_roll
    assert raw_a_roll[prs.LADDER_EVIDENCE_KEY][POOL]["first_ladder_day"] == "2026-12-07"
    store_a.project_event(_post_hb())
    mid_a = {r["as_of"]: r for r in store_a.get(rt)["pool_risk_snapshots"]}[days[6].isoformat()]
    assert mid_a["gross_limit"] is None and mid_a["drawdown_limit"] is None
    for ev in after_days:
        store_a.project_event(copy.deepcopy(ev))
    store_a.close()
    served_a = RuntimeSummaryProjectionStore(path=str(store_a_path)).get(rt)
    assert prs.LADDER_EVIDENCE_KEY not in served_a
    assert served_a["pool_drawdown_ladder_history"]["first_ladder_day"] == "2026-12-07"
    health_a = pool_policy.pool_health([], {}, served_a["pool_observations"], policy)
    rep_a, code_a = _run_daily_main(monkeypatch, daily_check, served_a, health_a, days[-1])
    assert rep_a["verdict"] == "failed" and code_a == 1

    # (b) Frozen-base upgrade right after 12/07 04Z read, then 12/08..12/15 missing + 12/16 rollover.
    store_b_path = tmp_path / f"rollover-b-{mode}.json"
    store_b = RuntimeSummaryProjectionStore(path=str(store_b_path))
    store_b.project_event(copy.deepcopy(pre_read))
    store_b.close()
    _strip_frozen_upgrade_keys(store_b_path)
    up_b = RuntimeSummaryProjectionStore(path=str(store_b_path))
    for ev in pre_days:
        up_b.project_event(copy.deepcopy(ev))
    raw_b_roll = up_b.project_event(_roll_hb())
    assert prs.POLICY_KEY not in raw_b_roll
    assert prs.POLICY_RESOLVED_DAY_KEY not in raw_b_roll
    assert raw_b_roll[prs.LADDER_EVIDENCE_KEY][POOL]["first_ladder_day"] == "2026-12-07"
    assert raw_b_roll[prs.LADDER_EVIDENCE_KEY][POOL]["pre_upgrade_unverified"] is True
    up_b.project_event(_post_hb())
    mid_b = {r["as_of"]: r for r in up_b.get(rt)["pool_risk_snapshots"]}[days[6].isoformat()]
    assert mid_b["gross_limit"] is None and mid_b["drawdown_limit"] is None
    for ev in after_days:
        up_b.project_event(copy.deepcopy(ev))
    up_b.close()
    served_b = RuntimeSummaryProjectionStore(path=str(store_b_path)).get(rt)
    assert served_b["pool_drawdown_ladder_history"]["first_ladder_day"] == "2026-12-07"
    assert served_b["pool_drawdown_ladder_history"]["history_complete"] is False
    health_b = pool_policy.pool_health([], {}, served_b["pool_observations"], policy)
    rep_b, code_b = _run_daily_main(monkeypatch, daily_check, served_b, health_b, days[-1])
    assert rep_b["verdict"] == "failed" and code_b == 1

    # (c) Frozen-base upgrade after 12/08..12/15 overwrote POLICY_KEY, then 12/16 rollover.
    store_c_path = tmp_path / f"rollover-c-{mode}.json"
    store_c = RuntimeSummaryProjectionStore(path=str(store_c_path))
    store_c.project_event(copy.deepcopy(pre_read))
    for ev in pre_days:
        store_c.project_event(copy.deepcopy(ev))
    store_c.close()
    _strip_frozen_upgrade_keys(store_c_path)
    up_c = RuntimeSummaryProjectionStore(path=str(store_c_path))
    up_c.project_event(_roll_hb())
    up_c.project_event(_post_hb())
    for ev in after_days:
        up_c.project_event(copy.deepcopy(ev))
    up_c.close()
    reopened_c = RuntimeSummaryProjectionStore(path=str(store_c_path))
    assert reopened_c.get(rt)["pool_drawdown_ladder_history"]["history_complete"] is False
    # Retained-only replay restores first_ladder_day=2026-12-07 while remaining incomplete.
    raw_c = copy.deepcopy(reopened_c._summaries[next(iter(reopened_c._summaries))])
    prs.record_replayed_ladder_events(raw_c, [pre_read, *pre_days, *after_days], verified_complete=False)
    served_c = prs.served_view(raw_c)
    assert served_c["pool_drawdown_ladder_history"]["first_ladder_day"] == "2026-12-07"
    assert served_c["pool_drawdown_ladder_history"]["history_complete"] is False
    health_c = pool_policy.pool_health([], {}, served_c["pool_observations"], policy)
    rep_c, code_c = _run_daily_main(monkeypatch, daily_check, served_c, health_c, days[-1])
    assert rep_c["verdict"] == "failed" and code_c == 1


@pytest.mark.parametrize("mode", ["idle", "valuation"])
def test_genuine_v2_to_v3_rollover_has_complete_history_and_no_carryover(tmp_path, mode):
    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = "rt-3252fa75" if mode == "idle" else "rt-paper-001"
    store_path = tmp_path / f"genuine-{mode}.json"
    store = RuntimeSummaryProjectionStore(path=str(store_path))
    for i, d in enumerate(days[:6]):
        store.project_event(
            _ladder_event(mode, rt, i, d, binding="rtb-paper-001", version="2.0", digest="2" * 64,
                          risk_off=None, warn=None)
        )
    eff_at = "2026-12-16T01:00:00Z"
    roll_hb = _event("heartbeat", created_at=eff_at)
    roll_hb.update(
        tenant_id="default", runtime_id=rt, binding_id="rtb-paper-002", capital_pool_id=POOL, event_id="gen-roll-01z",
        metadata={"runtime_binding_effective_at": eff_at, "runtime_binding_id": "rtb-paper-002"},
    )
    raw_roll = store.project_event(roll_hb)
    assert prs.POLICY_KEY not in raw_roll
    assert prs.POLICY_RESOLVED_DAY_KEY not in raw_roll

    post_hb = _event("heartbeat", created_at="2026-12-16T06:00:00Z")
    post_hb.update(
        tenant_id="default", runtime_id=rt, binding_id="rtb-paper-002", capital_pool_id=POOL, event_id="gen-roll-06z",
        metadata={"runtime_binding_effective_at": eff_at, "runtime_binding_id": "rtb-paper-002"},
    )
    store.project_event(post_hb)
    mid_dec16 = {r["as_of"]: r for r in store.get(rt)["pool_risk_snapshots"]}[days[6].isoformat()]
    assert mid_dec16["gross_limit"] is None and mid_dec16["drawdown_limit"] is None

    for i, d in enumerate(days[6:], start=6):
        store.project_event(
            _ladder_event(mode, rt, i, d, binding="rtb-paper-002", effective_at=eff_at,
                          version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025)
        )
    store.close()
    reopened = RuntimeSummaryProjectionStore(path=str(store_path))
    served = reopened.get(rt)
    assert prs.LADDER_EVIDENCE_KEY not in served
    hist = served["pool_drawdown_ladder_history"]
    assert hist["history_complete"] is True
    assert hist["first_ladder_day"] == "2026-12-16"
    assert hist["pre_ladder_policy_errors"] is False
    assert hist["pre_ladder_policy_refs"] == [
        {"risk_policy_id": "rp-paper-low-v2", "risk_policy_version": "2.0", "risk_policy_digest": "2" * 64}
    ]


@pytest.mark.parametrize("index", range(3))
@pytest.mark.parametrize("idle", [True, False])
def test_hosted_shaped_upgrade_matches_fresh_replay_item_by_item(tmp_path, index, idle):
    events = _hosted_shaped_history(index, idle)
    rt = events[0]["runtime_id"]
    all_bindings = list(dict.fromkeys(e["binding_id"] for e in events))

    fresh_path = tmp_path / f"fresh-{index}-{idle}.json"
    fresh = RuntimeSummaryProjectionStore(path=str(fresh_path))
    for ev in events:
        fresh.project_event(copy.deepcopy(ev))
    fresh.close()
    fresh = RuntimeSummaryProjectionStore(path=str(fresh_path))

    # Simulate frozen-base store (no LADDER_EVIDENCE_KEY).
    up_path = tmp_path / f"upgrade-{index}-{idle}.json"
    up_path.write_text(fresh_path.read_text(encoding="utf-8"), encoding="utf-8")
    _strip_frozen_upgrade_keys(up_path)
    upgraded = RuntimeSummaryProjectionStore(path=str(up_path))

    # Without backfill, upgraded summary fails closed (history_complete=False).
    assert upgraded.get(rt)["pool_drawdown_ladder_history"]["history_complete"] is False

    # Retained-only replay records positive facts but stays incomplete.
    skey = next(iter(upgraded._summaries))
    retained_raw = copy.deepcopy(upgraded._summaries[skey])
    prs.record_replayed_ladder_events(retained_raw, events, verified_complete=False)
    assert prs.served_view(retained_raw)["pool_drawdown_ladder_history"]["history_complete"] is False

    # Verified replay converges item-by-item with fresh-from-scratch replay.
    verified_raw = copy.deepcopy(upgraded._summaries[skey])
    prs.record_replayed_ladder_events(
        verified_raw, events, verified_complete=True, verified_binding_ids=all_bindings
    )
    fresh_raw = fresh._summaries[next(iter(fresh._summaries))]
    assert verified_raw[prs.LADDER_EVIDENCE_KEY] == fresh_raw[prs.LADDER_EVIDENCE_KEY]
    served_up = prs.served_view(verified_raw)
    served_fresh = fresh.get(rt)
    for field in (
        "pool_risk_snapshots",
        "pool_observations",
        "pool_risk_snapshot_retained_days",
        "pool_drawdown_ladder_history",
    ):
        assert served_up[field] == served_fresh[field]
    assert served_up["pool_drawdown_ladder_history"]["history_complete"] is True
    assert served_up["pool_drawdown_ladder_history"]["first_ladder_day"] == "2026-12-07"


def test_never_filled_policy_bump_does_not_overwrite_existing_past_rows(tmp_path):
    days = _weekdays(5)
    start_at = f"{days[0].isoformat()}T00:00:00Z"
    store = make(tmp_path)
    store.project_event(
        _ladder_event("idle", "rt-3252fa75", 0, days[0], effective_at=start_at,
                      version="2.0", digest="2" * 64, risk_off=None, warn=None, fill_count=0)
    )
    store.project_event(
        _ladder_event("idle", "rt-3252fa75", 1, days[1], effective_at=start_at,
                      version="2.0", digest="2" * 64, risk_off=None, warn=None, fill_count=0)
    )
    store.project_event(
        _ladder_event("idle", "rt-3252fa75", 4, days[4], effective_at=start_at,
                      version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=0)
    )
    rows = {r["as_of"]: r for r in store.get("rt-3252fa75")["pool_risk_snapshots"]}
    assert rows[days[0].isoformat()]["drawdown_limit"] is None
    assert rows[days[1].isoformat()]["drawdown_limit"] is None
    # Gap days days[2] and days[3] must carry earlier v2 (None), never future v3 (0.05).
    assert rows[days[2].isoformat()]["drawdown_limit"] is None
    assert rows[days[3].isoformat()]["drawdown_limit"] is None
    assert rows[days[4].isoformat()]["drawdown_limit"] == 0.05


def test_real_b9495a9d_never_filled_sameday_04z_06z_reconciled_on_replay(tmp_path, monkeypatch):
    """Finding 1A: real b9495a9d overwrote first 6 rows to .05; replay repairs them & fails closed."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    dev_check = _load_daily_check()
    parent_check = _load_parent_acceptance_check()

    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = "rt-3252fa75"
    ev_04z = _ladder_event(
        "idle", rt, 0, days[0], created="2026-12-08T04:00:00Z", event_id="ev-04z",
        version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=0,
    )
    ev_06z = _ladder_event(
        "idle", rt, 0, days[0], created="2026-12-08T06:00:00Z", event_id="ev-06z",
        version="3.0", digest="3" * 64, risk_off=None, warn=None, fill_count=0,
    )
    mid_days = [
        _ladder_event("idle", rt, i, d, version="3.0", digest="3" * 64, risk_off=None, warn=None, fill_count=0)
        for i, d in enumerate(days[1:6], start=1)
    ]
    post_days = [
        _ladder_event("idle", rt, i, d, version="4.0", digest="4" * 64, risk_off=0.05, warn=0.025, fill_count=0)
        for i, d in enumerate(days[6:], start=6)
    ]
    all_events = [ev_04z, ev_06z, *mid_days, *post_days]

    # Persist with real frozen b9495a9d and prove the legacy corruption occurred.
    legacy_path = tmp_path / "legacy-1a.json"
    _write_real_b9495a9d_summary(legacy_path, all_events)
    legacy_raw = json.loads(legacy_path.read_text(encoding="utf-8"))
    legacy_rows = {r["as_of"]: r for r in next(iter(legacy_raw.values()))[prs.ROWS_KEY]}
    assert legacy_rows[days[0].isoformat()]["drawdown_limit"] == 0.05

    # Fresh replay from scratch.
    fresh_path = tmp_path / "fresh-1a.json"
    fresh = RuntimeSummaryProjectionStore(path=str(fresh_path))
    for ev in all_events:
        fresh.project_event(copy.deepcopy(ev))
    fresh_served = fresh.get(rt)
    assert all(r["drawdown_limit"] is None for r in fresh_served["pool_risk_snapshots"][:6])

    # (1) Verified replay reconciles ROWS_KEY and matches fresh replay.
    up_verified = RuntimeSummaryProjectionStore(path=str(legacy_path))
    skey = next(iter(up_verified._summaries))
    raw_ver = copy.deepcopy(up_verified._summaries[skey])
    prs.record_replayed_ladder_events(
        raw_ver, all_events, verified_complete=True, verified_binding_ids=["rtb-paper-001"]
    )
    served_ver = prs.served_view(raw_ver)
    assert all(r["drawdown_limit"] is None for r in served_ver["pool_risk_snapshots"][:6])
    assert served_ver["pool_drawdown_ladder_history"]["first_ladder_day"] == "2026-12-08"
    assert served_ver["pool_observations"] == fresh_served["pool_observations"]
    health_ver = pool_policy.pool_health([], {}, served_ver["pool_observations"], policy)
    assert health_ver["drawdown_utilisation"]["status"] == "unknown"
    rep_dev, code_dev = _run_daily_main(monkeypatch, dev_check, served_ver, health_ver, days[-1])
    assert rep_dev["verdict"] == "failed" and code_dev == 1
    if parent_check is not None:
        rep_p, code_p = _run_daily_main(monkeypatch, parent_check, served_ver, health_ver, days[-1])
        assert rep_p["verdict"] == "failed" and code_p == 1

    # (2) Unverified retained-only replay with empty events fails closed on overwritten revision>=2 ladder rows.
    raw_empty = copy.deepcopy(up_verified._summaries[skey])
    prs.record_replayed_ladder_events(raw_empty, [], verified_complete=False)
    served_empty = prs.served_view(raw_empty)
    assert all(r["drawdown_limit"] is None for r in served_empty["pool_risk_snapshots"][:6])
    assert served_empty["pool_drawdown_ladder_history"]["history_complete"] is False
    health_empty = pool_policy.pool_health([], {}, served_empty["pool_observations"], policy)
    rep_e, code_e = _run_daily_main(monkeypatch, dev_check, served_empty, health_empty, days[-1])
    assert rep_e["verdict"] == "failed" and code_e == 1


@pytest.mark.parametrize("index", range(3))
def test_real_b9495a9d_hosted_shaped_idle_fill_count_zero_reconciled(monkeypatch, tmp_path, index):
    """Finding 1B: real b9495a9d fill_count=0 corrupted 12/02..12/04; verified replay restores 12/07."""
    _assume_account_coverage(monkeypatch)
    events = _hosted_shaped_history(index, True, fill_count=0)
    rt = events[0]["runtime_id"]
    all_bindings = list(dict.fromkeys(e["binding_id"] for e in events))

    legacy_path = tmp_path / f"legacy-1b-{index}.json"
    _write_real_b9495a9d_summary(legacy_path, events)
    legacy_raw = json.loads(legacy_path.read_text(encoding="utf-8"))
    legacy_rows = {r["as_of"]: r for r in next(iter(legacy_raw.values()))[prs.ROWS_KEY]}
    assert legacy_rows["2026-12-02"]["drawdown_limit"] == 0.05

    fresh_path = tmp_path / f"fresh-1b-{index}.json"
    fresh = RuntimeSummaryProjectionStore(path=str(fresh_path))
    for ev in events:
        fresh.project_event(copy.deepcopy(ev))
    fresh_served = fresh.get(rt)
    assert fresh_served["pool_drawdown_ladder_history"]["first_ladder_day"] == "2026-12-07"

    upgraded = RuntimeSummaryProjectionStore(path=str(legacy_path))
    skey = next(iter(upgraded._summaries))
    raw = copy.deepcopy(upgraded._summaries[skey])
    prs.record_replayed_ladder_events(
        raw, events, verified_complete=True, verified_binding_ids=all_bindings, binding_order=all_bindings
    )
    served_up = prs.served_view(raw)
    assert served_up["pool_drawdown_ladder_history"] == fresh_served["pool_drawdown_ladder_history"]
    assert served_up["pool_drawdown_ladder_history"]["first_ladder_day"] == "2026-12-07"
    assert served_up["pool_drawdown_ladder_history"]["history_complete"] is True
    for r_up, r_fr in zip(served_up["pool_risk_snapshots"], fresh_served["pool_risk_snapshots"]):
        cmp_keys = set(r_up) | set(r_fr)
        cmp_keys -= {"revision", "previous_digest"}
        assert {k: r_up.get(k) for k in cmp_keys} == {k: r_fr.get(k) for k in cmp_keys}


def test_ledger_book_and_paper_account_lineage_require_predecessor_proof(tmp_path, monkeypatch):
    """Finding 2: hidden predecessor in binding_lineage / paper_account_lineage_binding_ids fails closed."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    parent_check = _load_parent_acceptance_check()
    days = _trading_days_from(date(2026, 11, 27), 20)
    rt = "rt-3252fa75"
    events = []
    for i, d in enumerate(days):
        ladder = i >= 6
        ev = _ladder_event(
            "idle", rt, i, d, binding="rtb-current",
            version="3.0" if ladder else "2.0",
            digest=("3" if ladder else "2") * 64,
            risk_off=0.05 if ladder else None,
            warn=0.025 if ladder else None,
        )
        ev["metadata"]["account_facts"]["binding_lineage"] = ["rtb-retired", "rtb-current"]
        events.append(ev)

    # Fresh replay only saw rtb-current; retired predecessor must force incomplete & backfill.
    fresh = RuntimeSummaryProjectionStore(path=str(tmp_path / "fresh-lin.json"))
    for ev in events:
        fresh.project_event(copy.deepcopy(ev))
    raw_fresh = next(iter(fresh._summaries.values()))
    assert prs.needs_ladder_history_backfill(raw_fresh) is True
    served_fresh = fresh.get(rt)
    assert served_fresh["pool_drawdown_ladder_history"]["history_complete"] is False
    assert "rtb-retired" in prs.known_summary_bindings_ordered(raw_fresh, POOL)
    if parent_check is not None:
        health = pool_policy.pool_health([], {}, served_fresh["pool_observations"], policy)
        rep, code = _run_daily_main(monkeypatch, parent_check, served_fresh, health, days[-1])
        assert rep["verdict"] == "failed" and code == 1

    # Real b9495a9d upgrade given only current binding stays incomplete.
    legacy_path = tmp_path / "legacy-lin.json"
    _write_real_b9495a9d_summary(legacy_path, events)
    up = RuntimeSummaryProjectionStore(path=str(legacy_path))
    raw_up = copy.deepcopy(next(iter(up._summaries.values())))
    prs.record_replayed_ladder_events(
        raw_up, events, verified_complete=False
    )
    assert prs.served_view(raw_up)["pool_drawdown_ladder_history"]["history_complete"] is False

    # Malformed paper_account_lineage_binding_ids also fails closed.
    bad_lin = copy.deepcopy(raw_fresh)
    bad_lin["paper_account_lineage_binding_ids"] = "not-a-list"
    assert prs.drawdown_ladder_history(bad_lin)["history_complete"] is False
    assert prs.needs_ladder_history_backfill(bad_lin) is True


def test_out_of_order_policy_reads_do_not_regress_or_backflow(tmp_path):
    """Finding 3: reverse-order 06Z->04Z (incl. real b9495a9d) and 12/07->12/04 never leak policy."""
    # Case A: real b9495a9d saves 12/08 06Z (missing thresholds), then new code receives 12/08 04Z (.05/.025).
    ev_04z = _ladder_event(
        "idle", "rt-3252fa75", 0, date(2026, 12, 8), created="2026-12-08T04:00:00Z", event_id="ev-04z",
        version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025,
    )
    ev_06z = _ladder_event(
        "idle", "rt-3252fa75", 0, date(2026, 12, 8), created="2026-12-08T06:00:00Z", event_id="ev-06z",
        version="3.0", digest="3" * 64, risk_off=None, warn=None,
    )
    hb_1209 = {
        **_event("heartbeat", created_at="2026-12-09T06:00:00Z"),
        "tenant_id": "default", "runtime_id": "rt-3252fa75", "binding_id": "rtb-paper-001", "capital_pool_id": POOL, "event_id": "hb-1209",
    }

    legacy_path = tmp_path / "legacy-06z.json"
    _write_real_b9495a9d_summary(legacy_path, [ev_06z])
    up = RuntimeSummaryProjectionStore(path=str(legacy_path))
    up.project_event(copy.deepcopy(ev_04z))
    up.close()
    up_re = RuntimeSummaryProjectionStore(path=str(legacy_path))
    up_re.project_event(copy.deepcopy(hb_1209))
    up_rows = {r["as_of"]: r for r in up_re.get("rt-3252fa75")["pool_risk_snapshots"]}
    assert up_rows["2026-12-09"]["drawdown_limit"] is None
    assert up_re.get("rt-3252fa75")["pool_drawdown_ladder_history"]["first_ladder_day"] == "2026-12-08"

    # Forward order on new code agrees on 12/09.
    fwd = RuntimeSummaryProjectionStore(path=str(tmp_path / "fwd-04z06z.json"))
    fwd.project_event(copy.deepcopy(ev_04z))
    fwd.project_event(copy.deepcopy(ev_06z))
    fwd.close()
    fwd_re = RuntimeSummaryProjectionStore(path=str(tmp_path / "fwd-04z06z.json"))
    fwd_re.project_event(copy.deepcopy(hb_1209))
    fwd_rows = {r["as_of"]: r for r in fwd_re.get("rt-3252fa75")["pool_risk_snapshots"]}
    assert fwd_rows["2026-12-09"]["drawdown_limit"] is None

    # All-new code reverse order 06Z -> 04Z agrees on 12/09.
    rev = RuntimeSummaryProjectionStore(path=str(tmp_path / "rev-06z04z.json"))
    rev.project_event(copy.deepcopy(ev_06z))
    rev.project_event(copy.deepcopy(ev_04z))
    rev.close()
    rev_re = RuntimeSummaryProjectionStore(path=str(tmp_path / "rev-06z04z.json"))
    rev_re.project_event(copy.deepcopy(hb_1209))
    rev_rows = {r["as_of"]: r for r in rev_re.get("rt-3252fa75")["pool_risk_snapshots"]}
    assert rev_rows["2026-12-09"]["drawdown_limit"] is None

    # Case B: idle fill_count=1 receives 12/07 (Mon) v3 .05, then 12/03 (Thu) v2 (no ladder),
    # then 12/02 (Wed) snapshot without risk_policy_facts and 12/04 (Fri) plain heartbeat,
    # then close/reopen and 12/08 (Tue) plain heartbeat.
    s_back_path = tmp_path / "backflow.json"
    s_back = RuntimeSummaryProjectionStore(path=str(s_back_path))
    s_back.project_event(
        _ladder_event("idle", "rt-3252fa75", 2, date(2026, 12, 7),
                      version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1)
    )
    s_back.project_event(
        _ladder_event("idle", "rt-3252fa75", 1, date(2026, 12, 3),
                      version="2.0", digest="2" * 64, risk_off=None, warn=None, fill_count=1)
    )
    ev_1202_no_pol = _ladder_event(
        "idle", "rt-3252fa75", 0, date(2026, 12, 2),
        version="2.0", digest="2" * 64, risk_off=None, warn=None, fill_count=1,
    )
    ev_1202_no_pol["metadata"].pop("risk_policy_facts", None)
    s_back.project_event(ev_1202_no_pol)
    s_back.project_event({
        **_event("heartbeat", created_at="2026-12-04T06:00:00Z"),
        "tenant_id": "default", "runtime_id": "rt-3252fa75", "binding_id": "rtb-paper-001",
        "capital_pool_id": POOL, "event_id": "hb-2026-12-04",
    })
    s_back.close()
    s_back_re = RuntimeSummaryProjectionStore(path=str(s_back_path))
    s_back_re.project_event({
        **_event("heartbeat", created_at="2026-12-08T06:00:00Z"),
        "tenant_id": "default", "runtime_id": "rt-3252fa75", "binding_id": "rtb-paper-001",
        "capital_pool_id": POOL, "event_id": "hb-2026-12-08",
    })
    b_rows = {r["as_of"]: r for r in s_back_re.get("rt-3252fa75")["pool_risk_snapshots"]}
    assert b_rows["2026-12-02"]["drawdown_limit"] is None
    assert b_rows["2026-12-02"]["policy_ref"]["unavailable_reason"] == "risk_policy_facts_missing"
    assert b_rows["2026-12-03"]["drawdown_limit"] is None
    assert b_rows["2026-12-03"]["policy_ref"]["risk_policy_version"] == "2.0"
    assert b_rows["2026-12-04"]["drawdown_limit"] is None
    assert b_rows["2026-12-04"]["policy_ref"]["risk_policy_version"] == "2.0"
    assert b_rows["2026-12-07"]["drawdown_limit"] == 0.05
    assert b_rows["2026-12-08"]["drawdown_limit"] == 0.05


def test_ladder_evidence_caps_bound_growth_and_fail_closed():
    import uuid

    current = {"capital_pool_id": "pool-0", "runtime_binding_id": "rtb-cur"}
    for i in range(prs._MAX_PRE_LADDER_POLICY_REFS + 5):
        prs._record_ladder_evidence(
            current,
            "pool-0",
            {
                "risk_policy_id": "rp-1",
                "risk_policy_version": f"1.{i}",
                "risk_policy_digest": f"{i:064x}",
                "gross_limit": 0.15,
            },
            f"2026-12-01T0{i % 9}:00:00Z",
            binding_id=f"rtb-{i}",
        )
    for i in range(prs._MAX_TRACKED_BINDINGS + 5):
        prs._record_ladder_evidence(
            current,
            "pool-0",
            {"risk_policy_id": "rp-1", "risk_policy_version": "1.0", "risk_policy_digest": "0" * 64},
            "2026-12-01T01:00:00Z",
            binding_id=f"rtb-b-{i}",
        )
    entry = current[prs.LADDER_EVIDENCE_KEY]["pool-0"]
    assert len(entry["non_ladder_refs"]) == prs._MAX_PRE_LADDER_POLICY_REFS
    assert entry["non_ladder_refs_capped"] is True
    assert len(entry["tracked_bindings"]) == prs._MAX_TRACKED_BINDINGS
    assert entry["tracked_bindings_capped"] is True

    # String byte caps reject oversized pool_id / binding_id / policy fields and fail closed.
    over = {"capital_pool_id": "pool-x", "runtime_binding_id": "rtb-ok"}
    prs._record_ladder_evidence(
        over,
        "pool-x",
        {"risk_policy_id": "p" * 65, "risk_policy_version": "1.0", "risk_policy_digest": "0" * 64},
        "2026-12-01T01:00:00Z",
        binding_id="b" * 65,
    )
    over_entry = over[prs.LADDER_EVIDENCE_KEY]["pool-x"]
    assert over_entry["non_ladder_refs_capped"] is True
    assert over_entry["tracked_bindings_capped"] is True
    assert "non_ladder_refs" not in over_entry
    assert "tracked_bindings" not in over_entry

    prs._record_ladder_evidence(
        over,
        "z" * 65,
        {"risk_policy_id": "rp-1", "risk_policy_version": "1.0", "risk_policy_digest": "0" * 64},
        "2026-12-01T01:00:00Z",
        binding_id="rtb-ok",
    )
    assert "z" * 65 not in over[prs.LADDER_EVIDENCE_KEY]

    # True oldest-unreferenced eviction: touching pool-0 refreshes it so pool-1 is evicted instead.
    current_pools = {"capital_pool_id": "pool-0"}
    for p in range(prs._MAX_LADDER_EVIDENCE_POOLS):
        prs._record_ladder_evidence(
            current_pools,
            f"pool-{p}",
            {"risk_policy_id": "rp-1", "risk_policy_version": "2.0", "risk_policy_digest": "a" * 64},
            "2026-12-01T01:00:00Z",
            binding_id="rtb-0",
        )
    # Touch pool-0 to make it newest, then add pool-8.
    prs._record_ladder_evidence(
        current_pools,
        "pool-0",
        {"risk_policy_id": "rp-1", "risk_policy_version": "2.1", "risk_policy_digest": "b" * 64},
        "2026-12-02T01:00:00Z",
        binding_id="rtb-0",
    )
    prs._record_ladder_evidence(
        current_pools,
        f"pool-{prs._MAX_LADDER_EVIDENCE_POOLS}",
        {"risk_policy_id": "rp-1", "risk_policy_version": "2.0", "risk_policy_digest": "a" * 64},
        "2026-12-03T01:00:00Z",
        binding_id="rtb-0",
    )
    assert len(current_pools[prs.LADDER_EVIDENCE_KEY]) == prs._MAX_LADDER_EVIDENCE_POOLS
    assert "pool-0" in current_pools[prs.LADDER_EVIDENCE_KEY]
    assert "pool-1" not in current_pools[prs.LADDER_EVIDENCE_KEY]
    assert f"pool-{prs._MAX_LADDER_EVIDENCE_POOLS}" in current_pools[prs.LADDER_EVIDENCE_KEY]

    # Measure 64 standard UUIDs + 16 rp-paper-low-v2 refs compact JSON size (Codex finding 5).
    uuid_state = {"capital_pool_id": "pool-uuid"}
    for i in range(prs._MAX_TRACKED_BINDINGS):
        uid = str(uuid.uuid5(uuid.NAMESPACE_DNS, f"binding-{i}"))
        prs._record_ladder_evidence(
            uuid_state,
            "pool-uuid",
            {
                "risk_policy_id": "rp-paper-low-v2",
                "risk_policy_version": f"{i % 16}.0",
                "risk_policy_digest": f"{(i % 16):064x}",
            },
            "2026-12-01T01:00:00Z",
            binding_id=uid,
        )
    uuid_bytes = len(json.dumps(uuid_state[prs.LADDER_EVIDENCE_KEY], separators=(",", ":"), sort_keys=True).encode("utf-8"))
    assert uuid_bytes < 6000

    summary_capped = {
        "capital_pool_id": "pool-0",
        "runtime_binding_id": "rtb-cur",
        "_retired_binding_ids": ["rtb-old"],
        prs.ROWS_KEY: [
            {
                "as_of": "2026-12-16",
                "pool_id": "pool-0",
                "equity": 100000.0,
                "drawdown_limit": 0.05,
                "drawdown_warn_limit": 0.025,
                "ladder_state": "normal",
            }
        ],
        prs.LADDER_EVIDENCE_KEY: {"pool-0": entry},
    }
    hist_capped = prs.drawdown_ladder_history(summary_capped)
    assert hist_capped["history_complete"] is False
    assert hist_capped["pre_ladder_policy_refs"] is None
    assert prs.needs_ladder_history_backfill(summary_capped) is False

    # Retention truncation also fails closed and stops repeated startup scans.
    trunc = {"capital_pool_id": "pool-0", "runtime_binding_id": "rtb-cur", prs.ROWS_KEY: summary_capped[prs.ROWS_KEY]}
    prs._mark_ladder_history_truncated(trunc, "pool-0")
    assert prs.drawdown_ladder_history(trunc)["history_complete"] is False
    assert prs.needs_ladder_history_backfill(trunc) is False


@pytest.mark.parametrize(
    "case_name,mode,fill_count,first_created,drop_created,first_ver,drop_ver,rest_ver",
    [
        ("idle_fc0_04z_06z", "idle", 0, "2026-12-08T04:00:00Z", "2026-12-08T06:00:00Z", "3.0", "3.0", "4.0"),
        ("idle_fc1_06z_07z", "idle", 1, "2026-12-08T06:00:00Z", "2026-12-08T07:00:00Z", "3.0", "3.0", "3.0"),
        ("valuation_06z_07z", "valuation", 1, "2026-12-08T06:00:00Z", "2026-12-08T07:00:00Z", "3.0", "3.0", "3.0"),
    ],
)
def test_round2_finding1_incomplete_retained_events_never_fill_or_preserve_unverified_ladder(
    tmp_path, monkeypatch, case_name, mode, fill_count, first_created, drop_created, first_ver, drop_ver, rest_ver
):
    """Codex R2 Finding 1: incomplete retained_events must never backfill or preserve overwritten .05."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    dev_check = _load_daily_check()
    parent_check = _load_parent_acceptance_check()

    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = "rt-3252fa75" if mode == "idle" else "rt-paper-001"
    ev_first = _ladder_event(
        mode, rt, 0, days[0], created=first_created, event_id=f"{case_name}-first",
        version=first_ver, digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=fill_count,
    )
    ev_drop = _ladder_event(
        mode, rt, 0, days[0], created=drop_created, event_id=f"{case_name}-drop",
        version=drop_ver, digest="3" * 64, risk_off=None, warn=None, fill_count=fill_count,
    )
    rest = [
        _ladder_event(
            mode, rt, i, d, version=rest_ver, digest=("4" if rest_ver == "4.0" else "3") * 64,
            risk_off=0.05, warn=0.025, fill_count=fill_count,
        )
        for i, d in enumerate(days[1:], start=1)
    ]
    all_events = [ev_first, ev_drop, *rest]
    retained_only = [ev_first, *rest]  # only the later missing-threshold event was dropped

    # Fresh replay with all events must leave day 0 None and fail both checks.
    fresh = RuntimeSummaryProjectionStore(path=str(tmp_path / f"fresh-{case_name}.json"))
    for ev in all_events:
        fresh.project_event(copy.deepcopy(ev))
    fresh_served = fresh.get(rt)
    assert fresh_served["pool_risk_snapshots"][0]["drawdown_limit"] is None
    fresh_health = pool_policy.pool_health([], {}, fresh_served["pool_observations"], policy)
    rep_f, code_f = _run_daily_main(monkeypatch, dev_check, fresh_served, fresh_health, days[-1])
    assert rep_f["verdict"] == "failed" and code_f == 1

    # Real b9495a9d upgrade with incomplete retained_events (missing drop_ev).
    legacy_path = tmp_path / f"legacy-{case_name}.json"
    _write_real_b9495a9d_summary(legacy_path, all_events)
    up = RuntimeSummaryProjectionStore(path=str(legacy_path))
    raw_up = copy.deepcopy(next(iter(up._summaries.values())))
    prs.record_replayed_ladder_events(raw_up, retained_only, verified_complete=False)
    served_up = prs.served_view(raw_up)
    assert served_up["pool_risk_snapshots"][0]["drawdown_limit"] is None
    assert served_up["pool_drawdown_ladder_history"]["history_complete"] is False
    health_up = pool_policy.pool_health([], {}, served_up["pool_observations"], policy)
    assert health_up["drawdown_utilisation"]["status"] == "unknown"
    rep_d, code_d = _run_daily_main(monkeypatch, dev_check, served_up, health_up, days[-1])
    assert rep_d["verdict"] == "failed" and code_d == 1
    if parent_check is not None:
        rep_p, code_p = _run_daily_main(monkeypatch, parent_check, served_up, health_up, days[-1])
        assert rep_p["verdict"] == "failed" and code_p == 1


def test_round2_finding2_rank2_replay_matches_build_base_mark_date_and_precedence(tmp_path, monkeypatch):
    """Codex R2 Finding 2: 12/09 08Z event valued as-of 12/08 must never fill 12/09's missing limit."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    dev_check = _load_daily_check()
    parent_check = _load_parent_acceptance_check()

    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = "rt-paper-001"
    ev_1208 = _ladder_event(
        "valuation", rt, 0, days[0], created="2026-12-08T06:00:00Z", event_id="val-1208-06z",
        version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025,
    )
    ev_1209_missing = _ladder_event(
        "valuation", rt, 1, days[1], created="2026-12-09T06:00:00Z", event_id="val-1209-06z",
        version="3.0", digest="3" * 64, risk_off=None, warn=None,
    )
    # Late 12/09 08Z delivery whose mark_refs.as_of and valuation_as_of both point to 12/08.
    ev_1209_late_1208 = _ladder_event(
        "valuation", rt, 2, days[0], created="2026-12-09T08:00:00Z", event_id="val-1209-08z-asof-1208",
        version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025,
    )
    ev_1209_late_1208["metadata"]["valuation_as_of"] = f"{days[0].isoformat()}T05:30:00Z"
    ev_1209_late_1208["metadata"]["mark_refs"][0]["as_of"] = f"{days[0].isoformat()}T05:30:00Z"
    ev_1209_late_1208["metrics"]["pnl_as_of"] = f"{days[0].isoformat()}T05:30:00Z"
    ev_1209_late_1208["pnl_as_of"] = f"{days[0].isoformat()}T05:30:00Z"
    rest = [
        _ladder_event(
            "valuation", rt, i, d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"val-{d}",
            version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025,
        )
        for i, d in enumerate(days[2:], start=2)
    ]
    all_events = [ev_1208, ev_1209_missing, ev_1209_late_1208, *rest]

    fresh = RuntimeSummaryProjectionStore(path=str(tmp_path / "fresh-r2f2.json"))
    for ev in all_events:
        fresh.project_event(copy.deepcopy(ev))
    fresh_served = fresh.get(rt)
    fresh_by_day = {r["as_of"]: r for r in fresh_served["pool_risk_snapshots"]}
    assert fresh_by_day["2026-12-08"]["drawdown_limit"] == 0.05
    assert fresh_by_day["2026-12-09"]["drawdown_limit"] is None

    legacy_path = tmp_path / "legacy-r2f2.json"
    _write_real_b9495a9d_summary(legacy_path, all_events)
    up = RuntimeSummaryProjectionStore(path=str(legacy_path))
    raw_up = copy.deepcopy(next(iter(up._summaries.values())))
    prs.record_replayed_ladder_events(
        raw_up, all_events, verified_complete=True, verified_binding_ids=["rtb-paper-001"]
    )
    served_up = prs.served_view(raw_up)
    up_by_day = {r["as_of"]: r for r in served_up["pool_risk_snapshots"]}
    assert up_by_day["2026-12-08"]["drawdown_limit"] == 0.05
    assert up_by_day["2026-12-09"]["drawdown_limit"] is None
    assert served_up["pool_observations"] == fresh_served["pool_observations"]
    assert served_up["pool_drawdown_ladder_history"] == fresh_served["pool_drawdown_ladder_history"]
    health_up = pool_policy.pool_health([], {}, served_up["pool_observations"], policy)
    assert health_up["drawdown_utilisation"]["status"] == "unknown"
    rep_d, code_d = _run_daily_main(monkeypatch, dev_check, served_up, health_up, days[-1])
    assert rep_d["verdict"] == "failed" and code_d == 1
    if parent_check is not None:
        rep_p, code_p = _run_daily_main(monkeypatch, parent_check, served_up, health_up, days[-1])
        assert rep_p["verdict"] == "failed" and code_p == 1


def test_round2_finding3_effective_boundary_no_retired_carryover_and_no_backfill(monkeypatch, tmp_path):
    """Codex R2 Finding 3: honor effective boundaries, never carry over retired A, never backfill future policy."""
    _assume_account_coverage(monkeypatch)
    rt = "rt-3252fa75"
    # Case 3A: A 12/08 .05, B effective 12/09 01Z with first snapshot 12/11 06Z missing thresholds.
    ev_a = _ladder_event(
        "idle", rt, 0, date(2026, 12, 8), binding="rtb-a", created="2026-12-08T06:00:00Z",
        event_id="r2f3-a-1208", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=0,
    )
    ev_b = _ladder_event(
        "idle", rt, 1, date(2026, 12, 11), binding="rtb-b", created="2026-12-11T06:00:00Z",
        effective_at="2026-12-09T01:00:00Z", event_id="r2f3-b-1211",
        version="3.0", digest="3" * 64, risk_off=None, warn=None, fill_count=0,
    )
    events_a = [ev_a, ev_b]

    fresh_a = RuntimeSummaryProjectionStore(path=str(tmp_path / "fresh-r2f3a.json"))
    for ev in events_a:
        fresh_a.project_event(copy.deepcopy(ev))
    fresh_a_served = fresh_a.get(rt)
    fresh_a_rows = {r["as_of"]: r for r in fresh_a_served["pool_risk_snapshots"]}
    assert fresh_a_rows["2026-12-08"]["drawdown_limit"] == 0.05
    assert fresh_a_rows["2026-12-09"]["drawdown_limit"] is None
    assert fresh_a_rows["2026-12-10"]["drawdown_limit"] is None
    assert fresh_a_rows["2026-12-11"]["drawdown_limit"] is None

    legacy_a = tmp_path / "legacy-r2f3a.json"
    _write_real_b9495a9d_summary(legacy_a, events_a)
    up_a = RuntimeSummaryProjectionStore(path=str(legacy_a))
    raw_a = copy.deepcopy(next(iter(up_a._summaries.values())))
    prs.record_replayed_ladder_events(
        raw_a, events_a, verified_complete=True,
        verified_binding_ids=["rtb-a", "rtb-b"],
        binding_order=["rtb-a", "rtb-b"],
        binding_effective_days={"rtb-b": "2026-12-09"},
    )
    served_a = prs.served_view(raw_a)
    up_a_rows = {r["as_of"]: r for r in served_a["pool_risk_snapshots"]}
    assert up_a_rows["2026-12-08"]["drawdown_limit"] == 0.05
    assert up_a_rows["2026-12-09"]["drawdown_limit"] is None
    assert up_a_rows["2026-12-10"]["drawdown_limit"] is None
    assert up_a_rows["2026-12-11"]["drawdown_limit"] is None
    assert served_a["pool_observations"] == fresh_a_served["pool_observations"]
    assert served_a["pool_drawdown_ladder_history"] == fresh_a_served["pool_drawdown_ladder_history"]

    # Case 3B: single binding effective 12/08, only snapshot 12/11 06Z with .05.
    ev_single = _ladder_event(
        "idle", rt, 0, date(2026, 12, 11), binding="rtb-single", created="2026-12-11T06:00:00Z",
        effective_at="2026-12-08T01:00:00Z", event_id="r2f3-single-1211",
        version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=0,
    )
    fresh_b = RuntimeSummaryProjectionStore(path=str(tmp_path / "fresh-r2f3b.json"))
    fresh_b.project_event(copy.deepcopy(ev_single))
    fresh_b_served = fresh_b.get(rt)
    fresh_b_rows = {r["as_of"]: r for r in fresh_b_served["pool_risk_snapshots"]}
    for d in ("2026-12-08", "2026-12-09", "2026-12-10"):
        assert fresh_b_rows[d]["drawdown_limit"] is None
    assert fresh_b_rows["2026-12-11"]["drawdown_limit"] == 0.05
    assert fresh_b_served["pool_drawdown_ladder_history"]["first_ladder_day"] == "2026-12-11"

    legacy_b = tmp_path / "legacy-r2f3b.json"
    _write_real_b9495a9d_summary(legacy_b, [ev_single])
    up_b = RuntimeSummaryProjectionStore(path=str(legacy_b))
    raw_b = copy.deepcopy(next(iter(up_b._summaries.values())))
    prs.record_replayed_ladder_events(
        raw_b, [ev_single], verified_complete=True,
        verified_binding_ids=["rtb-single"],
        binding_order=["rtb-single"],
        binding_effective_days={"rtb-single": "2026-12-08"},
    )
    served_b = prs.served_view(raw_b)
    up_b_rows = {r["as_of"]: r for r in served_b["pool_risk_snapshots"]}
    for d in ("2026-12-08", "2026-12-09", "2026-12-10"):
        assert up_b_rows[d]["drawdown_limit"] is None
    assert up_b_rows["2026-12-11"]["drawdown_limit"] == 0.05
    assert served_b["pool_drawdown_ladder_history"]["first_ladder_day"] == "2026-12-11"
    assert served_b["pool_drawdown_ladder_history"] == fresh_b_served["pool_drawdown_ladder_history"]
    assert served_b["pool_observations"] == fresh_b_served["pool_observations"]


def test_round2_finding4_malformed_retired_binding_ids_and_all_lineage_sources_fail_closed(tmp_path, monkeypatch):
    """Codex R2 Finding 4: malformed _retired_binding_ids (and every lineage source) must fail closed."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    parent_check = _load_parent_acceptance_check()

    days = _trading_days_from(date(2026, 11, 27), 20)
    rt = "rt-3252fa75"
    events = [
        _ladder_event(
            "idle", rt, i, d, binding="rtb-current",
            version="3.0" if i >= 6 else "2.0",
            digest=("3" if i >= 6 else "2") * 64,
            risk_off=0.05 if i >= 6 else None,
            warn=0.025 if i >= 6 else None,
        )
        for i, d in enumerate(days)
    ]
    legacy_path = tmp_path / "legacy-r2f4.json"
    _write_real_b9495a9d_summary(legacy_path, events)
    up = RuntimeSummaryProjectionStore(path=str(legacy_path))
    raw_base = copy.deepcopy(next(iter(up._summaries.values())))

    # Inject string _retired_binding_ids="rtb-retired" into old summary.
    bad = copy.deepcopy(raw_base)
    bad["_retired_binding_ids"] = "rtb-retired"
    assert prs._has_malformed_summary_lineage(bad, POOL) is True
    assert prs.needs_ladder_history_backfill(bad) is True
    served = prs.served_view(bad)
    assert served["pool_drawdown_ladder_history"]["history_complete"] is False
    if parent_check is not None:
        health = pool_policy.pool_health([], {}, served["pool_observations"], policy)
        rep, code = _run_daily_main(monkeypatch, parent_check, served, health, days[-1])
        assert rep["verdict"] == "failed" and code == 1

    # Verify every lineage source catches malformed shapes uniformly.
    malformed_variants = [
        ("_retired_binding_ids", "rtb-retired"),
        ("_retired_binding_ids", ["rtb-ok", 123]),
        ("_retired_binding_ids", [""]),
        ("paper_account_lineage_binding_ids", "rtb-retired"),
        ("ledger_book", "bad-book"),
        ("ledger_book", {"account_facts": "bad-facts"}),
        ("ledger_book", {"account_facts": {"binding_lineage": "rtb-retired"}}),
        ("_binding_switch", "bad-switch"),
        ("_binding_switch", {"chain": "rtb-retired"}),
        ("_binding_switch", {"held": {"ledger_book": {"account_facts": {"binding_lineage": [None]}}}}),
        (prs.ROWS_KEY, [{**raw_base[prs.ROWS_KEY][0], "_runtime_binding_id": 42}]),
        (prs.ROWS_KEY, [{**raw_base[prs.ROWS_KEY][0], "_runtime_binding_id": ""}]),
    ]
    for field, value in malformed_variants:
        cand = copy.deepcopy(raw_base)
        cand[field] = value
        assert prs._has_malformed_summary_lineage(cand, POOL) is True, (field, value)
        assert prs.needs_ladder_history_backfill(cand) is True, (field, value)
        assert prs.drawdown_ladder_history(cand)["history_complete"] is False, (field, value)


def _assert_both_probes(monkeypatch, dev_check, parent_check, served, health, session_day, *, verdict, exit_code):
    rep_d, code_d = _run_daily_main(monkeypatch, dev_check, served, health, session_day)
    assert rep_d["verdict"] == verdict and code_d == exit_code, (rep_d, code_d)
    if parent_check is not None:
        rep_p, code_p = _run_daily_main(monkeypatch, parent_check, served, health, session_day)
        assert rep_p["verdict"] == verdict and code_p == exit_code, (rep_p, code_p)


def test_round3_finding1_revision1_b9495a9d_backfill_rejected_without_inventory(tmp_path, monkeypatch):
    """Codex R3 Finding 1: b9495a9d revision=1 future-backfilled rows must fail closed without inventory."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    dev_check = _load_daily_check()
    parent_check = _load_parent_acceptance_check()

    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = "rt-3252fa75"
    ev_d19 = _ladder_event(
        "idle", rt, 19, days[19], effective_at="2026-12-08T01:00:00Z",
        created=f"{days[19].isoformat()}T06:00:00Z", event_id="r3f1-d19",
        version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=0,
    )

    # Fresh replay: d0..d18 None, d19 .05, both probes failed/1.
    fresh = RuntimeSummaryProjectionStore(path=str(tmp_path / "fresh-r3f1.json"))
    fresh.project_event(copy.deepcopy(ev_d19))
    fresh_served = fresh.get(rt)
    assert all(r["drawdown_limit"] is None for r in fresh_served["pool_risk_snapshots"][:19])
    assert fresh_served["pool_risk_snapshots"][19]["drawdown_limit"] == 0.05
    fresh_health = pool_policy.pool_health([], {}, fresh_served["pool_observations"], policy)
    _assert_both_probes(monkeypatch, dev_check, parent_check, fresh_served, fresh_health, days[-1],
                        verdict="failed", exit_code=1)

    # Real b9495a9d writes 20 rows all revision=1 with future .05.
    legacy_path = tmp_path / "legacy-r3f1.json"
    _write_real_b9495a9d_summary(legacy_path, [ev_d19])
    legacy_raw = json.loads(legacy_path.read_text(encoding="utf-8"))
    legacy_rows = next(iter(legacy_raw.values()))[prs.ROWS_KEY]
    assert len(legacy_rows) == 20
    assert all(r["revision"] == 1 and r["drawdown_limit"] == 0.05 for r in legacy_rows)

    # Unverified replay with retained_events=[d19] rejects unlabelled revision=1 rows.
    up = RuntimeSummaryProjectionStore(path=str(legacy_path))
    raw_unv = copy.deepcopy(next(iter(up._summaries.values())))
    prs.record_replayed_ladder_events(raw_unv, [ev_d19], verified_complete=False)
    served_unv = prs.served_view(raw_unv)
    assert served_unv["pool_drawdown_ladder_history"]["history_complete"] is False
    assert all(r["drawdown_limit"] is None for r in served_unv["pool_risk_snapshots"][:19])
    assert served_unv["pool_risk_snapshots"][19]["drawdown_limit"] is None
    health_unv = pool_policy.pool_health([], {}, served_unv["pool_observations"], policy)
    assert health_unv["drawdown_utilisation"]["status"] == "unknown"
    _assert_both_probes(monkeypatch, dev_check, parent_check, served_unv, health_unv, days[-1],
                        verdict="failed", exit_code=1)

    # Complete-inventory verified replay converges item-by-item with fresh replay.
    raw_ver = copy.deepcopy(next(iter(up._summaries.values())))
    prs.record_replayed_ladder_events(
        raw_ver, [ev_d19], verified_complete=True, verified_binding_ids=["rtb-paper-001"]
    )
    served_ver = prs.served_view(raw_ver)
    assert served_ver["pool_drawdown_ladder_history"]["history_complete"] is True
    assert all(r["drawdown_limit"] is None for r in served_ver["pool_risk_snapshots"][:19])
    assert served_ver["pool_risk_snapshots"][19]["drawdown_limit"] == 0.05
    assert served_ver["pool_observations"] == fresh_served["pool_observations"]
    assert served_ver["pool_drawdown_ladder_history"] == fresh_served["pool_drawdown_ladder_history"]
    health_ver = pool_policy.pool_health([], {}, served_ver["pool_observations"], policy)
    _assert_both_probes(monkeypatch, dev_check, parent_check, served_ver, health_ver, days[-1],
                        verdict="failed", exit_code=1)


def test_round3_finding2_pre_close_dated_policy_history_preserved_across_gaps_and_restart(tmp_path, monkeypatch):
    """Codex R3 Finding 2: dated pre-close policy changes survive overwrite; gap days never skip them."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    dev_check = _load_daily_check()
    parent_check = _load_parent_acceptance_check()

    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = "rt-3252fa75"
    start_at = f"{days[0].isoformat()}T00:00:00Z"

    # Case 2A: d0 06Z .05, d1 04Z missing thresholds, d2 no event, d3..d19 06Z .05.
    ev_2a_d0 = _ladder_event(
        "idle", rt, 0, days[0], effective_at=start_at, created=f"{days[0].isoformat()}T06:00:00Z",
        event_id="r3f2a-d0", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=0,
    )
    ev_2a_d1 = _ladder_event(
        "idle", rt, 1, days[1], effective_at=start_at, created=f"{days[1].isoformat()}T04:00:00Z",
        event_id="r3f2a-d1-04z", version="3.0", digest="3" * 64, risk_off=None, warn=None, fill_count=0,
    )
    ev_2a_rest = [
        _ladder_event(
            "idle", rt, i, d, effective_at=start_at, created=f"{d.isoformat()}T06:00:00Z",
            event_id=f"r3f2a-d{i}", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=0,
        )
        for i, d in enumerate(days[3:], start=3)
    ]
    all_2a = [ev_2a_d0, ev_2a_d1, *ev_2a_rest]

    fresh_2a_path = tmp_path / "fresh-r3f2a.json"
    fresh_2a = RuntimeSummaryProjectionStore(path=str(fresh_2a_path))
    fresh_2a.project_event(copy.deepcopy(ev_2a_d0))
    fresh_2a.project_event(copy.deepcopy(ev_2a_d1))
    fresh_2a.close()
    fresh_2a = RuntimeSummaryProjectionStore(path=str(fresh_2a_path))
    for ev in ev_2a_rest:
        fresh_2a.project_event(copy.deepcopy(ev))
    fresh_2a_served = fresh_2a.get(rt)
    assert prs.POLICY_HISTORY_KEY not in fresh_2a_served
    assert fresh_2a_served["pool_risk_snapshots"][0]["drawdown_limit"] == 0.05
    assert fresh_2a_served["pool_risk_snapshots"][1]["drawdown_limit"] is None
    assert fresh_2a_served["pool_risk_snapshots"][2]["drawdown_limit"] is None
    assert all(r["drawdown_limit"] == 0.05 for r in fresh_2a_served["pool_risk_snapshots"][3:])
    fresh_2a_health = pool_policy.pool_health([], {}, fresh_2a_served["pool_observations"], policy)
    _assert_both_probes(monkeypatch, dev_check, parent_check, fresh_2a_served, fresh_2a_health, days[-1],
                        verdict="failed", exit_code=1)

    legacy_2a_path = tmp_path / "legacy-r3f2a.json"
    _write_real_b9495a9d_summary(legacy_2a_path, all_2a)
    up_2a = RuntimeSummaryProjectionStore(path=str(legacy_2a_path))
    raw_2a = copy.deepcopy(next(iter(up_2a._summaries.values())))
    prs.record_replayed_ladder_events(
        raw_2a, all_2a, verified_complete=True, verified_binding_ids=["rtb-paper-001"]
    )
    served_2a = prs.served_view(raw_2a)
    assert served_2a["pool_observations"] == fresh_2a_served["pool_observations"]
    assert served_2a["pool_drawdown_ladder_history"] == fresh_2a_served["pool_drawdown_ladder_history"]
    health_2a = pool_policy.pool_health([], {}, served_2a["pool_observations"], policy)
    _assert_both_probes(monkeypatch, dev_check, parent_check, served_2a, health_2a, days[-1],
                        verdict="failed", exit_code=1)

    # Case 2B (counterexample): d0 04Z .05, d1/d2 no events, d3..d19 06Z .05.
    ev_2b_d0 = _ladder_event(
        "idle", rt, 0, days[0], effective_at=start_at, created=f"{days[0].isoformat()}T04:00:00Z",
        event_id="r3f2b-d0-04z", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=0,
    )
    ev_2b_rest = [
        _ladder_event(
            "idle", rt, i, d, effective_at=start_at, created=f"{d.isoformat()}T06:00:00Z",
            event_id=f"r3f2b-d{i}", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=0,
        )
        for i, d in enumerate(days[3:], start=3)
    ]
    all_2b = [ev_2b_d0, *ev_2b_rest]

    fresh_2b_path = tmp_path / "fresh-r3f2b.json"
    fresh_2b = RuntimeSummaryProjectionStore(path=str(fresh_2b_path))
    fresh_2b.project_event(copy.deepcopy(ev_2b_d0))
    fresh_2b.close()
    fresh_2b = RuntimeSummaryProjectionStore(path=str(fresh_2b_path))
    for ev in ev_2b_rest:
        fresh_2b.project_event(copy.deepcopy(ev))
    fresh_2b_served = fresh_2b.get(rt)
    assert all(r["drawdown_limit"] == 0.05 for r in fresh_2b_served["pool_risk_snapshots"])
    fresh_2b_health = pool_policy.pool_health([], {}, fresh_2b_served["pool_observations"], policy)
    _assert_both_probes(monkeypatch, dev_check, parent_check, fresh_2b_served, fresh_2b_health, days[-1],
                        verdict="passed", exit_code=0)

    # Upgrading from real b9495a9d right after d0 04Z without verified inventory preserves
    # first_ladder_day=d0 for evidence while quarantining the unproven legacy POLICY_KEY so
    # d0/d1/d2 stay masked until verified complete replay proves them (see legacy_2b_path below).
    mid_2b_path = tmp_path / "mid-legacy-r3f2b.json"
    _write_real_b9495a9d_summary(mid_2b_path, [ev_2b_d0])
    mid_2b = RuntimeSummaryProjectionStore(path=str(mid_2b_path))
    for ev in ev_2b_rest:
        mid_2b.project_event(copy.deepcopy(ev))
    mid_2b_served = mid_2b.get(rt)
    mid_2b_by_day = {r["as_of"]: r for r in mid_2b_served["pool_risk_snapshots"]}
    assert mid_2b_served["pool_drawdown_ladder_history"]["first_ladder_day"] == days[0].isoformat()
    assert mid_2b_served["pool_drawdown_ladder_history"]["history_complete"] is False
    for d in days[:3]:
        assert mid_2b_by_day[d.isoformat()]["drawdown_limit"] is None
    for d in days[3:]:
        assert mid_2b_by_day[d.isoformat()]["drawdown_limit"] == 0.05

    # Complete-inventory upgrade of full b9495a9d store matches fresh 2B and passes both probes.
    legacy_2b_path = tmp_path / "legacy-r3f2b.json"
    _write_real_b9495a9d_summary(legacy_2b_path, all_2b)
    up_2b = RuntimeSummaryProjectionStore(path=str(legacy_2b_path))
    raw_2b = copy.deepcopy(next(iter(up_2b._summaries.values())))
    prs.record_replayed_ladder_events(
        raw_2b, all_2b, verified_complete=True, verified_binding_ids=["rtb-paper-001"]
    )
    served_2b = prs.served_view(raw_2b)
    assert all(r["drawdown_limit"] == 0.05 for r in served_2b["pool_risk_snapshots"])
    assert served_2b["pool_observations"] == fresh_2b_served["pool_observations"]
    assert served_2b["pool_drawdown_ladder_history"] == fresh_2b_served["pool_drawdown_ladder_history"]
    health_2b = pool_policy.pool_health([], {}, served_2b["pool_observations"], policy)
    _assert_both_probes(monkeypatch, dev_check, parent_check, served_2b, health_2b, days[-1],
                        verdict="passed", exit_code=0)


def test_round3_finding3_mixed_rank1_and_rank2_same_binding_preserved_on_upgrade(tmp_path, monkeypatch):
    """Codex R3 Finding 3: same-binding rank1 .05 + rank2 _unavail converges on upgrade and fresh."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    dev_check = _load_daily_check()
    parent_check = _load_parent_acceptance_check()

    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = "rt-paper-001"
    ev_d0_idle = _ladder_event(
        "idle", rt, 0, days[0], created=f"{days[0].isoformat()}T06:00:00Z", event_id="r3f3-d0-idle",
        version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
    )
    ev_d0_val_unavail = _unavail(
        _ladder_event(
            "valuation", rt, 0, days[0], created=f"{days[0].isoformat()}T07:00:00Z", event_id="r3f3-d0-val",
            version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
        ),
        reason="CapitalPoolReadError",
        created=f"{days[0].isoformat()}T07:00:00Z",
        event_id="r3f3-d0-val-unavail",
    )
    rest = [
        _ladder_event(
            "valuation", rt, i, d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"r3f3-d{i}",
            version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
        )
        for i, d in enumerate(days[1:], start=1)
    ]
    all_events = [ev_d0_idle, ev_d0_val_unavail, *rest]

    fresh = RuntimeSummaryProjectionStore(path=str(tmp_path / "fresh-r3f3.json"))
    for ev in all_events:
        fresh.project_event(copy.deepcopy(ev))
    fresh_served = fresh.get(rt)
    d0_fresh = fresh_served["pool_risk_snapshots"][0]
    assert d0_fresh["drawdown_limit"] == 0.05
    assert d0_fresh["policy_unavailable"] == {
        "reason": "CapitalPoolReadError",
        "observed_at": f"{days[0].isoformat()}T07:00:00Z",
    }
    fresh_health = pool_policy.pool_health([], {}, fresh_served["pool_observations"], policy)
    _assert_both_probes(monkeypatch, dev_check, parent_check, fresh_served, fresh_health, days[-1],
                        verdict="passed", exit_code=0)

    legacy_path = tmp_path / "legacy-r3f3.json"
    _write_real_b9495a9d_summary(legacy_path, all_events)
    up = RuntimeSummaryProjectionStore(path=str(legacy_path))
    raw_up = copy.deepcopy(next(iter(up._summaries.values())))
    prs.record_replayed_ladder_events(
        raw_up, all_events, verified_complete=True, verified_binding_ids=["rtb-paper-001"]
    )
    served_up = prs.served_view(raw_up)
    d0_up = served_up["pool_risk_snapshots"][0]
    assert d0_up["drawdown_limit"] == 0.05
    assert d0_up["policy_unavailable"] == d0_fresh["policy_unavailable"]
    assert served_up["pool_observations"] == fresh_served["pool_observations"]
    assert served_up["pool_drawdown_ladder_history"] == fresh_served["pool_drawdown_ladder_history"]
    health_up = pool_policy.pool_health([], {}, served_up["pool_observations"], policy)
    _assert_both_probes(monkeypatch, dev_check, parent_check, served_up, health_up, days[-1],
                        verdict="passed", exit_code=0)


@pytest.mark.parametrize(
    "case_name,mode_a,mode_b",
    [
        ("rank1_to_rank1", "idle", "idle"),
        ("rank1_to_rank2", "idle", "valuation"),
        ("rank2_to_rank2", "valuation", "valuation"),
        ("rank2_to_rank1", "valuation", "idle"),
    ],
)
def test_round3_finding4_cross_binding_same_day_no_policy_merge(tmp_path, monkeypatch, case_name, mode_a, mode_b):
    """Codex R3 Finding 4: binding A .05 then binding B effective 07Z + 08Z _unavail never merge."""
    _assume_account_coverage(monkeypatch)
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    dev_check = _load_daily_check()
    parent_check = _load_parent_acceptance_check()

    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = "rt-paper-001"
    eff_b = f"{days[0].isoformat()}T07:00:00Z"
    ev_a = _ladder_event(
        mode_a, rt, 0, days[0], binding="rtb-a", created=f"{days[0].isoformat()}T06:00:00Z",
        event_id=f"r3f4-{case_name}-a", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
    )
    ev_b_d0 = _unavail(
        _ladder_event(
            mode_b, rt, 0, days[0], binding="rtb-b", effective_at=eff_b,
            created=f"{days[0].isoformat()}T08:00:00Z", event_id=f"r3f4-{case_name}-b0",
            version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
        ),
        reason="CapitalPoolReadError",
        created=f"{days[0].isoformat()}T08:00:00Z",
        event_id=f"r3f4-{case_name}-b0-unavail",
    )
    rest = [
        _ladder_event(
            mode_b, rt, i, d, binding="rtb-b", effective_at=eff_b,
            created=f"{d.isoformat()}T06:00:00Z", event_id=f"r3f4-{case_name}-b{i}",
            version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
        )
        for i, d in enumerate(days[1:], start=1)
    ]
    all_events = [ev_a, ev_b_d0, *rest]

    fresh = RuntimeSummaryProjectionStore(path=str(tmp_path / f"fresh-r3f4-{case_name}.json"))
    for ev in all_events:
        fresh.project_event(copy.deepcopy(ev))
    fresh_served = fresh.get(rt)
    fresh_raw = next(iter(fresh._summaries.values()))

    legacy_path = tmp_path / f"legacy-r3f4-{case_name}.json"
    _write_real_b9495a9d_summary(legacy_path, all_events)
    up = RuntimeSummaryProjectionStore(path=str(legacy_path))
    raw_up = copy.deepcopy(next(iter(up._summaries.values())))
    prs.record_replayed_ladder_events(
        raw_up, all_events, verified_complete=True,
        verified_binding_ids=["rtb-a", "rtb-b"],
        binding_order=["rtb-a", "rtb-b"],
        binding_effective_days={"rtb-b": days[0].isoformat()},
    )
    served_up = prs.served_view(raw_up)

    assert served_up["pool_observations"] == fresh_served["pool_observations"]
    assert served_up["pool_drawdown_ladder_history"] == fresh_served["pool_drawdown_ladder_history"]
    assert served_up["pool_drawdown_ladder_history"]["pre_ladder_policy_errors"] is False
    assert served_up["pool_drawdown_ladder_history"]["first_ladder_day"] == days[0].isoformat()
    assert raw_up[prs.LADDER_EVIDENCE_KEY][POOL].get("error_without_day") in (None, False)
    assert raw_up[prs.LADDER_EVIDENCE_KEY][POOL].get("first_error_day") == days[0].isoformat()
    assert fresh_raw[prs.LADDER_EVIDENCE_KEY][POOL].get("error_without_day") in (None, False)
    assert fresh_raw[prs.LADDER_EVIDENCE_KEY][POOL].get("first_error_day") == days[0].isoformat()

    health_up = pool_policy.pool_health([], {}, served_up["pool_observations"], policy)
    if case_name == "rank2_to_rank1":
        # A's rank=2 row wins over B's rank=1 row without inheriting B's policy_unavailable.
        assert served_up["pool_risk_snapshots"][0]["drawdown_limit"] == 0.05
        assert served_up["pool_risk_snapshots"][0].get("policy_unavailable") is None
        _assert_both_probes(monkeypatch, dev_check, parent_check, served_up, health_up, days[-1],
                            verdict="passed", exit_code=0)
    else:
        assert served_up["pool_risk_snapshots"][0]["drawdown_limit"] is None
        assert served_up["pool_risk_snapshots"][0]["policy_ref"]["unavailable_reason"] == "CapitalPoolReadError"
        _assert_both_probes(monkeypatch, dev_check, parent_check, served_up, health_up, days[-1],
                            verdict="failed", exit_code=1)


@pytest.mark.parametrize(
    "case_name,mode,fill_count",
    [
        ("idle_fc0", "idle", 0),
        ("idle_fc1", "idle", 1),
        ("valuation", "valuation", 1),
    ],
)
def test_round3_finding5_legacy_missing_observed_at_blocks_post_close_restore(tmp_path, monkeypatch, case_name, mode, fill_count):
    """Codex R3 Finding 5: legacy b9495a9d d0 07Z missing limits must resist older d0 06Z .05."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    dev_check = _load_daily_check()
    parent_check = _load_parent_acceptance_check()

    days = _trading_days_from(date(2026, 12, 8), 21)
    rt = "rt-3252fa75" if mode == "idle" else "rt-paper-001"
    ev_06z = _ladder_event(
        mode, rt, 0, days[0], created=f"{days[0].isoformat()}T06:00:00Z", event_id=f"r3f5-{case_name}-06z",
        version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=fill_count,
    )
    ev_07z = _ladder_event(
        mode, rt, 0, days[0], created=f"{days[0].isoformat()}T07:00:00Z", event_id=f"r3f5-{case_name}-07z",
        version="3.0", digest="3" * 64, risk_off=None, warn=None, fill_count=fill_count,
    )
    hb_d1 = {
        **_event("heartbeat", created_at=f"{days[1].isoformat()}T06:00:00Z"),
        "tenant_id": "default", "runtime_id": rt, "binding_id": "rtb-paper-001",
        "capital_pool_id": POOL, "event_id": f"r3f5-{case_name}-hb-d1",
    }

    # Fresh forward and reverse order both yield [None, None] on [d0, d1].
    fwd = RuntimeSummaryProjectionStore(path=str(tmp_path / f"fwd-r3f5-{case_name}.json"))
    fwd.project_event(copy.deepcopy(ev_06z))
    fwd.project_event(copy.deepcopy(ev_07z))
    fwd.project_event(copy.deepcopy(hb_d1))
    fwd_rows = fwd.get(rt)["pool_risk_snapshots"]
    assert [r["drawdown_limit"] for r in fwd_rows] == [None, None]

    rev = RuntimeSummaryProjectionStore(path=str(tmp_path / f"rev-r3f5-{case_name}.json"))
    rev.project_event(copy.deepcopy(ev_07z))
    rev.project_event(copy.deepcopy(ev_06z))
    rev.project_event(copy.deepcopy(hb_d1))
    rev_rows = rev.get(rt)["pool_risk_snapshots"]
    assert [r["drawdown_limit"] for r in rev_rows] == [None, None]

    # Real b9495a9d persists ONLY d0 07Z missing limits -> upgrade -> d0 06Z .05 -> restart -> d1 hb.
    legacy_path = tmp_path / f"legacy-r3f5-{case_name}.json"
    _write_real_b9495a9d_summary(legacy_path, [ev_07z])
    up = RuntimeSummaryProjectionStore(path=str(legacy_path))
    raw_s1 = copy.deepcopy(next(iter(up._summaries.values())))
    prs.record_replayed_ladder_events(raw_s1, [ev_07z], verified_complete=False)
    up._summaries[next(iter(up._summaries))] = raw_s1
    up.project_event(copy.deepcopy(ev_06z))
    up.close()
    restarted = RuntimeSummaryProjectionStore(path=str(legacy_path))
    raw_s2 = copy.deepcopy(next(iter(restarted._summaries.values())))
    prs.record_replayed_ladder_events(raw_s2, [ev_06z, ev_07z], verified_complete=False)
    restarted._summaries[next(iter(restarted._summaries))] = raw_s2
    restarted.project_event(copy.deepcopy(hb_d1))
    served_up = restarted.get(rt)
    assert [r["drawdown_limit"] for r in served_up["pool_risk_snapshots"]] == [None, None]
    assert served_up["pool_drawdown_ladder_history"]["first_ladder_day"] == days[0].isoformat()
    assert served_up["pool_drawdown_ladder_history"]["history_complete"] is False

    # Extending to a full 20-row window still fails both acceptance probes.
    # (For valuation mode, heartbeat-only d1 is a no-valuation placeholder pruned once d2 arrives.)
    ext_days = days[2:20] if mode == "idle" else days[2:21]
    for i, d in enumerate(ext_days, start=2):
        restarted.project_event(
            _ladder_event(
                mode, rt, i, d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"r3f5-{case_name}-d{i}",
                version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=fill_count,
            )
        )
    final_served = restarted.get(rt)
    final_by_day = {r["as_of"]: r for r in final_served["pool_risk_snapshots"]}
    assert len(final_served["pool_risk_snapshots"]) == 20
    assert final_by_day[days[0].isoformat()]["drawdown_limit"] is None
    if mode == "idle":
        assert final_by_day[days[1].isoformat()]["drawdown_limit"] is None
    else:
        assert days[1].isoformat() not in final_by_day
    health = pool_policy.pool_health([], {}, final_served["pool_observations"], policy)
    _assert_both_probes(monkeypatch, dev_check, parent_check, final_served, health, ext_days[-1],
                        verdict="failed", exit_code=1)


@pytest.mark.parametrize("mode", ["idle", "valuation"])
def test_round4_finding1_unverified_legacy_non_never_filled_fails_closed(tmp_path, monkeypatch, mode):
    """Codex R4 Finding 1A: fc=1 idle/valuation d0 07Z missing -> 06Z .05 -> d1..19 fails closed without inventory."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    dev_check = _load_daily_check()
    parent_check = _load_parent_acceptance_check()

    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = "rt-3252fa75" if mode == "idle" else "rt-paper-001"
    ev_07z = _ladder_event(
        mode, rt, 0, days[0], created=f"{days[0].isoformat()}T07:00:00Z", event_id=f"r4f1a-{mode}-07z",
        version="3.0", digest="3" * 64, risk_off=None, warn=None, fill_count=1,
    )
    ev_06z = _ladder_event(
        mode, rt, 0, days[0], created=f"{days[0].isoformat()}T06:00:00Z", event_id=f"r4f1a-{mode}-06z",
        version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
    )
    rest = [
        _ladder_event(
            mode, rt, i, d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"r4f1a-{mode}-d{i}",
            version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
        )
        for i, d in enumerate(days[1:], start=1)
    ]
    all_events = [ev_07z, ev_06z, *rest]

    # Fresh replay produces d0=None and fails both probes.
    fresh = RuntimeSummaryProjectionStore(path=str(tmp_path / f"fresh-r4f1a-{mode}.json"))
    for ev in all_events:
        fresh.project_event(copy.deepcopy(ev))
    fresh_served = fresh.get(rt)
    assert fresh_served["pool_risk_snapshots"][0]["drawdown_limit"] is None
    fresh_health = pool_policy.pool_health([], {}, fresh_served["pool_observations"], policy)
    _assert_both_probes(monkeypatch, dev_check, parent_check, fresh_served, fresh_health, days[-1],
                        verdict="failed", exit_code=1)

    # Real b9495a9d overwrites d0 with 0.05; unverified replay with retained=[] and restart must fail closed.
    legacy_path = tmp_path / f"legacy-r4f1a-{mode}.json"
    _write_real_b9495a9d_summary(legacy_path, all_events)
    legacy_raw = json.loads(legacy_path.read_text(encoding="utf-8"))
    legacy_d0 = {r["as_of"]: r for r in next(iter(legacy_raw.values()))[prs.ROWS_KEY]}[days[0].isoformat()]
    assert legacy_d0["drawdown_limit"] == 0.05

    # Read-time defense-in-depth on unbackfilled store also masks unlabelled pre-upgrade row.
    unbackfilled = RuntimeSummaryProjectionStore(path=str(legacy_path))
    served_direct = unbackfilled.get(rt)
    assert served_direct["pool_risk_snapshots"][0]["drawdown_limit"] is None
    assert served_direct["pool_drawdown_ladder_history"]["history_complete"] is False
    health_direct = pool_policy.pool_health([], {}, served_direct["pool_observations"], policy)
    _assert_both_probes(monkeypatch, dev_check, parent_check, served_direct, health_direct, days[-1],
                        verdict="failed", exit_code=1)

    skey = next(iter(unbackfilled._summaries))
    raw_up = copy.deepcopy(unbackfilled._summaries[skey])
    prs.record_replayed_ladder_events(raw_up, [], verified_complete=False)
    unbackfilled._summaries[skey] = raw_up
    unbackfilled._persist_summary_change(skey, {}, raw_up)
    unbackfilled.close()

    restarted = RuntimeSummaryProjectionStore(path=str(legacy_path))
    served_up = restarted.get(rt)
    assert served_up["pool_risk_snapshots"][0]["drawdown_limit"] is None
    assert served_up["pool_drawdown_ladder_history"]["history_complete"] is False
    health_up = pool_policy.pool_health([], {}, served_up["pool_observations"], policy)
    _assert_both_probes(monkeypatch, dev_check, parent_check, served_up, health_up, days[-1],
                        verdict="failed", exit_code=1)


@pytest.mark.parametrize(
    "case_name,mode_a,mode_b",
    [
        ("idle_to_idle", "idle", "idle"),
        ("valuation_to_valuation", "valuation", "valuation"),
        ("idle_to_valuation", "idle", "valuation"),
    ],
)
def test_round4_finding1_unverified_cross_binding_merge_fails_closed(tmp_path, monkeypatch, case_name, mode_a, mode_b):
    """Codex R4 Finding 1B: real b9495a9d cross-binding A->B merge fails closed without inventory."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    dev_check = _load_daily_check()
    parent_check = _load_parent_acceptance_check()

    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = "rt-paper-001"
    eff_b = f"{days[0].isoformat()}T07:00:00Z"
    ev_a = _ladder_event(
        mode_a, rt, 0, days[0], binding="rtb-a", created=f"{days[0].isoformat()}T06:00:00Z",
        event_id=f"r4f1b-{case_name}-a", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
    )
    ev_b0 = _unavail(
        _ladder_event(
            mode_b, rt, 0, days[0], binding="rtb-b", effective_at=eff_b,
            created=f"{days[0].isoformat()}T08:00:00Z", event_id=f"r4f1b-{case_name}-b0",
            version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
        ),
        reason="CapitalPoolReadError",
        created=f"{days[0].isoformat()}T08:00:00Z",
        event_id=f"r4f1b-{case_name}-b0-u",
    )
    rest = [
        _ladder_event(
            mode_b, rt, i, d, binding="rtb-b", effective_at=eff_b,
            created=f"{d.isoformat()}T06:00:00Z", event_id=f"r4f1b-{case_name}-b{i}",
            version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
        )
        for i, d in enumerate(days[1:], start=1)
    ]
    all_events = [ev_a, ev_b0, *rest]

    legacy_path = tmp_path / f"legacy-r4f1b-{case_name}.json"
    _write_real_b9495a9d_summary(legacy_path, all_events)
    legacy_raw = json.loads(legacy_path.read_text(encoding="utf-8"))
    legacy_d0 = {r["as_of"]: r for r in next(iter(legacy_raw.values()))[prs.ROWS_KEY]}[days[0].isoformat()]
    assert legacy_d0["drawdown_limit"] == 0.05

    up = RuntimeSummaryProjectionStore(path=str(legacy_path))
    skey = next(iter(up._summaries))
    raw_up = copy.deepcopy(up._summaries[skey])
    prs.record_replayed_ladder_events(raw_up, all_events, verified_complete=False)
    up._summaries[skey] = raw_up
    up._persist_summary_change(skey, {}, raw_up)
    up.close()

    restarted = RuntimeSummaryProjectionStore(path=str(legacy_path))
    served_up = restarted.get(rt)
    assert served_up["pool_risk_snapshots"][0]["drawdown_limit"] is None
    assert served_up["pool_drawdown_ladder_history"]["history_complete"] is False
    health_up = pool_policy.pool_health([], {}, served_up["pool_observations"], policy)
    _assert_both_probes(monkeypatch, dev_check, parent_check, served_up, health_up, days[-1],
                        verdict="failed", exit_code=1)


@pytest.mark.parametrize("order", ["resolved_then_missing", "missing_then_resolved"])
def test_round4_finding3_equal_timestamp_preserves_reader_order(tmp_path, monkeypatch, order):
    """Codex R4 Finding 3: equal-timestamp replay preserves reader ingested_seq order, not sequence_no."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    dev_check = _load_daily_check()
    parent_check = _load_parent_acceptance_check()

    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = "rt-3252fa75"
    ev_05 = _ladder_event(
        "idle", rt, 0, days[0], created=f"{days[0].isoformat()}T06:00:00Z", event_id="r4f3-ev-05",
        version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
    )
    ev_05["aggregate_id"] = "one"
    ev_05["sequence_no"] = 5
    ev_miss = _ladder_event(
        "idle", rt, 0, days[0], created=f"{days[0].isoformat()}T06:00:00Z", event_id="r4f3-ev-miss",
        version="3.0", digest="3" * 64, risk_off=None, warn=None, fill_count=1,
    )
    ev_miss["aggregate_id"] = "two"
    ev_miss["sequence_no"] = 1
    rest = [
        _ladder_event(
            "idle", rt, i, d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"r4f3-d{i}",
            version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
        )
        for i, d in enumerate(days[1:], start=1)
    ]
    pair = [ev_05, ev_miss] if order == "resolved_then_missing" else [ev_miss, ev_05]
    all_events = [*pair, *rest]

    fresh = RuntimeSummaryProjectionStore(path=str(tmp_path / f"fresh-r4f3-{order}.json"))
    for ev in all_events:
        fresh.project_event(copy.deepcopy(ev))
    fresh_served = fresh.get(rt)

    legacy_path = tmp_path / f"legacy-r4f3-{order}.json"
    _write_real_b9495a9d_summary(legacy_path, all_events)
    up = RuntimeSummaryProjectionStore(path=str(legacy_path))
    skey = next(iter(up._summaries))
    raw_up = copy.deepcopy(up._summaries[skey])
    prs.record_replayed_ladder_events(
        raw_up, all_events, verified_complete=True, verified_binding_ids=["rtb-paper-001"]
    )
    up._summaries[skey] = raw_up
    up._persist_summary_change(skey, {}, raw_up)
    up.close()

    restarted = RuntimeSummaryProjectionStore(path=str(legacy_path))
    served_up = restarted.get(rt)
    assert served_up["pool_drawdown_ladder_history"]["history_complete"] is True
    assert served_up["pool_observations"] == fresh_served["pool_observations"]
    assert served_up["pool_drawdown_ladder_history"] == fresh_served["pool_drawdown_ladder_history"]
    health_up = pool_policy.pool_health([], {}, served_up["pool_observations"], policy)
    if order == "resolved_then_missing":
        assert fresh_served["pool_risk_snapshots"][0]["drawdown_limit"] is None
        assert served_up["pool_risk_snapshots"][0]["drawdown_limit"] is None
        _assert_both_probes(monkeypatch, dev_check, parent_check, served_up, health_up, days[-1],
                            verdict="failed", exit_code=1)
    else:
        assert fresh_served["pool_risk_snapshots"][0]["drawdown_limit"] == 0.05
        assert served_up["pool_risk_snapshots"][0]["drawdown_limit"] == 0.05
        _assert_both_probes(monkeypatch, dev_check, parent_check, served_up, health_up, days[-1],
                            verdict="passed", exit_code=0)


@pytest.mark.parametrize(
    "case_name,mode,sequence_kind",
    [
        ("idle_d1_then_07z_then_06z", "idle", "d1_07_06"),
        ("valuation_d1_then_07z_then_06z", "valuation", "d1_07_06"),
        ("idle_07z_then_d1_then_06z", "idle", "07_d1_06"),
        ("idle_d1_then_06z_then_07z", "idle", "d1_06_07"),
    ],
)
def test_round4_finding4_late_day_does_not_disable_older_day_policy_order(
    tmp_path, monkeypatch, case_name, mode, sequence_kind
):
    """Codex R4 Finding 4: existing later day must not let older d0 06Z .05 overwrite d0 07Z missing."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    dev_check = _load_daily_check()
    parent_check = _load_parent_acceptance_check()

    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = "rt-3252fa75" if mode == "idle" else "rt-paper-001"
    ev_d0_06 = _ladder_event(
        mode, rt, 0, days[0], created=f"{days[0].isoformat()}T06:00:00Z", event_id=f"r4f4-{case_name}-06",
        version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
    )
    ev_d0_07 = _ladder_event(
        mode, rt, 0, days[0], created=f"{days[0].isoformat()}T07:00:00Z", event_id=f"r4f4-{case_name}-07",
        version="3.0", digest="3" * 64, risk_off=None, warn=None, fill_count=1,
    )
    ev_d1 = _ladder_event(
        mode, rt, 1, days[1], created=f"{days[1].isoformat()}T06:00:00Z", event_id=f"r4f4-{case_name}-d1",
        version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
    )
    rest = [
        _ladder_event(
            mode, rt, i, d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"r4f4-{case_name}-d{i}",
            version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
        )
        for i, d in enumerate(days[2:], start=2)
    ]
    if sequence_kind == "d1_07_06":
        arrival = [ev_d1, ev_d0_07, ev_d0_06, *rest]
    elif sequence_kind == "07_d1_06":
        arrival = [ev_d0_07, ev_d1, ev_d0_06, *rest]
    else:
        arrival = [ev_d1, ev_d0_06, ev_d0_07, *rest]
    chrono = [ev_d0_06, ev_d0_07, ev_d1, *rest]

    fresh = RuntimeSummaryProjectionStore(path=str(tmp_path / f"fresh-r4f4-{case_name}.json"))
    for ev in arrival:
        fresh.project_event(copy.deepcopy(ev))
    fresh_served = fresh.get(rt)
    assert fresh_served["pool_risk_snapshots"][0]["drawdown_limit"] is None
    fresh_health = pool_policy.pool_health([], {}, fresh_served["pool_observations"], policy)
    _assert_both_probes(monkeypatch, dev_check, parent_check, fresh_served, fresh_health, days[-1],
                        verdict="failed", exit_code=1)

    legacy_path = tmp_path / f"legacy-r4f4-{case_name}.json"
    _write_real_b9495a9d_summary(legacy_path, arrival)
    up = RuntimeSummaryProjectionStore(path=str(legacy_path))
    raw_up = copy.deepcopy(next(iter(up._summaries.values())))
    prs.record_replayed_ladder_events(
        raw_up, chrono, verified_complete=True, verified_binding_ids=["rtb-paper-001"]
    )
    served_up = prs.served_view(raw_up)
    assert served_up["pool_risk_snapshots"][0]["drawdown_limit"] is None
    assert served_up["pool_observations"] == fresh_served["pool_observations"]
    assert served_up["pool_drawdown_ladder_history"] == fresh_served["pool_drawdown_ladder_history"]


@pytest.mark.parametrize(
    "case_name,val_has_limit,idle_has_limit,reverse_arrival",
    [
        ("val_05_then_idle_miss", True, False, False),
        ("val_miss_then_idle_05", False, True, False),
        ("idle_miss_then_val_05", True, False, True),
    ],
)
def test_round4_finding5a_rank2_row_does_not_drop_later_policy_change(
    tmp_path, monkeypatch, case_name, val_has_limit, idle_has_limit, reverse_arrival
):
    """Codex R4 Finding 5A: separate valuation row selection from end-of-day policy change."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    dev_check = _load_daily_check()
    parent_check = _load_parent_acceptance_check()

    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = "rt-3252fa75"
    start_at = f"{days[0].isoformat()}T00:00:00Z"
    ev_val = _ladder_event(
        "valuation", rt, 0, days[0], effective_at=start_at, created=f"{days[0].isoformat()}T06:00:00Z",
        event_id=f"r4f5a-{case_name}-val", version="3.0", digest="3" * 64,
        risk_off=0.05 if val_has_limit else None, warn=0.025 if val_has_limit else None, fill_count=0,
    )
    ev_idle = _ladder_event(
        "idle", rt, 0, days[0], effective_at=start_at, created=f"{days[0].isoformat()}T07:00:00Z",
        event_id=f"r4f5a-{case_name}-idle", version="3.0", digest="3" * 64,
        risk_off=0.05 if idle_has_limit else None, warn=0.025 if idle_has_limit else None, fill_count=0,
    )
    rest = [
        _ladder_event(
            "idle", rt, i, d, effective_at=start_at, created=f"{d.isoformat()}T06:00:00Z",
            event_id=f"r4f5a-{case_name}-d{i}", version="3.0", digest="3" * 64,
            risk_off=0.05, warn=0.025, fill_count=0,
        )
        for i, d in enumerate(days[2:], start=2)
    ]
    arrival = [ev_idle, ev_val, *rest] if reverse_arrival else [ev_val, ev_idle, *rest]
    chrono = [ev_val, ev_idle, *rest]

    fresh = RuntimeSummaryProjectionStore(path=str(tmp_path / f"fresh-r4f5a-{case_name}.json"))
    for ev in arrival:
        fresh.project_event(copy.deepcopy(ev))
    fresh_served = fresh.get(rt)
    assert fresh_served["pool_drawdown_ladder_history"]["history_complete"] is True
    assert fresh_served["pool_risk_snapshots"][0]["drawdown_limit"] == (0.05 if val_has_limit else None)
    assert fresh_served["pool_risk_snapshots"][1]["drawdown_limit"] == (0.05 if idle_has_limit else None)
    assert all(r["drawdown_limit"] == 0.05 for r in fresh_served["pool_risk_snapshots"][2:])

    legacy_path = tmp_path / f"legacy-r4f5a-{case_name}.json"
    _write_real_b9495a9d_summary(legacy_path, chrono)
    up = RuntimeSummaryProjectionStore(path=str(legacy_path))
    raw_up = copy.deepcopy(next(iter(up._summaries.values())))
    prs.record_replayed_ladder_events(
        raw_up, chrono, verified_complete=True, verified_binding_ids=["rtb-paper-001"]
    )
    served_up = prs.served_view(raw_up)
    assert served_up["pool_drawdown_ladder_history"]["history_complete"] is True
    assert served_up["pool_observations"] == fresh_served["pool_observations"]
    assert served_up["pool_drawdown_ladder_history"] == fresh_served["pool_drawdown_ladder_history"]
    health_up = pool_policy.pool_health([], {}, served_up["pool_observations"], policy)
    _assert_both_probes(monkeypatch, dev_check, parent_check, served_up, health_up, days[-1],
                        verdict="failed", exit_code=1)


def test_round4_finding5b_64day_policy_history_truncation_does_not_backfill_lost_day(tmp_path):
    """Codex R4 Finding 5B: truncating d1 from POLICY_HISTORY_KEY must never backfill d0's .05 onto d1."""
    days = _trading_days_from(date(2026, 12, 8), 67)
    rt = "rt-3252fa75"
    start_at = f"{days[0].isoformat()}T00:00:00Z"
    ev_d0 = _ladder_event(
        "idle", rt, 0, days[0], effective_at=start_at, created=f"{days[0].isoformat()}T06:00:00Z",
        event_id="r4f5b-d0", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=0,
    )
    ev_d1 = _ladder_event(
        "idle", rt, 1, days[1], effective_at=start_at, created=f"{days[1].isoformat()}T04:00:00Z",
        event_id="r4f5b-d1", version="3.0", digest="3" * 64, risk_off=None, warn=None, fill_count=0,
    )
    ev_mid = [
        _ladder_event(
            "idle", rt, i, d, effective_at=start_at, created=f"{d.isoformat()}T04:00:00Z",
            event_id=f"r4f5b-d{i}", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=0,
        )
        for i, d in enumerate(days[2:66], start=2)
    ]
    ev_d66 = _ladder_event(
        "idle", rt, 66, days[66], effective_at=start_at, created=f"{days[66].isoformat()}T06:00:00Z",
        event_id="r4f5b-d66", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=0,
    )
    all_events = [ev_d0, ev_d1, *ev_mid, ev_d66]

    fresh = RuntimeSummaryProjectionStore(path=str(tmp_path / "fresh-r4f5b.json"))
    for ev in all_events:
        fresh.project_event(copy.deepcopy(ev))
    raw_fresh = next(iter(fresh._summaries.values()))
    fresh_rows = {r["as_of"]: r for r in raw_fresh[prs.ROWS_KEY]}
    assert fresh_rows[days[0].isoformat()]["drawdown_limit"] == 0.05
    assert fresh_rows[days[1].isoformat()]["drawdown_limit"] is None
    assert all(fresh_rows[d.isoformat()]["drawdown_limit"] == 0.05 for d in days[2:])
    fresh_served = fresh.get(rt)
    assert prs.POLICY_HISTORY_TRUNCATED_KEY not in fresh_served
    assert fresh_served["pool_drawdown_ladder_history"]["history_complete"] is False

    # Exact 64 pre-row day boundary (d0 06Z .05, d1..d64 04Z .05, d65 06Z .05) must NOT truncate.
    bnd_events = [
        ev_d0,
        *[
            _ladder_event(
                "idle", rt, i, d, effective_at=start_at, created=f"{d.isoformat()}T04:00:00Z",
                event_id=f"r4f5b-bnd-d{i}", version="3.0", digest="3" * 64,
                risk_off=0.05, warn=0.025, fill_count=0,
            )
            for i, d in enumerate(days[1:65], start=1)
        ],
        _ladder_event(
            "idle", rt, 65, days[65], effective_at=start_at, created=f"{days[65].isoformat()}T06:00:00Z",
            event_id="r4f5b-bnd-d65", version="3.0", digest="3" * 64,
            risk_off=0.05, warn=0.025, fill_count=0,
        ),
    ]
    bnd_store = RuntimeSummaryProjectionStore(path=str(tmp_path / "fresh-r4f5b-bnd.json"))
    for ev in bnd_events:
        bnd_store.project_event(copy.deepcopy(ev))
    bnd_served = bnd_store.get(rt)
    bnd_raw = next(iter(bnd_store._summaries.values()))
    assert prs.POLICY_HISTORY_TRUNCATED_KEY not in bnd_raw
    assert bnd_served["pool_drawdown_ladder_history"]["history_complete"] is True
    assert all(r["drawdown_limit"] == 0.05 for r in bnd_raw[prs.ROWS_KEY])

    legacy_path = tmp_path / "legacy-r4f5b.json"
    _write_real_b9495a9d_summary(legacy_path, all_events)
    up = RuntimeSummaryProjectionStore(path=str(legacy_path))
    raw_up = copy.deepcopy(next(iter(up._summaries.values())))
    prs.record_replayed_ladder_events(
        raw_up, all_events, verified_complete=True, verified_binding_ids=["rtb-paper-001"]
    )
    up_rows = {r["as_of"]: r for r in raw_up[prs.ROWS_KEY]}
    assert up_rows[days[0].isoformat()]["drawdown_limit"] == 0.05
    assert up_rows[days[1].isoformat()]["drawdown_limit"] is None
    assert all(up_rows[d.isoformat()]["drawdown_limit"] == 0.05 for d in days[2:])
    assert prs.served_view(raw_up)["pool_drawdown_ladder_history"]["history_complete"] is True


def test_round4_finding6_policy_history_type_and_byte_bounds(tmp_path):
    """Codex R4 Finding 6: POLICY_HISTORY_KEY enforces type/byte caps on fresh and complete replay."""
    days = _trading_days_from(date(2026, 12, 8), 8)
    rt = "rt-3252fa75"
    start_at = f"{days[0].isoformat()}T00:00:00Z"
    oversized_events = []
    for i, d in enumerate(days):
        ev = _ladder_event(
            "idle", rt, i, d, effective_at=start_at, created=f"{d.isoformat()}T04:00:00Z",
            event_id=f"r4f6-d{i}", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=0,
        )
        ev["metadata"]["risk_policy_facts"]["risk_policy_id"] = "p" * 5000
        oversized_events.append(ev)

    fresh = RuntimeSummaryProjectionStore(path=str(tmp_path / "fresh-r4f6.json"))
    for ev in oversized_events:
        fresh.project_event(copy.deepcopy(ev))
    raw_fresh = next(iter(fresh._summaries.values()))
    assert prs.POLICY_HISTORY_KEY not in raw_fresh
    assert raw_fresh[prs.LADDER_EVIDENCE_KEY][POOL].get("history_truncated") is True
    assert prs.drawdown_ladder_history(raw_fresh, rows=[])["history_complete"] is False

    # Complete backfill also rejects oversized values without storing raw strings.
    raw_up = {
        "tenant_id": "default",
        "runtime_id": rt,
        "binding_id": "rtb-paper-001",
        "runtime_binding_id": "rtb-paper-001",
        "capital_pool_id": POOL,
        "deployment_stage": "paper",
    }
    prs.record_replayed_ladder_events(
        raw_up, oversized_events, verified_complete=True, verified_binding_ids=["rtb-paper-001"]
    )
    assert prs.POLICY_HISTORY_KEY not in raw_up
    assert raw_up[prs.LADDER_EVIDENCE_KEY][POOL].get("history_truncated") is True
    assert prs.drawdown_ladder_history(raw_up, rows=[])["history_complete"] is False

    # Direct sanitizer rejects invalid types and byte overflows across every field.
    base_ok = {
        "risk_policy_id": "rp-1",
        "risk_policy_version": "3.0",
        "risk_policy_digest": "3" * 64,
        "gross_limit": 0.1,
        "drawdown_risk_off": 0.05,
        "drawdown_warn": 0.025,
        "_basis": "last_valuation_event",
        "_observed_at": "2026-12-08T04:00:00Z",
    }
    assert prs._sanitize_policy_history_entry(base_ok)[1] is False
    bad_variants = [
        {**base_ok, "risk_policy_id": "p" * 65},
        {**base_ok, "risk_policy_id": 123},
        {**base_ok, "risk_policy_version": "v" * 33},
        {**base_ok, "risk_policy_digest": "d" * 65},
        {**base_ok, "unavailable_reason": "u" * 65},
        {**base_ok, "_basis": "bogus"},
        {**base_ok, "_observed_at": "t" * 41},
        {**base_ok, "_unavailable": {"reason": "r" * 65}},
        {**base_ok, "_unavailable": {"reason": "err", "observed_at": "o" * 41}},
        {**base_ok, "_unavailable": {"reason": "err", "extra": "nope"}},
        {**base_ok, "gross_limit": 10 ** 5000},
        {**base_ok, "max_leverage": True},
        {**base_ok, "drawdown_risk_off": "0.05"},
        {**base_ok, "drawdown_warn": float("nan")},
        {**base_ok, "drawdown_warn": float("inf")},
        {**base_ok, "drawdown_warn": [0.025]},
    ]
    for cand in bad_variants:
        san, bad = prs._sanitize_policy_history_entry(cand)
        assert san is None and bad is True, cand

    # Verify mathematical worst-case 64-day compact JSON ceiling (including outer key).
    worst_entry = {
        "risk_policy_id": "p" * prs._POLICY_TEXT_FIELD_CAPS["risk_policy_id"],
        "risk_policy_version": "v" * prs._POLICY_TEXT_FIELD_CAPS["risk_policy_version"],
        "risk_policy_digest": "d" * prs._POLICY_TEXT_FIELD_CAPS["risk_policy_digest"],
        "unavailable_reason": "u" * prs._POLICY_TEXT_FIELD_CAPS["unavailable_reason"],
        "gross_limit": 1.2345678901234567e-100,
        "max_leverage": 1.2345678901234567e-100,
        "drawdown_risk_off": 1.2345678901234567e-100,
        "drawdown_warn": 1.2345678901234567e-100,
        "_basis": "runtime_state_snapshot",
        "_observed_at": "t" * prs._MAX_POLICY_OBSERVED_AT_BYTES,
        "_unavailable": {
            "reason": "r" * prs._MAX_POLICY_UNAVAILABLE_REASON_BYTES,
            "observed_at": "o" * prs._MAX_POLICY_OBSERVED_AT_BYTES,
        },
    }
    assert prs._sanitize_policy_history_entry(worst_entry)[1] is False
    worst_days = [(date(2026, 12, 8) + timedelta(days=i)).isoformat() for i in range(prs._MAX_POLICY_HISTORY_DAYS)]
    worst_obj = {prs.POLICY_HISTORY_KEY: {d: worst_entry for d in worst_days}}
    measured_bytes = len(json.dumps(worst_obj, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    assert measured_bytes == 47071


@pytest.mark.parametrize("mode", ["idle", "valuation"])
def test_round5_finding1_retired_binding_reclaim_rejected_in_replay_and_contradictions(tmp_path, monkeypatch, mode):
    """Codex R5 Finding 1: retired binding A cannot reclaim d0 after B takes over; contradictions fail closed."""
    _assume_account_coverage(monkeypatch)
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    dev_check = _load_daily_check()
    parent_check = _load_parent_acceptance_check()

    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = "rt-3252fa75" if mode == "idle" else "rt-paper-001"
    eff_a = f"{days[0].isoformat()}T00:00:00Z"
    eff_b = f"{days[0].isoformat()}T07:00:00Z"

    ev_a1 = _ladder_event(
        mode, rt, 0, days[0], binding="rtb-a", effective_at=eff_a,
        created=f"{days[0].isoformat()}T06:00:00Z", event_id=f"r5f1-{mode}-a1",
        version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
    )
    ev_b0 = _ladder_event(
        mode, rt, 0, days[0], binding="rtb-b", effective_at=eff_b,
        created=f"{days[0].isoformat()}T08:00:00Z", event_id=f"r5f1-{mode}-b0",
        version="3.0", digest="3" * 64, risk_off=None, warn=None, fill_count=1,
    )
    ev_a2 = _ladder_event(
        mode, rt, 0, days[0], binding="rtb-a", effective_at=eff_a,
        created=f"{days[0].isoformat()}T09:00:00Z", event_id=f"r5f1-{mode}-a2",
        version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
    )
    rest = [
        _ladder_event(
            mode, rt, i, d, binding="rtb-b", effective_at=eff_b,
            created=f"{d.isoformat()}T06:00:00Z", event_id=f"r5f1-{mode}-b{i}",
            version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
        )
        for i, d in enumerate(days[1:], start=1)
    ]
    all_events = [ev_a1, ev_b0, ev_a2, *rest]

    fresh = RuntimeSummaryProjectionStore(path=str(tmp_path / f"fresh-r5f1-{mode}.json"))
    for ev in all_events:
        fresh.project_event(copy.deepcopy(ev))
    fresh_served = fresh.get(rt)
    fresh_raw = next(iter(fresh._summaries.values()))
    assert fresh_raw["projection_diagnostics"]["last_binding_rollover_rejection"]["reason"] == "retired_binding_reclaim"
    assert fresh_served["pool_risk_snapshots"][0]["drawdown_limit"] is None
    assert fresh_raw[prs.ROWS_KEY][0]["_runtime_binding_id"] == "rtb-b"
    fresh_health = pool_policy.pool_health([], {}, fresh_served["pool_observations"], policy)
    _assert_both_probes(monkeypatch, dev_check, parent_check, fresh_served, fresh_health, days[-1],
                        verdict="failed", exit_code=1)

    legacy_path = tmp_path / f"legacy-r5f1-{mode}.json"
    _write_real_b9495a9d_summary(legacy_path, all_events)
    up = RuntimeSummaryProjectionStore(path=str(legacy_path))
    raw_up = copy.deepcopy(next(iter(up._summaries.values())))
    prs.record_replayed_ladder_events(
        raw_up,
        all_events,
        verified_complete=True,
        verified_binding_ids=["rtb-a", "rtb-b"],
        binding_order=["rtb-a", "rtb-b"],
        binding_effective_days={"rtb-a": days[0].isoformat(), "rtb-b": days[0].isoformat()},
        binding_effective_ats={"rtb-a": eff_a, "rtb-b": eff_b},
    )
    served_up = prs.served_view(raw_up)
    assert raw_up[prs.ROWS_KEY][0]["_runtime_binding_id"] == "rtb-b"
    assert served_up["pool_risk_snapshots"][0]["drawdown_limit"] is None
    assert served_up["pool_drawdown_ladder_history"]["history_complete"] is True
    assert served_up["pool_observations"] == fresh_served["pool_observations"]
    up_health = pool_policy.pool_health([], {}, served_up["pool_observations"], policy)
    _assert_both_probes(monkeypatch, dev_check, parent_check, served_up, up_health, days[-1],
                        verdict="failed", exit_code=1)

    # Contradiction subcases must all fail closed (history_complete=False).
    contradictions = [
        (
            "non_monotonic_catalog",
            all_events,
            {"rtb-a": f"{days[0].isoformat()}T07:00:00Z", "rtb-b": f"{days[0].isoformat()}T07:00:00Z"},
        ),
        (
            "event_eff_conflicts_catalog",
            all_events,
            {"rtb-a": f"{days[0].isoformat()}T01:00:00Z", "rtb-b": eff_b},
        ),
        (
            "event_before_catalog_eff",
            all_events,
            {"rtb-a": f"{days[0].isoformat()}T06:30:00Z", "rtb-b": eff_b},
        ),
        (
            "ambiguous_a_after_b_eff",
            [
                _ladder_event(
                    mode, rt, 0, days[0], binding="rtb-a", effective_at=eff_a,
                    created=f"{days[0].isoformat()}T07:30:00Z", event_id=f"r5f1-{mode}-a-amb",
                    version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
                ),
                ev_b0,
                *rest,
            ],
            {"rtb-a": eff_a, "rtb-b": eff_b},
        ),
    ]
    for cname, cevents, ceffs in contradictions:
        cpath = tmp_path / f"legacy-r5f1-{mode}-{cname}.json"
        _write_real_b9495a9d_summary(cpath, cevents)
        cup = RuntimeSummaryProjectionStore(path=str(cpath))
        craw = copy.deepcopy(next(iter(cup._summaries.values())))
        prs.record_replayed_ladder_events(
            craw,
            cevents,
            verified_complete=True,
            verified_binding_ids=["rtb-a", "rtb-b"],
            binding_order=["rtb-a", "rtb-b"],
            binding_effective_days={"rtb-a": days[0].isoformat(), "rtb-b": days[0].isoformat()},
            binding_effective_ats=ceffs,
        )
        cserved = prs.served_view(craw)
        assert cserved["pool_drawdown_ladder_history"]["history_complete"] is False, cname
        chealth = pool_policy.pool_health([], {}, cserved["pool_observations"], policy)
        _assert_both_probes(monkeypatch, dev_check, parent_check, cserved, chealth, days[-1],
                            verdict="failed", exit_code=1)


@pytest.mark.parametrize("fill_count", [0, 1])
@pytest.mark.parametrize("run_backfill_first", [True, False])
def test_round5_finding2_unverified_policy_key_never_resurrects_on_heartbeat(
    tmp_path, monkeypatch, fill_count, run_backfill_first
):
    """Codex R5 Finding 2: legacy b9495a9d POLICY_KEY=.05 never resurrects via heartbeat or restart."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    dev_check = _load_daily_check()
    parent_check = _load_parent_acceptance_check()

    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = "rt-3252fa75"
    ev_07z = _ladder_event(
        "idle", rt, 0, days[0], created=f"{days[0].isoformat()}T07:00:00Z",
        event_id=f"r5f2-fc{fill_count}-07z", version="3.0", digest="3" * 64,
        risk_off=None, warn=None, fill_count=fill_count,
    )
    ev_06z = _ladder_event(
        "idle", rt, 0, days[0], created=f"{days[0].isoformat()}T06:00:00Z",
        event_id=f"r5f2-fc{fill_count}-06z", version="3.0", digest="3" * 64,
        risk_off=0.05, warn=0.025, fill_count=fill_count,
    )
    hb_08z = {
        **_event("heartbeat", created_at=f"{days[0].isoformat()}T08:00:00Z"),
        "tenant_id": "default", "runtime_id": rt, "binding_id": "rtb-paper-001",
        "capital_pool_id": POOL, "event_id": f"r5f2-fc{fill_count}-hb08z", "metadata": {},
    }
    rest = [
        _ladder_event(
            "idle", rt, i, d, created=f"{d.isoformat()}T06:00:00Z",
            event_id=f"r5f2-fc{fill_count}-d{i}", version="3.0", digest="3" * 64,
            risk_off=0.05, warn=0.025, fill_count=fill_count,
        )
        for i, d in enumerate(days[1:], start=1)
    ]

    legacy_path = tmp_path / f"legacy-r5f2-fc{fill_count}-bf{int(run_backfill_first)}.json"
    _write_real_b9495a9d_summary(legacy_path, [ev_07z, ev_06z])

    store = RuntimeSummaryProjectionStore(path=str(legacy_path))
    if run_backfill_first:
        store.backfill_pool_risk_ladder_history(None)
        raw_mid = next(iter(store._summaries.values()))
        assert raw_mid[prs.POLICY_KEY]["unavailable_reason"] == "pre_upgrade_row_policy_unverified"
        assert store.get(rt)["pool_risk_snapshots"][0]["drawdown_limit"] is None
    store.project_event(copy.deepcopy(hb_08z))
    assert store.get(rt)["pool_risk_snapshots"][0]["drawdown_limit"] is None
    for ev in rest:
        store.project_event(copy.deepcopy(ev))
    store.close()

    served_before_restart = RuntimeSummaryProjectionStore(path=str(legacy_path)).get(rt)
    assert served_before_restart["pool_risk_snapshots"][0]["drawdown_limit"] is None
    assert all(r["drawdown_limit"] == 0.05 for r in served_before_restart["pool_risk_snapshots"][1:])
    assert served_before_restart["pool_drawdown_ladder_history"]["history_complete"] is False
    h_before = pool_policy.pool_health([], {}, served_before_restart["pool_observations"], policy)
    _assert_both_probes(monkeypatch, dev_check, parent_check, served_before_restart, h_before, days[-1],
                        verdict="failed", exit_code=1)

    restarted = RuntimeSummaryProjectionStore(path=str(legacy_path))
    restarted.backfill_pool_risk_ladder_history(None)
    served_after = restarted.get(rt)
    assert served_after["pool_risk_snapshots"][0]["drawdown_limit"] is None
    assert all(r["drawdown_limit"] == 0.05 for r in served_after["pool_risk_snapshots"][1:])
    assert served_after["pool_drawdown_ladder_history"]["history_complete"] is False
    h_after = pool_policy.pool_health([], {}, served_after["pool_observations"], policy)
    _assert_both_probes(monkeypatch, dev_check, parent_check, served_after, h_after, days[-1],
                        verdict="failed", exit_code=1)


def test_round5_finding3_late_policy_recomputes_affected_derived_rows(tmp_path, monkeypatch):
    """Codex R5 Finding 3: late policy updates [policy_day, next_proven_day) rank=1 rows only."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    dev_check = _load_daily_check()
    parent_check = _load_parent_acceptance_check()

    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = "rt-3252fa75"
    start_at = f"{days[0].isoformat()}T00:00:00Z"

    # Case 3A: d0 06Z .05, d3 06Z .05, d1 04Z missing, d4..19 .05 -> d1/d2 must both be None.
    ev_a_d0 = _ladder_event(
        "idle", rt, 0, days[0], effective_at=start_at, created=f"{days[0].isoformat()}T06:00:00Z",
        event_id="r5f3a-d0", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=0,
    )
    ev_a_d3 = _ladder_event(
        "idle", rt, 3, days[3], effective_at=start_at, created=f"{days[3].isoformat()}T06:00:00Z",
        event_id="r5f3a-d3", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=0,
    )
    ev_a_d1_miss = _ladder_event(
        "idle", rt, 1, days[1], effective_at=start_at, created=f"{days[1].isoformat()}T04:00:00Z",
        event_id="r5f3a-d1-04z", version="3.0", digest="3" * 64, risk_off=None, warn=None, fill_count=0,
    )
    ev_a_rest = [
        _ladder_event(
            "idle", rt, i, d, effective_at=start_at, created=f"{d.isoformat()}T06:00:00Z",
            event_id=f"r5f3a-d{i}", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=0,
        )
        for i, d in enumerate(days[4:], start=4)
    ]
    chrono_a = [ev_a_d0, ev_a_d1_miss, ev_a_d3, *ev_a_rest]
    arrival_a = [ev_a_d0, ev_a_d3, ev_a_d1_miss, *ev_a_rest]

    st_chrono_a = RuntimeSummaryProjectionStore(path=str(tmp_path / "r5f3a-chrono.json"))
    for ev in chrono_a:
        st_chrono_a.project_event(copy.deepcopy(ev))
    served_chrono_a = st_chrono_a.get(rt)

    arr_a_path = tmp_path / "r5f3a-arrival.json"
    st_arr_a = RuntimeSummaryProjectionStore(path=str(arr_a_path))
    for ev in arrival_a:
        st_arr_a.project_event(copy.deepcopy(ev))
    st_arr_a.close()
    served_arr_a = RuntimeSummaryProjectionStore(path=str(arr_a_path)).get(rt)

    assert [r["drawdown_limit"] for r in served_arr_a["pool_risk_snapshots"][:4]] == [0.05, None, None, 0.05]
    assert all(r["drawdown_limit"] == 0.05 for r in served_arr_a["pool_risk_snapshots"][3:])
    assert served_arr_a["pool_observations"] == served_chrono_a["pool_observations"]
    assert served_arr_a["pool_drawdown_ladder_history"]["history_complete"] is True
    _assert_both_probes(
        monkeypatch, dev_check, parent_check, served_arr_a,
        pool_policy.pool_health([], {}, served_arr_a["pool_observations"], policy), days[-1],
        verdict="failed", exit_code=1,
    )

    legacy_a_path = tmp_path / "r5f3a-legacy.json"
    _write_real_b9495a9d_summary(legacy_a_path, arrival_a)
    up_a = RuntimeSummaryProjectionStore(path=str(legacy_a_path))
    raw_up_a = copy.deepcopy(next(iter(up_a._summaries.values())))
    prs.record_replayed_ladder_events(
        raw_up_a, arrival_a, verified_complete=True, verified_binding_ids=["rtb-paper-001"]
    )
    served_up_a = prs.served_view(raw_up_a)
    assert served_up_a["pool_observations"] == served_chrono_a["pool_observations"]
    assert [r["drawdown_limit"] for r in served_up_a["pool_risk_snapshots"][:4]] == [0.05, None, None, 0.05]

    # Case 3B: d0 04Z .05, d3 06Z .05, d0 06Z missing, d4..19 .05 -> d0/d1/d2 must all be None.
    ev_b_d0_04 = _ladder_event(
        "idle", rt, 0, days[0], effective_at=start_at, created=f"{days[0].isoformat()}T04:00:00Z",
        event_id="r5f3b-d0-04z", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=0,
    )
    ev_b_d0_06 = _ladder_event(
        "idle", rt, 0, days[0], effective_at=start_at, created=f"{days[0].isoformat()}T06:00:00Z",
        event_id="r5f3b-d0-06z", version="3.0", digest="3" * 64, risk_off=None, warn=None, fill_count=0,
    )
    ev_b_d3 = _ladder_event(
        "idle", rt, 3, days[3], effective_at=start_at, created=f"{days[3].isoformat()}T06:00:00Z",
        event_id="r5f3b-d3", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=0,
    )
    ev_b_rest = [
        _ladder_event(
            "idle", rt, i, d, effective_at=start_at, created=f"{d.isoformat()}T06:00:00Z",
            event_id=f"r5f3b-d{i}", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=0,
        )
        for i, d in enumerate(days[4:], start=4)
    ]
    st_chrono_b = RuntimeSummaryProjectionStore(path=str(tmp_path / "r5f3b-chrono.json"))
    for ev in [ev_b_d0_04, ev_b_d0_06, ev_b_d3, *ev_b_rest]:
        st_chrono_b.project_event(copy.deepcopy(ev))
    served_chrono_b = st_chrono_b.get(rt)

    arr_b_path = tmp_path / "r5f3b-arrival.json"
    st_arr_b = RuntimeSummaryProjectionStore(path=str(arr_b_path))
    for ev in [ev_b_d0_04, ev_b_d3, ev_b_d0_06, *ev_b_rest]:
        st_arr_b.project_event(copy.deepcopy(ev))
    st_arr_b.close()
    served_arr_b = RuntimeSummaryProjectionStore(path=str(arr_b_path)).get(rt)

    assert [r["drawdown_limit"] for r in served_arr_b["pool_risk_snapshots"][:4]] == [None, None, None, 0.05]
    assert all(r["drawdown_limit"] == 0.05 for r in served_arr_b["pool_risk_snapshots"][3:])
    assert served_arr_b["pool_observations"] == served_chrono_b["pool_observations"]
    _assert_both_probes(
        monkeypatch, dev_check, parent_check, served_arr_b,
        pool_policy.pool_health([], {}, served_arr_b["pool_observations"], policy), days[-1],
        verdict="failed", exit_code=1,
    )

    legacy_b_path = tmp_path / "r5f3b-legacy.json"
    _write_real_b9495a9d_summary(legacy_b_path, [ev_b_d0_04, ev_b_d3, ev_b_d0_06, *ev_b_rest])
    up_b = RuntimeSummaryProjectionStore(path=str(legacy_b_path))
    raw_up_b = copy.deepcopy(next(iter(up_b._summaries.values())))
    prs.record_replayed_ladder_events(
        raw_up_b, [ev_b_d0_04, ev_b_d3, ev_b_d0_06, *ev_b_rest],
        verified_complete=True, verified_binding_ids=["rtb-paper-001"],
    )
    served_up_b = prs.served_view(raw_up_b)
    assert served_up_b["pool_observations"] == served_chrono_b["pool_observations"]
    assert [r["drawdown_limit"] for r in served_up_b["pool_risk_snapshots"][:4]] == [None, None, None, 0.05]

    # Case 3C: subsequent proven policy in POLICY_HISTORY_KEY (d2 04Z .05) and rank=2 valuation are protected.
    ev_c_d0 = _ladder_event(
        "idle", rt, 0, days[0], effective_at=start_at, created=f"{days[0].isoformat()}T06:00:00Z",
        event_id="r5f3c-d0", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=0,
    )
    ev_c_d2_04 = _ladder_event(
        "idle", rt, 2, days[2], effective_at=start_at, created=f"{days[2].isoformat()}T04:00:00Z",
        event_id="r5f3c-d2-04z", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=0,
    )
    ev_c_d3 = _ladder_event(
        "idle", rt, 3, days[3], effective_at=start_at, created=f"{days[3].isoformat()}T06:00:00Z",
        event_id="r5f3c-d3", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=0,
    )
    ev_c_d1_miss = _ladder_event(
        "idle", rt, 1, days[1], effective_at=start_at, created=f"{days[1].isoformat()}T04:00:00Z",
        event_id="r5f3c-d1-04z", version="3.0", digest="3" * 64, risk_off=None, warn=None, fill_count=0,
    )
    st_c = RuntimeSummaryProjectionStore(path=str(tmp_path / "r5f3c.json"))
    for ev in [ev_c_d0, ev_c_d2_04, ev_c_d3, ev_c_d1_miss]:
        st_c.project_event(copy.deepcopy(ev))
    assert [r["drawdown_limit"] for r in st_c.get(rt)["pool_risk_snapshots"]] == [0.05, None, 0.05, 0.05]

    rt_val = "rt-paper-001"
    ev_v_d0 = _ladder_event(
        "idle", rt_val, 0, days[0], effective_at=start_at, created=f"{days[0].isoformat()}T06:00:00Z",
        event_id="r5f3v-d0", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
    )
    ev_v_d1 = _ladder_event(
        "valuation", rt_val, 1, days[1], effective_at=start_at, created=f"{days[1].isoformat()}T06:00:00Z",
        event_id="r5f3v-d1-val", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
    )
    ev_v_d2 = _ladder_event(
        "idle", rt_val, 2, days[2], effective_at=start_at, created=f"{days[2].isoformat()}T06:00:00Z",
        event_id="r5f3v-d2-idle", version="3.0", digest="3" * 64, risk_off=None, warn=None, fill_count=1,
    )
    ev_v_d2["metadata"].pop("risk_policy_facts", None)
    ev_v_d3 = _ladder_event(
        "idle", rt_val, 3, days[3], effective_at=start_at, created=f"{days[3].isoformat()}T06:00:00Z",
        event_id="r5f3v-d3", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
    )
    ev_v_d1_07_miss = _ladder_event(
        "idle", rt_val, 1, days[1], effective_at=start_at, created=f"{days[1].isoformat()}T07:00:00Z",
        event_id="r5f3v-d1-07-miss", version="3.0", digest="3" * 64, risk_off=None, warn=None, fill_count=1,
    )
    st_v = RuntimeSummaryProjectionStore(path=str(tmp_path / "r5f3v.json"))
    for ev in [ev_v_d0, ev_v_d1, ev_v_d2, ev_v_d3, ev_v_d1_07_miss]:
        st_v.project_event(copy.deepcopy(ev))
    v_rows = {r["as_of"]: r for r in st_v.get(rt_val)["pool_risk_snapshots"]}
    assert v_rows[days[1].isoformat()]["equity_basis"] == "owner_valuation"
    assert v_rows[days[1].isoformat()]["drawdown_limit"] == 0.05
    assert v_rows[days[2].isoformat()]["drawdown_limit"] is None
    assert v_rows[days[3].isoformat()]["drawdown_limit"] == 0.05


def _current_release(monkeypatch, *builders):
    """Stamp snapshots as the paper runtime release that sends account facts only in snapshots does."""
    for name in builders:
        def stamped(*args, _build=globals()[name], **kwargs):
            event = _build(*args, **kwargs)
            if event["event_type"] == "runtime_state_snapshot":
                event["metadata"]["state_digest"] = event["event_id"]
            return event

        monkeypatch.setitem(globals(), name, stamped)


def test_round5_finding4_heartbeat_carry_forward_and_stale_unavail_unified(tmp_path, monkeypatch):
    """Codex R5 Finding 4: carry-forward heartbeat != same-day resolved; 04Z _unavail cleared by 06Z resolved."""
    _assume_account_coverage(monkeypatch)
    _current_release(monkeypatch, "_ladder_event")
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    dev_check = _load_daily_check()
    parent_check = _load_parent_acceptance_check()

    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = "rt-3252fa75"

    # Case 4A: d0 .05, d1 06Z plain heartbeat, d1 07Z _unavail, d2..19 .05 -> d1 None, no policy_unavailable.
    ev_d0 = _ladder_event(
        "idle", rt, 0, days[0], created=f"{days[0].isoformat()}T06:00:00Z",
        event_id="r5f4a-d0", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=0,
    )
    hb_d1 = {
        **_event("heartbeat", created_at=f"{days[1].isoformat()}T06:00:00Z"),
        "tenant_id": "default", "runtime_id": rt, "binding_id": "rtb-paper-001",
        "capital_pool_id": POOL, "event_id": "r5f4a-d1-hb", "metadata": {},
    }
    ev_d1_u = _unavail(
        _ladder_event(
            "idle", rt, 1, days[1], created=f"{days[1].isoformat()}T07:00:00Z",
            event_id="r5f4a-d1-u", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=0,
        ),
        reason="CapitalPoolReadError",
        created=f"{days[1].isoformat()}T07:00:00Z",
        event_id="r5f4a-d1-unavail",
    )
    rest = [
        _ladder_event(
            "idle", rt, i, d, created=f"{d.isoformat()}T06:00:00Z",
            event_id=f"r5f4a-d{i}", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=0,
        )
        for i, d in enumerate(days[2:], start=2)
    ]
    all_4a = [ev_d0, hb_d1, ev_d1_u, *rest]
    reader_4a = [ev_d0, ev_d1_u, *rest]  # #9448 excludes plain heartbeats.

    fresh_4a = RuntimeSummaryProjectionStore(path=str(tmp_path / "fresh-r5f4a.json"))
    for ev in all_4a:
        fresh_4a.project_event(copy.deepcopy(ev))
    f4a_served = fresh_4a.get(rt)
    f4a_d1 = f4a_served["pool_risk_snapshots"][1]
    assert f4a_d1["drawdown_limit"] is None
    assert f4a_d1["policy_ref"] == {"unavailable_reason": "CapitalPoolReadError"}
    assert "policy_unavailable" not in f4a_d1
    _assert_both_probes(
        monkeypatch, dev_check, parent_check, f4a_served,
        pool_policy.pool_health([], {}, f4a_served["pool_observations"], policy), days[-1],
        verdict="failed", exit_code=1,
    )

    legacy_4a = tmp_path / "legacy-r5f4a.json"
    _write_real_b9495a9d_summary(legacy_4a, all_4a)
    up_4a = RuntimeSummaryProjectionStore(path=str(legacy_4a))
    raw_4a = copy.deepcopy(next(iter(up_4a._summaries.values())))
    prs.record_replayed_ladder_events(
        raw_4a, reader_4a, verified_complete=True, verified_binding_ids=["rtb-paper-001"]
    )
    served_4a = prs.served_view(raw_4a)
    assert served_4a["pool_observations"] == f4a_served["pool_observations"]
    assert served_4a["pool_risk_snapshots"][1]["drawdown_limit"] is None
    assert "policy_unavailable" not in served_4a["pool_risk_snapshots"][1]

    # Same-day resolved (d1 01Z .05) + heartbeat + 07Z _unavail keeps .05 + policy_unavailable.
    ev_d1_01 = _ladder_event(
        "idle", rt, 1, days[1], created=f"{days[1].isoformat()}T01:00:00Z",
        event_id="r5f4a-d1-01", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=0,
    )
    fresh_res = RuntimeSummaryProjectionStore(path=str(tmp_path / "fresh-r5f4a-res.json"))
    for ev in [ev_d0, ev_d1_01, hb_d1, ev_d1_u, *rest]:
        fresh_res.project_event(copy.deepcopy(ev))
    fr_d1 = fresh_res.get(rt)["pool_risk_snapshots"][1]
    assert fr_d1["drawdown_limit"] == 0.05
    assert fr_d1["policy_unavailable"]["reason"] == "CapitalPoolReadError"

    # Case 4B: d1 04Z _unavail then d1 06Z resolved -> neither fresh nor replay keeps stale policy_unavailable.
    for mode in ("idle", "valuation"):
        rt_m = "rt-3252fa75" if mode == "idle" else "rt-paper-001"
        m_d0 = _ladder_event(
            mode, rt_m, 0, days[0], created=f"{days[0].isoformat()}T06:00:00Z",
            event_id=f"r5f4b-{mode}-d0", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
        )
        m_d1_04u = _unavail(
            _ladder_event(
                mode, rt_m, 1, days[1], created=f"{days[1].isoformat()}T04:00:00Z",
                event_id=f"r5f4b-{mode}-d1-04", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
            ),
            reason="CapitalPoolReadError",
            created=f"{days[1].isoformat()}T04:00:00Z",
            event_id=f"r5f4b-{mode}-d1-04u",
        )
        m_d1_06 = _ladder_event(
            mode, rt_m, 1, days[1], created=f"{days[1].isoformat()}T06:00:00Z",
            event_id=f"r5f4b-{mode}-d1-06", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
        )
        m_rest = [
            _ladder_event(
                mode, rt_m, i, d, created=f"{d.isoformat()}T06:00:00Z",
                event_id=f"r5f4b-{mode}-d{i}", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
            )
            for i, d in enumerate(days[2:], start=2)
        ]
        m_all = [m_d0, m_d1_04u, m_d1_06, *m_rest]
        f_m = RuntimeSummaryProjectionStore(path=str(tmp_path / f"fresh-r5f4b-{mode}.json"))
        for ev in m_all:
            f_m.project_event(copy.deepcopy(ev))
        fm_served = f_m.get(rt_m)
        assert fm_served["pool_risk_snapshots"][1]["drawdown_limit"] == 0.05
        assert fm_served["pool_risk_snapshots"][1].get("policy_unavailable") is None

        l_m_path = tmp_path / f"legacy-r5f4b-{mode}.json"
        _write_real_b9495a9d_summary(l_m_path, m_all)
        up_m = RuntimeSummaryProjectionStore(path=str(l_m_path))
        raw_m = copy.deepcopy(next(iter(up_m._summaries.values())))
        prs.record_replayed_ladder_events(
            raw_m, m_all, verified_complete=True, verified_binding_ids=["rtb-paper-001"]
        )
        sm_served = prs.served_view(raw_m)
        assert sm_served["pool_risk_snapshots"][1]["drawdown_limit"] == 0.05
        assert sm_served["pool_risk_snapshots"][1].get("policy_unavailable") is None
        assert sm_served["pool_observations"] == fm_served["pool_observations"]
        _assert_both_probes(
            monkeypatch, dev_check, parent_check, sm_served,
            pool_policy.pool_health([], {}, sm_served["pool_observations"], policy), days[-1],
            verdict="passed", exit_code=0,
        )


@pytest.mark.parametrize("mode", ["idle", "valuation"])
def test_round6_finding1_three_binding_per_event_retired_state(tmp_path, monkeypatch, mode):
    """Codex R6 Finding 1: A(00Z) -> B(07Z, missing) -> C(12/09 00Z) keeps d0 B/None on replay."""
    _assume_account_coverage(monkeypatch)
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    dev_check = _load_daily_check()
    parent_check = _load_parent_acceptance_check()

    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = "rt-3252fa75" if mode == "idle" else "rt-paper-001"
    eff_a = f"{days[0].isoformat()}T00:00:00Z"
    eff_b = f"{days[0].isoformat()}T07:00:00Z"
    eff_c = f"{days[1].isoformat()}T00:00:00Z"

    ev_a = _ladder_event(
        mode, rt, 0, days[0], binding="rtb-a", effective_at=eff_a,
        created=f"{days[0].isoformat()}T06:00:00Z", event_id=f"r6f1-{mode}-a",
        version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
    )
    ev_b = _ladder_event(
        mode, rt, 0, days[0], binding="rtb-b", effective_at=eff_b,
        created=f"{days[0].isoformat()}T08:00:00Z", event_id=f"r6f1-{mode}-b",
        version="3.0", digest="3" * 64, risk_off=None, warn=None, fill_count=1,
    )
    rest = [
        _ladder_event(
            mode, rt, i, d, binding="rtb-c", effective_at=eff_c,
            created=f"{d.isoformat()}T06:00:00Z", event_id=f"r6f1-{mode}-c{i}",
            version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
        )
        for i, d in enumerate(days[1:], start=1)
    ]
    all_events = [ev_a, ev_b, *rest]

    fresh = RuntimeSummaryProjectionStore(path=str(tmp_path / f"fresh-r6f1-{mode}.json"))
    for ev in all_events:
        fresh.project_event(copy.deepcopy(ev))
    fresh_served = fresh.get(rt)
    fresh_raw = next(iter(fresh._summaries.values()))
    assert fresh_raw[prs.ROWS_KEY][0]["_runtime_binding_id"] == "rtb-b"
    assert fresh_served["pool_risk_snapshots"][0]["drawdown_limit"] is None
    _assert_both_probes(
        monkeypatch, dev_check, parent_check, fresh_served,
        pool_policy.pool_health([], {}, fresh_served["pool_observations"], policy), days[-1],
        verdict="failed", exit_code=1,
    )

    legacy_path = tmp_path / f"legacy-r6f1-{mode}.json"
    _write_real_b9495a9d_summary(legacy_path, all_events)
    up = RuntimeSummaryProjectionStore(path=str(legacy_path))
    raw_up = copy.deepcopy(next(iter(up._summaries.values())))
    prs.record_replayed_ladder_events(
        raw_up,
        all_events,
        verified_complete=True,
        verified_binding_ids=["rtb-a", "rtb-b", "rtb-c"],
        binding_order=["rtb-a", "rtb-b", "rtb-c"],
        binding_effective_days={
            "rtb-a": days[0].isoformat(),
            "rtb-b": days[0].isoformat(),
            "rtb-c": days[1].isoformat(),
        },
        binding_effective_ats={"rtb-a": eff_a, "rtb-b": eff_b, "rtb-c": eff_c},
    )
    served_up = prs.served_view(raw_up)
    assert raw_up[prs.ROWS_KEY][0]["_runtime_binding_id"] == "rtb-b"
    assert served_up["pool_risk_snapshots"][0]["drawdown_limit"] is None
    assert served_up["pool_drawdown_ladder_history"]["history_complete"] is True
    assert served_up["pool_observations"] == fresh_served["pool_observations"]
    _assert_both_probes(
        monkeypatch, dev_check, parent_check, served_up,
        pool_policy.pool_health([], {}, served_up["pool_observations"], policy), days[-1],
        verdict="failed", exit_code=1,
    )

    # Retired binding A reclaiming d0 at 09Z after B takes over must still be rejected.
    ev_a_reclaim = _ladder_event(
        mode, rt, 0, days[0], binding="rtb-a", effective_at=eff_a,
        created=f"{days[0].isoformat()}T09:00:00Z", event_id=f"r6f1-{mode}-a-rec",
        version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
    )
    reclaim_events = [ev_a, ev_b, ev_a_reclaim, *rest]
    leg_rec = tmp_path / f"legacy-r6f1-rec-{mode}.json"
    _write_real_b9495a9d_summary(leg_rec, reclaim_events)
    up_rec = RuntimeSummaryProjectionStore(path=str(leg_rec))
    raw_rec = copy.deepcopy(next(iter(up_rec._summaries.values())))
    prs.record_replayed_ladder_events(
        raw_rec,
        reclaim_events,
        verified_complete=True,
        verified_binding_ids=["rtb-a", "rtb-b", "rtb-c"],
        binding_order=["rtb-a", "rtb-b", "rtb-c"],
        binding_effective_days={
            "rtb-a": days[0].isoformat(),
            "rtb-b": days[0].isoformat(),
            "rtb-c": days[1].isoformat(),
        },
        binding_effective_ats={"rtb-a": eff_a, "rtb-b": eff_b, "rtb-c": eff_c},
    )
    assert raw_rec[prs.ROWS_KEY][0]["_runtime_binding_id"] == "rtb-b"
    assert prs.served_view(raw_rec)["pool_risk_snapshots"][0]["drawdown_limit"] is None


@pytest.mark.parametrize("mode", ["idle", "valuation"])
def test_round6_finding2_catalog_validates_only_never_resurrects_rejected_rollover(tmp_path, monkeypatch, mode):
    """Codex R6 Finding 2: catalog effective_at never substitutes for missing per-event rollover proof."""
    _assume_account_coverage(monkeypatch)
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    dev_check = _load_daily_check()
    parent_check = _load_parent_acceptance_check()

    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = "rt-3252fa75" if mode == "idle" else "rt-paper-001"
    eff_a = f"{days[0].isoformat()}T00:00:00Z"
    eff_b = f"{days[0].isoformat()}T07:00:00Z"

    ev_a = _ladder_event(
        mode, rt, 0, days[0], binding="rtb-a", effective_at=eff_a,
        created=f"{days[0].isoformat()}T06:00:00Z", event_id=f"r6f2-{mode}-a",
        version="3.0", digest="3" * 64, risk_off=None, warn=None, fill_count=1,
    )
    ev_b_no_eff = _ladder_event(
        mode, rt, 0, days[0], binding="rtb-b", effective_at=None,
        created=f"{days[0].isoformat()}T08:00:00Z", event_id=f"r6f2-{mode}-b0",
        version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
    )
    for k in ("runtime_binding_effective_at", "binding_effective_at", "runtime_binding", "binding"):
        ev_b_no_eff["metadata"].pop(k, None)
    rest = [
        _ladder_event(
            mode, rt, i, d, binding="rtb-b", effective_at=eff_b,
            created=f"{d.isoformat()}T06:00:00Z", event_id=f"r6f2-{mode}-b{i}",
            version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
        )
        for i, d in enumerate(days[1:], start=1)
    ]
    all_events = [ev_a, ev_b_no_eff, *rest]

    fresh = RuntimeSummaryProjectionStore(path=str(tmp_path / f"fresh-r6f2-{mode}.json"))
    for ev in all_events:
        fresh.project_event(copy.deepcopy(ev))
    fresh_served = fresh.get(rt)
    fresh_raw = next(iter(fresh._summaries.values()))
    assert fresh_raw["projection_diagnostics"]["last_binding_rollover_rejection"]["reason"] == "candidate_binding_effective_at_missing"
    assert fresh_raw[prs.ROWS_KEY][0]["_runtime_binding_id"] == "rtb-a"
    assert fresh_served["pool_risk_snapshots"][0]["drawdown_limit"] is None
    assert fresh_served["pool_drawdown_ladder_history"]["first_ladder_day"] == days[1].isoformat()
    _assert_both_probes(
        monkeypatch, dev_check, parent_check, fresh_served,
        pool_policy.pool_health([], {}, fresh_served["pool_observations"], policy), days[-1],
        verdict="failed", exit_code=1,
    )

    legacy_path = tmp_path / f"legacy-r6f2-{mode}.json"
    _write_real_b9495a9d_summary(legacy_path, all_events)
    up = RuntimeSummaryProjectionStore(path=str(legacy_path))
    raw_up = copy.deepcopy(next(iter(up._summaries.values())))
    prs.record_replayed_ladder_events(
        raw_up,
        all_events,
        verified_complete=True,
        verified_binding_ids=["rtb-a", "rtb-b"],
        binding_order=["rtb-a", "rtb-b"],
        binding_effective_days={"rtb-a": days[0].isoformat(), "rtb-b": days[0].isoformat()},
        binding_effective_ats={"rtb-a": eff_a, "rtb-b": eff_b},
    )
    served_up = prs.served_view(raw_up)
    assert raw_up[prs.ROWS_KEY][0]["_runtime_binding_id"] == "rtb-a"
    assert served_up["pool_risk_snapshots"][0]["drawdown_limit"] is None
    assert served_up["pool_drawdown_ladder_history"]["first_ladder_day"] == days[1].isoformat()
    assert served_up["pool_observations"] == fresh_served["pool_observations"]
    _assert_both_probes(
        monkeypatch, dev_check, parent_check, served_up,
        pool_policy.pool_health([], {}, served_up["pool_observations"], policy), days[-1],
        verdict="failed", exit_code=1,
    )

    # If NO event of B carries rollover proof, catalog alone cannot prove completion.
    unprovable_rest = []
    for ev in rest:
        cp = copy.deepcopy(ev)
        for k in ("runtime_binding_effective_at", "binding_effective_at", "runtime_binding", "binding"):
            cp["metadata"].pop(k, None)
        unprovable_rest.append(cp)
    unprovable_events = [ev_a, ev_b_no_eff, *unprovable_rest]
    leg_unp = tmp_path / f"legacy-r6f2-unp-{mode}.json"
    _write_real_b9495a9d_summary(leg_unp, all_events)
    up_unp = RuntimeSummaryProjectionStore(path=str(leg_unp))
    raw_unp = copy.deepcopy(next(iter(up_unp._summaries.values())))
    prs.record_replayed_ladder_events(
        raw_unp,
        unprovable_events,
        verified_complete=True,
        verified_binding_ids=["rtb-a", "rtb-b"],
        binding_order=["rtb-a", "rtb-b"],
        binding_effective_days={"rtb-a": days[0].isoformat(), "rtb-b": days[0].isoformat()},
        binding_effective_ats={"rtb-a": eff_a, "rtb-b": eff_b},
    )
    served_unp = prs.served_view(raw_unp)
    assert served_unp["pool_drawdown_ladder_history"]["history_complete"] is False
    _assert_both_probes(
        monkeypatch, dev_check, parent_check, served_unp,
        pool_policy.pool_health([], {}, served_unp["pool_observations"], policy), days[-1],
        verdict="failed", exit_code=1,
    )


@pytest.mark.parametrize("mode", ["idle", "valuation"])
def test_round6_finding3_quarantine_rejects_resent_and_delayed_same_day_reads(tmp_path, monkeypatch, mode):
    """Codex R6 Finding 3: quarantined d0 resists resent/delayed 06Z .05 across restart."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    dev_check = _load_daily_check()
    parent_check = _load_parent_acceptance_check()

    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = "rt-3252fa75" if mode == "idle" else "rt-paper-001"
    ev_07z = _ladder_event(
        mode, rt, 0, days[0], created=f"{days[0].isoformat()}T07:00:00Z",
        event_id=f"r6f3-{mode}-07z", version="3.0", digest="3" * 64,
        risk_off=None, warn=None, fill_count=1,
    )
    ev_06z = _ladder_event(
        mode, rt, 0, days[0], created=f"{days[0].isoformat()}T06:00:00Z",
        event_id=f"r6f3-{mode}-06z", version="3.0", digest="3" * 64,
        risk_off=0.05, warn=0.025, fill_count=1,
    )
    rest = [
        _ladder_event(
            mode, rt, i, d, created=f"{d.isoformat()}T06:00:00Z",
            event_id=f"r6f3-{mode}-d{i}", version="3.0", digest="3" * 64,
            risk_off=0.05, warn=0.025, fill_count=1,
        )
        for i, d in enumerate(days[1:], start=1)
    ]

    # Case A: retained_only -> close & reopen -> resend 06Z + 19 days.
    p_a = tmp_path / f"legacy-r6f3a-{mode}.json"
    _write_real_b9495a9d_summary(p_a, [ev_07z, ev_06z])
    s1 = RuntimeSummaryProjectionStore(path=str(p_a))
    s1.backfill_pool_risk_ladder_history(None)
    s1.close()

    s2 = RuntimeSummaryProjectionStore(path=str(p_a))
    s2.project_event(copy.deepcopy(ev_06z))
    for ev in rest:
        s2.project_event(copy.deepcopy(ev))
    s2.close()

    served_a = RuntimeSummaryProjectionStore(path=str(p_a)).get(rt)
    assert served_a["pool_risk_snapshots"][0]["drawdown_limit"] is None
    assert all(r["drawdown_limit"] == 0.05 for r in served_a["pool_risk_snapshots"][1:])
    assert served_a["pool_drawdown_ladder_history"]["history_complete"] is False
    _assert_both_probes(
        monkeypatch, dev_check, parent_check, served_a,
        pool_policy.pool_health([], {}, served_a["pool_observations"], policy), days[-1],
        verdict="failed", exit_code=1,
    )

    # Case B: delayed 06Z sent AFTER d1..d19.
    p_b = tmp_path / f"legacy-r6f3b-{mode}.json"
    _write_real_b9495a9d_summary(p_b, [ev_07z, ev_06z])
    sb = RuntimeSummaryProjectionStore(path=str(p_b))
    sb.backfill_pool_risk_ladder_history(None)
    for ev in rest:
        sb.project_event(copy.deepcopy(ev))
    sb.project_event(copy.deepcopy(ev_06z))
    sb.close()
    served_b = RuntimeSummaryProjectionStore(path=str(p_b)).get(rt)
    assert served_b["pool_risk_snapshots"][0]["drawdown_limit"] is None
    assert all(r["drawdown_limit"] == 0.05 for r in served_b["pool_risk_snapshots"][1:])
    assert served_b["pool_drawdown_ladder_history"]["history_complete"] is False
    _assert_both_probes(
        monkeypatch, dev_check, parent_check, served_b,
        pool_policy.pool_health([], {}, served_b["pool_observations"], policy), days[-1],
        verdict="failed", exit_code=1,
    )

    # Case C: direct project_event(06Z) without running backfill first.
    p_c = tmp_path / f"legacy-r6f3c-{mode}.json"
    _write_real_b9495a9d_summary(p_c, [ev_07z, ev_06z])
    sc = RuntimeSummaryProjectionStore(path=str(p_c))
    sc.project_event(copy.deepcopy(ev_06z))
    for ev in rest:
        sc.project_event(copy.deepcopy(ev))
    sc.close()
    served_c = RuntimeSummaryProjectionStore(path=str(p_c)).get(rt)
    assert served_c["pool_risk_snapshots"][0]["drawdown_limit"] is None
    assert all(r["drawdown_limit"] == 0.05 for r in served_c["pool_risk_snapshots"][1:])
    assert served_c["pool_drawdown_ladder_history"]["history_complete"] is False
    _assert_both_probes(
        monkeypatch, dev_check, parent_check, served_c,
        pool_policy.pool_health([], {}, served_c["pool_observations"], policy), days[-1],
        verdict="failed", exit_code=1,
    )


def test_round6_finding4_verified_replay_clears_transient_quarantine_keeps_real_errors(tmp_path, monkeypatch):
    """Codex R6 Finding 4: retained_only -> restart -> verified=1 clears quarantine sentinel, keeps real errors."""
    _assume_account_coverage(monkeypatch)
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    dev_check = _load_daily_check()
    parent_check = _load_parent_acceptance_check()

    class _FakeCatalogStore:
        def __init__(self, by_id, catalog):
            self._by_id = by_id
            self._catalog = catalog

        def get_binding(self, bid):
            return self._by_id.get(bid)

        def list_by_pool(self, pool_id):
            return [b for b in self._catalog if b.get("capital_pool_id") == pool_id]

    def _catalog_for(events):
        bids = list(dict.fromkeys(e["binding_id"] for e in events))
        tenant_id = events[0]["tenant_id"]
        runtime_id = events[0]["runtime_id"]
        pool_id = events[0]["capital_pool_id"]
        catalog = []
        by_id = {}
        for i, bid in enumerate(bids):
            meta = {"tenant_id": tenant_id, "persona_id": f"persona-{pool_id}"}
            if i > 0:
                meta["replacement_kind"] = "forward"
                meta["replacement_parent_binding_id"] = bids[i - 1]
            item = {
                "binding_id": bid,
                "tenant_id": tenant_id,
                "runtime_id": runtime_id,
                "capital_pool_id": pool_id,
                "persona_id": f"persona-{pool_id}",
                "deployment_mode": "paper",
                "deployment_stage": "paper",
                "status": "retired" if i < len(bids) - 1 else "active",
                "metadata": meta,
            }
            if i < len(bids) - 1:
                item["replacement_binding_id"] = bids[i + 1]
            catalog.append(item)
            by_id[bid] = item
        return by_id, catalog

    for index in range(3):
        events = _hosted_shaped_history(index, True, fill_count=0)
        rt = events[0]["runtime_id"]
        pool_id = events[0]["capital_pool_id"]
        tenant_id = events[0]["tenant_id"]

        fresh = RuntimeSummaryProjectionStore(path=str(tmp_path / f"fresh-r6f4-{index}.json"))
        for ev in events:
            fresh.project_event(copy.deepcopy(ev))
        fresh_served = fresh.get(rt, tenant_id=tenant_id)
        assert fresh_served["pool_drawdown_ladder_history"]["pre_ladder_policy_errors"] is False
        fresh_health = pool_policy.pool_health([], {}, fresh_served["pool_observations"], policy)
        rep_d, code_d = _run_daily_main(monkeypatch, dev_check, fresh_served, fresh_health, date(2026, 12, 24))
        assert (rep_d["verdict"], code_d) == ("failed", 1), (rep_d, code_d)
        rep_p, code_p = _run_daily_main(monkeypatch, parent_check, fresh_served, fresh_health, date(2026, 12, 24))
        assert (rep_p["verdict"], code_p) == ("pending", 0), (rep_p, code_p)

        leg_path = tmp_path / f"legacy-r6f4-{index}.json"
        _write_real_b9495a9d_summary(leg_path, events)

        # Step 1: retained_only without inventory.
        class _RetainedReader:
            def pool_risk_ladder_events(self, *a, **k):
                return {"complete": False, "retained_events": events}

        s1 = RuntimeSummaryProjectionStore(path=str(leg_path))
        st1 = s1.backfill_pool_risk_ladder_history(_RetainedReader())
        assert st1["retained_only"] == 1
        s1.close()

        # Step 2: restart and run second retained_only (where legacy POLICY_KEY sentinel previously polluted error_without_day).
        s2 = RuntimeSummaryProjectionStore(path=str(leg_path))
        st2 = s2.backfill_pool_risk_ladder_history(_RetainedReader())
        assert st2["retained_only"] == 1
        s2.close()

        # Step 3: restart and run verified=1 with full independent inventory.
        by_id, catalog = _catalog_for(events)

        class _FullReader:
            def pool_risk_ladder_events(self, *a, **k):
                return {"complete": True, "events": events}

        s3 = RuntimeSummaryProjectionStore(path=str(leg_path))
        st3 = s3.backfill_pool_risk_ladder_history(
            _FullReader(),
            binding_store=_FakeCatalogStore(by_id, catalog),
            expected_event_inventory=lambda **k: {e["event_id"]: e["binding_id"] for e in events},
        )
        assert st3["verified"] == 1
        raw_after = next(iter(s3._summaries.values()))
        pool_ev = raw_after[prs.LADDER_EVIDENCE_KEY][pool_id]
        assert not pool_ev.get("error_without_day")
        served_after = s3.get(rt, tenant_id=tenant_id)
        assert served_after["pool_drawdown_ladder_history"]["history_complete"] is True
        assert served_after["pool_drawdown_ladder_history"]["pre_ladder_policy_errors"] is False
        assert served_after["pool_observations"] == fresh_served["pool_observations"]
        after_health = pool_policy.pool_health([], {}, served_after["pool_observations"], policy)
        rep_d, code_d = _run_daily_main(monkeypatch, dev_check, served_after, after_health, date(2026, 12, 24))
        assert (rep_d["verdict"], code_d) == ("failed", 1), (rep_d, code_d)
        rep_p, code_p = _run_daily_main(monkeypatch, parent_check, served_after, after_health, date(2026, 12, 24))
        assert (rep_p["verdict"], code_p) == ("pending", 0), (rep_p, code_p)

    # Real pre-ladder CapitalPoolReadError must still be preserved through retained_only -> verified=1.
    real_err_events = _hosted_shaped_history(0, True, fill_count=0)
    first_pre = copy.deepcopy(real_err_events[0])
    real_err_ev = _unavail(
        first_pre, reason="CapitalPoolReadError",
        created=first_pre["created_at"], event_id="r6f4-real-pre-err",
    )
    real_err_events = [real_err_ev, *real_err_events[1:]]
    rt_e = real_err_events[0]["runtime_id"]
    tenant_e = real_err_events[0]["tenant_id"]
    leg_e = tmp_path / "legacy-r6f4-real-err.json"
    _write_real_b9495a9d_summary(leg_e, real_err_events)

    class _RetErr:
        def pool_risk_ladder_events(self, *a, **k):
            return {"complete": False, "retained_events": real_err_events}

    se1 = RuntimeSummaryProjectionStore(path=str(leg_e))
    assert se1.backfill_pool_risk_ladder_history(_RetErr())["retained_only"] == 1
    se1.close()

    by_id_e, cat_e = _catalog_for(real_err_events)

    class _FullErr:
        def pool_risk_ladder_events(self, *a, **k):
            return {"complete": True, "events": real_err_events}

    se2 = RuntimeSummaryProjectionStore(path=str(leg_e))
    assert se2.backfill_pool_risk_ladder_history(
        _FullErr(),
        binding_store=_FakeCatalogStore(by_id_e, cat_e),
        expected_event_inventory=lambda **k: {e["event_id"]: e["binding_id"] for e in real_err_events},
    )["verified"] == 1
    served_e = se2.get(rt_e, tenant_id=tenant_e)
    assert served_e["pool_drawdown_ladder_history"]["pre_ladder_policy_errors"] is True
    err_health = pool_policy.pool_health([], {}, served_e["pool_observations"], policy)
    _assert_both_probes(
        monkeypatch, dev_check, parent_check, served_e, err_health,
        date(2026, 12, 24), verdict="failed", exit_code=1,
    )


@pytest.mark.parametrize("fill_count", [0, 1])
def test_round6_finding5_late_resolved_before_later_failure_recomputes_gap_day(tmp_path, fill_count, monkeypatch):
    """Codex R6 Finding 5: 12/09 04Z missing delivered last beats 12/09 07Z failure and clears 12/10."""
    _assume_account_coverage(monkeypatch)
    _current_release(monkeypatch, "_ladder_event")
    days = _trading_days_from(date(2026, 12, 8), 4)
    rt = "rt-3252fa75"
    start_at = f"{days[0].isoformat()}T00:00:00Z"

    ev_d0 = _ladder_event(
        "idle", rt, 0, days[0], effective_at=start_at, created=f"{days[0].isoformat()}T06:00:00Z",
        event_id=f"r6f5-fc{fill_count}-d0", version="3.0", digest="3" * 64,
        risk_off=0.05, warn=0.025, fill_count=fill_count,
    )
    ev_d1_04 = _ladder_event(
        "idle", rt, 1, days[1], effective_at=start_at, created=f"{days[1].isoformat()}T04:00:00Z",
        event_id=f"r6f5-fc{fill_count}-d1-04", version="3.0", digest="3" * 64,
        risk_off=None, warn=None, fill_count=fill_count,
    )
    ev_d1_07u = _unavail(
        _ladder_event(
            "idle", rt, 1, days[1], effective_at=start_at, created=f"{days[1].isoformat()}T07:00:00Z",
            event_id=f"r6f5-fc{fill_count}-d1-07", version="3.0", digest="3" * 64,
            risk_off=0.05, warn=0.025, fill_count=fill_count,
        ),
        reason="CapitalPoolReadError",
        created=f"{days[1].isoformat()}T07:00:00Z",
        event_id=f"r6f5-fc{fill_count}-d1-07u",
    )
    hb_d2 = {
        **_event("heartbeat", created_at=f"{days[2].isoformat()}T06:00:00Z"),
        "tenant_id": "default", "runtime_id": rt, "binding_id": "rtb-paper-001",
        "capital_pool_id": POOL, "event_id": f"r6f5-fc{fill_count}-d2-hb", "metadata": {},
    }
    ev_d3 = _ladder_event(
        "idle", rt, 3, days[3], effective_at=start_at, created=f"{days[3].isoformat()}T06:00:00Z",
        event_id=f"r6f5-fc{fill_count}-d3", version="3.0", digest="3" * 64,
        risk_off=0.05, warn=0.025, fill_count=fill_count,
    )

    chrono = [ev_d0, ev_d1_04, ev_d1_07u, hb_d2, ev_d3]
    late_04 = [ev_d0, ev_d1_07u, hb_d2, ev_d3, ev_d1_04]

    st_chrono = RuntimeSummaryProjectionStore(path=str(tmp_path / f"r6f5-chrono-{fill_count}.json"))
    for ev in chrono:
        st_chrono.project_event(copy.deepcopy(ev))
    sc = st_chrono.get(rt)
    assert [r["drawdown_limit"] for r in sc["pool_risk_snapshots"]] == [0.05, None, None, 0.05]
    assert sc["pool_risk_snapshots"][1]["policy_unavailable"]["reason"] == "CapitalPoolReadError"

    st_late = RuntimeSummaryProjectionStore(path=str(tmp_path / f"r6f5-late-{fill_count}.json"))
    for ev in late_04:
        st_late.project_event(copy.deepcopy(ev))
    sl = st_late.get(rt)
    assert [r["drawdown_limit"] for r in sl["pool_risk_snapshots"]] == [0.05, None, None, 0.05]
    assert sl["pool_risk_snapshots"][1]["policy_unavailable"]["reason"] == "CapitalPoolReadError"
    assert sl["pool_observations"] == sc["pool_observations"]

    leg_path = tmp_path / f"r6f5-leg-{fill_count}.json"
    _write_real_b9495a9d_summary(leg_path, late_04)
    up = RuntimeSummaryProjectionStore(path=str(leg_path))
    raw_up = copy.deepcopy(next(iter(up._summaries.values())))
    prs.record_replayed_ladder_events(
        raw_up, [ev_d0, ev_d1_07u, ev_d3, ev_d1_04],
        verified_complete=True, verified_binding_ids=["rtb-paper-001"],
    )
    su = prs.served_view(raw_up)
    assert [r["drawdown_limit"] for r in su["pool_risk_snapshots"]] == [0.05, None, None, 0.05]
    assert su["pool_risk_snapshots"][1]["policy_unavailable"]["reason"] == "CapitalPoolReadError"
    assert su["pool_observations"] == sc["pool_observations"]


@pytest.mark.parametrize("mode", ["idle", "valuation"])
def test_round6_finding6_same_digest_same_key_bidirectional_unavailable_sidecar(tmp_path, mode):
    """Codex R6 Finding 6: unify same-digest/same-key ordering and policy_unavailable side-car."""
    days = _trading_days_from(date(2026, 12, 8), 2)
    rt = "rt-3252fa75" if mode == "idle" else "rt-paper-001"
    ev_d0 = _ladder_event(
        mode, rt, 0, days[0], created=f"{days[0].isoformat()}T06:00:00Z",
        event_id=f"r6f6-{mode}-d0", version="3.0", digest="3" * 64,
        risk_off=0.05, warn=0.025, fill_count=1,
    )
    ev_06 = _ladder_event(
        mode, rt, 1, days[1], created=f"{days[1].isoformat()}T06:00:00Z",
        event_id=f"r6f6-{mode}-06", version="3.0", digest="3" * 64,
        risk_off=0.05, warn=0.025, fill_count=1,
    )
    ev_07u = _unavail(
        _ladder_event(
            mode, rt, 1, days[1], created=f"{days[1].isoformat()}T07:00:00Z",
            event_id=f"r6f6-{mode}-07", version="3.0", digest="3" * 64,
            risk_off=0.05, warn=0.025, fill_count=1,
        ),
        reason="CapitalPoolReadError",
        created=f"{days[1].isoformat()}T07:00:00Z",
        event_id=f"r6f6-{mode}-07u",
    )
    ev_08 = _ladder_event(
        mode, rt, 1, days[1], created=f"{days[1].isoformat()}T08:00:00Z",
        event_id=f"r6f6-{mode}-08", version="3.0", digest="3" * 64,
        risk_off=0.05, warn=0.025, fill_count=1,
    )

    # Case 1: 06Z .05 -> 07Z fail -> 08Z same .05 clears policy_unavailable on fresh & verified replay.
    seq1 = [ev_d0, ev_06, ev_07u, ev_08]
    f1 = RuntimeSummaryProjectionStore(path=str(tmp_path / f"r6f6-1f-{mode}.json"))
    for ev in seq1:
        f1.project_event(copy.deepcopy(ev))
    r1f = f1.get(rt)["pool_risk_snapshots"][1]
    assert r1f["drawdown_limit"] == 0.05
    assert r1f.get("policy_unavailable") is None

    l1 = tmp_path / f"r6f6-1l-{mode}.json"
    _write_real_b9495a9d_summary(l1, seq1)
    up1 = RuntimeSummaryProjectionStore(path=str(l1))
    raw1 = copy.deepcopy(next(iter(up1._summaries.values())))
    prs.record_replayed_ladder_events(raw1, seq1, verified_complete=True, verified_binding_ids=["rtb-paper-001"])
    r1u = prs.served_view(raw1)["pool_risk_snapshots"][1]
    assert r1u["drawdown_limit"] == 0.05
    assert r1u.get("policy_unavailable") is None

    # Case 2: reverse 08Z .05 -> 07Z fail does NOT attach stale 07Z failure.
    seq2 = [ev_d0, ev_08, ev_07u]
    f2 = RuntimeSummaryProjectionStore(path=str(tmp_path / f"r6f6-2f-{mode}.json"))
    for ev in seq2:
        f2.project_event(copy.deepcopy(ev))
    r2f = f2.get(rt)["pool_risk_snapshots"][1]
    assert r2f["drawdown_limit"] == 0.05
    assert r2f.get("policy_unavailable") is None

    l2 = tmp_path / f"r6f6-2l-{mode}.json"
    _write_real_b9495a9d_summary(l2, seq2)
    up2 = RuntimeSummaryProjectionStore(path=str(l2))
    raw2 = copy.deepcopy(next(iter(up2._summaries.values())))
    prs.record_replayed_ladder_events(raw2, seq2, verified_complete=True, verified_binding_ids=["rtb-paper-001"])
    r2u = prs.served_view(raw2)["pool_risk_snapshots"][1]
    assert r2u["drawdown_limit"] == 0.05
    assert r2u.get("policy_unavailable") is None

    # Case 3: reverse 07Z fail -> 06Z .05 preserves newer 07Z failure on policy_unavailable.
    seq3 = [ev_d0, ev_07u, ev_06]
    f3 = RuntimeSummaryProjectionStore(path=str(tmp_path / f"r6f6-3f-{mode}.json"))
    for ev in seq3:
        f3.project_event(copy.deepcopy(ev))
    r3f = f3.get(rt)["pool_risk_snapshots"][1]
    assert r3f["drawdown_limit"] == 0.05
    assert r3f["policy_unavailable"]["reason"] == "CapitalPoolReadError"
    assert r3f["policy_unavailable"]["observed_at"] == f"{days[1].isoformat()}T07:00:00Z"

    l3 = tmp_path / f"r6f6-3l-{mode}.json"
    _write_real_b9495a9d_summary(l3, seq3)
    up3 = RuntimeSummaryProjectionStore(path=str(l3))
    raw3 = copy.deepcopy(next(iter(up3._summaries.values())))
    prs.record_replayed_ladder_events(raw3, seq3, verified_complete=True, verified_binding_ids=["rtb-paper-001"])
    r3u = prs.served_view(raw3)["pool_risk_snapshots"][1]
    assert r3u["drawdown_limit"] == 0.05
    assert r3u["policy_unavailable"]["reason"] == "CapitalPoolReadError"
    assert r3u["policy_unavailable"]["observed_at"] == f"{days[1].isoformat()}T07:00:00Z"


@pytest.mark.parametrize("mode", ["idle", "valuation"])
@pytest.mark.parametrize("late_mode", ["idle", "valuation"])
def test_round7_finding1_legacy_missing_limits_protected_across_ranks_resends_and_restarts(
    tmp_path, monkeypatch, mode, late_mode
):
    """Codex R7 Finding 1: legacy b9495a9d missing-limit row stays quarantined across ranks, resends & restarts."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    dev_check = _load_daily_check()
    parent_check = _load_parent_acceptance_check()

    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r7f1-{mode}-{late_mode}"
    ev_07z = _ladder_event(
        mode, rt, 0, days[0], created=f"{days[0].isoformat()}T07:00:00Z",
        event_id=f"r7f1-{mode}-{late_mode}-07z", version="3.0", digest="3" * 64,
        risk_off=None, warn=None, fill_count=1,
    )
    rest = [
        _ladder_event(
            mode, rt, i, d, created=f"{d.isoformat()}T06:00:00Z",
            event_id=f"r7f1-{mode}-{late_mode}-d{i}", version="3.0", digest="3" * 64,
            risk_off=0.05, warn=0.025, fill_count=1,
        )
        for i, d in enumerate(days[1:], start=1)
    ]
    ev_06z = _ladder_event(
        late_mode, rt, 0, days[0], created=f"{days[0].isoformat()}T06:00:00Z",
        event_id=f"r7f1-{mode}-{late_mode}-06z", version="3.0", digest="3" * 64,
        risk_off=0.05, warn=0.025, fill_count=1,
    )
    ev_06z_resend = copy.deepcopy(ev_06z)
    ev_06z_resend["event_id"] = f"r7f1-{mode}-{late_mode}-06z-resend"

    legacy_path = tmp_path / f"legacy-r7f1-{mode}-{late_mode}.json"
    _write_real_b9495a9d_summary(legacy_path, [ev_07z])

    s1 = RuntimeSummaryProjectionStore(path=str(legacy_path))
    st1 = s1.backfill_pool_risk_ladder_history(None)
    assert st1["incomplete"] == 1
    assert s1.get(rt)["pool_risk_snapshots"][0]["drawdown_limit"] is None
    assert prs.drawdown_ladder_history(next(iter(s1._summaries.values())))["history_complete"] is False
    s1.close()

    s2 = RuntimeSummaryProjectionStore(path=str(legacy_path))
    for ev in rest:
        s2.project_event(copy.deepcopy(ev))
    s2.project_event(copy.deepcopy(ev_06z))
    s2.project_event(copy.deepcopy(ev_06z_resend))
    s2.close()

    s3 = RuntimeSummaryProjectionStore(path=str(legacy_path))
    s3.backfill_pool_risk_ladder_history(None)
    served = s3.get(rt)
    snaps = served["pool_risk_snapshots"]
    assert len(snaps) == 20
    assert snaps[0]["drawdown_limit"] is None
    assert all(r["drawdown_limit"] == 0.05 for r in snaps[1:])
    assert served["pool_drawdown_ladder_history"]["history_complete"] is False
    health = pool_policy.pool_health([], {}, served["pool_observations"], policy)
    _assert_both_probes(monkeypatch, dev_check, parent_check, served, health, days[-1],
                        verdict="failed", exit_code=1)
    s3.close()


@pytest.mark.parametrize("variant", ["unavailable_reason", "missing_account_facts", "non_empty_positions"])
def test_round7_finding2_cross_binding_unlabelled_row_refuses_to_borrow_b_policy(
    tmp_path, monkeypatch, variant
):
    """Codex R7 Finding 2: unlabelled A row must never borrow B's 0.05 across ambiguous rollover."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    dev_check = _load_daily_check()
    parent_check = _load_parent_acceptance_check()

    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r7f2-{variant}"
    eff_a = f"{days[0].isoformat()}T00:00:00Z"
    eff_b = f"{days[0].isoformat()}T07:00:00Z"
    ev_a = _ladder_event(
        "idle", rt, 0, days[0], binding="rtb-a", effective_at=eff_a,
        created=f"{days[0].isoformat()}T04:00:00Z", event_id=f"r7f2-{variant}-a",
        version="3.0", digest="3" * 64, risk_off=None, warn=None, fill_count=1,
    )
    hb = {
        **_event("heartbeat", created_at=f"{days[0].isoformat()}T06:00:00Z"),
        "tenant_id": "default", "runtime_id": rt, "binding_id": "rtb-a",
        "capital_pool_id": POOL, "event_id": f"r7f2-{variant}-hb",
    }
    hb["metadata"] = {
        **(hb.get("metadata") or {}),
        "runtime_binding_id": "rtb-a",
        "runtime_binding_effective_at": eff_a,
    }
    ev_b0 = _ladder_event(
        "idle", rt, 0, days[0], binding="rtb-b", effective_at=eff_b,
        created=f"{days[0].isoformat()}T08:00:00Z", event_id=f"r7f2-{variant}-b0",
        version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
    )
    if variant == "unavailable_reason":
        ev_b0["metadata"]["account_facts"] = {"unavailable_reason": "LedgerError"}
    elif variant == "missing_account_facts":
        ev_b0["metadata"].pop("account_facts", None)
    else:
        ev_b0["metadata"]["account_facts"]["positions"] = [{"symbol": "2330", "quantity": 100}]
    rest = [
        _ladder_event(
            "idle", rt, i, d, binding="rtb-b", effective_at=eff_b,
            created=f"{d.isoformat()}T06:00:00Z", event_id=f"r7f2-{variant}-d{i}",
            version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
        )
        for i, d in enumerate(days[1:], start=1)
    ]
    all_ev = [ev_a, hb, ev_b0, *rest]
    # #9448 reader excludes the policy-less heartbeat.
    reader_ev = [ev_a, ev_b0, *rest]

    fresh = RuntimeSummaryProjectionStore(path=str(tmp_path / f"fresh-r7f2-{variant}.json"))
    for ev in all_ev:
        fresh.project_event(copy.deepcopy(ev))
    fresh_served = fresh.get(rt)
    assert len(fresh_served["pool_risk_snapshots"]) == 20
    assert fresh_served["pool_risk_snapshots"][0]["drawdown_limit"] is None
    fresh_raw = next(iter(fresh._summaries.values()))
    assert fresh_raw[prs.ROWS_KEY][0]["_runtime_binding_id"] == "rtb-a"
    fresh_health = pool_policy.pool_health([], {}, fresh_served["pool_observations"], policy)
    _assert_both_probes(monkeypatch, dev_check, parent_check, fresh_served, fresh_health, days[-1],
                        verdict="failed", exit_code=1)
    fresh.close()

    legacy_path = tmp_path / f"legacy-r7f2-{variant}.json"
    _write_real_b9495a9d_summary(legacy_path, all_ev)

    class _Reader:
        def pool_risk_ladder_events(self, *a, **k):
            return {"complete": True, "events": reader_ev}

    class _Catalog:
        def __init__(self):
            self.by_id = {
                "rtb-a": {
                    "binding_id": "rtb-a", "tenant_id": "default", "runtime_id": rt,
                    "capital_pool_id": POOL, "persona_id": "p1", "deployment_mode": "paper",
                    "deployment_stage": "paper", "status": "retired", "effective_at": eff_a,
                    "replacement_binding_id": "rtb-b",
                    "metadata": {"tenant_id": "default", "persona_id": "p1"},
                },
                "rtb-b": {
                    "binding_id": "rtb-b", "tenant_id": "default", "runtime_id": rt,
                    "capital_pool_id": POOL, "persona_id": "p1", "deployment_mode": "paper",
                    "deployment_stage": "paper", "status": "active", "effective_at": eff_b,
                    "metadata": {
                        "tenant_id": "default", "persona_id": "p1",
                        "replacement_kind": "forward", "replacement_parent_binding_id": "rtb-a",
                    },
                },
            }

        def get_binding(self, bid):
            return self.by_id.get(bid)

        def list_by_pool(self, _pid):
            return list(self.by_id.values())

    up = RuntimeSummaryProjectionStore(path=str(legacy_path))
    stats = up.backfill_pool_risk_ladder_history(
        _Reader(),
        binding_store=_Catalog(),
        expected_event_inventory=lambda **_k: {e["event_id"]: e["binding_id"] for e in reader_ev},
    )
    assert stats["verified"] == 0
    assert stats["incomplete"] == 1
    up_served = up.get(rt)
    assert len(up_served["pool_risk_snapshots"]) == 20
    assert up_served["pool_risk_snapshots"][0]["drawdown_limit"] is None
    assert up_served["pool_drawdown_ladder_history"]["history_complete"] is False
    up_health = pool_policy.pool_health([], {}, up_served["pool_observations"], policy)
    _assert_both_probes(monkeypatch, dev_check, parent_check, up_served, up_health, days[-1],
                        verdict="failed", exit_code=1)
    up.close()


@pytest.mark.parametrize(
    "case_name,expected_unavail",
    [
        ("pnl_fail_06_idle_05_07", None),
        ("idle_05_06_pnl_fail_07", {"reason": "CapitalPoolReadError", "observed_at": "2026-12-09T07:00:00Z"}),
        ("pnl_05_06_idle_fail_07", {"reason": "CapitalPoolReadError", "observed_at": "2026-12-09T07:00:00Z"}),
        ("idle_fail_06_pnl_05_07", None),
        ("pnl_no_pol_06_idle_05_07", None),
        ("idle_05_06_pnl_no_pol_07", {"reason": "risk_policy_facts_missing", "observed_at": "2026-12-09T07:00:00Z"}),
        ("pnl_05_06_idle_no_pol_07", None),
        ("day0_pnl_05_06_idle_no_pol_07", None),
    ],
)
def test_round7_finding3_rank1_rank2_cross_permutations_and_missing_facts(
    tmp_path, monkeypatch, case_name, expected_unavail
):
    """Codex R7 Finding 3: rank 1/2 policy merge & sidecar converge across orders and replay."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    dev_check = _load_daily_check()
    parent_check = _load_parent_acceptance_check()

    def _strip_pol(ev):
        ev = copy.deepcopy(ev)
        ev["metadata"].pop("risk_policy_facts", None)
        return ev

    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r7f3-{case_name}"
    if case_name == "day0_pnl_05_06_idle_no_pol_07":
        e1 = _ladder_event(
            "valuation", rt, 0, days[0], created=f"{days[0].isoformat()}T06:00:00Z",
            event_id=f"r7f3-{case_name}-e1", version="3.0", digest="3" * 64,
            risk_off=0.05, warn=0.025, fill_count=1,
        )
        e2 = _strip_pol(_ladder_event(
            "idle", rt, 0, days[0], created=f"{days[0].isoformat()}T07:00:00Z",
            event_id=f"r7f3-{case_name}-e2", version="3.0", digest="3" * 64,
            risk_off=0.05, warn=0.025, fill_count=1,
        ))
        prefix = []
        rest = [
            _ladder_event(
                "idle", rt, i, d, created=f"{d.isoformat()}T06:00:00Z",
                event_id=f"r7f3-{case_name}-d{i}", version="3.0", digest="3" * 64,
                risk_off=0.05, warn=0.025, fill_count=1,
            )
            for i, d in enumerate(days[1:], start=1)
        ]
        target_idx = 0
    else:
        ev_d0 = _ladder_event(
            "idle", rt, 0, days[0], created=f"{days[0].isoformat()}T06:00:00Z",
            event_id=f"r7f3-{case_name}-d0", version="3.0", digest="3" * 64,
            risk_off=0.05, warn=0.025, fill_count=1,
        )
        rest = [
            _ladder_event(
                "idle", rt, i, d, created=f"{d.isoformat()}T06:00:00Z",
                event_id=f"r7f3-{case_name}-d{i}", version="3.0", digest="3" * 64,
                risk_off=0.05, warn=0.025, fill_count=1,
            )
            for i, d in enumerate(days[2:], start=2)
        ]
        prefix = [ev_d0]
        target_idx = 1
        d1 = days[1]
        if case_name == "pnl_fail_06_idle_05_07":
            e1 = _unavail(_ladder_event("valuation", rt, 1, d1, created=f"{d1}T06:00:00Z", event_id=f"r7f3-{case_name}-e1", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1), reason="CapitalPoolReadError", created=f"{d1}T06:00:00Z", event_id=f"r7f3-{case_name}-e1")
            e2 = _ladder_event("idle", rt, 1, d1, created=f"{d1}T07:00:00Z", event_id=f"r7f3-{case_name}-e2", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1)
        elif case_name == "idle_05_06_pnl_fail_07":
            e1 = _ladder_event("idle", rt, 1, d1, created=f"{d1}T06:00:00Z", event_id=f"r7f3-{case_name}-e1", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1)
            e2 = _unavail(_ladder_event("valuation", rt, 1, d1, created=f"{d1}T07:00:00Z", event_id=f"r7f3-{case_name}-e2", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1), reason="CapitalPoolReadError", created=f"{d1}T07:00:00Z", event_id=f"r7f3-{case_name}-e2")
        elif case_name == "pnl_05_06_idle_fail_07":
            e1 = _ladder_event("valuation", rt, 1, d1, created=f"{d1}T06:00:00Z", event_id=f"r7f3-{case_name}-e1", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1)
            e2 = _unavail(_ladder_event("idle", rt, 1, d1, created=f"{d1}T07:00:00Z", event_id=f"r7f3-{case_name}-e2", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1), reason="CapitalPoolReadError", created=f"{d1}T07:00:00Z", event_id=f"r7f3-{case_name}-e2")
        elif case_name == "idle_fail_06_pnl_05_07":
            e1 = _unavail(_ladder_event("idle", rt, 1, d1, created=f"{d1}T06:00:00Z", event_id=f"r7f3-{case_name}-e1", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1), reason="CapitalPoolReadError", created=f"{d1}T06:00:00Z", event_id=f"r7f3-{case_name}-e1")
            e2 = _ladder_event("valuation", rt, 1, d1, created=f"{d1}T07:00:00Z", event_id=f"r7f3-{case_name}-e2", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1)
        elif case_name == "pnl_no_pol_06_idle_05_07":
            e1 = _strip_pol(_ladder_event("valuation", rt, 1, d1, created=f"{d1}T06:00:00Z", event_id=f"r7f3-{case_name}-e1", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1))
            e2 = _ladder_event("idle", rt, 1, d1, created=f"{d1}T07:00:00Z", event_id=f"r7f3-{case_name}-e2", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1)
        elif case_name == "idle_05_06_pnl_no_pol_07":
            e1 = _ladder_event("idle", rt, 1, d1, created=f"{d1}T06:00:00Z", event_id=f"r7f3-{case_name}-e1", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1)
            e2 = _strip_pol(_ladder_event("valuation", rt, 1, d1, created=f"{d1}T07:00:00Z", event_id=f"r7f3-{case_name}-e2", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1))
        elif case_name == "pnl_05_06_idle_no_pol_07":
            e1 = _ladder_event("valuation", rt, 1, d1, created=f"{d1}T06:00:00Z", event_id=f"r7f3-{case_name}-e1", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1)
            e2 = _strip_pol(_ladder_event("idle", rt, 1, d1, created=f"{d1}T07:00:00Z", event_id=f"r7f3-{case_name}-e2", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1))
        else:
            raise AssertionError(case_name)

    results = []
    for order_name, seq in (("fwd", [*prefix, e1, e2, *rest]), ("rev", [*prefix, e2, e1, *rest])):
        fresh = RuntimeSummaryProjectionStore(path=str(tmp_path / f"f-{case_name}-{order_name}.json"))
        for ev in seq:
            fresh.project_event(copy.deepcopy(ev))
        f_served = fresh.get(rt)
        fresh.close()

        leg_path = tmp_path / f"l-{case_name}-{order_name}.json"
        _write_real_b9495a9d_summary(leg_path, seq)
        # Match #9448 reader contract: include runtime_state_snapshot/pnl_snapshot/drawdown_snapshot
        # (even without risk_policy_facts) and policy-bearing events; exclude plain heartbeats.
        reader_ev = [
            e for e in seq
            if e.get("event_type") in ("runtime_state_snapshot", "pnl_snapshot", "drawdown_snapshot")
            or "risk_policy_facts" in (e.get("metadata") or {})
        ]
        up = RuntimeSummaryProjectionStore(path=str(leg_path))
        raw = copy.deepcopy(next(iter(up._summaries.values())))
        prs.record_replayed_ladder_events(
            raw, reader_ev, verified_complete=True, verified_binding_ids=["rtb-paper-001"]
        )
        u_served = prs.served_view(raw)
        up.close()
        results.append((f"{order_name}-fresh", f_served))
        results.append((f"{order_name}-up", u_served))

    ref_name, ref_served = results[0]
    for label, served in results:
        row = served["pool_risk_snapshots"][target_idx]
        assert row["drawdown_limit"] == 0.05, (label, row)
        assert row.get("policy_unavailable") == expected_unavail, (label, row)
        assert served["pool_observations"] == ref_served["pool_observations"], (label, ref_name)
        assert served["pool_drawdown_ladder_history"] == ref_served["pool_drawdown_ladder_history"], (label, ref_name)
        health = pool_policy.pool_health([], {}, served["pool_observations"], policy)
        _assert_both_probes(monkeypatch, dev_check, parent_check, served, health, days[-1],
                            verdict="passed", exit_code=0)


class _ReaderEvents(list):
    """What the reader's history returns, with everything the database ``held`` behind it."""


def _r8_reader_events(seq):
    """Exact #9448 reader contract: snapshots + policy-bearing events, excluding plain heartbeats."""
    events = _ReaderEvents(
        e for e in seq
        if e.get("event_type") in ("runtime_state_snapshot", "pnl_snapshot", "drawdown_snapshot")
        or "risk_policy_facts" in (e.get("metadata") or {})
    )
    events.held = list(seq)
    return events


def _r8_catalog(rt, events, *, eff_by_bid=None, pool=POOL, tenant="tenant-dev"):
    by_id = {}
    for ev in events:
        bid = ev["binding_id"]
        if bid in by_id:
            continue
        by_id[bid] = {
            "binding_id": bid,
            "tenant_id": tenant,
            "runtime_id": rt,
            "capital_pool_id": pool,
            "persona_id": "p1",
            "deployment_mode": "paper",
            "deployment_stage": "paper",
            "status": "active",
            "effective_at": (eff_by_bid or {}).get(bid),
            "metadata": {"tenant_id": tenant, "persona_id": "p1"},
        }
    bids = list(by_id)
    for i, bid in enumerate(bids):
        if i + 1 < len(bids):
            by_id[bid]["status"] = "retired"
            by_id[bid]["replacement_binding_id"] = bids[i + 1]
        if i > 0:
            by_id[bid]["metadata"]["replacement_kind"] = "forward"
            by_id[bid]["metadata"]["replacement_parent_binding_id"] = bids[i - 1]

    class _Catalog:
        def get_binding(self, bid):
            return by_id.get(bid)

        def list_by_pool(self, _pid):
            return list(by_id.values())

    return _Catalog()


def _r8_reader(reader_ev):
    class _Reader:
        def pool_risk_ladder_events(self, *a, order_event_ids=(), **k):
            result = {"complete": True, "events": reader_ev}
            if order_event_ids:  # the reader also fetches, by name, events its history leaves out
                listed = {e["event_id"] for e in reader_ev}
                result["order_anchors"] = [
                    {"event_id": e["event_id"], "created_at": e["created_at"], "event_type": e["event_type"],
                     "binding_id": e.get("binding_id"), "omissible": True}
                    for e in getattr(reader_ev, "held", ())
                    if e["event_id"] in order_event_ids and e["event_id"] not in listed
                ]
            return result

    return _Reader()


@pytest.mark.parametrize("mode", ["idle", "valuation"])
def test_round8_finding1a_omitted_heartbeat_rollover_never_uses_retired_a_policy(
    tmp_path, monkeypatch, mode
):
    """Codex R8 Finding 1A: omitted plain B heartbeat must not drop B 08Z or reuse A .05."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    dev_check = _load_daily_check()
    parent_check = _load_parent_acceptance_check()

    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r8f1a-{mode}"
    eff_a = f"{days[0].isoformat()}T00:00:00Z"
    eff_b = f"{days[0].isoformat()}T07:00:00Z"
    ev_a = _ladder_event(
        mode, rt, 0, days[0], binding="rtb-a", tenant="tenant-dev", effective_at=eff_a,
        created=f"{days[0].isoformat()}T06:00:00Z", event_id=f"r8f1a-{mode}-a",
        version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
    )
    hb_b = {
        **_event("heartbeat", created_at=eff_b),
        "tenant_id": "tenant-dev", "runtime_id": rt, "binding_id": "rtb-b",
        "capital_pool_id": POOL, "event_id": f"r8f1a-{mode}-b-hb",
    }
    hb_b["metadata"] = {
        **(hb_b.get("metadata") or {}),
        "runtime_binding_id": "rtb-b",
        "runtime_binding_effective_at": eff_b,
    }
    ev_b0 = _ladder_event(
        mode, rt, 0, days[0], binding="rtb-b", tenant="tenant-dev", effective_at=None,
        created=f"{days[0].isoformat()}T08:00:00Z", event_id=f"r8f1a-{mode}-b0",
        version="3.0", digest="3" * 64, risk_off=None, warn=None, fill_count=1,
    )
    for k in ("runtime_binding_effective_at", "binding_effective_at", "runtime_binding", "binding"):
        ev_b0["metadata"].pop(k, None)
    rest = [
        _ladder_event(
            mode, rt, i, d, binding="rtb-b", tenant="tenant-dev", effective_at=eff_b,
            created=f"{d.isoformat()}T06:00:00Z", event_id=f"r8f1a-{mode}-d{i}",
            version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
        )
        for i, d in enumerate(days[1:], start=1)
    ]
    all_ev = [ev_a, hb_b, ev_b0, *rest]
    reader_ev = _r8_reader_events(all_ev)
    assert hb_b not in reader_ev

    fresh = RuntimeSummaryProjectionStore(path=str(tmp_path / f"fresh-r8f1a-{mode}.json"))
    for ev in all_ev:
        fresh.project_event(copy.deepcopy(ev))
    fresh_served = fresh.get(rt, tenant_id="tenant-dev")
    assert fresh_served["pool_risk_snapshots"][0]["drawdown_limit"] is None
    fresh_health = pool_policy.pool_health([], {}, fresh_served["pool_observations"], policy)
    _assert_both_probes(monkeypatch, dev_check, parent_check, fresh_served, fresh_health, days[-1],
                        verdict="failed", exit_code=1)
    fresh.close()

    legacy_path = tmp_path / f"legacy-r8f1a-{mode}.json"
    _write_real_b9495a9d_summary(legacy_path, all_ev)
    up = RuntimeSummaryProjectionStore(path=str(legacy_path))
    catalog = _r8_catalog(rt, reader_ev, eff_by_bid={"rtb-a": eff_a, "rtb-b": eff_b})
    stats = up.backfill_pool_risk_ladder_history(
        _r8_reader(reader_ev),
        binding_store=catalog,
        expected_event_inventory=lambda **_k: {e["event_id"]: e["binding_id"] for e in reader_ev},
    )
    assert stats["verified"] == 0
    assert stats["incomplete"] == 1
    up.close()

    up2 = RuntimeSummaryProjectionStore(path=str(legacy_path))
    up2.backfill_pool_risk_ladder_history(
        _r8_reader(reader_ev),
        binding_store=catalog,
        expected_event_inventory=lambda **_k: {e["event_id"]: e["binding_id"] for e in reader_ev},
    )
    up_served = up2.get(rt, tenant_id="tenant-dev")
    assert up_served["pool_risk_snapshots"][0]["drawdown_limit"] is None
    assert up_served["pool_drawdown_ladder_history"]["history_complete"] is False
    up_health = pool_policy.pool_health([], {}, up_served["pool_observations"], policy)
    _assert_both_probes(monkeypatch, dev_check, parent_check, up_served, up_health, days[-1],
                        verdict="failed", exit_code=1)
    up2.close()


def test_round8_finding1b_warmup_variant_preserves_first_ladder_day_and_fails_both_probes(
    tmp_path, monkeypatch
):
    """Codex R8 Finding 1B: omitted B 03Z heartbeat must not drop B 04Z v3 .05 evidence."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    dev_check = _load_daily_check()
    parent_check = _load_parent_acceptance_check()

    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = "rt-r8f1b-warmup"
    eff_a = f"{days[0].isoformat()}T00:00:00Z"
    eff_b = f"{days[0].isoformat()}T03:00:00Z"
    ev_a = _ladder_event(
        "idle", rt, 0, days[0], binding="rtb-a", tenant="tenant-dev", effective_at=eff_a,
        created=f"{days[0].isoformat()}T02:00:00Z", event_id="r8f1b-a",
        version="2.0", digest="2" * 64, risk_off=None, warn=None, fill_count=1,
    )
    hb_b = {
        **_event("heartbeat", created_at=eff_b),
        "tenant_id": "tenant-dev", "runtime_id": rt, "binding_id": "rtb-b",
        "capital_pool_id": POOL, "event_id": "r8f1b-b-hb",
    }
    hb_b["metadata"] = {
        **(hb_b.get("metadata") or {}),
        "runtime_binding_id": "rtb-b",
        "runtime_binding_effective_at": eff_b,
    }
    ev_b04 = _ladder_event(
        "idle", rt, 0, days[0], binding="rtb-b", tenant="tenant-dev", effective_at=None,
        created=f"{days[0].isoformat()}T04:00:00Z", event_id="r8f1b-b04",
        version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
    )
    for k in ("runtime_binding_effective_at", "binding_effective_at", "runtime_binding", "binding"):
        ev_b04["metadata"].pop(k, None)
    ev_b06 = _ladder_event(
        "idle", rt, 0, days[0], binding="rtb-b", tenant="tenant-dev", effective_at=eff_b,
        created=f"{days[0].isoformat()}T06:00:00Z", event_id="r8f1b-b06",
        version="2.0", digest="2" * 64, risk_off=None, warn=None, fill_count=1,
    )
    rest = [
        _ladder_event(
            "idle", rt, i, d, binding="rtb-b", tenant="tenant-dev", effective_at=eff_b,
            created=f"{d.isoformat()}T06:00:00Z", event_id=f"r8f1b-d{i}",
            version="2.0" if i < 6 else "3.0",
            digest=("2" if i < 6 else "3") * 64,
            risk_off=None if i < 6 else 0.05,
            warn=None if i < 6 else 0.025,
            fill_count=1,
        )
        for i, d in enumerate(days[1:], start=1)
    ]
    all_ev = [ev_a, hb_b, ev_b04, ev_b06, *rest]
    reader_ev = _r8_reader_events(all_ev)
    assert hb_b not in reader_ev

    fresh = RuntimeSummaryProjectionStore(path=str(tmp_path / "fresh-r8f1b.json"))
    for ev in all_ev:
        fresh.project_event(copy.deepcopy(ev))
    fresh_served = fresh.get(rt, tenant_id="tenant-dev")
    assert fresh_served["pool_drawdown_ladder_history"]["first_ladder_day"] == days[0].isoformat()
    fresh_health = pool_policy.pool_health([], {}, fresh_served["pool_observations"], policy)
    _assert_both_probes(monkeypatch, dev_check, parent_check, fresh_served, fresh_health, days[-1],
                        verdict="failed", exit_code=1)
    fresh.close()

    legacy_path = tmp_path / "legacy-r8f1b.json"
    _write_real_b9495a9d_summary(legacy_path, all_ev)
    catalog = _r8_catalog(rt, reader_ev, eff_by_bid={"rtb-a": eff_a, "rtb-b": eff_b})
    up = RuntimeSummaryProjectionStore(path=str(legacy_path))
    stats = up.backfill_pool_risk_ladder_history(
        _r8_reader(reader_ev),
        binding_store=catalog,
        expected_event_inventory=lambda **_k: {e["event_id"]: e["binding_id"] for e in reader_ev},
    )
    assert stats["verified"] == 0
    assert stats["incomplete"] == 1
    up.close()

    up2 = RuntimeSummaryProjectionStore(path=str(legacy_path))
    up2.backfill_pool_risk_ladder_history(
        _r8_reader(reader_ev),
        binding_store=catalog,
        expected_event_inventory=lambda **_k: {e["event_id"]: e["binding_id"] for e in reader_ev},
    )
    up_served = up2.get(rt, tenant_id="tenant-dev")
    assert up_served["pool_drawdown_ladder_history"]["first_ladder_day"] == days[0].isoformat()
    assert up_served["pool_drawdown_ladder_history"]["history_complete"] is False
    up_health = pool_policy.pool_health([], {}, up_served["pool_observations"], policy)
    _assert_both_probes(monkeypatch, dev_check, parent_check, up_served, up_health, days[-1],
                        verdict="failed", exit_code=1)
    up2.close()


@pytest.mark.parametrize("variant", ["positions", "unavailable_reason"])
def test_round8_finding2_non_flat_same_day_missing_limits_reconciles_rank1_row(
    tmp_path, monkeypatch, variant
):
    """Codex R8 Finding 2: later non-flat missing-limits event reconciles earlier rank=1 row."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    dev_check = _load_daily_check()
    parent_check = _load_parent_acceptance_check()

    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r8f2-{variant}"
    ev_06z = _ladder_event(
        "idle", rt, 0, days[0], tenant="tenant-dev",
        created=f"{days[0].isoformat()}T06:00:00Z", event_id=f"r8f2-{variant}-06z",
        version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
    )
    ev_07z = _ladder_event(
        "idle", rt, 0, days[0], tenant="tenant-dev",
        created=f"{days[0].isoformat()}T07:00:00Z", event_id=f"r8f2-{variant}-07z",
        version="3.0", digest="3" * 64, risk_off=None, warn=None, fill_count=1,
    )
    if variant == "positions":
        ev_07z["metadata"]["account_facts"]["positions"] = [{"symbol": "2330", "quantity": 100}]
    else:
        ev_07z["metadata"]["account_facts"] = {"unavailable_reason": "LedgerError"}
    rest = [
        _ladder_event(
            "idle", rt, i, d, tenant="tenant-dev",
            created=f"{d.isoformat()}T06:00:00Z", event_id=f"r8f2-{variant}-d{i}",
            version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
        )
        for i, d in enumerate(days[1:], start=1)
    ]
    all_ev = [ev_06z, ev_07z, *rest]
    reader_ev = _r8_reader_events(all_ev)

    fresh = RuntimeSummaryProjectionStore(path=str(tmp_path / f"fresh-r8f2-{variant}.json"))
    for ev in all_ev:
        fresh.project_event(copy.deepcopy(ev))
    fresh_served = fresh.get(rt, tenant_id="tenant-dev")
    assert fresh_served["pool_risk_snapshots"][0]["drawdown_limit"] is None
    fresh_health = pool_policy.pool_health([], {}, fresh_served["pool_observations"], policy)
    _assert_both_probes(monkeypatch, dev_check, parent_check, fresh_served, fresh_health, days[-1],
                        verdict="failed", exit_code=1)
    fresh.close()

    legacy_path = tmp_path / f"legacy-r8f2-{variant}.json"
    _write_real_b9495a9d_summary(legacy_path, all_ev)
    catalog = _r8_catalog(rt, reader_ev)
    up = RuntimeSummaryProjectionStore(path=str(legacy_path))
    stats = up.backfill_pool_risk_ladder_history(
        _r8_reader(reader_ev),
        binding_store=catalog,
        expected_event_inventory=lambda **_k: {e["event_id"]: e["binding_id"] for e in reader_ev},
    )
    assert stats["verified"] == 1
    up.close()

    up2 = RuntimeSummaryProjectionStore(path=str(legacy_path))
    up2.backfill_pool_risk_ladder_history(
        _r8_reader(reader_ev),
        binding_store=catalog,
        expected_event_inventory=lambda **_k: {e["event_id"]: e["binding_id"] for e in reader_ev},
    )
    up_served = up2.get(rt, tenant_id="tenant-dev")
    assert up_served["pool_risk_snapshots"][0]["drawdown_limit"] is None
    assert up_served["pool_observations"] == fresh_served["pool_observations"]
    assert up_served["pool_drawdown_ladder_history"] == fresh_served["pool_drawdown_ladder_history"]
    up_health = pool_policy.pool_health([], {}, up_served["pool_observations"], policy)
    _assert_both_probes(monkeypatch, dev_check, parent_check, up_served, up_health, days[-1],
                        verdict="failed", exit_code=1)
    up2.close()


@pytest.mark.parametrize("direction", ["07z_resolved_06z_missing", "07z_missing_06z_resolved"])
@pytest.mark.parametrize("order_name", ["07z_then_06z", "06z_then_07z"])
def test_round8_finding3_same_valuation_as_of_reconciles_winning_measurement_and_series(
    tmp_path, monkeypatch, direction, order_name
):
    """Codex R8 Finding 3: upgraded rank=2 row adopts winning 07Z measurement and recomputes series."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    dev_check = _load_daily_check()
    parent_check = _load_parent_acceptance_check()

    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r8f3-{direction}-{order_name}"
    val_as_of = f"{days[0].isoformat()}T00:00:00Z"

    def _pnl_ev(hour, equity, cash, pnl, risk_off, warn, suffix):
        ev = _ladder_event(
            "valuation", rt, 0, days[0], tenant="tenant-dev",
            created=f"{days[0].isoformat()}T{hour}:00:00Z",
            event_id=f"r8f3-{direction}-{order_name}-{suffix}",
            version="3.0", digest="3" * 64, risk_off=risk_off, warn=warn, fill_count=1,
        )
        ev["pnl_as_of"] = val_as_of
        ev["metadata"]["valuation_as_of"] = val_as_of
        ev["metrics"]["portfolio_value"] = equity
        ev["metrics"]["cash"] = cash
        ev["metrics"]["pnl"] = pnl
        ev["metadata"]["ledger_cash"] = cash
        return ev

    if direction == "07z_resolved_06z_missing":
        ev_07z = _pnl_ev("07", 87000.0, 86000.0, -13000.0, 0.05, 0.025, "07z")
        ev_06z = _pnl_ev("06", 100000.0, 99000.0, 0.0, None, None, "06z")
    else:
        ev_07z = _pnl_ev("07", 87000.0, 86000.0, -13000.0, None, None, "07z")
        ev_06z = _pnl_ev("06", 100000.0, 99000.0, 0.0, 0.05, 0.025, "06z")

    rest = [
        _ladder_event(
            "valuation", rt, i, d, tenant="tenant-dev",
            created=f"{d.isoformat()}T06:00:00Z",
            event_id=f"r8f3-{direction}-{order_name}-d{i}",
            version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
        )
        for i, d in enumerate(days[1:], start=1)
    ]
    seq = [ev_07z, ev_06z, *rest] if order_name == "07z_then_06z" else [ev_06z, ev_07z, *rest]
    reader_ev = _r8_reader_events(seq)

    fresh = RuntimeSummaryProjectionStore(path=str(tmp_path / f"fresh-r8f3-{direction}-{order_name}.json"))
    for ev in seq:
        fresh.project_event(copy.deepcopy(ev))
    fresh_served = fresh.get(rt, tenant_id="tenant-dev")
    f_d0 = fresh_served["pool_risk_snapshots"][0]
    assert f_d0["equity"] == 87000.0
    assert f_d0["cash"] == 86000.0
    assert f_d0["drawdown_pct"] == pytest.approx(0.13)
    fresh.close()

    legacy_path = tmp_path / f"legacy-r8f3-{direction}-{order_name}.json"
    _write_real_b9495a9d_summary(legacy_path, seq)
    catalog = _r8_catalog(rt, reader_ev)
    up = RuntimeSummaryProjectionStore(path=str(legacy_path))
    stats = up.backfill_pool_risk_ladder_history(
        _r8_reader(reader_ev),
        binding_store=catalog,
        expected_event_inventory=lambda **_k: {e["event_id"]: e["binding_id"] for e in reader_ev},
    )
    assert stats["verified"] == 1
    up.close()

    up2 = RuntimeSummaryProjectionStore(path=str(legacy_path))
    up2.backfill_pool_risk_ladder_history(
        _r8_reader(reader_ev),
        binding_store=catalog,
        expected_event_inventory=lambda **_k: {e["event_id"]: e["binding_id"] for e in reader_ev},
    )
    up_served = up2.get(rt, tenant_id="tenant-dev")
    u_d0 = up_served["pool_risk_snapshots"][0]
    assert u_d0["equity"] == 87000.0
    assert u_d0["cash"] == 86000.0
    assert u_d0["drawdown_pct"] == pytest.approx(0.13)
    assert up_served["pool_drawdown_ladder_history"]["history_complete"] is True
    assert up_served["pool_observations"] == fresh_served["pool_observations"]
    assert up_served["pool_drawdown_ladder_history"] == fresh_served["pool_drawdown_ladder_history"]
    fresh_health = pool_policy.pool_health([], {}, fresh_served["pool_observations"], policy)
    up_health = pool_policy.pool_health([], {}, up_served["pool_observations"], policy)
    for mod in (dev_check, parent_check):
        if mod is None:
            continue
        rep_f, code_f = _run_daily_main(monkeypatch, mod, fresh_served, fresh_health, days[-1])
        rep_u, code_u = _run_daily_main(monkeypatch, mod, up_served, up_health, days[-1])
        assert (rep_u["verdict"], code_u) == (rep_f["verdict"], code_f), (direction, order_name, rep_u, rep_f)
        if direction == "07z_missing_06z_resolved":
            assert (rep_u["verdict"], code_u) == ("failed", 1)
    up2.close()


def _r9_strip_pol(ev):
    ev = copy.deepcopy(ev)
    ev["metadata"].pop("risk_policy_facts", None)
    return ev


def _r9_plain_hb(rt, bid, created_at, event_id, *, pool=POOL, tenant="tenant-dev", effective_at=None):
    hb = {
        **_event("heartbeat", created_at=created_at),
        "tenant_id": tenant,
        "runtime_id": rt,
        "binding_id": bid,
        "capital_pool_id": pool,
        "event_id": event_id,
    }
    meta = dict(hb.get("metadata") or {})
    meta.pop("account_facts", None)
    meta.pop("risk_policy_facts", None)
    meta["runtime_binding_id"] = bid
    if effective_at is not None:
        meta["runtime_binding_effective_at"] = effective_at
    hb["metadata"] = meta
    return hb


def _r9_assert_parity(monkeypatch, pool_policy, policy, dev_check, parent_check, fresh_served, up_served, as_of,
                      *, expected_verdict=None, expected_code=None):
    assert up_served["pool_observations"] == fresh_served["pool_observations"]
    assert up_served["pool_drawdown_ladder_history"] == fresh_served["pool_drawdown_ladder_history"]
    fresh_health = pool_policy.pool_health([], {}, fresh_served["pool_observations"], policy)
    up_health = pool_policy.pool_health([], {}, up_served["pool_observations"], policy)
    for mod in (dev_check, parent_check):
        if mod is None:
            continue
        rep_f, code_f = _run_daily_main(monkeypatch, mod, fresh_served, fresh_health, as_of)
        rep_u, code_u = _run_daily_main(monkeypatch, mod, up_served, up_health, as_of)
        assert (rep_u["verdict"], code_u) == (rep_f["verdict"], code_f)
        if expected_verdict is not None:
            assert (rep_u["verdict"], code_u) == (expected_verdict, expected_code)


def test_round9_finding1_idle_policy_facts_ignores_unlabelled_rows():
    """Codex R9 Finding 1: _idle_policy_facts never uses unlabelled rows as current-binding policy."""
    summary = {
        "capital_pool_id": POOL,
        "runtime_binding_id": "rtb-b",
        prs.POLICY_KEY: {"risk_policy_id": "pol-b", "risk_policy_version": "3.0", "risk_policy_digest": "b" * 64, "drawdown_risk_off": 0.05},
        prs.POLICY_RESOLVED_DAY_KEY: "2026-12-10",
        prs.POLICY_OBSERVED_AT_KEY: "2026-12-10T06:00:00Z",
        prs.ROWS_KEY: [
            {
                "pool_id": POOL,
                "as_of": "2026-12-08",
                "_rank": 1,
                "policy_ref": {"risk_policy_id": "pol-a", "risk_policy_version": "3.0", "risk_policy_digest": "a" * 64},
                "drawdown_limit": 0.05,
                "drawdown_warn_limit": 0.025,
                "gross_limit": 2.0,
                "_policy_observed_at": "2026-12-08T04:00:00Z",
                # intentionally no _runtime_binding_id
            }
        ],
    }
    pol, unavail_at, pobs = prs._idle_policy_facts(summary, date(2026, 12, 9))
    assert pol is None
    assert unavail_at is None
    assert pobs is None


@pytest.mark.parametrize("variant", ["direct_b", "gap_day", "rollover_to_c"])
def test_round9_finding1_persists_proven_binding_and_isolates_rollover_history(tmp_path, monkeypatch, variant):
    """Codex R9 Finding 1: proven sim_row=None rows persist bounded _runtime_binding_id across rollover."""
    _assume_account_coverage(monkeypatch)
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    dev_check = _load_daily_check()
    parent_check = _load_parent_acceptance_check()

    days = _trading_days_from(date(2026, 12, 8), 20 if variant == "direct_b" else 21)
    rt = f"rt-r9f1-{variant}"
    eff_a = f"{days[0].isoformat()}T00:00:00Z"
    eff_b = f"{days[1].isoformat()}T00:00:00Z"
    ev_a04 = _ladder_event(
        "idle", rt, 0, days[0], binding="rtb-a", tenant="tenant-dev", effective_at=eff_a,
        created=f"{days[0].isoformat()}T04:00:00Z", event_id=f"r9f1-{variant}-a04",
        version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
    )
    hb_a06 = _r9_plain_hb(rt, "rtb-a", f"{days[0].isoformat()}T06:00:00Z", f"r9f1-{variant}-a06", effective_at=eff_a)
    ev_b04 = _r9_strip_pol(_ladder_event(
        "idle", rt, 1, days[1], binding="rtb-b", tenant="tenant-dev", effective_at=eff_b,
        created=f"{days[1].isoformat()}T04:00:00Z", event_id=f"r9f1-{variant}-b04",
        version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
    ))
    if variant == "direct_b":
        pre_ev = [
            ev_a04, hb_a06, ev_b04,
            _ladder_event(
                "idle", rt, 2, days[2], binding="rtb-b", tenant="tenant-dev", effective_at=eff_b,
                created=f"{days[2].isoformat()}T06:00:00Z", event_id=f"r9f1-{variant}-b2",
                version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
            ),
        ]
        late_hb = _r9_plain_hb(rt, "rtb-b", f"{days[1].isoformat()}T07:00:00Z", f"r9f1-{variant}-late", effective_at=eff_b)
        post_rest = [
            _ladder_event(
                "idle", rt, i, d, binding="rtb-b", tenant="tenant-dev", effective_at=eff_b,
                created=f"{d.isoformat()}T06:00:00Z", event_id=f"r9f1-{variant}-d{i}",
                version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
            )
            for i, d in enumerate(days[3:], start=3)
        ]
        check_idx = 1
    elif variant == "gap_day":
        pre_ev = [
            ev_a04, hb_a06, ev_b04,
            _ladder_event(
                "idle", rt, 3, days[3], binding="rtb-b", tenant="tenant-dev", effective_at=eff_b,
                created=f"{days[3].isoformat()}T06:00:00Z", event_id=f"r9f1-{variant}-b3",
                version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
            ),
        ]
        late_hb = _r9_plain_hb(rt, "rtb-b", f"{days[2].isoformat()}T07:00:00Z", f"r9f1-{variant}-late", effective_at=eff_b)
        post_rest = [
            _ladder_event(
                "idle", rt, i, d, binding="rtb-b", tenant="tenant-dev", effective_at=eff_b,
                created=f"{d.isoformat()}T06:00:00Z", event_id=f"r9f1-{variant}-d{i}",
                version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
            )
            for i, d in enumerate(days[4:], start=4)
        ]
        check_idx = 1
    else:
        eff_c = f"{days[3].isoformat()}T00:00:00Z"
        ev_c04 = _r9_strip_pol(_ladder_event(
            "idle", rt, 3, days[3], binding="rtb-c", tenant="tenant-dev", effective_at=eff_c,
            created=f"{days[3].isoformat()}T04:00:00Z", event_id=f"r9f1-{variant}-c04",
            version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
        ))
        pre_ev = [
            ev_a04, hb_a06, ev_b04,
            _ladder_event(
                "idle", rt, 2, days[2], binding="rtb-b", tenant="tenant-dev", effective_at=eff_b,
                created=f"{days[2].isoformat()}T06:00:00Z", event_id=f"r9f1-{variant}-b2",
                version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
            ),
            ev_c04,
            _ladder_event(
                "idle", rt, 4, days[4], binding="rtb-c", tenant="tenant-dev", effective_at=eff_c,
                created=f"{days[4].isoformat()}T06:00:00Z", event_id=f"r9f1-{variant}-c4",
                version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
            ),
        ]
        late_hb = _r9_plain_hb(rt, "rtb-c", f"{days[3].isoformat()}T07:00:00Z", f"r9f1-{variant}-late", effective_at=eff_c)
        post_rest = [
            _ladder_event(
                "idle", rt, i, d, binding="rtb-c", tenant="tenant-dev", effective_at=eff_c,
                created=f"{d.isoformat()}T06:00:00Z", event_id=f"r9f1-{variant}-d{i}",
                version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
            )
            for i, d in enumerate(days[5:], start=5)
        ]
        check_idx = 2

    all_ev = [*pre_ev, late_hb, *post_rest]
    fresh = RuntimeSummaryProjectionStore(path=str(tmp_path / f"fresh-r9f1-{variant}.json"))
    for ev in all_ev:
        fresh.project_event(copy.deepcopy(ev))
    fresh_served = fresh.get(rt, tenant_id="tenant-dev")
    fresh.close()

    legacy_path = tmp_path / f"legacy-r9f1-{variant}.json"
    _write_real_b9495a9d_summary(legacy_path, pre_ev)
    reader_ev = _r8_reader_events(pre_ev)
    eff_map = {"rtb-a": eff_a, "rtb-b": eff_b}
    if variant == "rollover_to_c":
        eff_map["rtb-c"] = f"{days[3].isoformat()}T00:00:00Z"
    catalog = _r8_catalog(rt, reader_ev, eff_by_bid=eff_map)
    up = RuntimeSummaryProjectionStore(path=str(legacy_path))
    stats = up.backfill_pool_risk_ladder_history(
        _r8_reader(reader_ev),
        binding_store=catalog,
        expected_event_inventory=lambda **_k: {e["event_id"]: e["binding_id"] for e in reader_ev},
    )
    assert stats["verified"] == 1
    raw_after_upgrade = next(iter(up._summaries.values()))
    d0_raw = [r for r in raw_after_upgrade[prs.ROWS_KEY] if r["as_of"] == days[0].isoformat()][0]
    assert d0_raw.get("_runtime_binding_id") == "rtb-a"
    up.close()

    up2 = RuntimeSummaryProjectionStore(path=str(legacy_path))
    up2.backfill_pool_risk_ladder_history(
        _r8_reader(reader_ev),
        binding_store=catalog,
        expected_event_inventory=lambda **_k: {e["event_id"]: e["binding_id"] for e in reader_ev},
    )
    up2.project_event(copy.deepcopy(late_hb))
    for ev in post_rest:
        up2.project_event(copy.deepcopy(ev))
    up_served = up2.get(rt, tenant_id="tenant-dev")
    up2.close()

    assert fresh_served["pool_risk_snapshots"][check_idx]["drawdown_limit"] is None
    assert up_served["pool_risk_snapshots"][check_idx]["drawdown_limit"] is None
    _r9_assert_parity(
        monkeypatch, pool_policy, policy, dev_check, parent_check, fresh_served, up_served, days[-1],
        expected_verdict="failed", expected_code=1,
    )


@pytest.mark.parametrize(
    "perm",
    [
        (0, 1, 2),
        (0, 2, 1),
        (1, 0, 2),
        (1, 2, 0),
        (2, 0, 1),
        (2, 1, 0),
    ],
)
@pytest.mark.parametrize("case_kind", ["2a_pnl07_idle08_miss", "2b_idle07_miss_pnl08", "2c_pnl07_nonflat08_pos", "2c_pnl07_nonflat08_miss"])
def test_round9_finding2_three_event_borrowed_policy_permutations(tmp_path, monkeypatch, case_kind, perm):
    """Codex R9 Finding 2A/2B/2C: borrowed-policy rank=2 updates unify across all arrival orders."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    dev_check = _load_daily_check()
    parent_check = _load_parent_acceptance_check()

    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r9f2-{case_kind}-{''.join(map(str, perm))}"
    d0 = days[0]
    e0 = _ladder_event(
        "idle", rt, 0, d0, tenant="tenant-dev", created=f"{d0}T06:00:00Z",
        event_id=f"r9f2-{case_kind}-e0", version="3.0", digest="3" * 64,
        risk_off=0.05, warn=0.025, fill_count=1,
    )
    if case_kind == "2a_pnl07_idle08_miss":
        e1 = _unavail(
            _ladder_event("valuation", rt, 0, d0, tenant="tenant-dev", created=f"{d0}T07:00:00Z",
                          event_id=f"r9f2-{case_kind}-e1", version="3.0", digest="3" * 64,
                          risk_off=0.05, warn=0.025, fill_count=1),
            reason="CapitalPoolReadError", created=f"{d0}T07:00:00Z", event_id=f"r9f2-{case_kind}-e1",
        )
        e2 = _ladder_event(
            "idle", rt, 0, d0, tenant="tenant-dev", created=f"{d0}T08:00:00Z",
            event_id=f"r9f2-{case_kind}-e2", version="3.0", digest="3" * 64,
            risk_off=None, warn=None, fill_count=1,
        )
        expected_limit, expected_verdict, expected_code, expected_unavail = None, "failed", 1, None
    elif case_kind == "2b_idle07_miss_pnl08":
        e1 = _ladder_event(
            "idle", rt, 0, d0, tenant="tenant-dev", created=f"{d0}T07:00:00Z",
            event_id=f"r9f2-{case_kind}-e1", version="3.0", digest="3" * 64,
            risk_off=None, warn=None, fill_count=1,
        )
        e2 = _unavail(
            _ladder_event("valuation", rt, 0, d0, tenant="tenant-dev", created=f"{d0}T08:00:00Z",
                          event_id=f"r9f2-{case_kind}-e2", version="3.0", digest="3" * 64,
                          risk_off=0.05, warn=0.025, fill_count=1),
            reason="CapitalPoolReadError", created=f"{d0}T08:00:00Z", event_id=f"r9f2-{case_kind}-e2",
        )
        expected_limit, expected_verdict, expected_code = None, "failed", 1
        expected_unavail = {"reason": "CapitalPoolReadError", "observed_at": f"{d0}T08:00:00Z"}
    else:
        has_pos = case_kind.endswith("_pos")
        e1 = _unavail(
            _ladder_event("valuation", rt, 0, d0, tenant="tenant-dev", created=f"{d0}T07:00:00Z",
                          event_id=f"r9f2-{case_kind}-e1", version="3.0", digest="3" * 64,
                          risk_off=0.05, warn=0.025, fill_count=1),
            reason="CapitalPoolReadError", created=f"{d0}T07:00:00Z", event_id=f"r9f2-{case_kind}-e1",
        )
        e2 = _ladder_event(
            "idle", rt, 0, d0, tenant="tenant-dev", created=f"{d0}T08:00:00Z",
            event_id=f"r9f2-{case_kind}-e2", version="3.0", digest="3" * 64,
            risk_off=0.05 if has_pos else None, warn=0.025 if has_pos else None, fill_count=1,
        )
        e2["metadata"]["account_facts"]["positions"] = [{"symbol": "2330", "quantity": 100}]
        expected_limit = 0.05 if has_pos else None
        expected_verdict = "passed" if has_pos else "failed"
        expected_code = 0 if has_pos else 1
        expected_unavail = None

    tri = (e0, e1, e2)
    rest = [
        _ladder_event(
            "idle", rt, i, d, tenant="tenant-dev", created=f"{d}T06:00:00Z",
            event_id=f"r9f2-{case_kind}-d{i}", version="3.0", digest="3" * 64,
            risk_off=0.05, warn=0.025, fill_count=1,
        )
        for i, d in enumerate(days[1:], start=1)
    ]
    seq = [tri[perm[0]], tri[perm[1]], tri[perm[2]], *rest]
    reader_ev = _r8_reader_events(seq)

    fresh = RuntimeSummaryProjectionStore(path=str(tmp_path / "fresh.json"))
    for ev in seq:
        fresh.project_event(copy.deepcopy(ev))
    fresh_served = fresh.get(rt, tenant_id="tenant-dev")
    fresh.close()

    legacy_path = tmp_path / "legacy.json"
    _write_real_b9495a9d_summary(legacy_path, seq)
    catalog = _r8_catalog(rt, reader_ev)
    up = RuntimeSummaryProjectionStore(path=str(legacy_path))
    stats = up.backfill_pool_risk_ladder_history(
        _r8_reader(reader_ev),
        binding_store=catalog,
        expected_event_inventory=lambda **_k: {e["event_id"]: e["binding_id"] for e in reader_ev},
    )
    assert stats["verified"] == 1
    up_served = up.get(rt, tenant_id="tenant-dev")
    up.close()

    assert fresh_served["pool_risk_snapshots"][0]["drawdown_limit"] == expected_limit
    assert up_served["pool_risk_snapshots"][0]["drawdown_limit"] == expected_limit
    assert fresh_served["pool_risk_snapshots"][0].get("policy_unavailable") == expected_unavail
    assert up_served["pool_risk_snapshots"][0].get("policy_unavailable") == expected_unavail
    _r9_assert_parity(
        monkeypatch, pool_policy, policy, dev_check, parent_check, fresh_served, up_served, days[-1],
        expected_verdict=expected_verdict, expected_code=expected_code,
    )


@pytest.mark.parametrize("idle_has_limit", [True, False])
@pytest.mark.parametrize("order", ["06_08_07", "06_07_08", "08_07_06", "07_08_06"])
def test_round9_finding2d_skip_refused_same_day_does_not_block_newer_valuation(
    tmp_path, monkeypatch, idle_has_limit, order
):
    """Codex R9 Finding 2D: later idle must not cause newer 07Z valuation to be skipped."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    dev_check = _load_daily_check()
    parent_check = _load_parent_acceptance_check()

    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r9f2d-{idle_has_limit}-{order}"
    d0 = days[0]
    val_as_of = f"{d0}T00:00:00Z"
    e06 = _ladder_event(
        "valuation", rt, 0, d0, tenant="tenant-dev", created=f"{d0}T06:00:00Z",
        event_id=f"r9f2d-06", version="3.0", digest="3" * 64,
        risk_off=0.05, warn=0.025, fill_count=1,
    )
    e06["pnl_as_of"] = val_as_of
    e06["metadata"]["valuation_as_of"] = val_as_of
    e07 = _ladder_event(
        "valuation", rt, 0, d0, tenant="tenant-dev", created=f"{d0}T07:00:00Z",
        event_id=f"r9f2d-07", version="3.0", digest="3" * 64,
        risk_off=None, warn=None, fill_count=1,
    )
    e07["pnl_as_of"] = val_as_of
    e07["metadata"]["valuation_as_of"] = val_as_of
    e08 = _ladder_event(
        "idle", rt, 0, d0, tenant="tenant-dev", created=f"{d0}T08:00:00Z",
        event_id=f"r9f2d-08", version="3.0", digest="3" * 64,
        risk_off=0.05 if idle_has_limit else None, warn=0.025 if idle_has_limit else None, fill_count=1,
    )
    by_tag = {"06": e06, "07": e07, "08": e08}
    rest = [
        _ladder_event(
            "idle", rt, i, d, tenant="tenant-dev", created=f"{d}T06:00:00Z",
            event_id=f"r9f2d-d{i}", version="3.0", digest="3" * 64,
            risk_off=0.05, warn=0.025, fill_count=1,
        )
        for i, d in enumerate(days[1:], start=1)
    ]
    seq = [*[by_tag[t] for t in order.split("_")], *rest]
    reader_ev = _r8_reader_events(seq)

    fresh = RuntimeSummaryProjectionStore(path=str(tmp_path / "fresh.json"))
    for ev in seq:
        fresh.project_event(copy.deepcopy(ev))
    fresh_served = fresh.get(rt, tenant_id="tenant-dev")
    fresh.close()

    legacy_path = tmp_path / "legacy.json"
    _write_real_b9495a9d_summary(legacy_path, seq)
    catalog = _r8_catalog(rt, reader_ev)
    up = RuntimeSummaryProjectionStore(path=str(legacy_path))
    stats = up.backfill_pool_risk_ladder_history(
        _r8_reader(reader_ev),
        binding_store=catalog,
        expected_event_inventory=lambda **_k: {e["event_id"]: e["binding_id"] for e in reader_ev},
    )
    assert stats["verified"] == 1
    up_served = up.get(rt, tenant_id="tenant-dev")
    up.close()

    assert fresh_served["pool_risk_snapshots"][0]["drawdown_limit"] is None
    assert up_served["pool_risk_snapshots"][0]["drawdown_limit"] is None
    _r9_assert_parity(
        monkeypatch, pool_policy, policy, dev_check, parent_check, fresh_served, up_served, days[-1],
        expected_verdict="failed", expected_code=1,
    )


def test_round9_finding2e_flat_heartbeat_without_policy_after_nonflat_resolved(tmp_path, monkeypatch):
    """Codex R9 Finding 2E: omitted 08Z flat policy-less heartbeat converges with fresh."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    dev_check = _load_daily_check()
    parent_check = _load_parent_acceptance_check()

    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = "rt-r9f2e"
    d0 = days[0]
    e06 = _unavail(
        _ladder_event("valuation", rt, 0, d0, tenant="tenant-dev", created=f"{d0}T06:00:00Z",
                      event_id="r9f2e-06", version="3.0", digest="3" * 64,
                      risk_off=0.05, warn=0.025, fill_count=1),
        reason="CapitalPoolReadError", created=f"{d0}T06:00:00Z", event_id="r9f2e-06",
    )
    e07 = _ladder_event(
        "idle", rt, 0, d0, tenant="tenant-dev", created=f"{d0}T07:00:00Z",
        event_id="r9f2e-07", version="3.0", digest="3" * 64,
        risk_off=0.05, warn=0.025, fill_count=1,
    )
    e07["metadata"]["account_facts"]["positions"] = [{"symbol": "2330", "quantity": 100}]
    e08_hb = {
        **_event("heartbeat", created_at=f"{d0}T08:00:00Z"),
        "tenant_id": "tenant-dev",
        "runtime_id": rt,
        "binding_id": "rtb-paper-001",
        "capital_pool_id": POOL,
        "event_id": "r9f2e-08-hb",
    }
    e08_hb["metadata"] = {
        **(e08_hb.get("metadata") or {}),
        "account_facts": {"initial_cash": 100000.0, "cash": 100000.0, "fill_count": 1, "positions": []},
    }
    e08_hb["metadata"].pop("risk_policy_facts", None)
    rest = [
        _ladder_event(
            "idle", rt, i, d, tenant="tenant-dev", created=f"{d}T06:00:00Z",
            event_id=f"r9f2e-d{i}", version="3.0", digest="3" * 64,
            risk_off=0.05, warn=0.025, fill_count=1,
        )
        for i, d in enumerate(days[1:], start=1)
    ]
    seq = [e06, e07, e08_hb, *rest]
    reader_ev = _r8_reader_events(seq)
    assert e08_hb not in reader_ev

    fresh = RuntimeSummaryProjectionStore(path=str(tmp_path / "fresh.json"))
    for ev in seq:
        fresh.project_event(copy.deepcopy(ev))
    fresh_served = fresh.get(rt, tenant_id="tenant-dev")
    fresh.close()

    legacy_path = tmp_path / "legacy.json"
    _write_real_b9495a9d_summary(legacy_path, seq)
    catalog = _r8_catalog(rt, reader_ev)
    up = RuntimeSummaryProjectionStore(path=str(legacy_path))
    stats = up.backfill_pool_risk_ladder_history(
        _r8_reader(reader_ev),
        binding_store=catalog,
        expected_event_inventory=lambda **_k: {e["event_id"]: e["binding_id"] for e in reader_ev},
    )
    assert stats["verified"] == 1
    up_served = up.get(rt, tenant_id="tenant-dev")
    up.close()

    assert fresh_served["pool_risk_snapshots"][0]["drawdown_limit"] == 0.05
    assert up_served["pool_risk_snapshots"][0]["drawdown_limit"] == 0.05
    assert fresh_served["pool_risk_snapshots"][0].get("policy_unavailable") is None
    assert up_served["pool_risk_snapshots"][0].get("policy_unavailable") is None
    # The b9495a9d summary cannot tell the 08Z account read from one of held positions, so it is refused.
    assert [r["drawdown_utilisation"] for r in up_served["pool_risk_snapshots"]] == [None] * len(days)
    _r30_assert_refused(monkeypatch, fresh_served, up_served, days[-1])


@pytest.mark.parametrize("order", ["07_then_04", "04_then_07", "07_then_06"])
def test_round9_finding3_explicit_read_failure_beats_policyless_row(tmp_path, monkeypatch, order):
    """Codex R9 Finding 3: earlier explicit CapitalPoolReadError beats later policy-less row."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    dev_check = _load_daily_check()
    parent_check = _load_parent_acceptance_check()

    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r9f3-{order}"
    d0 = days[0]
    e07 = _r9_strip_pol(_ladder_event(
        "idle", rt, 0, d0, tenant="tenant-dev", created=f"{d0}T07:00:00Z",
        event_id=f"r9f3-{order}-07", version="3.0", digest="3" * 64,
        risk_off=0.05, warn=0.025, fill_count=1,
    ))
    early_hour = "06" if order == "07_then_06" else "04"
    e_err = _unavail(
        _ladder_event("idle", rt, 0, d0, tenant="tenant-dev", created=f"{d0}T{early_hour}:00:00Z",
                      event_id=f"r9f3-{order}-err", version="3.0", digest="3" * 64,
                      risk_off=0.05, warn=0.025, fill_count=1),
        reason="CapitalPoolReadError", created=f"{d0}T{early_hour}:00:00Z", event_id=f"r9f3-{order}-err",
    )
    pair = [e_err, e07] if order == "04_then_07" else [e07, e_err]
    rest = [
        _ladder_event(
            "idle", rt, i, d, tenant="tenant-dev", created=f"{d}T06:00:00Z",
            event_id=f"r9f3-{order}-d{i}", version="3.0", digest="3" * 64,
            risk_off=0.05, warn=0.025, fill_count=1,
        )
        for i, d in enumerate(days[1:], start=1)
    ]
    seq = [*pair, *rest]
    reader_ev = _r8_reader_events(seq)

    fresh = RuntimeSummaryProjectionStore(path=str(tmp_path / "fresh.json"))
    for ev in seq:
        fresh.project_event(copy.deepcopy(ev))
    fresh_served = fresh.get(rt, tenant_id="tenant-dev")
    fresh.close()

    legacy_path = tmp_path / "legacy.json"
    _write_real_b9495a9d_summary(legacy_path, seq)
    catalog = _r8_catalog(rt, reader_ev)
    up = RuntimeSummaryProjectionStore(path=str(legacy_path))
    stats = up.backfill_pool_risk_ladder_history(
        _r8_reader(reader_ev),
        binding_store=catalog,
        expected_event_inventory=lambda **_k: {e["event_id"]: e["binding_id"] for e in reader_ev},
    )
    assert stats["verified"] == 1
    up_served = up.get(rt, tenant_id="tenant-dev")
    up.close()

    assert fresh_served["pool_risk_snapshots"][0]["policy_ref"]["unavailable_reason"] == "CapitalPoolReadError"
    assert up_served["pool_risk_snapshots"][0]["policy_ref"]["unavailable_reason"] == "CapitalPoolReadError"
    _r9_assert_parity(
        monkeypatch, pool_policy, policy, dev_check, parent_check, fresh_served, up_served, days[-1],
        expected_verdict="failed", expected_code=1,
    )


@pytest.mark.parametrize("order", ["07_then_04", "04_then_07"])
def test_round9_finding4_holidays_and_calendar_basis_parity(tmp_path, monkeypatch, order):
    """Codex R9 Finding 4: holidays, calendar_basis, and source_ref digests match fresh and upgrade."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    dev_check = _load_daily_check()
    parent_check = _load_parent_acceptance_check()

    days = _trading_days_from(date(2026, 12, 7), 20)
    rt = f"rt-r9f4-{order}"
    d_prev, d0, d1 = days[0], days[1], days[2]
    e_prev = _r9_strip_pol(_ladder_event(
        "idle", rt, 0, d_prev, tenant="tenant-dev", created=f"{d_prev}T06:00:00Z",
        event_id=f"r9f4-{order}-prev", version="3.0", digest="3" * 64,
        risk_off=0.05, warn=0.025, fill_count=1,
    ))
    e07 = _r9_strip_pol(_ladder_event(
        "idle", rt, 1, d0, tenant="tenant-dev", created=f"{d0}T07:00:00Z",
        event_id=f"r9f4-{order}-07", version="3.0", digest="3" * 64,
        risk_off=0.05, warn=0.025, fill_count=1,
    ))
    e04 = _ladder_event(
        "valuation", rt, 1, d0, tenant="tenant-dev", created=f"{d0}T04:00:00Z",
        event_id=f"r9f4-{order}-04", version="3.0", digest="3" * 64,
        risk_off=0.05, warn=0.025, fill_count=1,
    )
    e1 = _r9_strip_pol(_ladder_event(
        "idle", rt, 2, d1, tenant="tenant-dev", created=f"{d1}T06:00:00Z",
        event_id=f"r9f4-{order}-d1", version="3.0", digest="3" * 64,
        risk_off=0.05, warn=0.025, fill_count=1,
    ))
    pair = [e07, e04] if order == "07_then_04" else [e04, e07]
    rest = [
        _ladder_event(
            "idle", rt, i, d, tenant="tenant-dev", created=f"{d}T06:00:00Z",
            event_id=f"r9f4-{order}-d{i}", version="3.0", digest="3" * 64,
            risk_off=0.05, warn=0.025, fill_count=1,
        )
        for i, d in enumerate(days[3:], start=3)
    ]
    seq = [e_prev, *pair, e1, *rest]
    reader_ev = _r8_reader_events(seq)

    fresh = RuntimeSummaryProjectionStore(path=str(tmp_path / "fresh.json"))
    for ev in seq:
        fresh.project_event(copy.deepcopy(ev))
    fresh_raw = copy.deepcopy(next(iter(fresh._summaries.values())))
    fresh_served = fresh.get(rt, tenant_id="tenant-dev")
    fresh.close()

    legacy_path = tmp_path / "legacy.json"
    _write_real_b9495a9d_summary(legacy_path, seq)
    catalog = _r8_catalog(rt, reader_ev)
    up = RuntimeSummaryProjectionStore(path=str(legacy_path))
    stats = up.backfill_pool_risk_ladder_history(
        _r8_reader(reader_ev),
        binding_store=catalog,
        expected_event_inventory=lambda **_k: {e["event_id"]: e["binding_id"] for e in reader_ev},
    )
    assert stats["verified"] == 1
    up_raw = copy.deepcopy(next(iter(up._summaries.values())))
    up_served = up.get(rt, tenant_id="tenant-dev")
    up.close()

    assert fresh_raw.get(prs.HOLIDAYS_KEY) == up_raw.get(prs.HOLIDAYS_KEY)
    assert fresh_served["pool_risk_snapshots"][0]["calendar_basis"] == "weekday_default_no_evidence"
    assert up_served["pool_risk_snapshots"][0]["calendar_basis"] == "weekday_default_no_evidence"
    assert fresh_served["pool_risk_snapshots"][2]["calendar_basis"] == "governed_calendar_evidence"
    assert up_served["pool_risk_snapshots"][2]["calendar_basis"] == "governed_calendar_evidence"
    _r9_assert_parity(monkeypatch, pool_policy, policy, dev_check, parent_check, fresh_served, up_served, days[-1])


def _r10_strip_history_meta(rows):
    return [{k: v for k, v in r.items() if k not in ("revision", "previous_digest")} for r in rows]


@pytest.mark.parametrize("mid_kind", ["read_error", "no_policy"])
@pytest.mark.parametrize("direction", ["val06_05_idle08_miss", "val06_miss_idle08_05"])
@pytest.mark.parametrize(
    "perm",
    [
        (0, 1, 2),
        (0, 2, 1),
        (1, 0, 2),
        (1, 2, 0),
        (2, 0, 1),
        (2, 1, 0),
    ],
)
def test_round10_finding1_equal_key_borrowed_policy_never_blocks_own_valuation(
    tmp_path, monkeypatch, direction, mid_kind, perm
):
    """Codex R10 Finding 1: equal-key borrowed policy never blocks own valuation policy."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    dev_check = _load_daily_check()
    parent_check = _load_parent_acceptance_check()

    days = _trading_days_from(date(2026, 12, 8), 20)
    d0 = days[0]
    val_as_of = f"{d0}T00:00:00Z"
    rt = f"rt-r10f1-{direction}-{mid_kind}-{''.join(map(str, perm))}"
    if direction == "val06_05_idle08_miss":
        val06_ro, val06_w = 0.05, 0.025
        idle08_ro, idle08_w = None, None
        exp_limit, exp_verdict, exp_code = 0.05, "passed", 0
    else:
        val06_ro, val06_w = None, None
        idle08_ro, idle08_w = 0.05, 0.025
        exp_limit, exp_verdict, exp_code = None, "failed", 1

    e06 = _ladder_event(
        "valuation", rt, 0, d0, tenant="tenant-dev", created=f"{d0}T06:00:00Z",
        event_id=f"{rt}-06", version="3.0", digest="3" * 64,
        risk_off=val06_ro, warn=val06_w, fill_count=1,
    )
    e06["pnl_as_of"] = val_as_of
    e06["metadata"]["valuation_as_of"] = val_as_of

    e07 = _ladder_event(
        "valuation", rt, 0, d0, tenant="tenant-dev", created=f"{d0}T07:00:00Z",
        event_id=f"{rt}-07", version="3.0", digest="3" * 64,
        risk_off=0.05, warn=0.025, fill_count=1,
    )
    e07["pnl_as_of"] = val_as_of
    e07["metadata"]["valuation_as_of"] = val_as_of
    if mid_kind == "read_error":
        e07 = _unavail(e07, reason="CapitalPoolReadError", created=f"{d0}T07:00:00Z", event_id=f"{rt}-07")
    else:
        e07 = _r9_strip_pol(e07)

    e08 = _ladder_event(
        "idle", rt, 0, d0, tenant="tenant-dev", created=f"{d0}T08:00:00Z",
        event_id=f"{rt}-08", version="3.0", digest="3" * 64,
        risk_off=idle08_ro, warn=idle08_w, fill_count=1,
    )
    tri = (e06, e07, e08)
    rest = [
        _ladder_event(
            "idle", rt, i, d, tenant="tenant-dev", created=f"{d}T06:00:00Z",
            event_id=f"{rt}-d{i}", version="3.0", digest="3" * 64,
            risk_off=0.05, warn=0.025, fill_count=1,
        )
        for i, d in enumerate(days[1:], start=1)
    ]
    seq = [tri[perm[0]], tri[perm[1]], tri[perm[2]], *rest]
    reader_ev = _r8_reader_events(seq)

    fresh = RuntimeSummaryProjectionStore(path=str(tmp_path / "fresh.json"))
    for ev in seq:
        fresh.project_event(copy.deepcopy(ev))
    fresh_served = fresh.get(rt, tenant_id="tenant-dev")
    fresh.close()

    legacy_path = tmp_path / "legacy.json"
    _write_real_b9495a9d_summary(legacy_path, seq)
    catalog = _r8_catalog(rt, reader_ev)
    up = RuntimeSummaryProjectionStore(path=str(legacy_path))
    stats = up.backfill_pool_risk_ladder_history(
        _r8_reader(reader_ev),
        binding_store=catalog,
        expected_event_inventory=lambda **_k: {e["event_id"]: e["binding_id"] for e in reader_ev},
    )
    assert stats["verified"] == 1
    up_served = up.get(rt, tenant_id="tenant-dev")
    up.close()

    assert fresh_served["pool_risk_snapshots"][0]["drawdown_limit"] == exp_limit
    assert up_served["pool_risk_snapshots"][0]["drawdown_limit"] == exp_limit
    assert _r10_strip_history_meta(up_served["pool_risk_snapshots"]) == _r10_strip_history_meta(
        fresh_served["pool_risk_snapshots"]
    )
    assert fresh_served["pool_risk_snapshots"][0].get("policy_unavailable") is None
    assert up_served["pool_risk_snapshots"][0].get("policy_unavailable") is None
    _r9_assert_parity(
        monkeypatch, pool_policy, policy, dev_check, parent_check, fresh_served, up_served, days[-1],
        expected_verdict=exp_verdict, expected_code=exp_code,
    )


@pytest.mark.parametrize("late_mode", ["idle", "valuation"])
@pytest.mark.parametrize("with_early_ladder", [False, True])
def test_round10_finding2a_late_missing_limits_distinguishes_policyless_from_true_loss(
    tmp_path, monkeypatch, late_mode, with_early_ladder
):
    """Codex R10 Finding 2A: no spurious risk_policy_facts_missing sidecar; 04Z control stays failed/1."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    dev_check = _load_daily_check()
    parent_check = _load_parent_acceptance_check()

    days = _trading_days_from(date(2026, 12, 8), 20)
    d0, d1 = days[0], days[1]
    rt = f"rt-r10f2a-{late_mode}-{'ctrl' if with_early_ladder else 'warm'}"
    e_d0_07 = _r9_strip_pol(_ladder_event(
        "idle", rt, 0, d0, tenant="tenant-dev", created=f"{d0}T07:00:00Z",
        event_id=f"{rt}-d0-07", version="3.0", digest="3" * 64,
        risk_off=None, warn=None, fill_count=1,
    ))
    e_d1_06 = _ladder_event(
        "idle", rt, 1, d1, tenant="tenant-dev", created=f"{d1}T06:00:00Z",
        event_id=f"{rt}-d1-06", version="3.0", digest="3" * 64,
        risk_off=None, warn=None, fill_count=1,
    )
    e_d0_06 = _ladder_event(
        late_mode, rt, 0, d0, tenant="tenant-dev", created=f"{d0}T06:00:00Z",
        event_id=f"{rt}-d0-06", version="3.0", digest="3" * 64,
        risk_off=None, warn=None, fill_count=1,
    )
    head = [e_d0_07, e_d1_06, e_d0_06]
    if with_early_ladder:
        e_d0_04 = _ladder_event(
            "idle", rt, 0, d0, tenant="tenant-dev", created=f"{d0}T04:00:00Z",
            event_id=f"{rt}-d0-04", version="3.0", digest="3" * 64,
            risk_off=0.05, warn=0.025, fill_count=1,
        )
        head.append(e_d0_04)
    rest = [
        _ladder_event(
            "idle", rt, i, d, tenant="tenant-dev", created=f"{d}T06:00:00Z",
            event_id=f"{rt}-d{i}",
            version="3.0" if i < 6 else "4.0",
            digest=("3" if i < 6 else "4") * 64,
            risk_off=None if i < 6 else 0.05,
            warn=None if i < 6 else 0.025,
            fill_count=1,
        )
        for i, d in enumerate(days[2:], start=2)
    ]
    seq = [*head, *rest]
    reader_ev = _r8_reader_events(seq)

    fresh = RuntimeSummaryProjectionStore(path=str(tmp_path / "fresh.json"))
    for ev in seq:
        fresh.project_event(copy.deepcopy(ev))
    fresh_served = fresh.get(rt, tenant_id="tenant-dev")
    fresh.close()

    legacy_path = tmp_path / "legacy.json"
    _write_real_b9495a9d_summary(legacy_path, seq)
    catalog = _r8_catalog(rt, reader_ev)
    up = RuntimeSummaryProjectionStore(path=str(legacy_path))
    stats = up.backfill_pool_risk_ladder_history(
        _r8_reader(reader_ev),
        binding_store=catalog,
        expected_event_inventory=lambda **_k: {e["event_id"]: e["binding_id"] for e in reader_ev},
    )
    assert stats["verified"] == 1
    up_served = up.get(rt, tenant_id="tenant-dev")
    up.close()

    assert fresh_served["pool_risk_snapshots"][0].get("policy_unavailable") is None
    assert up_served["pool_risk_snapshots"][0].get("policy_unavailable") is None
    assert up_served["pool_observations"] == fresh_served["pool_observations"]
    assert up_served["pool_drawdown_ladder_history"] == fresh_served["pool_drawdown_ladder_history"]
    fresh_health = pool_policy.pool_health([], {}, fresh_served["pool_observations"], policy)
    up_health = pool_policy.pool_health([], {}, up_served["pool_observations"], policy)
    if with_early_ladder:
        assert fresh_served["pool_drawdown_ladder_history"]["first_ladder_day"] == d0.isoformat()
        for mod in (dev_check, parent_check):
            if mod is None:
                continue
            rep_f, code_f = _run_daily_main(monkeypatch, mod, fresh_served, fresh_health, days[-1])
            rep_u, code_u = _run_daily_main(monkeypatch, mod, up_served, up_health, days[-1])
            assert (rep_f["verdict"], code_f) == ("failed", 1)
            assert (rep_u["verdict"], code_u) == ("failed", 1)
    else:
        assert fresh_served["pool_drawdown_ladder_history"]["pre_ladder_policy_errors"] is False
        assert up_served["pool_drawdown_ladder_history"]["pre_ladder_policy_errors"] is False
        rep_df, code_df = _run_daily_main(monkeypatch, dev_check, fresh_served, fresh_health, days[-1])
        rep_du, code_du = _run_daily_main(monkeypatch, dev_check, up_served, up_health, days[-1])
        assert (rep_df["verdict"], code_df) == ("failed", 1)
        assert (rep_du["verdict"], code_du) == ("failed", 1)
        if parent_check is not None:
            rep_pf, code_pf = _run_daily_main(monkeypatch, parent_check, fresh_served, fresh_health, days[-1])
            rep_pu, code_pu = _run_daily_main(monkeypatch, parent_check, up_served, up_health, days[-1])
            assert (rep_pf["verdict"], code_pf) == ("pending", 0)
            assert (rep_pu["verdict"], code_pu) == ("pending", 0)


def test_round10_finding2b_preserves_explicit_read_failure_across_days(tmp_path, monkeypatch):
    """Codex R10 Finding 2B: d0 07Z no-pol -> d1 06Z read error -> d0 06Z read error retains CapitalPoolReadError."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    dev_check = _load_daily_check()
    parent_check = _load_parent_acceptance_check()

    days = _trading_days_from(date(2026, 12, 8), 20)
    d0, d1 = days[0], days[1]
    rt = "rt-r10f2b"
    e_d0_07 = _r9_strip_pol(_ladder_event(
        "idle", rt, 0, d0, tenant="tenant-dev", created=f"{d0}T07:00:00Z",
        event_id=f"{rt}-d0-07", version="3.0", digest="3" * 64,
        risk_off=0.05, warn=0.025, fill_count=1,
    ))
    e_d1_06 = _unavail(
        _ladder_event("idle", rt, 1, d1, tenant="tenant-dev", created=f"{d1}T06:00:00Z",
                      event_id=f"{rt}-d1-06", version="3.0", digest="3" * 64,
                      risk_off=0.05, warn=0.025, fill_count=1),
        reason="CapitalPoolReadError", created=f"{d1}T06:00:00Z", event_id=f"{rt}-d1-06",
    )
    e_d0_06 = _unavail(
        _ladder_event("idle", rt, 0, d0, tenant="tenant-dev", created=f"{d0}T06:00:00Z",
                      event_id=f"{rt}-d0-06", version="3.0", digest="3" * 64,
                      risk_off=0.05, warn=0.025, fill_count=1),
        reason="CapitalPoolReadError", created=f"{d0}T06:00:00Z", event_id=f"{rt}-d0-06",
    )
    rest = [
        _ladder_event(
            "idle", rt, i, d, tenant="tenant-dev", created=f"{d}T06:00:00Z",
            event_id=f"{rt}-d{i}", version="3.0", digest="3" * 64,
            risk_off=0.05, warn=0.025, fill_count=1,
        )
        for i, d in enumerate(days[2:], start=2)
    ]
    seq = [e_d0_07, e_d1_06, e_d0_06, *rest]
    reader_ev = _r8_reader_events(seq)

    fresh = RuntimeSummaryProjectionStore(path=str(tmp_path / "fresh.json"))
    for ev in seq:
        fresh.project_event(copy.deepcopy(ev))
    fresh_served = fresh.get(rt, tenant_id="tenant-dev")
    fresh.close()

    legacy_path = tmp_path / "legacy.json"
    _write_real_b9495a9d_summary(legacy_path, seq)
    catalog = _r8_catalog(rt, reader_ev)
    up = RuntimeSummaryProjectionStore(path=str(legacy_path))
    stats = up.backfill_pool_risk_ladder_history(
        _r8_reader(reader_ev),
        binding_store=catalog,
        expected_event_inventory=lambda **_k: {e["event_id"]: e["binding_id"] for e in reader_ev},
    )
    assert stats["verified"] == 1
    up_served = up.get(rt, tenant_id="tenant-dev")
    up.close()

    assert fresh_served["pool_risk_snapshots"][0]["policy_ref"]["unavailable_reason"] == "CapitalPoolReadError"
    assert up_served["pool_risk_snapshots"][0]["policy_ref"]["unavailable_reason"] == "CapitalPoolReadError"
    _r9_assert_parity(
        monkeypatch, pool_policy, policy, dev_check, parent_check, fresh_served, up_served, days[-1],
        expected_verdict="failed", expected_code=1,
    )


@pytest.mark.parametrize("e07_kind", ["no_policy", "read_error"])
@pytest.mark.parametrize("e06_kind", ["resolved", "read_error"])
@pytest.mark.parametrize("order", ["07_then_06", "06_then_07"])
def test_round10_finding3_rank1_replay_uses_real_ledger_measurements(
    tmp_path, monkeypatch, e07_kind, e06_kind, order
):
    """Codex R10 Finding 3: rank=1 replay syncs real cash/equity (never 1.0 placeholder)."""
    if e07_kind == "read_error" and e06_kind == "read_error":
        pytest.skip("covered by distinct missing/resolved combinations")
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    dev_check = _load_daily_check()
    parent_check = _load_parent_acceptance_check()

    days = _trading_days_from(date(2026, 12, 8), 20)
    d0 = days[0]
    rt = f"rt-r10f3-{e07_kind}-{e06_kind}-{order}"
    e07 = _ladder_event(
        "idle", rt, 0, d0, tenant="tenant-dev", created=f"{d0}T07:00:00Z",
        event_id=f"{rt}-07", version="3.0", digest="3" * 64,
        risk_off=0.05, warn=0.025, fill_count=1,
    )
    e07["metadata"]["account_facts"]["cash"] = 98500.0
    e07["metadata"]["account_facts"]["realized_pnl"] = -1500.0
    if e07_kind == "no_policy":
        e07 = _r9_strip_pol(e07)
    else:
        e07 = _unavail(e07, reason="CapitalPoolReadError", created=f"{d0}T07:00:00Z", event_id=f"{rt}-07")

    e06 = _ladder_event(
        "idle", rt, 0, d0, tenant="tenant-dev", created=f"{d0}T06:00:00Z",
        event_id=f"{rt}-06", version="3.0", digest="3" * 64,
        risk_off=0.05, warn=0.025, fill_count=1,
    )
    e06["metadata"]["account_facts"]["cash"] = 100000.0
    if e06_kind == "read_error":
        e06 = _unavail(e06, reason="CapitalPoolReadError", created=f"{d0}T06:00:00Z", event_id=f"{rt}-06")

    pair = [e07, e06] if order == "07_then_06" else [e06, e07]
    rest = [
        _ladder_event(
            "idle", rt, i, d, tenant="tenant-dev", created=f"{d}T06:00:00Z",
            event_id=f"{rt}-d{i}", version="3.0", digest="3" * 64,
            risk_off=0.05, warn=0.025, fill_count=1,
        )
        for i, d in enumerate(days[1:], start=1)
    ]
    seq = [*pair, *rest]
    reader_ev = _r8_reader_events(seq)

    fresh = RuntimeSummaryProjectionStore(path=str(tmp_path / "fresh.json"))
    for ev in seq:
        fresh.project_event(copy.deepcopy(ev))
    fresh_served = fresh.get(rt, tenant_id="tenant-dev")
    fresh.close()

    legacy_path = tmp_path / "legacy.json"
    _write_real_b9495a9d_summary(legacy_path, seq)
    catalog = _r8_catalog(rt, reader_ev)
    up = RuntimeSummaryProjectionStore(path=str(legacy_path))
    stats = up.backfill_pool_risk_ladder_history(
        _r8_reader(reader_ev),
        binding_store=catalog,
        expected_event_inventory=lambda **_k: {e["event_id"]: e["binding_id"] for e in reader_ev},
    )
    assert stats["verified"] == 1
    up_raw = next(iter(up._summaries.values()))
    assert all("_sim_measured" not in r for r in up_raw[prs.ROWS_KEY])
    up_served = up.get(rt, tenant_id="tenant-dev")
    up.close()

    assert fresh_served["pool_risk_snapshots"][0]["equity"] == 98500.0
    assert up_served["pool_risk_snapshots"][0]["equity"] == 98500.0
    assert fresh_served["pool_risk_snapshots"][0]["cash"] == 98500.0
    assert up_served["pool_risk_snapshots"][0]["cash"] == 98500.0
    assert _r10_strip_history_meta(up_served["pool_risk_snapshots"]) == _r10_strip_history_meta(
        fresh_served["pool_risk_snapshots"]
    )
    exp_verdict, exp_code = ("failed", 1) if e06_kind == "read_error" else ("passed", 0)
    _r9_assert_parity(
        monkeypatch, pool_policy, policy, dev_check, parent_check, fresh_served, up_served, days[-1],
        expected_verdict=exp_verdict, expected_code=exp_code,
    )


@pytest.mark.parametrize("order", ["07_d1_06", "d1_07_06", "06_07_d1"])
def test_round10_finding4_bidirectional_calendar_basis_calibration(tmp_path, monkeypatch, order):
    """Codex R10 Finding 4: calendar_basis calibrates bidirectionally on provable day calendar."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    dev_check = _load_daily_check()
    parent_check = _load_parent_acceptance_check()

    days = _trading_days_from(date(2026, 12, 8), 20)
    d0, d1 = days[0], days[1]
    rt = f"rt-r10f4-{order}"
    e_d0_07 = _ladder_event(
        "idle", rt, 0, d0, tenant="tenant-dev", created=f"{d0}T07:00:00Z",
        event_id=f"{rt}-d0-07", version="3.0", digest="3" * 64,
        risk_off=0.05, warn=0.025, fill_count=1,
    )
    e_d1_val = _ladder_event(
        "valuation", rt, 1, d1, tenant="tenant-dev", created=f"{d1}T06:00:00Z",
        event_id=f"{rt}-d1-val", version="3.0", digest="3" * 64,
        risk_off=0.05, warn=0.025, fill_count=1,
    )
    e_d0_06 = _unavail(
        _ladder_event("idle", rt, 0, d0, tenant="tenant-dev", created=f"{d0}T06:00:00Z",
                      event_id=f"{rt}-d0-06", version="3.0", digest="3" * 64,
                      risk_off=0.05, warn=0.025, fill_count=1),
        reason="CapitalPoolReadError", created=f"{d0}T06:00:00Z", event_id=f"{rt}-d0-06",
    )
    if order == "07_d1_06":
        head = [e_d0_07, e_d1_val, e_d0_06]
    elif order == "d1_07_06":
        head = [e_d1_val, e_d0_07, e_d0_06]
    else:
        head = [e_d0_06, e_d0_07, e_d1_val]
    rest = [
        _ladder_event(
            "idle", rt, i, d, tenant="tenant-dev", created=f"{d}T06:00:00Z",
            event_id=f"{rt}-d{i}", version="3.0", digest="3" * 64,
            risk_off=0.05, warn=0.025, fill_count=1,
        )
        for i, d in enumerate(days[2:], start=2)
    ]
    seq = [*head, *rest]
    reader_ev = _r8_reader_events(seq)

    fresh = RuntimeSummaryProjectionStore(path=str(tmp_path / "fresh.json"))
    for ev in seq:
        fresh.project_event(copy.deepcopy(ev))
    fresh_served = fresh.get(rt, tenant_id="tenant-dev")
    fresh.close()

    legacy_path = tmp_path / "legacy.json"
    _write_real_b9495a9d_summary(legacy_path, seq)
    catalog = _r8_catalog(rt, reader_ev)
    up = RuntimeSummaryProjectionStore(path=str(legacy_path))
    stats = up.backfill_pool_risk_ladder_history(
        _r8_reader(reader_ev),
        binding_store=catalog,
        expected_event_inventory=lambda **_k: {e["event_id"]: e["binding_id"] for e in reader_ev},
    )
    assert stats["verified"] == 1
    up_served = up.get(rt, tenant_id="tenant-dev")
    up.close()

    assert fresh_served["pool_risk_snapshots"][0]["calendar_basis"] == "weekday_default_no_evidence"
    assert up_served["pool_risk_snapshots"][0]["calendar_basis"] == "weekday_default_no_evidence"
    assert all(r["calendar_basis"] == "governed_calendar_evidence" for r in fresh_served["pool_risk_snapshots"][1:])
    assert all(r["calendar_basis"] == "governed_calendar_evidence" for r in up_served["pool_risk_snapshots"][1:])
    assert _r10_strip_history_meta(up_served["pool_risk_snapshots"]) == _r10_strip_history_meta(
        fresh_served["pool_risk_snapshots"]
    )
    _r9_assert_parity(
        monkeypatch, pool_policy, policy, dev_check, parent_check, fresh_served, up_served, days[-1],
        expected_verdict="passed", expected_code=0,
    )


def _r11_make_policy_event(
    rt: str,
    idx: int,
    day: date,
    hour: str,
    kind: str,
    *,
    cash: float = 100000.0,
    realized_pnl: float = 0.0,
    event_id: str,
    pool: str = POOL,
    mode: str = "idle",
):
    if kind == "resolved_05":
        ev = _ladder_event(
            mode, rt, idx, day, pool=pool, tenant="tenant-dev", created=f"{day}T{hour}:00:00Z",
            event_id=event_id, version="3.0", digest="3" * 64,
            risk_off=0.05, warn=0.025, fill_count=1,
        )
    elif kind == "missing_limits":
        ev = _ladder_event(
            mode, rt, idx, day, pool=pool, tenant="tenant-dev", created=f"{day}T{hour}:00:00Z",
            event_id=event_id, version="3.0", digest="3" * 64,
            risk_off=None, warn=None, fill_count=1,
        )
    elif kind == "no_policy":
        ev = _r9_strip_pol(_ladder_event(
            mode, rt, idx, day, pool=pool, tenant="tenant-dev", created=f"{day}T{hour}:00:00Z",
            event_id=event_id, version="3.0", digest="3" * 64,
            risk_off=0.05, warn=0.025, fill_count=1,
        ))
    elif kind == "read_error":
        ev = _unavail(
            _ladder_event(
                mode, rt, idx, day, pool=pool, tenant="tenant-dev", created=f"{day}T{hour}:00:00Z",
                event_id=event_id, version="3.0", digest="3" * 64,
                risk_off=0.05, warn=0.025, fill_count=1,
            ),
            reason="CapitalPoolReadError", created=f"{day}T{hour}:00:00Z", event_id=event_id,
        )
    else:
        raise ValueError(f"unknown kind: {kind}")
    if mode == "idle":
        ev["metadata"]["account_facts"]["cash"] = cash
        ev["metadata"]["account_facts"]["realized_pnl"] = realized_pnl
    return ev


def _r11_plain_hb(rt: str, day: date, hour: str, event_id: str, *, pool: str = POOL) -> dict:
    hb = {
        **_event("heartbeat", created_at=f"{day}T{hour}:00:00Z"),
        "tenant_id": "tenant-dev",
        "runtime_id": rt,
        "binding_id": "rtb-paper-001",
        "capital_pool_id": pool,
        "event_id": event_id,
    }
    meta = dict(hb.get("metadata") or {})
    meta.pop("account_facts", None)
    meta.pop("risk_policy_facts", None)
    meta["runtime_binding_id"] = "rtb-paper-001"
    hb["metadata"] = meta
    return hb


@pytest.mark.parametrize(
    "e07_kind,e06_kind",
    [
        ("resolved_05", "resolved_05"),
        ("resolved_05", "missing_limits"),
        ("missing_limits", "resolved_05"),
        ("no_policy", "resolved_05"),
        ("resolved_05", "no_policy"),
        ("read_error", "resolved_05"),
        ("resolved_05", "read_error"),
        ("no_policy", "missing_limits"),
        ("missing_limits", "no_policy"),
        ("read_error", "missing_limits"),
        ("missing_limits", "read_error"),
        ("no_policy", "read_error"),
        ("read_error", "no_policy"),
        ("read_error", "read_error"),
    ],
)
@pytest.mark.parametrize("order", ["07_then_06", "06_then_07"])
def test_round11_finding1_measurement_vs_policy_chronology_and_next_day_heartbeat(
    tmp_path, monkeypatch, e07_kind, e06_kind, order
):
    """Codex R11 Finding 1: measurement & policy precedence are independent and ACCOUNT_KEY reconciles."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    dev_check = _load_daily_check()
    parent_check = _load_parent_acceptance_check()

    days = _trading_days_from(date(2026, 12, 8), 20)
    d0, d1 = days[0], days[1]
    rt = f"rt-r11f1-{e07_kind}-{e06_kind}-{order}"
    e07 = _r11_make_policy_event(
        rt, 0, d0, "07", e07_kind, cash=98500.0, realized_pnl=-1500.0, event_id=f"{rt}-07"
    )
    e06 = _r11_make_policy_event(
        rt, 0, d0, "06", e06_kind, cash=100000.0, realized_pnl=0.0, event_id=f"{rt}-06"
    )
    pair = [e07, e06] if order == "07_then_06" else [e06, e07]
    hb_d1 = _r11_plain_hb(rt, d1, "06", f"{rt}-d1-hb")
    rest = [
        _ladder_event(
            "idle", rt, i, d, tenant="tenant-dev", created=f"{d}T06:00:00Z",
            event_id=f"{rt}-d{i}", version="3.0", digest="3" * 64,
            risk_off=0.05, warn=0.025, fill_count=1,
        )
        for i, d in enumerate(days[2:], start=2)
    ]
    seq = [*pair, hb_d1, *rest]
    reader_ev = _r8_reader_events(seq)

    fresh = RuntimeSummaryProjectionStore(path=str(tmp_path / "fresh.json"))
    for ev in seq:
        fresh.project_event(copy.deepcopy(ev))
    fresh_raw = copy.deepcopy(next(iter(fresh._summaries.values())))
    fresh_served = fresh.get(rt, tenant_id="tenant-dev")
    fresh.close()

    legacy_path = tmp_path / "legacy.json"
    _write_real_b9495a9d_summary(legacy_path, seq)
    catalog = _r8_catalog(rt, reader_ev)
    up = RuntimeSummaryProjectionStore(path=str(legacy_path))
    stats = up.backfill_pool_risk_ladder_history(
        _r8_reader(reader_ev),
        binding_store=catalog,
        expected_event_inventory=lambda **_k: {e["event_id"]: e["binding_id"] for e in reader_ev},
    )
    assert stats["verified"] == 1
    up_raw = copy.deepcopy(next(iter(up._summaries.values())))
    up_served = up.get(rt, tenant_id="tenant-dev")
    up.close()

    if not _r31_parity_or_proven_ambiguity(seq, fresh_served, up_served):
        _r30_assert_refused(monkeypatch, fresh_served, up_served, days[-1])
        return

    assert set(up_raw[prs.ACCOUNT_KEY].keys()) <= {"initial_cash", "cash", "fill_count", "as_of"}
    assert all("_sim_measured" not in r for r in up_raw[prs.ROWS_KEY])
    assert fresh_raw[prs.ACCOUNT_KEY] == up_raw[prs.ACCOUNT_KEY]
    assert set(up_raw[prs.ACCOUNT_KEY].keys()) <= {"initial_cash", "cash", "fill_count", "as_of"}
    assert all("_sim_measured" not in r for r in up_raw[prs.ROWS_KEY])
    assert fresh_served["pool_risk_snapshots"][0]["equity"] == 98500.0
    assert up_served["pool_risk_snapshots"][0]["equity"] == 98500.0
    assert fresh_served["pool_risk_snapshots"][0]["cash"] == 98500.0
    assert up_served["pool_risk_snapshots"][0]["cash"] == 98500.0
    assert fresh_served["pool_risk_snapshots"][0]["drawdown_pct"] == 0.015
    assert up_served["pool_risk_snapshots"][0]["drawdown_pct"] == 0.015
    assert fresh_served["pool_risk_snapshots"][1]["equity"] == 98500.0
    assert up_served["pool_risk_snapshots"][1]["equity"] == 98500.0
    assert fresh_served["pool_risk_snapshots"][1]["drawdown_pct"] == 0.015
    assert up_served["pool_risk_snapshots"][1]["drawdown_pct"] == 0.015
    if e07_kind == "resolved_05" and e06_kind == "resolved_05":
        assert up_served["pool_risk_snapshots"][0]["drawdown_utilisation"] == 0.3
        assert up_served["pool_risk_snapshots"][1]["drawdown_utilisation"] == 0.3
    assert _r10_strip_history_meta(up_served["pool_risk_snapshots"]) == _r10_strip_history_meta(
        fresh_served["pool_risk_snapshots"]
    )
    assert up_served["pool_observations"] == fresh_served["pool_observations"]
    assert up_served["pool_drawdown_ladder_history"] == fresh_served["pool_drawdown_ladder_history"]

    if (e07_kind, e06_kind) in (
        ("resolved_05", "resolved_05"),
        ("resolved_05", "missing_limits"),
        ("no_policy", "resolved_05"),
        ("resolved_05", "no_policy"),
        ("resolved_05", "read_error"),
    ):
        exp_verdict, exp_code = "passed", 0
    elif e07_kind == "read_error" and e06_kind == "resolved_05":
        exp_verdict, exp_code = None, None
    else:
        exp_verdict, exp_code = "failed", 1
    _r9_assert_parity(
        monkeypatch, pool_policy, policy, dev_check, parent_check, fresh_served, up_served, days[-1],
        expected_verdict=exp_verdict, expected_code=exp_code,
    )

    # Post-upgrade next-day plain heartbeat must stay at 98500.0 (never revert to 100000.0).
    if (e07_kind, e06_kind) == ("resolved_05", "resolved_05") and order == "07_then_06":
        post_path = tmp_path / "post_hb.json"
        _write_real_b9495a9d_summary(post_path, pair)
        pair_ev = _r8_reader_events(pair)
        post = RuntimeSummaryProjectionStore(path=str(post_path))
        st_post = post.backfill_pool_risk_ladder_history(
            _r8_reader(pair_ev),
            binding_store=_r8_catalog(rt, pair_ev),
            expected_event_inventory=lambda **_k: {e["event_id"]: e["binding_id"] for e in pair_ev},
        )
        assert st_post["verified"] == 1
        post_raw = copy.deepcopy(next(iter(post._summaries.values())))
        assert post_raw[prs.ACCOUNT_KEY]["cash"] == 98500.0
        post.project_event(copy.deepcopy(hb_d1))
        post_served = post.get(rt, tenant_id="tenant-dev")
        post.close()
        assert post_served["pool_risk_snapshots"][0]["equity"] == 98500.0
        assert post_served["pool_risk_snapshots"][1]["equity"] == 98500.0
        assert post_served["pool_risk_snapshots"][1]["drawdown_utilisation"] == 0.3

    # Out-of-order d0 06Z -> d1 plain heartbeat -> d0 07Z must propagate 98500.0 to d1.
    if (e07_kind, e06_kind) == ("resolved_05", "resolved_05") and order == "06_then_07":
        ooo_seq = [e06, hb_d1, e07, *rest]
        ooo_reader_ev = _r8_reader_events(ooo_seq)
        ooo_fresh = RuntimeSummaryProjectionStore(path=str(tmp_path / "ooo_fresh.json"))
        for ev in ooo_seq:
            ooo_fresh.project_event(copy.deepcopy(ev))
        ooo_fresh_served = ooo_fresh.get(rt, tenant_id="tenant-dev")
        ooo_fresh.close()

        ooo_legacy = tmp_path / "ooo_legacy.json"
        _write_real_b9495a9d_summary(ooo_legacy, ooo_seq)
        ooo_up = RuntimeSummaryProjectionStore(path=str(ooo_legacy))
        st_ooo = ooo_up.backfill_pool_risk_ladder_history(
            _r8_reader(ooo_reader_ev),
            binding_store=_r8_catalog(rt, ooo_reader_ev),
            expected_event_inventory=lambda **_k: {e["event_id"]: e["binding_id"] for e in ooo_reader_ev},
        )
        assert st_ooo["verified"] == 1
        ooo_up_served = ooo_up.get(rt, tenant_id="tenant-dev")
        ooo_up.close()

        assert ooo_fresh_served["pool_risk_snapshots"][0]["equity"] == 98500.0
        assert ooo_fresh_served["pool_risk_snapshots"][1]["equity"] == 98500.0
        assert ooo_up_served["pool_risk_snapshots"][0]["equity"] == 98500.0
        assert ooo_up_served["pool_risk_snapshots"][1]["equity"] == 98500.0
        assert _r10_strip_history_meta(ooo_up_served["pool_risk_snapshots"]) == _r10_strip_history_meta(
            ooo_fresh_served["pool_risk_snapshots"]
        )


@pytest.mark.parametrize(
    "perm",
    [
        (0, 1, 2),
        (0, 2, 1),
        (1, 0, 2),
        (1, 2, 0),
        (2, 0, 1),
        (2, 1, 0),
    ],
)
def test_round11_finding2_per_day_failure_not_masked_by_later_day_failure(tmp_path, monkeypatch, perm):
    """Codex R11 Finding 2: d1's failure never masks d0's later same-day failure."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    dev_check = _load_daily_check()
    parent_check = _load_parent_acceptance_check()

    days = _trading_days_from(date(2026, 12, 8), 20)
    d0, d1 = days[0], days[1]
    rt = f"rt-r11f2-{''.join(map(str, perm))}"
    e_d0_06 = _r11_make_policy_event(rt, 0, d0, "06", "resolved_05", event_id=f"{rt}-d0-06")
    e_d1_06 = _r11_make_policy_event(rt, 1, d1, "06", "read_error", event_id=f"{rt}-d1-06")
    e_d0_07 = _r11_make_policy_event(rt, 0, d0, "07", "read_error", event_id=f"{rt}-d0-07")
    tri = (e_d0_06, e_d1_06, e_d0_07)
    rest = [
        _ladder_event(
            "idle", rt, i, d, tenant="tenant-dev", created=f"{d}T06:00:00Z",
            event_id=f"{rt}-d{i}", version="3.0", digest="3" * 64,
            risk_off=0.05, warn=0.025, fill_count=1,
        )
        for i, d in enumerate(days[2:], start=2)
    ]
    seq = [tri[perm[0]], tri[perm[1]], tri[perm[2]], *rest]
    reader_ev = _r8_reader_events(seq)

    fresh = RuntimeSummaryProjectionStore(path=str(tmp_path / "fresh.json"))
    for ev in seq:
        fresh.project_event(copy.deepcopy(ev))
    fresh_served = fresh.get(rt, tenant_id="tenant-dev")
    fresh.close()

    legacy_path = tmp_path / "legacy.json"
    _write_real_b9495a9d_summary(legacy_path, seq)
    catalog = _r8_catalog(rt, reader_ev)
    up = RuntimeSummaryProjectionStore(path=str(legacy_path))
    stats = up.backfill_pool_risk_ladder_history(
        _r8_reader(reader_ev),
        binding_store=catalog,
        expected_event_inventory=lambda **_k: {e["event_id"]: e["binding_id"] for e in reader_ev},
    )
    assert stats["verified"] == 1
    up_served = up.get(rt, tenant_id="tenant-dev")
    up.close()

    expected_u = {"reason": "CapitalPoolReadError", "observed_at": f"{d0}T07:00:00Z"}
    assert fresh_served["pool_risk_snapshots"][0]["drawdown_limit"] == 0.05
    assert up_served["pool_risk_snapshots"][0]["drawdown_limit"] == 0.05
    assert fresh_served["pool_risk_snapshots"][0]["policy_unavailable"] == expected_u
    assert up_served["pool_risk_snapshots"][0]["policy_unavailable"] == expected_u
    assert fresh_served["pool_risk_snapshots"][1]["policy_ref"]["unavailable_reason"] == "CapitalPoolReadError"
    assert up_served["pool_risk_snapshots"][1]["policy_ref"]["unavailable_reason"] == "CapitalPoolReadError"
    assert _r10_strip_history_meta(up_served["pool_risk_snapshots"]) == _r10_strip_history_meta(
        fresh_served["pool_risk_snapshots"]
    )
    _r9_assert_parity(
        monkeypatch, pool_policy, policy, dev_check, parent_check, fresh_served, up_served, days[-1],
        expected_verdict="failed", expected_code=1,
    )


@pytest.mark.parametrize("early_hour", ["06", "04"])
@pytest.mark.parametrize("order", ["d1_val07_err", "val07_d1_err", "err_val07_d1", "d1_err_val07"])
def test_round11_finding3_policyless_rank2_does_not_block_derived_recompute(
    tmp_path, monkeypatch, early_hour, order
):
    """Codex R11 Finding 3: policy-less rank=2 row never blocks explicit read-error recompute."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    dev_check = _load_daily_check()
    parent_check = _load_parent_acceptance_check()

    days = _trading_days_from(date(2026, 12, 8), 20)
    d0, d1 = days[0], days[1]
    rt = f"rt-r11f3-{early_hour}-{order}"
    e_d1 = _r11_make_policy_event(rt, 1, d1, "06", "no_policy", event_id=f"{rt}-d1")
    e_val07 = _r11_make_policy_event(
        rt, 0, d0, "07", "no_policy", mode="valuation", event_id=f"{rt}-val07"
    )
    e_err = _r11_make_policy_event(
        rt, 0, d0, early_hour, "read_error", mode="idle", event_id=f"{rt}-err{early_hour}"
    )
    by_name = {"d1": e_d1, "val07": e_val07, "err": e_err}
    rest = [
        _ladder_event(
            "idle", rt, i, d, tenant="tenant-dev", created=f"{d}T06:00:00Z",
            event_id=f"{rt}-d{i}", version="3.0", digest="3" * 64,
            risk_off=0.05, warn=0.025, fill_count=1,
        )
        for i, d in enumerate(days[2:], start=2)
    ]
    seq = [*[by_name[k] for k in order.split("_")], *rest]
    reader_ev = _r8_reader_events(seq)

    fresh = RuntimeSummaryProjectionStore(path=str(tmp_path / "fresh.json"))
    for ev in seq:
        fresh.project_event(copy.deepcopy(ev))
    fresh_served = fresh.get(rt, tenant_id="tenant-dev")
    fresh.close()

    legacy_path = tmp_path / "legacy.json"
    _write_real_b9495a9d_summary(legacy_path, seq)
    catalog = _r8_catalog(rt, reader_ev)
    up = RuntimeSummaryProjectionStore(path=str(legacy_path))
    stats = up.backfill_pool_risk_ladder_history(
        _r8_reader(reader_ev),
        binding_store=catalog,
        expected_event_inventory=lambda **_k: {e["event_id"]: e["binding_id"] for e in reader_ev},
    )
    assert stats["verified"] == 1
    up_served = up.get(rt, tenant_id="tenant-dev")
    up.close()

    assert fresh_served["pool_risk_snapshots"][0]["policy_ref"]["unavailable_reason"] == "risk_policy_facts_missing"
    assert up_served["pool_risk_snapshots"][0]["policy_ref"]["unavailable_reason"] == "risk_policy_facts_missing"
    assert fresh_served["pool_risk_snapshots"][1]["policy_ref"]["unavailable_reason"] == "CapitalPoolReadError"
    assert up_served["pool_risk_snapshots"][1]["policy_ref"]["unavailable_reason"] == "CapitalPoolReadError"
    assert _r10_strip_history_meta(up_served["pool_risk_snapshots"]) == _r10_strip_history_meta(
        fresh_served["pool_risk_snapshots"]
    )
    _r9_assert_parity(
        monkeypatch, pool_policy, policy, dev_check, parent_check, fresh_served, up_served, days[-1],
        expected_verdict="failed", expected_code=1,
    )


_REAL_NOTE_UNSEEN_READS = prs.note_unseen_reads


def _assume_account_coverage(monkeypatch):
    """Exercise the reconciliation behind the coverage refusal.

    A b9495a9d summary with a heartbeat or a rollover proves no account-read coverage, and no shipped
    source contract supplies it, so this stands in for one. ``_r12_upgrade_twice`` also runs the real
    gate and requires it to differ only by refusing.
    """
    def proven(current):
        current.setdefault(prs.HEARTBEAT_SEEN_KEY, "")
        return False

    monkeypatch.setattr(prs, "note_unseen_reads", proven)


@contextlib.contextmanager
def _account_coverage():
    """``_assume_account_coverage`` for one ``with`` block."""
    with pytest.MonkeyPatch.context() as patch:
        _assume_account_coverage(patch)
        yield


def _assert_only_refuses(refused, assumed):
    """``refused`` keeps every amount and policy of ``assumed``; a risk value is the same or unknown."""
    rows, others = refused["pool_risk_snapshots"], assumed["pool_risk_snapshots"]
    assert [r["as_of"] for r in rows] == [r["as_of"] for r in others]
    for row, other in zip(rows, others):
        for key in ("equity", "cash", "policy_ref", "drawdown_limit", "drawdown_warn_limit"):
            assert row.get(key) == other.get(key), (row["as_of"], key)
        for key in ("peak_equity", "drawdown_pct", "drawdown_utilisation", "ladder_state"):
            assert row.get(key) in (None, other.get(key)), (row["as_of"], key)


def _r12_upgrade_twice(tmp_path, seq, rt):
    """Real b9495a9d persistence, then two startups against the #9448 reader and inventory."""
    reader_ev = _r8_reader_events(seq)
    # Like that reader, state the order ingest accepted each event: the order the older writer saw.
    arrival = {e["event_id"]: n for n, e in enumerate(seq, 1)}
    reader_ev = _ReaderEvents(dict(e, ingested_seq=arrival[e["event_id"]]) for e in reader_ev)
    reader_ev.held = list(seq)
    path = tmp_path / "legacy.json"
    _write_real_b9495a9d_summary(path, seq)
    served = []
    for _ in range(2):
        store = RuntimeSummaryProjectionStore(path=str(path))
        store.backfill_pool_risk_ladder_history(
            _r8_reader(reader_ev),
            binding_store=_r8_catalog(rt, reader_ev),
            expected_event_inventory=lambda **_k: {e["event_id"]: e["binding_id"] for e in reader_ev},
        )
        served.append(store.get(rt, tenant_id="tenant-dev"))
        store.close()
    assert served[0]["pool_risk_snapshots"] == served[1]["pool_risk_snapshots"]
    if prs.note_unseen_reads is not _REAL_NOTE_UNSEEN_READS:
        (tmp_path / "gated").mkdir(exist_ok=True)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(prs, "note_unseen_reads", _REAL_NOTE_UNSEEN_READS)
            _assert_only_refuses(_r12_upgrade_twice(tmp_path / "gated", seq, rt)[1], served[1])
    return path, served[1]


def _r12_fresh(tmp_path, seq, rt):
    store = RuntimeSummaryProjectionStore(path=str(tmp_path / "fresh.json"))
    for ev in seq:
        store.project_event(copy.deepcopy(ev))
    served = store.get(rt, tenant_id="tenant-dev")
    store.close()
    return served


def _r12_idle(rt, i, day, hour="06", cash=100000.0, event_id=None):
    ev = _ladder_event(
        "idle", rt, i, day, tenant="tenant-dev", created=f"{day}T{hour}:00:00Z",
        event_id=event_id or f"{rt}-d{i}", version="3.0", digest="3" * 64,
        risk_off=0.05, warn=0.025, fill_count=1,
    )
    ev["metadata"]["account_facts"].update(cash=cash, realized_pnl=cash - 100000.0)
    return ev


def _r12_account_only_heartbeat(rt, day, hour, cash):
    hb = _r11_plain_hb(rt, day, hour, f"{rt}-account-only-{hour}")
    hb["metadata"]["account_facts"] = _r12_idle(rt, 0, day, hour, cash)["metadata"]["account_facts"]
    return hb


@pytest.mark.parametrize("cash,utilisation", [(93500.0, 1.3), (98500.0, 0.3)])
@pytest.mark.parametrize("trailing_snapshots", [0, 18])
def test_round12_upgrade_keeps_account_facts_outside_event_inventory(tmp_path, cash, utilisation, trailing_snapshots):
    """R12 finding 1: the policy inventory never covers account-only heartbeats."""
    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = "rt-r12f1"
    seq = [
        _r12_idle(rt, 0, days[0]),
        _r12_account_only_heartbeat(rt, days[0], "07", cash),
        _r11_plain_hb(rt, days[1], "06", f"{rt}-d1-hb"),
        *[_r12_idle(rt, i, d) for i, d in enumerate(days[2:2 + trailing_snapshots], start=2)],
    ]
    fresh = _r12_fresh(tmp_path, seq, rt)
    path, upgraded = _r12_upgrade_twice(tmp_path, seq, rt)
    # The b9495a9d heartbeats leave account-read coverage unproven: amounts stay, every peak is refused.
    for row in upgraded["pool_risk_snapshots"][:2]:
        assert (row["equity"], row["cash"], row["drawdown_utilisation"]) == (cash, cash, None)
    _r15_assert_parity_or_refused(upgraded, fresh, unproven_days=days)
    if not trailing_snapshots:  # ACCOUNT_KEY must still hold the newer book for the next heartbeat
        store = RuntimeSummaryProjectionStore(path=str(path))
        store.project_event(_r11_plain_hb(rt, days[2], "06", f"{rt}-d2-hb"))
        row = store.get(rt, tenant_id="tenant-dev")["pool_risk_snapshots"][-1]
        store.close()
        assert (row["as_of"], row["cash"]) == (days[2].isoformat(), cash)


def test_round12_newer_ledger_book_outside_inventory_wins_over_equal_older_value(tmp_path):
    """An account-only value equal to an older inventoried one is still newer than a later inventory value."""
    days = _trading_days_from(date(2026, 12, 8), 2)
    rt = "rt-r12f1-book"
    seq = [
        _r12_idle(rt, 0, days[0]),
        _r12_idle(rt, 0, days[0], "07", 93500.0, event_id=f"{rt}-07"),
        _r12_account_only_heartbeat(rt, days[0], "08", 100000.0),
    ]
    fresh = _r12_fresh(tmp_path, seq, rt)
    _, upgraded = _r12_upgrade_twice(tmp_path, seq, rt)
    assert upgraded["pool_risk_snapshots"][0]["cash"] == 100000.0
    _r15_assert_parity_or_refused(upgraded, fresh, unproven_days=[days[0]])


@pytest.mark.parametrize("first_day_kind", ["resolved_05", "missing_limits"])
@pytest.mark.parametrize("order", [(0, 2, 1), (2, 0, 1), (0, 1, 2)])
def test_round12_carried_valuation_policy_has_one_source_label(tmp_path, first_day_kind, order):
    """R12 finding 2: a valuation policy carried across days is labelled the same in every order."""
    days = _trading_days_from(date(2026, 12, 8), 3)
    rt = "rt-r12f2"
    events = [
        _r11_make_policy_event(rt, 0, days[0], "06", first_day_kind, mode="valuation", event_id=f"{rt}-0"),
        _r11_make_policy_event(rt, 1, days[1], "06", "no_policy", event_id=f"{rt}-1"),
        _r11_make_policy_event(rt, 2, days[2], "06", "resolved_05", event_id=f"{rt}-2"),
    ]
    seq = [events[i] for i in order]
    fresh = _r12_fresh(tmp_path, seq, rt)
    _, upgraded = _r12_upgrade_twice(tmp_path, seq, rt)
    assert [r["policy_ref"] for r in upgraded["pool_risk_snapshots"]] == [
        r["policy_ref"] for r in fresh["pool_risk_snapshots"]
    ]
    assert upgraded["pool_observations"] == fresh["pool_observations"]


def _r13_measurements(served):
    return [(r["as_of"], r["equity"], r["cash"], r["drawdown_utilisation"]) for r in served["pool_risk_snapshots"]]


def _r13_assert_same_health(left, right):
    assert _r13_measurements(left) == _r13_measurements(right)
    assert [(o["date"], o["drawdown"], o["drawdown_limit"]) for o in left["pool_observations"]] == [
        (o["date"], o["drawdown"], o["drawdown_limit"]) for o in right["pool_observations"]
    ]
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    assert pool_policy.pool_health([], {}, left["pool_observations"], policy) == pool_policy.pool_health(
        [], {}, right["pool_observations"], policy
    )


@pytest.mark.parametrize(
    "first_day,later_cash,expected_first,expected_utilisation",
    [
        # account-only 93500 is later than the 06Z read; only later days repeat 93500.
        ("account_only_after", 93500.0, 93500.0, 1.3),
        # 07Z inventoried 93500, then account-only back to 100000; only the old 06Z value matches.
        ("account_only_reverts", 98500.0, 100000.0, 0.0),
    ],
)
def test_round13_equal_value_elsewhere_in_inventory_never_authorises_overwrite(
    tmp_path, first_day, later_cash, expected_first, expected_utilisation
):
    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r13f1-{first_day}"
    head = [_r12_idle(rt, 0, days[0])]
    if first_day == "account_only_after":
        head.append(_r12_account_only_heartbeat(rt, days[0], "07", 93500.0))
    else:
        head.append(_r12_idle(rt, 0, days[0], "07", 93500.0, event_id=f"{rt}-07"))
        head.append(_r12_account_only_heartbeat(rt, days[0], "08", 100000.0))
    seq = [*head, *[_r12_idle(rt, i, d, cash=later_cash) for i, d in enumerate(days[1:], start=1)]]
    fresh = _r12_fresh(tmp_path, seq, rt)
    _, upgraded = _r12_upgrade_twice(tmp_path, seq, rt)
    # Later snapshots moved the ledger book on, so the account-only read on d0 has no timed evidence.
    assert _r13_measurements(upgraded)[0] == (days[0].isoformat(), expected_first, expected_first, None)
    assert _r13_measurements(fresh)[0][3] == expected_utilisation
    _r15_assert_parity_or_refused(upgraded, fresh, unproven_days=days)


@pytest.mark.parametrize("order", [(0, 1, 2), (0, 2, 1), (2, 0, 1), (2, 1, 0), (1, 0, 2), (1, 2, 0)])
def test_round13_later_equal_values_never_cover_the_middle_day(tmp_path, order):
    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r13f2-{''.join(map(str, order))}"
    events = [_r12_idle(rt, i, d, cash=93500.0 if i == 1 else 100000.0) for i, d in enumerate(days)]
    seq = [*[events[i] for i in order], *events[3:]]
    ordered_dir = tmp_path / "ordered"
    ordered_dir.mkdir()
    ordered = _r12_fresh(ordered_dir, events, rt)
    assert _r13_measurements(ordered)[1] == (days[1].isoformat(), 93500.0, 93500.0, 1.3)
    fresh = _r12_fresh(tmp_path, seq, rt)
    path, upgraded = _r12_upgrade_twice(tmp_path, seq, rt)
    _r13_assert_same_health(fresh, ordered)
    _r13_assert_same_health(upgraded, ordered)

    store = RuntimeSummaryProjectionStore(path=str(path))  # restart, then the next idle day
    store.project_event(_r11_plain_hb(rt, days[-1] + timedelta(days=1), "06", f"{rt}-next"))
    served = store.get(rt, tenant_id="tenant-dev")
    store.close()
    assert served["pool_risk_snapshots"][-1]["cash"] == 100000.0


@pytest.mark.parametrize("trailing_account_only", [False, True])
def test_round14_late_older_read_gives_way_and_later_account_update_survives(tmp_path, trailing_account_only):
    """R14 finding 1: d0 07Z 93500 then a late 06Z 100000, with and without a real 08Z recovery."""
    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r14f1-{int(trailing_account_only)}"
    head = [_r12_idle(rt, 0, days[0], "07", 93500.0, event_id=f"{rt}-07"), _r12_idle(rt, 0, days[0])]
    if trailing_account_only:
        head = [head[1], head[0], _r12_account_only_heartbeat(rt, days[0], "08", 100000.0)]
    seq = [*head, *[_r12_idle(rt, i, d) for i, d in enumerate(days[1:], start=1)]]
    fresh = _r12_fresh(tmp_path, seq, rt)
    _, upgraded = _r12_upgrade_twice(tmp_path, seq, rt)
    # An account-only write leaves only an unexplained revision: refused. A late older read is restored.
    expected = (100000.0, None) if trailing_account_only else (93500.0, 1.3)
    assert _r13_measurements(upgraded)[0][2:] == expected
    _r15_assert_parity_or_refused(upgraded, fresh, unproven_days=days if trailing_account_only else [])


_R14_REFUSED_D1 = frozenset({"0231", "0312", "0321", "1023", "1032", "1203", "2031", "2103"})


@pytest.mark.parametrize("order", list(itertools.permutations(range(4))))
def test_round14_account_read_later_never_backfills_an_earlier_day(tmp_path, order, monkeypatch):
    """R14 finding 2: a plain heartbeat on d1 must not copy the account observed on d2 back to d1."""
    _assume_account_coverage(monkeypatch)
    _current_release(monkeypatch, "_r12_idle")
    days = _trading_days_from(date(2026, 12, 8), 3)
    name = "".join(map(str, order))
    rt = f"rt-r14f2-{name}"
    events = [
        _r12_idle(rt, 0, days[0]),
        _r12_idle(rt, 1, days[1], cash=93500.0),
        _r12_idle(rt, 2, days[2]),
        _r11_plain_hb(rt, days[1], "07", f"{rt}-d1-hb"),
    ]
    seq = [events[i] for i in order]
    expected = [
        (days[0].isoformat(), 100000.0, 100000.0, 0.0),
        (days[1].isoformat(), 93500.0, 93500.0, 1.3),
        (days[2].isoformat(), 100000.0, 100000.0, 0.0),
    ]
    fresh = _r12_fresh(tmp_path, seq, rt)
    path, upgraded = _r12_upgrade_twice(tmp_path, seq, rt)
    assert _r13_measurements(fresh) == expected
    # The legacy d1 row is refused exactly in the orders that persisted it from another day's read.
    _r15_assert_parity_or_refused(
        upgraded, fresh, unproven_days=[days[1]] if name in _R14_REFUSED_D1 else []
    )

    store = RuntimeSummaryProjectionStore(path=str(path))  # restart, then replay the d1 heartbeat
    store.project_event(_r11_plain_hb(rt, days[1], "08", f"{rt}-d1-hb-again"))
    served = store.get(rt, tenant_id="tenant-dev")
    store.close()
    assert [r[:3] for r in _r13_measurements(served)] == [r[:3] for r in expected]


def _r15_health(served):
    pool_policy = _pool_health_module()
    return pool_policy.pool_health([], {}, served["pool_observations"], pool_policy.load_policy())["drawdown_utilisation"]


def _r15_assert_parity_or_refused(upgraded, fresh, unproven_days=()):
    """Equity and cash equal the fresh projection; drawdown differs only by being refused on ``unproven_days``."""
    fresh_rows, rows = fresh["pool_risk_snapshots"], upgraded["pool_risk_snapshots"]
    assert [(r["as_of"], r["equity"], r["cash"]) for r in rows] == [
        (r["as_of"], r["equity"], r["cash"]) for r in fresh_rows
    ]
    unproven = {d.isoformat() for d in unproven_days}
    for row, want in zip(rows, fresh_rows):
        refused = row["as_of"] in unproven
        assert row["drawdown_utilisation"] == (None if refused else want["drawdown_utilisation"]), row["as_of"]
    for obs, want in zip(upgraded["pool_observations"], fresh["pool_observations"]):
        refused = obs["date"] in unproven
        assert (obs["date"], obs["drawdown_limit"]) == (want["date"], want["drawdown_limit"])
        assert obs["drawdown"] == (None if refused else want["drawdown"])
    if len(rows) == 20:
        health = _r15_health(upgraded)
        if unproven:
            assert health["status"] == "unknown"
        else:
            assert health == _r15_health(fresh)


@pytest.mark.parametrize("first,late,peak_day_equity", [(110000.0, 100000.0, 110000.0), (100000.0, 93500.0, 100000.0)])
def test_round15_late_earlier_read_is_restored_in_both_directions(tmp_path, first, late, peak_day_equity):
    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r15f1-{int(first)}"
    seq = [
        _r12_idle(rt, 0, days[0], "07", first, event_id=f"{rt}-07"),
        _r12_idle(rt, 0, days[0], "06", late),
        *[_r12_idle(rt, i, d) for i, d in enumerate(days[1:], start=1)],
    ]
    fresh = _r12_fresh(tmp_path, seq, rt)
    _, upgraded = _r12_upgrade_twice(tmp_path, seq, rt)
    assert upgraded["pool_risk_snapshots"][0]["equity"] == peak_day_equity
    _r15_assert_parity_or_refused(upgraded, fresh)


@pytest.mark.parametrize("snapshot_hour,last_equity", [("06", 110000.0), ("04", 100000.0)])
def test_round15_account_only_peak_survives_and_its_day_is_refused(tmp_path, snapshot_hour, last_equity):
    """No timed evidence places the 07Z account-only read, so its day is never reported as known."""
    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r15f2-{snapshot_hour}"
    seq = [
        _r12_idle(rt, 0, days[0], snapshot_hour),
        _r12_account_only_heartbeat(rt, days[0], "07", 110000.0),
        *[_r12_idle(rt, i, d) for i, d in enumerate(days[1:-1], start=1)],
        _r12_idle(rt, 19, days[-1], cash=last_equity),
    ]
    fresh = _r12_fresh(tmp_path, seq, rt)
    path, upgraded = _r12_upgrade_twice(tmp_path, seq, rt)
    assert upgraded["pool_risk_snapshots"][0]["equity"] == 110000.0
    _r15_assert_parity_or_refused(upgraded, fresh, unproven_days=days)

    store = RuntimeSummaryProjectionStore(path=str(path))  # restart, then the next idle day
    store.project_event(_r11_plain_hb(rt, days[-1] + timedelta(days=1), "06", f"{rt}-next"))
    served = store.get(rt, tenant_id="tenant-dev")
    store.close()
    assert served["pool_risk_snapshots"][-1]["cash"] == last_equity


def test_round15_unproven_account_keeps_every_later_peak_refused(tmp_path):
    days = _trading_days_from(date(2026, 12, 8), 3)
    rt = "rt-r15f2-account"
    seq = [_r12_idle(rt, 0, days[0]), _r12_account_only_heartbeat(rt, days[0], "07", 93500.0)]
    later = [_r12_idle(rt, 1, days[1])]
    # The later snapshot moves the ledger book past d0, so nothing times the account-only read.
    path, _ = _r12_upgrade_twice(tmp_path, [*seq, *later], rt)
    store = RuntimeSummaryProjectionStore(path=str(path))
    store.project_event(_r12_idle(rt, 2, days[2]))
    served = store.get(rt, tenant_id="tenant-dev")["pool_risk_snapshots"]
    store.close()
    assert [r["drawdown_utilisation"] for r in served] == [None, None, None]
    assert [r["equity"] for r in served] == [93500.0, 100000.0, 100000.0]


# Upgrade outcome for d2 by arrival order. Absent: the legacy store never wrote the row and its
# close H is outside the inventory. Refused: the persisted row came from another day's read.
_R15_ABSENT_D2 = frozenset({"ABCH", "BCHA", "CHAB", "CHBA", "HABC", "HACB", "HBAC", "HBCA", "HCAB", "HCBA"})
_R15_REFUSED_D2 = frozenset({"ACHB", "AHBC", "AHCB", "BACH", "BAHC", "BCAH", "CAHB", "CBAH"})


@pytest.mark.parametrize("order", list(itertools.permutations("ABCH")))
def test_round15_carried_day_uses_the_prior_close_in_every_order(tmp_path, order, monkeypatch):
    _assume_account_coverage(monkeypatch)
    _current_release(monkeypatch, "_r12_idle")
    days = _trading_days_from(date(2026, 12, 8), 4)
    name = "".join(order)
    rt = f"rt-r15f3-{name}"
    events = {
        "A": _r12_idle(rt, 0, days[0]),
        "B": _r12_idle(rt, 1, days[1], cash=93500.0),
        "C": _r12_idle(rt, 3, days[3]),
        "H": _r11_plain_hb(rt, days[2], "07", f"{rt}-d2-hb"),
    }
    seq = [events[k] for k in order]
    rest = _trading_days_from(days[3] + timedelta(days=1), 16)
    seq += [_r12_idle(rt, i, d) for i, d in enumerate(rest, start=4)]
    fresh = _r12_fresh(tmp_path, seq, rt)
    path, upgraded = _r12_upgrade_twice(tmp_path, seq, rt)

    # d2 has a row exactly when a close at or before it was known when its event arrived.
    h = name.index("H")
    d2_known = h > min(name.index("A"), name.index("B"))
    fresh_rows = {r["as_of"]: r for r in fresh["pool_risk_snapshots"]}
    assert (days[2].isoformat() in fresh_rows) == d2_known
    if d2_known:
        assert fresh_rows[days[2].isoformat()]["equity"] == 93500.0

    rows = {r["as_of"]: r for r in upgraded["pool_risk_snapshots"]}
    d2 = days[2].isoformat()
    expected = [
        (d.isoformat(), v, v, None if i == 2 and name in _R15_REFUSED_D2 else pytest.approx((100000.0 - v) / 5000.0))
        for i, (d, v) in enumerate(zip([*days, *rest], [100000.0, 93500.0, 93500.0, *[100000.0] * 17]))
        if not (i == 2 and name in _R15_ABSENT_D2)
    ]
    assert _r13_measurements(upgraded) == expected
    health = _r15_health(upgraded)
    if name in _R15_ABSENT_D2 | _R15_REFUSED_D2:
        assert health["status"] == "unknown"
    else:
        assert health == _r15_health(fresh)

    store = RuntimeSummaryProjectionStore(path=str(path))  # restart, then replay the d2 heartbeat
    store.project_event(_r11_plain_hb(rt, days[2], "08", f"{rt}-d2-hb-again"))
    served = store.get(rt, tenant_id="tenant-dev")
    store.close()
    # The redelivered close is after d2's own close, so it writes the carried 93500 if absent.
    assert {r["as_of"]: r["equity"] for r in served["pool_risk_snapshots"]} == {
        **{r[0]: r[1] for r in expected}, days[2].isoformat(): 93500.0,
    }


def _r16_assert_served(served, days, values, refused=(), absent=()):
    """Every date, value, utilisation and the health verdict, derived from the inputs alone."""
    skipped, unproven = {days[i] for i in absent}, {days[i] for i in refused}
    peak, utilisations, expected = 100000.0, [], []  # every account here starts with 100000
    for day, value in zip(days, values):
        if day in skipped:
            continue
        peak = max(peak, value)
        drawdown = (peak - value) / peak
        utilisations.append(drawdown / 0.05)
        util = None if day in unproven else pytest.approx(drawdown / 0.05)
        expected.append((day.isoformat(), value, value, util))
    assert _r13_measurements(served) == expected
    health = _r15_health(served)
    if unproven or skipped:
        assert health["status"] == "unknown"
    else:
        assert (health["status"], health["value"]) == ("known", pytest.approx(sum(utilisations) / len(utilisations)))


# (value of the odd read, value of every other read): a dip and, reversed, a peak.
_R16_DIRECTIONS = [(93500.0, 100000.0), (100000.0, 93500.0)]


def _r16_days(rt, days, start, base):
    return [_r12_idle(rt, i, d, cash=base) for i, d in enumerate(days[start:], start=start)]


@pytest.mark.parametrize("odd,base", _R16_DIRECTIONS)
def test_round16_preclose_read_and_event_count_never_authorise_overwrite(tmp_path, odd, base):
    """R16 finding 1: d0 04Z cannot have written d0's row, so its value explains no revision."""
    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r16f1-{int(odd)}"
    seq = [
        _r12_idle(rt, 0, days[0], "04", odd, event_id=f"{rt}-04"),
        _r12_idle(rt, 0, days[0], "06", base),
        _r12_account_only_heartbeat(rt, days[0], "07", odd),
        *_r16_days(rt, days, 1, base),
    ]
    values = [odd, *[base] * 19]
    _r16_assert_served(_r12_fresh(tmp_path, seq, rt), days, values)
    _, upgraded = _r12_upgrade_twice(tmp_path, seq, rt)
    _r16_assert_served(upgraded, days, values, refused=range(20))


@pytest.mark.parametrize("odd,base", _R16_DIRECTIONS)
def test_round16_carried_day_keeps_a_value_only_a_preclose_read_matches(tmp_path, odd, base):
    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r16f1b-{int(odd)}"
    seq = [
        _r12_idle(rt, 0, days[0], "04", odd, event_id=f"{rt}-04"),
        _r12_idle(rt, 0, days[0], "06", base),
        _r12_account_only_heartbeat(rt, days[1], "04", odd),
        _r11_plain_hb(rt, days[1], "07", f"{rt}-d1-hb"),
        *_r16_days(rt, days, 2, base),
    ]
    values = [base, odd, *[base] * 18]
    fresh = _r12_fresh(tmp_path, seq, rt)
    _r16_assert_served(fresh, days, values, refused=[1])
    _, upgraded = _r12_upgrade_twice(tmp_path, seq, rt)
    if _r31_parity_or_proven_ambiguity(seq, fresh, upgraded):
        _r16_assert_served(upgraded, days, values, refused=[1])


@pytest.mark.parametrize("odd,base", _R16_DIRECTIONS)
def test_round16_late_event_never_lifts_an_unproven_refusal(tmp_path, odd, base):
    """R16 finding 2: the untimed 08Z read is not dated by the inventory's 06Z read."""
    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r16f2-{int(odd)}"
    seq = [
        _r12_idle(rt, 0, days[0], "06", base),
        _r12_account_only_heartbeat(rt, days[0], "08", odd),
        _r11_plain_hb(rt, days[1], "07", f"{rt}-d1-hb"),
        *_r16_days(rt, days, 2, base),
    ]
    late = _r12_idle(rt, 0, days[0], "07", base, event_id=f"{rt}-late")
    values = [odd, odd, *[base] * 18]
    _r16_assert_served(_r12_fresh(tmp_path, [*seq, late], rt), days, values)
    path, upgraded = _r12_upgrade_twice(tmp_path, seq, rt)
    _r16_assert_served(upgraded, days, values, refused=range(20))
    for _ in range(2):  # the late event, then its redelivery after a restart
        store = RuntimeSummaryProjectionStore(path=str(path))
        store.project_event(copy.deepcopy(late))
        _r16_assert_served(store.get(rt, tenant_id="tenant-dev"), days, values, refused=range(20))
        store.close()


@pytest.mark.parametrize("odd,base", _R16_DIRECTIONS)
def test_round16_account_is_checked_on_its_own_date(tmp_path, odd, base):
    """R16 finding 3: a day read only before its close stays refused on every path."""
    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r16f3-{int(odd)}"
    seq = [
        *[_r12_idle(rt, i, d, cash=base) for i, d in enumerate(days[:-1])],
        _r12_idle(rt, 19, days[-1], "04", odd),
    ]
    late = _r11_plain_hb(rt, days[-1], "07", f"{rt}-hb")
    values = [*[base] * 19, odd]
    _r16_assert_served(_r12_fresh(tmp_path, [*seq, late], rt), days, values, refused=[19])
    path, _ = _r12_upgrade_twice(tmp_path, seq, rt)
    for _ in range(2):
        store = RuntimeSummaryProjectionStore(path=str(path))
        store.project_event(copy.deepcopy(late))
        _r16_assert_served(store.get(rt, tenant_id="tenant-dev"), days, values, refused=[19])
        store.close()


@pytest.mark.parametrize("odd,base", _R16_DIRECTIONS)
@pytest.mark.parametrize("order", ["".join(p) for p in itertools.permutations("ABCH")])
def test_round16_preclose_read_survives_every_arrival_order(tmp_path, monkeypatch, order, odd, base):
    """R17 findings 1 and 2: one expectation for every arrival order, live and upgraded.

    d1 was read only before its close (B) and closed by H without account facts. An account-only
    read after B cannot be excluded, so d1 shows B's value and is refused on every path.
    """
    _assume_account_coverage(monkeypatch)
    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r16f4-{order}-{int(odd)}"
    read_b = _r12_idle(rt, 1, days[1], "04", odd)
    close_h = _r11_plain_hb(rt, days[1], "07", f"{rt}-d1-hb")
    close_h["metadata"]["risk_policy_facts"] = copy.deepcopy(read_b["metadata"]["risk_policy_facts"])
    events = {
        "A": _r12_idle(rt, 0, days[0], cash=base),
        "B": read_b,
        "C": _r12_idle(rt, 2, days[2], cash=base),
        "H": close_h,
    }
    seq = [*[events[k] for k in order], *_r16_days(rt, days, 3, base)]
    values = [base, odd, *[base] * 18]

    fresh = _r12_fresh(tmp_path, seq, rt)
    path, upgraded = _r12_upgrade_twice(tmp_path, seq, rt)
    for served in (fresh, upgraded):
        _r16_assert_served(served, days, values, refused=[1])
    pool_policy = _pool_health_module()
    _r9_assert_parity(
        monkeypatch, pool_policy, pool_policy.load_policy(), _load_daily_check(), _load_parent_acceptance_check(),
        fresh, upgraded, days[-1], expected_verdict="failed", expected_code=1,
    )
    assert _r13_measurements(fresh) == _r13_measurements(upgraded)

    store = RuntimeSummaryProjectionStore(path=str(path))  # restart, redeliver H and B
    for key in "HB":
        store.project_event(copy.deepcopy(events[key]))
    _r16_assert_served(store.get(rt, tenant_id="tenant-dev"), days, values, refused=[1])
    store.close()


@pytest.mark.parametrize("order", ["ABXCH", "ABCHX", "AXCH"])
@pytest.mark.parametrize("odd,base", _R16_DIRECTIONS)
def test_round17_account_only_read_outside_the_inventory_is_never_reported_known(tmp_path, order, odd, base):
    """R17 finding 1: the inventory omits X, so no upgraded or live path may certify d1."""
    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r17-{order}-{int(odd)}"
    read_b, read_x = (odd, base) if order == "ABCHX" else (base, odd)
    close_h = _r11_plain_hb(rt, days[1], "07", f"{rt}-d1-hb")
    events = {
        "A": _r12_idle(rt, 0, days[0], cash=base),
        "B": _r12_idle(rt, 1, days[1], "04", read_b),
        "X": _r12_account_only_heartbeat(rt, days[1], "05", read_x),
        "C": _r12_idle(rt, 2, days[2], cash=base),
        "H": close_h,
    }
    close_h["metadata"]["risk_policy_facts"] = copy.deepcopy(events["B"]["metadata"]["risk_policy_facts"])
    seq = [*[events[k] for k in order], *_r16_days(rt, days, 3, base)]
    d1 = days[1].isoformat()

    fresh = _r12_fresh(tmp_path, seq, rt)
    path, upgraded = _r12_upgrade_twice(tmp_path, seq, rt)
    store = RuntimeSummaryProjectionStore(path=str(path))
    for key in order[-2:]:
        store.project_event(copy.deepcopy(events[key]))
    redelivered = store.get(rt, tenant_id="tenant-dev")
    store.close()
    for served in (fresh, upgraded, redelivered):
        row = next(r for r in served["pool_risk_snapshots"] if r["as_of"] == d1)
        assert row["drawdown_utilisation"] is None
        assert _r15_health(served)["status"] == "unknown"


def test_round17_internal_read_history_is_not_served_without_rows(tmp_path):
    day = date(2026, 12, 8)
    store = RuntimeSummaryProjectionStore(path=str(tmp_path / "s.json"))
    store.project_event(_r12_idle("rt-r17f3", 0, day, "04"))
    served = store.get("rt-r17f3", tenant_id="tenant-dev")
    store.close()
    assert "pool_risk_snapshots" not in served
    assert not {prs.PRECLOSE_READS_KEY, prs.ACCOUNT_OBSERVED_AT_KEY} & set(served)


def _r18_case(name, length, odd, base):
    """R18 arrival orders: d0=A, d2=C, 06Z idle days from d3; H/J close d1/d2 without account facts."""
    days = _trading_days_from(date(2026, 12, 8), length)
    rt = f"rt-r18-{name}-{length}-{int(odd)}"

    def read(i, hour, cash, key):
        return _r12_idle(rt, i, days[i], hour, cash, event_id=f"{rt}-{key}")

    def close(i):
        hb = _r11_plain_hb(rt, days[i], "07", f"{rt}-d{i}-hb")
        hb["metadata"]["risk_policy_facts"] = copy.deepcopy(read(i, "07", base, "p")["metadata"]["risk_policy_facts"])
        return hb

    events = {
        "A": read(0, "06", base, "A"), "C": read(2, "06", base, "C"),
        "E": read(1, "06", base, "E"), "F": read(1, "07", base, "F"), "D": read(1, "08", base, "D"),
        "P": read(1, "03", base, "P"), "Q": read(1, "05", base, "Q"), "B": read(1, "04", odd, "B"),
        "X": _r12_account_only_heartbeat(rt, days[1], "09", odd), "H": close(1), "J": close(2),
    }
    rest = [_r12_idle(rt, i, d, cash=base) for i, d in enumerate(days[3:], start=3)]
    return rt, days, [*[events[k] for k in name], *rest], events


def _r18_row(served, day):
    return next(r for r in served["pool_risk_snapshots"] if r["as_of"] == day.isoformat())


@pytest.mark.parametrize("odd,base", _R16_DIRECTIONS)
@pytest.mark.parametrize("name", ["AEXFDC", "AEXFPC"])
def test_round18_repeated_events_never_explain_a_legacy_rewrite(tmp_path, name, odd, base):
    """R18 finding 1: three equal closes do not account for three revisions of d1."""
    rt, days, seq, events = _r18_case(name, 20, odd, base)
    assert _r18_row(_r12_fresh(tmp_path, seq, rt), days[1])["equity"] == odd
    path, upgraded = _r12_upgrade_twice(tmp_path, seq, rt)
    store = RuntimeSummaryProjectionStore(path=str(path))
    store.project_event(copy.deepcopy(events["D"]))
    redelivered = store.get(rt, tenant_id="tenant-dev")
    store.close()
    for served in (upgraded, redelivered):
        assert _r18_row(served, days[1])["drawdown_utilisation"] is None
        assert _r15_health(served)["status"] == "unknown"


@pytest.mark.parametrize("odd", [93500.0, 110000.0])
@pytest.mark.parametrize("name", ["APQCHB", "APBCQH", "APHQCB"])
def test_round18_newer_read_of_an_equal_value_outranks_a_late_older_read(tmp_path, monkeypatch, name, odd):
    """R18 finding 2: 05Z repeats 03Z's value, so 04Z arriving later is stale, also past the window."""
    _assume_account_coverage(monkeypatch)
    rt, days, seq, events = _r18_case(name, 22, odd, 100000.0)
    fresh = _r12_fresh(tmp_path, seq, rt)
    path, upgraded = _r12_upgrade_twice(tmp_path, seq, rt)
    pool_policy = _pool_health_module()
    assert _r13_measurements(fresh) == _r13_measurements(upgraded)
    for served in (fresh, upgraded):
        health = _r15_health(served)
        assert (health["status"], health["value"]) == ("known", pytest.approx(0.0))
    store = RuntimeSummaryProjectionStore(path=str(path))
    for key in "PBQ":  # true redeliveries
        store.project_event(copy.deepcopy(events[key]))
    redelivered = store.get(rt, tenant_id="tenant-dev")
    store.close()
    assert _r13_measurements(redelivered) == _r13_measurements(fresh)
    assert pool_policy.pool_health([], {}, redelivered["pool_observations"], pool_policy.load_policy()) == (
        pool_policy.pool_health([], {}, fresh["pool_observations"], pool_policy.load_policy())
    )


# d2 is carried from d1's pre-close read. It stays refused until it leaves the 20-day window.
@pytest.mark.parametrize("length", [20, 22, 23])
@pytest.mark.parametrize("odd,base", _R16_DIRECTIONS)
@pytest.mark.parametrize("name", ["AHJB", "AJHB", "ABHJ"])
def test_round18_refusal_follows_the_read_to_the_day_that_carries_it(
    tmp_path, monkeypatch, name, odd, base, length
):
    _assume_account_coverage(monkeypatch)
    rt, days, seq, events = _r18_case(name, length, odd, base)
    fresh = _r12_fresh(tmp_path, seq, rt)
    path, upgraded = _r12_upgrade_twice(tmp_path, seq, rt)
    store = RuntimeSummaryProjectionStore(path=str(path))
    for key in "BJ":
        store.project_event(copy.deepcopy(events[key]))
    redelivered = store.get(rt, tenant_id="tenant-dev")
    store.close()
    pool_policy = _pool_health_module()
    for served in (upgraded, redelivered):
        assert _r13_measurements(served) == _r13_measurements(fresh)
        for served_day, refused_day in zip(served["pool_observations"], fresh["pool_observations"]):
            assert (served_day["date"], served_day["drawdown"]) == (refused_day["date"], refused_day["drawdown"])
    for day in days[1:3]:
        for served in (fresh, upgraded):
            if day.isoformat() in {r["as_of"] for r in served["pool_risk_snapshots"]}:
                assert _r18_row(served, day)["drawdown_utilisation"] is None
    known = length >= 23
    assert _r15_health(fresh)["status"] == ("known" if known else "unknown")
    if length == 20:
        _r9_assert_parity(
            monkeypatch, pool_policy, pool_policy.load_policy(), _load_daily_check(), _load_parent_acceptance_check(),
            fresh, upgraded, days[-1], expected_verdict="failed", expected_code=1,
        )


def _r19_events(rt, days, spec):
    """d1 reads from ``spec`` = (hour, cash, version, limits, kind); kind: idle | hb (policy only) | x (account only)."""
    out = []
    for n, (hour, cash, version, limits, kind) in enumerate(spec):
        ev = _r12_idle(rt, 1, days[1], hour, cash, event_id=f"{rt}-r{n}")
        policy = ev["metadata"]["risk_policy_facts"]
        policy.update(risk_policy_version=version, risk_policy_digest=version[0] * 64)
        if not limits:
            policy.update(drawdown_risk_off=None, drawdown_warn=None)
        if kind == "x":
            ev = _r12_account_only_heartbeat(rt, days[1], hour, cash)
        elif kind == "hb":
            hb = _r11_plain_hb(rt, days[1], hour, f"{rt}-r{n}")
            hb["metadata"]["risk_policy_facts"] = copy.deepcopy(policy)
            ev = hb
        out.append(ev)
    return out


def _r19_probes(monkeypatch, fresh, upgraded, day, verdict, code):
    pool_policy = _pool_health_module()
    _r9_assert_parity(
        monkeypatch, pool_policy, pool_policy.load_policy(), _load_daily_check(), _load_parent_acceptance_check(),
        fresh, upgraded, day, expected_verdict=verdict, expected_code=code,
    )


def _r19_run(tmp_path, name, spec, base):
    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r19-{name}-{int(base)}"
    reads = _r19_events(rt, days, spec)
    seq = [_r12_idle(rt, 0, days[0], cash=base), *reads, *_r16_days(rt, days, 2, base)]
    fresh = _r12_fresh(tmp_path, seq, rt)
    path, upgraded = _r12_upgrade_twice(tmp_path, seq, rt)
    store = RuntimeSummaryProjectionStore(path=str(path))
    for ev in _r8_reader_events(reads):
        store.project_event(copy.deepcopy(ev))
    redelivered = store.get(rt, tenant_id="tenant-dev")
    store.close()
    return days, fresh, upgraded, redelivered


@pytest.mark.parametrize("odd,base", _R16_DIRECTIONS)
@pytest.mark.parametrize("first,later", [(("3.0", False), "3.0"), (("2.0", True), "3.0")])
def test_round19_one_event_changing_amount_and_policy_explains_one_rewrite(tmp_path, odd, base, first, later):
    """R19 finding 1: the account-only read X is the third write; two inventoried events cannot cover it."""
    spec = [("06", odd, *first, "idle"), ("07", base, later, True, "idle"), ("09", odd, later, True, "x")]
    days, fresh, upgraded, redelivered = _r19_run(tmp_path, f"f1-{first[0]}", spec, base)
    assert _r18_row(fresh, days[1])["equity"] == odd
    for served in (upgraded, redelivered):
        assert _r18_row(served, days[1])["equity"] == odd
        assert _r18_row(served, days[1])["drawdown_utilisation"] is None
        assert _r15_health(served)["status"] == "unknown"


_R19_LEGITIMATE = {
    "amount-returns": lambda odd, base: [("06", base, "3.0", True, "idle"), ("07", odd, "3.0", True, "idle"),
                                         ("08", base, "3.0", True, "idle")],
    "policy-returns": lambda odd, base: [("06", base, "3.0", True, "idle"), ("07", base, "2.0", True, "idle"),
                                         ("08", base, "3.0", True, "idle")],
    "basis": lambda odd, base: [("06", base, "3.0", True, "idle"), ("07", base, "3.0", True, "hb")],
    "preclose-basis": lambda odd, base: [("03", base, "3.0", True, "idle"), ("06", base, "3.0", True, "idle"),
                                         ("07", base, "3.0", True, "hb")],
}


@pytest.mark.parametrize("odd,base", _R16_DIRECTIONS)
@pytest.mark.parametrize("case", list(_R19_LEGITIMATE))
def test_round19_inventoried_rewrites_upgrade_like_a_fresh_projection(tmp_path, monkeypatch, odd, base, case):
    """R19 finding 2: every legacy write is an inventoried event, so nothing is refused."""
    _assume_account_coverage(monkeypatch)
    days, fresh, upgraded, redelivered = _r19_run(tmp_path, case, _R19_LEGITIMATE[case](odd, base), base)
    assert _r15_health(fresh)["status"] == "known"
    for served in (upgraded, redelivered):
        assert _r13_measurements(served) == _r13_measurements(fresh)
        assert _r15_health(served) == _r15_health(fresh)
    _r19_probes(monkeypatch, fresh, upgraded, days[-1], "passed", 0)


@pytest.mark.parametrize("odd,base", _R16_DIRECTIONS)
@pytest.mark.parametrize("name", ["APEHC", "APHEC", "APHJEC", "APHCEJ"])
def test_round19_close_read_lifts_a_preclose_refusal_in_any_order(tmp_path, monkeypatch, name, odd, base):
    """R19 finding 3: H (no account) before E leaves d1 pre-close only until E's close read arrives."""
    _assume_account_coverage(monkeypatch)
    rt, days, seq, events = _r18_case(name, 20, base, base)
    fresh = _r12_fresh(tmp_path, seq, rt)
    path, upgraded = _r12_upgrade_twice(tmp_path, seq, rt)
    store = RuntimeSummaryProjectionStore(path=str(path))
    for key in "PEH":
        if key in name:
            store.project_event(copy.deepcopy(events[key]))
    redelivered = store.get(rt, tenant_id="tenant-dev")
    store.close()
    for served in (fresh, upgraded, redelivered):
        _r16_assert_served(served, days, [base] * 20)
    _r19_probes(monkeypatch, fresh, upgraded, days[-1], "passed", 0)


def test_round19_close_read_redelivered_never_lifts_a_later_unproven_bound(tmp_path):
    days = _trading_days_from(date(2026, 12, 8), 20)
    spec = [("06", 93500.0, "3.0", False, "idle"), ("07", 100000.0, "3.0", True, "idle"),
            ("09", 93500.0, "3.0", True, "x")]
    rt = "rt-r19-bound"
    reads = _r19_events(rt, days, spec)
    seq = [_r12_idle(rt, 0, days[0]), *reads, *_r16_days(rt, days, 2, 100000.0)]
    path, _ = _r12_upgrade_twice(tmp_path, seq, rt)
    for _ in range(2):
        store = RuntimeSummaryProjectionStore(path=str(path))
        for ev in reads[:2]:
            store.project_event(copy.deepcopy(ev))
        assert _r18_row(store.get(rt, tenant_id="tenant-dev"), days[1])["drawdown_utilisation"] is None
        store.close()


def test_round19_reverse_delivery_allowance_never_authorises_an_amount_change(tmp_path):
    """Reversed delivery would add a third write here; the account-only X must not borrow it."""
    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = "rt-r19-slack"
    reads = _r19_events(rt, days, [
        ("06", 93500.0, "3.0", True, "idle"), ("07", 93500.0, "3.0", True, "idle"),
        ("08", 100000.0, "3.0", True, "idle"), ("09", 93500.0, "3.0", True, "x"),
    ])
    reads[0]["metadata"]["risk_policy_facts"] = {"unavailable_reason": "CapitalPoolReadError"}
    for ev in reads[1:3]:
        ev["metadata"].pop("risk_policy_facts")
    seq = [_r12_idle(rt, 0, days[0]), *reads, *_r16_days(rt, days, 2, 100000.0)]
    _, upgraded = _r12_upgrade_twice(tmp_path, seq, rt)
    assert _r18_row(upgraded, days[1])["equity"] == 93500.0
    assert _r18_row(upgraded, days[1])["drawdown_utilisation"] is None


@pytest.mark.parametrize("seventh", ["heartbeat", "snapshot"])
@pytest.mark.parametrize("odd,base", [(93500.0, 100000.0), (100000.0, 93500.0), (110000.0, 100000.0)])
def test_round20_failed_read_over_resolved_row_explains_no_rewrite(tmp_path, seventh, odd, base):
    """R20 finding 1: the legacy writer keeps resolved policy over a failed read, so X stays unexplained."""
    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r20f1-{seventh}-{int(odd)}"
    reads = _r19_events(rt, days, [
        ("06", odd, "3.0", True, "idle"), ("07", odd, "3.0", True, "hb" if seventh == "heartbeat" else "idle"),
        ("08", base, "3.0", True, "idle"), ("09", odd, "3.0", True, "x"),
    ])
    reads[0]["metadata"].pop("risk_policy_facts")
    reads[1]["metadata"]["risk_policy_facts"] = {"unavailable_reason": "CapitalPoolReadError"}
    seq = [_r12_idle(rt, 0, days[0], cash=base), *reads, *_r16_days(rt, days, 2, base)]
    fresh = _r12_fresh(tmp_path, seq, rt)
    path, upgraded = _r12_upgrade_twice(tmp_path, seq, rt)
    store = RuntimeSummaryProjectionStore(path=str(path))
    for ev in _r8_reader_events(reads):
        store.project_event(copy.deepcopy(ev))
    redelivered = store.get(rt, tenant_id="tenant-dev")
    store.close()
    assert _r18_row(fresh, days[1])["equity"] == odd
    for served in (upgraded, redelivered):
        assert _r18_row(served, days[1])["equity"] == odd
        assert _r18_row(served, days[1])["drawdown_utilisation"] is None
        assert _r15_health(served)["status"] == "unknown"


@pytest.mark.parametrize("odd,base", _R16_DIRECTIONS)
@pytest.mark.parametrize("behind", ["revision", "fill_count"])
def test_round20_read_behind_in_ledger_order_never_replaces_a_row(tmp_path, monkeypatch, behind, odd, base):
    """R20 finding 2: a later-timed read the ledger has moved past neither replaces nor clears d1."""
    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r20f2-{behind}-{int(odd)}"
    first = _r12_idle(rt, 1, days[1], "06", odd, event_id=f"{rt}-a")
    stale = _r12_idle(rt, 1, days[1], "07", base, event_id=f"{rt}-b")
    rest = _r16_days(rt, days, 2, base)
    if behind == "fill_count":
        for ev in (first, *rest):
            ev["metadata"]["account_facts"]["fill_count"] = 2
    else:
        revision = first["metadata"]["account_facts"]["ledger_revision"]
        stale["metadata"]["account_facts"]["ledger_revision"] = revision - 1
    seq = [_r12_idle(rt, 0, days[0], cash=base), first, stale, *rest]
    fresh = _r12_fresh(tmp_path, seq, rt)
    path, upgraded = _r12_upgrade_twice(tmp_path, seq, rt)
    store = RuntimeSummaryProjectionStore(path=str(path))
    for _ in range(2):
        store.project_event(copy.deepcopy(stale))
    redelivered = store.get(rt, tenant_id="tenant-dev")
    store.close()
    for served in (fresh, upgraded, redelivered):
        _r16_assert_served(served, days, [base, odd, *[base] * 18])
    _r19_probes(monkeypatch, fresh, upgraded, days[-1], "passed", 0)


@pytest.mark.parametrize("odd,base", _R16_DIRECTIONS)
def test_round20_read_behind_in_ledger_order_across_days(tmp_path, odd, base):
    """R20 finding 2: the stale d1 read arrives after d2 has carried d1's reading forward."""
    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r20f2-cross-{int(odd)}"
    first = _r12_idle(rt, 1, days[1], "06", odd, event_id=f"{rt}-a")
    stale = _r12_idle(rt, 1, days[1], "07", base, event_id=f"{rt}-b")
    stale["metadata"]["account_facts"]["ledger_revision"] = (
        first["metadata"]["account_facts"]["ledger_revision"] - 1
    )
    carry = _r11_plain_hb(rt, days[2], "06", f"{rt}-d2")
    served = _r12_fresh(tmp_path, [_r12_idle(rt, 0, days[0], cash=base), first, carry, stale], rt)
    for day in days[1:3]:
        assert _r18_row(served, day)["equity"] == odd


@pytest.mark.parametrize("order", list(itertools.permutations(range(4))), ids=lambda o: "".join(map(str, o)))
def test_round20_interleaved_delivery_of_inventoried_reads(tmp_path, order):
    """R20 finding 3: replay the four d1 reads in every delivery order.

    When the legacy row ends on the latest reading, its rewrites are the inventory's own and it stays known.
    When it ends on the earlier amount after three or more writes, an account-only read could have produced
    the same row, so it is either replaced on in-order proof or kept and refused.
    """
    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = "rt-r20f3-" + "".join(map(str, order))
    reads = _r19_events(rt, days, [(h, c, "3.0", True, "idle") for h, c in
                                   (("06", 100000.0), ("07", 100000.0), ("08", 93500.0), ("09", 93500.0))])
    seq = [_r12_idle(rt, 0, days[0]), *[reads[i] for i in order], *_r16_days(rt, days, 2, 100000.0)]
    _, upgraded = _r12_upgrade_twice(tmp_path, seq, rt)
    row = _r18_row(upgraded, days[1])
    amounts = [100000.0 if i < 2 else 93500.0 for i in order]
    writes = 1 + sum(a != b for a, b in zip(amounts, amounts[1:]))
    if amounts[-1] == 93500.0 or writes <= 2:
        assert (row["equity"], row["drawdown_utilisation"]) == (93500.0, 1.3)
        assert _r15_health(upgraded)["status"] == "known"
    else:
        assert (row["equity"], row["drawdown_utilisation"]) == (100000.0, None)
        assert _r15_health(upgraded)["status"] == "unknown"


@pytest.mark.parametrize("seed", range(40))
def test_round20_legacy_revision_model_matches_the_frozen_writer(tmp_path, seed):
    """The modelled rewrite count equals what the real b9495a9d writer persisted."""
    days = _trading_days_from(date(2026, 12, 8), 2)
    rnd, rt = random.Random(seed), f"rt-r20m{seed}"
    reads = []
    for n, hour in enumerate(["03", "06", "07", "08", "09", "10"][: rnd.randint(2, 6)]):
        ev = _r12_idle(rt, 1, days[1], hour, rnd.choice([100000.0, 93500.0]), event_id=f"{rt}-{n}")
        meta = ev["metadata"]
        kind = rnd.choice(["idle", "idle", "hb", "fail", "nopol", "failhb"])
        version = rnd.choice(["3.0", "2.0"])
        meta["risk_policy_facts"].update(risk_policy_version=version, risk_policy_digest=version[0] * 64)
        if rnd.random() < 0.3:
            meta["risk_policy_facts"].update(drawdown_risk_off=None, drawdown_warn=None)
        if kind in ("fail", "failhb"):
            meta["risk_policy_facts"] = {"unavailable_reason": "CapitalPoolReadError"}
        if kind == "nopol":
            meta.pop("risk_policy_facts")
        if kind in ("hb", "failhb"):
            policy = meta.get("risk_policy_facts")
            ev = _r11_plain_hb(rt, days[1], hour, f"{rt}-{n}")
            if policy:
                ev["metadata"]["risk_policy_facts"] = policy
        reads.append(ev)
    rnd.shuffle(reads)
    seq = [_r12_idle(rt, 0, days[0]), *reads]
    path = tmp_path / "legacy.json"
    _write_real_b9495a9d_summary(path, seq)
    persisted: list[int] = []

    def _walk(node):
        if isinstance(node, dict):
            if node.get("as_of") == days[1].isoformat() and "policy_ref" in node:
                persisted.append(node["revision"])
            node = list(node.values())
        if isinstance(node, list):
            for child in node:
                _walk(child)

    _walk(json.loads(path.read_text()))
    assert prs._legacy_row_revisions(seq)[0].get(days[1].isoformat()) == (max(persisted) if persisted else None)


def _r21_read(rt, day, hour, cash, key, minute="00", rev_of=None, rev_shift=0, fills=1):
    ev = _r12_idle(rt, 1, day, hour, cash, event_id=f"{rt}-{key}")
    ev["created_at"] = f"{day}T{hour}:{minute}:00Z"
    facts = ev["metadata"]["account_facts"]
    if rev_of is not None:
        facts["ledger_revision"] = rev_of["metadata"]["account_facts"]["ledger_revision"] + rev_shift
    facts["fill_count"] = fills
    return ev


def _r21_redeliver(path, rt, events):
    store = RuntimeSummaryProjectionStore(path=str(path))
    for ev in _r8_reader_events(events):
        store.project_event(copy.deepcopy(ev))
    served = store.get(rt, tenant_id="tenant-dev")
    store.close()
    return served


@pytest.mark.parametrize("carry", ["snapshots", "heartbeat"])
@pytest.mark.parametrize("later,behind", [(100000.0, "revision"), (93500.0, "revision"), (100000.0, "fill_count")])
def test_round21_read_behind_never_closes_a_preclose_day(tmp_path, monkeypatch, later, behind, carry):
    """R21 finding 1: the legacy writer took the 06Z read, the ledger refuses it, so d1 stays refused."""
    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r21f1-{int(later)}-{behind}-{carry}"
    fills = 2 if behind == "fill_count" else 1
    first = _r21_read(rt, days[1], "04", 93500.0, "a", fills=fills)
    stale = _r21_read(rt, days[1], "06", later, "b", rev_of=first,
                      rev_shift=-1 if behind == "revision" else 0)
    rest = _r16_days(rt, days, 2, 100000.0)
    for ev in rest:
        ev["metadata"]["account_facts"]["fill_count"] = fills
    if carry == "heartbeat":
        rest = [_r11_plain_hb(rt, days[2], "06", f"{rt}-d2"), *rest[1:]]
    seq = [_r12_idle(rt, 0, days[0]), first, stale, *rest]
    fresh = _r12_fresh(tmp_path, seq, rt)
    path, upgraded = _r12_upgrade_twice(tmp_path, seq, rt)
    redelivered = _r21_redeliver(path, rt, [first, stale])
    parity = _r31_parity_or_proven_ambiguity(seq, fresh, upgraded)
    for served in (fresh, upgraded, redelivered):
        assert _r18_row(served, days[1])["drawdown_utilisation"] is None
        if carry == "heartbeat":
            assert _r18_row(served, days[2])["drawdown_utilisation"] is None
        assert _r15_health(served)["status"] == "unknown"
    if parity:
        _r19_probes(monkeypatch, fresh, upgraded, days[-1], "failed", 1)
    else:
        _r30_assert_refused(monkeypatch, fresh, upgraded, days[-1])


@pytest.mark.parametrize("order", ["BC", "CB", "CBJ", "CJB"])
@pytest.mark.parametrize("kind", ["earlier", "preclose", "same_time", "fill_count"])
@pytest.mark.parametrize("odd,base", _R16_DIRECTIONS)
def test_round21_ledger_order_outranks_time_in_every_delivery_order(tmp_path, odd, base, kind, order):
    """R21 finding 2: B is newer in the ledger than C although C is not earlier in time."""
    if kind == "preclose" and order == "CJB":
        pytest.skip("covered by the same-day orders")
    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r21f2-{int(odd)}-{kind}-{order}"
    hours = {"earlier": ("06", "07"), "preclose": ("04", "06"),
             "same_time": ("06", "06"), "fill_count": ("06", "07")}[kind]
    fills = 2 if kind == "fill_count" else 1
    b = _r21_read(rt, days[1], hours[0], odd, "b", fills=fills)
    c = _r21_read(rt, days[1], hours[1], base, "c", rev_of=b, rev_shift=0 if kind == "fill_count" else -1)
    j = _r11_plain_hb(rt, days[2], "06", f"{rt}-d2")
    by_name = {"B": b, "C": c, "J": j}
    seq = [_r12_idle(rt, 0, days[0], cash=base), *[by_name[k] for k in order]]
    for i, day in enumerate(days[3 if "J" in order else 2:], start=3 if "J" in order else 2):
        ev = _r12_idle(rt, i, day, cash=base)
        ev["metadata"]["account_facts"]["fill_count"] = fills
        seq.append(ev)
    fresh = _r12_fresh(tmp_path, seq, rt)
    path, upgraded = _r12_upgrade_twice(tmp_path, seq, rt)
    redelivered = _r21_redeliver(path, rt, [c, b])
    checked = [fresh, upgraded, redelivered]
    if not _r31_parity_or_proven_ambiguity(seq, fresh, upgraded):
        _r31_assert_known_values_match(fresh, redelivered)
        checked = [fresh]
    for served in checked:
        row = _r18_row(served, days[1])
        assert row["equity"] == odd
        if kind == "preclose":
            assert row["drawdown_utilisation"] is None
        if "J" in order:
            assert _r18_row(served, days[2])["equity"] == odd


def test_round21_bounded_search_keeps_the_revision_it_proved(tmp_path, monkeypatch):
    """R21 finding 3: exceeding the search bound must not discard the order already found."""
    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = "rt-r21f3"
    amounts = [100000.0, 100000.0, 93500.0, 93500.0, 94000.0, 94500.0,
               95000.0, 95500.0, 96000.0, 96500.0, 97000.0, 97500.0]
    reads = []
    for n, cash in enumerate(amounts):
        ev = _r21_read(rt, days[1], "06", cash, f"r{n}", minute=f"{n:02d}")
        ev["metadata"]["account_facts"]["ledger_revision"] += n
        reads.append(ev)
    order = [0, 2, 1, *range(3, 12)]
    seq = [_r12_idle(rt, 0, days[0]), *[reads[i] for i in order], *_r16_days(rt, days, 2, 100000.0)]
    fresh = _r12_fresh(tmp_path, seq, rt)
    path, upgraded = _r12_upgrade_twice(tmp_path, seq, rt)
    for served in (upgraded, _r21_redeliver(path, rt, reads)):
        assert _r13_measurements(served) == _r13_measurements(fresh)
        assert _r15_health(served) == _r15_health(fresh)
    _r19_probes(monkeypatch, fresh, upgraded, days[-1], "passed", 0)


def _r22_heartbeat(snapshot):
    """The same account reading delivered as a plain heartbeat."""
    facts = snapshot["metadata"]["account_facts"]
    hb = _r11_plain_hb(
        snapshot["runtime_id"], snapshot["created_at"][:10], snapshot["created_at"][11:13],
        snapshot["event_id"],
    )
    hb["created_at"] = snapshot["created_at"]
    hb["metadata"]["account_facts"] = facts
    return hb


@pytest.mark.parametrize("c_type", ["snapshot", "heartbeat"])
@pytest.mark.parametrize("behind", ["revision", "fill_count"])
@pytest.mark.parametrize("b_hour", ["06", "04"])
@pytest.mark.parametrize("odd,base", [(93500.0, 100000.0), (100000.0, 93500.0), (93500.0, 93500.0)])
def test_round22_stale_only_day_carries_the_adopted_source(tmp_path, odd, base, b_hour, behind, c_type):
    """R22 finding 1: a day whose only read the ledger refuses is no new source."""
    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r22f1-{int(odd)}-{int(base)}-{b_hour}-{behind}-{c_type}"
    fills = 2 if behind == "fill_count" else 1
    b = _r21_read(rt, days[1], b_hour, odd, "b", fills=fills)
    c = _r21_read(rt, days[2], "06", base, "c", rev_of=b, rev_shift=-1 if behind == "revision" else 0)
    if c_type == "heartbeat":
        c = _r22_heartbeat(c)
    rest = _r16_days(rt, days, 3, 100000.0)
    for ev in rest:
        ev["metadata"]["account_facts"]["fill_count"] = fills
    seq = [_r12_idle(rt, 0, days[0]), b, c, *rest]
    fresh = _r12_fresh(tmp_path, seq, rt)
    path, upgraded = _r12_upgrade_twice(tmp_path, seq, rt)
    store = RuntimeSummaryProjectionStore(path=str(path))
    store.project_event(copy.deepcopy(c))  # unfiltered: a plain heartbeat is redelivered too
    redelivered = store.get(rt, tenant_id="tenant-dev")
    store.close()
    expected = _r18_row(fresh, days[2])
    assert expected["equity"] == odd
    assert (expected["drawdown_utilisation"] is None) == (b_hour == "04")
    for served in (upgraded, redelivered):
        row = _r18_row(served, days[2])
        if c_type == "heartbeat" and row["drawdown_utilisation"] is None:
            # A plain heartbeat is outside the event inventory, so the upgrade may only refuse.
            assert _r15_health(served)["status"] == "unknown"
            continue
        assert _r13_measurements(served) == _r13_measurements(fresh)
        assert _r15_health(served) == _r15_health(fresh)


@pytest.mark.parametrize("b_hour", ["06", "04"])
def test_round22_fill_count_orders_reads_without_a_revision(tmp_path, b_hour):
    """R22 finding 2: a read with fewer fills stays behind one that carries no ledger revision."""
    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r22f2-{b_hour}"
    b = _r21_read(rt, days[1], b_hour, 93500.0, "b", fills=2)
    b["metadata"]["account_facts"].pop("ledger_revision")
    c = _r21_read(rt, days[1], "07", 100000.0, "c")
    rest = _r16_days(rt, days, 2, 100000.0)
    for ev in rest:
        ev["metadata"]["account_facts"]["fill_count"] = 2
    seq = [_r12_idle(rt, 0, days[0]), b, c, *rest]
    fresh = _r12_fresh(tmp_path, seq, rt)
    path, upgraded = _r12_upgrade_twice(tmp_path, seq, rt)
    for served in (fresh, upgraded, _r21_redeliver(path, rt, [c])):
        row = _r18_row(served, days[1])
        assert row["equity"] == 93500.0
        assert (row["drawdown_utilisation"] is None) == (b_hour == "04")


def _r22_stored_orders(node, found):
    if isinstance(node, dict):
        for key, value in node.items():
            if key in ("_measurement_order", "_pool_risk_account_order"):
                found.append(value)
            elif key in ("fill_count", "ledger_revision") and "observed_at" in node:
                found.append([value])
            _r22_stored_orders(value, found)
    elif isinstance(node, list):
        for child in node:
            _r22_stored_orders(child, found)
    return found


@pytest.mark.parametrize("field", ["fill_count", "ledger_revision"])
@pytest.mark.parametrize("value,kept", [(2**63 - 1, True), (2**63, False), (10**50, False)])
def test_round22_ledger_counters_are_bounded_before_they_are_stored(tmp_path, field, value, kept):
    """R22 finding 3: the storage budget holds because a longer counter is never written."""
    days = _trading_days_from(date(2026, 12, 8), 2)
    rt = f"rt-r22f3-{field}-{len(str(value))}-{int(kept)}"
    reads = [_r12_idle(rt, 1, days[1], hour, 93500.0, event_id=f"{rt}-{hour}") for hour in ("04", "06")]
    for ev in reads:
        ev["metadata"]["account_facts"][field] = value
    served = _r12_fresh(tmp_path, [_r12_idle(rt, 0, days[0]), *reads], rt)
    orders = _r22_stored_orders(json.loads((tmp_path / "fresh.json").read_text()), [])
    assert orders
    assert all(v is None or 0 <= v <= 2**63 - 1 for order in orders for v in order)
    assert any(value in order for order in orders) == kept
    row = _r18_row(served, days[1])
    if not kept:
        assert row["drawdown_utilisation"] is None
        assert _r15_health(served)["status"] == "unknown"


@pytest.mark.parametrize("carry", ["snapshots", "heartbeat"])
@pytest.mark.parametrize("b_hour", ["06", "04"])
@pytest.mark.parametrize("odd,base", _R16_DIRECTIONS)
def test_round22_reverse_delivery_keeps_the_ledger_newer_read(tmp_path, odd, base, b_hour, carry):
    """R22 finding 1: C reaches the writer before B, which the ledger orders after it."""
    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r22r-{int(odd)}-{b_hour}-{carry}"
    b = _r21_read(rt, days[1], b_hour, odd, "b")
    c = _r21_read(rt, days[2], "06", base, "c", rev_of=b, rev_shift=-1)
    rest = _r16_days(rt, days, 3, 100000.0)
    if carry == "heartbeat":
        rest = [_r11_plain_hb(rt, days[3], "06", f"{rt}-d3"), *rest[1:]]
    seq = [_r12_idle(rt, 0, days[0]), c, b, *rest]
    path, upgraded = _r12_upgrade_twice(tmp_path, seq, rt)
    for served in (upgraded, _r21_redeliver(path, rt, [c]), _r21_redeliver(path, rt, [c, b])):
        row = _r18_row(served, days[2])
        assert row["equity"] == odd or row["drawdown_utilisation"] is None
        if row["drawdown_utilisation"] is None:
            assert _r15_health(served)["status"] == "unknown"


@pytest.mark.parametrize("carry_hour", ["06", "07"])
def test_round22_order_without_revision_survives_a_carried_day(tmp_path, carry_hour):
    """R22 finding 2: the carried row keeps [fills, None], so a lower-fill read cannot replace it."""
    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r22f2-carry-{carry_hour}"
    b = _r21_read(rt, days[1], "06", 93500.0, "b", fills=2)
    b["metadata"]["account_facts"].pop("ledger_revision")
    carry = _r11_plain_hb(rt, days[2], carry_hour, f"{rt}-d2")
    c = _r21_read(rt, days[2], "08", 100000.0, "c")
    rest = _r16_days(rt, days, 3, 100000.0)
    for ev in rest:
        ev["metadata"]["account_facts"]["fill_count"] = 2
    seq = [_r12_idle(rt, 0, days[0]), b, carry, c, *rest]
    fresh = _r12_fresh(tmp_path, seq, rt)
    path, upgraded = _r12_upgrade_twice(tmp_path, seq, rt)
    redelivered = _r21_redeliver(path, rt, [c])
    checked = [fresh, upgraded, redelivered]
    if not _r31_parity_or_proven_ambiguity(seq, fresh, upgraded):
        _r31_assert_known_values_match(fresh, redelivered)
        checked = [fresh]
    for served in checked:
        row = _r18_row(served, days[2])
        assert (row["equity"], row["drawdown_utilisation"]) == (93500.0, 1.3)


_R23_HUGE = [("fill_count", 2**63), ("fill_count", 10**50), ("ledger_revision", 2**63)]


def _r23_read(rt, day, hour, cash, key, fills, revision):
    ev = _r21_read(rt, day, hour, cash, key, fills=fills)
    facts = ev["metadata"]["account_facts"]
    if revision is None:
        facts.pop("ledger_revision", None)
    else:
        facts["ledger_revision"] = revision
    return ev


def _r23_tail(rt, days, start, fills):
    return [_r23_read(rt, day, "06", 100000.0, f"d{i}", fills, 20 + i)
            for i, day in enumerate(days[start:], start=start)]


def _r23_assert_parity(tmp_path, monkeypatch, seq, rt, redeliver, last_day):
    fresh = _r12_fresh(tmp_path, seq, rt)
    path, upgraded = _r12_upgrade_twice(tmp_path, seq, rt)
    stored = upgraded.get("_pool_risk_account_facts") or {}
    assert 0 <= stored.get("fill_count", 0) <= 2**63 - 1
    redelivered = _r21_redeliver(path, rt, redeliver)
    if not _r31_parity_or_proven_ambiguity(seq, fresh, upgraded):
        _r30_assert_refused(monkeypatch, fresh, upgraded, last_day)
        _r30_assert_refused(monkeypatch, fresh, redelivered, last_day)
        return fresh
    for served in (upgraded, redelivered):
        assert _r13_measurements(served) == _r13_measurements(fresh)
        assert _r15_health(served) == _r15_health(fresh)
    expected = ("failed", 1) if _r15_health(fresh)["status"] == "unknown" else ("passed", 0)
    _r19_probes(monkeypatch, fresh, upgraded, last_day, *expected)
    return fresh


@pytest.mark.parametrize("shape", ["alone", "after_good", "before_good", "preclose_before_good"])
@pytest.mark.parametrize("cash", [93500.0, 100000.0])
@pytest.mark.parametrize("field,value", _R23_HUGE)
def test_round23_unbounded_source_is_isolated_on_upgrade(tmp_path, monkeypatch, field, value, cash, shape):
    """R23 finding 1: a read refused for its counters proves no amount, and recovery matches fresh."""
    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r23f1-{field}-{len(str(value))}-{int(cash)}-{shape}"
    huge = _r23_read(rt, days[1], "04" if shape == "preclose_before_good" else "06", cash, "h", 1, 20)
    huge["metadata"]["account_facts"][field] = value
    good_hour = {"after_good": "04", "before_good": "07", "preclose_before_good": "06"}.get(shape)
    day1 = [huge]
    if good_hour:
        good = _r23_read(rt, days[1], good_hour, 100000.0, "g", 1, 21)
        day1 = [good, huge] if shape == "after_good" else [huge, good]
    seq = [_r23_read(rt, days[0], "06", 100000.0, "d0", 1, 10), *day1, *_r23_tail(rt, days, 2, 1)]
    _r23_assert_parity(tmp_path, monkeypatch, seq, rt, [huge], days[-1])


@pytest.mark.parametrize("carrier", ["snapshot", "heartbeat"])
@pytest.mark.parametrize("first,second", [(100000.0, 93500.0), (93500.0, 100000.0)])
def test_round23_adopted_read_without_revision_borrows_none(tmp_path, monkeypatch, first, second, carrier):
    """R23 finding 2: the order after a revision-less read is [fills, None], not the older revision."""
    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r23f2-{int(first)}-{carrier}"
    b = _r23_read(rt, days[1], "06", first, "b", 2, None)
    c = _r23_read(rt, days[1], "07", second, "c", 2, 9)
    if carrier == "heartbeat":
        heartbeats = [_r22_heartbeat(ev) for ev in (b, c)]
        for hb, ev in zip(heartbeats, (b, c)):
            hb["metadata"]["risk_policy_facts"] = ev["metadata"]["risk_policy_facts"]
        b, c = heartbeats
    seq = [_r23_read(rt, days[0], "06", 100000.0, "d0", 1, 10), b, c, *_r23_tail(rt, days, 2, 2)]
    fresh = _r23_assert_parity(tmp_path, monkeypatch, seq, rt, [b, c], days[-1])
    assert _r18_row(fresh, days[1])["equity"] == second


@pytest.mark.parametrize("close", ["stale", "no_account"])
@pytest.mark.parametrize("fills", [2, 1])
def test_round23_refused_preclose_read_is_not_restored(tmp_path, monkeypatch, fills, close):
    """R23 finding 3: a pre-close read the ledger refused never becomes the day's pre-close record."""
    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r23f3-{fills}-{close}"
    b = _r23_read(rt, days[1], "06", 93500.0, "b", 2, 20)
    early = _r23_read(rt, days[2], "04", 100000.0, "e", fills, 19)
    late = (
        _r23_read(rt, days[2], "06", 100000.0, "l", fills, 19)
        if close == "stale" else _r11_plain_hb(rt, days[2], "06", f"{rt}-l")
    )
    seq = [_r23_read(rt, days[0], "06", 100000.0, "d0", 1, 10), b, early, late, *_r23_tail(rt, days, 3, 2)]
    fresh = _r23_assert_parity(tmp_path, monkeypatch, seq, rt, [early], days[-1])
    row = _r18_row(fresh, days[2])
    assert (row["equity"], row["drawdown_utilisation"]) == (93500.0, 1.3)


@pytest.mark.parametrize("where", ["then_heartbeat", "last"])
@pytest.mark.parametrize("cash", [93500.0, 100000.0])
@pytest.mark.parametrize("field,value", _R23_HUGE)
def test_round23_unbounded_source_across_days(tmp_path, monkeypatch, field, value, cash, where):
    """R23 finding 1: a carried day and a trailing refused read agree with a fresh replay."""
    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r23f1x-{field}-{len(str(value))}-{int(cash)}-{where}"
    at = 1 if where == "then_heartbeat" else 19
    huge = _r23_read(rt, days[at], "06", cash, "h", 1, 20 + at)
    huge["metadata"]["account_facts"][field] = value
    rest = [] if where == "last" else [
        _r11_plain_hb(rt, days[2], "06", f"{rt}-d2"), *_r23_tail(rt, days, 3, 1),
    ]
    seq = [
        _r23_read(rt, days[0], "06", 100000.0, "d0", 1, 10),
        *(_r23_tail(rt, days[:19], 1, 1) if where == "last" else []),
        huge, *rest,
    ]
    _r23_assert_parity(tmp_path, monkeypatch, seq, rt, [huge], days[-1])


def _r24_case(rt, days, name):
    """R24 reproductions: ``(sequence, events to redeliver)``."""
    def read(i, hour, cash, key, fills, revision, day=None):
        return _r23_read(rt, days[i] if day is None else day, hour, cash, key, fills, revision)

    d0 = read(0, "06", 100000.0, "d0", 1, 10)
    if name.startswith("f1"):
        good = read(1, "06", 100000.0, "g", 1, 11)
        fills, revision = (2**63, 12) if name.startswith("f1_fills") else (1, 2**63)
        huge = read(1, "07", 93500.0, "h", fills, revision)
        pair = [huge, good] if name.endswith("_reversed") else [good, huge]
        return [d0, *pair, *_r23_tail(rt, days[:20], 2, 1)], pair
    if name.startswith("f2"):
        fills, revision = (2**63, 12) if name == "f2_fills" else (1, 2**63)
        huge = read(1, "07", 93500.0, "h", fills, revision)
        hb = _r11_plain_hb(rt, days[21], "06", f"{rt}-hb")
        return [d0, huge, *_r23_tail(rt, days[:21], 2, 1), hb], [huge]
    if name.startswith("f3"):
        first, second = (93500.0, 100000.0) if name.endswith("_reversed") else (100000.0, 93500.0)
        pair = [read(1, "06", first, "b", 1, None), read(1, "07", second, "c", 1, 9)]
        return [d0, *pair, *_r23_tail(rt, days[:20], 2, 1)], pair
    later_revision = None if name == "f4_no_revision" else 12
    pre = [read(1, "03", 93500.0, "p", 1, 11), read(1, "04", 93500.0, "q", 2, later_revision)]
    ahead = read(2, "06", 100000.0, "a", 2, 15)
    late = read(1, "06", 100000.0, "l", 1, 12)
    return [d0, *pre, ahead, late, *_r23_tail(rt, days[:20], 3, 2)], [late]


_R24_CASES = [
    "f1_fills", "f1_fills_reversed", "f1_revision", "f1_revision_reversed",
    "f2_fills", "f2_revision", "f3", "f3_reversed", "f4", "f4_no_revision",
]


@pytest.mark.parametrize("name", _R24_CASES)
def test_round24_upgrade_and_redelivery_match_fresh_replay(tmp_path, monkeypatch, name):
    days = _trading_days_from(date(2026, 12, 8), 22)
    rt = f"rt-r24-{name}"
    seq, redeliver = _r24_case(rt, days, name)
    last_day = days[21] if name.startswith("f2") else days[19]
    fresh = _r23_assert_parity(tmp_path, monkeypatch, seq, rt, redeliver, last_day)
    if name.startswith("f2"):  # d1 has left the served window; the recovered account must not be doubted
        assert _r15_health(fresh)["status"] != "unknown"
        return
    row = _r18_row(fresh, days[1])
    if name.startswith("f1"):
        assert (row["equity"], row["drawdown_utilisation"]) == (100000.0, None)
    elif name.startswith("f4"):  # no read after d1's close was accepted by the ledger's order
        assert (row["equity"], row["drawdown_utilisation"]) == (93500.0, None)


@pytest.mark.parametrize("name", ["redelivered_before_heartbeat", "newer_same_day_recovers", "preclose_reversed"])
@pytest.mark.parametrize("field,value", [("fill_count", 2**63), ("ledger_revision", 2**63)])
def test_round24_order_variants(tmp_path, monkeypatch, name, field, value):
    days = _trading_days_from(date(2026, 12, 8), 22)
    rt = f"rt-r24v-{name}-{field}"
    d0 = _r23_read(rt, days[0], "06", 100000.0, "d0", 1, 10)
    huge = _r23_read(rt, days[1], "07", 93500.0, "h", 1, 12)
    huge["metadata"]["account_facts"][field] = value
    if name == "redelivered_before_heartbeat":
        hb = _r11_plain_hb(rt, days[21], "06", f"{rt}-hb")
        seq = [d0, huge, *_r23_tail(rt, days[:21], 2, 1), hb]
        redeliver, last_day = [huge, hb], days[21]
    elif name == "newer_same_day_recovers":
        newer = _r23_read(rt, days[1], "08", 100000.0, "n", 1, 13)
        seq = [d0, huge, newer, *_r23_tail(rt, days[:20], 2, 1)]
        redeliver, last_day = [huge], days[19]
    else:
        later = _r23_read(rt, days[1], "04", 93500.0, "q", 2, 12)
        earlier = _r23_read(rt, days[1], "03", 93500.0, "p", 1, 11)
        ahead = _r23_read(rt, days[2], "06", 100000.0, "a", 2, 15)
        late = _r23_read(rt, days[1], "06", 100000.0, "l", 1, 12)
        seq = [d0, later, earlier, ahead, late, *_r23_tail(rt, days[:20], 3, 2)]
        redeliver, last_day = [late], days[19]
    fresh = _r23_assert_parity(tmp_path, monkeypatch, seq, rt, redeliver, last_day)
    if name == "newer_same_day_recovers":
        assert _r18_row(fresh, days[1])["drawdown_utilisation"] == 0.0


def _r25_case(rt, days, name):
    """R25 reproductions: ``(sequence, events to redeliver one restart at a time)``."""
    def read(i, hour, cash, key, revision, fills=1):
        return _r23_read(rt, days[i], hour, cash, key, fills, revision)

    d0 = read(0, "06", 100000.0, "d0", 10)
    if name.startswith("f1"):
        a, z = read(1, "04", 93500.0, "a", 11), read(1, "08", 100000.0, "z", 14)
        if name == "f1_heartbeat":
            mid = _r11_plain_hb(rt, days[1], "07", f"{rt}-m")
            mid["metadata"]["risk_policy_facts"] = copy.deepcopy(a["metadata"]["risk_policy_facts"])
        elif name == "f1_fills":
            mid = read(1, "07", 93500.0, "m", 12, fills=2**63)
        else:
            mid = read(1, "07", 93500.0, "m", 2**63)
        redeliver = [mid]
        if name == "f1_behind":
            z = read(1, "08", 100000.0, "z", 9)
            redeliver = [a, z, mid]
        return [d0, a, mid, z, *_r23_tail(rt, days, 2, 1)], redeliver
    if name.startswith("f2"):
        fills, revision = (2**63, 12) if name.startswith("f2_fills") else (1, 2**63)
        huge = read(2, "06", 93500.0, "h", revision, fills=fills)
        earlier = read(1, "06", 93500.0, "b", 11)
        pair = [earlier, huge] if name.endswith("_swapped") else [huge, earlier]
        return [d0, *pair, read(2, "08", 100000.0, "c", 15), *_r23_tail(rt, days, 3, 1)], [huge]
    if name.startswith("f3_cross_day"):
        mid = [read(2, "06", 93500.0, "p", 9), read(1, "06", 93500.0, "q", None), read(1, "08", 100000.0, "r", 9)]
        start = 3
    else:
        mid = [read(1, "08", 100000.0, "r", 9), read(1, "06", 93500.0, "q", None)]
        start = 2
    if name.endswith("_swapped"):
        mid = mid[::-1]
    return [d0, *mid, *_r23_tail(rt, days, start, 1)], mid


@pytest.mark.parametrize("name", [
    "f1_heartbeat", "f1_fills", "f1_revision", "f1_behind",
    "f2_fills", "f2_fills_swapped", "f2_revision", "f2_revision_swapped",
    "f3", "f3_swapped", "f3_cross_day", "f3_cross_day_swapped",
])
def test_round25_order_and_redelivery_keep_known_amounts(tmp_path, monkeypatch, name):
    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r25-{name}"
    seq, redeliver = _r25_case(rt, days, name)
    fresh = _r23_assert_parity(tmp_path, monkeypatch, seq, rt, redeliver, days[-1])
    path = tmp_path / "legacy.json"
    for event in redeliver:  # each one alone, after the restarts above
        served = _r21_redeliver(path, rt, [event])
        _r31_assert_known_values_match(fresh, served)
        if any(r["drawdown_utilisation"] is None for r in served["pool_risk_snapshots"]):
            continue  # _r23_assert_parity already proved the refusal
        assert _r13_measurements(served) == _r13_measurements(fresh)
        assert _r15_health(served) == _r15_health(fresh)
    row = _r18_row(fresh, days[1])
    if name.startswith("f1"):
        expected = {"f1_heartbeat": (100000.0, 0.0), "f1_behind": (93500.0, None)}.get(name, (100000.0, 0.0))
        assert (row["equity"], row["drawdown_utilisation"]) == expected
    else:
        assert (row["equity"], row["drawdown_utilisation"]) == (93500.0, 1.3)


@pytest.mark.parametrize("refused_days", [64, 65])
def test_round25_evicting_a_noted_read_lifts_no_refusal(tmp_path, refused_days):
    """R25 finding 4: the 64-day bound on noted reads never clears a row's refusal."""
    days = _trading_days_from(date(2026, 12, 8), refused_days + 1)
    rt = f"rt-r25f4-{refused_days}"
    seq = [_r23_read(rt, days[0], "06", 100000.0, "d0", 1, 10)]
    for i, day in enumerate(days[1:], start=1):
        seq += [
            _r23_read(rt, day, "06", 100000.0, f"g{i}", 1, 10 + i),
            _r23_read(rt, day, "07", 93500.0, f"h{i}", 1, 2**63),
        ]

    def refused(path):
        store = RuntimeSummaryProjectionStore(path=str(path))
        rows = {r["as_of"]: r for r in next(iter(store._summaries.values()))["_pool_risk_snapshot_rows"]}
        store.close()
        return [rows[d.isoformat()]["drawdown_utilisation"] for d in days[1:]]

    _r12_fresh(tmp_path, seq, rt)
    assert refused(tmp_path / "fresh.json") == [None] * refused_days
    path, _ = _r12_upgrade_twice(tmp_path, seq, rt)
    assert refused(path) == [None] * refused_days
    _r21_redeliver(path, rt, seq[1:3])
    assert refused(path) == [None] * refused_days


def _r26_case(rt, days, name):
    """R26 reproductions: ``(reads by name, lead-in, tail start, tail fills, checked day, expected)``."""
    def read(i, hour, cash, key, revision, fills=1):
        return _r23_read(rt, days[i], hour, cash, key, fills, revision)

    lead = [read(0, "06", 100000.0, "d0", 10)]
    if name.startswith("f1"):
        a_at = {"f1": (1, "06"), "f1_early": (1, "04"), "f1_split": (1, "06")}[name]
        day = 2 if name == "f1_split" else 1
        reads = [read(*a_at, 96000.0, "a", 12), read(day, "07", 93500.0, "b", None),
                 read(day, "08", 100000.0, "c", 11)]
        return lead, reads, day + 1, 1, day, (93500.0, 1.3)
    if name.startswith("f3"):
        stale = 9 if name == "f3_older" else 11
        reads = [read(1, "06", 93500.0, "a", 12), read(3, "06", 100000.0, "b", 14),
                 read(2, "06", 96000.0, "c", stale)]
        return lead, reads, 4, 1, 2, (93500.0, 1.3)
    early = 17 if name == "f4" else 2
    lead += [read(i, "06", 100000.0, f"d{i}", 10) for i in range(1, early - 1 if name == "f4_short" else early)]
    first = len(lead)
    reads = [read(first, "06", 93500.0, "a", 12), read(first + 2, "06", 100000.0, "b", 14),
             read(first + 1, "06", 96000.0, "c", 13, fills=2)]
    return lead, reads, None, 1, first + 2, (96000.0, 0.8)


@pytest.mark.parametrize("order", ["012", "021", "102", "120", "201", "210"])
@pytest.mark.parametrize("name", ["f1", "f1_early", "f1_split", "f3", "f3_older", "f4", "f4_short"])
def test_round26_every_delivery_order_matches_replay(tmp_path, name, order):
    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r26-{name}-{order}"
    lead, reads, start, fills, checked, expected = _r26_case(rt, days, name)
    tail = [] if start is None else _r23_tail(rt, days, start, fills)
    seq = [*lead, *[reads[int(k)] for k in order], *tail]
    fresh = _r12_fresh(tmp_path, seq, rt)
    path, upgraded = _r12_upgrade_twice(tmp_path, seq, rt)
    for served in (fresh, upgraded):
        row = _r18_row(served, days[checked])
        assert (row["equity"], row["drawdown_utilisation"]) == expected
    assert _r13_measurements(upgraded) == _r13_measurements(fresh)
    assert _r15_health(upgraded) == _r15_health(fresh)
    for where in (tmp_path / "fresh.json", path):
        for event in reads:  # each one alone, after a restart
            served = _r21_redeliver(where, rt, [event])
            assert _r13_measurements(served) == _r13_measurements(fresh)
            assert _r15_health(served) == _r15_health(fresh)


def test_round26_account_journal_is_bounded_and_idempotent():
    state = {}
    for n in range(400):
        args = ("b", f"2026-12-08T{n // 60:02d}:{n % 60:02d}:00Z", 1, n, 100000.0, 90000.0 + n)
        prs._journal_account_read(state, *args)
    reads = state[prs.ACCOUNT_JOURNAL_KEY]["b"]
    assert len(reads) == prs._MAX_ACCOUNT_JOURNAL_READS
    prs._journal_account_read(state, "b", "2026-12-08T00:00:00Z", 1, 0, 100000.0, 90000.0)
    assert prs._journal_winner(state[prs.ACCOUNT_JOURNAL_KEY]["b"])[2] == 399
    same = {}
    for n in range(50):
        prs._journal_account_read(same, "b", f"2026-12-08T06:{n:02d}:00Z", 1, 7, 100000.0, 93500.0)
    assert len(same[prs.ACCOUNT_JOURNAL_KEY]["b"]) == 2


_R27_HELD = [{"symbol": "2330", "quantity": 100, "average_price": 500.0}]
_R27_NOT_EQUITY = {
    "held": (50000.0, _R27_HELD),
    "held_all_cash_spent": (0.0, _R27_HELD),
    "flat_zero": (0.0, []),
    "flat_negative": (-3000.0, []),
}


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
@pytest.mark.parametrize("carrier", ["snapshot", "heartbeat"])
@pytest.mark.parametrize("name", sorted(_R27_NOT_EQUITY))
def test_round27_cash_that_is_not_equity_refuses_the_day(tmp_path, monkeypatch, name, carrier, order):
    """R27 findings 1 and 2: held positions or non-positive cash measure nothing, in every order."""
    cash, positions = _R27_NOT_EQUITY[name]
    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r27f12-{name}-{carrier}-{order[0]}"
    other = _r23_read(rt, days[0], "07", cash, "b", 2, 11)
    other["metadata"]["account_facts"].update(positions=positions, realized_pnl=0.0)
    if carrier == "heartbeat":
        heartbeat = _r22_heartbeat(other)
        heartbeat["metadata"]["risk_policy_facts"] = other["metadata"]["risk_policy_facts"]
        other = heartbeat
    pair = [_r23_read(rt, days[0], "06", 100000.0, "a", 1, 10), other]
    seq = [*[pair[i] for i in order], *_r23_tail(rt, days, 1, 3)]
    fresh = _r23_assert_parity(tmp_path, monkeypatch, seq, rt, pair, days[-1])
    assert fresh.get("pool_risk_snapshot_error") is None
    row = _r18_row(fresh, days[0])
    assert (row["equity"], row["drawdown_utilisation"]) == (100000.0, None)
    assert row["drawdown_limit"] == 0.05  # the policy evidence is independent of the measurement
    assert _r18_row(fresh, days[1])["drawdown_utilisation"] == 0.0


_R27_SOURCES = {
    # (day of December, hour, cash, fill_count, revision) after d0, then where the tail starts
    "equal_amount_source": ([(10, "06", 100000.0, 1, None), (10, "08", 93500.0, 1, 11),
                             (9, "04", 100000.0, 1, 12)], 3),
    "preclose_source_carried": ([(9, "04", 93500.0, 2, 9), (10, "06", 96000.0, 1, 11),
                                 (11, "08", 93500.0, 1, 11)], None),
    "refused_close_keeps_prior": ([(10, "08", 100000.0, 2, 12), (9, "06", 93500.0, 1, 9)], 3),
}


@pytest.mark.parametrize("name,order", [
    (name, order)
    for name, (reads, _) in sorted(_R27_SOURCES.items())
    for order in itertools.permutations(range(len(reads)))
])
def test_round27_source_and_refusal_match_in_every_order(tmp_path, monkeypatch, name, order):
    """R27 findings 3 and 4: the source of a reading and a refused close do not depend on the path."""
    reads, tail = _R27_SOURCES[name]
    days = _trading_days_from(date(2026, 12, 8), 21 if name == "equal_amount_source" else 20)
    rt = f"rt-r27f34-{name}-{''.join(map(str, order))}"
    middle = [
        _r23_read(rt, date(2026, 12, day), hour, cash, f"m{i}", fills, revision)
        for i, (day, hour, cash, fills, revision) in enumerate(reads)
    ]
    seq = [_r23_read(rt, days[0], "06", 100000.0, "d0", 1, 10), *[middle[i] for i in order]]
    if tail is not None:
        seq += _r23_tail(rt, days, tail, max(r[3] for r in reads))
    if tail is not None:
        fresh = _r23_assert_parity(tmp_path, monkeypatch, seq, rt, middle, days[-1])
        assert _r15_health(fresh)["status"] != "unknown"
        return
    # Under 20 rows the day probe is still warming up, so compare what is served.
    fresh = _r12_fresh(tmp_path, seq, rt)
    path, upgraded = _r12_upgrade_twice(tmp_path, seq, rt)
    for served in (upgraded, _r21_redeliver(path, rt, middle)):
        assert _r13_measurements(served) == _r13_measurements(fresh)
        assert _r15_health(served) == _r15_health(fresh)
    assert _r18_row(fresh, date(2026, 12, 11))["drawdown_utilisation"] is None


def test_round27_one_failing_pool_does_not_stop_the_others(tmp_path, monkeypatch):
    """R27 finding 2: a replay that raises for one pool leaves the next pool backfilled."""
    days = _trading_days_from(date(2026, 12, 8), 2)
    runtimes = ["rt-r27iso-a", "rt-r27iso-b"]
    events = {rt: [_r12_idle(rt, i, d) for i, d in enumerate(days)] for rt in runtimes}
    path = tmp_path / "iso.json"
    _write_real_b9495a9d_summary(path, [*events[runtimes[0]], *events[runtimes[1]]])
    real = prs.record_replayed_ladder_events
    seen = []

    def flaky(current, replayed, **kwargs):
        seen.append(current["runtime_id"])
        if len(seen) == 1:
            raise ZeroDivisionError
        return real(current, replayed, **kwargs)

    monkeypatch.setattr(prs, "record_replayed_ladder_events", flaky)
    store = RuntimeSummaryProjectionStore(path=str(path))
    reader_events = {rt: _r8_reader_events(evs) for rt, evs in events.items()}
    for rt in runtimes:
        store.backfill_pool_risk_ladder_history(
            _r8_reader(reader_events[rt]), binding_store=_r8_catalog(rt, reader_events[rt]),
            expected_event_inventory=lambda rt=rt, **_k: {
                e["event_id"]: e["binding_id"] for e in reader_events[rt]},
        )
    store.close()
    assert len(set(seen)) == 2


def test_round27_account_journal_byte_bound():
    """R27 finding 5: the recorded ceiling covers the widest reading the journal can hold."""
    current: dict = {}
    widest = 1.2345678901234567e308
    for binding in range(prs._MAX_ACCOUNT_JOURNAL_BINDINGS):
        for i in range(prs._MAX_ACCOUNT_JOURNAL_READS + 1):
            at = f"2026-12-08T06:{i // 60:02d}:{i % 60:02d}.999999999999+08:00"
            prs._journal_account_read(
                current, f"{binding}" * 64, at.ljust(40), 2**63 - 1, 2**63 - 1 - i, widest, widest)
    journal = current[prs.ACCOUNT_JOURNAL_KEY]
    reads = [r for held in journal.values() for r in held]
    assert len(reads) == 4 * 128
    assert max(len(json.dumps(r, separators=(",", ":"))) for r in reads) <= 132
    assert len(json.dumps({prs.ACCOUNT_JOURNAL_KEY: journal}, separators=(",", ":"))) <= 68404


def _r28_case(rt, name):
    """R28 reproductions: ``(reads after d0, trading days, checked December day, expected row)``."""
    def read(day, hour, cash, key, fills, revision, **facts):
        ev = _r23_read(rt, date(2026, 12, day), hour, cash, key, fills, revision)
        ev["metadata"]["account_facts"].update(facts)
        return ev

    def held(day, hour, cash, key, fills, revision):
        return read(day, hour, cash, key, fills, revision, positions=_R27_HELD, realized_pnl=0.0)

    d0 = read(8, "06", 100000.0, "d0", 1, 10)
    refused = (100000.0, None, 100000.0)
    kind, _, variant = name.partition("-")
    if kind == "first_fill":
        d0 = read(8, "06", 100000.0, "d0", 0, 10)
        if variant == "synced":
            d0["metadata"]["performance_telemetry"]["fill_count"] = 0
        return d0, [held(8, "07", 50000.0, "a", 1, 11)], 20, 8, refused
    if kind == "unlisted":
        later = read(9, "07", 52000.0, "b", 2, 12)
        facts = later["metadata"]["account_facts"]
        if variant == "absent":
            facts.pop("positions")
        elif variant == "empty_unavailable":
            facts.update(positions=[], unavailable_reason="paper_ledger_load_error")
        else:
            facts["positions"] = None if variant == "null" else {}
        return d0, [read(9, "06", 100000.0, "a", 1, 11), later], 20, 9, refused
    if kind == "stale_peak":
        fills, revision = {"fill": (1, 12), "revision": (2, 10)}[variant]
        stale = read(9, "07", 150000.0, "b", fills, revision)
        return d0, [held(9, "06", 50000.0, "a", 2, 11), stale], 22, 9, refused
    if kind == "refused_row":
        cash, days = variant.split("_")
        cash = float(cash)
        event = read(9, "06", cash, "a", 2, 11) if cash <= 0 else held(9, "06", cash, "a", 2, 11)
        return d0, [event], int(days), 9, refused
    if kind == "refused_reads":
        reads = [read(8, "07", 96000.0, "a", 2, 11), read(9, "04", 100000.0, "b", 2, 9),
                 read(10, "08", 93500.0, "c", 1, 12)]
        return d0, reads, 21, 10, (96000.0, 0.8, 100000.0)
    reads = [read(8, "07", 93500.0, "a", 1, 9), read(8, "04", 96000.0, "b", 2, 9)]
    return d0, reads, 20, 8, (96000.0, None, 100000.0)


_R28_CASES = {
    "first_fill-default": 1, "first_fill-synced": 1,
    "unlisted-absent": 2, "unlisted-null": 2, "unlisted-mapping": 2, "unlisted-empty_unavailable": 2,
    "stale_peak-fill": 2, "stale_peak-revision": 2,
    **{f"refused_row-{cash}_{days}": 1 for cash in (0, -3000, 50000) for days in (20, 21)},
    "refused_reads": 3, "preclose_source": 2,
}


@pytest.mark.parametrize("name,order", [
    (name, order) for name, count in _R28_CASES.items() for order in itertools.permutations(range(count))
])
def test_round28_upgrade_and_replay_reach_one_verdict(tmp_path, monkeypatch, name, order):
    rt = f"rt-r28-{name}-{''.join(map(str, order))}"
    d0, reads, count, checked, expected = _r28_case(rt, name)
    days = _trading_days_from(date(2026, 12, 8), count)
    last_read = max(ev["created_at"][:10] for ev in reads)
    start = next(i for i, day in enumerate(days) if day.isoformat() > last_read)
    seq = [d0, *[reads[i] for i in order], *_r23_tail(rt, days, start, 2)]
    fresh = _r23_assert_parity(tmp_path, monkeypatch, seq, rt, reads, days[-1])
    path = tmp_path / "legacy.json"
    served = [fresh]
    for where in (tmp_path / "fresh.json", path):
        for event in reads:  # each one alone, after a restart
            served.append(_r21_redeliver(where, rt, [event]))
    window = [r["as_of"] for r in fresh["pool_risk_snapshots"]]
    # Day 9 of refused_reads was only read before its close, so it has no row on any path.
    closed = [day.isoformat() for day in days if not (name == "refused_reads" and day.day == 9)]
    assert window == closed[-20:]
    for later in served[1:]:
        assert [r["as_of"] for r in later["pool_risk_snapshots"]] == window
        assert _r13_measurements(later) == _r13_measurements(fresh)
        assert _r15_health(later) == _r15_health(fresh)
    if date(2026, 12, checked).isoformat() in window:
        row = _r18_row(fresh, date(2026, 12, checked))
        assert (row["equity"], row["drawdown_utilisation"], row["peak_equity"]) == expected
    assert max(r["peak_equity"] or 0.0 for r in fresh["pool_risk_snapshots"]) == 100000.0


# R29 reproductions: reads after d0 as (December day, hour, cash, fill_count, revision), and the window length.
_R29_D21 = ((10, "04", 93500.0, 2, 9), (10, "07", 93500.0, 1, 11), (8, "08", 93500.0, 2, 12))
_R29_CASES = {
    "refused_preclose": (_R29_D21, 21),
    "refused_preclose_peak": (((10, "04", 150000.0, 2, 9), *_R29_D21[1:]), 23),
    "late_day_rewrite": (((10, "07", 93500.0, 2, 9), (9, "04", 100000.0, 2, None), (10, "08", 100000.0, 1, 9)), 21),
    "late_day_rewrite_after_zero": (
        ((10, "07", 93500.0, 2, 9), (9, "04", 100000.0, 2, None), (10, "08", 100000.0, 1, 9),
         (9, "07", 0.0, 1, 9)), 20),
    "refused_zero_close": (((9, "07", 0.0, 1, 9),), 20),
    "zero_of_another_day": (((10, "07", 0.0, 1, None), (9, "06", 93500.0, 1, None)), None),
    "preclose_then_not_equity": (((8, "06", 0.0, 2, 12), (10, "07", 93500.0, 1, 9), (9, "04", 150000.0, 1, 11)), 21),
    "no_equity_yet": (((9, "06", 96000.0, 1, 9), (8, "04", 50000.0, 2, 9), (9, "04", 96000.0, 1, None)), None),
}
_R29_ORDERS = [
    (name, order)
    for name, (reads, _) in _R29_CASES.items()
    for order in itertools.permutations(range(len(reads)))
]


_R30_REFUSED_ORDERS = {
    ("late_day_rewrite", (0, 1, 2)),
    *(("late_day_rewrite_after_zero", o) for o in ((0, 1, 2, 3), (0, 1, 3, 2), (0, 3, 1, 2), (3, 0, 1, 2))),
}


def _r31_values(row):
    return tuple(row.get(k) for k in ("as_of", "equity", "cash", "peak_equity", "drawdown_pct", "drawdown_utilisation",
                                      "ladder_state"))


def _r31_assert_known_values_match(fresh, served):
    """A known row matches replay in amounts, peak and verdict; a refused one shows an amount really read."""
    want = {r["as_of"]: r for r in fresh["pool_risk_snapshots"]}
    assert [r["as_of"] for r in served["pool_risk_snapshots"]] == list(want)
    for row in served["pool_risk_snapshots"]:
        assert row.get("policy_ref") == want[row["as_of"]].get("policy_ref"), row["as_of"]
        if row["drawdown_pct"] is not None:
            assert _r31_values(row)[:-1] == _r31_values(want[row["as_of"]])[:-1], row["as_of"]
        if row["ladder_state"] is not None:
            assert row["ladder_state"] == want[row["as_of"]]["ladder_state"], row["as_of"]


_R31_RECIPES: list[tuple] = []


def _r31_twin(seq):
    """A history with the same b9495a9d summary as ``seq`` but another replay, both ending in one shared tail.

    The twin adds one account-only heartbeat the event inventory never holds. The shared tail (another amount,
    then an account-only heartbeat) is delivered to both, as the R30 reproductions do.
    """
    rt = seq[0].get("runtime_id") or seq[0]["metadata"].get("runtime_id")
    reads = [e for e in seq if "cash" in (e["metadata"].get("account_facts") or {})]

    def counter(event, key):
        value = event["metadata"]["account_facts"].get(key)
        return value if isinstance(value, int) and value < 2**62 else 0

    def carrier(day, at, cash, revision, fills, key):
        event = _r12_account_only_heartbeat(rt, day, "09", cash)
        event["created_at"] = f"{day}T{at}:00Z"
        event["event_id"] = f"{rt}-r31-{key}"
        event["metadata"]["account_facts"]["fill_count"] = fills
        if revision is None:
            event["metadata"]["account_facts"].pop("ledger_revision", None)
        else:
            event["metadata"]["account_facts"]["ledger_revision"] = revision
        return event

    top = max(counter(e, "ledger_revision") for e in reads)
    fills = max(counter(e, "fill_count") for e in reads)
    after = _trading_days_from(date.fromisoformat(max(e["created_at"][:10] for e in seq)) + timedelta(days=1), 1)[0]
    tail = [carrier(after, "06:00", 99000.0, top + 100 if top else None, fills, "shared-a"),
            carrier(after, "07:00", 100000.0, top + 101 if top else None, fills, "shared-b")]
    def stored(store_cls, history):
        store = store_cls()  # in memory: the search writes hundreds of histories
        for event in history:
            store.project_event(copy.deepcopy(event))
        served = store.get(rt, tenant_id="tenant-dev")
        store.close()
        served.pop("projection_updated_at", None)
        (served.get("staleness") or {}).pop("age_seconds", None)
        return served

    def legacy(history):
        return stored(_load_frozen_b9495a9d()[0], history)

    def replay(history):
        return _r13_measurements(stored(RuntimeSummaryProjectionStore, history))

    base, truth = legacy(seq + tail), replay(seq + tail)
    def amounts(events):
        return {e["metadata"]["account_facts"]["cash"] for e in events}

    by_day = {d: [e for e in reads if e["created_at"][:10] == d] for d in sorted({e["created_at"][:10] for e in reads})}
    def candidates():
        yield from list(_R31_RECIPES)  # what imitated an earlier history of the same shape
        # A day that read two amounts is where a twin is found soonest.
        for day_iso in sorted(list(by_day)[:4], key=lambda d: -len(amounts(by_day[d]))):
            for cash in sorted(amounts(reads), key=lambda c: (c not in amounts(by_day[day_iso]), c)):
                for at in ("09:30", "04:00"):
                    for position in range(1, min(len(seq), 7) + 1):
                        yield day_iso, at, cash, position

    for recipe in candidates():
        day_iso, at, cash, position = recipe
        if day_iso not in by_day or cash not in amounts(reads) or position > len(seq):
            continue
        upto = [e for e in reads if e["created_at"][:10] <= day_iso]
        revision = max(counter(e, "ledger_revision") for e in upto) + 1 if top else None
        day_fills = max(counter(e, "fill_count") for e in by_day[day_iso])
        unseen = carrier(date.fromisoformat(day_iso), at, cash, revision, day_fills, "unseen")
        twin = [*seq[:position], unseen, *seq[position:], *tail]
        if legacy(twin) == base and replay(twin) != truth:
            with tempfile.TemporaryDirectory() as scratch:  # confirm on the persisted writer
                one, two = Path(scratch) / "a.json", Path(scratch) / "b.json"
                assert _r30_legacy_summary(one, seq + tail, rt) == _r30_legacy_summary(two, twin, rt)
            if recipe not in _R31_RECIPES:
                _R31_RECIPES.append(recipe)
            return twin
    return None


def _r31_parity_or_proven_ambiguity(seq, fresh, served):
    """Whether ``served`` equals replay. Otherwise it may only refuse, and only where a twin history exists."""
    _r31_assert_known_values_match(fresh, served)
    values = [[_r31_values(r)[:-1] for r in s["pool_risk_snapshots"]] for s in (served, fresh)]
    if values[0] == values[1]:
        return True
    amounts = {e["metadata"]["account_facts"]["cash"] for e in seq
               if "cash" in (e["metadata"].get("account_facts") or {})}
    for row, truth in zip(served["pool_risk_snapshots"], fresh["pool_risk_snapshots"]):
        if _r31_values(row)[:-1] != _r31_values(truth)[:-1]:
            assert row["drawdown_pct"] is None and row["cash"] in amounts, row["as_of"]
    assert _r31_twin(seq) is not None, "refused a history that no unseen read can imitate"
    return False


def _r30_assert_refused(monkeypatch, fresh, served, last_day):
    """An upgrade may refuse what a fresh replay knows; whatever it reports as known must match."""
    _r31_assert_known_values_match(fresh, served)
    if len(served["pool_risk_snapshots"]) < 20:
        assert None in [r["drawdown_utilisation"] for r in served["pool_risk_snapshots"]]
        return
    health = _r15_health(served)
    assert health["status"] == "unknown"
    pool_policy = _pool_health_module()
    for check in (_load_daily_check(), _load_parent_acceptance_check()):
        if check is not None:
            report, code = _run_daily_main(monkeypatch, check, served, pool_policy.pool_health(
                [], {}, served["pool_observations"], pool_policy.load_policy()), last_day)
            assert (report["verdict"], code) == ("failed", 1)


@pytest.mark.parametrize("name,order", _R29_ORDERS)
def test_round29_upgrade_replay_and_redelivery_agree(tmp_path, monkeypatch, name, order):
    reads, count = _R29_CASES[name]
    rt = f"rt-r29-{name}-{''.join(map(str, order))}"
    middle = []
    for i, (day, hour, cash, fills, revision) in enumerate(reads):
        event = _r23_read(rt, date(2026, 12, day), hour, cash, f"m{i}", fills, revision)
        if cash == 50000.0:
            event["metadata"]["account_facts"].update(positions=_R27_HELD, realized_pnl=0.0)
        middle.append(event)
    seq = [_r23_read(rt, date(2026, 12, 8), "06", 100000.0, "d0", 1, 10), *[middle[i] for i in order]]
    days = _trading_days_from(date(2026, 12, 8), count) if count else []
    if days:
        seq += _r23_tail(rt, days, max(r[0] for r in reads) - 7, 2)
    fresh = _r12_fresh(tmp_path, seq, rt)
    path, upgraded = _r12_upgrade_twice(tmp_path, seq, rt)
    served = [upgraded]
    for where in (tmp_path / "fresh.json", path):
        served += [_r21_redeliver(where, rt, [event]) for event in middle]  # each one, after a restart
    window = [r["as_of"] for r in fresh["pool_risk_snapshots"]]
    if days:
        assert window[-1] == days[-1].isoformat() and len(window) >= 19
    if (name, order) in _R30_REFUSED_ORDERS:  # fresh needed a cross-day arrival order nobody retained
        # served[1:1 + len(middle)] are redeliveries to the fresh store: those must still equal it.
        upgrades = [served[0], *served[1 + len(middle):]]
        for later in upgrades:
            _r30_assert_refused(monkeypatch, fresh, later, days[-1] if days else None)
        served = served[1:1 + len(middle)]
    for later in served:
        assert [r["as_of"] for r in later["pool_risk_snapshots"]] == window
        assert _r13_measurements(later) == _r13_measurements(fresh)
        assert _r15_health(later) == _r15_health(fresh)
    if days and (name, order) not in _R30_REFUSED_ORDERS:
        expected = ("failed", 1) if _r15_health(fresh)["status"] == "unknown" else ("passed", 0)
        _r19_probes(monkeypatch, fresh, upgraded, days[-1], *expected)
    # The verdicts themselves, so agreement on a wrong answer cannot pass.
    assert max(r["peak_equity"] or 0.0 for r in fresh["pool_risk_snapshots"]) in (0.0, 100000.0)
    if name == "refused_preclose":
        row = _r18_row(fresh, date(2026, 12, 10))
        assert (row["equity"], row["drawdown_utilisation"]) == (93500.0, 1.3)
    elif name == "refused_preclose_peak":
        assert fresh["pool_risk_snapshots"][-1]["drawdown_utilisation"] == 0.0
    elif name == "late_day_rewrite" and order == (0, 1, 2):
        row = _r18_row(fresh, date(2026, 12, 10))
        assert (row["equity"], row["drawdown_utilisation"]) == (93500.0, 1.3)
    elif name == "refused_zero_close":
        assert _r18_row(fresh, date(2026, 12, 9))["drawdown_utilisation"] == 0.0
    elif name == "zero_of_another_day" and order == (0, 1):
        assert _r18_row(fresh, date(2026, 12, 9))["drawdown_utilisation"] == 1.3
    elif name == "no_equity_yet":
        assert all(r["equity"] is None for r in fresh["pool_risk_snapshots"])


def test_round29_row_cap_holds_after_the_journal_seeds_rows(tmp_path):
    days = _trading_days_from(date(2025, 1, 2), 401)
    rt = "rt-r29-cap"
    seq = _r23_tail(rt, days, 0, 1)
    for event in seq:
        event["metadata"]["account_facts"]["ledger_revision"] = 10
    fresh = _r12_fresh(tmp_path, seq, rt)
    path, upgraded = _r12_upgrade_twice(tmp_path, seq, rt)
    stored = []
    for where in (tmp_path / "fresh.json", path):
        for _ in range(2):  # and again after a restart
            _r21_redeliver(where, rt, [seq[-1]])
            state = json.loads(where.read_text())
            found = [state]
            while found:
                node = found.pop()
                if isinstance(node, dict):
                    if prs.ROWS_KEY in node:
                        stored.append([r["as_of"] for r in node[prs.ROWS_KEY]])
                    found += node.values()
    assert len(stored) == 4
    assert all(kept == [d.isoformat() for d in days[1:]] for kept in stored)
    assert _r13_measurements(upgraded) == _r13_measurements(fresh)
    assert _r15_health(upgraded) == _r15_health(fresh)


def _r30_reads(rt, reads):
    return [_r23_read(rt, date(2026, 12, day), hour, cash, f"m{i}", fills, revision)
            for i, (day, hour, cash, fills, revision) in enumerate(reads)]


def _r30_account_only(rt, day, hour, cash, fills, revision):
    event = _r12_account_only_heartbeat(rt, date(2026, 12, day), hour, cash)
    event["metadata"]["account_facts"].update(fill_count=fills, ledger_revision=revision)
    return event


def _r30_legacy_summary(path, seq, rt):
    _write_real_b9495a9d_summary(path, seq)
    store = _load_frozen_b9495a9d()[0](path=str(path))
    served = store.get(rt, tenant_id="tenant-dev")
    store.close()
    served.pop("projection_updated_at", None)  # wall clock of the write and of this read
    (served.get("staleness") or {}).pop("age_seconds", None)
    return served


# name: (inventory reads, window, tail cash on its second day, the history with an account-only read as
# (inventory read order, that read), the order of the history without one)
_R30_TWINS = {
    # R30 finding 1: the cross-day order that explains the rewrite is also explained by an unseen read.
    "cross_day_rewrite": (((9, "04", 93500.0, 2, None), (10, "07", 100000.0, 2, 9), (10, "08", 93500.0, 1, 9)),
                          21, 100000.0, ((0, 1, 2), (10, "09", 93500.0, 2, 13)), (1, 0, 2)),
    # R30 finding 2: a ledger-monotonic pair whose rewrite count one account-only read also explains.
    "extra_rewrite": (((8, "08", 96000.0, 2, 12), (8, "07", 100000.0, 2, 11)),
                      20, 99000.0, ((1, 0), (8, "09", 100000.0, 2, 13)), (0, 1)),
    # R30 finding 3: the refused 150000 read may equally have been an account-only reading.
    "refused_peak": (((10, "07", 96000.0, 1, None), (10, "06", 150000.0, 1, 11), (9, "04", 100000.0, 2, 11)),
                     23, 99000.0, ((0, 1, 2), (10, "09", 150000.0, 2, 13)), (0, 1, 2)),
    # R31 finding 1: an account-only read repeating the stored amount adds no revision, high or low.
    **{f"repeated_amount_{int(amount)}": (((9, "06", amount, 2, 11), (9, "07", 100000.0, 2, 12)),
                                          20, 99000.0, ((1, 0), (9, "08", amount, 2, 13)), (1, 0))
       for amount in (150000.0, 96000.0)},
}


@pytest.mark.parametrize("name", sorted(_R30_TWINS))
def test_round30_histories_with_one_legacy_summary_stay_refused(tmp_path, monkeypatch, name):
    """Two complete histories persist the same b9495a9d summary and replay to different risk."""
    reads, count, second_cash, (order, unseen), plain = _R30_TWINS[name]
    rt = f"rt-r30-{name}"
    days = _trading_days_from(date(2026, 12, 8), count)
    start = max(r[0] for r in reads) - 7
    tail = _r23_tail(rt, days, start, 2)
    tail[1]["metadata"]["account_facts"].update(cash=second_cash, realized_pnl=second_cash - 100000.0)
    # The same last heartbeat on both paths, so no summary field remembers the unseen one.
    last = _r30_account_only(rt, days[start].day, "07", 100000.0, 2, 20 + start)
    last["metadata"]["risk_policy_facts"] = copy.deepcopy(tail[0]["metadata"]["risk_policy_facts"])
    tail.insert(1, last)
    d0 = _r23_read(rt, days[0], "06", 100000.0, "d0", 1, 10)
    middle = _r30_reads(rt, reads)
    seq = [d0, *[middle[i] for i in plain], *tail]
    twin = [d0, *[middle[i] for i in order], _r30_account_only(rt, *unseen), *tail]
    assert _r30_legacy_summary(tmp_path / "a.json", seq, rt) == _r30_legacy_summary(tmp_path / "b.json", twin, rt)
    (tmp_path / "one").mkdir()
    (tmp_path / "two").mkdir()
    fresh = _r12_fresh(tmp_path / "one", seq, rt)
    other = _r12_fresh(tmp_path / "two", twin, rt)
    assert _r13_measurements(fresh) != _r13_measurements(other)
    path, upgraded = _r12_upgrade_twice(tmp_path, seq, rt)
    for served in (upgraded, _r21_redeliver(path, rt, middle)):
        # Neither history's verdict may be claimed: the doubtful day and what rests on it are refused.
        assert _r15_health(served)["status"] == "unknown" or all(
            row["drawdown_utilisation"] is None
            for row, a, b in zip(served["pool_risk_snapshots"], fresh["pool_risk_snapshots"],
                                 other["pool_risk_snapshots"])
            if a["drawdown_utilisation"] != b["drawdown_utilisation"]
        )
        for truth in (fresh, other):
            _r30_assert_refused(monkeypatch, truth, served, days[-1])


@pytest.mark.parametrize("name,reads", [
    ("equal_reads_refused_between", ((9, "06", 96000.0, 2, None), (8, "08", 100000.0, 2, None),
                                     (9, "07", 93500.0, 1, 12))),
    ("extra_rewrite", _R30_TWINS["extra_rewrite"][0]),
    # R31 finding 2: the amounts differ too, not only the verdict.
    ("older_revision_amount_last", ((9, "07", 96000.0, 1, 9), (9, "06", 93500.0, 1, 12), (9, "08", 96000.0, 1, 9))),
])
def test_round30_unexplained_rewrite_refuses_the_day(tmp_path, monkeypatch, name, reads):
    """R30 finding 2: these stay refused; no retained fact orders the rewrite."""
    rt = f"rt-r30f2-{name}"
    days = _trading_days_from(date(2026, 12, 8), 20)
    seq = [_r23_read(rt, days[0], "06", 100000.0, "d0", 1, 10), *_r30_reads(rt, reads),
           *_r23_tail(rt, days, max(r[0] for r in reads) - 7, 2)]
    fresh = _r12_fresh(tmp_path, seq, rt)
    _, upgraded = _r12_upgrade_twice(tmp_path, seq, rt)
    assert _r15_health(fresh)["status"] == "known"
    _r30_assert_refused(monkeypatch, fresh, upgraded, days[-1])
    assert not _r31_parity_or_proven_ambiguity(seq, fresh, upgraded)


def _r30_random_history(seed):
    rng = random.Random(seed)
    rt = f"rt-r30sw-{seed}"
    days = _trading_days_from(date(2026, 12, 8), 20 + rng.choice((0, 1, 3)))
    reads = [(rng.choice((8, 9, 10)), rng.choice(("04", "06", "07", "08")),
              rng.choice((93500.0, 96000.0, 100000.0, 100000.0, 150000.0)),
              rng.choice((1, 2)), rng.choice((None, 9, 11, 12))) for _ in range(3)]
    return rt, days, [_r23_read(rt, days[0], "06", 100000.0, "d0", 1, 10), *_r30_reads(rt, reads),
                      *_r23_tail(rt, days, max(r[0] for r in reads) - 7, 2)]


# A fixed slice of the offline sweep plus every seed that once reported a known value unlike a fresh replay.
_R30_SEEDS = [*range(30000, 30048), *(30000 + i for i in (75, 362, 395, 504, 855, 1371, 1591))]


@pytest.mark.parametrize("seed", _R30_SEEDS)
def test_round30_upgrade_never_reports_a_known_value_unlike_replay(tmp_path, seed):
    rt, days, seq = _r30_random_history(seed)
    fresh = _r12_fresh(tmp_path, seq, rt)
    _, upgraded = _r12_upgrade_twice(tmp_path, seq, rt)
    _r31_assert_known_values_match(fresh, upgraded)
    health = _r15_health(upgraded)
    assert health["status"] == "unknown" or health == _r15_health(fresh)


def _r32_case(rt, name):
    """R32 reproductions: ``(sequence, day count, events to redeliver)``."""
    count = {"non_equity_held": 20, "non_equity_flat_zero": 20, "lost_peak": 21, "lost_peak_left_window": 22,
             "doubted_ladder": 20, "doubted_ladder_new_version": 22}[name]
    days = _trading_days_from(date(2026, 12, 8), count)
    d0 = _r23_read(rt, days[0], "06", 100000.0, "d0", 1, 10)
    tail = _r23_tail(rt, days, 2, 4)
    for event in tail:
        if "fill_count" in (event["metadata"].get("performance_telemetry") or {}):
            event["metadata"]["performance_telemetry"]["fill_count"] = 4
    if name.startswith("non_equity"):
        held = name == "non_equity_held"
        snap = _r23_read(rt, days[1], "07", 96000.0, "s", 2, 12)
        only = _r30_account_only(rt, 9, "08", 46000.0 if held else 0.0, 3, 13)
        only["metadata"]["account_facts"].update(positions=_R27_HELD if held else [], realized_pnl=-4000.0)
        return [d0, snap, only, *tail], count, [snap]
    if name.startswith("lost_peak"):
        only = _r30_account_only(rt, 9, "08", 150000.0, 2, 13)
        snap = _r23_read(rt, days[1], "07", 96000.0, "s", 2, 12)
        early = _r23_read(rt, days[1], "06", 96000.0, "e", 2, 11)
        if name == "lost_peak":
            early["metadata"].pop("account_facts")
        return [d0, only, snap, early, *tail], count, [snap, early]
    beat = _r22_heartbeat(_r23_read(rt, days[1], "07", 100000.0, "h", 2, 12))
    beat["metadata"]["risk_policy_facts"] = copy.deepcopy(d0["metadata"]["risk_policy_facts"])
    snap = _r23_read(rt, days[1], "06", 93500.0, "s", 2, 11)
    for event in tail:
        event["metadata"]["account_facts"].update(cash=96000.0, realized_pnl=-4000.0)
        if name == "doubted_ladder_new_version":
            event["metadata"]["risk_policy_facts"].update(risk_policy_version="4.0", risk_policy_digest="4" * 64)
    return [d0, beat, snap, *tail], count, [beat, snap]


_R32_CASES = ["non_equity_held", "non_equity_flat_zero", "lost_peak", "lost_peak_left_window",
              "doubted_ladder", "doubted_ladder_new_version"]


@pytest.mark.parametrize("name", _R32_CASES)
def test_round32_upgrade_never_claims_what_replay_contradicts(tmp_path, monkeypatch, name):
    """R32: unseen account reads and doubted readings stay out of every known value and ladder verdict."""
    if name == "doubted_ladder":  # the doubted-reading rule itself, behind the coverage refusal
        _assume_account_coverage(monkeypatch)
    rt = f"rt-r32-{name}"
    seq, count, redeliver = _r32_case(rt, name)
    last = _trading_days_from(date(2026, 12, 8), count)[-1]
    fresh = _r12_fresh(tmp_path, seq, rt)
    path, upgraded = _r12_upgrade_twice(tmp_path, seq, rt)
    for served in (upgraded, _r21_redeliver(path, rt, redeliver)):
        _r31_assert_known_values_match(fresh, served)
        health = _r15_health(served)
        assert health["status"] == "unknown" or health == _r15_health(fresh)
    rows = upgraded["pool_risk_snapshots"]
    if name != "doubted_ladder":
        _r30_assert_refused(monkeypatch, fresh, upgraded, last)
        assert rows[-1]["drawdown_utilisation"] is None and rows[-1]["ladder_state"] is None
    else:  # amounts and peak are proven on later days; only the ladder they were reached through is not
        assert [r["drawdown_utilisation"] for r in rows[2:]] == pytest.approx([0.8] * len(rows[2:]))
        assert all(r["ladder_state"] is None for r in rows[2:])


def _r33_case(rt, name, variant):
    """R33: an account-only heartbeat hidden behind a state_digest snapshot (A) or a later heartbeat (B)."""
    seq, count, redeliver = _r32_case(rt, name)
    days = _trading_days_from(date(2026, 12, 8), count)
    if variant == "digest":
        from services.execution.lean_runtime import paper_runtime

        meta = seq[0]["metadata"]
        meta["runtime_package"] = "paper_execution_runtime"
        meta["state_digest"] = paper_runtime._state_change_digest({
            k: meta.get(k) for k in ("performance_telemetry", "member_virtual_books", "account_facts",
                                     "risk_policy_facts")})
    else:
        beat = _r11_plain_hb(rt, days[1], "09", f"{rt}-later")
        beat["metadata"]["risk_policy_facts"] = copy.deepcopy(seq[0]["metadata"]["risk_policy_facts"])
        seq.insert(4, beat)
    return seq, days, redeliver


@pytest.mark.parametrize("variant", ["digest", "later_heartbeat"])
@pytest.mark.parametrize("name", ["non_equity_held", "non_equity_flat_zero", "lost_peak"])
def test_round33_no_digest_or_later_heartbeat_proves_earlier_account_reads(tmp_path, monkeypatch, name, variant):
    rt = f"rt-r33-{name}-{variant}"
    seq, days, redeliver = _r33_case(rt, name, variant)
    fresh = _r12_fresh(tmp_path, seq, rt)
    path, upgraded = _r12_upgrade_twice(tmp_path, seq, rt)
    for served in (upgraded, _r21_redeliver(path, rt, redeliver)):
        _r30_assert_refused(monkeypatch, fresh, served, days[-1])
        assert all(r["peak_equity"] is None and r["drawdown_utilisation"] is None and r["ladder_state"] is None
                   for r in served["pool_risk_snapshots"])


@pytest.mark.parametrize("name", ["lost_peak", "non_equity_flat_zero"])
def test_round33_gap_survives_a_replaced_heartbeat_before_the_inventory_arrives(tmp_path, monkeypatch, name):
    """A start without an inventory, then a heartbeat of this writer, then verified restarts."""
    rt = f"rt-r33-later-inventory-{name}"
    seq, count, _ = _r32_case(rt, name)
    last = _trading_days_from(date(2026, 12, 8), count)[-1]
    beat = _r11_plain_hb(rt, last, "09", f"{rt}-new-writer")
    fresh = _r12_fresh(tmp_path, [*seq, beat], rt)
    reader_ev = _r8_reader_events(seq)
    path = tmp_path / "legacy.json"
    _write_real_b9495a9d_summary(path, seq)
    store = RuntimeSummaryProjectionStore(path=str(path))
    store.backfill_pool_risk_ladder_history(_r8_reader(reader_ev), binding_store=_r8_catalog(rt, reader_ev),
                                            expected_event_inventory=None)
    store.project_event(copy.deepcopy(beat))
    store.close()
    full = _r8_reader_events([*seq, beat])
    for _ in range(2):
        store = RuntimeSummaryProjectionStore(path=str(path))
        store.backfill_pool_risk_ladder_history(
            _r8_reader(full), binding_store=_r8_catalog(rt, full),
            expected_event_inventory=lambda **_k: {e["event_id"]: e["binding_id"] for e in full},
        )
        served = store.get(rt, tenant_id="tenant-dev")
        store.close()
        _r30_assert_refused(monkeypatch, fresh, served, last)
        assert served["pool_risk_snapshots"][-1]["peak_equity"] is None


@pytest.mark.parametrize("beat_day", [1, 19])
def test_round33_a_summary_this_writer_started_keeps_its_history_known(tmp_path, beat_day):
    """The proven path: this writer folds every heartbeat, so restarts refuse nothing."""
    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r33-own-{beat_day}"
    seq = [_r23_read(rt, days[0], "06", 100000.0, "d0", 1, 10), *_r23_tail(rt, days, 1, 1)]
    seq.insert(beat_day + 1, _r11_plain_hb(rt, days[beat_day], "08", f"{rt}-hb"))
    fresh = _r12_fresh(tmp_path, seq, rt)
    served = _r21_redeliver(tmp_path / "fresh.json", rt, [seq[-1]])
    assert _r13_measurements(served) == _r13_measurements(fresh)
    assert _r15_health(served) == _r15_health(fresh)
    assert fresh["pool_risk_snapshots"][-1]["drawdown_utilisation"] is not None


@pytest.mark.parametrize("retention_passed", [False, True])
def test_round33_refusal_ends_only_when_retention_passes_the_gap(retention_passed):
    days = _trading_days_from(date(2025, 1, 2), prs.RETENTION_TRADING_DAYS)
    rows = [{"as_of": d.isoformat(), "pool_id": POOL, "equity": 100000.0, "initial_cash": 100000.0} for d in days]
    until = (days[0] - timedelta(days=1) if retention_passed else days[0]).isoformat()
    prs.finalize(rows, unseen_until=until)
    assert [r["peak_equity"] for r in rows] == [100000.0 if retention_passed else None] * len(rows)


@pytest.mark.parametrize("seen,rolled,refused", [
    (None, False, False),  # one binding and never a heartbeat: every account read came in a snapshot
    (None, True, True),  # the older writer dropped the heartbeat at the rollover
    ("", False, False),  # this writer's own summary
])
def test_round33_only_an_older_writer_leaves_a_gap(seen, rolled, refused):
    current = {"capital_pool_id": POOL, "deployment_stage": "paper", "binding_id": "rtb-b",
               "last_event_at": "2026-12-09T06:00:00Z"}
    if rolled:
        current["_retired_binding_ids"] = ["rtb-a"]
    if seen is not None:
        current[prs.HEARTBEAT_SEEN_KEY] = seen
    prs.note_unseen_reads(current)
    assert current.get(prs.UNSEEN_READ_KEY) == ("2026-12-09" if refused else None)


class _CoveredInventory(dict):
    """The loader's mapping shape: event bindings plus the declared account-read coverage."""

    account_reads_covered_through = None


def _r34_upgrade(tmp_path, seq, rt, first):
    """Real b9495a9d persistence, an optional unproven startup, then two with account coverage."""
    events = _ReaderEvents(e for e in seq if e in _r8_reader_events(seq) or "account_facts" in (e.get("metadata") or {}))
    events.held = list(seq)
    path = tmp_path / "legacy.json"
    _write_real_b9495a9d_summary(path, seq)

    def start(reader_ev, through):
        mapping = _CoveredInventory({e["event_id"]: e["binding_id"] for e in reader_ev})
        mapping.account_reads_covered_through = through
        store = RuntimeSummaryProjectionStore(path=str(path))
        store.backfill_pool_risk_ladder_history(
            _r8_reader(reader_ev), binding_store=_r8_catalog(rt, reader_ev),
            expected_event_inventory=None if first == "none" and through is None else lambda **_k: mapping,
        )
        served = store.get(rt, tenant_id="tenant-dev")
        store.close()
        return served

    if first:
        start(_r8_reader_events(seq), None)
    through = max((e["created_at"] for e in seq), key=prs._parse)
    served = [start(events, through) for _ in range(2)]
    assert served[0]["pool_risk_snapshots"] == served[1]["pool_risk_snapshots"]
    return served[1]


def _r34_assert_equals_fresh(tmp_path, seq, rt, first):
    fresh = _r12_fresh(tmp_path, seq, rt)
    served = _r34_upgrade(tmp_path, seq, rt, first)
    assert [_r31_values(r) for r in served["pool_risk_snapshots"]] == [
        _r31_values(r) for r in fresh["pool_risk_snapshots"]]
    assert _r15_health(served) == _r15_health(fresh)


@pytest.mark.parametrize("first", ["", "old", "none"])
@pytest.mark.parametrize("name", _R32_CASES)
def test_r34_proven_account_reads_restore_the_replay_of_every_r32_case(tmp_path, name, first):
    rt = f"rt-r34-{name}-{first}"
    _r34_assert_equals_fresh(tmp_path, _r32_case(rt, name)[0], rt, first)


@pytest.mark.parametrize("first", ["", "old", "none"])
@pytest.mark.parametrize("seed", [30000, 30001, 30037, 30286])
def test_r34_proven_account_reads_restore_the_replay_of_any_arrival_order(tmp_path, seed, first):
    rt, _, seq = _r30_random_history(seed)
    _r34_assert_equals_fresh(tmp_path, seq, rt, first)


# R49: dated policy evidence kept outside the rows is checked before any rebuild.


def _r49_read(mode, rt, day, hour="06", *, ver="3.0", off=0.05, warn=0.025, binding="rtb-paper-001",
              account=True, effective_at=None):
    ev = _ladder_event(
        mode, rt, 0, day, tenant="tenant-dev", created=f"{day}T{hour}:00:00Z", binding=binding,
        event_id=f"{rt}-{day}-{hour}", version=ver, digest=ver[0] * 64, risk_off=off, warn=warn,
        effective_at=effective_at,
    )
    if not account:
        ev["metadata"].pop("account_facts", None)
    return ev


def _r49_start(path, rt, listed, through):
    """A startup against a database and inventory holding exactly ``listed``; ``None`` = no inventory."""
    from services.telemetry.main import _LadderEventBindings

    store = RuntimeSummaryProjectionStore(path=str(path))

    def inventory(**_):
        mapping = _LadderEventBindings({e["event_id"]: e["binding_id"] for e in listed})
        mapping.account_reads_covered_through = through or None
        return mapping

    stats = store.backfill_pool_risk_ladder_history(
        _r8_reader(_r8_reader_events(listed)), binding_store=_r8_catalog(rt, listed),
        expected_event_inventory=None if through is None else inventory,
    )
    return store, stats


def _r49_served(store, rt):
    served = store.get(rt, tenant_id="tenant-dev")
    store.close()
    return served


def _r49_verdicts(monkeypatch, served, last_day):
    pool_policy = _pool_health_module()
    health = pool_policy.pool_health([], {}, served["pool_observations"], pool_policy.load_policy())
    verdicts = []
    for check in (_load_daily_check(), _load_parent_acceptance_check()):
        if check is not None:
            report, code = _run_daily_main(monkeypatch, check, served, health, last_day)
            verdicts.append((report["verdict"], code))
    return verdicts


def _r49_assert_failed(monkeypatch, served, last_day):
    assert set(_r49_verdicts(monkeypatch, served, last_day)) == {("failed", 1)}


def _r49_history(served):
    hist = served["pool_drawdown_ladder_history"]
    return hist and {k: hist[k] for k in ("first_ladder_day", "pre_ladder_policy_refs",
                                          "pre_ladder_policy_errors", "history_complete")}


@pytest.mark.parametrize("through", ["", "covered"])
@pytest.mark.parametrize("order", ["04z_first", "06z_first"])
@pytest.mark.parametrize("mode", ["idle", "valuation"])
def test_round49_inventory_missing_the_first_ladder_read_keeps_it(tmp_path, monkeypatch, mode, order, through):
    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r49f1-{mode}"
    early = _r49_read(mode, rt, days[0], "04")
    late = _r49_read(mode, rt, days[0], off=None, warn=None)
    first, second = (early, late) if order == "04z_first" else (late, early)
    rest = [_r49_read(mode, rt, d, off=None, warn=None) for d in days[1:6]]
    rest += [_r49_read(mode, rt, d, ver="4.0") for d in days[6:]]
    path = tmp_path / "s.json"
    _write_real_b9495a9d_summary(path, [first])
    store, _ = _r49_start(path, rt, [first], None)
    for event in (second, *rest):
        store.project_event(copy.deepcopy(event))
    store.close()

    listed = [late, *rest]
    through = through and f"{days[-1]}T06:00:00Z"
    for _ in range(2):
        store, stats = _r49_start(path, rt, listed, through)
        served = _r49_served(store, rt)
        assert stats["verified"] == 0
        assert _r49_history(served)["first_ladder_day"] == days[0].isoformat()
        assert _r49_history(served)["history_complete"] is False
        _r49_assert_failed(monkeypatch, served, days[-1])

    store, stats = _r49_start(path, rt, [early, *listed], through)
    served = _r49_served(store, rt)
    assert stats["verified"] == 1
    assert _r49_history(served)["first_ladder_day"] == days[0].isoformat()
    assert _r49_history(served)["history_complete"] is True
    _r49_assert_failed(monkeypatch, served, days[-1])


@pytest.mark.parametrize("lost", ["ladder", "lookup_error", "pre_ladder_ref"])
@pytest.mark.parametrize("mode", ["idle", "valuation"])
def test_round49_inventory_missing_a_retired_binding_read_keeps_it(tmp_path, mode, lost):
    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r49f1b-{mode}-{lost}"
    old_day = date(2026, 12, 7)
    switch = f"{days[6]}T01:00:00Z"
    early = _r49_read(mode, rt, old_day, "04", ver="3.0" if lost == "ladder" else "2.0",
                      off=0.05 if lost == "ladder" else None, warn=0.025 if lost == "ladder" else None)
    if lost == "lookup_error":
        early["metadata"]["risk_policy_facts"] = {"unavailable_reason": "LookupError"}
    listed = [_r49_read(mode, rt, d, off=None, warn=None) for d in days[:6]]
    listed += [_r49_read(mode, rt, d, ver="4.0", binding="rtb-paper-002",
                         effective_at=switch if d == days[6] else None) for d in days[6:]]
    path = tmp_path / "s.json"
    _write_real_b9495a9d_summary(path, [early])
    store, _ = _r49_start(path, rt, [early], None)
    for event in listed:
        store.project_event(copy.deepcopy(event))
    store.close()
    before = json.loads(path.read_text(encoding="utf-8"))

    store, stats = _r49_start(path, rt, listed, f"{days[-1]}T06:00:00Z")
    served = _r49_served(store, rt)
    assert stats["verified"] == 0
    assert _r49_history(served)["history_complete"] is False
    (held,), (kept,) = ([s[prs.LADDER_EVIDENCE_KEY][POOL] for s in doc.values()]
                        for doc in (before, json.loads(path.read_text(encoding="utf-8"))))
    assert kept == held

    store, stats = _r49_start(path, rt, [early, *listed], f"{days[-1]}T06:00:00Z")
    served = _r49_served(store, rt)
    assert stats["verified"] == 1
    assert _r49_history(served)["history_complete"] is True


def _r49_twenty_days(mode, rt):
    days = _trading_days_from(date(2026, 11, 26), 21)
    return days, [_r49_read(mode, rt, d) for d in days[:20]]


@pytest.mark.parametrize("live_write", [True, False])
@pytest.mark.parametrize("through", ["", "covered"])
@pytest.mark.parametrize("account", [False, True])
def test_round49_later_limit_removal_is_never_overwritten_by_an_older_one(
    tmp_path, monkeypatch, account, through, live_write
):
    rt = "rt-r49f2"
    days, listed = _r49_twenty_days("idle", rt)
    removed = _r49_read("idle", rt, days[20], "04", off=None, warn=None, account=account)
    carry = _r49_read("idle", rt, days[20])
    carry["metadata"].pop("risk_policy_facts")
    path = tmp_path / "s.json"
    _write_real_b9495a9d_summary(path, [*listed, removed])

    store, stats = _r49_start(path, rt, listed, through and f"{days[20]}T04:00:00Z")
    assert stats["verified"] == 0
    if live_write:
        store.project_event(copy.deepcopy(carry))
    served = _r49_served(store, rt)
    assert served["pool_observations"][-1]["drawdown_limit"] is None
    _r49_assert_failed(monkeypatch, served, days[20])

    full = [*listed, removed, *([carry] if live_write else [])]
    fresh_store = RuntimeSummaryProjectionStore(path=str(tmp_path / "fresh.json"))
    for event in full:
        fresh_store.project_event(copy.deepcopy(event))
    fresh = _r49_served(fresh_store, rt)
    store, stats = _r49_start(path, rt, full, through and f"{days[20]}T06:00:00Z")
    served = _r49_served(store, rt)
    assert stats["verified"] == 1
    if live_write:
        assert fresh["pool_observations"][-1]["drawdown_limit"] is None
        _r49_assert_failed(monkeypatch, fresh, days[20])
    if through:
        assert [o["drawdown_limit"] for o in served["pool_observations"]] == [
            o["drawdown_limit"] for o in fresh["pool_observations"]]
        assert _r49_verdicts(monkeypatch, served, days[20]) == _r49_verdicts(monkeypatch, fresh, days[20])
    else:  # without declared account coverage the older writer's amounts stay refused
        _r49_assert_failed(monkeypatch, served, days[20])


@pytest.mark.parametrize("mode", ["idle", "valuation"])
def test_round49_quarantine_after_a_refusal_keeps_the_original_claim(tmp_path, monkeypatch, mode):
    rt = f"rt-r49f3-{mode}"
    days, listed = _r49_twenty_days(mode, rt)
    early, late = _r49_read(mode, rt, days[20], "04"), _r49_read(mode, rt, days[20])
    path = tmp_path / "s.json"
    _write_real_b9495a9d_summary(path, [*listed, early])
    store, _ = _r49_start(path, rt, listed, f"{days[20]}T04:00:00Z")
    store.project_event(copy.deepcopy(late))
    store.close()

    full = [*listed, early, late]
    fresh_store = RuntimeSummaryProjectionStore(path=str(tmp_path / "fresh.json"))
    for event in full:
        fresh_store.project_event(copy.deepcopy(event))
    fresh = _r49_served(fresh_store, rt)
    for _ in range(2):
        store, _ = _r49_start(path, rt, full, f"{days[20]}T06:00:00Z")
        served = _r49_served(store, rt)
        assert _r49_history(served) == _r49_history(fresh)
        assert _r49_verdicts(monkeypatch, served, days[20]) == _r49_verdicts(monkeypatch, fresh, days[20])
