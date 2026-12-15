"""Strategy paper results: fills, costs and daily equity projected from owner rows.

Pure projection. Nothing here reads an owner, recomputes cash, positions or PnL,
or reads the paper runtime's hard-coded ``avg_slippage_bps``. Missing owner
values stay ``None``: a fill without fee and tax keys is "not recorded", never 0.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional

# Paper equity before this Taipei session was computed on books that were reset
# at each binding replacement (ledger owner decision 2026-12-06): not repaired,
# not comparable. Pages must name the start date.
LEDGER_CONTINUOUS_FROM = "2026-12-03"
FILL_RESPONSE_CAP = 500
LEDGER_MATCH_TOLERANCE = Decimal("0.01")
_TAIPEI = timezone(timedelta(hours=8))
_SECURITIES_TAX_KINDS = {"cash_share"}
_FUTURES_TAX_KINDS = {"stock_future"}


def _num(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _parse(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        parsed = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def taipei_session(market_price_as_of: Any) -> Optional[str]:
    """The trade session: the Taipei calendar date of the market price time."""
    parsed = _parse(market_price_as_of)
    return parsed.astimezone(_TAIPEI).date().isoformat() if parsed else None


def _round(value: Any) -> float:
    return round(float(value), 6)


def project_fill(event: Dict[str, Any]) -> Dict[str, Any]:
    metrics = event.get("metrics") if isinstance(event.get("metrics"), dict) else {}
    meta = event.get("metadata") if isinstance(event.get("metadata"), dict) else {}
    qty = _num(metrics.get("fill_quantity"))
    price = _num(metrics.get("fill_price"))
    multiplier = _num(meta.get("multiplier"))
    action = str(metrics.get("action") or "").strip().upper()
    side = action if action in {"BUY", "SELL"} else ("BUY" if (qty or 0) > 0 else "SELL" if (qty or 0) < 0 else None)
    fee, tax = _num(meta.get("fee")), _num(meta.get("tax"))
    session = taipei_session(meta.get("market_price_as_of"))
    if session is None and isinstance(meta.get("as_of_trading_day"), str):
        session = meta["as_of_trading_day"][:10]
    notional = abs(qty) * price * multiplier if None not in (qty, price, multiplier) else None
    return {
        "trade_session": session,
        "booked_at": event.get("created_at"),
        "side": side,
        "symbol": event.get("symbol"),
        "instrument_id": meta.get("instrument_id"),
        "instrument_kind": meta.get("kind"),
        "contract_month": meta.get("contract_month"),
        "quantity": abs(qty) if qty is not None else None,
        "price": price,
        "multiplier": multiplier,
        "notional": _round(notional) if notional is not None else None,
        "fee": fee,
        "tax": tax,
        "cost_recorded": fee is not None or tax is not None,
        "journey_id": event.get("journey_id"),
    }


def project_fills(history: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Every fill event, newest booking first (not capped)."""
    events = [e for e in history.get("events") or [] if isinstance(e, dict)]
    fills = [project_fill(e) for e in events]
    floor = datetime.min.replace(tzinfo=timezone.utc)
    # Order by the parsed instant (not the string: "...20Z" vs "...20.500Z"), ties by
    # the owner's chronological position reversed; booked_at keeps the owner's text.
    keyed = [((_parse(f.get("booked_at")) or floor), i) for i, f in enumerate(fills)]
    order = sorted(range(len(fills)), key=lambda i: keyed[i], reverse=True)
    return [fills[i] for i in order]


def _dec(value: Any) -> Decimal:
    return Decimal(repr(float(value))) if not isinstance(value, Decimal) else value


def project_costs(fills: List[Dict[str, Any]], account_facts: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    fee_total = tax_sec = tax_fut = tax_other = Decimal(0)
    fee_notional = fee_sum = Decimal(0)
    missing = 0
    for fill in fills:
        if not fill["cost_recorded"]:
            missing += 1
            continue
        fee, tax = _dec(fill["fee"] or 0.0), _dec(fill["tax"] or 0.0)
        fee_total += fee
        kind = fill["instrument_kind"]
        if kind in _SECURITIES_TAX_KINDS:
            tax_sec += tax
        elif kind in _FUTURES_TAX_KINDS:
            tax_fut += tax
        else:
            tax_other += tax
        if fill["notional"]:
            fee_sum += fee
            fee_notional += _dec(fill["notional"])
    cost_total = fee_total + tax_sec + tax_fut + tax_other
    facts = account_facts if isinstance(account_facts, dict) else None
    ledger_costs = _num(facts.get("total_costs")) if facts else None
    ledger_count = facts.get("fill_count") if facts and isinstance(facts.get("fill_count"), int) else None
    matches: Optional[bool] = None
    if ledger_costs is not None and ledger_count is not None:
        matches = abs(cost_total - _dec(ledger_costs)) <= LEDGER_MATCH_TOLERANCE and ledger_count == len(fills)
    return {
        "fee_total": _round(fee_total),
        "securities_tax_total": _round(tax_sec),
        "futures_tax_total": _round(tax_fut),
        "other_tax_total": _round(tax_other),
        "cost_total": _round(cost_total),
        "fills_without_cost_count": missing,
        "avg_fee_bps": _round(fee_sum / fee_notional * 10000) if fee_notional else None,
        "matches_ledger": matches,
        "history_fill_count": len(fills),
        "ledger_total_costs": ledger_costs,
        "ledger_fill_count": ledger_count,
    }


def owner_error_reason(error: Optional[BaseException]) -> str:
    """A safe, non-empty string code for an owner read failure (never an exception object).

    A typed owner reason (a string) is kept; a transport error that wraps another
    exception (``URLError(TimeoutError)``) is named after the wrapped one.
    """
    exc: Any = error
    for _ in range(6):
        if not isinstance(exc, BaseException):
            break
        reason = getattr(exc, "reason", None)
        if isinstance(reason, str) and reason.strip():
            return reason.strip()
        if not isinstance(reason, BaseException) or reason is exc:
            break
        exc = reason
    name = type(exc).__name__ if isinstance(exc, BaseException) else "unknown"
    return f"owner_read_failed:{name}"


def current_ledger_refusal(summary: Optional[Dict[str, Any]]) -> Optional[str]:
    """The owner code of a refusal newer than the stored book, else None."""
    book = summary.get("ledger_book") if isinstance(summary, dict) else None
    refusal = book.get("refusal") if isinstance(book, dict) else None
    if not isinstance(refusal, dict) or not refusal.get("code"):
        return None
    at, stored = _parse(refusal.get("at")), _parse(book.get("event_time"))
    later = at > stored if at is not None and stored is not None else str(refusal.get("at")) > str(book.get("event_time"))
    return str(refusal["code"]) if later else None


def project_slippage() -> Dict[str, Any]:
    """The paper runtime fills at the reference price; no owner models slippage."""
    return {"status": "not_modeled", "value_bps": None,
            "reason": "paper fills execute at the reference price; slippage is not modelled"}


def project_account(summary: Dict[str, Any], currency: Optional[str]) -> Dict[str, Any]:
    book = summary.get("ledger_book") if isinstance(summary.get("ledger_book"), dict) else {}
    facts = book.get("account_facts") if isinstance(book.get("account_facts"), dict) else {}
    return {
        "initial_cash": _num(facts.get("initial_cash")) if facts else _num(summary.get("initial_cash")),
        "cash": _num(facts.get("cash")),
        "realized_pnl": _num(facts.get("realized_pnl")),
        "total_costs": _num(facts.get("total_costs")),
        "fill_count": facts.get("fill_count") if isinstance(facts.get("fill_count"), int) else None,
        "currency": currency,
    }


def ledger_facts(summary: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Account facts of the published book; None when absent or a current refusal supersedes it."""
    if current_ledger_refusal(summary):
        return None
    book = summary.get("ledger_book") if isinstance(summary, dict) else None
    facts = book.get("account_facts") if isinstance(book, dict) else None
    return facts if isinstance(facts, dict) and facts else None


def first_fill_session(fills: Optional[List[Dict[str, Any]]]) -> Optional[str]:
    """Earliest trade_session over every fill of a complete history, else None.

    Must be given the full (uncapped) projected fills; the 500-row response cap
    never applies to it. None means "no first-fill evidence".
    """
    sessions = [f["trade_session"] for f in fills or [] if isinstance(f.get("trade_session"), str)]
    return min(sessions) if sessions else None


def project_equity(summary: Dict[str, Any], fills: Optional[List[Dict[str, Any]]] = None,
                   history: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Daily equity rows. ``fills`` is the complete projected history, or None when refused.

    Without complete first-fill evidence (history refused, or no fills) the
    boundary is applied conservatively; no first fill is inferred from the
    ledger turnover window or any other source. A complete history with no
    fills at all means the account never traded, so every row is kept.
    """
    facts = ledger_facts(summary) or {}
    initial_default = _num(facts.get("initial_cash")) or _num(summary.get("initial_cash"))
    first_session = first_fill_session(fills)
    if fills is None:
        started_before_cutoff = True
    elif first_session is None:
        started_before_cutoff = False
    else:
        started_before_cutoff = first_session < LEDGER_CONTINUOUS_FROM
    raw_rows = history.get("pool_equity_history") if isinstance(history, dict) else None
    raw_rows = raw_rows if isinstance(raw_rows, list) else []
    rows = [r for r in raw_rows if isinstance(r, dict) and isinstance(r.get("as_of"), str)]
    rows.sort(key=lambda r: r["as_of"])
    malformed = len(raw_rows) - len(rows)
    series: List[Dict[str, Any]] = []
    excluded = valued = unvalued = 0
    invalid = malformed
    for row in rows:
        session = row["as_of"][:10]
        if started_before_cutoff and session < LEDGER_CONTINUOUS_FROM:
            excluded += 1
            continue
        equity = _num(row.get("equity"))
        initial = _num(row.get("initial_cash")) or initial_default
        point: Dict[str, Any] = {"session": session, "equity": equity, "pnl": None,
                                 "return_on_initial_cash": None, "null_reason": None}
        if equity is None:
            # A dated owner row without a valuation stays in the series: the
            # session exists, its derived values are null, the owner reason is kept.
            point["null_reason"] = "equity_missing"
            unvalued += 1
        elif not initial:
            point["null_reason"] = "initial_cash_missing"
            unvalued += 1
        else:
            pnl = equity - initial
            point.update(pnl=_round(pnl), return_on_initial_cash=pnl / initial)
            valued += 1
        series.append(point)
    if started_before_cutoff:
        start = LEDGER_CONTINUOUS_FROM
        reason = ("Equity before 2026-12-03 was computed on books reset at each binding replacement; "
                  "the ledger owner decided on 2026-12-06 not to repair it, so the series starts 2026-12-03.")
    else:
        start = series[0]["session"] if series else None
        reason = "account started on or after 2026-12-03; every retained row is kept"
    retained = history.get("pool_risk_snapshot_retained_days") if isinstance(history, dict) else None
    retained = retained if isinstance(retained, int) and not isinstance(retained, bool) else None
    # The owner keeps more days than were received: never present the series as the whole history.
    incomplete = (None if retained is None else
                  "equity_history_incomplete" if retained > len(raw_rows) else None)
    if retained is None:
        incomplete = "owner_retained_days_missing"
    return {"series": series, "series_start": start, "series_start_reason": reason,
            "excluded_row_count": excluded, "invalid_row_count": invalid,
            "valued_row_count": valued, "unvalued_row_count": unvalued,
            "owner_retained_days": retained, "history_incomplete_reason": incomplete}


def equity_unavailable_reason(equity: Optional[Dict[str, Any]]) -> Optional[str]:
    """Why a projected equity section cannot be drawn, else None.

    A truly empty owner list (no rows at all, or none after the boundary) is a
    legitimate empty series. Retained rows with no valuation at all are not.
    """
    if not isinstance(equity, dict) or not equity.get("series"):
        return None
    if equity.get("valued_row_count"):
        return None
    reasons = sorted({p.get("null_reason") for p in equity["series"] if p.get("null_reason")})
    return reasons[0] if len(reasons) == 1 else "no_known_owner_valuation"
