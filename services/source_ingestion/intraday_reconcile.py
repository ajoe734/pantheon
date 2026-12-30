"""Daily reconciliation of ``tw_price_1m`` against official ``tw_price_daily``
(SD_INTRADAY_MINUTE_BARS §5, DEV_PLAN §4 K3).

Per ``(symbol, session_date)``: aggregate the stored regular-session minute bars to
OHLCV and compare with the official daily row.

* ``pass``  -> a reconciliation record is written (real ``reconciled_at``, computed
  ``bar_availability_ts``). Only :func:`read_reconciled_rows` exposes such a day.
* ``fail`` / ``no_official_row`` / ``official_row_conflict`` -> the store quarantines
  the symbol-day (``IntradayStore.quarantine_symbol_day``), which hides it from
  ``IntradayStore.read_rows`` as well.
* ``pending_official`` (the official partition for that date is absent or not yet
  available) and ``minute_missing`` (official row, no minute data) change nothing.

Never done here: editing/interpolating/clipping minute bars, writing ``tw_price_daily``,
widening tolerances, back-dating availability. A quarantined day returns to a loader
only through :func:`readmit_after_refetch` (a later re-fetch that itself passes) or an
operator :func:`record_waiver` (``waived=True``, never replication evidence). Minute
shards stay immutable: readmitted rows live in a sidecar, the original shard is kept.
"""

from __future__ import annotations

import gzip
import hashlib
import inspect
import json
import re
from bisect import bisect_left
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence
from urllib.parse import urlparse

from .daily_bars_store import (
    COLLECTOR_CAPTURE_TIME_FIELD,
    _DATE_KEYS as _DAILY_BARS_DATE_KEYS,
    _available_time as _daily_bars_available_time,
    validate_trade_date,
)
from .intraday_store import (
    CONTENT_FIELDS,
    QUARANTINE_DIR,
    STATUS_ACCEPTED,
    STATUS_QUARANTINED,
    IntradayStore,
    IntradayStoreError,
    _atomic_write,
    _canonical,
    _gz_bytes,
    _iso,
    _read_gz_lines,
    _safe_date,
    _safe_symbol,
    _sha256,
)
from .tw_close_reconcile import collector_close_lineage

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "intraday_reconciliation.json"
RECONCILED_DIR = Path("normalized") / "tw_price_1m_reconciled"
RECORD_SCHEMA = "tw_price_1m_reconciliation.v1"
TAIPEI = timezone(timedelta(hours=8))

OUTCOME_PASS = "pass"
OUTCOME_FAIL = "fail"
OUTCOME_NO_OFFICIAL = "no_official_row"
OUTCOME_CONFLICT = "official_row_conflict"
OUTCOME_PENDING = "pending_official"
OUTCOME_MINUTE_MISSING = "minute_missing"
OUTCOME_ALREADY_QUARANTINED = "already_quarantined"
OUTCOME_NOT_APPLICABLE = "not_applicable"
QUARANTINE_OUTCOMES = frozenset({OUTCOME_FAIL, OUTCOME_NO_OFFICIAL, OUTCOME_CONFLICT})
# Outcomes that count in the pass-rate denominator (a decided day).
RATE_OUTCOMES = QUARANTINE_OUTCOMES | {OUTCOME_PASS, OUTCOME_ALREADY_QUARANTINED}

PRICE_FIELDS = ("open", "high", "low", "close")

BASIS_OFFICIAL_TOTAL = "official_total"
BASIS_OFFICIAL_MINUS_COMPONENTS = "official_total_minus_non_regular_categories"
BASIS_CLOSING_REPORT = "closing_report_provisional"
VALID_VOLUME_BASES = frozenset({BASIS_OFFICIAL_TOTAL, BASIS_CLOSING_REPORT})
REJUDGE_RESOLUTION = "volume_basis_closing_report_rejudged_pass"
REJUDGE_FAIL_RESOLUTION = "volume_basis_closing_report_rejudged_fail"
KIND_REJUDGEMENT_FAILED = "rejudgement_failed"
QUARANTINE_RESOLUTION_SCHEMA = "tw_price_1m_quarantine_resolution.v1"
OPERATOR_BASIS_DECISION_DATE = "2026-12-22"
DEFAULT_CLOSING_REPORT_LOOKBACK_TRADING_DAYS = 5
_COLLECTOR_SOURCE_MARKET: Mapping[str, str] = {
    "collector-tw-twse-price-history": "TWSE",
    "collector-tw-tpex-price-history": "TPEX",
}
_COLLECTOR_HOST_MARKET: Mapping[str, str] = {
    "www.twse.com.tw": "TWSE",
    "www.tpex.org.tw": "TPEX",
}
CLOSING_REPORT_UNAVAILABLE_REASONS = frozenset({
    "closing_report_missing",
    "closing_report_conflict",
    "closing_report_market_mismatch",
    "closing_report_availability_unknown",
    "closing_report_invalid",
})
_CLOSE_CAPTURE_RUN_ID_RE = re.compile(r"^close-(\d{4}-\d{2}-\d{2})-((?:[01]\d|2[0-3])[0-5]\d)$")


def is_close_capture_bundle_run_id(bundle_run_id: Any, session_date: str) -> bool:
    """True iff ``bundle_run_id`` matches ``close-<session_date>-<HHMM>`` for ``session_date``."""
    if not isinstance(bundle_run_id, str) or bundle_run_id != bundle_run_id.strip():
        return False
    match = _CLOSE_CAPTURE_RUN_ID_RE.fullmatch(bundle_run_id)
    if match is None:
        return False
    run_day, _hhmm = match.groups()
    return validate_trade_date(run_day) == run_day and run_day == session_date


class ReconcileError(RuntimeError):
    pass


class OfficialDailyUnavailableError(ReconcileError):
    """Official daily price store is absent or holds no trading days yet (distinct from corruption)."""
    pass


# ---------------------------------------------------------------- config
@dataclass(frozen=True)
class ReconcileConfig:
    price_tolerance_pct: Decimal
    price_tolerance_ticks: int
    volume_tolerance_pct: Decimal
    min_coverage: Decimal
    max_gap_minutes: int
    expected_bars: int
    session_open: tuple[int, int]
    session_last: tuple[int, int]
    volume_unit_factor: Decimal
    volume_unit_status: str
    tick_bands: tuple[tuple[Decimal, Decimal], ...]
    volume_component_categories: tuple[str, ...]
    pass_rate_review_below: Decimal
    pass_rate_window_days: int
    config_hash: str
    raw: Mapping[str, Any] = field(default_factory=dict, compare=False)
    volume_basis: str = BASIS_OFFICIAL_TOTAL
    volume_basis_effective_from: str | None = None
    closing_report_lookback_trading_days: int = DEFAULT_CLOSING_REPORT_LOOKBACK_TRADING_DAYS

    def uses_closing_report_basis(self, session_date: str) -> bool:
        return self.volume_basis == BASIS_CLOSING_REPORT and (
            self.volume_basis_effective_from is None or session_date >= self.volume_basis_effective_from
        )

    def tick_size(self, price: Decimal) -> Decimal:
        tick = self.tick_bands[0][1]
        for low, size in self.tick_bands:
            if price >= low:
                tick = size
        return tick

    def tolerances(self) -> dict[str, Any]:
        return {
            "price_pct": str(self.price_tolerance_pct), "price_ticks": self.price_tolerance_ticks,
            "volume_pct": str(self.volume_tolerance_pct), "min_coverage": str(self.min_coverage),
            "max_gap_minutes": self.max_gap_minutes, "volume_unit_factor": str(self.volume_unit_factor),
            "volume_unit_status": self.volume_unit_status,
        }


def _hm(text: str) -> tuple[int, int]:
    hh, mm = str(text).split(":")
    return int(hh), int(mm)


def load_config(path: str | Path | None = None) -> ReconcileConfig:
    cfg_path = Path(path) if path else DEFAULT_CONFIG_PATH
    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    if raw.get("auto_widen_tolerance"):
        raise ReconcileError("auto_widen_tolerance must stay false (SD §5)")
    bands = tuple(sorted((Decimal(b["min_price"]), Decimal(b["tick"])) for b in raw["tick_size_bands"]))
    raw_basis = str(raw.get("volume_basis") or BASIS_OFFICIAL_TOTAL).strip()
    if raw_basis not in VALID_VOLUME_BASES:
        raise ReconcileError(f"unsupported volume_basis: {raw_basis!r}")
    raw_effective = raw.get("volume_basis_effective_from")
    effective_from: str | None = None
    if raw_effective not in (None, ""):
        eff_text = str(raw_effective).strip()
        eff_norm = validate_trade_date(eff_text)
        if eff_norm is None or eff_norm != eff_text:
            raise ReconcileError(f"invalid volume_basis_effective_from: {raw_effective!r}")
        effective_from = eff_norm
    raw_lookback = raw.get("closing_report_lookback_trading_days", DEFAULT_CLOSING_REPORT_LOOKBACK_TRADING_DAYS)
    if isinstance(raw_lookback, bool) or not isinstance(raw_lookback, int) or raw_lookback < 0:
        raise ReconcileError(f"invalid closing_report_lookback_trading_days: {raw_lookback!r}")
    cfg = ReconcileConfig(
        price_tolerance_pct=Decimal(raw["price_tolerance_pct"]),
        price_tolerance_ticks=int(raw["price_tolerance_ticks"]),
        volume_tolerance_pct=Decimal(raw["volume_tolerance_pct"]),
        min_coverage=Decimal(raw["min_coverage"]),
        max_gap_minutes=int(raw["max_consecutive_missing_minutes"]),
        expected_bars=int(raw["expected_bars"]),
        session_open=_hm(raw["session_open"]),
        session_last=_hm(raw["session_last_bar_start"]),
        volume_unit_factor=Decimal(raw["volume_unit_factor"]),
        volume_unit_status=str(raw.get("volume_unit_status") or ""),
        tick_bands=bands,
        volume_component_categories=tuple(raw.get("volume_component_categories") or ()),
        pass_rate_review_below=Decimal(raw["pass_rate_operator_review_below"]),
        pass_rate_window_days=int(raw["pass_rate_window_trading_days"]),
        config_hash=_sha256(_canonical(raw)),
        raw=raw,
        volume_basis=raw_basis,
        volume_basis_effective_from=effective_from,
        closing_report_lookback_trading_days=raw_lookback,
    )
    span = (cfg.session_last[0] * 60 + cfg.session_last[1]) - (cfg.session_open[0] * 60 + cfg.session_open[1]) + 1
    if span != cfg.expected_bars:
        raise ReconcileError(f"expected_bars {cfg.expected_bars} != session minutes {span}")
    return cfg


# ---------------------------------------------------------------- time helpers
def _parse_ts(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return (value if value.tzinfo else value.replace(tzinfo=TAIPEI)).astimezone(timezone.utc)
    text = str(value or "").strip()
    if not text:
        return None
    if len(text) <= 10:
        text = f"{text}T14:30:00+08:00"  # date-only availability = regular daily publish time
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=TAIPEI)).astimezone(timezone.utc)


def _parse_official_ts(value: Any) -> datetime | None:
    """Parse official daily ``available_time`` with ``DailyBarsStore._available_time`` semantics:
    date-only -> 14:30+08:00 (06:30Z), explicit Z / offset preserved, naive timestamp -> UTC."""
    if isinstance(value, bool) or not _has_present_value(value):
        return None
    return _daily_bars_available_time(({"available_time": value},))


def _resolve_avail_raws(raws: Iterable[Any]) -> tuple[datetime | None, bool]:
    """Resolve present ``available_time`` values into ``(latest_utc, malformed)``."""
    avail: datetime | None = None
    for raw in raws:
        if not _has_present_value(raw):
            continue
        parsed = _parse_official_ts(raw)
        if parsed is None:
            return None, True
        if avail is None or parsed > avail:
            avail = parsed
    return avail, False


def _merge_avail_states(
    left: tuple[datetime | None, bool],
    right: tuple[datetime | None, bool],
) -> tuple[datetime | None, bool]:
    """Combine two ``(available_at, malformed)`` states, distinguishing absent from malformed."""
    l_avail, l_bad = left
    r_avail, r_bad = right
    if l_bad or r_bad:
        return None, True
    if l_avail is None:
        return r_avail, False
    if r_avail is None:
        return l_avail, False
    return (l_avail if l_avail >= r_avail else r_avail), False


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _dec(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return out if out.is_finite() else None


# ---------------------------------------------------------------- official daily rows
SHARES_PER_LOT = Decimal(1000)


def _official_volume_shares(body: Mapping[str, Any]) -> Decimal | None:
    """Official volume in shares. TPEx monthly history only publishes ``volume_lots``
    (成交張數, 1 lot = 1000 shares) with ``volume`` null; TWSE publishes shares.
    Both null means a true no-trade quote."""
    shares = _dec(body.get("volume"))
    if shares is not None:
        return shares
    lots = _dec(body.get("volume_lots"))
    return None if lots is None else lots * SHARES_PER_LOT


@dataclass(frozen=True)
class VolumeComponent:
    """One official non-regular volume category (odd lot / after-hours fixed / block ...) of a
    symbol-day, bound to its own stock/date/market/unit and source line hash."""
    symbol: str
    date: str
    market: str | None
    category: str
    shares: Decimal | None  # normalized to shares; None = malformed/unsupported unit
    unit: str
    available_at: datetime | None
    ref: Mapping[str, Any]


def _component_from_body(body: Mapping[str, Any], ref: Mapping[str, Any], default_avail: Any) -> VolumeComponent:
    unit = str(body.get("unit") or "").lower()
    raw = _dec(body.get("volume"))
    shares = raw if unit == "shares" else raw * SHARES_PER_LOT if unit == "lots" and raw is not None else None
    market = body.get("market")
    symbol, day = body.get("symbol"), body.get("date")
    if not isinstance(symbol, str) or not symbol.strip() or not isinstance(day, str):
        raise ValueError("component identity (symbol/date) missing or untyped")
    norm_day = validate_trade_date(day)
    if norm_day is None:
        raise ValueError("component date is not a valid session date")
    return VolumeComponent(
        symbol.strip().upper(), norm_day, None if market is None else str(market).upper(),
        str(body.get("category") or ""), shares, unit, _parse_ts(body.get("available_time") or default_avail), ref)


def _venue_market(symbol: Any) -> str | None:
    """Market of a stored daily bar or suffixed symbol: ``.TWSE`` -> TWSE, ``.TPEX`` / ``.TWO`` -> TPEX;
    a bare code or coarse ``.TW`` gives None (never guessed)."""
    if not isinstance(symbol, str):
        return None
    text = symbol.strip()
    suffix = text.rpartition(".")[2].upper() if "." in text else ""
    return {"TWSE": "TWSE", "TPEX": "TPEX", "TWO": "TPEX"}.get(suffix)


_PROVEN_MARKETS: Mapping[str, str] = {
    "TWSE": "TWSE",
    "TSE": "TWSE",
    "TPEX": "TPEX",
    "TWO": "TPEX",
    "OTC": "TPEX",
    "GRETAI": "TPEX",
    "GTSM": "TPEX",
}


def _normalize_market(value: Any) -> str | None:
    """Normalize a proven exchange/venue token per taiwan_official._canonical_venue;
    coarse ``TW``, blanks, and unknown strings give ``None``."""
    if not isinstance(value, str):
        return None
    text = value.strip().upper()
    if not text:
        return None
    return _PROVEN_MARKETS.get(text)


def _collect_market_claims(*, symbols: Iterable[Any] = (), markets: Iterable[Any] = ()) -> tuple[str, ...]:
    claims: set[str] = set()
    for sym in symbols:
        venue = _venue_market(sym)
        if venue is not None:
            claims.add(venue)
    for mkt in markets:
        norm = _normalize_market(mkt)
        if norm is not None:
            claims.add(norm)
    return tuple(sorted(claims))


_RUN_FILE_SYMBOL_KEYS = ("symbol", "symbol_canonical")
_RUN_FILE_FALLBACK_DATE_KEYS = ("session_date",)
_RUN_FILE_MARKET_KEYS = ("market", "venue", "exchange")


def _symbol_text(value: Any) -> str | None:
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return None


def _valid_symbol_value(value: Any) -> bool:
    return _symbol_text(value) is not None


def _has_present_value(value: Any) -> bool:
    return value is not None and (not isinstance(value, str) or bool(value.strip()))


def _mapping_has_any_key(mapping: Mapping[str, Any], keys: Sequence[str]) -> bool:
    return any(_has_present_value(mapping.get(k)) for k in keys)


def _same_bare_symbol(candidate: Any, target_bare: str) -> bool:
    text = _symbol_text(candidate)
    return bool(target_bare) and text is not None and _bare(text) == target_bare


def _mapping_for_other_symbol(mapping: Mapping[str, Any], target_bare: str) -> bool:
    for key in _RUN_FILE_SYMBOL_KEYS:
        val = mapping.get(key)
        if not _has_present_value(val):
            continue
        if not _same_bare_symbol(val, target_bare):
            return True
    return False


def _mapping_symbol_state(
    mapping: Mapping[str, Any], target_bare: str
) -> tuple[bool, bool, bool]:
    """Return ``(has_symbol, all_match_target, canonical_raw_conflict)`` for one mapping.

    Follows ``DailyBarsStore.extract_rows`` symbol precedence (``symbol_canonical`` before
    ``symbol``):
    - ``has_symbol``: at least one of ``symbol_canonical`` or ``symbol`` is present.
    - ``all_match_target``: every present symbol key matches ``target_bare``.
    - ``canonical_raw_conflict``: both ``symbol_canonical`` and raw ``symbol`` are present
      and exactly one matches ``target_bare``.
    """
    raw_canon = mapping.get("symbol_canonical")
    raw_sym = mapping.get("symbol")
    has_canon = _has_present_value(raw_canon)
    has_raw = _has_present_value(raw_sym)
    if not has_canon and not has_raw:
        return False, False, False
    canon_ok = _same_bare_symbol(raw_canon, target_bare) if has_canon else True
    raw_ok = _same_bare_symbol(raw_sym, target_bare) if has_raw else True
    if has_canon and has_raw and (canon_ok != raw_ok):
        return True, False, True
    return True, canon_ok and raw_ok, False


def _resolve_envelope_day(sources: Sequence[Mapping[str, Any]]) -> tuple[bool, str | None, int | None]:
    """Resolve the effective trade date across ``sources`` using ``DailyBarsStore`` normalization and precedence.

    Shares ``daily_bars_store._DATE_KEYS`` (``trade_date``, ``as_of_date``, ``date``, ``event_time``)
    and ``daily_bars_store.validate_trade_date`` across all ``sources`` first, matching
    ``DailyBarsStore.extract_rows`` exact key/fallback behavior. Only when none of those keys are
    present anywhere in ``sources`` does it fall back to ``session_date`` to preserve cross-day
    protection.
    """
    for key_group in (_DAILY_BARS_DATE_KEYS, _RUN_FILE_FALLBACK_DATE_KEYS):
        saw_date_key = False
        for idx, src in enumerate(sources):
            for key in key_group:
                val = src.get(key)
                if val in (None, ""):
                    continue
                saw_date_key = True
                iso_day = validate_trade_date(val)
                if iso_day is not None:
                    return True, iso_day, idx
                break
        if saw_date_key:
            return True, None, None
    return False, None, None


def _resolve_formal_daily_bars_day(sources: Sequence[Mapping[str, Any]]) -> str | None:
    """Resolve trade date using ``DailyBarsStore.extract_rows`` exact key/source order."""
    for src in sources:
        trade_date: str | None = None
        for key in _DAILY_BARS_DATE_KEYS:
            val = src.get(key)
            if val not in (None, ""):
                trade_date = validate_trade_date(val)
                break
        if trade_date:
            return trade_date
    return None


def _parse_aware_event_instant(value: Any) -> datetime | None:
    """Parse an explicit timezone-aware ``event_time`` timestamp into UTC, or return ``None``."""
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo is not None else None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if len(text) <= 10:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    elif len(text) > 4 and text[-4:].upper() == " UTC":
        text = text[:-4].rstrip() + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(timezone.utc)


def _equivalent_event_instant(left: Any, right: Any) -> bool:
    """Return True when both values are timezone-aware timestamps representing the exact same UTC instant."""
    l_dt = _parse_aware_event_instant(left)
    r_dt = _parse_aware_event_instant(right)
    return l_dt is not None and r_dt is not None and l_dt == r_dt


def _formal_event_time_for_day(sources: Sequence[Mapping[str, Any]], target_day: str) -> Any:
    """Return the highest-precedence aware ``event_time`` for ``target_day`` when ``sources`` establish ``target_day``."""
    if not target_day or _resolve_formal_daily_bars_day(sources) != target_day:
        return None
    for src in sources:
        saw_formal, formal_day = _mapping_explicit_formal_day(src)
        if saw_formal and formal_day is not None and formal_day != target_day:
            continue
        val = src.get("event_time")
        if val in (None, ""):
            continue
        if _parse_aware_event_instant(val) is None:
            return None
        if (saw_formal and formal_day == target_day) or validate_trade_date(val) == target_day:
            return val
        return None
    return None


def _trading_status_is_not_traded(sources: Sequence[Mapping[str, Any]]) -> bool:
    """Return True when the highest-precedence present ``trading_status`` is ``not_traded``."""
    for src in sources:
        val = src.get("trading_status")
        if val not in (None, ""):
            return val == "not_traded"
    return False


def _effective_trading_status_is_not_traded(
    body: Mapping[str, Any] | None,
    norm: Mapping[str, Any] | None,
    meta: Mapping[str, Any] | None,
    target_bare: str,
    target_day: str,
    *,
    explicit_day_from_body: bool | None = None,
    explicit_day_from_norm: bool | None = None,
    primary_source: Mapping[str, Any] | None = None,
    equivalent_event_time: Any = None,
) -> bool:
    """Unified ``trading_status == 'not_traded'`` check across compatible ``(norm, body, meta)`` sources.

    Matches ``daily_bars_completion.effective_metadata`` + ``DailyBarsStore.extract_rows``
    precedence: ``normalized_row`` overrides ``body``, which overrides outer ``metadata``.
    Incompatible foreign-symbol or other-day sources are excluded so they cannot suppress
    a valid same-stock/same-day row.
    """
    body_map = body if isinstance(body, Mapping) else None
    norm_map = norm if isinstance(norm, Mapping) else None
    meta_map = meta if isinstance(meta, Mapping) else None
    if explicit_day_from_body is None:
        explicit_day_from_body = (
            body_map is not None
            and meta_map is not None
            and _body_supplies_explicit_trade_day(
                body_map, norm_map, meta_map, target_bare=target_bare or None
            ) == target_day
        )
    if explicit_day_from_norm is None:
        explicit_day_from_norm = (
            body_map is not None
            and meta_map is not None
            and _norm_supplies_explicit_trade_day(
                body_map, norm_map, meta_map, target_bare=target_bare or None
            ) == target_day
        )

    sources: list[Mapping[str, Any]] = []
    if norm_map is not None and (
        norm_map is primary_source or not target_bare or not _mapping_for_other_symbol(norm_map, target_bare)
    ):
        norm_event_overridden = (
            explicit_day_from_body
            or (
                meta_map is not None
                and _mapping_has_same_explicit_day(meta_map, target_day)
                and not _norm_has_standalone_event_day(norm_map)
            )
        )
        norm_day_ok = (norm_map is primary_source) or (
            not _mapping_has_other_parsed_day(
                norm_map,
                target_day,
                allow_event_time_override=norm_event_overridden,
                equivalent_event_time=equivalent_event_time,
            )
        )
        if norm_day_ok:
            sources.append(norm_map)

    if body_map and body_map is not norm_map and (
        body_map is primary_source or not target_bare or not _mapping_for_other_symbol(body_map, target_bare)
    ):
        body_event_overridden = (
            bool(explicit_day_from_norm)
            or (
                meta_map is not None
                and _mapping_has_same_explicit_day(meta_map, target_day)
                and _resolve_body_formal_identity(body_map) is None
            )
        )
        body_day_ok = (body_map is primary_source) or (
            not _mapping_has_other_parsed_day(
                body_map,
                target_day,
                allow_event_time_override=body_event_overridden,
                equivalent_event_time=equivalent_event_time,
            )
        )
        if body_day_ok:
            sources.append(body_map)

    if (
        meta_map
        and meta_map is not body_map
        and meta_map is not norm_map
        and (meta_map is primary_source or not target_bare or not _mapping_for_other_symbol(meta_map, target_bare))
    ):
        meta_only_sym = (
            (body_map is None or _first_valid_symbol((body_map,)) is None)
            and (norm_map is None or _first_valid_symbol((norm_map,)) is None)
        )
        meta_day_ok = (meta_map is primary_source) or _outer_meta_fields_day_compatible(
            body_map,
            norm_map,
            meta_map,
            target_bare,
            target_day,
            meta_contributed_identity=(meta_only_sym or bool(explicit_day_from_norm)),
        )
        if meta_day_ok:
            sources.append(meta_map)

    return _trading_status_is_not_traded(sources)


def _equivalent_alt_not_traded(
    mapping: Mapping[str, Any],
    alt_sources: Sequence[Mapping[str, Any]],
    body: Mapping[str, Any] | None,
    norm: Mapping[str, Any] | None,
    meta: Mapping[str, Any] | None,
    target_bare: str,
    own_day: str,
    own_event_time: Any,
) -> bool:
    """Return True when ``mapping`` lacks an explicit formal date and an equivalent-instant
    ``alt_sources`` day suppresses it via ``trading_status == 'not_traded'``."""
    if own_event_time is None or _mapping_explicit_formal_day(mapping)[0]:
        return False
    alt_day = _resolve_formal_daily_bars_day(alt_sources)
    if alt_day is None or alt_day == own_day:
        return False
    alt_evt = _formal_event_time_for_day(alt_sources, alt_day)
    return (
        alt_evt is not None
        and _equivalent_event_instant(own_event_time, alt_evt)
        and _mapping_session_date_compatible(mapping, alt_day)
        and _effective_trading_status_is_not_traded(
            body,
            norm,
            meta,
            target_bare,
            alt_day,
            equivalent_event_time=alt_evt,
        )
    )


def _body_formal_suppressed_by_not_traded(
    body_formal: _FormalRunFileRow,
    formal_body: Mapping[str, Any],
    norm: Mapping[str, Any] | None,
    meta: Mapping[str, Any],
) -> bool:
    """Return True when ``body_formal`` is suppressed by ``trading_status == 'not_traded'``
    on its own day or on an equivalent-instant composed day (matching ``effective_metadata``
    + ``DailyBarsStore.extract_rows`` precedence before falling back to standalone ``body``)."""
    body_bare = _bare(body_formal.symbol)
    if _effective_trading_status_is_not_traded(
        formal_body,
        norm,
        meta,
        body_bare,
        body_formal.day,
        primary_source=formal_body,
        equivalent_event_time=body_formal.winning_event_time,
    ):
        return True
    if (
        body_formal.winning_event_time is not None
        and not _mapping_explicit_formal_day(formal_body)[0]
    ):
        meta_sym_ok = not _mapping_for_other_symbol(meta, body_bare)
        if norm is not None:
            if _mapping_for_other_symbol(norm, body_bare):
                return False
            alt_sources: tuple[Mapping[str, Any], ...] = (norm, meta) if meta_sym_ok else (norm,)
        elif meta_sym_ok:
            alt_sources = (meta,)
        else:
            return False
        return _equivalent_alt_not_traded(
            formal_body,
            alt_sources,
            formal_body,
            norm,
            meta,
            body_bare,
            body_formal.day,
            body_formal.winning_event_time,
        )
    return False


def _formal_daily_bars_ohlcv_with_sources(
    row: Mapping[str, Any],
    body: Mapping[str, Any] | None,
    meta: Mapping[str, Any] | None,
    *,
    check_status: bool = True,
) -> tuple[list[Decimal], tuple[tuple[Decimal, ...], ...], bool, bool] | None:
    """Return ``([open, high, low, close, volume], alt_vals, body_used, meta_used)`` for a priced ``DailyBarsStore`` row."""
    tagged: list[tuple[str, Mapping[str, Any]]] = [("row", row)]
    if body is not None and body is not row:
        tagged.append(("body", body))
    if meta is not None and meta is not row and meta is not body:
        tagged.append(("meta", meta))
    if check_status and _trading_status_is_not_traded([src for _, src in tagged]):
        return None
    body_used = False
    meta_used = False
    if row.get("close") is not None:
        close_raw = row.get("close")
    elif meta is not None and meta is not row and meta.get("close") is not None:
        close_raw = meta.get("close")
        meta_used = True
    else:
        close_raw = None
    close = _dec(close_raw)
    if close is None or close <= 0:
        return None
    prices = [_dec(row.get(k)) for k in ("open", "high", "low")]
    if any(v is None for v in prices):
        return None
    vol: Decimal | None = None
    vol_key: str | None = None
    for key in ("volume", "volume_shares"):
        raw_vol: Any = None
        vol_tag: str | None = None
        for tag, src in tagged:
            val = src.get(key)
            if val not in (None, ""):
                raw_vol = val
                vol_tag = tag
                break
        cand = _dec(raw_vol)
        if cand is not None:
            vol = cand
            vol_key = key
            if vol_tag == "body":
                body_used = True
            elif vol_tag == "meta":
                meta_used = True
            break
    alt_vols: list[Decimal] = []
    if vol is None:
        vol = _official_volume_shares(row)
    elif vol_key == "volume_shares":
        lots_vol = _official_volume_shares(row)
        if lots_vol is not None and lots_vol != vol:
            alt_vols.append(lots_vol)
    if vol is None:
        return None
    alt_vals = tuple((*prices, close, av) for av in alt_vols)
    return [*prices, close, vol], alt_vals, body_used, meta_used  # type: ignore[list-item]


_EXPLICIT_DATE_KEYS = ("trade_date", "as_of_date", "date", "session_date")
_EXPLICIT_FORMAL_DATE_KEYS = ("trade_date", "as_of_date", "date")


def _first_explicit_formal_date_rank(mapping: Mapping[str, Any]) -> tuple[int, str | None] | None:
    """Return ``(rank, iso_day)`` for the highest-precedence present explicit formal date key, or ``None``."""
    for rank, key in enumerate(_EXPLICIT_FORMAL_DATE_KEYS):
        val = mapping.get(key)
        if val in (None, ""):
            continue
        return rank, validate_trade_date(val)
    return None


def _mapping_explicit_formal_day(mapping: Mapping[str, Any]) -> tuple[bool, str | None]:
    found = _first_explicit_formal_date_rank(mapping)
    return (True, found[1]) if found is not None else (False, None)


def _mapping_explicit_day(mapping: Mapping[str, Any]) -> tuple[bool, str | None]:
    for key in _EXPLICIT_DATE_KEYS:
        val = mapping.get(key)
        if val in (None, ""):
            continue
        return True, validate_trade_date(val)
    return False, None


def _mapping_has_other_explicit_day(mapping: Mapping[str, Any], target_day: str) -> bool:
    if not target_day:
        return False
    saw, resolved = _mapping_explicit_day(mapping)
    return saw and resolved != target_day


def _mapping_has_proven_other_explicit_day(mapping: Mapping[str, Any], target_day: str) -> bool:
    """Return True when ``mapping`` carries a parseable explicit date proving a day other than ``target_day``.

    Unlike ``_mapping_has_other_explicit_day``, an unparseable date token (such as ``date='N/A'``)
    returns ``False`` so invalid outer metadata stays isolated without discarding inner ``body`` +
    ``normalized_row`` evidence that already proves ``target_day`` on its own.
    """
    if not target_day:
        return False
    saw_formal, formal_day = _mapping_explicit_formal_day(mapping)
    if saw_formal and formal_day is not None:
        return formal_day != target_day
    raw_session = mapping.get("session_date")
    if raw_session not in (None, ""):
        session_day = validate_trade_date(raw_session)
        return session_day is not None and session_day != target_day
    return False


def _outer_date_blocks_inner_day(
    meta: Mapping[str, Any], partial: Mapping[str, Any], day: str, *, inner_has_symbol: bool
) -> bool:
    """Check whether the partial row must rely on the outer date for its session.

    A matching session_date corroborates the other inner source's formal day.
    It cannot establish a formal day by itself or authorize outer fallback fields.
    A dateless partial row still belongs to the explicitly dated envelope.
    """
    if not inner_has_symbol:
        return _mapping_has_other_explicit_day(meta, day)
    return (
        _mapping_has_proven_other_explicit_day(meta, day)
        and validate_trade_date(partial.get("session_date")) != day
    )


def _mapping_has_same_explicit_day(mapping: Mapping[str, Any], target_day: str) -> bool:
    if not target_day:
        return False
    saw, resolved = _mapping_explicit_day(mapping)
    return saw and resolved == target_day


def _mapping_session_date_compatible(mapping: Mapping[str, Any], target_day: str) -> bool:
    """Return True when ``mapping`` has no ``session_date`` or its ``session_date`` matches ``target_day``."""
    raw_session = mapping.get("session_date")
    return raw_session in (None, "") or validate_trade_date(raw_session) == target_day


def _mapping_for_other_day(
    mapping: Mapping[str, Any],
    target_day: str,
    *,
    equivalent_event_time: Any = None,
) -> bool:
    if not target_day:
        return False
    saw_date_key, resolved_day, _ = _resolve_envelope_day((mapping,))
    if not saw_date_key or resolved_day == target_day:
        return False
    if (
        equivalent_event_time is not None
        and not _mapping_explicit_formal_day(mapping)[0]
        and _mapping_session_date_compatible(mapping, target_day)
        and _equivalent_event_instant(mapping.get("event_time"), equivalent_event_time)
    ):
        return False
    return True


def _mapping_has_other_parsed_day(
    mapping: Mapping[str, Any],
    target_day: str,
    *,
    allow_event_time_override: bool = False,
    equivalent_event_time: Any = None,
) -> bool:
    """Return True when ``mapping`` carries a conflicting day (another parsed formal trade date
    or a non-matching/malformed ``session_date`` when no formal date matched), while allowing an
    unparseable formal date key (such as ``date='N/A'``) whose effective trade date was resolved
    by formal ``effective_metadata`` + ``DailyBarsStore`` merge/fallback rules.
    """
    if not target_day:
        return False
    bad_session = not _mapping_session_date_compatible(mapping, target_day)
    saw_explicit, explicit_day = _mapping_explicit_formal_day(mapping)
    if saw_explicit:
        if explicit_day is not None:
            return explicit_day != target_day
        return bad_session
    raw_evt = mapping.get("event_time")
    if raw_evt not in (None, ""):
        if allow_event_time_override:
            return bad_session
        evt_day = validate_trade_date(raw_evt)
        if evt_day is not None:
            if evt_day == target_day:
                return False
            if (
                equivalent_event_time is not None
                and _equivalent_event_instant(raw_evt, equivalent_event_time)
            ):
                return bad_session
            return True
        return bad_session
    return bad_session


def _mapping_matches_target(mapping: Mapping[str, Any], target_bare: str, target_day: str) -> bool:
    return not _mapping_for_other_symbol(mapping, target_bare) and not _mapping_for_other_day(mapping, target_day)


def _inner_establishes_formal_day(
    body: Mapping[str, Any] | None,
    norm: Mapping[str, Any] | None,
    target_bare: str,
    target_day: str,
) -> bool:
    """Return True when compatible ``norm``/``body`` sources already establish ``target_day`` as a formal trade date."""
    if not target_day:
        return False
    compat_sources: list[Mapping[str, Any]] = []
    compat_body: Mapping[str, Any] | None = None
    compat_norm: Mapping[str, Any] | None = None
    for is_norm, src in ((True, norm), (False, body)):
        if not isinstance(src, Mapping) or not src:
            continue
        if target_bare:
            has_sym, all_ok, conflict = _mapping_symbol_state(src, target_bare)
            if has_sym and not all_ok and not conflict:
                continue
        compat_sources.append(src)
        if is_norm:
            compat_norm = src
        else:
            compat_body = src
    other_explicit = any(_mapping_has_other_explicit_day(src, target_day) for src in compat_sources)
    for src in compat_sources:
        if _mapping_has_other_explicit_day(src, target_day):
            continue
        saw_explicit, explicit_day = _mapping_explicit_day(src)
        if saw_explicit:
            if explicit_day == target_day and _resolve_formal_daily_bars_day((src,)) == target_day:
                return True
            continue
        if not other_explicit and _resolve_formal_daily_bars_day((src,)) == target_day:
            return True
    if (
        compat_body is not None
        and compat_norm is not None
        and compat_body is not compat_norm
    ):
        merged_inner = {**compat_body, **compat_norm}
        norm_evt = _formal_event_time_for_day((compat_norm,), target_day)
        body_evt = _formal_event_time_for_day((compat_body,), target_day)
        if (
            not _mapping_has_other_parsed_day(compat_body, target_day, equivalent_event_time=norm_evt)
            and not _mapping_has_other_parsed_day(compat_norm, target_day, equivalent_event_time=body_evt)
            and _resolve_formal_daily_bars_day((merged_inner,)) == target_day
        ):
            return True
    return False


def _outer_meta_fields_day_compatible(
    body: Mapping[str, Any] | None,
    norm: Mapping[str, Any] | None,
    meta: Mapping[str, Any] | None,
    target_bare: str,
    target_day: str,
    *,
    meta_contributed_identity: bool = False,
) -> bool:
    """Return True when outer ``meta`` fallback fields (``volume``, ``close``, ``trading_status``) apply on ``target_day``."""
    if meta is None or not target_day:
        return False
    if _mapping_has_other_explicit_day(meta, target_day):
        return False
    if meta_contributed_identity or _inner_establishes_formal_day(body, norm, target_bare, target_day):
        return True
    return not _mapping_for_other_day(meta, target_day)


def _norm_has_standalone_event_day(norm: Mapping[str, Any]) -> bool:
    """True when ``norm`` alone forms a complete formal ``DailyBarsStore`` row via ``event_time``."""
    return (
        _resolve_formal_daily_bars_day((norm,)) is not None
        and _first_valid_symbol((norm,)) is not None
        and _formal_daily_bars_ohlcv_with_sources(norm, None, None) is not None
    )


def _standalone_other_event_day_norm_on_complete_body(
    body: Mapping[str, Any],
    norm: Mapping[str, Any] | None,
    target_day: str,
    *,
    meta: Mapping[str, Any] | None = None,
) -> bool:
    """True when ``body`` is already a complete formal row on ``target_day`` and ``norm`` is a
    complete standalone row whose only date is an ``event_time`` on a different calendar day."""
    if norm is None or not body or body is norm or not target_day:
        return False
    if _mapping_explicit_formal_day(norm)[0]:
        return False
    norm_day = _resolve_formal_daily_bars_day((norm, meta) if meta is not None else (norm,))
    if norm_day is None or norm_day == target_day:
        return False
    if _first_valid_symbol((norm,)) is None or _formal_daily_bars_ohlcv_with_sources(norm, None, None) is None:
        return False
    body_formal = _resolve_body_formal_identity(body)
    return body_formal is not None and body_formal.day == target_day


def _body_supplies_explicit_trade_day(
    body: Mapping[str, Any],
    norm: Mapping[str, Any] | None,
    meta: Mapping[str, Any],
    *,
    target_bare: str | None = None,
    require_symbol_compat: bool = True,
) -> str | None:
    """Return ``body``'s explicit trade date when a dateless ``normalized_row`` composes with it.

    Compatible ``body`` explicit formal trade dates take precedence over ``normalized_row``'s
    ``event_time`` fallback, matching ``effective_metadata`` + ``DailyBarsStore.extract_rows``.
    """
    if norm is None or not body or body is norm:
        return None
    body_explicit = _first_explicit_formal_date_rank(body)
    if body_explicit is None:
        return None
    body_rank, body_day = body_explicit
    if (
        body_day is None
        or _resolve_formal_daily_bars_day((body,)) != body_day
        or _mapping_for_other_day(body, body_day)
    ):
        return None
    norm_explicit = _first_explicit_formal_date_rank(norm)
    if norm_explicit is not None:
        norm_rank, norm_day = norm_explicit
        if norm_day is not None or body_rank >= norm_rank:
            return None
    body_key = _EXPLICIT_FORMAL_DATE_KEYS[body_rank]
    if norm_explicit is not None or body_key in norm:
        merged = {**body, **norm}
        if _resolve_formal_daily_bars_day((merged,)) != body_day:
            return None
    if _mapping_has_other_parsed_day(norm, body_day, allow_event_time_override=True):
        return None
    inner_has_sym = (_first_valid_symbol((norm,)) is not None) or (_first_valid_symbol((body,)) is not None)
    if _outer_date_blocks_inner_day(meta, norm, body_day, inner_has_symbol=inner_has_sym):
        return None
    if require_symbol_compat:
        bare = target_bare
        if bare is None:
            sym = _first_valid_symbol((norm,)) or _first_valid_symbol((body,)) or _first_valid_symbol((meta,))
            if sym is None:
                return None
            bare = _bare(sym)
        if _mapping_for_other_symbol(body, bare):
            return None
        norm_has_sym, norm_all_ok, norm_conflict = _mapping_symbol_state(norm, bare)
        if norm_has_sym and not norm_all_ok and not norm_conflict:
            return None
        if (
            not norm_has_sym
            and _first_valid_symbol(({**body, **norm},)) is None
            and _mapping_for_other_symbol(meta, bare)
        ):
            return None
    return body_day


def _norm_supplies_explicit_trade_day(
    body: Mapping[str, Any],
    norm: Mapping[str, Any] | None,
    meta: Mapping[str, Any],
    *,
    target_bare: str | None = None,
    require_symbol_compat: bool = True,
) -> str | None:
    """Return ``norm``'s explicit formal trade date when a dateless ``body`` composes with it."""
    if norm is None or not body or body is norm:
        return None
    norm_explicit = _first_explicit_formal_date_rank(norm)
    if norm_explicit is None:
        return None
    _, norm_day = norm_explicit
    if (
        norm_day is None
        or _resolve_formal_daily_bars_day((norm,)) != norm_day
        or _mapping_for_other_day(norm, norm_day)
    ):
        return None
    body_explicit = _first_explicit_formal_date_rank(body)
    if body_explicit is not None:
        _, body_day = body_explicit
        if body_day is not None:
            return None
        merged = {**body, **norm}
        if _resolve_formal_daily_bars_day((merged,)) != norm_day:
            return None
    if _mapping_has_other_parsed_day(body, norm_day, allow_event_time_override=True):
        return None
    inner_has_sym = (_first_valid_symbol((norm,)) is not None) or (_first_valid_symbol((body,)) is not None)
    if _outer_date_blocks_inner_day(meta, body, norm_day, inner_has_symbol=inner_has_sym):
        return None
    if require_symbol_compat:
        bare = target_bare
        if bare is None:
            sym = _first_valid_symbol((norm,)) or _first_valid_symbol((body,)) or _first_valid_symbol((meta,))
            if sym is None:
                return None
            bare = _bare(sym)
        if _mapping_for_other_symbol(body, bare):
            return None
        norm_has_sym, norm_all_ok, norm_conflict = _mapping_symbol_state(norm, bare)
        if norm_has_sym and not norm_all_ok and not norm_conflict:
            return None
        if (
            not norm_has_sym
            and _first_valid_symbol(({**body, **norm},)) is None
            and _mapping_for_other_symbol(meta, bare)
        ):
            return None
    return norm_day


def _resolve_envelope_day_for_line(
    body: Mapping[str, Any],
    norm: Mapping[str, Any] | None,
    meta: Mapping[str, Any],
    *,
    target_bare: str | None = None,
    require_symbol_compat: bool = True,
) -> tuple[bool, str | None, int | None, bool]:
    """Resolve the envelope trade day, preferring a compatible ``body``'s explicit date over outer ``event_time``."""
    body_day = _body_supplies_explicit_trade_day(
        body,
        norm,
        meta,
        target_bare=target_bare,
        require_symbol_compat=require_symbol_compat,
    )
    if body_day is not None:
        return True, body_day, None, True
    envelope_sources: tuple[Mapping[str, Any], ...] = (norm, meta) if norm is not None else (meta,)
    saw_date_key, resolved_day, date_source_idx = _resolve_envelope_day(envelope_sources)
    return saw_date_key, resolved_day, date_source_idx, False


def _mapping_market_claims(
    mapping: Mapping[str, Any],
    target_bare: str,
    *,
    include_symbol: bool = True,
) -> tuple[str, ...]:
    keys = _RUN_FILE_SYMBOL_KEYS if include_symbol else ("symbol_canonical",)
    symbols = [
        cand for key in keys
        if _same_bare_symbol((cand := mapping.get(key)), target_bare)
    ]
    markets = [mapping.get(k) for k in _RUN_FILE_MARKET_KEYS]
    return _collect_market_claims(symbols=symbols, markets=markets)


def _extract_run_file_market_evidence_state(
    sym: str, day: str, body: Mapping[str, Any], meta: Mapping[str, Any],
    *, other_day_formal: bool = False,
) -> tuple[tuple[str, ...], tuple[str, ...], datetime | None, bool, bool]:
    """Collect certified market claims, conflict-only claims, ``(available_time, malformed)``, and conflict flag.

    Inspects symbol suffixes (only when the candidate matches ``sym``'s bare code) and
    market/venue/exchange fields on ``body``, ``meta``, and ``meta['normalized_row']``;
    composes ``(normalized_row, meta)`` symbol and trade-date identity according to
    ``DailyBarsStore.extract_rows`` precedence (preferring a compatible ``body``'s explicit
    trade day ahead of outer ``event_time`` fallback), never borrows from another stock or
    another session date (including ``as_of_date``), never parses opaque ``source_id``
    strings, and never guesses coarse ``TW``.
    Any adopted market-evidence mapping constrains the row's ``available_time`` so market
    identity cannot be read before the evidence proving it is available.
    """
    target_bare = _bare(sym)
    body_day_ok = not _mapping_for_other_day(body, day)
    body_has_sym, body_all_ok, body_canon_raw_conflict = _mapping_symbol_state(body, target_bare)
    body_claims: set[str] = set()
    if body_day_ok:
        if (not body_has_sym) or body_all_ok:
            body_claims.update(_mapping_market_claims(body, target_bare, include_symbol=True))
        elif body_canon_raw_conflict and _same_bare_symbol(body.get("symbol"), target_bare):
            venue = _venue_market(body.get("symbol"))
            if venue is not None:
                body_claims.add(venue)

    raw_norm = meta.get("normalized_row")
    norm = raw_norm if isinstance(raw_norm, Mapping) else None

    saw_date_key, resolved_day, date_source_idx, used_body_day = _resolve_envelope_day_for_line(
        body, norm, meta, target_bare=target_bare
    )
    envelope_day_ok = (not saw_date_key) or (not day) or (resolved_day == day)

    if norm is not None:
        norm_has_symbol, norm_all_ok, norm_canon_raw_conflict = _mapping_symbol_state(norm, target_bare)
        norm_saw_date, norm_resolved_day, _ = _resolve_envelope_day((norm,))
    else:
        norm_has_symbol, norm_all_ok, norm_canon_raw_conflict = False, False, False
        norm_saw_date, norm_resolved_day = False, None
    meta_has_symbol, meta_all_ok, meta_canon_raw_conflict = _mapping_symbol_state(meta, target_bare)
    norm_other_symbol = norm_has_symbol and not norm_all_ok
    meta_other_symbol = meta_has_symbol and not meta_all_ok

    body_day_resolved_by_merged = False
    merged_evt = (
        _formal_event_time_for_day((norm,), day)
        if (norm is not None and not norm_other_symbol)
        else None
    )
    if merged_evt is None and not meta_other_symbol:
        merged_evt = _formal_event_time_for_day((meta,), day)
    if (
        (body is not norm)
        and (not body_day_ok)
        and bool(day)
        and (not _mapping_for_other_symbol(body, target_bare))
        and (not _mapping_has_other_parsed_day(body, day, equivalent_event_time=merged_evt))
    ):
        merged_for_day: dict[str, Any] = dict(body)
        if norm is not None and not norm_other_symbol and not _mapping_has_other_parsed_day(
            norm, day, equivalent_event_time=merged_evt
        ):
            merged_for_day.update(norm)
        merged_formal_day = _resolve_formal_daily_bars_day((merged_for_day,))
        if merged_formal_day == day:
            body_day_resolved_by_merged = True
        elif (
            merged_formal_day is None
            and (not meta_other_symbol)
            and _resolve_formal_daily_bars_day((meta,)) == day
        ):
            body_day_resolved_by_merged = True
    if body_day_resolved_by_merged and (not body_claims):
        if (not body_has_sym) or body_all_ok:
            body_claims.update(_mapping_market_claims(body, target_bare, include_symbol=True))
    body_day_resolved_by_envelope = ((body is norm) and envelope_day_ok) or body_day_resolved_by_merged
    body_identity_conflict = (
        (not body_day_ok and not body_day_resolved_by_envelope)
        or (body_day_ok and body_canon_raw_conflict)
        or (other_day_formal and (bool(body_claims) or not body_day_ok))
    )
    norm_other_day = (not used_body_day) and norm_saw_date and bool(day) and (norm_resolved_day != day)

    meta_saw_date, meta_resolved_day, _ = _resolve_envelope_day((meta,))
    meta_own_day_ok = (not meta_saw_date) or (not day) or (meta_resolved_day == day)
    meta_explicit_same_day = bool(day) and meta_saw_date and (meta_resolved_day == day) and _mapping_has_same_explicit_day(meta, day)
    if norm_other_symbol:
        meta_day_ok = meta_own_day_ok
    elif norm_other_day:
        meta_day_ok = meta_explicit_same_day
    elif used_body_day:
        meta_day_ok = envelope_day_ok and meta_own_day_ok
    else:
        meta_day_ok = envelope_day_ok and (
            norm is None
            or date_source_idx == 1
            or not _mapping_has_other_explicit_day(meta, day)
        )

    norm_canon_only_target = (
        norm is not None
        and _has_present_value(norm.get("symbol_canonical"))
        and _same_bare_symbol(norm.get("symbol_canonical"), target_bare)
        and not _has_present_value(norm.get("symbol"))
    )
    meta_raw_other = (
        _has_present_value(meta.get("symbol"))
        and not _same_bare_symbol(meta.get("symbol"), target_bare)
    )
    norm_raw_only_target = (
        norm is not None
        and _has_present_value(norm.get("symbol"))
        and _same_bare_symbol(norm.get("symbol"), target_bare)
        and not _has_present_value(norm.get("symbol_canonical"))
    )
    meta_canon_other = (
        _has_present_value(meta.get("symbol_canonical"))
        and not _same_bare_symbol(meta.get("symbol_canonical"), target_bare)
    )
    body_raw_only_target = (
        (norm is None or norm_other_symbol or norm_other_day)
        and body_day_ok
        and _has_present_value(body.get("symbol"))
        and _same_bare_symbol(body.get("symbol"), target_bare)
        and not _has_present_value(body.get("symbol_canonical"))
    )
    if norm_has_symbol and not norm_other_symbol:
        env_identity_conflict = (envelope_day_ok and (
            norm_canon_raw_conflict
            or (meta_day_ok and norm_canon_only_target and meta_raw_other)
            or (meta_day_ok and norm_raw_only_target and meta_canon_other)
        )) or (
            norm_other_day
            and meta_day_ok
            and (meta_canon_raw_conflict or (body_raw_only_target and meta_canon_other))
        )
    elif norm_has_symbol:
        env_identity_conflict = (envelope_day_ok and norm_canon_raw_conflict) or (
            meta_day_ok and (meta_canon_raw_conflict or (body_raw_only_target and meta_canon_other))
        )
    else:
        env_identity_conflict = meta_day_ok and (
            meta_canon_raw_conflict or (body_raw_only_target and meta_canon_other)
        )
    identity_conflict = body_identity_conflict or env_identity_conflict

    norm_symbol_ok = (not identity_conflict) and (
        (not norm_other_symbol) if norm_has_symbol else (not meta_other_symbol)
    )
    if norm_other_symbol or norm_other_day:
        meta_symbol_ok = (not identity_conflict) and meta_has_symbol and meta_all_ok
    else:
        meta_symbol_ok = (not identity_conflict) and (not meta_other_symbol)

    norm_ok = (norm is not None) and envelope_day_ok and norm_symbol_ok
    meta_ok = meta_day_ok and meta_symbol_ok

    norm_claims = _mapping_market_claims(norm, target_bare) if norm_ok else ()
    meta_claims = _mapping_market_claims(meta, target_bare) if meta_ok else ()
    norm_raw_claims: set[str] = set()
    if norm is not None and envelope_day_ok and (
        norm_canon_raw_conflict or (meta_day_ok and norm_raw_only_target and meta_canon_other)
    ):
        if _same_bare_symbol(norm.get("symbol"), target_bare):
            venue = _venue_market(norm.get("symbol"))
            if venue is not None:
                norm_raw_claims.add(venue)

    standalone_other_event_norm = used_body_day and _standalone_other_event_day_norm_on_complete_body(
        body, norm, day, meta=meta
    )
    if standalone_other_event_norm:
        certified = body_claims | set(meta_claims) | norm_raw_claims
        claims = tuple(sorted(certified))
        conflict_claims = tuple(sorted(set(norm_claims) - certified))
    else:
        claims = tuple(sorted(body_claims | set(meta_claims) | set(norm_claims) | norm_raw_claims))
        conflict_claims = ()

    body_proves_target_for_norm = (
        norm is not None
        and body is not norm
        and body_has_sym
        and body_all_ok
        and (body_day_ok or body_day_resolved_by_merged)
        and _same_bare_symbol(_first_valid_symbol(({**body, **norm},)), target_bare)
    )
    norm_avail_ok = (
        norm is not None
        and envelope_day_ok
        and (not identity_conflict)
        and (
            (not norm_other_symbol)
            if norm_has_symbol
            else ((not meta_other_symbol) or body_proves_target_for_norm)
        )
    )
    raw_body_avail = body.get("available_time")
    raw_meta_avail = meta.get("available_time")
    raw_norm_avail = norm.get("available_time") if norm_avail_ok else None
    meta_avail_eligible = (
        not _mapping_for_other_symbol(meta, target_bare)
        and not _mapping_has_other_explicit_day(meta, day)
        and (
            (not norm_other_symbol and not norm_other_day)
            or (meta_has_symbol and meta_all_ok and meta_day_ok)
        )
    )
    meta_supplied_norm_identity = norm_ok and meta_ok and (
        (not norm_has_symbol and _mapping_has_any_key(meta, _RUN_FILE_SYMBOL_KEYS))
        or (date_source_idx == 1)
    )
    meta_formal_row = (
        (norm is None or norm_other_symbol or norm_other_day)
        and meta_ok
        and meta_has_symbol
        and meta_saw_date
        and meta_resolved_day == day
        and _formal_daily_bars_ohlcv_with_sources(
            meta,
            body if _mapping_matches_target(body, target_bare, day) else None,
            None,
        ) is not None
    )
    meta_self_proved_same_day = (
        meta_ok
        and meta_has_symbol
        and meta_all_ok
        and meta_saw_date
        and meta_resolved_day == day
        and (not norm_other_day or meta_explicit_same_day)
    )
    avail_raws: list[Any] = []
    if _has_present_value(raw_body_avail):
        avail_raws.append(raw_body_avail)
    if norm_avail_ok and _has_present_value(raw_norm_avail):
        avail_raws.append(raw_norm_avail)
    if _has_present_value(raw_meta_avail) and (
        (not avail_raws and meta_avail_eligible)
        or meta_claims
        or meta_formal_row
        or meta_self_proved_same_day
        or meta_supplied_norm_identity
        or (norm_ok and not _has_present_value(raw_norm_avail) and norm_claims and meta_ok)
    ):
        avail_raws.append(raw_meta_avail)
    avail, avail_malformed = _resolve_avail_raws(avail_raws)
    return claims, conflict_claims, avail, avail_malformed, identity_conflict


def _extract_run_file_market_evidence(
    sym: str, day: str, body: Mapping[str, Any], meta: Mapping[str, Any],
    *, other_day_formal: bool = False,
) -> tuple[tuple[str, ...], datetime | None, bool]:
    claims, _, avail, _, identity_conflict = _extract_run_file_market_evidence_state(
        sym, day, body, meta, other_day_formal=other_day_formal
    )
    return claims, avail, identity_conflict


def _extract_run_file_markets(sym: str, day: str, body: Mapping[str, Any], meta: Mapping[str, Any]) -> tuple[str, ...]:
    return _extract_run_file_market_evidence(sym, day, body, meta)[0]


def _resolve_same_day_canonical_symbol(
    sym: str, day: str, body: Mapping[str, Any], meta: Mapping[str, Any]
) -> str | None:
    """Return a same-day effective canonical symbol for a DIFFERENT bare code than ``sym``, or ``None``.

    Follows ``DailyBarsStore.extract_rows`` symbol and trade-date precedence across
    ``(normalized_row, meta)`` (falling back to ``body['symbol_canonical']`` when the envelope
    names no symbol), and only matches when the source's resolved date agrees with ``day``
    (or carries no date key). Used before selection/report filtering and bucketing so a line
    whose raw ``body.symbol`` belongs to another stock cannot hide a canonical identity
    contradiction for ``day``.
    """
    body_bare = _bare(sym)
    raw_norm = meta.get("normalized_row")
    norm = raw_norm if isinstance(raw_norm, Mapping) else None
    saw_date_key, resolved_day, date_source_idx, used_body_day = _resolve_envelope_day_for_line(
        body, norm, meta, require_symbol_compat=False
    )
    envelope_day_ok = (not saw_date_key) or (resolved_day == day)
    if used_body_day:
        meta_day_ok = envelope_day_ok and (not _mapping_for_other_day(meta, day))
    else:
        meta_day_ok = envelope_day_ok and (
            norm is None
            or date_source_idx == 1
            or not _mapping_has_other_explicit_day(meta, day)
        )

    candidate: str | None = None
    if envelope_day_ok:
        if norm is not None:
            sym_sources: tuple[Mapping[str, Any], ...] = (norm, meta) if meta_day_ok else (norm,)
            for src in sym_sources:
                for key in ("symbol_canonical", "symbol"):
                    text = _symbol_text(src.get(key))
                    if text is not None:
                        candidate = text.upper()
                        break
                if candidate is not None:
                    break
        elif meta_day_ok:
            for key in ("symbol_canonical", "symbol"):
                text = _symbol_text(meta.get(key))
                if text is not None:
                    candidate = text.upper()
                    break

    if (candidate is None or _bare(candidate) == body_bare) and norm is not None:
        if _mapping_has_same_explicit_day(meta, day) and _resolve_envelope_day((meta,))[1] == day:
            for key in ("symbol_canonical", "symbol"):
                text = _symbol_text(meta.get(key))
                if text is not None and _bare(text) != body_bare:
                    candidate = text.upper()
                    break

    if candidate is None:
        saw_body_date, body_resolved_day, _ = _resolve_envelope_day((body,))
        if (not saw_body_date) or (body_resolved_day == day):
            text = _symbol_text(body.get("symbol_canonical"))
            if text is not None:
                candidate = text.upper()

    if candidate is None or _bare(candidate) == body_bare:
        return None
    return candidate


def _first_valid_symbol(sources: Sequence[Mapping[str, Any]]) -> str | None:
    """Return the first present symbol/canonical string across ``sources`` in ``DailyBarsStore`` order."""
    for src in sources:
        for key in ("symbol_canonical", "symbol"):
            text = _symbol_text(src.get(key))
            if text is not None:
                return text.upper()
    return None


@dataclass(frozen=True)
class _FormalRunFileRow:
    from_envelope: bool
    symbol: str
    day: str
    vals: list[Decimal]
    market_claims: tuple[str, ...]
    symbol_conflict: bool
    conflict_market_claims: tuple[str, ...] = ()
    alt_vals: tuple[tuple[Decimal, ...], ...] = ()
    from_outer_meta: bool = False
    from_merged_body: bool = False
    meta_contributed_market: bool = False
    meta_contributed_ohlcv: bool = False
    meta_contributed_identity: bool = False
    body_contributed_ohlcv: bool = False
    winning_event_time: Any = None


def _resolve_body_formal_identity(body: Mapping[str, Any]) -> _FormalRunFileRow | None:
    """Resolve complete formal ``DailyBarsStore`` identity from ``body`` alone."""
    body_day = _resolve_formal_daily_bars_day((body,))
    body_res = _formal_daily_bars_ohlcv_with_sources(body, None, None) if body_day is not None else None
    if body_res is None:
        return None
    body_vals, body_alt_vals, _, _ = body_res
    body_sym = _first_valid_symbol((body,))
    if body_day is None or body_sym is None:
        return None
    formal_bare = _bare(body_sym)
    body_has_sym, body_all_ok, body_conflict = _mapping_symbol_state(body, formal_bare)
    body_claims: set[str] = set()
    if (not body_has_sym or body_all_ok) and not body_conflict:
        body_claims.update(_mapping_market_claims(body, formal_bare))
    return _FormalRunFileRow(
        from_envelope=False,
        symbol=body_sym,
        day=body_day,
        vals=body_vals,
        market_claims=tuple(sorted(body_claims)),
        symbol_conflict=body_conflict,
        alt_vals=body_alt_vals,
        winning_event_time=_formal_event_time_for_day((body,), body_day),
    )


def _resolve_envelope_formal_identity(
    body: Mapping[str, Any], norm: Mapping[str, Any] | None, meta: Mapping[str, Any]
) -> _FormalRunFileRow | None:
    """Resolve complete formal ``DailyBarsStore`` identity from the envelope ``(normalized_row, meta)``."""
    formal_row: Mapping[str, Any] = norm if norm is not None else meta
    body_day: str | None = None
    if norm is not None:
        norm_sym = _first_valid_symbol((norm,))
        if norm_sym is not None:
            env_sym = norm_sym
            formal_bare = _bare(env_sym)
            meta_symbol_compatible = not _mapping_for_other_symbol(meta, formal_bare)
            body_day = _body_supplies_explicit_trade_day(
                body, norm, meta, target_bare=formal_bare
            )
            if body_day is not None:
                env_day = body_day
                meta_contributed_day = False
                meta_market_day_compatible = not _mapping_for_other_day(meta, env_day)
            else:
                day_sources: tuple[Mapping[str, Any], ...] = (
                    (norm, meta) if meta_symbol_compatible else (norm,)
                )
                env_day = _resolve_formal_daily_bars_day(day_sources)
                if env_day is None:
                    return None
                meta_contributed_day = meta_symbol_compatible and (_resolve_formal_daily_bars_day((norm,)) is None)
                meta_market_day_compatible = meta_contributed_day or (not _mapping_has_other_explicit_day(meta, env_day))
            meta_contributed_symbol = False
        else:
            meta_sym = _first_valid_symbol((meta,))
            if meta_sym is None:
                return None
            env_sym = meta_sym
            formal_bare = _bare(env_sym)
            meta_symbol_compatible = not _mapping_for_other_symbol(meta, formal_bare)
            body_day = _body_supplies_explicit_trade_day(
                body, norm, meta, target_bare=formal_bare
            )
            if body_day is not None:
                env_day = body_day
                meta_contributed_day = False
                meta_market_day_compatible = (
                    not _mapping_has_other_explicit_day(meta, env_day)
                    if _first_valid_symbol((body,)) is None
                    else not _mapping_for_other_day(meta, env_day)
                )
            else:
                norm_day = _resolve_formal_daily_bars_day((norm,))
                env_day = norm_day if norm_day is not None else _resolve_formal_daily_bars_day((meta,))
                if env_day is None:
                    return None
                meta_contributed_day = norm_day is None
                meta_market_day_compatible = meta_contributed_day or (not _mapping_has_other_explicit_day(meta, env_day))
            if not meta_market_day_compatible:
                return None
            meta_contributed_symbol = True
    else:
        env_sym = _first_valid_symbol((meta,))
        if env_sym is None:
            return None
        env_day = _resolve_formal_daily_bars_day((meta,))
        if env_day is None:
            return None
        formal_bare = _bare(env_sym)
        meta_symbol_compatible = True
        meta_contributed_day = False
        meta_contributed_symbol = False
        meta_market_day_compatible = True

    meta_fields_day_compatible = _outer_meta_fields_day_compatible(
        body,
        norm,
        meta,
        formal_bare,
        env_day,
        meta_contributed_identity=(
            meta_contributed_day or (meta_contributed_symbol and meta_market_day_compatible)
        ),
    )
    used_norm_day = _norm_supplies_explicit_trade_day(body, norm, meta, target_bare=formal_bare) == env_day
    winning_evt = (
        None
        if body_day is not None
        else (
            _formal_event_time_for_day(
                (norm, meta) if (meta_symbol_compatible and meta_market_day_compatible) else (norm,),
                env_day,
            )
            if norm is not None
            else _formal_event_time_for_day((meta,), env_day)
        )
    )
    if _effective_trading_status_is_not_traded(
        body,
        norm,
        meta,
        formal_bare,
        env_day,
        explicit_day_from_body=(body_day == env_day),
        explicit_day_from_norm=used_norm_day,
        primary_source=formal_row,
        equivalent_event_time=winning_evt,
    ) or (
        norm is not None
        and meta_symbol_compatible
        and not meta_contributed_day
        and _equivalent_alt_not_traded(
            formal_row, (meta,), body, norm, meta, formal_bare, env_day, winning_evt
        )
    ):
        return None
    meta_for_ohlcv = meta if (norm is not None and meta_symbol_compatible and meta_fields_day_compatible) else None
    meta_explicit_same_day = meta_contributed_day and (_mapping_explicit_formal_day(meta) == (True, env_day))
    body_allow_event_override = used_norm_day or (
        meta_explicit_same_day and _resolve_body_formal_identity(body) is None
    )
    body_eligible = (
        (body is not formal_row)
        and (not _mapping_for_other_symbol(body, formal_bare))
        and (
            not _mapping_has_other_parsed_day(
                body,
                env_day,
                allow_event_time_override=body_allow_event_override,
                equivalent_event_time=winning_evt,
            )
        )
    )
    body_for_ohlcv = body if body_eligible else None
    ohlcv_res = _formal_daily_bars_ohlcv_with_sources(formal_row, body_for_ohlcv, meta_for_ohlcv, check_status=False)
    if ohlcv_res is None:
        return None
    env_vals, env_alt_vals, body_used, meta_used = ohlcv_res
    claims: set[str] = set()
    conflict_claims: set[str] = set()
    meta_contributed_market = False
    standalone_other_event_norm = (
        body_day == env_day
    ) and _standalone_other_event_day_norm_on_complete_body(body, norm, env_day, meta=meta)
    if norm is not None:
        norm_has_sym, norm_all_ok, norm_conflict = _mapping_symbol_state(norm, formal_bare)
        meta_has_sym, meta_all_ok, meta_conflict = _mapping_symbol_state(meta, formal_bare)
        norm_canon_only = (
            _has_present_value(norm.get("symbol_canonical"))
            and _same_bare_symbol(norm.get("symbol_canonical"), formal_bare)
            and not _has_present_value(norm.get("symbol"))
        )
        meta_raw_other = (
            _has_present_value(meta.get("symbol"))
            and not _same_bare_symbol(meta.get("symbol"), formal_bare)
        )
        norm_raw_only = (
            _has_present_value(norm.get("symbol"))
            and _same_bare_symbol(norm.get("symbol"), formal_bare)
            and not _has_present_value(norm.get("symbol_canonical"))
        )
        meta_canon_other = (
            _has_present_value(meta.get("symbol_canonical"))
            and not _same_bare_symbol(meta.get("symbol_canonical"), formal_bare)
        )
        symbol_conflict = (
            norm_conflict
            or (meta_market_day_compatible and norm_canon_only and meta_raw_other)
            or (meta_market_day_compatible and norm_raw_only and meta_canon_other)
            or (not norm_has_sym and meta_market_day_compatible and meta_conflict)
        )
        if not symbol_conflict and (norm_all_ok if norm_has_sym else meta_all_ok):
            norm_claims = _mapping_market_claims(norm, formal_bare)
            if standalone_other_event_norm:
                conflict_claims.update(norm_claims)
            else:
                claims.update(norm_claims)
            if meta_symbol_compatible and meta_market_day_compatible and (not meta_has_sym or meta_all_ok):
                meta_claims = _mapping_market_claims(meta, formal_bare)
                if meta_claims:
                    claims.update(meta_claims)
                    meta_contributed_market = True
            conflict_claims.difference_update(claims)
    else:
        meta_has_sym, meta_all_ok, meta_conflict = _mapping_symbol_state(meta, formal_bare)
        symbol_conflict = meta_conflict
        if meta_has_sym and meta_all_ok and not meta_conflict:
            claims.update(_mapping_market_claims(meta, formal_bare))
    return _FormalRunFileRow(
        from_envelope=True,
        symbol=env_sym,
        day=env_day,
        vals=env_vals,
        market_claims=tuple(sorted(claims)),
        symbol_conflict=symbol_conflict,
        conflict_market_claims=tuple(sorted(conflict_claims)),
        alt_vals=env_alt_vals,
        meta_contributed_market=meta_contributed_market,
        meta_contributed_ohlcv=meta_used,
        meta_contributed_identity=(meta_contributed_symbol or meta_contributed_day),
        body_contributed_ohlcv=body_used,
        winning_event_time=winning_evt,
    )


def _resolve_meta_formal_identity(
    body: Mapping[str, Any], norm: Mapping[str, Any] | None, meta: Mapping[str, Any]
) -> _FormalRunFileRow | None:
    """Resolve an independent formal ``DailyBarsStore`` row from outer ``meta`` when ``normalized_row`` is present."""
    if norm is None:
        return None
    meta_sym = _first_valid_symbol((meta,))
    if meta_sym is None:
        return None
    meta_day = _resolve_formal_daily_bars_day((meta,))
    if meta_day is None:
        return None
    formal_bare = _bare(meta_sym)
    norm_saw_date, norm_resolved_day, _ = _resolve_envelope_day((norm,))
    if (
        norm_saw_date
        and norm_resolved_day != meta_day
        and not _mapping_has_same_explicit_day(meta, meta_day)
        and _body_supplies_explicit_trade_day(body, norm, meta, target_bare=formal_bare) != meta_day
    ):
        return None
    meta_evt = _formal_event_time_for_day((meta,), meta_day)
    if _effective_trading_status_is_not_traded(
        body, norm, meta, formal_bare, meta_day, primary_source=meta, equivalent_event_time=meta_evt
    ):
        return None
    body_for_ohlcv = (
        body
        if (
            body is not meta
            and body is not norm
            and not _mapping_for_other_symbol(body, formal_bare)
            and not _mapping_for_other_day(body, meta_day, equivalent_event_time=meta_evt)
        )
        else None
    )
    ohlcv_res = _formal_daily_bars_ohlcv_with_sources(meta, body_for_ohlcv, None, check_status=False)
    if ohlcv_res is None:
        return None
    meta_vals, meta_alt_vals, body_used, _ = ohlcv_res
    meta_has_sym, meta_all_ok, meta_conflict = _mapping_symbol_state(meta, formal_bare)
    claims: set[str] = set()
    if meta_has_sym and meta_all_ok and not meta_conflict:
        claims.update(_mapping_market_claims(meta, formal_bare))
    return _FormalRunFileRow(
        from_envelope=True,
        from_outer_meta=True,
        symbol=meta_sym,
        day=meta_day,
        vals=meta_vals,
        market_claims=tuple(sorted(claims)),
        symbol_conflict=meta_conflict,
        alt_vals=meta_alt_vals,
        meta_contributed_market=bool(claims),
        meta_contributed_ohlcv=True,
        meta_contributed_identity=True,
        body_contributed_ohlcv=body_used,
        winning_event_time=meta_evt,
    )


def _resolve_merged_formal_identity(
    body: Mapping[str, Any], norm: Mapping[str, Any] | None, meta: Mapping[str, Any]
) -> _FormalRunFileRow | None:
    """Resolve complete formal ``DailyBarsStore`` identity from ``daily_bars_completion.effective_metadata`` merge.

    Composes ``{**body, **(norm or {})}`` (never modifying inputs and never borrowing across stocks or
    trade dates) while collecting market claims independently from each source so key overrides cannot
    mask a cross-market contradiction.
    """
    if not body or body is norm:
        return None
    merged: dict[str, Any] = dict(body)
    if norm is not None:
        merged.update(norm)

    merged_sym = _first_valid_symbol((merged,))
    if merged_sym is not None:
        env_sym = merged_sym
        formal_bare = _bare(env_sym)
        meta_symbol_compatible = not _mapping_for_other_symbol(meta, formal_bare)
        meta_contributed_symbol = False
    else:
        meta_sym = _first_valid_symbol((meta,))
        if meta_sym is None:
            return None
        env_sym = meta_sym
        formal_bare = _bare(env_sym)
        meta_symbol_compatible = not _mapping_for_other_symbol(meta, formal_bare)
        meta_contributed_symbol = True

    if _mapping_for_other_symbol(body, formal_bare):
        return None
    if norm is not None:
        norm_has_sym, norm_all_ok, norm_conflict = _mapping_symbol_state(norm, formal_bare)
        if norm_has_sym and not norm_all_ok and not norm_conflict:
            return None
        if not norm_has_sym and meta_contributed_symbol and not meta_symbol_compatible:
            return None
    else:
        norm_has_sym, norm_all_ok, norm_conflict = False, False, False

    body_day_cand = _body_supplies_explicit_trade_day(body, norm, meta, target_bare=formal_bare)
    merged_day = _resolve_formal_daily_bars_day((merged,))
    if merged_day is not None:
        env_day = merged_day
        meta_contributed_day = False
    else:
        if not meta_symbol_compatible:
            return None
        meta_day = _resolve_formal_daily_bars_day((meta,))
        if meta_day is None:
            return None
        env_day = meta_day
        meta_contributed_day = True

    if meta_contributed_day:
        winning_evt = _formal_event_time_for_day((meta,), env_day)
    else:
        winning_evt = _formal_event_time_for_day((norm,), env_day) if norm is not None else None
        if winning_evt is None:
            winning_evt = _formal_event_time_for_day((body,), env_day)
        if (
            winning_evt is None
            and meta_symbol_compatible
            and not _mapping_has_other_explicit_day(meta, env_day)
            and _mapping_session_date_compatible(meta, env_day)
        ):
            winning_evt = _formal_event_time_for_day((meta,), env_day)
    used_body_day = body_day_cand == env_day
    used_norm_day = (
        _norm_supplies_explicit_trade_day(body, norm, meta, target_bare=formal_bare) == env_day
    )
    meta_explicit_same_day = meta_contributed_day and (_mapping_explicit_formal_day(meta) == (True, env_day))
    body_allow_event_override = used_norm_day or (
        meta_explicit_same_day and _resolve_body_formal_identity(body) is None
    )
    norm_allow_event_override = used_body_day or (
        meta_explicit_same_day and norm is not None and not _norm_has_standalone_event_day(norm)
    )
    if _mapping_has_other_parsed_day(
        body, env_day, allow_event_time_override=body_allow_event_override, equivalent_event_time=winning_evt
    ):
        return None
    if norm is not None and _mapping_has_other_parsed_day(
        norm, env_day, allow_event_time_override=norm_allow_event_override, equivalent_event_time=winning_evt
    ):
        return None
    norm_has_formal_day = norm is not None and _resolve_formal_daily_bars_day((norm,)) is not None
    if norm is not None and not norm_has_formal_day:
        if not meta_contributed_day:
            if _outer_date_blocks_inner_day(meta, norm, env_day, inner_has_symbol=merged_sym is not None):
                return None
        elif _mapping_for_other_day(meta, env_day, equivalent_event_time=winning_evt):
            return None

    meta_fields_day_compatible = _outer_meta_fields_day_compatible(
        body,
        norm,
        meta,
        formal_bare,
        env_day,
        meta_contributed_identity=(meta_contributed_day or meta_contributed_symbol),
    )
    meta_market_day_compatible = meta_contributed_day or (
        (not _mapping_has_other_explicit_day(meta, env_day))
        if (meta_contributed_symbol or (norm is not None and norm_has_formal_day and not used_body_day))
        else (not _mapping_for_other_day(meta, env_day, equivalent_event_time=winning_evt))
    )
    if meta_contributed_symbol and not meta_fields_day_compatible:
        return None

    if _effective_trading_status_is_not_traded(
        body,
        norm,
        meta,
        formal_bare,
        env_day,
        explicit_day_from_body=used_body_day,
        explicit_day_from_norm=used_norm_day,
        equivalent_event_time=winning_evt,
    ) or (
        meta_symbol_compatible
        and not meta_contributed_day
        and _equivalent_alt_not_traded(
            merged, (meta,), body, norm, meta, formal_bare, env_day, winning_evt
        )
    ):
        return None
    meta_for_ohlcv = meta if (meta_symbol_compatible and meta_fields_day_compatible) else None
    ohlcv_res = _formal_daily_bars_ohlcv_with_sources(merged, body, meta_for_ohlcv, check_status=False)
    if ohlcv_res is None:
        return None
    env_vals, env_alt_vals, _, meta_used = ohlcv_res

    body_has_sym, body_all_ok, body_conflict = _mapping_symbol_state(body, formal_bare)
    meta_has_sym, meta_all_ok, meta_conflict = _mapping_symbol_state(meta, formal_bare)
    norm_canon_only = (
        norm is not None
        and _has_present_value(norm.get("symbol_canonical"))
        and _same_bare_symbol(norm.get("symbol_canonical"), formal_bare)
        and not _has_present_value(norm.get("symbol"))
    )
    meta_raw_other = (
        _has_present_value(meta.get("symbol"))
        and not _same_bare_symbol(meta.get("symbol"), formal_bare)
    )
    norm_raw_only = (
        norm is not None
        and _has_present_value(norm.get("symbol"))
        and _same_bare_symbol(norm.get("symbol"), formal_bare)
        and not _has_present_value(norm.get("symbol_canonical"))
    )
    body_raw_only = (
        not norm_has_sym
        and _has_present_value(body.get("symbol"))
        and _same_bare_symbol(body.get("symbol"), formal_bare)
        and not _has_present_value(body.get("symbol_canonical"))
    )
    meta_canon_other = (
        _has_present_value(meta.get("symbol_canonical"))
        and not _same_bare_symbol(meta.get("symbol_canonical"), formal_bare)
    )
    symbol_conflict = (
        norm_conflict
        or body_conflict
        or (meta_market_day_compatible and norm_canon_only and meta_raw_other)
        or (meta_market_day_compatible and (norm_raw_only or body_raw_only) and meta_canon_other)
        or (not norm_has_sym and not body_has_sym and meta_market_day_compatible and meta_conflict)
    )

    claims: set[str] = set()
    conflict_claims: set[str] = set()
    meta_contributed_market = False
    standalone_other_event_norm = used_body_day and _standalone_other_event_day_norm_on_complete_body(
        body, norm, env_day, meta=meta
    )
    if not symbol_conflict:
        norm_market_eligible = norm is not None and (
            norm_all_ok if norm_has_sym else meta_symbol_compatible
        )
        norm_claims = _mapping_market_claims(norm, formal_bare) if norm_market_eligible else ()
        if standalone_other_event_norm:
            conflict_claims.update(norm_claims)
        else:
            claims.update(norm_claims)
        merged_claims = _mapping_market_claims(
            merged if norm_market_eligible else body, formal_bare
        )
        if not body_has_sym or body_all_ok:
            body_claims = _mapping_market_claims(body, formal_bare)
            if _mapping_has_other_parsed_day(
                body, env_day, allow_event_time_override=False, equivalent_event_time=winning_evt
            ):
                if norm_claims or merged_claims:
                    claims.update(body_claims)
                    claims.update(merged_claims)
            else:
                claims.update(body_claims)
        if meta_symbol_compatible and meta_market_day_compatible and (not meta_has_sym or meta_all_ok):
            meta_claims = _mapping_market_claims(meta, formal_bare)
            if meta_claims:
                claims.update(meta_claims)
                meta_contributed_market = True
        conflict_claims.difference_update(claims)

    return _FormalRunFileRow(
        from_envelope=True,
        from_merged_body=True,
        symbol=env_sym,
        day=env_day,
        vals=env_vals,
        market_claims=tuple(sorted(claims)),
        symbol_conflict=symbol_conflict,
        conflict_market_claims=tuple(sorted(conflict_claims)),
        alt_vals=env_alt_vals,
        meta_contributed_market=meta_contributed_market,
        meta_contributed_ohlcv=meta_used,
        meta_contributed_identity=(meta_contributed_symbol or meta_contributed_day),
        body_contributed_ohlcv=True,
        winning_event_time=winning_evt,
    )


def _resolve_meta_formal_details_state(
    formal: _FormalRunFileRow,
    day: str,
    body: Mapping[str, Any],
    meta: Mapping[str, Any],
) -> tuple[tuple[str, ...], tuple[str, ...], datetime | None, bool, bool]:
    """Return ``(market_claims, conflict_claims, available_at, avail_malformed, identity_conflict)`` for an outer ``meta`` formal row."""
    formal_bare = _bare(formal.symbol)
    avail_raws: list[Any] = []
    if _has_present_value(meta.get("available_time")):
        avail_raws.append(meta.get("available_time"))
    if body is not meta and _has_present_value(body.get("available_time")):
        body_matches = not _mapping_for_other_symbol(body, formal_bare) and not _mapping_for_other_day(
            body, day, equivalent_event_time=formal.winning_event_time
        )
        if body_matches or formal.body_contributed_ohlcv:
            avail_raws.append(body.get("available_time"))
    avail, avail_malformed = _resolve_avail_raws(avail_raws)
    return formal.market_claims, (), avail, avail_malformed, formal.symbol_conflict


def _resolve_same_day_formal_row_details_state(
    formal: _FormalRunFileRow,
    day: str,
    body: Mapping[str, Any],
    norm: Mapping[str, Any] | None,
    meta: Mapping[str, Any],
    *,
    other_day_formal: bool = False,
) -> tuple[tuple[str, ...], tuple[str, ...], datetime | None, bool, bool]:
    """Return ``(market_claims, conflict_claims, available_at, avail_malformed, identity_conflict)`` for a same-day formal row."""
    if formal.from_outer_meta:
        return _resolve_meta_formal_details_state(formal, day, body, meta)
    if not formal.from_envelope:
        claims, conflict_claims, avail, avail_malformed, env_conflict = _extract_run_file_market_evidence_state(
            formal.symbol, day, body, meta, other_day_formal=other_day_formal
        )
        id_conflict = formal.symbol_conflict or env_conflict
        if id_conflict and not other_day_formal and not _valid_symbol_value(body.get("symbol")):
            claims = ()
            conflict_claims = ()
        return claims, conflict_claims, avail, avail_malformed, id_conflict

    formal_bare = _bare(formal.symbol)
    body_other_sym = (body is not norm) and _mapping_for_other_symbol(body, formal_bare)
    id_conflict = formal.symbol_conflict or body_other_sym
    used_norm_day = _norm_supplies_explicit_trade_day(body, norm, meta, target_bare=formal_bare) == day
    meta_explicit_same_day = formal.meta_contributed_identity and (_mapping_explicit_formal_day(meta) == (True, day))
    body_allow_event_override = used_norm_day or (
        meta_explicit_same_day and _resolve_body_formal_identity(body) is None
    )
    body_target_ok = (
        (body is not norm)
        and (not _mapping_for_other_symbol(body, formal_bare))
        and (
            not _mapping_has_other_parsed_day(
                body,
                day,
                allow_event_time_override=body_allow_event_override,
                equivalent_event_time=formal.winning_event_time,
            )
            if formal.from_merged_body
            else (
                not _mapping_has_other_explicit_day(body, day)
                if used_norm_day
                else not _mapping_for_other_day(body, day, equivalent_event_time=formal.winning_event_time)
            )
        )
    )
    claims_set = set(formal.market_claims)
    if (not id_conflict) and body_target_ok:
        body_claims = _mapping_market_claims(body, formal_bare, include_symbol=True)
        if (used_norm_day or formal.from_merged_body) and _mapping_has_other_parsed_day(
            body, day, allow_event_time_override=False, equivalent_event_time=formal.winning_event_time
        ):
            if claims_set:
                claims_set.update(body_claims)
        else:
            claims_set.update(body_claims)
    claims = tuple(sorted(claims_set))
    conflict_claims = () if id_conflict else tuple(sorted(set(formal.conflict_market_claims) - claims_set))

    avail_raws: list[Any] = []
    if formal.from_merged_body:
        if norm is not None and _has_present_value(norm.get("available_time")):
            avail_raws.append(norm.get("available_time"))
        if body_target_ok and _has_present_value(body.get("available_time")):
            avail_raws.append(body.get("available_time"))
    else:
        formal_row: Mapping[str, Any] = norm if norm is not None else meta
        if _has_present_value(formal_row.get("available_time")):
            avail_raws.append(formal_row.get("available_time"))
        if (body is not norm) and _has_present_value(body.get("available_time")):
            if body_target_ok or formal.body_contributed_ohlcv:
                avail_raws.append(body.get("available_time"))
    if (norm is not None or formal.from_merged_body) and _has_present_value(meta.get("available_time")):
        meta_same_target = not _mapping_for_other_symbol(meta, formal_bare)
        meta_contributed = (
            formal.meta_contributed_market
            or formal.meta_contributed_ohlcv
            or formal.meta_contributed_identity
            or (not avail_raws and not _mapping_has_other_explicit_day(meta, day))
            or (not _mapping_for_other_day(meta, day, equivalent_event_time=formal.winning_event_time))
        )
        if meta_same_target and meta_contributed:
            avail_raws.append(meta.get("available_time"))

    avail, avail_malformed = _resolve_avail_raws(avail_raws)
    return claims, conflict_claims, avail, avail_malformed, id_conflict


def _resolve_same_day_formal_row_details(
    formal: _FormalRunFileRow,
    day: str,
    body: Mapping[str, Any],
    norm: Mapping[str, Any] | None,
    meta: Mapping[str, Any],
    *,
    other_day_formal: bool = False,
) -> tuple[tuple[str, ...], datetime | None, bool]:
    """Return ``(market_claims, available_at, identity_conflict)`` for a same-day formal row."""
    claims, _, avail, _, id_conflict = _resolve_same_day_formal_row_details_state(
        formal, day, body, norm, meta, other_day_formal=other_day_formal
    )
    return claims, avail, id_conflict


def _conflict_identity_symbol(
    formal_row: _FormalRunFileRow,
    formal_body: Mapping[str, Any],
    norm_map: Mapping[str, Any] | None,
    meta_map: Mapping[str, Any],
    key: str,
) -> str | None:
    """Return a conflicting ``key`` symbol inside a formal row's own identity sources, else ``None``."""
    formal_bare = _bare(formal_row.symbol)
    if formal_row.from_outer_meta:
        sources: tuple[Mapping[str, Any], ...] = (meta_map,)
    elif formal_row.from_merged_body:
        meta_usable = not _mapping_has_other_explicit_day(meta_map, formal_row.day)
        sources = tuple(
            src
            for src in (norm_map, formal_body or None, meta_map if meta_usable else None)
            if src is not None
        )
    elif formal_row.from_envelope:
        meta_usable = norm_map is None or not _mapping_has_other_explicit_day(meta_map, formal_row.day)
        sources = tuple(
            src for src in (norm_map, meta_map if meta_usable else None) if src is not None
        )
    else:
        sources = (formal_body,)
    for src in sources:
        text = _symbol_text(src.get(key))
        if text is not None and _bare(text) != formal_bare:
            return text.upper()
    return None


def _raw_conflict_symbol(
    formal_row: _FormalRunFileRow,
    formal_body: Mapping[str, Any],
    norm_map: Mapping[str, Any] | None,
    meta_map: Mapping[str, Any],
) -> str | None:
    """Return a conflicting raw ``symbol`` inside a formal row's own identity sources, else ``None``."""
    return _conflict_identity_symbol(formal_row, formal_body, norm_map, meta_map, "symbol")


def _canonical_conflict_symbol(
    formal_row: _FormalRunFileRow,
    formal_body: Mapping[str, Any],
    norm_map: Mapping[str, Any] | None,
    meta_map: Mapping[str, Any],
) -> str | None:
    """Return a conflicting ``symbol_canonical`` inside a formal row's own identity sources, else ``None``."""
    return _conflict_identity_symbol(formal_row, formal_body, norm_map, meta_map, "symbol_canonical")


def _bare(symbol: str) -> str:
    """Lookup key of a symbol: ``2330`` and ``2330.TW`` are the same instrument (gap G4)."""
    from .security_listing import bare_symbol

    return bare_symbol(str(symbol).upper()).upper()


@dataclass(frozen=True)
class OfficialRow:
    symbol: str
    date: str
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    available_at: datetime | None
    ref: Mapping[str, Any]
    market: str | None = None
    components: tuple["VolumeComponent", ...] = ()
    market_claims: tuple[str, ...] = ()
    identity_conflict: bool = False
    conflict_market_claims: tuple[str, ...] = ()

    def ohlcv(self) -> tuple[Decimal, ...]:
        return (self.open, self.high, self.low, self.close, self.volume)


def _row_markets(row: OfficialRow) -> frozenset[str]:
    return frozenset(_collect_market_claims(
        symbols=(row.symbol,),
        markets=(row.market, *row.market_claims),
    ))


def _row_conflict_markets(row: OfficialRow) -> frozenset[str]:
    return frozenset(_collect_market_claims(
        symbols=(row.symbol,),
        markets=(row.market, *row.market_claims, *row.conflict_market_claims),
    ))


# Why a run file line did not become an official row, most severe first. Fixed set: the diagnostics hold
# counts only, never line content.
SKIP_PARSE_FAILED = "parse_failed"
SKIP_MISSING_FIELD = "missing_required_field"
SKIP_NO_TRADE = "no_trade_quote"
SKIP_PROVISIONAL = "provisional_non_official"
SKIP_CATEGORIES = (
    SKIP_PARSE_FAILED,
    SKIP_MISSING_FIELD,
    SKIP_NO_TRADE,
    SKIP_PROVISIONAL,
)


@dataclass(frozen=True)
class ClosingReportRow:
    """One provisional collector close-capture row (never official truth)."""
    symbol: str
    date: str
    volume: Decimal
    market: str | None
    available_at: datetime | None
    ref: Mapping[str, Any]
    market_claims: tuple[str, ...] = ()
    identity_conflict: bool = False
    provisional: bool = True
    official: bool = False
    captured_at: datetime | None = None
    bundle_run_id: str | None = None


def _parse_closing_report_line(
    rec: Any, line: str, rel_path: str, line_number: int
) -> ClosingReportRow | None:
    """Parse one provisional collector close-capture ``tw_price_daily`` line, or ``None`` if not one."""
    if not isinstance(rec, Mapping):
        return None
    meta = rec.get("metadata")
    if not isinstance(meta, Mapping) or not _is_provisional(meta):
        return None
    lineage = collector_close_lineage(meta)
    if lineage is None:
        return None
    sid = lineage["collector_source_id"]
    endpoint_host = (urlparse(lineage["exchange_endpoint"]).hostname or "").lower()
    source_market = _COLLECTOR_SOURCE_MARKET.get(sid)
    host_market = _COLLECTOR_HOST_MARKET.get(endpoint_host)
    if not source_market or source_market != host_market:
        return None
    lineage_day = validate_trade_date(lineage["trade_date"])
    if lineage_day is None or lineage_day != lineage["trade_date"]:
        return None
    cc = meta.get("collector_close")
    bundle_run_id = cc.get("bundle_run_id") if isinstance(cc, Mapping) else None
    if not is_close_capture_bundle_run_id(bundle_run_id, lineage_day):
        return None

    norm = meta.get("normalized_row") if isinstance(meta.get("normalized_row"), Mapping) else None
    raw_body = meta.get("body")
    body_map: Mapping[str, Any] | None = None
    if isinstance(raw_body, Mapping):
        body_map = raw_body
    elif isinstance(raw_body, str) and raw_body.strip():
        try:
            parsed_body = json.loads(raw_body)
            if isinstance(parsed_body, Mapping):
                body_map = parsed_body
        except ValueError:
            body_map = None
    sources = [m for m in (norm, body_map, meta) if isinstance(m, Mapping)]
    if not sources:
        return None

    # Validate explicit dates never contradict the lineage trade date.
    for src in sources:
        for key in ("trade_date", "as_of_date", "date", "session_date"):
            val = src.get(key)
            if not _has_present_value(val):
                continue
            parsed_day = validate_trade_date(val)
            if parsed_day != lineage_day:
                return None

    sym_texts: list[str] = []
    for src in sources:
        for key in ("symbol_canonical", "symbol"):
            text = _symbol_text(src.get(key))
            if text is not None:
                sym_texts.append(text)
    if not sym_texts:
        return None
    bare_syms = {_bare(t) for t in sym_texts}
    primary_bare = _bare(sym_texts[0])
    identity_conflict = len(bare_syms) > 1

    vol_values: set[Decimal] = set()
    vol_conflict = False
    for src in sources:
        for key in ("volume_shares", "volume"):
            if _has_present_value(src.get(key)):
                cand = _dec(src.get(key))
                if cand is None or cand < 0:
                    vol_conflict = True
                else:
                    vol_values.add(cand)
        if _has_present_value(src.get("volume_lots")):
            cand_lots = _dec(src.get("volume_lots"))
            if cand_lots is None or cand_lots < 0:
                vol_conflict = True
            else:
                vol_values.add(cand_lots * SHARES_PER_LOT)
    if not vol_values and not vol_conflict:
        return None
    if vol_conflict or len(vol_values) > 1:
        identity_conflict = True
        volume = Decimal(-1) if not vol_values else min(vol_values)
    else:
        volume = next(iter(vol_values))

    market_inputs: list[Any] = [source_market]
    for src in sources:
        for key in _RUN_FILE_MARKET_KEYS:
            val = src.get(key)
            if not _has_present_value(val):
                continue
            if isinstance(val, str) and val.strip().upper() == "TW":
                continue
            norm_mkt = _normalize_market(val)
            if norm_mkt is None:
                identity_conflict = True
            else:
                market_inputs.append(norm_mkt)
    claims = _collect_market_claims(symbols=sym_texts, markets=market_inputs)
    if len(claims) != 1 or claims[0] != source_market:
        identity_conflict = True
    market = claims[0] if (len(claims) == 1 and not identity_conflict) else None

    prov = rec.get("provenance") if isinstance(rec.get("provenance"), Mapping) else None
    capture_sources = [m for m in (norm, body_map, meta, prov) if isinstance(m, Mapping)]
    parsed_caps: list[datetime] = []
    capture_malformed = False
    for src in capture_sources:
        val = src.get(COLLECTOR_CAPTURE_TIME_FIELD)
        if not _has_present_value(val):
            continue
        parsed_cap = _parse_aware_event_instant(val)
        if parsed_cap is None:
            capture_malformed = True
        else:
            parsed_caps.append(parsed_cap)
    if not capture_malformed and len(set(parsed_caps)) > 1:
        capture_malformed = True
    captured_at: datetime | None = None
    if not capture_malformed and parsed_caps:
        captured_at = parsed_caps[0]
        if captured_at.astimezone(TAIPEI).date().isoformat() != lineage_day:
            # Ignore captures taken outside the session date in Asia/Taipei (e.g. later backfill-D).
            return None

    avail_raws: list[Any] = []
    for src in sources:
        val = src.get("available_time")
        if _has_present_value(val):
            avail_raws.append(val)
    avail, avail_malformed = _resolve_avail_raws(avail_raws)
    if capture_malformed or captured_at is None or avail_malformed:
        available_at = None
        if capture_malformed:
            captured_at = None
    else:
        available_at = captured_at if avail is None else max(avail, captured_at)

    ref = {
        "path": rel_path,
        "line": line_number,
        "line_sha256": _sha256(line),
        "source_id": rec.get("source_id"),
        "collector_source_id": sid,
        "exchange_endpoint": lineage["exchange_endpoint"],
        "bundle_sha256": lineage["bundle_sha256"],
        "bundle_run_id": bundle_run_id,
    }
    return ClosingReportRow(
        symbol=primary_bare,
        date=lineage_day,
        volume=volume,
        market=market,
        available_at=available_at,
        ref=ref,
        market_claims=claims,
        identity_conflict=identity_conflict,
        provisional=True,
        official=False,
        captured_at=captured_at,
        bundle_run_id=bundle_run_id,
    )


def _closing_report_paths(base: Path, selection: _OfficialSelection | None) -> list[Path]:
    """Bounded discovery of run files that may hold closing-report rows for ``selection``."""
    if not base.is_dir():
        return []
    if selection is None:
        return _run_file_paths(base)
    found: set[Path] = set()
    for entry in sorted(base.iterdir()):
        if entry.is_file() and (entry.name.endswith(".jsonl") or entry.name.endswith(".jsonl.gz")):
            found.add(entry)
    for day in sorted(selection.days):
        for name in (f"date={day}", day):
            part = base / name
            if part.is_dir():
                found.update(_run_file_paths(part))
    return sorted(found)


def _is_provisional(meta: Mapping[str, Any]) -> bool:
    """True when metadata marks the record as provisional collector close rather than official truth."""
    cc = meta.get("collector_close")
    return isinstance(cc, Mapping) and (cc.get("provisional") is True or cc.get("official") is False)


def _skip_category(body: Mapping[str, Any]) -> str:
    """Category of a readable body whose OHLCV is incomplete."""
    values = [body.get(k) for k in (*PRICE_FIELDS, "volume", "volume_shares", "volume_lots")]
    if any(v is not None and _dec(v) is None for v in values):
        return SKIP_PARSE_FAILED
    vol = _official_volume_shares(body)
    if vol is None:
        vol = _dec(body.get("volume_shares"))
    if all(k in body and body[k] is None for k in PRICE_FIELDS) and (vol is None or vol == 0):
        return SKIP_NO_TRADE
    return SKIP_MISSING_FIELD


def _skipped_identity(rec: Any, body: Any = None) -> tuple[str, str] | None:
    """(bare symbol, date) of a skipped line, only to attribute the skip count.

    Never reads prices or volumes, never admits rows, and never adds to ``dates_present``.
    """
    if not isinstance(rec, Mapping):
        return None
    meta = rec.get("metadata") if isinstance(rec.get("metadata"), Mapping) else None
    norm = meta.get("normalized_row") if meta and isinstance(meta.get("normalized_row"), Mapping) else None
    cc = meta.get("collector_close") if meta and isinstance(meta.get("collector_close"), Mapping) else None
    candidates = [m for m in (body, norm, meta, rec) if isinstance(m, Mapping)]
    sym: str | None = None
    for src in candidates:
        for key in ("symbol", "symbol_canonical"):
            val = src.get(key)
            if isinstance(val, str) and val.strip():
                sym = val.strip()
                break
        if sym is not None:
            break
    if sym is None:
        return None
    date_candidates = candidates + ([cc] if cc is not None else [])
    for src in date_candidates:
        for key in ("date", "trade_date", "as_of_date", "event_time"):
            val = src.get(key)
            if isinstance(val, str):
                iso_day = validate_trade_date(val)
                if iso_day is not None:
                    return _bare(sym), iso_day
    return None


def _jsonl_lines(path: Path) -> Iterable[tuple[int, str]]:
    """Stream lines from ``.jsonl`` or ``.jsonl.gz``, excluding the newline from the provenance hash."""
    opener = gzip.open(path, "rt", encoding="utf-8") if path.suffix == ".gz" else path.open(encoding="utf-8")
    with opener as handle:
        for number, line in enumerate(handle, 1):
            yield number, line.removesuffix("\n")


def _run_file_paths(base: Path) -> list[Path]:
    """Discover official run files in both supported partition formats (``.jsonl`` and ``.jsonl.gz``)."""
    return sorted(
        p for p in base.rglob("*.jsonl*")
        if p.is_file() and (p.name.endswith(".jsonl") or p.name.endswith(".jsonl.gz"))
    )


@dataclass(frozen=True)
class _OfficialSelection:
    days: frozenset[str]
    symbols: frozenset[str]

    def includes(self, symbol: str, day: str) -> bool:
        return day in self.days and _bare(symbol) in self.symbols


class _ReportWindow:
    """First N intended sessions, even when write partitions arrive out of trade-date order."""

    def __init__(self, stored_days: Sequence[str], symbols: Iterable[str], limit: int) -> None:
        self.symbols = frozenset(_bare(s) for s in symbols)
        self.first = min(stored_days, default=None)
        self.limit = limit
        self.available = set(stored_days)
        # For run files the upper bound can only move earlier. A negative limit
        # retains the existing Python slice semantics (all but the last K days).
        initial = sorted(self.available)[:limit] if limit >= 0 else self.available
        self.rows: dict[str, list[OfficialRow]] = {day: [] for day in initial}
        self.skips: dict[str, dict[str, str]] = {}

    def eligible(self, day: str) -> bool:
        # With no minute data, only an explicit universe starts an official calendar.
        return day >= self.first if self.first is not None else bool(self.symbols)

    def _within_limit(self, day: str) -> bool:
        return self.limit < 0 or len(self.rows) < self.limit or (self.limit > 0 and day <= max(self.rows))

    def observe(self, day: str) -> None:
        if day in self.available or not self.eligible(day):
            return
        self.available.add(day)
        if self._within_limit(day):
            self.rows[day] = []
            if self.limit > 0 and len(self.rows) > self.limit:
                last = max(self.rows)
                del self.rows[last]
                self.skips.pop(last, None)

    def skip(self, symbol: str, day: str, category: str) -> None:
        # A provisional or malformed line may precede the line establishing its date.
        # Track only the strongest cause, without admitting the date to the calendar.
        if symbol in self.symbols and self.eligible(day) and self._within_limit(day):
            causes = self.skips.setdefault(day, {})
            if symbol not in causes or SKIP_CATEGORIES.index(category) < SKIP_CATEGORIES.index(causes[symbol]):
                causes[symbol] = category

    def window(self) -> list[str]:
        return sorted(self.available)[:self.limit]


def _symbol_case_intervals(bare_symbols: Iterable[str]) -> list[tuple[str, str]]:
    """Sorted, merged UTF-8 string bounds covering all case variants of ``bare_symbols`` and venue suffixes."""
    raw: list[tuple[str, str]] = []
    for sym in bare_symbols:
        text = str(sym).strip()
        if not text:
            continue
        first_cased = next((i for i, ch in enumerate(text) if ch.upper() != ch.lower()), None)
        if first_cased is None:
            raw.append((text, f"{text}.twse"))
        else:
            prefix = text[:first_cased]
            ch = text[first_cased]
            rest = text[first_cased + 1:]
            rest_lo = "".join(min(c.upper(), c.lower()) for c in rest)
            rest_hi = "".join(max(c.upper(), c.lower()) for c in rest)
            for head_ch in sorted({ch.upper(), ch.lower()}):
                raw.append((f"{prefix}{head_ch}{rest_lo}", f"{prefix}{head_ch}{rest_hi}.twse"))
    if not raw:
        return []
    raw.sort()
    merged: list[tuple[str, str]] = [raw[0]]
    for lo, hi in raw[1:]:
        prev_lo, prev_hi = merged[-1]
        if lo <= prev_hi:
            merged[-1] = (prev_lo, max(prev_hi, hi))
        else:
            merged.append((lo, hi))
    return merged


def _range_overlaps(intervals: Sequence[tuple[str, str]], ends: Sequence[str], rmin: str, rmax: str) -> bool:
    idx = bisect_left(ends, rmin)
    return idx < len(intervals) and intervals[idx][0] <= rmax


def _discover_daily_bars_case_variants(
    store: Any,
    dates: Sequence[str],
    manifests: Mapping[str, Mapping[str, Any]],
    target_bare: frozenset[str],
    canonical_forms: set[str],
) -> set[str]:
    """Discover actually-stored non-canonical-case spellings for ``target_bare`` without scanning the market."""
    from .daily_bars_store import STATUS_ONLY_KIND, DailyBarsCorrupt, _require_pyarrow

    intervals = _symbol_case_intervals(target_bare)
    if not intervals or not dates:
        return set()
    ends = [hi for _, hi in intervals]
    _, pq = _require_pyarrow()
    meta_cache = getattr(store, "_meta_cache", None)
    manifest_cache = getattr(store, "_manifest_cache", None)
    found: set[str] = set()

    def _raise_changed_or_corrupt(day: str, manifest: Mapping[str, Any], message: str, exc: Exception | None = None) -> None:
        if isinstance(manifest_cache, dict):
            manifest_cache.pop(day, None)
        if store._manifest(day) != manifest:
            raise ReconcileError(f"daily bars changed during reconciliation for {day}")
        raise DailyBarsCorrupt(message) from exc

    for day in dates:
        manifest = manifests.get(day) or {}
        for entry in manifest.get("files") or ():
            if entry.get("kind") == STATUS_ONLY_KIND:
                continue
            min_sym, max_sym = entry.get("min_symbol"), entry.get("max_symbol")
            if isinstance(min_sym, str) and isinstance(max_sym, str) and not _range_overlaps(intervals, ends, min_sym, max_sym):
                continue
            path = store.bars_dir / entry["path"]
            try:
                st = path.stat()
            except FileNotFoundError as exc:
                _raise_changed_or_corrupt(
                    day, manifest, f"daily bars partition {day} lists a file that does not exist", exc
                )
            if st.st_size != int(entry["bytes"]):
                _raise_changed_or_corrupt(
                    day, manifest, f"daily bars file {entry['path']} has a different size than its manifest"
                )
            sig = (st.st_mtime_ns, st.st_size)
            hit = meta_cache.get(path) if isinstance(meta_cache, dict) else None
            handle = None
            if hit is None or hit[0] != sig:
                if isinstance(meta_cache, dict) and len(meta_cache) > 4096:
                    meta_cache.clear()
                try:
                    handle = pq.ParquetFile(path)
                except FileNotFoundError as exc:
                    _raise_changed_or_corrupt(
                        day, manifest, f"daily bars partition {day} lists a file that does not exist", exc
                    )
                metadata = handle.metadata
                col = metadata.schema.names.index("symbol")
                bounds = []
                for rg_idx in range(metadata.num_row_groups):
                    stats = metadata.row_group(rg_idx).column(col).statistics
                    bounds.append((stats.min, stats.max) if stats is not None and stats.has_min_max else None)
                hit = (sig, metadata, bounds)
                if isinstance(meta_cache, dict):
                    meta_cache[path] = hit
            _, metadata, bounds = hit
            groups = [
                rg_idx for rg_idx, b in enumerate(bounds)
                if b is None or not (isinstance(b[0], str) and isinstance(b[1], str)) or _range_overlaps(intervals, ends, b[0], b[1])
            ]
            if not groups:
                continue
            try:
                reader_handle = handle or pq.ParquetFile(path, metadata=metadata)
                col_values = reader_handle.read_row_groups(groups, columns=["symbol"], use_threads=False)["symbol"].to_pylist()
            except FileNotFoundError as exc:
                _raise_changed_or_corrupt(
                    day, manifest, f"daily bars partition {day} lists a file that does not exist", exc
                )
            for raw_sym in col_values:
                if (
                    isinstance(raw_sym, str)
                    and raw_sym == raw_sym.strip()
                    and raw_sym not in canonical_forms
                    and _bare(raw_sym) in target_bare
                ):
                    found.add(raw_sym)
    return found


_DAILY_BARS_COLUMNS = (
    "market", "symbol", "trade_date",
    "open", "high", "low", "close", "volume",
    "adjusted", "content_hash", "available_time",
)


def _read_daily_bars_range(
    store: Any, symbols: Sequence[str], start: str, end: str
) -> Mapping[str, Sequence[Mapping[str, Any]]]:
    params = inspect.signature(store.read_range).parameters
    if "columns" in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return store.read_range(symbols, start, end, columns=_DAILY_BARS_COLUMNS)
    return store.read_range(symbols, start, end)


class OfficialDaily:
    """Read-only view of ``normalized/tw_price_daily`` (date-partitioned jsonl / jsonl.gz)."""

    def __init__(
        self,
        rows: Iterable[OfficialRow],
        dates_present: Iterable[str],
        components: Iterable[VolumeComponent] = (),
        closing_reports: Iterable[ClosingReportRow] = (),
    ) -> None:
        self._rows: dict[tuple[str, str], list[OfficialRow]] = {}
        self._components: dict[tuple[str, str], list[VolumeComponent]] = {}
        self._closing_reports: dict[tuple[str, str], list[ClosingReportRow]] = {}
        self._unattributable: list[VolumeComponent] = []
        for comp in components:
            if not comp.symbol:  # unparseable line: cannot be attributed to any stock
                self._unattributable.append(comp)
                continue
            self._components.setdefault((_bare(comp.symbol), comp.date), []).append(comp)
        for cr in closing_reports:
            self._closing_reports.setdefault((_bare(cr.symbol), cr.date), []).append(cr)
        for row in rows:
            self._rows.setdefault((_bare(row.symbol), row.date), []).append(row)
        self.dates_present = frozenset(dates_present)
        self.skipped_without_volume = 0
        # None = not measured (rows did not come from the run files).
        self.line_counts: dict[str, int] | None = None
        self.unattributed_skips = 0
        self._target_skips: dict[tuple[str, str], set[str]] = {}

    def skip_cause(self, symbol: str, day: str) -> str | None:
        """Most severe skip category of a diagnosed symbol-day, None when no skipped line names it."""
        found = self._target_skips.get((_bare(symbol), day), set())
        return next((c for c in SKIP_CATEGORIES if c in found), None)

    @classmethod
    def from_snapshot(
        cls,
        root: str | Path,
        *,
        reader: str | None = None,
        session_date: str | None = None,
        symbols: Iterable[str] | None = None,
        diagnose_symbols: Iterable[str] = (),
        diagnose_since: str | None = None,
    ) -> "OfficialDaily":
        """Official daily rows. ``reader`` is ``run_files`` (default) or ``daily_bars``; ``None`` takes the
        named setting ``PANTHEON_DAILY_PRICE_READER`` like every other daily price reader.

        Post-close supplies both ``session_date`` and ``symbols``. Omit both for a full snapshot.
        ``run_files`` counts every non-blank line as an official row or as one of ``SKIP_CATEGORIES``
        (``line_counts``); ``skip_cause`` answers only for ``diagnose_symbols`` (optionally bounded by
        ``diagnose_since``), keeping retained diagnostics bounded.
        """
        if (session_date is None) != (symbols is None):
            raise ReconcileError("session_date and symbols must be supplied together")
        selection = None
        if session_date is not None and symbols is not None:
            selection = _OfficialSelection(frozenset([_safe_date(session_date)]), frozenset(_bare(s) for s in symbols))
        return cls._read_snapshot(root, reader, selection, diagnose_symbols, diagnose_since)

    @classmethod
    def for_report(cls, root: str | Path, stored_days: Sequence[str], symbols: Iterable[str],
                   limit: int) -> tuple["OfficialDaily", list[str], int]:
        """Read the selected source once, returning a scoped view, window and full calendar size."""
        report = _ReportWindow(stored_days, symbols, limit)
        official = cls._read_snapshot(root, reader=None, report=report)
        return official, report.window(), len(report.available)

    @classmethod
    def _read_snapshot(cls, root: str | Path, reader: str | None, selection: _OfficialSelection | None = None,
                       diagnose_symbols: Iterable[str] = (), diagnose_since: str | None = None,
                       report: _ReportWindow | None = None) -> "OfficialDaily":
        if reader is None:
            from .market_data_storage import daily_price_reader_mode

            reader = daily_price_reader_mode()
        if reader == "daily_bars":
            return cls._from_daily_bars(root, selection, report)
        if reader != "run_files":
            raise ReconcileError(f"reader {reader!r} is not one of run_files, daily_bars")
        base = Path(root)
        snapshot_root = base
        if (base / "normalized" / "tw_price_daily").is_dir():
            base = base / "normalized" / "tw_price_daily"
        elif base.name == "tw_price_daily" and base.parent.name == "normalized":
            snapshot_root = base.parent.parent  # direct dataset dir: components live at the canonical root
        if not base.is_dir():
            raise OfficialDailyUnavailableError(f"official tw_price_daily snapshot missing: {base}")
        rows: list[OfficialRow] = []
        closing_reports: list[ClosingReportRow] = []
        dates: set[str] = set()
        counts = dict.fromkeys(("lines_read", "official_rows", *SKIP_CATEGORIES), 0)
        targets = {_bare(s) for s in diagnose_symbols}
        target_skips: dict[tuple[str, str], set[str]] = {}
        unattributed = 0

        def skip(category: str, identity: tuple[str, str] | None) -> None:
            nonlocal unattributed
            counts[category] += 1
            if identity is None:
                unattributed += 1
            elif report is not None:
                report.skip(*identity, category)
            elif identity[0] in targets and (diagnose_since is None or identity[1] >= diagnose_since):
                target_skips.setdefault(identity, set()).add(category)

        def observe_day(target_day: str) -> None:
            if report is not None:
                report.observe(target_day)
            if selection is None or target_day in selection.days:
                dates.add(target_day)

        def is_selected(target_sym: str, target_day: str) -> bool:
            return (
                (selection is None or selection.includes(target_sym, target_day))
                and (report is None or (target_day in report.rows and _bare(target_sym) in report.symbols))
            )

        def append_conflict_row(
            target_sym: str,
            target_day: str,
            row_vals: Sequence[Decimal],
            ref_obj: Mapping[str, Any],
            *,
            avail_at: datetime | None = None,
            claims: tuple[str, ...] = (),
            conflict_claims: tuple[str, ...] = (),
            with_primary_market: bool = False,
        ) -> None:
            if not is_selected(target_sym, target_day):
                return
            bucket = rows if report is None else report.rows[target_day]
            bucket.append(OfficialRow(
                _bare(target_sym), target_day, *row_vals, avail_at,
                dict(ref_obj),
                claims[0] if (with_primary_market and len(claims) == 1) else None,
                market_claims=claims,
                identity_conflict=True,
                conflict_market_claims=conflict_claims,
            ))

        def emit_other_day_conflicts(
            candidates: Sequence[_FormalRunFileRow | None],
            formal_body: Mapping[str, Any],
            norm_map: Mapping[str, Any] | None,
            meta_map: Mapping[str, Any],
            ref: Mapping[str, Any],
        ) -> None:
            grouped: dict[tuple[str, str, tuple[Decimal, ...]], dict[str, Any]] = {}

            def _add_conflict(
                target_sym: str,
                target_day: str,
                row_vals: tuple[Decimal, ...],
                claims: Iterable[str],
                conflict_claims: Iterable[str] = (),
            ) -> None:
                key = (target_day, _bare(target_sym), row_vals)
                entry = grouped.get(key)
                if entry is None:
                    grouped[key] = {
                        "symbol": target_sym,
                        "claims": set(claims),
                        "conflict_claims": set(conflict_claims),
                    }
                else:
                    entry["claims"].update(claims)
                    entry["conflict_claims"].update(conflict_claims)

            for cand in candidates:
                if cand is None:
                    continue
                formal_sym = cand.symbol
                formal_day = cand.day
                observe_day(formal_day)
                for cand_val in (tuple(cand.vals), *cand.alt_vals):
                    _add_conflict(
                        formal_sym,
                        formal_day,
                        cand_val,
                        cand.market_claims,
                        cand.conflict_market_claims,
                    )
                if cand.symbol_conflict:
                    raw_conflict_sym = _raw_conflict_symbol(cand, formal_body, norm_map, meta_map)
                    if raw_conflict_sym is not None:
                        raw_venue = _venue_market(raw_conflict_sym)
                        raw_claims = (raw_venue,) if raw_venue is not None else ()
                        _add_conflict(raw_conflict_sym, formal_day, tuple(cand.vals), raw_claims)
                    canon_conflict_sym = _canonical_conflict_symbol(cand, formal_body, norm_map, meta_map)
                    if (
                        canon_conflict_sym is not None
                        and (raw_conflict_sym is None or _bare(canon_conflict_sym) != _bare(raw_conflict_sym))
                    ):
                        _add_conflict(canon_conflict_sym, formal_day, tuple(cand.vals), ())

            for (target_day, _, row_vals), entry in grouped.items():
                claims_set: set[str] = entry["claims"]
                conflict_set: set[str] = entry["conflict_claims"] - claims_set
                append_conflict_row(
                    entry["symbol"],
                    target_day,
                    row_vals,
                    ref,
                    claims=tuple(sorted(claims_set)),
                    conflict_claims=tuple(sorted(conflict_set)),
                )

        def emit_formal_pair(
            env_formal: _FormalRunFileRow | None,
            body_formal: _FormalRunFileRow | None,
            formal_body: Mapping[str, Any],
            norm_map: Mapping[str, Any] | None,
            meta_map: Mapping[str, Any],
            ref: Mapping[str, Any],
            *,
            meta_formal: _FormalRunFileRow | None = None,
            merged_formal: _FormalRunFileRow | None = None,
            expected_day: str | None = None,
        ) -> None:
            if env_formal is None and merged_formal is not None:
                env_formal = merged_formal
                merged_formal = None
            normal_candidates: list[tuple[_FormalRunFileRow, bool]] = []
            other_day_conflicts: list[_FormalRunFileRow] = []
            if env_formal is not None and body_formal is not None:
                if env_formal.day != body_formal.day:
                    if expected_day is not None and body_formal.day != expected_day:
                        other_day_conflicts.extend((env_formal, body_formal))
                    else:
                        normal_candidates.append((body_formal, True))
                        other_day_conflicts.append(env_formal)
                else:
                    if expected_day is not None and env_formal.day != expected_day:
                        other_day_conflicts.extend((env_formal, body_formal))
                    else:
                        normal_candidates.append((env_formal, False))
                        normal_candidates.append((body_formal, False))
            elif env_formal is not None:
                if expected_day is not None and env_formal.day != expected_day:
                    other_day_conflicts.append(env_formal)
                else:
                    normal_candidates.append((env_formal, False))
            elif body_formal is not None:
                if expected_day is not None and body_formal.day != expected_day:
                    other_day_conflicts.append(body_formal)
                else:
                    normal_candidates.append((body_formal, False))
            if meta_formal is not None:
                if expected_day is not None and meta_formal.day != expected_day:
                    other_day_conflicts.append(meta_formal)
                else:
                    other_day_exists = any(
                        f is not None and f.day != meta_formal.day
                        for f in (env_formal, body_formal)
                    )
                    normal_candidates.append((meta_formal, other_day_exists))
            if merged_formal is not None:
                if expected_day is not None and merged_formal.day != expected_day:
                    other_day_conflicts.append(merged_formal)
                else:
                    other_day_exists = any(
                        f is not None and f.day != merged_formal.day
                        for f in (env_formal, body_formal, meta_formal)
                    )
                    normal_candidates.append((merged_formal, other_day_exists))

            for cand, _ in normal_candidates:
                observe_day(cand.day)
            for cand in other_day_conflicts:
                observe_day(cand.day)

            merged_normal: dict[tuple[str, str, tuple[Decimal, ...]], dict[str, Any]] = {}
            for cand, cand_other_day in normal_candidates:
                if not is_selected(cand.symbol, cand.day):
                    continue
                f_claims, f_conflict_claims, f_avail, f_bad, f_id_conflict = _resolve_same_day_formal_row_details_state(
                    cand, cand.day, formal_body, norm_map, meta_map,
                    other_day_formal=cand_other_day,
                )
                cand_bare = _bare(cand.symbol)
                for cand_val in (tuple(cand.vals), *cand.alt_vals):
                    key = (cand.day, cand_bare, cand_val)
                    entry = merged_normal.get(key)
                    if entry is None:
                        merged_normal[key] = {
                            "bare": cand_bare,
                            "claims": set(f_claims),
                            "conflict_claims": set(f_conflict_claims),
                            "avail_state": (f_avail, f_bad),
                            "identity_conflict": f_id_conflict,
                            "suppress_primary_market": cand_other_day,
                        }
                    else:
                        entry["claims"].update(f_claims)
                        entry["conflict_claims"].update(f_conflict_claims)
                        entry["avail_state"] = _merge_avail_states(entry["avail_state"], (f_avail, f_bad))
                        entry["identity_conflict"] = entry["identity_conflict"] or f_id_conflict
                        entry["suppress_primary_market"] = entry["suppress_primary_market"] and cand_other_day

            selected_normal_bares = {(d, b) for (d, b, _) in merged_normal}
            secondary_conflicts: dict[tuple[str, str, tuple[Decimal, ...]], dict[str, Any]] = {}

            def _record_secondary_conflict(
                target_sym: str | None,
                target_day: str,
                row_vals: tuple[Decimal, ...],
                sec_claims: tuple[str, ...] = (),
                *,
                with_primary_market: bool = False,
            ) -> None:
                if target_sym is None:
                    return
                sec_bare = _bare(target_sym)
                if (target_day, sec_bare) in selected_normal_bares:
                    for (m_day, m_bare, _), m_entry in merged_normal.items():
                        if m_day == target_day and m_bare == sec_bare:
                            m_entry["identity_conflict"] = True
                            m_entry["claims"].update(sec_claims)
                    return
                key = (target_day, sec_bare, row_vals)
                sec_entry = secondary_conflicts.get(key)
                if sec_entry is None:
                    secondary_conflicts[key] = {
                        "symbol": target_sym,
                        "claims": set(sec_claims),
                        "with_primary_market": with_primary_market,
                    }
                else:
                    sec_entry["claims"].update(sec_claims)
                    sec_entry["with_primary_market"] = sec_entry["with_primary_market"] or with_primary_market

            for cand, _ in normal_candidates:
                if cand.symbol_conflict:
                    raw_conflict_sym = _raw_conflict_symbol(cand, formal_body, norm_map, meta_map)
                    if raw_conflict_sym is not None:
                        raw_venue = _venue_market(raw_conflict_sym)
                        raw_claims = (raw_venue,) if raw_venue is not None else ()
                        _record_secondary_conflict(
                            raw_conflict_sym, cand.day, tuple(cand.vals),
                            raw_claims, with_primary_market=True,
                        )
                    canon_conflict_sym = _canonical_conflict_symbol(cand, formal_body, norm_map, meta_map)
                    if (
                        canon_conflict_sym is not None
                        and (raw_conflict_sym is None or _bare(canon_conflict_sym) != _bare(raw_conflict_sym))
                    ):
                        _record_secondary_conflict(canon_conflict_sym, cand.day, tuple(cand.vals))
                if not cand.from_envelope:
                    canon_sym = _resolve_same_day_canonical_symbol(cand.symbol, cand.day, formal_body, meta_map)
                    if canon_sym is not None:
                        _record_secondary_conflict(canon_sym, cand.day, tuple(cand.vals))

            for (row_day, row_bare, row_vals), entry in merged_normal.items():
                if not is_selected(row_bare, row_day):
                    continue
                claims_t = tuple(sorted(entry["claims"]))
                conflict_t = tuple(sorted(entry["conflict_claims"] - entry["claims"]))
                avail_t = None if entry["avail_state"][1] else entry["avail_state"][0]
                bucket = rows if report is None else report.rows[row_day]
                bucket.append(OfficialRow(
                    row_bare, row_day, *row_vals, avail_t,
                    dict(ref),
                    claims_t[0] if (len(claims_t) == 1 and not entry["suppress_primary_market"]) else None,
                    market_claims=claims_t,
                    identity_conflict=entry["identity_conflict"],
                    conflict_market_claims=conflict_t,
                ))

            for (sec_day, _, sec_vals), sec_entry in secondary_conflicts.items():
                append_conflict_row(
                    sec_entry["symbol"],
                    sec_day,
                    sec_vals,
                    ref,
                    claims=tuple(sorted(sec_entry["claims"])),
                    with_primary_market=sec_entry["with_primary_market"],
                )

            if other_day_conflicts:
                emit_other_day_conflicts(other_day_conflicts, formal_body, norm_map, meta_map, ref)

        for path in _run_file_paths(base):
            for number, line in _jsonl_lines(path):
                if not line.strip():
                    continue
                counts["lines_read"] += 1
                rec = None
                body = None
                try:
                    rec = json.loads(line)
                    if not isinstance(rec, Mapping):
                        raise TypeError("record must be a mapping")
                    raw_meta = rec.get("metadata")
                    if not raw_meta:
                        meta: Mapping[str, Any] = {}
                    elif isinstance(raw_meta, Mapping):
                        meta = raw_meta
                    else:
                        raise TypeError("metadata must be a mapping")
                except (ValueError, TypeError, AttributeError):
                    skip(SKIP_PARSE_FAILED, _skipped_identity(rec, body))
                    continue
                raw_norm_val = meta.get("normalized_row")
                norm = raw_norm_val if isinstance(raw_norm_val, Mapping) else None
                raw_meta_body = meta.get("body")
                has_meta_body = bool(raw_meta_body)
                raw_body = raw_meta_body or raw_norm_val or rec
                body_skip_cause: str | None = None
                raw_day: Any = None
                try:
                    body = json.loads(raw_body) if isinstance(raw_body, str) else raw_body
                    if not isinstance(body, Mapping):
                        raise TypeError("body must be a mapping")
                    raw_day = body["date"]
                except KeyError:
                    body_skip_cause = SKIP_MISSING_FIELD
                except (ValueError, TypeError, AttributeError):
                    body_skip_cause = SKIP_PARSE_FAILED
                day_present = body_skip_cause is None and _has_present_value(raw_day)
                day = validate_trade_date(raw_day) if (body_skip_cause is None and isinstance(raw_day, str)) else None
                provisional = _is_provisional(meta)
                if provisional:
                    cr_row = _parse_closing_report_line(
                        rec, line, path.relative_to(base).as_posix(), number
                    )
                    if cr_row is not None and (
                        selection is None or selection.includes(cr_row.symbol, cr_row.date)
                    ) and (
                        report is None or (cr_row.date in report.rows and _bare(cr_row.symbol) in report.symbols)
                    ):
                        closing_reports.append(cr_row)
                if body_skip_cause is None and provisional:
                    prov_sym = _symbol_text(body.get("symbol")) or _symbol_text(body.get("symbol_canonical"))
                    skip(
                        SKIP_PROVISIONAL,
                        (_bare(prov_sym), day) if (prov_sym is not None and day is not None) else _skipped_identity(rec, body),
                    )
                    continue
                if body_skip_cause is not None or not day_present or day is None:
                    fallback_cause = (
                        body_skip_cause
                        if body_skip_cause is not None
                        else (SKIP_MISSING_FIELD if not day_present else SKIP_PARSE_FAILED)
                    )
                    formal_body: Mapping[str, Any] = (
                        body
                        if (isinstance(body, Mapping) and (has_meta_body or body is norm or not meta))
                        else {}
                    )
                    env_formal = None if provisional else _resolve_envelope_formal_identity(formal_body, norm, meta)
                    body_formal = (
                        None
                        if (provisional or not formal_body or formal_body is norm)
                        else _resolve_body_formal_identity(formal_body)
                    )
                    if body_formal is not None and _body_formal_suppressed_by_not_traded(
                        body_formal, formal_body, norm, meta
                    ):
                        body_formal = None
                    meta_formal = None if provisional else _resolve_meta_formal_identity(formal_body, norm, meta)
                    merged_formal = None if provisional else _resolve_merged_formal_identity(formal_body, norm, meta)
                    composed_formal = merged_formal or env_formal
                    if (
                        body_formal is not None
                        and composed_formal is not None
                        and body_formal.day != composed_formal.day
                    ):
                        if (
                            not _mapping_explicit_formal_day(formal_body)[0]
                            and _mapping_session_date_compatible(formal_body, composed_formal.day)
                            and composed_formal.winning_event_time is not None
                            and _equivalent_event_instant(
                                formal_body.get("event_time"), composed_formal.winning_event_time
                            )
                            and _bare(body_formal.symbol) == _bare(composed_formal.symbol)
                        ):
                            body_formal = replace(
                                body_formal,
                                day=composed_formal.day,
                                winning_event_time=composed_formal.winning_event_time,
                            )
                        elif _norm_supplies_explicit_trade_day(formal_body, norm, meta) == composed_formal.day:
                            body_formal = None
                    if env_formal is None and body_formal is None and meta_formal is None and merged_formal is None:
                        skip(fallback_cause, _skipped_identity(rec, body))
                        continue
                    counts["official_rows"] += 1
                    ref = {
                        "path": path.relative_to(base).as_posix(),
                        "line": number,
                        "line_sha256": _sha256(line),
                        "source_id": rec.get("source_id"),
                    }
                    emit_formal_pair(
                        env_formal, body_formal, formal_body, norm, meta, ref,
                        meta_formal=meta_formal, merged_formal=merged_formal,
                    )
                    continue
                # Partitions can be write dates. A non-provisional row for a different
                # symbol still establishes the trading day, even if OHLCV is incomplete.
                observe_day(day)
                formal_body = (
                    body
                    if (isinstance(body, Mapping) and (has_meta_body or body is norm or not meta))
                    else {}
                )
                env_formal = _resolve_envelope_formal_identity(formal_body, norm, meta)
                body_formal = (
                    _resolve_body_formal_identity(formal_body)
                    if (formal_body and formal_body is not norm)
                    else None
                )
                if body_formal is not None and _effective_trading_status_is_not_traded(
                    formal_body, norm, meta, _bare(body_formal.symbol), body_formal.day,
                    primary_source=formal_body,
                ):
                    body_formal = None
                meta_formal = _resolve_meta_formal_identity(formal_body, norm, meta)
                merged_formal = _resolve_merged_formal_identity(formal_body, norm, meta)
                same_day_formal = env_formal if (env_formal is not None and env_formal.day == day) else None
                same_day_body_formal = body_formal if (body_formal is not None and body_formal.day == day) else None
                same_day_meta_formal = meta_formal if (meta_formal is not None and meta_formal.day == day) else None
                same_day_merged_formal = merged_formal if (merged_formal is not None and merged_formal.day == day) else None
                other_day_env_formal = env_formal if (env_formal is not None and env_formal.day != day) else None
                other_day_body_formal = body_formal if (body_formal is not None and body_formal.day != day) else None
                other_day_meta_formal = meta_formal if (meta_formal is not None and meta_formal.day != day) else None
                other_day_merged_formal = merged_formal if (merged_formal is not None and merged_formal.day != day) else None
                has_other_day_formal = (other_day_env_formal is not None) or (other_day_body_formal is not None)
                raw_sym_from_body_symbol = _valid_symbol_value(body.get("symbol"))
                raw_sym: Any = None
                if raw_sym_from_body_symbol:
                    raw_sym = body["symbol"]
                elif _valid_symbol_value(body.get("symbol_canonical")):
                    raw_sym = body["symbol_canonical"]
                elif body is norm and not has_other_day_formal:
                    saw_env_day, resolved_env_day, _ = _resolve_envelope_day((norm, meta))
                    if (
                        ((not saw_env_day) or (resolved_env_day == day))
                        and not _mapping_has_other_explicit_day(meta, day)
                    ):
                        if _valid_symbol_value(meta.get("symbol_canonical")):
                            raw_sym = meta["symbol_canonical"]
                        elif _valid_symbol_value(meta.get("symbol")):
                            raw_sym = meta["symbol"]
                sym_ok = _valid_symbol_value(raw_sym)
                sym = str(raw_sym).strip().upper() if sym_ok else ""
                body_not_traded = _effective_trading_status_is_not_traded(
                    body, norm, meta, _bare(sym) if sym_ok else "", day, primary_source=body
                )
                vals = [_dec(body.get(k)) for k in PRICE_FIELDS]
                body_vol = _official_volume_shares(body)
                if (
                    body_vol is None
                    and not body_not_traded
                    and body_formal is None
                    and not (body is norm and env_formal is not None)
                    and vals[3] is not None
                    and vals[3] > 0
                ):
                    body_vol = _dec(body.get("volume_shares"))
                vals.append(body_vol)
                body_row_ok = sym_ok and (not body_not_traded) and all(v is not None for v in vals)
                if not body_row_ok and env_formal is None and body_formal is None and meta_formal is None and merged_formal is None:
                    if not sym_ok:
                        skip(SKIP_MISSING_FIELD, _skipped_identity(rec, body))
                    else:
                        skip(_skip_category(body), (_bare(sym), day))  # not an official bar
                    continue
                counts["official_rows"] += 1
                ref = {
                    "path": path.relative_to(base).as_posix(),
                    "line": number,
                    "line_sha256": _sha256(line),
                    "source_id": rec.get("source_id"),
                }
                if body_row_ok:
                    primary_selected = (
                        (selection is None or selection.includes(sym, day))
                        and (report is None or (day in report.rows and _bare(sym) in report.symbols))
                    )
                    if primary_selected:
                        claims, conflict_claims, avail, avail_malformed, identity_conflict = _extract_run_file_market_evidence_state(
                            sym, day, body, meta, other_day_formal=has_other_day_formal
                        )
                        if identity_conflict and not has_other_day_formal and not raw_sym_from_body_symbol:
                            claims = ()
                            conflict_claims = ()
                        avail_state: tuple[datetime | None, bool] = (avail, avail_malformed)
                        formal_candidates: list[tuple[_FormalRunFileRow, Mapping[str, Any]]] = []
                        if (
                            same_day_formal is not None
                            and same_day_formal.from_envelope
                            and _bare(same_day_formal.symbol) == _bare(sym)
                        ):
                            formal_candidates.append((same_day_formal, body))
                        if same_day_meta_formal is not None and _bare(same_day_meta_formal.symbol) == _bare(sym):
                            formal_candidates.append((same_day_meta_formal, formal_body))
                        if same_day_merged_formal is not None and _bare(same_day_merged_formal.symbol) == _bare(sym):
                            formal_candidates.append((same_day_merged_formal, formal_body))
                        formal_results: list[
                            tuple[_FormalRunFileRow, tuple[tuple[str, ...], tuple[str, ...], datetime | None, bool, bool]]
                        ] = []
                        for cand_formal, cand_body in formal_candidates:
                            details = _resolve_same_day_formal_row_details_state(
                                cand_formal, day, cand_body, norm, meta
                            )
                            formal_results.append((cand_formal, details))
                            if tuple(cand_formal.vals) == tuple(vals):
                                f_claims, f_conflict_claims, f_avail, f_bad, f_id_conflict = details
                                identity_conflict = identity_conflict or f_id_conflict
                                if identity_conflict and not has_other_day_formal and not raw_sym_from_body_symbol:
                                    claims = ()
                                    conflict_claims = ()
                                else:
                                    claims = tuple(sorted(set(claims) | set(f_claims)))
                                    conflict_claims = tuple(
                                        sorted((set(conflict_claims) | set(f_conflict_claims)) - set(claims))
                                    )
                                avail_state = _merge_avail_states(avail_state, (f_avail, f_bad))
                        avail = None if avail_state[1] else avail_state[0]
                        bucket = rows if report is None else report.rows[day]
                        bucket.append(OfficialRow(
                            _bare(sym), day, *vals, avail,
                            ref,
                            claims[0] if (len(claims) == 1 and not has_other_day_formal) else None,
                            market_claims=claims,
                            identity_conflict=identity_conflict,
                            conflict_market_claims=conflict_claims,
                        ))
                        emitted_same_target_vals: set[tuple[Decimal, ...]] = {tuple(vals)}
                        alt_normal: dict[tuple[Decimal, ...], dict[str, Any]] = {}
                        for cand_formal, (f_claims, f_conflict_claims, f_avail, f_bad, f_id_conflict) in formal_results:
                            for cand_val in (tuple(cand_formal.vals), *cand_formal.alt_vals):
                                if cand_val in emitted_same_target_vals:
                                    continue
                                alt_entry = alt_normal.get(cand_val)
                                if alt_entry is None:
                                    alt_normal[cand_val] = {
                                        "symbol": cand_formal.symbol,
                                        "claims": set(f_claims),
                                        "conflict_claims": set(f_conflict_claims),
                                        "avail_state": (f_avail, f_bad),
                                        "identity_conflict": f_id_conflict,
                                    }
                                else:
                                    alt_entry["claims"].update(f_claims)
                                    alt_entry["conflict_claims"].update(f_conflict_claims)
                                    alt_entry["avail_state"] = _merge_avail_states(
                                        alt_entry["avail_state"], (f_avail, f_bad)
                                    )
                                    alt_entry["identity_conflict"] = alt_entry["identity_conflict"] or f_id_conflict
                        if (
                            same_day_body_formal is not None
                            and _bare(same_day_body_formal.symbol) == _bare(sym)
                        ):
                            b_claims_all = set(claims) | set(same_day_body_formal.market_claims)
                            b_id_conflict = identity_conflict or same_day_body_formal.symbol_conflict
                            for cand_val in (tuple(same_day_body_formal.vals), *same_day_body_formal.alt_vals):
                                if cand_val in emitted_same_target_vals:
                                    continue
                                alt_entry = alt_normal.get(cand_val)
                                if alt_entry is None:
                                    alt_normal[cand_val] = {
                                        "symbol": same_day_body_formal.symbol,
                                        "claims": set(b_claims_all),
                                        "conflict_claims": set(),
                                        "avail_state": (avail, avail_malformed),
                                        "identity_conflict": b_id_conflict,
                                        "suppress_primary_market": has_other_day_formal,
                                    }
                                else:
                                    alt_entry["claims"].update(b_claims_all)
                                    alt_entry["avail_state"] = _merge_avail_states(
                                        alt_entry["avail_state"], (avail, avail_malformed)
                                    )
                                    alt_entry["identity_conflict"] = alt_entry["identity_conflict"] or b_id_conflict
                                    if "suppress_primary_market" in alt_entry:
                                        alt_entry["suppress_primary_market"] = (
                                            alt_entry["suppress_primary_market"] and has_other_day_formal
                                        )
                        for cand_val, alt_entry in alt_normal.items():
                            c_claims = tuple(sorted(alt_entry["claims"]))
                            c_conflict = tuple(sorted(alt_entry["conflict_claims"] - alt_entry["claims"]))
                            c_avail = None if alt_entry["avail_state"][1] else alt_entry["avail_state"][0]
                            suppress = bool(alt_entry.get("suppress_primary_market", False))
                            bucket.append(OfficialRow(
                                _bare(alt_entry["symbol"]), day, *cand_val, c_avail,
                                dict(ref),
                                c_claims[0] if (len(c_claims) == 1 and not suppress) else None,
                                market_claims=c_claims,
                                identity_conflict=alt_entry["identity_conflict"],
                                conflict_market_claims=c_conflict,
                            ))
                    emitted_extra_bares: set[str] = {_bare(sym)}

                    def emit_extra(
                        target_sym: str | None,
                        row_vals: Sequence[Decimal],
                        *,
                        avail_at: datetime | None = None,
                        claims: tuple[str, ...] = (),
                        with_primary_market: bool = False,
                    ) -> None:
                        if target_sym is None:
                            return
                        extra_bare = _bare(target_sym)
                        if extra_bare in emitted_extra_bares:
                            return
                        emitted_extra_bares.add(extra_bare)
                        append_conflict_row(
                            target_sym, day, row_vals, ref,
                            avail_at=avail_at, claims=claims, with_primary_market=with_primary_market,
                        )

                    extra_grouped: dict[tuple[str, tuple[Decimal, ...]], dict[str, Any]] = {}
                    for extra_formal in (same_day_formal, same_day_meta_formal, same_day_merged_formal):
                        if extra_formal is None:
                            continue
                        extra_bare = _bare(extra_formal.symbol)
                        if extra_bare in emitted_extra_bares:
                            continue
                        if is_selected(extra_formal.symbol, day):
                            ef_claims, ef_conflict_claims, ef_avail, ef_bad, _ = _resolve_same_day_formal_row_details_state(
                                extra_formal, day, formal_body, norm, meta
                            )
                            key = (extra_bare, tuple(extra_formal.vals))
                            extra_entry = extra_grouped.get(key)
                            if extra_entry is None:
                                extra_grouped[key] = {
                                    "symbol": extra_formal.symbol,
                                    "vals": extra_formal.vals,
                                    "claims": set(ef_claims),
                                    "conflict_claims": set(ef_conflict_claims),
                                    "avail_state": (ef_avail, ef_bad),
                                }
                            else:
                                extra_entry["claims"].update(ef_claims)
                                extra_entry["conflict_claims"].update(ef_conflict_claims)
                                extra_entry["avail_state"] = _merge_avail_states(
                                    extra_entry["avail_state"], (ef_avail, ef_bad)
                                )
                    for (extra_bare, _), extra_entry in extra_grouped.items():
                        emitted_extra_bares.add(extra_bare)
                        ef_claims_t = tuple(sorted(extra_entry["claims"]))
                        ef_conflict_t = tuple(sorted(extra_entry["conflict_claims"] - extra_entry["claims"]))
                        ef_avail = None if extra_entry["avail_state"][1] else extra_entry["avail_state"][0]
                        append_conflict_row(
                            extra_entry["symbol"], day, extra_entry["vals"], ref,
                            avail_at=ef_avail, claims=ef_claims_t, conflict_claims=ef_conflict_t,
                        )
                    for extra_formal in (same_day_formal, same_day_meta_formal, same_day_merged_formal):
                        if extra_formal is None:
                            continue
                        if extra_formal.symbol_conflict:
                            raw_conflict_sym = _raw_conflict_symbol(extra_formal, formal_body, norm, meta)
                            if raw_conflict_sym is not None:
                                raw_venue = _venue_market(raw_conflict_sym)
                                raw_claims = (raw_venue,) if raw_venue is not None else ()
                                emit_extra(
                                    raw_conflict_sym, extra_formal.vals,
                                    claims=raw_claims, with_primary_market=True,
                                )
                            emit_extra(
                                _canonical_conflict_symbol(extra_formal, formal_body, norm, meta),
                                extra_formal.vals,
                            )
                    if same_day_body_formal is not None:
                        emit_extra(same_day_body_formal.symbol, same_day_body_formal.vals)
                    if same_day_body_formal is None and other_day_body_formal is None:
                        emit_extra(_symbol_text(body.get("symbol_canonical")), vals)
                    emit_extra(_resolve_same_day_canonical_symbol(sym, day, body, meta), vals)
                    emit_other_day_conflicts(
                        (other_day_env_formal, other_day_body_formal, other_day_meta_formal, other_day_merged_formal),
                        formal_body,
                        norm,
                        meta,
                        ref,
                    )
                else:
                    emit_formal_pair(
                        env_formal, body_formal, formal_body, norm, meta, ref,
                        meta_formal=meta_formal, merged_formal=merged_formal, expected_day=day,
                    )
        if report is not None:
            window = report.window()
            selection = _OfficialSelection(frozenset(window), report.symbols)
            dates.intersection_update(window)
            rows = [row for day in window for row in report.rows[day]]
            closing_reports = [cr for cr in closing_reports if selection.includes(cr.symbol, cr.date)]
            target_skips = {(sym, day): {cause} for day in window for sym, cause in report.skips.get(day, {}).items()}
        out = cls(rows, dates, cls._load_components(snapshot_root, selection), closing_reports)
        out.line_counts, out.unattributed_skips, out._target_skips = counts, unattributed, target_skips
        return out

    @classmethod
    def _from_daily_bars(cls, root: str | Path, selection: _OfficialSelection | None = None,
                         report: _ReportWindow | None = None) -> "OfficialDaily":
        """The same rows from ``DailyBarsReader``. Differences from the run file read, all named:

        * ``available_time`` is read from the stored ``available_time`` column when present, falling back to
          the regular 14:30 Taipei publish time of the trade date (``_parse_ts(day)``) only when absent/null
          (for example legacy v1 partitions);
        * the line provenance (file, line, line sha256) does not exist: ``ref`` carries ``reader`` =
          ``daily_bars``, the day manifest as ``path``, ``line`` None, ``line_sha256`` = sha256 of the stored
          row identity and content hash (it changes when the stored bar changes, which is what the idempotence
          check compares) and ``content_digest`` of the whole day;
        * ``market`` comes from the venue suffix of the stored symbol (``.TWSE``/``.TPEX``/``.TWO``), because the
          stored market is the coarse ``TW`` and the volume components carry ``TWSE``/``TPEX``;
        * a row that holds only ``volume_lots`` (TPEx monthly history) has no volume in daily bars and is not an
          official bar here (counted in ``skipped_without_volume``).
        """
        from .daily_bars_reader import MAX_RANGE_DAYS, MAX_SYMBOLS, DailyBarsReader, symbol_forms
        from .daily_bars_store import DailyBarsError
        from .security_listing import bare_symbol

        base = Path(root)
        snapshot_root = base
        if (base / "normalized" / "tw_price_daily").is_dir():
            pass
        elif base.name == "tw_price_daily" and base.parent.name == "normalized":
            snapshot_root = base = base.parent.parent
        if not (base / "daily_bars").is_dir():
            raise OfficialDailyUnavailableError(f"governed daily bars directory missing: {base / 'daily_bars'}")
        try:
            store = DailyBarsReader(base)
            dates = store.trade_dates()
            if not dates:
                raise OfficialDailyUnavailableError(f"daily bars hold no trading day under {base}")
            digests: dict[str, Any] = {}
            manifests = {}
            if report is not None:
                report.available.update(d for d in dates if report.eligible(d))
                selection = _OfficialSelection(frozenset(report.window()), report.symbols)
            if selection is None:
                names = sorted(store.list_symbols())
            else:
                dates = [d for d in dates if d in selection.days]
                # Request exact forms in the same order as the full read. any_form
                # would reject duplicate forms before reconciliation can compare them.
                canonical_forms = {form for sym in selection.symbols for form in symbol_forms(sym)}
                if canonical_forms or report is None:
                    manifests = {day: store._manifest(day) for day in dates}
                    digests = {day: manifest.get("content_digest") for day, manifest in manifests.items()}
                if canonical_forms and dates:
                    extra_variants = _discover_daily_bars_case_variants(
                        store, dates, manifests, selection.symbols, canonical_forms
                    )
                    names = sorted(canonical_forms | extra_variants)
                else:
                    names = sorted(canonical_forms)
            rows: list[OfficialRow] = []
            skipped = 0
            for i in range(0, len(names), MAX_SYMBOLS):
                for j in range(0, len(dates), MAX_RANGE_DAYS):
                    window = dates[j:j + MAX_RANGE_DAYS]
                    for _sym, bars in _read_daily_bars_range(
                        store, names[i:i + MAX_SYMBOLS], window[0], window[-1]
                    ).items():
                        for bar in bars:
                            day = bar["trade_date"]
                            vals = [_dec(bar.get(k)) for k in (*PRICE_FIELDS, "volume")]
                            if any(v is None for v in vals):
                                skipped += 1
                                continue
                            # a stored float has no int/float spelling: integral values print as integers, as a JSON
                            # integer does in the run file (numeric equality is exact either way)
                            vals = [v.quantize(Decimal(1)) if v == v.to_integral_value() else v for v in vals]
                            if selection is not None and day not in manifests:
                                raise ReconcileError(f"unexpected daily bars date during reconciliation: {day}")
                            if day not in digests:
                                digests[day] = store._manifest(day).get("content_digest")
                            ident = f"{bar['market']}|{bar['symbol']}|{day}|{bar.get('content_hash')}"
                            claims = _collect_market_claims(symbols=(bar["symbol"],), markets=(bar.get("market"),))
                            raw_avail = bar.get("available_time")
                            avail = _parse_official_ts(day) if raw_avail is None else _parse_official_ts(raw_avail)
                            rows.append(OfficialRow(
                                bare_symbol(bar["symbol"]).upper(), day, *vals, avail,
                                {"reader": "daily_bars", "path": f"daily_bars/_manifest/date={day}.json", "line": None,
                                 "line_sha256": _sha256(ident), "content_digest": digests[day], "source_id": None},
                                claims[0] if len(claims) == 1 else None,
                                market_claims=claims,
                            ))
            # A concurrent publish can replace the partition between symbol batches.
            # Never attach another generation's day digest to these rows.
            for day, manifest in manifests.items():
                if store._manifest(day) != manifest:
                    raise ReconcileError(f"daily bars changed during reconciliation for {day}")
        except DailyBarsError as exc:
            raise ReconcileError(f"daily bars read refused: {exc}") from exc
        out = cls(
            rows,
            dates,
            cls._load_components(snapshot_root, selection),
            cls._load_closing_reports(snapshot_root, selection),
        )
        out.skipped_without_volume = skipped
        return out

    @staticmethod
    def _load_closing_reports(
        root: Path, selection: _OfficialSelection | None = None
    ) -> list[ClosingReportRow]:
        """Bounded read of provisional collector close-capture rows from ``normalized/tw_price_daily``."""
        base = Path(root)
        if (base / "normalized" / "tw_price_daily").is_dir():
            base = base / "normalized" / "tw_price_daily"
        elif not (base.name == "tw_price_daily" and base.parent.name == "normalized"):
            return []
        if not base.is_dir():
            return []
        out: list[ClosingReportRow] = []
        for path in _closing_report_paths(base, selection):
            rel = path.relative_to(base).as_posix()
            for number, line in _jsonl_lines(path):
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                cr = _parse_closing_report_line(rec, line, rel, number)
                if cr is not None and (selection is None or selection.includes(cr.symbol, cr.date)):
                    out.append(cr)
        return out

    @staticmethod
    def _load_components(root: Path, selection: _OfficialSelection | None = None) -> list[VolumeComponent]:
        """Optional ``normalized/tw_price_daily_volume_components`` jsonl: one line per official
        category {symbol,date,market,category,volume,unit(shares|lots),available_time}.

        A line identified as collector output (collector source or connector id, collector metadata,
        normalized row, raw URI or content hashes) counts only while its body, normalized row and
        cached raw item agree and its availability equals its validated PIT availability; otherwise
        its amount is unusable."""
        from .connectors.collector_bundle import _validated_component_meta

        manifest_memo: dict = {}
        raw_file_memo: dict = {}
        base = root / "normalized" / "tw_price_daily_volume_components"
        out: list[VolumeComponent] = []
        if not base.is_dir():
            return out
        for path in _run_file_paths(base):
            for number, line in _jsonl_lines(path):
                if not line.strip():
                    continue
                ref = {"path": path.relative_to(base).as_posix(), "line": number, "line_sha256": _sha256(line)}
                try:
                    rec = json.loads(line)
                    meta = rec.get("metadata") or {}
                    body = meta.get("body") or rec
                    body = json.loads(body) if isinstance(body, str) else dict(body)
                    ref["source_id"] = rec.get("source_id")
                    component = _component_from_body(body, ref, meta.get("available_time"))
                    if selection is not None and not selection.includes(component.symbol, component.date):
                        continue  # evidence files are only read for the selected symbol-days
                    collected = (
                        any(str(rec.get(k) or "").startswith("collector") for k in ("source_id", "connector_id"))
                        or any(k in meta for k in ("collector", "normalized_row", "raw_uri"))
                        or any(k in body for k in ("item_content_sha256", "response_sha256")))
                    if collected:
                        pit = meta.get("pit")
                        pit = pit if isinstance(pit, Mapping) and pit.get("validated") is True else {}
                        # The time the basis uses must be the validated one, never an earlier restatement.
                        if (component.available_at is None
                                or component.available_at != _parse_ts(meta.get("available_time"))
                                or component.available_at != _parse_ts(pit.get("available_time"))
                                or _validated_component_meta(meta, root=root, manifest_memo=manifest_memo,
                                                             raw_file_memo=raw_file_memo) is None):
                            component = replace(component, shares=None, unit="source_evidence_mismatch")
                    out.append(component)
                except (ValueError, KeyError, TypeError, AttributeError):
                    # Unparseable line: keep an unusable marker so the basis is unavailable, never zero.
                    out.append(VolumeComponent("", "", None, "", None, "", None, ref))
        return out

    def components_for(self, symbol: str, day: str) -> list[VolumeComponent]:
        found = list(self._components.get((_bare(symbol), day), ()))
        # An unreadable component line could belong to this stock: its basis is then unavailable.
        return found + self._unattributable

    def closing_reports_for(self, symbol: str, day: str) -> list[ClosingReportRow]:
        return list(self._closing_reports.get((_bare(symbol), day), ()))

    def rows_for(self, symbol: str, day: str) -> list[OfficialRow]:
        return list(self._rows.get((_bare(symbol), day), ()))


# ---------------------------------------------------------------- result
@dataclass
class ReconciliationResult:
    symbol: str
    session_date: str
    outcome: str
    violations: list[dict[str, Any]] = field(default_factory=list)
    observed: dict[str, Any] = field(default_factory=dict)
    official: dict[str, Any] = field(default_factory=dict)
    reason: str = ""
    reconciled_at: str | None = None
    bar_availability_ts: str | None = None
    official_available_at: str | None = None
    unchanged: bool = False
    source_refs: dict[str, Any] = field(default_factory=dict)
    tolerances: dict[str, Any] = field(default_factory=dict)
    official_market: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------- pure evaluation
def _minute_offset(bar_start: str, cfg: ReconcileConfig) -> tuple[int | None, bool]:
    dt = datetime.fromisoformat(str(bar_start)).astimezone(TAIPEI)
    minute = dt.hour * 60 + dt.minute
    start = cfg.session_open[0] * 60 + cfg.session_open[1]
    last = cfg.session_last[0] * 60 + cfg.session_last[1]
    if dt.second or dt.microsecond or not start <= minute <= last:
        return None, False
    return minute - start, True


def aggregate_minutes(rows: Sequence[Mapping[str, Any]], cfg: ReconcileConfig) -> dict[str, Any]:
    ordered = sorted(rows, key=lambda r: str(r["bar_start"]))
    offsets: list[int] = []
    outside: list[str] = []
    for row in ordered:
        offset, ok = _minute_offset(row["bar_start"], cfg)
        (offsets if ok else outside).append(offset if ok else str(row["bar_start"]))  # type: ignore[arg-type]
    present = set(offsets)
    longest = run = 0
    for i in range(cfg.expected_bars):
        run = 0 if i in present else run + 1
        longest = max(longest, run)
    regular = [r for r in ordered if _minute_offset(r["bar_start"], cfg)[1]]
    agg: dict[str, Any] = {
        "bar_count": len(present), "expected_bars": cfg.expected_bars,
        "coverage": (Decimal(len(present)) / Decimal(cfg.expected_bars)),
        "longest_missing_run": longest, "outside_session": outside,
    }
    if regular:
        values = [[_dec(r.get(k)) for k in (*PRICE_FIELDS, "volume")] for r in regular]
        if any(v is None for row in values for v in row):
            agg["malformed"] = True
        else:
            agg.update(
                open=values[0][0], close=values[-1][3],
                high=max(v[1] for v in values), low=min(v[2] for v in values),
                raw_volume=sum((v[4] for v in values), Decimal(0)),
            )
            agg["volume"] = agg["raw_volume"] * cfg.volume_unit_factor
    return agg


def _fmt(value: Any) -> Any:
    return str(value) if isinstance(value, Decimal) else value


def _trading_days_elapsed(session_date: str, now: datetime) -> int:
    """Count governed TW trading days strictly after ``session_date`` up to ``now`` in Asia/Taipei."""
    from services.execution.lean_runtime.instrument_candidates import is_trading_day

    sess = date.fromisoformat(session_date)
    as_of = now.astimezone(TAIPEI).date()
    if as_of <= sess:
        return 0
    elapsed = 0
    cur = sess + timedelta(days=1)
    while cur <= as_of:
        if is_trading_day(cur):
            elapsed += 1
        cur += timedelta(days=1)
    return elapsed


def volume_basis(
    official: OfficialRow,
    components: Sequence[VolumeComponent],
    cfg: ReconcileConfig,
    now: datetime,
    *,
    closing_reports: Sequence[ClosingReportRow] = (),
    requested_symbol: str | None = None,
    lookback_trading_days: int | None = None,
) -> dict[str, Any]:
    """Comparable regular-session volume (shares), evidence-bound.

    When ``cfg.uses_closing_report_basis(official.date)`` is True (operator decision
    2026-12-22), minute volume is compared against the close-capture provisional
    row (``bundle_run_id`` matching ``close-<session_date>-<HHMM>`` with date equal to
    ``session_date``, and ``captured_at`` on ``session_date`` in Asia/Taipei) of the same
    symbol and venue with ``available_at <= now``. Non-close-capture rows (evening
    ``run-<date>T12xxxxZ``, ``backfill-...``, ``postclose-...``, wrong-date ``close-*``,
    missing, or malformed ``bundle_run_id``) are ignored: neither used nor counted as
    conflicts.

    Multiple available close-capture rows (``available_at <= now``): every available
    close-capture row must pass provisional/market/validity checks; if all agree on
    volume, select deterministically by ``min`` over ``(effective_available_at,
    captured_at, bundle_run_id, line_sha256, path, line)`` (order-independent); if any
    two available close-capture rows disagree on volume, fail closed with
    ``closing_report_conflict``.

    Missing close-capture rows stay ``pending`` within the bounded lookback
    (``closing_report_missing_within_lookback`` / ``closing_report_not_yet_available``)
    and then become ``unavailable`` (``closing_report_missing``); the official total and
    evening collector rows are NEVER used as fallbacks.

    A close-capture volume that is not a whole number of board lots includes non-regular
    volume. The comparison then uses the component rule below (official total minus every
    category), keeping the close-capture evidence, and stays ``pending`` until it is complete.

    Otherwise (legacy / pre-effective dates):
    * no component evidence at all -> legacy basis: the full official total (raw volume kept).
    * any component evidence -> every configured category must be present exactly once, with the
      same stock/date/market, a supported unit, a non-negative amount and a known availability;
      otherwise ``status='unavailable'`` (never infer a missing category as zero).
    ``status='pending'`` when a component is not yet available at ``now``.
    """
    if cfg.uses_closing_report_basis(official.date):
        effective_lookback = (
            cfg.closing_report_lookback_trading_days
            if lookback_trading_days is None
            else int(lookback_trading_days)
        )
        within_lookback = _trading_days_elapsed(official.date, now) < effective_lookback
        out_cr: dict[str, Any] = {
            "basis": BASIS_CLOSING_REPORT,
            "official_total_volume": str(official.volume),
            "closing_report_provisional": True,
            "closing_report_official": False,
            "components": [],
            "status": "unavailable",
            "volume": None,
        }
        official_market = _normalize_market(official.market)
        req_market = _venue_market(requested_symbol) if requested_symbol else None
        if (
            official_market is None
            or (req_market is not None and req_market != official_market)
        ):
            out_cr["reason"] = "closing_report_market_mismatch"
            return out_cr
        target_bare = _bare(official.symbol)
        matched = [
            cr for cr in closing_reports
            if _bare(cr.symbol) == target_bare and cr.date == official.date
        ]
        future_rows: list[tuple[ClosingReportRow, datetime, datetime, str]] = []
        unknown_rows: list[ClosingReportRow] = []
        available_rows: list[tuple[ClosingReportRow, datetime, datetime, str]] = []
        for cr in matched:
            ref_run_id = cr.ref.get("bundle_run_id") if isinstance(cr.ref, Mapping) else None
            if cr.bundle_run_id is not None and ref_run_id is not None and cr.bundle_run_id != ref_run_id:
                continue
            row_run_id = cr.bundle_run_id if cr.bundle_run_id is not None else ref_run_id
            if not is_close_capture_bundle_run_id(row_run_id, official.date):
                continue
            if (
                cr.captured_at is None
                or cr.available_at is None
                or cr.captured_at.tzinfo is None
                or cr.available_at.tzinfo is None
            ):
                unknown_rows.append(cr)
                continue
            cap_utc = cr.captured_at.astimezone(timezone.utc)
            avail_utc = cr.available_at.astimezone(timezone.utc)
            if cap_utc.astimezone(TAIPEI).date().isoformat() != official.date:
                # Ignore captures not taken on the session date in Asia/Taipei (e.g. later backfill-D).
                continue
            eff_avail = max(avail_utc, cap_utc)
            if eff_avail > now:
                future_rows.append((cr, cap_utc, eff_avail, row_run_id))
            else:
                available_rows.append((cr, cap_utc, eff_avail, row_run_id))
        if not available_rows:
            if unknown_rows:
                out_cr["reason"] = "closing_report_availability_unknown"
                return out_cr
            if within_lookback:
                out_cr.update(
                    status="pending",
                    reason=(
                        "closing_report_not_yet_available"
                        if future_rows
                        else "closing_report_missing_within_lookback"
                    ),
                )
                return out_cr
            out_cr["reason"] = "closing_report_missing"
            return out_cr
        for cr, _cap_utc, _eff_avail, _run_id in available_rows:
            if cr.provisional is not True or cr.official is not False:
                out_cr["reason"] = "closing_report_invalid"
                return out_cr
            if (
                cr.identity_conflict
                or cr.market != official_market
                or set(cr.market_claims) != {official_market}
            ):
                out_cr["reason"] = "closing_report_market_mismatch"
                return out_cr
            if cr.volume < 0:
                out_cr["reason"] = "closing_report_invalid"
                return out_cr
        if len({cr.volume for cr, _c, _a, _rid in available_rows}) > 1:
            out_cr["reason"] = "closing_report_conflict"
            return out_cr
        chosen, chosen_cap, chosen_avail, chosen_run_id = min(
            available_rows,
            key=lambda item: (
                item[2],
                item[1],
                str(item[3]),
                str(item[0].ref.get("line_sha256") or ""),
                str(item[0].ref.get("path") or ""),
                -1 if item[0].ref.get("line") is None else int(item[0].ref["line"]),
            ),
        )
        chosen_ref = dict(chosen.ref)
        chosen_ref["bundle_run_id"] = chosen_run_id
        evidence = {
            "closing_report_volume": str(chosen.volume),
            "closing_report_market": chosen.market,
            "closing_report_captured_at": _iso(chosen_cap),
            "closing_report_available_at": _iso(chosen_avail),
            "closing_report_ref": chosen_ref,
        }
        if chosen.volume % SHARES_PER_LOT == 0:
            out_cr.update(status="ok", volume=chosen.volume, comparable_volume=str(chosen.volume), **evidence)
            return out_cr
        # Not whole board lots: the close capture includes non-regular volume, so it is not
        # comparable with the minute sum. Missing or unusable components stay pending, because a
        # quarantine for them could never be re-judged.
        out = _component_volume_basis(official, components, cfg, now)
        if out["status"] == "ok" and out["basis"] == BASIS_OFFICIAL_MINUS_COMPONENTS:
            out.update(closing_report_provisional=True, closing_report_official=False, **evidence)
            return out
        reason = out.get("reason") or "official_volume_components_missing"
        out.update(basis=BASIS_OFFICIAL_MINUS_COMPONENTS, status="pending", reason=reason, volume=None)
        return out

    return _component_volume_basis(official, components, cfg, now)


def _component_volume_basis(
    official: OfficialRow, components: Sequence[VolumeComponent], cfg: ReconcileConfig, now: datetime
) -> dict[str, Any]:
    """Official total, minus the non-regular categories when component evidence exists."""
    out: dict[str, Any] = {"official_total_volume": str(official.volume), "components": [],
                           "basis": BASIS_OFFICIAL_TOTAL, "status": "ok", "volume": official.volume}
    if not components:
        return out
    need = set(cfg.volume_component_categories)
    official_market = _normalize_market(official.market)
    problems: list[str] = []
    seen: dict[str, VolumeComponent] = {}
    for c in components:
        identity_ok = _bare(c.symbol) == _bare(official.symbol) and c.date == official.date
        if not identity_ok:
            problems.append("component_stock_or_date_mismatch")
        comp_venue = _venue_market(c.symbol)
        comp_market = _normalize_market(c.market)
        market_ok = (
            comp_market is not None
            and official_market is not None
            and comp_market == official_market
            and (comp_venue is None or comp_venue == comp_market)
        )
        if not market_ok:
            problems.append("component_market_unbound_or_mismatch")
        out["components"].append({
            "category": c.category,
            "shares": None if c.shares is None else str(c.shares),
            "unit": c.unit,
            "market": comp_market if (identity_ok and market_ok) else c.market,
            "ref": dict(c.ref),
            "available_at": None if c.available_at is None else _iso(c.available_at),
        })
        if c.shares is None:
            problems.append("component_unit_or_amount_unsupported")
        elif c.shares < 0:
            problems.append("component_negative")
        if c.category not in need:
            problems.append("component_category_unsupported")
        elif c.category in seen:
            problems.append("component_category_duplicate")
        seen[c.category] = c
    problems += [f"component_category_missing:{k}" for k in sorted(need - set(seen))]
    if not problems and any(c.available_at is None for c in components):
        problems.append("component_availability_unknown")
    if problems:
        out.update(status="unavailable", reason=",".join(sorted(set(problems))), volume=None)
        return out
    if any(c.available_at > now for c in components):  # type: ignore[operator]
        out.update(status="pending", reason="official_volume_component_not_yet_available", volume=None)
        return out
    total = sum((c.shares for c in components), Decimal(0))  # type: ignore[misc]
    comparable = official.volume - total
    if comparable < 0:
        out.update(status="unavailable", reason="components_exceed_official_total", volume=None)
        return out
    out.update(basis=BASIS_OFFICIAL_MINUS_COMPONENTS, volume=comparable,
               non_regular_total=str(total), comparable_volume=str(comparable),
               component_available_at=_iso(max(c.available_at for c in components)))  # type: ignore[type-var]
    return out



def _basis_ref(basis: Mapping[str, Any]) -> dict[str, Any]:
    """JSON-safe copy for source_refs (drops the Decimal working value)."""
    return {k: v for k, v in basis.items() if k != "volume"}


def evaluate_aggregate(agg: Mapping[str, Any], official: OfficialRow, cfg: ReconcileConfig,
                       basis: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
    """Return the list of violations (empty = pass). Pure; no I/O."""
    out: list[dict[str, Any]] = []
    if agg.get("malformed") or "open" not in agg:
        return [{"field": "bars", "observed": None, "official": None, "tolerance": None,
                 "reason": "no_usable_regular_session_bars"}]
    if agg["outside_session"]:
        out.append({"field": "session_shape", "observed": list(agg["outside_session"])[:20],
                    "official": None, "tolerance": "regular 09:00-13:30 only",
                    "reason": "bars_outside_regular_session_in_store"})
    tick = cfg.tick_size(official.close)
    for name in PRICE_FIELDS:
        obs, off = agg[name], getattr(official, name)
        tol = max(tick * cfg.price_tolerance_ticks, abs(off) * cfg.price_tolerance_pct)
        if abs(obs - off) > tol:
            out.append({"field": name, "observed": str(obs), "official": str(off),
                        "tolerance": f"max({cfg.price_tolerance_ticks} tick={tick}, {cfg.price_tolerance_pct * 100}%)={tol}",
                        "reason": "price_outside_tolerance"})
    basis = basis or {"status": "ok", "volume": official.volume, "basis": BASIS_OFFICIAL_TOTAL}
    if basis["status"] != "ok":
        if basis.get("basis") == BASIS_CLOSING_REPORT:
            out.append({"field": "volume", "observed": str(agg["volume"]), "official": str(official.volume),
                        "basis": BASIS_CLOSING_REPORT, "tolerance": None,
                        "reason": str(basis.get("reason") or "closing_report_missing")})
        else:
            out.append({"field": "volume", "observed": str(agg["volume"]), "official": str(official.volume),
                        "tolerance": None, "reason": "volume_basis_unavailable", "basis_reason": basis.get("reason")})
        off_v = None
    else:
        off_v = basis["volume"]
    obs_v = agg["volume"]
    if off_v is None:
        vol_bad = False
        rel: Decimal | None = None
    elif off_v == 0:
        vol_bad = obs_v != 0
        rel: Decimal | None = None
    else:
        rel = abs(obs_v - off_v) / off_v
        vol_bad = rel > cfg.volume_tolerance_pct
    if vol_bad:
        if basis.get("basis") == BASIS_CLOSING_REPORT:
            out.append({"field": "volume", "observed": str(obs_v), "official": str(official.volume),
                        "closing_report": str(off_v), "basis": BASIS_CLOSING_REPORT,
                        "official_total_volume": str(official.volume),
                        "tolerance": f"{cfg.volume_tolerance_pct * 100}% (unit_factor={cfg.volume_unit_factor}, "
                                     f"{cfg.volume_unit_status})",
                        "relative_error": None if rel is None else str(rel),
                        "reason": "volume_outside_tolerance"})
        else:
            out.append({"field": "volume", "observed": str(obs_v), "official": str(off_v),
                        "basis": basis["basis"], "official_total_volume": str(official.volume),
                        "tolerance": f"{cfg.volume_tolerance_pct * 100}% (unit_factor={cfg.volume_unit_factor}, "
                                     f"{cfg.volume_unit_status})",
                        "relative_error": None if rel is None else str(rel),
                        "reason": "volume_outside_tolerance"})
    if agg["coverage"] < cfg.min_coverage:
        out.append({"field": "coverage", "observed": f"{agg['bar_count']}/{agg['expected_bars']}",
                    "official": None, "tolerance": f">={cfg.min_coverage * 100}%", "reason": "coverage_below_minimum"})
    if agg["longest_missing_run"] > cfg.max_gap_minutes:
        out.append({"field": "gap", "observed": agg["longest_missing_run"], "official": None,
                    "tolerance": f"<={cfg.max_gap_minutes} consecutive minutes", "reason": "gap_too_long"})
    return out


# ---------------------------------------------------------------- sidecar records
def record_path(store: IntradayStore, symbol: str, day: str) -> Path:
    return store.root / RECONCILED_DIR / _safe_date(day) / f"{_safe_symbol(symbol)}.json"


def _readmit_rows_path(store: IntradayStore, symbol: str, day: str) -> Path:
    return store.root / RECONCILED_DIR / _safe_date(day) / f"{_safe_symbol(symbol)}.readmitted.jsonl.gz"


def _is_rejudged_record(rec: Mapping[str, Any] | None) -> bool:
    return (
        isinstance(rec, Mapping)
        and rec.get("kind") == "readmitted"
        and rec.get("resolution") == REJUDGE_RESOLUTION
    )


def _is_rejudgement_failed_record(rec: Mapping[str, Any] | None) -> bool:
    return (
        isinstance(rec, Mapping)
        and rec.get("kind") == KIND_REJUDGEMENT_FAILED
        and rec.get("resolution") == REJUDGE_FAIL_RESOLUTION
    )


def _write_rejudgement_failed_record(
    store: IntradayStore,
    res: ReconciliationResult,
    *,
    q_at_str: str,
    res_entry: Mapping[str, Any],
    res_entry_sha: str,
    cfg: ReconcileConfig,
    now: datetime,
) -> None:
    """Persist one atomic non-passing re-judgement record in the existing reconciled store."""
    record = {
        "schema_version": RECORD_SCHEMA,
        "kind": KIND_REJUDGEMENT_FAILED,
        "symbol": res.symbol,
        "session_date": res.session_date,
        "outcome": res.outcome,
        "reason": res.reason,
        "resolution": REJUDGE_FAIL_RESOLUTION,
        "checked_at": _iso(now),
        "reconciled_at": None,
        "bar_availability_ts": None,
        "waived": False,
        "replication_eligible": False,
        "config_hash": cfg.config_hash,
        "tolerances": res.tolerances,
        "observed": res.observed,
        "official": res.official,
        "violations": res.violations,
        "source_refs": res.source_refs,
        "quarantine_quarantined_at": q_at_str,
        "quarantine_resolution": dict(res_entry),
        "quarantine_resolution_sha256": res_entry_sha,
    }
    _atomic_write(record_path(store, res.symbol, res.session_date), (_canonical(record) + "\n").encode("utf-8"))


def read_record(store: IntradayStore, symbol: str, day: str) -> dict[str, Any] | None:
    path = record_path(store, symbol, day)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise IntradayStoreError(f"unreadable reconciliation record: {path}") from exc


def _file_sha(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None


def _availability(rows: Sequence[Mapping[str, Any]], fetched: datetime, reconciled: datetime) -> str:
    """max(bar_end, fetched_at, reconciled_at): the time the day was really obtainable."""
    ends = [t for t in (_parse_ts(r.get("bar_end")) for r in rows) if t]
    return _iso(max([*ends, fetched, reconciled]))


def _fetched_at(rows: Sequence[Mapping[str, Any]], manifest_entry: Mapping[str, Any]) -> datetime | None:
    stamps = [t for t in (_parse_ts(r.get("fetched_at")) for r in rows) if t]
    return max(stamps) if stamps else _parse_ts(manifest_entry.get("stored_at"))


def _recovery_state(store: IntradayStore, symbol: str, day: str) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """(sidecar, quarantine record) iff the sidecar is bound to the *current, resolved*
    quarantine generation. Unresolved, reopened or interrupted-resolution -> None (fail closed)."""
    rec = read_record(store, symbol, day)
    if not rec or rec.get("kind") not in ("readmitted", "waived"):
        return None
    qpath = store.quarantine_path(symbol, day)
    try:
        qrec = json.loads(qpath.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if _is_rejudged_record(rec):
        if qrec.get("resolved_at") is not None or qrec.get("waived") is True:
            return None
        q_sha = _file_sha(qpath)
        if not q_sha:
            return None
        entry = rec.get("quarantine_resolution")
        if not isinstance(entry, Mapping):
            return None
        if (
            entry.get("schema_version") != QUARANTINE_RESOLUTION_SCHEMA
            or entry.get("symbol") != symbol
            or entry.get("session_date") != day
            or entry.get("waived") is not False
            or entry.get("resolution") != REJUDGE_RESOLUTION
            or entry.get("quarantined_at") != qrec.get("quarantined_at")
            or entry.get("quarantined_at") != rec.get("quarantine_quarantined_at")
            or entry.get("quarantine_sha256") != q_sha
            or not entry.get("resolved_at")
            or entry.get("resolved_at") != rec.get("quarantine_resolved_at")
            or entry.get("shard_sha256") != rec.get("shard_sha256")
            or _sha256(_canonical(dict(entry))) != rec.get("quarantine_resolution_sha256")
        ):
            return None
        return rec, qrec
    resolved = qrec.get("resolved_at")
    if not resolved or rec.get("quarantine_resolved_at") != resolved:
        return None
    if rec.get("quarantine_quarantined_at") != qrec.get("quarantined_at"):
        return None
    if bool(qrec.get("waived")) != (rec.get("kind") == "waived"):
        return None
    return rec, qrec


def _bind_recovery(store: IntradayStore, symbol: str, day: str, qrec: Mapping[str, Any]) -> None:
    """Bind the sidecar to the quarantine generation that has just been resolved."""
    path = record_path(store, symbol, day)
    rec = json.loads(path.read_text(encoding="utf-8"))
    rec["quarantine_resolved_at"] = qrec.get("resolved_at")
    rec["quarantine_quarantined_at"] = qrec.get("quarantined_at")
    _atomic_write(path, (_canonical(rec) + "\n").encode("utf-8"))


def _pending(store: IntradayStore, res: ReconciliationResult, write: bool, reason: str,
             *, drop_record: bool) -> ReconciliationResult:
    """Pending outcome; a write run withdraws any earlier pass so it cannot stay loader-visible."""
    res.outcome, res.reason = OUTCOME_PENDING, reason
    if write and drop_record:
        stale = record_path(store, res.symbol, res.session_date)
        if stale.exists():
            rec = read_record(store, res.symbol, res.session_date)
            if rec and rec.get("kind") == "readmitted":
                # The quarantine generation is already resolved, so a refetch can never
                # re-run. Keep the bound sidecar but withhold it: the loader stays closed
                # and the next reconcile with official data present can re-pass it.
                if not rec.get("withheld"):
                    rec["withheld"] = True
                    rec["withheld_reason"] = reason
                    _atomic_write(stale, (_canonical(rec) + "\n").encode("utf-8"))
            else:
                stale.unlink()
    return res


# ---------------------------------------------------------------- reconcile
MAX_OFFICIAL_ROW_REFS = 8


@dataclass(frozen=True)
class _OfficialResolution:
    row: OfficialRow | None
    reason: str = ""
    official: dict[str, Any] = field(default_factory=dict)
    source_refs: dict[str, Any] = field(default_factory=dict)


def _select_conflict_indices(
    off_rows: Sequence[OfficialRow], *, limit: int = MAX_OFFICIAL_ROW_REFS
) -> list[int]:
    """Select up to ``limit`` row indices retaining witnesses for all conflicting markets/OHLCVs."""
    if len(off_rows) <= limit:
        return list(range(len(off_rows)))
    selected: list[int] = []
    seen_indices: set[int] = set()

    def _add(idx: int) -> None:
        if idx not in seen_indices and len(selected) < limit:
            seen_indices.add(idx)
            selected.append(idx)

    market_first: dict[str, int] = {}
    for idx, row in enumerate(off_rows):
        for mkt in sorted(_row_conflict_markets(row)):
            market_first.setdefault(mkt, idx)
    for mkt in sorted(market_first):
        _add(market_first[mkt])

    if any(r.identity_conflict for r in off_rows):
        first_id_conflict = next(i for i, r in enumerate(off_rows) if r.identity_conflict)
        _add(first_id_conflict)
        first_clean = next((i for i, r in enumerate(off_rows) if not r.identity_conflict), None)
        if first_clean is not None:
            _add(first_clean)

    seen_ohlcv = {off_rows[idx].ohlcv() for idx in selected}
    for idx, row in enumerate(off_rows):
        ohlcv = row.ohlcv()
        if ohlcv not in seen_ohlcv:
            seen_ohlcv.add(ohlcv)
            _add(idx)
            if len(selected) >= limit:
                break

    for idx in range(len(off_rows)):
        _add(idx)
        if len(selected) >= limit:
            break

    return sorted(selected)


def _resolve_official_row(sym: str, off_rows: Sequence[OfficialRow]) -> _OfficialResolution:
    """Resolve official rows for one symbol-day without picking off_rows[0] across conflicts.

    Rejects OHLCV disagreements and any cross-market/venue identity conflict (across rows,
    within a single row's fields, or against an explicitly venue-qualified target symbol).
    Missing/coarse market info stays None (never guessed). Legal same-market duplicates and
    existing aliases resolve deterministically with order-independent market and availability.
    """
    distinct_ohlcv = {r.ohlcv() for r in off_rows}
    ohlcv_conflict = len(distinct_ohlcv) > 1
    row_markets: set[str] = set()
    conflict_row_markets: set[str] = set()
    for r in off_rows:
        row_markets.update(_row_markets(r))
        conflict_row_markets.update(_row_conflict_markets(r))
    requested_market = _venue_market(sym)
    claimed_markets = set(conflict_row_markets)
    if requested_market is not None and conflict_row_markets:
        claimed_markets.add(requested_market)
    market_conflict = len(claimed_markets) > 1
    identity_conflict = any(r.identity_conflict for r in off_rows)
    if ohlcv_conflict or market_conflict or identity_conflict:
        if ohlcv_conflict and market_conflict:
            reason = "conflicting_official_rows_and_markets"
        elif ohlcv_conflict and identity_conflict:
            reason = "conflicting_official_rows_and_symbol_identity"
        elif market_conflict and identity_conflict:
            reason = "conflicting_official_markets_and_symbol_identity"
        elif market_conflict:
            reason = "conflicting_official_markets"
        elif identity_conflict:
            reason = "conflicting_official_symbol_identity"
        else:
            reason = "conflicting_official_rows"
        all_rows = [[str(v) for v in o.ohlcv()] for o in off_rows]
        all_refs = [dict(o.ref) for o in off_rows]
        selected = _select_conflict_indices(off_rows, limit=MAX_OFFICIAL_ROW_REFS)
        official_detail: dict[str, Any] = {"rows": [all_rows[i] for i in selected]}
        if market_conflict:
            official_detail["markets"] = sorted(claimed_markets)
        if identity_conflict:
            official_detail["symbol_identity_conflict"] = True
        refs: dict[str, Any] = {"official": [all_refs[i] for i in selected]}
        if len(off_rows) > MAX_OFFICIAL_ROW_REFS:
            official_detail["rows_total"] = len(off_rows)
            official_detail["rows_sha256"] = _sha256(_canonical(all_rows))
            refs["official_rows_total"] = len(all_refs)
            refs["official_rows_sha256"] = _sha256(_canonical(all_refs))
        return _OfficialResolution(
            row=None,
            reason=reason,
            official=official_detail,
            source_refs=refs,
        )
    resolved_market = next(iter(row_markets)) if len(row_markets) == 1 else None
    if any(r.available_at is None for r in off_rows):
        effective_available_at = None
    else:
        effective_available_at = max(r.available_at for r in off_rows)  # type: ignore[type-var]

    def _order_key(r: OfficialRow) -> tuple[int, str, str, int, str]:
        return (
            0 if _row_markets(r) else 1,
            str(r.ref.get("line_sha256") or ""),
            str(r.ref.get("path") or ""),
            -1 if r.ref.get("line") is None else int(r.ref["line"]),
            r.symbol,
        )

    chosen_idx = 0 if len(off_rows) == 1 else min(range(len(off_rows)), key=lambda i: _order_key(off_rows[i]))
    chosen = off_rows[chosen_idx]
    if chosen.market != resolved_market or chosen.available_at != effective_available_at:
        chosen = replace(chosen, market=resolved_market, available_at=effective_available_at)
    refs: dict[str, Any] = {"official": dict(chosen.ref)}
    if len(off_rows) > 1:
        all_refs = [dict(o.ref) for o in off_rows]
        if len(all_refs) <= MAX_OFFICIAL_ROW_REFS:
            refs["official_rows"] = all_refs
        else:
            selected_indices = (
                list(range(MAX_OFFICIAL_ROW_REFS))
                if chosen_idx < MAX_OFFICIAL_ROW_REFS
                else [*range(MAX_OFFICIAL_ROW_REFS - 1), chosen_idx]
            )
            refs["official_rows"] = [all_refs[i] for i in selected_indices]
            refs["official_rows_total"] = len(all_refs)
            refs["official_rows_sha256"] = _sha256(_canonical(all_refs))
    return _OfficialResolution(row=chosen, source_refs=refs)


def reconcile_symbol_day(
    store: IntradayStore,
    official: OfficialDaily,
    symbol: str,
    session_date: str,
    cfg: ReconcileConfig,
    *,
    clock: Callable[[], datetime] = _utc_now,
    write: bool = True,
    lookback_trading_days: int | None = None,
) -> ReconciliationResult:
    """Reconcile one symbol-day. ``write=False`` is the read-only (report) mode."""
    sym, day = _safe_symbol(symbol), _safe_date(session_date)
    res = ReconciliationResult(sym, day, OUTCOME_NOT_APPLICABLE, tolerances=cfg.tolerances())
    manifest = store.read_manifest(day) or {}
    entry = (manifest.get("symbols") or {}).get(sym)
    status = None if entry is None else str(entry.get("status"))
    off_rows = official.rows_for(sym, day)

    recovered: tuple[dict[str, Any], dict[str, Any]] | None = None
    if status == STATUS_QUARANTINED:
        recovered = _recovery_state(store, sym, day)
        if recovered is None or recovered[0].get("kind") != "readmitted":
            res.outcome, res.reason = OUTCOME_ALREADY_QUARANTINED, str((entry or {}).get("reason") or "")
            return res
        rec_rows_path = (
            store.shard_path(sym, day)
            if _is_rejudged_record(recovered[0])
            else _readmit_rows_path(store, sym, day)
        )
        if _file_sha(rec_rows_path) != recovered[0].get("shard_sha256"):
            res.outcome, res.reason = OUTCOME_ALREADY_QUARANTINED, str((entry or {}).get("reason") or "")
            return res
    elif status != STATUS_ACCEPTED:
        if off_rows:
            res.outcome, res.reason = OUTCOME_MINUTE_MISSING, f"minute_status_{status or 'absent'}"
        return res

    now = clock()
    if not off_rows:
        if day not in official.dates_present:
            return _pending(store, res, write, "official_partition_not_available", drop_record=True)
        res.outcome, res.reason = OUTCOME_NO_OFFICIAL, "no_official_row_for_symbol_day"
        return _quarantine(store, res, write, now)
    resolved = _resolve_official_row(sym, off_rows)
    if resolved.row is None:
        res.outcome, res.reason = OUTCOME_CONFLICT, resolved.reason
        res.official = resolved.official
        res.source_refs = resolved.source_refs
        return _quarantine(store, res, write, now)

    row = resolved.row
    res.official_available_at = None if row.available_at is None else _iso(row.available_at)
    res.official_market = row.market
    res.official = {k: str(getattr(row, k)) for k in (*PRICE_FIELDS, "volume")}
    if row.available_at is None or row.available_at > now:
        return _pending(store, res, write, "official_row_not_yet_available", drop_record=True)
    basis = volume_basis(
        row,
        official.components_for(sym, day),
        cfg,
        now,
        closing_reports=official.closing_reports_for(sym, day),
        requested_symbol=sym,
        lookback_trading_days=lookback_trading_days,
    )
    if basis["status"] == "pending":
        return _pending(store, res, write, basis["reason"], drop_record=True)

    rejudge_refs: dict[str, Any] = {}
    if recovered is not None:
        rec0 = recovered[0]
        kind = "readmitted"
        is_rejudged = _is_rejudged_record(rec0)
        rec_rows_path = store.shard_path(sym, day) if is_rejudged else _readmit_rows_path(store, sym, day)
        rows = _read_gz_lines(rec_rows_path)
        shard_hash, content_hash = rec0.get("shard_sha256"), rec0.get("content_hash")
        fetched = _parse_ts(rec0.get("fetched_at"))
        minute_ref = {"readmitted_rows_sha256": shard_hash, "row_count": len(rows)}
        extra = {k: rec0.get(k) for k in ("quarantine_resolved_at", "quarantine_quarantined_at")}
        if is_rejudged:
            extra["resolution"] = rec0.get("resolution")
            extra["quarantine_resolution"] = rec0.get("quarantine_resolution")
            extra["quarantine_resolution_sha256"] = rec0.get("quarantine_resolution_sha256")
            prior_srefs = rec0.get("source_refs") or {}
            if prior_srefs.get("quarantine_reason") is not None:
                rejudge_refs["quarantine_reason"] = prior_srefs["quarantine_reason"]
            if prior_srefs.get("quarantine_resolution") is not None:
                rejudge_refs["quarantine_resolution"] = prior_srefs["quarantine_resolution"]
    else:
        kind = "reconciled"
        rows = store.read_rows(sym, day)
        shard_hash, content_hash = entry.get("shard_sha256"), entry.get("content_hash")
        fetched = _fetched_at(rows, entry)
        minute_ref = {"shard_sha256": shard_hash, "content_hash": content_hash,
                      "raw_response_hash": entry.get("raw_response_hash"), "row_count": entry.get("row_count")}
        extra = None
    agg = aggregate_minutes(rows, cfg)
    res.observed = {k: _fmt(agg.get(k)) for k in (*PRICE_FIELDS, "volume", "raw_volume", "bar_count",
                                                  "coverage", "longest_missing_run")}
    res.source_refs = {**resolved.source_refs, "minute": minute_ref, "volume_basis": _basis_ref(basis), **rejudge_refs}
    res.violations = evaluate_aggregate(agg, row, cfg, basis)
    if res.violations:
        res.outcome, res.reason = OUTCOME_FAIL, ",".join(sorted({v["reason"] for v in res.violations}))
        return _quarantine(store, res, write, now)

    if fetched is None:
        return _pending(store, res, write, "fetched_at_unknown", drop_record=True)
    prior = read_record(store, sym, day)
    prior_refs = (prior.get("source_refs") or {}) if isinstance(prior, Mapping) else {}
    prior_reconciled = _parse_ts(prior.get("reconciled_at")) if isinstance(prior, Mapping) else None
    if (prior and not prior.get("withheld") and prior.get("kind") == kind and prior.get("shard_sha256") == shard_hash
            and prior.get("official_row_hash") == row.ref.get("line_sha256")
            and prior.get("official_available_at") == res.official_available_at
            and prior_reconciled is not None and prior_reconciled >= row.available_at
            and prior_refs.get("official") == json.loads(_canonical(res.source_refs["official"]))
            and prior_refs.get("official_rows") == json.loads(_canonical(res.source_refs.get("official_rows")))
            and prior_refs.get("official_rows_total") == res.source_refs.get("official_rows_total")
            and prior_refs.get("official_rows_sha256") == res.source_refs.get("official_rows_sha256")
            and prior_refs.get("volume_basis") == json.loads(_canonical(_basis_ref(basis)))
            and prior.get("config_hash") == cfg.config_hash):
        res.outcome, res.unchanged = OUTCOME_PASS, True
        res.reconciled_at, res.bar_availability_ts = prior["reconciled_at"], prior["bar_availability_ts"]
        return res
    reconciled = max(
        now,
        fetched,
        row.available_at,
        *([_parse_ts(basis["component_available_at"])] if "component_available_at" in basis else []),
        *([_parse_ts(basis["closing_report_available_at"])] if "closing_report_available_at" in basis else []),
    )
    res.outcome = OUTCOME_PASS
    res.reconciled_at = _iso(reconciled)
    res.bar_availability_ts = _availability(rows, fetched, reconciled)
    if write:
        _write_record(store, res, kind=kind, shard_sha256=shard_hash, content_hash=content_hash,
                      row_count=len(rows), official_row_hash=row.ref.get("line_sha256"), cfg=cfg,
                      fetched=fetched, extra=extra)
    return res


def _write_record(store: IntradayStore, res: ReconciliationResult, *, kind: str, shard_sha256: Any,
                  content_hash: Any, row_count: int, official_row_hash: Any, cfg: ReconcileConfig,
                  fetched: datetime | None, extra: Mapping[str, Any] | None = None) -> None:
    record = {
        "schema_version": RECORD_SCHEMA, "kind": kind, "symbol": res.symbol, "session_date": res.session_date,
        "outcome": res.outcome, "reconciled_at": res.reconciled_at, "bar_availability_ts": res.bar_availability_ts,
        "fetched_at": None if fetched is None else _iso(fetched),
        "official_available_at": res.official_available_at, "shard_sha256": shard_sha256,
        "content_hash": content_hash, "row_count": row_count, "official_row_hash": official_row_hash,
        "config_hash": cfg.config_hash, "tolerances": res.tolerances, "observed": res.observed,
        "official": res.official, "source_refs": res.source_refs,
        "waived": kind == "waived", "replication_eligible": kind != "waived", **dict(extra or {}),
    }
    _atomic_write(record_path(store, res.symbol, res.session_date), (_canonical(record) + "\n").encode("utf-8"))


def _quarantine(store: IntradayStore, res: ReconciliationResult, write: bool, now: datetime) -> ReconciliationResult:
    res.reconciled_at = None
    if write:
        store.quarantine_symbol_day(
            res.symbol, res.session_date, reason=f"reconciliation_{res.outcome}",
            detail={"outcome": res.outcome, "reason": res.reason, "violations": res.violations,
                    "observed": res.observed, "official": res.official, "tolerances": res.tolerances,
                    "source_refs": res.source_refs, "checked_at": _iso(now)},
        )
        stale = record_path(store, res.symbol, res.session_date)
        if stale.exists():
            stale.unlink()  # a day that now fails must not stay visible through an old pass record
    return res


def reconcile_day(
    store: IntradayStore, official: OfficialDaily, session_date: str, cfg: ReconcileConfig, *,
    symbols: Sequence[str] | None = None, clock: Callable[[], datetime] = _utc_now, write: bool = True,
    snapshot_store: Any | None = None, projection_report: dict[str, Any] | None = None,
    lookback_trading_days: int | None = None,
) -> list[ReconciliationResult]:
    """Reconcile one session.

    With ``snapshot_store`` (a ``LatestMarketSnapshotStore``) and ``write=True``, the run ends by
    projecting this run's ``pass`` days via ``project_reconciled_minute_snapshots`` (SD §9 K4);
    the projection summary is copied into ``projection_report`` when given.
    """
    day = _safe_date(session_date)
    manifest = store.read_manifest(day) or {"symbols": {}}
    names = sorted(symbols if symbols is not None else manifest["symbols"])
    results = [
        reconcile_symbol_day(
            store, official, s, day, cfg, clock=clock, write=write,
            lookback_trading_days=lookback_trading_days,
        )
        for s in names
    ]
    if snapshot_store is not None and write:
        from .intraday_snapshot_projection import project_reconciled_minute_snapshots  # lazy: it imports this module

        report = project_reconciled_minute_snapshots(snapshot_store, results, intraday_store=store)
        if projection_report is not None:
            projection_report.update(report)
    return results


# ---------------------------------------------------------------- recovery paths
# KBar and quarantine writers serialize aware ISO timestamps at microsecond
# precision or coarser. fromisoformat alone normalizes offsets like +00:60
# and truncates sub-microsecond values that could cross the decision boundary.
_RECOVERY_TIMESTAMP = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6}0*)?)?"
    r"(?:Z|[+-]\d{2}:?[0-5]\d)"
)


def _recovery_timestamp(value: Any) -> datetime | None:
    """Require an actual instant, without _parse_ts's daily publish or timezone defaults."""
    if not isinstance(value, str) or not _RECOVERY_TIMESTAMP.fullmatch(value.strip()):
        return None
    try:
        return datetime.fromisoformat(value.strip()).astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _refetch_time(rows: Sequence[Mapping[str, Any]], quarantined_at: datetime | None,
                  now: datetime) -> datetime | None:
    """Return the latest fetch only if every minute was fetched in (quarantined_at, now]."""
    if quarantined_at is None or now.utcoffset() is None:
        return None
    latest = None
    for row in rows:
        stamp = _recovery_timestamp(row.get("fetched_at"))
        if stamp is None or not quarantined_at < stamp <= now:
            return None
        latest = stamp if latest is None else max(latest, stamp)
    return latest


def readmit_after_refetch(
    store: IntradayStore, official: OfficialDaily, symbol: str, session_date: str,
    rows: Sequence[Mapping[str, Any]], cfg: ReconcileConfig, *,
    raw_envelope: Mapping[str, Any] | None = None, clock: Callable[[], datetime] = _utc_now,
) -> ReconciliationResult:
    """Leave quarantine only through a *later* re-fetch that itself reconciles to pass.

    The quarantined shard is untouched; the passing rows are kept in a sidecar and the
    quarantine record is resolved. A refetch that still fails changes nothing.
    """
    sym, day = _safe_symbol(symbol), _safe_date(session_date)
    qpath = store.quarantine_path(sym, day)
    if store.symbol_day_status(sym, day) != STATUS_QUARANTINED or not qpath.exists():
        raise ReconcileError(f"{sym} {day} is not quarantined")
    qrec = json.loads(qpath.read_text(encoding="utf-8"))
    if qrec.get("resolved_at"):
        raise ReconcileError(f"{sym} {day} quarantine already resolved")
    now = clock()
    clean = [dict(row) for row in rows]
    fetched = _refetch_time(clean, _recovery_timestamp(qrec.get("quarantined_at")), now)
    res = ReconciliationResult(sym, day, OUTCOME_NOT_APPLICABLE, tolerances=cfg.tolerances())
    if fetched is None:
        res.outcome, res.reason = OUTCOME_FAIL, "refetch_not_after_quarantine"
        return res
    for r in clean:
        if str(r.get("symbol", "")).upper() != sym or r.get("session_date") != day:
            raise ReconcileError(f"row outside symbol-day {sym} {day}")
    off_rows = official.rows_for(sym, day)
    if not off_rows:
        if day not in official.dates_present:
            res.outcome, res.reason = OUTCOME_PENDING, "official_partition_not_available"
        else:
            res.outcome, res.reason = OUTCOME_NO_OFFICIAL, "no_official_row_for_symbol_day"
        return res
    resolved = _resolve_official_row(sym, off_rows)
    if resolved.row is None:
        res.outcome, res.reason = OUTCOME_CONFLICT, resolved.reason
        res.official = resolved.official
        res.source_refs = resolved.source_refs
        return res
    off = resolved.row
    res.official_available_at = None if off.available_at is None else _iso(off.available_at)
    res.official_market = off.market
    if off.available_at is None or off.available_at > now:
        res.outcome, res.reason = OUTCOME_PENDING, "official_row_not_yet_available"
        return res
    agg = aggregate_minutes(clean, cfg)
    if len({r["bar_start"] for r in clean}) != len(clean):
        res.outcome, res.reason = OUTCOME_FAIL, "duplicate_bar_start_in_refetch"
        return res
    basis = volume_basis(
        off,
        official.components_for(sym, day),
        cfg,
        now,
        closing_reports=official.closing_reports_for(sym, day),
        requested_symbol=sym,
    )
    if basis["status"] == "pending":
        res.outcome, res.reason = OUTCOME_PENDING, basis["reason"]
        return res
    res.violations = evaluate_aggregate(agg, off, cfg, basis)
    res.observed = {k: _fmt(agg.get(k)) for k in (*PRICE_FIELDS, "volume", "bar_count")}
    res.official = {k: str(getattr(off, k)) for k in (*PRICE_FIELDS, "volume")}
    if res.violations:
        res.outcome, res.reason = OUTCOME_FAIL, ",".join(sorted({v["reason"] for v in res.violations}))
        return res
    ordered = sorted(clean, key=lambda r: r["bar_start"])
    if raw_envelope is not None:
        digest = str(raw_envelope.get("response_content_hash") or _sha256(_canonical(raw_envelope)))[:16]
        store._write_raw(sym, day, raw_envelope, path=store.raw_path(sym, day).with_name(f"{sym}.raw.refetch-{digest}.jsonl.gz"))
    payload = _gz_bytes(_canonical(r) for r in ordered)
    _atomic_write(_readmit_rows_path(store, sym, day), payload)
    reconciled = max(
        now,
        fetched,
        off.available_at,
        *([_parse_ts(basis["component_available_at"])] if "component_available_at" in basis else []),
        *([_parse_ts(basis["closing_report_available_at"])] if "closing_report_available_at" in basis else []),
    )
    res.outcome, res.reconciled_at = OUTCOME_PASS, _iso(reconciled)
    res.bar_availability_ts = _availability(ordered, fetched, reconciled)
    res.official_available_at = _iso(off.available_at)
    res.source_refs = {**resolved.source_refs, "volume_basis": _basis_ref(basis),
                       "readmitted_rows_sha256": _sha256(payload), "quarantine_reason": qrec.get("reason")}
    _write_record(store, res, kind="readmitted", shard_sha256=_sha256(payload), content_hash=_sha256(_canonical(
        [[r["bar_start"], r["open"], r["high"], r["low"], r["close"], r["volume"]] for r in ordered])),
        row_count=len(ordered), official_row_hash=off.ref.get("line_sha256"), cfg=cfg, fetched=fetched)
    resolved = store.resolve_quarantine(sym, day, resolution="refetch_reconciled_pass", waived=False)
    _bind_recovery(store, sym, day, resolved)
    return res


def is_rejudgement_eligible(
    qrec: Mapping[str, Any], *, effective_from: str = "2026-12-15"
) -> tuple[bool, str]:
    """True iff an unresolved quarantine record is eligible for the 2026-12-22 one-time re-judgement.

    Eligible:
    * ``reconciliation_fail`` whose ONLY violation is ``field='volume'``, ``reason='volume_outside_tolerance'``
      under a non-closing-report volume basis; OR
    * ``reconciliation_no_official_row`` with ``detail.reason='no_official_row_for_symbol_day'``.
    Never eligible: pre-cutover sessions, resolved/waived records, price/coverage/gap/session_shape/conflict.
    """
    if not isinstance(qrec, Mapping):
        return False, "invalid_quarantine_record"
    day = str(qrec.get("session_date") or "")
    if validate_trade_date(day) != day or day < effective_from:
        return False, "before_effective_from"
    if qrec.get("resolved_at") is not None or qrec.get("resolution") is not None:
        return False, "already_resolved"
    if qrec.get("waived") is True:
        return False, "waived"
    reason = str(qrec.get("reason") or "")
    detail = qrec.get("detail")
    if not isinstance(detail, Mapping):
        return False, "missing_detail"
    if reason == "reconciliation_no_official_row":
        if detail.get("reason") == "no_official_row_for_symbol_day":
            return True, "no_official_row"
        return False, "ineligible_no_official_detail"
    if reason == "reconciliation_fail":
        if detail.get("outcome") != OUTCOME_FAIL:
            return False, "ineligible_fail_outcome"
        violations = detail.get("violations")
        if not isinstance(violations, list) or not violations:
            return False, "missing_violations"
        if not all(
            isinstance(v, Mapping)
            and v.get("field") == "volume"
            and v.get("reason") == "volume_outside_tolerance"
            for v in violations
        ):
            return False, "non_volume_violation"
        srefs = detail.get("source_refs") if isinstance(detail.get("source_refs"), Mapping) else {}
        vb = srefs.get("volume_basis") if isinstance(srefs.get("volume_basis"), Mapping) else {}
        old_basis = str(vb.get("basis") or BASIS_OFFICIAL_TOTAL)
        if old_basis == BASIS_CLOSING_REPORT or vb.get("closing_report_ref") is not None:
            return False, "already_closing_report_basis"
        return True, old_basis
    return False, f"ineligible_reason:{reason}"


def rejudge_quarantined_symbol_day(
    store: IntradayStore,
    official: OfficialDaily,
    symbol: str,
    session_date: str,
    cfg: ReconcileConfig,
    *,
    clock: Callable[[], datetime] = _utc_now,
    write: bool = True,
    snapshot_store: Any | None = None,
    projection_report: dict[str, Any] | None = None,
    lookback_trading_days: int | None = None,
) -> ReconciliationResult:
    """One-time re-judgement of an eligible quarantined symbol-day under ``closing_report_provisional``.

    Never rewrites minute shards, raw files, manifests, or existing quarantine JSON records.
    Embeds the resolution record atomically inside the existing reconciliation record store.
    """
    sym, day = _safe_symbol(symbol), _safe_date(session_date)
    res = ReconciliationResult(sym, day, OUTCOME_NOT_APPLICABLE, tolerances=cfg.tolerances())
    if not cfg.uses_closing_report_basis(day):
        res.outcome, res.reason = OUTCOME_NOT_APPLICABLE, "closing_report_basis_not_active"
        return res
    qpath = store.quarantine_path(sym, day)
    manifest = store.read_manifest(day) or {}
    entry = (manifest.get("symbols") or {}).get(sym)
    if (
        not isinstance(entry, Mapping)
        or entry.get("status") != STATUS_QUARANTINED
        or not qpath.is_file()
    ):
        res.outcome, res.reason = OUTCOME_NOT_APPLICABLE, "not_quarantined"
        return res
    try:
        qrec = json.loads(qpath.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        res.outcome, res.reason = OUTCOME_ALREADY_QUARANTINED, "unreadable_quarantine"
        return res
    if qrec.get("symbol") != sym or qrec.get("session_date") != day:
        res.outcome, res.reason = OUTCOME_ALREADY_QUARANTINED, "quarantine_identity_mismatch"
        return res
    eligible, old_basis = is_rejudgement_eligible(
        qrec, effective_from=cfg.volume_basis_effective_from or "2026-12-15"
    )
    if not eligible:
        res.outcome, res.reason = OUTCOME_ALREADY_QUARANTINED, old_basis
        return res
    q_at_str = qrec.get("quarantined_at")
    q_at = _recovery_timestamp(q_at_str)
    if q_at is None:
        res.outcome, res.reason = OUTCOME_ALREADY_QUARANTINED, "invalid_quarantined_at"
        return res
    existing_rec = read_record(store, sym, day)
    if existing_rec is not None and existing_rec.get("quarantine_quarantined_at") == q_at_str:
        if _is_rejudged_record(existing_rec):
            if _recovery_state(store, sym, day) is not None:
                res.outcome, res.unchanged = OUTCOME_PASS, True
                res.reconciled_at = existing_rec["reconciled_at"]  # type: ignore[index]
                res.bar_availability_ts = existing_rec["bar_availability_ts"]  # type: ignore[index]
                return res
            res.outcome, res.reason = OUTCOME_ALREADY_QUARANTINED, "rejudgement_record_invalid"
            return res
        if _is_rejudgement_failed_record(existing_rec):
            res.outcome, res.reason = OUTCOME_ALREADY_QUARANTINED, REJUDGE_FAIL_RESOLUTION
            return res

    shard_path = store.shard_path(sym, day)
    if not shard_path.is_file():
        res.outcome, res.reason = OUTCOME_ALREADY_QUARANTINED, "missing_original_shard"
        return res
    rows = _read_gz_lines(shard_path)
    orig_shard_sha = _file_sha(shard_path)
    ordered = sorted(rows, key=lambda r: str(r["bar_start"]))
    content_hash = _sha256(_canonical([[r["bar_start"], *(r.get(k) for k in CONTENT_FIELDS)] for r in ordered]))
    if (
        not rows
        or len(rows) != entry.get("row_count")
        or content_hash != entry.get("content_hash")
        or not orig_shard_sha
    ):
        res.outcome, res.reason = OUTCOME_ALREADY_QUARANTINED, "shard_manifest_mismatch"
        return res
    fetched = _fetched_at(rows, entry)
    if fetched is None:
        res.outcome, res.reason = OUTCOME_PENDING, "fetched_at_unknown"
        return res

    now = clock()
    off_rows = official.rows_for(sym, day)
    if not off_rows:
        if day not in official.dates_present:
            res.outcome, res.reason = OUTCOME_PENDING, "official_partition_not_available"
        else:
            res.outcome, res.reason = OUTCOME_NO_OFFICIAL, "no_official_row_for_symbol_day"
        return res
    resolved_off = _resolve_official_row(sym, off_rows)
    if resolved_off.row is None:
        res.outcome, res.reason = OUTCOME_CONFLICT, resolved_off.reason
        res.official = resolved_off.official
        res.source_refs = resolved_off.source_refs
        if write:
            q_sha = _file_sha(qpath)
            fail_entry = {
                "schema_version": QUARANTINE_RESOLUTION_SCHEMA,
                "symbol": sym,
                "session_date": day,
                "quarantined_at": q_at_str,
                "quarantine_reason": qrec.get("reason"),
                "quarantine_sha256": q_sha,
                "resolved_at": None,
                "checked_at": _iso(now),
                "resolution": REJUDGE_FAIL_RESOLUTION,
                "reason": resolved_off.reason,
                "basis_change": {
                    "from_basis": old_basis,
                    "to_basis": BASIS_CLOSING_REPORT,
                    "decision_date": OPERATOR_BASIS_DECISION_DATE,
                },
                "waived": False,
                "shard_sha256": orig_shard_sha,
            }
            fail_entry_sha = _sha256(_canonical(fail_entry))
            _write_rejudgement_failed_record(
                store,
                res,
                q_at_str=q_at_str,
                res_entry=fail_entry,
                res_entry_sha=fail_entry_sha,
                cfg=cfg,
                now=now,
            )
        return res

    off = resolved_off.row
    res.official_available_at = None if off.available_at is None else _iso(off.available_at)
    res.official_market = off.market
    res.official = {k: str(getattr(off, k)) for k in (*PRICE_FIELDS, "volume")}
    if off.available_at is None or off.available_at > now:
        res.outcome, res.reason = OUTCOME_PENDING, "official_row_not_yet_available"
        return res
    basis = volume_basis(
        off,
        official.components_for(sym, day),
        cfg,
        now,
        closing_reports=official.closing_reports_for(sym, day),
        requested_symbol=sym,
        lookback_trading_days=lookback_trading_days,
    )
    if basis["status"] == "pending":
        res.outcome, res.reason = OUTCOME_PENDING, basis["reason"]
        return res

    agg = aggregate_minutes(ordered, cfg)
    res.observed = {k: _fmt(agg.get(k)) for k in (*PRICE_FIELDS, "volume", "raw_volume", "bar_count",
                                                  "coverage", "longest_missing_run")}
    res.violations = evaluate_aggregate(agg, off, cfg, basis)
    q_sha = _file_sha(qpath)
    basis_change = {
        "from_basis": old_basis,
        "to_basis": basis["basis"],
        "decision_date": OPERATOR_BASIS_DECISION_DATE,
    }
    if res.violations:
        res.outcome = OUTCOME_FAIL
        res.reason = ",".join(sorted({v["reason"] for v in res.violations}))
        res.source_refs = {**resolved_off.source_refs, "volume_basis": _basis_ref(basis)}
        if write:
            fail_entry = {
                "schema_version": QUARANTINE_RESOLUTION_SCHEMA,
                "symbol": sym,
                "session_date": day,
                "quarantined_at": q_at_str,
                "quarantine_reason": qrec.get("reason"),
                "quarantine_sha256": q_sha,
                "resolved_at": None,
                "checked_at": _iso(now),
                "resolution": REJUDGE_FAIL_RESOLUTION,
                "reason": res.reason,
                "violations": res.violations,
                "basis_change": basis_change,
                "waived": False,
                "shard_sha256": orig_shard_sha,
            }
            fail_entry_sha = _sha256(_canonical(fail_entry))
            _write_rejudgement_failed_record(
                store,
                res,
                q_at_str=q_at_str,
                res_entry=fail_entry,
                res_entry_sha=fail_entry_sha,
                cfg=cfg,
                now=now,
            )
        return res

    reconciled = max(
        now,
        fetched,
        off.available_at,
        *([_parse_ts(basis["component_available_at"])] if "component_available_at" in basis else []),
        *([_parse_ts(basis["closing_report_available_at"])] if "closing_report_available_at" in basis else []),
    )
    if reconciled < q_at:
        res.outcome, res.reason = OUTCOME_FAIL, "rejudgement_before_quarantine"
        return res
    res.outcome = OUTCOME_PASS
    res.reconciled_at = _iso(reconciled)
    res.bar_availability_ts = _availability(ordered, fetched, reconciled)
    res.official_available_at = _iso(off.available_at)
    res_entry = {
        "schema_version": QUARANTINE_RESOLUTION_SCHEMA,
        "symbol": sym,
        "session_date": day,
        "quarantined_at": q_at_str,
        "quarantine_reason": qrec.get("reason"),
        "quarantine_sha256": q_sha,
        "resolved_at": res.reconciled_at,
        "resolution": REJUDGE_RESOLUTION,
        "basis_change": basis_change,
        "waived": False,
        "shard_sha256": orig_shard_sha,
    }
    if write:
        res_entry_sha = _sha256(_canonical(res_entry))
        rel_rec_path = record_path(store, sym, day).relative_to(store.root).as_posix()
        res.source_refs = {
            **resolved_off.source_refs,
            "minute": {"readmitted_rows_sha256": orig_shard_sha, "row_count": len(ordered)},
            "volume_basis": _basis_ref(basis),
            "quarantine_reason": qrec.get("reason"),
            "quarantine_resolution": {
                "path": rel_rec_path,
                "sha256": res_entry_sha,
                "resolution": REJUDGE_RESOLUTION,
            },
        }
        _write_record(
            store,
            res,
            kind="readmitted",
            shard_sha256=orig_shard_sha,
            content_hash=content_hash,
            row_count=len(ordered),
            official_row_hash=off.ref.get("line_sha256"),
            cfg=cfg,
            fetched=fetched,
            extra={
                "resolution": REJUDGE_RESOLUTION,
                "quarantine_quarantined_at": q_at_str,
                "quarantine_resolved_at": res.reconciled_at,
                "quarantine_resolution": dict(res_entry),
                "quarantine_resolution_sha256": res_entry_sha,
            },
        )
        if snapshot_store is not None:
            from .intraday_snapshot_projection import project_reconciled_minute_snapshots

            report = project_reconciled_minute_snapshots(snapshot_store, [res], intraday_store=store)
            if projection_report is not None:
                projection_report.update(report)
    else:
        res.source_refs = {
            **resolved_off.source_refs,
            "minute": {"readmitted_rows_sha256": orig_shard_sha, "row_count": len(ordered)},
            "volume_basis": _basis_ref(basis),
            "quarantine_reason": qrec.get("reason"),
        }
    return res


def collect_rejudgement_targets(
    store: IntradayStore,
    since_date: str,
    up_to_date: str,
    *,
    max_symbol_days: int,
) -> list[tuple[str, str]]:
    """Bounded discovery of eligible unresolved quarantines not yet re-judged."""
    q_root = store.root / QUARANTINE_DIR
    if not q_root.is_dir() or max_symbol_days <= 0:
        return []
    targets: list[tuple[str, str]] = []
    for day_dir in sorted(q_root.iterdir()):
        if not day_dir.is_dir() or day_dir.is_symlink():
            continue
        day_iso = day_dir.name
        try:
            if _safe_date(day_iso) != day_iso:
                continue
        except IntradayStoreError:
            continue
        if day_iso < since_date or day_iso > up_to_date:
            continue
        for qfile in sorted(day_dir.glob("*.json")):
            if qfile.is_symlink() or not qfile.is_file():
                continue
            sym = qfile.stem
            try:
                qrec = json.loads(qfile.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            eligible, _ = is_rejudgement_eligible(qrec, effective_from=since_date)
            if not eligible:
                continue
            q_at = qrec.get("quarantined_at")
            existing = read_record(store, sym, day_iso)
            if (
                existing is not None
                and existing.get("quarantine_quarantined_at") == q_at
                and (_is_rejudged_record(existing) or _is_rejudgement_failed_record(existing))
            ):
                continue
            targets.append((day_iso, sym))
            if len(targets) >= max_symbol_days:
                return targets
    return targets


def rejudge_quarantined_days(
    store: IntradayStore,
    official: OfficialDaily,
    cfg: ReconcileConfig,
    *,
    since_date: str | None = None,
    symbols: Sequence[str] | None = None,
    days: Sequence[str] | None = None,
    clock: Callable[[], datetime] = _utc_now,
    write: bool = True,
    snapshot_store: Any | None = None,
    projection_report: dict[str, Any] | None = None,
    lookback_trading_days: int | None = None,
) -> list[ReconciliationResult]:
    """One-time batch re-judgement over quarantined symbol-days since ``since_date``."""
    floor_day = since_date or cfg.volume_basis_effective_from or "2026-12-15"
    sym_filter = {_safe_symbol(s) for s in symbols} if symbols is not None else None
    day_filter = {_safe_date(d) for d in days} if days is not None else None
    q_root = store.root / QUARANTINE_DIR
    if not q_root.is_dir():
        return []
    targets: list[tuple[str, str]] = []
    for day_dir in sorted(q_root.iterdir()):
        if not day_dir.is_dir() or day_dir.is_symlink():
            continue
        day = day_dir.name
        if validate_trade_date(day) != day or day < floor_day:
            continue
        if day_filter is not None and day not in day_filter:
            continue
        for qfile in sorted(day_dir.glob("*.json")):
            sym = qfile.stem
            if sym_filter is not None and _safe_symbol(sym) not in sym_filter:
                continue
            targets.append((day, sym))
    results: list[ReconciliationResult] = []
    for day, sym in targets:
        proj: dict[str, Any] = {}
        results.append(
            rejudge_quarantined_symbol_day(
                store,
                official,
                sym,
                day,
                cfg,
                clock=clock,
                write=write,
                snapshot_store=snapshot_store,
                projection_report=proj if projection_report is not None else None,
                lookback_trading_days=lookback_trading_days,
            )
        )
        if projection_report is not None and proj:
            projection_report.setdefault("runs", []).append(proj)
    return results


def record_waiver(
    store: IntradayStore, symbol: str, session_date: str, *, operator: str, reason: str,
    clock: Callable[[], datetime] = _utc_now,
) -> dict[str, Any]:
    """Operator waiver with a reason. The day is marked ``waived`` and is never
    replication evidence; rows stay unedited and are only served on explicit request."""
    sym, day = _safe_symbol(symbol), _safe_date(session_date)
    if not str(operator or "").strip() or not str(reason or "").strip():
        raise ReconcileError("waiver needs operator and reason")
    entry = ((store.read_manifest(day) or {}).get("symbols") or {}).get(sym) or {}
    if entry.get("status") != STATUS_QUARANTINED or not entry.get("shard"):
        raise ReconcileError(f"{sym} {day} has no quarantined minute shard to waive")
    now = clock()
    record = {
        "schema_version": RECORD_SCHEMA, "kind": "waived", "symbol": sym, "session_date": day,
        "outcome": "waived", "waived": True, "replication_eligible": False, "operator": operator.strip(),
        "reason": reason.strip(), "reconciled_at": _iso(now), "bar_availability_ts": None,
        "shard_sha256": _file_sha(store.shard_path(sym, day)), "quarantine_reason": entry.get("reason"),
        "fetched_at": None,
    }
    if record["shard_sha256"] is None:
        raise ReconcileError(f"{sym} {day} shard missing")
    _atomic_write(record_path(store, sym, day), (_canonical(record) + "\n").encode("utf-8"))
    resolved = store.resolve_quarantine(sym, day, resolution=f"operator_waiver: {reason.strip()}", waived=True)
    _bind_recovery(store, sym, day, resolved)
    return {**record, "quarantine_resolved_at": resolved.get("resolved_at"),
            "quarantine_quarantined_at": resolved.get("quarantined_at")}


# ---------------------------------------------------------------- loader-facing read
def read_reconciled_rows(
    store: IntradayStore, symbol: str, session_date: str, *, include_waived: bool = False,
    stamp_waived_availability: Callable[[], datetime] = _utc_now,
) -> list[dict[str, Any]]:
    """Rows of a reconciled symbol-day with ``reconciled_at``/``bar_availability_ts`` set.

    Returns ``[]`` for anything unreconciled, quarantined, tampered (hash mismatch) or
    waived (unless ``include_waived``; waived rows carry ``replication_eligible=False``).
    """
    sym, day = _safe_symbol(symbol), _safe_date(session_date)
    rec = read_record(store, sym, day)
    if not rec or rec.get("withheld"):
        return []
    entry = ((store.read_manifest(day) or {}).get("symbols") or {}).get(sym) or {}
    kind, status = rec.get("kind"), entry.get("status")
    if kind == "reconciled":
        path, ok = store.shard_path(sym, day), status == STATUS_ACCEPTED and entry.get("shard_sha256") == rec.get("shard_sha256")
    elif kind == "readmitted":
        if _is_rejudged_record(rec):
            path = store.shard_path(sym, day)
            ok = (
                status == STATUS_QUARANTINED
                and entry.get("shard_sha256") in (None, rec.get("shard_sha256"))
                and entry.get("content_hash") == rec.get("content_hash")
                and _recovery_state(store, sym, day) is not None
            )
        else:
            path = _readmit_rows_path(store, sym, day)
            ok = status == STATUS_QUARANTINED and _recovery_state(store, sym, day) is not None
    elif kind == "waived":
        path = store.shard_path(sym, day)
        ok = include_waived and status == STATUS_QUARANTINED and _recovery_state(store, sym, day) is not None
    else:
        return []
    if not ok or _file_sha(path) != rec.get("shard_sha256"):
        return []
    fetched = _parse_ts(rec.get("fetched_at"))
    out: list[dict[str, Any]] = []
    for row in _read_gz_lines(path):
        row = dict(row)
        reconciled = _parse_ts(rec.get("reconciled_at"))
        row["reconciled_at"] = rec.get("reconciled_at")
        if kind == "waived":
            row["bar_availability_ts"] = None  # no availability claim for waived days
        else:
            ends = [t for t in (_parse_ts(row.get("bar_end")), fetched, reconciled) if t]
            row["bar_availability_ts"] = _iso(max(ends))
        row["waived"] = bool(rec.get("waived"))
        row["replication_eligible"] = bool(rec.get("replication_eligible"))
        out.append(row)
    return out


# ---------------------------------------------------------------- pass rate
def pass_rate_summary(results: Iterable[ReconciliationResult], cfg: ReconcileConfig) -> dict[str, Any]:
    counts: dict[str, int] = {}
    for r in results:
        counts[r.outcome] = counts.get(r.outcome, 0) + 1
    decided = sum(n for k, n in counts.items() if k in RATE_OUTCOMES)
    rate = None if decided == 0 else Decimal(counts.get(OUTCOME_PASS, 0)) / Decimal(decided)
    review = rate is not None and rate < cfg.pass_rate_review_below
    return {
        "outcome_counts": dict(sorted(counts.items())), "decided_symbol_days": decided,
        "pass_rate": None if rate is None else str(rate),
        "operator_review_threshold": str(cfg.pass_rate_review_below),
        "operator_review_required": review,
        "tolerance_widened": False,
        "note": ("no decided symbol-days: pass rate not measured" if rate is None else
                 "below threshold: report to operator; tolerances are never auto-widened" if review else
                 "at/above threshold"),
    }
