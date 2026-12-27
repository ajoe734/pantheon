"""A screened daily FLAT exit settles the inventory that actually filled (real vectorbt).

``ledger`` below is an independent pure-Python settlement of the same decisions and bars: it shares no
code with the adapter or vectorbt, so reviewers can recompute every quantity, fee, tax and metric.
"""
import math

import pytest

pytest.importorskip("vectorbt")

from services.research.replication.tests import test_gate_screen_contribution as contribution
from services.research.template_demand_search import _COMPILE_CONVENTION, compile_template
from services.research.tests.test_persona_cycle_demand_integration import twse_recorded_dataset
from services.research.tests.test_template_demand_search import entries, governed_view, market_from_dataset
from services.research.vectorbt.adapter import vectorbt_adapter as va

COMMISSION = 0.001425


def ledger(instrument, bars, views, quantity, init_cash):
    """Next-open fills of ``(action, target_direction)`` decisions; marks at the close."""
    tax_rate = 0.001 if instrument.startswith("00") else 0.003
    cash, position, fills, equity = float(init_cash), 0.0, [], []
    for index, bar in enumerate(bars):
        if index:
            action, target = views[index - 1]
            price = va.usable_open(bar[0])
            if action != "HOLD" and price is not None:
                size = -position if target == "FLAT" else quantity if action == "BUY" else -quantity
                if size > 0:
                    size = min(size, cash / (price * (1 + COMMISSION)))
                if abs(size) > 1e-9:
                    commission = abs(size) * price * COMMISSION
                    tax = abs(size) * price * tax_rate if size < 0 else 0.0
                    cash -= size * price + commission + tax
                    position += size
                    fills.append({"index": index, "size": size, "commission": commission, "tax": tax,
                                  "position": position})
        equity.append(cash + position * bar[3])
    returns = [after / before - 1 for before, after in zip([init_cash] + equity, equity)]
    mean = sum(returns) / len(returns)
    deviation = math.sqrt(sum((r - mean) ** 2 for r in returns) / (len(returns) - 1))
    peak, drawdown = equity[0], 0.0
    for value in equity:
        peak = max(peak, value)
        drawdown = max(drawdown, (peak - value) / peak)
    return fills, {
        "total_return": equity[-1] / init_cash - 1,
        "sharpe_ratio": mean / deviation * math.sqrt(365) if deviation > 1e-12 else float("nan"),
        "max_drawdown": drawdown, "final_portfolio_value": equity[-1], "net_position": position,
        "trade_count": len(fills),
        "total_commission_paid": sum(f["commission"] for f in fills),
        "total_transaction_tax_paid": sum(f["tax"] for f in fills),
        "total_fees_paid": sum(f["commission"] + f["tax"] for f in fills),
    }


def assert_matches(metrics, expected):
    for key, value in expected.items():
        assert metrics[key] == pytest.approx(value, rel=2e-6, abs=2e-6, nan_ok=True), key


@pytest.fixture(autouse=True)
def real_backend(monkeypatch):
    monkeypatch.setenv("PANTHEON_VECTORBT_BACKEND", "real")


@pytest.fixture(scope="module")
def recorded():
    """2330 + 0050 + 2883 recorded bars, first 66 common sessions, compiled KMID template."""
    dataset = governed_view()
    extra = twse_recorded_dataset(["2883"])
    rows = [{**r, "instrument": "2883.TW", "traded_value": r["close"] * r["volume"],
             "available_time": r["date"] + "T08:00:00Z"} for r in extra["records"]]
    dataset["records"] = sorted(dataset["records"] + rows, key=lambda r: (r["date"], r["instrument"]))
    dataset["source_dataset_refs"] = list(dataset["source_dataset_refs"]) + extra["source_dataset_refs"]
    symbols = sorted({r["instrument"] for r in dataset["records"]})
    common = sorted(set.intersection(*(
        {r["date"] for r in dataset["records"] if r["instrument"] == s} for s in symbols)))
    assert len(common) == 473
    dataset["records"] = [r for r in dataset["records"] if r["date"] in set(common[:66])]
    assert len(dataset["records"]) == 198
    dataset["candidate_pool_market"] = market_from_dataset(dataset)
    entry = entries("qlib_alpha158:KMID")[0]["entry"]
    artifact = compile_template(
        entry["metadata"]["alpha_template"], universe=symbols,
        demand={"tenant_id": "t", "demand_id": "rd-isolated-qa"},
        source_ref="registry:" + entry["registry_id"], dataset=dataset)
    dataset["strategy_id"] = artifact["strategy_id"]
    return va.GovernedVectorbtInputAdapter().prepare(dataset), artifact


def run(prepared, artifact, **config):
    return va.VectorbtBackend().run(prepared, va.BacktestConfig(
        strategy_artifact=artifact, apply_taiwan_fill_costs=True, **config)).per_instrument_metrics


@pytest.mark.parametrize("init_cash", [100_000.0, 500.0, 1e-7])
def test_recorded_adds_then_flat_end_with_zero_inventory(recorded, init_cash):
    """Complete (100000), partial (500) and unfilled (1e-7) entries, then FLAT."""
    prepared, artifact = recorded
    views, _ = va._screened_artifact_replay(prepared, artifact)
    assert [(i, v["action"], v["target_direction"]) for i, v in enumerate(views["2330.TW"])
            if v["action"] != "HOLD"][-3:] == [(62, "BUY", "LONG"), (63, "BUY", "LONG"), (64, "SELL", "FLAT")]
    metrics = run(prepared, artifact, init_cash=init_cash)["2330.TW"]
    assert metrics["net_position"] == pytest.approx(0.0, abs=1e-9)
    _, expected = ledger(
        "2330", prepared.ohlcv_by_instrument["2330.TW"],
        [(v["action"], v.get("target_direction")) for v in views["2330.TW"]],
        float(artifact["parameters"]["order_quantity"]), init_cash)
    if init_cash < 1:  # nothing affordable: the later exit must not open a short
        assert metrics["trade_count"] == 0 and metrics["total_fees_paid"] == 0
    else:
        assert_matches(metrics, expected)


def synthetic(monkeypatch, decisions, *, opens=None, init_cash=100_000.0, **config):
    """Injected decisions, real order sizing and real vectorbt fills. Decision i fills at open i+1."""
    prices = opens or [100.0, 101.0, 90.0, 95.0, 105.0, 98.0]
    bars = tuple((o, (o or 100.0) + 1, (o or 100.0) - 1, 100.0, 1000.0) for o in prices)
    days = tuple(f"2026-01-{5 + i:02d}" for i in range(len(bars)))
    views = [{"action": "HOLD", "target_direction": None} for _ in bars]
    for index, (action, target) in decisions.items():
        views[index] = {"action": action, "target_direction": target}
    monkeypatch.setattr(va, "_screened_artifact_view_sequence", lambda *_: {"2330.TW": views})
    monkeypatch.setattr(va, "_require_artifact_frequency", lambda *_: None)
    prepared = va.PreparedVectorbtDataset(
        dataset_id="synthetic", strategy_id="s", source_dataset_refs=("t",), source_strategy_spec_id="",
        instruments=("2330.TW",), bars_per_instrument={"2330.TW": len(bars)},
        ohlcv_by_instrument={"2330.TW": bars}, data_frequency="daily", num_instruments=1,
        total_bars=len(bars), dates_by_instrument={"2330.TW": days}, features_by_instrument={})
    artifact = {"parameters": {"order_quantity": 10}, "strategy_logic": {"kind": "factor_rule_v1", "screen": {}}}
    metrics = run(prepared, artifact, init_cash=init_cash, **config)["2330.TW"]
    expected = ledger("2330", bars, [(v["action"], v["target_direction"]) for v in views], 10.0, init_cash)
    return metrics, expected


@pytest.mark.parametrize("decisions,init_cash", [
    ({0: ("SELL", "SHORT"), 2: ("BUY", "FLAT")}, 100_000.0),                                # short, cover
    ({0: ("SELL", "SHORT"), 1: ("SELL", "SHORT"), 3: ("BUY", "FLAT")}, 100_000.0),          # short adds
    ({0: ("BUY", "LONG"), 1: ("BUY", "LONG"), 2: ("SELL", "FLAT")}, 1500.0),                # cash-limited add
    ({0: ("SELL", "FLAT"), 2: ("BUY", "FLAT")}, 100_000.0),                                 # nothing held
])
def test_long_and_short_exits_close_actual_quantity(monkeypatch, decisions, init_cash):
    metrics, (fills, expected) = synthetic(monkeypatch, decisions, init_cash=init_cash)
    assert metrics["net_position"] == pytest.approx(0.0, abs=1e-9)
    assert all(f["tax"] == 0 for f in fills if f["size"] > 0)
    assert_matches(metrics, expected)


def test_missing_open_takes_no_fill_on_entry_or_exit(monkeypatch):
    # Entry open missing: the later exit has nothing to close.
    metrics, _ = synthetic(monkeypatch, {0: ("BUY", "LONG"), 2: ("SELL", "FLAT")},
                           opens=[100.0, 0.0, 90.0, 95.0, 105.0, 98.0])
    assert metrics["trade_count"] == 0 and metrics["net_position"] == 0
    # Exit open missing: the position is kept and the decision recorded, never filled at the close.
    metrics, (_, expected) = synthetic(monkeypatch, {0: ("BUY", "LONG"), 2: ("SELL", "FLAT")},
                                       opens=[100.0, 101.0, 90.0, 0.0, 105.0, 98.0])
    assert metrics["net_position"] == 10.0
    assert metrics["unfilled_decisions"] == [
        {"decision_date": "2026-01-07", "fill_date": "2026-01-08", "reason": va.NO_OPEN_PRICE}]
    assert_matches(metrics, expected)


def test_legacy_close_fill_convention_keeps_recorded_signed_sizes(monkeypatch):
    metrics, _ = synthetic(monkeypatch, {0: ("BUY", "LONG"), 1: ("BUY", "LONG"), 2: ("SELL", "FLAT")},
                           fill_convention=va.LEGACY_FILL_CONVENTION)
    assert metrics["net_position"] == 10.0


def test_pre_fix_evaluations_are_not_reused():
    assert "flat_exit_actual_inventory.v1" in _COMPILE_CONVENTION


def test_gate_screen_and_control_runs_match_independent_ledger(monkeypatch):
    """Every instrument of every window behind the recorded 0050 assertions, screened and control."""
    checked, out_of_sample = [], {}
    real = va.VectorbtBackend.run

    def recording(self, dataset, config):
        result = real(self, dataset, config)
        if "screen" in config.strategy_artifact["strategy_logic"]:
            views, _ = va._screened_artifact_replay(dataset, config.strategy_artifact)
            expected = {}
            for inst, metrics in result.per_instrument_metrics.items():
                _, expected[inst] = ledger(
                    inst, dataset.ohlcv_by_instrument[inst],
                    [(v["action"], v.get("target_direction")) for v in views[inst]],
                    float(config.strategy_artifact["parameters"]["order_quantity"]), config.init_cash)
                assert_matches(metrics, expected[inst])
                checked.append((dataset.dataset_id, inst))
            if dataset.dataset_id.endswith(":out_of_sample"):
                out_of_sample[len(out_of_sample)] = expected
        return result

    monkeypatch.setattr(va.VectorbtBackend, "run", recording)
    _, request, _, result = contribution.evaluate(contribution.artifact("top", pool_count=2))
    assert len(checked) == 36  # 3 instruments x (full, IS, OOS, 3 folds) x (screened, control)
    screened = out_of_sample[0].values()
    reported = request.backtest_evaluation["out_of_sample"]
    for key in ("total_return", "sharpe_ratio", "max_drawdown"):
        assert reported[key] == pytest.approx(sum(m[key] for m in screened) / 3, abs=2e-6), key
    assert reported["trade_count"] == sum(m["trade_count"] for m in screened)
    control = result.details["screen_contribution"]["control_oos_sharpe"]
    assert control == pytest.approx(sum(m["sharpe_ratio"] for m in out_of_sample[1].values()) / 3, abs=2e-6)
