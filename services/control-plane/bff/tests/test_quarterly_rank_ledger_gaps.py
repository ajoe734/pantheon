"""BFF-QUARTERLY-RANK-LEDGER-GAPS-20261203: quarterly ranking from a valued ledger."""
from __future__ import annotations

from typing import Any, Dict, List

import pytest

from services.control_plane.bff.personas import service as personas_service
from test_bff_pm12_persona_league import (
    HEADERS, _Pm12LeagueTestStore, _fresh_client, _quarter_test_observation,
)

START = "2026-10-01T00:00:00Z"
QUARTER = "2026-Q4"
# Hosted 2026-12-03 15:07Z ledger pnl on 100000 TWD.
HOSTED = [("衡岳", 16957.41), ("青禾", 2564.09), ("澄川", -184.95)]


def _record(index: int, pnl: float, *, extra_obs: List[Dict[str, Any]] | None = None, **overrides) -> Dict[str, Any]:
    runtime_id = f"gap-runtime-{index}"
    base = {"pnl": pnl, "initial_cash": 100000.0, "pnl_period_start_at": START,
            "pnl_at": "2026-12-03T00:00:00Z"}
    known = _quarter_test_observation(runtime_id, base)
    known["binding_id"] = "gap-binding"
    invalid = {"schema_version": "quarter_equity.v1", "status": "unknown", "reason": "invalid_ledger",
               "as_of": "2026-12-03T05:00:00Z", "runtime_id": runtime_id, "binding_id": "gap-binding",
               "event_id": f"invalid-{index}"}
    return {"runtime_id": runtime_id, "collected_at": "2026-12-03T15:07:00Z", "binding_id": "gap-binding",
            "drawdown": None, "fill_rate": None, "pnl_currency": "TWD",
            **base, "quarter_equity_observations": [known, invalid, *(extra_obs or [])], **overrides}


def _client(monkeypatch, tmp_path, records: List[tuple]):
    rows, summaries = [], {}
    for index, (name, summary) in enumerate(records):
        multi = isinstance(summary, list)
        runtime_ids = [f"gap-runtime-{index}-{k}" for k in range(len(summary))] if multi else [f"gap-runtime-{index}"]
        runtime_id = runtime_ids[0]
        rows.append({
            "id": name, "persona_id": name, "name": name, "state": "paper_running", "stage": "paper_running",
            "risk": "low", "runtime_resolution": "active", "session_resolution": "active",
            "runtime_ids": runtime_ids, "capital_scope": "paper_ledger",
            "session_summary": {"active": 1}, "evaluation_summary": {"completed": 0},
            "capability_summary": {"has_snapshot": False}, "memory_summary": {"total": 0},
            "routed_strategy_count": 1,
        })
        for rid, part in zip(runtime_ids, summary if multi else [summary]):
            summaries[rid] = dict(part, runtime_id=rid)
            for obs in summaries[rid].get("quarter_equity_observations", []):
                obs["runtime_id"] = rid
    store = _Pm12LeagueTestStore(fallback=False)
    store.get_telemetry_summary = lambda runtime_id: summaries.get(runtime_id)
    monkeypatch.setattr(personas_service, "_pm12_persona_league_rows", lambda **kwargs: rows)
    return _fresh_client(str(tmp_path), store=store)


def _quarterly(client):
    response = client.get("/bff/management/quarterly-ranking", headers=HEADERS,
                          params={"quarter": QUARTER, "page_size": 20})
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _league_ranks(client) -> Dict[str, Any]:
    response = client.get("/bff/management/persona-league/rankings", headers=HEADERS)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    block = next(b for b in data["items"] if b["criteria"] == "overall")
    items = block["items"]
    return {item["persona_id"]: item["rank"] for item in items}


def test_hosted_shape_ranks_three_trading_personas_like_the_league(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path, [(n, _record(i, p)) for i, (n, p) in enumerate(HOSTED)]) as client:
        data = _quarterly(client)
        items = {item["persona_id"]: item for item in data["items"]}
        assert [item["persona_id"] for item in data["items"]] == ["衡岳", "青禾", "澄川"]
        assert {n: items[n]["rank"] for n in items} == {"衡岳": 1, "青禾": 2, "澄川": 3}
        assert all(item["eligible"] is True and not item["exclusion_codes"] for item in items.values())
        for item in items.values():
            assert "unknown_fill_rate" in item["row_reason_codes"]
            detail = next(d for d in item["row_reason_details"] if d["code"] == "unknown_fill_rate")
            assert detail["numbers"]["reason"] == "no_submitted_orders"
            gaps = item["metrics"]["temporal_observation_coverage"]["valuation_gaps"]
            assert [(g["reason"], g["as_of"]) for g in gaps] == [("invalid_ledger", "2026-12-03T05:00:00Z")]
            assert item["metrics"]["drawdown"] is not None  # built from the known sample, gap skipped
        assert items["衡岳"]["return_on_capital"] == pytest.approx(0.1695741)
        summary = data["summary"]
        assert summary["ranked_count"] == 3 and summary["top_persona_id"] == "衡岳"
        assert _league_ranks(client) == {n: items[n]["rank"] for n in items}


def test_summary_never_reports_rowcount_as_ranked(monkeypatch, tmp_path):
    records = [("a", _record(0, 10.0, initial_cash=0.0)), ("b", _record(1, 5.0, initial_cash=0.0))]
    for _, rec in records:
        rec["quarter_equity_observations"] = []
        rec["stage_marker"] = None
    with _client(monkeypatch, tmp_path, records) as client:
        data = _quarterly(client)
        assert all(item["rank"] is None for item in data["items"])
        assert data["summary"]["ranked_count"] == 0 and data["summary"]["top_persona_id"] is None


def test_known_samples_with_conflicting_boundary_value_still_exclude(monkeypatch, tmp_path):
    record = _record(0, 100.0)
    conflict = dict(record["quarter_equity_observations"][0])
    conflict.update(equity=conflict["equity"] + 50.0, pnl=conflict["pnl"] + 50.0, event_id="other")
    record["quarter_equity_observations"].append(conflict)
    with _client(monkeypatch, tmp_path, [("x", record)]) as client:
        item = _quarterly(client)["items"][0]
        assert item["rank"] is None and item["eligible"] is False
        assert "ambiguous_quarter_observation" in item["metrics"]["drawdown_reason"]


def test_no_series_ranks_from_ledger_with_unknown_drawdown(monkeypatch, tmp_path):
    records = []
    for i, (name, pnl) in enumerate(HOSTED):
        rec = _record(i, pnl)
        rec["quarter_equity_observations"] = [rec["quarter_equity_observations"][1]]  # gap only
        records.append((name, rec))
    with _client(monkeypatch, tmp_path, records) as client:
        data = _quarterly(client)
        assert [i["rank"] for i in data["items"]] == [1, 2, 3]
        for item in data["items"]:
            assert item["metrics"]["drawdown"] is None
            assert "missing_quarter_series" in item["row_reason_codes"]
            numbers = next(d for d in item["row_reason_details"] if d["code"] == "missing_quarter_series")["numbers"]
            assert numbers["return_basis"] == "latest_ledger_valuation"
        assert data["summary"]["ranked_count"] == 3


def _gap_only(pnl, **overrides):
    rec = _record(0, pnl, **overrides)
    rec["quarter_equity_observations"] = [rec["quarter_equity_observations"][1]]
    return rec


def test_multi_runtime_absent_series_matches_league(monkeypatch, tmp_path):
    parts = [_gap_only(100.0), _gap_only(900.0)]
    for part in parts:
        part["initial_cash"] = 1000.0
    single = _gap_only(200.0)
    single["initial_cash"] = 1000.0
    records = [("multi", parts), ("single", single)]
    with _client(monkeypatch, tmp_path, records) as client:
        q = _quarterly(client)
        items = {i["persona_id"]: i for i in q["items"]}
        league = _league_ranks(client)
    assert items["multi"]["rank"] == league["multi"] == 1
    assert items["single"]["rank"] == league["single"] == 2
    assert q["summary"]["ranked_count"] == 2 and q["summary"]["top_persona_id"] == "multi"


def test_multi_runtime_equivalent_offset_period_start_matches_league(monkeypatch, tmp_path):
    a = _gap_only(100.0); a["initial_cash"] = 1000.0
    b = _gap_only(900.0); b["initial_cash"] = 1000.0
    a["pnl_period_start_at"] = "2026-10-01T00:00:00Z"
    b["pnl_period_start_at"] = "2026-10-01T08:00:00+08:00"
    with _client(monkeypatch, tmp_path, [("multi", [a, b])]) as client:
        item = _quarterly(client)["items"][0]
        league = _league_ranks(client)
    assert item["rank"] == league["multi"] == 1


def test_multi_runtime_absent_series_incompatible_or_missing_fails_closed(monkeypatch, tmp_path):
    def build(second):
        a = _gap_only(100.0); a["initial_cash"] = 1000.0
        return [a, second] if second is not None else [a, {"runtime_id": "x"}]
    b = _gap_only(900.0); b["initial_cash"] = 1000.0; b["pnl_currency"] = "USD"
    for second in (b, None):
        records = [("multi", build(second))]
        with _client(monkeypatch, tmp_path, records) as client:
            item = _quarterly(client)["items"][0]
        assert item["rank"] is None


def test_multi_runtime_missing_or_invalid_period_start_fails_closed(monkeypatch, tmp_path):
    for bad in (None, "not-a-date"):
        parts = [_gap_only(100.0), _gap_only(900.0)]
        for part in parts:
            part["initial_cash"] = 1000.0
            part["pnl_period_start_at"] = bad
        single = _gap_only(200.0)
        single["initial_cash"] = 1000.0
        with _client(monkeypatch, tmp_path, [("multi", parts), ("single", single)]) as client:
            q = _quarterly(client)
            items = {i["persona_id"]: i for i in q["items"]}
            league = _league_ranks(client)
        assert items["multi"]["rank"] is None
        assert items["single"]["rank"] == 1
        assert league["single"] == 1 and league.get("multi") != 1


def _lineage_samples(runtime_id: str):
    def sample(at, pnl, binding):
        s = _quarter_test_observation(runtime_id, {"pnl": pnl, "initial_cash": 100000.0,
                                                   "pnl_period_start_at": START, "pnl_at": at})
        s["binding_id"] = binding
        s["event_id"] = f"{binding}-{at}"
        return s
    return [sample("2026-11-01T00:00:00Z", -1000.0, "bind-1"), sample("2026-11-20T00:00:00Z", 2000.0, "bind-1"),
            sample("2026-12-02T00:00:00Z", 3000.0, "bind-2")]


def test_two_binding_lineage_builds_one_series_and_one_drawdown():
    window = personas_service._pm12_quarter_window(QUARTER, "2026-12-03T15:00:00Z")
    record = {"runtime_id": "r", "binding_id": "bind-2", "paper_account_lineage_binding_ids": ["bind-1", "bind-2"],
              "quarter_equity_observations": _lineage_samples("r")}
    metrics = personas_service._pm12_quarter_metrics(["r"], [record], window)
    assert metrics["pnl_return_status"] == "known" and metrics["pnl"] == 3000.0
    assert metrics["drawdown"] == pytest.approx(0.01)
    assert metrics["telemetry_coverage_count"] == 3


def test_binding_outside_lineage_or_absent_lineage_fails_closed():
    window = personas_service._pm12_quarter_window(QUARTER, "2026-12-03T15:00:00Z")
    samples = _lineage_samples("r")
    outside = {"runtime_id": "r", "binding_id": "bind-2", "paper_account_lineage_binding_ids": ["bind-2"],
               "quarter_equity_observations": samples}
    absent = {"runtime_id": "r", "binding_id": "bind-2", "quarter_equity_observations": samples}
    for record in (outside, absent):
        metrics = personas_service._pm12_quarter_metrics(["r"], [record], window)
        assert metrics["pnl_return_status"] == "unknown"
        assert "quarter_observation_identity_mismatch" in metrics["drawdown_reason"]


def test_lineage_fill_rate_reads_facts_across_bindings():
    window = personas_service._pm12_quarter_window(QUARTER, "2026-12-03T15:00:00Z")

    def fact(binding, kind, order, **extra):
        return {"kind": kind, "runtime_id": "r", "binding_id": binding, "order_id": order,
                "event_id": f"e-{binding}-{order}-{kind}", "as_of": "2026-11-12T04:10:00Z",
                "quantity": 10.0, **extra}
    facts = [fact("bind-1", "submission", "o1"), fact("bind-1", "fill", "o1", fill_id="f1"),
             fact("bind-2", "submission", "o2")]
    record = {"runtime_id": "r", "binding_id": "bind-2", "paper_account_lineage_binding_ids": ["bind-1", "bind-2"],
              "quarter_equity_observations": _lineage_samples("r"), "order_execution_observations": facts}
    assert personas_service._pm12_quarter_metrics(["r"], [record], window)["fill_rate"] == 0.5
    stranger = {**record, "paper_account_lineage_binding_ids": ["bind-2"]}
    assert personas_service._pm12_quarter_metrics(["r"], [stranger], window)["fill_rate"] is None
