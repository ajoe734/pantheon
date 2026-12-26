"""Active-universe planning for market-data ingestion.

The planner keeps high-volume connectors scoped to the symbols that still
matter. Core/candidate names get daily detail updates; archived names keep only
cheap baseline maintenance elsewhere.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Mapping, Sequence


class UniverseTier(str, Enum):
    CORE = "core_universe"
    CANDIDATE = "candidate_universe"
    ARCHIVE = "archive_universe"


def _coerce_tier(value: UniverseTier | str) -> UniverseTier:
    if isinstance(value, UniverseTier):
        return value
    try:
        return UniverseTier(str(value))
    except ValueError as exc:
        allowed = ", ".join(tier.value for tier in UniverseTier)
        raise ValueError(f"tier must be one of: {allowed}") from exc


@dataclass(frozen=True)
class ActiveUniverseMember:
    symbol: str
    tier: UniverseTier | str
    market: str = "TW"
    venue: str | None = None
    reason: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        symbol = str(self.symbol or "").strip().upper()
        if not symbol:
            raise ValueError("symbol is required")
        object.__setattr__(self, "symbol", symbol)
        object.__setattr__(self, "tier", _coerce_tier(self.tier))
        object.__setattr__(self, "market", str(self.market or "TW").strip().upper())
        venue = str(self.venue or "").strip() or None
        object.__setattr__(self, "venue", venue)
        object.__setattr__(self, "metadata", dict(self.metadata))

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "tier": self.tier.value,
            "market": self.market,
            "venue": self.venue,
            "reason": self.reason,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class UniverseTransition:
    symbol: str
    from_tier: UniverseTier | str
    to_tier: UniverseTier | str
    reason: str
    triggered_by: str
    effective_at: str
    market: str = "TW"
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        symbol = str(self.symbol or "").strip().upper()
        if not symbol:
            raise ValueError("symbol is required")
        reason = str(self.reason or "").strip()
        if not reason:
            raise ValueError("reason is required")
        triggered_by = str(self.triggered_by or "").strip()
        if not triggered_by:
            raise ValueError("triggered_by is required")
        effective_at = str(self.effective_at or "").strip()
        if not effective_at:
            raise ValueError("effective_at is required")
        object.__setattr__(self, "symbol", symbol)
        object.__setattr__(self, "from_tier", _coerce_tier(self.from_tier))
        object.__setattr__(self, "to_tier", _coerce_tier(self.to_tier))
        object.__setattr__(self, "reason", reason)
        object.__setattr__(self, "triggered_by", triggered_by)
        object.__setattr__(self, "effective_at", effective_at)
        object.__setattr__(self, "market", str(self.market or "TW").strip().upper())
        object.__setattr__(self, "metadata", dict(self.metadata))

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "market": self.market,
            "from_tier": self.from_tier.value,
            "to_tier": self.to_tier.value,
            "reason": self.reason,
            "triggered_by": self.triggered_by,
            "effective_at": self.effective_at,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class SourceUpdateRule:
    connector_id: str
    dataset: str
    eligible_tiers: Sequence[UniverseTier | str]
    cadence: str
    market: str = "TW"
    priority: int = 100
    max_symbols_per_run: int | None = None
    reason: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        connector_id = str(self.connector_id or "").strip()
        dataset = str(self.dataset or "").strip()
        if not connector_id:
            raise ValueError("connector_id is required")
        if not dataset:
            raise ValueError("dataset is required")
        tiers = tuple(_coerce_tier(tier) for tier in self.eligible_tiers)
        if not tiers:
            raise ValueError("eligible_tiers is required")
        object.__setattr__(self, "connector_id", connector_id)
        object.__setattr__(self, "dataset", dataset)
        object.__setattr__(self, "eligible_tiers", tiers)
        object.__setattr__(self, "market", str(self.market or "TW").strip().upper())
        object.__setattr__(self, "priority", int(self.priority))
        object.__setattr__(self, "metadata", dict(self.metadata))

    def to_dict(self) -> dict[str, Any]:
        return {
            "connector_id": self.connector_id,
            "dataset": self.dataset,
            "eligible_tiers": [tier.value for tier in self.eligible_tiers],
            "cadence": self.cadence,
            "market": self.market,
            "priority": self.priority,
            "max_symbols_per_run": self.max_symbols_per_run,
            "reason": self.reason,
            "metadata": dict(self.metadata),
        }


INTRADAY_MINUTE_CONNECTOR_ID = "tw-finmind-kbar-1m"
INTRADAY_MINUTE_DATASET = "tw_price_1m"
INTRADAY_MINUTE_JOB_CLASS = "intraday_minute_store_backfill"
INTRADAY_MINUTE_RUNNER = "services.source_ingestion.intraday_backfill.run_backfill"
INTRADAY_MINUTE_RECONCILER = "services.source_ingestion.intraday_reconcile.reconcile_day"
INTRADAY_MINUTE_MAX_SYMBOLS_PER_SESSION = 200

FINMIND_GATE_FUNDAMENTAL_CONNECTOR_DATASETS: dict[str, str] = {
    "tw-finmind-monthly-revenue": "tw_monthly_revenue",
    "tw-finmind-quarterly-statements": "tw_financial_statement",
}
FINMIND_GATE_UNIVERSE_TOP_N = 120
# Hosted read-only measurement (2026-12-22 18:16Z, idle host, real data): 11.3 s total
# (build_market_boundary 9.5 s), 204 MB peak RSS, 112 filers of 120. Callers of
# POST /api/source-ingest/active-universe/schedule wait 30.0 s; 18.0 s leaves 6.7 s
# headroom above idle hosted runtime and 12.0 s (40%) margin under the caller timeout.
FINMIND_GATE_UNIVERSE_RANKING_TIMEOUT_SECONDS: float = 18.0
# In-memory LRU cache only (zero disk writes); bounds retained entries across dates/roots.
FINMIND_GATE_UNIVERSE_CACHE_MAX_ENTRIES: int = 16
FINMIND_FUNDAMENTALS_MAX_RECORDS = 500
FINMIND_GATE_ROTATION_PAGE_CAPS: dict[str, dict[str, int]] = {
    "tw_monthly_revenue": {"backfill": 8, "maintenance": 24},
    "tw_financial_statement": {"backfill": 20, "maintenance": 30},
}
FINMIND_CURSOR_MAX_BACKFILLED = 500
FINMIND_CURSOR_MAX_INCOMPLETE = 200
FINMIND_CURSOR_MAX_INCOMPLETE_ATTEMPTS = 3
FINMIND_INCOMPLETE_DEFER_DAYS = 30
FINMIND_CURSOR_REASON_MAX_CHARS = 64


def canonical_tw_fundamental_symbol(symbol: str) -> str:
    """Normalize TW market suffixes to canonical ``.TWSE`` / ``.TPEX`` form."""
    text = str(symbol or "").strip().upper()
    if not text:
        return ""
    if "." in text:
        code, _, suffix = text.rpartition(".")
        if suffix in {"TW", "TWSE"}:
            return f"{code}.TWSE"
        if suffix in {"TWO", "TPEX"}:
            return f"{code}.TPEX"
    return text


def parse_finmind_fundamental_cursor(watermark: str | None) -> dict[str, Any]:
    """Parse a stored JSON rotation cursor, defaulting cleanly on None/legacy values."""
    from .connectors.finmind_taiwan import FINMIND_FUNDAMENTAL_BACKFILL_START

    default: dict[str, Any] = {
        "v": 1,
        "start": FINMIND_FUNDAMENTAL_BACKFILL_START,
        "backfilled": [],
        "incomplete": {},
        "maint_after": None,
        "last_run_date": None,
    }
    if not watermark or not isinstance(watermark, str):
        return default
    raw = watermark.strip()
    if not raw.startswith("{"):
        return default
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return default
    if not isinstance(parsed, Mapping):
        return default
    if parsed.get("v") != 1 or str(parsed.get("start") or "") != FINMIND_FUNDAMENTAL_BACKFILL_START:
        return default
    backfilled = sorted(
        {
            canonical_tw_fundamental_symbol(item)
            for item in (parsed.get("backfilled") or ())
            if canonical_tw_fundamental_symbol(item)
        }
    )
    backfilled_set = set(backfilled)
    incomplete: dict[str, dict[str, Any]] = {}
    raw_incomplete = parsed.get("incomplete")
    if isinstance(raw_incomplete, Mapping):
        for raw_key, raw_entry in raw_incomplete.items():
            canon = canonical_tw_fundamental_symbol(str(raw_key))
            if not canon or canon in backfilled_set or not isinstance(raw_entry, Mapping):
                continue
            try:
                attempts = max(1, int(raw_entry.get("attempts") or 1))
            except (TypeError, ValueError):
                attempts = 1
            incomplete[canon] = {
                "attempts": attempts,
                "last_attempt_date": str(raw_entry.get("last_attempt_date") or "")[:10] or None,
                "deferred_until": str(raw_entry.get("deferred_until") or "")[:10] or None,
                "reason": str(raw_entry.get("reason") or "incomplete")[:FINMIND_CURSOR_REASON_MAX_CHARS],
            }
    maint_after_raw = parsed.get("maint_after")
    maint_after = (
        canonical_tw_fundamental_symbol(str(maint_after_raw))
        if maint_after_raw not in (None, "")
        else None
    )
    last_run_date = str(parsed.get("last_run_date") or "")[:10] or None
    return {
        "v": 1,
        "start": FINMIND_FUNDAMENTAL_BACKFILL_START,
        "backfilled": backfilled,
        "incomplete": incomplete,
        "maint_after": maint_after,
        "last_run_date": last_run_date,
    }


def serialize_finmind_fundamental_cursor(
    cursor: Mapping[str, Any],
    *,
    target_universe: Sequence[str] = (),
    max_backfilled: int = FINMIND_CURSOR_MAX_BACKFILLED,
    max_incomplete: int = FINMIND_CURSOR_MAX_INCOMPLETE,
) -> str:
    """Serialize a bounded JSON rotation cursor keeping all current target-universe entries."""
    from .connectors.finmind_taiwan import FINMIND_FUNDAMENTAL_BACKFILL_START

    cap = max(1, int(max_backfilled))
    incomplete_cap = max(0, int(max_incomplete))
    target_canon = {
        canonical_tw_fundamental_symbol(item)
        for item in target_universe
        if canonical_tw_fundamental_symbol(item)
    }
    backfilled_all = sorted(
        {
            canonical_tw_fundamental_symbol(item)
            for item in (cursor.get("backfilled") or ())
            if canonical_tw_fundamental_symbol(item)
        }
    )
    in_target = [sym for sym in backfilled_all if sym in target_canon]
    others = [sym for sym in backfilled_all if sym not in target_canon]
    if len(in_target) >= cap:
        kept = in_target
    else:
        kept = sorted([*in_target, *others[: cap - len(in_target)]])
    kept_set = set(kept)
    raw_incomplete = cursor.get("incomplete")
    normalized_incomplete: dict[str, dict[str, Any]] = {}
    if isinstance(raw_incomplete, Mapping):
        for raw_key, raw_entry in raw_incomplete.items():
            canon = canonical_tw_fundamental_symbol(str(raw_key))
            if not canon or canon in kept_set or not isinstance(raw_entry, Mapping):
                continue
            try:
                attempts = max(1, int(raw_entry.get("attempts") or 1))
            except (TypeError, ValueError):
                attempts = 1
            normalized_incomplete[canon] = {
                "attempts": attempts,
                "last_attempt_date": str(raw_entry.get("last_attempt_date") or "")[:10] or None,
                "deferred_until": str(raw_entry.get("deferred_until") or "")[:10] or None,
                "reason": str(raw_entry.get("reason") or "incomplete")[:FINMIND_CURSOR_REASON_MAX_CHARS],
            }
    kept_incomplete: dict[str, dict[str, Any]] = {}
    if normalized_incomplete and incomplete_cap > 0:
        inc_in_target = sorted(sym for sym in normalized_incomplete if sym in target_canon)
        inc_others = sorted(
            (sym for sym in normalized_incomplete if sym not in target_canon),
            key=lambda sym: (normalized_incomplete[sym].get("last_attempt_date") or "", sym),
            reverse=True,
        )
        chosen = sorted(inc_in_target + inc_others[: max(0, incomplete_cap - len(inc_in_target))])[:incomplete_cap]
        if len(inc_in_target) >= incomplete_cap:
            chosen = inc_in_target
        kept_incomplete = {sym: normalized_incomplete[sym] for sym in chosen}
    payload: dict[str, Any] = {
        "v": 1,
        "start": str(cursor.get("start") or FINMIND_FUNDAMENTAL_BACKFILL_START),
        "backfilled": kept,
        "maint_after": cursor.get("maint_after") or None,
        "last_run_date": (str(cursor.get("last_run_date") or "")[:10] or None),
    }
    if kept_incomplete:
        payload["incomplete"] = kept_incomplete
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _is_finmind_symbol_deferred(entry: Mapping[str, Any] | None, run_day: str) -> bool:
    """True when an incomplete symbol's deferral window has not yet expired."""
    if not isinstance(entry, Mapping):
        return False
    deferred_until = str(entry.get("deferred_until") or "")[:10]
    if not deferred_until:
        return False
    return str(run_day or "")[:10] < deferred_until


@dataclass(frozen=True)
class _CachedGateUniverse:
    selected: tuple[str, ...]
    filer_canon: frozenset[str]
    classified_canon: frozenset[str]
    listing_date: str
    window_end: str


@dataclass
class _InFlightGateRanking:
    key: tuple[Any, ...]
    done: threading.Event
    cached: _CachedGateUniverse | None = None
    result: dict[str, Any] | None = None
    error: BaseException | None = None


_GATE_UNIVERSE_LOCK = threading.Lock()
_GATE_UNIVERSE_CACHE: OrderedDict[tuple[Any, ...], _CachedGateUniverse] = OrderedDict()
_GATE_UNIVERSE_ACTIVE_FLIGHT: _InFlightGateRanking | None = None


def clear_finmind_gate_universe_cache(*, wait_seconds: float = 0.0) -> None:
    """Clear the in-memory gate filer universe cache and optionally wait for an active flight."""
    with _GATE_UNIVERSE_LOCK:
        _GATE_UNIVERSE_CACHE.clear()
        flight = _GATE_UNIVERSE_ACTIVE_FLIGHT
    if wait_seconds > 0 and flight is not None:
        flight.done.wait(timeout=wait_seconds)


def _finmind_gate_store_fingerprint(root_path: Path) -> tuple[Any, ...]:
    """Return a cheap metadata fingerprint for listing state and daily_bars manifests."""
    listing_fp: tuple[int, int] | None = None
    try:
        st = (root_path.parent / "security-listing.jsonl").stat()
        listing_fp = (st.st_mtime_ns, st.st_size)
    except OSError:
        listing_fp = None

    manifest_fp: tuple[int, str, int, int] | None = None
    reader = None
    try:
        from .daily_bars_reader import DailyBarsReader

        reader = DailyBarsReader(root_path)
        if reader.manifest_dir.is_dir():
            dates = reader.trade_dates()
            max_mtime_ns = 0
            total_size = 0
            for trade_date in dates:
                try:
                    st = (reader.manifest_dir / f"date={trade_date}.json").stat()
                    if st.st_mtime_ns > max_mtime_ns:
                        max_mtime_ns = st.st_mtime_ns
                    total_size += st.st_size
                except OSError:
                    pass
            manifest_fp = (len(dates), dates[-1] if dates else "", max_mtime_ns, total_size)
    except (ImportError, OSError):
        manifest_fp = None
    finally:
        if reader is not None:
            reader._pool.shutdown(wait=False)

    return (listing_fp, manifest_fp)


def _fallback_gate_universe_result(
    reason: str,
    active_list: list[str],
    top_n: int,
    *,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "status": "fallback_active_only",
        "reason": reason,
        "gate_filers": [],
        "active_filers": [],
        "target_symbols": list(active_list),
        "top_n": int(top_n),
        "listing_date": None,
    }
    if extra:
        payload.update(dict(extra))
    return payload


def _build_gate_universe_result(
    cached: _CachedGateUniverse,
    active_list: list[str],
    top_n: int,
    *,
    cache_hit: bool,
) -> dict[str, Any]:
    active_canon = {canonical_tw_fundamental_symbol(s) for s in active_list}
    gate_filers: list[str] = []
    seen_gate: set[str] = set()
    for sym in cached.selected:
        canon = canonical_tw_fundamental_symbol(sym)
        if canon in cached.filer_canon and canon not in seen_gate:
            seen_gate.add(canon)
            gate_filers.append(canon)
    active_filers: list[str] = []
    seen_active_filer: set[str] = set()
    for sym in active_list:
        canon = canonical_tw_fundamental_symbol(sym)
        if canon in cached.filer_canon and canon not in seen_active_filer:
            seen_active_filer.add(canon)
            active_filers.append(sym)
    target_symbols = list(active_list) + [sym for sym in gate_filers if sym not in active_canon]
    return {
        "status": "ok",
        "reason": None,
        "gate_filers": gate_filers,
        "active_filers": active_filers,
        "target_symbols": target_symbols,
        "top_n": int(top_n),
        "listing_date": cached.listing_date,
        "window_end": cached.window_end,
        "cache_hit": cache_hit,
    }


def _store_gate_universe_cache(key: tuple[Any, ...], value: _CachedGateUniverse) -> None:
    max_entries = max(1, int(FINMIND_GATE_UNIVERSE_CACHE_MAX_ENTRIES))
    with _GATE_UNIVERSE_LOCK:
        _GATE_UNIVERSE_CACHE[key] = value
        _GATE_UNIVERSE_CACHE.move_to_end(key)
        while len(_GATE_UNIVERSE_CACHE) > max_entries:
            _GATE_UNIVERSE_CACHE.popitem(last=False)


def _universe_classification_sets(universe: Mapping[str, Any]) -> tuple[frozenset[str], frozenset[str]]:
    filer_canon = frozenset(
        canon
        for sym in (universe.get("filers") or ())
        if (canon := canonical_tw_fundamental_symbol(sym))
    )
    classified_canon = frozenset(
        canon
        for bucket in ("filers", "non_filers", "unknown_symbols")
        for sym in (universe.get(bucket) or ())
        if (canon := canonical_tw_fundamental_symbol(sym))
    )
    return filer_canon, classified_canon


def _run_bounded_daemon(fn: Any, *, timeout_seconds: float, name: str) -> tuple[bool, Any, BaseException | None]:
    """Run ``fn()`` in a daemon thread and return immediately if ``timeout_seconds`` elapses."""
    done = threading.Event()
    box: dict[str, Any] = {"value": None, "error": None}

    def _target() -> None:
        try:
            box["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 - re-raised in caller
            box["error"] = exc
        finally:
            done.set()

    thread = threading.Thread(target=_target, name=name, daemon=True)
    thread.start()
    if not done.wait(timeout=max(0.0, timeout_seconds)):
        return False, None, None
    return True, box["value"], box["error"]


def resolve_finmind_gate_filer_universe(
    market_data_storage_root: str | Path,
    *,
    active_symbols: Sequence[str] = (),
    run_date: str | None = None,
    top_n: int = FINMIND_GATE_UNIVERSE_TOP_N,
    timeout_seconds: float | None = None,
) -> dict[str, Any]:
    """Resolve top-N liquidity-ranked ordinary-share filers using the gate's own helpers.

    Caches successful rankings in memory per (storage root, run date, top_n, store fingerprint)
    and bounds each lookup with a single-flight daemon thread so slow boundary reads fall back
    to active-only without pushing callers past their HTTP timeout.
    """
    global _GATE_UNIVERSE_ACTIVE_FLIGHT

    started = time.monotonic()
    fingerprint_ms = 0.0
    wait_ms = 0.0

    def _finish(
        payload: dict[str, Any],
        *,
        cache_state: str,
        cache_hit: bool | None = None,
    ) -> dict[str, Any]:
        out = dict(payload)
        out["cache_state"] = cache_state
        if cache_hit is not None:
            out["cache_hit"] = bool(cache_hit)
        out["timing_ms"] = {
            "total_ms": round((time.monotonic() - started) * 1000.0, 3),
            "fingerprint_ms": round(fingerprint_ms, 3),
            "wait_ms": round(wait_ms, 3),
        }
        return out

    active_list = _unique_symbols(active_symbols)
    if market_data_storage_root in (None, ""):
        return _finish(
            _fallback_gate_universe_result("market_data_storage_root_missing", active_list, top_n),
            cache_state="skipped",
            cache_hit=False,
        )
    root_path = Path(market_data_storage_root)
    if not root_path.exists() or not root_path.is_dir():
        return _finish(
            _fallback_gate_universe_result(
                f"market_data_storage_root_missing:{root_path}",
                active_list,
                top_n,
            ),
            cache_state="skipped",
            cache_hit=False,
        )
    try:
        from services.research.governed_market_dataset import (
            GovernedMarketDatasetError,
            build_market_boundary,
            refuse_stale_boundary,
            select_market_symbols,
            settled_market_policy,
        )
        from services.research.template_demand_search import _fundamental_universe
    except ImportError as exc:
        return _finish(
            _fallback_gate_universe_result(
                f"gate_universe_helpers_unavailable:{type(exc).__name__}",
                active_list,
                top_n,
            ),
            cache_state="error",
            cache_hit=False,
        )

    budget = (
        float(FINMIND_GATE_UNIVERSE_RANKING_TIMEOUT_SECONDS)
        if timeout_seconds is None
        else float(timeout_seconds)
    )
    end_day = str(run_date)[:10] if run_date else None
    try:
        root_key = str(root_path.resolve())
    except OSError:
        root_key = str(root_path)
    fp_started = time.monotonic()
    fingerprint = _finmind_gate_store_fingerprint(root_path)
    fingerprint_ms = (time.monotonic() - fp_started) * 1000.0
    # Include helper identities so monkeypatched stubs in tests never reuse real cached entries.
    cache_key = (
        root_key,
        end_day,
        int(top_n),
        fingerprint,
        id(settled_market_policy),
        id(build_market_boundary),
        id(refuse_stale_boundary),
        id(select_market_symbols),
        id(_fundamental_universe),
    )

    deadline = time.monotonic() + max(0.0, budget)

    def _timeout_fallback() -> dict[str, Any]:
        return _finish(
            _fallback_gate_universe_result(
                "gate_universe_timeout",
                active_list,
                top_n,
                extra={"ranking_timeout_seconds": float(budget), "cache_hit": False},
            ),
            cache_state="timeout",
            cache_hit=False,
        )

    def _serve_from_cache(
        cached: _CachedGateUniverse,
        *,
        cache_hit: bool,
        base_cache_state: str,
    ) -> dict[str, Any]:
        nonlocal wait_ms
        unclassified = [
            s
            for s in active_list
            if (canon := canonical_tw_fundamental_symbol(s)) and canon not in cached.classified_canon
        ]
        if not unclassified:
            return _finish(
                _build_gate_universe_result(cached, active_list, top_n, cache_hit=cache_hit),
                cache_state=base_cache_state,
            )
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return _timeout_fallback()
        delta_wait_started = time.monotonic()
        try:
            finished, universe, error = _run_bounded_daemon(
                lambda: _fundamental_universe(unclassified, root_path),
                timeout_seconds=remaining,
                name="finmind-gate-universe-delta",
            )
        except (OSError, RuntimeError) as exc:
            wait_ms += (time.monotonic() - delta_wait_started) * 1000.0
            return _finish(
                _fallback_gate_universe_result(f"market_boundary_unavailable:{exc}", active_list, top_n),
                cache_state="error",
                cache_hit=cache_hit,
            )
        wait_ms += (time.monotonic() - delta_wait_started) * 1000.0
        if not finished:
            return _timeout_fallback()
        if error is not None:
            if isinstance(error, (GovernedMarketDatasetError, OSError, ValueError, TypeError)):
                return _finish(
                    _fallback_gate_universe_result(f"market_boundary_unavailable:{error}", active_list, top_n),
                    cache_state="error",
                    cache_hit=cache_hit,
                )
            raise error
        if not isinstance(universe, Mapping) or not universe.get("listing_date"):
            return _finish(
                _fallback_gate_universe_result("security_listing_unavailable", active_list, top_n),
                cache_state="error",
                cache_hit=cache_hit,
            )
        new_filers, new_classified = _universe_classification_sets(universe)
        updated = _CachedGateUniverse(
            selected=cached.selected,
            filer_canon=cached.filer_canon | new_filers,
            classified_canon=cached.classified_canon | new_classified,
            listing_date=str(universe["listing_date"]),
            window_end=cached.window_end,
        )
        _store_gate_universe_cache(cache_key, updated)
        return _finish(
            _build_gate_universe_result(updated, active_list, top_n, cache_hit=cache_hit),
            cache_state="hit_delta" if base_cache_state == "hit" else base_cache_state,
        )

    while True:
        with _GATE_UNIVERSE_LOCK:
            cached = _GATE_UNIVERSE_CACHE.get(cache_key)
            if cached is not None:
                _GATE_UNIVERSE_CACHE.move_to_end(cache_key)
        if cached is not None:
            return _serve_from_cache(cached, cache_hit=True, base_cache_state="hit")

        remaining = deadline - time.monotonic()
        if budget <= 0 or remaining <= 0:
            return _timeout_fallback()

        flight: _InFlightGateRanking | None = None
        wait_other: _InFlightGateRanking | None = None
        started_flight = False
        thread_to_start: threading.Thread | None = None
        with _GATE_UNIVERSE_LOCK:
            cached = _GATE_UNIVERSE_CACHE.get(cache_key)
            if cached is not None:
                _GATE_UNIVERSE_CACHE.move_to_end(cache_key)
            elif _GATE_UNIVERSE_ACTIVE_FLIGHT is not None:
                if _GATE_UNIVERSE_ACTIVE_FLIGHT.key == cache_key:
                    flight = _GATE_UNIVERSE_ACTIVE_FLIGHT
                else:
                    wait_other = _GATE_UNIVERSE_ACTIVE_FLIGHT
            else:
                flight = _InFlightGateRanking(key=cache_key, done=threading.Event())
                _GATE_UNIVERSE_ACTIVE_FLIGHT = flight
                started_flight = True
                active_snapshot = list(active_list)

                def _run_flight(
                    target_flight: _InFlightGateRanking = flight,
                    snapshot_active: list[str] = active_snapshot,
                ) -> None:
                    global _GATE_UNIVERSE_ACTIVE_FLIGHT
                    try:
                        policy = settled_market_policy()
                        boundary = build_market_boundary(root_path, policy=policy, end_date=end_day)
                        if end_day:
                            refuse_stale_boundary(boundary, end_day)
                        selected = select_market_symbols(boundary, int(top_n))
                        combined = _unique_symbols([*selected, *snapshot_active])
                        universe = _fundamental_universe(combined, root_path)
                    except (GovernedMarketDatasetError, OSError, ValueError, TypeError) as exc:
                        target_flight.result = _fallback_gate_universe_result(
                            f"market_boundary_unavailable:{exc}",
                            snapshot_active,
                            top_n,
                        )
                    except BaseException as exc:  # noqa: BLE001 - re-raised in waiter
                        target_flight.error = exc
                    else:
                        if not universe.get("listing_date"):
                            target_flight.result = _fallback_gate_universe_result(
                                "security_listing_unavailable",
                                snapshot_active,
                                top_n,
                            )
                        else:
                            filer_canon, classified_canon = _universe_classification_sets(universe)
                            cached_obj = _CachedGateUniverse(
                                selected=tuple(selected),
                                filer_canon=filer_canon,
                                classified_canon=classified_canon,
                                listing_date=str(universe["listing_date"]),
                                window_end=str(boundary.window_end),
                            )
                            _store_gate_universe_cache(cache_key, cached_obj)
                            target_flight.cached = cached_obj
                    finally:
                        with _GATE_UNIVERSE_LOCK:
                            if _GATE_UNIVERSE_ACTIVE_FLIGHT is target_flight:
                                _GATE_UNIVERSE_ACTIVE_FLIGHT = None
                        target_flight.done.set()

                thread_to_start = threading.Thread(
                    target=_run_flight,
                    name="finmind-gate-universe-ranker",
                    daemon=True,
                )
        if cached is not None:
            return _serve_from_cache(cached, cache_hit=True, base_cache_state="hit")
        if wait_other is not None:
            wait_started = time.monotonic()
            wait_other.done.wait(timeout=max(0.0, deadline - time.monotonic()))
            wait_ms += (time.monotonic() - wait_started) * 1000.0
            continue
        assert flight is not None
        if thread_to_start is not None:
            try:
                thread_to_start.start()
            except BaseException as exc:
                with _GATE_UNIVERSE_LOCK:
                    if _GATE_UNIVERSE_ACTIVE_FLIGHT is flight:
                        _GATE_UNIVERSE_ACTIVE_FLIGHT = None
                if isinstance(exc, (OSError, RuntimeError)):
                    flight.result = _fallback_gate_universe_result(
                        f"market_boundary_unavailable:{exc}",
                        active_list,
                        top_n,
                    )
                    flight.done.set()
                    return _finish(
                        {**flight.result, "target_symbols": list(active_list)},
                        cache_state="error",
                        cache_hit=False,
                    )
                flight.error = exc
                flight.done.set()
                raise
        wait_started = time.monotonic()
        finished = flight.done.wait(timeout=max(0.0, deadline - time.monotonic()))
        wait_ms += (time.monotonic() - wait_started) * 1000.0
        if not finished:
            return _timeout_fallback()
        if flight.error is not None:
            raise flight.error
        if flight.cached is not None:
            return _serve_from_cache(
                flight.cached,
                cache_hit=not started_flight,
                base_cache_state="miss" if started_flight else "coalesced",
            )
        assert flight.result is not None
        return _finish(
            {**flight.result, "target_symbols": list(active_list)},
            cache_state="error",
            cache_hit=False,
        )


def _plan_finmind_gate_rotation(
    *,
    rule: SourceUpdateRule,
    active_symbols: Sequence[str],
    resolved: Mapping[str, Any],
    watermark: str | None,
    run_date: str,
    max_records: int = FINMIND_FUNDAMENTALS_MAX_RECORDS,
) -> dict[str, Any]:
    """Compute Option B single mixed job symbols, history starts, and cursor metadata."""
    from .connectors.finmind_taiwan import (
        FINMIND_FUNDAMENTAL_BACKFILL_START,
        finmind_fundamental_maintenance_start,
        finmind_fundamental_windows,
        finmind_fundamental_worst_case_rows,
    )

    dataset = rule.dataset
    run_day = str(run_date)[:10]
    active_list = _unique_symbols(active_symbols)
    active_canon_order: dict[str, str] = {}
    for sym in active_list:
        canon = canonical_tw_fundamental_symbol(sym)
        if canon and canon not in active_canon_order:
            active_canon_order[canon] = sym
    normal_start, normal_end = finmind_fundamental_windows(dataset, run_date)[-1]
    normal_rows = finmind_fundamental_worst_case_rows(dataset, normal_start, normal_end)
    backfill_start_iso = f"{FINMIND_FUNDAMENTAL_BACKFILL_START}-01"
    backfill_rows = finmind_fundamental_worst_case_rows(dataset, backfill_start_iso, normal_end)
    maint_start_iso = finmind_fundamental_maintenance_start(dataset, run_date)
    maint_rows = finmind_fundamental_worst_case_rows(dataset, maint_start_iso, normal_end)
    target_symbols = list(resolved.get("target_symbols") or active_list)
    status = str(resolved.get("status") or "fallback_active_only")
    reason = resolved.get("reason")
    base_rows = len(active_canon_order) * normal_rows

    if rule.max_symbols_per_run is not None and len(active_list) > int(rule.max_symbols_per_run):
        return {
            "status": status,
            "mode": "active_only",
            "reason": "active_exceeds_rule_batch_cap",
            "job_symbols": list(active_list),
            "page_symbols": [],
            "symbol_history_starts": {},
            "target_symbols": target_symbols,
            "remaining_symbols": [],
            "remaining_count": 0,
            "unbackfilled_before_count": 0,
            "deferred_symbols": [],
            "deferred_count": 0,
            "incomplete_symbols": {},
            "incomplete_count": 0,
            "worst_case_rows": base_rows,
            "max_records": int(max_records),
            "normal_rows_per_symbol": normal_rows,
            "backfill_rows_per_symbol": backfill_rows,
            "maintenance_rows_per_symbol": maint_rows,
            "rotation": None,
            "active_exceeds_cap": True,
        }

    if status != "ok":
        return {
            "status": status,
            "mode": "fallback_active_only",
            "reason": reason,
            "job_symbols": list(active_list),
            "page_symbols": [],
            "symbol_history_starts": {},
            "target_symbols": target_symbols,
            "remaining_symbols": [],
            "remaining_count": 0,
            "unbackfilled_before_count": 0,
            "deferred_symbols": [],
            "deferred_count": 0,
            "incomplete_symbols": {},
            "incomplete_count": 0,
            "worst_case_rows": base_rows,
            "max_records": int(max_records),
            "normal_rows_per_symbol": normal_rows,
            "backfill_rows_per_symbol": backfill_rows,
            "maintenance_rows_per_symbol": maint_rows,
            "rotation": None,
            "active_exceeds_cap": False,
        }

    cursor = parse_finmind_fundamental_cursor(watermark)
    backfilled_set = set(cursor["backfilled"])
    incomplete_map = dict(cursor.get("incomplete") or {})
    active_filers: list[str] = []
    seen_active_filer: set[str] = set()
    for s in (resolved.get("active_filers") or ()):
        canon = canonical_tw_fundamental_symbol(s)
        if canon in active_canon_order and canon not in seen_active_filer:
            seen_active_filer.add(canon)
            active_filers.append(s)
    non_active_filers = [
        s for s in (resolved.get("gate_filers") or ()) if canonical_tw_fundamental_symbol(s) not in active_canon_order
    ]
    target_filer_canon = {
        canonical_tw_fundamental_symbol(s)
        for s in (*active_filers, *non_active_filers)
        if canonical_tw_fundamental_symbol(s)
    }
    incomplete_report: dict[str, dict[str, Any]] = {}
    deferred_symbols: list[str] = []
    for canon in sorted(incomplete_map):
        if canon not in target_filer_canon or canon in backfilled_set:
            continue
        entry = incomplete_map[canon]
        is_def = _is_finmind_symbol_deferred(entry, run_day)
        incomplete_report[canon] = {**entry, "deferred": is_def}
        if is_def:
            deferred_symbols.append(canon)
    deferred_set = set(deferred_symbols)

    eligible_active = [
        s
        for s in active_filers
        if (c := canonical_tw_fundamental_symbol(s)) not in backfilled_set and c not in deferred_set
    ]
    eligible_non_active = [
        s
        for s in non_active_filers
        if (c := canonical_tw_fundamental_symbol(s)) not in backfilled_set and c not in deferred_set
    ]
    ranked_unbackfilled: list[tuple[tuple[int, int, int], str]] = []
    for idx, sym in enumerate(eligible_active):
        canon = canonical_tw_fundamental_symbol(sym)
        attempts = int((incomplete_map.get(canon) or {}).get("attempts") or 0)
        ranked_unbackfilled.append(((attempts, 0, idx), sym))
    for idx, sym in enumerate(eligible_non_active):
        canon = canonical_tw_fundamental_symbol(sym)
        attempts = int((incomplete_map.get(canon) or {}).get("attempts") or 0)
        ranked_unbackfilled.append(((attempts, 1, idx), sym))
    ranked_unbackfilled.sort(key=lambda item: item[0])
    unbackfilled_all = [sym for _, sym in ranked_unbackfilled]

    caps = FINMIND_GATE_ROTATION_PAGE_CAPS[dataset]
    page_symbols: list[str] = []
    symbol_history_starts: dict[str, str] = {}
    used_rows = base_rows

    if unbackfilled_all:
        mode = "backfill"
        page_cap = caps["backfill"]
        for sym in unbackfilled_all:
            if len(page_symbols) >= page_cap:
                break
            is_active = canonical_tw_fundamental_symbol(sym) in active_canon_order
            delta = max(0, backfill_rows - normal_rows) if is_active else backfill_rows
            if used_rows + delta > int(max_records):
                continue
            page_symbols.append(sym)
            symbol_history_starts[sym] = FINMIND_FUNDAMENTAL_BACKFILL_START
            used_rows += delta
        page_set = set(page_symbols)
        remaining_symbols = [sym for sym in unbackfilled_all if sym not in page_set]
        if not page_symbols:
            return {
                "status": "degraded_row_budget",
                "mode": "active_only",
                "reason": "row_budget_insufficient_for_rotation_page",
                "job_symbols": list(active_list),
                "page_symbols": [],
                "symbol_history_starts": {},
                "target_symbols": target_symbols,
                "remaining_symbols": remaining_symbols,
                "remaining_count": len(remaining_symbols),
                "unbackfilled_before_count": len(unbackfilled_all),
                "deferred_symbols": deferred_symbols,
                "deferred_count": len(deferred_symbols),
                "incomplete_symbols": incomplete_report,
                "incomplete_count": len(incomplete_report),
                "worst_case_rows": base_rows,
                "max_records": int(max_records),
                "normal_rows_per_symbol": normal_rows,
                "backfill_rows_per_symbol": backfill_rows,
                "maintenance_rows_per_symbol": maint_rows,
                "rotation": None,
                "active_exceeds_cap": False,
            }
        maint_start_out = None
    else:
        mode = "maintenance"
        page_cap = caps["maintenance"]
        maint_candidates = sorted(
            s for s in non_active_filers if canonical_tw_fundamental_symbol(s) in backfilled_set
        )
        maint_after = cursor.get("maint_after")
        if maint_after:
            ordered = [s for s in maint_candidates if s > maint_after] + [
                s for s in maint_candidates if s <= maint_after
            ]
        else:
            ordered = list(maint_candidates)
        for sym in ordered:
            if len(page_symbols) >= page_cap:
                break
            if used_rows + maint_rows > int(max_records):
                break
            page_symbols.append(sym)
            symbol_history_starts[sym] = maint_start_iso
            used_rows += maint_rows
        if maint_candidates and not page_symbols:
            return {
                "status": "degraded_row_budget",
                "mode": "active_only",
                "reason": "row_budget_insufficient_for_rotation_page",
                "job_symbols": list(active_list),
                "page_symbols": [],
                "symbol_history_starts": {},
                "target_symbols": target_symbols,
                "remaining_symbols": list(maint_candidates),
                "remaining_count": len(maint_candidates),
                "unbackfilled_before_count": 0,
                "deferred_symbols": deferred_symbols,
                "deferred_count": len(deferred_symbols),
                "incomplete_symbols": incomplete_report,
                "incomplete_count": len(incomplete_report),
                "worst_case_rows": base_rows,
                "max_records": int(max_records),
                "normal_rows_per_symbol": normal_rows,
                "backfill_rows_per_symbol": backfill_rows,
                "maintenance_rows_per_symbol": maint_rows,
                "rotation": None,
                "active_exceeds_cap": False,
            }
        if not maint_candidates and deferred_symbols:
            return {
                "status": "ok",
                "mode": "maintenance",
                "reason": "all_non_active_filers_deferred",
                "job_symbols": list(active_list),
                "page_symbols": [],
                "symbol_history_starts": {},
                "target_symbols": target_symbols,
                "remaining_symbols": [],
                "remaining_count": 0,
                "unbackfilled_before_count": 0,
                "deferred_symbols": deferred_symbols,
                "deferred_count": len(deferred_symbols),
                "incomplete_symbols": incomplete_report,
                "incomplete_count": len(incomplete_report),
                "worst_case_rows": base_rows,
                "max_records": int(max_records),
                "normal_rows_per_symbol": normal_rows,
                "backfill_rows_per_symbol": backfill_rows,
                "maintenance_rows_per_symbol": maint_rows,
                "rotation": None,
                "active_exceeds_cap": False,
            }
        remaining_symbols = []
        maint_start_out = maint_start_iso

    job_symbols = list(active_list) + [
        sym for sym in page_symbols if canonical_tw_fundamental_symbol(sym) not in active_canon_order
    ]
    rotation = {
        "connector_id": rule.connector_id,
        "dataset": dataset,
        "mode": mode,
        "backfill_start": FINMIND_FUNDAMENTAL_BACKFILL_START,
        "run_date": run_day,
        "page_symbols": list(page_symbols),
        "active_symbols": list(active_list),
        "target_union": list(target_symbols),
        "remaining_before": len(unbackfilled_all),
        "maint_start": maint_start_out,
    }
    return {
        "status": status,
        "mode": mode,
        "reason": reason,
        "job_symbols": job_symbols,
        "page_symbols": page_symbols,
        "symbol_history_starts": symbol_history_starts,
        "target_symbols": target_symbols,
        "remaining_symbols": remaining_symbols,
        "remaining_count": len(remaining_symbols),
        "unbackfilled_before_count": len(unbackfilled_all),
        "deferred_symbols": deferred_symbols,
        "deferred_count": len(deferred_symbols),
        "incomplete_symbols": incomplete_report,
        "incomplete_count": len(incomplete_report),
        "worst_case_rows": used_rows,
        "max_records": int(max_records),
        "normal_rows_per_symbol": normal_rows,
        "backfill_rows_per_symbol": backfill_rows,
        "maintenance_rows_per_symbol": maint_rows,
        "rotation": rotation,
        "active_exceeds_cap": False,
    }


def is_intraday_minute_store_job(
    connector_id: str,
    job_parameters: Mapping[str, Any] | None = None,
    *,
    has_inline_payload: bool = False,
) -> bool:
    """True when a scheduled/configured job targets the dedicated K2/K3 minute pipeline."""
    params = job_parameters if isinstance(job_parameters, Mapping) else {}
    meta = params.get("metadata") if isinstance(params.get("metadata"), Mapping) else {}
    if str(meta.get("job_class") or "").strip() == INTRADAY_MINUTE_JOB_CLASS:
        return True
    if str(meta.get("runner") or "").strip() == INTRADAY_MINUTE_RUNNER:
        return True
    if str(connector_id or "").strip() == INTRADAY_MINUTE_CONNECTOR_ID:
        if has_inline_payload or params.get("payload") not in (None, "", [], {}):
            return False
        return True
    return False


DEFAULT_SOURCE_UPDATE_RULES: tuple[SourceUpdateRule, ...] = (
    SourceUpdateRule(
        connector_id="tw-twse-tpex-official-market",
        dataset="tw_industry_classification",
        eligible_tiers=(UniverseTier.CORE, UniverseTier.CANDIDATE),
        cadence="daily_after_close",
        priority=6,
        reason="Prospectively accumulate official OpenAPI industry observations through the normal refresh path",
        metadata={
            "source_role": "official_reference",
            "normalized_target": "tw_industry_classification",
            "storage_targets": ["normalized/tw_industry_classification"],
            "archive_behavior": "skip",
            "backfill": False,
        },
    ),
    SourceUpdateRule(
        connector_id="tw-twse-tpex-official-market",
        dataset="tw_price_daily",
        eligible_tiers=(UniverseTier.CORE, UniverseTier.CANDIDATE, UniverseTier.ARCHIVE),
        cadence="daily_after_close",
        priority=5,
        reason="TWSE/TPEx official daily price is the baseline market-maintenance source for all active-universe tiers",
        metadata={
            "detail_level": "official_daily_price_baseline",
            "source_role": "preferred_official_reference",
            "storage_targets": ["normalized/tw_price_daily"],
            "archive_behavior": "daily_price_only",
        },
    ),
    SourceUpdateRule(
        connector_id=INTRADAY_MINUTE_CONNECTOR_ID,
        dataset=INTRADAY_MINUTE_DATASET,
        eligible_tiers=(UniverseTier.CORE, UniverseTier.CANDIDATE),
        cadence="daily_after_close",
        priority=12,
        max_symbols_per_run=INTRADAY_MINUTE_MAX_SYMBOLS_PER_SESSION,
        reason="FinMind KBar 1-minute post-close feed for the active universe; stored by the intraday store job, never in tw_price_daily",
        metadata={
            "job_class": INTRADAY_MINUTE_JOB_CLASS,
            "detail_level": "one_minute_bars_post_close",
            "source_dataset": "TaiwanStockKBar",
            "entitlement_tier": "sponsor",
            "normalized_target": INTRADAY_MINUTE_DATASET,
            "storage_targets": ["normalized/tw_price_1m"],
            "store_root_env": "INTRADAY_STORE_ROOT",
            "runner": INTRADAY_MINUTE_RUNNER,
            "reconciler": INTRADAY_MINUTE_RECONCILER,
            "session_scope": "single_session_post_close",
            "history_days": 730,
            "hourly_request_limit": 4500,
            "default_universe_size": INTRADAY_MINUTE_MAX_SYMBOLS_PER_SESSION,
            "daily_snapshot_projection": "excluded",
            "archive_behavior": "skip",
        },
    ),
    SourceUpdateRule(
        connector_id="tw-finmind-broker-daily-report",
        dataset="tw_broker_top",
        eligible_tiers=(UniverseTier.CORE, UniverseTier.CANDIDATE),
        cadence="daily_after_close",
        priority=10,
        reason="FinMind Sponsor branch-trading daily report is the low-cost primary top20 broker source for active symbols",
        metadata={
            "detail_level": "top20_buy_sell_aggregated_from_full_branch_daily_report",
            "source_dataset": "TaiwanStockTradingDailyReport",
            "entitlement_tier": "sponsor",
            "history_start": "2021-06-30",
            "archive_behavior": "skip",
        },
    ),
    SourceUpdateRule(
        connector_id="tw-finmind-datasets",
        dataset="tw_daily_price_and_chip",
        eligible_tiers=(UniverseTier.CORE, UniverseTier.CANDIDATE),
        cadence="daily_after_close",
        priority=15,
        reason="FinMind normalized API covers active-universe Taiwan daily price, institutional, margin, lending, holding, and news metadata",
        metadata={
            "datasets": [
                "TaiwanStockPrice",
                "TaiwanStockDayTrading",
                "TaiwanStockInstitutionalInvestorsBuySell",
                "TaiwanStockMarginPurchaseShortSale",
                "TaiwanStockSecuritiesLending",
                "TaiwanStockShareholding",
                "TaiwanStockNews",
            ],
            "entitlement_tier": "sponsor",
            "archive_behavior": "baseline_only_elsewhere",
        },
    ),
    SourceUpdateRule(
        connector_id="tw-mops-official-disclosures",
        dataset="tw_material_events",
        eligible_tiers=(UniverseTier.CORE, UniverseTier.CANDIDATE, UniverseTier.ARCHIVE),
        cadence="event_poll_10m_to_30m",
        priority=25,
        reason="MOPS material events remain official-reference event truth even after a symbol moves to archive",
        metadata={
            "detail_level": "official_event_metadata",
            "source_role": "official_reference",
            "normalized_target": "tw_material_event",
            "storage_targets": ["raw/mops", "normalized/tw_material_event"],
            "archive_behavior": "material_events_only",
        },
    ),
    SourceUpdateRule(
        connector_id="tw-mops-official-disclosures",
        dataset="tw_monthly_revenue",
        eligible_tiers=(UniverseTier.CORE,),
        cadence="daily_scan_monthly_event_facts",
        priority=30,
        reason="core universe keeps full MOPS monthly revenue refresh from official disclosure routes",
        metadata={
            "normalized_target": "tw_monthly_revenue",
            "source_role": "official_reference",
            "storage_targets": ["normalized/tw_monthly_revenue"],
            "backup_source": "TEJ research-grade fallback only",
            "candidate_behavior": "defer_until_promoted_to_core",
            "archive_behavior": "skip_except_material_events",
        },
    ),
    SourceUpdateRule(
        connector_id="tw-mops-official-disclosures",
        dataset="tw_financial_statement",
        eligible_tiers=(UniverseTier.CORE,),
        cadence="daily_scan_quarterly_event_facts",
        priority=31,
        reason="core universe keeps MOPS financial statement and restatement/correction route refresh",
        metadata={
            "normalized_target": "tw_financial_statement",
            "source_role": "official_reference",
            "storage_targets": ["normalized/tw_financial_statement"],
            "restatement_correction_gap_report": "mops_restatement_correction_gap_report.v1",
            "backup_source": "TEJ research-grade fallback only",
            "candidate_behavior": "defer_until_promoted_to_core",
            "archive_behavior": "skip_except_material_events",
        },
    ),
    SourceUpdateRule(
        connector_id="tw-finmind-monthly-revenue",
        dataset="tw_monthly_revenue",
        eligible_tiers=(UniverseTier.CORE, UniverseTier.CANDIDATE),
        cadence="daily_after_close",
        priority=32,
        max_symbols_per_run=12,
        reason="FinMind monthly revenue, two years plus the year-earlier month, for active Taiwan symbols; availability is the statutory publication deadline",
        metadata={
            "source_dataset": "TaiwanStockMonthRevenue",
            "normalized_target": "tw_monthly_revenue",
            "source_role": "research_grade",
            "value_revision": "provider_latest_revision_not_first_release",
            "storage_targets": ["raw/finmind/tw_monthly_revenue", "normalized/tw_monthly_revenue"],
            "archive_behavior": "skip",
        },
    ),
    SourceUpdateRule(
        connector_id="tw-finmind-quarterly-statements",
        dataset="tw_financial_statement",
        eligible_tiers=(UniverseTier.CORE, UniverseTier.CANDIDATE),
        cadence="daily_after_close",
        priority=33,
        max_symbols_per_run=40,
        reason="FinMind quarterly income statements and balance sheets for active Taiwan symbols; availability is the statutory deadline",
        metadata={
            "source_dataset": "TaiwanStockFinancialStatements",
            "companion_source_dataset": "TaiwanStockBalanceSheet",
            "normalized_target": "tw_financial_statement",
            "source_role": "research_grade",
            "value_revision": "provider_latest_revision_not_first_release",
            "storage_targets": ["raw/finmind/tw_financial_statement", "normalized/tw_financial_statement"],
            "archive_behavior": "skip",
        },
    ),
    SourceUpdateRule(
        connector_id="tw-finmind-valuation",
        dataset="tw_valuation_bwibbu",
        eligible_tiers=(UniverseTier.CORE, UniverseTier.CANDIDATE),
        cadence="daily_after_close",
        priority=34,
        max_symbols_per_run=10,
        reason="FinMind daily P/E, P/B and dividend yield for active Taiwan symbols: newest days plus one rotating history page per run",
        metadata={
            "source_dataset": "TaiwanStockPER",
            "normalized_target": "tw_valuation_bwibbu",
            "source_role": "research_grade",
            "value_revision": "provider_latest_revision_not_first_release",
            "storage_targets": ["raw/finmind/tw_valuation_bwibbu", "normalized/tw_valuation_bwibbu"],
            "archive_behavior": "skip",
        },
    ),
    SourceUpdateRule(
        connector_id="tw-tdcc-shareholding-distribution",
        dataset="tdcc_shareholding_distribution",
        eligible_tiers=(UniverseTier.CORE, UniverseTier.CANDIDATE),
        cadence="weekly_after_tdcc_publication",
        priority=40,
        reason="TDCC weekly shareholding distribution supports holding-concentration features for active Taiwan symbols only",
        metadata={
            "detail_level": "weekly_shareholding_distribution",
            "source_role": "official_reference",
            "normalized_target": "tdcc_shareholding_distribution",
            "storage_targets": [
                "raw/tdcc/shareholding_distribution",
                "normalized/tdcc_shareholding_distribution",
            ],
            "raw_storage_policy": {
                "compression": "gzip",
                "retention_days": 2555,
                "partition": "raw/tdcc/shareholding_distribution/week=YYYY-WW/",
            },
            "archive_behavior": "skip_except_repair_selected",
            "repair_override_required": True,
        },
    ),
    SourceUpdateRule(
        connector_id="tw-taifex-futures-options-chip",
        dataset="taifex_futures_chip",
        eligible_tiers=(UniverseTier.CORE, UniverseTier.CANDIDATE),
        cadence="daily_after_taifex_publication",
        priority=45,
        reason="TAIFEX futures participant and open-interest context is market-level Taiwan chip evidence, not per-symbol archive fanout",
        metadata={
            "detail_level": "daily_derivatives_participant_flow",
            "source_role": "official_reference",
            "normalized_target": "taifex_futures_chip",
            "symbol_scope": "market_context_no_symbol_filter",
            "storage_targets": [
                "raw/taifex/futures_chip",
                "normalized/taifex_futures_chip",
            ],
            "raw_storage_policy": {
                "compression": "gzip",
                "retention_days": 2555,
                "partition": "raw/taifex/futures_chip/date=YYYY-MM-DD/",
            },
            "archive_behavior": "skip_symbol_archive_detail",
            "repair_override_required": True,
        },
    ),
    SourceUpdateRule(
        connector_id="tw-taifex-futures-options-chip",
        dataset="taifex_options_chip",
        eligible_tiers=(UniverseTier.CORE, UniverseTier.CANDIDATE),
        cadence="daily_after_taifex_publication",
        priority=46,
        reason="TAIFEX options put/call and open-interest context is market-level Taiwan regime evidence, not per-symbol archive fanout",
        metadata={
            "detail_level": "daily_options_participant_flow",
            "source_role": "official_reference",
            "normalized_target": "taifex_options_chip",
            "symbol_scope": "market_context_no_symbol_filter",
            "storage_targets": [
                "raw/taifex/options_chip",
                "normalized/taifex_options_chip",
            ],
            "raw_storage_policy": {
                "compression": "gzip",
                "retention_days": 2555,
                "partition": "raw/taifex/options_chip/date=YYYY-MM-DD/",
            },
            "archive_behavior": "skip_symbol_archive_detail",
            "repair_override_required": True,
        },
    ),
    SourceUpdateRule(
        connector_id="tw-taifex-futures-options-chip",
        dataset="taifex_ssf_contracts",
        eligible_tiers=(UniverseTier.CORE,),
        cadence="daily_after_taifex_publication",
        priority=47,
        reason="TAIFEX single stock and ETF futures margin, settlement and unit tables feed the instrument candidate list for active Taiwan paper personas",
        metadata={
            "detail_level": "daily_single_stock_futures_contract_master",
            "source_role": "official_reference",
            "normalized_target": "taifex_ssf_contracts",
            "symbol_scope": "active_tw_paper_persona_underlyings",
            "storage_targets": [
                "raw/taifex/ssf",
                "normalized/taifex_ssf_contracts",
            ],
            "raw_storage_policy": {
                "compression": "gzip",
                "retention_days": 2555,
                "partition": "raw/taifex/ssf/date=YYYY-MM-DD/",
            },
            "archive_behavior": "skip_symbol_archive_detail",
            "repair_override_required": True,
        },
    ),
    SourceUpdateRule(
        connector_id="tw-taifex-futures-options-chip",
        dataset="taifex_tx_daily",
        eligible_tiers=(UniverseTier.CORE, UniverseTier.CANDIDATE),
        cadence="daily_after_taifex_publication",
        priority=48,
        reason="TAIFEX TX and MTX daily price, settlement, volume and open interest are market-level Taiwan regime evidence; the official feed serves only the latest session so history accumulates forward only",
        metadata={
            "detail_level": "daily_index_futures_price_volume_open_interest",
            "source_role": "official_reference",
            "normalized_target": "taifex_tx_daily",
            "symbol_scope": "market_context_no_symbol_filter",
            "storage_targets": [
                "raw/taifex/tx_daily",
                "normalized/taifex_tx_daily",
            ],
            "raw_storage_policy": {
                "compression": "gzip",
                "retention_days": 2555,
                "partition": "raw/taifex/tx_daily/date=YYYY-MM-DD/",
            },
            "archive_behavior": "skip_symbol_archive_detail",
            "repair_override_required": True,
        },
    ),
    SourceUpdateRule(
        connector_id="tw-finmind-broker-bulk-parquet",
        dataset="tw_broker_trading_daily_backfill",
        eligible_tiers=(UniverseTier.CORE, UniverseTier.CANDIDATE),
        cadence="manual_one_time_historical_backfill",
        priority=200,
        reason="FinMind SponsorPro daily parquet backfills 2021-06-30 to now before falling back to TEJ or TWSE/TPEx purchased history",
        metadata={
            "source_dataset": "TaiwanStockTradingDailyReport",
            "entitlement_tier": "sponsorpro",
            "history_start": "2021-06-30",
            "raw_storage_partition": "raw/finmind/TaiwanStockTradingDailyReport/date=YYYY-MM-DD/",
            "normalization_target": "tw_broker_top",
            "archive_behavior": "filter_after_raw_partition_load",
            "run_by_default": False,
        },
    ),
    SourceUpdateRule(
        connector_id="tw-tej-research-datasets",
        dataset="tw_paid_historical_gap_fill",
        eligible_tiers=(UniverseTier.CORE, UniverseTier.CANDIDATE),
        cadence="manual_one_time_historical_backfill",
        priority=220,
        reason="TEJ paid tables fill older or vendor-specific Taiwan gaps only after public, FinMind, and Yahoo sources are exhausted",
        metadata={
            "candidate_dataset_codes": ["TWN/APRCD1", "TWN/AMTOP1", "TWN/ABSR20"],
            "normalization_targets": ["tw_price_daily", "tw_broker_top", "tw_financial_statement"],
            "purchased_table_allowlist_required": True,
            "credential_secret_ref_id": "env://TEJ_API_KEY",
            "archive_behavior": "gap_report_selected_price_only",
            "run_by_default": False,
        },
    ),
    SourceUpdateRule(
        connector_id="us-sec-edgar-filings",
        dataset="sec_filing_event",
        eligible_tiers=(UniverseTier.CORE, UniverseTier.CANDIDATE, UniverseTier.ARCHIVE),
        cadence="event_poll_daily",
        market="US",
        priority=30,
        reason="SEC EDGAR filing events are the official US event baseline for all tracked US symbols",
        metadata={
            "detail_level": "filing_event_metadata",
            "source_role": "official_reference",
            "storage_targets": ["raw/sec-edgar", "normalized/sec_filing_event"],
            "archive_behavior": "filing_events_only",
        },
    ),
    SourceUpdateRule(
        connector_id="us-fred-macro",
        dataset="macro_fred_observation",
        eligible_tiers=(UniverseTier.CORE, UniverseTier.CANDIDATE, UniverseTier.ARCHIVE),
        cadence="daily_weekly_monthly_by_series_frequency",
        market="GLOBAL",
        priority=80,
        reason="FRED macro series are global context and are maintained outside per-symbol detail fanout",
        metadata={
            "detail_level": "symbolless_macro_context",
            "source_role": "public_macro_reference",
            "symbol_scope": "global_no_symbol_filter",
            "storage_targets": ["normalized/macro_fred_observation"],
            "archive_behavior": "not_symbol_scoped",
        },
    ),
    SourceUpdateRule(
        connector_id="us-finra-short-sale",
        dataset="us_short_volume_daily",
        eligible_tiers=(UniverseTier.CORE, UniverseTier.CANDIDATE),
        cadence="daily_after_finra_publication_window",
        market="US",
        priority=85,
        max_symbols_per_run=500,
        reason="FINRA public daily short-volume files provide US short-sale pressure context for active research symbols",
        metadata={
            "detail_level": "daily_short_volume",
            "source_role": "public_short_sale_reference",
            "storage_targets": ["raw/finra/regsho", "normalized/us_short_volume_daily"],
            "expected_publication_delay_hours": 26,
            "archive_behavior": "skip",
        },
    ),
    SourceUpdateRule(
        connector_id="crypto-coingecko-spot",
        dataset="crypto_spot_ohlc_and_price",
        eligible_tiers=(UniverseTier.CORE, UniverseTier.CANDIDATE, UniverseTier.ARCHIVE),
        cadence="daily_crypto_24x7_poll",
        market="CRYPTO",
        priority=55,
        max_symbols_per_run=100,
        reason="CoinGecko keyless public API provides crypto spot OHLC and price research evidence for persona-crypto",
        metadata={
            "detail_level": "spot_ohlc_and_price_public_reference",
            "source_role": "public_crypto_market_reference",
            "provider_owned_adapter": "CoinGeckoSpotMarketAdapter.records_from_payload",
            "storage_targets": [
                "raw/coingecko/spot",
                "normalized/crypto_spot_ohlc",
                "normalized/crypto_spot_price",
            ],
            "symbol_id_mapping": {
                "BTC": "bitcoin",
                "ETH": "ethereum",
                "SOL": "solana",
            },
            "archive_behavior": "daily_price_baseline",
            "order_capable_provider": False,
        },
    ),
)


def active_universe_policy_payload(
    rules: Sequence[SourceUpdateRule | Mapping[str, Any]] = DEFAULT_SOURCE_UPDATE_RULES,
) -> dict[str, Any]:
    normalized_rules = tuple(_rule(rule) for rule in rules)
    archive_baseline_rules = [
        rule
        for rule in normalized_rules
        if UniverseTier.ARCHIVE in tuple(rule.eligible_tiers)
    ]
    archive_skipped_rules = [
        rule
        for rule in normalized_rules
        if UniverseTier.ARCHIVE not in tuple(rule.eligible_tiers)
    ]
    return {
        "schema_version": "active_universe_scheduling_policy.v1",
        "tiers": [
            {
                "tier": UniverseTier.CORE.value,
                "definition": "holdings, active strategies, and active research targets",
                "data_policy": "full price, financials, chip, broker top N, news, and event refresh",
            },
            {
                "tier": UniverseTier.CANDIDATE.value,
                "definition": "likely research or trading candidates",
                "data_policy": "price, chip summary, broker top N, and news metadata refresh",
            },
            {
                "tier": UniverseTier.ARCHIVE.value,
                "definition": "symbols removed from research and trading focus",
                "data_policy": "daily price and material events only; skip broker and detailed news fanout",
            },
        ],
        "transition_event_schema": {
            "schema_version": "universe_transition.v1",
            "required_fields": [
                "symbol",
                "market",
                "from_tier",
                "to_tier",
                "reason",
                "triggered_by",
                "effective_at",
            ],
            "tier_values": [tier.value for tier in UniverseTier],
        },
        "scheduling_rules": [rule.to_dict() for rule in normalized_rules],
        "summary": {
            "rule_count": len(normalized_rules),
            "archive_baseline_rule_count": len(archive_baseline_rules),
            "archive_detail_skip_rule_count": len(archive_skipped_rules),
            "core_detail_connector_ids": sorted(
                {
                    rule.connector_id
                    for rule in normalized_rules
                    if UniverseTier.CORE in tuple(rule.eligible_tiers)
                }
            ),
            "candidate_detail_connector_ids": sorted(
                {
                    rule.connector_id
                    for rule in normalized_rules
                    if UniverseTier.CANDIDATE in tuple(rule.eligible_tiers)
                }
            ),
            "archive_baseline_connector_ids": sorted({rule.connector_id for rule in archive_baseline_rules}),
        },
    }


def filter_source_update_rules(
    rules: Sequence[SourceUpdateRule | Mapping[str, Any]],
    *,
    connector_ids: Sequence[str] | None = None,
) -> tuple[SourceUpdateRule, ...]:
    """Normalize rules and optionally keep only those matching ``connector_ids``."""
    normalized_rules = tuple(_rule(rule) for rule in rules)
    if connector_ids is None:
        return normalized_rules
    wanted: set[str] = set()
    for raw in connector_ids:
        for part in str(raw or "").split(","):
            cid = part.strip()
            if cid:
                wanted.add(cid)
    return tuple(rule for rule in normalized_rules if rule.connector_id in wanted)


def build_active_universe_update_plan(
    members: Sequence[ActiveUniverseMember | Mapping[str, Any]],
    *,
    rules: Sequence[SourceUpdateRule | Mapping[str, Any]] = DEFAULT_SOURCE_UPDATE_RULES,
    connector_ids: Sequence[str] | None = None,
    personas: Sequence[Mapping[str, Any] | str] | None = None,
    runtime_bindings: Sequence[Mapping[str, Any]] | None = None,
    active_paper_symbols: Sequence[str] | None = None,
    market_data_storage_root: str | Path | None = None,
    connector_watermarks: Mapping[str, str | None] | None = None,
    run_date: str | None = None,
    ranking_timeout_seconds: float | None = None,
    _resolved_gate_universe: Mapping[str, Any] | None = None,
    _precomputed_gate_plans: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    normalized_members = tuple(_member(member) for member in members)
    normalized_rules = filter_source_update_rules(rules, connector_ids=connector_ids)
    members_by_tier: dict[str, list[str]] = {tier.value: [] for tier in UniverseTier}
    for member in normalized_members:
        members_by_tier[member.tier.value].append(member.symbol)

    effective_run_date = (
        str(run_date)[:10] if run_date else datetime.now(timezone.utc).date().isoformat()
    )
    resolved_gate = _resolved_gate_universe
    if (
        resolved_gate is None
        and market_data_storage_root is not None
        and any(
            FINMIND_GATE_FUNDAMENTAL_CONNECTOR_DATASETS.get(rule.connector_id) == rule.dataset
            for rule in normalized_rules
        )
    ):
        gate_active_symbols = _unique_symbols(
            member.symbol
            for rule in normalized_rules
            if FINMIND_GATE_FUNDAMENTAL_CONNECTOR_DATASETS.get(rule.connector_id) == rule.dataset
            for member in normalized_members
            if member.market == rule.market and member.tier in set(rule.eligible_tiers)
        )
        resolved_gate = resolve_finmind_gate_filer_universe(
            market_data_storage_root,
            active_symbols=gate_active_symbols,
            run_date=effective_run_date,
            timeout_seconds=ranking_timeout_seconds,
        )

    connector_updates: list[dict[str, Any]] = []
    skipped_archives: set[str] = set()
    for rule in sorted(normalized_rules, key=lambda item: (item.priority, item.connector_id)):
        eligible = [
            member
            for member in normalized_members
            if member.market == rule.market and member.tier in set(rule.eligible_tiers)
        ]
        symbols = _unique_symbols(member.symbol for member in eligible)
        symbol_scope = str(rule.metadata.get("symbol_scope") or "").strip()
        is_gate_fundamental = (
            market_data_storage_root is not None
            and resolved_gate is not None
            and FINMIND_GATE_FUNDAMENTAL_CONNECTOR_DATASETS.get(rule.connector_id) == rule.dataset
        )
        gate_plan: Mapping[str, Any] | None = None
        if symbol_scope in {"global_no_symbol_filter", "market_context_no_symbol_filter"}:
            symbols = []
        elif symbol_scope == "active_tw_paper_persona_underlyings":
            symbols = resolve_active_tw_paper_persona_underlyings(
                eligible,
                personas=personas,
                runtime_bindings=runtime_bindings,
                active_paper_symbols=active_paper_symbols,
                rule_metadata=rule.metadata,
            )
        if is_gate_fundamental and resolved_gate is not None:
            rule_key = (rule.connector_id, rule.dataset)
            if _precomputed_gate_plans is not None and rule_key in _precomputed_gate_plans:
                gate_plan = _precomputed_gate_plans[rule_key]
            else:
                wm = (connector_watermarks or {}).get(rule.connector_id)
                gate_plan = _plan_finmind_gate_rotation(
                    rule=rule,
                    active_symbols=symbols,
                    resolved=resolved_gate,
                    watermark=wm,
                    run_date=effective_run_date,
                )
            symbols = list(gate_plan["job_symbols"])
        elif rule.max_symbols_per_run is not None:
            symbols = symbols[: int(rule.max_symbols_per_run)]
        for member in normalized_members:
            if member.market == rule.market and member.tier == UniverseTier.ARCHIVE:
                skipped_archives.add(member.symbol)
        update_entry: dict[str, Any] = {
            "connector_id": rule.connector_id,
            "dataset": rule.dataset,
            "cadence": rule.cadence,
            "market": rule.market,
            "eligible_tiers": [tier.value for tier in rule.eligible_tiers],
            "symbols": symbols,
            "symbol_count": len(symbols),
            "priority": rule.priority,
            "reason": rule.reason,
            "metadata": dict(rule.metadata),
        }
        if symbol_scope == "active_tw_paper_persona_underlyings":
            update_entry["contracts"] = list(symbols)
        if gate_plan is not None:
            update_entry["gate_coverage"] = {
                "status": gate_plan["status"],
                "mode": gate_plan["mode"],
                "reason": gate_plan["reason"],
                "target_symbols": gate_plan["target_symbols"],
                "page_symbols": gate_plan["page_symbols"],
                "remaining_symbols": gate_plan["remaining_symbols"],
                "remaining_count": gate_plan["remaining_count"],
                "unbackfilled_before_count": gate_plan["unbackfilled_before_count"],
                "deferred_symbols": gate_plan["deferred_symbols"],
                "deferred_count": gate_plan["deferred_count"],
                "incomplete_symbols": gate_plan["incomplete_symbols"],
                "incomplete_count": gate_plan["incomplete_count"],
                "worst_case_rows": gate_plan["worst_case_rows"],
                "max_records": gate_plan["max_records"],
            }
            if gate_plan["symbol_history_starts"]:
                update_entry["symbol_history_starts"] = dict(gate_plan["symbol_history_starts"])
        connector_updates.append(update_entry)

    return {
        "schema_version": "active_universe_update_plan.v1",
        "policy_ref": "active_universe_scheduling_policy.v1",
        "members": [member.to_dict() for member in normalized_members],
        "rules": [rule.to_dict() for rule in normalized_rules],
        "connector_updates": connector_updates,
        "summary": {
            "member_count": len(normalized_members),
            "connector_update_count": len(connector_updates),
            "core_count": len(members_by_tier[UniverseTier.CORE.value]),
            "candidate_count": len(members_by_tier[UniverseTier.CANDIDATE.value]),
            "archive_count": len(members_by_tier[UniverseTier.ARCHIVE.value]),
            "archive_detail_updates_skipped": sorted(skipped_archives),
        },
    }


def build_active_universe_job_fanout(
    members: Sequence[ActiveUniverseMember | Mapping[str, Any]],
    *,
    rules: Sequence[SourceUpdateRule | Mapping[str, Any]] = DEFAULT_SOURCE_UPDATE_RULES,
    connector_ids: Sequence[str] | None = None,
    run_date: str,
    default_max_symbols_per_job: int = 50,
    personas: Sequence[Mapping[str, Any] | str] | None = None,
    runtime_bindings: Sequence[Mapping[str, Any]] | None = None,
    active_paper_symbols: Sequence[str] | None = None,
    market_data_storage_root: str | Path | None = None,
    connector_watermarks: Mapping[str, str | None] | None = None,
    ranking_timeout_seconds: float | None = None,
) -> dict[str, Any]:
    if default_max_symbols_per_job < 1:
        raise ValueError("default_max_symbols_per_job must be >= 1")
    fanout_started = time.monotonic()
    normalized_members = tuple(_member(member) for member in members)
    normalized_rules = filter_source_update_rules(rules, connector_ids=connector_ids)
    resolved_gate: dict[str, Any] | None = None
    gate_ranking_ms = 0.0
    if (
        market_data_storage_root is not None
        and any(
            FINMIND_GATE_FUNDAMENTAL_CONNECTOR_DATASETS.get(rule.connector_id) == rule.dataset
            for rule in normalized_rules
        )
    ):
        gate_active_symbols = _unique_symbols(
            member.symbol
            for rule in normalized_rules
            if FINMIND_GATE_FUNDAMENTAL_CONNECTOR_DATASETS.get(rule.connector_id) == rule.dataset
            for member in normalized_members
            if member.market == rule.market and member.tier in set(rule.eligible_tiers)
        )
        ranking_started = time.monotonic()
        resolved_gate = resolve_finmind_gate_filer_universe(
            market_data_storage_root,
            active_symbols=gate_active_symbols,
            run_date=run_date,
            timeout_seconds=ranking_timeout_seconds,
        )
        gate_ranking_ms = (time.monotonic() - ranking_started) * 1000.0

    sorted_rules = sorted(normalized_rules, key=lambda item: (item.priority, item.connector_id, item.dataset))
    precomputed_gate_plans: dict[tuple[str, str], dict[str, Any]] = {}
    if market_data_storage_root is not None and resolved_gate is not None:
        for rule in sorted_rules:
            if FINMIND_GATE_FUNDAMENTAL_CONNECTOR_DATASETS.get(rule.connector_id) != rule.dataset:
                continue
            eligible = [
                member
                for member in normalized_members
                if member.market == rule.market and member.tier in set(rule.eligible_tiers)
            ]
            symbols = _unique_symbols(member.symbol for member in eligible)
            wm = (connector_watermarks or {}).get(rule.connector_id)
            precomputed_gate_plans[(rule.connector_id, rule.dataset)] = _plan_finmind_gate_rotation(
                rule=rule,
                active_symbols=symbols,
                resolved=resolved_gate,
                watermark=wm,
                run_date=run_date,
            )

    plan_started = time.monotonic()
    plan = build_active_universe_update_plan(
        normalized_members,
        rules=normalized_rules,
        personas=personas,
        runtime_bindings=runtime_bindings,
        active_paper_symbols=active_paper_symbols,
        market_data_storage_root=market_data_storage_root,
        connector_watermarks=connector_watermarks,
        run_date=run_date,
        _resolved_gate_universe=resolved_gate,
        _precomputed_gate_plans=precomputed_gate_plans,
    )
    plan_ms = (time.monotonic() - plan_started) * 1000.0

    jobs: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    fanout_rules_ms: list[dict[str, Any]] = []
    for rule in sorted_rules:
        rule_started = time.monotonic()
        eligible = [
            member
            for member in normalized_members
            if member.market == rule.market and member.tier in set(rule.eligible_tiers)
        ]
        skipped.extend(
            {
                "symbol": member.symbol,
                "market": member.market,
                "tier": member.tier.value,
                "connector_id": rule.connector_id,
                "dataset": rule.dataset,
                "reason": "not-in-universe",
            }
            for member in normalized_members
            if member.market == rule.market and member.tier not in set(rule.eligible_tiers)
        )
        symbols = _unique_symbols(member.symbol for member in eligible)
        symbol_scope = str(rule.metadata.get("symbol_scope") or "").strip()
        gate_plan: dict[str, Any] | None = None
        if (
            market_data_storage_root is not None
            and resolved_gate is not None
            and FINMIND_GATE_FUNDAMENTAL_CONNECTOR_DATASETS.get(rule.connector_id) == rule.dataset
            and symbols
        ):
            gate_plan = precomputed_gate_plans[(rule.connector_id, rule.dataset)]
            if gate_plan["active_exceeds_cap"]:
                batch_size = int(rule.max_symbols_per_run or default_max_symbols_per_job)
                batches = [symbols[index : index + batch_size] for index in range(0, len(symbols), batch_size)]
            else:
                batches = [list(gate_plan["job_symbols"])]
        elif symbol_scope in {"global_no_symbol_filter", "market_context_no_symbol_filter"}:
            symbols = []
            batches = [[]]
        elif symbol_scope == "active_tw_paper_persona_underlyings":
            symbols = resolve_active_tw_paper_persona_underlyings(
                eligible,
                personas=personas,
                runtime_bindings=runtime_bindings,
                active_paper_symbols=active_paper_symbols,
                rule_metadata=rule.metadata,
            )
            if symbols:
                batch_size = int(rule.max_symbols_per_run or default_max_symbols_per_job)
                batches = [symbols[index : index + batch_size] for index in range(0, len(symbols), batch_size)]
            else:
                batches = []
        elif symbols:
            if (
                str(rule.metadata.get("job_class") or "").strip() == INTRADAY_MINUTE_JOB_CLASS
                or rule.connector_id == INTRADAY_MINUTE_CONNECTOR_ID
            ):
                universe_cap = min(
                    int(rule.max_symbols_per_run or INTRADAY_MINUTE_MAX_SYMBOLS_PER_SESSION),
                    INTRADAY_MINUTE_MAX_SYMBOLS_PER_SESSION,
                )
                if universe_cap < 1:
                    raise ValueError("max_symbols_per_run must be >= 1")
                if len(symbols) > universe_cap:
                    for excess_symbol in symbols[universe_cap:]:
                        skipped.append(
                            {
                                "symbol": excess_symbol,
                                "market": rule.market,
                                "connector_id": rule.connector_id,
                                "dataset": rule.dataset,
                                "reason": "universe-cap-exceeded",
                            }
                        )
                    symbols = symbols[:universe_cap]
                batches = [symbols]
            else:
                batch_size = int(rule.max_symbols_per_run or default_max_symbols_per_job)
                batches = [symbols[index : index + batch_size] for index in range(0, len(symbols), batch_size)]
        else:
            batches = []

        for batch_index, batch in enumerate(batches, start=1):
            job_entry: dict[str, Any] = {
                "schema_version": "active_universe_ingest_job.v1",
                "connector_id": rule.connector_id,
                "dataset": rule.dataset,
                "run_date": run_date,
                "market": rule.market,
                "cadence": rule.cadence,
                "priority": rule.priority,
                "symbols": list(batch),
                "symbol_count": len(batch),
                "batch_index": batch_index,
                "batch_count": len(batches),
                "eligible_tiers": [tier.value for tier in rule.eligible_tiers],
                "metadata": dict(rule.metadata),
            }
            if symbol_scope == "active_tw_paper_persona_underlyings":
                job_entry["contracts"] = list(batch)
            if gate_plan is not None:
                job_entry["gate_coverage"] = {
                    "status": gate_plan["status"],
                    "mode": gate_plan["mode"],
                    "reason": gate_plan["reason"],
                    "target_symbols": gate_plan["target_symbols"],
                    "page_symbols": gate_plan["page_symbols"],
                    "remaining_symbols": gate_plan["remaining_symbols"],
                    "remaining_count": gate_plan["remaining_count"],
                    "unbackfilled_before_count": gate_plan["unbackfilled_before_count"],
                    "deferred_symbols": gate_plan["deferred_symbols"],
                    "deferred_count": gate_plan["deferred_count"],
                    "incomplete_symbols": gate_plan["incomplete_symbols"],
                    "incomplete_count": gate_plan["incomplete_count"],
                    "worst_case_rows": gate_plan["worst_case_rows"],
                    "max_records": gate_plan["max_records"],
                }
                if gate_plan["symbol_history_starts"]:
                    job_entry["symbol_history_starts"] = dict(gate_plan["symbol_history_starts"])
                if gate_plan["rotation"] is not None:
                    job_entry["gate_coverage_rotation"] = dict(gate_plan["rotation"])
            jobs.append(job_entry)
        fanout_rules_ms.append(
            {
                "connector_id": rule.connector_id,
                "dataset": rule.dataset,
                "elapsed_ms": round((time.monotonic() - rule_started) * 1000.0, 3),
                "job_count": len(batches),
            }
        )

    phase_timing: dict[str, Any] = {
        "total_ms": round((time.monotonic() - fanout_started) * 1000.0, 3),
        "gate_ranking_ms": round(gate_ranking_ms, 3),
        "gate_ranking_fingerprint_ms": (
            (resolved_gate.get("timing_ms") or {}).get("fingerprint_ms")
            if resolved_gate is not None
            else None
        ),
        "ranking_cache_state": (
            str(resolved_gate.get("cache_state") or "unknown")
            if resolved_gate is not None
            else "not_applicable"
        ),
        "ranking_cache_hit": (
            bool(resolved_gate.get("cache_hit", False))
            if resolved_gate is not None
            else None
        ),
        "ranking_status": (
            resolved_gate.get("status") if resolved_gate is not None else None
        ),
        "ranking_reason": (
            resolved_gate.get("reason") if resolved_gate is not None else None
        ),
        "plan_ms": round(plan_ms, 3),
        "fanout_rules_ms": fanout_rules_ms,
    }

    return {
        "schema_version": "active_universe_ingest_fanout.v1",
        "run_date": run_date,
        "plan": plan,
        "jobs": jobs,
        "skipped": skipped,
        "phase_timing": phase_timing,
        "summary": {
            "job_count": len(jobs),
            "skipped_count": len(skipped),
            "connector_count": len({job["connector_id"] for job in jobs}),
            "default_max_symbols_per_job": default_max_symbols_per_job,
        },
    }


_MEMBER_RESERVED_KEYS = {"symbol", "tier", "market", "venue", "reason", "metadata"}


def _member(value: ActiveUniverseMember | Mapping[str, Any]) -> ActiveUniverseMember:
    if isinstance(value, ActiveUniverseMember):
        return value
    extra_meta = {str(k): v for k, v in value.items() if str(k) not in _MEMBER_RESERVED_KEYS}
    explicit_meta = dict(value.get("metadata") or {})
    merged_meta = {**extra_meta, **explicit_meta}
    return ActiveUniverseMember(
        symbol=str(value["symbol"]),
        tier=value.get("tier", UniverseTier.CANDIDATE.value),
        market=str(value.get("market") or "TW"),
        venue=value.get("venue"),
        reason=value.get("reason"),
        metadata=merged_meta,
    )


def _rule(value: SourceUpdateRule | Mapping[str, Any]) -> SourceUpdateRule:
    if isinstance(value, SourceUpdateRule):
        return value
    return SourceUpdateRule(
        connector_id=str(value["connector_id"]),
        dataset=str(value["dataset"]),
        eligible_tiers=value.get("eligible_tiers") or (),
        cadence=str(value.get("cadence") or "daily"),
        market=str(value.get("market") or "TW"),
        priority=int(value.get("priority") or 100),
        max_symbols_per_run=value.get("max_symbols_per_run"),
        reason=str(value.get("reason") or ""),
        metadata=dict(value.get("metadata") or {}),
    )


def _unique_symbols(symbols: Sequence[str] | Any) -> list[str]:
    result: list[str] = []
    for symbol in symbols:
        text = str(symbol or "").strip().upper()
        if text and text not in result:
            result.append(text)
    return result


_TW_UNDERLYING_VENUE_SUFFIXES = {"TW", "TWSE", "TSE", "TWO", "TPEX", "OTC"}

# Governed active Taiwan paper personas (PAPER-PERSONA-BASELINES-20261105 /
# PAPER-DRAWDOWN-CURRENT0040-CONFIG-20261021 in threshold_sweep_baselines.json).
GOVERNED_ACTIVE_TW_PAPER_PERSONAS: tuple[dict[str, str], ...] = (
    {
        "persona_id": "persona-be19a1fac471247f2b2a",
        "artifact_id": "artifact-persona-paper-298e138c136c9840b0e4",
        "binding_id": "rb-a1c3ada3d5894d57bc2e012f337753be",
        "symbol": "2330.TWSE",
        "market": "TW",
        "mode": "paper",
        "status": "active",
    },
    {
        "persona_id": "persona-9d4fb3f44cbc5e7cb84f",
        "artifact_id": "artifact-persona-paper-01390a4b72713295b001",
        "binding_id": "rb-fd733d7c192f45898bbe0e90c8555878",
        "symbol": "0050.TWSE",
        "market": "TW",
        "mode": "paper",
        "status": "active",
    },
    {
        "persona_id": "persona-d9363cffc0efbbbcbeb9",
        "artifact_id": "artifact-persona-paper-8ae996980eeccb80d928",
        "binding_id": "rb-eda9b9a3379d4fb5a09f0e8432c84f20",
        "symbol": "2317.TWSE",
        "market": "TW",
        "mode": "paper",
        "status": "active",
    },
    {
        "persona_id": "persona-current0040",
        "artifact_id": "artifact-persona-paper-00400aa279b49774cde4",
        "binding_id": "rb-2eebe2b7",
        "symbol": "2330.TW",
        "market": "TW",
        "mode": "paper",
        "status": "active",
    },
)

_PAPER_MODE_TOKENS = {
    "paper",
    "paper_active",
    "active_paper",
    "paper_persona",
    "active_paper_persona",
    "paper_trading",
    "sim",
    "simulation",
}
_NON_PAPER_MODE_TOKENS = {
    "research",
    "research_only",
    "backtest",
    "backtest_only",
    "live",
    "live_only",
    "production",
    "prod",
    "real",
    "canary",
    "shadow",
    "holding",
    "watchlist",
    "observation",
}
_INACTIVE_STATUS_TOKENS = {
    "inactive",
    "paused",
    "retired",
    "archived",
    "disabled",
    "stopped",
    "suspended",
    "draft",
    "pending",
    "superseded",
    "terminated",
    "closed",
    "halted",
    "deactivated",
    "rejected",
    "removed",
}
_ACTIVE_STATUS_TOKENS = {
    "active",
    "enabled",
    "running",
    "ready",
    "paper_active",
    "active_paper",
    "active_paper_persona",
}
_MODE_KEYS = (
    "mode",
    "execution_mode",
    "deployment_mode",
    "observed_deployment_mode",
    "trading_mode",
    "persona_mode",
    "runtime_mode",
    "stage",
    "deployment_stage",
    "lifecycle_stage",
    "environment",
    "env",
    "scope",
    "usage",
    "role",
    "target_mode",
    "expression_mode",
)
_STATUS_KEYS = (
    "status",
    "state",
    "lifecycle_state",
    "persona_status",
    "persona_state",
    "binding_status",
    "observed_binding_status",
    "binding_state",
    "runtime_status",
    "activation_status",
    "artifact_state",
)
_NESTED_PERSONA_KEYS = (
    "persona",
    "personas",
    "active_personas",
    "paper_personas",
    "active_paper_personas",
    "binding",
    "bindings",
    "runtime_bindings",
    "persona_bindings",
)


def _norm_token(value: Any) -> str:
    text = str(value or "").strip().lower()
    if not text:
        return ""
    return re.sub(r"[\s\-]+", "_", text)


def _reason_tokens(reason: Any) -> set[str]:
    text = str(reason or "").strip().lower()
    if not text:
        return set()
    normalized = _norm_token(text)
    parts = {
        _norm_token(part)
        for part in re.split(r"[,;/|\s]+", text)
        if _norm_token(part)
    }
    parts.add(normalized)
    return parts


def _mapping_is_inactive(data: Mapping[str, Any]) -> bool:
    for false_key in ("active", "is_active", "enabled", "paper_active", "active_paper_persona", "is_active_paper_persona"):
        if data.get(false_key) is False:
            return True
    for true_key in ("inactive", "paused", "retired", "archived", "disabled"):
        if data.get(true_key) is True:
            return True
    for key in _STATUS_KEYS:
        val = data.get(key)
        if val is None or isinstance(val, (Mapping, list, tuple, set)):
            continue
        tok = _norm_token(val)
        if tok in _INACTIVE_STATUS_TOKENS:
            return True
    return False


def _mapping_is_non_paper(data: Mapping[str, Any]) -> bool:
    for true_key in ("research_only", "is_research_only", "research", "live", "live_only", "is_live"):
        if data.get(true_key) is True:
            return True
    for false_key in ("paper", "paper_active", "active_paper_persona", "is_active_paper_persona", "paper_enabled"):
        if data.get(false_key) is False:
            return True
    for key in _MODE_KEYS:
        val = data.get(key)
        if val is None or isinstance(val, (Mapping, list, tuple, set)):
            continue
        tok = _norm_token(val)
        if tok in _NON_PAPER_MODE_TOKENS:
            return True
    for list_key in ("modes", "allowed_modes", "execution_modes", "stages"):
        seq = data.get(list_key)
        if isinstance(seq, (list, tuple, set)) and not isinstance(seq, (str, bytes)):
            tokens = {_norm_token(item) for item in seq if _norm_token(item)}
            if tokens and tokens.isdisjoint(_PAPER_MODE_TOKENS):
                return True
    return False


def _mapping_is_positive_paper(data: Mapping[str, Any], *, default_paper: bool = False) -> bool:
    if _mapping_is_inactive(data) or _mapping_is_non_paper(data):
        return False
    market = str(data.get("market") or "").strip().upper()
    if market and market != "TW":
        return False
    for true_key in ("paper_active", "active_paper_persona", "is_active_paper_persona", "paper_persona", "paper_enabled", "paper"):
        if data.get(true_key) is True:
            return True
    for key in (*_MODE_KEYS, *_STATUS_KEYS):
        val = data.get(key)
        if val is None or isinstance(val, (Mapping, list, tuple, set)):
            continue
        if _norm_token(val) in _PAPER_MODE_TOKENS:
            return True
    for list_key in ("modes", "allowed_modes", "execution_modes", "stages"):
        seq = data.get(list_key)
        if isinstance(seq, (list, tuple, set)) and not isinstance(seq, (str, bytes)):
            if any(_norm_token(item) in _PAPER_MODE_TOKENS for item in seq):
                return True
    return default_paper


def _extract_symbols_from_persona_entry(entry: Any) -> list[str]:
    if isinstance(entry, str):
        code = _normalize_tw_underlying_code(entry)
        return [code] if code else []
    if not isinstance(entry, Mapping):
        return []
    nested_intent = entry.get("binding_intent")
    check_obj = dict(entry)
    if isinstance(nested_intent, Mapping):
        for k, v in nested_intent.items():
            check_obj.setdefault(k, v)
    if not _mapping_is_positive_paper(check_obj):
        return []
    raw_symbols: list[Any] = []
    for single_key in ("symbol", "underlying", "underlying_code", "underlying_id", "security_id"):
        if check_obj.get(single_key):
            raw_symbols.append(check_obj[single_key])
    for multi_key in ("symbols", "underlyings", "underlying_codes"):
        seq = check_obj.get(multi_key)
        if isinstance(seq, (list, tuple, set)) and not isinstance(seq, (str, bytes)):
            raw_symbols.extend(seq)
    for nested_key in ("parameters", "market_scope", "strategy_artifact"):
        nested = check_obj.get(nested_key)
        if isinstance(nested, Mapping):
            if nested.get("symbol"):
                raw_symbols.append(nested["symbol"])
            seq = nested.get("symbols")
            if isinstance(seq, (list, tuple, set)) and not isinstance(seq, (str, bytes)):
                raw_symbols.extend(seq)
            inner_params = nested.get("parameters")
            if isinstance(inner_params, Mapping) and isinstance(inner_params.get("symbols"), (list, tuple, set)):
                raw_symbols.extend(inner_params["symbols"])
    return _unique_underlying_codes(raw_symbols)


def _member_nested_persona_state(metadata: Mapping[str, Any]) -> tuple[bool, bool]:
    """Return (has_nested_spec, has_active_paper_nested)."""
    has_spec = False
    has_active_paper = False
    for key in _NESTED_PERSONA_KEYS:
        if key not in metadata:
            continue
        has_spec = True
        val = metadata.get(key)
        default_paper = key in {"paper_personas", "active_paper_personas"}
        if isinstance(val, Mapping):
            if _mapping_is_positive_paper(val, default_paper=default_paper):
                has_active_paper = True
        elif isinstance(val, (list, tuple, set)) and not isinstance(val, (str, bytes)):
            for item in val:
                if isinstance(item, Mapping):
                    if _mapping_is_positive_paper(item, default_paper=default_paper):
                        has_active_paper = True
                elif isinstance(item, str) and item.strip():
                    if default_paper or _norm_token(item) in _PAPER_MODE_TOKENS:
                        has_active_paper = True
        elif isinstance(val, str) and val.strip():
            if default_paper or _norm_token(val) in _PAPER_MODE_TOKENS:
                has_active_paper = True
    return has_spec, has_active_paper


def _is_excluded_member(member: ActiveUniverseMember) -> bool:
    if member.market != "TW":
        return True
    r_tokens = _reason_tokens(member.reason)
    if r_tokens & (_NON_PAPER_MODE_TOKENS | _INACTIVE_STATUS_TOKENS):
        return True
    meta = member.metadata or {}
    if _mapping_is_inactive(meta) or _mapping_is_non_paper(meta):
        return True
    has_nested, has_active_paper_nested = _member_nested_persona_state(meta)
    if has_nested and not has_active_paper_nested:
        return True
    return False


def _is_explicit_active_paper_member(member: ActiveUniverseMember) -> bool:
    if _is_excluded_member(member):
        return False
    r_tokens = _reason_tokens(member.reason)
    if r_tokens & _PAPER_MODE_TOKENS:
        return True
    meta = member.metadata or {}
    if _mapping_is_positive_paper(meta):
        return True
    _has_nested, has_active_paper_nested = _member_nested_persona_state(meta)
    return has_active_paper_nested


def resolve_active_tw_paper_persona_underlyings(
    members: Sequence[ActiveUniverseMember | Mapping[str, Any]],
    *,
    personas: Sequence[Mapping[str, Any] | str] | None = None,
    runtime_bindings: Sequence[Mapping[str, Any]] | None = None,
    active_paper_symbols: Sequence[str] | None = None,
    rule_metadata: Mapping[str, Any] | None = None,
) -> list[str]:
    """Resolve normalized TW underlying codes for active Taiwan paper personas.

    Excludes ``research``/``research_only``, ``live``, and ``inactive``/``paused``/
    ``retired`` members or persona bindings while preserving governed active paper
    persona underlyings.
    """
    normalized_members = tuple(_member(m) for m in members)
    eligible_core = [
        m
        for m in normalized_members
        if m.market == "TW" and m.tier == UniverseTier.CORE and not _is_excluded_member(m)
    ]
    if not eligible_core:
        return []

    rule_meta = dict(rule_metadata or {})
    explicit_governed_codes: list[str] = []
    has_explicit_governed_input = False

    for symbol_seq in (
        active_paper_symbols,
        rule_meta.get("active_paper_symbols"),
        rule_meta.get("active_paper_underlyings"),
        rule_meta.get("paper_persona_underlyings"),
    ):
        if symbol_seq is not None:
            has_explicit_governed_input = True
            if isinstance(symbol_seq, str):
                explicit_governed_codes.extend(
                    _unique_underlying_codes(part for part in re.split(r"[,;\s]+", symbol_seq) if part)
                )
            elif isinstance(symbol_seq, (list, tuple, set)):
                explicit_governed_codes.extend(_unique_underlying_codes(symbol_seq))

    env_symbols = os.getenv("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS", "").strip()
    if env_symbols:
        has_explicit_governed_input = True
        explicit_governed_codes.extend(
            _unique_underlying_codes(part for part in re.split(r"[,;\s]+", env_symbols) if part)
        )

    for persona_seq in (
        personas,
        runtime_bindings,
        rule_meta.get("personas"),
        rule_meta.get("active_paper_personas"),
        rule_meta.get("runtime_bindings"),
        rule_meta.get("persona_bindings"),
    ):
        if persona_seq is not None:
            has_explicit_governed_input = True
            if isinstance(persona_seq, Mapping):
                explicit_governed_codes.extend(_extract_symbols_from_persona_entry(persona_seq))
            elif isinstance(persona_seq, (list, tuple, set)):
                for entry in persona_seq:
                    explicit_governed_codes.extend(_extract_symbols_from_persona_entry(entry))

    if has_explicit_governed_input:
        allowed_codes = set(_unique_underlying_codes(explicit_governed_codes))
        return _unique_underlying_codes(
            m.symbol for m in eligible_core if _normalize_tw_underlying_code(m.symbol) in allowed_codes
        )

    explicit_paper_members = [m for m in eligible_core if _is_explicit_active_paper_member(m)]
    if explicit_paper_members:
        return _unique_underlying_codes(m.symbol for m in explicit_paper_members)

    default_governed_codes = set(
        _unique_underlying_codes(
            code
            for entry in GOVERNED_ACTIVE_TW_PAPER_PERSONAS
            for code in _extract_symbols_from_persona_entry(entry)
        )
    )
    return _unique_underlying_codes(
        m.symbol for m in eligible_core if _normalize_tw_underlying_code(m.symbol) in default_governed_codes
    )


def _normalize_tw_underlying_code(symbol: Any) -> str:
    text = str(symbol or "").strip().upper()
    if text.startswith("EQ:"):
        text = text[3:].strip()
    if "." in text:
        base, suffix = text.rsplit(".", 1)
        if suffix in _TW_UNDERLYING_VENUE_SUFFIXES and base:
            return base
    return text


def _unique_underlying_codes(symbols: Sequence[str] | Any) -> list[str]:
    return _unique_symbols(_normalize_tw_underlying_code(symbol) for symbol in symbols)
