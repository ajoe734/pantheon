"""Unavailable-position contracts through the real PM12 HTTP composition."""
from __future__ import annotations

import copy

import pytest

from services.control_plane.bff.test_bff_pm12_portfolio_book_contract import (
    HEADERS,
    _portfolio_store,
)


# Exact three summary shapes captured on hosted dev at 2026-12-03T08:33:46Z.
# Source: ~/claude-evidence/portfolio-positions-unavailable-20261203/
# hosted_telemetry_positions_20261203T0833Z.json (no credentials).
HOSTED_SUMMARIES = {
    "rt-3252fa75": {
        "binding_id": "rb-8d0d3156c98a40f58a3ebacdd4cd73ca", "state": "degraded",
        "position_count": None, "positions": [], "positions_status": "unavailable",
        "positions_unavailable_reason": "paper_account_fill_costs_missing",
        "executed_trade_count": None, "ledger_fill_count": 0,
    },
    "rt-ad81501b": {
        "binding_id": "rb-4da67abc1e0c45479f24a02c7da86bdc", "state": "degraded",
        "position_count": None, "positions": [], "positions_status": "unavailable",
        "positions_unavailable_reason": "paper_account_fill_costs_missing",
        "executed_trade_count": None, "ledger_fill_count": 0,
    },
    "rt-3b65a843": {
        "binding_id": "rb-d2ad01c55c6b4d249260c1f93f74def5", "state": "degraded",
        "position_count": None, "positions": [], "positions_status": "unavailable",
        "positions_unavailable_reason": "paper_account_futures_recovery_requires_settlement_history",
        "executed_trade_count": None, "ledger_fill_count": 0,
    },
}
# Identities from the accompanying hosted_bff_holdings_20261203T0833Z.json.
HOSTED_IDENTITIES = [
    ("rt-3252fa75", "039ad01f8bcd2b4aa466", "persona-6507750312870d03a241", "v12"),
    ("rt-ad81501b", "06d4775a9b6a8f63b311", "persona-2448c7053e33ea48da47", "v13"),
    ("rt-3b65a843", "a81b4fd15944698341aa", "persona-ee7112a829d38b9135ac", "v12"),
]
URL = "/bff/management/portfolio-book/holdings"


def _hosted_client(monkeypatch, *, summaries=None, telemetry_source="canonical"):
    records = copy.deepcopy(HOSTED_SUMMARIES if summaries is None else summaries)
    runtimes = []
    for rid, pool_key, persona_id, version in HOSTED_IDENTITIES:
        runtimes.append({
            "runtime_id": rid, "binding_id": HOSTED_SUMMARIES[rid]["binding_id"],
            "capital_pool_id": f"pool-persona-paper-{pool_key}", "persona_id": persona_id,
            "strategy_id": f"strategy-persona-{pool_key}",
            "artifact_id": f"artifact-persona-pool-{pool_key}-{version}",
            # Binding lookup metadata was not in the saved responses.
            "persona_capital_binding_id": f"test-binding-{rid}",
            "status": "active", "deployment_stage": "paper",
        })
    # The collection transport adds the runtime key to the saved keyed summary.
    records = {rid: {**row, "runtime_id": rid} for rid, row in records.items()}
    return _portfolio_store(
        monkeypatch, extra_runtime_bindings=runtimes, telemetry=records,
        telemetry_source=telemetry_source,
    )


def _get(client, **params):
    response = client.get(URL, headers=HEADERS, params={
        "runtime_id": ",".join(HOSTED_SUMMARIES), **params,
    })
    assert response.status_code == 200, response.text
    return response.json()


def test_recorded_hosted_positions_unavailable(monkeypatch):
    body = _get(_hosted_client(monkeypatch))
    assert len(body["data"]["items"]) == 3
    summary = body["data"]["summary"]
    assert summary["holding_count"] == body["page_info"]["total"] == body["meta"]["total"] == 0
    assert summary["positions_unavailable_runtime_count"] == 3
    assert summary["runtime_count"] == summary["telemetry_runtime_count"] == 3
    assert summary["incident_count"] == summary["degraded_source_count"] == 3
    assert summary["source_row_count"] == 0
    assert body["meta"]["surfaces"]["portfolio_book_holdings"]["status"] == "degraded"
    assert body["meta"]["surfaces"]["telemetry_summaries"]["status"] == "ok"
    assert {row["holding_id"] for row in body["data"]["items"]} == {
        f"{rid}:artifact-persona-pool-{pool_key}-{version}"
        for rid, pool_key, _, version in HOSTED_IDENTITIES
    }
    for row in body["data"]["items"]:
        reason = HOSTED_SUMMARIES[row["runtime_id"]]["positions_unavailable_reason"]
        assert row["positions_status"] == "unavailable"
        assert row["positions_unavailable_reason"] == reason
        assert row["symbol"] == ""
        assert row["instrument_id"] is None
        for field in ("quantity", "average_price", "mark_price", "market_value", "notional", "total_pnl"):
            assert row[field] is None
        assert row["source_status"] == "degraded"
        assert row["risk_state"] == "degraded_source"
        (issue,) = row["source_issues"]
        assert issue["code"] == "POSITIONS_UNAVAILABLE"
        assert issue["reason"] == issue["detail"] == reason
        assert "did not include" not in issue["message"]
        incident = next(i for i in body["meta"]["incidents"] if i["identity"]["portfolio_id"] == row["holding_id"])
        assert incident["source_issues"] == [issue]


def test_fill_event_gap_keeps_full_detail_without_inventing_a_holding(monkeypatch):
    summaries = copy.deepcopy(HOSTED_SUMMARIES)
    # Producer's second fail-closed path; only this reason/count is varied.
    detail = "fill_event_gap: runtime ledger fill_count=12 but 7 fill event(s) projected"
    summaries["rt-3252fa75"].update(
        positions_unavailable_reason=detail, ledger_fill_count=12, executed_trade_count=7,
        # Negative control: runtime totals / legacy identity cannot fill a withheld row.
        symbol="2317.TWSE", quantity=45, mark_price=225, market_value=10125, pnl=100,
    )
    body = _get(_hosted_client(monkeypatch, summaries=summaries), runtime_id="rt-3252fa75")
    (row,) = body["data"]["items"]
    (issue,) = row["source_issues"]
    assert issue["code"] == "POSITIONS_UNAVAILABLE"
    assert issue["reason"] == row["positions_unavailable_reason"] == "fill_event_gap"
    assert issue["detail"] == detail
    assert row["positions_status"] == "unavailable"
    assert row["symbol"] == ""
    for field in ("quantity", "average_price", "mark_price", "market_value", "notional", "total_pnl"):
        assert row[field] is None
    assert body["data"]["summary"]["holding_count"] == body["page_info"]["total"] == 0


@pytest.mark.parametrize("source_status", ["ok", "degraded", "stale"])
def test_real_instruments_keep_counts_values_and_error_semantics(monkeypatch, source_status):
    summaries = copy.deepcopy(HOSTED_SUMMARIES)
    rid = "rt-ad81501b"
    summaries[rid] = {
        "position_count": 2, "source_status": source_status,
        "positions": [
            {"symbol": "2330.TWSE", "quantity": 10, "average_price": 2000,
             "mark_price": 2200, "market_value": 22000},
            {"instrument_id": "ssf:2330:202612", "kind": "stock_future", "quantity": 1,
             "multiplier": 2000, "average_price": 2000, "mark_price": 2200},
        ],
    }
    body = _get(_hosted_client(monkeypatch, summaries=summaries))
    summary = body["data"]["summary"]
    assert summary["holding_count"] == body["page_info"]["total"] == 2
    assert summary["positions_unavailable_runtime_count"] == 2
    assert len(body["data"]["items"]) == 4
    held = [r for r in body["data"]["items"] if r["runtime_id"] == rid]
    assert {r["quantity"] for r in held} == {1, 10}
    assert {r["market_value"] for r in held} == {22000, 4400000}
    codes = {"ok": [], "degraded": ["DEGRADED_TELEMETRY"], "stale": ["STALE_TELEMETRY"]}
    for row in held:
        assert [i["code"] for i in row["source_issues"]] == codes[source_status]
        assert row["source_status"] == source_status
        assert row["positions_status"] is None
    # Other withheld runtimes still degrade the mixed surface.
    assert body["meta"]["surfaces"]["portfolio_book_holdings"]["status"] == "degraded"
    filtered = _get(_hosted_client(monkeypatch, summaries=summaries), runtime_id=rid)
    assert filtered["data"]["summary"]["positions_unavailable_runtime_count"] == 0
    assert filtered["meta"]["surfaces"]["portfolio_book_holdings"]["status"] == (
        "ok" if source_status == "ok" else "degraded"
    )


def test_placeholder_pages_and_filters_do_not_change_instrument_totals(monkeypatch):
    client = _hosted_client(monkeypatch)
    token = None
    ids = []
    for _ in range(3):
        body = _get(client, page_size=1, **({"page_token": token} if token else {}))
        assert body["page_info"]["total"] == body["data"]["summary"]["holding_count"] == 0
        assert body["data"]["summary"]["positions_unavailable_runtime_count"] == 3
        assert len(body["meta"]["incidents"]) == 3
        (row,) = body["data"]["items"]
        ids.append(row["holding_id"])
        token = body["page_info"]["next_page_token"]
    assert token is None
    assert len(set(ids)) == 3
    body = _get(client, runtime_id="rt-3252fa75")
    assert body["data"]["summary"]["positions_unavailable_runtime_count"] == 1
    assert len(body["data"]["items"]) == len(body["meta"]["incidents"]) == 1


@pytest.mark.parametrize("telemetry_source", ["missing", "unavailable", "canonical"])
def test_unreachable_telemetry_remains_unavailable(monkeypatch, telemetry_source):
    body = _get(_hosted_client(monkeypatch, summaries={}, telemetry_source=telemetry_source))
    assert body["meta"]["surfaces"]["portfolio_book_holdings"]["status"] == "unavailable"
    assert body["data"]["summary"]["holding_count"] == body["page_info"]["total"] == 0
    assert body["data"]["summary"]["positions_unavailable_runtime_count"] == 3
    assert len(body["data"]["items"]) == 3
    for row in body["data"]["items"]:
        assert [i["code"] for i in row["source_issues"]] == ["MISSING_TELEMETRY"]


def test_missing_row_fallback_and_explicit_flat_coverage(monkeypatch):
    summaries = copy.deepcopy(HOSTED_SUMMARIES)
    summaries["rt-3252fa75"] = {"binding_id": summaries["rt-3252fa75"]["binding_id"]}
    summaries["rt-ad81501b"] = {"positions": [], "position_count": 0, "stale": True}
    body = _get(_hosted_client(monkeypatch, summaries=summaries))
    rows = {r["runtime_id"]: r for r in body["data"]["items"]}
    assert set(rows) == {"rt-3252fa75", "rt-3b65a843"}
    assert [i["code"] for i in rows["rt-3252fa75"]["source_issues"]] == ["MISSING_HOLDING_ROW"]
    assert body["data"]["summary"]["positions_unavailable_runtime_count"] == 2
    assert body["data"]["summary"]["stale_row_count"] == 1
    assert body["data"]["summary"]["incident_count"] == 3
    assert body["meta"]["surfaces"]["portfolio_book_holdings"]["status"] == "degraded"


def test_explicit_positions_status_suppresses_missing_row_and_overrides_flat(monkeypatch):
    summaries = copy.deepcopy(HOSTED_SUMMARIES)
    summaries["rt-3252fa75"]["position_count"] = 0
    summaries["rt-ad81501b"].update(positions_status="pending", positions_unavailable_reason=None)
    body = _get(_hosted_client(monkeypatch, summaries=summaries))
    rows = {r["runtime_id"]: r for r in body["data"]["items"]}
    assert len(rows) == 3
    assert [i["code"] for i in rows["rt-3252fa75"]["source_issues"]] == ["POSITIONS_UNAVAILABLE"]
    assert rows["rt-ad81501b"]["source_issues"] == []
    assert rows["rt-ad81501b"]["positions_status"] == "pending"
