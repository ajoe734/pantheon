"""Unit tests for the governed vectorbt input adapter and stub backend."""
from __future__ import annotations

import copy
import importlib.util
import math
import os
import json
import sys

import pytest
import unittest
from unittest import mock
from datetime import date, timedelta
from pathlib import Path

SERVICE_DIR = Path(__file__).resolve().parent
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))

from adapter.vectorbt_adapter import (
    BacktestConfig,
    GovernedVectorbtInputAdapter,
    StubVectorbtBackend,
    VectorbtWorkflowError,
    run_vectorbt_workflow,
)

# --- Fixtures ---

def _make_records(instrument: str, base: float = 100.0, n: int = 35) -> list[dict]:
    records = []
    price = base
    start_date = date(2024, 1, 1)
    for i in range(n):
        price = price * (1.0 + (0.005 if i % 3 != 0 else -0.008))
        records.append(
            {
                "instrument": instrument,
                "date": (start_date + timedelta(days=i)).isoformat(),
                "open": round(price * 0.998, 4),
                "high": round(price * 1.005, 4),
                "low": round(price * 0.995, 4),
                "close": round(price, 4),
                "volume": 1_000_000 + i * 5000,
            }
        )
    return records


MINIMAL_DATASET: dict = {
    "dataset_id": "dataset:test-daily",
    "strategy_id": "test-strategy",
    "source_dataset_refs": ["dataset:test-source"],
    "data_frequency": "daily",
    "records": _make_records("AAA") + _make_records("BBB", base=50.0),
}


# --- GovernedVectorbtInputAdapter ---

class TestGovernedVectorbtInputAdapter(unittest.TestCase):

    def test_happy_path_produces_expected_shape(self) -> None:
        ds = GovernedVectorbtInputAdapter().prepare(MINIMAL_DATASET)
        self.assertEqual(ds.strategy_id, "test-strategy")
        self.assertEqual(ds.num_instruments, 2)
        self.assertIn("AAA", ds.instruments)
        self.assertIn("BBB", ds.instruments)
        self.assertEqual(ds.total_bars, 35 * 2)

    def test_mixed_dated_undated_feature_sequences_rejected(self) -> None:
        n = 35
        mixed = [{"value": 0, "event_time": "2022-12-01"}] + [float(i % 4) for i in range(1, n)]
        for feats in (
            {"rev_yoy": mixed},
            {"rev": {"yoy": mixed}},
            {"rev_yoy": [{"value": 0, "event_time": "2022-12-01"}, {"value": 1}]},
            {"rev_yoy": [("2022-12-01", 0.0)] + [float(i % 4) for i in range(1, n)]},
            {"rev_yoy": [["2022-12-01", 0.0]] + [float(i % 4) for i in range(1, n)]},
            {"rev": {"yoy": [("2022-12-01", 0.0)] + [float(i % 4) for i in range(1, n)]}},
        ):
            bad = copy.deepcopy(MINIMAL_DATASET)
            bad["features_by_instrument"] = {"AAA": feats}
            with self.assertRaisesRegex(VectorbtWorkflowError, "mixes dated and undated"):
                GovernedVectorbtInputAdapter().prepare(bad)

    def test_fully_dated_feature_sequences_accepted(self) -> None:
        ok = copy.deepcopy(MINIMAL_DATASET)
        ok["features_by_instrument"] = {
            "AAA": {"rev_yoy": [{"value": 1, "event_time": "2022-12-01"}]}
        }
        GovernedVectorbtInputAdapter().prepare(ok)

    def test_fully_dated_pair_sequences_accepted(self) -> None:
        ok = copy.deepcopy(MINIMAL_DATASET)
        ok["features_by_instrument"] = {"AAA": {"rev_yoy": [("2022-12-01", 1.0), ["2023-01-01", 2.0]]}}
        GovernedVectorbtInputAdapter().prepare(ok)

    def test_bars_per_instrument_counted_correctly(self) -> None:
        ds = GovernedVectorbtInputAdapter().prepare(MINIMAL_DATASET)
        self.assertEqual(ds.bars_per_instrument["AAA"], 35)
        self.assertEqual(ds.bars_per_instrument["BBB"], 35)

    def test_missing_ohlcv_field_raises(self) -> None:
        bad = copy.deepcopy(MINIMAL_DATASET)
        del bad["records"][0]["close"]
        with self.assertRaises(VectorbtWorkflowError):
            GovernedVectorbtInputAdapter().prepare(bad)

    def test_missing_dataset_refs_raises(self) -> None:
        bad = copy.deepcopy(MINIMAL_DATASET)
        del bad["source_dataset_refs"]
        with self.assertRaises(VectorbtWorkflowError):
            GovernedVectorbtInputAdapter().prepare(bad)

    def test_single_instrument_raises(self) -> None:
        bad = copy.deepcopy(MINIMAL_DATASET)
        bad["records"] = [r for r in bad["records"] if r["instrument"] == "AAA"]
        with self.assertRaises(VectorbtWorkflowError):
            GovernedVectorbtInputAdapter().prepare(bad)

    def test_too_few_bars_raises(self) -> None:
        short_records = _make_records("AAA", n=10) + _make_records("BBB", n=10)
        bad = {**MINIMAL_DATASET, "records": short_records}
        with self.assertRaises(VectorbtWorkflowError):
            GovernedVectorbtInputAdapter().prepare(bad)

    def test_lineage_preserved_in_output(self) -> None:
        ds = GovernedVectorbtInputAdapter().prepare(MINIMAL_DATASET)
        self.assertIn("dataset:test-source", ds.source_dataset_refs)

    def test_source_dataset_ref_single_fallback(self) -> None:
        alt = {**MINIMAL_DATASET, "source_dataset_ref": "dataset:fallback-source"}
        alt.pop("source_dataset_refs", None)
        ds = GovernedVectorbtInputAdapter().prepare(alt)
        self.assertIn("dataset:fallback-source", ds.source_dataset_refs)

    def test_missing_strategy_id_raises(self) -> None:
        bad = copy.deepcopy(MINIMAL_DATASET)
        del bad["strategy_id"]
        with self.assertRaises(VectorbtWorkflowError):
            GovernedVectorbtInputAdapter().prepare(bad)

    def test_non_numeric_ohlcv_raises(self) -> None:
        bad = copy.deepcopy(MINIMAL_DATASET)
        bad["records"][0]["close"] = "not-a-number"
        with self.assertRaises(VectorbtWorkflowError):
            GovernedVectorbtInputAdapter().prepare(bad)

    def test_missing_date_raises(self) -> None:
        bad = copy.deepcopy(MINIMAL_DATASET)
        del bad["records"][0]["date"]
        with self.assertRaises(VectorbtWorkflowError):
            GovernedVectorbtInputAdapter().prepare(bad)

    def test_invalid_date_format_raises(self) -> None:
        bad = copy.deepcopy(MINIMAL_DATASET)
        bad["records"][0]["date"] = "not-a-date"
        with self.assertRaises(VectorbtWorkflowError):
            GovernedVectorbtInputAdapter().prepare(bad)

    def test_non_zero_padded_month_rejected(self) -> None:
        bad = copy.deepcopy(MINIMAL_DATASET)
        bad["records"][0]["date"] = "2024-1-1"
        with self.assertRaises(VectorbtWorkflowError):
            GovernedVectorbtInputAdapter().prepare(bad)

    def test_non_zero_padded_day_rejected(self) -> None:
        bad = copy.deepcopy(MINIMAL_DATASET)
        bad["records"][0]["date"] = "2024-01-1"
        with self.assertRaises(VectorbtWorkflowError):
            GovernedVectorbtInputAdapter().prepare(bad)

    def test_reversed_date_order_produces_same_ohlcv_as_forward(self) -> None:
        """Reversing record dates for one instrument must produce identical sorted bars."""
        forward = copy.deepcopy(MINIMAL_DATASET)
        reversed_dataset = {
            **MINIMAL_DATASET,
            "records": list(reversed(_make_records("AAA"))) + _make_records("BBB", base=50.0),
        }
        ds_forward = GovernedVectorbtInputAdapter().prepare(forward)
        ds_reversed = GovernedVectorbtInputAdapter().prepare(reversed_dataset)
        self.assertEqual(
            ds_forward.ohlcv_by_instrument["AAA"],
            ds_reversed.ohlcv_by_instrument["AAA"],
        )

    def test_reversed_dates_do_not_affect_backtest_metrics(self) -> None:
        """Unsorted OHLCV input must yield the same per-instrument metrics as sorted input."""
        forward_result = run_vectorbt_workflow(MINIMAL_DATASET)
        reversed_dataset = {
            **MINIMAL_DATASET,
            "records": list(reversed(_make_records("AAA"))) + _make_records("BBB", base=50.0),
        }
        reversed_result = run_vectorbt_workflow(reversed_dataset)
        fwd_metrics = forward_result.artifact_bundle["per_instrument_metrics"]["AAA"]
        rev_metrics = reversed_result.artifact_bundle["per_instrument_metrics"]["AAA"]
        for key in ("total_return", "sharpe_ratio", "max_drawdown", "trade_count", "num_bars"):
            with self.subTest(metric=key):
                self.assertAlmostEqual(fwd_metrics[key], rev_metrics[key], places=6)


# --- StubVectorbtBackend ---

class TestStubVectorbtBackend(unittest.TestCase):

    def _prepared(self) -> object:
        return GovernedVectorbtInputAdapter().prepare(MINIMAL_DATASET)

    def test_produces_per_instrument_metrics(self) -> None:
        ds = self._prepared()
        result = StubVectorbtBackend().run(ds, BacktestConfig())
        self.assertIn("AAA", result.per_instrument_metrics)
        self.assertIn("BBB", result.per_instrument_metrics)

    def test_per_instrument_metrics_keys(self) -> None:
        ds = self._prepared()
        result = StubVectorbtBackend().run(ds, BacktestConfig())
        for inst_metrics in result.per_instrument_metrics.values():
            for key in ("total_return", "sharpe_ratio", "max_drawdown", "trade_count", "num_bars"):
                self.assertIn(key, inst_metrics)

    def test_aggregate_metrics_keys(self) -> None:
        ds = self._prepared()
        result = StubVectorbtBackend().run(ds, BacktestConfig())
        agg = result.aggregate_metrics
        for key in ("num_instruments", "mean_total_return", "mean_sharpe_ratio", "mean_max_drawdown", "total_trades"):
            self.assertIn(key, agg)

    def test_run_id_is_unique(self) -> None:
        ds = self._prepared()
        r1 = StubVectorbtBackend().run(ds, BacktestConfig())
        r2 = StubVectorbtBackend().run(ds, BacktestConfig())
        self.assertNotEqual(r1.run_id, r2.run_id)

    def test_stub_backend_uses_dynamic_params(self) -> None:
        ds = self._prepared()
        # Run with short_window=10, long_window=50
        config = BacktestConfig(strategy_params={"short_window": 10, "long_window": 50})
        result = StubVectorbtBackend().run(ds, config)
        
        # Verify metadata/config
        self.assertEqual(result.backend, "stub_backtest")
        
        # We can verify it was used by checking metrics or just ensuring it runs without error.
        # Stub backend uses these windows in _compute_instrument_metrics
        self.assertIn("AAA", result.per_instrument_metrics)

    def test_backend_label(self) -> None:
        ds = self._prepared()
        result = StubVectorbtBackend().run(ds, BacktestConfig())
        self.assertEqual(result.backend, "stub_backtest")


# --- run_vectorbt_workflow (output envelope) ---

class TestRunVectorbtWorkflow(unittest.TestCase):

    def test_artifact_family(self) -> None:
        result = run_vectorbt_workflow(MINIMAL_DATASET)
        self.assertEqual(result.artifact_bundle["artifact_family"], "vectorbt_backtest")

    def test_framework_field(self) -> None:
        result = run_vectorbt_workflow(MINIMAL_DATASET)
        self.assertEqual(result.artifact_bundle["framework"], "vectorbt")

    def test_governance_no_direct_live_influence(self) -> None:
        result = run_vectorbt_workflow(MINIMAL_DATASET)
        self.assertFalse(result.artifact_bundle["governance"]["direct_live_influence"])

    def test_lean_consumption_is_scoring_only(self) -> None:
        result = run_vectorbt_workflow(MINIMAL_DATASET)
        gov = result.artifact_bundle["governance"]
        self.assertEqual(gov["lean_consumption"], "scoring_only_not_direct_action")

    def test_registry_artifact_type(self) -> None:
        result = run_vectorbt_workflow(MINIMAL_DATASET)
        self.assertEqual(result.registry_entry["artifact_type"], "backtest_result")

    def test_registry_entry_starts_as_draft(self) -> None:
        result = run_vectorbt_workflow(MINIMAL_DATASET)
        self.assertEqual(result.registry_entry["artifact_state"], "draft")

    def test_deployment_stage_is_none(self) -> None:
        result = run_vectorbt_workflow(MINIMAL_DATASET)
        self.assertEqual(result.registry_entry["deployment_summary"]["current_stage"], "none")

    def test_checksum_is_sha256_prefixed(self) -> None:
        result = run_vectorbt_workflow(MINIMAL_DATASET)
        self.assertTrue(result.registry_entry["checksum"].startswith("sha256:"))

    def test_lineage_includes_dataset_refs(self) -> None:
        result = run_vectorbt_workflow(MINIMAL_DATASET)
        lineage = result.registry_entry["lineage"]
        self.assertIn("dataset:test-source", lineage["source_dataset_refs"])

    def test_registry_id_format(self) -> None:
        result = run_vectorbt_workflow(MINIMAL_DATASET)
        self.assertTrue(result.registry_entry["registry_id"].startswith("vbt-backtest-"))

    def test_num_instruments_in_aggregate(self) -> None:
        result = run_vectorbt_workflow(MINIMAL_DATASET)
        self.assertEqual(result.artifact_bundle["aggregate_metrics"]["num_instruments"], 2)


# --- Canonical strategy artifact through the real backend ---

def _momentum_artifact(*, lookback: int = 2, threshold: float = 0.0) -> dict:
    return {
        "artifact_id": "artifact-persona-paper-aa060d53ff712cbba704",
        "strategy_id": "strategy-persona-aa060d53ff712cbba704",
        "version": "1.0.0",
        "artifact_schema_version": "1.0",
        "lineage": {
            "source_run_ids": ["persona-provisioning-forward-artifact-aa060d53ff712cbba704"],
            "parent_registry_ids": ["artifact-persona-paper-baseline-aa060d53ff712cbba704"],
            "source_strategy_spec_id": "reg-strategy-spec-persona-aa060d53ff712cbba704",
        },
        "algorithm_ref": {
            "path": "services/registry/strategy_artifact.py",
            "commit": "1cfaf933fbcc119605a455ebea483d54d2521ebb",
            "engine": "lean",
            "entrypoint": "services.registry.strategy_artifact:evaluate_strategy_action",
            "repository": "ajoe734/pantheon",
            "signal_interface": "services.execution.lean_runtime.paper_signal_producer:Strategy",
            "logic_interpreter": "services.registry.strategy_artifact:evaluate_strategy_action",
            "signal_schema_version": "1.0",
        },
        "strategy_logic": {
            "kind": "close_to_close_momentum",
            "positive_action": "BUY",
            "non_positive_action": "SELL",
            "lookback_parameter": "lookback_bars",
            "threshold_parameter": "momentum_threshold",
        },
        "parameters": {
            "market": "TW",
            "symbols": ["2330.TW"],
            "data_source": "source-ingest:paper/persona-bootstrap",
            "bar_frequency": "1d",
            "lookback_bars": lookback,
            "quantity_type": "SHARES",
            "order_quantity": 1,
            "momentum_threshold": threshold,
            "zero_momentum_action": "SELL",
        },
        "provenance_refs": ["task:LOOP-PROD-PER-001"],
        "mutation_surface": {
            "controls": [
                {"parameter_key": "lookback_bars", "value_type": "integer", "current_value": lookback,
                 "allowed_range": {"min": 2, "max": 60}, "step": 1},
                {"parameter_key": "momentum_threshold", "value_type": "number", "current_value": threshold,
                 "allowed_range": {"min": 0.0, "max": 0.05}, "step": 0.001},
            ],
            "immutable_parameters": [
                "symbols", "bar_frequency", "data_source", "order_quantity",
                "quantity_type", "zero_momentum_action", "market",
            ],
        },
    }


def _canonical_dataset(closes_2330: list[float], closes_other: list[float]) -> dict:
    def rows(symbol: str, closes: list[float]) -> list[dict]:
        start = date(2024, 1, 1)
        return [
            {"instrument": symbol, "date": (start + timedelta(days=i)).isoformat(),
             "open": c, "high": c, "low": c, "close": c, "volume": 1000}
            for i, c in enumerate(closes)
        ]

    return {
        "dataset_id": "dataset:canonical",
        "strategy_id": "strategy-persona-aa060d53ff712cbba704",
        "source_dataset_refs": ["dataset:test-source"],
        "data_frequency": "daily",
        "records": rows("2330.TWSE", closes_2330) + rows("2317.TWSE", closes_other),
    }


_HAS_VECTORBT = all(importlib.util.find_spec(m) for m in ("vectorbt", "pandas", "numpy"))


class TestCanonicalArtifactBacktest(unittest.TestCase):
    RISING = [100.0 + i for i in range(40)]
    FALLING = [200.0 - i for i in range(40)]

    def _run(self, closes_2330, closes_other, artifact, **config):
        from adapter.vectorbt_adapter import VectorbtBackend

        with mock.patch.dict(os.environ, {"PANTHEON_VECTORBT_BACKEND": "real"}):
            return run_vectorbt_workflow(
                _canonical_dataset(closes_2330, closes_other),
                backend=VectorbtBackend(),
                config=BacktestConfig(strategy_artifact=artifact, **config),
            )

    @unittest.skipUnless(_HAS_VECTORBT, "real vectorbt is not installed")
    def test_only_artifact_symbols_trade_and_accumulate_long(self) -> None:
        result = self._run(self.RISING, self.FALLING, _momentum_artifact())
        metrics = result.backtest_result.per_instrument_metrics
        self.assertEqual(list(metrics), ["2330.TWSE"])
        self.assertEqual(result.backtest_result.aggregate_metrics["num_instruments"], 1)
        # one BUY decided per bar once lookback is satisfied; each fills at the next session's open, so
        # the first decision (bar 1) fills at bar 2 and the last bar's decision has no next session
        self.assertEqual(metrics["2330.TWSE"]["trade_count"], len(self.RISING) - 2)
        self.assertEqual(metrics["2330.TWSE"]["net_position"], float(len(self.RISING) - 2))
        self.assertEqual(metrics["2330.TWSE"]["fill_rule"], "next_open")
        entry = result.registry_entry["metadata"]
        self.assertEqual(entry["strategy"], "close_to_close_momentum")
        self.assertEqual(entry["strategy_artifact"]["artifact_id"], _momentum_artifact()["artifact_id"])

    @unittest.skipUnless(_HAS_VECTORBT, "real vectorbt is not installed")
    def test_sell_goes_short_instead_of_exiting_long(self) -> None:
        result = self._run(self.FALLING, self.RISING, _momentum_artifact())
        metrics = result.backtest_result.per_instrument_metrics["2330.TWSE"]
        self.assertEqual(metrics["net_position"], -float(len(self.FALLING) - 2))
        self.assertGreater(metrics["total_return"], 0.0)  # short profits on a falling series

    @unittest.skipUnless(_HAS_VECTORBT, "real vectorbt is not installed")
    def test_parameter_change_changes_result(self) -> None:
        series = [100.0, 101.0, 100.5, 102.0, 101.0, 103.0, 102.0, 104.0] * 5
        base = self._run(series, series, _momentum_artifact(lookback=2))
        changed = self._run(series, series, _momentum_artifact(lookback=5, threshold=0.01))
        base_metrics = base.backtest_result.per_instrument_metrics["2330.TWSE"]
        changed_metrics = changed.backtest_result.per_instrument_metrics["2330.TWSE"]
        self.assertNotEqual(base_metrics["net_position"], changed_metrics["net_position"])
        self.assertNotEqual(base.registry_entry["checksum"], changed.registry_entry["checksum"])

    @unittest.skipUnless(_HAS_VECTORBT, "real vectorbt is not installed")
    def test_dataset_missing_artifact_symbol_is_rejected(self) -> None:
        artifact = _momentum_artifact()
        artifact["parameters"]["symbols"] = ["2454.TW"]
        with self.assertRaises(VectorbtWorkflowError):
            self._run(self.RISING, self.RISING, artifact)

    def test_stub_backend_refuses_canonical_artifact(self) -> None:
        with self.assertRaises(VectorbtWorkflowError):
            run_vectorbt_workflow(
                _canonical_dataset(self.RISING, self.RISING),
                backend=StubVectorbtBackend(),
                config=BacktestConfig(strategy_artifact=_momentum_artifact()),
            )

    def test_unbound_config_still_runs_legacy_sma(self) -> None:
        result = run_vectorbt_workflow(MINIMAL_DATASET)
        self.assertEqual(result.registry_entry["metadata"]["strategy"], "ma_crossover")
        self.assertIsNone(result.registry_entry["metadata"]["strategy_artifact"])

    def test_expression_policy_ignored_for_sizing_and_strength_recorded_in_metadata(self) -> None:
        import math
        from adapter.vectorbt_adapter import (
            BacktestRunResult,
            _artifact_order_sizes,
        )

        prepared = GovernedVectorbtInputAdapter().prepare(
            _canonical_dataset(self.RISING, self.FALLING)
        )
        legacy_artifact = _momentum_artifact(lookback=2, threshold=0.0)
        expression_artifact = copy.deepcopy(legacy_artifact)
        expression_artifact["parameters"]["strength_scale_k"] = 1.0
        expression_artifact["parameters"]["strength_floor_momentum"] = 0.01
        expression_artifact["expression_policy"] = {
            "version": "1.0",
            "kind": "notional_target_v1",
            "parameters": {
                "lever_min_strength": 0.5,
                "notional_fraction_at_full_strength": 1.0,
                "allow_pyramiding": False,
                "close_before_reverse": True,
            },
        }
        expression_artifact["mutation_surface"]["controls"].extend(
            [
                {
                    "parameter_key": "strength_scale_k",
                    "value_type": "number",
                    "current_value": 1.0,
                    "allowed_range": {"min": 0.25, "max": 4.0},
                    "step": 0.05,
                },
                {
                    "parameter_key": "strength_floor_momentum",
                    "value_type": "number",
                    "current_value": 0.01,
                    "allowed_range": {"min": 0.002, "max": 0.05},
                    "step": 0.001,
                },
                {
                    "parameter_key": "lever_min_strength",
                    "value_type": "number",
                    "current_value": 0.5,
                    "allowed_range": {"min": 0.0, "max": 1.0},
                    "step": 0.05,
                },
                {
                    "parameter_key": "notional_fraction_at_full_strength",
                    "value_type": "number",
                    "current_value": 1.0,
                    "allowed_range": {"min": 0.1, "max": 1.0},
                    "step": 0.05,
                },
            ]
        )

        # 1. _artifact_order_sizes still requires quantity_type == "SHARES"
        bad_qty = copy.deepcopy(expression_artifact)
        bad_qty["parameters"]["quantity_type"] = "CONTRACTS"
        with self.assertRaisesRegex(VectorbtWorkflowError, "SHARES only"):
            _artifact_order_sizes(prepared, bad_qty)

        # 2. _artifact_order_sizes produces identical order sizes with and without expression_policy
        sizes_without = _artifact_order_sizes(prepared, legacy_artifact)
        sizes_with = _artifact_order_sizes(prepared, expression_artifact)
        self.assertEqual(list(sizes_without), ["2330.TWSE"])
        self.assertEqual(list(sizes_with), ["2330.TWSE"])
        self.assertTrue(math.isnan(sizes_without["2330.TWSE"][0]))
        self.assertTrue(math.isnan(sizes_with["2330.TWSE"][0]))
        def nan_none(sizes):
            return [None if math.isnan(x) else x for x in sizes]
        self.assertEqual(nan_none(sizes_without["2330.TWSE"][1:]), nan_none(sizes_with["2330.TWSE"][1:]))
        # the first decision (bar 1) fills at the open of bar 2: no order on bars 0 and 1
        self.assertTrue(math.isnan(sizes_with["2330.TWSE"][1]))
        self.assertEqual(sizes_with["2330.TWSE"][2:], [1.0] * (len(self.RISING) - 2))

        # 3. Run metadata records strength without using it for sizing
        class _OrderCapturingBackend:
            def __init__(self) -> None:
                self.captured_orders: list[dict[str, list[float]]] = []

            def run(self, ds, cfg) -> BacktestRunResult:
                orders = _artifact_order_sizes(ds, cfg.strategy_artifact)
                self.captured_orders.append(orders)
                return BacktestRunResult(
                    backend="vectorbt_portfolio",
                    run_id="vbt-contract-run",
                    per_instrument_metrics={
                        "2330.TWSE": {
                            "total_return": 0.1,
                            "sharpe_ratio": 1.5,
                            "max_drawdown": 0.02,
                            "final_portfolio_value": 110000.0,
                            "trade_count": len(orders["2330.TWSE"]) - 1,
                            "num_bars": len(orders["2330.TWSE"]),
                            "net_position": sum(
                                s for s in orders["2330.TWSE"] if not math.isnan(s)
                            ),
                        }
                    },
                    aggregate_metrics={
                        "num_instruments": 1,
                        "mean_total_return": 0.1,
                        "mean_sharpe_ratio": 1.5,
                        "mean_max_drawdown": 0.02,
                        "total_trades": len(orders["2330.TWSE"]) - 1,
                    },
                    notes=("contract test",),
                )

        backend = _OrderCapturingBackend()
        res_without = run_vectorbt_workflow(
            _canonical_dataset(self.RISING, self.FALLING),
            backend=backend,
            config=BacktestConfig(strategy_artifact=legacy_artifact),
        )
        res_with = run_vectorbt_workflow(
            _canonical_dataset(self.RISING, self.FALLING),
            backend=backend,
            config=BacktestConfig(strategy_artifact=expression_artifact),
        )
        self.assertEqual(
            res_without.artifact_bundle["per_instrument_metrics"],
            res_with.artifact_bundle["per_instrument_metrics"],
        )
        self.assertIsNone(res_without.registry_entry["metadata"]["strength"])
        strength_val = res_with.registry_entry["metadata"]["strength"]
        self.assertIsInstance(strength_val, float)
        self.assertGreater(strength_val, 0.0)
        self.assertLessEqual(strength_val, 1.0)
        series_with = res_with.registry_entry["metadata"]["view_strength_by_instrument"][
            "2330.TWSE"
        ]
        self.assertIsNone(series_with[0])
        self.assertTrue(all(isinstance(v, float) and 0.0 <= v <= 1.0 for v in series_with[1:]))



if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(_HAS_VECTORBT, "real vectorbt is not installed")
class TestZeroActivitySharpe(unittest.TestCase):
    """No MA 7/21 crossover: real vectorbt Sharpe is 0/0, reported with a reason."""

    @staticmethod
    def _dataset(closes):
        def rows(instrument):
            return [
                {
                    "instrument": instrument,
                    "date": (date(2024, 1, 1) + timedelta(days=i)).isoformat(),
                    "open": c, "high": c, "low": c, "close": c, "volume": 1_000,
                }
                for i, c in enumerate(closes)
            ]

        return {
            "dataset_id": "dataset:zero-trade",
            "strategy_id": "strategy-zero-trade",
            "source_dataset_refs": ["dataset:test-source"],
            "data_frequency": "daily",
            "records": rows("AAA") + rows("BBB"),
        }

    def _run(self, closes):
        from adapter.vectorbt_adapter import VectorbtBackend

        with mock.patch.dict(os.environ, {"PANTHEON_VECTORBT_BACKEND": "real"}):
            return run_vectorbt_workflow(
                self._dataset(closes),
                backend=VectorbtBackend(),
                config=BacktestConfig(strategy_params={"short_window": 7, "long_window": 21}),
            ).backtest_result

    def test_flat_bars_report_no_trading_activity(self) -> None:
        import math

        result = self._run([100.0] * 35)

        self.assertEqual(result.aggregate_metrics["total_trades"], 0)
        self.assertFalse(math.isfinite(result.aggregate_metrics["mean_sharpe_ratio"]))
        self.assertEqual(result.aggregate_metrics["sharpe_undefined_reason"], "no_trading_activity")
        for metrics in result.per_instrument_metrics.values():
            self.assertEqual(metrics["trade_count"], 0)
            self.assertEqual(metrics["num_bars"], 35)
            self.assertEqual(metrics["sharpe_undefined_reason"], "no_trading_activity")

    def test_traded_nonfinite_sharpe_is_not_explained(self) -> None:
        from adapter.vectorbt_adapter import _sharpe_undefined_reason

        metrics = {"sharpe_ratio": float("nan"), "trade_count": 2, "total_return": 0.01, "max_drawdown": 0.02}
        self.assertIsNone(_sharpe_undefined_reason(metrics))
        self.assertEqual(
            _sharpe_undefined_reason({**metrics, "total_return": 0.0, "max_drawdown": 0.0}),
            "zero_return_variance",
        )

    def test_mixed_basket_excludes_untraded_instrument_from_aggregate_mean(self) -> None:
        from adapter.vectorbt_adapter import VectorbtBackend

        def rows(instrument: str, closes: list[float]):
            return [
                {
                    "instrument": instrument,
                    "date": (date(2024, 1, 1) + timedelta(days=i)).isoformat(),
                    "open": c, "high": c, "low": c, "close": c, "volume": 1_000,
                }
                for i, c in enumerate(closes)
            ]

        oscillating = [100.0 + 10.0 * math.sin(i / 4.0) for i in range(60)]
        flat = [100.0] * 60
        dataset = {
            "dataset_id": "dataset:mixed-basket-zero-trade",
            "strategy_id": "strategy-mixed-basket",
            "source_dataset_refs": ["dataset:test-source"],
            "data_frequency": "daily",
            "records": rows("TRADED", oscillating) + rows("FLAT", flat),
        }
        with mock.patch.dict(os.environ, {"PANTHEON_VECTORBT_BACKEND": "real"}):
            result = run_vectorbt_workflow(
                dataset,
                backend=VectorbtBackend(),
                config=BacktestConfig(strategy_params={"short_window": 3, "long_window": 10}),
            ).backtest_result

        traded = result.per_instrument_metrics["TRADED"]
        untraded = result.per_instrument_metrics["FLAT"]
        self.assertGreater(traded["trade_count"], 0)
        self.assertTrue(math.isfinite(traded["sharpe_ratio"]))
        self.assertEqual(untraded["trade_count"], 0)
        self.assertFalse(math.isfinite(untraded["sharpe_ratio"]))
        self.assertEqual(untraded["sharpe_undefined_reason"], "no_trading_activity")

        agg = result.aggregate_metrics
        self.assertTrue(math.isfinite(agg["mean_sharpe_ratio"]))
        self.assertEqual(agg["mean_sharpe_ratio"], traded["sharpe_ratio"])
        self.assertEqual(agg["sharpe_instruments_defined"], 1)
        self.assertEqual(agg["sharpe_instruments_excluded"], {"no_trading_activity": 1})
        self.assertNotIn("sharpe_undefined_reason", agg)

    def test_all_flat_reports_zero_defined_and_excluded_counts(self) -> None:
        result = self._run([100.0] * 35)
        agg = result.aggregate_metrics
        self.assertFalse(math.isfinite(agg["mean_sharpe_ratio"]))
        self.assertEqual(agg["sharpe_undefined_reason"], "no_trading_activity")
        self.assertEqual(agg["sharpe_instruments_defined"], 0)
        self.assertEqual(agg["sharpe_instruments_excluded"], {"no_trading_activity": 2})

    def test_unexplained_nonfinite_instrument_keeps_aggregate_nonfinite(self) -> None:
        from adapter.vectorbt_adapter import _aggregate_sharpe_metrics

        agg = _aggregate_sharpe_metrics(
            {
                "FINITE": {"sharpe_ratio": 1.25, "trade_count": 4, "total_return": 0.08, "max_drawdown": 0.02},
                "EXPLAINED": {
                    "sharpe_ratio": float("nan"),
                    "trade_count": 0,
                    "total_return": 0.0,
                    "max_drawdown": 0.0,
                    "sharpe_undefined_reason": "no_trading_activity",
                },
                "UNEXPLAINED": {
                    "sharpe_ratio": float("inf"),
                    "trade_count": 3,
                    "total_return": 0.02,
                    "max_drawdown": 0.01,
                },
            }
        )
        self.assertFalse(math.isfinite(agg["mean_sharpe_ratio"]))
        self.assertEqual(agg["sharpe_instruments_defined"], 1)
        self.assertEqual(agg["sharpe_instruments_excluded"], {"no_trading_activity": 1})
        self.assertNotIn("sharpe_undefined_reason", agg)

    def test_daily_degenerate_variance_constant_nonzero_and_all_zero_returns(self) -> None:
        import pandas as pd
        import vectorbt as vbt
        from adapter.vectorbt_adapter import (
            SHARPE_STD_EPSILON,
            _annotate_sharpe_reason,
            _portfolio_daily_sharpe,
        )

        idx = pd.date_range("2024-01-01", periods=30, freq="1D")
        const_returns = pd.Series([0.001] * 30, index=idx)
        zero_returns = pd.Series([0.0] * 30, index=idx)

        # Reproduce vectorbt 1.1.1 behavior: huge finite Sharpe for constant 0.1% returns, inf for zeros.
        raw_const_sharpe = float(const_returns.vbt.returns(freq="1D").sharpe_ratio())
        raw_zero_sharpe = float(zero_returns.vbt.returns(freq="1D").sharpe_ratio())
        self.assertGreater(raw_const_sharpe, 1e15)
        self.assertTrue(math.isinf(raw_zero_sharpe))

        class _FakePortfolio:
            def __init__(self, series, raw_sharpe):
                self._series = series
                self._raw_sharpe = raw_sharpe

            def returns(self):
                return self._series

            def sharpe_ratio(self):
                return self._raw_sharpe

        const_sharpe, const_std = _portfolio_daily_sharpe(_FakePortfolio(const_returns, raw_const_sharpe))
        self.assertFalse(math.isfinite(const_sharpe))
        self.assertIsNotNone(const_std)
        self.assertLessEqual(const_std, SHARPE_STD_EPSILON)
        const_metrics = {
            "sharpe_ratio": const_sharpe,
            "trade_count": 2,
            "total_return": 0.030439,
            "max_drawdown": 0.0,
        }
        _annotate_sharpe_reason(const_metrics, return_std=const_std)
        self.assertEqual(const_metrics["sharpe_undefined_reason"], "zero_return_variance")

        zero_sharpe, zero_std = _portfolio_daily_sharpe(_FakePortfolio(zero_returns, raw_zero_sharpe))
        self.assertFalse(math.isfinite(zero_sharpe))
        self.assertEqual(zero_std, 0.0)
        zero_untraded = {
            "sharpe_ratio": zero_sharpe,
            "trade_count": 0,
            "total_return": 0.0,
            "max_drawdown": 0.0,
        }
        _annotate_sharpe_reason(zero_untraded, return_std=zero_std)
        self.assertEqual(zero_untraded["sharpe_undefined_reason"], "no_trading_activity")

        zero_traded = {
            "sharpe_ratio": zero_sharpe,
            "trade_count": 2,
            "total_return": 0.0,
            "max_drawdown": 0.0,
        }
        _annotate_sharpe_reason(zero_traded, return_std=zero_std)
        self.assertEqual(zero_traded["sharpe_undefined_reason"], "zero_return_variance")

        # Verify StubVectorbtBackend uses the same aggregate Sharpe helper and reports counts.
        stub_result = run_vectorbt_workflow(
            self._dataset([100.0] * 35),
            backend=StubVectorbtBackend(),
            config=BacktestConfig(strategy_params={"short_window": 7, "long_window": 21}),
        ).backtest_result
        self.assertEqual(stub_result.aggregate_metrics["sharpe_instruments_defined"], 2)
        self.assertEqual(stub_result.aggregate_metrics["sharpe_instruments_excluded"], {})


def _canonical_dataset_with_opens(closes: list[float], opens: list[float]) -> dict:
    start = date(2024, 1, 1)
    rows = [
        {"instrument": symbol, "date": (start + timedelta(days=i)).isoformat(),
         "open": o, "high": max(o, c), "low": min(o, c), "close": c, "volume": 1000}
        for symbol, series in (("2330.TWSE", list(zip(opens, closes))), ("2317.TWSE", list(zip(opens, closes))))
        for i, (o, c) in enumerate(series)
    ]
    return {"dataset_id": "dataset:canonical-opens", "strategy_id": "strategy-persona-aa060d53ff712cbba704",
            "source_dataset_refs": ["dataset:test-source"], "data_frequency": "daily", "records": rows}


class TestDailyNextOpenFillConvention(unittest.TestCase):
    """Daily decisions are computed from the close of session D and filled at the open of D+1."""

    def test_orders_move_to_the_next_session_and_a_missing_open_gives_no_fill_with_a_reason(self) -> None:
        from adapter.vectorbt_adapter import _shift_daily_orders_to_next_open

        nan = float("nan")
        bars = [(10.0, 11.0, 9.0, 10.5, 1.0)] * 4
        dates = ["2024-01-01", "2024-01-02", "2024-01-03", "2024-01-04"]
        filled, gaps = _shift_daily_orders_to_next_open([nan, 10.0, -10.0, 10.0], bars, dates)
        self.assertTrue(math.isnan(filled[0]) and math.isnan(filled[1]))
        self.assertEqual(filled[2:], [10.0, -10.0])  # the last session's decision has no next session
        self.assertEqual(gaps, [])
        no_open = list(bars)
        no_open[2] = (0.0, 11.0, 9.0, 10.5, 1.0)
        filled, gaps = _shift_daily_orders_to_next_open([nan, 10.0, -10.0, 10.0], no_open, dates)
        self.assertTrue(math.isnan(filled[2]))  # never falls back to the close of any bar
        self.assertEqual(filled[3], -10.0)
        self.assertEqual(gaps, [{"decision_date": "2024-01-02", "fill_date": "2024-01-03",
                                 "reason": "no_open_price"}])

    @unittest.skipUnless(_HAS_VECTORBT, "real vectorbt is not installed")
    def test_backtest_fills_at_the_next_open_with_statutory_costs_and_legacy_is_the_old_close_fill(self) -> None:
        from adapter.vectorbt_adapter import (
            FILL_CONVENTION, LEGACY_FILL_CONVENTION, BacktestConfig, VectorbtBackend,
        )

        closes = [100.0 + i for i in range(40)]
        opens = [c * 0.9 for c in closes]
        dataset = _canonical_dataset_with_opens(closes, opens)
        artifact = _momentum_artifact()

        def run(convention: str):
            with mock.patch.dict(os.environ, {"PANTHEON_VECTORBT_BACKEND": "real"}):
                return run_vectorbt_workflow(dataset, backend=VectorbtBackend(),
                    config=BacktestConfig(strategy_artifact=artifact, fill_convention=convention))

        new = run(FILL_CONVENTION).backtest_result.per_instrument_metrics["2330.TWSE"]
        old = run(LEGACY_FILL_CONVENTION).backtest_result.per_instrument_metrics["2330.TWSE"]
        # BUY 1 share per decision from bar 1, each filled at the next bar's open (bars 2..39)
        expected = 100000.0 - sum(opens[j] for j in range(2, 40)) * 1.001425 + 38 * closes[-1]
        self.assertAlmostEqual(new["final_portfolio_value"], expected, places=2)
        self.assertEqual((new["fill_convention"], new["fill_rule"]), (FILL_CONVENTION, "next_open"))
        self.assertEqual(new["unfilled_decisions"], [])
        legacy_expected = 100000.0 - sum(closes[j] for j in range(1, 40)) * 1.001425 + 39 * closes[-1]
        self.assertAlmostEqual(old["final_portfolio_value"], legacy_expected, places=2)
        self.assertEqual((old["fill_convention"], old["fill_rule"]), (LEGACY_FILL_CONVENTION, "decision_close"))

    def test_unbound_stub_crossover_fills_at_the_next_open(self) -> None:
        from adapter.vectorbt_adapter import (
            FILL_CONVENTION, LEGACY_FILL_CONVENTION, BacktestConfig, _compute_instrument_metrics,
        )

        closes = [10.0] * 5 + [11.0, 12.0, 13.0, 14.0, 15.0]
        opens = [c - 0.5 for c in closes]
        bars = tuple((o, max(o, c), min(o, c), c, 1.0) for o, c in zip(opens, closes))
        new = _compute_instrument_metrics(bars, BacktestConfig(fees=0.0), 2, 4)
        old = _compute_instrument_metrics(bars, BacktestConfig(fees=0.0, fill_convention=LEGACY_FILL_CONVENTION), 2, 4)
        self.assertEqual(new["fill_convention"], FILL_CONVENTION)
        # the crossover is decided on the close of bar 5 (11.0) and filled at the open of bar 6 (11.5)
        self.assertAlmostEqual(new["final_portfolio_value"], 100000.0 * 15.0 / 11.5, places=4)
        self.assertAlmostEqual(old["final_portfolio_value"], 100000.0 * 15.0 / 11.0, places=4)
        self.assertEqual(new["unfilled_decisions"], [])
        self.assertEqual(new["trade_count"], 1)

    def test_stub_session_without_an_open_takes_no_fill(self) -> None:
        from adapter.vectorbt_adapter import BacktestConfig, _compute_instrument_metrics

        closes = [10.0] * 5 + [12.0] * 5
        bars = [(c - 1.0, c, c - 1.0, c, 1.0) for c in closes]
        full = _compute_instrument_metrics(tuple(bars), BacktestConfig(fees=0.0), 2, 4)
        decided = next(i for i in range(10) if full["trade_count"] and i >= 5)
        gap_bars = list(bars)
        # blank the open of every session so the only entry decision has no fill price
        gap_bars = [(0.0, b[1], b[2], b[3], b[4]) for b in gap_bars]
        gap = _compute_instrument_metrics(tuple(gap_bars), BacktestConfig(fees=0.0), 2, 4)
        self.assertEqual(gap["trade_count"], 0)
        self.assertTrue(gap["unfilled_decisions"])
        self.assertTrue(all(row["reason"] == "no_open_price" for row in gap["unfilled_decisions"]))
        self.assertEqual(gap["final_portfolio_value"], 100000.0)  # never a fill at the close
        self.assertGreaterEqual(decided, 5)


class TestFactorRuleBacktestAndPaperParity(unittest.TestCase):
    """STRATEGY-ARTIFACT-FACTOR-RULE-KIND-20261110 backtest-to-paper parity tests."""

    def test_factor_rule_v1_vectorbt_backtest_and_paper_replay_produce_identical_actions(self) -> None:
        import math
        from adapter.vectorbt_adapter import (
            BacktestRunResult,
            _artifact_action_sequence,
            _artifact_order_sizes,
            _bar_features_for_index,
        )
        from services.execution.lean_runtime.paper_signal_producer import (
            CurrentArtifactStrategy,
        )
        from services.execution.lean_runtime.test_current_artifact_signal import _binding
        from services.registry.test_factor_rule import _sample_factor_rule_artifact

        artifact = _sample_factor_rule_artifact()
        artifact["parameters"]["symbols"] = ["2330.TW"]
        artifact["parameters"]["order_quantity"] = 1000
        artifact["parameters"]["z_window"] = 4
        artifact["parameters"]["entry_z"] = 0.7
        artifact["parameters"]["exit_z"] = -0.5
        artifact["parameters"]["hold_bars"] = 3
        for ctrl in artifact["mutation_surface"]["controls"]:
            ctrl["current_value"] = artifact["parameters"][ctrl["parameter_key"]]

        # 32 daily bars with varying revenue YoY series driving BUY, HOLD, and SELL (both flat_when and max_holding_bars)
        rev_yoy_series = [
            10.0, 11.0, 10.5, 18.0,  # bar 3 -> z > 0.7 -> BUY
            15.0, 15.0, 15.0,        # bars 4, 5 -> HOLD; bar 6 -> 3rd held bar -> max_holding_bars SELL
            14.5, 14.0, 8.0,         # bar 9 -> sharp drop -> z < -0.5 -> flat_when SELL
            9.0, 10.0, 11.0, 19.0,   # bar 13 -> z > 0.7 -> BUY
            20.0, 21.0, 12.0,        # bar 16 -> z < -0.5 -> SELL
            12.5, 13.0, 13.2, 13.1,
            13.0, 18.5, 18.0, 17.8,
            11.0, 11.5, 12.0, 12.2,
            12.4, 16.5, 17.0,
        ]
        assert len(rev_yoy_series) == 32
        closes_2330 = [500.0 + (i % 7) * 2.5 for i in range(32)]
        closes_2317 = [150.0 + (i % 5) * 1.5 for i in range(32)]

        raw_ds = _canonical_dataset(closes_2330, closes_2317)
        # Governed inputs are timestamped observations: bar i's observation is published
        # (event_time == available_time) ten days before the bar so the catalogue lag of 10
        # days makes it visible exactly at bar i.
        bar_start = date(2024, 1, 1)
        rev_yoy_observations = [
            {
                "value": value,
                "event_time": f"{(bar_start + timedelta(days=i - 10)).isoformat()}T00:00:00Z",
                "available_time": f"{(bar_start + timedelta(days=i - 10)).isoformat()}T00:00:00Z",
            }
            for i, value in enumerate(rev_yoy_series)
        ]
        raw_ds["features_by_instrument"] = {
            "2330.TWSE": {"rev_yoy": rev_yoy_observations},
            "2317.TWSE": {"rev_yoy": rev_yoy_observations},
        }
        prepared = GovernedVectorbtInputAdapter().prepare(raw_ds)

        vbt_actions_by_inst = _artifact_action_sequence(prepared, artifact)
        vbt_sizes_by_inst = _artifact_order_sizes(prepared, artifact)
        self.assertEqual(list(vbt_actions_by_inst.keys()), ["2330.TWSE"])
        vbt_actions = vbt_actions_by_inst["2330.TWSE"]
        vbt_sizes = vbt_sizes_by_inst["2330.TWSE"]

        # Warmup bars (indices 0, 1, 2 for z_window=4) have None action; the first decision (bar 3)
        # fills at the open of bar 4, so the order sizes are NaN through bar 3
        self.assertEqual(vbt_actions[:3], [None, None, None])
        self.assertTrue(all(math.isnan(x) for x in vbt_sizes[:4]))

        # Replay the exact same bars through the paper signal producer (CurrentArtifactStrategy)
        # The synthetic fixture uses consecutive calendar days (weekends included); this parity
        # test compares actions, not the exchange calendar, so every fixture day is a session.
        calendar_patch = mock.patch(
            "services.execution.lean_runtime.instrument_candidates._is_trading_day",
            return_value=True,
        )
        calendar_patch.start()
        self.addCleanup(calendar_patch.stop)
        paper_strategy = CurrentArtifactStrategy(expression_layer=False)
        paper_actions: list[str | None] = [None, None, None]
        paper_sizes: list[float] = [float("nan")] * 3
        for idx in range(3, len(closes_2330)):
            bar_features, bar_date = _bar_features_for_index(prepared, "2330.TWSE", idx)
            binding = _binding(
                artifact,
                binding_id="rb-parity-2330",
                include_market_input=False,
            )
            binding["symbol"] = "2330.TW"
            binding["market_input"] = {
                "symbol": "2330.TW",
                "closes": closes_2330[: idx + 1],
                "features": bar_features,
                "source_ref": "source-ingest://normalized/tw-price/2330",
                "event_time": f"{bar_date}T05:30:00Z",
                "observed_at": f"{bar_date}T06:00:00Z",
            }
            decision = paper_strategy(binding, f"{bar_date}T06:05:00Z")
            act = decision["action"]
            paper_actions.append(act)
            if act == "BUY":
                paper_sizes.append(float(decision["quantity"]))
            elif act == "SELL":
                paper_sizes.append(-float(decision["quantity"]))
            else:
                paper_sizes.append(float("nan"))

        # Identical action sequence across all 32 bars
        self.assertEqual(vbt_actions, paper_actions)
        # Ensure all three action types (BUY, SELL, HOLD) actually occurred in the parity replay
        evaluated_actions = vbt_actions[3:]
        self.assertIn("BUY", evaluated_actions)
        self.assertIn("SELL", evaluated_actions)
        self.assertIn("HOLD", evaluated_actions)

        # Identical signed order sizes: the paper decision of bar i is the backtest order filled at
        # the open of bar i+1 (shared next-open convention); the last bar's decision has no fill yet.
        for i in range(len(vbt_sizes) - 1):
            if math.isnan(paper_sizes[i]):
                self.assertTrue(math.isnan(vbt_sizes[i + 1]), f"bar {i} mismatch")
            else:
                self.assertEqual(vbt_sizes[i + 1], paper_sizes[i], f"bar {i} mismatch")


class TestReplicationGateRealBacktestProtocol(unittest.TestCase):
    """REPLICATION-GATE-REAL-BACKTEST-20261110 protocol, cost, benchmark, and history tests."""

    def test_taiwan_commission_and_tax_applied_on_every_fill_and_cited(self) -> None:
        from adapter.vectorbt_adapter import (
            BacktestConfig,
            TAIWAN_BROKER_COMMISSION_RATE,
            TAIWAN_COST_RATE_CITATIONS,
            TAIWAN_EQUITY_TRANSACTION_TAX_RATE,
            TAIWAN_ETF_TRANSACTION_TAX_RATE,
            build_canonical_tw_strategy_artifact,
            build_governed_tw_replication_dataset,
            run_replication_backtest_protocol,
        )

        self.assertEqual(TAIWAN_BROKER_COMMISSION_RATE, 0.001425)
        self.assertEqual(TAIWAN_EQUITY_TRANSACTION_TAX_RATE, 0.003)
        self.assertEqual(TAIWAN_ETF_TRANSACTION_TAX_RATE, 0.001)
        self.assertIn("broker_commission", TAIWAN_COST_RATE_CITATIONS)
        self.assertIn("securities_transaction_tax_equity", TAIWAN_COST_RATE_CITATIONS)
        self.assertIn("securities_transaction_tax_etf", TAIWAN_COST_RATE_CITATIONS)

        artifact = build_canonical_tw_strategy_artifact(
            strategy_id="tw_cost_check",
            symbols=["2330", "0050"],
        )
        dataset = build_governed_tw_replication_dataset(
            symbols=["2330", "0050"],
            trading_days=756,
        )
        evaluation = run_replication_backtest_protocol(
            strategy_artifact=artifact,
            dataset=dataset,
            run_id="bt-cost-check-001",
        )
        self.assertEqual(evaluation["status"], "completed")
        tx = evaluation["transaction_costs"]
        self.assertEqual(tx["commission_rate"], 0.001425)
        self.assertEqual(tx["equity_transaction_tax_rate"], 0.003)
        self.assertEqual(tx["etf_transaction_tax_rate"], 0.001)
        self.assertTrue(tx["applied_on_every_fill"])
        self.assertGreater(tx["in_sample_commission_paid"], 0.0)
        self.assertGreater(tx["in_sample_transaction_tax_paid"], 0.0)
        self.assertGreater(tx["out_of_sample_commission_paid"], 0.0)
        self.assertGreater(tx["out_of_sample_transaction_tax_paid"], 0.0)

        # Verify zero-cost backtest produces strictly higher OOS return than statutory-cost backtest
        zero_cost_eval = run_replication_backtest_protocol(
            strategy_artifact=artifact,
            dataset=dataset,
            run_id="bt-zero-cost-001",
            config=BacktestConfig(
                strategy_artifact=dict(artifact),
                commission_rate=0.0,
                transaction_tax_rate=0.0,
                etf_transaction_tax_rate=0.0,
            ),
        )
        self.assertGreater(
            zero_cost_eval["out_of_sample"]["total_return"],
            evaluation["out_of_sample"]["total_return"],
        )

    def test_replication_backtest_protocol_70_30_split_3_walk_forward_and_benchmarks(self) -> None:
        from adapter.vectorbt_adapter import (
            build_canonical_tw_strategy_artifact,
            build_governed_tw_replication_dataset,
            run_replication_backtest_protocol,
        )

        artifact = build_canonical_tw_strategy_artifact(
            strategy_id="tw_wf_check",
            symbols=["2330", "2317"],
        )
        dataset = build_governed_tw_replication_dataset(
            symbols=["2330", "2317"],
            trading_days=756,
        )
        evaluation = run_replication_backtest_protocol(
            strategy_artifact=artifact,
            dataset=dataset,
            run_id="bt-wf-check-001",
        )
        self.assertEqual(evaluation["status"], "completed")
        self.assertAlmostEqual(evaluation["protocol"]["in_sample_ratio"], 0.70, places=2)
        self.assertAlmostEqual(evaluation["protocol"]["out_of_sample_ratio"], 0.30, places=2)
        self.assertEqual(len(evaluation["walk_forward_folds"]), 3)
        positive_folds = [
            fold for fold in evaluation["walk_forward_folds"] if fold["sharpe_ratio"] > 0.0
        ]
        self.assertGreaterEqual(len(positive_folds), 2)
        self.assertIn("buy_and_hold_same_symbols", evaluation["benchmarks"])
        self.assertIn("tw_0050", evaluation["benchmarks"])
        self.assertIsNotNone(evaluation["benchmarks"]["buy_and_hold_same_symbols"]["sharpe_ratio"])
        self.assertIsNotNone(evaluation["benchmarks"]["tw_0050"]["sharpe_ratio"])

    def test_pit_history_measures_factor_rule_feature_refs(self) -> None:
        from datetime import date, timedelta
        from adapter.vectorbt_adapter import _measure_pit_history
        from services.registry.test_factor_rule import _sample_factor_rule_artifact

        artifact = _sample_factor_rule_artifact()
        artifact["parameters"]["symbols"] = ["2330.TW"]
        start = date(2023, 1, 2)
        records = [
            {
                "instrument": "2330.TWSE",
                "date": (start + timedelta(days=i)).isoformat(),
                "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1.0,
            }
            for i in range(760)
        ]

        def obs(first: str, n: int):
            d0 = date.fromisoformat(first)
            return [
                {"event_time": (d0 + timedelta(days=30 * i)).isoformat(), "value": 1.0}
                for i in range(n)
            ]

        short = {
            "records": records,
            "features_by_instrument": {"2330.TWSE": {"rev_yoy": obs("2025-01-01", 6)}},
        }
        days, _bars, details = _measure_pit_history(short, artifact)
        self.assertLess(days, 730)
        self.assertIn("rev_yoy", details["features"])

        missing = {"records": records}
        days, bars, details = _measure_pit_history(missing, artifact)
        self.assertEqual(days, 0)
        self.assertTrue(details["features"]["rev_yoy"].get("missing"))

        long_ok = {
            "records": records,
            "features_by_instrument": {"2330.TWSE": {"rev_yoy": obs("2023-01-02", 30)}},
        }
        days, _bars, _d = _measure_pit_history(long_ok, artifact)
        self.assertGreaterEqual(days, 730)

    def test_pit_history_global_nested_equals_per_instrument_layout(self) -> None:
        from adapter.vectorbt_adapter import _measure_pit_history
        from services.registry.test_factor_rule import _sample_factor_rule_artifact
        from adapter.vectorbt_adapter import build_governed_tw_replication_dataset

        artifact = _sample_factor_rule_artifact()
        artifact["parameters"]["symbols"] = ["2330.TW"]
        base = build_governed_tw_replication_dataset(trading_days=756)
        series = [float(i % 4) for i in range(756)]
        global_layout = dict(base, features_by_instrument={"tw_monthly_revenue": {"yoy": series}})
        inst_layout = dict(base, features_by_instrument={"2330.TWSE": {"tw_monthly_revenue": {"yoy": series}}})
        g = _measure_pit_history(global_layout, artifact)
        i = _measure_pit_history(inst_layout, artifact)
        self.assertEqual(g[:2], i[:2])
        self.assertGreater(g[1], 0)

    def test_pit_history_uses_effective_availability_for_late_publication(self) -> None:
        from datetime import date, timedelta
        from adapter.vectorbt_adapter import _measure_pit_history
        from services.registry.test_factor_rule import _sample_factor_rule_artifact

        artifact = _sample_factor_rule_artifact()
        artifact["parameters"]["symbols"] = ["2330.TW"]
        start = date(2023, 1, 2)
        records = [
            {
                "instrument": "2330.TWSE",
                "date": (start + timedelta(days=i)).isoformat(),
                "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1.0,
            }
            for i in range(760)
        ]
        # Long event history, but everything only became available 5 days before the end.
        late = [
            {
                "event_time": (start + timedelta(days=30 * i)).isoformat(),
                "available_time": "2025-01-25T00:00:00Z",
                "value": 1.0,
            }
            for i in range(26)
        ]
        dataset = {"records": records, "features_by_instrument": {"2330.TWSE": {"rev_yoy": late}}}
        days, bars, details = _measure_pit_history(dataset, artifact)
        self.assertLess(days, 30)
        self.assertLess(bars, 30)
        self.assertLess(details["features"]["rev_yoy"]["calendar_days"], 30)

        # Observations whose effective availability is after the last decision are invisible.
        future = [
            {"event_time": "2023-01-02", "available_time": "2026-01-01T00:00:00Z", "value": 1.0}
        ] * 3
        dataset = {"records": records, "features_by_instrument": {"2330.TWSE": {"rev_yoy": future}}}
        days, bars, details = _measure_pit_history(dataset, artifact)
        self.assertLess(days, 730)
        self.assertEqual(details["features"]["rev_yoy"]["observations"], 0)

    def test_pit_history_feature_coverage_is_non_null_and_per_instrument(self) -> None:
        from datetime import date, timedelta
        from adapter.vectorbt_adapter import _measure_pit_history
        from services.registry.test_factor_rule import _sample_factor_rule_artifact

        start = date(2023, 1, 2)

        def price_rows(inst: str):
            return [
                {
                    "instrument": inst,
                    "date": (start + timedelta(days=i)).isoformat(),
                    "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1.0,
                }
                for i in range(760)
            ]

        # Feature present on only the last 10 rows must not inherit the full OHLCV span.
        artifact = _sample_factor_rule_artifact()
        artifact["parameters"]["symbols"] = ["2330.TW"]
        rows = price_rows("2330.TWSE")
        for rec in rows[-10:]:
            rec["rev_yoy"] = 1.0
        days, bars, details = _measure_pit_history({"records": rows}, artifact)
        self.assertLess(days, 730)
        self.assertLessEqual(details["features"]["rev_yoy"]["observations"], 10)
        self.assertLessEqual(bars, 10)

        # Missing series for one required instrument must surface as insufficient.
        artifact2 = _sample_factor_rule_artifact()
        artifact2["parameters"]["symbols"] = ["2330.TW", "2317.TW"]
        rows2 = price_rows("2330.TWSE") + price_rows("2317.TWSE")
        long_series = [
            {"event_time": (start + timedelta(days=30 * i)).isoformat(), "value": 1.0}
            for i in range(30)
        ]
        dataset = {
            "records": rows2,
            "features_by_instrument": {"2330.TWSE": {"rev_yoy": long_series}, "2317.TWSE": {}},
        }
        days, bars, details = _measure_pit_history(dataset, artifact2)
        self.assertEqual(days, 0)
        self.assertTrue(details["features"]["rev_yoy"].get("missing"))
        self.assertIn("2317", details["features"]["rev_yoy"]["missing_instruments"])

    def test_pit_history_undated_bar_aligned_arrays_measure_non_null_or_fail_closed(self) -> None:
        from datetime import date, timedelta
        from adapter.vectorbt_adapter import _measure_pit_history
        from services.registry.test_factor_rule import _sample_factor_rule_artifact

        artifact = _sample_factor_rule_artifact()
        artifact["parameters"]["symbols"] = ["2330.TW"]
        start = date(2023, 1, 2)
        records = [
            {
                "instrument": "2330.TWSE",
                "date": (start + timedelta(days=i)).isoformat(),
                "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1.0,
            }
            for i in range(1000)
        ]
        sparse = [None] * 500 + [float(i % 7) for i in range(500)]
        dataset = {"records": records, "features_by_instrument": {"2330.TWSE": {"rev_yoy": sparse}}}
        days, bars, details = _measure_pit_history(dataset, artifact)
        self.assertLess(days, 730)
        self.assertLessEqual(bars, 500)
        self.assertEqual(details["features"]["rev_yoy"]["calendar_days"], 499)

        short = [1.0] * 500
        dataset = {"records": records, "features_by_instrument": {"2330.TWSE": {"rev_yoy": short}}}
        days, bars, _details = _measure_pit_history(dataset, artifact)
        self.assertLess(days, 730)
        self.assertEqual(bars, 0)

    def test_undated_mapping_observations_are_sliced_per_bar_no_future_leak(self) -> None:
        from types import SimpleNamespace
        from adapter.vectorbt_adapter import _bar_features_for_index

        n = 756
        start = date(2023, 1, 1)
        bars = [(1.0, 1.0, 1.0, 1.0, 1.0)] * n
        dates = [(start + timedelta(days=i)).isoformat() for i in range(n)]
        obs = [{"value": 0.0} for _ in range(n)]
        obs[-1] = {"value": 2.0}
        dataset = SimpleNamespace(
            ohlcv_by_instrument={"2330": bars},
            dates_by_instrument={"2330": dates},
            features_by_instrument={"2330": {"rev_yoy": obs}},
        )
        feats, _t = _bar_features_for_index(dataset, "2330", 0)
        self.assertEqual(len(feats["rev_yoy"]), 1)
        self.assertEqual(feats["rev_yoy"], [{"value": 0.0}])
        feats_last, _t = _bar_features_for_index(dataset, "2330", n - 1)
        self.assertEqual(len(feats_last["rev_yoy"]), n)

    def test_undated_mapping_observations_sliced_in_windows_no_future_leak(self) -> None:
        from types import SimpleNamespace
        from adapter.vectorbt_adapter import _bar_features_for_index, _slice_prepared_dataset

        n = 756
        start = date(2023, 1, 1)
        bars = tuple((1.0, 1.0, 1.0, 1.0, 1.0) for _ in range(n))
        dates = tuple((start + timedelta(days=i)).isoformat() for i in range(n))

        def make(last: float) -> SimpleNamespace:
            obs = [{"value": 0.0} for _ in range(n)]
            obs[-1] = {"value": last}
            return SimpleNamespace(
                dataset_id="d", strategy_id="s", source_dataset_refs=(),
                source_strategy_spec_id=None, instruments=("2330",),
                bars_per_instrument={"2330": n}, ohlcv_by_instrument={"2330": bars},
                data_frequency="1d", num_instruments=1, total_bars=n,
                dates_by_instrument={"2330": dates},
                features_by_instrument={"2330": {"rev_yoy": obs}},
            )

        for lo, hi in ((0, 529), (529, n), (100, 300)):
            a = _slice_prepared_dataset(make(0.0), lo, hi, "w")
            b = _slice_prepared_dataset(make(2.0), lo, hi, "w")
            self.assertEqual(len(a.features_by_instrument["2330"]["rev_yoy"]), hi - lo)
            for idx in range(min(3, hi - lo)):
                fa, _ = _bar_features_for_index(a, "2330", idx)
                fb, _ = _bar_features_for_index(b, "2330", idx)
                self.assertEqual(len(fa["rev_yoy"]), idx + 1)
                if hi < n:
                    self.assertEqual(fa["rev_yoy"], fb["rev_yoy"])

    def test_nested_dataset_field_series_sliced_no_future_leak(self) -> None:
        from types import SimpleNamespace
        from adapter.vectorbt_adapter import _bar_features_for_index, _slice_prepared_dataset

        n = 756
        start = date(2023, 1, 1)
        bars = tuple((1.0, 1.0, 1.0, 1.0, 1.0) for _ in range(n))
        dates = tuple((start + timedelta(days=i)).isoformat() for i in range(n))

        def make(last: float) -> SimpleNamespace:
            scalars = [float(i % 4) for i in range(n)]
            scalars[-1] = last
            maps = [{"value": 0.0} for _ in range(n)]
            maps[-1] = {"value": last}
            return SimpleNamespace(
                dataset_id="d", strategy_id="s", source_dataset_refs=(),
                source_strategy_spec_id=None, instruments=("2330",),
                bars_per_instrument={"2330": n}, ohlcv_by_instrument={"2330": bars},
                data_frequency="1d", num_instruments=1, total_bars=n,
                dates_by_instrument={"2330": dates},
                features_by_instrument={
                    "2330": {"rev": {"yoy": scalars, "obs": maps}}
                },
            )

        for lo, hi in ((0, 529), (100, 300)):
            a = _slice_prepared_dataset(make(0.0), lo, hi, "w")
            b = _slice_prepared_dataset(make(100.0), lo, hi, "w")
            self.assertEqual(len(a.features_by_instrument["2330"]["rev"]["yoy"]), hi - lo)
            fa, _ = _bar_features_for_index(a, "2330", 10)
            fb, _ = _bar_features_for_index(b, "2330", 10)
            self.assertEqual(len(fa["rev"]["yoy"]), 11)
            self.assertEqual(len(fa["rev"]["obs"]), 11)
            self.assertEqual(fa["rev"], fb["rev"])

    def test_replication_backtest_protocol_insufficient_history_under_two_years(self) -> None:
        from adapter.vectorbt_adapter import (
            INSUFFICIENT_HISTORY_STATUS,
            build_canonical_tw_strategy_artifact,
            build_governed_tw_replication_dataset,
            run_replication_backtest_protocol,
        )

        artifact = build_canonical_tw_strategy_artifact(
            strategy_id="tw_short_history",
            symbols=["2330"],
        )
        short_dataset = build_governed_tw_replication_dataset(
            symbols=["2330"],
            trading_days=252,
        )
        evaluation = run_replication_backtest_protocol(
            strategy_artifact=artifact,
            dataset=short_dataset,
            run_id="bt-short-001",
        )
        self.assertEqual(evaluation["status"], INSUFFICIENT_HISTORY_STATUS)
        self.assertFalse(evaluation["history_check"]["sufficient"])
        self.assertLess(evaluation["pit_history_days"], 730)




# --- SCREEN-BACKTEST-NON-TRADED-NO-FILL-20261202: a governed non-traded session is an unfilled decision --------

NT_SYMBOL, NT_SESSION = "2330.TW", "2026-09-17"  # recorded BUY decision; the bar is removed below


def _nt_case(status=None, halts=None, *, drop_bar=True):
    from services.research.tests.test_candidate_pool_parity import recorded_dataset
    from services.registry.test_candidate_pool import screen_artifact

    artifact = screen_artifact()
    artifact["parameters"]["symbols"] = ["2330.TW"]
    dataset = recorded_dataset()
    market = dataset["candidate_pool_market"]
    if status is not None:
        market["non_traded_sessions"] = status
    if halts is not None:
        market["corporate_action_halts"] = halts
    if drop_bar:
        dataset["records"] = [r for r in dataset["records"]
                              if (r["instrument"], r["date"]) != (NT_SYMBOL, NT_SESSION)]
    return dataset, artifact


def _nt_replay(dataset, artifact):
    from services.research.vectorbt.adapter.vectorbt_adapter import (
        GovernedVectorbtInputAdapter, _screened_artifact_replay)

    return _screened_artifact_replay(GovernedVectorbtInputAdapter().prepare(dataset), artifact)


def _listed(*inputs):
    return {"schema_version": "non_traded_sessions.v1", "status": "known", "status_unknown": {},
            "sessions": {NT_SESSION: {NT_SYMBOL: {"inputs": list(inputs), "ref": "page#ref + TWTAWU?x"}}}}


def test_unexplained_missing_execution_bar_still_refuses():
    from services.research.vectorbt.adapter.vectorbt_adapter import VectorbtWorkflowError

    with pytest.raises(VectorbtWorkflowError, match=r"lacks an execution bar on 2026-09-17"):
        _nt_replay(*_nt_case())


def test_status_unknown_for_the_venue_refuses():
    from services.research.vectorbt.adapter.vectorbt_adapter import VectorbtWorkflowError

    unknown = {"schema_version": "non_traded_sessions.v1", "status": "known", "sessions": {},
               "status_unknown": {"TW": [NT_SESSION]}}
    with pytest.raises(VectorbtWorkflowError, match=r"lacks an execution bar.*status is unknown for TW"):
        _nt_replay(*_nt_case(unknown))
    failed = {"schema_version": "corporate_action_halts.v1", "status": "unknown", "windows": [],
              "reason": "corporate_action_read_timeout"}
    with pytest.raises(VectorbtWorkflowError, match="lacks an execution bar"):
        _nt_replay(*_nt_case(halts=failed))


@pytest.mark.parametrize("inputs", [("no_close_row",), ("suspension_record",), ("no_close_row", "suspension_record")])
def test_listed_non_traded_session_leaves_the_decision_unfilled_and_position_unchanged(inputs):
    sequences, unfilled = _nt_replay(*_nt_case(_listed(*inputs)))
    baseline, _ = _nt_replay(*_nt_case(drop_bar=False))
    assert len(unfilled) == 1
    item = unfilled[0]
    assert (item["symbol"], item["session"], item["action"]) == (NT_SYMBOL, NT_SESSION, "BUY")
    assert item["position_unchanged"] == {"current_direction": "FLAT", "holding_bars": 0}
    assert [e["input"] for e in item["explained_by"]] == list(inputs)
    assert all(e["ref"] == "page#ref + TWTAWU?x" for e in item["explained_by"])
    # no view for the missing bar; the later days replay from the unchanged (flat) position, so the exit
    # that followed the filled buy in the baseline has nothing to sell.
    assert len(sequences[NT_SYMBOL]) == len(baseline[NT_SYMBOL]) - 1
    assert [v["action"] for v in baseline[NT_SYMBOL]].count("SELL") > [v["action"] for v in sequences[NT_SYMBOL]].count("SELL")
    assert sequences["2317.TW"] == baseline["2317.TW"]  # other instruments are untouched


def test_halt_window_is_half_open_and_matches_only_its_symbol():
    from services.research.vectorbt.adapter.vectorbt_adapter import VectorbtWorkflowError

    def halts(symbol, start, resume):
        return {"schema_version": "corporate_action_halts.v1", "status": "known", "windows": [
            {"symbol": symbol, "halt_start": start, "resume_date": resume, "action_id": "TWSE:2330:split:x",
             "ref": "tw_corporate_action/TWSE:2330:split:x#rev1"}]}

    _, unfilled = _nt_replay(*_nt_case(halts=halts(NT_SYMBOL, "2026-09-16", "2026-09-18")))
    assert [e["input"] for e in unfilled[0]["explained_by"]] == ["corporate_action_halt_window"]
    assert unfilled[0]["explained_by"][0]["resume_date"] == "2026-09-18"
    for symbol, start, resume in ((NT_SYMBOL, "2026-09-10", NT_SESSION),   # resumes on the session: it traded
                                  (NT_SYMBOL, "2026-09-18", "2026-09-22"),  # starts after
                                  ("2317.TW", "2026-09-16", "2026-09-18")):  # another symbol
        with pytest.raises(VectorbtWorkflowError, match="lacks an execution bar"):
            _nt_replay(*_nt_case(halts=halts(symbol, start, resume)))


def test_listed_symbol_with_a_bar_keeps_its_bar_and_screen_never_reads_the_status():
    baseline, none = _nt_replay(*_nt_case(drop_bar=False))
    with_status, unfilled = _nt_replay(*_nt_case(_listed("no_close_row"), drop_bar=False))
    assert unfilled == none == [] and with_status == baseline  # eligibility, factors and picks unchanged


def test_bundle_lists_every_unfilled_decision(monkeypatch):
    from services.research.vectorbt.adapter.vectorbt_adapter import (
        BacktestConfig, VectorbtBackend, run_vectorbt_workflow)

    monkeypatch.setenv("PANTHEON_VECTORBT_BACKEND", "real")
    dataset, artifact = _nt_case(_listed("suspension_record"))
    result = run_vectorbt_workflow(dataset, backend=VectorbtBackend(), config=BacktestConfig(strategy_artifact=artifact))
    listed = result.artifact_bundle["unfilled_decisions"]
    assert [(u["symbol"], u["session"], u["action"]) for u in listed] == [(NT_SYMBOL, NT_SESSION, "BUY")]


def test_paper_parity_same_decision_expires_unfilled_in_paper():
    from services.execution.lean_runtime.intraday_settlement import (
        pending_record, plan_daily_next_open_decision, settle)

    _, unfilled = _nt_replay(*_nt_case(_listed("no_close_row")))
    assert unfilled[0]["action"] == "BUY" and unfilled[0]["session"] == NT_SESSION  # Thursday
    plan = plan_daily_next_open_decision(event_time="2026-09-16", bar_availability_ts="2026-09-16T18:30:00+08:00",
                                         decision_time="2026-09-16T19:00:00+08:00")
    assert plan.target_day == NT_SESSION
    record = pending_record(plan, decision_id="d1", symbol=NT_SYMBOL, direction="LONG")
    assert settle(record, [], now="2026-09-17T12:00:00+08:00")["status"] == "pending_settlement"
    expired = settle(record, [], now="2026-09-18T09:00:00+08:00")
    assert expired["status"] == "expired_no_price" and expired["fill"] is None


def test_screened_windows_cut_at_governed_sessions_and_keep_every_actual_bar(monkeypatch):
    """A present bar is never lost by an index slice over instruments of unequal bar counts (real Nov 24 shape)."""
    from services.research.vectorbt.adapter.vectorbt_adapter import (
        BacktestConfig, VectorbtBackend, run_replication_backtest_protocol)

    monkeypatch.setenv("PANTHEON_VECTORBT_BACKEND", "real")
    dataset, artifact = _nt_case(_listed("no_close_row"))  # 2330 has one bar fewer than 2317 (the removed session)
    dataset["candidate_pool_market"].update(includes_delisted=True, includes_suspended=True)
    seen = {}

    class Recording(VectorbtBackend):
        def run(self, prepared, config):
            seen[prepared.dataset_id.rsplit(":", 1)[-1]] = {i: tuple(prepared.dates_by_instrument[i])
                                                            for i in prepared.instruments}
            return super().run(prepared, config)

    result = run_replication_backtest_protocol(
        dataset, artifact, backend=Recording(), min_pit_history_days=1, min_pit_history_bars=1,
        config=BacktestConfig(strategy_artifact=artifact))
    assert result["status"] == "completed"
    sessions = dataset["candidate_pool_market"]["trading_sessions"]
    cut = sessions[int(len(sessions) * 0.70)]
    for name, lower, upper in (("in_sample", sessions[0], cut), ("out_of_sample", cut, "9999")):
        for inst, days in seen[name].items():
            assert days == tuple(d for d in sessions if lower <= d < upper and (inst, d) != (NT_SYMBOL, NT_SESSION)), (name, inst)
    assert seen["out_of_sample"]["2317.TW"][-1] == sessions[-1] == seen["out_of_sample"]["2330.TW"][-1]
    assert [u["session"] for u in result["unfilled_decisions"]] == [NT_SESSION]
    folds = [seen[f"wf_fold_{k}"] for k in (1, 2, 3)]
    assert sorted({d for f in folds for days in f.values() for d in days}) == [d for d in sessions if d < cut]


NT_CASES = Path(__file__).resolve().parents[1] / "tests/fixtures/non_traded_sessions/cases.json"


def _recorded_case(symbol, tmp_path, *, with_status=True):
    """Real recorded rows around the official gaps; status through the same functions the discovery path uses."""
    from services.registry.test_candidate_pool import screen_artifact
    import services.research.template_demand_search as search
    from services.source_ingestion.tests.test_tw_corporate_action_intake import official_items, write_and_pull

    case = json.loads(NT_CASES.read_text())["cases"][symbol]
    rows = [{"instrument": f"{r['symbol']}.TW", "date": r["date"], "open": r["open"], "high": r["high"],
             "low": r["low"], "close": r["close"], "volume": r["volume_shares"], "traded_value": r["turnover_twd"],
             "available_time": f"{r['date']}T08:00:00Z"} for r in case["rows"]]
    dataset = {"dataset_id": f"recorded-{symbol}", "strategy_id": "screen-replay", "data_frequency": "daily",
               "source_dataset_refs": ["recorded"], "records": rows}
    market = {"schema_version": "candidate_pool_market.v1", "scope": "all_governed_tw", "source_refs": ["recorded"],
              "trading_sessions": case["sessions"], "calendar_coverage_through": case["sessions"][-1],
              "includes_delisted": True, "includes_suspended": True, "symbols": {}}
    for r in rows:
        bar = {"event_time": f"{r['date']}T13:30:00+08:00", "available_time": r["available_time"],
               **{k: r[k] for k in ("open", "high", "low", "close", "volume", "traded_value")}, "suspended": False}
        market["symbols"].setdefault(r["instrument"], {"dataset": "tw_price_daily", "bars": []})["bars"].append(bar)
    if with_status and symbol in ("2317", "3665"):  # official TWTAWU record: what the attestation exposes
        owner = {"suspended": {"non_traded": {"sessions": {case["missing"][0]: {"TWSE": {
            "ref": "TWTAWU record", "no_close_row": [], "suspension_record": [f"{symbol}.TWSE"]}}}, "status_unknown": {}}}}
        market["non_traded_sessions"] = search._non_traded_sessions(owner)
    if with_status and symbol in ("0050", "00631L"):  # official halt window from the real corporate-action reader
        root, _ = write_and_pull(tmp_path, official_items())
        market["corporate_action_halts"] = search._corporate_action_halts(root, sorted(market["symbols"]), case["sessions"])
        assert market["corporate_action_halts"]["status"] == "known"
    dataset["candidate_pool_market"] = market
    artifact = screen_artifact()
    artifact["parameters"].update(entry_z=0.2, pool_count=4, pool_min=1)
    for control in artifact["mutation_surface"]["controls"]:
        control["current_value"] = artifact["parameters"][control["parameter_key"]]
    artifact["parameters"]["symbols"] = [f"{symbol}.TW"]
    return dataset, artifact, case


@pytest.mark.parametrize("symbol", ["2317", "3665", "0050", "00631L"])
def test_recorded_official_gaps_are_unfilled_with_status_and_refuse_without(symbol, tmp_path):
    from services.research.vectorbt.adapter.vectorbt_adapter import VectorbtWorkflowError

    dataset, artifact, case = _recorded_case(symbol, tmp_path)
    _, unfilled = _nt_replay(dataset, artifact)
    mine = [u for u in unfilled if u["symbol"] == f"{symbol}.TW"]
    assert [u["session"] for u in mine] == case["missing"] and all(u["action"] in ("BUY", "SELL") for u in mine)
    assert all(u["explained_by"] and u["explained_by"][0]["ref"] for u in mine)
    assert len(unfilled) == len(mine)  # nobody else is unfilled
    control, artifact, _ = _recorded_case(symbol, tmp_path / "control", with_status=False)
    with pytest.raises(VectorbtWorkflowError, match=rf"{symbol}\.TW lacks an execution bar on {case['missing'][0]}"):
        _nt_replay(control, artifact)


def test_replication_protocol_runs_inside_one_screen_reuse_scope(monkeypatch):
    from services.registry import candidate_pool as cp
    from services.research.vectorbt.adapter import vectorbt_adapter as adapter

    seen = []
    monkeypatch.setattr(adapter, "_run_replication_backtest_protocol",
                        lambda *a, **k: seen.append(cp._REUSE_SCOPE.get()) or {"status": "stub"})
    assert cp._REUSE_SCOPE.get() is None
    assert adapter.run_replication_backtest_protocol({}, {})["status"] == "stub"
    assert seen == [[]] and cp._REUSE_SCOPE.get() is None
