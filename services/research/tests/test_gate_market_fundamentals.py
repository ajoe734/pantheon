"""Offline fixtures for the fundamental observations shared by the pool and gate."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import gzip
import json
from pathlib import Path
import threading
from typing import Any
from unittest import mock

import pytest

from services.registry import candidate_pool as cp
from services.registry import factor_rule as fr
from services.registry.strategy_artifact import strategy_artifact_checksum, validate_strategy_artifact
from services.research.strategy_spec.conversion import build_card_strategy_artifact
from services.research import template_demand_search as tds
from services.research.alpha_replication import replication_controller as rc
from services.research.alpha_replication import revalidation_worker as rw
from services.research.alpha_replication.admission import (
    CardSpecAdmissionOwner,
    ReplicationAdmissionStore,
    card_fundamental_coverage_reason,
)
from services.research.alpha_replication.card_production_wiring import (
    GOVERNED_MARKET_DATASET_ID,
    build_gate_dataset_resolver,
)
from services.research.alpha_replication.controller_state import ControllerState, ControllerStateStore
from services.research.alpha_replication.queue import AlphaReplicationQueue
from services.research.alpha_replication.replication_controller import (
    ReplicationControllerConfig,
    run_controller_tick,
)
from services.research.alpha_replication.revalidation_worker import AlphaRevalidationWorker
from services.research.alpha_replication.test_revalidation_worker import (
    FakeAuthority,
    FakeGateResponse,
    _queue_payload,
    _registry_entry,
    _strategy_spec,
)
from services.research.vectorbt.adapter.vectorbt_adapter import (
    _measure_pit_history,
    run_replication_backtest_protocol,
)
from services.source_ingestion import candidate_pool_market_feed as feed
from services.source_ingestion import security_listing as listing
from services.source_ingestion.connectors.taiwan_official import normalize_industry_classification_rows


MONTHLY = "tw_monthly_revenue"
QUARTERLY = "tw_quarterly_statements"
STATEMENTS = "tw_financial_statement"
EVENT = "2026-03-31"
AVAILABLE = "2026-05-16T10:00:00Z"
INGEST = "2026-05-20T08:30:00Z"
REVISION = "provider_latest_revision_not_first_release"


_GOVERNED_SYMBOLS: dict[str, list[str]] = {}  # strategy_id -> governed list the fixture card was bound to

def _write(root, dataset, day, *rows):
    path = root / "normalized" / dataset / f"date={day}" / "run.jsonl.gz"
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as output:
        for row in rows:
            output.write(json.dumps(row) + "\n")
    return path


def _filing(dataset, symbol="2330.TWSE", event=EVENT, **fields):
    normalized = {
        "dataset": dataset, "symbol_canonical": symbol, "event_time": event,
        "available_time": AVAILABLE, "ingest_time": INGEST, "value_revision": REVISION,
        **fields,
    }
    return {"source_id": "filing", "metadata": {"normalized_row": normalized}}


@pytest.mark.parametrize("dataset, storage, field, other", [
    (MONTHLY, MONTHLY, "revenue", "yoy"),
    (QUARTERLY, STATEMENTS, "eps", "roe"),
])
def test_latest_filing_per_symbol_field_and_event(tmp_path, dataset, storage, field, other):
    # This timestamp sorts after INGEST as text, but represents an earlier instant.
    old = _filing(storage, ingest_time="2026-05-20T16:00:00+08:00",
                  available_time="2026-05-16T18:00:00+08:00", **{field: 1, other: 3})
    old["source_id"] = "prior"
    latest = _filing(storage, **{field: 2})
    rows = [latest, _filing(storage, event="2025-12-31", **{field: 4}),
            _filing(storage, symbol="2317.TWSE", **{field: 5})]
    prior_field = _filing(storage, ingest_time="2026-05-20T16:00:00+08:00",
                          available_time="2026-05-16T18:00:00+08:00", **{other: 3})
    prior_field["source_id"] = "prior"
    replacement = _write(tmp_path / "replacement", storage, "2026-05-20", *rows, prior_field)
    daily = tmp_path / "daily"
    _write(daily, storage, "2026-05-20", old, latest)
    _write(daily, storage, "2026-05-21", *rows, old)
    paths = feed._partitions(daily, dataset)
    assert len(paths) == 2
    observed = feed._read_observations(paths, dataset)
    assert observed == feed._read_observations(paths[::-1], dataset)
    assert observed == feed._read_observations([replacement], dataset)
    earlier, winner = observed[f"{field}\x002330.TWSE"]
    assert (earlier["event_time"], earlier["value"]) == ("2025-12-31", 4)
    assert (winner["dataset"], winner["event_time"], winner["value"]) == (dataset, EVENT, 2)
    assert (winner["available_time"], winner["ingest_time"]) == (AVAILABLE, INGEST)
    assert (winner["source_id"], winner["value_revision"]) == ("filing", REVISION)
    assert [o["value"] for o in observed[f"{field}\x002317.TWSE"]] == [5]
    assert [o["value"] for o in observed[f"{other}\x002330.TWSE"]] == [3]


def test_metadata_ingest_and_symbol_aliases_share_one_filing(tmp_path):
    latest = _filing(MONTHLY, revenue=10, ingest_time=None)
    latest["metadata"].update(ingest_time=INGEST, source_dataset="TaiwanStockMonthRevenue")
    missing = _filing(MONTHLY, revenue=99, ingest_time=None)
    missing["metadata"]["available_time"] = "2026-05-21T08:30:00Z"
    path = _write(tmp_path, MONTHLY, "2026-05-21", latest, missing,
                  _filing(MONTHLY, revenue=98, ingest_time="invalid"),
                  _filing(MONTHLY, symbol="2330.TW", revenue=9, ingest_time="2026-05-19T08:30:00Z"))
    observed = feed._read_observations([path], MONTHLY)
    assert list(observed) == ["revenue\x002330.TWSE"]
    [obs] = observed["revenue\x002330.TWSE"]
    assert (obs["value"], obs["ingest_time"], obs["source_dataset"]) == (10, INGEST, "TaiwanStockMonthRevenue")


def test_pool_reads_stored_statements_and_revenue_without_changing_bars(tmp_path):
    day = "2026-05-21"
    _write(tmp_path, "tw_price_daily", day, {"metadata": {"normalized_row": {
        "symbol_canonical": "2330.TWSE", "date": day, "close": 100, "volume": 1000,
        "available_time": f"{day}T10:00:00Z",
    }}})
    price = {"name": "price", "dataset": "tw_price_daily", "field": "close"}
    price_only = feed.build_candidate_pool_market(tmp_path, [price])
    inputs = [price, {"name": "sales", "dataset": MONTHLY, "field": "revenue"},
              {"name": "earnings", "dataset": QUARTERLY, "field": "eps"}]
    for storage, field, value in [(MONTHLY, "revenue", 200), (STATEMENTS, "eps", 2)]:
        _write(tmp_path, storage, day, _filing(storage, **{field: value}),
               _filing(storage, ingest_time="2026-05-19T10:00:00Z", **{field: 1}))
    market = feed.build_candidate_pool_market(tmp_path, inputs)
    symbol = market["symbols"]["2330.TW"]
    assert symbol["bars"] == price_only["symbols"]["2330.TW"]["bars"]
    assert market["trading_sessions"] == price_only["trading_sessions"]
    assert symbol["features"] == {
        name: [{"event_time": EVENT, "available_time": AVAILABLE, "value": value}]
        for name, value in (("sales", 200), ("earnings", 2))
    }
    assert {f"normalized/{MONTHLY}", f"normalized/{STATEMENTS}"} <= set(market["source_refs"])


def _ctl(key: str, val: Any, lo: Any, hi: Any, step: Any) -> dict[str, Any]:
    return {
        "parameter_key": key,
        "value_type": "integer" if type(val) is int else "number",
        "current_value": val,
        "allowed_range": {"min": lo, "max": hi},
        "step": step,
    }


def _screened_card_artifact(
    strategy_id: str,
    *,
    inputs: list[dict[str, Any]],
    screen_steps: list[dict[str, Any]],
    signal: dict[str, Any],
    symbols: list[str] | None = None,
    extra_params: dict[str, Any] | None = None,
    extra_controls: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    params: dict[str, Any] = {
        "w": 5,
        "z": 0.0,
        "h": 5,
        "pool_min": 1,
        "pool_history": 5,
        "pool_window": 5,
        "pool_liquidity": 1_000.0,
        "pool_count": 60,
        **(extra_params or {}),
    }
    controls = [
        _ctl("w", 5, 2, 60, 1),
        _ctl("z", 0.0, -2.0, 3.0, 0.1),
        _ctl("h", 5, 1, 30, 1),
        _ctl("pool_min", 1, 1, 50, 1),
        _ctl("pool_history", 5, 1, 252, 1),
        _ctl("pool_window", 5, 1, 60, 1),
        _ctl("pool_liquidity", 1_000.0, 0.0, 100_000_000.0, 100.0),
        _ctl("pool_count", 60, 1, 60, 1),
        *(extra_controls or []),
    ]
    _GOVERNED_SYMBOLS[strategy_id] = list(symbols or ["2330.TW", "2317.TW"])
    immutable = {
        "market": "TW",
        "symbols": symbols or ["2330.TW", "2317.TW"],
        "bar_frequency": "1d",
        "data_source": "gmd-2026-10-30-aaaaaaaaaaaa",
        "order_quantity": 10,
        "quantity_type": "SHARES",
    }
    artifact: dict[str, Any] = {
        "artifact_schema_version": "1.0",
        "artifact_id": f"art-{strategy_id}",
        "strategy_id": strategy_id,
        "version": "1.0.0",
        "algorithm_ref": {
            "engine": "lean",
            "repository": "ajoe734/pantheon",
            "commit": "1cfaf933fbcc119605a455ebea483d54d2521ebb",
            "path": "services/registry/strategy_artifact.py",
            "entrypoint": "services.registry.strategy_artifact:evaluate_strategy_action",
            "logic_interpreter": "services.registry.strategy_artifact:evaluate_strategy_action",
            "signal_interface": "services.execution.lean_runtime.paper_signal_producer:Strategy",
            "signal_schema_version": "1.0",
        },
        "strategy_logic": {
            "kind": "factor_rule_v1",
            "inputs": inputs,
            "screen": {
                "version": "candidate_screen.v1",
                "min_size": {"const_param": "pool_min"},
                "eligibility": {
                    "min_history_bars": {"const_param": "pool_history"},
                    "liquidity_window": {"const_param": "pool_window"},
                    "min_median_traded_value": {"const_param": "pool_liquidity"},
                },
                "steps": screen_steps,
            },
            "signal": signal,
            "entry": {"long_when": {"op": "gt", "args": [{"ref": "signal"}, {"const_param": "z"}]}, "short_when": None},
            "exit": {"max_holding_bars": {"const_param": "h"}, "flat_when": None},
            "strength": {"op": "clip01", "args": [{"op": "abs", "args": [{"ref": "signal"}]}]},
        },
        "parameters": {**params, **immutable},
        "mutation_surface": {
            "controls": controls,
            "immutable_parameters": list(immutable.keys()),
        },
        "lineage": {
            "source_strategy_spec_id": f"spec-{strategy_id}",
            "source_run_ids": ["run-distill-1"],
            "source_dataset_refs": ["daily_bars:gmd-2026-10-30-aaaaaaaaaaaa"],
        },
        "provenance_refs": ["distill:card-1"],
    }
    validate_strategy_artifact(artifact)
    fr.assert_governed_feature_inputs(artifact["strategy_logic"])
    return artifact


def _revenue_card_artifact(
    strategy_id: str,
    *,
    symbols: list[str] | None = None,
    availability_lag_days: int = 10,
) -> dict[str, Any]:
    return _screened_card_artifact(
        strategy_id,
        symbols=symbols,
        inputs=[
            {"name": "close", "dataset": "tw_price_daily", "field": "close", "availability_lag_days": 0},
            {
                "name": "rev_yoy",
                "dataset": MONTHLY,
                "field": "yoy",
                "availability_lag_days": availability_lag_days,
            },
        ],
        screen_steps=[
            {"kind": "filter", "refresh": "monthly",
             "expression": {"op": "gt", "args": [{"ref": "rev_yoy"}, {"const_param": "rev_min"}]}},
        ],
        signal={"op": "add", "args": [{"ref": "rev_yoy"}, {"op": "ts_mean", "args": [{"ref": "close"}, {"const_param": "w"}]}]},
        extra_params={"rev_min": 0.0},
        extra_controls=[_ctl("rev_min", 0.0, -10.0, 10.0, 0.1)],
    )


def _statements_card_artifact(strategy_id: str, *, symbols: list[str] | None = None) -> dict[str, Any]:
    return _screened_card_artifact(
        strategy_id,
        symbols=symbols,
        inputs=[
            {"name": "close", "dataset": "tw_price_daily", "field": "close", "availability_lag_days": 0},
            {"name": "eps_val", "dataset": QUARTERLY, "field": "eps", "availability_lag_days": 45},
        ],
        screen_steps=[
            {"kind": "filter", "refresh": "quarterly",
             "expression": {"op": "gt", "args": [{"ref": "eps_val"}, {"const_param": "eps_min"}]}},
        ],
        signal={"ref": "eps_val"},
        extra_params={"eps_min": 0.0},
        extra_controls=[_ctl("eps_min", 0.0, -10.0, 100.0, 0.5)],
    )


def _price_card_artifact(strategy_id: str, *, symbols: list[str] | None = None) -> dict[str, Any]:
    return _screened_card_artifact(
        strategy_id,
        symbols=symbols,
        inputs=[
            {"name": "close", "dataset": "tw_price_daily", "field": "close", "availability_lag_days": 0},
            {"name": "volume", "dataset": "tw_price_daily", "field": "volume", "availability_lag_days": 0},
        ],
        screen_steps=[
            {"kind": "rank", "side": "top", "count": {"const_param": "pool_count"},
             "refresh": "daily", "expression": {"ref": "volume"}},
        ],
        signal={"op": "ts_zscore", "args": [{"ref": "close"}, {"const_param": "w"}]},
    )


def _governed_card_metadata(artifact: dict[str, Any]) -> dict[str, Any]:
    """Card metadata in the compiler's own shape: the rule, compiled against a governed binding whose symbol
    list is the one the fixture declared, never one read back from artifact.parameters."""
    rule = {key: artifact[key] for key in ("strategy_logic", "parameters", "mutation_surface")}
    binding = {"dataset_id": "gmd-2026-10-30-aaaaaaaaaaaa", "symbols": list(_GOVERNED_SYMBOLS[artifact["strategy_id"]]),
               "source_dataset_refs": [f"daily_bars:{"gmd-2026-10-30-aaaaaaaaaaaa"}"]}
    compiled = build_card_strategy_artifact(rule, strategy_id=artifact["strategy_id"], dataset_binding=binding,
                                            source_ids=_strategy_spec()["provenance"]["source_refs"])
    return {
        "card_wiring": {"status": "gate_ready", "reason": "compiled_rule_bound"},
        "factor_rule_v1": rule,
        "strategy_artifact": compiled,
        "strategy_artifact_checksum": strategy_artifact_checksum(compiled),
        "backtest_dataset": {**binding, "binding": "governed_reference", "scope": "all_governed_tw"},
    }


def _draft_card_entry(registry_id: str, artifact: dict[str, Any], *, tenant_id: str = "tenant-a") -> dict[str, Any]:
    spec = _strategy_spec(strategy_id=artifact["strategy_id"])
    spec["data_dependencies"] = [{"ref": "gmd-2026-10-30-aaaaaaaaaaaa", "kind": "dataset"}]
    spec["metadata"] = _governed_card_metadata(artifact)
    return {
        "registry_id": registry_id,
        "strategy_id": artifact["strategy_id"],
        "version": "1.0.0",
        "artifact_type": "strategy_spec",
        "artifact_state": "draft",
        "checksum": f"sha256:{registry_id}",
        "updated_at": "2026-12-10T00:00:00Z",
        "metadata": {"tenant_id": tenant_id, "strategy_spec": spec},
    }


def _recording_registrar() -> tuple[Any, list[dict[str, Any]]]:
    calls: list[dict[str, Any]] = []
    approvals: dict[str, dict[str, Any]] = {}

    class StubRegistrar:
        proposer_id = "research-proposer"
        gate_id = "paper-gate"
        governance_url = "http://gov.test"
        registry_url = "http://registry.test"

        @staticmethod
        def _proposer_token_var() -> str:
            return "RESEARCH_GOVERNANCE_PROPOSER_TOKEN"

        @staticmethod
        def _gate_token_var() -> str:
            return "RESEARCH_GOVERNANCE_GATE_TOKEN"

        def _read_optional(self, **kw: Any) -> Any:
            calls.append({"op": "_read_optional", **kw})
            return approvals.get(kw["url"])

        def owner_call(self, **kw: Any) -> dict[str, Any]:
            import urllib.parse

            calls.append({"op": "owner_call", **kw})
            step = kw["step"]
            if step == "advance_card_spec_candidate":
                return {"entry": {
                    "registry_id": kw["url"].split("/")[-2],
                    "version": "1.0.0",
                    "artifact_state": "candidate",
                    "updated_at": "2026-12-10T00:01:00Z",
                }}
            if step == "propose_card_approval":
                body = kw["body"]
                apv = {
                    "decision_id": body["decision_id"],
                    "version": 1,
                    "decision_state": "proposed",
                    "expires_at": body["expires_at"],
                }
                approvals[f"{self.governance_url}/api/governance/approvals/{body['decision_id']}"] = apv
                return dict(apv)
            if step == "review_card_approval":
                return {"version": 2, "decision_state": "under_review", "expires_at": "2026-12-13T00:00:00Z"}
            if step == "decide_card_approval":
                return {"version": 3, "decision_state": "decided", "decision": "approved",
                        "expires_at": "2026-12-13T00:00:00Z"}
            if step == "advance_card_spec_approved":
                rid = urllib.parse.unquote(kw["url"].split("/")[-2])
                return {"entry": {
                    "registry_id": rid,
                    "strategy_id": f"strat-{rid}",
                    "version": "1.0.0",
                    "checksum": f"sha256:{rid}",
                    "artifact_state": "approved",
                    "approval_decision_id": kw["body"]["approval_decision_id"],
                    "approver": self.gate_id,
                    "approved_at": "2026-12-10T00:02:00Z",
                }}
            raise AssertionError(f"unexpected step {step}")

    return StubRegistrar(), calls


def _trading_days(count: int, end_day: str) -> list[str]:
    days: list[str] = []
    cur = date.fromisoformat(end_day)
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur.isoformat())
        cur -= timedelta(days=1)
    return sorted(days)


def _daily_dataset(symbols: list[str], days: list[str], *, close: float = 100.0) -> dict[str, Any]:
    records = [
        {
            "instrument": sym,
            "date": day,
            "open": close - 1.0,
            "high": close + 2.0,
            "low": close - 2.0,
            "close": close + idx * 0.1,
            "volume": 50_000.0,
            "traded_value": 5_000_000.0,
            "available_time": f"{day}T08:00:00Z",
        }
        for sym in symbols
        for idx, day in enumerate(days)
    ]
    return {
        "dataset_id": f"gmd-{days[-1]}-fixture000001",
        "source_dataset_refs": [f"daily_bars:gmd-{days[-1]}-fixture000001"],
        "data_frequency": "daily",
        "records": records,
    }


def _attested_owner(sessions: list[str]) -> dict[str, Any]:
    return {
        "schema_version": "survivorship_attestation.v1",
        "store": "daily_bars",
        "evidence_digest": "sha256:fixture",
        "includes_delisted": True,
        "includes_suspended": True,
        "window": {"first": sessions[0], "last": sessions[-1], "sessions": len(sessions)},
        "delisted": {"attested": True, "reasons": [], "gaps": []},
        "suspended": {"attested": True, "reasons": [], "gaps": [], "non_traded": {"sessions": {}, "status_unknown": {}}},
    }


def _write_listing(parent, symbols, *, cfi=None, day=None):
    day = day or listing._taipei_today()
    rows = tuple(listing.ListingRow(code, "TWSE", "fixture", (cfi or {}).get(code, "ESVUFR"), False)
                 for code in map(listing.bare_symbol, symbols))
    state = listing.ListingState()
    state.apply_listing([listing.ParsedListing("TWSE", day, rows), listing.ParsedListing("TPEX", day, ())],
                        listing_date=day)
    state.save(parent / listing.HOSTED_STATE_FILENAME)


def test_market_from_dataset_attaches_fundamentals_dedup_metadata_and_source_refs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    days = _trading_days(10, "2026-06-12")
    symbols = ["2330.TW", "2317.TW", "2454.TW"]
    _write_listing(tmp_path, symbols)
    dataset = _daily_dataset(symbols, days)
    monkeypatch.setattr(tds, "attest_daily_bars_window", lambda root, sessions, **kw: _attested_owner(sessions))

    # Duplicate run-day rows for 2330; 2317 covered after first session; 2454 uncovered; 9999 outside boundary.
    _write(
        tmp_path / "store", MONTHLY, "2026-06-02",
        _filing(MONTHLY, symbol="2330.TWSE", event="2026-04-30", available_time="2026-05-10T10:00:00Z",
                ingest_time="2026-06-02T01:00:00Z", revenue=100, mom=1.0, yoy=10.0),
        _filing(MONTHLY, symbol="2317.TWSE", event="2026-05-31", available_time="2026-06-10T10:00:00Z",
                ingest_time="2026-06-10T11:00:00Z", revenue=50, mom=0.5, yoy=5.0),
        _filing(MONTHLY, symbol="9999.TWSE", event="2026-04-30", available_time="2026-05-10T10:00:00Z",
                ingest_time="2026-06-02T01:00:00Z", revenue=77, mom=0.7, yoy=7.0),
    )
    _write(
        tmp_path / "store", MONTHLY, "2026-06-03",
        _filing(MONTHLY, symbol="2330.TWSE", event="2026-04-30", available_time="2026-05-10T10:00:00Z",
                ingest_time="2026-06-03T01:00:00Z", revenue=120, mom=2.0, yoy=20.0),
    )
    _write(
        tmp_path / "store", STATEMENTS, "2026-05-20",
        _filing(STATEMENTS, symbol="2330.TWSE", event="2026-03-31", available_time="2026-05-15T10:00:00Z",
                ingest_time="2026-05-20T01:00:00Z", eps=5.0, gross_margin=0.5, operating_margin=0.4, roe=0.2),
    )
    _write(
        tmp_path / "store", STATEMENTS, "2026-05-21",
        _filing(STATEMENTS, symbol="2330.TWSE", event="2026-03-31", available_time="2026-05-15T10:00:00Z",
                ingest_time="2026-05-21T01:00:00Z", eps=6.5, gross_margin=0.55, operating_margin=0.42, roe=0.22),
    )

    market = tds.market_from_dataset(dataset, root=tmp_path / "store")
    assert f"normalized/{MONTHLY}" in market["source_refs"]
    assert f"normalized/{STATEMENTS}" in market["source_refs"]

    f2330 = market["symbols"]["2330.TW"]["features"]
    assert f2330["tw_monthly_revenue.revenue"] == [
        {"event_time": "2026-04-30", "available_time": "2026-05-10T10:00:00Z", "value": 120.0}
    ]
    assert f2330["tw_monthly_revenue.yoy"] == [
        {"event_time": "2026-04-30", "available_time": "2026-05-10T10:00:00Z", "value": 20.0}
    ]
    assert f2330["tw_quarterly_statements.eps"] == [
        {"event_time": "2026-03-31", "available_time": "2026-05-15T10:00:00Z", "value": 6.5}
    ]
    assert f2330["tw_quarterly_statements.roe"] == [
        {"event_time": "2026-03-31", "available_time": "2026-05-15T10:00:00Z", "value": 0.22}
    ]
    # Uncovered boundary symbol is never imputed or forward-filled.
    assert "features" not in market["symbols"]["2454.TW"]
    assert "9999.TW" not in market["symbols"]

    rev_meta = market["fundamentals"][MONTHLY]
    assert rev_meta["covered_symbols"] == 2
    assert rev_meta["in_sample_covered_symbols"] == 1  # 2317 available_time 2026-06-10 > cutoff before 2026-06-01
    assert rev_meta["boundary_symbols"] == 3
    assert rev_meta["first_available_time"] == "2026-05-10T10:00:00Z"
    assert rev_meta["value_revision"] == REVISION
    assert rev_meta["source_refs"] == [f"normalized/{MONTHLY}"]
    assert rev_meta["fields"]["yoy"]["uncovered_symbols"] == ["2317.TW", "2454.TW"]

    stmt_meta = market["fundamentals"][QUARTERLY]
    assert stmt_meta["storage_dataset"] == STATEMENTS
    assert stmt_meta["covered_symbols"] == 1
    assert stmt_meta["boundary_symbols"] == 3
    assert stmt_meta["first_available_time"] == "2026-05-15T10:00:00Z"
    assert stmt_meta["source_refs"] == [f"normalized/{STATEMENTS}"]


def test_fundamentals_point_in_time_visibility_before_at_and_after_available_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    days = _trading_days(12, "2026-05-20")
    symbols = ["2330.TW", "2317.TW"]
    _write_listing(tmp_path, symbols)
    dataset = _daily_dataset(symbols, days)
    monkeypatch.setattr(tds, "attest_daily_bars_window", lambda root, sessions, **kw: _attested_owner(sessions))

    # event_time is 2026-03-31, available_time is 2026-05-16T10:00:00Z, ingest_time is 2026-05-20T08:30:00Z.
    _write(
        tmp_path / "store", STATEMENTS, "2026-05-20",
        *[
            _filing(STATEMENTS, symbol=sym, event="2026-03-31",
                    available_time="2026-05-16T10:00:00Z", ingest_time="2026-05-20T08:30:00Z",
                    eps=3.25, gross_margin=0.5, operating_margin=0.4, roe=0.2)
            for sym in ("2330.TWSE", "2317.TWSE")
        ],
    )
    market = tds.market_from_dataset(dataset, root=tmp_path / "store")
    daily_screen_stmt_art = _screened_card_artifact(
        "strat-pit-stmt",
        symbols=symbols,
        inputs=[
            {"name": "close", "dataset": "tw_price_daily", "field": "close", "availability_lag_days": 0},
            {"name": "volume", "dataset": "tw_price_daily", "field": "volume", "availability_lag_days": 0},
            {"name": "eps_val", "dataset": QUARTERLY, "field": "eps", "availability_lag_days": 45},
        ],
        screen_steps=[
            {"kind": "rank", "side": "top", "count": {"const_param": "pool_count"},
             "refresh": "daily", "expression": {"ref": "volume"}},
        ],
        signal={"ref": "eps_val"},
    )

    # Strictly 1 second before available_time (even though weeks after event_time): invisible!
    before_dt = "2026-05-16T09:59:59Z"
    features = {**market["symbols"]["2330.TW"]["features"], "volume": [1000.0]}
    with pytest.raises(fr.FactorRuleValidationError, match="has no visible observations at decision_time="):
        fr.resolve_point_in_time_inputs(
            daily_screen_stmt_art["strategy_logic"], [100.0], features=features, decision_time=before_dt
        )
    # Screened replay 1s before available_time: entry input invisible -> hold_reason missing_entry_input.
    views_before = cp.evaluate_screened_views(daily_screen_stmt_art, market, before_dt)
    assert views_before["2330.TW"]["hold_reason"].startswith("missing_entry_input:")

    # At exact available_time and 1 second after (both prior to ingest_time): visible with value 3.25!
    member_art, _ = cp._member_artifact(daily_screen_stmt_art, "tw_price_daily", None)
    for visible_dt in ("2026-05-16T10:00:00Z", "2026-05-16T10:00:01Z"):
        resolved = fr.resolve_point_in_time_inputs(
            member_art["strategy_logic"], [100.0], features=features, decision_time=visible_dt
        )
        assert resolved["eps_val"] == (3.25,)
        view = fr.evaluate_factor_rule_view(
            member_art, [100.0], features=features, decision_time=visible_dt
        )
        assert view["signal"] == pytest.approx(3.25) and view["action"] == "BUY"
        views_at = cp.evaluate_screened_views(daily_screen_stmt_art, market, visible_dt)
        assert views_at["2330.TW"]["signal"] == pytest.approx(3.25) and views_at["2330.TW"]["action"] == "BUY"


def test_two_of_60_coverage_hold_before_proposal_and_trial_and_daily_card_unaffected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    days = _trading_days(10, "2026-06-12")
    symbols = sorted(f"{1100 + i}.TW" for i in range(60))
    symbols[0], symbols[1] = "2317.TW", "2330.TW"
    _write_listing(tmp_path, symbols)
    dataset = _daily_dataset(symbols, days)
    monkeypatch.setattr(tds, "attest_daily_bars_window", lambda root, sessions, **kw: _attested_owner(sessions))

    _write(
        tmp_path / "store", MONTHLY, "2026-06-01",
        *[
            _filing(MONTHLY, symbol=sym, event="2026-04-30", available_time="2026-05-10T10:00:00Z",
                    revenue=100, mom=1.0, yoy=15.0)
            for sym in ("2330.TWSE", "2317.TWSE")
        ],
    )
    _write(
        tmp_path / "store", STATEMENTS, "2026-06-01",
        *[
            _filing(STATEMENTS, symbol=sym, event="2026-03-31", available_time="2026-05-15T10:00:00Z",
                    eps=2.5, gross_margin=0.4, operating_margin=0.3, roe=0.15)
            for sym in ("2330.TWSE", "2317.TWSE")
        ],
    )
    market = tds.market_from_dataset(dataset, root=tmp_path / "store")
    resolved_payload = {
        **dataset,
        "snapshot_id": dataset["dataset_id"],
        "compiled_dataset_ref": "gmd-2026-10-30-aaaaaaaaaaaa",
        "candidate_pool_market": market,
    }

    store = ReplicationAdmissionStore(tmp_path / "adm")
    registrar, reg_calls = _recording_registrar()
    state = ControllerState(
        controller_id="c", controller_name="alpha-replication-controller",
        environment="test", tenant_id="tenant-a", deployment={"git_sha": "sha"},
    )
    state_store = ControllerStateStore(tmp_path / "state.json")
    state_store.save(state)
    resolver_calls: list[dict[str, Any]] = []
    config = ReplicationControllerConfig(
        database_url="postgresql://test", registry_url="http://registry.test",
        state_path=tmp_path / "state.json", data_dir=tmp_path / "adm",
        seed_store_path=tmp_path / "none.jsonl", authority=FakeAuthority(),
        admission_store=store,
        card_registrar=registrar,
        card_matcher=lambda e, d: True,
        demands_provider=lambda t: [{"tenant_id": t, "demand_id": "dem-1", "persona_id": "persona-1"}],
        dataset_resolver=lambda b: resolver_calls.append(dict(b)) or resolved_payload,
    )
    config.memory_probe = lambda: (100 * 1024 * 1024, 1024 * 1024 * 1024)

    rev_draft = _draft_card_entry("reg-rev-2of60", _revenue_card_artifact("strat-rev-2of60", symbols=symbols))
    stmt_draft = _draft_card_entry("reg-stmt-2of60", _statements_card_artifact("strat-stmt-2of60", symbols=symbols))
    px_draft = _draft_card_entry("reg-px-60", _price_card_artifact("strat-px-60", symbols=symbols))

    with mock.patch.object(rc, "_list_card_admission_drafts", return_value=[rev_draft, stmt_draft, px_draft]), \
         mock.patch.object(rc, "_get_approved_specs_for_strategy", return_value=[]):
        result = run_controller_tick(config=config, state=state, store=state_store, writer=None)

    assert len(resolver_calls) == 1  # loaded once for the tick
    assert [a["registry_id"] for a in result["reconcile"]["card_admissions"]] == ["reg-px-60"]
    assert result["reconcile"]["card_admissions"][0]["status"] == "admitted"
    assert store.get_admission("tenant-a", "reg-px-60") is not None
    assert store.get_admission("tenant-a", "reg-rev-2of60") is None
    assert store.get_admission("tenant-a", "reg-stmt-2of60") is None
    # Zero Governance or Registry calls occurred for the two held cards (only the price-only card called registrar).
    assert {c["body"]["target_id"] for c in reg_calls if isinstance(c.get("body"), dict) and "target_id" in c["body"]} == {"reg-px-60"}
    assert result["reconcile"]["card_path"]["held_drafts"] == 2
    assert result["reconcile"]["card_path"]["held_by_missing_dataset"] == {
        MONTHLY: 1,
        QUARTERLY: 1,
    }
    rev_reason = card_fundamental_coverage_reason(rev_draft, market)
    assert rev_reason is not None and rev_reason.startswith(f"needs_data:{MONTHLY}.yoy:coverage=2/60:uncovered=")
    uncovered = rev_reason.split(":uncovered=", 1)[1].split(",")
    assert len(uncovered) == 58 and "2330.TW" not in uncovered and "2317.TW" not in uncovered


def test_already_admitted_2_of_60_fundamentals_card_deferred_before_gate_and_trial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    days = _trading_days(10, "2026-06-12")
    symbols = sorted(f"{1100 + i}.TW" for i in range(60))
    symbols[0], symbols[1] = "2317.TW", "2330.TW"
    _write_listing(tmp_path, symbols)
    dataset = _daily_dataset(symbols, days)
    monkeypatch.setattr(tds, "attest_daily_bars_window", lambda root, sessions, **kw: _attested_owner(sessions))
    _write(
        tmp_path / "store", MONTHLY, "2026-06-01",
        *[
            _filing(MONTHLY, symbol=sym, event="2026-04-30", available_time="2026-05-10T10:00:00Z",
                    revenue=100, mom=1.0, yoy=15.0)
            for sym in ("2330.TWSE", "2317.TWSE")
        ],
    )
    market = tds.market_from_dataset(dataset, root=tmp_path / "store")
    resolved_payload = {
        **dataset,
        "snapshot_id": dataset["dataset_id"],
        "compiled_dataset_ref": "gmd-2026-10-30-aaaaaaaaaaaa",
        "candidate_pool_market": market,
    }

    authority = FakeAuthority()
    queue = AlphaReplicationQueue(tmp_path / "q")
    worker = AlphaRevalidationWorker(
        queue, tmp_path / "q", authority=authority, registry_url="http://registry.test",
        lease_seconds=300, dataset_resolver=lambda b: resolved_payload,
        memory_probe=lambda: (100 * 1024 * 1024, 1024 * 1024 * 1024),
    )
    worker._backtest_run_store = mock.Mock()
    art = _revenue_card_artifact("strat-rev-adm", symbols=symbols)
    payload = _queue_payload(tenant_id="tenant-a", strategy_spec_id="reg-rev-adm", strategy_id=art["strategy_id"])
    payload["source_kind"] = "card"
    spec = _strategy_spec(strategy_id=art["strategy_id"])
    spec["data_dependencies"] = [{"ref": "gmd-2026-10-30-aaaaaaaaaaaa", "kind": "dataset"}]
    spec["metadata"] = {
        "card_wiring": {"status": "gate_ready", "reason": "compiled_rule_bound"},
        "strategy_artifact": art,
        "strategy_artifact_checksum": strategy_artifact_checksum(art),
        "backtest_dataset": {
            "dataset_id": "gmd-2026-10-30-aaaaaaaaaaaa",
            "binding": "governed_reference",
            "scope": "all_governed_tw",
        },
    }
    entry = _registry_entry(payload, spec)
    queue.enqueue(payload)

    gate_calls: list[Any] = []
    with mock.patch.object(worker, "_fetch_strategy_spec_entry", return_value=entry), \
         mock.patch("services.research.replication.gate.ReplicationGate.evaluate_candidate",
                    side_effect=lambda *a, **k: gate_calls.append(a) or FakeGateResponse(passed=False)):
        result = worker.run_once(tenant_id="tenant-a")

    stored = queue.get_entry("tenant-a", "reg-rev-adm")
    assert stored is not None and stored["status"] == "pending" and stored["attempt_count"] == 0
    assert result["card_evaluations"] == 0 and gate_calls == []
    assert authority.tasks == {} and authority.runs == {}
    assert result["deferred"][0]["reason"].startswith(f"needs_data:{MONTHLY}.yoy:coverage=2/60:uncovered=")


def test_coverage_hold_when_observation_only_available_after_in_sample_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    days = _trading_days(8, "2026-06-12")
    symbols = ["2317.TW", "2330.TW"]
    _write_listing(tmp_path, symbols)
    dataset = _daily_dataset(symbols, days)
    monkeypatch.setattr(tds, "attest_daily_bars_window", lambda root, sessions, **kw: _attested_owner(sessions))
    # First trading session is days[0]; cutoff is midnight Taipei - 1us before days[0].
    # 2330 is available before days[0]; 2317 is only available on days[0] morning (after cutoff).
    _write(
        tmp_path / "store", MONTHLY, "2026-06-05",
        _filing(MONTHLY, symbol="2330.TWSE", event="2026-04-30", available_time="2026-05-10T10:00:00Z",
                revenue=100, mom=1.0, yoy=10.0),
        _filing(MONTHLY, symbol="2317.TWSE", event="2026-05-31", available_time=f"{days[0]}T01:00:00Z",
                revenue=80, mom=0.5, yoy=5.0),
    )
    market = tds.market_from_dataset(dataset, root=tmp_path / "store")
    draft = _draft_card_entry("reg-late-avail", _revenue_card_artifact("strat-late-avail", symbols=symbols))
    reason = card_fundamental_coverage_reason(draft, market)
    assert reason == f"needs_data:{MONTHLY}.yoy:coverage=1/2:uncovered=2317.TW"


def test_fully_covered_fundamentals_card_admitted_and_evaluated_through_vectorbt_protocol(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 530 weekday sessions span >=735 calendar days so the 2-year / 480-bar PIT floor passes.
    days = _trading_days(530, "2026-11-06")
    symbols = ["0050.TW", "2317.TW", "2330.TW"]
    _write_listing(tmp_path, symbols, cfi={"0050": "CEOGEU"})
    dataset = _daily_dataset(symbols, days)
    monkeypatch.setattr(tds, "attest_daily_bars_window", lambda root, sessions, **kw: _attested_owner(sessions))

    # Write monthly revenue observations covering both filers before days[0] and across the 2-year window.
    rev_rows = []
    for yr, mo in [(2024, m) for m in range(6, 13)] + [(2025, m) for m in range(1, 13)] + [(2026, m) for m in range(1, 11)]:
        ev = f"{yr}-{mo:02d}-28"
        ny, nm = (yr + 1, 1) if mo == 12 else (yr, mo + 1)
        av = f"{ny}-{nm:02d}-10T10:00:00Z"
        for sym in symbols[1:]:
            rev_rows.append(_filing(MONTHLY, symbol=sym, event=ev, available_time=av, revenue=100 + mo, mom=1.0, yoy=10.0 + mo))
    _write(tmp_path / "store", MONTHLY, "2026-11-05", *rev_rows)

    market = tds.market_from_dataset(dataset, root=tmp_path / "store")
    art = _revenue_card_artifact("strat-full-rev", symbols=symbols)
    dataset["strategy_id"] = art["strategy_id"]
    draft = _draft_card_entry("reg-full-rev", art)
    assert card_fundamental_coverage_reason(draft, market) is None

    # Direct build_gate_dataset_resolver check: 1/2 fails closed with needs_data, full coverage succeeds.
    from services.research import governed_market_dataset as gmd

    with mock.patch.object(gmd, "load_settled_market_dataset", return_value=dataset):
        resolver = build_gate_dataset_resolver({gmd.STORE_ROOT_ENV: str(tmp_path / "store")})
        resolved = resolver({
            "dataset_id": GOVERNED_MARKET_DATASET_ID,
            "scope": "all_governed_tw",
            "strategy_inputs": art["strategy_logic"]["inputs"],
        })
        assert resolved["candidate_pool_market"]["fundamentals"][MONTHLY]["coverage"] == "2/2"

        partial_root = tmp_path / "partial"
        _write(
            partial_root, MONTHLY, "2026-11-05",
            _filing(MONTHLY, symbol="2330.TW", event="2024-09-30", available_time="2024-10-10T10:00:00Z",
                    revenue=100, mom=1.0, yoy=10.0),
        )
        partial_resolver = build_gate_dataset_resolver({gmd.STORE_ROOT_ENV: str(partial_root)})
        with pytest.raises(gmd.GovernedMarketDatasetError) as raised:
            partial_resolver({
                "dataset_id": GOVERNED_MARKET_DATASET_ID,
                "scope": "all_governed_tw",
                "strategy_inputs": art["strategy_logic"]["inputs"],
            })
        assert raised.value.code == "needs_data"
        assert str(raised.value) == f"needs_data: needs_data:{MONTHLY}.yoy:coverage=1/2:uncovered=2317.TW"

    resolved_payload = {
        **dataset,
        "strategy_id": art["strategy_id"],
        "snapshot_id": dataset["dataset_id"],
        "compiled_dataset_ref": "gmd-2026-10-30-aaaaaaaaaaaa",
        "candidate_pool_market": market,
    }
    store = ReplicationAdmissionStore(tmp_path / "adm")
    registrar, _ = _recording_registrar()
    owner = CardSpecAdmissionOwner(
        registrar=registrar,
        store=store,
        matcher=lambda e, d: True,
        readiness=lambda e, d: card_fundamental_coverage_reason(e, market),
    )
    outcome = owner.admit(draft, [{"tenant_id": "tenant-a", "demand_id": "dem-1", "persona_id": "persona-1"}])
    assert outcome["status"] == "admitted"

    pit_days, pit_bars, details = _measure_pit_history(resolved_payload, art)
    assert pit_days >= 700 and pit_bars >= 480, (pit_days, pit_bars, details)

    assert set(details["per_symbol"]) == {"0050", "2317", "2330"}
    assert set(details["features"]["rev_yoy"]["per_instrument"]) == {"2317", "2330"}
    no_etf_price = [r for r in dataset["records"] if r["instrument"] != "0050.TW"]
    assert _measure_pit_history({**resolved_payload, "records": no_etf_price}, art)[:2] == (0, 0)
    assert _measure_pit_history({**resolved_payload, "candidate_pool_market": tds.market_from_dataset(
        dataset, root=partial_root)}, art)[:2] == (0, 0)
    with mock.patch.object(gmd, "load_settled_market_dataset", return_value=dataset):
        bt, verdict = _run_card_gate(tmp_path / "gate", art, resolver)
    assert verdict.results and any(r.criterion_id == "real_backtest_validation" for r in verdict.results)
    assert bt["benchmarks"]["benchmark_0050"]["instruments"] == ["0050.TW"]
    assert bt["status"] == "completed", bt
    assert bt["history_check"]["sufficient"] is True


def test_non_daily_dataset_never_falls_back_to_bare_price_fields_in_lookup_or_pit_history() -> None:
    bare_features = {
        "open": [{"event_time": "2026-01-02", "available_time": "2026-01-02T08:00:00Z", "value": 99.0}],
        "close": [{"event_time": "2026-01-02", "available_time": "2026-01-02T08:00:00Z", "value": 100.0}],
        "volume": [{"event_time": "2026-01-02", "available_time": "2026-01-02T08:00:00Z", "value": 1000.0}],
    }
    assert fr._lookup_raw_feature(bare_features, name="close", dataset="tw_index_daily", field="close") is None
    assert fr._lookup_raw_feature(bare_features, name="close", dataset=QUARTERLY, field="eps") is None
    assert fr._lookup_raw_feature(bare_features, name="volume", dataset=MONTHLY, field="yoy") is None
    assert fr._lookup_raw_feature(bare_features, name="close", dataset="tw_price_daily", field="close") is not None

    idx_art = _screened_card_artifact(
        "strat-idx-close",
        inputs=[{"name": "close", "dataset": "tw_index_daily", "field": "close", "availability_lag_days": 0}],
        screen_steps=[{"kind": "filter", "refresh": "daily",
                       "expression": {"op": "gt", "args": [{"ref": "close"}, {"const_param": "idx_min"}]}}],
        signal={"ref": "close"},
        extra_params={"idx_min": 0.0},
        extra_controls=[_ctl("idx_min", 0.0, -5.0, 5.0, 0.1)],
    )
    with pytest.raises(fr.FactorRuleValidationError, match="needs_data:tw_index_daily.close"):
        fr.resolve_point_in_time_inputs(idx_art["strategy_logic"], [100.0], features=bare_features, decision_time="2026-01-02T10:00:00Z")

    days = _trading_days(10, "2026-06-12")
    ds = _daily_dataset(["2330.TW"], days)
    ds["candidate_pool_market"] = {
        "schema_version": "candidate_pool_market.v1",
        "scope": "all_governed_tw",
        "source_refs": ["daily_bars:fixture"],
        "trading_sessions": days,
        "calendar_coverage_through": days[-1],
        "symbols": {"2330.TW": {"dataset": "tw_price_daily", "bars": []}},
    }
    pit_days, pit_bars, details = _measure_pit_history(ds, idx_art)
    assert pit_days == 0 and pit_bars == 0
    assert details["features"]["close"]["missing"] is True


def test_daily_price_only_card_unchanged_when_fundamentals_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    days = _trading_days(10, "2026-06-12")
    symbols = ["2317.TW", "2330.TW"]
    _write_listing(tmp_path, symbols)
    dataset = _daily_dataset(symbols, days)
    monkeypatch.setattr(tds, "attest_daily_bars_window", lambda root, sessions, **kw: _attested_owner(sessions))

    market_plain = tds.market_from_dataset(dataset, root=tmp_path / "plain")
    _write(
        tmp_path / "with_fund", MONTHLY, "2026-06-01",
        *[
            _filing(MONTHLY, symbol=sym, event="2026-04-30", available_time="2026-05-10T10:00:00Z",
                    revenue=100, mom=1.0, yoy=15.0)
            for sym in ("2330.TWSE", "2317.TWSE")
        ],
    )
    market_fund = tds.market_from_dataset(dataset, root=tmp_path / "with_fund")
    art = _price_card_artifact("strat-px-parity", symbols=symbols)
    replay = cp.ScreenReplay(art, market_fund)
    cutoff = cp._cutoff(date.fromisoformat(days[-1]))
    fast_env = replay.step_env(
        replay.parsed_market()[1]["2330.TW"],
        art["strategy_logic"]["inputs"],
        cutoff,
    )
    assert fast_env is not None  # daily-price-only card still takes the zero-allocation fast path
    views_plain = cp.evaluate_screened_views(art, market_plain, days[-1])
    views_fund = cp.evaluate_screened_views(art, market_fund, days[-1])
    for sym in symbols:
        assert views_plain[sym]["action"] == views_fund[sym]["action"]
        assert views_plain[sym]["signal"] == views_fund[sym]["signal"]
        assert views_plain[sym]["candidate_pool_snapshot"]["members"] == views_fund[sym]["candidate_pool_snapshot"]["members"]


def test_probe_gate_market_fundamentals_read_only_verdicts_and_exit_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import probe_gate_market_fundamentals as probe
    from services.research import governed_market_dataset as gmd

    days = _trading_days(10, "2026-06-12")
    symbols = sorted(f"{1100 + i}.TW" for i in range(60))
    symbols[0], symbols[1] = "2317.TW", "2330.TW"
    symbols[-1] = "0050.TW"
    _write_listing(tmp_path, symbols, cfi={"0050": "CEOGEU"})
    dataset = _daily_dataset(symbols, days)
    monkeypatch.setattr(tds, "attest_daily_bars_window", lambda root, sessions, **kw: _attested_owner(sessions))

    store_dir = tmp_path / "store"
    _write(
        store_dir, MONTHLY, "2026-06-01",
        *[
            _filing(MONTHLY, symbol=sym, event="2026-04-30", available_time="2026-05-10T10:00:00Z",
                    revenue=100, mom=1.0, yoy=15.0)
            for sym in ("2330.TWSE", "2317.TWSE")
        ],
    )
    cards = [
        _draft_card_entry("reg-rev", _revenue_card_artifact("strat-rev", symbols=symbols)),
        _draft_card_entry("reg-px", _price_card_artifact("strat-px", symbols=symbols)),
    ]
    cards_file = tmp_path / "cards.json"
    cards_file.write_text(json.dumps({"items": [{"entry": c} for c in cards]}), encoding="utf-8")

    before_files = sorted(p.relative_to(store_dir).as_posix() for p in store_dir.rglob("*"))
    with mock.patch.object(gmd, "load_settled_market_dataset", return_value=dataset):
        rc_held, report_held = probe.run_probe(store_root=store_dir, cards_file=cards_file)
    after_files = sorted(p.relative_to(store_dir).as_posix() for p in store_dir.rglob("*"))
    assert before_files == after_files  # strictly read-only
    assert rc_held == 0
    assert report_held["boundary_symbols"] == len(symbols)
    universe = report_held["fundamental_universe"]
    assert universe["listing_date"] == listing._taipei_today()
    assert universe["non_filers"] == ["0050.TW"]
    assert universe["filers"] == sorted(symbols[:-1])
    assert "0050.TW" not in report_held["cards"][0]["reason"]
    n_filers = len(symbols) - 1
    assert report_held["datasets"][MONTHLY]["coverage"] == f"2/{n_filers}"
    assert report_held["datasets"][MONTHLY]["first_available_time"] == "2026-05-10T10:00:00Z"
    assert report_held["datasets"][MONTHLY]["value_revision"] == REVISION
    assert len(report_held["cards"]) == 1  # daily-price-only card excluded from fundamentals list
    assert report_held["cards"][0]["verdict"] == "held"
    assert report_held["cards"][0]["reason"].startswith(f"needs_data:{MONTHLY}.yoy:coverage=2/{n_filers}:uncovered=")

    # Even a spurious ETF observation cannot increase the coverage count -> same probe reports served and exits 0.
    _write(
        store_dir, MONTHLY, "2026-06-01",
        *[
            _filing(MONTHLY, symbol=sym, event="2026-04-30", available_time="2026-05-10T10:00:00Z",
                    revenue=100, mom=1.0, yoy=15.0)
            for sym in symbols
        ],
    )
    with mock.patch.object(gmd, "load_settled_market_dataset", return_value=dataset):
        rc_served, report_served = probe.run_probe(store_root=store_dir, cards_file=cards_file)
    assert rc_served == 0
    assert report_served["datasets"][MONTHLY]["coverage"] == f"{n_filers}/{n_filers}"
    assert report_served["cards"][0] == {
        "registry_id": "reg-rev",
        "strategy_id": "strat-rev",
        "fundamental_inputs": [{"name": "rev_yoy", "dataset": MONTHLY, "field": "yoy"}],
        "other_unserved_datasets": [],
        "verdict": "served",
        "reason": None,
    }

    # Unattested survivorship -> probe exits non-zero.
    unattested_owner = {**_attested_owner(days), "includes_delisted": False, "includes_suspended": False}
    monkeypatch.setattr(tds, "attest_daily_bars_window", lambda root, sessions, **kw: unattested_owner)
    with mock.patch.object(gmd, "load_settled_market_dataset", return_value=dataset):
        rc_bad, report_bad = probe.run_probe(store_root=store_dir, cards_file=cards_file)
    assert rc_bad == 1 and "survivorship_unattested" in report_bad["errors"]


@pytest.mark.parametrize("bad_kind", ["absent", "none", "date_only", "naive"])
def test_missing_or_unusable_stored_available_time_rejected_and_card_held_without_proposal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_kind: str
) -> None:
    days = _trading_days(10, "2026-06-12")
    assert days[0] == "2026-06-01"
    symbols = ["2317.TW", "2330.TW"]
    _write_listing(tmp_path, symbols)
    dataset = _daily_dataset(symbols, days)
    monkeypatch.setattr(tds, "attest_daily_bars_window", lambda root, sessions, **kw: _attested_owner(sessions))

    rows: list[dict[str, Any]] = []
    for sym in ("2330.TWSE", "2317.TWSE"):
        row = _filing(MONTHLY, symbol=sym, event="2026-04-30", revenue=100, mom=1.0, yoy=15.0)
        nrow = row["metadata"]["normalized_row"]
        if bad_kind == "absent":
            del nrow["available_time"]
        elif bad_kind == "none":
            nrow["available_time"] = None
        elif bad_kind == "date_only":
            nrow["available_time"] = "2026-06-15"
        elif bad_kind == "naive":
            nrow["available_time"] = "2026-05-10T10:00:00"
        rows.append(row)
    paths = [_write(tmp_path / "store", MONTHLY, "2026-06-01", *rows)]

    assert feed._read_observations(paths, MONTHLY) == {}
    market = tds.market_from_dataset(dataset, root=tmp_path / "store")
    for sym in symbols:
        assert "features" not in market["symbols"][sym]
    assert market["fundamentals"][MONTHLY]["covered_symbols"] == 0
    assert market["fundamentals"][MONTHLY]["in_sample_covered_symbols"] == 0
    assert market["fundamentals"][MONTHLY]["first_available_time"] is None

    store = ReplicationAdmissionStore(tmp_path / "adm")
    registrar, reg_calls = _recording_registrar()
    state = ControllerState(
        controller_id="c", controller_name="alpha-replication-controller",
        environment="test", tenant_id="tenant-a", deployment={"git_sha": "sha"},
    )
    state_store = ControllerStateStore(tmp_path / "state.json")
    state_store.save(state)
    resolved_payload = {
        **dataset,
        "snapshot_id": dataset["dataset_id"],
        "compiled_dataset_ref": "gmd-2026-10-30-aaaaaaaaaaaa",
        "candidate_pool_market": market,
    }
    config = ReplicationControllerConfig(
        database_url="postgresql://test", registry_url="http://registry.test",
        state_path=tmp_path / "state.json", data_dir=tmp_path / "adm",
        seed_store_path=tmp_path / "none.jsonl", authority=FakeAuthority(),
        admission_store=store,
        card_registrar=registrar,
        card_matcher=lambda e, d: True,
        demands_provider=lambda t: [{"tenant_id": t, "demand_id": "dem-1", "persona_id": "persona-1"}],
        dataset_resolver=lambda b: resolved_payload,
    )
    config.memory_probe = lambda: (100 * 1024 * 1024, 1024 * 1024 * 1024)
    rev_draft = _draft_card_entry("reg-rev-bad-avail", _revenue_card_artifact("strat-rev-bad-avail", symbols=symbols))

    with mock.patch.object(rc, "_list_card_admission_drafts", return_value=[rev_draft]), \
         mock.patch.object(rc, "_get_approved_specs_for_strategy", return_value=[]):
        result = run_controller_tick(config=config, state=state, store=state_store, writer=None)

    assert result["reconcile"]["card_admissions"] == []
    assert store.get_admission("tenant-a", "reg-rev-bad-avail") is None
    assert reg_calls == []
    assert result["reconcile"]["card_path"]["held_drafts"] == 1
    assert card_fundamental_coverage_reason(rev_draft, market) == (
        f"needs_data:{MONTHLY}.yoy:coverage=0/2:uncovered=2317.TW,2330.TW"
    )


def test_late_stored_available_time_held_and_subsecond_precision_with_catalogue_floor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    days = _trading_days(10, "2026-06-12")
    assert days[0] == "2026-06-01"
    symbols = ["2317.TW", "2330.TW"]
    _write_listing(tmp_path, symbols)
    dataset = _daily_dataset(symbols, days)
    monkeypatch.setattr(tds, "attest_daily_bars_window", lambda root, sessions, **kw: _attested_owner(sessions))

    # Case 1: 2026-04-30 yoy with stored available_time after June 1 IS start -> stored time preserved, card held.
    late_root = tmp_path / "late"
    _write(
        late_root, MONTHLY, "2026-06-16",
        *[
            _filing(MONTHLY, symbol=sym, event="2026-04-30", available_time="2026-06-15T10:00:00Z",
                    ingest_time="2026-06-16T01:00:00Z", revenue=100, mom=1.0, yoy=12.0)
            for sym in ("2330.TWSE", "2317.TWSE")
        ],
    )
    late_market = tds.market_from_dataset(dataset, root=late_root)
    assert late_market["symbols"]["2330.TW"]["features"]["tw_monthly_revenue.yoy"] == [
        {"event_time": "2026-04-30", "available_time": "2026-06-15T10:00:00Z", "value": 12.0}
    ]
    assert late_market["fundamentals"][MONTHLY]["in_sample_covered_symbols"] == 0

    store = ReplicationAdmissionStore(tmp_path / "adm")
    registrar, reg_calls = _recording_registrar()
    state = ControllerState(
        controller_id="c", controller_name="alpha-replication-controller",
        environment="test", tenant_id="tenant-a", deployment={"git_sha": "sha"},
    )
    state_store = ControllerStateStore(tmp_path / "state.json")
    state_store.save(state)
    resolved_payload = {
        **dataset,
        "snapshot_id": dataset["dataset_id"],
        "compiled_dataset_ref": "gmd-2026-10-30-aaaaaaaaaaaa",
        "candidate_pool_market": late_market,
    }
    config = ReplicationControllerConfig(
        database_url="postgresql://test", registry_url="http://registry.test",
        state_path=tmp_path / "state.json", data_dir=tmp_path / "adm",
        seed_store_path=tmp_path / "none.jsonl", authority=FakeAuthority(),
        admission_store=store,
        card_registrar=registrar,
        card_matcher=lambda e, d: True,
        demands_provider=lambda t: [{"tenant_id": t, "demand_id": "dem-1", "persona_id": "persona-1"}],
        dataset_resolver=lambda b: resolved_payload,
    )
    config.memory_probe = lambda: (100 * 1024 * 1024, 1024 * 1024 * 1024)
    late_draft = _draft_card_entry("reg-rev-late", _revenue_card_artifact("strat-rev-late", symbols=symbols))
    with mock.patch.object(rc, "_list_card_admission_drafts", return_value=[late_draft]), \
         mock.patch.object(rc, "_get_approved_specs_for_strategy", return_value=[]):
        result = run_controller_tick(config=config, state=state, store=state_store, writer=None)
    assert result["reconcile"]["card_admissions"] == []
    assert store.get_admission("tenant-a", "reg-rev-late") is None
    assert reg_calls == []
    assert card_fundamental_coverage_reason(late_draft, late_market) == (
        f"needs_data:{MONTHLY}.yoy:coverage=0/2:uncovered=2317.TW,2330.TW"
    )

    # Case 2: Sub-second stored timestamp (2026-05-17T10:00:00.900Z) preserves precision & is invisible at .100Z;
    # early stored timestamp (2026-05-01T10:00:00Z) retains stricter statutory floor (2026-05-10T10:00:00Z).
    prec_days = _trading_days(12, "2026-05-25")
    prec_dataset = _daily_dataset(symbols, prec_days)
    prec_root = tmp_path / "prec"
    _write(
        prec_root, MONTHLY, "2026-05-18",
        _filing(MONTHLY, symbol="2330.TWSE", event="2026-04-30", available_time="2026-05-17T10:00:00.900Z",
                ingest_time="2026-05-18T01:00:00Z", revenue=100, mom=1.0, yoy=18.0),
        _filing(MONTHLY, symbol="2317.TWSE", event="2026-04-30", available_time="2026-05-01T10:00:00Z",
                ingest_time="2026-05-18T01:00:00Z", revenue=90, mom=0.5, yoy=9.0),
    )
    prec_market = tds.market_from_dataset(prec_dataset, root=prec_root)
    assert prec_market["symbols"]["2330.TW"]["features"]["tw_monthly_revenue.yoy"] == [
        {"event_time": "2026-04-30", "available_time": "2026-05-17T10:00:00.900000Z", "value": 18.0}
    ]
    assert prec_market["symbols"]["2317.TW"]["features"]["tw_monthly_revenue.yoy"] == [
        {"event_time": "2026-04-30", "available_time": "2026-05-10T10:00:00Z", "value": 9.0}
    ]

    daily_rev_art = _screened_card_artifact(
        "strat-pit-rev-prec",
        symbols=symbols,
        inputs=[
            {"name": "close", "dataset": "tw_price_daily", "field": "close", "availability_lag_days": 0},
            {"name": "volume", "dataset": "tw_price_daily", "field": "volume", "availability_lag_days": 0},
            {"name": "rev_yoy", "dataset": MONTHLY, "field": "yoy", "availability_lag_days": 10},
        ],
        screen_steps=[
            {"kind": "rank", "side": "top", "count": {"const_param": "pool_count"},
             "refresh": "daily", "expression": {"ref": "volume"}},
        ],
        signal={"ref": "rev_yoy"},
    )
    f2330 = {**prec_market["symbols"]["2330.TW"]["features"], "volume": [1000.0]}
    for early_dt in ("2026-05-17T10:00:00.100Z", "2026-05-17T10:00:00.899999Z"):
        with pytest.raises(fr.FactorRuleValidationError, match="has no visible observations at decision_time="):
            fr.resolve_point_in_time_inputs(
                daily_rev_art["strategy_logic"], [100.0], features=f2330, decision_time=early_dt
            )
        views_early = cp.evaluate_screened_views(daily_rev_art, prec_market, early_dt)
        assert views_early["2330.TW"]["hold_reason"].startswith("missing_entry_input:")

    member_art, _ = cp._member_artifact(daily_rev_art, "tw_price_daily", None)
    for visible_dt in ("2026-05-17T10:00:00.900Z", "2026-05-17T10:00:00.901Z"):
        resolved = fr.resolve_point_in_time_inputs(
            member_art["strategy_logic"], [100.0], features=f2330, decision_time=visible_dt
        )
        assert resolved["rev_yoy"] == (18.0,)
        views_at = cp.evaluate_screened_views(daily_rev_art, prec_market, visible_dt)
        assert views_at["2330.TW"]["signal"] == pytest.approx(18.0) and views_at["2330.TW"]["action"] == "BUY"

    # 2317 stays invisible before statutory floor 2026-05-10T10:00:00Z despite stored 2026-05-01T10:00:00Z.
    f2317 = {**prec_market["symbols"]["2317.TW"]["features"], "volume": [1000.0]}
    with pytest.raises(fr.FactorRuleValidationError, match="has no visible observations at decision_time="):
        fr.resolve_point_in_time_inputs(
            daily_rev_art["strategy_logic"], [100.0], features=f2317, decision_time="2026-05-09T23:59:59Z"
        )
    resolved_floor = fr.resolve_point_in_time_inputs(
        member_art["strategy_logic"], [100.0], features=f2317, decision_time="2026-05-10T10:00:00Z"
    )
    assert resolved_floor["rev_yoy"] == (9.0,)


def test_corrupt_fundamental_partition_isolated_from_price_only_and_sibling_datasets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import probe_gate_market_fundamentals as probe
    from services.research import governed_market_dataset as gmd

    days = _trading_days(10, "2026-06-12")
    symbols = ["2317.TW", "2330.TW"]
    _write_listing(tmp_path, symbols)
    dataset = _daily_dataset(symbols, days)
    monkeypatch.setattr(tds, "attest_daily_bars_window", lambda root, sessions, **kw: _attested_owner(sessions))

    clean_root = tmp_path / "clean"
    corrupt_root = tmp_path / "corrupt"
    for root_dir in (clean_root, corrupt_root):
        _write(
            root_dir, STATEMENTS, "2026-06-01",
            *[
                _filing(STATEMENTS, symbol=sym, event="2026-03-31", available_time="2026-05-15T10:00:00Z",
                        eps=4.0, gross_margin=0.5, operating_margin=0.4, roe=0.2)
                for sym in ("2330.TWSE", "2317.TWSE")
            ],
        )

    bad_rev = corrupt_root / "normalized" / MONTHLY / "date=2026-06-01" / "run.jsonl.gz"
    bad_rev.parent.mkdir(parents=True, exist_ok=True)
    bad_rev.write_bytes(b"not-a-valid-gzip-stream")

    market_clean = tds.market_from_dataset(dataset, root=clean_root)
    market_corrupt = tds.market_from_dataset(dataset, root=corrupt_root)

    rev_meta = market_corrupt["fundamentals"][MONTHLY]
    assert rev_meta["status"] == "read_error"
    assert isinstance(rev_meta["read_error"], str) and "BadGzipFile" in rev_meta["read_error"]
    assert rev_meta["coverage"] == "0/2"
    assert f"normalized/{MONTHLY}" not in market_corrupt["source_refs"]
    assert not any(
        k.startswith(f"{MONTHLY}.") for sym in symbols for k in (market_corrupt["symbols"][sym].get("features") or {})
    )

    # Sibling fundamental dataset and daily-price-only evaluation remain completely intact.
    stmt_meta = market_corrupt["fundamentals"][QUARTERLY]
    assert stmt_meta["status"] == "ok" and stmt_meta["read_error"] is None and stmt_meta["coverage"] == "2/2"
    assert f"normalized/{STATEMENTS}" in market_corrupt["source_refs"]
    px_art = _price_card_artifact("strat-px-corrupt", symbols=symbols)
    views_clean = cp.evaluate_screened_views(px_art, market_clean, days[-1])
    views_corrupt = cp.evaluate_screened_views(px_art, market_corrupt, days[-1])
    for sym in symbols:
        assert views_clean[sym]["action"] == views_corrupt[sym]["action"]
        assert views_clean[sym]["signal"] == views_corrupt[sym]["signal"]

    # Controller holds the revenue card (with read_error diagnostic on gap) and admits price-only card.
    rev_draft = _draft_card_entry("reg-rev-corrupt", _revenue_card_artifact("strat-rev-corrupt", symbols=symbols))
    px_draft = _draft_card_entry("reg-px-corrupt", px_art)
    gaps = tds.gate_market_fundamental_coverage_gaps(rev_draft["metadata"]["strategy_spec"]["metadata"]["strategy_artifact"]["strategy_logic"]["inputs"], market_corrupt)
    assert len(gaps) == 1 and "BadGzipFile" in gaps[0]["read_error"]

    store = ReplicationAdmissionStore(tmp_path / "adm")
    registrar, reg_calls = _recording_registrar()
    state = ControllerState(
        controller_id="c", controller_name="alpha-replication-controller",
        environment="test", tenant_id="tenant-a", deployment={"git_sha": "sha"},
    )
    state_store = ControllerStateStore(tmp_path / "state.json")
    state_store.save(state)
    resolved_payload = {
        **dataset,
        "snapshot_id": dataset["dataset_id"],
        "compiled_dataset_ref": "gmd-2026-10-30-aaaaaaaaaaaa",
        "candidate_pool_market": market_corrupt,
    }
    config = ReplicationControllerConfig(
        database_url="postgresql://test", registry_url="http://registry.test",
        state_path=tmp_path / "state.json", data_dir=tmp_path / "adm",
        seed_store_path=tmp_path / "none.jsonl", authority=FakeAuthority(),
        admission_store=store,
        card_registrar=registrar,
        card_matcher=lambda e, d: True,
        demands_provider=lambda t: [{"tenant_id": t, "demand_id": "dem-1", "persona_id": "persona-1"}],
        dataset_resolver=lambda b: resolved_payload,
    )
    config.memory_probe = lambda: (100 * 1024 * 1024, 1024 * 1024 * 1024)
    with mock.patch.object(rc, "_list_card_admission_drafts", return_value=[rev_draft, px_draft]), \
         mock.patch.object(rc, "_get_approved_specs_for_strategy", return_value=[]):
        result = run_controller_tick(config=config, state=state, store=state_store, writer=None)
    assert [a["registry_id"] for a in result["reconcile"]["card_admissions"]] == ["reg-px-corrupt"]
    assert store.get_admission("tenant-a", "reg-rev-corrupt") is None
    assert {c["body"]["target_id"] for c in reg_calls if isinstance(c.get("body"), dict) and "target_id" in c["body"]} == {"reg-px-corrupt"}

    cards_file = tmp_path / "cards.json"
    cards_file.write_text(json.dumps({"items": [{"entry": rev_draft}]}), encoding="utf-8")
    with mock.patch.object(gmd, "load_settled_market_dataset", return_value=dataset):
        rc_probe, report_probe = probe.run_probe(store_root=corrupt_root, cards_file=cards_file)
    assert rc_probe == 1
    assert any(err.startswith(f"fundamentals_read_error:{MONTHLY}:") and "BadGzipFile" in err for err in report_probe["errors"])


def test_probe_rejects_held_fundamental_card_without_genuine_coverage_gap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import probe_gate_market_fundamentals as probe
    from services.research import governed_market_dataset as gmd

    days = _trading_days(10, "2026-06-12")
    symbols = sorted(f"{1100 + i}.TW" for i in range(60))
    symbols[0], symbols[1] = "2317.TW", "2330.TW"
    _write_listing(tmp_path, symbols)
    dataset = _daily_dataset(symbols, days)
    monkeypatch.setattr(tds, "attest_daily_bars_window", lambda root, sessions, **kw: _attested_owner(sessions))

    mixed_art = _screened_card_artifact(
        "strat-rev-plus-inst",
        symbols=symbols,
        inputs=[
            {"name": "close", "dataset": "tw_price_daily", "field": "close", "availability_lag_days": 0},
            {"name": "feat_a", "dataset": MONTHLY, "field": "yoy", "availability_lag_days": 10},
            {"name": "feat_b", "dataset": "tw_institutional_flows", "field": "foreign_net_shares", "availability_lag_days": 0},
        ],
        screen_steps=[
            {"kind": "filter", "refresh": "monthly",
             "expression": {"op": "gt", "args": [{"ref": "feat_a"}, {"const_param": "a_min"}]}},
            {"kind": "rank", "side": "top", "count": {"const_param": "pool_count"},
             "refresh": "daily", "expression": {"ref": "feat_b"}},
        ],
        signal={"op": "ts_zscore", "args": [{"ref": "close"}, {"const_param": "w"}]},
        extra_params={"a_min": 0.0},
        extra_controls=[_ctl("a_min", 0.0, -10.0, 10.0, 0.5)],
    )
    cards_file = tmp_path / "cards.json"
    cards_file.write_text(
        json.dumps({"items": [{"entry": _draft_card_entry("reg-rev-plus-inst", mixed_art)}]}),
        encoding="utf-8",
    )

    # Full 60/60 coverage on tw_monthly_revenue.yoy + unsupported tw_institutional_flows -> must exit non-zero!
    full_store = tmp_path / "full"
    _write(
        full_store, MONTHLY, "2026-06-01",
        *[
            _filing(MONTHLY, symbol=sym, event="2026-04-30", available_time="2026-05-10T10:00:00Z",
                    revenue=100, mom=1.0, yoy=15.0)
            for sym in symbols
        ],
    )
    with mock.patch.object(gmd, "load_settled_market_dataset", return_value=dataset):
        rc_full, report_full = probe.run_probe(store_root=full_store, cards_file=cards_file)
    assert rc_full == 1
    assert report_full["summary"]["invalid_verdicts"] == 1
    assert report_full["summary"]["held_cards"] == 0
    assert report_full["cards"][0]["verdict"] == "held"
    assert report_full["cards"][0]["reason"] == "needs_data:tw_institutional_flows"
    assert report_full["cards"][0]["other_unserved_datasets"] == ["tw_institutional_flows"]

    # Partial 2/60 coverage on tw_monthly_revenue.yoy -> genuine coverage gap present, held is valid (exit 0).
    partial_store = tmp_path / "partial"
    _write(
        partial_store, MONTHLY, "2026-06-01",
        *[
            _filing(MONTHLY, symbol=sym, event="2026-04-30", available_time="2026-05-10T10:00:00Z",
                    revenue=100, mom=1.0, yoy=15.0)
            for sym in ("2330.TWSE", "2317.TWSE")
        ],
    )
    with mock.patch.object(gmd, "load_settled_market_dataset", return_value=dataset):
        rc_partial, report_partial = probe.run_probe(store_root=partial_store, cards_file=cards_file)
    assert rc_partial == 0
    assert report_partial["summary"]["invalid_verdicts"] == 0
    assert report_partial["summary"]["held_cards"] == 1
    assert report_partial["cards"][0]["verdict"] == "held"
    assert ":coverage=2/60" in report_partial["cards"][0]["reason"]


def _approved_card_pair_local(
    registry_id: str,
    artifact: dict[str, Any],
    *,
    backtest_dataset: Any = "DEFAULT",
    tenant_id: str = "tenant-a",
) -> tuple[dict[str, Any], dict[str, Any]]:
    payload = _queue_payload(
        tenant_id=tenant_id,
        strategy_spec_id=registry_id,
        strategy_id=artifact["strategy_id"],
    )
    payload["source_kind"] = "card"
    spec = _strategy_spec(strategy_id=artifact["strategy_id"])
    spec["data_dependencies"] = [{"ref": "gmd-2026-10-30-aaaaaaaaaaaa", "kind": "dataset"}]
    meta: dict[str, Any] = {
        "card_wiring": {"status": "gate_ready", "reason": "compiled_rule_bound"},
        "strategy_artifact": artifact,
        "strategy_artifact_checksum": strategy_artifact_checksum(artifact),
    }
    if backtest_dataset == "DEFAULT":
        meta["backtest_dataset"] = {
            "dataset_id": "gmd-2026-10-30-aaaaaaaaaaaa",
            "binding": "governed_reference",
            "scope": "all_governed_tw",
        }
    elif backtest_dataset is not None:
        meta["backtest_dataset"] = backtest_dataset
    spec["metadata"] = meta
    return payload, _registry_entry(payload, spec)


def test_worker_holds_fundamental_card_for_inline_missing_market_and_no_resolver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from services.research.alpha_replication.revalidation_worker import _data_deferral_rank
    from services.research.replication.gate import FamilyTrialCounterStore

    days = _trading_days(10, "2026-06-12")
    symbols = sorted(f"{1100 + i}.TW" for i in range(60))
    symbols[0], symbols[1] = "2317.TW", "2330.TW"
    _write_listing(tmp_path, symbols)
    dataset = _daily_dataset(symbols, days)
    monkeypatch.setattr(tds, "attest_daily_bars_window", lambda root, sessions, **kw: _attested_owner(sessions))

    partial_root = tmp_path / "partial"
    _write(
        partial_root, MONTHLY, "2026-06-01",
        *[
            _filing(MONTHLY, symbol=sym, event="2026-04-30", available_time="2026-05-10T10:00:00Z",
                    revenue=100, mom=1.0, yoy=15.0)
            for sym in ("2330.TWSE", "2317.TWSE")
        ],
    )
    market_partial = tds.market_from_dataset(dataset, root=partial_root)
    inline_partial = {
        **dataset,
        "dataset_id": "gmd-2026-10-30-aaaaaaaaaaaa",
        "snapshot_id": "gmd-2026-10-30-aaaaaaaaaaaa",
        "candidate_pool_market": market_partial,
    }
    inline_no_market = {
        **dataset,
        "dataset_id": "gmd-2026-10-30-aaaaaaaaaaaa",
        "snapshot_id": "gmd-2026-10-30-aaaaaaaaaaaa",
    }

    cases = [
        ("inline_partial", inline_partial, None, f"needs_data:{MONTHLY}.yoy:coverage=2/60:uncovered="),
        ("inline_no_market", inline_no_market, None, "needs_data:instrument_type:listing_unavailable"),
        ("ref_no_resolver", "DEFAULT", None, f"needs_data:{MONTHLY}.yoy:coverage=0/0"),
        ("missing_dataset", None, lambda b: inline_partial, f"needs_data:{MONTHLY}.yoy:coverage=0/0"),
    ]
    mib = 1024 * 1024
    for idx, (label, ds_binding, resolver, expected_prefix) in enumerate(cases):
        case_dir = tmp_path / label
        case_dir.mkdir()
        authority = FakeAuthority()
        queue = AlphaReplicationQueue(case_dir)
        worker = AlphaRevalidationWorker(
            queue,
            case_dir,
            authority=authority,
            registry_url="http://registry.test",
            lease_seconds=300,
            dataset_resolver=resolver,
            memory_probe=lambda: (100 * mib, 1024 * mib),
        )
        worker._backtest_run_store = mock.Mock()
        art = _revenue_card_artifact(f"strat-{label}-{idx}", symbols=symbols)
        payload, reg_entry = _approved_card_pair_local(
            f"reg-{label}-{idx}-1.0.0", art, backtest_dataset=ds_binding
        )
        queue.enqueue(payload)

        bt_calls: list[Any] = []
        gate_calls: list[Any] = []
        with mock.patch.object(worker, "_fetch_strategy_spec_entry", return_value=reg_entry), \
             mock.patch(
                 "services.research.vectorbt.adapter.vectorbt_adapter.run_replication_backtest_protocol",
                 side_effect=lambda **kw: bt_calls.append(kw) or {"backtest_run_id": kw["run_id"]},
             ), \
             mock.patch(
                 "services.research.replication.gate.ReplicationGate.evaluate_candidate",
                 side_effect=lambda *a, **kw: gate_calls.append(a) or FakeGateResponse(passed=False, summary="x"),
             ):
            result = worker.run_once(tenant_id="tenant-a")

        assert authority.tasks == {}, label
        assert authority.runs == {}, label
        assert bt_calls == [], label
        assert gate_calls == [], label
        assert result["card_evaluations"] == 0, label
        assert result["errors"] == [], label
        assert len(result["deferred"]) == 1, label
        assert result["deferred"][0]["reason"].startswith(expected_prefix), (label, result["deferred"][0]["reason"])
        stored = queue.get_entry("tenant-a", payload["strategy_spec_id"])
        assert stored is not None and stored["status"] == "pending", label
        assert stored["attempt_count"] == 0 and stored["deferral_count"] == 1, label
        assert stored["deferred_reason"].startswith(expected_prefix), label
        assert _data_deferral_rank(stored) == 1, label
        assert FamilyTrialCounterStore(case_dir / "family_trial_counts.json").family_total("card-family") == 0, label


def test_needs_data_deferred_card_demotes_allows_price_only_admission_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from services.research.alpha_replication.revalidation_worker import _data_deferral_rank

    days = _trading_days(10, "2026-06-12")
    symbols = sorted(f"{1100 + i}.TW" for i in range(60))
    symbols[0], symbols[1] = "2317.TW", "2330.TW"
    _write_listing(tmp_path, symbols)
    dataset = _daily_dataset(symbols, days)
    monkeypatch.setattr(tds, "attest_daily_bars_window", lambda root, sessions, **kw: _attested_owner(sessions))

    store_dir = tmp_path / "store"
    _write(
        store_dir, MONTHLY, "2026-06-01",
        *[
            _filing(MONTHLY, symbol=sym, event="2026-04-30", available_time="2026-05-10T10:00:00Z",
                    revenue=100, mom=1.0, yoy=15.0)
            for sym in ("2330.TWSE", "2317.TWSE")
        ],
    )
    market_holder: dict[str, Any] = {
        "resolved": {
            **dataset,
            "dataset_id": "gmd-2026-10-30-aaaaaaaaaaaa",
            "snapshot_id": "gmd-2026-10-30-aaaaaaaaaaaa",
            "compiled_dataset_ref": "gmd-2026-10-30-aaaaaaaaaaaa",
            "candidate_pool_market": tds.market_from_dataset(dataset, root=store_dir),
        }
    }

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    authority = FakeAuthority()
    queue = AlphaReplicationQueue(data_dir)
    adm_store = ReplicationAdmissionStore(data_dir)
    registrar, reg_calls = _recording_registrar()
    mib = 1024 * 1024

    rev_art = _revenue_card_artifact("strat-rev-hold", symbols=symbols)
    rev_payload, rev_reg = _approved_card_pair_local("reg-rev-hold-1.0.0", rev_art)
    adm_store.create_admission({
        "tenant_id": "tenant-a",
        "strategy_spec_id": rev_payload["strategy_spec_id"],
        "strategy_id": rev_payload["strategy_id"],
        "spec_version": rev_payload["spec_version"],
        "checksum": rev_payload["checksum"],
        "approval_decision_id": rev_payload["approval_decision_id"],
        "approver": rev_payload["approver"],
        "approved_at": rev_payload["approved_at"],
    })
    queue.enqueue(rev_payload)

    px_art = _price_card_artifact("strat-px-next", symbols=symbols)
    px_draft = _draft_card_entry("reg-px-next-1.0.0", px_art)
    px_payload, px_reg = _approved_card_pair_local("reg-px-next-1.0.0", px_art)
    px_reg["strategy_id"] = px_draft["strategy_id"]
    px_reg["checksum"] = f"sha256:{px_draft['registry_id']}"
    # Align registrar approved entry with px_reg
    px_payload["strategy_id"] = f"strat-{px_draft['registry_id']}"
    px_payload["checksum"] = f"sha256:{px_draft['registry_id']}"
    px_art_aligned = _price_card_artifact(px_payload["strategy_id"], symbols=symbols)
    px_draft = _draft_card_entry("reg-px-next-1.0.0", px_art_aligned)
    px_reg["strategy_id"] = px_payload["strategy_id"]
    px_reg["metadata"]["strategy_spec"]["strategy_id"] = px_payload["strategy_id"]
    px_reg["metadata"]["strategy_spec"]["metadata"]["strategy_artifact"] = px_art_aligned
    px_reg["metadata"]["strategy_spec"]["metadata"]["strategy_artifact_checksum"] = strategy_artifact_checksum(px_art_aligned)

    approved_by_strategy = {
        rev_reg["strategy_id"]: [rev_reg],
        px_reg["strategy_id"]: [px_reg],
    }
    entries_by_spec = {
        rev_reg["registry_id"]: rev_reg,
        px_reg["registry_id"]: px_reg,
    }

    state = ControllerState(
        controller_id="c", controller_name="alpha-replication-controller",
        environment="test", tenant_id="tenant-a", deployment={"git_sha": "sha"},
    )
    state_store = ControllerStateStore(data_dir / "state.json")
    state_store.save(state)
    config = ReplicationControllerConfig(
        database_url="postgresql://test", registry_url="http://registry.test",
        state_path=data_dir / "state.json", data_dir=data_dir,
        seed_store_path=data_dir / "none.jsonl", authority=authority,
        admission_store=adm_store,
        card_registrar=registrar,
        card_matcher=lambda e, d: True,
        demands_provider=lambda t: [{"tenant_id": t, "demand_id": "dem-1", "persona_id": "persona-1"}],
        dataset_resolver=lambda b: market_holder["resolved"],
    )
    config.memory_probe = lambda: (100 * mib, 1024 * mib)

    bt_calls: list[str] = []
    gate_calls: list[str] = []

    def fake_bt(**kw: Any) -> dict[str, Any]:
        bt_calls.append(kw["strategy_artifact"]["strategy_id"])
        return {
            "backtest_run_id": kw["run_id"],
            "strategy_id": kw["strategy_artifact"]["strategy_id"],
            "status": "completed",
            "in_sample": {},
            "out_of_sample": {},
        }

    def fake_gate(gate: Any, req: Any) -> FakeGateResponse:
        gate_calls.append(req.research_handoff["strategy_artifact"]["strategy_id"])
        return FakeGateResponse(passed=False, summary="rejected: oos sharpe")

    draft_lists = [[px_draft], [px_draft], []]
    tick_idx = {"i": 0}

    def next_drafts(*_a: Any, **_kw: Any) -> list[dict[str, Any]]:
        i = tick_idx["i"]
        tick_idx["i"] += 1
        return draft_lists[i] if i < len(draft_lists) else []

    with mock.patch.object(rc, "_list_card_admission_drafts", side_effect=next_drafts), \
         mock.patch.object(rc, "_get_approved_specs_for_strategy", side_effect=lambda _u, sid: approved_by_strategy.get(sid, [])), \
         mock.patch.object(AlphaRevalidationWorker, "_fetch_strategy_spec_entry", side_effect=lambda _self, sid: entries_by_spec[sid], autospec=True), \
         mock.patch("services.research.vectorbt.adapter.vectorbt_adapter.run_replication_backtest_protocol", side_effect=fake_bt), \
         mock.patch("services.research.replication.gate.ReplicationGate.evaluate_candidate", fake_gate), \
         mock.patch("services.research.alpha_replication.revalidation_worker.AlphaRevalidationWorker._new_backtest_run_store", return_value=mock.Mock()):
        # Tick 1: fresh pending fundamentals card keeps admission waiting, then worker defers it on needs_data.
        tick1 = run_controller_tick(config=config, state=state, store=state_store, writer=None)
        assert tick1["reconcile"]["card_admissions"] == [
            {"status": "waiting", "reason": "admitted_card_awaiting_evaluation"}
        ]
        assert bt_calls == [] and gate_calls == []
        rev_row1 = queue.get_entry("tenant-a", rev_reg["registry_id"])
        assert rev_row1 is not None and rev_row1["status"] == "pending"
        assert rev_row1["deferral_count"] == 1 and _data_deferral_rank(rev_row1) == 1
        assert rev_row1["deferred_reason"].startswith(f"needs_data:{MONTHLY}.yoy:coverage=2/60:uncovered=")

        # Non-needs_data deferrals (e.g. memory pressure) still keep admission waiting.
        assert rc._has_waiting_card_for_admission(queue, "tenant-a") is False
        with mock.patch.object(
            queue, "list_all",
            return_value=[{**rev_row1, "deferred_reason": "market_evaluation_over_memory:1+1:2"}],
        ):
            assert rc._has_waiting_card_for_admission(queue, "tenant-a") is True

        # Tick 2: pending needs_data card no longer blocks admission -> price-only draft admitted & evaluated ahead of it.
        tick2 = run_controller_tick(config=config, state=state, store=state_store, writer=None)
        assert [a["registry_id"] for a in tick2["reconcile"]["card_admissions"]] == ["reg-px-next-1.0.0"]
        assert tick2["reconcile"]["card_admissions"][0]["status"] == "admitted"
        assert tick2["reconcile"]["card_evaluations"] == 1
        assert bt_calls == [px_payload["strategy_id"]]
        assert gate_calls == [px_payload["strategy_id"]]
        px_row2 = queue.get_entry("tenant-a", px_reg["registry_id"])
        assert px_row2 is not None and px_row2["status"] == "rejected" and px_row2["attempt_count"] == 1
        rev_row2 = queue.get_entry("tenant-a", rev_reg["registry_id"])
        assert rev_row2 is not None and rev_row2["status"] == "pending" and rev_row2["deferral_count"] == 1

        # Tick 3: after coverage reaches 60/60, the demoted fundamentals card recovers automatically.
        _write(
            store_dir, MONTHLY, "2026-06-01",
            *[
                _filing(MONTHLY, symbol=sym, event="2026-04-30", available_time="2026-05-10T10:00:00Z",
                        revenue=100, mom=1.0, yoy=15.0)
                for sym in symbols
            ],
        )
        market_holder["resolved"] = {
            **dataset,
            "dataset_id": "gmd-2026-10-30-aaaaaaaaaaaa",
            "snapshot_id": "gmd-2026-10-30-aaaaaaaaaaaa",
            "compiled_dataset_ref": "gmd-2026-10-30-aaaaaaaaaaaa",
            "candidate_pool_market": tds.market_from_dataset(dataset, root=store_dir),
        }
        tick3 = run_controller_tick(config=config, state=state, store=state_store, writer=None)
        assert tick3["reconcile"]["card_evaluations"] == 1
        assert bt_calls == [px_payload["strategy_id"], rev_art["strategy_id"]]
        assert gate_calls == [px_payload["strategy_id"], rev_art["strategy_id"]]
        rev_row3 = queue.get_entry("tenant-a", rev_reg["registry_id"])
        assert rev_row3 is not None and rev_row3["status"] == "rejected" and rev_row3["attempt_count"] == 1
        assert "deferred_reason" not in rev_row3


def test_governed_records_boundary_overrides_subset_market_on_admission_and_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from services.research.replication.gate import FamilyTrialCounterStore
    from services.research.vectorbt.adapter.vectorbt_adapter import (
        GovernedVectorbtInputAdapter,
        VectorbtWorkflowError,
        _screened_artifact_replay,
    )

    days = _trading_days(10, "2026-06-12")
    symbols = sorted(f"{1100 + i}.TW" for i in range(60))
    symbols[0], symbols[1] = "2317.TW", "2330.TW"
    _write_listing(tmp_path, symbols)
    uncovered_58 = sorted(s for s in symbols if s not in {"2317.TW", "2330.TW"})
    dataset_60 = _daily_dataset(symbols, days)
    monkeypatch.setattr(tds, "attest_daily_bars_window", lambda root, sessions, **kw: _attested_owner(sessions))

    store_dir = tmp_path / "store"
    _write(
        store_dir, MONTHLY, "2026-06-01",
        *[
            _filing(MONTHLY, symbol=sym, event="2026-04-30", available_time="2026-05-10T10:00:00Z",
                    revenue=100, mom=1.0, yoy=15.0)
            for sym in ("2330.TWSE", "2317.TWSE")
        ],
    )
    subset_market = tds.market_from_dataset(dataset_60, root=store_dir)
    subset_market["symbols"] = {s: subset_market["symbols"][s] for s in ("2317.TW", "2330.TW")}
    mismatched_dataset = {
        **dataset_60,
        "dataset_id": "gmd-2026-10-30-aaaaaaaaaaaa",
        "snapshot_id": "gmd-2026-10-30-aaaaaaaaaaaa",
        "compiled_dataset_ref": "gmd-2026-10-30-aaaaaaaaaaaa",
        "candidate_pool_market": subset_market,
    }
    expected_reason = f"needs_data:{MONTHLY}.yoy:coverage=2/60:uncovered={','.join(uncovered_58)}"

    rev_art_1 = _revenue_card_artifact("strat-rev-mismatch-1", symbols=symbols)
    rev_art_2 = _revenue_card_artifact("strat-rev-mismatch-2", symbols=symbols)
    rev_art_3 = _revenue_card_artifact("strat-rev-mismatch-3", symbols=symbols)
    px_art = _price_card_artifact("strat-px-mismatch", symbols=symbols)
    rev_draft_1 = _draft_card_entry("reg-rev-mismatch-1", rev_art_1)
    rev_draft_2 = _draft_card_entry("reg-rev-mismatch-2", rev_art_2)
    rev_draft_3 = _draft_card_entry("reg-rev-mismatch-3", rev_art_3)
    px_draft = _draft_card_entry("reg-px-mismatch", px_art)

    assert card_fundamental_coverage_reason(rev_draft_1, subset_market, dataset=mismatched_dataset) == expected_reason

    adm_dir = tmp_path / "adm"
    adm_dir.mkdir()
    store = ReplicationAdmissionStore(adm_dir)
    registrar, reg_calls = _recording_registrar()
    state = ControllerState(
        controller_id="c", controller_name="alpha-replication-controller",
        environment="test", tenant_id="tenant-a", deployment={"git_sha": "sha"},
    )
    state_store = ControllerStateStore(adm_dir / "state.json")
    state_store.save(state)
    config = ReplicationControllerConfig(
        database_url="postgresql://test", registry_url="http://registry.test",
        state_path=adm_dir / "state.json", data_dir=adm_dir,
        seed_store_path=adm_dir / "none.jsonl", authority=FakeAuthority(),
        admission_store=store,
        card_registrar=registrar,
        card_matcher=lambda e, d: True,
        demands_provider=lambda t: [{"tenant_id": t, "demand_id": "dem-1", "persona_id": "persona-1"}],
        dataset_resolver=lambda b: mismatched_dataset,
    )
    config.memory_probe = lambda: (100 * 1024 * 1024, 1024 * 1024 * 1024)

    demand = {"tenant_id": "tenant-a", "demand_id": "dem-1", "persona_id": "persona-1"}
    readiness = rc.card_evaluation_readiness(config, reuse_loaded_market=True)
    assert readiness(rev_draft_1, demand) == expected_reason
    assert readiness(rev_draft_2, demand) == expected_reason

    with mock.patch.object(
        rc, "_list_card_admission_drafts", return_value=[rev_draft_1, rev_draft_2, px_draft, rev_draft_3]
    ):
        outcomes = rc._admit_card_specs(config, "tenant-a")
    assert [o["registry_id"] for o in outcomes if o["status"] == "admitted"] == ["reg-px-mismatch"]
    assert store.get_admission("tenant-a", "reg-rev-mismatch-1") is None
    assert store.get_admission("tenant-a", "reg-rev-mismatch-2") is None
    assert store.get_admission("tenant-a", "reg-rev-mismatch-3") is None
    assert {c["body"]["target_id"] for c in reg_calls if isinstance(c.get("body"), dict) and "target_id" in c["body"]} == {
        "reg-px-mismatch"
    }
    snapshot = config.card_draft_holds.snapshot()
    assert snapshot["held_drafts"] == 3
    assert snapshot["missing_datasets"] == {MONTHLY: 3}

    mib = 1024 * 1024
    for mode, ds_binding, resolver in (
        ("resolved", "DEFAULT", lambda b: mismatched_dataset),
        ("inline", mismatched_dataset, None),
    ):
        case_dir = tmp_path / f"worker-{mode}"
        case_dir.mkdir()
        authority = FakeAuthority()
        queue = AlphaReplicationQueue(case_dir)
        worker = AlphaRevalidationWorker(
            queue,
            case_dir,
            authority=authority,
            registry_url="http://registry.test",
            lease_seconds=300,
            dataset_resolver=resolver,
            memory_probe=lambda: (100 * mib, 1024 * mib),
        )
        worker._backtest_run_store = mock.Mock()
        payload, reg_entry = _approved_card_pair_local(
            f"reg-worker-{mode}-1.0.0", rev_art_1, backtest_dataset=ds_binding
        )
        queue.enqueue(payload)
        bt_calls: list[Any] = []
        gate_calls: list[Any] = []
        with mock.patch.object(worker, "_fetch_strategy_spec_entry", return_value=reg_entry), \
             mock.patch(
                 "services.research.vectorbt.adapter.vectorbt_adapter.run_replication_backtest_protocol",
                 side_effect=lambda *a, **kw: bt_calls.append(kw) or run_replication_backtest_protocol(*a, **kw),
             ), \
             mock.patch(
                 "services.research.replication.gate.ReplicationGate.evaluate_candidate",
                 side_effect=lambda *a, **kw: gate_calls.append(a) or FakeGateResponse(passed=False, summary="x"),
             ):
            result = worker.run_once(tenant_id="tenant-a")
        assert authority.tasks == {}, mode
        assert authority.runs == {}, mode
        assert bt_calls == [], mode
        assert gate_calls == [], mode
        assert result["errors"] == [], mode
        assert result["card_evaluations"] == 0, mode
        assert len(result["deferred"]) == 1, mode
        assert result["deferred"][0]["reason"] == expected_reason, mode
        stored = queue.get_entry("tenant-a", payload["strategy_spec_id"])
        assert stored is not None and stored["status"] == "pending", mode
        assert stored["attempt_count"] == 0 and stored["deferral_count"] == 1, mode
        assert stored["deferred_reason"] == expected_reason, mode
        assert FamilyTrialCounterStore(case_dir / "family_trial_counts.json").family_total("card-family") == 0, mode

    # Strict replay guard remains enforced: records (60) != candidate_pool_market symbols (2) refuses.
    long_days = _trading_days(30, "2026-06-12")
    long_mismatched = {
        **_daily_dataset(symbols, long_days),
        "strategy_id": rev_art_1["strategy_id"],
        "candidate_pool_market": subset_market,
    }
    prepared = GovernedVectorbtInputAdapter().prepare(long_mismatched)
    with pytest.raises(VectorbtWorkflowError, match="screen backtest records must cover the complete governed market"):
        _screened_artifact_replay(prepared, rev_art_1)


def test_governed_records_earlier_is_start_overrides_later_market_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    symbols = ["2317.TW", "2330.TW"]
    _write_listing(tmp_path, symbols)
    early_days = _trading_days(10, "2026-06-12")  # starts 2026-06-01
    late_days = _trading_days(10, "2026-06-26")   # starts 2026-06-15
    assert early_days[0] == "2026-06-01" and late_days[0] == "2026-06-15"

    early_dataset = _daily_dataset(symbols, early_days)
    late_dataset = _daily_dataset(symbols, late_days)
    monkeypatch.setattr(tds, "attest_daily_bars_window", lambda root, sessions, **kw: _attested_owner(sessions))

    store_dir = tmp_path / "store"
    _write(
        store_dir, MONTHLY, "2026-06-11",
        *[
            _filing(MONTHLY, symbol=sym, event="2026-05-31", available_time="2026-06-10T10:00:00Z",
                    revenue=100, mom=1.0, yoy=15.0)
            for sym in ("2330.TWSE", "2317.TWSE")
        ],
    )
    late_market = tds.market_from_dataset(late_dataset, root=store_dir)
    mismatched_dataset = {
        **early_dataset,
        "dataset_id": "gmd-2026-10-30-aaaaaaaaaaaa",
        "snapshot_id": "gmd-2026-10-30-aaaaaaaaaaaa",
        "compiled_dataset_ref": "gmd-2026-10-30-aaaaaaaaaaaa",
        "candidate_pool_market": late_market,
    }
    expected_reason = f"needs_data:{MONTHLY}.yoy:coverage=0/2:uncovered=2317.TW,2330.TW"
    rev_art_1 = _revenue_card_artifact("strat-late-1", symbols=symbols)
    rev_art_2 = _revenue_card_artifact("strat-late-2", symbols=symbols)
    rev_draft_1 = _draft_card_entry("reg-late-1", rev_art_1)
    rev_draft_2 = _draft_card_entry("reg-late-2", rev_art_2)

    assert card_fundamental_coverage_reason(rev_draft_1, late_market, dataset=mismatched_dataset) == expected_reason

    adm_dir = tmp_path / "adm"
    adm_dir.mkdir()
    store = ReplicationAdmissionStore(adm_dir)
    registrar, reg_calls = _recording_registrar()
    state_store = ControllerStateStore(adm_dir / "state.json")
    config = ReplicationControllerConfig(
        database_url="postgresql://test", registry_url="http://registry.test",
        state_path=adm_dir / "state.json", data_dir=adm_dir,
        seed_store_path=adm_dir / "none.jsonl", authority=FakeAuthority(),
        admission_store=store,
        card_registrar=registrar,
        card_matcher=lambda e, d: True,
        demands_provider=lambda t: [{"tenant_id": t, "demand_id": "dem-1", "persona_id": "persona-1"}],
        dataset_resolver=lambda b: mismatched_dataset,
    )
    config.memory_probe = lambda: (100 * 1024 * 1024, 1024 * 1024 * 1024)
    demand = {"tenant_id": "tenant-a", "demand_id": "dem-1", "persona_id": "persona-1"}
    readiness = rc.card_evaluation_readiness(config, reuse_loaded_market=True)
    assert readiness(rev_draft_1, demand) == expected_reason
    assert readiness(rev_draft_2, demand) == expected_reason
    with mock.patch.object(rc, "_list_card_admission_drafts", return_value=[rev_draft_1, rev_draft_2]):
        outcomes = rc._admit_card_specs(config, "tenant-a")
    assert outcomes == []
    assert reg_calls == []
    assert store.list_admissions() == []

    mib = 1024 * 1024
    for mode, ds_binding, resolver in (
        ("resolved", "DEFAULT", lambda b: mismatched_dataset),
        ("inline", mismatched_dataset, None),
    ):
        case_dir = tmp_path / f"late-{mode}"
        case_dir.mkdir()
        authority = FakeAuthority()
        queue = AlphaReplicationQueue(case_dir)
        worker = AlphaRevalidationWorker(
            queue, case_dir, authority=authority, registry_url="http://registry.test",
            lease_seconds=300, dataset_resolver=resolver,
            memory_probe=lambda: (100 * mib, 1024 * mib),
        )
        worker._backtest_run_store = mock.Mock()
        payload, reg_entry = _approved_card_pair_local(
            f"reg-late-{mode}-1.0.0", rev_art_1, backtest_dataset=ds_binding
        )
        queue.enqueue(payload)
        bt_calls: list[Any] = []
        gate_calls: list[Any] = []
        with mock.patch.object(worker, "_fetch_strategy_spec_entry", return_value=reg_entry), \
             mock.patch(
                 "services.research.vectorbt.adapter.vectorbt_adapter.run_replication_backtest_protocol",
                 side_effect=lambda *a, **kw: bt_calls.append(kw) or run_replication_backtest_protocol(*a, **kw),
             ), \
             mock.patch(
                 "services.research.replication.gate.ReplicationGate.evaluate_candidate",
                 side_effect=lambda *a, **kw: gate_calls.append(a) or FakeGateResponse(passed=False, summary="x"),
             ):
            result = worker.run_once(tenant_id="tenant-a")
        assert authority.tasks == {}, mode
        assert authority.runs == {}, mode
        assert bt_calls == [], mode
        assert gate_calls == [], mode
        assert result["deferred"][0]["reason"] == expected_reason, mode


def test_card_spec_admission_owner_default_readiness_none_fails_closed_for_fundamentals_only(
    tmp_path: Path,
) -> None:
    store = ReplicationAdmissionStore(tmp_path)
    registrar, reg_calls = _recording_registrar()
    owner = CardSpecAdmissionOwner(
        registrar=registrar,
        store=store,
        matcher=lambda e, d: True,
    )
    demands = [{"tenant_id": "tenant-a", "demand_id": "dem-1", "persona_id": "persona-1"}]

    rev_entry = _draft_card_entry("reg-no-readiness-rev", _revenue_card_artifact("strat-no-readiness-rev"))
    rev_out = owner.admit(rev_entry, demands)
    assert rev_out == {
        "status": "draft",
        "reason": f"needs_data:{MONTHLY}.yoy:coverage=0/0",
        "registry_id": "reg-no-readiness-rev",
    }
    assert reg_calls == []
    assert store.list_admissions() == []

    stmt_entry = _draft_card_entry("reg-no-readiness-stmt", _statements_card_artifact("strat-no-readiness-stmt"))
    stmt_out = owner.admit(stmt_entry, demands)
    assert stmt_out == {
        "status": "draft",
        "reason": f"needs_data:{QUARTERLY}.eps:coverage=0/0",
        "registry_id": "reg-no-readiness-stmt",
    }
    assert reg_calls == []
    assert store.list_admissions() == []

    px_entry = _draft_card_entry("reg-no-readiness-px", _price_card_artifact("strat-no-readiness-px"))
    px_out = owner.admit(px_entry, demands)
    assert px_out["status"] == "admitted"
    assert px_out["newly_admitted"] is True
    assert store.get_admission("tenant-a", "reg-no-readiness-px") is not None
    assert len(reg_calls) > 0


def test_probe_registry_discovery_candidates_includes_draft_and_approved_and_fails_incomplete_paging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import urllib.parse
    import urllib.request

    from scripts import probe_gate_market_fundamentals as probe
    from services.registry.models import (
        BUILTIN_TENANT,
        ArtifactState,
        ArtifactType,
        Lineage,
        RegistryEntry,
        StorageBackend,
        StorageRef,
    )
    from services.registry.split_api import RegistryService
    from services.registry.storage import RegistryStore
    from services.research import governed_market_dataset as gmd

    days = _trading_days(10, "2026-06-12")
    symbols = sorted(f"{1100 + i}.TW" for i in range(60))
    symbols[0], symbols[1] = "2317.TW", "2330.TW"
    _write_listing(tmp_path, symbols)
    dataset = _daily_dataset(symbols, days)
    monkeypatch.setattr(tds, "attest_daily_bars_window", lambda root, sessions, **kw: _attested_owner(sessions))

    store_dir = tmp_path / "store"
    _write(
        store_dir, MONTHLY, "2026-06-01",
        *[
            _filing(MONTHLY, symbol=sym, event="2026-04-30", available_time="2026-05-10T10:00:00Z",
                    revenue=100, mom=1.0, yoy=15.0)
            for sym in ("2330.TWSE", "2317.TWSE")
        ],
    )
    _write(
        store_dir, STATEMENTS, "2026-06-01",
        *[
            _filing(STATEMENTS, symbol=sym, event="2026-03-31", available_time="2026-05-15T10:00:00Z", eps=5.0)
            for sym in ("2330.TWSE", "2317.TWSE")
        ],
    )

    def _make_reg_entry(
        registry_id: str,
        *,
        tenant_id: str,
        owner_tenant: str,
        artifact_type: ArtifactType = ArtifactType.STRATEGY_SPEC,
        artifact_state: ArtifactState = ArtifactState.DRAFT,
        artifact: dict[str, Any] | None = None,
        wiring_status: str = "gate_ready",
        metadata_override: Any = ...,
    ) -> RegistryEntry:
        strategy_id = artifact["strategy_id"] if artifact is not None else f"strat-{registry_id}"
        if metadata_override is not ...:
            metadata = metadata_override
        else:
            spec = _strategy_spec(strategy_id=strategy_id)
            spec["data_dependencies"] = [{"ref": "gmd-2026-10-30-aaaaaaaaaaaa", "kind": "dataset"}]
            spec["metadata"] = {
                "card_wiring": {"status": wiring_status, "reason": "compiled_rule_bound"},
                **(
                    {
                        "strategy_artifact": artifact,
                        "strategy_artifact_checksum": strategy_artifact_checksum(artifact),
                    }
                    if artifact is not None
                    else {}
                ),
            }
            metadata = {"tenant_id": tenant_id, "strategy_spec": spec}
        return RegistryEntry(
            registry_id=registry_id,
            artifact_type=artifact_type,
            strategy_id=strategy_id,
            version="1.0.0",
            artifact_state=artifact_state,
            lineage=Lineage(source_run_ids=[f"run-{registry_id}"]),
            storage_ref=StorageRef(backend=StorageBackend.INLINE, path="$.entry.metadata.strategy_spec"),
            checksum=f"sha256:{registry_id}",
            metadata=metadata,
            owner_tenant=owner_tenant,
        )

    reg_store = RegistryStore()
    entries = [
        _make_reg_entry(
            "reg-01-draft-rev",
            tenant_id="tenant-a",
            owner_tenant="tenant-a",
            artifact_state=ArtifactState.DRAFT,
            artifact=_revenue_card_artifact("strat-01-draft-rev", symbols=symbols),
        ),
        _make_reg_entry(
            "reg-02-approved-rev",
            tenant_id="tenant-a",
            owner_tenant="tenant-a",
            artifact_state=ArtifactState.APPROVED,
            artifact=_revenue_card_artifact("strat-02-approved-rev", symbols=symbols),
        ),
        _make_reg_entry(
            "reg-03-candidate-stmt",
            tenant_id="tenant-a",
            owner_tenant="tenant-a",
            artifact_state=ArtifactState.CANDIDATE,
            artifact=_statements_card_artifact("strat-03-candidate-stmt", symbols=symbols),
        ),
        _make_reg_entry(
            "reg-04-draft-px",
            tenant_id="tenant-a",
            owner_tenant="tenant-a",
            artifact_state=ArtifactState.DRAFT,
            artifact=_price_card_artifact("strat-04-draft-px", symbols=symbols),
        ),
        _make_reg_entry(
            "reg-05-retired-rev",
            tenant_id="tenant-a",
            owner_tenant="tenant-a",
            artifact_state=ArtifactState.RETIRED,
            artifact=_revenue_card_artifact("strat-05-retired-rev", symbols=symbols),
        ),
        _make_reg_entry(
            "reg-06-research-only",
            tenant_id="tenant-a",
            owner_tenant="tenant-a",
            artifact_state=ArtifactState.DRAFT,
            artifact=_revenue_card_artifact("strat-06-research-only", symbols=symbols),
            wiring_status="research_only_draft",
        ),
        _make_reg_entry(
            "reg-07-builtin-rev",
            tenant_id=BUILTIN_TENANT,
            owner_tenant=BUILTIN_TENANT,
            artifact_state=ArtifactState.APPROVED,
            artifact=_revenue_card_artifact("strat-07-builtin-rev", symbols=symbols),
        ),
        _make_reg_entry(
            "reg-08-other-tenant-rev",
            tenant_id="tenant-b",
            owner_tenant="tenant-b",
            artifact_state=ArtifactState.DRAFT,
            artifact=_revenue_card_artifact("strat-08-other-tenant-rev", symbols=symbols),
        ),
        _make_reg_entry(
            "reg-09-no-meta",
            tenant_id="tenant-a",
            owner_tenant="tenant-a",
            artifact_state=ArtifactState.DRAFT,
            metadata_override=None,
        ),
        _make_reg_entry(
            "reg-10-bundle",
            tenant_id="tenant-a",
            owner_tenant="tenant-a",
            artifact_type=ArtifactType.EXECUTION_BUNDLE,
            artifact_state=ArtifactState.DRAFT,
            artifact=_revenue_card_artifact("strat-10-bundle", symbols=symbols),
        ),
    ]
    for e in entries:
        reg_store.put(e)
    reg_service = RegistryService(reg_store)

    class _FakeResp:
        def __init__(self, payload: dict[str, Any]) -> None:
            self._raw = json.dumps(payload).encode("utf-8")

        def read(self) -> bytes:
            return self._raw

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *_a: Any) -> bool:
            return False

    seen_requests: list[dict[str, Any]] = []

    def _mock_urlopen(req: Any, timeout: float = 15) -> _FakeResp:
        parsed = urllib.parse.urlsplit(req.full_url)
        qs = urllib.parse.parse_qs(parsed.query)
        headers = {k.lower(): v for k, v in req.header_items()}
        seen_requests.append({"path": parsed.path, "qs": qs, "headers": headers})
        assert parsed.path == "/api/registry/strategy-specs"
        assert qs.get("view") == ["discovery_candidates"]
        req_tenant = qs["tenant_id"][0]
        assert headers.get("x-tenant-id") == req_tenant
        assert headers.get("authorization") == "Bearer test-token"
        page_payload = reg_service.discovery_candidate_page(
            visible_tenants=frozenset({req_tenant, BUILTIN_TENANT}),
            tenant_id=req_tenant,
            page_size=int(qs["page_size"][0]),
            page_token=qs["page_token"][0] if "page_token" in qs else None,
        )
        # Confirm real discovery_candidates projection omits artifact_type.
        for item in page_payload["items"]:
            assert "artifact_type" not in item["entry"]
        return _FakeResp(page_payload)

    env = {"PANTHEON_REGISTRY_SERVICE_TOKEN": "test-token"}
    with mock.patch.object(gmd, "load_settled_market_dataset", return_value=dataset), \
         mock.patch.object(urllib.request, "urlopen", side_effect=_mock_urlopen):
        rc_held, report_held = probe.run_probe(
            store_root=store_dir,
            registry_url="http://registry.test",
            tenant_id="tenant-a",
            env=env,
            page_size=2,
        )

    assert len(seen_requests) >= 3  # multi-page walk over tenant-a + builtin rows
    assert rc_held == 0
    assert report_held["summary"] == {
        "gate_ready_total": 4,
        "fundamental_cards": 3,
        "served_cards": 0,
        "held_cards": 3,
        "invalid_verdicts": 0,
    }
    assert [c["registry_id"] for c in report_held["cards"]] == [
        "reg-01-draft-rev",
        "reg-02-approved-rev",
        "reg-03-candidate-stmt",
    ]
    assert all(c["verdict"] == "held" and ":coverage=2/60:" in c["reason"] for c in report_held["cards"])

    # Cover all 60 symbols on both datasets -> draft, candidate, and approved all served.
    _write(
        store_dir, MONTHLY, "2026-06-01",
        *[
            _filing(MONTHLY, symbol=sym, event="2026-04-30", available_time="2026-05-10T10:00:00Z",
                    revenue=100, mom=1.0, yoy=15.0)
            for sym in symbols
        ],
    )
    _write(
        store_dir, STATEMENTS, "2026-06-01",
        *[
            _filing(STATEMENTS, symbol=sym, event="2026-03-31", available_time="2026-05-15T10:00:00Z", eps=5.0)
            for sym in symbols
        ],
    )
    with mock.patch.object(gmd, "load_settled_market_dataset", return_value=dataset), \
         mock.patch.object(urllib.request, "urlopen", side_effect=_mock_urlopen):
        rc_served, report_served = probe.run_probe(
            store_root=store_dir,
            registry_url="http://registry.test",
            tenant_id="tenant-a",
            env=env,
            page_size=2,
        )
    assert rc_served == 0
    assert report_served["summary"] == {
        "gate_ready_total": 4,
        "fundamental_cards": 3,
        "served_cards": 3,
        "held_cards": 0,
        "invalid_verdicts": 0,
    }
    assert [c["registry_id"] for c in report_served["cards"]] == [
        "reg-01-draft-rev",
        "reg-02-approved-rev",
        "reg-03-candidate-stmt",
    ]
    assert all(c["verdict"] == "served" and c["reason"] is None for c in report_served["cards"])

    # Incomplete paging: hitting max_pages before next_page_token is None fails closed.
    with mock.patch.object(gmd, "load_settled_market_dataset", return_value=dataset), \
         mock.patch.object(urllib.request, "urlopen", side_effect=_mock_urlopen):
        rc_max, report_max = probe.run_probe(
            store_root=store_dir,
            registry_url="http://registry.test",
            tenant_id="tenant-a",
            env=env,
            page_size=2,
            max_pages=2,
        )
    assert rc_max == 1
    assert report_max["errors"] == ["registry_paging_incomplete:max_pages_exceeded:2"]

    # Incomplete paging: repeated cursor token fails closed.
    seen_tok: list[str | None] = []

    def _repeated_cursor(req: Any, timeout: float = 15) -> _FakeResp:
        parsed = urllib.parse.urlsplit(req.full_url)
        qs = urllib.parse.parse_qs(parsed.query)
        page_payload = reg_service.discovery_candidate_page(
            visible_tenants=frozenset({"tenant-a", BUILTIN_TENANT}),
            tenant_id="tenant-a",
            page_size=2,
            page_token=qs["page_token"][0] if "page_token" in qs else None,
        )
        if not seen_tok:
            seen_tok.append(page_payload["next_page_token"])
        else:
            page_payload["next_page_token"] = seen_tok[0]
        return _FakeResp(page_payload)

    with mock.patch.object(gmd, "load_settled_market_dataset", return_value=dataset), \
         mock.patch.object(urllib.request, "urlopen", side_effect=_repeated_cursor):
        rc_rep, report_rep = probe.run_probe(
            store_root=store_dir,
            registry_url="http://registry.test",
            tenant_id="tenant-a",
            env=env,
            page_size=2,
        )
    assert rc_rep == 1
    assert report_rep["errors"] == ["registry_paging_incomplete:repeated_page_token"]

    # Incomplete paging: transport error on page 2 fails closed.
    call_count = {"n": 0}

    def _fail_page_two(req: Any, timeout: float = 15) -> _FakeResp:
        call_count["n"] += 1
        if call_count["n"] >= 2:
            raise OSError("connection reset on page 2")
        return _mock_urlopen(req, timeout=timeout)

    with mock.patch.object(gmd, "load_settled_market_dataset", return_value=dataset), \
         mock.patch.object(urllib.request, "urlopen", side_effect=_fail_page_two):
        rc_err, report_err = probe.run_probe(
            store_root=store_dir,
            registry_url="http://registry.test",
            tenant_id="tenant-a",
            env=env,
            page_size=2,
        )
    assert rc_err == 1
    assert any(err.startswith("registry_read_failed:OSError:") for err in report_err["errors"])


def test_multi_dataset_coverage_hold_tallies_each_dataset_once_in_both_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from services.research.alpha_replication.admission import needs_data_missing_datasets

    assert needs_data_missing_datasets(
        f"needs_data:{MONTHLY}.yoy:coverage=2/60:uncovered=1100.TW; "
        f"{QUARTERLY}.eps:coverage=2/60:uncovered=1100.TW"
    ) == [MONTHLY, QUARTERLY]
    assert needs_data_missing_datasets(
        f"needs_data:{MONTHLY}.yoy:coverage=2/60:uncovered=1100.TW; "
        f"{QUARTERLY}.eps:coverage=2/60:uncovered=1100.TW; "
        f"{QUARTERLY}.roe:coverage=2/60:uncovered=1100.TW"
    ) == [MONTHLY, QUARTERLY]
    assert needs_data_missing_datasets("needs_data:tw_institutional_flows,tw_margin_transactions") == [
        "tw_institutional_flows",
        "tw_margin_transactions",
    ]
    assert needs_data_missing_datasets(
        f"needs_data:tw_institutional_flows; {MONTHLY}.yoy:coverage=2/60:uncovered=1100.TW; "
        f"needs_data:{QUARTERLY}.eps:coverage=2/60:uncovered=1100.TW"
    ) == ["tw_institutional_flows", MONTHLY, QUARTERLY]
    assert needs_data_missing_datasets("no_open_demand_match") == []

    days = _trading_days(10, "2026-06-12")
    symbols = sorted(f"{1100 + i}.TW" for i in range(60))
    symbols[0], symbols[1] = "2317.TW", "2330.TW"
    _write_listing(tmp_path, symbols)
    dataset = _daily_dataset(symbols, days)
    monkeypatch.setattr(tds, "attest_daily_bars_window", lambda root, sessions, **kw: _attested_owner(sessions))

    store_dir = tmp_path / "store"
    _write(
        store_dir, MONTHLY, "2026-06-01",
        *[
            _filing(MONTHLY, symbol=sym, event="2026-04-30", available_time="2026-05-10T10:00:00Z",
                    revenue=100, mom=1.0, yoy=15.0)
            for sym in ("2330.TWSE", "2317.TWSE")
        ],
    )
    _write(
        store_dir, STATEMENTS, "2026-06-01",
        *[
            _filing(STATEMENTS, symbol=sym, event="2026-03-31", available_time="2026-05-15T10:00:00Z",
                    eps=5.0, roe=12.0)
            for sym in ("2330.TWSE", "2317.TWSE")
        ],
    )
    market_partial = tds.market_from_dataset(dataset, root=store_dir)
    resolved_payload = {
        **dataset,
        "dataset_id": "gmd-2026-10-30-aaaaaaaaaaaa",
        "snapshot_id": "gmd-2026-10-30-aaaaaaaaaaaa",
        "compiled_dataset_ref": "gmd-2026-10-30-aaaaaaaaaaaa",
        "candidate_pool_market": market_partial,
    }

    def _multi_fund_artifact(strategy_id: str) -> dict[str, Any]:
        return _screened_card_artifact(
            strategy_id,
            symbols=symbols,
            inputs=[
                {"name": "close", "dataset": "tw_price_daily", "field": "close", "availability_lag_days": 0},
                {"name": "rev_yoy", "dataset": MONTHLY, "field": "yoy", "availability_lag_days": 10},
                {"name": "eps_val", "dataset": QUARTERLY, "field": "eps", "availability_lag_days": 45},
                {"name": "roe_val", "dataset": QUARTERLY, "field": "roe", "availability_lag_days": 45},
            ],
            screen_steps=[
                {"kind": "filter", "refresh": "monthly",
                 "expression": {"op": "gt", "args": [{"ref": "rev_yoy"}, {"const_param": "rev_min"}]}},
                {"kind": "filter", "refresh": "quarterly",
                 "expression": {"op": "gt", "args": [{"ref": "eps_val"}, {"const_param": "eps_min"}]}},
                {"kind": "rank", "side": "top", "count": {"const_param": "pool_count"},
                 "refresh": "quarterly", "expression": {"ref": "roe_val"}},
            ],
            signal={"op": "ts_zscore", "args": [{"ref": "close"}, {"const_param": "w"}]},
            extra_params={"rev_min": 0.0, "eps_min": 0.0},
            extra_controls=[
                _ctl("rev_min", 0.0, -10.0, 10.0, 0.5),
                _ctl("eps_min", 0.0, -10.0, 100.0, 0.5),
            ],
        )

    multi_draft_1 = _draft_card_entry("reg-multi-1", _multi_fund_artifact("strat-multi-1"))
    multi_draft_2 = _draft_card_entry("reg-multi-2", _multi_fund_artifact("strat-multi-2"))
    px_draft = _draft_card_entry("reg-px-multi", _price_card_artifact("strat-px-multi", symbols=symbols))

    adm_dir_1 = tmp_path / "adm1"
    adm_dir_1.mkdir()
    store_1 = ReplicationAdmissionStore(adm_dir_1)
    registrar_1, reg_calls_1 = _recording_registrar()
    state_store_1 = ControllerStateStore(adm_dir_1 / "state.json")
    config_1 = ReplicationControllerConfig(
        database_url="postgresql://test", registry_url="http://registry.test",
        state_path=adm_dir_1 / "state.json", data_dir=adm_dir_1,
        seed_store_path=adm_dir_1 / "none.jsonl", authority=FakeAuthority(),
        admission_store=store_1,
        card_registrar=registrar_1,
        card_matcher=lambda e, d: True,
        demands_provider=lambda t: [{"tenant_id": t, "demand_id": "dem-1", "persona_id": "persona-1"}],
        dataset_resolver=lambda b: resolved_payload,
    )
    config_1.memory_probe = lambda: (100 * 1024 * 1024, 1024 * 1024 * 1024)
    with mock.patch.object(rc, "_list_card_admission_drafts", return_value=[multi_draft_1]):
        outcomes_1 = rc._admit_card_specs(config_1, "tenant-a")
    assert outcomes_1 == []
    assert reg_calls_1 == []
    assert store_1.list_admissions() == []
    snap_1 = config_1.card_draft_holds.snapshot()
    assert snap_1 == {"held_drafts": 1, "missing_datasets": {MONTHLY: 1, QUARTERLY: 1}}
    assert "needs_data" not in snap_1["missing_datasets"]

    # Both tally paths in one pass: multi_draft_1 (admission loop) + px_draft (admitted, stops admitting) +
    # multi_draft_2 (post-stop structured gap tally).
    adm_dir_2 = tmp_path / "adm2"
    adm_dir_2.mkdir()
    store_2 = ReplicationAdmissionStore(adm_dir_2)
    registrar_2, reg_calls_2 = _recording_registrar()
    ControllerStateStore(adm_dir_2 / "state.json")
    config_2 = ReplicationControllerConfig(
        database_url="postgresql://test", registry_url="http://registry.test",
        state_path=adm_dir_2 / "state.json", data_dir=adm_dir_2,
        seed_store_path=adm_dir_2 / "none.jsonl", authority=FakeAuthority(),
        admission_store=store_2,
        card_registrar=registrar_2,
        card_matcher=lambda e, d: True,
        demands_provider=lambda t: [{"tenant_id": t, "demand_id": "dem-1", "persona_id": "persona-1"}],
        dataset_resolver=lambda b: resolved_payload,
    )
    config_2.memory_probe = lambda: (100 * 1024 * 1024, 1024 * 1024 * 1024)
    with mock.patch.object(
        rc, "_list_card_admission_drafts", return_value=[multi_draft_1, px_draft, multi_draft_2]
    ):
        outcomes_2 = rc._admit_card_specs(config_2, "tenant-a")
    assert [o["registry_id"] for o in outcomes_2 if o["status"] == "admitted"] == ["reg-px-multi"]
    assert store_2.get_admission("tenant-a", "reg-multi-1") is None
    assert store_2.get_admission("tenant-a", "reg-multi-2") is None
    assert {c["body"]["target_id"] for c in reg_calls_2 if isinstance(c.get("body"), dict) and "target_id" in c["body"]} == {
        "reg-px-multi"
    }
    snap_2 = config_2.card_draft_holds.snapshot()
    assert snap_2 == {"held_drafts": 2, "missing_datasets": {MONTHLY: 2, QUARTERLY: 2}}
    assert "needs_data" not in snap_2["missing_datasets"]


def test_non_card_factor_rule_inline_features_by_instrument_and_resolver_preserved(
    tmp_path: Path,
) -> None:
    import copy

    from services.registry.test_factor_rule import _sample_factor_rule_artifact
    from services.research.alpha_replication.revalidation_worker import EvaluationDeferred
    from services.research.tests.test_card_gate_evaluation_ready import Probe
    from services.research.vectorbt.adapter.vectorbt_adapter import build_governed_tw_replication_dataset

    art = copy.deepcopy(_sample_factor_rule_artifact())
    art["parameters"]["symbols"] = ["2330.TW"]
    assert "screen" not in art["strategy_logic"]

    dataset = build_governed_tw_replication_dataset(
        strategy_id=art["strategy_id"],
        trading_days=756,
    )
    assert "candidate_pool_market" not in dataset
    instruments = sorted({str(rec["instrument"]) for rec in dataset["records"]})
    assert instruments == ["0050.TWSE", "2330.TWSE"]

    monthly_obs: list[dict[str, Any]] = []
    year, month = 2022, 1
    for idx in range(38):
        next_y, next_m = (year + 1, 1) if month == 12 else (year, month + 1)
        month_end = date(next_y, next_m, 1) - timedelta(days=1)
        avail = datetime(next_y, next_m, 10, 10, 0, tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
        monthly_obs.append(
            {
                "event_time": month_end.isoformat(),
                "available_time": avail,
                "value": round(8.0 + (idx % 7) * 3.0 + idx * 0.2, 4),
            }
        )
        year, month = next_y, next_m
    dataset["features_by_instrument"] = {
        inst: {f"{MONTHLY}.yoy": list(monthly_obs)}
        for inst in instruments
    }

    pit_days, pit_bars, details = _measure_pit_history(dataset, art)
    assert pit_days >= 700 and pit_bars == 756, (pit_days, pit_bars, details)

    bt = run_replication_backtest_protocol(dataset, art, run_id="bt-non-card-inline")
    assert bt["status"] == "completed", bt
    assert bt["history_check"]["sufficient"] is True

    mib = 1024 * 1024
    authority = FakeAuthority()
    queue = AlphaReplicationQueue(tmp_path)
    worker = AlphaRevalidationWorker(
        queue,
        tmp_path,
        authority=authority,
        registry_url="http://registry.test",
        lease_seconds=300,
        dataset_resolver=None,
        memory_probe=lambda: (100 * mib, 1024 * mib),
    )
    worker._backtest_run_store = mock.Mock()

    payload = _queue_payload(
        strategy_spec_id="reg-non-card-inline-1.0.0",
        strategy_id=art["strategy_id"],
    )
    payload["source_kind"] = "spec"
    spec = _strategy_spec(strategy_id=art["strategy_id"])
    spec["data_dependencies"] = [{"ref": dataset["dataset_id"], "kind": "dataset"}]
    spec["metadata"] = {
        "strategy_artifact": art,
        "strategy_artifact_checksum": strategy_artifact_checksum(art),
        "backtest_dataset": dataset,
    }
    reg_entry = _registry_entry(payload, spec)
    queue.enqueue(payload)

    pr = Probe(tmp_path, {payload["strategy_spec_id"]: reg_entry})
    tick1 = pr.run(worker, tenant="tenant-a")
    assert tick1["deferred"] == []
    assert tick1["errors"] == []
    assert len(pr.protocol_datasets) == 1
    assert len(pr.gate_requests) == 1
    stored = queue.get_entry("tenant-a", payload["strategy_spec_id"])
    assert stored is not None and stored["attempt_count"] == 1 and stored["status"] != "pending"

    # Direct _lift_card_inputs checks: non-card resolver receives no strategy_inputs and needs no candidate_pool_market;
    # non-card with resolver=None pops reference backtest_dataset without NeedsData deferral;
    # card spec retains strategy_inputs forwarding and missing-market deferral.
    seen_bindings: list[dict[str, Any]] = []

    def _recording_resolver(binding: dict[str, Any]) -> dict[str, Any]:
        seen_bindings.append(dict(binding))
        return dataset

    resolver_worker = AlphaRevalidationWorker(
        queue,
        tmp_path,
        authority=authority,
        registry_url="http://registry.test",
        lease_seconds=300,
        dataset_resolver=_recording_resolver,
        memory_probe=lambda: (100 * mib, 1024 * mib),
    )
    non_card_ref_spec = _strategy_spec(strategy_id=art["strategy_id"])
    non_card_ref_spec["data_dependencies"] = [{"ref": dataset["dataset_id"], "kind": "dataset"}]
    non_card_ref_spec["metadata"] = {
        "strategy_artifact": art,
        "backtest_dataset": {"dataset_id": dataset["dataset_id"]},
    }
    lifted_resolved = resolver_worker._lift_card_inputs(non_card_ref_spec)
    assert len(seen_bindings) == 1
    assert "strategy_inputs" not in seen_bindings[0]
    assert lifted_resolved["backtest_dataset"]["dataset_id"] == dataset["dataset_id"]

    lifted_no_resolver = worker._lift_card_inputs(non_card_ref_spec)
    assert "backtest_dataset" not in lifted_no_resolver

    card_ref_spec = _strategy_spec(strategy_id=art["strategy_id"])
    card_ref_spec["data_dependencies"] = [{"ref": dataset["dataset_id"], "kind": "dataset"}]
    card_ref_spec["metadata"] = {
        "card_wiring": {"status": "gate_ready", "reason": "compiled_rule_bound"},
        "strategy_artifact": art,
        "backtest_dataset": {"dataset_id": dataset["dataset_id"]},
    }
    with pytest.raises(EvaluationDeferred) as card_exc:
        resolver_worker._lift_card_inputs(card_ref_spec)
    assert len(seen_bindings) == 2
    assert seen_bindings[1]["strategy_inputs"] == art["strategy_logic"]["inputs"]
    assert card_exc.value.reason == "needs_data:instrument_type:listing_unavailable"


def test_card_availability_lag_days_enforced_across_probe_admission_resolver_and_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import copy
    from scripts import probe_gate_market_fundamentals as probe
    from services.research import governed_market_dataset as gmd
    from services.research.alpha_replication.revalidation_worker import EvaluationDeferred
    from services.research.tests.test_card_gate_evaluation_ready import Probe

    days = _trading_days(10, "2026-06-12")
    assert days[0] == "2026-06-01"
    symbols = sorted(f"{1100 + i}.TW" for i in range(60))
    symbols[0], symbols[1] = "2317.TW", "2330.TW"
    _write_listing(tmp_path, symbols)
    dataset = _daily_dataset(symbols, days)
    monkeypatch.setattr(tds, "attest_daily_bars_window", lambda root, sessions, **kw: _attested_owner(sessions))

    store_dir = tmp_path / "store"
    rows = [
        _filing(
            MONTHLY,
            symbol=sym,
            event="2026-03-31",
            available_time="2026-04-10T10:00:00Z",
            revenue=100,
            mom=1.0,
            yoy=15.0,
        )
        for sym in symbols
        if sym != "2330.TW"
    ]
    rows.append(
        _filing(
            MONTHLY,
            symbol="2330.TW",
            event="2026-04-30",
            available_time="2026-05-10T10:00:00Z",
            revenue=120,
            mom=2.0,
            yoy=20.0,
        )
    )
    _write(store_dir, MONTHLY, "2026-05-15", *rows)
    market = tds.market_from_dataset(dataset, root=store_dir)

    art_lag10 = _revenue_card_artifact("strat-rev-lag10", symbols=symbols, availability_lag_days=10)
    art_lag60 = _revenue_card_artifact("strat-rev-lag60", symbols=symbols, availability_lag_days=60)

    def _alias_lag_artifact(strategy_id: str, first_lag: int, second_lag: int) -> dict[str, Any]:
        return _screened_card_artifact(
            strategy_id,
            symbols=symbols,
            inputs=[
                {"name": "close", "dataset": "tw_price_daily", "field": "close", "availability_lag_days": 0},
                {"name": "rev_a", "dataset": MONTHLY, "field": "yoy", "availability_lag_days": first_lag},
                {"name": "rev_b", "dataset": MONTHLY, "field": "yoy", "availability_lag_days": second_lag},
            ],
            screen_steps=[
                {"kind": "filter", "refresh": "monthly",
                 "expression": {"op": "gt", "args": [{"ref": "rev_a"}, {"const_param": "rev_min"}]}},
            ],
            signal={"op": "add", "args": [{"ref": "rev_b"}, {"op": "ts_mean", "args": [{"ref": "close"}, {"const_param": "w"}]}]},
            extra_params={"rev_min": 0.0},
            extra_controls=[_ctl("rev_min", 0.0, -10.0, 10.0, 0.1)],
        )

    art_alias_10_60 = _alias_lag_artifact("strat-rev-alias-10-60", 10, 60)
    art_alias_60_10 = _alias_lag_artifact("strat-rev-alias-60-10", 60, 10)

    # Confirm exact evaluator parity at 2026-06-01T08:00:00Z vs 2026-06-29T00:00:00Z.
    for sym in symbols:
        res10 = fr.resolve_point_in_time_inputs(
            art_lag10["strategy_logic"],
            [100.0],
            features=market["symbols"][sym]["features"],
            decision_time="2026-06-01T08:00:00Z",
        )
        assert len(res10["rev_yoy"]) == 1
        if sym != "2330.TW":
            res60 = fr.resolve_point_in_time_inputs(
                art_lag60["strategy_logic"],
                [100.0],
                features=market["symbols"][sym]["features"],
                decision_time="2026-06-01T08:00:00Z",
            )
            assert res60["rev_yoy"] == (15.0,)
        else:
            with pytest.raises(fr.FactorRuleValidationError, match="has no visible observations at decision_time="):
                fr.resolve_point_in_time_inputs(
                    art_lag60["strategy_logic"],
                    [100.0],
                    features=market["symbols"][sym]["features"],
                    decision_time="2026-06-01T08:00:00Z",
                )
            res60_later = fr.resolve_point_in_time_inputs(
                art_lag60["strategy_logic"],
                [100.0],
                features=market["symbols"][sym]["features"],
                decision_time="2026-06-29T00:00:00Z",
            )
            assert res60_later["rev_yoy"] == (20.0,)

    # Probe verdict: lag-60 and both multi-alias cards held 59/60:uncovered=2330.TW, lag-10 served.
    expected_reason = f"needs_data:{MONTHLY}.yoy:coverage=59/60:uncovered=2330.TW"
    probe_cards = [
        _draft_card_entry("reg-lag60", art_lag60),
        _draft_card_entry("reg-alias-10-60", art_alias_10_60),
        _draft_card_entry("reg-alias-60-10", art_alias_60_10),
        _draft_card_entry("reg-lag10", art_lag10),
    ]
    cards_file = tmp_path / "probe_cards.json"
    cards_file.write_text(json.dumps({"items": [{"entry": c} for c in probe_cards]}), encoding="utf-8")
    with mock.patch.object(gmd, "load_settled_market_dataset", return_value=dataset):
        rc_code, report = probe.run_probe(store_root=store_dir, cards_file=cards_file)
    assert rc_code == 0, report
    by_reg = {c["registry_id"]: c for c in report["cards"]}
    assert by_reg["reg-lag60"]["verdict"] == "held" and by_reg["reg-lag60"]["reason"] == expected_reason
    assert by_reg["reg-alias-10-60"]["verdict"] == "held" and by_reg["reg-alias-10-60"]["reason"] == expected_reason
    assert by_reg["reg-alias-60-10"]["verdict"] == "held" and by_reg["reg-alias-60-10"]["reason"] == expected_reason
    assert by_reg["reg-lag10"]["verdict"] == "served" and by_reg["reg-lag10"]["reason"] is None

    # Admission controller holds lag-60 with zero proposals/admissions and admits lag-10 control.
    resolved_payload = {
        **dataset,
        "dataset_id": dataset["dataset_id"],
        "snapshot_id": dataset["dataset_id"],
        "compiled_dataset_ref": "gmd-2026-10-30-aaaaaaaaaaaa",
        "source_dataset_refs": [f"daily_bars:{dataset['dataset_id']}"],
        "candidate_pool_market": market,
    }
    adm_dir = tmp_path / "adm"
    adm_dir.mkdir()
    adm_store = ReplicationAdmissionStore(adm_dir)
    registrar, reg_calls = _recording_registrar()
    state = ControllerState(
        controller_id="c-lag",
        controller_name="alpha-replication-controller",
        environment="test",
        tenant_id="tenant-a",
        deployment={"git_sha": "sha"},
    )
    state_store = ControllerStateStore(tmp_path / "state.json")
    state_store.save(state)
    config = ReplicationControllerConfig(
        database_url="postgresql://test",
        registry_url="http://registry.test",
        state_path=tmp_path / "state.json",
        data_dir=adm_dir,
        seed_store_path=tmp_path / "none.jsonl",
        authority=FakeAuthority(),
        admission_store=adm_store,
        card_registrar=registrar,
        card_matcher=lambda e, d: True,
        demands_provider=lambda t: [{"tenant_id": t, "demand_id": "dem-1", "persona_id": "persona-1"}],
        dataset_resolver=lambda b: copy.deepcopy(resolved_payload),
    )
    config.memory_probe = lambda: (100 * 1024 * 1024, 1024 * 1024 * 1024)
    draft_60 = _draft_card_entry("reg-adm-lag60", art_lag60)
    draft_10 = _draft_card_entry("reg-adm-lag10", art_lag10)
    with mock.patch.object(rc, "_list_card_admission_drafts", return_value=[draft_60]), \
         mock.patch.object(rc, "_get_approved_specs_for_strategy", return_value=[]):
        tick_60 = run_controller_tick(config=config, state=state, store=state_store, writer=None)
    assert tick_60["reconcile"]["card_admissions"] == []
    assert adm_store.get_admission("tenant-a", "reg-adm-lag60") is None
    assert reg_calls == []
    assert tick_60["reconcile"]["card_path"]["held_drafts"] == 1

    with mock.patch.object(rc, "_list_card_admission_drafts", return_value=[draft_10]), \
         mock.patch.object(rc, "_get_approved_specs_for_strategy", return_value=[]):
        tick_10 = run_controller_tick(config=config, state=state, store=state_store, writer=None)
    assert len(tick_10["reconcile"]["card_admissions"]) == 1
    assert tick_10["reconcile"]["card_admissions"][0]["status"] == "admitted"
    assert adm_store.get_admission("tenant-a", "reg-adm-lag10") is not None

    # Dataset resolver fails closed with needs_data for lag-60 and succeeds for lag-10.
    with mock.patch.object(gmd, "load_settled_market_dataset", return_value=dataset):
        resolver = build_gate_dataset_resolver({gmd.STORE_ROOT_ENV: str(store_dir)})
        with pytest.raises(gmd.GovernedMarketDatasetError) as res_exc:
            resolver({
                "dataset_id": GOVERNED_MARKET_DATASET_ID,
                "scope": "all_governed_tw",
                "strategy_inputs": art_lag60["strategy_logic"]["inputs"],
            })
        assert res_exc.value.code == "needs_data"
        assert str(res_exc.value) == f"needs_data: {expected_reason}"
        resolved_10 = resolver({
            "dataset_id": GOVERNED_MARKET_DATASET_ID,
            "scope": "all_governed_tw",
            "strategy_inputs": art_lag10["strategy_logic"]["inputs"],
        })
        assert resolved_10["candidate_pool_market"]["fundamentals"][MONTHLY]["in_sample_coverage"] == "60/60"

    # Worker run_once with Probe mocks: lag-60 deferred (zero task/backtest/gate/attempt), lag-10 executes once.
    mib = 1024 * 1024
    for label, art, expect_served in (("lag60", art_lag60, False), ("lag10", art_lag10, True)):
        wdir = tmp_path / f"worker_{label}"
        wdir.mkdir()
        authority = FakeAuthority()
        queue = AlphaReplicationQueue(wdir)
        worker = AlphaRevalidationWorker(
            queue,
            wdir,
            authority=authority,
            registry_url="http://registry.test",
            lease_seconds=300,
            dataset_resolver=lambda b: copy.deepcopy(resolved_payload),
            memory_probe=lambda: (100 * mib, 1024 * mib),
        )
        worker._backtest_run_store = mock.Mock()
        payload, reg_entry = _approved_card_pair_local(
            f"reg-w-{label}-1.0.0",
            art,
            backtest_dataset={
                "dataset_id": dataset["dataset_id"],
                "binding": "governed_reference",
                "scope": "all_governed_tw",
            },
        )
        queue.enqueue(payload)
        pr = Probe(wdir, {payload["strategy_spec_id"]: reg_entry})
        if not expect_served:
            with pytest.raises(EvaluationDeferred) as lift_exc:
                worker._lift_card_inputs(reg_entry["metadata"]["strategy_spec"])
            assert lift_exc.value.reason == expected_reason
            result = pr.run(worker, tenant="tenant-a")
            assert result["deferred"] == [{
                "tenant_id": "tenant-a",
                "strategy_spec_id": payload["strategy_spec_id"],
                "reason": expected_reason,
            }]
            assert result["created_authority_task_ids"] == []
            assert result["created_authority_run_ids"] == []
            assert result["created_experiment_task_ids"] == []
            assert result["created_experiment_run_ids"] == []
            assert result["errors"] == []
            assert pr.protocol_datasets == []
            assert pr.gate_requests == []
            stored = queue.get_entry("tenant-a", payload["strategy_spec_id"])
            assert stored is not None and stored["attempt_count"] == 0 and stored["status"] == "pending"
        else:
            result = pr.run(worker, tenant="tenant-a")
            assert result["deferred"] == []
            assert result["errors"] == []
            assert len(pr.protocol_datasets) == 1
            assert len(pr.gate_requests) == 1
            stored = queue.get_entry("tenant-a", payload["strategy_spec_id"])
            assert stored is not None and stored["attempt_count"] == 1


def test_malformed_inline_fundamental_series_held_before_evaluation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import copy
    from services.research.alpha_replication.revalidation_worker import EvaluationDeferred
    from services.research.tests.test_card_gate_evaluation_ready import Probe

    days = _trading_days(10, "2026-06-12")
    assert days[0] == "2026-06-01"
    symbols = sorted(f"{1100 + i}.TW" for i in range(60))
    symbols[0], symbols[1] = "2317.TW", "2330.TW"
    _write_listing(tmp_path, symbols)
    dataset = _daily_dataset(symbols, days)
    monkeypatch.setattr(tds, "attest_daily_bars_window", lambda root, sessions, **kw: _attested_owner(sessions))

    store_dir = tmp_path / "store"
    _write(
        store_dir,
        MONTHLY,
        "2026-05-15",
        *[
            _filing(
                MONTHLY,
                symbol=sym,
                event="2026-04-30" if sym == "2330.TW" else "2026-03-31",
                available_time="2026-05-10T10:00:00Z" if sym == "2330.TW" else "2026-04-10T10:00:00Z",
                revenue=100,
                mom=1.0,
                yoy=15.0,
            )
            for sym in symbols
        ],
    )
    base_market = tds.market_from_dataset(dataset, root=store_dir)
    art = _revenue_card_artifact("strat-inline-malformed", symbols=symbols, availability_lag_days=10)
    expected_reason = f"needs_data:{MONTHLY}.yoy:coverage=59/60:uncovered=2330.TW"

    # Control: clean inline market is served and passes _dated_input_features + resolve_point_in_time_inputs + _lift_card_inputs.
    clean_inline = {
        **dataset,
        "dataset_id": "gmd-2026-10-30-aaaaaaaaaaaa",
        "snapshot_id": "gmd-2026-10-30-aaaaaaaaaaaa",
        "candidate_pool_market": copy.deepcopy(base_market),
    }
    assert card_fundamental_coverage_reason({"strategy_artifact": art}, clean_inline["candidate_pool_market"], dataset=clean_inline) is None
    cutoff = cp._cutoff(date.fromisoformat("2026-06-01"))
    dated_2330 = cp._dated_input_features(
        art["strategy_logic"]["inputs"],
        {**clean_inline["candidate_pool_market"]["symbols"]["2330.TW"]["features"], "close": [
            {"event_time": "2026-05-29T13:30:00+08:00", "available_time": "2026-05-29T08:00:00Z", "value": 100.0}
        ]},
        cutoff,
    )
    resolved_ctrl = fr.resolve_point_in_time_inputs(
        art["strategy_logic"], [100.0], features=dated_2330, decision_time=cutoff
    )
    assert resolved_ctrl["rev_yoy"] == (15.0,)

    mib = 1024 * 1024
    ctrl_dir = tmp_path / "ctrl"
    ctrl_dir.mkdir()
    ctrl_worker = AlphaRevalidationWorker(
        AlphaReplicationQueue(ctrl_dir),
        ctrl_dir,
        authority=FakeAuthority(),
        registry_url="http://registry.test",
        lease_seconds=300,
        dataset_resolver=None,
        memory_probe=lambda: (100 * mib, 1024 * mib),
    )
    _, ctrl_entry = _approved_card_pair_local("reg-ctrl-inline", art, backtest_dataset=clean_inline)
    lifted_ctrl = ctrl_worker._lift_card_inputs(ctrl_entry["metadata"]["strategy_spec"])
    assert lifted_ctrl["backtest_dataset"]["dataset_id"] == "gmd-2026-10-30-aaaaaaaaaaaa"

    bad_series_variants: list[tuple[str, Any, bool]] = [
        ("missing_event_time", [{"available_time": "2026-05-10T10:00:00Z", "value": 20.0}], True),
        ("mixed_valid_and_missing_event_time", [
            {"event_time": "2026-03-31", "available_time": "2026-04-10T10:00:00Z", "value": 15.0},
            {"available_time": "2026-05-10T10:00:00Z", "value": 20.0},
        ], True),
        ("unparseable_event_time", [{"event_time": "not-a-date", "available_time": "2026-05-10T10:00:00Z", "value": 20.0}], False),
        ("row_level_lag60", [{"event_time": "2026-04-30", "available_time": "2026-05-10T10:00:00Z", "availability_lag_days": 60, "value": 20.0}], False),
        ("non_numeric_value", [{"event_time": "2026-04-30", "available_time": "2026-05-10T10:00:00Z", "value": None}], False),
        ("non_list_tuple_series", ({"event_time": "2026-04-30", "available_time": "2026-05-10T10:00:00Z", "value": 20.0},), True),
    ]

    for label, bad_series, check_missing_dated in bad_series_variants:
        bad_market = copy.deepcopy(base_market)
        bad_market["symbols"]["2330.TW"]["features"][f"{MONTHLY}.yoy"] = bad_series
        if check_missing_dated:
            with pytest.raises(fr.FactorRuleValidationError, match="missing_dated_input"):
                cp._dated_input_features(
                    [art["strategy_logic"]["inputs"][1]],
                    bad_market["symbols"]["2330.TW"]["features"],
                    cutoff,
                )
        bad_inline = {
            **dataset,
            "dataset_id": "gmd-2026-10-30-aaaaaaaaaaaa",
            "snapshot_id": "gmd-2026-10-30-aaaaaaaaaaaa",
            "candidate_pool_market": bad_market,
        }
        assert card_fundamental_coverage_reason(
            {"strategy_artifact": art}, bad_market, dataset=bad_inline
        ) == expected_reason, label

        vdir = tmp_path / f"v_{label}"
        vdir.mkdir()
        queue = AlphaReplicationQueue(vdir)
        worker = AlphaRevalidationWorker(
            queue,
            vdir,
            authority=FakeAuthority(),
            registry_url="http://registry.test",
            lease_seconds=300,
            dataset_resolver=None,
            memory_probe=lambda: (100 * mib, 1024 * mib),
        )
        worker._backtest_run_store = mock.Mock()
        payload, reg_entry = _approved_card_pair_local(
            f"reg-{label}-1.0.0", art, backtest_dataset=bad_inline
        )
        with pytest.raises(EvaluationDeferred) as lift_exc:
            worker._lift_card_inputs(reg_entry["metadata"]["strategy_spec"])
        assert lift_exc.value.reason == expected_reason, label

        if label == "missing_event_time":
            queue.enqueue(payload)
            pr = Probe(vdir, {payload["strategy_spec_id"]: reg_entry})
            tick = pr.run(worker, tenant="tenant-a")
            assert tick["deferred"] == [{
                "tenant_id": "tenant-a",
                "strategy_spec_id": payload["strategy_spec_id"],
                "reason": expected_reason,
            }]
            assert tick["created_authority_task_ids"] == []
            assert tick["created_authority_run_ids"] == []
            assert tick["created_experiment_task_ids"] == []
            assert tick["created_experiment_run_ids"] == []
            assert tick["errors"] == []
            assert pr.protocol_datasets == []
            assert pr.gate_requests == []
            stored = queue.get_entry("tenant-a", payload["strategy_spec_id"])
            assert stored is not None and stored["attempt_count"] == 0 and stored["status"] == "pending"


def _run_card_gate(directory, artifact, resolver):
    """Exercise the worker, its run store, vectorbt and the real gate, observing the verdict."""
    from services.research.replication.gate import ReplicationGate

    directory.mkdir()
    queue = AlphaReplicationQueue(directory)
    worker = AlphaRevalidationWorker(
        queue, directory, authority=FakeAuthority(), registry_url="http://registry.test",
        lease_seconds=300, dataset_resolver=resolver, memory_probe=lambda: (100 << 20, 1024 << 20),
    )
    payload, entry = _approved_card_pair_local("reg-gate-filers-1.0.0", artifact)
    queue.enqueue(payload)
    evaluate = ReplicationGate.evaluate_candidate
    evaluations = []

    def capture(gate, request):
        response = evaluate(gate, request)
        evaluations.append((request.backtest_evaluation, response))
        return response

    with mock.patch.object(worker, "_fetch_strategy_spec_entry", return_value=entry), \
         mock.patch.object(ReplicationGate, "evaluate_candidate", capture):
        result = worker.run_once(tenant_id="tenant-a")
    assert not result["errors"] and result["card_evaluations"] == 1, result
    assert len(evaluations) == 1
    return evaluations[0]


def test_price_only_etf_screen_same_pool_trades_metrics_and_verdict(tmp_path):
    from services.research.replication.tests import test_gate_screen_contribution as recorded

    market = recorded.recorded_market(attest_coverage=True)
    _write_listing(tmp_path, market["symbols"], cfi={"0050": "CEOGEU"})
    results = []
    for classify in (False, True):
        if classify:
            market["fundamental_universe"] = tds._fundamental_universe(market["symbols"], tmp_path / "store")
            assert market["fundamental_universe"]["non_filers"] == ["0050.TW"]
        request = recorded.build_request(recorded.artifact("top", pool_count=2), recorded.dataset(market))
        gate = recorded.ReplicationGate(config=recorded.GateConfig(**recorded.SHORT_HISTORY))
        verdict = gate.evaluate_candidate(request)
        bt = request.backtest_evaluation
        bundle = bt["artifact_bundle"]
        assert bundle["per_instrument_metrics"]["0050.TW"]["trade_count"] == 19
        # Window run identifiers are minted independently on every execution.
        windows = [{k: v for k, v in window.items() if k != "run_id"}
                   for window in (bt["in_sample"], bt["out_of_sample"], *bt["walk_forward_folds"])]
        # Compare the same undefined Sharpe (NaN) as equal on no-trade folds.
        results.append((bundle["candidate_pool_snapshots"], bundle["per_instrument_metrics"],
                        bundle["aggregate_metrics"], json.dumps(windows, sort_keys=True),
                        bt["benchmarks"], verdict.admission_status,
                        [(r.criterion_id, r.passed) for r in verdict.results]))
    assert results[0] == results[1]


@pytest.mark.parametrize("case", ["missing", "unreadable", "stale", "unknown", "all_etfs", "preferred"])
def test_instrument_type_holds_before_evaluation(tmp_path, monkeypatch, case):
    monkeypatch.setattr(listing, "_taipei_today", lambda: "2026-12-15")
    monkeypatch.setattr(tds, "attest_daily_bars_window", lambda root, sessions, **kw: _attested_owner(sessions))
    symbols = ["0050.TW", "00631L.TW"] if case == "all_etfs" else ["2330.TW", "2330A.TW"]
    root = tmp_path / "market_data_store"
    if case == "unreadable":
        (tmp_path / listing.HOSTED_STATE_FILENAME).write_text("{")
    elif case != "missing":
        _write_listing(tmp_path, symbols[:1] if case == "unknown" else symbols,
                       cfi={"2330A": "EPNNFR", "0050": "CEOGEU", "00631L": "CEOGEU"},
                       day="2026-12-11" if case == "stale" else "2026-12-15")
    _write(root, MONTHLY, "2026-06-01",
           _filing(MONTHLY, symbol="2330.TW", event="2026-04-30", available_time="2026-05-10T10:00:00Z",
                   revenue=100, mom=1.0, yoy=15.0))
    dataset = _daily_dataset(symbols, _trading_days(10, "2026-06-12"))
    market = tds.market_from_dataset(dataset, root=root)
    art = _revenue_card_artifact("strat-types", symbols=symbols)
    expected = {
        "unknown": "needs_data:instrument_type:2330A.TW",
        "all_etfs": f"needs_data:{MONTHLY}.yoy:coverage=0/0",
        "preferred": f"needs_data:{MONTHLY}.yoy:coverage=1/2:uncovered=2330A.TW",
    }.get(case, "needs_data:instrument_type:listing_unavailable")
    assert card_fundamental_coverage_reason(_draft_card_entry("reg-types", art), market, dataset=dataset) == expected
    assert card_fundamental_coverage_reason(
        _draft_card_entry("reg-price", _price_card_artifact("strat-price", symbols=symbols)), market) is None


def test_fast_zero_lag_env_enforces_dataset_membership_and_preserves_builtin_templates() -> None:
    from services.registry.alpha_template import load_library_templates
    from services.research.alpha_templates import evaluator as ev

    universe = ev.build_taiwan_point_in_time_universe(symbols=["2330"], bar_count=160)
    norm = ev._normalize_symbol_panel_entry("2330", universe["2330"])

    # Non-daily datasets must never fall back to bare symbol bar fields (even if name matches field).
    for ds, fld, name in (
        ("tw_index_daily", "close", "index_px"),
        ("tw_index_daily", "close", "close"),
        (QUARTERLY, "eps", "close"),
        (QUARTERLY, "eps", "volume"),
    ):
        rec = {"inputs": [{"name": name, "dataset": ds, "field": fld, "availability_lag_days": 0}]}
        assert ev._resolve_fast_zero_lag_env(rec, norm) is None, (ds, fld, name)

    # Unaligned qualified tw_index_daily.close must stay None even when an aligned alias exists.
    dts = norm["decision_times"]
    unaligned_idx = [{"event_time": dt, "available_time": dt, "value": 20000.0 + i} for i, dt in enumerate(dts)]
    unaligned_idx[-1] = {"event_time": dts[-1], "available_time": "2099-01-01T00:00:00Z", "value": 99999.0}
    mixed_raw = {
        "decision_times": dts,
        "features": {
            **norm["features"],
            "index_px": [{"event_time": dt, "available_time": dt, "value": 100.0 + i} for i, dt in enumerate(dts)],
            "tw_index_daily.close": unaligned_idx,
        },
    }
    mixed_norm = ev._normalize_symbol_panel_entry("2330", mixed_raw)
    idx_rec = {"inputs": [{"name": "index_px", "dataset": "tw_index_daily", "field": "close", "availability_lag_days": 0}]}
    assert ev._resolve_fast_zero_lag_env(idx_rec, mixed_norm) is None

    # Unaligned built-in volume must not leak into _zero_lag_fields via resolve_point_in_time_inputs.
    unaligned_vol = [{"event_time": dt, "available_time": dt, "value": 1000.0} for dt in dts]
    unaligned_vol[-1] = {"event_time": dts[-1], "available_time": "2099-01-01T00:00:00Z", "value": 2000.0}
    vol_norm = ev._normalize_symbol_panel_entry(
        "2330",
        {"decision_times": dts, "features": {**norm["features"], "volume": unaligned_vol}},
    )
    assert "volume" not in vol_norm["_zero_lag_fields"]

    # Aligned qualified tw_index_daily.close resolves cleanly from the fast path.
    aligned_idx_raw = {
        "decision_times": dts,
        "features": {
            **norm["features"],
            "tw_index_daily.close": [{"event_time": dt, "available_time": dt, "value": 20000.0 + i} for i, dt in enumerate(dts)],
        },
    }
    aligned_idx_norm = ev._normalize_symbol_panel_entry("2330", aligned_idx_raw)
    fast_idx = ev._resolve_fast_zero_lag_env(idx_rec, aligned_idx_norm)
    assert fast_idx is not None and fast_idx["index_px"][-1] == pytest.approx(20159.0)

    # All 171 built-in time-series templates keep fast-path alignment and match strict_stepwise.
    full_universe = ev.build_taiwan_point_in_time_universe(bar_count=160)
    panels = [ev._normalize_symbol_panel_entry(sym, entry) for sym, entry in full_universe.items()]
    ts_templates = [t for t in load_library_templates() if t["scope"] == "time_series"]
    assert len(ts_templates) == 171
    checked = 0
    for panel in panels:
        for tmpl in ts_templates:
            env = ev._resolve_fast_zero_lag_env(tmpl, panel)
            assert env is not None and all(len(v) == 160 for v in env.values()), tmpl["template_id"]
            checked += 1
    assert checked == 855

    sample_tmpl = next(t for t in ts_templates if t["template_id"] == "qlib_alpha158:KMID")
    fast_eval = ev.evaluate_template_point_in_time_symbol(sample_tmpl, norm, strict_stepwise=False)
    step_eval = ev.evaluate_template_point_in_time_symbol(sample_tmpl, norm, strict_stepwise=True)
    assert fast_eval["factor_values"][-1] == pytest.approx(step_eval["factor_values"][-1])


def test_measure_pit_history_rejects_bare_fields_for_non_daily_inputs_and_accepts_qualified() -> None:
    days = _trading_days(10, "2026-06-12")
    ds = _daily_dataset(["2330.TW"], days)
    ds["records"] = [
        {**rec, "volume": 50_000.0, "close": 100.0}
        for rec in ds["records"]
    ]
    ds["candidate_pool_market"] = {
        "schema_version": "candidate_pool_market.v1",
        "scope": "all_governed_tw",
        "source_refs": ["daily_bars:fixture"],
        "trading_sessions": days,
        "calendar_coverage_through": days[-1],
        "symbols": {"2330.TW": {"dataset": "tw_price_daily", "bars": []}},
    }

    for ds_name, fld, name, lag, refresh in (
        ("tw_index_daily", "close", "index_px", 0, "daily"),
        ("tw_index_daily", "close", "close", 0, "daily"),
        (QUARTERLY, "eps", "volume", 45, "quarterly"),
    ):
        art = _screened_card_artifact(
            f"strat-pit-{ds_name}-{name}",
            symbols=["2330.TW"],
            inputs=[{"name": name, "dataset": ds_name, "field": fld, "availability_lag_days": lag}],
            screen_steps=[{"kind": "filter", "refresh": refresh,
                           "expression": {"op": "gt", "args": [{"ref": name}, {"const_param": "min_v"}]}}],
            signal={"ref": name},
            extra_params={"min_v": 0.0},
            extra_controls=[_ctl("min_v", 0.0, -5.0, 5.0, 0.1)],
        )
        pit_days, pit_bars, details = _measure_pit_history(ds, art)
        assert (pit_days, pit_bars) == (0, 0), (ds_name, fld, name, details)
        assert details["features"][name]["missing"] is True

    # Qualified dataset.field in per-record features is accepted.
    qual_art = _screened_card_artifact(
        "strat-pit-qual-idx",
        symbols=["2330.TW"],
        inputs=[{"name": "index_px", "dataset": "tw_index_daily", "field": "close", "availability_lag_days": 0}],
        screen_steps=[{"kind": "filter", "refresh": "daily",
                       "expression": {"op": "gt", "args": [{"ref": "index_px"}, {"const_param": "min_v"}]}}],
        signal={"ref": "index_px"},
        extra_params={"min_v": 0.0},
        extra_controls=[_ctl("min_v", 0.0, -5.0, 5.0, 0.1)],
    )
    ds_qual = {
        **ds,
        "records": [
            {**rec, "features": {"tw_index_daily.close": 20000.0 + idx}}
            for idx, rec in enumerate(ds["records"])
        ],
    }
    pit_days, pit_bars, details = _measure_pit_history(ds_qual, qual_art)
    assert pit_days > 0 and pit_bars == 10 and not details["features"]["index_px"].get("missing")

    # Explicit unambiguous alias on per-record data remains accepted for backwards compatibility.
    ds_alias = {
        **ds,
        "records": [
            {**rec, "index_px": 20000.0 + idx}
            for idx, rec in enumerate(ds["records"])
        ],
    }
    pit_days_a, pit_bars_a, details_a = _measure_pit_history(ds_alias, qual_art)
    assert pit_days_a > 0 and pit_bars_a == 10 and not details_a["features"]["index_px"].get("missing")


def test_fundamentals_card_uses_fast_replay_path_and_exposes_revision_limitation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import probe_gate_market_fundamentals as probe
    from services.research import governed_market_dataset as gmd

    days = _trading_days(20, "2026-06-26")
    symbols = ["2317.TW", "2330.TW"]
    _write_listing(tmp_path, symbols)
    dataset = _daily_dataset(symbols, days)
    monkeypatch.setattr(tds, "attest_daily_bars_window", lambda root, sessions, **kw: _attested_owner(sessions))
    store_dir = tmp_path / "store"
    _write(
        store_dir, MONTHLY, "2026-06-01",
        *[
            _filing(MONTHLY, symbol=sym, event="2026-04-30", available_time="2026-05-10T10:00:00Z",
                    revenue=100, mom=1.0, yoy=15.0)
            for sym in ("2330.TWSE", "2317.TWSE")
        ],
    )
    market = tds.market_from_dataset(dataset, root=store_dir)
    rev_meta = market["fundamentals"][MONTHLY]
    assert rev_meta["value_revision"] == REVISION
    assert rev_meta["first_release_attested"] is False
    assert rev_meta["availability_basis"] == "statutory_or_stored_availability_not_first_release"
    assert rev_meta["revision_limitation"] == (
        "provider_latest_revision_not_first_release:restated_values_may_introduce_look_ahead_bias"
    )

    # Probe propagates limitation fields on served fundamental cards.
    cards_file = tmp_path / "cards.json"
    rev_art = _revenue_card_artifact("strat-rev-fast", symbols=symbols)
    cards_file.write_text(json.dumps({"items": [{"entry": _draft_card_entry("reg-rev-fast", rev_art)}]}), encoding="utf-8")
    with mock.patch.object(gmd, "load_settled_market_dataset", return_value=dataset):
        rc_ok, report = probe.run_probe(store_root=store_dir, cards_file=cards_file)
    assert rc_ok == 0
    assert report["datasets"][MONTHLY]["first_release_attested"] is False
    assert report["datasets"][MONTHLY]["revision_limitation"] == rev_meta["revision_limitation"]

    # Fundamentals card hits ScreenReplay.step_env fast path and matches unindexed per-day reference.
    replay = cp.ScreenReplay(rev_art, market)
    cutoff = cp._cutoff(date.fromisoformat(days[-1]))
    fast_env = replay.step_env(
        replay.parsed_market()[1]["2330.TW"],
        rev_art["strategy_logic"]["inputs"],
        cutoff,
    )
    assert fast_env is not None and "rev_yoy" in fast_env
    positions: dict[str, dict[str, Any]] = {}

    def check(day: str, views: dict[str, dict[str, Any]]) -> None:
        snapshot = cp.build_candidate_pool_snapshot(rev_art, market, day)
        _, syms = cp._market(market)
        expected = {s: cp._member_view(rev_art, syms, snapshot, s, day, None, None) for s in sorted(syms)}
        assert views == expected

    cp.replay_screened_views(rev_art, market, days[10:], positions, after_day=check)


def test_evaluator_preserves_row_level_lag_for_bar_list_and_field_mapping() -> None:
    import copy
    import math
    from services.registry.alpha_template import load_library_templates, validate_alpha_template
    from services.research.alpha_templates import evaluator as ev

    base = next(t for t in load_library_templates() if t["template_id"] == "qlib_alpha158:KMID")
    tmpl = copy.deepcopy(base)
    tmpl["template_id"] = "custom:index_close_row_lag"
    tmpl["origin"] = {"library": "custom", "ref": "index_close_row_lag"}
    tmpl["parameters"] = {}
    tmpl["inputs"] = [
        {"name": "index_px", "dataset": "tw_index_daily", "field": "close", "availability_lag_days": 0}
    ]
    tmpl["expression"] = {"ref": "index_px"}
    validated = validate_alpha_template(tmpl)

    t0 = "2026-06-01T10:00:00Z"
    t1 = "2026-06-02T10:00:00Z"
    bar_list = [
        {
            "date": t0,
            "event_time": t0,
            "available_time": t0,
            "close": 100.0,
            "tw_index_daily.close": {
                "value": 20000.0,
                "event_time": t0,
                "available_time": t0,
                "availability_lag_days": 1,
            },
        },
        {
            "date": t1,
            "event_time": t1,
            "available_time": t1,
            "close": 101.0,
            "tw_index_daily.close": {
                "value": 20001.0,
                "event_time": t1,
                "available_time": t1,
                "availability_lag_days": 1,
            },
        },
    ]
    field_mapping = {
        "decision_times": [t0, t1],
        "close": [
            {"value": 100.0, "event_time": t0, "available_time": t0},
            {"value": 101.0, "event_time": t1, "available_time": t1},
        ],
        "tw_index_daily.close": [
            {"value": 20000.0, "event_time": t0, "available_time": t0, "availability_lag_days": 1},
            {"value": 20001.0, "event_time": t1, "available_time": t1, "availability_lag_days": 1},
        ],
    }

    for label, raw_input in (("bar_list", bar_list), ("field_mapping", field_mapping)):
        norm = ev._normalize_symbol_panel_entry("2330", raw_input)
        obs = norm["features"]["tw_index_daily.close"]
        assert len(obs) == 2, label
        assert obs[0].get("availability_lag_days") == 1, label
        assert obs[1].get("availability_lag_days") == 1, label
        assert "tw_index_daily.close" not in norm["_zero_lag_fields"], label
        assert ev._resolve_fast_zero_lag_env(validated, norm) is None, label

        fast_vals = ev.evaluate_template_point_in_time_symbol(
            tmpl, raw_input, symbol="2330", strict_stepwise=False
        )["factor_values"]
        step_vals = ev.evaluate_template_point_in_time_symbol(
            tmpl, raw_input, symbol="2330", strict_stepwise=True
        )["factor_values"]
        assert math.isnan(fast_vals[0]) and fast_vals[1] == pytest.approx(20000.0), (label, fast_vals)
        assert math.isnan(step_vals[0]) and step_vals[1] == pytest.approx(20000.0), (label, step_vals)


def test_zero_lag_cache_resolves_actual_source_without_twse_shadowing_and_falls_back() -> None:
    import copy
    from services.registry.alpha_template import load_library_templates, validate_alpha_template
    from services.research.alpha_templates import evaluator as ev

    base = next(t for t in load_library_templates() if t["template_id"] == "qlib_alpha158:KMID")
    tmpl_daily = copy.deepcopy(base)
    tmpl_daily["template_id"] = "custom:daily_close_no_shadow"
    tmpl_daily["origin"] = {"library": "custom", "ref": "daily_close_no_shadow"}
    tmpl_daily["parameters"] = {}
    tmpl_daily["inputs"] = [
        {"name": "price", "dataset": "tw_price_daily", "field": "close", "availability_lag_days": 0}
    ]
    tmpl_daily["expression"] = {"ref": "price"}
    validated_daily = validate_alpha_template(tmpl_daily)

    twse_rec = {
        "scope": "time_series",
        "parameters": {},
        "inputs": [
            {"name": "close", "dataset": "TWSE_Normalized", "field": "close", "availability_lag_days": 0}
        ],
        "expression": {"ref": "close"},
    }

    t0 = "2026-06-01T10:00:00Z"
    t1 = "2026-06-02T10:00:00Z"
    raw_entry = {
        "decision_times": [t0, t1],
        "features": {
            "close": [
                {"value": 100.0, "event_time": t0, "available_time": t0},
                {"value": 101.0, "event_time": t1, "available_time": t1},
            ],
            "TWSE_Normalized.close": [
                {"value": 800.0, "event_time": t0, "available_time": t0},
                {"value": 801.0, "event_time": t1, "available_time": t1},
            ],
        },
    }
    norm = ev._normalize_symbol_panel_entry("2330", raw_entry)
    assert norm["_zero_lag_fields"]["close"] == (100.0, 101.0)
    assert norm["_zero_lag_fields"]["TWSE_Normalized.close"] == (800.0, 801.0)
    assert ev._resolve_fast_zero_lag_env(validated_daily, norm) == {"price": (100.0, 101.0)}
    fast_daily = ev.evaluate_template_point_in_time_symbol(
        tmpl_daily, raw_entry, symbol="2330", strict_stepwise=False
    )["factor_values"]
    step_daily = ev.evaluate_template_point_in_time_symbol(
        tmpl_daily, raw_entry, symbol="2330", strict_stepwise=True
    )["factor_values"]
    assert fast_daily == pytest.approx([100.0, 101.0])
    assert step_daily == pytest.approx([100.0, 101.0])

    assert ev._resolve_fast_zero_lag_env(twse_rec, norm) == {"close": (800.0, 801.0)}
    fast_twse = ev.evaluate_template_point_in_time_symbol(
        twse_rec, raw_entry, symbol="2330", strict_stepwise=False, _validated_record=twse_rec
    )["factor_values"]
    step_twse = ev.evaluate_template_point_in_time_symbol(
        twse_rec, raw_entry, symbol="2330", strict_stepwise=True, _validated_record=twse_rec
    )["factor_values"]
    assert fast_twse == pytest.approx([800.0, 801.0])
    assert step_twse == pytest.approx([800.0, 801.0])

    # Indeterminate source: missing features mapping must fall back to general evaluation.
    assert (
        ev._resolve_fast_zero_lag_env(
            validated_daily,
            {"decision_times": [t0, t1], "_zero_lag_fields": {"close": (100.0, 101.0)}},
        )
        is None
    )

    # Nested dataset mapping must fall back to general evaluation and match stepwise values.
    nested_raw = {
        "decision_times": [t0, t1],
        "features": {
            "close": [
                {"value": 100.0, "event_time": t0, "available_time": t0},
                {"value": 101.0, "event_time": t1, "available_time": t1},
            ],
            "tw_price_daily": {
                "close": [
                    {"value": 300.0, "event_time": t0, "available_time": t0},
                    {"value": 301.0, "event_time": t1, "available_time": t1},
                ]
            },
        },
    }
    nested_norm = ev._normalize_symbol_panel_entry("2330", nested_raw)
    assert ev._resolve_fast_zero_lag_env(validated_daily, nested_norm) is None
    fast_nested = ev.evaluate_template_point_in_time_symbol(
        tmpl_daily, nested_raw, symbol="2330", strict_stepwise=False
    )["factor_values"]
    step_nested = ev.evaluate_template_point_in_time_symbol(
        tmpl_daily, nested_raw, symbol="2330", strict_stepwise=True
    )["factor_values"]
    assert fast_nested == pytest.approx([300.0, 301.0])
    assert step_nested == pytest.approx([300.0, 301.0])


INDEX = "tw_index_daily"
VALUATION = "tw_valuation_bwibbu"
TAIEX = "發行量加權股價指數"


def _mixed_artifact(ds, field):
    return _screened_card_artifact(
        "mixed-" + field,
        inputs=[
            {"name": "earnings", "dataset": QUARTERLY, "field": "eps", "availability_lag_days": 45},
            {"name": "daily", "dataset": ds, "field": field, "availability_lag_days": 0},
        ],
        screen_steps=[{"kind": "rank", "side": "top", "count": {"const_param": "pool_count"},
                       "refresh": "quarterly", "expression": {"ref": "earnings"}}],
        signal={"ref": "daily"},
    )


def _index_row(value, *, name=TAIEX, available=AVAILABLE, ingest=INGEST, **extra):
    return {"source_id": "collector-tw-twse-taiex-history", "metadata": {
        "dataset": INDEX, "available_time": available, "ingest_time": ingest,
        "normalized_row": {"dataset": INDEX, "market": "TW", "series_id": name, "index_name": name,
                           "date": "2026-05-15", "close": value, **extra},
    }}


@pytest.fixture
def mixed_store(tmp_path, monkeypatch):
    symbols = ["2330.TW", "2317.TW"]
    _write_listing(tmp_path, symbols)
    monkeypatch.setattr(tds, "attest_daily_bars_window", lambda root, sessions, **kw: _attested_owner(sessions))
    root = tmp_path / "store"
    _write(root, STATEMENTS, "2026-05-20", *(_filing(STATEMENTS, s, eps=5) for s in symbols))
    return root, _daily_dataset(symbols, _trading_days(10, "2026-06-12"))


def test_mixed_probe_quantifies_only_real_gaps(mixed_store, tmp_path):
    from scripts import probe_gate_market_fundamentals as probe

    from services.research.regime.features import TAIEX_ENTITY

    assert TAIEX == TAIEX_ENTITY
    root, dataset = mixed_store
    _write(root, INDEX, "2026-05-20", _index_row(20001), _index_row(999, name="電子類指數"))
    _write(root, VALUATION, "2026-05-20", _filing(VALUATION, pe_ratio=12),
           _filing(VALUATION, "2317.TPEX", pe_ratio=13), _filing(VALUATION, "2317.TWSE", pb_ratio=2))
    cards = [_draft_card_entry(ds, _mixed_artifact(ds, fld)) for ds, fld in
             [(INDEX, "close"), (VALUATION, "pe_ratio")]]
    path = tmp_path / "cards.json"
    path.write_text(json.dumps(cards))
    with mock.patch.object(probe.governed, "load_settled_market_dataset", return_value=dataset):
        code, report = probe.run_probe(store_root=root, cards_file=path)
    assert report["datasets"][QUARTERLY]["fields"]["eps"]["coverage"] == "2/2"
    assert [(c["verdict"], c["reason"]) for c in report["cards"]] == [
        ("served", None), ("held", f"needs_data:{VALUATION}.pe_ratio:coverage=1/2:uncovered=2317.TW"),
    ]
    assert code == 0 and report["summary"]["served_cards"] == report["summary"]["held_cards"] == 1
    assert {f"normalized/{INDEX}", f"normalized/{VALUATION}"} <= set(report["source_refs"])


@pytest.mark.parametrize("ds,field", [(INDEX, "close"), (VALUATION, "pe_ratio")])
def test_mixed_resolver_and_factor_visible_versions(mixed_store, ds, field):
    from services.research import governed_market_dataset as gmd

    root, dataset = mixed_store
    artifact = _mixed_artifact(ds, field)
    logic = artifact["strategy_logic"]
    binding = {"dataset_id": GOVERNED_MARKET_DATASET_ID, "scope": "all_governed_tw",
               "strategy_inputs": logic["inputs"]}
    resolver = build_gate_dataset_resolver({gmd.STORE_ROOT_ENV: str(root)})
    revision = "2026-06-03T08:00:00.000001Z"
    rows = []
    for value, avail, ingest in [(21, revision, "2026-06-04T10:00:00Z"), (20, AVAILABLE, INGEST),
                                 (99, AVAILABLE, "2026-05-20T16:00:00+08:00")]:
        if ds == INDEX:
            rows.append(_index_row(value, available=avail, ingest=ingest))
        else:
            rows.append(_filing(ds, event="2026-05-15", pe_ratio=value, available_time=avail, ingest_time=ingest))
    if ds == VALUATION:
        rows.append(_filing(ds, "2317.TWSE", pe_ratio=15))
    with mock.patch.object(gmd, "load_settled_market_dataset", return_value=dataset):
        with pytest.raises(gmd.GovernedMarketDatasetError, match=f"{ds}.{field}:coverage=0/2"):
            resolver(binding)
        _write(root, ds, "2026-06-04", *rows, rows[0])
        resolved = resolver(binding)
    market = resolved["candidate_pool_market"]
    first, second = (market["symbols"][s] for s in ("2330.TW", "2317.TW"))
    key = f"{ds}.{field}"
    series = first["features"][key]
    assert [o["value"] for o in series] == [20, 21]
    assert series[0]["event_time"] == "2026-05-15" and series[0]["available_time"] == AVAILABLE
    assert (series is second["features"][key]) == (ds == INDEX)
    assert second["features"][key][0]["value"] == (20 if ds == INDEX else 15)
    replay = cp.ScreenReplay(artifact, market)
    for when, expected in [("2026-06-03T08:00:00Z", 20), (revision, 21)]:
        cutoff = datetime.fromisoformat(when.replace("Z", "+00:00"))
        features, closes = cp._features(first, cutoff)
        dated = cp._dated_input_features(logic["inputs"], features, cutoff)
        env = fr.resolve_point_in_time_inputs(logic, closes, features=dated, decision_time=cutoff)
        assert env["daily"] == (expected,) and env["earnings"] == (5,)
        assert closes and closes[-1] != expected
        fast = replay.step_env(replay.parsed_market()[1]["2330.TW"], logic["inputs"], cutoff)
        assert fast is not None and fast["daily"] == env["daily"]
    assert _measure_pit_history(resolved, artifact)[:2] == (11, 10)
    lagged = [*logic["inputs"], {**logic["inputs"][-1], "availability_lag_days": 90}]
    assert tds.gate_market_fundamental_coverage_gaps(lagged, market)[0]["covered"] == 0


@pytest.fixture
def mixed_readiness(mixed_store, monkeypatch):
    monkeypatch.setattr(rc, "MARKET_WORK_DONE", threading.Event())
    for flag in ("CARD_MARKET_READ", "MARKET_READ_RETENTION_PENDING", "MARKET_READ_REFUSED"):
        monkeypatch.setattr(rw, flag, threading.Event())
    root, dataset = mixed_store
    _write(root, INDEX, "2026-05-20", _index_row(20001))
    _write(root, VALUATION, "2026-05-20", _filing(VALUATION, pe_ratio=12),
           _filing(VALUATION, "2317.TWSE", pe_ratio=13))
    market = tds.market_from_dataset(dataset, root=root)
    config = mock.Mock()
    config.dataset_resolver.return_value = {**dataset, "candidate_pool_market": market}
    config.memory_probe.return_value = (100 * 1024**2, 1024 * 1024**2)
    readiness = rc.card_evaluation_readiness(config, reuse_loaded_market=True)
    reads = []
    read = tds._read_mixed_series

    def observe(root, ds, symbols):
        reads.append((ds, rw.MARKET_EVALUATION_LOCK.locked(), config.memory_probe.call_count))
        return read(root, ds, symbols)

    monkeypatch.setattr(tds, "_read_mixed_series", observe)
    return readiness, config, market, reads


@pytest.mark.parametrize("ds,field", [(INDEX, "close"), (VALUATION, "pe_ratio")])
@pytest.mark.parametrize("eps_first", [True, False])
def test_mixed_readiness_checks_each_first_read_under_lock(mixed_readiness, ds, field, eps_first):
    readiness, config, market, reads = mixed_readiness
    eps = _draft_card_entry("eps", _statements_card_artifact("eps"))
    if eps_first:
        assert readiness(eps, {}) is None
        assert not reads and not market.mixed_reads
    mixed = _draft_card_entry(ds, _mixed_artifact(ds, field))
    assert readiness(mixed, {}) is None
    assert readiness(mixed, {}) is None
    assert reads == [(ds, True, 2)]
    assert not rw.MARKET_EVALUATION_LOCK.locked()
    with rw.MARKET_EVALUATION_LOCK:
        assert readiness(eps, {}) is None
        assert readiness(mixed, {}) is None
    assert config.memory_probe.call_count == 2
    config.dataset_resolver.assert_called_once()


@pytest.mark.parametrize("ds,field", [(INDEX, "close"), (VALUATION, "pe_ratio")])
@pytest.mark.parametrize("hold", ["busy", "memory", "in_flight"])
def test_mixed_readiness_defers_without_mutation_then_retries(mixed_readiness, ds, field, hold):
    readiness, config, market, reads = mixed_readiness
    assert readiness(_draft_card_entry("eps", _statements_card_artifact("eps")), {}) is None
    draft = _draft_card_entry(ds, _mixed_artifact(ds, field))
    before = json.dumps(market)
    if hold == "busy":
        with rw.MARKET_EVALUATION_LOCK:
            assert readiness(draft, {}) == rw.TEMPLATE_BATCH_RUNNING_REASON
    elif hold == "memory":
        rss, limit = 1022 * 1024**2, 1024 * 1024**2
        with mock.patch.object(config, "memory_probe", return_value=(rss, limit)), \
                mock.patch.object(rw, "release_free_memory"):
            assert readiness(draft, {}) == f"market_evaluation_over_memory:{rss}+{tds.SEARCH_COLD_BYTES}:{limit}"
    else:
        with mock.patch.object(rw, "daily_bars_read_in_flight", return_value=True):
            assert readiness(draft, {}) == rw.DAILY_BARS_READ_IN_FLIGHT_REASON
    assert not reads and not market.mixed_reads and json.dumps(market) == before
    assert not rw.MARKET_EVALUATION_LOCK.locked()
    assert readiness(draft, {}) is None
    assert reads == [(ds, True, 2)]
    config.dataset_resolver.assert_called_once()


def test_mixed_readiness_rechecks_headroom_after_universe_load(mixed_readiness):
    readiness, config, market, reads = mixed_readiness
    draft = _draft_card_entry(INDEX, _mixed_artifact(INDEX, "close"))
    high = (1022 * 1024**2, 1024 * 1024**2)
    config.memory_probe.side_effect = [config.memory_probe.return_value, high, high]
    with mock.patch.object(rw, "release_free_memory"):
        assert readiness(draft, {}).startswith("market_evaluation_over_memory:")
    assert not reads and not market.mixed_reads
    assert not rw.MARKET_EVALUATION_LOCK.locked()
    config.memory_probe.side_effect = None
    assert readiness(draft, {}) is None
    assert readiness(_draft_card_entry(VALUATION, _mixed_artifact(VALUATION, "pe_ratio")), {}) is None
    assert reads == [(INDEX, True, 4), (VALUATION, True, 5)]
    config.dataset_resolver.assert_called_once()


def test_mixed_readiness_caches_source_error_and_releases_lock(mixed_readiness, mixed_store):
    readiness, config, market, reads = mixed_readiness
    root, _ = mixed_store
    assert readiness(_draft_card_entry("eps", _statements_card_artifact("eps")), {}) is None
    _write(root, INDEX, "2026-05-21").write_bytes(b"invalid gzip")
    draft = _draft_card_entry(INDEX, _mixed_artifact(INDEX, "close"))
    expected = f"needs_data:{INDEX}.close:coverage=0/2:uncovered=2317.TW,2330.TW"
    assert readiness(draft, {}) == expected
    assert not rw.MARKET_EVALUATION_LOCK.locked()
    assert "BadGzipFile" in market.mixed_reads[INDEX]
    with rw.MARKET_EVALUATION_LOCK:
        assert readiness(draft, {}) == expected
    assert reads == [(INDEX, True, 2)]
    assert config.memory_probe.call_count == 2
    config.dataset_resolver.assert_called_once()


@pytest.mark.parametrize("first", ["eps", INDEX])
def test_mixed_controller_tally_skips_unchecked_drafts(mixed_store, tmp_path, first):
    root, dataset = mixed_store
    _write(root, INDEX, "2026-05-20", _index_row(20001))
    _write(root, VALUATION, "2026-05-20", _filing(VALUATION, pe_ratio=12),
           _filing(VALUATION, "2317.TWSE", pe_ratio=13))
    market = tds.market_from_dataset(dataset, root=root)
    drafts = [_draft_card_entry(INDEX, _mixed_artifact(INDEX, "close")),
              _draft_card_entry(VALUATION, _mixed_artifact(VALUATION, "pe_ratio"))]
    if first == "eps":
        drafts.insert(0, _draft_card_entry("eps", _statements_card_artifact("eps")))
    registrar, _ = _recording_registrar()
    config = ReplicationControllerConfig(
        database_url="postgresql://test", registry_url="http://registry.test",
        state_path=tmp_path / "state.json", data_dir=tmp_path, seed_store_path=tmp_path / "none.jsonl",
        authority=FakeAuthority(), admission_store=ReplicationAdmissionStore(tmp_path),
        card_registrar=registrar, card_matcher=lambda *_: True,
        demands_provider=lambda t: [{"tenant_id": t, "demand_id": "d", "persona_id": "p"}],
        dataset_resolver=lambda _: {**dataset, "candidate_pool_market": market},
    )
    config.memory_probe = lambda: (100 * 1024 * 1024, 1024 * 1024 * 1024)
    with mock.patch.object(rc, "_list_card_admission_drafts", return_value=drafts), \
            mock.patch.object(feed, "_partitions", wraps=feed._partitions) as scans:
        outcomes = rc._admit_card_specs(config, "tenant-a")
    assert [(o["registry_id"], o["newly_admitted"]) for o in outcomes] == [(first, True)]
    assert scans.call_args_list == ([mock.call(root, INDEX)] if first == INDEX else [])
    assert config.card_draft_holds.snapshot() == {"held_drafts": 0, "missing_datasets": {}}


@pytest.mark.parametrize("ds,field", [(INDEX, "close"), (VALUATION, "pe_ratio")])
def test_mixed_admission_loads_only_requested_series_once_and_preserves_boundary(mixed_store, tmp_path, ds, field):
    from services.research.alpha_replication.admission import card_fundamental_coverage_gaps

    root, dataset = mixed_store
    # The first session starts at 2026-05-31 16:00 UTC. Neither a later
    # publication nor a future event with an earlier stamp can cover it.
    late = "2026-06-01T00:00:00+08:00"
    if ds == INDEX:
        rows = [_index_row(100, available=late), _index_row(200, date="2026-06-01"),
                _index_row(300, name="電子類指數"), _index_row(400, market="US"),
                _index_row(500, venue="TPEX"), _index_row(None, high=777),
                _index_row(0), _index_row(True), _index_row(200, available=None)]
        expected = "0/2:uncovered=2317.TW,2330.TW"
    else:
        rows = [_filing(ds, "2330.TWSE", pe_ratio=10), _filing(ds, "2317.TW", pe_ratio=20, available_time=late),
                _filing(ds, "2317.TW", pe_ratio=10, event="2026-06-01"), _filing(ds, "2317.TW", pb_ratio=5),
                _filing(ds, "2317.TW", venue="TPEx", pe_ratio=20), _filing(ds, "2317.TPEX", pe_ratio=15),
                _filing(ds, "2317", pe_ratio=10), _filing(ds, "2317.TW", pe_ratio=0),
                _filing(ds, "2317.TW", pe_ratio=10, available_time="2026-05-20"),
                _filing(ds, "2317.TW", pe_ratio=10, ingest_time="invalid")]
        expected = "1/2:uncovered=2317.TW"
    _write(root, ds, "2026-06-10", *rows)
    draft = _draft_card_entry("mixed", _mixed_artifact(ds, field))
    registrar, calls = _recording_registrar()
    with mock.patch.object(feed, "_partitions", wraps=feed._partitions) as scans:
        market = tds.market_from_dataset(dataset, root=root)
        assert card_fundamental_coverage_reason(_draft_card_entry("eps", _statements_card_artifact("eps")),
                                                market, dataset=dataset) is None
        assert card_fundamental_coverage_gaps(draft, market, dataset=dataset) == []
        assert not [c for c in scans.call_args_list if c.args[1] in (INDEX, VALUATION)]
        owner = CardSpecAdmissionOwner(
            registrar=registrar, store=ReplicationAdmissionStore(tmp_path / "adm"), matcher=lambda *_: True,
            readiness=lambda entry, _: card_fundamental_coverage_reason(entry, market, dataset=dataset),
        )
        demands = [{"tenant_id": "tenant-a", "demand_id": "d", "persona_id": "p"}]
        outcome = owner.admit(draft, demands)
        assert outcome["status"] == "draft" and not calls
        assert outcome["reason"] == f"needs_data:{ds}.{field}:coverage={expected}"
        assert card_fundamental_coverage_gaps(draft, market, dataset=dataset)[0]["dataset"] == ds
        assert card_fundamental_coverage_reason(draft, market, dataset=dataset) == outcome["reason"]
        assert [c for c in scans.call_args_list if c.args[1] in (INDEX, VALUATION)] == [mock.call(root, ds)]

    _write(root, ds, "2026-06-11", _index_row(20100) if ds == INDEX else _filing(ds, "2317.TWSE", pe_ratio=20))
    market = tds.market_from_dataset(dataset, root=root)
    assert owner.admit(draft, demands)["status"] == "admitted"
    assert card_fundamental_coverage_reason(draft, dict(market), dataset=dataset)  # unverified inline payload


def test_mixed_daily_coverage_includes_non_filers_and_corruption_fails_probe(mixed_store, tmp_path):
    from scripts import probe_gate_market_fundamentals as probe

    root, dataset = mixed_store
    _write_listing(tmp_path, ["2330.TW", "2317.TW", "0050.TW"], cfi={"0050": "CEOGEU"})
    dataset["records"].extend(_daily_dataset(["0050.TW"], ["2026-06-01"])["records"])
    _write(root, VALUATION, "2026-05-20", *(_filing(VALUATION, s, pe_ratio=10) for s in ("2330.TW", "2317.TW")))
    _write(root, INDEX, "2026-05-20", _index_row(22000))
    _write(root, INDEX, "2026-05-21").write_bytes(b"invalid gzip")
    cards = [_draft_card_entry(ds, _mixed_artifact(ds, fld)) for ds, fld in
             [(INDEX, "close"), (VALUATION, "pe_ratio")]]
    path = tmp_path / "cards.json"
    path.write_text(json.dumps(cards))
    with mock.patch.object(probe.governed, "load_settled_market_dataset", return_value=dataset):
        code, report = probe.run_probe(store_root=root, cards_file=path)
    assert code == 1 and any(INDEX in error and "BadGzipFile" in error for error in report["errors"])
    assert report["cards"][0]["reason"].startswith(f"needs_data:{INDEX}.close:coverage=0/3")
    assert report["cards"][1]["reason"] == f"needs_data:{VALUATION}.pe_ratio:coverage=2/3:uncovered=0050.TW"


def test_mixed_preserves_existing_eps_gap_without_daily_scan(mixed_store):
    root, dataset = mixed_store
    _write(root, STATEMENTS, "2026-05-20", _filing(STATEMENTS, eps=5))
    market = tds.market_from_dataset(dataset, root=root)
    with mock.patch.object(feed, "_partitions", side_effect=AssertionError("unexpected scan")) as scans:
        for ds, field in ((INDEX, "close"), (VALUATION, "pe_ratio")):
            draft = _draft_card_entry(ds, _mixed_artifact(ds, field))
            assert card_fundamental_coverage_reason(draft, market, dataset=dataset) == (
                f"needs_data:{QUARTERLY}.eps:coverage=1/2:uncovered=2317.TW")
        scans.assert_not_called()


# GATE-MARGIN-NOT-APPLICABLE-FINANCE-20261230: hosted read of 2026-12-30T22:44Z.
MARGINS = ("gross_margin", "operating_margin")
FINANCE = ["2881.TW", "2891.TW"]
TPEX_FILER = "3081.TWO"


def _write_industry(root, codes: dict[str, str]) -> None:
    """Stored official classification, in the rows the real normalizer and run files carry."""
    for venue, symbol_key, industry_key in (
        ("TWSE", "公司代號", "產業別"), ("TPEx", "SecuritiesCompanyCode", "SecuritiesIndustryCode"),
    ):
        payload = [{symbol_key: listing.bare_symbol(s), industry_key: code} for s, code in codes.items()
                   if (s == TPEX_FILER) == (venue == "TPEx")]
        if not payload:
            continue
        rows = normalize_industry_classification_rows(
            venue, payload, source_dataset="profiles", api_endpoint="https://example.invalid",
            ingest_time="2026-10-01T01:00:00Z")
        path = root / "normalized" / "tw_industry_classification" / "date=2026-10-01" / f"{venue}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps({"metadata": {"normalized_row": row}}) + "\n" for row in rows),
                        encoding="utf-8")


def _hosted_shape(tmp_path, monkeypatch, *, industry=None, listing_day=None, days=None, drop=()):
    """55 filers: margins at 53 (not 2881/2891), roe at 54 (not 3081), monthly revenue at 25."""
    filers = sorted([*(f"{1100 + i}.TW" for i in range(51)), "2330.TW", *FINANCE, TPEX_FILER])
    assert len(filers) == 55
    symbols = ["0050.TW", *filers]
    day = listing_day or listing._taipei_today()
    rows = {venue: tuple(listing.ListingRow(
        listing.bare_symbol(s), venue, "fixture", "CEOGEU" if s == "0050.TW" else "ESVUFR", False)
        for s in symbols if (s == TPEX_FILER) == (venue == "TPEX")) for venue in ("TWSE", "TPEX")}
    state = listing.ListingState()
    state.apply_listing([listing.ParsedListing(v, day, r) for v, r in rows.items()], listing_date=day)
    state.save(tmp_path / listing.HOSTED_STATE_FILENAME)
    store = tmp_path / "store"
    codes = {s: "17" if s in FINANCE else "24" for s in filers} if industry is None else industry
    _write_industry(store, codes)

    statements = []
    periods = [f"{year}-{month}" for year in (2024, 2025, 2026) for month in ("03-31", "06-30", "09-30", "12-31")]
    for event in periods[:10]:
        for s in filers:
            values = {"eps": 1.0, "revenue": 100.0, "gross_margin": 30.0, "operating_margin": 20.0, "roe": 5.0}
            if s in FINANCE:
                del values["gross_margin"], values["operating_margin"]
            if s == TPEX_FILER:
                del values["roe"]
            for field, symbol in drop:
                if symbol == s:
                    values.pop(field, None)
            statements.append(_filing(STATEMENTS, symbol=s, event=event, available_time=f"{event}T12:00:00Z", **values))
    _write(store, STATEMENTS, "2026-07-01", *statements)
    _write(store, MONTHLY, "2026-07-01", *[
        _filing(MONTHLY, symbol=s, event="2026-04-30", available_time="2026-05-10T10:00:00Z",
                revenue=100, mom=1.0, yoy=15.0) for s in filers[:25]])

    dataset = _daily_dataset(symbols, days or _trading_days(10, "2026-11-06"))
    monkeypatch.setattr(tds, "attest_daily_bars_window", lambda root, sessions, **kw: _attested_owner(sessions))
    return dataset, store, filers


def _gaps(market, dataset, *pairs):
    inputs = [{"name": f"i{n}", "dataset": ds, "field": field} for n, (ds, field) in enumerate(pairs)]
    return {(g["dataset"], g["field"]): g
            for g in tds.gate_market_fundamental_coverage_gaps(inputs, market, dataset=dataset)}


def test_finance_margins_are_not_applicable_on_the_hosted_shape(tmp_path, monkeypatch):
    dataset, store, filers = _hosted_shape(tmp_path, monkeypatch)
    market = tds.market_from_dataset(dataset, root=store)
    assert market["fundamental_universe"]["finance"] == FINANCE
    fields = market["fundamentals"][QUARTERLY]["fields"]
    for field in MARGINS:
        assert fields[field]["coverage"] == "53/53"
        assert fields[field]["not_applicable_symbols"] == FINANCE
        assert all(f"{QUARTERLY}.{field}" not in market["symbols"][s]["features"] for s in FINANCE)
    for field in ("eps", "roe"):
        assert fields[field]["not_applicable_symbols"] == []
        assert fields[field]["boundary_symbols"] == 55

    gaps = _gaps(market, dataset, *((QUARTERLY, f) for f in (*MARGINS, "eps", "roe")), (MONTHLY, "yoy"))
    assert set(gaps) == {(QUARTERLY, "roe"), (MONTHLY, "yoy")}
    assert (gaps[(MONTHLY, "yoy")]["covered"], gaps[(MONTHLY, "yoy")]["boundary"]) == (25, 55)
    assert gaps[(QUARTERLY, "roe")]["uncovered_symbols"] == [TPEX_FILER]
    assert "not_applicable" not in gaps[(QUARTERLY, "roe")]


@pytest.mark.parametrize("case", ["absent_from_latest_list", "moved_venue"])
def test_finance_classification_follows_the_latest_listing(tmp_path, monkeypatch, case):
    dataset, store, filers = _hosted_shape(tmp_path, monkeypatch)

    def parsed(day, venue_of_2881):
        venues = {s: "TPEX" if s == TPEX_FILER else "TWSE" for s in ["0050.TW", *filers]}
        venues["2881.TW"] = venue_of_2881
        return [listing.ParsedListing(venue, day, tuple(listing.ListingRow(
            listing.bare_symbol(s), venue, "fixture", "CEOGEU" if s == "0050.TW" else "ESVUFR", False)
            for s, v in venues.items() if v == venue)) for venue in ("TWSE", "TPEX")]

    # Two daily updates: the share registry keeps the first venue and every symbol ever listed.
    state = listing.ListingState()
    state.apply_listing(parsed("2026-01-05", "TPEX" if case == "moved_venue" else "TWSE"),
                        listing_date="2026-01-05")
    today = listing._taipei_today()
    state.apply_listing(parsed(today, "TWSE" if case == "moved_venue" else None), listing_date=today)
    state.save(tmp_path / listing.HOSTED_STATE_FILENAME)
    assert state.is_listed("2881") is (case == "moved_venue")

    market = tds.market_from_dataset(dataset, root=store)
    gaps = _gaps(market, dataset, *((QUARTERLY, field) for field in MARGINS))
    fields = market["fundamentals"][QUARTERLY]["fields"]
    for field in MARGINS:
        if case == "moved_venue":
            assert fields[field]["coverage"] == "53/53"
            assert gaps == {}
        else:
            gap = gaps[(QUARTERLY, field)]
            assert (gap["covered"], gap["boundary"], gap["uncovered_symbols"]) == (53, 54, ["2881.TW"])
            assert gap["not_applicable"] == ["2891.TW"]


@pytest.mark.parametrize("case", ["no_industry_file", "industry_unknown", "other_industry", "stale_listing"])
def test_margin_still_holds_without_a_finance_classification(tmp_path, monkeypatch, case):
    kwargs: dict[str, Any] = {}
    if case == "no_industry_file":
        kwargs["industry"] = {}
    elif case == "industry_unknown":
        kwargs["industry"] = {"2891.TW": "17"}
    elif case == "other_industry":
        kwargs["drop"] = [("gross_margin", "2330.TW")]
    else:
        kwargs["listing_day"] = "2026-01-05"
    dataset, store, _ = _hosted_shape(tmp_path, monkeypatch, **kwargs)
    market = tds.market_from_dataset(dataset, root=store)
    gaps = tds.gate_market_fundamental_coverage_gaps(
        [{"name": "gm", "dataset": QUARTERLY, "field": "gross_margin"}], market, dataset=dataset)
    if case == "stale_listing":
        assert [g["reason"] for g in gaps] == ["needs_data:instrument_type:listing_unavailable"]
        return
    expected = {"no_industry_file": FINANCE, "industry_unknown": ["2881.TW"], "other_industry": ["2330.TW"]}[case]
    assert gaps[0]["uncovered_symbols"] == expected
    if case == "other_industry":
        assert tds.format_fundamental_coverage_reason(gaps) == (
            f"needs_data:{QUARTERLY}.gross_margin:coverage=52/53:uncovered=2330.TW:not_applicable=2881.TW,2891.TW")


@pytest.mark.parametrize("field", ["eps", "roe"])
def test_finance_company_still_holds_fields_that_apply_to_it(tmp_path, monkeypatch, field):
    dataset, store, _ = _hosted_shape(tmp_path, monkeypatch, drop=[(field, "2881.TW")])
    gaps = _gaps(tds.market_from_dataset(dataset, root=store), dataset, (QUARTERLY, field))
    assert "2881.TW" in gaps[(QUARTERLY, field)]["uncovered_symbols"]


def test_margin_boundary_emptied_by_finance_stays_held(tmp_path, monkeypatch):
    symbols = FINANCE
    _write_listing(tmp_path, symbols)
    _write_industry(tmp_path / "store", {s: "17" for s in symbols})
    monkeypatch.setattr(tds, "attest_daily_bars_window", lambda root, sessions, **kw: _attested_owner(sessions))
    dataset = _daily_dataset(symbols, _trading_days(10, "2026-11-06"))
    market = tds.market_from_dataset(dataset, root=tmp_path / "store")
    gaps = tds.gate_market_fundamental_coverage_gaps(
        [{"name": "gm", "dataset": QUARTERLY, "field": "gross_margin"}], market, dataset=dataset)
    assert tds.format_fundamental_coverage_reason(gaps) == (
        f"needs_data:{QUARTERLY}.gross_margin:coverage=0/0:not_applicable=2881.TW,2891.TW")


def test_finance_is_no_candidate_for_a_margin_card_only(tmp_path, monkeypatch):
    days = _trading_days(530, "2026-11-06")
    dataset, store, filers = _hosted_shape(tmp_path, monkeypatch, days=days)
    market = tds.market_from_dataset(dataset, root=store)
    symbols = ["0050.TW", *filers]
    art = _statements_card_artifact("strat-margin", symbols=symbols)
    logic = art["strategy_logic"]
    logic["inputs"][1].update(name="gm_val", field="gross_margin")
    logic["screen"]["steps"][0]["expression"]["args"][0] = {"ref": "gm_val"}
    logic["signal"] = {"ref": "gm_val"}
    validate_strategy_artifact(art)

    snapshot = cp.build_candidate_pool_snapshot(art, market, f"{days[-1]}T13:30:00+08:00")
    excluded = {row["symbol"]: row["reason"] for row in snapshot["excluded"] if row["symbol"] in {"0050.TW", *FINANCE}}
    assert excluded == {"0050.TW": "fundamentals_non_filer", **{s: "fundamentals_not_applicable" for s in FINANCE}}
    assert snapshot["members"] and not set(FINANCE) & set(snapshot["members"])

    payload = {**dataset, "strategy_id": art["strategy_id"], "candidate_pool_market": market}
    _, bars, details = _measure_pit_history(payload, art)
    assert bars >= 480
    assert set(details["features"]["gm_val"]["per_instrument"]) == {
        listing.bare_symbol(s) for s in filers if s not in FINANCE}
    assert not details["features"]["gm_val"].get("missing")

    # A price-only card keeps every symbol, finance included.
    price = cp.build_candidate_pool_snapshot(
        _price_card_artifact("strat-px", symbols=symbols), market, f"{days[-1]}T13:30:00+08:00")
    assert price["excluded"] == [] and set(FINANCE) <= set(price["members"])

    from services.research import governed_market_dataset as gmd

    dataset["strategy_id"] = art["strategy_id"]
    with mock.patch.object(gmd, "load_settled_market_dataset", return_value=dataset):
        resolver = build_gate_dataset_resolver({gmd.STORE_ROOT_ENV: str(store)})
        bt, _ = _run_card_gate(tmp_path / "gate", art, resolver)
    assert bt["status"] == "completed", bt
    metrics = bt["artifact_bundle"]["per_instrument_metrics"]
    assert [metrics.get(s, {}).get("trade_count", 0) for s in FINANCE] == [0, 0]
    assert metrics["2330.TW"]["trade_count"] > 0
    assert bt["benchmarks"]["benchmark_0050"]["instruments"] == ["0050.TW"]


def test_probe_prints_not_applicable_symbols_and_counts_emptied_boundary_as_held(tmp_path, monkeypatch):
    from scripts import probe_gate_market_fundamentals as probe
    from services.research import governed_market_dataset as gmd

    dataset, store, filers = _hosted_shape(tmp_path, monkeypatch)
    cards_file = tmp_path / "cards.json"

    def run(symbols, source):
        art = _statements_card_artifact("strat-margin", symbols=symbols)
        logic = art["strategy_logic"]
        logic["inputs"][1].update(name="gm_val", field="gross_margin")
        logic["screen"]["steps"][0]["expression"]["args"][0] = {"ref": "gm_val"}
        logic["signal"] = {"ref": "gm_val"}
        cards_file.write_text(json.dumps({"items": [{"entry": _draft_card_entry("reg-gm", art)}]}),
                              encoding="utf-8")
        with mock.patch.object(gmd, "load_settled_market_dataset", return_value=source):
            return probe.run_probe(store_root=store, cards_file=cards_file)

    rc, report = run(["0050.TW", *filers], dataset)
    assert rc == 0, report["errors"]
    fields = report["datasets"][QUARTERLY]["fields"]
    for field in MARGINS:
        assert fields[field]["not_applicable_symbols"] == FINANCE
    assert report["cards"][0]["verdict"] == "served"

    only_finance = _daily_dataset(FINANCE, _trading_days(10, "2026-11-06"))
    rc, report = run(FINANCE, only_finance)
    assert rc == 0, report["errors"]
    assert report["summary"]["held_cards"] == 1
    assert report["cards"][0]["reason"].endswith("coverage=0/0:not_applicable=2881.TW,2891.TW")
