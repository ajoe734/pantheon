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


def _marked_observation(
    runtime_id: str,
    *,
    binding_id: str,
    pnl: float,
    as_of: str,
    event_id: str,
    mark_refs: List[Dict[str, Any]],
    period_start_at: str = "2026-11-10T07:01:46Z",
    fill_count: int = 2,
    currency: str = "TWD",
) -> Dict[str, Any]:
    initial_cash = 100000.0
    return {
        "schema_version": "quarter_equity.v1",
        "status": "known",
        "reason": None,
        "as_of": as_of,
        "pnl": pnl,
        "equity": initial_cash + pnl,
        "initial_cash": initial_cash,
        "period_start_at": period_start_at,
        "currency": currency,
        "fill_count": fill_count,
        "valuation_method": "fill_cash_ledger_mark_to_market",
        "mark_refs": mark_refs,
        "runtime_id": runtime_id,
        "binding_id": binding_id,
        "event_id": event_id,
    }


def _provenance_pair(
    runtime_id: str,
    binding_id: str,
    pnl: float,
    symbol: str,
    price: float,
    *,
    as_of: str = "2026-12-03T00:00:00Z",
) -> tuple[Dict[str, Any], Dict[str, Any]]:
    restart_mark = {
        "symbol": symbol,
        "price": price,
        "as_of": as_of,
        "source_ref": f"source-ingest://snapshots/mss-{runtime_id}-restart",
        "observed_at": "2026-12-03T12:21:52Z",
        "lineage": {
            "connector_ids": ["twse-rest"],
            "content_refs": ["content-restart"],
            "ingest_run_ids": ["run-restart"],
            "source_ids": ["twse"],
            "collector_close": False,
        },
    }
    settlement_mark = {
        "symbol": symbol,
        "price": price,
        "as_of": as_of,
        "source_ref": f"source-ingest://snapshots/mss-{runtime_id}-close",
        "observed_at": "2026-12-03T23:35:25Z",
        "lineage": {
            "connector_ids": ["twse-collector"],
            "content_refs": ["content-close"],
            "ingest_run_ids": ["run-close"],
            "source_ids": ["twse-close"],
            "collector_close": True,
        },
    }
    restart = _marked_observation(
        runtime_id, binding_id=binding_id, pnl=pnl, as_of=as_of,
        event_id=f"evt-{runtime_id}-restart", mark_refs=[restart_mark],
    )
    settlement = _marked_observation(
        runtime_id, binding_id=binding_id, pnl=pnl, as_of=as_of,
        event_id=f"evt-{runtime_id}-settlement", mark_refs=[settlement_mark],
    )
    return restart, settlement


def _league_items_by_id(client) -> Dict[str, Dict[str, Any]]:
    response = client.get("/bff/management/persona-league/rankings", headers=HEADERS)
    assert response.status_code == 200, response.text
    block = next(b for b in response.json()["data"]["items"] if b["criteria"] == "overall")
    return {item["persona_id"]: item for item in block["items"]}


def test_equal_valuation_with_different_mark_provenance_ranks_like_league(monkeypatch, tmp_path):
    # Hosted 2026-12-04 01:45Z shape: restart (12:32Z) and settlement (23:35Z)
    # both value 2026-12-03T00:00:00Z identically with different mark_refs provenance.
    inception = "2026-11-10T07:01:46Z"
    hy_restart, hy_settlement = _provenance_pair("gap-runtime-0", "rb-d2ad01c5", 16957.41, "2330.TW", 1050.0)
    hy_latest_mark = {
        "symbol": "2330.TW", "price": 1045.0, "as_of": "2026-12-03T23:36:20Z",
        "source_ref": "source-ingest://snapshots/mss-hy-latest", "observed_at": "2026-12-03T23:36:20Z",
    }
    hy_latest = _marked_observation(
        "gap-runtime-0", binding_id="rb-d2ad01c5", pnl=16455.28,
        as_of="2026-12-03T23:36:20Z", event_id="evt-hy-latest", mark_refs=[hy_latest_mark],
    )
    qh_restart, qh_settlement = _provenance_pair("gap-runtime-1", "rb-4da67abc", 2564.09, "2317.TW", 200.0)
    cc_restart, cc_settlement = _provenance_pair("gap-runtime-2", "rb-8d0d3156", -184.95, "2454.TW", 1300.0)

    def summary(binding_id, pnl, pnl_at, obs):
        return {
            "collected_at": "2026-12-04T01:45:00Z", "binding_id": binding_id,
            "drawdown": None, "fill_rate": None, "pnl_currency": "TWD",
            "pnl": pnl, "initial_cash": 100000.0, "pnl_period_start_at": inception,
            "pnl_at": pnl_at, "quarter_equity_observations": obs,
        }

    records = [
        ("衡岳", summary("rb-d2ad01c5", 16455.28, "2026-12-03T23:36:20Z", [hy_restart, hy_settlement, hy_latest])),
        ("青禾", summary("rb-4da67abc", 2564.09, "2026-12-03T00:00:00Z", [qh_restart, qh_settlement])),
        ("澄川", summary("rb-8d0d3156", -184.95, "2026-12-03T00:00:00Z", [cc_restart, cc_settlement])),
    ]
    with _client(monkeypatch, tmp_path, records) as client:
        data = _quarterly(client)
        league = _league_items_by_id(client)

    items = {item["persona_id"]: item for item in data["items"]}
    assert [item["persona_id"] for item in data["items"]] == ["衡岳", "青禾", "澄川"]
    assert {name: items[name]["rank"] for name in items} == {"衡岳": 1, "青禾": 2, "澄川": 3}
    assert {name: league[name]["rank"] for name in items} == {"衡岳": 1, "青禾": 2, "澄川": 3}
    assert data["summary"]["ranked_count"] == 3 and data["summary"]["top_persona_id"] == "衡岳"
    for name in ("衡岳", "青禾", "澄川"):
        assert items[name]["eligible"] is True and not items[name]["exclusion_codes"]
        assert items[name]["return_on_capital"] == pytest.approx(league[name]["return_on_capital"])
    assert items["衡岳"]["return_on_capital"] == pytest.approx(0.1645528)
    assert items["衡岳"]["metrics"]["drawdown"] == pytest.approx((116957.41 - 116455.28) / 116957.41)
    assert items["衡岳"]["metrics"]["telemetry_coverage_count"] == 2
    assert items["青禾"]["metrics"]["telemetry_coverage_count"] == 1
    assert items["澄川"]["metrics"]["telemetry_coverage_count"] == 1

    # Quarter evidence keeps every distinct mark source_ref of the merged samples.
    hy_ev_refs = items["衡岳"]["metrics"]["telemetry_evidence_refs"]
    merged_boundary_ev = next(
        ref for ref in hy_ev_refs
        if ref["source_type"] == "quarter_equity" and ref["observed_at"] == "2026-12-03T00:00:00Z"
    )
    expected_merged_refs = [
        "source-ingest://snapshots/mss-gap-runtime-0-close",
        "source-ingest://snapshots/mss-gap-runtime-0-restart",
    ]
    assert merged_boundary_ev["mark_source_refs"] == expected_merged_refs
    assert set(expected_merged_refs) <= set(items["衡岳"]["evidence_ref_ids"])
    assert "source-ingest://snapshots/mss-hy-latest" in items["衡岳"]["evidence_ref_ids"]


def test_equal_valuation_arrival_order_is_deterministic_for_result_and_evidence(monkeypatch, tmp_path):
    restart, settlement = _provenance_pair("gap-runtime-0", "rb-d2ad01c5", 16957.41, "2330.TW", 1050.0)
    # Add a second symbol in reversed order inside mark_refs to confirm set-based mark equality.
    extra_a = {"symbol": "2317.TW", "price": 200.0, "as_of": "2026-12-03T00:00:00Z",
               "source_ref": "source-ingest://snapshots/mss-extra-2", "observed_at": "2026-12-03T12:21:52Z"}
    extra_b = {"symbol": "2317.TW", "price": 200.0, "as_of": "2026-12-03T00:00:00+00:00",
               "source_ref": "source-ingest://snapshots/mss-extra-1", "observed_at": "2026-12-03T23:35:25Z"}
    restart = {**restart, "mark_refs": [restart["mark_refs"][0], extra_a]}
    settlement = {**settlement, "mark_refs": [extra_b, settlement["mark_refs"][0]]}

    def run_order(obs_list):
        rec = {
            "collected_at": "2026-12-04T01:45:00Z", "binding_id": "rb-d2ad01c5",
            "drawdown": None, "fill_rate": None, "pnl_currency": "TWD",
            "pnl": 16957.41, "initial_cash": 100000.0,
            "pnl_period_start_at": "2026-11-10T07:01:46Z",
            "pnl_at": "2026-12-03T00:00:00Z",
            "quarter_equity_observations": obs_list,
        }
        with _client(monkeypatch, tmp_path, [("衡岳", rec)]) as client:
            return _quarterly(client)["items"][0]

    forward = run_order([restart, settlement])
    reverse = run_order([settlement, restart])
    assert forward["rank"] == reverse["rank"] == 1
    assert forward["return_on_capital"] == reverse["return_on_capital"] == pytest.approx(0.1695741)
    assert forward["metrics"]["pnl_sources"] == reverse["metrics"]["pnl_sources"]
    assert forward["metrics"]["pnl_sources"][0]["event_id"] == "evt-gap-runtime-0-settlement"
    assert forward["metrics"]["telemetry_evidence_refs"] == reverse["metrics"]["telemetry_evidence_refs"]
    assert forward["evidence_refs"] == reverse["evidence_refs"]
    assert forward["evidence_ref_ids"] == reverse["evidence_ref_ids"]
    assert forward["ranking_snapshot_id"] == reverse["ranking_snapshot_id"]
    expected_sources = {
        "source-ingest://snapshots/mss-gap-runtime-0-close",
        "source-ingest://snapshots/mss-gap-runtime-0-restart",
        "source-ingest://snapshots/mss-extra-1",
        "source-ingest://snapshots/mss-extra-2",
    }
    assert expected_sources <= set(forward["evidence_ref_ids"])


@pytest.mark.parametrize("mutation", [
    "mark_price",
    "mark_symbol",
    "mark_as_of",
    "fill_count",
    "binding_id",
])
def test_conflicting_mark_or_valuation_field_still_fails_closed_as_ambiguous(monkeypatch, tmp_path, mutation):
    restart, settlement = _provenance_pair("gap-runtime-0", "rb-d2ad01c5", 16957.41, "2330.TW", 1050.0)
    mutated_mark = dict(settlement["mark_refs"][0])
    mutated = {**settlement, "mark_refs": [mutated_mark]}
    extra_rec: Dict[str, Any] = {}
    if mutation == "mark_price":
        mutated_mark["price"] = 1051.0
    elif mutation == "mark_symbol":
        mutated_mark["symbol"] = "2317.TW"
    elif mutation == "mark_as_of":
        mutated_mark["as_of"] = "2026-12-02T00:00:00Z"
    elif mutation == "fill_count":
        mutated["fill_count"] = restart["fill_count"] + 1
    elif mutation == "binding_id":
        mutated["binding_id"] = "rb-prev-lineage"
        extra_rec["paper_account_lineage_binding_ids"] = ["rb-prev-lineage", "rb-d2ad01c5"]

    rec = {
        "collected_at": "2026-12-04T01:45:00Z", "binding_id": "rb-d2ad01c5",
        "drawdown": None, "fill_rate": None, "pnl_currency": "TWD",
        "pnl": 16957.41, "initial_cash": 100000.0,
        "pnl_period_start_at": "2026-11-10T07:01:46Z",
        "pnl_at": "2026-12-03T00:00:00Z",
        "quarter_equity_observations": [restart, mutated],
        **extra_rec,
    }
    with _client(monkeypatch, tmp_path, [("衡岳", rec)]) as client:
        data = _quarterly(client)
    item = data["items"][0]
    assert item["rank"] is None and item["eligible"] is False
    assert "unknown_pnl_return" in item["exclusion_codes"]
    assert "unknown_quarter_drawdown" in item["exclusion_codes"]
    assert "ambiguous_quarter_observation" in item["metrics"]["pnl_return_reason"]
    assert "ambiguous_quarter_observation" in item["metrics"]["drawdown_reason"]
    assert item["metrics"].get("pnl_return_basis") != "latest_ledger_valuation"
    assert data["summary"]["ranked_count"] == 0
