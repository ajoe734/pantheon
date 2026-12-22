"""Bounded factor-rule grammar, point-in-time input resolver, and deterministic evaluator.

This module implements the ``factor_rule_v1`` strategy logic kind (design §9.2
and development plan §3.4). A factor rule is a bounded JSON expression tree over
governed point-in-time feature inputs and strategy parameters:

* Every numeric constant in a ``factor_rule_v1`` ``StrategyArtifact`` is a
  ``{"const_param": "<key>"}`` reference whose parameter is declared in
  ``parameters`` and in ``mutation_surface.controls`` with an ``allowed_range``
  and ``step``.
* The structure of the rule (``strategy_logic``) is immutable within a single
  ``StrategyArtifact``.
* Point-in-time inputs are filtered by ``available_time <= decision_time`` and
  ``event_time + timedelta(days=availability_lag_days) <= decision_time`` before
  any operator executes, so future observations are strictly invisible.
* Both vectorbt backtests and paper signal evaluation call the same evaluator.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
import contextlib
import contextvars
import math
import re
from typing import Any, Mapping, Sequence


class FactorRuleValidationError(ValueError):
    """Raised when a factor rule AST, input spec, or evaluation input is invalid."""

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


EVALUATOR_SEMANTICS_V1 = "factor_rule_eval.v1"
EVALUATOR_SEMANTICS_V2 = "factor_rule_eval.v2"
SUPPORTED_EVALUATOR_SEMANTICS_VERSIONS: frozenset[str] = frozenset(
    {EVALUATOR_SEMANTICS_V1, EVALUATOR_SEMANTICS_V2}
)

# Normative per-point validity_reason closed enum (SD_FREEZE_DATA_FACTOR.md §4.3).
VALIDITY_REASON_OK: None = None
VALIDITY_REASON_MISSING_INPUT = "missing_input"
VALIDITY_REASON_INSUFFICIENT_HISTORY = "insufficient_history"
VALIDITY_REASON_NOT_YET_AVAILABLE = "not_yet_available"
VALIDITY_REASON_ZERO_DENOMINATOR = "zero_denominator"
VALIDITY_REASON_ZERO_VARIANCE = "zero_variance"
VALIDITY_REASON_NON_FINITE = "non_finite"

VALIDITY_REASONS: frozenset[str | None] = frozenset(
    {
        VALIDITY_REASON_OK,
        VALIDITY_REASON_MISSING_INPUT,
        VALIDITY_REASON_INSUFFICIENT_HISTORY,
        VALIDITY_REASON_NOT_YET_AVAILABLE,
        VALIDITY_REASON_ZERO_DENOMINATOR,
        VALIDITY_REASON_ZERO_VARIANCE,
        VALIDITY_REASON_NON_FINITE,
    }
)

# Coarse 5-category classification mapping from the normative closed enum.
VALIDITY_REASON_CATEGORY: Mapping[str | None, str] = {
    VALIDITY_REASON_OK: "ok",
    VALIDITY_REASON_INSUFFICIENT_HISTORY: "warmup",
    VALIDITY_REASON_MISSING_INPUT: "missing_input",
    VALIDITY_REASON_NOT_YET_AVAILABLE: "pit_unavailable",
    VALIDITY_REASON_ZERO_DENOMINATOR: "arithmetic_undefined",
    VALIDITY_REASON_ZERO_VARIANCE: "arithmetic_undefined",
    VALIDITY_REASON_NON_FINITE: "arithmetic_undefined",
}


def validate_evaluator_semantics_version(version: Any) -> str:
    """Validate and return an explicitly supported ``evaluator_semantics_version``."""
    if not isinstance(version, str) or version not in SUPPORTED_EVALUATOR_SEMANTICS_VERSIONS:
        raise FactorRuleValidationError(
            f"unsupported evaluator_semantics_version {version!r}; "
            f"supported: {sorted(SUPPORTED_EVALUATOR_SEMANTICS_VERSIONS)}",
            code="EVALUATOR_VERSION_UNSUPPORTED",
        )
    return version


_IDENTIFIER_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
_EPSILON = 1e-12
MAX_FACTOR_AST_DEPTH = 12
MAX_FACTOR_WINDOW_BARS = 504

BUILT_IN_PRICE_VOLUME_FIELDS: frozenset[str] = frozenset(
    {"open", "high", "low", "close", "volume", "vwap"}
)
# SD_INTRADAY_MINUTE_BARS §6.1: governed minute datasets (1m stored, coarser derived).
INTRADAY_PRICE_VOLUME_DATASETS: frozenset[str] = frozenset(
    {"tw_price_1m", "tw_price_5m", "tw_price_15m", "tw_price_30m", "tw_price_60m"}
)
AVAILABILITY_LAG_UNITS: tuple[str, ...] = ("days", "minutes")
# Declared ``parameters.bar_frequency`` -> governed intraday dataset (SD §6.1).
# Mirrors strategy_artifact.BAR_FREQUENCY_DATASETS (a test pins equality).
INTRADAY_FREQUENCY_DATASETS: dict[str, str] = {
    "1m": "tw_price_1m",
    "5m": "tw_price_5m",
    "15m": "tw_price_15m",
    "30m": "tw_price_30m",
    "60m": "tw_price_60m",
}
_DAILY_BAR_FREQUENCY = "1d"


def declared_intraday_frequency(parameters: Mapping[str, Any] | None) -> str | None:
    """Return the declared intraday ``bar_frequency`` or None for daily/undeclared.

    Any other declared value fails closed (SD §6.1: no frequencies outside the
    governed set).
    """
    if not isinstance(parameters, Mapping) or "bar_frequency" not in parameters:
        return None
    freq = parameters["bar_frequency"]
    if isinstance(freq, str) and freq in INTRADAY_FREQUENCY_DATASETS:
        return freq
    if freq == _DAILY_BAR_FREQUENCY:
        return None
    raise FactorRuleValidationError(
        f"parameters.bar_frequency {freq!r} is not allowed; "
        f"allowed: {_DAILY_BAR_FREQUENCY}, {', '.join(INTRADAY_FREQUENCY_DATASETS)}"
    )

_DAILY_PRICE_VOLUME_DATASETS: frozenset[str] = frozenset(
    {
        "tw_price_volume",
        "tw_price_daily",
        "price_volume",
        "ohlcv",
        "tw_official_daily",
        "STOCK_DAY_ALL",
        "tpex_mainboard_daily_close_quotes",
    }
)
PRICE_VOLUME_DATASETS = _DAILY_PRICE_VOLUME_DATASETS | INTRADAY_PRICE_VOLUME_DATASETS


@dataclass(frozen=True)
class FeatureDefinition:
    """Governed point-in-time feature definition in the feature catalogue."""

    dataset: str
    field: str
    min_availability_lag_days: int = 0
    description: str = ""
    # SD §6.3: ``min_availability_lag`` carries a unit.  Minute features are lagged
    # in minutes beyond bar close; every other feature keeps its day-denominated lag.
    availability_lag_unit: str = "days"
    min_availability_lag: int | None = None
    # Indicator windows reset at the 09:00 session start unless declared otherwise.
    cross_session: bool = False
    # Screen refreshes cannot outrun publication. Custom catalogue entries must
    # declare this to participate in a screen; legacy evaluation is unaffected.
    release_cadence: str | None = None

    def __post_init__(self) -> None:
        if self.release_cadence not in {None, "daily", "weekly", "monthly", "quarterly"}:
            raise FactorRuleValidationError("invalid feature release_cadence")
        if self.availability_lag_unit not in AVAILABILITY_LAG_UNITS:
            raise FactorRuleValidationError(
                "feature definition availability_lag_unit must be one of "
                + "/".join(AVAILABILITY_LAG_UNITS)
            )
        if self.min_availability_lag is None:
            lag = self.min_availability_lag_days if self.availability_lag_unit == "days" else 0
            object.__setattr__(self, "min_availability_lag", lag)
        lag = self.min_availability_lag
        if isinstance(lag, bool) or not isinstance(lag, int) or lag < 0:
            raise FactorRuleValidationError(
                "feature definition min_availability_lag must be a non-negative integer"
            )
        if self.availability_lag_unit == "minutes" and self.min_availability_lag_days != 0:
            raise FactorRuleValidationError(
                "minute-unit feature definitions must not carry a day lag"
            )
        if self.availability_lag_unit == "days" and lag != self.min_availability_lag_days:
            raise FactorRuleValidationError(
                "day-unit min_availability_lag must equal min_availability_lag_days"
            )
        if not isinstance(self.cross_session, bool):
            raise FactorRuleValidationError("feature definition cross_session must be a boolean")


# Seeded governed feature catalogue (Design §5, §8.5, §9.2 and Plan §3.4).
# Additional datasets/fields can be registered via register_feature_definition.
_FEATURE_CATALOGUE: dict[tuple[str, str], FeatureDefinition] = {}
# Index field ownership at registration, not on every bar of a replay.
# A shared field has no unique owner and cannot serve as an input alias.
_FIELD_OWNER: dict[str, str | None] = {}


def register_feature_definition(definition: FeatureDefinition) -> None:
    """Register or update a governed feature definition in the catalogue."""
    if not isinstance(definition.dataset, str) or not definition.dataset.strip():
        raise FactorRuleValidationError("feature definition dataset must be a non-empty string")
    if not isinstance(definition.field, str) or not definition.field.strip():
        raise FactorRuleValidationError("feature definition field must be a non-empty string")
    if (
        isinstance(definition.min_availability_lag_days, bool)
        or not isinstance(definition.min_availability_lag_days, int)
        or definition.min_availability_lag_days < 0
    ):
        raise FactorRuleValidationError(
            "feature definition min_availability_lag_days must be a non-negative integer"
        )
    dataset, field = definition.dataset.strip(), definition.field.strip()
    _FEATURE_CATALOGUE[(dataset, field)] = definition
    if _FIELD_OWNER.setdefault(field, dataset) != dataset:
        _FIELD_OWNER[field] = None


def get_feature_definition(dataset: str, field: str) -> FeatureDefinition | None:
    """Return a registered feature definition if present in the catalogue."""
    return _FEATURE_CATALOGUE.get((dataset, field))


def list_feature_definitions() -> tuple[FeatureDefinition, ...]:
    """Return all registered feature definitions sorted by (dataset, field)."""
    return tuple(
        _FEATURE_CATALOGUE[key] for key in sorted(_FEATURE_CATALOGUE.keys())
    )


def _seed_default_feature_catalogue() -> None:
    for ds in PRICE_VOLUME_DATASETS:
        intraday = ds in INTRADAY_PRICE_VOLUME_DATASETS
        for fld in BUILT_IN_PRICE_VOLUME_FIELDS:
            register_feature_definition(
                FeatureDefinition(
                    dataset=ds,
                    field=fld,
                    min_availability_lag_days=0,
                    description=(
                        f"Intraday price-volume {fld} ({ds}), 0 minutes beyond bar close"
                        if intraday
                        else f"Daily price-volume {fld} ({ds})"
                    ),
                    availability_lag_unit="minutes" if intraday else "days",
                    release_cadence="daily",
                )
            )
    from services.source_ingestion.feature_catalogue import (
        MARKET_CHIP_DATASETS, REGIME_DATASETS, catalogue_fields, lag_days_for,
    )
    for field in catalogue_fields():
        if field.dataset in MARKET_CHIP_DATASETS:
            register_feature_definition(FeatureDefinition(
                dataset=field.dataset, field=field.field,
                min_availability_lag_days=lag_days_for(field.dataset, field.field),
                description=field.description, release_cadence="daily",
            ))
        elif field.dataset in REGIME_DATASETS:
            register_feature_definition(FeatureDefinition(
                dataset=field.dataset, field=field.field,
                min_availability_lag_days=lag_days_for(field.dataset, field.field),
                description=field.description, release_cadence="daily",
            ))
    seeded: tuple[tuple[str, str, int, str], ...] = (
        ("tw_industry_classification", "industry_code", 0, "Prospectively observed official industry category"),
        ("tw_sector_flows", "net_shares", 0, "Sector institutional net shares; maximum constituent availability"),
        ("tw_monthly_revenue", "yoy", 10, "Taiwan listed company monthly revenue YoY (%)"),
        ("tw_monthly_revenue", "mom", 10, "Taiwan listed company monthly revenue MoM (%)"),
        ("tw_monthly_revenue", "revenue", 10, "Taiwan listed company monthly revenue"),
        ("tw_quarterly_statements", "eps", 45, "Quarterly earnings per share"),
        ("tw_quarterly_statements", "operating_margin", 45, "Quarterly operating margin"),
        ("tw_quarterly_statements", "gross_margin", 45, "Quarterly gross margin"),
        ("tw_quarterly_statements", "roe", 45, "Quarterly return on equity"),
        ("tw_margin_transactions", "margin_balance", 0, "Daily margin purchase balance"),
        ("tw_margin_transactions", "short_balance", 0, "Daily short sale balance"),
        ("tw_margin_transactions", "margin_change", 0, "Daily margin balance change"),
        ("tw_valuation_bwibbu", "pe_ratio", 0, "Daily P/E ratio from BWIBBU_ALL"),
        ("tw_valuation_bwibbu", "pb_ratio", 0, "Daily P/B ratio from BWIBBU_ALL"),
        ("tw_valuation_bwibbu", "dividend_yield", 0, "Daily dividend yield (%) from BWIBBU_ALL"),
        ("tpex_institutional_flows", "foreign_net_shares", 0, "TPEx foreign investor net shares"),
        ("tpex_institutional_flows", "trust_net_shares", 0, "TPEx investment trust net shares"),
        ("tpex_institutional_flows", "dealer_net_shares", 0, "TPEx dealer net shares"),
        ("tpex_institutional_flows", "total_inst_net_shares", 0, "TPEx total 3-institution net shares"),
        ("tw_institutional_flows", "foreign_net_shares", 0, "TWSE/TPEx foreign investor net shares"),
        ("tw_institutional_flows", "trust_net_shares", 0, "TWSE/TPEx investment trust net shares"),
        ("tw_institutional_flows", "dealer_net_shares", 0, "TWSE/TPEx dealer net shares"),
        ("tw_macro_cbc", "policy_rate", 1, "CBC policy discount rate"),
        ("tw_macro_cbc", "m1b_yoy", 25, "CBC M1B money supply YoY"),
        ("tw_macro_cbc", "m2_yoy", 25, "CBC M2 money supply YoY"),
        ("tw_macro_cbc", "usd_twd", 1, "CBC NT$ per US$ exchange rate (BP01D01 column 01)"),
        ("tw_macro_ndc", "monitoring_score", 28, "NDC business cycle monitoring score"),
        ("tw_macro_ndc", "leading_index", 28, "NDC composite leading index"),
        ("tw_macro_ndc", "coincident_index", 28, "NDC composite coincident index"),
        ("tw_macro_dgbas", "cpi_yoy", 10, "DGBAS consumer price index YoY"),
        ("tw_macro_dgbas", "gdp_yoy", 30, "DGBAS quarterly GDP YoY"),
        ("tw_macro_dgbas", "export_orders_yoy", 20, "MOEA/DGBAS export orders YoY"),
        ("tw_community_attention", "post_volume", 0, "Aggregated community post volume"),
        ("tw_community_attention", "attention_zscore", 0, "Community attention volume z-score"),
        ("tw_community_attention", "bull_bear_ratio", 0, "Community bull-to-bear mention ratio"),
        ("tw_community_attention", "unique_authors", 0, "Distinct hashed community authors"),
        ("tw_community_attention", "engagement_weighted_sentiment", 0, "Engagement-weighted community sentiment"),
    )
    from services.source_ingestion.feature_catalogue import PROVIDER_SERIES_MAP, get_dataset_spec

    period_cadences = {"day": "daily", "month": "monthly", "quarter": "quarterly"}
    field_cadences = {
        (item.dataset, item.field): period_cadences[item.period_kind]
        for mappings in PROVIDER_SERIES_MAP.values() for item in mappings
    }
    for dataset, field, lag_days, desc in seeded:
        register_feature_definition(
            FeatureDefinition(
                dataset=dataset,
                field=field,
                min_availability_lag_days=lag_days,
                description=desc,
                release_cadence=field_cadences.get((dataset, field), get_dataset_spec(dataset).granularity),
            )
        )


_seed_default_feature_catalogue()


def assert_governed_feature_inputs(strategy_logic: Mapping[str, Any]) -> None:
    """Require every declared ``inputs[]`` entry to exist in the governed feature catalogue.

    Price-volume built-ins resolve through the seeded price datasets. Anything else
    must be catalogued so its availability lag is governed; the paper signal producer
    calls this before evaluating so features can only enter through the catalogue.
    """
    if not isinstance(strategy_logic, Mapping) or strategy_logic.get("kind") != "factor_rule_v1":
        return
    for idx, item in enumerate(strategy_logic.get("inputs") or ()):
        if not isinstance(item, Mapping):
            continue
        dataset, field = str(item.get("dataset") or ""), str(item.get("field") or "")
        if get_feature_definition(dataset, field) is None:
            raise FactorRuleValidationError(
                f"inputs[{idx}] ({dataset}.{field}) is not in the governed feature catalogue"
            )


def _require_aware_timestamp(value: Any, label: str) -> None:
    if isinstance(value, datetime):
        aware = value.tzinfo is not None and value.utcoffset() is not None
    elif isinstance(value, str) and value.strip():
        text = value.strip()
        if len(text) == 10:
            raise FactorRuleValidationError(f"{label} must be a timezone-aware minute timestamp")
        try:
            parsed = datetime.fromisoformat(text[:-1] + "+00:00" if text[-1:] in "Zz" else text)
        except ValueError as exc:
            raise FactorRuleValidationError(f"{label} is not a valid ISO timestamp: {value!r}") from exc
        aware = parsed.tzinfo is not None and parsed.utcoffset() is not None
    else:
        aware = False
    if not aware:
        raise FactorRuleValidationError(f"{label} must be a timezone-aware minute timestamp")


def _require_aware_decision_time(decision_time: Any) -> None:
    if isinstance(decision_time, datetime) or (
        isinstance(decision_time, str) and decision_time.strip()
    ):
        _require_aware_timestamp(decision_time, "minute decision_time")
        return
    raise FactorRuleValidationError("minute decision_time must be a timezone-aware minute timestamp")


def _require_minute_observations(
    feature_map: Mapping[str, Any], *, name: str, dataset: str, field: str
) -> Sequence[Mapping[str, Any]]:
    series = _lookup_raw_feature(feature_map, name=name, dataset=dataset, field=field)
    if not isinstance(series, (list, tuple)) or not series:
        raise FactorRuleValidationError(
            f"needs_data:{dataset}.{field}: minute input '{name}' requires dataset-bound minute observations; "
            "daily/generic close or synthetic vwap fallback is not allowed"
        )
    for idx, obs in enumerate(series):
        if (
            not isinstance(obs, Mapping)
            or not _is_number(obs.get("value"))
            or not obs.get("event_time")
            or not obs.get("available_time")
        ):
            raise FactorRuleValidationError(
                f"minute input '{name}[{idx}]' must carry value, event_time and available_time"
            )
        for meta_key, expected in (("dataset", dataset), ("field", field)):
            declared = obs.get(meta_key)
            if declared is not None and declared != expected:
                raise FactorRuleValidationError(
                    f"minute input '{name}[{idx}]' is bound to {meta_key}={declared!r}, "
                    f"expected {expected!r}; cross-dataset substitution is not allowed"
                )
        _require_aware_timestamp(obs["event_time"], f"minute input '{name}[{idx}].event_time'")
        _require_aware_timestamp(obs["available_time"], f"minute input '{name}[{idx}].available_time'")
    return series


def assert_governed_feature_observations(
    strategy_logic: Mapping[str, Any],
    features: Mapping[str, Any] | None,
    decision_time: Any,
) -> None:
    """Require catalogued, timestamped, already-available observations for non-price inputs.

    Raw numbers or untimestamped series cannot carry an availability lag, so they are
    rejected, as is an observation lacking ``event_time`` / ``available_time``.
    Future-available observations are hidden by the evaluator, never read.
    """
    if not isinstance(strategy_logic, Mapping) or strategy_logic.get("kind") != "factor_rule_v1":
        return
    feature_map: Mapping[str, Any] = features if isinstance(features, Mapping) else {}
    decision_checked = False
    for item in strategy_logic.get("inputs") or ():
        if not isinstance(item, Mapping):
            continue
        name, dataset, field = str(item.get("name")), str(item.get("dataset")), str(item.get("field"))
        if dataset in _DAILY_PRICE_VOLUME_DATASETS:
            continue
        if dataset in INTRADAY_PRICE_VOLUME_DATASETS:
            # SD §6.3: minute inputs must be dataset-bound, timezone-aware observations
            # evaluated at an explicit decision_time; no daily/generic/raw fallback.
            _require_aware_decision_time(decision_time)
            _require_minute_observations(feature_map, name=name, dataset=dataset, field=field)
            continue
        if not decision_checked:
            # decision_time stays optional for timestamp-free built-in price inputs;
            # any non-price (point-in-time) input requires a valid one.
            _parse_timestamp_utc(decision_time, is_decision_time=True)
            decision_checked = True
        cat_def = get_feature_definition(dataset, field)
        if cat_def is None:
            raise FactorRuleValidationError(f"{dataset}.{field} is not in the governed feature catalogue")
        series = _lookup_raw_feature(feature_map, name=name, dataset=dataset, field=field)
        if not isinstance(series, (list, tuple)) or not series:
            raise FactorRuleValidationError(
                f"needs_data:{dataset}.{field}: feature input '{name}' requires catalogued timestamped observations"
            )
        for idx, obs in enumerate(series):
            if (
                not isinstance(obs, Mapping)
                or not _is_number(obs.get("value"))
                or not obs.get("event_time")
                or not obs.get("available_time")
            ):
                raise FactorRuleValidationError(
                    f"feature input '{name}[{idx}]' must carry value, event_time and available_time"
                )
            # Observations that are not yet available (or still inside the declared lag)
            # stay invisible: the evaluator drops them, and it raises when none remain.
            _timestamp_utc(obs["available_time"], is_decision_time=False)
            _timestamp_utc(obs["event_time"], is_decision_time=False)


# Design §9.2 (22 operators) + Plan §3.4 (14 time-series operators) = 36 operators.
DESIGN_9_2_OPERATORS: frozenset[str] = frozenset(
    {
        "lag",
        "delta",
        "pct_change",
        "ts_mean",
        "ts_std",
        "ts_zscore",
        "ts_rank",
        "ts_min",
        "ts_max",
        "ratio",
        "add",
        "sub",
        "mul",
        "div",
        "abs",
        "sign",
        "clip01",
        "gt",
        "lt",
        "and",
        "or",
        "not",
    }
)

PLAN_3_4_TIME_SERIES_OPERATORS: frozenset[str] = frozenset(
    {
        "ts_sum",
        "ts_corr",
        "ts_cov",
        "ts_slope",
        "ts_rsquare",
        "ts_resi",
        "ts_quantile",
        "ts_argmax",
        "ts_argmin",
        "ts_decay_linear",
        "log",
        "signed_power",
        "max2",
        "min2",
    }
)

TIME_SERIES_OPERATORS: frozenset[str] = DESIGN_9_2_OPERATORS | PLAN_3_4_TIME_SERIES_OPERATORS

CROSS_SECTIONAL_OPERATORS: frozenset[str] = frozenset(
    {
        "cs_rank",
        "cs_scale",
        "industry_neutralize",
    }
)

# Exact arity table for every supported operator.
OPERATOR_ARITY: Mapping[str, int] = {
    # Design §9.2
    "lag": 2,
    "delta": 2,
    "pct_change": 2,
    "ts_mean": 2,
    "ts_std": 2,
    "ts_zscore": 2,
    "ts_rank": 2,
    "ts_min": 2,
    "ts_max": 2,
    "ratio": 2,
    "add": 2,
    "sub": 2,
    "mul": 2,
    "div": 2,
    "abs": 1,
    "sign": 1,
    "clip01": 1,
    "gt": 2,
    "lt": 2,
    "and": 2,
    "or": 2,
    "not": 1,
    # Plan §3.4 time-series additions
    "ts_sum": 2,
    "ts_corr": 3,
    "ts_cov": 3,
    "ts_slope": 2,
    "ts_rsquare": 2,
    "ts_resi": 2,
    "ts_quantile": 3,
    "ts_argmax": 2,
    "ts_argmin": 2,
    "ts_decay_linear": 2,
    "log": 1,
    "signed_power": 2,
    "max2": 2,
    "min2": 2,
    # Plan §3.4 cross-sectional operators (parsed for AlphaTemplate, rejected in v1 evaluator)
    "cs_rank": 1,
    "cs_scale": 1,
    "industry_neutralize": 1,
}

# Operators whose second argument is an integer window/lag parameter.
_WINDOW_ARG1_OPERATORS: frozenset[str] = frozenset(
    {
        "lag",
        "delta",
        "pct_change",
        "ts_mean",
        "ts_std",
        "ts_zscore",
        "ts_rank",
        "ts_min",
        "ts_max",
        "ts_sum",
        "ts_slope",
        "ts_rsquare",
        "ts_resi",
        "ts_quantile",
        "ts_argmax",
        "ts_argmin",
        "ts_decay_linear",
    }
)

# Operators whose third argument is an integer window parameter.
_WINDOW_ARG2_OPERATORS: frozenset[str] = frozenset({"ts_corr", "ts_cov"})

# Operators that require window d >= 2 for meaningful regression/correlation/z-score.
_MIN_WINDOW_2_OPERATORS: frozenset[str] = frozenset(
    {"ts_corr", "ts_slope", "ts_rsquare", "ts_resi"}
)


def _is_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _is_int(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    if isinstance(value, float) and value.is_integer() and math.isfinite(value):
        return True
    return False


def parse_factor_expression(
    node: Any,
    *,
    allow_cross_sectional: bool = False,
    allow_industry_neutralize: bool = False,
    allow_literal_constants: bool = False,
    _depth: int = 1,
) -> dict[str, Any]:
    """Parse and validate a factor rule AST node into a normalized dict.

    When ``allow_cross_sectional=False`` (the default for ``factor_rule_v1``
    artifacts and per-symbol evaluation), cross-sectional operators
    (``cs_rank``, ``cs_scale``, ``industry_neutralize``) are rejected.
    When ``allow_cross_sectional=True`` (used when storing cross-sectional
    ``AlphaTemplate`` definitions), cross-sectional operators are accepted in
    the AST.
    ``allow_industry_neutralize`` is used only by the market screen validator;
    per-symbol evaluation still rejects it because it has no cross-section.
    """
    if _depth > MAX_FACTOR_AST_DEPTH:
        raise FactorRuleValidationError(
            f"factor expression exceeds maximum AST depth {MAX_FACTOR_AST_DEPTH}"
        )
    if not isinstance(node, Mapping):
        if _is_number(node) and not allow_literal_constants:
            raise FactorRuleValidationError(
                "numeric constants in factor_rule_v1 must be declared as {'const_param': '<name>'} controls, not bare literals"
            )
        raise FactorRuleValidationError("factor expression node must be a JSON object")

    keys = set(node.keys())
    if keys == {"ref"}:
        ref_name = node.get("ref")
        if not isinstance(ref_name, str) or not _IDENTIFIER_RE.match(ref_name):
            raise FactorRuleValidationError(
                f"factor expression ref must be a valid identifier, got {ref_name!r}"
            )
        return {"ref": ref_name}

    if keys == {"const_param"}:
        param_name = node.get("const_param")
        if not isinstance(param_name, str) or not _IDENTIFIER_RE.match(param_name):
            raise FactorRuleValidationError(
                f"factor expression const_param must be a valid parameter identifier, got {param_name!r}"
            )
        return {"const_param": param_name}

    if "const" in keys or "value" in keys:
        if not allow_literal_constants:
            raise FactorRuleValidationError(
                "numeric constants in factor_rule_v1 must be declared as {'const_param': '<name>'} controls, not literal constants"
            )
        lit = node.get("const", node.get("value"))
        if not _is_number(lit):
            raise FactorRuleValidationError("literal constant must be a finite number")
        return {"const": float(lit)}

    if keys != {"op", "args"}:
        raise FactorRuleValidationError(
            f"factor expression node must have keys {{'op', 'args'}}, {{'ref'}}, or {{'const_param'}}, got {sorted(keys)}"
        )

    op = node.get("op")
    if not isinstance(op, str) or not op:
        raise FactorRuleValidationError("factor expression op must be a non-empty string")

    if op in CROSS_SECTIONAL_OPERATORS:
        if not allow_cross_sectional and not (allow_industry_neutralize and op == "industry_neutralize"):
            raise FactorRuleValidationError(
                f"cross-sectional operator '{op}' is not allowed in per-symbol factor_rule_v1 evaluation"
            )
    elif op not in TIME_SERIES_OPERATORS:
        raise FactorRuleValidationError(f"unknown factor operator '{op}'")

    raw_args = node.get("args")
    if not isinstance(raw_args, Sequence) or isinstance(raw_args, (str, bytes)):
        raise FactorRuleValidationError(f"operator '{op}' args must be a list")

    expected_arity = OPERATOR_ARITY[op]
    if len(raw_args) != expected_arity:
        raise FactorRuleValidationError(
            f"operator '{op}' requires {expected_arity} argument(s), got {len(raw_args)}"
        )

    parsed_args = [
        parse_factor_expression(
            arg,
            allow_cross_sectional=allow_cross_sectional,
            allow_industry_neutralize=allow_industry_neutralize,
            allow_literal_constants=allow_literal_constants,
            _depth=_depth + 1,
        )
        for arg in raw_args
    ]
    return {"op": op, "args": parsed_args}


def collect_expression_refs_and_params(
    node: Mapping[str, Any],
    *,
    refs: set[str] | None = None,
    const_params: set[str] | None = None,
) -> tuple[set[str], set[str]]:
    """Return ``(refs, const_params)`` referenced anywhere inside ``node``."""
    if refs is None:
        refs = set()
    if const_params is None:
        const_params = set()

    if "ref" in node:
        refs.add(str(node["ref"]))
    elif "const_param" in node:
        const_params.add(str(node["const_param"]))
    elif "op" in node:
        for arg in node.get("args", ()):
            if isinstance(arg, Mapping):
                collect_expression_refs_and_params(arg, refs=refs, const_params=const_params)
    return refs, const_params


def _validate_window_And_param_constraints(
    node: Mapping[str, Any],
    parameters: Mapping[str, Any],
) -> None:
    """Validate operator-specific parameter constraints (e.g. integer window sizes, quantile bounds)."""
    if "op" not in node:
        return
    op = str(node["op"])
    args = list(node["args"])

    window_arg: Mapping[str, Any] | None = None
    if op in _WINDOW_ARG1_OPERATORS:
        window_arg = args[1]
    elif op in _WINDOW_ARG2_OPERATORS:
        window_arg = args[2]

    if window_arg is not None:
        if "const_param" not in window_arg:
            raise FactorRuleValidationError(
                f"operator '{op}' window/lag argument must be a {{'const_param': '<name>'}} reference"
            )
        param_name = str(window_arg["const_param"])
        if param_name not in parameters:
            raise FactorRuleValidationError(
                f"operator '{op}' references unknown parameter '{param_name}'"
            )
        raw_val = parameters[param_name]
        if not _is_int(raw_val):
            raise FactorRuleValidationError(
                f"operator '{op}' window/lag parameter '{param_name}' must be an integer, got {raw_val!r}"
            )
        win_val = int(raw_val)
        min_win = 0 if op == "lag" else (2 if op in _MIN_WINDOW_2_OPERATORS else 1)
        if win_val < min_win or win_val > MAX_FACTOR_WINDOW_BARS:
            raise FactorRuleValidationError(
                f"operator '{op}' window/lag parameter '{param_name}' must be in [{min_win}, {MAX_FACTOR_WINDOW_BARS}], got {win_val}"
            )

    if op == "ts_quantile":
        q_arg = args[2]
        if "const_param" not in q_arg:
            raise FactorRuleValidationError(
                "operator 'ts_quantile' quantile argument must be a {'const_param': '<name>'} reference"
            )
        q_param = str(q_arg["const_param"])
        if q_param not in parameters:
            raise FactorRuleValidationError(
                f"operator 'ts_quantile' references unknown parameter '{q_param}'"
            )
        q_val = parameters[q_param]
        if not _is_number(q_val) or float(q_val) < 0.0 or float(q_val) > 1.0:
            raise FactorRuleValidationError(
                f"operator 'ts_quantile' parameter '{q_param}' must be in [0.0, 1.0], got {q_val!r}"
            )

    for arg in args:
        if isinstance(arg, Mapping):
            _validate_window_And_param_constraints(arg, parameters)


def validate_factor_rule_logic(
    strategy_logic: Mapping[str, Any],
    parameters: Mapping[str, Any],
    mutation_surface: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate a ``factor_rule_v1`` ``strategy_logic`` block against parameters and mutation surface."""
    if not isinstance(strategy_logic, Mapping):
        raise FactorRuleValidationError("strategy_logic must be a JSON object")
    if strategy_logic.get("kind") != "factor_rule_v1":
        raise FactorRuleValidationError(
            f"expected strategy_logic.kind == 'factor_rule_v1', got {strategy_logic.get('kind')!r}"
        )

    expected_keys = {"kind", "inputs", "signal", "entry", "exit", "strength"}
    actual_keys = set(strategy_logic.keys())
    if actual_keys - {"screen"} != expected_keys:
        raise FactorRuleValidationError(
            f"factor_rule_v1 strategy_logic keys must be {sorted(expected_keys)}, got {sorted(actual_keys)}"
        )

    raw_inputs = strategy_logic.get("inputs")
    if not isinstance(raw_inputs, Sequence) or isinstance(raw_inputs, (str, bytes)):
        raise FactorRuleValidationError("factor_rule_v1 inputs must be a list")

    declared_inputs: dict[str, dict[str, Any]] = {}
    for idx, item in enumerate(raw_inputs):
        if not isinstance(item, Mapping):
            raise FactorRuleValidationError(f"inputs[{idx}] must be a JSON object")
        req_input_keys = {"name", "dataset", "field", "availability_lag_days"}
        if set(item.keys()) - {"availability_lag_minutes"} != req_input_keys:
            raise FactorRuleValidationError(
                f"inputs[{idx}] must have keys {sorted(req_input_keys)}, got {sorted(item.keys())}"
            )
        name = item.get("name")
        dataset = item.get("dataset")
        field = item.get("field")
        lag_days = item.get("availability_lag_days")
        if not isinstance(name, str) or not _IDENTIFIER_RE.match(name):
            raise FactorRuleValidationError(f"inputs[{idx}].name must be a valid identifier")
        if name == "signal":
            raise FactorRuleValidationError("inputs[].name cannot be reserved name 'signal'")
        if name in declared_inputs:
            raise FactorRuleValidationError(f"duplicate input name '{name}' in factor_rule_v1 inputs")
        if not isinstance(dataset, str) or not dataset.strip():
            raise FactorRuleValidationError(f"inputs[{idx}].dataset must be a non-empty string")
        if not isinstance(field, str) or not field.strip():
            raise FactorRuleValidationError(f"inputs[{idx}].field must be a non-empty string")
        if isinstance(lag_days, bool) or not isinstance(lag_days, int) or lag_days < 0:
            raise FactorRuleValidationError(
                f"inputs[{idx}].availability_lag_days must be a non-negative integer"
            )
        cat_def = get_feature_definition(dataset, field)
        lag_minutes = item.get("availability_lag_minutes")
        minute_feature = cat_def is not None and cat_def.availability_lag_unit == "minutes"
        if lag_minutes is not None and (
            not minute_feature or isinstance(lag_minutes, bool) or not isinstance(lag_minutes, int) or lag_minutes < 0
        ):
            raise FactorRuleValidationError(
                f"inputs[{idx}].availability_lag_minutes must be a non-negative integer on a minute-unit feature"
            )
        if minute_feature:
            assert cat_def is not None
            if lag_days != 0:
                raise FactorRuleValidationError(
                    f"inputs[{idx}] ({dataset}.{field}) is minute-unit; availability_lag_days must be 0"
                )
            if (lag_minutes or 0) < int(cat_def.min_availability_lag or 0):
                raise FactorRuleValidationError(
                    f"inputs[{idx}] ({dataset}.{field}) availability_lag_minutes={lag_minutes or 0} is below governed minimum {cat_def.min_availability_lag} minutes"
                )
        elif cat_def is not None and lag_days < cat_def.min_availability_lag_days:
            raise FactorRuleValidationError(
                f"inputs[{idx}] ({dataset}.{field}) availability_lag_days={lag_days} is below governed minimum {cat_def.min_availability_lag_days}"
            )
        declared_inputs[name] = {
            "name": name,
            "dataset": dataset,
            "field": field,
            "availability_lag_days": lag_days,
        }
        if lag_minutes is not None:
            declared_inputs[name]["availability_lag_minutes"] = lag_minutes

    # Parse and validate signal expression
    signal_ast = parse_factor_expression(
        strategy_logic.get("signal"),
        allow_cross_sectional=False,
        allow_literal_constants=False,
    )
    signal_refs, all_const_params = collect_expression_refs_and_params(signal_ast)
    declared_freq = declared_intraday_frequency(parameters)
    if (
        declared_freq is None
        and isinstance(parameters, Mapping)
        and parameters.get("bar_frequency") == _DAILY_BAR_FREQUENCY
    ):
        daily_declared_minute = sorted(
            {d["dataset"] for d in declared_inputs.values() if d["dataset"] in INTRADAY_PRICE_VOLUME_DATASETS}
        )
        if daily_declared_minute:
            raise FactorRuleValidationError(
                f"bar_frequency {_DAILY_BAR_FREQUENCY!r} contradicts declared minute input dataset(s) "
                f"{daily_declared_minute}"
            )
    if declared_freq is not None:
        # A declared minute frequency must read governed frequency-matching
        # observations; zero/non-minute inputs would leave raw closes exposed.
        freq_dataset = INTRADAY_FREQUENCY_DATASETS[declared_freq]
        minute_datasets = {
            d["dataset"] for d in declared_inputs.values() if d["dataset"] in INTRADAY_PRICE_VOLUME_DATASETS
        }
        if freq_dataset not in minute_datasets:
            raise FactorRuleValidationError(
                f"bar_frequency {declared_freq!r} requires at least one declared input "
                f"from governed dataset {freq_dataset!r}; daily/generic closes are not allowed"
            )
        if minute_datasets - {freq_dataset}:
            raise FactorRuleValidationError(
                f"bar_frequency {declared_freq!r} contradicts declared minute input dataset(s) "
                f"{sorted(minute_datasets - {freq_dataset})}"
            )
    minute_bound_strategy = declared_freq is not None or bool({
        d["dataset"] for d in declared_inputs.values() if d["dataset"] in INTRADAY_PRICE_VOLUME_DATASETS
    })
    if minute_bound_strategy:
        # Frequency isolation: a minute strategy may not read any daily/generic price
        # input (a placeholder minute input must not admit raw daily prices).
        daily_price_inputs = sorted(
            n
            for n, d in declared_inputs.items()
            if d["dataset"] in PRICE_VOLUME_DATASETS and d["dataset"] not in INTRADAY_PRICE_VOLUME_DATASETS
        )
        if daily_price_inputs:
            raise FactorRuleValidationError(
                f"minute strategy must not declare daily/generic price input(s): {daily_price_inputs}"
            )
    has_minute_input = declared_freq is not None or any(
        d["dataset"] in INTRADAY_PRICE_VOLUME_DATASETS for d in declared_inputs.values()
    )
    # Minute strategies must read every price field through a declared governed input;
    # implicit built-ins would bypass minute dataset/PIT/lag/session constraints.
    allowed_signal_refs = set(declared_inputs.keys()) | (
        set() if has_minute_input else set(BUILT_IN_PRICE_VOLUME_FIELDS)
    )
    unknown_signal_refs = signal_refs - allowed_signal_refs
    if unknown_signal_refs:
        raise FactorRuleValidationError(
            f"signal expression references undeclared input(s): {sorted(unknown_signal_refs)}"
        )
    if "signal" in signal_refs:
        raise FactorRuleValidationError("signal expression cannot self-reference 'signal'")
    _validate_window_And_param_constraints(signal_ast, parameters)

    # Validate entry block
    raw_entry = strategy_logic.get("entry")
    if not isinstance(raw_entry, Mapping) or set(raw_entry.keys()) != {"long_when", "short_when"}:
        raise FactorRuleValidationError(
            "factor_rule_v1 entry must be an object with keys {'long_when', 'short_when'}"
        )
    long_when_raw = raw_entry.get("long_when")
    short_when_raw = raw_entry.get("short_when")
    if long_when_raw is None and short_when_raw is None:
        raise FactorRuleValidationError(
            "factor_rule_v1 entry must specify at least one of long_when or short_when"
        )

    allowed_post_signal_refs = allowed_signal_refs | {"signal"}
    long_when_ast: dict[str, Any] | None = None
    if long_when_raw is not None:
        long_when_ast = parse_factor_expression(
            long_when_raw,
            allow_cross_sectional=False,
            allow_literal_constants=False,
        )
        lw_refs, _ = collect_expression_refs_and_params(
            long_when_ast, const_params=all_const_params
        )
        if lw_refs - allowed_post_signal_refs:
            raise FactorRuleValidationError(
                f"entry.long_when references undeclared input(s): {sorted(lw_refs - allowed_post_signal_refs)}"
            )
        _validate_window_And_param_constraints(long_when_ast, parameters)

    short_when_ast: dict[str, Any] | None = None
    if short_when_raw is not None:
        short_when_ast = parse_factor_expression(
            short_when_raw,
            allow_cross_sectional=False,
            allow_literal_constants=False,
        )
        sw_refs, _ = collect_expression_refs_and_params(
            short_when_ast, const_params=all_const_params
        )
        if sw_refs - allowed_post_signal_refs:
            raise FactorRuleValidationError(
                f"entry.short_when references undeclared input(s): {sorted(sw_refs - allowed_post_signal_refs)}"
            )
        _validate_window_And_param_constraints(short_when_ast, parameters)

    # Validate exit block
    raw_exit = strategy_logic.get("exit")
    if not isinstance(raw_exit, Mapping) or set(raw_exit.keys()) != {"max_holding_bars", "flat_when"}:
        raise FactorRuleValidationError(
            "factor_rule_v1 exit must be an object with keys {'max_holding_bars', 'flat_when'}"
        )
    max_hold_raw = raw_exit.get("max_holding_bars")
    flat_when_raw = raw_exit.get("flat_when")
    if max_hold_raw is None and flat_when_raw is None:
        raise FactorRuleValidationError(
            "factor_rule_v1 exit must specify at least one of max_holding_bars or flat_when"
        )

    max_hold_ast: dict[str, Any] | None = None
    if max_hold_raw is not None:
        if not isinstance(max_hold_raw, Mapping) or set(max_hold_raw.keys()) != {"const_param"}:
            raise FactorRuleValidationError(
                "exit.max_holding_bars must be a {'const_param': '<name>'} reference or null"
            )
        hold_param = max_hold_raw.get("const_param")
        if not isinstance(hold_param, str) or not _IDENTIFIER_RE.match(hold_param):
            raise FactorRuleValidationError(
                "exit.max_holding_bars.const_param must be a valid parameter identifier"
            )
        all_const_params.add(hold_param)
        if hold_param in parameters:
            hold_val = parameters[hold_param]
            if not _is_int(hold_val) or int(hold_val) < 1:
                raise FactorRuleValidationError(
                    f"exit.max_holding_bars parameter '{hold_param}' must be a positive integer, got {hold_val!r}"
                )
        max_hold_ast = {"const_param": hold_param}

    flat_when_ast: dict[str, Any] | None = None
    if flat_when_raw is not None:
        flat_when_ast = parse_factor_expression(
            flat_when_raw,
            allow_cross_sectional=False,
            allow_literal_constants=False,
        )
        fw_refs, _ = collect_expression_refs_and_params(
            flat_when_ast, const_params=all_const_params
        )
        if fw_refs - allowed_post_signal_refs:
            raise FactorRuleValidationError(
                f"exit.flat_when references undeclared input(s): {sorted(fw_refs - allowed_post_signal_refs)}"
            )
        _validate_window_And_param_constraints(flat_when_ast, parameters)

    # Validate strength expression
    strength_ast = parse_factor_expression(
        strategy_logic.get("strength"),
        allow_cross_sectional=False,
        allow_literal_constants=False,
    )
    st_refs, _ = collect_expression_refs_and_params(
        strength_ast, const_params=all_const_params
    )
    if st_refs - allowed_post_signal_refs:
        raise FactorRuleValidationError(
            f"strength expression references undeclared input(s): {sorted(st_refs - allowed_post_signal_refs)}"
        )
    _validate_window_And_param_constraints(strength_ast, parameters)

    screen = None
    if "screen" in strategy_logic:
        from .candidate_pool import screen_param_names, validate_screen

        screen = validate_screen(strategy_logic["screen"], declared_inputs, parameters)
        all_const_params.update(screen_param_names(screen))

    # Every referenced const_param must exist in parameters as a finite number
    # and must be a declared mutable control in mutation_surface.controls.
    for param_name in sorted(all_const_params):
        if param_name not in parameters:
            raise FactorRuleValidationError(
                f"factor_rule_v1 const_param '{param_name}' is missing from parameters"
            )
        param_val = parameters[param_name]
        if not _is_number(param_val):
            raise FactorRuleValidationError(
                f"factor_rule_v1 const_param '{param_name}' must have a numeric parameter value, got {param_val!r}"
            )

    if mutation_surface is not None:
        controls = mutation_surface.get("controls")
        immutable = set(mutation_surface.get("immutable_parameters") or ())
        control_map: dict[str, Mapping[str, Any]] = {}
        if isinstance(controls, Sequence) and not isinstance(controls, (str, bytes)):
            for ctrl in controls:
                if isinstance(ctrl, Mapping):
                    key = ctrl.get("parameter_key") or ctrl.get("parameter")
                    if isinstance(key, str) and key:
                        control_map[key] = ctrl

        for param_name in sorted(all_const_params):
            if param_name in immutable:
                raise FactorRuleValidationError(
                    f"factor_rule_v1 numeric constant '{param_name}' must be a mutable control, not in immutable_parameters"
                )
            if param_name not in control_map:
                raise FactorRuleValidationError(
                    f"factor_rule_v1 numeric constant '{param_name}' must be declared in mutation_surface.controls with an allowed_range and step"
                )
            ctrl = control_map[param_name]
            allowed_range = ctrl.get("allowed_range")
            step = ctrl.get("step")
            valid_range = False
            if isinstance(allowed_range, Mapping):
                r_min = allowed_range.get("min")
                r_max = allowed_range.get("max")
                valid_range = (
                    _is_number(r_min)
                    and _is_number(r_max)
                    and float(r_min) <= float(r_max)
                )
            elif isinstance(allowed_range, Sequence) and not isinstance(allowed_range, (str, bytes)) and len(allowed_range) == 2:
                valid_range = (
                    _is_number(allowed_range[0])
                    and _is_number(allowed_range[1])
                    and float(allowed_range[0]) <= float(allowed_range[1])
                )
            if not valid_range or not _is_number(step) or float(step) <= 0.0:
                raise FactorRuleValidationError(
                    f"factor_rule_v1 control '{param_name}' must declare a valid allowed_range and positive step"
                )

    result = {
        "kind": "factor_rule_v1",
        "inputs": [declared_inputs[item["name"]] for item in raw_inputs],
        "signal": signal_ast,
        "entry": {
            "long_when": long_when_ast,
            "short_when": short_when_ast,
        },
        "exit": {
            "max_holding_bars": max_hold_ast,
            "flat_when": flat_when_ast,
        },
        "strength": strength_ast,
    }
    if screen is not None:
        result["screen"] = screen
    return result


class FloatSeries(tuple):
    """A tuple already known to hold only floats (the screen replay builds these once)."""

    __slots__ = ()


def _parse_timestamp_utc(value: Any, *, is_decision_time: bool = False) -> datetime:
    """Parse an ISO-8601 timestamp, date string, or datetime into an aware UTC datetime."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if isinstance(value, date):
        t = time(23, 59, 59, 999999) if is_decision_time else time(0, 0, 0)
        return datetime.combine(value, t, tzinfo=timezone.utc)
    if not isinstance(value, str) or not value.strip():
        raise FactorRuleValidationError(f"invalid timestamp value: {value!r}")
    text = value.strip()
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        try:
            parsed_date = date.fromisoformat(text)
        except ValueError as exc:
            raise FactorRuleValidationError(f"invalid ISO date: {value!r}") from exc
        t = time(23, 59, 59, 999999) if is_decision_time else time(0, 0, 0)
        return datetime.combine(parsed_date, t, tzinfo=timezone.utc)

    if text.endswith("Z") or text.endswith("z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise FactorRuleValidationError(f"invalid ISO timestamp: {value!r}") from exc
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


_TIMESTAMP_MEMO: contextvars.ContextVar[dict | None] = contextvars.ContextVar("factor_rule_timestamp_memo", default=None)


@contextlib.contextmanager
def timestamp_memo(memo: dict):
    """Reuse parsed string timestamps for the duration of one screen replay (caller owns ``memo``)."""
    token = _TIMESTAMP_MEMO.set(memo)
    try:
        yield
    finally:
        _TIMESTAMP_MEMO.reset(token)


def _timestamp_utc(value: Any, *, is_decision_time: bool = False) -> datetime:
    """``_parse_timestamp_utc`` that parses a given string once while a replay memo is active."""
    memo = _TIMESTAMP_MEMO.get()
    if memo is None or not isinstance(value, str):
        return _parse_timestamp_utc(value, is_decision_time=is_decision_time)
    key = (value, is_decision_time)
    parsed = memo.get(key)
    if parsed is None:
        parsed = memo[key] = _parse_timestamp_utc(value, is_decision_time=is_decision_time)
    return parsed


_TAIPEI_TZ = timezone(timedelta(hours=8))


def _filter_point_in_time_series(
    raw_series: Any,
    *,
    input_name: str,
    availability_lag_days: int,
    decision_time: str | datetime | date | None,
    lag_unit: str = "days",
    session_reset: bool = False,
) -> tuple[float, ...]:
    """Filter a feature series so only observations available at or before ``decision_time`` are visible.

    ``lag_unit="minutes"`` applies the lag in minutes (intraday features).  With
    ``session_reset`` only observations of the latest visible Asia/Taipei session
    are returned, so a window never spans the overnight gap (SD §6.3).
    """
    lag_delta = (
        timedelta(minutes=max(0, int(availability_lag_days)))
        if lag_unit == "minutes"
        else timedelta(days=max(0, int(availability_lag_days)))
    )
    session_days: list[date | None] = []
    if not isinstance(raw_series, Sequence) or isinstance(raw_series, (str, bytes)):
        raise FactorRuleValidationError(
            f"feature input '{input_name}' must be a sequence of observations, got {type(raw_series).__name__}"
        )
    if len(raw_series) == 0:
        return ()

    decision_dt: datetime | None = (
        _parse_timestamp_utc(decision_time, is_decision_time=True)
        if decision_time is not None
        else None
    )

    visible_values: list[float] = []
    for idx, item in enumerate(raw_series):
        if _is_number(item):
            visible_values.append(float(item))
            session_days.append(None)
            continue

        if isinstance(item, Mapping):
            raw_val = item.get("value")
            if not _is_number(raw_val):
                raise FactorRuleValidationError(
                    f"feature input '{input_name}[{idx}].value' must be a finite number"
                )
            avail_raw = item.get("available_time")
            event_raw = item.get("event_time", item.get("date", item.get("as_of")))

            if avail_raw is None and event_raw is None:
                visible_values.append(float(raw_val))
                session_days.append(None)
                continue

            if decision_dt is None:
                raise FactorRuleValidationError(
                    f"decision_time is required when evaluating point-in-time timestamped feature input '{input_name}'"
                )

            effective_avail: datetime | None = None
            event_dt: datetime | None = None
            if avail_raw is not None:
                effective_avail = _timestamp_utc(avail_raw, is_decision_time=False)
            if event_raw is not None:
                event_dt = _timestamp_utc(event_raw, is_decision_time=False)
                lagged_dt = event_dt + lag_delta
                if effective_avail is None or lagged_dt > effective_avail:
                    effective_avail = lagged_dt

            assert effective_avail is not None
            if effective_avail <= decision_dt:
                visible_values.append(float(raw_val))
                session_days.append((event_dt or effective_avail).astimezone(_TAIPEI_TZ).date())
            continue

        if isinstance(item, (tuple, list)) and len(item) == 2:
            ts_raw, raw_val = item
            if not _is_number(raw_val):
                raise FactorRuleValidationError(
                    f"feature input '{input_name}[{idx}][1]' must be a finite number"
                )
            if decision_dt is None:
                raise FactorRuleValidationError(
                    f"decision_time is required when evaluating point-in-time timestamped feature input '{input_name}'"
                )
            avail_dt = _timestamp_utc(ts_raw, is_decision_time=False)
            if avail_dt + lag_delta <= decision_dt:
                visible_values.append(float(raw_val))
                session_days.append(avail_dt.astimezone(_TAIPEI_TZ).date())
            continue

        raise FactorRuleValidationError(
            f"feature input '{input_name}[{idx}]' must be a finite number or point-in-time observation mapping"
        )

    if session_reset and session_days and session_days[-1] is not None:
        last_day = session_days[-1]
        return tuple(v for v, d in zip(visible_values, session_days) if d == last_day)
    return tuple(visible_values)


def _lookup_raw_feature(
    features: Mapping[str, Any],
    *,
    name: str,
    dataset: str,
    field: str,
) -> Any | None:
    """Bare bar fields belong only to the symbol's daily price datasets."""
    daily = dataset in _DAILY_PRICE_VOLUME_DATASETS
    alias = features.get(name)
    if not daily and alias is not None:
        # Feeds supply aliases such as rev_yoy, but a bar or catalogue field
        # from another dataset cannot establish that binding.
        if (
            name in {"TradeValue", "trade_value", "TradeVolume", "trade_volume"}
            or _FIELD_OWNER.get(name, dataset) != dataset
        ):
            alias = None
    # Preserve explicit price overrides, including dated minute replay aliases.
    if dataset in PRICE_VOLUME_DATASETS and alias is not None:
        return alias
    for key in (f"{dataset}.{field}", f"{dataset}:{field}"):
        if features.get(key) is not None:
            return features[key]
    ds_entry = features.get(dataset)
    if isinstance(ds_entry, Mapping) and ds_entry.get(field) is not None:
        return ds_entry[field]
    # AlphaTemplate binds the symbol's aligned daily columns by their exact
    # names. This panel label does not register a new governed dataset.
    if daily or (dataset == "TWSE_Normalized" and name == field and field in BUILT_IN_PRICE_VOLUME_FIELDS):
        return features.get(field)
    return alias


def _derive_vwap_series(
    features: Mapping[str, Any],
    close_series: tuple[float, ...],
    *,
    decision_time: str | datetime | date | None,
) -> tuple[float, ...]:
    """Derive ``vwap`` from ``TradeValue / TradeVolume``, ``(high + low + close) / 3``, or ``close``."""
    trade_val_raw = features.get("TradeValue", features.get("trade_value"))
    trade_vol_raw = features.get("TradeVolume", features.get("trade_volume", features.get("volume")))
    if trade_val_raw is not None and trade_vol_raw is not None:
        val_series = _filter_point_in_time_series(
            trade_val_raw,
            input_name="TradeValue",
            availability_lag_days=0,
            decision_time=decision_time,
        )
        vol_series = _filter_point_in_time_series(
            trade_vol_raw,
            input_name="TradeVolume",
            availability_lag_days=0,
            decision_time=decision_time,
        )
        n = min(len(val_series), len(vol_series))
        if n > 0:
            fallback_closes = close_series[-n:] if len(close_series) >= n else (0.0,) * n
            return tuple(
                (val_series[-n + i] / vol_series[-n + i])
                if abs(vol_series[-n + i]) > _EPSILON
                else fallback_closes[i]
                for i in range(n)
            )

    high_raw = features.get("high")
    low_raw = features.get("low")
    if high_raw is not None and low_raw is not None and len(close_series) > 0:
        high_s = _filter_point_in_time_series(
            high_raw,
            input_name="high",
            availability_lag_days=0,
            decision_time=decision_time,
        )
        low_s = _filter_point_in_time_series(
            low_raw,
            input_name="low",
            availability_lag_days=0,
            decision_time=decision_time,
        )
        n = min(len(high_s), len(low_s), len(close_series))
        if n > 0:
            return tuple(
                (high_s[-n + i] + low_s[-n + i] + close_series[-n + i]) / 3.0
                for i in range(n)
            )

    return close_series


def _latest_visible_versions(
    raw_series: Any,
    *,
    availability_lag_days: int,
    decision_time: str | datetime | date | None,
    lag_unit: str = "days",
) -> Any:
    """Governed read for catalogued non-price features.

    Keeps exactly the latest *visible* version per (entity, event_time) so a late
    revision replaces, rather than adds, a daily observation and replayed rows collapse.
    Catalogue lag and any row-level ``availability_lag_days`` are applied; ordering is
    by event time. Series without timestamped mapping rows pass through unchanged.
    """
    if (
        not isinstance(raw_series, Sequence)
        or isinstance(raw_series, (str, bytes))
        or decision_time is None
        or not all(
            isinstance(o, Mapping) and o.get("event_time") and o.get("available_time")
            for o in raw_series
        )
    ):
        return raw_series
    decision_dt = _parse_timestamp_utc(decision_time, is_decision_time=True)
    latest: dict[tuple[Any, datetime], tuple[tuple[datetime, str], Mapping[str, Any]]] = {}
    for obs in raw_series:
        event_dt = _timestamp_utc(obs["event_time"])
        avail_dt = _timestamp_utc(obs["available_time"])
        row_lag = obs.get("availability_lag_days")
        lag = max(
            int(availability_lag_days),
            row_lag if isinstance(row_lag, int) and not isinstance(row_lag, bool) else 0,
        )
        lag_delta = timedelta(minutes=lag) if lag_unit == "minutes" else timedelta(days=lag)
        if avail_dt > decision_dt or event_dt + lag_delta > decision_dt:
            continue
        key = (obs.get("entity"), event_dt)
        rank = (avail_dt, str(obs.get("ingest_time") or ""))
        if key not in latest or rank >= latest[key][0]:
            latest[key] = (rank, obs)
    ordered = sorted(latest.items(), key=lambda kv: (kv[0][1], str(kv[0][0] or "")))
    return [entry[1][1] for entry in ordered]


def resolve_point_in_time_inputs(
    strategy_logic: Mapping[str, Any],
    closes: Sequence[float] | None,
    *,
    features: Mapping[str, Any] | None = None,
    decision_time: str | datetime | date | None = None,
    bar_frequency: str | None = None,
) -> dict[str, tuple[float, ...]]:
    """Resolve and point-in-time filter all inputs required by ``strategy_logic``."""
    declared_freq = declared_intraday_frequency(
        {"bar_frequency": bar_frequency} if bar_frequency is not None else None
    )
    feature_map: Mapping[str, Any] = features if isinstance(features, Mapping) else {}

    close_series: tuple[float, ...] = ()
    if closes is not None and len(closes) > 0:
        close_series = _filter_point_in_time_series(
            closes,
            input_name="close",
            availability_lag_days=0,
            decision_time=decision_time,
        )
    elif "close" in feature_map and feature_map["close"] is not None:
        close_series = _filter_point_in_time_series(
            feature_map["close"],
            input_name="close",
            availability_lag_days=0,
            decision_time=decision_time,
        )

    env: dict[str, tuple[float, ...]] = {}
    minute_datasets = {
        i.get("dataset")
        for i in strategy_logic.get("inputs", ())
        if isinstance(i, Mapping) and i.get("dataset") in INTRADAY_PRICE_VOLUME_DATASETS
    }
    if bar_frequency == _DAILY_BAR_FREQUENCY and minute_datasets:
        raise FactorRuleValidationError(
            f"bar_frequency {_DAILY_BAR_FREQUENCY!r} contradicts declared minute input dataset(s) "
            f"{sorted(minute_datasets)}"
        )
    if declared_freq is not None and minute_datasets != {INTRADAY_FREQUENCY_DATASETS[declared_freq]}:
        raise FactorRuleValidationError(
            f"bar_frequency {declared_freq!r} requires declared inputs from "
            f"{INTRADAY_FREQUENCY_DATASETS[declared_freq]!r} only; daily/generic closes are not allowed"
        )
    minute_bound = declared_freq is not None or bool(minute_datasets)
    if minute_bound:
        daily_price_inputs = sorted(
            str(i.get("name"))
            for i in strategy_logic.get("inputs", ())
            if isinstance(i, Mapping)
            and i.get("dataset") in PRICE_VOLUME_DATASETS
            and i.get("dataset") not in INTRADAY_PRICE_VOLUME_DATASETS
        )
        if daily_price_inputs:
            raise FactorRuleValidationError(
                f"minute strategy must not read daily/generic price input(s): {daily_price_inputs}"
            )
        # Never expose generic/raw closes or synthesized vwap to a minute strategy.
        close_series = ()
    if close_series:
        env["close"] = close_series

    # Populate built-in price-volume fields if available in features
    for pv_field in () if minute_bound else BUILT_IN_PRICE_VOLUME_FIELDS:
        if pv_field == "close":
            continue
        raw_pv = feature_map.get(pv_field)
        if raw_pv is not None:
            env[pv_field] = _filter_point_in_time_series(
                raw_pv,
                input_name=pv_field,
                availability_lag_days=0,
                decision_time=decision_time,
            )
        elif pv_field == "vwap" and close_series:
            env["vwap"] = _derive_vwap_series(
                feature_map, close_series, decision_time=decision_time
            )

    # A declared alias may shadow the built-in in env, but cannot supply a
    # later daily input's derived VWAP.
    daily_vwap = env.get("vwap")
    for item in strategy_logic.get("inputs", ()):
        if not isinstance(item, Mapping):
            continue
        name = str(item["name"])
        dataset = str(item["dataset"])
        field = str(item["field"])
        lag_days = int(item.get("availability_lag_days", 0))
        lag_unit = "days"
        session_reset = False
        cat_def = get_feature_definition(dataset, field)
        if cat_def is not None and cat_def.availability_lag_unit == "minutes":
            # Minute features lag in minutes beyond bar close; windows reset per session.
            lag_unit = "minutes"
            lag_days = max(int(item.get("availability_lag_minutes", 0)), int(cat_def.min_availability_lag or 0))
            session_reset = not cat_def.cross_session
        elif cat_def is not None:
            lag_days = max(lag_days, cat_def.min_availability_lag_days)

        if dataset in INTRADAY_PRICE_VOLUME_DATASETS:
            _require_aware_decision_time(decision_time)
            raw_series = _require_minute_observations(
                feature_map, name=name, dataset=dataset, field=field
            )
        else:
            raw_series = _lookup_raw_feature(feature_map, name=name, dataset=dataset, field=field)
        if raw_series is None and dataset in _DAILY_PRICE_VOLUME_DATASETS:
            if field == "close" and close_series:
                env[name] = close_series
                continue
            if field == "vwap" and daily_vwap is not None:
                env[name] = daily_vwap
                continue
        if raw_series is None:
            raise FactorRuleValidationError(f"needs_data:{dataset}.{field}: missing required feature input '{name}'")

        if dataset not in PRICE_VOLUME_DATASETS:
            raw_series = _latest_visible_versions(
                raw_series,
                availability_lag_days=lag_days,
                decision_time=decision_time,
                lag_unit=lag_unit,
            )
        filtered = _filter_point_in_time_series(
            raw_series,
            input_name=name,
            availability_lag_days=lag_days,
            decision_time=decision_time,
            lag_unit=lag_unit,
            session_reset=session_reset,
        )
        if len(filtered) == 0:
            raise FactorRuleValidationError(
                f"feature input '{name}' ({dataset}.{field}) has no visible observations at decision_time={decision_time!r}"
            )
        env[name] = filtered

    return env


def required_history_bars(
    strategy_logic: Mapping[str, Any],
    parameters: Mapping[str, Any],
) -> int:
    """Return the minimum number of point-in-time observations required to evaluate ``strategy_logic``."""

    def _node_bars(node: Mapping[str, Any] | None, signal_bars: int) -> int:
        if node is None:
            return 1
        if "const_param" in node or "const" in node:
            return 1
        if "ref" in node:
            return signal_bars if node["ref"] == "signal" else 1
        op = str(node["op"])
        args = list(node["args"])
        if op in {"lag", "delta", "pct_change"}:
            base = _node_bars(args[0], signal_bars)
            k = int(_resolve_scalar_param(args[1], parameters))
            return base + max(0, k)
        if op in _WINDOW_ARG1_OPERATORS:
            base = _node_bars(args[0], signal_bars)
            d = int(_resolve_scalar_param(args[1], parameters))
            return base + max(1, d) - 1
        if op in _WINDOW_ARG2_OPERATORS:
            b0 = _node_bars(args[0], signal_bars)
            b1 = _node_bars(args[1], signal_bars)
            d = int(_resolve_scalar_param(args[2], parameters))
            return max(b0, b1) + max(1, d) - 1
        return max(_node_bars(arg, signal_bars) for arg in args)

    sig_bars = _node_bars(strategy_logic.get("signal"), 1)
    entry = strategy_logic.get("entry") or {}
    exit_block = strategy_logic.get("exit") or {}
    return max(
        sig_bars,
        _node_bars(entry.get("long_when"), sig_bars),
        _node_bars(entry.get("short_when"), sig_bars),
        _node_bars(exit_block.get("flat_when"), sig_bars),
        _node_bars(strategy_logic.get("strength"), sig_bars),
    )


def _resolve_scalar_param(node: Mapping[str, Any], parameters: Mapping[str, Any]) -> float:
    if "const_param" in node:
        key = str(node["const_param"])
        if key not in parameters or not _is_number(parameters[key]):
            raise FactorRuleValidationError(
                f"parameter '{key}' is missing or non-numeric in parameters"
            )
        return float(parameters[key])
    if "const" in node and _is_number(node["const"]):
        return float(node["const"])
    raise FactorRuleValidationError(
        f"expected const_param node for scalar parameter, got {node!r}"
    )


_REASON_PRIORITY: Mapping[str, int] = {
    VALIDITY_REASON_INSUFFICIENT_HISTORY: 0,
    VALIDITY_REASON_NOT_YET_AVAILABLE: 1,
    VALIDITY_REASON_MISSING_INPUT: 2,
    VALIDITY_REASON_ZERO_DENOMINATOR: 3,
    VALIDITY_REASON_ZERO_VARIANCE: 3,
    VALIDITY_REASON_NON_FINITE: 3,
}


def _combine_validity_reasons(reasons: Sequence[str | None]) -> str | None:
    """Resolve simultaneous invalid inputs deterministically (SD_FREEZE_DATA_FACTOR.md §4.3).

    Precedence: structural ``insufficient_history`` first; then ``not_yet_available``,
    ``missing_input``, and other child reasons in canonical AST argument order.
    """
    best: str | None = None
    best_prio = 99
    for reason in reasons:
        if reason is None:
            continue
        prio = _REASON_PRIORITY.get(reason, 3)
        if prio < best_prio:
            best = reason
            best_prio = prio
            if best_prio == 0:
                break
    return best


def _align_two_series_with_reasons(
    a: list[float],
    ar: list[str | None],
    b: list[float],
    br: list[str | None],
    *,
    is_a_scalar: bool,
    is_b_scalar: bool,
    semantics_version: str,
) -> tuple[list[float], list[str | None], list[float], list[str | None]]:
    if is_a_scalar and is_b_scalar:
        return [a[-1]], [ar[-1]], [b[-1]], [br[-1]]
    if is_a_scalar:
        return [a[-1]] * len(b), [ar[-1]] * len(b), b, br
    if is_b_scalar:
        return a, ar, [b[-1]] * len(a), [br[-1]] * len(a)
    if semantics_version == EVALUATOR_SEMANTICS_V2 and len(a) != len(b):
        raise FactorRuleValidationError(
            f"v2 series operands must share the same aligned axis length ({len(a)} != {len(b)})",
            code="INVALID_TIME_AXIS",
        )
    n = min(len(a), len(b))
    if n == 0:
        return [], [], [], []
    return a[-n:], ar[-n:], b[-n:], br[-n:]


def _window_mean_std(w: Sequence[float]) -> tuple[float, float]:
    d = len(w)
    mean = sum(w) / d
    var = sum((v - mean) ** 2 for v in w) / d
    return mean, math.sqrt(max(0.0, var))


def _window_ols(
    w: Sequence[float],
    *,
    semantics_version: str = EVALUATOR_SEMANTICS_V1,
) -> tuple[float, float, float]:
    """Return ``(slope, rsquare, latest_residual)`` of ``w`` regressed on ``t = 0 .. d - 1``.

    Under ``factor_rule_eval.v2``, constant-series ``ts_rsquare`` (``y_var <= _EPSILON``)
    emits ``math.nan`` (mapped to null/``zero_variance``) while finite ``ts_slope`` and
    ``ts_resi`` preserve legitimate zero when time variance is nonzero. Under explicitly
    pinned ``factor_rule_eval.v1``, legacy ``0.0`` behavior is retained.
    """
    d = len(w)
    if d < 2:
        if semantics_version == EVALUATOR_SEMANTICS_V2:
            return math.nan, math.nan, math.nan
        return 0.0, 0.0, 0.0
    t_mean = (d - 1) / 2.0
    t_var = (d * d - 1) / 12.0
    y_mean = sum(w) / d
    cov_ty = sum((i - t_mean) * (w[i] - y_mean) for i in range(d)) / d
    y_var = sum((v - y_mean) ** 2 for v in w) / d
    if t_var <= _EPSILON:
        if semantics_version == EVALUATOR_SEMANTICS_V2:
            return math.nan, math.nan, math.nan
        return 0.0, 0.0, 0.0
    slope = cov_ty / t_var
    intercept = y_mean - slope * t_mean
    fitted_last = intercept + slope * (d - 1)
    resi = w[-1] - fitted_last
    if y_var <= _EPSILON:
        rsquare = math.nan if semantics_version == EVALUATOR_SEMANTICS_V2 else 0.0
    else:
        rsquare = min(1.0, max(0.0, (cov_ty * cov_ty) / (t_var * y_var)))
    return slope, rsquare, resi


def _eval_node_series_with_reasons(
    node: Mapping[str, Any],
    env: Mapping[str, tuple[float, ...]],
    parameters: Mapping[str, Any],
    *,
    semantics_version: str = EVALUATOR_SEMANTICS_V1,
    reason_env: Mapping[str, tuple[str | None, ...]] | None = None,
    axis_len: int | None = None,
) -> tuple[list[float], list[str | None], bool]:
    """Single canonical AST evaluator returning ``(values, validity_reasons, is_scalar)``.

    Both ``factor_rule_eval.v1`` (explicitly pinned legacy scalar compatibility) and
    ``factor_rule_eval.v2`` (governed series/chart semantics with per-point
    ``validity_reason`` and no fake zeros on undefined arithmetic) execute through
    this single AST evaluator.
    """
    semantics_version = validate_evaluator_semantics_version(semantics_version)
    is_v2 = semantics_version == EVALUATOR_SEMANTICS_V2

    if "const_param" in node or "const" in node:
        return [_resolve_scalar_param(node, parameters)], [None], True

    if "ref" in node:
        ref_name = str(node["ref"])
        if ref_name not in env:
            raise FactorRuleValidationError(f"missing series for input reference '{ref_name}'")
        series = list(env[ref_name])
        if not series:
            raise FactorRuleValidationError(f"input reference '{ref_name}' has empty series")
        if reason_env is not None and ref_name in reason_env:
            reasons = list(reason_env[ref_name])
            if len(reasons) != len(series):
                raise FactorRuleValidationError(
                    f"input reference '{ref_name}' values/reasons length mismatch",
                    code="INVALID_TIME_AXIS",
                )
        else:
            reasons = [
                None if math.isfinite(v) else VALIDITY_REASON_MISSING_INPUT
                for v in series
            ]
        return series, reasons, False

    op = str(node.get("op", ""))
    if op in CROSS_SECTIONAL_OPERATORS:
        raise FactorRuleValidationError(
            f"cross-sectional operator '{op}' is not allowed in per-symbol factor_rule_v1 evaluation"
        )
    if op not in TIME_SERIES_OPERATORS:
        raise FactorRuleValidationError(f"unknown factor operator '{op}'")

    args = list(node.get("args", ()))
    expected_arity = OPERATOR_ARITY[op]
    if len(args) != expected_arity:
        raise FactorRuleValidationError(
            f"operator '{op}' requires {expected_arity} argument(s), got {len(args)}"
        )

    # Unary elementwise operators
    if op in {"abs", "sign", "clip01", "log", "not"}:
        s0, r0, sc0 = _eval_node_series_with_reasons(
            args[0],
            env,
            parameters,
            semantics_version=semantics_version,
            reason_env=reason_env,
            axis_len=axis_len,
        )
        out: list[float] = []
        out_r: list[str | None] = []
        for v, rv in zip(s0, r0):
            if rv is not None:
                out.append(math.nan)
                out_r.append(rv)
            elif not math.isfinite(v):
                out.append(math.nan)
                out_r.append(VALIDITY_REASON_NON_FINITE)
            elif op == "abs":
                out.append(abs(v))
                out_r.append(None)
            elif op == "sign":
                out.append(1.0 if v > 0.0 else (-1.0 if v < 0.0 else 0.0))
                out_r.append(None)
            elif op == "clip01":
                out.append(min(1.0, max(0.0, v)))
                out_r.append(None)
            elif op == "log":
                if v > _EPSILON:
                    val = math.log(v)
                    if math.isfinite(val):
                        out.append(val)
                        out_r.append(None)
                    else:
                        out.append(math.nan)
                        out_r.append(VALIDITY_REASON_NON_FINITE)
                else:
                    out.append(math.nan)
                    out_r.append(VALIDITY_REASON_NON_FINITE)
            elif op == "not":
                out.append(0.0 if v > 0.0 else 1.0)
                out_r.append(None)
        return out, out_r, sc0

    # Binary elementwise operators
    if op in {
        "add",
        "sub",
        "mul",
        "div",
        "ratio",
        "signed_power",
        "max2",
        "min2",
        "gt",
        "lt",
        "and",
        "or",
    }:
        s0, r0, sc0 = _eval_node_series_with_reasons(
            args[0],
            env,
            parameters,
            semantics_version=semantics_version,
            reason_env=reason_env,
            axis_len=axis_len,
        )
        s1, r1, sc1 = _eval_node_series_with_reasons(
            args[1],
            env,
            parameters,
            semantics_version=semantics_version,
            reason_env=reason_env,
            axis_len=axis_len,
        )
        a0, ar0, a1, ar1 = _align_two_series_with_reasons(
            s0,
            r0,
            s1,
            r1,
            is_a_scalar=sc0,
            is_b_scalar=sc1,
            semantics_version=semantics_version,
        )
        out = []
        out_r = []
        for x, rx, y, ry in zip(a0, ar0, a1, ar1):
            if rx is not None or ry is not None:
                out.append(math.nan)
                out_r.append(_combine_validity_reasons((rx, ry)))
                continue
            if not (math.isfinite(x) and math.isfinite(y)):
                out.append(math.nan)
                out_r.append(VALIDITY_REASON_NON_FINITE)
                continue
            if op == "add":
                val = x + y
            elif op == "sub":
                val = x - y
            elif op == "mul":
                val = x * y
            elif op in {"div", "ratio"}:
                if abs(y) <= _EPSILON:
                    if is_v2:
                        out.append(math.nan)
                        out_r.append(VALIDITY_REASON_ZERO_DENOMINATOR)
                    else:
                        out.append(0.0)
                        out_r.append(None)
                    continue
                val = x / y
            elif op == "signed_power":
                if abs(x) <= _EPSILON:
                    if is_v2 and y < 0.0:
                        out.append(math.nan)
                        out_r.append(VALIDITY_REASON_ZERO_DENOMINATOR)
                    else:
                        out.append(0.0)
                        out_r.append(None)
                    continue
                try:
                    val = math.copysign(abs(x) ** y, x)
                except (OverflowError, ValueError):
                    out.append(math.nan)
                    out_r.append(VALIDITY_REASON_NON_FINITE)
                    continue
            elif op == "max2":
                val = max(x, y)
            elif op == "min2":
                val = min(x, y)
            elif op == "gt":
                val = 1.0 if x > y else 0.0
            elif op == "lt":
                val = 1.0 if x < y else 0.0
            elif op == "and":
                val = 1.0 if (x > 0.0 and y > 0.0) else 0.0
            elif op == "or":
                val = 1.0 if (x > 0.0 or y > 0.0) else 0.0
            else:  # pragma: no cover - defensive
                raise FactorRuleValidationError(f"unhandled operator '{op}'")

            if math.isfinite(val):
                out.append(val)
                out_r.append(None)
            else:
                out.append(math.nan)
                out_r.append(VALIDITY_REASON_NON_FINITE)
        return out, out_r, (sc0 and sc1)

    # Lag / difference / percent-change operators
    if op in {"lag", "delta", "pct_change"}:
        s0, r0, sc0 = _eval_node_series_with_reasons(
            args[0],
            env,
            parameters,
            semantics_version=semantics_version,
            reason_env=reason_env,
            axis_len=axis_len,
        )
        if is_v2 and sc0 and axis_len is not None and len(s0) == 1:
            s0 = s0 * axis_len
            r0 = r0 * axis_len
        k_val = _resolve_scalar_param(args[1], parameters)
        if not _is_int(k_val):
            raise FactorRuleValidationError(f"operator '{op}' lag k must be an integer")
        k = int(k_val)
        min_k = 0 if op == "lag" else 1
        if k < min_k or k > MAX_FACTOR_WINDOW_BARS:
            raise FactorRuleValidationError(
                f"operator '{op}' lag k must be in [{min_k}, {MAX_FACTOR_WINDOW_BARS}], got {k}"
            )
        n = len(s0)
        out = [math.nan] * n
        out_r: list[str | None] = [VALIDITY_REASON_INSUFFICIENT_HISTORY] * n
        for t in range(k, n):
            cur = s0[t]
            r_cur = r0[t]
            prev = s0[t - k]
            r_prev = r0[t - k]
            if op == "lag":
                if is_v2:
                    if r_prev is not None:
                        out_r[t] = r_prev
                    elif not math.isfinite(prev):
                        out_r[t] = VALIDITY_REASON_NON_FINITE
                    else:
                        out[t] = prev
                        out_r[t] = None
                else:
                    if not (math.isfinite(cur) and math.isfinite(prev)):
                        out_r[t] = _combine_validity_reasons((r_prev, r_cur)) or VALIDITY_REASON_NON_FINITE
                    else:
                        out[t] = prev
                        out_r[t] = None
                continue

            if r_prev is not None or r_cur is not None:
                out_r[t] = _combine_validity_reasons((r_prev, r_cur))
                continue
            if not (math.isfinite(cur) and math.isfinite(prev)):
                out_r[t] = VALIDITY_REASON_NON_FINITE
                continue
            if op == "delta":
                val = cur - prev
                if math.isfinite(val):
                    out[t] = val
                    out_r[t] = None
                else:
                    out_r[t] = VALIDITY_REASON_NON_FINITE
            elif op == "pct_change":
                if abs(prev) <= _EPSILON:
                    if is_v2:
                        out_r[t] = VALIDITY_REASON_ZERO_DENOMINATOR
                    else:
                        out[t] = 0.0
                        out_r[t] = None
                else:
                    val = (cur - prev) / prev
                    if math.isfinite(val):
                        out[t] = val
                        out_r[t] = None
                    else:
                        out_r[t] = VALIDITY_REASON_NON_FINITE
        return out, out_r, False

    # Single-series rolling window operators
    if op in {
        "ts_mean",
        "ts_std",
        "ts_zscore",
        "ts_rank",
        "ts_min",
        "ts_max",
        "ts_sum",
        "ts_slope",
        "ts_rsquare",
        "ts_resi",
        "ts_quantile",
        "ts_argmax",
        "ts_argmin",
        "ts_decay_linear",
    }:
        s0, r0, sc0 = _eval_node_series_with_reasons(
            args[0],
            env,
            parameters,
            semantics_version=semantics_version,
            reason_env=reason_env,
            axis_len=axis_len,
        )
        if is_v2 and sc0 and axis_len is not None and len(s0) == 1:
            s0 = s0 * axis_len
            r0 = r0 * axis_len
        d_val = _resolve_scalar_param(args[1], parameters)
        if not _is_int(d_val):
            raise FactorRuleValidationError(f"operator '{op}' window d must be an integer")
        d = int(d_val)
        min_d = 2 if op in _MIN_WINDOW_2_OPERATORS else 1
        if d < min_d or d > MAX_FACTOR_WINDOW_BARS:
            raise FactorRuleValidationError(
                f"operator '{op}' window d must be in [{min_d}, {MAX_FACTOR_WINDOW_BARS}], got {d}"
            )
        q_param = 0.5
        if op == "ts_quantile":
            q_param = _resolve_scalar_param(args[2], parameters)
            if q_param < 0.0 or q_param > 1.0:
                raise FactorRuleValidationError(
                    f"operator 'ts_quantile' q must be in [0.0, 1.0], got {q_param}"
                )

        n = len(s0)
        out = [math.nan] * n
        out_r = [VALIDITY_REASON_INSUFFICIENT_HISTORY] * n
        denom_decay = d * (d + 1) / 2.0
        for t in range(d - 1, n):
            w = s0[t - d + 1 : t + 1]
            wr = r0[t - d + 1 : t + 1]
            win_reason = _combine_validity_reasons(wr)
            if win_reason is not None:
                out_r[t] = win_reason
                continue
            if not all(math.isfinite(v) for v in w):
                out_r[t] = VALIDITY_REASON_NON_FINITE
                continue

            if op == "ts_mean":
                val = sum(w) / d
            elif op == "ts_std":
                _, val = _window_mean_std(w)
            elif op == "ts_zscore":
                mean, std = _window_mean_std(w)
                if std <= _EPSILON:
                    if is_v2:
                        out_r[t] = VALIDITY_REASON_ZERO_VARIANCE
                    else:
                        out[t] = 0.0
                        out_r[t] = None
                    continue
                val = (w[-1] - mean) / std
            elif op == "ts_rank":
                if d == 1:
                    val = 0.5
                else:
                    last = w[-1]
                    less = sum(1 for v in w[:-1] if v < last)
                    equal = sum(1 for v in w[:-1] if v == last)
                    val = (less + 0.5 * equal) / (d - 1)
            elif op == "ts_min":
                val = min(w)
            elif op == "ts_max":
                val = max(w)
            elif op == "ts_sum":
                val = sum(w)
            elif op in {"ts_slope", "ts_rsquare", "ts_resi"}:
                slope, rsq, resi = _window_ols(w, semantics_version=semantics_version)
                if op == "ts_slope":
                    val = slope
                elif op == "ts_rsquare":
                    if not math.isfinite(rsq):
                        out_r[t] = VALIDITY_REASON_ZERO_VARIANCE
                        continue
                    val = rsq
                else:
                    val = resi
            elif op == "ts_quantile":
                sw = sorted(w)
                if d == 1:
                    val = sw[0]
                else:
                    pos = q_param * (d - 1)
                    lo = int(math.floor(pos))
                    hi = int(math.ceil(pos))
                    frac = pos - lo
                    val = sw[lo] + frac * (sw[hi] - sw[lo])
            elif op == "ts_argmax":
                best_idx = 0
                best_val = w[0]
                for i in range(1, d):
                    if w[i] >= best_val:
                        best_val = w[i]
                        best_idx = i
                val = float(best_idx)
            elif op == "ts_argmin":
                best_idx = 0
                best_val = w[0]
                for i in range(1, d):
                    if w[i] <= best_val:
                        best_val = w[i]
                        best_idx = i
                val = float(best_idx)
            elif op == "ts_decay_linear":
                val = sum((i + 1) * w[i] for i in range(d)) / denom_decay
            else:  # pragma: no cover - defensive
                raise FactorRuleValidationError(f"unhandled operator '{op}'")

            if math.isfinite(val):
                out[t] = val
                out_r[t] = None
            else:
                out_r[t] = VALIDITY_REASON_NON_FINITE
        return out, out_r, False

    # Two-series rolling window operators (ts_corr, ts_cov)
    if op in {"ts_corr", "ts_cov"}:
        s0, r0, sc0 = _eval_node_series_with_reasons(
            args[0],
            env,
            parameters,
            semantics_version=semantics_version,
            reason_env=reason_env,
            axis_len=axis_len,
        )
        s1, r1, sc1 = _eval_node_series_with_reasons(
            args[1],
            env,
            parameters,
            semantics_version=semantics_version,
            reason_env=reason_env,
            axis_len=axis_len,
        )
        if is_v2 and sc0 and sc1 and axis_len is not None and len(s0) == 1:
            s0, r0 = s0 * axis_len, r0 * axis_len
            s1, r1 = s1 * axis_len, r1 * axis_len
            sc0 = sc1 = False
        d_val = _resolve_scalar_param(args[2], parameters)
        if not _is_int(d_val):
            raise FactorRuleValidationError(f"operator '{op}' window d must be an integer")
        d = int(d_val)
        min_d = 2 if op == "ts_corr" else 1
        if d < min_d or d > MAX_FACTOR_WINDOW_BARS:
            raise FactorRuleValidationError(
                f"operator '{op}' window d must be in [{min_d}, {MAX_FACTOR_WINDOW_BARS}], got {d}"
            )
        a0, ar0, a1, ar1 = _align_two_series_with_reasons(
            s0,
            r0,
            s1,
            r1,
            is_a_scalar=sc0,
            is_b_scalar=sc1,
            semantics_version=semantics_version,
        )
        n = len(a0)
        out = [math.nan] * n
        out_r = [VALIDITY_REASON_INSUFFICIENT_HISTORY] * n
        for t in range(d - 1, n):
            wx = a0[t - d + 1 : t + 1]
            wy = a1[t - d + 1 : t + 1]
            wxr = ar0[t - d + 1 : t + 1]
            wyr = ar1[t - d + 1 : t + 1]
            win_reason = _combine_validity_reasons((*wxr, *wyr))
            if win_reason is not None:
                out_r[t] = win_reason
                continue
            if not (all(math.isfinite(v) for v in wx) and all(math.isfinite(v) for v in wy)):
                out_r[t] = VALIDITY_REASON_NON_FINITE
                continue
            mx, stdx = _window_mean_std(wx)
            my, stdy = _window_mean_std(wy)
            cov = sum((wx[i] - mx) * (wy[i] - my) for i in range(d)) / d
            if op == "ts_cov":
                if math.isfinite(cov):
                    out[t] = cov
                    out_r[t] = None
                else:
                    out_r[t] = VALIDITY_REASON_NON_FINITE
            else:
                if stdx <= _EPSILON or stdy <= _EPSILON:
                    if is_v2:
                        out_r[t] = VALIDITY_REASON_ZERO_VARIANCE
                    else:
                        out[t] = 0.0
                        out_r[t] = None
                else:
                    corr = min(1.0, max(-1.0, cov / (stdx * stdy)))
                    if math.isfinite(corr):
                        out[t] = corr
                        out_r[t] = None
                    else:
                        out_r[t] = VALIDITY_REASON_NON_FINITE
        return out, out_r, False

    raise FactorRuleValidationError(f"unhandled operator '{op}'")


def _eval_node_series(
    node: Mapping[str, Any],
    env: Mapping[str, tuple[float, ...]],
    parameters: Mapping[str, Any],
    *,
    evaluator_semantics_version: str = EVALUATOR_SEMANTICS_V1,
) -> tuple[list[float], bool]:
    """Evaluate an AST node into ``(series, is_scalar_constant)``."""
    values, _, is_scalar = _eval_node_series_with_reasons(
        node,
        env,
        parameters,
        semantics_version=evaluator_semantics_version,
    )
    return values, is_scalar


_ELEMENTWISE_OPERATORS = frozenset({
    "abs", "sign", "clip01", "log", "not", "add", "sub", "mul", "div", "ratio",
    "signed_power", "max2", "min2", "gt", "lt", "and", "or",
})
_LAG_OPERATORS = frozenset({"lag", "delta", "pct_change"})
_ROLLING_OPERATORS = frozenset({
    "ts_mean", "ts_std", "ts_zscore", "ts_rank", "ts_min", "ts_max", "ts_sum", "ts_slope",
    "ts_rsquare", "ts_resi", "ts_quantile", "ts_argmax", "ts_argmin", "ts_decay_linear",
})


def trailing_bars_required(
    node: Mapping[str, Any],
    parameters: Mapping[str, Any],
    *,
    signal_bars: int | None = None,
) -> int | None:
    """Upper bound on the trailing bars that determine the latest value of ``node``.

    Every supported operator reads a bounded trailing window (elementwise, lag k, window d),
    so the final value of the expression over the last N bars equals its value over the
    whole history whenever N is at least this bound. ``None`` means no bound is known
    (unknown operator, non-integer window, a ``signal`` ref without ``signal_bars``).
    """
    def _required_bars(n: Any) -> int | None:
        if not isinstance(n, Mapping):
            return None
        if "const_param" in n or "const" in n:
            return 1
        if "ref" in n:
            if str(n["ref"]) == "signal":
                return signal_bars
            return 1
        op = str(n.get("op", ""))
        args = list(n.get("args", ()))
        if op not in TIME_SERIES_OPERATORS or len(args) != OPERATOR_ARITY.get(op, -1):
            return None
        if op in _ELEMENTWISE_OPERATORS:
            parts = [_required_bars(a) for a in args]
            return None if any(p is None for p in parts) else max(parts)
        if op in _LAG_OPERATORS or op in _ROLLING_OPERATORS or op in {"ts_corr", "ts_cov"}:
            window_arg = args[2] if op in {"ts_corr", "ts_cov"} else args[1]
            if not isinstance(window_arg, Mapping) or "const_param" not in window_arg:
                return None
            try:
                value = _resolve_scalar_param(window_arg, parameters)
            except FactorRuleValidationError:
                return None
            if not _is_int(value):
                return None
            size = int(value)
            series_args = args[:2] if op in {"ts_corr", "ts_cov"} else args[:1]
            parts = [_required_bars(a) for a in series_args]
            if any(p is None for p in parts):
                return None
            return max(parts) + (size if op in _LAG_OPERATORS else size - 1)
        return None

    return _required_bars(node)


def rolling_cost(node: Mapping[str, Any], parameters: Mapping[str, Any], n_bars: int) -> int:
    """Upper-bound CPU cost of evaluating ``node`` over ``n_bars``: the sum across the whole
    AST of ``n_bars * window`` for rolling/correlation operators and ``n_bars`` otherwise."""
    def _cost(n: Any) -> int:
        if not isinstance(n, Mapping):
            return 0
        op = str(n.get("op", ""))
        args = list(n.get("args", ()))
        own = n_bars
        if op in _ROLLING_OPERATORS or op in {"ts_corr", "ts_cov"}:
            window_arg = args[2] if op in {"ts_corr", "ts_cov"} and len(args) > 2 else (
                args[1] if len(args) > 1 else None
            )
            try:
                own = n_bars * max(int(_resolve_scalar_param(window_arg, parameters)), 1)
            except (FactorRuleValidationError, TypeError, ValueError):
                raise FactorRuleValidationError("rolling window is not a bounded integer")
        return own + sum(_cost(a) for a in args)

    return _cost(node)


_SERIES_LAG_UNITS: frozenset[str] = frozenset({"days", "minutes", "seconds"})
_SERIES_PROJECTIONS: frozenset[str] = frozenset({"exact_bar", "latest_as_of"})


@dataclass(frozen=True)
class InputPITPolicy:
    """Governed per-input PIT lag and projection policy for series evaluation."""

    lag_value: int = 0
    lag_unit: str = "days"
    dataset: str | None = None
    field: str | None = None
    projection: str = "exact_bar"
    cross_session: bool = True

    def __post_init__(self) -> None:
        if self.lag_unit not in _SERIES_LAG_UNITS:
            raise FactorRuleValidationError(
                f"invalid PIT lag_unit {self.lag_unit!r}; allowed: {sorted(_SERIES_LAG_UNITS)}",
                code="PIT_VIOLATION",
            )
        if isinstance(self.lag_value, bool) or not isinstance(self.lag_value, int) or self.lag_value < 0:
            raise FactorRuleValidationError(
                f"PIT lag_value must be a non-negative integer, got {self.lag_value!r}",
                code="PIT_VIOLATION",
            )
        if self.projection not in _SERIES_PROJECTIONS:
            raise FactorRuleValidationError(
                f"invalid PIT projection {self.projection!r}; allowed: {sorted(_SERIES_PROJECTIONS)}",
                code="PIT_VIOLATION",
            )
        if not isinstance(self.cross_session, bool):
            raise FactorRuleValidationError(
                "PIT cross_session must be a boolean",
                code="PIT_VIOLATION",
            )

    @property
    def lag_delta(self) -> timedelta:
        if self.lag_unit == "minutes":
            return timedelta(minutes=self.lag_value)
        if self.lag_unit == "seconds":
            return timedelta(seconds=self.lag_value)
        return timedelta(days=self.lag_value)


@dataclass(frozen=True)
class FactorSeriesPoint:
    """Single canonical-axis output point with explicit ``validity_reason``."""

    timestamp: str
    value: float | None
    validity_reason: str | None = None

    def __post_init__(self) -> None:
        if self.validity_reason not in VALIDITY_REASONS:
            raise FactorRuleValidationError(
                f"invalid validity_reason {self.validity_reason!r}",
                code="INVALID_RULE",
            )
        if self.value is None and self.validity_reason is None:
            raise FactorRuleValidationError(
                "null factor point must carry a non-null validity_reason",
                code="INVALID_RULE",
            )
        if self.value is not None and (not math.isfinite(self.value) or self.validity_reason is not None):
            raise FactorRuleValidationError(
                "finite factor point must carry validity_reason=None",
                code="INVALID_RULE",
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": self.timestamp,
            "value": self.value,
            "validity_reason": self.validity_reason,
        }


@dataclass(frozen=True)
class FactorSeriesEvaluation:
    """Structured canonical series result carrying semantics version, points, and warmup_count."""

    evaluator_semantics_version: str
    points: tuple[FactorSeriesPoint, ...]
    warmup_count: int
    pit_policy_version: str | None = None
    calendar_id: str | None = None
    calendar_version: str | None = None

    def to_point_tuples(self) -> list[tuple[str, float | None]]:
        return [(p.timestamp, p.value) for p in self.points]

    def to_point_dicts(self) -> list[dict[str, Any]]:
        return [p.to_dict() for p in self.points]


def compute_warmup_count(points: Sequence[FactorSeriesPoint]) -> int:
    """Count leading points classified strictly as ``insufficient_history``.

    Arithmetic nulls (e.g. ``zero_denominator``, ``zero_variance``, ``non_finite``),
    missing inputs (``missing_input``), and PIT-unavailable points (``not_yet_available``)
    are never counted as warm-up bars.
    """
    warmup = 0
    for point in points:
        if point.validity_reason != VALIDITY_REASON_INSUFFICIENT_HISTORY:
            break
        warmup += 1
    return warmup


def _normalize_series_value(value: Any, label: str) -> tuple[float, str | None]:
    """Normalize a nullable numeric series value without crashing on None or silent zero-fill."""
    if value is None:
        return math.nan, VALIDITY_REASON_MISSING_INPUT
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise FactorRuleValidationError(
            f"{label} must be a numeric value or null, got {type(value).__name__}",
            code="INVALID_REQUEST",
        )
    fval = float(value)
    if not math.isfinite(fval):
        return math.nan, VALIDITY_REASON_NON_FINITE
    return fval, None


def evaluate_factor_expression(
    node: Mapping[str, Any],
    env: Mapping[str, Sequence[float | None]],
    parameters: Mapping[str, Any],
    *,
    evaluator_semantics_version: str = EVALUATOR_SEMANTICS_V1,
) -> float:
    """Evaluate a single factor expression AST node and return its latest finite float value.

    Defaults to explicitly pinned ``factor_rule_eval.v1`` to preserve legacy scalar
    research/paper behavior. Pass ``evaluator_semantics_version=EVALUATOR_SEMANTICS_V2``
    to evaluate under governed v2 numeric semantics.
    """
    semantics_version = validate_evaluator_semantics_version(evaluator_semantics_version)
    parsed = parse_factor_expression(
        node, allow_cross_sectional=False, allow_literal_constants=False
    )
    tuple_env: dict[str, tuple[float, ...]] = {}
    reason_env: dict[str, tuple[str | None, ...]] = {}
    for k, seq in env.items():
        if type(seq) is FloatSeries:
            tuple_env[k] = seq
            reason_env[k] = (None,) * len(seq)
            continue
        if not isinstance(seq, Sequence) or isinstance(seq, (str, bytes)):
            raise FactorRuleValidationError(
                f"input '{k}' must be a sequence of numbers",
                code="INVALID_REQUEST",
            )
        vals: list[float] = []
        rs: list[str | None] = []
        for idx, item in enumerate(seq):
            fv, rr = _normalize_series_value(item, f"input '{k}[{idx}]'")
            vals.append(fv)
            rs.append(rr)
        tuple_env[k] = tuple(vals)
        reason_env[k] = tuple(rs)
    series, reasons, _ = _eval_node_series_with_reasons(
        parsed,
        tuple_env,
        parameters,
        semantics_version=semantics_version,
        reason_env=reason_env,
    )
    if not series or reasons[-1] is not None or not math.isfinite(series[-1]):
        reason_detail = reasons[-1] if reasons else "empty"
        raise FactorRuleValidationError(
            f"factor expression requires sufficient history to produce a finite value (reason={reason_detail})"
        )
    return float(series[-1])


def factor_rule_digest(
    expression: Mapping[str, Any], parameters: Mapping[str, Any] | None = None
) -> str:
    """sha256 over the canonical JSON of the AST plus its parameter values."""
    import hashlib
    import json

    canonical = json.dumps(
        {"expression": expression, "parameters": dict(parameters or {})},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def factor_execution_digest(
    expression: Mapping[str, Any],
    parameters: Mapping[str, Any] | None = None,
    *,
    evaluator_semantics_version: str = EVALUATOR_SEMANTICS_V2,
    dataset_version: str | None = None,
    calendar_id: str | None = None,
    calendar_version: str | None = None,
    pit_policy_version: str | None = None,
) -> str:
    """sha256 over canonical rule digest plus explicit evaluator semantics and PIT/axis pins.

    Same AST and dataset under ``factor_rule_eval.v1`` vs ``factor_rule_eval.v2`` always
    yield distinct execution identities while ``factor_rule_digest`` remains unchanged.
    """
    import hashlib
    import json

    semantics_version = validate_evaluator_semantics_version(evaluator_semantics_version)
    payload = {
        "rule_digest": factor_rule_digest(expression, parameters),
        "evaluator_semantics_version": semantics_version,
        "dataset_version": dataset_version,
        "calendar_id": calendar_id,
        "calendar_version": calendar_version,
        "pit_policy_version": pit_policy_version,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _parse_series_timestamp(value: Any, label: str, *, require_aware: bool) -> datetime:
    if require_aware:
        try:
            _require_aware_timestamp(value, label)
        except FactorRuleValidationError as exc:
            raise FactorRuleValidationError(str(exc), code="INVALID_TIME_AXIS") from exc
    try:
        return _timestamp_utc(value, is_decision_time=False)
    except FactorRuleValidationError as exc:
        raise FactorRuleValidationError(f"{label}: {exc}", code="INVALID_TIME_AXIS") from exc


def _resolve_input_pit_policy(
    input_name: str,
    raw_policy: InputPITPolicy | FeatureDefinition | Mapping[str, Any] | None,
    *,
    obs_dataset: str | None = None,
    obs_field: str | None = None,
    require_pit_metadata: bool = False,
) -> InputPITPolicy:
    if raw_policy is None:
        if obs_dataset and obs_field:
            cat_def = get_feature_definition(obs_dataset, obs_field)
            if cat_def is not None:
                return InputPITPolicy(
                    lag_value=int(cat_def.min_availability_lag or 0),
                    lag_unit=cat_def.availability_lag_unit,
                    dataset=cat_def.dataset,
                    field=cat_def.field,
                    projection="exact_bar",
                    cross_session=(
                        cat_def.cross_session
                        if cat_def.availability_lag_unit == "minutes"
                        else True
                    ),
                )
        if require_pit_metadata:
            raise FactorRuleValidationError(
                f"input '{input_name}' requires governed PIT lag metadata; guessed zero lag is forbidden",
                code="PIT_METADATA_REQUIRED",
            )
        return InputPITPolicy()

    if isinstance(raw_policy, FeatureDefinition):
        return InputPITPolicy(
            lag_value=int(raw_policy.min_availability_lag or 0),
            lag_unit=raw_policy.availability_lag_unit,
            dataset=raw_policy.dataset,
            field=raw_policy.field,
            projection="exact_bar",
            cross_session=(
                raw_policy.cross_session
                if raw_policy.availability_lag_unit == "minutes"
                else True
            ),
        )

    if isinstance(raw_policy, InputPITPolicy):
        policy = raw_policy
        explicit_lag = True
    elif isinstance(raw_policy, Mapping):
        dataset = raw_policy.get("dataset", obs_dataset)
        field = raw_policy.get("field", obs_field)
        projection = str(raw_policy.get("projection", "exact_bar"))
        has_lag_val = "lag_value" in raw_policy
        has_lag_days = "availability_lag_days" in raw_policy
        has_lag_mins = "availability_lag_minutes" in raw_policy
        has_lag_secs = "availability_lag_seconds" in raw_policy
        explicit_lag = has_lag_val or has_lag_days or has_lag_mins or has_lag_secs
        if has_lag_val:
            lag_value = raw_policy["lag_value"]
            lag_unit = str(raw_policy.get("lag_unit", "days"))
        elif has_lag_mins:
            lag_value = raw_policy["availability_lag_minutes"]
            lag_unit = "minutes"
        elif has_lag_secs:
            lag_value = raw_policy["availability_lag_seconds"]
            lag_unit = "seconds"
        elif has_lag_days:
            lag_value = raw_policy["availability_lag_days"]
            lag_unit = "days"
        else:
            cat_def = get_feature_definition(str(dataset), str(field)) if dataset and field else None
            if cat_def is not None:
                lag_value = int(cat_def.min_availability_lag or 0)
                lag_unit = cat_def.availability_lag_unit
            elif require_pit_metadata:
                raise FactorRuleValidationError(
                    f"input '{input_name}' lag policy must declare lag_value/lag_unit or a catalogued feature",
                    code="PIT_METADATA_REQUIRED",
                )
            else:
                lag_value = 0
                lag_unit = "days"
        cross_session = raw_policy.get("cross_session")
        if cross_session is None:
            cat_def = get_feature_definition(str(dataset), str(field)) if dataset and field else None
            cross_session = (
                cat_def.cross_session
                if cat_def is not None and cat_def.availability_lag_unit == "minutes"
                else True
            )
        policy = InputPITPolicy(
            lag_value=lag_value,
            lag_unit=lag_unit,
            dataset=str(dataset) if dataset is not None else None,
            field=str(field) if field is not None else None,
            projection=projection,
            cross_session=cross_session,
        )
    else:
        raise FactorRuleValidationError(
            f"input '{input_name}' lag policy must be InputPITPolicy, FeatureDefinition, or mapping",
            code="PIT_METADATA_REQUIRED",
        )

    dataset = policy.dataset or obs_dataset
    field = policy.field or obs_field
    if dataset and field:
        cat_def = get_feature_definition(dataset, field)
        if cat_def is not None:
            min_delta = (
                timedelta(minutes=int(cat_def.min_availability_lag or 0))
                if cat_def.availability_lag_unit == "minutes"
                else timedelta(days=int(cat_def.min_availability_lag or 0))
            )
            if explicit_lag and policy.lag_delta < min_delta:
                raise FactorRuleValidationError(
                    f"input '{input_name}' ({dataset}.{field}) lag {policy.lag_value} {policy.lag_unit} "
                    f"is below governed minimum {cat_def.min_availability_lag} {cat_def.availability_lag_unit}",
                    code="PIT_VIOLATION",
                )
    return policy


@dataclass(frozen=True)
class _PreparedObs:
    event_dt: datetime
    avail_dt: datetime
    effective_avail: datetime
    value: float
    value_reason: str | None


@dataclass(frozen=True)
class _PreparedInput:
    name: str
    policy: InputPITPolicy
    obs: tuple[_PreparedObs, ...]
    by_bar_index: Mapping[int, tuple[_PreparedObs, ...]]
    fast_values: tuple[float, ...] | None
    fast_reasons: tuple[str | None, ...] | None
    needs_per_bar_pit: bool


def _prepare_series_inputs(
    env: Mapping[str, Sequence[Any]],
    timestamps: Sequence[str],
    input_timestamps: Mapping[str, Sequence[str]] | None,
    *,
    referenced_inputs: set[str],
    available_at: Sequence[str | datetime] | Mapping[str, Sequence[str | datetime]] | None,
    input_lags: Mapping[str, InputPITPolicy | FeatureDefinition | Mapping[str, Any]] | None,
    cutoff_dt: datetime | None,
    require_pit_metadata: bool,
) -> tuple[list[datetime], dict[str, _PreparedInput]]:
    if require_pit_metadata and len(timestamps) == 0:
        raise FactorRuleValidationError(
            "master timestamps must be non-empty",
            code="INVALID_TIME_AXIS",
        )
    master = [
        _parse_series_timestamp(t, f"timestamps[{idx}]", require_aware=require_pit_metadata)
        for idx, t in enumerate(timestamps)
    ]
    if any(a >= b for a, b in zip(master, master[1:])):
        raise FactorRuleValidationError(
            "master timestamps must be strictly increasing (duplicate or unsorted timestamps rejected)",
            code="INVALID_TIME_AXIS",
        )
    bar_index = {t: i for i, t in enumerate(master)}
    n_bars = len(master)

    prepared: dict[str, _PreparedInput] = {}
    for name, seq in env.items():
        if not isinstance(seq, Sequence) or isinstance(seq, (str, bytes)):
            raise FactorRuleValidationError(
                f"input '{name}' must be a sequence of values or observation mappings",
                code="INVALID_REQUEST",
            )
        is_ref = name in referenced_inputs
        has_mapping = any(isinstance(item, Mapping) for item in seq)
        if has_mapping and not all(isinstance(item, Mapping) for item in seq):
            raise FactorRuleValidationError(
                f"input '{name}' cannot mix observation mappings and bare values",
                code="INVALID_REQUEST",
            )

        obs_dataset: str | None = None
        obs_field: str | None = None
        if has_mapping and len(seq) > 0:
            first_ds = seq[0].get("dataset")
            first_fld = seq[0].get("field")
            if isinstance(first_ds, str) and first_ds.strip():
                obs_dataset = first_ds.strip()
            if isinstance(first_fld, str) and first_fld.strip():
                obs_field = first_fld.strip()

        raw_policy = (input_lags or {}).get(name)
        policy = _resolve_input_pit_policy(
            name,
            raw_policy,
            obs_dataset=obs_dataset,
            obs_field=obs_field,
            require_pit_metadata=(require_pit_metadata and is_ref),
        )
        base_lag = policy.lag_delta

        obs_list: list[_PreparedObs] = []
        has_revisions = False
        has_delayed = False

        if has_mapping:
            prev_event: datetime | None = None
            prev_avail: datetime | None = None
            for idx, item in enumerate(seq):
                if "value" not in item:
                    raise FactorRuleValidationError(
                        f"input '{name}[{idx}]' observation mapping must contain 'value'",
                        code="INVALID_REQUEST",
                    )
                fval, val_reason = _normalize_series_value(
                    item["value"], f"input '{name}[{idx}].value'"
                )
                raw_event = item.get("event_time", item.get("timestamp"))
                if raw_event is None:
                    raise FactorRuleValidationError(
                        f"input '{name}[{idx}]' observation mapping requires 'event_time'",
                        code="INVALID_TIME_AXIS",
                    )
                event_dt = _parse_series_timestamp(
                    raw_event, f"input '{name}[{idx}].event_time'", require_aware=require_pit_metadata
                )
                raw_avail = item.get("available_time")
                raw_avail_alt = item.get("available_at")
                if raw_avail is not None and raw_avail_alt is not None:
                    a1 = _parse_series_timestamp(
                        raw_avail, f"input '{name}[{idx}].available_time'", require_aware=require_pit_metadata
                    )
                    a2 = _parse_series_timestamp(
                        raw_avail_alt, f"input '{name}[{idx}].available_at'", require_aware=require_pit_metadata
                    )
                    if a1 != a2:
                        raise FactorRuleValidationError(
                            f"input '{name}[{idx}]' conflicting available_time and available_at",
                            code="PIT_VIOLATION",
                        )
                    avail_dt = a1
                elif raw_avail is not None or raw_avail_alt is not None:
                    avail_dt = _parse_series_timestamp(
                        raw_avail if raw_avail is not None else raw_avail_alt,
                        f"input '{name}[{idx}].available_time'",
                        require_aware=require_pit_metadata,
                    )
                elif require_pit_metadata and is_ref:
                    raise FactorRuleValidationError(
                        f"input '{name}[{idx}]' requires explicit available_time metadata",
                        code="PIT_METADATA_REQUIRED",
                    )
                else:
                    avail_dt = event_dt

                if avail_dt < event_dt:
                    raise FactorRuleValidationError(
                        f"input '{name}[{idx}]' available_time precedes event_time",
                        code="PIT_VIOLATION",
                    )
                if prev_event is not None:
                    if event_dt < prev_event:
                        raise FactorRuleValidationError(
                            f"input '{name}' observation timestamps must be monotonic",
                            code="INVALID_TIME_AXIS",
                        )
                    if event_dt == prev_event:
                        if prev_avail is not None and avail_dt <= prev_avail:
                            raise FactorRuleValidationError(
                                f"input '{name}' has duplicate observation timestamp at index {idx}",
                                code="INVALID_TIME_AXIS",
                            )
                        has_revisions = True
                prev_event = event_dt
                prev_avail = avail_dt

                row_lag = base_lag
                if "availability_lag_days" in item and item["availability_lag_days"] is not None:
                    ld = item["availability_lag_days"]
                    if isinstance(ld, bool) or not isinstance(ld, int) or ld < 0:
                        raise FactorRuleValidationError(
                            f"input '{name}[{idx}].availability_lag_days' must be a non-negative integer",
                            code="PIT_VIOLATION",
                        )
                    row_lag = max(row_lag, timedelta(days=ld))
                if "availability_lag_minutes" in item and item["availability_lag_minutes"] is not None:
                    lm = item["availability_lag_minutes"]
                    if isinstance(lm, bool) or not isinstance(lm, int) or lm < 0:
                        raise FactorRuleValidationError(
                            f"input '{name}[{idx}].availability_lag_minutes' must be a non-negative integer",
                            code="PIT_VIOLATION",
                        )
                    row_lag = max(row_lag, timedelta(minutes=lm))

                eff_avail = max(avail_dt, event_dt + row_lag)
                if eff_avail > event_dt or (cutoff_dt is not None and eff_avail > cutoff_dt):
                    has_delayed = True
                obs_list.append(
                    _PreparedObs(
                        event_dt=event_dt,
                        avail_dt=avail_dt,
                        effective_avail=eff_avail,
                        value=fval,
                        value_reason=val_reason,
                    )
                )
        else:
            own_ts = (input_timestamps or {}).get(name)
            if own_ts is None:
                if len(seq) != n_bars:
                    raise FactorRuleValidationError(
                        f"input '{name}' has {len(seq)} bars but the timestamp axis has {n_bars}",
                        code="INVALID_TIME_AXIS",
                    )
                event_dts = list(master)
            else:
                if len(own_ts) != len(seq):
                    raise FactorRuleValidationError(
                        f"input '{name}' timestamps/values length mismatch",
                        code="INVALID_TIME_AXIS",
                    )
                event_dts = []
                prev_u: datetime | None = None
                for idx, ts in enumerate(own_ts):
                    u = _parse_series_timestamp(
                        ts, f"input '{name}' timestamp[{idx}]", require_aware=require_pit_metadata
                    )
                    if prev_u is not None and u <= prev_u:
                        raise FactorRuleValidationError(
                            f"input '{name}' timestamps must be strictly increasing",
                            code="INVALID_TIME_AXIS",
                        )
                    prev_u = u
                    event_dts.append(u)

            own_avail_raw: Sequence[Any] | None = None
            if isinstance(available_at, Mapping):
                own_avail_raw = available_at.get(name)
            elif available_at is not None:
                if own_ts is None:
                    own_avail_raw = available_at
                elif len(available_at) == n_bars:
                    master_avail = [
                        _parse_series_timestamp(
                            a, f"available_at[{i}]", require_aware=require_pit_metadata
                        )
                        for i, a in enumerate(available_at)
                    ]
                    mapped_avail: list[datetime] = []
                    for idx, ev in enumerate(event_dts):
                        mi = bar_index.get(ev)
                        if mi is None:
                            if require_pit_metadata and is_ref:
                                raise FactorRuleValidationError(
                                    f"input '{name}[{idx}]' has no per-input available_at entry",
                                    code="PIT_METADATA_REQUIRED",
                                )
                            mapped_avail.append(ev)
                        else:
                            mapped_avail.append(master_avail[mi])
                    own_avail_raw = mapped_avail
                else:
                    raise FactorRuleValidationError(
                        f"available_at length ({len(available_at)}) does not match master axis ({n_bars})",
                        code="INVALID_TIME_AXIS",
                    )

            if own_avail_raw is None:
                if require_pit_metadata and is_ref:
                    raise FactorRuleValidationError(
                        f"input '{name}' requires explicit available_at metadata",
                        code="PIT_METADATA_REQUIRED",
                    )
                avail_dts = list(event_dts)
            else:
                if len(own_avail_raw) != len(event_dts):
                    raise FactorRuleValidationError(
                        f"input '{name}' available_at length ({len(own_avail_raw)}) "
                        f"does not match input length ({len(event_dts)})",
                        code="INVALID_TIME_AXIS",
                    )
                avail_dts = [
                    a if isinstance(a, datetime) else _parse_series_timestamp(
                        a, f"input '{name}' available_at[{idx}]", require_aware=require_pit_metadata
                    )
                    for idx, a in enumerate(own_avail_raw)
                ]

            for idx, (ev_dt, av_dt, raw_v) in enumerate(zip(event_dts, avail_dts, seq)):
                if av_dt < ev_dt:
                    raise FactorRuleValidationError(
                        f"input '{name}[{idx}]' available_at precedes event timestamp",
                        code="PIT_VIOLATION",
                    )
                fval, val_reason = _normalize_series_value(raw_v, f"input '{name}[{idx}]'")
                eff_avail = max(av_dt, ev_dt + base_lag)
                if eff_avail > ev_dt or (cutoff_dt is not None and eff_avail > cutoff_dt):
                    has_delayed = True
                obs_list.append(
                    _PreparedObs(
                        event_dt=ev_dt,
                        avail_dt=av_dt,
                        effective_avail=eff_avail,
                        value=fval,
                        value_reason=val_reason,
                    )
                )

        by_idx_mut: dict[int, list[_PreparedObs]] = {}
        for o in obs_list:
            mi = bar_index.get(o.event_dt)
            if mi is not None:
                by_idx_mut.setdefault(mi, []).append(o)
        by_bar_index = {k: tuple(v) for k, v in by_idx_mut.items()}

        cutoff_clips_axis = cutoff_dt is not None and any(t > cutoff_dt for t in master)
        needs_per_bar_pit = (
            policy.projection != "exact_bar"
            or not policy.cross_session
            or has_revisions
            or has_delayed
            or cutoff_clips_axis
        )

        fast_values: tuple[float, ...] | None = None
        fast_reasons: tuple[str | None, ...] | None = None
        if not needs_per_bar_pit:
            fv_list = [math.nan] * n_bars
            fr_list: list[str | None] = [VALIDITY_REASON_MISSING_INPUT] * n_bars
            for mi, bucket in by_bar_index.items():
                chosen = bucket[-1]
                fv_list[mi] = chosen.value
                fr_list[mi] = chosen.value_reason
            fast_values = tuple(fv_list)
            fast_reasons = tuple(fr_list)

        prepared[name] = _PreparedInput(
            name=name,
            policy=policy,
            obs=tuple(obs_list),
            by_bar_index=by_bar_index,
            fast_values=fast_values,
            fast_reasons=fast_reasons,
            needs_per_bar_pit=needs_per_bar_pit,
        )

    return master, prepared


def _snapshot_input_slice(
    prep: _PreparedInput,
    master: Sequence[datetime],
    *,
    start_idx: int,
    end_idx: int,
    decision_dt: datetime,
    bar_session_day: date | None,
) -> tuple[tuple[float, ...], tuple[str | None, ...]]:
    """Build one input's PIT-visible ``(values, reasons)`` for bars ``start_idx..end_idx``
    under the decision-time snapshot ``decision_dt``."""
    slice_len = end_idx - start_idx + 1
    vals = [math.nan] * slice_len
    rs: list[str | None] = [VALIDITY_REASON_MISSING_INPUT] * slice_len

    if prep.policy.projection == "exact_bar":
        for offset, j in enumerate(range(start_idx, end_idx + 1)):
            if bar_session_day is not None and master[j].astimezone(_TAIPEI_TZ).date() != bar_session_day:
                rs[offset] = VALIDITY_REASON_INSUFFICIENT_HISTORY
                continue
            bucket = prep.by_bar_index.get(j)
            if not bucket:
                rs[offset] = VALIDITY_REASON_MISSING_INPUT
                continue
            chosen: _PreparedObs | None = None
            for o in bucket:
                if o.effective_avail <= decision_dt:
                    chosen = o
            if chosen is None:
                rs[offset] = VALIDITY_REASON_NOT_YET_AVAILABLE
            else:
                vals[offset] = chosen.value
                rs[offset] = chosen.value_reason
        return tuple(vals), tuple(rs)

    # Governed explicit lower-frequency/event projection ("latest_as_of"):
    # Under snapshot decision_dt, each history bar j maps to the latest observation
    # with event_time <= master[j] and effective_avail <= decision_dt.
    obs = prep.obs
    for offset, j in enumerate(range(start_idx, end_idx + 1)):
        bar_dt = master[j]
        if bar_session_day is not None and bar_dt.astimezone(_TAIPEI_TZ).date() != bar_session_day:
            rs[offset] = VALIDITY_REASON_INSUFFICIENT_HISTORY
            continue
        chosen = None
        saw_ineligible = False
        for o in obs:
            if o.event_dt > bar_dt:
                break
            if o.effective_avail <= decision_dt:
                chosen = o
            else:
                saw_ineligible = True
        if chosen is not None:
            vals[offset] = chosen.value
            rs[offset] = chosen.value_reason
        elif saw_ineligible:
            rs[offset] = VALIDITY_REASON_NOT_YET_AVAILABLE
        else:
            rs[offset] = VALIDITY_REASON_MISSING_INPUT
    return tuple(vals), tuple(rs)


def _join_inputs_on_timestamps(
    env: Mapping[str, Sequence[float | None]],
    timestamps: Sequence[str],
    input_timestamps: Mapping[str, Sequence[str]] | None,
) -> dict[str, tuple[float, ...]]:
    """Reindex every input onto the master UTC axis (missing bars become NaN).

    Inputs without their own axis must already match the master axis length; a
    silent tail-index alignment of differently sized inputs is never performed.
    """
    _, prepared = _prepare_series_inputs(
        env,
        timestamps,
        input_timestamps,
        referenced_inputs=set(env.keys()),
        available_at=None,
        input_lags=None,
        cutoff_dt=None,
        require_pit_metadata=False,
    )
    out: dict[str, tuple[float, ...]] = {}
    for name, prep in prepared.items():
        assert prep.fast_values is not None
        out[name] = prep.fast_values
    return out


def _make_series_point(ts: str, val: float, reason: str | None) -> FactorSeriesPoint:
    if reason is not None:
        return FactorSeriesPoint(timestamp=ts, value=None, validity_reason=reason)
    if not math.isfinite(val):
        return FactorSeriesPoint(
            timestamp=ts, value=None, validity_reason=VALIDITY_REASON_NON_FINITE
        )
    clean_val = 0.0 if val == 0.0 else float(val)
    return FactorSeriesPoint(timestamp=ts, value=clean_val, validity_reason=None)


def evaluate_factor_series_detailed(
    node: Mapping[str, Any],
    env: Mapping[str, Sequence[Any]],
    parameters: Mapping[str, Any],
    timestamps: Sequence[str],
    input_timestamps: Mapping[str, Sequence[str]] | None = None,
    *,
    evaluator_semantics_version: str = EVALUATOR_SEMANTICS_V2,
    available_at: Sequence[str | datetime] | Mapping[str, Sequence[str | datetime]] | None = None,
    input_lags: Mapping[str, InputPITPolicy | FeatureDefinition | Mapping[str, Any]] | None = None,
    cutoff: str | datetime | date | None = None,
    pit_policy_version: str | None = None,
    calendar_id: str | None = None,
    calendar_version: str | None = None,
    require_pit_metadata: bool = False,
) -> FactorSeriesEvaluation:
    """Canonical versioned per-bar series evaluation with per-bar PIT and ``validity_reason``.

    Runs the single canonical AST evaluator (``_eval_node_series_with_reasons``) under an
    explicit ``evaluator_semantics_version`` (default ``factor_rule_eval.v2``). Enforces
    strict timestamp alignment (no positional tail-alignment), per-output-bar PIT visibility
    (``available_time <= min(bar_decision_time, cutoff)`` and
    ``event_time + governed_lag <= min(bar_decision_time, cutoff)``), per-point closed-enum
    ``validity_reason``, and exact ``warmup_count`` counting only leading
    ``insufficient_history`` bars.
    """
    semantics_version = validate_evaluator_semantics_version(evaluator_semantics_version)
    parsed = parse_factor_expression(
        node, allow_cross_sectional=False, allow_literal_constants=False
    )
    if require_pit_metadata:
        if not isinstance(calendar_id, str) or not calendar_id.strip():
            raise FactorRuleValidationError(
                "calendar_id is required when require_pit_metadata=True",
                code="INVALID_TIME_AXIS",
            )
        if not isinstance(calendar_version, str) or not calendar_version.strip():
            raise FactorRuleValidationError(
                "calendar_version is required when require_pit_metadata=True",
                code="INVALID_TIME_AXIS",
            )
        if not isinstance(pit_policy_version, str) or not pit_policy_version.strip():
            raise FactorRuleValidationError(
                "pit_policy_version is required when require_pit_metadata=True",
                code="PIT_METADATA_REQUIRED",
            )

    cutoff_dt: datetime | None = None
    if cutoff is not None:
        if require_pit_metadata:
            _parse_series_timestamp(cutoff, "cutoff", require_aware=True)
        cutoff_dt = _parse_timestamp_utc(cutoff, is_decision_time=True)

    referenced_inputs, _ = collect_expression_refs_and_params(parsed)
    master, prepared = _prepare_series_inputs(
        env,
        timestamps,
        input_timestamps,
        referenced_inputs=referenced_inputs,
        available_at=available_at,
        input_lags=input_lags,
        cutoff_dt=cutoff_dt,
        require_pit_metadata=require_pit_metadata,
    )
    n_bars = len(master)
    if n_bars == 0:
        return FactorSeriesEvaluation(
            evaluator_semantics_version=semantics_version,
            points=(),
            warmup_count=0,
            pit_policy_version=pit_policy_version,
            calendar_id=calendar_id,
            calendar_version=calendar_version,
        )

    for ref_name in sorted(referenced_inputs):
        if ref_name not in prepared:
            raise FactorRuleValidationError(
                f"missing series for input reference '{ref_name}'",
                code="INVALID_REQUEST",
            )

    use_per_bar = any(prepared[r].needs_per_bar_pit for r in referenced_inputs)

    if not use_per_bar:
        fast_env = {r: prepared[r].fast_values for r in referenced_inputs}
        fast_reasons = {r: prepared[r].fast_reasons for r in referenced_inputs}
        values, reasons, is_scalar = _eval_node_series_with_reasons(
            parsed,
            fast_env,  # type: ignore[arg-type]
            parameters,
            semantics_version=semantics_version,
            reason_env=fast_reasons,  # type: ignore[arg-type]
            axis_len=n_bars,
        )
        if is_scalar and len(values) == 1:
            values = values * n_bars
            reasons = reasons * n_bars
        if len(values) != n_bars:
            raise FactorRuleValidationError(
                f"evaluated series length ({len(values)}) does not match timestamp axis ({n_bars})",
                code="INVALID_TIME_AXIS",
            )
        points = tuple(
            _make_series_point(ts, v, r)
            for ts, v, r in zip(timestamps, values, reasons)
        )
    else:
        need = trailing_bars_required(parsed, parameters)
        pts_list: list[FactorSeriesPoint] = []
        for i in range(n_bars):
            bar_dt = master[i]
            decision_dt = min(bar_dt, cutoff_dt) if cutoff_dt is not None else bar_dt
            start_idx = 0 if need is None else max(0, i - need + 1)
            slice_len = i - start_idx + 1
            bar_day = bar_dt.astimezone(_TAIPEI_TZ).date()
            snap_env: dict[str, tuple[float, ...]] = {}
            snap_reasons: dict[str, tuple[str | None, ...]] = {}
            for r in referenced_inputs:
                prep = prepared[r]
                s_vals, s_rs = _snapshot_input_slice(
                    prep,
                    master,
                    start_idx=start_idx,
                    end_idx=i,
                    decision_dt=decision_dt,
                    bar_session_day=None if prep.policy.cross_session else bar_day,
                )
                snap_env[r] = s_vals
                snap_reasons[r] = s_rs
            vals, rs, _ = _eval_node_series_with_reasons(
                parsed,
                snap_env,
                parameters,
                semantics_version=semantics_version,
                reason_env=snap_reasons,
                axis_len=slice_len,
            )
            pts_list.append(_make_series_point(timestamps[i], vals[-1], rs[-1]))
        points = tuple(pts_list)

    return FactorSeriesEvaluation(
        evaluator_semantics_version=semantics_version,
        points=points,
        warmup_count=compute_warmup_count(points),
        pit_policy_version=pit_policy_version,
        calendar_id=calendar_id,
        calendar_version=calendar_version,
    )


def evaluate_factor_series(
    node: Mapping[str, Any],
    env: Mapping[str, Sequence[Any]],
    parameters: Mapping[str, Any],
    timestamps: Sequence[str],
    input_timestamps: Mapping[str, Sequence[str]] | None = None,
    *,
    evaluator_semantics_version: str = EVALUATOR_SEMANTICS_V2,
    available_at: Sequence[str | datetime] | Mapping[str, Sequence[str | datetime]] | None = None,
    input_lags: Mapping[str, InputPITPolicy | FeatureDefinition | Mapping[str, Any]] | None = None,
    cutoff: str | datetime | date | None = None,
    pit_policy_version: str | None = None,
    calendar_id: str | None = None,
    calendar_version: str | None = None,
    require_pit_metadata: bool = False,
) -> tuple[list[tuple[str, float | None]], int]:
    """Read-only per-bar series of a factor expression via the canonical evaluator.

    Returns ``(points, warmup_count)`` where ``points`` is ``[(timestamp, value_or_none)]``
    and ``warmup_count`` counts only leading ``insufficient_history`` points. Defaults to
    ``evaluator_semantics_version="factor_rule_eval.v2"``. Use
    :func:`evaluate_factor_series_detailed` to receive per-point ``validity_reason`` and
    evaluation metadata directly.
    """
    result = evaluate_factor_series_detailed(
        node,
        env,
        parameters,
        timestamps,
        input_timestamps,
        evaluator_semantics_version=evaluator_semantics_version,
        available_at=available_at,
        input_lags=input_lags,
        cutoff=cutoff,
        pit_policy_version=pit_policy_version,
        calendar_id=calendar_id,
        calendar_version=calendar_version,
        require_pit_metadata=require_pit_metadata,
    )
    return result.to_point_tuples(), result.warmup_count


class RuleEvalReuse:
    """One evaluation's reusable, position-independent rule results (never shared across evaluations).

    ``validated`` memoises ``validate_factor_rule_logic`` per distinct artifact object (a failing
    validation is not memoised and raises again, as before). ``last_bar`` memoises, per
    (symbol, session) key, the final-bar values of the signal, entry, exit and strength nodes
    (or the validation error they raised) -- values that read only the point-in-time inputs and
    parameters, never ``current_direction`` or ``holding_bars``.
    """

    def __init__(self) -> None:
        self._validated: dict[int, tuple[Any, dict[str, Any]]] = {}
        self._last_bar: dict[Any, tuple] = {}
        self.validate_calls = 0

    def validated(self, artifact: Any, compute: Any) -> dict[str, Any]:
        found = self._validated.get(id(artifact))
        if found is not None and found[0] is artifact:
            return found[1]
        self.validate_calls += 1
        value = compute()
        self._validated[id(artifact)] = (artifact, value)
        return value

    def has_last_bar(self, key: Any) -> bool:
        return key in self._last_bar

    def last_bar(self, key: Any, compute: Any) -> tuple:
        found = self._last_bar.get(key)
        if found is None:
            try:
                signal, long_, short, flat, strength, max_hold = compute()
                found = ((signal[-1:], long_[-1:], short[-1:], flat[-1:], strength[-1:], max_hold), None)
            except FactorRuleValidationError as exc:
                found = (None, exc)
            self._last_bar[key] = found
        values, error = found
        if error is not None:
            raise error
        return values

    def last_bar_size(self) -> int:
        return len(self._last_bar)


def evaluate_factor_rule_view(
    strategy_artifact: Mapping[str, Any],
    closes: Sequence[float] | None,
    *,
    features: Mapping[str, Any] | None = None,
    decision_time: str | datetime | date | None = None,
    holding_bars: int | None = None,
    current_direction: str | None = None,
    symbol: str | None = None,
    include_position_state: bool = False,
    _resolved_env: Mapping[str, tuple[float, ...]] | None = None,
    _reuse: "RuleEvalReuse | None" = None,
    _reuse_key: Any = None,
    evaluator_semantics_version: str = EVALUATOR_SEMANTICS_V1,
) -> dict[str, Any]:
    """Evaluate a ``factor_rule_v1`` artifact into a structured directional view.

    ``_reuse`` (screen replay only) holds one evaluation's validated rules and, under
    ``_reuse_key``, the position-independent last-bar values of the rule nodes. The key is
    only consulted when the caller supplies the position (``current_direction`` and
    ``holding_bars``), where only the final bar is decided; the position state machine
    below always runs per call.

    ``_resolved_env`` is the screen replay's already point-in-time resolved input
    environment (identical to what ``resolve_point_in_time_inputs`` returns); it only
    replaces that resolution step.

    Defaults to explicitly pinned ``factor_rule_eval.v1`` to preserve legacy research
    and paper strategy compatibility. Pass ``evaluator_semantics_version`` explicitly
    to evaluate under another supported version.

    Returns ``{"action", "direction", "signal", "momentum", "strength"}``,
    preserving full compatibility with the 2026-11-07 expression layer and
    vectorbt backtest adapter.
    """
    semantics_version = validate_evaluator_semantics_version(evaluator_semantics_version)
    strategy_logic = strategy_artifact.get("strategy_logic")
    parameters = strategy_artifact.get("parameters")
    mutation_surface = strategy_artifact.get("mutation_surface")
    if not isinstance(strategy_logic, Mapping) or not isinstance(parameters, Mapping):
        raise FactorRuleValidationError(
            "strategy_artifact must include strategy_logic and parameters mappings"
        )

    def _validate() -> dict[str, Any]:
        return validate_factor_rule_logic(
            strategy_logic,
            parameters,
            mutation_surface if isinstance(mutation_surface, Mapping) else None,
        )

    validated_logic = _validate() if _reuse is None else _reuse.validated(strategy_artifact, _validate)

    if "screen" in validated_logic:
        from .candidate_pool import MARKET_FEATURE_KEY, evaluate_screened_view

        if not symbol:
            raise FactorRuleValidationError("screen requires the decision symbol")
        return evaluate_screened_view(
            strategy_artifact, (features or {}).get(MARKET_FEATURE_KEY), symbol,
            decision_time, current_direction=current_direction, holding_bars=holding_bars,
        )

    def _prefix() -> tuple:
        # Shared evaluator (research/vectorbt + paper): features may only enter through
        # the governed catalogue with timestamped point-in-time observations.
        assert_governed_feature_inputs(validated_logic)
        assert_governed_feature_observations(validated_logic, features, decision_time)

        env = _resolved_env if _resolved_env is not None else resolve_point_in_time_inputs(
            validated_logic,
            closes,
            features=features,
            decision_time=decision_time,
            bar_frequency=parameters.get("bar_frequency"),
        )

        signal_series, _ = _eval_node_series(
            validated_logic["signal"],
            env,
            parameters,
            evaluator_semantics_version=semantics_version,
        )
        if not signal_series or not math.isfinite(signal_series[-1]):
            raise FactorRuleValidationError(
                "factor_rule_v1 signal requires sufficient point-in-time history to produce a finite value"
            )

        post_env = dict(env)
        post_env["signal"] = tuple(signal_series)
        n = len(signal_series)

        long_node = validated_logic["entry"]["long_when"]
        short_node = validated_logic["entry"]["short_when"]
        flat_node = validated_logic["exit"]["flat_when"]
        max_hold_node = validated_logic["exit"]["max_holding_bars"]

        def _to_len_n(node_or_none: Mapping[str, Any] | None) -> list[float]:
            if node_or_none is None:
                return [0.0] * n
            s, is_sc = _eval_node_series(
                node_or_none,
                post_env,
                parameters,
                evaluator_semantics_version=semantics_version,
            )
            if is_sc:
                return [s[-1]] * n
            if len(s) >= n:
                return s[-n:]
            return ([math.nan] * (n - len(s))) + s

        long_series = _to_len_n(long_node)
        short_series = _to_len_n(short_node)
        flat_series = _to_len_n(flat_node)
        strength_series = _to_len_n(validated_logic["strength"])

        max_hold_bars: int | None = None
        if max_hold_node is not None:
            max_hold_bars = int(_resolve_scalar_param(max_hold_node, parameters))
        return signal_series, long_series, short_series, flat_series, strength_series, max_hold_bars

    position_given = (
        current_direction in {"LONG", "SHORT", "FLAT"} and holding_bars is not None
    )
    if _reuse is not None and _reuse_key is not None and position_given:
        signal_series, long_series, short_series, flat_series, strength_series, max_hold_bars = (
            _reuse.last_bar(_reuse_key, _prefix)
        )
    else:
        signal_series, long_series, short_series, flat_series, strength_series, max_hold_bars = _prefix()
    n = len(signal_series)

    # Deterministic bar-by-bar state machine across valid signal bars so
    # max_holding_bars works identically in backtest and paper replay.
    pos_dir = "FLAT"
    bars_held = 0
    action = "HOLD"
    direction = "FLAT"

    # With the final bar's holding state supplied, the position and bars held there are
    # overwritten, so earlier bars cannot change the outcome; replay only that bar.
    first_bar = n - 1 if (
        current_direction in {"LONG", "SHORT", "FLAT"} and holding_bars is not None
        and math.isfinite(signal_series[-1])
    ) else 0
    for i in range(first_bar, n):
        sig_i = signal_series[i]
        if not math.isfinite(sig_i):
            continue

        if i == n - 1:
            if current_direction in {"LONG", "SHORT", "FLAT"}:
                pos_dir = current_direction
            if holding_bars is not None:
                bars_held = int(holding_bars)
            elif pos_dir in {"LONG", "SHORT"}:
                bars_held += 1
        else:
            if pos_dir in {"LONG", "SHORT"}:
                bars_held += 1

        l_trig = math.isfinite(long_series[i]) and long_series[i] > 0.0
        s_trig = math.isfinite(short_series[i]) and short_series[i] > 0.0
        f_trig = math.isfinite(flat_series[i]) and flat_series[i] > 0.0
        mh_trig = (
            max_hold_bars is not None
            and pos_dir in {"LONG", "SHORT"}
            and bars_held >= max_hold_bars
        )

        if mh_trig:
            action = "BUY" if pos_dir == "SHORT" else "SELL"
            pos_dir = "FLAT"
            bars_held = 0
        elif s_trig:
            action = "SELL"
            if pos_dir != "SHORT":
                pos_dir = "SHORT"
                bars_held = 0
        elif f_trig:
            action = "BUY" if pos_dir == "SHORT" else "SELL"
            pos_dir = "FLAT"
            bars_held = 0
        elif l_trig:
            action = "BUY"
            if pos_dir != "LONG":
                pos_dir = "LONG"
                bars_held = 0
        else:
            action = "HOLD"

        if action == "BUY":
            direction = "LONG"
        elif action == "SELL":
            direction = "SHORT"
        else:
            direction = "FLAT"

    raw_strength = strength_series[-1]
    if not math.isfinite(raw_strength):
        raise FactorRuleValidationError(
            "factor_rule_v1 strength expression did not produce a finite value"
        )
    clamped_strength = min(1.0, max(0.0, float(raw_strength)))
    if action == "HOLD":
        clamped_strength = 0.0

    latest_signal = float(signal_series[-1])
    result = {
        "action": action,
        "direction": direction,
        "signal": latest_signal,
        "momentum": latest_signal,
        "strength": clamped_strength,
    }
    if include_position_state:
        result.update(target_direction=pos_dir, holding_bars=bars_held)
    return result


def evaluate_factor_rule_action(
    strategy_artifact: Mapping[str, Any],
    closes: Sequence[float] | None,
    *,
    features: Mapping[str, Any] | None = None,
    decision_time: str | datetime | date | None = None,
    holding_bars: int | None = None,
    current_direction: str | None = None,
    symbol: str | None = None,
    evaluator_semantics_version: str = EVALUATOR_SEMANTICS_V1,
) -> str:
    """Evaluate a ``factor_rule_v1`` artifact and return ``BUY``, ``SELL``, or ``HOLD``."""
    view = evaluate_factor_rule_view(
        strategy_artifact,
        closes,
        features=features,
        decision_time=decision_time,
        holding_bars=holding_bars,
        current_direction=current_direction,
        symbol=symbol,
        evaluator_semantics_version=evaluator_semantics_version,
    )
    return str(view["action"])


# ---------------------------------------------------------------------------
# Structural mutation operators (design §12.2 "Mutate", EVOLUTION-AUTO-CONSUMER-SEARCH)
# ---------------------------------------------------------------------------
# Operators act only on the bounded grammar: they never emit free code, never
# introduce literal constants (every new number is a declared const_param with
# an allowed_range and step) and only draw features from the governed catalogue.

MUTATION_OPERATORS: tuple[str, ...] = (
    "change_window",
    "swap_operator",
    "add_filter",
    "remove_filter",
    "change_exit",
)

# Same-type operator families: a swap never changes arity, window-slot shape or
# value type (boolean vs numeric).
_SWAP_FAMILIES: tuple[tuple[str, ...], ...] = (
    ("ts_mean", "ts_min", "ts_max", "ts_sum", "ts_zscore", "ts_rank", "ts_std"),
    ("lag", "delta", "pct_change"),
    ("gt", "lt"),
    ("and", "or"),
    ("add", "sub", "mul", "div", "ratio"),
)
_ADDED_FILTER_PREFIX = "mut_filter_"
_FILTER_WINDOW_RANGE = (2, 24)
_FILTER_THRESHOLD_RANGE = (-2.0, 2.0)
_FILTER_THRESHOLD_STEP = 0.1


class FactorRuleMutationError(FactorRuleValidationError):
    """Raised when no structural mutation can be produced for a rule."""


def _control_index(controls: Sequence[Mapping[str, Any]]) -> dict[str, Mapping[str, Any]]:
    return {str(c.get("parameter_key")): c for c in controls if isinstance(c, Mapping)}


def _control_bounds(control: Mapping[str, Any]) -> tuple[float, float]:
    rng = control["allowed_range"]
    if isinstance(rng, Mapping):
        return float(rng["min"]), float(rng["max"])
    return float(rng[0]), float(rng[1])


def _walk_nodes(node: Any, path: tuple = ()):  # yields (path, node)
    if isinstance(node, Mapping):
        yield path, node
        for key, value in node.items():
            if isinstance(value, (Mapping, list)):
                yield from _walk_nodes(value, path + (key,))
    elif isinstance(node, list):
        for idx, value in enumerate(node):
            yield from _walk_nodes(value, path + (idx,))


def _logic_roots(logic: Mapping[str, Any]) -> list[tuple[str, Any]]:
    entry, exit_ = logic["entry"], logic["exit"]
    return [
        ("signal", logic["signal"]),
        ("entry.long_when", entry.get("long_when")),
        ("entry.short_when", entry.get("short_when")),
        ("exit.flat_when", exit_.get("flat_when")),
        ("strength", logic["strength"]),
    ]


def _snap(value: float, lo: float, hi: float, step: float, integer: bool) -> float | int:
    steps = round((value - lo) / step)
    snapped = lo + steps * step
    snapped = min(max(snapped, lo), hi)
    if integer:
        return int(round(snapped))
    return round(snapped, 10)


def sample_control_value(control: Mapping[str, Any], rng: Any) -> float | int:
    """Draw one on-grid value inside a control's declared ``allowed_range``."""
    lo, hi = _control_bounds(control)
    step = float(control["step"])
    n_steps = int(math.floor((hi - lo) / step + 1e-9))
    value = lo + rng.randint(0, max(n_steps, 0)) * step
    return _snap(value, lo, hi, step, control.get("value_type") == "integer")


def _set_param(
    parameters: dict[str, Any], controls: list[dict[str, Any]], key: str, value: Any
) -> None:
    parameters[key] = value
    for control in controls:
        if control.get("parameter_key") == key:
            control["current_value"] = value


def _window_param_keys(logic: Mapping[str, Any]) -> list[str]:
    keys: list[str] = []
    for _, root in _logic_roots(logic):
        for _, node in _walk_nodes(root):
            op = node.get("op")
            slot = 1 if op in _WINDOW_ARG1_OPERATORS else 2 if op in _WINDOW_ARG2_OPERATORS else None
            if slot is not None:
                arg = node["args"][slot]
                if "const_param" in arg and arg["const_param"] not in keys:
                    keys.append(str(arg["const_param"]))
    return keys


def _referenced_params(logic: Mapping[str, Any]) -> set[str]:
    params: set[str] = set()
    for _, root in _logic_roots(logic):
        for _, node in _walk_nodes(root):
            if "const_param" in node:
                params.add(str(node["const_param"]))
    hold = logic["exit"].get("max_holding_bars")
    if isinstance(hold, Mapping) and "const_param" in hold:
        params.add(str(hold["const_param"]))
    return params


def _mutate_change_window(logic, parameters, controls, rng):
    index = _control_index(controls)
    keys = [k for k in _window_param_keys(logic) if k in index]
    if not keys:
        raise FactorRuleMutationError("rule has no window parameter to change")
    key = rng.choice(keys)
    old = parameters[key]
    lo, hi = _control_bounds(index[key])
    candidates = [
        v for v in (sample_control_value(index[key], rng) for _ in range(16)) if v != old
    ]
    if not candidates:
        raise FactorRuleMutationError(f"window control '{key}' has no alternative value")
    _set_param(parameters, controls, key, candidates[0])
    return {"operator": "change_window", "parameter": key, "from": old, "to": candidates[0]}


def _mutate_swap_operator(logic, parameters, controls, rng):
    sites: list[tuple[Mapping[str, Any], tuple[str, ...]]] = []
    for _, root in _logic_roots(logic):
        for _, node in _walk_nodes(root):
            op = node.get("op")
            for family in _SWAP_FAMILIES:
                if op in family and len(family) > 1:
                    sites.append((node, family))
    if not sites:
        raise FactorRuleMutationError("rule has no swappable operator")
    node, family = rng.choice(sites)
    old = node["op"]
    new = rng.choice([o for o in family if o != old])
    node["op"] = new
    return {"operator": "swap_operator", "from": old, "to": new}


def _unique_name(base: str, taken: set[str]) -> str:
    candidate, n = base, 1
    while candidate in taken:
        n += 1
        candidate = f"{base}_{n}"
    return candidate


def _catalogue_candidates(logic: Mapping[str, Any]) -> list[FeatureDefinition]:
    used = {(i["dataset"], i["field"]) for i in logic["inputs"]}
    out = [
        d
        for d in list_feature_definitions()
        if (d.dataset, d.field) not in used and d.dataset not in PRICE_VOLUME_DATASETS
    ]
    return sorted(out, key=lambda d: (d.dataset, d.field))


def _mutate_add_filter(logic, parameters, controls, rng):
    long_when = logic["entry"].get("long_when")
    if long_when is None:
        raise FactorRuleMutationError("add_filter requires an entry.long_when to extend")
    if any(i["name"].startswith(_ADDED_FILTER_PREFIX) for i in logic["inputs"]):
        raise FactorRuleMutationError("rule already carries a mutation filter")
    candidates = _catalogue_candidates(logic)
    if not candidates:
        raise FactorRuleMutationError("feature catalogue has no unused feature")
    feature = rng.choice(candidates)
    taken_inputs = {i["name"] for i in logic["inputs"]}
    name = _unique_name(f"{_ADDED_FILTER_PREFIX}{feature.field}", taken_inputs)
    win_key = _unique_name(f"{name}_window", set(parameters))
    thr_key = _unique_name(f"{name}_threshold", set(parameters) | {win_key})
    logic["inputs"].append(
        {
            "name": name,
            "dataset": feature.dataset,
            "field": feature.field,
            "availability_lag_days": feature.min_availability_lag_days,
        }
    )
    win_lo, win_hi = _FILTER_WINDOW_RANGE
    thr_lo, thr_hi = _FILTER_THRESHOLD_RANGE
    controls.append(
        {
            "parameter_key": win_key,
            "value_type": "integer",
            "current_value": 4,
            "allowed_range": {"min": win_lo, "max": win_hi},
            "step": 1,
        }
    )
    controls.append(
        {
            "parameter_key": thr_key,
            "value_type": "number",
            "current_value": 0.0,
            "allowed_range": {"min": thr_lo, "max": thr_hi},
            "step": _FILTER_THRESHOLD_STEP,
        }
    )
    parameters[win_key] = 4
    parameters[thr_key] = 0.0
    filter_node = {
        "op": "gt",
        "args": [
            {"op": "ts_zscore", "args": [{"ref": name}, {"const_param": win_key}]},
            {"const_param": thr_key},
        ],
    }
    logic["entry"]["long_when"] = {"op": "and", "args": [long_when, filter_node]}
    return {
        "operator": "add_filter",
        "input": name,
        "dataset": feature.dataset,
        "field": feature.field,
        "parameters": [win_key, thr_key],
    }


def _mutate_remove_filter(logic, parameters, controls, rng):
    long_when = logic["entry"].get("long_when")
    added = [i for i in logic["inputs"] if i["name"].startswith(_ADDED_FILTER_PREFIX)]
    if (
        not added
        or not isinstance(long_when, Mapping)
        or long_when.get("op") != "and"
    ):
        raise FactorRuleMutationError("rule has no removable filter")
    target = rng.choice(added)["name"]
    base, filt = long_when["args"]

    def _refs(node: Any) -> set[str]:
        return {n["ref"] for _, n in _walk_nodes(node) if "ref" in n}

    if target not in _refs(filt):
        base, filt = filt, base
    if target not in _refs(filt) or target in _refs(base):
        raise FactorRuleMutationError("filter structure does not match a removable filter")
    dropped = {n["const_param"] for _, n in _walk_nodes(filt) if "const_param" in n}
    logic["entry"]["long_when"] = base
    logic["inputs"] = [i for i in logic["inputs"] if i["name"] != target]
    still_used = _referenced_params(logic)
    for key in sorted(dropped - still_used):
        parameters.pop(key, None)
    controls[:] = [c for c in controls if c.get("parameter_key") not in (dropped - still_used)]
    return {"operator": "remove_filter", "input": target, "parameters": sorted(dropped)}


def _mutate_change_exit(logic, parameters, controls, rng):
    index = _control_index(controls)
    options: list[str] = []
    hold = logic["exit"].get("max_holding_bars")
    if isinstance(hold, Mapping) and hold.get("const_param") in index:
        options.append("hold")
    flat = logic["exit"].get("flat_when")
    if isinstance(flat, Mapping) and flat.get("op") in ("gt", "lt"):
        options.append("flat_comparator")
    if not options:
        raise FactorRuleMutationError("rule has no exit to change")
    choice = rng.choice(options)
    if choice == "hold":
        key = hold["const_param"]
        old = parameters[key]
        alts = [v for v in (sample_control_value(index[key], rng) for _ in range(16)) if v != old]
        if not alts:
            raise FactorRuleMutationError(f"exit control '{key}' has no alternative value")
        _set_param(parameters, controls, key, alts[0])
        return {"operator": "change_exit", "exit": "max_holding_bars", "parameter": key, "from": old, "to": alts[0]}
    old = flat["op"]
    flat["op"] = "gt" if old == "lt" else "lt"
    return {"operator": "change_exit", "exit": "flat_when", "from": old, "to": flat["op"]}


_MUTATORS = {
    "change_window": _mutate_change_window,
    "swap_operator": _mutate_swap_operator,
    "add_filter": _mutate_add_filter,
    "remove_filter": _mutate_remove_filter,
    "change_exit": _mutate_change_exit,
}


def mutate_factor_rule_structure(
    strategy_logic: Mapping[str, Any],
    parameters: Mapping[str, Any],
    controls: Sequence[Mapping[str, Any]],
    *,
    rng: Any,
    operator: str | None = None,
) -> dict[str, Any]:
    """Apply one structural mutation to a ``factor_rule_v1`` rule.

    Inputs are never modified. Returns ``strategy_logic``, ``parameters``,
    ``controls`` (deep copies) and a ``mutation`` descriptor. When ``operator``
    is None the operators are tried in a seeded-random order until one applies.
    The result is re-validated with :func:`validate_factor_rule_logic`.
    """
    import copy

    if operator is not None and operator not in _MUTATORS:
        raise FactorRuleMutationError(f"unknown mutation operator '{operator}'")
    order = [operator] if operator else rng.sample(list(MUTATION_OPERATORS), len(MUTATION_OPERATORS))
    last_error: Exception | None = None
    for name in order:
        logic = copy.deepcopy(dict(strategy_logic))
        params = copy.deepcopy(dict(parameters))
        ctrls = [copy.deepcopy(dict(c)) for c in controls]
        try:
            descriptor = _MUTATORS[name](logic, params, ctrls, rng)
            validate_factor_rule_logic(
                logic,
                params,
                {"controls": ctrls, "immutable_parameters": []},
            )
        except FactorRuleValidationError as exc:
            last_error = exc
            continue
        return {
            "strategy_logic": logic,
            "parameters": params,
            "controls": ctrls,
            "mutation": descriptor,
        }
    raise FactorRuleMutationError(f"no structural mutation applies: {last_error}")
