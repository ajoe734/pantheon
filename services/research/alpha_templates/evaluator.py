"""Taiwan point-in-time evaluation for ``alpha_template.v1`` (Dev Plan §3.5).

Computes 1-, 5-, and 20-day time-series Information Coefficient (Spearman rank
correlation) per symbol and pooled across the governed Taiwan evaluation
universe, plus hit rate, turnover, IC decay, and redundancy against every
``active`` template (correlation > 0.9 marks ``duplicate_of``).

Stores evaluation results as a completed research run (``ResearchOrchestratorStore``)
and links the run ID from each template's ``evaluation_ref`` in ``RegistryService``.
Uses ``pandas`` as specified in Dev Plan §3.2/§3.5 because ``alphalens-reloaded``
is not installed in the locked research image.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence
from uuid import uuid4

import numpy as np
import pandas as pd

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from services.registry.alpha_template import (  # noqa: E402
    ALPHA_TEMPLATE_METADATA_KEY,
    AlphaTemplateValidationError,
    ensure_builtin_alpha_templates_once,
    load_library_templates,
    record_alpha_template_evaluation,
    validate_alpha_template,
)
from services.registry.factor_rule import (  # noqa: E402
    BUILT_IN_PRICE_VOLUME_FIELDS,
    FactorRuleValidationError,
    INTRADAY_PRICE_VOLUME_DATASETS,
    PRICE_VOLUME_DATASETS,
    _DAILY_PRICE_VOLUME_DATASETS,
    _FIELD_OWNER,
    _derive_vwap_series,
    _eval_node_series,
    _filter_point_in_time_series,
    _is_number,
    _parse_timestamp_utc,
    get_feature_definition,
    resolve_point_in_time_inputs,
)
from services.registry.models import ArtifactType  # noqa: E402
from services.registry.split_api import RegistryService  # noqa: E402


def list_alpha_template_views(registry_service: RegistryService) -> list[Any]:
    """AlphaTemplate entries through the owner store's type-filtered read.

    Never lists the whole registry: hosted ``registry.entries`` holds ~10k rows (strategy_spec JSON, tens of MB,
    growing ~300 rows a day) while the 182 templates are ~450 kB. A store without ``list_by_artifact_type`` fails
    loudly instead of falling back to a whole-table scan.
    """
    store = registry_service.store
    reader = getattr(store, "list_by_artifact_type", None)
    if reader is None:
        raise RuntimeError("registry store has no type-filtered read; refusing a whole-registry scan")
    return [registry_service._to_view(e) for e in reader(ArtifactType.ALPHA_TEMPLATE)]

EVALUATION_HORIZONS: tuple[int, ...] = (1, 5, 20)
HORIZON_KEYS: tuple[str, ...] = ("1d", "5d", "20d")
# SD_INTRADAY_MINUTE_BARS §7 (K5): intraday templates add bar horizons next to (never instead of) the daily set.
INTRADAY_EVALUATION_HORIZONS: tuple[int, ...] = (1, 5, 15, 30)
INTRADAY_HORIZON_KEYS: tuple[str, ...] = tuple(f"{h}b" for h in INTRADAY_EVALUATION_HORIZONS)
REDUNDANCY_CORRELATION_THRESHOLD: float = 0.9
DEFAULT_TAIWAN_SYMBOLS: tuple[str, ...] = ("2330", "2317", "2454", "2308", "2881")
DEFAULT_TAIWAN_BAR_COUNT: int = 160

_SYMBOL_PROFILES: dict[str, dict[str, float]] = {
    "2330": {"base_price": 880.0, "base_volume": 38_000_000.0, "drift": 0.0014, "vol": 0.016, "phase": 0.15},
    "2317": {"base_price": 175.0, "base_volume": 62_000_000.0, "drift": 0.0010, "vol": 0.019, "phase": 0.85},
    "2454": {"base_price": 1240.0, "base_volume": 14_000_000.0, "drift": 0.0012, "vol": 0.021, "phase": 1.65},
    "2308": {"base_price": 390.0, "base_volume": 19_000_000.0, "drift": 0.0009, "vol": 0.015, "phase": 2.40},
    "2881": {"base_price": 82.0, "base_volume": 29_000_000.0, "drift": 0.0007, "vol": 0.012, "phase": 3.10},
}


SYNTHETIC_SOURCE_KIND = "synthetic_fixture"
GOVERNED_FILE_SOURCE_KIND = "governed_normalized_file"
CALLER_SUPPLIED_SOURCE_KIND = "caller_supplied"
MIN_GOVERNED_BAR_COUNT = 85
GOVERNED_SNAPSHOT_SOURCE_KIND = "governed_snapshot_tw_price_daily"
# Minimum finite (factor, forward-return) pairs before an IC/hit-rate figure is reported
# as a measurement; below this the metric is flagged insufficient, never estimated.
MIN_IC_OBSERVATIONS = 20


class TaiwanEvaluationDataError(ValueError):
    """Governed Taiwan evaluation data is missing, unreadable, empty, or not governed."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _trading_dates_utc(count: int, *, start_date: str = "2025-01-02") -> list[str]:
    cur = datetime.fromisoformat(f"{start_date}T00:00:00+00:00")
    out: list[str] = []
    while len(out) < count:
        if cur.weekday() < 5:
            out.append(cur.isoformat().replace("+00:00", "Z"))
        cur += timedelta(days=1)
    return out


def build_taiwan_point_in_time_universe(
    symbols: Sequence[str] = DEFAULT_TAIWAN_SYMBOLS,
    *,
    bar_count: int = DEFAULT_TAIWAN_BAR_COUNT,
    start_date: str = "2025-01-02",
) -> dict[str, dict[str, Any]]:
    """Build a deterministic SYNTHETIC Taiwan-shaped daily dataset (test fixture only).

    The bars are generated from sin/cos/hash dynamics, NOT real market data. Entries
    are tagged ``source_kind=synthetic_fixture`` and are refused by
    ``run_alpha_template_evaluation`` / ``load_taiwan_evaluation_universe``.

    Every observation carries explicit ``event_time`` and ``available_time`` UTC
    timestamps on the governed ``TWSE_Normalized`` dataset (``open``, ``high``,
    ``low``, ``close``, ``volume``, ``vwap``).
    """
    if bar_count < 85:
        raise ValueError("bar_count must be at least 85 to cover 60-bar warm-up + 20-day forward horizon")
    dates = _trading_dates_utc(bar_count, start_date=start_date)
    universe: dict[str, dict[str, Any]] = {}

    for sym_idx, raw_sym in enumerate(symbols):
        symbol = str(raw_sym).strip()
        profile = _SYMBOL_PROFILES.get(
            symbol,
            {
                "base_price": 120.0 + 35.0 * sym_idx,
                "base_volume": 25_000_000.0,
                "drift": 0.0008,
                "vol": 0.017,
                "phase": 0.55 * (sym_idx + 1),
            },
        )
        price = float(profile["base_price"])
        base_vol = float(profile["base_volume"])
        drift = float(profile["drift"])
        vol = float(profile["vol"])
        phase = float(profile["phase"])

        bars: list[dict[str, Any]] = []
        features: dict[str, list[dict[str, Any]]] = {
            "open": [],
            "high": [],
            "low": [],
            "close": [],
            "volume": [],
            "vwap": [],
        }

        for t, ts in enumerate(dates):
            # Deterministic multi-frequency regime + mean-reversion + momentum dynamics
            cyc_fast = math.sin(0.37 * t + phase)
            cyc_med = math.cos(0.13 * t + 0.7 * phase)
            cyc_slow = math.sin(0.045 * t + 1.3 * phase)
            hash_jitter = (
                int(hashlib.sha256(f"{symbol}:{t}".encode("utf-8")).hexdigest()[:8], 16)
                / 0xFFFFFFFF
                - 0.5
            )
            ret = drift + vol * (0.48 * cyc_fast + 0.32 * cyc_med + 0.20 * cyc_slow + 0.25 * hash_jitter)
            prev_close = price
            close_px = max(5.0, round(prev_close * (1.0 + ret), 4))
            open_gap = 0.004 * math.cos(0.29 * t + phase) + 0.002 * hash_jitter
            open_px = max(5.0, round(prev_close * (1.0 + open_gap), 4))
            intraday_span = max(0.003, abs(ret) * 0.85 + 0.006 * (0.5 + 0.5 * abs(cyc_fast)))
            hi_base = max(open_px, close_px)
            lo_base = min(open_px, close_px)
            high_px = round(hi_base * (1.0 + 0.55 * intraday_span), 4)
            low_px = max(1.0, round(lo_base * (1.0 - 0.50 * intraday_span), 4))
            vwap_px = round((high_px + low_px + 2.0 * close_px + open_px) / 5.0, 4)
            vol_mult = 1.0 + 0.35 * math.sin(0.23 * t + phase) + 0.25 * abs(ret) / max(vol, 1e-4) + 0.12 * hash_jitter
            volume_val = round(max(100_000.0, base_vol * max(0.25, vol_mult)), 2)
            price = close_px

            bar = {
                "symbol": symbol,
                "date": ts,
                "event_time": ts,
                "available_time": ts,
                "open": open_px,
                "high": high_px,
                "low": low_px,
                "close": close_px,
                "volume": volume_val,
                "vwap": vwap_px,
            }
            bars.append(bar)
            for field_name in ("open", "high", "low", "close", "volume", "vwap"):
                features[field_name].append(
                    {
                        "value": float(bar[field_name]),
                        "event_time": ts,
                        "available_time": ts,
                    }
                )

        universe[symbol] = {
            "symbol": symbol,
            "dataset": "TWSE_Normalized",
            "source_kind": SYNTHETIC_SOURCE_KIND,
            "provenance": {"source_kind": SYNTHETIC_SOURCE_KIND, "governed": False},
            "decision_times": list(dates),
            "bars": bars,
            "features": features,
        }
    return universe


_VWAP_DERIVATION_SOURCES: tuple[str, ...] = (
    "TradeValue",
    "trade_value",
    "TradeVolume",
    "trade_volume",
    "high",
    "low",
    "volume",
)
_RESERVED_RAW_TRADE_KEYS: frozenset[str] = frozenset(
    {"TradeValue", "trade_value", "TradeVolume", "trade_volume"}
)


def _has_zero_row_lag(item: Mapping[str, Any]) -> bool:
    lag_days = item.get("availability_lag_days")
    if lag_days is not None and (isinstance(lag_days, bool) or not isinstance(lag_days, int) or lag_days != 0):
        return False
    lag_minutes = item.get("availability_lag_minutes")
    if lag_minutes is not None and (isinstance(lag_minutes, bool) or not isinstance(lag_minutes, int) or lag_minutes != 0):
        return False
    return True


def _attach_zero_lag_cache(entry: dict[str, Any]) -> dict[str, Any]:
    """Pre-verify zero-lag alignment and resolve point-in-time series once per symbol."""
    decision_times = entry["decision_times"]
    features = entry["features"]
    n = len(decision_times)
    zero_lag_fields: dict[str, tuple[float, ...]] = {}
    if n > 0:
        final_dt = decision_times[-1]
        try:
            dec_dts = [_parse_timestamp_utc(dt, is_decision_time=True) for dt in decision_times]
            obs_dts = [_parse_timestamp_utc(dt, is_decision_time=False) for dt in decision_times]
        except FactorRuleValidationError:
            entry["_zero_lag_fields"] = {}
            return entry
        if not all(
            obs_dts[idx] <= dec_dts[idx] and (idx + 1 == n or dec_dts[idx] < obs_dts[idx + 1])
            for idx in range(n)
        ):
            entry["_zero_lag_fields"] = {}
            return entry
        aligned_names: set[str] = set()
        for field_name, seq in features.items():
            if not isinstance(seq, Sequence) or isinstance(seq, (str, bytes)) or len(seq) != n:
                continue
            if not all(
                isinstance(item, Mapping)
                and item.get("event_time") == decision_times[idx]
                and item.get("available_time") == decision_times[idx]
                and _has_zero_row_lag(item)
                for idx, item in enumerate(seq)
            ):
                continue
            try:
                resolved_series = _filter_point_in_time_series(
                    seq,
                    input_name=str(field_name),
                    availability_lag_days=0,
                    decision_time=final_dt,
                )
            except FactorRuleValidationError:
                continue
            if len(resolved_series) == n:
                name_str = str(field_name)
                aligned_names.add(name_str)
                if name_str not in _RESERVED_RAW_TRADE_KEYS:
                    zero_lag_fields[name_str] = resolved_series
        if (
            features.get("vwap") is None
            and "close" in zero_lag_fields
            and all(src in aligned_names for src in _VWAP_DERIVATION_SOURCES if features.get(src) is not None)
        ):
            try:
                derived_vwap = _derive_vwap_series(
                    features,
                    zero_lag_fields["close"],
                    decision_time=final_dt,
                )
            except FactorRuleValidationError:
                derived_vwap = ()
            if len(derived_vwap) == n:
                zero_lag_fields["vwap"] = derived_vwap
    entry["_zero_lag_fields"] = zero_lag_fields
    return entry


def _normalize_symbol_panel_entry(symbol: str, raw_entry: Any) -> dict[str, Any]:
    """Normalize caller-supplied symbol data into ``{symbol, decision_times, features, closes}``."""
    out = _normalize_symbol_panel_entry_core(symbol, raw_entry)
    if isinstance(raw_entry, Mapping):
        for key in ("source_kind", "provenance"):
            if key in raw_entry and key not in out:
                out[key] = raw_entry[key]
    return out


def _normalize_symbol_panel_entry_core(symbol: str, raw_entry: Any) -> dict[str, Any]:
    if isinstance(raw_entry, Mapping) and "_zero_lag_fields" in raw_entry and "decision_times" in raw_entry:
        return dict(raw_entry)

    if isinstance(raw_entry, Mapping) and "features" in raw_entry and "decision_times" in raw_entry:
        decision_times = [str(ts) for ts in raw_entry["decision_times"]]
        features = dict(raw_entry["features"])
        closes_raw = features.get("close", ())
        closes = [
            float(item["value"]) if isinstance(item, Mapping) else float(item[1] if isinstance(item, (tuple, list)) else item)
            for item in closes_raw
        ]
        return _attach_zero_lag_cache(
            {
                "symbol": symbol,
                "dataset": str(raw_entry.get("dataset") or "TWSE_Normalized"),
                "decision_times": decision_times,
                "features": features,
                "closes": closes,
            }
        )

    if isinstance(raw_entry, Sequence) and not isinstance(raw_entry, (str, bytes)):
        # Sequence of bar mappings
        bars = list(raw_entry)
        if not bars or not isinstance(bars[0], Mapping):
            raise ValueError(f"symbol {symbol!r} bar sequence must contain bar mappings")
        decision_times: list[str] = []
        features: dict[str, list[dict[str, Any]]] = {}
        closes: list[float] = []
        base_dt = datetime(2025, 1, 2, tzinfo=timezone.utc)
        for idx, bar in enumerate(bars):
            ev = str(
                bar.get("event_time")
                or bar.get("date")
                or bar.get("as_of")
                or (base_dt + timedelta(days=idx)).isoformat().replace("+00:00", "Z")
            )
            av = str(bar.get("available_time") or ev)
            decision_times.append(ev)
            closes.append(float(bar["close"]))
            for k, v in bar.items():
                if k in {"symbol", "date", "event_time", "available_time", "as_of"}:
                    continue
                if _is_number(v):
                    features.setdefault(k, []).append(
                        {
                            "value": float(v),
                            "event_time": ev,
                            "available_time": av,
                        }
                    )
                elif isinstance(v, Mapping) and _is_number(v.get("value")):
                    obs = dict(v)
                    obs["value"] = float(v["value"])
                    obs["event_time"] = str(v.get("event_time") or v.get("date") or ev)
                    obs["available_time"] = str(v.get("available_time") or av)
                    features.setdefault(k, []).append(obs)
        return _attach_zero_lag_cache(
            {
                "symbol": symbol,
                "dataset": "TWSE_Normalized",
                "decision_times": decision_times,
                "features": features,
                "closes": closes,
            }
        )

    if isinstance(raw_entry, Mapping):
        # Mapping of field names -> sequences of numbers or observation dicts
        raw_map = dict(raw_entry)
        explicit_dts = raw_map.pop("decision_times", None)
        close_seq = raw_map.get("close")
        if close_seq is None:
            raise ValueError(f"symbol {symbol!r} feature mapping must include 'close'")
        n = len(close_seq)
        if explicit_dts is not None:
            decision_times = [str(ts) for ts in explicit_dts]
        else:
            decision_times = []
            base_dt = datetime(2025, 1, 2, tzinfo=timezone.utc)
            for idx, item in enumerate(close_seq):
                if isinstance(item, Mapping) and (item.get("event_time") or item.get("date") or item.get("available_time")):
                    decision_times.append(
                        str(item.get("event_time") or item.get("date") or item.get("available_time"))
                    )
                elif isinstance(item, (tuple, list)) and len(item) == 2:
                    decision_times.append(str(item[0]))
                else:
                    decision_times.append((base_dt + timedelta(days=idx)).isoformat().replace("+00:00", "Z"))

        features = {}
        for k, seq in raw_map.items():
            if not isinstance(seq, Sequence) or isinstance(seq, (str, bytes)):
                continue
            norm_seq: list[Any] = []
            for idx, item in enumerate(seq):
                default_ts = decision_times[min(idx, len(decision_times) - 1)]
                if _is_number(item):
                    norm_seq.append(
                        {
                            "value": float(item),
                            "event_time": default_ts,
                            "available_time": default_ts,
                        }
                    )
                elif isinstance(item, Mapping):
                    obs = dict(item)
                    obs["value"] = float(item["value"])
                    obs["event_time"] = str(item.get("event_time") or item.get("date") or default_ts)
                    obs["available_time"] = str(
                        item.get("available_time")
                        or item.get("event_time")
                        or item.get("date")
                        or default_ts
                    )
                    norm_seq.append(obs)
                elif isinstance(item, (tuple, list)) and len(item) == 2:
                    norm_seq.append(
                        {
                            "value": float(item[1]),
                            "event_time": str(item[0]),
                            "available_time": str(item[0]),
                        }
                    )
                else:
                    raise ValueError(f"unsupported observation in {symbol}.{k}[{idx}]")
            features[k] = norm_seq

        closes = [
            float(item["value"]) if isinstance(item, Mapping) else float(item)
            for item in features["close"]
        ]
        return _attach_zero_lag_cache(
            {
                "symbol": symbol,
                "dataset": "TWSE_Normalized",
                "decision_times": decision_times,
                "features": features,
                "closes": closes,
            }
        )

    raise ValueError(f"unsupported panel entry for symbol {symbol!r}")


def _load_governed_file_universe(
    data_dir: Path, symbols: Sequence[str]
) -> dict[str, dict[str, Any]]:
    if not data_dir.is_dir():
        raise TaiwanEvaluationDataError(
            f"governed Taiwan evaluation data directory is missing or not a directory: {data_dir}"
        )
    loaded: dict[str, dict[str, Any]] = {}
    missing: list[str] = []
    for sym in symbols:
        sym = str(sym)
        candidate = data_dir / f"{sym}.json"
        if not candidate.is_file():
            missing.append(sym)
            continue
        try:
            raw = candidate.read_bytes()
            doc = json.loads(raw.decode("utf-8"))
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raise TaiwanEvaluationDataError(
                f"governed Taiwan data for {sym} is unreadable: {candidate}: {exc}"
            ) from exc
        if isinstance(doc, Mapping) and (
            doc.get("source_kind") == SYNTHETIC_SOURCE_KIND
            or (doc.get("provenance") or {}).get("source_kind") == SYNTHETIC_SOURCE_KIND
        ):
            raise TaiwanEvaluationDataError(f"{candidate} is a synthetic fixture, not governed data")
        bars = doc.get("bars") if isinstance(doc, Mapping) else doc
        if not isinstance(bars, Sequence) or isinstance(bars, (str, bytes)) or len(bars) < MIN_GOVERNED_BAR_COUNT:
            raise TaiwanEvaluationDataError(
                f"governed Taiwan data for {sym} must contain at least {MIN_GOVERNED_BAR_COUNT} bars: {candidate}"
            )
        try:
            entry = _normalize_symbol_panel_entry(sym, bars)
        except (ValueError, KeyError, TypeError) as exc:
            raise TaiwanEvaluationDataError(f"governed Taiwan data for {sym} is invalid: {exc}") from exc
        decision_times = entry["decision_times"]
        entry["source_kind"] = GOVERNED_FILE_SOURCE_KIND
        entry["provenance"] = {
            "source_kind": GOVERNED_FILE_SOURCE_KIND,
            "governed": True,
            "path": str(candidate),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "bar_count": len(decision_times),
            "first_event_time": decision_times[0],
            "last_event_time": decision_times[-1],
        }
        loaded[sym] = entry
    if missing:
        raise TaiwanEvaluationDataError(
            f"governed Taiwan data missing for symbols {missing} in {data_dir}"
        )
    if not loaded:
        raise TaiwanEvaluationDataError(f"governed Taiwan data directory is empty: {data_dir}")
    return loaded


def _snapshot_files(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*.jsonl") if p.is_file())


def _snapshot_root(snapshot_dir: str | Path) -> Path:
    root = Path(snapshot_dir)
    if (root / "normalized" / "tw_price_daily").is_dir():
        root = root / "normalized" / "tw_price_daily"
    return root


def compute_snapshot_id(root: Path) -> tuple[str, int]:
    """Snapshot id = sha256 over the sorted ``relative_path:file_sha256`` list."""
    files = _snapshot_files(root)
    lines = [
        f"{p.relative_to(root).as_posix()}:{hashlib.sha256(p.read_bytes()).hexdigest()}"
        for p in files
    ]
    return "sha256:" + hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest(), len(files)


def _read_snapshot_rows(root: Path) -> dict[tuple[str, str], dict[str, Any]]:
    rows: dict[tuple[str, str], dict[str, Any]] = {}
    for path in _snapshot_files(root):
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
                meta = rec["metadata"]
                body = json.loads(meta["body"]) if isinstance(meta["body"], str) else dict(meta["body"])
                key = (str(body["symbol"]), str(body["date"]))
                if all(body.get(f) is None for f in ("open", "high", "low", "close", "volume", "value")):
                    continue  # no-trade day (all-null quote): not a bar, never filled
                raw_avail = str(body.get("available_time") or meta["available_time"]).strip()
                if len(raw_avail) <= 10:
                    # Date-only availability (e.g. STOCK_DAY_ALL) would parse as midnight,
                    # before the close existed; pin it to the regular 14:30 Taipei publish time.
                    raw_avail = f"{raw_avail}T14:30:00+08:00"
                avail = _parse_timestamp_utc(raw_avail)
                bar = {
                    "open": float(body["open"]), "high": float(body["high"]),
                    "low": float(body["low"]), "close": float(body["close"]),
                    "volume": float(body["volume"]), "value": float(body["value"]),
                    "ts": avail.isoformat().replace("+00:00", "Z"),
                }
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise TaiwanEvaluationDataError(f"unreadable snapshot record in {path}: {exc}") from exc
            prev = rows.get(key)
            if prev is not None:
                if any(prev[f] != bar[f] for f in ("open", "high", "low", "close")):
                    raise TaiwanEvaluationDataError(f"conflicting duplicate prices for {key} in {path}")
                # Same OHLC but different volume/value: the earlier monthly capture was a partial
                # day total. Cumulative daily volume is monotone, so the largest is the final one.
                keep = bar if bar["volume"] >= prev["volume"] else prev
                keep = dict(keep)
                keep["ts"] = max(prev["ts"], bar["ts"])  # latest availability: never earlier than seen
                bar = keep
            rows[key] = bar
    return rows


# --- SOURCE-MARKET-STORE-BACKFILL-AND-CLEANUP-20261118-R2: daily price reads through DailyBarsReader -----
GOVERNED_DAILY_BARS_READER = "daily_bars"


def _daily_price_reader_mode() -> str:
    from services.source_ingestion.market_data_storage import daily_price_reader_mode

    return daily_price_reader_mode()


def _market_store_root(snapshot_dir: str | Path) -> Path:
    """The market_data_store root that holds ``daily_bars`` (accepts the old normalized path too)."""
    root = Path(snapshot_dir)
    if root.name == "tw_price_daily" and root.parent.name == "normalized":
        return root.parents[1]
    return root


def _daily_bars_snapshot_id(root: Path) -> tuple[str, int]:
    """Snapshot id = sha256 over the sorted ``date:content_digest`` list of the day manifests."""
    manifest_dir = root / "daily_bars" / "_manifest"
    lines = []
    for path in sorted(manifest_dir.glob("date=*.json")) if manifest_dir.is_dir() else []:
        try:
            digest = json.loads(path.read_text(encoding="utf-8"))["content_digest"]
        except (OSError, ValueError, KeyError) as exc:
            raise TaiwanEvaluationDataError(f"daily bars manifest unreadable: {path.name}: {exc}") from exc
        lines.append(f"{path.name[5:-5]}:{digest}")
    return "sha256:" + hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest(), len(lines)


_DAILY_BARS_READERS: dict[str, Any] = {}


def _daily_bars_reader(root: Path):
    """One reader per store root for the process: its manifest, date list and parquet footer caches are
    keyed by file size and mtime, so a rewritten day is re-read, and a repeated read does not reopen every
    partition (a measured 0.2 s of a 2 year, 1 symbol read). Caller side only; ``daily_bars_reader.py`` is
    unchanged."""
    from services.source_ingestion.daily_bars_reader import DailyBarsReader

    key = str(root)
    reader = _DAILY_BARS_READERS.get(key)
    if reader is None:
        if len(_DAILY_BARS_READERS) >= 8:
            _DAILY_BARS_READERS.clear()
        reader = _DAILY_BARS_READERS[key] = DailyBarsReader(root)
    return reader


def _read_daily_bars_rows_with_adjustment(
    root: Path, symbols: Sequence[str] | None = None, *, as_of: str | datetime | None = None,
) -> tuple[dict[tuple[str, str], dict[str, Any]], dict[str, Any]]:
    """``({(symbol, trade_date): bar}, price_adjustment)`` from DailyBarsReader, adjusted by official corporate
    actions anchored at the newest session. Fails closed when the corporate-action reader fails or times out."""
    from services.source_ingestion.daily_bars_reader import MAX_RANGE_DAYS, MAX_SYMBOLS, PRICE_COLUMNS
    from services.source_ingestion.daily_bars_store import DailyBarsError
    from services.source_ingestion.price_adjustment import (
        PriceAdjustmentError,
        adjust_daily_bars,
        read_corporate_actions_for_window,
    )

    columns = [*PRICE_COLUMNS, "traded_value", "available_time"]
    reader = _daily_bars_reader(root)
    dates = reader.trade_dates()
    if not dates:
        raise TaiwanEvaluationDataError(f"daily bars hold no trading day under {root}")
    try:
        by_request = symbols is not None
        if not by_request:  # no symbols asked: key by the bare code, as the run-file read does
            from services.source_ingestion.security_listing import bare_symbol
        names = sorted(set(map(str, symbols))) if by_request else sorted(reader.list_symbols())
        rows: dict[tuple[str, str], dict[str, Any]] = {}
        owner: dict[tuple[str, str], str] = {}
        stamps: dict[Any, str] = {}  # one text per distinct stored instant, not per row
        for i in range(0, len(names), MAX_SYMBOLS):
            chunk = names[i:i + MAX_SYMBOLS]
            for j in range(0, len(dates), MAX_RANGE_DAYS):
                window = dates[j:j + MAX_RANGE_DAYS]
                got = reader.read_range(chunk, window[0], window[-1], any_form=by_request, columns=columns)
                for requested, bars in got.items():
                    key_symbol = requested if by_request else bare_symbol(requested)
                    for bar in bars:
                        fields = {f: bar.get(f) for f in ("open", "high", "low", "close", "volume")}
                        if any(v is None for v in fields.values()):
                            raise TaiwanEvaluationDataError(
                                f"daily bars row {bar['symbol']} {bar['trade_date']} has no {sorted(k for k, v in fields.items() if v is None)}")
                        day = bar["trade_date"]
                        if (key_symbol, day) in owner and owner[(key_symbol, day)] != bar["symbol"]:
                            raise TaiwanEvaluationDataError(
                                f"{key_symbol}: both {owner[(key_symbol, day)]} and {bar['symbol']} have a bar on {day}; the symbol form is ambiguous")
                        owner[(key_symbol, day)] = bar["symbol"]
                        available = bar.get("available_time")
                        if available is None:
                            raise TaiwanEvaluationDataError(
                                f"daily bars row {bar['symbol']} {day} has no available_time; the date holds no upgraded "
                                "partition (run scripts/backfill_daily_bars.py while the run files exist)")
                        if available not in stamps:
                            stamps[available] = available.isoformat().replace("+00:00", "Z")
                        value = bar.get("traded_value")
                        rows[(key_symbol, day)] = {
                            **{k: float(v) for k, v in fields.items()},
                            "value": None if value is None else float(value), "ts": stamps[available]}
    except DailyBarsError as exc:
        raise TaiwanEvaluationDataError(f"daily bars read refused: {exc}") from exc
    if not rows:
        return rows, {}
    anchor = max(day for _, day in rows)
    start_day = min(day for _, day in rows)
    instruments = sorted(set(owner.values()))
    flat_rows = [
        {"instrument": owner[(sym, day)], "_key_symbol": sym, "date": day, **bar}
        for (sym, day), bar in rows.items()
    ]
    try:
        ca = read_corporate_actions_for_window(root, instruments, start_day, anchor, as_of=as_of)
        adjusted_list, adjustment = adjust_daily_bars(flat_rows, ca["actions"], anchor=anchor, as_of=as_of)
    except PriceAdjustmentError as exc:
        raise TaiwanEvaluationDataError(f"corporate-action price adjustment refused: {exc}") from exc
    adjusted_rows: dict[tuple[str, str], dict[str, Any]] = {}
    for item in adjusted_list:
        adjusted_rows[(item["_key_symbol"], item["date"])] = {
            "open": item["open"], "high": item["high"], "low": item["low"], "close": item["close"],
            "volume": item["volume"], "value": item["value"], "ts": item["ts"],
        }
    return adjusted_rows, adjustment


def _read_daily_bars_rows(
    root: Path, symbols: Sequence[str] | None = None, *, as_of: str | datetime | None = None,
) -> dict[tuple[str, str], dict[str, Any]]:
    """``{(symbol, trade_date): bar}`` from DailyBarsReader, split-adjusted via the shared adjustment function."""
    rows, _ = _read_daily_bars_rows_with_adjustment(root, symbols, as_of=as_of)
    return rows


def _alias_run_file_rows(
    rows: dict[tuple[str, str], dict[str, Any]], symbols: Sequence[str]
) -> dict[tuple[str, str], dict[str, Any]]:
    """Run-file read: rows are keyed by ``body.symbol`` (bare). A caller that asks for ``2330.TW`` gets the
    same rows under the symbol it asked for, so both forms behave as in daily bars mode (gap G4)."""
    from services.source_ingestion.security_listing import bare_symbol

    asked: dict[str, list[str]] = {}
    for name in map(str, symbols):
        asked.setdefault(bare_symbol(name), []).append(name)
    out: dict[tuple[str, str], dict[str, Any]] = {}
    owner: dict[tuple[str, str], str] = {}
    for (sym, day), bar in rows.items():
        for name in asked.get(bare_symbol(sym), ()):
            if owner.setdefault((name, day), sym) != sym:
                raise TaiwanEvaluationDataError(
                    f"{name}: both {owner[(name, day)]} and {sym} have a bar on {day}; the symbol form is ambiguous")
            out[(name, day)] = bar
    return out


def snapshot_coverage(snapshot_dir: str | Path) -> dict[str, int]:
    """Distinct trading days per symbol in the snapshot (for insufficiency reporting)."""
    counts: dict[str, int] = {}
    if _daily_price_reader_mode() == "daily_bars":
        for sym, _day in _read_daily_bars_rows(_market_store_root(snapshot_dir)):
            counts[sym] = counts.get(sym, 0) + 1
        return dict(sorted(counts.items()))
    for sym, _day in _read_snapshot_rows(_snapshot_root(snapshot_dir)):
        counts[sym] = counts.get(sym, 0) + 1
    return dict(sorted(counts.items()))


def load_tw_price_daily_snapshot(
    snapshot_dir: str | Path,
    *,
    symbols: Sequence[str] | None = None,
    min_bars: int = 40,
) -> dict[str, dict[str, Any]]:
    """Load a read-only hosted ``normalized/tw_price_daily`` snapshot (date-partitioned jsonl).

    Duplicate re-ingests of one (symbol, date) with identical OHLC are collapsed
    (latest available_time wins); duplicates with differing OHLC fail closed, and
    duplicates differing only in volume/value keep the largest (final) daily total. Symbols with fewer than ``min_bars`` bars are left out
    (see ``snapshot_coverage``), never padded. ``event_time``/``available_time`` are
    the record's ``available_time`` in UTC.
    """
    from_bars = _daily_price_reader_mode() == "daily_bars"
    price_adjustment: dict[str, Any] | None = None
    if from_bars:
        root = _market_store_root(snapshot_dir)
        if not (root / "daily_bars").is_dir():
            raise TaiwanEvaluationDataError(f"governed daily bars directory missing: {root / 'daily_bars'}")
        snapshot_id, file_count = _daily_bars_snapshot_id(root)
        snapshot_rows, price_adjustment = _read_daily_bars_rows_with_adjustment(root, symbols)
    else:
        root = _snapshot_root(snapshot_dir)
        if not root.is_dir():
            raise TaiwanEvaluationDataError(f"governed snapshot directory missing: {root}")
        snapshot_id, file_count = compute_snapshot_id(root)
        if file_count == 0:
            raise TaiwanEvaluationDataError(f"governed snapshot has no jsonl files: {root}")
        snapshot_rows = _read_snapshot_rows(root)
        if symbols is not None:
            snapshot_rows = _alias_run_file_rows(snapshot_rows, symbols)
    by_symbol: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for (sym, day), bar in snapshot_rows.items():
        by_symbol.setdefault(sym, []).append((day, bar))
    wanted = set(map(str, symbols)) if symbols is not None else None
    universe: dict[str, dict[str, Any]] = {}
    for sym in sorted(by_symbol):
        if wanted is not None and sym not in wanted:
            continue
        series = sorted(by_symbol[sym], key=lambda item: item[0])
        if len(series) < min_bars:
            continue
        bars = []
        for _day, b in series:
            vwap = b["value"] / b["volume"] if b["value"] is not None and b["volume"] > 0 else b["close"]
            bars.append({
                "symbol": sym, "date": b["ts"], "event_time": b["ts"], "available_time": b["ts"],
                "open": b["open"], "high": b["high"], "low": b["low"], "close": b["close"],
                "volume": b["volume"], "vwap": vwap,
            })
        entry = _normalize_symbol_panel_entry(sym, bars)
        entry["source_kind"] = GOVERNED_SNAPSHOT_SOURCE_KIND
        entry["provenance"] = {
            "source_kind": GOVERNED_SNAPSHOT_SOURCE_KIND,
            "governed": True,
            "snapshot_root": str(root),
            "snapshot_id": snapshot_id,
            "snapshot_file_count": file_count,
            **({"reader": GOVERNED_DAILY_BARS_READER} if from_bars else {}),
            **({"price_adjustment": price_adjustment} if price_adjustment else {}),
            "bar_count": len(bars),
            "first_event_time": bars[0]["event_time"],
            "last_event_time": bars[-1]["event_time"],
        }
        universe[sym] = entry
    if not universe:
        raise TaiwanEvaluationDataError(f"no symbol in snapshot has >= {min_bars} bars: {root}")
    return universe


def load_taiwan_evaluation_universe(
    market_data: Mapping[str, Any] | None = None,
    *,
    symbols: Sequence[str] = DEFAULT_TAIWAN_SYMBOLS,
    normalized_data_dir: str | Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Load the governed Taiwan point-in-time evaluation universe.

    Fails closed (``TaiwanEvaluationDataError``) when no source is configured or
    the configured directory is missing, empty, unreadable, or incomplete. It never
    falls back to synthetic data; use ``build_taiwan_point_in_time_universe`` and pass
    the result explicitly as ``market_data`` for test fixtures.
    """
    if market_data is not None:
        if not market_data:
            raise TaiwanEvaluationDataError("supplied market_data is empty")
        out: dict[str, dict[str, Any]] = {}
        for sym, entry in market_data.items():
            norm = _normalize_symbol_panel_entry(str(sym), entry)
            norm.setdefault("source_kind", CALLER_SUPPLIED_SOURCE_KIND)
            out[str(sym)] = norm
        return out

    data_dir_raw = str(normalized_data_dir or os.getenv("PANTHEON_TAIWAN_EVAL_DATA_DIR", "")).strip()
    if not data_dir_raw:
        raise TaiwanEvaluationDataError(
            "no governed Taiwan evaluation data source configured "
            "(set PANTHEON_TAIWAN_EVAL_DATA_DIR or supply market_data)"
        )
    return _load_governed_file_universe(Path(data_dir_raw), symbols)


def _verify_governed_file_provenance(
    sym: str, entry: Mapping[str, Any], prov: Mapping[str, Any]
) -> dict[str, Any]:
    """Re-verify a governed-file claim against the file on disk; never trust the label."""
    path = str(prov.get("path") or "").strip()
    claimed_sha = str(prov.get("sha256") or "").strip()
    if (
        prov.get("source_kind") != GOVERNED_FILE_SOURCE_KIND
        or not path
        or not claimed_sha
    ):
        raise TaiwanEvaluationDataError(
            f"symbol {sym} claims governed_normalized_file without verifiable snapshot provenance"
        )
    try:
        raw = Path(path).read_bytes()
    except OSError as exc:
        raise TaiwanEvaluationDataError(
            f"symbol {sym} governed file provenance unverifiable: {path}: {exc}"
        ) from exc
    if hashlib.sha256(raw).hexdigest() != claimed_sha:
        raise TaiwanEvaluationDataError(
            f"symbol {sym} governed file sha256 does not match provenance: {path}"
        )
    if int(prov.get("bar_count") or -1) != len(entry.get("decision_times") or ()):
        raise TaiwanEvaluationDataError(
            f"symbol {sym} governed provenance bar_count does not match supplied data"
        )
    return dict(prov)


def summarize_universe_provenance(universe: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """Return run-level source/snapshot provenance; raise unless the data is governed."""
    if not universe:
        raise TaiwanEvaluationDataError("evaluation universe is empty")
    per_symbol: dict[str, Any] = {}
    for sym in sorted(universe):
        entry = universe[sym]
        kind = entry.get("source_kind")
        prov = entry.get("provenance") if isinstance(entry.get("provenance"), Mapping) else {}
        if kind == SYNTHETIC_SOURCE_KIND or prov.get("source_kind") == SYNTHETIC_SOURCE_KIND:
            raise TaiwanEvaluationDataError(
                f"symbol {sym} is synthetic fixture data; governed evaluation refuses it"
            )
        if kind == GOVERNED_FILE_SOURCE_KIND:
            per_symbol[sym] = _verify_governed_file_provenance(sym, entry, prov)
            continue
        if kind == GOVERNED_SNAPSHOT_SOURCE_KIND:
            root = Path(str(prov.get("snapshot_root") or ""))
            current_id = (
                _daily_bars_snapshot_id(root)[0]
                if prov.get("reader") == GOVERNED_DAILY_BARS_READER and root.is_dir()
                else compute_snapshot_id(root)[0] if root.is_dir() else None
            )
            if (
                prov.get("source_kind") != kind
                or not root.is_dir()
                or current_id != prov.get("snapshot_id")
                or int(prov.get("bar_count") or -1) != len(entry.get("decision_times") or ())
            ):
                raise TaiwanEvaluationDataError(
                    f"symbol {sym} governed snapshot provenance cannot be re-verified"
                )
            per_symbol[sym] = dict(prov)
            continue
        snapshot = str(prov.get("snapshot_id") or prov.get("sha256") or "").strip()
        source = str(prov.get("source") or prov.get("source_ref") or "").strip()
        if not snapshot or not source:
            raise TaiwanEvaluationDataError(
                f"caller-supplied data for {sym} lacks provenance (source and snapshot_id required)"
            )
        per_symbol[sym] = {
            "source_kind": CALLER_SUPPLIED_SOURCE_KIND,
            "governed": True,
            "source": source,
            "snapshot_id": snapshot,
            "bar_count": len(entry.get("decision_times") or ()),
        }
    digest = hashlib.sha256(
        json.dumps(per_symbol, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()
    return {
        "governed": True,
        "dataset": "TWSE_Normalized",
        "snapshot_id": f"sha256:{digest}",
        "symbols": per_symbol,
    }


def _resolve_fast_zero_lag_env(
    record: Mapping[str, Any],
    symbol_entry: Mapping[str, Any],
) -> dict[str, tuple[float, ...]] | None:
    """Return pre-resolved point-in-time env iff every declared input is zero-lag and aligned."""
    zero_lag_fields = symbol_entry.get("_zero_lag_fields") or {}
    if not zero_lag_fields:
        return None
    raw_features = symbol_entry.get("features")
    if not isinstance(raw_features, Mapping):
        return None
    source_map: Mapping[str, Any] = raw_features
    decision_times = symbol_entry.get("decision_times")
    expected_len = (
        len(decision_times)
        if isinstance(decision_times, Sequence) and not isinstance(decision_times, (str, bytes))
        else None
    )
    out: dict[str, tuple[float, ...]] = {}
    for inp in record["inputs"]:
        name = str(inp["name"])
        dataset = str(inp["dataset"])
        field = str(inp["field"])
        if dataset in INTRADAY_PRICE_VOLUME_DATASETS:
            return None
        lag_days = int(inp.get("availability_lag_days", 0))
        cat_def = get_feature_definition(dataset, field)
        if cat_def is not None:
            if cat_def.availability_lag_unit == "minutes":
                return None
            lag_days = max(lag_days, cat_def.min_availability_lag_days)
        if lag_days > 0:
            return None
        daily = dataset in _DAILY_PRICE_VOLUME_DATASETS
        alias_allowed = daily or (
            name not in _RESERVED_RAW_TRADE_KEYS
            and _FIELD_OWNER.get(name, dataset) == dataset
        )
        twse_exact_bar = (
            dataset == "TWSE_Normalized"
            and name == field
            and field in BUILT_IN_PRICE_VOLUME_FIELDS
        )
        if dataset in PRICE_VOLUME_DATASETS and alias_allowed and source_map.get(name) is not None:
            key: str | None = name
        elif source_map.get(f"{dataset}.{field}") is not None:
            key = f"{dataset}.{field}"
        elif source_map.get(f"{dataset}:{field}") is not None:
            key = f"{dataset}:{field}"
        elif isinstance(source_map.get(dataset), Mapping) and source_map[dataset].get(field) is not None:
            return None
        elif (daily or twse_exact_bar) and source_map.get(field) is not None:
            key = field
        elif alias_allowed and source_map.get(name) is not None:
            key = name
        else:
            key = None
        if key is not None:
            series = zero_lag_fields.get(key)
        elif daily and field in {"close", "vwap"}:
            series = zero_lag_fields.get(field)
        else:
            return None
        if series is None or (expected_len is not None and len(series) != expected_len):
            return None
        out[name] = series
    return out


def evaluate_template_point_in_time_symbol(
    template: Mapping[str, Any],
    symbol_data: Any,
    *,
    symbol: str = "2330",
    parameters: Mapping[str, Any] | None = None,
    decision_times: Sequence[str] | None = None,
    strict_stepwise: bool = False,
    _validated_record: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate a ``time_series`` AlphaTemplate on a single symbol strictly point-in-time.

    At each bar index ``t`` with decision timestamp ``d_t``, only observations
    satisfying ``effective_available_time <= d_t`` are visible.
    """
    if template.get("scope") != "time_series":
        raise AlphaTemplateValidationError(
            f"template {template.get('template_id')!r} has scope {template.get('scope')!r}; "
            "per-symbol point-in-time evaluator refuses cross-sectional templates"
        )
    record = _validated_record if _validated_record is not None else validate_alpha_template(template)
    params = dict(record["parameters"])
    if parameters:
        params.update(parameters)

    norm = _normalize_symbol_panel_entry(symbol, symbol_data)
    eval_dts = list(decision_times) if decision_times is not None else list(norm["decision_times"])
    features = norm["features"]

    fast_pit_env = (
        _resolve_fast_zero_lag_env(record, norm)
        if (not strict_stepwise and decision_times is None)
        else None
    )
    if fast_pit_env is not None:
        series, _ = _eval_node_series(record["expression"], fast_pit_env, params)
        if len(series) < len(eval_dts):
            series = ([math.nan] * (len(eval_dts) - len(series))) + list(series)
        elif len(series) > len(eval_dts):
            series = list(series[-len(eval_dts) :])
    else:
        # Step-by-step point-in-time evaluation at each decision_time d_t
        series = []
        for dt in eval_dts:
            try:
                pit_env = resolve_point_in_time_inputs(
                    {"inputs": record["inputs"]},
                    None,
                    features=features,
                    decision_time=dt,
                )
                step_series, _ = _eval_node_series(record["expression"], pit_env, params)
                val = float(step_series[-1]) if step_series and math.isfinite(step_series[-1]) else math.nan
            except FactorRuleValidationError:
                val = math.nan
            series.append(val)

    # Also resolve visible closes at each decision_time for forward return pairing
    close_obs = features.get("close", ())
    closes_at_dts: list[float] = []
    if len(close_obs) == len(eval_dts) and decision_times is None:
        closes_at_dts = list(norm["closes"])
    else:
        for dt in eval_dts:
            dt_parsed = _parse_timestamp_utc(dt, is_decision_time=True)
            visible_closes = [
                float(item["value"])
                for item in close_obs
                if _parse_timestamp_utc(
                    item.get("available_time") or item.get("event_time"),
                    is_decision_time=False,
                )
                <= dt_parsed
            ]
            closes_at_dts.append(visible_closes[-1] if visible_closes else math.nan)

    return {
        "symbol": symbol,
        "decision_times": eval_dts,
        "factor_values": series,
        "closes": closes_at_dts,
    }


def evaluate_template_point_in_time_panel(
    template: Mapping[str, Any],
    universe: Mapping[str, Any],
    *,
    parameters: Mapping[str, Any] | None = None,
    strict_stepwise: bool = False,
) -> dict[str, dict[str, Any]]:
    """Evaluate a ``time_series`` AlphaTemplate point-in-time across a multi-symbol universe."""
    if template.get("scope") != "time_series":
        raise AlphaTemplateValidationError(
            f"template {template.get('template_id')!r} has scope {template.get('scope')!r}; "
            "per-symbol point-in-time evaluator refuses cross-sectional templates"
        )
    validated_record = validate_alpha_template(template)
    panel: dict[str, dict[str, Any]] = {}
    for symbol, sym_data in universe.items():
        panel[str(symbol)] = evaluate_template_point_in_time_symbol(
            validated_record,
            sym_data,
            symbol=str(symbol),
            parameters=parameters,
            strict_stepwise=strict_stepwise,
            _validated_record=validated_record,
        )
    return panel


def _spearman_ic_pandas(factors: Sequence[float], forward_returns: Sequence[float]) -> float:
    """Compute Spearman rank correlation using ``pandas.Series`` on finite pairs."""
    df = pd.DataFrame({"factor": list(factors), "ret": list(forward_returns)})
    df = df.replace([np.inf, -np.inf], np.nan).dropna()
    if len(df) < 3:
        return 0.0
    f_rank = df["factor"].rank(method="average")
    r_rank = df["ret"].rank(method="average")
    if float(f_rank.std(ddof=0)) <= 1e-12 or float(r_rank.std(ddof=0)) <= 1e-12:
        return 0.0
    corr = float(f_rank.corr(r_rank, method="pearson"))
    if not math.isfinite(corr):
        return 0.0
    return round(max(-1.0, min(1.0, corr)), 6)


def _compute_hit_rate_pandas(factors: Sequence[float], forward_returns: Sequence[float]) -> float:
    """Compute directional hit rate in ``[0, 1]`` using ``pandas``."""
    df = pd.DataFrame({"factor": list(factors), "ret": list(forward_returns)})
    df = df.replace([np.inf, -np.inf], np.nan).dropna()
    if len(df) == 0:
        return 0.0
    f_ser = df["factor"]
    r_ser = df["ret"]
    # If factor is strictly one-sided (e.g. volatility or price ratio > 0), center around median
    if float(f_ser.min()) >= 0.0 or float(f_ser.max()) <= 0.0:
        f_centered = f_ser - float(f_ser.median())
    else:
        f_centered = f_ser
    active = f_centered.abs() > 1e-12
    if int(active.sum()) == 0:
        return 0.5
    f_sign = np.sign(f_centered[active])
    r_sign = np.sign(r_ser[active])
    hits = (f_sign == r_sign).astype(float)
    return round(float(hits.mean()), 6)


def _compute_symbol_turnover_pandas(
    factors: Sequence[float],
) -> tuple[dict[str, float], float]:
    """Compute rank-weight turnover across horizons and 1-day rank autocorrelation."""
    ser = pd.Series(list(factors), dtype="float64").replace([np.inf, -np.inf], np.nan).dropna()
    if len(ser) < 3 or float(ser.std(ddof=0)) <= 1e-12:
        return {f"{h}d": 0.0 for h in EVALUATION_HORIZONS}, 1.0
    # Rank-normalized signal weight in [-1, 1]
    weights = ser.rank(pct=True, method="average") * 2.0 - 1.0
    turnover_by_h: dict[str, float] = {}
    for h in EVALUATION_HORIZONS:
        if len(weights) <= h:
            turnover_by_h[f"{h}d"] = 0.0
            continue
        delta = (weights - weights.shift(h)).dropna().abs() * 0.5
        val = float(delta.mean()) if len(delta) > 0 else 0.0
        turnover_by_h[f"{h}d"] = round(max(0.0, min(1.0, val)), 6)

    lag1 = weights.shift(1)
    valid = pd.DataFrame({"w": weights, "l1": lag1}).dropna()
    if len(valid) >= 3 and float(valid["w"].std(ddof=0)) > 1e-12 and float(valid["l1"].std(ddof=0)) > 1e-12:
        ac1 = float(valid["w"].corr(valid["l1"], method="pearson"))
        ac1 = round(max(-1.0, min(1.0, ac1)), 6) if math.isfinite(ac1) else 0.0
    else:
        ac1 = 0.0
    return turnover_by_h, ac1


def _compute_forward_returns(closes: Sequence[float], horizon: int) -> list[float]:
    n = len(closes)
    out = [math.nan] * n
    for t in range(n - horizon):
        c_now = closes[t]
        c_fut = closes[t + horizon]
        if math.isfinite(c_now) and math.isfinite(c_fut) and abs(c_now) > 1e-12:
            out[t] = (c_fut - c_now) / c_now
    return out


def compute_template_evaluation_metrics(
    panel: Mapping[str, Mapping[str, Any]],
    *,
    horizons: Sequence[int] = EVALUATION_HORIZONS,
) -> dict[str, Any]:
    """Compute per-symbol and pooled 1d/5d/20d Spearman IC, hit rate, turnover, and IC decay."""
    per_symbol_ic: dict[str, dict[str, float]] = {}
    per_symbol: dict[str, dict[str, Any]] = {}
    pooled_factors_by_h: dict[int, list[float]] = {h: [] for h in horizons}
    pooled_returns_by_h: dict[int, list[float]] = {h: [] for h in horizons}
    pooled_centered_factors_by_h: dict[int, list[float]] = {h: [] for h in horizons}
    turnover_1d_list: list[float] = []
    turnover_by_h_lists: dict[str, list[float]] = {f"{h}d": [] for h in horizons}
    autocorr_list: list[float] = []
    total_valid_bars = 0

    for symbol in sorted(panel.keys()):
        sym_entry = panel[symbol]
        factors = [float(x) for x in sym_entry["factor_values"]]
        closes = [float(x) for x in sym_entry["closes"]]
        finite_f = [x for x in factors if math.isfinite(x)]
        total_valid_bars += len(finite_f)

        # Within-symbol rank-standardized factor for pooled cross-symbol comparability
        f_ser = pd.Series(factors, dtype="float64").replace([np.inf, -np.inf], np.nan)
        if int(f_ser.notna().sum()) >= 3 and float(f_ser.std(ddof=0)) > 1e-12:
            f_norm_list = (f_ser.rank(pct=True, method="average") * 2.0 - 1.0).tolist()
        else:
            f_norm_list = factors

        sym_ic: dict[str, float | None] = {}
        sym_hit: dict[str, float | None] = {}
        sym_obs: dict[str, int] = {}
        for h in horizons:
            h_key = f"{h}d"
            fwd_ret = _compute_forward_returns(closes, h)
            sym_obs[h_key] = sum(
                1 for f_raw, r_val in zip(factors, fwd_ret)
                if math.isfinite(f_raw) and math.isfinite(r_val)
            )
            # Below MIN_IC_OBSERVATIONS (including zero) the metric is absent, never estimated.
            enough = sym_obs[h_key] >= MIN_IC_OBSERVATIONS
            sym_ic[h_key] = _spearman_ic_pandas(factors, fwd_ret) if enough else None
            sym_hit[h_key] = _compute_hit_rate_pandas(factors, fwd_ret) if enough else None
            for f_raw, f_norm, r_val in zip(factors, f_norm_list, fwd_ret):
                if math.isfinite(f_raw) and math.isfinite(r_val):
                    pooled_factors_by_h[h].append(
                        float(f_norm) if math.isfinite(f_norm) else float(f_raw)
                    )
                    pooled_returns_by_h[h].append(float(r_val))
                    pooled_centered_factors_by_h[h].append(
                        float(f_norm) if math.isfinite(f_norm) else float(f_raw)
                    )

        sym_turnover_by_h, sym_ac1 = _compute_symbol_turnover_pandas(factors)
        turnover_1d_list.append(sym_turnover_by_h.get("1d", 0.0))
        for h_key, t_val in sym_turnover_by_h.items():
            if h_key in turnover_by_h_lists:
                turnover_by_h_lists[h_key].append(t_val)
        autocorr_list.append(sym_ac1)

        per_symbol_ic[symbol] = sym_ic
        per_symbol[symbol] = {
            "ic": sym_ic,
            "hit_rate": sym_hit.get("1d"),
            "hit_rate_by_horizon": sym_hit,
            "turnover": sym_turnover_by_h.get("1d", 0.0),
            "turnover_by_horizon": sym_turnover_by_h,
            "autocorrelation_1d": sym_ac1,
            "valid_bars": len(finite_f),
            "observations_by_horizon": sym_obs,
            "insufficient_by_horizon": {
                k: v < MIN_IC_OBSERVATIONS for k, v in sym_obs.items()
            },
        }

    pooled_ic: dict[str, float | None] = {}
    mean_symbol_ic: dict[str, float | None] = {}
    hit_rate_by_horizon: dict[str, float | None] = {}
    for h in horizons:
        h_key = f"{h}d"
        enough = len(pooled_returns_by_h[h]) >= MIN_IC_OBSERVATIONS
        pooled_ic[h_key] = (
            _spearman_ic_pandas(pooled_factors_by_h[h], pooled_returns_by_h[h]) if enough else None
        )
        sym_vals = [
            v for s in sorted(per_symbol_ic) if (v := per_symbol_ic[s][h_key]) is not None
        ]
        mean_symbol_ic[h_key] = round(float(np.mean(sym_vals)), 6) if sym_vals else None
        hit_rate_by_horizon[h_key] = (
            _compute_hit_rate_pandas(pooled_centered_factors_by_h[h], pooled_returns_by_h[h])
            if enough
            else None
        )

    turnover_by_horizon = {
        h_key: round(float(np.mean(vals)) if vals else 0.0, 6)
        for h_key, vals in turnover_by_h_lists.items()
    }
    overall_turnover = turnover_by_horizon.get("1d", 0.0)
    overall_hit_rate = hit_rate_by_horizon.get("1d")
    mean_ac1 = round(float(np.mean(autocorr_list)) if autocorr_list else 0.0, 6)

    ic_1d = pooled_ic.get("1d")
    ic_5d = pooled_ic.get("5d")
    ic_20d = pooled_ic.get("20d")

    def _diff(a: float | None, b: float | None) -> float | None:
        return round(a - b, 6) if a is not None and b is not None else None

    abs_1d = abs(ic_1d) if ic_1d is not None else None
    abs_20d = abs(ic_20d) if ic_20d is not None else None
    decay_ratio: float | None = None
    if ic_1d is not None and ic_20d is not None and abs(ic_1d) > 1e-6:
        decay_ratio = round(ic_20d / ic_1d, 6)
    # OLS slope of IC across horizons (1, 5, 20); only when all three are measured
    slope_per_day: float | None = None
    if ic_1d is not None and ic_5d is not None and ic_20d is not None:
        x_h = np.array([1.0, 5.0, 20.0], dtype="float64")
        y_ic = np.array([ic_1d, ic_5d, ic_20d], dtype="float64")
        slope_per_day = round(float(np.cov(x_h, y_ic, bias=True)[0, 1] / np.var(x_h)), 6)
    half_life_days: float | None = None
    if abs_1d is not None and abs_20d is not None and abs_1d > abs_20d and abs_20d > 1e-6:
        rate = math.log(abs_1d / abs_20d) / 19.0
        half_life_days = round(math.log(2.0) / rate, 4) if rate > 1e-9 else None

    decay_summary = {
        "1d": ic_1d,
        "5d": ic_5d,
        "20d": ic_20d,
        "ic_change_1d_to_5d": _diff(ic_5d, ic_1d),
        "ic_change_1d_to_20d": _diff(ic_20d, ic_1d),
        "abs_ic_decay_1d_to_20d": _diff(abs_1d, abs_20d),
        "decay_ratio_20d_over_1d": decay_ratio,
        "slope_per_day": slope_per_day,
        "half_life_days": half_life_days,
    }

    pooled_obs = {f"{h}d": len(pooled_returns_by_h[h]) for h in horizons}
    return {
        "horizons": list(horizons),
        "observations_by_horizon": pooled_obs,
        "insufficient_by_horizon": {
            k: v < MIN_IC_OBSERVATIONS for k, v in pooled_obs.items()
        },
        "min_ic_observations": MIN_IC_OBSERVATIONS,
        "per_symbol_ic": per_symbol_ic,
        "per_symbol": per_symbol,
        "pooled_ic": pooled_ic,
        "mean_symbol_ic": mean_symbol_ic,
        "ic_1d": ic_1d,
        "ic_5d": ic_5d,
        "ic_20d": ic_20d,
        "hit_rate": overall_hit_rate,
        "hit_rate_by_horizon": hit_rate_by_horizon,
        "turnover": overall_turnover,
        "turnover_by_horizon": turnover_by_horizon,
        "autocorrelation_1d": mean_ac1,
        "decay": decay_summary,
        "ic_decay": decay_summary,
        "valid_observations": total_valid_bars,
    }


class IntradayEvaluationUnavailable(TaiwanEvaluationDataError):
    """Intraday IC cannot be computed from governed minute bars (reported, never substituted)."""


def _compute_forward_returns_in_session(
    opens: Sequence[float],
    closes: Sequence[float],
    sessions: Sequence[str],
    horizon: int,
    *,
    cross_session: bool = False,
) -> list[float]:
    """Return realised after the decision bar ``t``: ``open[t+1] -> close[t+horizon]``.

    The factor at bar ``t`` only uses data through bar ``t``'s close, so the entry is the NEXT
    bar's open (same rule as the backtest) and the exit is the close of the ``horizon``-th bar
    after ``t``.  A window that would cross the session boundary is NaN unless ``cross_session``.
    """
    n = len(closes)
    out = [math.nan] * n
    for t in range(n - horizon):
        if not cross_session and sessions[t] != sessions[t + horizon]:
            continue
        entry, exit_ = opens[t + 1], closes[t + horizon]
        if math.isfinite(entry) and math.isfinite(exit_) and abs(entry) > 1e-12:
            out[t] = (exit_ - entry) / entry
    return out


def compute_intraday_ic_metrics(
    panel: Mapping[str, Mapping[str, Any]],
    *,
    bar_frequency: str,
    horizons: Sequence[int] = INTRADAY_EVALUATION_HORIZONS,
    cross_session: bool = False,
    source_snapshot: Mapping[str, Any] | None = None,
    availability_ceiling: Any = None,
) -> dict[str, Any]:
    """Pooled/per-symbol Spearman IC at minute-bar horizons (1, 5, 15, 30 bars) for an intraday template.

    ``panel[symbol]`` carries parallel ``factor_values``, ``opens``, ``closes`` and the real
    ``bar_starts`` timestamps (several bars per date are fine; the session is derived from the
    timestamp).  Output is labelled ``replay``; it is historical evidence only.

    Governed boundary: ``source_snapshot`` (reconciled, hashed) and ``availability_ceiling`` are mandatory,
    every entry needs ``bar_availability_ts`` (all at or before the ceiling) and must not be flagged
    quarantined / partial / waived / unreconciled; otherwise :class:`IntradayEvaluationUnavailable`.
    """
    from services.research.vectorbt.adapter.vectorbt_adapter import (
        _session_of,
        bars_per_session,
        bars_per_year,
        is_intraday_frequency,
    )

    if not is_intraday_frequency(bar_frequency):
        raise IntradayEvaluationUnavailable(f"bar_frequency {bar_frequency!r} is not an intraday frequency")
    if not panel:
        raise IntradayEvaluationUnavailable("no governed minute bars supplied; no daily/synthetic substitute")
    if (
        not isinstance(source_snapshot, Mapping)
        or source_snapshot.get("reconciled_only") is not True
        or not source_snapshot.get("content_sha256")
    ):
        raise IntradayEvaluationUnavailable("a reconciled source_snapshot is required for minute IC")
    ceiling_dt = _as_aware_dt(availability_ceiling, "availability_ceiling")
    for symbol, entry in panel.items():
        if any(entry.get(flag) for flag in ("quarantined", "partial", "waived", "unreconciled")):
            raise IntradayEvaluationUnavailable(f"{symbol}: quarantined/partial/waived bars are not usable")
        avail = entry.get("bar_availability_ts")
        if not avail or len(avail) != len(entry.get("bar_starts") or ()):
            raise IntradayEvaluationUnavailable(f"{symbol}: bar_availability_ts per bar is required")
        if any(_as_aware_dt(a, f"{symbol} bar_availability_ts") > ceiling_dt for a in avail):
            raise IntradayEvaluationUnavailable(f"{symbol}: bars not available by the replay ceiling")
    per_symbol_ic: dict[str, dict[str, float | None]] = {}
    pooled_f: dict[int, list[float]] = {h: [] for h in horizons}
    pooled_r: dict[int, list[float]] = {h: [] for h in horizons}
    for symbol in sorted(panel):
        entry = panel[symbol]
        starts = [str(x) for x in entry.get("bar_starts") or ()]
        factors = [float(x) for x in entry.get("factor_values") or ()]
        opens = [float(x) for x in entry.get("opens") or ()]
        closes = [float(x) for x in entry.get("closes") or ()]
        if not starts or not (len(starts) == len(factors) == len(opens) == len(closes)):
            raise IntradayEvaluationUnavailable(
                f"{symbol}: bar_starts/factor_values/opens/closes must be non-empty and equal length"
            )
        if len(set(starts)) != len(starts) or starts != sorted(starts):
            raise IntradayEvaluationUnavailable(f"{symbol}: bar_starts must be unique and ordered")
        sessions = [_session_of(x) for x in starts]
        f_ser = pd.Series(factors, dtype="float64").replace([np.inf, -np.inf], np.nan)
        norm = (
            (f_ser.rank(pct=True, method="average") * 2.0 - 1.0).tolist()
            if int(f_ser.notna().sum()) >= 3 and float(f_ser.std(ddof=0)) > 1e-12
            else factors
        )
        sym_ic: dict[str, float | None] = {}
        for h in horizons:
            fwd = _compute_forward_returns_in_session(opens, closes, sessions, h, cross_session=cross_session)
            pairs = [(f, r) for f, r in zip(factors, fwd) if math.isfinite(f) and math.isfinite(r)]
            sym_ic[f"{h}b"] = _spearman_ic_pandas(*zip(*pairs)) if len(pairs) >= MIN_IC_OBSERVATIONS else None
            for f_norm, f_raw, r in zip(norm, factors, fwd):
                if math.isfinite(f_raw) and math.isfinite(r):
                    pooled_f[h].append(float(f_norm) if math.isfinite(f_norm) else f_raw)
                    pooled_r[h].append(float(r))
        per_symbol_ic[symbol] = sym_ic
    pooled_ic = {
        f"{h}b": (_spearman_ic_pandas(pooled_f[h], pooled_r[h]) if len(pooled_r[h]) >= MIN_IC_OBSERVATIONS else None)
        for h in horizons
    }
    obs = {f"{h}b": len(pooled_r[h]) for h in horizons}
    return {
        "evidence_mode": "replay",
        "live_or_paper_evidence": False,
        "source_snapshot": copy.deepcopy(dict(source_snapshot)),
        "availability_ceiling": ceiling_dt.isoformat(),
        "bar_frequency": bar_frequency,
        "bars_per_session": bars_per_session(bar_frequency),
        "bars_per_year": bars_per_year(bar_frequency),
        "horizons": list(horizons),
        "horizon_unit": "bars",
        "return_definition": "open[t+1] -> close[t+h], within session" if not cross_session else "open[t+1] -> close[t+h]",
        "cross_session": cross_session,
        "pooled_ic": pooled_ic,
        "per_symbol_ic": per_symbol_ic,
        "observations_by_horizon": obs,
        "insufficient_by_horizon": {k: v < MIN_IC_OBSERVATIONS for k, v in obs.items()},
        "min_ic_observations": MIN_IC_OBSERVATIONS,
    }


def attach_intraday_metrics(daily_metrics: Mapping[str, Any], intraday_metrics: Mapping[str, Any]) -> dict[str, Any]:
    """Report the intraday horizon set NEXT TO the unchanged daily metrics (never replacing them)."""
    merged = dict(daily_metrics)
    merged["intraday"] = dict(intraday_metrics)
    return merged


def _as_aware_dt(value: Any, label: str) -> datetime:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value.strip():
        try:
            dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError as exc:
            raise IntradayEvaluationUnavailable(f"{label} is not an ISO timestamp: {value!r}") from exc
    else:
        raise IntradayEvaluationUnavailable(f"{label} is missing")
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise IntradayEvaluationUnavailable(f"{label} must be timezone-aware")
    return dt


def govern_intraday_replay_dataset(replay_dataset: Mapping[str, Any]) -> tuple[str, dict[str, list[dict[str, Any]]], dict[str, Any]]:
    """Governed boundary for minute evaluation: clean reconciled replay history or unavailable.

    Requires the dataset produced by ``build_intraday_replay_dataset`` (reconciled ``tw_price_1m`` only):
    replay label + ``bar_end`` clock + ceiling, a ``source_snapshot`` whose content hash matches the
    records, and every bar real-available at or before the ceiling and neither quarantined, partial,
    waived nor unreconciled.  Anything else raises :class:`IntradayEvaluationUnavailable`; there is no
    daily / synthetic fallback.  Returns ``(bar_frequency, records_by_symbol, replay_meta)``.
    """
    from services.research.vectorbt.adapter.vectorbt_adapter import (
        INTRADAY_DATASETS,
        _sha256_json,
        is_intraday_frequency,
        normalize_data_frequency,
    )

    if not isinstance(replay_dataset, Mapping):
        raise IntradayEvaluationUnavailable("intraday evaluation requires a governed replay dataset")
    try:
        frequency = normalize_data_frequency(str(replay_dataset.get("data_frequency") or ""))
    except Exception as exc:  # noqa: BLE001 - any unknown frequency is simply unavailable
        raise IntradayEvaluationUnavailable(f"unsupported data_frequency: {exc}") from exc
    if not is_intraday_frequency(frequency):
        raise IntradayEvaluationUnavailable(f"data_frequency {frequency!r} is not intraday; no daily substitute")
    replay = replay_dataset.get("replay")
    if not isinstance(replay, Mapping) or replay.get("label") != "replay" or replay.get("clock") != "bar_end":
        raise IntradayEvaluationUnavailable("replay declaration (label 'replay', clock 'bar_end') is required")
    snapshot = replay.get("source_snapshot")
    if (
        not isinstance(snapshot, Mapping)
        or snapshot.get("reconciled_only") is not True
        or snapshot.get("source_dataset") != "tw_price_1m"
        or not snapshot.get("content_sha256")
    ):
        raise IntradayEvaluationUnavailable("a reconciled tw_price_1m source_snapshot with content_sha256 is required")
    ceiling = _as_aware_dt(replay.get("availability_ceiling"), "replay.availability_ceiling")
    records = replay_dataset.get("records")
    if not isinstance(records, Sequence) or isinstance(records, (str, bytes)) or not records:
        raise IntradayEvaluationUnavailable("no governed minute bars supplied; no daily/synthetic substitute")
    if _sha256_json(list(records)) != snapshot["content_sha256"]:
        raise IntradayEvaluationUnavailable("records do not match the source_snapshot content hash")
    by_symbol: dict[str, list[dict[str, Any]]] = {}
    for rec in records:
        if not isinstance(rec, Mapping):
            raise IntradayEvaluationUnavailable("each minute record must be a mapping")
        sym = str(rec.get("instrument") or "")
        if not sym:
            raise IntradayEvaluationUnavailable("minute record has no instrument")
        if any(rec.get(flag) for flag in ("quarantined", "partial", "waived", "unreconciled")):
            raise IntradayEvaluationUnavailable(f"{sym}: quarantined/partial/waived bar is not usable")
        if rec.get("dataset") not in (None, INTRADAY_DATASETS[frequency]):
            raise IntradayEvaluationUnavailable(f"{sym}: record is bound to {rec.get('dataset')!r}")
        if _as_aware_dt(rec.get("bar_availability_ts"), f"{sym} bar_availability_ts") > ceiling:
            raise IntradayEvaluationUnavailable(f"{sym}: bar not available by the replay ceiling")
        _as_aware_dt(rec.get("bar_start"), f"{sym} bar_start")
        _as_aware_dt(rec.get("bar_end"), f"{sym} bar_end")
        by_symbol.setdefault(sym, []).append(dict(rec))
    meta = {
        "evidence_mode": "replay",
        "live_or_paper_evidence": False,
        "source_snapshot": copy.deepcopy(dict(snapshot)),
        "availability_ceiling": ceiling.isoformat(),
        "clock": "bar_end",
    }
    return frequency, by_symbol, meta


def _iso(value: Any) -> str:
    return value.isoformat() if isinstance(value, datetime) else str(value)


_MINUTE_BAR_FIELDS = ("open", "high", "low", "close", "volume")


def _minute_bound_template(
    record: Mapping[str, Any],
    frequency: str,
    available_fields: Sequence[str] = _MINUTE_BAR_FIELDS,
) -> dict[str, Any]:
    """Rebind a price/volume template onto the governed minute dataset; other inputs are unavailable."""
    from services.registry.factor_rule import PRICE_VOLUME_DATASETS
    from services.research.vectorbt.adapter.vectorbt_adapter import INTRADAY_DATASETS

    minute_ds = INTRADAY_DATASETS[frequency]
    bound = copy.deepcopy(dict(record))
    new_inputs = []
    for item in bound["inputs"]:
        if item.get("dataset") not in PRICE_VOLUME_DATASETS:
            raise IntradayEvaluationUnavailable(
                f"input {item.get('name')!r} ({item.get('dataset')}) has no minute-bar form"
            )
        required = item.get("field") or item.get("name")
        if required not in available_fields:
            raise IntradayEvaluationUnavailable(
                f"required minute input {required!r} is missing from governed minute bars; "
                "no synthesized or daily substitute"
            )
        new_inputs.append({**item, "dataset": minute_ds, "availability_lag_days": 0})
    bound["inputs"] = new_inputs
    return bound


def evaluate_intraday_replay_template(
    record: Mapping[str, Any],
    replay_dataset: Mapping[str, Any],
    *,
    parameters: Mapping[str, Any] | None = None,
    horizons: Sequence[int] = INTRADAY_EVALUATION_HORIZONS,
) -> dict[str, Any]:
    """Governed, frequency-aware minute evaluation of one template: factor per bar -> 1/5/15/30-bar IC."""
    frequency, by_symbol, meta = govern_intraday_replay_dataset(replay_dataset)
    present = [
        f for f in _MINUTE_BAR_FIELDS
        if by_symbol and all(
            r.get(f) is not None and math.isfinite(float(r[f])) for rows in by_symbol.values() for r in rows
        )
    ]
    bound = _minute_bound_template(record, frequency, present)
    from services.research.vectorbt.adapter.vectorbt_adapter import INTRADAY_DATASETS

    ds_name = INTRADAY_DATASETS[frequency]
    panel: dict[str, dict[str, Any]] = {}
    for symbol, rows in sorted(by_symbol.items()):
        rows.sort(key=lambda r: _as_aware_dt(r["bar_start"], "bar_start"))
        decision_times = [_iso(r["bar_end"]) for r in rows]  # explicit simulated replay clock
        features: dict[str, Any] = {}
        for fld in ("open", "high", "low", "close", "volume"):
            obs = [
                {
                    "value": float(r[fld]),
                    "event_time": _iso(r["bar_end"]),
                    "available_time": _iso(r["bar_end"]),  # simulated clock; real availability kept below
                    "dataset": ds_name,
                    "field": fld,
                    "real_available_time": _iso(r["bar_availability_ts"]),
                }
                for r in rows
            ]
            features[fld] = obs
        features[ds_name] = {k: v for k, v in features.items() if k in ("open", "high", "low", "close", "volume")}
        sym = evaluate_template_point_in_time_symbol(
            bound,
            {"decision_times": decision_times, "features": features, "dataset": ds_name},
            symbol=symbol,
            parameters=parameters,
            strict_stepwise=True,
        )
        panel[symbol] = {
            "bar_starts": [_iso(r["bar_start"]) for r in rows],
            "opens": [float(r["open"]) for r in rows],
            "closes": [float(r["close"]) for r in rows],
            "factor_values": list(sym["factor_values"]),
            "bar_availability_ts": [_iso(r["bar_availability_ts"]) for r in rows],
        }
    metrics = compute_intraday_ic_metrics(
        panel, bar_frequency=frequency, horizons=horizons,
        source_snapshot=meta["source_snapshot"], availability_ceiling=meta["availability_ceiling"],
    )
    metrics["available"] = True
    metrics["clock"] = meta["clock"]
    return metrics


def _intraday_report(
    record: Mapping[str, Any], replay_dataset: Mapping[str, Any], parameters: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """Dataset-level governance failures raise; template-level gaps are reported as unavailable."""
    govern_intraday_replay_dataset(replay_dataset)
    try:
        return evaluate_intraday_replay_template(record, replay_dataset, parameters=parameters)
    except IntradayEvaluationUnavailable as exc:
        return {"available": False, "reason": str(exc), "evidence_mode": "replay", "live_or_paper_evidence": False}


def _panel_correlation(
    panel_a: Mapping[str, Mapping[str, Any]],
    panel_b: Mapping[str, Mapping[str, Any]],
) -> float:
    """Compute time-series correlation between two evaluated factor panels across symbols."""
    common_symbols = sorted(set(panel_a.keys()) & set(panel_b.keys()))
    if not common_symbols:
        return 0.0

    weighted_pearson_num = 0.0
    weighted_spearman_num = 0.0
    total_weight = 0

    for sym in common_symbols:
        fa = panel_a[sym]["factor_values"]
        fb = panel_b[sym]["factor_values"]
        n = min(len(fa), len(fb))
        if n < 3:
            continue
        df = pd.DataFrame({"a": list(fa[-n:]), "b": list(fb[-n:])})
        df = df.replace([np.inf, -np.inf], np.nan).dropna()
        m = len(df)
        if m < 3:
            continue
        std_a = float(df["a"].std(ddof=0))
        std_b = float(df["b"].std(ddof=0))
        if std_a <= 1e-12 or std_b <= 1e-12:
            continue
        p_corr = float(df["a"].corr(df["b"], method="pearson"))
        s_corr = float(
            df["a"].rank(method="average").corr(df["b"].rank(method="average"), method="pearson")
        )
        if math.isfinite(p_corr):
            weighted_pearson_num += m * p_corr
        if math.isfinite(s_corr):
            weighted_spearman_num += m * s_corr
        total_weight += m

    if total_weight == 0:
        return 0.0
    mean_pearson = weighted_pearson_num / total_weight
    mean_spearman = weighted_spearman_num / total_weight
    best = max(mean_pearson, mean_spearman)
    return round(max(-1.0, min(1.0, best)), 6)


def compute_active_template_redundancy(
    template_id: str,
    candidate_panel: Mapping[str, Mapping[str, Any]],
    active_panels: Mapping[str, Mapping[str, Mapping[str, Any]]],
    *,
    threshold: float = REDUNDANCY_CORRELATION_THRESHOLD,
    candidate_status: str = "draft",
) -> dict[str, Any]:
    """Compare ``candidate_panel`` against every ``active`` template panel.

    If correlation with any active template (excluding ``template_id`` itself)
    exceeds ``threshold`` (default ``0.9``), marks ``duplicate_of`` with the
    highest-correlated active template ID.
    """
    correlations: dict[str, float] = {}
    best_active_id: str | None = None
    best_corr: float | None = None

    for active_id in sorted(active_panels.keys()):
        if active_id == template_id:
            continue
        corr = _panel_correlation(candidate_panel, active_panels[active_id])
        correlations[active_id] = corr
        if best_corr is None or corr > best_corr:
            best_corr = corr
            best_active_id = active_id

    duplicate_of: str | None = None
    if (
        candidate_status != "active"
        and best_active_id is not None
        and best_corr is not None
        and best_corr > threshold
    ):
        duplicate_of = best_active_id

    return {
        "active_correlations": correlations,
        "max_active_correlation": best_corr,
        "duplicate_of": duplicate_of,
        "redundancy_threshold": threshold,
    }


def evaluate_single_alpha_template(
    template: Mapping[str, Any],
    universe: Mapping[str, Any] | None = None,
    *,
    active_templates: Sequence[Mapping[str, Any]] = (),
    active_panels: Mapping[str, Mapping[str, Mapping[str, Any]]] | None = None,
    parameters: Mapping[str, Any] | None = None,
    strict_stepwise: bool = False,
    redundancy_threshold: float = REDUNDANCY_CORRELATION_THRESHOLD,
    intraday_replay_dataset: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate a single ``time_series`` AlphaTemplate on Taiwan point-in-time data.

    ``intraday_replay_dataset`` (from ``build_intraday_replay_dataset``) adds governed minute 1/5/15/30-bar
    IC under ``intraday`` next to the unchanged daily metrics; omitted -> output is exactly the daily result.
    """
    eval_universe = load_taiwan_evaluation_universe(universe)
    record = validate_alpha_template(template)
    template_id = record["template_id"]
    panel = evaluate_template_point_in_time_panel(
        record,
        eval_universe,
        parameters=parameters,
        strict_stepwise=strict_stepwise,
    )
    metrics = compute_template_evaluation_metrics(panel)

    resolved_active_panels: dict[str, Mapping[str, Mapping[str, Any]]] = (
        dict(active_panels) if active_panels is not None else {}
    )
    for act_tmpl in active_templates:
        if act_tmpl.get("scope") != "time_series":
            continue
        act_id = str(act_tmpl["template_id"])
        if act_id not in resolved_active_panels:
            resolved_active_panels[act_id] = evaluate_template_point_in_time_panel(
                act_tmpl,
                eval_universe,
                strict_stepwise=strict_stepwise,
            )

    redundancy = compute_active_template_redundancy(
        template_id,
        panel,
        resolved_active_panels,
        threshold=redundancy_threshold,
        candidate_status=str(record.get("status", "draft")),
    )

    result = {
        "template_id": template_id,
        "name": record["name"],
        "family": record["family"],
        "scope": record["scope"],
        "status": "evaluated" if record["status"] == "draft" else record["status"],
        "duplicate_of": redundancy["duplicate_of"],
        "active_correlations": redundancy["active_correlations"],
        "max_active_correlation": redundancy["max_active_correlation"],
        **metrics,
    }
    if intraday_replay_dataset is not None:
        result = attach_intraday_metrics(result, _intraday_report(record, intraday_replay_dataset, parameters))
    return result


def evaluate_alpha_template_library(
    templates: Sequence[Mapping[str, Any]] | None = None,
    *,
    universe: Mapping[str, Any] | None = None,
    include_cross_sectional: bool = False,
    strict_stepwise: bool = False,
    redundancy_threshold: float = REDUNDANCY_CORRELATION_THRESHOLD,
    intraday_replay_dataset: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate a collection of AlphaTemplates (default: full checked-in seed library).

    With ``intraday_replay_dataset`` each evaluation also carries a governed ``intraday`` block.
    """
    eval_universe = load_taiwan_evaluation_universe(universe)
    raw_templates = list(templates) if templates is not None else load_library_templates()
    validated_templates = [validate_alpha_template(t) for t in raw_templates]

    # Step 1: Evaluate point-in-time panels for all time_series templates
    panels: dict[str, dict[str, dict[str, Any]]] = {}
    skipped_cross_sectional: list[str] = []

    for record in validated_templates:
        tid = record["template_id"]
        if record["scope"] != "time_series":
            if include_cross_sectional:
                raise AlphaTemplateValidationError(
                    f"template {tid!r} has scope {record['scope']!r}; per-symbol evaluator refuses cross-sectional templates"
                )
            skipped_cross_sectional.append(tid)
            continue
        panels[tid] = evaluate_template_point_in_time_panel(
            record,
            eval_universe,
            strict_stepwise=strict_stepwise,
        )

    # Step 2: Identify active time_series templates for redundancy check
    active_panels: dict[str, Mapping[str, Mapping[str, Any]]] = {
        record["template_id"]: panels[record["template_id"]]
        for record in validated_templates
        if record["scope"] == "time_series"
        and record.get("status") == "active"
        and record["template_id"] in panels
    }

    # Step 3: Compute metrics and active-template redundancy for each time_series template
    evaluations: dict[str, dict[str, Any]] = {}
    duplicates_detected: dict[str, str] = {}

    for record in validated_templates:
        tid = record["template_id"]
        if record["scope"] != "time_series":
            continue
        panel = panels[tid]
        metrics = compute_template_evaluation_metrics(panel)
        redundancy = compute_active_template_redundancy(
            tid,
            panel,
            active_panels,
            threshold=redundancy_threshold,
            candidate_status=str(record.get("status", "draft")),
        )
        dup_of = redundancy["duplicate_of"]
        if dup_of is not None:
            duplicates_detected[tid] = dup_of

        evaluations[tid] = {
            "template_id": tid,
            "name": record["name"],
            "family": record["family"],
            "scope": record["scope"],
            "status": "evaluated" if record["status"] == "draft" else record["status"],
            "duplicate_of": dup_of,
            "active_correlations": redundancy["active_correlations"],
            "max_active_correlation": redundancy["max_active_correlation"],
            **metrics,
        }
        if intraday_replay_dataset is not None:
            evaluations[tid] = attach_intraday_metrics(
                evaluations[tid], _intraday_report(record, intraday_replay_dataset)
            )

    return {
        "symbols": sorted(eval_universe.keys()),
        "horizons": list(EVALUATION_HORIZONS),
        "evaluated_count": len(evaluations),
        "skipped_cross_sectional_count": len(skipped_cross_sectional),
        "skipped_cross_sectional_ids": skipped_cross_sectional,
        "active_template_ids": sorted(active_panels.keys()),
        "duplicates_detected": duplicates_detected,
        "evaluations": evaluations,
    }


def run_alpha_template_evaluation(
    *,
    research_store: Any,
    registry_service: RegistryService | None = None,
    template_ids: Sequence[str] | None = None,
    templates: Sequence[Mapping[str, Any]] | None = None,
    universe: Mapping[str, Any] | None = None,
    run_id: str | None = None,
    task_id: str | None = None,
    strict_stepwise: bool = False,
    redundancy_threshold: float = REDUNDANCY_CORRELATION_THRESHOLD,
    actor: dict[str, Any] | None = None,
    evaluation_context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Run Taiwan point-in-time evaluation, persist a research run, and link ``evaluation_ref``.

    1. Loads templates from ``registry_service`` (ensuring built-in templates are
       registered when ``registry_service`` is provided) or ``templates``.
    2. Evaluates all selected ``time_series`` templates (and all ``active``
       templates for redundancy comparison) on governed Taiwan point-in-time data.
    3. Stores the research task, completed research run (``rrun-...``), and
       evaluation artifact (``rart-...``) in ``research_store``.
    4. Updates each evaluated template in ``registry_service`` so
       ``template.evaluation_ref == run_id``, ``template.status == "evaluated"``
       (for draft templates), and ``template.duplicate_of`` is set whenever
       correlation with an ``active`` template exceeds ``0.9``.
    """
    if registry_service is not None and templates is None:
        ensure_builtin_alpha_templates_once(registry_service)
        entries = list_alpha_template_views(registry_service)
        all_registry_templates: list[dict[str, Any]] = []
        for view in entries:
            meta_tmpl = (view.entry.metadata or {}).get(ALPHA_TEMPLATE_METADATA_KEY)
            if isinstance(meta_tmpl, Mapping):
                all_registry_templates.append(copy.deepcopy(dict(meta_tmpl)))
        source_templates = all_registry_templates
    elif templates is not None:
        source_templates = [copy.deepcopy(dict(t)) for t in templates]
    else:
        source_templates = load_library_templates()

    if template_ids is not None:
        wanted = set(str(tid) for tid in template_ids)
        # Always include any active time_series templates so redundancy correlation is computed against all active templates
        selected_templates = [
            t
            for t in source_templates
            if t.get("template_id") in wanted or t.get("status") == "active"
        ]
    else:
        wanted = {str(t["template_id"]) for t in source_templates}
        selected_templates = source_templates

    eval_universe = load_taiwan_evaluation_universe(universe)
    universe_provenance = summarize_universe_provenance(eval_universe)

    batch_result = evaluate_alpha_template_library(
        selected_templates,
        universe=eval_universe,
        strict_stepwise=strict_stepwise,
        redundancy_threshold=redundancy_threshold,
    )

    now = _utc_now_iso()
    resolved_task_id = str(task_id or f"rtask-alpha-eval-{uuid4().hex[:10]}")
    resolved_run_id = str(run_id or f"rrun-alpha-eval-{uuid4().hex[:10]}")
    artifact_id = f"rart-alpha-eval-{uuid4().hex[:10]}"

    target_evaluations = {
        tid: ev
        for tid, ev in batch_result["evaluations"].items()
        if tid in wanted
    }
    for ev in target_evaluations.values():
        ev["evaluation_ref"] = resolved_run_id
        if evaluation_context is not None:
            # Scope of the measurement: snapshot, symbols, history and the horizons that did not reach
            # MIN_IC_OBSERVATIONS (listed, never estimated). Evaluation never sets active/approval state.
            ev["evaluation_context"] = {
                **copy.deepcopy(dict(evaluation_context)),
                "horizons_without_enough_observations": sorted(
                    k for k, short in (ev.get("insufficient_by_horizon") or {}).items() if short
                ),
            }

    # Update Registry entries so template.evaluation_ref points to resolved_run_id
    updated_registry_ids: dict[str, str] = {}
    if registry_service is not None:
        for tid, ev in target_evaluations.items():
            view = record_alpha_template_evaluation(
                registry_service,
                tid,
                evaluation_ref=resolved_run_id,
                evaluation_summary=ev,
                duplicate_of=ev.get("duplicate_of"),
                status=ev.get("status"),
                actor=actor,
            )
            updated_registry_ids[tid] = view.entry.registry_id

    # Persist task, run, and artifact in ResearchOrchestratorStore
    if research_store is not None:
        task_record = {
            "id": resolved_task_id,
            "task_id": resolved_task_id,
            "title": "AlphaTemplate Taiwan Point-in-Time Evaluation",
            "task_type": "alpha_template_evaluation",
            "status": "completed",
            "data_provenance": universe_provenance,
            "snapshot_id": universe_provenance["snapshot_id"],
            "symbols": batch_result["symbols"],
            "horizons": batch_result["horizons"],
            "evaluated_count": len(target_evaluations),
            "created_at": now,
            "updated_at": now,
        }
        research_store.put_task(task_record)

        artifact_record = {
            "id": artifact_id,
            "artifact_id": artifact_id,
            "run_id": resolved_run_id,
            "task_id": resolved_task_id,
            "artifact_type": "alpha_template_evaluation_report",
            "schema_version": "alpha_template_evaluation.v1",
            "data_provenance": universe_provenance,
            "snapshot_id": universe_provenance["snapshot_id"],
            "symbols": batch_result["symbols"],
            "horizons": batch_result["horizons"],
            "evaluated_count": len(target_evaluations),
            "skipped_cross_sectional_count": batch_result["skipped_cross_sectional_count"],
            "active_template_ids": batch_result["active_template_ids"],
            "duplicates_detected": {
                k: v for k, v in batch_result["duplicates_detected"].items() if k in wanted
            },
            "evaluations": target_evaluations,
            "created_at": now,
        }
        research_store.put_artifact(artifact_record)

        run_record = {
            "id": resolved_run_id,
            "run_id": resolved_run_id,
            "task_id": resolved_task_id,
            "run_type": "alpha_template_evaluation",
            "status": "completed",
            "market": "TW",
            "dataset": "TWSE_Normalized",
            "data_provenance": universe_provenance,
            "snapshot_id": universe_provenance["snapshot_id"],
            "symbols": batch_result["symbols"],
            "horizons": batch_result["horizons"],
            "evaluated_count": len(target_evaluations),
            "skipped_cross_sectional_count": batch_result["skipped_cross_sectional_count"],
            "active_template_ids": batch_result["active_template_ids"],
            "duplicates_detected": {
                k: v for k, v in batch_result["duplicates_detected"].items() if k in wanted
            },
            "artifact_ids": [artifact_id],
            "registry_entries": updated_registry_ids,
            "evaluations": target_evaluations,
            "started_at": now,
            "completed_at": now,
            "updated_at": now,
        }
        research_store.put_run(run_record)
        research_store.append_event(
            {
                "event_id": f"revt-{uuid4().hex[:10]}",
                "run_id": resolved_run_id,
                "task_id": resolved_task_id,
                "event_type": "alpha_template_evaluation.completed",
                "timestamp": now,
                "payload": {
                    "evaluated_count": len(target_evaluations),
                    "duplicates_detected": run_record["duplicates_detected"],
                    "artifact_id": artifact_id,
                },
            }
        )
    else:
        run_record = {
            "id": resolved_run_id,
            "run_id": resolved_run_id,
            "task_id": resolved_task_id,
            "run_type": "alpha_template_evaluation",
            "status": "completed",
            "market": "TW",
            "dataset": "TWSE_Normalized",
            "data_provenance": universe_provenance,
            "snapshot_id": universe_provenance["snapshot_id"],
            "symbols": batch_result["symbols"],
            "horizons": batch_result["horizons"],
            "evaluated_count": len(target_evaluations),
            "skipped_cross_sectional_count": batch_result["skipped_cross_sectional_count"],
            "active_template_ids": batch_result["active_template_ids"],
            "duplicates_detected": {
                k: v for k, v in batch_result["duplicates_detected"].items() if k in wanted
            },
            "artifact_ids": [artifact_id],
            "registry_entries": updated_registry_ids,
            "evaluations": target_evaluations,
            "started_at": now,
            "completed_at": now,
            "updated_at": now,
        }

    return {
        "run_id": resolved_run_id,
        "task_id": resolved_task_id,
        "artifact_id": artifact_id,
        "status": "completed",
        "data_provenance": universe_provenance,
        "snapshot_id": universe_provenance["snapshot_id"],
        "symbols": batch_result["symbols"],
        "horizons": batch_result["horizons"],
        "evaluated_count": len(target_evaluations),
        "skipped_cross_sectional_count": batch_result["skipped_cross_sectional_count"],
        "skipped_cross_sectional_ids": batch_result["skipped_cross_sectional_ids"],
        "active_template_ids": batch_result["active_template_ids"],
        "duplicates_detected": run_record["duplicates_detected"],
        "registry_entries": updated_registry_ids,
        "evaluations": target_evaluations,
        "run": run_record,
    }
