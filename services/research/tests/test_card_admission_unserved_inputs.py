"""CARD-ADMISSION-HOLD-UNSERVED-INPUTS-20261210: hold card drafts needing datasets the gate market
does not carry, before demand match / dataset load / Registry write / Governance proposal, and never
close an unserved-input card as false ``insufficient_history``."""
from __future__ import annotations

import copy
import json
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

from services.registry import candidate_pool as cp
from services.registry import factor_rule as fr
from services.registry.strategy_artifact import strategy_artifact_checksum, validate_strategy_artifact
from services.research.strategy_spec.conversion import build_card_strategy_artifact
from services.research import template_demand_search as tds
from services.research.alpha_replication import replication_controller as rc
from services.research.alpha_replication.admission import (
    CardSpecAdmissionOwner,
    ReplicationAdmissionStore,
    card_unserved_datasets,
)
from services.research.alpha_replication.controller_state import ControllerState, ControllerStateStore
from services.research.alpha_replication.queue import AlphaReplicationQueue
from services.research.alpha_replication.replication_controller import (
    ReplicationControllerConfig,
    card_admission_enabled,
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
from services.source_ingestion import candidate_pool_market_feed as market_feed

MIB = 1024 * 1024
PIN = "gmd-2026-10-30-aaaaaaaaaaaa"
CURRENT = "gmd-2026-12-09-bbbbbbbbbbbb"
TENANT = "tenant-a"


# --- real schema-validated factor_rule_v1 StrategyArtifact builders -----------------------------------------

_GOVERNED_SYMBOLS: dict[str, list[str]] = {}  # strategy_id -> governed list the fixture card was bound to

def _ctl(key: str, val: Any, lo: Any, hi: Any, step: Any) -> dict[str, Any]:
    return {
        "parameter_key": key,
        "value_type": "integer" if type(val) is int else "number",
        "current_value": val,
        "allowed_range": {"min": lo, "max": hi},
        "step": step,
    }


def _screened_artifact(
    strategy_id: str,
    *,
    inputs: list[dict[str, Any]],
    screen_steps: list[dict[str, Any]],
    signal: dict[str, Any],
    extra_params: dict[str, Any] | None = None,
    extra_controls: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    params: dict[str, Any] = {
        "w": 5,
        "z": 0.5,
        "h": 5,
        "pool_min": 1,
        "pool_history": 20,
        "pool_window": 5,
        "pool_liquidity": 1_000_000,
        "pool_count": 10,
        **(extra_params or {}),
    }
    controls = [
        _ctl("w", 5, 2, 60, 1),
        _ctl("z", 0.5, -2.0, 3.0, 0.1),
        _ctl("h", 5, 1, 30, 1),
        _ctl("pool_min", 1, 1, 50, 1),
        _ctl("pool_history", 20, 5, 252, 1),
        _ctl("pool_window", 5, 1, 60, 1),
        _ctl("pool_liquidity", 1_000_000, 0, 100_000_000, 100_000),
        _ctl("pool_count", 10, 1, 60, 1),
        *(extra_controls or []),
    ]
    _GOVERNED_SYMBOLS[strategy_id] = ["2330.TW", "2317.TW"]
    immutable = {
        "market": "TW",
        "symbols": ["2330.TW", "2317.TW"],
        "bar_frequency": "1d",
        "data_source": PIN,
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
            "source_dataset_refs": [f"daily_bars:{PIN}"],
        },
        "provenance_refs": ["distill:card-1"],
    }
    validate_strategy_artifact(artifact)
    fr.assert_governed_feature_inputs(artifact["strategy_logic"])
    return artifact


def _price_only_artifact(strategy_id: str) -> dict[str, Any]:
    return _screened_artifact(
        strategy_id,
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


def _price_plus_margin_artifact(strategy_id: str) -> dict[str, Any]:
    return _screened_artifact(
        strategy_id,
        inputs=[
            {"name": "close", "dataset": "tw_price_daily", "field": "close", "availability_lag_days": 0},
            {"name": "margin_bal", "dataset": "tw_margin_transactions", "field": "margin_balance", "availability_lag_days": 0},
        ],
        screen_steps=[
            {"kind": "filter", "refresh": "daily",
             "expression": {"op": "gt", "args": [{"ref": "margin_bal"}, {"const_param": "margin_min"}]}},
        ],
        signal={"op": "add", "args": [
            {"op": "ts_zscore", "args": [{"ref": "close"}, {"const_param": "w"}]},
            {"ref": "margin_bal"},
        ]},
        extra_params={"margin_min": 0.1},
        extra_controls=[_ctl("margin_min", 0.1, -0.5, 2.0, 0.05)],
    )


def _index_only_artifact(strategy_id: str, *, field: str = "change_percent") -> dict[str, Any]:
    return _screened_artifact(
        strategy_id,
        inputs=[
            {"name": "taiex", "dataset": "tw_index_daily", "field": field, "availability_lag_days": 0},
        ],
        screen_steps=[
            {"kind": "filter", "refresh": "daily",
             "expression": {"op": "gt", "args": [{"ref": "taiex"}, {"const_param": "idx_min"}]}},
        ],
        signal={"op": "ts_mean", "args": [{"ref": "taiex"}, {"const_param": "w"}]},
        extra_params={"idx_min": 0.0},
        extra_controls=[_ctl("idx_min", 0.0, -5.0, 5.0, 0.1)],
    )


def _two_unserved_datasets_artifact(
    strategy_id: str,
    *,
    first: tuple[str, str, int, str] = ("tw_monthly_revenue", "yoy", 10, "monthly"),
    second: tuple[str, str, int, str] = ("tw_institutional_flows", "foreign_net_shares", 0, "daily"),
) -> dict[str, Any]:
    ds1, f1, lag1, cad1 = first
    ds2, f2, lag2, cad2 = second
    return _screened_artifact(
        strategy_id,
        inputs=[
            {"name": "close", "dataset": "tw_price_daily", "field": "close", "availability_lag_days": 0},
            {"name": "feat_a", "dataset": ds1, "field": f1, "availability_lag_days": lag1},
            {"name": "feat_b", "dataset": ds2, "field": f2, "availability_lag_days": lag2},
        ],
        screen_steps=[
            {"kind": "filter", "refresh": cad1,
             "expression": {"op": "gt", "args": [{"ref": "feat_a"}, {"const_param": "a_min"}]}},
            {"kind": "rank", "side": "top", "count": {"const_param": "pool_count"},
             "refresh": cad2, "expression": {"ref": "feat_b"}},
        ],
        signal={"op": "ts_zscore", "args": [{"ref": "close"}, {"const_param": "w"}]},
        extra_params={"a_min": 0.0},
        extra_controls=[_ctl("a_min", 0.0, -10.0, 10.0, 0.5)],
    )


def _governed_card_metadata(artifact: dict[str, Any]) -> dict[str, Any]:
    """Card metadata in the compiler's own shape: the rule, compiled against a governed binding whose symbol
    list is the one the fixture declared, never one read back from artifact.parameters."""
    rule = {key: artifact[key] for key in ("strategy_logic", "parameters", "mutation_surface")}
    binding = {"dataset_id": PIN, "symbols": list(_GOVERNED_SYMBOLS[artifact["strategy_id"]]),
               "source_dataset_refs": [f"daily_bars:{PIN}"]}
    compiled = build_card_strategy_artifact(rule, strategy_id=artifact["strategy_id"], dataset_binding=binding,
                                            source_ids=_strategy_spec()["provenance"]["source_refs"])
    return {
        "card_wiring": {"status": "gate_ready", "reason": "compiled_rule_bound"},
        "factor_rule_v1": rule,
        "strategy_artifact": compiled,
        "strategy_artifact_checksum": strategy_artifact_checksum(compiled),
        "backtest_dataset": {**binding, "binding": "governed_reference", "scope": "all_governed_tw"},
    }


def _draft_entry(
    registry_id: str,
    artifact: dict[str, Any],
    *,
    tenant_id: str = TENANT,
) -> dict[str, Any]:
    spec = _strategy_spec(strategy_id=artifact["strategy_id"])
    spec["data_dependencies"] = [{"ref": PIN, "kind": "dataset"}]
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


def _approved_card_pair(
    registry_id: str,
    artifact: dict[str, Any],
    *,
    tenant_id: str = TENANT,
) -> tuple[dict[str, Any], dict[str, Any]]:
    payload = _queue_payload(
        tenant_id=tenant_id,
        strategy_spec_id=registry_id,
        strategy_id=artifact["strategy_id"],
    )
    payload["source_kind"] = "card"
    spec = _strategy_spec(strategy_id=artifact["strategy_id"])
    spec["data_dependencies"] = [{"ref": PIN, "kind": "dataset"}]
    spec["metadata"] = {
        "card_wiring": {"status": "gate_ready", "reason": "compiled_rule_bound"},
        "strategy_artifact": artifact,
        "strategy_artifact_checksum": strategy_artifact_checksum(artifact),
        "backtest_dataset": {"dataset_id": PIN, "binding": "governed_reference", "scope": "all_governed_tw"},
    }
    return payload, _registry_entry(payload, spec)


def _current_dataset(binding: dict[str, Any]) -> dict[str, Any]:
    return {
        "dataset_id": CURRENT,
        "snapshot_id": CURRENT,
        "compiled_dataset_ref": binding["dataset_id"],
        "source_dataset_refs": [f"daily_bars:{CURRENT}"],
        "records": [{"instrument": "2330.TW"}],
        "candidate_pool_market": {"symbols": ["2330.TW"], "source_refs": [f"daily_bars:{CURRENT}"]},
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


# --- Criterion 2: single definition bound to real market_from_dataset & gate lookup -------------------------

def test_gate_market_served_datasets_reuses_price_like_and_matches_real_market_lookup(tmp_path: Path) -> None:
    # Single definition: reuses candidate_pool_market_feed._PRICE_LIKE (PRICE_VOLUME - INTRADAY)
    # plus the fundamental datasets attached by market_from_dataset.
    assert tds.GATE_MARKET_SERVED_DATASETS == (
        market_feed._PRICE_LIKE | tds.GATE_MARKET_FUNDAMENTAL_DATASETS
    )
    assert tds.GATE_MARKET_SERVED_DATASETS == (
        (fr.PRICE_VOLUME_DATASETS - fr.INTRADAY_PRICE_VOLUME_DATASETS)
        | {"tw_monthly_revenue", "tw_quarterly_statements"}
    )
    for intraday in fr.INTRADAY_PRICE_VOLUME_DATASETS:
        assert intraday not in tds.GATE_MARKET_SERVED_DATASETS
    assert "tw_monthly_revenue" in tds.GATE_MARKET_SERVED_DATASETS
    assert "tw_quarterly_statements" in tds.GATE_MARKET_SERVED_DATASETS
    assert "tw_index_daily" not in tds.GATE_MARKET_SERVED_DATASETS
    assert "tw_margin_transactions" not in tds.GATE_MARKET_SERVED_DATASETS

    # Build a real market via template_demand_search.market_from_dataset.
    dataset = {
        "dataset_id": CURRENT,
        "source_dataset_refs": [f"daily_bars:{CURRENT}"],
        "records": [
            {
                "instrument": "2330.TW",
                "date": f"2026-12-0{d}",
                "open": 100.0 + d,
                "high": 102.0 + d,
                "low": 99.0 + d,
                "close": 101.0 + d,
                "volume": 10_000.0 + d * 100,
                "traded_value": 1_000_000.0,
                "available_time": f"2026-12-0{d}T08:00:00Z",
            }
            for d in range(1, 6)
        ],
    }
    market = tds.market_from_dataset(dataset, root=tmp_path)
    _, symbols = cp._market(market)
    payload = symbols["2330.TW"]
    assert "features" not in payload  # no stored fundamentals partitions in tmp_path
    cutoff = datetime(2026, 12, 10, 0, 0, tzinfo=timezone.utc)
    features, closes = cp._features(payload, cutoff)

    # For every declared price dataset, the gate's own dated input lookup finds dated values.
    for dataset_name in sorted(market_feed._PRICE_LIKE):
        for field in ("open", "high", "low", "close", "volume"):
            spec = {"name": f"in_{field}", "dataset": dataset_name, "field": field, "availability_lag_days": 0}
            dated = cp._dated_input_features([spec], features, cutoff)
            rows = dated[spec["name"]]
            assert len(rows) == 5, (dataset_name, field)
            assert all(r.get("event_time") and r.get("available_time") and "value" in r for r in rows)
            env = fr.resolve_point_in_time_inputs({"inputs": [spec]}, closes, features=dated, decision_time=cutoff)
            assert len(env[spec["name"]]) == 5

    # For unserved datasets, the gate's own lookup finds no dated values.
    for unserved_ds, field in (("tw_margin_transactions", "margin_balance"), ("tw_index_daily", "change_percent")):
        assert unserved_ds not in tds.GATE_MARKET_SERVED_DATASETS
        spec = {"name": "unserved_in", "dataset": unserved_ds, "field": field, "availability_lag_days": 0}
        with pytest.raises(fr.FactorRuleValidationError, match="missing_dated_input:unserved_in"):
            cp._dated_input_features([spec], features, cutoff)


# --- Criterion 1 & 5: pre-admission hold across all four real rule shapes ----------------------------------

@pytest.mark.parametrize(
    "builder, expected_reason",
    [
        (lambda sid: _price_plus_margin_artifact(sid), "needs_data:tw_margin_transactions"),
        (lambda sid: _index_only_artifact(sid, field="change_percent"), "needs_data:tw_index_daily"),
        (lambda sid: _index_only_artifact(sid, field="close"), "needs_data:tw_index_daily"),
        (
            lambda sid: _two_unserved_datasets_artifact(
                sid,
                first=("tw_margin_transactions", "margin_balance", 0, "daily"),
                second=("tw_institutional_flows", "foreign_net_shares", 0, "daily"),
            ),
            "needs_data:tw_institutional_flows,tw_margin_transactions",
        ),
    ],
)
def test_unserved_card_held_as_draft_before_matcher_dataset_registry_and_governance(
    tmp_path: Path, builder: Any, expected_reason: str
) -> None:
    store = ReplicationAdmissionStore(tmp_path)
    registrar, calls = _recording_registrar()
    matcher_calls: list[str] = []
    readiness_calls: list[str] = []

    def fail_matcher(entry: Any, demand: Any) -> bool:
        matcher_calls.append(entry["registry_id"])
        raise AssertionError("matcher must not be called for a held card")

    def fail_readiness(entry: Any, demand: Any) -> str | None:
        readiness_calls.append(entry["registry_id"])
        raise AssertionError("readiness/dataset load must not be called for a held card")

    owner = CardSpecAdmissionOwner(
        registrar=registrar,
        store=store,
        matcher=fail_matcher,
        readiness=fail_readiness,
    )
    entry = _draft_entry("reg-held-1", builder("strat-held-1"))
    before = json.dumps(entry, sort_keys=True)
    demands = [{"tenant_id": TENANT, "demand_id": "dem-1", "persona_id": "persona-1"}]

    outcome = owner.admit(entry, demands)

    assert outcome == {"status": "draft", "reason": expected_reason, "registry_id": "reg-held-1"}
    assert matcher_calls == []
    assert readiness_calls == []
    assert calls == []  # zero Governance or Registry calls
    assert store.list_admissions() == []
    assert AlphaReplicationQueue(tmp_path).list_all() == []
    assert json.dumps(entry, sort_keys=True) == before  # nothing stored on the card


def test_per_card_hold_continues_to_price_only_card_in_same_tick(tmp_path: Path) -> None:
    store = ReplicationAdmissionStore(tmp_path)
    registrar, reg_calls = _recording_registrar()
    matched_ids: list[str] = []
    resolver_calls: list[dict[str, Any]] = []

    state = ControllerState(
        controller_id="c", controller_name="alpha-replication-controller",
        environment="test", tenant_id=TENANT, deployment={"git_sha": "sha"},
    )
    state_store = ControllerStateStore(tmp_path / "state.json")
    state_store.save(state)
    config = ReplicationControllerConfig(
        database_url="postgresql://test", registry_url="http://registry.test",
        state_path=tmp_path / "state.json", data_dir=tmp_path,
        seed_store_path=tmp_path / "none.jsonl", authority=FakeAuthority(),
        admission_store=store,
        card_registrar=registrar,
        card_matcher=lambda e, d: matched_ids.append(e["registry_id"]) or True,
        demands_provider=lambda t: [{"tenant_id": t, "demand_id": "dem-1", "persona_id": "persona-1"}],
        dataset_resolver=lambda b: resolver_calls.append(dict(b)) or _current_dataset(b),
    )
    config.memory_probe = lambda: (100 * MIB, 1024 * MIB)

    drafts = [
        _draft_entry("reg-margin-1", _price_plus_margin_artifact("strat-reg-margin-1")),
        _draft_entry("reg-idx-1", _index_only_artifact("strat-reg-idx-1")),
        _draft_entry("reg-px-1", _price_only_artifact("strat-reg-px-1")),
    ]
    with mock.patch.object(rc, "_list_card_admission_drafts", return_value=drafts), \
         mock.patch.object(rc, "_get_approved_specs_for_strategy", return_value=[]):
        result = run_controller_tick(config=config, state=state, store=state_store, writer=None)

    assert matched_ids == ["reg-px-1"]  # held cards never hit matcher
    assert len(resolver_calls) == 1  # dataset loaded only for the price-only card
    assert [a["registry_id"] for a in result["reconcile"]["card_admissions"]] == ["reg-px-1"]
    assert result["reconcile"]["card_admissions"][0]["status"] == "admitted"
    assert store.get_admission(TENANT, "reg-px-1") is not None
    assert store.get_admission(TENANT, "reg-margin-1") is None
    assert store.get_admission(TENANT, "reg-idx-1") is None
    assert result["reconcile"]["card_path"]["held_drafts"] == 2
    assert result["reconcile"]["card_path"]["held_by_missing_dataset"] == {
        "tw_index_daily": 1,
        "tw_margin_transactions": 1,
    }


# --- Criterion 4 & 5: 77 held cards + 1 price-only card across paged ticks + visibility --------------------

def _install_paged_draft_transport(
    monkeypatch: pytest.MonkeyPatch, drafts: list[dict[str, Any]]
) -> list[str]:
    requested_urls: list[str] = []

    def fake_urlopen(req: Any, timeout: float = 5) -> Any:
        url = req.full_url
        requested_urls.append(url)
        parsed = urllib.parse.urlsplit(url)
        params = urllib.parse.parse_qs(parsed.query)
        if params.get("view") == ["card_admission_drafts"]:
            page_size = int(params.get("page_size", ["20"])[0])
            token = params.get("page_token", [None])[0]
            start = 0 if token is None else int(token)
            chunk = drafts[start : start + page_size]
            next_token = str(start + page_size) if start + page_size < len(drafts) else None
            body = json.dumps({
                "items": [{"entry": e} for e in chunk],
                "next_page_token": next_token,
            }).encode("utf-8")
            return mock.MagicMock(
                __enter__=lambda s: mock.Mock(read=lambda: body),
                __exit__=lambda *a: False,
            )
        raise AssertionError(f"unexpected URL {url}")

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    return requested_urls


def test_77_held_cards_followed_by_price_only_card_admitted_within_two_ticks_and_counted_accurately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Build 77 held cards (real rule shapes: 35 margin, 22 index, 20 margin+flows) + 1 price-only card at #78.
    drafts: list[dict[str, Any]] = []
    for i in range(35):
        rid = f"reg-margin-{i:03d}"
        drafts.append(_draft_entry(rid, _price_plus_margin_artifact(f"strat-{rid}")))
    for i in range(22):
        rid = f"reg-idx-{i:03d}"
        drafts.append(_draft_entry(rid, _index_only_artifact(f"strat-{rid}")))
    for i in range(20):
        rid = f"reg-mix-{i:03d}"
        drafts.append(_draft_entry(rid, _two_unserved_datasets_artifact(
            f"strat-{rid}",
            first=("tw_margin_transactions", "margin_balance", 0, "daily"),
            second=("tw_institutional_flows", "foreign_net_shares", 0, "daily"),
        )))
    price_rid = "reg-price-only-078"
    drafts.append(_draft_entry(price_rid, _price_only_artifact(f"strat-{price_rid}")))
    assert len(drafts) == 78

    urls = _install_paged_draft_transport(monkeypatch, drafts)
    store = ReplicationAdmissionStore(tmp_path)
    registrar, reg_calls = _recording_registrar()
    matched_ids: list[str] = []
    resolver_calls: list[dict[str, Any]] = []

    state = ControllerState(
        controller_id="c", controller_name="alpha-replication-controller",
        environment="test", tenant_id=TENANT, deployment={"git_sha": "sha"},
    )
    state_store = ControllerStateStore(tmp_path / "state.json")
    state_store.save(state)
    config = ReplicationControllerConfig(
        database_url="postgresql://test", registry_url="http://registry.test",
        state_path=tmp_path / "state.json", data_dir=tmp_path,
        seed_store_path=tmp_path / "none.jsonl", authority=FakeAuthority(),
        admission_store=store,
        card_registrar=registrar,
        card_matcher=lambda e, d: matched_ids.append(e["registry_id"]) or True,
        demands_provider=lambda t: [{"tenant_id": t, "demand_id": "dem-1", "persona_id": "persona-1"}],
        dataset_resolver=lambda b: resolver_calls.append(dict(b)) or _current_dataset(b),
    )
    config.memory_probe = lambda: (100 * MIB, 1024 * MIB)

    with mock.patch.object(rc, "_get_approved_specs_for_strategy", return_value=[]):
        # Tick 1: reads 3 pages (60 held cards). Zero matcher, dataset, Governance, or Registry write calls.
        tick1 = run_controller_tick(config=config, state=state, store=state_store, writer=None)
        assert len(urls) == 3  # 3 pages of 20 = 60 drafts
        assert config.card_draft_cursor == "60"
        assert tick1["reconcile"]["card_admissions"] == []
        assert matched_ids == []
        assert resolver_calls == []
        assert reg_calls == []
        assert store.list_admissions() == []
        assert tick1["reconcile"]["card_path"]["held_drafts"] == 0  # pass not complete yet

        # Tick 2: reads page 4 (17 held + 1 price-only). Admits price-only card and finishes full pass!
        tick2 = run_controller_tick(config=config, state=state, store=state_store, writer=None)

    assert config.card_draft_cursor is None
    assert matched_ids == [price_rid]
    assert len(resolver_calls) == 1
    assert store.get_admission(TENANT, price_rid) is not None
    assert len(store.list_admissions()) == 1
    assert [a["registry_id"] for a in tick2["reconcile"]["card_admissions"]] == [price_rid]
    assert tick2["reconcile"]["card_admissions"][0]["status"] == "admitted"
    # Visibility on both returned state and persisted controller_state.json
    expected_counts = {
        "tw_index_daily": 22,
        "tw_institutional_flows": 20,
        "tw_margin_transactions": 55,  # 35 margin-only + 20 mix(margin + flows)
    }
    for card_path in (tick2["reconcile"]["card_path"], state_store.load().reconcile["card_path"]):
        assert card_path["held_drafts"] == 77
        assert card_path["held_by_missing_dataset"] == expected_counts
    # Size bounded by distinct missing datasets, never per-draft
    assert len(tick2["reconcile"]["card_path"]["held_by_missing_dataset"]) == 3


def test_price_only_card_at_start_of_pass_still_produces_exact_full_pass_held_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When admission stops early on newly_admitted in tick 1, the remaining already-fetched drafts in
    that tick are still tallied in memory (with zero owner calls) so the full-pass count stays exact."""
    price_rid = "reg-price-only-000"
    drafts: list[dict[str, Any]] = [_draft_entry(price_rid, _price_only_artifact(f"strat-{price_rid}"))]
    for i in range(77):
        rid = f"reg-margin-{i:03d}"
        drafts.append(_draft_entry(rid, _price_plus_margin_artifact(f"strat-{rid}")))

    _install_paged_draft_transport(monkeypatch, drafts)
    store = ReplicationAdmissionStore(tmp_path)
    registrar, _ = _recording_registrar()
    matched_ids: list[str] = []

    state = ControllerState(
        controller_id="c", controller_name="alpha-replication-controller",
        environment="test", tenant_id=TENANT, deployment={"git_sha": "sha"},
    )
    state_store = ControllerStateStore(tmp_path / "state.json")
    state_store.save(state)
    config = ReplicationControllerConfig(
        database_url="postgresql://test", registry_url="http://registry.test",
        state_path=tmp_path / "state.json", data_dir=tmp_path,
        seed_store_path=tmp_path / "none.jsonl", authority=FakeAuthority(),
        admission_store=store,
        card_registrar=registrar,
        card_matcher=lambda e, d: matched_ids.append(e["registry_id"]) or True,
        demands_provider=lambda t: [{"tenant_id": t, "demand_id": "dem-1", "persona_id": "persona-1"}],
        dataset_resolver=_current_dataset,
    )
    config.memory_probe = lambda: (100 * MIB, 1024 * MIB)

    with mock.patch.object(rc, "_get_approved_specs_for_strategy", return_value=[]):
        run_controller_tick(config=config, state=state, store=state_store, writer=None)
        tick2 = run_controller_tick(config=config, state=state, store=state_store, writer=None)

    assert matched_ids == [price_rid]
    assert tick2["reconcile"]["card_path"]["held_drafts"] == 77
    assert tick2["reconcile"]["card_path"]["held_by_missing_dataset"] == {"tw_margin_transactions": 77}


# --- Criterion 1 & 5: held card admitted automatically once gate market gains its dataset ------------------

def test_held_card_admitted_automatically_after_gate_market_definition_gains_dataset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = ReplicationAdmissionStore(tmp_path)
    registrar, calls = _recording_registrar()
    state = ControllerState(
        controller_id="c", controller_name="alpha-replication-controller",
        environment="test", tenant_id=TENANT, deployment={"git_sha": "sha"},
    )
    state_store = ControllerStateStore(tmp_path / "state.json")
    state_store.save(state)
    config = ReplicationControllerConfig(
        database_url="postgresql://test", registry_url="http://registry.test",
        state_path=tmp_path / "state.json", data_dir=tmp_path,
        seed_store_path=tmp_path / "none.jsonl", authority=FakeAuthority(),
        admission_store=store,
        card_registrar=registrar,
        card_matcher=lambda e, d: True,
        demands_provider=lambda t: [{"tenant_id": t, "demand_id": "dem-1", "persona_id": "persona-1"}],
        dataset_resolver=_current_dataset,
    )
    config.memory_probe = lambda: (100 * MIB, 1024 * MIB)

    draft = _draft_entry("reg-margin-later", _price_plus_margin_artifact("strat-reg-margin-later"))
    draft_snapshot = copy.deepcopy(draft)

    with mock.patch.object(rc, "_list_card_admission_drafts", return_value=[draft]), \
         mock.patch.object(rc, "_get_approved_specs_for_strategy", return_value=[]):
        tick1 = run_controller_tick(config=config, state=state, store=state_store, writer=None)
        assert tick1["reconcile"]["card_admissions"] == []
        assert tick1["reconcile"]["card_path"]["held_drafts"] == 1
        assert tick1["reconcile"]["card_path"]["held_by_missing_dataset"] == {"tw_margin_transactions": 1}
        assert calls == [] and store.list_admissions() == []
        assert draft == draft_snapshot

        # Now the gate market carries tw_margin_transactions: no manual step on the draft or queue.
        monkeypatch.setattr(
            tds,
            "GATE_MARKET_SERVED_DATASETS",
            tds.GATE_MARKET_SERVED_DATASETS | {"tw_margin_transactions"},
        )
        tick2 = run_controller_tick(config=config, state=state, store=state_store, writer=None)

    assert [a["registry_id"] for a in tick2["reconcile"]["card_admissions"]] == ["reg-margin-later"]
    assert tick2["reconcile"]["card_admissions"][0]["status"] == "admitted"
    assert store.get_admission(TENANT, "reg-margin-later") is not None
    assert tick2["reconcile"]["card_path"]["held_drafts"] == 0
    assert tick2["reconcile"]["card_path"]["held_by_missing_dataset"] == {}


# --- Criterion 3: already-admitted card with unserved inputs never ends as insufficient_history ------------

def test_already_admitted_unserved_card_does_not_end_insufficient_history_spend_trial_or_block_has_waiting(
    tmp_path: Path,
) -> None:
    authority = FakeAuthority()
    queue = AlphaReplicationQueue(tmp_path)
    resolver_calls: list[dict[str, Any]] = []
    worker = AlphaRevalidationWorker(
        queue,
        tmp_path,
        authority=authority,
        registry_url="http://registry.test",
        lease_seconds=300,
        dataset_resolver=lambda b: resolver_calls.append(dict(b)) or _current_dataset(b),
        memory_probe=lambda: (100 * MIB, 1024 * MIB),
    )
    worker._backtest_run_store = mock.Mock()

    # Simulate an already-admitted unserved card (e.g. admitted before this guard or via
    # POST /api/research-orchestrator/alpha-replication/admissions) alongside a price-only card.
    unserved_payload, unserved_entry = _approved_card_pair(
        "reg-card-unserved-1.0.0",
        _two_unserved_datasets_artifact(
            "strat-unserved",
            first=("tw_margin_transactions", "margin_balance", 0, "daily"),
            second=("tw_index_daily", "change_percent", 0, "daily"),
        ),
    )
    price_payload, price_entry = _approved_card_pair(
        "reg-card-price-1.0.0",
        _price_only_artifact("strat-price"),
    )
    queue.enqueue(unserved_payload)
    assert queue.has_waiting(TENANT, source_kind="card") is True

    entries = {
        unserved_payload["strategy_spec_id"]: unserved_entry,
        price_payload["strategy_spec_id"]: price_entry,
    }
    gate_calls: list[Any] = []
    family_path = tmp_path / "family_trial_counts.json"

    def evaluate(gate: Any, request: Any) -> FakeGateResponse:
        gate_calls.append(request)
        gate._trial_counter_store.increment("card-family")
        return FakeGateResponse(passed=False, summary="rejected: oos sharpe")

    with mock.patch.object(worker, "_fetch_strategy_spec_entry", side_effect=lambda sid: entries[sid]), \
         mock.patch(
             "services.research.vectorbt.adapter.vectorbt_adapter.run_replication_backtest_protocol",
             side_effect=lambda **kw: {
                 "backtest_run_id": kw["run_id"], "status": "completed", "in_sample": {}, "out_of_sample": {},
             },
         ), \
         mock.patch("services.research.replication.gate.ReplicationGate.evaluate_candidate", evaluate):
        result = worker.run_once(tenant_id=TENANT)

    stored = queue.get_entry(TENANT, unserved_payload["strategy_spec_id"])
    assert stored is not None
    assert stored["status"] == "rejected"
    assert stored["status"] != "insufficient_history"
    assert stored["rejection_reason"] == "needs_data:tw_index_daily,tw_margin_transactions"
    assert stored["gate_result"] == {
        "admission_status": "rejected",
        "evaluated": False,
        "summary": "needs_data:tw_index_daily,tw_margin_transactions",
    }
    assert result["insufficient_history_strategy_spec_ids"] == []
    assert result["rejected_strategy_spec_ids"] == [unserved_payload["strategy_spec_id"]]
    assert result["card_evaluations"] == 0
    assert result["errors"] == []
    assert resolver_calls == []  # never loaded the gate dataset
    assert gate_calls == []  # never ran the gate
    assert authority.tasks == {} and authority.runs == {}
    from services.research.replication.gate import FamilyTrialCounterStore

    assert FamilyTrialCounterStore(family_path).family_total("card-family") == 0

    # Critical: cannot block other cards through has_waiting!
    assert queue.has_waiting(TENANT, source_kind="card") is False

    # Next card can be admitted immediately and evaluated cleanly.
    registrar, _ = _recording_registrar()
    config = ReplicationControllerConfig(
        database_url="postgresql://test", registry_url="http://registry.test",
        state_path=tmp_path / "state.json", data_dir=tmp_path,
        seed_store_path=tmp_path / "none.jsonl", authority=authority,
        admission_store=ReplicationAdmissionStore(tmp_path),
        card_registrar=registrar, card_matcher=lambda e, d: True,
        demands_provider=lambda t: [{"tenant_id": t, "demand_id": "dem-1", "persona_id": "persona-1"}],
        dataset_resolver=_current_dataset,
    )
    config.memory_probe = lambda: (100 * MIB, 1024 * MIB)
    next_draft = _draft_entry("reg-next-price", _price_only_artifact("strat-reg-next-price"))
    with mock.patch.object(rc, "_list_card_admission_drafts", return_value=[next_draft]):
        admit_out = rc._admit_card_specs(config, TENANT, queue)
    assert admit_out and admit_out[0]["status"] == "admitted" and admit_out[0]["registry_id"] == "reg-next-price"


def test_card_admission_switch_default_remains_off_and_unserved_helper_sorts_deduplicates() -> None:
    assert card_admission_enabled({}) is False
    art = _two_unserved_datasets_artifact(
        "strat-dup",
        first=("tw_margin_transactions", "margin_balance", 0, "daily"),
        second=("tw_margin_transactions", "short_balance", 0, "daily"),
    )
    assert card_unserved_datasets(_draft_entry("r-dup", art)) == ("tw_margin_transactions",)


def test_has_waiting_preserves_last_full_pass_held_counts_and_deferred_mid_pass_still_tallies_all_drafts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When admission defers mid-pass (shared data/memory failure), remaining already-fetched drafts are
    still tallied in memory with zero extra owner calls; and a subsequent waiting tick preserves the
    completed pass snapshot untouched."""
    drafts = [
        _draft_entry("reg-px-defer", _price_only_artifact("strat-reg-px-defer")),
        _draft_entry("reg-margin-defer", _price_plus_margin_artifact("strat-reg-margin-defer")),
        _draft_entry("reg-idx-defer", _index_only_artifact("strat-reg-idx-defer")),
    ]
    store = ReplicationAdmissionStore(tmp_path)
    registrar, calls = _recording_registrar()
    state = ControllerState(
        controller_id="c", controller_name="alpha-replication-controller",
        environment="test", tenant_id=TENANT, deployment={"git_sha": "sha"},
    )
    state_store = ControllerStateStore(tmp_path / "state.json")
    state_store.save(state)
    config = ReplicationControllerConfig(
        database_url="postgresql://test", registry_url="http://registry.test",
        state_path=tmp_path / "state.json", data_dir=tmp_path,
        seed_store_path=tmp_path / "none.jsonl", authority=FakeAuthority(),
        admission_store=store,
        card_registrar=registrar, card_matcher=lambda e, d: True,
        demands_provider=lambda t: [{"tenant_id": t, "demand_id": "dem-1", "persona_id": "persona-1"}],
        dataset_resolver=lambda b: None,  # triggers deferred on the price-only draft
    )
    config.memory_probe = lambda: (100 * MIB, 1024 * MIB)

    with mock.patch.object(rc, "_list_card_admission_drafts", return_value=drafts), \
         mock.patch.object(rc, "_get_approved_specs_for_strategy", return_value=[]):
        tick1 = run_controller_tick(config=config, state=state, store=state_store, writer=None)
    assert calls == []
    assert tick1["reconcile"]["card_admissions"] == [
        {"status": "deferred", "reason": "evaluation_data_unavailable:no_records", "registry_id": "reg-px-defer"}
    ]
    assert tick1["reconcile"]["card_path"]["held_drafts"] == 2
    assert tick1["reconcile"]["card_path"]["held_by_missing_dataset"] == {
        "tw_index_daily": 1,
        "tw_margin_transactions": 1,
    }

    # Now enqueue a waiting card: next tick returns waiting without touching Registry or wiping held counts.
    waiting_payload, _ = _approved_card_pair("reg-waiting-1", _price_only_artifact("strat-waiting-1"))
    AlphaReplicationQueue(tmp_path).enqueue(waiting_payload)
    with mock.patch.object(rc, "_list_card_admission_drafts", side_effect=AssertionError("must not read drafts")), \
         mock.patch.object(rc, "_get_approved_specs_for_strategy", return_value=[]), \
         mock.patch.object(AlphaRevalidationWorker, "run_once", return_value={"processed": 0}):
        tick2 = run_controller_tick(config=config, state=state, store=state_store, writer=None)
    assert tick2["reconcile"]["card_admissions"] == [
        {"status": "waiting", "reason": "admitted_card_awaiting_evaluation"}
    ]
    assert tick2["reconcile"]["card_path"]["held_drafts"] == 2
    assert tick2["reconcile"]["card_path"]["held_by_missing_dataset"] == {
        "tw_index_daily": 1,
        "tw_margin_transactions": 1,
    }


@pytest.mark.parametrize("ds,field,unsupported", [
    ("tw_index_daily", "close", "change_percent"),
    ("tw_valuation_bwibbu", "pe_ratio", "pb_ratio"),
])
def test_mixed_support_is_field_scoped_and_requires_readiness(tmp_path, ds, field, unsupported):
    def draft(name):
        return _draft_entry("reg-mixed", _two_unserved_datasets_artifact(
            "mixed", first=("tw_quarterly_statements", "eps", 45, "quarterly"),
            second=(ds, name, 0, "daily"),
        ))

    registrar, calls = _recording_registrar()
    matcher = mock.Mock(return_value=True)
    owner = CardSpecAdmissionOwner(registrar=registrar, store=ReplicationAdmissionStore(tmp_path),
                                   matcher=matcher)
    demands = [{"tenant_id": TENANT, "demand_id": "dem-1", "persona_id": "persona-1"}]
    bad = draft(unsupported)
    assert owner.admit(bad, demands)["reason"] == f"needs_data:{ds}"
    matcher.assert_not_called()
    good = draft(field)
    assert card_unserved_datasets(good) == ()
    outcome = owner.admit(good, demands)
    assert outcome["status"] == "draft" and f"needs_data:{ds}.{field}:coverage=0/0" in outcome["reason"]
    assert not calls
    inputs = good["metadata"]["strategy_spec"]["metadata"]["strategy_artifact"]["strategy_logic"]["inputs"]
    assert tds.unserved_gate_market_datasets([inputs[-1]]) == (ds,)
    for unknown in (unsupported, "", "unknown"):
        assert tds.unserved_gate_market_datasets([*inputs, {**inputs[-1], "field": unknown}]) == (ds,)
