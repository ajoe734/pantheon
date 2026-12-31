"""Independent operator probe: raw owner evidence versus deliberately corrupted DTOs."""
from __future__ import annotations

import copy
import importlib.util
from importlib.machinery import SourceFileLoader
import io
import json
import math
import os
import subprocess
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from acceptance.trading_pulse_facts import (
    ambiguous_registry_identity,
    _proven_flat_paper_book, capital_return, ledger_pnl_facts, pnl_groups, pnl_scope)

PATH = Path(__file__).parent / "probes/trading-pulse-operator"
SPEC = importlib.util.spec_from_loader("trading_pulse_probe", SourceFileLoader("trading_pulse_probe", str(PATH)))
probe = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(probe)

AT = "2026-11-22T12:00:00Z"
START = "2026-11-01T00:00:00Z"


def served_rankings(world):
    """The product copies the pulse subtotals into rankings; a world may override them."""
    rankings = world["rankings"]
    groups = world["pulse"]["summary"].get("pnl_groups")
    return {**rankings, "summary": {"pnl_groups": groups, **rankings["summary"]}}


def lineage_ledger_fixture():
    """Narrow raw-owner shape from 07:36 amounts + 08:02 v2 identity receipt.

    The field-selected receipts omit raw currency maps. Supply an explicit
    synthetic ledger currency fact here; independent triad currency was TWD.
    Unknown/mixed currency is tested separately, never inferred from Pulse.
    """
    predecessor = "id_87c85ad9b5ea0920"
    lineage = ["id_a3df8cf03609e037", "id_364087cabf6712c2", predecessor, "binding_3"]
    times = ["00:00:00", "00:00:00", "01:39:41", "03:44:31", "03:48:22", "06:58:11",
             "08:16:40", "08:19:54", "12:29:30", "13:45:13", "14:24:36", "15:02:38",
             "15:02:53", "17:22:56", "19:56:56", "23:31:53", "23:35:28", "23:36:20"]
    observations = []
    for i, time in enumerate(times):
        obs = {"runtime_id": "runtime_3", "binding_id": predecessor, "as_of": f"2026-12-03T{time}Z",
               "status": "unknown", "reason": "invalid_ledger" if i < 9 else "marks_unavailable"}
        if i in (0, 1, 17):
            pnl = 16455.28419624998 if i == 17 else 16957.409708749983
            obs.update(status="known", reason=None, initial_cash=100000.0, equity=100000.0 + pnl,
                       pnl=pnl, currency=None, fill_count=8 if i == 17 else 7,
                       period_start_at="2026-11-10T07:01:46Z", valuation_method="fill_cash_ledger_mark_to_market")
        observations.append(obs)
    return {"runtime_id": "runtime_3", "binding_id": "binding_3", "tenant_id": "tenant_1",
            "paper_account_lineage_binding_ids": lineage, "initial_cash": 100000.0,
            "collected_at": "2026-12-12T08:02:31Z", "window": "latest", "ledger_fill_count": 8,
            "_currency_by_symbol": {"0050.TWSE": "TWD"}, "quarter_equity_observations": observations,
            "ledger_book": {"binding_id": "binding_3", "account_facts": {
                "binding_lineage": lineage, "cash": 116455.28419624998, "positions": [],
                "realized_pnl": 16614.850000000002, "total_costs": 159.56580375}}}


def test_missing_scalar_is_recovered_from_authorized_latest_raw_valuation():
    raw = lineage_ledger_fixture()
    original = copy.deepcopy(raw)
    facts = ledger_pnl_facts(raw, "binding_3")
    account = raw["ledger_book"]["account_facts"]
    expected = account["realized_pnl"] - account["total_costs"]
    assert facts["pnl"] == round(expected, 6)  # existing recovered-cash wire precision
    assert facts["pnl"] == pytest.approx(expected, abs=1e-6)
    assert facts["pnl"] == pytest.approx(account["cash"] - raw["initial_cash"], abs=1e-6)
    assert capital_return(facts, "paper", "binding_3") == pytest.approx(expected / 100000.0)
    assert pnl_scope(facts, "paper", "binding_3") == (
        "paper", "TWD", "2026-11-10T07:01:46Z", "2026-12-03T23:36:20Z", "fill_cash_ledger_mark_to_market")
    assert raw == original and "pnl" not in raw
    # Observation order and the fresh December 12 heartbeat do not change the
    # December 3 economic end. An explicit fresh heartbeat is also legitimate.
    raw["quarter_equity_observations"].reverse()
    raw["staleness"] = {"is_stale": False, "age_seconds": 4, "threshold_seconds": 300}
    assert ledger_pnl_facts(raw, "binding_3")["pnl_at"] == facts["pnl_at"]


@pytest.mark.parametrize("mutation", [
    "no_lineage", "book_lineage_only", "foreign_binding", "wrong_runtime", "missing_runtime", "wrong_binding",
    "unknown_latest", "invalid_latest", "later_invalid", "later_marks", "undated", "bad_start", "future_sample",
    "no_currency", "mixed_currency", "wrong_currency", "bad_capital", "conflicting_capital", "bad_equity",
    "bad_pnl", "bad_method", "conflicting_start", "conflicting_end", "conflicting_method", "newer_fills",
    "simultaneous_conflict", "stale", "age_stale", "failure", "book_binding", "book_tenant",
    "book_runtime", "book_cash", "book_costs", "book_unavailable", "foreign_tenant",
])
def test_unverified_observation_fallback_never_manufactures_pnl_or_scope(mutation):
    raw = lineage_ledger_fixture()
    obs = raw["quarter_equity_observations"][-1]
    if mutation in {"no_lineage", "book_lineage_only"}:
        raw.pop("paper_account_lineage_binding_ids")
        if mutation == "no_lineage":
            raw.pop("ledger_book")
    elif mutation == "foreign_binding":
        obs["binding_id"] = "foreign"
    elif mutation == "wrong_runtime":
        obs["runtime_id"] = "foreign"
    elif mutation == "foreign_tenant":
        obs["tenant_id"] = "foreign"
    elif mutation == "missing_runtime":
        raw.pop("runtime_id")
    elif mutation == "wrong_binding":
        raw["binding_id"] = "foreign"
    elif mutation == "unknown_latest":
        obs.update(status="unknown", reason="marks_unavailable")
    elif mutation == "invalid_latest":
        obs.update(reason="invalid_ledger")
    elif mutation in {"later_invalid", "later_marks"}:
        raw["quarter_equity_observations"].append({**obs, "as_of": "2026-12-04T00:00:00Z",
            "status": "unknown", "reason": "invalid_ledger" if mutation == "later_invalid" else "marks_unavailable"})
    elif mutation == "undated":
        obs["as_of"] = "unknown"
    elif mutation == "bad_start":
        obs["period_start_at"] = "2026-12-04T00:00:00Z"
    elif mutation == "future_sample":
        obs["as_of"] = "2026-12-13T00:00:00Z"
    elif mutation == "no_currency":
        raw.pop("_currency_by_symbol")
    elif mutation == "mixed_currency":
        raw["_currency_by_symbol"]["AAPL"] = "USD"
    elif mutation == "wrong_currency":
        obs["currency"] = "USD"
    elif mutation == "bad_capital":
        obs["initial_cash"] = 0
    elif mutation == "conflicting_capital":
        raw["initial_cash"] = 200000
    elif mutation == "bad_equity":
        obs["equity"] = 1
    elif mutation == "bad_pnl":
        obs["pnl"] = float("nan")
    elif mutation == "bad_method":
        obs["valuation_method"] = "net_ledger_pnl"
    elif mutation == "conflicting_start":
        raw["pnl_period_start_at"] = "2026-11-11T00:00:00Z"
    elif mutation == "conflicting_end":
        raw["pnl_at"] = "2026-12-01T00:00:00Z"
    elif mutation == "conflicting_method":
        raw["pnl_definition"] = "net_ledger_pnl"
    elif mutation == "newer_fills":
        raw["ledger_fill_count"] = 9
    elif mutation == "simultaneous_conflict":
        raw["quarter_equity_observations"].append({**obs, "pnl": 0, "equity": 100000})
    elif mutation == "stale":
        raw["staleness"] = {"is_stale": True}
    elif mutation == "age_stale":
        raw["staleness"] = {"age_seconds": 301, "threshold_seconds": 300}
    elif mutation == "failure":
        raw["_valuation_failure"] = {"code": "invalid_ledger", "at": "2026-12-04T00:00:00Z"}
    elif mutation == "book_binding":
        raw["ledger_book"]["binding_id"] = "foreign"
    elif mutation in {"book_tenant", "book_runtime"}:
        raw["ledger_book"]["paper_account"] = {
            "tenant_id" if mutation == "book_tenant" else "runtime_id": "foreign"}
    elif mutation == "book_cash":
        raw["ledger_book"]["account_facts"]["cash"] = 1
    elif mutation == "book_costs":
        raw["ledger_book"]["account_facts"]["total_costs"] = 0
    elif mutation == "book_unavailable":
        raw["ledger_book"]["account_facts"]["unavailable_reason"] = "invalid_ledger"
    facts = ledger_pnl_facts(raw, "binding_3")
    assert facts.get("pnl") is None
    assert capital_return(facts, "paper", "binding_3") is None
    assert pnl_groups([{"raw": facts, "stage": "paper", "binding_id": "binding_3", "persona_id": "p3"}]) == []


def test_current_binding_observation_needs_no_predecessor_lineage_and_equal_duplicates_are_unambiguous():
    raw = lineage_ledger_fixture()
    raw.pop("paper_account_lineage_binding_ids")
    for obs in raw["quarter_equity_observations"]:
        obs["binding_id"] = "binding_3"
    raw["quarter_equity_observations"].append(copy.deepcopy(raw["quarter_equity_observations"][-1]))
    assert ledger_pnl_facts(raw, "binding_3")["pnl"] == round(
        raw["ledger_book"]["account_facts"]["cash"] - raw["initial_cash"], 6)


def test_recovered_economic_starts_share_one_ledger_subtotal_and_zero_is_not_missing():
    raw = lineage_ledger_fixture()
    one = ledger_pnl_facts(raw, "binding_3")
    raw["quarter_equity_observations"][-1]["period_start_at"] = "2026-11-11T00:00:00Z"
    two = ledger_pnl_facts(raw, "binding_3")
    groups = pnl_groups([{"raw": r, "stage": "paper", "binding_id": "binding_3", "persona_id": p}
                         for p, r in (("p1", one), ("p2", two))])
    group, = groups
    assert (group["period_start_at"], group["value"]) == (one["pnl_period_start_at"], one["pnl"] + two["pnl"])
    assert group["covered_persona_count"] == group["eligible_persona_count"] == 2
    raw["pnl"] = 0
    assert ledger_pnl_facts(raw, "binding_3") is raw
    raw.pop("pnl")
    raw["quarter_equity_observations"][-1].update(pnl=0.0, equity=100000.0)
    raw["ledger_book"]["account_facts"].update(cash=100000.0, realized_pnl=0.0, total_costs=0.0)
    zero = ledger_pnl_facts(raw, "binding_3")
    assert zero["pnl"] == 0.0 and capital_return(zero, "paper", "binding_3") == 0.0


def fixture():
    people = [{"id": "p1", "name": "青禾", "tenant_id": "tenant-a"},
              {"id": "p2", "name": "澄川", "tenant_id": "tenant-a"},
              {"id": "p-probe", "name": "fixture", "tenant_id": "tenant-a", "metadata": {"is_probe": True}},
              {"id": "foreign", "name": "other", "tenant_id": "tenant-b"}]
    bindings = [{"runtime_id": "r-" + p["id"], "binding_id": "b-" + p["id"], "persona_id": p["id"],
                 "metadata": {"tenant_id": p["tenant_id"]}, "deployment_stage": "paper", "status": "active"} for p in people]
    raw = {"r-p1": {"runtime_id": "r-p1", "binding_id": "b-p1", "tenant_id": "tenant-a", "last_event_at": AT,
                      "pnl_at": AT, "pnl": -168.085, "pnl_currency": "TWD", "pnl_period_start_at": START,
                      "pnl_definition": "net_ledger_pnl", "drawdown_at": AT, "window": "1h", "drawdown": 0, "sharpe_ratio": None, "avg_slippage_bps": 0, "ledger_fill_count": 1},
           "r-p2": {"runtime_id": "r-p2", "binding_id": "b-p2", "tenant_id": "tenant-a", "last_event_at": AT,
                      "pnl_at": None, "pnl": None, "drawdown": None, "sharpe_ratio": None,
                      "avg_slippage_bps": 0, "ledger_fill_count": 0,
                      "fill_rate_details": {"status": "known", "numerator": 0, "denominator": 452, "unit": "shares",
                                            "basis": "filled_quantity_over_submitted_quantity", "window": {"start_at": START, "end_exclusive_at": AT}}}}
    scope = {"status": "verified", "tenant_id": "tenant-a", "persona_count": 2, "runtime_count": 2,
             "by_stage": {"paper": {"persona_count": 2, "runtime_count": 2}}}
    rows = []
    for person in people[:2]:
        r = raw["r-" + person["id"]]
        rows.append({"runtime_id": r["runtime_id"], "runtime_binding_id": r["binding_id"], "persona_id": person["id"], "persona_name": person["name"],
            "telemetry_summary": {"metrics": {k: r.get(k) for k in ("pnl", "drawdown", "sharpe_ratio", "avg_slippage_bps")}},
            "performance_context": {"latest_report_at": AT, "snapshot_at": AT, "pnl_at": r.get("pnl_at"), "fill_rate_details": r.get("fill_rate_details")},
            "latest_outcome": {}, "links": {"persona": "/management/personas/" + person["id"]}})
        rows[-1]["telemetry_summary"]["metrics"].update(total_trades=r["ledger_fill_count"], fill_rate=0 if person["id"] == "p2" else None)
    rows[1]["latest_outcome"] = {"journey_id": "tj-refused", "reason_code": "insufficient_cash", "source_event_id": "immutable-event",
        "required": 100034.3461, "available": 100000, "requested_quantity": 452, "currency": "TWD", "submitted_to_broker": False}
    rows[1]["links"]["journey"] = "/management/trade-journeys/tj-refused?tenant_id=tenant-a&environment=paper"
    summary = {"operator_scope": scope, "runtime_count": 2, "total_trades": 1, "pnl_groups": [
        {"stage": "paper", "currency": "TWD", "pnl_definition": "net_ledger_pnl", "period_start_at": START, "period_end_at": AT, "as_of": AT,
         "value": -168.085, "covered_persona_count": 1, "eligible_persona_count": 2}]}
    pulse = {"summary": summary, "runtime_rows": rows}
    blocks = []
    for metric in ("pnl", "drawdown", "fill_rate", "sharpe_ratio"):
        items = []
        for row in rows:
            value = row["telemetry_summary"]["metrics"].get(metric)
            if value is not None:
                items.append({"runtime_id": row["runtime_id"], "runtime_binding_id": row["runtime_binding_id"],
                    "persona_name": row["persona_name"], "links": row["links"], "ranking_metric_value": value,
                    "ranking_unit": "TWD" if metric == "pnl" else None,
                    "comparison_scope": {"unit": "TWD"} if metric == "pnl" else {},
                    "performance_context": copy.deepcopy(row["performance_context"])})
        blocks.append({"metric": metric, "items": items, "eligible_item_count": len(items), "missing_metric_count": 2 - len(items)})
    rankings = {"summary": {"operator_scope": copy.deepcopy(scope)}, "items": blocks}
    journey = {"journey_id": "tj-refused", "quantity": 452, "outcome": {"kind": "rejected", "reason_code": "insufficient_cash", "source_event_id": "immutable-event", "submitted_to_broker": False,
        "reason_detail": {"required": 100034.3461, "available": 100000, "requested_quantity": 452, "currency": "TWD"}}}
    return {"people": people, "bindings": bindings, "raw": raw, "pulse": pulse, "rankings": rankings, "journey": journey}


def fetcher(world):
    def fetch(path):
        parsed = urlsplit(path)
        if parsed.path == "/api/v1/personas":
            return {"data": world["people"]}
        if parsed.path == "/api/v1/runtime-bindings":
            return {"data": world["bindings"]}
        if parsed.path == "/bff/management/trading-pulse":
            return {"data": world["pulse"]}
        if parsed.path.endswith("/rankings"):
            return {"data": served_rankings(world)}
        if parsed.path.startswith("/api/v1/telemetry/"):
            return {"data": world["raw"][parsed.path.split("/")[-2]]}
        if parsed.path == "/bff/management/trade-journeys":
            q = parse_qs(parsed.query)
            assert q["to"] == [AT]
            return {"data": {"items": [world["journey"]] if q["q"] == ["b-p2"] else []}}
        raise AssertionError(path)
    return fetch


def test_probe_passes_independent_sources_with_zero_and_unknown():
    assert probe.check(fetcher(fixture()), "tenant-a")["passed"]


def retained_valuation_probe_fixture():
    """Independent raw receipt shape plus explicit, separately asserted DTOs.

    No product selector builds expectations. Keep the unknown second row and
    rejection roundtrip from the existing fixture; replace only the valued row.
    """
    world = fixture()
    raw = lineage_ledger_fixture()
    raw.update(runtime_id="r-p1", binding_id="b-p1", tenant_id="tenant-a")
    raw["paper_account_lineage_binding_ids"][-1] = "b-p1"
    raw["ledger_book"]["binding_id"] = "b-p1"
    for obs in raw["quarter_equity_observations"]:
        obs["runtime_id"] = "r-p1"
    world["raw"]["r-p1"] = raw
    row = world["pulse"]["runtime_rows"][0]
    # Explicit expected cash/time from the retained known observation receipt;
    # never call ledger_pnl_facts to construct the aggregate under test.
    row["telemetry_summary"]["metrics"].update(pnl=16455.284196, drawdown=None,
                                                avg_slippage_bps=None, total_trades=8)
    row["performance_context"].update(latest_report_at="2026-12-12T08:02:31Z",
        pnl_at="2026-12-03T23:36:20Z", pnl_period_start_at="2026-11-10T07:01:46Z")
    summary = world["pulse"]["summary"]
    summary["pnl_groups"] = [{"stage": "paper", "currency": "TWD",
        "pnl_definition": "fill_cash_ledger_mark_to_market", "period_start_at": "2026-11-10T07:01:46Z",
        "period_end_at": "2026-12-03T23:36:20Z", "as_of": "2026-12-03T23:36:20Z",
        "value": 16455.284196, "covered_persona_count": 1, "eligible_persona_count": 2}]
    summary["metric_coverage"] = {"pnl": {
        "available_count": 1, "missing_count": 1, "missing_runtime_ids": ["r-p2"]}}
    world["rankings"]["items"] = ranking_blocks(world["pulse"]["runtime_rows"])
    item = world["rankings"]["items"][0]["items"][0]
    item.update(ranking_metric_value=0.16455284, ranking_unit="fraction", comparison_scope={
        "stage": "paper", "unit": "fraction", "currency": "TWD",
        "definition": "fill_cash_ledger_mark_to_market", "period": {"basis": "return_on_capital"},
        "basis": "return_on_capital"})
    return world


def test_probe_retained_valuation_passes_consistency_metrics_groups_coverage_and_rankings():
    world = retained_valuation_probe_fixture()
    original = copy.deepcopy(world)
    assert probe.check(fetcher(world), "tenant-a") == {
        "passed": True, "failed": [], "runtime_count": 2, "persona_count": 2}
    assert world == original  # projection must not overwrite owner provenance


@pytest.mark.parametrize("mutation", [
    "lineage", "runtime", "tenant", "binding", "currency", "unknown", "later_invalid",
    "ambiguous", "stale", "failure", "period", "time", "equity",
])
def test_probe_retained_valuation_invalid_evidence_cannot_validate_aggregate(mutation):
    world = retained_valuation_probe_fixture()
    raw = world["raw"]["r-p1"]
    obs = raw["quarter_equity_observations"][-1]
    if mutation == "lineage":
        raw.pop("paper_account_lineage_binding_ids")
    elif mutation in {"runtime", "tenant", "binding"}:
        raw[{"runtime": "runtime_id", "tenant": "tenant_id", "binding": "binding_id"}[mutation]] = "foreign"
    elif mutation == "currency":
        obs["currency"] = "USD"
    elif mutation == "unknown":
        obs.update(status="unknown", reason="marks_unavailable")
    elif mutation == "later_invalid":
        raw["quarter_equity_observations"].append({**obs, "as_of": "2026-12-04T00:00:00Z",
                                                  "status": "unknown", "reason": "invalid_ledger"})
    elif mutation == "ambiguous":
        raw["quarter_equity_observations"].append({**obs, "pnl": 0, "equity": 100000})
    elif mutation == "stale":
        raw["staleness"] = {"is_stale": True}
    elif mutation == "failure":
        raw["_valuation_failure"] = {"code": "invalid_ledger", "at": "2026-12-04T00:00:00Z"}
    elif mutation == "period":
        obs["period_start_at"] = "2026-11-11T00:00:00Z"
    elif mutation == "time":
        obs["as_of"] = "2026-12-04T00:00:00Z"
    elif mutation == "equity":
        obs["equity"] = 1
    try:
        result = probe.check(fetcher(world), "tenant-a")
    except probe.Unverifiable:
        return
    assert not result["passed"]


def test_probe_retained_valuation_changed_ranking_sample_is_unverifiable():
    world = retained_valuation_probe_fixture()
    world["rankings"]["items"][0]["items"][0]["performance_context"]["pnl_at"] = AT
    with pytest.raises(probe.Unverifiable, match="ranking_sample_changed_during_read"):
        probe.check(fetcher(world), "tenant-a")


def test_probe_retained_valuation_moving_source_exhausts_bounded_reads():
    world = retained_valuation_probe_fixture()
    base = fetcher(world)
    calls = []

    def fetch(path):
        calls.append(path)
        if path == "/api/v1/telemetry/r-p1/summary":
            raw = copy.deepcopy(world["raw"]["r-p1"])
            # Every independently read sample moves after the pulse snapshot.
            raw["quarter_equity_observations"][-1]["as_of"] = (
                f"2026-12-04T00:00:{calls.count(path):02d}Z")
            return {"data": raw}
        return copy.deepcopy(base(path))

    with pytest.raises(probe.Unverifiable, match="source_changed_during_read:attempts=3"):
        probe.check(fetch, "tenant-a", attempts=3)
    assert calls.count("/bff/management/trading-pulse") == 3


def test_probe_retained_valuation_unchanged_source_still_detects_stale_pulse():
    world = retained_valuation_probe_fixture()
    world["pulse"]["runtime_rows"][0]["performance_context"]["pnl_at"] = AT
    assert "pulse_stale_against_unchanged_source" in probe.check(fetcher(world), "tenant-a")["failed"]


@pytest.mark.parametrize("wrong_excluded_count", [False, True])
def test_probe_three_trading_personas_pass_with_servant_telemetry_404(wrong_excluded_count):
    world = fixture()
    world["people"] += [
        {"id": "p3", "name": "衡岳", "tenant_id": "tenant-a"},
        {"id": "agora-servant", "name": "Agora Servant", "tenant_id": "tenant-a",
         "metadata": {"persona_class": "agora_servant"}},
    ]
    world["bindings"] += [
        {**world["bindings"][0], "persona_id": "p3", "runtime_id": "r-p3", "binding_id": "b-p3"},
        {"persona_id": "agora-servant", "runtime_id": "rt-persona-paper-servant",
         "runtime_binding_id": "rb-servant", "status": "active", "deployment_mode": "paper",
         "metadata": {"tenant_id": "tenant-a", "book_kind": "trader_servant_paper_book", "paper_only": True}},
    ]
    world["raw"]["r-p3"] = {**world["raw"]["r-p2"], "runtime_id": "r-p3", "binding_id": "b-p3"}
    world["pulse"]["runtime_rows"].append({**copy.deepcopy(world["pulse"]["runtime_rows"][1]),
        "runtime_id": "r-p3", "runtime_binding_id": "b-p3", "persona_id": "p3", "persona_name": "衡岳",
        "latest_outcome": {}, "links": {"persona": "/management/personas/p3"}})
    scope = world["pulse"]["summary"]["operator_scope"]
    scope.update(persona_count=3, runtime_count=3, excluded_non_trading_runtime_count=0 if wrong_excluded_count else 1,
                 by_stage={"paper": {"persona_count": 3, "runtime_count": 3}})
    world["rankings"]["summary"]["operator_scope"] = copy.deepcopy(scope)
    world["pulse"]["summary"]["runtime_count"] = 3
    world["pulse"]["summary"]["pnl_groups"][0]["eligible_persona_count"] = 3
    for block in world["rankings"]["items"]:
        if block["metric"] == "fill_rate":
            block["items"].append({**copy.deepcopy(block["items"][0]), "runtime_id": "r-p3", "runtime_binding_id": "b-p3",
                                   "persona_name": "衡岳", "links": {"persona": "/management/personas/p3"}})
            block["eligible_item_count"] += 1
        else:
            block["missing_metric_count"] += 1
    base, reads = fetcher(world), []

    def fetch(path):
        reads.append(path)
        if path == "/api/v1/telemetry/rt-persona-paper-servant/summary":
            raise probe.Unverifiable("source_http_404")
        return base(path)

    report = probe.check(fetch, "tenant-a")
    assert report["runtime_count"] == report["persona_count"] == 3
    assert report["passed"] is not wrong_excluded_count
    assert report["failed"] == (["excluded_non_trading_denominator_mismatch"] if wrong_excluded_count else [])
    assert not any("rt-persona-paper-servant" in path for path in reads)


@pytest.mark.parametrize("location", ["metadata", "top_level", "both"])
def test_probe_binding_tenant_wire_locations(location):
    # Viewer witness 2026-11-22T13:15Z: all four active owner bindings
    # omit top-level tenant_id and carry metadata.tenant_id instead.
    world = fixture()
    for binding in world["bindings"]:
        if location in {"top_level", "both"}:
            binding["tenant_id"] = binding["metadata"]["tenant_id"]
        if location == "top_level":
            binding.pop("metadata")
    assert probe.check(fetcher(world), "tenant-a") == {
        "passed": True, "failed": [], "runtime_count": 2, "persona_count": 2}


@pytest.mark.parametrize("binding_tenant,metadata_tenant", [
    ("tenant-a", "tenant-b"), ("tenant-b", "tenant-a"), (None, None),
])
def test_probe_cannot_verify_missing_or_conflicting_binding_tenant(binding_tenant, metadata_tenant):
    world = fixture()
    world["bindings"][0].update(tenant_id=binding_tenant, metadata={"tenant_id": metadata_tenant})
    with pytest.raises(probe.Unverifiable, match="independent_binding_tenant_unverified"):
        probe.check(fetcher(world), "tenant-a")


@pytest.mark.parametrize("inactive", [{"status": "retired"}, {"status": "FAILED"}, {"retired_at": AT}])
def test_probe_excludes_old_and_failed_bindings(inactive):
    world = fixture()
    old = {**world["bindings"][0], "runtime_id": "r-old", "binding_id": "b-old", **inactive}
    world["bindings"].append(old)
    assert probe.check(fetcher(world), "tenant-a")["passed"]


def test_probe_rejects_empty_aggregate_when_metadata_scoped_bindings_exist():
    world = fixture()
    world["pulse"]["runtime_rows"] = []
    report = probe.check(fetcher(world), "tenant-a")
    assert not report["passed"]
    assert "operator_roster_mismatch" in report["failed"]
    assert report["runtime_count"] == 2


def test_viewer_witness_wire_roster_has_three_operators_not_zero():
    # Minimal wire projection of the independent viewer sample captured at
    # 2026-11-22T13:15:36Z (owner-witness-20261122.json). Four active
    # metadata-scoped bindings; the release persona is marked data_scope=test.
    sample = [
        ("persona-d64835a203ce276b8fbb", "rt-49c1c3d1", "rb-23c9d71a91c5420dae77ca14eea9f988", "test"),
        ("persona-6507750312870d03a241", "rt-3252fa75", "rb-a2cb762c5aeb42ebbcf8f2e6894a1bc4", None),
        ("persona-2448c7053e33ea48da47", "rt-ad81501b", "rb-eb74118dd3ca4b169496b1c239087512", None),
        ("persona-ee7112a829d38b9135ac", "rt-3b65a843", "rb-2b0df30559154a93902c209b0318d95c", None),
    ]
    world = fixture()
    world["people"] = [{"id": pid, "tenant_id": "tenant-dev", "data_scope": scope} for pid, _, _, scope in sample]
    world["bindings"] = [{"persona_id": pid, "runtime_id": rid, "binding_id": bid,
        "metadata": {"tenant_id": "tenant-dev"}, "deployment_mode": "paper", "status": "active"}
        for pid, rid, bid, _ in sample]
    world["pulse"]["runtime_rows"] = []
    report = probe.check(fetcher(world), "tenant-dev")
    assert report["runtime_count"] == report["persona_count"] == 3
    assert not report["passed"] and "operator_roster_mismatch" in report["failed"]


@pytest.mark.parametrize("mutation", ["probe_row", "denominator", "zero_to_null", "unknown_to_zero", "remove_refusal", "wrong_amount", "wrong_unit", "wrong_name", "wrong_pnl_group", "ranking_probe"])
def test_probe_rejects_corrupted_aggregate(mutation):
    world = fixture()
    rows = world["pulse"]["runtime_rows"]
    if mutation == "probe_row":
        rows.append({**rows[0], "runtime_id": "r-p-probe", "runtime_binding_id": "b-p-probe"})
    elif mutation == "denominator":
        world["pulse"]["summary"]["operator_scope"]["persona_count"] = 3
    elif mutation == "zero_to_null":
        rows[1]["telemetry_summary"]["metrics"]["total_trades"] = None
    elif mutation == "unknown_to_zero":
        rows[1]["telemetry_summary"]["metrics"]["pnl"] = 0
    elif mutation == "remove_refusal":
        rows[1]["latest_outcome"] = {}
    elif mutation == "wrong_amount":
        rows[1]["latest_outcome"]["required"] = 99892
    elif mutation == "wrong_unit":
        rows[1]["performance_context"]["fill_rate_details"] = {**rows[1]["performance_context"]["fill_rate_details"], "unit": "orders"}
    elif mutation == "wrong_name":
        rows[1]["persona_name"] = "fake"
    elif mutation == "wrong_pnl_group":
        world["pulse"]["summary"]["pnl_groups"][0]["value"] = 168.085
    elif mutation == "ranking_probe":
        world["rankings"]["items"][0]["items"].append({"runtime_id": "r-p-probe", "runtime_binding_id": "b-p-probe"})
    report = probe.check(fetcher(world), "tenant-a")
    assert not report["passed"] and report["failed"]


@pytest.mark.parametrize("change", ["source_failure", "old_binding", "missing_identity", "missing_refusal_evidence"])
def test_lost_or_moving_sources_are_unverifiable(change):
    world = fixture()
    fetch = fetcher(world)
    if change == "source_failure":
        base = fetch
        def fetch(path):
            return {"data": [], "meta": {"status": "unavailable"}} if path == "/api/v1/personas" else base(path)
    elif change == "old_binding":
        world["raw"]["r-p2"]["binding_id"] = "old"
    elif change == "missing_identity":
        world["people"] = world["people"][1:]
    elif change == "missing_refusal_evidence":
        world["journey"]["outcome"].pop("source_event_id")
    with pytest.raises(probe.Unverifiable):
        probe.check(fetch, "tenant-a")


def closing_read_fetcher(path, rewrite, **retired):
    """The fixture plus one retired binding, where only the closing read of `path` is rewritten."""
    world = fixture()
    world["bindings"].append({"runtime_id": "r-old", "binding_id": "b-old", "persona_id": "p1", "status": "retired",
                              "metadata": {"tenant_id": "tenant-a"}, "deployment_stage": "paper", "updated_at": START, **retired})
    base, calls = fetcher(world), []

    def fetch(requested):
        calls.append(requested)
        doc = base(requested)
        if requested == path and calls.count(path) > 1:
            return {"data": rewrite(copy.deepcopy(doc["data"]))}
        return doc
    return fetch, calls


def patched(key, **change):
    return lambda data: [{**r, **change} if key in r.values() else r for r in data]


def first_patched(**change):
    return lambda data: [{**data[0], **change}, *data[1:]]


@pytest.mark.parametrize("path,rewrite", [
    ("/api/v1/runtime-bindings", patched("b-old", updated_at=AT)),
    ("/api/v1/runtime-bindings", lambda data: data[::-1]),
    ("/api/v1/personas", lambda data: data[::-1]),
])
def test_probe_ignores_retired_timestamp_and_order_changes(path, rewrite):
    plain, plain_calls = closing_read_fetcher(path, lambda data: data)
    fetch, calls = closing_read_fetcher(path, rewrite)
    assert probe.check(fetch, "tenant-a") == probe.check(plain, "tenant-a")
    assert calls == plain_calls and calls.count(path) == 2


@pytest.mark.parametrize("path,rewrite", [
    ("/api/v1/runtime-bindings", patched("b-p1", updated_at=AT)),
    ("/api/v1/runtime-bindings", patched("b-old", retired_at=AT)),
    ("/api/v1/runtime-bindings", patched("b-old", status="active")),
    ("/api/v1/runtime-bindings", patched("b-old", status="paused")),
    ("/api/v1/runtime-bindings", patched("b-old", metadata={"tenant_id": "tenant-b"})),
    ("/api/v1/runtime-bindings", patched("b-old", strategy_id="s9")),
    ("/api/v1/runtime-bindings", patched("b-old", persona_id="p2")),
    ("/api/v1/runtime-bindings", patched("b-old", binding_id="b-new")),
    ("/api/v1/runtime-bindings", patched("b-p1", status="paused")),
    ("/api/v1/runtime-bindings", lambda data: data[1:]),
    ("/api/v1/runtime-bindings", lambda data: data[:-1]),
    ("/api/v1/runtime-bindings", lambda data: data + [data[-1]]),
    ("/api/v1/personas", patched("p1", updated_at=AT)),
    ("/api/v1/personas", lambda data: data + [data[0]]),
    ("/api/v1/personas", first_patched(persona_id=["p1"])),
    ("/api/v1/personas", first_patched(persona_id={"id": "p1"})),
])
def test_probe_effective_or_unproven_roster_change_stays_unverifiable(path, rewrite):
    fetch, _ = closing_read_fetcher(path, rewrite)
    with pytest.raises(probe.Unverifiable, match="roster_changed_during_read"):
        probe.check(fetch, "tenant-a")


@pytest.mark.parametrize("order", [1, -1])
@pytest.mark.parametrize("closing", [1, 1.0])
def test_probe_rejects_a_json_type_change_in_a_classifier_flag(order, closing):
    fetch, calls = closing_read_fetcher(
        "/api/v1/personas", lambda data: patched("p-probe", metadata={"is_probe": closing})(data)[::order])
    with pytest.raises(probe.Unverifiable, match="roster_changed_during_read"):
        probe.check(fetch, "tenant-a")
    assert calls.count("/api/v1/personas") == 2


@pytest.mark.parametrize("claim", [
    {"binding_id": " b-p1 "},
    {"binding_id": "b-p1"},
    {"runtime_binding_id": "b-old", "binding_id": "b-p1"},
])
def test_probe_compares_a_retired_binding_without_its_own_identity_exactly(claim):
    fetch, _ = closing_read_fetcher("/api/v1/runtime-bindings", patched("r-old", updated_at=AT), **claim)
    with pytest.raises(probe.Unverifiable, match="roster_changed_during_read"):
        probe.check(fetch, "tenant-a")


def test_missing_environment_is_skip_not_pass(monkeypatch):
    for key in ("ACCEPTANCE_BFF_URL", "ACCEPTANCE_VIEWER_CLIENT_ID", "ACCEPTANCE_VIEWER_CLIENT_SECRET", "ACCEPTANCE_TENANT_ID"):
        monkeypatch.delenv(key, raising=False)
    assert probe.main() == 77


def test_stage_discovers_and_executes_probe_without_pythonpath_or_tenant(tmp_path):
    from scripts.dev_acceptance_stage import discover_probes
    found = next(p for p in discover_probes(PATH.parent) if p["id"] == "probe:trading-pulse-operator")
    assert found["owner"] == "BFF-TRADING-PULSE-OPERATOR-FACTS-20261122"
    assert found["executable"]
    env = {k: v for k, v in os.environ.items() if not k.startswith("ACCEPTANCE_") and k != "PYTHONPATH"}
    done = subprocess.run([str(PATH.resolve())], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30)
    assert done.returncode == 77, done.stderr
    assert json.loads(done.stdout)["unverifiable"] == "missing_environment"


@pytest.mark.parametrize("tenant_state", ["verified", "missing", "not_allowed"])
def test_stage_viewer_contract_verifies_tenant_without_extra_environment(monkeypatch, tenant_state, capsys):
    world = fixture()
    requests = []
    for k in ("ACCEPTANCE_TENANT_ID", "PYTHONPATH"):
        monkeypatch.delenv(k, raising=False)
    for k, v in {"ACCEPTANCE_BFF_URL": "https://bff.example", "ACCEPTANCE_VIEWER_CLIENT_ID": "viewer",
                 "ACCEPTANCE_VIEWER_CLIENT_SECRET": "private-client-secret"}.items():
        monkeypatch.setenv(k, v)
    def urlopen(req, timeout):
        assert timeout == 30
        requests.append(req)
        path = req.full_url.removeprefix("https://bff.example")
        if path == "/bff/auth/dev-login":
            assert req.method == "POST"
            body = {"access_token": "private-access-token"}
        else:
            assert req.method == "GET" and req.get_header("Authorization") == "Bearer private-access-token"
            assert req.get_header("X-tenant-id") is None
            if path == "/bff/me":
                body = {"data": {"tenant_id": None if tenant_state == "missing" else "tenant-a",
                                 "allowed_tenants": [] if tenant_state == "not_allowed" else ["tenant-a"]}}
            else:
                body = fetcher(world)(path)
        return io.BytesIO(json.dumps(body).encode())
    monkeypatch.setattr(probe.urllib.request, "urlopen", urlopen)
    assert probe.main() == (0 if tenant_state == "verified" else 77)
    output = capsys.readouterr().out
    assert "private-client-secret" not in output and "private-access-token" not in output
    if tenant_state != "verified":
        assert len(requests) == 2
        assert json.loads(output)["unverifiable"] == "viewer_tenant_unverified"


def test_rankings_keep_navigation_without_loading_journey_evidence():
    world = fixture()
    for block in world["rankings"]["items"]:
        for item in block["items"]:
            item["links"] = {k: v for k, v in item["links"].items() if k != "journey"}
    assert probe.check(fetcher(world), "tenant-a")["passed"]


@pytest.mark.parametrize("quantity", [452, None])
def test_live_journey_uses_viewer_allowed_binding_resolver(quantity):
    world = fixture()
    for b in world["bindings"]:
        b["deployment_stage"] = "live"
    scope = world["pulse"]["summary"]["operator_scope"]
    scope["by_stage"] = {"live": scope["by_stage"]["paper"]}
    world["rankings"]["summary"]["operator_scope"] = copy.deepcopy(scope)
    world["pulse"]["summary"]["pnl_groups"][0]["stage"] = "live"
    world["pulse"]["runtime_rows"][1]["latest_outcome"]["requested_quantity"] = quantity
    world["journey"].update(runtime_id="r-p2", quantity=quantity if quantity is not None else "***")
    def fetch(path):
        parsed = urlsplit(path)
        q = parse_qs(parsed.query)
        if parsed.path.endswith("/resolve"):
            assert q["environment"] == ["live"] and q["identifier_type"] == ["binding_id"]
            return {"data": {"journey_ids": ["tj-refused"] if q["q"] == ["b-p2"] else []}}
        if parsed.path == "/bff/management/trade-journeys":
            assert "q" not in q and q["page_size"] == ["200"] and q["to"] == [AT]
            return {"data": {"items": [world["journey"]] if q["persona_id"] == ["p2"] else []}}
        return fetcher(world)(path)
    assert probe.check(fetch, "tenant-a")["passed"]


def heartbeat_fetcher(world, advances):
    """Fake source: the heartbeat moves raw timestamps `advances` times, each
    right after the pulse was read (before the raw summaries), like the 15 s
    heartbeat; the pulse always reports the raw value of its own read."""
    base = fetcher(world)
    state = {"left": advances, "ticks": 0, "pulse_calls": 0}

    def fetch(path):
        parsed = urlsplit(path)
        if parsed.path == "/bff/management/trading-pulse":
            state["pulse_calls"] += 1
            snap = copy.deepcopy(world["pulse"])
            for row in snap["runtime_rows"]:
                raw = world["raw"][row["runtime_id"]]
                row["performance_context"]["latest_report_at"] = raw["last_event_at"]
            if state["left"] > 0:
                state["left"] -= 1
                state["ticks"] += 1
                for raw in world["raw"].values():
                    raw["last_event_at"] = f"2026-11-22T12:00:{state['ticks']:02d}Z"
            return {"data": snap}
        return copy.deepcopy(base(path))  # a real source returns fresh objects
    fetch.state = state
    return fetch


def test_consistent_on_first_read():
    world = fixture()
    fetch = heartbeat_fetcher(world, 0)
    report = probe.check(fetch, "tenant-a")
    assert report["passed"] and fetch.state["pulse_calls"] == 1


def test_consistent_on_a_later_attempt():
    world = fixture()
    fetch = heartbeat_fetcher(world, 3)
    report = probe.check(fetch, "tenant-a")
    assert report["passed"] and fetch.state["pulse_calls"] == 4


def test_never_consistent_is_unverifiable_with_attempt_count():
    world = fixture()
    fetch = heartbeat_fetcher(world, 100)
    with pytest.raises(probe.Unverifiable, match=r"source_changed_during_read:attempts=6"):
        probe.check(fetch, "tenant-a")
    assert fetch.state["pulse_calls"] == 6


def test_stale_pulse_against_unchanged_source_fails():
    world = fixture()
    world["raw"]["r-p2"]["last_event_at"] = "2026-11-22T13:00:00Z"
    fetch = fetcher(world)
    calls = []
    report = probe.check(lambda path: calls.append(path) or fetch(path), "tenant-a")
    assert not report["passed"] and "pulse_stale_against_unchanged_source" in report["failed"]
    assert sum(1 for c in calls if c == "/bff/management/trading-pulse") == 2


def test_time_budget_stops_retries_without_sleeping():
    world = fixture()
    ticks = iter(range(0, 1000, 100))
    fetch = heartbeat_fetcher(world, 100)
    with pytest.raises(probe.Unverifiable, match="time_budget"):
        probe.check(fetch, "tenant-a", clock=lambda: next(ticks), budget=240)


# Hosted shape seen on dev 2026-11-26 (BFF 8e67d240e, after #7872): raw
# telemetry pnl_currency is null; the ledger's positions, fills and marks are
# all TWD; paper runtimes emit pnl only on fills, so two runtimes have
# different pnl_at (two groups); one runtime has no PnL at all.
PNL3_AT = "2026-11-23T23:34:52Z"
TWD_FACTS = {"positions": [{"symbol": "2330.TW", "quantity": 1000, "currency": "TWD"}],
             "last_fill": {"symbol": "2330.TW", "currency": "TWD"}, "_currency_by_symbol": {"2330.TW": "TWD"}}


def ranking_blocks(rows):
    blocks = []
    for metric in ("pnl", "drawdown", "fill_rate", "sharpe_ratio"):
        items = [{"runtime_id": r["runtime_id"], "runtime_binding_id": r["runtime_binding_id"], "persona_name": r["persona_name"],
                  "links": r["links"], "ranking_metric_value": r["telemetry_summary"]["metrics"][metric],
                  "ranking_unit": "TWD" if metric == "pnl" else None,
                  "comparison_scope": {"unit": "TWD"} if metric == "pnl" else {},
                  "performance_context": copy.deepcopy(r["performance_context"])}
                 for r in rows if r["telemetry_summary"]["metrics"].get(metric) is not None]
        blocks.append({"metric": metric, "items": items, "eligible_item_count": len(items), "missing_metric_count": len(rows) - len(items)})
    return blocks


def hosted_fixture():
    world = fixture()
    person = {"id": "p3", "name": "遠山", "tenant_id": "tenant-a"}
    world["people"].insert(2, person)
    world["bindings"].append({"runtime_id": "r-p3", "binding_id": "b-p3", "persona_id": "p3",
                              "metadata": {"tenant_id": "tenant-a"}, "deployment_stage": "paper", "status": "active"})
    world["raw"]["r-p3"] = {**copy.deepcopy(world["raw"]["r-p1"]), "runtime_id": "r-p3", "binding_id": "b-p3",
                            "pnl_at": PNL3_AT, "pnl": 25.5, "drawdown_at": PNL3_AT, "ledger_fill_count": 2}
    for rid in ("r-p1", "r-p3"):
        world["raw"][rid].update(pnl_currency=None, **copy.deepcopy(TWD_FACTS))
    world["raw"]["r-p2"]["pnl_currency"] = None
    rows = world["pulse"]["runtime_rows"]
    r = world["raw"]["r-p3"]
    rows.append({**copy.deepcopy(rows[0]), "runtime_id": "r-p3", "runtime_binding_id": "b-p3", "persona_id": "p3", "persona_name": "遠山",
                 "links": {"persona": "/management/personas/p3"}})
    rows[2]["performance_context"]["pnl_at"] = PNL3_AT
    rows[2]["telemetry_summary"]["metrics"].update(pnl=25.5, total_trades=2)
    summary = world["pulse"]["summary"]
    summary["operator_scope"].update(persona_count=3, runtime_count=3, by_stage={"paper": {"persona_count": 3, "runtime_count": 3}})
    summary.update(runtime_count=3, total_trades=3)
    first = summary["pnl_groups"][0]
    first["eligible_persona_count"] = 3
    summary["pnl_groups"].append({**first, "period_end_at": PNL3_AT, "as_of": PNL3_AT, "value": 25.5})
    world["rankings"] = {"summary": {"operator_scope": copy.deepcopy(summary["operator_scope"])}, "items": ranking_blocks(rows)}
    return world


def test_hosted_shape_resolves_currency_from_ledger_not_raw_claim():
    world = hosted_fixture()
    assert probe.check(fetcher(world), "tenant-a") == {"passed": True, "failed": [], "runtime_count": 3, "persona_count": 3}


@pytest.mark.parametrize("mutation,failure", [
    ("group_currency", "pnl_group_scope_mismatch"),
    ("value_off_by_one", "pnl_group_value_mismatch"),
    ("covered", "pnl_group_denominator_mismatch"),
    ("eligible", "pnl_group_denominator_mismatch"),
    ("raw_claim_disagrees", "raw_pnl_currency_ledger_mismatch"),
])
def test_hosted_shape_still_rejects_wrong_groups(mutation, failure):
    world = hosted_fixture()
    group = world["pulse"]["summary"]["pnl_groups"][1]
    if mutation == "group_currency":
        group["currency"] = "USD"
    elif mutation == "value_off_by_one":
        group["value"] = 26.5
    elif mutation == "covered":
        group["covered_persona_count"] = 2
    elif mutation == "eligible":
        group["eligible_persona_count"] = 2
    elif mutation == "raw_claim_disagrees":
        world["raw"]["r-p3"]["pnl_currency"] = "USD"
    report = probe.check(fetcher(world), "tenant-a")
    assert not report["passed"] and failure in report["failed"]


@pytest.mark.parametrize("facts", [
    {"positions": [{"symbol": "2330.TW", "quantity": 1000, "currency": "TWD"}, {"symbol": "AAPL", "quantity": 5, "currency": "USD"}]},
    {"positions": [{"symbol": "2330.TW", "quantity": 1000}], "last_fill": None, "_currency_by_symbol": {}},
    {"ledgers": [{"pnl_currency_status": "mixed"}]},
], ids=["mixed", "unknown_active_position", "mixed_constituent_ledger"])
def test_mixed_or_unknown_currency_stays_out_of_expected_groups(facts):
    world = hosted_fixture()
    world["raw"]["r-p3"].update(copy.deepcopy(facts))
    report = probe.check(fetcher(world), "tenant-a")
    assert not report["passed"] and "pnl_group_scope_mismatch" in report["failed"]
    # #7872 keeps pnl_currency null there: no group and no pnl ranking for it.
    world["pulse"]["summary"]["pnl_groups"].pop()
    pnl = world["rankings"]["items"][0]
    pnl["items"] = [i for i in pnl["items"] if i["runtime_id"] != "r-p3"]
    pnl.update(eligible_item_count=1, missing_metric_count=2)
    assert probe.check(fetcher(world), "tenant-a")["passed"]


def test_raw_claim_agreeing_with_ledger_passes():
    world = hosted_fixture()
    for rid in ("r-p1", "r-p3"):
        world["raw"][rid]["pnl_currency"] = "twd"
    assert probe.check(fetcher(world), "tenant-a")["passed"]


def test_currency_needs_no_extra_request():
    world = hosted_fixture()
    calls = []
    fetch = fetcher(world)
    probe.check(lambda path: calls.append(path) or fetch(path), "tenant-a")
    assert sum(1 for c in calls if c.startswith("/api/v1/telemetry/")) == 3
    assert not any("position" in c or "ledger" in c for c in calls)


def test_exact_definition_prevents_same_dates_from_combining_unlike_pnl():
    world = hosted_fixture()
    raw = world["raw"]["r-p3"]
    raw.update(pnl_at=AT, pnl_definition="fill_cash_ledger_mark_to_market")
    world["pulse"]["runtime_rows"][2]["performance_context"]["pnl_at"] = AT
    world["rankings"]["items"][0]["items"][1]["performance_context"]["pnl_at"] = AT
    group = world["pulse"]["summary"]["pnl_groups"][1]
    group.update(period_end_at=AT, as_of=AT, pnl_definition="fill_cash_ledger_mark_to_market")
    assert probe.check(fetcher(world), "tenant-a")["passed"]
    # Same stage, currency and dates still do not authorize a common subtotal.
    group["value"] += world["raw"]["r-p1"]["pnl"]
    assert "pnl_group_value_mismatch" in probe.check(fetcher(world), "tenant-a")["failed"]


@pytest.mark.parametrize("mutation", ["end", "as_of", "definition", "duplicate"])
def test_exact_group_dates_definition_and_uniqueness_remain_assertions(mutation):
    world = hosted_fixture()
    group = world["pulse"]["summary"]["pnl_groups"][1]
    if mutation == "end":
        group["period_end_at"] = "2026-11-24T23:34:52Z"
    elif mutation == "as_of":
        group["as_of"] = AT
    elif mutation == "definition":
        group["pnl_definition"] = "gross_pnl"
    else:
        world["pulse"]["summary"]["pnl_groups"].append(copy.deepcopy(group))
    assert "pnl_group_scope_mismatch" in probe.check(fetcher(world), "tenant-a")["failed"]


@pytest.mark.parametrize("patch", [
    {"staleness": {"is_stale": True}},
    {"staleness": {"status": "stale"}},
    {"staleness": {"age_seconds": 301, "threshold_seconds": 300}},
    {"_valuation_failure": {"code": "missing_market_marks"}},
])
def test_stale_historical_row_cannot_contribute_to_current_group_or_ranking(patch):
    world = hosted_fixture()
    world["raw"]["r-p3"].update(copy.deepcopy(patch))
    assert "pnl_group_scope_mismatch" in probe.check(fetcher(world), "tenant-a")["failed"]
    world["pulse"]["summary"]["pnl_groups"].pop()
    for block in world["rankings"]["items"]:
        removed = sum(i["runtime_id"] == "r-p3" for i in block["items"])
        block["items"] = [i for i in block["items"] if i["runtime_id"] != "r-p3"]
        block["eligible_item_count"] -= removed
        block["missing_metric_count"] += removed
    assert probe.check(fetcher(world), "tenant-a")["passed"]
    # Per-row historic value stays visible: it is never converted to zero/null.
    assert world["pulse"]["runtime_rows"][2]["telemetry_summary"]["metrics"]["pnl"] == 25.5


def return_fixture(capital_source="observation", pnl=16957.40970875):
    world = hosted_fixture()
    raw = world["raw"]["r-p3"]
    raw.update(pnl=pnl, pnl_definition="fill_cash_ledger_mark_to_market")
    if capital_source == "top_level":
        raw["initial_cash"] = 100000
    else:
        raw["quarter_equity_observations"] = [{
            "runtime_id": "r-p3", "binding_id": "b-p3", "status": "known",
            "as_of": PNL3_AT, "period_start_at": START, "currency": "TWD",
            "valuation_method": "fill_cash_ledger_mark_to_market",
            "initial_cash": 100000, "equity": 100000 + pnl, "pnl": pnl}]
    row = world["pulse"]["runtime_rows"][2]
    row["telemetry_summary"]["metrics"]["pnl"] = pnl
    # Deliberately bogus derived values: acceptance must use raw capital.
    row.update(initial_cash=1, return_on_capital=999)
    group = world["pulse"]["summary"]["pnl_groups"][1]
    group.update(value=pnl, pnl_definition="fill_cash_ledger_mark_to_market")
    item = world["rankings"]["items"][0]["items"][1]
    item.update(ranking_metric_value=round(pnl / 100000, 8), ranking_unit="fraction",
                comparison_scope={"stage": "paper", "unit": "fraction", "currency": "TWD",
                    "definition": "fill_cash_ledger_mark_to_market",
                    "period": {"basis": "return_on_capital"}, "basis": "return_on_capital"})
    return world


@pytest.mark.parametrize("capital_source", ["observation", "top_level"])
@pytest.mark.parametrize("pnl", [16957.40970875, -168.085, 0])
def test_return_fraction_and_absolute_twd_coexist(capital_source, pnl):
    world = return_fixture(capital_source, pnl)
    calls = []
    fetch = fetcher(world)
    assert probe.check(lambda path: calls.append(path) or fetch(path), "tenant-a")["passed"]
    assert sum(c.startswith("/api/v1/telemetry/") for c in calls) == 3
    assert world["pulse"]["summary"]["pnl_groups"][1]["value"] == pnl
    assert world["rankings"]["items"][0]["items"][0]["ranking_unit"] == "TWD"


@pytest.mark.parametrize("mutation,failure", [
    ("cash_instead_of_ratio", "ranked_metric_mismatch"),
    ("false_ratio", "ranked_metric_mismatch"),
    ("unit", "ranked_unit_mismatch"),
    ("scope_unit", "ranked_unit_mismatch"),
    ("currency", "ranked_comparison_scope_mismatch"),
    ("basis", "ranked_comparison_scope_mismatch"),
    ("stage", "ranked_comparison_scope_mismatch"),
    ("definition", "ranked_comparison_scope_mismatch"),
])
def test_return_probe_rejects_corrupted_ratio_or_cohort(mutation, failure):
    world = return_fixture()
    item = world["rankings"]["items"][0]["items"][1]
    if mutation == "cash_instead_of_ratio":
        item["ranking_metric_value"] = 16957.40970875
    elif mutation == "false_ratio":
        item["ranking_metric_value"] = 0.2
    elif mutation == "unit":
        item["ranking_unit"] = "TWD"
    else:
        key = "unit" if mutation == "scope_unit" else mutation
        item["comparison_scope"][key] = "wrong"
    report = probe.check(fetcher(world), "tenant-a")
    assert failure in report["failed"]


@pytest.mark.parametrize("mutation", [
    "missing", "zero", "negative", "boolean", "nan", "binding", "runtime",
    "at", "period", "currency", "definition", "pnl", "equity", "conflicting_capital",
])
def test_return_needs_independent_exact_capital_sample(mutation):
    world = return_fixture()
    raw = world["raw"]["r-p3"]
    obs = raw["quarter_equity_observations"][0]
    if mutation == "missing":
        raw.pop("quarter_equity_observations")
    elif mutation in {"zero", "negative", "boolean", "nan"}:
        obs["initial_cash"] = {"zero": 0, "negative": -1, "boolean": True, "nan": float("nan")}[mutation]
    elif mutation == "conflicting_capital":
        raw["initial_cash"] = 200000
    else:
        key = {"binding": "binding_id", "runtime": "runtime_id", "at": "as_of",
               "period": "period_start_at", "definition": "valuation_method"}.get(mutation, mutation)
        obs[key] = 1 if mutation in {"pnl", "equity"} else "wrong"
    with pytest.raises(probe.Unverifiable, match="independent_capital_evidence_missing"):
        probe.check(fetcher(world), "tenant-a")


def test_return_rank_sample_moving_is_unverifiable():
    world = return_fixture()
    world["rankings"]["items"][0]["items"][1]["performance_context"]["pnl_at"] = AT
    with pytest.raises(probe.Unverifiable, match="ranking_sample_changed_during_read"):
        probe.check(fetcher(world), "tenant-a")


def test_ordinary_cash_ranking_still_requires_currency_unit():
    world = fixture()
    world["rankings"]["items"][0]["items"][0]["ranking_unit"] = "fraction"
    assert "ranked_unit_mismatch" in probe.check(fetcher(world), "tenant-a")["failed"]


# Hosted shape of 2026-12-03 13:45Z (Root 47099036020): after Taiwan close the
# producer's valuation attempt reports marks_unavailable at 13:45:13Z while the
# raw telemetry still holds a known reconciled quarter_equity observation at
# 2026-12-03T00:00:00Z and healthy heartbeats. BFF keeps valuation_status
# last_valued_sample and ranks all three rows.
CLOSE_START = "2026-11-20T00:00:00Z"
CLOSE_PNL_AT = "2026-12-03T00:00:00Z"
CLOSE_FAIL_AT = "2026-12-03T13:45:13Z"
CLOSE_SNAP_AT = "2026-12-03T13:46:30Z"
HOSTED_20261203_ROWS = (
    ("persona-ee7112a829d38b9135ac", "衡岳", "rt-3b65a843", "rb-2b0df30559154a93902c209b0318d95c",
     "0050.TWSE", 16957.40970875, 0.012, 3),
    ("persona-2448c7053e33ea48da47", "青禾", "rt-ad81501b", "rb-eb74118dd3ca4b169496b1c239087512",
     "2330.TWSE", 2564.09, 0.008, 3),
    ("persona-6507750312870d03a241", "澄川", "rt-3252fa75", "rb-a2cb762c5aeb42ebbcf8f2e6894a1bc4",
     "2317.TWSE", -184.95, 0.005, 1),
)


def after_close_20261203_fixture():
    people = [{"id": pid, "name": name, "tenant_id": "tenant-dev"}
              for pid, name, *_ in HOSTED_20261203_ROWS]
    bindings = [{"runtime_id": rid, "binding_id": bid, "persona_id": pid,
                 "metadata": {"tenant_id": "tenant-dev"}, "deployment_stage": "paper", "status": "active"}
                for pid, _, rid, bid, *_ in HOSTED_20261203_ROWS]
    raw = {}
    rows = []
    for pid, name, rid, bid, symbol, pnl, dd, fills in HOSTED_20261203_ROWS:
        raw[rid] = {
            "runtime_id": rid, "binding_id": bid, "tenant_id": "tenant-dev",
            "last_event_at": CLOSE_SNAP_AT, "collected_at": CLOSE_SNAP_AT,
            "pnl_at": CLOSE_PNL_AT, "pnl": pnl, "pnl_currency": None,
            "pnl_period_start_at": CLOSE_START,
            "pnl_definition": "fill_cash_ledger_mark_to_market",
            "drawdown_at": CLOSE_PNL_AT, "drawdown": dd,
            "sharpe_ratio": None, "avg_slippage_bps": 0, "ledger_fill_count": fills,
            "positions": [{"symbol": symbol, "quantity": 100, "currency": "TWD"}],
            "last_fill": {"symbol": symbol, "currency": "TWD"},
            "_currency_by_symbol": {symbol: "TWD"},
            "staleness": {"is_stale": False, "status": "fresh", "age_seconds": 12, "threshold_seconds": 300},
            "_valuation_attempt_at": CLOSE_SNAP_AT,
            "_valuation_failure": {
                "status": "marks_unavailable", "code": "marks_unavailable",
                "at": CLOSE_FAIL_AT, "symbols": [symbol],
            },
            "quarter_equity_observations": [
                {
                    "schema_version": "quarter_equity.v1", "status": "known",
                    "runtime_id": rid, "binding_id": bid,
                    "as_of": CLOSE_PNL_AT, "period_start_at": CLOSE_START,
                    "currency": "TWD", "valuation_method": "fill_cash_ledger_mark_to_market",
                    "initial_cash": 100000.0, "equity": 100000.0 + pnl, "pnl": pnl,
                    "fill_count": fills,
                },
                {
                    "schema_version": "quarter_equity.v1", "status": "unknown",
                    "reason": "marks_unavailable", "runtime_id": rid, "binding_id": bid,
                    "as_of": CLOSE_FAIL_AT,
                },
            ],
        }
        rows.append({
            "runtime_id": rid, "runtime_binding_id": bid,
            "persona_id": pid, "persona_name": name,
            "deployment_stage": "paper",
            "initial_cash": 100000.0,
            "return_on_capital": round(pnl / 100000.0, 8),
            "telemetry_summary": {"metrics": {
                "pnl": pnl, "drawdown": dd, "sharpe_ratio": None,
                "avg_slippage_bps": 0, "total_trades": fills, "fill_rate": None,
            }},
            "performance_context": {
                "latest_report_at": CLOSE_SNAP_AT, "snapshot_at": CLOSE_SNAP_AT,
                "pnl_at": CLOSE_PNL_AT, "pnl_period_start_at": CLOSE_START,
                "pnl_definition": "fill_cash_ledger_mark_to_market",
                "pnl_currency": "TWD", "source_status": "available",
                "valuation_status": "last_valued_sample",
                "valuation_failure_reason": "marks_unavailable",
            },
            "latest_outcome": {}, "links": {"persona": "/management/personas/" + pid},
        })
    scope = {"status": "verified", "tenant_id": "tenant-dev", "persona_count": 3, "runtime_count": 3,
             "by_stage": {"paper": {"persona_count": 3, "runtime_count": 3}}}
    total_pnl = sum(r[5] for r in HOSTED_20261203_ROWS)
    summary = {
        "operator_scope": scope, "runtime_count": 3,
        "total_trades": sum(r[7] for r in HOSTED_20261203_ROWS),
        "pnl_groups": [{
            "stage": "paper", "currency": "TWD",
            "pnl_definition": "fill_cash_ledger_mark_to_market",
            "period_start_at": CLOSE_START, "period_end_at": CLOSE_PNL_AT, "as_of": CLOSE_PNL_AT,
            "value": total_pnl, "covered_persona_count": 3, "eligible_persona_count": 3,
        }],
    }
    blocks = []
    for metric in ("pnl", "drawdown", "fill_rate", "sharpe_ratio"):
        items = []
        for row in rows:
            val = row["telemetry_summary"]["metrics"].get(metric)
            if val is None:
                continue
            if metric == "pnl":
                items.append({
                    "runtime_id": row["runtime_id"], "runtime_binding_id": row["runtime_binding_id"],
                    "persona_name": row["persona_name"], "links": row["links"],
                    "ranking_metric_value": row["return_on_capital"],
                    "ranking_unit": "fraction",
                    "comparison_scope": {
                        "stage": "paper", "unit": "fraction", "currency": "TWD",
                        "definition": "fill_cash_ledger_mark_to_market",
                        "period": {"basis": "return_on_capital"}, "basis": "return_on_capital",
                    },
                    "performance_context": copy.deepcopy(row["performance_context"]),
                })
            else:
                items.append({
                    "runtime_id": row["runtime_id"], "runtime_binding_id": row["runtime_binding_id"],
                    "persona_name": row["persona_name"], "links": row["links"],
                    "ranking_metric_value": val, "ranking_unit": "fraction",
                    "comparison_scope": {"stage": "paper", "unit": "fraction"},
                    "performance_context": copy.deepcopy(row["performance_context"]),
                })
        blocks.append({"metric": metric, "items": items,
                       "eligible_item_count": len(items), "missing_metric_count": 3 - len(items)})
    return {
        "people": people, "bindings": bindings, "raw": raw,
        "pulse": {"summary": summary, "runtime_rows": rows},
        "rankings": {"summary": {"operator_scope": copy.deepcopy(scope)}, "items": blocks},
    }


def after_close_fetcher(world):
    def fetch(path):
        parsed = urlsplit(path)
        if parsed.path == "/api/v1/personas":
            return {"data": world["people"]}
        if parsed.path == "/api/v1/runtime-bindings":
            return {"data": world["bindings"]}
        if parsed.path == "/bff/management/trading-pulse":
            return {"data": world["pulse"]}
        if parsed.path.endswith("/rankings"):
            return {"data": served_rankings(world)}
        if parsed.path.startswith("/api/v1/telemetry/"):
            return {"data": world["raw"][parsed.path.split("/")[-2]]}
        if parsed.path == "/bff/management/trade-journeys":
            return {"data": {"items": []}}
        raise AssertionError(path)
    return fetch


def test_after_close_last_valued_sample_passes_probe():
    world = after_close_20261203_fixture()
    calls = []
    base = after_close_fetcher(world)
    report = probe.check(lambda path: calls.append(path) or base(path), "tenant-dev")
    assert report == {"passed": True, "failed": [], "runtime_count": 3, "persona_count": 3}, report
    assert sum(1 for c in calls if c.startswith("/api/v1/telemetry/")) == 3
    assert not any("position" in c or "ledger" in c for c in calls)


def test_after_close_last_valued_sample_matches_actual_bff_service():
    from services.control_plane.bff.management_read_models import service as bff

    world = after_close_20261203_fixture()
    bff_rows = []
    for pid, name, rid, bid, *_ in HOSTED_20261203_ROWS:
        raw = world["raw"][rid]
        row = {
            "runtime_id": rid, "runtime_binding_id": bid,
            "persona_id": pid, "persona_name": name,
            "deployment_stage": "paper", "status": "active",
            "telemetry_summary": {"metrics": {
                "pnl": raw["pnl"], "drawdown": raw["drawdown"],
                "sharpe_ratio": raw["sharpe_ratio"], "avg_slippage_bps": raw["avg_slippage_bps"],
                "total_trades": raw["ledger_fill_count"], "fill_rate": None,
            }},
            "latest_outcome": {}, "links": {"persona": "/management/personas/" + pid},
        }
        bff._pulse_performance(row, raw, CLOSE_SNAP_AT)
        ctx = row["performance_context"]
        assert ctx["valuation_status"] == "last_valued_sample"
        assert ctx["source_status"] == "available"
        assert ctx["valuation_failure_reason"] == "marks_unavailable"
        bff_rows.append(row)

    world["pulse"]["runtime_rows"] = bff_rows
    world["pulse"]["summary"]["pnl_groups"] = bff._pulse_pnl_groups(bff_rows)
    ranking_inputs = [
        {
            **row,
            "pnl": row["telemetry_summary"]["metrics"]["pnl"],
            "drawdown": row["telemetry_summary"]["metrics"]["drawdown"],
            "fill_rate": row["telemetry_summary"]["metrics"]["fill_rate"],
            "sharpe_ratio": row["telemetry_summary"]["metrics"]["sharpe_ratio"],
        }
        for row in bff_rows
    ]
    world["rankings"]["items"] = bff._build_management_trading_pulse_ranking_blocks(ranking_inputs, limit=200)
    assert len(world["pulse"]["summary"]["pnl_groups"]) == 1
    assert world["pulse"]["summary"]["pnl_groups"][0]["covered_persona_count"] == 3
    for metric in ("pnl", "drawdown"):
        block = next(b for b in world["rankings"]["items"] if b["metric"] == metric)
        assert block["eligible_item_count"] == 3 and block["missing_metric_count"] == 0
    report = probe.check(after_close_fetcher(world), "tenant-dev")
    assert report == {"passed": True, "failed": [], "runtime_count": 3, "persona_count": 3}, report


def _exclude_row_from_after_close_world(world, runtime_id):
    excluded_pnl = world["raw"][runtime_id]["pnl"]
    group = world["pulse"]["summary"]["pnl_groups"][0]
    group["value"] -= excluded_pnl
    group["covered_persona_count"] -= 1
    for block in world["rankings"]["items"]:
        removed = sum(1 for item in block["items"] if item["runtime_id"] == runtime_id)
        block["items"] = [item for item in block["items"] if item["runtime_id"] != runtime_id]
        block["eligible_item_count"] -= removed
        block["missing_metric_count"] += removed


@pytest.mark.parametrize("staleness_patch", [
    {"is_stale": True, "status": "fresh", "age_seconds": 12, "threshold_seconds": 300},
    {"is_stale": False, "status": "stale", "age_seconds": 12, "threshold_seconds": 300},
    {"is_stale": False, "status": "fresh", "age_seconds": 301, "threshold_seconds": 300},
], ids=["is_stale", "status_stale", "age_over_threshold"])
def test_after_close_heartbeat_staleness_still_excludes_and_fails_if_ranked(staleness_patch):
    world = after_close_20261203_fixture()
    world["raw"]["rt-3252fa75"]["staleness"] = copy.deepcopy(staleness_patch)
    # Pulse ranks the heartbeat-stale row anyway: probe must fail, never pass or skip.
    report = probe.check(after_close_fetcher(world), "tenant-dev")
    assert not report["passed"]
    for expected_failure in (
        "pnl_group_denominator_mismatch",
        "ranked_comparison_scope_mismatch",
        "ranking_denominator_mismatch:pnl",
        "ranking_observation_coverage_mismatch:pnl",
        "ranking_denominator_mismatch:drawdown",
        "ranking_observation_coverage_mismatch:drawdown",
    ):
        assert expected_failure in report["failed"], report["failed"]
    # Once Pulse properly excludes the stale row from groups and rankings, and
    # says it is stale as the product does, probe passes.
    _exclude_row_from_after_close_world(world, "rt-3252fa75")
    for row in [*world["pulse"]["runtime_rows"], *world["pulse"].get("rankings", [])]:
        if row.get("runtime_id") == "rt-3252fa75":
            row.setdefault("performance_context", {}).update(source_status="stale", valuation_status="stale")
    assert probe.check(after_close_fetcher(world), "tenant-dev")["passed"]


@pytest.mark.parametrize("mutation", [
    "no_observations",
    "only_unknown_observation",
    "wrong_binding",
    "wrong_runtime",
    "earlier_as_of",
    "unreconciled_equity",
    "failure_missing_at",
    "failure_equal_pnl_at",
    "failure_before_pnl_at",
])
def test_valuation_failure_without_later_known_sample_at_pnl_at_excludes_and_fails_if_ranked(mutation):
    world = after_close_20261203_fixture()
    raw = world["raw"]["rt-3252fa75"]
    if mutation == "no_observations":
        raw.pop("quarter_equity_observations")
    elif mutation == "only_unknown_observation":
        raw["quarter_equity_observations"] = [raw["quarter_equity_observations"][1]]
    elif mutation == "wrong_binding":
        raw["quarter_equity_observations"][0]["binding_id"] = "rb-other"
    elif mutation == "wrong_runtime":
        raw["quarter_equity_observations"][0]["runtime_id"] = "rt-other"
    elif mutation == "earlier_as_of":
        raw["quarter_equity_observations"][0]["as_of"] = "2026-12-02T00:00:00Z"
    elif mutation == "unreconciled_equity":
        raw["quarter_equity_observations"][0]["equity"] = 1.0
    elif mutation == "failure_missing_at":
        raw["_valuation_failure"].pop("at")
    elif mutation == "failure_equal_pnl_at":
        raw["_valuation_failure"]["at"] = CLOSE_PNL_AT
    elif mutation == "failure_before_pnl_at":
        raw["_valuation_failure"]["at"] = "2026-12-02T23:59:59Z"
    report = probe.check(after_close_fetcher(world), "tenant-dev")
    assert not report["passed"]
    for expected_failure in (
        "pnl_group_denominator_mismatch",
        "ranked_comparison_scope_mismatch",
        "ranking_denominator_mismatch:pnl",
        "ranking_observation_coverage_mismatch:pnl",
        "ranking_denominator_mismatch:drawdown",
        "ranking_observation_coverage_mismatch:drawdown",
    ):
        assert expected_failure in report["failed"], report["failed"]
    _exclude_row_from_after_close_world(world, "rt-3252fa75")
    assert probe.check(after_close_fetcher(world), "tenant-dev")["passed"]


def test_all_three_rows_stale_when_ranked_reports_all_five_root_47099036020_codes():
    world = after_close_20261203_fixture()
    for raw in world["raw"].values():
        raw["quarter_equity_observations"] = [raw["quarter_equity_observations"][1]]
    report = probe.check(after_close_fetcher(world), "tenant-dev")
    assert not report["passed"]
    for expected_failure in (
        "pnl_group_scope_mismatch",
        "ranking_denominator_mismatch:drawdown",
        "ranking_denominator_mismatch:pnl",
        "ranking_observation_coverage_mismatch:drawdown",
        "ranking_observation_coverage_mismatch:pnl",
    ):
        assert expected_failure in report["failed"], report["failed"]


def test_facts_helpers_share_single_last_valued_sample_rule_across_callers():
    from acceptance.trading_pulse_facts import (
        fill_rate_facts,
        last_valued_sample_after_failure,
        pnl_groups,
        pnl_scope,
        source_stale,
    )

    world = after_close_20261203_fixture()
    raw = copy.deepcopy(world["raw"]["rt-3b65a843"])
    raw["fill_rate_details"] = {
        "status": "known", "numerator": 100, "denominator": 100, "unit": "shares",
        "window": {"start_at": CLOSE_START, "end_exclusive_at": CLOSE_PNL_AT},
    }
    bid = raw["binding_id"]
    assert last_valued_sample_after_failure(raw) is True
    assert source_stale(raw) is False
    assert source_stale(raw, binding_id=bid) is False
    assert pnl_scope(raw, "paper", bid) == (
        "paper", "TWD", CLOSE_START, CLOSE_PNL_AT, "fill_cash_ledger_mark_to_market"
    )
    assert len(pnl_groups([{"persona_id": "p1", "stage": "paper", "binding_id": bid, "raw": raw}])) == 1
    assert fill_rate_facts(raw, "0050.TWSE")["fill_rate_state"] == "known"

    # Timezone-equivalent offset is accepted; naive timestamps are rejected.
    tz_raw = copy.deepcopy(raw)
    tz_raw["quarter_equity_observations"][0]["as_of"] = "2026-12-03T08:00:00+08:00"
    tz_raw["_valuation_failure"]["at"] = "2026-12-03T21:45:13+08:00"
    assert source_stale(tz_raw, binding_id=bid) is False

    naive_raw = copy.deepcopy(raw)
    naive_raw["_valuation_failure"]["at"] = "2026-12-03T13:45:13"
    assert source_stale(naive_raw, binding_id=bid) is True

    # Heartbeat staleness overrides last_valued_sample across all callers.
    hb_stale = copy.deepcopy(raw)
    hb_stale["staleness"] = {"is_stale": True}
    assert source_stale(hb_stale, binding_id=bid) is True
    assert pnl_scope(hb_stale, "paper", bid) is None
    assert pnl_groups([{"persona_id": "p1", "stage": "paper", "binding_id": bid, "raw": hb_stale}]) == []
    assert fill_rate_facts(hb_stale, "0050.TWSE")["fill_rate_state"] == "stale"

    # Valuation failure without a known sample at pnl_at stays stale across all callers.
    no_sample = copy.deepcopy(raw)
    no_sample["quarter_equity_observations"] = [no_sample["quarter_equity_observations"][1]]
    assert last_valued_sample_after_failure(no_sample, binding_id=bid) is False
    assert source_stale(no_sample, binding_id=bid) is True
    assert pnl_scope(no_sample, "paper", bid) is None
    assert pnl_groups([{"persona_id": "p1", "stage": "paper", "binding_id": bid, "raw": no_sample}]) == []
    assert fill_rate_facts(no_sample, "0050.TWSE")["fill_rate_state"] == "stale"


def _book(pid, pnl, start, end, *, cash=None, stage="paper", currency="TWD",
          definition="fill_cash_ledger_mark_to_market"):
    raw = {"runtime_id": "r-" + pid, "binding_id": "b-" + pid, "pnl": pnl, "pnl_currency": currency,
           "pnl_period_start_at": start, "pnl_at": end, "pnl_definition": definition,
           "initial_cash": 100000.0, "cash": 100000.0 + pnl if cash is None else cash}
    return {"raw": raw, "stage": stage, "binding_id": "b-" + pid, "persona_id": pid}


def _oracle_and_bff_groups(facts):
    from services.control_plane.bff.management_read_models import service as bff

    rows = [{"persona_id": f["persona_id"], "deployment_stage": f["stage"],
             "portfolio_value": 100000.0 + f["raw"]["pnl"], "cash": f["raw"]["cash"],
             "telemetry_summary": {"metrics": {"pnl": f["raw"]["pnl"]}},
             "performance_context": {"source_status": "available", "metric_reasons": {},
                                     **{k: f["raw"][k] for k in ("pnl_currency", "pnl_period_start_at",
                                                                  "pnl_at", "pnl_definition")}}}
            for f in facts]
    fields = ("stage", "currency", "period_start_at", "period_end_at", "as_of", "pnl_definition",
              "value", "covered_persona_count", "eligible_persona_count")
    project = lambda groups: sorted((tuple(g[f] for f in fields) for g in groups), key=repr)
    oracle = pnl_groups(facts)
    assert project(oracle) == project(bff._pulse_pnl_groups(rows))
    return oracle


def test_flat_books_with_different_windows_form_one_subtotal_matching_bff():
    groups = _oracle_and_bff_groups([
        _book("p1", 16661.59, "2026-11-10T07:01:46Z", "2026-12-24T05:30:00Z"),
        _book("p2", 1905.28, "2026-11-12T01:00:03Z", "2026-12-23T05:29:58Z"),
        _book("p3", -588.75, "2026-11-18T02:10:00Z", "2026-12-18T05:00:00Z"),
    ])
    group, = groups
    assert group["value"] == pytest.approx(17978.12)
    assert (group["period_start_at"], group["as_of"]) == ("2026-11-10T07:01:46Z", "2026-12-24T05:30:00Z")


def test_open_books_group_by_taipei_mark_day_and_keep_scope_separation():
    start = "2026-11-10T07:01:46Z"
    groups = _oracle_and_bff_groups([
        # 17:00Z is already the next Taipei day, shared with p2.
        _book("p1", 1.0, start, "2026-12-23T17:00:00Z", cash=50000.0),
        _book("p2", 2.0, start, "2026-12-24T05:30:00Z", cash=50000.0),
        _book("p3", 4.0, start, "2026-12-23T05:30:00Z", cash=50000.0),
        _book("p4", 8.0, start, "2026-12-01T05:30:00Z"),  # flat: joins the latest open day
        _book("p5", 16.0, start, "2026-12-24T05:30:00Z", currency="USD"),
        _book("p6", 32.0, start, "2026-12-24T05:30:00Z", stage="live"),
        _book("p7", 64.0, start, "2026-12-24T05:30:00Z", definition="net_ledger_pnl"),
        _book("p8", 128.0, "2026-11-11T00:00:00Z", "2026-12-24T05:30:00Z", definition="net_ledger_pnl"),
    ])
    assert sorted(g["value"] for g in groups) == [4.0, 11.0, 16.0, 32.0, 64.0, 128.0]


def test_only_the_reconciling_ledger_sample_supplies_cash_for_the_open_book_day():
    start, early, late = "2026-11-10T07:01:46Z", "2026-12-23T05:30:00Z", "2026-12-24T05:30:00Z"

    def sample(book, cash, **patch):
        raw = book["raw"]
        return {"status": "known", "binding_id": book["binding_id"], "runtime_id": raw["runtime_id"],
                "as_of": raw["pnl_at"], "valuation_method": "fill_cash_ledger_mark_to_market",
                "initial_cash": 100000.0, "pnl": raw["pnl"], "equity": 100000.0 + raw["pnl"],
                "cash": cash, **patch}

    other = _book("p1", 1.0, start, early, cash=50000.0)
    open_book = _book("p2", 2.0, start, late, cash=50000.0)
    # Each decoy claims an all-cash book; none is the reconciling ledger sample.
    other["raw"]["quarter_equity_observations"] = [
        sample(other, 100001.0, valuation_method="net_ledger_pnl"),
        sample(other, 100001.0, binding_id="foreign"),
        sample(other, 100009.0, pnl=9.0, equity=100009.0),
        sample(other, 50000.0),
        sample(other, 100001.0, equity=1.0),
    ]
    assert sorted(g["value"] for g in pnl_groups([other, open_book])) == [1.0, 2.0]
    # With no reconciling sample the raw owner fields decide.
    other["raw"].update(cash=100001.0, quarter_equity_observations=[
        sample(other, 50000.0, valuation_method="net_ledger_pnl")])
    group, = pnl_groups([other, open_book])
    assert group["value"] == 3.0


def test_pnl_groups_member_runtime_ids_reproduces_root_52054260720_and_preserves_legacy_default():
    root_rows = (
        ("p1", "rt-3252fa75", -588.75, "2026-11-10T07:01:47Z", "2026-12-07T23:35:59Z"),
        ("p2", "rt-ad81501b", 1905.276509249985, "2026-11-10T07:01:48Z", "2026-12-07T23:35:59Z"),
        ("p3", "rt-3b65a843", 16661.588125, "2026-11-10T07:01:46Z", "2026-12-17T23:35:23Z"),
    )
    assert math.isclose(sum(r[2] for r in root_rows), 17978.114634249985, rel_tol=0, abs_tol=1e-12)
    facts = []
    for pid, rid, pnl, start, end in root_rows:
        fact = _book(pid, pnl, start, end)
        fact["raw"]["runtime_id"] = rid
        facts.append(fact)

    default_group, = _oracle_and_bff_groups(facts)
    assert "member_runtime_ids" not in default_group

    with_members, = pnl_groups(facts, include_members=True)
    assert with_members["period"] == "2026-11-10T07:01:46Z"
    assert with_members["period_start_at"] == "2026-11-10T07:01:46Z"
    assert with_members["period_end_at"] == "2026-12-17T23:35:23Z"
    assert with_members["as_of"] == "2026-12-17T23:35:23Z"
    assert with_members["value"] == pytest.approx(17978.114634249985, rel=0, abs=1e-12)
    assert with_members["covered_persona_count"] == 3
    assert with_members["eligible_persona_count"] == 3
    assert with_members["member_runtime_ids"] == ["rt-3252fa75", "rt-3b65a843", "rt-ad81501b"]

    # Reversed order and duplicate runtime_id still yield unique sorted member_runtime_ids;
    # top-level fact["runtime_id"] takes precedence when raw omits runtime_id.
    reversed_with_dup = []
    for fact in reversed(facts):
        no_raw_rid = copy.deepcopy(fact)
        rid = no_raw_rid["raw"].pop("runtime_id")
        no_raw_rid["runtime_id"] = rid
        reversed_with_dup.append(no_raw_rid)
    dup = copy.deepcopy(reversed_with_dup[0])
    dup["raw"]["pnl"] = 0.0
    reversed_with_dup.append(dup)
    deduped, = pnl_groups(reversed_with_dup, include_members=True)
    assert deduped["member_runtime_ids"] == ["rt-3252fa75", "rt-3b65a843", "rt-ad81501b"]


def test_pnl_groups_member_runtime_ids_includes_scoped_missing_pnl_member_without_inflating_coverage():
    b1 = _book("p1", 100.0, "2026-11-10T07:01:47Z", "2026-12-07T23:35:59Z")
    b2 = _book("p2", 200.0, "2026-11-10T07:01:48Z", "2026-12-17T23:35:23Z")
    b3 = _book("p3", None, "2026-11-09T00:00:00Z", "2026-12-10T00:00:00Z", cash=100000.0)
    b3["raw"].update(portfolio_value=100000.0)
    b4_stale = _book("p4", 500.0, "2026-11-01T00:00:00Z", "2026-12-17T23:35:23Z")
    b4_stale["raw"]["staleness"] = {"is_stale": True}
    facts = [b1, b2, b3, b4_stale]

    default_group, = pnl_groups(facts)
    assert "member_runtime_ids" not in default_group

    group, = pnl_groups(facts, include_members=True)
    assert group["member_runtime_ids"] == ["r-p1", "r-p2", "r-p3"]
    assert group["period_start_at"] == "2026-11-09T00:00:00Z"
    assert group["period_end_at"] == "2026-12-17T23:35:23Z"
    assert group["value"] == pytest.approx(300.0)
    assert group["covered_persona_count"] == 2
    assert group["eligible_persona_count"] == 4


def test_pnl_groups_member_runtime_ids_respects_open_day_scope_and_omits_non_ledger_groups():
    start = "2026-11-10T07:01:46Z"
    facts = [
        _book("p1", 1.0, start, "2026-12-23T17:00:00Z", cash=50000.0),
        _book("p2", 2.0, start, "2026-12-24T05:30:00Z", cash=50000.0),
        _book("p3", 4.0, start, "2026-12-23T05:30:00Z", cash=50000.0),
        _book("p4", 8.0, start, "2026-12-01T05:30:00Z"),
        _book("p5", 16.0, start, "2026-12-24T05:30:00Z", currency="USD"),
        _book("p6", 32.0, start, "2026-12-24T05:30:00Z", stage="live"),
        _book("p7", 64.0, start, "2026-12-24T05:30:00Z", definition="net_ledger_pnl"),
        _book("p8", 128.0, "2026-11-11T00:00:00Z", "2026-12-24T05:30:00Z", definition="net_ledger_pnl"),
    ]
    groups = pnl_groups(facts, include_members=True)
    by_value = {g["value"]: g for g in groups}
    assert by_value[11.0]["member_runtime_ids"] == ["r-p1", "r-p2", "r-p4"]
    assert by_value[4.0]["member_runtime_ids"] == ["r-p3"]
    assert by_value[16.0]["member_runtime_ids"] == ["r-p5"]
    assert by_value[32.0]["member_runtime_ids"] == ["r-p6"]
    assert "member_runtime_ids" not in by_value[64.0]
    assert "member_runtime_ids" not in by_value[128.0]


# --- TRADING-PULSE-WITNESS-PAUSED-PAPER-PNL-20261230 -------------------------
# Faithful Root 52685981233 paused flat-paper shape: unresumed market_input_stale
# pause, expired heartbeat (last_known_at + threshold_seconds), no _valuation_failure.
_PAUSED_SNAP = "2026-12-30T06:07:13Z"
_PAUSED_STALE_BLOCK = {
    "last_known_at": "2026-12-30T05:57:13Z",
    "age_seconds": 600,
    "threshold_seconds": 90,
}
_PAUSED_ROOT_ROWS = (
    ("persona-ee7112a829d38b9135ac", "衡岳", "rt-3b65a843", "rb-2b0df30559154a93902c209b0318d95c",
     "pred-hengyue", "0050.TWSE", 16661.588125, 16820.0, 158.411875,
     "2026-11-10T07:01:46Z", "2026-12-17T23:35:23Z", "2026-12-17T23:30:00Z", "2026-12-17T23:35:59Z", 10, True),
    ("persona-2448c7053e33ea48da47", "青禾", "rt-ad81501b", "rb-eb74118dd3ca4b169496b1c239087512",
     "pred-qinghe", "2330.TWSE", 1905.277125, 2005.277125, 100.0,
     "2026-11-10T07:01:48Z", "2026-12-07T23:35:59Z", "2026-12-07T23:30:00Z", "2026-12-07T23:36:30Z", 8, False),
    ("persona-6507750312870d03a241", "澄川", "rt-3252fa75", "rb-a2cb762c5aeb42ebbcf8f2e6894a1bc4",
     "pred-chengchuan", "2317.TWSE", -588.754687, -500.0, 88.754687,
     "2026-11-10T07:01:47Z", "2026-12-07T23:35:59Z", "2026-12-07T23:30:00Z", "2026-12-07T23:36:30Z", 6, False),
)


def paused_flat_paper_binding(pid, rid, bid, *, tenant="tenant-dev", status="paused",
                              stage="paper", reason="market_input_stale", resumed_at=None,
                              pool_id="pool-1"):
    return {
        "persona_id": pid,
        "runtime_id": rid,
        "runtime_binding_id": bid,
        "binding_id": bid,
        "tenant_id": tenant,
        "capital_pool_id": pool_id,
        "deployment_stage": stage,
        "deployment_mode": stage,
        "status": status,
        "metadata": {
            "tenant_id": tenant,
            "session_admission": {"reason_code": reason, "resumed_at": resumed_at},
        },
    }


def paused_flat_paper_raw(rid, bid, pred, symbol, pnl, realized, costs, start, end,
                          fill_at, book_at, fills, *, tenant="tenant-dev",
                          include_scalar=False, stale=True, pool_id="pool-1"):
    lineage = [pred, bid]
    equity = 100000.0 + pnl
    obs = {
        "schema_version": "quarter_equity.v1",
        "status": "known",
        "reason": None,
        "runtime_id": rid,
        "binding_id": pred,
        "as_of": end,
        "period_start_at": start,
        "currency": None,
        "valuation_method": "fill_cash_ledger_mark_to_market",
        "initial_cash": 100000.0,
        "equity": equity,
        "pnl": pnl,
        "fill_count": fills,
        "mark_refs": [],
    }
    raw = {
        "runtime_id": rid,
        "binding_id": bid,
        "tenant_id": tenant,
        "capital_pool_id": pool_id,
        "deployment_stage": "paper",
        "paper_account_lineage_binding_ids": lineage,
        "collected_at": _PAUSED_SNAP,
        "last_event_at": _PAUSED_SNAP,
        "window": "latest",
        "positions_source": "ledger_book",
        "position_count": 0,
        "positions": [],
        "ledger_cash": equity,
        "ledger_cash_fill_count": fills,
        "ledger_fill_count": fills,
        "executed_trade_count": fills,
        "_counted_fill_through": fills,
        "_currency_by_symbol": {symbol: "TWD"},
        "last_fill": {"symbol": symbol, "currency": "TWD", "at": fill_at},
        "quarter_equity_observations": [obs],
        "ledger_book": {
            "revision": 5,
            "event_time": book_at,
            "binding_id": bid,
            "paper_account": {
                "tenant_id": tenant,
                "runtime_id": rid,
                "capital_pool_id": pool_id,
                "deployment_mode": "paper",
            },
            "account_facts": {
                "ledger_revision": 5,
                "binding_lineage": list(lineage),
                "initial_cash": 100000.0,
                "cash": equity,
                "fill_count": fills,
                "positions": [],
                "realized_pnl": realized,
                "total_costs": costs,
            },
        },
        "fill_rate_details": {
            "status": "known",
            "numerator": 100,
            "denominator": 100,
            "unit": "shares",
            "window": {"start_at": start, "end_exclusive_at": end},
        },
    }
    if include_scalar:
        raw.update(
            pnl=pnl,
            initial_cash=100000.0,
            portfolio_value=equity,
            cash=equity,
            pnl_at=end,
            pnl_period_start_at=start,
            pnl_definition="fill_cash_ledger_mark_to_market",
        )
    if stale:
        raw["staleness"] = copy.deepcopy(_PAUSED_STALE_BLOCK)
        raw["last_heartbeat_at"] = _PAUSED_STALE_BLOCK["last_known_at"]
        raw["health_summary"] = {"telemetry": "degraded"}
    return raw


def paused_three_row_world(*, status="paused", reason="market_input_stale", resumed_at=None):
    people = [{"id": pid, "name": name, "tenant_id": "tenant-dev"}
              for pid, name, *_ in _PAUSED_ROOT_ROWS]
    bindings = [
        paused_flat_paper_binding(pid, rid, bid, status=status, reason=reason, resumed_at=resumed_at,
                                  pool_id=f"pool-{idx}")
        for idx, (pid, _, rid, bid, *_) in enumerate(_PAUSED_ROOT_ROWS)
    ]
    raws = {
        rid: paused_flat_paper_raw(
            rid, bid, pred, sym, pnl, realized, costs, start, end, fill_at, book_at, fills,
            include_scalar=include_scalar, pool_id=f"pool-{idx}",
        )
        for idx, (_, _, rid, bid, pred, sym, pnl, realized, costs, start, end, fill_at, book_at, fills, include_scalar)
        in enumerate(_PAUSED_ROOT_ROWS)
    }
    return people, bindings, raws


def _build_bff_pulse_world(people, bindings, raws):
    from services.control_plane.bff.management_read_models import service as bff

    by_pid = {p["id"]: p for p in people}
    books = []
    bff_rows = []
    for binding in bindings:
        rid, bid, pid = binding["runtime_id"], binding["binding_id"], binding["persona_id"]
        raw = raws[rid]
        # The product's own row projection, so served counts and flat fields are real.
        row = bff._project_operator_runtime_state_row(
            None, binding, telemetry_summary_record=raw, prefetched=True)
        row.update(persona_name=by_pid[pid]["name"], tenant_id=binding["tenant_id"],
                   latest_outcome={}, links={"persona": "/management/personas/" + pid})
        bff._pulse_performance(row, raw, _PAUSED_SNAP)
        ctx = row["performance_context"]
        pause_status, pause_reason = bff._strategy_runtime_status(binding)
        if bff._market_input_pause_withholds_rank(binding):
            ctx["market_input_paused"] = True
        if (bff._trading_pulse_stage(row) == "paper"
                and pause_reason == "market_input_stale"
                and ctx.get("market_input_paused")):
            if bff._pulse_telemetry_degraded(raw):
                bff._pulse_mark_not_current(ctx)
            if not raw or not bff._pulse_paused_book_is_proven(binding, raw, row):
                ctx["metric_reasons"]["pnl_comparison"] = "ledger_book_unverified"
                if ctx["valuation_status"] == "current":
                    ctx["valuation_status"] = "stale"
            elif (ctx.get("source_status") == "stale" and raw.get("position_count") == 0
                    and str(binding.get("status") or "").strip().lower() == "paused"):
                ctx["pnl_carry_basis"] = "flat_ledger_book_market_input_paused"
        bff_rows.append(row)
        books.append((binding, raw, row))
    bff._pulse_withhold_unproven_from_carry(books)
    pnl_groups_out = bff._pulse_pnl_groups(bff_rows)
    ranking_inputs = [
        {**r, **{k: r["telemetry_summary"]["metrics"].get(k) for k in ("pnl", "drawdown", "fill_rate", "sharpe_ratio")}}
        for r in bff_rows
    ]
    ranking_blocks_out = bff._build_management_trading_pulse_ranking_blocks(ranking_inputs, limit=200)
    # Inline pulse.rankings, projected as the service composes it.
    inline = [
        {**{k: r.get(k) for k in (
            "persona_id", "persona_name", "tenant_id", "links", "performance_context", "pnl_currency",
            "pnl_currency_status", "pnl_currency_reason", "initial_cash", "portfolio_value", "cash",
            "return_on_capital", "fill_count", "currency", "as_of", "runtime_id", "runtime_binding_id",
            "deployment_stage", "status")},
         "pnl": r["telemetry_summary"]["metrics"].get("pnl"),
         "total_trades": r["telemetry_summary"]["metrics"].get("total_trades")}
        for r in bff_rows
    ]
    observed = {i["runtime_binding_id"]: i for i in bff._trading_pulse_ranked_items(
        inline, metric="pnl", descending=True, limit=len(inline), block_id="pnl-leaders")}
    for item in inline:
        item.update(rank=None, ranking_eligible=False, ranking_basis="within_comparison_scope")
        item.update(observed.get(item["runtime_binding_id"]) or {})
    persona_count = len({b["persona_id"] for b in bindings})
    stages = {}
    for b in bindings:
        g = stages.setdefault(b["deployment_stage"], {"persona_ids": set(), "runtime_count": 0})
        g["persona_ids"].add(b["persona_id"])
        g["runtime_count"] += 1
    scope = {
        "status": "verified", "tenant_id": "tenant-dev",
        "persona_count": persona_count, "runtime_count": len(bindings),
        "by_stage": {s: {"runtime_count": g["runtime_count"], "persona_count": len(g["persona_ids"])}
                     for s, g in stages.items()},
    }
    return {
        "people": people, "bindings": bindings, "raw": raws,
        "pulse": {"summary": {"operator_scope": scope, "runtime_count": len(bindings),
                              "pnl_groups": pnl_groups_out},
                  "rankings": inline, "runtime_rows": bff_rows},
        "rankings": {"summary": {"operator_scope": copy.deepcopy(scope),
                                 "pnl_groups": copy.deepcopy(pnl_groups_out)}, "items": ranking_blocks_out},
    }


def test_paused_flat_paper_reproduces_two_row_mismatch_without_pause_binding_and_reconciles_with_it():
    from acceptance.trading_pulse_facts import fill_rate_facts, source_stale

    _, bindings, raws = paused_three_row_world()
    for idx in (1, 2):
        rid = _PAUSED_ROOT_ROWS[idx][2]
        bid = _PAUSED_ROOT_ROWS[idx][3]
        expected_pnl = _PAUSED_ROOT_ROWS[idx][6]
        expected_end = _PAUSED_ROOT_ROWS[idx][10]
        raw = raws[rid]
        binding = bindings[idx]
        original = copy.deepcopy(raw)

        # Without paused binding, stale short-circuit reproduces the two absent rows.
        assert ledger_pnl_facts(raw, bid) is raw
        assert ledger_pnl_facts(raw, bid).get("pnl") is None
        # With an active binding, it also stays unreconciled.
        active = copy.deepcopy(binding)
        active["status"] = "active"
        assert ledger_pnl_facts(raw, bid, binding=active) is raw

        # With the unresumed market_input_stale paused flat paper binding, reconcile historical facts
        # while retaining stale provenance everywhere.
        facts = ledger_pnl_facts(raw, bid, binding=binding)
        assert facts["pnl"] == round(expected_pnl, 6)
        assert facts["pnl_currency"] == "TWD"
        assert facts["pnl_at"] == expected_end
        assert facts["pnl_definition"] == "fill_cash_ledger_mark_to_market"
        assert source_stale(facts, binding_id=bid, binding=binding) is True
        assert pnl_scope(facts, "paper", bid, binding=binding) is None
        assert capital_return(facts, "paper", bid, binding=binding) is None
        assert fill_rate_facts(facts, _PAUSED_ROOT_ROWS[idx][5], binding=binding)["fill_rate_state"] == "stale"
        assert raw == original and "pnl" not in raw


def test_heartbeat_staleness_truncation_last_known_at_is_stale():
    from acceptance.trading_pulse_facts import source_stale

    _, bindings, raws = paused_three_row_world()
    raw = raws[_PAUSED_ROOT_ROWS[0][2]]
    bid = _PAUSED_ROOT_ROWS[0][3]
    # Runtime truncates 90.5s to int 90 == threshold 90, but attaches last_known_at.
    raw["staleness"] = {"last_known_at": "2026-12-30T06:05:42Z", "age_seconds": 90, "threshold_seconds": 90}
    raw.pop("health_summary")
    assert source_stale(raw, binding_id=bid, binding=bindings[0]) is True


def test_paused_flat_paper_three_rows_match_actual_bff_carried_stale_cohort():
    people, bindings, raws = paused_three_row_world()
    world = _build_bff_pulse_world(people, bindings, raws)
    group, = world["pulse"]["summary"]["pnl_groups"]
    assert group["source_status"] == "stale"
    assert group["stale_runtime_count"] == 3
    assert group["covered_persona_count"] == group["eligible_persona_count"] == 3
    assert group["value"] == pytest.approx(sum(r[6] for r in _PAUSED_ROOT_ROWS), abs=1e-6)
    # No stale row may enter rankings.
    for block in world["rankings"]["items"]:
        assert block["items"] == []
    report = probe.check(after_close_fetcher(world), "tenant-dev")
    assert report == {"passed": True, "failed": [], "runtime_count": 3, "persona_count": 3}, report


def test_carried_stale_cohort_mixed_fleet_matches_bff_with_fresh_degraded_and_unproven_peers():
    # (a) 2 paused flat stale books + 1 active fresh proven flat book => 3/3, stale_runtime_count=2
    people, bindings, raws = paused_three_row_world()
    rid0 = _PAUSED_ROOT_ROWS[0][2]
    bindings[0]["status"] = "active"
    bindings[0]["metadata"].pop("session_admission")
    raws[rid0].pop("staleness")
    raws[rid0].pop("health_summary")
    world = _build_bff_pulse_world(people, bindings, raws)
    group, = world["pulse"]["summary"]["pnl_groups"]
    assert (group["source_status"], group["stale_runtime_count"], group["covered_persona_count"]) == ("stale", 2, 3)
    assert probe.check(after_close_fetcher(world), "tenant-dev")["passed"]

    # (b) Active peer with degraded telemetry beside carried books => 2/3, stale_runtime_count=2, unranked
    people_d, bindings_d, raws_d = paused_three_row_world()
    bindings_d[0]["status"] = "active"
    bindings_d[0]["metadata"].pop("session_admission")
    raws_d[rid0].pop("staleness")
    raws_d[rid0]["health_summary"] = {"telemetry": "degraded"}
    world_d = _build_bff_pulse_world(people_d, bindings_d, raws_d)
    group_d, = world_d["pulse"]["summary"]["pnl_groups"]
    assert (group_d["source_status"], group_d["stale_runtime_count"],
            group_d["covered_persona_count"], group_d["eligible_persona_count"]) == ("stale", 2, 2, 3)
    assert group_d["value"] == pytest.approx(_PAUSED_ROOT_ROWS[1][6] + _PAUSED_ROOT_ROWS[2][6], abs=1e-6)
    for block in world_d["rankings"]["items"]:
        assert block["items"] == []
    assert probe.check(after_close_fetcher(world_d), "tenant-dev")["passed"]

    # (c) Unproven paused book beside carried books => 2/3, stale_runtime_count=2
    people_u, bindings_u, raws_u = paused_three_row_world()
    raws_u[rid0]["ledger_book"]["refusal"] = {"code": "book_unsaved"}
    world_u = _build_bff_pulse_world(people_u, bindings_u, raws_u)
    group_u, = world_u["pulse"]["summary"]["pnl_groups"]
    assert (group_u["source_status"], group_u["stale_runtime_count"],
            group_u["covered_persona_count"], group_u["eligible_persona_count"]) == ("stale", 2, 2, 3)
    assert probe.check(after_close_fetcher(world_u), "tenant-dev")["passed"]


def test_paused_flat_paper_known_zero_preserved_top_level_and_reconciled():
    from acceptance.trading_pulse_facts import source_stale

    pid, _, rid, bid, pred, sym, _, _, _, start, end, fill_at, book_at, fills, _ = _PAUSED_ROOT_ROWS[1]
    binding = paused_flat_paper_binding(pid, rid, bid)
    raw = paused_flat_paper_raw(rid, bid, pred, sym, 0.0, 0.0, 0.0, start, end, fill_at, book_at, fills,
                                include_scalar=False)
    facts = ledger_pnl_facts(raw, bid, binding=binding)
    assert facts["pnl"] == 0.0 and isinstance(facts["pnl"], float)
    assert source_stale(facts, binding_id=bid, binding=binding) is True
    assert capital_return(facts, "paper", bid, binding=binding) is None
    group, = pnl_groups([{"persona_id": pid, "runtime_id": rid, "stage": "paper",
                          "binding_id": bid, "binding": binding, "raw": facts}])
    assert (group["value"], group["source_status"], group["stale_runtime_count"]) == (0.0, "stale", 1)

    # Top-level zero stays untouched by ledger_pnl_facts.
    raw_zero = paused_flat_paper_raw(rid, bid, pred, sym, 0.0, 0.0, 0.0, start, end, fill_at, book_at, fills,
                                     include_scalar=True)
    assert ledger_pnl_facts(raw_zero, bid, binding=binding) is raw_zero


@pytest.mark.parametrize("mutation", [
    "missing_binding", "active", "pending_pause", "retired", "live", "canary",
    "operator_paused", "market_input_session_closed", "resumed_at", "missing_session_admission",
    "wrong_binding_tenant", "conflicting_binding_tenant", "wrong_binding_runtime", "wrong_binding_id",
    "no_lineage", "book_lineage_only", "book_binding_foreign", "book_tenant_foreign",
    "book_runtime_foreign", "book_pool_mismatch", "book_non_paper", "book_refusal",
    "book_unavailable", "book_revision_mismatch", "positions_source_not_book",
    "open_position_count", "open_book_positions", "open_raw_positions", "nonempty_mark_refs",
    "missing_book", "fill_count_mismatch", "counted_fill_ahead", "fills_since_book",
    "last_fill_at_book_time", "last_fill_after_book_time", "book_after_collected",
    "bad_book_event_time", "obs_after_collected", "undated_obs", "later_unknown_obs",
    "valuation_failure", "book_cash_mismatch", "book_initial_mismatch", "book_costs_mismatch",
    "stale_ledger_cash_fill_count",
    "mixed_currency", "unknown_currency", "ambiguous_simultaneous",
    "conflicting_raw_runtime_binding_id",
    "later_foreign_binding_obs",
    "tied_foreign_binding_obs",
    "later_foreign_runtime_obs",
    "last_fill_after_valuation_before_book",
    "raw_deployment_stage_live",
    "binding_deployment_mode_live",
    "raw_capital_pool_mismatch",
    "ledger_cash_fill_count_higher",
    "ledger_cash_fill_count_missing",
    "raw_currency_vs_ledger_currency",
    "obs_currency_vs_pnl_currency",
    "obs_as_of_2099_without_collected_at",
    "no_independent_source_time",
])
def test_paused_flat_paper_fail_closed_mutations(mutation):
    pid, _, rid, bid, pred, sym, pnl, realized, costs, start, end, fill_at, book_at, fills, _ = _PAUSED_ROOT_ROWS[1]
    binding = paused_flat_paper_binding(pid, rid, bid)
    raw = paused_flat_paper_raw(rid, bid, pred, sym, pnl, realized, costs, start, end, fill_at, book_at, fills)
    obs = raw["quarter_equity_observations"][0]
    book = raw["ledger_book"]
    facts_dict = book["account_facts"]

    if mutation == "missing_binding":
        binding = None
    elif mutation == "active":
        binding["status"] = "active"
    elif mutation == "pending_pause":
        binding["status"] = "pending_pause"
    elif mutation == "retired":
        binding["retired_at"] = _PAUSED_SNAP
    elif mutation == "live":
        binding["deployment_stage"] = binding["deployment_mode"] = "live"
    elif mutation == "canary":
        binding["deployment_stage"] = binding["deployment_mode"] = "canary"
    elif mutation == "operator_paused":
        binding["metadata"]["session_admission"]["reason_code"] = "operator_paused"
    elif mutation == "market_input_session_closed":
        binding["metadata"]["session_admission"]["reason_code"] = "market_input_session_closed"
    elif mutation == "resumed_at":
        binding["metadata"]["session_admission"]["resumed_at"] = _PAUSED_SNAP
    elif mutation == "missing_session_admission":
        binding["metadata"].pop("session_admission")
    elif mutation == "wrong_binding_tenant":
        binding["tenant_id"] = binding["metadata"]["tenant_id"] = "foreign"
    elif mutation == "conflicting_binding_tenant":
        binding["metadata"]["tenant_id"] = "foreign"
    elif mutation == "wrong_binding_runtime":
        binding["runtime_id"] = "rt-other"
    elif mutation == "wrong_binding_id":
        binding["runtime_binding_id"] = binding["binding_id"] = "rb-other"
    elif mutation == "no_lineage":
        raw.pop("paper_account_lineage_binding_ids")
        facts_dict.pop("binding_lineage")
    elif mutation == "book_lineage_only":
        raw.pop("paper_account_lineage_binding_ids")
    elif mutation == "book_binding_foreign":
        book["binding_id"] = "foreign"
    elif mutation == "book_tenant_foreign":
        book["paper_account"]["tenant_id"] = "foreign"
    elif mutation == "book_runtime_foreign":
        book["paper_account"]["runtime_id"] = "foreign"
    elif mutation == "book_pool_mismatch":
        book["paper_account"]["capital_pool_id"] = "pool-other"
    elif mutation == "book_non_paper":
        book["paper_account"]["deployment_mode"] = "live"
    elif mutation == "book_refusal":
        book["refusal"] = {"code": "book_unsaved"}
    elif mutation == "book_unavailable":
        facts_dict["unavailable_reason"] = "invalid_ledger"
    elif mutation == "book_revision_mismatch":
        facts_dict["ledger_revision"] = 4
    elif mutation == "positions_source_not_book":
        raw["positions_source"] = "events"
    elif mutation == "open_position_count":
        raw["position_count"] = 1
    elif mutation == "open_book_positions":
        facts_dict["positions"] = [{"symbol": sym, "quantity": 10}]
    elif mutation == "open_raw_positions":
        raw["positions"] = [{"symbol": sym, "quantity": 10}]
    elif mutation == "nonempty_mark_refs":
        obs["mark_refs"] = [{"symbol": sym, "price": 100.0}]
    elif mutation == "missing_book":
        raw.pop("ledger_book")
    elif mutation == "fill_count_mismatch":
        raw["ledger_fill_count"] = fills + 1
    elif mutation == "counted_fill_ahead":
        raw["_counted_fill_ahead"] = "1"
    elif mutation == "fills_since_book":
        raw["_fills_since_book"] = [[fills + 1, sym, 10]]
    elif mutation == "last_fill_at_book_time":
        raw["last_fill"]["at"] = book_at
    elif mutation == "last_fill_after_book_time":
        raw["last_fill"]["at"] = _PAUSED_SNAP
    elif mutation == "book_after_collected":
        book["event_time"] = "2026-12-30T07:00:00Z"
    elif mutation == "bad_book_event_time":
        book["event_time"] = "not-a-date"
    elif mutation == "obs_after_collected":
        obs["as_of"] = "2026-12-30T07:00:00Z"
    elif mutation == "undated_obs":
        raw["quarter_equity_observations"].append({**obs, "as_of": "unknown"})
    elif mutation == "later_unknown_obs":
        raw["quarter_equity_observations"].append({
            **obs, "as_of": "2026-12-08T00:00:00Z", "status": "unknown", "reason": "marks_unavailable"})
    elif mutation == "valuation_failure":
        raw["_valuation_failure"] = {"code": "marks_unavailable", "at": "2026-12-08T00:00:00Z"}
    elif mutation == "book_cash_mismatch":
        facts_dict["cash"] = 1.0
    elif mutation == "book_initial_mismatch":
        facts_dict["initial_cash"] = 200000.0
    elif mutation == "book_costs_mismatch":
        facts_dict["total_costs"] = 0.0
    elif mutation == "stale_ledger_cash_fill_count":
        raw["ledger_cash_fill_count"] = fills - 1
    elif mutation == "mixed_currency":
        raw["_currency_by_symbol"]["AAPL"] = "USD"
    elif mutation == "unknown_currency":
        raw.pop("_currency_by_symbol")
        raw["last_fill"].pop("currency")
    elif mutation == "ambiguous_simultaneous":
        raw["quarter_equity_observations"].append({**obs, "pnl": 0.0, "equity": 100000.0})
    elif mutation == "conflicting_raw_runtime_binding_id":
        raw["runtime_binding_id"] = "another-binding"
    elif mutation == "later_foreign_binding_obs":
        raw["quarter_equity_observations"].append({
            **obs, "binding_id": "foreign", "as_of": "2026-12-08T00:00:00Z"})
    elif mutation == "tied_foreign_binding_obs":
        raw["quarter_equity_observations"].append({**obs, "binding_id": "foreign"})
    elif mutation == "later_foreign_runtime_obs":
        raw["quarter_equity_observations"].append({
            **obs, "runtime_id": "rt-foreign", "as_of": "2026-12-08T00:00:00Z"})
    elif mutation == "last_fill_after_valuation_before_book":
        raw["last_fill"]["at"] = "2026-12-07T23:36:00Z"
    elif mutation == "raw_deployment_stage_live":
        raw["deployment_stage"] = "live"
    elif mutation == "binding_deployment_mode_live":
        binding["deployment_mode"] = "live"
    elif mutation == "raw_capital_pool_mismatch":
        raw["capital_pool_id"] = "pool-other"
    elif mutation == "ledger_cash_fill_count_higher":
        raw["ledger_cash_fill_count"] = fills + 1
    elif mutation == "ledger_cash_fill_count_missing":
        raw.pop("ledger_cash_fill_count")
    elif mutation == "raw_currency_vs_ledger_currency":
        raw["currency"] = "TWD"
        raw["ledger_currency"] = "USD"
    elif mutation == "obs_currency_vs_pnl_currency":
        obs["currency"] = "TWD"
        obs["pnl_currency"] = "USD"
    elif mutation == "obs_as_of_2099_without_collected_at":
        raw.pop("collected_at")
        obs["as_of"] = "2099-01-01T00:00:00Z"
    elif mutation == "no_independent_source_time":
        raw.pop("collected_at")
        raw.pop("last_event_at")
        raw["staleness"].pop("last_known_at")

    out = ledger_pnl_facts(raw, bid, binding=binding)
    assert out.get("pnl") is None
    assert capital_return(out, "paper", bid, binding=binding) is None
    assert pnl_groups([{"persona_id": pid, "runtime_id": rid, "stage": "paper",
                        "binding_id": bid, "binding": binding, "raw": out}]) == []


@pytest.mark.parametrize("attack", [
    "missing_stale_status",
    "wrong_stale_runtime_count",
    "missing_stale_runtime_count",
    "unexpected_carried_group_on_unproven_book",
    "stale_row_admitted_to_ranking",
    "fresh_group_marked_stale",
])
def test_probe_rejects_smuggled_or_mislabeled_carried_stale_groups(attack):
    if attack == "fresh_group_marked_stale":
        world = fixture()
        group = world["pulse"]["summary"]["pnl_groups"][0]
        group["source_status"] = "stale"
        group["stale_runtime_count"] = 1
        report = probe.check(fetcher(world), "tenant-a")
        assert not report["passed"] and "pnl_group_scope_mismatch" in report["failed"]
        return

    people, bindings, raws = paused_three_row_world()
    world = _build_bff_pulse_world(people, bindings, raws)
    group = world["pulse"]["summary"]["pnl_groups"][0]
    if attack == "missing_stale_status":
        group.pop("source_status")
        expected = "pnl_group_scope_mismatch"
    elif attack == "wrong_stale_runtime_count":
        group["stale_runtime_count"] = 2
        expected = "pnl_group_denominator_mismatch"
    elif attack == "missing_stale_runtime_count":
        group.pop("stale_runtime_count")
        expected = "pnl_group_denominator_mismatch"
    elif attack == "unexpected_carried_group_on_unproven_book":
        for raw in world["raw"].values():
            raw["ledger_book"]["refusal"] = {"code": "book_unsaved"}
        expected = "pnl_group_scope_mismatch"
    elif attack == "stale_row_admitted_to_ranking":
        pnl_block = next(b for b in world["rankings"]["items"] if b["metric"] == "pnl")
        row0 = world["pulse"]["runtime_rows"][0]
        pnl_block["items"].append({
            "runtime_id": row0["runtime_id"], "runtime_binding_id": row0["runtime_binding_id"],
            "persona_name": row0["persona_name"], "links": row0["links"],
            "ranking_metric_value": row0["return_on_capital"], "ranking_unit": "fraction",
            "comparison_scope": {"stage": "paper", "unit": "fraction", "currency": "TWD",
                                 "definition": "fill_cash_ledger_mark_to_market",
                                 "period": {"basis": "return_on_capital"}, "basis": "return_on_capital"},
            "performance_context": copy.deepcopy(row0["performance_context"]),
        })
        pnl_block["eligible_item_count"] = 1
        pnl_block["missing_metric_count"] = 2
        expected = "ranked_comparison_scope_mismatch"
    report = probe.check(after_close_fetcher(world), "tenant-dev")
    assert not report["passed"] and expected in report["failed"], report


@pytest.mark.parametrize("mutation", [
    "conflicting_runtime_binding_id",
    "later_foreign_binding_obs",
    "tied_foreign_binding_obs",
    "last_fill_after_valuation_before_book",
])
def test_paused_three_row_world_rejects_conflicting_binding_foreign_obs_and_late_fill(mutation):
    people, bindings, raws = paused_three_row_world()
    baseline_world = _build_bff_pulse_world(people, bindings, copy.deepcopy(raws))
    q_rid = _PAUSED_ROOT_ROWS[1][2]
    q_bid = _PAUSED_ROOT_ROWS[1][3]
    q_obs = raws[q_rid]["quarter_equity_observations"][0]

    if mutation == "conflicting_runtime_binding_id":
        raws[q_rid]["runtime_binding_id"] = "another-binding"
    elif mutation == "later_foreign_binding_obs":
        raws[q_rid]["quarter_equity_observations"].append({
            **q_obs, "binding_id": "foreign", "as_of": "2026-12-08T00:00:00Z"})
    elif mutation == "tied_foreign_binding_obs":
        raws[q_rid]["quarter_equity_observations"].append({**q_obs, "binding_id": "foreign"})
    elif mutation == "last_fill_after_valuation_before_book":
        raws[q_rid]["last_fill"]["at"] = "2026-12-07T23:36:00Z"

    # Witness must not recover Qinghe PnL and must recompute the 2-member cohort matching #9491 BFF.
    assert ledger_pnl_facts(raws[q_rid], q_bid, binding=bindings[1]).get("pnl") is None
    facts = [
        {"persona_id": b["persona_id"], "runtime_id": b["runtime_id"], "stage": "paper",
         "binding_id": b["binding_id"], "binding": b,
         "raw": ledger_pnl_facts(raws[b["runtime_id"]], b["binding_id"], binding=b)}
        for b in bindings
    ]
    group, = pnl_groups(facts, include_members=True, include_runtime_counts=True)
    assert group["stale_runtime_count"] == 2
    assert group["covered_runtime_count"] == group["covered_persona_count"] == 2
    assert group["eligible_runtime_count"] == group["eligible_persona_count"] == 3
    assert group["member_runtime_ids"] == ["rt-3252fa75", "rt-3b65a843"]
    assert group["value"] == pytest.approx(16072.833438, abs=1e-6)

    if mutation in {"conflicting_runtime_binding_id", "later_foreign_binding_obs"}:
        bff_world = _build_bff_pulse_world(people, bindings, raws)
        bff_group, = bff_world["pulse"]["summary"]["pnl_groups"]
        assert bff_group["covered_runtime_count"] == 2
        assert bff_group["stale_runtime_count"] == 2
        assert bff_group["value"] == pytest.approx(16072.833438, abs=1e-6)
        assert group["value"] == pytest.approx(bff_group["value"], abs=1e-6)

    # Probe must reject the stale 3-member baseline Pulse DTO against mutated raw facts.
    stale_pulse_world = copy.deepcopy(baseline_world)
    stale_pulse_world["raw"] = raws
    if mutation == "conflicting_runtime_binding_id":
        with pytest.raises(probe.Unverifiable, match="independent_telemetry_scope_changed"):
            probe.check(after_close_fetcher(stale_pulse_world), "tenant-dev")
    else:
        report = probe.check(after_close_fetcher(stale_pulse_world), "tenant-dev")
        assert not report["passed"]
        assert "pnl_group_value_mismatch" in report["failed"]
        assert "pnl_group_denominator_mismatch" in report["failed"]


def test_last_fill_equal_to_valuation_end_before_book_still_reconciles():
    people, bindings, raws = paused_three_row_world()
    q_rid = _PAUSED_ROOT_ROWS[1][2]
    q_bid = _PAUSED_ROOT_ROWS[1][3]
    raws[q_rid]["last_fill"]["at"] = _PAUSED_ROOT_ROWS[1][10]  # 2026-12-07T23:35:59Z
    facts = ledger_pnl_facts(raws[q_rid], q_bid, binding=bindings[1])
    assert facts["pnl"] == round(_PAUSED_ROOT_ROWS[1][6], 6)
    world = _build_bff_pulse_world(people, bindings, raws)
    assert probe.check(after_close_fetcher(world), "tenant-dev")["passed"]


@pytest.mark.parametrize("mutation", [
    "conflicting_runtime_binding_id",
    "later_foreign_binding_obs",
    "tied_foreign_binding_obs",
    "last_fill_after_end",
])
def test_non_stale_ledger_pnl_facts_rejects_binding_conflict_foreign_obs_and_late_fill(mutation):
    raw = lineage_ledger_fixture()
    obs = raw["quarter_equity_observations"][-1]
    if mutation == "conflicting_runtime_binding_id":
        raw["runtime_binding_id"] = "another-binding"
    elif mutation == "later_foreign_binding_obs":
        raw["quarter_equity_observations"].append({
            **obs, "binding_id": "foreign", "as_of": "2026-12-04T00:00:00Z"})
    elif mutation == "tied_foreign_binding_obs":
        raw["quarter_equity_observations"].append({**obs, "binding_id": "foreign"})
    elif mutation == "last_fill_after_end":
        raw["last_fill"] = {"symbol": "0050.TWSE", "currency": "TWD", "at": "2026-12-04T00:00:00Z"}
    assert ledger_pnl_facts(raw, "binding_3").get("pnl") is None


@pytest.mark.parametrize("attack,expected_codes", [
    ("ctx_currency_usd", ("row_pnl_currency_mismatch",)),
    ("row_currency_usd", ("row_pnl_currency_mismatch",)),
    ("telemetry_currency_usd", ("row_pnl_currency_mismatch",)),
    ("current_and_drop_carry_basis", ("carried_row_provenance_mismatch", "carried_row_membership_mismatch")),
    ("only_source_status_available", ("carried_row_provenance_mismatch",)),
    ("only_valuation_status_current", ("carried_row_provenance_mismatch",)),
    ("only_market_input_paused_false", ("carried_row_provenance_mismatch",)),
    ("only_drop_carry_basis", ("carried_row_membership_mismatch",)),
    ("wrong_carry_basis", ("carried_row_membership_mismatch",)),
    ("wrong_period_start", ("carried_row_scope_mismatch",)),
    ("wrong_pnl_definition", ("carried_row_scope_mismatch",)),
    ("runtime_counts_both_one", ("pnl_group_denominator_mismatch",)),
    ("covered_runtime_count_one", ("pnl_group_denominator_mismatch",)),
    ("eligible_runtime_count_one", ("pnl_group_denominator_mismatch",)),
    ("covered_runtime_count_bool", ("pnl_group_denominator_mismatch",)),
    ("missing_covered_runtime_count", ("pnl_group_denominator_mismatch",)),
    ("missing_eligible_runtime_count", ("pnl_group_denominator_mismatch",)),
    ("member_ids_missing_one", ("pnl_group_member_mismatch",)),
    ("member_ids_extra", ("pnl_group_member_mismatch",)),
    ("member_ids_wrong", ("pnl_group_member_mismatch",)),
    ("member_ids_duplicate", ("pnl_group_member_mismatch",)),
    ("member_ids_empty", ("pnl_group_member_mismatch",)),
    ("member_ids_not_list", ("pnl_group_member_mismatch",)),
])
def test_probe_rejects_corrupted_carried_row_provenance_runtime_counts_and_member_ids(attack, expected_codes):
    people, bindings, raws = paused_three_row_world()
    world = _build_bff_pulse_world(people, bindings, raws)
    q_rid = _PAUSED_ROOT_ROWS[1][2]
    q_row = next(r for r in world["pulse"]["runtime_rows"] if r["runtime_id"] == q_rid)
    q_ctx = q_row["performance_context"]
    group = world["pulse"]["summary"]["pnl_groups"][0]

    if attack == "ctx_currency_usd":
        q_ctx["pnl_currency"] = "USD"
    elif attack == "row_currency_usd":
        q_row["pnl_currency"] = "USD"
    elif attack == "telemetry_currency_usd":
        q_row["telemetry_summary"]["pnl_currency"] = "USD"
    elif attack == "current_and_drop_carry_basis":
        q_ctx["source_status"] = "available"
        q_ctx["valuation_status"] = "current"
        q_ctx.pop("pnl_carry_basis")
    elif attack == "only_source_status_available":
        q_ctx["source_status"] = "available"
    elif attack == "only_valuation_status_current":
        q_ctx["valuation_status"] = "current"
    elif attack == "only_market_input_paused_false":
        q_ctx["market_input_paused"] = False
    elif attack == "only_drop_carry_basis":
        q_ctx.pop("pnl_carry_basis")
    elif attack == "wrong_carry_basis":
        q_ctx["pnl_carry_basis"] = "other"
    elif attack == "wrong_period_start":
        q_ctx["pnl_period_start_at"] = "2026-11-11T00:00:00Z"
    elif attack == "wrong_pnl_definition":
        q_ctx["pnl_definition"] = "net_ledger_pnl"
    elif attack == "runtime_counts_both_one":
        group["covered_runtime_count"] = 1
        group["eligible_runtime_count"] = 1
    elif attack == "covered_runtime_count_one":
        group["covered_runtime_count"] = 1
    elif attack == "eligible_runtime_count_one":
        group["eligible_runtime_count"] = 1
    elif attack == "covered_runtime_count_bool":
        group["covered_runtime_count"] = True
    elif attack == "missing_covered_runtime_count":
        group.pop("covered_runtime_count")
    elif attack == "missing_eligible_runtime_count":
        group.pop("eligible_runtime_count")
    elif attack == "member_ids_missing_one":
        group["member_runtime_ids"] = ["rt-3252fa75", "rt-3b65a843"]
    elif attack == "member_ids_extra":
        group["member_runtime_ids"] = ["rt-3252fa75", "rt-3b65a843", "rt-ad81501b", "rt-extra"]
    elif attack == "member_ids_wrong":
        group["member_runtime_ids"] = ["rt-3252fa75", "rt-3b65a843", "rt-wrong"]
    elif attack == "member_ids_duplicate":
        group["member_runtime_ids"] = ["rt-3252fa75", "rt-3252fa75", "rt-3b65a843", "rt-ad81501b"]
    elif attack == "member_ids_empty":
        group["member_runtime_ids"] = []
    elif attack == "member_ids_not_list":
        group["member_runtime_ids"] = "rt-3252fa75"

    report = probe.check(after_close_fetcher(world), "tenant-dev")
    assert not report["passed"], (attack, report)
    for code in expected_codes:
        assert code in report["failed"], (attack, code, report["failed"])


def test_probe_accepts_exact_member_runtime_ids_and_rejects_spurious_carry_basis_on_non_carried_rows():
    people, bindings, raws = paused_three_row_world()
    world = _build_bff_pulse_world(people, bindings, raws)
    world["pulse"]["summary"]["pnl_groups"][0]["member_runtime_ids"] = [
        "rt-3252fa75", "rt-3b65a843", "rt-ad81501b",
    ]
    assert probe.check(after_close_fetcher(world), "tenant-dev")["passed"]

    # Unproven paused row must not claim pnl_carry_basis.
    people_u, bindings_u, raws_u = paused_three_row_world()
    rid0 = _PAUSED_ROOT_ROWS[0][2]
    raws_u[rid0]["ledger_book"]["refusal"] = {"code": "book_unsaved"}
    world_u = _build_bff_pulse_world(people_u, bindings_u, raws_u)
    row0_u = next(r for r in world_u["pulse"]["runtime_rows"] if r["runtime_id"] == rid0)
    row0_u["performance_context"]["pnl_carry_basis"] = "flat_ledger_book_market_input_paused"
    report_u = probe.check(after_close_fetcher(world_u), "tenant-dev")
    assert not report_u["passed"] and "carried_row_membership_mismatch" in report_u["failed"]

    # Fresh active row must not claim pnl_carry_basis.
    fresh = fixture()
    fresh["pulse"]["runtime_rows"][0]["performance_context"]["pnl_carry_basis"] = (
        "flat_ledger_book_market_input_paused"
    )
    report_f = probe.check(fetcher(fresh), "tenant-a")
    assert not report_f["passed"] and "carried_row_membership_mismatch" in report_f["failed"]


@pytest.mark.parametrize("mutation", [
    "raw_deployment_stage_live",
    "binding_deployment_mode_live",
    "raw_capital_pool_mismatch",
    "ledger_cash_fill_count_higher",
    "ledger_cash_fill_count_missing",
    "raw_currency_vs_ledger_currency",
    "obs_currency_vs_pnl_currency",
    "obs_as_of_2099_without_collected_at",
    "no_independent_source_time",
])
def test_paused_three_row_world_rejects_contradictory_claims_and_unbounded_future_time(mutation):
    people, bindings, raws = paused_three_row_world()
    baseline_world = _build_bff_pulse_world(people, bindings, copy.deepcopy(raws))
    q_rid = _PAUSED_ROOT_ROWS[1][2]
    q_bid = _PAUSED_ROOT_ROWS[1][3]
    q_raw = raws[q_rid]
    q_obs = q_raw["quarter_equity_observations"][0]

    if mutation == "raw_deployment_stage_live":
        q_raw["deployment_stage"] = "live"
    elif mutation == "binding_deployment_mode_live":
        bindings[1]["deployment_mode"] = "live"
    elif mutation == "raw_capital_pool_mismatch":
        q_raw["capital_pool_id"] = "pool-other"
    elif mutation == "ledger_cash_fill_count_higher":
        q_raw["ledger_cash_fill_count"] = 9
    elif mutation == "ledger_cash_fill_count_missing":
        q_raw.pop("ledger_cash_fill_count")
    elif mutation == "raw_currency_vs_ledger_currency":
        q_raw["currency"] = "TWD"
        q_raw["ledger_currency"] = "USD"
    elif mutation == "obs_currency_vs_pnl_currency":
        q_obs["currency"] = "TWD"
        q_obs["pnl_currency"] = "USD"
    elif mutation == "obs_as_of_2099_without_collected_at":
        q_raw.pop("collected_at")
        q_obs["as_of"] = "2099-01-01T00:00:00Z"
    elif mutation == "no_independent_source_time":
        q_raw.pop("collected_at")
        q_raw.pop("last_event_at")
        q_raw["staleness"].pop("last_known_at")

    assert ledger_pnl_facts(q_raw, q_bid, binding=bindings[1]).get("pnl") is None
    facts = [
        {"persona_id": b["persona_id"], "runtime_id": b["runtime_id"],
         "stage": b.get("deployment_stage") or b.get("deployment_mode"),
         "binding_id": b["binding_id"], "binding": b,
         "raw": ledger_pnl_facts(raws[b["runtime_id"]], b["binding_id"], binding=b)}
        for b in bindings
    ]
    group, = pnl_groups(facts, include_members=True, include_runtime_counts=True)
    assert group["stale_runtime_count"] == 2
    assert group["covered_runtime_count"] == group["covered_persona_count"] == 2
    assert group["eligible_runtime_count"] == group["eligible_persona_count"] == 3
    assert group["member_runtime_ids"] == ["rt-3252fa75", "rt-3b65a843"]
    assert group["value"] == pytest.approx(16072.833438, abs=1e-6)

    stale_pulse_world = copy.deepcopy(baseline_world)
    stale_pulse_world["raw"] = raws
    if mutation == "binding_deployment_mode_live":
        # Probe filters bindings by deployment_stage/mode before reading telemetry.
        stale_pulse_world["bindings"] = bindings
    if mutation == "obs_as_of_2099_without_collected_at":
        q_row = next(r for r in stale_pulse_world["pulse"]["runtime_rows"] if r["runtime_id"] == q_rid)
        q_row["as_of"] = "2099-01-01T00:00:00Z"
        q_row["performance_context"]["pnl_at"] = "2099-01-01T00:00:00Z"
        q_row["performance_context"]["as_of"] = "2099-01-01T00:00:00Z"
        stale_pulse_world["pulse"]["summary"]["pnl_groups"][0]["period_end_at"] = "2099-01-01T00:00:00Z"
        stale_pulse_world["pulse"]["summary"]["pnl_groups"][0]["as_of"] = "2099-01-01T00:00:00Z"

    report = probe.check(after_close_fetcher(stale_pulse_world), "tenant-dev")
    assert not report["passed"], (mutation, report)
    assert "pnl_group_scope_mismatch" in report["failed"] or "pnl_group_value_mismatch" in report["failed"], (
        mutation, report
    )


@pytest.mark.parametrize("attack,expected_codes", [
    ("row_tenant_other", ("row_identity_mismatch", "carried_row_identity_mismatch")),
    ("row_persona_other", ("row_identity_mismatch", "carried_row_identity_mismatch")),
    ("row_stage_live", ("row_stage_mismatch", "carried_row_provenance_mismatch")),
    ("row_status_active", ("row_status_mismatch", "carried_row_provenance_mismatch")),
    ("row_currency_usd", ("row_pnl_currency_mismatch",)),
    ("ctx_as_of_2099", ("carried_row_scope_mismatch",)),
    ("row_cash_zero", ("carried_row_book_mismatch",)),
    ("ctx_cash_zero", ("carried_row_book_mismatch",)),
    ("row_portfolio_value_zero", ("carried_row_book_mismatch",)),
    ("row_initial_cash_mismatch", ("carried_row_book_mismatch",)),
    ("row_fill_count_mismatch", ("carried_row_book_mismatch",)),
])
def test_probe_rejects_corrupted_carried_row_identity_stage_currency_time_and_book(attack, expected_codes):
    people, bindings, raws = paused_three_row_world()
    world = _build_bff_pulse_world(people, bindings, raws)
    q_row = world["pulse"]["runtime_rows"][1]
    q_ctx = q_row["performance_context"]

    if attack == "row_tenant_other":
        q_row["tenant_id"] = "other"
    elif attack == "row_persona_other":
        q_row["persona_id"] = "other"
    elif attack == "row_stage_live":
        q_row["deployment_stage"] = "live"
    elif attack == "row_status_active":
        q_row["status"] = "active"
    elif attack == "row_currency_usd":
        q_row["currency"] = "USD"
    elif attack == "ctx_as_of_2099":
        q_ctx["as_of"] = "2099-01-01T00:00:00Z"
    elif attack == "row_cash_zero":
        q_row["cash"] = 0
    elif attack == "ctx_cash_zero":
        q_ctx["cash"] = 0
    elif attack == "row_portfolio_value_zero":
        q_row["portfolio_value"] = 0
    elif attack == "row_initial_cash_mismatch":
        q_row["initial_cash"] = 200000.0
    elif attack == "row_fill_count_mismatch":
        q_row["fill_count"] = 9

    report = probe.check(after_close_fetcher(world), "tenant-dev")
    assert not report["passed"], (attack, report)
    for code in expected_codes:
        assert code in report["failed"], (attack, code, report["failed"])


@pytest.mark.parametrize("mutation", [
    "raw_currency_vs_ledger_currency",
    "obs_currency_vs_pnl_currency",
    "obs_as_of_2099_without_collected_at",
])
def test_non_stale_ledger_pnl_facts_rejects_currency_conflict_and_unbounded_future_time(mutation):
    raw = lineage_ledger_fixture()
    obs = raw["quarter_equity_observations"][-1]
    if mutation == "raw_currency_vs_ledger_currency":
        raw["currency"] = "TWD"
        raw["ledger_currency"] = "USD"
    elif mutation == "obs_currency_vs_pnl_currency":
        obs["currency"] = "TWD"
        obs["pnl_currency"] = "USD"
    elif mutation == "obs_as_of_2099_without_collected_at":
        raw.pop("collected_at")
        raw["last_event_at"] = "2026-12-12T08:02:31Z"
        obs["as_of"] = "2099-01-01T00:00:00Z"
    assert ledger_pnl_facts(raw, "binding_3").get("pnl") is None


def _environment_only(raw, environment):
    del raw["deployment_stage"]
    raw["environment"] = environment


def _summary_before_binding(binding, raw, start_key, time_key):
    """The summary's only time is the old heartbeat; the binding starts after it."""
    binding[start_key] = "2026-12-30T06:00:00Z"
    del raw["collected_at"], raw["last_event_at"]
    raw[time_key] = raw["staleness"]["last_known_at"]


def _qinghe(bindings, raws):
    raw = raws[_PAUSED_ROOT_ROWS[1][2]]
    return bindings[1], raw, raw["quarter_equity_observations"][0]


def _tie(raw, obs, **patch):
    raw["quarter_equity_observations"].append({**obs, **patch})


def _drop_equity(obs, *, substitute):
    equity = obs.pop("equity")
    if substitute:
        obs["portfolio_value"] = equity


def _tie_without_equity(raw, obs):
    _tie(raw, obs)
    _drop_equity(raw["quarter_equity_observations"][-1], substitute=True)


def _currency_only_from_earlier_sample(raw, obs, *, drop=(), **patch):
    """Qinghe's own facts name no currency; only an added earlier sample does."""
    raw.pop("_currency_by_symbol")
    raw["last_fill"].pop("currency")
    _tie(raw, obs, as_of="2026-12-07T23:34:59Z", currency="TWD", **patch)
    for key in drop:
        raw["quarter_equity_observations"][-1].pop(key)


def _currency_only_from(raw, *, mark=None, ref=None):
    """Qinghe's own facts name no currency; only an added quote does."""
    raw.pop("_currency_by_symbol")
    raw["last_fill"].pop("currency")
    book = {"binding_id": raw["binding_id"], "quote_currency": "TWD"}
    if mark is not None:
        raw["_marks_by_symbol"] = {"2330.TWSE": {k: v for k, v in {**book, **mark}.items() if v is not None}}
    if ref is not None:
        raw["mark_refs"] = [{"quote_currency": "TWD", **ref}]


def _outside_book_lineage(raw, obs):
    raw["paper_account_lineage_binding_ids"].append("unbooked")
    _currency_only_from_earlier_sample(raw, obs, binding_id="unbooked")


_HELD = {"2330.TWSE": {"net_delta_units": 10, "instruments": [
    {"kind": "cash_share", "quantity": 10, "multiplier": 1, "currency": "TWD"}]}}


# One Qinghe-only source mutation each, shared by the formal and browser witnesses.
PAUSED_SOURCE_MUTATIONS = {
    "obs_cash_one": lambda b, r, o: o.update(cash=1),
    "raw_environment_live": lambda b, r, o: _environment_only(r, "live"),
    "summary_predates_activation": lambda b, r, o: _summary_before_binding(b, r, "activated_at", "collected_at"),
    "summary_predates_creation": lambda b, r, o: _summary_before_binding(b, r, "created_at", "collected_at"),
    "last_event_predates_activation": lambda b, r, o: _summary_before_binding(b, r, "activated_at", "last_event_at"),
    "summary_from_the_future": lambda b, r, o: r.update(collected_at="2099-01-01T00:00:00Z"),
    "obs_ledger_cash_one": lambda b, r, o: o.update(ledger_cash=1),
    "obs_cash_not_numeric": lambda b, r, o: o.update(cash="unknown"),
    "obs_equity_moved_to_portfolio_value": lambda b, r, o: _drop_equity(o, substitute=True),
    "obs_equity_missing": lambda b, r, o: _drop_equity(o, substitute=False),
    "obs_portfolio_value_conflict": lambda b, r, o: o.update(portfolio_value=1),
    "tied_obs_cash_one": lambda b, r, o: _tie(r, o, cash=1),
    "tied_obs_without_equity": lambda b, r, o: _tie_without_equity(r, o),
    "tied_obs_amount_conflict": lambda b, r, o: _tie(r, o, pnl=0.0, equity=100000.0),
    "raw_cash_one": lambda b, r, o: r.update(cash=1),
    "raw_account_facts_cash_one": lambda b, r, o: r.update(account_facts={"cash": 1}),
    "raw_metrics_cash_one": lambda b, r, o: r.update(metrics={"cash": 1}),
    "book_cash_one": lambda b, r, o: r["ledger_book"]["account_facts"].update(cash=1),
    "book_refusal": lambda b, r, o: r["ledger_book"].update(refusal={"code": "book_unsaved"}),
    "later_foreign_binding_obs": lambda b, r, o: _tie(r, o, binding_id="foreign", as_of="2026-12-08T00:00:00Z"),
    "tied_foreign_binding_obs": lambda b, r, o: _tie(r, o, binding_id="foreign"),
    "conflicting_raw_runtime_binding_id": None,
    "no_lineage": lambda b, r, o: (r.pop("paper_account_lineage_binding_ids"),
                                   r["ledger_book"]["account_facts"].pop("binding_lineage")),
    "operator_paused": lambda b, r, o: b["metadata"]["session_admission"].update(reason_code="operator_paused"),
    "resumed": lambda b, r, o: b["metadata"]["session_admission"].update(resumed_at=_PAUSED_SNAP),
    "raw_deployment_stage_live": lambda b, r, o: r.update(deployment_stage="live"),
    "binding_deployment_mode_live": lambda b, r, o: b.update(deployment_mode="live"),
    "raw_capital_pool_mismatch": lambda b, r, o: r.update(capital_pool_id="pool-other"),
    "ledger_cash_fill_count_higher": lambda b, r, o: r.update(ledger_cash_fill_count=9),
    "raw_currency_vs_ledger_currency": lambda b, r, o: r.update(currency="TWD", ledger_currency="USD"),
    "obs_currency_vs_pnl_currency": lambda b, r, o: o.update(currency="TWD", pnl_currency="USD"),
    "obs_as_of_2099_without_collected_at": lambda b, r, o: (r.pop("collected_at"),
                                                           o.update(as_of="2099-01-01T00:00:00Z")),
    "last_fill_after_valuation_before_book": lambda b, r, o: r["last_fill"].update(at="2026-12-07T23:36:00Z"),
    "currency_from_foreign_tenant_obs": lambda b, r, o: _currency_only_from_earlier_sample(
        r, o, tenant_id="foreign"),
    "currency_from_foreign_runtime_obs": lambda b, r, o: _currency_only_from_earlier_sample(
        r, o, runtime_id="foreign"),
    "currency_from_unattributed_runtime_obs": lambda b, r, o: _currency_only_from_earlier_sample(
        r, o, drop=("runtime_id",)),
    "currency_from_unbound_obs": lambda b, r, o: _currency_only_from_earlier_sample(
        r, o, drop=("binding_id",)),
    "currency_from_obs_ahead_of_book_fills": lambda b, r, o: _currency_only_from_earlier_sample(
        r, o, fill_count=9),
    "currency_from_obs_period_after_as_of": lambda b, r, o: _currency_only_from_earlier_sample(
        r, o, period_start_at="2026-12-08T00:00:00Z"),
    "earlier_obs_ahead_of_book_fills": lambda b, r, o: _tie(r, o, as_of="2026-12-07T23:34:59Z", fill_count=9),
    "earlier_obs_in_other_currency": lambda b, r, o: _tie(r, o, as_of="2026-12-07T23:34:59Z", currency="USD"),
    "earlier_obs_mark_in_other_currency": lambda b, r, o: _tie(
        r, o, as_of="2026-12-07T23:34:59Z", mark_refs=[{"quote_currency": "USD"}]),
    "currency_from_foreign_binding_ref": lambda b, r, o: _currency_only_from(r, ref={"binding_id": "foreign"}),
    "currency_from_foreign_tenant_mark": lambda b, r, o: _currency_only_from(r, mark={"tenant_id": "foreign"}),
    "currency_from_foreign_runtime_mark": lambda b, r, o: _currency_only_from(r, mark={"runtime_id": "foreign"}),
    "currency_from_unbound_mark": lambda b, r, o: _currency_only_from(r, mark={"binding_id": None}),
    "currency_from_unbooked_binding_obs": lambda b, r, o: _outside_book_lineage(r, o),
    "currency_from_foreign_pool_obs": lambda b, r, o: _currency_only_from_earlier_sample(
        r, o, capital_pool_id="pool-other"),
    "held_underlying_beside_flat_book": lambda b, r, o: r.update(positions_by_underlying=copy.deepcopy(_HELD)),
    "positions_status_unavailable": lambda b, r, o: r.update(
        positions_status="unavailable", positions_unavailable_reason="ledger_book_superseded"),
    "positions_unavailable_reason_only": lambda b, r, o: r.update(
        positions_unavailable_reason="ledger_book_superseded"),
    "book_holds_positions": lambda b, r, o: r["ledger_book"].update(positions=[{"symbol": "2330.TWSE"}]),
    "valuation_failure": lambda b, r, o: r.update(
        _valuation_failure={"code": "marks_unavailable", "at": "2026-12-08T00:00:00Z"}),
    "book_cash_below_absolute_precision": lambda b, r, o: r["ledger_book"]["account_facts"].update(
        cash=r["ledger_book"]["account_facts"]["cash"] + 0.00009),
    "counted_fill_ids_exceed_book": lambda b, r, o: r.update(
        _counted_fill_total=o["fill_count"],
        _counted_fill_ids=[f"fill-{i}" for i in range(o["fill_count"] + 1)]),
    "counted_fill_ids_not_a_list": lambda b, r, o: r.update(_counted_fill_ids="fill-1"),
    "obs_foreign_runtime_binding_id": lambda b, r, o: o.update(runtime_binding_id="foreign"),
    "obs_foreign_pnl_binding_id": lambda b, r, o: o.update(pnl_binding_id="foreign"),
    "book_deployment_stage_live": lambda b, r, o: r["ledger_book"].update(deployment_stage="live"),
    "book_foreign_runtime_binding_id": lambda b, r, o: r["ledger_book"].update(runtime_binding_id="foreign"),
    "facts_deployment_mode_live": lambda b, r, o: r["ledger_book"]["account_facts"].update(deployment_mode="live"),
    "facts_foreign_binding_id": lambda b, r, o: r["ledger_book"]["account_facts"].update(binding_id="foreign"),
    "account_foreign_binding_id": lambda b, r, o: r["ledger_book"]["paper_account"].update(binding_id="foreign"),
    "raw_metrics_foreign_runtime": lambda b, r, o: r.setdefault("metrics", {}).update(runtime_id="foreign"),
    "last_fill_deployment_stage_live": lambda b, r, o: r["last_fill"].update(deployment_stage="live"),
    "book_pnl_currency_usd": lambda b, r, o: r["ledger_book"].update(pnl_currency="USD"),
    "book_ledger_currency_usd": lambda b, r, o: r["ledger_book"].update(ledger_currency="USD"),
    "metrics_ledger_currency_usd": lambda b, r, o: r.setdefault("metrics", {}).update(ledger_currency="USD"),
    "obs_ledger_currency_usd": lambda b, r, o: o.update(ledger_currency="USD"),
    "earlier_obs_ledger_currency_usd": lambda b, r, o: _tie(
        r, o, as_of="2026-12-07T23:34:59Z", ledger_currency="USD"),
    "ledger_book_cash_one": lambda b, r, o: r["ledger_book"].update(cash=1),
    "ledger_book_ledger_cash_one": lambda b, r, o: r["ledger_book"].update(ledger_cash=1),
    "facts_ledger_cash_one": lambda b, r, o: r["ledger_book"]["account_facts"].update(ledger_cash=1),
    "ledger_book_initial_cash_one": lambda b, r, o: r["ledger_book"].update(initial_cash=1),
    "cash_fill_count_without_ledger_cash": lambda b, r, o: r.pop("ledger_cash"),
    "ledger_cash_without_fill_count": lambda b, r, o: r.pop("ledger_cash_fill_count"),
    "metrics_total_trades_contradicts_fallback": lambda b, r, o: (
        r.pop("ledger_fill_count"), r.update(total_trades=o["fill_count"],
                                             metrics={"total_trades": o["fill_count"] + 1})),
    "book_2099_under_future_last_event": lambda b, r, o: (
        r.update(last_event_at="2099-01-02T00:00:00Z"),
        r["ledger_book"].update(event_time="2099-01-01T00:00:00Z")),
    "obs_2099_under_future_last_event": lambda b, r, o: (
        r.update(last_event_at="2099-01-02T00:00:00Z"), o.update(as_of="2099-01-01T00:00:00Z")),
}
# A conflicting binding claim is refused as unverifiable before any aggregate check.
del PAUSED_SOURCE_MUTATIONS["conflicting_raw_runtime_binding_id"]
TWO_MEMBER_SUBTOTAL = 16072.833438


def publish_qinghe_scalar(raws):
    """Give Qinghe the summary scalars too: the other wire shape of the same book."""
    raw = raws[_PAUSED_ROOT_ROWS[1][2]]
    obs = raw["quarter_equity_observations"][0]
    raw.update(pnl=obs["pnl"], initial_cash=obs["initial_cash"], portfolio_value=obs["equity"],
               pnl_at=obs["as_of"], pnl_period_start_at=obs["period_start_at"],
               pnl_definition=obs["valuation_method"])


def mutate_paused_source(mutation, bindings, raws):
    PAUSED_SOURCE_MUTATIONS[mutation](*_qinghe(bindings, raws))


@pytest.mark.parametrize("scalar", [False, True])
@pytest.mark.parametrize("mutation", sorted(PAUSED_SOURCE_MUTATIONS))
def test_formal_witness_rejects_three_member_response_over_mutated_source(mutation, scalar):
    people, bindings, raws = paused_three_row_world()
    if scalar:
        publish_qinghe_scalar(raws)
    world = _build_bff_pulse_world(people, bindings, raws)
    mutate_paused_source(mutation, world["bindings"], world["raw"])
    report = probe.check(after_close_fetcher(world), "tenant-dev")
    assert not report["passed"], report
    assert "pnl_group_value_mismatch" in report["failed"] or "pnl_group_scope_mismatch" in report["failed"], report


@pytest.mark.parametrize("mutation,scalar", [
    ("obs_equity_missing", False), ("obs_equity_moved_to_portfolio_value", True), ("obs_cash_one", True),
    ("tied_obs_cash_one", True), ("tied_obs_amount_conflict", True), ("book_cash_one", True),
    ("book_refusal", True), ("later_foreign_binding_obs", True),
] + [(name, True) for name in (
    "book_pnl_currency_usd", "book_ledger_currency_usd", "metrics_ledger_currency_usd",
    "obs_ledger_currency_usd", "ledger_book_cash_one", "ledger_book_ledger_cash_one", "facts_ledger_cash_one",
    "cash_fill_count_without_ledger_cash")])
def test_formal_witness_accepts_product_two_member_subtotal(mutation, scalar):
    people, bindings, raws = paused_three_row_world()
    if scalar:
        publish_qinghe_scalar(raws)
    mutate_paused_source(mutation, bindings, raws)
    world = _build_bff_pulse_world(people, bindings, raws)
    group, = world["pulse"]["summary"]["pnl_groups"]
    assert group["value"] == pytest.approx(TWO_MEMBER_SUBTOTAL, abs=1e-6)
    report = probe.check(after_close_fetcher(world), "tenant-dev")
    assert report["passed"], report


@pytest.mark.parametrize("patch", [{}, {"fill_count": 7}, {"period_start_at": "2026-12-07T23:34:59Z"}])
def test_formal_witness_takes_currency_from_an_authorized_earlier_sample(patch):
    people, bindings, raws = paused_three_row_world()
    _currency_only_from_earlier_sample(*_qinghe(bindings, raws)[1:], **patch)
    world = _build_bff_pulse_world(people, bindings, raws)
    group, = world["pulse"]["summary"]["pnl_groups"]
    assert group["covered_runtime_count"] == 3
    report = probe.check(after_close_fetcher(world), "tenant-dev")
    assert report["passed"], report


@pytest.mark.parametrize("quote", [
    {"mark": {}}, {"ref": {}}, {"ref": {"binding_id": "current"}},
])
def test_formal_witness_takes_currency_from_an_authorized_quote(quote):
    people, bindings, raws = paused_three_row_world()
    _, raw, _ = _qinghe(bindings, raws)
    if quote.get("ref"):
        quote = {"ref": {"binding_id": raw["binding_id"]}}
    _currency_only_from(raw, **quote)
    world = _build_bff_pulse_world(people, bindings, raws)
    group, = world["pulse"]["summary"]["pnl_groups"]
    assert group["covered_runtime_count"] == 3
    report = probe.check(after_close_fetcher(world), "tenant-dev")
    assert report["passed"], report


@pytest.mark.parametrize("patch", [
    lambda b, r: _environment_only(r, "paper"),
    # A predecessor's valuation may predate activation; the current summary may not.
    lambda b, r: b.update(activated_at="2026-12-30T06:00:00Z"),
    lambda b, r: b.update(created_at="2026-12-30T06:00:00Z"),
    lambda b, r: b.update(activated_at="2026-12-30T06:00:00Z", created_at="2026-12-30T06:30:00Z"),
])
def test_formal_witness_keeps_paper_environment_and_summary_after_binding_start(patch):
    people, bindings, raws = paused_three_row_world()
    binding, raw, _ = _qinghe(bindings, raws)
    patch(binding, raw)
    world = _build_bff_pulse_world(people, bindings, raws)
    group, = world["pulse"]["summary"]["pnl_groups"]
    assert group["covered_runtime_count"] == 3
    report = probe.check(after_close_fetcher(world), "tenant-dev")
    assert report["passed"], report


# Qinghe claims on other layers that agree with its book, shared by both witnesses.
AGREEING_LAYER_CLAIMS = {
    "currencies": lambda r, o: [record.update(currency="TWD", ledger_currency="TWD", pnl_currency="TWD")
                                for record in (r["ledger_book"], r.setdefault("metrics", {}), o)],
    "cash_and_capital": lambda r, o: [
        record.update(cash=o["equity"], ledger_cash=o["equity"], initial_cash=o["initial_cash"])
        for record in (r["ledger_book"], r["ledger_book"]["account_facts"])],
    # A future event raises no bound, and leaves a book dated before collection proven.
    "future_last_event": lambda r, o: r.update(last_event_at="2099-01-02T00:00:00Z"),
}


@pytest.mark.parametrize("case", sorted(AGREEING_LAYER_CLAIMS))
def test_formal_witness_keeps_book_with_agreeing_layer_claims(case):
    people, bindings, raws = paused_three_row_world()
    _, raw, obs = _qinghe(bindings, raws)
    AGREEING_LAYER_CLAIMS[case](raw, obs)
    world = _build_bff_pulse_world(people, bindings, raws)
    group, = world["pulse"]["summary"]["pnl_groups"]
    assert group["covered_runtime_count"] == 3
    report = probe.check(after_close_fetcher(world), "tenant-dev")
    assert report["passed"], report


@pytest.mark.parametrize("patch", [
    lambda r, o: (r.pop("ledger_cash"), r.pop("ledger_cash_fill_count")),
    lambda r, o: (r.pop("ledger_fill_count"), r.update(total_trades=o["fill_count"],
                                                      metrics={"total_trades": o["fill_count"]})),
    lambda r, o: _tie(r, o, as_of="2026-12-07T23:34:59Z", ledger_currency="TWD"),
])
def test_paused_book_proof_keeps_absent_or_agreeing_claims(patch):
    from acceptance.trading_pulse_facts import _proven_flat_paper_book

    _, bindings, raws = paused_three_row_world()
    binding, raw, obs = _qinghe(bindings, raws)
    patch(raw, obs)
    assert _proven_flat_paper_book(raw, raw["binding_id"], binding=binding) is not None


def _claim_ranked(entry):
    entry.update(ranking_eligible=True, rank=1, ranking_metric_value=entry["return_on_capital"])


@pytest.mark.parametrize("attack", [
    "inline_ranked", "inline_eligible_only", "inline_rank_only", "inline_value_only",
    "inline_current_provenance", "block_ranked", "both_mixed_currency_status",
    "row_mixed_currency_status", "ctx_mixed_currency_status", "both_initial_cash_missing",
    "both_cash_missing", "both_portfolio_value_missing", "row_initial_cash_missing",
    "ctx_initial_cash_missing", "both_as_of_missing", "pnl_metric_reason",
])
def test_formal_witness_rejects_ranked_history_and_incomplete_carried_cash_book(attack):
    world = _build_bff_pulse_world(*paused_three_row_world())
    row = world["pulse"]["runtime_rows"][1]
    ctx = row["performance_context"]
    entry = world["pulse"]["rankings"][1]
    if attack == "inline_ranked":
        _claim_ranked(entry)
    elif attack == "inline_eligible_only":
        entry["ranking_eligible"] = True
    elif attack == "inline_rank_only":
        entry["rank"] = 1
    elif attack == "inline_value_only":
        entry["ranking_metric_value"] = entry["return_on_capital"]
    elif attack == "inline_current_provenance":
        entry["performance_context"] = {**ctx, "source_status": "available", "valuation_status": "current"}
    elif attack == "block_ranked":
        world["rankings"]["items"][0]["items"].append(
            {**entry, "rank": 1, "ranking_metric_value": entry["return_on_capital"]})
    elif attack.endswith("mixed_currency_status"):
        for target, name in ((row, "row"), (ctx, "ctx")):
            if attack.startswith((name, "both")):
                target["pnl_currency_status"] = "mixed"
    elif attack == "pnl_metric_reason":
        ctx["metric_reasons"]["pnl"] = "binding_mismatch"
    else:
        field = attack.split("_", 1)[1].removesuffix("_missing")
        for target, name in ((row, "row"), (ctx, "ctx")):
            if attack.startswith((name, "both")):
                target.pop(field)
    report = probe.check(after_close_fetcher(world), "tenant-dev")
    assert not report["passed"], (attack, report)


def test_formal_witness_keeps_unranked_history_and_consistent_fresh_ranking():
    people, bindings, raws = paused_three_row_world()
    world = _build_bff_pulse_world(people, bindings, raws)
    assert [e["ranking_eligible"] for e in world["pulse"]["rankings"]] == [False] * 3
    assert probe.check(after_close_fetcher(world), "tenant-dev")["passed"]


@pytest.mark.parametrize("served", ["runtime_rows", "rankings"])
@pytest.mark.parametrize("field,key,value,code", [
    ("metric_periods", "start_at", "2099-01-01T00:00:00Z", "carried_row_scope_mismatch"),
    ("metric_periods", "as_of", "2099-01-01T00:00:00Z", "carried_row_scope_mismatch"),
    ("metric_periods", "end_at", "2099-01-01T00:00:00Z", "carried_row_scope_mismatch"),
    ("metric_periods", "start_at", None, "carried_row_scope_mismatch"),
    ("metric_units", None, "USD", "row_pnl_currency_mismatch"),
])
def test_formal_witness_rejects_contradicting_carried_metric_declaration(served, field, key, value, code):
    world = _build_bff_pulse_world(*paused_three_row_world())
    entry = world["pulse"][served][1]
    ctx = entry["performance_context"] = copy.deepcopy(entry["performance_context"])
    if key is None:
        ctx[field]["pnl"] = value
    else:
        ctx[field]["pnl"][key] = value
    report = probe.check(after_close_fetcher(world), "tenant-dev")
    assert not report["passed"] and code in report["failed"], report


@pytest.mark.parametrize("attack,code", [
    ({"runtime_binding_id": "foreign"}, "inline_ranking_identity_mismatch"),
    ("duplicate", "inline_ranking_identity_mismatch"),
    ("removed", "inline_ranking_identity_mismatch"),
    ({"pnl": 1}, "inline_pnl_mismatch"),
    ({"pnl": None}, "inline_pnl_mismatch"),
    ({"currency": "USD"}, "inline_currency_mismatch"),
    ({"pnl_currency": "USD"}, "inline_currency_mismatch"),
])
def test_formal_witness_checks_inline_history_identity_amount_and_currency(attack, code):
    world = _build_bff_pulse_world(*paused_three_row_world())
    inline = world["pulse"]["rankings"]
    if attack == "duplicate":
        inline.append(dict(inline[1]))
    elif attack == "removed":
        del inline[1]
    else:
        inline[1].update(attack)
    report = probe.check(after_close_fetcher(world), "tenant-dev")
    assert not report["passed"] and code in report["failed"], report


def _fresh_paused_qinghe(*, status="paused"):
    """Qinghe's heartbeat is fresh again, but the market-input pause is unresumed."""
    people, bindings, raws = paused_three_row_world()
    bindings[1]["status"] = status
    raw = raws[_PAUSED_ROOT_ROWS[1][2]]
    raw.pop("staleness")
    raw.pop("health_summary")
    return people, bindings, raws


def test_formal_witness_withholds_rank_for_fresh_unresumed_market_input_pause():
    people, bindings, raws = _fresh_paused_qinghe()
    world = _build_bff_pulse_world(people, bindings, raws)
    assert world["pulse"]["rankings"][1]["ranking_eligible"] is False
    group, = world["pulse"]["summary"]["pnl_groups"]
    assert group["covered_runtime_count"] == 3
    report = probe.check(after_close_fetcher(world), "tenant-dev")
    assert report["passed"], report

    active = copy.deepcopy(bindings)
    active[1]["status"] = "active"
    forged = _build_bff_pulse_world(people, active, copy.deepcopy(raws))
    world["rankings"] = forged["rankings"]
    for field in probe.RANK_CLAIMS:
        world["pulse"]["rankings"][1][field] = forged["pulse"]["rankings"][1].get(field)
    assert world["pulse"]["rankings"][1]["rank"] == 1
    report = probe.check(after_close_fetcher(world), "tenant-dev")
    assert not report["passed"], report
    assert {"inline_ranking_unproven_claim", "ranked_comparison_scope_mismatch"} <= set(report["failed"])


@pytest.mark.parametrize("status,reason", [("active", "market_input_stale"), ("paused", "market_input_session_closed")])
def test_market_input_rank_withholding_keeps_active_and_session_closed(status, reason):
    from acceptance.trading_pulse_facts import market_input_pause_withholds_rank
    from services.control_plane.bff.management_read_models import service as bff

    binding = paused_flat_paper_binding("p", "r", "b", status=status, reason=reason)
    assert market_input_pause_withholds_rank(binding) is False
    assert bff._market_input_pause_withholds_rank(binding) is False


@pytest.mark.parametrize("cash_as_of", ["2099-01-01T00:00:00Z", "invalid", ""])
def test_formal_witness_rejects_impossible_ledger_cash_time(cash_as_of):
    world = _build_bff_pulse_world(*paused_three_row_world())
    world["raw"][_PAUSED_ROOT_ROWS[1][2]]["ledger_cash_as_of"] = cash_as_of
    report = probe.check(after_close_fetcher(world), "tenant-dev")
    assert not report["passed"] and "pnl_group_value_mismatch" in report["failed"], report


def test_formal_witness_accepts_earlier_first_seen_cash_time():
    people, bindings, raws = paused_three_row_world()
    raw = raws[_PAUSED_ROOT_ROWS[1][2]]
    raw["ledger_cash_as_of"] = "2026-12-01T00:00:00Z"
    world = _build_bff_pulse_world(people, bindings, raws)
    group, = world["pulse"]["summary"]["pnl_groups"]
    assert group["covered_runtime_count"] == 3
    assert probe.check(after_close_fetcher(world), "tenant-dev")["passed"]


@pytest.mark.parametrize("status", ["paused", "pending_pause"])
def test_degraded_paused_book_without_heartbeat_block_needs_full_proof(status):
    people, bindings, raws = paused_three_row_world()
    bindings[1]["status"] = status
    raw = raws[_PAUSED_ROOT_ROWS[1][2]]
    raw.pop("staleness")
    raw["ledger_book"]["refusal"] = {"code": "book_unsaved"}
    bid = bindings[1]["binding_id"]
    assert ledger_pnl_facts(raw, bid, binding=bindings[1]) is raw
    world = _build_bff_pulse_world(people, bindings, raws)
    world["pulse"]["runtime_rows"][1]["telemetry_summary"]["metrics"]["pnl"] = _PAUSED_ROOT_ROWS[1][6]
    report = probe.check(after_close_fetcher(world), "tenant-dev")
    assert not report["passed"] and "metric_mismatch:pnl" in report["failed"], report


@pytest.mark.parametrize("served", ["pulse", "rankings"])
@pytest.mark.parametrize("attack", ["extra_usd", "value", "available", "stale_count", "empty", "future"])
def test_probe_checks_carried_subtotals_on_both_served_responses(served, attack):
    world = _build_bff_pulse_world(*paused_three_row_world())
    groups = world[served]["summary"]["pnl_groups"]
    if attack == "extra_usd":
        groups.append({**groups[0], "currency": "USD", "value": 999})
    elif attack == "value":
        groups[0]["value"] = 1
    elif attack == "available":
        groups[0]["source_status"] = "available"
        groups[0]["stale_runtime_count"] = 0
    elif attack == "stale_count":
        groups[0]["stale_runtime_count"] = 0
    elif attack == "empty":
        groups.clear()
    else:
        for field in ("period_end_at", "as_of"):
            groups[0][field] = "2099-01-01T00:00:00Z"
    calls = []
    base = after_close_fetcher(world)
    report = probe.check(lambda path: calls.append(path) or base(path), "tenant-dev")
    prefix = "rankings_" if served == "rankings" else ""
    assert not report["passed"]
    assert any(code.startswith(prefix + "pnl_group_") for code in report["failed"]), report
    assert sum("/rankings" in path for path in calls) == 1


@pytest.mark.parametrize("claim,code", [
    ("total", "carried_total_pnl_mismatch"), ("card", "carried_total_pnl_mismatch"),
    ("row_fills", "ledger_fill_count_mismatch"), ("inline_fills", "carried_row_book_mismatch"),
])
def test_probe_checks_carried_total_and_context_fill_count(claim, code):
    world = _build_bff_pulse_world(*paused_three_row_world())
    pulse = world["pulse"]
    total = pulse["summary"]["pnl_groups"][0]["value"]
    pulse["summary"]["total_pnl"] = total
    pulse["cards"] = [{"card_id": "pnl", "value": total}]
    assert probe.check(after_close_fetcher(world), "tenant-dev")["passed"]
    if claim == "total":
        pulse["summary"]["total_pnl"] = 999
    elif claim == "card":
        pulse["cards"][0]["value"] = 999
    else:
        entry = pulse["runtime_rows" if claim == "row_fills" else "rankings"][1]
        entry["performance_context"] = {**entry["performance_context"], "ledger_fill_count": 999}
    report = probe.check(after_close_fetcher(world), "tenant-dev")
    assert code in report["failed"], report


def ambiguate_registry(kind, people, bindings):
    if kind == "repeated_binding":
        bindings.append(copy.deepcopy(bindings[1]))
    elif kind == "repeated_runtime":
        bindings.append({**copy.deepcopy(bindings[1]), "runtime_binding_id": "rb-other", "binding_id": "rb-other"})
    elif kind == "repeated_binding_id":
        bindings.append({**copy.deepcopy(bindings[1]), "runtime_id": "rt-other"})
    elif kind == "conflicting_binding_claims":
        bindings[1]["binding_id"] = "rb-other"
    elif kind == "unrelated_capital_binding_claim":
        bindings[1].update(runtime_binding_id=bindings[1]["binding_id"],
                           persona_capital_binding_id="pcb-own", binding_id="pcb-other")
    else:
        people.append(copy.deepcopy(people[1]))


AMBIGUOUS_REGISTRY = ["repeated_binding", "repeated_runtime", "repeated_binding_id",
                      "conflicting_binding_claims", "repeated_persona",
                      "unrelated_capital_binding_claim"]


def test_capital_authority_reference_is_not_a_second_runtime_binding():
    claim = {"runtime_id": "rt-1", "runtime_binding_id": "rb-1", "binding_id": "pcb-1",
             "persona_capital_binding_id": "pcb-1"}
    assert not ambiguous_registry_identity([], [claim])
    # One capital authority may back two runtimes; each runtime binding is still named once.
    assert not ambiguous_registry_identity([], [claim, {**claim, "runtime_id": "rt-2",
                                                        "runtime_binding_id": "rb-2"}])


@pytest.mark.parametrize("kind", AMBIGUOUS_REGISTRY)
def test_probe_refuses_ambiguous_registry_identity_before_telemetry(kind):
    world = _build_bff_pulse_world(*paused_three_row_world())
    ambiguate_registry(kind, world["people"], world["bindings"])
    calls = []
    base = after_close_fetcher(world)
    with pytest.raises(probe.Unverifiable, match="independent_identity_ambiguous"):
        probe.check(lambda path: calls.append(path) or base(path), "tenant-dev")
    assert not any("telemetry" in path for path in calls)


CONTRADICTORY_QINGHE_BOOK = ["start_after_last_fill", "counted_total_above_book",
                             "executed_below_book", "invalid_total_costs"]


def contradict_qinghe_book(mutation, raws):
    raw = raws[_PAUSED_ROOT_ROWS[1][2]]
    if mutation == "start_after_last_fill":
        raw["quarter_equity_observations"][0]["period_start_at"] = "2026-12-07T23:34:59Z"
    elif mutation == "counted_total_above_book":
        raw["_counted_fill_total"] = 9
    elif mutation == "executed_below_book":
        raw["executed_trade_count"] = 7
    else:
        raw["ledger_book"]["account_facts"].update(realized_pnl=0, total_costs="invalid")


@pytest.mark.parametrize("mutation", CONTRADICTORY_QINGHE_BOOK)
def test_formal_witness_rejects_subtotal_over_contradictory_paused_book(mutation):
    people, bindings, raws = paused_three_row_world()
    world = _build_bff_pulse_world(people, bindings, raws)
    contradict_qinghe_book(mutation, world["raw"])
    assert ledger_pnl_facts(raws[bindings[1]["runtime_id"]], bindings[1]["binding_id"],
                            binding=bindings[1]).get("pnl") is None
    report = probe.check(after_close_fetcher(world), "tenant-dev")
    assert not report["passed"] and "pnl_group_value_mismatch" in report["failed"], report


@pytest.mark.parametrize("attack,code", [
    ("top_runtime", "rankings_top_runtime_mismatch"),
    ("scope_tenant", "operator_scope_tenant_mismatch"),
    ("row_last_fill", "row_last_fill_mismatch"),
    ("inline_last_fill", "inline_last_fill_mismatch"),
    ("summary_usd", "portfolio_pnl_currency_mismatch"),
    ("rankings_usd", "portfolio_pnl_currency_mismatch"),
    ("card_usd", "portfolio_pnl_currency_mismatch"),
])
def test_formal_witness_rejects_unproven_response_declarations(attack, code):
    world = _build_bff_pulse_world(*paused_three_row_world())
    pulse, rankings = world["pulse"], world["rankings"]
    total = pulse["summary"]["pnl_groups"][0]["value"]
    named = {"pnl_currency": "TWD", "pnl_currency_status": "single_currency"}
    pulse["summary"].update(named, total_pnl=total)
    rankings["summary"].update(named, top_runtime_id=None)
    pulse["cards"] = [{"card_id": "pnl", "value": total, "details": dict(named)}]
    assert probe.check(after_close_fetcher(world), "tenant-dev")["passed"]

    if attack == "top_runtime":
        rankings["summary"]["top_runtime_id"] = "rt-ad81501b"
    elif attack == "scope_tenant":
        for response in (pulse, rankings):
            response["summary"]["operator_scope"]["tenant_id"] = "tenant-other"
    elif attack == "row_last_fill":
        pulse["runtime_rows"][1]["performance_context"]["last_fill_at"] = "2026-12-08T00:00:00Z"
    elif attack == "inline_last_fill":
        pulse["rankings"][1]["last_fill_at"] = "2026-12-08T00:00:00Z"
    elif attack == "summary_usd":
        pulse["summary"]["pnl_currency"] = "USD"
    elif attack == "rankings_usd":
        rankings["summary"]["pnl_currency"] = "USD"
    else:
        pulse["cards"][0]["details"]["pnl_currency"] = "USD"
    report = probe.check(after_close_fetcher(world), "tenant-dev")
    assert code in report["failed"], report


@pytest.mark.parametrize("projection", ["inline", "runtime_row", "both"])
@pytest.mark.parametrize("alone", [False, True])
@pytest.mark.parametrize("claim", [{"source_status": "available"}, {"valuation_status": "current"}])
def test_formal_witness_rejects_current_claim_on_stale_source_without_a_subtotal(projection, alone, claim):
    people, bindings, raws = paused_three_row_world()
    if alone:
        rid = bindings[0]["runtime_id"]
        people, bindings, raws = people[:1], bindings[:1], {rid: raws[rid]}
    raws[bindings[0]["runtime_id"]]["ledger_book"]["refusal"] = {"code": "book_unsaved"}
    world = _build_bff_pulse_world(people, bindings, raws)
    assert probe.check(after_close_fetcher(world), "tenant-dev")["passed"]

    codes = set()
    for name, key, code in (("inline", "rankings", "inline_stale_claimed_current"),
                            ("runtime_row", "runtime_rows", "row_stale_claimed_current")):
        if projection in (name, "both"):
            entry = world["pulse"][key][0]
            entry["performance_context"] = {**entry["performance_context"], **claim}
            codes.add(code)
    report = probe.check(after_close_fetcher(world), "tenant-dev")
    assert not report["passed"] and codes <= set(report["failed"]), report


@pytest.mark.parametrize("claim", [
    {"pnl_currency": None, "pnl_currency_status": "mixed", "pnl_currency_reason": "mixed_currency_without_fx"},
    {"pnl_currency_status": "mixed"},
    {"pnl_currency_status": "unknown"},
    {"pnl_currency_reason": "mixed_currency_without_fx"},
])
@pytest.mark.parametrize("served", ["pulse", "rankings", "card"])
def test_formal_witness_rejects_mixed_or_unknown_currency_over_proven_single_currency(served, claim):
    world = _build_bff_pulse_world(*paused_three_row_world())
    if served == "card":
        world["pulse"]["cards"] = [{"card_id": "pnl", "value": world["pulse"]["summary"]["pnl_groups"][0]["value"],
                                    "details": dict(claim)}]
    else:
        world[served]["summary"].update(claim)
    report = probe.check(after_close_fetcher(world), "tenant-dev")
    assert "portfolio_pnl_currency_mismatch" in report["failed"], report


@pytest.mark.parametrize("field", ["binding_id", "runtime_binding_id", "pnl_binding_id"])
@pytest.mark.parametrize("pad", ["{} ", " {}"])
def test_formal_witness_refuses_padded_binding_claim(field, pad):
    world = _build_bff_pulse_world(*paused_three_row_world())
    binding, raw, _ = _qinghe(world["bindings"], world["raw"])
    raw[field] = pad.format(binding["binding_id"])
    assert ledger_pnl_facts(raw, binding["binding_id"], binding=binding).get("pnl") is None
    with pytest.raises(probe.Unverifiable, match="independent_telemetry_scope_changed"):
        probe.check(after_close_fetcher(world), "tenant-dev")


@pytest.mark.parametrize("target", ["book_tenant", "book_runtime", "facts_tenant", "facts_runtime"])
def test_padded_book_identity_is_not_proof(target):
    _, bindings, raws = paused_three_row_world()
    binding, raw, _ = _qinghe(bindings, raws)
    owner, field = target.split("_")
    record = raw["ledger_book"] if owner == "book" else raw["ledger_book"]["account_facts"]
    record[field + "_id"] = raw[field + "_id"] + " "
    assert ledger_pnl_facts(raw, binding["binding_id"], binding=binding) is raw


def book_before_period(raws):
    raw = raws[_PAUSED_ROOT_ROWS[1][2]]
    raw.pop("last_fill")
    raw["ledger_book"]["event_time"] = "2026-11-09T07:01:48Z"


def zero_fills_with_last_fill(raws):
    publish_qinghe_scalar(raws)
    raw = raws[_PAUSED_ROOT_ROWS[1][2]]
    for field in ("ledger_fill_count", "executed_trade_count", "_counted_fill_through", "ledger_cash_fill_count"):
        raw[field] = 0
    raw["ledger_book"]["account_facts"]["fill_count"] = 0
    raw["quarter_equity_observations"][0]["fill_count"] = 0


def zero_fills_with_pnl(raws):
    zero_fills_with_last_fill(raws)
    raws[_PAUSED_ROOT_ROWS[1][2]].pop("last_fill")


@pytest.mark.parametrize("contradiction", [book_before_period, zero_fills_with_last_fill, zero_fills_with_pnl])
def test_formal_witness_drops_self_contradictory_book_from_subtotal(contradiction):
    people, bindings, raws = paused_three_row_world()
    contradiction(raws)
    facts = [{"persona_id": b["persona_id"], "runtime_id": b["runtime_id"], "stage": "paper",
              "binding_id": b["binding_id"], "binding": b,
              "raw": ledger_pnl_facts(raws[b["runtime_id"]], b["binding_id"], binding=b)} for b in bindings]
    group, = pnl_groups(facts)
    assert group["value"] == pytest.approx(TWO_MEMBER_SUBTOTAL, abs=1e-6)
    # The in-repo product still sums all three; the witness refuses that response.
    world = _build_bff_pulse_world(people, bindings, raws)
    served, = world["pulse"]["summary"]["pnl_groups"]
    assert served["covered_persona_count"] == 3
    report = probe.check(after_close_fetcher(world), "tenant-dev")
    assert "pnl_group_value_mismatch" in report["failed"], report


def test_flat_book_with_no_fills_and_no_pnl_stays_proven():
    from acceptance.trading_pulse_facts import carried_stale_book

    _, bindings, raws = paused_three_row_world()
    zero_fills_with_pnl(raws)
    binding, raw, obs = _qinghe(bindings, raws)
    for field in ("pnl_at", "pnl"):
        raw.pop(field)
    raw.update(ledger_cash=100000.0, portfolio_value=100000.0)
    obs.update(pnl=0.0, equity=100000.0)
    raw["ledger_book"]["account_facts"].update(cash=100000.0, realized_pnl=0.0, total_costs=0.0)
    facts = ledger_pnl_facts(raw, binding["binding_id"], binding=binding)
    assert facts["pnl"] == 0.0
    assert carried_stale_book({"stage": "paper", "binding": binding, "binding_id": binding["binding_id"],
                               "raw": facts})["pnl"] == 0.0


@pytest.mark.parametrize("field", ["capital_pool_id", "paper_account_id"])
@pytest.mark.parametrize("pad", ["{} ", " {}"])
def test_padded_account_claim_is_not_proof(field, pad):
    people, bindings, raws = paused_three_row_world()
    world = _build_bff_pulse_world(people, bindings, raws)
    binding, raw, _ = _qinghe(world["bindings"], world["raw"])
    account = raw["ledger_book"]["paper_account"]
    if field == "paper_account_id":
        raw[field] = raw["capital_pool_id"]
    account[field] = pad.format(raw[field])
    assert ledger_pnl_facts(raw, binding["binding_id"], binding=binding) is raw
    facts = [{"persona_id": b["persona_id"], "runtime_id": b["runtime_id"], "stage": "paper",
              "binding_id": b["binding_id"], "binding": b,
              "raw": ledger_pnl_facts(world["raw"][b["runtime_id"]], b["binding_id"], binding=b)}
             for b in world["bindings"]]
    group, = pnl_groups(facts)
    assert group["value"] == pytest.approx(TWO_MEMBER_SUBTOTAL, abs=1e-6)
    report = probe.check(after_close_fetcher(world), "tenant-dev")
    assert "pnl_group_value_mismatch" in report["failed"], report


def _mixed_qinghe(raws):
    raws[_PAUSED_ROOT_ROWS[1][2]]["_currency_by_symbol"]["AAPL"] = "USD"


def _unlabelled_qinghe(raws):
    raw = raws[_PAUSED_ROOT_ROWS[1][2]]
    publish_qinghe_scalar(raws)
    raw.pop("_currency_by_symbol")
    raw.pop("last_fill")


@pytest.mark.parametrize("change,status,reason", [
    (_mixed_qinghe, "mixed", "mixed_currency_without_fx"),
    (_unlabelled_qinghe, "unknown", "no_currency_fact"),
])
@pytest.mark.parametrize("served", ["pulse", "rankings", "card"])
def test_formal_witness_keeps_unresolved_row_currency_in_portfolio(served, change, status, reason):
    people, bindings, raws = paused_three_row_world()
    change(raws)
    world = _build_bff_pulse_world(people, bindings, raws)
    group, = world["pulse"]["summary"]["pnl_groups"]
    assert group["value"] == pytest.approx(TWO_MEMBER_SUBTOTAL, abs=1e-6)

    def serve(claim):
        changed = copy.deepcopy(world)
        if served == "card":
            changed["pulse"]["cards"] = [{"card_id": "pnl", "value": None, "details": claim}]
        else:
            changed[served]["summary"].update(claim)
        return probe.check(after_close_fetcher(changed), "tenant-dev")

    honest = serve({"pnl_currency": None, "pnl_currency_status": status, "pnl_currency_reason": reason})
    assert honest["passed"], honest
    narrowed = serve({"pnl_currency": "TWD", "pnl_currency_status": "single_currency", "pnl_currency_reason": None})
    assert "portfolio_pnl_currency_mismatch" in narrowed["failed"], narrowed


@pytest.mark.parametrize("claim", [
    lambda b, r, o: r.update(_counted_fill_ids=[f"fill-{i}" for i in range(o["fill_count"])]),
    lambda b, r, o: r.update(_counted_fill_ids=["fill-1"]),
    lambda b, r, o: r.update(_counted_fill_ids=["fill-1"] * (o["fill_count"] + 1)),
    lambda b, r, o: o.update(runtime_binding_id=o["binding_id"], deployment_stage="paper"),
    lambda b, r, o: r["ledger_book"].update(deployment_stage="paper_running", runtime_binding_id=r["binding_id"]),
    lambda b, r, o: r["ledger_book"]["account_facts"].update(cash=round(o["equity"], 6)),
])
def test_formal_witness_keeps_three_members_for_consistent_book_claims(claim):
    people, bindings, raws = paused_three_row_world()
    claim(*_qinghe(bindings, raws))
    world = _build_bff_pulse_world(people, bindings, raws)
    group, = world["pulse"]["summary"]["pnl_groups"]
    assert group["covered_runtime_count"] == 3
    report = probe.check(after_close_fetcher(world), "tenant-dev")
    assert report["passed"], report


def scale_qinghe_principal(raws, capital=100000000.0):
    """The same book and gain on a much larger principal."""
    raw = raws[_PAUSED_ROOT_ROWS[1][2]]
    obs = raw["quarter_equity_observations"][0]
    equity = capital + obs["pnl"]
    obs.update(initial_cash=capital, equity=equity)
    raw["ledger_cash"] = equity
    raw["ledger_book"]["account_facts"].update(initial_cash=capital, cash=equity)


@pytest.mark.parametrize("delta,members", [(0.0, 3), (0.05, 2)])
def test_book_cash_precision_does_not_grow_with_principal(delta, members):
    people, bindings, raws = paused_three_row_world()
    scale_qinghe_principal(raws)
    raws[_PAUSED_ROOT_ROWS[1][2]]["ledger_book"]["account_facts"]["cash"] += delta
    facts = [{"persona_id": b["persona_id"], "runtime_id": b["runtime_id"], "stage": "paper",
              "binding_id": b["binding_id"], "binding": b,
              "raw": ledger_pnl_facts(raws[b["runtime_id"]], b["binding_id"], binding=b)} for b in bindings]
    group, = pnl_groups(facts)
    assert group["covered_persona_count"] == members


@pytest.mark.parametrize("served,code", [
    ("pulse", "pnl_group_value_mismatch"), ("rankings", "rankings_pnl_group_value_mismatch"),
])
def test_formal_witness_holds_carried_subtotal_to_absolute_precision(served, code):
    world = _build_bff_pulse_world(*paused_three_row_world())
    world[served]["summary"]["pnl_groups"][0]["value"] += 0.000015
    report = probe.check(after_close_fetcher(world), "tenant-dev")
    assert code in report["failed"], report


_FOREIGN_PERIOD = "2099-01-01T00:00:00Z"
CONTRADICTING_PERIODS = {
    "structured": {"pnl_period": {"start_at": _FOREIGN_PERIOD, "as_of": "2099-01-02T00:00:00Z"}},
    "structured_start": {"pnl_period": {"start_at": _FOREIGN_PERIOD}},
    "structured_as_of": {"pnl_period": {"as_of": _FOREIGN_PERIOD}},
    "structured_end": {"pnl_period": {"end_at": _FOREIGN_PERIOD}},
    "structured_malformed": {"pnl_period": {"start_at": "2026Q4"}},
    "flat_end": {"pnl_period_end_at": _FOREIGN_PERIOD},
    "timestamp_period": {"pnl_period": _FOREIGN_PERIOD},
    "timestamp_label": {"pnl_period_label": _FOREIGN_PERIOD},
    "date_label": {"pnl_period_label": "2099-01-01"},
    # Qinghe's book starts 2026-11-10T07:01:48Z.
    "naive_same_day_label": {"pnl_period_label": "2026-11-10T23:59:59"},
    "naive_start_label": {"pnl_period_label": "2026-11-10T07:01:48"},
    "trailing_space_label": {"pnl_period": _FOREIGN_PERIOD + " "},
    "leading_space_label": {"pnl_period_label": " 2099-01-01"},
    "unparsed_time_label": {"pnl_period": "since 2099-01-01"},
    "slashed_date_label": {"pnl_period_label": "2099/1/1"},
}
AGREEING_PERIODS = ["structured", "quarter_only", "text_label", "label_field", "start_label",
                    "padded_start_label", "offset_start_label", "start_date_label"]


def agreeing_period(case, obs):
    start, end = obs["period_start_at"], obs["as_of"]
    return {
        "structured": {"pnl_period": {"start_at": start, "as_of": end, "end_at": end, "quarter": "2026Q4"}},
        "quarter_only": {"pnl_period": {"quarter": "2026Q4"}},
        "text_label": {"pnl_period": "2026Q4"},
        "label_field": {"pnl_period_label": "2026Q4"},
        "start_label": {"pnl_period": start},
        "padded_start_label": {"pnl_period_label": f" {start} "},
        "offset_start_label": {"pnl_period": start.replace("Z", "+00:00")},
        "start_date_label": {"pnl_period_label": start[:10]},
    }[case]


@pytest.mark.parametrize("scalar", [False, True])
@pytest.mark.parametrize("case", sorted(CONTRADICTING_PERIODS))
def test_formal_witness_rejects_book_under_a_contradicting_period_claim(case, scalar):
    people, bindings, raws = paused_three_row_world()
    if scalar:
        publish_qinghe_scalar(raws)
    world = _build_bff_pulse_world(people, bindings, raws)
    _, raw, _ = _qinghe(world["bindings"], world["raw"])
    raw.update(CONTRADICTING_PERIODS[case])
    report = probe.check(after_close_fetcher(world), "tenant-dev")
    assert "pnl_group_value_mismatch" in report["failed"], report


@pytest.mark.parametrize("scalar", [False, True])
@pytest.mark.parametrize("case", AGREEING_PERIODS)
def test_formal_witness_keeps_book_with_an_agreeing_period_or_display_label(case, scalar):
    people, bindings, raws = paused_three_row_world()
    if scalar:
        publish_qinghe_scalar(raws)
    _, raw, obs = _qinghe(bindings, raws)
    raw.update(agreeing_period(case, obs))
    world = _build_bff_pulse_world(people, bindings, raws)
    group, = world["pulse"]["summary"]["pnl_groups"]
    assert group["covered_runtime_count"] == 3
    report = probe.check(after_close_fetcher(world), "tenant-dev")
    assert report["passed"], report


@pytest.mark.parametrize("zero", [False, True])
@pytest.mark.parametrize("missing", [("pnl_period_start_at",), ("pnl_at",), ("pnl_definition",),
                                     ("pnl_period_start_at", "pnl_at", "pnl_definition")])
def test_stale_paper_book_supplies_only_the_missing_period_facts(missing, zero):
    people, bindings, raws = paused_three_row_world()
    publish_qinghe_scalar(raws)
    binding, raw, obs = _qinghe(bindings, raws)
    if zero:
        obs.update(pnl=0.0, equity=obs["initial_cash"], cash=obs["initial_cash"])
        raw.update(pnl=0.0, portfolio_value=obs["initial_cash"])
        facts = raw["ledger_book"]["account_facts"]
        facts.update(cash=obs["initial_cash"], realized_pnl=0.0, total_costs=0.0)
        for record in (raw, raw.get("account_facts"), raw.get("metrics")):
            for key in ("cash", "ledger_cash"):
                if isinstance(record, dict) and record.get(key) is not None:
                    record[key] = obs["initial_cash"]
    for key in missing:
        del raw[key]
    original = copy.deepcopy(raw)
    out = ledger_pnl_facts(raw, raw["binding_id"], binding=binding)
    assert raw == original
    assert (out["pnl_period_start_at"], out["pnl_at"], out["pnl_definition"]) == (
        obs["period_start_at"], obs["as_of"], obs["valuation_method"])
    assert {k: v for k, v in out.items() if k not in missing} == original

    world = _build_bff_pulse_world(people, bindings, raws)
    group, = world["pulse"]["summary"]["pnl_groups"]
    assert group["covered_runtime_count"] == 3
    report = probe.check(after_close_fetcher(world), "tenant-dev")
    assert report["passed"], report


@pytest.mark.parametrize("key", ["pnl_period_start_at", "pnl_at"])
def test_unproven_stale_book_supplies_no_missing_period_fact(key):
    _, bindings, raws = paused_three_row_world()
    publish_qinghe_scalar(raws)
    binding, raw, _ = _qinghe(bindings, raws)
    del raw[key]
    raw["ledger_book"]["refusal"] = {"code": "book_unsaved"}
    assert ledger_pnl_facts(raw, raw["binding_id"], binding=binding) is raw


PROJECTION_ATTACKS = {
    "telemetry_foreign_binding": (("telemetry_summary", "binding_id"), "foreign", "row_identity_mismatch"),
    "telemetry_live_stage": (("telemetry_summary", "deployment_stage"), "live", "row_stage_mismatch"),
    "other_pool": (("capital_pool_id",), "pool-0", "row_identity_mismatch"),
    "held_position_count": (("position_count",), 1, "row_position_mismatch"),
    "held_positions": (("positions",), [{"symbol": "2330", "quantity": 1}], "row_position_mismatch"),
    "telemetry_positions": (("telemetry_summary", "positions"), [{"symbol": "2330", "quantity": 1}],
                            "row_position_mismatch"),
    "executed_count": (("executed_trade_count",), 9, "ledger_fill_count_mismatch"),
    "total_count": (("total_trades",), 9, "ledger_fill_count_mismatch"),
    "telemetry_executed_count": (("telemetry_summary", "executed_trade_count"), 9, "ledger_fill_count_mismatch"),
}


@pytest.mark.parametrize("served", ["runtime_rows", "rankings", "ranking_blocks"])
@pytest.mark.parametrize("attack", sorted(PROJECTION_ATTACKS))
def test_probe_rejects_each_contradicting_claim_on_a_proven_book(served, attack):
    world = _build_bff_pulse_world(*paused_three_row_world())
    assert probe.check(after_close_fetcher(world), "tenant-dev")["passed"]
    # Ranking blocks carry only unwithheld rows, so a paused book has none: use a running one.
    if served == "ranking_blocks":
        world = fixture()
        assert probe.check(fetcher(world), "tenant-a")["passed"]
        entry = next(b for b in world["rankings"]["items"] if b["metric"] == "pnl")["items"][0]
        read, tenant = fetcher, "tenant-a"
    else:
        entry = world["pulse"][served][1]
        read, tenant = after_close_fetcher, "tenant-dev"
    path, value, code = PROJECTION_ATTACKS[attack]
    if len(path) == 2:
        entry[path[0]] = {**(entry.get(path[0]) or {}), path[1]: value}
    else:
        entry[path[0]] = value
    report = probe.check(read(world), tenant)
    assert not report["passed"] and code in report["failed"], report


def omit_ledger_fill_count(raws, shape, **counts):
    """Qinghe states no ledger_fill_count; BFF reads total_trades instead."""
    raw = raws[_PAUSED_ROOT_ROWS[1][2]]
    fills = raw.pop("ledger_fill_count")
    if shape == "null":
        raw["ledger_fill_count"] = None
    raw.update({"total_trades": fills, "metrics": {"total_trades": fills}, **counts})


@pytest.mark.parametrize("scalar", [False, True])
@pytest.mark.parametrize("shape", ["absent", "null"])
def test_formal_witness_reads_total_trades_without_a_ledger_fill_count(shape, scalar):
    people, bindings, raws = paused_three_row_world()
    if scalar:
        publish_qinghe_scalar(raws)
    omit_ledger_fill_count(raws, shape)
    world = _build_bff_pulse_world(people, bindings, raws)
    row = world["pulse"]["runtime_rows"][1]
    assert row["fill_count"] == row["total_trades"] == 8
    assert row["performance_context"]["ledger_fill_count"] is None
    assert world["pulse"]["summary"]["pnl_groups"][0]["covered_runtime_count"] == 3
    report = probe.check(after_close_fetcher(world), "tenant-dev")
    assert report["passed"], report
    row["total_trades"] = 9
    assert "ledger_fill_count_mismatch" in probe.check(after_close_fetcher(world), "tenant-dev")["failed"]


@pytest.mark.parametrize("counts", [
    {"total_trades": 0}, {"total_trades": 9}, {"metrics": {"total_trades": 0}}, {"metrics": {"total_trades": 9}}])
@pytest.mark.parametrize("shape", ["absent", "null"])
def test_formal_witness_rejects_contradicting_fallback_trade_counts(shape, counts):
    people, bindings, raws = paused_three_row_world()
    omit_ledger_fill_count(raws, shape)
    world = _build_bff_pulse_world(people, bindings, raws)
    world["raw"][_PAUSED_ROOT_ROWS[1][2]].update(counts)
    report = probe.check(after_close_fetcher(world), "tenant-dev")
    assert not report["passed"], report
    assert {"pnl_group_value_mismatch", "pnl_group_scope_mismatch"} & set(report["failed"]), report


# (collected_at, last_event_at, ledger_cash_as_of, members) around Qinghe's book at 23:36:30Z.
_CASH_REPORT_TIMES = [
    (29, 30, 30, 2), (29, 30, 31, 2), (31, 30, 30, 3), (30, 29, 31, 2), (None, 29, 30, 2),
    (30, 30, 30, 3), (30, 31, 29, 3), (31, 29, 30, 3), (30, None, 29, 3), (None, 30, 30, 3),
]


def time_qinghe_report(raws, collected, last_event, cash):
    raw = raws[_PAUSED_ROOT_ROWS[1][2]]
    raw["ledger_book"]["event_time"] = "2026-12-07T23:36:30Z"
    for key, second in (("collected_at", collected), ("last_event_at", last_event), ("ledger_cash_as_of", cash)):
        if second is None:
            raw.pop(key, None)
        else:
            raw[key] = second if isinstance(second, str) else f"2026-12-07T23:36:{second}Z"


@pytest.mark.parametrize("scalar", [False, True])
@pytest.mark.parametrize("collected,last_event,cash,members", _CASH_REPORT_TIMES)
def test_formal_witness_bounds_cash_time_by_the_report_carrying_it(collected, last_event, cash, members, scalar):
    people, bindings, raws = paused_three_row_world()
    if scalar:
        publish_qinghe_scalar(raws)
    time_qinghe_report(raws, collected, last_event, cash)
    world = _build_bff_pulse_world(people, bindings, raws)
    group, = world["pulse"]["summary"]["pnl_groups"]
    assert group["covered_runtime_count"] == members
    report = probe.check(after_close_fetcher(world), "tenant-dev")
    subtotal_codes = [code for code in report["failed"] if "pnl_group_" in code]
    assert not subtotal_codes, report
    # Without a summary scalar, a refused book's row amount stays unproven and visible.
    assert report["passed"] is (members == 3 or scalar), report
    if not report["passed"]:
        assert "metric_mismatch:pnl" in report["failed"], report


# (collected_at, last_event_at, _binding_latest_event_at, valuation as_of, members); book at 23:36:30Z.
_VALUATION_BOUND_TIMES = [
    (30, 31, None, 31, 2), (30, 31, None, 30, 3), (30, 31, None, 29, 3), (30, 31, None, 32, 2),
    (None, 31, None, 31, 3), (None, 31, None, 32, 2),
    # A late heartbeat rewinds both report times below the owner's same-binding event.
    (30, 30, 31, 31, 3), (30, 30, 31, 32, 2), (30, 30, None, 31, 2), (30, 30, 29, 31, 2),
    (30, 31, 31, 31, 2), (30, 30, "2099-01-01T00:00:00Z", 31, 2), (30, 30, "unreadable", 31, 2),
    # The same instant, however spelled, is one delivery; another instant is not.
    (30, "2026-12-08T07:36:30+08:00", 31, 31, 3), (30, "2026-12-07T23:36:30+00:00", 31, 31, 3),
    (30, "2026-12-07T23:36:30+08:00", 31, 31, 2),
]


def bound_qinghe_valuation(raws, collected, last_event, latest, as_of, scalar):
    time_qinghe_report(raws, collected, last_event, 30)
    raw = raws[_PAUSED_ROOT_ROWS[1][2]]
    if latest is not None:
        raw["_binding_latest_event_at"] = f"2026-12-07T23:36:{latest}Z" if isinstance(latest, int) else latest
    raw["quarter_equity_observations"][0]["as_of"] = f"2026-12-07T23:36:{as_of}Z"
    if scalar:
        publish_qinghe_scalar(raws)


@pytest.mark.parametrize("scalar", [False, True])
@pytest.mark.parametrize("collected,last_event,latest,as_of,members", _VALUATION_BOUND_TIMES)
def test_formal_witness_bounds_valuation_time_by_the_report_carrying_it(
        collected, last_event, latest, as_of, members, scalar):
    people, bindings, raws = paused_three_row_world()
    bound_qinghe_valuation(raws, collected, last_event, latest, as_of, scalar)
    world = _build_bff_pulse_world(people, bindings, raws)
    group, = world["pulse"]["summary"]["pnl_groups"]
    report = probe.check(after_close_fetcher(world), "tenant-dev")
    subtotal_codes = [code for code in report["failed"] if "pnl_group_" in code]
    assert bool(subtotal_codes) is (group["covered_runtime_count"] != members), report
    if members == 3:
        assert report["passed"], report


# Which time Qinghe's report is attributed to, against the binding start:
# (collected_at, last_event_at, last_known_at, _binding_latest_event_at, start, members).
# last_heartbeat_at is last_known_at, as the owner writes it, unless _ATTRIBUTION_BEATS says.
_KNOWN, _LATER, _AFTER = "05:57:13", "06:00:00", "06:01:00"
_ATTRIBUTION_TIMES = {
    # Only the heartbeat's last_known_at is left.
    "known_before_start": (None, None, _KNOWN, None, _LATER, 2),
    "known_at_start": (None, None, _KNOWN, None, _KNOWN, 3),
    "known_after_start": (None, None, _KNOWN, None, "05:00:00", 3),
    "known_unreadable": (None, None, "unreadable", None, "05:00:00", 2),
    "known_future": (None, None, "2099-01-01T00:00:00Z", None, "05:00:00", 2),
    "no_report_time": (None, None, None, None, "05:00:00", 2),
    "watermark_is_no_report_time": (None, None, _KNOWN, _AFTER, _LATER, 2),
    # A primary time outranks the heartbeat's, in order.
    "collected_after_start": (_AFTER, None, _KNOWN, None, _LATER, 3),
    "last_event_after_start": (None, _AFTER, _KNOWN, None, _LATER, 3),
    "collected_outranks_last_event": (_KNOWN, _AFTER, _AFTER, None, _LATER, 2),
    "last_event_outranks_known": (None, _KNOWN, _AFTER, None, _LATER, 2),
    "collected_at_start": (_LATER, _LATER, _KNOWN, None, _LATER, 3),
    # A late heartbeat: the watermark never moves a report into the binding.
    "late_heartbeat_after_start": (_AFTER, _AFTER, _KNOWN, "06:05:00", _LATER, 3),
    "late_heartbeat_before_start": (_KNOWN, _KNOWN, _KNOWN, "06:05:00", _LATER, 2),
}
# The heartbeat and the staleness time derived from it disagree, or one is missing.
_ATTRIBUTION_BEATS = {
    "beat_missing": None, "beat_later": "05:58:00", "beat_earlier": "05:56:00",
    "beat_before_binding": "2026-12-06T00:00:00Z", "beat_future": "2099-01-01T00:00:00Z",
    "beat_unreadable": "bad", "beat_only": _KNOWN,
}
_ATTRIBUTION_TIMES.update({case: (None, None, _KNOWN, None, _KNOWN, 2) for case in _ATTRIBUTION_BEATS})
_ATTRIBUTION_TIMES["beat_only"] = (None, None, None, None, _KNOWN, 2)
# A primary time needs no heartbeat.
_ATTRIBUTION_TIMES["collected_without_beat"] = (_AFTER, None, _KNOWN, None, _LATER, 3)
_ATTRIBUTION_BEATS["collected_without_beat"] = None
# One instant spelled two ways is still the owner's one heartbeat.
for _case, _known_at, _beat, _members in (
        ("known_offset_spelling", "2026-12-30T05:57:13+00:00", _KNOWN, 3),
        ("beat_offset_spelling", _KNOWN, "2026-12-30T13:57:13+08:00", 3),
        ("beat_other_instant", _KNOWN, "2026-12-30T05:57:13+08:00", 2),
        ("unzoned_pair", "2026-12-30T05:57:13", "2026-12-30T05:57:13", 2)):
    _ATTRIBUTION_TIMES[_case] = (None, None, _known_at, None, _KNOWN, _members)
    _ATTRIBUTION_BEATS[_case] = _beat
# No expiry signal: the owner writes no staleness, so the heartbeat stands alone.
# Each value is the health_summary served with it.
_ATTRIBUTION_FRESH = {}
for _case, _beat, _health, _members in (
        ("fresh_beat", _PAUSED_SNAP, None, 3),
        ("fresh_beat_telemetry_ok", _PAUSED_SNAP, {"telemetry": "ok"}, 3),
        ("fresh_beat_before_binding", "05:00:00", None, 2),
        ("fresh_beat_future", "2099-01-01T00:00:00Z", None, 2),
        ("fresh_beat_unreadable", "bad", None, 2),
        ("fresh_no_beat", None, None, 2),
        ("degraded_beat_without_staleness", _PAUSED_SNAP, {"telemetry": "degraded"}, 2)):
    _ATTRIBUTION_TIMES[_case] = (None, None, None, None, _KNOWN, _members)
    _ATTRIBUTION_BEATS[_case] = _beat
    _ATTRIBUTION_FRESH[_case] = _health


# A present expiry block that cannot show freshness, beside an otherwise fresh beat.
# Only a last_known_at naming that beat still dates the report, as a stale one.
_ATTRIBUTION_BLOCKS = {}
_AT_THRESHOLD = {"age_seconds": 90, "threshold_seconds": 90}
for _case, _block in (
        ("block_age_at_threshold", _AT_THRESHOLD),
        ("block_null_known", {**_AT_THRESHOLD, "last_known_at": None}),
        ("block_empty", {}),
        ("block_known_only", {"last_known_at": "2026-12-30T06:05:42.500000Z"}),
        ("block_not_an_object", "expired")):
    _ATTRIBUTION_TIMES[_case] = (None, None, None, None, _KNOWN, 3 if _case == "block_known_only" else 2)
    _ATTRIBUTION_BEATS[_case] = "06:05:42.500000"
    _ATTRIBUTION_BLOCKS[_case] = _block


def attribute_qinghe_report(bindings, raws, case, field, scalar):
    """Apply one attribution case; return the members both witnesses must count."""
    collected, last_event, known, latest, start, members = _ATTRIBUTION_TIMES[case]
    binding, raw, _ = _qinghe(bindings, raws)

    def at(value):
        return f"2026-12-30T{value}Z" if value and value[:1] == "0" else value

    binding.pop("activated_at", None)
    binding.pop("created_at", None)
    binding[field] = at(start)
    for record, key, value in ((raw, "collected_at", collected), (raw, "last_event_at", last_event),
                               (raw, "_binding_latest_event_at", latest),
                               (raw["staleness"], "last_known_at", known),
                               (raw, "last_heartbeat_at", _ATTRIBUTION_BEATS.get(case, known))):
        record.pop(key, None)
        if value is not None:
            record[key] = at(value)
    if case in _ATTRIBUTION_FRESH:
        raw.pop("staleness")
        raw.pop("health_summary")
        if _ATTRIBUTION_FRESH[case]:
            raw["health_summary"] = dict(_ATTRIBUTION_FRESH[case])
    if case in _ATTRIBUTION_BLOCKS:
        raw["staleness"] = copy.deepcopy(_ATTRIBUTION_BLOCKS[case])
        raw.pop("health_summary")
    if scalar:
        publish_qinghe_scalar(raws)
    return members


@pytest.mark.parametrize("scalar", [False, True])
@pytest.mark.parametrize("field", ["activated_at", "created_at"])
@pytest.mark.parametrize("case", sorted(_ATTRIBUTION_TIMES))
def test_formal_witness_attributes_a_report_within_its_binding(case, field, scalar):
    people, bindings, raws = paused_three_row_world()
    members = attribute_qinghe_report(bindings, raws, case, field, scalar)
    world = _build_bff_pulse_world(people, bindings, raws)
    group, = world["pulse"]["summary"]["pnl_groups"]
    report = probe.check(after_close_fetcher(world), "tenant-dev")
    subtotal_codes = [code for code in report["failed"] if "pnl_group_" in code]
    if case == "block_known_only":
        assert group["covered_runtime_count"] == group["stale_runtime_count"] == members
        assert report["passed"], report
        # The witness must still reject a product serving this carried row as current.
        rid = _PAUSED_ROOT_ROWS[0][2]
        for entry in world["pulse"]["runtime_rows"] + world["pulse"]["rankings"]:
            if entry["runtime_id"] == rid:
                entry["performance_context"] = {
                    **entry["performance_context"], "source_status": "available", "valuation_status": "current"}
        report = probe.check(after_close_fetcher(world), "tenant-dev")
        assert {"row_stale_claimed_current", "inline_stale_claimed_current"} <= set(report["failed"]), report
        return
    assert bool(subtotal_codes) is (group["covered_runtime_count"] != members), report
    if members == 3:
        assert report["passed"], report


@pytest.mark.parametrize("collected,last_event,latest,accepted", [
    ("23:36:19", "23:36:21", None, False), ("23:36:20", "23:36:21", None, True),
    (None, "23:36:21", None, True), (None, "23:36:19", None, False),
    ("23:36:19", "23:36:19", "23:36:20", True), ("23:36:19", "23:36:19", "23:36:19", False),
])
def test_fresh_recovery_bounds_valuation_time_by_the_report_carrying_it(collected, last_event, latest, accepted):
    raw = lineage_ledger_fixture()
    del raw["collected_at"]
    for key, time in (("collected_at", collected), ("last_event_at", last_event),
                      ("_binding_latest_event_at", latest)):
        if time is not None:
            raw[key] = f"2026-12-03T{time}Z"
    assert (ledger_pnl_facts(raw, "binding_3").get("pnl") is not None) is accepted


@pytest.mark.parametrize("observed", ["05:29:20", "05:29:50"])
@pytest.mark.parametrize("beat", ["05:29:19", "05:29:20", "05:29:49", "05:29:50", "05:30:00"])
def test_witness_proves_a_book_whose_heartbeat_the_owner_received_late(observed, beat, tmp_path, monkeypatch):
    """The product's own projection and list read, in every delivery order; no output edited."""
    from services.control_plane.bff.tests import test_bff_pm12_persona_league as league

    store = league._ClosePauseStore()
    league._close_projected_events(
        f"2026-12-29T{beat}Z", league._close_later_valuation(f"2026-12-29T{observed}Z"),
        read=league._close_listed(tmp_path, monkeypatch))(store)
    raw = store.summaries["rt-close-a"]
    assert raw["collected_at"] == raw["last_event_at"] == f"2026-12-29T{beat}Z"
    assert raw["_binding_latest_event_at"] == f"2026-12-29T{max(observed, beat)}Z"
    assert _proven_flat_paper_book(raw, "rb-close-a", binding=store.runtime_bindings[0]) is not None


@pytest.mark.parametrize("projection", ["pulse_row", "telemetry_row", "inline"])
def test_formal_witness_checks_every_served_last_fill_time(projection):
    world = _build_bff_pulse_world(*paused_three_row_world())
    entry = world["pulse"]["rankings" if projection == "inline" else "runtime_rows"][1]
    fill = copy.deepcopy(world["raw"][_PAUSED_ROOT_ROWS[1][2]]["last_fill"])
    target = entry
    if projection == "telemetry_row":
        target = entry["telemetry_summary"] = {**entry["telemetry_summary"]}
    target["last_fill"] = fill
    assert probe.check(after_close_fetcher(world), "tenant-dev")["passed"]
    target["last_fill"] = {**fill, "at": "2026-12-08T00:00:00Z"}
    report = probe.check(after_close_fetcher(world), "tenant-dev")
    assert not report["passed"] and "row_last_fill_mismatch" in report["failed"], report


def _single_paused_qinghe_world(amount):
    """One proven paused book whose PnL is exactly `amount`, with a served card and total."""
    pid, name, rid, bid, pred, sym, _, _, _, start, end, fill_at, book_at, fills, scalar = _PAUSED_ROOT_ROWS[1]
    world = _build_bff_pulse_world(
        [{"id": pid, "name": name, "tenant_id": "tenant-dev"}],
        [paused_flat_paper_binding(pid, rid, bid)],
        {rid: paused_flat_paper_raw(rid, bid, pred, sym, amount, amount, 0, start, end,
                                    fill_at, book_at, fills, include_scalar=scalar)},
    )
    world["pulse"]["summary"]["total_pnl"] = amount
    world["pulse"]["cards"] = [{"card_id": "pnl", "value": amount, "details": {}}]
    return world


_SERVED_AMOUNTS = {
    "row_metric": lambda w: (w["pulse"]["runtime_rows"][0]["telemetry_summary"]["metrics"], "pnl"),
    "inline": lambda w: (w["pulse"]["rankings"][0], "pnl"),
    "pulse_group": lambda w: (w["pulse"]["summary"]["pnl_groups"][0], "value"),
    "rankings_group": lambda w: (w["rankings"]["summary"]["pnl_groups"][0], "value"),
    "total": lambda w: (w["pulse"]["summary"], "total_pnl"),
    "card": lambda w: (w["pulse"]["cards"][0], "value"),
}


@pytest.mark.parametrize("flag", [False, True])
@pytest.mark.parametrize("surface", sorted(_SERVED_AMOUNTS))
def test_formal_witness_rejects_boolean_served_as_an_amount(surface, flag):
    world = _single_paused_qinghe_world(int(flag))
    assert probe.check(after_close_fetcher(world), "tenant-dev")["passed"]
    record, field = _SERVED_AMOUNTS[surface](world)
    record[field] = flag
    assert not probe.check(after_close_fetcher(world), "tenant-dev")["passed"]


def test_amount_comparison_refuses_booleans_and_keeps_numeric_zero():
    assert probe.same(0, 0.0) and probe.same(0.0, 0, carried=True)
    for flag in (False, True):
        assert not probe.same(flag, int(flag)) and not probe.same(int(flag), flag)
        assert not probe.same(flag, flag)


@pytest.mark.parametrize("location", ["entry", "performance_context", "telemetry_summary"])
@pytest.mark.parametrize("projection", ["runtime_rows", "rankings"])
def test_formal_witness_rejects_carry_claim_on_unproven_member(projection, location):
    people, bindings, raws = paused_three_row_world()
    raws[_PAUSED_ROOT_ROWS[0][2]]["ledger_book"]["refusal"] = {"code": "book_unsaved"}
    world = _build_bff_pulse_world(people, bindings, raws)
    assert probe.check(after_close_fetcher(world), "tenant-dev")["passed"]
    entry = next(r for r in world["pulse"][projection] if r["runtime_id"] == _PAUSED_ROOT_ROWS[0][2])
    if location == "entry":
        target = entry
    else:
        target = entry[location] = copy.deepcopy(entry.get(location) or {})
    target["pnl_carry_basis"] = "flat_ledger_book_market_input_paused"
    report = probe.check(after_close_fetcher(world), "tenant-dev")
    assert not report["passed"] and "carried_row_membership_mismatch" in report["failed"], report


def test_formal_witness_rejects_boolean_inline_rank_value_for_a_fresh_zero():
    pid, name, rid, bid, pred, sym, _, _, _, start, end, fill_at, book_at, fills, _ = _PAUSED_ROOT_ROWS[1]
    world = _build_bff_pulse_world(
        [{"id": pid, "name": name, "tenant_id": "tenant-dev"}],
        [paused_flat_paper_binding(pid, rid, bid, status="active", reason=None)],
        {rid: paused_flat_paper_raw(rid, bid, pred, sym, 0, 0, 0, start, end, fill_at, book_at, fills,
                                    include_scalar=True, stale=False)},
    )
    inline, = world["pulse"]["rankings"]
    assert inline["ranking_eligible"] is True and inline["rank"] == 1
    assert probe.check(after_close_fetcher(world), "tenant-dev")["passed"]
    for field, flag in (("rank", True), ("ranking_metric_value", False)):
        original = inline[field]
        inline[field] = flag
        report = probe.check(after_close_fetcher(world), "tenant-dev")
        assert "inline_ranking_mismatch" in report["failed"], report
        inline[field] = original
