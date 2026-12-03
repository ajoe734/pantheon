"""Offline in-container verification probe for Research Numba 0.68.1 acceptance.

Runs strictly offline (--network none) inside both the reconstructed authentic
Numba 0.68.0 baseline image and the exact served hosted Dev Numba 0.68.1
candidate image against the identical immutable input JSON file.
"""
from __future__ import annotations

import hashlib
import importlib.metadata
import inspect
import json
import math
import platform
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

# Ensure site-packages upstream libraries (statsmodels, vectorbt, quantlib) are
# not shadowed by /workspace/services/research/{statsmodels,vectorbt,quantlib}.
sys.path = [p for p in sys.path if Path(p).resolve() != Path("/workspace/services/research")]
if "/workspace" not in sys.path:
    sys.path.insert(0, "/workspace")

import llvmlite
import llvmlite.binding as llvm_binding
import numba
import numpy as np
import pandas as pd
import pyarrow as pa
import QuantLib as ql
import ruptures as rpt
import statsmodels.api as sm
import vectorbt as vbt
from cryptography import __version__ as crypto_version
from cryptography.hazmat.primitives import hashes
from numba.core.registry import CPUDispatcher

from services.research.alpha_replication.shared_stores import SharedBacktestRunStore
from services.research.vectorbt.adapter.vectorbt_adapter import (
    BacktestConfig,
    VectorbtBackend,
    build_canonical_tw_strategy_artifact,
    run_vectorbt_workflow,
)


def _canonical_sha256(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, default=str, separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _collect_packages() -> dict[str, str]:
    pkgs: dict[str, str] = {}
    for dist in importlib.metadata.distributions():
        name = (dist.metadata.get("Name") or dist.name or "").strip()
        if name:
            pkgs[name.lower()] = dist.version
    return dict(sorted(pkgs.items()))


def _run_njit_kernel(close_arr: np.ndarray, open_arr: np.ndarray) -> dict[str, Any]:
    @numba.njit
    def weighted_momentum_kernel(close: np.ndarray, open_: np.ndarray) -> float:
        acc = 0.0
        n = close.shape[0]
        for i in range(1, n):
            ret = (close[i] - open_[i - 1]) / open_[i - 1]
            acc += ret * (1.0 + 0.001 * i)
        return acc / float(max(n - 1, 1))

    jit_val = float(weighted_momentum_kernel(close_arr, open_arr))
    py_val = float(weighted_momentum_kernel.py_func(close_arr, open_arr))
    sigs = [str(s) for s in weighted_momentum_kernel.signatures]
    return {
        "disable_jit": bool(numba.config.DISABLE_JIT),
        "llvm_version_info": list(llvm_binding.llvm_version_info),
        "njit_nopython_signatures": sigs,
        "njit_kernel_result": jit_val,
        "py_func_result": py_val,
        "njit_py_abs_diff": abs(jit_val - py_val),
    }


def _run_abi_checks() -> dict[str, Any]:
    digest = hashes.Hash(hashes.SHA256())
    digest.update(b"pantheon-numba-0681-abi-probe")
    crypto_hex = digest.finalize().hex()

    arr = pa.array([1.0, 2.0, 3.0], type=pa.float64())
    pa_sum = float(sum(arr.to_pylist()))

    ql_date = ql.Date(2, 12, 2026)
    ql_iso = ql_date.ISO()

    sig = np.concatenate([np.zeros(20), np.ones(20)])
    algo = rpt.Pelt(model="rbf").fit(sig)
    bkps = algo.predict(pen=1.0)

    return {
        "cryptography_version": crypto_version,
        "cryptography_sha256_prefix": crypto_hex[:16],
        "pyarrow_version": pa.__version__,
        "pyarrow_sum_float64": pa_sum,
        "quantlib_version": ql.__version__,
        "quantlib_date_iso": ql_iso,
        "ruptures_version": rpt.__version__,
        "ruptures_bkps": bkps,
        "statsmodels_version": getattr(sm, "__version__", importlib.metadata.version("statsmodels")),
        "statsmodels_file": str(getattr(sm, "__file__", "")),
        "vectorbt_version": vbt.__version__,
    }


def _run_pr10866_accumulator_dtype_matrix() -> dict[str, Any]:
    # Wrap scalar reductions in a 1-element array inside @njit so Numba's true
    # compiled accumulator dtype is preserved instead of being boxed to Python int/float.
    ops = {
        "np.sum": (lambda a: np.sum(a), numba.njit(lambda a: np.array([np.sum(a)]))),
        "np.prod": (lambda a: np.prod(a), numba.njit(lambda a: np.array([np.prod(a)]))),
        "np.cumsum": (lambda a: np.cumsum(a), numba.njit(lambda a: np.cumsum(a))),
        "np.cumprod": (lambda a: np.cumprod(a), numba.njit(lambda a: np.cumprod(a))),
        "np.nansum": (lambda a: np.nansum(a), numba.njit(lambda a: np.array([np.nansum(a)]))),
        "np.nanprod": (lambda a: np.nanprod(a), numba.njit(lambda a: np.array([np.nanprod(a)]))),
    }
    dtypes = [
        "bool",
        "int8",
        "int16",
        "int32",
        "int64",
        "uint8",
        "uint16",
        "uint32",
        "uint64",
        "float32",
        "float64",
    ]
    matches = 0
    mismatches = []
    for op_name, (np_fn, nb_fn) in ops.items():
        for dt_name in dtypes:
            dt = np.dtype(dt_name)
            if dt_name == "bool":
                arr = np.array([True, False, True, True], dtype=dt)
            else:
                arr = np.array([1, 2, 3, 4], dtype=dt)
            np_res = np_fn(arr)
            nb_res = nb_fn(arr)
            np_dt = str(np.asarray(np_res).dtype)
            nb_dt = str(np.asarray(nb_res).dtype)
            if np_dt == nb_dt:
                matches += 1
            else:
                mismatches.append(
                    {
                        "op": op_name,
                        "input_dtype": dt_name,
                        "numpy_dtype": np_dt,
                        "numba_dtype": nb_dt,
                        "matches_numpy": False,
                    }
                )
    return {
        "total_cases": len(ops) * len(dtypes),
        "matches_numpy_2_4_6": matches,
        "mismatches_vs_numpy_2_4_6": len(mismatches),
        "mismatches": mismatches,
    }


def _collect_compiled_vectorbt_dispatchers() -> list[str]:
    compiled: set[str] = set()
    for mod_name, mod in list(sys.modules.items()):
        if not mod_name.startswith("vectorbt") or mod is None:
            continue
        for attr_name, obj in vars(mod).items():
            if isinstance(obj, CPUDispatcher) and getattr(obj, "signatures", None):
                compiled.add(f"{mod_name}.{attr_name}")
    return sorted(compiled)


def _extract_workflow_summary(wf_res: Any) -> dict[str, Any]:
    bt = wf_res.backtest_result
    bundle = wf_res.artifact_bundle
    # Normalize volatile runtime timestamps/run_ids before canonical hashing while preserving
    # every numerical, signal, fill, row, metric, and governance/lineage field.
    def _strip_volatile(obj: Any) -> Any:
        if isinstance(obj, dict):
            return {
                k: _strip_volatile(v)
                for k, v in obj.items()
                if k not in {"generated_at", "created_at", "completed_at", "timestamp", "run_id", "backtest_run_id"}
            }
        if isinstance(obj, list):
            return [_strip_volatile(x) for x in obj]
        return obj

    bundle_norm = _strip_volatile(json.loads(json.dumps(bundle, default=str)))
    rows_signals_fills: dict[str, Any] = {}
    for inst, res in sorted(bt.per_instrument_metrics.items()):
        rows_signals_fills[inst] = {
            "rows": int(res.get("num_bars", 0)),
            "buy_fill_count": int(res.get("buy_fill_count", 0)),
            "sell_fill_count": int(res.get("sell_fill_count", 0)),
            "trade_count": int(res.get("trade_count", 0)),
            "round_trips": int(res.get("round_trips", 0)),
            "unfilled_decisions": list(res.get("unfilled_decisions") or []),
        }
    per_inst_metrics = {
        inst: json.loads(json.dumps(res, default=str))
        for inst, res in sorted(bt.per_instrument_metrics.items())
    }
    agg_metrics = json.loads(json.dumps(bt.aggregate_metrics, default=str))
    lineage = {
        "artifact_family": bundle.get("artifact_family"),
        "dataset_id": bundle.get("dataset_id"),
        "strategy_id": bundle.get("strategy_id"),
        "framework": bundle.get("framework"),
        "framework_version": bundle.get("framework_version"),
        "registry_artifact_state": bundle.get("registry_artifact_state"),
        "source_dataset_refs": bundle.get("source_dataset_refs"),
        "governance": bundle.get("governance"),
    }
    return {
        "backend": bt.backend,
        "canonical_bundle_sha256": _canonical_sha256(bundle_norm),
        "rows_signals_fills": rows_signals_fills,
        "per_instrument_metrics": per_inst_metrics,
        "aggregate_metrics": agg_metrics,
        "lineage": lineage,
    }


def _read_committed_repo_fixture() -> dict[str, Any]:
    fixture_path = Path("/workspace/services/research/replication/fixtures/recorded_backtest_tw_2330.json")
    evaluation = json.loads(fixture_path.read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory() as td:
        store = SharedBacktestRunStore(Path(td) / "backtest_runs.json")
        run_id = store.record(evaluation)
        loaded = store.get(run_id)
    assert loaded is not None
    eval_digest = _canonical_sha256(evaluation)
    return {
        "fixture_path": "services/research/replication/fixtures/recorded_backtest_tw_2330.json",
        "recorded_run_id": run_id,
        "loaded_present": True,
        "artifact_checksum": evaluation["strategy_artifact"]["checksum"],
        "evaluation_digest": eval_digest,
        "aggregate_metrics": loaded.get("aggregate_metrics"),
    }


def main() -> None:
    input_path = Path(sys.argv[1])
    payload = json.loads(input_path.read_text(encoding="utf-8"))
    dataset = payload["dataset"]
    dataset_digest = _canonical_sha256(dataset)

    with open("/workspace/requirements.lock", "rb") as f:
        lock_sha256 = hashlib.sha256(f.read()).hexdigest()

    pip_check = subprocess.run(["pip", "check"], capture_output=True, text=True)
    packages = _collect_packages()

    # Extract 2330.TWSE arrays for direct @njit kernel check
    tw2330 = [r for r in dataset["records"] if r["instrument"] == "2330.TWSE"]
    close_arr = np.array([float(r["close"]) for r in tw2330], dtype=np.float64)
    open_arr = np.array([float(r["open"]) for r in tw2330], dtype=np.float64)

    njit_res = _run_njit_kernel(close_arr, open_arr)
    abi_res = _run_abi_checks()
    dtype_matrix = _run_pr10866_accumulator_dtype_matrix()

    # Strategy 1: MA crossover from signals via real VectorbtBackend
    cfg_ma = BacktestConfig(
        strategy_params={"short_window": 5, "long_window": 20},
        init_cash=100000.0,
        apply_taiwan_fill_costs=True,
    )
    wf_ma = run_vectorbt_workflow(dataset, backend=VectorbtBackend(), config=cfg_ma)
    ma_summary = _extract_workflow_summary(wf_ma)

    # Strategy 2: Canonical TW momentum artifact from orders via real VectorbtBackend
    from services.registry.strategy_artifact import strategy_artifact_checksum

    canon_art = build_canonical_tw_strategy_artifact(
        strategy_id="strat-oss-numba-0681-momentum",
        symbols=("2330.TW", "0050.TW"),
        lookback_bars=3,
        momentum_threshold=0.005,
        order_quantity=10,
    )
    cfg_mom = BacktestConfig(
        init_cash=100000.0,
        apply_taiwan_fill_costs=True,
        strategy_artifact=canon_art,
    )
    wf_mom = run_vectorbt_workflow(dataset, backend=VectorbtBackend(), config=cfg_mom)
    mom_summary = _extract_workflow_summary(wf_mom)
    mom_summary["strategy_artifact_checksum"] = strategy_artifact_checksum(canon_art)

    compiled_vbt_dispatchers = _collect_compiled_vectorbt_dispatchers()
    fixture_readback = _read_committed_repo_fixture()

    out = {
        "provenance": {
            "python_version": platform.python_version(),
            "platform": platform.platform(),
            "lock_sha256": lock_sha256,
            "pip_check_rc": pip_check.returncode,
            "pip_check_out": pip_check.stdout.strip(),
            "installed_package_count": len(packages),
            "installed_packages": packages,
            "numba": numba.__version__,
            "llvmlite": llvmlite.__version__,
            "numpy": np.__version__,
            "pandas": pd.__version__,
            "vectorbt": vbt.__version__,
        },
        "dataset_digest": dataset_digest,
        "typed_api_abi_and_jit": {
            **njit_res,
            **abi_res,
            "vectorbt_jit_dispatchers_compiled_count": len(compiled_vbt_dispatchers),
            "vectorbt_jit_dispatchers_compiled": compiled_vbt_dispatchers,
        },
        "upstream_accumulator_dtype_behavior": dtype_matrix,
        "same_input_comparison": {
            "ma_crossover_from_signals": ma_summary,
            "canonical_momentum_from_orders": mom_summary,
        },
        "committed_repo_fixture": fixture_readback,
    }
    print(json.dumps(out, sort_keys=True))


if __name__ == "__main__":
    main()
