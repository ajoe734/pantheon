"""vectorbt worker entry point for the governed research container."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

SERVICE_DIR = Path(__file__).resolve().parent
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))

from adapter import (
    BacktestConfig,
    GovernedBacktestRefusal,
    StubVectorbtBackend,
    VectorbtBackend,
    run_governed_persona_backtest,
    run_vectorbt_workflow,
)


def _strict_governed_mode() -> bool:
    return os.environ.get("VECTORBT_STRICT_GOVERNED_INPUT", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def main() -> int:
    strict = _strict_governed_mode()
    dataset_path = (os.environ.get("VECTORBT_DATASET_PATH") or "").strip()
    use_real = os.environ.get("PANTHEON_VECTORBT_BACKEND", "stub").strip().lower() == "real"

    if strict:
        if not dataset_path:
            print(
                json.dumps(
                    {
                        "error": "sample_dataset_forbidden",
                        "message": "VECTORBT_STRICT_GOVERNED_INPUT requires explicit VECTORBT_DATASET_PATH; sample fallback is refused.",
                    }
                ),
                file=sys.stderr,
            )
            return 2
        resolved = Path(dataset_path).resolve()
        sample_resolved = (SERVICE_DIR / "examples" / "strategy_dataset_sample.json").resolve()
        if resolved == sample_resolved or "strategy_dataset_sample" in resolved.name.lower():
            print(
                json.dumps(
                    {
                        "error": "sample_dataset_forbidden",
                        "message": "VECTORBT_STRICT_GOVERNED_INPUT refuses the sample dataset path.",
                    }
                ),
                file=sys.stderr,
            )
            return 2
        if not use_real:
            print(
                json.dumps(
                    {
                        "error": "stub_worker_forbidden",
                        "message": "VECTORBT_STRICT_GOVERNED_INPUT requires PANTHEON_VECTORBT_BACKEND=real; stub backend is refused.",
                    }
                ),
                file=sys.stderr,
            )
            return 2

        dataset = json.loads(resolved.read_text(encoding="utf-8"))
        strategy_params = {
            "short_window": int(os.environ.get("VECTORBT_SHORT_WINDOW", "5")),
            "long_window": int(os.environ.get("VECTORBT_LONG_WINDOW", "20")),
        }
        try:
            governed = run_governed_persona_backtest(
                dataset,
                research_mode=os.environ.get("VECTORBT_RESEARCH_MODE", "exploratory"),
                strategy_params=strategy_params,
                snapshot_id=os.environ.get("VECTORBT_SNAPSHOT_ID") or dataset.get("snapshot_id"),
                dataset_manifest_digest=os.environ.get("VECTORBT_DATASET_MANIFEST_DIGEST")
                or dataset.get("dataset_manifest_digest"),
                as_of=os.environ.get("VECTORBT_AS_OF") or dataset.get("as_of"),
                asset_class=os.environ.get("VECTORBT_ASSET_CLASS", "equity"),
                market=os.environ.get("VECTORBT_MARKET", "TW"),
                in_sample_fraction=float(os.environ.get("VECTORBT_IN_SAMPLE_FRACTION", "0.70")),
                init_cash=float(os.environ.get("VECTORBT_INIT_CASH", "100000.0")),
                seed=int(os.environ.get("VECTORBT_SEED", "0")),
                requested_by=os.environ.get("VECTORBT_REQUESTED_BY", "worker"),
                strict_governed=True,
            )
        except GovernedBacktestRefusal as exc:
            print(json.dumps({"error": exc.reason, "message": str(exc)}), file=sys.stderr)
            return 2
        output = {
            "status": governed["status"],
            "backtest_run_id": governed["backtest_run_id"],
            "registry_id": governed["registry_id"],
            "artifact_ref": governed["artifact_ref"],
            "research_mode": governed["research_mode"],
            "formal_experiment_allowed": governed["formal_experiment_allowed"],
            "worker": governed["worker"],
            "backend": governed["backend"],
            "real_backend": governed["real_backend"],
            "stub": governed["stub"],
            "artifact_family": governed["artifact_family"],
            "artifact_state": governed["artifact_state"],
            "deployment_stage": governed["deployment_stage"],
            "dataset_id": governed["dataset_id"],
            "source_dataset_refs": governed["source_dataset_refs"],
            "snapshot_id": governed["snapshot_id"],
            "dataset_manifest_digest": governed["dataset_manifest_digest"],
            "protocol": governed["protocol"],
            "full": governed["full"],
            "in_sample": governed["in_sample"],
            "out_of_sample": governed["out_of_sample"],
            "input_digest": governed["input_digest"],
            "result_digest": governed["result_digest"],
            "code_digest": governed["code_digest"],
            "env_digest": governed["env_digest"],
            "versions": governed["versions"],
            "governance": governed["governance"],
        }
        print(json.dumps(output, indent=2, sort_keys=True))
        return 0

    if not dataset_path:
        print(
            "VECTORBT_DATASET_PATH not set; using sample dataset for governed smoke mode",
            file=sys.stderr,
        )
        dataset_path = str(SERVICE_DIR / "examples" / "strategy_dataset_sample.json")

    dataset = json.loads(Path(dataset_path).read_text(encoding="utf-8"))
    strategy_params = {
        "short_window": int(os.environ.get("VECTORBT_SHORT_WINDOW", "5")),
        "long_window": int(os.environ.get("VECTORBT_LONG_WINDOW", "20")),
    }
    config = BacktestConfig(
        version=os.environ.get("VECTORBT_ARTIFACT_VERSION", "1.0.0"),
        requested_by=os.environ.get("VECTORBT_REQUESTED_BY", "worker"),
        strategy_params=strategy_params,
        init_cash=float(os.environ.get("VECTORBT_INIT_CASH", "100000.0")),
        fees=float(os.environ.get("VECTORBT_FEES", "0.001")),
    )

    backend = VectorbtBackend() if use_real else StubVectorbtBackend()
    if use_real:
        print("PANTHEON_VECTORBT_BACKEND=real: using VectorbtBackend", file=sys.stderr)

    result = run_vectorbt_workflow(dataset, backend=backend, config=config)
    output = {
        "registry_id": result.registry_entry["registry_id"],
        "artifact_state": result.registry_entry["artifact_state"],
        "deployment_stage": result.registry_entry["deployment_summary"]["current_stage"],
        "storage_path": result.registry_entry["storage_ref"]["path"],
        "checksum": result.registry_entry["checksum"],
        "aggregate_metrics": result.backtest_result.aggregate_metrics,
    }
    print(json.dumps(output, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
