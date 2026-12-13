"""Durable underlying-return attribution; no broker, capital or ledger writes."""
from __future__ import annotations

import copy
import json
import math
import os
import statistics
import time
import uuid
from datetime import datetime
from pathlib import Path


GROSS_BASIS = "underlying_gross_virtual"
# Exposure-fraction returns with Taiwan statutory costs on every exposure change.
# Not the gate's share-sized/cash-fill basis, so never labelled as it.
NET_BASIS = "underlying_exposure_fraction_net_taiwan_costs_equal_notional"
from services.foundation.reliable_delivery import atomic_write_text, sweep_stale_temp_siblings
from services.execution.lean_runtime.taiwan_cash_costs import (
    COMMISSION_RATE as _COMMISSION_RATE,
    EQUITY_TAX_RATE as _EQUITY_TAX_RATE,
    ETF_TAX_RATE as _ETF_TAX_RATE,
)


def _net_interval_costs(symbol, rows):
    """Fractional-notional cost of the exposure change made at each observation."""
    tax = _ETF_TAX_RATE if str(symbol).split(".")[0].startswith("00") else _EQUITY_TAX_RATE
    costs, held = [], 0.0
    for row in rows:
        change = row["exposure"] - held
        costs.append(_COMMISSION_RATE * abs(change) + tax * max(0.0, -change))
        held = row["exposure"]
    return costs


# One daily fill convention for every research/replay path (gate backtest, pool admission replay,
# member virtual book, expression replay, approved baselines): a decision computed from the close
# of session D takes effect at the OPEN of session D+1 with statutory costs.  A session without a
# usable open price gives no fill with a recorded reason; the close is never a fallback.
FILL_CONVENTION = "daily_decision_close_d_fills_open_d_plus_1"
LEGACY_FILL_CONVENTION = "daily_decision_close_fills_same_bar_close"
NO_OPEN_PRICE = "no_open_price"


def usable_open(value):
    """The observed open as a float, or ``None`` when absent or not a positive finite number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and value > 0 else None


def next_open_fills(rows):
    """Fills of per-session decisions under the shared convention.

    ``rows`` are ordered sessions ``{"exposure", "open", "close"[, "date"]}`` where ``exposure`` is
    decided from that session's close.  The decision of row ``i-1`` fills at ``rows[i]["open"]``;
    a missing open leaves the position unchanged and records ``no_open_price`` for that session.
    Returns one entry per session ``i >= 1``: ``{"index", "date", "decision_index", "price",
    "exposure_before", "exposure_after", "filled", "reason"}``.
    """
    held, out = 0.0, []
    for i in range(1, len(rows)):
        decided = rows[i - 1]["exposure"]
        price = usable_open(rows[i].get("open"))
        entry = {"index": i, "date": rows[i].get("date"), "decision_index": i - 1,
                 "price": price, "exposure_before": held, "decided_exposure": decided}
        if price is None:
            entry.update(filled=False, reason=NO_OPEN_PRICE, exposure_after=held)
        else:
            entry.update(filled=True, reason=None, exposure_after=decided)
            held = decided
        out.append(entry)
    return out


def next_open_net_returns(symbol, rows, *, liquidate_final=False, with_costs=True):
    """Per-session net exposure-fraction returns marked at the close with next-open fills.

    Session ``i`` earns the carried position over close(i-1)->open(i), the newly filled position
    over open(i)->close(i), less statutory costs on the exposure change filled at open(i).  An
    unfilled session carries the previous position close to close.  ``liquidate_final`` charges the
    exit of the last held position (an untouched window's mark-out at the last close).
    Returns ``(returns, fills)``.
    """
    fills = next_open_fills(rows)
    tax = _ETF_TAX_RATE if str(symbol).split(".")[0].startswith("00") else _EQUITY_TAX_RATE
    returns = []
    for fill in fills:
        i, before, after = fill["index"], fill["exposure_before"], fill["exposure_after"]
        prev_close, close = rows[i - 1]["close"], rows[i]["close"]
        if fill["filled"]:
            change = after - before
            value = before * (fill["price"] / prev_close - 1) + after * (close / fill["price"] - 1)
            if with_costs:
                value -= _COMMISSION_RATE * abs(change) + tax * max(0.0, -change)
        else:
            value = before * (close / prev_close - 1)
        returns.append(value)
    if liquidate_final and with_costs and fills:
        returns[-1] -= _COMMISSION_RATE * abs(fills[-1]["exposure_after"]) \
            + tax * max(0.0, fills[-1]["exposure_after"])
    return returns, fills


GATE_INIT_CASH = 100_000.0  # vectorbt adapter BacktestConfig.init_cash default
# pf.sharpe_ratio() with freq='1D' annualises with vectorbt's default year_freq=365 days.
GATE_PERIODS_PER_YEAR = 365


def _ordered_book_corporate_actions(book):
    raw = book.get("corporate_actions")
    if isinstance(raw, dict):
        items = list(raw.values())
    elif isinstance(raw, list):
        items = list(raw)
    else:
        return []
    return sorted(
        [dict(item) for item in items if isinstance(item, dict) and item.get("effective_date")],
        key=lambda item: (str(item.get("effective_date") or ""), str(item.get("action_id") or "")),
    )


def _adjusted_book_marks(rows, actions):
    """Apply official corporate-action ``price_factor`` to pre-ex-date marks.

    Pre-ex-date marks (``session < effective_date``) are multiplied by the
    product of ``price_factor`` of all corporate actions effective after that
    session and on/before the latest observation session, while preserving
    raw stored observations for ``_same_mark`` and ``complete_official_opens``.
    """
    if not rows:
        return [], 1.0
    last_session = mark_session(rows[-1]["event_time"])
    active = [a for a in actions if str(a.get("effective_date") or "") <= last_session]
    if not active:
        return [
            {
                "exposure": r["exposure"],
                "open": r.get("open"),
                "close": r["price"],
                "date": r["event_time"],
            }
            for r in rows
        ], 1.0
    from decimal import Decimal
    from fractions import Fraction
    from services.execution.lean_runtime.paper_runtime import validate_corporate_action_row

    marks = []
    first_session = mark_session(rows[0]["event_time"])
    total_units_frac = Fraction(1, 1)
    for act in active:
        if first_session < str(act["effective_date"]):
            norm_act, _err = validate_corporate_action_row(act)
            if norm_act is not None:
                total_units_frac *= Fraction(
                    int(norm_act["quantity_factor_numerator"]),
                    int(norm_act["quantity_factor_denominator"]),
                )
            else:
                total_units_frac *= Fraction(Decimal(str(float(act["quantity_factor"]))))
    total_units_factor = float(total_units_frac)
    for row in rows:
        session = mark_session(row["event_time"])
        pf = 1.0
        for act in active:
            if session < str(act["effective_date"]):
                pf *= float(act["price_factor"])
        opened = usable_open(row.get("open"))
        marks.append(
            {
                "exposure": row["exposure"],
                "open": (opened * pf) if opened is not None else None,
                "close": float(row["price"]) * pf,
                "date": row["event_time"],
            }
        )
    return marks, total_units_factor


def gate_basis_metrics(books, order_quantity, *, periods_per_year=GATE_PERIODS_PER_YEAR):
    """Replay the gate's share-sized cash portfolio from the recorded directions.

    Mirrors the vectorbt gate path: per instrument, a BUY/SELL view is a signed
    ``order_quantity``-share order filled at the mark (FLAT is no order), buys are
    capped by cash, commission on every fill plus sell tax, equity = cash + shares
    * mark from ``GATE_INIT_CASH``, Sharpe = mean/stdev(ddof=1)*sqrt(365) of the
    daily equity returns (annualised by vectorbt's year_freq=365 days, not 252), and the aggregate is the mean of per-instrument Sharpe
    and drawdown.  Returns ``(metrics, None)`` or ``(None, reason)``.
    """
    if isinstance(order_quantity, bool) or not isinstance(order_quantity, (int, float)) \
            or not math.isfinite(order_quantity) or order_quantity <= 0:
        return None, "order_quantity_unavailable"
    from services.execution.lean_runtime.paper_runtime import (
        compute_corporate_action_adjustment,
        validate_corporate_action_row,
    )

    sharpes, drawdowns, counts = [], [], []
    for book in books:
        rows = book["observations"]
        if any("direction" not in row for row in rows):
            return None, "direction_not_recorded"
        actions = _ordered_book_corporate_actions(book)
        tax = _ETF_TAX_RATE if str(book["symbol"]).split(".")[0].startswith("00") else _EQUITY_TAX_RATE
        cash, shares, previous, peak, drawdown = GATE_INIT_CASH, 0.0, GATE_INIT_CASH, None, 0.0
        returns = []
        for index, row in enumerate(rows):
            if index and actions and abs(shares) > 1e-12:
                prev_session = mark_session(rows[index - 1]["event_time"])
                cur_session = mark_session(row["event_time"])
                for act in actions:
                    eff = str(act.get("effective_date") or "")
                    if prev_session < eff <= cur_session:
                        norm_act, _err = validate_corporate_action_row(act)
                        eff_act = norm_act if norm_act is not None else act
                        calc = compute_corporate_action_adjustment(shares, 1.0, 1.0, eff_act)
                        cash += calc["cash_delta"]
                        shares = calc["quantity_after"]
            # The BUY/SELL decided at the previous close fills at this session's open.
            fill_price = usable_open(row.get("open"))
            price = row["price"]
            sign = rows[index - 1]["direction"] if index and fill_price is not None else 0
            if sign > 0:
                size = min(order_quantity, cash / (fill_price * (1 + _COMMISSION_RATE)))
                cash -= size * fill_price * (1 + _COMMISSION_RATE)
                shares += size
            elif sign < 0:
                cash += order_quantity * fill_price * (1 - _COMMISSION_RATE - tax)
                shares -= order_quantity
            equity = cash + shares * price
            returns.append(equity / previous - 1)
            previous = equity
            # vectorbt's max_drawdown peaks from the first bar's value, not init_cash.
            peak = equity if peak is None else max(peak, equity)
            drawdown = max(drawdown, (peak - equity) / peak)
        deviation = statistics.stdev(returns) if len(returns) > 1 else 0.0
        if deviation <= 0:
            return None, "insufficient_or_constant_returns"
        sharpes.append(statistics.mean(returns) / deviation * math.sqrt(periods_per_year))
        drawdowns.append(drawdown)
        counts.append(len(returns))
    if not sharpes:
        return None, "no_underlyings"
    from services.evolution.approved_baselines import RETURN_BASIS
    return {"sharpe_ratio": math.fsum(sharpes) / len(sharpes),
            "max_drawdown": math.fsum(drawdowns) / len(drawdowns),
            "observation_count": min(counts), "basis": RETURN_BASIS,
            "periods_per_year": periods_per_year, "order_quantity": order_quantity,
            "init_cash": GATE_INIT_CASH, "fill_convention": FILL_CONVENTION,
            "is_real_order": False}, None


def virtual_book_metrics(returns, *, periods_per_year=252, basis=GROSS_BASIS):
    equity = peak = 1.0
    drawdown = 0.0
    for value in returns:
        if not math.isfinite(value):
            raise ValueError("virtual returns must be finite")
        equity *= 1 + value
        peak = max(peak, equity)
        drawdown = max(drawdown, (peak - equity) / peak)
    deviation = statistics.stdev(returns) if len(returns) > 1 else 0.0
    return {"return_series": list(returns), "total_return": equity - 1,
            "sharpe_ratio": statistics.mean(returns) / deviation * math.sqrt(periods_per_year)
            if deviation > 0 else None,
            "sharpe_undefined_reason": None if deviation > 0 else "insufficient_or_constant_returns",
            "max_drawdown": drawdown, "observation_count": len(returns),
            "basis": basis, "periods_per_year": periods_per_year,
            "is_real_order": False}


# since_inception rule.  A member book states ``since_inception: true`` only when its history starts at
# the member's admission to the pool: a member view carried the pool admission time (``joined_at``),
# which the book records once as ``admitted_at``, and the first recorded mark falls on or after the admission date and
# within ADMISSION_FIRST_MARK_GRACE_DAYS calendar days of it (a weekend/holiday gap to the next
# session).  The admission time is stored on the book (``admitted_at``) and never rewritten; carried
# books keep the original one, and a book without one (no view carried ``joined_at`` yet, or written
# by an earlier runtime version) records the first carried value.  A book with no ``admitted_at``, a
# first mark before admission or too long after it are all ``since_inception: false`` -- unknown
# history is never presented as complete.
ADMISSION_FIRST_MARK_GRACE_DAYS = 5


def _since_inception(book):
    return _since_inception_reason(book) is None


def _since_inception_reason(book):
    """``None`` when the book's history starts at admission, else why it does not."""
    joined, rows = book.get("admitted_at"), book.get("observations")
    unmoved = (book.get("session_correction") or {}).get("unmoved")
    if unmoved:
        # A settlement row that could not be moved to its decision session: the history is dated wrong.
        return UNCORRECTED_ROWS + ":" + ",".join(sorted(set(unmoved.values())))
    if not joined:
        return "admission_time_unknown"
    if not rows:
        return "no_observation"
    fill = book.get("admission_fill")
    if isinstance(fill, dict) and fill.get("gaps"):
        # A session between admission and the first live mark that neither recorded views nor the
        # governed replay produced: the history is incomplete, never presented as since inception.
        return "admission_gap_unfilled:" + ",".join(sorted({g["reason"] for g in fill["gaps"]}))
    if isinstance(fill, dict) and fill.get("sessions") and rows[0]["event_time"][:10] == fill["sessions"][0]:
        # Every governed session from admission was filled: the history starts at the first session on
        # or after admission, even when a long market holiday puts it past the grace days.
        return None
    try:
        start = datetime.fromisoformat(str(joined).replace("Z", "+00:00")).date()
        first = datetime.fromisoformat(rows[0]["event_time"].replace("Z", "+00:00")).date()
    except (ValueError, TypeError, KeyError):
        return "admission_or_mark_time_invalid"
    if first < start:
        return "first_mark_before_admission"
    if (first - start).days > ADMISSION_FIRST_MARK_GRACE_DAYS:
        return "first_mark_later_than_admission_grace"
    return None


# Admission fill (MEMBER-BOOK-ADMISSION-GAP-FILL-20261126).  A book whose first mark is later than its
# admission plus ADMISSION_FIRST_MARK_GRACE_DAYS is completed once, from the first governed trading
# session on or after the admission date up to (not including) its first live mark.  Recorded member
# views come first: books of the same member written under earlier binding files are carried in as they
# were recorded.  Every remaining session comes only from ``history_source`` -- in the runtime the
# existing pool admission replay (``services.research.pool_admission._replay``: registry interpreter,
# envelope netting, close-decided exposure filled at the next open) on the governed daily bars -- and
# names its source in ``source_ref``.  A session neither source produces stays a gap with its reason and
# the book stays ``since_inception: false``.  Live observations are never changed; filled rows are only
# inserted before the first live mark.  The outcome is recorded on the book as ``admission_fill`` so a
# carried book (restart, envelope or binding replacement) never fills again; a fill that left gaps is
# retried at most once per process (the source may have become available) and adds only missing sessions.
ADMISSION_REPLAY_SOURCE_PREFIX = "governed-replay:"


def _mark_date(event_time):
    return datetime.fromisoformat(str(event_time).replace("Z", "+00:00")).date()


def admission_gap_sessions(admitted_at, first_event_time, trading_day):
    """Governed trading sessions from the admission date up to the day before the first live mark."""
    from datetime import timedelta
    start, end = _mark_date(admitted_at), _mark_date(first_event_time)
    days, day = [], start
    while day < end:
        if trading_day(day):
            days.append(day.isoformat())
        day += timedelta(days=1)
    return days


def _session_event_time(session, first_event_time):
    """The live first mark's time of day (and offset) on ``session``: filled rows sort like live rows."""
    from datetime import date as _date
    first = datetime.fromisoformat(str(first_event_time).replace("Z", "+00:00"))
    shifted = first + (_date.fromisoformat(session) - first.date())
    text = shifted.isoformat()
    return text.replace("+00:00", "Z") if str(first_event_time).endswith("Z") else text


def _required_warmup_days(artifact):
    from services.registry.portfolio_envelope import required_portfolio_history

    warmup = max(required_portfolio_history(artifact) - 1, 0)
    logic = artifact.get("strategy_logic") or {}
    params = artifact.get("parameters") or {}
    hold = (logic.get("exit") or {}).get("max_holding_bars")
    if isinstance(hold, dict) and "const_param" in hold:
        val = params.get(hold["const_param"])
        if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
            warmup += int(val)
    return warmup


def _prepare_replay_dataset(dataset):
    """Prepare a governed daily dataset for ``pool_admission._replay`` without the backtest gate's
    two-instrument / thirty-bar floor, so a one-symbol member fill reads only its own symbol and sessions."""
    from services.research.vectorbt.adapter.vectorbt_adapter import (
        GovernedVectorbtInputAdapter,
        PreparedVectorbtDataset,
        REQUIRED_OHLCV_FIELDS,
        VectorbtWorkflowError,
        normalize_data_frequency,
    )

    adapter = GovernedVectorbtInputAdapter()
    dataset_id = adapter._req_str(dataset, "dataset_id")
    strategy_id = adapter._req_str(dataset, "strategy_id")
    source_dataset_refs = tuple(adapter._normalize_refs(dataset))
    source_strategy_spec_id = adapter._opt_str(dataset.get("source_strategy_spec_id"))
    data_frequency = normalize_data_frequency(adapter._opt_str(dataset.get("data_frequency")) or "daily")
    if data_frequency not in ("daily", "1d"):
        raise ValueError("backtest_requires_daily_bars")
    records = dataset.get("records")
    if not isinstance(records, (list, tuple)) or not records:
        raise VectorbtWorkflowError("dataset.records must be a non-empty list of OHLCV dicts")
    by_inst = {}
    for rec in records:
        if not isinstance(rec, dict):
            raise VectorbtWorkflowError("Each record must be a mapping")
        inst = adapter._req_str(rec, "instrument")
        day = adapter._req_iso_date(rec, "date", inst)
        bar = []
        for field in REQUIRED_OHLCV_FIELDS:
            val = rec.get(field)
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                raise VectorbtWorkflowError(f"record for {inst} missing numeric field '{field}'")
            bar.append(float(val))
        extras = {
            str(k): float(v)
            for k, v in rec.items()
            if k not in {"instrument", "date", *REQUIRED_OHLCV_FIELDS}
            and isinstance(v, (int, float))
            and not isinstance(v, bool)
        }
        if isinstance(rec.get("features"), dict):
            for fk, fv in rec["features"].items():
                if isinstance(fv, (int, float)) and not isinstance(fv, bool):
                    extras[str(fk)] = float(fv)
        by_inst.setdefault(inst, []).append((day, tuple(bar), extras))
    instruments = tuple(sorted(by_inst))
    bars_per_inst, ohlcv_by_inst, dates_by_inst, features_by_inst = {}, {}, {}, {}
    raw_features = dataset.get("features_by_instrument") or dataset.get("features")
    for inst in instruments:
        ordered = sorted(by_inst[inst], key=lambda item: item[0])
        dates = tuple(item[0] for item in ordered)
        bars = tuple(item[1] for item in ordered)
        extras_list = [item[2] for item in ordered]
        bars_per_inst[inst] = len(bars)
        ohlcv_by_inst[inst] = bars
        dates_by_inst[inst] = dates
        inst_features = {
            "open": [b[0] for b in bars],
            "high": [b[1] for b in bars],
            "low": [b[2] for b in bars],
            "close": [b[3] for b in bars],
            "volume": [b[4] for b in bars],
        }
        for ek in sorted({k for ex in extras_list for k in ex}):
            if all(ek in ex for ex in extras_list):
                inst_features[ek] = [ex[ek] for ex in extras_list]
        if isinstance(raw_features, dict):
            if inst in raw_features and isinstance(raw_features[inst], dict):
                for fk, fv in raw_features[inst].items():
                    inst_features[str(fk)] = fv
            else:
                for fk, fv in raw_features.items():
                    if fk not in instruments:
                        inst_features[str(fk)] = fv
        features_by_inst[inst] = inst_features
    return PreparedVectorbtDataset(
        dataset_id=dataset_id,
        strategy_id=strategy_id,
        source_dataset_refs=source_dataset_refs,
        source_strategy_spec_id=source_strategy_spec_id,
        instruments=instruments,
        bars_per_instrument=bars_per_inst,
        ohlcv_by_instrument=ohlcv_by_inst,
        data_frequency=data_frequency,
        num_instruments=len(instruments),
        total_bars=sum(bars_per_inst.values()),
        dates_by_instrument=dates_by_inst,
        features_by_instrument=features_by_inst,
        candidate_pool_market=copy.deepcopy(dataset.get("candidate_pool_market")),
    )


def governed_admission_replay_source(*, entry_reader, tenant_id, env=None, dataset_resolver=None, now=None):
    """Admission fill source of the runtime: the existing pool admission replay on governed daily bars.

    The member's immutable strategy artifact is read from the registry owner (``entry_reader(artifact_ref,
    tenant_id)``, the reader the member baselines already use) and must carry the member's checksum; the
    dataset is read from the stored daily bars
    (``services.research.governed_market_dataset.resolve_governed_dataset``) for only the member's own
    symbols and the sessions it needs (plus warmup); the per-session views come
    from ``services.research.pool_admission._replay`` (``rows_out``), so no second replay exists.  Any
    failure raises with its reason and the caller leaves the sessions as gaps.  One registry read and one
    dataset build per (member, checksum) per process.
    """
    cache = {}

    def build(member_id, member, sessions):
        from services.execution.shioaji_adapter import normalize_taiwan_symbol
        from services.research.pool_admission import _replay

        entry = entry_reader(member_id, tenant_id) if callable(entry_reader) else None
        if not entry:
            raise ValueError("member_artifact_not_in_registry")
        if entry.get("checksum") != member["checksum"]:
            raise ValueError("member_artifact_checksum_mismatch")
        artifact = ((entry.get("metadata") or {}).get("strategy_artifact"))
        if not isinstance(artifact, dict):
            raise ValueError("member_strategy_artifact_missing")
        if dataset_resolver is None:
            from services.research.governed_market_dataset import resolve_governed_dataset as resolver
        else:
            resolver = dataset_resolver
        dataset = resolver(
            symbols=list(artifact["parameters"]["symbols"]),
            sessions=list(sessions),
            warmup_days=_required_warmup_days(artifact),
            min_instruments=1,
            strategy_id=str(member_id),
            now=now,
            env=env,
        )
        prepared = _prepare_replay_dataset(dataset)
        return normalize_taiwan_symbol, _replay, prepared, artifact

    def source(member_id, member, symbol, sessions):
        key = (member_id, member["checksum"])
        if key not in cache:
            try:
                cache[key] = build(member_id, member, sessions)
            except Exception as exc:  # noqa: BLE001 - remembered so one failure is not retried per mark
                cache[key] = exc
        built = cache[key]
        if isinstance(built, Exception):
            raise built
        normalize, replay, prepared, artifact = built
        wanted = normalize(symbol)
        instrument = next((i for i in prepared.instruments if normalize(i) == wanted), None)
        if instrument is None:
            raise ValueError("book_symbol_not_in_governed_dataset")
        calendar = [str(day)[:10] for day in prepared.dates_by_instrument[instrument]]
        native = dict(zip(calendar, prepared.dates_by_instrument[instrument]))
        dates = [native[day] for day in sessions if day in native]
        gaps = {day: "session_not_in_governed_dataset" for day in sessions if day not in native}
        rows_out = []
        if dates:
            replay(prepared, artifact, dates, rows_out=rows_out)
        rows = {str(r["date"])[:10]: r for r in rows_out if normalize(r["symbol"]) == wanted}
        for day in sessions:
            if day not in rows and day not in gaps:
                gaps[day] = "replay_gave_no_view_for_session"
        return {"source_ref": f"{ADMISSION_REPLAY_SOURCE_PREFIX}{prepared.dataset_id}:pool_admission._replay",
                "rows": rows, "gaps": gaps}

    return source


def _default_trading_day(day):
    from services.execution.lean_runtime.instrument_candidates import is_trading_day
    return is_trading_day(day)


# One row per trading session, dated on the session whose close decided it
# (MEMBER-BOOK-DECISION-SESSION-MARKS-20261210).  A daily decision is parked and reaches the book only
# when it settles, one session later or more; it is observed with its DECISION bar (session D), never with
# the settlement price and time, so ``next_open_fills`` fills it at the open of D+1 like the paper order.
# Every governed trading session after the first row has a row: a session whose decision has not settled
# (or never will: expired, superseded, stopped by a pause) is a ``carried`` row priced from the governed
# daily bar, keeping the exposure decided before it with ``direction: 0`` (no order).  When that session's
# decision settles it is attached to the carried row once; the row keeps its governed prices.  A session
# whose bar is not stored yet gets no row and is retried; a stored bar without a close (not traded) gets
# no row and its reason is kept in ``session_marks.unmarked``.
#
# Rows written before this rule hold the settlement of session T: dated at T's 09:00 open with T's open as
# the price, and the decision of the session before T.  Each is moved once to that session with its
# governed open and close (or dropped when that session already holds the same exposure); the originals
# stay in ``session_correction``.  A row at the session open that cannot be proven to be such a settlement,
# or whose bars are not stored, is left as recorded, listed in ``session_correction.unmoved`` (retried on
# later passes) and makes the book ``since_inception: false``.
SESSION_OPEN_TIME = "09:00:00"
SESSION_CLOSE_TIME = "13:30:00"
SESSION_PASS_INTERVAL_SECONDS = 900
CORRECTION_REASON = "settlement_observation_was_dated_on_the_settlement_session"
UNCORRECTED_ROWS = "settlement_rows_not_corrected"

# Official open completion (MEMBER-BOOK-OFFICIAL-OPEN-COMPLETION-20261201; pre-feed boundary
# MEMBER-BOOK-PRE-OFFICIAL-FEED-OPEN-R1-20261208).  A mark observed with its decision bar carries the
# collector same-day close; source ingest drops that bar's open (only an official open counts), so such a
# mark is recorded with ``open: null`` and the decision of the previous mark does not fill.  Once the official
# daily bar of the mark's session is in the governed daily bars store, the null open is completed -- once --
# with that bar's official session open.  From ``OFFICIAL_FEED_START`` onward only rows of the tw-official
# lineage are read; a relay or collector open is never used.  For sessions strictly before
# ``OFFICIAL_FEED_START`` (which the latest-day OpenAPI feed can never retroactively supply), a stored
# tw-official row is used when present; otherwise the governed exchange-published daily bar that the
# admission fill already reads (``PRE_OFFICIAL_FEED_EXCHANGE_LINEAGE_PREFIXES``) completes a null open when
# traded with a usable open (or gives the existing named ``no_official_open`` reason when ``not_traded``).
# Completion never changes close, exposure, direction, source_ref or event_time: its only row write is
# ``open: null -> completed open``.  A recorded open that differs from the governed bar is left as recorded
# and reported (``open_mismatch``); a session the store does not have yet stays null and is retried on a
# later pass; a session with no usable open (not traded / suspended) stays ``no_open_price`` with its named
# reason.  The book-level ``official_open`` record names the source of every completion and the reason of
# every session without an official open.
OFFICIAL_OPEN_LINEAGE_PREFIX = "tw-official:"
# Fixed official-feed start session: first trading day delivered by the scheduled connector
# tw-twse-tpex-official-market, from read-only hosted daily_bars scan 2026-12-08T11:34Z (5724fc3b,
# official-first-1134.txt). 2026-11-20 (gen 79) holds 96 tw-official rows from first scheduled run
# ingest-141a211ba11c (openapi STOCK_DAY_ALL serves only the latest day, so earlier sessions can never
# arrive through it). 2026-10-27..2026-11-13 and 2026-11-17..2026-11-19 hold 0 tw-official rows;
# 2026-11-16 (gen 13) holds 88 tw-official rows written by the one-off capture repair run
# repair-available-time-2026-11-16 (not the scheduled feed), so those repair rows do not move this start.
OFFICIAL_FEED_START = "2026-11-20"
PRE_OFFICIAL_FEED_EXCHANGE_LINEAGE_PREFIXES = (
    "collector:collector-tw-twse-price-history:",
    "collector:collector-tw-tpex-price-history:",
)
_OFFICIAL_WATERMARK_LOOKBACK = 8
NO_OFFICIAL_OPEN = "no_official_open"
_TAIPEI_OFFSET_HOURS = 8
_OFFICIAL_OPEN_KEYS = ("completed", "no_official_open", "open_mismatch")


def mark_session(event_time):
    """Asia/Taipei session date (ISO) of a mark's event time."""
    from datetime import timedelta, timezone
    at = datetime.fromisoformat(str(event_time).replace("Z", "+00:00"))
    if at.tzinfo is None:
        raise ValueError("virtual book mark requires timezone")
    return at.astimezone(timezone(timedelta(hours=_TAIPEI_OFFSET_HOURS))).date().isoformat()


def _positive(row, name):
    """``{name: float}`` when the stored row has a usable positive value, else ``{}``."""
    value = usable_open(row.get(name))
    return {} if value is None else {name: value}


def governed_official_open_source(*, root=None, env=None):
    """Official session opens and closes from the governed daily bars store (``DailyBarsReader``, read only).

    This is the store the member book admission fill already reads on hosted (MEMBER-BOOK-FILL-HOSTED-
    READER-20261127).  ``source(symbol, sessions)`` returns ``{"latest_official_bar": <newest stored trade
    date with a tw-official row, or None>, "sessions": {session: result}}`` where ``result`` is ``{"open": float, "source_ref":
    "daily_bars:<date>:<source_id>"}`` or ``{"no_official_open": reason, "source_ref": ...}``, each with
    ``"close"`` when the same row has a usable close.
    Sessions on or after ``OFFICIAL_FEED_START`` read only ``tw-official:`` rows; a session not stored yet
    or holding only another lineage is left out (retried later).  Sessions before ``OFFICIAL_FEED_START``
    prefer a stored ``tw-official:`` row when present, otherwise use the governed exchange-published daily
    bar (``PRE_OFFICIAL_FEED_EXCHANGE_LINEAGE_PREFIXES``) when traded with a usable open (or record
    ``not_traded`` as ``no_official_open``).  ``latest_official_bar`` always reflects only ``tw-official:``
    rows.  One bounded read per requested session; any store fault raises and the caller leaves the rows
    unchanged.
    """
    def source(symbol, sessions):
        from services.research.governed_market_dataset import _reader, store_root

        reader = _reader(Path(root) if root is not None else store_root(env))
        try:
            stored = set(reader.trade_dates())
            out = {}
            checked = {}

            def day_rows(day):
                if day not in checked:
                    rows = reader.read_range(
                        symbol, day, day, any_form=True,
                        columns=["symbol", "trade_date", "open", "close", "source_id", "trading_status"])
                    checked[day] = [r for r in rows if str(r.get("trade_date"))[:10] == day]
                return checked[day]

            def official_rows(day):
                return [r for r in day_rows(day)
                        if str(r.get("source_id") or "").startswith(OFFICIAL_OPEN_LINEAGE_PREFIX)]

            for day in sorted(set(sessions)):
                if day not in stored:
                    continue
                official = official_rows(day)
                if official:
                    row = official[0]
                    ref = f"daily_bars:{day}:{row['source_id']}"
                    if row.get("trading_status") == "not_traded":
                        out[day] = {"no_official_open": "not_traded", "source_ref": ref}
                    elif usable_open(row.get("open")) is None:
                        out[day] = {"no_official_open": "official_open_missing", "source_ref": ref}
                    else:
                        out[day] = {"open": float(row["open"]), "source_ref": ref}
                    out[day].update(_positive(row, "close"))
                    continue
                if day >= OFFICIAL_FEED_START:
                    continue
                exchange = [
                    r for r in day_rows(day)
                    if str(r.get("source_id") or "").startswith(PRE_OFFICIAL_FEED_EXCHANGE_LINEAGE_PREFIXES)
                ]
                if not exchange:
                    continue
                traded = [
                    r for r in exchange
                    if r.get("trading_status") in (None, "traded") and usable_open(r.get("open")) is not None
                ]
                if traded:
                    row = traded[0]
                    out[day] = {"open": float(row["open"]), "source_ref": f"daily_bars:{day}:{row['source_id']}",
                                **_positive(row, "close")}
                    continue
                not_traded = [r for r in exchange if r.get("trading_status") == "not_traded"]
                if not_traded:
                    row = not_traded[0]
                    out[day] = {"no_official_open": "not_traded", "source_ref": f"daily_bars:{day}:{row['source_id']}",
                                **_positive(row, "close")}
            # the watermark is the newest stored date with a verified tw-official row, never a raw manifest
            # date (collector-only days do not count); the walk back is bounded
            latest = None
            for day in sorted(stored, reverse=True)[:_OFFICIAL_WATERMARK_LOOKBACK]:
                if official_rows(day):
                    latest = day
                    break
            return {"latest_official_bar": latest, "sessions": out}
        finally:
            pool = getattr(reader, "_pool", None)
            if pool is not None:
                pool.shutdown(wait=False)

    # Session marking and the settlement-row correction need closes; a source that only serves opens
    # is only asked to complete them.
    source.serves_closes = True
    return source


def governed_corporate_action_source(*, root=None, env=None, reader=None):
    """Read-only official Taiwan corporate actions for member virtual book adjustments."""
    def source(symbol, start_session, end_session):
        from services.execution.lean_runtime.paper_runtime import (
            read_governed_corporate_actions,
            resolve_corporate_action_store_root,
        )
        from services.source_ingestion.corporate_action_reader import (
            CorporateActionUnavailable,
            _path as _ca_db_path,
        )

        if reader is None:
            store_root = resolve_corporate_action_store_root(root, env=env)
            if not _ca_db_path(store_root).is_file():
                return []
        try:
            res = read_governed_corporate_actions(
                [symbol],
                start_session,
                end_session,
                root=root,
                reader=reader,
            )
        except CorporateActionUnavailable:
            return []
        return list(res.get("actions") or [])

    return source


def _official_open_summary(books):
    """Member-level view of the books' official open records (empty when none was ever completed).

    ``unresolved`` lists every observation of every underlying -- the first one included, which no fill
    covers -- whose open is still null without a named no-official-open reason; ``observations`` gives each
    underlying's observation count and first session, so a reader can tell the coverage is complete."""
    completed, no_official, mismatch, latest, unresolved, coverage = 0, [], [], [], [], []
    for book in books:
        record = book.get("official_open") or {}
        named = record.get("no_official_open") or {}
        completed += len(record.get("completed") or {})
        no_official += [{"symbol": book["symbol"], "event_time": t, **v} for t, v in sorted(named.items())]
        mismatch += [{"symbol": book["symbol"], "event_time": t, **v}
                     for t, v in sorted((record.get("open_mismatch") or {}).items())]
        latest.append(record.get("latest_official_bar"))
        rows = book.get("observations") or []
        unresolved += [{"symbol": book["symbol"], "event_time": r["event_time"],
                        "session": mark_session(r["event_time"])}
                       for r in rows if usable_open(r.get("open")) is None and r["event_time"] not in named]
        coverage.append({"symbol": book["symbol"], "count": len(rows),
                         "first_session": mark_session(rows[0]["event_time"]) if rows else None})
    if not (completed or no_official or mismatch or any(latest)):
        return {}
    return {"official_open": {"completed": completed, "no_official_open": no_official,
                              "latest_official_bar": min(latest) if all(latest) else None,
                              "unresolved": unresolved, "observations": coverage},
            "open_mismatch": mismatch}


def _official_ref(source_ref, session):
    """True only for a governed daily bars row of ``session`` with tw-official lineage."""
    parts = str(source_ref or "").split(":", 2)
    return len(parts) == 3 and parts[0] == "daily_bars" and parts[1] == session \
        and parts[2].startswith(OFFICIAL_OPEN_LINEAGE_PREFIX)


def _completion_ref(source_ref, session):
    """True for a governed daily bars row eligible to complete ``session``'s open.

    Sessions on or after ``OFFICIAL_FEED_START`` accept only ``tw-official:`` rows; sessions strictly
    before ``OFFICIAL_FEED_START`` also accept the governed exchange-published daily bar lineages
    (``PRE_OFFICIAL_FEED_EXCHANGE_LINEAGE_PREFIXES``).
    """
    if _official_ref(source_ref, session):
        return True
    if not isinstance(session, str) or len(session) != 10 or session >= OFFICIAL_FEED_START:
        return False
    parts = str(source_ref or "").split(":", 2)
    return len(parts) == 3 and parts[0] == "daily_bars" and parts[1] == session \
        and parts[2].startswith(PRE_OFFICIAL_FEED_EXCHANGE_LINEAGE_PREFIXES)


def _book_identity(book):
    """Immutable identity of one member book: the comparison state of recorded opens is keyed by it."""
    return (book.get("binding_id"), book.get("envelope_checksum"), book.get("member_id"), book.get("symbol"))


def _taipei(event_time):
    from datetime import timedelta, timezone
    at = datetime.fromisoformat(str(event_time).replace("Z", "+00:00"))
    return at.astimezone(timezone(timedelta(hours=_TAIPEI_OFFSET_HOURS)))


def _row_at(row):
    return datetime.fromisoformat(row["event_time"].replace("Z", "+00:00"))


def _session_close_time(session):
    return f"{session}T{SESSION_CLOSE_TIME}+08:00"


def _is_session_open_time(event_time):
    return _taipei(event_time).time().isoformat() == SESSION_OPEN_TIME


def _is_settlement_row(row):
    """A recorded mark dated at a session open: the shape a settlement observation had.  Replayed
    admission rows copy that time of day and are decision rows; moved and carried rows never match."""
    return not row.get("carried") and "moved_from" not in row \
        and not str(row.get("source_ref") or "").startswith(ADMISSION_REPLAY_SOURCE_PREFIX) \
        and _is_session_open_time(row["event_time"])


def _same_exposure(left, right):
    return math.isclose(left["exposure"], right["exposure"], rel_tol=0.0, abs_tol=1e-9)


def _last_decision_at(book):
    """Time of the newest row that holds a decision (carried session marks are not observations)."""
    return max((_row_at(r) for r in book["observations"] if not r.get("carried")), default=None)


def _carry_exposures(rows):
    """Carried rows hold whatever was decided before them."""
    for previous, row in zip(rows, rows[1:]):
        if row.get("carried"):
            row["exposure"] = previous["exposure"]


def _attach_decision(row, decision, *, event_time, price, opened):
    """Put a session's settled decision on its carried row; the governed prices stay."""
    row.pop("carried")
    row.update(exposure=decision["exposure"], source_ref=decision["source_ref"],
               attached={"event_time": event_time, "price": price, "open": opened})
    if "direction" in decision:
        row["direction"] = decision["direction"]


def _same_mark(prior, observation, book):
    """A re-observation of a recorded bar is the same mark.  The one tolerated difference: the runtime
    re-observes with the decision bar's null open after that open was completed from the official bar."""
    if prior == observation:
        return True
    completed = (book.get("official_open") or {}).get("completed") or {}
    if observation.get("open") is None and prior.get("open") is not None and prior["event_time"] in completed:
        return {k: v for k, v in prior.items() if k != "open"} == \
            {k: v for k, v in observation.items() if k != "open"}
    return False


class MemberVirtualBooks:
    def __init__(self, path=None, *, legacy_paths=(), history_source=None, trading_day=None,
                 official_open_source=None, corporate_action_source=None):
        """``legacy_paths``: earlier per-binding book files of this persona, read once to carry a member's
        recorded marks into this store.  ``history_source(member_id, member, symbol, sessions)`` returns
        ``{"source_ref", "rows": {session: {"exposure", "direction", "open", "close"}}, "gaps": {session:
        reason}}`` for the admission fill (or raises with the reason); without one no session is filled.
        ``official_open_source(symbol, sessions)`` (see ``governed_official_open_source``) completes null
        opens; without one no open is completed.  ``corporate_action_source(symbol, start_session,
        end_session)`` returns governed ``tw_corporate_action`` rows for unit and mark adjustment."""
        self.path = Path(path) if path else None
        self.legacy_paths = [Path(p) for p in legacy_paths]
        self.history_source = history_source
        self.trading_day = trading_day or _default_trading_day
        self.official_open_source = official_open_source
        self.corporate_action_source = corporate_action_source
        self._legacy_books = None
        self._fill_attempted = set()
        # (book identity, event_time) of recorded (non-null) opens already compared with the official open
        # in this process: each book's row is compared at most once per process, never once per pass.  The
        # official source reads are shared per pass (``cache``); the comparison state is per book, so two
        # members holding the same symbol and session are each compared and reported.  A pass collects
        # its comparisons in a pending set that joins this one only after the pass's candidate was
        # validated and persisted: a rejected observation or failed write leaves the rows to be compared
        # (and any mismatch reported) again.
        self._open_checked = set()
        # Sessions are marked on every observe and by ``snapshot`` at most once per interval, so a
        # runtime with no settling decision (paused, nothing parked) still marks each session.
        self._in_pass = False
        self._last_pass = time.monotonic()
        if self.path:
            sweep_stale_temp_siblings(self.path)
        self.books = {}
        if self.path and self.path.exists():
            state = json.loads(self.path.read_text())
            if state.get("schema_version") != "member_virtual_books.v1":
                raise ValueError("unsupported virtual book schema")
            self.books = state["books"]
            self.snapshot()  # reject corrupt metrics before accepting new observations

    def observe(self, **observation):
        was_in_pass, self._in_pass = self._in_pass, True
        try:
            if self.path is None:
                return self._observe(**observation)
            import fcntl
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with Path(str(self.path) + ".lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                try:
                    if self.path.exists():
                        self.books = MemberVirtualBooks(self.path).books
                    return self._observe(**observation)
                finally:
                    fcntl.flock(lock, fcntl.LOCK_UN)
        finally:
            self._in_pass = was_in_pass

    def _observe(self, *, binding_id, envelope_checksum, symbol, event_time,
                price, source_ref, members, bar_frequency, open_price=None):
        if not source_ref or not event_time or not members:
            raise ValueError("virtual book requires source, time and pinned member views")
        at = datetime.fromisoformat(str(event_time).replace("Z", "+00:00"))
        if at.tzinfo is None:
            raise ValueError("virtual book mark requires timezone")
        if isinstance(price, bool) or not isinstance(price, (int, float)) or not math.isfinite(price) or price <= 0:
            raise ValueError("virtual book mark must be positive and finite")
        # Annualisation is only defined for the currently supported daily bars.
        if bar_frequency not in {"1d", "d", "daily", "1day"}:
            raise ValueError("virtual book annualisation requires daily bar cadence")
        candidate = copy.deepcopy(self.books)
        current_keys = set()
        official_cache = {}
        ca_cache = {}
        open_checked = set()
        for member_id, member in members.items():
            key = json.dumps([binding_id, envelope_checksum, member_id, symbol])
            if key not in candidate:
                # A pool publication changes the envelope/binding, not an
                # unchanged member's virtual strategy. Carry only the exact
                # immutable member/symbol history in this persona-scoped store.
                prior = [b for b in candidate.values() if b["member_id"] == member_id
                         and b["artifact_id"] == member["artifact_id"] and b["checksum"] == member["checksum"]
                         and b["version"] == member["version"] and b["symbol"] == symbol
                         and b["underlying_count"] == member.get("underlying_count", 1)]
                if prior:
                    latest = max(prior, key=_last_decision_at)
                    if at <= _last_decision_at(latest):
                        # Duplicate/noop observation of a retired envelope must not
                        # move the current book back to its obsolete scope.
                        key = json.dumps([latest["binding_id"], latest["envelope_checksum"], member_id, symbol])
                    else:
                        carried = copy.deepcopy(latest)
                        carried.update(binding_id=binding_id, envelope_checksum=envelope_checksum,
                                       virtual_only=member["virtual_only"])
                        candidate[key] = carried
                else:
                    # A replay of a replaced member version cannot reconstruct its
                    # discarded scope and delete that member's newer current book.
                    newer = [b for b in candidate.values() if b["member_id"] == member_id
                             and b["symbol"] == symbol and b["observations"]
                             and at <= _last_decision_at(b)]
                    if newer:
                        current_keys.update(json.dumps([b["binding_id"], b["envelope_checksum"], member_id, symbol])
                                            for b in newer)
                        continue
                    legacy = self._carry_legacy(member_id, member, symbol)
                    if legacy is not None:
                        legacy.update(binding_id=binding_id, envelope_checksum=envelope_checksum,
                                      virtual_only=member["virtual_only"], admitted_at=member.get("joined_at"))
                        candidate[key] = legacy
            current_keys.add(key)
            book = candidate.setdefault(key, {"binding_id": binding_id,
                "envelope_checksum": envelope_checksum, "member_id": member_id,
                "artifact_id": member["artifact_id"], "version": member["version"],
                "checksum": member["checksum"], "virtual_only": member["virtual_only"],
                "symbol": symbol, "underlying_count": member.get("underlying_count", 1),
                "admitted_at": member.get("joined_at"), "observations": []})
            if not book.get("admitted_at") and member.get("joined_at"):
                # A book created (or carried) before its views carried the admission time records
                # the first one exactly once; a recorded admitted_at is never rewritten.
                book["admitted_at"] = member["joined_at"]
            # Rows recorded on their settlement session move first, and recorded null opens whose
            # official bar has landed are completed, before this mark is compared or appended.
            self._correct_settlement_rows(book, official_cache)
            self._complete_books([book], official_cache, open_checked)
            view = member["view"]
            strength = 1.0 if view["strength"] is None else view["strength"]
            if not isinstance(strength, (int, float)) or not math.isfinite(strength) or not 0 <= strength <= 1:
                raise ValueError("invalid member virtual strength")
            exposure = {"LONG": 1, "SHORT": -1, "FLAT": 0}[view["direction"]] * strength
            observation = {"event_time": event_time, "price": price, "open": usable_open(open_price),
                           "source_ref": source_ref, "exposure": exposure,
                           "direction": {"LONG": 1, "SHORT": -1, "FLAT": 0}[view["direction"]]}
            if not self._record_decision(book, observation):
                continue
            self._correct_settlement_rows(book, official_cache)
            self._fill_admission(key, book, member_id, member, symbol)
            # The sessions up to the newest stored bar (the settlement session included) are marked.
            self._mark_sessions(book, official_cache, open_checked)
            # A mark observed after its official bar was stored (a late or replayed decision) is
            # completed in the same pass; otherwise it is retried on a later one.
            self._complete_books([book], official_cache, open_checked)
            self._sync_corporate_actions([book], ca_cache)
        # This is a persona store: publication moves the current member/symbol book,
        # rather than retaining a second envelope-scoped copy in unfiltered reads.
        candidate = {key: book for key, book in candidate.items()
                     if book["symbol"] != symbol or book["member_id"] not in members or key in current_keys}
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(self.path, json.dumps(
                {"schema_version": "member_virtual_books.v1", "books": candidate}, allow_nan=False))
        self.books = candidate
        self._open_checked |= open_checked
        return self.snapshot(binding_id=binding_id, envelope_checksum=envelope_checksum)

    def _record_decision(self, book, observation):
        """Put one observed decision on its session's row; ``False`` when it is already recorded."""
        rows = book["observations"]
        event_time = observation["event_time"]
        at, session = _row_at(observation), mark_session(event_time)
        exact = next((r for r in rows if r["event_time"] == event_time and not r.get("carried")), None)
        if exact is not None and "moved_from" not in exact and "attached" not in exact:
            if not _same_mark(exact, observation, book):
                raise ValueError("conflicting virtual mark for the same bar")
            return False
        # A settlement-dated observation (released before this rule) is not its session's decision:
        # it is recorded as it came and moved by the correction.
        settlement = self._bar_source and _is_settlement_row(observation)
        if settlement:
            moved = next((o["row"] for o in (book.get("session_correction") or {}).get("original_rows", [])
                          if o["row"]["event_time"] == event_time), None)
            if moved is not None:
                if not _same_exposure(moved, observation):
                    raise ValueError("conflicting virtual mark for the same bar")
                return False
        else:
            same_session = [r for r in rows if mark_session(r["event_time"]) == session]
            held = next((r for r in same_session if not r.get("carried")
                         and not (self._bar_source and _is_settlement_row(r))), None)
            if held is not None:
                if not _same_exposure(held, observation):
                    raise ValueError("conflicting virtual mark for the same bar")
                return False
            carried = next((r for r in same_session if r.get("carried")), None)
            if carried is not None:
                _attach_decision(carried, observation, event_time=event_time,
                                 price=observation["price"], opened=observation["open"])
                _carry_exposures(rows)
                return True
        if not settlement and any(_row_at(r) >= at and not r.get("carried")
                                  and not (self._bar_source and _is_settlement_row(r)) for r in rows):
            raise ValueError("out-of-order virtual mark")
        rows.append(observation)
        rows.sort(key=_row_at)
        _carry_exposures(rows)
        return True

    @property
    def _bar_source(self):
        """True when the official source serves session closes too."""
        return bool(getattr(self.official_open_source, "serves_closes", False))

    def _read_sessions(self, symbol, days, cache):
        """Governed bars of ``days``, one source read per symbol and day in a pass; ``None`` on a fault."""
        cached = cache.get(symbol)
        missing = [day for day in days if cached is None or day not in cached["asked"]]
        if missing:
            try:
                result = self.official_open_source(symbol, sorted(missing))
            except Exception as exc:  # noqa: BLE001 - an unreadable store leaves the rows as recorded
                import logging
                logging.getLogger(__name__).warning(
                    "official open source unavailable for %s: %s", symbol, type(exc).__name__)
                return None
            cached = cache.setdefault(symbol, {"asked": set(), "sessions": {}, "latest_official_bar": None})
            cached["asked"].update(missing)
            cached["sessions"].update((result or {}).get("sessions") or {})
            cached["latest_official_bar"] = (result or {}).get("latest_official_bar") \
                or cached["latest_official_bar"]
        return cached

    def _previous_trading_day(self, session):
        from datetime import date as _date, timedelta
        day = _date.fromisoformat(session)
        for _ in range(30):
            day -= timedelta(days=1)
            if self.trading_day(day):
                return day.isoformat()
        raise ValueError("no_previous_trading_session")

    def _correct_settlement_rows(self, book, cache):
        """Move rows recorded on their settlement session to the decision session (see module notes)."""
        if not self._bar_source:
            return
        rows = book["observations"]
        pending = [r for r in rows if _is_settlement_row(r)]
        record = copy.deepcopy(book.get("session_correction") or {})
        if not pending and not record.get("unmoved"):
            return
        unmoved, previous = {}, {}
        for row in pending:
            try:
                previous[row["event_time"]] = self._previous_trading_day(mark_session(row["event_time"]))
            except Exception:  # noqa: BLE001 - a calendar that cannot answer proves nothing
                unmoved[row["event_time"]] = "trading_calendar_unavailable"
        days = set(previous.values()) | {mark_session(t) for t in previous}
        cached = self._read_sessions(book["symbol"], days, cache) if days else None
        originals = record.setdefault("original_rows", [])
        from datetime import timezone
        now = datetime.now(timezone.utc).isoformat()
        for row in pending:
            event_time = row["event_time"]
            if event_time not in previous:
                continue
            if cached is None:
                unmoved[event_time] = "governed_bars_unavailable"
                continue
            own_day, day = mark_session(event_time), previous[event_time]
            own, bar = cached["sessions"].get(own_day), cached["sessions"].get(day)
            if not own or not _completion_ref(own.get("source_ref"), own_day):
                unmoved[event_time] = "settlement_session_bar_missing"
                continue
            opened = usable_open(own.get("open"))
            if opened is None or not math.isclose(row["price"], opened, rel_tol=0.0, abs_tol=1e-9) \
                    or (row.get("open") is not None
                        and not math.isclose(row["open"], row["price"], rel_tol=0.0, abs_tol=1e-9)):
                unmoved[event_time] = "price_is_not_the_session_open"
                continue
            if not bar or not _completion_ref(bar.get("source_ref"), day) or usable_open(bar.get("close")) is None \
                    or (usable_open(bar.get("open")) is None and not bar.get("no_official_open")):
                unmoved[event_time] = "decision_session_bar_missing"
                continue
            holder = next((r for r in rows if r is not row and mark_session(r["event_time"]) == day), None)
            original = copy.deepcopy(row)
            if holder is None:
                action, target = "moved", {
                    "event_time": _session_close_time(day), "price": float(bar["close"]),
                    "open": usable_open(bar.get("open")), "source_ref": row["source_ref"],
                    "exposure": row["exposure"], "moved_from": event_time,
                    **({"direction": row["direction"]} if "direction" in row else {})}
                rows[rows.index(row)] = target
            elif holder.get("carried"):
                action, target = "attached", holder
                _attach_decision(holder, row, event_time=event_time, price=row["price"], opened=row.get("open"))
                rows.remove(row)
            elif _is_settlement_row(holder):
                unmoved[event_time] = "decision_session_holds_an_unmoved_row"
                continue
            elif _same_exposure(holder, row):
                action, target = "dropped_repeat", None
                rows.remove(row)
            else:
                unmoved[event_time] = "decision_session_holds_a_different_exposure"
                continue
            originals.append({"row": original, "action": action, "decision_session": day, "corrected_at": now})
            self._move_open_record(book, event_time, target if action == "moved" else None, bar)
        rows.sort(key=_row_at)
        _carry_exposures(rows)
        record.pop("unmoved", None)
        if unmoved:
            record["unmoved"] = unmoved
        if not originals:
            record.pop("original_rows")
        if record:
            record["reason"] = CORRECTION_REASON
        if record != (book.get("session_correction") or {}):
            if record:
                book["session_correction"] = record
            else:
                book.pop("session_correction", None)

    @staticmethod
    def _move_open_record(book, old_time, target, bar):
        """The ``official_open`` entries of a corrected row follow it; a removed row keeps none."""
        record = copy.deepcopy(book.get("official_open") or {})
        for name in _OFFICIAL_OPEN_KEYS:
            (record.get(name) or {}).pop(old_time, None)
        if target is not None:
            if target["open"] is not None:
                record.setdefault("completed", {})[target["event_time"]] = bar["source_ref"]
            else:
                record.setdefault("no_official_open", {})[target["event_time"]] = {
                    "reason": str(bar["no_official_open"]), "source_ref": bar["source_ref"]}
        record = {k: v for k, v in record.items() if v}
        if record:
            book["official_open"] = record
        else:
            book.pop("official_open", None)

    def _mark_sessions(self, book, cache, open_checked):
        """Give every trading session after the first row a row from its governed bar."""
        rows = book.get("observations") or []
        if not self._bar_source or not rows:
            return
        from datetime import date as _date, timedelta, timezone
        today = datetime.now(timezone(timedelta(hours=_TAIPEI_OFFSET_HOURS))).date()
        have = {mark_session(r["event_time"]) for r in rows}
        unmarked = (book.get("session_marks") or {}).get("unmarked") or {}
        wanted, day = [], _date.fromisoformat(mark_session(rows[0]["event_time"])) + timedelta(days=1)
        try:
            while day <= today:
                if day.isoformat() not in have and day.isoformat() not in unmarked and self.trading_day(day):
                    wanted.append(day.isoformat())
                day += timedelta(days=1)
        except Exception as exc:  # noqa: BLE001 - no calendar, no marks
            import logging
            logging.getLogger(__name__).warning("trading calendar unavailable: %s", type(exc).__name__)
        cached = self._read_sessions(book["symbol"], wanted, cache) if wanted else None
        if cached is None:
            return
        added, skipped = [], {}
        for session in wanted:
            bar = cached["sessions"].get(session)
            if not isinstance(bar, dict) or not _completion_ref(bar.get("source_ref"), session):
                continue  # not stored yet: retried on a later pass
            close, opened = usable_open(bar.get("close")), usable_open(bar.get("open"))
            if close is None:
                if bar.get("no_official_open"):
                    skipped[session] = {"reason": str(bar["no_official_open"]), "source_ref": bar["source_ref"]}
                continue
            if opened is None and not bar.get("no_official_open"):
                continue
            row = {"event_time": _session_close_time(session), "price": close, "open": opened,
                   "source_ref": bar["source_ref"], "exposure": 0.0, "direction": 0, "carried": True}
            added.append(row)
            if opened is None:
                record = copy.deepcopy(book.get("official_open") or {})
                record.setdefault("no_official_open", {})[row["event_time"]] = {
                    "reason": str(bar["no_official_open"]), "source_ref": bar["source_ref"]}
                book["official_open"] = record
            else:
                open_checked.add((_book_identity(book), row["event_time"]))
        if skipped:
            book["session_marks"] = {"unmarked": {**unmarked, **skipped}}
        if added:
            rows.extend(added)
            rows.sort(key=_row_at)
            _carry_exposures(rows)
            record = copy.deepcopy(book.get("official_open") or {})
            latest = cached.get("latest_official_bar")
            if latest and (record.get("latest_official_bar") or "") < latest:
                record["latest_official_bar"] = latest
                book["official_open"] = record

    def _carry_legacy(self, member_id, member, symbol):
        """The member's recorded marks from earlier per-binding book files, merged by event time, or ``None``.

        Only the exact immutable member (id, artifact, version, checksum, symbol, underlying count) is
        carried; marks are copied unchanged and a mark time recorded twice keeps the first row read from
        the newest file.  The admission time is not carried: the current member view supplies it."""
        if not self.legacy_paths:
            return None
        if self._legacy_books is None:
            self._legacy_books = []
            for path in sorted(self.legacy_paths, key=lambda p: (p.stat().st_mtime if p.exists() else 0),
                               reverse=True):
                try:
                    state = json.loads(path.read_text())
                except (OSError, ValueError):
                    continue  # unreadable legacy file: nothing is carried from it, nothing is invented
                if not isinstance(state, dict) or state.get("schema_version") != "member_virtual_books.v1":
                    continue
                for book in (state.get("books") or {}).values():
                    if isinstance(book, dict) and book.get("observations"):
                        self._legacy_books.append((path.name, book))
        matches = [(name, book) for name, book in self._legacy_books
                   if book.get("member_id") == member_id and book.get("artifact_id") == member["artifact_id"]
                   and book.get("version") == member["version"] and book.get("checksum") == member["checksum"]
                   and book.get("symbol") == symbol
                   and book.get("underlying_count") == member.get("underlying_count", 1)]
        if not matches:
            return None
        rows = {}
        corrected = {o["row"]["event_time"] for _, book in matches
                     for o in (book.get("session_correction") or {}).get("original_rows", [])}
        for _, book in matches:
            for row in book["observations"]:
                if row["event_time"] not in corrected:
                    rows.setdefault(row["event_time"], copy.deepcopy(row))
        ordered = sorted(rows.values(), key=lambda r: datetime.fromisoformat(r["event_time"].replace("Z", "+00:00")))
        carried = copy.deepcopy(matches[0][1])
        carried.pop("admission_fill", None)
        carried.update(observations=ordered, carried_from=sorted({name for name, _ in matches}))
        return carried

    def complete_official_opens(self):
        """One pass over every book of the store: settlement-dated rows are corrected, missing sessions
        are marked and null opens are completed (see the module notes).

        Runs under the store's file lock, re-reads the store, writes it atomically only when a book
        changed, and returns the number of completed opens.  Without an ``official_open_source`` nothing
        is read or written."""
        if self.official_open_source is None:
            return 0
        was_in_pass, self._in_pass = self._in_pass, True
        try:
            return self._run_pass()
        finally:
            self._in_pass = was_in_pass
            self._last_pass = time.monotonic()

    def _pass_over(self, books, open_checked):
        cache, ca_cache, completed = {}, {}, 0
        for book in books:
            self._correct_settlement_rows(book, cache)
            self._mark_sessions(book, cache, open_checked)
            completed += self._complete_books([book], cache, open_checked)
            self._sync_corporate_actions([book], ca_cache)
        return completed

    def _run_pass(self):
        if self.path is None:
            candidate = copy.deepcopy(self.books)
            open_checked = set()
            completed = self._pass_over(candidate.values(), open_checked)
            self.books = candidate
            self._open_checked |= open_checked
            return completed
        import fcntl
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with Path(str(self.path) + ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                if self.path.exists():
                    self.books = MemberVirtualBooks(self.path).books
                candidate = copy.deepcopy(self.books)
                open_checked = set()
                completed = self._pass_over(candidate.values(), open_checked)
                if candidate != self.books:
                    atomic_write_text(self.path, json.dumps(
                        {"schema_version": "member_virtual_books.v1", "books": candidate}, allow_nan=False))
                    self.books = candidate
                self._open_checked |= open_checked
                return completed
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def _complete_books(self, books, cache, open_checked):
        """Complete null opens of ``books`` in place; ``cache`` holds one source result per symbol per pass.

        Recorded opens compared in this pass are added to ``open_checked``; the caller joins them to
        ``self._open_checked`` only once the pass's candidate is persisted.  Returns the number of rows whose open was completed.  A source fault leaves every row unchanged."""
        if self.official_open_source is None:
            return 0
        completed = 0
        for book in books:
            symbol = book.get("symbol")
            rows = book.get("observations") or []
            record = book.get("official_open") or {}
            settled = set(record.get("completed", {})) | set(record.get("open_mismatch", {})) \
                | set(record.get("no_official_open", {}))
            wanted = {}
            for row in rows:
                event_time = row["event_time"]
                if event_time in settled:
                    continue
                compared = (_book_identity(book), event_time)
                if row.get("open") is None or (compared not in self._open_checked and compared not in open_checked):
                    wanted[mark_session(event_time)] = True
            if not wanted:
                continue
            cached = self._read_sessions(symbol, wanted, cache)
            if cached is None:
                continue
            completed += self._apply_official_opens(book, cached, open_checked)
        return completed

    def _apply_official_opens(self, book, cached, open_checked):
        rows = book["observations"]
        record = copy.deepcopy(book.get("official_open") or {})
        for name in _OFFICIAL_OPEN_KEYS:
            record.setdefault(name, {})
        completed = 0
        for row in rows:
            event_time = row["event_time"]
            if event_time in record["completed"] or event_time in record["open_mismatch"] \
                    or event_time in record["no_official_open"]:
                continue
            day = mark_session(event_time)
            got = cached["sessions"].get(day)
            if not isinstance(got, dict) or not _completion_ref(got.get("source_ref"), day):
                continue  # not stored yet, or not an eligible governed lineage for this session: retried later
            official = usable_open(got.get("open"))
            if row.get("open") is None:
                if official is not None:
                    row["open"] = official  # the only row write: null -> official open
                    record["completed"][event_time] = got["source_ref"]
                    completed += 1
                elif got.get("no_official_open"):
                    record["no_official_open"][event_time] = {"reason": str(got["no_official_open"]),
                                                              "source_ref": got["source_ref"]}
                continue
            open_checked.add((_book_identity(book), event_time))
            if official is not None and not math.isclose(row["open"], official, rel_tol=0.0, abs_tol=1e-9):
                # A recorded open is never overwritten; the difference is reported with both values.
                record["open_mismatch"][event_time] = {"recorded_open": row["open"], "official_open": official,
                                                       "source_ref": got["source_ref"]}
        latest = cached.get("latest_official_bar")
        if latest and (record.get("latest_official_bar") or "") < latest:
            record["latest_official_bar"] = latest
        record = {k: v for k, v in record.items() if v}
        if record != (book.get("official_open") or {}):
            book["official_open"] = record
        return completed

    def apply_corporate_actions(self, actions=None):
        """Record validated corporate actions on matching member books idempotently.

        When ``actions`` is omitted, queries ``self.corporate_action_source`` once
        per held symbol across its observed session span.  Returns the number of
        newly applied (book, action_id) records.
        """
        if actions is None and self.corporate_action_source is None:
            return 0
        if self.path is None:
            candidate = copy.deepcopy(self.books)
            applied = self._sync_corporate_actions(candidate.values(), {}, explicit_actions=actions)
            self.books = candidate
            return applied
        import fcntl
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with Path(str(self.path) + ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                if self.path.exists():
                    self.books = MemberVirtualBooks(self.path).books
                candidate = copy.deepcopy(self.books)
                applied = self._sync_corporate_actions(candidate.values(), {}, explicit_actions=actions)
                if candidate != self.books:
                    atomic_write_text(self.path, json.dumps(
                        {"schema_version": "member_virtual_books.v1", "books": candidate}, allow_nan=False))
                    self.books = candidate
                return applied
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def _sync_corporate_actions(self, books, cache, *, explicit_actions=None):
        if explicit_actions is None and self.corporate_action_source is None:
            return 0
        from services.execution.lean_runtime.paper_runtime import (
            symbol_matches_corporate_action,
            validate_corporate_action_row,
        )
        from services.source_ingestion.corporate_action_reader import MAX_SPAN_DAYS
        from datetime import date as _date, timedelta

        applied = 0
        for book in books:
            rows = book.get("observations") or []
            if not rows:
                continue
            symbol = book.get("symbol")
            first_day = mark_session(rows[0]["event_time"])
            last_day = mark_session(rows[-1]["event_time"])
            if explicit_actions is not None:
                raw_actions = list(explicit_actions)
            else:
                start_d = _date.fromisoformat(first_day)
                end_d = _date.fromisoformat(last_day)
                if (end_d - start_d).days > MAX_SPAN_DAYS:
                    start_d = end_d - timedelta(days=MAX_SPAN_DAYS)
                cache_key = (symbol, start_d.isoformat(), end_d.isoformat())
                if cache_key not in cache:
                    try:
                        cache[cache_key] = list(
                            self.corporate_action_source(symbol, start_d.isoformat(), end_d.isoformat()) or []
                        )
                    except Exception as exc:  # noqa: BLE001 - unreadable source leaves book unchanged
                        import logging
                        logging.getLogger(__name__).warning(
                            "corporate action source unavailable for %s: %s", symbol, type(exc).__name__
                        )
                        cache[cache_key] = []
                raw_actions = cache[cache_key]
            if not raw_actions:
                continue
            recorded = dict(book.get("corporate_actions") or {})
            for action in raw_actions:
                if not isinstance(action, dict) or not symbol_matches_corporate_action(symbol, action):
                    continue
                validated, err = validate_corporate_action_row(action)
                if validated is None:
                    continue
                if validated["action_id"] in recorded:
                    continue
                # Only record actions that occur strictly after the first mark (or on/after first mark
                # if applied explicitly before the ex-date bar arrives).
                if explicit_actions is None and not (first_day < validated["effective_date"] <= last_day):
                    continue
                recorded[validated["action_id"]] = validated
                applied += 1
            if recorded and recorded != (book.get("corporate_actions") or {}):
                book["corporate_actions"] = recorded
        return applied

    def _fill_admission(self, key, book, member_id, member, symbol):
        """Complete the book from admission to its first live mark once (see the module notes above)."""
        fill = book.get("admission_fill")
        if isinstance(fill, dict) and (not fill.get("gaps") or key in self._fill_attempted):
            return
        rows = book["observations"]
        if not book.get("admitted_at") or not rows:
            return
        if fill is None:
            if _since_inception_reason(book) != "first_mark_later_than_admission_grace":
                return
            first_live = rows[0]["event_time"]
        else:
            first_live = fill["first_live_mark"]
        self._fill_attempted.add(key)
        try:
            sessions = admission_gap_sessions(book["admitted_at"], first_live, self.trading_day)
        except (ValueError, TypeError) as exc:
            book["admission_fill"] = {"first_live_mark": first_live, "sessions": [], "filled": [],
                                      "gaps": [{"date": None, "reason": f"calendar_unavailable:{type(exc).__name__}"}],
                                      "source_refs": []}
            return
        present = {r["event_time"][:10] for r in rows}
        wanted = [day for day in sessions if day not in present]
        gaps, produced, source_refs = {}, {}, set(fill.get("source_refs", [])) if fill else set()
        if wanted and self.history_source is None:
            gaps = {day: "admission_replay_source_unconfigured" for day in wanted}
        elif wanted:
            try:
                result = self.history_source(member_id, member, symbol, list(wanted))
                for day in wanted:
                    row = (result.get("rows") or {}).get(day)
                    if row is None:
                        gaps[day] = (result.get("gaps") or {}).get(day) or "session_not_in_governed_replay"
                        continue
                    price, opened = row.get("close"), usable_open(row.get("open"))
                    if isinstance(price, bool) or not isinstance(price, (int, float)) \
                            or not math.isfinite(price) or price <= 0:
                        gaps[day] = "replay_close_invalid"
                        continue
                    produced[day] = {"event_time": _session_event_time(day, first_live), "price": float(price),
                                     "open": opened, "source_ref": result["source_ref"],
                                     "exposure": float(row["exposure"]), "direction": int(row["direction"])}
                if produced:
                    source_refs.add(result["source_ref"])
            except Exception as exc:  # noqa: BLE001 - an unavailable source leaves a named gap, never a mark
                reason = str(exc).split(":", 1)[0].strip() or type(exc).__name__
                gaps = {day: f"admission_replay_unavailable:{reason}"[:200] for day in wanted}
                produced = {}
        if produced:
            # Inserted strictly before the first live mark; every live row is kept as recorded.
            live_start = datetime.fromisoformat(first_live.replace("Z", "+00:00"))
            if any(datetime.fromisoformat(r["event_time"].replace("Z", "+00:00")) >= live_start
                   for r in produced.values()):
                raise ValueError("admission fill must precede the first live mark")
            rows[:] = sorted(list(produced.values()) + rows,
                             key=lambda r: datetime.fromisoformat(r["event_time"].replace("Z", "+00:00")))
        filled = sorted(set((fill or {}).get("filled", [])) | set(produced))
        book["admission_fill"] = {"first_live_mark": first_live, "sessions": sessions, "filled": filled,
                                  "gaps": [{"date": day, "reason": reason} for day, reason in sorted(gaps.items())],
                                  "source_refs": sorted(source_refs)}

    def snapshot(self, *, binding_id=None, envelope_checksum=None, baseline_resolver=None):
        """``baseline_resolver(artifact_id, checksum, symbols)`` returns the member's own baseline."""
        if self._bar_source and not self._in_pass \
                and time.monotonic() - self._last_pass >= SESSION_PASS_INTERVAL_SECONDS:
            try:
                self.complete_official_opens()
            except Exception as exc:  # noqa: BLE001 - reading the books never fails on the pass
                import logging
                logging.getLogger(__name__).warning("member book session pass deferred: %s", type(exc).__name__)
        groups, span_ends = {}, {}
        for book in self.books.values():
            if binding_id and book["binding_id"] != binding_id:
                continue
            if envelope_checksum and book["envelope_checksum"] != envelope_checksum:
                continue
            rows = book["observations"]
            actions = _ordered_book_corporate_actions(book)
            marks, units_factor = _adjusted_book_marks(rows, actions)
            # Decisions of mark D are filled at the open of mark D+1 (shared convention); a mark
            # without a recorded open gives no fill and is listed in ``fill_gaps``.
            gross_series, fills = next_open_net_returns(book["symbol"], marks, with_costs=False)
            net_series, _ = next_open_net_returns(book["symbol"], marks)
            # Intervals are keyed by session: underlyings may spell the same session's time differently.
            sessions = [mark_session(row["event_time"]) for row in rows]
            spans = list(zip(sessions, sessions[1:]))
            ends = {span: row["event_time"] for span, row in zip(spans, rows[1:])}
            returns = dict(zip(spans, gross_series))
            net = dict(zip(spans, net_series))
            no_official = (book.get("official_open") or {}).get("no_official_open") or {}
            book_fills = [{"symbol": book["symbol"], "decision_time": rows[f["decision_index"]]["event_time"],
                           "fill_time": rows[f["index"]]["event_time"], **{k: f[k] for k in (
                               "price", "filled", "reason", "decided_exposure", "exposure_after")}}
                          for f in fills]
            for fill in book_fills:
                if not fill["filled"] and fill["fill_time"] in no_official:
                    fill["no_official_open_reason"] = no_official[fill["fill_time"]]["reason"]
            key = (book["binding_id"], book["envelope_checksum"], book["member_id"])
            groups.setdefault(key, []).append((book, returns, net, book_fills, actions, units_factor))
            span_ends.update(ends)
        result = []
        for group in groups.values():
            book = group[0][0]
            count = book["underlying_count"]
            if isinstance(count, bool) or not isinstance(count, int) or count < 1:
                raise ValueError("invalid virtual book underlying count")
            all_underlyings = len(group) == count
            complete = all_underlyings and len({mark_session(b["observations"][-1]["event_time"])
                                                for b, *_ in group}) == 1
            # Only common, observed return intervals enter member metrics. A
            # missing underlying mark never becomes a fabricated zero return.
            dates = set.intersection(*(set(returns) for _, returns, *_ in group)) if all_underlyings else set()
            dates = sorted(dates)
            returns = [math.fsum(series[day] for _, series, *_ in group) / count for day in dates]
            net_returns = [math.fsum(series[day] for _, _, series, *_ in group) / count for day in dates]
            underlyings = [
                {
                    "symbol": subbook["symbol"],
                    **virtual_book_metrics(list(series.values())),
                    "as_of": subbook["observations"][-1]["event_time"],
                    **(
                        {"units_factor": u_factor, "corporate_actions": list(sub_actions)}
                        if sub_actions
                        else {}
                    ),
                }
                for subbook, series, _, _, sub_actions, u_factor in group
            ]
            all_actions = [a for *_, sub_actions, _ in group for a in sub_actions]
            result.append({**{k: v for k, v in book.items()
                              if k not in {"observations", "symbol", "underlying_count", "official_open", "corporate_actions",
                                           "session_correction", "session_marks"}},
                           **_official_open_summary(b for b, *_ in group),
                           **({"corporate_actions": all_actions} if all_actions else {}),
                           **virtual_book_metrics(returns), "underlyings": underlyings,
                           "since_inception": all(_since_inception(b) for b, *_ in group),
                           "since_inception_reason": next((r for r in (_since_inception_reason(b)
                                                                        for b, *_ in group) if r), None),
                           "dates": [end for _, end in dates],
                           "returns": returns,
                           # decision sources only: a carried session names its bar on its own row
                           "source_ref": sorted({r["source_ref"] for b, *_ in group for r in b["observations"]
                                                 if not r.get("carried")}),
                           "net_of_costs": {**virtual_book_metrics(net_returns, basis=NET_BASIS),
                               "returns": net_returns},
                           "aggregation": "equal_notional_per_underlying",
                           "fill_convention": FILL_CONVENTION,
                           "fills": [f for _, _, _, group_fills, _, _ in group for f in group_fills],
                           "fill_gaps": [f for _, _, _, group_fills, _, _ in group for f in group_fills if not f["filled"]],
                           "marks_complete": complete,
                           "as_of": span_ends[dates[-1]] if dates else None})
            if baseline_resolver is not None:
                from services.evolution.approved_baselines import compare_member_book
                member = result[-1]
                baseline = baseline_resolver(member["member_id"], member["checksum"],
                                             [u["symbol"] for u in member["underlyings"]])
                member["baseline"] = baseline
                if isinstance(baseline, dict) and baseline.get("status") == "approved":
                    # The gate scores one common window; replay only when every
                    # underlying is observed and all share the same bar times.
                    times = {tuple(mark_session(row["event_time"]) for row in b["observations"]) for b, *_ in group}
                    if not all_underlyings:
                        gate_book, reason = None, "underlying_marks_missing"
                    elif not complete or len(times) != 1:
                        gate_book, reason = None, "histories_not_aligned_to_common_window"
                    else:
                        gate_book, reason = gate_basis_metrics(
                            [b for b, *_ in group], baseline.get("order_quantity"))
                    member["gate_basis"] = gate_book if gate_book else {"unavailable_reason": reason}
                member["baseline_comparison"] = compare_member_book(baseline, member)
        return result


def idle_pool_observations(dates, *, source_ref, gross_limit, drawdown_limit):
    """Risk budget observations of a pool envelope with no member: nothing is held.

    Gross notional and drawdown are known and zero against the stated limits, so pool health reads the
    pool as idle (low utilisation) instead of unknown. Dates must be an ordered trading calendar.
    """
    if not source_ref or not (gross_limit > 0 and drawdown_limit > 0):
        raise ValueError("idle_observation_inputs_invalid")
    return [{"date": day, "source_ref": source_ref, "gross_notional": 0.0, "gross_limit": gross_limit,
             "drawdown": 0.0, "drawdown_limit": drawdown_limit} for day in dates]
