"""BFF-STRATEGY-PAPER-RESULTS-20261215: GET /bff/strategies/{id}/paper-results.

Real row shapes: hosted_paper_accounts_20261215.json holds the trimmed bodies of the
three trading paper accounts read on hosted dev on 2026-12-15 (Telemetry account
history and the runtime summary). Nothing here uses toy rows.
"""
from __future__ import annotations

import copy
import json
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.control_plane.bff.auth import policy as auth_policy
from services.control_plane.bff.core import owner_reads
from services.control_plane.bff.management_read_models import service as management_service
from services.control_plane.bff.core.owner_reads import (
    OwnerReadContextMiddleware,
    PaperAccountHistoryRefused,
)
from services.control_plane.bff.strategies import paper_results
from services.control_plane.bff.strategies.router import create_strategies_router

FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures" / "hosted_paper_accounts_20261215.json").read_text(encoding="utf-8")
)
ACCOUNTS = {a["summary"]["runtime_id"]: a for a in FIXTURE["accounts"]}
HEADERS = {"Authorization": "Bearer op-paper:operator:tenant-dev", "X-Tenant-Id": "tenant-dev"}
VIEWER = {"Authorization": "Bearer op-paper:viewer:tenant-dev", "X-Tenant-Id": "tenant-dev"}
SNAP = "2026-12-15T08:25:00Z"
RT_0050, RT_2330, RT_2317 = "rt-3b65a843", "rt-ad81501b", "rt-3252fa75"


def _sid(runtime_id: str) -> str:
    return f"strategy-{runtime_id}"


class _Store:
    """Owner read store: bindings and telemetry summaries from the recorded accounts."""

    def __init__(self, accounts: Dict[str, Dict[str, Any]], *, stage: str = "paper", tenant: str = "tenant-dev"):
        self.calls = {"bindings": 0, "telemetry": 0, "personas": 0}
        self.accounts, self.stage, self.tenant = accounts, stage, tenant

    def _bindings(self) -> List[Dict[str, Any]]:
        out = []
        for rt, acct in self.accounts.items():
            s = acct["summary"]
            out.append({
                "id": s["binding_id"], "binding_id": s["binding_id"], "runtime_binding_id": s["binding_id"],
                "runtime_id": rt, "persona_id": "persona-" + rt, "strategy_id": _sid(rt),
                "tenant_id": self.tenant, "deployment_stage": self.stage, "status": "active",
                "activated_at": "2026-12-03T00:00:00Z", "metadata": {},
            })
        return out

    def list_personas(self):
        self.calls["personas"] += 1
        return [{"id": b["persona_id"], "name": b["persona_id"], "tenant_id": self.tenant} for b in self._bindings()]

    def list_runtime_bindings(self):
        self.calls["bindings"] += 1
        return self._bindings()

    def list_telemetry_summaries(self):
        self.calls["telemetry"] += 1
        return [copy.deepcopy(a["summary"]) for a in self.accounts.values()]

    def list_paper_runtime_monitoring_sessions(self):
        return []

    def get_strategy_spec(self, sid):
        return {"strategy_id": sid, "title": sid} if sid in {_sid(r) for r in self.accounts} else None

    def get_strategy_spec_detail(self, sid, version_selector="current"):
        return self.get_strategy_spec(sid)


class _History:
    """Stands in for the Telemetry history read; counts calls and can refuse per runtime."""

    def __init__(self, accounts, refuse=()):
        self.accounts, self.refuse, self.calls = accounts, set(refuse), []

    def __call__(self, runtime_id, binding_id):
        self.calls.append((runtime_id, binding_id))
        if runtime_id in self.refuse:
            raise PaperAccountHistoryRefused("paper_account_history_page_limit", 503)
        return copy.deepcopy(self.accounts[runtime_id]["history"])


class _EquityRead:
    """Stands in for the single-summary read with include=pool_equity_history.

    Serves the compact three-column rows of the recorded summary rows, as the owner does,
    and counts calls. ``retained`` overrides the owner's retained day count.
    """

    def __init__(self, accounts, retained=None):
        self.accounts, self.retained, self.calls = accounts, retained or {}, []

    def __call__(self, runtime_id):
        self.calls.append(runtime_id)
        summary = self.accounts[runtime_id]["summary"]
        rows = summary.get("pool_risk_snapshots")
        if not isinstance(rows, list):
            return {"runtime_id": runtime_id}
        compact = [{"as_of": r.get("as_of"), "equity": r.get("equity"), "initial_cash": r.get("initial_cash")}
                   for r in copy.deepcopy(rows)]
        identity = {k: summary.get(k) for k in ("tenant_id", "binding_id", "runtime_binding_id", "capital_pool_id",
                                                "deployment_stage", "collected_at") if k in summary}
        return {"runtime_id": runtime_id, **identity, "pool_equity_history": compact,
                "pool_risk_snapshot_retained_days": self.retained.get(runtime_id, len(compact))}


def _client(store, history, monkeypatch, equity_read=None) -> TestClient:
    monkeypatch.setattr(owner_reads, "telemetry_paper_account_history", history)
    monkeypatch.setattr(owner_reads, "telemetry_pool_equity_history",
                        equity_read or _EquityRead(store.accounts))
    app = FastAPI()
    app.include_router(create_strategies_router(
        read_surface=store,
        list_strategy_summaries=lambda: [{"strategy_id": _sid(r), "title": _sid(r)} for r in store.accounts],
        extract_identity=auth_policy.extract_identity,
        require_read_role=auth_policy.require_read_role,
        require_operator_role=auth_policy.require_operator_role,
        bff_error=auth_policy.bff_error,
        utc_now=lambda: SNAP,
    ))
    app.add_middleware(OwnerReadContextMiddleware)
    return TestClient(app)


def _get(client, rt, headers=HEADERS):
    return client.get(f"/bff/strategies/{_sid(rt)}/paper-results", headers=headers)


@pytest.fixture()
def env(monkeypatch):
    store, history = _Store(ACCOUNTS), _History(ACCOUNTS)
    return _client(store, history, monkeypatch), store, history


# -- 1. fills ---------------------------------------------------------------

def test_0050_fills_newest_first_with_taipei_session(env) -> None:
    client, _, history = env
    resp = _get(client, RT_0050)
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    fills = data["fills"]
    assert data["fills_total"] == 8 and len(fills) == 8 and data["fills_truncated"] is False
    assert [f["booked_at"] for f in fills] == sorted((f["booked_at"] for f in fills), reverse=True)
    # booked 2026-12-03T23:36:20Z is 2026-12-04 in Taipei; the session is the market price date
    last = fills[0]
    assert last["booked_at"] == "2026-12-03T23:36:20Z" and last["trade_session"] == "2026-12-03"
    assert (last["side"], last["quantity"], last["instrument_kind"]) == ("SELL", 215.0, "cash_share")
    assert last["symbol"] == "0050.TWSE" and last["instrument_id"] == "eq:0050" and last["journey_id"].startswith("tj_")
    # a stock future: notional is quantity x price x multiplier, quantity is absolute
    future_sell = next(f for f in fills if f["booked_at"] == "2026-11-12T22:01:23Z")
    assert future_sell["quantity"] == 2.0 and future_sell["contract_month"] == "202611"
    assert future_sell["notional"] == pytest.approx(2.0 * 103.55 * 1000.0)
    # the +08:00 market_price_as_of is read in Taipei, not shifted
    assert next(f for f in fills if f["booked_at"] == "2026-11-28T06:18:23Z")["trade_session"] == "2026-11-27"
    assert history.calls == [(RT_0050, ACCOUNTS[RT_0050]["summary"]["binding_id"])]
    # no binding metadata or proof URL leaks
    body = resp.text
    assert "rb-" not in body and "market_price_source" not in body and "source-ingest" not in body


# -- 2. costs and ledger match ------------------------------------------------

@pytest.mark.parametrize("rt,fills,fee,tax", [
    (RT_0050, 8, 122.43, 37.13), (RT_2330, 8, 43.88, 45.84), (RT_2317, 6, 28.05, 29.70)])
def test_costs_are_recorded_sums_and_match_the_ledger(env, rt, fills, fee, tax) -> None:
    client, _, _ = env
    costs = _get(client, rt).json()["data"]["costs"]
    assert costs["history_fill_count"] == fills == costs["ledger_fill_count"]
    assert costs["fee_total"] == pytest.approx(fee, abs=0.01)
    assert costs["securities_tax_total"] + costs["futures_tax_total"] + costs["other_tax_total"] == pytest.approx(tax, abs=0.01)
    assert costs["cost_total"] == pytest.approx(fee + tax, abs=0.01)
    assert costs["matches_ledger"] is True


def test_tax_is_split_by_instrument_kind(env) -> None:
    costs = _get(env[0], RT_0050).json()["data"]["costs"]
    assert costs["futures_tax_total"] == pytest.approx(3.884 + 4.142 + 4.044 + 4.1)
    assert costs["securities_tax_total"] == pytest.approx(0.0844 + 20.8765)
    assert costs["other_tax_total"] == 0.0


def test_altered_account_reports_mismatch_with_both_values(monkeypatch) -> None:
    accounts = copy.deepcopy(ACCOUNTS)
    accounts[RT_0050]["summary"]["ledger_book"]["account_facts"]["total_costs"] = 200.0
    client = _client(_Store(accounts), _History(accounts), monkeypatch)
    costs = _get(client, RT_0050).json()["data"]["costs"]
    assert costs["matches_ledger"] is False
    assert costs["ledger_total_costs"] == 200.0 and costs["cost_total"] == pytest.approx(159.57, abs=0.01)
    # never corrected: the account still shows the ledger value as the owner gave it
    assert _get(client, RT_0050).json()["data"]["account"]["total_costs"] == 200.0
    accounts = copy.deepcopy(ACCOUNTS)
    accounts[RT_0050]["summary"]["ledger_book"]["account_facts"]["fill_count"] = 9
    client = _client(_Store(accounts), _History(accounts), monkeypatch)
    costs = _get(client, RT_0050).json()["data"]["costs"]
    assert costs["matches_ledger"] is False and costs["ledger_fill_count"] == 9 and costs["history_fill_count"] == 8


# -- 3. not recorded is never zero ---------------------------------------------

@pytest.mark.parametrize("rt", [RT_2330, RT_2317])
def test_fills_without_cost_keys_are_not_recorded_not_zero(env, rt) -> None:
    data = _get(env[0], rt).json()["data"]
    missing = [f for f in data["fills"] if not f["cost_recorded"]]
    assert len(missing) == 4 and data["costs"]["fills_without_cost_count"] == 4
    assert all(f["fee"] is None and f["tax"] is None for f in missing)
    assert {f["trade_session"] for f in missing} == {"2026-11-10", "2026-11-12", "2026-11-13", "2026-11-16"}
    recorded = [f for f in data["fills"] if f["cost_recorded"]]
    assert recorded and all(f["fee"] is not None and f["tax"] is not None for f in recorded)
    # avg_fee_bps uses recorded-cost fills only
    bps = sum(f["fee"] for f in recorded) / sum(f["notional"] for f in recorded) * 10000
    assert data["costs"]["avg_fee_bps"] == pytest.approx(bps, rel=1e-6)


def test_a_fill_with_recorded_zero_is_recorded(env) -> None:
    fills = _get(env[0], RT_0050).json()["data"]["fills"]
    zero_tax = next(f for f in fills if f["booked_at"] == "2026-11-19T23:46:17Z")
    assert zero_tax["tax"] == 0.0 and zero_tax["cost_recorded"] is True


# -- 4. slippage -----------------------------------------------------------------

def test_slippage_is_not_modeled_even_when_the_summary_carries_zero(monkeypatch) -> None:
    accounts = copy.deepcopy(ACCOUNTS)
    for acct in accounts.values():
        acct["summary"]["avg_slippage_bps"] = 0.0
        acct["summary"]["metrics"] = {"avg_slippage_bps": 0.0}
    client = _client(_Store(accounts), _History(accounts), monkeypatch)
    data = _get(client, RT_0050).json()["data"]
    assert data["slippage"]["status"] == "not_modeled" and data["slippage"]["value_bps"] is None
    assert "avg_slippage_bps" not in json.dumps(data)


# -- 5. equity ---------------------------------------------------------------------

def test_equity_starts_on_2026_12_03_and_never_shows_the_false_jump(env) -> None:
    equity = _get(env[0], RT_0050).json()["data"]["equity"]
    sessions = [p["session"] for p in equity["series"]]
    assert sessions == sorted(sessions) and sessions[0] == "2026-12-03"
    assert equity["series_start"] == "2026-12-03" and "2026-12-03" in equity["series_start_reason"]
    raw = ACCOUNTS[RT_0050]["summary"]["pool_risk_snapshots"]
    assert equity["excluded_row_count"] == sum(1 for r in raw if r["as_of"] < "2026-12-03") > 0
    values = [p["equity"] for p in equity["series"]]
    assert 100929.08 not in [round(v, 2) for v in values]
    first = equity["series"][0]
    assert first["equity"] == pytest.approx(116455.28, abs=0.01)
    assert first["pnl"] == pytest.approx(first["equity"] - 100000.0, abs=1e-5)
    assert first["return_on_initial_cash"] == pytest.approx(first["pnl"] / 100000.0)
    # flat account: the last point equals the ledger cash
    last = equity["series"][-1]
    cash = ACCOUNTS[RT_0050]["summary"]["ledger_book"]["account_facts"]["cash"]
    assert last["equity"] == pytest.approx(cash, abs=0.01)
    day_moves = [abs(b - a) / a for a, b in zip(values, values[1:])]
    assert max(day_moves) < 0.05


def _shift_day(text: str, days: int) -> str:
    from datetime import datetime, timedelta

    parsed = datetime.fromisoformat(text.replace("Z", "+00:00")) + timedelta(days=days)
    return parsed.strftime("%Y-%m-%dT%H:%M:%SZ")


def _late_start_account(runtime_id: str, days: int = 30) -> Dict[str, Any]:
    """A real late start: fills, ledger turnover and equity rows all move together."""
    acct = copy.deepcopy(ACCOUNTS[runtime_id])
    for event in acct["history"]["events"]:
        event["created_at"] = _shift_day(event["created_at"], days)
        event["metadata"]["market_price_as_of"] = _shift_day(event["metadata"]["market_price_as_of"], days)
        if event["metadata"].get("as_of_trading_day"):
            event["metadata"]["as_of_trading_day"] = _shift_day(event["metadata"]["as_of_trading_day"], days)[:10]
    facts = acct["summary"]["ledger_book"]["account_facts"]
    facts["turnover_by_session"] = {_shift_day(k + "T00:00:00Z", days)[:10]: v
                                    for k, v in facts["turnover_by_session"].items()}
    first = min(taipei for taipei in (paper_results.taipei_session(e["metadata"]["market_price_as_of"])
                                      for e in acct["history"]["events"]))
    rows = acct["summary"]["pool_risk_snapshots"][-5:]
    for i, row in enumerate(rows):
        row["as_of"] = _shift_day(first + "T00:00:00Z", i)[:10]
    acct["summary"]["pool_risk_snapshots"] = rows
    return acct


def test_account_started_later_keeps_every_row(monkeypatch) -> None:
    accounts = copy.deepcopy(ACCOUNTS)
    accounts[RT_2330] = _late_start_account(RT_2330)
    history = _History(accounts)
    client = _client(_Store(accounts), history, monkeypatch)
    data = _get(client, RT_2330).json()["data"]
    equity = data["equity"]
    raw = accounts[RT_2330]["summary"]["pool_risk_snapshots"]
    assert min(f["trade_session"] for f in data["fills"]) == "2026-12-10"
    assert data["costs"]["matches_ledger"] is True
    assert equity["excluded_row_count"] == 0 and len(equity["series"]) == len(raw)
    assert equity["series_start"] == min(r["as_of"][:10] for r in raw) == "2026-12-10"
    assert "started on or after" in equity["series_start_reason"]


def _extended_0050(follow_up: int = 30) -> Dict[str, Any]:
    """0050 with follow-up fills; the ledger turnover window now begins 2026-12-16."""
    acct = copy.deepcopy(ACCOUNTS[RT_0050])
    template = acct["history"]["events"][-1]
    fee, tax = template["metadata"].get("fee") or 0.0, template["metadata"].get("tax") or 0.0
    for i in range(follow_up):
        e = copy.deepcopy(template)
        e["event_id"] = f"followup-{i}"
        e["created_at"] = _shift_day("2026-12-16T05:00:00Z", i)
        e["metadata"]["market_price_as_of"] = _shift_day("2026-12-16T00:00:00Z", i)
        acct["history"]["events"].append(e)
    facts = acct["summary"]["ledger_book"]["account_facts"]
    facts["fill_count"] += follow_up
    facts["total_costs"] = round(facts["total_costs"] + follow_up * (fee + tax), 6)
    facts["turnover_by_session"] = {k: v for k, v in facts["turnover_by_session"].items() if k >= "2026-12-16"}
    facts["turnover_by_session"]["2026-12-16"] = 1000.0
    return acct


def _assert_no_false_jump(equity: Dict[str, Any]) -> None:
    values = [round(p["equity"], 2) for p in equity["series"]]
    assert 100929.08 not in values
    assert equity["series_start"] == "2026-12-03" and equity["series"][0]["session"] == "2026-12-03"
    assert equity["excluded_row_count"] > 0


def test_first_fill_comes_from_history_not_the_turnover_window(monkeypatch) -> None:
    accounts = {RT_0050: _extended_0050()}
    # the ledger window no longer reaches the first fill, which is still 2026-11-10
    assert min(accounts[RT_0050]["summary"]["ledger_book"]["account_facts"]["turnover_by_session"]) == "2026-12-16"
    client = _client(_Store(accounts), _History(accounts), monkeypatch)
    data = _get(client, RT_0050).json()["data"]
    assert data["fills_total"] == 38 and min(f["trade_session"] for f in data["fills"]) == "2026-11-10"
    assert data["costs"]["matches_ledger"] is True
    _assert_no_false_jump(data["equity"])
    first = data["equity"]["series"][0]
    assert first["equity"] == pytest.approx(116455.28, abs=0.01)


def test_refused_history_still_serves_equity_with_the_conservative_cutoff(monkeypatch) -> None:
    accounts = {RT_0050: _extended_0050()}
    client = _client(_Store(accounts), _History(accounts, refuse={RT_0050}), monkeypatch)
    body = _get(client, RT_0050).json()
    data = body["data"]
    assert data["fills"] is None and data["status"] == "partial"
    _assert_no_false_jump(data["equity"])
    assert "2026-12-03" in data["equity"]["series_start_reason"]
    assert body["meta"]["surfaces"]["paper_account_history"]["reason"] == "paper_account_history_page_limit"


def test_first_fill_beyond_the_500_row_cap_still_sets_the_boundary(monkeypatch) -> None:
    accounts = {RT_0050: copy.deepcopy(ACCOUNTS[RT_0050])}
    events = accounts[RT_0050]["history"]["events"]
    for i in range(600):
        e = copy.deepcopy(events[-1])
        e["event_id"] = f"later-{i}"
        e["created_at"] = f"2027-01-02T00:{i // 60:02d}:{i % 60:02d}Z"
        e["metadata"]["market_price_as_of"] = "2027-01-02T00:00:00Z"
        events.append(e)
    client = _client(_Store(accounts), _History(accounts), monkeypatch)
    data = _get(client, RT_0050).json()["data"]
    assert len(data["fills"]) == 500 and data["fills_truncated"] is True
    assert min(f["trade_session"] for f in data["fills"]) == "2027-01-02"  # first fill is not in the page
    _assert_no_false_jump(data["equity"])


def test_unknown_first_fill_applies_the_cutoff(monkeypatch) -> None:
    accounts = copy.deepcopy(ACCOUNTS)
    client = _client(_Store(accounts), _History(accounts, refuse={RT_2330}), monkeypatch)
    equity = _get(client, RT_2330).json()["data"]["equity"]
    assert equity["series_start"] == "2026-12-03" and equity["excluded_row_count"] > 0


def test_ledger_refusal_keeps_equity_from_complete_history(monkeypatch) -> None:
    accounts = copy.deepcopy(ACCOUNTS)
    book = accounts[RT_0050]["summary"]["ledger_book"]
    book["refusal"] = {"code": "ledger_replay_failed", "at": "2099-01-01T00:00:00Z"}
    client = _client(_Store(accounts), _History(accounts), monkeypatch)
    data = _get(client, RT_0050).json()["data"]
    assert data["account"] is None and data["costs"]["matches_ledger"] is None
    _assert_no_false_jump(data["equity"])


# -- 6. binding, 404, tenant -------------------------------------------------------

def test_no_admitted_binding_is_200_empty_and_unknown_strategy_is_404(env) -> None:
    _, _, history = env
    # specs exist for the strategy but no binding is admitted for it
    store_no_binding = _Store({RT_0050: ACCOUNTS[RT_0050]})
    store_no_binding.list_runtime_bindings = lambda: []
    client = _client(store_no_binding, history, pytest.MonkeyPatch())
    resp = _get(client, RT_0050)
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["reason"] == "no_admitted_binding" and data["status"] == "empty"
    assert data["fills"] == [] and data["costs"] is None and data["equity"] is None
    assert history.calls == []
    assert client.get("/bff/strategies/strategy-unknown/paper-results", headers=HEADERS).status_code == 404


def test_binding_that_is_not_paper_returns_empty(monkeypatch) -> None:
    client = _client(_Store(ACCOUNTS, stage="live"), _History(ACCOUNTS), monkeypatch)
    data = _get(client, RT_0050).json()["data"]
    assert data["status"] == "empty" and data["fills"] == []


def test_a_strategy_of_another_tenant_is_not_readable(monkeypatch) -> None:
    history = _History(ACCOUNTS)
    client = _client(_Store(ACCOUNTS, tenant="tenant-other"), history, monkeypatch)
    data = _get(client, RT_0050).json()["data"]
    assert data["status"] == "empty" and data["reason"] == "no_admitted_binding"
    assert data["fills"] == [] and not data["account"] and not data["equity"]
    assert history.calls == []


def test_no_token_is_401(env) -> None:
    assert env[0].get(f"/bff/strategies/{_sid(RT_0050)}/paper-results").status_code == 401


def test_a_viewer_can_read_the_route(env) -> None:
    assert _get(env[0], RT_0050, VIEWER).status_code == 200


# -- 7. the two owner reads fail separately -------------------------------------------

def test_history_refused_still_returns_equity(monkeypatch) -> None:
    client = _client(_Store(ACCOUNTS), _History(ACCOUNTS, refuse={RT_0050}), monkeypatch)
    resp = _get(client, RT_0050)
    assert resp.status_code == 200
    body = resp.json()
    data, surfaces = body["data"], body["meta"]["surfaces"]
    assert data["status"] == "partial"
    assert data["fills"] is None and data["costs"] is None and data["fills_total"] is None
    assert len(data["equity"]["series"]) > 0 and data["account"]["fill_count"] == 8
    assert surfaces["paper_account_history"] == {
        "status": "unavailable", "source": "telemetry_paper_account_history",
        "reason": "paper_account_history_page_limit"}
    assert surfaces["paper_runtime_summary"]["status"] == "ok"


def test_history_timeout_is_unavailable_not_empty(monkeypatch) -> None:
    def timeout(runtime_id, binding_id):
        raise TimeoutError("owner read timed out")

    client = _client(_Store(ACCOUNTS), timeout, monkeypatch)
    body = _get(client, RT_0050).json()
    assert body["data"]["fills"] is None and body["data"]["status"] == "partial"
    assert body["meta"]["surfaces"]["paper_account_history"]["reason"] == "owner_read_failed:TimeoutError"


def test_summary_unavailable_still_returns_fills_and_costs(monkeypatch) -> None:
    store = _Store(ACCOUNTS)
    store.list_telemetry_summaries = lambda: []
    client = _client(store, _History(ACCOUNTS), monkeypatch)
    body = _get(client, RT_0050).json()
    data, surfaces = body["data"], body["meta"]["surfaces"]
    assert data["status"] == "partial" and data["equity"] is None and data["account"] is None
    assert len(data["fills"]) == 8 and data["costs"]["cost_total"] == pytest.approx(159.57, abs=0.01)
    assert data["costs"]["matches_ledger"] is None  # no ledger to compare with: not "true"
    assert surfaces["paper_runtime_summary"]["status"] == "unavailable"
    assert surfaces["paper_account_history"]["status"] == "ok"


def test_both_unavailable_is_unavailable(monkeypatch) -> None:
    store = _Store(ACCOUNTS)
    store.list_telemetry_summaries = lambda: []
    client = _client(store, _History(ACCOUNTS, refuse={RT_0050}), monkeypatch)
    data = _get(client, RT_0050).json()["data"]
    assert data["status"] == "unavailable" and data["fills"] is None and data["equity"] is None


# -- 9. owner call counts and cap ------------------------------------------------------

def test_one_history_read_and_one_summary_read_per_request(env) -> None:
    client, store, history = env
    assert _get(client, RT_0050).status_code == 200
    assert len(history.calls) == 1
    assert store.calls == {"bindings": 1, "telemetry": 1, "personas": 1}


def test_strategy_detail_makes_no_history_read(env) -> None:
    client, store, history = env
    assert client.get(f"/bff/strategies/{_sid(RT_0050)}", headers=HEADERS).status_code == 200
    assert history.calls == []
    assert store.calls["bindings"] == 1 and store.calls["telemetry"] == 1


def test_fills_are_capped_at_500_newest_with_the_total(monkeypatch) -> None:
    accounts = copy.deepcopy(ACCOUNTS)
    events = accounts[RT_0050]["history"]["events"]
    template = events[-1]
    extra = []
    for i in range(600):
        e = copy.deepcopy(template)
        e["event_id"] = f"extra-{i}"
        e["created_at"] = f"2027-01-01T00:{i // 60:02d}:{i % 60:02d}Z"
        extra.append(e)
    events.extend(extra)
    client = _client(_Store(accounts), _History(accounts), monkeypatch)
    data = _get(client, RT_0050).json()["data"]
    assert len(data["fills"]) == 500 and data["fills_total"] == 608 and data["fills_truncated"] is True
    assert data["fills"][0]["booked_at"] == "2027-01-01T00:09:59Z"
    # costs cover every fill, not only the returned page
    assert data["costs"]["history_fill_count"] == 608


# -- projection unit checks --------------------------------------------------------------

def test_taipei_session_boundaries() -> None:
    assert paper_results.taipei_session("2026-12-03T09:00:00+08:00") == "2026-12-03"
    assert paper_results.taipei_session("2026-12-03T00:00:00Z") == "2026-12-03"
    assert paper_results.taipei_session("2026-12-03T16:30:00Z") == "2026-12-04"
    assert paper_results.taipei_session(None) is None
    assert paper_results.taipei_session("garbage") is None


# -- review r2: independent reads, absent vs empty owner data, no metric read ----------

def _with_deadline(client: TestClient, seconds: float) -> TestClient:
    """Wrap the app so every request carries a management read deadline."""
    import time

    inner = client.app

    async def app(scope, receive, send):
        token = owner_reads.management_read_deadline.set(time.monotonic() + seconds)
        try:
            await inner(scope, receive, send)
        finally:
            owner_reads.management_read_deadline.reset(token)

    return TestClient(app)


def test_slow_summary_does_not_block_or_discard_history(monkeypatch) -> None:
    """Bindings answer at once, history starts then, the summary overruns the deadline."""
    import time

    store = _Store({RT_0050: ACCOUNTS[RT_0050]})
    inner = store.list_telemetry_summaries

    def slow():
        time.sleep(1.2)
        return inner()

    store.list_telemetry_summaries = slow
    history = _History(ACCOUNTS)
    client = _with_deadline(_client(store, history, monkeypatch), 0.5)
    body = _get(client, RT_0050).json()
    data, surfaces = body["data"], body["meta"]["surfaces"]
    assert len(history.calls) == 1, "history must start once the binding is known"
    assert data["status"] == "partial" and data["reason"] != "runtime_bindings_unavailable"
    assert len(data["fills"]) == 8 and data["costs"]["cost_total"] == pytest.approx(159.57, abs=0.01)
    assert data["equity"] is None and data["account"] is None
    assert surfaces["paper_account_history"]["status"] == "ok"
    assert surfaces["paper_runtime_summary"]["status"] == "unavailable"


def _without(key_path, account=RT_0050):
    acct = copy.deepcopy(ACCOUNTS[account])
    node = acct["summary"]
    for key in key_path[:-1]:
        node = node[key]
    node.pop(key_path[-1])
    return {account: acct}


def test_summary_without_pool_risk_snapshots_marks_equity_unavailable(monkeypatch) -> None:
    accounts = _without(["pool_risk_snapshots"])
    client = _client(_Store(accounts), _History(accounts), monkeypatch)
    body = _get(client, RT_0050).json()
    data, surfaces = body["data"], body["meta"]["surfaces"]
    assert data["equity"] is None and data["status"] == "partial"
    assert surfaces["paper_equity_series"] == {
        "status": "unavailable", "source": "telemetry_runtime_summaries", "reason": "pool_equity_history_missing"}
    assert len(data["fills"]) == 8 and data["account"]["fill_count"] == 8


def test_valid_empty_pool_risk_snapshots_is_an_ok_empty_series(monkeypatch) -> None:
    accounts = {RT_0050: copy.deepcopy(ACCOUNTS[RT_0050])}
    accounts[RT_0050]["summary"]["pool_risk_snapshots"] = []
    client = _client(_Store(accounts), _History(accounts), monkeypatch)
    body = _get(client, RT_0050).json()
    assert body["data"]["equity"]["series"] == [] and body["data"]["status"] == "ok"
    assert "paper_equity_series" not in body["meta"]["surfaces"]


def test_summary_without_ledger_facts_marks_account_unavailable(monkeypatch) -> None:
    accounts = _without(["ledger_book", "account_facts"])
    client = _client(_Store(accounts), _History(accounts), monkeypatch)
    body = _get(client, RT_0050).json()
    data, surfaces = body["data"], body["meta"]["surfaces"]
    assert data["account"] is None and data["status"] == "partial"
    assert data["costs"]["matches_ledger"] is None
    assert surfaces["paper_ledger_facts"]["reason"] == "ledger_account_facts_missing"
    assert len(data["equity"]["series"]) > 0


def test_paper_results_never_reads_the_slippage_metric(monkeypatch) -> None:
    """The route selects the binding without projecting any telemetry metric."""
    accounts = {RT_0050: copy.deepcopy(ACCOUNTS[RT_0050])}
    read = []

    class _Tracking(dict):
        def get(self, key, default=None):
            if key in ("avg_slippage_bps", "avg_slippage"):
                read.append(key)
            return super().get(key, default)

        def __getitem__(self, key):
            if key in ("avg_slippage_bps", "avg_slippage"):
                read.append(key)
            return super().__getitem__(key)

    accounts[RT_0050]["summary"]["avg_slippage_bps"] = 0.0
    store = _Store(accounts)
    store.list_telemetry_summaries = lambda: [_Tracking(copy.deepcopy(accounts[RT_0050]["summary"]))]
    client = _client(store, _History(accounts), monkeypatch)
    data = _get(client, RT_0050).json()["data"]
    assert data["slippage"]["status"] == "not_modeled" and data["slippage"]["value_bps"] is None
    assert read == []


# -- review r3: current ledger refusal, wrapped transport errors --------------------------

def _refused(account=RT_0050):
    acct = copy.deepcopy(ACCOUNTS[account])
    book = acct["summary"]["ledger_book"]
    book["refusal"] = {"code": "paper_ledger_persist_error", "at": "2026-12-15T08:21:00Z"}
    book["event_time"] = "2026-12-15T08:20:00Z"
    return {account: acct}


def test_current_ledger_refusal_hides_the_old_account_facts(monkeypatch) -> None:
    accounts = _refused()
    client = _client(_Store(accounts), _History(accounts), monkeypatch)
    body = _get(client, RT_0050).json()
    data, surfaces = body["data"], body["meta"]["surfaces"]
    assert data["status"] == "partial" and data["reason"] == "paper_ledger_facts_unavailable"
    assert data["account"] is None and data["costs"]["matches_ledger"] is None
    assert surfaces["paper_ledger_facts"]["status"] == "unavailable"
    assert surfaces["paper_ledger_facts"]["reason"] == "paper_ledger_persist_error"
    assert len(data["fills"]) == 8 and len(data["equity"]["series"]) > 0
    assert data["costs"]["cost_total"] == pytest.approx(159.57, abs=0.01)


def test_ledger_refusal_recovers_when_a_newer_book_is_stored(monkeypatch) -> None:
    accounts = _refused()
    book = accounts[RT_0050]["summary"]["ledger_book"]
    book["event_time"] = "2026-12-15T08:22:00Z"  # a book published after the refusal
    client = _client(_Store(accounts), _History(accounts), monkeypatch)
    body = _get(client, RT_0050).json()
    assert body["data"]["status"] == "ok" and body["data"]["account"]["fill_count"] == 8
    assert body["data"]["costs"]["matches_ledger"] is True
    assert "paper_ledger_facts" not in body["meta"]["surfaces"]


def test_refusal_together_with_history_failure_is_not_a_success(monkeypatch) -> None:
    accounts = _refused()
    client = _client(_Store(accounts), _History(accounts, refuse={RT_0050}), monkeypatch)
    data = _get(client, RT_0050).json()["data"]
    assert data["status"] == "partial" and data["fills"] is None and data["account"] is None
    assert len(data["equity"]["series"]) > 0


def test_wrapped_transport_timeout_is_a_nonempty_string_reason(monkeypatch) -> None:
    import urllib.error

    def wrapped(runtime_id, binding_id):
        raise urllib.error.URLError(TimeoutError("timed out"))

    client = _client(_Store(ACCOUNTS), wrapped, monkeypatch)
    body = _get(client, RT_0050).json()
    reason = body["meta"]["surfaces"]["paper_account_history"]["reason"]
    assert reason == "owner_read_failed:TimeoutError"


def test_summary_read_exception_keeps_its_reason(monkeypatch) -> None:
    import urllib.error

    class Typed(RuntimeError):
        reason = "telemetry_summaries_refused"

    store = _Store(ACCOUNTS)

    def boom():
        raise Typed("x")

    store.list_telemetry_summaries = boom
    body = _get(_client(store, _History(ACCOUNTS), monkeypatch), RT_0050).json()
    assert body["meta"]["surfaces"]["paper_runtime_summary"]["reason"] == "telemetry_summaries_refused"

    def wrapped():
        raise urllib.error.URLError(TimeoutError("timed out"))

    store.list_telemetry_summaries = wrapped
    body = _get(_client(store, _History(ACCOUNTS), monkeypatch), RT_0050).json()
    assert body["meta"]["surfaces"]["paper_runtime_summary"]["reason"] == "owner_read_failed:TimeoutError"
    assert len(body["data"]["fills"]) == 8


# -- review r3: decimal-safe ledger match and instant ordering at the cap ----------------

@pytest.mark.parametrize("delta,expected", [
    (0.01, True), (-0.01, True), (0.010001, False), (-0.010001, False)])
def test_ledger_match_tolerance_is_decimal_inclusive_at_both_signs(monkeypatch, delta, expected) -> None:
    accounts = copy.deepcopy(ACCOUNTS)
    facts = accounts[RT_2330]["summary"]["ledger_book"]["account_facts"]
    facts["total_costs"] = float(paper_results._dec(facts["total_costs"]) + paper_results._dec(delta))
    client = _client(_Store(accounts), _History(accounts), monkeypatch)
    costs = _get(client, RT_2330).json()["data"]["costs"]
    assert costs["matches_ledger"] is expected


def test_fill_count_mismatch_alone_fails_the_match(monkeypatch) -> None:
    accounts = copy.deepcopy(ACCOUNTS)
    accounts[RT_2330]["summary"]["ledger_book"]["account_facts"]["fill_count"] = 7
    client = _client(_Store(accounts), _History(accounts), monkeypatch)
    assert _get(client, RT_2330).json()["data"]["costs"]["matches_ledger"] is False


def test_cap_orders_by_instant_not_by_string(monkeypatch) -> None:
    accounts = {RT_0050: _extended_0050(500)}
    events = accounts[RT_0050]["history"]["events"]
    # newer by 500 ms but a shorter string prefix ordering would put it below "...20Z"
    events[8]["created_at"] = "2026-12-03T23:36:20.500Z"
    events[7]["created_at"] = "2026-12-03T23:36:20Z"
    fills = paper_results.project_fills(accounts[RT_0050]["history"])
    newer = [i for i, f in enumerate(fills) if f["booked_at"] == "2026-12-03T23:36:20.500Z"][0]
    older = [i for i, f in enumerate(fills) if f["booked_at"] == "2026-12-03T23:36:20Z"][0]
    assert newer < older


# -- unvalued owner rows (equity null, nulls.equity = no_known_owner_valuation) ------

def _unvalued_row(as_of: str) -> Dict[str, Any]:
    """The real RuntimeSummaryProjectionStore heartbeat row (test_pool_risk_snapshot)."""
    return {"as_of": as_of, "equity": None, "initial_cash": None, "gross_exposure": None,
            "nulls": {"equity": "no_known_owner_valuation"}}


def test_unvalued_first_row_keeps_session_start_and_owner_reason(monkeypatch) -> None:
    accounts = {RT_2330: _late_start_account(RT_2330)}
    rows = accounts[RT_2330]["summary"]["pool_risk_snapshots"]
    first = rows[0]["as_of"]
    rows[0] = _unvalued_row(first)
    client = _client(_Store(accounts), _History(accounts), monkeypatch)
    body = _get(client, RT_2330).json()
    equity = body["data"]["equity"]
    assert len(equity["series"]) == len(rows) == 5
    assert equity["series_start"] == first == "2026-12-10"
    head = equity["series"][0]
    assert head["session"] == "2026-12-10" and head["equity"] is None
    assert head["pnl"] is None and head["return_on_initial_cash"] is None
    assert head["null_reason"] == "equity_missing"
    assert equity["unvalued_row_count"] == 1 and equity["valued_row_count"] == 4
    assert equity["invalid_row_count"] == 0
    assert "paper_equity_series" not in body["meta"]["surfaces"]


def test_all_unvalued_rows_are_unavailable_not_an_empty_success(monkeypatch) -> None:
    accounts = {RT_2330: _late_start_account(RT_2330)}
    accounts[RT_2330]["summary"]["pool_risk_snapshots"] = [_unvalued_row("2026-12-10")]
    client = _client(_Store(accounts), _History(accounts), monkeypatch)
    body = _get(client, RT_2330).json()
    equity = body["data"]["equity"]
    assert [p["session"] for p in equity["series"]] == ["2026-12-10"] and equity["series_start"] == "2026-12-10"
    assert equity["valued_row_count"] == 0
    assert body["meta"]["surfaces"]["paper_equity_series"] == {
        "status": "unavailable", "source": "telemetry_runtime_summaries", "reason": "equity_missing"}
    assert body["data"]["status"] == "partial"
    assert paper_results.equity_unavailable_reason(equity) == "equity_missing"


# -- TELEMETRY-POOL-EQUITY-HISTORY-READ-20261215: every retained day, never a shortened whole ---

def _sixty_day_account() -> Dict[str, Any]:
    """The recorded 0050 account with 60 trading days from 2026-12-03 (real row shape)."""
    acct = copy.deepcopy(ACCOUNTS[RT_0050])
    template = acct["summary"]["pool_risk_snapshots"][-1]
    days, cursor = [], paper_results.datetime(2026, 12, 3)
    while len(days) < 60:
        if cursor.weekday() < 5:
            days.append(cursor.date().isoformat())
        cursor += paper_results.timedelta(days=1)
    rows = []
    for i, day in enumerate(days):
        row = copy.deepcopy(template)
        row.update(as_of=day, equity=100000.0 + i * 10, initial_cash=100000.0)
        rows.append(row)
    acct["summary"]["pool_risk_snapshots"] = rows
    acct["summary"]["pool_risk_snapshot_retained_days"] = 60
    return acct


def test_sixty_retained_days_start_2026_12_03_and_every_row_is_returned(monkeypatch) -> None:
    accounts = {RT_0050: _sixty_day_account()}
    client = _client(_Store(accounts), _History(accounts), monkeypatch)
    body = _get(client, RT_0050).json()
    equity = body["data"]["equity"]
    assert equity["series_start"] == "2026-12-03" and len(equity["series"]) == 60
    assert equity["excluded_row_count"] == 0 and equity["owner_retained_days"] == 60
    assert equity["history_incomplete_reason"] is None
    assert "paper_equity_series" not in body["meta"]["surfaces"]


def test_a_shortened_owner_list_is_named_incomplete_never_the_whole_history(monkeypatch) -> None:
    """The old owner read (last 20 rows, retained day count 60): the start has moved."""
    accounts = {RT_0050: _sixty_day_account()}
    accounts[RT_0050]["summary"]["pool_risk_snapshots"] = accounts[RT_0050]["summary"]["pool_risk_snapshots"][-20:]
    client = _client(_Store(accounts), _History(accounts), monkeypatch,
                     equity_read=_EquityRead(accounts, retained={RT_0050: 60}))
    body = _get(client, RT_0050).json()
    equity = body["data"]["equity"]
    assert equity["series"][0]["session"] != "2026-12-03" and len(equity["series"]) == 20
    assert equity["owner_retained_days"] == 60
    assert equity["history_incomplete_reason"] == "equity_history_incomplete"
    assert body["meta"]["surfaces"]["paper_equity_series"] == {
        "status": "unavailable", "source": "telemetry_runtime_summaries", "reason": "equity_history_incomplete"}
    assert body["data"]["status"] == "partial"


def _account_started_on_2026_12_03() -> Dict[str, Any]:
    """The 60-day account whose first fill is the recorded 0050 fill of 2026-12-03 (no earlier fill)."""
    acct = _sixty_day_account()
    acct["history"]["events"] = [e for e in acct["history"]["events"]
                                 if str(e.get("created_at") or "") >= "2026-12-03"]
    assert len(acct["history"]["events"]) == 1
    return acct


def test_account_started_on_2026_12_03_the_old_read_moves_the_start_and_the_new_read_keeps_it(monkeypatch) -> None:
    accounts = {RT_0050: _account_started_on_2026_12_03()}
    new_body = _get(_client(_Store(accounts), _History(accounts), monkeypatch), RT_0050).json()
    new = new_body["data"]["equity"]
    assert new["series_start"] == "2026-12-03" and len(new["series"]) == 60
    assert new["series"][0]["session"] == "2026-12-03" and new["history_incomplete_reason"] is None
    # The old read: the last 20 of the same 60 rows, the owner still saying 60 retained days.
    old_accounts = copy.deepcopy(accounts)
    old_accounts[RT_0050]["summary"]["pool_risk_snapshots"] = (
        old_accounts[RT_0050]["summary"]["pool_risk_snapshots"][-20:])
    old_body = _get(_client(_Store(old_accounts), _History(old_accounts), monkeypatch,
                            equity_read=_EquityRead(old_accounts, retained={RT_0050: 60})), RT_0050).json()
    old = old_body["data"]["equity"]
    assert old["series_start"] != "2026-12-03" and old["series_start"] == old["series"][0]["session"]
    assert len(old["series"]) == 20 and old["history_incomplete_reason"] == "equity_history_incomplete"


def test_rows_plus_excluded_count_equal_the_owner_retained_days(env) -> None:
    client, _store, _history = env
    for rt, acct in ACCOUNTS.items():
        equity = _get(client, rt).json()["data"]["equity"]
        retained = len(acct["summary"]["pool_risk_snapshots"])
        assert len(equity["series"]) + equity["invalid_row_count"] + equity["excluded_row_count"] == retained
        assert equity["owner_retained_days"] == retained


def test_equity_history_read_is_one_extra_owner_read_and_only_on_this_route(monkeypatch) -> None:
    store, history = _Store(ACCOUNTS), _History(ACCOUNTS)
    equity_read = _EquityRead(ACCOUNTS)
    client = _client(store, history, monkeypatch, equity_read=equity_read)
    assert _get(client, RT_0050).status_code == 200
    assert equity_read.calls == [RT_0050]
    assert len(history.calls) == 1 and store.calls == {"bindings": 1, "telemetry": 1, "personas": 1}
    assert client.get(f"/bff/strategies/{_sid(RT_0050)}", headers=HEADERS).status_code == 200
    assert client.get("/bff/strategies", headers=HEADERS).status_code in (200, 404)
    assert equity_read.calls == [RT_0050]


def test_equity_history_read_failure_is_a_typed_unavailable_equity_not_an_empty_series(monkeypatch) -> None:
    def boom(runtime_id):
        raise TimeoutError("owner slow")
    client = _client(_Store(ACCOUNTS), _History(ACCOUNTS), monkeypatch, equity_read=boom)
    body = _get(client, RT_0050).json()
    assert body["data"]["equity"] is None
    assert body["meta"]["surfaces"]["paper_equity_series"]["status"] == "unavailable"
    assert body["meta"]["surfaces"]["paper_equity_series"]["reason"]
    assert body["data"]["fills"]  # fills and costs still served


def test_single_read_rollover_to_another_binding_marks_equity_unavailable(monkeypatch) -> None:
    """The runtime swapped binding between the summary read and the equity read."""
    class _Rolled(_EquityRead):
        def __call__(self, runtime_id):
            body = super().__call__(runtime_id)
            body.update(binding_id="rb-rolled-over", runtime_binding_id="rb-rolled-over",
                        capital_pool_id="pool-persona-paper-rolled")
            return body
    client = _client(_Store(ACCOUNTS), _History(ACCOUNTS), monkeypatch, equity_read=_Rolled(ACCOUNTS))
    body = _get(client, RT_0050).json()
    assert body["data"]["equity"] is None
    assert body["meta"]["surfaces"]["paper_equity_series"] == {
        "status": "unavailable", "source": "telemetry_runtime_summaries",
        "reason": "pool_equity_history_binding_mismatch"}
    assert body["data"]["fills"] and body["data"]["account"] and body["data"]["costs"]


def test_single_read_with_another_account_pool_marks_equity_unavailable(monkeypatch) -> None:
    class _OtherPool(_EquityRead):
        def __call__(self, runtime_id):
            body = super().__call__(runtime_id)
            body["capital_pool_id"] = "pool-persona-paper-other"
            return body
    client = _client(_Store(ACCOUNTS), _History(ACCOUNTS), monkeypatch, equity_read=_OtherPool(ACCOUNTS))
    body = _get(client, RT_0050).json()
    assert body["data"]["equity"] is None
    assert body["meta"]["surfaces"]["paper_equity_series"]["reason"] == "pool_equity_history_binding_mismatch"


# -- BFF-TELEMETRY-JOIN-READ-TIME-20261225: a heartbeat during the request ------

HEARTBEAT = "2026-12-15T08:25:01.200000Z"  # after the request snapshot SNAP


def _clocked(monkeypatch, *, heartbeat_before, received="2026-12-15T08:25:01.500000Z"):
    """Controlled clock: the request starts at SNAP, the heartbeat lands before one owner read.

    ``heartbeat_before`` is "summary" (both reads carry it) or "equity" (only the
    equity read does); ``received`` is when each owner response arrives.
    """
    accounts = {RT_0050: copy.deepcopy(ACCOUNTS[RT_0050])}
    store = _Store(accounts)
    summaries, equity = store.list_telemetry_summaries, _EquityRead(accounts)
    beaten = {"done": False}

    def beat():
        accounts[RT_0050]["summary"]["collected_at"] = HEARTBEAT
        beaten["done"] = True

    def read_summaries():
        if heartbeat_before == "summary":
            beat()
            return summaries()
        out = summaries()  # served before the heartbeat
        beat()
        return out

    def read_equity(runtime_id):
        deadline = time.monotonic() + 5
        while not beaten["done"] and time.monotonic() < deadline:
            time.sleep(0.005)
        return equity(runtime_id)

    store.list_telemetry_summaries = read_summaries
    monkeypatch.setattr(management_service, "_owner_received_at", lambda: received)
    return _client(store, _History(accounts), monkeypatch, equity_read=read_equity)


@pytest.mark.parametrize("heartbeat_before", ["summary", "equity"])
def test_a_heartbeat_during_the_request_keeps_the_equity_section(monkeypatch, env, heartbeat_before) -> None:
    quiet = _get(env[0], RT_0050).json()
    body = _get(_clocked(monkeypatch, heartbeat_before=heartbeat_before), RT_0050).json()
    assert body["data"]["status"] == "ok"
    assert "paper_equity_series" not in body["meta"]["surfaces"]
    assert body["data"]["equity"] == quiet["data"]["equity"] and body["data"]["equity"]["series"]
    assert body["data"]["account"] == quiet["data"]["account"]
    assert body["meta"].get("snapshot_at") == quiet["meta"].get("snapshot_at")


@pytest.mark.parametrize("heartbeat_before,surface,reason", [
    ("summary", "paper_runtime_summary", "runtime_summary_not_current"),
    ("equity", "paper_equity_series", "pool_equity_history_binding_mismatch"),
])
def test_a_record_later_than_its_own_owner_response_is_refused(monkeypatch, heartbeat_before, surface, reason) -> None:
    client = _clocked(monkeypatch, heartbeat_before=heartbeat_before, received="2026-12-15T08:25:01.100000Z")
    body = _get(client, RT_0050).json()
    assert body["meta"]["surfaces"][surface]["reason"] == reason
    assert body["data"]["equity"] is None


def test_strategy_list_and_detail_keep_metrics_written_during_the_request(monkeypatch, env) -> None:
    def read(client):
        listed = client.get("/bff/strategies", headers=HEADERS).json()["data"]
        detail = client.get(f"/bff/strategies/{_sid(RT_0050)}", headers=HEADERS).json()["data"]
        return next(r for r in listed if r["id"] == _sid(RT_0050)), detail

    quiet = read(env[0])
    busy = read(_clocked(monkeypatch, heartbeat_before="summary"))
    keys = ("runtimeStatus", "pnl", "drawdown", "totalTrades", "metricsAsOf", "metricsResolution", "metricsReason")
    for before, during in zip(quiet, busy):
        assert {k: during.get(k) for k in keys} == {k: before.get(k) for k in keys}
    assert quiet[0]["totalTrades"] == 8
