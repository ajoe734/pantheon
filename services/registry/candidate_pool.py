"""Strategy-owned Taiwan screens shared by paper and research.

The feed supplies ``candidate_pool_market.v1``: a complete governed Taiwan
symbol map, source references, dated daily bars (including traded_value and
suspended), and timestamped catalogue features. A provisioned symbol list is
never a substitute for that market. Missing inputs exclude, never impute.
Industry grouping and demeaning require acquired, catalogued PIT classifications.
"""
from __future__ import annotations

import bisect
import contextlib
import contextvars
import copy
from datetime import date, datetime, time, timedelta
import hashlib
import json
import math
import re
from statistics import median
from typing import Any, Callable, Iterable, Mapping

from . import factor_rule as fr

CADENCES = ("daily", "weekly", "monthly", "quarterly")
MARKET_FEATURE_KEY = "candidate_pool_market"

# Shared with gate coverage and PIT history, so the same declared inputs select the filer pool.
GATE_MARKET_FUNDAMENTAL_FIELDS: dict[str, tuple[str, ...]] = {
    "tw_monthly_revenue": ("revenue", "mom", "yoy"),
    "tw_quarterly_statements": ("eps", "gross_margin", "operating_margin", "roe"),
}
GATE_MARKET_FUNDAMENTAL_DATASETS: frozenset[str] = frozenset(GATE_MARKET_FUNDAMENTAL_FIELDS)
# Finance and insurance statements carry no gross profit line: these fields do not apply to those companies.
FINANCE_NOT_APPLICABLE_FIELDS: frozenset[tuple[str, str]] = frozenset({
    ("tw_quarterly_statements", "gross_margin"), ("tw_quarterly_statements", "operating_margin"),
})


def missing_survivorship_attestations(market: Mapping[str, Any]) -> tuple[str, ...]:
    """Name coverage flags without the source owner's literal True attestation."""
    return tuple(flag for flag in ("includes_delisted", "includes_suspended")
                 if market.get(flag) is not True)


def market_survivorship_attested(market: Mapping[str, Any]) -> bool:
    """The pool's existing coverage rule, shared with dataset-level preflight."""
    return not missing_survivorship_attestations(market)


def digest(value: Any) -> str:
    return "sha256:" + hashlib.sha256(json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode()).hexdigest()


def canonical_symbol(symbol: str) -> str:
    if not isinstance(symbol, str):
        raise fr.FactorRuleValidationError("screen symbol must be a string")
    match = re.fullmatch(r"([0-9]{4,6}[A-Z]?)\.(TW|TWSE|TWO|TPEX)", symbol.upper())
    if not match:
        raise fr.FactorRuleValidationError(f"screen requires a Taiwan equity symbol: {symbol!r}")
    return match[1] + (".TW" if match[2] in {"TW", "TWSE"} else ".TWO")


def _param(node: Any, parameters: Mapping[str, Any], label: str, *, minimum: float = 0,
           integer: bool = False) -> float | int:
    if not isinstance(node, Mapping) or set(node) != {"const_param"}:
        raise fr.FactorRuleValidationError(f"screen {label} must be a const_param reference")
    value = parameters.get(node["const_param"])
    if not fr._is_number(value) or value < minimum or (integer and not fr._is_int(value)):
        raise fr.FactorRuleValidationError(f"screen {label} has an invalid parameter")
    return int(value) if integer else float(value)


def screen_param_names(screen: Mapping[str, Any]) -> set[str]:
    def walk(node: Any) -> set[str]:
        if isinstance(node, Mapping):
            if "const_param" in node:
                return {node["const_param"]}
            return set().union(*(walk(v) for v in node.values()))
        if isinstance(node, list):
            return set().union(*(walk(v) for v in node))
        return set()
    return walk(screen)


def validate_screen(screen: Any, inputs: Mapping[str, Any], parameters: Mapping[str, Any]) -> dict:
    if not isinstance(screen, Mapping) or set(screen) != {"version", "min_size", "eligibility", "steps"}:
        raise fr.FactorRuleValidationError("screen requires version, min_size, eligibility and steps")
    if screen["version"] != "candidate_screen.v1":
        raise fr.FactorRuleValidationError("unsupported screen version")
    if parameters.get("market") != "TW":
        raise fr.FactorRuleValidationError("screen market must be TW")
    _param(screen["min_size"], parameters, "min_size", minimum=1, integer=True)
    eligibility = screen["eligibility"]
    if not isinstance(eligibility, Mapping) or set(eligibility) != {
        "min_history_bars", "liquidity_window", "min_median_traded_value",
    }:
        raise fr.FactorRuleValidationError("screen eligibility has invalid keys")
    for key in ("min_history_bars", "liquidity_window"):
        _param(eligibility[key], parameters, key, minimum=1, integer=True)
    _param(eligibility["min_median_traded_value"], parameters, "min_median_traded_value")
    steps = screen["steps"]
    if not isinstance(steps, list) or not 1 <= len(steps) <= 16:
        raise fr.FactorRuleValidationError("screen steps must contain 1..16 steps")
    result = copy.deepcopy(dict(screen))
    for index, step in enumerate(result["steps"]):
        if not isinstance(step, dict):
            raise fr.FactorRuleValidationError("screen step must be an object")
        expected = {"kind", "expression", "refresh"}
        if step.get("kind") == "rank":
            expected |= {"side", "count"}
            if step.get("side") not in {"top", "bottom"}:
                raise fr.FactorRuleValidationError("screen rank side must be top/bottom")
            _param(step["count"], parameters, "rank count", minimum=1, integer=True)
        elif step.get("kind") != "filter":
            raise fr.FactorRuleValidationError("screen step kind must be filter/rank")
        if set(step) - {"group_by"} != expected or step.get("refresh") not in CADENCES:
            raise fr.FactorRuleValidationError("screen step keys or refresh cadence are invalid")
        expr = fr.parse_factor_expression(step["expression"], allow_literal_constants=False,
                                          allow_industry_neutralize=True)
        neutralize = expr.get("op") == "industry_neutralize"
        # Demean the latest per-member time-series value. Temporal operators
        # outside a cross-section require a different time-alignment contract.
        inner = expr["args"][0] if neutralize else expr
        fr.parse_factor_expression(inner, allow_literal_constants=False)
        if neutralize and step.get("group_by") is None:
            raise fr.FactorRuleValidationError("industry_neutralize requires governed group_by.industry_input")
        fr._validate_window_And_param_constraints(expr, parameters)
        step["expression"] = expr
        refs, _ = fr.collect_expression_refs_and_params(expr)
        if step.get("group_by") is not None:
            group = step["group_by"]
            if not isinstance(group, Mapping) or set(group) != {"industry_input"}:
                raise fr.FactorRuleValidationError("screen group_by requires industry_input")
            name = group["industry_input"]
            spec = inputs.get(name, {})
            if (spec.get("dataset"), spec.get("field")) != (
                "tw_industry_classification", "industry_code",
            ):
                raise fr.FactorRuleValidationError("screen grouping requires governed PIT industry classification")
            refs.add(name)
        if not refs or refs - inputs.keys():
            raise fr.FactorRuleValidationError("screen expressions must reference declared catalogue inputs")
        for name in sorted(refs):
            spec = inputs[name]
            definition = fr.get_feature_definition(spec["dataset"], spec["field"])
            if definition is None or definition.release_cadence is None:
                raise fr.FactorRuleValidationError(f"screen input {name} has no governed release cadence")
            if CADENCES.index(step["refresh"]) < CADENCES.index(definition.release_cadence):
                raise fr.FactorRuleValidationError(f"screen step {index} refresh outruns {name} release cadence")
    return result


def _day(value: Any) -> date:
    if value is None:
        raise fr.FactorRuleValidationError("screen requires decision_time")
    return fr._parse_timestamp_utc(value).astimezone(fr._TAIPEI_TZ).date()


def _cutoff(day: date) -> datetime:
    return datetime.combine(day, time.min, tzinfo=fr._TAIPEI_TZ) - timedelta(microseconds=1)


def _anchor(day: date, cadence: str) -> date:
    if cadence == "weekly":
        return day - timedelta(days=day.weekday())
    if cadence == "monthly":
        return day.replace(day=1)
    if cadence == "quarterly":
        return day.replace(month=((day.month - 1) // 3) * 3 + 1, day=1)
    return day


def _market(raw: Any) -> tuple[dict, dict[str, dict]]:
    if not isinstance(raw, Mapping) or raw.get("schema_version") != "candidate_pool_market.v1":
        raise fr.FactorRuleValidationError("screen requires candidate_pool_market.v1")
    source_refs = raw.get("source_refs")
    if (raw.get("scope") != "all_governed_tw" or not isinstance(source_refs, list)
            or not source_refs or not all(isinstance(s, str) and s.strip() for s in source_refs)):
        raise fr.FactorRuleValidationError("screen requires complete all_governed_tw market with source_refs")
    sessions = raw.get("trading_sessions")
    if (not isinstance(sessions, list) or not sessions
            or not all(isinstance(s, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", s) for s in sessions)
            or not raw.get("calendar_coverage_through")):
        raise fr.FactorRuleValidationError("screen requires a governed trading calendar and coverage date")
    try:
        for session in sessions:
            date.fromisoformat(session)
        date.fromisoformat(raw["calendar_coverage_through"])
    except (TypeError, ValueError) as exc:
        raise fr.FactorRuleValidationError("invalid screen trading calendar") from exc
    symbols = raw.get("symbols")
    if not isinstance(symbols, Mapping) or not symbols:
        raise fr.FactorRuleValidationError("screen market symbols are missing")
    normalized = {}
    for symbol, payload in symbols.items():
        key = canonical_symbol(symbol)
        if key in normalized or not isinstance(payload, Mapping):
            raise fr.FactorRuleValidationError("screen market has duplicate or invalid symbols")
        if payload.get("dataset") not in fr.PRICE_VOLUME_DATASETS - fr.INTRADAY_PRICE_VOLUME_DATASETS:
            raise fr.FactorRuleValidationError("screen boundary requires governed daily bars")
        normalized[key] = dict(payload)
    return dict(raw), normalized


def _visible_bars(payload: Mapping, cutoff: datetime) -> list[dict]:
    raw = payload.get("bars")
    if not isinstance(raw, list):
        raise fr.FactorRuleValidationError("missing_daily_bars")
    latest: dict[datetime, tuple[datetime, dict]] = {}
    for row in raw:
        if not isinstance(row, Mapping) or not row.get("event_time") or not row.get("available_time"):
            raise fr.FactorRuleValidationError("undated_daily_bars")
        event = fr._parse_timestamp_utc(row["event_time"])
        available = fr._parse_timestamp_utc(row["available_time"])
        if max(event, available) > cutoff:
            continue
        if event not in latest or available >= latest[event][0]:
            latest[event] = (available, dict(row))
    return [latest[event][1] for event in sorted(latest)]


class _BarIndex:
    """One symbol's bars, parsed and ordered once for a whole replay.

    ``error`` holds the first malformed-row error exactly as ``_visible_bars``
    raises it, on every query regardless of cutoff. A *simple* symbol (unique
    event times whose visibility times never run backwards in event order)
    answers each cutoff with a prefix found by bisection. Any other symbol
    (late revisions, out-of-order availability) is answered by a forward
    cursor per ``slot`` over the rows ordered by visibility time: bisection
    finds how many rows are visible, and only the newly visible rows are
    applied (keep-latest-version per event time), so no cutoff rescans history.
    """

    __slots__ = ("error", "rows", "triples", "keys", "simple", "event_days",
                 "bad_close", "fields", "arrays", "bad_values", "_order", "_order_keys", "_cursors")

    def __init__(self, payload: Mapping):
        self.error: fr.FactorRuleValidationError | None = None
        self.rows: list[dict] = []
        self.triples: list[tuple[datetime, datetime, dict]] = []
        self.keys: list[datetime] = []
        self.simple = False
        self.event_days: list[date] = []
        self.bad_close: list[int] = [0]
        self.fields: tuple[str, ...] | None = None
        self.arrays: dict[str, tuple[float, ...]] = {}
        self.bad_values: list[int] = [0]
        self._order: list[int] = []
        self._order_keys: list[datetime] = []
        self._cursors: dict[int, _Cursor] = {}
        raw = payload.get("bars")
        try:
            if not isinstance(raw, list):
                raise fr.FactorRuleValidationError("missing_daily_bars")
            for row in raw:
                if not isinstance(row, Mapping) or not row.get("event_time") or not row.get("available_time"):
                    raise fr.FactorRuleValidationError("undated_daily_bars")
                self.triples.append((fr._parse_timestamp_utc(row["event_time"]),
                                     fr._parse_timestamp_utc(row["available_time"]), dict(row)))
        except fr.FactorRuleValidationError as exc:
            self.error = exc
            self.triples = []
            return
        ordered = sorted(self.triples, key=lambda t: t[0])
        events = [t[0] for t in ordered]
        keys = [max(t[0], t[1]) for t in ordered]
        if (all(a < b for a, b in zip(events, events[1:]))
                and all(a <= b for a, b in zip(keys, keys[1:]))):
            self.simple = True
            self.keys = keys
            self.rows = [t[2] for t in ordered]
            self.event_days = [e.astimezone(fr._TAIPEI_TZ).date() for e in events]
            for row in self.rows:
                self.bad_close.append(self.bad_close[-1] + _close_bad(row))
            self.fields = _uniform_fields(self.rows)
            if self.fields is not None:
                for row in self.rows:
                    self.bad_values.append(self.bad_values[-1] + _values_bad(row, self.fields))
                self.arrays = {f: tuple(_as_float(r[f]) for r in self.rows) for f in self.fields}
        else:
            rows = [t[2] for t in self.triples]
            self.fields = _uniform_fields(rows)
            visibility = [max(t[0], t[1]) for t in self.triples]
            self._order = sorted(range(len(rows)), key=lambda i: (visibility[i], i))
            self._order_keys = [visibility[i] for i in self._order]

    def check(self) -> None:
        if self.error is not None:
            raise self.error

    def at(self, cutoff: datetime, slot: int = 0) -> "_Cursor | _Prefix":
        """The visible state at ``cutoff``: rows, event days, price arrays, bad-row counts and size."""
        if self.error is not None:
            raise self.error
        if self.simple:
            count = bisect.bisect_right(self.keys, cutoff)
            bad_values = self.bad_values[count] if self.fields is not None else 0
            return _Prefix(self.rows, self.event_days, self.arrays, self.bad_close[count],
                           bad_values, count)
        cursor = self._cursors.get(slot)
        if cursor is None:
            cursor = self._cursors[slot] = _Cursor(self)
        return cursor.advance(bisect.bisect_right(self._order_keys, cutoff))

    def visible(self, cutoff: datetime, slot: int = 0) -> list[dict]:
        state = self.at(cutoff, slot)
        return state.rows[:state.size]


def _close_bad(row: Mapping) -> int:
    return 0 if fr._is_number(row.get("close")) and row["close"] > 0 else 1


def _uniform_fields(rows: list[dict]) -> tuple[str, ...] | None:
    names = [{f for f in fr.BUILT_IN_PRICE_VOLUME_FIELDS if f in row} for row in rows]
    return tuple(sorted(names[0])) if names and all(n == names[0] for n in names) else None


def _values_bad(row: Mapping, fields: tuple[str, ...]) -> int:
    return 0 if all(fr._is_number(row[f]) for f in fields) else 1


def _as_float(value: Any) -> float:
    return float(value) if fr._is_number(value) else math.nan


class _Prefix:
    __slots__ = ("rows", "event_days", "arrays", "bad_close", "bad_values", "size")

    def __init__(self, rows, event_days, arrays, bad_close, bad_values, size):
        self.rows, self.event_days, self.arrays = rows, event_days, arrays
        self.bad_close, self.bad_values, self.size = bad_close, bad_values, size


class _Cursor:
    """Keep-latest-version view of one non-simple symbol, advanced forward by visibility time."""

    __slots__ = ("index", "applied", "latest", "events", "rows", "event_days", "arrays",
                 "bad_close", "bad_values", "size")

    def __init__(self, index: _BarIndex):
        self.index = index
        self._reset()

    def _reset(self) -> None:
        self.applied = 0
        self.latest: dict[datetime, datetime] = {}
        self.events: list[datetime] = []
        self.rows: list[dict] = []
        self.event_days: list[date] = []
        fields = self.index.fields
        self.arrays: dict[str, list[float]] = {f: [] for f in fields} if fields is not None else {}
        self.bad_close = 0
        self.bad_values = 0
        self.size = 0

    def advance(self, target: int) -> "_Cursor":
        if target < self.applied:
            self._reset()
        index, fields = self.index, self.index.fields
        for position in range(self.applied, target):
            event, available, row = index.triples[index._order[position]]
            seen = self.latest.get(event)
            if seen is not None and available < seen:
                continue
            self.latest[event] = available
            if seen is None:
                if not self.events or event > self.events[-1]:
                    at = len(self.events)
                    self.events.append(event)
                    self.rows.append(row)
                    self.event_days.append(event.astimezone(fr._TAIPEI_TZ).date())
                    for f in self.arrays:
                        self.arrays[f].append(_as_float(row[f]))
                else:
                    at = bisect.bisect_left(self.events, event)
                    self.events.insert(at, event)
                    self.rows.insert(at, row)
                    self.event_days.insert(at, event.astimezone(fr._TAIPEI_TZ).date())
                    for f in self.arrays:
                        self.arrays[f].insert(at, _as_float(row[f]))
                self.bad_close += _close_bad(row)
                if fields is not None:
                    self.bad_values += _values_bad(row, fields)
            else:
                at = bisect.bisect_left(self.events, event)
                old = self.rows[at]
                self.bad_close += _close_bad(row) - _close_bad(old)
                if fields is not None:
                    self.bad_values += _values_bad(row, fields) - _values_bad(old, fields)
                    for f in self.arrays:
                        self.arrays[f][at] = _as_float(row[f])
                self.rows[at] = row
        self.applied = target
        self.size = len(self.rows)
        return self


def _features(payload: Mapping, cutoff: datetime, bars: list[dict] | None = None) -> tuple[dict, list[float]]:
    if bars is None:
        bars = _visible_bars(payload, cutoff)
    features = dict(payload.get("features") or {})
    closes = []
    for field in fr.BUILT_IN_PRICE_VOLUME_FIELDS:
        observations = [
            {"event_time": row["event_time"], "available_time": row["available_time"], "value": row[field]}
            for row in bars if field in row
        ]
        if observations:
            features[field] = observations
            if field == "close":
                closes = [row["value"] for row in observations]
    return features, closes


def _effective_input_lag(spec: Mapping) -> tuple[str, int]:
    """Return ``(lag_unit, effective_lag)`` matching ``factor_rule.resolve_point_in_time_inputs``."""
    cat_def = fr.get_feature_definition(spec["dataset"], spec["field"])
    if cat_def is not None and cat_def.availability_lag_unit == "minutes":
        return (
            "minutes",
            max(int(spec.get("availability_lag_minutes", 0)), int(cat_def.min_availability_lag or 0)),
        )
    min_days = cat_def.min_availability_lag_days if cat_def is not None else 0
    return ("days", max(int(spec.get("availability_lag_days", 0)), min_days))


def _is_dated_observation_list(value: Any) -> bool:
    return isinstance(value, list) and bool(value) and all(
        isinstance(r, Mapping) and r.get("event_time") and r.get("available_time") for r in value
    )


def _lookup_raw_feature_with_source(
    features: Mapping[str, Any],
    *,
    name: str,
    dataset: str,
    field: str,
) -> tuple[str | None, Any | None]:
    """Mirror ``fr._lookup_raw_feature`` and report the winning source kind."""
    daily = dataset in fr._DAILY_PRICE_VOLUME_DATASETS
    alias = features.get(name)
    if not daily and alias is not None:
        if (
            name in _RESERVED_RAW_TRADE_KEYS
            or fr._FIELD_OWNER.get(name, dataset) != dataset
        ):
            alias = None
    if dataset in fr.PRICE_VOLUME_DATASETS and alias is not None:
        return ("alias", alias)
    for key in (f"{dataset}.{field}", f"{dataset}:{field}"):
        if features.get(key) is not None:
            return ("qualified", features[key])
    ds_entry = features.get(dataset)
    if isinstance(ds_entry, Mapping) and ds_entry.get(field) is not None:
        return ("qualified", ds_entry[field])
    if daily or (dataset == "TWSE_Normalized" and name == field and field in fr.BUILT_IN_PRICE_VOLUME_FIELDS):
        raw_field = features.get(field)
        return ("bare_field", raw_field) if raw_field is not None else (None, None)
    if alias is not None:
        return ("alias", alias)
    return (None, None)


def _dated_input_features(inputs: list, features: Mapping, cutoff: datetime) -> dict:
    # Screen inputs must be dated even when legacy per-symbol price evaluation
    # admits aligned arrays. No price/vwap/close fallback is used here.
    # Start from a clean dict so unfiltered raw keys (dataset.field, dataset:field,
    # nested dataset mappings, or colliding aliases) cannot leak through.
    result: dict[str, Any] = {}
    built_in_keys = fr.BUILT_IN_PRICE_VOLUME_FIELDS | _VWAP_FEATURE_KEYS
    for key in built_in_keys:
        if key not in features:
            continue
        raw_val = features[key]
        if _is_dated_observation_list(raw_val):
            result[key] = fr._latest_visible_versions(
                raw_val, availability_lag_days=0, decision_time=cutoff,
            )
        else:
            result[key] = raw_val
    shared_min_lags: dict[tuple[str, str, str], int] = {}
    resolved_specs: list[tuple[Mapping, str, list, str, int]] = []
    for spec in inputs:
        source_kind, rows = _lookup_raw_feature_with_source(
            features, name=spec["name"], dataset=spec["dataset"], field=spec["field"],
        )
        if source_kind is None or not _is_dated_observation_list(rows):
            raise fr.FactorRuleValidationError(f"missing_dated_input:{spec['name']}")
        lag_unit, eff_lag = _effective_input_lag(spec)
        if source_kind == "qualified":
            shared_key = (spec["dataset"], spec["field"], lag_unit)
            if shared_key not in shared_min_lags or eff_lag < shared_min_lags[shared_key]:
                shared_min_lags[shared_key] = eff_lag
        resolved_specs.append((spec, source_kind, rows, lag_unit, eff_lag))
    # Hide future and lag-invisible values before numeric validation, including
    # malformed future rows and late revisions of prices or fundamentals.
    for spec, source_kind, rows, lag_unit, eff_lag in resolved_specs:
        name, dataset, field = spec["name"], spec["dataset"], spec["field"]
        visible = fr._latest_visible_versions(
            rows, availability_lag_days=eff_lag, decision_time=cutoff, lag_unit=lag_unit,
        )
        if source_kind == "qualified":
            shared_lag = shared_min_lags[(dataset, field, lag_unit)]
            visible_shared = (
                visible
                if shared_lag == eff_lag
                else fr._latest_visible_versions(
                    rows, availability_lag_days=shared_lag, decision_time=cutoff, lag_unit=lag_unit,
                )
            )
            result[f"{dataset}.{field}"] = visible_shared
            if dataset in fr.PRICE_VOLUME_DATASETS or name not in built_in_keys:
                result[name] = visible
        else:
            if dataset in fr.PRICE_VOLUME_DATASETS or name not in built_in_keys:
                result[name] = visible
    return result


_MEMBER_SLOT = 1_000_000
_VWAP_FEATURE_KEYS = frozenset({"TradeValue", "trade_value", "TradeVolume", "trade_volume", "volume", "high", "low"})
_RESERVED_RAW_TRADE_KEYS = frozenset({"TradeValue", "trade_value", "TradeVolume", "trade_volume"})
_FEATURE_INDEX_LIMIT = 4096


def _feature_lookup_keys(inputs: list) -> set[str]:
    """Every payload feature key the general path could read for these inputs (anything else is inert)."""
    keys = set(fr.BUILT_IN_PRICE_VOLUME_FIELDS) | _VWAP_FEATURE_KEYS
    for spec in inputs:
        name, dataset, field = spec["name"], spec["dataset"], spec["field"]
        keys.update((name, f"{dataset}.{field}", f"{dataset}:{field}", dataset, field))
    return keys


class _FeaturePrefix:
    __slots__ = ("rows", "values", "bad_count", "size", "last_obs")

    def __init__(self, rows, values, bad_count, size, last_obs):
        self.rows, self.values = rows, values
        self.bad_count, self.size, self.last_obs = bad_count, size, last_obs


class _FeatureCursor:
    """Keep-latest-version view of one non-simple feature series, advanced by visibility time."""

    __slots__ = ("index", "applied", "latest", "keys", "rows", "values", "bad_flags", "bad_count", "size")

    def __init__(self, index: "_FeatureIndex"):
        self.index = index
        self._reset()

    def _reset(self) -> None:
        self.applied = 0
        self.latest: dict[tuple[Any, datetime], tuple[datetime, str, int]] = {}
        self.keys: list[tuple[datetime, str]] = []
        self.rows: list[Mapping[str, Any]] = []
        self.values: list[float] = []
        self.bad_flags: list[int] = []
        self.bad_count = 0
        self.size = 0

    def advance(self, target: int) -> "_FeaturePrefix":
        if target < self.applied:
            self._reset()
        index = self.index
        for position in range(self.applied, target):
            orig_idx = index._order[position]
            vis_dt, event_dt, avail_dt, entity, entity_str, ingest_str, fval, is_bad, obs = (
                index.entries[orig_idx]
            )
            del vis_dt
            lkey = (entity, event_dt)
            rank = (avail_dt, ingest_str, orig_idx)
            seen = self.latest.get(lkey)
            if seen is not None and rank < seen:
                continue
            self.latest[lkey] = rank
            skey = (event_dt, entity_str)
            if seen is None:
                if not self.keys or skey > self.keys[-1]:
                    self.keys.append(skey)
                    self.rows.append(obs)
                    self.values.append(fval)
                    self.bad_flags.append(is_bad)
                else:
                    at = bisect.bisect_left(self.keys, skey)
                    self.keys.insert(at, skey)
                    self.rows.insert(at, obs)
                    self.values.insert(at, fval)
                    self.bad_flags.insert(at, is_bad)
                self.bad_count += is_bad
            else:
                at = bisect.bisect_left(self.keys, skey)
                self.bad_count += is_bad - self.bad_flags[at]
                self.rows[at] = obs
                self.values[at] = fval
                self.bad_flags[at] = is_bad
        self.applied = target
        self.size = len(self.rows)
        last_obs = self.rows[-1] if self.size else None
        return _FeaturePrefix(self.rows, self.values, self.bad_count, self.size, last_obs)


class _FeatureIndex:
    """One non-price feature series, parsed and visibility-ordered once for a ScreenReplay.

    Mirrors ``fr._latest_visible_versions`` semantics. Any malformed/undated row,
    unparseable timestamp, or entity None/"" collision sets ``fallback = True``
    so the caller takes the unchanged general path with identical error wording.
    """

    __slots__ = (
        "_source", "fallback", "simple", "entries", "vis_keys", "rows", "values",
        "bad_prefix", "_order", "_order_keys", "_cursors",
    )

    def __init__(self, rows: list, lag_days: int, lag_unit: str):
        self._source = rows
        self.fallback = False
        self.simple = False
        self.entries: list[tuple[datetime, datetime, datetime, Any, str, str, float, int, Mapping[str, Any]]] = []
        self.vis_keys: list[datetime] = []
        self.rows: list[Mapping[str, Any]] = []
        self.values: tuple[float, ...] = ()
        self.bad_prefix: list[int] = [0]
        self._order: list[int] = []
        self._order_keys: list[datetime] = []
        self._cursors: dict[int, _FeatureCursor] = {}

        if not rows:
            self.fallback = True
            return
        entity_by_str: dict[str, Any] = {}
        try:
            for obs in rows:
                if not isinstance(obs, Mapping) or not obs.get("event_time") or not obs.get("available_time"):
                    self.fallback = True
                    return
                event_dt = fr._timestamp_utc(obs["event_time"])
                avail_dt = fr._timestamp_utc(obs["available_time"])
                row_lag = obs.get("availability_lag_days")
                lag = max(
                    int(lag_days),
                    row_lag if isinstance(row_lag, int) and not isinstance(row_lag, bool) else 0,
                )
                lag_delta = timedelta(minutes=lag) if lag_unit == "minutes" else timedelta(days=lag)
                vis_dt = max(avail_dt, event_dt + lag_delta)
                raw_val = obs.get("value")
                is_bad = 0 if fr._is_number(raw_val) else 1
                fval = float(raw_val) if not is_bad else math.nan
                entity = obs.get("entity")
                entity_str = str(entity or "")
                if entity_str in entity_by_str and entity_by_str[entity_str] != entity:
                    self.fallback = True
                    return
                entity_by_str[entity_str] = entity
                ingest_str = str(obs.get("ingest_time") or "")
                self.entries.append((vis_dt, event_dt, avail_dt, entity, entity_str, ingest_str, fval, is_bad, obs))
        except fr.FactorRuleValidationError:
            self.fallback = True
            self.entries = []
            return

        ordered = sorted(self.entries, key=lambda e: (e[1], e[4]))
        skeys = [(e[1], e[4]) for e in ordered]
        vkeys = [e[0] for e in ordered]
        if (
            all(a < b for a, b in zip(skeys, skeys[1:]))
            and all(a <= b for a, b in zip(vkeys, vkeys[1:]))
        ):
            self.simple = True
            self.vis_keys = vkeys
            self.rows = [e[8] for e in ordered]
            self.values = tuple(e[6] for e in ordered)
            for e in ordered:
                self.bad_prefix.append(self.bad_prefix[-1] + e[7])
        else:
            self._order = sorted(range(len(self.entries)), key=lambda i: (self.entries[i][0], i))
            self._order_keys = [self.entries[i][0] for i in self._order]

    def at(self, cutoff: datetime, slot: int = 0) -> _FeaturePrefix:
        if self.simple:
            count = bisect.bisect_right(self.vis_keys, cutoff)
            last_obs = self.rows[count - 1] if count else None
            return _FeaturePrefix(self.rows, self.values, self.bad_prefix[count], count, last_obs)
        cursor = self._cursors.get(slot)
        if cursor is None:
            cursor = self._cursors[slot] = _FeatureCursor(self)
        return cursor.advance(bisect.bisect_right(self._order_keys, cutoff))


class _ReuseState:
    """What one evaluation may reuse across its replays of the same artifact and market.

    Only values that do not depend on the replayed position: the validated rule, the member
    artifacts, each session's candidate pool snapshot, and each member's rule values for a symbol
    and session (``fr.RuleEvalReuse``). Held by ``screen_reuse_scope`` and dropped with it.
    """

    def __init__(self, artifact: Mapping, market: Mapping):
        self.artifact = artifact
        self.market = market
        self.validated: dict | None = None
        self.members: dict[str, tuple[dict, set[str]]] = {}
        self.lookbacks: dict[int, int | None] = {}
        self.snapshots: dict[date, dict] = {}
        self.rules = fr.RuleEvalReuse()


_REUSE_SCOPE: contextvars.ContextVar[list[_ReuseState] | None] = contextvars.ContextVar(
    "screen_reuse_scope", default=None)


@contextlib.contextmanager
def screen_reuse_scope():
    """Scope inside which replays of an equal artifact and market share position-independent work.

    Nested use joins the outer scope. Nothing outlives the ``with`` block (no file, table or
    cross-evaluation state).
    """
    if _REUSE_SCOPE.get() is not None:
        yield
        return
    token = _REUSE_SCOPE.set([])
    try:
        yield
    finally:
        _REUSE_SCOPE.reset(token)


def _reuse_state(artifact: Mapping, market: Mapping) -> _ReuseState:
    states = _REUSE_SCOPE.get()
    if states is None:
        return _ReuseState(artifact, market)
    for state in states:
        if (state.artifact is artifact or state.artifact == artifact) and (
                state.market is market or state.market == market):
            return state
    state = _ReuseState(artifact, market)
    states.append(state)
    return state


class ScreenReplay:
    """One market's screen over many decision days, indexed once.

    Every bar of every symbol is parsed and point-in-time indexed when first
    needed; each decision day then finds its visible prefix by bisection, and
    boundary/stage results are reused for the same cutoff/anchor. The object
    holds at most one market's derived index and is dropped by its caller; it
    is never cached across replays. ``None`` for the replay argument of the
    helpers below is the unindexed per-day reference path.
    """

    def __init__(self, artifact: Mapping, market: Mapping):
        self.artifact = artifact
        self.market = market
        self._market_parsed: tuple[dict, dict[str, dict]] | None = None
        self._state = _reuse_state(artifact, market)
        self._indexes: dict[int, _BarIndex] = {}
        self._feature_indexes: dict[tuple[int, int, str], _FeatureIndex] = {}
        self._boundary: dict[date, tuple[set[str], dict[str, str]]] = {}
        self._stages: dict[tuple[int, date], tuple[set[str], dict[str, str], list[dict]]] = {}
        self._sessions: list[date] | None = None
        self._timestamps: dict[tuple[str, bool], datetime] = {}

    def parsed_market(self) -> tuple[dict, dict[str, dict]]:
        if self._market_parsed is None:
            self._market_parsed = _market(self.market)
        return self._market_parsed

    def validated(self) -> dict:
        state = self._state
        if state.validated is None:
            state.validated = fr.validate_factor_rule_logic(
                self.artifact["strategy_logic"], self.artifact["parameters"],
                self.artifact.get("mutation_surface"))
        return state.validated

    def sessions_before(self, on: date) -> date | None:
        if self._sessions is None:
            raw, _ = self.parsed_market()
            self._sessions = sorted(date.fromisoformat(s) for s in raw["trading_sessions"])
        position = bisect.bisect_left(self._sessions, on)
        return self._sessions[position - 1] if position else None

    def index(self, payload: Mapping) -> _BarIndex:
        key = id(payload.get("bars"))
        found = self._indexes.get(key)
        if found is None:
            found = self._indexes[key] = _BarIndex(payload)
        return found

    def feature_index(self, rows: list, lag_days: int, lag_unit: str) -> _FeatureIndex:
        key = (id(rows), lag_days, lag_unit)
        found = self._feature_indexes.get(key)
        if found is not None and found._source is rows:
            return found
        idx = _FeatureIndex(rows, lag_days, lag_unit)
        if len(self._feature_indexes) < _FEATURE_INDEX_LIMIT:
            self._feature_indexes[key] = idx
        return idx

    def visible(self, payload: Mapping, cutoff: datetime, slot: int = 0) -> list[dict]:
        return self.index(payload).visible(cutoff, slot)

    def member_lookback(self, member: Mapping) -> int | None:
        """Trailing bars that decide the member rules' latest value (None: use all history)."""
        key = id(member)
        lookbacks = self._state.lookbacks
        if key not in lookbacks:
            logic, parameters = member["strategy_logic"], member["parameters"]
            signal = fr.trailing_bars_required(logic["signal"], parameters)
            nodes = [logic["strength"], *logic["entry"].values(), *logic["exit"].values()]
            parts = [signal] + [fr.trailing_bars_required(n, parameters, signal_bars=signal)
                                for n in nodes if isinstance(n, Mapping)]
            lookbacks[key] = None if any(p is None for p in parts) else max(parts)
        return lookbacks[key]

    def views(self, decision_time: Any, *, positions: Mapping[str, Mapping] | None = None) -> dict[str, dict]:
        with fr.timestamp_memo(self._timestamps):
            return self._views(decision_time, positions)

    def _views(self, decision_time: Any, positions: Mapping[str, Mapping] | None) -> dict[str, dict]:
        snapshot = build_candidate_pool_snapshot(self.artifact, self.market, decision_time, replay=self)
        _, symbols = self.parsed_market()
        positions = {canonical_symbol(s): p for s, p in (positions or {}).items()}
        keys = set(symbols) | positions.keys()
        return {s: _member_view(
            self.artifact, symbols, snapshot, s, decision_time,
            positions.get(s, {}).get("current_direction"), positions.get(s, {}).get("holding_bars"),
            replay=self,
        ) for s in sorted(keys)}

    def view(self, symbol: str, decision_time: Any, *, current_direction: str | None = None,
             holding_bars: int | None = None) -> dict:
        with fr.timestamp_memo(self._timestamps):
            return self._view(symbol, decision_time, current_direction, holding_bars)

    def _view(self, symbol: str, decision_time: Any, current_direction: str | None,
              holding_bars: int | None) -> dict:
        snapshot = build_candidate_pool_snapshot(self.artifact, self.market, decision_time, replay=self)
        _, symbols = self.parsed_market()
        return _member_view(self.artifact, symbols, snapshot, symbol, decision_time,
                            current_direction, holding_bars, replay=self)

    def _step_env_and_witness(
        self, payload: Mapping, inputs: list, cutoff: datetime,
        lookback: int | None = None, slot: int = 0,
    ) -> tuple[dict | None, dict]:
        """Point-in-time input environment and governed witness features, or ``(None, {})``."""
        extra = payload.get("features")
        if extra is not None and not isinstance(extra, Mapping):
            return None, {}
        extra_map: Mapping[str, Any] = extra or {}
        if extra_map.keys() & _RESERVED_RAW_TRADE_KEYS:
            return None, {}
        index = self.index(payload)
        if index.error is not None or index.fields is None:
            return None, {}
        state = index.at(cutoff, slot)
        count = state.size
        fields = index.fields
        field_set = set(fields)
        if count == 0 or "close" not in field_set or state.bad_values:
            return None, {}
        # A built-in price key in extra_map outside the uniform bar columns
        # could override or feed VWAP derivation on the general path.
        if extra_map.keys() & (fr.BUILT_IN_PRICE_VOLUME_FIELDS - field_set):
            return None, {}
        resolved: dict[str, str] = {}
        non_price_views: dict[str, tuple[float, ...]] = {}
        witness_features: dict[str, list[Mapping[str, Any]]] = {}
        for spec in inputs:
            name, dataset, field = spec["name"], spec["dataset"], spec["field"]
            if dataset in fr.INTRADAY_PRICE_VOLUME_DATASETS:
                return None, {}
            definition = fr.get_feature_definition(dataset, field)
            if dataset in fr._DAILY_PRICE_VOLUME_DATASETS:
                if dataset in field_set:
                    return None, {}
                lag = int(spec.get("availability_lag_days", 0))
                if definition is not None:
                    if definition.availability_lag_unit == "minutes":
                        return None, {}
                    lag = max(lag, definition.min_availability_lag_days)
                if lag != 0:
                    return None, {}
                override_keys = {name, f"{dataset}.{field}", f"{dataset}:{field}", dataset} - field_set
                if extra_map.keys() & override_keys:
                    return None, {}
                source = name if name in field_set else (field if field in field_set else None)
                if source is None:
                    return None, {}
                resolved[name] = source
            else:
                if definition is None or definition.availability_lag_unit == "minutes":
                    return None, {}
                raw_lag = spec.get("availability_lag_days", 0)
                if isinstance(raw_lag, bool) or not isinstance(raw_lag, int) or raw_lag < 0:
                    return None, {}
                lag = max(raw_lag, definition.min_availability_lag_days)
                source_kind, raw_rows = _lookup_raw_feature_with_source(
                    extra_map, name=name, dataset=dataset, field=field,
                )
                if source_kind is None or not isinstance(raw_rows, list) or not raw_rows:
                    return None, {}
                fidx = self.feature_index(raw_rows, lag, "days")
                if fidx.fallback:
                    return None, {}
                fstate = fidx.at(cutoff, slot)
                if fstate.size == 0 or fstate.bad_count or fstate.last_obs is None:
                    return None, {}
                ffirst = 0 if lookback is None else max(0, fstate.size - lookback)
                non_price_views[name] = fr.FloatSeries(fstate.values[ffirst:fstate.size])
                witness_key = name if source_kind == "alias" else f"{dataset}.{field}"
                witness_features[witness_key] = [fstate.last_obs]
        first = 0 if lookback is None else max(0, count - lookback)
        views = {f: fr.FloatSeries(state.arrays[f][first:count]) for f in fields}
        # Names a daily spec declares shadow built-in feature keys, as in resolve_point_in_time_inputs.
        keyed = {**{f: f for f in fields}, **resolved}
        if keyed.keys() & _RESERVED_RAW_TRADE_KEYS:
            return None, {}
        env: dict[str, tuple[float, ...]] = {"close": views["close"]}
        for pv in fr.BUILT_IN_PRICE_VOLUME_FIELDS:
            if pv == "close":
                continue
            if pv in keyed:
                env[pv] = views[keyed[pv]]
            elif pv == "vwap":
                if "high" in keyed and "low" in keyed:
                    env["vwap"] = fr.FloatSeries((h + l + c) / 3.0 for h, l, c in zip(
                        views[keyed["high"]], views[keyed["low"]], env["close"]))
                else:
                    env["vwap"] = env["close"]
        for name, source in resolved.items():
            env[name] = views[source]
        for name, series in non_price_views.items():
            env[name] = series
        return env, witness_features

    def step_env(self, payload: Mapping, inputs: list, cutoff: datetime,
                 lookback: int | None = None, slot: int = 0) -> dict | None:
        """The point-in-time input environment of one symbol, or None for the general path.

        Plain daily-bar payloads and indexed timestamped catalogue features qualify;
        malformed, undated, intraday, uncatalogued, or empty/missing inputs fall back
        to the unchanged general path so errors read identically.
        """
        return self._step_env_and_witness(payload, inputs, cutoff, lookback, slot)[0]


def _visible(payload: Mapping, cutoff: datetime, replay: ScreenReplay | None, slot: int = 0) -> list[dict]:
    return _visible_bars(payload, cutoff) if replay is None else replay.visible(payload, cutoff, slot)


def _step_value(step: Mapping, logic: Mapping, payload: Mapping, parameters: Mapping,
                cutoff: datetime, replay: ScreenReplay | None = None, slot: int = 0) -> tuple[float, float | None]:
    refs, _ = fr.collect_expression_refs_and_params(step["expression"])
    group = (step.get("group_by") or {}).get("industry_input")
    needed = refs | ({group} if group else set())
    inputs = [i for i in logic["inputs"] if i["name"] in needed]
    expression = step["expression"]
    if expression.get("op") == "industry_neutralize":
        expression = expression["args"][0]
    env = None
    if replay is not None:
        replay.index(payload).check()
        env = replay.step_env(payload, inputs, cutoff,
                              fr.trailing_bars_required(expression, parameters) if not group else None, slot)
    if env is None:
        features, closes = _features(payload, cutoff, _visible(payload, cutoff, replay, slot))
        features = _dated_input_features(inputs, features, cutoff)
        env = fr.resolve_point_in_time_inputs({"inputs": inputs}, closes, features=features, decision_time=cutoff)
    score = fr.evaluate_factor_expression(expression, env, parameters)
    industry = env[group][-1] if group else None
    return score, industry


def build_candidate_pool_snapshot(artifact: Mapping, market: Mapping, decision_time: Any,
                                  *, replay: ScreenReplay | None = None) -> dict:
    """Compute a deterministic, daily snapshot without mutable cadence caches.

    Each stage evaluates its prefix at its own calendar anchor. Later stages
    therefore cannot accidentally refresh a monthly parent daily. Daily safety
    eligibility still removes suspended/illiquid/stale names between refreshes.
    """
    logic = artifact["strategy_logic"]
    parameters = artifact["parameters"]
    validated = (replay.validated() if replay is not None else
                 fr.validate_factor_rule_logic(logic, parameters, artifact.get("mutation_surface")))
    screen = validated["screen"]
    raw, symbols = replay.parsed_market() if replay is not None else _market(market)
    day = _day(decision_time)
    if date.fromisoformat(raw["calendar_coverage_through"]) < day:
        raise fr.FactorRuleValidationError("screen trading calendar does not cover decision day")
    if replay is not None and day in replay._state.snapshots:
        # A session's pool reads the artifact and market only, never a replayed position.
        return replay._state.snapshots[day]
    eligibility = screen["eligibility"]
    history = _param(eligibility["min_history_bars"], parameters, "history", integer=True)
    window = _param(eligibility["liquidity_window"], parameters, "liquidity", integer=True)
    min_value = _param(eligibility["min_median_traded_value"], parameters, "liquidity value")
    memo = replay._stages if replay is not None else {}
    excluded_reasons: dict[str, str] = {}
    universe = raw.get("fundamental_universe") or {}
    if any((item["dataset"], item["field"]) in FINANCE_NOT_APPLICABLE_FIELDS for item in validated["inputs"]):
        excluded_reasons.update((s, "fundamentals_not_applicable") for s in universe.get("finance", ()))
    if any(item["dataset"] in GATE_MARKET_FUNDAMENTAL_DATASETS for item in validated["inputs"]):
        excluded_reasons.update((s, "fundamentals_non_filer") for s in universe.get("non_filers", ()))
    pool_symbols = ({s: p for s, p in symbols.items() if s not in excluded_reasons} if excluded_reasons else symbols)

    def boundary(on: date) -> tuple[set[str], dict[str, str]]:
        if replay is not None and on in replay._boundary:
            members, reasons = replay._boundary[on]
            return set(members), dict(reasons)
        cutoff = _cutoff(on)
        all_bars = {}
        reasons = {s: excluded_reasons[s] for s in symbols if s in excluded_reasons}
        for symbol, payload in pool_symbols.items():
            try:
                if replay is None:
                    bars = _visible_bars(payload, cutoff)
                    all_bars[symbol] = (bars, len(bars), None)
                else:
                    state = replay.index(payload).at(cutoff, 0)
                    all_bars[symbol] = (state.rows, state.size, state)
            except fr.FactorRuleValidationError as exc:
                reasons[symbol] = str(exc)
        latest_day = (replay.sessions_before(on) if replay is not None else
                      max((date.fromisoformat(s) for s in raw["trading_sessions"]
                           if date.fromisoformat(s) < on), default=None))
        for symbol, (bars, size, state) in all_bars.items():
            last = bars[size - 1] if size else None
            last_day = (None if not size else state.event_days[size - 1] if state is not None
                        else _day(last["event_time"]))
            if not size or last_day != latest_day:
                reasons[symbol] = "missing_prior_session"
            elif not isinstance(last.get("suspended"), bool):
                reasons[symbol] = "missing_suspension_status"
            elif last["suspended"]:
                reasons[symbol] = "suspended"
            elif size < max(history, window):
                reasons[symbol] = "insufficient_history"
            else:
                values = [row.get("traded_value") for row in bars[size - window:size]]
                closes_ok = (state.bad_close == 0 if state is not None else
                             all(fr._is_number(row.get("close")) and row["close"] > 0 for row in bars))
                if not closes_ok:
                    reasons[symbol] = "invalid_price_history"
                elif not all(fr._is_number(v) and v >= 0 for v in values):
                    reasons[symbol] = "missing_liquidity"
                elif median(values) < min_value:
                    reasons[symbol] = "illiquid"
        result = set(symbols) - reasons.keys(), reasons
        if replay is not None:
            replay._boundary[on] = (set(result[0]), dict(result[1]))
        return result

    def stage(index: int, on: date) -> tuple[set[str], dict[str, str], list[dict]]:
        if index < 0:
            members, excluded = boundary(on)
            return members, excluded, []
        step = screen["steps"][index]
        anchor = _anchor(on, step["refresh"])
        key = (index, anchor)
        if key in memo:
            return copy.deepcopy(memo[key])
        members, excluded, records = stage(index - 1, anchor)
        from .sector_features import market_with_sector_features

        stage_symbols = market_with_sector_features(pool_symbols, validated["inputs"], decision_time=_cutoff(anchor))
        groups: dict[float | None, list[tuple[str, float]]] = {}
        neutralize = step["expression"].get("op") == "industry_neutralize"
        failed = False
        for symbol in sorted(members):
            try:
                score, group = _step_value(step, validated, stage_symbols[symbol], parameters, _cutoff(anchor), replay, index + 1)
                groups.setdefault(group, []).append((symbol, score))
            except fr.FactorRuleValidationError as exc:
                failed = True
                governed_group = bool(step.get("group_by")) or any(i["dataset"] == "tw_sector_flows" for i in validated["inputs"])
                reason = "needs_data" if governed_group else "missing_input"
                excluded[symbol] = f"step_{index}:{reason}:{exc}"
        if neutralize and failed:
            # An unclassified/missing member can change every sector mean.
            for symbol in members:
                excluded[symbol] = f"step_{index}:needs_data:incomplete_industry_cross_section"
            groups = {}
        if neutralize:
            for group, values in groups.items():
                mean = math.fsum(score for _, score in values) / len(values)
                groups[group] = [(symbol, score - mean) for symbol, score in values]
        kept = set()
        for values in groups.values():
            if step["kind"] == "filter":
                selected = {symbol for symbol, score in values if score > 0}
            else:
                count = _param(step["count"], parameters, "count", integer=True)
                ordered = sorted(values, key=lambda pair: (
                    -pair[1] if step["side"] == "top" else pair[1], pair[0],
                ))
                selected = {symbol for symbol, _ in ordered[:count]}
            kept |= selected
            for symbol, _ in values:
                if symbol not in selected:
                    excluded[symbol] = f"step_{index}:{step['kind']}"
        records = [*records, {"step": index, "refresh": step["refresh"],
                              "as_of": anchor.isoformat(), "members": sorted(kept),
                              "scores": {s: score for values in groups.values() for s, score in values}}]
        memo[key] = (kept, excluded, records)
        return copy.deepcopy(memo[key])

    members, excluded, records = stage(len(screen["steps"]) - 1, day)
    safe, daily_excluded = boundary(day)
    members &= safe
    excluded.update(daily_excluded)
    # Preserve an explanation for every governed symbol, including late listings
    # absent at a slower stage's anchor.
    for symbol in set(symbols) - members:
        excluded.setdefault(symbol, "not_in_refresh_snapshot")
    limited = not market_survivorship_attested(raw)
    snapshot = {
        "schema_version": "candidate_pool_snapshot.v1", "as_of": day.isoformat(),
        "cutoff": _cutoff(day).isoformat(), "members": sorted(members),
        "excluded": [{"symbol": s, "reason": excluded[s]} for s in sorted(excluded)],
        "filters_version": digest({"screen": screen, "parameters": parameters}),
        "source_refs": sorted(raw["source_refs"]), "steps": records,
        "survivorship_limited": limited,
        "data_status": "needs_data" if any(":needs_data:" in reason for reason in excluded.values()) else "ok",
        "below_minimum": len(members) < _param(screen["min_size"], parameters, "min_size", integer=True),
    }
    result = {**snapshot, "digest": digest(snapshot)}
    if replay is not None:
        replay._state.snapshots[day] = result
    return result


def _member_artifact(artifact: Mapping, dataset: str, replay: ScreenReplay | None) -> tuple[dict, set[str]]:
    """The screen-free member artifact whose inputs are the entry/exit rule's references."""
    cached = replay._state.members.get(dataset) if replay is not None else None
    if cached is not None:
        return cached
    member = copy.deepcopy(dict(artifact))
    logic = member["strategy_logic"]
    logic.pop("screen")
    refs = set()
    for node in [logic["signal"], logic["strength"], *logic["entry"].values(), *logic["exit"].values()]:
        if isinstance(node, Mapping):
            refs.update(fr.collect_expression_refs_and_params(node)[0])
    logic["inputs"] = [i for i in logic["inputs"] if i["name"] in refs]
    declared = {i["name"] for i in logic["inputs"]}
    for field in sorted((refs & fr.BUILT_IN_PRICE_VOLUME_FIELDS) - declared):
        logic["inputs"].append({"name": field, "dataset": dataset,
                                 "field": field, "availability_lag_days": 0})
    if replay is not None:
        replay._state.members[dataset] = (member, refs)
    return member, refs


def _member_view(artifact: Mapping, symbols: Mapping, snapshot: Mapping, symbol: str,
                 decision_time: Any, current_direction: str | None,
                 holding_bars: int | None, replay: ScreenReplay | None = None) -> dict:
    """The shared screen/entry/exit entry point. Explicit holdings prevent phantom
    positions inferred from pre-membership signals. Feed owners supply the actual
    prior position; absent state starts flat (the research adapter replays it).
    """
    key = canonical_symbol(symbol)
    hold = {"action": "HOLD", "direction": "FLAT", "signal": 0.0, "momentum": 0.0, "strength": 0.0}
    if snapshot.get("data_status") == "needs_data":
        view = {**hold, "hold_reason": "needs_data", "status": "needs_data"}
    elif snapshot["below_minimum"]:
        view = {**hold, "hold_reason": "candidate_pool_below_minimum"}
    elif key not in snapshot["members"]:
        if current_direction in {"LONG", "SHORT"}:
            short = current_direction == "SHORT"
            view = {**hold, "action": "BUY" if short else "SELL",
                    "direction": "LONG" if short else "SHORT", "strength": 1.0,
                    "exit_reason": "left_candidate_pool", "target_direction": "FLAT"}
        else:
            view = {**hold, "hold_reason": "outside_candidate_pool"}
    else:
        member, refs = _member_artifact(artifact, symbols[key]["dataset"], replay)
        logic = member["strategy_logic"]
        lookback = replay.member_lookback(member) if replay is not None else None
        cutoff = fr._parse_timestamp_utc(decision_time, is_decision_time=True)
        env = None
        witness_features: dict = {}
        rules = replay._state.rules if replay is not None else None
        # The member's rule values for this symbol and session read inputs and parameters only;
        # once computed (or failed) they are reused and only the position decision is replayed.
        reuse_key = (key, cutoff) if replay is not None else None
        computed = rules is not None and rules.has_last_bar(reuse_key)
        closes = None
        features = {}
        if not computed:
            if replay is not None:
                replay.index(symbols[key]).check()
                env, witness_features = replay._step_env_and_witness(
                    symbols[key], logic["inputs"], cutoff, lookback, _MEMBER_SLOT,
                )
            features, closes = (witness_features, None) if env is not None else _features(
                symbols[key], cutoff, _visible(symbols[key], cutoff, replay, _MEMBER_SLOT))
        try:
            if env is None and not computed:
                features = _dated_input_features(logic["inputs"], features, cutoff)
            view = fr.evaluate_factor_rule_view(
                member, closes, features=features, decision_time=cutoff,
                current_direction=current_direction or "FLAT", holding_bars=holding_bars or 0,
                include_position_state=True, _resolved_env=env,
                _reuse=rules, _reuse_key=reuse_key,
            )
            if view["action"] != "HOLD" and view["target_direction"] == "FLAT":
                if current_direction not in {"LONG", "SHORT"}:
                    view = {**hold, "target_direction": "FLAT", "holding_bars": 0,
                            "hold_reason": "exit_without_position"}
                else:
                    view["exit_reason"] = "rule_exit"
        except fr.FactorRuleValidationError as exc:
            view = {**hold, "hold_reason": f"missing_entry_input:{exc}"}
    return {**view, "candidate_pool_snapshot": snapshot, "candidate_pool_digest": snapshot["digest"]}


def evaluate_screened_views(artifact: Mapping, market: Mapping, decision_time: Any,
                            *, positions: Mapping[str, Mapping] | None = None) -> dict[str, dict]:
    """Evaluate the whole governed market with one shared screen snapshot (one-day replay)."""
    return ScreenReplay(artifact, market).views(decision_time, positions=positions)


def evaluate_screened_view(artifact: Mapping, market: Mapping, symbol: str, decision_time: Any,
                           *, current_direction: str | None = None,
                           holding_bars: int | None = None) -> dict:
    return ScreenReplay(artifact, market).view(
        symbol, decision_time, current_direction=current_direction, holding_bars=holding_bars)


def replay_screened_views(artifact: Mapping, market: Mapping, decisions: Iterable[Any],
                          positions: dict[str, dict], *,
                          before_day: Callable[[Any], None] | None = None,
                          after_day: Callable[[Any, dict[str, dict]], None] | None = None) -> None:
    """Shared multi-day screen replay: one index of the market serves every decision.

    ``positions`` is the caller's virtual-holding state. ``before_day`` runs before each
    decision is evaluated (holding-bar roll) and ``after_day`` receives its views to
    update ``positions``. The index and stage results are released when this returns.
    """
    replay = ScreenReplay(artifact, market)
    for decision in decisions:
        if before_day is not None:
            before_day(decision)
        views = replay.views(decision, positions=positions)
        if after_day is not None:
            after_day(decision, views)
