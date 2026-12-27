"""PoolRiskSnapshot: one row per paper pool and trading day, from owner valuation facts."""

from __future__ import annotations

import copy
import importlib
import itertools
import json
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

from services.telemetry import pool_risk_snapshot as prs
from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore
from services.telemetry.test_runtime_summary_ledger_book import REFUSED
from services.telemetry.test_runtime_summary_projection import (
    _RECORDED_2330_CALENDAR_EVIDENCE as CALENDAR,
    _event,
)

POOL = "pool-paper-001"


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
    # A book with more fills was saved later, so its revision is higher whatever time it is published.
    revision = fill_count * 10**11 + day.toordinal() * 100000 + clock[0] * 3600 + clock[1] * 60 + clock[2]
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

    # Case 2a: past days already existed and days[2] had a same-day resolved read before the failed read.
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

    # Case 2b: no same-day resolution on days[2] -> carried limits are invalidated fail-closed on failure.
    store_no_res = RuntimeSummaryProjectionStore(path=str(tmp_path / "no_res.json"))
    store_no_res.project_event(
        _idle_state_snapshot(days[1], created=f"{days[1].isoformat()}T06:00:00Z", effective_at=start_at)
    )
    store_no_res.project_event(copy.deepcopy(hb2))
    store_no_res.project_event(copy.deepcopy(bad2))
    rows_no_res = store_no_res.get("rt-3252fa75")["pool_risk_snapshots"]
    assert [r["as_of"] for r in rows_no_res] == [d.isoformat() for d in days]
    assert rows_no_res[0].get("policy_unavailable") is None
    assert rows_no_res[0]["drawdown_limit"] is None and rows_no_res[0]["gross_limit"] is None
    assert rows_no_res[0]["policy_ref"] == {"unavailable_reason": "risk_policy_facts_missing"}
    assert rows_no_res[1].get("policy_unavailable") is None and rows_no_res[1]["drawdown_limit"] == 0.10
    assert rows_no_res[2]["drawdown_limit"] is None and rows_no_res[2]["gross_limit"] is None
    assert rows_no_res[2]["policy_ref"] == {"unavailable_reason": "CapitalPoolReadError"}
    assert "policy_unavailable" not in rows_no_res[2]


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


def test_out_of_order_older_resolved_policy_does_not_regress_policy_key(tmp_path):
    """Out-of-order pre-v3.0 resolved event (no drawdown_risk_off) must not overwrite newer v3.0 POLICY_KEY."""
    store = make(tmp_path)
    day_v2, day_v3, day_hb = date(2026, 12, 4), date(2026, 12, 7), date(2026, 12, 8)
    # Newer v3.0 snapshot arrives first with drawdown_risk_off=0.05.
    v3_snap = _idle_state_snapshot(
        day_v3,
        created=f"{day_v3.isoformat()}T06:00:00Z",
        limit=0.15,
        risk_off=0.05,
        digest="3" * 64,
    )
    v3_snap["metadata"]["risk_policy_facts"]["risk_policy_version"] = "3.0"
    v3_snap["metadata"]["risk_policy_facts"]["drawdown_warn"] = 0.025
    store.project_event(v3_snap)
    # Out-of-order older v2.0 snapshot arrives without drawdown_risk_off or drawdown_warn.
    old_v2 = _idle_state_snapshot(
        day_v2,
        created=f"{day_v2.isoformat()}T06:00:00Z",
        limit=0.15,
        risk_off=None,
        digest="2" * 64,
    )
    old_v2["event_id"] = "rss-old-v2"
    old_v2["metadata"]["risk_policy_facts"]["risk_policy_version"] = "2.0"
    old_v2["metadata"]["risk_policy_facts"].pop("drawdown_risk_off", None)
    old_v2["metadata"]["risk_policy_facts"].pop("drawdown_warn", None)
    raw = store.project_event(old_v2)

    assert raw[prs.POLICY_KEY]["risk_policy_version"] == "3.0"
    assert raw[prs.POLICY_KEY]["drawdown_risk_off"] == 0.05
    assert raw[prs.POLICY_KEY]["drawdown_warn"] == 0.025
    assert raw[prs.POLICY_RESOLVED_DAY_KEY] == day_v3.isoformat()

    # Subsequent idle heartbeat day keeps carrying v3.0 drawdown_limit=0.05.
    hb = _event("heartbeat", created_at=f"{day_hb.isoformat()}T06:00:00Z")
    hb.update(runtime_id="rt-3252fa75", event_id="hb-after-ooo")
    store.project_event(hb)
    by_day = {r["as_of"]: r for r in store.get("rt-3252fa75")["pool_risk_snapshots"]}
    assert by_day[day_v2.isoformat()]["drawdown_limit"] is None
    assert by_day[day_v2.isoformat()]["nulls"]["drawdown_limit"] == "policy_drawdown_risk_off_missing"
    assert by_day[day_v3.isoformat()]["drawdown_limit"] == 0.05
    assert by_day[day_hb.isoformat()]["drawdown_limit"] == 0.05
    assert by_day[day_hb.isoformat()]["ladder_state"] == "normal"


def test_same_day_out_of_order_rank1_idle_policy_converges_to_newer_v3(tmp_path):
    """Both arrival orders for same-day rank=1 v2.0 (05:35Z) and v3.0 (06:00Z) converge to v3.0."""
    day = date(2026, 12, 7)
    early_v2 = _idle_state_snapshot(
        day,
        created=f"{day.isoformat()}T05:35:00Z",
        limit=0.15,
        risk_off=None,
        digest="2" * 64,
    )
    early_v2["event_id"] = "rss-day-early-v2"
    early_v2["metadata"]["risk_policy_facts"]["risk_policy_version"] = "2.0"
    early_v2["metadata"]["risk_policy_facts"].pop("drawdown_risk_off", None)
    early_v2["metadata"]["risk_policy_facts"].pop("drawdown_warn", None)

    late_v3 = _idle_state_snapshot(
        day,
        created=f"{day.isoformat()}T06:00:00Z",
        limit=0.15,
        risk_off=0.05,
        digest="3" * 64,
    )
    late_v3["event_id"] = "rss-day-late-v3"
    late_v3["metadata"]["risk_policy_facts"]["risk_policy_version"] = "3.0"
    late_v3["metadata"]["risk_policy_facts"]["drawdown_warn"] = 0.025

    store_in_order = RuntimeSummaryProjectionStore(path=str(tmp_path / "in_order.json"))
    store_in_order.project_event(copy.deepcopy(early_v2))
    store_in_order.project_event(copy.deepcopy(late_v3))
    (row_in_order,) = store_in_order.get("rt-3252fa75")["pool_risk_snapshots"]

    store_reversed = RuntimeSummaryProjectionStore(path=str(tmp_path / "reversed.json"))
    store_reversed.project_event(copy.deepcopy(late_v3))
    store_reversed.project_event(copy.deepcopy(early_v2))
    (row_reversed,) = store_reversed.get("rt-3252fa75")["pool_risk_snapshots"]

    for row in (row_in_order, row_reversed):
        assert row["drawdown_limit"] == 0.05
        assert row["drawdown_warn_limit"] == 0.025
        assert row["ladder_state"] == "normal"
        assert row["drawdown_utilisation"] == 0.0
        assert row["policy_ref"]["risk_policy_version"] == "3.0"

    assert store_reversed.project_event({**copy.deepcopy(early_v2), "event_id": "rss-early-replay"})[
        prs.POLICY_KEY
    ]["risk_policy_version"] == "3.0"


@pytest.mark.parametrize("mode", ["idle", "active"])
def test_reproduce_51912494104_pre_and_post_v3_window_then_pass_at_20(tmp_path, mode):
    """End-to-end replay: 9 v2.0 days + 14 v3.0 days => 14/20 pending; +6 v3.0 days => 20/20 passed."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    spec = importlib.util.spec_from_file_location(
        "pool_risk_snapshot_day_e2e",
        Path(__file__).resolve().parents[2] / "acceptance" / "pool_risk_snapshot_day.py",
    )
    daily_check = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(daily_check)

    store = make(tmp_path)
    days = []
    cursor = date(2026, 11, 24)
    while len(days) < 29:
        if prs.is_trading_day(cursor, set()):
            days.append(cursor)
        cursor += timedelta(days=1)
    rt = "rt-3252fa75" if mode == "idle" else "rt-paper-001"

    def emit_day(idx, day, is_v3):
        if mode == "idle":
            ev = _idle_state_snapshot(
                day,
                runtime=rt,
                created=f"{day.isoformat()}T06:00:00Z",
                limit=0.15,
                risk_off=0.05 if is_v3 else None,
                digest=("3" if is_v3 else "2") * 64,
            )
            ev["metadata"]["risk_policy_facts"]["risk_policy_version"] = "3.0" if is_v3 else "2.0"
            if is_v3:
                ev["metadata"]["risk_policy_facts"]["drawdown_warn"] = 0.025
            else:
                ev["metadata"]["risk_policy_facts"].pop("drawdown_risk_off", None)
                ev["metadata"]["risk_policy_facts"].pop("drawdown_warn", None)
            store.project_event(ev)
        else:
            ev = valuation(
                day,
                100000.0 - idx * 50.0,
                notional=10000.0,
                limit=0.15,
                runtime=rt,
                risk_off=0.05 if is_v3 else None,
                warn=0.025 if is_v3 else None,
                version="3.0" if is_v3 else "2.0",
                digest=("3" if is_v3 else "2") * 64,
            )
            if not is_v3:
                ev["metadata"]["risk_policy_facts"].pop("drawdown_risk_off", None)
                ev["metadata"]["risk_policy_facts"].pop("drawdown_warn", None)
            store.project_event(ev)

    def run_check(served, session_day):
        health = pool_policy.pool_health([], {}, served["pool_observations"], policy)

        def fetch(path):
            if path.startswith("/bff/personas?"):
                return {"data": [{"id": "persona-0", "owner_lifecycle_state": "paper_running", "status": "active", "tenant_id": "t"}]}
            if path == "/api/v1/runtime-bindings":
                return {"data": [{"persona_id": "persona-0", "runtime_id": rt, "deployment_stage": "paper", "status": "active"}]}
            if path.startswith("/api/v1/telemetry/"):
                return {"data": served}
            if path.startswith("/bff/management/trade-journeys?"):
                return {"data": {"items": [{"stages": {"trade_decision": {"status": "succeeded", "updated_at": f"{session_day.isoformat()}T06:00:00Z"}}}]}}
            return {"data": {"strategyPool": {"health": health}}}

        return health, daily_check.run(fetch)

    # First 9 trading days on v2.0 (no drawdown_risk_off), next 14 on v3.0 (drawdown_risk_off=0.05).
    for i, d in enumerate(days[:23]):
        emit_day(i, d, is_v3=(i >= 9))

    served_23 = store.get(rt)
    assert served_23["pool_risk_snapshot_retained_days"] == 23
    window_23 = served_23["pool_risk_snapshots"]
    assert len(window_23) == 20
    # Oldest 6 rows in the 20-day window keep drawdown_limit=None (no fabrication).
    for r in window_23[:6]:
        assert r["drawdown_limit"] is None
        assert r["nulls"]["drawdown_limit"] == "policy_drawdown_risk_off_missing"
    for r in window_23[6:]:
        assert r["drawdown_limit"] == 0.05
        assert r["drawdown_pct"] is not None and r["drawdown_pct"] >= 0.0

    health_23, report_23 = run_check(served_23, days[22])
    assert health_23["gross_utilisation"]["status"] == "known"
    assert health_23["idle_day_share"]["status"] == "known"
    assert health_23["drawdown_utilisation"]["status"] == "unknown"
    assert health_23["drawdown_utilisation"]["reason"] == "drawdown_or_drawdown_limit_missing"
    assert report_23["verdict"] == "pending"
    assert report_23["pools"][0]["failures"] == []
    assert report_23["pools"][0]["pending"] == ["pool_health_drawdown_limit_pending:rows=14/20"]

    # After 6 more v3.0 trading days, all 20 window rows have drawdown_limit=0.05 => passed.
    for i, d in enumerate(days[23:29], start=23):
        emit_day(i, d, is_v3=True)

    served_29 = store.get(rt)
    health_29, report_29 = run_check(served_29, days[28])
    assert health_29["drawdown_utilisation"]["status"] == "known"
    assert report_29["verdict"] == "passed"
    assert report_29["pools"][0]["failures"] == []
    assert report_29["pools"][0]["pending"] == []


def test_same_day_flat_risk_policy_error_before_resolved_v3_converges_in_both_orders(tmp_path):
    """Finding 1: 06:30Z RiskPolicyError before 06:00Z resolved v3.0 preserves v3.0 limits and failure."""
    day = date(2026, 12, 7)
    resolved_v3 = _idle_state_snapshot(
        day,
        created=f"{day.isoformat()}T06:00:00Z",
        limit=0.15,
        risk_off=0.05,
        digest="3" * 64,
    )
    resolved_v3["event_id"] = "rss-v3-0600"
    resolved_v3["metadata"]["risk_policy_facts"]["risk_policy_version"] = "3.0"
    resolved_v3["metadata"]["risk_policy_facts"]["drawdown_warn"] = 0.025

    error_late = _idle_state_snapshot(
        day,
        created=f"{day.isoformat()}T06:30:00Z",
        limit=0.15,
        risk_off=None,
        digest="3" * 64,
    )
    error_late["event_id"] = "rss-err-0630"
    error_late["metadata"]["risk_policy_facts"] = {"unavailable_reason": "RiskPolicyError"}

    store_fwd = RuntimeSummaryProjectionStore(path=str(tmp_path / "fwd.json"))
    raw_fwd = store_fwd.project_event(copy.deepcopy(resolved_v3))
    raw_fwd = store_fwd.project_event(copy.deepcopy(error_late))
    (row_fwd,) = store_fwd.get("rt-3252fa75")["pool_risk_snapshots"]

    store_rev = RuntimeSummaryProjectionStore(path=str(tmp_path / "rev.json"))
    raw_rev = store_rev.project_event(copy.deepcopy(error_late))
    raw_rev = store_rev.project_event(copy.deepcopy(resolved_v3))
    (row_rev,) = store_rev.get("rt-3252fa75")["pool_risk_snapshots"]

    for row, raw in ((row_fwd, raw_fwd), (row_rev, raw_rev)):
        assert row["drawdown_limit"] == 0.05
        assert row["drawdown_warn_limit"] == 0.025
        assert row["gross_limit"] == 0.15
        assert row["ladder_state"] == "normal"
        assert row["drawdown_utilisation"] == 0.0
        assert row["policy_ref"]["risk_policy_version"] == "3.0"
        assert row["policy_unavailable"] == {
            "reason": "RiskPolicyError",
            "observed_at": f"{day.isoformat()}T06:30:00Z",
        }
        assert raw[prs.POLICY_KEY]["risk_policy_version"] == "3.0"
        assert raw[prs.POLICY_KEY]["drawdown_risk_off"] == 0.05
        assert raw[prs.POLICY_KEY]["_unavailable"] == {
            "reason": "RiskPolicyError",
            "observed_at": f"{day.isoformat()}T06:30:00Z",
        }

    comparable = lambda r: {k: v for k, v in r.items() if k not in ("previous_digest", "revision")}
    assert comparable(row_fwd) == comparable(row_rev)

    # Replaying either event after convergence is idempotent.
    raw_before = store_rev.project_event({**copy.deepcopy(error_late), "event_id": "rss-err-replay"})
    raw_after = store_rev.project_event({**copy.deepcopy(resolved_v3), "event_id": "rss-v3-replay"})
    assert raw_before[prs.ROWS_KEY] == raw_after[prs.ROWS_KEY]


def test_direct_day_event_overrides_future_backfill_and_keeps_day_policy(tmp_path):
    """Finding 2: direct Dec 4 v2.0 event supersedes Dec 7 v3.0 backfill; later backfills skip it."""
    day_dec4, day_dec7, day_dec8 = date(2026, 12, 4), date(2026, 12, 7), date(2026, 12, 8)
    effective_at = "2026-12-04T00:00:00Z"

    dec7_v3 = _idle_state_snapshot(
        day_dec7,
        created=f"{day_dec7.isoformat()}T06:00:00Z",
        effective_at=effective_at,
        limit=0.15,
        risk_off=0.05,
        digest="3" * 64,
    )
    dec7_v3["event_id"] = "rss-dec7-v3"
    dec7_v3["metadata"]["risk_policy_facts"]["risk_policy_version"] = "3.0"
    dec7_v3["metadata"]["risk_policy_facts"]["drawdown_warn"] = 0.025

    dec4_v2 = _idle_state_snapshot(
        day_dec4,
        created=f"{day_dec4.isoformat()}T06:00:00Z",
        effective_at=effective_at,
        limit=0.15,
        risk_off=None,
        digest="2" * 64,
    )
    dec4_v2["event_id"] = "rss-dec4-v2"
    dec4_v2["metadata"]["risk_policy_facts"]["risk_policy_version"] = "2.0"
    dec4_v2["metadata"]["risk_policy_facts"].pop("drawdown_risk_off", None)
    dec4_v2["metadata"]["risk_policy_facts"].pop("drawdown_warn", None)

    dec8_v3 = _idle_state_snapshot(
        day_dec8,
        created=f"{day_dec8.isoformat()}T06:00:00Z",
        effective_at=effective_at,
        limit=0.15,
        risk_off=0.05,
        digest="3" * 64,
    )
    dec8_v3["event_id"] = "rss-dec8-v3"
    dec8_v3["metadata"]["risk_policy_facts"]["risk_policy_version"] = "3.0"
    dec8_v3["metadata"]["risk_policy_facts"]["drawdown_warn"] = 0.025

    store = RuntimeSummaryProjectionStore(path=str(tmp_path / "bf.json"))
    store.project_event(copy.deepcopy(dec7_v3))
    raw_after_dec4 = store.project_event(copy.deepcopy(dec4_v2))
    by_day = {r["as_of"]: r for r in store.get("rt-3252fa75")["pool_risk_snapshots"]}
    assert by_day[day_dec4.isoformat()]["drawdown_limit"] is None
    assert by_day[day_dec4.isoformat()]["nulls"]["drawdown_limit"] == "policy_drawdown_risk_off_missing"
    assert by_day[day_dec4.isoformat()]["policy_ref"]["risk_policy_version"] == "2.0"
    assert by_day[day_dec7.isoformat()]["drawdown_limit"] == 0.05
    assert raw_after_dec4[prs.POLICY_KEY]["risk_policy_version"] == "3.0"

    # A subsequent Dec 8 v3.0 event must NOT overwrite Dec 4's direct v2.0 row.
    store.project_event(copy.deepcopy(dec8_v3))
    by_day = {r["as_of"]: r for r in store.get("rt-3252fa75")["pool_risk_snapshots"]}
    assert by_day[day_dec4.isoformat()]["drawdown_limit"] is None
    assert by_day[day_dec4.isoformat()]["policy_ref"]["risk_policy_version"] == "2.0"
    assert by_day[day_dec7.isoformat()]["drawdown_limit"] == 0.05
    assert by_day[day_dec8.isoformat()]["drawdown_limit"] == 0.05

    # Same-digest backfill promotion: Dec 7 v3.0 backfill -> Dec 4 06:00Z direct v3.0 -> Dec 4 06:30Z v4.0 succeeds.
    promo = RuntimeSummaryProjectionStore(path=str(tmp_path / "promo.json"))
    promo.project_event(copy.deepcopy(dec7_v3))
    dec4_v3 = copy.deepcopy(dec7_v3)
    dec4_v3["event_id"] = "rss-dec4-v3"
    dec4_v3["created_at"] = f"{day_dec4.isoformat()}T06:00:00Z"
    promo.project_event(dec4_v3)
    dec4_v4 = copy.deepcopy(dec4_v3)
    dec4_v4["event_id"] = "rss-dec4-v4"
    dec4_v4["created_at"] = f"{day_dec4.isoformat()}T06:30:00Z"
    dec4_v4["metadata"]["risk_policy_facts"]["risk_policy_version"] = "4.0"
    dec4_v4["metadata"]["risk_policy_facts"]["risk_policy_digest"] = "4" * 64
    dec4_v4["metadata"]["risk_policy_facts"]["drawdown_risk_off"] = 0.08
    promo.project_event(dec4_v4)
    promo_by_day = {r["as_of"]: r for r in promo.get("rt-3252fa75")["pool_risk_snapshots"]}
    assert promo_by_day[day_dec4.isoformat()]["policy_ref"]["risk_policy_version"] == "4.0"
    assert promo_by_day[day_dec4.isoformat()]["drawdown_limit"] == 0.08
    assert promo_by_day[day_dec7.isoformat()]["policy_ref"]["risk_policy_version"] == "3.0"


def test_same_day_same_digest_advances_observed_at_blocking_delayed_v2(tmp_path):
    """Finding 3: 05:35Z v3.0 -> 06:00Z identical v3.0 -> delayed 05:50Z v2.0 keeps v3.0 at revision 1."""
    day = date(2026, 12, 7)
    v3_0535 = _idle_state_snapshot(
        day,
        created=f"{day.isoformat()}T05:35:00Z",
        limit=0.15,
        risk_off=0.05,
        digest="3" * 64,
    )
    v3_0535["event_id"] = "rss-v3-0535"
    v3_0535["metadata"]["risk_policy_facts"]["risk_policy_version"] = "3.0"
    v3_0535["metadata"]["risk_policy_facts"]["drawdown_warn"] = 0.025

    v3_0600 = copy.deepcopy(v3_0535)
    v3_0600["event_id"] = "rss-v3-0600"
    v3_0600["created_at"] = f"{day.isoformat()}T06:00:00Z"

    v2_0550 = _idle_state_snapshot(
        day,
        created=f"{day.isoformat()}T05:50:00Z",
        limit=0.15,
        risk_off=None,
        digest="2" * 64,
    )
    v2_0550["event_id"] = "rss-v2-0550"
    v2_0550["metadata"]["risk_policy_facts"]["risk_policy_version"] = "2.0"
    v2_0550["metadata"]["risk_policy_facts"].pop("drawdown_risk_off", None)
    v2_0550["metadata"]["risk_policy_facts"].pop("drawdown_warn", None)

    store = make(tmp_path)
    raw_1 = store.project_event(copy.deepcopy(v3_0535))
    raw_2 = store.project_event(copy.deepcopy(v3_0600))
    assert raw_2[prs.ROWS_KEY][0]["_observed_at"] == f"{day.isoformat()}T06:00:00Z"
    assert raw_2[prs.ROWS_KEY][0]["revision"] == 1
    assert "previous_digest" not in raw_2[prs.ROWS_KEY][0]
    assert raw_2[prs.ROWS_KEY][0]["digest"] == raw_1[prs.ROWS_KEY][0]["digest"]

    raw_3 = store.project_event(copy.deepcopy(v2_0550))
    (row,) = store.get("rt-3252fa75")["pool_risk_snapshots"]
    assert row["drawdown_limit"] == 0.05
    assert row["drawdown_warn_limit"] == 0.025
    assert row["ladder_state"] == "normal"
    assert row["policy_ref"]["risk_policy_version"] == "3.0"
    assert row["revision"] == 1
    assert "previous_digest" not in row
    assert raw_3[prs.POLICY_KEY]["risk_policy_version"] == "3.0"
    assert raw_3[prs.POLICY_KEY]["drawdown_risk_off"] == 0.05


def _v2_idle_snapshot(day, *, created, event_id, effective_at=None, cash=100000.0, fill_count=0):
    snap = _idle_state_snapshot(
        day,
        created=created,
        effective_at=effective_at,
        cash=cash,
        fill_count=fill_count,
        limit=0.15,
        risk_off=None,
        digest="2" * 64,
    )
    snap["event_id"] = event_id
    snap["metadata"]["risk_policy_facts"]["risk_policy_version"] = "2.0"
    snap["metadata"]["risk_policy_facts"].pop("drawdown_risk_off", None)
    snap["metadata"]["risk_policy_facts"].pop("drawdown_warn", None)
    return snap


def _v3_idle_snapshot(day, *, created, event_id, effective_at=None, cash=100000.0, fill_count=0):
    snap = _idle_state_snapshot(
        day,
        created=created,
        effective_at=effective_at,
        cash=cash,
        fill_count=fill_count,
        limit=0.15,
        risk_off=0.05,
        digest="3" * 64,
    )
    snap["event_id"] = event_id
    snap["metadata"]["risk_policy_facts"]["risk_policy_version"] = "3.0"
    snap["metadata"]["risk_policy_facts"]["drawdown_warn"] = 0.025
    return snap


def test_same_day_v2_v3_heartbeat_all_permutations_serve_v3(tmp_path):
    """Codex PR #9365 finding 1A: all 6 orders of v2 (05:35Z), v3 (06:00Z), hb (06:30Z) serve v3/0.05."""
    day = date(2026, 12, 7)
    hb = _event("heartbeat", created_at=f"{day.isoformat()}T06:30:00Z")
    hb.update(runtime_id="rt-3252fa75", event_id="hb-dec7-0630")
    events = [
        _v2_idle_snapshot(day, created=f"{day.isoformat()}T05:35:00Z", event_id="rss-dec7-v2-0535"),
        _v3_idle_snapshot(day, created=f"{day.isoformat()}T06:00:00Z", event_id="rss-dec7-v3-0600"),
        hb,
    ]
    for idx, perm in enumerate(itertools.permutations(events)):
        store = RuntimeSummaryProjectionStore(path=str(tmp_path / f"p{idx}.json"))
        for ev in perm:
            raw = store.project_event(copy.deepcopy(ev))
        served = store.get("rt-3252fa75")
        (row,) = served["pool_risk_snapshots"]
        (obs,) = served["pool_observations"]
        label = [e["event_id"] for e in perm]
        assert row["policy_ref"]["risk_policy_version"] == "3.0", label
        assert row["drawdown_limit"] == 0.05, label
        assert row["drawdown_warn_limit"] == 0.025, label
        assert row["ladder_state"] == "normal", label
        assert "policy_unavailable" not in row, label
        assert obs["date"] == day.isoformat() and obs["drawdown_limit"] == 0.05, label
        assert raw[prs.POLICY_KEY]["risk_policy_version"] == "3.0", label
        assert raw[prs.POLICY_KEY]["drawdown_risk_off"] == 0.05, label


@pytest.mark.parametrize("cash_0630,fill_0630", [(100000.0, 0), (99500.0, 1)])
def test_same_day_v2_v3_risk_policy_error_all_permutations_serve_v3(tmp_path, cash_0630, fill_0630):
    """Codex PR #9365 finding 1B: all 6 orders of v2 (05:35Z), v3 (06:00Z), RiskPolicyError (06:30Z)."""
    day = date(2026, 12, 7)
    err = _idle_state_snapshot(
        day,
        created=f"{day.isoformat()}T06:30:00Z",
        cash=cash_0630,
        fill_count=fill_0630,
        limit=0.15,
        risk_off=None,
        digest="3" * 64,
    )
    err["event_id"] = "rss-dec7-err-0630"
    err["metadata"]["risk_policy_facts"] = {"unavailable_reason": "RiskPolicyError"}
    events = [
        _v2_idle_snapshot(day, created=f"{day.isoformat()}T05:35:00Z", event_id="rss-dec7-v2-0535"),
        _v3_idle_snapshot(day, created=f"{day.isoformat()}T06:00:00Z", event_id="rss-dec7-v3-0600"),
        err,
    ]
    for idx, perm in enumerate(itertools.permutations(events)):
        store = RuntimeSummaryProjectionStore(path=str(tmp_path / f"p{idx}.json"))
        for ev in perm:
            raw = store.project_event(copy.deepcopy(ev))
        served = store.get("rt-3252fa75")
        (row,) = served["pool_risk_snapshots"]
        (obs,) = served["pool_observations"]
        label = [e["event_id"] for e in perm]
        assert row["equity"] == cash_0630, label
        assert row["cash"] == cash_0630, label
        assert row["policy_ref"]["risk_policy_version"] == "3.0", label
        assert row["drawdown_limit"] == 0.05, label
        assert row["drawdown_warn_limit"] == 0.025, label
        assert row["ladder_state"] == "normal", label
        assert row["policy_unavailable"] == {
            "reason": "RiskPolicyError",
            "observed_at": f"{day.isoformat()}T06:30:00Z",
        }, label
        assert obs["date"] == day.isoformat() and obs["drawdown_limit"] == 0.05, label
        assert raw[prs.POLICY_KEY]["risk_policy_version"] == "3.0", label
        assert raw[prs.POLICY_KEY]["drawdown_risk_off"] == 0.05, label
        assert raw[prs.POLICY_KEY]["_unavailable"] == {
            "reason": "RiskPolicyError",
            "observed_at": f"{day.isoformat()}T06:30:00Z",
        }, label


@pytest.mark.parametrize("effective_at", [None, "2026-12-04T00:00:00Z"])
def test_cross_day_dec4_v2_dec4_hb_dec7_v3_all_permutations(tmp_path, effective_at):
    """Codex PR #9365 finding 2: all 6 orders keep Dec 4 v2/None and Dec 7 v3/0.05 without borrowing future policy."""
    day_dec4, day_dec7 = date(2026, 12, 4), date(2026, 12, 7)
    hb_dec4 = _event("heartbeat", created_at=f"{day_dec4.isoformat()}T06:30:00Z")
    hb_dec4.update(runtime_id="rt-3252fa75", event_id="hb-dec4-0630")
    events = [
        _v2_idle_snapshot(
            day_dec4,
            created=f"{day_dec4.isoformat()}T06:00:00Z",
            event_id="rss-dec4-v2-0600",
            effective_at=effective_at,
        ),
        hb_dec4,
        _v3_idle_snapshot(
            day_dec7,
            created=f"{day_dec7.isoformat()}T06:00:00Z",
            event_id="rss-dec7-v3-0600",
            effective_at=effective_at,
        ),
    ]
    for idx, perm in enumerate(itertools.permutations(events)):
        store = RuntimeSummaryProjectionStore(path=str(tmp_path / f"p{idx}.json"))
        for ev in perm:
            raw = store.project_event(copy.deepcopy(ev))
        served = store.get("rt-3252fa75")
        by_day = {r["as_of"]: r for r in served["pool_risk_snapshots"]}
        obs_by_day = {o["date"]: o for o in served["pool_observations"]}
        label = [e["event_id"] for e in perm]
        dec4 = by_day[day_dec4.isoformat()]
        dec7 = by_day[day_dec7.isoformat()]
        assert dec4["policy_ref"]["risk_policy_version"] == "2.0", label
        assert dec4["drawdown_limit"] is None, label
        assert dec4["nulls"]["drawdown_limit"] == "policy_drawdown_risk_off_missing", label
        assert "policy_unavailable" not in dec4, label
        assert obs_by_day[day_dec4.isoformat()]["drawdown_limit"] is None, label
        assert dec7["policy_ref"]["risk_policy_version"] == "3.0", label
        assert dec7["drawdown_limit"] == 0.05, label
        assert dec7["drawdown_warn_limit"] == 0.025, label
        assert dec7["ladder_state"] == "normal", label
        assert "policy_unavailable" not in dec7, label
        assert obs_by_day[day_dec7.isoformat()]["drawdown_limit"] == 0.05, label
        assert raw[prs.POLICY_KEY]["risk_policy_version"] == "3.0", label
        assert raw[prs.POLICY_KEY]["drawdown_risk_off"] == 0.05, label


def test_historical_heartbeat_never_borrows_future_policy(tmp_path):
    """Dec 4 heartbeat after Dec 7 v3 does not borrow v3; with Dec 3 v2 it carries Dec 3 v2."""
    day_dec3, day_dec4, day_dec7 = date(2026, 12, 3), date(2026, 12, 4), date(2026, 12, 7)
    hb_dec4 = _event("heartbeat", created_at=f"{day_dec4.isoformat()}T06:30:00Z")
    hb_dec4.update(runtime_id="rt-3252fa75", event_id="hb-dec4-0630")
    dec7_v3 = _v3_idle_snapshot(day_dec7, created=f"{day_dec7.isoformat()}T06:00:00Z", event_id="rss-dec7-v3")

    # No Dec 4 or prior policy: Dec 4 heartbeat stays unresolved with no borrowed future v3.
    solo = RuntimeSummaryProjectionStore(path=str(tmp_path / "solo.json"))
    solo.project_event(copy.deepcopy(dec7_v3))
    solo.project_event(copy.deepcopy(hb_dec4))
    solo_served = solo.get("rt-3252fa75")
    solo_by_day = {r["as_of"]: r for r in solo_served["pool_risk_snapshots"]}
    solo_obs = {o["date"]: o for o in solo_served["pool_observations"]}
    assert solo_by_day[day_dec4.isoformat()]["drawdown_limit"] is None
    assert solo_by_day[day_dec4.isoformat()]["policy_ref"] == {"unavailable_reason": "risk_policy_facts_missing"}
    assert solo_obs[day_dec4.isoformat()]["drawdown_limit"] is None
    assert solo_by_day[day_dec7.isoformat()]["drawdown_limit"] == 0.05
    assert solo_obs[day_dec7.isoformat()]["drawdown_limit"] == 0.05

    # With Dec 3 v2 present: Dec 3 v2 -> Dec 7 v3 -> Dec 4 hb matches chronological Dec 3 v2 -> Dec 4 hb -> Dec 7 v3.
    dec3_v2 = _v2_idle_snapshot(day_dec3, created=f"{day_dec3.isoformat()}T06:00:00Z", event_id="rss-dec3-v2")
    chrono = RuntimeSummaryProjectionStore(path=str(tmp_path / "chrono.json"))
    for ev in (dec3_v2, hb_dec4, dec7_v3):
        chrono.project_event(copy.deepcopy(ev))
    late_hb = RuntimeSummaryProjectionStore(path=str(tmp_path / "late_hb.json"))
    for ev in (dec3_v2, dec7_v3, hb_dec4):
        late_hb.project_event(copy.deepcopy(ev))

    for store in (chrono, late_hb):
        served = store.get("rt-3252fa75")
        by_day = {r["as_of"]: r for r in served["pool_risk_snapshots"]}
        obs_by_day = {o["date"]: o for o in served["pool_observations"]}
        assert by_day[day_dec3.isoformat()]["policy_ref"]["risk_policy_version"] == "2.0"
        assert by_day[day_dec3.isoformat()]["drawdown_limit"] is None
        assert by_day[day_dec4.isoformat()]["policy_ref"]["risk_policy_version"] == "2.0"
        assert by_day[day_dec4.isoformat()]["drawdown_limit"] is None
        assert obs_by_day[day_dec4.isoformat()]["drawdown_limit"] is None
        assert by_day[day_dec7.isoformat()]["policy_ref"]["risk_policy_version"] == "3.0"
        assert by_day[day_dec7.isoformat()]["drawdown_limit"] == 0.05
        assert obs_by_day[day_dec7.isoformat()]["drawdown_limit"] == 0.05


def _trading_days_nov27_dec24() -> list[date]:
    days: list[date] = []
    cursor = date(2026, 11, 27)
    while cursor <= date(2026, 12, 24):
        if prs.is_trading_day(cursor, set()):
            days.append(cursor)
        cursor += timedelta(days=1)
    assert len(days) == 20
    return days


def _eval_served_verdict(served: dict, session_day: date):
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    spec = importlib.util.spec_from_file_location(
        "pool_risk_snapshot_day_eval",
        Path(__file__).resolve().parents[2] / "acceptance" / "pool_risk_snapshot_day.py",
    )
    daily_check = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(daily_check)
    health = pool_policy.pool_health([], {}, served["pool_observations"], policy)
    by_day = {r["as_of"]: r for r in served["pool_risk_snapshots"]}
    verdict = daily_check.judge_persona(
        "persona-0",
        by_day,
        served["pool_risk_snapshot_retained_days"],
        health,
        session_day,
        ladder_history=served.get("pool_drawdown_ladder_history"),
    )
    return health, verdict


@pytest.mark.parametrize("err_time", ["01:00:00Z", "06:00:00Z", "06:45:00Z"])
def test_carried_limit_invalidated_by_explicit_failure_in_both_orders_and_verdict(tmp_path, err_time):
    """Codex PR #9365 R3 finding 1: explicit same-day failure invalidates carried limits in both orders."""
    days = _trading_days_nov27_dec24()
    prior_days, dec24 = days[:-1], days[-1]
    err = _v3_idle_snapshot(dec24, created=f"{dec24.isoformat()}T{err_time}", event_id="rss-dec24-err")
    err["metadata"]["risk_policy_facts"] = {"unavailable_reason": "RiskPolicyError"}
    hb = _event("heartbeat", created_at=f"{dec24.isoformat()}T06:30:00Z")
    hb.update(runtime_id="rt-3252fa75", event_id="hb-dec24-0630")

    for label, tail in (("err_then_hb", [err, hb]), ("hb_then_err", [hb, err])):
        store = RuntimeSummaryProjectionStore(path=str(tmp_path / f"{label}.json"))
        for d in prior_days:
            store.project_event(
                _v3_idle_snapshot(d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"rss-{d}")
            )
        for ev in tail:
            store.project_event(copy.deepcopy(ev))
        served = store.get("rt-3252fa75")
        assert prs.POLICY_HISTORY_KEY not in served
        row = served["pool_risk_snapshots"][-1]
        obs = served["pool_observations"][-1]
        assert row["as_of"] == dec24.isoformat(), label
        assert row["drawdown_limit"] is None and row["gross_limit"] is None, label
        assert row["policy_ref"] == {"unavailable_reason": "RiskPolicyError"}, label
        assert "policy_unavailable" not in row, label
        assert obs["date"] == dec24.isoformat() and obs["drawdown_limit"] is None, label
        health, verdict = _eval_served_verdict(served, dec24)
        assert health["drawdown_utilisation"]["status"] == "unknown", label
        assert verdict["status"] == "failed", (label, verdict)


@pytest.mark.parametrize("res_time", ["01:00:00Z", "06:00:00Z"])
def test_same_day_actual_resolution_preserved_with_failure_and_heartbeat_verdict_passed(tmp_path, res_time):
    """Codex PR #9365 R3 finding 1 contrast: actual same-day v3 resolution survives failure+hb in all 6 orders."""
    days = _trading_days_nov27_dec24()
    prior_days, dec24 = days[:-1], days[-1]
    res = _v3_idle_snapshot(dec24, created=f"{dec24.isoformat()}T{res_time}", event_id="rss-dec24-v3")
    err = _v3_idle_snapshot(dec24, created=f"{dec24.isoformat()}T06:45:00Z", event_id="rss-dec24-err")
    err["metadata"]["risk_policy_facts"] = {"unavailable_reason": "RiskPolicyError"}
    hb = _event("heartbeat", created_at=f"{dec24.isoformat()}T06:30:00Z")
    hb.update(runtime_id="rt-3252fa75", event_id="hb-dec24-0630")

    for idx, perm in enumerate(itertools.permutations([res, err, hb])):
        store = RuntimeSummaryProjectionStore(path=str(tmp_path / f"p{idx}.json"))
        for d in prior_days:
            store.project_event(
                _v3_idle_snapshot(d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"rss-{d}")
            )
        for ev in perm:
            store.project_event(copy.deepcopy(ev))
        served = store.get("rt-3252fa75")
        row = served["pool_risk_snapshots"][-1]
        obs = served["pool_observations"][-1]
        label = [e["event_id"] for e in perm]
        assert row["drawdown_limit"] == 0.05, label
        assert row["policy_unavailable"] == {
            "reason": "RiskPolicyError",
            "observed_at": f"{dec24.isoformat()}T06:45:00Z",
        }, label
        assert obs["date"] == dec24.isoformat() and obs["drawdown_limit"] == 0.05, label
        health, verdict = _eval_served_verdict(served, dec24)
        assert health["drawdown_utilisation"]["status"] == "known", label
        assert health["drawdown_utilisation"]["value"] == 0.0, label
        assert verdict["status"] == "passed", (label, verdict)


def test_delayed_dec7_v3_reconciles_carried_dec8_heartbeat_to_pending_14_of_20(tmp_path):
    """Codex PR #9365 R3 finding 2A: delayed Dec 7 v3 reconciles Dec 8 heartbeat to v3/0.05 (pending 14/20)."""
    days = _trading_days_nov27_dec24()
    v2_days = days[:6]
    dec7, dec8, rest = days[6], days[7], days[8:]
    ev_v2 = [_v2_idle_snapshot(d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"rss-{d}") for d in v2_days]
    ev_dec7 = _v3_idle_snapshot(dec7, created=f"{dec7.isoformat()}T06:00:00Z", event_id="rss-dec7-v3")
    ev_dec8_hb = _event("heartbeat", created_at=f"{dec8.isoformat()}T06:30:00Z")
    ev_dec8_hb.update(runtime_id="rt-3252fa75", event_id="hb-dec8-0630")
    ev_rest = [_v3_idle_snapshot(d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"rss-{d}") for d in rest]

    orders = {
        "chrono": [*ev_v2, ev_dec7, ev_dec8_hb, *ev_rest],
        "hb_before_dec7": [*ev_v2, ev_dec8_hb, ev_dec7, *ev_rest],
        "dec7_last": [*ev_v2, ev_dec8_hb, *ev_rest, ev_dec7],
    }
    baseline_obs = None
    for name, stream in orders.items():
        store = RuntimeSummaryProjectionStore(path=str(tmp_path / f"{name}.json"))
        for ev in stream:
            store.project_event(copy.deepcopy(ev))
        # Replay idempotence on the delayed Dec 7 snapshot.
        raw_before = store.project_event({**copy.deepcopy(ev_dec7), "event_id": f"{ev_dec7['event_id']}-replay"})
        raw_after = store.project_event({**copy.deepcopy(ev_dec8_hb), "event_id": f"{ev_dec8_hb['event_id']}-replay"})
        assert raw_before[prs.ROWS_KEY] == raw_after[prs.ROWS_KEY], name

        served = store.get("rt-3252fa75")
        by_day = {r["as_of"]: r for r in served["pool_risk_snapshots"]}
        obs_by_day = {o["date"]: o for o in served["pool_observations"]}
        assert by_day[dec7.isoformat()]["policy_ref"]["risk_policy_version"] == "3.0", name
        assert by_day[dec7.isoformat()]["drawdown_limit"] == 0.05, name
        assert by_day[dec8.isoformat()]["policy_ref"]["risk_policy_version"] == "3.0", name
        assert by_day[dec8.isoformat()]["drawdown_limit"] == 0.05, name
        assert obs_by_day[dec8.isoformat()]["drawdown_limit"] == 0.05, name
        if baseline_obs is None:
            baseline_obs = [
                (o["date"], o["drawdown"], o["drawdown_limit"], o["gross_limit"]) for o in served["pool_observations"]
            ]
        else:
            assert [
                (o["date"], o["drawdown"], o["drawdown_limit"], o["gross_limit"]) for o in served["pool_observations"]
            ] == baseline_obs, name
        health, verdict = _eval_served_verdict(served, days[-1])
        assert health["gross_utilisation"]["status"] == "known", name
        assert health["drawdown_utilisation"]["status"] == "unknown", name
        assert verdict["status"] == "pending", (name, verdict)
        assert verdict["pending"] == ["pool_health_drawdown_limit_pending:rows=14/20"], (name, verdict)
        assert verdict["failures"] == [], (name, verdict)


def test_pre_close_dec7_v3_preserved_across_dec8_v3_and_bounded_history(tmp_path):
    """Codex PR #9365 R3 finding 2B: pre-close Dec 7 v3 survives Dec 8 v3 and history stays bounded."""
    days = _trading_days_nov27_dec24()
    v2_days = days[:6]
    dec7, dec8, rest = days[6], days[7], days[8:]
    ev_v2 = [_v2_idle_snapshot(d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"rss-{d}") for d in v2_days]
    dec7_pre = _v3_idle_snapshot(dec7, created=f"{dec7.isoformat()}T01:00:00Z", event_id="rss-dec7-0100")
    dec7_hb = _event("heartbeat", created_at=f"{dec7.isoformat()}T06:30:00Z")
    dec7_hb.update(runtime_id="rt-3252fa75", event_id="hb-dec7-0630")
    ev_dec8 = _v3_idle_snapshot(dec8, created=f"{dec8.isoformat()}T06:00:00Z", event_id="rss-dec8-v3")
    ev_rest = [_v3_idle_snapshot(d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"rss-{d}") for d in rest]

    orders = {
        "dec7_then_dec8_then_hb": [*ev_v2, dec7_pre, ev_dec8, dec7_hb, *ev_rest],
        "dec8_then_hb_then_delayed_dec7": [*ev_v2, ev_dec8, dec7_hb, dec7_pre, *ev_rest],
    }
    for name, stream in orders.items():
        store = RuntimeSummaryProjectionStore(path=str(tmp_path / f"{name}.json"))
        for ev in stream:
            store.project_event(copy.deepcopy(ev))
        served = store.get("rt-3252fa75")
        assert prs.POLICY_HISTORY_KEY not in served
        by_day = {r["as_of"]: r for r in served["pool_risk_snapshots"]}
        obs_by_day = {o["date"]: o for o in served["pool_observations"]}
        assert by_day[dec7.isoformat()]["policy_ref"]["risk_policy_version"] == "3.0", name
        assert by_day[dec7.isoformat()]["drawdown_limit"] == 0.05, name
        assert obs_by_day[dec7.isoformat()]["drawdown_limit"] == 0.05, name
        health, verdict = _eval_served_verdict(served, days[-1])
        assert health["gross_utilisation"]["status"] == "known", name
        assert health["drawdown_utilisation"]["status"] == "unknown", name
        assert verdict["status"] == "pending", (name, verdict)
        assert verdict["pending"] == ["pool_health_drawdown_limit_pending:rows=14/20"], (name, verdict)
        assert verdict["failures"] == [], (name, verdict)

    # Bounded history cap and unreferenced-policy GC, plus rollover reset when POLICY_KEY is cleared.
    current: dict = {}
    start = date(2025, 1, 1)
    for i in range(410):
        d = start + timedelta(days=i)
        prs._store_policy(
            current,
            {
                "risk_policy_id": "p",
                "risk_policy_version": str(i),
                "risk_policy_digest": f"{i:064x}",
                "gross_limit": 0.15,
                "drawdown_risk_off": 0.05,
            },
            "runtime_state_snapshot",
            f"{d.isoformat()}T06:00:00Z",
        )
    history = current[prs.POLICY_HISTORY_KEY]
    assert len(history["days"]) == prs.RETENTION_TRADING_DAYS
    assert len(history["policies"]) == prs.RETENTION_TRADING_DAYS
    assert sorted(history["days"])[0] == (start + timedelta(days=10)).isoformat()

    current.pop(prs.POLICY_KEY, None)
    prs._reset_stale_policy_meta_if_cleared(current)
    assert prs.POLICY_RESOLVED_DAY_KEY not in current
    assert prs.POLICY_RESOLVED_AT_KEY not in current
    assert prs.POLICY_HISTORY_KEY not in current


def test_historical_gap_after_known_v2_boundary_never_fabricates_future_v3(tmp_path):
    """Codex PR #9365 R3 finding 3: Dec 4 gap after Dec 3 v2 never inherits future Dec 7 v3."""
    days = _trading_days_nov27_dec24()
    v2_to_dec3 = days[:5]
    dec4 = days[5]
    v3_days = days[6:]
    eff = "2026-12-03T00:00:00Z"
    ev_v2 = [
        _v2_idle_snapshot(d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"rss-{d}", effective_at=eff)
        for d in v2_to_dec3
    ]
    ev_v3 = [
        _v3_idle_snapshot(d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"rss-{d}", effective_at=eff)
        for d in v3_days
    ]
    hb_dec4 = _event("heartbeat", created_at=f"{dec4.isoformat()}T06:30:00Z")
    hb_dec4.update(runtime_id="rt-3252fa75", event_id="hb-dec4-0630")

    orders = {
        "chrono_gap": [*ev_v2, *ev_v3],
        "reversed_gap": [*ev_v3, *ev_v2],
        "with_dec4_hb": [*ev_v2, hb_dec4, *ev_v3],
    }
    for name, stream in orders.items():
        store = RuntimeSummaryProjectionStore(path=str(tmp_path / f"{name}.json"))
        for ev in stream:
            store.project_event(copy.deepcopy(ev))
        served = store.get("rt-3252fa75")
        by_day = {r["as_of"]: r for r in served["pool_risk_snapshots"]}
        obs_by_day = {o["date"]: o for o in served["pool_observations"]}
        assert by_day[dec4.isoformat()]["policy_ref"]["risk_policy_version"] == "2.0", name
        assert by_day[dec4.isoformat()]["drawdown_limit"] is None, name
        assert by_day[dec4.isoformat()]["nulls"]["drawdown_limit"] == "policy_drawdown_risk_off_missing", name
        assert obs_by_day[dec4.isoformat()]["drawdown_limit"] is None, name
        assert obs_by_day[v3_days[0].isoformat()]["drawdown_limit"] == 0.05, name
        health, verdict = _eval_served_verdict(served, days[-1])
        assert health["gross_utilisation"]["status"] == "known", name
        assert health["drawdown_utilisation"]["status"] == "unknown", name
        assert verdict["status"] == "pending", (name, verdict)
        assert verdict["pending"] == ["pool_health_drawdown_limit_pending:rows=14/20"], (name, verdict)
        assert verdict["failures"] == [], (name, verdict)


def _flat_binding_heartbeat(day, *, created, event_id, binding="rtb-paper-002", effective_at=None,
                            cash=100000.0, fill_count=0, risk_policy_facts=None):
    hb = _event("heartbeat", created_at=created)
    hb.update(runtime_id="rt-3252fa75", binding_id=binding, event_id=event_id)
    clock = [int(part) for part in created[11:19].split(":")]
    revision = fill_count * 10**11 + day.toordinal() * 100000 + clock[0] * 3600 + clock[1] * 60 + clock[2]
    hb["metadata"] = {
        **(hb.get("metadata") or {}),
        "account_facts": {
            "initial_cash": cash, "cash": cash, "fill_count": fill_count, "ledger_revision": revision,
            "realized_pnl": 0.0, "total_costs": 0.0, "positions": [],
            "binding_lineage": [binding], "turnover_by_session": {}, "unavailable_reason": None,
        },
    }
    if effective_at is not None:
        hb["metadata"]["runtime_binding_effective_at"] = effective_at
    if risk_policy_facts is not None:
        hb["metadata"]["risk_policy_facts"] = risk_policy_facts
    else:
        hb["metadata"].pop("risk_policy_facts", None)
    return hb


def _reopen_stripped_summary(
    store: RuntimeSummaryProjectionStore,
    target_path: Path,
    *,
    row_keys: tuple[str, ...],
    summary_keys: tuple[str, ...] = (),
) -> RuntimeSummaryProjectionStore:
    payload = copy.deepcopy(store._summaries)
    for summary in payload.values():
        if not isinstance(summary, dict):
            continue
        for key in (*summary_keys, prs.ACCOUNT_DAYS_KEY):  # a stored-before summary has no day records
            summary.pop(key, None)
        for row in summary.get(prs.ROWS_KEY) or []:
            for key in row_keys:
                row.pop(key, None)
    target_path.write_text(json.dumps(payload), encoding="utf-8")
    return RuntimeSummaryProjectionStore(path=str(target_path))


def test_binding_switch_preserves_history_and_refuses_cross_binding_policy_carryover(tmp_path):
    """Codex PR #9365 R4 finding 1: preserve history across rollover, never carry limits across bindings."""
    days = _trading_days_nov27_dec24()
    prior_days, dec24 = days[:-1], days[-1]
    eff_at = f"{dec24.isoformat()}T01:00:00Z"

    for mode in ("with_binding_meta", "legacy_rows_without_binding_meta"):
        store_path = tmp_path / f"{mode}.json"
        store = RuntimeSummaryProjectionStore(path=str(store_path))
        for d in prior_days:
            store.project_event(
                _v3_idle_snapshot(d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"rss-{d}")
            )
        if mode == "legacy_rows_without_binding_meta":
            store = _reopen_stripped_summary(
                store,
                tmp_path / f"{mode}_reopened.json",
                row_keys=("_runtime_binding_id",),
            )
            loaded = next(iter(store._summaries.values()))
            assert all("_runtime_binding_id" not in r for r in loaded[prs.ROWS_KEY]), mode

        hb_new = _flat_binding_heartbeat(
            dec24,
            created=f"{dec24.isoformat()}T06:00:00Z",
            event_id="hb-rtb2-0600",
            binding="rtb-paper-002",
            effective_at=eff_at,
        )
        store.project_event(hb_new)
        served = store.get("rt-3252fa75")
        rows = served["pool_risk_snapshots"]
        assert len(rows) == 20, mode
        for r in rows:
            assert not any(k.startswith("_") for k in r), (mode, r.keys())
        for r in rows[:-1]:
            assert r["drawdown_limit"] == 0.05, (mode, r["as_of"])
        dec24_row = rows[-1]
        assert dec24_row["as_of"] == dec24.isoformat(), mode
        assert dec24_row["drawdown_limit"] is None, mode
        assert dec24_row["gross_limit"] is None, mode
        assert dec24_row["policy_ref"] == {"unavailable_reason": "risk_policy_facts_missing"}, mode
        assert served["pool_observations"][-1]["date"] == dec24.isoformat(), mode
        assert served["pool_observations"][-1]["drawdown_limit"] is None, mode
        health, verdict = _eval_served_verdict(served, dec24)
        assert health["drawdown_utilisation"]["status"] == "unknown", mode
        assert verdict["status"] == "failed", (mode, verdict)

        # (a) Explicit RiskPolicyError on rtb-paper-002 keeps Dec 24 null/unknown/failed.
        err_new = _flat_binding_heartbeat(
            dec24,
            created=f"{dec24.isoformat()}T06:15:00Z",
            event_id="hb-rtb2-err-0615",
            binding="rtb-paper-002",
            effective_at=eff_at,
            risk_policy_facts={"unavailable_reason": "RiskPolicyError"},
        )
        store.project_event(err_new)
        served_err = store.get("rt-3252fa75")
        assert served_err["pool_risk_snapshots"][-1]["drawdown_limit"] is None, mode
        assert served_err["pool_risk_snapshots"][-1]["policy_ref"] == {"unavailable_reason": "RiskPolicyError"}, mode
        health_err, verdict_err = _eval_served_verdict(served_err, dec24)
        assert health_err["drawdown_utilisation"]["status"] == "unknown", mode
        assert verdict_err["status"] == "failed", (mode, verdict_err)

        # (b) Resolved rtb-paper-002 snapshot (0.04) updates only Dec 24; 19 prior rows stay 0.05.
        res_new = _idle_state_snapshot(
            dec24,
            binding="rtb-paper-002",
            created=f"{dec24.isoformat()}T06:30:00Z",
            effective_at=eff_at,
            limit=0.15,
            risk_off=0.04,
            digest="4" * 64,
        )
        res_new["event_id"] = "rss-rtb2-v4-0630"
        res_new["metadata"]["risk_policy_facts"]["risk_policy_version"] = "4.0"
        res_new["metadata"]["risk_policy_facts"]["drawdown_warn"] = 0.02
        store.project_event(res_new)
        served_res = store.get("rt-3252fa75")
        rows_res = served_res["pool_risk_snapshots"]
        assert all(r["drawdown_limit"] == 0.05 for r in rows_res[:-1]), mode
        assert rows_res[-1]["drawdown_limit"] == 0.04, mode
        assert rows_res[-1]["policy_ref"]["risk_policy_version"] == "4.0", mode
        assert served_res["pool_observations"][-1]["drawdown_limit"] == 0.04, mode
        health_res, verdict_res = _eval_served_verdict(served_res, dec24)
        assert health_res["drawdown_utilisation"]["status"] == "known", mode
        assert verdict_res["status"] == "passed", (mode, verdict_res)


@pytest.mark.parametrize("err_time", ["01:00:00Z", "06:45:00Z"])
def test_legacy_summary_missing_policy_direct_refuses_explicit_failure_like_head(tmp_path, err_time):
    """Codex PR #9365 R4 finding 2: legacy rows missing _policy_direct must not be treated as direct reads."""
    days = _trading_days_nov27_dec24()
    prior_days, dec24 = days[:-1], days[-1]
    hb = _event("heartbeat", created_at=f"{dec24.isoformat()}T06:30:00Z")
    hb.update(runtime_id="rt-3252fa75", event_id="hb-dec24-0630")
    err = _v3_idle_snapshot(dec24, created=f"{dec24.isoformat()}T{err_time}", event_id="rss-dec24-err")
    err["metadata"]["risk_policy_facts"] = {"unavailable_reason": "RiskPolicyError"}

    # Full-head replay baseline.
    head_store = RuntimeSummaryProjectionStore(path=str(tmp_path / "head.json"))
    for d in prior_days:
        head_store.project_event(_v3_idle_snapshot(d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"rss-{d}"))
    head_store.project_event(copy.deepcopy(hb))
    raw_head = head_store.project_event(copy.deepcopy(err))
    served_head = head_store.get("rt-3252fa75")

    # Simulated frozen-base persisted summary reopened by this head.
    legacy_path = tmp_path / "legacy.json"
    legacy_store = RuntimeSummaryProjectionStore(path=str(legacy_path))
    for d in prior_days:
        legacy_store.project_event(_v3_idle_snapshot(d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"rss-{d}"))
    legacy_store.project_event(copy.deepcopy(hb))
    legacy_row_keys = (
        "_policy_direct", "_policy_observed_at", "_policy_absent",
        "_observed_at", "_runtime_binding_id", "_account_fill_count", "_account_revision",
    )
    legacy_summary_keys = (prs.POLICY_RESOLVED_AT_KEY, prs.POLICY_HISTORY_KEY)
    reopened = _reopen_stripped_summary(
        legacy_store,
        tmp_path / "legacy_reopened.json",
        row_keys=legacy_row_keys,
        summary_keys=legacy_summary_keys,
    )
    loaded_legacy = next(iter(reopened._summaries.values()))
    assert prs.POLICY_RESOLVED_AT_KEY not in loaded_legacy
    assert prs.POLICY_HISTORY_KEY not in loaded_legacy
    loaded_legacy_1224 = next(r for r in loaded_legacy[prs.ROWS_KEY] if r["as_of"] == dec24.isoformat())
    assert "_policy_direct" not in loaded_legacy_1224
    assert "_policy_observed_at" not in loaded_legacy_1224
    raw_legacy = reopened.project_event(copy.deepcopy(err))
    served_legacy = reopened.get("rt-3252fa75")

    for label, raw, served in (("head", raw_head, served_head), ("legacy", raw_legacy, served_legacy)):
        row = served["pool_risk_snapshots"][-1]
        obs = served["pool_observations"][-1]
        raw_1224 = next(r for r in raw[prs.ROWS_KEY] if r["as_of"] == dec24.isoformat())
        assert row["drawdown_limit"] is None, label
        assert row["policy_ref"] == {"unavailable_reason": "RiskPolicyError"}, label
        assert "policy_unavailable" not in row, label
        assert "_policy_observed_at" not in raw_1224, label
        assert obs["drawdown_limit"] is None, label
        health, verdict = _eval_served_verdict(served, dec24)
        assert health["drawdown_utilisation"]["status"] == "unknown", label
        assert verdict["status"] == "failed", (label, verdict)

    # Positive legacy contrast: actual Dec 24 resolution on frozen base (POLICY_RESOLVED_DAY_KEY == dec24).
    if err_time == "06:45:00Z":
        pos_path = tmp_path / "legacy_pos.json"
        pos_store = RuntimeSummaryProjectionStore(path=str(pos_path))
        for d in days:
            pos_store.project_event(_v3_idle_snapshot(d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"rss-{d}"))
        pos_reopened = _reopen_stripped_summary(
            pos_store,
            tmp_path / "legacy_pos_reopened.json",
            row_keys=legacy_row_keys,
            summary_keys=legacy_summary_keys,
        )
        loaded_pos = next(iter(pos_reopened._summaries.values()))
        assert prs.POLICY_RESOLVED_AT_KEY not in loaded_pos
        assert prs.POLICY_HISTORY_KEY not in loaded_pos
        loaded_pos_1224 = next(r for r in loaded_pos[prs.ROWS_KEY] if r["as_of"] == dec24.isoformat())
        assert "_policy_direct" not in loaded_pos_1224
        assert "_policy_observed_at" not in loaded_pos_1224
        raw_pos = pos_reopened.project_event(copy.deepcopy(err))
        served_pos = pos_reopened.get("rt-3252fa75")
        raw_pos_1224 = next(r for r in raw_pos[prs.ROWS_KEY] if r["as_of"] == dec24.isoformat())
        pos_row = served_pos["pool_risk_snapshots"][-1]
        assert pos_row["drawdown_limit"] == 0.05
        assert pos_row["policy_unavailable"] == {
            "reason": "RiskPolicyError",
            "observed_at": f"{dec24.isoformat()}T06:45:00Z",
        }
        assert raw_pos_1224.get("_policy_observed_at") is None
        assert served_pos["pool_observations"][-1]["drawdown_limit"] == 0.05
        pos_health, pos_verdict = _eval_served_verdict(served_pos, dec24)
        assert pos_health["drawdown_utilisation"]["status"] == "known"
        assert pos_verdict["status"] == "passed", pos_verdict


def test_rank2_owner_valuation_and_same_day_policy_merge_converge_in_both_orders(tmp_path):
    """Codex PR #9365 R4 finding 3: separate valuation rank priority from same-day policy merge."""
    days = _trading_days_nov27_dec24()
    prior_days, dec24 = days[:-1], days[-1]

    def _run_pair(name, ev_a, ev_b):
        results = []
        for order_name, tail in (("fwd", (ev_a, ev_b)), ("rev", (ev_b, ev_a))):
            store = RuntimeSummaryProjectionStore(path=str(tmp_path / f"{name}_{order_name}.json"))
            for d in prior_days:
                store.project_event(
                    _v3_idle_snapshot(d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"rss-{d}")
                )
            for ev in tail:
                store.project_event(copy.deepcopy(ev))
            results.append((order_name, store.get("rt-3252fa75")))
        return results

    def _pnl_err():
        ev = valuation(
            dec24, 101000.0, runtime="rt-3252fa75", binding="rtb-paper-001",
            created=f"{dec24.isoformat()}T06:45:00Z",
        )
        ev["event_id"] = "pnl-dec24-err-0645"
        ev["metadata"]["risk_policy_facts"] = {"unavailable_reason": "RiskPolicyError"}
        return ev

    comparable = lambda r: {k: v for k, v in r.items() if k not in ("previous_digest", "revision")}

    # Case A (06:00Z v3 rss + 06:45Z pnl RiskPolicyError) & Case B (01:00Z pre-close v3 rss + 06:45Z pnl err).
    for case_name, rss_time in (("post_close", "06:00:00Z"), ("pre_close", "01:00:00Z")):
        rss_v3 = _v3_idle_snapshot(dec24, created=f"{dec24.isoformat()}T{rss_time}", event_id=f"rss-{case_name}")
        pair = _run_pair(case_name, rss_v3, _pnl_err())
        for order_name, served in pair:
            row = served["pool_risk_snapshots"][-1]
            obs = served["pool_observations"][-1]
            assert row["as_of"] == dec24.isoformat(), (case_name, order_name)
            assert row["equity"] == 101000.0, (case_name, order_name)
            assert row["equity_basis"] == "owner_valuation", (case_name, order_name)
            assert row["drawdown_limit"] == 0.05, (case_name, order_name)
            assert row["policy_unavailable"] == {
                "reason": "RiskPolicyError",
                "observed_at": f"{dec24.isoformat()}T06:45:00Z",
            }, (case_name, order_name)
            assert obs["drawdown_limit"] == 0.05, (case_name, order_name)
            health, verdict = _eval_served_verdict(served, dec24)
            assert health["drawdown_utilisation"]["status"] == "known", (case_name, order_name)
            assert verdict["status"] == "passed", (case_name, order_name, verdict)
        assert comparable(pair[0][1]["pool_risk_snapshots"][-1]) == comparable(
            pair[1][1]["pool_risk_snapshots"][-1]
        ), case_name

    # Case C: 06:00Z v2 pnl_snapshot (drawdown_limit=None) + 06:30Z v3 runtime_state_snapshot (0.05).
    pnl_v2 = valuation(
        dec24, 101000.0, runtime="rt-3252fa75", binding="rtb-paper-001",
        created=f"{dec24.isoformat()}T06:00:00Z", risk_off=None, version="2.0", digest="2" * 64,
    )
    pnl_v2["event_id"] = "pnl-dec24-v2-0600"
    pnl_v2["metadata"]["risk_policy_facts"].pop("drawdown_risk_off", None)
    rss_v3_late = _v3_idle_snapshot(dec24, created=f"{dec24.isoformat()}T06:30:00Z", event_id="rss-dec24-v3-0630")
    pair_c = _run_pair("v2_pnl_v3_rss", pnl_v2, rss_v3_late)
    for order_name, served in pair_c:
        row = served["pool_risk_snapshots"][-1]
        assert row["equity"] == 101000.0, order_name
        assert row["equity_basis"] == "owner_valuation", order_name
        assert row["policy_ref"]["risk_policy_version"] == "3.0", order_name
        assert row["drawdown_limit"] == 0.05, order_name
        assert served["pool_observations"][-1]["drawdown_limit"] == 0.05, order_name
        health, verdict = _eval_served_verdict(served, dec24)
        assert health["drawdown_utilisation"]["status"] == "known", order_name
        assert verdict["status"] == "passed", (order_name, verdict)
    assert comparable(pair_c[0][1]["pool_risk_snapshots"][-1]) == comparable(
        pair_c[1][1]["pool_risk_snapshots"][-1]
    )

    # Case D (fail-closed): 19 prior days + only 06:45Z pnl_snapshot with RiskPolicyError.
    solo = RuntimeSummaryProjectionStore(path=str(tmp_path / "solo_pnl_err.json"))
    for d in prior_days:
        solo.project_event(_v3_idle_snapshot(d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"rss-{d}"))
    solo.project_event(_pnl_err())
    served_solo = solo.get("rt-3252fa75")
    assert served_solo["pool_risk_snapshots"][-1]["drawdown_limit"] is None
    assert served_solo["pool_risk_snapshots"][-1]["policy_ref"] == {"unavailable_reason": "RiskPolicyError"}
    assert served_solo["pool_observations"][-1]["drawdown_limit"] is None
    health_solo, verdict_solo = _eval_served_verdict(served_solo, dec24)
    assert health_solo["drawdown_utilisation"]["status"] == "unknown"
    assert verdict_solo["status"] == "failed", verdict_solo


def test_same_day_legacy_rollover_refuses_retired_policy_and_preserves_history(tmp_path):
    """Codex PR #9365 R5 finding 1: same-day legacy rollover never leaks retired binding policy."""
    days = _trading_days_nov27_dec24()
    prior_days, dec24 = days[:-1], days[-1]
    legacy_row_keys = (
        "_policy_direct", "_policy_observed_at", "_policy_absent",
        "_observed_at", "_runtime_binding_id", "_backfilled", "_account_fill_count", "_account_revision",
    )
    legacy_summary_keys = (prs.POLICY_RESOLVED_AT_KEY, prs.POLICY_HISTORY_KEY)
    hb_new = _flat_binding_heartbeat(
        dec24,
        created=f"{dec24.isoformat()}T07:00:00Z",
        event_id="hb-rtb2-0700",
        binding="rtb-paper-002",
        effective_at=f"{dec24.isoformat()}T06:30:00Z",
    )

    for mode in ("legacy_only_rank", "native_head"):
        store = RuntimeSummaryProjectionStore(path=str(tmp_path / f"{mode}.json"))
        for d in days:
            store.project_event(
                _v3_idle_snapshot(d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"rss-{d}")
            )
        if mode == "legacy_only_rank":
            store = _reopen_stripped_summary(
                store,
                tmp_path / f"{mode}_reopened.json",
                row_keys=legacy_row_keys,
                summary_keys=legacy_summary_keys,
            )
            loaded = next(iter(store._summaries.values()))
            assert prs.POLICY_RESOLVED_AT_KEY not in loaded
            assert prs.POLICY_HISTORY_KEY not in loaded
            loaded_1224 = next(r for r in loaded[prs.ROWS_KEY] if r["as_of"] == dec24.isoformat())
            assert {k for k in loaded_1224 if k.startswith("_")} == {"_rank"}, mode

        raw = store.project_event(copy.deepcopy(hb_new))
        assert raw["runtime_binding_id"] == "rtb-paper-002", mode
        assert "rtb-paper-001" in (raw.get("_retired_binding_ids") or []), mode
        served = store.get("rt-3252fa75")
        rows = served["pool_risk_snapshots"]
        assert len(rows) == 20, mode
        for r in rows:
            assert not any(k.startswith("_") for k in r), (mode, r.keys())
        for r in rows[:-1]:
            assert r["drawdown_limit"] == 0.05, (mode, r["as_of"])
            assert r["gross_limit"] == 0.15, (mode, r["as_of"])
        dec24_row = rows[-1]
        assert dec24_row["as_of"] == dec24.isoformat(), mode
        assert dec24_row["drawdown_limit"] is None, mode
        assert dec24_row["gross_limit"] is None, mode
        assert dec24_row["policy_ref"] == {"unavailable_reason": "risk_policy_facts_missing"}, mode
        assert served["pool_observations"][-1]["date"] == dec24.isoformat(), mode
        assert served["pool_observations"][-1]["drawdown_limit"] is None, mode
        health, verdict = _eval_served_verdict(served, dec24)
        assert health["drawdown_utilisation"]["status"] == "unknown", mode
        assert verdict["status"] == "failed", (mode, verdict)

        # Subsequent rtb-paper-002 v4.0 (0.04) snapshot updates only Dec 24; 19 prior rows stay 0.05.
        res_new = _idle_state_snapshot(
            dec24,
            binding="rtb-paper-002",
            created=f"{dec24.isoformat()}T07:15:00Z",
            effective_at=f"{dec24.isoformat()}T06:30:00Z",
            limit=0.15,
            risk_off=0.04,
            digest="4" * 64,
        )
        res_new["event_id"] = "rss-rtb2-v4-0715"
        res_new["metadata"]["risk_policy_facts"]["risk_policy_version"] = "4.0"
        res_new["metadata"]["risk_policy_facts"]["drawdown_warn"] = 0.02
        store.project_event(res_new)
        served_res = store.get("rt-3252fa75")
        rows_res = served_res["pool_risk_snapshots"]
        assert all(r["drawdown_limit"] == 0.05 for r in rows_res[:-1]), mode
        assert rows_res[-1]["drawdown_limit"] == 0.04, mode
        assert rows_res[-1]["policy_ref"]["risk_policy_version"] == "4.0", mode
        assert served_res["pool_observations"][-1]["drawdown_limit"] == 0.04, mode
        health_res, verdict_res = _eval_served_verdict(served_res, dec24)
        assert health_res["drawdown_utilisation"]["status"] == "known", mode
        assert verdict_res["status"] == "passed", (mode, verdict_res)

    # Same-binding legacy contrast (no rollover): Dec 24 proof is preserved.
    same_store = RuntimeSummaryProjectionStore(path=str(tmp_path / "legacy_same_binding.json"))
    for d in days:
        same_store.project_event(
            _v3_idle_snapshot(d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"rss-{d}")
        )
    same_reopened = _reopen_stripped_summary(
        same_store,
        tmp_path / "legacy_same_binding_reopened.json",
        row_keys=legacy_row_keys,
        summary_keys=legacy_summary_keys,
    )
    loaded_same = next(iter(same_reopened._summaries.values()))
    loaded_same_1224 = next(r for r in loaded_same[prs.ROWS_KEY] if r["as_of"] == dec24.isoformat())
    assert {k for k in loaded_same_1224 if k.startswith("_")} == {"_rank"}
    hb_same = _flat_binding_heartbeat(
        dec24,
        created=f"{dec24.isoformat()}T07:00:00Z",
        event_id="hb-rtb1-0700",
        binding="rtb-paper-001",
    )
    same_reopened.project_event(hb_same)
    served_same = same_reopened.get("rt-3252fa75")
    same_1224 = served_same["pool_risk_snapshots"][-1]
    assert same_1224["drawdown_limit"] == 0.05
    assert same_1224["gross_limit"] == 0.15
    assert served_same["pool_observations"][-1]["drawdown_limit"] == 0.05
    health_same, verdict_same = _eval_served_verdict(served_same, dec24)
    assert health_same["drawdown_utilisation"]["status"] == "known"
    assert verdict_same["status"] == "passed", verdict_same


def test_rank2_owner_valuation_without_policy_never_inherits_carried_idle_limit(tmp_path):
    """Codex PR #9365 R5 finding 2: owner valuation without policy never promotes carried prior-day limit."""
    days = _trading_days_nov27_dec24()
    prior_days, dec24 = days[:-1], days[-1]

    def _hb_no_policy():
        return _flat_binding_heartbeat(
            dec24,
            created=f"{dec24.isoformat()}T06:00:00Z",
            event_id="hb-dec24-0600",
            binding="rtb-paper-001",
        )

    def _pnl_no_policy():
        ev = valuation(
            dec24, 101000.0, runtime="rt-3252fa75", binding="rtb-paper-001",
            created=f"{dec24.isoformat()}T06:45:00Z",
        )
        ev["event_id"] = "pnl-dec24-no-policy-0645"
        ev["metadata"].pop("risk_policy_facts", None)
        return ev

    comparable = lambda r: {k: v for k, v in r.items() if k not in ("previous_digest", "revision")}

    results = {}
    for order_name, tail in (
        ("hb_then_pnl", (_hb_no_policy(), _pnl_no_policy())),
        ("pnl_then_hb", (_pnl_no_policy(), _hb_no_policy())),
    ):
        store = RuntimeSummaryProjectionStore(path=str(tmp_path / f"{order_name}.json"))
        for d in prior_days:
            store.project_event(
                _v3_idle_snapshot(d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"rss-{d}")
            )
        raw = None
        for ev in tail:
            raw = store.project_event(copy.deepcopy(ev))
        raw_1224 = next(r for r in raw[prs.ROWS_KEY] if r["as_of"] == dec24.isoformat())
        served = store.get("rt-3252fa75")
        row = served["pool_risk_snapshots"][-1]
        obs = served["pool_observations"][-1]
        assert raw_1224["_rank"] == 2, order_name
        assert row["as_of"] == dec24.isoformat(), order_name
        assert row["equity"] == 101000.0, order_name
        assert row["equity_basis"] == "owner_valuation", order_name
        assert row["drawdown_limit"] is None, order_name
        assert row["gross_limit"] is None, order_name
        assert row["policy_ref"] == {"unavailable_reason": "risk_policy_facts_missing"}, order_name
        assert obs["date"] == dec24.isoformat() and obs["drawdown_limit"] is None, order_name
        health, verdict = _eval_served_verdict(served, dec24)
        assert health["drawdown_utilisation"]["status"] == "unknown", order_name
        assert verdict["status"] == "failed", (order_name, verdict)
        results[order_name] = row

    assert comparable(results["hb_then_pnl"]) == comparable(results["pnl_then_hb"])

    # Positive contrast: actual same-day v3 resolution (post-close & pre-close) propagates to rank=2 row.
    for case_name, rss_time in (("post_close", "06:00:00Z"), ("pre_close", "01:00:00Z")):
        rss_v3 = _v3_idle_snapshot(
            dec24, created=f"{dec24.isoformat()}T{rss_time}", event_id=f"rss-dec24-{case_name}"
        )
        hb = _hb_no_policy()
        pnl = _pnl_no_policy()
        seen_rows = []
        for idx, perm in enumerate(itertools.permutations((rss_v3, hb, pnl))):
            store = RuntimeSummaryProjectionStore(path=str(tmp_path / f"{case_name}_p{idx}.json"))
            for d in prior_days:
                store.project_event(
                    _v3_idle_snapshot(d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"rss-{d}")
                )
            for ev in perm:
                store.project_event(copy.deepcopy(ev))
            served = store.get("rt-3252fa75")
            row = served["pool_risk_snapshots"][-1]
            obs = served["pool_observations"][-1]
            label = (case_name, [e["event_id"] for e in perm])
            assert row["equity"] == 101000.0, label
            assert row["equity_basis"] == "owner_valuation", label
            assert row["drawdown_limit"] == 0.05, label
            assert row["gross_limit"] == 0.15, label
            assert obs["date"] == dec24.isoformat() and obs["drawdown_limit"] == 0.05, label
            health, verdict = _eval_served_verdict(served, dec24)
            assert health["drawdown_utilisation"]["status"] == "known", label
            assert verdict["status"] == "passed", (label, verdict)
            seen_rows.append(comparable(row))
        for other in seen_rows[1:]:
            assert other == seen_rows[0], case_name


def test_legacy_upgrade_protects_policy_boundaries_on_delayed_read(tmp_path):
    """Codex PR #9365 R6 finding 1: delayed reads never rewrite other legacy rank-1 policy boundaries."""
    days = _trading_days_nov27_dec24()
    dec4 = date(2026, 12, 4)
    dec10 = date(2026, 12, 10)
    legacy_row_keys = (
        "_policy_direct", "_policy_observed_at", "_policy_absent",
        "_observed_at", "_runtime_binding_id", "_backfilled", "_account_fill_count", "_account_revision",
    )
    legacy_summary_keys = (prs.POLICY_RESOLVED_AT_KEY, prs.POLICY_HISTORY_KEY)
    obs_sig = lambda served: [
        (o["date"], o["drawdown"], o["drawdown_limit"], o["gross_limit"])
        for o in served["pool_observations"]
    ]

    def _run_upgrade(name, build_events, delayed_event, *, strip):
        store = RuntimeSummaryProjectionStore(path=str(tmp_path / f"{name}_build.json"))
        for ev in build_events:
            store.project_event(ev)
        if strip:
            store = _reopen_stripped_summary(
                store,
                tmp_path / f"{name}_reopened.json",
                row_keys=legacy_row_keys,
                summary_keys=legacy_summary_keys,
            )
            loaded = next(iter(store._summaries.values()))
            assert prs.POLICY_RESOLVED_AT_KEY not in loaded, name
            assert prs.POLICY_HISTORY_KEY not in loaded, name
            assert all(
                {k for k in r if k.startswith("_")} == {"_rank"}
                for r in loaded[prs.ROWS_KEY]
            ), name
        store.project_event(copy.deepcopy(delayed_event))
        return store.get("rt-3252fa75")

    # Case A: first 6 days v2, then 14 days v3, delayed Dec 4 v2 at 06:01Z.
    case_a_events = [
        (
            _v2_idle_snapshot(d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"rss-{d}", fill_count=1)
            if i < 6
            else _v3_idle_snapshot(d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"rss-{d}", fill_count=1)
        )
        for i, d in enumerate(days)
    ]
    delayed_a = _v2_idle_snapshot(
        dec4, created="2026-12-04T06:01:00Z", event_id="rss-dec4-v2-delayed", fill_count=1
    )
    served_a_head = _run_upgrade("case_a_head", case_a_events, delayed_a, strip=False)
    served_a_legacy = _run_upgrade("case_a_legacy", case_a_events, delayed_a, strip=True)
    for label, served in (("head", served_a_head), ("legacy", served_a_legacy)):
        by_day = {r["as_of"]: r for r in served["pool_risk_snapshots"]}
        for d in days[:6]:
            assert by_day[d.isoformat()]["policy_ref"]["risk_policy_version"] == "2.0", (label, d)
            assert by_day[d.isoformat()]["drawdown_limit"] is None, (label, d)
        for d in days[6:]:
            assert by_day[d.isoformat()]["policy_ref"]["risk_policy_version"] == "3.0", (label, d)
            assert by_day[d.isoformat()]["drawdown_limit"] == 0.05, (label, d)
            assert by_day[d.isoformat()]["gross_limit"] == 0.15, (label, d)
        health, verdict = _eval_served_verdict(served, days[-1])
        assert health["gross_utilisation"]["status"] == "known", label
        assert health["drawdown_utilisation"]["status"] == "unknown", label
        assert verdict["status"] == "pending", (label, verdict)
        assert verdict["pending"] == ["pool_health_drawdown_limit_pending:rows=14/20"], (label, verdict)
        assert verdict["failures"] == [], (label, verdict)
    assert obs_sig(served_a_legacy) == obs_sig(served_a_head)

    # Case B: all v3 except Dec 10 v2, delayed Dec 4 v3 at 06:01Z.
    case_b_events = [
        (
            _v2_idle_snapshot(d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"rss-{d}", fill_count=1)
            if d == dec10
            else _v3_idle_snapshot(d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"rss-{d}", fill_count=1)
        )
        for d in days
    ]
    delayed_b = _v3_idle_snapshot(
        dec4, created="2026-12-04T06:01:00Z", event_id="rss-dec4-v3-delayed", fill_count=1
    )
    served_b_head = _run_upgrade("case_b_head", case_b_events, delayed_b, strip=False)
    served_b_legacy = _run_upgrade("case_b_legacy", case_b_events, delayed_b, strip=True)
    for label, served in (("head", served_b_head), ("legacy", served_b_legacy)):
        by_day = {r["as_of"]: r for r in served["pool_risk_snapshots"]}
        assert by_day[dec10.isoformat()]["policy_ref"]["risk_policy_version"] == "2.0", label
        assert by_day[dec10.isoformat()]["drawdown_limit"] is None, label
        health, verdict = _eval_served_verdict(served, days[-1])
        assert health["drawdown_utilisation"]["status"] == "unknown", label
        assert verdict["status"] == "failed", (label, verdict)
    assert obs_sig(served_b_legacy) == obs_sig(served_b_head)

    # Case C: explicit same-day RiskPolicyError on legacy Dec 10 still fails closed; Dec 11-24 stay 0.05.
    err_dec10 = _v3_idle_snapshot(
        dec10, created="2026-12-10T01:00:00Z", event_id="rss-dec10-err-0100", fill_count=1
    )
    err_dec10["metadata"]["risk_policy_facts"] = {"unavailable_reason": "RiskPolicyError"}
    served_c_legacy = _run_upgrade("case_c_legacy", case_b_events, err_dec10, strip=True)
    by_day_c = {r["as_of"]: r for r in served_c_legacy["pool_risk_snapshots"]}
    assert by_day_c[dec10.isoformat()]["drawdown_limit"] is None
    assert by_day_c[dec10.isoformat()]["policy_ref"] == {"unavailable_reason": "RiskPolicyError"}
    for d in days:
        if d > dec10:
            assert by_day_c[d.isoformat()]["drawdown_limit"] == 0.05, d
    health_c, verdict_c = _eval_served_verdict(served_c_legacy, days[-1])
    assert health_c["drawdown_utilisation"]["status"] == "unknown"
    assert verdict_c["status"] == "failed", verdict_c


def test_future_read_pnl_snapshot_never_overrides_mark_day_or_leaks_before_read_day(tmp_path):
    """Codex PR #9365 R6 finding 2: separate valuation mark day from policy read day."""
    days = _trading_days_nov27_dec24()
    dec2, dec3, dec4 = date(2026, 12, 2), date(2026, 12, 3), date(2026, 12, 4)
    v2_to_dec3 = [d for d in days if d <= dec3]
    v3_from_dec7 = [d for d in days if d > dec4]
    v3_policy = _v3_idle_snapshot(dec4, created="2026-12-07T04:00:00Z", event_id="tmpl")["metadata"][
        "risk_policy_facts"
    ]
    hb_dec4 = _flat_binding_heartbeat(
        dec4,
        created="2026-12-04T06:30:00Z",
        event_id="hb-dec4-0630",
        binding="rtb-paper-001",
        fill_count=2,
    )
    val_dec3 = valuation(
        dec3, 101000.0, runtime="rt-3252fa75", binding="rtb-paper-001", created="2026-12-07T04:00:00Z"
    )
    val_dec3["event_id"] = "pnl-dec3-read-dec7"
    val_dec3["metadata"]["risk_policy_facts"] = copy.deepcopy(v3_policy)

    obs_sig = lambda served: [
        (o["date"], o["drawdown"], o["drawdown_limit"], o["gross_limit"])
        for o in served["pool_observations"]
    ]
    comparable = lambda r: {k: v for k, v in r.items() if k not in ("previous_digest", "revision")}
    comparable_idle = lambda r: {
        k: v
        for k, v in r.items()
        if k not in ("previous_digest", "revision", "calendar_basis", "valuation_as_of", "digest")
    }

    results = {}
    for order_name, mid in (("hb_then_val", (hb_dec4, val_dec3)), ("val_then_hb", (val_dec3, hb_dec4))):
        store = RuntimeSummaryProjectionStore(path=str(tmp_path / f"{order_name}.json"))
        for d in v2_to_dec3:
            store.project_event(
                _v2_idle_snapshot(d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"rss-{d}", fill_count=1)
            )
        raw = None
        for ev in mid:
            raw = store.project_event(copy.deepcopy(ev))
        for d in v3_from_dec7:
            raw = store.project_event(
                _v3_idle_snapshot(d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"rss-{d}", fill_count=2)
            )
        served = store.get("rt-3252fa75")
        raw_by_day = {r["as_of"]: r for r in raw[prs.ROWS_KEY]}
        by_day = {r["as_of"]: r for r in served["pool_risk_snapshots"]}
        obs_by_day = {o["date"]: o for o in served["pool_observations"]}

        raw_dec3 = raw_by_day[dec3.isoformat()]
        assert raw_dec3["_rank"] == 2, order_name
        assert raw_dec3["_policy_direct"] is True, order_name
        assert raw_dec3["_policy_observed_at"] == "2026-12-03T06:00:00Z", order_name
        dec3_row = by_day[dec3.isoformat()]
        assert dec3_row["equity"] == 101000.0, order_name
        assert dec3_row["equity_basis"] == "owner_valuation", order_name
        assert dec3_row["policy_ref"]["risk_policy_version"] == "2.0", order_name
        assert dec3_row["drawdown_limit"] is None, order_name
        assert dec3_row["gross_limit"] == 0.15, order_name

        raw_dec4 = raw_by_day[dec4.isoformat()]
        assert raw_dec4["_policy_observed_at"] == "2026-12-03T06:00:00Z", order_name
        dec4_row = by_day[dec4.isoformat()]
        assert dec4_row["policy_ref"]["risk_policy_version"] == "2.0", order_name
        assert dec4_row["drawdown_limit"] is None, order_name
        assert dec4_row["gross_limit"] == 0.15, order_name
        assert obs_by_day[dec4.isoformat()]["drawdown_limit"] is None, order_name

        for d in v3_from_dec7:
            assert by_day[d.isoformat()]["drawdown_limit"] == 0.05, (order_name, d)

        health, verdict = _eval_served_verdict(served, days[-1])
        assert health["gross_utilisation"]["status"] == "known", order_name
        assert health["drawdown_utilisation"]["status"] == "unknown", order_name
        assert verdict["status"] == "pending", (order_name, verdict)
        assert verdict["pending"] == ["pool_health_drawdown_limit_pending:rows=14/20"], (order_name, verdict)
        assert verdict["failures"] == [], (order_name, verdict)
        results[order_name] = (served, by_day[dec3.isoformat()], by_day[dec4.isoformat()])

    assert obs_sig(results["hb_then_val"][0]) == obs_sig(results["val_then_hb"][0])
    assert comparable(results["hb_then_val"][1]) == comparable(results["val_then_hb"][1])
    assert comparable_idle(results["hb_then_val"][2]) == comparable_idle(results["val_then_hb"][2])

    # Direct check: legacy_prior_row fallback refuses a legacy Dec 3 row whose _observed_at is Dec 7.
    current_legacy = {
        "capital_pool_id": POOL,
        "runtime_binding_id": "rtb-paper-001",
        "persona_capital_binding_id": "pcb-paper-001",
        prs.POLICY_KEY: {
            "risk_policy_id": "pol-1",
            "risk_policy_version": "2.0",
            "risk_policy_digest": "2" * 64,
            "gross_limit": 0.15,
            "_basis": "runtime_state_snapshot",
        },
        prs.POLICY_RESOLVED_DAY_KEY: dec2.isoformat(),
        prs.POLICY_RESOLVED_AT_KEY: "2026-12-02T06:00:00Z",
    }
    legacy_rows = [
        {
            "as_of": dec2.isoformat(),
            "pool_id": POOL,
            "persona_capital_binding_id": "pcb-paper-001",
            "_rank": 1,
            "_observed_at": "2026-12-02T06:00:00Z",
            "policy_ref": {
                "risk_policy_id": "pol-1",
                "risk_policy_version": "2.0",
                "risk_policy_digest": "2" * 64,
            },
            "gross_limit": 0.15,
            "drawdown_limit": None,
            "drawdown_warn_limit": None,
        },
        {
            "as_of": dec3.isoformat(),
            "pool_id": POOL,
            "persona_capital_binding_id": "pcb-paper-001",
            "_rank": 2,
            "_observed_at": "2026-12-07T04:00:00Z",
            "policy_ref": {
                "risk_policy_id": "pol-1",
                "risk_policy_version": "3.0",
                "risk_policy_digest": "3" * 64,
            },
            "gross_limit": 0.15,
            "drawdown_limit": 0.05,
            "drawdown_warn_limit": 0.025,
        },
    ]
    pol, _, p_at, p_direct, p_absent = prs._idle_policy_facts(
        current_legacy, dec4, rows=legacy_rows, pool_id=POOL
    )
    assert pol["risk_policy_version"] == "2.0"
    assert pol.get("drawdown_risk_off") is None
    assert p_at == "2026-12-02T06:00:00Z"
    assert p_direct is False and p_absent is False

    # No-Dec-3-direct-policy subcase: Nov 27-Dec 2 v2 only + hb_dec4 + val(Dec 3, created=Dec 7 v3).
    no_dec3_results = {}
    for order_name, mid in (("hb_then_val", (hb_dec4, val_dec3)), ("val_then_hb", (val_dec3, hb_dec4))):
        store = RuntimeSummaryProjectionStore(path=str(tmp_path / f"no_dec3_{order_name}.json"))
        for d in [d for d in days if d <= dec2]:
            store.project_event(
                _v2_idle_snapshot(d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"rss-{d}", fill_count=1)
            )
        for ev in mid:
            store.project_event(copy.deepcopy(ev))
        for d in v3_from_dec7:
            store.project_event(
                _v3_idle_snapshot(d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"rss-{d}", fill_count=2)
            )
        served = store.get("rt-3252fa75")
        by_day = {r["as_of"]: r for r in served["pool_risk_snapshots"]}
        assert by_day[dec3.isoformat()]["policy_ref"] == {"unavailable_reason": "risk_policy_facts_missing"}, order_name
        assert by_day[dec3.isoformat()]["drawdown_limit"] is None, order_name
        assert by_day[dec4.isoformat()]["policy_ref"]["risk_policy_version"] == "2.0", order_name
        assert by_day[dec4.isoformat()]["drawdown_limit"] is None, order_name
        health, verdict = _eval_served_verdict(served, days[-1])
        assert health["drawdown_utilisation"]["status"] == "unknown", order_name
        assert verdict["status"] == "failed", (order_name, verdict)
        no_dec3_results[order_name] = (served, by_day[dec3.isoformat()], by_day[dec4.isoformat()])

    assert obs_sig(no_dec3_results["hb_then_val"][0]) == obs_sig(no_dec3_results["val_then_hb"][0])
    assert comparable(no_dec3_results["hb_then_val"][1]) == comparable(no_dec3_results["val_then_hb"][1])
    assert comparable_idle(no_dec3_results["hb_then_val"][2]) == comparable_idle(no_dec3_results["val_then_hb"][2])


@pytest.mark.parametrize("with_account_facts", [False, True])
def test_legacy_heartbeat_preserves_policy_boundaries_and_two_event_sequence(tmp_path, with_account_facts):
    """Codex PR #9365 R7: policy-free heartbeats never rewrite or downgrade legacy rank-1 rows."""
    days = _trading_days_nov27_dec24()
    dec7, dec9, dec10 = date(2026, 12, 7), date(2026, 12, 9), date(2026, 12, 10)
    legacy_row_keys = (
        "_policy_direct", "_policy_observed_at", "_policy_absent",
        "_observed_at", "_runtime_binding_id", "_backfilled", "_account_fill_count", "_account_revision",
    )
    legacy_summary_keys = (prs.POLICY_RESOLVED_AT_KEY, prs.POLICY_HISTORY_KEY)
    obs_sig = lambda served: [
        (o["date"], o["drawdown"], o["drawdown_limit"], o["gross_limit"])
        for o in served["pool_observations"]
    ]
    limit_sig = lambda served: [
        (o["date"], o["drawdown_limit"], o["gross_limit"])
        for o in served["pool_observations"]
    ]
    health_sig = lambda health: {
        m: (health[m]["status"], health[m]["value"], health[m]["reason"])
        for m in ("gross_utilisation", "drawdown_utilisation", "idle_day_share")
    }
    verdict_sig = lambda verdict: (verdict["status"], verdict["failures"], verdict["pending"], verdict["unknown_reasons"])

    def _hb(day, *, created, event_id, cash=100000.0):
        if with_account_facts:
            return _flat_binding_heartbeat(
                day, created=created, event_id=event_id, binding="rtb-paper-001",
                cash=cash, fill_count=1,
            )
        hb = _event("heartbeat", created_at=created)
        hb.update(runtime_id="rt-3252fa75", binding_id="rtb-paper-001", event_id=event_id)
        hb.setdefault("metadata", {}).pop("risk_policy_facts", None)
        return hb

    def _prepare(name, events, *, strip):
        store = RuntimeSummaryProjectionStore(path=str(tmp_path / f"{name}_build.json"))
        for ev in events:
            store.project_event(copy.deepcopy(ev))
        if strip:
            store = _reopen_stripped_summary(
                store,
                tmp_path / f"{name}_reopened.json",
                row_keys=legacy_row_keys,
                summary_keys=legacy_summary_keys,
            )
            loaded = next(iter(store._summaries.values()))
            assert prs.POLICY_RESOLVED_AT_KEY not in loaded, name
            assert prs.POLICY_HISTORY_KEY not in loaded, name
            assert all({k for k in r if k.startswith("_")} == {"_rank"} for r in loaded[prs.ROWS_KEY]), name
        return store

    # Case B: all v3 except Dec 10 v2 + plain Dec 10 06:30Z heartbeat.
    case_b_events = [
        (
            _v2_idle_snapshot(d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"rss-{d}", fill_count=1)
            if d == dec10
            else _v3_idle_snapshot(d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"rss-{d}", fill_count=1)
        )
        for d in days
    ]
    hb_b = _hb(dec10, created="2026-12-10T06:30:00Z", event_id="hb-dec10-0630", cash=99500.0)
    store_b_head = _prepare("b_head", case_b_events, strip=False)
    store_b_legacy = _prepare("b_legacy", case_b_events, strip=True)
    raw_b_head = store_b_head.project_event(copy.deepcopy(hb_b))
    raw_b_legacy = store_b_legacy.project_event(copy.deepcopy(hb_b))
    # Repeated save + reopen keeps the legacy Dec 10 boundary intact.
    reopened_b2 = RuntimeSummaryProjectionStore(path=str(tmp_path / "b_legacy_reopened.json"))
    reopened_b2.project_event(copy.deepcopy({**hb_b, "event_id": "hb-dec10-0630-replay"}))
    served_b_head = store_b_head.get("rt-3252fa75")
    served_b_legacy = store_b_legacy.get("rt-3252fa75")
    served_b_reopened = reopened_b2.get("rt-3252fa75")
    raw_b_1210 = next(r for r in raw_b_legacy[prs.ROWS_KEY] if r["as_of"] == dec10.isoformat())
    assert "_policy_direct" not in raw_b_1210
    assert prs._row_policy_observed_at(raw_b_1210) is None
    assert prs._row_policy_provenance(raw_b_1210, resolved_day=days[-1].isoformat()) == prs._PROV_LEGACY_UNKNOWN
    for label, served in (("head", served_b_head), ("legacy", served_b_legacy), ("reopened", served_b_reopened)):
        by_day = {r["as_of"]: r for r in served["pool_risk_snapshots"]}
        assert by_day[dec10.isoformat()]["policy_ref"]["risk_policy_version"] == "2.0", label
        assert by_day[dec10.isoformat()]["drawdown_limit"] is None, label
        health, verdict = _eval_served_verdict(served, days[-1])
        assert health["drawdown_utilisation"]["status"] == "unknown", label
        assert verdict["status"] == "failed", (label, verdict)
    assert obs_sig(served_b_legacy) == obs_sig(served_b_head)
    assert obs_sig(served_b_reopened) == obs_sig(served_b_head)
    assert health_sig(_eval_served_verdict(served_b_legacy, days[-1])[0]) == health_sig(
        _eval_served_verdict(served_b_head, days[-1])[0]
    )
    assert verdict_sig(_eval_served_verdict(served_b_legacy, days[-1])[1]) == verdict_sig(
        _eval_served_verdict(served_b_head, days[-1])[1]
    )
    # Genuine delayed Dec 10 06:15Z v3 direct read still updates Dec 10 after the 06:30Z heartbeat.
    delayed_b_v3 = _v3_idle_snapshot(
        dec10, created="2026-12-10T06:15:00Z", event_id="rss-dec10-v3-0615", fill_count=1
    )
    raw_b_upd = store_b_legacy.project_event(delayed_b_v3)
    raw_b_upd_1210 = next(r for r in raw_b_upd[prs.ROWS_KEY] if r["as_of"] == dec10.isoformat())
    assert raw_b_upd_1210["_policy_direct"] is True
    assert raw_b_upd_1210["_policy_observed_at"] == "2026-12-10T06:15:00Z"
    served_b_upd = store_b_legacy.get("rt-3252fa75")
    assert {r["as_of"]: r for r in served_b_upd["pool_risk_snapshots"]}[dec10.isoformat()]["drawdown_limit"] == 0.05
    assert _eval_served_verdict(served_b_upd, days[-1])[1]["status"] == "passed"

    # Case A: first 6 v2, then 14 v3 + plain Dec 7 06:30Z heartbeat.
    case_a_events = [
        (
            _v2_idle_snapshot(d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"rss-{d}", fill_count=1)
            if i < 6
            else _v3_idle_snapshot(d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"rss-{d}", fill_count=1)
        )
        for i, d in enumerate(days)
    ]
    hb_a = _hb(dec7, created="2026-12-07T06:30:00Z", event_id="hb-dec7-0630", cash=99500.0)
    store_a_head = _prepare("a_head", case_a_events, strip=False)
    store_a_legacy = _prepare("a_legacy", case_a_events, strip=True)
    store_a_head.project_event(copy.deepcopy(hb_a))
    raw_a_legacy = store_a_legacy.project_event(copy.deepcopy(hb_a))
    raw_a_1207 = next(r for r in raw_a_legacy[prs.ROWS_KEY] if r["as_of"] == dec7.isoformat())
    assert "_policy_direct" not in raw_a_1207
    assert prs._row_policy_observed_at(raw_a_1207) is None
    served_a_head = store_a_head.get("rt-3252fa75")
    served_a_legacy = store_a_legacy.get("rt-3252fa75")
    for label, served in (("head", served_a_head), ("legacy", served_a_legacy)):
        by_day = {r["as_of"]: r for r in served["pool_risk_snapshots"]}
        assert by_day[dec7.isoformat()]["policy_ref"]["risk_policy_version"] == "3.0", label
        assert by_day[dec7.isoformat()]["drawdown_limit"] == 0.05, label
        health, verdict = _eval_served_verdict(served, days[-1])
        assert health["gross_utilisation"]["status"] == "known", label
        assert health["drawdown_utilisation"]["status"] == "unknown", label
        assert verdict["status"] == "pending", (label, verdict)
        assert verdict["pending"] == ["pool_health_drawdown_limit_pending:rows=14/20"], (label, verdict)
    assert obs_sig(served_a_legacy) == obs_sig(served_a_head)

    # Two-event sequence: all v3 -> Dec 10 06:30Z heartbeat (same digest) -> delayed Dec 9 06:45Z v2.
    all_v3_events = [
        _v3_idle_snapshot(d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"rss-{d}", fill_count=1)
        for d in days
    ]
    hb_seq = _hb(dec10, created="2026-12-10T06:30:00Z", event_id="hb-seq-dec10-0630", cash=99500.0)
    delayed_dec9_v2 = _v2_idle_snapshot(
        dec9, created="2026-12-09T06:45:00Z", event_id="rss-dec9-v2-0645", fill_count=1
    )
    store_seq_head = _prepare("seq_head", all_v3_events, strip=False)
    store_seq_legacy = _prepare("seq_legacy", all_v3_events, strip=True)
    store_seq_nohb = _prepare("seq_nohb", all_v3_events, strip=True)

    store_seq_head.project_event(copy.deepcopy(hb_seq))
    raw_seq_mid = store_seq_legacy.project_event(copy.deepcopy(hb_seq))
    raw_seq_mid_1210 = next(r for r in raw_seq_mid[prs.ROWS_KEY] if r["as_of"] == dec10.isoformat())
    assert "_policy_direct" not in raw_seq_mid_1210
    assert prs._row_policy_observed_at(raw_seq_mid_1210) is None
    assert prs._row_policy_provenance(raw_seq_mid_1210, resolved_day=days[-1].isoformat()) == prs._PROV_LEGACY_UNKNOWN

    store_seq_head.project_event(copy.deepcopy(delayed_dec9_v2))
    store_seq_legacy.project_event(copy.deepcopy(delayed_dec9_v2))
    store_seq_nohb.project_event(copy.deepcopy(delayed_dec9_v2))

    served_seq_head = store_seq_head.get("rt-3252fa75")
    served_seq_legacy = store_seq_legacy.get("rt-3252fa75")
    served_seq_nohb = store_seq_nohb.get("rt-3252fa75")
    for label, served in (
        ("head", served_seq_head),
        ("legacy_with_hb", served_seq_legacy),
        ("legacy_no_hb", served_seq_nohb),
    ):
        by_day = {r["as_of"]: r for r in served["pool_risk_snapshots"]}
        assert by_day[dec9.isoformat()]["policy_ref"]["risk_policy_version"] == "2.0", label
        assert by_day[dec9.isoformat()]["drawdown_limit"] is None, label
        assert by_day[dec10.isoformat()]["policy_ref"]["risk_policy_version"] == "3.0", label
        assert by_day[dec10.isoformat()]["drawdown_limit"] == 0.05, label
        health, verdict = _eval_served_verdict(served, days[-1])
        assert health["drawdown_utilisation"]["status"] == "unknown", label
        assert verdict["status"] == "failed", (label, verdict)
    assert obs_sig(served_seq_legacy) == obs_sig(served_seq_head)
    assert limit_sig(served_seq_legacy) == limit_sig(served_seq_nohb)
    if not with_account_facts:
        assert obs_sig(served_seq_legacy) == obs_sig(served_seq_nohb)
    else:
        assert {r["as_of"]: r for r in served_seq_legacy["pool_risk_snapshots"]}[dec10.isoformat()]["cash"] == 99500.0

    # Explicit Dec 10 06:45Z RiskPolicyError after the heartbeat still fails closed.
    err_dec10 = _v3_idle_snapshot(
        dec10, created="2026-12-10T06:45:00Z", event_id="rss-dec10-err-0645", fill_count=1
    )
    err_dec10["metadata"]["risk_policy_facts"] = {"unavailable_reason": "RiskPolicyError"}
    store_seq_legacy.project_event(err_dec10)
    err_row = {r["as_of"]: r for r in store_seq_legacy.get("rt-3252fa75")["pool_risk_snapshots"]}[dec10.isoformat()]
    assert err_row["drawdown_limit"] is None
    assert err_row["policy_ref"] == {"unavailable_reason": "RiskPolicyError"}
    assert "policy_unavailable" not in err_row


def test_legacy_rank2_missing_policy_direct_not_inferred_direct_on_failure_and_preserves_boundary(tmp_path):
    """Legacy rank-2 rows missing _policy_direct stay unknown provenance until proven or failed."""
    days = _trading_days_nov27_dec24()
    dec9, dec10 = date(2026, 12, 9), date(2026, 12, 10)
    legacy_row_keys = (
        "_policy_direct", "_policy_observed_at", "_policy_absent",
        "_observed_at", "_runtime_binding_id", "_backfilled", "_account_fill_count", "_account_revision",
    )
    legacy_summary_keys = (prs.POLICY_RESOLVED_AT_KEY, prs.POLICY_HISTORY_KEY)
    v3_policy = _v3_idle_snapshot(dec10, created="2026-12-10T06:00:00Z", event_id="tmpl")["metadata"][
        "risk_policy_facts"
    ]

    def _build_legacy(name):
        store = RuntimeSummaryProjectionStore(path=str(tmp_path / f"{name}_build.json"))
        for d in days:
            store.project_event(
                _v3_idle_snapshot(d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"rss-{d}", fill_count=1)
            )
        val = valuation(
            dec10, 101000.0, runtime="rt-3252fa75", binding="rtb-paper-001", created="2026-12-10T06:10:00Z"
        )
        val["event_id"] = "pnl-dec10-v3"
        val["metadata"]["risk_policy_facts"] = copy.deepcopy(v3_policy)
        store.project_event(val)
        reopened = _reopen_stripped_summary(
            store,
            tmp_path / f"{name}_reopened.json",
            row_keys=legacy_row_keys,
            summary_keys=legacy_summary_keys,
        )
        loaded = next(iter(reopened._summaries.values()))
        raw_1210 = next(r for r in loaded[prs.ROWS_KEY] if r["as_of"] == dec10.isoformat())
        assert {k for k in raw_1210 if k.startswith("_")} == {"_rank"}
        assert raw_1210["_rank"] == 2
        assert prs._row_policy_provenance(raw_1210, resolved_day=days[-1].isoformat()) == prs._PROV_LEGACY_UNKNOWN
        return reopened

    # 1. Policy-free heartbeat and delayed Dec 9 v2 leave legacy rank-2 Dec 10 untouched.
    s1 = _build_legacy("s1")
    hb = _flat_binding_heartbeat(
        dec10, created="2026-12-10T06:30:00Z", event_id="hb-dec10-0630", binding="rtb-paper-001", fill_count=1
    )
    raw_s1 = s1.project_event(hb)
    raw_s1_1210 = next(r for r in raw_s1[prs.ROWS_KEY] if r["as_of"] == dec10.isoformat())
    assert "_policy_direct" not in raw_s1_1210
    assert prs._row_policy_observed_at(raw_s1_1210) is None
    s1.project_event(
        _v2_idle_snapshot(dec9, created="2026-12-09T06:45:00Z", event_id="rss-dec9-v2", fill_count=1)
    )
    by_day_s1 = {r["as_of"]: r for r in s1.get("rt-3252fa75")["pool_risk_snapshots"]}
    assert by_day_s1[dec9.isoformat()]["drawdown_limit"] is None
    assert by_day_s1[dec10.isoformat()]["equity"] == 101000.0
    assert by_day_s1[dec10.isoformat()]["drawdown_limit"] == 0.05

    # 2. Explicit same-day RiskPolicyError refuses to treat missing _policy_direct as direct read.
    s2 = _build_legacy("s2")
    err = _v3_idle_snapshot(dec10, created="2026-12-10T06:45:00Z", event_id="rss-dec10-err", fill_count=1)
    err["metadata"]["risk_policy_facts"] = {"unavailable_reason": "RiskPolicyError"}
    s2.project_event(err)
    row_s2 = {r["as_of"]: r for r in s2.get("rt-3252fa75")["pool_risk_snapshots"]}[dec10.isoformat()]
    assert row_s2["equity"] == 101000.0
    assert row_s2["equity_basis"] == "owner_valuation"
    assert row_s2["drawdown_limit"] is None
    assert row_s2["policy_ref"] == {"unavailable_reason": "RiskPolicyError"}
    assert "policy_unavailable" not in row_s2

    # 3. Genuine same-day direct read updates policy on legacy rank-2 row cleanly.
    s3 = _build_legacy("s3")
    direct_v2 = _v2_idle_snapshot(dec10, created="2026-12-10T06:15:00Z", event_id="rss-dec10-v2", fill_count=1)
    raw_s3 = s3.project_event(direct_v2)
    raw_s3_1210 = next(r for r in raw_s3[prs.ROWS_KEY] if r["as_of"] == dec10.isoformat())
    assert raw_s3_1210["_policy_direct"] is True
    assert raw_s3_1210["_policy_observed_at"] == "2026-12-10T06:15:00Z"
    row_s3 = {r["as_of"]: r for r in s3.get("rt-3252fa75")["pool_risk_snapshots"]}[dec10.isoformat()]
    assert row_s3["equity"] == 101000.0
    assert row_s3["drawdown_limit"] is None
    assert row_s3["policy_ref"]["risk_policy_version"] == "2.0"

    # 4. Direct upsert: legacy rank-1 unknown row is never promoted onto rank-2 owner valuation without policy.
    legacy_r1 = {
        "as_of": dec10.isoformat(),
        "pool_id": POOL,
        "persona_capital_binding_id": "pcb-paper-001",
        "policy_ref": {"risk_policy_id": "pol-1", "risk_policy_version": "3.0", "risk_policy_digest": "3" * 64},
        "equity": 100000.0,
        "initial_cash": 100000.0,
        "gross_notional": 0.0,
        "net_notional": 0.0,
        "cash": 100000.0,
        "top_name_notional": 0.0,
        "gross_limit": 0.15,
        "drawdown_limit": 0.05,
        "drawdown_warn_limit": 0.025,
        "equity_basis": "flat_cash_ledger",
        "calendar_basis": "weekday_default_no_evidence",
        "nulls_base": {},
        "_rank": 1,
    }
    absent_r2 = {
        **legacy_r1,
        "equity": 101000.0,
        "equity_basis": "owner_valuation",
        "policy_ref": {"unavailable_reason": "risk_policy_facts_missing"},
        "gross_limit": None,
        "drawdown_limit": None,
        "drawdown_warn_limit": None,
        "nulls_base": {"gross_limit": "policy_gross_limit_missing", "drawdown_limit": "policy_drawdown_risk_off_missing"},
    }
    absent_r2.pop("_rank", None)
    merged_rows, outcome = prs.upsert(
        [copy.deepcopy(legacy_r1)],
        absent_r2,
        rank=2,
        observed_at="2026-12-10T06:45:00Z",
        policy_observed_at=None,
        policy_direct=False,
        policy_absent=True,
        existing_policy_resolved_day=days[-1].isoformat(),
    )
    assert outcome == "replaced"
    assert merged_rows[0]["equity"] == 101000.0
    assert merged_rows[0]["drawdown_limit"] is None
    assert merged_rows[0]["policy_ref"] == {"unavailable_reason": "risk_policy_facts_missing"}
    assert merged_rows[0].get("_policy_absent") is True


def _plain_hb(day: date, *, created: str, event_id: str, binding: str = "rtb-paper-001"):
    hb = _event("heartbeat", created_at=created)
    hb.update(runtime_id="rt-3252fa75", binding_id=binding, event_id=event_id)
    hb.setdefault("metadata", {}).pop("risk_policy_facts", None)
    hb["metadata"].pop("account_facts", None)
    return hb


def _idle_err_snapshot(day: date, *, created: str, event_id: str, cash: float = 100000.0, fill_count: int = 0):
    snap = _idle_state_snapshot(
        day,
        created=created,
        cash=cash,
        initial_cash=100000.0,
        fill_count=fill_count,
        limit=0.15,
        risk_off=None,
        digest="2" * 64,
    )
    snap["event_id"] = event_id
    snap["metadata"]["risk_policy_facts"] = {"unavailable_reason": "RiskPolicyError"}
    return snap


def test_r8_dec4_independent_failure_measurement_and_resolution_timestamps(tmp_path):
    """Codex PR #9365 R8 finding (1): keep failure, measurement, and resolution timestamps independent."""
    days = _trading_days_nov27_dec24()
    dec4 = date(2026, 12, 4)
    dec28 = date(2026, 12, 28)
    dec4_idx = days.index(dec4)
    assert dec4_idx == 5
    base_events = [
        (
            _v2_idle_snapshot(d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"rss-{d}", fill_count=0)
            if i < 6
            else _v3_idle_snapshot(d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"rss-{d}", fill_count=0)
        )
        for i, d in enumerate(days)
        if d != dec4
    ]
    res_ev = _v2_idle_snapshot(dec4, created="2026-12-04T06:00:00Z", event_id="rss-dec4-v2-0600", fill_count=0)
    hb_ev = _plain_hb(dec4, created="2026-12-04T06:30:00Z", event_id="hb-dec4-0630")
    next_hb = _plain_hb(dec28, created="2026-12-28T06:00:00Z", event_id="hb-dec28-0600")
    obs_sig = lambda served: [
        (o["date"], o["drawdown"], o["drawdown_limit"], o["gross_limit"])
        for o in served["pool_observations"]
    ]

    # 1. Pre-resolution E(05:45Z) and E(01:00Z) across all 6 permutations + disk reopen + next heartbeat.
    for err_time in ("05:45:00Z", "01:00:00Z"):
        err_ev = _idle_err_snapshot(
            dec4, created=f"2026-12-04T{err_time}", event_id=f"err-dec4-{err_time[:5].replace(':', '')}", fill_count=0
        )
        ref_obs = None
        for idx, perm in enumerate(itertools.permutations([err_ev, res_ev, hb_ev])):
            store_path = tmp_path / f"r8_f1_{err_time[:2]}_{idx}.json"
            store = RuntimeSummaryProjectionStore(path=str(store_path))
            for ev in base_events:
                store.project_event(copy.deepcopy(ev))
            for ev in perm:
                store.project_event(copy.deepcopy(ev))
            reopened = RuntimeSummaryProjectionStore(path=str(store_path))
            raw_re = next(iter(reopened._summaries.values()))
            raw_dec4 = next(r for r in raw_re[prs.ROWS_KEY] if r["as_of"] == dec4.isoformat())
            assert "_policy_failed_at" not in raw_dec4, (err_time, [e["event_id"] for e in perm])
            served = reopened.get("rt-3252fa75")
            by_day = {r["as_of"]: r for r in served["pool_risk_snapshots"]}
            dec4_row = by_day[dec4.isoformat()]
            label = (err_time, [e["event_id"] for e in perm])
            assert dec4_row["policy_ref"]["risk_policy_version"] == "2.0", label
            assert dec4_row["drawdown_limit"] is None, label
            assert dec4_row["gross_limit"] == 0.15, label
            assert "policy_unavailable" not in dec4_row, label
            health, verdict = _eval_served_verdict(served, days[-1])
            assert health["gross_utilisation"]["status"] == "known", label
            assert health["drawdown_utilisation"]["status"] == "unknown", label
            assert verdict["status"] == "pending", (label, verdict)
            assert verdict["pending"] == ["pool_health_drawdown_limit_pending:rows=14/20"], (label, verdict)
            assert verdict["failures"] == [], (label, verdict)
            if ref_obs is None:
                ref_obs = obs_sig(served)
            else:
                assert obs_sig(served) == ref_obs, label
            reopened.project_event(copy.deepcopy(next_hb))
            served_next = reopened.get("rt-3252fa75")
            by_day_next = {r["as_of"]: r for r in served_next["pool_risk_snapshots"]}
            assert by_day_next[dec28.isoformat()]["drawdown_limit"] == 0.05, label
            assert _eval_served_verdict(served_next, dec28)[1]["status"] == "pending", label

    # 2. Mid-sequence disk reopen specifically for H, E, R ordering.
    mid_path = tmp_path / "r8_f1_mid_HER.json"
    err_0545 = _idle_err_snapshot(dec4, created="2026-12-04T05:45:00Z", event_id="err-dec4-0545", fill_count=0)
    s_mid = RuntimeSummaryProjectionStore(path=str(mid_path))
    for ev in base_events:
        s_mid.project_event(copy.deepcopy(ev))
    s_mid.project_event(copy.deepcopy(hb_ev))
    s_mid.project_event(copy.deepcopy(err_0545))
    s_mid_re = RuntimeSummaryProjectionStore(path=str(mid_path))
    raw_mid = s_mid_re.project_event(copy.deepcopy(res_ev))
    raw_mid_dec4 = next(r for r in raw_mid[prs.ROWS_KEY] if r["as_of"] == dec4.isoformat())
    assert "_policy_failed_at" not in raw_mid_dec4
    served_mid = s_mid_re.get("rt-3252fa75")
    assert "policy_unavailable" not in {r["as_of"]: r for r in served_mid["pool_risk_snapshots"]}[dec4.isoformat()]
    assert _eval_served_verdict(served_mid, days[-1])[1]["status"] == "pending"
    assert _eval_served_verdict(served_mid, days[-1])[1]["pending"] == ["pool_health_drawdown_limit_pending:rows=14/20"]

    # 3. Genuine later failure (06:15Z and 06:45Z > 06:00Z) retains exact failure timestamp (not 06:30Z).
    for late_time in ("06:15:00Z", "06:45:00Z"):
        err_late = _idle_err_snapshot(
            dec4, created=f"2026-12-04T{late_time}", event_id=f"err-dec4-{late_time[:5].replace(':', '')}", fill_count=0
        )
        for idx, perm in enumerate(itertools.permutations([err_late, res_ev, hb_ev])):
            store = RuntimeSummaryProjectionStore(path=str(tmp_path / f"r8_f1_late_{late_time[:2]}_{idx}.json"))
            for ev in base_events:
                store.project_event(copy.deepcopy(ev))
            for ev in perm:
                store.project_event(copy.deepcopy(ev))
            served = store.get("rt-3252fa75")
            dec4_row = {r["as_of"]: r for r in served["pool_risk_snapshots"]}[dec4.isoformat()]
            label = (late_time, [e["event_id"] for e in perm])
            assert dec4_row["policy_ref"]["risk_policy_version"] == "2.0", label
            assert dec4_row["policy_unavailable"] == {
                "reason": "RiskPolicyError",
                "observed_at": f"2026-12-04T{late_time}",
            }, label
            assert _eval_served_verdict(served, days[-1])[1]["status"] == "failed", label

    # 4. Missing-limit refusal (E + H without R) keeps exact _policy_failed_at separate from _observed_at.
    # Plain heartbeat reuses cached account facts and must NOT stamp 06:30:00Z as measurement time.
    for order_name, pair in (("E_then_H", (err_0545, hb_ev)), ("H_then_E", (hb_ev, err_0545))):
        p = tmp_path / f"r8_f1_refusal_{order_name}.json"
        store = RuntimeSummaryProjectionStore(path=str(p))
        for ev in base_events:
            store.project_event(copy.deepcopy(ev))
        for ev in pair:
            store.project_event(copy.deepcopy(ev))
        reopened = RuntimeSummaryProjectionStore(path=str(p))
        raw_dec4 = next(
            r for r in next(iter(reopened._summaries.values()))[prs.ROWS_KEY] if r["as_of"] == dec4.isoformat()
        )
        assert raw_dec4["_policy_failed_at"] == "2026-12-04T05:45:00Z", order_name
        assert raw_dec4["_observed_at"] == "2026-12-04T05:45:00Z", order_name
        served = reopened.get("rt-3252fa75")
        dec4_row = {r["as_of"]: r for r in served["pool_risk_snapshots"]}[dec4.isoformat()]
        assert dec4_row["drawdown_limit"] is None and dec4_row["gross_limit"] is None, order_name
        assert dec4_row["policy_ref"] == {"unavailable_reason": "RiskPolicyError"}, order_name
        assert "policy_unavailable" not in dec4_row, order_name
        assert _eval_served_verdict(served, days[-1])[1]["status"] == "failed", order_name

    # Heartbeat carrying fresh account_facts at 06:30:00Z stamps its own measurement time independently of _policy_failed_at.
    hb_acct_0630 = _flat_binding_heartbeat(
        dec4, created="2026-12-04T06:30:00Z", event_id="hb-dec4-acct-0630", binding="rtb-paper-001",
        cash=100000.0, fill_count=0,
    )
    hb_acct_0630["metadata"]["account_facts"]["initial_cash"] = 100000.0
    for order_name, pair in (("E_then_H_acct", (err_0545, hb_acct_0630)), ("H_acct_then_E", (hb_acct_0630, err_0545))):
        p = tmp_path / f"r8_f1_refusal_{order_name}.json"
        store = RuntimeSummaryProjectionStore(path=str(p))
        for ev in base_events:
            store.project_event(copy.deepcopy(ev))
        for ev in pair:
            store.project_event(copy.deepcopy(ev))
        reopened = RuntimeSummaryProjectionStore(path=str(p))
        raw_dec4 = next(
            r for r in next(iter(reopened._summaries.values()))[prs.ROWS_KEY] if r["as_of"] == dec4.isoformat()
        )
        assert raw_dec4["_policy_failed_at"] == "2026-12-04T05:45:00Z", order_name
        assert raw_dec4["_observed_at"] == "2026-12-04T06:30:00Z", order_name
        served = reopened.get("rt-3252fa75")
        dec4_row = {r["as_of"]: r for r in served["pool_risk_snapshots"]}[dec4.isoformat()]
        assert dec4_row["drawdown_limit"] is None and dec4_row["gross_limit"] is None, order_name
        assert dec4_row["policy_ref"] == {"unavailable_reason": "RiskPolicyError"}, order_name
        assert "policy_unavailable" not in dec4_row, order_name
        assert _eval_served_verdict(served, days[-1])[1]["status"] == "failed", order_name


def test_r8_dec24_equal_fill_heartbeat_preserves_cash_and_independent_timestamps(tmp_path):
    """Codex PR #9365 R8 finding (2A): E,H,R converges on H cash=99500/drawdown=0.005 without timestamp aliasing."""
    days = _trading_days_nov27_dec24()
    prior_days, dec24 = days[:-1], days[-1]
    dec28 = date(2026, 12, 28)
    prior_events = [
        _v3_idle_snapshot(d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"rss-{d}", cash=100000.0, fill_count=1)
        for d in prior_days
    ]
    err_ev = _idle_err_snapshot(dec24, created="2026-12-24T05:45:00Z", event_id="err-dec24-0545", cash=100000.0, fill_count=1)
    res_ev = _v3_idle_snapshot(dec24, created="2026-12-24T06:00:00Z", event_id="rss-dec24-v3-0600", cash=100000.0, fill_count=1)
    hb_ev = _flat_binding_heartbeat(
        dec24, created="2026-12-24T06:30:00Z", event_id="hb-dec24-0630", binding="rtb-paper-001",
        cash=99500.0, fill_count=1,
    )
    hb_ev["metadata"]["account_facts"]["initial_cash"] = 100000.0
    next_hb = _plain_hb(dec28, created="2026-12-28T06:00:00Z", event_id="hb-dec28-0600")

    # 1. All 6 permutations + disk reopen + next trading day plain heartbeat.
    for idx, perm in enumerate(itertools.permutations([err_ev, res_ev, hb_ev])):
        p = tmp_path / f"r8_f2a_{idx}.json"
        store = RuntimeSummaryProjectionStore(path=str(p))
        for ev in prior_events:
            store.project_event(copy.deepcopy(ev))
        for ev in perm:
            store.project_event(copy.deepcopy(ev))
        reopened = RuntimeSummaryProjectionStore(path=str(p))
        raw = next(iter(reopened._summaries.values()))
        label = [e["event_id"] for e in perm]
        assert raw[prs.ACCOUNT_KEY]["cash"] == 99500.0, label
        assert raw[prs.ACCOUNT_KEY]["initial_cash"] == 100000.0, label
        assert raw[prs.ACCOUNT_OBSERVED_AT_KEY] == "2026-12-24T06:30:00Z", label
        served = reopened.get("rt-3252fa75")
        dec24_row = served["pool_risk_snapshots"][-1]
        assert dec24_row["as_of"] == dec24.isoformat(), label
        assert dec24_row["cash"] == 99500.0, label
        assert dec24_row["equity"] == 99500.0, label
        assert dec24_row["drawdown_pct"] == pytest.approx(0.005), label
        assert dec24_row["drawdown_limit"] == 0.05, label
        assert dec24_row["drawdown_utilisation"] == pytest.approx(0.1), label
        assert "policy_unavailable" not in dec24_row, label
        health, verdict = _eval_served_verdict(served, dec24)
        assert health["drawdown_utilisation"]["status"] == "known", label
        assert health["drawdown_utilisation"]["value"] == pytest.approx(0.005), label
        assert verdict["status"] == "passed", (label, verdict)

        reopened.project_event(copy.deepcopy(next_hb))
        served_next = reopened.get("rt-3252fa75")
        dec28_row = served_next["pool_risk_snapshots"][-1]
        assert dec28_row["as_of"] == dec28.isoformat(), label
        assert dec28_row["cash"] == 99500.0, label
        assert dec28_row["drawdown_pct"] == pytest.approx(0.005), label
        assert dec28_row["drawdown_limit"] == 0.05, label
        assert _eval_served_verdict(served_next, dec28)[1]["status"] == "passed", label

    # 2. Genuine mid-sequence later failure (06:15Z between R=06:00Z and H=06:30Z) preserves H cash and exact error time.
    err_mid = _idle_err_snapshot(dec24, created="2026-12-24T06:15:00Z", event_id="err-dec24-0615", cash=100000.0, fill_count=1)
    for idx, perm in enumerate(itertools.permutations([res_ev, err_mid, hb_ev])):
        store = RuntimeSummaryProjectionStore(path=str(tmp_path / f"r8_f2a_mid_{idx}.json"))
        for ev in prior_events:
            store.project_event(copy.deepcopy(ev))
        for ev in perm:
            store.project_event(copy.deepcopy(ev))
        served = store.get("rt-3252fa75")
        dec24_row = served["pool_risk_snapshots"][-1]
        label = [e["event_id"] for e in perm]
        assert dec24_row["cash"] == 99500.0, label
        assert dec24_row["drawdown_pct"] == pytest.approx(0.005), label
        assert dec24_row["drawdown_limit"] == 0.05, label
        assert dec24_row["policy_unavailable"] == {
            "reason": "RiskPolicyError",
            "observed_at": "2026-12-24T06:15:00Z",
        }, label

    # 3. Missing-limit refusal (E + H without R) preserves H cash=99500 while refusing limits.
    for order_name, pair in (("E_then_H", (err_ev, hb_ev)), ("H_then_E", (hb_ev, err_ev))):
        p = tmp_path / f"r8_f2a_refusal_{order_name}.json"
        store = RuntimeSummaryProjectionStore(path=str(p))
        for ev in prior_events:
            store.project_event(copy.deepcopy(ev))
        for ev in pair:
            store.project_event(copy.deepcopy(ev))
        reopened = RuntimeSummaryProjectionStore(path=str(p))
        served = reopened.get("rt-3252fa75")
        dec24_row = served["pool_risk_snapshots"][-1]
        assert dec24_row["cash"] == 99500.0, order_name
        assert dec24_row["drawdown_pct"] == pytest.approx(0.005), order_name
        assert dec24_row["drawdown_limit"] is None, order_name
        assert dec24_row["policy_ref"] == {"unavailable_reason": "RiskPolicyError"}, order_name
        assert _eval_served_verdict(served, dec24)[1]["status"] == "failed", order_name


def test_r8_dec4_equal_fill_account_facts_do_not_regress_across_permutations(tmp_path):
    """Codex PR #9365 R8 finding (2B): delayed equal-fill events never regress ACCOUNT_KEY cash."""
    days = _trading_days_nov27_dec24()
    prior_days = [d for d in days if d < date(2026, 12, 4)]
    dec4, dec7 = date(2026, 12, 4), date(2026, 12, 7)
    prior_events = [
        _v2_idle_snapshot(d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"rss-{d}", cash=100000.0, fill_count=1)
        for d in prior_days
    ]
    err_ev = _idle_err_snapshot(dec4, created="2026-12-04T05:45:00Z", event_id="err-dec4-0545", cash=100000.0, fill_count=1)
    res_ev = _v2_idle_snapshot(dec4, created="2026-12-04T06:00:00Z", event_id="rss-dec4-v2-0600", cash=100000.0, fill_count=1)
    hb_ev = _flat_binding_heartbeat(
        dec4, created="2026-12-04T06:30:00Z", event_id="hb-dec4-0630", binding="rtb-paper-001",
        cash=99500.0, fill_count=1,
    )
    hb_ev["metadata"]["account_facts"]["initial_cash"] = 100000.0
    dec7_hb = _plain_hb(dec7, created="2026-12-07T06:00:00Z", event_id="hb-dec7-0600")

    for idx, perm in enumerate(itertools.permutations([err_ev, res_ev, hb_ev])):
        p = tmp_path / f"r8_f2b_{idx}.json"
        store = RuntimeSummaryProjectionStore(path=str(p))
        for ev in prior_events:
            store.project_event(copy.deepcopy(ev))
        for ev in perm:
            store.project_event(copy.deepcopy(ev))
        reopened = RuntimeSummaryProjectionStore(path=str(p))
        raw = next(iter(reopened._summaries.values()))
        label = [e["event_id"] for e in perm]
        assert raw[prs.ACCOUNT_KEY]["cash"] == 99500.0, label
        assert raw[prs.ACCOUNT_KEY]["initial_cash"] == 100000.0, label
        assert raw[prs.ACCOUNT_OBSERVED_AT_KEY] == "2026-12-04T06:30:00Z", label
        served_dec4 = reopened.get("rt-3252fa75")
        dec4_row = {r["as_of"]: r for r in served_dec4["pool_risk_snapshots"]}[dec4.isoformat()]
        assert dec4_row["cash"] == 99500.0, label
        assert dec4_row["drawdown_pct"] == pytest.approx(0.005), label
        assert dec4_row["policy_ref"]["risk_policy_version"] == "2.0", label
        assert "policy_unavailable" not in dec4_row, label

        reopened.project_event(copy.deepcopy(dec7_hb))
        served_dec7 = reopened.get("rt-3252fa75")
        dec7_row = {r["as_of"]: r for r in served_dec7["pool_risk_snapshots"]}[dec7.isoformat()]
        assert dec7_row["cash"] == 99500.0, label
        assert dec7_row["equity"] == 99500.0, label
        assert dec7_row["drawdown_pct"] == pytest.approx(0.005), label

    # Rollover helper clears ACCOUNT_OBSERVED_AT_KEY when ACCOUNT_KEY is cleared.
    rollover_current = {
        prs.ACCOUNT_KEY: {"initial_cash": 100000.0, "cash": 99500.0, "fill_count": 1, "as_of": "2026-12-04"},
        prs.ACCOUNT_OBSERVED_AT_KEY: "2026-12-04T06:30:00Z",
    }
    rollover_current.pop(prs.ACCOUNT_KEY)
    prs._reset_stale_policy_meta_if_cleared(rollover_current)
    assert prs.ACCOUNT_OBSERVED_AT_KEY not in rollover_current


def test_r9_delayed_account_facts_beat_plain_heartbeat_cached_cash(tmp_path):
    """Codex PR #9365 R9 P1: plain heartbeat reusing cached cash never beats a fresh account observation."""
    days = _trading_days_nov27_dec24()
    prior_days, dec24 = days[:-1], days[-1]
    prior_events = [
        _v3_idle_snapshot(d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"rss-{d}", cash=100000.0, fill_count=1)
        for d in prior_days
    ]
    plain_b = _plain_hb(dec24, created="2026-12-24T06:30:00Z", event_id="hb-dec24-0630")

    def _run_pair(tag: str, ev_a: dict, ev_b: dict, *, order: str, reopen_between: bool, strip_legacy: bool):
        p = tmp_path / f"r9_{tag}_{order}_{int(reopen_between)}_{int(strip_legacy)}.json"
        store = RuntimeSummaryProjectionStore(path=str(p))
        for ev in prior_events:
            store.project_event(copy.deepcopy(ev))
        if strip_legacy:
            store = _reopen_stripped_summary(
                store,
                p,
                row_keys=("_observed_at", "_account_fill_count"),
                summary_keys=(prs.ACCOUNT_OBSERVED_AT_KEY,),
            )
        seq = (ev_a, ev_b) if order == "AB" else (ev_b, ev_a)
        store.project_event(copy.deepcopy(seq[0]))
        if reopen_between:
            store = RuntimeSummaryProjectionStore(path=str(p))
        store.project_event(copy.deepcopy(seq[1]))
        reopened = RuntimeSummaryProjectionStore(path=str(p))
        raw = next(iter(reopened._summaries.values()))
        raw_dec24 = next(r for r in raw[prs.ROWS_KEY] if r["as_of"] == dec24.isoformat())
        served = reopened.get("rt-3252fa75")
        return raw, raw_dec24, served

    def _row_sig(rows: list[dict]) -> list[dict]:
        return [{k: v for k, v in r.items() if k not in ("revision", "previous_digest")} for r in rows]

    # 1. Increased fill count (cash=94000, fc=2): AB and BA, with/without mid-sequence disk reopen.
    inc_a = _v3_idle_snapshot(dec24, created="2026-12-24T06:00:00Z", event_id="rss-dec24-94000-fc2", cash=94000.0, fill_count=2)
    ref_inc_served = None
    for order in ("AB", "BA"):
        for reopen_between in (False, True):
            raw, raw_dec24, served = _run_pair(
                "inc", inc_a, plain_b, order=order, reopen_between=reopen_between, strip_legacy=False
            )
            label = (order, reopen_between)
            assert raw[prs.ACCOUNT_KEY]["cash"] == 94000.0, label
            assert raw[prs.ACCOUNT_OBSERVED_AT_KEY] == "2026-12-24T06:00:00Z", label
            assert raw_dec24["_observed_at"] == "2026-12-24T06:00:00Z", label
            assert raw_dec24["_account_fill_count"] == 2, label
            row = served["pool_risk_snapshots"][-1]
            assert not any(k.startswith("_") for k in row), label
            assert row["as_of"] == dec24.isoformat(), label
            assert row["cash"] == 94000.0, label
            assert row["equity"] == 94000.0, label
            assert row["drawdown_pct"] == pytest.approx(0.06), label
            assert row["drawdown_limit"] == 0.05, label
            assert row["drawdown_utilisation"] == pytest.approx(1.2), label
            assert row["ladder_state"] == "reduce_only", label
            health, verdict = _eval_served_verdict(served, dec24)
            assert health["drawdown_utilisation"] == {"status": "known", "value": pytest.approx(0.06), "reason": None}, label
            assert verdict["status"] == "passed", (label, verdict)
            if ref_inc_served is None:
                ref_inc_served = (_row_sig(served["pool_risk_snapshots"]), served["pool_observations"], health)
            else:
                assert (_row_sig(served["pool_risk_snapshots"]), served["pool_observations"], health) == ref_inc_served, label

    # 2. Equal fill count (cash=99500, fc=1): AB and BA, with/without mid-sequence disk reopen.
    eq_a = _v3_idle_snapshot(dec24, created="2026-12-24T06:00:00Z", event_id="rss-dec24-99500-fc1", cash=99500.0, fill_count=1)
    ref_eq_served = None
    for order in ("AB", "BA"):
        for reopen_between in (False, True):
            raw, raw_dec24, served = _run_pair(
                "eq", eq_a, plain_b, order=order, reopen_between=reopen_between, strip_legacy=False
            )
            label = (order, reopen_between)
            assert raw[prs.ACCOUNT_KEY]["cash"] == 99500.0, label
            assert raw[prs.ACCOUNT_OBSERVED_AT_KEY] == "2026-12-24T06:00:00Z", label
            assert raw_dec24["_observed_at"] == "2026-12-24T06:00:00Z", label
            assert raw_dec24["_account_fill_count"] == 1, label
            row = served["pool_risk_snapshots"][-1]
            assert not any(k.startswith("_") for k in row), label
            assert row["as_of"] == dec24.isoformat(), label
            assert row["cash"] == 99500.0, label
            assert row["equity"] == 99500.0, label
            assert row["drawdown_pct"] == pytest.approx(0.005), label
            assert row["drawdown_limit"] == 0.05, label
            assert row["drawdown_utilisation"] == pytest.approx(0.1), label
            assert row["ladder_state"] == "normal", label
            health, verdict = _eval_served_verdict(served, dec24)
            assert health["drawdown_utilisation"] == {"status": "known", "value": pytest.approx(0.005), "reason": None}, label
            assert verdict["status"] == "passed", (label, verdict)
            if ref_eq_served is None:
                ref_eq_served = (_row_sig(served["pool_risk_snapshots"]), served["pool_observations"], health)
            else:
                assert (_row_sig(served["pool_risk_snapshots"]), served["pool_observations"], health) == ref_eq_served, label

    # 3. Legacy summary upgrade (missing ACCOUNT_OBSERVED_AT_KEY, _observed_at, _account_fill_count).
    for tag, ev_a, exp_cash, exp_dd, exp_util, exp_ladder in (
        ("leg_inc", inc_a, 94000.0, 0.06, 1.2, "reduce_only"),
        ("leg_eq", eq_a, 99500.0, 0.005, 0.1, "normal"),
    ):
        raw, raw_dec24, served = _run_pair(
            tag, ev_a, plain_b, order="BA", reopen_between=True, strip_legacy=True
        )
        assert raw[prs.ACCOUNT_KEY]["cash"] == exp_cash, tag
        assert raw[prs.ACCOUNT_OBSERVED_AT_KEY] == "2026-12-24T06:00:00Z", tag
        assert raw_dec24["_observed_at"] == "2026-12-24T06:00:00Z", tag
        row = served["pool_risk_snapshots"][-1]
        assert row["cash"] == exp_cash, tag
        assert row["drawdown_pct"] == pytest.approx(exp_dd), tag
        assert row["drawdown_limit"] == 0.05, tag
        assert row["drawdown_utilisation"] == pytest.approx(exp_util), tag
        assert row["ladder_state"] == exp_ladder, tag
        health, verdict = _eval_served_verdict(served, dec24)
        assert health["drawdown_utilisation"] == {"status": "known", "value": pytest.approx(exp_dd), "reason": None}, tag
        assert verdict["status"] == "passed", (tag, verdict)

    # 4. Retained R8 guard: genuine newer account_facts wins across all 6 permutations.
    old_a = _v3_idle_snapshot(dec24, created="2026-12-24T06:00:00Z", event_id="rss-dec24-old-100000", cash=100000.0, fill_count=1)
    newer_h = _flat_binding_heartbeat(
        dec24, created="2026-12-24T06:15:00Z", event_id="hb-dec24-new-94000", binding="rtb-paper-001",
        cash=94000.0, fill_count=2,
    )
    newer_h["metadata"]["account_facts"]["initial_cash"] = 100000.0
    for idx, perm in enumerate(itertools.permutations([old_a, newer_h, plain_b])):
        p = tmp_path / f"r9_guard_newer_acc_{idx}.json"
        store = RuntimeSummaryProjectionStore(path=str(p))
        for ev in prior_events:
            store.project_event(copy.deepcopy(ev))
        for ev in perm:
            store.project_event(copy.deepcopy(ev))
        reopened = RuntimeSummaryProjectionStore(path=str(p))
        raw = next(iter(reopened._summaries.values()))
        raw_dec24 = next(r for r in raw[prs.ROWS_KEY] if r["as_of"] == dec24.isoformat())
        served = reopened.get("rt-3252fa75")
        label = [e["event_id"] for e in perm]
        assert raw_dec24["_observed_at"] == "2026-12-24T06:15:00Z", label
        row = served["pool_risk_snapshots"][-1]
        assert row["cash"] == 94000.0, label
        assert row["drawdown_pct"] == pytest.approx(0.06), label
        assert row["drawdown_utilisation"] == pytest.approx(1.2), label
        assert row["ladder_state"] == "reduce_only", label
        health, verdict = _eval_served_verdict(served, dec24)
        assert health["drawdown_utilisation"] == {"status": "known", "value": pytest.approx(0.06), "reason": None}, label
        assert verdict["status"] == "passed", (label, verdict)

    # 5. Retained R8 guard: genuine later failure preserves newer cash and exact error time across all 6 permutations.
    err_late = _idle_err_snapshot(dec24, created="2026-12-24T06:15:00Z", event_id="err-dec24-0615", cash=100000.0, fill_count=1)
    for idx, perm in enumerate(itertools.permutations([inc_a, err_late, plain_b])):
        p = tmp_path / f"r9_guard_late_err_{idx}.json"
        store = RuntimeSummaryProjectionStore(path=str(p))
        for ev in prior_events:
            store.project_event(copy.deepcopy(ev))
        for ev in perm:
            store.project_event(copy.deepcopy(ev))
        served = store.get("rt-3252fa75")
        row = served["pool_risk_snapshots"][-1]
        label = [e["event_id"] for e in perm]
        assert row["cash"] == 94000.0, label
        assert row["drawdown_pct"] == pytest.approx(0.06), label
        assert row["ladder_state"] == "reduce_only", label
        assert row["policy_unavailable"] == {
            "reason": "RiskPolicyError",
            "observed_at": "2026-12-24T06:15:00Z",
        }, label

    # 6. Retained R8 guard: missing-limit refusal preserves fresh cash while refusing limits in both orders.
    err_only = _idle_err_snapshot(dec24, created="2026-12-24T05:45:00Z", event_id="err-dec24-0545-94000", cash=94000.0, fill_count=2)
    for order_name, pair in (("E_then_B", (err_only, plain_b)), ("B_then_E", (plain_b, err_only))):
        p = tmp_path / f"r9_guard_refusal_{order_name}.json"
        store = RuntimeSummaryProjectionStore(path=str(p))
        for ev in prior_events:
            store.project_event(copy.deepcopy(ev))
        for ev in pair:
            store.project_event(copy.deepcopy(ev))
        reopened = RuntimeSummaryProjectionStore(path=str(p))
        served = reopened.get("rt-3252fa75")
        row = served["pool_risk_snapshots"][-1]
        assert row["cash"] == 94000.0, order_name
        assert row["drawdown_pct"] == pytest.approx(0.06), order_name
        assert row["drawdown_limit"] is None, order_name
        assert row["ladder_state"] is None, order_name
        assert row["policy_ref"] == {"unavailable_reason": "RiskPolicyError"}, order_name
        assert _eval_served_verdict(served, dec24)[1]["status"] == "failed", order_name


@pytest.mark.parametrize("b_kind", ["stale_snapshot", "older_revision_snapshot", "plain_heartbeat"])
@pytest.mark.parametrize("fills", [1, 2])
@pytest.mark.parametrize("cash", [94000.0, 99500.0])
@pytest.mark.parametrize("order", ["AB", "BA"])
def test_r10_pre_close_account_fact_wins_over_stale_post_close_event(tmp_path, b_kind, cash, fills, order):
    """Codex PR #9365 R10 P1: a 05:29Z account fact and a 06:30Z event converge, with a reload between them."""
    days = _trading_days_nov27_dec24()
    dec24 = days[-1]
    path = tmp_path / "r10.json"
    store = RuntimeSummaryProjectionStore(path=str(path))
    for d in days[:-1]:
        store.project_event(_v3_idle_snapshot(
            d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"rss-{d}", cash=100000.0, fill_count=1))
    a = _v3_idle_snapshot(dec24, created="2026-12-24T05:29:00Z", event_id="rss-a", cash=cash, fill_count=fills)
    if b_kind == "plain_heartbeat":
        b = _plain_hb(dec24, created="2026-12-24T06:30:00Z", event_id="hb-b")
    else:
        b = _v3_idle_snapshot(dec24, created="2026-12-24T06:30:00Z", event_id="rss-b", cash=100000.0, fill_count=1)
        if fills == 2 or b_kind == "older_revision_snapshot":  # an older ledger revision published later
            b["metadata"]["account_facts"]["ledger_revision"] = a["metadata"]["account_facts"]["ledger_revision"] - 1
    first, second = (a, b) if order == "AB" else (b, a)
    store.project_event(copy.deepcopy(first))
    if order == "AB":  # a pre-close event never creates the close row
        raw = next(iter(store._summaries.values()))
        assert all(r["as_of"] != dec24.isoformat() for r in raw[prs.ROWS_KEY])
    store = RuntimeSummaryProjectionStore(path=str(path))
    store.project_event(copy.deepcopy(second))

    reopened = RuntimeSummaryProjectionStore(path=str(path))
    raw = next(iter(reopened._summaries.values()))
    raw_row = next(r for r in raw[prs.ROWS_KEY] if r["as_of"] == dec24.isoformat())
    served = reopened.get("rt-3252fa75")
    assert not {prs.ACCOUNT_OBSERVED_AT_KEY, prs.POLICY_RESOLVED_AT_KEY, prs.POLICY_RESOLVED_DAY_KEY,
                prs.POLICY_HISTORY_KEY} & set(served)
    row = served["pool_risk_snapshots"][-1]
    # The ledger revision orders publications (B's is higher only in the genuine stale_snapshot, fills=1 case);
    # a heartbeat measures nothing.
    newer_b = b_kind == "stale_snapshot" and fills == 1
    exp_cash = 100000.0 if newer_b else cash
    exp_dd = round((100000.0 - exp_cash) / 100000.0, 10)
    assert raw["ledger_book"]["account_facts"]["cash"] == raw[prs.ACCOUNT_KEY]["cash"] == exp_cash
    assert raw_row["_account_fill_count"] == raw[prs.ACCOUNT_KEY]["fill_count"] == fills
    assert raw_row["_observed_at"] == raw[prs.ACCOUNT_OBSERVED_AT_KEY]
    assert (row["as_of"], row["cash"], row["equity"]) == (dec24.isoformat(), exp_cash, exp_cash)
    assert row["drawdown_pct"] == pytest.approx(exp_dd)
    assert row["drawdown_limit"] == 0.05
    assert row["drawdown_utilisation"] == pytest.approx(exp_dd / 0.05)
    assert row["ladder_state"] == ("reduce_only" if exp_dd > 0.05 else "normal")
    health, verdict = _eval_served_verdict(served, dec24)
    assert health["drawdown_utilisation"]["value"] == pytest.approx(exp_dd)
    assert verdict["status"] == "passed", verdict


def test_r10_delayed_pre_close_account_fact_never_overrides_owner_valuation_or_later_day(tmp_path):
    """The delayed correction touches only its own day's rank-1 row."""
    day, nxt = date(2026, 12, 23), date(2026, 12, 24)
    store = make(tmp_path)
    for d in (day, nxt):
        store.project_event(_v3_idle_snapshot(
            d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"rss-{d}", cash=100000.0, fill_count=1))
    late = _v3_idle_snapshot(day, created=f"{day.isoformat()}T05:29:00Z", event_id="late", cash=94000.0, fill_count=1)
    # Saved after that day's 06:00Z publication and before the next day's: newest for ``day`` only.
    seen = _v3_idle_snapshot(day, created=f"{day.isoformat()}T06:00:00Z", event_id="seen", fill_count=1)
    late["metadata"]["account_facts"]["ledger_revision"] = seen["metadata"]["account_facts"]["ledger_revision"] + 1
    raw = next(iter(store._summaries.values()))
    owner_rows = copy.deepcopy(raw[prs.ROWS_KEY])
    for r in owner_rows:
        r["_rank"] = 2
    proven = copy.deepcopy(raw)
    prs._record_account(proven, prs._account_record(late["metadata"]["account_facts"], late["created_at"]))
    assert prs._reconcile_account_rows(
        proven, owner_rows, pool_id=owner_rows[0]["pool_id"], from_day=day.isoformat()) == []
    assert [r["cash"] for r in owner_rows] == [100000.0, 100000.0]

    store.project_event(late)
    rows = {r["as_of"]: r for r in store.get("rt-3252fa75")["pool_risk_snapshots"]}
    assert rows[day.isoformat()]["cash"] == 94000.0
    assert rows[nxt.isoformat()]["cash"] == 100000.0


def test_r11_no_rows_served_view_hides_internal_bookkeeping(tmp_path):
    """Codex PR #9365 R11 P2: one pre-close snapshot, no close row yet, before and after a reload."""
    path = tmp_path / "r11.json"
    store = RuntimeSummaryProjectionStore(path=str(path))
    store.project_event(_v3_idle_snapshot(
        date(2026, 12, 24), created="2026-12-24T05:29:00Z", event_id="rss-a", cash=94000.0, fill_count=1))
    internal = {prs.ACCOUNT_OBSERVED_AT_KEY, prs.POLICY_RESOLVED_AT_KEY, prs.POLICY_RESOLVED_DAY_KEY,
                prs.POLICY_HISTORY_KEY, prs.ACCOUNT_REVISION_KEY}
    for current in (store, RuntimeSummaryProjectionStore(path=str(path))):
        served = current.get("rt-3252fa75")
        assert not served.get("pool_risk_snapshots")
        assert not internal & set(served)


def _r12_event(day: date, clock: str, event_id: str, *, cash: float, revision: int):
    ev = _v3_idle_snapshot(
        day, created=f"{day.isoformat()}T{clock}Z", event_id=event_id, cash=cash, fill_count=1
    )
    ev["metadata"]["account_facts"]["ledger_revision"] = revision
    return ev


@pytest.mark.parametrize("real_update", [False, True])
def test_r12_legacy_cache_without_revision_is_protected_by_ledger_book(tmp_path, real_update):
    """R12 finding 1: a summary stored before revisions were cached keeps the official book's account."""
    days = _trading_days_nov27_dec24()
    dec24 = days[-1]
    store = RuntimeSummaryProjectionStore(path=str(tmp_path / "s.json"))
    for i, d in enumerate(days[:-1]):
        store.project_event(_r12_event(d, "06:00:00", f"rss-{d}", cash=100000.0, revision=i + 1))
    store.project_event(_r12_event(dec24, "05:29:00", "a", cash=94000.0, revision=21))
    store = _reopen_stripped_summary(
        store,
        tmp_path / "legacy.json",
        row_keys=("_account_revision", "_account_fill_count"),
        summary_keys=(prs.ACCOUNT_REVISION_KEY, prs.ACCOUNT_OBSERVED_AT_KEY),
    )
    cash, revision = (100000.0, 22) if real_update else (100000.0, 20)
    store.project_event(_r12_event(dec24, "06:30:00", "b", cash=cash, revision=revision))
    store = RuntimeSummaryProjectionStore(path=str(tmp_path / "legacy.json"))
    store.project_event(_plain_hb(dec24, created=f"{dec24.isoformat()}T07:00:00Z", event_id="hb"))
    served = store.get("rt-3252fa75")
    row = served["pool_risk_snapshots"][-1]
    health, _ = _eval_served_verdict(served, dec24)
    if real_update:
        assert (row["equity"], row["ladder_state"]) == (100000.0, "normal")
    else:
        assert (row["equity"], row["ladder_state"]) == (94000.0, "reduce_only")
        assert row["drawdown_pct"] == pytest.approx(0.06)
        assert health["drawdown_utilisation"]["value"] == pytest.approx(0.06)


@pytest.mark.parametrize("order", ["".join(p) for p in itertools.permutations("ABC")])
def test_r12_same_day_book_order_survives_next_day_refresh(tmp_path, order):
    """R12 finding 2: an equal-value refresh on the next day never lets an older same-day revision win."""
    days = _trading_days_nov27_dec24()
    dec23, dec24 = days[-2], days[-1]
    store = RuntimeSummaryProjectionStore(path=str(tmp_path / "s.json"))
    for i, d in enumerate(days[:-2]):
        store.project_event(_r12_event(d, "06:00:00", f"rss-{d}", cash=100000.0, revision=i + 1))
    events = {
        "A": _r12_event(dec23, "05:29:00", "a", cash=94000.0, revision=21),
        "B": _r12_event(dec23, "06:30:00", "b", cash=100000.0, revision=20),
        "C": _r12_event(dec24, "06:00:00", "c", cash=94000.0, revision=22),
    }
    for name in order:
        store = RuntimeSummaryProjectionStore(path=str(tmp_path / "s.json"))
        store.project_event(copy.deepcopy(events[name]))
    served = RuntimeSummaryProjectionStore(path=str(tmp_path / "s.json")).get("rt-3252fa75")
    by_day = {r["as_of"]: r for r in served["pool_risk_snapshots"]}
    for d in (dec23, dec24):
        row = by_day[d.isoformat()]
        assert (row["equity"], row["ladder_state"]) == (94000.0, "reduce_only"), d
        assert row["drawdown_pct"] == pytest.approx(0.06), d
    health, _ = _eval_served_verdict(served, dec24)
    assert health["drawdown_utilisation"]["value"] == pytest.approx(0.12)


def _r13_history(tmp_path, days):
    """Flat book at cash 100000 for each of ``days``; ledger revisions 1..n."""
    path = str(tmp_path / "s.json")
    store = RuntimeSummaryProjectionStore(path=path)
    for i, d in enumerate(days):
        store.project_event(_r12_event(d, "06:00:00", f"rss-{d}", cash=100000.0, revision=i + 1))
    return path


def _r13_replay(path, events):
    """Project each event through a store reopened from disk, then read back."""
    for event in events:
        RuntimeSummaryProjectionStore(path=path).project_event(copy.deepcopy(event))
    return RuntimeSummaryProjectionStore(path=path).get("rt-3252fa75")


@pytest.mark.parametrize("fills", [1, 2])
@pytest.mark.parametrize("order", ["".join(p) for p in itertools.permutations("ABC")])
def test_r13_each_day_takes_its_own_newest_ledger_publication(tmp_path, order, fills):
    """A later day's cash never vouches for an earlier day, in any arrival order."""
    days = _trading_days_nov27_dec24()
    dec23, dec24 = days[-2], days[-1]
    path = _r13_history(tmp_path, days[:-2])
    events = {
        "A": _r12_event(dec23, "05:29:00", "a", cash=94000.0, revision=21),
        "B": _r12_event(dec23, "06:30:00", "b", cash=100000.0, revision=20),
        "C": _r12_event(dec24, "06:00:00", "c", cash=100000.0, revision=22),
    }
    for event in events.values():
        event["metadata"]["account_facts"]["fill_count"] = fills
    served = _r13_replay(path, [events[name] for name in order])
    by_day = {r["as_of"]: r for r in served["pool_risk_snapshots"]}
    assert len(by_day) == 20
    row = by_day[dec23.isoformat()]
    assert (row["cash"], row["equity"], row["ladder_state"]) == (94000.0, 94000.0, "reduce_only")
    assert row["drawdown_pct"] == pytest.approx(0.06)
    assert by_day[dec24.isoformat()]["cash"] == 100000.0
    health, verdict = _eval_served_verdict(served, dec24)
    assert health["drawdown_utilisation"]["value"] == pytest.approx(0.06)
    assert verdict["status"] == "passed", verdict


@pytest.mark.parametrize("carried", [False, True])
@pytest.mark.parametrize("kind", ["position", "unreadable", "unreadable_without_revision"])
@pytest.mark.parametrize("order", [("flat", "held"), ("held", "flat")])
def test_r13_later_flat_book_never_vouches_for_an_earlier_held_or_unreadable_day(tmp_path, order, kind, carried):
    """Dec 23 was not provably flat: 19 rows and pending, even if a heartbeat had already carried a row."""
    days = _trading_days_nov27_dec24()
    dec23, dec24 = days[-2], days[-1]
    path = _r13_history(tmp_path, days[:-2])
    held = _r12_event(dec23, "06:00:00", "held", cash=90000.0, revision=21)
    facts = held["metadata"]["account_facts"]
    if kind == "position":
        facts["positions"] = [{"symbol": "2330.TW", "quantity": 10.0, "average_cost": 1000.0}]
    else:
        facts.update(positions=None, unavailable_reason="ledger_book_unreadable")
    if kind == "unreadable_without_revision":
        facts.update(ledger_revision=None, cash=None, fill_count=None)
    events = {"held": held, "flat": _r12_event(dec24, "06:00:00", "flat", cash=100000.0, revision=22)}
    # ``carried``: a close row taken from Dec 22's book exists before Dec 23's own publication arrives.
    before = [_plain_hb(dec23, created=f"{dec23.isoformat()}T05:45:00Z", event_id="hb-carry")] if carried else []
    served = _r13_replay(path, before + [events[name] for name in order])
    by_day = {r["as_of"]: r for r in served["pool_risk_snapshots"]}
    assert dec23.isoformat() not in by_day
    assert len(by_day) == 19
    health, verdict = _eval_served_verdict(served, dec24)
    assert health["drawdown_utilisation"]["status"] == "unknown"
    assert verdict["status"] == "pending", verdict


def _r14_book(day: date, clock: str, event_id: str, *, cash: float, revision: int, fills: int, held: bool = False):
    ev = _r12_event(day, clock, event_id, cash=cash, revision=revision)
    facts = ev["metadata"]["account_facts"]
    facts["fill_count"] = fills
    if held:
        facts["positions"] = [{"symbol": "2330.TW", "quantity": 10.0, "average_cost": 1000.0}]
    return ev


def _r14_refusal(day: date, clock: str, event_id: str):
    ev = _r12_event(day, clock, event_id, cash=100000.0, revision=1)
    ev["metadata"]["account_facts"] = copy.deepcopy(REFUSED)
    return ev


@pytest.mark.parametrize("rising", [False, True])
@pytest.mark.parametrize("first", ["held", "flat"])
@pytest.mark.parametrize("order", ["".join(p) for p in itertools.permutations("HEB")])
def test_r14_unrelieved_refusal_is_conservative_in_every_order(tmp_path, order, first, rising):
    """An older version never lifts a refusal, whatever it arrives after."""
    days = _trading_days_nov27_dec24()
    dec23, dec24 = days[-2], days[-1]
    path = _r13_history(tmp_path, days[:-2])
    events = {
        "H": _r14_book(dec23, "05:29:00", "h", cash=90000.0 if first == "held" else 94000.0,
                       revision=21, fills=1, held=first == "held"),
        "E": _r14_refusal(dec23, "06:00:00", "e"),
        "B": _r14_book(dec23, "06:30:00", "b", cash=100000.0, revision=20, fills=2 if rising else 1),
    }
    later = _r14_book(dec24, "06:00:00", "c", cash=100000.0, revision=22, fills=2 if rising else 1)
    served = _r13_replay(path, [later] + [events[name] for name in order])
    by_day = {r["as_of"]: r for r in served["pool_risk_snapshots"]}
    assert dec23.isoformat() not in by_day
    assert len(by_day) == 19
    health, verdict = _eval_served_verdict(served, dec24)
    assert health["drawdown_utilisation"]["status"] == "unknown"
    assert verdict["status"] == "pending", verdict


@pytest.mark.parametrize("rising", [False, True])
@pytest.mark.parametrize("later_first", [False, True])
@pytest.mark.parametrize("order", ["AB", "BA"])
def test_r14_close_projected_before_the_proving_book_is_rebuilt(tmp_path, order, later_first, rising):
    """A held older book at the close, then the newer pre-close flat book: both orders serve the same row."""
    days = _trading_days_nov27_dec24()
    dec23, dec24 = days[-2], days[-1]
    path = _r13_history(tmp_path, days[:-2])
    events = {
        "A": _r14_book(dec23, "05:29:00", "a", cash=94000.0, revision=21, fills=2 if rising else 1),
        "B": _r14_book(dec23, "06:30:00", "b", cash=90000.0, revision=20, fills=1, held=True),
    }
    later = _r14_book(dec24, "06:00:00", "c", cash=100000.0, revision=22, fills=2 if rising else 1)
    sequence = [events[name] for name in order]
    served = _r13_replay(path, [later] + sequence if later_first else sequence + [later])
    by_day = {r["as_of"]: r for r in served["pool_risk_snapshots"]}
    assert len(by_day) == 20
    row = by_day[dec23.isoformat()]
    assert (row["equity"], row["ladder_state"]) == (94000.0, "reduce_only")
    assert row["drawdown_pct"] == pytest.approx(0.06)
    health, verdict = _eval_served_verdict(served, dec24)
    assert health["drawdown_utilisation"]["value"] == pytest.approx(0.06)
    assert verdict["status"] == "passed", verdict


def test_r14_pre_close_book_alone_never_creates_a_day(tmp_path):
    days = _trading_days_nov27_dec24()
    dec23 = days[-2]
    path = _r13_history(tmp_path, days[:-2])
    served = _r13_replay(path, [_r14_book(dec23, "05:29:00", "a", cash=94000.0, revision=21, fills=1)])
    assert dec23.isoformat() not in {r["as_of"] for r in served["pool_risk_snapshots"]}


@pytest.mark.parametrize("kind", ["refused", "unreadable", "unreadable_cleared", "held"])
@pytest.mark.parametrize("order", list(itertools.permutations(["22", "23", "24"])))
def test_r14_backfill_never_vouches_for_a_refused_day(tmp_path, order, kind):
    """Zero-fill backfill never outranks that day's own refusal, unreadable or held book, in any order."""
    days = _trading_days_nov27_dec24()
    dec22, dec23, dec24 = days[-3:]
    path = str(tmp_path / "s.json")

    def flat(day, event_id, revision):
        ev = _v3_idle_snapshot(day, created=f"{day.isoformat()}T06:00:00Z", event_id=event_id,
                               effective_at="2026-11-27T00:00:00Z")
        ev["metadata"]["account_facts"]["ledger_revision"] = revision
        return ev

    own = flat(dec23, "e", 21)
    facts = own["metadata"]["account_facts"]
    if kind == "refused":
        own["metadata"]["account_facts"] = copy.deepcopy(REFUSED)
    elif kind == "held":
        facts["positions"] = [{"symbol": "2330.TW", "quantity": 10.0, "average_cost": 1000.0}]
    else:
        facts.update(positions=None, unavailable_reason="ledger_book_unreadable")
        if kind == "unreadable_cleared":
            facts.update(cash=None, initial_cash=None, fill_count=None)
    events = {"22": flat(dec22, "d22", 20), "23": own, "24": flat(dec24, "d24", 22)}
    served = _r13_replay(path, [events[name] for name in order])
    by_day = {r["as_of"]: r for r in served["pool_risk_snapshots"]}
    assert dec23.isoformat() not in by_day
    assert dec22.isoformat() in by_day and dec24.isoformat() in by_day
    _, verdict = _eval_served_verdict(served, dec24)
    assert verdict["status"] == "pending", verdict


@pytest.mark.parametrize("relieved", [True, False])
@pytest.mark.parametrize("order", ["".join(p) for p in itertools.permutations("AEBC")])
def test_r15_republication_time_survives_the_day_change(tmp_path, order, relieved):
    """The same version republished after a refusal lifts it in every order; an older version never does."""
    days = _trading_days_nov27_dec24()
    dec23, dec24 = days[-2], days[-1]
    path = _r13_history(tmp_path, days[:-2])
    events = {
        "A": _r14_book(dec23, "05:29:00", "a", cash=94000.0, revision=21, fills=1),
        "E": _r14_refusal(dec23, "06:00:00", "e"),
        "B": _r14_book(dec23, "06:30:00", "b", cash=94000.0 if relieved else 100000.0,
                       revision=21 if relieved else 20, fills=1),
        "C": _r14_book(dec24, "06:00:00", "c", cash=100000.0, revision=22, fills=1),
    }
    served = _r13_replay(path, [events[name] for name in order])
    by_day = {r["as_of"]: r for r in served["pool_risk_snapshots"]}
    health, verdict = _eval_served_verdict(served, dec24)
    if not relieved:
        assert dec23.isoformat() not in by_day
        assert len(by_day) == 19
        assert health["drawdown_utilisation"]["status"] == "unknown"
        assert verdict["status"] == "pending", verdict
        return
    assert len(by_day) == 20
    row = by_day[dec23.isoformat()]
    assert (row["equity"], row["ladder_state"]) == (94000.0, "reduce_only")
    assert row["drawdown_pct"] == pytest.approx(0.06)
    assert health["drawdown_utilisation"]["value"] == pytest.approx(0.06)
    assert verdict["status"] == "passed", verdict


@pytest.mark.parametrize("order", ["ER", "RE"])
def test_r14_newer_publication_measured_after_a_refusal_lifts_it(tmp_path, order):
    days = _trading_days_nov27_dec24()
    dec23 = days[-2]
    path = _r13_history(tmp_path, days[:-2])
    events = {
        "E": _r14_refusal(dec23, "06:00:00", "e"),
        "R": _r14_book(dec23, "06:30:00", "r", cash=94000.0, revision=21, fills=1),
    }
    served = _r13_replay(path, [events[name] for name in order])
    row = {r["as_of"]: r for r in served["pool_risk_snapshots"]}[dec23.isoformat()]
    assert (row["equity"], row["ladder_state"]) == (94000.0, "reduce_only")


_R16_CASES = (
    ["A|BC", "A|CB", "AE|BC", "AE|CB", "AE|RC", "AE|CR"]
    + ["AE|" + "".join(p) for p in itertools.permutations("HCI")]
)


@pytest.mark.parametrize("upgraded", [True, False])
@pytest.mark.parametrize("case", _R16_CASES)
def test_r16_upgrade_keeps_stored_ledger_version_refusal_and_time(tmp_path, case, upgraded):
    """A summary stored without day records keeps its book's version, refusal and time through the upgrade.

    Events left of ``|`` are stored in the earlier format when ``upgraded``; R really republishes rev 21.
    """
    days = _trading_days_nov27_dec24()
    dec23, dec24 = days[-2], days[-1]
    path = _r13_history(tmp_path, days[:-2])
    events = {
        "A": _r14_book(dec23, "05:10:00", "a", cash=94000.0, revision=21, fills=1),
        "E": _r14_refusal(dec23, "05:20:00", "e"),
        "B": _r14_book(dec23, "06:30:00", "b", cash=100000.0, revision=20, fills=1),
        "R": _r14_book(dec23, "06:30:00", "r", cash=94000.0, revision=21, fills=1),
        "C": _r14_book(dec24, "06:00:00", "c", cash=100000.0, revision=22, fills=1),
        "H": _plain_hb(dec23, created=f"{dec23.isoformat()}T06:00:00Z", event_id="h"),
        "I": _plain_hb(dec23, created=f"{dec23.isoformat()}T06:31:00Z", event_id="i"),
    }
    before, after = case.split("|")
    _r13_replay(path, [events[name] for name in before])
    if upgraded:
        _reopen_stripped_summary(
            RuntimeSummaryProjectionStore(path=path),
            Path(path),
            row_keys=("_account_revision", "_account_fill_count", "_observed_at"),
            summary_keys=(prs.ACCOUNT_REVISION_KEY, prs.ACCOUNT_OBSERVED_AT_KEY),
        )
    served = _r13_replay(path, [events[name] for name in after])
    by_day = {r["as_of"]: r for r in served["pool_risk_snapshots"]}
    health, verdict = _eval_served_verdict(served, dec24)
    if "E" in before and "R" not in after:
        assert dec23.isoformat() not in by_day
        assert len(by_day) == 19
        assert health["drawdown_utilisation"]["status"] == "unknown"
        assert verdict["status"] == "pending", verdict
        return
    assert len(by_day) == 20
    row = by_day[dec23.isoformat()]
    assert (row["equity"], row["ladder_state"]) == (94000.0, "reduce_only")
    assert row["drawdown_pct"] == pytest.approx(0.06)
    assert health["drawdown_utilisation"]["value"] == pytest.approx(0.06)
    assert verdict["status"] == "passed", verdict


def test_r17_zero_fill_backfill_never_borrows_future_policy_in_either_order(tmp_path):
    """Codex2 PR #9365 P1 #1: zero-fill backfill never borrows future policy limits in any order."""
    days = _trading_days_nov27_dec24()
    nov27_to_dec4 = days[:6]
    dec4 = days[5]
    v3_days = days[6:]
    dec24 = days[-1]
    eff = "2026-11-27T00:00:00Z"

    hb_dec4 = _plain_hb(dec4, created=f"{dec4.isoformat()}T06:30:00Z", event_id="hb-dec4-0630")
    snap_dec24 = _v3_idle_snapshot(
        dec24, created=f"{dec24.isoformat()}T06:00:00Z", event_id="rss-dec24-v3", effective_at=eff
    )

    def _strip_lineage(rows):
        return [{k: v for k, v in r.items() if k not in ("previous_digest", "revision")} for r in rows]

    # Case A: H=_plain_hb(12/04 06:30Z) and S=_v3_idle_snapshot(12/24 06:00Z).
    results_a = {}
    for name, stream in (
        ("H_then_S", [hb_dec4, snap_dec24]),
        ("S_then_H", [snap_dec24, hb_dec4]),
        ("S_only", [snap_dec24]),
    ):
        served = _r13_replay(str(tmp_path / f"a_{name}.json"), stream)
        by_day = {r["as_of"]: r for r in served["pool_risk_snapshots"]}
        assert len(by_day) == 20, name
        for d in days[:-1]:
            row = by_day[d.isoformat()]
            assert row["equity"] == 100000.0, (name, d)
            assert row["equity_basis"] == "flat_never_filled_initial_cash", (name, d)
            assert row["drawdown_limit"] is None, (name, d)
            assert row["gross_limit"] is None, (name, d)
            assert row["policy_ref"] == {"unavailable_reason": "risk_policy_facts_missing"}, (name, d)
            assert "policy_unavailable" not in row, (name, d)
        row_dec24 = by_day[dec24.isoformat()]
        assert row_dec24["policy_ref"]["risk_policy_version"] == "3.0", name
        assert row_dec24["drawdown_limit"] == 0.05, name
        health, verdict = _eval_served_verdict(served, dec24)
        assert health["drawdown_utilisation"]["status"] == "unknown", (name, health)
        assert verdict["status"] == "failed", (name, verdict)
        results_a[name] = (
            _strip_lineage(served["pool_risk_snapshots"]),
            served["pool_observations"],
            health,
            verdict,
        )
    assert results_a["H_then_S"] == results_a["S_then_H"] == results_a["S_only"]

    # Case B: Replace S with 14 daily v3 snapshots on 12/07..12/24 (06:00Z).
    v3_14 = [
        _v3_idle_snapshot(d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"rss-{d}-v3", effective_at=eff)
        for d in v3_days
    ]
    assert len(v3_14) == 14
    results_b = {}
    for name, stream in (
        ("H_then_v3_14", [hb_dec4, *v3_14]),
        ("v3_14_then_H", [*v3_14, hb_dec4]),
        ("rev_v3_14_then_H", [*reversed(v3_14), hb_dec4]),
    ):
        served = _r13_replay(str(tmp_path / f"b_{name}.json"), stream)
        by_day = {r["as_of"]: r for r in served["pool_risk_snapshots"]}
        assert len(by_day) == 20, name
        for d in nov27_to_dec4:
            row = by_day[d.isoformat()]
            assert row["equity"] == 100000.0, (name, d)
            assert row["equity_basis"] == "flat_never_filled_initial_cash", (name, d)
            assert row["drawdown_limit"] is None, (name, d)
            assert row["gross_limit"] is None, (name, d)
            assert row["policy_ref"] == {"unavailable_reason": "risk_policy_facts_missing"}, (name, d)
            assert "policy_unavailable" not in row, (name, d)
        for d in v3_days:
            row = by_day[d.isoformat()]
            assert row["policy_ref"]["risk_policy_version"] == "3.0", (name, d)
            assert row["drawdown_limit"] == 0.05, (name, d)
            assert "policy_unavailable" not in row, (name, d)
        health, verdict = _eval_served_verdict(served, dec24)
        assert health["drawdown_utilisation"]["status"] == "unknown", (name, health)
        assert verdict["status"] == "failed", (name, verdict)
        results_b[name] = (
            _strip_lineage(served["pool_risk_snapshots"]),
            served["pool_observations"],
            health,
            verdict,
        )
    assert results_b["H_then_v3_14"] == results_b["v3_14_then_H"] == results_b["rev_v3_14_then_H"]


def test_r17_backfilled_day_preserves_own_later_policy_unavailable_in_all_orders(tmp_path):
    """Codex2 PR #9365 P1 #2: backfilled days retain their own later failure and exclude other days' errors."""
    days = _trading_days_nov27_dec24()
    nov27, dec4, dec7, dec24 = days[0], days[5], days[6], days[-1]
    eff = "2026-11-27T00:00:00Z"

    ev_nov27 = _v2_idle_snapshot(nov27, created=f"{nov27.isoformat()}T06:00:00Z", event_id="nov27-v2", effective_at=eff)
    ev_dec4_v2 = _v2_idle_snapshot(dec4, created=f"{dec4.isoformat()}T01:00:00Z", event_id="dec4-v2", effective_at=eff)
    ev_dec4_err = _unavail(
        ev_dec4_v2,
        "CapitalPoolReadError",
        created=f"{dec4.isoformat()}T04:00:00Z",
        event_id="dec4-err",
    )
    ev_dec7 = _v3_idle_snapshot(dec7, created=f"{dec7.isoformat()}T06:00:00Z", event_id="dec7-v3", effective_at=eff)
    ev_dec24 = _v3_idle_snapshot(dec24, created=f"{dec24.isoformat()}T06:00:00Z", event_id="dec24-v3", effective_at=eff)
    hb_dec4 = _plain_hb(dec4, created=f"{dec4.isoformat()}T06:30:00Z", event_id="hb-dec4-0630")

    expected_unavail = {
        "reason": "CapitalPoolReadError",
        "observed_at": f"{dec4.isoformat()}T04:00:00Z",
    }
    base = [ev_nov27, ev_dec4_v2, ev_dec4_err, ev_dec7, ev_dec24]
    streams = {
        "forward": base,
        "reverse": list(reversed(base)),
        "delayed_err": [ev_nov27, ev_dec4_v2, ev_dec7, ev_dec24, ev_dec4_err],
        "err_then_v2_after_bf": [ev_nov27, ev_dec7, ev_dec24, ev_dec4_err, ev_dec4_v2],
        "hb_prepended": [hb_dec4, *base],
        "hb_appended": [*base, hb_dec4],
        "rev_hb_appended": [*reversed(base), hb_dec4],
    }
    results = {}
    for name, stream in streams.items():
        served = _r13_replay(str(tmp_path / f"err_{name}.json"), stream)
        by_day = {r["as_of"]: r for r in served["pool_risk_snapshots"]}
        assert len(by_day) == 20, name
        row_dec4 = by_day[dec4.isoformat()]
        assert row_dec4["policy_ref"]["risk_policy_version"] == "2.0", name
        assert row_dec4["drawdown_limit"] is None, name
        assert row_dec4["policy_unavailable"] == expected_unavail, (name, row_dec4)
        for d in days:
            if d != dec4:
                assert "policy_unavailable" not in by_day[d.isoformat()], (name, d, by_day[d.isoformat()])
        health, verdict = _eval_served_verdict(served, dec24)
        assert health["drawdown_utilisation"]["status"] == "unknown", (name, health)
        assert verdict["status"] == "failed", (name, verdict)
        results[name] = (
            [{k: v for k, v in r.items() if k not in ("previous_digest", "revision")}
             for r in served["pool_risk_snapshots"]],
            served["pool_observations"],
            health,
            verdict,
        )
    ref = results["forward"]
    for name, value in results.items():
        assert value == ref, name

    # Without 12/04 01Z v2, 12/04 stays fail-closed (CapitalPoolReadError, failed) in both orders.
    no_v2 = [ev_nov27, ev_dec4_err, ev_dec7, ev_dec24]
    for name, stream in (("no_v2_fwd", no_v2), ("no_v2_rev", list(reversed(no_v2)))):
        served = _r13_replay(str(tmp_path / f"{name}.json"), stream)
        by_day = {r["as_of"]: r for r in served["pool_risk_snapshots"]}
        row_dec4 = by_day[dec4.isoformat()]
        assert row_dec4["drawdown_limit"] is None, name
        assert row_dec4["gross_limit"] is None, name
        assert row_dec4["policy_ref"] == {"unavailable_reason": "CapitalPoolReadError"}, name
        assert "policy_unavailable" not in row_dec4, name
        _, verdict = _eval_served_verdict(served, dec24)
        assert verdict["status"] == "failed", (name, verdict)

    # A failure on 12/24 never leaks onto 11/27..12/23.
    ev_dec24_err = _unavail(
        ev_dec24,
        "RiskPolicyError",
        created=f"{dec24.isoformat()}T07:00:00Z",
        event_id="dec24-err",
    )
    served_dec24_err = _r13_replay(str(tmp_path / "dec24_err.json"), [ev_nov27, ev_dec7, ev_dec24, ev_dec24_err])
    by_day = {r["as_of"]: r for r in served_dec24_err["pool_risk_snapshots"]}
    assert by_day[dec24.isoformat()]["policy_unavailable"] == {
        "reason": "RiskPolicyError",
        "observed_at": f"{dec24.isoformat()}T07:00:00Z",
    }
    for d in days[:-1]:
        assert "policy_unavailable" not in by_day[d.isoformat()], d


def _load_daily_check():
    spec = importlib.util.spec_from_file_location(
        "pool_risk_snapshot_day_r19",
        Path(__file__).resolve().parents[2] / "acceptance" / "pool_risk_snapshot_day.py",
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _emit_versioned_day(store, mode, rt, idx, day, *, version, digest, risk_off, warn, fill_count=0):
    if mode == "idle":
        ev = _idle_state_snapshot(
            day,
            runtime=rt,
            created=f"{day.isoformat()}T06:00:00Z",
            limit=0.15,
            risk_off=risk_off,
            digest=digest,
            fill_count=fill_count,
        )
        ev["event_id"] = f"rss-{day.isoformat()}-{version}"
        ev["metadata"]["risk_policy_facts"]["risk_policy_version"] = version
        if warn is not None:
            ev["metadata"]["risk_policy_facts"]["drawdown_warn"] = warn
        else:
            ev["metadata"]["risk_policy_facts"].pop("drawdown_warn", None)
        if risk_off is None:
            ev["metadata"]["risk_policy_facts"].pop("drawdown_risk_off", None)
        store.project_event(ev)
        return
    ev = valuation(
        day,
        100000.0 - idx * 50.0,
        notional=10000.0,
        limit=0.15,
        runtime=rt,
        risk_off=risk_off,
        warn=warn,
        version=version,
        digest=digest,
    )
    ev["event_id"] = f"pnl-{day.isoformat()}-{version}"
    if risk_off is None:
        ev["metadata"]["risk_policy_facts"].pop("drawdown_risk_off", None)
    if warn is None:
        ev["metadata"]["risk_policy_facts"].pop("drawdown_warn", None)
    store.project_event(ev)


def _run_daily_main(monkeypatch, daily_check, served, health, session_day):
    rt = served["runtime_id"]

    def fetch(path):
        if path.startswith("/bff/personas?"):
            return {"data": [{"id": "persona-0", "owner_lifecycle_state": "paper_running", "status": "active", "tenant_id": "t"}]}
        if path == "/api/v1/runtime-bindings":
            return {"data": [{"persona_id": "persona-0", "runtime_id": rt, "deployment_stage": "paper", "status": "active"}]}
        if path.startswith("/api/v1/telemetry/"):
            return {"data": served}
        if path.startswith("/bff/management/trade-journeys?"):
            return {"data": {"items": [{"stages": {"trade_decision": {"status": "succeeded", "updated_at": f"{session_day.isoformat()}T06:00:00Z"}}}]}}
        return {"data": {"strategyPool": {"health": health}}}

    monkeypatch.setenv("ACCEPTANCE_BFF_URL", "http://x")
    monkeypatch.setenv("ACCEPTANCE_VIEWER_CLIENT_ID", "v")
    monkeypatch.setenv("ACCEPTANCE_VIEWER_CLIENT_SECRET", "s")
    monkeypatch.setattr(daily_check.persona_day, "_login", lambda *a: "tok")
    monkeypatch.setattr(daily_check, "_get_capped", lambda base, path, token: fetch(path))
    return daily_check.run(fetch), daily_check.main()


@pytest.mark.parametrize("mode", ["idle", "valuation"])
@pytest.mark.parametrize("suffix_v4", [True, False])
def test_r19_post_ladder_drop_hidden_by_v4_bump_fails_closed(tmp_path, monkeypatch, mode, suffix_v4):
    """Codex2 PR #9365 reopen on 14437f6c6c: 3d v3.0 (ladder) -> 6d v3.0 (missing) -> 14d v4.0/v3.0 (ladder) fails."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    daily_check = _load_daily_check()

    days = []
    cursor = date(2026, 12, 7)
    while len(days) < 23:
        if prs.is_trading_day(cursor, set()):
            days.append(cursor)
        cursor += timedelta(days=1)
    assert days[0] == date(2026, 12, 7)
    assert days[3] == date(2026, 12, 10)
    assert days[-1] == date(2027, 1, 8)

    rt = "rt-3252fa75" if mode == "idle" else "rt-paper-001"
    store = RuntimeSummaryProjectionStore(path=str(tmp_path / f"{mode}-{suffix_v4}.json"))
    for i, d in enumerate(days):
        if i < 3:
            _emit_versioned_day(store, mode, rt, i, d, version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025)
        elif i < 9:
            _emit_versioned_day(store, mode, rt, i, d, version="3.0", digest="3" * 64, risk_off=None, warn=None)
        elif suffix_v4:
            _emit_versioned_day(store, mode, rt, i, d, version="4.0", digest="4" * 64, risk_off=0.05, warn=0.025)
        else:
            _emit_versioned_day(store, mode, rt, i, d, version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025)

    served = store.get(rt)
    rows_20 = served["pool_risk_snapshots"]
    assert len(rows_20) == 20
    assert rows_20[0]["as_of"] == "2026-12-10" and rows_20[-1]["as_of"] == "2027-01-08"
    for r in rows_20[:6]:
        assert r["drawdown_limit"] is None
    hist = served["pool_drawdown_ladder_history"]
    assert hist["retained_days"] == 23
    assert hist["history_complete"] is True
    assert hist["first_row_day"] == "2026-12-07"
    assert hist["first_ladder_day"] == "2026-12-07"

    health = pool_policy.pool_health([], {}, served["pool_observations"], policy)
    assert health["drawdown_utilisation"]["status"] == "unknown"
    report, exit_code = _run_daily_main(monkeypatch, daily_check, served, health, days[-1])
    assert report["verdict"] == "failed"
    assert exit_code == 1
    assert report["pools"][0]["passed"] is False
    assert report["pools"][0]["failures"] == ["pool_health_unknown:rows=23"]
    assert report["pools"][0]["pending"] == []


@pytest.mark.parametrize("mode", ["idle", "valuation"])
def test_r19_pre_close_ladder_read_in_policy_history_fails_closed(tmp_path, monkeypatch, mode):
    """A pre-close v3.0 ladder read in POLICY_HISTORY_KEY (no row on 12/07) still fails closed."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    daily_check = _load_daily_check()

    days = []
    cursor = date(2026, 12, 7)
    while len(days) < 21:
        if prs.is_trading_day(cursor, set()):
            days.append(cursor)
        cursor += timedelta(days=1)

    rt = "rt-3252fa75" if mode == "idle" else "rt-paper-001"
    store = RuntimeSummaryProjectionStore(path=str(tmp_path / f"preclose-{mode}.json"))
    pre_close = _idle_state_snapshot(
        days[0],
        runtime=rt,
        created=f"{days[0].isoformat()}T04:00:00Z",
        limit=0.15,
        risk_off=0.05,
        digest="3" * 64,
        fill_count=1,
    )
    pre_close["event_id"] = "preclose-v3"
    pre_close["metadata"]["risk_policy_facts"]["risk_policy_version"] = "3.0"
    pre_close["metadata"]["risk_policy_facts"]["drawdown_warn"] = 0.025
    store.project_event(pre_close)

    for i, d in enumerate(days[1:]):
        if i < 6:
            _emit_versioned_day(store, mode, rt, i, d, version="3.0", digest="3" * 64, risk_off=None, warn=None, fill_count=1)
        else:
            _emit_versioned_day(store, mode, rt, i, d, version="4.0", digest="4" * 64, risk_off=0.05, warn=0.025, fill_count=1)

    served = store.get(rt)
    hist = served["pool_drawdown_ladder_history"]
    assert hist["retained_days"] == 20
    assert hist["first_row_day"] == days[1].isoformat()
    assert hist["first_ladder_day"] == "2026-12-07"
    health = pool_policy.pool_health([], {}, served["pool_observations"], policy)
    report, exit_code = _run_daily_main(monkeypatch, daily_check, served, health, days[-1])
    assert report["verdict"] == "failed"
    assert exit_code == 1
    assert report["pools"][0]["failures"] == ["pool_health_unknown:rows=20"]


@pytest.mark.parametrize("mode", ["idle", "valuation"])
def test_r19_real_hosted_shape_missing_pre_window_policy_facts_stays_pending(tmp_path, monkeypatch, mode):
    """3 legacy days (risk_policy_facts_missing) + 6 v2.0 + 14 v3.0 stays pending 14/20 exit 0."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    daily_check = _load_daily_check()

    days = []
    cursor = date(2026, 11, 24)
    while len(days) < 23:
        if prs.is_trading_day(cursor, set()):
            days.append(cursor)
        cursor += timedelta(days=1)

    rt = "rt-3252fa75" if mode == "idle" else "rt-paper-001"
    store = RuntimeSummaryProjectionStore(path=str(tmp_path / f"hosted-{mode}.json"))
    for i, d in enumerate(days):
        if i < 3:
            if mode == "idle":
                ev = _idle_state_snapshot(d, runtime=rt, created=f"{d.isoformat()}T06:00:00Z", limit=0.15, risk_off=None, digest="2" * 64)
                ev["event_id"] = f"legacy-{d.isoformat()}"
                ev["metadata"].pop("risk_policy_facts", None)
                store.project_event(ev)
            else:
                ev = valuation(d, 100000.0 - i * 50.0, notional=10000.0, limit=0.15, runtime=rt, risk_off=None, warn=None, version="2.0", digest="2" * 64)
                ev["event_id"] = f"legacy-val-{d.isoformat()}"
                ev["metadata"].pop("risk_policy_facts", None)
                store.project_event(ev)
        elif i < 9:
            _emit_versioned_day(store, mode, rt, i, d, version="2.0", digest="2" * 64, risk_off=None, warn=None)
        else:
            _emit_versioned_day(store, mode, rt, i, d, version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025)

    served = store.get(rt)
    assert served["pool_risk_snapshot_retained_days"] == 23
    hist = served["pool_drawdown_ladder_history"]
    assert hist["retained_days"] == 23
    assert hist["history_complete"] is True
    assert hist["first_row_day"] == "2026-11-24"
    assert hist["first_ladder_day"] == "2026-12-07"
    assert hist["pre_ladder_policy_errors"] is False
    for r in served["pool_risk_snapshots"][:6]:
        assert r["drawdown_limit"] is None
    health = pool_policy.pool_health([], {}, served["pool_observations"], policy)
    report, exit_code = _run_daily_main(monkeypatch, daily_check, served, health, days[-1])
    assert report["verdict"] == "pending"
    assert exit_code == 0
    assert report["pools"][0]["pending"] == ["pool_health_drawdown_limit_pending:rows=14/20"]


@pytest.mark.parametrize("row_count", [1, 20])
def test_r19_served_view_omits_ladder_history_without_ladder_evidence(tmp_path, monkeypatch, row_count):
    """Summaries without drawdown ladder evidence omit pool_drawdown_ladder_history and fail 20d acceptance."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    daily_check = _load_daily_check()

    days = []
    cursor = date(2026, 11, 27)
    while len(days) < row_count:
        if prs.is_trading_day(cursor, set()):
            days.append(cursor)
        cursor += timedelta(days=1)

    rt = "rt-3252fa75"
    store = RuntimeSummaryProjectionStore(path=str(tmp_path / f"no-ladder-{row_count}.json"))
    for i, d in enumerate(days):
        ev = _idle_state_snapshot(
            d,
            runtime=rt,
            created=f"{d.isoformat()}T06:00:00Z",
            limit=0.15,
            risk_off=None,
            digest="2" * 64,
        )
        ev["event_id"] = f"pre-{d.isoformat()}"
        if row_count == 1:
            ev["metadata"].pop("risk_policy_facts", None)
        else:
            ev["metadata"]["risk_policy_facts"]["risk_policy_version"] = "2.0"
            ev["metadata"]["risk_policy_facts"].pop("drawdown_risk_off", None)
            ev["metadata"]["risk_policy_facts"].pop("drawdown_warn", None)
        store.project_event(ev)

    raw_summary = next(iter(store._summaries.values()))
    assert prs.drawdown_ladder_history(raw_summary)["first_ladder_day"] is None
    served = store.get(rt)
    assert "pool_drawdown_ladder_history" not in served
    if row_count == 20:
        health = pool_policy.pool_health([], {}, served["pool_observations"], policy)
        assert health["drawdown_utilisation"]["status"] == "unknown"
        report, exit_code = _run_daily_main(monkeypatch, daily_check, served, health, days[-1])
        assert report["verdict"] == "failed"
        assert exit_code == 1
        assert report["pools"][0]["failures"] == ["pool_health_unknown:rows=20"]


@pytest.mark.parametrize("mode", ["idle", "valuation"])
def test_r19_complete_20_day_ladder_window_passes_and_emits_history(tmp_path, monkeypatch, mode):
    """A full 20-day post-ladder window emits pool_drawdown_ladder_history and passes acceptance."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    daily_check = _load_daily_check()

    days = []
    cursor = date(2026, 12, 7)
    while len(days) < 20:
        if prs.is_trading_day(cursor, set()):
            days.append(cursor)
        cursor += timedelta(days=1)

    rt = "rt-3252fa75" if mode == "idle" else "rt-paper-001"
    store = RuntimeSummaryProjectionStore(path=str(tmp_path / f"full20-{mode}.json"))
    for i, d in enumerate(days):
        _emit_versioned_day(store, mode, rt, i, d, version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025)

    served = store.get(rt)
    assert "pool_drawdown_ladder_history" in served
    hist = served["pool_drawdown_ladder_history"]
    assert hist["retained_days"] == 20
    assert hist["history_complete"] is True
    assert hist["first_ladder_day"] == days[0].isoformat()
    assert hist["pre_ladder_policy_errors"] is False
    health = pool_policy.pool_health([], {}, served["pool_observations"], policy)
    assert health["drawdown_utilisation"]["status"] == "known"
    report, exit_code = _run_daily_main(monkeypatch, daily_check, served, health, days[-1])
    assert report["verdict"] == "passed"
    assert exit_code == 0
    assert report["pools"][0]["failures"] == []
    assert report["pools"][0]["pending"] == []


def test_r19_dangling_pre_ladder_policy_history_and_superseded_placeholder_fail_closed(tmp_path, monkeypatch):
    """Dangling pre-ladder POLICY_HISTORY_KEY entries and superseded ladder placeholders fail closed."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    daily_check = _load_daily_check()

    days = []
    cursor = date(2026, 11, 27)
    while len(days) < 20:
        if prs.is_trading_day(cursor, set()):
            days.append(cursor)
        cursor += timedelta(days=1)

    rt = "rt-3252fa75"
    store = RuntimeSummaryProjectionStore(path=str(tmp_path / "dangling-r19.json"))
    for i, d in enumerate(days):
        if i < 6:
            _emit_versioned_day(store, "idle", rt, i, d, version="2.0", digest="2" * 64, risk_off=None, warn=None)
        else:
            _emit_versioned_day(store, "idle", rt, i, d, version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025)

    summary_key = next(iter(store._summaries))
    raw_dangling = copy.deepcopy(store._summaries[summary_key])
    raw_dangling[prs.POLICY_HISTORY_KEY]["days"][days[0].isoformat()]["p"] = "missing-policy-key"
    hist_dangling = prs.drawdown_ladder_history(raw_dangling)
    assert hist_dangling["pre_ladder_policy_errors"] is True
    served_dangling = prs.served_view(raw_dangling)
    assert served_dangling["pool_drawdown_ladder_history"]["pre_ladder_policy_errors"] is True
    health = pool_policy.pool_health([], {}, served_dangling["pool_observations"], policy)
    report, exit_code = _run_daily_main(monkeypatch, daily_check, served_dangling, health, days[-1])
    assert report["verdict"] == "failed"
    assert exit_code == 1

    raw_placeholder = copy.deepcopy(store._summaries[summary_key])
    raw_placeholder.pop(prs.POLICY_HISTORY_KEY, None)
    earlier_day = (days[0] - timedelta(days=1)).isoformat()
    pool_id = raw_placeholder["capital_pool_id"]
    raw_placeholder[prs.ROWS_KEY].insert(
        0,
        {
            "as_of": earlier_day,
            "pool_id": pool_id,
            "equity": None,
            "gross_exposure": None,
            "drawdown_limit": 0.05,
            "drawdown_warn_limit": 0.025,
            "ladder_state": "normal",
        },
    )
    served_placeholder = prs.served_view(raw_placeholder)
    assert served_placeholder["pool_drawdown_ladder_history"]["first_ladder_day"] == earlier_day
    health_ph = pool_policy.pool_health([], {}, served_placeholder["pool_observations"], policy)
    report_ph, exit_code_ph = _run_daily_main(monkeypatch, daily_check, served_placeholder, health_ph, days[-1])
    assert report_ph["verdict"] == "failed"
    assert exit_code_ph == 1


def _trading_days_from(start, count):
    days = []
    cursor = start
    while len(days) < count:
        if prs.is_trading_day(cursor, set()):
            days.append(cursor)
        cursor += timedelta(days=1)
    return days


def _r21_event(
    mode,
    rt,
    idx,
    day,
    *,
    binding="rtb-paper-001",
    created=None,
    event_id=None,
    effective_at=None,
    risk_policy_id="rp-paper-low-v2",
    version="3.0",
    digest="3" * 64,
    risk_off=None,
    warn=None,
    fill_count=1,
    limit=0.15,
    include_policy=True,
):
    ts = created or f"{day.isoformat()}T06:00:00Z"
    if mode == "idle":
        ev = _idle_state_snapshot(
            day,
            runtime=rt,
            binding=binding,
            created=ts,
            limit=limit,
            risk_off=risk_off,
            digest=digest,
            fill_count=fill_count,
            effective_at=effective_at,
        )
        ev["event_id"] = event_id or f"r21-rss-{binding}-{day.isoformat()}-{version}"
        if not include_policy:
            ev["metadata"].pop("risk_policy_facts", None)
        else:
            rpf = ev["metadata"]["risk_policy_facts"]
            rpf["risk_policy_id"] = risk_policy_id
            rpf["risk_policy_version"] = version
            rpf["risk_policy_digest"] = digest
            if warn is not None:
                rpf["drawdown_warn"] = warn
            else:
                rpf.pop("drawdown_warn", None)
            if risk_off is not None:
                rpf["drawdown_risk_off"] = risk_off
            else:
                rpf.pop("drawdown_risk_off", None)
        return ev
    ev = valuation(
        day,
        100000.0 - idx * 50.0,
        notional=10000.0,
        limit=limit,
        runtime=rt,
        binding=binding,
        created=ts,
        fills=fill_count,
        risk_off=risk_off,
        warn=warn,
        version=version,
        digest=digest,
    )
    ev["event_id"] = event_id or f"r21-pnl-{binding}-{day.isoformat()}-{version}"
    if effective_at:
        ev["metadata"]["runtime_binding_effective_at"] = effective_at
    if not include_policy:
        ev["metadata"].pop("risk_policy_facts", None)
    else:
        rpf = ev["metadata"]["risk_policy_facts"]
        rpf["risk_policy_id"] = risk_policy_id
        if risk_off is None:
            rpf.pop("drawdown_risk_off", None)
        if warn is None:
            rpf.pop("drawdown_warn", None)
    return ev


@pytest.mark.parametrize("mode", ["idle", "valuation"])
@pytest.mark.parametrize("order", ["forward", "reverse"])
def test_r21_same_day_pre_close_ladder_read_survives_overwrite_and_fails_closed(
    tmp_path, monkeypatch, mode, order
):
    """Codex2 PR #9365 reopen on 72a5139f35 (case 1): 12/08 04Z ladder read + 06Z missing read fails closed."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    daily_check = _load_daily_check()

    days = _trading_days_from(date(2026, 12, 8), 20)
    assert days[0] == date(2026, 12, 8)
    assert days[6] == date(2026, 12, 16)
    assert days[-1] == date(2027, 1, 6)

    rt = "rt-3252fa75" if mode == "idle" else "rt-paper-001"
    rpid = "rp-paper-low-v2" if mode == "idle" else "pol-1"
    store_path = tmp_path / f"r21-sameday-{mode}-{order}.json"
    store = RuntimeSummaryProjectionStore(path=str(store_path))

    pre_close = _r21_event(
        "idle",
        rt,
        0,
        days[0],
        created="2026-12-08T04:00:00Z",
        event_id="r21-preclose-1208-04z",
        risk_policy_id=rpid,
        version="3.0",
        digest="3" * 64,
        risk_off=0.05,
        warn=0.025,
        fill_count=1,
    )
    day0_06z = _r21_event(
        mode,
        rt,
        0,
        days[0],
        created="2026-12-08T06:00:00Z",
        event_id="r21-day0-1208-06z",
        risk_policy_id=rpid,
        version="3.0",
        digest="3" * 64,
        risk_off=None,
        warn=None,
        fill_count=1,
    )
    pair = (pre_close, day0_06z) if order == "forward" else (day0_06z, pre_close)
    for ev in pair:
        store.project_event(copy.deepcopy(ev))
    store.close()
    store = RuntimeSummaryProjectionStore(path=str(store_path))

    for i, d in enumerate(days[1:], start=1):
        if i < 6:
            ev = _r21_event(
                mode, rt, i, d, risk_policy_id=rpid, version="3.0", digest="3" * 64,
                risk_off=None, warn=None, fill_count=1,
            )
        else:
            ev = _r21_event(
                mode, rt, i, d, risk_policy_id=rpid, version="4.0", digest="4" * 64,
                risk_off=0.05, warn=0.025, fill_count=1,
            )
        store.project_event(ev)
    store.close()
    store = RuntimeSummaryProjectionStore(path=str(store_path))

    served = store.get(rt)
    assert prs.LADDER_EVIDENCE_KEY not in served
    by_day = {r["as_of"]: r for r in served["pool_risk_snapshots"]}
    assert by_day["2026-12-08"]["drawdown_limit"] is None
    hist = served["pool_drawdown_ladder_history"]
    assert hist["first_ladder_day"] == "2026-12-08"
    assert hist["retained_days"] == 20

    health = pool_policy.pool_health([], {}, served["pool_observations"], policy)
    assert health["drawdown_utilisation"]["status"] == "unknown"
    report, exit_code = _run_daily_main(monkeypatch, daily_check, served, health, days[-1])
    assert report["verdict"] == "failed"
    assert exit_code == 1
    assert report["pools"][0]["passed"] is False
    assert report["pools"][0]["failures"] == ["pool_health_unknown:rows=20"]
    assert report["pools"][0]["pending"] == []


@pytest.mark.parametrize("mode", ["idle", "valuation"])
def test_r21_binding_rollover_preserves_ladder_evidence_and_fails_closed(
    tmp_path, monkeypatch, mode
):
    """Codex2 PR #9365 reopen on 72a5139f35 (case 2): 12/07 04Z read survives 12/16 01Z rollover."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    daily_check = _load_daily_check()

    days = _trading_days_from(date(2026, 12, 7), 21)
    assert days[0] == date(2026, 12, 7)
    assert days[1] == date(2026, 12, 8)
    assert days[6] == date(2026, 12, 15)
    assert days[7] == date(2026, 12, 16)
    assert days[-1] == date(2027, 1, 6)

    rt = "rt-3252fa75" if mode == "idle" else "rt-paper-001"
    rpid = "rp-paper-low-v2" if mode == "idle" else "pol-1"
    store_path = tmp_path / f"r21-rollover-{mode}.json"
    store = RuntimeSummaryProjectionStore(path=str(store_path))

    pre_close = _r21_event(
        "idle",
        rt,
        0,
        days[0],
        binding="rtb-paper-001",
        created="2026-12-07T04:00:00Z",
        event_id="r21-preclose-1207-04z",
        risk_policy_id=rpid,
        version="3.0",
        digest="3" * 64,
        risk_off=0.05,
        warn=0.025,
        fill_count=1,
    )
    store.project_event(pre_close)

    for i, d in enumerate(days[1:7]):
        store.project_event(
            _r21_event(
                mode, rt, i, d, binding="rtb-paper-001", risk_policy_id=rpid,
                version="3.0", digest="3" * 64, risk_off=None, warn=None, fill_count=1,
            )
        )
    store.close()
    store = RuntimeSummaryProjectionStore(path=str(store_path))
    served_1215 = store.get(rt)
    assert prs.LADDER_EVIDENCE_KEY not in served_1215
    assert served_1215["pool_drawdown_ladder_history"]["first_ladder_day"] == "2026-12-07"

    # Rollover at 12/16 01Z on the same runtime/pool with no policy facts; old POLICY_KEY/POLICY_HISTORY_KEY cleared.
    eff_at = "2026-12-16T01:00:00Z"
    rollover_hb = _flat_binding_heartbeat(
        days[7],
        created=eff_at,
        event_id="r21-rollover-hb-1216-01z",
        binding="rtb-paper-002",
        effective_at=eff_at,
        fill_count=1,
    )
    rollover_hb["runtime_id"] = rt
    raw_roll = store.project_event(rollover_hb)
    assert raw_roll["runtime_binding_id"] == "rtb-paper-002"
    assert "rtb-paper-001" in (raw_roll.get("_retired_binding_ids") or [])
    assert prs.POLICY_KEY not in raw_roll
    assert prs.POLICY_HISTORY_KEY not in raw_roll

    for i, d in enumerate(days[7:], start=6):
        store.project_event(
            _r21_event(
                mode, rt, i, d, binding="rtb-paper-002", effective_at=eff_at,
                risk_policy_id=rpid, version="4.0", digest="4" * 64,
                risk_off=0.05, warn=0.025, fill_count=1,
            )
        )
    store.close()
    store = RuntimeSummaryProjectionStore(path=str(store_path))

    served = store.get(rt)
    assert prs.LADDER_EVIDENCE_KEY not in served
    hist = served["pool_drawdown_ladder_history"]
    assert hist["first_ladder_day"] == "2026-12-07"
    assert hist["retained_days"] == 20
    health = pool_policy.pool_health([], {}, served["pool_observations"], policy)
    assert health["drawdown_utilisation"]["status"] == "unknown"
    report, exit_code = _run_daily_main(monkeypatch, daily_check, served, health, days[-1])
    assert report["verdict"] == "failed"
    assert exit_code == 1
    assert report["pools"][0]["passed"] is False
    assert report["pools"][0]["failures"] == ["pool_health_unknown:rows=20"]
    assert report["pools"][0]["pending"] == []


@pytest.mark.parametrize("mode", ["idle", "valuation"])
def test_r21_genuine_v2_to_v3_rollover_stays_pending_without_policy_carryover(
    tmp_path, monkeypatch, mode
):
    """Genuine v2 (rtb-paper-001) -> rollover (no carryover) -> v3 (rtb-paper-002) stays pending 14/20."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    daily_check = _load_daily_check()

    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = "rt-3252fa75" if mode == "idle" else "rt-paper-001"
    rpid = "rp-paper-low-v2" if mode == "idle" else "pol-1"
    store_path = tmp_path / f"r21-genuine-roll-{mode}.json"
    store = RuntimeSummaryProjectionStore(path=str(store_path))

    for i, d in enumerate(days[:6]):
        store.project_event(
            _r21_event(
                mode, rt, i, d, binding="rtb-paper-001", risk_policy_id=rpid,
                version="2.0", digest="2" * 64, risk_off=None, warn=None, fill_count=1,
            )
        )
    eff_at = "2026-12-16T01:00:00Z"
    # Policy-less rollover heartbeat at 12/16 01Z and post-close check that limits do not carry over.
    rollover_hb = _flat_binding_heartbeat(
        days[6], created=eff_at, event_id="r21-gen-roll-01z", binding="rtb-paper-002",
        effective_at=eff_at, fill_count=1,
    )
    rollover_hb["runtime_id"] = rt
    raw_roll = store.project_event(rollover_hb)
    assert prs.POLICY_KEY not in raw_roll
    assert prs.POLICY_HISTORY_KEY not in raw_roll

    post_close_hb = _flat_binding_heartbeat(
        days[6], created="2026-12-16T06:00:00Z", event_id="r21-gen-roll-06z", binding="rtb-paper-002",
        effective_at=eff_at, fill_count=1,
    )
    post_close_hb["runtime_id"] = rt
    store.project_event(post_close_hb)
    served_mid = store.get(rt)
    dec16_mid = {r["as_of"]: r for r in served_mid["pool_risk_snapshots"]}[days[6].isoformat()]
    assert dec16_mid["gross_limit"] is None
    assert dec16_mid["drawdown_limit"] is None

    for i, d in enumerate(days[6:], start=6):
        store.project_event(
            _r21_event(
                mode, rt, i, d, binding="rtb-paper-002", effective_at=eff_at,
                risk_policy_id=rpid, version="3.0", digest="3" * 64,
                risk_off=0.05, warn=0.025, fill_count=1,
            )
        )
    store.close()
    store = RuntimeSummaryProjectionStore(path=str(store_path))

    served = store.get(rt)
    assert prs.LADDER_EVIDENCE_KEY not in served
    hist = served["pool_drawdown_ladder_history"]
    assert hist["history_complete"] is True
    assert hist["first_ladder_day"] == "2026-12-16"
    assert hist["pre_ladder_policy_errors"] is False
    health = pool_policy.pool_health([], {}, served["pool_observations"], policy)
    report, exit_code = _run_daily_main(monkeypatch, daily_check, served, health, days[-1])
    assert report["verdict"] == "pending"
    assert exit_code == 0
    assert report["pools"][0]["pending"] == ["pool_health_drawdown_limit_pending:rows=14/20"]
    assert report["pools"][0]["failures"] == []


def test_r21_untracked_retired_binding_and_harvested_error_and_sameday_ref_fail_closed(
    tmp_path, monkeypatch
):
    """Missing retired-binding evidence, unresolved pre-rollover error, and same-day ref overwrite fail closed."""
    pool_policy = _pool_health_module()
    policy = pool_policy.load_policy()
    daily_check = _load_daily_check()

    days = _trading_days_from(date(2026, 12, 8), 20)
    rt = "rt-3252fa75"
    eff_at = "2026-12-16T01:00:00Z"

    # (a) Stripped LADDER_EVIDENCE_KEY with a retired binding fails closed (history_complete=False).
    s_a = RuntimeSummaryProjectionStore(path=str(tmp_path / "r21-untracked.json"))
    for i, d in enumerate(days[:6]):
        s_a.project_event(_r21_event("idle", rt, i, d, version="2.0", digest="2" * 64, risk_off=None, warn=None))
    roll_a = _flat_binding_heartbeat(
        days[6], created=eff_at, event_id="r21-a-roll", binding="rtb-paper-002", effective_at=eff_at, fill_count=1
    )
    roll_a["runtime_id"] = rt
    s_a.project_event(roll_a)
    for i, d in enumerate(days[6:], start=6):
        s_a.project_event(
            _r21_event(
                "idle", rt, i, d, binding="rtb-paper-002", effective_at=eff_at,
                version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025,
            )
        )
    skey_a = next(iter(s_a._summaries))
    raw_a = copy.deepcopy(s_a._summaries[skey_a])
    raw_a.pop(prs.LADDER_EVIDENCE_KEY, None)
    served_a = prs.served_view(raw_a)
    assert served_a["pool_drawdown_ladder_history"]["history_complete"] is False
    health_a = pool_policy.pool_health([], {}, served_a["pool_observations"], policy)
    report_a, exit_a = _run_daily_main(monkeypatch, daily_check, served_a, health_a, days[-1])
    assert report_a["verdict"] == "failed" and exit_a == 1

    # (b) Unresolved pre-rollover RiskPolicyError on 12/07 04Z harvested into first_error_day.
    s_b = RuntimeSummaryProjectionStore(path=str(tmp_path / "r21-harvest-err.json"))
    err_1207 = _r21_event("idle", rt, 0, date(2026, 12, 7), created="2026-12-07T04:00:00Z", event_id="r21-b-err")
    err_1207["metadata"]["risk_policy_facts"] = {"unavailable_reason": "RiskPolicyError"}
    s_b.project_event(err_1207)
    for i, d in enumerate(days[:6]):
        s_b.project_event(_r21_event("idle", rt, i, d, version="2.0", digest="2" * 64, risk_off=None, warn=None))
    roll_b = _flat_binding_heartbeat(
        days[6], created=eff_at, event_id="r21-b-roll", binding="rtb-paper-002", effective_at=eff_at, fill_count=1
    )
    roll_b["runtime_id"] = rt
    s_b.project_event(roll_b)
    for i, d in enumerate(days[6:], start=6):
        s_b.project_event(
            _r21_event(
                "idle", rt, i, d, binding="rtb-paper-002", effective_at=eff_at,
                version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025,
            )
        )
    served_b = s_b.get(rt)
    assert served_b["pool_drawdown_ladder_history"]["pre_ladder_policy_errors"] is True
    health_b = pool_policy.pool_health([], {}, served_b["pool_observations"], policy)
    report_b, exit_b = _run_daily_main(monkeypatch, daily_check, served_b, health_b, days[-1])
    assert report_b["verdict"] == "failed" and exit_b == 1

    # (c) Same-day pre-ladder ref overwrite (12/08 04Z v3 missing + 06Z v2 missing) keeps v3 in refs.
    for order in ("v3_then_v2", "v2_then_v3"):
        s_c = RuntimeSummaryProjectionStore(path=str(tmp_path / f"r21-ref-{order}.json"))
        ev_v3_miss = _r21_event(
            "idle", rt, 0, days[0], created="2026-12-08T04:00:00Z", event_id="r21-c-v3-04z",
            version="3.0", digest="9" * 64, risk_off=None, warn=None,
        )
        ev_v2_miss = _r21_event(
            "idle", rt, 0, days[0], created="2026-12-08T06:00:00Z", event_id="r21-c-v2-06z",
            version="2.0", digest="2" * 64, risk_off=None, warn=None,
        )
        for ev in ((ev_v3_miss, ev_v2_miss) if order == "v3_then_v2" else (ev_v2_miss, ev_v3_miss)):
            s_c.project_event(copy.deepcopy(ev))
        for i, d in enumerate(days[1:], start=1):
            if i < 6:
                s_c.project_event(_r21_event("idle", rt, i, d, version="2.0", digest="2" * 64, risk_off=None, warn=None))
            else:
                s_c.project_event(_r21_event("idle", rt, i, d, version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025))
        served_c = s_c.get(rt)
        refs_c = served_c["pool_drawdown_ladder_history"]["pre_ladder_policy_refs"]
        assert any(r["risk_policy_version"] == "3.0" and r["risk_policy_digest"] == "9" * 64 for r in refs_c), order
        health_c = pool_policy.pool_health([], {}, served_c["pool_observations"], policy)
        report_c, exit_c = _run_daily_main(monkeypatch, daily_check, served_c, health_c, days[-1])
        assert report_c["verdict"] == "failed" and exit_c == 1, order


def test_r21_ladder_evidence_caps_bound_growth_and_fail_closed():
    """Caps on non_ladder_refs, tracked_bindings, and pool count stay bounded and fail closed."""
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

    current_pools = {"capital_pool_id": f"pool-{prs._MAX_LADDER_EVIDENCE_POOLS + 2}"}
    for p in range(prs._MAX_LADDER_EVIDENCE_POOLS + 3):
        prs._record_ladder_evidence(
            current_pools,
            f"pool-{p}",
            {"risk_policy_id": "rp-1", "risk_policy_version": "2.0", "risk_policy_digest": "a" * 64},
            "2026-12-01T01:00:00Z",
            binding_id="rtb-0",
        )
    assert len(current_pools[prs.LADDER_EVIDENCE_KEY]) == prs._MAX_LADDER_EVIDENCE_POOLS
    assert current_pools["capital_pool_id"] in current_pools[prs.LADDER_EVIDENCE_KEY]

    # Capped refs and capped tracked bindings fail closed in drawdown_ladder_history.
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
