"""Pulse freshness through composed HTTP routes and the unmodified release probe.

The 170-persona/3-runtime fixture is the #8058 fixture. Telemetry adds the
recorded ledger, interval, unknown and zero-value shapes used by the probe.
"""
from __future__ import annotations

from collections import Counter
import copy
from importlib.machinery import SourceFileLoader
import importlib.util
import json
import os
from pathlib import Path
import statistics
import time
from urllib.parse import urlsplit

import pytest

from services.control_plane.bff.core import owner_reads as reads
from services.control_plane.bff.management_read_models import service as management
from services.control_plane.bff.personas import service as ps
from services.control_plane.bff.tests.test_cockpit_fanout_cpu import (
    hosted_client, stable, ROUTES,
)
from services.control_plane.bff.tests.test_pm12_request_scoped_reads import _make_auth_header

PULSE, RANKINGS = ROUTES[-2:]
AT = "2026-11-22T12:00:00Z"
NEXT = "2026-11-22T12:00:15Z"
START = "2026-11-01T00:00:00Z"
AUTH = {"Authorization": _make_auth_header()}


@pytest.fixture
def pulse_client(hosted_client, monkeypatch):
    client, server = hosted_client
    for cache in (reads.cockpit_snapshots, ps._pm12_league_snapshots, ps._persona_fleet_snapshots):
        monkeypatch.setattr(cache, "clock", lambda: 1000.0)
    for i, raw in enumerate(server.dataset["telemetry_summaries"]):
        raw.update(
            binding_id=server.dataset["runtime_bindings"][i]["runtime_binding_id"],
            last_event_at=AT, collected_at=AT, pnl_at=AT if i != 1 else None,
            pnl=-168.085 if i == 0 else None if i == 1 else 25.5,
            drawdown=0 if i != 1 else None, drawdown_at=AT,
            sharpe_ratio=None, avg_slippage_bps=0, pnl_currency=None,
            pnl_period_start_at=START, pnl_definition="net_ledger_pnl", window="1h",
            ledger_fill_count=0 if i == 1 else i + 1,
            positions=[{"symbol": "2330.TW", "quantity": 1000, "currency": "TWD"}],
            last_fill={"symbol": "2330.TW", "currency": "TWD", "at": AT},
            fill_rate=0.0 if i == 1 else 0.5,
            fill_rate_details={"status": "known", "numerator": 0 if i == 1 else 226,
                "denominator": 452, "unit": "shares", "basis": "filled_quantity_over_submitted_quantity",
                "window": {"start_at": START, "end_exclusive_at": AT}},
            staleness={"is_stale": False, "age_seconds": 0, "threshold_seconds": 60},
        )
    yield client, server


def get(client, route):
    response = client.get(route, headers=AUTH)
    assert response.status_code == 200, response.text
    return response.json()


def heartbeat(server):
    raw = server.dataset["telemetry_summaries"][0]
    raw.update(last_event_at=NEXT, collected_at=NEXT, pnl_at=NEXT, pnl=42.0,
               drawdown=0.25, drawdown_at=NEXT, ledger_fill_count=4,
               avg_slippage_bps=2.5, sharpe_ratio=1.2, sharpe_ratio_at=NEXT)
    raw["last_fill"]["at"] = NEXT
    raw["fill_rate_details"].update(numerator=339)
    raw["fill_rate_details"]["window"]["end_exclusive_at"] = NEXT
    raw["fill_rate"] = 0.75
    raw["staleness"].update(age_seconds=5)
    return raw


@pytest.mark.parametrize("route", [PULSE, RANKINGS])
def test_heartbeat_inside_reuse_window_refreshes_every_derived_field(pulse_client, monkeypatch, route):
    client, server = pulse_client
    # Prewarm the ordinary cockpit telemetry source too: pulse must bypass it.
    get(client, ROUTES[0])
    before = get(client, route)
    heartbeat(server)
    after = get(client, route)
    assert stable(before) != stable(after)
    if route == PULSE:
        row = next(r for r in after["data"]["runtime_rows"] if r["runtime_id"] == "rt-active-000")
        assert row["telemetry_summary"]["metrics"] == {
            "pnl": 42.0, "drawdown": 0.25, "sharpe_ratio": 1.2,
            "avg_slippage_bps": 2.5, "total_trades": 4, "fill_rate": 0.75,
        }
        ctx = row["performance_context"]
        assert ctx["latest_report_at"] == ctx["pnl_at"] == ctx["last_fill_at"] == NEXT
        assert ctx["staleness"]["age_seconds"] == 5
    else:
        for block in after["data"]["items"]:
            item = next(i for i in block["items"] if i["runtime_id"] == "rt-active-000")
            assert item["ranking_metric_value"] == {
                "pnl": 42.0, "drawdown": 0.25, "sharpe_ratio": 1.2, "fill_rate": 0.75,
            }[block["metric"]]
    # Recompute from the same owners with all cross-request reuse disabled.
    # This compares health, cards, coverage, ranking groups and metadata too.
    monkeypatch.setattr(reads, "reusable_read_snapshot", lambda key, compute: compute())
    assert stable(after) == stable(get(client, route))


@pytest.mark.parametrize("route", [PULSE, RANKINGS])
def test_unchanged_telemetry_reuses_only_nontelemetry_sources(pulse_client, monkeypatch, route):
    client, server = pulse_client
    projections = Counter()
    for name in ("_pulse_operator_scope", "_pulse_latest_outcome"):
        original = getattr(management, name)
        def counted(*a, _fn=original, _name=name, **kw):
            projections[_name] += 1
            return _fn(*a, **kw)
        monkeypatch.setattr(management, name, counted)
    first = get(client, route)
    calls = Counter(server.snapshot_counts())
    ledger = server.ledger.calls
    roster_projections = projections["_pulse_operator_scope"]
    for _ in range(3):
        assert stable(get(client, route)) == stable(first)
    delta = Counter(server.snapshot_counts()) - calls
    # Exactly one fresh telemetry HTTP read/request, zero other owner/store
    # reads or shared roster projections. The seven-route invariant is separate.
    assert delta == {"telemetry_summaries_collection": 3}
    assert server.ledger.calls == ledger
    assert projections["_pulse_operator_scope"] == roster_projections == 1
    # Full pulse reuses the three prefetched outcomes. Rankings construct
    # three in-memory not-requested placeholders/request without owner reads.
    assert projections["_pulse_latest_outcome"] == (3 if route == PULSE else 12)


def test_telemetry_owner_failure_cannot_serve_a_healthy_old_snapshot(pulse_client, monkeypatch):
    client, server = pulse_client
    get(client, PULSE)
    get(client, RANKINGS)
    original = reads.http_request_json
    def unavailable(url, **kwargs):
        if "/api/telemetry/" in url:
            raise OSError("telemetry owner unavailable")
        return original(url, **kwargs)
    monkeypatch.setattr(reads, "http_request_json", unavailable)
    pulse = get(client, PULSE)
    assert pulse["data"]["summary"]["telemetry_coverage_count"] == 0
    assert pulse["meta"]["surfaces"]["telemetry_summary"]["status"] == "unavailable"
    assert all(not b["items"] for b in get(client, RANKINGS)["data"]["items"])
    monkeypatch.setattr(reads, "http_request_json", original)
    assert get(client, PULSE)["data"]["summary"]["telemetry_coverage_count"] == 3


@pytest.mark.parametrize("return_basis", [False, True])
def test_release_probe_replays_heartbeat_between_pulse_and_owner_read(pulse_client, return_basis):
    client, server = pulse_client
    if return_basis:
        for raw in server.dataset["telemetry_summaries"]:
            if raw.get("pnl") is not None:
                raw.update(initial_cash=100000, pnl_definition="fill_cash_ledger_mark_to_market")
    path = Path(__file__).resolve().parents[4] / "acceptance/probes/trading-pulse-operator"
    spec = importlib.util.spec_from_loader("fresh_pulse_probe", SourceFileLoader("fresh_pulse_probe", str(path)))
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    pulse_calls = 0
    def fetch(path):
        nonlocal pulse_calls
        parsed = urlsplit(path)
        if parsed.path == PULSE:
            pulse_calls += 1
            result = get(client, path)
            if pulse_calls == 1:
                # A heartbeat alone changes the owner stamp, without a fill.
                # Land strictly after the DTO, before the first raw read.
                server.dataset["telemetry_summaries"][0].update(
                    last_event_at=NEXT, collected_at=NEXT)
            return result
        if parsed.path.endswith("/rankings"):
            return get(client, path)
        # Independent owner world: never derive expectations from pulse DTOs.
        if parsed.path == "/api/v1/personas":
            return {"data": copy.deepcopy(server.dataset["personas"])}
        if parsed.path == "/api/v1/runtime-bindings":
            return {"data": copy.deepcopy(server.dataset["runtime_bindings"])}
        if parsed.path.startswith("/api/v1/telemetry/"):
            rid = parsed.path.split("/")[-2]
            return {"data": copy.deepcopy(next(r for r in server.dataset["telemetry_summaries"] if r["runtime_id"] == rid))}
        if parsed.path == "/bff/management/trade-journeys":
            return {"data": {"items": []}}  # fixture has no journey projection
        raise AssertionError(path)
    report = probe.check(fetch, "tenant-dev")
    assert report == {"passed": True, "failed": [], "runtime_count": 3, "persona_count": 3}, report
    assert pulse_calls == 2


def test_local_sequential_pulse_measurements(pulse_client):
    client, server = pulse_client
    output = {}
    for route in (PULSE, RANKINGS):
        samples = []
        for _ in range(30):
            start = time.perf_counter()
            get(client, route)
            samples.append(time.perf_counter() - start)
        output[route] = {"count": len(samples), "median_seconds": statistics.median(samples),
                         "maximum_seconds": max(samples)}
    output["retained_cache"] = {"entries": len(reads.cockpit_snapshots.entries),
                                "accounted_bytes": reads.cockpit_snapshots.bytes}
    target = os.getenv("PULSE_LOCAL_MEASUREMENTS")
    if target:
        Path(target).write_text(json.dumps(output, indent=2))


@pytest.mark.parametrize("third_currency", ["TWD", "USD"])
def test_return_ranking_fraction_preserves_currency_cohorts_and_cash_summary(pulse_client, third_currency):
    client, server = pulse_client
    for i in (0, 2):
        raw = server.dataset["telemetry_summaries"][i]
        raw.update(initial_cash=100000, pnl_definition="fill_cash_ledger_mark_to_market")
        if i == 2:
            raw.update(pnl_period_start_at="2026-11-02T00:00:00Z", pnl_at=NEXT)
            raw["positions"][0]["currency"] = third_currency
            raw["last_fill"]["currency"] = third_currency
    before = Counter(server.snapshot_counts())
    pulse = get(client, PULSE)["data"]
    ranks = get(client, RANKINGS)["data"]
    pnl_block = next(b for b in ranks["items"] if b["metric"] == "pnl")
    assert len(pnl_block["items"]) == 2
    for item in pnl_block["items"]:
        raw = next(r for r in server.dataset["telemetry_summaries"] if r["runtime_id"] == item["runtime_id"])
        assert item["ranking_metric_value"] == pytest.approx(raw["pnl"] / raw["initial_cash"])
        assert item["ranking_unit"] == "fraction"
        assert item["comparison_scope"] == {
            "stage": "paper", "unit": "fraction", "currency": raw["positions"][0]["currency"],
            "definition": "fill_cash_ledger_mark_to_market",
            "basis": "return_on_capital", "period": {"basis": "return_on_capital"}}
    assert sorted(i["rank"] for i in pnl_block["items"]) == ([1, 2] if third_currency == "TWD" else [1, 1])
    groups = pulse["summary"]["pnl_groups"]
    # One Taipei valuation day: TWD books sum despite different windows; USD stays apart.
    expected = [-142.585] if third_currency == "TWD" else [-168.085, 25.5]
    assert sorted(g["value"] for g in groups) == pytest.approx(expected)
    assert sorted(g["currency"] for g in groups) == sorted({"TWD", third_currency})
    # The existing routes still read the telemetry collection once per request.
    assert (Counter(server.snapshot_counts()) - before)["telemetry_summaries_collection"] == 2
