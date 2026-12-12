"""statsmodels worker entry point for the governed research container."""
from __future__ import annotations

import hashlib
import json
import math
import os
import random
import sys
from pathlib import Path
from typing import Any, Mapping, Sequence

SERVICE_DIR = Path(__file__).resolve().parent
REPO_ROOT = SERVICE_DIR.parents[2]
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))

from adapter import (  # noqa: E402
    GovernedDataset,
    StatsmodelsBackend,
    StatsmodelsWorkflowError,
    StubStatsmodelsBackend,
    run_statsmodels_workflow,
)

SUPPORTED_ANALYSIS_PATHS = ("cointegration", "var_vecm", "markov_switching")


def _load_dataset(dataset_path: str) -> GovernedDataset:
    raw = json.loads(Path(dataset_path).read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise StatsmodelsWorkflowError("governed dataset file must contain a JSON object")
    return GovernedDataset(
        price_series=dict(raw["price_series"]),
        factor_series=dict(raw["factor_series"]),
        metadata=dict(raw.get("metadata", {}) or {}),
    )


def _sha256_canonical(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _canonicalize_value(value: Any) -> Any:
    if isinstance(value, bool) or value is None or isinstance(value, (int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise StatsmodelsWorkflowError(f"non-finite numeric result encountered: {value!r}")
        return round(value, 12)
    if isinstance(value, Mapping):
        return {str(k): _canonicalize_value(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple)):
        return [_canonicalize_value(item) for item in value]
    return str(value)


def _code_digest() -> str:
    hasher = hashlib.sha256()
    for rel in ("worker.py", "adapter/statsmodels_adapter.py"):
        target = SERVICE_DIR / rel
        hasher.update(rel.encode("utf-8"))
        hasher.update(b"\x00")
        hasher.update(target.read_bytes())
        hasher.update(b"\x00")
    return "sha256:" + hasher.hexdigest()


def _runtime_versions() -> dict[str, str]:
    versions: dict[str, str] = {
        "python": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
    }
    for pkg in ("numpy", "pandas"):
        try:
            mod = __import__(pkg)
            versions[pkg] = str(getattr(mod, "__version__", "unknown"))
        except Exception:  # noqa: BLE001
            versions[pkg] = "unavailable"
    # Resolve upstream statsmodels without letting services/research/statsmodels shadow it.
    research_dir = (REPO_ROOT / "services" / "research").resolve()
    orig_path = list(sys.path)
    try:
        shadowed = sys.modules.get("statsmodels")
        shadow_file = str(getattr(shadowed, "__file__", "") or "")
        if shadowed is not None and shadow_file and str(SERVICE_DIR.resolve()) in str(Path(shadow_file).resolve()):
            for name in list(sys.modules):
                if name == "statsmodels" or name.startswith("statsmodels."):
                    sys.modules.pop(name, None)
        sys.path[:] = [
            item
            for item in sys.path
            if item and Path(item).resolve() != research_dir
        ]
        import statsmodels as _upstream_sm  # type: ignore[import]

        versions["statsmodels"] = str(getattr(_upstream_sm, "__version__", "unknown"))
    except Exception:  # noqa: BLE001
        versions["statsmodels"] = "unavailable"
    finally:
        sys.path[:] = orig_path
    return versions


def _parse_seed(raw: str | None) -> int:
    text = str(raw if raw is not None else "0").strip() or "0"
    try:
        seed = int(text)
    except ValueError as exc:
        raise StatsmodelsWorkflowError(f"invalid STATSMODELS_SEED: {raw!r}") from exc
    if seed < 0 or seed > 2_147_483_647:
        raise StatsmodelsWorkflowError("STATSMODELS_SEED must be an integer between 0 and 2147483647")
    return seed


def _apply_seed(seed: int) -> None:
    random.seed(seed)
    try:
        import numpy as np  # type: ignore[import]

        np.random.seed(seed)
    except Exception:  # noqa: BLE001
        pass


def _parse_analysis_paths(raw: str | None) -> list[str] | None:
    if not raw or not raw.strip():
        return None
    paths = [p.strip() for p in raw.split(",") if p.strip()]
    if not paths:
        return None
    unknown = [p for p in paths if p not in SUPPORTED_ANALYSIS_PATHS]
    if unknown:
        raise StatsmodelsWorkflowError(
            f"unsupported STATSMODELS_ANALYSIS_PATHS: {', '.join(unknown)}; "
            f"allowed={', '.join(SUPPORTED_ANALYSIS_PATHS)}"
        )
    # Deduplicate preserving order.
    seen: set[str] = set()
    ordered: list[str] = []
    for p in paths:
        if p not in seen:
            seen.add(p)
            ordered.append(p)
    return ordered


def _safe_dataset_metadata(metadata: Mapping[str, Any]) -> dict[str, Any]:
    allowed = (
        "governed",
        "source_dataset_ref",
        "snapshot_id",
        "manifest_digest",
        "as_of",
        "tenant_id",
        "purpose",
    )
    return {k: metadata[k] for k in allowed if k in metadata}


def main(argv: Sequence[str] | None = None) -> int:
    _ = argv
    strict_governed = os.environ.get("STATSMODELS_STRICT_GOVERNED_INPUT", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    dataset_path = (os.environ.get("STATSMODELS_DATASET_PATH") or "").strip()
    if not dataset_path:
        if strict_governed:
            raise StatsmodelsWorkflowError(
                "strict_governed_dataset_path_required: STATSMODELS_DATASET_PATH must be provided; "
                "sample fallback is forbidden in strict governed mode"
            )
        print(
            "STATSMODELS_DATASET_PATH not set; using sample dataset for governed smoke mode",
            file=sys.stderr,
        )
        dataset_path = str(SERVICE_DIR / "examples" / "regime_dataset_sample.json")

    if not Path(dataset_path).is_file():
        raise StatsmodelsWorkflowError(f"dataset_path_not_found: {dataset_path}")

    dataset = _load_dataset(dataset_path)
    analysis_paths = _parse_analysis_paths(os.environ.get("STATSMODELS_ANALYSIS_PATHS", ""))
    seed = _parse_seed(os.environ.get("STATSMODELS_SEED", "0"))
    _apply_seed(seed)

    use_real = os.environ.get("PANTHEON_STATSMODELS_BACKEND", "stub").strip().lower() == "real"
    if strict_governed and not use_real:
        raise StatsmodelsWorkflowError(
            "statsmodels_real_backend_required: PANTHEON_STATSMODELS_BACKEND=real is mandatory in strict governed mode"
        )
    backend = StatsmodelsBackend() if use_real else StubStatsmodelsBackend()
    if use_real:
        print("PANTHEON_STATSMODELS_BACKEND=real: using StatsmodelsBackend", file=sys.stderr)

    result = run_statsmodels_workflow(
        dataset,
        analysis_paths=analysis_paths,
        backend=backend,
    )
    effective_paths = list(analysis_paths or SUPPORTED_ANALYSIS_PATHS)
    # Hash only governed data identity + numeric series + seed + analysis_paths so independent
    # personas/tenants rerunning the exact same authorized dataset reproduce identical digests.
    governed_meta_for_digest = {
        k: dataset.metadata[k]
        for k in ("governed", "source_dataset_ref", "snapshot_id", "manifest_digest", "as_of")
        if k in dataset.metadata
    }
    input_digest = _sha256_canonical(
        {
            "price_series": _canonicalize_value(dataset.price_series),
            "factor_series": _canonicalize_value(dataset.factor_series),
            "metadata": _canonicalize_value(governed_meta_for_digest),
            "analysis_paths": effective_paths,
            "seed": seed,
        }
    )
    canonical_results = _canonicalize_value(result["results_summary"])
    result_digest = _sha256_canonical(
        {
            "analysis_path": result["analysis_path"],
            "input_digest": input_digest,
            "results_summary": canonical_results,
        }
    )
    versions = _runtime_versions()
    env_digest = _sha256_canonical(versions)
    code_digest = _code_digest()

    output = {
        "artifact_id": result["artifact_id"],
        "artifact_family": result["artifact_family"],
        "artifact_state": result["registry_entry"]["artifact_state"],
        "deployment_stage": result["registry_entry"]["deployment_summary"]["current_stage"],
        "framework": result["framework"],
        "backend": "statsmodels_real" if use_real else "statsmodels_stub",
        "real_backend": bool(use_real),
        "stub": not bool(use_real),
        "analysis_path": result["analysis_path"],
        "seed": seed,
        "result_keys": sorted(result["results_summary"].keys()),
        "results_summary": canonical_results,
        "input_digest": input_digest,
        "result_digest": result_digest,
        "code_digest": code_digest,
        "env_digest": env_digest,
        "versions": versions,
        "governance": result["governance"],
        "registry_entry": result["registry_entry"],
        "dataset_metadata": _safe_dataset_metadata(dataset.metadata),
    }
    print(json.dumps(output, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
