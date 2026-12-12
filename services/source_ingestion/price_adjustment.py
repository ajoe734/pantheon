"""Point-in-time multiplicative back-adjustment for Taiwan daily price bars.

Single adjustment implementation shared by ``services/research`` (governed
dataset, weekly template evaluation, card binding/gate) and
``services/source_ingestion/candidate_pool_market_feed.py`` (paper pool
market) without any research-to-source import cycle.

Semantics (operator decision 2026-12-02, RC2 register row #8290):
* Adjusts for ``split``, ``reverse_split``, ``par_value_change``,
  ``capital_reduction``, and ``stock_dividend`` using the official reference
  prices published by ``services.source_ingestion.corporate_action_reader``.
* Cash dividends (``cash_dividend``), ``rights_issue``, and ``unclassified``
  events remain unadjusted.
* Keyed on ``effective_date`` (agreed with ``PAPER-QUANTITY-CORPORATE-ACTION-ADJUST-20261202``
  so paper quantities and pool-market history switch on the exact same session):
  - For each bar strictly before an applied action's ``effective_date``
    (``bar_date < effective_date <= anchor``), ``open``, ``high``, ``low``, and
    ``close`` are multiplied by the product of ``price_factor`` across all
    applied actions after that bar, and ``volume`` is multiplied by the product
    of ``quantity_factor``.
  - Traded value (``traded_value`` / ``value``) is unchanged.
  - The newest bar at ``anchor`` equals the raw stored bar.
  - An action is applied only when ``effective_date <= anchor`` and its record
    was available at the consumer's cutoff (``available_time <= as_of`` when
    ``as_of`` is supplied). Corrected revisions supersede earlier revisions by
    ``action_id``.
* Fails closed with ``PriceAdjustmentError`` whenever the corporate-action
  reader fails, times out, returns malformed factors, or cannot reproduce a
  pinned action version. Raw prices are never silently served as adjusted.
"""
from __future__ import annotations

from bisect import bisect_right
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import struct
import threading
from typing import Any, Mapping, Sequence

from .corporate_action_reader import (
    CorporateActionUnavailable,
    MAX_SPAN_DAYS,
    MAX_SYMBOLS,
    _path as _corporate_action_db_path,
    read_corporate_actions,
)

PRICE_ADJUSTMENT_SCHEMA_VERSION = "price_adjustment.v1"
PRICE_ADJUSTMENT_MODE = "split_adjusted_reference_price"
ADJUSTABLE_ACTION_TYPES: frozenset[str] = frozenset({
    "split",
    "reverse_split",
    "par_value_change",
    "capital_reduction",
    "stock_dividend",
})
PRICE_FIELDS: tuple[str, ...] = ("open", "high", "low", "close")
DEFAULT_READ_TIMEOUT_SECONDS: float = 10.0

_TW_CODE_RE = re.compile(r"^[0-9A-Za-z]{4,6}$")
_SUFFIX_TO_VENUE: dict[str, str] = {
    "TW": "TWSE",
    "TWSE": "TWSE",
    "TWO": "TPEx",
    "TPEX": "TPEx",
    "OTC": "TPEx",
}


class PriceAdjustmentError(RuntimeError):
    """Fail-closed error carrying a stable machine-readable ``code``."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


def _parse_iso_date(value: Any, *, field: str) -> str:
    text = str(value or "").strip()[:10]
    try:
        parsed = date.fromisoformat(text)
    except ValueError as exc:
        raise PriceAdjustmentError("corporate_action_invalid", f"invalid {field}: {value!r}") from exc
    if parsed.isoformat() != text:
        raise PriceAdjustmentError("corporate_action_invalid", f"non-canonical {field}: {value!r}")
    return text


def _parse_utc(value: Any, *, field: str) -> datetime:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise PriceAdjustmentError("corporate_action_invalid", f"{field} must have a timezone")
        return value.astimezone(timezone.utc)
    text = str(value or "").strip()
    if not text:
        raise PriceAdjustmentError("corporate_action_invalid", f"missing {field}")
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise PriceAdjustmentError("corporate_action_invalid", f"invalid {field}: {value!r}") from exc
    if parsed.tzinfo is None:
        raise PriceAdjustmentError("corporate_action_invalid", f"{field} must have a timezone")
    return parsed.astimezone(timezone.utc)


def _format_utc(value: datetime | str | None) -> str | None:
    if value is None:
        return None
    return _parse_utc(value, field="as_of").isoformat().replace("+00:00", "Z")


def _positive_finite(value: Any, *, field: str, action_id: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PriceAdjustmentError("corporate_action_invalid", f"{action_id}: non-numeric {field}={value!r}")
    number = float(value)
    if not math.isfinite(number) or number <= 0.0:
        raise PriceAdjustmentError("corporate_action_invalid", f"{action_id}: non-positive {field}={value!r}")
    return number


def _is_finite_number(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(float(value))


def parse_taiwan_symbol(symbol: str) -> tuple[str, str | None]:
    """Return ``(bare_code, venue_or_none)`` where venue is ``'TWSE'``, ``'TPEx'``, or ``None``."""
    text = str(symbol or "").strip()
    if "." in text:
        code, suffix = text.split(".", 1)
        venue = _SUFFIX_TO_VENUE.get(suffix.upper())
        return code, venue
    return text, None


def reader_symbol_for(symbol: str) -> str | None:
    """Map a consumer symbol (e.g. ``0050.TW``, ``5278.TWO``, ``0050``) to a ``corporate_action_reader`` code."""
    code, venue = parse_taiwan_symbol(symbol)
    if not _TW_CODE_RE.fullmatch(code):
        return None
    return f"{code}.{venue}" if venue else code


def _action_identity(action: Mapping[str, Any]) -> str:
    aid = str(action.get("action_id") or "").strip()
    if aid:
        return aid
    return (
        f"{action.get('venue', '')}:{action.get('symbol', '')}:"
        f"{action.get('action_type', '')}:{action.get('effective_date', '')}"
    )


def _action_revision(action: Mapping[str, Any]) -> int:
    raw = action.get("revision_id")
    if raw is None:
        raw = action.get("version")
    if raw is None:
        return 0
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise PriceAdjustmentError("corporate_action_invalid", f"invalid revision_id: {raw!r}")
    return raw


def select_applicable_actions(
    actions: Sequence[Mapping[str, Any]],
    *,
    anchor: str,
    as_of: str | datetime | None = None,
) -> list[dict[str, Any]]:
    """Resolve corrections and select official actions eligible at ``(anchor, as_of)``.

    Shared selector for both historical bar adjustment and paper-quantity
    corporate-action adjustment (keyed on ``effective_date <= anchor`` and
    ``available_time <= as_of``).
    """
    anchor_day = _parse_iso_date(anchor, field="anchor")
    cutoff = _parse_utc(as_of, field="as_of") if as_of is not None else None

    latest_by_id: dict[str, tuple[datetime, int, Mapping[str, Any]]] = {}
    for row in actions:
        if not isinstance(row, Mapping):
            raise PriceAdjustmentError("corporate_action_invalid", "corporate action entry must be a mapping")
        aid = _action_identity(row)
        raw_avail = row.get("available_time")
        if raw_avail is not None:
            avail_dt = _parse_utc(raw_avail, field=f"{aid}.available_time")
            if cutoff is not None and avail_dt > cutoff:
                continue
        else:
            if cutoff is not None:
                raise PriceAdjustmentError("corporate_action_invalid", f"{aid}: missing available_time for PIT cutoff")
            avail_dt = datetime.min.replace(tzinfo=timezone.utc)
        rev = _action_revision(row)
        held = latest_by_id.get(aid)
        if held is None:
            latest_by_id[aid] = (avail_dt, rev, row)
        else:
            # A later observation supersedes an earlier one; tie-break by revision_id / explicit supersedes_revision.
            prev_dt, prev_rev, _prev_row = held
            if (avail_dt, rev) > (prev_dt, prev_rev) or (
                avail_dt == prev_dt and row.get("supersedes_revision") == prev_rev and rev != prev_rev
            ):
                latest_by_id[aid] = (avail_dt, rev, row)

    selected: list[dict[str, Any]] = []
    for aid in sorted(latest_by_id):
        _avail_dt, _rev, row = latest_by_id[aid]
        if row.get("adjustment_eligible") is not True:
            continue
        kind = str(row.get("action_type") or "")
        if kind not in ADJUSTABLE_ACTION_TYPES:
            continue
        eff = _parse_iso_date(row.get("effective_date"), field=f"{aid}.effective_date")
        if eff > anchor_day:
            continue
        price_factor = _positive_finite(row.get("price_factor"), field="price_factor", action_id=aid)
        quantity_factor = _positive_finite(row.get("quantity_factor"), field="quantity_factor", action_id=aid)
        symbol = str(row.get("symbol") or "").strip()
        venue = str(row.get("venue") or "").strip()
        if not symbol or venue not in {"TWSE", "TPEx"}:
            raise PriceAdjustmentError("corporate_action_invalid", f"{aid}: missing symbol or venue")
        selected.append({
            **dict(row),
            "action_id": aid,
            "symbol": symbol,
            "venue": venue,
            "action_type": kind,
            "effective_date": eff,
            "price_factor": price_factor,
            "quantity_factor": quantity_factor,
            "revision_id": row.get("revision_id") if row.get("revision_id") is not None else row.get("version"),
        })
    selected.sort(key=lambda a: (a["effective_date"], a["action_id"]))
    return selected


def _applied_entry(action: Mapping[str, Any]) -> dict[str, Any]:
    version = action.get("revision_id")
    if version is None:
        version = action.get("version")
    return {
        "action_id": str(action["action_id"]),
        "version": version,
        "effective_date": str(action["effective_date"]),
        "action_type": str(action["action_type"]),
        "price_factor": float(action["price_factor"]),
        "quantity_factor": float(action["quantity_factor"]),
        "available_time": action.get("available_time"),
    }


def adjustment_digest(
    *,
    mode: str,
    anchor: str,
    applied_actions: Sequence[Mapping[str, Any]],
) -> str:
    """Stable SHA-256 digest of the applied adjustment identity (mode, anchor, actions+versions+factors)."""
    canonical_actions = [
        {
            "action_id": str(a["action_id"]),
            "version": a.get("version"),
            "effective_date": str(a["effective_date"]),
            "action_type": str(a["action_type"]),
            "price_factor": float(a["price_factor"]),
            "quantity_factor": float(a["quantity_factor"]),
        }
        for a in sorted(applied_actions, key=lambda x: (str(x["effective_date"]), str(x["action_id"])))
    ]
    payload = {
        "schema_version": PRICE_ADJUSTMENT_SCHEMA_VERSION,
        "mode": mode,
        "anchor": anchor,
        "applied_actions": canonical_actions,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


def build_adjustment_record(
    *,
    anchor: str,
    applied_actions: Sequence[Mapping[str, Any]],
    as_of: str | datetime | None = None,
    resolution: str = "live_cutoff",
    mode: str = PRICE_ADJUSTMENT_MODE,
) -> dict[str, Any]:
    entries = sorted(
        (_applied_entry(a) for a in applied_actions),
        key=lambda x: (x["effective_date"], x["action_id"]),
    )
    return {
        "schema_version": PRICE_ADJUSTMENT_SCHEMA_VERSION,
        "mode": mode,
        "anchor": anchor,
        "as_of": _format_utc(as_of),
        "resolution": resolution,
        "applied_actions": entries,
        "digest": adjustment_digest(mode=mode, anchor=anchor, applied_actions=entries),
    }


def adjust_daily_bars(
    rows: Sequence[Mapping[str, Any]],
    actions: Sequence[Mapping[str, Any]],
    *,
    anchor: str | None = None,
    as_of: str | datetime | None = None,
    symbol_key: str = "instrument",
    date_key: str = "date",
    volume_key: str = "volume",
    price_keys: Sequence[str] = PRICE_FIELDS,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Point-in-time multiplicative back-adjustment over raw daily bar rows.

    Returns ``(adjusted_rows, adjustment_record)``:
    * For each bar strictly before an applied action's ``effective_date``
      (``bar_date < effective_date <= anchor``), ``open``, ``high``, ``low``,
      and ``close`` are multiplied by the product of ``price_factor`` of every
      applied action after that bar, and ``volume`` is multiplied by the
      product of ``quantity_factor``.
    * Traded value (``traded_value`` / ``value``) is untouched.
    * Bars on or after the last applied action's ``effective_date`` (including
      the newest bar at ``anchor``) and symbols with no applied action are
      returned with identical numeric values.
    """
    if not rows:
        anchor_day = _parse_iso_date(anchor, field="anchor") if anchor is not None else ""
        return [], build_adjustment_record(anchor=anchor_day, applied_actions=(), as_of=as_of)

    row_dates: list[str] = []
    min_date_by_symbol: dict[str, str] = {}
    max_date = ""
    for row in rows:
        sym = str(row[symbol_key])
        day = _parse_iso_date(row[date_key], field=date_key)
        row_dates.append(day)
        if day > max_date:
            max_date = day
        prev_min = min_date_by_symbol.get(sym)
        if prev_min is None or day < prev_min:
            min_date_by_symbol[sym] = day

    anchor_day = _parse_iso_date(anchor, field="anchor") if anchor is not None else max_date
    eligible = select_applicable_actions(actions, anchor=anchor_day, as_of=as_of)

    # Index eligible actions by bare code for O(1) per-symbol matching.
    eligible_by_code: dict[str, list[dict[str, Any]]] = {}
    for action in eligible:
        eligible_by_code.setdefault(action["symbol"], []).append(action)

    # Per consumer symbol: precompute sorted effective dates and suffix factor products.
    symbol_plans: dict[str, tuple[list[str], list[float], list[float]]] = {}
    applied_by_id: dict[str, dict[str, Any]] = {}
    for sym, first_bar_day in min_date_by_symbol.items():
        code, venue = parse_taiwan_symbol(sym)
        candidates = eligible_by_code.get(code)
        if not candidates:
            continue
        matched = [
            a for a in candidates
            if (venue is None or a["venue"] == venue) and first_bar_day < a["effective_date"] <= anchor_day
        ]
        if not matched:
            continue
        matched.sort(key=lambda a: (a["effective_date"], a["action_id"]))
        for a in matched:
            applied_by_id[a["action_id"]] = a
        n = len(matched)
        eff_dates = [a["effective_date"] for a in matched]
        price_suffix = [1.0] * (n + 1)
        qty_suffix = [1.0] * (n + 1)
        for idx in range(n - 1, -1, -1):
            price_suffix[idx] = price_suffix[idx + 1] * matched[idx]["price_factor"]
            qty_suffix[idx] = qty_suffix[idx + 1] * matched[idx]["quantity_factor"]
        symbol_plans[sym] = (eff_dates, price_suffix, qty_suffix)

    adjusted: list[dict[str, Any]] = []
    for row, day in zip(rows, row_dates):
        sym = str(row[symbol_key])
        plan = symbol_plans.get(sym)
        if plan is None:
            adjusted.append(dict(row))
            continue
        eff_dates, price_suffix, qty_suffix = plan
        pos = bisect_right(eff_dates, day)
        if pos >= len(eff_dates):
            adjusted.append(dict(row))
            continue
        p_mult = price_suffix[pos]
        q_mult = qty_suffix[pos]
        out = dict(row)
        for key in price_keys:
            val = out.get(key)
            if _is_finite_number(val):
                out[key] = float(val) * p_mult
        vol = out.get(volume_key)
        if _is_finite_number(vol):
            out[volume_key] = float(vol) * q_mult
        adjusted.append(out)

    record = build_adjustment_record(
        anchor=anchor_day,
        applied_actions=list(applied_by_id.values()),
        as_of=as_of,
    )
    return adjusted, record


def corporate_actions_store_signature(root: str | Path) -> tuple[bool, int, int, int, int]:
    """Cheap read-only fingerprint ``(exists, size, mtime_ns, change_counter, version_valid_for)`` for cache keys.

    Reads only the 100-byte SQLite database header (bytes 24..28 file change counter and bytes
    92..96 version-valid-for) plus ``stat()`` so every committed revision invalidates caches
    immediately without opening a SQLite write/connection handle.
    """
    path = _corporate_action_db_path(root)
    if not path.is_file():
        return (False, 0, 0, 0, 0)
    try:
        st = path.stat()
        with path.open("rb") as fh:
            hdr = fh.read(100)
        if len(hdr) < 100 or not hdr.startswith(b"SQLite format 3\x00"):
            return (True, -1, -1, -1, -1)
        change_counter = struct.unpack(">I", hdr[24:28])[0]
        version_valid_for = struct.unpack(">I", hdr[92:96])[0]
        return (True, int(st.st_size), int(st.st_mtime_ns), int(change_counter), int(version_valid_for))
    except OSError:
        return (True, -1, -1, -1, -1)


def read_corporate_actions_for_window(
    root: str | Path,
    symbols: Sequence[str],
    start_session: str,
    end_session: str,
    *,
    as_of: str | datetime | None = None,
    timeout_seconds: float | None = None,
) -> dict[str, Any]:
    """Read official corporate actions for ``symbols`` over ``[start_session, end_session]``, fail closed.

    Handles symbol chunking (``<= MAX_SYMBOLS``), calendar-span chunking
    (``<= MAX_SPAN_DAYS``), and a hard wall-clock timeout. Raises
    ``PriceAdjustmentError`` on missing index, SQLite failure, or timeout.
    """
    timeout = DEFAULT_READ_TIMEOUT_SECONDS if timeout_seconds is None else timeout_seconds
    if not math.isfinite(timeout) or timeout <= 0:
        raise PriceAdjustmentError("corporate_action_reader_timeout", f"invalid timeout: {timeout!r}")
    start_day = _parse_iso_date(start_session, field="start_session")
    end_day = _parse_iso_date(end_session, field="end_session")
    if start_day > end_day:
        raise PriceAdjustmentError("corporate_action_invalid", f"start_session {start_day} > end_session {end_day}")
    as_of_iso = _format_utc(as_of)

    mapped = sorted({q for s in symbols if (q := reader_symbol_for(s)) is not None})
    # Even if a synthetic format test only uses non-Taiwan codes (e.g. "AAA"),
    # probe the store so a missing or corrupt index still fails closed.
    query_symbols = mapped if mapped else ["0000"]

    box: dict[str, Any] = {}

    def _run() -> None:
        try:
            merged: dict[str, dict[str, Any]] = {}
            calls = 0
            first = date.fromisoformat(start_day)
            last = date.fromisoformat(end_day)
            while first <= last:
                stop = min(last, first + timedelta(days=MAX_SPAN_DAYS))
                for idx in range(0, len(query_symbols), MAX_SYMBOLS):
                    chunk = query_symbols[idx:idx + MAX_SYMBOLS]
                    got = read_corporate_actions(root, chunk, first.isoformat(), stop.isoformat(), as_of=as_of_iso)
                    calls += 1
                    for action in got.get("actions") or ():
                        merged[str(action["action_id"])] = action
                first = stop + timedelta(days=1)
            box["result"] = {
                "schema_version": "tw_corporate_action_read.v1",
                "actions": sorted(merged.values(), key=lambda r: (r["effective_date"], r["action_id"])),
                "reader_calls": calls,
            }
        except CorporateActionUnavailable as exc:
            box["error"] = PriceAdjustmentError("corporate_action_reader_unavailable", str(exc))
        except Exception as exc:  # noqa: BLE001 - fail closed on any unexpected reader failure
            box["error"] = PriceAdjustmentError(
                "corporate_action_reader_error", f"{type(exc).__name__}: {exc}",
            )

    worker = threading.Thread(target=_run, name="price-adjustment-ca-read", daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        raise PriceAdjustmentError(
            "corporate_action_reader_timeout",
            f"corporate-action read exceeded {timeout:.2f}s for {len(query_symbols)} symbols",
        )
    if "error" in box:
        raise box["error"]
    if "result" not in box:
        raise PriceAdjustmentError("corporate_action_reader_error", "corporate-action read returned no result")
    return box["result"]


def plan_price_adjustment(
    root: str | Path,
    symbols: Sequence[str],
    window_start: str,
    window_end: str,
    *,
    as_of: str | datetime,
    timeout_seconds: float | None = None,
) -> dict[str, Any]:
    """Compute the ``price_adjustment.v1`` metadata block for a boundary/card binding without loading bars."""
    start_day = _parse_iso_date(window_start, field="window_start")
    end_day = _parse_iso_date(window_end, field="window_end")
    read = read_corporate_actions_for_window(
        root, symbols, start_day, end_day, as_of=as_of, timeout_seconds=timeout_seconds,
    )
    eligible = select_applicable_actions(read["actions"], anchor=end_day, as_of=as_of)
    parsed_symbols = {parse_taiwan_symbol(s) for s in symbols}
    matched: list[dict[str, Any]] = []
    for action in eligible:
        if not (start_day < action["effective_date"] <= end_day):
            continue
        if any(code == action["symbol"] and (venue is None or venue == action["venue"]) for code, venue in parsed_symbols):
            matched.append(action)
    return build_adjustment_record(
        anchor=end_day,
        applied_actions=matched,
        as_of=as_of,
        resolution="live_cutoff",
    )


def resolve_pinned_actions(
    root: str | Path,
    symbols: Sequence[str],
    start_session: str,
    end_session: str,
    pinned_adjustment: Mapping[str, Any],
    *,
    timeout_seconds: float | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Re-read and verify the exact pinned corporate-action versions from the store, fail closed.

    Never silently substitutes newer revisions or unpinned actions. If any
    pinned action version can no longer be read or its factors/digest differ,
    raises ``PriceAdjustmentError``.
    """
    if not isinstance(pinned_adjustment, Mapping):
        raise PriceAdjustmentError("pinned_price_adjustment_invalid", "pinned price_adjustment must be a mapping")
    mode = str(pinned_adjustment.get("mode") or "")
    if mode != PRICE_ADJUSTMENT_MODE:
        raise PriceAdjustmentError("pinned_price_adjustment_invalid", f"unsupported mode: {mode!r}")
    pinned_anchor = _parse_iso_date(pinned_adjustment.get("anchor"), field="pinned.anchor")
    end_day = _parse_iso_date(end_session, field="end_session")
    if pinned_anchor != end_day:
        raise PriceAdjustmentError(
            "pinned_price_adjustment_mismatch",
            f"pinned anchor {pinned_anchor} differs from dataset anchor {end_day}",
        )
    raw_pinned = pinned_adjustment.get("applied_actions")
    if not isinstance(raw_pinned, list):
        raise PriceAdjustmentError("pinned_price_adjustment_invalid", "pinned applied_actions must be a list")

    pinned_as_of = pinned_adjustment.get("as_of")
    # Always probe the reader so a missing/corrupt/timed-out store fails closed even when applied_actions is empty.
    window_read = read_corporate_actions_for_window(
        root, symbols, start_session, end_day, as_of=pinned_as_of, timeout_seconds=timeout_seconds,
    )
    by_id: dict[str, dict[str, Any]] = {str(a["action_id"]): a for a in window_read["actions"]}

    resolved_rows: list[dict[str, Any]] = []
    for item in raw_pinned:
        if not isinstance(item, Mapping):
            raise PriceAdjustmentError("pinned_price_adjustment_invalid", "pinned applied_action must be a mapping")
        aid = str(item.get("action_id") or "").strip()
        if not aid:
            raise PriceAdjustmentError("pinned_price_adjustment_invalid", "pinned applied_action missing action_id")
        expected_version = item.get("version") if "version" in item else item.get("revision_id")
        if expected_version is None or isinstance(expected_version, bool) or not isinstance(expected_version, int):
            raise PriceAdjustmentError(
                "pinned_price_adjustment_invalid", f"pinned action {aid!r} missing integer version",
            )
        row = by_id.get(aid)
        if (row is None or row.get("revision_id") != expected_version) and item.get("available_time"):
            # Targeted point-in-time read at the pinned revision's own available_time.
            parts = aid.split(":")
            if len(parts) == 4:
                venue, code, _kind, eff = parts
                targeted = read_corporate_actions_for_window(
                    root, [f"{code}.{venue}"], eff, eff, as_of=item["available_time"], timeout_seconds=timeout_seconds,
                )
                for candidate in targeted["actions"]:
                    if str(candidate["action_id"]) == aid:
                        row = candidate
                        break
        if row is None or row.get("revision_id") != expected_version:
            raise PriceAdjustmentError(
                "pinned_price_adjustment_unavailable",
                f"pinned action {aid} version {expected_version} cannot be read from store",
            )
        if row.get("adjustment_eligible") is not True or row.get("action_type") not in ADJUSTABLE_ACTION_TYPES:
            raise PriceAdjustmentError(
                "pinned_price_adjustment_mismatch",
                f"pinned action {aid} version {expected_version} is not adjustment-eligible",
            )
        if "effective_date" in item and str(row.get("effective_date")) != str(item["effective_date"]):
            raise PriceAdjustmentError(
                "pinned_price_adjustment_mismatch",
                f"pinned action {aid} effective_date mismatch",
            )
        if "price_factor" in item:
            if not math.isclose(float(row["price_factor"]), float(item["price_factor"]), rel_tol=1e-12, abs_tol=1e-12):
                raise PriceAdjustmentError(
                    "pinned_price_adjustment_mismatch",
                    f"pinned action {aid} version {expected_version} price_factor mismatch",
                )
        if "quantity_factor" in item:
            if not math.isclose(float(row["quantity_factor"]), float(item["quantity_factor"]), rel_tol=1e-12, abs_tol=1e-12):
                raise PriceAdjustmentError(
                    "pinned_price_adjustment_mismatch",
                    f"pinned action {aid} version {expected_version} quantity_factor mismatch",
                )
        resolved_rows.append(row)

    record = build_adjustment_record(
        anchor=pinned_anchor,
        applied_actions=resolved_rows,
        as_of=pinned_as_of,
        resolution="pinned",
        mode=mode,
    )
    expected_digest = pinned_adjustment.get("digest")
    if expected_digest is not None and str(expected_digest) != record["digest"]:
        raise PriceAdjustmentError(
            "pinned_price_adjustment_mismatch",
            f"pinned adjustment digest {expected_digest} differs from derived {record['digest']}",
        )
    return resolved_rows, record
