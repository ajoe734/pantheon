"""Taiwan point-in-time evaluation and redundancy analysis for ``alpha_template.v1``."""
from __future__ import annotations

from importlib import import_module
from typing import Any, Mapping


def list_alpha_template_views(registry_service: Any) -> list[Any]:
    """Read only templates without importing the numerical evaluation runtime.

    Keep the type-filtered owner read introduced by ALPHA-TEMPLATE-READ-FAST;
    never fall back to a scan of the whole registry.
    """
    from services.registry.models import ArtifactType

    reader = getattr(registry_service.store, "list_by_artifact_type", None)
    if reader is None:
        raise RuntimeError("registry store has no type-filtered read; refusing a whole-registry scan")
    return [registry_service._to_view(e) for e in reader(ArtifactType.ALPHA_TEMPLATE)]


_HORIZON_KEYS = frozenset(("1d", "5d", "20d", "1b", "5b", "15b", "30b"))
_DECAY_KEYS = _HORIZON_KEYS | frozenset((
    "ic_change_1d_to_5d", "ic_change_1d_to_20d", "abs_ic_decay_1d_to_20d",
    "decay_ratio_20d_over_1d", "slope_per_day", "half_life_days",
))
_HORIZON_MAPS = frozenset((
    "pooled_ic", "mean_symbol_ic", "observations_by_horizon", "insufficient_by_horizon",
    "hit_rate_by_horizon", "turnover_by_horizon",
))


def _scalars(value: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in value.items() if v is None or isinstance(v, (str, int, float, bool))}


def summarize_alpha_template_evaluation(value: Any) -> dict[str, Any] | None:
    """List contract: scalar metrics and bounded aggregates, never symbol detail.

    Structured fields are opt-in, so a new symbol-sized map/list cannot silently
    inflate the list. Full persisted evaluations belong to the detail route.
    """
    if not isinstance(value, Mapping):
        return None
    out = _scalars(value)
    for key in _HORIZON_MAPS | {"decay", "ic_decay"}:
        if isinstance(value.get(key), Mapping):
            allowed = _DECAY_KEYS if key in {"decay", "ic_decay"} else _HORIZON_KEYS
            out[key] = {k: v for k, v in _scalars(value[key]).items() if k in allowed}
    if isinstance(value.get("horizons"), (list, tuple)):
        out["horizons"] = [h for h in value["horizons"] if h in (1, 5, 15, 20, 30)]
    # Correlations are per active template, independent of the symbol universe.
    if isinstance(value.get("active_correlations"), Mapping):
        out["active_correlations"] = _scalars(value["active_correlations"])
    for key in ("evaluation_context", "source_snapshot"):
        if isinstance(value.get(key), Mapping):
            out[key] = _scalars(value[key])
    context = value.get("evaluation_context")
    if isinstance(context, Mapping):
        if isinstance(context.get("symbol_selection"), Mapping):
            out["evaluation_context"]["symbol_selection"] = _scalars(context["symbol_selection"])
        if isinstance(context.get("horizons_without_enough_observations"), (list, tuple)):
            out["evaluation_context"]["horizons_without_enough_observations"] = [
                h for h in context["horizons_without_enough_observations"] if h in _HORIZON_KEYS
            ]
    if isinstance(value.get("intraday"), Mapping):
        out["intraday"] = summarize_alpha_template_evaluation(value["intraday"])
    return out


def __getattr__(name: str) -> Any:
    # Preserve the public evaluation/scheduler API while keeping list reads
    # independent of numpy/pandas, even on the first request after a restart.
    if name not in __all__:
        raise AttributeError(name)
    module = ".schedule" if name in {"ScheduleConfig", "TemplateEvaluationScheduler"} else ".evaluator"
    return getattr(import_module(module, __name__), name)

__all__ = [
    "list_alpha_template_views",
    "summarize_alpha_template_evaluation",
    "DEFAULT_TAIWAN_BAR_COUNT",
    "DEFAULT_TAIWAN_SYMBOLS",
    "EVALUATION_HORIZONS",
    "HORIZON_KEYS",
    "REDUNDANCY_CORRELATION_THRESHOLD",
    "TaiwanEvaluationDataError",
    "summarize_universe_provenance",
    "build_taiwan_point_in_time_universe",
    "compute_active_template_redundancy",
    "compute_template_evaluation_metrics",
    "evaluate_alpha_template_library",
    "evaluate_single_alpha_template",
    "evaluate_template_point_in_time_panel",
    "evaluate_template_point_in_time_symbol",
    "load_taiwan_evaluation_universe",
    "run_alpha_template_evaluation",
    "ScheduleConfig",
    "TemplateEvaluationScheduler",
]
