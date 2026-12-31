"""Point-in-time feature construction for the regime axes (design R3, R4, R7).

Every input is read through ``read_feature_series`` over governed observations; nothing is
filled, interpolated across a missing governed row, or synthesised. A missing or too-short
input makes the whole axis ``unavailable`` with a recorded reason, so no model is fitted on a
partial picture.

All transforms are causal: the value at session ``t`` uses rows with event time ``<= t`` only.
Values are first read at one decision time through the governed reader, which applies each
field's availability lag and drops observations that were not yet available.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from datetime import date
from typing import Any, Iterable, Mapping, Sequence

import numpy as np
import pandas as pd

from services.source_ingestion.feature_catalogue import parse_time, read_feature_series

TAIEX_ENTITY = "發行量加權股價指數"
HORIZONS = ("short", "medium")
AXES = ("volatility", "trend", "risk_appetite", "macro")


@dataclass(frozen=True)
class RegimeConfig:
    """Horizons and thresholds. Defaults are the design values or coordinator proposals.

    ``PROPOSALS`` names every default the design does not fix; evidence lists them.
    """

    # R4: about a 10-session and a 60-session half-life.
    half_life_sessions: Mapping[str, int] = field(default_factory=lambda: {"short": 10, "medium": 60})
    # Volatility medium horizon fits non-overlapping returns over this many sessions (proposal).
    volatility_return_window: Mapping[str, int] = field(default_factory=lambda: {"short": 1, "medium": 5})
    # R11: at least 10 years of TAIEX history, about 245 sessions a year.
    min_training_years: float = 10.0
    sessions_per_year: int = 245
    # R11: refit every six months.
    refit_sessions: int = 122
    # Minimum sessions of every non-index input needed for its axis (proposal).
    min_input_sessions: int = 500
    trend_states: int = 3
    risk_appetite_states: int = 2
    # Continuous jump model (proposals; the penalty is chosen on a validation window).
    jump_penalty_grid: Sequence[float] = (10.0, 30.0, 100.0)
    jump_grid_size: float = 0.05
    jump_n_init: int = 5
    # Walk-forward acceptance gates (proposals, to be calibrated by results).
    signal_delay_sessions: int = 1
    max_switches_per_year: float = 6.0
    min_expected_duration_sessions: float = 5.0
    min_label_stability: float = 0.8
    min_refits: int = 3
    stability_window_sessions: int = 60
    changepoint_tolerance_sessions: int = 10
    changepoint_penalty: float = 10.0
    # Macro rules over the NDC monitoring score (official light thresholds) and leading index.
    macro_expansion_score: float = 23.0
    macro_contraction_score: float = 16.0

    @property
    def min_training_sessions(self) -> int:
        return int(round(self.min_training_years * self.sessions_per_year))

    def to_dict(self) -> dict[str, Any]:
        raw = asdict(self)
        raw["jump_penalty_grid"] = list(self.jump_penalty_grid)
        return raw


PROPOSALS: tuple[str, ...] = (
    "volatility_return_window.medium=5", "min_training_years=10 (design R11 proposal)",
    "refit_sessions=122 (six months, R11 proposal)", "min_input_sessions=500",
    "jump_penalty_grid=(10,30,100)", "jump_grid_size=0.05", "jump_n_init=5",
    "max_switches_per_year=6.0", "min_expected_duration_sessions=5.0", "min_label_stability=0.8",
    "min_refits=3", "stability_window_sessions=60", "changepoint_tolerance_sessions=10",
    "changepoint_penalty=10.0", "macro_expansion_score=23", "macro_contraction_score=16",
    "half_life_sessions short=10 medium=60 (R4 'about')",
)


@dataclass
class AxisInputs:
    """One axis' inputs at one decision time, or the reason it cannot be built."""

    axis: str
    horizon: str | None
    available: bool
    reason: str = ""
    frame: pd.DataFrame | None = None  # model features, one row per session, causal
    returns: pd.Series | None = None  # the index return series used for state sorting
    input_refs: tuple[str, ...] = ()
    sessions: int = 0
    # Market sessions represented by one ``frame`` row (1 for daily rows, the return window for
    # non-overlapping multi-session returns). Validation converts session-denominated windows
    # and rates through this so a five-session row is never counted as one session.
    cadence_sessions: int = 1


def _unavailable(axis: str, horizon: str | None, reason: str, refs: Iterable[str] = ()) -> AxisInputs:
    return AxisInputs(axis=axis, horizon=horizon, available=False, reason=reason, input_refs=tuple(sorted(set(refs))))


def _day(value: Any) -> date:
    return parse_time(value).date()


def read_series(observations: Sequence[Mapping[str, Any]], dataset: str, field_name: str, *,
                decision_time: Any, entity: str | None = None) -> pd.Series:
    """Governed point-in-time read as a float series indexed by event date.

    Non-finite or non-numeric values make the read fail closed (the whole series is empty and
    the caller reports the input as missing); nothing is dropped silently.
    """
    rows = read_feature_series(observations, dataset, field_name, decision_time=decision_time, entity=entity)
    values: dict[pd.Timestamp, float] = {}
    for row in rows:
        value = row.get("value")
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
            return pd.Series(dtype=float)
        values[pd.Timestamp(_day(row["event_time"]))] = float(value)
    return pd.Series(values, dtype=float).sort_index()


def _ref(dataset: str, field_name: str, entity: str | None = None) -> str:
    return f"feature://{dataset}/{field_name}" + (f"?entity={entity}" if entity else "")


def _ewm_downside_deviation(returns: pd.Series, half_life: int) -> pd.Series:
    downside = returns.clip(upper=0.0)
    return np.sqrt((downside ** 2).ewm(halflife=half_life, min_periods=half_life).mean())


def _zscore_trailing(series: pd.Series, window: int) -> pd.Series:
    """Trailing standardisation: uses only the preceding ``window`` sessions and the current one."""
    mean = series.rolling(window, min_periods=window // 2).mean()
    std = series.rolling(window, min_periods=window // 2).std()
    return (series - mean) / std.replace(0.0, np.nan)


def index_returns(observations: Sequence[Mapping[str, Any]], *, decision_time: Any,
                  config: RegimeConfig, entity: str = TAIEX_ENTITY) -> tuple[pd.Series | None, str, list[str]]:
    close = read_series(observations, "tw_index_daily", "close", decision_time=decision_time, entity=entity)
    refs = [_ref("tw_index_daily", "close", entity)]
    if close.empty:
        return None, "tw_index_daily.close_missing", refs
    if not (close > 0).all():
        return None, "tw_index_daily.close_not_positive", refs
    # Only a floor needed to fit anything at all. The 10-year training minimum (R11) is a validation
    # and approval gate, so a short history still yields a candidate that is never approved.
    if len(close) < config.min_input_sessions:
        return None, f"tw_index_daily.close_history_short:{len(close)}<{config.min_input_sessions}", refs
    returns = np.log(close).diff().dropna()
    return returns, "", refs


def build_volatility_inputs(observations: Sequence[Mapping[str, Any]], *, decision_time: Any, horizon: str,
                            config: RegimeConfig | None = None, entity: str = TAIEX_ENTITY) -> AxisInputs:
    """Volatility axis: TAIEX returns (the Taiwan VIX joins only when archived history exists)."""
    config = config or RegimeConfig()
    returns, reason, refs = index_returns(observations, decision_time=decision_time, config=config, entity=entity)
    if returns is None:
        return _unavailable("volatility", horizon, reason, refs)
    window = int(config.volatility_return_window[horizon])
    if window > 1:
        # Non-overlapping window returns, scaled to a daily unit; anchored from the first row so
        # the sampling grid never depends on the decision date.
        grouped = returns.groupby(np.arange(len(returns)) // window)
        sampled = grouped.sum()[grouped.size() == window] / math.sqrt(window)
        ends = returns.index[np.arange(window - 1, len(returns), window)][: len(sampled)]
        series = pd.Series(sampled.to_numpy(), index=ends)
    else:
        series = returns
    frame = pd.DataFrame({"return_pct": series * 100.0})
    return AxisInputs("volatility", horizon, True, frame=frame, returns=returns, input_refs=tuple(refs),
                      sessions=len(frame), cadence_sessions=max(window, 1))


def _market_series(observations, dataset, field_name, decision_time, refs, entity=None):
    series = read_series(observations, dataset, field_name, decision_time=decision_time, entity=entity)
    refs.append(_ref(dataset, field_name, entity))
    return series


def _breadth_ratio(observations, decision_time, refs, group="whole_market") -> pd.Series:
    adv = _market_series(observations, "tw_market_breadth_daily", f"{group}_advancers", decision_time, refs, "TW")
    dec = _market_series(observations, "tw_market_breadth_daily", f"{group}_decliners", decision_time, refs, "TW")
    if adv.empty or dec.empty:
        return pd.Series(dtype=float)
    both = pd.concat([adv, dec], axis=1, join="inner").dropna()
    total = both.sum(axis=1)
    return ((both.iloc[:, 0] - both.iloc[:, 1]) / total.replace(0.0, np.nan)).dropna()


def build_trend_inputs(observations: Sequence[Mapping[str, Any]], *, decision_time: Any, horizon: str,
                       config: RegimeConfig | None = None, entity: str = TAIEX_ENTITY) -> AxisInputs:
    """Trend axis: TAIEX returns at the horizon's half-life, downside deviation, and market breadth."""
    config = config or RegimeConfig()
    returns, reason, refs = index_returns(observations, decision_time=decision_time, config=config, entity=entity)
    if returns is None:
        return _unavailable("trend", horizon, reason, refs)
    refs = list(refs)
    breadth = _breadth_ratio(observations, decision_time, refs)
    if breadth.empty:
        return _unavailable("trend", horizon, "tw_market_breadth_daily.history_missing", refs)
    if len(breadth) < config.min_input_sessions:
        return _unavailable("trend", horizon, f"tw_market_breadth_daily.history_short:{len(breadth)}<{config.min_input_sessions}", refs)
    half = int(config.half_life_sessions[horizon])
    ewm_ret = returns.ewm(halflife=half, min_periods=half).mean()
    downside = _ewm_downside_deviation(returns, half)
    sortino = ewm_ret / downside.replace(0.0, np.nan)
    breadth_ewm = breadth.ewm(halflife=half, min_periods=half).mean()
    frame = pd.concat({"ewm_return": ewm_ret * 100.0, "downside_deviation": downside * 100.0,
                       "sortino": sortino, "breadth": breadth_ewm}, axis=1, join="inner").dropna()
    if len(frame) < config.min_input_sessions:
        return _unavailable("trend", horizon, f"trend_frame_short:{len(frame)}<{config.min_input_sessions}", refs)
    return AxisInputs("trend", horizon, True, frame=frame, returns=returns.reindex(frame.index),
                      input_refs=tuple(sorted(set(refs))), sessions=len(frame))


# Risk appetite inputs: (key, dataset, field, entity). Every one is required (R7: a missing input
# makes the axis unavailable); the catalogue names are the governed ones.
RISK_APPETITE_INPUTS: tuple[tuple[str, str, str, str | None], ...] = (
    ("foreign_net", "tw_market_institutional_flows", "foreign_net_shares", "TW"),
    ("trust_net", "tw_market_institutional_flows", "trust_net_shares", "TW"),
    ("dealer_net", "tw_market_institutional_flows", "dealer_net_shares", "TW"),
    ("margin_balance", "tw_market_margin_balances", "margin_balance", "TW"),
    ("tx_foreign_oi", "taifex_market_positions", "tx_foreign_net_open_interest", "TW"),
    ("put_call_oi", "taifex_market_put_call", "open_interest_ratio", "TW"),
)


def build_risk_appetite_inputs(observations: Sequence[Mapping[str, Any]], *, decision_time: Any, horizon: str,
                               config: RegimeConfig | None = None, entity: str = TAIEX_ENTITY) -> AxisInputs:
    """Risk-appetite axis: institutional flows, margin change, TAIFEX positions, put/call and breadth."""
    config = config or RegimeConfig()
    returns, reason, refs = index_returns(observations, decision_time=decision_time, config=config, entity=entity)
    if returns is None:
        return _unavailable("risk_appetite", horizon, reason, refs)
    refs = list(refs)
    half = int(config.half_life_sessions[horizon])
    window = max(half * 4, 40)
    parts: dict[str, pd.Series] = {}
    missing: list[str] = []
    for key, dataset, field_name, ent in RISK_APPETITE_INPUTS:
        series = _market_series(observations, dataset, field_name, decision_time, refs, ent)
        if series.empty:
            missing.append(f"{dataset}.{field_name}")
        elif len(series) < config.min_input_sessions:
            missing.append(f"{dataset}.{field_name}:short:{len(series)}<{config.min_input_sessions}")
        else:
            parts[key] = series
    breadth = _breadth_ratio(observations, decision_time, refs)
    if len(breadth) < config.min_input_sessions:
        missing.append("tw_market_breadth_daily.history")
    else:
        parts["breadth"] = breadth
    if missing:
        return _unavailable("risk_appetite", horizon, "inputs_missing:" + ",".join(missing), refs)
    flows = pd.concat([parts["foreign_net"], parts["trust_net"], parts["dealer_net"]], axis=1, join="inner").sum(axis=1)
    margin_change = parts["margin_balance"].pct_change()
    frame = pd.concat({
        "flow_z": _zscore_trailing(flows, window).ewm(halflife=half, min_periods=half).mean(),
        "margin_change": margin_change.ewm(halflife=half, min_periods=half).mean() * 100.0,
        "tx_foreign_oi_z": _zscore_trailing(parts["tx_foreign_oi"], window).ewm(halflife=half, min_periods=half).mean(),
        "put_call_z": _zscore_trailing(parts["put_call_oi"], window).ewm(halflife=half, min_periods=half).mean(),
        "breadth": parts["breadth"].ewm(halflife=half, min_periods=half).mean(),
    }, axis=1, join="inner").replace([np.inf, -np.inf], np.nan).dropna()
    if len(frame) < config.min_input_sessions:
        return _unavailable("risk_appetite", horizon, f"risk_appetite_frame_short:{len(frame)}<{config.min_input_sessions}", refs)
    return AxisInputs("risk_appetite", horizon, True, frame=frame, returns=returns.reindex(frame.index),
                      input_refs=tuple(sorted(set(refs))), sessions=len(frame))


def macro_state(monitoring_score: float, leading_index_change: float, config: RegimeConfig | None = None) -> str:
    """Rule over the NDC monitoring score and the leading index trend (R6). No model, no language model.

    - expansion: score at or above the expansion level and the leading index not falling
    - contraction: score at or below the contraction level
    - slowdown: everything else (including a high score with a falling leading index)
    """
    config = config or RegimeConfig()
    if monitoring_score <= config.macro_contraction_score:
        return "contraction"
    if monitoring_score >= config.macro_expansion_score and leading_index_change >= 0:
        return "expansion"
    return "slowdown"


@dataclass
class MacroSession:
    month: str
    state: str
    monitoring_score: float
    leading_index: float
    leading_index_change: float


def build_macro_inputs(observations: Sequence[Mapping[str, Any]], *, decision_time: Any,
                       config: RegimeConfig | None = None) -> tuple[list[MacroSession], AxisInputs]:
    """Macro axis: monthly rules. Returns the per-month states and the availability record."""
    config = config or RegimeConfig()
    refs = [_ref("tw_macro_ndc", "monitoring_score"), _ref("tw_macro_ndc", "leading_index")]
    score = read_series(observations, "tw_macro_ndc", "monitoring_score", decision_time=decision_time)
    leading = read_series(observations, "tw_macro_ndc", "leading_index", decision_time=decision_time)
    if score.empty or leading.empty:
        return [], _unavailable("macro", None, "tw_macro_ndc.history_missing", refs)
    both = pd.concat([score.rename("score"), leading.rename("leading")], axis=1, join="inner").dropna()
    both["change"] = both["leading"].diff()
    both = both.dropna()
    if both.empty:
        return [], _unavailable("macro", None, "tw_macro_ndc.history_short", refs)
    sessions = [MacroSession(idx.strftime("%Y-%m"), macro_state(float(r.score), float(r.change), config),
                             float(r.score), float(r.leading), float(r.change)) for idx, r in both.iterrows()]
    return sessions, AxisInputs("macro", None, True, input_refs=tuple(refs), sessions=len(sessions))


BUILDERS = {"volatility": build_volatility_inputs, "trend": build_trend_inputs,
            "risk_appetite": build_risk_appetite_inputs}


# ---------------------------------------------------------------------------
# Governed observation loading from the source-ingestion normalized store
# ---------------------------------------------------------------------------

import gzip  # noqa: E402
import json  # noqa: E402
import marshal  # noqa: E402
import os  # noqa: E402
import sys  # noqa: E402
from threading import Lock  # noqa: E402
from pathlib import Path  # noqa: E402

from services.source_ingestion.feature_catalogue import (  # noqa: E402
    MACRO_SERIES_MAP, FeatureCatalogueError, market_chip_observations, normalized_dataset_for,
    observations_from_row,
)

REGIME_INPUT_DATASETS: tuple[str, ...] = (
    "tw_index_daily", "tw_market_breadth_daily", "tw_market_institutional_flows",
    "tw_market_margin_balances", "taifex_market_positions", "taifex_market_put_call", "tw_macro_ndc",
)

# Full-market completeness rules for flow and margin are not yet defined; their files are never
# opened during load (neither normalized run files nor keyed partitions) and are recorded withheld.
WITHHELD_FULL_MARKET_DATASETS: Mapping[str, str] = {
    "tw_market_institutional_flows": "full_market_session_rule_not_defined",
    "tw_market_margin_balances": "full_market_session_rule_not_defined",
}

_TAIFEX_DEDUP_DATASETS: frozenset[str] = frozenset({"taifex_market_positions", "taifex_market_put_call"})

_NDC_MACRO_SERIES_FIELDS: Mapping[str, str] = {
    series_id: field_name
    for series_id, (ds, field_name) in MACRO_SERIES_MAP.items()
    if ds == "tw_macro_ndc"
}

_TAIFEX_INVESTOR_NAMES: Mapping[str, str] = {
    "外資及陸資": "foreign",
    "外資": "foreign",
    "投信": "trust",
    "自營商": "dealer",
    "foreign_investors": "foreign",
    "investment_trust": "trust",
    "dealers": "dealer",
}

_TAIFEX_NET_OI_KEYS: tuple[str, ...] = ("OpenInterest(Net)", "多空未平倉口數淨額", "NetOpenInterest", "net_oi")


@dataclass
class _TaifexDayState:
    by_entity: dict[tuple[str, ...], tuple[Any, dict[tuple[Any, ...], dict[str, Any]]]] = field(default_factory=dict)
    passthrough: list[dict[str, Any]] = field(default_factory=list)
    saw_future: bool = False


def _fold_taifex_row(
    state: _TaifexDayState,
    entity_key: tuple[str, ...] | None,
    val_sig: tuple[Any, ...],
    ingest_dt: Any,
    row: dict[str, Any],
) -> None:
    if entity_key is None:
        state.passthrough.append(row)
        return
    existing = state.by_entity.get(entity_key)
    if existing is None or ingest_dt > existing[0]:
        state.by_entity[entity_key] = (ingest_dt, {val_sig: row})
    elif ingest_dt == existing[0]:
        sig_map = existing[1]
        if val_sig not in sig_map and len(sig_map) < 2:
            sig_map[val_sig] = row


def _taifex_day_rows(state: _TaifexDayState) -> list[dict[str, Any]]:
    return [
        *state.passthrough,
        *(r for _, sig_map in state.by_entity.values() for r in sig_map.values()),
    ]


def _canonical_num(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _taifex_entity_and_signature(dataset: str, row: Mapping[str, Any], day: str) -> tuple[tuple[str, ...] | None, tuple[Any, ...]]:
    raw = row.get("raw_row")
    if dataset == "taifex_market_positions":
        contract = str(row.get("contract") or "").lower()
        investor = _TAIFEX_INVESTOR_NAMES.get(str(row.get("participant_group") or ""))
        if contract not in {"tx", "mtx"} or investor is None:
            return None, ()
        if isinstance(raw, Mapping):
            reported = next((raw[k] for k in _TAIFEX_NET_OI_KEYS if k in raw), None)
            sig = (row.get("dataset"), day, _canonical_num(row.get("net_open_interest")), _canonical_num(reported), True)
        else:
            sig = (row.get("dataset"), day, _canonical_num(row.get("net_open_interest")), None, False)
        return (contract, investor), sig
    if row.get("contract") != "TXO":
        return None, ()
    if isinstance(raw, Mapping):
        sig = (
            row.get("dataset"),
            day,
            _canonical_num(raw.get("PutCallVolumeRatio%")),
            _canonical_num(raw.get("PutCallOIRatio%")),
            True,
        )
    else:
        sig = (row.get("dataset"), day, None, None, False)
    return ("TXO",), sig


def _fold_series_observation(
    kept: dict[tuple[str, str, str, str], dict[Any, tuple[str, dict[str, Any]]]],
    obs: dict[str, Any],
    avail_dt: Any,
) -> None:
    """Record one non-chip observation per ``(key, available_time)`` without order-dependent
    deduplication; versions are emitted in ascending ``available_time`` order after all files are read."""
    ingest_str = str(obs.get("ingest_time") or "")
    key = (str(obs["dataset"]), str(obs["field"]), str(obs["entity"]), str(obs["event_time"]))
    by_avail = kept.setdefault(key, {})
    existing = by_avail.get(avail_dt)
    if existing is None or (ingest_str, obs["value"]) >= (existing[0], existing[1]["value"]):
        by_avail[avail_dt] = (ingest_str, obs)


def _compact_series_versions(
    by_avail: Mapping[Any, tuple[str, dict[str, Any]]],
) -> list[dict[str, Any]]:
    """Return one key's folded versions in ascending ``available_time`` order.

    All distinct ``available_time`` versions are kept (only exact same-timestamp duplicates
    are folded in ``_fold_series_observation``) so both earliest point-in-time availability
    and ``evaluator.input_digest(..., now)`` remain strictly causal for every ``now``.
    """
    return [by_avail[avail_dt][1] for avail_dt in sorted(by_avail)]


def missing_input_datasets(store_root: str | Path) -> list[str]:
    """Declared regime inputs whose physical normalized directory is absent under ``store_root``
    (resolved through the feature catalogue mapping and ``normalized_dataset_base``)."""
    from services.source_ingestion.market_data_storage import normalized_dataset_base

    root = Path(store_root)
    return [d for d in REGIME_INPUT_DATASETS if not normalized_dataset_base(root, normalized_dataset_for(d)).is_dir()]


def _file_metadata(path: Path, dataset: str) -> Iterable[dict[str, Any]]:
    opener = gzip.open if path.suffix == ".gz" else Path.open
    with opener(path, "rt", encoding="utf-8") as handle:  # type: ignore[operator]
        for line in handle:
            if dataset == "tw_macro_ndc" and "ndc_" not in line:
                continue
            if not line.strip():
                continue
            record = json.loads(line)
            if dataset == "tw_market_breadth_daily":
                for earlier in record.get("breadth_versions", ()):
                    yield earlier["metadata"]
            yield record.get("metadata") or {}


def _file_inputs(path: Path, dataset: str, note: dict[str, Any]) -> Iterable[dict[str, Any]]:
    """Stream only request-independent inputs. TAIFEX selection still needs both request cutoffs."""
    physical = normalized_dataset_for(dataset)
    for meta in _file_metadata(path, dataset):
        nrow = meta.get("normalized_row")
        if not isinstance(nrow, dict):
            continue
        if dataset == "tw_macro_ndc":
            series_id = str(nrow.get("series_id") or nrow.get("symbol") or "").strip()
            expected_field = _NDC_MACRO_SERIES_FIELDS.get(series_id)
            if expected_field is None or nrow.get("catalogue_dataset") not in (None, "", "tw_macro_ndc"):
                continue
            if nrow.get("field") not in (None, "", expected_field):
                continue
            nrow.setdefault("field", expected_field)
        note["rows"] += 1
        if dataset == "tw_index_daily":
            entity = str(nrow.get("series_id") or nrow.get("symbol") or "")
            if entity and entity != TAIEX_ENTITY:
                continue
        nrow.setdefault("available_time", meta.get("available_time"))
        nrow.setdefault("ingest_time", meta.get("ingest_time"))
        nrow.setdefault("dataset", meta.get("dataset") or physical)
        if dataset in _TAIFEX_DEDUP_DATASETS:
            yield nrow
            continue
        try:
            got = observations_from_row(dataset, nrow)
        except (FeatureCatalogueError, ValueError, KeyError) as exc:
            note.setdefault("error", f"{type(exc).__name__}:{exc}")
            continue
        for obs in got:
            if dataset != "tw_index_daily" or obs["field"] == "close":
                yield obs


def _input_paths(base: str) -> Iterable[str]:
    """One directory listing per level, in sorted Path order, without following directory links."""
    with os.scandir(base) as directory:
        entries = sorted(directory, key=lambda entry: entry.name)
    for entry in entries:
        if entry.is_dir(follow_symlinks=False):
            yield from _input_paths(entry.path)
        elif ".jsonl" in entry.name:
            yield entry.path


def _dataset_paths(base: Path, dataset: str) -> Iterable[str]:
    if dataset == "tw_market_breadth_daily":
        # The manifest is the commit point. Temp files and uncommitted
        # generations can coexist with the last good part during a write.
        for path in sorted((base / "_manifest").glob("date=*.json")):
            yield str(path)
    else:
        yield from _input_paths(str(base))


def _breadth_part(manifest_path: Path) -> str:
    from services.source_ingestion.daily_bars_store import keyed_dataset_store

    store = keyed_dataset_store(manifest_path.parents[3], "tw_market_breadth_daily")
    manifest = json.loads(manifest_path.read_bytes())
    # KeyedDatasetStore publishes a single gzip part per market date.
    part, = store.committed_part_paths(manifest)
    return str(part)


def _identity(path: str) -> tuple[int, ...]:
    st = os.stat(path)
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


@dataclass(frozen=True, slots=True)
class _FileInputs:
    identity: tuple[int, ...]
    rows: int
    error: str
    payload: tuple[bytes, ...]
    cost: int
    part: str | None = None
    part_identity: tuple[int, ...] | None = None


def _cache_row(dataset: str, row: dict[str, Any]) -> dict[str, Any]:
    if dataset not in _TAIFEX_DEDUP_DATASETS:
        return row  # Already a catalogue observation.
    # Preserve source validation and entity signatures without the rest of the adapter payload.
    keys = ("dataset", "date", "event_time", "available_time", "ingest_time", "contract",
            "participant_group", "net_open_interest", "raw_row")
    compact = {k: row[k] for k in keys if k in row}
    raw = row.get("raw_row")
    if isinstance(raw, dict):
        fields = (*_TAIFEX_NET_OI_KEYS, "PutCallVolumeRatio%", "PutCallOIRatio%")
        compact["raw_row"] = {k: raw[k] for k in fields if k in raw}
    return compact


class NormalizedFileCache:
    """Registry-local. Charge paths, payloads and a fixed allowance for each entry and its stat key."""

    MAX_BYTES = 40 * 1024 * 1024
    MAX_FILES = 32768

    def __init__(self) -> None:
        self._files: dict[str, dict[str, _FileInputs]] = {}
        self._lock = Lock()
        self._bytes = 0
        self._count = 0

    def read(self, dataset: str, base: Path, note: dict[str, Any]) -> Iterable[dict[str, Any]]:
        # Serialize scans so two cold callers cannot duplicate the fill or prune each other's files.
        with self._lock:
            paths = list(_dataset_paths(base, dataset)) if base.is_dir() else []
            files = self._files.setdefault(dataset, {})
            for key in files.keys() - set(paths):
                self._bytes -= files.pop(key).cost
                self._count -= 1
            for key in paths:
                identity = _identity(key)
                entry = files.get(key)
                if (entry is not None and entry.identity == identity
                        and (entry.part is None or _identity(entry.part) == entry.part_identity)):
                    note["rows"] += entry.rows
                    if entry.error:
                        note.setdefault("error", entry.error)
                    # Only bytes encoded here in this process are decoded. Every reader gets fresh
                    # dicts, including nested TAIFEX source data, without retaining JSON envelopes.
                    for encoded in entry.payload:
                        yield marshal.loads(encoded)
                    continue
                if entry is not None:
                    self._bytes -= files.pop(key).cost
                    self._count -= 1
                # Fixed allowance covers the dictionary slot, dataclass, tuple headers and stat fields.
                cost = sys.getsizeof(key) + 512
                local: dict[str, Any] = {"rows": 0}
                payload: list[bytes] | None = [] if self._count < self.MAX_FILES else None
                part = _breadth_part(Path(key)) if dataset == "tw_market_breadth_daily" else None
                part_identity = _identity(part) if part else None
                if part:
                    cost += sys.getsizeof(part) + 256
                for row in _file_inputs(Path(part or key), dataset, local):
                    if payload is not None:
                        encoded = marshal.dumps(_cache_row(dataset, row))
                        cost += sys.getsizeof(encoded) + 8  # bytes object and tuple slot
                        if self._bytes + cost <= self.MAX_BYTES:
                            payload.append(encoded)
                        else:
                            payload = None  # Keep streaming without retaining a partial file.
                    yield row
                note["rows"] += local["rows"]
                error = local.get("error", "")
                if error:
                    note.setdefault("error", error)
                cost += sys.getsizeof(error)
                if (payload is not None and self._bytes + cost <= self.MAX_BYTES and _identity(key) == identity
                        and (part is None or _identity(part) == part_identity)):
                    files[key] = _FileInputs(identity, local["rows"], error, tuple(payload), cost, part, part_identity)
                    self._bytes += cost
                    self._count += 1


# Lazily imported by Registry. No cache is populated in the fit process.
REGISTRY_FILE_CACHE = NormalizedFileCache()


def _normalized_rows(root: Path, logical_dataset: str, note: dict[str, Any],
                     cache: NormalizedFileCache | None) -> Iterable[dict[str, Any]]:
    from services.source_ingestion.market_data_storage import normalized_dataset_base

    dataset = normalized_dataset_for(logical_dataset)
    base = normalized_dataset_base(root, dataset)
    if cache is not None:
        yield from cache.read(logical_dataset, base, note)
    elif logical_dataset == "tw_market_breadth_daily":
        for key in _dataset_paths(base, logical_dataset):
            yield from _file_inputs(Path(_breadth_part(Path(key))), logical_dataset, note)
    elif base.is_dir():
        for path in sorted(base.rglob("*.jsonl*")):
            yield from _file_inputs(path, logical_dataset, note)


def load_governed_observations(
    store_root: str | Path,
    *,
    decision_time: Any = None,
    digest_time: Any = None,
    datasets: Sequence[str] | None = None,
    file_cache: NormalizedFileCache | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Read governed feature observations from the source-ingestion normalized store.

    Returns ``(observations, notes)``. ``notes`` records, per dataset, the rows read and any
    reason rows were withheld (incomplete market sessions, unconvertible rows). Nothing is
    inferred or filled: a withheld session simply has no observation.

    - Physical directories are resolved through the feature catalogue (``normalized_dataset_for``).
    - ``tw_macro_ndc`` reads only the three ``ndc_`` series from ``tw_macro_series``.
    - Non-TAIFEX datasets keep all folded versions at load so ``input_digest(..., now)`` sees
      revisions published after the evaluated session day; builders still filter by
      ``decision_time=session``.
    - ``decision_time`` and ``digest_time`` apply only to TAIFEX copy selection: TAIFEX positions
      and put/call keep the newest ``ingest_time`` per (session, entity) available at
      ``decision_time`` (same-``ingest_time`` conflicting values remain withheld), and when
      ``digest_time`` differs from ``decision_time`` also expose a newer changed (or earlier
      digest-visible) complete version for ``input_digest``.
    - ``tw_market_institutional_flows`` and ``tw_market_margin_balances`` are not opened and are
      recorded as withheld with reason ``full_market_session_rule_not_defined``.
    """
    root = Path(store_root)
    parsed_times: dict[str, Any] = {}

    def _parse_cached(raw: Any) -> Any:
        if isinstance(raw, str):
            hit = parsed_times.get(raw)
            if hit is not None:
                return hit
            dt = parse_time(raw)
            parsed_times[raw] = dt
            return dt
        return parse_time(raw)

    cutoff = parse_time(decision_time, end_of_day=True) if decision_time is not None else None
    digest_cutoff = parse_time(digest_time, end_of_day=True) if digest_time is not None else None
    if digest_cutoff is not None and (cutoff is None or digest_cutoff == cutoff):
        digest_cutoff = None
    observations: list[dict[str, Any]] = []
    notes: dict[str, Any] = {}
    selected_datasets = REGIME_INPUT_DATASETS if datasets is None else tuple(datasets)
    for dataset in selected_datasets:
        if dataset in WITHHELD_FULL_MARKET_DATASETS:
            reason = WITHHELD_FULL_MARKET_DATASETS[dataset]
            notes[dataset] = {
                "rows": 0,
                "observations": 0,
                "status": "withheld",
                "reason": reason,
                "withheld": {"dataset": reason},
            }
            continue
        note: dict[str, Any] = {"rows": 0, "observations": 0, "withheld": {}}
        if dataset in _TAIFEX_DEDUP_DATASETS:
            by_day: dict[str, _TaifexDayState] = {}
            by_day_digest: dict[str, _TaifexDayState] | None = {} if digest_cutoff is not None else None
            for row in _normalized_rows(root, dataset, note, file_cache):
                day = str(row.get("date") or row.get("event_time") or "")[:10]
                day_state = by_day.setdefault(day, _TaifexDayState())
                digest_state = by_day_digest.setdefault(day, _TaifexDayState()) if by_day_digest is not None else None
                raw_avail = row.get("available_time")
                raw_ingest = row.get("ingest_time")
                if not raw_avail or not raw_ingest:
                    day_state.passthrough.append(row)
                    if digest_state is not None:
                        digest_state.passthrough.append(row)
                    continue
                try:
                    avail_dt = _parse_cached(raw_avail)
                    ingest_dt = _parse_cached(raw_ingest)
                except (FeatureCatalogueError, ValueError, TypeError):
                    day_state.passthrough.append(row)
                    if digest_state is not None:
                        digest_state.passthrough.append(row)
                    continue
                eff_dt = max(avail_dt, ingest_dt)
                in_decision = cutoff is None or eff_dt <= cutoff
                in_digest = digest_state is not None and eff_dt <= digest_cutoff
                if not in_decision:
                    day_state.saw_future = True
                if not in_decision and not in_digest:
                    continue
                entity_key, val_sig = _taifex_entity_and_signature(dataset, row, day)
                if in_decision:
                    _fold_taifex_row(day_state, entity_key, val_sig, ingest_dt, row)
                if in_digest:
                    _fold_taifex_row(digest_state, entity_key, val_sig, ingest_dt, row)
            try:
                for day, day_state in sorted(by_day.items()):
                    day_rows = _taifex_day_rows(day_state)
                    decision_values: dict[str, float] = {}
                    if not day_rows and day_state.saw_future:
                        note["withheld"][day] = "not_available_at_decision_time"
                    else:
                        result = market_chip_observations(dataset, day_rows)
                        if result["status"] == "complete":
                            observations.extend(result["observations"])
                            note["observations"] += len(result["observations"])
                            decision_values = {o["field"]: o["value"] for o in result["observations"]}
                        else:
                            note["withheld"][day] = result["reason"]
                    if by_day_digest is not None:
                        digest_rows = _taifex_day_rows(by_day_digest[day])
                        if digest_rows and digest_rows != day_rows:
                            d_result = market_chip_observations(dataset, digest_rows)
                            if d_result["status"] == "complete":
                                for obs in d_result["observations"]:
                                    if (
                                        obs["field"] not in decision_values
                                        or obs["value"] != decision_values[obs["field"]]
                                        or digest_cutoff < cutoff
                                    ):
                                        observations.append(obs)
                                        note["observations"] += 1
            except (FeatureCatalogueError, ValueError, KeyError) as exc:
                note["error"] = f"{type(exc).__name__}:{exc}"
            finally:
                by_day.clear()
                if by_day_digest is not None:
                    by_day_digest.clear()
        else:
            kept: dict[tuple[str, str, str, str], dict[Any, tuple[str, dict[str, Any]]]] = {}
            for obs in _normalized_rows(root, dataset, note, file_cache):
                avail_dt = _parse_cached(obs["available_time"])
                _fold_series_observation(kept, obs, avail_dt)
            for by_avail in kept.values():
                for obs in _compact_series_versions(by_avail):
                    observations.append(obs)
                    note["observations"] += 1
            kept.clear()
        notes[dataset] = note
    return observations, notes
